"""Stopped engines must not take requests a running engine could serve.

Two live failures from December 2026:

- A gateway with three stopped engines in its config. They had no model
  list, so each counted as able to serve any name; a ``local_only`` caller
  got ~160 502s an hour while a running engine in the right pool was never
  tried.
- A Mac whose oMLX was stopped for 26 hours. Its agent was up and still
  listed the models, and was sent 248 requests that could only fail.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from netllm_agent.taxonomy import model_not_found_error
from netllm_core.models import Backend, BackendHealth, ModelPool, NetllmConfig
from netllm_core.pool import RouterPool
from netllm_discovery.swarm import PeerRecord, SwarmRegistry

ASKED = "big-model"
RUNNING = "pool-model"
OFFLINE = {"status": "offline", "detail": "Connection refused"}


def _engine(port: int, models: list[str]) -> Backend:
    return Backend(
        id=f"e{port}",
        base_url=f"http://127.0.0.1:{port}/v1",
        provider="vllm",
        health=BackendHealth(models=models, status="unknown"),
    )


def _pool(rows: list[Backend], up: dict[str, list[str]], scoring: str) -> RouterPool:
    pool = RouterPool(
        model_pools={
            "local-pool": ModelPool(
                hosts=[b.base_url for b in rows], models=[ASKED, RUNNING]
            )
        }
    )
    pool.scoring = scoring
    pool.set_backends(rows)

    def probe(base_url: str, **_: object) -> dict:
        if base_url in up:
            models = up[base_url]
            return {"status": "online", "models": models, "model_count": len(models)}
        return dict(OFFLINE)

    patcher = patch("netllm_core.pool.probe_openai_compat_sync", side_effect=probe)
    patcher.start()
    return pool


@pytest.fixture(autouse=True)
def _stop_patches():
    yield
    patch.stopall()


def _walk(pool: RouterPool, **kw: object) -> list[str]:
    """Every backend the failover loop would try, in order."""
    tried: list[str] = []
    for attempt in range(1, 6):
        b = pool.select_backend(
            ASKED, "least_load", attempt=attempt, exclude_ids=set(tried), **kw
        )
        if b is None:
            break
        tried.append(b.id)
    return tried


@pytest.mark.parametrize("scoring", ["legacy", "eta"])
@pytest.mark.parametrize("local_only", [True, False])
def test_running_pool_member_is_reached_past_stopped_engines(
    scoring: str, local_only: bool
) -> None:
    dead = [_engine(p, []) for p in (9001, 9002, 9003)]
    live = _engine(9004, [RUNNING])
    pool = _pool([*dead, live], {live.base_url: [RUNNING]}, scoring)
    assert _walk(pool, local_only=local_only) == ["e9004"]


@pytest.mark.parametrize("scoring", ["legacy", "eta"])
def test_pool_covers_for_a_stopped_engine_that_lists_the_model(scoring: str) -> None:
    """The engine that really serves the name is down; that is what the pool
    is for."""
    named, live = _engine(9003, [ASKED]), _engine(9004, [RUNNING])
    pool = _pool([named, live], {live.base_url: [RUNNING]}, scoring)
    assert _walk(pool, local_only=True)[0] == "e9004"


@pytest.mark.parametrize("scoring", ["legacy", "eta"])
def test_everything_stopped_is_one_try_not_four(scoring: str) -> None:
    """Only the engine known to have a matching model is worth a last try."""
    dead = [_engine(p, []) for p in (9001, 9002, 9003)]
    pool = _pool([*dead, _engine(9004, [RUNNING])], {}, scoring)
    assert _walk(pool, local_only=True) == ["e9004"]


def test_unlisted_but_reachable_engine_stays_a_candidate() -> None:
    """No ``/models`` route is not the same as nothing listening."""
    pool = _pool([_engine(8000, [])], {}, "eta")
    not_found = {"status": "error", "http_status": 404}
    with patch("netllm_core.pool.probe_openai_compat_sync", return_value=not_found):
        assert _walk(pool) == ["e8000"]


def test_nothing_running_names_the_stopped_engines() -> None:
    pool = _pool([_engine(9001, []), _engine(9002, [])], {}, "eta")
    assert _walk(pool) == []
    err = model_not_found_error(pool, ASKED)
    assert err.status_code == 503, "an outage, not a wrong model name"
    assert "127.0.0.1:9001" in str(err) and "127.0.0.1:9002" in str(err)


def test_error_keeps_the_model_list_and_hides_url_logins() -> None:
    dead, live = _engine(9001, []), _engine(9004, ["other-model"])
    dead.base_url = "http://user:hunter2@127.0.0.1:9001/v1"
    pool = _pool([dead, live], {live.base_url: ["other-model"]}, "eta")
    assert _walk(pool) == []
    text = str(model_not_found_error(pool, ASKED))
    assert "other-model" in text, "a mistyped name must still be easy to spot"
    assert "127.0.0.1:9001" in text and "hunter2" not in text


def test_refused_cloud_row_is_still_tried() -> None:
    """A row made from the caller's own key has no catalog either."""
    cloud = _engine(443, [])
    cloud.local = False
    assert _walk(_pool([cloud], {}, "eta")) == ["e443"]


