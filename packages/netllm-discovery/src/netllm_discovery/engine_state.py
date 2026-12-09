"""Engine state probes — what each local engine says about its models.

State-aware routing, item 1. Pure parsers (``parse_*``) turn one engine
response into :class:`~netllm_core.model_state.ModelState` rows and never
raise on missing or odd keys; :func:`poll_engine_state` fetches the right
endpoints for a backend's provider.

Every request here is a read-only GET. Nothing in this module may trigger
inference: on a memory-constrained host a probe that forces a load evicts
the resident model (the rule ``local._probe_url`` states for scans).

| Engine    | Endpoints                                  | Authoritative       |
|-----------|--------------------------------------------|---------------------|
| oMLX      | admin status, ``/admin/api/stats|activity`` | no                  |
| Ollama    | ``/api/ps``                                | yes (resident set)  |
| LM Studio | ``/api/v0/models``                         | yes (whole catalog) |
| vLLM      | ``/metrics`` + ``/v1/models``              | no                  |
| Strata    | ``/health`` + ``/v1/models``               | no                  |

"Authoritative" means the response enumerates the resident set, so a model
it no longer lists is no longer loaded.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from netllm_core.model_state import ModelState

logger = logging.getLogger(__name__)

__all__ = [
    "AUTHORITATIVE_PROVIDERS",
    "parse_lmstudio_models",
    "parse_ollama_ps",
    "parse_omlx_state",
    "parse_strata_state",
    "parse_vllm_metrics",
    "parse_vllm_models",
    "poll_engine_state",
    "service_root",
]

AUTHORITATIVE_PROVIDERS = frozenset({"ollama", "lmstudio"})
_PROBE_TIMEOUT_S = 2.0


def service_root(base_url: str) -> str:
    """``http://host:port/v1`` → ``http://host:port`` (engine admin root)."""
    raw = base_url.strip().rstrip("/")
    if raw.endswith("/v1"):
        raw = raw[:-3]
    return raw.rstrip("/")


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = int(float(value))
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None


def _items(body: dict[str, Any], key: str) -> list[Any]:
    value = body.get(key)
    return value if isinstance(value, list) else []


def _model_name(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return str(item.get("id") or item.get("model") or item.get("name") or "")
    return ""


# -- Ollama ------------------------------------------------------------------


def parse_ollama_ps(body: Any) -> list[ModelState]:
    """``GET /api/ps`` → one loaded row per resident model.

    ``context_length`` exists only on newer Ollama; older releases give
    ``None`` (no context filtering for them). ``size_vram`` vs ``size``
    tells whether the model is fully on the GPU.
    """
    if not isinstance(body, dict):
        return []
    out: list[ModelState] = []
    for item in _items(body, "models"):
        if not isinstance(item, dict):
            continue
        name = str(item.get("model") or item.get("name") or "")
        if not name:
            continue
        size = _int(item.get("size"))
        vram = _int(item.get("size_vram"))
        state = ModelState(
            backend_id="",
            model=name,
            engine="ollama",
            installed=True,
            loaded=True,
            context_len=_int(item.get("context_length")),
        )
        if size and vram is not None and vram < size:
            # Partial CPU offload — the main reason an Ollama row is slow.
            # Reported as the offloaded fraction on gpu_busy (0..1, higher
            # is worse); a fully GPU-resident model reports nothing.
            state.gpu_busy = round(1.0 - vram / size, 3)
        out.append(state)
    return out


# -- LM Studio ---------------------------------------------------------------


def parse_lmstudio_models(body: Any) -> list[ModelState]:
    """``GET /api/v0/models`` → every catalog entry, loaded or not.

    Embedding models are reported too; capability filtering happens in the
    resolver, not here.
    """
    if not isinstance(body, dict):
        return []
    out: list[ModelState] = []
    for item in _items(body, "data"):
        if not isinstance(item, dict):
            continue
        name = str(item.get("id") or "")
        if not name:
            continue
        state_raw = str(item.get("state") or "").lower()
        loaded: bool | None
        if state_raw == "loaded":
            loaded = True
        elif state_raw in ("not-loaded", "not_loaded", "unloaded"):
            loaded = False
        else:
            loaded = None
        ctx = None
        if loaded:
            ctx = _int(item.get("loaded_context_length")) or _int(
                item.get("max_context_length")
            )
        out.append(
            ModelState(
                backend_id="",
                model=name,
                engine="lmstudio",
                installed=True,
                loaded=loaded,
                context_len=ctx,
            )
        )
    return out


# -- vLLM --------------------------------------------------------------------

_METRIC_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>[^}]*)\})?\s+(?P<value>\S+)"
)
_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')

