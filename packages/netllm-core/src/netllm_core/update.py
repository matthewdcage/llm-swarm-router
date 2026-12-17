"""GitHub release checking, asset selection, and update verification."""

from __future__ import annotations

import hashlib
import platform
import re
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Literal

import httpx

from netllm_core.install_detect import (
    can_applications_auto_install,
    get_install_method,
    get_upgrade_channel,
    is_editable_install,
)
from netllm_core.sdk_versions import sdk_versions_payload
from netllm_core.version import get_version

GITHUB_REPO = "matthewdcage/llm-swarm-router"
GITHUB_LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
USER_AGENT = f"netllm/{get_version()}"

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_RELEASE_CACHE: dict[str, Any] = {"expires_at": 0.0, "payload": None}
_CACHE_TTL_SECONDS = 900

# release.yml attaches each platform's package minutes *after* the release is
# published (6 to 25 for the DMG), so a newer release without one is normally
# still building. It is reported as `update_pending`, not as an update.
PENDING_WINDOW_SECONDS = 6 * 3600
# Shorter than the dashboard's pending re-check (UPDATE_PENDING_POLL_MS), so
# that check sees a package attached since the last one.
_PENDING_CACHE_TTL_SECONDS = 300


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    size: int
    download_url: str


@dataclass(frozen=True)
class GitHubReleaseInfo:
    version: str
    prerelease: bool
    html_url: str
    assets: tuple[ReleaseAsset, ...]
    published_at: str | None = None


# Prerelease ordering. Every rank is BELOW `_FINAL_RANK`, which is what makes
# `0.5.0rc1 < 0.5.0` true. Mirrored in
# apps/netllm-mac/Sources/Config/VersionOrdering.swift; the two rosters are
# asserted equal by tests/test_version_ordering.py so they cannot drift.
_PRERELEASE_RANK: dict[str, int] = {
    "dev": -4,
    "alpha": -3,
    "a": -3,
    "beta": -2,
    "b": -2,
    "rc": -1,
    "c": -1,
    "pre": -1,
    "preview": -1,
}
_FINAL_RANK = 0

# Release segment, then an optional prerelease label with an optional number.
# Longest alternatives first so "alpha" is not eaten by "a". Matched with
# `match`, not `fullmatch`: an unrecognised trailing tag (`0.2.2.1.ci`, a local
# `+build`) is ignored rather than reordering anything.
# Segments are bounded to 9 digits. Unbounded `\d+` let a peer-controlled
# string reach `int()`, and CPython refuses to convert a decimal string over
# 4300 digits -- so a LAN device reporting "9"*4400 raised ValueError out of
# `mesh_skew`, through `peer_config_warnings`, and 500'd GET /netllm/v1/status
# for everyone. No real version has a 10-digit segment.
_VERSION_RE = re.compile(
    r"\s*v?(?P<release>\d{1,9}(?:\.\d{1,9})*)"
    r"(?:[-._]?(?P<label>preview|alpha|beta|dev|pre|rc|a|b|c)(?![A-Za-z])"
    r"[-._]?(?P<num>\d{1,9})?)?",
    re.IGNORECASE,
)


def _version_key(value: str) -> tuple[list[int], int, int]:
    """(release components, prerelease rank, prerelease number).

    This used to be `[int(x) for x in re.findall(r"\\d+", value)]` — every
    digit run in the string, compared as a list. That read `0.5.0rc1` as
    `[0, 5, 0, 1]`, which is both *newer* than `0.5.0` and *exactly equal* to
    the real build `0.5.0.1`. It was masked because `fetch_latest_release`
    filters prereleases out of the update check, so the only exposed caller was
    the one that matters here: `service/status.py` deciding which machine in
    the mesh is behind. An operator running a release candidate was told to
    downgrade, and a peer on `0.5.0.1` looked identical to one on `0.5.0rc1`.

    Unparseable input (a peer that reports `""`, garbage, a 4000-digit number
    or a JSON list — this runs on data another machine on the LAN controls)
    yields the zero version rather than raising. That is a containment
    guarantee, not a convenience: this is reached from `status_payload`, so a
    raise here is a remote denial of service. Callers treat "same version"
    as "nothing to warn about", which is the correct inert outcome for a
    version we cannot read.
    """
    if not isinstance(value, str):
        # Peer heartbeats are untyped JSON: `payload.get("version")` can be a
        # list, dict or number. Containment is the whole point of this
        # function, so a non-string degrades like any other unreadable value
        # instead of raising TypeError out of a status handler.
        return ([0], _FINAL_RANK, 0)
    match = _VERSION_RE.match(value)
    if match is None:
        return ([0], _FINAL_RANK, 0)
    release = [int(part) for part in match.group("release").split(".")]
    label = match.group("label")
    if label is None:
        return (release, _FINAL_RANK, 0)
    return (release, _PRERELEASE_RANK[label.lower()], int(match.group("num") or 0))


