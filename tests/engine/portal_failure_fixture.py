"""GlobalShortcuts service double for permission, signal routing and session-loss tests."""

from __future__ import annotations

import sys


def main(address, initial):
    import dbus
    import dbus.service
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    desktop = "/org/freedesktop/portal/desktop"
    shortcut_interface = "org.freedesktop.portal.GlobalShortcuts"
    session_interface = "org.freedesktop.portal.Session"
    shortcut_id = "emergency-stop"
    DBusGMainLoop(set_as_default=True)
    bus = dbus.bus.BusConnection(address)
    name = dbus.service.BusName("org.freedesktop.portal.Desktop", bus, do_not_queue=True)

    def signal(owner, path, interface, member, signature, *values):
        message = dbus.lowlevel.SignalMessage(path, interface, member)
        message.set_destination(owner)
        message.append(*values, signature=signature)
        bus.send_message(message)

    def reply(owner, options, code, results):
        path = f"{desktop}/request/{owner[1:].replace('.', '_')}/{options['handle_token']}"
        # A fast frontend may signal completion before returning the request handle.
        signal(owner, path, "org.freedesktop.portal.Request", "Response", "ua{sv}", code, results)
        return path

    class Session(dbus.service.Object):
        def __init__(self, owner, path):
            super().__init__(name, path)
            self.owner = owner

        @dbus.service.method(session_interface)
        def Close(self):
            self.remove_from_connection()

    class Portal(dbus.service.Object):
        mode = initial
        session = None
        configured = False
        closed_path = None

        @dbus.service.method(
            "org.freedesktop.DBus.Properties", in_signature="ss", out_signature="v"
        )
        def Get(self, interface, prop):
            assert (interface, prop) == (shortcut_interface, "version")
            return dbus.UInt32(1)

        @dbus.service.method(
            "org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}"
        )
        def GetAll(self, interface):
            return {"version": self.Get(interface, "version")}

        @dbus.service.method(
            shortcut_interface, in_signature="a{sv}", out_signature="o", sender_keyword="sender"
        )
        def CreateSession(self, options, sender=None):
            owner_path = sender[1:].replace(".", "_")
            path = f"{desktop}/session/{owner_path}/{options['session_handle_token']}"
            self.session = Session(sender, path)
            return reply(sender, options, 0, {"session_handle": dbus.String(path)})

        def shortcuts(self):
            values = (
                []
                if not self.configured or self.mode != "ready"
                else [(shortcut_id, {"description": "Stop", "trigger_description": "Ctrl+Alt+F9"})]
            )
            return dbus.Array(values, signature="(sa{sv})")

        @dbus.service.method(
            shortcut_interface,
            in_signature="oa(sa{sv})sa{sv}",
            out_signature="o",
            sender_keyword="sender",
        )
        def BindShortcuts(self, session, shortcuts, parent_window, options, sender=None):
            assert session == self.session.__dbus_object_path__ and sender == self.session.owner
            assert not self.configured, "The Agent prompted again for a configured shortcut"
            [(identifier, properties)] = shortcuts
            assert identifier == shortcut_id and properties["preferred_trigger"] == "CTRL+ALT+Pause"
            assert properties["description"]
            print("BOUND", flush=True)
            if self.mode == "deny":
                return reply(sender, options, 1, {})
            self.configured = True
            return reply(sender, options, 0, {"shortcuts": self.shortcuts()})

        @dbus.service.method(
            shortcut_interface, in_signature="oa{sv}", out_signature="o", sender_keyword="sender"
        )
        def ListShortcuts(self, session, options, sender=None):
            assert session == self.session.__dbus_object_path__ and sender == self.session.owner
            if self.closed_path is not None and session != self.closed_path:
                print("RESTORED", flush=True)
                self.closed_path = None
            return reply(sender, options, 0, {"shortcuts": self.shortcuts()})

        def update(self, command):
            path = self.session.__dbus_object_path__
            owner = self.session.owner
            if command in ("ready", "empty"):
                self.mode = command
                signal(
                    owner,
                    desktop,
                    shortcut_interface,
                    "ShortcutsChanged",
                    "oa(sa{sv})",
                    path,
                    self.shortcuts(),
                )
            elif command == "close":
                self.closed_path = path
                signal(owner, path, session_interface, "Closed", "a{sv}", {})
                self.session.Close()
            elif command == "activate":
                signal(
                    owner,
                    desktop,
                    shortcut_interface,
                    "Activated",
                    "osta{sv}",
                    path,
                    shortcut_id,
                    3,
                    {},
                )
            elif command == "unrelated":
                signal(
                    owner,
                    desktop,
                    shortcut_interface,
                    "Activated",
                    "osta{sv}",
                    path,
                    "other",
                    1,
                    {},
                )
                signal(
                    owner,
                    desktop,
                    shortcut_interface,
                    "Activated",
                    "osta{sv}",
                    path + "_old",
                    shortcut_id,
                    2,
                    {},
                )
            else:
                raise ValueError(command)

    portal = Portal(name, desktop)
    loop = GLib.MainLoop()

    def command_received(*_):
        command = sys.stdin.readline()
        if not command:
            loop.quit()
            return False
        portal.update(command.strip())
        print("OK", flush=True)
        return True

    GLib.io_add_watch(
        sys.stdin.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, command_received
    )
    print("READY", flush=True)
    loop.run()


if __name__ == "__main__":
    main(*sys.argv[1:])
