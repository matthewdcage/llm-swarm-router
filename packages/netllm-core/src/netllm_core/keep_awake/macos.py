"""macOS: IOKit power assertions, or delegation to the menubar app.

Standalone agents (`netllm serve`, Homebrew `brew services`) create the
assertions themselves through IOKit via ctypes:

* `PreventUserIdleSystemSleep` — stops idle sleep on battery and AC.
* `PreventSystemSleep` — also keeps the Mac up when the display sleeps; macOS
  honours it on AC power only and ignores it on battery.

Neither needs admin rights or any consent prompt. IOKit drops a process's
assertions when it exits, so a crashed agent cannot pin the Mac awake.

When the macOS app launched the agent it sets ``NETLLM_KEEP_AWAKE_DELEGATE``
and holds the same two assertions from the app process (named
:data:`MACOS_ASSERTION_NAME`). The agent then only *verifies* them, reading
`pmset -g assertions`, so `/netllm/v1/status` reports what macOS actually
has rather than what the app intended.
"""

from __future__ import annotations

import ctypes
import re
from collections.abc import Callable
from typing import Any

from netllm_core.keep_awake.base import MACOS_ASSERTION_NAME, KeepAwakeError

IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
CF_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
K_CF_STRING_ENCODING_UTF8 = 0x08000100
K_IOPM_ASSERTION_LEVEL_ON = 255
K_IORETURN_SUCCESS = 0

ASSERTION_TYPES = ("PreventUserIdleSystemSleep", "PreventSystemSleep")


class IOKitAPI:
    """The four C calls we need, typed once. Swapped for a fake in tests."""

    def __init__(self, loader: Callable[[str], Any] = ctypes.cdll.LoadLibrary) -> None:
        self._iokit = loader(IOKIT_PATH)
        self._cf = loader(CF_PATH)
        self._cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self._cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        self._cf.CFRelease.argtypes = [ctypes.c_void_p]
        self._cf.CFRelease.restype = None
        self._iokit.IOPMAssertionCreateWithName.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self._iokit.IOPMAssertionCreateWithName.restype = ctypes.c_int
        self._iokit.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
        self._iokit.IOPMAssertionRelease.restype = ctypes.c_int

    def _cfstr(self, text: str) -> int:
        ref = self._cf.CFStringCreateWithCString(
            None, text.encode(), K_CF_STRING_ENCODING_UTF8
        )
        if not ref:
            raise OSError("CFStringCreateWithCString returned NULL")
        return ref

    def create(self, assertion_type: str, name: str) -> int:
        kind = self._cfstr(assertion_type)
        label = self._cfstr(name)
        try:
            aid = ctypes.c_uint32(0)
            rc = self._iokit.IOPMAssertionCreateWithName(
                kind, K_IOPM_ASSERTION_LEVEL_ON, label, ctypes.byref(aid)
            )
        finally:
            self._cf.CFRelease(kind)
            self._cf.CFRelease(label)
        if rc != K_IORETURN_SUCCESS:
            raise OSError(f"IOPMAssertionCreateWithName({assertion_type}) = {rc:#x}")
        return int(aid.value)

    def release(self, assertion_id: int) -> None:
        self._iokit.IOPMAssertionRelease(assertion_id)


class MacIOKitBackend:
    name = "iokit"

    def __init__(self, api_factory: Callable[[], Any] = IOKitAPI) -> None:
        self._api_factory = api_factory
        self._api: Any = None
        self._ids: dict[str, int] = {}

    @property
    def held(self) -> bool:
        return bool(self._ids)

    def acquire(self, why: str) -> None:
        if self._ids:
            return
        try:
            if self._api is None:
                self._api = self._api_factory()
        except OSError as exc:
            raise KeepAwakeError(
                "unsupported", f"IOKit is not loadable ({exc})"
            ) from exc
        taken: dict[str, int] = {}
        try:
            for kind in ASSERTION_TYPES:
                taken[kind] = self._api.create(kind, MACOS_ASSERTION_NAME)
        except OSError as exc:
            for aid in taken.values():
                self._api.release(aid)
            raise KeepAwakeError("api_error", str(exc)) from exc
        self._ids = taken

    def release(self) -> None:
        ids, self._ids = self._ids, {}
        for aid in ids.values():
            try:
                self._api.release(aid)
            except Exception:
                pass

    def holder(self) -> str:
        if not self._ids:
            return ""
        kinds = ", ".join(self._ids)
        return f"this agent (IOPMAssertion {kinds})"


