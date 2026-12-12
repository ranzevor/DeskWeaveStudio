"""A bounded local X11 connection for one focused host window.

Use a separate connection to avoid changing the toolkit's event masks or
blocking it in Xlib. Check both the client owner and the active RandR output.
"""

from __future__ import annotations

import math
import os
import select
import socket
import stat
import struct
import time
from copy import copy
from struct import pack, unpack_from

from deskweave.errors import DeskWeaveError

_WIDTH, _HEIGHT = 408, 182
_STRUCTURE = 1 << 17
_FOCUS = 1 << 21
_VISIBILITY = 1 << 16
_KEYS_AND_BUTTONS = 0xF
_CW_EVENT_MASK = 1 << 11
_GET_INPUT_FOCUS = 43
_COOKIE = b"MIT-MAGIC-COOKIE-1"


def completion_budget(budget):
    # Finishing a started frame or waiting for release must not extend the
    # original deadline, even if the host control connection has gone away.
    pending = copy(budget)
    pending.cancel = None
    return pending


def denied():
    return DeskWeaveError("RESOURCE_DENIED", "X11 确认窗口的归属、前台或可见状态已变化。")


def unavailable():
    return DeskWeaveError("SESSION_UNAVAILABLE", "本地 X11 桌面连接已失效。")


def _pad(data):
    return data + bytes(-len(data) % 4)


def _authority(number, budget):
    path = os.environ.get("XAUTHORITY") or os.path.join(os.environ.get("HOME", ""), ".Xauthority")
    if not os.path.isabs(path):
        raise denied()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise denied()
        data = file.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise denied()
    offset = 0
    while offset < len(data):
        budget.check_time()
        family = unpack_from(">H", data, offset)[0]
        offset += 2
        fields = []
        for _ in range(4):
            length = unpack_from(">H", data, offset)[0]
            offset += 2
            fields.append(data[offset : offset + length])
            offset += length
        addr, display, name, token = fields
        if (
            (family == 65535 or (family == 256 and addr == os.fsencode(socket.gethostname())))
            and display in (b"", str(number).encode())
            and name == _COOKIE
            and len(token) == 16
            and offset <= len(data)
        ):
            return token
    raise DeskWeaveError("RESOURCE_DENIED", "缺少对应本地 X11 显示的授权。")


def _server(pid):
    # The cookie must not be sent to an arbitrary local program listening on X<n>.
    executable = os.stat(f"/proc/{pid}/exe")
    if executable.st_uid != 0 or executable.st_mode & 0o022:
        raise denied()
    for candidate in ("/usr/lib/xorg/Xorg", "/usr/libexec/Xorg", "/usr/bin/Xorg", "/usr/bin/Xvfb"):
        try:
            if os.path.samestat(executable, os.stat(candidate)):
                return candidate
        except FileNotFoundError:
            continue
    raise denied()