def compare_versions(current: str, latest: str) -> int:
    """Return -1 if current < latest, 0 if equal, 1 if current > latest.

    Ordering is pinned by `tests/contract/version-ordering.json`, the corpus
    shared with the macOS app's comparator. Add a case there, not here.
    """
    left, left_rank, left_num = _version_key(current)
    right, right_rank, right_num = _version_key(latest)
    length = max(len(left), len(right))
    left = left + [0] * (length - len(left))
    right = right + [0] * (length - len(right))
    lhs = (left, left_rank, left_num)
    rhs = (right, right_rank, right_num)
    if lhs < rhs:
        return -1
    if lhs > rhs:
        return 1
    return 0


def is_version_like(value: str) -> bool:
    """True when `value` carries a release number this comparator can read.

    `_version_key` deliberately degrades anything unreadable to the zero
    version so it never raises. That is right for ordering and wrong for
    *reporting*: `compare_versions("0.5.0", "not-a-version")` is 1, so a peer
    sending junk looked like a machine on version 0.0.0 and produced a
    confident "more than two minors of skew" warning about a version nobody is
    running. Callers that turn a comparison into advice must ask this first.
    """
    if not isinstance(value, str):
        # Peer heartbeats are untyped JSON: `payload.get("version")` can be a
        # list, dict or number. Containment is the point, so a non-string is
        # simply not version-like rather than a TypeError out of a handler.
        return False
    return _VERSION_RE.fullmatch(value.strip()) is not None


SkewLevel = Literal["supported", "degraded", "unsupported"]


@dataclass(frozen=True)
class MeshSkew:
    """How far apart two machines in one mesh are, and what to say about it.

    The compatibility promise (docs/mesh-upgrade.md, PROGRAM.md §4) is
    **N-1 minor fully supported, N-2 degraded, beyond that an error**. It was
    prose in one planning document and nothing computed it, so every version
    difference produced the same "update it" whether the peer was one patch
    behind or two majors.

    Deliberately advisory. Nothing refuses a peer on skew: a mesh that
    partitions itself the moment someone starts an upgrade is worse than one
    that tells you it is mid-upgrade. The peer's version is also data another
    machine on the LAN controls, so it may only produce text, never a decision
    about what this node does with its own config.
    """

    level: SkewLevel
    minors: int
    advice: str


_SKEW_ADVICE: dict[SkewLevel, str] = {
    "supported": ("update it when convenient — one minor of skew is fully supported"),
    "degraded": (
        "update it — two minors of skew is supported only in degraded mode "
        "and features on the newer side may be unavailable mesh-wide"
    ),
    "unsupported": (
        "update it now — more than two minors of skew is outside the "
        "compatibility promise and the mesh is not expected to work"
    ),
}


def mesh_skew(left: str, right: str) -> MeshSkew:
    """Classify the distance between two netllm versions in one mesh."""
    (left_release, _, _) = _version_key(left)
    (right_release, _, _) = _version_key(right)
    left_major, left_minor = (left_release + [0, 0])[:2]
    right_major, right_minor = (right_release + [0, 0])[:2]

    if left_major != right_major:
        # A major bump is by definition more than a minor of skew; there is no
        # meaningful minor distance across it.
        return MeshSkew("unsupported", -1, _SKEW_ADVICE["unsupported"])

    minors = abs(left_minor - right_minor)
    if minors <= 1:
        level: SkewLevel = "supported"
    elif minors == 2:
        level = "degraded"
    else:
        level = "unsupported"
    return MeshSkew(level, minors, _SKEW_ADVICE[level])


