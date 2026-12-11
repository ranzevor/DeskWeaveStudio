"""Win32 window lifetime, input desktop and modal confirmation owned by the host UI thread."""

from __future__ import annotations

import ctypes as c
import os
import secrets
import struct
from ctypes import wintypes as w

from deskweave.errors import DeskWeaveError
from deskweave.transport.native._windows import KERNEL, PTR, api

_USER = c.WinDLL("user32", use_last_error=True)
_CONTROLS = c.WinDLL("comctl32", use_last_error=True)
_WTS = c.WinDLL("wtsapi32", use_last_error=True)

_WORD = c.c_size_t
_SIGNED_WORD = c.c_ssize_t
_DIALOG = c.WINFUNCTYPE(_SIGNED_WORD, w.HWND, w.UINT, _WORD, _SIGNED_WORD)
_SUBCLASS = c.WINFUNCTYPE(_SIGNED_WORD, w.HWND, w.UINT, _WORD, _SIGNED_WORD, _WORD, _WORD)
GetCurrentThreadId = api(KERNEL, "GetCurrentThreadId", w.DWORD)
GetWindowThreadProcessId = api(_USER, "GetWindowThreadProcessId", w.DWORD, w.HWND, PTR)
GetAncestor = api(_USER, "GetAncestor", w.HWND, w.HWND, w.UINT)
GetWindow = api(_USER, "GetWindow", w.HWND, w.HWND, w.UINT)
GetForegroundWindow = api(_USER, "GetForegroundWindow", w.HWND)
IsWindowVisible = api(_USER, "IsWindowVisible", w.BOOL, w.HWND)
IsWindowEnabled = api(_USER, "IsWindowEnabled", w.BOOL, w.HWND)
GetThreadDesktop = api(_USER, "GetThreadDesktop", w.HANDLE, w.DWORD)
GetUserObjectInformation = api(
    _USER, "GetUserObjectInformationW", w.BOOL, w.HANDLE, c.c_int, PTR, w.DWORD, PTR
)
GetWindowSubclass = api(_CONTROLS, "GetWindowSubclass", w.BOOL, w.HWND, _SUBCLASS, _WORD, PTR)
SetWindowSubclass = api(_CONTROLS, "SetWindowSubclass", w.BOOL, w.HWND, _SUBCLASS, _WORD, _WORD)
RemoveWindowSubclass = api(_CONTROLS, "RemoveWindowSubclass", w.BOOL, w.HWND, _SUBCLASS, _WORD)
DefSubclassProc = api(
    _CONTROLS, "DefSubclassProc", _SIGNED_WORD, w.HWND, w.UINT, _WORD, _SIGNED_WORD
)
DialogBox = api(
    _USER, "DialogBoxIndirectParamW", _SIGNED_WORD, w.HINSTANCE, PTR, w.HWND, _DIALOG, _SIGNED_WORD
)
EndDialog = api(_USER, "EndDialog", w.BOOL, w.HWND, _SIGNED_WORD)
GetDlgItem = api(_USER, "GetDlgItem", w.HWND, w.HWND, c.c_int)
SetFocus = api(_USER, "SetFocus", w.HWND, w.HWND)
GetFocus = api(_USER, "GetFocus", w.HWND)
SetTimer = api(_USER, "SetTimer", _WORD, w.HWND, _WORD, w.UINT, PTR)
GetCurrentInputMessageSource = api(_USER, "GetCurrentInputMessageSource", w.BOOL, PTR)
QuerySession = api(
    _WTS, "WTSQuerySessionInformationW", w.BOOL, w.HANDLE, w.DWORD, c.c_int, PTR, PTR
)
FreeMemory = api(_WTS, "WTSFreeMemory", None, PTR)
WatchSession = api(_WTS, "WTSRegisterSessionNotification", w.BOOL, w.HWND, w.DWORD)
UnwatchSession = api(_WTS, "WTSUnRegisterSessionNotification", w.BOOL, w.HWND)

_WM_ACTIVATE = 0x0006
_WM_KILLFOCUS = 0x0008
_WM_CANCELMODE = 0x001F
_WM_CLOSE = 0x0010
_WM_NCDESTROY = 0x0082
_WM_GETDLGCODE = 0x0087
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_INITDIALOG = 0x0110
_WM_COMMAND = 0x0111
_WM_TIMER = 0x0113
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_CAPTURECHANGED = 0x0215
_WM_WTSSESSION_CHANGE = 0x02B1
_IDOK = 1
_IDCANCEL = 2
_IMO_HARDWARE = 1


def _trusted_activation(message, wparam, device, origin):
    return origin == _IMO_HARDWARE and (
        (message in {_WM_LBUTTONDOWN, _WM_LBUTTONUP} and device in {2, 4, 8, 16})
        or (message in {_WM_KEYDOWN, _WM_KEYUP} and wparam in {13, 32} and device == 1)
    )


def _update_press(pressed, message, wparam, device, origin):
    trusted = _trusted_activation(message, wparam, device, origin)
    gesture = (device, wparam if device == 1 else None)
    if message in {_WM_KEYDOWN, _WM_LBUTTONDOWN}:
        return (gesture if trusted else None), False
    if not trusted or pressed != gesture:
        raise DeskWeaveError("RESOURCE_DENIED", "Windows 未核实解除急停的输入来源。")
    return None, True