_VLLM_RUNNING = ("vllm:num_requests_running",)
_VLLM_WAITING = ("vllm:num_requests_waiting",)
# v0 and v1 spell KV-cache usage differently; both are 0..1.
_VLLM_KV = ("vllm:gpu_cache_usage_perc", "vllm:kv_cache_usage_perc")


def parse_vllm_metrics(text: Any) -> list[ModelState]:
    """Prometheus ``/metrics`` → queue + KV pressure per ``model_name``."""
    if not isinstance(text, str):
        return []
    acc: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _METRIC_RE.match(line)
        if not m:
            continue
        name = m.group("name")
        if name not in (*_VLLM_RUNNING, *_VLLM_WAITING, *_VLLM_KV):
            continue
        labels = dict(_LABEL_RE.findall(m.group("labels") or ""))
        model = labels.get("model_name", "")
        if not model:
            continue
        value = _float(m.group("value"))
        if value is None:
            continue
        slot = acc.setdefault(model, {})
        if name in _VLLM_RUNNING:
            slot["running"] = slot.get("running", 0.0) + value
        elif name in _VLLM_WAITING:
            slot["waiting"] = slot.get("waiting", 0.0) + value
        else:
            slot["kv"] = max(slot.get("kv", 0.0), value)
    out: list[ModelState] = []
    for model, slot in acc.items():
        out.append(
            ModelState(
                backend_id="",
                model=model,
                engine="vllm",
                installed=True,
                loaded=True,
                queue_running=int(slot["running"]) if "running" in slot else None,
                queue_waiting=int(slot["waiting"]) if "waiting" in slot else None,
                gpu_busy=round(min(1.0, slot["kv"]), 3) if "kv" in slot else None,
            )
        )
    return out


def parse_vllm_models(body: Any) -> list[ModelState]:
    """``/v1/models`` on vLLM carries ``max_model_len`` (the loaded context)."""
    if not isinstance(body, dict):
        return []
    out: list[ModelState] = []
    for item in _items(body, "data"):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        out.append(
            ModelState(
                backend_id="",
                model=str(item["id"]),
                engine="vllm",
                installed=True,
                loaded=True,
                context_len=_int(item.get("max_model_len")),
            )
        )
    return out


# -- oMLX --------------------------------------------------------------------


def parse_omlx_state(
    status: Any = None, stats: Any = None, activity: Any = None
) -> list[ModelState]:
    """oMLX admin payloads → rows for every loaded model.

    oMLX reports queue and throughput engine-wide. The queue is shared, so
    it is attributed to every loaded model. The throughput averages are
    attributed to the primary model only: assigning one model's tok/s to
    another would mis-rank them.
    """
    loaded: list[str] = []
    primary = ""
    for payload in (status, stats):
        if not isinstance(payload, dict):
            continue
        for key in ("loaded_models", "active_models"):
            items = payload.get(key)
            if isinstance(items, list):
                for item in items:
                    name = _model_name(item)
                    if name and name not in loaded:
                        loaded.append(name)
        p = payload.get("primary_model") or payload.get("current_model")
        if isinstance(p, dict):
            p = p.get("id") or p.get("name")
        if p and not primary:
            primary = str(p)
    if primary and primary not in loaded:
        loaded.insert(0, primary)
    if not primary and loaded:
        primary = loaded[0]

    running = waiting = None
    prefill = decode = cache = None
    if isinstance(activity, dict):
        running = _int(activity.get("active_requests"))
        waiting = _int(activity.get("waiting_requests"))
    if isinstance(stats, dict):
        if running is None:
            running = _int(stats.get("total_active_requests"))
        if waiting is None:
            waiting = _int(stats.get("total_waiting_requests"))
        prefill = _float(stats.get("avg_prefill_tps")) or None
        decode = _float(stats.get("avg_generation_tps")) or None
        eff = _float(stats.get("cache_efficiency"))
        if eff is not None:
            cache = min(1.0, eff / 100.0 if eff > 1.0 else eff)

    out: list[ModelState] = []
    for name in loaded:
        state = ModelState(
            backend_id="",
            model=name,
            engine="omlx",
            installed=True,
            loaded=True,
            queue_running=running,
            queue_waiting=waiting,
        )
        if name == primary:
            state.engine_prefill_tps = prefill
            state.engine_decode_tps = decode
            state.cache_hit_rate = cache
        out.append(state)
    return out


