"""Check the macOS confirmation contract with synthetic AppKit and LAContext objects."""

from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from itertools import product
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.agent import _signature_result
from deskweave.engine import _macos_emergency as mac
from deskweave.engine.service import Engine, Session
from deskweave.errors import DeskWeaveError
from deskweave.transport.native._common import Budget, GuardedFrameWrite


class MacEmergencyFixture(unittest.TestCase):
    def setUp(self):
        self.session = Session("session", "client", frozenset(), None, True)
        self.agent = Mock(
            epoch="agent-a", session="channel", running=True, workspace_id="workspace"
        )
        self.locked = {
            "state": "locked",
            "generation": 12,
            "requiresManualTakeover": False,
            "cleanup": "succeeded",
        }
        self.agent.emergency_status.return_value = self.locked
        self.agent.register_emergency_confirmation.return_value = "grant"
        self.agent.redeem_emergency_confirmation.return_value = {"state": "armed", "generation": 13}
        self.engine = SimpleNamespace(
            _desktop_agent=self.agent,
            _desktop_stopping=threading.Event(),
            _desktop_lock=threading.Lock(),
            _mutex=threading.RLock(),
            _sessions={"session": self.session},
            workspace=SimpleNamespace(id="workspace"),
        )

        self.enterContext(patch.object(mac, "sys", SimpleNamespace(platform="darwin")))
        self.enterContext(
            patch.object(
                mac,
                "os",
                SimpleNamespace(getuid=lambda: 501, geteuid=lambda: 501, getpid=lambda: 32),
            )
        )
        self.kit = Mock()
        self.loop = Mock(
            kCFRunLoopRunFinished=1,
            kCFRunLoopRunStopped=2,
            kCFRunLoopRunTimedOut=3,
            kCFRunLoopRunHandledSource=4,
        )
        self.loop.CFRunLoopRunInMode.return_value = self.loop.kCFRunLoopRunTimedOut
        self.loop.CFRunLoopGetNextTimerFireDate.return_value = 0.0
        self.loop.CFAbsoluteTimeGetCurrent.return_value = 10.0
        self.foundation = Mock()
        self.graphics = Mock(
            kCGSessionUserIDKey="uid",
            kCGSessionLoginDoneKey="login",
            kCGSessionOnConsoleKey="console",
            kCGSessionConsoleSetKey="set",
            kCGWindowOwnerPID="pid",
            kCGWindowNumber="number",
            kCGWindowIsOnscreen="onscreen",
            kCGWindowAlpha="alpha",
        )
        self.auth = Mock(
            LAPolicyDeviceOwnerAuthenticationWithBiometricsOrCompanion=4,
            LAErrorDomain="local-auth",
            LAErrorUserCancel=-2,
            LAErrorAppCancel=-9,
            LAErrorSystemCancel=-4,
            LAErrorBiometryNotAvailable=-6,
            LAErrorBiometryNotEnrolled=-7,
            LAErrorCompanionNotAvailable=-11,
        )
        self.frameworks = self.enterContext(
            patch.object(
                mac,
                "_frameworks",
                return_value=(self.kit, self.loop, self.foundation, self.auth, self.graphics),
            )
        )
        self.console = {"uid": 501, "console": True, "login": True, "set": 1}
        self.info = {"pid": 32, "number": 43, "onscreen": True, "alpha": 1}
        self.graphics.CGSessionCopyCurrentDictionary.return_value = self.console
        self.graphics.CGWindowListCopyWindowInfo.return_value = [self.info]
        self.window = Mock()
        for method, result in {
            "windowNumber": 43,
            "isKeyWindow": True,
            "isVisible": True,
            "isOnActiveSpace": True,
            "isMiniaturized": False,
            "parentWindow": None,
            "attachedSheet": None,
        }.items():
            getattr(self.window, method).return_value = result
        self.app = self.kit.NSApplication.sharedApplication()
        self.next_event = self.app.nextEventMatchingMask_untilDate_inMode_dequeue_
        self.next_event.return_value = None
        self.app.isActive.return_value = True
        self.app.keyWindow.return_value = self.app.mainWindow.return_value = self.window
        self.workspace = self.kit.NSWorkspace.sharedWorkspace()
        self.workspace.frontmostApplication().processIdentifier.return_value = 32
        self.center = self.foundation.NSNotificationCenter.defaultCenter()
        self.register = self.center.addObserverForName_object_queue_usingBlock_
        self.context = self.auth.LAContext.alloc().init()
        self.evaluate = self.context.evaluatePolicy_localizedReason_reply_
        self.evaluate.side_effect = lambda _policy, _reason, reply: reply(True, None)

    def bind(self, session=None):
        return self.enterContext(
            Engine.bind_macos_emergency_window(self.engine, session or self.session)
        )

    def assert_error(self, expected, action, *args, **kwargs):
        with self.assertRaises(DeskWeaveError) as caught:
            action(*args, **kwargs)
        self.assertEqual(caught.exception.code, expected)

    def assert_unsigned(self):
        self.agent.register_emergency_confirmation.assert_not_called()
        self.agent.redeem_emergency_confirmation.assert_not_called()