def _parse_release(data: dict[str, Any]) -> GitHubReleaseInfo | None:
    tag = str(data.get("tag_name") or "")
    if not tag:
        return None
    version = tag[1:] if tag.startswith("v") else tag
    assets: list[ReleaseAsset] = []
    for raw in data.get("assets") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "")
        url = str(raw.get("browser_download_url") or "")
        if not name or not url:
            continue
        if str(raw.get("state") or "uploaded") != "uploaded":
            # GitHub lists an asset while its upload is still running.
            continue
        try:
            size = int(raw.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        assets.append(ReleaseAsset(name=name, size=size, download_url=url))
    return GitHubReleaseInfo(
        version=version,
        prerelease=bool(data.get("prerelease")),
        html_url=str(data.get("html_url") or ""),
        assets=tuple(assets),
        published_at=str(data.get("published_at") or "") or None,
    )


_UNREADABLE_RELEASE = "GitHub returned an unreadable release response"


class ReleaseCheckError(Exception):
    """The release feed could not be read; `str(err)` is user-facing text."""


def _http_failure_message(response: httpx.Response) -> str:
    """Turn a non-200 from the GitHub API into a sentence a user can act on.

    Unauthenticated callers get 60 requests an hour per IP, and a whole LAN of
    agents behind one NAT shares that budget. GitHub answers an exhausted
    budget with 403 (or 429) and `x-ratelimit-remaining: 0`; reporting that as
    a bare "unable to fetch" sent people debugging their network.
    """
    status = response.status_code
    remaining = response.headers.get("x-ratelimit-remaining")
    if status in (403, 429) and (remaining == "0" or status == 429):
        reset = response.headers.get("x-ratelimit-reset")
        when = ""
        if reset and reset.isdigit():
            minutes = max(0, int(reset) - int(time.time())) // 60 + 1
            when = f" — try again in about {minutes} min"
        return f"GitHub API rate limit reached{when}"
    if status == 404:
        return "No published release found on GitHub"
    return f"GitHub release check failed (HTTP {status})"


async def _fetch_latest_release_or_raise(
    client: httpx.AsyncClient,
    *,
    force: bool,
) -> GitHubReleaseInfo:
    now = time.time()
    if (
        not force
        and _RELEASE_CACHE["payload"] is not None
        and now < float(_RELEASE_CACHE["expires_at"])
    ):
        return _RELEASE_CACHE["payload"]
    try:
        response = await client.get(
            GITHUB_LATEST_URL,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,
            },
        )
    except httpx.HTTPError as exc:
        # Offline laptop, DNS failure, captive portal, timeout. This used to
        # escape as an exception and 500 the /update/check route, which the
        # dashboard rendered as "Status unknown" with no reason at all.
        raise ReleaseCheckError(
            f"Could not reach GitHub to check for updates ({type(exc).__name__})"
        ) from exc
    if response.status_code != 200:
        raise ReleaseCheckError(_http_failure_message(response))
    try:
        data = response.json()
    except ValueError as exc:
        raise ReleaseCheckError(_UNREADABLE_RELEASE) from exc
    release = _parse_release(data) if isinstance(data, dict) else None
    if release is None:
        raise ReleaseCheckError(_UNREADABLE_RELEASE)
    if release.prerelease:
        # /releases/latest never returns a prerelease today; this is the
        # belt-and-braces half. There is no opt-in: prereleases are never
        # offered as updates.
        raise ReleaseCheckError("Latest GitHub release is a prerelease; ignoring it")
    _RELEASE_CACHE["payload"] = release
    _RELEASE_CACHE["expires_at"] = now + _CACHE_TTL_SECONDS
    return release


async def fetch_latest_release(
    client: httpx.AsyncClient | None = None,
    *,
    force: bool = False,
) -> GitHubReleaseInfo | None:
    """The latest stable release, or None when it cannot be determined.

    Never raises for network or API failures; `build_update_check_payload`
    uses the raising variant so it can say *why*.
    """
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=20.0)
    try:
        return await _fetch_latest_release_or_raise(client, force=force)
    except ReleaseCheckError:
        return None
    finally:
        if owns_client:
            await client.aclose()


