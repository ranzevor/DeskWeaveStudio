"""Controlled Quartz input for a foreground window on a dedicated macOS test desktop."""

import ctypes
from contextlib import ExitStack, contextmanager


def quartz_post_allowed():
    graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    check = graphics.CGPreflightPostEventAccess
    check.argtypes = ()
    check.restype = ctypes.c_bool
    return check()


@contextmanager
def held_quartz_input(window, control):
    graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    core = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    core.CFRelease.argtypes = (ctypes.c_void_p,)
    core.CFRelease.restype = None
    graphics.CGEventSourceCreate.argtypes = (ctypes.c_int32,)
    graphics.CGEventSourceCreate.restype = ctypes.c_void_p
    graphics.CGEventPost.argtypes = (ctypes.c_uint32, ctypes.c_void_p)
    graphics.CGEventPost.restype = None

    with ExitStack() as handles:

        def retain(value):
            if not value:
                raise RuntimeError("Quartz 无法创建测试输入事件或来源。")
            handles.callback(core.CFRelease, value)
            return value

        source = retain(graphics.CGEventSourceCreate(0))  # Current login session.
        if control == "space":
            key = graphics.CGEventCreateKeyboardEvent
            key.argtypes = (ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool)
            key.restype = ctypes.c_void_p
            down = retain(key(source, 0x31, True))
            up = retain(key(source, 0x31, False))
        elif control == "left":

            class Point(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            mouse = graphics.CGEventCreateMouseEvent
            mouse.argtypes = (ctypes.c_void_p, ctypes.c_uint32, Point, ctypes.c_uint32)
            mouse.restype = ctypes.c_void_p
            center = Point(
                window.winfo_rootx() + window.winfo_width() / 2,
                window.winfo_rooty() + window.winfo_height() / 2,
            )
            down = retain(mouse(source, 1, center, 0))  # kCGEventLeftMouseDown
            up = retain(mouse(source, 2, center, 0))  # kCGEventLeftMouseUp
        else:
            raise ValueError(control)
        handles.callback(graphics.CGEventPost, 0, up)
        graphics.CGEventPost(0, down)
        yield
