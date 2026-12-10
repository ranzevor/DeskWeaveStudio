"""Authenticated Xvfb display and a separate X11 client for the Linux shortcut tests."""

from __future__ import annotations

import ctypes as c
import os
import select
import struct
import subprocess
from contextlib import contextmanager, nullcontext


def write_authority(path):
    fields = (b"", b"", b"MIT-MAGIC-COOKIE-1", os.urandom(16))
    record = struct.pack(">H", 0xFFFF)  # FamilyWild permits Xvfb to choose its own display number.
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(record + b"".join(struct.pack(">H", len(value)) + value for value in fields))


class XvfbDisplay:
    def __init__(self, authority):
        self.authority = authority
        self.display = None
        self.process = None

    def start(self):
        read_fd, write_fd = os.pipe()
        try:
            try:
                command = ["Xvfb", "-displayfd", str(write_fd)]
                if self.display is not None:
                    command.append(self.display)
                self.process = subprocess.Popen(
                    [
                        *command,
                        "-screen",
                        "0",
                        "640x480x24",
                        "-noreset",
                        "-nolisten",
                        "tcp",
                        "-auth",
                        self.authority,
                    ],
                    pass_fds=(write_fd,),
                    stdin=subprocess.DEVNULL,
                )
            finally:
                os.close(write_fd)
            if not select.select([read_fd], [], [], 10)[0]:
                raise AssertionError("Xvfb did not report a private display")
            number = os.read(read_fd, 32).strip()
            if not number.isdigit():
                raise AssertionError(f"Xvfb failed to start (exit={self.process.poll()})")
            display = f":{int(number)}"
            if self.display is not None and self.display != display:
                raise AssertionError("Xvfb did not restart on the same display")
            self.display = display
        finally:
            os.close(read_fd)

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
                raise
            finally:
                self.process = None

    @contextmanager
    def connect(self):
        client = X11Client(self.display)
        try:
            yield client
        finally:
            client.x11.XCloseDisplay(client.connection)


