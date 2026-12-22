"""Per-attempt success/failure accounting — the one ledger (plan §1).

Cluster ``accounting.py`` of the F-26 split: ``AttemptRecorder`` plus the two
usage parsers it reads and the factory the engine calls. Nothing else in the
agent may touch ``pool.mark_success``/``mark_failure``, ``REQUESTS_TOTAL`` or
``is_capacity_error``.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from netllm_core.health import is_connect_failure
from netllm_core.pool import is_capacity_error, is_too_large_error
from netllm_core.usage_signals import UsageSignals, parse_usage_signals

from netllm_agent.metrics import (
    COMPLETION_TOKENS_TOTAL,
    PROMPT_TOKENS_TOTAL,
    REQUEST_LATENCY,
    REQUESTS_TOTAL,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from netllm_core.models import Backend

    from netllm_agent.request_plan import RequestPlan
    from netllm_agent.shard import ShardContext

    from . import AgentService

logger = logging.getLogger(__name__)

__all__ = [
    "AccountingMixin",
    "AttemptRecorder",
    "_token_count",
    "signals_from_response",
    "signals_from_sse_chunk",
]

# A non-null finish/stop reason in an SSE chunk (OpenAI sends
# ``"finish_reason":null`` on every chunk; only the last one names it).
_STOP_REASON_RE = re.compile(r'"(?:finish|stop)_reason"\s*:\s*"')

# Substrings that can appear in an SSE frame carrying generated content. A
# cheap pre-filter so a stream that never produces content (an immediate
# error frame, a keepalive-only idle) is not JSON-parsed frame by frame.
_CONTENT_HINTS = (
    '"content"',
    '"text"',
    '"partial_json"',
    '"thinking"',
    '"reasoning',
    '"tool_calls"',
)


def _token_count(value: Any) -> int:
    """Backend-supplied usage values are untrusted; never raise mid-stream."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _event_carries_content(obj: Any) -> bool:
    """True when one decoded SSE event carries generated content.

    Both wire dialects, and deliberately narrow: an OpenAI role-only opener
    (``delta: {"role": "assistant", "content": ""}``) and Anthropic's
    ``message_start`` / ``ping`` are protocol frames, not tokens. Counting
    them would make TTFT measure how fast the upstream acknowledged the
    request rather than how long the user waited for the first word.
    """
    if not isinstance(obj, dict):
        return False
    # Anthropic Messages: content_block_delta / thinking_delta / input_json_delta.
    delta = obj.get("delta")
    if isinstance(delta, dict):
        for key in ("text", "partial_json", "thinking"):
            if delta.get(key):
                return True
    choices = obj.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        if choice.get("text"):  # legacy completions
            return True
        chunk_delta = choice.get("delta")
        if isinstance(chunk_delta, dict):
            for key in ("content", "reasoning_content", "reasoning", "tool_calls"):
                if chunk_delta.get(key):
                    return True
    return False


def _stop_reason(obj: Any) -> str | None:
    """finish_reason (OpenAI choices) / stop_reason (Anthropic) of one event."""
    if not isinstance(obj, dict):
        return None
    for holder in (obj, obj.get("delta"), obj.get("message")):
        if isinstance(holder, dict) and isinstance(holder.get("stop_reason"), str):
            return holder["stop_reason"]
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict) and isinstance(
                choice.get("finish_reason"), str
            ):
                return choice["finish_reason"]
    return None


def signals_from_response(result: Any) -> UsageSignals:
    """Engine-measured signals from a non-streaming response body."""
    if not isinstance(result, dict):
        return UsageSignals()
    return parse_usage_signals(result.get("usage"), finish_reason=_stop_reason(result))


def signals_from_sse_chunk(chunk: str) -> UsageSignals:
    """Engine-measured signals carried by one SSE chunk, if any.

    The usage block rides on the final chunk (OpenAI
    ``stream_options.include_usage``) or on ``message_start`` /
    ``message_delta`` (Anthropic); the finish reason on the last choice
    chunk or ``message_delta``. Cheap substring gates keep content chunks
    from being parsed twice.
    """
    out = UsageSignals()
    if '"usage"' not in chunk and not _STOP_REASON_RE.search(chunk):
        return out
    for line in chunk.split("\n"):
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            message = obj.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
        out.merge(parse_usage_signals(usage, finish_reason=_stop_reason(obj)))
    return out


