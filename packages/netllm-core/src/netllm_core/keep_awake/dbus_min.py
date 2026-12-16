"""The smallest D-Bus client that can take a logind inhibitor lock.

`org.freedesktop.login1.Manager.Inhibit(ssss) -> h` returns a *file
descriptor*: the lock lives exactly as long as that fd stays open, so the
caller needs real UNIX fd passing (SCM_RIGHTS). `busctl`/`gdbus` cannot hold
one for us, and the usual Python bindings (dbus-python, jeepney, dbus-fast)
would be a new runtime dependency on every Linux install for one method call.
This module speaks just enough of the wire protocol (spec: "Message
Protocol"): SASL EXTERNAL auth, NEGOTIATE_UNIX_FD, `Hello`, one method call,
and the METHOD_RETURN / ERROR reply. Little-endian only, which is what we
send; replies from the bus daemon follow our endianness in practice, and a
big-endian reply is parsed too.

Everything takes an already-connected socket, so tests run it against a
fake bus on a `socketpair()`.
"""

from __future__ import annotations

import array
import os
import socket
import struct
from dataclasses import dataclass, field

SYSTEM_BUS_DEFAULT = "unix:path=/run/dbus/system_bus_socket"

MSG_METHOD_CALL = 1
MSG_METHOD_RETURN = 2
MSG_ERROR = 3
MSG_SIGNAL = 4

# Header field codes.
F_PATH = 1
F_INTERFACE = 2
F_MEMBER = 3
F_ERROR_NAME = 4
F_REPLY_SERIAL = 5
F_DESTINATION = 6
F_SENDER = 7
F_SIGNATURE = 8
F_UNIX_FDS = 9

_FIELD_SIGS = {
    F_PATH: "o",
    F_INTERFACE: "s",
    F_MEMBER: "s",
    F_ERROR_NAME: "s",
    F_REPLY_SERIAL: "u",
    F_DESTINATION: "s",
    F_SENDER: "s",
    F_SIGNATURE: "g",
    F_UNIX_FDS: "u",
}

_MAX_MESSAGE = 1 << 20


class DBusError(Exception):
    """An ERROR reply (`name` is the D-Bus error name) or a protocol fault."""

    def __init__(self, name: str, message: str = "") -> None:
        self.name = name
        self.message = message
        super().__init__(f"{name}: {message}" if message else name)


def system_bus_path(env: dict[str, str] | None = None) -> str:
    """Filesystem path of the system bus socket (`unix:path=` only)."""
    env = os.environ if env is None else env
    address = env.get("DBUS_SYSTEM_BUS_ADDRESS") or SYSTEM_BUS_DEFAULT
    for entry in address.split(";"):
        transport, _, params = entry.partition(":")
        if transport != "unix":
            continue
        for kv in params.split(","):
            key, _, value = kv.partition("=")
            if key == "path" and value:
                return value
    raise DBusError("org.freedesktop.DBus.Error.BadAddress", address)


# --- marshalling ------------------------------------------------------------


class _Writer:
    def __init__(self) -> None:
        self.buf = bytearray()

    def align(self, n: int) -> None:
        self.buf.extend(b"\0" * (-len(self.buf) % n))

    def byte(self, v: int) -> None:
        self.buf.append(v)

    def u32(self, v: int) -> None:
        self.align(4)
        self.buf.extend(struct.pack("<I", v))

    def string(self, v: str) -> None:
        raw = v.encode()
        self.u32(len(raw))
        self.buf.extend(raw + b"\0")

    def signature(self, v: str) -> None:
        raw = v.encode()
        self.byte(len(raw))
        self.buf.extend(raw + b"\0")

    def value(self, sig: str, v: object) -> None:
        if sig in ("s", "o"):
            self.string(str(v))
        elif sig == "g":
            self.signature(str(v))
        elif sig in ("u", "h"):
            # `h` is an index into the message's SCM_RIGHTS fd array.
            self.u32(int(v))  # type: ignore[arg-type]
        elif sig == "y":
            self.byte(int(v))  # type: ignore[arg-type]
        else:  # pragma: no cover - only the types above are ever sent
            raise ValueError(f"unsupported D-Bus type {sig!r}")