# ------------------------------------------------------------------- peers


def _peer(
    *rows: tuple[str, str, list[str]],
    agent_id: str = "mini",
    ip: str = "192.168.1.11",
) -> PeerRecord:
    return PeerRecord(
        agent_id=agent_id,
        listen_url=f"http://{ip}:11400",
        backends=[
            Backend(
                id=provider,
                base_url=f"http://127.0.0.1:{8080 + i}/v1",
                provider=provider,
                health=BackendHealth(models=models, status=status),
            ).model_dump(mode="json")
            for i, (provider, status, models) in enumerate(rows)
        ],
    )


def test_peer_offers_only_models_of_engines_that_are_up() -> None:
    registry = SwarmRegistry(NetllmConfig())
    registry.register_peer(
        _peer(("omlx", "offline", ["qwen4"]), ("ollama", "online", ["bge-m3"]))
    )
    [row] = registry.peer_agent_backends()
    assert row.health.models == ["bge-m3"]


def _mesh(scoring: str, *peers: PeerRecord) -> RouterPool:
    registry = SwarmRegistry(NetllmConfig())
    for peer in peers:
        registry.register_peer(peer)
    pool = _pool([], {}, scoring)
    up = {"status": "online", "models": [], "model_count": 0}
    patch("netllm_core.pool.probe_agent_health_sync", return_value=up).start()
    pool.merge_backends(registry.peer_agent_backends())
    return pool


def _peer_walk(pool: RouterPool, model: str) -> list[str]:
    tried: list[str] = []
    while b := pool.select_backend(
        model, "least_load", attempt=len(tried) + 1, exclude_ids=set(tried)
    ):
        tried.append(b.id)
    return tried


@pytest.mark.parametrize("scoring", ["legacy", "eta"])
def test_peer_with_a_stopped_engine_is_skipped_while_another_has_the_model(
    scoring: str,
) -> None:
    down = _peer(("omlx", "offline", ["qwen4"]), agent_id="mini")
    up = _peer(("omlx", "online", ["qwen4"]), agent_id="mbp", ip="192.168.1.12")
    assert _peer_walk(_mesh(scoring, down, up), "qwen4") == ["peer:mbp"]


@pytest.mark.parametrize("scoring", ["legacy", "eta"])
@pytest.mark.parametrize("other", [[], [("ollama", "online", ["bge-m3"])]])
def test_only_holder_is_tried_once_though_reported_stopped(
    scoring: str, other: list
) -> None:
    """The report can be 25 s old: the engine may be back already."""
    pool = _mesh(scoring, _peer(("omlx", "offline", ["qwen4"]), *other))
    assert _peer_walk(pool, "qwen4") == ["peer:mini"]
    assert _peer_walk(pool, "never-heard-of-it") == []


def test_peer_with_no_known_models_and_no_engine_is_not_offered() -> None:
    """An empty model list would read as "might serve anything"."""
    registry = SwarmRegistry(NetllmConfig())
    registry.register_peer(_peer(("omlx", "offline", [])))
    assert registry.peer_agent_backends() == []


# -------------------------------------------------------- engines coming back


def _tick(pool: RouterPool, seconds: float) -> None:
    """Age every health entry instead of moving the process clock."""
    for entry in pool._health_cache.values():
        entry.last_check -= seconds


@pytest.mark.parametrize("scoring", ["legacy", "eta"])
@pytest.mark.parametrize("known", [[], [RUNNING]], ids=["unknown", "known"])
def test_engine_that_just_started_is_used_by_the_next_request(
    scoring: str, known: list[str]
) -> None:
    """Under the agent's background refresh, with every other match down."""
    holder, starting = _engine(9003, [ASKED]), _engine(9004, known)
    up: dict[str, list[str]] = {}
    pool = _pool([holder, starting], up, scoring)
    pool.serve_stale_health = True
    pool.refresh_stale_health()
    assert _walk(pool, local_only=True)[0] == "e9003"
    up[starting.base_url] = [RUNNING]
    _tick(pool, 2)  # well inside offline_retry_s: no background re-check yet
    assert _walk(pool, local_only=True)[0] == "e9004"


@pytest.mark.parametrize("scoring", ["legacy", "eta"])
def test_running_engine_with_an_empty_list_stays_a_candidate(scoring: str) -> None:
    """An engine can answer before it has listed its models."""
    starting = _engine(9004, [])
    pool = _pool([starting], {starting.base_url: []}, scoring)
    pool.serve_stale_health = True
    pool.refresh_stale_health()
    assert _walk(pool, local_only=True) == ["e9004"]


def test_an_outage_does_not_probe_on_every_request() -> None:
    from netllm_core import pool as pool_mod

    pool = _pool([_engine(9003, [ASKED])], {}, "eta")
    pool.serve_stale_health = True
    pool.refresh_stale_health()
    _tick(pool, 2)
    probe = pool_mod.probe_openai_compat_sync
    before = probe.call_count
    for _ in range(20):
        pool.select_backend(ASKED, "least_load")
    assert probe.call_count - before == 1
