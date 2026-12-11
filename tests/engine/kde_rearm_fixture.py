"""Test-owned native Wayland windows and controls on the private KWin desktop."""

from __future__ import annotations

import ctypes
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager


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


def _component_peer(stack):
    endpoint = os.stat(os.path.join(os.environ["XDG_RUNTIME_DIR"], os.environ["WAYLAND_DISPLAY"]))
    address = f"\0deskweave.kwin.rearm.v1.{endpoint.st_dev}.{endpoint.st_ino}"
    peer = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
    peer.settimeout(10)
    deadline = time.monotonic() + 5
    while True:
        try:
            peer.connect(address)
            return peer
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def check_rejected_window_peers():
    """Held client handles must not consume KWin admission slots after a rejected BIND."""
    with ExitStack() as clients:
        for _ in range(35):
            peer = _component_peer(clients)
            peer.sendall(b"BIND")
            if peer.recv(128) != b"ERROR RESOURCE_DENIED" or peer.recv(128) != b"":
                raise AssertionError("A rejected window retained a broker connection")


def check_peer_lifetimes():
    """Run with the fixture's original window active on the nested KWin."""

    def bind(clients):
        peer = _component_peer(clients)
        peer.sendall(b"BIND")
        if not peer.recv(128).startswith(b"BOUND "):
            raise AssertionError("Expected the current fixture window to bind")
        return peer

    with ExitStack() as clients:
        original = bind(clients)
        idle = [_component_peer(clients) for _ in range(31)]
        for peer in idle:
            if peer.recv(128) != b"":
                raise AssertionError("An incomplete handshake stayed open")
        original.sendall(b"CHECK")
        if original.recv(128) != b"OK":
            raise AssertionError("An active bound peer expired with incomplete handshakes")
        active = [original] + [bind(clients) for _ in range(31)]
        with foreground_window("DeskWeave refocused window"):
            replacement = bind(clients)
            for peer in active:
                if peer.recv(128) != b"ERROR RESOURCE_DENIED" or peer.recv(128) != b"":
                    raise AssertionError("A revoked peer retained a broker connection")
            replacement.sendall(b"CHECK")
            if replacement.recv(128) != b"OK":
                raise AssertionError("Revoked peers prevented the new foreground binding")


@contextmanager
def keep_fixture_above_prompt(cover_pid):
    import json
    import tempfile

    # Both layers use KWin's OverlayLayer. Keep the test layer above the later internal dialog.
    service = [
        "busctl",
        f"--address={os.environ['DBUS_SESSION_BUS_ADDRESS']}",
        "--json=short",
        "call",
        "org.kde.KWin",
    ]
    api = [*service, "/Scripting", "org.kde.kwin.Scripting"]
    name = "deskweave-private-cover"
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".js", dir=os.environ["XDG_RUNTIME_DIR"], encoding="utf-8"
    ) as script:
        script.write(f"""
const cover = workspace.stackingOrder.find(w => w.pid === {int(cover_pid)});
if (!cover) throw new Error("Missing private test layer");
workspace.windowAdded.connect(w => {{
    if (w.caption === "DeskWeaveStudio · 解除急停") {{
        workspace.constrain(w, cover);
        workspace.raiseWindow(cover);
    }}
}});
""")
        script.flush()
        loaded = subprocess.check_output([*api, "loadScript", "ss", script.name, name], timeout=5)
        script_id = json.loads(loaded)["data"][0]
        if script_id < 0:
            raise AssertionError("The private stacking fixture did not load")
        try:
            subprocess.run(
                [*service, f"/Scripting/Script{script_id}", "org.kde.kwin.Script", "run"],
                check=True,
                timeout=5,
            )
            yield
        finally:
            subprocess.run(
                [*api, "unloadScript", "s", name], check=True, timeout=5, stdout=subprocess.DEVNULL
            )


def check_covered_prompt(generation):
    """Cover the dialog while checking its presentation state."""
    import select

    from tests.engine.wayland_hotkey_fixture import child, session_bus_owner_pid

    compositor = session_bus_owner_pid("org.kde.KWin")
    probe = [
        "/usr/bin/python3",
        "-I",
        __file__,
        "解除急停",
        str(generation),
        str(compositor),
    ]
    with ExitStack() as clients:
        peer = _component_peer(clients)
        peer.sendall(b"BIND")
        if not peer.recv(128).startswith(b"BOUND "):
            raise AssertionError("Expected the test host to retain focus")
        with child(
            ["/usr/bin/python3", "-I", __file__, "--overlay"], stdout=subprocess.PIPE
        ) as cover:
            if (
                not select.select([cover.stdout], [], [], 10)[0]
                or cover.stdout.readline().strip() != b"opaque 640x480"
            ):
                raise AssertionError("The opaque test layer did not fill the nested output")
            with keep_fixture_above_prompt(cover.pid):
                peer.sendall(f"CONFIRM {generation}".encode("ascii"))
                subprocess.run(
                    [*probe, "--covered"], timeout=18, check=True, stdout=subprocess.DEVNULL
                )
        # The same dialog becomes usable after it is drawn on the uncovered output.
        subprocess.run(probe, timeout=18, check=True, stdout=subprocess.DEVNULL)


