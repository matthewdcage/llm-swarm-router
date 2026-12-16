"""A request whose caller has hung up must stop, not run to completion.

Live (2026-12-15): callers timed out on long prompts, but the gateway kept
waiting on the engine for each of them, so 42 requests were open to one
engine for 22 live connections and new work queued behind answers nobody
would read.

Real sockets on both sides: the point is that closing one closes the other.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import uvicorn
from netllm_agent.app import create_app
from netllm_core.models import NetllmConfig

MODEL = "slow-model"
EMBED = "bge-m3"
MSGS = [{"role": "user", "content": "hi"}]
CHAT = {"model": MODEL, "messages": MSGS}
REQUESTS = {
    "/v1/chat/completions": CHAT,
    "/v1/messages": {**CHAT, "max_tokens": 8},
    "/v1/responses": {"model": MODEL, "input": "hi"},
    "/v1/embeddings": {"model": EMBED, "input": "hi"},
}
CASES = [(path, False) for path in REQUESTS] + [
    (path, True) for path in REQUESTS if path != "/v1/embeddings"
]


class Engine:
    """Lists its model at once; holds every inference call until released."""

    def __init__(self) -> None:
        self.url = ""
        self.calls = 0
        self.started = asyncio.Event()
        self.hung_up = asyncio.Event()
        self.answer = asyncio.Event()

    async def handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            head = (await r.readuntil(b"\r\n\r\n")).decode().lower()
            size = next(
                (
                    int(line.split(":")[1])
                    for line in head.split("\r\n")
                    if line.startswith("content-length:")
                ),
                0,
            )
            await r.readexactly(size)
            body: dict[str, Any] = {
                "object": "list",
                "data": [{"id": MODEL}, {"id": EMBED}],
            }
            if head.startswith("post"):
                self.calls += 1
                self.started.set()
                gone = asyncio.ensure_future(r.read())
                ready = asyncio.ensure_future(self.answer.wait())
                await asyncio.wait({gone, ready}, return_when="FIRST_COMPLETED")
                ready.cancel()
                if gone.done():
                    self.hung_up.set()
                    return
                gone.cancel()
                message = {"role": "assistant", "content": "hello"}
                body = {
                    "id": "x",
                    "object": "chat.completion",
                    "created": 1,
                    "model": MODEL,
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": "stop"}
                    ],
                }
            raw = json.dumps(body).encode()
            w.write(
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                b"connection: close\r\ncontent-length: %d\r\n\r\n" % len(raw) + raw
            )
            await w.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            w.close()


@asynccontextmanager
async def _router(
    engines: int, scoring: str = "legacy"
) -> AsyncIterator[tuple[str, Any, list[Engine]]]:
    rows = [Engine() for _ in range(engines)]
    servers = []
    for e in rows:
        srv = await asyncio.start_server(e.handle, "127.0.0.1", 0)
        e.url = f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}/v1"
        servers.append(srv)
    data = NetllmConfig().model_dump(mode="python")
    data["swarm"]["mdns"] = False
    data["agent"]["advertise"] = False
    data["discovery"]["providers"] = []
    data["routing"]["scoring"] = scoring
    data["routing"]["backends"] = [
        {"base_url": e.url, "provider": "custom", "enabled": True, "local": True}
        for e in rows
    ]
    app = create_app(NetllmConfig.model_validate(data))
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(30):
            while not server.started:
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}", app.state.service, rows
    finally:
        for e in rows:
            e.answer.set()
        server.should_exit = True
        await task
        for srv in servers:
            srv.close()


@pytest.mark.parametrize(("path", "stream"), CASES)
async def test_hanging_up_stops_the_engine_call(path: str, stream: bool) -> None:
    body = {**REQUESTS[path], **({"stream": True} if stream else {})}
    async with _router(2) as (url, service, engines):
        async with httpx.AsyncClient(base_url=url, timeout=30) as client:
            call = asyncio.create_task(client.post(path, json=body))
            waits = [asyncio.create_task(e.started.wait()) for e in engines]
            done, _ = await asyncio.wait(
                waits, timeout=20, return_when="FIRST_COMPLETED"
            )
            assert done, "the request never reached an engine"
            busy = next(e for e in engines if e.started.is_set())
            assert sum(b.in_flight for b in service.pool.backends) == 1

            call.cancel()  # closes the caller's connection
            await asyncio.wait_for(busy.hung_up.wait(), 10)

            async with asyncio.timeout(10):
                while any(b.in_flight for b in service.pool.backends):
                    await asyncio.sleep(0.01)
            for w in waits:
                w.cancel()
        assert sum(e.calls for e in engines) == 1, "nothing to fail over for"
        assert not any(service._source_in_flight.values())  # noqa: SLF001
        assert all(b.health.status != "offline" for b in service.pool.backends)


async def test_a_caller_who_waits_still_gets_the_answer() -> None:
    async with _router(1) as (url, _service, [engine]):
        async with httpx.AsyncClient(base_url=url, timeout=30) as client:
            call = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT))
            await asyncio.wait_for(engine.started.wait(), 20)
            await asyncio.sleep(0.2)
            engine.answer.set()
            reply = await call
    assert reply.status_code == 200
    assert reply.json()["choices"][0]["message"]["content"] == "hello"
    assert reply.headers["x-netllm-served-by"]


@pytest.mark.parametrize("stream", [False, True])
async def test_hanging_up_gives_up_the_place_in_line(stream: bool) -> None:
    """The scorer stops counting a long prompt once nobody waits for it."""
    long = [{"role": "user", "content": "word " * 100_000}]
    body = {**CHAT, "messages": long, "stream": stream}
    async with _router(1, scoring="eta") as (url, service, [engine]):
        [backend] = service.pool.backends
        line = service.pool._prefills  # noqa: SLF001
        async with httpx.AsyncClient(base_url=url, timeout=30) as client:
            call = asyncio.create_task(client.post("/v1/chat/completions", json=body))
            await asyncio.wait_for(engine.started.wait(), 20)
            assert line.wait_s(backend.id) > 60
            call.cancel()
            async with asyncio.timeout(10):
                while line.wait_s(backend.id):
                    await asyncio.sleep(0.01)
