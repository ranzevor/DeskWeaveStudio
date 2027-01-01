from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from tests.engine.test_run_emergency_monitor import (
    ARMED,
    LOCKED,
    PENDING,
    RELEASED,
    _Agent,
    pause_status,
)
from tests.engine.test_run_text import SyntheticAgent
from tests.engine.test_runs import definition
from tests.engine.test_service import EngineCase


class RunLeaseRecoveryTests(EngineCase):
    def make_engine(self):
        self.addCleanup(self.workspace.close)
        return Engine(self.workspace, monotonic=lambda: self.elapsed[0], threaded=False)

    def setUp(self):
        self.addCleanup(lambda: self.temporary.cleanup())
        super().setUp()
        self.connection = 0
        self.connect()
        value = definition("wait")
        value["entry"] = "wait"
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 1000},
                "on": {},
            }
        ]
        self.params = {
            "workflowId": value["id"],
            "revision": self.save(value)["revision"],
            "inputs": {},
            "targets": {},
            "detached": True,
        }

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def connect(self, epoch="epoch"):
        self.connection += 1
        self.runtime = self.engine.runs.runtime
        self.monitor = self.engine.runs.emergency
        self.enterContext(patch.object(self.monitor, "_start"))
        self.agent = self.engine._desktop_agent = _Agent(self.monitor)
        self.agent.close = Mock()
        self.agent.workspace_id = self.workspace.id
        self.agent.session = f"session-{self.connection}"
        self.agent.epoch = epoch
        if self.connection > 1:
            self.agent.acquire.side_effect = lambda params: {
                **self.agent._grant(params),
                "leaseId": "fresh",
                "generation": 13,
            }
        self.editor = self.engine.open_session(
            "runner", {"workflow.read", "workflow.write", "run.execute", "run.read"}
        )

    def reopen(self, epoch="epoch"):
        # Only the workspace handle closes. Normal Engine shutdown would settle
        # the simulated crash before the next Engine could recover its state.
        self.assertIsNone(self.monitor._worker)
        self.assertIsNone(self.runtime._thread)
        self.workspace.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.connect(epoch)
        self.assertFalse(self.engine.has_work)
        self.assertEqual(self.runtime.pump(), 0)

    def start(self, request_id="original"):
        return self.success("run.start", self.params, request_id=request_id)["runId"]

    def borrowed(self):
        run = self.start()
        self.runtime.pump()
        self.agent.lease_acquire(run, ["target"])
        self.assertEqual(self.association(run), ("epoch", "lease", 11, "pending"))
        return run

    def association(self, run):
        with self.workspace.transaction() as db:
            row = db.execute(
                "SELECT agent_epoch,lease_id,generation,cleanup FROM run_input_lease "
                "WHERE run_id=?",
                (run,),
            ).fetchone()
        return tuple(row) if row is not None else None

    def outcome(self, run, state, cleanup):
        value = self.success("run.snapshot", {"runId": run})
        self.assertEqual((value["state"], value["cleanup"]), (state, cleanup))
        return value

    def history(self, run):
        return self.engine.runs.lifecycle.read(run)

    def blocked(self, identity="external"):
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire(identity, ["target"])
        self.assertEqual(denied.exception.code, "EFFECT_UNCERTAIN")
        self.agent.acquire.assert_not_called()
        self.agent.release.assert_not_called()

    def test_reopening_interrupts_only_once_and_preserves_the_start_receipt(self):
        run = self.borrowed()
        queued = self.start("queued")
        before = self.history(run)
        self.reopen()
        after = self.outcome(run, "interrupted", "pending")
        self.outcome(queued, "interrupted", "notRequired")
        self.assertEqual(after["controlVersion"], before["control_version"] + 1)
        self.assertEqual(int(after["lastSeq"]), before["last_seq"] + 1)
        self.assertEqual(self.association(run), ("epoch", "lease", 11, "pending"))
        original = self.history(run), self.history(queued)
        self.assertEqual(self.engine.runs.lifecycle.recover(), 0)
        self.reopen()
        self.assertEqual(self.start(), run)
        self.assertFalse(self.engine.has_work)
        self.assertEqual((self.history(run), self.history(queued)), original)
        self.agent.lease_status.assert_not_called()
        self.agent.acquire.assert_not_called()

    def test_pre_attach_grant_recovers_without_an_execution_row(self):
        run = self.start()
        self.agent.lease_acquire(run, ["target"])
        self.assertEqual(self.history(run)["state"], "queued")
        self.reopen()
        self.outcome(run, "interrupted", "pending")
        self.agent.lease_status.return_value = PENDING
        self.blocked()
        with self.workspace.transaction() as db:
            self.assertEqual(
                db.execute("SELECT state FROM frame WHERE run_id=?", (run,)).fetchone()[0],
                "cancelled",
            )

    def test_stopping_run_recovers_without_repeating_finished_frames(self):
        run = self.borrowed()
        self.elapsed[0] += 2
        self.runtime.pump()
        before = self.outcome(run, "stopping", "pending")
        self.reopen()
        after = self.outcome(run, "interrupted", "pending")
        self.assertEqual(after["dataVersion"], before["dataVersion"])
        self.assertEqual(int(after["lastSeq"]), int(before["lastSeq"]) + 1)
        with self.workspace.transaction() as db:
            self.assertEqual(
                db.execute("SELECT state FROM frame WHERE run_id=?", (run,)).fetchone()[0],
                "succeeded",
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM run_event WHERE run_id=? AND kind='frame.completed'",
                    (run,),
                ).fetchone()[0],
                1,
            )

    def test_verified_release_survives_restart_even_when_agent_has_changed(self):
        run = self.borrowed()
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.monitor._poll()
        self.runtime.pump()
        self.agent.lease_status.assert_called_once()
        self.reopen(epoch="replacement")
        self.outcome(run, "interrupted", "succeeded")
        self.agent.lease_acquire("external", ["target"])
        self.agent.lease_status.assert_not_called()
        self.agent.acquire.assert_called_once()

    def test_lost_grant_identity_blocks_input_but_not_logic_even_after_rearm(self):
        run = self.start()
        self.runtime.pump()
        self.agent.acquire.side_effect = OSError("missing lease reply")
        with self.assertRaises(OSError):
            self.agent.lease_acquire(run, ["target"])
        self.agent.acquire.assert_called_once()
        self.assertEqual(self.association(run), ("epoch", None, None, "pending"))
        self.reopen()
        self.outcome(run, "interrupted", "pending")
        self.agent.emergency_status.return_value = {**ARMED, "generation": 4}
        self.blocked()
        logic = self.start("logic")
        self.runtime.pump()
        self.blocked(logic)
        self.elapsed[0] += 2
        self.runtime.pump()
        self.outcome(logic, "succeeded", "notRequired")
        self.agent.lease_status.assert_not_called()
        self.reopen()
        self.assertEqual(self.association(run), ("epoch", None, None, "pending"))
        self.blocked()

    def test_replacement_epoch_cannot_certify_the_original_lease(self):
        run = self.borrowed()
        self.reopen(epoch="replacement")
        self.agent.lease_status.return_value = {**RELEASED, "agentEpoch": self.agent.epoch}
        self.blocked()
        self.agent.lease_status.assert_not_called()
        self.assertEqual(self.association(run), ("epoch", "lease", 11, "pending"))

    def test_replacement_epoch_rejects_a_confirmed_resume_before_interruption(self):
        origin = monotonic()
        clock = SimpleNamespace(monotonic=lambda: origin + self.elapsed[0])
        self.enterContext(patch("deskweave.engine.run_emergency.monotonic", clock.monotonic))
        self.enterContext(patch("deskweave.engine.lease_control.time", clock))
        self.enterContext(patch("deskweave.engine.run_resume.time", clock))
        self.engine.runs.control.plans.clock = lambda: self.now[0]
        original = SyntheticAgent(self.engine, self.engine.clock)
        original.session = self.agent.session
        self.agent = self.engine._desktop_agent = original
        controller = self.engine.open_session(
            "runner", {"desktop.input", "run.control", "run.read"}, local=True
        )
        window = self.success(
            "target.select", {"selectionGrant": "synthetic-selection"}, session=controller
        )
        self.assertEqual(window["kind"], "window")
        token = window["targetToken"]
        run = self.start()
        self.runtime.pump()
        original.lease_acquire(run, [token])
        self.assertEqual(self.association(run), (original.epoch, "lease", 11, "pending"))
        original.acquire.assert_called_once()
        self.assertEqual(original.acquire.call_args.args[0]["targets"], [token])
        original.register_resume_confirmation = Mock(return_value="a" * 64)
        held = [{"kind": "key", "key": "ShiftLeft"}]
        checkpoint = pause_status(token=token, held=held)
        original.pause.side_effect = None
        original.pause.return_value = checkpoint
        original.lease_status.return_value = checkpoint

        def snapshot():
            return self.success("run.snapshot", {"runId": run}, session=controller)

        def status(key):
            return self.success("request.status", {"requestId": key}, session=controller)

        self.runtime.start()
        before = snapshot()
        pause_args = {"runId": run, "expectedControlVersion": before["controlVersion"]}
        paused = self.success("run.pause", pause_args, session=controller, request_id="pause")
        self.assertEqual(paused["state"], "paused")
        args = {**pause_args, "expectedControlVersion": paused["controlVersion"]}
        plan = self.success("run.resume.prepare", args, session=controller, request_id="prepare")
        self.assertTrue(plan["requiresConfirmation"])
        self.assertEqual(plan["agentEpoch"], original.epoch)
        self.assertEqual(plan["restoreTargetToken"], token)
        review = Mock(return_value=True)
        grant = self.engine.confirm_run_resume(controller, plan, review)
        review.assert_called_once_with(plan)
        original.register_resume_confirmation.assert_called_once()
        args.update(resumePlanId=plan["planId"], confirmationGrant=grant)
        self.assertEqual(status("prepare")["result"], plan)

        self.connect(epoch="replacement")
        replacement = self.agent
        self.assertNotEqual(replacement.epoch, original.epoch)
        refused = self.request("run.resume", args, session=controller, request_id="resume")
        self.assertEqual(refused["error"]["code"], "LEASE_EXPIRED")
        still_paused = snapshot()
        self.assertEqual(
            (still_paused["state"], still_paused["controlVersion"]),
            ("paused", paused["controlVersion"]),
        )
        self.assertEqual(still_paused["resume"]["availability"], "unavailable")

        self.monitor._poll()
        self.runtime.tick()
        terminal = snapshot()
        self.assertEqual((terminal["state"], terminal["cleanup"]), ("interrupted", "pending"))
        self.assertEqual(terminal["controlVersion"], paused["controlVersion"] + 1)
        self.assertEqual(self.association(run), (original.epoch, "lease", 11, "pending"))
        self.assertEqual(
            status("prepare")["result"], {"planId": plan["planId"], "state": "cancelled"}
        )
        retried = self.request("run.resume", args, session=controller, request_id="resume")
        self.assertEqual(retried["error"]["code"], "RESOURCE_DENIED")
        self.assertEqual(
            status("resume"),
            {"requestId": "resume", "state": "notReceived", "operationId": None, "result": None},
        )
        original.resume.assert_not_called()
        replacement.resume.assert_not_called()
        replacement.acquire.assert_not_called()
        replacement.lease_status.assert_not_called()

    def test_session_changed_mid_lookup_cannot_certify_the_old_lease(self):
        run = self.borrowed()
        self.reopen()
        original = self.association(run)

        def late_status(lease_id, **_options):
            self.assertEqual(lease_id, "lease")
            self.agent.session = "changed"
            return RELEASED

        self.agent.lease_status.side_effect = late_status
        self.blocked()
        self.agent.lease_status.assert_called_once()
        self.reopen()
        self.assertEqual(self.association(run), original)
        self.agent.lease_status.return_value = PENDING
        self.blocked()

    def test_unrelated_stale_and_unconfirmed_snapshots_never_authorize_a_new_grant(self):
        run = self.borrowed()
        self.reopen()
        history = self.history(run)
        for changes in (
            {"agentEpoch": "other"},
            {"leaseId": "other"},
            {"generation": 10},
            {"state": "active", "cleanup": "notRequired", "reason": None},
            {"state": "uncertain"},
            {"cleanup": "pending"},
            PENDING,
            {**PENDING, "cleanup": "failed", "reason": "INPUT_RELEASE_FAILED"},
        ):
            with self.subTest(snapshot=changes):
                self.agent.lease_status.reset_mock()
                self.agent.lease_status.return_value = {**RELEASED, **changes}
                self.blocked()
                self.assertEqual(self.agent.lease_status.call_args.args, ("lease",))
                self.assertEqual(self.history(run), history)

    def test_temporary_lookup_failure_waits_for_the_original_lease_then_allows_input(self):
        run = self.borrowed()
        self.reopen()
        history = self.history(run)
        for error in (
            DeskWeaveError("LEASE_EXPIRED", "旧租约记录不可用。"),
            DeskWeaveError("DEADLINE_EXCEEDED", "查询超时。"),
            OSError("disconnected"),
        ):
            with self.subTest(error=error):
                self.agent.lease_status.reset_mock()
                self.agent.lease_status.side_effect = error
                self.blocked()
                self.assertEqual(self.agent.lease_status.call_args.args, ("lease",))
        self.agent.lease_status.side_effect = None
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.agent.lease_status.reset_mock()
        calls = Mock()
        calls.attach_mock(self.agent.lease_status, "status")
        calls.attach_mock(self.agent.acquire, "acquire")
        result = self.agent.lease_acquire("external", ["target"])
        self.assertEqual(calls.mock_calls[0][0], "status")
        self.assertEqual(self.agent.lease_status.call_args.args, ("lease",))
        self.assertEqual(result["leaseId"], "fresh")
        self.agent.acquire.assert_called_once()
        self.assertEqual(self.history(run), history)
        self.reopen(epoch="next")
        self.agent.lease_acquire("another", ["target"])
        self.agent.lease_status.assert_not_called()
        self.assertEqual(self.history(run), history)

    def test_unconfirmed_terminal_run_stays_interrupted_after_release_is_verified(self):
        run = self.borrowed()
        self.agent.running = False
        self.monitor._poll()
        self.runtime.pump()
        self.outcome(run, "interrupted", "pending")
        history = self.history(run)
        self.reopen()
        self.agent.lease_status.return_value = PENDING
        self.blocked()
        self.agent.lease_status.return_value = {**RELEASED, "cleanup": "notRequired"}
        fresh = self.start("logic")
        self.runtime.pump()
        self.agent.lease_acquire(fresh, ["target"])
        self.agent.acquire.assert_called_once()
        self.assertEqual(self.history(run), history)

    def test_verified_takeover_does_not_rewrite_the_failed_run(self):
        self.reopen_after_failed_release("MANUAL_TAKEOVER_CONFIRMED")

    def test_verified_release_retry_does_not_rewrite_the_failed_run(self):
        self.reopen_after_failed_release("finished")

    def reopen_after_failed_release(self, reason):
        run = self.borrowed()
        self.agent.emergency_status.return_value = {
            **LOCKED,
            "cleanup": "failed",
            "requiresManualTakeover": True,
        }
        failed = {**PENDING, "cleanup": "failed", "reason": "INPUT_RELEASE_FAILED"}
        self.agent.lease_status.return_value = failed
        self.monitor._poll()
        self.runtime.pump()
        self.outcome(run, "failed", "failed")
        history = self.history(run)
        self.reopen()
        self.agent.lease_status.return_value = failed
        self.blocked()
        self.agent.lease_status.return_value = {
            **RELEASED,
            "reason": "finished",
            "state": "uncertain",
        }
        self.blocked()
        self.agent.lease_status.return_value = {**RELEASED, "reason": reason}
        self.agent.lease_acquire("external", ["target"])
        self.agent.acquire.assert_called_once()
        self.assertEqual(self.history(run), history)

    def test_enclosing_transaction_cannot_turn_a_grant_into_a_rolled_back_savepoint(self):
        run = self.start()
        self.runtime.pump()
        for identifier in (run, "external"):
            with self.subTest(identifier=identifier), self.workspace.transaction() as db:
                with self.assertRaises(DeskWeaveError) as denied:
                    self.agent.lease_acquire(identifier, ["target"])
                self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
                self.assertTrue(db.in_transaction)
        self.agent.emergency_status.assert_not_called()
        self.agent.acquire.assert_not_called()
        self.assertIsNone(self.association(run))
        self.agent.lease_acquire(run, ["target"])
        self.assertEqual(self.association(run), ("epoch", "lease", 11, "pending"))

    def refuse_while_cleanup_fails(self, prior):
        if prior:
            run = self.borrowed()
            self.agent.lease_release("lease", 11)
            self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
            self.monitor._poll()
            self.agent.acquire.reset_mock()
        else:
            run = self.start()
            self.runtime.pump()
        before = self.association(run)
        with self.workspace.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER reject_withdraw BEFORE DELETE ON run_input_lease "
                "WHEN OLD.lease_id IS NULL BEGIN SELECT RAISE(ABORT,'withdraw'); END"
            )
        self.agent.acquire.side_effect = DeskWeaveError("DESKTOP_BUSY", "桌面被占用。")
        with self.assertRaises(DeskWeaveError):
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(self.association(run), ("epoch", None, None, "pending"))
        with self.workspace.transaction() as db:
            db.execute("DROP TRIGGER reject_withdraw")
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.association(run), before)
        self.agent.acquire.assert_called_once()
        self.outcome(run, "running", "notRequired")
        self.reopen("replacement")
        self.outcome(run, "interrupted", "succeeded" if prior else "notRequired")
        self.agent.lease_acquire("external", ["target"])
        self.agent.lease_status.assert_not_called()

    def test_storage_retry_removes_a_known_refusal_without_repeating_the_request(self):
        self.refuse_while_cleanup_fails(False)

    def test_storage_retry_restores_previous_release_after_a_refusal(self):
        self.refuse_while_cleanup_fails(True)

    def fail_before_binding(self, *, closing):
        run = self.start()
        self.runtime.pump()
        with self.workspace.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER reject_binding BEFORE UPDATE OF lease_id ON run_input_lease "
                "WHEN NEW.lease_id IS NOT NULL BEGIN SELECT RAISE(ABORT,'bind'); END"
            )
        with self.assertRaises(DeskWeaveError) as failed:
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(failed.exception.code, "STORAGE_ERROR")
        self.assertEqual(self.association(run), ("epoch", None, None, "pending"))
        with self.workspace.transaction() as db:
            db.execute("DROP TRIGGER reject_binding")
        if closing:
            self.engine.runs.close()
        else:
            self.agent.running = False
            self.monitor._poll()
            self.runtime.pump()
        self.agent.acquire.assert_called_once()
        self.agent.release.assert_called_once()
        self.agent.lease_status.assert_not_called()
        self.assertEqual(self.association(run), ("epoch", "lease", 11, "pending"))
        self.outcome(run, "interrupted", "pending")
        self.reopen()
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.agent.lease_acquire("external", ["target"])
        self.assertEqual(self.agent.lease_status.call_args.args, ("lease",))
        self.assertIsNone(self.association(run))

    def test_shutdown_retries_the_known_grant_binding_before_discarding_memory(self):
        self.fail_before_binding(closing=True)

    def test_disconnect_retries_the_known_grant_binding_without_agent_io(self):
        self.fail_before_binding(closing=False)

    def closing_after_status_commit(self, *, failed):
        from threading import Event

        run = self.borrowed()
        self.agent.emergency_status.return_value = LOCKED
        if failed:
            self.agent.lease_status.return_value = {
                **PENDING,
                "cleanup": "failed",
                "reason": "INPUT_RELEASE_FAILED",
            }
        else:
            self.agent.lease_status.return_value = RELEASED
        published = Event()
        confirm = self.monitor._leases.confirm

        def commit_then_delay(*args, **kwargs):
            confirm(*args, **kwargs)
            published.set()
            if not self.monitor._closed.wait(5):
                raise TimeoutError("no close")

        with patch.object(self.monitor._leases, "confirm", commit_then_delay):
            with self.monitor._condition:
                type(self.monitor)._start(self.monitor)
            self.assertTrue(published.wait(5))
            self.assertEqual(self.association(run)[-1], "failed" if failed else "succeeded")
            self.engine.runs.close()
        self.assertFalse(self.monitor._worker.is_alive())
        self.outcome(run, *(("failed", "failed") if failed else ("cancelled", "succeeded")))

    def test_shutdown_after_confirmed_release_commits_the_known_success(self):
        self.closing_after_status_commit(failed=False)

    def test_shutdown_after_failed_release_commits_the_known_failure(self):
        self.closing_after_status_commit(failed=True)

    def test_reconciliation_also_settles_a_still_tracked_emergency(self):
        run = self.borrowed()
        self.assertTrue(
            self.monitor.observe(self.agent, self.agent.epoch, self.agent.session, LOCKED)
        )
        self.agent.emergency_status.return_value = {**ARMED, "generation": 4}
        self.monitor.capture()
        self.agent.lease_status.assert_called_once()
        self.engine.runs.close()
        self.outcome(run, "cancelled", "succeeded")

    def test_shutdown_knows_the_grant_before_the_first_binding_write_completes(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        run = self.start()
        self.runtime.pump()
        pending, resume = Event(), Event()
        granted = self.monitor._leases.granted

        def late_write(run_id, epoch, grant, budget):
            if budget is None:
                return granted(run_id, epoch, grant, budget)
            pending.set()
            self.assertTrue(resume.wait(5))
            raise DeskWeaveError("CANCELLED", "关闭期间提交取消。")

        with (
            patch.object(self.monitor._leases, "granted", late_write),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(self.agent.lease_acquire, run, ["target"])
            try:
                self.assertTrue(pending.wait(3))
                self.engine.runs.close()
                self.assertEqual(self.association(run), ("epoch", "lease", 11, "pending"))
            finally:
                resume.set()
            self.assertEqual(future.exception(timeout=3).code, "CANCELLED")
        self.assertFalse(self.monitor._writes)
        self.reopen()
        self.outcome(run, "interrupted", "pending")
        self.agent.lease_status.return_value = {**RELEASED, "reason": "SESSION_CLOSED"}
        self.agent.lease_acquire("external", ["target"])
        self.assertEqual(self.agent.lease_status.call_args.args, ("lease",))

    def reconcile_while_publishing_failure(self, *, write_failure):
        run = self.borrowed()
        self.agent.emergency_status.return_value = {
            **LOCKED,
            "cleanup": "failed",
            "requiresManualTakeover": True,
        }
        self.agent.lease_status.return_value = {
            **PENDING,
            "cleanup": "failed",
            "reason": "INPUT_RELEASE_FAILED",
        }
        confirm = self.monitor._leases.confirm
        checked = []

        def recovered(run_id, epoch, lease, cleanup, budget=None):
            if cleanup != "failed" or not write_failure:
                confirm(run_id, epoch, lease, cleanup, budget)
            if cleanup == "failed":
                self.agent.emergency_status.return_value = {**ARMED, "generation": 4}
                self.agent.lease_status.return_value = {
                    **RELEASED,
                    "reason": "MANUAL_TAKEOVER_CONFIRMED",
                }
                self.monitor.capture()
                checked.append(True)
                if write_failure:
                    raise DeskWeaveError("STORAGE_ERROR", "第一次记录清理失败时存储暂不可用。")

        with patch.object(self.monitor._leases, "confirm", recovered):
            self.monitor._poll()
        self.assertEqual(checked, [True])
        self.runtime.pump()
        self.outcome(run, "failed", "failed")
        self.assertIsNone(self.association(run))
        self.assertEqual(
            self.runtime.read_state(run, access=self.engine.run_access(self.editor))["error"][
                "code"
            ],
            "INPUT_RELEASE_FAILED",
        )

    def test_takeover_while_publishing_failure_cannot_replace_the_failure(self):
        self.reconcile_while_publishing_failure(write_failure=False)

    def test_takeover_during_a_failed_write_cannot_replace_the_failure(self):
        self.reconcile_while_publishing_failure(write_failure=True)

    def test_failure_remains_authoritative_when_the_stop_goal_changes_during_the_query(self):
        run = self.borrowed()
        self.agent.lease_release("lease", 11)
        control = self.engine.run_access(
            self.engine.open_session("runner", {"run.control", "run.read"})
        )

        def fail(*args, **kwargs):
            request = self.runtime.control(
                run, "stop", self.history(run)["control_version"], access=control
            )
            self.runtime.pump()
            self.assertEqual(request.result(timeout=2)["state"], "stopping")
            return {**PENDING, "cleanup": "failed", "reason": "INPUT_RELEASE_FAILED"}

        self.agent.lease_status.side_effect = fail
        self.monitor._poll()
        self.agent.lease_status.side_effect = None
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.monitor._poll()
        self.runtime.pump()
        self.outcome(run, "failed", "failed")
        history = self.history(run)
        self.agent.lease_acquire("external", ["target"])
        self.assertEqual(self.history(run), history)

    def test_shutdown_can_collect_a_verified_reply_before_the_observer_reacquires_its_lock(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        run = self.start()
        self.runtime.pump()
        verified, resume = Event(), Event()
        original = self.agent._call_with_budget

        def pause(method, *args, **kwargs):
            result = original(method, *args, **kwargs)
            if method == "lease.acquire":
                verified.set()
                self.assertTrue(resume.wait(5))
            return result

        with (
            patch.object(self.agent, "_call_with_budget", pause),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            request = pool.submit(self.agent.lease_acquire, run, ["target"])
            try:
                self.assertTrue(verified.wait(3))
                self.agent._stopping.set()
                self.engine.runs.close()
                self.assertEqual(self.association(run), ("epoch", "lease", 11, "pending"))
            finally:
                resume.set()
            self.assertIsInstance(request.exception(timeout=3), DeskWeaveError)
        self.agent.acquire.assert_called_once()
        self.assertFalse(self.monitor._writes)
        self.assertFalse(self.monitor._saving)
        self.reopen()
        self.outcome(run, "interrupted", "pending")
        self.agent.lease_status.return_value = {**RELEASED, "reason": "SESSION_CLOSED"}
        self.agent.lease_acquire("external", ["target"])
        self.agent.lease_status.assert_called_once()
        self.assertIsNone(self.association(run))
