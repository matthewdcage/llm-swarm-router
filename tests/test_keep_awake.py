"""agent.keep_awake: policy, every OS backend with its OS calls mocked, and
the agent/CLI/doctor wiring.

The real-OS tests at the bottom run only on their own platform, so the
ubuntu-latest and windows-latest CI jobs each exercise their native path
for real (and the mocked tests everywhere).
"""

from __future__ import annotations

import array
import ctypes
import os
import socket
import struct
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from netllm_core.keep_awake import (
    DELEGATE_ENV,
    MACOS_ASSERTION_NAME,
    KeepAwakeError,
    KeepAwakeManager,
    dbus_min,
    default_backend,
    keep_awake_doctor_checks,
    keep_awake_summary,
    linux,
    macos,
    manager,
    os_limits,
    wanted_for,
    windows,
)
from netllm_core.models import NetllmConfig

REPO = Path(__file__).resolve().parents[1]


# --- fakes -------------------------------------------------------------------


class FakeBackend:
    name = "fake"

    def __init__(self, fail: KeepAwakeError | None = None) -> None:
        self.fail = fail
        self._held = False
        self.acquires = 0
        self.releases = 0
        self.whys: list[str] = []

    @property
    def held(self) -> bool:
        return self._held

    def acquire(self, why: str) -> None:
        self.acquires += 1
        self.whys.append(why)
        if self.fail is not None:
            raise self.fail
        self._held = True

    def release(self) -> None:
        if self._held:
            self.releases += 1
        self._held = False

    def holder(self) -> str:
        return "fake holder" if self._held else ""


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _mgr(
    mode: str = "off", backend: Any = None, limits: list[str] | None = None
) -> tuple[KeepAwakeManager, Any, Clock]:
    backend = backend or FakeBackend()
    clock = Clock()
    mgr = KeepAwakeManager(
        mode,
        backend_factory=lambda: backend,
        limits_probe=lambda: list(limits or []),
        clock=clock,
        platform="linux",
    )
    return mgr, backend, clock


# --- policy ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "serving", "wanted"),
    [
        ("off", False, False),
        ("off", True, False),
        ("while_serving", False, False),
        ("while_serving", True, True),
        ("always", False, True),
        ("always", True, True),
    ],
)
def test_wanted_table(mode: str, serving: bool, wanted: bool) -> None:
    assert wanted_for(mode, serving) is wanted


def test_off_never_touches_the_os() -> None:
    calls: list[int] = []

    def factory() -> Any:
        calls.append(1)
        return FakeBackend()

    mgr = KeepAwakeManager("off", backend_factory=factory, limits_probe=list)
    mgr.update(serving=True)
    mgr.update(serving=False)
    assert calls == []
    snap = mgr.snapshot()
    assert snap["mode"] == "off" and snap["held"] is False and snap["limits"] == []


def test_while_serving_follows_local_serving_state() -> None:
    mgr, backend, _ = _mgr("while_serving")
    mgr.update(serving=False)
    assert backend.acquires == 0
    mgr.update(serving=True)
    assert backend.held and backend.acquires == 1
    assert backend.whys == ["Serving LAN inference requests"]
    mgr.update(serving=True)
    assert backend.acquires == 1  # idempotent while held
    mgr.update(serving=False)
    assert not backend.held and backend.releases == 1
    snap = mgr.snapshot()
    assert snap["held"] is False
    assert "no local backend" in snap["reason"]


def test_always_holds_without_a_local_engine() -> None:
    mgr, backend, _ = _mgr("always")
    mgr.update(serving=False)
    assert backend.held


def test_set_mode_hot_applies_both_ways() -> None:
    mgr, backend, _ = _mgr("off")
    mgr.update(serving=True)
    mgr.set_mode("while_serving")
    assert backend.held
    mgr.set_mode("off")
    assert not backend.held
    mgr.set_mode("bogus")
    assert mgr.mode == "off"


def test_refused_hold_is_reported_and_backed_off() -> None:
    err = KeepAwakeError("denied", "polkit said no")
    mgr, backend, clock = _mgr("always", FakeBackend(fail=err))
    mgr.update(serving=False)
    snap = mgr.snapshot()
    assert snap["held"] is False and snap["wanted"] is True
    assert snap["error_code"] == "denied" and snap["reason"] == "polkit said no"
    mgr.update(serving=False)
    clock.now += 30
    mgr.update(serving=False)
    assert backend.acquires == 1, "retried before RETRY_AFTER_S"
    clock.now += manager.RETRY_AFTER_S
    mgr.update(serving=False)
    assert backend.acquires == 2


def test_mode_change_retries_a_refused_hold_immediately() -> None:
    mgr, backend, _ = _mgr("always", FakeBackend(fail=KeepAwakeError("denied", "x")))
    mgr.update(serving=True)
    backend.fail = None
    mgr.set_mode("while_serving")
    assert backend.held


def test_unexpected_backend_exception_never_escapes() -> None:
    class Boom(FakeBackend):
        def acquire(self, why: str) -> None:
            raise RuntimeError("kaboom")

    mgr, _, _ = _mgr("always", Boom())
    mgr.update(serving=True)
    snap = mgr.snapshot()
    assert snap["error_code"] == "api_error" and "kaboom" in snap["reason"]