# -- Strata ------------------------------------------------------------------


def parse_strata_state(health: Any = None, models: Any = None) -> list[ModelState]:
    """Strata ``/health`` (engine ``loaded``) + ``/v1/models`` (per-entry state)."""
    engine_loaded: bool | None = None
    if isinstance(health, dict) and "loaded" in health:
        engine_loaded = bool(health.get("loaded"))
    out: list[ModelState] = []
    if isinstance(models, dict):
        for item in _items(models, "data"):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            # Older Strata: flat ``state``; 0.2.x: ``status: {"value": ...}``
            # (same rule as strata.parse_strata_models_payload).
            raw = item.get("state")
            if raw is None:
                status = item.get("status")
                raw = status.get("value") if isinstance(status, dict) else status
            state_raw = str(raw or "").lower()
            loaded: bool | None = engine_loaded
            if state_raw == "unloaded":
                loaded = False
            elif state_raw == "loaded":
                loaded = True
            out.append(
                ModelState(
                    backend_id="",
                    model=str(item["id"]),
                    engine="strata",
                    installed=True,
                    loaded=loaded,
                )
            )
    return out


# -- fetch -------------------------------------------------------------------


async def _get_json(client: httpx.AsyncClient, url: str, **kw: Any) -> Any:
    try:
        resp = await client.get(url, timeout=_PROBE_TIMEOUT_S, **kw)
    except Exception as exc:
        logger.debug("engine probe %s failed: %s", url, exc)
        return None
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


async def _get_text(client: httpx.AsyncClient, url: str, **kw: Any) -> str | None:
    try:
        resp = await client.get(url, timeout=_PROBE_TIMEOUT_S, **kw)
    except Exception as exc:
        logger.debug("engine probe %s failed: %s", url, exc)
        return None
    return resp.text if resp.status_code == 200 else None


async def poll_engine_state(
    provider: str,
    base_url: str,
    client: httpx.AsyncClient,
    *,
    api_key: str = "",
) -> list[ModelState] | None:
    """Fetch and parse one backend's engine state.

    Returns ``None`` when the provider exposes nothing (cloud, custom,
    freetoken) or every endpoint failed — "no information", which the
    store treats as "change nothing". ``[]`` is a real answer: nothing
    resident.
    """
    root = service_root(base_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    kw: dict[str, Any] = {"headers": headers} if headers else {}
    if provider == "ollama":
        body = await _get_json(client, f"{root}/api/ps", **kw)
        return None if body is None else parse_ollama_ps(body)
    if provider == "lmstudio":
        body = await _get_json(client, f"{root}/api/v0/models", **kw)
        return None if body is None else parse_lmstudio_models(body)
    if provider == "vllm":
        text = await _get_text(client, f"{root}/metrics", **kw)
        models = await _get_json(client, f"{root}/v1/models", **kw)
        if text is None and models is None:
            return None
        by_model: dict[str, ModelState] = {}
        for row in parse_vllm_models(models):
            by_model[row.model] = row
        for row in parse_vllm_metrics(text):
            existing = by_model.get(row.model)
            if existing is None:
                by_model[row.model] = row
            else:
                existing.merge(row)
        return list(by_model.values())
    if provider == "omlx":
        status = None
        for path in ("/api/server-info", "/api/status", "/admin/api/status"):
            status = await _get_json(client, f"{root}{path}", **kw)
            if isinstance(status, dict):
                break
        stats = await _get_json(
            client, f"{root}/admin/api/stats", params={"scope": "session"}, **kw
        )
        activity = await _get_json(client, f"{root}/admin/api/activity", **kw)
        if status is None and stats is None and activity is None:
            return None
        return parse_omlx_state(status, stats, activity)
    if provider == "strata":
        health = await _get_json(client, f"{root}/health", **kw)
        models = await _get_json(client, f"{root}/v1/models", **kw)
        if health is None and models is None:
            return None
        return parse_strata_state(health, models)
    return None
