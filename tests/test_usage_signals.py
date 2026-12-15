"""Exact engine-reported usage signals in ETA routing.

The numbers are from a live retest of oMLX on two Macs (Qwen4-35B-A3B, a
~10-token user message, max_tokens 20), where oMLX prepends a hidden prompt
of thousands of tokens and reports exact timing and cache fields in usage.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from netllm_agent.service.accounting import (
    AccountingMixin,
    AttemptRecorder,
    signals_from_response,
    signals_from_sse_chunk,
)
from netllm_agent.telemetry import TelemetryService
from netllm_core.model_state import ModelState, ModelStateStore
from netllm_core.models import Backend, BackendHealth
from netllm_core.pool import RouterPool
from netllm_core.scoring import (
    RequestEstimate,
    ScoreCandidate,
    filter_fit,
    score_candidates,
)
from netllm_core.usage_signals import UsageSignals, parse_usage_signals

M = "qwen4-35b-a3b"
MINI, MBP = "mac-mini", "mbp"
EST = 10  # the router's estimate of the ~10-token user message


@pytest.fixture(autouse=True)
def _no_probes():
    online = {"status": "online", "models": [M], "model_count": 1}
    with (
        patch("netllm_core.pool.probe_openai_compat_sync", return_value=online),
        patch("netllm_core.pool.probe_agent_health_sync", return_value=online),
    ):
        yield


def _omlx_usage(
    prompt: int,
    cached: int,
    *,
    load: float | None,
    ttft: float,
    gen_tps: float,
    completion: int = 20,
    reasoning: int = 20,
) -> dict:
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": {"cached_tokens": cached},
        "completion_tokens_details": {"reasoning_tokens": reasoning},
        "time_to_first_token": ttft,
        "generation_tokens_per_second": gen_tps,
    }
    if load is not None:
        usage["model_load_duration"] = load
    return usage


# Live first calls after a restart.
MINI_FIRST = _omlx_usage(3326, 3322, load=7.43, ttft=0.21, gen_tps=58.8)
MBP_FIRST = _omlx_usage(9663, 0, load=8.36, ttft=6.67, gen_tps=77.8)
MBP_NEXT = _omlx_usage(9663, 9659, load=0.0, ttft=0.2, gen_tps=77.8)


def _observe(
    store: ModelStateStore,
    bid: str,
    usage: dict,
    *,
    wall_ttft: float | None = None,
    latency: float = 1.0,
    max_tokens: int | None = 20,
) -> ModelState:
    return store.observe(
        bid,
        M,
        latency_s=latency,
        ttft_s=wall_ttft,
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        engine="omlx",
        usage=parse_usage_signals(usage),
        estimated_prompt_tokens=EST,
        max_tokens=max_tokens,
    )


# ---------------------------------------------------------------- parsing


def test_parse_omlx_usage() -> None:
    sig = parse_usage_signals(MINI_FIRST)
    assert sig.load_s == pytest.approx(7.43)
    assert sig.ttft_s == pytest.approx(0.21)
    assert sig.decode_tps == pytest.approx(58.8)
    assert sig.cached_tokens == 3322
    assert sig.reasoning_tokens == 20
    assert sig.prompt_tokens_total is None


def test_parse_top_level_cached_and_anthropic_cache_read() -> None:
    assert parse_usage_signals({"cached_tokens": 12}).cached_tokens == 12
    anth = parse_usage_signals(
        {
            "input_tokens": 5,
            "cache_read_input_tokens": 3000,
            "cache_creation_input_tokens": 20,
            "output_tokens": 9,
        },
        finish_reason="max_tokens",
    )
    assert anth.cached_tokens == 3000
    assert anth.prompt_tokens_total == 3025
    assert anth.truncated is True


def test_parse_drops_garbage_and_reports_nothing_for_plain_usage() -> None:
    sig = parse_usage_signals(
        {
            "time_to_first_token": -1,
            "model_load_duration": "soon",
            "generation_tokens_per_second": float("nan"),
            "prompt_tokens_per_second": 0,
        }
    )
    assert not sig
    plain = parse_usage_signals({"prompt_tokens": 10, "completion_tokens": 3})
    assert not plain
    assert not parse_usage_signals(None)
    assert parse_usage_signals(None, finish_reason="stop").truncated is False


def test_signals_from_stream_final_chunk_and_body() -> None:
    content = 'data: {"choices":[{"delta":{"content":"Hi"},"finish_reason":null}]}\n\n'
    assert not signals_from_sse_chunk(content)
    final = (
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
        f"data: {json.dumps({'choices': [], 'usage': MBP_FIRST})}\n\n"
        "data: [DONE]\n\n"
    )
    sig = signals_from_sse_chunk(final)
    assert sig.load_s == pytest.approx(8.36) and sig.cached_tokens == 0
    assert sig.truncated is True
    body = {"choices": [{"finish_reason": "stop"}], "usage": MINI_FIRST}
    got = signals_from_response(body)
    assert got.cached_tokens == 3322 and got.truncated is False
    assert not signals_from_response("not a dict")


def test_anthropic_stream_merges_across_events() -> None:
    start = (
        "event: message_start\n"
        'data: {"type":"message_start","message":{"usage":'
        '{"input_tokens":4,"cache_read_input_tokens":3322}}}\n\n'
    )
    delta = (
        "event: message_delta\n"
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        '"usage":{"output_tokens":80}}\n\n'
    )
    sig = signals_from_sse_chunk(start)
    sig.merge(signals_from_sse_chunk(delta))
    assert sig.cached_tokens == 3322 and sig.prompt_tokens_total == 3326
    assert sig.truncated is False


# ------------------------------------------------------- exact signals first


def test_reported_load_is_the_load_and_is_subtracted_from_ttft() -> None:
    """Mac mini, first call: a 7.43 s load, then 0.21 s to the first token.
    The wall-clock TTFT (7.64 s) must not land in ttft_ms."""
    store = ModelStateStore()
    st = _observe(store, MINI, MINI_FIRST, wall_ttft=7.64, latency=8.0)
    assert st.load_s == pytest.approx(7.43)
    assert st.ttft_ms == pytest.approx(210.0)
    # Only 4 tokens were actually prefilled: no prefill rate from that.
    assert st.prefill_tps is None
    # 20 completion tokens: too short to say anything about decode.
    assert st.decode_tps is None


def test_wall_ttft_minus_reported_load_without_engine_ttft() -> None:
    usage = {"prompt_tokens": 900, "completion_tokens": 5, "model_load_duration": 8.0}
    store = ModelStateStore()
    st = _observe(store, MBP, usage, wall_ttft=8.6, latency=9.0, max_tokens=None)
    assert st.load_s == pytest.approx(8.0)
    assert st.ttft_ms == pytest.approx(600.0)
    assert st.prefill_tps == pytest.approx(900 / 0.6)


def test_reported_load_skips_the_cold_heuristic() -> None:
    """A long prefill on a fresh row looks like a load to the heuristic
    (wall TTFT far beyond prompt/2000 pp/s). A reported load of 0.0 says it
    wasn't one."""
    store = ModelStateStore()
    usage = {
        "prompt_tokens": 9663,
        "completion_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 0},
        "model_load_duration": 0.0,
        "time_to_first_token": 6.67,
    }
    st = _observe(store, MBP, usage, wall_ttft=6.8, latency=8.0, max_tokens=None)
    assert st.load_s is None
    assert st.ttft_ms == pytest.approx(6670.0)
    assert st.prefill_tps == pytest.approx(9663 / 6.67, rel=1e-3)  # ≈ 1449 pp/s


