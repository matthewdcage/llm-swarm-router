"""ETA scoring under contention, and passive-sample hygiene.

Live retest (2026-12-09, gateway at 26ef5c1, scoring = "eta", least_load,
Qwen4-35B-A3B on oMLX on two Macs whose agents send no model_state):

* Mac mini: single stream 74–86 tok/s; 6 concurrent at ~21 tok/s each,
  all finishing together in 7.4–10 s (~1.6 requests' worth of throughput).
* MacBook Pro: single stream 122–131 tok/s; 6 concurrent finished spread
  over 2.5–8.5 s (it runs ~3–4 at once and queues the rest). First request
  was a 15.4 s cold load.

With the old model (work ahead ÷ the peer's advertised max_concurrency = 8),
6-way bursts went 6/0 to one Mac. A 3/3 split finishes in ~5 s.
"""

from __future__ import annotations

import time
from collections import Counter
from unittest.mock import patch

import pytest
from netllm_core.model_state import ModelState, ModelStateStore
from netllm_core.models import Backend, BackendHealth
from netllm_core.pool import RouterPool
from netllm_core.scoring import (
    RequestEstimate,
    ScoreCandidate,
    effective_parallel,
    shared_service_s,
)

M = "Qwen4-35B-A3B-oQ4e-mtp"
MINI, MBP = "peer:098fceb0", "peer:48cacec9"
PROMPT, OUT = 50, 200


@pytest.fixture(autouse=True)
def _online_probes():
    online = {"status": "online", "models": [M], "model_count": 1}
    with (
        patch("netllm_core.pool.probe_openai_compat_sync", return_value=online),
        patch("netllm_core.pool.probe_agent_health_sync", return_value=online),
    ):
        yield


def _peer(bid: str) -> Backend:
    return Backend(
        id=bid,
        base_url=f"http://{bid.replace(':', '-')}:11400/v1",
        local=False,
        agent_id=bid.removeprefix("peer:"),
        max_concurrency=8,  # the peer's advertised cap
        health=BackendHealth(models=[M], status="online"),
    )


def _single(store: ModelStateStore, bid: str, ttft: float, tps: float, n: int) -> None:
    for _ in range(n):
        store.observe(
            bid,
            M,
            latency_s=ttft + OUT / tps,
            ttft_s=ttft,
            prompt_tokens=PROMPT,
            completion_tokens=OUT,
        )


def _learn_measured_profiles(store: ModelStateStore) -> None:
    # MacBook Pro: the first request was a 15.4 s cold load.
    store.observe(
        MBP, M, latency_s=17.0, ttft_s=15.4, prompt_tokens=PROMPT, completion_tokens=OUT
    )
    _single(store, MBP, 0.4, 126.0, 5)
    _single(store, MINI, 0.5, 80.0, 5)
    # MBP 6-way burst: totals spread 2.5–8.5 s. Mean in-flight over each
    # request's lifetime, from the finishing order (6 running until the
    # first finishes at 2.5 s, then one fewer every 1.2 s).
    for latency, conc in [
        (2.5, 6.0),
        (3.7, 5.68),
        (4.9, 5.27),
        (6.1, 4.82),
        (7.3, 4.36),
        (8.5, 3.88),
    ]:
        store.observe(
            MBP,
            M,
            latency_s=latency,
            ttft_s=latency - OUT / 75.0,
            prompt_tokens=PROMPT,
            completion_tokens=OUT,
            concurrency=conc,
        )
    # Mac mini 6-way burst: ~21 tok/s each, all finishing together.
    for _ in range(6):
        store.observe(
            MINI,
            M,
            latency_s=0.5 + OUT / 21.0,
            ttft_s=0.5,
            prompt_tokens=PROMPT,
            completion_tokens=OUT,
            concurrency=6.0,
        )


def test_burst_splits_across_both_macs_by_learned_parallelism() -> None:
    """Acceptance: a simultaneous 6-request burst splits (3–4 on the
    MacBook Pro, the rest on the Mac mini) instead of going 6/0."""
    pool = RouterPool()
    pool.set_backends([_peer(MINI), _peer(MBP)])
    pool.scoring = "eta"
    _learn_measured_profiles(pool.model_state)
    est = RequestEstimate(prompt_tokens=PROMPT, max_tokens=OUT)
    picks: Counter[str] = Counter()
    for _ in range(6):
        b = pool.select_backend(M, "least_load", estimate=est)
        assert b is not None
        pool.acquire(b)  # in flight until the burst ends
        picks[b.id] += 1
    assert 3 <= picks[MBP] <= 4, picks
    assert picks[MINI] == 6 - picks[MBP]


def test_learned_parallelism_matches_the_measurements() -> None:
    store = ModelStateStore()
    _learn_measured_profiles(store)
    mini, mbp = store.get(MINI, M), store.get(MBP, M)
    assert mini is not None and mbp is not None
    # Contended samples never touched the single-stream rates...
    assert mini.decode_tps == pytest.approx(80.0, rel=0.01)
    assert mbp.decode_tps == pytest.approx(126.0, rel=0.01)
    # ...they taught parallelism instead.
    assert 1.4 <= (mini.parallel_eff or 0) <= 2.2
    assert 2.0 <= (mbp.parallel_eff or 0) <= 3.5
    # The advertised cap of 8 is only a ceiling.
    assert effective_parallel(ScoreCandidate(backend=_peer(MBP), states=[mbp])) < 8