def encode_message(
    *,
    msg_type: int,
    serial: int,
    fields: dict[int, object],
    signature: str = "",
    body: tuple[object, ...] = (),
    flags: int = 0,
) -> bytes:
    """One complete little-endian message."""
    body_w = _Writer()
    for sig, item in zip(signature, body, strict=True):
        body_w.value(sig, item)
    all_fields = dict(fields)
    if signature:
        all_fields[F_SIGNATURE] = signature

    head = _Writer()
    head.buf.extend(b"l")
    head.byte(msg_type)
    head.byte(flags)
    head.byte(1)
    head.u32(len(body_w.buf))
    head.u32(serial)
    # a(yv): length placeholder, then 8-aligned structs.
    head.u32(0)
    array_start = len(head.buf)
    for code, value in all_fields.items():
        head.align(8)
        sig = _FIELD_SIGS[code]
        head.byte(code)
        head.signature(sig)
        head.value(sig, value)
    struct.pack_into("<I", head.buf, 12, len(head.buf) - array_start)
    head.align(8)
    return bytes(head.buf) + bytes(body_w.buf)


class _Reader:
    def __init__(self, data: bytes, endian: str) -> None:
        self.data = data
        self.pos = 0
        self.endian = endian

    def align(self, n: int) -> None:
        self.pos += -self.pos % n

    def byte(self) -> int:
        v = self.data[self.pos]
        self.pos += 1
        return v

    def u32(self) -> int:
        self.align(4)
        (v,) = struct.unpack_from(self.endian + "I", self.data, self.pos)
        self.pos += 4
        return v

    def string(self) -> str:
        n = self.u32()
        v = self.data[self.pos : self.pos + n].decode()
        self.pos += n + 1
        return v

    def signature(self) -> str:
        n = self.byte()
        v = self.data[self.pos : self.pos + n].decode()
        self.pos += n + 1
        return v

    def value(self, sig: str) -> object:
        if sig in ("s", "o"):
            return self.string()
        if sig == "g":
            return self.signature()
        if sig in ("u", "h"):
            return self.u32()
        if sig == "y":
            return self.byte()
        if sig == "b":
            return bool(self.u32())
        raise DBusError("netllm.Error.Unsupported", f"cannot decode {sig!r}")


@dataclass
class Message:
    msg_type: int
    serial: int
    fields: dict[int, object]
    body: tuple[object, ...]
    fds: list[int] = field(default_factory=list)

    @property
    def reply_serial(self) -> int | None:
        value = self.fields.get(F_REPLY_SERIAL)
        return int(value) if isinstance(value, int) else None


def message_length(prefix: bytes) -> int | None:
    """Total length of the message whose first 16 bytes are `prefix`."""
    if len(prefix) < 16:
        return None
    endian = "<" if prefix[0:1] == b"l" else ">"
    body_len, _serial, fields_len = struct.unpack_from(endian + "III", prefix, 4)
    header = 16 + fields_len
    header += -header % 8
    return header + body_len


def decode_message(data: bytes, fds: list[int] | None = None) -> Message:
    endian = "<" if data[0:1] == b"l" else ">"
    r = _Reader(data, endian)
    r.pos = 1
    msg_type = r.byte()
    r.byte()  # flags
    r.byte()  # version
    body_len = r.u32()
    serial = r.u32()
    fields_len = r.u32()
    end = r.pos + fields_len
    fields: dict[int, object] = {}
    while r.pos < end:
        r.align(8)
        code = r.byte()
        sig = r.signature()
        fields[code] = r.value(sig)
    r.align(8)
    body_sig = str(fields.get(F_SIGNATURE, ""))
    body_reader = _Reader(data[r.pos : r.pos + body_len], endian)
    body = tuple(body_reader.value(sig) for sig in body_sig)
    return Message(msg_type, serial, fields, body, list(fds or []))


# --- connection -------------------------------------------------------------