def test_no_backend_for_platform_is_unsupported() -> None:
    mgr = KeepAwakeManager(
        "always", backend_factory=lambda: None, limits_probe=list, platform="sunos5"
    )
    mgr.update(serving=True)
    snap = mgr.snapshot()
    assert snap["error_code"] == "unsupported" and "sunos5" in snap["reason"]


def test_close_releases_and_stays_released() -> None:
    mgr, backend, _ = _mgr("always")
    mgr.update(serving=True)
    mgr.close()
    assert not backend.held
    mgr.update(serving=True)
    mgr.set_mode("always")
    assert not backend.held
    assert mgr.snapshot()["wanted"] is False
    mgr.close()  # idempotent


def test_snapshot_shape_and_limits_cache() -> None:
    mgr, _, clock = _mgr("always", limits=["lid closes"])
    mgr.update(serving=True)
    snap = mgr.snapshot()
    assert set(snap) == {
        "mode",
        "wanted",
        "held",
        "serving",
        "platform",
        "backend",
        "holder",
        "since",
        "error_code",
        "reason",
        "limits",
    }
    assert snap["held"] is True and snap["since"] == clock.now
    assert snap["backend"] == "fake" and snap["holder"] == "fake holder"
    assert snap["limits"] == ["lid closes"]


def test_limits_are_probed_by_update_not_by_snapshot() -> None:
    probes: list[int] = []
    mgr = KeepAwakeManager(
        "always",
        backend_factory=FakeBackend,
        limits_probe=lambda: probes.append(1) or ["n"],
        clock=Clock(),
    )
    for _ in range(5):
        mgr.snapshot()
    assert probes == []
    mgr.update(serving=True)
    mgr.update(serving=True)
    assert probes == [1]  # cached for LIMITS_TTL_S


# --- backend selection -------------------------------------------------------


def test_default_backend_per_platform() -> None:
    assert isinstance(default_backend("linux", env={}), linux.LinuxBackend)
    assert isinstance(
        default_backend("win32", env={}), windows.WindowsPowerRequestBackend
    )
    assert isinstance(default_backend("darwin", env={}), macos.MacIOKitBackend)
    delegated = default_backend("darwin", env={DELEGATE_ENV: "macos-app"})
    assert isinstance(delegated, macos.MacAppDelegateBackend)
    assert default_backend("sunos5", env={}) is None


# --- macOS ---------------------------------------------------------------------


class FakeIOKit:
    def __init__(self, fail_on: str = "") -> None:
        self.fail_on = fail_on
        self.created: list[tuple[str, str]] = []
        self.released: list[int] = []

    def create(self, kind: str, name: str) -> int:
        if kind == self.fail_on:
            raise OSError("IOPMAssertionCreateWithName = 0xe00002c2")
        self.created.append((kind, name))
        return len(self.created)

    def release(self, aid: int) -> None:
        self.released.append(aid)


def test_macos_takes_both_assertions_with_the_shared_name() -> None:
    api = FakeIOKit()
    backend = macos.MacIOKitBackend(api_factory=lambda: api)
    backend.acquire("why")
    assert api.created == [
        ("PreventUserIdleSystemSleep", MACOS_ASSERTION_NAME),
        ("PreventSystemSleep", MACOS_ASSERTION_NAME),
    ]
    assert backend.held and "PreventSystemSleep" in backend.holder()
    backend.release()
    assert sorted(api.released) == [1, 2] and not backend.held


def test_macos_partial_failure_rolls_back() -> None:
    api = FakeIOKit(fail_on="PreventSystemSleep")
    backend = macos.MacIOKitBackend(api_factory=lambda: api)
    with pytest.raises(KeepAwakeError) as info:
        backend.acquire("why")
    assert info.value.code == "api_error"
    assert api.released == [1] and not backend.held


def test_macos_missing_iokit_is_unsupported() -> None:
    def boom() -> Any:
        raise OSError("dlopen failed")

    with pytest.raises(KeepAwakeError) as info:
        macos.MacIOKitBackend(api_factory=boom).acquire("why")
    assert info.value.code == "unsupported"


PMSET_ASSERTIONS = f"""\
2026-12-11 10:00:00 +1100
Assertion status system-wide:
   PreventUserIdleSystemSleep     1
   PreventSystemSleep             1
Listed by owning process:
   pid 812(llm-swarm-router): [0x0000a1b2000190c4] 00:03:10 PreventUserIdleSystemSleep named: "{MACOS_ASSERTION_NAME}"
   pid 812(llm-swarm-router): [0x0000a1b2000190c5] 00:03:10 PreventSystemSleep named: "{MACOS_ASSERTION_NAME}"
   pid 401(caffeinate): [0x0000a1b2000190aa] 02:00:00 PreventSystemSleep named: "caffeinate command-line tool"
"""  # noqa: E501


def test_pmset_parse_finds_only_our_assertions() -> None:
    rows = macos.find_named_assertions(PMSET_ASSERTIONS)
    assert [(r["pid"], r["process"], r["type"]) for r in rows] == [
        (812, "llm-swarm-router", "PreventUserIdleSystemSleep"),
        (812, "llm-swarm-router", "PreventSystemSleep"),
    ]


