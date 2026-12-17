"""Tests for netllm_core.update release checking."""

from __future__ import annotations

import sys
from datetime import UTC
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from netllm_core.update import (
    GitHubReleaseInfo,
    ReleaseAsset,
    compare_versions,
    fetch_latest_release,
    find_sha256_sidecar,
    parse_sha256_sidecar_text,
    select_asset,
    verify_sha256,
)

_DIGEST = "ab" * 32


def test_compare_versions_numeric() -> None:
    assert compare_versions("0.2.3", "0.2.4") < 0
    assert compare_versions("0.2.3.1", "0.2.3") > 0
    assert compare_versions("1.0", "1.0.0") == 0


def test_select_asset_homebrew() -> None:
    release = GitHubReleaseInfo(
        version="0.2.4",
        prerelease=False,
        html_url="https://example/releases/tag/v0.2.4",
        assets=(),
    )
    with patch("netllm_core.update.get_upgrade_channel", return_value="homebrew"):
        info = select_asset(release)
    assert info["upgrade_hint"] == "brew upgrade netllm"
    assert info["download_url"] is None


def test_select_asset_dmg() -> None:
    release = GitHubReleaseInfo(
        version="0.2.4",
        prerelease=False,
        html_url="https://example/releases/tag/v0.2.4",
        assets=(
            ReleaseAsset(
                name="llm-swarm-router.dmg",
                size=100,
                download_url="https://example/dmg",
            ),
        ),
    )
    with patch("netllm_core.update.get_upgrade_channel", return_value="app"):
        info = select_asset(release)
    assert info["asset_name"] == "llm-swarm-router.dmg"
    assert info["download_url"] == "https://example/dmg"


def _linux_release(asset_name: str) -> GitHubReleaseInfo:
    return GitHubReleaseInfo(
        version="0.5.0.1",
        prerelease=False,
        html_url="https://example/releases/tag/v0.5.0.1",
        assets=(
            ReleaseAsset(name=asset_name, size=100, download_url="https://example/pkg"),
        ),
    )


def _release_with_both_linux_packages() -> GitHubReleaseInfo:
    return GitHubReleaseInfo(
        version="0.5.3.0",
        prerelease=False,
        html_url="https://example/releases/tag/v0.5.3.0",
        assets=(
            ReleaseAsset("netllm_0.5.3.0_amd64.deb", 1, "https://example/deb"),
            ReleaseAsset("netllm-0.5.3.0-1.x86_64.rpm", 1, "https://example/rpm"),
        ),
    )


def _which_only(*tools: str):
    return lambda name: f"/usr/bin/{name}" if name in tools else None


@pytest.mark.parametrize(
    ("tools", "expected", "hint"),
    [
        (("dpkg",), "netllm_0.5.3.0_amd64.deb", "sudo apt install"),
        (("rpm",), "netllm-0.5.3.0-1.x86_64.rpm", "sudo dnf install"),
        # Debian-family systems can carry the rpm tool; dpkg still decides.
        (("dpkg", "rpm"), "netllm_0.5.3.0_amd64.deb", "sudo apt install"),
        ((), "netllm_0.5.3.0_amd64.deb", "sudo apt install"),
    ],
)
def test_linux_asset_matches_the_machines_package_format(
    tools: tuple[str, ...], expected: str, hint: str
) -> None:
    """A Fedora/RHEL machine used to be handed the .deb and an apt hint."""
    with (
        patch("netllm_core.update.get_upgrade_channel", return_value="linux-systemd"),
        patch("netllm_core.update.shutil.which", side_effect=_which_only(*tools)),
        patch("netllm_core.update.platform.machine", return_value="x86_64"),
    ):
        info = select_asset(_release_with_both_linux_packages())
    assert info["asset_name"] == expected
    assert info["upgrade_hint"].startswith(hint)


def test_linux_package_carries_the_command_that_installs_it() -> None:
    """The OS-package channels used to hand over a file and say nothing.

    Homebrew and source installs both return an upgrade_hint; linux-systemd
    returned the asset with `upgrade_hint: None`, so "click Download" was the
    entirety of the upgrade instructions for a .deb.
    """
    with (
        patch("netllm_core.update.get_upgrade_channel", return_value="linux-systemd"),
        patch("netllm_core.update.platform.machine", return_value="x86_64"),
    ):
        info = select_asset(_linux_release("netllm_0.5.0.1_amd64.deb"))
    assert info["asset_name"] == "netllm_0.5.0.1_amd64.deb"
    assert info["upgrade_hint"] == (
        "sudo apt install ./netllm_0.5.0.1_amd64.deb"
        " && systemctl --user try-restart netllm"
    )


