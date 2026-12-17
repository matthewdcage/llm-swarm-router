"""Basalt as a first-class local provider (jesdga Basalt runtime)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import get_args

import pytest
from netllm_core.local_providers import LOCAL_PROVIDERS, api_key_env_for
from netllm_core.models import (
    Backend,
    BackendOverride,
    ProviderId,
    infer_api_format,
)
from netllm_core.platform import default_discovery_providers
from netllm_discovery.basalt import fetch_basalt_loaded, probe_basalt_identity

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "basalt"


def _fixture(name: str) -> dict:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def test_basalt_fixture_contracts() -> None:
    health = _fixture("health-loaded.json")
    assert health["service"] == "basalt"
    assert health["loaded"] is True
    models = _fixture("models-loaded.json")
    assert models["data"][0]["id"] == "Qwen4-35B-A3B-Basalt-MXFP8"
    assert models["data"][0]["status"]["value"] == "loaded"


def test_basalt_is_a_provider_id() -> None:
    assert "basalt" in get_args(ProviderId)
    assert "basalt" in LOCAL_PROVIDERS


def test_basalt_spec_shape() -> None:
    spec = LOCAL_PROVIDERS["basalt"]
    assert spec.display_name == "Basalt"
    assert spec.default_ports == (8080,)
    assert "linux" in spec.platforms
    assert "darwin" not in spec.platforms
    assert spec.port_env == "BASALT_PORT"
    assert spec.api_key_env == "BASALT_API_KEY"
    assert api_key_env_for("basalt") == "BASALT_API_KEY"


def test_backend_accepts_basalt_as_openai_compatible() -> None:
    backend = Backend(id="bs", base_url="http://127.0.0.1:1920/v1", provider="basalt")
    assert backend.provider == "basalt"
    assert backend.api_format == "openai"
    assert infer_api_format("basalt") == "openai"
    assert (
        BackendOverride(base_url="http://127.0.0.1:1920/v1", provider="basalt").provider
        == "basalt"
    )


def test_basalt_in_default_discovery_on_linux() -> None:
    if sys.platform != "linux":
        pytest.skip("basalt spec is linux-only")
    assert "basalt" in default_discovery_providers()


@pytest.mark.asyncio
async def test_probe_basalt_identity_matches_service_field() -> None:
    class FakeResp:
        status_code = 200

        def json(self):
            return {"status": "ok", "service": "basalt", "loaded": True}

    class FakeClient:
        async def get(self, url, **kwargs):
            return FakeResp()

    assert await probe_basalt_identity("http://127.0.0.1:1920/v1", FakeClient()) is True
    assert await fetch_basalt_loaded("http://127.0.0.1:1920/v1", FakeClient()) is True


@pytest.mark.asyncio
async def test_probe_basalt_identity_rejects_strata_health() -> None:
    class FakeResp:
        status_code = 200

        def json(self):
            # Strata's /health has no `service` field.
            return {"status": "ok", "loaded": True}

    class FakeClient:
        async def get(self, url, **kwargs):
            return FakeResp()

    assert (
        await probe_basalt_identity("http://127.0.0.1:8095/v1", FakeClient()) is False
    )
    # fetch_basalt_loaded only needs the `loaded` key (same shape as Strata's),
    # so it still reports load state for a Strata-shaped /health; the identity
    # gate above is what keeps the two providers apart on a shared port.
    assert await fetch_basalt_loaded("http://127.0.0.1:8095/v1", FakeClient()) is True


@pytest.mark.asyncio
async def test_classify_prefers_basalt_over_strata_on_shared_port() -> None:
    """Basalt's /health also carries `loaded`, so Strata's probe would match it;
    the classifier must try Basalt's `service` fingerprint first."""
    from unittest.mock import AsyncMock, patch

    from netllm_core.models import NetllmConfig
    from netllm_discovery.local import _classify_provider_at_url

    cfg = NetllmConfig()
    cfg.discovery.providers = ["strata", "basalt"]
    client = AsyncMock()
    client.get = AsyncMock(
        return_value=type(
            "R",
            (),
            {
                "status_code": 200,
                "json": lambda self: {
                    "status": "ok",
                    "loaded": True,
                    "service": "basalt",
                },
            },
        )()
    )
    with patch(
        "netllm_discovery.local.probe_omlx_admin",
        new_callable=AsyncMock,
        return_value=None,
    ):
        pid = await _classify_provider_at_url(
            "http://127.0.0.1:8080/v1", client, {"strata", "basalt"}, cfg
        )
    assert pid == "basalt"


def test_parse_basalt_state_tags_engine() -> None:
    from netllm_discovery.engine_state import parse_basalt_state

    health = _fixture("health-loaded.json")
    models = _fixture("models-loaded.json")
    rows = parse_basalt_state(health, models)
    assert rows, "expected one model state row"
    assert all(r.engine == "basalt" for r in rows)
    assert rows[0].model == "Qwen4-35B-A3B-Basalt-MXFP8"
    assert rows[0].loaded is True