def test_macos_app_delegate_verifies_rather_than_trusts() -> None:
    outputs = [""]
    backend = macos.MacAppDelegateBackend(run=lambda cmd: outputs[0])
    with pytest.raises(KeepAwakeError) as info:
        backend.acquire("why")
    assert info.value.code == "delegate_missing" and not backend.held
    outputs[0] = PMSET_ASSERTIONS
    backend.acquire("why")
    assert backend.held and "llm-swarm-router app (pid 812" in backend.holder()
    outputs[0] = ""
    backend.refresh()
    assert not backend.held


def test_manager_notices_the_app_dropping_its_assertion() -> None:
    outputs = [PMSET_ASSERTIONS]
    backend = macos.MacAppDelegateBackend(run=lambda cmd: outputs[0])
    mgr, _, clock = _mgr("always", backend)
    mgr.update(serving=True)
    assert mgr.snapshot()["held"] is True
    outputs[0] = ""
    clock.now += manager.LIMITS_TTL_S
    mgr.update(serving=True)
    snap = mgr.snapshot()
    assert snap["held"] is False and snap["error_code"] == "delegate_missing"


PMSET_G = """\
System-wide power settings:
 SleepDisabled\t\t1
Currently in use:
 standby              1
 sleep                1 (sleep prevented by caffeinate, powerd)
 lowpowermode         1
 displaysleep         10
"""


def test_macos_limits_explain_lid_battery_lpm_and_disablesleep() -> None:
    def run(cmd: list[str]) -> str:
        if cmd[0] == "ioreg":
            return '  "AppleClamshellCausesSleep" = Yes\n'
        return PMSET_G

    notes = macos.macos_limits(on_ac=False, run=run)
    text = " ".join(notes)
    assert "lid" in text and "clamshell" in text
    assert "battery" in text and "PreventSystemSleep" in text
    assert "Low Power Mode" in text
    assert "disablesleep" in text


def test_macos_limits_quiet_on_a_desktop_on_ac() -> None:
    assert macos.macos_limits(on_ac=True, run=lambda cmd: "") == []


def test_os_limits_dispatches_and_swallows_probe_errors() -> None:
    def boom() -> bool:
        raise RuntimeError("x")

    assert os_limits("darwin", run=lambda c: "", on_ac=boom) == []
    assert os_limits("win32", on_ac=lambda: True)  # lid note always present


# --- Linux ---------------------------------------------------------------------


class FakeConn:
    def __init__(self, reply: Any = None, error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def call(self, **kw: Any) -> Any:
        self.calls.append(kw)
        if self.error is not None:
            raise self.error
        return self.reply

    def close(self) -> None:
        self.closed = True


def test_logind_takes_the_fd_and_closes_the_bus() -> None:
    conn = FakeConn(reply=dbus_min.Message(2, 9, {}, (0,), fds=[42]))
    closed: list[int] = []
    backend = linux.LogindBackend(connect=lambda: conn, close_fd=closed.append)
    backend.acquire("Serving LAN inference requests")
    assert conn.calls[0]["member"] == "Inhibit"
    assert conn.calls[0]["body"] == (
        "sleep:idle",
        "netllm",
        "Serving LAN inference requests",
        "block",
    )
    assert conn.closed and backend.held and "fd 42" in backend.holder()
    backend.release()
    assert closed == [42] and not backend.held


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("org.freedesktop.DBus.Error.AccessDenied", "denied"),
        ("org.freedesktop.DBus.Error.InteractiveAuthorizationRequired", "denied"),
        ("org.freedesktop.DBus.Error.ServiceUnknown", "no_service"),
        ("org.freedesktop.login1.SomethingElse", "api_error"),
    ],
)
def test_logind_errors_are_classified(name: str, code: str) -> None:
    conn = FakeConn(error=dbus_min.DBusError(name, "nope"))
    with pytest.raises(KeepAwakeError) as info:
        linux.LogindBackend(connect=lambda: conn).acquire("why")
    assert info.value.code == code
    if code == "denied":
        assert "polkit" in info.value.reason


def test_logind_without_a_system_bus_is_no_service() -> None:
    def connect() -> Any:
        raise FileNotFoundError("/run/dbus/system_bus_socket")

    with pytest.raises(KeepAwakeError) as info:
        linux.LogindBackend(connect=connect).acquire("why")
    assert info.value.code == "no_service"


class FakeProc:
    def __init__(self, returncode: int | None, stderr: str = "") -> None:
        self.returncode = returncode
        self.pid = 4242
        self.terminated = False

        class _Err:
            def read(self_inner) -> str:
                return stderr

        self.stderr = _Err()

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def kill(self) -> None:
        self.returncode = -9


def _inhibit(proc: FakeProc, which: Any = None) -> tuple[Any, list[list[str]]]:
    argvs: list[list[str]] = []

    def popen(argv: list[str], **kw: Any) -> FakeProc:
        argvs.append(argv)
        return proc

    backend = linux.SystemdInhibitBackend(
        which=which or (lambda name: f"/usr/bin/{name}"),
        popen=popen,
        pid=lambda: 777,
        sleep=lambda s: None,
    )
    return backend, argvs