def test_mbp_first_call_prefill_from_engine_ttft() -> None:
    store = ModelStateStore()
    st = _observe(store, MBP, MBP_FIRST, wall_ttft=15.03, latency=15.3)
    assert st.load_s == pytest.approx(8.36)
    assert st.ttft_ms == pytest.approx(6670.0)
    assert st.prefill_tps == pytest.approx(1449, rel=0.01)


def test_engine_decode_rate_feeds_the_fit_even_non_streaming() -> None:
    """Non-streaming with a prompt larger than the completion used to give
    no decode sample at all; the engine's own rate is exact."""
    store = ModelStateStore()
    usage = {
        "prompt_tokens": 2000,
        "completion_tokens": 200,
        "generation_tokens_per_second": 77.8,
    }
    st = _observe(store, MBP, usage, latency=4.0, max_tokens=None)
    assert st.decode_tps == pytest.approx(77.8)
    # Contended: the engine's per-request rate is still a contended sample.
    store.observe(
        MBP,
        M,
        latency_s=8.0,
        prompt_tokens=2000,
        completion_tokens=200,
        usage=parse_usage_signals({**usage, "generation_tokens_per_second": 38.9}),
        concurrency=4.0,
    )
    row = store.get(MBP, M)
    assert row is not None
    assert row.decode_tps == pytest.approx(77.8, rel=0.05)
    assert row.parallel_eff == pytest.approx(2.0, abs=0.1)


