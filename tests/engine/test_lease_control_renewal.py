import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from deskweave.adapters.run_commands import RunCommand
from deskweave.domain.execution_control import validate_lease_snapshot
from deskweave.engine.run_resume import ResumeRequest
from deskweave.errors import DeskWeaveError
from deskweave.json import digest
from tests.engine import test_lease_control
from tests.engine.test_run_emergency_monitor import PENDING, RELEASED, pause_status


class LeaseRenewalTests(unittest.TestCase):
    def lease(self):
        lease = test_lease_control.RunLeaseControlTests()
        self.addCleanup(lambda: self.assertTrue(lease.doCleanups()))
        lease.setUp()
        self.addCleanup(lease.tearDown)
        return lease

    @staticmethod
    def heartbeat(lease):
        lease.controls.heartbeat()
        lease.runtime.pump()
        return lease.state()

    def inverted_renewals(self, newer_ms, busy_at, *, block_status=False):
        lease = self.lease()
        lease.hold(held=[], target=None)
        start = time.monotonic()
        now = start
        sent, reply = threading.Event(), threading.Event()

        def delay():
            sent.set()
            self.assertTrue(reply.wait(5))

        def renew(params):
            result = lease.agent._renew(params)
            if not sent.is_set():
                if not block_status:
                    delay()
                return result
            return {**result, "expiresInMs": newer_ms}

        def status(*_args, **_kwargs):
            if not sent.is_set():
                delay()
            return lease.agent.lease_status.return_value

        lease.agent.renew.side_effect = renew
        if block_status:
            lease.agent.lease_status.side_effect = status
        lease.controls.plans.clock = lambda: 1_800_000_000.0 + (now - start)
        clock = SimpleNamespace(monotonic=lambda: now)
        with (
            patch("deskweave.engine.lease_control.time", clock),
            patch("deskweave.engine.run_resume.time", clock),
        ):
            with ThreadPoolExecutor(max_workers=1) as workers:
                preparation = workers.submit(
                    lease.case.success, "run.resume.prepare", lease.args(), request_id="prepare"
                )
                try:
                    self.assertTrue(sent.wait(3))
                    now = start + 1
                    # Only the newer renewal must precede the delayed reply.
                    # Scheduling and reading a snapshot are independent of this ordering.
                    lease.controls.heartbeat()
                    entry = lease.monitor._inputs[lease.run_id]
                    self.assertEqual(entry.expires, start + 1 + newer_ms / 1000)
                    self.assertFalse(preparation.done())
                    now = start + 1.1
                finally:
                    reply.set()
                plan = preparation.result(timeout=3)
            lease.runtime.pump()
            self.assertEqual(lease.state()["state"], "paused")
            self.assertEqual(entry.expires, start + 1 + newer_ms / 1000)
            deadline = lease.controls.plans._pending[plan["planId"]].deadline
            self.assertLessEqual(deadline, start + 1 + newer_ms / 1000)
            lease.agent.renew.side_effect = DeskWeaveError("DESKTOP_BUSY", "temporary busy")
            now = start + busy_at
            if block_status:
                status = lease.case.success("request.status", {"requestId": "prepare"})
                self.assertEqual(status["result"], {"planId": plan["planId"], "state": "expired"})
            return self.heartbeat(lease)

    def test_older_preparation_reply_cannot_shorten_the_heartbeat_extension(self):
        # t=2.1 is after the first request's expiry but before the newer t=3 deadline.
        snap = self.inverted_renewals(2000, 2.1)
        self.assertEqual((snap["state"], snap["resume"]["availability"]), ("paused", "ready"))

    def test_older_reply_cannot_extend_a_newer_target_limited_deadline(self):
        # The Agent can shorten a grant to the target's remaining authorization (t=1.25).
        snap = self.inverted_renewals(250, 1.4)
        self.assertEqual(snap["state"], "stopping")

    def test_heartbeat_can_shorten_a_plan_while_its_status_reply_is_pending(self):
        snap = self.inverted_renewals(250, 1.4, block_status=True)
        self.assertEqual(snap["state"], "stopping")

    def resume(self, lease, params, key):
        access = lease.engine.run_access(lease.case.editor)
        receipt = RunCommand(
            access,
            key,
            "run.resume",
            params,
            deadline=None,
            clock=lease.runtime.clock,
            authorize=lambda: None,
        )
        selection = ResumeRequest(
            digest(lease.case.editor.id), params["resumePlanId"], params["confirmationGrant"]
        )
        pending = lease.runtime.control(
            lease.run_id, "resume", lease.version, access=access, receipt=receipt, resume=selection
        )
        self.assertTrue(lease.runtime.tick())
        return pending

    def confirmed_lease(self):
        lease = self.lease()
        lease.hold()
        now = [time.monotonic()]
        clock = SimpleNamespace(monotonic=lambda: now[0])
        self.enterContext(patch("deskweave.engine.lease_control.time", clock))
        self.enterContext(patch("deskweave.engine.run_resume.time", clock))
        lease.controls.plans.clock = lambda: 1_800_000_000.0
        plan = lease.case.success("run.resume.prepare", lease.args(), request_id="prepare")
        return lease, now, plan

    def shorten_then_extend(self, lease, now):
        start = now[0]
        now[0] = start + 1
        lease.agent.renew.side_effect = lambda params: {
            **lease.agent._renew(params),
            "expiresInMs": 250,
        }
        lease.controls.heartbeat()
        entry = lease.monitor._inputs[lease.run_id]
        self.assertEqual(entry.expires, start + 1.25)
        now[0] = start + 1.1
        lease.agent.renew.side_effect = lease.agent._renew
        lease.controls.heartbeat()
        self.assertEqual(entry.expires, now[0] + 2)
        now[0] = start + 1.4

    def test_a_second_heartbeat_while_status_is_pending_cannot_hide_the_shorter_limit(self):
        lease, now, _ = self.confirmed_lease()

        def delayed_status(*_args, **_kwargs):
            lease.agent.lease_status.side_effect = None
            self.shorten_then_extend(lease, now)
            return lease.agent.lease_status.return_value

        lease.agent.lease_status.side_effect = delayed_status
        lease.denied("run.resume.prepare", lease.args(), "RESUME_PLAN_EXPIRED")
        self.assertEqual(lease.state()["state"], "paused")
        self.assertTrue(lease.prepare()["requiresConfirmation"])

    def test_late_shorter_verification_limits_the_grant_but_not_the_shared_lease(self):
        lease, now, plan = self.confirmed_lease()
        start = now[0]

        def delayed_renewal(params):
            lease.agent.renew.side_effect = lease.agent._renew
            now[0] += 0.1
            lease.controls.heartbeat()
            return {**lease.agent._renew(params), "expiresInMs": 250}

        lease.agent.renew.side_effect = delayed_renewal
        lease.confirmed(plan)
        grant = lease.agent.register_resume_confirmation.call_args.kwargs
        self.assertLessEqual(grant["ttl_ms"], 150)
        self.assertEqual(lease.monitor._inputs[lease.run_id].expires, now[0] + 2)
        now[0] = start + 0.3
        status = lease.case.success("request.status", {"requestId": "prepare"})
        self.assertEqual(status["result"], {"planId": plan["planId"], "state": "expired"})

    def test_stop_uses_the_shorter_limit_before_any_caller_checks_the_plan(self):
        lease, now, plan = self.confirmed_lease()
        self.shorten_then_extend(lease, now)
        with patch(
            "deskweave.adapters.run_pauses.time", SimpleNamespace(time=lease.controls.plans.clock)
        ):
            self.assertEqual(lease.command("stop").result(timeout=2)["state"], "stopping")
        status = lease.case.success("request.status", {"requestId": "prepare"})
        self.assertEqual(status["result"], {"planId": plan["planId"], "state": "expired"})
        lease.agent.resume.assert_not_called()

    def test_stop_keeps_the_shorter_limit_during_a_pending_session_cleanup(self):
        lease, now, plan = self.confirmed_lease()
        self.shorten_then_extend(lease, now)
        self.enterContext(
            patch(
                "deskweave.adapters.run_pauses.time",
                SimpleNamespace(time=lease.controls.plans.clock),
            )
        )
        session = lease.case.editor.id
        with (
            patch(
                "deskweave.adapters.run_pauses.invalidate",
                side_effect=DeskWeaveError("STORAGE_ERROR", "模拟会话清理写入失败。"),
            ),
            self.assertRaises(DeskWeaveError),
        ):
            lease.engine.close_session(session)
        lease.case.editor = lease.engine.open_session("other", {"run.control", "run.read"})
        self.assertEqual(lease.command("stop").result(timeout=2)["state"], "stopping")
        lease.engine.close_session(session)
        with lease.case.workspace.transaction() as db:
            row = db.execute(
                "SELECT state FROM resume_plan WHERE id=?", (plan["planId"],)
            ).fetchone()
        self.assertEqual(row[0], "expired")
        lease.agent.resume.assert_not_called()

    def test_extension_cannot_restore_an_old_plan_or_its_confirmation(self):
        lease, now, plan = self.confirmed_lease()
        params = lease.confirmed(plan)
        self.shorten_then_extend(lease, now)
        status = lease.case.success("request.status", {"requestId": "prepare"})
        self.assertEqual(status["result"], {"planId": plan["planId"], "state": "expired"})
        error = self.resume(lease, params, "expired").exception(timeout=2)
        self.assertEqual(error.code, "RESUME_PLAN_EXPIRED")
        lease.agent.resume.assert_not_called()
        fresh = lease.confirmed(lease.prepare())
        self.assertEqual(self.resume(lease, fresh, "fresh").result(timeout=2)["state"], "running")
        lease.agent.resume.assert_called_once()

    def test_shortened_deadline_during_host_review_prevents_confirmation(self):
        lease, now, plan = self.confirmed_lease()

        def review(_visible):
            self.shorten_then_extend(lease, now)
            return True

        with self.assertRaises(DeskWeaveError) as rejected:
            lease.engine.confirm_run_resume(lease.case.editor, plan, review)
        self.assertEqual(rejected.exception.code, "RESUME_PLAN_EXPIRED")
        lease.agent.register_resume_confirmation.assert_not_called()

    def test_expiry_before_frame_write_keeps_consumption_but_never_dispatches(self):
        lease, now, plan = self.confirmed_lease()
        params = lease.confirmed(plan)
        exchange = lease.agent._exchange_frame

        def before_write(key, outgoing, **options):
            if outgoing["method"] == "lease.resume":
                self.shorten_then_extend(lease, now)
            return exchange(key, outgoing, **options)

        with patch.object(lease.agent, "_exchange_frame", before_write):
            error = self.resume(lease, params, "expired").exception(timeout=2)
        self.assertEqual(error.code, "RESUME_PLAN_EXPIRED")
        lease.agent.resume.assert_not_called()
        status = lease.case.success("request.status", {"requestId": "prepare"})
        self.assertEqual(status["result"], {"planId": plan["planId"], "state": "consumed"})
        lease.denied(
            "run.resume.prepare", lease.args(), "RESUME_PLAN_CONSUMED", request_id="prepare"
        )
        self.assertEqual(lease.state()["state"], "paused")

    def refuse_restore(self, lease, *, second_plan=False):
        lease.use_lease_clock()
        lease.hold(held=[{"kind": "key", "key": key} for key in ("ControlLeft", "ShiftLeft")])
        original = lease.agent.lease_status.return_value
        first = lease.confirmed(lease.prepare())
        other = lease.confirmed(lease.prepare()) if second_plan else None
        pending = validate_lease_snapshot(
            {**PENDING, "generation": original["generation"], "reason": "RESUME_CLEANUP_PENDING"}
        )

        def reject(_params):
            # The Agent rejected a later key and is releasing the first restored key.
            lease.agent.lease_status.return_value = pending
            lease.agent.renew.side_effect = DeskWeaveError("LEASE_EXPIRED", "cleanup in progress")
            raise DeskWeaveError("RESOURCE_DENIED", "restore rejected")

        lease.agent.resume.side_effect = reject
        error = self.resume(lease, first, "first").exception(timeout=2)
        self.assertEqual(error.code, "RESOURCE_DENIED")
        lease.agent.resume.assert_called_once()
        return original, pending, other

    def assert_unavailable(self, lease):
        snap = self.heartbeat(lease)
        self.assertEqual((snap["state"], snap["controlVersion"]), ("paused", lease.version))
        self.assertEqual(snap["resume"]["availability"], "unavailable")
        self.assertIsNone(lease.runtime.emergency_for(lease.run_id))

    def assert_restored(self, lease, original):
        lease.agent.renew.side_effect = lease.agent._renew
        lease.agent.lease_status.return_value = original
        snap = self.heartbeat(lease)
        self.assertEqual((snap["state"], snap["controlVersion"]), ("paused", lease.version))
        self.assertEqual(snap["resume"]["availability"], "needsLocalConfirmation")
        self.assertEqual(
            lease.controls.point(lease.run_id, lease.version).snapshot, original["pauseSnapshot"]
        )
        lease.agent.resume.assert_called_once()

    def test_cleanup_blocks_an_already_confirmed_resume_until_original_checkpoint_returns(self):
        lease = self.lease()
        original, _, second = self.refuse_restore(lease, second_plan=True)
        self.assert_unavailable(lease)
        renewals = lease.agent.renew.call_count
        error = self.resume(lease, second, "second").exception(timeout=2)
        self.assertEqual((error.code, error.retry), ("DESKTOP_BUSY", "afterQuery"))
        lease.denied("run.resume.prepare", lease.args(), "DESKTOP_BUSY")
        self.assertEqual(lease.agent.renew.call_count, renewals)
        lease.agent.resume.assert_called_once()
        self.assert_unavailable(lease)
        self.assert_restored(lease, original)
        lease.agent.resume.side_effect = lease.agent._resume
        fresh = lease.confirmed(lease.prepare())
        self.assertEqual(self.resume(lease, fresh, "fresh").result(timeout=2)["state"], "running")
        self.assertEqual(lease.agent.resume.call_count, 2)

    def test_cleanup_can_begin_between_successful_renewal_and_status(self):
        lease = self.lease()
        original, _, _ = self.refuse_restore(lease)
        lease.agent.renew.side_effect = lease.agent._renew
        self.assert_unavailable(lease)
        self.assert_restored(lease, original)

    def test_preparation_observing_cleanup_neither_issues_a_plan_nor_stops_the_run(self):
        lease = self.lease()
        original, _, _ = self.refuse_restore(lease)
        lease.agent.renew.side_effect = lease.agent._renew
        lease.denied("run.resume.prepare", lease.args(), "DESKTOP_BUSY")
        self.assertFalse(lease.controls.plans._pending)
        lease.runtime.pump()
        snap = lease.state()
        self.assertEqual((snap["state"], snap["resume"]["availability"]), ("paused", "unavailable"))
        self.assert_restored(lease, original)

    def test_cleanup_can_finish_between_denied_renewal_and_status(self):
        lease = self.lease()
        original, _, _ = self.refuse_restore(lease)

        def finish(_params):
            lease.agent.lease_status.return_value = original
            lease.agent.renew.side_effect = lease.agent._renew
            raise DeskWeaveError("LEASE_EXPIRED", "cleanup finished before status")

        lease.agent.renew.side_effect = finish
        reads = lease.agent.lease_status.call_count
        self.assertEqual(self.heartbeat(lease)["state"], "paused")
        self.assertGreater(lease.agent.lease_status.call_count, reads)
        self.assert_restored(lease, original)

    def assert_stays_stopped(self, lease, original):
        stopped = {"stopping", "cancelled", "interrupted", "failed"}
        self.assertIn(self.heartbeat(lease)["state"], stopped)
        lease.agent.renew.side_effect = lease.agent._renew
        lease.agent.lease_status.return_value = original
        self.assertIn(self.heartbeat(lease)["state"], stopped)
        lease.agent.resume.assert_called_once()

    def test_pending_cleanup_requires_the_original_lease_and_specific_reason(self):
        for delta in (
            {"leaseId": "other"},
            {"agentEpoch": "other"},
            {"generation": 12},
            {"reason": "INPUT_RELEASE_PENDING"},
            {"cleanup": "failed"},
        ):
            with self.subTest(delta=delta):
                lease = self.lease()
                original, pending, _ = self.refuse_restore(lease)
                lease.agent.lease_status.return_value = validate_lease_snapshot(pending | delta)
                self.assert_stays_stopped(lease, original)

    def test_expiry_or_failed_cleanup_cannot_revive_a_paused_run(self):
        for status in (
            {**RELEASED, "reason": "LEASE_EXPIRED"},
            {**PENDING, "generation": 11, "cleanup": "failed", "reason": "INPUT_RELEASE_FAILED"},
        ):
            with self.subTest(reason=status["reason"]):
                lease = self.lease()
                original, _, _ = self.refuse_restore(lease)
                self.assert_unavailable(lease)
                lease.agent.lease_status.return_value = validate_lease_snapshot(status)
                self.assert_stays_stopped(lease, original)

    def test_rollback_cannot_extend_the_last_confirmed_lease(self):
        lease = self.lease()
        original, _, _ = self.refuse_restore(lease)
        self.assert_unavailable(lease)
        expired = time.monotonic() + 2.1
        with patch(
            "deskweave.engine.lease_control.time", SimpleNamespace(monotonic=lambda: expired)
        ):
            self.assert_stays_stopped(lease, original)

    def test_same_pause_id_with_a_changed_checkpoint_cannot_finish_recovery(self):
        lease = self.lease()
        original, _, _ = self.refuse_restore(lease)
        self.assert_unavailable(lease)
        point = original["pauseSnapshot"]
        changed = pause_status(
            held=point["heldInputs"], token=point["inputTargetToken"], identity=point["pauseId"]
        )
        self.assertNotEqual(changed["pauseSnapshot"]["checkpointHash"], point["checkpointHash"])
        lease.agent.lease_status.return_value = validate_lease_snapshot(changed)
        lease.agent.renew.side_effect = lease.agent._renew
        self.assert_stays_stopped(lease, original)
