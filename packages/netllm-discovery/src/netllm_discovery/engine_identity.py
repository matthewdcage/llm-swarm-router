"""Engine build identity: which version (and quantization) is serving.

Benchmarks and passive speed samples are only comparable within one engine
build, so the settings fingerprint (``netllm_core.model_profile``) hashes the
engine version. This module finds that version. Every probe is a read-only
GET with a short timeout that never raises; a failed probe is "unknown" and
leaves whatever was known before in place.

Version / quantization sources, by engine:

- Ollama: ``GET /api/version`` ``version``; quantization from ``/api/ps``
  ``details.quantization_level`` (engine_state).
- vLLM: ``GET /version`` ``version``; no quantization.
- llama.cpp: ``GET /props`` ``build_info``; quantization from ``model_ftype``
  or the GGUF file name.
- SGLang: ``GET /server_info`` ``version`` and ``quantization``.
- oMLX: ``/api/status`` ``version`` (engine_state); no quantization.
- LM Studio: no version endpoint; quantization from ``/api/v0/models``
  (engine_state).
- Strata, Basalt: ``/health`` ``version`` if a build adds one (engine_state).

llama.cpp and SGLang are not first-class providers: they are configured as
``custom`` (or ``vllm``) backends, so the sniff for them runs for those.
Pure ``parse_*`` functions are separate from the fetch so they test against
captured replies.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from netllm_discovery.engine_state import service_root

logger = logging.getLogger(__name__)

__all__ = [
    "EngineIdentity",
    "EngineIdentityCache",
    "clean_identity_text",
    "parse_llamacpp_props",
    "parse_ollama_version",
    "parse_sglang_server_info",
    "parse_vllm_version",
    "probe_engine_identity",
]

_PROBE_TIMEOUT_S = 1.5
# Matches the wire cap on string fields in ``model_state.state_from_wire``.
_MAX_LEN = 64
# An engine only changes build when it is restarted, so a known version is
# re-read every few minutes; an unanswered probe retries sooner.
IDENTITY_TTL_S = 300.0
IDENTITY_RETRY_S = 60.0


@dataclass(frozen=True)
class EngineIdentity:
    """What one backend says about its build. ``""`` = the engine cannot say."""

    version: str = ""
    # Engine-wide quantization, for engines that serve one model (llama.cpp,
    # SGLang). Per-model quantization rides on the ``ModelState`` rows.
    quantization: str = ""

    def __bool__(self) -> bool:
        return bool(self.version or self.quantization)


def clean_identity_text(value: Any) -> str:
    """A version/quantization string safe to hash and put on the wire."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return str(value).strip()[:_MAX_LEN]


# -- parsers -------------------------------------------------------------------


def parse_ollama_version(body: Any) -> EngineIdentity:
    """``GET /api/version`` → ``{"version": "0.5.1"}``."""
    if not isinstance(body, dict):
        return EngineIdentity()
    return EngineIdentity(version=clean_identity_text(body.get("version")))


def parse_vllm_version(body: Any) -> EngineIdentity:
    """``GET /version`` → ``{"version": "0.6.3"}``."""
    return parse_ollama_version(body)


def parse_llamacpp_props(body: Any) -> EngineIdentity:
    """llama-server ``GET /props``.

    ``build_info`` is ``b<build number>-<commit>``. ``model_ftype`` (newer
    builds) names the file type, e.g. ``MOSTLY_Q4_K_M``; older builds only
    have the GGUF file name in ``model_path``, whose ``-Q4_K_M`` suffix is
    the usual convention. A reply with neither is not llama.cpp.
    """
    if not isinstance(body, dict):
        return EngineIdentity()
    version = clean_identity_text(body.get("build_info"))
    quant = clean_identity_text(body.get("model_ftype"))
    if not quant:
        path = str(body.get("model_path") or "")
        stem = path.replace("\\", "/").rsplit("/", 1)[-1]
        if stem.lower().endswith(".gguf"):
            tail = stem[: -len(".gguf")].rsplit("-", 1)[-1]
            if tail[:1].upper() in ("Q", "I", "F", "B") and any(
                ch.isdigit() for ch in tail
            ):
                quant = clean_identity_text(tail)
    return EngineIdentity(version=version, quantization=quant)