def _sse_carries_content(chunk: str) -> bool:
    """True when an SSE chunk contains at least one content-bearing event."""
    if not chunk:
        return False
    for hint in _CONTENT_HINTS:
        if hint in chunk:
            break
    else:
        return False
    for line in chunk.split("\n"):
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        if _event_carries_content(obj):
            return True
    return False


def _plan_scenario(plan: Any) -> str:
    """The plan's classified scenario, or "" when there is no plan (or a
    stand-in without one): a ledger dimension must never fail a request."""
    scenario = getattr(plan, "scenario", None) if plan is not None else None
    return str(scenario) if scenario else ""


class AttemptRecorder:
    """The one place per-attempt success and failure accounting lands.

    Before this existed, each of the five proxy paths (chat ns/s,
    embeddings, messages ns/s) inlined its own success block and its own
    failure block, which is why a fix could land on one loop only
    (behavior-matrix.md D1/D2, F-24). Every path now routes accounting
    through a recorder instead, so the pool ledger, ``REQUESTS_TOTAL``,
    ``REQUEST_LATENCY``, the token counters, ``telemetry.record_usage``,
    ``_request_count`` and shard completion are written by exactly one
    piece of code.

    One instance per proxied request; the instance is threaded into the
    per-attempt helpers (``_stream_with_metrics``, ``_messages_attempt``)
    so an inner wrapper and the outer failover loop share its dedup
    ledger.
    """

    __slots__ = ("_plan", "_recorded_failures", "_service", "_ttft_s", "_usage")

    def __init__(self, service: AgentService, plan: RequestPlan | None = None) -> None:
        self._service = service
        # The plan supplies the ledger's non-backend dimensions (source,
        # policy, API surface). Optional so a test can build a bare recorder.
        self._plan = plan
        # Exceptions already accounted for, held by identity. A stream
        # wrapper records the failure and re-raises the same object to
        # the failover loop; without this the loop's own except clause
        # would count it a second time (D2 dedup guard).
        self._recorded_failures: list[Exception] = []
        # Measured time-to-first-token, seconds. None until a streaming path
        # stamps it, and None forever on a non-streaming request — where TTFT
        # is not observable at all.
        self._ttft_s: float | None = None
        # What the engine itself measured (load, TTFT, rates, cached prefix,
        # reasoning tokens), from the response's usage block.
        self._usage = UsageSignals()

    def observe_stream_chunk(self, chunk: str, *, started_at: float) -> None:
        """Stamp time-to-first-token at the first content-bearing SSE frame.

        The timestamp arrives *through the recorder* rather than through the
        five proxy paths, on purpose: hand-copying per-attempt accounting into
        each path is the duplication that produced F-24, and the recorder is
        the one object every path already shares. Called once per streamed
        chunk; after the stamp is taken it is a single ``is not None`` test.
        """
        if self._ttft_s is None and _sse_carries_content(chunk):
            self._ttft_s = max(0.0, time.monotonic() - started_at)
        signals = signals_from_sse_chunk(chunk)
        if signals:
            self._usage.merge(signals)

    def observe_result(self, result: Any) -> None:
        """Read the engine-measured signals from a non-streaming body."""
        signals = signals_from_response(result)
        if signals:
            self._usage.merge(signals)

    def success(
        self,
        *,
        backend: Backend,
        model: str,
        latency_s: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        shard: ShardContext | None = None,
    ) -> None:
        """Full success accounting for one completed attempt."""
        service = self._service
        service.pool.mark_success(backend, latency_s * 1000)
        self._observe_model_state(
            backend=backend,
            model=model,
            latency_s=latency_s,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        REQUESTS_TOTAL.labels(backend=backend.base_url, model=model, status="ok").inc()
        REQUEST_LATENCY.labels(backend=backend.base_url).observe(latency_s)
        if prompt_tokens or completion_tokens:
            PROMPT_TOKENS_TOTAL.labels(backend=backend.base_url, model=model).inc(
                prompt_tokens
            )
            COMPLETION_TOKENS_TOTAL.labels(backend=backend.base_url, model=model).inc(
                completion_tokens
            )
        # UI-2. This used to pass ``latency_s * 0.3`` and ``latency_s * 0.7``:
        # two invented constants that turned total latency into a "prefill
        # speed" and a "generation speed" on the dashboard and the macOS
        # menubar. Both durations are now measured or absent. Absent means
        # 0.0 here, which leaves the duration accumulators untouched and makes
        # avg_prefill_tps report null instead of a rescaled constant.
        ttft_s = self._ttft_s
        plan = self._plan
        served = self._served_model(backend, model)
        service.telemetry.record_usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            prefill_duration=ttft_s if (ttft_s is not None and prompt_tokens) else 0.0,
            generation_duration=(
                max(0.0, latency_s - ttft_s)
                if (ttft_s is not None and completion_tokens)
                else 0.0
            ),
            latency_s=latency_s,
            ttft_s=ttft_s,
            backend_id=backend.id,
            model=model,
            source_id=plan.source.id if plan is not None else "",
            policy_key=plan.policy_key if plan is not None else "",
            surface=plan.api_format if plan is not None else "",
            served_model=served,
            scenario=_plan_scenario(plan),
        )
        service._request_count += 1
        service._mark_shard_success(shard)

    def _observe_model_state(
        self,
        *,
        backend: Backend,
        model: str,
        latency_s: float,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        """Passive speed measurement for state-aware routing (item 1).

        Keyed by the *served* id on that backend (what the engine and a
        peer's heartbeat call it), not the caller's requested name. Never
        allowed to break accounting: a resolver surprise is logged and
        dropped.
        """
        pool = self._service.pool
        try:
            plan = self._plan
            exact = plan.exact_model_only if plan is not None else False
            estimate = plan.estimate if plan is not None else None
            usage = self._usage
            served = self._served_model(backend, model)
            if estimate is not None:
                pool.note_prompt_served(
                    backend, model, estimate.prompt_tokens, exact_model_only=exact
                )
            pool.model_state.observe(
                backend.id,
                served or model,
                latency_s=latency_s,
                ttft_s=self._ttft_s,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                engine="" if backend.id.startswith("peer:") else backend.provider,
                # How contended this request was: its speed is only a
                # single-stream sample when it (mostly) ran alone.
                concurrency=pool.mean_concurrency(backend.id, latency_s),
                usage=usage,
                # The engine's prompt count minus this is its hidden prompt.
                # 0 means the estimator read nothing it knows: no baseline.
                estimated_prompt_tokens=(
                    estimate.prompt_tokens
                    if estimate is not None and estimate.prompt_tokens > 0
                    else None
                ),
                max_tokens=estimate.max_tokens if estimate is not None else None,
            )
            if (
                estimate is not None
                and estimate.session_key
                and usage.cached_tokens is not None
            ):
                # The engine reports its prefix cache: what this node now
                # holds for the conversation is measured, not guessed.
                pool.note_session_usage(
                    estimate.session_key,
                    backend.id,
                    usage.prompt_tokens_total or prompt_tokens,
                    usage.cached_tokens,
                )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("model state observe failed for %s: %s", backend.id, exc)

    def success_from_result(
        self,
        *,
        backend: Backend,
        model: str,
        result: Any,
        latency_s: float,
        shard: ShardContext | None = None,
    ) -> None:
        """Non-streaming twin of :meth:`success` — tokens come from the
        response body's ``usage`` object instead of an SSE chunk."""
        prompt, completion = self._service._usage_from_response(result)
        self.observe_result(result)
        self.success(
            backend=backend,
            model=model,
            latency_s=latency_s,
            prompt_tokens=prompt,
            completion_tokens=completion,
            shard=shard,
        )

    def _served_model(self, backend: Backend, model: str) -> str:
        """The id the backend was asked for, after alias/pool resolution.

        What the engine (and the leaderboard) calls the model, as opposed to
        ``model``, the caller's requested name. Falls back to ``model`` on any
        resolver surprise: accounting must never fail a request.
        """
        exact = bool(getattr(self._plan, "exact_model_only", False))
        try:
            served = self._service.pool.resolver.upstream_model(
                model, backend, exact_model_only=exact
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("served-model lookup failed for %s: %s", backend.id, exc)
            return model
        return served or model

    def failure(self, *, backend: Backend, model: str, exc: Exception) -> None:
        """Failure accounting for one attempt, at most once per exception.

        This is the *only* caller of ``is_capacity_error`` in the agent:
        capacity rejections (busy model reload, rate limit, memory guard)
        exclude the backend for this request only, while hard errors
        count toward the offline trip (pool.py p:39-55, p:241-262).
        Classifying anywhere else is how the two halves drifted apart.
        """
        if self.already_recorded(exc):
            return
        self._recorded_failures.append(exc)
        status_code = getattr(exc, "status_code", None)
        too_large = is_too_large_error(str(exc))
        plan = self._plan
        if too_large and plan is not None:
            self._service.pool.note_too_large(
                backend,
                model,
                plan.estimate.prompt_tokens,
                exact_model_only=plan.exact_model_only,
            )
        self._service.pool.mark_failure(
            backend,
            # Too large is about the prompt, not the engine: never a strike.
            capacity=too_large or is_capacity_error(status_code, str(exc)),
            status_code=status_code,
            connect_error=is_connect_failure(exc),
        )
        REQUESTS_TOTAL.labels(
            backend=backend.base_url, model=model, status="error"
        ).inc()
        # Into the windowed ledger as well, which the dashboard and
        # /netllm/v1/telemetry read: until now a failure reached only the
        # Prometheus counter, so no per-model error rate was visible anywhere
        # but /metrics (review 2026-12-22, metrics Phase 0).
        self._service.telemetry.record_failure(
            backend_id=backend.id,
            model=model,
            served_model=self._served_model(backend, model),
            scenario=_plan_scenario(plan),
        )

    def already_recorded(self, exc: Exception) -> bool:
        return any(recorded is exc for recorded in self._recorded_failures)


class AccountingMixin:
    """The usage parsers and the recorder factory (composed into AgentService)."""

    @staticmethod
    def _usage_from_response(result: Any) -> tuple[int, int]:
        if not isinstance(result, dict):
            return 0, 0
        usage = result.get("usage")
        if not isinstance(usage, dict):
            return 0, 0
        prompt = _token_count(usage.get("prompt_tokens") or usage.get("input_tokens"))
        completion = _token_count(
            usage.get("completion_tokens") or usage.get("output_tokens")
        )
        return prompt, completion

    @staticmethod
    def _usage_from_sse_chunk(chunk: str) -> tuple[int, int]:
        """Token usage carried by one SSE chunk, if any.

        Understands both wire formats a streaming wrapper can see:
        Anthropic (message_start's message.usage / message_delta's usage,
        input_tokens/output_tokens) and OpenAI (the stream_options
        include_usage chunk, prompt_tokens/completion_tokens).
        """
        prompt = completion = 0
        for line in chunk.split("\n"):
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            usage = obj.get("usage")
            if not isinstance(usage, dict):
                message = obj.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
            if not isinstance(usage, dict):
                continue
            prompt = max(
                prompt,
                _token_count(usage.get("input_tokens") or usage.get("prompt_tokens")),
            )
            completion = max(
                completion,
                _token_count(
                    usage.get("output_tokens") or usage.get("completion_tokens")
                ),
            )
        return prompt, completion

    def new_attempt_recorder(self, plan: RequestPlan | None = None) -> AttemptRecorder:
        """One accounting ledger for one request.

        A factory rather than a direct ``AttemptRecorder(service)`` call so
        the engine never has to import back into this module (the
        ``service`` ⇄ ``engine`` cycle the dependency graph flags), and so a
        test can substitute a recorder wholesale. ``plan`` carries the
        request's ledger dimensions (source, policy, API surface).
        """
        return AttemptRecorder(self, plan)
