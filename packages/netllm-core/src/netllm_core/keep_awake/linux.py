"""Linux: a systemd-logind inhibitor lock ("sleep:idle", mode "block").

Primary path is `org.freedesktop.login1.Manager.Inhibit` over the system bus
(:mod:`.dbus_min`); the lock is the returned fd and dies with this process,
so a crashed agent can never leave the machine pinned awake. The fallback is
`systemd-inhibit`, wrapping `tail --pid=<agent pid>` so the lock still ends
when the agent does.

Who may take it is polkit's call (`org.freedesktop.login1.inhibit-block-sleep`
/ `inhibit-block-idle`). Stock policy allows it for a user with an active or
inactive local session, which covers `systemctl --user` services of a
logged-in user; a lingering user with *no* session at all, or a site policy,
can be refused. That refusal is reported as `denied` with the bus's own
words, never retried in a tight loop.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable
from typing import Any

from netllm_core.keep_awake.base import KeepAwakeError
from netllm_core.keep_awake.dbus_min import Connection, DBusError

LOGIND_DEST = "org.freedesktop.login1"
LOGIND_PATH = "/org/freedesktop/login1"
LOGIND_IFACE = "org.freedesktop.login1.Manager"
WHAT = "sleep:idle"
WHO = "netllm"
MODE = "block"

_DENIED_ERRORS = {
    "org.freedesktop.DBus.Error.AccessDenied",
    "org.freedesktop.DBus.Error.InteractiveAuthorizationRequired",
    "org.freedesktop.DBus.Error.AuthFailed",
}
_NO_SERVICE_ERRORS = {
    "org.freedesktop.DBus.Error.ServiceUnknown",
    "org.freedesktop.DBus.Error.NameHasNoOwner",
    "org.freedesktop.DBus.Error.UnknownObject",
    "org.freedesktop.DBus.Error.UnknownMethod",
    "org.freedesktop.DBus.Error.BadAddress",
}


def classify_dbus_error(exc: DBusError) -> KeepAwakeError:
    words = exc.message or exc.name
    if exc.name in _DENIED_ERRORS:
        return KeepAwakeError(
            "denied",
            f"polkit refused the logind inhibitor lock ({words}). "
            "A user service needs a local login session, or a polkit rule "
            "granting org.freedesktop.login1.inhibit-block-sleep.",
        )
    if exc.name in _NO_SERVICE_ERRORS:
        return KeepAwakeError(
            "no_service", f"systemd-logind is not available on the system bus ({words})"
        )
    return KeepAwakeError("api_error", f"logind Inhibit failed: {exc}")


class LogindBackend:
    """Inhibitor lock via D-Bus. `connect` is injectable for tests."""

    name = "logind"

    def __init__(
        self,
        connect: Callable[[], Any] = Connection.system,
        close_fd: Callable[[int], None] = os.close,
    ) -> None:
        self._connect = connect
        self._close_fd = close_fd
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, why: str) -> None:
        if self._fd is not None:
            return
        try:
            conn = self._connect()
        except DBusError as exc:
            raise classify_dbus_error(exc) from exc
        except OSError as exc:
            raise KeepAwakeError(
                "no_service", f"cannot reach the D-Bus system bus ({exc})"
            ) from exc
        try:
            reply = conn.call(
                destination=LOGIND_DEST,
                path=LOGIND_PATH,
                interface=LOGIND_IFACE,
                member="Inhibit",
                signature="ssss",
                body=(WHAT, WHO, why, MODE),
            )
        except DBusError as exc:
            raise classify_dbus_error(exc) from exc
        except OSError as exc:
            raise KeepAwakeError("api_error", f"logind Inhibit failed ({exc})") from exc
        finally:
            # The lock is the fd, not the connection: closing the bus
            # connection here is what the logind docs prescribe.
            conn.close()
        if not reply.fds:
            raise KeepAwakeError(
                "api_error", "logind replied to Inhibit without a file descriptor"
            )
        self._fd = reply.fds[0]
        for extra in reply.fds[1:]:
            self._close_fd(extra)

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                self._close_fd(fd)
            except OSError:
                pass

    def holder(self) -> str:
        return f"logind inhibitor ({WHAT}, {MODE}) fd {self._fd}" if self._fd else ""


class SystemdInhibitBackend:
    """`systemd-inhibit … tail --pid=<agent>`: same lock, via the CLI.

    Used when the bus path fails for a reason other than a polkit refusal
    (a refusal would refuse the CLI too, so falling back would only hide it).
    """

    name = "systemd-inhibit"

    def __init__(
        self,
        which: Callable[[str], str | None] = shutil.which,
        popen: Callable[..., Any] = subprocess.Popen,
        pid: Callable[[], int] = os.getpid,
        settle_s: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._which = which
        self._popen = popen
        self._pid = pid
        self._settle_s = settle_s
        self._sleep = sleep
        self._proc: Any = None

    @property
    def held(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def acquire(self, why: str) -> None:
        if self.held:
            return
        exe = self._which("systemd-inhibit")
        if not exe:
            raise KeepAwakeError("no_service", "systemd-inhibit is not installed")
        tail = self._which("tail") or "tail"
        argv = [
            exe,
            f"--what={WHAT}",
            f"--who={WHO}",
            f"--why={why}",
            f"--mode={MODE}",
            "--no-ask-password",
            tail,
            f"--pid={self._pid()}",
            "-f",
            "/dev/null",
        ]
        proc = self._popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._sleep(self._settle_s)
        if proc.poll() is not None:
            err = ""
            try:
                err = (proc.stderr.read() if proc.stderr else "").strip()
            except (OSError, ValueError):
                err = ""
            low = err.lower()
            if "access denied" in low or "authentication" in low or "polkit" in low:
                raise KeepAwakeError(
                    "denied",
                    f"polkit refused systemd-inhibit ({err or 'access denied'})",
                )
            raise KeepAwakeError(
                "api_error",
                f"systemd-inhibit exited with {proc.returncode}: {err or 'no output'}",
            )
        self._proc = proc

    def release(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def holder(self) -> str:
        if not self.held:
            return ""
        return f"systemd-inhibit pid {self._proc.pid} ({WHAT}, {MODE})"


class LinuxBackend:
    """logind over D-Bus, falling back to `systemd-inhibit` on non-policy errors."""

    def __init__(
        self,
        primary: LogindBackend | None = None,
        fallback: SystemdInhibitBackend | None = None,
    ) -> None:
        self.primary = primary or LogindBackend()
        self.fallback = fallback or SystemdInhibitBackend()
        self._active: LogindBackend | SystemdInhibitBackend | None = None

    @property
    def name(self) -> str:
        return (self._active or self.primary).name

    @property
    def held(self) -> bool:
        return self._active is not None and self._active.held

    def acquire(self, why: str) -> None:
        if self.held:
            return
        try:
            self.primary.acquire(why)
            self._active = self.primary
            return
        except KeepAwakeError as exc:
            if exc.code == "denied":
                raise
            primary_error = exc
        try:
            self.fallback.acquire(why)
        except KeepAwakeError as exc:
            if exc.code == "denied":
                raise
            raise KeepAwakeError(
                primary_error.code,
                f"{primary_error.reason}; fallback: {exc.reason}",
            ) from exc
        self._active = self.fallback

    def release(self) -> None:
        if self._active is not None:
            self._active.release()
        self._active = None

    def holder(self) -> str:
        return self._active.holder() if self._active is not None else ""


# --- what the OS still does despite the lock --------------------------------


def linux_limits(
    *,
    on_ac: bool | None,
    listdir: Callable[[str], list[str]],
) -> list[str]:
    notes: list[str] = []
    try:
        lids = listdir("/proc/acpi/button/lid")
    except OSError:
        lids = []
    if lids:
        notes.append(
            "Closing the lid still suspends: logind ignores inhibitor locks for "
            "the lid switch by default (LidSwitchIgnoreInhibited=yes). To serve "
            "with the lid shut, set HandleLidSwitch=ignore (and "
            "HandleLidSwitchExternalPower=ignore) in /etc/systemd/logind.conf."
        )
    if on_ac is False:
        notes.append(
            "On battery: the lock holds, but a critical-battery action "
            "(UPower) still suspends or hibernates the machine."
        )
    return notes