class MacEmergencyTests(MacEmergencyFixture):
    def test_unsupported_platform_or_missing_extra_does_not_prompt(self):
        mac.sys.platform = "linux"
        self.assert_error("CAPABILITY_NOT_IMPLEMENTED", self.bind)
        self.frameworks.assert_not_called()
        mac.sys.platform = "darwin"
        with (
            patch.dict("sys.modules", {"AppKit": None}),
            patch.object(mac, "_frameworks", self.original_frameworks),
        ):
            self.assert_error("CAPABILITY_NOT_IMPLEMENTED", self.bind)
        self.assert_unsigned()

    original_frameworks = staticmethod(mac._frameworks)

    def test_nonlocal_replaced_and_wrong_thread_sessions_are_rejected_before_binding(self):
        remote = Session("remote", "client", frozenset(), None, False)
        self.engine._sessions["remote"] = remote
        self.assert_error("ACCESS_DENIED", self.bind, remote)
        self.assert_error(
            "ACCESS_DENIED", self.bind, Session("session", "client", frozenset(), None, True)
        )
        with ThreadPoolExecutor(max_workers=1) as worker:
            self.assert_error("RESOURCE_DENIED", worker.submit(self.bind).result)
        self.frameworks.assert_not_called()

    def test_binds_both_signatures_to_same_client_and_generation(self):
        binding = self.bind()
        result = binding.confirm_rearm(12)
        self.assertEqual(result, {"state": "armed", "generation": 13})
        self.context.setTouchIDAuthenticationAllowableReuseDuration_.assert_called_once_with(0)
        self.context.setLocalizedFallbackTitle_.assert_called_once_with("")
        self.context.invalidate.assert_called_once_with()
        policy, reason, _reply = self.evaluate.call_args.args
        self.assertEqual(policy, 4)
        self.assertIn("解除第 12 代桌面急停", reason)
        register = self.agent.register_emergency_confirmation.call_args
        redeem = self.agent.redeem_emergency_confirmation.call_args
        self.assertEqual(register.args, ("emergency.rearm", 12))
        self.assertEqual(redeem.args, ("emergency.rearm", 12, "grant"))
        for call in (register, redeem):
            self.assertEqual(call.kwargs["window_id"], binding._native.window_id)
            self.assertEqual(call.kwargs["client_id"], self.session.client_id)
        binding.close()
        binding.close()
        self.assertEqual(self.center.removeObserver_.call_count, self.register.call_count)
        self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)

    def test_unauthorized_agent_changed_generation_and_unverified_cleanup_never_prompt(self):
        binding = self.bind()
        for override in (
            {"generation": 11},
            {"state": "armed"},
            {"requiresManualTakeover": True},
            {"cleanup": "pending"},
            {"cleanup": "failed"},
        ):
            with self.subTest(override=override):
                self.agent.emergency_status.return_value = {**self.locked, **override}
                self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
        self.agent.emergency_status.return_value = self.locked
        self.agent.epoch = "restarted"
        self.assert_error("SESSION_UNAVAILABLE", binding.confirm_rearm, 12)
        self.evaluate.assert_not_called()
        self.assert_unsigned()

    def test_session_and_windowserver_changes_invalidate_original_binding(self):
        for obj, key, bad in (
            (self.console, "uid", 502),
            (self.console, "console", False),
            (self.console, "login", False),
            (self.console, "CGSSessionScreenIsLocked", True),
            (self.console, "set", 2),
            (self.info, "pid", 33),
            (self.info, "number", 44),
            (self.info, "onscreen", False),
            (self.info, "alpha", 0),
        ):
            with self.subTest(key=key):
                binding = self.bind()
                with patch.dict(obj, {key: bad}):
                    self.assert_error(
                        "SESSION_UNAVAILABLE" if obj is self.console else "RESOURCE_DENIED",
                        binding.confirm_rearm,
                        12,
                    )
                self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
        self.evaluate.assert_not_called()
        self.assert_unsigned()

    def test_cancellation_fallback_unavailable_and_inconsistent_answers_fail_closed(self):
        for accepted, code, expected in (
            (False, -2, "CANCELLED"),
            (False, -4, "CANCELLED"),
            (False, -3, "RESOURCE_DENIED"),
            (False, -6, "CAPABILITY_NOT_IMPLEMENTED"),
            (False, -7, "CAPABILITY_NOT_IMPLEMENTED"),
            (False, -11, "CAPABILITY_NOT_IMPLEMENTED"),
            (True, -1, "RESOURCE_DENIED"),
            (False, None, "RESOURCE_DENIED"),
            (1, None, "RESOURCE_DENIED"),
        ):
            with self.subTest(accepted=accepted, code=code):
                error = None if code is None else Mock()
                if error is not None:
                    error.code.return_value = code
                    error.domain.return_value = "local-auth"

                def respond(_policy, _reason, reply, result=(accepted, error)):
                    reply(*result)

                self.evaluate.side_effect = respond
                self.assert_error(expected, self.bind().confirm_rearm, 12)
        self.assertEqual(self.context.invalidate.call_count, 9)
        self.assert_unsigned()

    def test_expired_reply_cannot_approve_later_request(self):
        binding = self.bind()
        stale = []
        cancel = threading.Event()

        def cancel_request(_policy, _reason, reply):
            stale.append(reply)
            cancel.set()

        self.evaluate.side_effect = cancel_request
        self.assert_error("CANCELLED", binding.confirm_rearm, 12, cancel=cancel)
        self.context.invalidate.assert_called_once_with()
        second = Mock()
        self.auth.LAContext.alloc().init.return_value = second

        def deliver_stale(_policy, _reason, _reply):
            stale[0](True, None)

        second.evaluatePolicy_localizedReason_reply_.side_effect = deliver_stale
        budget = Budget(30)
        confirmation = mac._Confirmation(binding._native, budget)
        with patch.object(
            binding._native, "poll", side_effect=lambda _: setattr(budget, "deadline", 0)
        ) as wait:
            self.assert_error("DEADLINE_EXCEEDED", confirmation.confirm_rearm, 12, lambda: None)
        wait.assert_called_once()
        second.invalidate.assert_called_once_with()
        self.assert_unsigned()

    def test_foreign_workspace_activation_revokes_even_after_focus_returns(self):
        binding = self.bind()
        watch = self.workspace.notificationCenter().addObserverForName_object_queue_usingBlock_
        activated = next(
            call.args[3]
            for call in watch.call_args_list
            if call.args[0] is self.kit.NSWorkspaceDidActivateApplicationNotification
        )
        running = Mock()
        note = Mock()
        note.userInfo.return_value = {self.kit.NSWorkspaceApplicationKey: running}
        running.processIdentifier.return_value = 32
        activated(note)
        binding._native.check_foreground()
        running.processIdentifier.return_value = 72
        activated(note)
        running.processIdentifier.return_value = 32
        activated(note)
        self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
        self.evaluate.assert_not_called()
        self.assert_unsigned()

    def _queue_during_send(self, stage, boundary, callback):
        pending = []
        wrote = []
        refused = []
        sender = threading.Lock()
        dispatch_threads = []

        timer = object()

        def next_timer(_loop, _mode):
            return 9.0 if pending and pending[0] is timer else 0.0

        def drain(_mode, _seconds, _return_after_source):
            if not pending:
                return self.loop.kCFRunLoopRunTimedOut
            event = pending.pop(0)
            if event is timer:
                return self.loop.kCFRunLoopRunTimedOut
            dispatch_threads.append(threading.current_thread())
            event()
            return self.loop.kCFRunLoopRunHandledSource

        def inject():
            # A queued unrelated source must not hide the next activation.
            pending.extend([lambda: None, lambda: callback(sender)])

        probe = mac._HostChecks.check_foreground

        def queue_after_probe(host):
            # Target the last dispatch before writing, even if authorization also reads the window.
            probe(host)
            if boundary == "timer":
                pending.extend([timer, timer, timer])
                inject()
            else:
                events = iter((object(), object()))
                self.next_event.side_effect = lambda *_: next(events, None)
                self.app.sendEvent_.side_effect = dispatch

        def dispatch(event):
            dispatch_threads.append(threading.current_thread())
            if len(dispatch_threads) == 2:
                callback(sender)

        def send(kind, kwargs):
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            budget = Budget(5, cancel=kwargs["cancel"], checkpoint=kwargs["revalidate"])
            request = Mock()
            if (kind, "signature") == (stage, boundary):
                request.poll.side_effect = (None, bytes(64))
                initial = request.poll

                def poll():
                    result = initial()
                    if result is None:
                        inject()
                    return result

                request = SimpleNamespace(poll=poll)
            else:
                request.poll.return_value = bytes(64)
            _signature_result(request, budget)
            guarded = GuardedFrameWrite(budget, threading.Event())
            with sender, ExitStack() as scope:
                if (kind, "write") == (stage, boundary):
                    inject()
                if kind == stage and boundary in ("timer", "appkit"):
                    scope.enter_context(
                        patch.object(mac._HostChecks, "check_foreground", queue_after_probe)
                    )
                try:
                    guarded.before_write()
                except DeskWeaveError:
                    refused.append(guarded.refused and not guarded.submitted)
                    raise
                guarded.submitted = True
                wrote.append(kind)
            return "grant" if kind == "register" else {"state": "armed", "generation": 13}

        def register(*_args, **kwargs):
            return send("register", kwargs)

        def redeem(*_args, **kwargs):
            return send("redeem", kwargs)

        self.agent.register_emergency_confirmation.side_effect = register
        self.agent.redeem_emergency_confirmation.side_effect = redeem
        self.loop.CFRunLoopRunInMode.side_effect = drain
        self.loop.CFRunLoopGetNextTimerFireDate.side_effect = next_timer
        return wrote, refused, dispatch_threads

    def test_instant_authentication_reply_still_drains_queued_focus_loss(self):
        binding = self.bind()
        lost_key = next(
            call.args[3]
            for call in self.register.call_args_list
            if call.args[0] is self.kit.NSWindowDidResignKeyNotification
        )

        def approve(_policy, _reason, reply):
            def delayed(_mode, _seconds, _return_after_source):
                lost_key(None)
                return self.loop.kCFRunLoopRunHandledSource

            self.loop.CFRunLoopRunInMode.side_effect = delayed
            reply(True, None)

        self.evaluate.side_effect = approve
        self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
        self.context.invalidate.assert_called_once_with()
        self.assert_unsigned()

    def test_pending_switch_away_and_back_cannot_cross_either_signature_or_write(self):
        for stage in ("register", "redeem"):
            for boundary in ("signature", "write", "timer"):
                with self.subTest(stage=stage, boundary=boundary):
                    binding = self.bind()
                    center = self.workspace.notificationCenter()
                    watch = center.addObserverForName_object_queue_usingBlock_
                    activated = watch.call_args.args[3]

                    def switch(_lock, notify=activated):
                        for pid in (87, 32):
                            running = Mock()
                            running.processIdentifier.return_value = pid
                            note = Mock()
                            note.userInfo.return_value = {
                                self.kit.NSWorkspaceApplicationKey: running
                            }
                            notify(note)

                    wrote, refused, threads = self._queue_during_send(stage, boundary, switch)
                    self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
                    self.assertEqual(wrote, [] if stage == "register" else ["register"])
                    self.assertEqual(refused, [] if boundary == "signature" else [True])
                    self.assertEqual(threads, [threading.main_thread()] * 2)

    def test_appkit_window_close_or_switch_dispatched_before_each_guarded_write(self):
        for stage in ("register", "redeem"):
            for name in (
                self.kit.NSWindowWillCloseNotification,
                self.kit.NSWindowDidResignKeyNotification,
            ):
                with self.subTest(stage=stage, name=name):
                    self.next_event.side_effect = None
                    binding = self.bind()
                    invalidate = next(
                        call.args[3]
                        for call in reversed(self.register.call_args_list)
                        if call.args[0] is name
                    )
                    wrote, refused, threads = self._queue_during_send(
                        stage, "appkit", lambda _lock, notify=invalidate: notify(None)
                    )
                    self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
                    self.assertEqual(wrote, [] if stage == "register" else ["register"])
                    self.assertEqual(refused, [True])
                    self.assertEqual(threads, [threading.main_thread()] * 2)

    def _assert_rearm_refusal_with_deadline_source(self, binding, expected):
        checks = {"host": 0, "send": 0}
        expiries = []
        reported = None

        class ObservedBudget(Budget):
            def __init__(self, *args, role, **kwargs):
                super().__init__(*args, **kwargs)
                self._role = role

            def check_time(self):
                checks[self._role] += 1
                try:
                    return super().check_time()
                except DeskWeaveError as error:
                    if error.code == "DEADLINE_EXCEEDED":
                        expiries.append((error, self._role))
                    raise

        def confirm(generation):
            nonlocal reported
            try:
                return binding.confirm_rearm(generation)
            except DeskWeaveError as error:
                reported = error
                raise

        try:
            with (
                patch.object(mac, "Budget", partial(ObservedBudget, role="host")),
                patch(f"{__name__}.Budget", partial(ObservedBudget, role="send")),
            ):
                self.assert_error(expected, confirm, 12)
        except AssertionError as failure:
            if reported is not None and reported.code == "DEADLINE_EXCEEDED":
                same = {role for err, role in expiries if err is reported}
                distinct = {
                    role: sum(err is not reported and entry == role for err, entry in expiries)
                    for role in checks
                }
                if same:
                    detail = f"same exception caught by {' and '.join(sorted(same))}"
                elif any(distinct.values()):
                    detail = "only different deadline exceptions caught"
                elif any(checks.values()):
                    detail = "checks invoked without catching a deadline exception"
                else:
                    detail = "neither check invoked"
                failure.add_note(
                    f"Rearm deadline budget: {detail}; "
                    f"other host deadline captures={distinct['host']}; "
                    f"other send deadline captures={distinct['send']}; "
                    f"host checks={checks['host']}; send checks={checks['send']}"
                )
            raise

    def test_rearm_deadline_note_distinguishes_observed_exception_identity(self):
        final = DeskWeaveError("DEADLINE_EXCEEDED", "expired")
        different = DeskWeaveError("DEADLINE_EXCEEDED", "expired")
        another = DeskWeaveError("DEADLINE_EXCEEDED", "expired")

        cases = (
            (("host", final), ("send", final)),
            (("host", final), ("send", different)),
            (("host", None), ("send", final)),
            (("host", different), ("send", None)),
            (("host", different), ("host", another), ("host", final), ("send", None)),
            (("host", None), ("send", None)),
            (),
        )
        expected = (
            ("same exception caught by host and send", 0, 0),
            ("same exception caught by host", 0, 1),
            ("same exception caught by send", 0, 0),
            ("only different deadline exceptions caught", 1, 0),
            ("same exception caught by host", 2, 0),
            ("checks invoked without catching a deadline exception", 0, 0),
            ("neither check invoked", 0, 0),
        )
        for calls, (detail, other_host, other_send) in zip(cases, expected, strict=True):
            with self.subTest(detail=detail, other_host=other_host, other_send=other_send):

                def confirm(_generation, calls=calls):
                    for role, error in calls:
                        budget = (mac.Budget if role == "host" else Budget)(1)
                        if error is None:
                            self.assertEqual(budget.check_time(), 0.01)
                        else:
                            with self.assertRaises(DeskWeaveError) as caught:
                                budget.check_time()
                            self.assertIs(caught.exception, error)
                    raise final

                outcomes = [error if error is not None else 0.01 for _, error in calls]
                with (
                    patch.object(Budget, "check_time", side_effect=outcomes) as check,
                    self.assertRaises(AssertionError) as failure,
                ):
                    self._assert_rearm_refusal_with_deadline_source(
                        SimpleNamespace(confirm_rearm=confirm), "RESOURCE_DENIED"
                    )
                self.assertEqual(check.call_count, len(calls))
                host = sum(role == "host" for role, _ in calls)
                send = len(calls) - host
                self.assertEqual(
                    failure.exception.__notes__,
                    [
                        f"Rearm deadline budget: {detail}; "
                        f"other host deadline captures={other_host}; "
                        f"other send deadline captures={other_send}; "
                        f"host checks={host}; send checks={send}"
                    ],
                )

    def test_rearm_deadline_note_keeps_other_refusals_and_original_assertion(self):
        cancelled = DeskWeaveError("CANCELLED", "cancelled")

        def confirm(_generation):
            with self.assertRaises(DeskWeaveError) as caught:
                mac.Budget(1).check_time()
            self.assertIs(caught.exception, cancelled)
            raise cancelled

        binding = SimpleNamespace(confirm_rearm=confirm)
        with patch.object(Budget, "check_time", side_effect=cancelled) as check:
            self._assert_rearm_refusal_with_deadline_source(binding, "CANCELLED")
            with self.assertRaises(AssertionError) as failure:
                self._assert_rearm_refusal_with_deadline_source(binding, "RESOURCE_DENIED")
        self.assertEqual(check.call_count, 2)
        self.assertFalse(getattr(failure.exception, "__notes__", []))

    def test_last_dispatch_rechecks_window_and_console_without_notifications(self):
        changes = (
            (self.info, "alpha", 0, "RESOURCE_DENIED"),
            (self.info, "onscreen", False, "RESOURCE_DENIED"),
            (self.console, "CGSSessionScreenIsLocked", True, "SESSION_UNAVAILABLE"),
            (self.info, "alpha", 0.5, None),
        )
        for stage, boundary, change in product(
            ("register", "redeem"), ("timer", "appkit"), changes
        ):
            state, key, value, error = change
            with (
                self.subTest(stage=stage, boundary=boundary, key=key, value=value),
                patch.dict(state),
            ):
                binding = self.bind()

                def update(_lock, target=state, field=key, new=value):
                    target[field] = new

                wrote, refused, threads = self._queue_during_send(stage, boundary, update)
                if error is None:
                    self.assertEqual(
                        binding.confirm_rearm(12), {"state": "armed", "generation": 13}
                    )
                    self.assertEqual(wrote, ["register", "redeem"])
                    self.assertEqual(refused, [])
                else:
                    if (
                        stage == "register"
                        and boundary == "timer"
                        and state is self.info
                        and key == "onscreen"
                        and value is False
                    ):
                        self._assert_rearm_refusal_with_deadline_source(binding, error)
                    else:
                        self.assert_error(error, binding.confirm_rearm, 12)
                    self.assertEqual(wrote, [] if stage == "register" else ["register"])
                    self.assertEqual(refused, [True])
                self.assertEqual(threads, [threading.main_thread()] * 2)
                self.assertEqual(state[key], value)

    def test_appkit_event_while_waiting_invalidates_even_if_approved_by_callback(self):
        binding = self.bind()
        event = object()

        def evaluate(_policy, _reason, reply):
            self.next_event.return_value = event

            def dispatch(queued):
                self.assertIs(queued, event)
                binding.close()
                reply(True, None)

            self.app.sendEvent_.side_effect = dispatch

        self.evaluate.side_effect = evaluate
        self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
        self.context.invalidate.assert_called_once_with()
        self.app.sendEvent_.assert_called_once_with(event)
        self.assert_unsigned()

    def test_appkit_dispatches_pending_click_at_bind_even_after_stopped_run_loop(self):
        event = object()
        self.next_event.side_effect = (event, None)
        self.loop.CFRunLoopRunInMode.return_value = self.loop.kCFRunLoopRunStopped

        def switch(queued):
            self.assertIs(queued, event)
            for call in self.register.call_args_list:
                if call.args[0] is self.kit.NSWindowDidResignKeyNotification:
                    call.args[3](None)

        self.app.sendEvent_.side_effect = switch
        self.assert_error("RESOURCE_DENIED", self.bind)
        self.app.sendEvent_.assert_called_once_with(event)
        self.assert_unsigned()

    def test_stopped_run_loop_is_retried_without_invalidating_console(self):
        self.loop.CFRunLoopRunInMode.side_effect = (
            self.loop.kCFRunLoopRunStopped,
            self.loop.kCFRunLoopRunTimedOut,
        )
        self.bind()
        self.assertEqual(self.next_event.call_count, 2)
        for call in self.next_event.call_args_list:
            mask, _date, mode, dequeue = call.args
            self.assertIs(mask, self.kit.NSAnyEventMask)
            self.assertIs(mode, self.foundation.NSDefaultRunLoopMode)
            self.assertTrue(dequeue)

    def test_pending_revocation_and_cancellation_before_redeem_are_observed(self):
        cancel = threading.Event()
        for code, action in (
            ("ACCESS_DENIED", self.engine._sessions.clear),
            ("CANCELLED", cancel.set),
        ):
            with self.subTest(code=code):
                self.engine._sessions["session"] = self.session
                binding = self.bind()
                wrote, refused, _ = self._queue_during_send(
                    "redeem", "write", lambda _lock, act=action: act()
                )
                self.assert_error(code, binding.confirm_rearm, 12, cancel=cancel)
                self.assertEqual(wrote, ["register"])
                self.assertEqual(refused, [True])

    def test_reentrant_close_can_join_the_sender_during_guarded_write(self):
        joined = []

        def close(lock):
            self.agent.running = False
            joined.append(lock.acquire(timeout=2))
            if joined[-1]:
                lock.release()

        wrote, refused, _ = self._queue_during_send("register", "write", close)
        self.assert_error("SESSION_UNAVAILABLE", self.bind().confirm_rearm, 12)
        self.assertEqual(joined, [True])
        self.assertEqual(wrote, [])
        self.assertEqual(refused, [True])

    def test_future_timer_does_not_block_idle_turn_or_wait_for_its_fire_date(self):
        binding = self.bind()
        self.loop.CFRunLoopRunInMode.reset_mock()
        self.loop.CFRunLoopGetNextTimerFireDate.return_value = 11.0
        binding._native.drain(Budget(1))
        poll = self.loop.CFRunLoopRunInMode
        poll.assert_called_once()
        mode, seconds, once = poll.call_args.args
        self.assertIs(mode, self.loop.kCFRunLoopDefaultMode)
        self.assertTrue(once)
        self.assertGreater(seconds, 0)
        self.assertLessEqual(seconds, 0.001)

    def test_busy_run_loop_cannot_outlive_the_authorization_budget(self):
        binding = self.bind()
        budget = Budget(10)

        def never_idle(_mode, _seconds, _return_after_source):
            budget.deadline = 0
            return self.loop.kCFRunLoopRunHandledSource

        self.loop.CFRunLoopRunInMode.side_effect = never_idle
        with patch.object(mac, "Budget", return_value=budget):
            self.assert_error("DEADLINE_EXCEEDED", binding.confirm_rearm, 12)
        self.evaluate.assert_not_called()
        self.assert_unsigned()

    def test_focus_change_even_if_restored_revokes_before_redeem(self):
        binding = self.bind()
        lost_key = next(
            call.args[3]
            for call in self.register.call_args_list
            if call.args[0] is self.kit.NSWindowDidResignKeyNotification
        )

        def sign(*_args, **kwargs):
            lost_key(None)
            kwargs["revalidate"]()
            return "grant"

        self.agent.register_emergency_confirmation.side_effect = sign
        self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
        self.agent.redeem_emergency_confirmation.assert_not_called()

    def test_approval_is_discarded_after_reentrant_session_revocation(self):
        binding = self.bind()

        def revoke(_policy, _reason, reply):
            self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
            self.engine._sessions.clear()
            reply(True, None)

        self.evaluate.side_effect = revoke
        self.assert_error("ACCESS_DENIED", binding.confirm_rearm, 12)
        self.context.invalidate.assert_called_once_with()
        self.assert_unsigned()

    def test_new_stop_during_prompt_prevents_both_signatures(self):
        binding = self.bind()
        self.agent.emergency_status.side_effect = [self.locked, {**self.locked, "generation": 13}]
        self.assert_error("RESOURCE_DENIED", binding.confirm_rearm, 12)
        self.evaluate.assert_called_once()
        self.assert_unsigned()

    def test_invalidation_while_waiting_prevents_late_success(self):
        binding = self.bind()
        budget = Budget(2)
        replies = []
        self.evaluate.side_effect = lambda _policy, _reason, reply: replies.append(reply)

        def interrupt(_interval):
            binding.close()
            replies[0](True, None)

        with patch.object(binding._native, "poll", side_effect=interrupt):
            confirmation = mac._Confirmation(binding._native, budget)
            self.assert_error("RESOURCE_DENIED", confirmation.confirm_rearm, 12, lambda: None)
        self.context.invalidate.assert_called_once()
        self.assert_unsigned()
