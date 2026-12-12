"""The KDE window stays in its owning process across the host control exchange."""

import os
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.coordination.authority import HostBinding
from deskweave.coordination.client import HostSession
from deskweave.coordination.server import SharedRuntime
from deskweave.errors import DeskWeaveError
from deskweave.process.client import _engine_environment
from deskweave.process.control import RemoteFailure
from deskweave.transport.native._common import Budget
from deskweave.transport.protocol import ConnectionPolicy, PeerIdentity


def window_role():
    return HostBinding(
        "authority",
        "host",
        ("dev", "ino"),
        "workspace",
        "a" * 64,
        PeerIdentity("linux", "user", "session", 23, "start", "b" * 64, "peer"),
        ConnectionPolicy(set(), local=True),
        time.monotonic() + 90,
        False,
        kde_emergency_window=True,
    )


class KdeWindowRoleTests(unittest.TestCase):
    def test_only_a_local_linux_startup_grant_can_carry_the_role(self):
        role = window_role()
        plain = replace(role, kde_emergency_window=False)
        self.assertNotIn("kdeEmergencyWindow", plain.as_dict())
        self.assertNotEqual(plain.digest, role.digest)
        self.assertEqual(HostBinding.from_dict(role.as_dict()), role)
        self.assertIs(role.as_dict()["kdeEmergencyWindow"], True)
        for change in (
            {"epoch": "delegated"},
            {"policy": ConnectionPolicy(set())},
            {"peer": replace(role.peer, platform="windows")},
            {"windows_emergency_window": True},
            {"kde_emergency_window": 1},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(role, **change)

    def test_launch_forwards_only_the_selected_wayland_session(self):
        role = window_role()
        registration = SimpleNamespace(binding=role)
        plan = SimpleNamespace(hosts=(registration,))
        coordination = SimpleNamespace(plan=plan)
        launcher = SimpleNamespace(environment=lambda: {"LANG": "C"})
        session = {
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "XDG_SESSION_TYPE": "wayland",
            "WAYLAND_DISPLAY": "wayland-1",
            "XDG_SESSION_ID": "42",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        }
        env = {
            **session,
            "DISPLAY": ":2",
            "HOME": "/home/fixture",
            "DESKWEAVE_WAYLAND_BACKEND": "compositor",
            "DESKWEAVE_WAYLAND_COMPOSITOR_SOCKET": "other",
            "PYTHONPATH": "/tmp/tests",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(_engine_environment(launcher, coordination), {"LANG": "C", **session})
            os.environ["WAYLAND_DISPLAY"] = "../other"
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = "tcp:host=remote,port=1234"
            filtered = _engine_environment(launcher, coordination)
            self.assertNotIn("WAYLAND_DISPLAY", filtered)
            self.assertNotIn("tcp:", filtered["DBUS_SESSION_BUS_ADDRESS"])
            registration.binding = replace(role, kde_emergency_window=False)
            self.assertEqual(_engine_environment(launcher, coordination), {"LANG": "C"})
            self.assertEqual(_engine_environment(launcher, None), {"LANG": "C"})


class KdeHostExchangeTests(unittest.TestCase):
    def setUp(self):
        self.context = dict(displayDevice="7", displayInode="8", compositorPid=234, revision="9")
        self.window = Mock(window_id="kde:7:8:234:9:2a817e22-458e-49f3-91ba-aa0bf04619f2")
        self.window.exchange.side_effect = self.kwin
        self.role = window_role()
        self.channel = Mock(peer=self.role.peer)
        self.client = SimpleNamespace(client_id="client")
        record = SimpleNamespace(
            binding=self.role, default_client=self.client, channels={self.channel}
        )
        self.state = SimpleNamespace(host=record, channel=self.channel, pending=None)
        self.grant = SimpleNamespace(policy=self.role.policy, version=2)
        self.version = 2
        self.status = dict(
            state="locked", generation=17, cleanup="succeeded", requiresManualTakeover=False
        )
        self.agent = Mock(
            running=True, epoch="epoch", session="connection", workspace_id="workspace"
        )
        self.agent.call.side_effect = lambda *a, **kw: dict(self.context)
        self.agent.emergency_status.return_value = self.status
        self.agent.register_emergency_confirmation.return_value = "grant"
        self.agent.redeem_emergency_confirmation.side_effect = self.redeem
        engine = SimpleNamespace(
            _desktop_lock=threading.Lock(),
            _desktop_agent=self.agent,
            workspace=SimpleNamespace(id="workspace"),
        )
        self.runtime = Mock(guard=threading.Lock(), cancel=threading.Event())
        self.runtime.authority.engine = engine
        self.runtime.authority.describe.return_value = self.grant
        self.runtime.authority.authorization_version.side_effect = lambda _: self.version
        self.runtime.host_client.return_value = self.client
        self.control = SimpleNamespace(
            _lock=threading.Lock(),
            _stopped=threading.Event(),
            peer=self.role.peer,
            workspace="workspace",
            _call=self.call,
            _exchange=self.exchange,
        )
        self.host = HostSession(
            SimpleNamespace(local=None), self.control, SimpleNamespace(binding=self.role), None
        )
        self.enterContext(
            patch("deskweave.coordination.emergency.sys", SimpleNamespace(platform="linux"))
        )
        self.create = self.enterContext(
            patch("deskweave.engine._kde_emergency.NativeWindow", return_value=self.window)
        )
        self.lose_receipt = False

    def kwin(self, message, budget, checkpoint=None):
        budget.check_time()
        if message == b"CHECK":
            return b"OK"
        self.assertEqual(message, b"CONFIRM 17")
        checkpoint()
        return b"CONFIRMED 17"

    def call(self, method, params, *, timeout, cancel):
        try:
            return SharedRuntime.dispatch_control(
                self.runtime, self.state, method, params, Budget(timeout, cancel)
            )
        except DeskWeaveError as error:
            raise RemoteFailure(error.code, error.message) from error

    def exchange(self, method, params, budget, *, window_reply):
        self.channel.receive.side_effect = lambda **_: window_reply(
            self.channel.send.call_args.args[0]
        )
        result = self.call(method, params, timeout=10, cancel=budget.cancel)
        if self.lose_receipt:
            raise DeskWeaveError("TRANSPORT_CLOSED", "测试回执已丢失。")
        return result

    def redeem(self, *args, **options):
        options["revalidate"]()
        options["before_submit"]()
        return {"state": "armed", "generation": 18}

    def test_host_binds_and_rechecks_on_the_original_channel(self):
        with self.host.bind_kde_emergency_window() as bound:
            self.assertEqual(bound.agent_epoch, self.agent.epoch)
            self.assertEqual(bound.status(), self.status)
            self.assertEqual(bound.confirm_rearm(17), {"state": "armed", "generation": 18})
        self.create.assert_called_once()
        self.assertEqual(self.create.call_args.args[0], self.context)
        self.window.close.assert_called_once()
        signed = self.agent.register_emergency_confirmation.call_args
        self.assertEqual(signed.args, ("emergency.rearm", 17))
        self.assertEqual(signed.kwargs["client_id"], "client")
        self.assertEqual(signed.kwargs["window_id"], self.window.window_id)
        commands = [call.args[0] for call in self.channel.send.call_args_list]
        self.assertEqual(sum(c["windowCommand"] == "confirm" for c in commands), 1)
        self.assertEqual(commands[-1]["windowCommand"], "submit")
        self.assertEqual(len({c["nonce"] for c in commands}), len(commands))

    def test_replaced_compositor_during_binding_disposes_native_peer(self):
        self.agent.call.side_effect = [dict(self.context), dict(self.context, revision="10")]
        with self.assertRaises(DeskWeaveError) as denied:
            self.host.bind_kde_emergency_window()
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.window.close.assert_called_once()
        self.window.exchange.assert_not_called()

    def test_host_cannot_downgrade_the_kde_origin_or_switch_to_windows(self):
        with self.assertRaises(DeskWeaveError) as denied:
            self.host.bind_windows_emergency_window(123)
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        with self.host.bind_kde_emergency_window() as bound:
            for origin in (
                "windows:123",
                self.window.window_id.replace(":9:", ":8:"),
                self.window.window_id.upper(),
                "kde:7:8:234:9:00000000-0000-0000-0000-000000000000",
            ):
                with self.subTest(origin=origin), self.assertRaises(DeskWeaveError) as denied:
                    self.control._call(
                        "host.emergency.rearm",
                        dict(
                            binding=bound._binding,
                            windowId=origin,
                            generation=17,
                            deadline=time.monotonic() + 5,
                        ),
                        timeout=5,
                        cancel=None,
                    )
                self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        self.channel.send.assert_not_called()
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_grant_change_before_submission_stops_redemption(self):
        def revoke(*args, **kwargs):
            self.version += 1
            return "grant"

        self.agent.register_emergency_confirmation.side_effect = revoke
        with (
            self.host.bind_kde_emergency_window() as bound,
            self.assertRaises(DeskWeaveError) as err,
        ):
            bound.confirm_rearm(17)
        self.assertEqual(err.exception.code, "ACCESS_DENIED")
        self.agent.redeem_emergency_confirmation.assert_not_called()

    def test_takeover_and_unsettled_cleanup_never_prompt(self):
        with self.host.bind_kde_emergency_window() as bound:
            for cleanup, takeover in (("succeeded", True), ("pending", False)):
                self.status.update(cleanup=cleanup, requiresManualTakeover=takeover)
                with self.assertRaises(DeskWeaveError) as denied:
                    bound.confirm_rearm(17)
                self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        self.assertTrue(all(c.args[0] == b"CHECK" for c in self.window.exchange.call_args_list))
        self.agent.register_emergency_confirmation.assert_not_called()

    def test_unconfirmed_reply_stays_uncertain_after_submission(self):
        self.lose_receipt = True
        with (
            self.host.bind_kde_emergency_window() as bound,
            self.assertRaises(DeskWeaveError) as err,
        ):
            bound.confirm_rearm(17)
        self.assertEqual(err.exception.code, "EFFECT_UNCERTAIN")
        self.assertEqual(err.exception.retry, "afterQuery")
        self.assertEqual(err.exception.details["agentEpoch"], self.agent.epoch)