def test_systemd_inhibit_wraps_a_pid_bound_tail() -> None:
    proc = FakeProc(None)
    backend, argvs = _inhibit(proc)
    backend.acquire("why")
    argv = argvs[0]
    assert argv[0] == "/usr/bin/systemd-inhibit"
    assert "--what=sleep:idle" in argv and "--mode=block" in argv
    assert "--no-ask-password" in argv and "--pid=777" in argv
    assert backend.held and "4242" in backend.holder()
    backend.release()
    assert proc.terminated and not backend.held


def test_systemd_inhibit_polkit_refusal_is_denied() -> None:
    backend, _ = _inhibit(FakeProc(1, "Failed to inhibit: Access denied"))
    with pytest.raises(KeepAwakeError) as info:
        backend.acquire("why")
    assert info.value.code == "denied"


def test_systemd_inhibit_missing_is_no_service() -> None:
    backend, _ = _inhibit(FakeProc(None), which=lambda name: None)
    with pytest.raises(KeepAwakeError) as info:
        backend.acquire("why")
    assert info.value.code == "no_service"


class ScriptedBackend(FakeBackend):
    def __init__(self, name: str, fail: KeepAwakeError | None = None) -> None:
        super().__init__(fail)
        self.name = name


def test_linux_falls_back_to_systemd_inhibit_when_bus_is_missing() -> None:
    primary = ScriptedBackend("logind", KeepAwakeError("no_service", "no bus"))
    fallback = ScriptedBackend("systemd-inhibit")
    backend = linux.LinuxBackend(primary, fallback)  # type: ignore[arg-type]
    backend.acquire("why")
    assert backend.held and backend.name == "systemd-inhibit"
    backend.release()
    assert not fallback.held


def test_linux_does_not_hide_a_polkit_refusal_behind_the_fallback() -> None:
    primary = ScriptedBackend("logind", KeepAwakeError("denied", "polkit"))
    fallback = ScriptedBackend("systemd-inhibit")
    with pytest.raises(KeepAwakeError) as info:
        linux.LinuxBackend(primary, fallback).acquire("why")  # type: ignore[arg-type]
    assert info.value.code == "denied" and fallback.acquires == 0


def test_linux_both_paths_failing_reports_both() -> None:
    primary = ScriptedBackend("logind", KeepAwakeError("no_service", "no bus"))
    fallback = ScriptedBackend(
        "systemd-inhibit", KeepAwakeError("no_service", "not installed")
    )
    with pytest.raises(KeepAwakeError) as info:
        linux.LinuxBackend(primary, fallback).acquire("why")  # type: ignore[arg-type]
    assert "no bus" in info.value.reason and "not installed" in info.value.reason


def test_linux_limits_lid_and_battery() -> None:
    notes = linux.linux_limits(on_ac=False, listdir=lambda p: ["LID0"])
    assert any("HandleLidSwitch=ignore" in n for n in notes)
    assert any("battery" in n for n in notes)

    def nolid(path: str) -> list[str]:
        raise FileNotFoundError(path)

    assert linux.linux_limits(on_ac=True, listdir=nolid) == []


# --- D-Bus wire protocol against a fake bus daemon -------------------------------


def test_message_roundtrip() -> None:
    raw = dbus_min.encode_message(
        msg_type=dbus_min.MSG_METHOD_CALL,
        serial=7,
        fields={
            dbus_min.F_PATH: "/org/freedesktop/login1",
            dbus_min.F_MEMBER: "Inhibit",
        },
        signature="ssss",
        body=("sleep:idle", "netllm", "why", "block"),
    )
    assert len(raw) == dbus_min.message_length(raw[:16])
    msg = dbus_min.decode_message(raw)
    assert msg.serial == 7 and msg.msg_type == dbus_min.MSG_METHOD_CALL
    assert msg.fields[dbus_min.F_MEMBER] == "Inhibit"
    assert msg.body == ("sleep:idle", "netllm", "why", "block")


def test_system_bus_path_parsing() -> None:
    assert dbus_min.system_bus_path({}) == "/run/dbus/system_bus_socket"
    env = {"DBUS_SYSTEM_BUS_ADDRESS": "tcp:host=x;unix:path=/tmp/bus,guid=1"}
    assert dbus_min.system_bus_path(env) == "/tmp/bus"
    with pytest.raises(dbus_min.DBusError):
        dbus_min.system_bus_path({"DBUS_SYSTEM_BUS_ADDRESS": "tcp:host=x"})


