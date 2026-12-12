"""Exercise the X11 confirmation control exchange without an interactive desktop."""

from __future__ import annotations

import hashlib
import os
import queue
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.coordination import emergency
from deskweave.coordination._x11_emergency import X11WindowPeer
from deskweave.coordination.authority import HostBinding, HostRegistration, StartupPlan
from deskweave.coordination.client import HostSession
from deskweave.coordination.server import ControlState, SharedRuntime
from deskweave.engine import _x11_emergency as x11
from deskweave.errors import DeskWeaveError
from deskweave.process.client import _engine_environment
from deskweave.process.control import ControlSession, remaining
from deskweave.transport.native import Installation, InstalledFile
from deskweave.transport.native._common import Budget, closed
from deskweave.transport.protocol import ConnectionPolicy, PeerIdentity

_MOUSE = "/dev/input/event9"
_CONTEXT = {
    "displayNumber": 6,
    "screen": 1,
    "displayDevice": "20",
    "displayInode": "42",
    "displayCtimeNs": "1787470903518742000",
    "revision": "3",
}
_WINDOW = "x11:20:42:3:000001af:" + "b" * 32


def x11_role():
    return HostBinding(
        "authority",
        "x11-host",
        ("dev", "inode"),
        "workspace",
        "c" * 64,
        PeerIdentity("linux", "user", "session", 101, "start", "a" * 64, "peer"),
        ConnectionPolicy(set(), local=True),
        time.monotonic() + 90,
        False,
        x11_emergency_window=True,
    )


