"""State-aware routing item 3 — session stickiness for prompt-cache reuse."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from netllm_core.model_state import ModelState
from netllm_core.models import Backend, BackendHealth, NetllmConfig
from netllm_core.pool import RouterPool, _hrw_score
from netllm_core.scoring import RequestEstimate, ScoreCandidate, score_candidates
from netllm_core.session_affinity import session_affinity

M = "qwen3:8b"


@pytest.fixture(autouse=True)
def _no_probes():
    online = {"status": "online", "models": [M], "model_count": 1}
    with (
        patch("netllm_core.pool.probe_openai_compat_sync", return_value=online),
        patch("netllm_core.pool.probe_agent_health_sync", return_value=online),
    ):
        yield


def _conv(*turns: str, system: str = "be brief") -> dict:
    msgs = [{"role": "system", "content": system}]
    for i, t in enumerate(turns):
        msgs.append({"role": "user" if i % 2 == 0 else "assistant", "content": t})
    return {"model": M, "messages": msgs}


# ------------------------------------------------------------------ key


def test_key_stable_across_turns_and_distinct_across_conversations() -> None:
    k1, c1 = session_affinity(_conv("plan a trip"), {}, M)
    k2, c2 = session_affinity(_conv("plan a trip", "sure", "to Hobart"), {}, M)
    k3, _ = session_affinity(_conv("write a poem"), {}, M)
    assert k1 and k1 == k2 and k1 != k3
    assert c1 == 0, "single message: nothing cached yet"
    assert c2 > 0, "earlier turns are the cached prefix"


def test_header_wins_and_user_id_splits_conversations() -> None:
    key, _ = session_affinity(_conv("hi"), {"x-netllm-session": " abc "}, M)
    assert key == "abc"
    a, _ = session_affinity({**_conv("one"), "user": "u1"}, {}, M)
    b, _ = session_affinity({**_conv("two"), "user": "u1"}, {}, M)
    anth, _ = session_affinity(
        {
            "messages": [{"role": "user", "content": "one"}],
            "metadata": {"user_id": "u1"},
        },
        {},
        M,
    )
    assert a != b and a and anth


def test_no_messages_no_key_and_responses_input() -> None:
    assert session_affinity({"model": M}, {"x-netllm-session": "x"}, M) == ("", 0)
    assert session_affinity(None, {}, M) == ("", 0)
    key, _ = session_affinity({"input": "hello"}, {}, M)
    assert key


def test_content_parts_are_read() -> None:
    parts = {"messages": [{"role": "user", "content": [{"type": "text", "text": "x"}]}]}
    plain = {"messages": [{"role": "user", "content": "x"}]}
    assert session_affinity(parts, {}, M)[0] == session_affinity(plain, {}, M)[0]


# ------------------------------------------------------------- placement


def _b(bid: str, *, local: bool = True, in_flight: int = 0, **kw) -> Backend:
    b = Backend(
        id=bid,
        base_url=f"http://{bid.replace(':', '-')}:1/v1",
        local=local,
        health=BackendHealth(models=[M], status="online"),
        **kw,
    )
    b.in_flight = in_flight
    return b


def test_hrw_minimal_remap_on_membership_change() -> None:
    ids = ["a", "b", "c", "d"]
    keys = [f"k{i}" for i in range(200)]

    def owner(k: str, members: list[str]) -> str:
        return max(members, key=lambda m: _hrw_score(k, m))

    before = {k: owner(k, ids) for k in keys}
    after = {k: owner(k, ["a", "b", "c"]) for k in keys}
    moved = [k for k in keys if before[k] != after[k]]
    assert moved and all(before[k] == "d" for k in moved)


def test_prefix_discount_only_on_sticky_node() -> None:
    est = RequestEstimate(
        prompt_tokens=3000, cached_prefix_tokens=2800, session_key="s"
    )
    a, b = ScoreCandidate(backend=_b("a")), ScoreCandidate(backend=_b("b"))
    s = score_candidates([a, b], est, sticky_id="a")
    assert s[0].parts["prefill"] < s[1].parts["prefill"]


def _pool(*backends: Backend) -> RouterPool:
    pool = RouterPool()
    pool.set_backends(list(backends))
    pool.scoring = "eta"
    return pool


def _sticky_for(key: str, ids: list[str]) -> str:
    return max(ids, key=lambda i: _hrw_score(key, i))


def test_conversation_turns_stick_to_one_node() -> None:
    """Placed by ETA on the first turn, then kept where it was served."""
    pool = _pool(_b("a"), _b("b"), _b("c"))
    est = RequestEstimate(
        prompt_tokens=500, cached_prefix_tokens=400, session_key="conv-1"
    )
    picks = {pool.select_backend(M, "least_load", estimate=est).id for _ in range(6)}
    assert len(picks) == 1
    assert pool.sticky_hits == 5 and pool.sticky_yields == 0


def test_new_conversation_goes_to_the_fastest_node() -> None:
    """Live (2026-12-16), eight new conversations on two Macs: each was given
    a home by hash and kept it inside the hysteresis band, so one went to
    the mini at 12.5 s with the MacBook at 10.1 s. There is no cache to
    protect on a first turn."""
    pool = _pool(_b("mini"), _b("mbp"))
    for node, tps in (("mini", 80.0), ("mbp", 100.0)):  # mini 25% slower
        pool.model_state.upsert(
            ModelState(
                backend_id=node, model=M, samples=9, decode_tps=tps, prefill_tps=700.0
            )
        )
    for i in range(20):
        est = RequestEstimate(prompt_tokens=20, max_tokens=260, session_key=f"new-{i}")
        assert pool.select_backend(M, "least_load", estimate=est).id == "mbp"
    assert pool.sticky_hits == pool.sticky_yields == 0

    # Once the mini has served a conversation, the same gap keeps it there.
    pool._note_session_served("old", "mini")  # noqa: SLF001
    est = RequestEstimate(prompt_tokens=20, max_tokens=260, session_key="old")
    assert pool.select_backend(M, "least_load", estimate=est).id == "mini"


def test_sticky_yields_when_much_slower_and_skips_when_full() -> None:
    a, b = _b("a"), _b("b")
    pool = _pool(a, b)
    key = "conv-x"
    sticky = _sticky_for(key, ["a", "b"])
    other = "b" if sticky == "a" else "a"
    # 3000-token prompt, 2800 cached on the sticky node (priors: 300 pp/s).
    est = RequestEstimate(
        prompt_tokens=3000, cached_prefix_tokens=2800, session_key=key
    )

    # Turn 1 went to the sticky node, so it holds the prefix cache.
    pool._note_session_served(key, sticky)  # noqa: SLF001
    # One request ahead makes the sticky node a little slower than the idle
    # one (≈21.8 s vs ≈20.2 s) — within hysteresis, so it holds.
    pool.backend_by_id(sticky).in_flight = 1
    assert pool.select_backend(M, "least_load", estimate=est).id == sticky
    assert pool.sticky_hits == 1

    pool.backend_by_id(sticky).in_flight = 12  # badly queued: yield
    assert pool.select_backend(M, "least_load", estimate=est).id == other
    assert pool.sticky_yields == 1

    pool.backend_by_id(sticky).in_flight = 1
    pool.backend_by_id(sticky).max_concurrency = 1  # full → filtered pre-score
    assert pool.select_backend(M, "least_load", estimate=est).id == other


def test_short_conversation_yields_to_idle_node() -> None:
    """With little cached, one queued request costs more than the cache
    saves, so the idle node wins — stickiness is a discount, not a pin."""
    pool = _pool(_b("a"), _b("b"))
    key = "short"
    sticky = _sticky_for(key, ["a", "b"])
    pool._note_session_served(key, sticky)  # noqa: SLF001
    pool.backend_by_id(sticky).in_flight = 1
    est = RequestEstimate(prompt_tokens=500, cached_prefix_tokens=400, session_key=key)
    assert pool.select_backend(M, "least_load", estimate=est).id != sticky


def test_legacy_ignores_session_key() -> None:
    pool = _pool(_b("a"), _b("b"))
    pool.scoring = "legacy"
    est = RequestEstimate(session_key="conv-1")
    pool.select_backend(M, "least_load", estimate=est)
    assert pool.sticky_hits == 0


def test_round_robin_ignores_session_key() -> None:
    pool = _pool(_b("a"), _b("b"))
    est = RequestEstimate(session_key="conv-1")
    picks = {pool.select_backend(M, "round_robin", estimate=est).id for _ in range(4)}
    assert picks == {"a", "b"}


def test_sticky_survives_state_noise_with_cached_prefix() -> None:
    """A slightly faster other node does not steal a long conversation."""
    pool = _pool(_b("a"), _b("b"))
    key = "long-conv"
    sticky = _sticky_for(key, ["a", "b"])
    other = "b" if sticky == "a" else "a"
    pool.model_state.upsert(
        ModelState(
            backend_id=other, model=M, samples=9, decode_tps=30.0, prefill_tps=400.0
        )
    )
    pool.model_state.upsert(
        ModelState(
            backend_id=sticky, model=M, samples=9, decode_tps=25.0, prefill_tps=300.0
        )
    )
    pool._note_session_served(key, sticky)  # noqa: SLF001
    est = RequestEstimate(
        prompt_tokens=8000, cached_prefix_tokens=7800, session_key=key
    )
    assert pool.select_backend(M, "least_load", estimate=est).id == sticky


# ------------------------------------------------------------ service


def test_plan_carries_session_under_eta_only_and_skips_embeddings() -> None:
    from netllm_agent.service import AgentService
    from netllm_agent.taxonomy import Surface

    svc = AgentService(NetllmConfig())
    body = _conv("hello", "hi", "again")
    legacy = svc.build_request_plan(body, {}, surface=Surface.CHAT)
    assert legacy.estimate.session_key == ""
    assert "x-netllm-session" not in legacy.headers

    eta = svc.build_request_plan(
        body, {"x-netllm-scoring": "eta"}, surface=Surface.CHAT
    )
    assert eta.estimate.session_key and eta.estimate.cached_prefix_tokens > 0
    assert eta.headers["x-netllm-session"] == eta.estimate.session_key

    emb = svc.build_request_plan(
        {"model": "bge-m3", "input": "text"},
        {"x-netllm-scoring": "eta"},
        surface=Surface.EMBEDDINGS,
    )
    assert emb.estimate.session_key == ""


def test_gateway_forwards_session_key_on_peer_hop() -> None:
    from netllm_agent.service import AgentService

    svc = AgentService(NetllmConfig())
    peer = _b("peer:p", local=False, agent_id="p")
    fwd = svc._peer_forward_headers(peer, {"x-netllm-session": "k" * 300})  # noqa: SLF001
    assert fwd["x-netllm-session"] == "k" * 128
    assert "x-netllm-session" not in (svc._peer_forward_headers(peer, {}) or {})  # noqa: SLF001
    assert svc._peer_forward_headers(_b("local"), {"x-netllm-session": "k"}) is None  # noqa: SLF001


def test_status_reports_sticky_counters() -> None:
    from netllm_agent.service import AgentService

    svc = AgentService(NetllmConfig())
    svc.pool.sticky_hits = 3
    stats = svc.status_payload()["scoring_stats"]
    assert stats == {"eta_decisions": 0, "sticky_hits": 3, "sticky_yields": 0}


# ----------------------------------------------- load-bounded affinity


def test_affinity_never_folds_one_machine() -> None:
    """Six long conversations last served by the same Mac must not all land
    on it at once: the sticky node is capped at ceil(1.25 × fair share)."""
    a, b = _b("a"), _b("b")
    pool = _pool(a, b)
    for key in (f"conv-{i}" for i in range(6)):
        pool._note_session_served(key, "a")  # noqa: SLF001
        est = RequestEstimate(
            prompt_tokens=45000, cached_prefix_tokens=44800, session_key=key
        )
        pool.acquire(pool.select_backend(M, "least_load", estimate=est))
    assert a.in_flight <= 4 and b.in_flight >= 2, (a.in_flight, b.in_flight)
    assert pool.sticky_yields >= 1


def test_distinct_conversations_spread() -> None:
    pool = _pool(_b("a"), _b("b"), _b("c"))
    seen = set()
    for i in range(30):
        est = RequestEstimate(prompt_tokens=200, session_key=f"subagent-{i}")
        seen.add(pool.select_backend(M, "least_load", estimate=est).id)
    assert seen == {"a", "b", "c"}


def test_long_conversation_holds_cache_through_a_short_queue() -> None:
    """The live failure: 45k-token turns bounced between two Macs and
    re-read the whole prompt each time. One request ahead on the sticky Mac
    costs far less than a 45k re-prefill on the idle one."""
    pool = _pool(_b("mini"), _b("mbp"))
    key = "pi-session"
    sticky = _sticky_for(key, ["mini", "mbp"])
    pool._note_session_served(key, sticky)  # noqa: SLF001
    pool.backend_by_id(sticky).in_flight = 1
    turn = RequestEstimate(
        prompt_tokens=45000, cached_prefix_tokens=44000, max_tokens=512, session_key=key
    )
    assert pool.select_backend(M, "local_spillover", estimate=turn).id == sticky


def test_no_affinity_when_cache_is_gone() -> None:
    pool = _pool(_b("a"), _b("b"))
    key = "conv-cold"
    sticky = _sticky_for(key, ["a", "b"])
    other = "b" if sticky == "a" else "a"
    pool._note_session_served(key, sticky)  # noqa: SLF001
    est = RequestEstimate(
        prompt_tokens=30000, cached_prefix_tokens=29000, session_key=key
    )
    pool.model_state.upsert(ModelState(backend_id=sticky, model=M, loaded=False))
    assert pool.select_backend(M, "least_load", estimate=est).id == other

    # Offline: candidacy normally drops the row first; the affinity rule
    # refuses it too (the mocked probe here would flip it back online).
    from netllm_core.scoring import sticky_eligible

    down = ScoreCandidate(backend=_b("down"))
    down.backend.health.status = "offline"
    assert not sticky_eligible(down, [down, ScoreCandidate(backend=_b("up"))])


def test_queue_ahead_is_costed_at_full_prefill() -> None:
    est = RequestEstimate(
        prompt_tokens=30000, cached_prefix_tokens=29900, session_key="s"
    )
    busy = ScoreCandidate(backend=_b("a", in_flight=2))
    [s] = score_candidates([busy], est, sticky_id="a")
    assert s.parts["queue"] > 2 * 30000 / 300 * 0.99, "others' work isn't cached"


def test_cache_discount_only_where_the_key_was_actually_served() -> None:
    """Review nit: a derived key (model + system + first message) collides
    across unrelated conversations with the same boilerplate opening. A key
    this router never sent anywhere gets no cached-prefix discount, so a
    queued owner does not win on a cache it does not have."""
    pool = _pool(_b("mini"), _b("mbp"))
    key = "boilerplate-opening"
    owner = _sticky_for(key, ["mini", "mbp"])
    other = "mbp" if owner == "mini" else "mini"
    pool.backend_by_id(owner).in_flight = 1
    turn = RequestEstimate(
        prompt_tokens=45000, cached_prefix_tokens=44000, max_tokens=512, session_key=key
    )
    assert pool.select_backend(M, "least_load", estimate=turn).id == other
    # ...and the cache now lives where that turn went: the next turn follows
    # it even though the key still hashes to the other node.
    pool.backend_by_id(other).in_flight = 1
    pool.backend_by_id(owner).in_flight = 0
    assert pool.select_backend(M, "least_load", estimate=turn).id == other
