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
    # Proportional to aggregate throughput (MBP ~3.4x the Mac mini's), so
    # 4-5 on the MBP; never 6/0.
    assert 4 <= picks[MBP] <= 5, picks
    assert picks[MINI] == 6 - picks[MBP] >= 1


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
    # A 50-token prompt is below PREFILL_SAMPLE_MIN_TOKENS, so no prefill
    # rate was learned and the heuristic used its optimistic 1000 pp/s.
    assert prefill is None
    assert after.load_s == pytest.approx(15.4 - PROMPT / 1000.0, rel=0.01)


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
    """On a row with history, a long prefill stays a prefill. (A row's very
    first sample is the exception: see test_fresh_row_first_sample_*.)"""
    store = ModelStateStore()
    _single(store, MBP, 0.4, 126.0, 1)
    store.observe(
        MBP, M, latency_s=50.0, ttft_s=45.0, prompt_tokens=40000, completion_tokens=OUT
    )
    row = store.get(MBP, M)
    assert row is not None and row.load_s is None
    assert row.ttft_ms is not None and row.ttft_ms > 400.0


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


# ------------------------------------------------- live replay (5edc1b0)
#
# Gateway freshly restarted (empty state), Macs on 0.5.2.0. One pinned
# 20-token warm-up per node, both cold loads, then default-routed 6- and
# 10-way bursts of 200-token streams with the splits seen live. Engines
# simulated by processor sharing at the measured rates: Mac mini ~80 tok/s
# single, ~1.6 effective slots (6-way ~21 each); MBP ~125 single, ~3.5
# slots (6-way ~73 each). Before the fix this froze decode/TTFT at the
# warm-up sample and learned parallel_eff 6.4 / 5.7.

_TRUE = {MINI: (80.0, 1.6), MBP: (125.0, 3.5)}
_LIVE_SPLITS = [(1, 5), (4, 2), (6, 0), (2, 4), (5, 5), (2, 8), (6, 4), (8, 2)]


def _replay_live(store: ModelStateStore) -> None:
    store.observe(
        MINI, M, latency_s=8.5, ttft_s=8.31, prompt_tokens=3326, completion_tokens=20
    )
    store.observe(
        MBP, M, latency_s=15.1, ttft_s=14.98, prompt_tokens=9663, completion_tokens=20
    )
    for mbp_n, mini_n in _LIVE_SPLITS:
        for bid, k in ((MBP, mbp_n), (MINI, mini_n)):
            r1, slots = _TRUE[bid]
            rate = r1 * min(1.0, slots / k) if k else 0.0
            for _ in range(k):
                store.observe(
                    bid,
                    M,
                    latency_s=0.5 + OUT / rate,
                    ttft_s=0.5,
                    prompt_tokens=PROMPT,
                    completion_tokens=OUT,
                    concurrency=float(k),
                )


def test_fresh_row_first_sample_cold_load_goes_to_load_s() -> None:
    """Bug 1 acceptance: a fresh row's first sample with TTFT 15 s and 10
    prompt tokens lands in load_s; ttft_ms / prefill_tps stay None."""
    store = ModelStateStore()
    store.observe(
        MBP, M, latency_s=15.2, ttft_s=15.0, prompt_tokens=10, completion_tokens=20
    )
    row = store.get(MBP, M)
    assert row is not None
    assert row.ttft_ms is None and row.prefill_tps is None
    assert row.load_s == pytest.approx(15.0, abs=0.1)


def test_fresh_row_first_sample_with_a_big_prompt_is_still_a_load() -> None:
    """The live case: 3.3k / 9.7k-token warm-ups, 8.3 s / 15.0 s TTFT."""
    store = ModelStateStore()
    _replay_live(store)
    for bid in (MINI, MBP):
        row = store.get(bid, M)
        assert row is not None and row.load_s is not None, bid
        # Never the polluted load sample: None until a single-stream sample.
        assert row.ttft_ms is None or row.ttft_ms < 1000.0, bid
        assert row.prefill_tps is None or row.prefill_tps < 400.0


def test_a_fresh_but_fast_first_sample_is_not_a_load() -> None:
    store = ModelStateStore()
    store.observe(
        MBP, M, latency_s=2.0, ttft_s=0.4, prompt_tokens=PROMPT, completion_tokens=OUT
    )
    row = store.get(MBP, M)
    assert row is not None and row.load_s is None and row.ttft_ms == 400.0


def test_short_completions_never_set_the_decode_rate() -> None:
    store = ModelStateStore()
    store.observe(
        MINI, M, latency_s=0.68, ttft_s=0.5, prompt_tokens=PROMPT, completion_tokens=20
    )
    row = store.get(MINI, M)
    assert row is not None and row.decode_tps is None


