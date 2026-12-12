"""Linux socket tests for the host side of KWin local confirmation."""

import os
import secrets
import socket
import sys
import threading
import unittest
from contextlib import contextmanager

from deskweave.engine._kde_emergency import Confirmation, NativeWindow, validate_context
from deskweave.errors import DeskWeaveError
from deskweave.transport.native._common import Budget

_WINDOW = b"2a817e22-458e-49f3-91ba-aa0bf04619f2"


@contextmanager
def broker(handle):
    dev, ino = str(os.getpid()), str(secrets.randbits(63))
    context = dict(displayDevice=dev, displayInode=ino, compositorPid=os.getpid(), revision="3")
    errors = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        server.settimeout(3)
        server.bind(f"\0deskweave.kwin.rearm.v1.{dev}.{ino}")
        server.listen(1)

        def serve():
            try:
                with server.accept()[0] as connection:
                    connection.settimeout(3)
                    handle(connection)
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield context
        finally:
            thread.join(timeout=4)
            if thread.is_alive():
                raise RuntimeError("测试组件没有退出。")
            if errors:
                raise errors[0]


@unittest.skipUnless(sys.platform == "linux", "KWin 本地确认使用 Linux 内核套接字凭据。")
class KdeBindingTests(unittest.TestCase):
    def test_window_and_generation_are_bound_to_the_authenticated_peer(self):
        def respond(connection):
            for request, reply in (
                (b"BIND", b"BOUND " + _WINDOW),
                (b"CHECK", b"OK"),
                (b"CONFIRM 17", b"CONFIRMED 17"),
                (b"CHECK", b"OK"),
            ):
                self.assertEqual(connection.recv(128), request)
                connection.sendall(reply)

        with broker(respond) as context, NativeWindow(context, Budget(2)) as window:
            self.assertEqual(
                window.window_id,
                f"kde:{context['displayDevice']}:{context['displayInode']}:"
                f"{os.getpid()}:3:{_WINDOW.decode('ascii')}",
            )
            prompt = Confirmation(window, Budget(2))
            prompt.check_foreground()
            self.assertTrue(prompt.confirm_rearm(17, lambda: None))
            prompt.check_foreground()

    def test_new_generation_or_cancellation_discards_the_original_connection(self):
        for cancel_prompt in (False, True):
            with self.subTest(cancel=cancel_prompt):
                cancel = threading.Event()

                def respond(connection, cancel_prompt=cancel_prompt, cancel=cancel):
                    self.assertEqual(connection.recv(128), b"BIND")
                    connection.sendall(b"BOUND " + _WINDOW)
                    self.assertEqual(connection.recv(128), b"CONFIRM 17")
                    if cancel_prompt:
                        cancel.set()
                    else:
                        connection.sendall(b"CONFIRMED 18")
                    self.assertEqual(connection.recv(128), b"")

                with broker(respond) as context, NativeWindow(context, Budget(2)) as window:
                    prompt = Confirmation(window, Budget(2, cancel))
                    with self.assertRaises(DeskWeaveError) as raised:
                        prompt.confirm_rearm(17, lambda: None)
                    self.assertEqual(
                        raised.exception.code, "CANCELLED" if cancel_prompt else "RESOURCE_DENIED"
                    )
                    with self.assertRaises(DeskWeaveError) as closed:
                        prompt.check_foreground()
                    self.assertEqual(closed.exception.code, "SESSION_UNAVAILABLE")

    def test_closed_window_only_reports_the_authenticated_terminal_error(self):
        for terminal, expected in (
            (b"ERROR RESOURCE_DENIED", "RESOURCE_DENIED"),
            (b"CONFIRMED 17", "SESSION_UNAVAILABLE"),
        ):
            with self.subTest(terminal=terminal):
                closed = threading.Event()

                def revoke(connection, terminal=terminal, closed=closed):
                    self.assertEqual(connection.recv(128), b"BIND")
                    connection.sendall(b"BOUND " + _WINDOW)
                    connection.sendall(terminal)
                    connection.close()
                    closed.set()

                with broker(revoke) as context, NativeWindow(context, Budget(2)) as window:
                    self.assertTrue(closed.wait(2))
                    with self.assertRaises(DeskWeaveError) as refused:
                        Confirmation(window, Budget(2)).confirm_rearm(17, lambda: None)
                    self.assertEqual(refused.exception.code, expected)

    def test_socket_owner_must_be_the_compositor_identified_by_the_agent(self):
        def observe_close(connection):
            self.assertEqual(connection.recv(128), b"")

        with broker(observe_close) as context, self.assertRaises(DeskWeaveError) as raised:
            NativeWindow({**context, "compositorPid": os.getpid() + 1}, Budget(2))
        self.assertEqual(raised.exception.code, "SESSION_UNAVAILABLE")


class KdeContextTests(unittest.TestCase):
    def test_context_rejects_unbounded_or_noncanonical_identifiers(self):
        context = dict(displayDevice="1", displayInode="17", compositorPid=12, revision="3")
        self.assertEqual(validate_context(context, checkpoint=lambda: None), context)
        for delta in ({"revision": "01"}, {"displayInode": str(2**64)}, {"compositorPid": True}):
            with self.subTest(delta=delta), self.assertRaises(DeskWeaveError):
                validate_context({**context, **delta}, checkpoint=lambda: None)
