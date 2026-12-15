"""State-aware routing item 1 — the per-(node, model) state record.

Covers the store (field-by-field merge, passive EWMAs, pruning), the wire
block, junk tolerance, and the heartbeat round trip across version skew:
an older peer sends no ``model_state`` key and must keep today's behaviour;
a newer peer's ``rows: []`` is an authoritative "nothing installed".
"""

from __future__ import annotations

import time

import pytest
from netllm_core.model_state import (
    MAX_MODEL_STATE_ROWS,
    ModelState,
    ModelStateStore,
    best_row_per_model,
    normalize_model_state,
)
from netllm_core.models import Backend, NetllmConfig
from netllm_core.pool import RouterPool

# ----------------------------------------------------------------- store


def test_probe_merge_never_wipes_passive_speeds() -> None:
    store = ModelStateStore()
    store.observe(
        "omlx",
        "qwen",
        latency_s=2.0,
        ttft_s=0.5,
        prompt_tokens=400,
        completion_tokens=90,
    )
    before = store.get("omlx", "qwen")
    assert before is not None and before.decode_tps and before.prefill_tps
    decode = before.decode_tps

    # A probe knows residency and queue, not speed.
    store.apply_probe(
        "omlx",
        [ModelState(backend_id="", model="qwen", loaded=True, queue_running=2)],
        authoritative=False,
    )
    after = store.get("omlx", "qwen")
    assert after is before
    assert after.decode_tps == decode
    assert after.queue_running == 2
    assert set(after.source.split("+")) == {"passive", "probe"}


def test_passive_rates_come_from_ttft_split() -> None:
    store = ModelStateStore()
    state = store.observe(
        "b",
        "m",
        latency_s=3.0,
        ttft_s=1.0,
        prompt_tokens=800,
        completion_tokens=100,
    )
    assert state.prefill_tps == pytest.approx(800.0)
    assert state.decode_tps == pytest.approx(50.0)
    assert state.ttft_ms == pytest.approx(1000.0)
    assert state.output_tokens_ewma == 100
    assert state.loaded is True and state.samples == 1


def test_passive_skips_rates_it_cannot_support() -> None:
    store = ModelStateStore()
    # Non-streaming, prompt dominates: no TTFT, so neither rate is honest.
    state = store.observe(
        "b", "m", latency_s=2.0, prompt_tokens=4000, completion_tokens=20
    )
    assert state.prefill_tps is None and state.decode_tps is None
    # Two-token completion: timer noise, not a decode rate.
    state = store.observe(
        "b", "m", latency_s=0.5, ttft_s=0.4, prompt_tokens=2, completion_tokens=2
    )
    assert state.prefill_tps is None and state.decode_tps is None
    assert state.ttft_ms is not None


def test_ewma_smooths_toward_new_samples() -> None:
    store = ModelStateStore()
    for _ in range(3):
        store.observe(
            "b",
            "m",
            latency_s=2.0,
            ttft_s=0.0,
            prompt_tokens=0,
            completion_tokens=100,
        )
    store.observe(
        "b", "m", latency_s=1.0, ttft_s=0.0, prompt_tokens=0, completion_tokens=100
    )
    state = store.get("b", "m")
    assert state is not None
    assert 50.0 < (state.decode_tps or 0) < 100.0


def test_authoritative_probe_marks_missing_models_unloaded() -> None:
    store = ModelStateStore()
    store.apply_probe(
        "ollama",
        [ModelState(backend_id="", model="a", loaded=True)],
        authoritative=True,
    )
    store.apply_probe("ollama", [], authoritative=True)
    a = store.get("ollama", "a")
    assert a is not None and a.loaded is False
    # Partial probes only ever add facts.
    store.apply_probe(
        "omlx",
        [ModelState(backend_id="", model="x", loaded=True)],
        authoritative=False,
    )
    store.apply_probe("omlx", [], authoritative=False)
    x = store.get("omlx", "x")
    assert x is not None and x.loaded is True


def test_pool_prunes_state_with_its_rows() -> None:
    pool = RouterPool()
    pool.set_backends(
        [
            Backend(id="ollama", base_url="http://127.0.0.1:11434/v1"),
            Backend(id="peer:p", base_url="http://10.0.0.2:11400/v1", local=False),
        ]
    )
    pool.model_state.observe("ollama", "m", latency_s=1.0)
    pool.model_state.observe("peer:p", "m", latency_s=1.0)
    pool.model_state.observe_rtt("peer:p", 4.0)
    pool.prune_peer_rows(set())
    assert pool.model_state.get("peer:p", "m") is None
    assert "peer:p" not in pool.model_state.rtt_ms
    assert pool.model_state.get("ollama", "m") is not None
    pool.prune_local_rows(set())
    assert len(pool.model_state) == 0