def _fake_bus(
    server: socket.socket, inhibit_error: str = "", pipe_w: int | None = None
) -> None:
    """Speak the daemon side: SASL, Hello (+ a NameAcquired signal), Inhibit."""
    buf = b""

    def readline() -> bytes:
        nonlocal buf
        while b"\r\n" not in buf:
            buf += server.recv(4096)
        line, buf = buf.split(b"\r\n", 1)
        return line

    assert readline().startswith(b"\0AUTH EXTERNAL ")
    server.sendall(b"OK 1234deadbeef\r\n")
    assert readline() == b"NEGOTIATE_UNIX_FD"
    server.sendall(b"AGREE_UNIX_FD\r\n")
    assert readline() == b"BEGIN"
    rest = buf
    serial = 100
    while True:
        while dbus_min.message_length(rest) is None or len(rest) < (
            dbus_min.message_length(rest) or 0
        ):
            chunk = server.recv(65536)
            if not chunk:
                return
            rest += chunk
        n = dbus_min.message_length(rest) or 0
        msg, rest = dbus_min.decode_message(rest[:n]), rest[n:]
        member = msg.fields.get(dbus_min.F_MEMBER)
        serial += 1
        if member == "Hello":
            # An unrelated signal first: the client must skip it.
            server.sendall(
                dbus_min.encode_message(
                    msg_type=dbus_min.MSG_SIGNAL,
                    serial=serial,
                    fields={dbus_min.F_MEMBER: "NameAcquired"},
                    signature="s",
                    body=(":1.42",),
                )
                + dbus_min.encode_message(
                    msg_type=dbus_min.MSG_METHOD_RETURN,
                    serial=serial + 1,
                    fields={dbus_min.F_REPLY_SERIAL: msg.serial},
                    signature="s",
                    body=(":1.42",),
                )
            )
            serial += 1
        elif member == "Inhibit":
            if inhibit_error:
                server.sendall(
                    dbus_min.encode_message(
                        msg_type=dbus_min.MSG_ERROR,
                        serial=serial,
                        fields={
                            dbus_min.F_REPLY_SERIAL: msg.serial,
                            dbus_min.F_ERROR_NAME: inhibit_error,
                        },
                        signature="s",
                        body=("Access denied",),
                    )
                )
                return
            reply = dbus_min.encode_message(
                msg_type=dbus_min.MSG_METHOD_RETURN,
                serial=serial,
                fields={dbus_min.F_REPLY_SERIAL: msg.serial, dbus_min.F_UNIX_FDS: 1},
                signature="h",
                body=(0,),
            )
            server.sendmsg(
                [reply],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [pipe_w]))],
            )
            return


pytestmark_unix = pytest.mark.skipif(
    sys.platform == "win32", reason="AF_UNIX fd passing is POSIX-only"
)


@pytestmark_unix
def test_logind_over_a_fake_bus_receives_a_real_fd() -> None:
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5)
    server.settimeout(5)
    pipe_r, pipe_w = os.pipe()
    thread = threading.Thread(target=_fake_bus, args=(server, "", pipe_w), daemon=True)
    thread.start()

    def connect() -> dbus_min.Connection:
        conn = dbus_min.Connection(client)
        conn.authenticate(uid=1000)
        conn.hello()
        return conn

    backend = linux.LogindBackend(connect=connect)
    backend.acquire("why")
    thread.join(timeout=5)
    os.close(pipe_w)
    assert backend.held
    # The fd we hold is the daemon's pipe end: closing it is what ends the
    # lock, so the read end sees EOF only after release().
    os.set_blocking(pipe_r, False)
    with pytest.raises(BlockingIOError):
        os.read(pipe_r, 1)
    backend.release()
    assert os.read(pipe_r, 1) == b""
    os.close(pipe_r)
    server.close()


@pytestmark_unix
def test_logind_over_a_fake_bus_maps_access_denied() -> None:
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5)
    server.settimeout(5)
    thread = threading.Thread(
        target=_fake_bus,
        args=(server, "org.freedesktop.DBus.Error.AccessDenied"),
        daemon=True,
    )
    thread.start()

    def connect() -> dbus_min.Connection:
        conn = dbus_min.Connection(client)
        conn.authenticate(uid=1000)
        conn.hello()
        return conn

    with pytest.raises(KeepAwakeError) as info:
        linux.LogindBackend(connect=connect).acquire("why")
    thread.join(timeout=5)
    server.close()
    assert info.value.code == "denied" and "Access denied" in info.value.reason


# --- Windows -------------------------------------------------------------------


class FakeKernel32:
    def __init__(self, create_errno: int = 0, set_errno: int = 0) -> None:
        self.create_errno = create_errno
        self.set_errno = set_errno
        self.events: list[str] = []

    def create(self, why: str) -> tuple[int, Any]:
        if self.create_errno:
            raise OSError(self.create_errno, "PowerCreateRequest failed")
        self.events.append(f"create:{why}")
        return 0x1234, object()

    def set_system_required(self, handle: int) -> None:
        if self.set_errno:
            raise OSError(self.set_errno, "PowerSetRequest failed")
        self.events.append("set")

    def clear_and_close(self, handle: int) -> None:
        self.events.append("clear+close")

    def close(self, handle: int) -> None:
        self.events.append("close")


def test_windows_power_request_lifecycle() -> None:
    k = FakeKernel32()
    backend = windows.WindowsPowerRequestBackend(api_factory=lambda: k)
    backend.acquire("Serving LAN inference requests")
    assert k.events == ["create:Serving LAN inference requests", "set"]
    assert backend.held and "powercfg /requests" in backend.holder()
    backend.release()
    assert k.events[-1] == "clear+close" and not backend.held


