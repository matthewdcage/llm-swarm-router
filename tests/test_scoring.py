"""State-aware routing item 2 — one scoring function (estimated finish time).

Pure-function tests of ``netllm_core.scoring`` plus pool integration under
``routing.scoring = "eta"``. The legacy default is pinned by the rest of the
suite (test_pool, test_routing_*, contract vectors) staying green unchanged.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from netllm_core.model_state import ModelState
from netllm_core.models import Backend, BackendHealth, ModelPool, RoutingConfig
from netllm_core.pool import DECISION_HISTORY, RouterPool
from netllm_core.routing_policy import resolve_routing
from netllm_core.scoring import (
    COLD_LOAD_PRIOR_S,
    SUBSTITUTE_PENALTY_S,
    RequestEstimate,
    ScoreCandidate,
    estimate_request,
    filter_fit,
    resolve_speeds,
    score_candidates,
)

M = "qwen3:8b"


@pytest.fixture(autouse=True)
def _no_probes():
    online = {"status": "online", "models": [M], "model_count": 1}
    with (
        patch("netllm_core.pool.probe_openai_compat_sync", return_value=online),
        patch("netllm_core.pool.probe_agent_health_sync", return_value=online),
    ):
        yield


def _b(bid: str, *, local: bool = True, in_flight: int = 0, **kw) -> Backend:
    b = Backend(
        id=bid,
        base_url=f"http://{bid.replace(':', '-')}:1/v1",
        local=local,
        health=BackendHealth(models=kw.pop("models", [M]), status="online"),
        **kw,
    )
    b.in_flight = in_flight
    return b


def _st(bid: str = "", model: str = M, **kw) -> ModelState:
    return ModelState(backend_id=bid, model=model, **kw)


# ------------------------------------------------------------ the ladder


def test_ladder_passive_beats_engine_beats_bench() -> None:
    bench = {"decode_tps": 10.0, "prefill_tps_short": 100.0}
    s = _st(
        samples=6,
        prefill_tps=500.0,
        decode_tps=50.0,
        engine_decode_tps=40.0,
        engine_prefill_tps=400.0,
        bench=bench,
    )
    sp = resolve_speeds(s)
    assert (sp.prefill_tps, sp.decode_tps, sp.source) == (500.0, 50.0, "passive")

    s.samples = 2  # too few: engine live avg wins, passive drops below bench
    sp = resolve_speeds(s)
    assert (sp.decode_tps, sp.source) == (40.0, "engine")

    s.engine_decode_tps = s.engine_prefill_tps = None
    sp = resolve_speeds(s)
    assert (sp.decode_tps, sp.source) == (10.0, "bench")

    s.bench = {**bench, "stale": True}
    assert resolve_speeds(s).source == "bench-stale"

    s.bench = None
    assert resolve_speeds(s).source == "passive-few"
    assert resolve_speeds(None).source == "none"


def test_ladder_long_prompt_uses_long_bench_rate() -> None:
    s = _st(bench={"prefill_tps_short": 900.0, "prefill_tps_long": 600.0})
    assert resolve_speeds(s, prompt_tokens=100).prefill_tps == 900.0
    assert resolve_speeds(s, prompt_tokens=4000).prefill_tps == 600.0


# ------------------------------------------------------------ components


def test_eta_components_add_up() -> None:
    peer = _b("peer:p", local=False, in_flight=1, max_concurrency=1)
    cand = ScoreCandidate(
        backend=peer,
        states=[_st(samples=9, prefill_tps=1000.0, decode_tps=50.0)],
        rtt_ms=20.0,
    )
    est = RequestEstimate(prompt_tokens=2000, max_tokens=100)
    [s] = score_candidates([cand], est)
    assert s.parts["prefill"] == pytest.approx(2.0)
    assert s.parts["decode"] == pytest.approx(2.0)
    assert s.parts["queue"] == pytest.approx(4.0), "1 ahead × own service"
    assert s.parts["rtt"] == pytest.approx(0.02)
    assert s.eta_s == pytest.approx(8.02)


def test_unknowns_cancel_to_load_aware() -> None:
    a, b = _b("a", in_flight=2), _b("b", in_flight=0)
    scored = score_candidates(
        [ScoreCandidate(backend=a), ScoreCandidate(backend=b)],
        RequestEstimate(prompt_tokens=300),
    )
    assert scored[1].eta_s < scored[0].eta_s
    assert "prior" in scored[0].speed_source


def test_unknown_speed_takes_median_of_known() -> None:
    fast = ScoreCandidate(
        backend=_b("fast"), states=[_st(samples=9, decode_tps=80.0, prefill_tps=800.0)]
    )
    unknown = ScoreCandidate(backend=_b("unknown"))
    scored = score_candidates([fast, unknown], RequestEstimate(prompt_tokens=800))
    assert scored[1].parts["decode"] == pytest.approx(scored[0].parts["decode"])
    assert "median" in scored[1].speed_source


def test_cold_penalty_uses_load_time_or_prior() -> None:
    warm = ScoreCandidate(backend=_b("w"), states=[_st(loaded=True)])
    cold = ScoreCandidate(backend=_b("c"), states=[_st(loaded=False)])
    cold_known = ScoreCandidate(backend=_b("k"), states=[_st(loaded=False, load_s=4.0)])
    s = score_candidates([warm, cold, cold_known], RequestEstimate())
    assert s[0].parts["cold"] == 0
    assert s[1].parts["cold"] == COLD_LOAD_PRIOR_S
    assert s[2].parts["cold"] == 4.0


def test_engine_queue_counts_when_larger_than_router_in_flight() -> None:
    busy = ScoreCandidate(
        backend=_b("e"), states=[_st(queue_running=1, queue_waiting=3)]
    )
    [s] = score_candidates([busy], RequestEstimate(prompt_tokens=300))
    assert s.parts["queue"] == pytest.approx(
        4 * (s.parts["prefill"] + s.parts["decode"])
    )


def test_presets_add_remote_bias() -> None:
    loc = ScoreCandidate(backend=_b("l"))
    rem = ScoreCandidate(backend=_b("peer:r", local=False))
    for strategy, bias in (
        ("least_load", 0.0),
        ("local_spillover", 1.5),
        ("local_first", 60.0),
    ):
        s = score_candidates([loc, rem], RequestEstimate(), strategy=strategy)
        assert s[1].parts["bias"] == bias and s[0].parts["bias"] == 0


def test_substitute_penalty() -> None:
    [s] = score_candidates(
        [ScoreCandidate(backend=_b("x"), substitute=True)], RequestEstimate()
    )
    assert s.parts["substitute"] == SUBSTITUTE_PENALTY_S


def test_context_fit_skips_misfits_but_never_everyone() -> None:
    small = ScoreCandidate(backend=_b("s"), states=[_st(context_len=4096)])
    big = ScoreCandidate(backend=_b("b"), states=[_st(context_len=131072)])
    unknown = ScoreCandidate(backend=_b("u"))
    est = RequestEstimate(prompt_tokens=10000)
    assert [c.backend.id for c in filter_fit([small, big, unknown], est)] == ["b", "u"]
    assert [c.backend.id for c in filter_fit([small], est)] == ["s"]


def test_explicitly_uninstalled_row_is_filtered() -> None:
    gone = ScoreCandidate(
        backend=_b("peer:g", local=False), states=[_st(installed=False)]
    )
    ok = ScoreCandidate(backend=_b("o"))
    assert [c.backend.id for c in filter_fit([gone, ok], RequestEstimate())] == ["o"]


def test_estimate_request() -> None:
    est = estimate_request(
        {"messages": [{"role": "user", "content": "x" * 400}], "max_tokens": 64}
    )
    assert 100 <= est.prompt_tokens <= 120 and est.max_tokens == 64
    assert estimate_request(None) == RequestEstimate()
    assert estimate_request({"max_tokens": True}).max_tokens is None


# ------------------------------------------------------------ pool


def _pool(*backends: Backend) -> RouterPool:
    pool = RouterPool()
    pool.set_backends(list(backends))
    return pool


def test_legacy_default_ignores_state() -> None:
    local, peer = _b("local"), _b("peer:p", local=False, agent_id="p")
    pool = _pool(local, peer)
    pool.model_state.upsert(_st("local", loaded=False))
    assert pool.scoring == "legacy"
    assert pool.select_backend(M, "local_first").id == "local"
    assert pool.eta_decisions == 0


def test_eta_moves_traffic_from_slow_local_to_fast_idle_peer() -> None:
    local = _b("local", in_flight=1)
    peer = _b("peer:p", local=False, agent_id="p")
    pool = _pool(local, peer)
    pool.model_state.upsert(_st("local", samples=9, prefill_tps=200.0, decode_tps=8.0))
    pool.model_state.upsert(
        _st("peer:p", samples=9, prefill_tps=2000.0, decode_tps=60.0)
    )
    pool.model_state.rtt_ms["peer:p"] = 5.0
    est = RequestEstimate(prompt_tokens=1000, max_tokens=200)
    picked = pool.select_backend(M, "local_spillover", scoring="eta", estimate=est)
    assert picked.id == "peer:p"
    assert pool.last_eta_decision["backend_id"] == "peer:p"
    # local_first's 60 s bias keeps it local despite the speed gap.
    assert (
        pool.select_backend(M, "local_first", scoring="eta", estimate=est).id == "local"
    )


def test_eta_local_first_leaves_local_when_cold() -> None:
    local, peer = _b("local"), _b("peer:p", local=False, agent_id="p")
    pool = _pool(local, peer)
    pool.model_state.upsert(_st("local", loaded=False, load_s=120.0))
    pool.model_state.upsert(_st("peer:p", loaded=True))
    assert pool.select_backend(M, "local_first", scoring="eta").id == "peer:p"


def test_eta_pool_scoring_attribute_and_ties_rotate() -> None:
    pool = _pool(_b("a"), _b("b"))
    pool.scoring = "eta"
    picks = {pool.select_backend(M, "least_load").id for _ in range(4)}
    assert picks == {"a", "b"}


def test_eta_round_robin_keeps_order_but_drops_misfits() -> None:
    small, big = _b("small"), _b("big")
    pool = _pool(small, big)
    pool.model_state.upsert(_st("small", context_len=2048))
    pool.model_state.upsert(_st("big", context_len=65536))
    est = RequestEstimate(prompt_tokens=8000)
    picks = {
        pool.select_backend(M, "round_robin", scoring="eta", estimate=est).id
        for _ in range(4)
    }
    assert picks == {"big"}


def test_eta_caps_still_filter_before_scoring() -> None:
    fast = _b("fast", in_flight=1, max_concurrency=1)
    slow = _b("slow")
    pool = _pool(fast, slow)
    pool.model_state.upsert(
        _st("fast", samples=9, decode_tps=500.0, prefill_tps=9000.0)
    )
    pool.model_state.upsert(_st("slow", samples=9, decode_tps=5.0, prefill_tps=50.0))
    assert pool.select_backend(M, "least_load", scoring="eta").id == "slow"


def test_eta_pool_substitute_only_wins_when_literal_badly_queued() -> None:
    pool = RouterPool(
        model_pools={
            "mixed": ModelPool(
                enabled=True,
                hosts=["sub", "peer-lit"],
                models=["lit-model", "sub-model"],
            )
        }
    )
    sub = _b("sub", models=["sub-model"])
    lit = _b("peer:peer-lit", local=False, agent_id="peer-lit", models=["lit-model"])
    pool.set_backends([sub, lit])
    assert pool.select_backend("lit-model", "local_spillover", scoring="eta").id == (
        "peer:peer-lit"
    )
    lit.in_flight = 40
    assert (
        pool.select_backend("lit-model", "local_spillover", scoring="eta").id == "sub"
    )


# ------------------------------------------------------------ config


def test_resolve_routing_scoring_header_override() -> None:
    cfg = RoutingConfig()
    assert (
        resolve_routing(
            cfg, model=M, api_format="openai", header_local_only=False
        ).scoring
        == "legacy"
    )
    r = resolve_routing(
        cfg, model=M, api_format="openai", header_local_only=False, header_scoring="ETA"
    )
    assert r.scoring == "eta"
    r = resolve_routing(
        RoutingConfig(scoring="eta"),
        model=M,
        api_format="openai",
        header_local_only=False,
        header_scoring="bogus",
    )
    assert r.scoring == "eta"


@pytest.mark.asyncio
async def test_scoring_drift_warning_and_pool_sync() -> None:
    from netllm_agent.service import AgentService
    from netllm_core.models import NetllmConfig

    cfg = NetllmConfig()
    cfg.routing.scoring = "eta"
    svc = AgentService(cfg)
    assert svc.pool.scoring == "eta"
    assert svc.status_payload()["routing_scoring"] == "eta"
    await svc.handle_heartbeat(
        {
            "agent_id": "old",
            "listen_url": "http://10.0.0.7:11400",
            "hostname": "mini",
            "routing_strategy": cfg.routing.default_strategy,
            "routing_scoring": "legacy",
        }
    )
    assert any("scoring 'legacy'" in w for w in svc.peer_config_warnings())
    await svc.handle_heartbeat(
        {"agent_id": "older", "listen_url": "http://10.0.0.8:11400"}
    )
    assert sum("scoring" in w for w in svc.peer_config_warnings()) == 1


def test_request_plan_carries_estimate() -> None:
    from netllm_agent.service import AgentService
    from netllm_agent.taxonomy import Surface
    from netllm_core.models import NetllmConfig

    svc = AgentService(NetllmConfig())
    plan = svc.build_request_plan(
        {"model": M, "messages": [{"role": "user", "content": "y" * 4000}]},
        {"x-netllm-scoring": "eta"},
        surface=Surface.CHAT,
    )
    assert plan.estimate.prompt_tokens >= 1000
    assert plan.routing.scoring == "eta"


def test_eta_local_first_retry_keeps_scoring() -> None:
    """Under eta, local_first is a preset: attempt 2 scores the remaining
    candidates instead of dropping to positional failover."""
    from netllm_agent.service import AgentService
    from netllm_core.models import NetllmConfig

    svc = AgentService(NetllmConfig())
    slow = _b("peer:slow", local=False, agent_id="slow", in_flight=5)
    fast = _b("peer:fast", local=False, agent_id="fast")
    svc.pool.set_backends([_b("local"), slow, fast])
    picked = svc._select_backend_for_request(  # noqa: SLF001
        M, "local_first", 2, None, exclude_ids={"local"}, scoring="eta"
    )
    assert picked.id == "peer:fast"
    legacy = svc._select_backend_for_request(  # noqa: SLF001
        M, "local_first", 2, None, exclude_ids={"local"}
    )
    assert legacy.id == "peer:slow", "legacy failover is positional"


def test_estimate_counts_text_not_json_framing() -> None:
    """Keys, quotes and ids are not prompt tokens; tool schemas count at a
    discount (live review: agent prompts were overstated and filter_fit
    dropped nodes whose context would fit)."""
    text = "y" * 4000
    plain = estimate_request({"messages": [{"role": "user", "content": text}]})
    parts = estimate_request(
        {
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": text}]},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_" + "z" * 40,
                            "type": "function",
                            "function": {"name": "f", "arguments": "{}"},
                        }
                    ],
                },
            ]
        }
    )
    assert 1000 <= plain.prompt_tokens <= 1010
    assert parts.prompt_tokens - plain.prompt_tokens < 15, "ids/keys not counted"
    schema = {
        "type": "function",
        "function": {"name": "f", "parameters": {"x": "y" * 800}},
    }
    with_tools = estimate_request(
        {"messages": [{"role": "user", "content": text}], "tools": [schema]}
    )
    assert 0 < with_tools.prompt_tokens - plain.prompt_tokens < 150


def test_fit_tolerance_keeps_a_borderline_node() -> None:
    from netllm_core.model_state import ModelState
    from netllm_core.scoring import FIT_TOLERANCE

    st = ModelState(backend_id="o", model="m", context_len=32768)
    cand = ScoreCandidate(backend=_b("o"), states=[st])
    near = RequestEstimate(prompt_tokens=33000, max_tokens=1)
    far = RequestEstimate(prompt_tokens=int(32768 * FIT_TOLERANCE) + 10, max_tokens=1)
    other = ScoreCandidate(backend=_b("p"))
    assert [c.backend.id for c in filter_fit([cand, other], near)] == ["o", "p"]
    assert [c.backend.id for c in filter_fit([cand, other], far)] == ["p"]


# ------------------------------------------------ live burst, 15 Dec 15:50


def _burst_pool(*, mbp_listed: bool) -> RouterPool:
    """The gateway's own rows for both Macs, as read at 15:55."""
    common = {"engine": "omlx", "loaded": True, "context_len": None}
    mini = ModelState(
        backend_id="peer:mini",
        model="m",
        prefill_tps=513.0,
        decode_tps=97.4,
        parallel_eff=1.5,
        prompt_overhead=167,
        prompt_overhead_uncached=8,
        samples=451,
        **common,
    )
    mbp = ModelState(
        backend_id="peer:mbp",
        model="m",
        prefill_tps=1134.0,
        decode_tps=138.8,
        load_s=9.4,
        parallel_eff=1.8,
        prompt_overhead=9652,
        prompt_overhead_uncached=1460,
        samples=225,
        **common,
    )
    pool = RouterPool()
    pool.scoring = "eta"
    pool.set_backends(
        [
            Backend(
                id=s.backend_id,
                base_url=f"http://{s.backend_id[5:]}/v1",
                local=False,
                max_concurrency=8,
                health=BackendHealth(models=["m"], status="online"),
            )
            for s in (mini, mbp)
        ]
    )
    pool.is_healthy = lambda b, force_refresh=False: True  # type: ignore[method-assign]
    for s in (mini, mbp):
        s.source = "peer+passive"
        pool.model_state.upsert(s)
    if not mbp_listed:
        pool.model_state.set_peer_rows("peer:mbp", [])
    return pool


