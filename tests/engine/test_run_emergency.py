from dataclasses import replace
from unittest.mock import Mock, patch

from deskweave.engine.actions import ActionPorts, LogicActions
from deskweave.engine.run_manager import RunManager
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from tests.engine.test_run_emergency_monitor import LOCKED, PENDING, RELEASED, _Agent
from tests.engine.test_runs import definition
from tests.engine.test_service import EngineCase


class InputPlanEmergencyTests(EngineCase):
    def make_engine(self):
        return Engine(self.workspace, monotonic=lambda: self.elapsed[0], threaded=False)

    def setUp(self):
        super().setUp()
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.workspace.close)
        self.agent = Mock(
            epoch="agent-1", session="session-1", running=True, workspace_id=self.workspace.id
        )
        self.status(0)
        self.engine._desktop_agent = self.agent
        self.port = Mock(actions=frozenset({"keyboard.down"}))
        self.engine.runs.close()
        self.manager = self.engine.runs = RunManager(
            self.workspace,
            clock=self.engine.monotonic,
            threaded=False,
            ports=ActionPorts(LogicActions(), self.port),
            desktop_agent=lambda: self.engine._desktop_agent,
        )
        self.monitor = self.manager.emergency
        # Drive the observer one sample at a time, independently of the scheduler.
        self.enterContext(patch.object(self.monitor, "_start"))
        self.runtime = self.manager.runtime
        self.editor = self.engine.open_session(
            "runner",
            {
                "workflow.read",
                "workflow.write",
                "run.execute",
                "run.read",
                "run.control",
                "desktop.input",
            },
        )
        original = self.engine.run_access
        self.engine.run_access = lambda session: replace(
            original(session), authorize_target=lambda *_: None
        )
        self.access = self.engine.run_access(self.editor)
        self.input = self.save_wait("input", desktop=True)
        self.logic = self.save_wait("logic", desktop=False)

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def save_wait(self, name, *, desktop):
        value = definition(name)
        value["entry"] = "wait"
        value["targets"] = {"main": {"kind": "window", "required": True}}
        value["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 1000},
                "on": {"next": "hold"} if desktop else {},
            }
        ]
        if desktop:
            value["nodes"].append(
                {
                    "id": "hold",
                    "title": "合成输入",
                    "action": "keyboard.down",
                    "params": {"key": "ShiftLeft", "target": "main"},
                    "on": {},
                }
            )
        return {
            "workflowId": name,
            "revision": self.save(value)["revision"],
            "inputs": {},
            "targets": {"main": "original"},
            "detached": True,
            "interruptPolicy": "ignore",
        }

    def status(self, generation, *, locked=False, cleanup="notRequired"):
        self.agent.emergency_status.return_value = {
            "state": "locked" if locked else "armed",
            "generation": generation,
            "cleanup": cleanup,
            "requiresManualTakeover": cleanup == "failed",
        }

    def start(self, params, identity):
        return self.success("run.start", params, request_id=identity)["runId"]

    def snapshot(self, run_id):
        return self.success("run.snapshot", {"runId": run_id})

    def pause(self, run_id):
        future = self.runtime.control(
            run_id, "pause", self.snapshot(run_id)["controlVersion"], access=self.access
        )
        self.runtime.tick()
        self.assertEqual(future.result(timeout=1)["state"], "paused")

    def test_agent_is_not_required_for_logic_even_with_targets_and_input_permission(self):
        self.engine._desktop_agent = None
        for method in ("run.prepare", "run.start"):
            denied = self.request(method, self.input)
            self.assertEqual(denied["error"]["code"], "SESSION_UNAVAILABLE")
        plan = self.success("run.prepare", self.logic)
        run = self.start(self.logic | {"planId": plan["planId"]}, "logic")
        self.runtime.pump()
        self.assertEqual(self.snapshot(run)["state"], "running")
        self.agent.emergency_status.assert_not_called()
        self.assertIsNone(self.monitor._worker)

    def test_locked_desktop_refuses_new_input_without_receipt(self):
        self.status(1, locked=True)
        for method in ("run.prepare", "run.start"):
            denied = self.request(method, self.input, request_id="new")
            self.assertEqual(denied["error"]["code"], "RESOURCE_DENIED")
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM run").fetchone()[0], 0)
        self.status(2)
        self.assertTrue(self.start(self.input, "new"))

    def assert_no_admission(self):
        self.assertFalse(self.engine.run_api.plans)
        self.assertFalse(self.manager.busy.is_set())
        with self.workspace.transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM run LIMIT 1").fetchone())
            self.assertIsNone(
                db.execute("SELECT 1 FROM command_receipt WHERE method='run.start'").fetchone()
            )

    def test_locked_admission_rechecks_revoked_client(self):
        self.status(1, locked=True)
        for method in ("run.prepare", "run.start"):
            with self.subTest(method=method):
                session = self.engine.open_session(method, self.editor.permissions)

                def revoke(*, client=session.client_id, **_options):
                    self.engine.revoke_client(client)
                    return self.agent.emergency_status.return_value

                self.agent.emergency_status.side_effect = revoke
                reply = self.request(method, self.input, session=session)
                self.assertEqual(reply["error"]["code"], "ACCESS_DENIED")
                self.assert_no_admission()

    def test_locked_admission_rechecks_deadline(self):
        self.status(1, locked=True)

        def expire(**_options):
            self.elapsed[0] += 1
            return self.agent.emergency_status.return_value

        self.agent.emergency_status.side_effect = expire
        for method in ("run.prepare", "run.start"):
            with self.subTest(method=method):
                reply = self.request(method, self.input, deadline_ms=1000)
                self.assertEqual(reply["error"]["code"], "DEADLINE_EXCEEDED")
                self.assert_no_admission()

    def test_admission_transport_failure_rechecks_original_grant(self):
        valid = True

        def authorize():
            if not valid:
                raise DeskWeaveError("ACCESS_DENIED", "原授权已失效。")

        def disconnect(**_options):
            nonlocal valid
            valid = False
            raise OSError("disconnected")

        session = self.engine.open_session("grant", self.editor.permissions, revalidate=authorize)
        with patch.object(self.monitor, "capture", disconnect):
            for method in ("run.prepare", "run.start"):
                with self.subTest(method=method):
                    valid = True
                    reply = self.request(method, self.input, session=session)
                    self.assertEqual(reply["error"]["code"], "ACCESS_DENIED")
                    self.assert_no_admission()

    def test_admission_failure_rechecks_original_connection_after_reconnect(self):
        def reconnect(**_options):
            self.engine.close_session(self.editor.id)
            self.engine.open_session(self.editor.client_id, self.editor.permissions)
            raise DeskWeaveError("TRANSPORT_CLOSED", "连接已关闭。")

        for method in ("run.prepare", "run.start"):
            with self.subTest(method=method), patch.object(self.monitor, "capture", reconnect):
                self.editor = self.engine.open_session("runner", self.editor.permissions)
                reply = self.request(method, self.input)
                self.assertEqual(reply["error"]["code"], "ACCESS_DENIED")
                self.assert_no_admission()

    def test_admission_failure_rechecks_request_cancellation(self):
        cancelled = False

        def authorize():
            if cancelled:
                raise DeskWeaveError("CANCELLED", "请求已取消。")

        def cancel(**_options):
            nonlocal cancelled
            cancelled = True
            raise DeskWeaveError("RESOURCE_DENIED", "桌面已锁定。")

        with patch.object(self.monitor, "capture", cancel):
            for method in ("run.prepare", "run.start"):
                with self.subTest(method=method):
                    cancelled = False
                    reply = self.engine.dispatch(
                        self.editor.id,
                        {
                            "protocolVersion": "1.0",
                            "kind": "request",
                            "id": method,
                            "session": self.editor.id,
                            "workspace": self.workspace.id,
                            "method": method,
                            "deadlineMs": 1000,
                            "params": self.input,
                        },
                        authorize=authorize,
                    )
                    self.assertEqual(reply["error"]["code"], "CANCELLED")
                    self.assert_no_admission()

    def test_replaced_agent_cannot_report_a_lock_for_the_new_connection(self):
        self.status(1, locked=True)

        def replace_agent(**_options):
            self.engine._desktop_agent = Mock(
                epoch=self.agent.epoch,
                session=self.agent.session,
                running=True,
                workspace_id=self.workspace.id,
            )
            return self.agent.emergency_status.return_value

        self.agent.emergency_status.side_effect = replace_agent
        for method in ("run.prepare", "run.start"):
            with self.subTest(method=method):
                self.engine._desktop_agent = self.agent
                reply = self.request(method, self.input)
                self.assertEqual(reply["error"]["code"], "SESSION_UNAVAILABLE")
                self.assert_no_admission()

    def test_admission_maps_agent_disconnect_and_preserves_agent_errors(self):
        for method in ("run.prepare", "run.start"):
            for error, expected in (
                (OSError("disconnected"), "SESSION_UNAVAILABLE"),
                (DeskWeaveError("TRANSPORT_CLOSED", "已断开。"), "SESSION_UNAVAILABLE"),
                (DeskWeaveError("METHOD_UNAVAILABLE", "旧版。"), "METHOD_UNAVAILABLE"),
            ):
                with (
                    self.subTest(method=method, expected=expected, error=type(error).__name__),
                    patch.object(self.monitor, "capture", side_effect=error),
                ):
                    reply = self.request(method, self.input)
                    self.assertEqual(reply["error"]["code"], expected)
                    self.assert_no_admission()

    def test_drain_during_failed_admission_reports_closed_workspace(self):
        self.status(1, locked=True)

        def drain(**_options):
            self.assertTrue(self.engine.begin_idle_shutdown())
            return self.agent.emergency_status.return_value

        self.agent.emergency_status.side_effect = drain
        reply = self.request("run.start", self.input)
        self.assertEqual(reply["error"]["code"], "WORKSPACE_CLOSED")
        self.assert_no_admission()

    def test_rearm_invalidates_old_plan_and_old_start_replays_without_agent(self):
        plan = self.success("run.prepare", self.input)
        params = self.input | {"planId": plan["planId"]}
        self.status(2)
        rejected = self.request("run.start", params)
        self.assertEqual(rejected["error"]["code"], "RUN_PLAN_STALE")
        new = self.success("run.prepare", self.input)
        current = self.input | {"planId": new["planId"]}
        run = self.start(current, "start")
        self.status(4)
        self.monitor._poll()
        self.runtime.pump()
        before = self.snapshot(run)
        self.assertEqual((before["state"], before["cleanup"]), ("cancelled", "notRequired"))
        self.engine._desktop_agent = None
        self.assertEqual(self.start(current, "start"), run)
        self.assertEqual(self.snapshot(run)["lastSeq"], before["lastSeq"])
        self.port.execute.assert_not_called()

    def test_paused_and_queued_input_stops_without_copying_another_lease_cleanup(self):
        first = self.start(self.input, "active")
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.snapshot(first)["state"], "running")
        second = self.start(self.input, "pending")
        third = self.start(self.input, "next")
        other = self.start(self.logic, "unrelated")
        self.pause(first)
        self.pause(second)
        self.status(1, locked=True, cleanup="failed")
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.snapshot(other)["state"], "running")
        for run in (first, second, third):
            state = self.snapshot(run)
            self.assertEqual((state["state"], state["cleanup"]), ("cancelled", "notRequired"))
        self.status(2)
        self.elapsed[0] += 3
        self.runtime.pump()
        self.assertEqual(self.snapshot(other)["state"], "succeeded")
        self.port.execute.assert_not_called()

    def test_stop_after_commit_before_registration_never_attaches(self):
        original = self.monitor.register

        def stop(*args):
            self.status(1, locked=True)
            self.monitor.observe(
                self.agent, self.agent.epoch, self.agent.session, self.agent.emergency_status()
            )
            original(*args)

        with patch.object(self.monitor, "register", stop):
            run = self.start(self.input, "race")
        self.runtime.pump()
        state = self.snapshot(run)
        self.assertEqual((state["state"], state["lastSeq"]), ("cancelled", "2"))
        self.assertFalse(self.manager.busy.is_set())
        self.port.execute.assert_not_called()

    def test_queued_cleanup_survives_stop_resume_and_shutdown(self):
        run = self.start(self.input, "queued")
        self.runtime.emergency(run, "stopping", "pending")
        self.runtime.pump()
        state = self.snapshot(run)
        self.assertEqual((state["state"], state["cleanup"]), ("stopping", "pending"))
        for method in ("pause", "resume", "stop"):
            future = self.runtime.control(run, method, state["controlVersion"], access=self.access)
            self.runtime.pump()
            self.assertEqual(future.exception(timeout=1).code, "REVISION_CONFLICT")
        self.manager.close()
        after = self.snapshot(run)
        self.assertEqual((after["state"], after["cleanup"]), ("interrupted", "pending"))
        self.assertFalse(self.manager.busy.is_set())

    def test_status_does_not_publish_a_reply_older_than_an_observed_lock(self):
        self.status(3, locked=True)
        self.monitor.observe(
            self.agent, self.agent.epoch, self.agent.session, self.agent.emergency_status()
        )
        self.status(2)
        reader = self.engine.open_session("reader", {"desktop.stop"})
        reply = self.request("emergency.status", {}, session=reader)
        self.assertEqual(reply.get("error", {}).get("code"), "SESSION_UNAVAILABLE")
        self.assertNotIn("result", reply)

    def test_inconsistent_status_cannot_authorize_input(self):
        self.status(2, cleanup="pending")
        reply = self.request("run.start", self.input)
        self.assertEqual(reply.get("error", {}).get("code"), "INTERNAL_ERROR")
        self.assertFalse(self.manager.busy.is_set())

    def test_no_grant_waiting_on_a_replaced_connection_needs_no_input_cleanup(self):
        run = self.start(self.input, "waiting")
        self.agent.session = "other"
        self.monitor._poll()
        self.runtime.pump()
        state = self.snapshot(run)
        self.assertEqual((state["state"], state["cleanup"]), ("cancelled", "notRequired"))
        self.port.execute.assert_not_called()

    def test_status_read_does_not_hold_storage_or_dispatch_and_revocation_blocks_admission(self):
        from concurrent.futures import ThreadPoolExecutor

        def lock_probe():
            with self.engine._mutex, self.workspace._mutex:
                self.engine.revoke_client(self.editor.client_id)

        def status(**_options):
            pool.submit(lock_probe).result(timeout=3)
            return self.agent.emergency_status.return_value

        self.agent.emergency_status.side_effect = status
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = self.request("run.start", self.input)
        self.assertEqual(result["error"]["code"], "ACCESS_DENIED")
        self.assertFalse(self.manager.busy.is_set())

    def test_observation_before_first_attach_is_required(self):
        run = self.start(self.input, "waiting")
        self.runtime.pump()
        self.assertEqual(self.snapshot(run)["state"], "queued")
        self.status(1, locked=True)
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.snapshot(run)["state"], "cancelled")
        self.port.execute.assert_not_called()

    def borrowed(self, *, queued=False):
        self.agent_fixture()
        run = self.start(self.logic, "borrowed")
        if not queued:
            self.runtime.pump()
        self.agent.lease_acquire(run, ["target"])
        return run

    def assert_outcome(self, run, state, cleanup):
        value = self.snapshot(run)
        self.assertEqual((value["state"], value["cleanup"]), (state, cleanup))
        return value

    def stop_command(self, run):
        future = self.runtime.control(
            run, "stop", self.snapshot(run)["controlVersion"], access=self.access
        )
        self.runtime.pump()
        self.assertEqual(future.result(timeout=1)["state"], "stopping")

    def sample(self):
        self.monitor._poll()
        self.runtime.pump()

    def lock_with_failed_cleanup(self):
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

    def test_lock_before_wait_completes_is_not_overwritten_by_success(self):
        run = self.borrowed()
        self.lock_with_failed_cleanup()
        self.elapsed[0] += 2
        self.runtime.pump()
        before = self.assert_outcome(run, "stopping", "pending")
        self.sample()
        after = self.assert_outcome(run, "failed", "failed")
        self.assertEqual(after["dataVersion"], before["dataVersion"])
        self.assertEqual(int(after["lastSeq"]), int(before["lastSeq"]) + 1)
        self.assertFalse(self.manager.busy.is_set())

    def test_command_waits_for_the_original_cleanup_after_a_lock(self):
        run = self.borrowed()
        self.agent.emergency_status.return_value = LOCKED
        self.agent.lease_status.return_value = PENDING
        self.stop_command(run)
        self.sample()
        self.assert_outcome(run, "stopping", "pending")
        self.agent.lease_status.return_value = RELEASED
        self.sample()
        self.assert_outcome(run, "cancelled", "succeeded")
        self.assertFalse(self.manager.busy.is_set())

    def test_client_revocation_cannot_skip_cleanup_before_the_next_sample(self):
        run = self.borrowed()
        self.lock_with_failed_cleanup()
        self.manager.revoke_client(self.editor.client_id)
        self.runtime.pump()
        self.assert_outcome(run, "stopping", "pending")
        self.sample()
        self.assert_outcome(run, "failed", "failed")

    def test_paused_queue_stop_waits_for_cleanup_and_never_attaches(self):
        run = self.borrowed(queued=True)
        self.pause(run)
        self.lock_with_failed_cleanup()
        self.stop_command(run)
        before = self.assert_outcome(run, "stopping", "pending")
        self.sample()
        after = self.assert_outcome(run, "failed", "failed")
        # The queued root remains pending until the final transition.
        self.assertEqual(after["dataVersion"], before["dataVersion"] + 1)
        with self.workspace.transaction() as db:
            states = db.execute("SELECT state FROM frame WHERE run_id=?", (run,))
            self.assertEqual([row["state"] for row in states], ["cancelled"])
        self.assertNotIn(run, self.runtime._active)
        self.assertFalse(self.manager.busy.is_set())

    def test_success_releases_the_lease_and_finishes_the_frame_once(self):
        run = self.borrowed()
        self.elapsed[0] += 2
        self.runtime.pump()
        waiting = self.assert_outcome(run, "stopping", "pending")
        self.agent.lease_status.return_value = {
            **RELEASED,
            "state": "active",
            "reason": None,
            "generation": 11,
            "cleanup": "notRequired",
        }
        self.sample()
        self.agent.release.assert_called_once_with(
            {"leaseId": "lease", "reason": "finished", "generation": 11}
        )
        self.agent.lease_status.return_value = PENDING
        self.sample()
        self.assert_outcome(run, "stopping", "pending")
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.sample()
        final = self.assert_outcome(run, "succeeded", "succeeded")
        self.assertEqual(final["dataVersion"], waiting["dataVersion"])
        self.assertEqual(int(final["lastSeq"]), int(waiting["lastSeq"]) + 1)
        self.agent.release.assert_called_once()
        with self.workspace.transaction() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM run_event WHERE kind='frame.completed' AND run_id=?",
                    (run,),
                ).fetchone()[0],
                1,
            )

    def test_released_queue_stop_and_late_acquire_of_a_terminal_run(self):
        run = self.borrowed(queued=True)
        self.stop_command(run)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.sample()
        self.assert_outcome(run, "cancelled", "succeeded")
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        self.agent.acquire.assert_called_once()
        self.assertFalse(self.manager.busy.is_set())

    def test_unavailable_lease_history_during_release_interrupts_the_run(self):
        run = self.borrowed()
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.side_effect = DeskWeaveError("LEASE_EXPIRED", "租约记录已失效。")
        self.sample()
        self.assert_outcome(run, "interrupted", "pending")
        self.assertFalse(self.manager.busy.is_set())

    def test_queue_shutdown_while_waiting_for_lease_cleanup(self):
        run = self.borrowed(queued=True)
        self.stop_command(run)
        self.manager.close()
        self.assert_outcome(run, "interrupted", "pending")
        self.assertFalse(self.manager.busy.is_set())

    def test_drain_does_not_issue_a_second_release_while_one_is_in_flight(self):
        run = self.borrowed()
        self.agent.lease_status.return_value = {
            **RELEASED,
            "state": "active",
            "reason": None,
            "generation": 11,
            "cleanup": "notRequired",
        }

        def release(_params):
            self.stop_command(run)
            self.sample()
            self.assert_outcome(run, "stopping", "pending")
            self.agent.release.assert_called_once()
            return {"generation": 12, "cleanup": "succeeded"}

        self.agent.release.side_effect = release
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.sample()
        self.assert_outcome(run, "cancelled", "succeeded")
        self.agent.release.assert_called_once()

    def agent_fixture(self):
        self.agent = self.engine._desktop_agent = _Agent(self.monitor)
        self.agent.workspace_id = self.workspace.id
        self.agent.close = Mock()

    def test_close_during_planned_queue_stop_without_a_grant_needs_no_cleanup(self):
        run = self.start(self.input, "close")
        self.stop_command(run)
        self.manager.close()
        self.assert_outcome(run, "cancelled", "notRequired")
        self.assertFalse(self.manager.busy.is_set())

    def test_disconnect_before_the_first_write_does_not_leave_a_planned_run_pending(self):
        self.agent_fixture()
        run = self.start(self.input, "planned")

        def disconnect(*args, **kwargs):
            self.agent.running = False
            self.monitor._poll()
            raise DeskWeaveError("TRANSPORT_CLOSED", "尚未写入。")

        with (
            patch.object(self.agent, "_exchange_frame", disconnect),
            self.assertRaises(DeskWeaveError),
        ):
            self.agent.lease_acquire(run, ["target"])
        self.runtime.pump()
        self.agent.acquire.assert_not_called()
        self.assert_outcome(run, "cancelled", "notRequired")

    def finish_input_before_lock(self, *, grant):
        from deskweave.domain.frozen import NULL

        self.agent_fixture()
        self.port.execute.side_effect = lambda kernel, change, frame, node, now: kernel._complete(
            change, frame, node, NULL
        )
        run = self.start(self.input, "planned")
        self.sample()
        if grant:
            self.agent.lease_acquire(run, ["target"])
            self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.elapsed[0] += 2
        self.runtime.pump()
        self.assert_outcome(run, "stopping", "pending")
        self.monitor._poll()
        self.assertEqual(self.runtime.emergency_for(run)[0], "succeeded")
        self.monitor.observe(self.agent, self.agent.epoch, self.agent.session, LOCKED)
        self.runtime.pump()
        self.assert_outcome(run, "cancelled", "succeeded" if grant else "notRequired")
        self.port.execute.assert_called_once()

    def test_lock_preempts_an_uncommitted_input_success(self):
        self.finish_input_before_lock(grant=False)

    def test_lock_after_release_preempts_an_uncommitted_planned_success(self):
        self.finish_input_before_lock(grant=True)

    def test_ordinary_success_with_detached_lease_ignores_a_later_lock(self):
        run = self.borrowed()
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.elapsed[0] += 2
        self.runtime.pump()
        self.monitor._poll()
        self.monitor.observe(self.agent, self.agent.epoch, self.agent.session, LOCKED)
        self.runtime.pump()
        self.assert_outcome(run, "succeeded", "succeeded")

    def late_grant(self, *, failure):
        self.agent_fixture()
        run = self.start(self.input if failure else self.logic, "late")
        self.sample()
        if failure:
            self.port.execute.side_effect = DeskWeaveError("RESOURCE_NOT_FOUND", "目标不存在。")

        def granted(params):
            self.elapsed[0] += 2
            self.runtime.pump()
            self.assert_outcome(run, "stopping", "pending")
            return self.agent._grant(params)

        self.agent.acquire.side_effect = granted
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        self.assertNotIn("急停", denied.exception.message)
        self.agent.release.assert_called_once()
        self.sample()
        self.assert_outcome(run, "failed" if failure else "succeeded", "succeeded")
        if failure:
            result = self.runtime.result(run, access=self.access)
            self.assertEqual(result["error"]["code"], "RESOURCE_NOT_FOUND")

    def test_late_grant_cannot_replace_success_with_an_emergency(self):
        self.late_grant(failure=False)

    def test_late_grant_cannot_replace_a_node_error_with_an_emergency(self):
        self.late_grant(failure=True)

    def test_revoke_prevents_acquisition_even_before_the_scheduler_handles_stop(self):
        self.agent_fixture()
        run = self.start(self.logic, "revoked")
        self.runtime.pump()
        self.engine.revoke_client(self.editor.client_id)
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.agent.acquire.assert_not_called()
        self.runtime.pump()
        self.assertEqual(self.manager.lifecycle.read(run)["state"], "cancelled")

    def test_revoke_after_submission_refuses_and_releases_the_grant(self):
        self.agent_fixture()
        run = self.start(self.logic, "revoke-after")
        self.runtime.pump()

        def grant(params):
            self.engine.revoke_client(self.editor.client_id)
            return self.agent._grant(params)

        self.agent.acquire.side_effect = grant
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.agent.release.assert_called_once()
        self.runtime.pump()
        self.sample()
        self.assertEqual(self.manager.lifecycle.read(run)["state"], "cancelled")
        self.assertFalse(self.manager.busy.is_set())

    def test_versioned_revoke_is_checked_before_first_write(self):
        self.agent_fixture()
        run = self.start(self.logic, "version")
        self.runtime.pump()
        exchange = self.agent._exchange_frame

        def revoke(*args, **kwargs):
            self.manager.revoke_client(self.access.client_id, self.access.authorization_version)
            return exchange(*args, **kwargs)

        with (
            patch.object(self.agent, "_exchange_frame", revoke),
            self.assertRaises(DeskWeaveError) as denied,
        ):
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.agent.acquire.assert_not_called()
        self.runtime.pump()
        self.assert_outcome(run, "cancelled", "notRequired")

    def test_preterminal_poll_may_not_confirm_a_new_cleanup_goal(self):
        from deskweave.domain.frozen import NULL

        self.agent_fixture()
        self.port.execute.side_effect = lambda kernel, change, frame, node, now: kernel._complete(
            change, frame, node, NULL
        )
        run = self.start(self.input, "late-status")
        self.sample()
        self.agent.lease_acquire(run, ["target"])
        self.agent.lease_release("lease", 11)

        def complete(*args, **kwargs):
            self.agent.emergency_status.return_value = LOCKED
            self.elapsed[0] += 2
            self.runtime.pump()
            return {**RELEASED, "reason": "finished"}

        self.agent.lease_status.side_effect = complete
        self.sample()
        self.assert_outcome(run, "stopping", "pending")
        self.agent.lease_status.side_effect = None
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.sample()
        self.assert_outcome(run, "cancelled", "succeeded")

    def test_close_between_queue_commit_and_publication_preserves_no_grant(self):
        from concurrent.futures import ThreadPoolExecutor

        run = self.start(self.input, "closing")
        transition = self.manager.lifecycle.transition
        closing = []

        def publish(*args, **kwargs):
            response = transition(*args, **kwargs)
            if response["state"] == "stopping":
                closing.append(pool.submit(self.manager.close))
                self.assertTrue(self.manager._closed.wait(3))
            return response

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(self.manager.lifecycle, "transition", publish),
        ):
            command = self.runtime.control(run, "stop", 0, access=self.access)
            self.runtime.tick()
            self.assertEqual(command.result(timeout=3)["state"], "stopping")
            closing[0].result(timeout=3)
        self.agent.lease_acquire.assert_not_called()
        self.assert_outcome(run, "cancelled", "notRequired")
        self.assertFalse(self.manager.busy.is_set())

    def close_during_application(self, *, planned, submitted):
        self.agent_fixture()
        run = self.start(self.input if planned else self.logic, "close-grant")
        self.sample()

        def disconnect(*args, guarded_write, **kwargs):
            if submitted:
                guarded_write.before_write()
                guarded_write.submitted = True
            self.manager.close()
            if not submitted:
                guarded_write.before_write()
            raise DeskWeaveError("TRANSPORT_CLOSED", "未收到授予回执。")

        with (
            patch.object(self.agent, "_exchange_frame", disconnect),
            self.assertRaises(DeskWeaveError),
        ):
            self.agent.lease_acquire(run, ["target"])
        self.agent.acquire.assert_not_called()
        outcome = ("interrupted", "pending") if submitted else ("cancelled", "notRequired")
        self.assert_outcome(run, *outcome)
        self.assertFalse(self.manager.busy.is_set())

    def test_close_before_borrowed_application_write_has_no_grant(self):
        self.close_during_application(planned=False, submitted=False)

    def test_close_before_planned_application_write_has_no_grant(self):
        self.close_during_application(planned=True, submitted=False)

    def test_close_after_application_write_keeps_possible_grant_pending(self):
        self.close_during_application(planned=True, submitted=True)

    def test_close_during_prior_lease_lookup_retains_unconfirmed_lease(self):
        run = self.borrowed()

        def close(*args, **kwargs):
            self.manager.close()
            raise DeskWeaveError("TRANSPORT_CLOSED", "无法核对原租约。")

        self.agent.lease_status.side_effect = close
        with self.assertRaises(DeskWeaveError):
            self.agent.lease_acquire(run, ["target"])
        self.agent.acquire.assert_called_once()
        self.assert_outcome(run, "interrupted", "pending")

    def test_close_during_poll_cannot_cancel_an_already_verified_result(self):
        from threading import Event

        self.agent_fixture()
        run = self.start(self.input, "cleanup")
        self.sample()
        self.agent.lease_acquire(run, ["target"])
        self.port.execute.side_effect = DeskWeaveError("RESOURCE_NOT_FOUND", "目标不存在。")
        self.elapsed[0] += 2
        self.runtime.pump()
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.monitor._poll()
        self.assertEqual(self.runtime.emergency_for(run), ("failed", "succeeded"))
        polling = Event()

        def wait_for_close(*, cancel, **kwargs):
            polling.set()
            if not cancel.wait(4):
                raise TimeoutError("观察器未停止。")
            raise DeskWeaveError("CANCELLED", "观察器关闭。")

        self.agent.emergency_status.side_effect = wait_for_close
        with self.monitor._condition:
            type(self.monitor)._start(self.monitor)
        self.assertTrue(polling.wait(3))
        self.manager.close()
        self.assert_outcome(run, "failed", "succeeded")
        self.assertEqual(
            self.runtime.result(run, access=self.access)["error"]["code"], "RESOURCE_NOT_FOUND"
        )
        self.assertFalse(self.monitor._worker.is_alive())

    def test_draining_an_inflight_step_stops_admission_before_waiting_for_the_lock(self):
        from concurrent.futures import ThreadPoolExecutor

        from deskweave.engine.scheduler import YieldStep

        self.agent_fixture()
        run = self.start(self.logic, "drain")
        self.runtime.pump()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.runtime._step_lock:
                closing = pool.submit(self.manager.close)
                self.assertTrue(self.manager._closed.wait(3))
                with (
                    patch.object(self.runtime, "_executing", self.runtime._active[run]),
                    self.assertRaises(YieldStep),
                ):
                    self.runtime._checkpoint()
                with self.assertRaises(DeskWeaveError) as denied:
                    self.agent.lease_acquire(run, ["target"])
                self.assertEqual(denied.exception.code, "WORKSPACE_CLOSED")
                self.agent.acquire.assert_not_called()
            closing.result(timeout=3)
        self.assert_outcome(run, "cancelled", "notRequired")

    def test_planned_success_without_a_postterminal_sample_does_not_survive_disconnect(self):
        from deskweave.domain.frozen import NULL

        self.agent_fixture()
        self.port.execute.side_effect = lambda kernel, change, frame, node, now: kernel._complete(
            change, frame, node, NULL
        )
        run = self.start(self.input, "unverified")
        self.sample()
        self.elapsed[0] += 2
        self.runtime.pump()
        self.assert_outcome(run, "stopping", "pending")
        self.agent.running = False
        self.manager.close()
        self.assert_outcome(run, "cancelled", "notRequired")

    def released_before_end(self, *, planned=True, queued=False, sample=True):
        self.agent_fixture()
        run = self.start(self.input if planned else self.logic, "released")
        if not queued:
            self.sample()
        grant = self.agent.lease_acquire(run, ["target"])
        self.agent.lease_release(grant["leaseId"], grant["generation"])
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        if sample:
            self.monitor._poll()
        return run

    def test_close_after_a_confirmed_release_keeps_the_cleanup_result(self):
        run = self.released_before_end()
        self.manager.close()
        self.assert_outcome(run, "cancelled", "succeeded")

    def test_queue_close_after_a_confirmed_release_keeps_the_cleanup_result(self):
        run = self.released_before_end(queued=True)
        self.manager.close()
        self.assert_outcome(run, "cancelled", "succeeded")

    def test_detached_ordinary_grant_keeps_cleanup_without_linking_a_later_lock(self):
        run = self.released_before_end(planned=False)
        self.agent.emergency_status.return_value = LOCKED
        self.sample()
        self.elapsed[0] += 2
        self.runtime.pump()
        self.assert_outcome(run, "succeeded", "succeeded")

    def close_during_second_request(
        self, *, queued=False, sample=True, submitted=False, locked=False
    ):
        run = self.released_before_end(queued=queued, sample=sample)

        def close(*args, guarded_write, **kwargs):
            if submitted:
                guarded_write.before_write()
                guarded_write.submitted = True
            if locked:
                self.monitor.observe(self.agent, self.agent.epoch, self.agent.session, LOCKED)
            else:
                self.stop_command(run)
            self.manager.close()
            if not submitted:
                guarded_write.before_write()
            raise DeskWeaveError("TRANSPORT_CLOSED", "未收到授予回执。")

        with patch.object(self.agent, "_exchange_frame", close), self.assertRaises(DeskWeaveError):
            self.agent.lease_acquire(run, ["target"])
        self.agent.acquire.assert_called_once()
        self.assert_outcome(
            run, *(("interrupted", "pending") if submitted else ("cancelled", "succeeded"))
        )
        self.assertFalse(self.manager.busy.is_set())

    def test_drain_before_second_write_does_not_erase_the_previous_release(self):
        self.close_during_second_request()

    def test_drain_before_second_write_after_checking_a_prior_grant(self):
        self.close_during_second_request(queued=True, sample=False)

    def test_lock_before_second_write_keeps_the_first_confirmed_cleanup(self):
        self.close_during_second_request(locked=True)

    def test_issued_second_request_can_no_longer_rely_on_the_first_cleanup(self):
        self.close_during_second_request(submitted=True)

    def read_lease(self, run):
        import sqlite3
        from contextlib import closing

        # An independent reader sees only committed state.
        with closing(sqlite3.connect(self.directory / "data/workspace.db")) as other:
            return other.execute(
                "SELECT agent_epoch,lease_id,generation,cleanup FROM run_input_lease "
                "WHERE run_id=?",
                (run,),
            ).fetchone()

    def test_intent_precedes_the_native_write_and_identity_precedes_delivery(self):
        self.agent_fixture()
        run = self.start(self.logic, "intent")
        self.runtime.pump()
        exchange = self.agent._exchange_frame
        witnessed = []

        def before_send(*args, **kwargs):
            self.assertFalse(self.workspace._connection.in_transaction)
            witnessed.append(self.read_lease(run))
            return exchange(*args, **kwargs)

        def before_delivery(**_kwargs):
            if self.agent.acquire.called:
                self.assertFalse(self.workspace._connection.in_transaction)
                witnessed.append(self.read_lease(run))
            return self.agent.emergency_status.return_value

        self.agent.emergency_status.side_effect = before_delivery
        with patch.object(self.agent, "_exchange_frame", before_send):
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(
            witnessed, [("epoch", None, None, "pending"), ("epoch", "lease", 11, "pending")]
        )

    def test_unconfirmed_application_prevents_new_input_plans_even_before_terminal_commit(self):
        self.agent_fixture()
        run = self.start(self.logic, "original")
        self.runtime.pump()
        self.agent.acquire.side_effect = OSError("reply lost")
        with self.assertRaises(OSError):
            self.agent.lease_acquire(run, ["target"])
        for method in ("run.prepare", "run.start"):
            with self.subTest(method=method):
                denied = self.request(method, self.input, request_id=method)
                self.assertEqual(denied["error"]["code"], "EFFECT_UNCERTAIN")
        self.assertFalse(self.engine.run_api.plans)
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM run").fetchone()[0], 1)
        self.runtime.pump()
        self.assert_outcome(run, "interrupted", "pending")
        self.agent.acquire.assert_called_once()

    def test_only_an_original_release_can_clear_the_gate_for_input_preparation(self):
        from concurrent.futures import ThreadPoolExecutor

        run = self.borrowed()
        self.agent.running = False
        self.sample()
        self.assert_outcome(run, "interrupted", "pending")
        self.agent_fixture()
        self.agent.session = "reconnected"
        self.agent.lease_status.return_value = PENDING
        self.assertEqual(
            self.request("run.prepare", self.input)["error"]["code"], "EFFECT_UNCERTAIN"
        )

        def locks_free():
            with self.engine._mutex, self.workspace._mutex, self.monitor._condition:
                return self.manager.lifecycle.read(run)["state"]

        def verify(*args, **_kwargs):
            self.assertEqual(args, ("lease",))
            self.assertEqual(pool.submit(locks_free).result(timeout=3), "interrupted")
            return RELEASED

        with ThreadPoolExecutor(max_workers=1) as pool:
            self.agent.lease_status.side_effect = verify
            self.success("run.prepare", self.input)
        self.assertIsNone(self.read_lease(run))
        self.assert_outcome(run, "interrupted", "pending")
        self.agent.acquire.assert_not_called()

    def test_unknown_outcome_before_fifo_write_blocks_the_next_application(self):
        first = self.borrowed()
        second = self.start(self.logic, "next")
        exchange = self.agent._exchange_frame

        def disconnect(*args, **kwargs):
            self.agent.emergency_status.side_effect = OSError("lost connection")
            self.monitor._poll()
            self.agent.emergency_status.side_effect = None
            return exchange(*args, **kwargs)

        with (
            patch.object(self.agent, "_exchange_frame", disconnect),
            self.assertRaises(DeskWeaveError) as denied,
        ):
            self.agent.lease_acquire(second, ["target"])
        self.assertEqual(denied.exception.code, "EFFECT_UNCERTAIN")
        self.agent.acquire.assert_called_once()
        self.assertIsNone(self.read_lease(second))
        self.runtime.pump()
        self.assert_outcome(first, "interrupted", "pending")
        self.assert_outcome(second, "running", "notRequired")

    def test_failed_intent_and_database_contention_do_not_submit_a_request(self):
        import sqlite3
        from contextlib import closing

        self.agent_fixture()
        run = self.start(self.logic, "contention")
        self.runtime.pump()
        with closing(sqlite3.connect(self.directory / "data/workspace.db")) as other:
            other.execute("BEGIN IMMEDIATE")
            with self.assertRaises(DeskWeaveError) as busy:
                self.agent.lease_acquire(run, ["target"], timeout=0.1)
            self.assertIn(busy.exception.code, {"STORAGE_ERROR", "DEADLINE_EXCEEDED"})
            other.rollback()
        with self.workspace.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER reject_intent BEFORE INSERT ON run_input_lease "
                "BEGIN SELECT RAISE(ABORT,'intent'); END"
            )
        with self.assertRaises(DeskWeaveError) as failed:
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(failed.exception.code, "STORAGE_ERROR")
        self.agent.acquire.assert_not_called()
        self.assertIsNone(self.read_lease(run))
        with self.workspace.transaction() as db:
            db.execute("DROP TRIGGER reject_intent")
        self.agent.lease_acquire(run, ["target"])
        self.agent.acquire.assert_called_once()

    def test_grant_write_failure_cannot_deliver_or_repeat_the_lease(self):
        self.agent_fixture()
        run = self.start(self.logic, "grant")
        self.runtime.pump()
        with self.workspace.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER reject_grant BEFORE UPDATE OF lease_id ON run_input_lease "
                "WHEN NEW.lease_id IS NOT NULL BEGIN SELECT RAISE(ABORT,'grant'); END"
            )
        with self.assertRaises(DeskWeaveError) as failed:
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(failed.exception.code, "STORAGE_ERROR")
        self.agent.release.assert_called_once_with(
            {"leaseId": "lease", "generation": 11, "reason": "cancelled"}
        )
        self.assertEqual(self.read_lease(run), ("epoch", None, None, "pending"))
        self.runtime.pump()
        self.assert_outcome(run, "stopping", "pending")
        with self.workspace.transaction() as db:
            db.execute("DROP TRIGGER reject_grant")
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.sample()
        self.agent.acquire.assert_called_once()
        self.assert_outcome(run, "cancelled", "succeeded")
        self.assertIsNone(self.read_lease(run))

    def test_release_write_failure_preserves_the_guard_and_retries_only_status(self):
        run = self.borrowed()
        self.agent.emergency_status.return_value = LOCKED
        self.agent.lease_status.return_value = PENDING
        self.sample()
        self.assert_outcome(run, "stopping", "pending")
        with self.workspace.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER reject_cleanup BEFORE UPDATE OF cleanup ON run_input_lease "
                "BEGIN SELECT RAISE(ABORT,'cleanup'); END"
            )
        self.agent.lease_status.return_value = RELEASED
        self.sample()
        self.assertEqual(self.read_lease(run), ("epoch", "lease", 11, "pending"))
        self.assert_outcome(run, "stopping", "pending")
        with self.workspace.transaction() as db:
            db.execute("DROP TRIGGER reject_cleanup")
        self.sample()
        self.agent.acquire.assert_called_once()
        self.agent.release.assert_not_called()
        self.assert_outcome(run, "cancelled", "succeeded")
        self.assertIsNone(self.read_lease(run))

    def test_second_refusal_restores_the_record_for_the_prior_release(self):
        run = self.released_before_end(planned=False)
        released = ("epoch", "lease", 11, "succeeded")
        self.assertEqual(self.read_lease(run), released)
        self.agent.acquire.side_effect = DeskWeaveError("RESOURCE_DENIED", "未获授予。")
        with self.assertRaises(DeskWeaveError):
            self.agent.lease_acquire(run, ["target"])
        self.assertEqual(self.read_lease(run), released)
        self.elapsed[0] += 2
        self.runtime.pump()
        self.assert_outcome(run, "succeeded", "succeeded")
        self.assertIsNone(self.read_lease(run))

    def application_waiting_on_a_lost_run(self, *, external):
        first = self.borrowed()
        next_run = "external" if external else self.start(self.logic, "next")

        def grant(params):
            self.agent.emergency_status.side_effect = OSError("transient connection failure")
            self.monitor._poll()
            self.agent.emergency_status.side_effect = None
            return {**self.agent._grant(params), "leaseId": "next", "generation": 13}

        self.agent.acquire.side_effect = grant
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire(next_run, ["target"])
        self.assertEqual(denied.exception.code, "EFFECT_UNCERTAIN")
        self.agent.release.assert_called_once_with(
            {"leaseId": "next", "generation": 13, "reason": "cancelled"}
        )
        self.runtime.pump()
        self.assert_outcome(first, "interrupted", "pending")
        self.assertEqual(self.read_lease(first), ("epoch", "lease", 11, "pending"))

    def test_lost_lease_blocks_delivery_of_an_external_grant_already_in_flight(self):
        self.application_waiting_on_a_lost_run(external=True)

    def test_lost_lease_blocks_delivery_of_a_managed_grant_already_in_flight(self):
        self.application_waiting_on_a_lost_run(external=False)

    def grant_after_unrecorded_predecessor(self, *, external):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        self.agent_fixture()
        first = self.start(self.logic, "first")
        self.runtime.pump()
        second = "external" if external else self.start(self.logic, "second")
        if not external:
            self.assertEqual(self.snapshot(second)["state"], "queued")
        first_waiting, second_waiting, grant_second = Event(), Event(), Event()

        def grant(params):
            if params["runId"] == first:
                first_waiting.set()
                self.assertTrue(second_waiting.wait(5))
                return {**self.agent._grant(params), "expiresInMs": 10000}
            self.assertEqual(params["runId"], second)
            second_waiting.set()
            self.assertTrue(grant_second.wait(5))
            return {
                **self.agent._grant(params),
                "leaseId": "next",
                "generation": 13,
                "expiresInMs": 10000,
            }

        self.agent.acquire.side_effect = grant
        self.agent.lease_status.return_value = PENDING
        self.agent.release.side_effect = lambda params: {
            "generation": params["generation"] + 1,
            "cleanup": "succeeded",
        }
        with self.workspace.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER reject_first_grant BEFORE UPDATE OF lease_id "
                "ON run_input_lease WHEN NEW.lease_id='lease' "
                "BEGIN SELECT RAISE(ABORT,'first grant'); END"
            )
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                earlier = pool.submit(self.agent.lease_acquire, first, ["target"], wait_ms=10000)
                try:
                    self.assertTrue(first_waiting.wait(5))
                    later = pool.submit(self.agent.lease_acquire, second, ["target"], wait_ms=10000)
                    self.assertTrue(second_waiting.wait(5))
                    with self.assertRaises(DeskWeaveError) as failed:
                        earlier.result(timeout=5)
                    self.assertEqual(failed.exception.code, "STORAGE_ERROR")
                    self.agent.release.assert_called_once_with(
                        {"leaseId": "lease", "generation": 11, "reason": "cancelled"}
                    )
                    self.assertEqual(self.read_lease(first), ("epoch", None, None, "pending"))
                finally:
                    second_waiting.set()
                    grant_second.set()
                with self.assertRaises(DeskWeaveError) as denied:
                    later.result(timeout=5)
                self.assertEqual(denied.exception.code, "EFFECT_UNCERTAIN")
        finally:
            with self.workspace.transaction() as db:
                db.execute("DROP TRIGGER reject_first_grant")
        self.assertEqual(self.agent.acquire.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in self.agent.release.call_args_list],
            [
                {"leaseId": "lease", "generation": 11, "reason": "cancelled"},
                {"leaseId": "next", "generation": 13, "reason": "cancelled"},
            ],
        )

    def test_unrecorded_first_grant_blocks_delivery_to_a_queued_run(self):
        self.grant_after_unrecorded_predecessor(external=False)

    def test_unrecorded_first_grant_blocks_delivery_to_an_external_waiter(self):
        self.grant_after_unrecorded_predecessor(external=True)

    def test_reopen_after_queued_stop_with_no_request_does_not_require_input_cleanup(self):
        from deskweave.adapters.workspace import Workspace

        run = self.start(self.input, "queue-stop")
        self.stop_command(run)
        self.assert_outcome(run, "stopping", "pending")
        self.agent.lease_acquire.assert_not_called()
        self.assertIsNone(self.read_lease(run))
        self.assertIsNone(self.monitor._worker)
        self.assertIsNone(self.runtime._thread)

        # Close the storage handle without running the in-memory cleanup worker.
        self.workspace.close()
        self.workspace = Workspace(self.directory)
        self.addCleanup(self.workspace.close)
        self.engine = self.make_engine()
        self.editor = self.engine.open_session("runner", {"run.read"})
        self.assert_outcome(run, "interrupted", "notRequired")
