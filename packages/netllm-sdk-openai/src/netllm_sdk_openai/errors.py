"""Shared exceptions for the OpenAI SDK adapter package."""

from __future__ import annotations

from typing import Any


class OpenAIUpstreamError(Exception):
    """Normalized upstream failure."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        # The upstream's own ``error`` object, when it failed inside a 200
        # stream. Re-sent as is, so ``type`` and ``code`` reach the caller
        # (which may be another netllm agent classifying the failure).
        self.error_body = error_body
