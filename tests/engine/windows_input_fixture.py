"""Win32 input records and foreground window shared by isolated native tests."""

import ctypes
import json
import subprocess
import tkinter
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


@contextmanager
def handoff_inputs(test, user):
    """Recover the live test's inputs after the child has exited, including forced termination."""
    releases = {
        0x76: Input(1, Payload(keyboard=Keyboard(0x76, 0, 2))),  # F7
        0x86: Input(1, Payload(keyboard=Keyboard(0x86, 0, 2))),  # F23
        0x04: Input(0, Payload(mouse=Mouse(0, 0, 0, 0x40))),  # Middle
        0x06: Input(0, Payload(mouse=Mouse(0, 0, 2, 0x100))),  # X2
    }

    def pressed():
        return [key for key in releases if user.GetAsyncKeyState(key) < 0]

    test.assertFalse(pressed(), "测试开始时已有交接用键或鼠标按钮按住。")
    try:
        yield
        test.assertFalse(pressed(), "测试子进程退出后仍有交接输入按住。")
    except BaseException:
        # A down submitted by the terminated child may still be ahead of us in the input queue.
        # Queue an up for every input this fixture could own, even if the async state is still up.
        pending = releases.copy()

        def queue_releases():
            for key, event in list(pending.items()):
                if user.SendInput(1, ctypes.byref(event), ctypes.sizeof(Input)) == 1:
                    del pending[key]
            return not pending

        test._wait_for_hotkey_test(queue_releases, bool)
        test._wait_for_hotkey_test(pressed, lambda held: not held)
        raise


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
