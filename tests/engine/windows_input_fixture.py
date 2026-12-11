"""Win32 input records and foreground window shared by isolated native tests."""

import ctypes
import json
import os
import subprocess
import tkinter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes


class Keyboard(ctypes.Structure):
    _fields_ = [
        ("key", wintypes.WORD),
        ("scan", wintypes.WORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra", ctypes.c_size_t),
    ]


class Mouse(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("data", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra", ctypes.c_size_t),
    ]


class Payload(ctypes.Union):
    _fields_ = [("keyboard", Keyboard), ("mouse", Mouse)]


class Input(ctypes.Structure):
    _fields_ = [("kind", wintypes.DWORD), ("payload", Payload)]


def native_test_binary(root):
    """Get the test executable Cargo built for this checkout and toolchain."""
    build = subprocess.run(
        [
            "cargo",
            "test",
            "--locked",
            "-p",
            "deskweave-platform-windows",
            "--lib",
            "--no-run",
            "--message-format=json",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    messages = (json.loads(line) for line in build.stdout.splitlines() if line)
    binaries = [
        message["executable"]
        for message in messages
        if message.get("reason") == "compiler-artifact"
        and message["target"]["name"] == "deskweave_platform_windows"
        and message["profile"]["test"]
        and message.get("executable")
    ]
    if len(binaries) != 1:
        raise RuntimeError("Cargo 未返回唯一的 Windows 平台测试程序。")
    return binaries[0]


def input_api():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
    user.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
    user.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user.GetAncestor.restype = wintypes.HWND
    user.GetForegroundWindow.restype = wintypes.HWND
    user.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    user.GetAsyncKeyState.restype = ctypes.c_short
    user.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int)
    user.SendInput.restype = wintypes.UINT
    user.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
    user.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
    user.WindowFromPoint.argtypes = (wintypes.POINT,)
    user.WindowFromPoint.restype = wintypes.HWND
    return user


def foreground_fixture(test, user, title):
    window = tkinter.Tk()
    test.addCleanup(window.destroy)
    window.title(title)
    window.geometry("360x100")
    tkinter.Label(window, text=title).pack(expand=True)
    window.attributes("-topmost", True)
    window.update()
    hwnd = user.GetAncestor(window.winfo_id(), 2)
    test.assertTrue(hwnd)
    window.focus_force()
    user.SetForegroundWindow(hwnd)

    def foreground():
        window.update()
        return user.GetForegroundWindow()

    test._wait_for_hotkey_test(foreground, lambda current: current == hwnd, timeout=40)
    return window, hwnd, foreground


def _ready_rearm_dialog(user, dialog):
    if not dialog:
        return None
    buttons = {key: user.GetDlgItem(dialog, key) for key in (1, 2)}  # IDOK, IDCANCEL
    if all(
        button and user.IsWindowVisible(button) and user.IsWindowEnabled(button)
        for button in buttons.values()
    ):
        return dialog, buttons
    return None


@contextmanager
def drive_rearm_dialog(test, user, owner, *, button_id=None, when_open=None):
    """Inspect the owner's modal dialog and optionally click its visible native button."""
    if button_id is not None:
        from deskweave.transport.native import _windows

        token = wintypes.HANDLE()
        _windows.checked(
            _windows.OpenProcessToken(_windows.GetCurrentProcess(), 8, ctypes.byref(token))
        )
        try:
            test.assertEqual(
                int.from_bytes(_windows.token_info(token, 26).raw, "little"), 0
            )  # TokenUIAccess
        finally:
            _windows.checked(_windows.CloseHandle(token))
    user.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    user.GetWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.GetWindowThreadProcessId.restype = wintypes.DWORD
    user.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user.GetDlgItem.argtypes = (wintypes.HWND, ctypes.c_int)
    user.GetDlgItem.restype = wintypes.HWND
    user.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
    user.IsWindowEnabled.argtypes = (wintypes.HWND,)
    user.IsWindowVisible.argtypes = (wintypes.HWND,)

    def class_name(hwnd):
        value = ctypes.create_unicode_buffer(64)
        if not user.GetClassNameW(hwnd, value, len(value)):
            return ""
        return value.value

    def thread_and_process(hwnd):
        pid = wintypes.DWORD()
        thread = user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return thread, pid.value

    ui_thread, pid = thread_and_process(owner)
    test.assertEqual(pid, os.getpid())

    def modal_window():
        dialog = user.GetForegroundWindow()
        if dialog and user.GetWindow(dialog, 4) == owner:  # GW_OWNER
            if thread_and_process(dialog) == (ui_thread, pid) and class_name(dialog) == "#32770":
                return dialog
        return None

    def drive():
        dialog, buttons = test._wait_for_hotkey_test(
            lambda: _ready_rearm_dialog(user, modal_window()), bool, timeout=12
        )
        for handle in buttons.values():
            test.assertEqual(class_name(handle), "Button")
            test.assertEqual(user.GetAncestor(handle, 2), dialog)
        test.assertEqual(user.GetWindowLongW(buttons[2], -16) & 0x0F, 1)  # BS_DEFPUSHBUTTON
        test.assertEqual(modal_window(), dialog)
        if when_open is not None:
            when_open()
        if button_id is None:
            return

        button = buttons[button_id]
        rect = wintypes.RECT()
        test.assertTrue(user.GetWindowRect(button, ctypes.byref(rect)))
        x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        test.assertEqual(modal_window(), dialog)
        test.assertTrue(user.SetCursorPos(x, y))
        point = wintypes.POINT()
        test.assertTrue(user.GetCursorPos(ctypes.byref(point)))
        test.assertEqual(user.WindowFromPoint(point), button)
        test.assertGreaterEqual(user.GetAsyncKeyState(0x01), 0)
        test.assertEqual(user.GetForegroundWindow(), dialog)
        down = Input(0, Payload(mouse=Mouse(0, 0, 0, 0x02)))
        up = Input(0, Payload(mouse=Mouse(0, 0, 0, 0x04)))
        click = (Input * 2)(down, up)
        count = user.SendInput(2, click, ctypes.sizeof(Input))
        if count == 1:
            user.SendInput(1, ctypes.byref(up), ctypes.sizeof(Input))
        test.assertEqual(count, 2)

    with ThreadPoolExecutor(max_workers=1) as worker:
        driven = worker.submit(drive)
        try:
            yield
        finally:
            driven.result(timeout=15)
