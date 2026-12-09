"""Session key for prompt-cache stickiness (state-aware routing item 3).

Engines with a prompt cache (oMLX, llama.cpp, vLLM prefix caching) answer
turn N+1 of a conversation far faster on the node that served turn N — only
the new tokens need prefill. Routing every turn by load alone throws that
away. This module derives a stable per-conversation key; the pool's scorer
places the key with rendezvous hashing and discounts the cached prefix on
the sticky node.

Key resolution, first match wins:

1. ``x-netllm-session`` header (explicit; also what a gateway forwards on
   an agent hop, so the terminating peer sticks among its own engines);
2. caller identity (Anthropic ``metadata.user_id`` / OpenAI ``user``) plus
   the conversation's first user message — one user, many conversations,
   many keys;
3. derived: ``sha256(model ‖ system ‖ first user message[:4 KiB])`` — the
   opening of a conversation is stable while turns append to it.

Only chat-capable surfaces with at least one message get a key; embeddings
never do.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

__all__ = ["SESSION_KEY_MAX_LEN", "session_affinity"]

SESSION_KEY_MAX_LEN = 128
_PREFIX_CHARS = 4096
_CHARS_PER_TOKEN = 4


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                parts.append(_text(item))
        return "\n".join(parts)
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return ""


def _messages(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = payload.get("messages")
    if raw is None:
        raw = payload.get("input")  # Responses API
    if isinstance(raw, str):
        return [{"role": "user", "content": raw}] if raw else []
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, Mapping)]


def session_affinity(
    payload: Mapping[str, Any] | None,
    headers: Mapping[str, str] | None,
    model: str,
) -> tuple[str, int]:
    """Return ``(session_key, cached_prefix_tokens)``; ``("", 0)`` = none.

    ``cached_prefix_tokens`` estimates what the sticky node already holds:
    everything except the last message (≈ 4 chars/token).
    """
    if not isinstance(payload, Mapping):
        return "", 0
    msgs = _messages(payload)
    if not msgs:
        return "", 0
    # Top-level system (Anthropic ``system`` / Responses ``instructions``);
    # OpenAI puts it in ``messages`` with role "system".
    top_system = _text(payload.get("system")) or _text(payload.get("instructions"))
    system = top_system or next(
        (_text(m.get("content")) for m in msgs if m.get("role") == "system"), ""
    )
    turns = [m for m in msgs if m.get("role") != "system"]
    cached = 0
    if len(turns) > 1:
        # Turn N+1: the engine still holds turn N's whole prompt — every
        # message before the newest one, plus the system prompt.
        prefix_chars = sum(len(_text(m.get("content"))) for m in msgs[:-1])
        cached = (prefix_chars + len(top_system)) // _CHARS_PER_TOKEN

    explicit = (headers or {}).get("x-netllm-session", "")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()[:SESSION_KEY_MAX_LEN], cached

    first_user = next(
        (_text(m.get("content")) for m in msgs if m.get("role") == "user"), ""
    )[:_PREFIX_CHARS]
    metadata = payload.get("metadata")
    user_id = ""
    if isinstance(metadata, Mapping) and isinstance(metadata.get("user_id"), str):
        user_id = metadata["user_id"]
    elif isinstance(payload.get("user"), str):
        user_id = payload["user"]
    if user_id:
        blob = f"user\x00{model}\x00{user_id}\x00{first_user}"
    else:
        blob = f"derived\x00{model}\x00{system[:_PREFIX_CHARS]}\x00{first_user}"
    return hashlib.sha256(blob.encode()).hexdigest()[:32], cached