class Connection:
    """One authenticated bus connection on a connected AF_UNIX socket."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._serial = 0
        self._buf = b""
        self._fds: list[int] = []

    @classmethod
    def system(
        cls, env: dict[str, str] | None = None, timeout: float = 5.0
    ) -> Connection:
        path = system_bus_path(env)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(path)
        except OSError:
            sock.close()
            raise
        conn = cls(sock)
        try:
            conn.authenticate()
            conn.hello()
        except Exception:
            conn.close()
            raise
        return conn

    def close(self) -> None:
        for fd in self._fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds = []
        try:
            self.sock.close()
        except OSError:
            pass

    # SASL ------------------------------------------------------------------

    def _readline(self) -> bytes:
        line = b""
        while not line.endswith(b"\r\n"):
            chunk = self.sock.recv(1)
            if not chunk:
                raise DBusError("org.freedesktop.DBus.Error.NoReply", "bus closed")
            line += chunk
            if len(line) > 4096:
                raise DBusError("org.freedesktop.DBus.Error.AuthFailed", "line")
        return line[:-2]

    def authenticate(self, uid: int | None = None) -> None:
        uid = os.getuid() if uid is None else uid  # type: ignore[attr-defined]
        self.sock.sendall(
            b"\0AUTH EXTERNAL " + str(uid).encode().hex().encode() + b"\r\n"
        )
        reply = self._readline()
        if not reply.startswith(b"OK"):
            raise DBusError("org.freedesktop.DBus.Error.AuthFailed", reply.decode())
        self.sock.sendall(b"NEGOTIATE_UNIX_FD\r\n")
        reply = self._readline()
        if not reply.startswith(b"AGREE_UNIX_FD"):
            raise DBusError(
                "org.freedesktop.DBus.Error.NotSupported",
                "bus refused UNIX fd passing: " + reply.decode(),
            )
        self.sock.sendall(b"BEGIN\r\n")

    # messages ----------------------------------------------------------------

    def _recv_more(self) -> None:
        fds = array.array("i")
        data, ancdata, _flags, _addr = self.sock.recvmsg(
            65536, socket.CMSG_SPACE(16 * fds.itemsize)
        )
        if not data:
            raise DBusError("org.freedesktop.DBus.Error.NoReply", "bus closed")
        for level, kind, payload in ancdata:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                usable = len(payload) - len(payload) % fds.itemsize
                fds.frombytes(payload[:usable])
        self._fds.extend(fds)
        self._buf += data

    def _next_message(self) -> Message:
        while True:
            total = message_length(self._buf)
            if total is not None:
                if total > _MAX_MESSAGE:
                    raise DBusError("org.freedesktop.DBus.Error.LimitsExceeded", "")
                if len(self._buf) >= total:
                    raw, self._buf = self._buf[:total], self._buf[total:]
                    msg = decode_message(raw)
                    wanted = msg.fields.get(F_UNIX_FDS, 0)
                    count = int(wanted) if isinstance(wanted, int) else 0
                    msg.fds, self._fds = self._fds[:count], self._fds[count:]
                    return msg
            self._recv_more()

    def call(
        self,
        *,
        destination: str,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: tuple[object, ...] = (),
    ) -> Message:
        """Send a method call and return its METHOD_RETURN (fds attached).

        Signals and replies to other serials are skipped. An ERROR reply is
        raised as :class:`DBusError`.
        """
        self._serial += 1
        serial = self._serial
        self.sock.sendall(
            encode_message(
                msg_type=MSG_METHOD_CALL,
                serial=serial,
                fields={
                    F_PATH: path,
                    F_INTERFACE: interface,
                    F_MEMBER: member,
                    F_DESTINATION: destination,
                },
                signature=signature,
                body=body,
            )
        )
        while True:
            msg = self._next_message()
            if msg.reply_serial != serial:
                for fd in msg.fds:
                    os.close(fd)
                continue
            if msg.msg_type == MSG_ERROR:
                for fd in msg.fds:
                    os.close(fd)
                text = str(msg.body[0]) if msg.body else ""
                raise DBusError(str(msg.fields.get(F_ERROR_NAME, "")), text)
            return msg

    def hello(self) -> str:
        reply = self.call(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="Hello",
        )
        return str(reply.body[0]) if reply.body else ""