def _denied():
    return DeskWeaveError("RESOURCE_DENIED", "解除急停的本地窗口已失效或已失去前台焦点。")


def _unavailable():
    return DeskWeaveError("SESSION_UNAVAILABLE", "当前 Windows 会话或输入桌面不可用。")


class _SessionLevel1(c.Structure):
    # WTSINFOEX_LEVEL1_W through ConnectTime.
    _fields_ = [
        ("id", w.DWORD),
        ("state", c.c_int),
        ("flags", w.LONG),
        ("station", w.WCHAR * 33),
        ("user", w.WCHAR * 21),
        ("domain", w.WCHAR * 18),
        ("logon_time", c.c_int64),
        ("connect_time", c.c_int64),
    ]


class _SessionInfo(c.Structure):
    _fields_ = [("level", w.DWORD), ("data", _SessionLevel1)]


def _active_session(thread):
    receives_input, length = w.BOOL(), w.DWORD()
    desktop = GetThreadDesktop(thread)
    if not (
        desktop
        and GetUserObjectInformation(
            desktop, 6, c.byref(receives_input), c.sizeof(receives_input), c.byref(length)
        )
        and length.value == c.sizeof(receives_input)
        and receives_input.value
    ):
        raise _unavailable()
    buffer = PTR()
    try:
        # WTSSessionInfoEx for the calling process's terminal session.
        if not QuerySession(None, 0xFFFFFFFF, 25, c.byref(buffer), c.byref(length)):
            raise _unavailable()
        if not buffer or length.value < c.sizeof(_SessionInfo):
            raise _unavailable()
        info = c.cast(buffer, c.POINTER(_SessionInfo)).contents
        if info.level != 1 or not info.data.id or info.data.state != 0 or info.data.flags != 1:
            raise _unavailable()
        return (desktop, info.data.id, info.data.logon_time, info.data.connect_time)
    finally:
        if buffer:
            FreeMemory(buffer)


@_SUBCLASS
def _owner_lifetime(hwnd, message, wparam, lparam, subclass_id, _data):
    if message == _WM_NCDESTROY:
        RemoveWindowSubclass(hwnd, _owner_lifetime, subclass_id)
    return DefSubclassProc(hwnd, message, wparam, lparam)


def _dialog_template(generation):
    # Standard DLGTEMPLATE / DWORD-aligned DLGITEMTEMPLATEs in dialog units.
    def text(value):
        return (value + "\0").encode("utf-16-le")

    style = 0x80C80000 | 0x0800 | 0x0080 | 0x0040  # popup, caption, sysmenu, centered, modal, font
    data = bytearray(struct.pack("<IIHhhhhHH", style, 0, 3, 0, 0, 225, 78, 0, 0))
    data += text("DeskWeaveStudio · 解除急停") + struct.pack("<H", 9) + text("Segoe UI")

    def control(style, x, y, width, height, ident, class_atom, label):
        data.extend(bytes(-len(data) % 4))
        data.extend(
            struct.pack("<IIhhhhHHH", style, 0, x, y, width, height, ident, 0xFFFF, class_atom)
        )
        data.extend(text(label) + bytes(2))

    visible_child = 0x50000000
    button = visible_child | 0x10000  # WS_TABSTOP
    control(
        visible_child,
        10,
        9,
        205,
        38,
        0xFFFF,
        0x82,
        f"解除当前桌面的第 {generation} 代急停？解除后可重新申请桌面输入。选择取消将保持锁定。",
    )
    control(button, 99, 53, 56, 16, _IDOK, 0x80, "解除急停")
    control(button | 1, 159, 53, 56, 16, _IDCANCEL, 0x80, "取消")  # BS_DEFPUSHBUTTON
    return c.create_string_buffer(bytes(data))


