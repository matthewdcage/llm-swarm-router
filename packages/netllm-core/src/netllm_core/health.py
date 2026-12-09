"""Unified health probes for OpenAI-compatible inference servers."""

from __future__ import annotations

import time
from typing import Any

import httpx

from netllm_core.capabilities import model_capability

DEFAULT_TIMEOUT = 5.0
# Last-resort model for the Messages reachability probe, used only when a
# backend offers no GET /v1/models catalog. Callers should pass a model the
# backend actually serves via `fallback_model` where one is known.
_ANTHROPIC_PROBE_MODEL = "claude-3-5-haiku-20241022"
INFERENCE_TIMEOUT = 10.0
SLOW_THRESHOLD_MS = 5000

# Shared sync client for health probes: httpx.Client is thread-safe, and
# reusing one keeps connections pooled instead of a TCP+TLS setup per
# probe (selection paths can probe several backends per request).
_sync_client: httpx.Client | None = None


def _shared_sync_client() -> httpx.Client:
    global _sync_client
    if _sync_client is None:
        _sync_client = httpx.Client(timeout=DEFAULT_TIMEOUT)
    return _sync_client


def status_from_response(resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code == 200:
        body = resp.json()
        model_ids = [m.get("id", "") for m in body.get("data", [])]
        return {
            "status": "online",
            "http_status": resp.status_code,
            "model_count": len(model_ids),
            "models": model_ids,
        }
    if resp.status_code in (401, 403):
        return {
            "status": "online",
            "http_status": resp.status_code,
            "model_count": 0,
            "models": [],
            "detail": "authentication required",
        }
    return {
        "status": "error",
        "http_status": resp.status_code,
        "detail": resp.text[:200],
    }


def is_connect_failure(exc: BaseException | None) -> bool:
    """True when the upstream could not be *reached* (refused, DNS, connect
    timeout) — not when it answered with an error or was slow to generate.

    Walks ``__cause__``/``__context__`` because the SDK wrappers re-raise
    transport errors as their own normalized type ``from`` the original.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        name = type(exc).__name__
        # openai/anthropic SDKs: APIConnectionError (but not its
        # APITimeoutError subclass, which is a slow read, not a dead host).
        if name == "APIConnectionError":
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def status_from_exception(
    exc: BaseException, timeout_s: float = DEFAULT_TIMEOUT
) -> dict[str, Any]:
    if isinstance(exc, httpx.ConnectError):
        return {"status": "offline", "detail": "Connection refused"}
    if isinstance(exc, httpx.TimeoutException):
        return {
            "status": "timeout",
            "detail": f"No response within {timeout_s}s",
        }
    return {"status": "error", "detail": str(exc)}


async def probe_openai_compat(
    base_url: str,
    client: httpx.AsyncClient,
    *,
    api_key: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """GET /v1/models — 401/403 treated as online (reachable)."""
    models_url = base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        resp = await client.get(models_url, headers=headers, timeout=timeout_s)
        return status_from_response(resp)
    except Exception as exc:
        return status_from_exception(exc, timeout_s)


def agent_root_from_base_url(listen_or_v1_base: str) -> str:
    """Peer pool rows use ``{listen}/v1``; agent liveness is ``{listen}/health``."""
    url = listen_or_v1_base.rstrip("/")
    if url.endswith("/v1"):
        return url[:-3]
    return url


def probe_agent_health_sync(
    listen_or_v1_base: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """GET ``/health`` on a netllm agent — reachability only (no model catalog)."""
    health_url = agent_root_from_base_url(listen_or_v1_base).rstrip("/") + "/health"
    try:
        resp = _shared_sync_client().get(
            health_url, timeout=timeout_s, headers=headers or {}
        )
        if resp.status_code == 200:
            return {
                "status": "online",
                "http_status": resp.status_code,
                "model_count": 0,
                "models": [],
            }
        return {
            "status": "error",
            "http_status": resp.status_code,
            "detail": resp.text[:200],
            "model_count": 0,
            "models": [],
        }
    except Exception as exc:
        return status_from_exception(exc, timeout_s)


def probe_openai_compat_sync(
    base_url: str,
    *,
    api_key: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    models_url = base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        resp = _shared_sync_client().get(models_url, headers=headers, timeout=timeout_s)
        return status_from_response(resp)
    except Exception as exc:
        return status_from_exception(exc, timeout_s)


def is_online(status: dict[str, Any]) -> bool:
    return status.get("status") == "online"


async def diagnose_backend(
    base_url: str,
    client: httpx.AsyncClient,
    *,
    api_key: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Models list + optional 1-token completion latency test."""
    health = await probe_openai_compat(base_url, client, api_key=api_key)
    result: dict[str, Any] = {
        **health,
        "latency_ms": None,
        "inference_status": None,
    }
    if not is_online(health):
        return result

    models: list[str] = health.get("models") or []
    test_model = model
    if test_model and test_model not in models:
        if not any(m == test_model or m.startswith(test_model + ":") for m in models):
            result["inference_status"] = "model_not_found"
            return result
    if not test_model and models:
        # The catalog often sorts embedding models first (e.g. bge-*);
        # probing one of those with a chat completion 400s on every
        # scan and spams the provider's log. Pick a chat-capable model.
        test_model = next(
            (m for m in models if model_capability(m) == "chat"),
            models[0],
        )
    if not test_model:
        result["inference_status"] = "no_models"
        return result

    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload = {
        "model": test_model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
        "stream": False,
    }
    t0 = time.monotonic()
    try:
        resp = await client.post(
            url, json=payload, headers=headers, timeout=INFERENCE_TIMEOUT
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        result["latency_ms"] = latency_ms
        if resp.status_code == 200:
            result["inference_status"] = (
                "online_slow" if latency_ms > SLOW_THRESHOLD_MS else "online"
            )
        elif resp.status_code in (401, 403):
            result["inference_status"] = "auth_required"
        elif resp.status_code == 404:
            result["inference_status"] = "model_not_found"
        else:
            result["inference_status"] = "inference_failed"
            result["detail"] = resp.text[:200]
    except httpx.TimeoutException:
        result["latency_ms"] = int((time.monotonic() - t0) * 1000)
        result["inference_status"] = "timeout"
    except httpx.ConnectError:
        result["inference_status"] = "offline"
    except Exception as exc:
        result["inference_status"] = "inference_failed"
        result["detail"] = str(exc)
    return result


def probe_anthropic_compat_sync(
    base_url: str,
    *,
    api_key: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT,
    fallback_model: str | None = None,
) -> dict[str, Any]:
    """Reachability for an Anthropic Messages backend.

    Tries ``GET /v1/models`` first: it is free, returns the real catalog, and
    both Anthropic and OpenRouter support it. Only providers with no catalog
    endpoint fall back to a 1-token Messages call.

    That fallback used to be the *only* path, with a hardcoded model id, so
    every health refresh of a cloud Anthropic backend was a billable API call
    — roughly one every `routing.health_ttl_s` for the life of the agent — and
    it hard-depended on one model id existing on every Anthropic-compatible
    provider (Moonshot's and Z.ai's Anthropic endpoints do not serve it). See
    docs/architecture/07-findings-register.md F-07.
    """
    catalog = _anthropic_models_probe_sync(base_url, api_key, timeout_s)
    if catalog is not None:
        return catalog

    messages_url = _anthropic_messages_url(base_url)
    headers: dict[str, str] = {"content-type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    payload = {
        "model": fallback_model or _ANTHROPIC_PROBE_MODEL,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }
    try:
        resp = _shared_sync_client().post(
            messages_url, json=payload, headers=headers, timeout=timeout_s
        )
        return _anthropic_probe_status(resp)
    except Exception as exc:
        return status_from_exception(exc, timeout_s)


def _anthropic_models_probe_sync(
    base_url: str,
    api_key: str | None,
    timeout_s: float,
) -> dict[str, Any] | None:
    """GET /v1/models on an Anthropic-format backend.

    Returns None when the endpoint is absent (404/405) so the caller can fall
    back to the Messages probe; a 401/403 still counts as reachable.
    """
    if not api_key:
        return None
    root = base_url.rstrip("/")
    models_url = root + "/models" if root.endswith("/v1") else root + "/v1/models"
    try:
        resp = _shared_sync_client().get(
            models_url,
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
            timeout=timeout_s,
        )
    except Exception:
        # Network-level failure: let the Messages probe produce the verdict so
        # the two paths cannot disagree about what "offline" means.
        return None
    if resp.status_code in (404, 405):
        return None
    if resp.status_code == 200:
        return status_from_response(resp)
    if resp.status_code in (401, 403):
        return {
            "status": "online",
            "http_status": resp.status_code,
            "model_count": 0,
            "models": [],
            "detail": "authentication required",
        }
    return None


def _anthropic_messages_url(base_url: str) -> str:
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        return root + "/messages"
    return root + "/v1/messages"


def _anthropic_probe_status(resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code == 200:
        return {
            "status": "online",
            "http_status": resp.status_code,
            "model_count": 0,
            "models": [],
        }
    if resp.status_code in (401, 403):
        return {
            "status": "online",
            "http_status": resp.status_code,
            "model_count": 0,
            "models": [],
            "detail": "authentication required",
        }
    if resp.status_code in (400, 404, 422):
        return {
            "status": "online",
            "http_status": resp.status_code,
            "model_count": 0,
            "models": [],
            "detail": "reachable (request rejected)",
        }
    return {
        "status": "error",
        "http_status": resp.status_code,
        "detail": resp.text[:200],
    }