def opaque_test_overlay():
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
    window.set_name("deskweave-test-cover")
    window.set_accept_focus(False)
    window.add(Gtk.Label(label="DeskWeave isolated display test"))
    css = Gtk.CssProvider()
    css.load_from_data(b"#deskweave-test-cover { background-color: #28546b; color: white; }")
    Gtk.StyleContext.add_provider_for_screen(
        window.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )

    # Access the installed GTK layer-shell C ABI without a second Python typelib dependency.
    lib = ctypes.CDLL("libgtk-layer-shell.so.0")
    ptr = ctypes.c_void_p
    unwrap = ctypes.pythonapi.PyCapsule_GetPointer
    unwrap.argtypes, unwrap.restype = [ctypes.py_object, ctypes.c_char_p], ptr
    handle = unwrap(window.__gpointer__, None)
    lib.gtk_layer_init_for_window.argtypes = [ptr]
    lib.gtk_layer_set_layer.argtypes = [ptr, ctypes.c_int]
    lib.gtk_layer_set_anchor.argtypes = [ptr, ctypes.c_int, ctypes.c_int]
    lib.gtk_layer_set_exclusive_zone.argtypes = [ptr, ctypes.c_int]
    lib.gtk_layer_set_keyboard_mode.argtypes = [ptr, ctypes.c_int]
    lib.gtk_layer_init_for_window(handle)
    lib.gtk_layer_set_layer(handle, 3)  # GTK_LAYER_SHELL_LAYER_OVERLAY
    lib.gtk_layer_set_keyboard_mode(handle, 0)  # GTK_LAYER_SHELL_KEYBOARD_MODE_NONE
    lib.gtk_layer_set_exclusive_zone(handle, -1)
    for edge in range(4):
        lib.gtk_layer_set_anchor(handle, edge, True)
    window.connect("realize", lambda widget: widget.get_window().set_pass_through(True))
    frames = 0

    def mapped(widget, _clock):
        nonlocal frames
        if (
            widget.get_mapped()
            and widget.get_allocated_width() == 640
            and widget.get_allocated_height() == 480
        ):
            frames += 1
            if frames == 4:
                print("opaque 640x480", flush=True)
                return False
        return True

    window.add_tick_callback(mapped)
    window.show_all()
    Gtk.main()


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

    from tests.engine.wayland_hotkey_fixture import focused_wayland_target, session_bus_owner_pid

    compositor = session_bus_owner_pid("org.kde.KWin")

    def interact():
        label = click or "取消"
        data = subprocess.check_output(
            ["/usr/bin/python3", "-I", __file__, label, str(generation), str(compositor)],
            timeout=18,
        )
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


def button_center(label, generation, compositor, *, expect_covered=False):
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi, GLib

    def children(node):
        for index in range(node.get_child_count()):
            child_node = node.get_child_at_index(index)
            if child_node is not None:
                yield child_node
                yield from children(child_node)

    desktop = Atspi.get_desktop(0)
    desktop.set_cache_mask(Atspi.Cache.NONE)
    disabled_since = None
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for index in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(index)
            try:
                if app is None or app.get_process_id() != compositor:
                    continue
            except GLib.Error:
                continue  # A previous test client may have just left the accessibility bus.
            # The host GTK thread waits for confirmation. Only KWin can answer about this dialog.
            for dialog in children(app):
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
                    # KWin enables confirmation after presenting the button's first frame.
                    enabled = button.get_state_set().contains(Atspi.StateType.ENABLED)
                    if expect_covered:
                        if enabled:
                            raise AssertionError(
                                "An opaque layer covered the confirmation when KWin enabled it"
                            )
                        if disabled_since is None:
                            disabled_since = time.monotonic()
                        if time.monotonic() - disabled_since >= 0.4:
                            return
                        continue
                    if not enabled:
                        continue
                    rect = button.get_extents(Atspi.CoordType.SCREEN)
                    if rect.width > 0 and rect.height > 0:
                        print(rect.x + rect.width // 2, rect.y + rect.height // 2, flush=True)
                        return
        time.sleep(0.05)
    raise AssertionError(f"KWin did not expose the {label} button for generation {generation}")


if __name__ == "__main__":
    if sys.argv[1] == "--overlay":
        opaque_test_overlay()
    else:
        button_center(
            sys.argv[1],
            int(sys.argv[2]),
            int(sys.argv[3]),
            expect_covered="--covered" in sys.argv[4:],
        )
