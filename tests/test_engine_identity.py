"""Engine build identity (version, quantization) and the profile fingerprint.

Benchmarks from two engine builds must not share a fingerprint. Each probe is
tested against the response shape its engine documents (``tests/fixtures/
engine_identity/``), through an httpx mock transport; none may raise.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from netllm_core.model_profile import (
    BenchRun,
    ModelProfile,
    ProfileStore,
    settings_fingerprint,
)
from netllm_core.model_state import ModelState, ModelStateStore, state_from_wire
from netllm_core.models import Backend, NetllmConfig
from netllm_discovery.engine_identity import (
    EngineIdentity,
    EngineIdentityCache,
    parse_llamacpp_props,
    parse_ollama_version,
    parse_sglang_server_info,
    parse_vllm_version,
    probe_engine_identity,
)
from netllm_discovery.engine_state import (
    parse_lmstudio_models,
    parse_ollama_ps,
    parse_omlx_state,
    parse_strata_state,
)

FIX = Path(__file__).parent / "fixtures" / "engine_identity"


def fx(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def client_for(routes: dict[str, Any], seen: list[str] | None = None):
    """An httpx client answering ``routes`` (path → JSON body), 404 otherwise."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url.path)
        body = routes.get(request.url.path)
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ------------------------------------------------------------------ parsers


def test_ollama_version_and_quantization() -> None:
    assert parse_ollama_version(fx("ollama-version.json")).version == "0.5.1"
    rows = parse_ollama_ps(fx("ollama-ps.json"))
    assert rows[0].quantization == "Q4_0"


def test_lmstudio_reports_quantization_but_no_version() -> None:
    rows = {r.model: r for r in parse_lmstudio_models(fx("lmstudio-models-v0.json"))}
    assert rows["meta-llama-3.1-8b-instruct"].quantization == "Q4_K_M"
    assert rows["qwen2-vl-7b-instruct"].quantization == "4bit"
    assert all(r.engine_version == "" for r in rows.values())


def test_lmstudio_v1_quantization_object() -> None:
    rows = parse_lmstudio_models(
        {
            "data": [
                {"id": "m", "quantization": {"name": "Q5_K_M", "bits_per_weight": 5}}
            ]
        }
    )
    assert rows[0].quantization == "Q5_K_M"


def test_vllm_version() -> None:
    assert parse_vllm_version(fx("vllm-version.json")).version == "0.11.0"


def test_llamacpp_build_info_and_quantization_from_path() -> None:
    ident = parse_llamacpp_props(fx("llamacpp-props.json"))
    assert ident == EngineIdentity(version="b4567-1a2b3c4", quantization="Q4_K_M")


def test_llamacpp_prefers_ftype() -> None:
    ident = parse_llamacpp_props(fx("llamacpp-props-ftype.json"))
    assert ident.version == "b6000-deadbee" and ident.quantization == "MOSTLY_Q8_0"


def test_sglang_server_info() -> None:
    ident = parse_sglang_server_info(fx("sglang-server-info.json"))
    assert ident == EngineIdentity(version="0.5.2", quantization="fp8")
    assert parse_sglang_server_info({"version": "0.5.2", "quantization": None}) == (
        EngineIdentity(version="0.5.2")
    )


def test_omlx_version_from_status_payload() -> None:
    rows = parse_omlx_state(
        status={"version": "0.8.6rc2", "loaded_models": ["m"], "active_requests": 0}
    )
    assert rows and rows[0].engine_version == "0.8.6rc2"
    assert parse_omlx_state(status={"loaded_models": ["m"]})[0].engine_version == ""


def test_strata_reads_version_only_if_present() -> None:
    models = {"data": [{"id": "a", "state": "loaded"}]}
    assert parse_strata_state({"loaded": True}, models)[0].engine_version == ""
    assert (
        parse_strata_state({"loaded": True, "version": "0.2.1"}, models)[
            0
        ].engine_version
        == "0.2.1"
    )