class Display:
    width, height = _WIDTH, _HEIGHT

    def __init__(self, context, xid, budget):
        self.context, self.xid = context, xid
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sequence = 0
        self._frame = None
        self.prompt = None
        self._visible = False
        self._entering_prompt = False
        self._pointer_out = False
        # Remember the focus transition even after input polling must stop.
        self._child_focus = False
        self._can_poll_input = True
        self._cancelled = False
        self._finishing = False
        self._buttons = set()
        try:
            self._open(budget)
            self._request(budget, 2, 0, pack("<III", xid, _CW_EVENT_MASK, _STRUCTURE | _FOCUS))
            self.check(budget)
        except (OSError, struct.error, IndexError) as error:
            self.close()
            raise unavailable() from error
        except BaseException:
            self.close()
            raise

    def close(self):
        self._socket.close()

    def _endpoint(self):
        ctx = self.context
        path = f"/tmp/.X11-unix/X{ctx['displayNumber']}"
        info = os.lstat(path)
        if not stat.S_ISSOCK(info.st_mode) or (
            str(info.st_dev),
            str(info.st_ino),
            str(info.st_ctime_ns),
        ) != (ctx["displayDevice"], ctx["displayInode"], ctx["displayCtimeNs"]):
            raise unavailable()
        return path

    def _open(self, budget):
        ctx = self.context
        sock = self._socket
        sock.setblocking(False)
        sock.connect(self._endpoint())
        peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        self.server_pid, uid, _ = unpack_from("iII", peer)
        if uid not in (0, os.geteuid()) or self.server_pid <= 0:
            raise denied()
        self.server = _server(self.server_pid)
        self._endpoint()
        auth = _authority(ctx["displayNumber"], budget)
        hello = pack("<BxHHHHxx", ord("l"), 11, 0, len(_COOKIE), len(auth))
        self._send(budget, hello + _pad(_COOKIE) + _pad(auth))
        header = self._read(budget, 8)
        if header[0] != 1:
            raise denied()
        setup = header + self._read(budget, 4 * unpack_from("<H", header, 6)[0])
        self._screen(setup, ctx["screen"])
        self._res = self._extension(budget, b"X-Resource")
        version = self._reply(budget, self._res, 0, pack("<BBxx", 1, 2))
        if unpack_from("<HH", version, 8) < (1, 2):
            raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "本地窗口核验需要 X-Resource 1.2。")

    def _extension(self, budget, name):
        reply = self._reply(budget, 98, 0, pack("<Hxx", len(name)) + _pad(name))
        if not reply[8]:
            raise DeskWeaveError(
                "CAPABILITY_NOT_IMPLEMENTED", f"当前 X11 缺少 {name.decode()} 扩展。"
            )
        return reply[9]

    def _output(self, budget):
        # A root image may span unlit areas between monitors. Require one connected
        # output whose untransformed scanout covers the entire current root.
        root = pack("<I", self.root)
        geometry = self._reply(budget, 14, 0, root)
        if unpack_from("<HH", geometry, 16) != self._dimensions:
            raise denied()
        resources = self._reply(budget, self._randr, 25, root)
        timestamp, config, count = unpack_from("<IIH", resources, 8)
        active = None
        for i in range(count):
            crtc = unpack_from("<I", resources, 32 + 4 * i)[0]
            info = self._reply(budget, self._randr, 20, pack("<II", crtc, config))
            x, y, w, h, mode, rotation, outputs = unpack_from("<hhHHIHxxH", info, 12)
            if info[1]:
                raise denied()
            if not mode and not outputs:
                continue
            if (
                active is not None
                or (x, y) != (0, 0)
                or (w, h) != self._dimensions
                or not mode
                or rotation != 1
                or outputs != 1
            ):
                raise denied()
            output = unpack_from("<I", info, 32)[0]
            link = self._reply(budget, self._randr, 9, pack("<II", output, config))
            if link[1] or link[24] or unpack_from("<I", link, 12)[0] != crtc:
                raise denied()
            transform = self._reply(budget, self._randr, 27, pack("<I", crtc))
            identity = (65536, 0, 0, 0, 65536, 0, 0, 0, 65536)
            if len(transform) < 96 or (
                transform[44] and unpack_from("<9i", transform, 48) != identity
            ):
                raise denied()
            active = timestamp, config, crtc, mode, output
        if active is None:
            raise denied()
        return active

    def _screen(self, setup, screen):
        base, mask = unpack_from("<II", setup, 12)
        vendor_len, self._max_words, roots, formats, order = unpack_from("<HHBBB", setup, 24)
        start = 40 + ((vendor_len + 3) & ~3)
        if (
            not base
            or mask & 7 != 7
            or screen >= roots
            or order != 0
            or self._max_words * 4 < 24 + 4 * self.width
            or not any(
                setup[i : i + 3] == b"\x18\x20\x20" for i in range(start, start + 8 * formats, 8)
            )
        ):
            raise denied()
        self._base = base
        pos = start + 8 * formats
        for index in range(screen + 1):
            root = unpack_from("<I", setup, pos)[0]
            width, height = unpack_from("<HH", setup, pos + 20)
            visual, depth, ndepths = unpack_from("<IxxBB", setup, pos + 32)
            pos += 40
            for _ in range(ndepths):
                count = unpack_from("<H", setup, pos + 2)[0]
                pos += 8
                for _ in range(count):
                    spec = unpack_from("<IBxxxIII", setup, pos)
                    if (
                        index == screen
                        and depth == 24
                        and spec == (visual, 4, 0xFF0000, 0xFF00, 0xFF)
                    ):
                        self.root, self._visual = root, visual
                        self._dimensions = width, height
                        return
                    pos += 24
        raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "当前 X11 显示缺少 24 位真彩色窗口。")

    def _wait(self, budget, mask):
        poll = select.poll()
        poll.register(self._socket, mask)
        while not poll.poll(math.ceil(1000 * budget.check_time())):
            pass

    def _read(self, budget, n):
        data = bytearray()
        while len(data) < n:
            budget.check_time()
            try:
                chunk = self._socket.recv(n - len(data))
            except BlockingIOError:
                self._wait(budget, select.POLLIN)
                continue
            if not chunk:
                raise unavailable()
            data.extend(chunk)
        return bytes(data)

    def _send(self, budget, data):
        remaining = memoryview(data)
        while remaining:
            budget.check_time()
            try:
                size = self._socket.send(remaining, socket.MSG_NOSIGNAL)
            except BlockingIOError:
                self._wait(budget, select.POLLOUT)
                continue
            if not size:
                raise unavailable()
            remaining = remaining[size:]
            if remaining and budget.cancel is not None and self.prompt is not None:
                budget = completion_budget(budget)

    def _request(self, budget, opcode, minor, data):
        words = 1 + len(data) // 4
        if words > self._max_words or len(data) % 4:
            raise denied()
        self._send(budget, pack("<BBH", opcode, minor, words) + data)
        self._sequence = (self._sequence + 1) & 0xFFFF

    def _reply(self, budget, opcode, minor=0, data=b""):
        self._request(budget, opcode, minor, data)
        # Do not leave an event, header or reply tail in front of the cleanup
        # queries. A new request still checks the caller's cancellation.
        if budget.cancel is not None and self._child_focus and not self._finishing:
            budget = completion_budget(budget)
        rejection = None
        while True:
            packet = self._read(budget, 32)
            if packet[0] == 1:
                reply_to, words = unpack_from("<HI", packet, 2)
                if reply_to != self._sequence or words > self.width * self.height:
                    self._can_poll_input = False
                    raise denied()
                # Finish this reply before checking held input. A nested request
                # in the event handler would lose the outstanding sequence.
                reply = packet + self._read(budget, 4 * words)
                if not self._finishing and (rejection is not None or self._cancelled):
                    # A refused focus query never reaches _focus. Its reply can
                    # still rule out polling the child during cleanup.
                    if opcode == _GET_INPUT_FOCUS and not self._focus_matches(reply):
                        self._can_poll_input = False
                    if rejection is not None:
                        raise rejection
                    raise DeskWeaveError("CANCELLED", "已取消解除急停。")
                return reply
            try:
                self._event(packet)
            except DeskWeaveError as error:
                # Only fixed-size events can be drained. Real focus changes, X errors
                # and unknown framing end the wait without another request.
                kind = packet[0] & 0x7F
                fixed_event = 2 <= kind <= 34 or kind >= 64
                # The server may have moved focus while an earlier visibility
                # or structure event is still queued ahead of FocusOut/FocusIn.
                child_may_have_focus = self._entering_prompt or self._child_focus
                if not child_may_have_focus or packet[0] in (9, 10) or not fixed_event:
                    self._can_poll_input = False
                    raise
                # Keep the veto, but read through this reply so finish_input can
                # still check for held input while the child retains focus.
                rejection = error

    def _event(self, packet):
        kind = packet[0]
        if self._child_focus and (kind in (2, 3) or (kind in (9, 10) and packet[8] in (1, 2))):
            # Key presses and temporary grabs, including the emergency shortcut,
            # veto confirmation while the child still consumes repeats.
            self._cancelled = True
            return
        if kind in (4, 5) and self.prompt is not None:
            if kind == 4:
                self._buttons.add(packet[1])
            else:
                self._buttons.discard(packet[1])
            return
        if (
            self._entering_prompt
            and packet[8] == 0
            and unpack_from("<H", packet, 2)[0] == self._focus_sequence
        ):
            # With the pointer over the new child, Xorg first removes its
            # pointer focus. NotifyInferior and NotifyAncestor remain mandatory.
            window = unpack_from("<I", packet, 4)[0]
            if (
                kind == 10
                and packet[1] == 5
                and window == self.prompt
                and not self._child_focus
                and not self._pointer_out
            ):
                self._pointer_out = True
                return
            if kind == 10 and packet[1] == 2 and window == self.xid and not self._child_focus:
                self._child_focus = True
                return
            if kind == 9 and packet[1] == 0 and window == self.prompt and self._child_focus:
                self._entering_prompt = False
                return
        if kind == 15 and unpack_from("<I", packet, 4)[0] == self.prompt and packet[8] == 0:
            self._visible = True
            return
        if kind == 19 and unpack_from("<I", packet, 8)[0] == self.prompt:
            return
        if kind == 34:  # MappingNotify is sent to all clients.
            return
        # Includes X errors, synthetic SendEvent, FocusOut, visibility and structure changes.
        raise denied()

    def _focus_matches(self, reply):
        focus = unpack_from("<I", reply, 8)[0]
        expected = self.prompt if self._child_focus else self.xid
        return not self._entering_prompt and focus == expected

    def _focus(self, budget):
        if not self._focus_matches(self._reply(budget, _GET_INPUT_FOCUS)):
            self._can_poll_input = False
            raise denied()
        budget.check_time()

    def _attributes(self, budget, window):
        reply = self._reply(budget, 3, 0, pack("<I", window))
        if unpack_from("<IH", reply, 8) != (self._visual, 1) or reply[26] != 2 or reply[27]:
            raise denied()

    def _coordinates(self, budget, window):
        data = pack("<IIhh", window, self.root, 0, 0)
        reply = self._reply(budget, 40, 0, data)
        if not reply[1]:
            raise denied()
        return unpack_from("<hh", reply, 12)

    def _no_compositor(self, budget):
        name = f"_NET_WM_CM_S{self.context['screen']}".encode("ascii")
        atom = self._reply(budget, 16, 1, pack("<Hxx", len(name)) + _pad(name))[8:12]
        if any(atom) and any(self._reply(budget, 23, 0, atom)[8:12]):
            raise DeskWeaveError(
                "CAPABILITY_NOT_IMPLEMENTED", "当前合成桌面无法核对 X11 确认窗口的最终显示。"
            )

    def check(self, budget):
        try:
            self._endpoint()
            self._focus(budget)
            # XRes QueryClientIds(LocalClientPID) resolves a drawable's creating client.
            # _NET_WM_PID, WM_CLASS and title are writable by other X11 clients.
            ids = self._reply(budget, self._res, 4, pack("<III", 1, self.xid, 2))
            if (
                len(ids) != 48
                or unpack_from("<I", ids, 8)[0] != 1
                or unpack_from("<III", ids, 36) != (2, 4, os.getpid())
            ):
                raise denied()
            self._attributes(budget, self.xid)
            if self.prompt is not None:
                self._no_compositor(budget)
                if self._output(budget) != self._topology:
                    raise denied()
                self._attributes(budget, self.prompt)
                if not self._visible or self._coordinates(budget, self.prompt) != self._position:
                    raise denied()
                tree = self._reply(budget, 15, 0, pack("<I", self.prompt))
                if unpack_from("<IIH", tree, 8) != (self.root, self.xid, 0):
                    raise denied()
            self._focus(budget)
        except (OSError, ValueError, struct.error) as error:
            raise unavailable() from error

    def _held(self, budget):
        pointer = self._reply(budget, 38, 0, pack("<I", self.root))
        if not pointer[1]:
            raise denied()
        keys = self._reply(budget, 44)[8:40]
        budget.check_time()
        return bool(self._buttons or unpack_from("<H", pointer, 24)[0] & 0x1F00 or any(keys))

    def idle(self, budget):
        if self._held(budget):
            raise denied()

    def finish_input(self, budget):
        # A repeat can generate KeyRelease even while QueryKeymap reports a
        # held key. Keep the grab only while this child still has focus.
        if not self._child_focus or not self._can_poll_input:
            return
        self._finishing = True
        try:
            while True:
                self._focus(budget)
                if not self._held(budget):
                    return
                time.sleep(min(0.01, budget.check_time()))
        except (DeskWeaveError, OSError, ValueError, struct.error):
            # Do not replace an actual Agent result or reclaim focus on shutdown.
            return

    def show(self, budget):
        self.check(budget)
        self._no_compositor(budget)
        self._randr = self._extension(budget, b"RANDR")
        version = self._reply(budget, self._randr, 0, pack("<II", 1, 3))
        if unpack_from("<II", version, 8) < (1, 3):
            raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "本地输出核验需要 RandR 1.3。")
        # Any screen, CRTC or output notification invalidates this whole gesture.
        self._request(budget, self._randr, 4, pack("<IHxx", self.root, 7))
        self._topology = self._output(budget)
        self.idle(budget)
        reply = self._reply(budget, 14, 0, pack("<I", self.xid))
        root, _, _, width, height = unpack_from("<IhhHH", reply, 8)
        if reply[1] != 24 or root != self.root or width < self.width or height < self.height:
            raise DeskWeaveError("RESOURCE_DENIED", "原窗口需能完整显示急停确认框。")
        x, y = (width - self.width) // 2, (height - self.height) // 2
        ox, oy = self._coordinates(budget, self.xid)
        self._position = (ox + x, oy + y)
        if not all(
            0 <= p <= limit - size
            for p, size, limit in zip(
                self._position, (self.width, self.height), self._dimensions, strict=True
            )
        ):
            raise denied()
        self.prompt, self._gc = self._base + 1, self._base + 2
        self._request(
            budget,
            1,
            0,
            pack(
                "<IIhhHHHHIII",
                self.prompt,
                self.xid,
                x,
                y,
                self.width,
                self.height,
                0,
                1,
                0,
                _CW_EVENT_MASK,
                _STRUCTURE | _VISIBILITY | _FOCUS | _KEYS_AND_BUTTONS,
            ),
        )
        self._request(budget, 55, 0, pack("<III", self._gc, self.prompt, 0))
        self._request(budget, 8, 0, pack("<I", self.prompt))
        self.check(budget)
        # Blank grab cursor: only the independent position painted from the selected mouse
        # may select a button. Neither XTEST motion nor a server pointer warp can move it.
        bitmap, gc, cursor = self._base + 3, self._base + 4, self._base + 5
        self._request(budget, 53, 1, pack("<IIHH", bitmap, self.prompt, 1, 1))
        self._request(budget, 55, 0, pack("<IIII", gc, bitmap, 4, 0))
        self._request(budget, 70, 0, pack("<IIhhHH", bitmap, gc, 0, 0, 1, 1))
        self._request(budget, 93, 0, pack("<III16x", cursor, bitmap, bitmap))
        grabbed = self._reply(budget, 26, 0, pack("<IHBBIII", self.prompt, 0xC, 1, 1, 0, cursor, 0))
        if grabbed[1] != 0:
            raise DeskWeaveError("DESKTOP_BUSY", "当前 X11 指针已被占用。")
        self.idle(budget)
        self._focus_prompt(budget)
        self.idle(budget)

    def _focus_prompt(self, budget):
        # RevertToParent restores the original client when the prompt is destroyed,
        # without stealing focus back if another window has already taken it.
        self._request(budget, 42, 2, pack("<II", self.prompt, 0))
        self._focus_sequence = self._sequence
        self._entering_prompt = True
        # The server may already be routing keys to the child. Observe the
        # focus transition before cancellation decides whether to wait for release.
        self._focus(completion_budget(budget))
        budget.check_time()

    def paint(self, budget, image):
        stride = self.width * 4
        step = (4 * self._max_words - 24) // stride
        for y in range(0, self.height, step):
            rows = min(step, self.height - y)
            header = pack("<IIHHhhBBxx", self.prompt, self._gc, self.width, rows, 0, y, 0, 24)
            self._request(budget, 72, 2, header + image[y * stride : (y + rows) * stride])
        self.verify(budget, image)
        self._frame = image

    def verify(self, budget, image):
        self.check(budget)
        # A client can manually redirect just this hierarchy without claiming
        # the compositor selection. Check the same rectangle on the root as well.
        for window, x, y in ((self.prompt, 0, 0), (self.root, *self._position)):
            data = pack("<IhhHHI", window, x, y, self.width, self.height, 0xFFFFFF)
            reply = self._reply(budget, 73, 2, data)
            pixels = bytearray(reply[32:])
            if reply[1] != 24 or len(pixels) != len(image):
                raise denied()
            pixels[3::4] = bytes(len(pixels) // 4)
            if pixels != image:
                raise denied()
        self.check(budget)

    def check_origin(self, budget):
        try:
            if self._frame is None:
                self.check(budget)
            else:
                self.verify(budget, self._frame)
                self.idle(budget)
        except (OSError, struct.error, ValueError) as error:
            raise unavailable() from error