def _asset_by_name(assets: tuple[ReleaseAsset, ...], name: str) -> ReleaseAsset | None:
    for asset in assets:
        if asset.name == name:
            return asset
    return None


def _asset_by_glob(
    assets: tuple[ReleaseAsset, ...], pattern: str
) -> ReleaseAsset | None:
    for asset in assets:
        if fnmatch(asset.name, pattern):
            return asset
    return None


# Architectures the release workflow builds Linux packages for. Packaging is
# x86_64-only today (packaging/linux/build-{deb,rpm}.sh run on ubuntu-latest).
_LINUX_PACKAGE_ARCHES = frozenset({"x86_64", "amd64"})


def _linux_package_format() -> Literal["deb", "rpm"]:
    """'deb' or 'rpm' — which package this host's package manager installs.

    The selector used to return the .deb whenever one was attached (always),
    so a Fedora/RHEL host running the rpm was offered a .deb plus
    `sudo apt install`. dpkg is checked first: Debian can carry an `rpm`
    binary as an ordinary package, but an rpm distro with dpkg is rare.
    """
    if shutil.which("dpkg"):
        return "deb"
    if shutil.which("rpm"):
        return "rpm"
    return "deb"


def _linux_package_asset(
    assets: tuple[ReleaseAsset, ...], version: str
) -> ReleaseAsset | None:
    if platform.machine().lower() not in _LINUX_PACKAGE_ARCHES:
        # An amd64 package on an arm64 box installs nothing useful; the
        # release page (the no-asset fallback) is the honest answer.
        return None
    deb = _asset_by_name(assets, f"netllm_{version}_amd64.deb") or _asset_by_glob(
        assets, "netllm_*_amd64.deb"
    )
    rpm = _asset_by_glob(assets, "netllm-*.x86_64.rpm") or _asset_by_glob(
        assets, "netllm-*.rpm"
    )
    if _linux_package_format() == "rpm":
        return rpm or deb
    return deb or rpm


def select_asset(
    release: GitHubReleaseInfo,
    install_method: str | None = None,
) -> dict[str, Any]:
    # Upgrade channel, not lifecycle channel: an editable checkout run by a
    # systemd unit is started with systemctl but upgraded with git.
    method = install_method or get_upgrade_channel()
    if (
        install_method is None
        and method == "source"
        and sys.platform == "win32"
        and not is_editable_install()
    ):
        # The portable zip (`uv sync --no-editable` into a bundled venv) with
        # no NetllmAgent service registered — the setup windows-install.md
        # recommends while F-34 keeps the service broken. It is not a git
        # checkout, so "git pull && uv sync" was the wrong instruction.
        method = "windows-zip"
    version = release.version

    if method == "homebrew":
        return {
            "download_url": None,
            "asset_name": None,
            "asset_size": None,
            "upgrade_hint": "brew upgrade netllm",
            "package_expected": False,
        }

    if method == "source":
        return {
            "download_url": release.html_url,
            "asset_name": None,
            "asset_size": None,
            "upgrade_hint": "git pull && uv sync",
            "package_expected": False,
        }

    asset: ReleaseAsset | None = None
    # False where "no asset" is the permanent answer (nothing is built for
    # arm64 Linux), not a package that has yet to be attached.
    package_expected = True
    # Explicit upgrade channel wins over sys.platform — dev machines on macOS
    # still need linux-systemd hints when the channel is patched in tests or
    # when probing cross-platform upgrade copy.
    if method == "linux-systemd":
        asset = _linux_package_asset(release.assets, version)
        package_expected = platform.machine().lower() in _LINUX_PACKAGE_ARCHES
    elif method in ("windows-service", "windows-zip"):
        asset = _asset_by_name(
            assets=release.assets,
            name=f"netllm-{version}-windows-x64.zip",
        ) or _asset_by_glob(release.assets, "netllm-*-windows-x64.zip")
    elif method == "app":
        asset = _asset_by_name(assets=release.assets, name="llm-swarm-router.dmg")
    elif sys.platform.startswith("linux"):
        asset = _linux_package_asset(release.assets, version)
        package_expected = platform.machine().lower() in _LINUX_PACKAGE_ARCHES
    elif sys.platform == "win32":
        asset = _asset_by_name(
            assets=release.assets,
            name=f"netllm-{version}-windows-x64.zip",
        ) or _asset_by_glob(release.assets, "netllm-*-windows-x64.zip")
    elif sys.platform == "darwin":
        asset = _asset_by_name(assets=release.assets, name="llm-swarm-router.dmg")
    else:
        package_expected = False

    if asset is None:
        return {
            "download_url": release.html_url,
            "asset_name": None,
            "asset_size": None,
            "upgrade_hint": None,
            "package_expected": package_expected,
        }

    return {
        "download_url": asset.download_url,
        "asset_name": asset.name,
        "asset_size": asset.size,
        "upgrade_hint": _package_install_hint(asset.name),
        "package_expected": True,
    }