class NativeWindow:
    def __init__(self, hwnd):
        if type(hwnd) is not int or not 0 < hwnd < 1 << (c.sizeof(PTR) * 8):
            raise _denied()
        self._hwnd = hwnd
        self._thread = GetCurrentThreadId()
        owner_pid = w.DWORD()
        if (
            GetWindowThreadProcessId(hwnd, c.byref(owner_pid)) != self._thread
            or owner_pid.value != os.getpid()
            or GetAncestor(hwnd, 2) != hwnd  # GA_ROOT
        ):
            raise _denied()
        self._cookie = secrets.randbelow(2 ** (c.sizeof(_WORD) * 8) - 1) + 1
        self.window_id = f"win32:{secrets.token_hex(16)}"
        self._session = None
        if self._binding() or not SetWindowSubclass(hwnd, _owner_lifetime, 1, self._cookie):
            raise _denied()

    def _binding(self):
        data = _WORD()
        if GetWindowSubclass(self._hwnd, _owner_lifetime, 1, c.byref(data)):
            return data.value
        return None

    def _check_window(self):
        if (
            not self._cookie
            or GetCurrentThreadId() != self._thread
            or self._binding() != self._cookie
            or GetAncestor(self._hwnd, 2) != self._hwnd
            or not IsWindowVisible(self._hwnd)
        ):
            raise _denied()
        current = _active_session(self._thread)
        if self._session is not None and self._session != current:
            raise _unavailable()
        self._session = current

    def check_foreground(self):
        self._check_window()
        if GetForegroundWindow() != self._hwnd or not IsWindowEnabled(self._hwnd):
            raise _denied()

    def confirm_rearm(self, expected_generation, checkpoint):
        self.check_foreground()
        dialog = None
        affirmative = None
        pressed = None
        dispatching_input = False
        accepted = False
        finished = False
        failure = None
        watching = False

        def finish(result, error=None):
            nonlocal finished, failure
            if not finished:
                finished = True
                failure = error
                EndDialog(dialog, result)

        def check_dialog():
            checkpoint()
            self._check_window()
            if GetForegroundWindow() != dialog or GetWindow(dialog, 4) != self._hwnd:  # GW_OWNER
                raise _denied()

        def approve():
            nonlocal accepted
            check_dialog()
            accepted = True
            finish(_IDOK)

        @_SUBCLASS
        def button_proc(hwnd, message, wparam, lparam, subclass_id, _data):
            nonlocal pressed, dispatching_input
            try:
                if message == _WM_NCDESTROY:
                    RemoveWindowSubclass(hwnd, button_proc, subclass_id)
                if message == _WM_GETDLGCODE and wparam == 13:
                    return DefSubclassProc(hwnd, message, wparam, lparam) | 4  # DLGC_WANTMESSAGE
                if message in {_WM_CANCELMODE, _WM_CAPTURECHANGED, _WM_KILLFOCUS}:
                    pressed = None
                if message in {_WM_LBUTTONDOWN, _WM_LBUTTONUP} or (
                    message in {_WM_KEYDOWN, _WM_KEYUP} and wparam in {13, 32}
                ):
                    source = (w.DWORD * 2)()  # INPUT_MESSAGE_SOURCE: deviceType, originId.
                    device, origin = source if GetCurrentInputMessageSource(source) else (0, 0)
                    next_press, released = _update_press(pressed, message, wparam, device, origin)
                    if message == _WM_KEYDOWN and lparam & (1 << 30) and next_press != pressed:
                        # A key repeat cannot start a press on a newly focused button.
                        next_press = None
                    pressed = next_press
                    if not released:
                        return DefSubclassProc(hwnd, message, wparam, lparam)
                    if message == _WM_KEYUP and wparam == 13:
                        if GetFocus() == hwnd:
                            approve()
                        return 0
                    # The control emits BN_CLICKED synchronously for this verified input.
                    dispatching_input = True
                    try:
                        return DefSubclassProc(hwnd, message, wparam, lparam)
                    finally:
                        dispatching_input = False
                return DefSubclassProc(hwnd, message, wparam, lparam)
            except BaseException as error:
                finish(_IDCANCEL, error)
                return 0

        @_DIALOG
        def dialog_proc(hwnd, message, wparam, lparam):
            nonlocal dialog, affirmative, watching
            try:
                if message == _WM_INITDIALOG:
                    dialog = hwnd
                    affirmative = GetDlgItem(hwnd, _IDOK)
                    if not affirmative or not SetWindowSubclass(affirmative, button_proc, 1, 0):
                        raise _unavailable()
                    watching = bool(WatchSession(hwnd, 0))  # NOTIFY_FOR_THIS_SESSION
                    if not watching or not SetTimer(hwnd, 1, 100, None):
                        raise _unavailable()
                    SetFocus(GetDlgItem(hwnd, _IDCANCEL))
                    return 0
                if message == _WM_NCDESTROY and watching:
                    UnwatchSession(hwnd)
                    watching = False
                if finished or dialog is None:
                    return 0
                if message == _WM_ACTIVATE and wparam & 0xFFFF == 0:  # WA_INACTIVE
                    raise _denied()
                if message == _WM_WTSSESSION_CHANGE:
                    raise _unavailable()
                if message == _WM_TIMER and wparam == 1:
                    check_dialog()
                elif message == _WM_CLOSE or (message == _WM_COMMAND and wparam == _IDCANCEL):
                    raise DeskWeaveError("CANCELLED", "已取消解除急停。")
                elif message == _WM_COMMAND and wparam == _IDOK:
                    if dispatching_input and lparam == affirmative:
                        approve()
                    # Keep an unaccompanied control notification out of the default dialog proc.
                    return 1
                return 0
            except BaseException as error:
                finish(_IDCANCEL, error)
                return 1

        result = DialogBox(None, _dialog_template(expected_generation), self._hwnd, dialog_proc, 0)
        if failure is not None:
            raise failure
        if not accepted or result != _IDOK:
            raise _unavailable()
        self.check_foreground()
        return True

    def close(self):
        if self._cookie:
            if GetCurrentThreadId() != self._thread:
                raise _denied()
            if self._binding() == self._cookie:
                if not RemoveWindowSubclass(self._hwnd, _owner_lifetime, 1):
                    raise _denied()
            self._cookie = None