def _send(pool: RouterPool, n: int) -> list[str]:
    est = RequestEstimate(prompt_tokens=24, max_tokens=200)
    picks = []
    for _ in range(n):
        b = pool.select_backend("m", "least_load", scoring="eta", estimate=est)
        assert b is not None
        pool.acquire(b)
        picks.append(b.id)
    return picks


def test_live_burst_avoids_the_machine_that_unloaded_its_model() -> None:
    """Eight short jobs; the MacBook had unloaded the model 18 minutes
    earlier and stopped listing it. Two went there anyway and took about
    30 s each, against 9 s on the mini."""
    assert set(_send(_burst_pool(mbp_listed=False), 8)) == {"peer:mini"}
    # Loaded on both, the same burst is shared.
    assert set(_send(_burst_pool(mbp_listed=True), 8)) == {"peer:mini", "peer:mbp"}


def test_own_finished_requests_are_not_a_queue() -> None:
    """The engine queue is a snapshot: one of ours can be gone already."""
    pool = _burst_pool(mbp_listed=True)
    [first] = _send(pool, 1)
    row = pool.model_state.get(first, "m")
    assert row is not None
    row.queue_running = 1  # the heartbeat caught our request running
    backend = pool.backend_by_id(first)
    assert backend is not None
    pool.release(backend)
    assert _send(pool, 1) == [first]
    assert pool.eta_history[-1]["inputs"][first]["ahead"] == 0


def test_decision_history_records_what_was_believed() -> None:
    pool = _burst_pool(mbp_listed=False)
    _send(pool, DECISION_HISTORY + 5)
    assert len(pool.eta_history) == DECISION_HISTORY
    last = pool.eta_history[-1]
    assert last["backend_id"] == min(last["candidates"], key=last["candidates"].get)
    assert last["prompt_tokens"] == 24
    assert last["inputs"]["peer:mbp"]["loaded"] is False
    assert last["inputs"]["peer:mbp"]["load_s"] == 9.4
    json.dumps(list(pool.eta_history))
