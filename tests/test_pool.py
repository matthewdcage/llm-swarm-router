"""Tests for netllm-core routing pool."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from netllm_core.models import Backend, BackendHealth, ModelPool
from netllm_core.pool import RouterPool, shard_index
from netllm_core.scoring import RequestEstimate

_MOCK_ONLINE = {"status": "online", "models": ["m"], "model_count": 1}
_MOCK_PEER_REACHABLE = {
    "status": "online",
    "http_status": 200,
    "models": [],
    "model_count": 0,
}


@pytest.fixture(autouse=True)
def _peer_health_probe_online() -> object:
    with patch(
        "netllm_core.pool.probe_agent_health_sync",
        return_value=_MOCK_PEER_REACHABLE,
    ):
        yield


def test_backend_resolve_api_key_defaults_omlx() -> None:
    backend = Backend(id="x", base_url="http://127.0.0.1:8080/v1", provider="omlx")
    assert backend.resolve_api_key() == "omlx-local"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_is_healthy_uses_default_omlx_api_key(mock_probe: object) -> None:
    backend = Backend(
        id="x",
        base_url="http://127.0.0.1:8080/v1",
        provider="omlx",
    )
    pool = RouterPool()
    pool.set_backends([backend])
    assert pool.is_healthy(backend) is True
    mock_probe.assert_called_once_with("http://127.0.0.1:8080/v1", api_key="omlx-local")


def _fake_backends(ids: list[str]) -> list[Backend]:
    return [Backend(id=i, base_url=f"http://{i}/v1") for i in ids]


def test_shard_index_deterministic() -> None:
    candidates = _fake_backends(["a", "b", "c"])
    a = shard_index("session-1", candidates)
    b = shard_index("session-1", candidates)
    assert a == b
    assert 0 <= a < 3


def test_shard_index_hrw_only_reassigns_removed_backends_keys() -> None:
    """Rendezvous (HRW) hashing property: removing a candidate only moves
    the keys that were assigned to it — every other key's winner is
    unchanged, unlike `hash(key) % N` which reshuffles almost everything
    when N changes."""
    before = _fake_backends(["a", "b", "c", "d", "e"])
    keys = [f"key-{i}" for i in range(200)]
    before_assignment = {k: before[shard_index(k, before)].id for k in keys}

    after = _fake_backends(["a", "c", "d", "e"])  # "b" left the pool
    after_assignment = {k: after[shard_index(k, after)].id for k in keys}

    moved = {k for k in keys if before_assignment[k] != after_assignment[k]}
    # Every moved key must have been on the removed backend — HRW never
    # moves a key that wasn't assigned to the departed candidate.
    assert moved <= {k for k, v in before_assignment.items() if v == "b"}
    # And every key that *was* on "b" must have moved somewhere else.
    assert {k for k, v in before_assignment.items() if v == "b"} <= moved


def test_shard_index_numeric_keys_use_modulo() -> None:
    candidates = _fake_backends(["a", "b"])
    assert [shard_index(str(i), candidates) for i in range(4)] == [0, 1, 0, 1]


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_batch_shard_numeric_keys_round_robin(_mock: object) -> None:
    pool = RouterPool()
    pool.set_backends(
        [
            Backend(
                id="a",
                base_url="http://a/v1",
                health=BackendHealth(models=["m"], status="online"),
            ),
            Backend(
                id="b",
                base_url="http://b/v1",
                health=BackendHealth(models=["m"], status="online"),
            ),
        ]
    )
    urls = [
        pool.select_backend("m", "batch_shard", shard_key=str(i)).base_url
        for i in range(4)
    ]
    assert urls == ["http://a/v1", "http://b/v1", "http://a/v1", "http://b/v1"]


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_capacity_failure_does_not_trip_offline(_mock: object) -> None:
    from netllm_core.pool import is_capacity_error

    pool = RouterPool(max_failures=1)
    backend = Backend(
        id="a",
        base_url="http://a/v1",
        health=BackendHealth(models=["m"], status="online"),
    )
    pool.set_backends([backend])
    pool.mark_success(backend)
    # Peer-wrapped 502 whose body carries the upstream 409 busy message.
    assert is_capacity_error(502, "Error code: 502 - Model 'x' is busy") is True
    assert is_capacity_error(409, "conflict") is True
    assert is_capacity_error(400, "prefill_memory_exceeded: too large") is True
    # oMLX aborting a running request: in-band, so there is no status.
    assert is_capacity_error(None, "process memory limit exceeded") is True
    assert is_capacity_error(500, "boom") is False
    pool.mark_failure(backend, capacity=True)
    assert pool.is_healthy(backend) is True
    assert pool.capacity_rejections["a"] == 1
    # A hard failure still trips at max_failures=1.
    pool.mark_failure(backend)
    assert pool.is_healthy(backend) is False


@patch("netllm_core.pool.probe_agent_health_sync", return_value=_MOCK_ONLINE)
def test_peer_is_healthy_uses_agent_health_endpoint(mock_probe: object) -> None:
    peer = Backend(
        id="peer:remote",
        base_url="http://10.0.0.5:11400/v1",
        provider="custom",
        health=BackendHealth(models=["m"], model_count=1),
    )
    pool = RouterPool()
    pool.set_backends([peer])
    assert pool.is_healthy(peer) is True
    mock_probe.assert_called_once_with("http://10.0.0.5:11400/v1")
    assert peer.health.models == ["m"]


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_peer_mark_failure_ignores_client_errors(_mock: object) -> None:
    pool = RouterPool(max_failures=2)
    peer = Backend(
        id="peer:remote",
        base_url="http://10.0.0.5:11400/v1",
        provider="custom",
        health=BackendHealth(models=["m"], status="online"),
    )
    pool.set_backends([peer])
    pool.mark_success(peer)
    for _ in range(5):
        pool.mark_failure(peer, status_code=404)
        pool.mark_failure(peer, status_code=400)
    assert pool.is_healthy(peer) is True


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_max_in_flight_cap_prefers_backend_with_headroom(_mock: object) -> None:
    pool = RouterPool(max_in_flight_per_backend=2)
    busy = Backend(
        id="busy",
        base_url="http://busy/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=4,
    )
    idle = Backend(
        id="idle",
        base_url="http://idle/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=0,
    )
    pool.set_backends([busy, idle])
    pool.mark_success(busy)
    pool.mark_success(idle)
    # round_robin would alternate; the cap must exclude the saturated one.
    for _ in range(3):
        assert pool.select_backend("m", "round_robin").id == "idle"
    # All-at-cap falls through to normal selection instead of failing.
    idle.in_flight = 5
    assert pool.select_backend("m", "least_load") is not None


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_per_backend_max_concurrency_wins_over_global_cap(_mock: object) -> None:
    """A backend's own declared max_concurrency (e.g. a peer's self-declared
    agent.max_concurrency, or a manual BackendOverride) is authoritative
    for its own row, even with no pool-wide max_in_flight_per_backend set."""
    pool = RouterPool()  # max_in_flight_per_backend=0 (off) by default
    capped = Backend(
        id="capped",
        base_url="http://capped/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=2,
        max_concurrency=2,
    )
    uncapped = Backend(
        id="uncapped",
        base_url="http://uncapped/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=5,
    )
    pool.set_backends([capped, uncapped])
    pool.mark_success(capped)
    pool.mark_success(uncapped)
    # capped is AT its own ceiling despite having fewer in-flight requests
    # than uncapped, which has no ceiling of its own — must route to
    # uncapped rather than stacking more onto the saturated one.
    assert pool.select_backend("m", "least_load").id == "uncapped"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_per_backend_max_concurrency_overrides_global_cap_value(_mock: object) -> None:
    """A tighter per-backend cap than the pool-wide default is respected."""
    pool = RouterPool(max_in_flight_per_backend=10)
    tightly_capped = Backend(
        id="tight",
        base_url="http://tight/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=1,
        max_concurrency=1,
    )
    normal = Backend(
        id="normal",
        base_url="http://normal/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=3,
    )
    pool.set_backends([tightly_capped, normal])
    pool.mark_success(tightly_capped)
    pool.mark_success(normal)
    # tight is at its own (tighter) ceiling even though it's well under
    # the pool-wide max_in_flight_per_backend=10.
    assert pool.select_backend("m", "least_load").id == "normal"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_auto_strategy_selects_least_load(_mock: object) -> None:
    pool = RouterPool()
    loaded = Backend(
        id="loaded",
        base_url="http://loaded/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=3,
    )
    free = Backend(
        id="free",
        base_url="http://free/v1",
        health=BackendHealth(models=["m"], status="online"),
        in_flight=0,
    )
    pool.set_backends([loaded, free])
    pool.mark_success(loaded)
    pool.mark_success(free)
    assert pool.select_backend("m", "auto").id == "free"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_failover_select_advances(_mock: object) -> None:
    pool = RouterPool()
    pool.set_backends(
        [
            Backend(
                id="a", base_url="http://a/v1", health=BackendHealth(status="online")
            ),
            Backend(
                id="b", base_url="http://b/v1", health=BackendHealth(status="online")
            ),
        ]
    )
    first = pool.select_backend("m", "failover", attempt=1)
    second = pool.select_backend("m", "failover", attempt=2)
    assert first is not None and second is not None
    assert first.base_url == "http://a/v1"
    assert second.base_url == "http://b/v1"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_latency_weighted_prefers_lower_latency(_mock: object) -> None:
    pool = RouterPool()
    fast = Backend(
        id="a",
        base_url="http://a/v1",
        latency_ema_ms=50.0,
        health=BackendHealth(models=["m"], status="online"),
    )
    slow = Backend(
        id="b",
        base_url="http://b/v1",
        latency_ema_ms=500.0,
        health=BackendHealth(models=["m"], status="online"),
    )
    pool.set_backends([fast, slow])
    selected = pool.select_backend("m", "latency_weighted")
    assert selected is not None
    assert selected.base_url == "http://a/v1"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_local_first_prefers_local_backend(_mock: object) -> None:
    pool = RouterPool()
    local = Backend(
        id="local",
        base_url="http://127.0.0.1:8080/v1",
        local=True,
        health=BackendHealth(models=["m"], status="online"),
    )
    remote = Backend(
        id="remote",
        base_url="http://192.168.1.50:8080/v1",
        local=False,
        health=BackendHealth(models=["m"], status="online"),
    )
    pool.set_backends([remote, local])
    selected = pool.select_backend("m", "local_first")
    assert selected is not None
    assert selected.local is True


@patch(
    "netllm_core.pool.probe_openai_compat_sync",
    return_value={"status": "online", "models": ["shared-model"], "model_count": 1},
)
def test_round_robin_alternates_local_and_peer_agent(_mock: object) -> None:
    pool = RouterPool()
    local = Backend(
        id="local",
        base_url="http://127.0.0.1:8080/v1",
        local=True,
        health=BackendHealth(models=["shared-model"], status="online"),
    )
    peer = Backend(
        id="peer:remote",
        base_url="http://192.168.1.11:11400/v1",
        local=False,
        provider="custom",
        health=BackendHealth(models=["shared-model"], status="online"),
    )
    pool.set_backends([local, peer])
    first = pool.select_backend("shared-model", "round_robin")
    second = pool.select_backend("shared-model", "round_robin")
    assert first is not None and second is not None
    urls = {first.base_url, second.base_url}
    assert urls == {
        "http://127.0.0.1:8080/v1",
        "http://192.168.1.11:11400/v1",
    }


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_least_load_selects_lowest_in_flight(_mock: object) -> None:
    pool = RouterPool()
    a = Backend(id="a", base_url="http://a/v1", in_flight=5)
    b = Backend(id="b", base_url="http://b/v1", in_flight=1)
    pool.set_backends([a, b])
    selected = pool.select_backend("m", "least_load")
    assert selected is not None
    assert selected.base_url == "http://b/v1"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_least_load_rotates_fairly_on_ties(_mock: object) -> None:
    """Regression: min() breaks ties by returning the first candidate, and
    all_candidates is local-then-remote — a local backend tied with an
    idle peer used to win every single time, starving the peer of any
    selection unless it was strictly less loaded. Ties must rotate."""
    pool = RouterPool()
    local = Backend(
        id="local", base_url="http://127.0.0.1:8080/v1", local=True, in_flight=0
    )
    peer = Backend(
        id="peer:remote", base_url="http://peer/v1", local=False, in_flight=0
    )
    pool.set_backends([local, peer])
    picks = {pool.select_backend("m", "least_load").base_url for _ in range(4)}
    assert picks == {"http://127.0.0.1:8080/v1", "http://peer/v1"}


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_least_load_single_minimum_is_unchanged(_mock: object) -> None:
    """No tie: behavior is identical to a plain min() — the fairness
    rotation only kicks in when candidates are exactly tied."""
    pool = RouterPool()
    local = Backend(
        id="local", base_url="http://127.0.0.1:8080/v1", local=True, in_flight=3
    )
    peer = Backend(
        id="peer:remote", base_url="http://peer/v1", local=False, in_flight=0
    )
    pool.set_backends([local, peer])
    for _ in range(4):
        selected = pool.select_backend("m", "least_load")
        assert selected is not None
        assert selected.base_url == "http://peer/v1"


def _spillover_pool(local_in_flight: int, remote_in_flight: int) -> RouterPool:
    pool = RouterPool(spillover_max_local_in_flight=2)
    pool.set_backends(
        [
            Backend(
                id="local",
                base_url="http://127.0.0.1:8080/v1",
                local=True,
                in_flight=local_in_flight,
                health=BackendHealth(models=["m"], status="online"),
            ),
            Backend(
                id="peer:remote",
                base_url="http://192.168.1.11:11400/v1",
                provider="custom",
                local=False,
                in_flight=remote_in_flight,
                health=BackendHealth(models=["m"], status="online"),
            ),
        ]
    )
    return pool


_MOCK_ONLINE = {"status": "online", "models": ["whatever"], "model_count": 1}


def _probe_openai_mock(url: str, api_key: str | None = None) -> dict[str, object]:
    if "8015" in url:
        return {
            "status": "online",
            "models": ["nemotron-3.5-lightning-30b"],
            "model_count": 1,
        }
    return _MOCK_ONLINE


@patch("netllm_core.pool.probe_openai_compat_sync", side_effect=_probe_openai_mock)
def test_local_spillover_prefers_peer_literal_over_local_pool_overflow(
    _mock: object,
) -> None:
    """local_spillover must not prefer a local pool-overflow substitute when a
    remote peer serves the requested model literally (D19 + mesh candidacy)."""
    from netllm_core.models import ModelPool

    pool = RouterPool(
        spillover_max_local_in_flight=8,
        model_pools={
            "mixed": ModelPool(
                enabled=True,
                hosts=["vllm-local", "ollama-local", "peer-remote"],
                models=[
                    "gemma-4-26b-a4b-it-4bit",
                    "nemotron-3.5-lightning-30b",
                    "qwen3.8-27b",
                ],
            ),
            "embed": ModelPool(
                enabled=True,
                hosts=["ollama-local"],
                models=["bge-m3:latest"],
            ),
        },
    )
    pool.set_backends(
        [
            Backend(
                id="vllm-local",
                base_url="http://127.0.0.1:8015/v1",
                provider="vllm",
                local=True,
                health=BackendHealth(
                    models=["nemotron-3.5-lightning-30b"], status="online"
                ),
            ),
            Backend(
                id="ollama-local",
                base_url="http://127.0.0.1:11434/v1",
                provider="ollama",
                local=True,
                health=BackendHealth(models=["bge-m3:latest"], status="online"),
            ),
            Backend(
                id="peer:peer-remote",
                base_url="http://10.0.0.32:11400/v1",
                provider="custom",
                local=False,
                agent_id="peer-remote",
                health=BackendHealth(
                    models=["gemma-4-26b-a4b-it-4bit"], status="online"
                ),
            ),
        ]
    )
    selected = pool.select_backend("gemma-4-26b-a4b-it-4bit", "local_spillover")
    assert selected is not None
    assert selected.id == "peer:peer-remote"

    nemotron = pool.select_backend("nemotron-3.5-lightning-30b", "local_spillover")
    assert nemotron is not None
    assert nemotron.id == "vllm-local"


@patch("netllm_core.pool.probe_openai_compat_sync", side_effect=_probe_openai_mock)
def test_local_spillover_pooled_spills_to_local_when_literal_peers_saturated(
    _mock: object,
) -> None:
    """Pool requests prefer literal remote peers, but overflow to a local pool
    substitute when every literal peer is at its in-flight cap."""
    from netllm_core.models import ModelPool

    pool = RouterPool(
        spillover_max_local_in_flight=2,
        max_in_flight_per_backend=4,
        model_pools={
            "mixed": ModelPool(
                enabled=True,
                hosts=["vllm-local", "peer-remote"],
                models=[
                    "gemma-4-26b-a4b-it-4bit",
                    "nemotron-3.5-lightning-30b",
                ],
            ),
        },
    )
    pool.set_backends(
        [
            Backend(
                id="vllm-local",
                base_url="http://127.0.0.1:8015/v1",
                provider="vllm",
                local=True,
                in_flight=0,
                health=BackendHealth(
                    models=["nemotron-3.5-lightning-30b"], status="online"
                ),
            ),
            Backend(
                id="peer:peer-remote",
                base_url="http://10.0.0.32:11400/v1",
                provider="custom",
                local=False,
                agent_id="peer-remote",
                in_flight=4,
                health=BackendHealth(
                    models=["gemma-4-26b-a4b-it-4bit"], status="online"
                ),
            ),
        ]
    )
    selected = pool.select_backend("gemma-4-26b-a4b-it-4bit", "local_spillover")
    assert selected is not None
    assert selected.id == "vllm-local"


@patch("netllm_core.pool.probe_openai_compat_sync", side_effect=_probe_openai_mock)
def test_local_spillover_pooled_spills_to_peer_when_local_only_literal_saturated(
    _mock: object,
) -> None:
    """Linux-style: Nemotron only exists locally; when local is at cap, pool
    overflow spills to remote peers serving another pool chat model (Gemma)."""
    from netllm_core.models import ModelPool

    pool = RouterPool(
        spillover_max_local_in_flight=2,
        max_in_flight_per_backend=8,
        model_pools={
            "mixed": ModelPool(
                enabled=True,
                hosts=["vllm-local", "peer-remote"],
                models=[
                    "gemma-4-26b-a4b-it-4bit",
                    "nemotron-3.5-lightning-30b",
                ],
            ),
        },
    )
    pool.set_backends(
        [
            Backend(
                id="vllm-local",
                base_url="http://127.0.0.1:8015/v1",
                provider="vllm",
                local=True,
                in_flight=8,
                health=BackendHealth(
                    models=["nemotron-3.5-lightning-30b"], status="online"
                ),
            ),
            Backend(
                id="peer:peer-remote",
                base_url="http://10.0.0.32:11400/v1",
                provider="custom",
                local=False,
                agent_id="peer-remote",
                in_flight=0,
                health=BackendHealth(
                    models=["gemma-4-26b-a4b-it-4bit"], status="online"
                ),
            ),
        ]
    )
    selected = pool.select_backend("nemotron-3.5-lightning-30b", "local_spillover")
    assert selected is not None
    assert selected.id == "peer:peer-remote"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_local_spillover_idle_local_never_hops(_mock: object) -> None:
    pool = _spillover_pool(local_in_flight=0, remote_in_flight=0)
    selected = pool.select_backend("m", "local_spillover")
    assert selected is not None
    assert selected.local is True


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_local_spillover_saturated_local_spills_to_idle_peer(_mock: object) -> None:
    pool = _spillover_pool(local_in_flight=2, remote_in_flight=0)
    selected = pool.select_backend("m", "local_spillover")
    assert selected is not None
    assert selected.local is False
    assert selected.base_url == "http://192.168.1.11:11400/v1"


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_local_spillover_stays_local_when_peer_equally_busy(_mock: object) -> None:
    pool = _spillover_pool(local_in_flight=3, remote_in_flight=3)
    selected = pool.select_backend("m", "local_spillover")
    assert selected is not None
    assert selected.local is True


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_local_spillover_no_remote_stays_local_when_saturated(_mock: object) -> None:
    pool = RouterPool(spillover_max_local_in_flight=2)
    pool.set_backends(
        [
            Backend(
                id="local",
                base_url="http://127.0.0.1:8080/v1",
                local=True,
                in_flight=9,
                health=BackendHealth(models=["m"], status="online"),
            )
        ]
    )
    selected = pool.select_backend("m", "local_spillover")
    assert selected is not None
    assert selected.local is True


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_local_spillover_remote_only_uses_least_loaded(_mock: object) -> None:
    pool = RouterPool(spillover_max_local_in_flight=2)
    pool.set_backends(
        [
            Backend(
                id="peer:a",
                base_url="http://192.168.1.11:11400/v1",
                provider="custom",
                local=False,
                in_flight=4,
                health=BackendHealth(models=["m"], status="online"),
            ),
            Backend(
                id="peer:b",
                base_url="http://192.168.1.12:11400/v1",
                provider="custom",
                local=False,
                in_flight=1,
                health=BackendHealth(models=["m"], status="online"),
            ),
        ]
    )
    selected = pool.select_backend("m", "local_spillover")
    assert selected is not None
    assert selected.base_url == "http://192.168.1.12:11400/v1"


def test_merge_backends_floors_peer_rows_at_own_hops() -> None:
    """Peer rows are rebuilt from heartbeats every refresh. The reported load
    already counts our forwarded requests (the peer's agent acquires its own
    backend for them), so our active hops are a floor, not an addition, and
    stale peer load must not stick."""
    pool = RouterPool()
    peer = Backend(
        id="peer:remote",
        base_url="http://192.168.1.11:11400/v1",
        provider="custom",
        local=False,
        in_flight=0,
    )
    pool.set_backends([peer])
    pool.acquire(peer)
    pool.acquire(peer)
    assert peer.in_flight == 2

    def fresh_row(reported: int) -> Backend:
        return Backend(
            id="peer:remote",
            base_url="http://192.168.1.11:11400/v1",
            provider="custom",
            local=False,
            in_flight=reported,
        )

    # Heartbeat lags and reports 1 busy slot; our 2 active hops are the floor.
    pool.merge_backends([fresh_row(1)])
    assert pool.backends[0].in_flight == 2
    # It reports ours plus 2 of someone else's: that load shows.
    pool.merge_backends([fresh_row(4)])
    assert pool.backends[0].in_flight == 4
    # Hops complete; the next heartbeat-reported value stands alone (no ratchet).
    pool.release(peer)  # requests hold the row they started on
    pool.release(peer)
    assert pool.backends[0].in_flight == 2  # the rebuilt row tracks them
    pool.merge_backends([fresh_row(0)])
    assert pool.backends[0].in_flight == 0


def test_merge_backends_preserves_local_in_flight() -> None:
    pool = RouterPool()
    existing = Backend(
        id="omlx:x", base_url="http://127.0.0.1:8080/v1", local=True, in_flight=2
    )
    pool.set_backends([existing])
    pool.merge_backends(
        [
            Backend(
                id="omlx:x",
                base_url="http://127.0.0.1:8080/v1",
                local=True,
                in_flight=0,
            )
        ]
    )
    assert pool.backends[0].in_flight == 2


def test_merge_backends_keeps_local_object_identity() -> None:
    """A request in flight holds a Backend reference across pool refreshes.

    merge_backends must update the existing instance in place — replacing
    it would orphan the acquire() count (release() decrements the old
    object) and leak in_flight upward forever.
    """
    pool = RouterPool()
    existing = Backend(id="omlx:x", base_url="http://127.0.0.1:8080/v1", local=True)
    pool.set_backends([existing])
    pool.acquire(existing)
    assert existing.in_flight == 1

    # Scan refresh arrives mid-request with a fresh row for the same URL.
    pool.merge_backends(
        [
            Backend(
                id="omlx:x",
                base_url="http://127.0.0.1:8080/v1",
                local=True,
                health=BackendHealth(status="online", models=["m"]),
            )
        ]
    )
    assert pool.backends[0] is existing
    assert pool.backends[0].health.models == ["m"]

    pool.release(existing)
    assert pool.backends[0].in_flight == 0


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_select_backend_excludes_failed_backends(_mock: object) -> None:
    """Retries skip backends that already failed this request, so the
    attempt budget reaches a healthy peer instead of re-hitting locals."""
    pool = RouterPool()
    local_a = Backend(
        id="local-a",
        base_url="http://127.0.0.1:8080/v1",
        local=True,
        health=BackendHealth(status="online", models=["m"]),
    )
    local_b = Backend(
        id="local-b",
        base_url="http://127.0.0.1:1234/v1",
        local=True,
        health=BackendHealth(status="online", models=["m"]),
    )
    peer = Backend(
        id="peer:remote",
        base_url="http://192.168.1.11:11400/v1",
        local=False,
        health=BackendHealth(status="online", models=["m"]),
    )
    pool.set_backends([local_a, local_b, peer])

    first = pool.select_backend("m", "failover", attempt=1)
    assert first is local_a
    second = pool.select_backend("m", "failover", attempt=2, exclude_ids={"local-a"})
    assert second is local_b
    third = pool.select_backend(
        "m", "failover", attempt=3, exclude_ids={"local-a", "local-b"}
    )
    assert third is peer
    none_left = pool.select_backend(
        "m",
        "failover",
        attempt=4,
        exclude_ids={"local-a", "local-b", "peer:remote"},
    )
    assert none_left is None


@patch("netllm_core.pool.probe_openai_compat_sync", return_value=_MOCK_ONLINE)
def test_backends_for_model_matches_case_insensitively(_mock: object) -> None:
    pool = RouterPool()
    backend = Backend(
        id="omlx",
        base_url="http://127.0.0.1:8080/v1",
        local=True,
        health=BackendHealth(
            status="online", models=["gemma-4-26B-A4B-it-assistant-4bit"]
        ),
    )
    pool.set_backends([backend])
    matched = pool.backends_for_model("gemma-4-26b-a4b-it-assistant-4bit")
    assert [b.id for b in matched] == ["omlx"]


def test_known_models_capability_filter() -> None:
    pool = RouterPool()
    backend = Backend(
        id="ollama",
        base_url="http://127.0.0.1:11434/v1",
        local=True,
        health=BackendHealth(status="online", models=["qwen2", "nomic-embed-text"]),
    )
    pool.set_backends([backend])
    assert pool.known_models(capability="embedding") == ["nomic-embed-text"]
    assert pool.known_models(capability="chat") == ["qwen2"]


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("scoring", ["legacy", "eta"])
@pytest.mark.parametrize(
    "strategy",
    ["least_load", "failover", "round_robin", "local_first", "local_spillover"],
)
def test_recently_refused_size_is_skipped_by_every_strategy(
    strategy: str, scoring: str, pooled: bool
) -> None:
    small, big = (
        Backend(
            id=name,
            base_url=f"http://{name}:1/v1",
            health=BackendHealth(models=["m"], status="online"),
        )
        for name in ("small", "big")
    )
    pool = RouterPool(
        model_pools={"p": ModelPool(hosts=["small", "big"], models=["m"])}
        if pooled
        else {}
    )
    pool.scoring = scoring
    pool.set_backends([small, big])

    def picks(tokens: int, **kw: object) -> set[str]:
        est = RequestEstimate(prompt_tokens=tokens)
        rows = [pool.select_backend("m", strategy, estimate=est, **kw) for _ in "1234"]
        return {b.id for b in rows if b is not None}

    pool.note_too_large(small, "m", 100_000)
    assert picks(120_000) == {"big"}
    assert picks(120_000, exclude_ids={"big"}) == {"small"}, "a guess, not a ban"
    # A prompt that size being served disproves the refusal.
    pool.note_prompt_served(small, "m", 50_000)
    assert picks(100_000) == {"big"}
    pool.note_prompt_served(small, "m", 100_000)
    assert "small" in picks(100_000) | picks(100_000, exclude_ids={"big"})
    assert not pool._too_large