def _package_install_hint(asset_name: str) -> str | None:
    """The command that installs a downloaded package, or None.

    Homebrew and source installs already told the user what to run; the OS
    package channels handed over a file and said nothing, which left "click
    Download" as the whole of the upgrade instructions. The hint is derived
    from the asset's own extension because .deb and .rpm do not share a
    command, and guessing the wrong one is worse than staying silent.
    """
    name = asset_name.lower()
    # The package scriptlets only `systemctl daemon-reload` as root, which never
    # touches the *user* unit the agent runs under, so a running agent kept
    # serving the old code from replaced files until something restarted it.
    # try-restart restarts the unit only if it is running: it never starts an
    # agent the user runs by hand with `netllm serve`.
    restart = "systemctl --user try-restart netllm"
    if name.endswith(".deb"):
        # apt over dpkg: it resolves dependencies, and the ./ prefix is what
        # makes apt treat the argument as a file rather than a package name.
        return f"sudo apt install ./{asset_name} && {restart}"
    if name.endswith(".rpm"):
        return f"sudo dnf install ./{asset_name} && {restart}"
    if name.endswith(".zip"):
        return None  # Windows: unpacking location is the user's choice
    return None


def pending_state(
    release: GitHubReleaseInfo, asset_info: dict[str, Any]
) -> Literal["preparing", "missing"] | None:
    """Why `release` cannot be installed here yet, or None when it can.

    `asset_info` is `select_asset(release)`.

    "preparing": published recently, the package or its checksum is still to
    come. "missing": it should have arrived by now (a lost build), so only the
    release page is left. Same rule as `GitHubRelease.isInstallable` /
    `isStillBeingPrepared` in the macOS app's UpdateController.swift.
    """
    if not asset_info["package_expected"]:
        return None
    asset_name = asset_info["asset_name"]
    if asset_name and find_sha256_sidecar(release.assets, asset_name):
        return None
    try:
        published = datetime.fromisoformat(release.published_at or "")
    except ValueError:
        return "missing"
    if published.tzinfo is None:
        published = published.replace(tzinfo=UTC)
    age = time.time() - published.timestamp()
    return "preparing" if age < PENDING_WINDOW_SECONDS else "missing"


def find_sha256_sidecar(
    assets: tuple[ReleaseAsset, ...], asset_name: str | None
) -> str | None:
    if not asset_name:
        return None
    sidecar = _asset_by_name(assets, f"{asset_name}.sha256")
    if sidecar is not None:
        return sidecar.download_url
    sums = _asset_by_name(assets, "SHA256SUMS")
    if sums is not None:
        return sums.download_url
    return None


def parse_sha256_sidecar_text(text: str, asset_name: str | None = None) -> str | None:
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        digest, name = parts[0], parts[-1]
        if asset_name is None or name == asset_name:
            return digest.lower()
    return None