def test_rtt_is_smoothed() -> None:
    store = ModelStateStore()
    store.observe_rtt("peer:a", 10.0)
    store.observe_rtt("peer:a", 20.0)
    assert store.rtt_ms["peer:a"] == pytest.approx(12.0)
    store.observe_rtt("peer:a", float("nan"))
    store.observe_rtt("peer:a", -1.0)
    assert store.rtt_ms["peer:a"] == pytest.approx(12.0)


# ------------------------------------------------------------------ peers


def test_peer_rows_keep_best_engine_per_model() -> None:
    rows = [
        ModelState(backend_id="ollama", model="q", engine="ollama", loaded=False),
        ModelState(backend_id="omlx", model="q", engine="omlx", loaded=True),
    ]
    best = best_row_per_model(rows)
    assert best["q"].engine == "omlx"


def test_set_peer_rows_copies_and_replaces() -> None:
    store = ModelStateStore()
    report = [ModelState(backend_id="omlx", model="q", loaded=True, engine="omlx")]
    store.set_peer_rows("peer:p", report)
    row = store.get("peer:p", "q")
    assert row is not None and row.source == "peer"
    assert report[0].backend_id == "omlx", "must not mutate the peer's report"
    store.set_peer_rows("peer:p", [])
    assert store.get("peer:p", "q") is None


def test_set_peer_rows_keeps_passive_fallback() -> None:
    store = ModelStateStore()
    store.observe(
        "peer:p",
        "q",
        latency_s=1.0,
        ttft_s=0.2,
        prompt_tokens=100,
        completion_tokens=50,
    )
    store.set_peer_rows("peer:p", [])
    row = store.get("peer:p", "q")
    assert row is not None
    assert row.loaded is True, "engine unknown: a missing row proves nothing"


def _served_peer_row(store: ModelStateStore, monkeypatch, age_s: float) -> ModelState:
    report = ModelState(backend_id="omlx", model="q", engine="omlx", loaded=True)
    store.set_peer_rows("peer:p", [report])
    row = store.observe(
        "peer:p", "q", latency_s=2.0, prompt_tokens=100, completion_tokens=80
    )
    now = time.monotonic() + age_s
    monkeypatch.setattr("netllm_core.model_state.time.monotonic", lambda: now)
    return row


@pytest.mark.parametrize("explicit", [True, False], ids=["says-unloaded", "unlisted"])
def test_peer_unload_is_believed(monkeypatch, explicit: bool) -> None:
    store = ModelStateStore()
    row = _served_peer_row(store, monkeypatch, age_s=60)
    assert row.loaded is True
    gone = ModelState(backend_id="omlx", model="q", engine="omlx", loaded=False)
    store.set_peer_rows("peer:p", [gone] if explicit else [])
    assert row.loaded is False
    assert row.samples == 1, "what we measured stays"


@pytest.mark.parametrize("explicit", [True, False], ids=["says-unloaded", "unlisted"])
def test_report_older_than_our_own_answer_does_not_unload(
    monkeypatch, explicit: bool
) -> None:
    """Our request loaded the model; the heartbeat was sent before that."""
    store = ModelStateStore()
    row = _served_peer_row(store, monkeypatch, age_s=3)
    gone = ModelState(backend_id="omlx", model="q", engine="omlx", loaded=False)
    store.set_peer_rows("peer:p", [gone] if explicit else [])
    assert row.loaded is True


# ------------------------------------------------------------------- wire


def test_wire_round_trip_and_local_only() -> None:
    store = ModelStateStore()
    store.apply_probe(
        "omlx",
        [
            ModelState(
                backend_id="",
                model="q",
                engine="omlx",
                loaded=True,
                context_len=32768,
                queue_running=1,
            )
        ],
        authoritative=False,
    )
    store.set_peer_rows("peer:x", [ModelState(backend_id="o", model="z")])
    wire = store.to_wire({"omlx"})
    assert wire["v"] == 1
    assert [r["model"] for r in wire["rows"]] == ["q"], "peer rows never echo"
    back = normalize_model_state(wire)
    assert back[0].context_len == 32768
    assert back[0].engine == "omlx"
    assert back[0].queue_running == 1


@pytest.mark.parametrize(
    "raw",
    [None, "rows", 7, {"rows": "x"}, {"rows": [None, 1, "s", {}]}, [{"model": ""}]],
)
def test_normalize_tolerates_junk(raw: object) -> None:
    assert normalize_model_state(raw) == []