def test_cached_prompt_engine_prefill_rate_not_trusted() -> None:
    """An engine prefill rate over a partly cached prompt may count the
    cached tokens; the rate comes from the uncached tokens instead."""
    store = ModelStateStore()
    usage = {
        "prompt_tokens": 5000,
        "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 3000},
        "time_to_first_token": 2.0,
        "prompt_tokens_per_second": 2500.0,
    }
    st = _observe(store, MBP, usage, max_tokens=None)
    assert st.prefill_tps == pytest.approx(1000.0)


# ------------------------------------------------------- hidden-prompt overhead


def test_overhead_learned_from_live_numbers() -> None:
    store = ModelStateStore()
    mini = _observe(store, MINI, MINI_FIRST, wall_ttft=7.64)
    assert mini.prompt_overhead == 3326 - EST
    # Its paged cache survived the load: none of the overhead was prefilled.
    assert mini.prompt_overhead_uncached == 0

    mbp = _observe(store, MBP, MBP_FIRST, wall_ttft=15.03)
    assert mbp.prompt_overhead == 9663 - EST
    # The load emptied the cache; that says nothing about steady state.
    assert mbp.prompt_overhead_uncached is None
    mbp = _observe(store, MBP, MBP_NEXT, wall_ttft=0.25)
    assert mbp.prompt_overhead == 9663 - EST
    assert mbp.prompt_overhead_uncached == 0


def test_overhead_not_learned_from_large_estimates() -> None:
    store = ModelStateStore()
    st = store.observe(
        MBP,
        M,
        latency_s=10.0,
        prompt_tokens=40_000,
        completion_tokens=10,
        estimated_prompt_tokens=36_000,
    )
    assert st.prompt_overhead is None


def _cand(bid: str, state: ModelState, *, context: int | None = None) -> ScoreCandidate:
    if context is not None:
        state.context_len = context
    return ScoreCandidate(
        backend=Backend(
            id=bid,
            base_url=f"http://{bid}:1/v1",
            local=True,
            health=BackendHealth(models=[M], status="online"),
        ),
        states=[state],
    )


def _row(bid: str, **kw) -> ModelState:
    base = {
        "loaded": True,
        "prefill_tps": 1449.0,
        "decode_tps": 77.8,
        "samples": 10,
        "engine": "omlx",
    }
    base.update(kw)
    return ModelState(backend_id=bid, model=M, **base)


def test_uncached_overhead_is_added_to_the_prefill_estimate() -> None:
    est = RequestEstimate(prompt_tokens=EST, max_tokens=20)
    # Only the first (cold-cache) call seen: the whole overhead is prefilled.
    cold_cache = _cand(MBP, _row(MBP, prompt_overhead=9653))
    [s] = score_candidates([cold_cache], est)
    assert s.parts["prefill"] == pytest.approx((EST + 9653) / 1449.0)  # ≈ 6.67 s
    # Once the engine shows its cache serves it, only the payload remains.
    warm = _cand(MBP, _row(MBP, prompt_overhead=9653, prompt_overhead_uncached=0))
    [s] = score_candidates([warm], est)
    assert s.parts["prefill"] == pytest.approx(EST / 1449.0)
    # An unloaded row's cache may be empty: the full overhead applies.
    unloaded = _cand(
        MBP, _row(MBP, prompt_overhead=9653, prompt_overhead_uncached=0, loaded=False)
    )
    [s] = score_candidates([unloaded], est)
    assert s.parts["prefill"] == pytest.approx((EST + 9653) / 1449.0)
    assert s.parts["cold"] > 0


def test_overhead_counts_toward_context_fit() -> None:
    est = RequestEstimate(prompt_tokens=EST, max_tokens=20)
    small = _cand(MBP, _row(MBP, prompt_overhead=9653), context=8192)
    big = _cand(MINI, _row(MINI, prompt_overhead=3316), context=32768)
    assert [c.backend.id for c in filter_fit([small, big], est)] == [MINI]
    # Without the overhead the 10-token request fits both.
    plain = _cand(MBP, _row(MBP), context=8192)
    assert len(filter_fit([plain, big], est)) == 2