async def fetch_sha256_for_asset(
    client: httpx.AsyncClient,
    assets: tuple[ReleaseAsset, ...],
    asset_name: str | None,
) -> str | None:
    url = find_sha256_sidecar(assets, asset_name)
    if not url:
        return None
    # follow_redirects is mandatory, not defensive: a release-asset URL always
    # 302s to objects.githubusercontent.com, and httpx (unlike requests) does
    # not follow by default. Without it every published checksum resolved to
    # None and the UI reported "no checksum for this release" for releases that
    # ship one — the failure was invisible because a missing sha256 rendered as
    # nothing at all.
    try:
        response = await client.get(
            url, headers={"User-Agent": USER_AGENT}, follow_redirects=True
        )
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    if url.endswith("SHA256SUMS"):
        digest = parse_sha256_sidecar_text(response.text, asset_name)
    else:
        parts = response.text.strip().split()
        digest = parts[0].lower() if parts else None
    # A 200 that is not a checksum (an HTML error page from a proxy or a
    # captive portal) used to surface verbatim as the "sha256" a user was told
    # to compare against. Only a 64-hex digest is one.
    if digest is None or not _SHA256_RE.fullmatch(digest):
        return None
    return digest


def verify_sha256(path: Path, expected_hex: str) -> bool:
    """True only when `path` hashes to `expected_hex`. Streams the file.

    An empty or malformed expectation is a refusal, never a pass.
    """
    expected = (expected_hex or "").strip().lower()
    if not _SHA256_RE.fullmatch(expected):
        return False
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest() == expected


def cleanup_cache(cache_dir: Path, *, keep_paths: list[Path] | None = None) -> None:
    if not cache_dir.is_dir():
        return
    keep = {p.resolve() for p in keep_paths or []}
    for path in cache_dir.glob("*"):
        if path.resolve() in keep:
            continue
        if path.suffix in {".dmg", ".download", ".zip", ".deb", ".rpm"}:
            path.unlink(missing_ok=True)


async def build_update_check_payload(
    client: httpx.AsyncClient | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    current = get_version()
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=20.0)

    try:
        try:
            release = await _fetch_latest_release_or_raise(client, force=force)
        except ReleaseCheckError as exc:
            return {
                "current": current,
                "latest": current,
                "update_available": False,
                "update_pending": None,
                "prerelease": False,
                "release_notes_url": f"https://github.com/{GITHUB_REPO}/releases/latest",
                "download_url": None,
                "asset_name": None,
                "asset_size": None,
                "sha256": None,
                "upgrade_hint": None,
                "can_auto_install": False,
                "error": str(exc),
            }

        asset_info = select_asset(release)
        sha256: str | None = None
        asset_name = asset_info.get("asset_name")
        newer = compare_versions(current, release.version) < 0
        pending = pending_state(release, asset_info) if newer else None
        if pending is not None:
            # The release page is the only thing worth linking: a package whose
            # checksum is not published yet cannot be verified.
            asset_name = None
            asset_info = {"download_url": release.html_url}
            _RELEASE_CACHE["expires_at"] = min(
                float(_RELEASE_CACHE["expires_at"]),
                time.time() + _PENDING_CACHE_TTL_SECONDS,
            )
        if isinstance(asset_name, str):
            sha256 = await fetch_sha256_for_asset(client, release.assets, asset_name)

        # download_url falls back to the release *page* when no asset matched,
        # so it cannot stand in for "there is a DMG to install". Auto-install
        # also needs a published checksum: nothing installs unverified.
        can_auto = (
            get_install_method() == "app"
            and can_applications_auto_install()
            and isinstance(asset_name, str)
            and sha256 is not None
        )

        return {
            "current": current,
            "latest": release.version,
            "update_available": newer and pending is None,
            "update_pending": pending,
            "prerelease": release.prerelease,
            "release_notes_url": release.html_url,
            "download_url": asset_info.get("download_url"),
            "asset_name": asset_info.get("asset_name"),
            "asset_size": asset_info.get("asset_size"),
            "sha256": sha256,
            "upgrade_hint": asset_info.get("upgrade_hint"),
            "can_auto_install": can_auto,
            "error": None,
        }
    finally:
        if owns_client:
            await client.aclose()


def version_payload() -> dict[str, Any]:
    return {
        "version": get_version(),
        "build": None,
        "platform": sys.platform,
        "install_method": get_install_method(),
        "sdk_versions": sdk_versions_payload(),
    }
