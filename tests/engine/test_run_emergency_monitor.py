import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, current_thread
from unittest.mock import Mock, patch

from deskweave.agent import AgentProcess
from deskweave.engine.run_emergency import RunEmergency
from deskweave.errors import DeskWeaveError
from deskweave.json import digest

ARMED = {
    "state": "armed",
    "generation": 2,
    "cleanup": "notRequired",
    "requiresManualTakeover": False,
}
LOCKED = {**ARMED, "state": "locked", "generation": 3, "cleanup": "pending"}
RELEASED = {
    "leaseId": "lease",
    "agentEpoch": "epoch",
    "generation": 12,
    "state": "released",
    "cleanup": "succeeded",
    "reason": "EMERGENCY_LOCKED",
    "pauseSnapshot": None,
    "lastResumeAttemptId": None,
}
PENDING = {
    **RELEASED,
    "state": "uncertain",
    "cleanup": "pending",
    "reason": "INPUT_RELEASE_PENDING",
}


def pause_status(*, held=(), cursor=None, token=None, identity="point", targets=None):
    targets = targets or [
        {"targetToken": token or "target", "targetVersion": "1", "topologyVersion": "1"}
    ]
    payload = {
        "pauseId": identity,
        "agentEpoch": "epoch",
        "leaseId": "lease",
        "generation": 11,
        "cursor": cursor,
        "inputTargetToken": token,
        "pointer": {"x": 42, "y": -1},
        "targetStateHash": digest(targets),
        "heldInputsHash": digest(list(held)),
    }
    snapshot = {
        **payload,
        "targets": targets,
        "heldInputs": list(held),
        "createdAt": "2026-01-01T00:00:00Z",
        "expiresAt": "2099-01-01T00:30:00Z",
        "checkpointHash": digest(payload),
    }
    return {
        **RELEASED,
        "generation": 11,
        "state": "paused",
        "cleanup": "succeeded" if held else "notRequired",
        "reason": None,
        "pauseSnapshot": snapshot,
    }


class _Agent(AgentProcess):
    """Keep the AgentProcess call path and replace only the desktop responses."""

    running = True

    def __init__(self, monitor):
        self._run_emergency = monitor
        self._stopping = Event()
        self.workspace_id, self.epoch, self.session = "workspace", "epoch", "session"
        self.emergency_status = Mock(return_value=ARMED)
        self.lease_status = Mock(return_value=RELEASED)
        self.acquire = Mock(side_effect=self._grant)
        self.pause = Mock(side_effect=self._pause)
        self.resume = Mock(side_effect=self._resume)
        self.renew = Mock(side_effect=self._renew)
        self.release = Mock(return_value={"generation": 12, "cleanup": "succeeded"})

    def _grant(self, params):
        return {
            "runId": params["runId"],
            "leaseId": "lease",
            "agentEpoch": self.epoch,
            "generation": 11,
            "expiresInMs": 2000,
        }

    def _renew(self, params):
        return {**self._grant(self.acquire.call_args.args[0]), **params}

    def _pause(self, _params):
        status = pause_status(identity=f"point-{self.pause.call_count}")
        self.lease_status.return_value = status
        return status

    def _resume(self, params):
        status = {
            **RELEASED,
            "reason": None,
            "generation": params["generation"],
            "state": "active",
            "cleanup": "notRequired",
            "lastResumeAttemptId": params["resumeAttemptId"],
        }
        self.lease_status.return_value = status
        return status

    def _exchange_frame(self, key, outgoing, *, budget, refresh_deadline, guarded_write):
        if guarded_write is not None:
            guarded_write.before_write()
            guarded_write.submitted = True
        call = {
            "lease.acquire": self.acquire,
            "lease.release": self.release,
            "lease.pause": self.pause,
            "lease.resume": self.resume,
            "lease.renew": self.renew,
        }[outgoing["method"]]
        reply = {"protocolVersion": "1.0", "kind": "response", "replyTo": key}
        try:
            result = call(outgoing["params"])
        except DeskWeaveError as error:
            return dict(reply, ok=False, error=error.as_dict())
        return dict(reply, ok=True, result=result)


class RunEmergencyMonitorTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Mock()
        self.monitor = RunEmergency("workspace", lambda: self.agent, self.runtime)
        self.addCleanup(self.monitor.close)
        self.agent = _Agent(self.monitor)
        self.monitor.register("run")
        # Advance the actual polling logic explicitly except in the shutdown test.
        self.manual = patch.object(self.monitor, "_start")
        self.manual.start()
        self.addCleanup(self.manual.stop)

    def signals(self, run="run"):
        return [
            call.args[1:] for call in self.runtime.emergency.call_args_list if call.args[0] == run
        ]

    def test_unregistered_acquire_is_passed_through_without_polling(self):
        grant = self.agent.lease_acquire("external", ["target"])
        self.assertEqual(grant["runId"], "external")
        self.monitor._poll()
        self.agent.emergency_status.assert_not_called()
        self.agent.lease_status.assert_not_called()
        self.runtime.emergency.assert_not_called()

    def test_lock_while_queued_stops_before_the_agent_refuses_the_waiter(self):
        queued, refused = Event(), Event()

        def wait_for_refusal(_params):
            queued.set()
            self.assertTrue(refused.wait(3))
            raise DeskWeaveError("RESOURCE_DENIED", "急停清空等待队列。")

        self.agent.acquire.side_effect = wait_for_refusal
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.agent.lease_acquire, "run", ["target"], wait_ms=5000)
            try:
                self.assertTrue(queued.wait(2))
                self.agent.emergency_status.return_value = LOCKED
                self.monitor._poll()
                self.assertEqual(self.signals(), [("stopping", "pending")])
            finally:
                refused.set()
            self.assertEqual(result.exception(timeout=2).code, "RESOURCE_DENIED")
        self.assertEqual(self.signals()[-1], ("cancelled", "notRequired"))
        self.agent.lease_status.assert_not_called()

    def _refusal_after_timeout(self, status):
        def refuse(_params):
            self.agent.emergency_status.side_effect = DeskWeaveError("DEADLINE_EXCEEDED", "超时。")
            raise DeskWeaveError("RESOURCE_DENIED", "未授予租约。")

        self.agent.acquire.side_effect = refuse
        with self.assertRaises(DeskWeaveError) as refused:
            self.agent.lease_acquire("run", ["target"], wait_ms=5000)
        self.assertEqual(refused.exception.code, "RESOURCE_DENIED")
        self.agent.emergency_status.side_effect = None
        self.agent.emergency_status.return_value = status
        self.monitor._poll()
        self.agent.lease_status.assert_not_called()

    def test_refused_waiter_reconciles_a_lock_after_the_first_status_timeout(self):
        self._refusal_after_timeout(LOCKED)
        self.assertEqual(self.signals(), [("cancelled", "notRequired")])

    def test_refused_waiter_reconciles_a_fast_rearm_after_the_first_status_timeout(self):
        self._refusal_after_timeout({**ARMED, "generation": 4})
        self.assertEqual(self.signals(), [("cancelled", "notRequired")])

    def test_ordinary_refusal_in_the_same_generation_forgets_the_waiter(self):
        self._refusal_after_timeout(ARMED)
        self.monitor.observe(self.agent, "epoch", "session", LOCKED)
        self.assertEqual(self.signals(), [])

    def test_previous_lease_uncertainty_is_a_refusal_without_a_new_grant(self):
        self.agent.acquire.side_effect = DeskWeaveError(
            "EFFECT_UNCERTAIN", "上一桌面租约输入清理未确认，拒绝授予新租约。", retry="afterQuery"
        )
        with self.assertRaises(DeskWeaveError) as refused:
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(refused.exception.code, "EFFECT_UNCERTAIN")
        self.monitor._poll()
        self.assertEqual(self.signals(), [])

    def test_fast_stop_and_rearm_during_acquire_never_hands_out_the_grant(self):
        def raced(params):
            self.agent.emergency_status.return_value = {**ARMED, "generation": 4}
            return self.agent._grant(params)

        self.agent.acquire.side_effect = raced
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        self.agent.release.assert_called_once_with(
            {"leaseId": "lease", "generation": 11, "reason": "cancelled"}
        )
        self.monitor._poll()
        self.assertEqual(self.signals()[-1], ("cancelled", "succeeded"))

    def _pending_cleanup(self, *, releasing=False):
        lease = self.agent.lease_acquire("run", ["target"])
        if releasing:
            self.agent.release.return_value = {"generation": 12, "cleanup": "pending"}
            self.agent.lease_release(lease["leaseId"], lease["generation"])
        self.agent.emergency_status.return_value = LOCKED
        self.agent.lease_status.return_value = PENDING
        self.monitor._poll()
        self.assertEqual(self.signals(), [("stopping", "pending")])

    def test_release_confirmed_in_the_same_generation_completes_the_stop(self):
        self._pending_cleanup()
        self.agent.emergency_status.return_value = {**LOCKED, "cleanup": "succeeded"}
        self.agent.lease_status.return_value = RELEASED
        self.monitor._poll()
        self.assertEqual(self.signals()[-1], ("cancelled", "succeeded"))

    def test_stop_while_release_is_pending_stays_effective_after_normal_cleanup(self):
        self._pending_cleanup(releasing=True)
        self.agent.emergency_status.return_value = {**LOCKED, "cleanup": "succeeded"}
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.monitor._poll()
        self.assertEqual(self.signals()[-1], ("cancelled", "succeeded"))

    def test_same_lock_generation_waits_for_the_original_lease_and_manual_takeover(self):
        self._pending_cleanup()
        self.agent.emergency_status.return_value = {
            **LOCKED,
            "cleanup": "succeeded",
            "requiresManualTakeover": True,
        }
        self.agent.lease_status.return_value = {
            **RELEASED,
            "state": "uncertain",
            "reason": "EFFECT_UNCERTAIN",
        }
        self.monitor._poll()
        self.assertEqual(set(self.signals()), {("stopping", "pending")})
        self.agent.emergency_status.return_value = {**ARMED, "generation": 4}
        self.agent.lease_status.return_value = {**RELEASED, "reason": "MANUAL_TAKEOVER_CONFIRMED"}
        self.monitor._poll()
        self.assertEqual(self.signals()[-1], ("cancelled", "succeeded"))
        self.assertEqual(self.agent.lease_status.call_args.args, ("lease",))

    def test_failed_cleanup_and_duplicate_notifications_cannot_become_cancelled(self):
        self._pending_cleanup()
        failed = {**LOCKED, "cleanup": "failed", "requiresManualTakeover": True}
        self.agent.emergency_status.return_value = failed
        self.agent.lease_status.return_value = {
            **PENDING,
            "cleanup": "failed",
            "reason": "INPUT_RELEASE_FAILED",
        }
        self.monitor._poll()
        self.monitor.observe(self.agent, "epoch", "session", failed)
        self.monitor.observe(self.agent, "epoch", "session", {**ARMED, "generation": 4})
        self.assertEqual(self.signals()[-1], ("failed", "failed"))
        self.assertEqual(self.signals().count(("failed", "failed")), 1)

    def _release_then_stop(self):
        lease = self.agent.lease_acquire("run", ["target"])
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.agent.lease_release(lease["leaseId"], lease["generation"])
        self.agent.emergency_status.return_value = LOCKED
        self.monitor._poll()
        self.monitor.observe(self.agent, "epoch", "session", LOCKED)

    def test_confirmed_ordinary_release_detaches_a_logic_run_before_another_stop(self):
        self._release_then_stop()
        self.assertEqual(self.signals(), [])

    def test_release_does_not_detach_a_run_that_still_requires_desktop_input(self):
        self.monitor.register("run", self.monitor.capture())
        self.monitor._poll()
        self._release_then_stop()
        self.assertEqual(self.signals()[-1][0], "cancelled")

    def test_completed_release_precedes_lock_even_when_the_reply_is_still_in_flight(self):
        lease = self.agent.lease_acquire("run", ["target"])

        def release(_params):
            self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
            self.agent.emergency_status.return_value = LOCKED
            self.monitor._poll()
            return {"generation": 12, "cleanup": "succeeded"}

        self.agent.release.side_effect = release
        self.agent.lease_release(lease["leaseId"], lease["generation"])
        self.monitor._poll()
        self.assertEqual(self.signals(), [])

    def test_already_expired_lease_does_not_link_a_logic_run_to_a_later_lock(self):
        self.agent.lease_acquire("run", ["target"])
        self.agent.lease_status.return_value = {**RELEASED, "reason": "LEASE_EXPIRED"}
        self.agent.emergency_status.return_value = LOCKED
        self.monitor._poll()
        self.assertEqual(self.signals(), [])

    def test_agent_emergency_wins_while_an_ordinary_release_is_in_flight(self):
        lease = self.agent.lease_acquire("run", ["target"])

        def release(_params):
            self.agent.emergency_status.return_value = {**LOCKED, "cleanup": "succeeded"}
            return {"generation": 12, "cleanup": "succeeded"}

        self.agent.release.side_effect = release
        self.agent.lease_release(lease["leaseId"], lease["generation"])
        self.monitor._poll()
        self.assertEqual(self.agent.lease_status.call_args.args, ("lease",))
        self.assertEqual(self.signals()[-1], ("cancelled", "succeeded"))

    @contextmanager
    def _delayed_poll(self, method, response):
        started, resume = Event(), Event()

        def delayed(*_args, **_kwargs):
            started.set()
            self.assertTrue(resume.wait(3))
            if isinstance(response, Exception):
                raise response
            return response

        method.side_effect = delayed
        with ThreadPoolExecutor(max_workers=1) as pool:
            previous = pool.submit(self.monitor._poll)
            try:
                self.assertTrue(started.wait(2))
                method.side_effect = None
                yield
            finally:
                resume.set()
            previous.result(timeout=2)

    def test_late_ordinary_release_cannot_detach_a_new_lease_of_the_same_run(self):
        original = self.agent.lease_acquire("run", ["target"])
        self.agent.lease_release(original["leaseId"], original["generation"])
        released = {**RELEASED, "reason": "finished"}
        with self._delayed_poll(self.agent.lease_status, released):
            self.agent.lease_status.return_value = released
            self.agent.acquire.side_effect = None
            self.agent.acquire.return_value = {**original, "leaseId": "next", "generation": 13}
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(self.signals(), [])
        self.agent.emergency_status.return_value = LOCKED
        self.agent.lease_status.return_value = {**RELEASED, "leaseId": "next", "generation": 14}
        self.monitor._poll()
        self.assertEqual(self.agent.lease_status.call_args.args, ("next",))
        self.assertEqual(self.signals()[-1], ("cancelled", "succeeded"))

    def test_late_poll_and_disconnect_cannot_affect_a_replacement_connection(self):
        for change in ("agent", "epoch", "session"):
            for response in (LOCKED, OSError("old connection closed")):
                with self.subTest(change=change, response=response):
                    self.agent = _Agent(self.monitor)
                    self.runtime.reset_mock()
                    self.monitor.register("run")
                    self.agent.lease_acquire("run", ["target"])
                    with self._delayed_poll(self.agent.emergency_status, response):
                        if change == "agent":
                            self.agent = _Agent(self.monitor)
                        else:
                            setattr(self.agent, change, "replacement")
                        self.monitor.register("new")
                        self.agent.lease_acquire("new", ["target"])
                    self.monitor._poll()
                    self.monitor.remove("run")
                    self.monitor.remove("new")
                    self.assertEqual(self.signals(), [("interrupted", "pending")])
                    self.assertEqual(self.signals("new"), [])

    def _disconnect_before_reply(self, **_kwargs):
        self.agent.running = False
        return ARMED

    def test_agent_exit_during_the_post_grant_read_prevents_delivery(self):
        def grant(params):
            self.agent.emergency_status.side_effect = self._disconnect_before_reply
            return self.agent._grant(params)

        self.agent.acquire.side_effect = grant
        with self.assertRaises(DeskWeaveError):
            self.agent.lease_acquire("run", ["target"])
        self.agent.acquire.assert_called_once()

    def test_agent_exit_during_the_first_poll_does_not_admit_the_plan(self):
        self.monitor.register("run", self.monitor.capture())
        self.agent.emergency_status.side_effect = self._disconnect_before_reply
        self.monitor._poll()
        self.assertTrue(
            self.monitor.waiting("run") or self.signals() == [("cancelled", "notRequired")]
        )
        self.runtime.wake.assert_not_called()

    def test_disconnect_leaves_cleanup_unconfirmed(self):
        self.agent.lease_acquire("run", ["target"])
        self.agent.emergency_status.side_effect = OSError("disconnected")
        self.monitor._poll()
        self.assertEqual(self.signals(), [("interrupted", "pending")])

    def test_close_cancels_and_joins_an_in_flight_poll(self):
        self.manual.stop()
        owner = current_thread()
        polling, cancelled = Event(), Event()

        def read(*, timeout, cancel):
            if current_thread() is owner:
                return ARMED
            polling.set()
            if cancel.wait(timeout):
                cancelled.set()
            raise DeskWeaveError("CANCELLED", "观察已取消。")

        self.agent.emergency_status.side_effect = read
        self.agent.lease_acquire("run", ["target"])
        self.assertTrue(polling.wait(2))
        self.monitor.close()
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.monitor._worker.is_alive())
        self.assertEqual(self.signals(), [("interrupted", "pending")])

    def test_unreadable_grant_after_submission_is_not_a_remote_refusal(self):
        def truncate(*_args, guarded_write, **_kwargs):
            guarded_write.before_write()
            guarded_write.submitted = True
            raise DeskWeaveError(code, "回包不可读。")

        for code in (
            "TRANSPORT_TRUNCATED",
            "LIMIT_EXCEEDED",
            "INVALID_ARGUMENT",
            "RESOURCE_DENIED",
        ):
            with self.subTest(code=code), patch.object(self.agent, "_exchange_frame", truncate):
                self.monitor.register(code)
                with self.assertRaises(DeskWeaveError) as failure:
                    self.agent.lease_acquire(code, ["target"])
                self.assertEqual(failure.exception.code, code)
                self.assertEqual(self.signals(code), [("interrupted", "pending")])

    def test_verified_agent_refusal_is_not_an_unreadable_grant(self):
        for code in (
            "INVALID_ARGUMENT",
            "LIMIT_EXCEEDED",
            "DEADLINE_EXCEEDED",
            "SESSION_UNAVAILABLE",
        ):
            with self.subTest(code=code):
                self.agent.acquire.side_effect = DeskWeaveError(code, "申请未授予。")
                with self.assertRaises(DeskWeaveError) as failure:
                    self.agent.lease_acquire("run", ["target"])
                self.assertEqual(failure.exception.code, code)
        self.monitor.observe(self.agent, "epoch", "session", LOCKED)
        self.assertEqual(self.signals(), [])

    def test_timeout_before_a_native_write_does_not_imply_a_lease(self):
        with (
            patch.object(
                self.agent,
                "_exchange_frame",
                side_effect=DeskWeaveError("DEADLINE_EXCEEDED", "发送前期限届满。"),
            ),
            self.assertRaises(DeskWeaveError),
        ):
            self.agent.lease_acquire("run", ["target"])
        self.monitor.observe(self.agent, "epoch", "session", LOCKED)
        self.assertEqual(self.signals(), [])

    def test_lock_while_waiting_to_write_prevents_submission(self):
        exchange = self.agent._exchange_frame

        def stop(*args, **kwargs):
            self.agent.emergency_status.return_value = LOCKED
            self.monitor.observe(self.agent, "epoch", "session", LOCKED)
            return exchange(*args, **kwargs)

        with (
            patch.object(self.agent, "_exchange_frame", stop),
            self.assertRaises(DeskWeaveError) as failure,
        ):
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(failure.exception.code, "RESOURCE_DENIED")
        self.agent.acquire.assert_not_called()
        self.assertEqual(self.signals(), [("stopping", "pending"), ("cancelled", "notRequired")])

    def test_second_application_rechecks_the_refusal_independently_of_the_old_grant(self):
        self.refused_after_release("succeeded")

    def test_second_application_after_an_empty_lease_needs_no_cleanup(self):
        self.refused_after_release("notRequired")

    def refused_after_release(self, cleanup):
        lease = self.agent.lease_acquire("run", ["target"])
        self.agent.release.return_value = {"generation": 12, "cleanup": cleanup}
        self.agent.lease_release(lease["leaseId"], lease["generation"])
        self.agent.lease_status.return_value = {
            **RELEASED,
            "reason": "finished",
            "cleanup": cleanup,
        }

        # The first association has not yet been detached by the observer.
        def refused(_params):
            self.agent.emergency_status.side_effect = DeskWeaveError("DEADLINE_EXCEEDED", "超时。")
            raise DeskWeaveError("RESOURCE_DENIED", "已急停。")

        self.agent.acquire.side_effect = refused
        with self.assertRaises(DeskWeaveError) as failure:
            self.agent.lease_acquire("run", ["target"], wait_ms=5000)
        self.assertEqual(failure.exception.code, "RESOURCE_DENIED")
        self.agent.lease_status.assert_called_once()
        self.agent.emergency_status.side_effect = None
        self.agent.emergency_status.return_value = LOCKED
        self.monitor._poll()
        self.assertEqual(self.signals(), [("cancelled", cleanup)])

    def test_prelock_snapshot_cannot_prove_that_the_lease_survived_the_lock(self):
        for old in (
            {
                **RELEASED,
                "reason": None,
                "generation": 11,
                "state": "active",
                "cleanup": "notRequired",
            },
            PENDING,
        ):
            with self.subTest(state=old["state"]):
                self.monitor.remove("run")
                self.agent = _Agent(self.monitor)
                self.monitor.register("run")
                lease = self.agent.lease_acquire("run", ["target"])
                self.agent.lease_release(lease["leaseId"], lease["generation"])
                with self._delayed_poll(self.agent.lease_status, old):
                    self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
                    self.agent.emergency_status.return_value = LOCKED
                    self.monitor.observe(self.agent, "epoch", "session", LOCKED)
                self.runtime.hold_for_lease.assert_called_with("run", True)
                self.assertEqual(self.signals(), [])
                self.monitor._poll()
                self.runtime.hold_for_lease.assert_called_with("run", False)
                self.assertEqual(self.signals(), [])

    def test_disconnect_during_prewrite_cannot_fabricate_an_unconfirmed_grant(self):
        def disconnect(*args, **kwargs):
            self.agent.running = False
            self.monitor._poll()
            raise DeskWeaveError("TRANSPORT_CLOSED", "尚未写入。")

        with (
            patch.object(self.agent, "_exchange_frame", disconnect),
            self.assertRaises(DeskWeaveError) as failure,
        ):
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(failure.exception.code, "TRANSPORT_CLOSED")
        self.agent.acquire.assert_not_called()
        self.monitor._poll()
        self.assertEqual(self.signals(), [])
        self.assertFalse(self.monitor.waiting("run"))

    def test_disconnect_after_submission_still_needs_cleanup(self):
        def disconnect(*args, guarded_write, **kwargs):
            guarded_write.before_write()
            guarded_write.submitted = True
            self.agent.running = False
            self.monitor._poll()
            raise DeskWeaveError("TRANSPORT_CLOSED", "回包时退出。")

        with (
            patch.object(self.agent, "_exchange_frame", disconnect),
            self.assertRaises(DeskWeaveError),
        ):
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(self.signals()[-1], ("interrupted", "pending"))

    def test_observer_recovers_when_transport_and_close_fail_together(self):
        self.agent.lease_acquire("run", ["target"])
        self.agent.emergency_status.side_effect = ExceptionGroup(
            "通信与关闭同时失败", [DeskWeaveError("TRANSPORT_CLOSED", "已断开。"), OSError("close")]
        )
        self.monitor._poll()
        self.assertEqual(self.signals(), [("interrupted", "pending")])
        self.agent = _Agent(self.monitor)
        self.monitor.register("new")
        self.agent.lease_acquire("new", ["target"])
        self.agent.emergency_status.return_value = LOCKED
        self.monitor._poll()
        self.assertEqual(self.signals("new")[-1], ("cancelled", "succeeded"))

    def test_disconnect_in_the_final_authorization_check_invalidates_the_grant(self):
        def verify():
            if self.agent.acquire.called:
                self.agent.running = False

        self.monitor.register("run", revalidate=verify)
        with self.assertRaises(DeskWeaveError) as lost:
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(lost.exception.code, "SESSION_UNAVAILABLE")
        self.agent.acquire.assert_called_once()
        self.monitor._poll()
        self.assertEqual(self.signals()[-1], ("interrupted", "pending"))

    def test_expiry_in_the_final_authorization_check_invalidates_the_grant(self):
        now = [10.0]

        def verify():
            if self.agent.acquire.called:
                now[0] += 2.5

        self.agent.lease_status.return_value = {**RELEASED, "reason": "LEASE_EXPIRED"}
        self.monitor.register("run", revalidate=verify)
        with (
            patch("deskweave.engine.run_emergency.monotonic", side_effect=lambda: now[0]),
            self.assertRaises(DeskWeaveError) as expired,
        ):
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(expired.exception.code, "LEASE_EXPIRED")
        self.agent.acquire.assert_called_once()
        self.monitor._poll()
        self.assertEqual(self.signals(), [])

    def test_slow_fifo_can_still_deliver_a_fresh_verified_grant(self):
        now = [10.0]

        def grant(params):
            now[0] += 3
            return self.agent._grant(params)

        self.agent.acquire.side_effect = grant
        self.agent.lease_renew = Mock(return_value=self.agent._grant({"runId": "run"}))
        self.agent.lease_status.return_value = {
            **RELEASED,
            "state": "active",
            "generation": 11,
            "reason": None,
            "cleanup": "notRequired",
        }
        with patch("deskweave.engine.run_emergency.monotonic", side_effect=lambda: now[0]):
            accepted = self.agent.lease_acquire("run", ["target"], wait_ms=5000)
        self.assertEqual(accepted["leaseId"], "lease")
        self.agent.lease_renew.assert_called_once()
        self.assertEqual(self.agent.lease_renew.call_args.args, ("lease", 11))
        self.agent.lease_status.assert_called_once()
        self.assertEqual(self.signals(), [])

    def delayed_grant(self, response):
        now = [10.0]

        def grant(params):
            now[0] = 11.6
            return self.agent._grant(params)

        def verify():
            if self.agent.acquire.called:
                now[0] = max(now[0], 12.05)

        def slow_snapshot(*args, **kwargs):
            now[0] = 12.4
            return {
                **RELEASED,
                "state": "active",
                "generation": 11,
                "reason": None,
                "cleanup": "notRequired",
            }

        self.agent.acquire.side_effect = grant
        self.agent.lease_status.side_effect = slow_snapshot
        self.agent.lease_renew = Mock(side_effect=lambda *args, **kwargs: response(now))
        self.monitor.register("run", revalidate=verify)
        with patch("deskweave.engine.run_emergency.monotonic", side_effect=lambda: now[0]):
            return self.agent.lease_acquire("run", ["target"], wait_ms=3000)

    def test_delayed_active_snapshot_cannot_extend_the_original_grant(self):
        def expired(now):
            self.assertGreaterEqual(now[0], 12.2)
            raise DeskWeaveError("LEASE_EXPIRED", "原租约已失效。")

        with self.assertRaises(DeskWeaveError) as denied:
            self.delayed_grant(expired)
        self.assertEqual(denied.exception.code, "LEASE_EXPIRED")
        self.agent.lease_renew.assert_called_once()

    def test_renewal_is_bounded_by_send_time_not_reply_time(self):
        def late(now):
            now[0] += 2.1
            return self.agent._grant({"runId": "run"})

        with self.assertRaises(DeskWeaveError) as denied:
            self.delayed_grant(late)
        self.assertEqual(denied.exception.code, "LEASE_EXPIRED")
        self.agent.lease_renew.assert_called_once()

    def test_renewal_must_match_the_original_grant(self):
        with self.assertRaises(DeskWeaveError) as denied:
            self.delayed_grant(lambda _: self.agent._grant({"runId": "different"}))
        self.assertEqual(denied.exception.code, "AUTHENTICATION_FAILED")

    def test_old_emergency_release_remains_settled_at_immediate_close(self):
        for reason in ("EMERGENCY_LOCKED", "MANUAL_TAKEOVER_CONFIRMED"):
            with self.subTest(reason=reason):
                runtime = Mock()
                connected = Mock()
                monitor = RunEmergency("workspace", connected, runtime)
                agent = connected.return_value = _Agent(monitor)
                monitor.register("run")
                with patch.object(monitor, "_start"):
                    agent.lease_acquire("run", ["target"])
                    agent.lease_status.return_value = {**RELEASED, "reason": reason}
                    with self.assertRaises(DeskWeaveError):
                        agent.lease_acquire("run", ["target"])
                monitor.close()
                agent.acquire.assert_called_once()
                self.assertEqual(
                    runtime.emergency.call_args.args, ("run", "cancelled", "succeeded")
                )

    def test_slow_grant_already_released_is_not_unconfirmed_at_close(self):
        now = [10.0]

        def late(params):
            now[0] += 2.35
            return self.agent._grant(params)

        self.agent.acquire.side_effect = late
        self.agent.lease_status.return_value = {
            **RELEASED,
            "reason": "LEASE_EXPIRED",
            "cleanup": "notRequired",
        }
        with (
            patch("deskweave.engine.run_emergency.monotonic", side_effect=lambda: now[0]),
            self.assertRaises(DeskWeaveError) as denied,
        ):
            self.agent.lease_acquire("run", ["target"])
        self.assertEqual(denied.exception.code, "LEASE_EXPIRED")
        self.monitor.close()
        self.agent.release.assert_not_called()
        self.assertEqual(self.signals(), [])

    def test_close_after_worker_wakes_before_poll_cannot_change_the_decision(self):
        self.monitor.register("run", self.monitor.capture())
        self.monitor._poll()
        with self.monitor.terminal_guard("run", "failed"):
            pass
        original = self.monitor._poll
        started = Event()

        def delayed():
            started.set()
            if self.monitor._closed.wait(3):
                original()

        self.manual.stop()
        with patch.object(self.monitor, "_poll", delayed):
            with self.monitor._condition:
                self.monitor._start()
            self.assertTrue(started.wait(3))
            self.monitor.close()
        self.assertFalse(self.monitor._worker.is_alive())
        self.runtime.finish_cleanup.assert_called_once_with("run", "failed", "notRequired")
        self.assertEqual(self.signals(), [])

    def test_lost_connection_preserves_a_node_error_without_outstanding_input(self):
        for leased in (False, True):
            with self.subTest(leased=leased):
                self.monitor.remove("run")
                self.runtime.reset_mock()
                self.agent = _Agent(self.monitor)
                self.monitor.register("run", self.monitor.capture())
                self.monitor._poll()
                if leased:
                    self.agent.lease_acquire("run", ["target"])
                    self.agent.lease_release("lease", 11)
                    self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
                    self.monitor._poll()
                with self.monitor.terminal_guard("run", "failed"):
                    pass
                self.agent.running = False
                self.monitor._poll()
                self.runtime.finish_cleanup.assert_called_once_with(
                    "run", "failed", "succeeded" if leased else "notRequired"
                )
                self.assertEqual(self.signals(), [])
