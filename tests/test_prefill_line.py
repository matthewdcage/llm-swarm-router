"""Long prompts are read one at a time, whatever the decode parallelism.

Live (2026-12-16): four new 35k-token conversations at once on two Macs that
had each learned ``parallel_eff`` 4 from short jobs. The MacBook was scored
at 41.8 s whether it had 0 or 3 of them ahead, against 48.8 s on the mini,
so all four went there and took 215-248 s.
"""

from __future__ import annotations

from collections import Counter
from unittest.mock import patch

import pytest
from netllm_core.model_state import ModelState
from netllm_core.models import Backend, BackendHealth
from netllm_core.pool import RouterPool
from netllm_core.prefill_line import PrefillLines
from netllm_core.scoring import RequestEstimate

M = "qwen"
MINI, MBP = "peer:mini", "peer:mbp"


@pytest.fixture
def clock():
    now = [1000.0]
    with patch("time.monotonic", side_effect=lambda: now[0]):
        yield now


def test_line_is_first_come_first_served(clock) -> None:
    line, a, b = PrefillLines(), object(), object()
    assert line.wait_s("x") == 0
    line.add("x", a, 40.0)
    clock[0] += 10
    line.add("x", b, 40.0)
    assert line.wait_s("x") == pytest.approx(70)
    assert line.wait_s("y") == 0, "one line per backend"
    clock[0] += 50  # a was read at t=40, b is half way
    assert line.wait_s("x") == pytest.approx(20)
    line.drop("x", a)  # a's answer is complete: b's place is unchanged
    assert line.wait_s("x") == pytest.approx(20)
    clock[0] += 20
    assert line.wait_s("x") == 0


def test_giving_up_frees_the_place(clock) -> None:
    line, a, b, c = PrefillLines(), object(), object(), object()
    for who in (a, b, c):
        line.add("x", who, 100.0)
    clock[0] += 5
    line.drop("x", b)  # never started
    assert line.wait_s("x") == pytest.approx(195)
    line.drop("x", a)  # 5 s in: c starts now, from the beginning
    assert line.wait_s("x") == pytest.approx(100)
    line.drop("x", object())
    line.drop("z", c)
    assert line.wait_s("x") == pytest.approx(100)


def _live_pool() -> RouterPool:
    pool = RouterPool()
    pool.scoring = "eta"
    pool.set_backends(
        [
            Backend(
                id=bid,
                base_url=f"http://{bid[5:]}:11400/v1",
                local=False,
                agent_id=bid[5:],
                health=BackendHealth(models=[M], status="online"),
            )
            for bid in (MINI, MBP)
        ]
    )
    for bid, prefill, decode in ((MINI, 534.0, 34.3), (MBP, 604.0, 64.4)):
        pool.model_state.upsert(
            ModelState(
                backend_id=bid,
                model=M,
                loaded=True,
                samples=20,
                prefill_tps=prefill,
                decode_tps=decode,
                parallel_eff=4.0,
            )
        )
    return pool


@pytest.fixture(autouse=True)
def _online():
    up = {"status": "online", "models": [M], "model_count": 1}
    with (
        patch("netllm_core.pool.probe_openai_compat_sync", return_value=up),
        patch("netllm_core.pool.probe_agent_health_sync", return_value=up),
    ):
        yield


def _send(pool: RouterPool, est: RequestEstimate) -> Backend:
    b = pool.select_backend(M, "least_load", estimate=est)
    assert b is not None
    pool.acquire(b)
    return b


def test_long_new_conversations_spread() -> None:
    pool = _live_pool()
    picks = Counter(
        _send(
            pool,
            RequestEstimate(prompt_tokens=24114, max_tokens=120, session_key=f"n{i}"),
        ).id
        for i in range(4)
    )
    assert picks == {MINI: 2, MBP: 2}


def test_short_jobs_still_use_the_parallel_slots() -> None:
    """Reading 20 tokens is nothing to wait for."""
    pool = _live_pool()
    picks = Counter(
        _send(pool, RequestEstimate(prompt_tokens=20, max_tokens=260)).id
        for _ in range(4)
    )
    assert picks == {MBP: 4}


def test_abandoned_prompt_stops_counting() -> None:
    pool = _live_pool()
    est = RequestEstimate(prompt_tokens=60000, max_tokens=120)
    first = _send(pool, est)
    assert pool._prefills.wait_s(first.id) > 90  # noqa: SLF001
    pool.release(first, est)
    assert pool._prefills.wait_s(first.id) == 0  # noqa: SLF001


def test_running_conversations_stay_with_their_cache() -> None:
    """Three 80k-token conversations on one Mac, each adding a short turn:
    the turns ahead are cached too, so none of them should move and re-read
    its whole prompt on the other Mac."""
    pool = _live_pool()
    keys = ["a", "b", "c"]
    for key in keys:
        pool._note_session_served(key, MINI)  # noqa: SLF001
        pool.note_session_usage(key, MINI, 80000, 0)
    for key in keys:
        est = RequestEstimate(
            prompt_tokens=80400,
            cached_prefix_tokens=80000,
            max_tokens=200,
            session_key=key,
        )
        assert _send(pool, est).id == MINI
