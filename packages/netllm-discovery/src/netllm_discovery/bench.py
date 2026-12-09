"""Baseline benchmark of one local engine + model (state-aware routing 1b).

Talks straight to the engine's OpenAI-compatible ``/v1/chat/completions``
with ``stream=True`` — never through the routing pool, so a benchmark can
never land on a peer. Deterministic filler prompt, ``temperature=0``.
Engine-reported ``usage`` gives token counts when present; otherwise
content-bearing chunks are counted (≈ one token each).

The caller (the agent) decides *whether* to run: this module never checks
residency, idleness or power, it only measures.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
from netllm_core.model_profile import BenchRun

__all__ = ["BenchError", "filler_prompt", "run_stream_bench"]

_FILLER_WORDS = (
    "the river carried small stones past the old mill while birds watched "
    "from the reeds and a farmer counted sheep near the stone wall"
).split()


class BenchError(RuntimeError):
    """The engine refused or returned nothing measurable."""


def filler_prompt(target_tokens: int) -> str:
    """Deterministic text of roughly ``target_tokens`` tokens.

    Common short English words tokenize at about one token each on every
    tokenizer in use; the engine's own ``usage.prompt_tokens`` (when
    reported) replaces this estimate in the result anyway.
    """
    n = max(8, int(target_tokens))
    words = (_FILLER_WORDS * (n // len(_FILLER_WORDS) + 1))[:n]
    return " ".join(words)


def _chunk_has_content(obj: dict[str, Any]) -> bool:
    for choice in obj.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            continue
        for key in ("content", "reasoning_content", "reasoning", "text"):
            if delta.get(key):
                return True
    return False


async def run_stream_bench(
    base_url: str,
    model: str,
    client: httpx.AsyncClient,
    *,
    prompt_tokens: int,
    max_tokens: int,
    api_key: str = "",
    timeout_s: float = 300.0,
) -> BenchRun:
    url = base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": filler_prompt(prompt_tokens)
                + "\n\nContinue the story in plain prose.",
            }
        ],
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    t0 = time.monotonic()
    ttft: float | None = None
    chunks = 0
    usage: dict[str, Any] = {}
    try:
        async with client.stream(
            "POST", url, json=body, headers=headers, timeout=timeout_s
        ) as resp:
            if resp.status_code != 200:
                text = (await resp.aread()).decode(errors="replace")[:200]
                raise BenchError(f"HTTP {resp.status_code}: {text}")
            async for line in resp.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if isinstance(obj.get("usage"), dict):
                    usage = obj["usage"]
                if _chunk_has_content(obj):
                    chunks += 1
                    if ttft is None:
                        ttft = time.monotonic() - t0
    except httpx.HTTPError as exc:
        raise BenchError(str(exc)) from exc
    total = time.monotonic() - t0
    if ttft is None:
        raise BenchError("stream produced no content")

    def _usage_int(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and value > 0 else 0

    return BenchRun(
        prompt_tokens=_usage_int("prompt_tokens") or prompt_tokens,
        completion_tokens=_usage_int("completion_tokens") or chunks,
        ttft_s=ttft,
        total_s=total,
    )
