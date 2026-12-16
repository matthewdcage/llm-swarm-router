"""Shared vocabulary for the keep-awake backends.

A *backend* takes and drops one OS-level "do not idle-sleep" hold. It knows
nothing about config or serving state: :mod:`netllm_core.keep_awake.manager`
decides *when*, the backend only does *how* on one OS.

Every backend is constructed with its OS entry points injected (a ctypes
library, a subprocess runner, a socket factory) so the unit tests drive the
real decision code on any CI runner with the OS calls mocked.
"""

from __future__ import annotations

from typing import Literal, Protocol

#: `agent.keep_awake` values. Also the order a UI lists them in.
KeepAwakeMode = Literal["off", "while_serving", "always"]
KEEP_AWAKE_MODES: tuple[str, ...] = ("off", "while_serving", "always")

#: The human reason every OS shows next to the hold (`pmset -g assertions`,
#: `systemd-inhibit --list`, `powercfg /requests`).
KEEP_AWAKE_WHY = "Serving LAN inference requests"

#: The exact IOPMAssertion name. The macOS app creates its assertions with
#: this name, and the agent finds them by it in `pmset -g assertions` when it
#: has delegated the hold to the app — so it is a cross-language contract:
#: `apps/netllm-mac/Sources/Server/KeepAwake.swift` carries the same literal
#: and `tests/test_keep_awake.py` pins both.
MACOS_ASSERTION_NAME = "netllm keep-awake: serving LAN inference requests"

#: Set by the macOS app on the agent it launches. The app holds the
#: assertion itself (it outlives agent restarts and is named after the app
#: in Activity Monitor and `pmset`); the agent must not take a second one.
DELEGATE_ENV = "NETLLM_KEEP_AWAKE_DELEGATE"

#: Closed set of `error_code` values a status payload can carry.
#:   unsupported    — no backend for this OS
#:   no_service     — the OS service is absent (no logind / no system bus)
#:   denied         — the OS refused (polkit, sandbox, access denied)
#:   api_error      — the call failed for another reason; `reason` has it
#:   delegate_missing — macOS app said it would hold it but no assertion seen
ERROR_CODES = ("unsupported", "no_service", "denied", "api_error", "delegate_missing")


class KeepAwakeError(Exception):
    """A backend could not take the hold. `code` is one of ERROR_CODES."""

    def __init__(self, code: str, reason: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown keep-awake error code {code!r}")
        self.code = code
        self.reason = reason
        super().__init__(reason)


class PowerBackend(Protocol):
    """One OS mechanism. `acquire` is idempotent; `release` never raises."""

    #: Stable id surfaced as `keep_awake.backend` (e.g. "logind").
    name: str

    @property
    def held(self) -> bool: ...

    def acquire(self, why: str) -> None:
        """Take the hold or raise :class:`KeepAwakeError`."""

    def release(self) -> None:
        """Drop the hold if taken. Must not raise."""

    def holder(self) -> str:
        """Who holds it, in words (e.g. "logind inhibitor fd 7")."""
