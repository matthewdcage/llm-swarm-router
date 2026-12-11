"""Windows: a power request (`PowerCreateRequest` + `PowerSetRequest`).

`PowerRequestSystemRequired` keeps the system out of idle sleep for as long
as the request is set. Unlike `SetThreadExecutionState` it is not tied to
the calling thread (the agent's event loop hops threads), and it shows up in
`powercfg /requests` under PROCESS or SERVICE with our reason string, so an
administrator can see exactly who is holding the machine up. The handle is
closed by the kernel when the process exits.

No elevation is needed, for an interactive process or the `NetllmAgent`
service.
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable
from typing import Any

from netllm_core.keep_awake.base import KeepAwakeError

POWER_REQUEST_CONTEXT_VERSION = 0
POWER_REQUEST_CONTEXT_SIMPLE_STRING = 0x1
POWER_REQUEST_SYSTEM_REQUIRED = 1
INVALID_HANDLE_VALUE = -1


class _Detailed(ctypes.Structure):
    _fields_ = [
        ("LocalizedReasonModule", ctypes.c_void_p),
        ("LocalizedReasonId", ctypes.c_uint32),
        ("ReasonStringCount", ctypes.c_uint32),
        ("ReasonStrings", ctypes.c_void_p),
    ]


class _Reason(ctypes.Union):
    _fields_ = [("Detailed", _Detailed), ("SimpleReasonString", ctypes.c_wchar_p)]


class REASON_CONTEXT(ctypes.Structure):  # noqa: N801 - Win32 name
    _fields_ = [
        ("Version", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
        ("Reason", _Reason),
    ]


class Kernel32Power:
    """The kernel32 calls, typed once. Swapped for a fake in tests."""

    def __init__(self, kernel32: Any = None) -> None:
        if kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        self._k = kernel32
        self._k.PowerCreateRequest.argtypes = [ctypes.POINTER(REASON_CONTEXT)]
        self._k.PowerCreateRequest.restype = ctypes.c_void_p
        self._k.PowerSetRequest.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._k.PowerSetRequest.restype = ctypes.c_int
        self._k.PowerClearRequest.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._k.PowerClearRequest.restype = ctypes.c_int
        self._k.CloseHandle.argtypes = [ctypes.c_void_p]
        self._k.CloseHandle.restype = ctypes.c_int

    @staticmethod
    def last_error() -> int:
        getter = getattr(ctypes, "get_last_error", None)
        return int(getter()) if getter else 0

    def create(self, why: str) -> tuple[int, Any]:
        reason = ctypes.create_unicode_buffer(why)
        ctx = REASON_CONTEXT()
        ctx.Version = POWER_REQUEST_CONTEXT_VERSION
        ctx.Flags = POWER_REQUEST_CONTEXT_SIMPLE_STRING
        ctx.Reason.SimpleReasonString = ctypes.cast(reason, ctypes.c_wchar_p)
        handle = self._k.PowerCreateRequest(ctypes.byref(ctx))
        if not handle or handle == ctypes.c_void_p(INVALID_HANDLE_VALUE).value:
            raise OSError(self.last_error(), "PowerCreateRequest failed")
        return int(handle), reason

    def set_system_required(self, handle: int) -> None:
        if not self._k.PowerSetRequest(handle, POWER_REQUEST_SYSTEM_REQUIRED):
            raise OSError(self.last_error(), "PowerSetRequest failed")

    def clear_and_close(self, handle: int) -> None:
        self._k.PowerClearRequest(handle, POWER_REQUEST_SYSTEM_REQUIRED)
        self._k.CloseHandle(handle)

    def close(self, handle: int) -> None:
        self._k.CloseHandle(handle)


class WindowsPowerRequestBackend:
    name = "windows-power-request"

    def __init__(self, api_factory: Callable[[], Any] = Kernel32Power) -> None:
        self._api_factory = api_factory
        self._api: Any = None
        self._handle: int | None = None
        # Keeps the reason buffer alive while Windows holds a pointer to it.
        self._reason: Any = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self, why: str) -> None:
        if self._handle is not None:
            return
        try:
            if self._api is None:
                self._api = self._api_factory()
        except (OSError, AttributeError) as exc:
            raise KeepAwakeError(
                "unsupported", f"kernel32 power requests are unavailable ({exc})"
            ) from exc
        try:
            handle, reason = self._api.create(why)
        except OSError as exc:
            code = "denied" if getattr(exc, "errno", 0) == 5 else "api_error"
            raise KeepAwakeError(code, f"PowerCreateRequest failed ({exc})") from exc
        try:
            self._api.set_system_required(handle)
        except OSError as exc:
            self._api.close(handle)
            code = "denied" if getattr(exc, "errno", 0) == 5 else "api_error"
            raise KeepAwakeError(code, f"PowerSetRequest failed ({exc})") from exc
        self._handle, self._reason = handle, reason

    def release(self) -> None:
        handle, self._handle = self._handle, None
        self._reason = None
        if handle is not None:
            try:
                self._api.clear_and_close(handle)
            except Exception:
                pass

    def holder(self) -> str:
        if self._handle is None:
            return ""
        return "this agent (power request SYSTEM_REQUIRED; see powercfg /requests)"


def windows_limits(*, on_ac: bool | None) -> list[str]:
    notes = [
        "Closing the lid or pressing the power button still does what the "
        "Windows power plan says; set the lid action to 'Do nothing' to serve "
        "with the lid shut.",
    ]
    if on_ac is False:
        notes.append(
            "On battery: Modern Standby laptops may still enter standby when the "
            "screen turns off, and Windows always sleeps or hibernates at critical "
            "battery."
        )
    return notes


def is_windows() -> bool:
    return sys.platform == "win32"