# ------------------------------------------------- real cached prefix (item 4)


def _b(bid: str) -> Backend:
    return Backend(
        id=bid,
        base_url=f"http://{bid}:1/v1",
        local=True,
        health=BackendHealth(models=[M], status="online"),
    )


def test_measured_cached_prefix_replaces_the_guess() -> None:
    """Turn 2 of a conversation on the MBP: the router guesses the cached
    prefix from the earlier messages (~10 tokens) and misses the 9.6k-token
    hidden prompt; the engine said turn 1 was 9,663 tokens."""
    pool = RouterPool()
    pool.set_backends([_b(MBP), _b(MINI)])
    pool.scoring = "eta"
    pool.model_state.upsert(_row(MBP, prompt_overhead=9653))
    key = "conv"
    pool._note_session_served(key, MBP)  # noqa: SLF001
    pool.note_session_usage(key, MBP, 9663, 0)
    turn2 = RequestEstimate(
        prompt_tokens=40, cached_prefix_tokens=10, max_tokens=20, session_key=key
    )
    assert pool.select_backend(M, "least_load", estimate=turn2).id == MBP
    assert pool.last_eta_decision["sticky"] == MBP
    parts = pool.last_eta_decision["parts"]
    # 40 + 9653 engine tokens, 9663 cached: 30 left to prefill.
    assert parts["prefill"] == pytest.approx(30 / 1449.0, abs=1e-3)


def test_measured_prefix_only_on_the_node_that_served_it() -> None:
    pool = RouterPool()
    pool.note_session_usage("k", MBP, 9663, 0)
    assert pool._measured_session_prefix("k", MBP) == 9663  # noqa: SLF001
    assert pool._measured_session_prefix("k", MINI) is None  # noqa: SLF001
    assert pool._measured_session_prefix("other", MBP) is None  # noqa: SLF001


def test_cache_miss_on_a_warm_turn_shrinks_the_carried_prefix() -> None:
    """Predicted 9,663 cached, the engine served 12: it isn't keeping this
    conversation, so the next turn is not promised a big discount."""
    pool = RouterPool()
    pool.note_session_usage("k", MBP, 9663, 0)
    pool.note_session_usage("k", MBP, 9700, 12)
    assert pool._measured_session_prefix("k", MBP) == 12  # noqa: SLF001
    # A real hit carries the whole new prompt forward.
    pool.note_session_usage("k", MBP, 9800, 9700)
    pool.note_session_usage("k", MBP, 9900, 9800)
    assert pool._measured_session_prefix("k", MBP) == 9900  # noqa: SLF001


def test_measured_discount_beats_a_guess_that_missed_the_hidden_prompt() -> None:
    est_guess = RequestEstimate(prompt_tokens=40, cached_prefix_tokens=10)
    est_measured = RequestEstimate(
        prompt_tokens=40, cached_prefix_tokens=9663, cached_prefix_measured=True
    )
    cand = _cand(MBP, _row(MBP, prompt_overhead=9653))
    [guess] = score_candidates([cand], est_guess, sticky_id=MBP)
    [measured] = score_candidates([cand], est_measured, sticky_id=MBP)
    assert guess.parts["prefill"] == pytest.approx((40 + 9653 - 10) / 1449.0)
    assert measured.parts["prefill"] == pytest.approx(30 / 1449.0)


# ------------------------------------------------------------ reasoning tokens


def test_reasoning_only_reply_does_not_shrink_expected_output() -> None:
    """20 of 20 completion tokens spent reasoning: the model was cut off,
    so it says "at least 20", not "answers in 20"."""
    store = ModelStateStore()
    row = store.upsert(ModelState(backend_id=MBP, model=M, output_tokens_ewma=300))
    _observe(store, MBP, MBP_NEXT, wall_ttft=0.25, max_tokens=None)
    assert row.output_tokens_ewma == 300
    # Nothing known yet: a truncated reply doesn't seed the EWMA either.
    fresh = _observe(store, MINI, MINI_FIRST, wall_ttft=7.64)
    assert fresh.output_tokens_ewma is None