def test_the_install_hint_matches_the_package_format() -> None:
    """.deb and .rpm do not share a command; guessing is worse than silence."""
    with (
        patch("netllm_core.update.get_upgrade_channel", return_value="linux-systemd"),
        patch("netllm_core.update.platform.machine", return_value="x86_64"),
    ):
        rpm = select_asset(_linux_release("netllm-0.5.0.1.x86_64.rpm"))
    assert rpm["upgrade_hint"] == (
        "sudo dnf install ./netllm-0.5.0.1.x86_64.rpm"
        " && systemctl --user try-restart netllm"
    )

    with patch(
        "netllm_core.update.get_upgrade_channel", return_value="windows-service"
    ):
        zipped = select_asset(_linux_release("netllm-0.5.0.1-windows-x64.zip"))
    assert zipped["upgrade_hint"] is None


def test_an_editable_checkout_is_not_offered_an_os_package() -> None:
    """Installing a .deb over an editable checkout is a half-upgrade.

    It replaces the CLI while the imported code stays the working tree. But
    the *lifecycle* answer is unchanged: a systemd unit still starts and stops
    the agent. These are two different questions and two different functions —
    conflating them would stop `netllm start` using systemctl for every
    developer running from a checkout.
    """
    from netllm_core import install_detect

    with (
        patch.object(install_detect, "is_app_bundle", return_value=False),
        patch.object(install_detect, "is_homebrew", return_value=False),
        patch.object(install_detect, "is_linux_systemd", return_value=True),
        patch.object(install_detect, "is_editable_install", return_value=True),
    ):
        # Lifecycle still goes through systemd…
        assert install_detect.get_install_method() == "linux-systemd"
        # …but the upgrade is git, not a package.
        assert install_detect.get_upgrade_channel() == "source"

    with (
        patch.object(install_detect, "is_app_bundle", return_value=False),
        patch.object(install_detect, "is_homebrew", return_value=False),
        patch.object(install_detect, "is_linux_systemd", return_value=True),
        patch.object(install_detect, "is_editable_install", return_value=False),
    ):
        assert install_detect.get_upgrade_channel() == "linux-systemd"


def test_find_sha256_sidecar() -> None:
    assets = (
        ReleaseAsset("llm-swarm-router.dmg", 1, "https://x/dmg"),
        ReleaseAsset("llm-swarm-router.dmg.sha256", 1, "https://x/hash"),
    )
    assert find_sha256_sidecar(assets, "llm-swarm-router.dmg") == "https://x/hash"


@pytest.mark.asyncio
async def test_the_sidecar_fetch_follows_github_redirects() -> None:
    """Release-asset URLs 302 to objects.githubusercontent.com.

    httpx does not follow redirects by default (requests does), so this
    returned None for every release that ships a checksum — and because a
    missing sha256 rendered as nothing at all, the failure was invisible for
    as long as it existed. Asserted on the call, not the outcome: a mock that
    returns 200 regardless would pass either way.
    """
    from netllm_core.update import fetch_sha256_for_asset

    assets = (
        ReleaseAsset("netllm_1.0_amd64.deb", 1, "https://x/deb"),
        ReleaseAsset("netllm_1.0_amd64.deb.sha256", 1, "https://x/deb.sha256"),
    )
    client = AsyncMock()
    response = MagicMock()
    response.status_code = 200
    response.text = f"{_DIGEST}  netllm_1.0_amd64.deb\n"
    client.get.return_value = response

    got = await fetch_sha256_for_asset(client, assets, "netllm_1.0_amd64.deb")

    assert got == _DIGEST
    assert client.get.await_args.kwargs["follow_redirects"] is True


def test_parse_sha256_sidecar_text() -> None:
    text = "abc123  llm-swarm-router.dmg\n"
    assert parse_sha256_sidecar_text(text, "llm-swarm-router.dmg") == "abc123"


def test_verify_sha256(tmp_path) -> None:
    path = tmp_path / "file.bin"
    path.write_bytes(b"hello")
    import hashlib

    digest = hashlib.sha256(b"hello").hexdigest()
    assert verify_sha256(path, digest)