# --- delegation to the macOS app ---------------------------------------------

# `pmset -g assertions` per-process line, e.g.
#   pid 812(llm-swarm-router): [0x…] 00:03:10 PreventSystemSleep named: "…"
_ASSERTION_LINE = re.compile(
    r"pid\s+(?P<pid>\d+)\((?P<proc>[^)]*)\):"
    r".*?\b(?P<kind>Prevent\w+)\s+named:\s+\"(?P<name>[^\"]*)\""
)


def find_named_assertions(
    pmset_output: str, name: str = MACOS_ASSERTION_NAME
) -> list[dict[str, Any]]:
    """Rows of `pmset -g assertions` whose assertion has our name."""
    rows: list[dict[str, Any]] = []
    for line in pmset_output.splitlines():
        m = _ASSERTION_LINE.search(line)
        if m and m.group("name") == name:
            rows.append(
                {
                    "pid": int(m.group("pid")),
                    "process": m.group("proc"),
                    "type": m.group("kind"),
                }
            )
    return rows


class MacAppDelegateBackend:
    """The macOS app holds the assertion; we only confirm it exists."""

    name = "macos-app"

    def __init__(self, run: Callable[[list[str]], str | None]) -> None:
        self._run = run
        self._wanted = False
        self._rows: list[dict[str, Any]] = []

    @property
    def held(self) -> bool:
        return self._wanted and bool(self._rows)

    def refresh(self) -> None:
        out = self._run(["pmset", "-g", "assertions"]) or ""
        self._rows = find_named_assertions(out)

    def acquire(self, why: str) -> None:
        self._wanted = True
        self.refresh()
        if not self._rows:
            raise KeepAwakeError(
                "delegate_missing",
                "Waiting for the llm-swarm-router app to take the power "
                "assertion (it polls the agent every few seconds).",
            )

    def release(self) -> None:
        self._wanted = False
        self._rows = []

    def holder(self) -> str:
        if not self._rows:
            return ""
        row = self._rows[0]
        kinds = ", ".join(sorted({r["type"] for r in self._rows}))
        return f"{row['process']} app (pid {row['pid']}, {kinds})"


# --- what macOS still does despite the assertion --------------------------------


def parse_pmset_settings(text: str) -> dict[str, str]:
    """`pmset -g` → {setting: value} for the active profile."""
    settings: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and not line.startswith(
            ("System-wide", "Currently in use", "Active Profiles")
        ):
            settings[parts[0]] = parts[1]
    return settings


def macos_limits(
    *,
    on_ac: bool | None,
    run: Callable[[list[str]], str | None],
) -> list[str]:
    notes: list[str] = []
    clamshell = run(["ioreg", "-r", "-k", "AppleClamshellCausesSleep", "-d", "1"]) or ""
    if re.search(r'"AppleClamshellCausesSleep"\s*=\s*Yes', clamshell):
        notes.append(
            "Closing the lid will sleep this Mac: macOS does not let any app "
            "prevent lid-closed sleep unless an external display, keyboard or "
            "mouse, and power are connected (clamshell mode)."
        )
    if on_ac is False:
        notes.append(
            "On battery: only idle sleep is prevented (macOS ignores "
            "PreventSystemSleep on battery), and the Mac still sleeps at low battery."
        )
    pm = parse_pmset_settings(run(["pmset", "-g"]) or "")
    if pm.get("lowpowermode") == "1":
        notes.append(
            "Low Power Mode is on: the Mac stays awake but runs slower, which "
            "lowers serving throughput."
        )
    if pm.get("SleepDisabled") == "1":
        notes.append(
            "pmset disablesleep is on: this Mac never sleeps, even with the lid "
            "closed, whatever netllm does (set outside netllm with sudo pmset)."
        )
    return notes
