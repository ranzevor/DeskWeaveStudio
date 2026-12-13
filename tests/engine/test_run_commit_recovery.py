import sqlite3
import unittest
from dataclasses import replace
from functools import partial
from unittest.mock import patch

from deskweave.adapters.execution import Change
from deskweave.adapters.run_commands import RunCommand
from tests.engine import test_run_lease_recovery as recovery
from tests.engine.test_run_emergency_monitor import RELEASED


class _CommitFault(sqlite3.Connection):
    target = None
    receipt_target = None
    expiry_target = None
    after_commit = None

    def commit(self):
        if self.expiry_target is not None:
            key, stage = self.expiry_target
            if self.execute(
                "SELECT 1 FROM resume_plan WHERE id=? AND state='expired'", (key,)
            ).fetchone():
                self.expiry_target = None
                if stage == "rollback":
                    self.rollback()
                else:
                    super().commit()
                raise sqlite3.OperationalError("synthetic expiry persistence failure")
        if (
            self.receipt_target is not None
            and self.execute(
                "SELECT 1 FROM command_receipt WHERE client_id=? AND request_id=? "
                "AND json_type(result,?) IS NOT NULL",
                self.receipt_target,
            ).fetchone()
        ):
            self.receipt_target = None
            super().commit()
            raise sqlite3.OperationalError("synthetic receipt acknowledgement lost")
        if self.target is None:
            return super().commit()
        run, state, version, stage = self.target
        # Ignore reads and preparations before this exact control is ready to commit.
        if not self.execute(
            "SELECT 1 FROM run WHERE id=? AND state=? AND control_version=?",
            (run, state, version),
        ).fetchone():
            return super().commit()
        self.target = None
        if stage == "after":
            super().commit()
            if self.after_commit is not None:
                self.after_commit()
        elif stage == "rollback":
            self.rollback()
        raise sqlite3.OperationalError(f"synthetic {stage} failure")


