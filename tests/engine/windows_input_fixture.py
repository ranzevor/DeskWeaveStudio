"""Win32 input records and foreground window shared by isolated native tests."""

import ctypes
import tkinter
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