@pytest.mark.asyncio
async def test_fetch_latest_release_skips_prerelease() -> None:
    client = AsyncMock()
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "tag_name": "v0.2.4",
        "prerelease": True,
        "html_url": "https://example",
        "assets": [],
    }
    client.get.return_value = response
    assert await fetch_latest_release(client, force=True) is None


# ------------------------------------------------------------------ release audit
# Asset names below are the ones .github/workflows/release.yml uploads, as
# published on v0.5.2.0. A rename on either side must fail here.

_REL = "https://github.com/matthewdcage/llm-swarm-router/releases"


def _published_release(version: str = "0.5.3.0") -> GitHubReleaseInfo:
    names = [
        "llm-swarm-router.dmg",
        "llm-swarm-router.dmg.sha256",
        f"netllm-{version}-1.x86_64.rpm",
        f"netllm-{version}-1.x86_64.rpm.sha256",
        f"netllm-{version}-windows-x64.zip",
        f"netllm-{version}-windows-x64.zip.sha256",
        "netllm.yaml",
        f"netllm_{version}_amd64.deb",
        f"netllm_{version}_amd64.deb.sha256",
    ]
    return GitHubReleaseInfo(
        version=version,
        prerelease=False,
        html_url=f"{_REL}/tag/v{version}",
        assets=tuple(
            ReleaseAsset(n, 10, f"{_REL}/download/v{version}/{n}") for n in names
        ),
    )


def test_release_workflow_uploads_the_names_the_selector_looks_for() -> None:
    """Pin the selector to release.yml's upload globs, not to a copy of them."""
    from pathlib import Path

    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
    ).read_text()
    for needle in (
        "dist/llm-swarm-router.dmg",
        "dist/llm-swarm-router.dmg.sha256",
        "dist/*.deb.sha256",
        "dist/*.rpm.sha256",
        "dist/netllm-*-windows-x64.zip",
        "dist/netllm-*-windows-x64.zip.sha256",
    ):
        assert needle in workflow, f"release.yml no longer uploads {needle}"


@pytest.mark.parametrize(
    ("channel", "machine", "pkg_tool", "expected"),
    [
        ("app", "arm64", None, "llm-swarm-router.dmg"),
        ("linux-systemd", "x86_64", "dpkg", "netllm_0.5.3.0_amd64.deb"),
        ("linux-systemd", "x86_64", "rpm", "netllm-0.5.3.0-1.x86_64.rpm"),
        ("windows-service", "AMD64", None, "netllm-0.5.3.0-windows-x64.zip"),
        ("windows-zip", "AMD64", None, "netllm-0.5.3.0-windows-x64.zip"),
    ],
)
def test_each_channel_picks_its_published_asset_and_checksum(
    channel: str, machine: str, pkg_tool: str | None, expected: str
) -> None:
    release = _published_release()
    with (
        patch("netllm_core.update.platform.machine", return_value=machine),
        patch(
            "netllm_core.update.shutil.which",
            side_effect=lambda tool: f"/usr/bin/{tool}" if tool == pkg_tool else None,
        ),
    ):
        info = select_asset(release, install_method=channel)
    assert info["asset_name"] == expected
    assert info["download_url"].endswith(f"/v0.5.3.0/{expected}")
    assert find_sha256_sidecar(release.assets, expected).endswith(f"{expected}.sha256")


def test_an_rpm_host_is_not_handed_a_deb() -> None:
    """The .deb is always attached, so it used to win on Fedora/RHEL too —
    with `sudo apt install` as the instruction."""
    with (
        patch("netllm_core.update.platform.machine", return_value="x86_64"),
        patch(
            "netllm_core.update.shutil.which",
            side_effect=lambda tool: "/usr/bin/rpm" if tool == "rpm" else None,
        ),
    ):
        info = select_asset(_published_release(), install_method="linux-systemd")
    assert info["asset_name"].endswith(".x86_64.rpm")
    assert info["upgrade_hint"].startswith("sudo dnf install ./")


def test_arm64_linux_gets_the_release_page_not_an_amd64_package() -> None:
    release = _published_release()
    with patch("netllm_core.update.platform.machine", return_value="aarch64"):
        info = select_asset(release, install_method="linux-systemd")
    assert info["asset_name"] is None
    assert info["download_url"] == release.html_url