def test_windows_set_failure_closes_the_handle() -> None:
    k = FakeKernel32(set_errno=5)
    backend = windows.WindowsPowerRequestBackend(api_factory=lambda: k)
    with pytest.raises(KeepAwakeError) as info:
        backend.acquire("why")
    assert info.value.code == "denied" and k.events[-1] == "close"
    assert not backend.held


def test_windows_create_failure_is_api_error() -> None:
    backend = windows.WindowsPowerRequestBackend(
        api_factory=lambda: FakeKernel32(create_errno=87)
    )
    with pytest.raises(KeepAwakeError) as info:
        backend.acquire("why")
    assert info.value.code == "api_error"


def test_reason_context_matches_the_win32_layout() -> None:
    # REASON_CONTEXT is 32 bytes on 64-bit Windows (20 on 32-bit): a wrong
    # union member would make PowerCreateRequest read garbage.
    expected = 32 if ctypes.sizeof(ctypes.c_void_p) == 8 else 20
    assert ctypes.sizeof(windows.REASON_CONTEXT) == expected


def test_windows_limits() -> None:
    assert len(windows.windows_limits(on_ac=True)) == 1
    assert any("Modern Standby" in n for n in windows.windows_limits(on_ac=False))


# --- doctor and summary ----------------------------------------------------------


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [r["id"] for r in rows]


def test_doctor_rows_always_have_both_ids() -> None:
    for state in (
        None,
        {"mode": "off"},
        {"mode": "always", "wanted": True, "held": True, "holder": "x", "limits": []},
    ):
        assert _ids(keep_awake_doctor_checks(state)) == [
            "agent.keep_awake",
            "agent.keep_awake_limits",
        ]


def test_doctor_blocked_hold_is_a_warning_with_an_off_switch() -> None:
    rows = keep_awake_doctor_checks(
        {
            "mode": "while_serving",
            "wanted": True,
            "held": False,
            "error_code": "denied",
            "reason": "polkit refused",
            "limits": ["Closing the lid still suspends"],
        }
    )
    main, limits = rows
    assert main["ok"] is False and main["severity"] == "warn"
    assert "polkit refused" in main["detail"]
    assert main["action"]["params"] == {"agent": {"keep_awake": "off"}}
    assert limits["ok"] is False and limits["severity"] == "warn"
    assert "lid" in limits["detail"]


def test_doctor_held_is_a_pass() -> None:
    main, limits = keep_awake_doctor_checks(
        {"mode": "always", "wanted": True, "held": True, "holder": "h", "limits": []}
    )
    assert main["ok"] and main["severity"] == "info"
    assert limits["ok"]


def test_summary_lines() -> None:
    assert keep_awake_summary({"mode": "off"}) == "Keep awake: off"
    assert "holding (h)" in keep_awake_summary(
        {"mode": "always", "held": True, "holder": "h"}
    )
    assert "not holding: nope" in keep_awake_summary(
        {"mode": "while_serving", "held": False, "reason": "nope"}
    )


# --- config, schema, agent wiring ---------------------------------------------


def test_config_default_is_off_and_validates() -> None:
    from pydantic import ValidationError

    assert NetllmConfig().agent.keep_awake == "off"
    cfg = NetllmConfig.model_validate({"agent": {"keep_awake": "while_serving"}})
    assert cfg.agent.keep_awake == "while_serving"
    with pytest.raises(ValidationError):
        NetllmConfig.model_validate({"agent": {"keep_awake": "sometimes"}})


def test_schema_exposes_keep_awake_as_a_select() -> None:
    from netllm_core.config_schema import config_schema_document

    fields = {
        f["name"]: f for f in config_schema_document()["sections"]["agent"]["fields"]
    }
    spec = fields["keep_awake"]
    assert spec["widget"] == "select" and spec["default"] == "off"
    assert spec["options"] == ["off", "while_serving", "always"]
    assert "help" in spec


def _service(mode: str = "off") -> tuple[Any, FakeBackend]:
    from netllm_agent.service import AgentService

    cfg = NetllmConfig()
    cfg.agent.keep_awake = mode  # type: ignore[assignment]
    service = AgentService(cfg)
    backend = FakeBackend()
    service.keep_awake = KeepAwakeManager(
        mode, backend_factory=lambda: backend, limits_probe=list, clock=Clock()
    )
    return service, backend


def _local(status: str, *, local: bool = True, bid: str = "omlx@x") -> Any:
    from netllm_core.models import Backend, BackendHealth

    return Backend(
        id=bid,
        base_url="http://127.0.0.1:8080/v1",
        local=local,
        health=BackendHealth(status=status),
    )


def test_serving_locally_ignores_peers_cloud_and_offline_rows() -> None:
    service, _ = _service()
    rows = [_local("offline"), _local("online", local=False, bid="peer:abc")]
    service.pool.set_backends(rows)
    assert service.serving_locally() is False
    service.pool.set_backends([*rows, _local("online", bid="omlx@y")])
    assert service.serving_locally() is True