def test_complete_replies_count_reasoning_as_output() -> None:
    store = ModelStateStore()
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 400,
        "completion_tokens_details": {"reasoning_tokens": 300},
    }
    st = store.observe(
        MBP,
        M,
        latency_s=5.0,
        prompt_tokens=100,
        completion_tokens=400,
        usage=parse_usage_signals(usage, finish_reason="stop"),
        max_tokens=2048,
    )
    assert st.output_tokens_ewma == 400
    # An engine that counts reasoning apart from completion_tokens.
    other = store.observe(
        MINI,
        M,
        latency_s=5.0,
        completion_tokens=100,
        usage=UsageSignals(reasoning_tokens=300, truncated=False),
    )
    assert other.output_tokens_ewma == 400
    # Hitting max_tokens is truncation even without a finish reason; above
    # the EWMA it still raises it.
    st = store.observe(MBP, M, latency_s=5.0, completion_tokens=800, max_tokens=800)
    assert st.output_tokens_ewma == pytest.approx(0.8 * 400 + 0.2 * 800, abs=1)


# ---------------------------------------------------- accounting end to end


class _Service:
    _usage_from_response = staticmethod(AccountingMixin._usage_from_response)

    def __init__(self, pool: RouterPool, tmp: Path) -> None:
        self.pool = pool
        self.telemetry = TelemetryService(stats_path=tmp / "stats.json")
        self._request_count = 0

    def _mark_shard_success(self, shard: object) -> None:
        pass


def test_recorder_threads_usage_into_model_state_and_session(tmp_path: Path) -> None:
    pool = RouterPool()
    backend = _b(MBP)
    backend.provider = "omlx"
    pool.set_backends([backend])
    estimate = RequestEstimate(prompt_tokens=EST, max_tokens=20, session_key="conv")
    plan = SimpleNamespace(
        model=M,
        shard=None,
        source=SimpleNamespace(id="cursor"),
        policy_key="0:local-openai",
        api_format="openai",
        exact_model_only=False,
        estimate=estimate,
    )
    recorder = AttemptRecorder(_Service(pool, tmp_path), plan)  # type: ignore[arg-type]
    recorder.success_from_result(
        backend=backend,
        model=M,
        result={"choices": [{"finish_reason": "length"}], "usage": MBP_FIRST},
        latency_s=15.3,
    )
    row = pool.model_state.get(MBP, M)
    assert row is not None
    assert row.load_s == pytest.approx(8.36)
    assert row.ttft_ms == pytest.approx(6670.0)
    assert row.prompt_overhead == 9663 - EST
    assert pool._measured_session_prefix("conv", MBP) == 9663  # noqa: SLF001


# ------------------------------------------------- waiting is not loading


def test_engine_that_times_itself_but_reports_no_load_did_not_load() -> None:
    """Live Mac mini: 27.8 s to the first token of a 127k prompt, on a model
    that was loaded. oMLX leaves ``model_load_duration`` out at 1 s or less."""
    store = ModelStateStore()
    usage = _omlx_usage(127085, 123546, load=None, ttft=27.79, gen_tps=60.0)
    st = _observe(store, MINI, usage, wall_ttft=27.9, latency=30.0)
    assert st.load_s is None
    assert st.ttft_ms == pytest.approx(27790.0)


def test_mac_mini_history_ends_near_its_real_load_time() -> None:
    """Four real loads, plus one 261 s queue wait on a stream that was then
    aborted and so carried no usage. That row used to end at 44.0 s."""
    store = ModelStateStore()
    for load in (8.3, 10.3, 7.4):
        _observe(
            store, MINI, _omlx_usage(3320, 3316, load=load, ttft=0.2, gen_tps=59.0)
        )
    before = store.get(MINI, M)
    assert before is not None
    learned, ttft_ms = before.load_s, before.ttft_ms
    st = store.observe(MINI, M, latency_s=372.0, ttft_s=261.2, engine="omlx")
    assert st.load_s == learned
    assert st.ttft_ms == ttft_ms
    _observe(store, MINI, _omlx_usage(3320, 4, load=9.9, ttft=0.2, gen_tps=59.0))
    assert 7.4 <= (st.load_s or 0) <= 10.3


def test_other_engines_still_get_the_guess() -> None:
    """Ollama and LM Studio report nothing: TTFT is all there is to go on."""
    store = ModelStateStore()
    st = store.observe("ollama", M, latency_s=17.0, ttft_s=16.3, prompt_tokens=40)
    assert st.load_s is not None and st.load_s > 15.0