def test_windows_portable_zip_is_not_told_to_git_pull() -> None:
    """No service registered + not editable = the portable zip, not a checkout."""
    with (
        patch("netllm_core.update.get_upgrade_channel", return_value="source"),
        patch("netllm_core.update.is_editable_install", return_value=False),
        patch("netllm_core.update.sys.platform", "win32"),
    ):
        info = select_asset(_published_release())
    assert info["asset_name"] == "netllm-0.5.3.0-windows-x64.zip"
    assert info["upgrade_hint"] != "git pull && uv sync"

    with (
        patch("netllm_core.update.get_upgrade_channel", return_value="source"),
        patch("netllm_core.update.is_editable_install", return_value=True),
        patch("netllm_core.update.sys.platform", "win32"),
    ):
        hint = select_asset(_published_release())["upgrade_hint"]
    assert hint == "git pull && uv sync"


def _json_response(status: int, payload: object, headers: dict | None = None):
    response = MagicMock()
    response.status_code = status
    response.headers = headers or {}
    response.json.return_value = payload
    return response


def _release_json(tag: str) -> dict:
    rel = _published_release(tag.lstrip("v"))
    return {
        "tag_name": tag,
        "prerelease": False,
        "html_url": rel.html_url,
        "assets": [
            {"name": a.name, "size": a.size, "browser_download_url": a.download_url}
            for a in rel.assets
        ],
    }


async def _check(current: str, client) -> dict:  # noqa: ANN001
    from netllm_core.update import build_update_check_payload

    with (
        patch("netllm_core.update.get_version", return_value=current),
        patch("netllm_core.update.get_upgrade_channel", return_value="linux-systemd"),
        patch("netllm_core.update.get_install_method", return_value="linux-systemd"),
        patch("netllm_core.update.platform.machine", return_value="x86_64"),
        patch("netllm_core.update.shutil.which", return_value="/usr/bin/dpkg"),
    ):
        return await build_update_check_payload(client, force=True)


@pytest.mark.asyncio
async def test_installed_0_5_2_0_is_offered_0_5_3_0_with_its_checksum() -> None:
    sidecar = MagicMock(status_code=200, text=f"{_DIGEST}  netllm_0.5.3.0_amd64.deb\n")
    client = AsyncMock()
    client.get.side_effect = [_json_response(200, _release_json("v0.5.3.0")), sidecar]

    payload = await _check("0.5.2.0", client)

    assert payload["error"] is None
    assert payload["update_available"] is True
    assert payload["latest"] == "0.5.3.0"
    assert payload["asset_name"] == "netllm_0.5.3.0_amd64.deb"
    assert payload["sha256"] == _DIGEST
    assert payload["can_auto_install"] is False  # only the /Applications app


@pytest.mark.asyncio
async def test_same_version_is_up_to_date() -> None:
    sidecar = MagicMock(status_code=200, text=f"{_DIGEST}  netllm_0.5.3.0_amd64.deb\n")
    client = AsyncMock()
    client.get.side_effect = [_json_response(200, _release_json("v0.5.3.0")), sidecar]
    payload = await _check("0.5.3.0", client)
    assert payload["update_available"] is False
    assert payload["error"] is None


@pytest.mark.asyncio
async def test_a_network_failure_is_a_message_not_a_500() -> None:
    import httpx

    client = AsyncMock()
    client.get.side_effect = httpx.ConnectError("no route to host")
    payload = await _check("0.5.2.0", client)
    assert payload["update_available"] is False
    assert "Could not reach GitHub" in payload["error"]


@pytest.mark.asyncio
async def test_rate_limit_says_rate_limit() -> None:
    import time as _time

    client = AsyncMock()
    client.get.return_value = _json_response(
        403,
        {"message": "API rate limit exceeded"},
        {
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": str(int(_time.time()) + 600),
        },
    )
    payload = await _check("0.5.2.0", client)
    assert payload["update_available"] is False
    assert payload["error"].startswith("GitHub API rate limit reached")


@pytest.mark.asyncio
async def test_unreadable_release_json_degrades() -> None:
    bad = MagicMock(status_code=200, headers={})
    bad.json.side_effect = ValueError("not json")
    client = AsyncMock()
    client.get.return_value = bad
    payload = await _check("0.5.2.0", client)
    assert payload["error"] == "GitHub returned an unreadable release response"