class X11Client:
    def __init__(self, display):
        self.x11 = c.CDLL("libX11.so.6")
        self.xtest = c.CDLL("libXtst.so.6")
        pointer, window, integer = c.c_void_p, c.c_ulong, c.c_int
        functions = (
            (self.x11.XOpenDisplay, pointer, c.c_char_p),
            (self.x11.XCloseDisplay, integer, pointer),
            (self.x11.XDefaultRootWindow, window, pointer),
            (self.x11.XKeysymToKeycode, c.c_ubyte, pointer, c.c_ulong),
            (
                self.x11.XCreateSimpleWindow,
                window,
                pointer,
                window,
                integer,
                integer,
                c.c_uint,
                c.c_uint,
                c.c_uint,
                window,
                window,
            ),
            (self.x11.XMapWindow, integer, pointer, window),
            (self.x11.XSetInputFocus, integer, pointer, window, integer, c.c_ulong),
            (self.x11.XGetInputFocus, integer, pointer, c.POINTER(window), c.POINTER(integer)),
            (
                self.x11.XGrabKey,
                integer,
                pointer,
                integer,
                c.c_uint,
                window,
                integer,
                integer,
                integer,
            ),
            (self.x11.XSync, integer, pointer, integer),
            (
                self.x11.XGrabKeyboard,
                integer,
                pointer,
                window,
                integer,
                integer,
                integer,
                c.c_ulong,
            ),
            (self.x11.XUngrabKeyboard, integer, pointer, c.c_ulong),
            (
                self.x11.XkbSetIgnoreLockMods,
                integer,
                pointer,
                c.c_uint,
                c.c_uint,
                c.c_uint,
                c.c_uint,
                c.c_uint,
            ),
            (self.x11.XkbLockModifiers, integer, pointer, c.c_uint, c.c_uint, c.c_uint),
            (self.xtest.XTestFakeKeyEvent, integer, pointer, c.c_uint, integer, c.c_ulong),
            (self.xtest.XTestFakeButtonEvent, integer, pointer, c.c_uint, integer, c.c_ulong),
        )
        for function, result, *args in functions:
            function.restype = result
            function.argtypes = args
        self.connection = self.x11.XOpenDisplay(display.encode("ascii"))
        if not self.connection:
            raise AssertionError("Could not open the private Xvfb display")
        self.root = self.x11.XDefaultRootWindow(self.connection)

    def _keycode(self, keysym):
        keycode = self.x11.XKeysymToKeycode(self.connection, keysym)
        if not keycode:
            raise AssertionError(f"The Xvfb test keyboard has no keycode for {keysym:#x}")
        return keycode

    def focus_window(self):
        window = self.x11.XCreateSimpleWindow(self.connection, self.root, 0, 0, 100, 100, 0, 0, 0)
        self.x11.XMapWindow(self.connection, window)
        self.x11.XSetInputFocus(self.connection, window, 2, 0)
        self.x11.XSync(self.connection, False)
        return window

    def focused_window(self):
        window, revert = c.c_ulong(), c.c_int()
        self.x11.XGetInputFocus(self.connection, c.byref(window), c.byref(revert))
        return window.value

    def reserve_shortcut(self):
        control_alt_mask = (1 << 2) | (1 << 3)  # Xvfb's default Control and Mod1 modifiers.
        self.x11.XGrabKey(
            self.connection, self._keycode(0xFF13), control_alt_mask, self.root, False, 1, 1
        )
        self.x11.XSync(self.connection, False)

    def ignore_locked_mod4(self):
        keyboard, mod4 = 0x100, 1 << 6  # XkbUseCoreKbd and Mod4Mask.
        if not self.x11.XkbSetIgnoreLockMods(self.connection, keyboard, mod4, mod4, 0, 0):
            raise AssertionError("Could not configure IgnoreLockMods on the private Xvfb")
        if not self.x11.XkbLockModifiers(self.connection, keyboard, mod4, mod4):
            raise AssertionError("Could not lock Mod4 on the private Xvfb")
        self.x11.XSync(self.connection, False)

    @contextmanager
    def grab_keyboard(self, window):
        if self.x11.XGrabKeyboard(self.connection, window, False, 1, 1, 0) != 0:
            raise AssertionError("The foreground fixture could not grab the Xvfb keyboard")
        try:
            yield
        finally:
            self.x11.XUngrabKeyboard(self.connection, 0)
            self.x11.XSync(self.connection, False)

    def _send_key(self, keycode, down):
        if not self.xtest.XTestFakeKeyEvent(self.connection, keycode, down, 0):
            raise AssertionError("XTEST could not send the shortcut on the private display")

    def press_keys(self, *keysyms):
        keycodes = [self._keycode(symbol) for symbol in keysyms]
        for code in keycodes:
            self._send_key(code, True)
        for code in reversed(keycodes):
            self._send_key(code, False)
        self.x11.XSync(self.connection, False)

    @contextmanager
    def hold_key(self, keysym):
        keycode = self._keycode(keysym)
        self._send_key(keycode, True)
        try:
            self.x11.XSync(self.connection, False)
            yield
        finally:
            self._send_key(keycode, False)
            self.x11.XSync(self.connection, False)

    @contextmanager
    def hold_button(self, button):
        send = self.xtest.XTestFakeButtonEvent
        if not send(self.connection, button, True, 0):
            raise AssertionError("XTEST could not press the button on the private display")
        try:
            self.x11.XSync(self.connection, False)
            yield
        finally:
            if not send(self.connection, button, False, 0):
                raise AssertionError("XTEST could not release the button on the private display")
            self.x11.XSync(self.connection, False)

    @contextmanager
    def hold_shortcut_modifiers(self):
        keys = [self._keycode(symbol) for symbol in (0xFFE3, 0xFFE9)]  # Control and Alt.
        try:
            for key in keys:
                self._send_key(key, True)
            self.x11.XSync(self.connection, False)
            yield
        finally:
            for key in reversed(keys):
                self._send_key(key, False)
            self.x11.XSync(self.connection, False)

    def press_shortcut(self, *, caps_lock=False, modifiers_held=False):
        if caps_lock:
            caps = self._keycode(0xFFE5)
            self._send_key(caps, True)
            self._send_key(caps, False)
        with nullcontext() if modifiers_held else self.hold_shortcut_modifiers():
            pause = self._keycode(0xFF13)
            self._send_key(pause, True)
            self._send_key(pause, False)
            self.x11.XSync(self.connection, False)