@pytest.mark.parametrize(
    "parser",
    [
        parse_ollama_version,
        parse_vllm_version,
        parse_llamacpp_props,
        parse_sglang_server_info,
    ],
)
@pytest.mark.parametrize(
    "body", [None, "x", [], 7, {}, {"version": {"a": 1}}, {"version": True}]
)
def test_parsers_never_raise_on_odd_bodies(parser: Any, body: Any) -> None:
    assert not parser(body)


def test_version_text_is_capped_for_the_wire() -> None:
    assert len(parse_ollama_version({"version": "v" * 500}).version) == 64


# ------------------------------------------------------------------- probes


@pytest.mark.asyncio
async def test_probe_ollama_vllm_llamacpp_sglang() -> None:
    async with client_for({"/api/version": fx("ollama-version.json")}) as c:
        got = await probe_engine_identity("ollama", "http://h:11434/v1", c)
    assert got and got.version == "0.5.1"

    async with client_for({"/version": fx("vllm-version.json")}) as c:
        got = await probe_engine_identity("vllm", "http://h:8000/v1", c)
    assert got and got.version == "0.11.0"

    async with client_for({"/props": fx("llamacpp-props.json")}) as c:
        got = await probe_engine_identity("custom", "http://h:8080/v1", c)
    assert got and got.version == "b4567-1a2b3c4" and got.quantization == "Q4_K_M"

    async with client_for({"/server_info": fx("sglang-server-info.json")}) as c:
        got = await probe_engine_identity("custom", "http://h:30000", c)
    assert got and got.version == "0.5.2" and got.quantization == "fp8"


@pytest.mark.asyncio
async def test_probe_sglang_pinned_as_vllm_and_old_alias() -> None:
    async with client_for({"/get_server_info": fx("sglang-server-info.json")}) as c:
        got = await probe_engine_identity("vllm", "http://h:30000/v1", c)
    assert got and got.version == "0.5.2"


@pytest.mark.asyncio
async def test_probe_says_none_when_nothing_answers_or_engine_has_no_endpoint() -> None:
    seen: list[str] = []
    async with client_for({}, seen) as c:
        assert await probe_engine_identity("ollama", "http://h/v1", c) is None
        assert await probe_engine_identity("custom", "http://h/v1", c) is None
        seen.clear()
        # LM Studio, oMLX, Strata: no identity endpoint, nothing is requested.
        for provider in ("lmstudio", "omlx", "strata", "basalt", "freetoken"):
            assert await probe_engine_identity(provider, "http://h/v1", c) is None
        assert seen == []


@pytest.mark.asyncio
async def test_probe_never_raises_on_transport_error_or_bad_json() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as c:
        assert await probe_engine_identity("ollama", "http://h/v1", c) is None
        assert await probe_engine_identity("custom", "http://h/v1", c) is None

    bad = httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))
    async with httpx.AsyncClient(transport=bad) as c:
        assert await probe_engine_identity("vllm", "http://h/v1", c) is None