def test_normalize_coerces_fields_and_caps_rows() -> None:
    rows = normalize_model_state(
        {
            "v": 9,
            "future_key": {"x": 1},
            "rows": [
                {
                    "model": "m",
                    "loaded": "yes",
                    "context_len": -5,
                    "decode_tps": "fast",
                    "gpu_busy": 4.0,
                    "queue_waiting": "3",
                    "bench": {"decode_tps": 40.0, "nested": {"no": 1}},
                }
            ]
            + [{"model": f"m{i}"} for i in range(200)],
        }
    )
    assert len(rows) == MAX_MODEL_STATE_ROWS
    m = rows[0]
    assert m.loaded is None
    assert m.context_len is None
    assert m.decode_tps is None
    assert m.gpu_busy == 1.0
    assert m.queue_waiting == 3
    assert m.bench == {"decode_tps": 40.0}


# -------------------------------------------------------------- heartbeat

_BASE_HB: dict[str, object] = {
    "agent_id": "peer-1",
    "listen_url": "http://10.0.0.5:11400",
    "role": "peer",
    "hostname": "mac-mini",
    "backends": [],
    "version": "0.5.2.0",
}


def _service():
    from netllm_agent.service import AgentService

    return AgentService(NetllmConfig())


@pytest.mark.asyncio
async def test_old_heartbeat_has_no_state_and_registers() -> None:
    service = _service()
    await service.handle_heartbeat(dict(_BASE_HB))
    assert service.swarm.peers["peer-1"].model_state is None
    assert service.pool.model_state.rows_for("peer:peer-1") == []


@pytest.mark.asyncio
async def test_new_heartbeat_state_lands_under_peer_id() -> None:
    service = _service()
    body = dict(_BASE_HB)
    body["model_state"] = {
        "v": 1,
        "rows": [
            {
                "backend_id": "omlx",
                "model": "qwen",
                "engine": "omlx",
                "loaded": True,
                "decode_tps": 41.0,
                "queue_running": 0,
            }
        ],
    }
    await service.handle_heartbeat(body)
    row = service.pool.model_state.get("peer:peer-1", "qwen")
    assert row is not None
    assert row.engine == "omlx" and row.decode_tps == 41.0

    # A later status fetch (no model_state key) must not erase the report.
    from netllm_discovery.swarm import PeerRecord

    service.swarm.register_peer(
        PeerRecord(agent_id="peer-1", listen_url="http://10.0.0.5:11400")
    )
    assert service.swarm.peers["peer-1"].model_state is not None


def test_status_payload_carries_local_rows_only() -> None:
    service = _service()
    service.pool.set_backends(
        [
            Backend(id="omlx", base_url="http://127.0.0.1:8080/v1", provider="omlx"),
            Backend(id="peer:x", base_url="http://10.0.0.9:11400/v1", local=False),
        ]
    )
    service.pool.model_state.observe("omlx", "q", latency_s=1.0, engine="omlx")
    service.pool.model_state.observe("peer:x", "q", latency_s=1.0)
    payload = service.status_payload()
    rows = payload["model_state"]["rows"]
    assert [(r["backend_id"], r["engine"]) for r in rows] == [("omlx", "omlx")]


def test_model_state_route_lists_local_and_peer_rows() -> None:
    from fastapi.testclient import TestClient
    from netllm_agent.app import create_app

    cfg = NetllmConfig()
    app = create_app(cfg)
    service = app.state.service
    service.pool.set_backends(
        [Backend(id="omlx", base_url="http://127.0.0.1:8080/v1", provider="omlx")]
    )
    service.pool.model_state.observe("omlx", "q", latency_s=1.0, engine="omlx")
    service.pool.model_state.set_peer_rows(
        "peer:p", [ModelState(backend_id="ollama", model="z", engine="ollama")]
    )
    service.pool.model_state.observe_rtt("peer:p", 3.0)
    # No lifespan: startup would scan/prune and start mDNS for real.
    body = TestClient(app).get("/netllm/v1/model-state").json()
    scopes = {(r["backend_id"], r["scope"]) for r in body["rows"]}
    assert ("omlx", "local") in scopes and ("peer:p", "remote") in scopes
    assert body["rtt_ms"]["peer:p"] == 3.0
    assert "eta_decisions" not in body
    service.pool.eta_history.extend([{"n": 1}, {"n": 2}, {"n": 3}])
    body = TestClient(app).get("/netllm/v1/model-state?decisions=2").json()
    assert body["eta_decisions"] == [{"n": 2}, {"n": 3}]


def test_cli_model_state_table_renders() -> None:
    from netllm_cli.ui import console, model_state_table

    with console.capture() as cap:
        model_state_table(
            {
                "rows": [
                    {
                        "node": "mac-mini",
                        "backend_id": "peer:p",
                        "engine": "omlx",
                        "model": "Qwen3-30B-A3B-4bit",
                        "loaded": True,
                        "context_len": 32768,
                        "engine_decode_tps": 41.0,
                        "queue_running": 0,
                        "queue_waiting": 1,
                        "source": "peer",
                    }
                ],
                "rtt_ms": {"peer:p": 2.4},
            }
        )
    out = cap.get()
    assert "omlx" in out and "32k" in out and "0+1" in out
