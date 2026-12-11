"""Test-owned native Wayland windows and controls on the private KWin desktop."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager


@contextmanager
def foreground_window(title):
    # The test interpreter and Ubuntu's python3-gi may have different Python ABIs.
    gtk = ctypes.CDLL("libgtk-3.so.0")
    gdk = ctypes.CDLL("libgdk-3.so.0")
    gobject = ctypes.CDLL("libgobject-2.0.so.0")
    ptr = ctypes.c_void_p
    gtk.gtk_init_check.argtypes = [ptr, ptr]
    gtk.gtk_window_new.argtypes = [ctypes.c_int]
    gtk.gtk_window_new.restype = ptr
    gtk.gtk_window_set_title.argtypes = [ptr, ctypes.c_char_p]
    gtk.gtk_window_set_default_size.argtypes = [ptr, ctypes.c_int, ctypes.c_int]
    gtk.gtk_widget_show_all.argtypes = [ptr]
    gtk.gtk_main_iteration_do.argtypes = [ctypes.c_int]
    gtk.gtk_window_is_active.argtypes = [ptr]
    gtk.gtk_window_present.argtypes = [ptr]
    gtk.gtk_widget_destroy.argtypes = [ptr]
    gdk.gdk_display_get_default.restype = ptr
    gdk.gdk_wayland_display_get_type.restype = ctypes.c_size_t
    gobject.g_type_check_instance_is_a.argtypes = [ptr, ctypes.c_size_t]
    if not gtk.gtk_init_check(None, None) or not gobject.g_type_check_instance_is_a(
        gdk.gdk_display_get_default(), gdk.gdk_wayland_display_get_type()
    ):
        raise AssertionError("Expected a native Wayland display in the test process")

    window = gtk.gtk_window_new(0)  # GTK_WINDOW_TOPLEVEL
    gtk.gtk_window_set_title(window, title.encode())
    gtk.gtk_window_set_default_size(window, 360, 180)
    gtk.gtk_widget_show_all(window)

    def flush():
        while gtk.gtk_events_pending():
            gtk.gtk_main_iteration_do(False)

    def focus():
        gtk.gtk_window_present(window)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            flush()
            if gtk.gtk_window_is_active(window):
                return
            time.sleep(0.02)
        raise AssertionError(f"The test window did not gain focus: {title}")

    try:
        focus()
        yield focus
    finally:
        gtk.gtk_widget_destroy(window)
        flush()


def kwin_plugins(command, *args):
    return subprocess.check_output(
        [
            "busctl",
            f"--address={os.environ['DBUS_SESSION_BUS_ADDRESS']}",
            "--json=short",
            command,
            "org.kde.KWin",
            "/Plugins",
            "org.kde.KWin.Plugins",
            *args,
        ],
        timeout=5,
    )


@contextmanager
def interact_with_prompt(display, generation, *, click=None):
    """Click the named button or move focus after the prompt appears on the nested desktop."""
    from concurrent.futures import ThreadPoolExecutor

    from tests.engine.wayland_hotkey_fixture import child, focused_wayland_target

    def interact():
        label = click or "取消"
        with child(
            ["/usr/bin/python3", "-I", __file__, label, str(generation)],
            stdout=subprocess.PIPE,
        ) as reader:
            data, _ = reader.communicate(timeout=18)
            if reader.returncode:
                raise AssertionError(f"Could not locate the {label} button on the private KWin")
        if click is None:
            with display.connect() as keyboard, focused_wayland_target(keyboard) as check_marker:
                check_marker("a")
            return
        x, y = map(int, data.split())
        if not (0 <= x < 640 and 0 <= y < 480):
            raise AssertionError(f"Button is outside the private KWin output: {(x, y)}")
        env = {**os.environ, "DISPLAY": display.display}
        output = subprocess.check_output(["xdotool", "getwindowfocus"], env=env, timeout=5).strip()
        title = subprocess.check_output(["xdotool", "getwindowname", output], env=env, timeout=5)
        if not title.startswith(b"KDE Wayland Compositor"):
            raise AssertionError("The private X server is not focused on the nested compositor")
        subprocess.run(
            ["xdotool", "mousemove", "--window", output, str(x), str(y), "click", "1"],
            env=env,
            timeout=5,
            check=True,
        )

    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(interact)
        try:
            yield
        finally:
            result.result(timeout=25)


def button_center(label, generation):
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    def children(node):
        for index in range(node.get_child_count()):
            child_node = node.get_child_at_index(index)
            if child_node is not None:
                yield child_node
                yield from children(child_node)

    desktop = Atspi.get_desktop(0)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for dialog in children(desktop):
            if dialog.get_name() != "DeskWeaveStudio · 解除急停":
                continue
            controls = list(children(dialog))
            if not any(
                re.search(rf"(?<![0-9]){generation}(?![0-9])", item.get_name() or "")
                for item in controls
            ):
                continue
            for button in controls:
                if button.get_role() != Atspi.Role.PUSH_BUTTON or button.get_name() != label:
                    continue
                rect = button.get_extents(Atspi.CoordType.SCREEN)
                if rect.width > 0 and rect.height > 0:
                    print(rect.x + rect.width // 2, rect.y + rect.height // 2, flush=True)
                    return
        time.sleep(0.05)
    raise AssertionError(f"KWin did not expose the {label} button")


if __name__ == "__main__":
    button_center(sys.argv[1], int(sys.argv[2]))
