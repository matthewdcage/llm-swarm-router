"""Exact per-request signals engines report in a response's ``usage``.

Some engines measure what the router otherwise has to guess from wall-clock
timing. oMLX, for example, reports per request (streaming final chunk with
``stream_options.include_usage``, and the non-streaming body)::

    "usage": {"prompt_tokens": 3326, "completion_tokens": 20,
              "prompt_tokens_details": {"cached_tokens": 3322},
              "completion_tokens_details": {"reasoning_tokens": 20},
              "model_load_duration": 7.43, "time_to_first_token": 0.21,
              "generation_tokens_per_second": 58.8, ...}

:func:`parse_usage_signals` reads those fields from either wire dialect into
a :class:`UsageSignals`. Every field is optional: an engine that reports none
of them yields an empty object, and the router falls back to its own timing.
Values are untrusted wire data, so anything negative, non-finite or absurd is
dropped rather than raised. Pure module: no I/O.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

__all__ = ["UsageSignals", "parse_usage_signals"]

# Durations past an hour or rates past a million tokens/s are unit mistakes
# or garbage, not measurements.
_MAX_SECONDS = 3600.0
_MAX_TPS = 1_000_000.0
# finish_reason / stop_reason values that mean "cut off by the token cap".
_TRUNCATED_REASONS = frozenset({"length", "max_tokens"})


@dataclass
class UsageSignals:
    """Engine-measured facts about one request; ``None`` = not reported."""

    # Seconds the engine spent loading the model for this request. Present
    # (even 0.0) means the engine states whether a load happened.
    load_s: float | None = None
    # Engine-measured time to first token, seconds, excluding model load
    # and network (live oMLX: 0.21 s warm, 6.67 s for a 9.7k-token prefill
    # right after an 8.36 s load).
    ttft_s: float | None = None
    prefill_tps: float | None = None
    # Per-request generation rate. Under contention this is still the
    # contended per-request rate, not the single-stream one.
    decode_tps: float | None = None
    # Prompt tokens served from the engine's prefix cache.
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None
    # Anthropic counts cached input apart from ``input_tokens``: the whole
    # prompt is input + cache_read + cache_creation. None for OpenAI usage,
    # where ``prompt_tokens`` already is the whole prompt.
    prompt_tokens_total: int | None = None
    # The reply stopped at the token cap (finish_reason "length" /
    # stop_reason "max_tokens").
    truncated: bool | None = None

    def merge(self, other: UsageSignals) -> None:
        """Keep every field ``other`` knows (later stream chunks win)."""
        for f in fields(self):
            value = getattr(other, f.name)
            if value is not None:
                setattr(self, f.name, value)

    def __bool__(self) -> bool:
        return any(getattr(self, f.name) is not None for f in fields(self))


def _num(value: Any, *, limit: float) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out) or out < 0 or out > limit:
        return None
    return out


def _int(value: Any) -> int | None:
    out = _num(value, limit=1e9)
    return int(out) if out is not None else None


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _details(usage: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = usage.get(key)
    return value if isinstance(value, Mapping) else {}


def parse_usage_signals(usage: Any, *, finish_reason: Any = None) -> UsageSignals:
    """Read the exact-signal fields from one ``usage`` object.

    Understands OpenAI's ``prompt_tokens_details`` / ``completion_tokens_details``,
    oMLX's top-level timing fields, and Anthropic's
    ``cache_read_input_tokens``. ``finish_reason`` (or Anthropic
    ``stop_reason``) lives outside ``usage``; callers pass it in.
    """
    out = UsageSignals()
    if isinstance(finish_reason, str) and finish_reason:
        out.truncated = finish_reason in _TRUNCATED_REASONS
    if not isinstance(usage, Mapping):
        return out
    prompt_details = _details(usage, "prompt_tokens_details")
    completion_details = _details(usage, "completion_tokens_details")

    out.load_s = _num(
        _first(usage, "model_load_duration", "load_duration"), limit=_MAX_SECONDS
    )
    out.ttft_s = _num(_first(usage, "time_to_first_token"), limit=_MAX_SECONDS)
    out.prefill_tps = _num(
        _first(usage, "prompt_tokens_per_second", "prompt_tps"), limit=_MAX_TPS
    )
    out.decode_tps = _num(
        _first(usage, "generation_tokens_per_second", "generation_tps"),
        limit=_MAX_TPS,
    )
    out.reasoning_tokens = _int(
        _first(completion_details, "reasoning_tokens")
        or _first(usage, "reasoning_tokens")
    )
    cached = _first(prompt_details, "cached_tokens")
    if cached is None:
        cached = _first(usage, "cached_tokens")
    anthropic_read = _first(usage, "cache_read_input_tokens")
    if cached is None and anthropic_read is not None:
        cached = anthropic_read
        input_tokens = _int(usage.get("input_tokens"))
        creation = _int(usage.get("cache_creation_input_tokens")) or 0
        read = _int(anthropic_read) or 0
        if input_tokens is not None:
            out.prompt_tokens_total = input_tokens + read + creation
    out.cached_tokens = _int(cached)
    # Zero rates mean "not measured" on engines that pre-fill the field.
    if out.prefill_tps == 0:
        out.prefill_tps = None
    if out.decode_tps == 0:
        out.decode_tps = None
    return out