def parse_sglang_server_info(body: Any) -> EngineIdentity:
    """SGLang ``GET /server_info`` (``/get_server_info`` is the old alias).

    ``version`` is the package version; ``quantization`` is the launch
    argument (null for an unquantized checkpoint).
    """
    if not isinstance(body, dict):
        return EngineIdentity()
    return EngineIdentity(
        version=clean_identity_text(body.get("version")),
        quantization=clean_identity_text(body.get("quantization")),
    )


# -- fetch ---------------------------------------------------------------------


async def _get_json(client: httpx.AsyncClient, url: str, headers: Any) -> Any:
    try:
        resp = await client.get(url, timeout=_PROBE_TIMEOUT_S, headers=headers)
    except Exception as exc:
        logger.debug("engine identity probe %s failed: %s", url, exc)
        return None
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


async def _sniff_custom(
    client: httpx.AsyncClient, root: str, headers: Any
) -> EngineIdentity:
    """llama.cpp then SGLang, for backends of unknown engine."""
    ident = parse_llamacpp_props(await _get_json(client, f"{root}/props", headers))
    if ident:
        return ident
    for path in ("/server_info", "/get_server_info"):
        ident = parse_sglang_server_info(
            await _get_json(client, f"{root}{path}", headers)
        )
        if ident:
            return ident
    return EngineIdentity()


async def probe_engine_identity(
    provider: str,
    base_url: str,
    client: httpx.AsyncClient,
    *,
    api_key: str = "",
) -> EngineIdentity | None:
    """One backend's build identity, or ``None`` when nothing answered.

    Never raises, never infers. Providers whose version already arrives with
    the state poll (oMLX, Strata, Basalt) or that have none (LM Studio) are
    not probed here.
    """
    root = service_root(base_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    try:
        if provider == "ollama":
            ident = parse_ollama_version(
                await _get_json(client, f"{root}/api/version", headers)
            )
        elif provider == "vllm":
            ident = parse_vllm_version(
                await _get_json(client, f"{root}/version", headers)
            )
            if not ident:
                # SGLang is commonly pinned as a vllm-compatible backend.
                ident = await _sniff_custom(client, root, headers)
        elif provider == "custom":
            ident = await _sniff_custom(client, root, headers)
        else:
            return None
    except Exception as exc:  # defensive: a probe must never break the poll
        logger.debug("engine identity %s failed: %s", base_url, exc)
        return None
    return ident or None


class EngineIdentityCache:
    """Last known identity per backend, refreshed on a slow clock.

    The state poll runs every few seconds; the engine's build does not change
    between restarts. ``due`` says when a probe is worth making, ``record``
    stores the outcome, and a failed probe keeps the last good identity (a
    flaky probe must not flip the fingerprint to "no version" and back).
    Keyed by base URL too, so repointing a backend re-probes at once.
    """

    def __init__(
        self,
        ttl_s: float = IDENTITY_TTL_S,
        retry_s: float = IDENTITY_RETRY_S,
        clock: Any = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._retry_s = retry_s
        self._clock = clock
        # backend_id -> (base_url, checked_at, identity | None)
        self._rows: dict[str, tuple[str, float, EngineIdentity | None]] = {}

    def due(self, backend_id: str, base_url: str) -> bool:
        row = self._rows.get(backend_id)
        if row is None or row[0] != base_url:
            return True
        wait = self._ttl_s if row[2] else self._retry_s
        return self._clock() - row[1] >= wait

    def record(
        self, backend_id: str, base_url: str, identity: EngineIdentity | None
    ) -> EngineIdentity | None:
        row = self._rows.get(backend_id)
        kept = row[2] if row is not None and row[0] == base_url else None
        stored = identity or kept
        self._rows[backend_id] = (base_url, self._clock(), stored)
        return stored

    def get(self, backend_id: str) -> EngineIdentity | None:
        row = self._rows.get(backend_id)
        return row[2] if row is not None else None

    def forget(self, backend_id: str) -> None:
        self._rows.pop(backend_id, None)