def test_live_replay_learns_real_parallelism_without_uncontended_samples() -> None:
    """Bug 2 acceptance: parallel_eff ~1.4-2 (mini) and ~3-4 (MBP), from a
    sequence where almost every sample was contended."""
    store = ModelStateStore()
    _replay_live(store)
    mini, mbp = store.get(MINI, M), store.get(MBP, M)
    assert mini is not None and mbp is not None
    assert 1.3 <= (mini.parallel_eff or 0) <= 2.0, mini.parallel_eff
    assert 3.0 <= (mbp.parallel_eff or 0) <= 4.0, mbp.parallel_eff
    # The aggregate (what bursts are scored on) is right even where the
    # samples can't separate rate from slots (every mini burst ran > 1.6).
    for row, (r1, slots) in ((mini, _TRUE[MINI]), (mbp, _TRUE[MBP])):
        assert row.decode_tps is not None and row.parallel_eff is not None
        assert row.decode_tps * row.parallel_eff == pytest.approx(r1 * slots, rel=0.1)
    assert mbp.decode_tps == pytest.approx(125.0, rel=0.1)


def test_live_replay_then_bursts_split_consistently() -> None:
    pool = RouterPool()
    mini_b, mbp_b = _peer(MINI), _peer(MBP)
    pool.set_backends([mini_b, mbp_b])
    pool.scoring = "eta"
    _replay_live(pool.model_state)
    est = RequestEstimate(prompt_tokens=PROMPT, max_tokens=OUT)
    for size, (lo, hi) in ((6, (4, 5)), (10, (7, 8)), (6, (4, 5))):
        picks: Counter[str] = Counter()
        taken = []
        for _ in range(size):
            b = pool.select_backend(M, "least_load", estimate=est)
            assert b is not None
            pool.acquire(b)
            taken.append(b)
            picks[b.id] += 1
        assert lo <= picks[MBP] <= hi, (size, picks)
        for b in taken:
            pool.release(b)


def test_peer_heartbeat_load_does_not_inflate_concurrency() -> None:
    """Live at 635aa0d: a peer row's in_flight is rebuilt from the peer's
    heartbeat (which already counts our forwarded requests) plus our own
    hops. Releasing on the pre-heartbeat row leaves the rebuilt row at the
    stale reported load, so the next burst integrated 6 + 6 + its own and a
    6-way burst learned parallel_eff 10.9. mean_concurrency must count only
    our own requests, once, across heartbeat row rebuilds."""
    pool = RouterPool()
    row = _peer(MINI)
    pool.set_backends([row])
    for _ in range(6):
        pool.acquire(row)
    fresh = _peer(MINI)
    fresh.in_flight = 6  # the peer reports our 6 as its load
    pool.merge_backends([fresh])
    for _ in range(6):
        pool.release(row)  # the engine still holds the pre-heartbeat row
    rebuilt = next(b for b in pool.backends if b.id == MINI)
    time.sleep(0.03)
    for _ in range(6):  # the next burst lands on the rebuilt row
        pool.acquire(rebuilt)
    time.sleep(0.05)
    assert pool.mean_concurrency(MINI, 0.04) == pytest.approx(6.0, abs=0.05)


