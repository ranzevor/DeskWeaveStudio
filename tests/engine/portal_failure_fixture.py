"""GlobalShortcuts service double for permission, signal routing and session-loss tests."""

from __future__ import annotations

import json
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

    def request_path(owner, options):
        return f"{desktop}/request/{owner[1:].replace('.', '_')}/{options['handle_token']}"

    def reply(owner, options, code, results):
        path = request_path(owner, options)
        # A fast frontend may signal completion before returning the request handle.
        signal(owner, path, "org.freedesktop.portal.Request", "Response", "ua{sv}", code, results)
        return path

    class Session(dbus.service.Object):
        def __init__(self, owner, path):
            super().__init__(name, path)
            self.owner = owner
            self.path = path
            self.closed = False
            self.bind_attempted = False
            self.bound = False

        @dbus.service.method(session_interface)
        def Close(self):
            self.closed = True
            self.bound = False
            self.remove_from_connection()

    class Portal(dbus.service.Object):
        mode = initial
        session = None
        binds = 0
        lists = 0
        list_unavailable = False
        hold_next_bind = False
        pending = None

        def __init__(self):
            super().__init__(name, desktop)
            self.sessions = {}
            self.trigger = "Ctrl+Alt+F9" if initial == "cancel-saved" else None

        def session_for(self, handle, owner):
            session = self.sessions.get(handle)
            if session is None or session.closed or session.owner != owner:
                raise dbus.DBusException(
                    "Invalid session", name="org.freedesktop.DBus.Error.AccessDenied"
                )
            return session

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
            self.sessions[path] = self.session
            return reply(sender, options, 0, {"session_handle": dbus.String(path)})

        def shortcuts(self):
            values = (
                []
                if self.trigger is None
                else [(shortcut_id, {"description": "Stop", "trigger_description": self.trigger})]
            )
            return dbus.Array(values, signature="(sa{sv})")

        @dbus.service.method(
            shortcut_interface,
            in_signature="oa(sa{sv})sa{sv}",
            out_signature="o",
            sender_keyword="sender",
        )
        def BindShortcuts(self, session, shortcuts, parent_window, options, sender=None):
            current = self.session_for(session, sender)
            self.binds += 1
            assert not current.bind_attempted, "A session may only bind once"
            current.bind_attempted = True
            [(identifier, properties)] = shortcuts
            assert identifier == shortcut_id and properties["preferred_trigger"] == "CTRL+ALT+Pause"
            assert properties["description"]
            if self.hold_next_bind:
                self.hold_next_bind = False
                assert self.pending is None
                self.pending = (sender, options)
                return request_path(sender, options)
            if self.mode in ("cancel", "cancel-saved"):
                return reply(sender, options, 1, {})
            if self.mode in ("not-allowed", "access-denied"):
                error = (
                    "org.freedesktop.portal.Error.NotAllowed"
                    if self.mode == "not-allowed"
                    else "org.freedesktop.DBus.Error.AccessDenied"
                )
                raise dbus.DBusException("Shortcut permission denied", name=error)
            if self.mode == "temporary":
                return reply(sender, options, 2, {})
            current.bound = True
            if self.mode == "ready" and self.trigger is None:
                self.trigger = "Ctrl+Alt+F9"
            return reply(sender, options, 0, {"shortcuts": self.shortcuts()})

        @dbus.service.method(
            shortcut_interface, in_signature="oa{sv}", out_signature="o", sender_keyword="sender"
        )
        def ListShortcuts(self, session, options, sender=None):
            self.session_for(session, sender)
            self.lists += 1
            if self.list_unavailable:
                return reply(sender, options, 2, {})
            # Saved assignments are visible even to sessions that cannot yet send Activated.
            return reply(sender, options, 0, {"shortcuts": self.shortcuts()})

        def update(self, command):
            if command == "stats":
                return
            if command == "fail-list":
                self.list_unavailable = True
                return
            if command == "repair":
                self.mode = "ready"
                self.list_unavailable = False
                return
            if command == "hold-next":
                self.hold_next_bind = True
                return
            if command == "cancel-pending":
                assert self.pending is not None
                reply(*self.pending, 1, {})
                self.pending = None
                return
            path = self.session.path
            owner = self.session.owner
            if command in ("grant", "withdraw"):
                self.mode = "ready" if command == "grant" else "empty"
                self.trigger = "Alt+F10" if command == "grant" else None
                if self.session.bound:
                    signal(
                        owner,
                        desktop,
                        shortcut_interface,
                        "ShortcutsChanged",
                        "oa(sa{sv})",
                        path,
                        self.shortcuts(),
                    )
            elif command in ("close", "cancel-on-close", "deny-on-close"):
                if command == "cancel-on-close":
                    self.mode = "cancel"
                elif command == "deny-on-close":
                    self.mode = "not-allowed"
                    self.trigger = None
                signal(owner, path, session_interface, "Closed", "a{sv}", {})
                self.session.Close()
            elif command == "activate":
                assert self.session.bound and self.trigger, "Shortcut is not active in this session"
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

    portal = Portal()
    loop = GLib.MainLoop()

    def command_received(*_):
        command = sys.stdin.readline()
        if not command:
            loop.quit()
            return False
        try:
            portal.update(command.strip())
            result = {
                "sessions": len(portal.sessions),
                "binds": portal.binds,
                "lists": portal.lists,
                "bound": portal.session is not None and portal.session.bound,
                "pending": portal.pending is not None,
                "trigger": portal.trigger,
            }
        except (AssertionError, ValueError) as error:
            result = {"error": str(error)}
        print(json.dumps(result), flush=True)
        return True

    GLib.io_add_watch(
        sys.stdin.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, command_received
    )
    print("READY", flush=True)
    loop.run()


if __name__ == "__main__":
    main(*sys.argv[1:])
