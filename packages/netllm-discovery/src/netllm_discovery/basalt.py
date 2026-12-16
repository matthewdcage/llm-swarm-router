"""Basalt-specific discovery helpers (jesdga Basalt runtime).

Basalt serves OpenAI + Anthropic compatible APIs from `basalt serve`. Its
/health payload carries a `service` field ("basalt") that Strata's /health
does not, which is the fingerprint that disambiguates the two on the shared
default port 8080.
"""

from __future__ import annotations

from typing import Any

import httpx

from netllm_discovery.strata import service_root_from_v1_base


async def probe_basalt_identity(
    base_url: str,
    client: httpx.AsyncClient,
    *,
    api_key: str | None = None,
    timeout_s: float = 2.0,
) -> bool:
    """True when the server root identifies as Basalt (GET /health, service key)."""
    root = service_root_from_v1_base(base_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        resp = await client.get(f"{root}/health", headers=headers, timeout=timeout_s)
        if resp.status_code != 200:
            return False
        data = resp.json()
        return isinstance(data, dict) and data.get("service") == "basalt"
    except Exception:
        return False


async def fetch_basalt_loaded(
    base_url: str,
    client: httpx.AsyncClient,
    *,
    api_key: str | None = None,
    timeout_s: float = 2.0,
) -> bool | None:
    """Return load state from /health, or None when not Basalt / unreachable."""
    root = service_root_from_v1_base(base_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        resp = await client.get(f"{root}/health", headers=headers, timeout=timeout_s)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or "loaded" not in data:
            return None
        return bool(data.get("loaded"))
    except Exception:
        return None
