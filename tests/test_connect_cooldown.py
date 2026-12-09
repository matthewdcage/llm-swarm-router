"""Dead backends are benched on the first connection failure.

Live (2026-12-09): a local engine died and the agent made 43 failed
attempts in 24 minutes with max_backend_failures = 20, because a dead
backend shows 0 in flight and load-aware selection kept choosing it.
"""

from __future__ import annotations

import httpx
from netllm_core.health import is_connect_failure
from netllm_core.models import Backend, BackendHealth
from netllm_core.pool import RouterPool
from netllm_sdk_openai.errors import OpenAIUpstreamError


def _wrapped(cause: BaseException) -> OpenAIUpstreamError:
    try:
        try:
            raise cause
        except Exception as exc:
            raise OpenAIUpstreamError("Connection error.") from exc
    except OpenAIUpstreamError as wrapped:
        return wrapped


def test_is_connect_failure_walks_the_cause_chain() -> None:
    req = httpx.Request("POST", "http://127.0.0.1:1919/v1/chat/completions")
    assert is_connect_failure(_wrapped(httpx.ConnectError("refused", request=req)))
    assert is_connect_failure(_wrapped(httpx.ConnectTimeout("slow", request=req)))
    assert not is_connect_failure(_wrapped(httpx.ReadTimeout("gen", request=req)))
    assert not is_connect_failure(OpenAIUpstreamError("boom", status_code=500))
    assert not is_connect_failure(None)


def _b(bid: str, *, local: bool = True) -> Backend:
    return Backend(
        id=bid,
        base_url=f"http://{bid.replace(':', '-')}:1/v1",
        local=local,
        health=BackendHealth(models=["m"], status="online"),
    )


def test_connect_error_benches_local_backend_at_once() -> None:
    pool = RouterPool(max_failures=20)
    dead, alive = _b("freetoken"), _b("ollama")
    pool.set_backends([dead, alive])
    pool.mark_failure(dead, connect_error=True)
    assert dead.health.status == "offline"
    assert pool.connect_cooldowns == {"freetoken": 1}
    assert pool.is_healthy(dead) is False, "still inside offline_retry_s"


def test_http_errors_and_peers_keep_the_n_failure_rule() -> None:
    pool = RouterPool(max_failures=3)
    local, peer = _b("vllm"), _b("peer:p", local=False)
    pool.set_backends([local, peer])
    pool.mark_failure(local, status_code=500)
    pool.mark_failure(peer, connect_error=True)
    assert local.health.status == "online"
    assert peer.health.status == "online", "peers have other paths + heartbeats"
    for _ in range(2):
        pool.mark_failure(peer, connect_error=True)
    assert peer.health.status == "offline"


async def test_warm_peer_health_probes_unknown_peer() -> None:
    from unittest.mock import patch

    from netllm_agent.service import AgentService
    from netllm_core.models import NetllmConfig
    from netllm_discovery.swarm import PeerRecord

    svc = AgentService(NetllmConfig())
    svc.swarm.register_peer(
        PeerRecord(agent_id="mbp", listen_url="http://10.0.0.9:11400", hostname="mbp")
    )
    online = {"status": "online", "http_status": 200, "models": [], "model_count": 0}
    with patch(
        "netllm_core.pool.probe_agent_health_sync", return_value=online
    ) as probe:
        await svc.warm_peer_health()
        await svc.warm_peer_health()
    assert probe.call_count == 1, "fresh cache entries are left alone"
    peer = svc.pool.backend_by_id("peer:mbp")
    assert peer.health.status == "online" and peer.health.last_check_epoch_s


def test_sole_candidate_is_still_tried_after_a_refused_connect() -> None:
    """Review nit: a local engine that refuses once during a 1 s restart
    must not make its models unroutable for offline_retry_s. Candidacy
    falls back to offline rows when nothing is healthy, so the next request
    still tries it (pinned under both scorers)."""
    from unittest.mock import patch

    from netllm_core.models import Backend, BackendHealth
    from netllm_core.pool import RouterPool

    online = {"status": "online", "models": ["m"], "model_count": 1}
    for scoring in ("legacy", "eta"):
        pool = RouterPool()
        b = Backend(
            id="omlx",
            base_url="http://omlx:1/v1",
            health=BackendHealth(models=["m"], status="online"),
        )
        pool.set_backends([b])
        with patch("netllm_core.pool.probe_openai_compat_sync", return_value=online):
            pool.is_healthy(b)
            pool.mark_failure(b, connect_error=True)
            assert b.health.status == "offline"
            got = pool.select_backend("m", "least_load", scoring=scoring)
        assert got is not None and got.id == "omlx", scoring
