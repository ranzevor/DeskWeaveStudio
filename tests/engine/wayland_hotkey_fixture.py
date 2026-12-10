"""Private Linux desktop and foreground Wayland window for GlobalShortcuts tests."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


@contextmanager
def child(command, **options):
    process = subprocess.Popen(command, start_new_session=True, **options)
    try:
        yield process
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()


def read_line(process, timeout=10):
    if not select.select([process.stdout], [], [], timeout)[0]:
        raise AssertionError(f"Timed out waiting for {process.args[0]}")
    line = process.stdout.readline()
    if not line:
        raise AssertionError(f"{process.args[0]} exited before responding ({process.poll()})")
    return line.strip()


@contextmanager
def accept_display_probes(listener):
    stopping = threading.Event()
    listener.settimeout(0.1)

    def accept():
        while not stopping.is_set():
            try:
                peer, _ = listener.accept()
            except TimeoutError:
                continue
            peer.close()

    thread = threading.Thread(target=accept)
    thread.start()
    try:
        yield
    finally:
        stopping.set()
        thread.join()


@contextmanager
def private_bus(root, *, system_services=False):
    address = f"unix:path={root}/bus"
    environment = {
        "DBUS_SESSION_BUS_ADDRESS": address,
        "XDG_SESSION_TYPE": "wayland",
        "DESKWEAVE_WAYLAND_BACKEND": "portal",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_CONFIG_DIRS": "/etc/xdg",
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_DATA_DIRS": "/usr/local/share:/usr/share",
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_STATE_HOME": str(root / "state"),
        "HOME": str(root),
    }
    if system_services:
        bus_config = "--session"
    else:
        config = root / "bus.conf"
        config.write_text(
            "<busconfig><type>session</type><listen>unix:tmpdir=/tmp</listen>"
            '<policy context="default">'
            '<allow own="*"/><allow send_destination="*"/><allow receive_sender="*"/>'
            "</policy></busconfig>"
        )
        bus_config = f"--config-file={config}"
    with (
        patch.dict(os.environ, environment),
        child(
            [
                "dbus-daemon",
                bus_config,
                "--nofork",
                "--nopidfile",
                "--print-address",
                f"--address={address}",
            ],
            stdout=subprocess.PIPE,
            bufsize=0,
        ) as daemon,
    ):
        if read_line(daemon).split(b",")[0] != address.encode():
            raise AssertionError("Unexpected test session bus address")
        yield address


@contextmanager
def fault_portal(bus, mode):
    fixture = Path(__file__).with_name("portal_failure_fixture.py")
    with child(
        ["/usr/bin/python3", "-I", fixture, bus, mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        bufsize=0,
    ) as process:
        if read_line(process) != b"READY":
            raise AssertionError("The fault-injection portal did not start")

        def command(value):
            if value in ("wait-bound", "wait-restored"):
                expected = b"BOUND" if value == "wait-bound" else b"RESTORED"
                if read_line(process) != expected:
                    raise AssertionError(f"The portal did not report {expected!r}")
            else:
                process.stdin.write(value.encode() + b"\n")
                if read_line(process) != b"OK":
                    raise AssertionError(
                        "The fault-injection portal did not acknowledge the change"
                    )

        yield command


@contextmanager
def kwin_portal(root):
    from tests.engine.x11_hotkey_fixture import XvfbDisplay, write_authority

    authority = root / "Xauthority"
    write_authority(authority)
    display = XvfbDisplay(authority)
    runtime = root / "wayland"
    runtime.mkdir(mode=0o700)
    config = root / "config/xdg-desktop-portal"
    config.mkdir(parents=True)
    (config / "portals.conf").write_text(
        "[preferred]\ndefault=none\norg.freedesktop.impl.portal.GlobalShortcuts=kde\n"
    )
    apps = root / "data/applications"
    apps.mkdir(parents=True)
    repo = Path(__file__).resolve().parents[2]
    entry = repo / "rust/desktop-agent/data/io.github.ranzevor.DeskWeaveStudio.desktop"
    binary = str(repo / "target/agent-fixture/debug/deskweave-agent")
    quoted = "".join("\\" + c if c in '\\"`$' else c for c in binary).replace("%", "%%")
    subprocess.run(
        [
            "desktop-file-install",
            f"--dir={apps}",
            "--set-key=Exec",
            f'--set-value="{quoted}"',
            entry,
        ],
        check=True,
    )
    try:
        display.start()
        with patch.dict(
            os.environ,
            {
                "DISPLAY": display.display,
                "XAUTHORITY": str(authority),
                "XDG_RUNTIME_DIR": str(runtime),
                "WAYLAND_DISPLAY": "wayland-portal-test",
                "XDG_CURRENT_DESKTOP": "KDE",
                "KDE_SESSION_VERSION": "6",
                "GDK_BACKEND": "wayland",
                "QT_QPA_PLATFORM": "wayland",
                "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
                "LIBGL_ALWAYS_SOFTWARE": "1",
                "LC_ALL": "C.UTF-8",
            },
        ):
            for key in (
                "AT_SPI_BUS_ADDRESS",
                "NO_AT_BRIDGE",
                "WAYLAND_SOCKET",
                "DBUS_STARTER_ADDRESS",
            ):
                os.environ.pop(key, None)
            with (
                private_bus(root, system_services=True),
                child(
                    [
                        "kwin_wayland",
                        "--x11-display",
                        display.display,
                        "--socket",
                        os.environ["WAYLAND_DISPLAY"],
                        "--no-lockscreen",
                    ],
                    env={**os.environ, "QT_QPA_PLATFORM": "xcb"},
                ),
            ):
                focus_kwin_window()
                subprocess.run(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        "org.freedesktop.portal.Desktop",
                        "--object-path",
                        "/org/freedesktop/portal/desktop",
                        "--method",
                        "org.freedesktop.DBus.Properties.Get",
                        "org.freedesktop.portal.GlobalShortcuts",
                        "version",
                    ],
                    stdout=subprocess.DEVNULL,
                    timeout=30,
                    check=True,
                )
                yield display
    finally:
        display.stop()


def focus_kwin_window():
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        windows = subprocess.check_output(
            ["xdotool", "search", "--onlyvisible", "--maxdepth", "1", "--name", ".*"], timeout=3
        )
        for window in windows.splitlines():
            name = subprocess.check_output(["xdotool", "getwindowname", window], timeout=3)
            if name.startswith(b"KDE Wayland Compositor"):
                subprocess.run(["xdotool", "windowfocus", "--sync", window], timeout=5, check=True)
                return
        time.sleep(0.05)
    raise AssertionError("KWin did not map its output on the private Xvfb")


def confirm_portal_dialog():
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    def descendants(node):
        yield node
        for index in range(node.get_child_count()):
            child_node = node.get_child_at_index(index)
            if child_node is not None:
                yield from descendants(child_node)

    desktop = Atspi.get_desktop(0)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for node in descendants(desktop):
            if node.get_name() != "Global Shortcuts Requested":
                continue
            controls = list(descendants(node))
            if not any(button.get_name().strip() == "Ctrl+Shift+F9" for button in controls):
                continue
            for button in controls:
                if (
                    button.get_role() == Atspi.Role.PUSH_BUTTON
                    and button.get_name().replace("&", "") == "OK"
                ):
                    for i in range(button.get_n_actions()):
                        if button.do_action(i):
                            return
        time.sleep(0.05)
    raise AssertionError("KDE's Global Shortcuts approval button was not accessible")


def change_kde_shortcut_to_f10():
    # KDE System Settings updates another application's shortcut through this interface.
    action = "['io.github.ranzevor.DeskWeaveStudio', 'emergency-stop', '', '']"
    ctrl_shift_f10 = 0x04000000 | 0x02000000 | 0x01000039  # Qt::CTRL | SHIFT | Key_F10.
    subprocess.run(
        [
            "gdbus",
            "call",
            "--session",
            "--dest",
            "org.kde.kglobalaccel",
            "--object-path",
            "/kglobalaccel",
            "--method",
            "org.kde.KGlobalAccel.setForeignShortcutKeys",
            action,
            f"[([{ctrl_shift_f10}, 0, 0, 0],)]",  # KGlobalAccel serializes four Qt key strokes.
        ],
        check=True,
        timeout=5,
        stdout=subprocess.DEVNULL,
    )


@contextmanager
def focused_wayland_target(keyboard):
    with child(
        ["/usr/bin/python3", "-I", __file__, "window"], stdout=subprocess.PIPE, bufsize=0
    ) as front:
        if read_line(front) != b"focused":
            raise AssertionError("The native Wayland foreground window did not get focus")

        def check_marker(key):
            keyboard.press_keys(ord(key))
            if read_line(front) != key.encode():
                raise AssertionError(f"The Wayland target did not receive {key}")

        yield check_marker


def target_window():
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, Gtk

    display = Gdk.Display.get_default()
    if display is None or display.__gtype__.name != "GdkWaylandDisplay":
        raise AssertionError("Expected a native Wayland target window")
    window = Gtk.Window(title="DeskWeave shortcut test")
    window.connect("focus-in-event", lambda *_: print("focused", flush=True))

    def marker(_, event):
        name = Gdk.keyval_name(event.keyval)
        if name in ("a", "b"):
            print(name, flush=True)

    window.connect("key-press-event", marker)
    window.fullscreen()
    window.show_all()
    Gtk.main()


if __name__ == "__main__":
    if sys.argv[1:] == ["window"]:
        target_window()
    elif sys.argv[1:] == ["confirm"]:
        confirm_portal_dialog()
