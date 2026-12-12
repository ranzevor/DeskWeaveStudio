"""Private client of the optional KWin local rearm component (Linux)."""

from __future__ import annotations

import array
import errno
import math
import os
import select
import socket
import struct
import threading
import uuid

from deskweave.errors import DeskWeaveError
from deskweave.transport.native._common import Resource

_CREDENTIAL = struct.Struct("iII")
_UNAVAILABLE = "原 KDE 桌面的本地确认连接已失效。"
_DENIED = "KWin 未核实原窗口上的本地设备确认。"
_ERRORS = {
    b"RESOURCE_DENIED": _DENIED,
    b"SESSION_UNAVAILABLE": _UNAVAILABLE,
    b"CANCELLED": "已取消解除急停。",
    b"CAPABILITY_NOT_IMPLEMENTED": "此 KWin 会话缺少可核验的本地确认能力。",
    b"DESKTOP_BUSY": "另一个本地窗口正在确认解除急停。",
    b"DEADLINE_EXCEEDED": "KWin 本地确认已超时。",
}


def validate_context(value, *, checkpoint):
    checkpoint()
    fields = ("displayDevice", "displayInode", "revision")
    if (
        type(value) is not dict
        or set(value) != {*fields, "compositorPid"}
        or type(value["compositorPid"]) is not int
        or not 0 < value["compositorPid"] < 2**31
        or not all(
            type(part) is str
            and 0 < len(part) <= 20
            and part.isascii()
            and part.isdecimal()
            and str(int(part)) == part
            and int(part) < 2**64
            for part in (value[key] for key in fields)
        )
    ):
        raise DeskWeaveError("INVALID_ARGUMENT", "KWin 会话标识无效。")
    return value


def _window_id(context, token):
    try:
        identity = uuid.UUID(token)
    except ValueError as error:
        raise DeskWeaveError("RESOURCE_DENIED", _DENIED) from error
    if not identity.int or str(identity) != token:
        raise DeskWeaveError("RESOURCE_DENIED", _DENIED)
    return (
        f"kde:{context['displayDevice']}:{context['displayInode']}:"
        f"{context['compositorPid']}:{context['revision']}:{identity}"
    )


def check_window_context(context, window_id):
    # The Agent treats non-KDE origins differently. Never let a KDE grant select one.
    if window_id != _window_id(context, window_id.rsplit(":", 1)[-1]):
        raise DeskWeaveError("RESOURCE_DENIED", _DENIED)


def _remote_error(reply):
    if reply.startswith(b"ERROR "):
        code = reply[6:]
        if code in _ERRORS:
            return DeskWeaveError(code.decode("ascii"), _ERRORS[code])
        return DeskWeaveError("RESOURCE_DENIED", _DENIED)
    return None


class NativeWindow(Resource):
    def __init__(self, context, budget):
        self._pid = os.getpid()
        self._thread = threading.current_thread()
        self._peer = (context["compositorPid"], os.geteuid())
        dev, ino = context["displayDevice"], context["displayInode"]
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            sock = self._socket
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            budget.check_time()
            address = f"\0deskweave.kwin.rearm.v1.{dev}.{ino}"
            err = sock.connect_ex(address)
            if err in {errno.ECONNREFUSED, errno.ENOENT}:
                raise DeskWeaveError(
                    "CAPABILITY_NOT_IMPLEMENTED", "当前 KWin 未启用 DeskWeave 本地急停确认组件。"
                )
            if err != 0:
                raise DeskWeaveError("SESSION_UNAVAILABLE", _UNAVAILABLE)
            peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _CREDENTIAL.size)
            if _CREDENTIAL.unpack(peer)[:2] != self._peer:
                raise DeskWeaveError("SESSION_UNAVAILABLE", _UNAVAILABLE)
            reply = self.exchange(b"BIND", budget)
            prefix, sep, token = reply.partition(b" ")
            if prefix != b"BOUND" or not sep or len(token) != 36 or not token.isascii():
                raise DeskWeaveError("RESOURCE_DENIED", _DENIED)
            self.window_id = _window_id(context, token.decode("ascii"))
        except BaseException:
            self.close()
            raise

    def close(self):
        self._socket.close()

    def _receive(self):
        data, ancillary, flags, _ = self._socket.recvmsg(
            128, socket.CMSG_SPACE(_CREDENTIAL.size), socket.MSG_CMSG_CLOEXEC
        )
        trusted = False
        for level, kind, value in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                fds = array.array("i")
                fds.frombytes(value[: len(value) // fds.itemsize * fds.itemsize])
                for fd in fds:
                    os.close(fd)
            elif (
                level == socket.SOL_SOCKET
                and kind == socket.SCM_CREDENTIALS
                and len(value) == _CREDENTIAL.size
            ):
                trusted = _CREDENTIAL.unpack(value)[:2] == self._peer
        if (
            not data
            or not trusted
            or len(ancillary) != 1
            or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
        ):
            raise DeskWeaveError("SESSION_UNAVAILABLE", _UNAVAILABLE)
        return data

    def _send(self, request):
        try:
            size = self._socket.send(request, socket.MSG_NOSIGNAL)
        except OSError as error:
            if error.errno not in {errno.EPIPE, errno.ECONNRESET, errno.ENOTCONN}:
                raise
            # KWin may have already queued its final error before closing.
            try:
                terminal = _remote_error(self._receive())
            except BlockingIOError:
                terminal = None
            if terminal is not None:
                raise terminal from None
            raise DeskWeaveError("SESSION_UNAVAILABLE", _UNAVAILABLE) from error
        if size != len(request):
            raise DeskWeaveError("SESSION_UNAVAILABLE", _UNAVAILABLE)

    def exchange(self, request, budget, checkpoint=None):
        if (
            self._thread is not threading.current_thread()
            or self._pid != os.getpid()
            or self._socket.fileno() == -1
        ):
            raise DeskWeaveError("SESSION_UNAVAILABLE", _UNAVAILABLE)
        poller = select.poll()
        poller.register(self._socket, select.POLLOUT)
        try:
            sent = False
            while True:
                if checkpoint is not None:
                    checkpoint()
                if not poller.poll(math.ceil(budget.check_time() * 1000)):
                    continue
                try:
                    if not sent:
                        self._send(request)
                        sent = True
                        poller.modify(self._socket, select.POLLIN)
                        continue
                    reply = self._receive()
                except BlockingIOError:
                    continue
                budget.check_time()
                error = _remote_error(reply)
                if error is not None:
                    raise error
                return reply
        except OSError as error:
            self.close()
            raise DeskWeaveError("SESSION_UNAVAILABLE", _UNAVAILABLE) from error
        except BaseException:
            # Discard this binding and any outstanding dialog or late reply.
            self.close()
            raise


class Confirmation:
    def __init__(self, window, budget):
        self._window = window
        self._budget = budget
        self.window_id = window.window_id

    def check_foreground(self):
        if self._window.exchange(b"CHECK", self._budget) != b"OK":
            self._window.close()
            raise DeskWeaveError("RESOURCE_DENIED", _DENIED)

    def confirm_rearm(self, expected_generation, checkpoint):
        generation = str(expected_generation).encode("ascii")
        reply = self._window.exchange(b"CONFIRM " + generation, self._budget, checkpoint)
        if reply != b"CONFIRMED " + generation:
            self._window.close()
            raise DeskWeaveError("RESOURCE_DENIED", _DENIED)
        return True
