"""State-aware routing item 1 — engine state parsers and the poller.

Each parser takes what one engine actually returns and must never raise on
missing keys, odd types or older response shapes: unknown is ``None``.
"""

from __future__ import annotations

import httpx
import pytest
from netllm_core.model_state import ModelStateStore
from netllm_discovery.engine_state import (
    AUTHORITATIVE_PROVIDERS,
    parse_lmstudio_models,
    parse_ollama_ps,
    parse_omlx_state,
    parse_strata_state,
    parse_vllm_metrics,
    parse_vllm_models,
    poll_engine_state,
    service_root,
)

OLLAMA_PS = {
    "models": [
        {
            "name": "qwen3:30b-a3b-q4_K_M",
            "model": "qwen3:30b-a3b-q4_K_M",
            "size": 20_000_000_000,
            "size_vram": 20_000_000_000,
            "context_length": 32768,
            "details": {"quantization_level": "Q4_K_M"},
        },
        {
            "name": "llama3:70b",
            "model": "llama3:70b",
            "size": 40_000_000_000,
            "size_vram": 30_000_000_000,
        },
    ]
}

LMSTUDIO_MODELS = {
    "data": [
        {
            "id": "qwen3-30b-a3b",
            "state": "loaded",
            "max_context_length": 131072,
            "loaded_context_length": 16384,
            "quantization": "Q4_K_M",
        },
        {"id": "gemma-3-12b", "state": "not-loaded", "max_context_length": 8192},
        {"id": "old-shape"},
    ]
}

VLLM_METRICS = """\
# HELP vllm:num_requests_running Number of requests currently running.
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0",model_name="Qwen/Qwen3-30B-A3B"} 3.0
vllm:num_requests_waiting{engine="0",model_name="Qwen/Qwen3-30B-A3B"} 2.0
vllm:kv_cache_usage_perc{engine="0",model_name="Qwen/Qwen3-30B-A3B"} 0.71
vllm:gpu_cache_usage_perc{model_name="Other/Model"} 0.2
process_cpu_seconds_total 12.0
garbage line
"""


def test_ollama_ps() -> None:
    rows = {r.model: r for r in parse_ollama_ps(OLLAMA_PS)}
    q = rows["qwen3:30b-a3b-q4_K_M"]
    assert q.loaded is True and q.context_len == 32768 and q.engine == "ollama"
    assert q.gpu_busy is None, "fully resident reports no offload"
    llama = rows["llama3:70b"]
    assert llama.context_len is None, "older Ollama has no context_length"
    assert llama.gpu_busy == pytest.approx(0.25)


def test_lmstudio_models() -> None:
    rows = {r.model: r for r in parse_lmstudio_models(LMSTUDIO_MODELS)}
    assert rows["qwen3-30b-a3b"].loaded is True
    assert rows["qwen3-30b-a3b"].context_len == 16384
    assert rows["gemma-3-12b"].loaded is False
    assert rows["gemma-3-12b"].context_len is None
    assert rows["old-shape"].loaded is None


def test_vllm_metrics_v0_and_v1_names() -> None:
    rows = {r.model: r for r in parse_vllm_metrics(VLLM_METRICS)}
    q = rows["Qwen/Qwen3-30B-A3B"]
    assert (q.queue_running, q.queue_waiting) == (3, 2)
    assert q.gpu_busy == pytest.approx(0.71)
    assert rows["Other/Model"].gpu_busy == pytest.approx(0.2)
    assert rows["Other/Model"].queue_running is None


def test_vllm_models_context() -> None:
    rows = parse_vllm_models({"data": [{"id": "m", "max_model_len": 8192}]})
    assert rows[0].context_len == 8192


