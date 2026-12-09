"""Request-time selection reads cached state; the background loop refreshes it.

Live (2026-12-09): the first status request after a quiet period took
10.18 s, and inference saw occasional 20–30 s spikes. Peer address probing
ran as blocking HTTP on the event loop, and stale health was probed inline
in selection.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

from netllm_core.models import Backend, BackendHealth, NetllmConfig
from netllm_core.pool import RouterPool

ONLINE = {"status": "online", "models": ["m"], "model_count": 1}


def _b(bid: str) -> Backend:
    return Backend(
        id=bid,
        base_url=f"http://{bid}:1/v1",
        health=BackendHealth(models=["m"], status="online"),
    )


def _stale(pool: RouterPool, b: Backend) -> None:
    pool.is_healthy(b)
    entry = pool._health_cache[b.cache_key()]  # noqa: SLF001
    entry.last_check = time.monotonic() - 3600


def test_serve_stale_health_never_probes_inline() -> None:
    pool = RouterPool()
    b = _b("omlx")
    pool.set_backends([b])
    with patch(
        "netllm_core.pool.probe_openai_compat_sync", return_value=ONLINE
    ) as probe:
        _stale(pool, b)
        assert pool.any_health_stale() is True, "legacy: stale entry → offload"
        pool.serve_stale_health = True
        assert pool.any_health_stale() is False
        assert pool.is_healthy(b) is True
        assert probe.call_count == 1, "stale entry served from cache"
        assert pool.refresh_stale_health() == 1
        assert probe.call_count == 2, "the background pass refreshes it"
        assert pool.refresh_stale_health() == 0, "fresh now"


def test_rows_without_an_entry_are_still_probed_on_first_use() -> None:
    pool = RouterPool()
    pool.serve_stale_health = True
    b = _b("new")
    pool.set_backends([b])
    assert pool.any_health_stale() is True
    with patch(
        "netllm_core.pool.probe_openai_compat_sync", return_value=ONLINE
    ) as probe:
        assert pool.is_healthy(b) is True
    assert probe.call_count == 1


async def test_request_path_serves_stale_scan_and_skips_peer_route_probes() -> None:
    from netllm_agent.service import AgentService

    svc = AgentService(NetllmConfig())
    local = [_b("omlx")]
    svc._local_scan_cache = local  # noqa: SLF001
    svc._local_scan_at = time.monotonic() - 3600  # noqa: SLF001
    svc._background_state = True  # noqa: SLF001
    scan = AsyncMock(return_value=local)
    with (
        patch.object(svc, "_scan_local_backends", scan),
        patch.object(svc.swarm, "refresh_peer_routing_if_stale") as routes,
    ):
        started = time.monotonic()
        await svc.refresh_local_backends()
        assert time.monotonic() - started < 0.5
        routes.assert_not_called()
        # The revalidation runs in the background, once.
        for task in list(svc._background_tasks):  # noqa: SLF001
            await task
    assert scan.await_count == 1


async def test_background_pass_refreshes_routes_and_health() -> None:
    from netllm_agent.service import AgentService

    svc = AgentService(NetllmConfig())
    with (
        patch.object(svc, "poll_engine_states", AsyncMock(return_value=0)),
        patch.object(svc.swarm, "refresh_peer_routing_if_stale") as routes,
        patch.object(svc.pool, "refresh_stale_health", return_value=0) as health,
    ):
        await svc.refresh_background_state(include_health=False)
        routes.assert_not_called()
        await svc.refresh_background_state()
    routes.assert_called_once()
    health.assert_called_once()


async def test_v1_models_marks_local_vs_relayed_and_skips_probe() -> None:
    from netllm_agent.service import AgentService
    from netllm_discovery.swarm import PeerRecord

    cfg = NetllmConfig()
    cfg.agent.hostname = "gateway-box"
    svc = AgentService(cfg)
    local = _b("omlx")
    peer = Backend(
        id="peer:mini",
        base_url="http://10.0.0.5:11400/v1",
        local=False,
        agent_id="mini",
        health=BackendHealth(models=["m", "gemma"], status="online"),
    )
    svc.swarm.register_peer(
        PeerRecord(agent_id="mini", listen_url="http://10.0.0.5:11400", hostname="mini")
    )
    svc.pool.set_backends([local, peer])
    svc._background_state = True  # noqa: SLF001
    with (
        patch.object(svc, "refresh_local_backends", AsyncMock(return_value=[])),
        patch.object(svc.pool, "is_healthy") as probe,
    ):
        body = await svc.list_models_aggregated()
    probe.assert_not_called()
    by_id = {m["id"]: m for m in body["data"]}
    assert by_id["m"]["scope"] == "local"
    assert by_id["m"]["nodes"] == ["gateway-box", "mini"]
    assert by_id["gemma"]["scope"] == "remote" and by_id["gemma"]["nodes"] == ["mini"]


def test_one_raising_row_does_not_abort_the_health_pass() -> None:
    """A row whose probe raises is marked offline; the dead row after it is
    still probed (it must not stay online=True from its stale entry)."""
    pool = RouterPool()
    pool.serve_stale_health = True
    bad, dead = _b("bad"), _b("dead")
    pool.set_backends([bad, dead])

    def probe(url: str, **_: object) -> dict[str, object]:
        if "bad" in url:
            raise RuntimeError("key resolution blew up")
        return {"status": "offline", "models": []}

    with patch("netllm_core.pool.probe_openai_compat_sync", return_value=ONLINE):
        _stale(pool, bad)
        _stale(pool, dead)
    assert pool.is_healthy(dead) is True, "stale entry says online"
    with patch("netllm_core.pool.probe_openai_compat_sync", side_effect=probe):
        assert pool.refresh_stale_health() == 2
    assert pool.is_healthy(dead) is False
    assert pool.is_healthy(bad) is False
    assert bad.health.status == "error"


def test_threaded_rtt_writes_never_break_prune() -> None:
    """Probe threads insert new peer RTT keys while the event loop prunes
    and serialises the store (live review: a request could 500 with
    'dictionary changed size during iteration')."""
    import threading

    from netllm_core.model_state import ModelStateStore

    store = ModelStateStore()
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        n = 0
        while not stop.is_set():
            store.observe_rtt(f"peer:{n % 5000}", 5.0)
            n += 1

    def reader() -> None:
        try:
            for _ in range(3000):
                store.prune({f"peer:{i}" for i in range(0, 5000, 2)})
                store.rtt_snapshot()
                store.to_wire(set())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        reader()
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert errors == []


def test_idle_cloud_rows_are_not_polled_in_the_background() -> None:
    pool = RouterPool()
    cloud = Backend(
        id="cloud:openai",
        base_url="https://api.example.invalid/v1",
        cloud_provider="openai",
        local=False,
        health=BackendHealth(models=["gpt"], status="online"),
    )
    pool.set_backends([cloud])
    with patch(
        "netllm_core.pool.probe_openai_compat_sync", return_value=ONLINE
    ) as probe:
        assert pool.refresh_stale_health() == 0, "never used: not polled"
        pool.acquire(cloud)
        pool.release(cloud)
        assert pool.refresh_stale_health() == 1, "used recently: refreshed"
    assert probe.call_count == 1
