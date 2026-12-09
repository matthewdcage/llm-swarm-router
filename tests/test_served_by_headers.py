"""Responses name the backend and machine that served them.

Live finding (2026-12-09): clients (e.g. a Paseo agent) could not see where
a request went. Every proxy response now carries ``x-netllm-served-by``
(backend row id) and ``x-netllm-node`` (machine), streamed or not.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from netllm_agent.app import create_app
from netllm_core.models import Backend, BackendHealth, NetllmConfig
from netllm_discovery.swarm import PeerRecord

M = "qwen3:8b"
REPLY = {
    "id": "x",
    "object": "chat.completion",
    "model": M,
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}


def _app(backend: Backend):
    cfg = NetllmConfig()
    cfg.agent.hostname = "gateway-box"
    app = create_app(cfg)
    svc = app.state.service
    svc.pool.set_backends([backend])
    svc.refresh_local_backends = AsyncMock(return_value=[backend])
    return app, svc


def _local() -> Backend:
    return Backend(
        id="omlx",
        base_url="http://127.0.0.1:8080/v1",
        provider="omlx",
        health=BackendHealth(models=[M], status="online"),
    )


@pytest.fixture(autouse=True)
def _online():
    status = {"status": "online", "models": [M], "model_count": 1}
    with (
        patch("netllm_core.pool.probe_openai_compat_sync", return_value=status),
        patch("netllm_core.pool.probe_agent_health_sync", return_value=status),
    ):
        yield


def test_non_streamed_reply_names_backend_and_node() -> None:
    app, _ = _app(_local())
    with patch(
        "netllm_agent.service.surfaces.chat.ChatAdapter.invoke",
        AsyncMock(return_value=dict(REPLY)),
    ):
        resp = TestClient(app).post(
            "/v1/chat/completions",
            json={"model": M, "messages": [{"role": "user", "content": "hi"}]},
        )
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-netllm-served-by"] == "omlx"
    assert resp.headers["x-netllm-node"] == "gateway-box"


def test_streamed_reply_names_peer_machine() -> None:
    peer = Backend(
        id="peer:mbp1",
        base_url="http://10.0.0.9:11400/v1",
        local=False,
        agent_id="mbp1",
        health=BackendHealth(models=[M], status="online"),
    )
    app, svc = _app(peer)
    svc.swarm.register_peer(
        PeerRecord(agent_id="mbp1", listen_url="http://10.0.0.9:11400", hostname="mbp")
    )

    async def _sse(*_a, **_kw):
        chunk = {
            "id": "x",
            "model": M,
            "choices": [{"index": 0, "delta": {"content": "hi"}}],
        }
        yield f"data: {json.dumps(chunk)}\n\n"
        yield "data: [DONE]\n\n"

    with patch(
        "netllm_agent.service.surfaces.chat.ChatAdapter.invoke_stream",
        lambda self, plan, inv: _sse(),
    ):
        resp = TestClient(app).post(
            "/v1/chat/completions",
            json={
                "model": M,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-netllm-served-by"] == "peer:mbp1"
    assert resp.headers["x-netllm-node"] == "mbp"
    assert "hi" in resp.text