@pytest.mark.asyncio
async def test_probe_sends_the_api_key() -> None:
    auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={"version": "1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await probe_engine_identity("vllm", "http://h/v1", c, api_key="k")
    assert auth == ["Bearer k"]


# -------------------------------------------------------------------- cache


def test_cache_probes_on_a_slow_clock_and_keeps_last_good() -> None:
    now = [1000.0]
    cache = EngineIdentityCache(ttl_s=300, retry_s=60, clock=lambda: now[0])
    assert cache.due("b", "http://x")
    cache.record("b", "http://x", EngineIdentity(version="1"))
    assert not cache.due("b", "http://x")
    now[0] += 299
    assert not cache.due("b", "http://x")
    now[0] += 2
    assert cache.due("b", "http://x")
    # A failed probe keeps the old build rather than flipping to "unknown".
    kept = cache.record("b", "http://x", None)
    assert kept == EngineIdentity(version="1") and cache.get("b") == kept
    # Repointing the backend re-probes at once and does not inherit the old build.
    assert cache.due("b", "http://other")
    assert cache.record("b", "http://other", None) is None


def test_cache_retries_an_unanswered_backend_sooner() -> None:
    now = [0.0]
    cache = EngineIdentityCache(ttl_s=300, retry_s=60, clock=lambda: now[0])
    cache.record("b", "http://x", None)
    now[0] += 61
    assert cache.due("b", "http://x")


# --------------------------------------------------------------- the store


def test_store_stamps_every_row_and_keeps_per_model_quantization() -> None:
    store = ModelStateStore()
    store.apply_probe(
        "b",
        [
            ModelState(backend_id="", model="a", engine="ollama", quantization="Q4_0"),
            ModelState(backend_id="", model="c", engine="ollama"),
        ],
        authoritative=False,
    )
    store.note_engine_identity("b", "0.5.1", "Q8_0")
    a, c = store.get("b", "a"), store.get("b", "c")
    assert a.engine_version == c.engine_version == "0.5.1"
    assert a.quantization == "Q4_0", "the model's own quantization wins"
    assert c.quantization == "Q8_0"
    store.note_engine_identity("b", "", "")
    assert store.get("b", "a").engine_version == "0.5.1", "empty changes nothing"


def test_quantization_rides_the_wire_additively() -> None:
    row = ModelState(backend_id="b", model="m", engine_version="1", quantization="Q4")
    wire = row.to_wire()
    assert wire["engine_version"] == "1" and wire["quantization"] == "Q4"
    assert state_from_wire(wire).quantization == "Q4"
    # An older peer's row (no key) still parses; an unset field is not sent.
    assert state_from_wire({"model": "m"}).quantization == ""
    assert "quantization" not in ModelState(backend_id="b", model="m").to_wire()


# -------------------------------------------------------------- fingerprint


def test_fingerprint_differs_across_engine_builds_and_quantizations() -> None:
    s = {"context_len": 32768}
    v1 = settings_fingerprint("ollama", "0.5.1", "q", s)
    assert v1 == settings_fingerprint("ollama", "0.5.1", "q", s)
    assert v1 != settings_fingerprint("ollama", "0.5.2", "q", s)
    assert v1 != settings_fingerprint("ollama", "", "q", s), "unknown ≠ a version"
    assert v1 != settings_fingerprint(
        "ollama", "0.5.1", "q", {**s, "quantization": "Q4_0"}
    )


def test_new_engine_build_marks_the_old_profile_stale(tmp_path: Path) -> None:
    store = ProfileStore(tmp_path / "profiles.json")
    old = settings_fingerprint("ollama", "0.5.1", "q", {})
    new = settings_fingerprint("ollama", "0.6.0", "q", {})
    store.put(
        ModelProfile(
            engine="ollama", model="q", fingerprint=old, engine_version="0.5.1"
        )
    )
    assert store.current("ollama", "q", old).stale is False
    cur = store.current("ollama", "q", new)
    assert cur.stale is True and cur.engine_version == "0.5.1"


# ------------------------------------------------------------------ service

OLLAMA = Backend(id="ollama", base_url="http://127.0.0.1:11434/v1", provider="ollama")


def _service(backend: Backend = OLLAMA):
    from netllm_agent.service import AgentService
    from netllm_core.machine_profile import gather_machine_profile

    svc = AgentService(NetllmConfig())
    svc.pool.set_backends([backend.model_copy(deep=True)])
    svc._machine_profile = gather_machine_profile(
        system="Linux", machine="x86_64", run=lambda cmd: None, read=lambda p: None
    )
    svc._machine_profile.on_ac_power = True
    svc._machine_ac_checked = time.monotonic()
    return svc


def _fake_poll_engine(version: list[str], probes: list[str]):
    """Patch targets for the two probes the poll loop makes."""

    async def fake_state(provider, base_url, client, *, api_key=""):
        return [
            ModelState(
                backend_id="",
                model="q",
                engine="ollama",
                loaded=True,
                quantization="Q4_K_M",
            )
        ]

    async def fake_identity(provider, base_url, client, *, api_key=""):
        probes.append(base_url)
        return EngineIdentity(version=version[0]) if version[0] else None

    return fake_state, fake_identity


@pytest.mark.asyncio
async def test_poll_stamps_version_and_probes_on_a_slow_clock() -> None:
    svc = _service()
    version, probes = ["0.5.1"], []
    fake_state, fake_identity = _fake_poll_engine(version, probes)
    with (
        patch("netllm_agent.service.backends.poll_engine_state", fake_state),
        patch("netllm_agent.service.backends.probe_engine_identity", fake_identity),
    ):
        await svc.poll_engine_states()
        await svc.poll_engine_states()
        await svc.poll_engine_states()
    assert len(probes) == 1, "cached: one probe, not one per 5 s poll"
    row = svc.pool.model_state.get("ollama", "q")
    assert row.engine_version == "0.5.1" and row.quantization == "Q4_K_M"


@pytest.mark.asyncio
async def test_engine_upgrade_changes_the_fingerprint_and_survives_a_failed_probe() -> (
    None
):
    svc = _service()
    backend = svc.pool.backends[0]
    version, probes = ["0.5.1"], []
    fake_state, fake_identity = _fake_poll_engine(version, probes)
    with (
        patch("netllm_agent.service.backends.poll_engine_state", fake_state),
        patch("netllm_agent.service.backends.probe_engine_identity", fake_identity),
    ):
        await svc.poll_engine_states()
        before = svc.fingerprint_for(backend, "q")
        assert svc.profile_settings(backend, "q")["quantization"] == "Q4_K_M"

        # The probe starts failing: the fingerprint must not flap to "unknown".
        version[0] = ""
        await svc.poll_engine_states(only="ollama")
        assert svc.fingerprint_for(backend, "q") == before

        # The engine is upgraded and restarted.
        version[0] = "0.6.0"
        await svc.poll_engine_states(only="ollama")
    assert svc.pool.model_state.get("ollama", "q").engine_version == "0.6.0"
    assert svc.fingerprint_for(backend, "q") != before


@pytest.mark.asyncio
async def test_engine_without_version_keeps_its_old_fingerprint() -> None:
    """LM Studio reports no version: adding the feature must not stale its profiles."""
    svc = _service(
        Backend(id="lms", base_url="http://127.0.0.1:1234/v1", provider="lmstudio")
    )
    backend = svc.pool.backends[0]
    svc.pool.model_state.apply_probe(
        "lms",
        [ModelState(backend_id="", model="q", engine="lmstudio", loaded=True)],
        authoritative=False,
    )
    assert "quantization" not in svc.profile_settings(backend, "q")
    engine, version = svc._engine_for(backend, "q")
    assert (engine, version) == ("lmstudio", "")


@pytest.mark.asyncio
async def test_bench_profile_records_the_build_that_ran() -> None:
    svc = _service()
    backend = svc.pool.backends[0]
    svc.pool.model_state.apply_probe(
        "ollama",
        [ModelState(backend_id="", model="q", engine="ollama", loaded=True)],
        authoritative=False,
    )
    version, probes = ["0.5.1"], []
    fake_state, fake_identity = _fake_poll_engine(version, probes)

    async def fake_bench(
        base_url, model, client, *, prompt_tokens, max_tokens, api_key="", timeout_s=0
    ):
        return BenchRun(prompt_tokens, 129, ttft_s=0.25, total_s=3.4)

    with (
        patch("netllm_agent.service.backends.poll_engine_state", fake_state),
        patch("netllm_agent.service.backends.probe_engine_identity", fake_identity),
        patch("netllm_agent.service.profiles.run_stream_bench", fake_bench),
    ):
        prof = await svc.bench_model(backend, "q")
    assert prof.engine_version == "0.5.1"
    assert prof.settings["quantization"] == "Q4_K_M"
    assert prof.fingerprint == svc.fingerprint_for(backend, "q")
    row = svc.pool.model_state.get("ollama", "q")
    assert row.bench is not None and row.bench.get("stale") is not True

    # After an engine upgrade the stored profile is stale, not discarded.
    version[0] = "0.6.0"
    with (
        patch("netllm_agent.service.backends.poll_engine_state", fake_state),
        patch("netllm_agent.service.backends.probe_engine_identity", fake_identity),
    ):
        await svc.poll_engine_states(only="ollama")
    svc.attach_bench_to_state()
    assert svc.pool.model_state.get("ollama", "q").bench.get("stale") is True
