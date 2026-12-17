"""Root banner, health probe, and the /ui static mount."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from netllm_core.version import get_version
from starlette.responses import Response
from starlette.types import Scope

from netllm_agent.routes.context import RouteContext

_STATIC_DIR = Path(__file__).resolve().parents[1] / "static"


class _DashboardFiles(StaticFiles):
    """The dashboard's files, which a browser must check before reusing.

    Without a Cache-Control header a browser guesses how long a file stays
    fresh, so after an upgrade it could keep running the old dashboard.js.
    `no-cache` still lets it keep the file: each load asks with the file's
    ETag and gets a body-less 304 when nothing changed.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def register(ctx: RouteContext) -> None:
    app = ctx.app
    service = ctx.service

    @app.get("/")
    async def root(request: Request) -> Any:
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            return RedirectResponse(url="/ui/", status_code=307)
        base = service.swarm.local_agent_url()
        return {
            "service": "netllm-agent",
            "version": get_version(),
            "status": "running",
            "message": (
                "OpenAI-compatible router is up. Dashboard: /ui/ — APIs: /v1/*"
            ),
            "dashboard": f"{base}/ui/",
            "openai_base_url": f"{base}/v1",
            "anthropic_base_url": base,
            "endpoints": {
                "health": f"{base}/health",
                "models": f"{base}/v1/models",
                "chat": f"{base}/v1/chat/completions",
                "responses": f"{base}/v1/responses",
                "embeddings": f"{base}/v1/embeddings",
                "messages": f"{base}/v1/messages",
                "status": f"{base}/netllm/v1/status",
                "telemetry": f"{base}/netllm/v1/telemetry",
                "version": f"{base}/netllm/v1/version",
                "update_check": f"{base}/netllm/v1/update/check",
                "dashboard": f"{base}/ui/",
                "metrics": f"{base}/metrics",
            },
            "cli": {
                "status": "netllm status",
                "discover": "netllm discover",
                "env": "netllm env",
                "test": "netllm test",
            },
        }

    if _STATIC_DIR.is_dir():
        app.mount(
            "/ui", _DashboardFiles(directory=str(_STATIC_DIR), html=True), name="ui"
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}