# Captured from the Mac mini's oMLX 0.8.6rc2 on 15 Dec 2026, trimmed to the
# fields that are read. Two prompts were being prefilled at the time.
OMLX_STATUS = {
    "status": "ok",
    "version": "0.8.6rc2",
    "models_loaded": 1,
    "loaded_models": ["Qwen4-35B-A3B-oQ4e-mtp"],
    "active_requests": 2,
    "waiting_requests": 0,
    "cache_efficiency": 82.2,
    "avg_prefill_tps": 551.1,
    "avg_generation_tps": 51.1,
    "model_memory_used": 23535950307,
    "model_memory_max": 43742802416,
}
OMLX_MODELS_STATUS = {
    "final_ceiling": 43742802416,
    "current_model_memory": 23535950307,
    "models": [
        {"id": "MarkItDown", "loaded": True, "max_context_window": None},
        {
            "id": "gemma-4-26b-a4b-it-4bit",
            "loaded": False,
            "max_context_window": 32768,
        },
        {
            "id": "Qwen4-35B-A3B-oQ4e-mtp",
            "loaded": True,
            "model_context_length": 1048576,
            "max_context_window": 132000,
        },
    ],
}
# The real shape nests everything under active_models; the totals are not at
# the top level, which is where this used to be read from.
OMLX_ACTIVITY = {
    "active_models": {
        "models": [{"id": "Qwen4-35B-A3B-oQ4e-mtp", "active_requests": 2}],
        "memory_pressure": {
            "enabled": True,
            "current_bytes": 34705601336,
            "hard_bytes": 41562530263,
        },
        "total_active_requests": 2,
        "total_waiting_requests": 0,
    }
}
QWEN4 = "Qwen4-35B-A3B-oQ4e-mtp"
GEMMA = "gemma-4-26b-a4b-it-4bit"


def test_omlx_reads_the_real_payloads() -> None:
    rows = parse_omlx_state(
        status=OMLX_STATUS, activity=OMLX_ACTIVITY, models=OMLX_MODELS_STATUS
    )
    assert rows is not None
    by = {r.model: r for r in rows}
    assert by[QWEN4].loaded is True and by[GEMMA].loaded is False
    # The limit oMLX enforces, not the 1M the model was trained for.
    assert by[QWEN4].context_len == 132000
    assert by[QWEN4].engine_decode_tps == 51.1
    assert by[QWEN4].cache_hit_rate == pytest.approx(0.822)
    assert by[GEMMA].engine_decode_tps is None, "engine-wide rate, one model's"
    assert by["MarkItDown"].engine_decode_tps is None, "a helper, not the model"
    # One queue and one memory pool behind every model.
    assert all((r.queue_running, r.queue_waiting) == (2, 0) for r in rows)
    assert all(r.gpu_free_mb == 6539 for r in rows)


def test_omlx_active_count_already_includes_the_waiting() -> None:
    status = {**OMLX_STATUS, "active_requests": 5, "waiting_requests": 3}
    rows = parse_omlx_state(status=status, models=OMLX_MODELS_STATUS)
    assert rows and rows[0].queue_depth == 5
    assert (rows[0].queue_running, rows[0].queue_waiting) == (2, 3)


def test_omlx_nothing_loaded_is_an_answer_and_no_list_is_not() -> None:
    assert parse_omlx_state(status={**OMLX_STATUS, "loaded_models": []}) == []
    assert parse_omlx_state(activity=OMLX_ACTIVITY) is None


def test_omlx_alias_shares_its_models_state() -> None:
    entry = {**OMLX_MODELS_STATUS["models"][2], "model_alias": "fast"}
    rows = parse_omlx_state(models={"models": [entry]})
    assert rows and {r.model: r.loaded for r in rows} == {QWEN4: True, "fast": True}


@pytest.mark.asyncio
async def test_omlx_unload_is_noticed_by_the_next_poll() -> None:
    """Live: a MacBook's model was unloaded for 11 minutes and both its own
    agent and the gateway still said ``loaded: true``."""
    loaded = {"now": True}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer k"
        if request.url.path == "/api/status":
            names = [QWEN4] if loaded["now"] else []
            return httpx.Response(200, json={**OMLX_STATUS, "loaded_models": names})
        return httpx.Response(404)

    store = ModelStateStore()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for now in (True, False):
            loaded["now"] = now
            rows = await poll_engine_state(
                "omlx", "http://127.0.0.1:8088/v1", client, api_key="k"
            )
            assert rows is not None
            store.apply_probe(
                "omlx", rows, authoritative="omlx" in AUTHORITATIVE_PROVIDERS
            )
            row = store.get("omlx", QWEN4)
            assert row is not None and row.loaded is now