class X11RoleTests(unittest.TestCase):
    def test_role_is_explicit_local_platform_bound_and_not_delegable(self):
        role = x11_role()
        plain = replace(role, x11_emergency_window=False)
        self.assertTrue(role.emergency_window)
        self.assertFalse(plain.emergency_window)
        self.assertNotIn("x11EmergencyWindow", plain.as_dict())
        self.assertEqual(HostBinding.from_dict(plain.as_dict()).digest, plain.digest)
        self.assertNotEqual(plain.digest, role.digest)
        self.assertEqual(role.as_dict(), {**plain.as_dict(), "x11EmergencyWindow": True})
        self.assertEqual(HostBinding.from_dict(role.as_dict()), role)
        for change in (
            {"epoch": "delegated"},
            {"policy": ConnectionPolicy(set())},
            {"peer": replace(role.peer, platform="windows")},
            {"kde_emergency_window": True},
            {"x11_emergency_window": 1},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(role, **change)
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                HostBinding.from_dict({**plain.as_dict(), "x11EmergencyWindow": value})

    def test_plan_cannot_select_two_linux_desktops(self):
        role = x11_role()
        other = replace(
            role,
            grant_id="other",
            peer=replace(role.peer, process_id=102),
            x11_emergency_window=False,
        )
        path = Path(__file__).resolve()
        item = InstalledFile(path, hashlib.sha256(path.read_bytes()).hexdigest())
        install = Installation(item, (item,), "anchor apple")

        def plan(peer):
            return StartupPlan(
                role.authority,
                role.directory,
                role.workspace,
                role.engine_installation,
                (
                    HostRegistration(role, install, b"x" * 32),
                    HostRegistration(peer, install, b"y" * 32),
                ),
            )

        self.assertEqual(len(plan(other).hosts), 2)
        with self.assertRaises(ValueError):
            plan(replace(other, kde_emergency_window=True))

    def test_x11_launch_only_forwards_local_display_and_filtered_authority(self):
        record = SimpleNamespace(binding=x11_role())
        launch = SimpleNamespace(environment=lambda: {"LANG": "C"})
        startup = SimpleNamespace(plan=SimpleNamespace(hosts=[record]))
        session = {"XDG_SESSION_TYPE": "x11", "XDG_SESSION_ID": "1"}
        auth = {"DISPLAY": ":6.1", "XAUTHORITY": "/run/user/42/isolated authority"}
        with patch.dict(
            os.environ,
            {
                **session,
                **auth,
                "HOME": "/home/app",
                "PYTHONPATH": "/bad",
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/session",
            },
            clear=True,
        ):
            self.assertEqual(_engine_environment(launch, startup), {"LANG": "C", **session, **auth})
            os.environ["XAUTHORITY"] = "/tmp/../invalid"
            self.assertNotIn("XAUTHORITY", _engine_environment(launch, startup))
            del os.environ["XAUTHORITY"]
            self.assertEqual(
                _engine_environment(launch, startup),
                {"LANG": "C", **session, "DISPLAY": ":6.1", "XAUTHORITY": "/home/app/.Xauthority"},
            )
            for replacement in (
                {"DISPLAY": "remote:0"},
                {"WAYLAND_DISPLAY": "wayland-1"},
                {"XDG_SESSION_TYPE": "wayland"},
            ):
                with self.subTest(replacement=replacement), patch.dict(os.environ, replacement):
                    env = _engine_environment(launch, startup)
                    self.assertNotIn("DISPLAY", env)
                    self.assertNotIn("XAUTHORITY", env)
            record.binding = replace(record.binding, x11_emergency_window=False)
            self.assertEqual(_engine_environment(launch, startup), {"LANG": "C"})


class _Channel:
    def __init__(self, peer):
        self.peer = peer
        self.sent = []
        self.inbox = queue.Queue()
        self.filter = lambda frame: frame

    def send(self, value, *, budget):
        budget.check_time()
        self.sent.append(value)
        self.other.inbox.put(self.filter(value))

    def receive(self, *, budget):
        try:
            value = self.inbox.get(timeout=min(remaining(budget), 5))
        except queue.Empty as error:
            raise AssertionError("X11 control exchange stalled") from error
        if value is None:
            raise closed()
        return value

    def close(self):
        self.other.inbox.put(None)


class X11HostTests(unittest.TestCase):
    def setUp(self):
        self.role = x11_role()
        self.context = dict(_CONTEXT)
        self.status = {
            "state": "locked",
            "generation": 17,
            "cleanup": "succeeded",
            "requiresManualTakeover": False,
        }
        self.agent = Mock(running=True, epoch="epoch", session="session", workspace_id="workspace")
        self.agent.emergency_status.side_effect = lambda **_: dict(self.status)
        self.agent.call.side_effect = lambda *args, **options: dict(self.context)
        self.agent.register_emergency_confirmation.side_effect = self.register
        self.agent.redeem_emergency_confirmation.side_effect = self.redeem
        self.version = 1
        self.client = SimpleNamespace(client_id="local")
        self.runtime = Mock(guard=threading.Lock(), cancel=threading.Event())
        self.runtime.authority.engine = SimpleNamespace(
            _desktop_lock=threading.Lock(),
            _desktop_agent=self.agent,
            workspace=SimpleNamespace(id=self.role.workspace),
        )
        self.runtime.authority.describe.return_value = SimpleNamespace(
            policy=self.role.policy, version=1
        )
        self.runtime.authority.authorization_version.side_effect = lambda _: self.version
        self.runtime.host_client.return_value = self.client
        self.host_channel, self.engine_channel = _Channel(self.role.peer), _Channel(self.role.peer)
        self.host_channel.other, self.engine_channel.other = self.engine_channel, self.host_channel
        self.record = SimpleNamespace(
            binding=self.role, default_client=self.client, channels={self.engine_channel}
        )
        self.state = ControlState(self.record, self.engine_channel)
        self.display = Mock(xid=431, context=dict(self.context))
        self.mouse = Mock()
        self.enterContext(patch.object(emergency, "sys", SimpleNamespace(platform="linux")))
        self.open_display = self.enterContext(
            patch.object(x11, "Display", return_value=self.display)
        )
        self.open_mouse = self.enterContext(
            patch.object(x11, "PhysicalPointer", return_value=nullcontext(self.mouse))
        )
        self.prompt = self.enterContext(
            patch("deskweave.engine._x11_prompt.prompt", return_value=True)
        )
        self.control = ControlSession(
            None,
            SimpleNamespace(identity=self.role.peer),
            self.host_channel,
            "address",
            "workspace",
        )
        self.host = HostSession(
            SimpleNamespace(local=None), self.control, SimpleNamespace(binding=self.role), None
        )
        self.executor = self.enterContext(ThreadPoolExecutor(max_workers=2))
        self.worker = self.executor.submit(self.serve)
        self.addCleanup(self.worker.result, timeout=6)
        self.addCleanup(self.control._heartbeat.join, 2)
        self.addCleanup(self.control.close)

    def serve(self):
        def dispatch(method, params, budget):
            return SharedRuntime.dispatch_control(self.runtime, self.state, method, params, budget)

        try:
            SharedRuntime.control_messages(self.runtime, self.engine_channel, self.state, dispatch)
        except DeskWeaveError as error:
            if error.code != "TRANSPORT_CLOSED":
                raise

    def register(self, *args, **options):
        options["revalidate"]()
        return "grant"

    def redeem(self, *args, **options):
        options["revalidate"]()
        options["before_submit"]()
        self.status.update(state="armed", generation=18, cleanup="notRequired")
        return {"state": "armed", "generation": 18}

    def bind(self, xid=431, path=_MOUSE):
        return self.host.bind_x11_emergency_window(xid, pointer_device=path)

    def test_signed_origin_and_scoped_poll_use_the_same_host_and_agent(self):
        with self.bind() as window:
            self.assertEqual(window.status(), self.status)
            self.assertEqual(window.agent_epoch, "epoch")
            self.assertEqual(window.confirm_rearm(17), {"state": "armed", "generation": 18})
            with self.assertRaises(DeskWeaveError):
                window.confirm_rearm(17)
            self.assertEqual(window.status(), self.status)
        self.display.finish_input.assert_called_once()
        self.open_mouse.assert_called_once_with(self.display, _MOUSE)
        self.mouse.check.assert_called()
        self.prompt.assert_called_once()
        register = self.agent.register_emergency_confirmation.call_args
        redeem = self.agent.redeem_emergency_confirmation.call_args
        self.assertEqual(register.args, ("emergency.rearm", 17))
        self.assertEqual(redeem.args, ("emergency.rearm", 17, "grant"))
        self.assertRegex(register.kwargs["window_id"], r"^x11:20:42:3:000001af:[0-9a-f]{32}$")
        self.assertEqual(register.kwargs["window_id"], redeem.kwargs["window_id"])
        self.assertEqual(register.kwargs["client_id"], "local")
        self.assertEqual(redeem.kwargs["client_id"], "local")
        requests = [value for value in self.host_channel.sent if "method" in value]
        self.assertEqual([r["id"] for r in requests], list(range(1, len(requests) + 1)))
        self.assertNotIn(_MOUSE, str(self.host_channel.sent))
        commands = [value for value in self.engine_channel.sent if "windowCommand" in value]
        self.assertEqual(commands[-1]["windowCommand"], "submit")
        (prompt,) = [cmd for cmd in commands if cmd["windowCommand"] == "confirm"]
        (poll,) = [msg for msg in self.host_channel.sent if "windowPoll" in msg]
        self.assertEqual(poll, {"windowPoll": prompt["nonce"], "sequence": 1})
        self.assertTrue(
            all(
                call.args == ("emergency.xorg.context", {})
                for call in self.agent.call.call_args_list
            )
        )

    def test_role_cannot_cross_linux_backends_or_delegate_the_display(self):
        for method in ("host.emergency.kde.context", "host.emergency.xorg.context"):
            if method.endswith("xorg.context"):
                self.record.binding = replace(
                    self.role, x11_emergency_window=False, kde_emergency_window=True
                )
            with self.subTest(method=method), self.assertRaises(DeskWeaveError) as failure:
                self.control._call(method, {"deadline": time.monotonic() + 10})
            self.assertEqual(failure.exception.code, "ACCESS_DENIED")
        with self.assertRaises(DeskWeaveError) as unauthorized:
            self.host.bind_kde_emergency_window()
        self.assertEqual(unauthorized.exception.code, "ACCESS_DENIED")
        self.agent.call.assert_not_called()

    def test_binding_validates_inputs_and_only_runs_on_linux(self):
        for xid, path in (
            (True, _MOUSE),
            (0, _MOUSE),
            (2**32, _MOUSE),
            (1, "/tmp/event1"),
            (1, "/dev/input/event1\n"),
        ):
            with self.subTest(xid=xid, path=path), self.assertRaises(ValueError):
                self.bind(xid, path)
        with (
            patch.object(emergency, "sys", SimpleNamespace(platform="win32")),
            self.assertRaises(DeskWeaveError) as error,
        ):
            self.bind()
        self.assertEqual(error.exception.code, "CAPABILITY_NOT_IMPLEMENTED")
        self.open_display.assert_not_called()

    def test_no_agent_context_no_window_and_no_signature(self):
        self.agent.call.side_effect = DeskWeaveError("METHOD_UNAVAILABLE", "旧 Agent")
        with self.assertRaises(DeskWeaveError) as failure:
            self.bind()
        self.assertEqual(failure.exception.code, "CAPABILITY_NOT_IMPLEMENTED")
        self.open_display.assert_not_called()
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_binding_disposes_window_if_display_changes_while_opening(self):
        self.agent.call.side_effect = [_CONTEXT, dict(_CONTEXT, displayCtimeNs="5")]
        with self.assertRaises(DeskWeaveError) as denied:
            self.bind()
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.display.close.assert_called_once()

    def test_engine_compares_every_xorg_field_before_confirmation(self):
        for key, value in _CONTEXT.items():
            with self.subTest(field=key), self.bind() as window:
                self.context[key] = type(value)(int(value) + 1)
                with self.assertRaises(DeskWeaveError) as failure:
                    window.confirm_rearm(17)
                self.assertEqual(failure.exception.code, "SESSION_UNAVAILABLE")
                self.context[key] = value
        self.prompt.assert_not_called()
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_engine_rejects_forged_origins_and_boolean_coordinates(self):
        for modified in (
            "windows:1",
            "kde:20:42",
            _WINDOW.upper(),
            _WINDOW.replace(":3:", ":4:"),
            _WINDOW.replace("000001af", "00000000"),
            _WINDOW + "\n",
        ):
            with self.subTest(origin=modified), self.assertRaises(DeskWeaveError) as denied:
                x11.check_window_context(_CONTEXT, modified)
            self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        with self.bind() as window:
            for origin, context, error in (
                ("windows:123", _CONTEXT, "RESOURCE_DENIED"),
                (_WINDOW, dict(_CONTEXT, screen=True), "INVALID_ARGUMENT"),
            ):
                with self.subTest(origin=origin), self.assertRaises(DeskWeaveError) as failure:
                    self.control._call(
                        "host.emergency.rearm",
                        {
                            "generation": 17,
                            "binding": window._binding,
                            "windowId": origin,
                            "xorgContext": context,
                            "deadline": time.monotonic() + 10,
                        },
                    )
                self.assertEqual(failure.exception.code, error)
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_second_poll_catches_changed_generation_before_any_signature(self):
        def changed(display, mouse, generation, budget, checkpoint):
            self.status.update(generation=18)
            checkpoint()
            return True

        self.prompt.side_effect = changed
        with (
            self.bind() as window,
            patch.object(x11, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 1]))),
            self.assertRaises(DeskWeaveError) as denial,
        ):
            window.confirm_rearm(17)
        self.assertEqual(denial.exception.code, "RESOURCE_DENIED")
        self.assertEqual(
            [v["sequence"] for v in self.host_channel.sent if "windowPoll" in v], [1, 2]
        )
        self.assertEqual(window.status(), self.status)
        self.agent.register_emergency_confirmation.assert_not_called()
        self.display.finish_input.assert_called_once()

    def test_context_loss_during_prompt_rejects_before_registration(self):
        def change(*_):
            self.agent.call.side_effect = DeskWeaveError("SESSION_UNAVAILABLE", "显示已断开")
            return True

        self.prompt.side_effect = change
        with self.bind() as window, self.assertRaises(DeskWeaveError) as failure:
            window.confirm_rearm(17)
        self.assertEqual(failure.exception.code, "SESSION_UNAVAILABLE")
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_revocation_and_terminal_faults_do_not_leave_a_reusable_window(self):
        def revoked(*args, **kwargs):
            self.version = 2
            return "grant"

        self.agent.register_emergency_confirmation.side_effect = revoked
        with self.bind() as window:
            with self.assertRaises(DeskWeaveError) as failure:
                window.confirm_rearm(17)
            self.assertEqual(failure.exception.code, "ACCESS_DENIED")
            with self.assertRaises(DeskWeaveError):
                window.confirm_rearm(17)
            self.display.finish_input.assert_called_once()
            self.display.close.assert_called_once()
        self.agent.redeem_emergency_confirmation.assert_not_called()

    def test_other_thread_timeout_and_cancellation_release_the_display(self):
        with self.bind() as window:
            with self.assertRaises(DeskWeaveError) as denied:
                self.executor.submit(window.confirm_rearm, 17).result(timeout=3)
            self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
            with self.control._lock, self.assertRaises(DeskWeaveError) as timeout:
                window.confirm_rearm(17, timeout=0.01)
            self.assertEqual(timeout.exception.code, "DEADLINE_EXCEEDED")
        cancel = threading.Event()
        with self.bind() as window, self.assertRaises(DeskWeaveError) as cancelled:
            cancel.set()
            window.confirm_rearm(17, cancel=cancel)
        self.assertEqual(cancelled.exception.code, "CANCELLED")
        self.assertEqual(self.display.finish_input.call_count, 2)
        self.prompt.assert_not_called()

    def test_invalid_generation_consumes_the_binding_without_a_control_exchange(self):
        for invalid in (True, -1, 2**53, 1.0):
            with self.subTest(generation=invalid), self.bind() as window:
                with self.assertRaises(ValueError):
                    window.confirm_rearm(invalid)
                with self.assertRaises(DeskWeaveError):
                    window.confirm_rearm(17)
        self.assertFalse(
            any(frame.get("method") == "host.emergency.rearm" for frame in self.host_channel.sent)
        )
        self.prompt.assert_not_called()
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_final_window_check_rejects_before_submission(self):
        delivered = []

        def redeem(*args, **options):
            self.display.check_origin.side_effect = DeskWeaveError("RESOURCE_DENIED", "失焦")
            options["before_submit"]()
            delivered.append(True)

        self.agent.redeem_emergency_confirmation.side_effect = redeem
        with self.bind() as window, self.assertRaises(DeskWeaveError) as denied:
            window.confirm_rearm(17)
        self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        self.assertEqual(delivered, [])

    def test_receipt_loss_after_first_write_requires_original_agent_lookup(self):
        def lose_receipt(value):
            if value.get("result", {}).get("state") == "armed":
                return None
            return value

        self.engine_channel.filter = lose_receipt
        with self.bind() as window, self.assertRaises(DeskWeaveError) as uncertain:
            window.confirm_rearm(17)
        self.assertEqual(uncertain.exception.code, "EFFECT_UNCERTAIN")
        self.assertEqual(uncertain.exception.retry, "afterQuery")
        self.assertEqual(uncertain.exception.details["agentEpoch"], "epoch")
        self.assertEqual(self.status["state"], "armed")
        self.display.finish_input.assert_called_once()

    def _check_interrupted_gesture(self, interrupt, expected):
        from deskweave.engine._x11_display import Display

        cancel = threading.Event()
        deadlines = []
        self.display._child_focus = self.display._can_poll_input = True
        self.display._focus.side_effect = lambda budget: budget.check_time()
        self.display._held.side_effect = [True, False]
        self.display.finish_input.side_effect = lambda b: Display.finish_input(self.display, b)

        def prompt(display, mouse, generation, budget, checkpoint):
            deadlines.append(budget.deadline)
            if interrupt == "cancel":
                cancel.set()
            else:

                def disrupt(frame):
                    if "windowStatus" not in frame:
                        return frame
                    return None if interrupt == "disconnect" else dict(frame, sequence=1)

                self.engine_channel.filter = disrupt
            checkpoint()
            self.fail("The interrupted confirmation must not continue")

        self.prompt.side_effect = prompt
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 1, 1]))
        with self.bind() as window, patch.object(x11, "time", clock):
            with self.assertRaises(DeskWeaveError) as failure:
                window.confirm_rearm(17, timeout=15, cancel=cancel)
            self.assertEqual(failure.exception.code, expected)
            self.assertEqual(self.display._held.call_count, 2)
            self.assertEqual(self.display.finish_input.call_args.args[0].deadline, deadlines[0])
            self.display.close.assert_called_once()
            with self.assertRaises(DeskWeaveError):
                window.confirm_rearm(17)
        self.agent.register_emergency_confirmation.assert_not_called()
        self.agent.redeem_emergency_confirmation.assert_not_called()

    def test_caller_cancellation_waits_for_held_input(self):
        self._check_interrupted_gesture("cancel", "CANCELLED")

    def test_disconnect_during_poll_waits_for_held_input(self):
        self._check_interrupted_gesture("disconnect", "TRANSPORT_CLOSED")

    def test_out_of_order_poll_waits_for_held_input(self):
        self._check_interrupted_gesture("out_of_order", "AUTHENTICATION_FAILED")

    def test_mismatched_poll_response_aborts_instead_of_sending_a_misordered_reply(self):
        self.engine_channel.filter = lambda v: dict(v, sequence=True) if "windowStatus" in v else v
        with self.bind() as window, self.assertRaises(DeskWeaveError) as failure:
            window.confirm_rearm(17)
        self.assertEqual(failure.exception.code, "AUTHENTICATION_FAILED")
        self.assertTrue(self.control._closed)
        self.assertIn("windowPoll", self.host_channel.sent[-1])
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_only_the_current_confirm_command_accepts_ordered_polls(self):
        channel = Mock()
        peer = X11WindowPeer(channel, _WINDOW, 17, Budget(3), _CONTEXT, self.agent, lambda: None)
        for sequence, nonce in ((True, "same"), (1, "old"), (2, "same")):
            channel.receive.return_value = {"windowPoll": nonce, "sequence": sequence}
            with (
                self.subTest(sequence=sequence, nonce=nonce),
                self.assertRaises(DeskWeaveError) as denied,
            ):
                peer._read_reply("confirm", "same")
            self.assertEqual(denied.exception.code, "AUTHENTICATION_FAILED")
        channel.receive.return_value = {"windowReply": "same", "ok": True}
        with self.assertRaises(DeskWeaveError):
            peer._read_reply("confirm", "same")
        self.agent.emergency_status.assert_not_called()
