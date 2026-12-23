"""Use the real host control dispatcher with a synthetic AppKit main thread."""

from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.coordination.authority import HostBinding
from deskweave.coordination.client import HostSession
from deskweave.coordination.server import SharedRuntime
from deskweave.engine import _macos_emergency as mac
from deskweave.errors import DeskWeaveError
from deskweave.process.control import ControlSession, RemoteFailure
from deskweave.transport.native import ProcessBinding
from deskweave.transport.native._common import Budget, GuardedFrameWrite
from deskweave.transport.protocol import ConnectionPolicy, PeerIdentity
from tests.engine.test_macos_rearm import MacEmergencyFixture


def window_role():
    return HostBinding(
        "authority",
        "host",
        ("dev", "ino"),
        "workspace",
        "a" * 64,
        PeerIdentity("macos", "user", "session", 32, "start", "b" * 64, "peer"),
        ConnectionPolicy(set(), local=True),
        time.monotonic() + 90,
        False,
        macos_emergency_window=True,
    )


class MacWindowRoleTests(unittest.TestCase):
    def test_only_the_local_startup_plan_can_grant_the_macos_role(self):
        role = window_role()
        plain = replace(role, macos_emergency_window=False)
        self.assertNotIn("macosEmergencyWindow", plain.as_dict())
        self.assertEqual(HostBinding.from_dict(plain.as_dict()), plain)
        self.assertNotEqual(plain.digest, role.digest)
        self.assertIs(role.as_dict()["macosEmergencyWindow"], True)
        self.assertEqual(HostBinding.from_dict(role.as_dict()), role)
        for change in (
            {"epoch": "delegated"},
            {"policy": ConnectionPolicy(set())},
            {"peer": replace(role.peer, platform="linux")},
            {"peer": replace(role.peer, platform="windows")},
            {"windows_emergency_window": True},
            {"kde_emergency_window": True},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(role, **change)
        for invalid in (0, 1, None, "true"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                HostBinding.from_dict({**role.as_dict(), "macosEmergencyWindow": invalid})


class MacHostExchangeTests(MacEmergencyFixture):
    def setUp(self):
        super().setUp()
        self.role = window_role()
        self.channel = Mock(peer=self.role.peer)
        self.client = SimpleNamespace(client_id=self.session.client_id)
        record = SimpleNamespace(
            binding=self.role, default_client=self.client, channels={self.channel}
        )
        self.state = SimpleNamespace(host=record, channel=self.channel, pending=None)
        self.version = 2
        self.runtime = Mock(guard=threading.Lock(), cancel=threading.Event())
        self.runtime.authority.engine = self.engine
        self.runtime.authority.describe.side_effect = lambda _: SimpleNamespace(
            policy=self.role.policy, version=self.version
        )
        self.runtime.authority.authorization_version.side_effect = lambda _: self.version
        self.runtime.host_client.return_value = self.client
        self.control = SimpleNamespace(
            _lock=threading.Lock(),
            _stopped=threading.Event(),
            peer=self.role.peer,
            workspace="workspace",
            _exchange=self.exchange,
        )
        self.control._call = MethodType(ControlSession._call, self.control)
        self.control.status = MethodType(ControlSession.status, self.control)
        self.control.authorize = MethodType(ControlSession.authorize, self.control)
        self.host = HostSession(
            SimpleNamespace(local=None), self.control, SimpleNamespace(binding=self.role), None
        )
        self.agent.register_emergency_confirmation.side_effect = lambda *a, **options: self.sign(
            "register", options
        )
        self.agent.redeem_emergency_confirmation.side_effect = lambda *a, **options: self.sign(
            "redeem", options
        )
        self.writes = []
        self.deadlines = []
        self.before_write = lambda _stage: None
        self.before_sign = lambda _stage: None
        self.lose_receipt = False

    def call(self, method, params, *, timeout, cancel):
        self.deadlines.append(params["deadline"])
        try:
            return SharedRuntime.dispatch_control(
                self.runtime, self.state, method, params, Budget(timeout, cancel)
            )
        except DeskWeaveError as error:
            raise RemoteFailure(error.code, error.message) from error

    def exchange(self, method, params, budget, *, window_reply=None):
        if method == "status":
            return {"hosts": 1}
        if window_reply is None:
            return self.call(method, params, timeout=10, cancel=budget.cancel)
        self.assertIsNot(threading.current_thread(), threading.main_thread())
        self.channel.receive.side_effect = lambda **_: window_reply(
            self.channel.send.call_args.args[0]
        )
        result = self.call(method, params, timeout=10, cancel=budget.cancel)
        if self.lose_receipt:
            raise DeskWeaveError("TRANSPORT_CLOSED", "测试控制连接回执已丢失。")
        return result

    def sign(self, stage, options):
        self.assertIsNot(threading.current_thread(), threading.main_thread())
        self.before_sign(stage)
        budget = Budget(5, cancel=options["cancel"], checkpoint=options["revalidate"])
        budget.check()
        guarded = GuardedFrameWrite(
            budget, threading.Event(), before_submit=options.get("before_submit")
        )
        self.before_write(stage)
        guarded.before_write()
        guarded.submitted = True
        self.writes.append(stage)
        if stage == "register":
            return "grant"
        self.agent.emergency_status.return_value = {
            **self.locked,
            "state": "armed",
            "generation": 13,
            "cleanup": "notRequired",
        }
        return {"state": "armed", "generation": 13}

    def window_host(self):
        return self.enterContext(self.host.bind_macos_emergency_window(timeout=120))

    def test_binds_both_signatures_to_the_authorized_session_and_original_window(self):
        bound = self.window_host()
        self.assertEqual(bound.status(), self.locked)
        self.assertEqual(bound.agent_epoch, self.agent.epoch)
        self.deadlines.clear()

        def approve(policy, reason, reply):
            self.assertIs(threading.current_thread(), threading.main_thread())
            self.assertEqual(policy, 4)
            self.assertIn("解除第 12 代", reason)
            self.assert_error("RESOURCE_DENIED", bound.confirm_rearm, 12)
            self.assert_error("RESOURCE_DENIED", self.host.bind_macos_emergency_window)
            self.assert_error("RESOURCE_DENIED", bound.status, timeout=1)
            self.assert_error("RESOURCE_DENIED", self.host.status, timeout=1)
            self.assert_error("RESOURCE_DENIED", self.host.diagnostics, timeout=1)
            self.assert_error("RESOURCE_DENIED", self.host.connect, timeout=1)
            # Neither registration may wait on this callback's worker or inspect a peer.
            peer = object.__new__(ProcessBinding)
            peer.check = Mock(side_effect=AssertionError("登记操作不应开始"))
            for operation in (self.host.register_host, self.host.authorize):
                self.assert_error(
                    "RESOURCE_DENIED",
                    operation,
                    peer,
                    ConnectionPolicy(set()),
                    lifetime=10,
                    timeout=1,
                )
            peer.check.assert_not_called()
            other = SimpleNamespace(_lock=threading.Lock(), _exchange=self.exchange)
            self.assertEqual(ControlSession._call(other, "status", {}), {"hosts": 1})
            reply(True, None)

        self.evaluate.side_effect = approve
        self.assertEqual(bound.confirm_rearm(12, timeout=120), {"state": "armed", "generation": 13})
        self.assertEqual(self.deadlines, [self.role.expires_at])
        self.assertEqual(self.writes, ["register", "redeem"])
        self.evaluate.assert_called_once()
        self.context.invalidate.assert_called_once_with()
        self.context.setTouchIDAuthenticationAllowableReuseDuration_.assert_called_once_with(0)
        commands = [call.args[0] for call in self.channel.send.call_args_list]
        self.assertEqual(len({c["nonce"] for c in commands}), len(commands))
        self.assertEqual(commands[-1]["windowCommand"], "submit")
        for sign in (
            self.agent.register_emergency_confirmation,
            self.agent.redeem_emergency_confirmation,
        ):
            self.assertEqual(sign.call_args.args[:2], ("emergency.rearm", 12))
            self.assertEqual(sign.call_args.kwargs["window_id"], bound._native.window_id)
            self.assertEqual(sign.call_args.kwargs["client_id"], self.session.client_id)
        self.assertEqual(bound.status()["state"], "armed")
        self.assertEqual(self.host.status(), {"hosts": 1})
        bound.close()
        self.assertEqual(self.center.removeObserver_.call_count, self.register.call_count)

    def test_binding_rechecks_client_version_and_releases_observers_on_failure(self):
        self.host.grant.binding = replace(self.role, macos_emergency_window=False)
        self.assert_error("ACCESS_DENIED", self.host.bind_macos_emergency_window)
        self.host.grant.binding = replace(self.role, expires_at=time.monotonic() - 1)
        self.assert_error("DEADLINE_EXCEEDED", self.window_host)
        self.host.grant.binding = self.role
        with ThreadPoolExecutor(max_workers=1) as worker:
            self.assert_error(
                "RESOURCE_DENIED", worker.submit(self.host.bind_macos_emergency_window).result
            )
        self.frameworks.assert_not_called()
        calls = 0

        def revise(method, params, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.version += 1
            return self.call(method, params, **kwargs)

        self.control._call = revise
        self.assert_error("ACCESS_DENIED", self.window_host)
        self.assertEqual(calls, 2)
        self.assertEqual(self.deadlines, [self.role.expires_at] * 2)
        self.assertGreater(self.register.call_count, 0)
        self.assertEqual(self.center.removeObserver_.call_count, self.register.call_count)
        self.assert_unsigned()

    def test_wrong_platform_or_window_identity_cannot_use_the_macos_role(self):
        self.assert_error("ACCESS_DENIED", self.host.bind_windows_emergency_window, 123)
        self.assert_error("ACCESS_DENIED", self.host.bind_kde_emergency_window)
        with patch.object(mac.sys, "platform", "linux"):
            self.assert_error("CAPABILITY_NOT_IMPLEMENTED", self.window_host)
        bound = self.window_host()
        for window_id in (
            "windows:43",
            "macos:0:" + "f" * 32,
            "macos:043:" + "f" * 32,
            "macos:43:" + "f" * 31,
            "macos:43:" + "F" * 32,
        ):
            with self.subTest(window_id=window_id):
                self.assert_error(
                    "RESOURCE_DENIED",
                    self.call,
                    "host.emergency.rearm",
                    {
                        "binding": bound._binding,
                        "windowId": window_id,
                        "generation": 12,
                        "deadline": time.monotonic() + 10,
                    },
                    timeout=10,
                    cancel=None,
                )
        self.channel.send.assert_not_called()
        self.assert_unsigned()

    def test_stale_binding_generation_or_incomplete_cleanup_never_prompts(self):
        bound = self.window_host()
        with ThreadPoolExecutor(max_workers=1) as worker:
            self.assert_error("RESOURCE_DENIED", worker.submit(bound.confirm_rearm, 12).result)
        self.assert_error("RESOURCE_DENIED", bound.confirm_rearm, 11)
        for status in ({"cleanup": "pending"}, {"requiresManualTakeover": True}):
            self.agent.emergency_status.return_value = {**self.locked, **status}
            self.assert_error("RESOURCE_DENIED", bound.confirm_rearm, 12)
        self.agent.emergency_status.return_value = self.locked
        with patch.object(self.agent, "session", "new"):
            self.assert_error("ACCESS_DENIED", bound.confirm_rearm, 12)
        self.version += 1
        self.assert_error("ACCESS_DENIED", bound.confirm_rearm, 12)
        self.evaluate.assert_not_called()
        self.assert_unsigned()

    def test_authentication_does_not_survive_revocation_or_a_new_stop(self):
        bound = self.window_host()

        def approve_after_change(_policy, _reason, reply):
            self.version += 1
            reply(True, None)

        self.evaluate.side_effect = approve_after_change
        self.assert_error("ACCESS_DENIED", bound.confirm_rearm, 12)
        new_window = self.window_host()

        def approve_after_stop(_policy, _reason, reply):
            self.agent.emergency_status.return_value = {**self.locked, "generation": 13}
            reply(True, None)

        self.evaluate.side_effect = approve_after_stop
        self.assert_error("RESOURCE_DENIED", new_window.confirm_rearm, 12)
        self.assertEqual(self.context.invalidate.call_count, 2)
        self.assert_unsigned()

    def test_cancelled_authentication_cannot_supply_a_later_reply(self):
        bound = self.window_host()
        old = []
        cancel = threading.Event()

        def interrupt(_policy, _reason, reply):
            old.append(reply)
            cancel.set()

        self.evaluate.side_effect = interrupt
        self.assert_error("CANCELLED", bound.confirm_rearm, 12, cancel=cancel)
        self.context.invalidate.assert_called_once()
        second = Mock()
        self.auth.LAContext.alloc().init.return_value = second

        def decline(_policy, _reason, reply):
            old[0](True, None)
            reply(False, None)

        second.evaluatePolicy_localizedReason_reply_.side_effect = decline
        self.assert_error("RESOURCE_DENIED", bound.confirm_rearm, 12)
        second.invalidate.assert_called_once_with()
        self.assert_unsigned()

    def queue_event(self, action):
        event = object()
        events = iter([event])
        self.next_event.side_effect = lambda *_: next(events, None)

        def dispatch(value):
            self.assertIs(value, event)
            self.assertIs(threading.current_thread(), threading.main_thread())
            action()

        self.app.sendEvent_.side_effect = dispatch

    def test_appkit_dispatches_while_the_engine_waits_for_a_signature(self):
        bound = self.window_host()
        dispatched = threading.Event()

        def invalidate():
            self.window.isVisible.return_value = False
            dispatched.set()

        def wait_for_event(stage):
            self.assertEqual(stage, "register")
            self.queue_event(invalidate)
            self.assertTrue(dispatched.wait(3), "主线程未在独立 Engine 等待期间派发 AppKit 事件")

        self.before_sign = wait_for_event
        self.assert_error("RESOURCE_DENIED", bound.confirm_rearm, 12)
        self.assertEqual(self.writes, [])
        self.agent.redeem_emergency_confirmation.assert_not_called()

    def test_last_event_before_each_signature_and_first_write_rechecks_origin(self):
        for stage in ("register", "redeem"):
            for boundary in ("before_sign", "before_write"):
                for state, key, value, code in (
                    (self.info, "alpha", 0, "RESOURCE_DENIED"),
                    (self.info, "onscreen", False, "RESOURCE_DENIED"),
                    (self.console, "CGSSessionScreenIsLocked", True, "SESSION_UNAVAILABLE"),
                ):
                    with (
                        self.subTest(stage=stage, boundary=boundary, key=key),
                        patch.dict(state),
                    ):
                        bound = self.window_host()
                        self.writes.clear()

                        def inject(actual, expected=stage, target=state, field=key, new=value):
                            if actual == expected:
                                self.queue_event(lambda: target.update({field: new}))

                        with patch.object(self, boundary, inject):
                            self.assert_error(code, bound.confirm_rearm, 12)
                        self.assertEqual(state[key], value)
                        self.assertEqual(self.writes, [] if stage == "register" else ["register"])
                        bound.close()

    def test_final_submission_checks_the_window_again_and_rejects_expired_authority(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                bound = self.window_host()
                self.writes.clear()

                def invalidate(command, *, budget, revoke=expired, window=bound):
                    if command["windowCommand"] == "submit":
                        if revoke:
                            self.version += 1
                        else:
                            self.queue_event(window.close)

                self.channel.send.side_effect = invalidate
                expected = "ACCESS_DENIED" if expired else "RESOURCE_DENIED"
                self.assert_error(expected, bound.confirm_rearm, 12)
                self.assertEqual(self.writes, ["register"])
                self.assertEqual(self.agent.emergency_status.return_value, self.locked)

    def test_lost_receipt_is_uncertain_and_query_is_scoped_to_the_original_agent(self):
        bound = self.window_host()
        dispatches_before = len(self.deadlines)
        sends_before = self.channel.send.call_count
        writes_before = len(self.writes)
        register = self.agent.register_emergency_confirmation
        redeem = self.agent.redeem_emergency_confirmation
        register_before, redeem_before = register.call_count, redeem.call_count
        self.lose_receipt = True
        with self.assertRaises(DeskWeaveError) as caught:
            bound.confirm_rearm(12)
        try:
            self.assertEqual(caught.exception.code, "EFFECT_UNCERTAIN")
        except AssertionError as failure:
            error = caught.exception
            if error.code == "DEADLINE_EXCEEDED":
                failure_type = (
                    "remote_failure" if isinstance(error, RemoteFailure) else "deskweave_error"
                )
                submit_seen = any(
                    sent.args
                    and type(sent.args[0]) is dict
                    and sent.args[0].get("windowCommand") == "submit"
                    for sent in self.channel.send.call_args_list[sends_before:]
                )
                observed_writes = self.writes[writes_before:]
                failure.add_note(
                    f"Mac host lost-receipt case: failure_type={failure_type}, "
                    f"dispatch_call_prepared={len(self.deadlines) > dispatches_before}, "
                    f"register_mock_called={register.call_count > register_before}, "
                    f"redeem_mock_called={redeem.call_count > redeem_before}, "
                    f"register_fake_write={'register' in observed_writes}, "
                    f"redeem_fake_write={'redeem' in observed_writes}, "
                    f"submit_mock_called={submit_seen}"
                )
            raise
        self.assertEqual(caught.exception.retry, "afterQuery")
        self.assertEqual(caught.exception.details, {"agentEpoch": self.agent.epoch})
        self.assertEqual(self.writes, ["register", "redeem"])
        self.assertEqual(bound.status()["state"], "armed")
        self.agent.epoch = "restarted"
        self.assert_error("SESSION_UNAVAILABLE", bound.status)
        self.evaluate.assert_called_once()
