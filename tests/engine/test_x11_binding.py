"""X11 host checks which do not need an interactive desktop or a mouse."""

from __future__ import annotations

import ctypes
import io
import itertools
import os
import struct
import sys
import threading
import unittest
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from deskweave.contracts import validate
from deskweave.engine import _x11_display as x11
from deskweave.engine import _x11_pointer as physical
from deskweave.engine import _x11_prompt as ui
from deskweave.engine._x11_emergency import Confirmation, X11EmergencyWindow, validate_context
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.transport.native._common import Budget
from tests.engine.x11_rearm_fixture import PRESS, RELEASE, TO_ACCEPT, Mouse

_CONTEXT = {
    "displayNumber": 2,
    "screen": 0,
    "displayDevice": "1",
    "displayInode": "123",
    "displayCtimeNs": "1720000000000000000",
    "revision": "53",
}


class PhysicalPointerTests(unittest.TestCase):
    """Simulate only the Linux kernel, file system and login manager interfaces."""

    def setUp(self):
        controller = "/sys/devices/pci0000:00/0000:00:14.0"
        usb = f"{controller}/usb1/1-2"
        self.path = f"{usb}/input/input8/event6"
        self.driver = "xhci_hcd"
        self.vt = "tty7"
        self.udev = b"E:ID_INPUT_MOUSE=1\nE:ID_SEAT=seat0"
        self.info = SimpleNamespace(
            st_mode=0o020660, st_uid=0, st_gid=24, st_dev=4, st_ino=62, st_rdev=71, st_ctime_ns=2
        )
        fixture = self

        class Node(PurePosixPath):
            def lstat(self):
                fixture.assertEqual(str(self), "/dev/input/event6")
                return fixture.info

            def resolve(self, *, strict=False):
                return Node(
                    {
                        "/sys/class/input/event6": fixture.path,
                        f"{usb}/subsystem": "/sys/bus/usb",
                        f"{controller}/subsystem": "/sys/bus/pci",
                        f"{controller}/driver": f"/sys/bus/pci/drivers/{fixture.driver}",
                    }.get(str(self), str(self))
                )

            def read_text(self):
                return {
                    "/sys/class/tty/tty0/active": fixture.vt,
                    f"{controller}/class": "0x0c0330",
                    f"{fixture.path}/dev": "13:70",
                }[str(self)]

            def read_bytes(self):
                return {"/etc/group": b"input:x:24:", "/run/udev/data/c13:70": fixture.udev}[
                    str(self)
                ]

        self.enterContext(patch.object(physical, "Path", Node))
        self.os = Mock(R_OK=4, W_OK=2, O_RDONLY=0, O_NONBLOCK=2048, O_NOFOLLOW=131072)
        self.os.geteuid.return_value = 1234
        self.os.major.return_value, self.os.minor.return_value = 13, 70
        self.os.access.side_effect = lambda _, mode, *, effective_ids: effective_ids and mode == 4
        self.os.getxattr.return_value = struct.pack("<IHHI", 2, 2, 4, 1234)
        self.os.open.return_value = 55
        self.os.fstat.return_value = self.info
        self.enterContext(patch.object(physical, "os", self.os))

        self.systemd = Mock()
        buffers = []

        def write_text(text):
            def fill(_, dest):
                buffers.append(ctypes.create_string_buffer(text))
                ctypes.cast(dest, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(
                    buffers[-1]
                )
                return 0

            return fill

        def write_number(value):
            def fill(_, dest):
                ctypes.cast(dest, ctypes.POINTER(ctypes.c_uint))[0] = value
                return 0

            return fill

        self.systemd.sd_pid_get_session.side_effect = write_text(b"7")
        self.systemd.sd_session_get_seat.side_effect = write_text(b"seat0")
        self.systemd.sd_session_get_display.side_effect = write_text(b":2.0")
        self.systemd.sd_session_get_type.side_effect = write_text(b"x11")
        self.systemd.sd_session_get_uid.side_effect = write_number(1234)
        self.systemd.sd_session_get_vt.side_effect = write_number(7)
        self.systemd.sd_session_is_active.return_value = 1
        self.systemd.sd_session_is_remote.return_value = 0
        self.enterContext(patch.object(physical.ctypes, "CDLL", return_value=self.systemd))
        self.enterContext(patch.object(physical, "time", SimpleNamespace(CLOCK_MONOTONIC=1)))
        self.codes = {
            physical._ID: struct.pack("=HHHH", 3, 0, 0, 0),
            physical._BUTTONS: (1 << 272).to_bytes(96, "little"),
            physical._MOVEMENT: (3).to_bytes(4, "little"),
            physical._KEYS: bytes(96),
            physical._CLOCK: bytes(4),
        }

        def ioctl(fd, code, data):
            self.assertEqual(fd, 55)
            if code == physical._CLOCK:
                self.assertEqual(data, struct.pack("=i", 1))
            return self.codes[code]

        self.ioctl = Mock(side_effect=ioctl)
        self.enterContext(patch.dict(sys.modules, {"fcntl": SimpleNamespace(ioctl=self.ioctl)}))
        display = SimpleNamespace(server="/usr/lib/xorg/Xorg", server_pid=132, context=_CONTEXT)
        self.pointer = physical.PhysicalPointer(display, "/dev/input/event6")

    def test_readonly_mouse_is_checked_until_the_end_of_confirmation(self):
        with self.pointer as pointer:
            pointer.check()
            self.os.open.assert_called_once_with(pointer._device, 2048 | 131072)
            self.ioctl.assert_any_call(55, physical._CLOCK, struct.pack("=i", 1))
            self.os.access.side_effect = lambda *args, **kwargs: False
            with self.assertRaises(DeskWeaveError):
                pointer.check()
        self.os.close.assert_called_once_with(55)

    def test_only_the_active_local_seat_and_original_login_are_accepted(self):
        for field, value in (("sd_session_is_remote", 1), ("sd_session_is_active", 0)):
            with (
                self.subTest(field=field),
                patch.object(self.systemd, field, return_value=value),
                self.assertRaises(DeskWeaveError),
            ):
                self.pointer.__enter__()
        self.vt = "tty1"
        with self.assertRaises(DeskWeaveError):
            self.pointer.__enter__()
        self.vt = "tty7"
        self.pointer._display.context = {**_CONTEXT, "displayNumber": 4}
        with self.assertRaises(DeskWeaveError):
            self.pointer.__enter__()
        self.pointer._display.context = _CONTEXT
        self.os.geteuid.return_value = 777
        with self.assertRaises(DeskWeaveError):
            self.pointer.__enter__()
        self.os.open.assert_not_called()

    def test_virtual_mixed_or_writable_nodes_are_refused_before_open(self):
        for name, replacement in (
            ("driver", "dummy_hcd"),
            ("path", "/sys/devices/virtual/input/input8/event6"),
            ("udev", self.udev + b"\nE:ID_INPUT_KEYBOARD=1"),
            ("udev", b"E:ID_INPUT_MOUSE=1\nE:ID_SEAT=seat1"),
        ):
            with (
                self.subTest(name=name, replacement=replacement),
                patch.object(self, name, replacement),
                self.assertRaises(DeskWeaveError),
            ):
                self.pointer.__enter__()
        with patch.object(self.os, "access", return_value=True), self.assertRaises(DeskWeaveError):
            self.pointer.__enter__()
        self.os.getxattr.return_value = struct.pack("<IHHI", 2, 2, 6, 4321)
        with self.assertRaises(DeskWeaveError):
            self.pointer.__enter__()
        self.os.open.assert_not_called()

    def test_invalid_capability_held_button_or_clock_failure_closes_the_descriptor(self):
        for code, value in (
            (physical._ID, struct.pack("=HHHH", 5, 0, 0, 0)),
            (physical._BUTTONS, ((1 << 272) | (1 << 30)).to_bytes(96, "little")),
            (physical._BUTTONS, bytes(96)),
            (physical._MOVEMENT, bytes(4)),
            (physical._KEYS, (1 << 272).to_bytes(96, "little")),
        ):
            self.os.close.reset_mock()
            with (
                self.subTest(code=code),
                patch.dict(self.codes, {code: value}),
                self.assertRaises(DeskWeaveError),
            ):
                self.pointer.__enter__()
            self.os.close.assert_called_once_with(55)
        self.os.close.reset_mock()
        original = self.ioctl.side_effect

        def clock_failure(fd, code, data):
            if code == physical._CLOCK:
                raise OSError("no monotonic clock")
            return original(fd, code, data)

        self.ioctl.side_effect = clock_failure
        with self.assertRaises(DeskWeaveError):
            self.pointer.__enter__()
        self.os.close.assert_called_once_with(55)


class X11HostTests(unittest.TestCase):
    def test_agent_context_is_closed_and_never_confuses_numbers_with_strings(self):
        uri = "urn:deskweave:agent:1#/$defs/emergency.xorg.context/properties/result"
        validate(uri, _CONTEXT)
        self.assertIs(validate_context(_CONTEXT, checkpoint=lambda: None), _CONTEXT)
        for bad in (
            {**_CONTEXT, "screen": False},
            {**_CONTEXT, "screen": 256},
            {**_CONTEXT, "displayNumber": -1},
            {**_CONTEXT, "displayNumber": 65536},
            {**_CONTEXT, "displayDevice": "00"},
            {**_CONTEXT, "revision": "4.0"},
            {**_CONTEXT, "displayInode": "1\n"},
            {**_CONTEXT, "displayCtimeNs": str(2**64)},
            {**_CONTEXT, "confirmed": True},
            {},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(DeskWeaveError):
                    validate(uri, bad)
                with self.assertRaises(DeskWeaveError):
                    validate_context(bad, checkpoint=lambda: None)
        for key in ("displayDevice", "displayInode", "displayCtimeNs", "revision"):
            for value in (0, 1, 10**19 - 1, 10**19, 2**64 - 2, 2**64 - 1):
                candidate = {**_CONTEXT, key: str(value)}
                validate(uri, candidate)
                validate_context(candidate, checkpoint=lambda: None)
            for value in ("1\n", "01", str(2**64), "9" * 20, str(10**20)):
                candidate = {**_CONTEXT, key: value}
                with self.subTest(key=key, value=value):
                    with self.assertRaises(DeskWeaveError):
                        validate(uri, candidate)
                    with self.assertRaises(DeskWeaveError):
                        validate_context(candidate, checkpoint=lambda: None)

    @unittest.skipIf(sys.platform == "linux", "Linux 上通过独立 Xvfb 验证绑定。")
    def test_other_platforms_do_not_offer_an_x11_grant(self):
        with self.assertRaises(DeskWeaveError) as context:
            Engine.bind_x11_emergency_window(None, None, 15, pointer_device="/dev/input/event1")
        self.assertEqual(context.exception.code, "CAPABILITY_NOT_IMPLEMENTED")

    def test_held_input_and_replaced_or_untrusted_device_deny_confirmation(self):
        for writable in (True, False):
            with self.subTest(writable=writable), self.assertRaises(DeskWeaveError):
                attrs = SimpleNamespace(st_mode=0o020666 if writable else 0o100640, st_uid=0)
                physical._protected_node("/dev/null", attrs)
        with self.assertRaises(DeskWeaveError):
            physical._Seat(SimpleNamespace(server="/usr/bin/Xvfb"))
        mock = physical.PhysicalPointer(None, "/dev/input/event6")
        mock.seat = Mock()
        mock._identity = ("original",)
        with (
            patch.object(physical, "_identity", return_value=("replacement",)),
            self.assertRaises(DeskWeaveError),
        ):
            mock.check()
        with self.assertRaises(DeskWeaveError):
            self._held()

    @staticmethod
    def _held():
        pointer = Mouse()
        pointer.idle = Mock(side_effect=DeskWeaveError("RESOURCE_DENIED", "按住"))
        with patch.object(ui, "_panel"):
            ui.prompt(x11.Display, pointer, 2, Budget(1), lambda: None)

    def test_connection_rejects_wrong_owner_and_synthetic_or_transient_window_events(self):
        display = object.__new__(x11.Display)
        display.xid, display.prompt = 14, 25
        display._child_focus = False
        display._entering_prompt = False
        display._res = 148
        display._endpoint = Mock()
        display._focus = Mock()
        ids = bytearray(48)
        struct.pack_into("<I", ids, 8, 1)
        struct.pack_into("<IIII", ids, 32, 14, 2, 4, os.getpid() + 1)
        display._reply = Mock(return_value=ids)
        with self.assertRaises(DeskWeaveError):
            display.check(Budget(1))
        for event in (10, 18, 17, 21, 22, 15 | 128, 2 | 128, 0):
            with self.subTest(event=event), self.assertRaises(DeskWeaveError):
                display._event(bytes([event]) + bytes(31))
        display._event(struct.pack("<BxxxIB23x", 15, 25, 0))
        self.assertTrue(display._visible)
        with self.assertRaises(DeskWeaveError):
            display._event(struct.pack("<BxxxIB23x", 15, 25, 1))

    def test_only_the_expected_modal_child_focus_transition_is_accepted(self):
        def event(kind, detail, window, mode=0, sequence=17):
            return struct.pack("<BBHIB23x", kind, detail, sequence, window, mode)

        pointer = event(10, 5, 25)
        parent = event(10, 2, 14)
        child = event(9, 0, 25)
        for inside in (False, True):
            display = object.__new__(x11.Display)
            display.xid, display.prompt = 14, 25
            display._focus_sequence = 17
            display._child_focus = display._entering_prompt = display._pointer_out = False
            with self.assertRaises(DeskWeaveError):
                display._event(pointer)
            display._entering_prompt = True
            for invalid in (
                event(10, 0, 14),
                event(10, 2, 14, mode=1),
                event(10, 2, 99),
                event(10, 2, 14, sequence=16),
                event(10, 5, 14),
                event(10, 5, 25, mode=1),
                event(10, 5, 25, sequence=18),
                event(10 | 128, 5, 25),
                child,
            ):
                with self.subTest(inside=inside, event=invalid), self.assertRaises(DeskWeaveError):
                    display._event(invalid)
            if inside:
                display._event(pointer)
                with self.assertRaises(DeskWeaveError):
                    display._event(pointer)
            display._event(parent)
            for invalid in (pointer, parent, event(9, 0, 25, sequence=18), event(9 | 128, 0, 25)):
                with self.assertRaises(DeskWeaveError):
                    display._event(invalid)
            display._event(child)
            self.assertEqual(display._pointer_out, inside)
            self.assertTrue(display._child_focus)
            self.assertFalse(display._entering_prompt)
            display._event(bytes([2]) + bytes(31))
            self.assertTrue(display._cancelled)
            for invalid in (pointer, parent, child):
                with self.assertRaises(DeskWeaveError):
                    display._event(invalid)

    @staticmethod
    def _focused_display():
        display = object.__new__(x11.Display)
        display.root, display.xid, display.prompt = 1, 14, 25
        display._child_focus = display._visible = display._can_poll_input = True
        display._finishing = display._cancelled = display._entering_prompt = False
        display._buttons = set()
        display._max_words, display._sequence = 65535, 0
        display._send = Mock()
        stream = io.BytesIO()

        def reply(sequence, payload):
            stream.write(struct.pack("<BBHI", 1, 1, sequence, len(payload) // 4 - 6) + payload)

        display._read = lambda budget, n: stream.read(n)
        return display, stream, reply

    def test_cancel_drains_the_current_reply_then_waits_out_key_repeat_and_held_clicks(self):
        display, stream, reply = self._focused_display()
        focus = struct.pack("<I20x", 25)
        stream.write(bytes([2, 36]) + bytes(30))
        reply(1, focus)
        # A release and repeated press precede the next poll. The key is still held.
        stream.write(bytes([3, 36]) + bytes(30) + bytes([2, 36]) + bytes(30))
        reply(2, focus)
        reply(3, bytes(24))
        reply(4, bytes(4) + bytes([16]) + bytes(27))
        stream.write(bytes([3, 36]) + bytes(30) + bytes([4, 1]) + bytes(30))
        reply(5, focus)
        reply(6, struct.pack("<16xH6x", 0x100))
        reply(7, bytes(32))
        stream.write(bytes([5, 1]) + bytes(30))
        reply(8, focus)
        reply(9, bytes(24))
        reply(10, bytes(32))
        stream.seek(0)
        with self.assertRaises(DeskWeaveError) as cancelled:
            display._focus(Budget(1))
        self.assertEqual(cancelled.exception.code, "CANCELLED")
        with patch.object(x11.time, "sleep") as sleep:
            display.finish_input(Budget(1))
            self.assertEqual(sleep.call_count, 2)
        self.assertEqual(display._sequence, 10)
        self.assertFalse(display._buttons)
        self.assertFalse(stream.read())
        display._reply = Mock(return_value=bytes(32))
        display.finish_input(Budget(1))
        display._reply.assert_called_once()
        display, _, _ = self._focused_display()
        display._focus = Mock()
        display._held = Mock(return_value=True)
        display.finish_input(Budget(1, _cancelled()))
        display._held.assert_called_once()

    def test_cancellation_finishes_started_x11_frames_before_polling_input(self):
        for when in ("partial", "written", "header", "body", "transfer", "lost", "expired"):
            with self.subTest(when=when):
                self._assert_cancelled_transfer(when)

    def _assert_cancelled_transfer(self, when):
        from deskweave.engine._x11_emergency import confirmation_scope

        display, stream, reply = self._focused_display()
        display.context = _CONTEXT
        del display._send, display._read
        display._socket = Mock()
        sent = bytearray()
        cancel = threading.Event()
        budget = Budget(5, cancel)
        deadline = budget.deadline
        focus = struct.pack("<I20x", display.prompt)
        if when == "transfer":
            display._child_focus = False
            stream.write(struct.pack("<BBHIB23x", 10, 2, 1, display.xid, 0))
            stream.write(struct.pack("<BBHIB23x", 9, 0, 1, display.prompt, 0))
            reply(2, focus)
            start = 3
        else:
            if when == "lost":
                stream.write(struct.pack("<BxxxIB23x", 10, display.prompt, 0))
            reply(1, bytes(32))
            start = 2
        for sequence, held in ((start, 16), (start + 3, 0)):
            reply(sequence, focus)
            reply(sequence + 1, bytes(24))
            reply(sequence + 2, bytes(4) + bytes([held]) + bytes(27))
        stream.seek(0)

        def write(data, _flags):
            if not sent and when in {"partial", "written", "transfer", "lost", "expired"}:
                if when != "expired":
                    cancel.set()
                if when == "partial":
                    data = data[:1]
                if when == "expired":
                    budget.deadline = 0
            sent.extend(data)
            return len(data)

        def read(size):
            if not stream.tell() and when in {"header", "body"}:
                cancel.set()
                if when == "header":
                    size = 3
            return stream.read(size)

        display._socket.send.side_effect = write
        display._socket.recv.side_effect = read
        with (
            patch.object(x11.socket, "MSG_NOSIGNAL", 0, create=True),
            patch.object(x11.time, "sleep") as sleep,
            self.assertRaises(DeskWeaveError) as cancelled,
            confirmation_scope(display, "/dev/input/event0", None, budget),
        ):
            if when == "transfer":
                display._focus_prompt(budget)
            else:
                display._reply(budget, 44)
                display._focus(budget)
        display._socket.close.assert_called_once()
        if when in {"expired", "lost"}:
            code = "RESOURCE_DENIED" if when == "lost" else "DEADLINE_EXCEEDED"
            self.assertEqual(cancelled.exception.code, code)
            if when == "lost":
                self.assertFalse(display._can_poll_input)
            self.assertEqual(bytes(sent), struct.pack("<BBH", 44, 0, 1))
            sleep.assert_not_called()
            return
        self.assertEqual(cancelled.exception.code, "CANCELLED")
        self.assertTrue(cancel.is_set())
        self.assertIs(budget.cancel, cancel)
        self.assertEqual(budget.deadline, deadline)
        poll_focus = struct.pack("<BBH", 43, 0, 1)
        poll_pointer = struct.pack("<BBHI", 38, 0, 2, display.root)
        poll_keys = struct.pack("<BBH", 44, 0, 1)
        if when == "transfer":
            first = struct.pack("<BBHII", 42, 2, 3, display.prompt, 0) + poll_focus
        else:
            first = poll_keys
        self.assertEqual(sent, first + (poll_focus + poll_pointer + poll_keys) * 2)
        sleep.assert_called_once()
        self.assertEqual(stream.read(), b"")

    def test_veto_queued_during_focus_transfer_keeps_only_the_confirmed_child(self):
        for position, state in itertools.product(range(3), ("child", "parent", "lost", "partial")):
            with self.subTest(position=position, state=state):
                display, stream, reply = self._focused_display()
                display._child_focus = False
                handoff = [
                    struct.pack("<BBHIB23x", 10, 2, 1, display.xid, 0),
                    struct.pack("<BBHIB23x", 9, 0, 1, display.prompt, 0),
                ]
                if state == "partial":
                    handoff.pop()
                handoff.insert(position, struct.pack("<BxxxIB23x", 15, display.prompt, 1))
                stream.write(b"".join(handoff))
                if state == "lost":
                    stream.write(struct.pack("<BxxxIB23x", 10, display.prompt, 0))
                focus = struct.pack("<I20x", display.prompt)
                reply(2, struct.pack("<I20x", display.xid) if state == "parent" else focus)
                if state == "child":
                    for index, held in ((3, 16), (6, 0)):
                        reply(index, focus)
                        reply(index + 1, bytes(24))
                        reply(index + 2, bytes([held]) + bytes(31))
                else:
                    # A later focus query would still find the original parent.
                    reply(3, struct.pack("<I20x", display.xid))
                stream.seek(0)
                budget = Budget(2)
                with self.assertRaises(DeskWeaveError) as refused:
                    display._focus_prompt(budget)
                self.assertEqual(refused.exception.code, "RESOURCE_DENIED")
                with patch.object(x11.time, "sleep") as sleep:
                    display.finish_input(budget)
                requests = [call.args[1][0] for call in display._send.call_args_list]
                if state == "child":
                    self.assertEqual(requests, [42, 43, 43, 38, 44, 43, 38, 44])
                    sleep.assert_called_once()
                    self.assertEqual(stream.read(), b"")
                else:
                    self.assertEqual(requests, [42, 43])
                    self.assertFalse(display._can_poll_input)
                    sleep.assert_not_called()

    def test_window_changes_veto_confirmation_but_preserve_held_input_checks(self):
        changes = (
            struct.pack("<BxxxIB23x", 15, 25, 1),  # Partially obscured.
            struct.pack("<BxxxIB23x", 15, 25, 2),
            struct.pack("<BxxxII20x", 22, 14, 14),
            struct.pack("<BxxxII20x", 22, 25, 25),
            bytes([90]) + bytes(31),  # Display extension event.
            bytes([2 | 128, 36]) + bytes(30),
        )
        for change, stage in itertools.product(changes, ("alone", "after_key", "finishing")):
            with self.subTest(event=change, stage=stage):
                display, stream, reply = self._focused_display()
                if stage != "alone":
                    stream.write(bytes([2, 36]) + bytes(30))
                if stage != "finishing":
                    stream.write(change)
                    # Restoring visibility must not undo the veto.
                    stream.write(struct.pack("<BxxxIB23x", 15, 25, 0))
                reply(1, bytes(32))  # QueryKeymap includes eight bytes beyond the header.
                if stage == "finishing":
                    stream.write(change)
                focus = struct.pack("<I20x", display.prompt)
                reply(2, focus)
                reply(3, bytes(24))
                reply(4, bytes(4) + bytes([16]) + bytes(27))
                stream.write(bytes([3, 36]) + bytes(30))
                reply(5, focus)
                reply(6, bytes(24))
                reply(7, bytes(32))
                stream.seek(0)
                with self.assertRaises(DeskWeaveError) as rejected:
                    display._reply(Budget(1), 44)
                expected = "CANCELLED" if stage == "finishing" else "RESOURCE_DENIED"
                self.assertEqual(rejected.exception.code, expected)
                with patch.object(x11.time, "sleep") as sleep:
                    display.finish_input(Budget(1))
                    sleep.assert_called_once()
                requests = [call.args[1][0] for call in display._send.call_args_list]
                self.assertEqual(requests, [44, 43, 38, 44, 43, 38, 44])
                self.assertFalse(stream.read())

    def test_focus_loss_and_protocol_errors_stop_input_checks_immediately(self):
        for packet in (
            struct.pack("<BxxxIB23x", 10, 25, 0),  # FocusOut.
            struct.pack("<BBH4xI20x", 1, 1, 1, 14),  # Focus now belongs to the parent.
            bytes(32),  # X error.
            bytes([35]) + bytes(31),  # Unsupported generic event.
            struct.pack("<BBHI24x", 1, 1, 2, 0),  # Wrong reply sequence.
        ):
            with self.subTest(packet=packet):
                display, stream, reply = self._focused_display()
                stream.write(packet)
                reply(1, struct.pack("<I20x", display.prompt))
                stream.seek(0)
                with self.assertRaises(DeskWeaveError) as denied:
                    display._focus(Budget(1))
                self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
                display.finish_input(Budget(1))
                self.assertTrue(display._child_focus)
                self.assertFalse(display._entering_prompt)
                display._send.assert_called_once()
                self.assertEqual(stream.tell(), 32)

    def test_single_unscaled_output_covers_the_current_root_and_cannot_change(self):
        display = object.__new__(x11.Display)
        display._randr = 142
        display.root, display._dimensions = 17, (640, 480)
        geometry, resources, info, link, transform = (bytearray(n) for n in (32, 40, 36, 36, 96))
        struct.pack_into("<HH", geometry, 16, 640, 480)
        struct.pack_into("<IIH", resources, 8, 10, 12, 1)
        struct.pack_into("<II", resources, 32, 100, 101)
        struct.pack_into("<hhHHIHxxHxxI", info, 12, 0, 0, 640, 480, 20, 1, 1, 99)
        struct.pack_into("<I", link, 12, 100)
        transform[44] = 1
        struct.pack_into("<9i", transform, 48, 65536, 0, 0, 0, 65536, 0, 0, 0, 65536)
        ids = bytearray(48)
        struct.pack_into("<I", ids, 8, 1)
        struct.pack_into("<IIII", ids, 32, 14, 2, 4, os.getpid())

        def reply(_, opcode, minor, data):
            return {
                (14, 0): geometry,
                (142, 25): resources,
                (142, 20): info,
                (142, 9): link,
                (142, 27): transform,
                (147, 4): ids,
            }[opcode, minor]

        display._reply = reply
        display._topology = display._output(Budget(1))
        self.assertEqual(display._topology, (10, 12, 100, 20, 99))
        for target, offset, value in (
            (geometry, 16, 0),
            (resources, 16, 0),
            (resources, 16, 2),
            (info, 1, 1),
            (info, 12, 1),
            (info, 18, 0),
            (info, 24, 2),
            (info, 28, 2),
            (link, 12, 0),
            (link, 24, 1),
            (transform, 50, 2),
        ):
            original = target[offset]
            target[offset] = value
            with self.subTest(offset=offset, value=value), self.assertRaises(DeskWeaveError):
                display._output(Budget(1))
            target[offset] = original
        display.xid, display.prompt, display._res = 14, 25, 147
        display._endpoint = display._focus = display._no_compositor = display._attributes = Mock()
        resources[12] += 1
        with self.assertRaises(DeskWeaveError):
            display.check(Budget(1))
        display._entering_prompt = display._child_focus = False
        with self.assertRaises(DeskWeaveError):
            display._event(bytes([90]) + bytes(31))

    def test_frame_damage_and_malformed_response_do_not_count_as_presentation(self):
        display = object.__new__(x11.Display)
        display.width = display.height = display.prompt = 1
        display.root, display._position = 17, (21, 56)
        display._focus = Mock()
        display.check = Mock()
        for data in (b"\x01\x18" + bytes(31), b"\x01\x18" + bytes(30) + b"\x01\0\0\0"):
            with self.subTest(data=data), self.assertRaises(DeskWeaveError):
                display._reply = Mock(return_value=data)
                display.verify(Budget(1), bytes(4))
        header = b"\x01\x18" + bytes(30)
        display._reply = Mock(side_effect=[header + bytes(4), header + b"\x11\0\0\0"])
        with self.assertRaises(DeskWeaveError):
            display.verify(Budget(1), bytes(4))
        self.assertEqual(
            [struct.unpack("<IhhHHI", call.args[3]) for call in display._reply.call_args_list],
            [(1, 0, 0, 1, 1, 0xFFFFFF), (17, 21, 56, 1, 1, 0xFFFFFF)],
        )
        display._reply = Mock(return_value=header + bytes(4))
        display.verify(Budget(1), bytes(4))
        display._sequence = 10
        display._request = Mock()
        display._read = Mock(return_value=struct.pack("<BBHI24x", 1, 24, 10, 2000000))
        with self.assertRaises(DeskWeaveError):
            display._reply = x11.Display._reply.__get__(display)
            display._reply(Budget(1), 73)
        display._read.assert_called_once()

    def test_window_thread_and_generation_are_rechecked_before_prompt(self):
        display = Mock(context=_CONTEXT, xid=31)
        agent = Mock()
        agent.emergency_status.return_value = {
            "state": "locked",
            "generation": 5,
            "requiresManualTakeover": False,
            "cleanup": "succeeded",
        }
        window = X11EmergencyWindow(None, None, display, agent, None, "/dev/input/event6")
        window._thread = threading.Thread()
        with self.assertRaises(DeskWeaveError):
            window.confirm_rearm(5)
        confirmation = Confirmation(display, "/dev/input/event6", agent, Budget(1))
        with (
            patch("deskweave.engine._x11_emergency.PhysicalPointer") as factory,
            self.assertRaises(DeskWeaveError),
        ):
            confirmation.confirm_rearm(4, lambda: None)
        factory.assert_not_called()
        with self.assertRaises(DeskWeaveError) as revoked:
            confirmation.confirm_rearm(5, Budget(1, _cancelled()).check)
        self.assertEqual(revoked.exception.code, "CANCELLED")

    def test_independent_cursor_only_accepts_a_complete_rendered_physical_gesture(self):
        display = Mock(width=x11.Display.width, height=x11.Display.height)
        panel = Image.new("RGB", (display.width, display.height))
        now = itertools.count(1000, 20).__next__
        self.enterContext(patch.object(ui, "_now", now))
        self.enterContext(patch.object(Mouse, "now", staticmethod(now)))
        for frames, accepted in (
            ((PRESS, RELEASE), False),
            ((TO_ACCEPT, PRESS, RELEASE), True),
        ):
            with self.subTest(accepted=accepted), patch.object(ui, "_panel", return_value=panel):
                result = ui.prompt(display, Mouse(*frames), 77, Budget(1), lambda: None)
                self.assertIs(result, accepted)
        self.assertEqual(display.idle.call_count, 2)
        for frames in (
            (TO_ACCEPT, RELEASE),
            (TO_ACCEPT + PRESS, RELEASE),
            (TO_ACCEPT, PRESS, PRESS),
            (TO_ACCEPT, PRESS, [(2, 0, -180)]),
            (TO_ACCEPT, PRESS, [(0, 3, 0)]),
            (TO_ACCEPT, [(1, 273, 1)]),
            (TO_ACCEPT, PRESS, [(1, 272, 2)]),
            (TO_ACCEPT, PRESS, [(2, 0, 2)] + RELEASE),
        ):
            with (
                self.subTest(frames=frames),
                patch.object(ui, "_panel", return_value=panel),
                self.assertRaises(DeskWeaveError),
            ):
                ui.prompt(display, Mouse(*frames), 77, Budget(1), lambda: None)
        self.assertEqual(display.idle.call_count, 2)

    def test_repaint_keeps_physical_motion_queued_in_the_next_read(self):
        def setup(pressed):
            gesture = ui._Gesture(x11.Display)
            gesture.painted(100)
            gesture.event((0, 110, 2, 0, 190), 115)
            gesture.painted(120)
            if pressed:
                gesture.event((0, 130, 1, 272, 1), 135)
            gesture.event((0, 140, 2, 0, 2), 145)
            gesture.painted(160)
            return gesture

        # A repaint finishes at 160. The next read starts with motion from 150.
        for dx in (-190, -82, 85):
            gesture = setup(True)
            with self.subTest(dx=dx), self.assertRaises(DeskWeaveError):
                gesture.event((0, 150, 2, 0, dx), 180)
                gesture.event((0, 170, 1, 272, 0), 180)
                gesture.event((0, 170, 0, 0, 0), 180)
            self.assertFalse(gesture.ready)

        for pressed in (True, False):
            gesture = setup(pressed)
            gesture.event((0, 150, 2, 0, -81), 180)
            self.assertEqual(gesture.x, 218)
            self.assertTrue(gesture.dirty)
            with self.subTest(pressed=pressed), self.assertRaises(DeskWeaveError):
                gesture.event((0, 170, 1, 272, int(not pressed)), 180)

        for dx in (-81, 84):
            gesture = setup(True)
            gesture.event((0, 150, 2, 0, dx), 165)
            gesture.painted(170)
            gesture.event((0, 175, 1, 272, 0), 180)
            gesture.event((0, 175, 0, 0, 0), 180)
            self.assertEqual(gesture.x, 299 + dx)
            self.assertTrue(gesture.ready and gesture.result)

        for pressed in (True, False):
            gesture = setup(pressed)
            with self.subTest(pressed=pressed), self.assertRaises(DeskWeaveError):
                gesture.event((0, 150, 1, 272, int(not pressed)), 170)

    def test_input_before_presentation_future_and_reversed_timestamps_are_rejected(self):
        for timestamp in (99, 100, 151):
            gesture = ui._Gesture(x11.Display)
            gesture.painted(100)
            with self.subTest(timestamp=timestamp), self.assertRaises(DeskWeaveError):
                gesture.event((0, timestamp, 1, 272, 1), 150)
        gesture = ui._Gesture(x11.Display)
        gesture.painted(100)
        gesture.event((0, 130, 1, 272, 1), 150)
        with self.assertRaises(DeskWeaveError):
            gesture.event((0, 129, 1, 272, 0), 150)


def _cancelled():
    event = threading.Event()
    event.set()
    return event
