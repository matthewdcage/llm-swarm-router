"""A machine that says "this prompt is too large" is believed, once.

Live, December 2026: a Mac short of memory refused 64 long prompts in six
hours. Each refusal was sent again to the same Mac's other address, where it
had to fail again (128 attempts), and nothing was remembered, so the next
prompt of that size went there too.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from drivers import contract_environment
from farm import http, ok
from netllm_core.models import Backend, BackendHealth
from netllm_discovery.swarm import PeerRecord

CHAT = "farm-chat"
LAN, VPN, OTHER = "192.168.1.11", "100.72.0.11", "192.168.1.12"

# oMLX's own wording: the memory guard, and the context limit.
MEMORY = (
    "oMLX prefill memory guard rejected this prompt: Prefill context too large "
    "for available memory. To continue, set Memory Guard to aggressive."
)
CONTEXT = "Prompt is too long: 134406 tokens > 132000 maximum context length"
REFUSALS = [
    pytest.param(http(400, message=MEMORY), id="memory"),
    pytest.param(http(400, message=CONTEXT), id="context"),
]


def _peer(agent_id: str, ip: str, *also: str) -> PeerRecord:
    return PeerRecord(
        agent_id=agent_id,
        listen_url=f"http://{ip}:11400",
        also_reachable_at=[f"http://{a}:11400" for a in also],
        backends=[
            Backend(
                id="omlx",
                base_url="http://127.0.0.1:8080/v1",
                provider="omlx",
                health=BackendHealth(models=[CHAT], status="online"),
            ).model_dump(mode="json")
        ],
    )


@contextmanager
def _mesh(big_mac: list[dict[str, Any]], other: list[dict[str, Any]]) -> Iterator[Any]:
    """``mac-a`` answers on two addresses; ``mac-b`` on one."""

    def row(name: str, ip: str, script: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "name": name,
            "models": [CHAT],
            "script": script,
            "url": f"http://{ip}:11400/v1",
            "configured": False,
        }

    scenario = {
        "backends": [
            row("a-lan", LAN, big_mac),
            row("a-vpn", VPN, big_mac),
            row("b-lan", OTHER, other),
        ],
        "routing": {"default_strategy": "failover"},
    }
    with contract_environment(scenario) as env:
        env.service.swarm.register_peer(_peer("mac-a", LAN, VPN))
        env.service.swarm.register_peer(_peer("mac-b", OTHER))
        yield env


def _ask(env: Any, path: str, words: int) -> tuple[int, list[str]]:
    """``(status, machines tried)`` for one prompt of about this size."""
    before = len(env.farm.inference_calls())
    messages = [{"role": "user", "content": "word " * words}]
    result = env.drive({"path": path, "body": {"model": CHAT, "messages": messages}})
    return result.status, [c["backend"] for c in env.farm.inference_calls()[before:]]


@pytest.mark.parametrize("path", ["chat_ns", "chat_s"])
@pytest.mark.parametrize("refusal", REFUSALS)
def test_one_refusal_then_the_other_machine(path: str, refusal: dict) -> None:
    with _mesh([refusal], [ok()]) as env:
        assert _ask(env, path, 4000) == (200, ["a-lan", "b-lan"])


@pytest.mark.parametrize("path", ["chat_ns", "chat_s"])
@pytest.mark.parametrize("status", [400, 404, 500, 503])
def test_http_failures_try_the_other_machine(path: str, status: int) -> None:
    with _mesh([http(status)], [ok()]) as env:
        assert _ask(env, path, 4000) == (200, ["a-lan", "b-lan"])


@pytest.mark.parametrize("path", ["chat_ns", "chat_s"])
@pytest.mark.parametrize(
    ("failure", "next_address"),
    [
        (httpx.ConnectError, "a-vpn"),
        (httpx.ConnectTimeout, "a-vpn"),
        (httpx.ReadTimeout, "b-lan"),
    ],
)
def test_only_connect_failures_try_the_second_address(
    path: str, failure: type[httpx.TransportError], next_address: str
) -> None:
    with _mesh([ok()], [ok()]) as env:
        lan = next(b for b in env.farm.backends if b.name == "a-lan")
        with patch.object(lan, "next_behavior", side_effect=failure("timed out")):
            assert _ask(env, path, 4000) == (200, ["a-lan", next_address])


@pytest.mark.parametrize("refusal", REFUSALS)
def test_refused_size_is_remembered(refusal: dict) -> None:
    with _mesh([refusal, ok()], [ok()]) as env:
        assert _ask(env, "chat_ns", 4000) == (200, ["a-lan", "b-lan"])
        # Same size or larger: straight to the other machine.
        assert _ask(env, "chat_ns", 4000) == (200, ["b-lan"])
        assert _ask(env, "chat_ns", 6000) == (200, ["b-lan"])
        # A shorter prompt may well fit.
        assert _ask(env, "chat_ns", 400) == (200, ["a-lan"])


def test_refused_size_is_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Memory frees up, so the limit must not stick."""
    monkeypatch.setattr("netllm_core.pool.TOO_LARGE_TTL_S", 0.0)
    with _mesh([http(400, message=MEMORY), ok()], [ok()]) as env:
        assert _ask(env, "chat_ns", 4000) == (200, ["a-lan", "b-lan"])
        assert _ask(env, "chat_ns", 4000) == (200, ["a-lan"])


