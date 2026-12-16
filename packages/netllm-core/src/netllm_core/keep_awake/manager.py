"""When to hold the machine awake, and what to report about it.

The policy is one function of two inputs:

========================  ==========================================
``agent.keep_awake``      wanted
========================  ==========================================
``off``                   never
``while_serving``         while at least one local backend is running
``always``                for as long as the agent runs
========================  ==========================================

"Serving" deliberately means *this machine can answer a model request*
(a local engine is up), not "a request is in flight": a peer that sleeps
between requests is exactly the failure this exists to stop. With no local
engine up there is nothing to serve, so the machine is allowed to sleep, and
the hold comes back within one health pass of an engine starting.

The manager never raises into the agent. A backend failure becomes
`error_code` + `reason` in the snapshot, and a refused hold is retried at
most once per :data:`RETRY_AFTER_S` rather than on every health pass.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from netllm_core.keep_awake.base import (
    DELEGATE_ENV,
    KEEP_AWAKE_MODES,
    KEEP_AWAKE_WHY,
    KeepAwakeError,
    PowerBackend,
)

logger = logging.getLogger(__name__)

#: Seconds between attempts after a refused hold (polkit, missing logind).
RETRY_AFTER_S = 60.0
#: How long OS limit notes and a delegate's assertion check stay cached.
LIMITS_TTL_S = 30.0


def wanted_for(mode: str, serving: bool) -> bool:
    return mode == "always" or (mode == "while_serving" and serving)


def platform_key(platform: str | None = None) -> str:
    plat = platform or sys.platform
    if plat == "darwin":
        return "macos"
    if plat.startswith("linux"):
        return "linux"
    if plat == "win32":
        return "windows"
    return plat


def default_backend(
    platform: str | None = None,
    env: dict[str, str] | None = None,
    run: Callable[[list[str]], str | None] | None = None,
) -> PowerBackend | None:
    """The backend for this OS, or None when there is none."""
    env = dict(os.environ) if env is None else env
    key = platform_key(platform)
    if key == "macos":
        from netllm_core.keep_awake import macos

        if env.get(DELEGATE_ENV) == "macos-app":
            return macos.MacAppDelegateBackend(run or _run)
        return macos.MacIOKitBackend()
    if key == "linux":
        from netllm_core.keep_awake.linux import LinuxBackend

        return LinuxBackend()
    if key == "windows":
        from netllm_core.keep_awake.windows import WindowsPowerRequestBackend

        return WindowsPowerRequestBackend()
    return None


def _run(cmd: list[str]) -> str | None:
    from netllm_core.machine_profile import _run as profile_run

    return profile_run(cmd)


def os_limits(
    platform: str | None = None,
    *,
    run: Callable[[list[str]], str | None] | None = None,
    on_ac: Callable[[], bool | None] | None = None,
    listdir: Callable[[str], list[str]] = os.listdir,
) -> list[str]:
    """What this OS still does while the hold is taken, as sentences."""
    run = run or _run
    key = platform_key(platform)
    try:
        if on_ac is None:
            from netllm_core.machine_profile import on_ac_power

            system = {"macos": "Darwin", "linux": "Linux", "windows": "Windows"}.get(
                key
            )
            ac = on_ac_power(system, run=run) if system else None
        else:
            ac = on_ac()
        if key == "macos":
            from netllm_core.keep_awake.macos import macos_limits

            return macos_limits(on_ac=ac, run=run)
        if key == "linux":
            from netllm_core.keep_awake.linux import linux_limits

            return linux_limits(on_ac=ac, listdir=listdir)
        if key == "windows":
            from netllm_core.keep_awake.windows import windows_limits

            return windows_limits(on_ac=ac)
    except Exception as exc:  # limits are advisory; never fail status
        logger.debug("keep-awake limit probe failed: %s", exc)
    return []


class KeepAwakeManager:
    """Owns at most one backend hold for the lifetime of an agent."""

    def __init__(
        self,
        mode: str = "off",
        *,
        backend_factory: Callable[[], PowerBackend | None] = default_backend,
        limits_probe: Callable[[], list[str]] = os_limits,
        clock: Callable[[], float] = time.time,
        platform: str | None = None,
    ) -> None:
        self._mode = mode if mode in KEEP_AWAKE_MODES else "off"
        self._backend_factory = backend_factory
        self._backend: PowerBackend | None = None
        self._backend_resolved = False
        self._limits_probe = limits_probe
        self._clock = clock
        self._platform = platform_key(platform)
        self._serving = False
        self._since: float | None = None
        self._error_code = ""
        self._reason = ""
        self._next_attempt = 0.0
        self._limits: list[str] = []
        self._limits_at = float("-inf")
        self._closed = False
        self._lock = threading.Lock()

    # -- inputs ---------------------------------------------------------------

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        """Hot-apply a config change; retries a refused hold immediately."""
        if mode not in KEEP_AWAKE_MODES:
            mode = "off"
        with self._lock:
            if mode != self._mode:
                self._mode = mode
                self._next_attempt = 0.0
            self._reconcile_locked()

    def update(self, *, serving: bool) -> None:
        """Called on every background health pass (off the event loop).

        Also the only place OS limit notes are re-probed, so a status read
        never shells out to `pmset`/`ioreg`.
        """
        with self._lock:
            self._serving = serving
            self._reconcile_locked()
        self.refresh_limits()

    def refresh_limits(self, *, force: bool = False) -> list[str]:
        now = self._clock()
        if self._mode == "off":
            self._limits, self._limits_at = [], float("-inf")
            return []
        if force or now - self._limits_at >= LIMITS_TTL_S:
            try:
                limits = list(self._limits_probe())
            except Exception:
                limits = []
            self._limits, self._limits_at = limits, now
        return list(self._limits)

    def close(self) -> None:
        """Release on agent shutdown. Safe to call twice."""
        with self._lock:
            self._closed = True
            self._release_locked()

    # -- policy ---------------------------------------------------------------

    def _resolve_backend(self) -> PowerBackend | None:
        if not self._backend_resolved:
            self._backend_resolved = True
            try:
                self._backend = self._backend_factory()
            except Exception as exc:
                logger.warning("keep-awake backend unavailable: %s", exc)
                self._backend = None
        return self._backend

    def _reconcile_locked(self) -> None:
        if self._closed:
            return
        wanted = wanted_for(self._mode, self._serving)
        if not wanted:
            self._release_locked()
            self._error_code = ""
            self._reason = (
                "keep_awake is off"
                if self._mode == "off"
                else "no local backend is online, so nothing is being served"
            )
            return
        backend = self._resolve_backend()
        if backend is None:
            self._error_code = "unsupported"
            self._reason = f"keep-awake is not supported on {self._platform}"
            return
        refresh = getattr(backend, "refresh", None)
        if backend.held:
            if callable(refresh) and self._clock() >= self._next_attempt:
                # Delegated hold: re-check that the app still has it.
                refresh()
                self._next_attempt = self._clock() + LIMITS_TTL_S
                if not backend.held:
                    self._since = None
                    self._next_attempt = 0.0
            if backend.held:
                return
        now = self._clock()
        if now < self._next_attempt:
            return
        try:
            backend.acquire(KEEP_AWAKE_WHY)
        except KeepAwakeError as exc:
            retry = 5.0 if exc.code == "delegate_missing" else RETRY_AFTER_S
            if exc.code != self._error_code or exc.reason != self._reason:
                log = logger.info if exc.code == "delegate_missing" else logger.warning
                log("keep-awake: could not hold (%s): %s", exc.code, exc.reason)
            self._error_code, self._reason = exc.code, exc.reason
            self._next_attempt = now + retry
            return
        except Exception as exc:  # backend bug: report, never crash the agent
            self._error_code, self._reason = "api_error", str(exc)
            self._next_attempt = now + RETRY_AFTER_S
            logger.warning("keep-awake: unexpected backend error: %s", exc)
            return
        self._since = now
        self._error_code = ""
        self._reason = ""
        self._next_attempt = now + LIMITS_TTL_S
        logger.info("keep-awake: holding (%s)", backend.holder() or backend.name)

    def _release_locked(self) -> None:
        backend = self._backend
        if backend is not None and backend.held:
            backend.release()
            logger.info("keep-awake: released")
        elif backend is not None:
            backend.release()
        self._since = None

    # -- output ---------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """The `keep_awake` block of `/netllm/v1/status` (also the heartbeat)."""
        with self._lock:
            backend = self._backend
            held = bool(backend is not None and backend.held)
            wanted = (not self._closed) and wanted_for(self._mode, self._serving)
            payload: dict[str, Any] = {
                "mode": self._mode,
                "wanted": wanted,
                "held": held,
                "serving": self._serving,
                "platform": self._platform,
                "backend": backend.name if backend is not None else "",
                "holder": backend.holder() if held and backend is not None else "",
                "since": self._since if held else None,
                "error_code": "" if held else self._error_code,
                "reason": "" if held else self._reason,
            }
            # Notes only matter when someone asked to stay awake; filled by
            # update()/refresh_limits(), never probed here.
            payload["limits"] = list(self._limits) if self._mode != "off" else []
        return payload