class RunCommitRecoveryTests(unittest.TestCase):
    def setUp(self):
        case = self.case = recovery.RunLeaseRecoveryTests()
        self.addCleanup(case.doCleanups)
        with patch(
            "deskweave.adapters.workspace.sqlite3.connect",
            partial(sqlite3.connect, factory=_CommitFault),
        ):
            case.setUp()
        self.addCleanup(case.tearDown)
        self.db = case.workspace._connection
        self.runtime = case.runtime
        self.manager = case.engine.runs
        self.session = case.engine.open_session("operator", {"run.control", "run.read"}, local=True)
        self.access = case.engine.run_access(self.session)

    def command(self, run, action, version):
        return RunCommand(
            self.access,
            f"{run}-{action}-{version}",
            f"run.{action}",
            {"runId": run, "expectedControlVersion": version},
            deadline=None,
            clock=self.runtime.clock,
            authorize=lambda: None,
        )

    def control(self, run, action, version, receipt=None):
        pending = self.runtime.control(run, action, version, access=self.access, receipt=receipt)
        self.assertTrue(self.runtime.tick())
        return pending

    def lose_ack(self, run, action, state, *, with_receipt=True):
        before = self.case.history(run)
        version = before["control_version"]
        receipt = self.command(run, action, version) if with_receipt else None
        self.db.target = (run, state, version + 1, "after")
        pending = self.control(run, action, version, receipt)
        self.assertIsNone(self.db.target)
        after = self.case.history(run)
        self.assertEqual((after["state"], after["control_version"]), (state, version + 1))
        result = pending.result(timeout=2)
        self.assertEqual((result["state"], result["controlVersion"]), (state, version + 1))
        if run in self.runtime._active:
            active = self.runtime._active[run]
            execution = self.db.execute(
                "SELECT version FROM execution_run WHERE run_id=?", (run,)
            ).fetchone()
            self.assertEqual(
                (
                    active.state,
                    active.control_version,
                    active.data_version,
                    active.last_seq,
                    active.version,
                ),
                (state, version + 1, after["data_version"], after["last_seq"], execution[0]),
            )
        if receipt is not None:
            repeat = self.command(run, action, version)
            replay = self.control(run, action, version, repeat).result(timeout=2)
            self.assertEqual(replay, receipt.result(result))
            self.assertEqual(self.case.history(run), after)

    def stop_and_release(self, run):
        self.case.agent.pause.assert_called_once()
        self.case.agent.resume.assert_called_once()
        self.lose_ack(run, "stop", "stopping")
        self.assertEqual(self.runtime._cleanup_goals.get(run), "cancelled")
        self.case.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.case.monitor._poll()
        self.runtime.pump()
        self.case.outcome(run, "cancelled", "succeeded")

    def test_original_lease_pause_and_resume_are_published_once_and_can_stop(self):
        run = self.case.borrowed()
        self.lose_ack(run, "pause", "paused")
        self.assertEqual(
            self.case.success("run.snapshot", {"runId": run})["resume"]["availability"], "ready"
        )
        self.lose_ack(run, "resume", "running")
        self.stop_and_release(run)

    def test_lost_reservation_acknowledgements_do_not_repeat_native_controls(self):
        run = self.case.borrowed()
        for action, state in (("pause", "paused"), ("resume", "running")):
            version = self.case.history(run)["control_version"]
            receipt = self.command(run, action, version)
            self.db.receipt_target = (self.access.client_id, receipt.request_id, "$.pendingControl")
            result = self.control(run, action, version, receipt).result(timeout=2)
            self.assertIsNone(self.db.receipt_target)
            self.assertEqual((result["state"], result["controlVersion"]), (state, version + 1))
            repeat = self.command(run, action, version)
            replay = self.control(run, action, version, repeat).result(timeout=2)
            self.assertEqual(replay, receipt.result(result))
        self.stop_and_release(run)

    def test_lost_prepare_and_discard_acks_replay_the_same_plan_and_free_its_slot(self):
        run = self.case.borrowed()
        version = self.case.history(run)["control_version"]
        paused = self.control(run, "pause", version).result(timeout=2)
        params = {"runId": run, "expectedControlVersion": paused["controlVersion"]}
        success = partial(self.case.success, session=self.session)
        prepare = partial(success, "run.resume.prepare", params)
        plans = self.manager.control.plans

        def status(request):
            value = success("request.status", {"requestId": request})
            self.assertEqual(value["state"], "finished")
            return value["result"]

        def slots(expected):
            rows = self.db.execute("SELECT id,state FROM resume_plan WHERE run_id=?", (run,))
            self.assertEqual(dict(rows), expected)
            self.assertEqual(
                set(plans._pending), {key for key, state in expected.items() if state == "prepared"}
            )

        self.db.receipt_target = (self.access.client_id, "prepare", "$.planId")
        plan = prepare(request_id="prepare")
        self.assertIsNone(self.db.receipt_target)
        key = plan["planId"]
        self.assertEqual(prepare(request_id="prepare"), plan)
        self.assertEqual(status("prepare"), plan)
        slots({key: "prepared"})

        discard = partial(
            success, "run.resume.discard", dict(params, planId=key), request_id="discard"
        )
        self.db.receipt_target = (self.access.client_id, "discard", "$.discarded")
        cancelled = discard()
        self.assertIsNone(self.db.receipt_target)
        self.assertEqual(
            cancelled, {"runId": run, "planId": key, "discarded": True, "state": "cancelled"}
        )
        self.assertEqual(discard(), cancelled)
        self.assertEqual(status("discard"), cancelled)
        self.assertEqual(status("prepare"), {"planId": key, "state": "cancelled"})
        slots({key: "cancelled"})
        new = prepare(request_id="replacement")
        self.assertNotEqual(new["planId"], key)
        slots({key: "cancelled", new["planId"]: "prepared"})
        self.case.agent.resume.assert_not_called()

    def test_logical_controls_without_command_receipts_keep_the_execution_version(self):
        run = self.case.start()
        self.runtime.pump()
        self.lose_ack(run, "pause", "paused", with_receipt=False)
        self.lose_ack(run, "resume", "running", with_receipt=False)
        self.lose_ack(run, "stop", "cancelled", with_receipt=False)
        self.assertNotIn(run, self.runtime._active)

    def test_queued_controls_publish_the_pending_entry_and_removal(self):
        first = self.case.start()
        self.runtime.pump()
        run = self.case.start("queued")
        self.lose_ack(run, "pause", "paused")
        self.assertIsNotNone(self.manager._pending[run].paused_at)
        self.lose_ack(run, "resume", "queued")
        self.assertIsNone(self.manager._pending[run].paused_at)
        self.lose_ack(run, "stop", "cancelled")
        self.assertNotIn(run, self.manager._pending)
        self.assertIn(first, self.runtime._active)

    def test_queued_lease_is_not_resubmitted_or_detached_after_an_ack_loss(self):
        run = self.case.start()
        self.case.agent.lease_acquire(run, ["target"])
        self.lose_ack(run, "pause", "paused")
        self.assertIsNotNone(self.manager._pending[run].paused_at)
        self.lose_ack(run, "resume", "queued")
        self.assertIsNone(self.manager._pending[run].paused_at)
        self.stop_and_release(run)
        self.assertNotIn(run, self.manager._pending)

    def test_queued_transition_rolls_back_expiry_and_retries_without_losing_it(self):
        run = self.case.start()
        self.case.agent.lease_acquire(run, ["target"])
        self.lose_ack(run, "pause", "paused")
        version = self.case.history(run)["control_version"]
        args = {"runId": run, "expectedControlVersion": version}
        request = partial(
            self.case.request,
            "run.resume.prepare",
            args,
            session=self.session,
            request_id="prepare",
        )
        now = [1_800_000_000.0]
        self.manager.control.plans.clock = lambda: now[0]
        wall = self.enterContext(patch("deskweave.adapters.run_pauses.time"))
        wall.time.side_effect = self.manager.control.plans.clock
        observed = request()["result"]["planId"]
        key = self.case.success(
            "run.resume.prepare", args, session=self.session, request_id="second"
        )["planId"]
        now[0] += 4
        self.assertEqual(request()["error"]["code"], "RESUME_PLAN_EXPIRED")
        self.assertEqual(
            self.db.execute("SELECT state FROM resume_plan WHERE id=?", (observed,)).fetchone()[0],
            "expired",
        )
        # A stale discard rolls its sweep back. The second plan has not been
        # reported expired to the caller and retains its in-memory deadline.
        denied = self.case.request(
            "run.resume.discard",
            {**args, "expectedControlVersion": version - 1, "planId": key},
            session=self.session,
        )
        self.assertEqual(denied["error"]["code"], "REVISION_CONFLICT")
        now[0] -= 4

        def state():
            return self.db.execute("SELECT state FROM resume_plan WHERE id=?", (key,)).fetchone()[0]

        self.assertEqual(state(), "prepared")
        self.db.target = (run, "stopping", version + 1, "rollback")
        first = self.control(run, "stop", version, self.command(run, "stop", version))
        with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic rollback"):
            first.result(timeout=2)
        self.assertIsNone(self.db.target)
        self.assertEqual(self.case.history(run)["state"], "paused")
        self.assertEqual(state(), "prepared")
        self.lose_ack(run, "resume", "queued")
        self.assertEqual(state(), "expired")
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM resume_plan WHERE state='consumed'").fetchone()[
                0
            ],
            1,
        )
        self.stop_and_release(run)

    def test_expiry_is_not_reported_until_its_own_commit_is_verified(self):
        run = self.case.borrowed()
        self.lose_ack(run, "pause", "paused")
        args = {"runId": run, "expectedControlVersion": self.case.history(run)["control_version"]}
        request = partial(
            self.case.request, "run.resume.prepare", args, session=self.session, request_id="plan"
        )
        now = [1_800_000_000.0]
        self.manager.control.plans.clock = lambda: now[0]
        key = request()["result"]["planId"]
        now[0] += 4
        self.addCleanup(setattr, self.db, "expiry_target", None)
        self.db.expiry_target = key, "rollback"
        self.assertEqual(request()["error"]["code"], "STORAGE_UNAVAILABLE")
        self.assertIsNone(self.db.expiry_target)
        self.assertEqual(self.db.execute("SELECT state FROM resume_plan").fetchone()[0], "prepared")
        now[0] -= 4
        self.db.expiry_target = key, "after"
        self.assertEqual(request()["error"]["code"], "RESUME_PLAN_EXPIRED")
        self.assertIsNone(self.db.expiry_target)
        self.assertEqual(self.db.execute("SELECT state FROM resume_plan").fetchone()[0], "expired")
        self.case.agent.resume.assert_not_called()

    def test_a_deadline_after_commit_cannot_prevent_publication(self):
        run = self.case.start()
        self.runtime.pump()
        version = self.case.history(run)["control_version"]
        command = self.command(run, "pause", version)
        command.deadline = 1.0

        def expire():
            self.case.elapsed[0] = 2.0

        self.db.target = (run, "paused", version + 1, "after")
        self.db.after_commit = expire
        paused = self.control(run, "pause", version, command).result(timeout=2)
        self.assertGreater(command.clock(), command.deadline)
        self.assertEqual(self.runtime._active[run].control_version, version + 1)
        repeat = self.command(run, "pause", version)
        self.assertEqual(repeat.replay(self.db, lambda: None), command.result(paused))

    def test_execution_only_rollback_does_not_match_the_old_control_version(self):
        run = self.case.start()
        self.runtime.pump()
        active = self.runtime._active[run]
        change = Change(replace(active))
        self.db.target = (run, active.state, active.control_version, "rollback")
        with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic rollback"):
            self.runtime.store.commit(active, change, self.runtime.clock())
        self.assertIsNone(self.db.target)
        self.assertEqual(change.run.version, active.version)
        self.lose_ack(run, "stop", "cancelled")

    def test_rejected_and_rolled_back_commit_do_not_publish_or_consume_the_request(self):
        run = self.case.start()
        self.runtime.pump()
        before = self.case.history(run)
        version = before["control_version"]
        receipt = self.command(run, "pause", version)
        for stage in ("before", "rollback"):
            with self.subTest(stage=stage):
                self.db.target = (run, "paused", version + 1, stage)
                pending = self.control(run, "pause", version, receipt)
                self.assertIsNone(self.db.target)
                with self.assertRaisesRegex(sqlite3.OperationalError, f"synthetic {stage}"):
                    pending.result(timeout=2)
                self.assertEqual(self.case.history(run), before)
                self.assertEqual(self.runtime._active[run].control_version, version)
                self.assertIsNone(receipt.replay(self.db, lambda: None))
        self.assertEqual(
            self.control(run, "pause", version, receipt).result(timeout=2)["state"], "paused"
        )

    def test_pending_reservation_does_not_confirm_a_rolled_back_receipt(self):
        run = self.case.start()
        self.assertEqual(self.control(run, "pause", 0).result(timeout=2)["state"], "paused")
        receipt = self.command(run, "pause", 1)
        with self.case.workspace.transaction() as db:
            receipt.reserve(db, "attempt")
        published = []

        def publish(stage):
            self.db.target = (run, "paused", 1, stage)
            return self.manager.lifecycle.transition(
                run, "paused", 1, access=self.access, receipt=receipt, on_commit=published.append
            )

        with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic rollback"):
            publish("rollback")
        self.assertIsNone(self.db.target)
        self.assertEqual(published, [])
        self.assertIsNone(receipt.replay(self.db, lambda: None))
        result = publish("after")
        self.assertIsNone(self.db.target)
        self.assertEqual(published, [result])
        self.assertEqual(receipt.replay(self.db, lambda: None), result)

    def queued_pause_near_expiry(self):
        run = self.case.start()
        self.case.agent.lease_acquire(run, ["target"])
        paused = self.control(run, "pause", 0, self.command(run, "pause", 0)).result(timeout=2)
        self.assertEqual((paused["state"], paused["controlVersion"]), ("paused", 1))
        self.case.elapsed[0] = 1799.9
        return run

    def test_queued_resume_admitted_before_expiry_can_reply_after_expiry(self):
        run = self.queued_pause_near_expiry()

        def resume(params):
            status = self.case.agent._resume(params)
            self.case.elapsed[0] = 1800.1
            return status

        self.case.agent.resume.side_effect = resume
        result = self.control(run, "resume", 1, self.command(run, "resume", 1)).result(timeout=2)
        self.assertEqual((result["state"], result["controlVersion"]), ("queued", 2))
        self.assertEqual(self.case.history(run)["state"], "queued")
        self.assertIsNone(self.manager._pending[run].paused_at)
        replay = self.control(run, "resume", 1, self.command(run, "resume", 1)).result(timeout=2)
        self.assertEqual(replay, result)
        self.case.agent.resume.assert_called_once()

    def test_queued_resume_expiring_at_the_frame_write_never_reaches_the_agent(self):
        run = self.queued_pause_near_expiry()
        exchange = self.case.agent._exchange_frame

        def expire(key, request, **options):
            if request["method"] == "lease.resume":
                self.assertFalse(options["guarded_write"].submitted)
                self.case.elapsed[0] = 1800.0
            return exchange(key, request, **options)

        with patch.object(self.case.agent, "_exchange_frame", expire):
            future = self.control(run, "resume", 1, self.command(run, "resume", 1))
        self.assertEqual(self.case.elapsed[0], 1800.0)
        self.assertEqual(future.exception(timeout=2).code, "TIMEOUT")
        self.case.agent.resume.assert_not_called()
        self.runtime.pump()
        self.assertEqual(self.case.history(run)["state"], "stopping")


