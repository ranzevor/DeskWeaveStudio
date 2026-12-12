"""Read one explicitly selected mouse for the lifetime of an X11 rearm prompt."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import select
import stat
import struct
import time
from pathlib import Path

from deskweave.errors import DeskWeaveError

_EVENT = struct.Struct("@llHHi")  # Linux input_event on the supported 64-bit targets.
_CLOCK = 0x400445A0  # EVIOCSCLOCKID
_ID = 0x80084502  # EVIOCGID
_KEYS = 0x80604518  # EVIOCGKEY(96)
_BUTTONS = 0x80604521  # EVIOCGBIT(EV_KEY, 96)
_MOVEMENT = 0x80044522  # EVIOCGBIT(EV_REL, 4)
_DRIVERS = {"xhci_hcd", "ehci-pci", "ohci-pci", "uhci_hcd"}


def _denied():
    return DeskWeaveError("RESOURCE_DENIED", "未核实当前座席的只读物理 USB 鼠标。")


def _local_lost():
    return DeskWeaveError("SESSION_UNAVAILABLE", "X11 本地登录会话或座席已变化。")


class _Seat:
    def __init__(self, display):
        if display.server.endswith("/Xvfb") or os.geteuid() == 0:
            raise _denied()
        self._systemd = ctypes.CDLL("libsystemd.so.0")
        self._server_pid = display.server_pid
        self._number = display.context["displayNumber"]
        self._session = self._text("sd_pid_get_session", 0)
        self.name = self._text("sd_session_get_seat", self._session)
        self.check()

    def _text(self, function, arg):
        value = ctypes.c_void_p()
        if getattr(self._systemd, function)(arg, ctypes.byref(value)) < 0 or not value.value:
            raise _local_lost()
        try:
            return ctypes.string_at(value)
        finally:
            ctypes.CDLL(None).free(value)

    def check(self):
        systemd, session = self._systemd, self._session
        uid, vt = ctypes.c_uint(), ctypes.c_uint()
        try:
            if (
                self._text("sd_pid_get_session", 0) != session
                or self._text("sd_pid_get_session", self._server_pid) != session
                or systemd.sd_session_get_uid(session, ctypes.byref(uid)) < 0
                or uid.value != os.geteuid()
                or systemd.sd_session_is_active(session) != 1
                or systemd.sd_session_is_remote(session) != 0
                or self._text("sd_session_get_type", session) != b"x11"
                or not self.name
                or self._text("sd_session_get_seat", session) != self.name
                or self._text("sd_session_get_display", session).split(b".")[0]
                != f":{self._number}".encode()
                or systemd.sd_session_get_vt(session, ctypes.byref(vt)) < 0
                or not vt.value
                or Path("/sys/class/tty/tty0/active").read_text().strip() != f"tty{vt.value}"
            ):
                raise _local_lost()
        except OSError as error:
            raise _local_lost() from error


def _usb_path(node):
    physical = node.resolve(strict=True)
    if not physical.is_relative_to("/sys/devices") or physical.is_relative_to(
        "/sys/devices/virtual"
    ):
        raise _denied()
    usb = False
    for parent in physical.parents:
        subsystem = (parent / "subsystem").resolve()
        if subsystem == Path("/sys/bus/usb"):
            usb = True
        elif usb and subsystem == Path("/sys/bus/pci"):
            driver = (parent / "driver").resolve(strict=True)
            if (
                driver.parent == Path("/sys/bus/pci/drivers")
                and driver.name in _DRIVERS
                and (parent / "class").read_text().startswith("0x0c03")
            ):
                return physical
            break
    raise _denied()


def _protected_node(path, info):
    if (
        not stat.S_ISCHR(info.st_mode)
        or info.st_uid
        or info.st_mode & stat.S_IWOTH
        or not os.access(path, os.R_OK, effective_ids=True)
        or os.access(path, os.W_OK, effective_ids=True)
    ):
        raise _denied()
    if info.st_gid and info.st_mode & stat.S_IWGRP:
        members = Path("/etc/group").read_bytes().splitlines()
        if not any(
            re.fullmatch(rb"input:[^:]*:" + str(info.st_gid).encode() + rb":.*", line)
            for line in members
        ):
            raise _denied()
    # A pre-existing read-only delegation is enough. No extra writer may inject evdev events.
    try:
        acl = os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
    except OSError as error:
        if error.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
    else:
        if acl[:4] != b"\x02\0\0\0" or (len(acl) - 4) % 8:
            raise _denied()
        for tag, perms, _ in struct.iter_unpack("<HHI", acl[4:]):
            if tag not in (1, 4, 16) and perms & 2:
                raise _denied()


def _identity(path, seat):
    info = path.lstat()
    _protected_node(path, info)
    number = f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}"
    physical = _usb_path(Path("/sys/class/input") / path.name)
    if (physical / "dev").read_text().strip() != number:
        raise _denied()
    data = Path(f"/run/udev/data/c{number}").read_bytes().splitlines()
    properties = dict(
        line[2:].split(b"=", 1) for line in data if line.startswith(b"E:") and b"=" in line
    )
    if (
        properties.get(b"ID_INPUT_MOUSE") != b"1"
        or properties.get(b"ID_SEAT", b"seat0") != seat
        or any(
            b"ID_INPUT_" + kind in properties
            for kind in (b"KEYBOARD", b"JOYSTICK", b"TOUCHPAD", b"TOUCHSCREEN", b"TABLET")
        )
    ):
        raise _denied()
    return info.st_dev, info.st_ino, info.st_rdev, info.st_ctime_ns, physical


class PhysicalPointer:
    def __init__(self, display, device):
        self._display = display
        self._device = Path(device)
        self._fd = None

    def __enter__(self):
        from fcntl import ioctl

        try:
            self.seat = _Seat(self._display)
            self._identity = _identity(self._device, self.seat.name)
            self._fd = os.open(self._device, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            info = os.fstat(self._fd)
            if (info.st_dev, info.st_ino, info.st_rdev, info.st_ctime_ns) != self._identity[:4]:
                raise _denied()
            if struct.unpack("=HHHH", ioctl(self._fd, _ID, bytes(8)))[0] != 3:  # BUS_USB
                raise _denied()
            buttons = int.from_bytes(ioctl(self._fd, _BUTTONS, bytes(96)), "little")
            movement = int.from_bytes(ioctl(self._fd, _MOVEMENT, bytes(4)), "little")
            if buttons & ((1 << 256) - 1) or not buttons & (1 << 272) or movement & 3 != 3:
                raise _denied()
            ioctl(self._fd, _CLOCK, struct.pack("=i", time.CLOCK_MONOTONIC))
            self.idle()
            return self
        except (OSError, AttributeError) as error:
            self.close()
            raise _denied() from error
        except BaseException:
            self.close()
            raise

    def idle(self):
        from fcntl import ioctl

        if any(ioctl(self._fd, _KEYS, bytes(96))):
            raise _denied()

    def check(self):
        self.seat.check()
        try:
            if _identity(self._device, self.seat.name) != self._identity:
                raise _denied()
        except OSError as error:
            raise _denied() from error

    def read(self, interval):
        poll = select.poll()
        poll.register(self._fd, select.POLLIN)
        ready = poll.poll(interval)
        if not ready:
            return ()
        if ready[0][1] != select.POLLIN:
            raise _denied()
        data = os.read(self._fd, 128 * _EVENT.size)
        if not data or len(data) % _EVENT.size:
            raise _denied()
        return _EVENT.iter_unpack(data)

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __exit__(self, *_):
        self.close()