# ------------------------------------------------- released, not yet downloadable
# release.yml attaches packages minutes after the release is public. A check in
# that gap used to say "update available" and link the release page, and cached
# that answer for 15 minutes.


def _release_json_published(minutes_ago: float, drop: tuple[str, ...]) -> dict:
    from datetime import datetime, timedelta

    data = _release_json("v0.5.3.0")
    published = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    data["published_at"] = published.strftime("%Y-%m-%dT%H:%M:%SZ")
    data["assets"] = [a for a in data["assets"] if not a["name"].endswith(drop)]
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drop",
    [(".deb", ".rpm", ".deb.sha256", ".rpm.sha256"), (".deb.sha256",)],
    ids=["no package", "package without its checksum"],
)
@pytest.mark.parametrize(
    ("minutes_ago", "pending"), [(2, "preparing"), (7 * 60, "missing")]
)
async def test_a_release_without_its_package_is_pending_not_available(
    drop: tuple[str, ...], minutes_ago: float, pending: str
) -> None:
    data = _release_json_published(minutes_ago, drop)
    client = AsyncMock()
    client.get.return_value = _json_response(200, data)
    payload = await _check("0.5.2.0", client)
    assert payload["update_available"] is False
    assert payload["update_pending"] == pending
    assert payload["latest"] == "0.5.3.0"
    # The manual route: the page, never a package that cannot be verified.
    assert payload["download_url"] == data["html_url"]
    assert payload["asset_name"] is None
    assert payload["sha256"] is None
    assert payload["error"] is None


@pytest.mark.asyncio
async def test_an_asset_still_uploading_is_not_there_yet() -> None:
    data = _release_json_published(2, ())
    for asset in data["assets"]:
        asset["state"] = "open" if asset["name"].endswith(".deb") else "uploaded"
    client = AsyncMock()
    client.get.return_value = _json_response(200, data)
    # `_check` reports dpkg and (through the same stub) rpm; the rpm must not
    # stand in for a .deb on a dpkg host, so drop it.
    data["assets"] = [a for a in data["assets"] if ".rpm" not in a["name"]]
    payload = await _check("0.5.2.0", client)
    assert payload["update_available"] is False
    assert payload["update_pending"] == "preparing"


@pytest.mark.asyncio
async def test_a_pending_release_is_looked_up_again_before_the_next_poll() -> None:
    """The dashboard re-checks after 10 minutes without `force`; a 15-minute
    cache of "not attached yet" would have hidden the package from it."""
    import time as _time

    from netllm_core import update

    client = AsyncMock()
    client.get.return_value = _json_response(
        200, _release_json_published(2, (".deb", ".rpm"))
    )
    await _check("0.5.2.0", client)
    assert update._RELEASE_CACHE["expires_at"] <= _time.time() + 300


@pytest.mark.asyncio
async def test_a_complete_release_is_not_pending() -> None:
    sidecar = MagicMock(status_code=200, text=f"{_DIGEST}  netllm_0.5.3.0_amd64.deb\n")
    client = AsyncMock()
    client.get.side_effect = [
        _json_response(200, _release_json_published(2, ())),
        sidecar,
    ]
    payload = await _check("0.5.2.0", client)
    assert payload["update_available"] is True
    assert payload["update_pending"] is None


@pytest.mark.parametrize(
    ("channel", "machine"),
    [("homebrew", "x86_64"), ("source", "x86_64"), ("linux-systemd", "aarch64")],
)
def test_an_install_that_never_gets_a_package_is_never_pending(
    channel: str, machine: str
) -> None:
    """Nothing is being prepared for these, so the release itself is the news."""
    from dataclasses import replace

    from netllm_core.update import pending_state

    release = replace(_published_release(), assets=())
    with (
        patch("netllm_core.update.platform.machine", return_value=machine),
        patch("netllm_core.update.sys.platform", "linux"),
    ):
        info = select_asset(release, install_method=channel)
    assert pending_state(release, info) is None