class InterruptedResumeCommitTests(unittest.TestCase):
    def setUp(self):
        from tests.engine import test_resume_boundaries

        boundary = self.boundary = test_resume_boundaries.ResumeBoundaryTests()
        self.addCleanup(lambda: self.assertTrue(boundary.doCleanups()))
        with patch(
            "deskweave.adapters.workspace.sqlite3.connect",
            partial(sqlite3.connect, factory=_CommitFault),
        ):
            boundary.setUp()
        self.addCleanup(boundary.tearDown)
        self.db = boundary.case.workspace._connection
        self.version = boundary.lease.version
        self.access = boundary.case.engine.run_access(boundary.case.editor)

    def control(self, action, key):
        boundary = self.boundary
        receipt = RunCommand(
            self.access,
            key,
            f"run.{action}",
            boundary.args,
            deadline=None,
            clock=boundary.runtime.clock,
            authorize=lambda: None,
        )
        future = boundary.runtime.control(
            boundary.run_id, action, self.version, access=self.access, receipt=receipt
        )
        self.assertTrue(boundary.runtime.tick())
        return future

    def interrupt(self):
        boundary = self.boundary
        agent = boundary.agent
        pausing = None

        def resume(params):
            nonlocal pausing
            agent._resume(params)
            boundary.case.elapsed[0] = 0.2
            pausing = self.control("pause", "hold")
            self.assertFalse(pausing.done())
            # The original reply trails the verified pause by another 400 ms.
            boundary.case.elapsed[0] = 0.6
            return agent.lease_status.return_value

        def pause(_params):
            status = {
                **boundary.point(5, "advanced"),
                "lastResumeAttemptId": agent.lease_status.return_value["lastResumeAttemptId"],
            }
            agent.lease_status.return_value = status
            return status

        agent.resume.side_effect = resume
        agent.pause.side_effect = pause
        continuing = self.control("resume", "go")
        agent.resume.assert_called_once()
        agent.pause.assert_called_once()
        return continuing, pausing

    def status(self, key):
        status = self.boundary.case.success("request.status", {"requestId": key})
        return status["state"], status["result"]

    def assert_committed(self):
        continuing, pausing = self.interrupt()
        snapshot = continuing.result(timeout=2)
        result = {
            "accepted": True,
            "runId": self.boundary.run_id,
            "state": "paused",
            "controlVersion": self.version + 1,
        }
        self.assertEqual(RunCommand.result(snapshot), result)
        self.assertEqual(snapshot["activeMs"], 200)
        self.assertEqual(pausing.result(timeout=2), result)
        for action, key in (("resume", "go"), ("pause", "hold")):
            self.assertEqual(self.status(key), ("finished", result))
            self.assertEqual(self.control(action, key).result(timeout=2), result)
        self.boundary.assert_advanced()
        self.boundary.agent.pause.assert_called_once()
        self.boundary.assert_active_ms(200)

    def test_two_receipts_commit_one_pause_and_one_active_interval(self):
        self.assert_committed()

    def test_lost_commit_acknowledgement_recovers_both_receipts_and_active_time(self):
        self.db.target = (self.boundary.run_id, "paused", self.version + 1, "after")
        self.assert_committed()
        self.assertIsNone(self.db.target)

    def test_aborting_second_receipt_rolls_back_both_but_preserves_active_time_at_stop(self):
        self.db.execute("""
            CREATE TEMP TRIGGER reject_second BEFORE UPDATE OF result ON command_receipt
            WHEN OLD.request_id='hold' AND json_extract(NEW.result,'$.accepted')=1
              AND EXISTS (SELECT 1 FROM command_receipt WHERE request_id='go'
                          AND subject_id=OLD.subject_id AND json_extract(result,'$.accepted')=1)
            BEGIN SELECT RAISE(ABORT,'second receipt rejected'); END
        """)
        continuing, pausing = self.interrupt()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second receipt rejected"):
            continuing.result(timeout=2)
        self.assertEqual(pausing.exception(timeout=2).code, "REVISION_CONFLICT")
        self.boundary.runtime.pump()
        self.assertEqual(self.boundary.lease.state()["state"], "stopping")
        for key in ("go", "hold"):
            self.assertEqual(self.status(key), ("uncertain", None))
        self.assertIsNone(
            self.db.execute("SELECT 1 FROM pause_record WHERE pause_id='advanced'").fetchone()
        )
        self.boundary.assert_active_ms(200)