def test_unlearned_omlx_prior_is_conservative_and_cap_is_a_ceiling() -> None:
    omlx = ModelState(backend_id=MINI, model=M, engine="omlx")
    assert effective_parallel(ScoreCandidate(backend=_peer(MINI), states=[omlx])) == 2.0
    capped = _peer(MINI)
    capped.max_concurrency = 1
    learned = ModelState(backend_id=MINI, model=M, engine="omlx", parallel_eff=3.0)
    assert effective_parallel(ScoreCandidate(backend=capped, states=[learned])) == 1.0


def test_shared_service_time() -> None:
    # Work that fits the slots runs at single-stream speed.
    assert shared_service_s(1, 2.0, 2.0, 2.0) == 2.0
    # Beyond them the backlog drains at parallel× single-stream speed.
    assert shared_service_s(5, 2.0, 2.0, 2.0) == pytest.approx(6.0)
    # Others' work is costed at its own (full) size, not this request's.
    assert shared_service_s(1, 1.0, 9.0, 1.0) == pytest.approx(10.0)


def test_cold_load_sample_does_not_move_ttft() -> None:
    """Acceptance: a 15 s cold-load TTFT goes to load_s, not ttft_ms."""
    store = ModelStateStore()
    _single(store, MBP, 0.4, 126.0, 5)
    before = store.get(MBP, M)
    assert before is not None
    ttft, prefill, decode = before.ttft_ms, before.prefill_tps, before.decode_tps
    before.loaded = False  # evicted (engine probe), then requested again
    store.observe(
        MBP, M, latency_s=17.0, ttft_s=15.4, prompt_tokens=PROMPT, completion_tokens=OUT
    )
    after = store.get(MBP, M)
    assert after is not None
    assert after.ttft_ms == ttft and after.prefill_tps == prefill
    assert after.decode_tps == decode
    assert after.load_s == pytest.approx(15.4 - PROMPT / prefill, rel=0.01)


def test_cold_load_on_a_row_never_seen_before() -> None:
    """The live case: the very first request to a peer was the load."""
    store = ModelStateStore()
    store.observe(
        MBP, M, latency_s=17.0, ttft_s=15.4, prompt_tokens=PROMPT, completion_tokens=OUT
    )
    row = store.get(MBP, M)
    assert row is not None
    assert row.ttft_ms is None and row.decode_tps is None
    assert row.load_s is not None and row.load_s > 15.0


def test_long_prompt_prefill_is_not_mistaken_for_a_load() -> None:
    store = ModelStateStore()
    store.observe(
        MBP, M, latency_s=50.0, ttft_s=45.0, prompt_tokens=40000, completion_tokens=OUT
    )
    row = store.get(MBP, M)
    assert row is not None and row.load_s is None
    assert row.ttft_ms == pytest.approx(45000.0)


def test_retuned_engine_converges_within_a_few_samples() -> None:
    """Acceptance: a row at 9 tok/s reaches ~80 within ~5 consistent
    samples (live: the Mac mini's EWMA was still 32.9 long after the
    retune)."""
    store = ModelStateStore()
    _single(store, MINI, 0.5, 9.0, 20)
    row = store.get(MINI, M)
    assert row is not None and row.decode_tps == pytest.approx(9.0, rel=0.01)
    seen = []
    for _ in range(5):
        _single(store, MINI, 0.5, 80.0, 1)
        seen.append(row.decode_tps)
    assert seen[-1] == pytest.approx(80.0, rel=0.05), seen
    assert seen[2] == pytest.approx(80.0, rel=0.05), "converged by the 3rd sample"


def test_a_single_outlier_does_not_reset_the_ewma() -> None:
    store = ModelStateStore()
    _single(store, MINI, 0.5, 80.0, 10)
    _single(store, MINI, 0.5, 9.0, 1)  # one slow sample (thermal blip)
    _single(store, MINI, 0.5, 80.0, 1)
    _single(store, MINI, 0.5, 9.0, 1)
    row = store.get(MINI, M)
    assert row is not None and row.decode_tps is not None
    assert row.decode_tps > 50.0


def test_settings_change_resets_passive_speeds() -> None:
    store = ModelStateStore()
    _single(store, MINI, 0.5, 9.0, 10)
    assert store.note_settings(MINI, M, "fp-a") is False, "first fingerprint"
    assert store.note_settings(MINI, M, "fp-a") is False
    assert store.note_settings(MINI, M, "fp-b") is True
    row = store.get(MINI, M)
    assert row is not None
    assert row.decode_tps is None and row.ttft_ms is None and row.samples == 0


def test_peer_fingerprint_change_resets_our_passive_rows() -> None:
    store = ModelStateStore()
    store.set_peer_rows(MINI, [ModelState(backend_id="omlx", model=M, settings_fp="a")])
    _single(store, MINI, 0.5, 9.0, 10)
    store.set_peer_rows(MINI, [ModelState(backend_id="omlx", model=M, settings_fp="b")])
    row = store.get(MINI, M)
    assert row is not None and row.decode_tps is None
    assert row.settings_fp == "b"


def test_mean_concurrency_is_time_weighted() -> None:
    pool = RouterPool()
    b = _peer(MBP)
    pool.set_backends([b])
    clock = [1000.0]
    with patch("netllm_core.pool.time.monotonic", side_effect=lambda: clock[0]):
        pool.acquire(b)  # ours, at t=0
        clock[0] += 1.0
        pool.acquire(b)  # a second one for the remaining 3 s
        clock[0] += 3.0
        assert pool.mean_concurrency(b.id, 4.0) == pytest.approx(1.75)
        assert pool.mean_concurrency(b.id, 1.0) == pytest.approx(2.0)
        pool.release(b)
        pool.release(b)
        clock[0] += 10.0
        # Nothing ran: never below 1 (the request itself was running).
        assert pool.mean_concurrency(b.id, 5.0) == 1.0
    assert time.monotonic() > 0