def test_everyone_refused_is_still_tried_and_tells_the_client_why() -> None:
    """A remembered size is a guess about now; it never blocks a request."""
    refusal = http(400, message=CONTEXT)
    with _mesh([refusal], [refusal]) as env:
        assert _ask(env, "chat_ns", 4000) == (400, ["a-lan", "b-lan"])
        assert _ask(env, "chat_ns", 4000) == (400, ["a-lan", "b-lan"])


def test_a_refusal_is_not_a_fault() -> None:
    """Long prompts must not take a healthy engine out of rotation."""
    with contract_environment(
        {
            "backends": [
                {
                    "name": "alpha",
                    "models": [CHAT],
                    "script": [http(400, message=CONTEXT)] * 4 + [ok()],
                }
            ],
            "routing": {"default_strategy": "failover", "max_backend_failures": 2},
        }
    ) as env:
        for _ in range(4):
            assert _ask(env, "chat_ns", 4000)[0] == 400
        [row] = [b for b in env.service.pool.backends if "alpha" in b.base_url]
        assert env.service.pool.cached_online(row)
        assert _ask(env, "chat_ns", 50) == (200, ["alpha"])


# ------------------------------------------------ the caller's own limits hold


def _send(env: Any, headers: dict[str, str]) -> tuple[int, list[str]]:
    before = len(env.farm.inference_calls())
    messages = [{"role": "user", "content": "word " * 4000}]
    body = {"model": CHAT, "messages": messages}
    result = env.drive({"path": "chat_ns", "body": body, "headers": headers})
    return result.status, [c["backend"] for c in env.farm.inference_calls()[before:]]


def test_a_pin_is_not_overridden_by_a_remembered_size() -> None:
    """The caller named the machine; a guess about its memory must not."""
    with _mesh([http(400, message=MEMORY), ok()], [ok()]) as env:
        assert _ask(env, "chat_ns", 4000) == (200, ["a-lan", "b-lan"])
        assert _ask(env, "chat_ns", 4000) == (200, ["b-lan"])
        pin = {"x-netllm-backend": "peer:mac-a"}
        assert _send(env, pin) == (200, ["a-lan"])


def test_local_only_never_leaves_the_machine_after_a_refusal() -> None:
    with _mesh([ok()], [ok()]) as env:
        local = env.farm.add_backend(
            "here", models=[CHAT], script=[http(400, message=MEMORY)]
        )
        row = Backend(
            id="here",
            base_url=local.base_url,
            provider="omlx",
            health=BackendHealth(models=[CHAT], status="online"),
        )
        scan = env.service._local_scan_cache or []
        env.service._local_scan_cache = [*scan, row]
        env.service._local_scan_at = float("inf")
        only = {"x-netllm-local-only": "1"}
        for _ in range(2):  # the second time, the size is remembered
            assert _send(env, only) == (400, ["here"])