def test_strata_state() -> None:
    rows = parse_strata_state(
        {"loaded": True},
        {"data": [{"id": "a"}, {"id": "b", "state": "unloaded"}]},
    )
    by = {r.model: r for r in rows}
    assert by["a"].loaded is True and by["b"].loaded is False


@pytest.mark.parametrize(
    "parser",
    [parse_ollama_ps, parse_lmstudio_models, parse_vllm_models, parse_vllm_metrics],
)
@pytest.mark.parametrize("junk", [None, "x", 3, [], {"models": "x", "data": 5}])
def test_parsers_never_raise(parser, junk) -> None:
    assert parser(junk) == []


def test_omlx_and_strata_never_raise() -> None:
    assert parse_omlx_state("x", 3, None) is None
    assert parse_omlx_state("x", 3, [], {"models": [None, {"id": "a"}]}) == []
    assert parse_strata_state("x", {"data": [None, {"no": "id"}]}) == []


def test_service_root() -> None:
    assert service_root("http://127.0.0.1:8080/v1/") == "http://127.0.0.1:8080"
    assert service_root("http://h:1") == "http://h:1"


@pytest.mark.asyncio
async def test_poll_ollama_and_unknown_provider() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(200, json=OLLAMA_PS)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await poll_engine_state("ollama", "http://127.0.0.1:11434/v1", client)
        assert rows is not None and len(rows) == 2
        assert await poll_engine_state("custom", "http://x/v1", client) is None
        # Every endpoint failing is "no information", not "nothing loaded".
        assert await poll_engine_state("lmstudio", "http://x/v1", client) is None


@pytest.mark.asyncio
async def test_poll_vllm_merges_models_and_metrics() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/metrics":
            return httpx.Response(200, text=VLLM_METRICS)
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "Qwen/Qwen3-30B-A3B", "max_model_len": 32768}]},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await poll_engine_state("vllm", "http://127.0.0.1:8000/v1", client)
    by = {r.model: r for r in rows or []}
    q = by["Qwen/Qwen3-30B-A3B"]
    assert q.context_len == 32768 and q.queue_running == 3


@pytest.mark.asyncio
async def test_service_poll_writes_store() -> None:
    from unittest.mock import patch

    from netllm_agent.service import AgentService
    from netllm_core.model_state import ModelState
    from netllm_core.models import Backend, NetllmConfig

    service = AgentService(NetllmConfig())
    service.pool.set_backends(
        [
            Backend(id="omlx", base_url="http://127.0.0.1:8080/v1", provider="omlx"),
            Backend(id="peer:x", base_url="http://10.0.0.2:11400/v1", local=False),
        ]
    )
    calls: list[str] = []

    async def fake_poll(provider, base_url, client, *, api_key=""):
        calls.append(provider)
        return [ModelState(backend_id="", model="q", engine="omlx", loaded=True)]

    with patch("netllm_agent.service.backends.poll_engine_state", fake_poll):
        answered = await service.poll_engine_states()
    assert answered == 1 and calls == ["omlx"], "peers are never polled"
    row = service.pool.model_state.get("omlx", "q")
    assert row is not None and row.loaded is True


def test_strata_02_status_value_shape() -> None:
    from netllm_discovery.engine_state import parse_strata_state

    rows = parse_strata_state(
        {"loaded": True},
        {
            "data": [
                {"id": "a", "status": {"value": "unloaded"}},
                {"id": "b", "status": {"value": "loaded"}},
                {"id": "c", "status": "unloaded"},
            ]
        },
    )
    assert [(r.model, r.loaded) for r in rows] == [
        ("a", False),
        ("b", True),
        ("c", False),
    ]