def test_busy_engine_that_misses_its_probe_still_counts_as_serving() -> None:
    service, _ = _service()
    service.pool.set_backends([_local("timeout")])
    assert service.serving_locally() is True
    service.pool.set_backends([_local("error")])
    assert service.serving_locally() is False


def test_toggle_keeps_file_edits_the_agent_has_not_loaded(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """macOS Settings saves to the file and waits for a restart. The toggle
    must not write this process's older copy over that."""
    from fastapi.testclient import TestClient
    from netllm_agent.app import create_app
    from netllm_agent.service import AgentService, core
    from netllm_core.config import load_config, save_config

    # No real sleep lock and no port scan on the machine running the tests.
    backend = FakeBackend()
    monkeypatch.setattr(
        core,
        "KeepAwakeManager",
        lambda mode: KeepAwakeManager(
            mode, backend_factory=lambda: backend, limits_probe=list
        ),
    )

    async def no_scan(self: Any, **_: Any) -> None:
        return None

    monkeypatch.setattr(AgentService, "refresh_local_backends", no_scan)

    path = tmp_path / "config.toml"
    cfg = NetllmConfig()
    save_config(cfg, path)
    app = create_app(cfg, config_path=path)

    edited = load_config(path)
    edited.routing.health_ttl_s = 77
    save_config(edited, path)

    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    resp = client.post(
        "/netllm/v1/admin/config", json={"agent": {"keep_awake": "always"}}
    )
    assert resp.status_code == 200, resp.text
    saved = load_config(path)
    assert saved.agent.keep_awake == "always"
    assert saved.routing.health_ttl_s == 77
    assert cfg.agent.keep_awake == "always"
    assert backend.held


@pytest.mark.asyncio
async def test_agent_status_apply_config_and_stop() -> None:
    service, backend = _service("while_serving")
    service.pool.set_backends([_local("online")])
    await service.refresh_keep_awake()
    assert backend.held
    status = service.status_payload()
    assert status["keep_awake"]["held"] is True
    assert status["keep_awake"]["mode"] == "while_serving"

    off = NetllmConfig()
    off.agent.keep_awake = "off"
    service.apply_config(off)
    assert not backend.held

    on = NetllmConfig()
    on.agent.keep_awake = "always"
    service.apply_config(on)
    assert backend.held
    service.stop_background()
    assert not backend.held


def test_agent_doctor_payload_carries_keep_awake(tmp_path: Path) -> None:
    from netllm_agent.admin import doctor_payload

    service, _ = _service("always")
    payload = doctor_payload(service.config, service, tmp_path / "config.toml")
    ids = [c["id"] for c in payload["checks"]]
    assert "agent.keep_awake" in ids and "agent.keep_awake_limits" in ids


# --- CLI ------------------------------------------------------------------------


def _dead_port_config(tmp_path: Path) -> Path:
    # Never the default 11400: a developer's real agent may be listening there,
    # and this test must not reconfigure it.
    path = tmp_path / "config.toml"
    cfg = NetllmConfig()
    cfg.agent.listen = "127.0.0.1:9"
    from netllm_core.config import save_config

    save_config(cfg, path)
    return path


def test_cli_without_an_agent_edits_the_file(tmp_path: Path) -> None:
    from netllm_cli.main import app
    from netllm_core.config import load_config
    from typer.testing import CliRunner

    path = _dead_port_config(tmp_path)
    result = CliRunner().invoke(app, ["keep-awake", "on", "--config", str(path)])
    assert result.exit_code == 0, result.output
    assert load_config(path).agent.keep_awake == "while_serving"
    assert "Agent not running" in result.output

    result = CliRunner().invoke(app, ["keep-awake", "off", "--config", str(path)])
    assert result.exit_code == 0 and load_config(path).agent.keep_awake == "off"


def test_cli_rejects_unknown_states(tmp_path: Path) -> None:
    from netllm_cli.main import app
    from typer.testing import CliRunner

    path = _dead_port_config(tmp_path)
    result = CliRunner().invoke(app, ["keep-awake", "maybe", "--config", str(path)])
    assert result.exit_code == 1


def test_cli_talks_to_a_running_agent(tmp_path: Path, monkeypatch: Any) -> None:
    from netllm_cli.commands import keep_awake as cmd
    from netllm_cli.main import app
    from typer.testing import CliRunner

    posted: list[dict[str, Any]] = []
    live = {"mode": "always", "wanted": True, "held": True, "holder": "h"}

    class Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    class Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def post(self, url: str, json: dict[str, Any]) -> Resp:
            posted.append({"url": url, "json": json})
            return Resp()

    monkeypatch.setattr(cmd.httpx, "Client", Client)
    monkeypatch.setattr(cmd, "fetch_keep_awake_state", lambda cfg, base=None: live)
    path = _dead_port_config(tmp_path)
    result = CliRunner().invoke(app, ["keep-awake", "always", "--config", str(path)])
    assert result.exit_code == 0, result.output
    assert posted[0]["url"].endswith("/netllm/v1/admin/config")
    assert posted[0]["json"] == {"agent": {"keep_awake": "always"}}
    assert "holding (h)" in result.output


# --- updating a Mac that was always kept awake --------------------------------


def _serve(path: Path, monkeypatch: Any, *, from_app: bool) -> str:
    """Run `netllm serve` up to the point where the agent would listen, and
    return the mode it would run with."""
    from netllm_cli.commands import serve_lifecycle
    from netllm_cli.main import app
    from typer.testing import CliRunner

    if from_app:
        monkeypatch.setenv(DELEGATE_ENV, "macos-app")
    else:
        monkeypatch.delenv(DELEGATE_ENV, raising=False)
    seen: list[str] = []

    def create_app(cfg: NetllmConfig, **_: Any) -> object:
        seen.append(cfg.agent.keep_awake)
        return object()

    def no_scan(coro: Any) -> list[Any]:
        coro.close()
        return []

    monkeypatch.setattr(
        "netllm_discovery.runtime.check_listen_port", lambda *a, **k: None
    )
    monkeypatch.setattr(serve_lifecycle.asyncio, "run", no_scan)
    monkeypatch.setattr("netllm_agent.app.create_app", create_app)
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    result = CliRunner().invoke(app, ["serve", "-q", "--config", str(path)])
    assert result.exit_code == 0, result.output
    return seen[0]


def _config_from_0_5_3(tmp_path: Path) -> Path:
    """A fully saved config, as 0.5.3.x wrote it: every key but this one."""
    from netllm_core.config import save_config

    path = tmp_path / "config.toml"
    save_config(NetllmConfig(), path)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [line for line in lines if not line.startswith("keep_awake")]
    assert len(kept) == len(lines) - 1
    path.write_text("".join(kept), encoding="utf-8")
    return path


def test_updated_mac_app_stays_awake_until_told_otherwise(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from netllm_core.config import load_config, save_config

    path = _config_from_0_5_3(tmp_path)
    assert _serve(path, monkeypatch, from_app=True) == "always"
    # Saved, so Settings and the CLI show it, not just this process.
    cfg = load_config(path)
    assert cfg.agent.keep_awake == "always"

    cfg.agent.keep_awake = "off"
    save_config(cfg, path)
    assert _serve(path, monkeypatch, from_app=True) == "off"
    assert load_config(path).agent.keep_awake == "off"


def test_an_agent_the_app_did_not_launch_is_left_alone(
    tmp_path: Path, monkeypatch: Any
) -> None:
    path = _config_from_0_5_3(tmp_path)
    before = path.read_text(encoding="utf-8")
    assert _serve(path, monkeypatch, from_app=False) == "off"
    assert path.read_text(encoding="utf-8") == before


def test_a_new_install_is_not_mistaken_for_an_update(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The config the app's first-run wizard writes, read out of its source."""
    import re

    swift = (REPO / "apps/netllm-mac/Sources/Config/AppConfig.swift").read_text(
        encoding="utf-8"
    )
    template = swift.split("lines = [\n", 1)[1].split("\n            ]\n", 1)[0]
    lines = re.findall(r'^\s*"(.*)",$', template, flags=re.MULTILINE)
    path = tmp_path / "config.toml"
    path.write_text("\n".join(lines).replace('\\"', '"'), encoding="utf-8")
    assert _serve(path, monkeypatch, from_app=True) == "off"


# --- cross-language contract with the macOS app --------------------------------


def test_swift_uses_the_same_assertion_name_and_delegate_env() -> None:
    swift = (REPO / "apps/netllm-mac/Sources/Server/KeepAwake.swift").read_text()
    assert f'"{MACOS_ASSERTION_NAME}"' in swift
    server = (REPO / "apps/netllm-mac/Sources/Server/ServerProcess.swift").read_text()
    assert f'"{DELEGATE_ENV}"' in server
    assert "idleSystemSleepDisabled" not in server
    assert ".userInitiated," not in server, (
        "`.userInitiated` includes idleSystemSleepDisabled: the app would keep "
        "the Mac awake regardless of agent.keep_awake"
    )


# --- the real OS, on its own CI runner -------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_real_linux_backend_takes_or_explains() -> None:
    backend = linux.LinuxBackend()
    try:
        backend.acquire("netllm test suite (released immediately)")
    except KeepAwakeError as exc:
        # A CI container without logind, or a session-less runner refused by
        # polkit: must be classified, never a raw exception.
        assert exc.code in ("no_service", "denied", "api_error") and exc.reason
        return
    try:
        assert backend.held and backend.holder()
    finally:
        backend.release()
    assert not backend.held


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_real_windows_power_request() -> None:
    backend = windows.WindowsPowerRequestBackend()
    backend.acquire("netllm test suite (released immediately)")
    try:
        assert backend.held
    finally:
        backend.release()
    assert not backend.held


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_real_macos_iokit_assertion() -> None:
    backend = macos.MacIOKitBackend()
    backend.acquire("netllm test suite")
    try:
        assert backend.held
    finally:
        backend.release()


def test_dbus_header_padding_is_8_aligned() -> None:
    raw = dbus_min.encode_message(
        msg_type=dbus_min.MSG_METHOD_CALL,
        serial=1,
        fields={dbus_min.F_PATH: "/a"},
    )
    (fields_len,) = struct.unpack_from("<I", raw, 12)
    assert len(raw) % 8 == 0 and 16 + fields_len <= len(raw)