def test_pending_timings_agree_on_every_surface() -> None:
    """Core, the dashboard and the macOS app each state these numbers."""
    import re
    from pathlib import Path

    from netllm_core import update

    root = Path(__file__).resolve().parents[1]
    swift = (
        root / "apps/netllm-mac/Sources/Updater/UpdateController.swift"
    ).read_text()
    js = (
        root / "packages/netllm-agent/src/netllm_agent/static/dashboard.js"
    ).read_text()

    def number(pattern: str, text: str) -> int:
        match = re.search(pattern + r"[^=\n]*= (\d+)", text)
        assert match, pattern
        return int(match.group(1))

    assert number("let pendingWindowSeconds", swift) == update.PENDING_WINDOW_SECONDS
    recheck = number("let pendingPollIntervalSeconds", swift)
    assert number("const UPDATE_PENDING_POLL_MS", js) == recheck * 1000
    assert number("let pollIntervalSeconds", swift) * 1000 == number(
        "const UPDATE_POLL_MS", js
    )
    assert update._PENDING_CACHE_TTL_SECONDS < recheck


@pytest.mark.asyncio
async def test_a_sidecar_that_is_not_a_digest_is_not_reported_as_one() -> None:
    from netllm_core.update import fetch_sha256_for_asset

    release = _published_release()
    client = AsyncMock()
    client.get.return_value = MagicMock(status_code=200, text="<!DOCTYPE html><html>")
    assert (
        await fetch_sha256_for_asset(client, release.assets, "llm-swarm-router.dmg")
        is None
    )


def test_verify_sha256_refuses_a_mismatch_and_an_empty_expectation(tmp_path) -> None:
    path = tmp_path / "pkg.deb"
    path.write_bytes(b"payload")
    assert not verify_sha256(path, _DIGEST)
    assert not verify_sha256(path, "")
    assert not verify_sha256(path, "not-hex")


def test_app_auto_install_needs_a_dmg_and_a_checksum() -> None:
    """download_url falls back to the release page, so it used to make
    can_auto_install true for a release with no DMG at all."""
    import asyncio

    from netllm_core.update import build_update_check_payload

    data = _release_json("v0.5.3.0")
    data["assets"] = [
        a for a in data["assets"] if not a["name"].startswith("llm-swarm")
    ]
    client = AsyncMock()
    client.get.return_value = _json_response(200, data)
    with (
        patch("netllm_core.update.get_version", return_value="0.5.2.0"),
        patch("netllm_core.update.get_upgrade_channel", return_value="app"),
        patch("netllm_core.update.get_install_method", return_value="app"),
        patch("netllm_core.update.can_applications_auto_install", return_value=True),
    ):
        payload = asyncio.run(build_update_check_payload(client, force=True))
    assert payload["download_url"] == data["html_url"]
    assert payload["can_auto_install"] is False


# ------------------------------------------------------------ the release workflow


def _check_release_assets(tmp_path, names: list[str]):  # noqa: ANN001, ANN202
    """Run the workflow's check against a stub `gh` that lists `names`."""
    import os
    import subprocess
    from pathlib import Path

    stub = tmp_path / "gh"
    listing = "\n".join(names)
    stub.write_text(f"#!/usr/bin/env bash\ncat <<'LIST'\n{listing}\nLIST\n")
    stub.chmod(0o755)
    summary = tmp_path / "summary.md"
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["bash", str(root / "packaging/scripts/check-release-assets.sh"), "v0.5.3.0"],
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_RUN_ID": "42",
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, summary


@pytest.mark.skipif(sys.platform == "win32", reason="bash workflow script")
def test_a_release_that_lost_its_mac_build_fails_the_run(tmp_path) -> None:  # noqa: ANN001
    names = [a.name for a in _published_release().assets]
    result, _ = _check_release_assets(tmp_path, names)
    assert result.returncode == 0, result.stdout + result.stderr

    # v0.5.3.3: build-macos was cancelled for want of a runner.
    lost = [n for n in names if not n.startswith("llm-swarm-router")]
    result, summary = _check_release_assets(tmp_path, lost)
    assert result.returncode == 1
    assert "::error" in result.stdout
    assert "llm-swarm-router.dmg, llm-swarm-router.dmg.sha256" in result.stdout
    assert "gh run rerun 42 --failed" in summary.read_text()


def test_the_release_workflow_checks_assets_even_after_a_cancelled_build() -> None:
    from pathlib import Path

    import yaml

    workflow = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
        ).read_text()
    )
    job = workflow["jobs"]["verify-release-assets"]
    assert job["if"].startswith("always()")
    assert {"build-macos", "build-linux", "build-windows"} <= set(job["needs"])