def test_peer_row_load_is_not_double_counted_or_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Routing's view of a peer's load (Backend.in_flight, read by
    least_load and by the ETA scorer's requests-ahead): the heartbeat
    already counts our forwarded requests, so our hops are a floor, not an
    addition; releases on the pre-heartbeat row reach the rebuilt one; and
    a lagging report doesn't show our finished requests as a queue."""
    import netllm_core.pool as pool_mod

    clock = [1000.0]
    monkeypatch.setattr(pool_mod.time, "monotonic", lambda: clock[0])
    pool = RouterPool()
    row = _peer(MINI)
    pool.set_backends([row])

    def heartbeat(reported: int) -> int:
        fresh = _peer(MINI)
        fresh.in_flight = reported
        pool.merge_backends([fresh])
        return next(b for b in pool.backends if b.id == MINI).in_flight

    for _ in range(6):
        pool.acquire(row)
    assert heartbeat(6) == 6  # ours, counted once
    rebuilt = next(b for b in pool.backends if b.id == MINI)
    clock[0] += 5.0
    for _ in range(6):
        pool.release(row)
    assert rebuilt.in_flight == 0
    # The next refresh re-applies the snapshot that still has our 6.
    assert heartbeat(6) == 0
    # Someone else's load still shows, net of our recent completions...
    assert heartbeat(9) == 3
    # ...and in full once our completions are older than any snapshot.
    clock[0] += pool_mod.PEER_REPORT_LAG_S + 1
    assert heartbeat(3) == 3


# ------------------------------------- live replay at 635aa0d, end to end
#
# The same live sequence, but through the gateway's real counting path:
# RouterPool.acquire/release, peer rows rebuilt by heartbeats that report
# our own forwarded requests (and lag: the heartbeat after a burst still
# reports it), mean_concurrency on a simulated clock, and observe() as
# accounting calls it. At 635aa0d this learned P 10.9 (mini) / 7.2 (MBP)
# and sent 6-way bursts 0/6 to the mini.

_LIVE_SPLITS_635 = [(1, 5), (0, 6), (0, 6), (0, 6), (8, 2), (8, 2), (8, 2), (7, 3)]


def _replay_through_pool(monkeypatch: pytest.MonkeyPatch) -> RouterPool:
    import netllm_core.pool as pool_mod

    clock = [1000.0]
    monkeypatch.setattr(pool_mod.time, "monotonic", lambda: clock[0])
    pool = RouterPool()
    pool.set_backends([_peer(MINI), _peer(MBP)])
    pool.scoring = "eta"
    store = pool.model_state

    def row(bid: str):
        return next(b for b in pool.backends if b.id == bid)

    def heartbeat(reported: dict[str, int]) -> None:
        fresh = []
        for bid in (MINI, MBP):
            b = _peer(bid)
            b.in_flight = reported.get(bid, 0)
            fresh.append(b)
        pool.merge_backends(fresh)

    # Cold warm-ups, one at a time.
    for bid, ttft, prompt in ((MINI, 8.31, 3326), (MBP, 14.98, 9663)):
        b = row(bid)
        pool.acquire(b)
        clock[0] += ttft + 0.2
        store.observe(
            bid,
            M,
            latency_s=ttft + 0.2,
            ttft_s=ttft,
            prompt_tokens=prompt,
            completion_tokens=20,
            concurrency=pool.mean_concurrency(bid, ttft + 0.2),
        )
        pool.release(b)
        clock[0] += 2.0
    for mbp_n, mini_n in _LIVE_SPLITS_635:
        counts = {MBP: mbp_n, MINI: mini_n}
        held = {bid: [row(bid)] * k for bid, k in counts.items()}
        start = clock[0]
        for bid, rows in held.items():
            for b in rows:
                pool.acquire(b)
        clock[0] += 0.3
        heartbeat(counts)  # mid-burst: the peers report our requests
        ends = []
        for bid, k in counts.items():
            if k:
                r1, slots = _TRUE[bid]
                ends.append((start + 0.5 + OUT / (r1 * min(1.0, slots / k)), bid))
        for end, bid in sorted(ends):
            clock[0] = max(clock[0], end)
            latency = clock[0] - start
            for b in held[bid]:
                store.observe(
                    bid,
                    M,
                    latency_s=latency,
                    ttft_s=0.5,
                    prompt_tokens=PROMPT,
                    completion_tokens=OUT,
                    concurrency=pool.mean_concurrency(bid, latency),
                )
                pool.release(b)  # the pre-heartbeat row
        heartbeat(counts)  # lagging: still reports the finished burst
        clock[0] += 3.0
    return pool


def test_live_635_replay_learns_real_parallelism(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _replay_through_pool(monkeypatch)
    mini, mbp = pool.model_state.get(MINI, M), pool.model_state.get(MBP, M)
    assert mini is not None and mbp is not None
    assert mini.load_s is not None and mbp.load_s is not None
    assert 1.3 <= (mini.parallel_eff or 0) <= 2.0, mini.parallel_eff
    assert 3.0 <= (mbp.parallel_eff or 0) <= 4.0, mbp.parallel_eff
    assert mini.parallel_eff <= 6.0 and mbp.parallel_eff <= 8.0  # max seen
    agg = {
        bid: s.decode_tps * s.parallel_eff
        for bid, s in ((MINI, mini), (MBP, mbp))
        if s.decode_tps and s.parallel_eff
    }
    assert agg[MBP] > 2 * agg[MINI], agg
    for bid, (r1, slots) in _TRUE.items():
        assert agg[bid] == pytest.approx(r1 * slots, rel=0.15), (bid, agg)


def test_live_635_replay_then_bursts_never_stack_on_the_mini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _replay_through_pool(monkeypatch)
    est = RequestEstimate(prompt_tokens=PROMPT, max_tokens=OUT)
    for size, (lo, hi) in ((6, (4, 5)), (6, (4, 5)), (10, (7, 8)), (6, (4, 5))):
        picks: Counter[str] = Counter()
        taken = []
        for _ in range(size):
            b = pool.select_backend(M, "least_load", estimate=est)
            assert b is not None
            pool.acquire(b)
            taken.append(b)
            picks[b.id] += 1
        assert lo <= picks[MBP] <= hi, (size, picks)
        for b in taken:
            pool.release(b, est)
