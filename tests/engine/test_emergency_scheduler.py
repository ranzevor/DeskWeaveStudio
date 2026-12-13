import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from deskweave.adapters.run_commands import RunCommand
from deskweave.adapters.run_lifecycle import RunLifecycleStore
from deskweave.adapters.run_views import record_run
from deskweave.adapters.workspace import Workspace
from deskweave.engine.run_planning import RunAccess, RunService
from deskweave.engine.scheduler import Runtime
from deskweave.errors import DeskWeaveError
from tests.engine.test_runtime import flow, node


class EmergencySchedulerTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.workspace = Workspace(Path(root) / "workspace", create=True)
        self.addCleanup(self.workspace.close)
        self.access = RunAccess(
            "runner",
            "grant",
            1,
            frozenset({"workflow.read", "run.execute", "run.read", "run.control"}),
        )
        self.now = 0.0
        self.runtime = Runtime(self.workspace, threaded=False, clock=lambda: self.now)
        self.addCleanup(self.runtime.close)
        self.lifecycle = RunLifecycleStore(self.workspace)

    def save(self, value, dependencies=None):
        return self.workspace.save(
            "editor",
            value["id"],
            {
                "workflowId": value["id"],
                "draftVersion": 1,
                "baseRevision": None,
                "definition": value,
                "dependencies": dependencies or {},
            },
        )["revision"]

    def start(self, name="wait", *, tree=False, attach=True, nodes=None):
        wait = node("wait", "time.wait", {"durationMs": 1000})
        value = flow(name, nodes or [wait])
        dependencies = {}
        if tree:
            child = flow("child", [wait])
            dependencies["child"] = {
                "kind": "workflow",
                "workflowId": "child",
                "revision": self.save(child),
            }
            call = node(
                "call",
                "flow.call",
                {"workflow": "child", "inputs": {}, "mode": "start"},
                next="wait",
            )
            call["store"] = "handle"
            value = flow(name, [call, wait], resources={"child": {"kind": "workflow"}})
        run = RunService(self.workspace).accept(
            self.access,
            name,
            {
                "workflowId": name,
                "revision": self.save(value, dependencies),
                "inputs": {},
                "targets": {},
                "detached": False,
            },
        )["runId"]
        if attach:
            self.runtime.attach(run, self.access)
        return run

    def state(self, run):
        return self.runtime.read_state(run, access=self.access)

    def events(self, run):
        with self.workspace.transaction() as connection:
            return [
                (row["kind"], self.workspace._read_object(row["payload_hash"]))
                for row in connection.execute(
                    "SELECT * FROM run_event WHERE run_id=? ORDER BY seq", (run,)
                )
            ]

    def test_stopping_freezes_tree_and_outlives_ordinary_controls(self):
        run = self.start(tree=True)
        self.runtime.pump()
        before = self.state(run)
        self.assertEqual(len(self.runtime._active[run].frames), 2)
        self.runtime.signal(run, "stop")
        self.runtime.emergency(run, "stopping", "pending")
        self.runtime.tick()
        stopping = self.state(run)
        self.assertEqual((stopping["state"], stopping["cleanup"]), ("stopping", "pending"))
        self.assertEqual(stopping["controlVersion"], before["controlVersion"] + 1)
        self.assertEqual(stopping["dataVersion"], before["dataVersion"])
        self.runtime.finish_cleanup(run, "succeeded", "succeeded")
        self.assertEqual(self.runtime.emergency_for(run), ("stopping", "pending"))
        self.now = 3600.0
        self.runtime.signal(run, "pause")
        self.runtime.emergency(run, "stopping", "pending")
        for command in ("pause", "resume", "stop"):
            future = self.runtime.control(
                run, command, stopping["controlVersion"], access=self.access
            )
            self.runtime.tick()
            self.assertEqual(future.exception(timeout=1).code, "REVISION_CONFLICT")
        self.assertEqual(self.runtime.pump(), 0)
        self.assertEqual(self.state(run), stopping)
        self.runtime.emergency(run, "cancelled", "succeeded")
        self.runtime.pump()
        after = self.state(run)
        self.assertEqual((after["state"], after["cleanup"]), ("cancelled", "succeeded"))
        self.assertEqual(after["activeMs"], stopping["activeMs"])
        self.assertEqual(after["dataVersion"], stopping["dataVersion"] + 1)
        self.assertIsNone(self.runtime.emergency_for(run))
        self.assertNotIn(run, self.runtime._active)
        self.runtime.emergency(run, "cancelled", "succeeded")
        self.runtime.emergency(run, "stopping", "pending")
        self.runtime.pump()
        self.assertEqual(self.state(run), after)
        events = self.events(run)
        self.assertEqual(len(events), int(after["lastSeq"]))
        changes = [payload for kind, payload in events if kind == "run.state.changed"]
        self.assertEqual(
            changes[-2:],
            [
                {key: state[key] for key in ("state", "controlVersion", "dataVersion")}
                for state in (stopping, after)
            ],
        )
        self.assertEqual(
            [e["state"] for kind, e in events if kind == "frame.completed"],
            ["cancelled", "cancelled"],
        )

    def test_replay_survives_emergency_but_new_pause_and_resume_do_not(self):
        run = self.start()
        version = self.state(run)["controlVersion"]
        receipt = RunCommand(
            self.access,
            "pause",
            "run.pause",
            {"runId": run, "expectedControlVersion": version},
            deadline=None,
            clock=lambda: self.now,
            authorize=lambda: None,
        )
        paused = self.runtime.control(run, "pause", version, access=self.access, receipt=receipt)
        self.runtime.pump()
        self.runtime.hold_for_lease(run, True)
        replay = self.runtime.control(run, "pause", version, access=self.access, receipt=receipt)
        self.runtime.pump()
        self.assertEqual(replay.result(), receipt.result(paused.result()))
        self.runtime.hold_for_lease(run, False)
        resume = self.runtime.control(
            run, "resume", paused.result()["controlVersion"], access=self.access
        )
        self.runtime.emergency(run, "stopping", "pending")
        self.now = 1801.0
        self.runtime.pump()
        self.assertEqual(resume.exception().code, "REVISION_CONFLICT")
        for state in ("stopping", "failed"):
            if state == "failed":
                self.runtime.emergency(run, "failed", "failed")
            replay = self.runtime.control(
                run, "pause", version, access=self.access, receipt=receipt
            )
            self.runtime.pump()
            self.assertEqual(replay.result(), receipt.result(paused.result()))
            self.assertEqual(self.state(run)["state"], state)
        self.assertEqual(self.state(run)["error"]["code"], "INPUT_RELEASE_FAILED")

    def test_release_result_during_stopping_commit_is_delivered_once(self):
        run = self.start()
        self.runtime.emergency(run, "stopping", "pending")

        def notify(*args, **kwargs):
            record_run(*args, **kwargs)
            self.runtime.emergency(run, "failed", "failed")
            self.runtime.emergency(run, "interrupted", "pending")

        with patch("deskweave.adapters.execution.record_run", notify):
            self.runtime.tick()
        self.assertEqual(self.runtime.emergency_for(run), ("failed", "failed"))
        self.assertEqual(self.runtime.pump(), 1)
        self.assertEqual(self.state(run)["cleanup"], "failed")
        self.assertIsNone(self.runtime.emergency_for(run))

    def test_commit_races_do_not_advance_or_finish_a_stopped_run(self):
        for case in ("attach", "prepare", "finish", "resume", "stop", "signal"):
            with self.subTest(case=case):
                run = self.start(case, attach=case != "attach")
                if case not in {"attach", "prepare"}:
                    self.runtime.pump()
                if case == "resume":
                    self.runtime.signal(run, "pause")
                    self.runtime.pump()
                before = self.lifecycle.read(run)
                if case == "finish":
                    self.now += 1
                if case in {"resume", "stop"}:
                    future = self.runtime.control(
                        run, case, before["control_version"], access=self.access
                    )
                if case == "signal":
                    self.runtime.signal(run, "stop")
                self.interrupt_commit(run, attach=case == "attach")
                if case in {"resume", "stop"}:
                    self.assertEqual(future.exception(timeout=1).code, "REVISION_CONFLICT")
                self.assertEqual(self.lifecycle.read(run), before)
                self.runtime.pump()
                if case != "attach":
                    self.assertEqual(self.state(run)["cleanup"], "succeeded")

    def interrupt_commit(self, run, *, attach=False, hold=False):
        writing, release = Event(), Event()

        def block(*args, **kwargs):
            record_run(*args, **kwargs)
            writing.set()
            self.assertTrue(release.wait(5))

        with (
            patch("deskweave.adapters.execution.record_run", block),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            operation = (
                pool.submit(self.runtime.attach, run, self.access)
                if attach
                else pool.submit(self.runtime.tick)
            )
            try:
                self.assertTrue(writing.wait(5))
                if hold:
                    pool.submit(self.runtime.hold_for_lease, run, True).result(2)
                else:
                    pool.submit(self.runtime.emergency, run, "cancelled", "succeeded").result(2)
            finally:
                release.set()
            if attach:
                self.assertEqual(operation.exception(timeout=2).code, "REVISION_CONFLICT")
            else:
                self.assertTrue(operation.result(timeout=2))

    def test_storage_rollback_retries_without_replaying_a_step(self):
        run = self.start(tree=True)
        self.runtime.pump()
        before = self.state(run)
        previous = self.events(run)
        self.runtime.emergency(run, "failed", "failed")

        def fail(*args, **kwargs):
            record_run(*args, **kwargs)
            raise sqlite3.OperationalError("storage failure")

        with patch("deskweave.adapters.execution.record_run", fail):
            with self.assertRaises(sqlite3.OperationalError):
                self.runtime.tick()
        self.assertEqual(self.state(run), before)
        self.assertEqual(self.events(run), previous)
        self.assertEqual(self.runtime.emergency_for(run), ("failed", "failed"))
        self.runtime.pump()
        self.assertEqual(self.state(run)["error"]["code"], "INPUT_RELEASE_FAILED")
        self.assertEqual(self.state(run)["steps"], before["steps"])
        self.assertEqual(self.state(run)["controlVersion"], before["controlVersion"] + 1)

    def test_worker_retries_emergency_without_starving_other_runs(self):
        blocked = self.start("blocked")
        healthy = self.start("healthy")
        self.runtime.pump()
        self.now += 1
        recovered, completed, stopped = Event(), Event(), Event()

        def publish(change):
            if change.run.id == healthy and change.run.state == "succeeded":
                completed.set()
            if change.run.id == blocked and change.run.state == "failed":
                stopped.set()

        def storage(connection, identity, *args, **kwargs):
            if identity == blocked and not recovered.is_set():
                raise sqlite3.OperationalError("emergency storage unavailable")
            record_run(connection, identity, *args, **kwargs)

        self.runtime.on_publish = publish
        self.runtime.emergency(blocked, "failed", "failed")
        with patch("deskweave.adapters.execution.record_run", storage):
            self.runtime.start()
            try:
                self.assertTrue(completed.wait(5))
                self.assertIn("storageFailure", self.state(blocked))
            finally:
                recovered.set()
            self.assertTrue(stopped.wait(5))
        self.assertEqual(self.state(healthy)["state"], "succeeded")
        self.assertEqual(self.state(blocked)["cleanup"], "failed")
        self.assertNotIn("storageFailure", self.state(blocked))
        self.assertEqual(
            [e["state"] for kind, e in self.events(blocked) if kind == "run.state.changed"],
            ["queued", "preparing", "running", "failed"],
        )

    def test_emergency_bypasses_full_control_queue_and_discards_late_cleanup(self):
        run = self.start()
        controls = [self.runtime.control(run, "pause", 1, access=self.access) for _ in range(64)]
        overflow = self.runtime.control(run, "stop", 1, access=self.access)
        self.assertEqual(overflow.exception(timeout=1).code, "LIMIT_EXCEEDED")
        self.runtime.emergency(run, "interrupted", "pending")
        self.runtime.tick()
        state = self.state(run)
        self.assertEqual((state["state"], state["cleanup"]), ("interrupted", "pending"))
        self.assertTrue(all(not control.done() for control in controls))
        self.runtime.emergency(run, "cancelled", "succeeded")
        self.runtime.pump()
        self.assertEqual(self.state(run), state)
        self.assertTrue(all(control.exception(timeout=1) for control in controls))

    def test_close_preserves_confirmed_outcomes_and_interrupts_pending_frames(self):
        pending = self.start("pending", tree=True)
        self.runtime.pump()
        self.runtime.emergency(pending, "stopping", "pending")
        self.runtime.tick()
        failed = self.start("failed")
        released = self.start("released")
        self.runtime.emergency(failed, "failed", "failed")
        self.runtime.emergency(released, "cancelled", "notRequired")
        self.runtime.close()
        self.assertEqual(self.state(pending)["state"], "interrupted")
        self.assertEqual(self.state(pending)["cleanup"], "pending")
        self.assertEqual(self.state(failed)["error"]["code"], "INPUT_RELEASE_FAILED")
        self.assertEqual(self.state(released)["state"], "cancelled")
        self.assertEqual(self.state(released)["cleanup"], "notRequired")
        with self.workspace.transaction() as connection:
            frames = connection.execute(
                "SELECT state FROM frame WHERE run_id=?", (pending,)
            ).fetchall()
        self.assertEqual([row[0] for row in frames], ["cancelled", "cancelled"])
        self.assertEqual(self.lifecycle.recover(), 0)

    def test_completed_root_waits_for_verified_cleanup_without_repeating_outputs(self):
        run = self.start(nodes=[node("end", "flow.return", {"values": {"result": 42}})])
        self.runtime.terminal_guard = lambda *_: nullcontext(True)
        self.runtime.finish_cleanup(run, "succeeded", "succeeded")
        self.assertIsNone(self.runtime.emergency_for(run))
        self.runtime.pump()
        waiting = self.runtime.result(run, access=self.access)
        self.assertEqual((waiting["state"], waiting["cleanup"]), ("stopping", "pending"))
        self.assertEqual(waiting["output"]["value"], {"result": 42})
        self.assertFalse(self.runtime._active[run].frames)
        self.assertEqual(self.runtime.emergency_for(run), ("stopping", "pending"))
        self.runtime.finish_cleanup(run, "failed", "succeeded")
        self.now += 3600
        self.assertEqual(self.runtime.pump(), 0)
        self.runtime.finish_cleanup(run, "succeeded", "succeeded")
        with patch.object(self.runtime.kernel, "terminate", side_effect=AssertionError):
            self.runtime.pump()
        after = self.runtime.result(run, access=self.access)
        self.assertEqual((after["state"], after["cleanup"]), ("succeeded", "succeeded"))
        self.assertEqual(after["controlVersion"], waiting["controlVersion"] + 1)
        self.assertEqual(int(after["lastSeq"]), int(waiting["lastSeq"]) + 1)
        for key in ("activeMs", "dataVersion", "output", "steps"):
            self.assertEqual(after[key], waiting[key])
        self.assertEqual(sum(kind == "frame.completed" for kind, _ in self.events(run)), 1)

    def test_stop_receipt_and_closed_tree_survive_late_emergency(self):
        run = self.start(tree=True)
        self.runtime.pump()
        self.runtime.terminal_guard = lambda *_: nullcontext(True)
        version = self.state(run)["controlVersion"]
        receipt = RunCommand(
            self.access,
            "stop",
            "run.stop",
            {"runId": run, "expectedControlVersion": version},
            deadline=None,
            clock=lambda: self.now,
            authorize=lambda: None,
        )
        stop = self.runtime.control(run, "stop", version, access=self.access, receipt=receipt)
        self.runtime.pump()
        waiting = stop.result()
        self.assertEqual((waiting["state"], waiting["cleanup"]), ("stopping", "pending"))
        self.runtime.emergency(run, "stopping", "pending")
        self.runtime.finish_cleanup(run, "cancelled", "succeeded")
        self.assertEqual(self.runtime.pump(), 0)
        self.runtime.emergency(run, "failed", "failed")
        replay = self.runtime.control(run, "stop", version, access=self.access, receipt=receipt)
        self.runtime.pump()
        self.assertEqual(replay.result(), receipt.result(waiting))
        after = self.state(run)
        self.assertEqual(after["error"]["code"], "INPUT_RELEASE_FAILED")
        self.assertEqual(after["dataVersion"], waiting["dataVersion"])
        self.assertEqual(sum(kind == "frame.completed" for kind, _ in self.events(run)), 2)

    def test_normal_release_keeps_original_failure_and_revocation_errors(self):
        def revoked():
            raise DeskWeaveError("ACCESS_DENIED", "授权已撤销。")

        self.runtime.terminal_guard = lambda *_: nullcontext(True)
        failed = self.start("failed", nodes=[node("check", "logic.assert", {"condition": False})])
        denied = self.start("denied")
        self.runtime._active[denied].access = replace(self.access, revalidate=revoked)
        self.runtime.pump()
        for run, goal, code in (
            (failed, "failed", "ASSERTION_FAILED"),
            (denied, "cancelled", "ACCESS_DENIED"),
        ):
            self.assertEqual(self.state(run)["state"], "stopping")
            self.runtime.finish_cleanup(run, goal, "notRequired")
            self.runtime.pump()
            self.assertEqual(self.state(run)["state"], goal)
            self.assertEqual(self.state(run)["error"]["code"], code)

    def test_urgent_stop_preempts_normal_cleanup_at_commit(self):
        run = self.start(nodes=[node("end", "flow.return", {"values": {"result": 42}})])
        self.runtime.terminal_guard = lambda *_: nullcontext(True)
        self.runtime.pump()
        waiting = self.state(run)
        self.runtime.finish_cleanup(run, "succeeded", "succeeded")
        self.interrupt_commit(run)
        self.assertEqual(self.state(run), waiting)
        self.runtime.pump()
        result = self.runtime.result(run, access=self.access)
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["output"]["value"], {"result": 42})
        self.assertEqual(
            [e["state"] for kind, e in self.events(run) if kind == "run.state.changed"],
            ["queued", "preparing", "running", "stopping", "cancelled"],
        )

    def test_close_during_final_commit_does_not_discard_a_newer_release_failure(self):
        run = self.start(nodes=[node("end", "flow.return", {"values": {"result": 42}})])
        self.runtime.terminal_guard = lambda *_: nullcontext(True)
        self.runtime.pump()
        self.runtime.finish_cleanup(run, "succeeded", "succeeded")
        writing, release = Event(), Event()

        def block(connection, identity, state, *args, **kwargs):
            record_run(connection, identity, state, *args, **kwargs)
            if state == "succeeded":
                writing.set()
                self.assertTrue(release.wait(5))

        with (
            patch("deskweave.adapters.execution.record_run", block),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            settling = pool.submit(self.runtime.tick)
            try:
                self.assertTrue(writing.wait(5))
                self.runtime.emergency(run, "failed", "failed")
                closing = pool.submit(self.runtime.close)
                with self.runtime._condition:
                    self.assertTrue(
                        self.runtime._condition.wait_for(lambda: self.runtime._closing, timeout=2)
                    )
            finally:
                release.set()
            settling.result(timeout=5)
            closing.result(timeout=5)
        after = self.state(run)
        self.assertEqual((after["state"], after["cleanup"]), ("failed", "failed"))
        self.assertEqual(after["error"]["code"], "INPUT_RELEASE_FAILED")
        self.assertEqual(sum(kind == "frame.completed" for kind, _ in self.events(run)), 1)

    def test_failed_commit_releases_reservation_and_close_preserves_pending_result(self):
        attempts = []

        @contextmanager
        def guard(identity, state):
            self.assertEqual((identity, state), (run, "succeeded"))
            try:
                yield True
            except sqlite3.OperationalError:
                attempts.append("rolledBack")
                raise
            attempts.append("committed")

        run = self.start(nodes=[node("end", "flow.return", {"values": {"result": 42}})])
        self.runtime.tick()
        self.runtime.terminal_guard = guard
        before = self.state(run)
        with patch("deskweave.adapters.execution.record_run", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.runtime.tick()
        self.runtime.finish_cleanup(run, "succeeded", "succeeded")
        self.assertIsNone(self.runtime.emergency_for(run))
        self.assertEqual(self.state(run), before)
        self.runtime.pump()
        self.assertEqual(attempts, ["rolledBack", "committed"])
        self.runtime.close()
        result = self.runtime.result(run, access=self.access)
        self.assertEqual((result["state"], result["cleanup"]), ("interrupted", "pending"))
        self.assertEqual(result["output"]["value"], {"result": 42})
        self.assertEqual(sum(kind == "frame.completed" for kind, _ in self.events(run)), 1)

    def test_lease_check_yields_ready_step_without_losing_it_or_spinning(self):
        run = self.start(nodes=[node("end", "flow.return", {"values": {"result": 42}})])
        self.runtime.tick()
        before = self.state(run)
        self.interrupt_commit(run, hold=True)
        healthy = self.start("healthy")
        self.runtime.pump()
        self.now += 1
        self.runtime.pump()
        self.assertEqual(self.state(healthy)["state"], "succeeded")
        self.assertEqual(self.state(run), before)
        self.assertEqual(self.runtime.pump(), 0)
        self.runtime.hold_for_lease(run, False)
        self.runtime.pump()
        self.assertEqual(self.state(run)["state"], "succeeded")

    def test_lease_check_defers_internal_stop_and_blocks_fresh_controls(self):
        run = self.start()
        self.runtime.hold_for_lease(run, True)
        self.runtime.signal(run, "stop")
        command = self.runtime.control(run, "pause", 1, access=self.access)
        self.assertEqual(self.runtime.pump(), 1)
        self.assertEqual(command.exception(timeout=1).code, "REVISION_CONFLICT")
        self.assertEqual(self.state(run)["state"], "preparing")
        self.runtime.hold_for_lease(run, False)
        self.runtime.pump()
        self.assertEqual(self.state(run)["state"], "cancelled")
        other = self.start("other", attach=False)
        self.runtime.hold_for_lease(other, True)
        with self.assertRaises(DeskWeaveError) as caught:
            self.runtime.attach(other, self.access)
        self.assertEqual(caught.exception.code, "REVISION_CONFLICT")
        self.runtime.emergency(other, "cancelled", "notRequired")
        self.assertFalse(self.runtime.held_for_lease(other))

    def test_pending_transition_is_idempotent_and_recovery_preserves_cleanup(self):
        from deskweave.adapters.run_leases import RunLeaseStore

        run = self.start(attach=False)
        leases = RunLeaseStore(self.workspace)
        leases.reserve(run, "test-agent", None)
        original = leases.pending(None)
        self.assertEqual(len(original), 1)
        self.assertEqual(original[0].run_id, run)
        self.assertIsNone(original[0].grant)

        def handle(identity, state, cleanup):
            row = self.lifecycle.read(identity)
            self.lifecycle.transition(
                identity, state, row["control_version"], system=True, cleanup=cleanup
            )
            return True

        self.runtime.emergency_handler = handle
        self.runtime.emergency(run, "stopping", "pending")
        self.runtime.pump()
        before = self.lifecycle.read(run)
        self.assertEqual(before["cleanup"], "pending")
        handle(run, "stopping", "pending")
        self.assertEqual(self.lifecycle.read(run), before)
        self.assertEqual(self.lifecycle.recover(), 1)
        after = self.lifecycle.read(run)
        self.assertEqual((after["state"], after["cleanup"]), ("interrupted", "pending"))
        self.assertEqual(leases.pending(None), original)
        with self.assertRaises(DeskWeaveError):
            handle(run, "cancelled", "succeeded")
        self.assertEqual(self.lifecycle.read(run), after)
