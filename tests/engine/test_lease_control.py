from __future__ import annotations

import sqlite3
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.errors import DeskWeaveError
from deskweave.json import digest
from tests.engine import test_run_effects as effects
from tests.engine import test_run_lease_recovery as recovery
from tests.engine.test_run_emergency_monitor import LOCKED, RELEASED, pause_status
from tests.engine.test_run_text import SyntheticAgent


class RunLeaseControlTests(unittest.TestCase):
    def setUp(self, *, independent_window=False):
        case = self.case = recovery.RunLeaseRecoveryTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        self.window_target = None
        self.run_id = self._borrow_window(case) if independent_window else case.borrowed()
        self.engine = case.engine
        self.runtime = case.runtime
        self.agent = case.agent
        self.monitor = case.monitor
        self.controls = self.engine.runs.control
        case.editor = self.engine.open_session("owner", {"run.control", "run.read"}, local=True)
        self.version = case.history(self.run_id)["control_version"]
        self.agent.register_resume_confirmation = Mock(return_value="a" * 64)

    def _borrow_window(self, case):
        case.agent = case.engine._desktop_agent = SyntheticAgent(case.engine, case.engine.clock)
        picker = case.engine.open_session("resume-window-picker", {"desktop.input"}, local=True)
        picked = case.success("target.select", {"selectionGrant": "resume-window"}, session=picker)
        self.assertEqual(picked["kind"], "window")
        self.window_target = picked["targetToken"]
        run = case.start()
        case.runtime.pump()
        case.agent.lease_acquire(run, [self.window_target])
        self.assertEqual(case.agent.acquire.call_args.args[0]["targets"], [self.window_target])
        self.assertEqual(case.association(run), ("epoch", "lease", 11, "pending"))
        return run

    def use_lease_clock(self):
        # This synthetic Agent has no heartbeat worker. Advance the lease
        # clock with the runtime so worker scheduling cannot expire it.
        origin = time.monotonic()
        clock = SimpleNamespace(monotonic=lambda: origin + self.case.elapsed[0])
        self.enterContext(patch("deskweave.engine.lease_control.time", clock))
        self.enterContext(patch("deskweave.engine.run_resume.time", clock))
        self.controls.plans.clock = lambda: self.case.now[0]

    def wire(self, method, *, version=None, **params):
        return self.case.success("run." + method, self.args(version, **params))

    def args(self, version=None, **params):
        return {
            "runId": self.run_id,
            "expectedControlVersion": (self.version if version is None else version),
            **params,
        }

    def command(self, action, version=None):
        version = self.version if version is None else version
        future = self.runtime.control(
            self.run_id, action, version, access=self.engine.run_access(self.case.editor)
        )
        self.assertTrue(self.runtime.tick())
        return future

    def state(self):
        return self.case.success("run.snapshot", {"runId": self.run_id})

    def hold(self, *, held=None, target="second", cursor=None):
        status = pause_status(
            token=target,
            held=[{"kind": "key", "key": "ShiftLeft"}] if held is None else held,
            cursor=cursor,
            targets=[
                {"targetToken": key, "targetVersion": "1", "topologyVersion": "2"}
                for key in ("first", "second")
            ],
        )
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = status
        self.agent.lease_status.return_value = status
        result = self.command("pause").result(timeout=2)
        self.assertEqual(result["state"], "paused")
        self.version = result["controlVersion"]
        return status["pauseSnapshot"]

    def prepare(self):
        return self.wire("resume.prepare")

    def confirmed(self, plan):
        grant = self.engine.confirm_run_resume(self.case.editor, plan, lambda _: True)
        return self.args(resumePlanId=plan["planId"], confirmationGrant=grant)

    def denied(self, method, params, code, **kw):
        result = self.case.request(method, params, **kw)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], code)

    def test_pause_and_resume_lost_reply_read_back_original_lease_only(self):
        def lose(call):
            def invoke(args):
                call(args)
                raise OSError("synthetic lost reply")

            return invoke

        self.agent.pause.side_effect = lose(self.agent._pause)
        self.agent.resume.side_effect = lose(self.agent._resume)
        self.runtime.start()
        self.assertEqual(self.state()["resume"]["availability"], "notPaused")
        paused = self.case.success("run.pause", self.args(), request_id="pause")
        self.assertEqual(self.state()["resume"]["availability"], "ready")
        args = self.args(paused["controlVersion"])
        resumed = self.case.success("run.resume", args, request_id="resume")
        self.assertEqual(resumed["state"], "running")
        self.assertEqual(self.case.success("run.resume", args, request_id="resume"), resumed)
        self.assertEqual(self.case.success("run.pause", self.args(), request_id="pause"), paused)
        for call in (self.agent.pause, self.agent.resume):
            call.assert_called_once()
        with self.case.workspace.transaction() as db:
            row = db.execute(
                "SELECT state,consumed_by_request,resume_attempt_id FROM resume_plan"
            ).fetchone()
        self.assertEqual(
            tuple(row),
            ("consumed", "resume", self.agent.resume.call_args.args[0]["resumeAttemptId"]),
        )

    def test_mismatched_attempt_is_not_retried_or_published_as_running(self):
        self.hold(held=[], target=None)

        def lose(params):
            self.agent._resume({**params, "resumeAttemptId": "another"})
            raise OSError("lost reply")

        self.agent.resume.side_effect = lose
        error = self.command("resume").exception(timeout=2)
        self.assertEqual(error.code, "EFFECT_UNCERTAIN")
        self.agent.resume.assert_called_once()
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "stopping")
        self.assertEqual(self.state()["resume"]["availability"], "notPaused")

    def test_confirmation_is_bound_to_exact_host_review_and_one_plan(self):
        point = self.hold()
        plan = self.prepare()
        self.assertEqual(plan["restoreTargetToken"], "second")
        self.assertIsNone(plan["pointerToRestore"])
        altered = {**plan, "restoreTargetToken": "first"}
        other = self.engine.open_session("owner", {"run.control"}, local=True)
        review = Mock(return_value=True)
        for session, value in ((other, plan), (self.case.editor, altered)):
            with self.assertRaises(DeskWeaveError):
                self.engine.confirm_run_resume(session, value, review)
        review.assert_not_called()
        with self.assertRaises(DeskWeaveError):
            self.engine.confirm_run_resume(self.case.editor, plan, lambda _: False)
        self.agent.register_resume_confirmation.assert_not_called()
        params = self.confirmed(plan)
        self.agent.register_resume_confirmation.assert_called_once()
        sent = self.agent.register_resume_confirmation.call_args.kwargs
        self.assertEqual(sent["checkpoint_hash"], point["checkpointHash"])
        self.assertEqual(sent["resume_plan_hash"], plan["planHash"])
        self.assertLessEqual(sent["ttl_ms"], 2000)
        with self.assertRaises(DeskWeaveError):
            self.engine.confirm_run_resume(self.case.editor, plan, lambda _: True)
        self.runtime.start()
        self.denied("run.resume", params, "RESOURCE_DENIED", session=other)
        self.denied(
            "run.resume", {**params, "confirmationGrant": "other"}, "LOCAL_CONFIRMATION_REQUIRED"
        )
        self.agent.resume.assert_not_called()
        result = self.case.success("run.resume", params, request_id="original")
        replay = self.case.success("run.resume", params, request_id="original")
        self.assertEqual(result, replay)
        self.denied("run.resume", params, "RESUME_PLAN_CONSUMED")
        self.agent.resume.assert_called_once()
        with self.case.workspace.transaction() as db:
            rows = [
                tuple(r)
                for table in ("pause_record", "resume_plan", "command_receipt")
                for r in db.execute("SELECT * FROM " + table)
            ]
        self.assertNotIn(params["confirmationGrant"], str(rows))
        self.assertNotIn(self.case.editor.id, str(rows))
        self.assertNotIn("ShiftLeft", str(rows))

    def test_expired_plan_cannot_authorize_restoration(self):
        self.hold()
        now = [1_800_000_000.0]
        self.controls.plans.clock = lambda: now[0]
        plan = self.prepare()
        params = self.confirmed(plan)
        now[0] += 3
        self.runtime.start()
        self.denied("run.resume", params, "RESUME_PLAN_EXPIRED")
        discarded = self.wire("resume.discard", planId=plan["planId"])
        self.assertEqual((discarded["discarded"], discarded["state"]), (False, "expired"))
        self.assertEqual(self.state()["state"], "paused")
        self.agent.resume.assert_not_called()

    def test_discard_during_review_and_session_close_invalidate_the_grant(self):
        self.hold()
        plan = self.prepare()

        def cancel(_):
            self.wire("resume.discard", planId=plan["planId"])
            return True

        with self.assertRaises(DeskWeaveError):
            self.engine.confirm_run_resume(self.case.editor, plan, cancel)
        self.agent.register_resume_confirmation.assert_not_called()
        next_plan = self.prepare()
        self.engine.close_session(self.case.editor.id)
        with self.assertRaises(DeskWeaveError):
            self.engine.confirm_run_resume(self.case.editor, next_plan, lambda _: True)
        with self.case.workspace.transaction() as db:
            self.assertEqual(
                [r[0] for r in db.execute("SELECT state FROM resume_plan")],
                ["cancelled", "cancelled"],
            )

    def test_replaced_agent_or_changed_checkpoint_refuses_before_registering(self):
        self.hold()
        first = self.prepare()
        self.agent.lease_status.return_value = pause_status(identity="switched")
        review = Mock(return_value=True)
        with self.assertRaises(DeskWeaveError):
            self.engine.confirm_run_resume(self.case.editor, first, review)
        review.assert_not_called()
        self.agent.register_resume_confirmation.assert_not_called()
        self.agent.session = "other-session"
        self.assertEqual(self.state()["resume"]["availability"], "unavailable")
        self.agent.resume.assert_not_called()

    def submit_running(self, *, relative):
        params = effects.params()
        if self.window_target is not None:
            params["targetToken"] = self.window_target
        if relative:
            params["operation"]["action"] = "pointer.delta"
            params["operation"]["params"] = {"target": "main", "dx": -7, "dy": 3, "durationMs": 120}
        if relative or self.window_target is not None:
            params["payloadHash"] = compute_segment_payload_hash(
                params["targetToken"], params["operation"]
            )

        def dispatch(key, message, *, guarded_write, **options):
            self.assertEqual(message["method"], "segment.submit")
            guarded_write.before_write()
            guarded_write.submitted = True
            return {
                "protocolVersion": "1.0",
                "kind": "response",
                "replyTo": key,
                "ok": True,
                "result": effects.receipt("running"),
            }

        with patch.object(self.agent, "_exchange_frame", dispatch):
            self.agent.call("segment.submit", params)
        return {
            "segmentId": params["segmentId"],
            "payloadHash": params["payloadHash"],
            "eventCount": 8,
            "nextEventIndex": 3,
            "activeElapsedUs": 6000,
            "remainingDelayUs": 500,
        }

    def test_relative_motion_checkpoint_binds_pointer_and_never_replays_the_segment(self):
        cursor = self.submit_running(relative=True)
        status = pause_status(held=[], cursor=cursor, token="test-only-target")
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = status
        self.agent.lease_status.return_value = status
        paused = self.command("pause").result(timeout=2)
        self.version = paused["controlVersion"]
        self.assertEqual(self.state()["resume"]["availability"], "needsLocalConfirmation")
        self.assertEqual(
            self.command("resume").exception(timeout=2).code, "LOCAL_CONFIRMATION_REQUIRED"
        )
        plan = self.prepare()
        self.assertEqual(plan["pointerToRestore"], status["pauseSnapshot"]["pointer"])
        self.assertEqual(plan["restoreTargetToken"], "test-only-target")
        self.runtime.start()
        result = self.case.success("run.resume", self.confirmed(plan))
        self.assertEqual(result["state"], "running")
        self.agent.resume.assert_called_once()
        with self.case.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM effect_intent").fetchone()[0], 1)
            persisted = tuple(db.execute("SELECT * FROM pause_record").fetchone())
        self.assertIn(digest("test-only-target"), persisted)
        self.assertNotIn("test-only-target", str(persisted))
        self.assertNotIn("remainingDelayUs", str(persisted))

    def click_pause(self, next_event, *, needs_pointer):
        params = effects.params()
        params["operation"].update(
            action="pointer.click",
            params={
                "target": "main",
                "position": {"kind": "point", "space": "desktopPhysical", "x": 42, "y": -1},
                "button": "left",
                "clicks": 2,
                "intervalMs": 1000,
            },
        )
        params["payloadHash"] = compute_segment_payload_hash(
            params["targetToken"], params["operation"]
        )
        with patch.object(effects, "params", return_value=params):
            cursor = self.submit_running(relative=False)
        cursor.update(
            eventCount=5,
            nextEventIndex=next_event,
            activeElapsedUs={0: 0, 1: 0, 3: 100_000, 5: 1_100_000}[next_event],
            remainingDelayUs=950_000 if next_event == 3 else 0,
        )
        status = pause_status(held=[], cursor=cursor, token="test-only-target")
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = status
        self.agent.lease_status.return_value = status
        self.version = self.command("pause").result(timeout=2)["controlVersion"]
        if needs_pointer:
            self.assertEqual(self.state()["resume"]["availability"], "needsLocalConfirmation")
            self.assertEqual(
                self.command("resume").exception(timeout=2).code, "LOCAL_CONFIRMATION_REQUIRED"
            )
            self.agent.resume.assert_not_called()
            plan = self.prepare()
            self.assertEqual(plan["pointerToRestore"], status["pauseSnapshot"]["pointer"])
            self.assertEqual(plan["restoreTargetToken"], params["targetToken"])
            self.runtime.start()
            response = self.case.success("run.resume", self.confirmed(plan))
            self.assertEqual(response["state"], "running")
            self.assertEqual(
                self.agent.register_resume_confirmation.call_args.kwargs["pointer_to_restore"],
                plan["pointerToRestore"],
            )
        else:
            self.assertEqual(self.state()["resume"]["availability"], "ready")
            self.assertEqual(self.command("resume").result(timeout=2)["state"], "running")
            self.agent.register_resume_confirmation.assert_not_called()
        self.agent.resume.assert_called_once()

    def test_click_before_positioning_needs_no_pointer_restore(self):
        self.click_pause(0, needs_pointer=False)

    def test_click_after_positioning_restores_the_confirmed_point(self):
        self.click_pause(1, needs_pointer=True)

    def test_pause_between_clicks_restores_the_confirmed_point(self):
        self.use_lease_clock()
        self.click_pause(3, needs_pointer=True)

    def test_completed_click_has_no_pending_pointer_operation(self):
        self.click_pause(5, needs_pointer=False)

    def test_text_wait_cursor_without_held_inputs_resumes_directly(self):
        cursor = self.submit_running(relative=False)
        status = pause_status(held=[], cursor=cursor, token="test-only-target")
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = status
        self.agent.lease_status.return_value = status
        self.version = self.command("pause").result(timeout=2)["controlVersion"]
        self.assertEqual(self.state()["resume"]["availability"], "ready")
        self.assertEqual(self.command("resume").result(timeout=2)["state"], "running")
        self.assertNotIn("confirmationGrant", self.agent.resume.call_args.args[0])

    def test_changed_cursor_cannot_be_attached_to_the_run(self):
        cursor = self.submit_running(relative=False)
        cursor["payloadHash"] = "c" * 64
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = pause_status(
            held=[], cursor=cursor, token="test-only-target"
        )
        error = self.command("pause").exception(timeout=2)
        self.assertEqual(error.code, "EFFECT_UNCERTAIN")
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "stopping")
        self.agent.resume.assert_not_called()

    def test_authorized_stop_preempts_the_pending_resume_and_release_wins(self):
        self.hold(held=[], target=None)
        self.runtime.start()
        entered, proceed = threading.Event(), threading.Event()

        def blocked(params):
            entered.set()
            self.assertTrue(proceed.wait(8))
            return self.agent._resume(params)

        self.agent.resume.side_effect = blocked
        with ThreadPoolExecutor(max_workers=2) as pool:
            resume = pool.submit(self.case.request, "run.resume", self.args())
            try:
                self.assertTrue(entered.wait(5))
                stop = pool.submit(self.case.success, "run.stop", self.args())
                self.assertEqual(stop.result(timeout=3)["state"], "stopping")
            finally:
                proceed.set()
            self.assertFalse(resume.result(timeout=4)["ok"])
        self.assertEqual(self.state()["state"], "stopping")
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "cancelled")

    def test_duplicate_commands_wait_without_occupying_database_or_step_lock(self):
        self.runtime.start()
        entered, proceed = threading.Event(), threading.Event()

        def blocked(args):
            entered.set()
            self.assertTrue(proceed.wait(8))
            return self.agent._pause(args)

        self.agent.pause.side_effect = blocked
        with ThreadPoolExecutor(max_workers=3) as pool:

            def pause():
                return self.case.success("run.pause", self.args(), request_id="once")

            first = pool.submit(pause)
            try:
                self.assertTrue(entered.wait(5))
                repeat = pool.submit(pause)
                self.assertEqual(pool.submit(self.state).result(timeout=3)["state"], "running")
                with self.runtime.effect_update():
                    self.assertNotIn(self.run_id, self.runtime._input_permits)
            finally:
                proceed.set()
            self.assertEqual(first.result(timeout=4), repeat.result(timeout=4))
        self.agent.pause.assert_called_once()
        self.assertEqual(self.state()["state"], "paused")

    def test_late_heartbeat_cannot_overwrite_an_ordinary_stop(self):
        def stop(params):
            result = self.agent._renew(params)
            self.assertEqual(self.command("stop").result(timeout=2)["state"], "stopping")
            return result

        self.agent.renew.side_effect = stop
        self.controls.heartbeat()
        self.assertEqual(self.runtime._cleanup_goals.get(self.run_id), "cancelled")
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "cancelled")

    def test_heartbeat_during_terminal_commit_does_not_preempt_it(self):
        original = self.runtime.store.commit

        def stop(*a, **kw):
            self.controls.heartbeat()
            self.assertIsNone(self.runtime.emergency_for(self.run_id))
            return original(*a, **kw)

        with patch.object(self.runtime.store, "commit", stop):
            self.assertEqual(self.command("stop").result(timeout=2)["state"], "stopping")
        self.assertEqual(self.runtime._cleanup_goals.get(self.run_id), "cancelled")

    def test_stop_before_resume_write_does_not_restore_held_input(self):
        self.hold()
        params = self.confirmed(self.prepare())
        self.runtime.start()
        exchange = self.agent._exchange_frame

        def intercept(key, request, **kwargs):
            if request["method"] == "lease.resume":
                self.assertEqual(self.wire("stop")["state"], "stopping")
            return exchange(key, request, **kwargs)

        with patch.object(self.agent, "_exchange_frame", intercept):
            reply = self.case.request("run.resume", params)
        self.assertFalse(reply["ok"])
        self.agent.resume.assert_not_called()
        self.assertEqual(self.state()["state"], "stopping")

    def test_emergency_before_resume_write_cannot_publish_a_running_state(self):
        self.hold(held=[], target=None)
        exchange = self.agent._exchange_frame

        def intercept(key, request, **kwargs):
            if request["method"] == "lease.resume":
                self.agent.emergency_status.return_value = LOCKED
                self.monitor.observe(self.agent, self.agent.epoch, self.agent.session, LOCKED)
            return exchange(key, request, **kwargs)

        with patch.object(self.agent, "_exchange_frame", intercept):
            self.assertIsNotNone(self.command("resume").exception(timeout=2))
        self.agent.resume.assert_not_called()
        self.agent.lease_status.return_value = RELEASED
        self.monitor._poll()
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "cancelled")

    def test_failed_pause_commit_must_not_leave_lease_ready_for_new_input(self):
        original = self.runtime.store.commit

        def fail(*args, **kw):
            if kw.get("pause") is not None:
                raise sqlite3.OperationalError("synthetic full disk")
            return original(*args, **kw)

        with patch.object(self.runtime.store, "commit", fail):
            self.assertIsInstance(
                self.command("pause").exception(timeout=2), sqlite3.OperationalError
            )
        with self.assertRaises(DeskWeaveError):
            self.runtime.input_permit(self.run_id)
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "stopping")

    def test_original_managed_lease_cannot_resume_through_the_raw_method(self):
        point = self.hold()
        with self.assertRaises(DeskWeaveError) as caught:
            self.agent.lease_resume("lease", 11, point["pauseId"], "other", "b" * 64)
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
        self.agent.resume.assert_not_called()

    def test_lost_interactive_client_pauses_at_native_boundary(self):
        self.engine.runs._known[self.run_id].detached = False
        self.engine.client_exited("runner")
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "paused")
        self.agent.pause.assert_called_once()
        self.assertEqual(self.state()["resume"]["availability"], "ready")

    def test_paused_run_cannot_acquire_a_replacement_lease(self):
        self.hold()
        with self.assertRaises(DeskWeaveError) as changed:
            self.agent.lease_acquire(self.run_id, ["target"])
        self.assertEqual(changed.exception.code, "RESOURCE_DENIED")
        self.agent.acquire.assert_called_once()
        self.assertEqual(self.state()["state"], "paused")

    def test_authorized_stop_already_queued_wins_before_native_reply_commit(self):
        self.hold(held=[], target=None)
        queued = []

        def resume(params):
            reply = self.agent._resume(params)
            queued.append(
                self.runtime.control(
                    self.run_id,
                    "stop",
                    self.version,
                    access=self.engine.run_access(self.case.editor),
                )
            )
            return reply

        self.agent.resume.side_effect = resume
        self.assertIsNotNone(self.command("resume").exception(timeout=2))
        self.assertEqual(queued[0].result(timeout=2)["state"], "stopping")
        self.assertEqual(self.state()["state"], "stopping")
        self.agent.resume.assert_called_once()

    def test_stop_queued_during_pause_also_precedes_transition(self):
        queued = []

        def pause(params):
            reply = self.agent._pause(params)
            queued.append(
                self.runtime.control(
                    self.run_id,
                    "stop",
                    self.version,
                    access=self.engine.run_access(self.case.editor),
                )
            )
            return reply

        self.agent.pause.side_effect = pause
        self.assertIsNotNone(self.command("pause").exception(timeout=2))
        self.assertEqual(queued[0].result(timeout=2)["state"], "stopping")
        self.assertEqual(self.state()["state"], "stopping")
        with self.case.workspace.transaction() as db:
            self.assertFalse(db.execute("SELECT 1 FROM pause_record").fetchone())

    def test_stale_stop_queued_during_resume_does_not_cancel_the_reply(self):
        self.hold(held=[], target=None)
        queued = []

        def resume(params):
            queued.append(
                self.runtime.control(
                    self.run_id,
                    "stop",
                    self.version - 1,
                    access=self.engine.run_access(self.case.editor),
                )
            )
            return self.agent._resume(params)

        self.agent.resume.side_effect = resume
        self.assertEqual(self.command("resume").result(timeout=2)["state"], "running")
        self.assertEqual(queued[0].exception(timeout=2).code, "REVISION_CONFLICT")
        self.assertEqual(self.state()["state"], "running")

    def check_waiting_segment(self, *, revoke):
        self.engine.runs._known[self.run_id].detached = False
        blocked = threading.Event()
        mark = self.monitor.mark_segment
        original = self.agent._exchange_frame
        writes = []

        def observed(*args):
            blocked.set()
            self.assertTrue(release.wait(5))
            mark(*args)

        def exchange(key, request, **options):
            if request["method"] != "segment.submit":
                return original(key, request, **options)
            guarded = options["guarded_write"]
            guarded.before_write()
            guarded.submitted = True
            writes.append(request["method"])
            return {
                "protocolVersion": "1.0",
                "kind": "response",
                "replyTo": key,
                "ok": True,
                "result": effects.receipt("running"),
            }

        release = threading.Event()
        with (
            patch.object(self.monitor, "mark_segment", observed),
            patch.object(self.agent, "_exchange_frame", exchange),
            ThreadPoolExecutor(1) as pool,
        ):
            pending = pool.submit(self.agent.call, "segment.submit", effects.params())
            try:
                self.assertTrue(blocked.wait(5))
                if revoke:
                    self.engine.runs.revoke_client("runner")
                else:
                    self.engine.client_exited("runner")
            finally:
                release.set()
            error = pending.exception(timeout=3)
        self.assertEqual(writes, [])
        self.assertIsInstance(error, DeskWeaveError)
        self.assertIn(error.code, {"ACCESS_DENIED", "RESOURCE_DENIED"})
        with self.case.workspace.transaction() as db:
            self.assertEqual(
                db.execute("SELECT state FROM effect_intent").fetchone()[0], "not_sent"
            )
        self.assertEqual(self.monitor._inputs[self.run_id].segments, {})

    def test_client_exit_while_marking_a_segment_fences_the_write(self):
        self.check_waiting_segment(revoke=False)

    def test_revocation_while_marking_a_segment_fences_the_write(self):
        self.check_waiting_segment(revoke=True)

    def test_client_exit_fences_delayed_writes_during_pause_validation(self):
        self.engine.runs._known[self.run_id].detached = False
        waiting, start = threading.Event(), threading.Event()
        fenced = threading.Event()
        exchange = self.agent._exchange_frame
        lifecycle = self.engine.runs.lifecycle
        read = lifecycle.read

        def delayed(key, request, **options):
            if request["method"] == "segment.submit":
                waiting.set()
                self.assertTrue(start.wait(5))
                try:
                    options["guarded_write"].before_write()
                except DeskWeaveError:
                    fenced.set()
                    raise
                self.fail("客户端退出后仍获准派发输入段")
            return exchange(key, request, **options)

        with patch.object(self.agent, "_exchange_frame", delayed), ThreadPoolExecutor(1) as pool:
            segment = pool.submit(self.agent.call, "segment.submit", effects.params())
            try:
                self.assertTrue(waiting.wait(5))
                self.engine.client_exited("runner")

                def validate(run_id):
                    if lookup.call_count == 2:
                        self.assertIn(run_id, self.runtime._signals)
                        start.set()
                        self.assertTrue(fenced.wait(3))
                    return read(run_id)

                with patch.object(lifecycle, "read", side_effect=validate) as lookup:
                    self.runtime.pump()
                    self.assertGreaterEqual(lookup.call_count, 2)
            finally:
                start.set()
            with self.assertRaises(DeskWeaveError):
                segment.result(timeout=3)
        self.assertEqual(self.state()["state"], "paused")
        self.agent.pause.assert_called_once()

    def test_pause_reply_on_active_deadline_stops_without_restoring(self):
        self.runtime._active[self.run_id].plan["limits"]["activeMs"] = 100

        def pause(params):
            self.case.elapsed[0] = 0.1
            return self.agent._pause(params)

        self.agent.pause.side_effect = pause
        self.assertEqual(self.command("pause").exception(timeout=2).code, "LIMIT_EXCEEDED")
        self.assertEqual(self.state()["state"], "stopping")
        self.assertEqual(self.runtime._cleanup_goals.get(self.run_id), "failed")
        self.agent.resume.assert_not_called()

    def test_active_budget_rechecked_before_resuming_original_input(self):
        self.hold()
        params = self.confirmed(self.prepare())
        self.runtime.start()
        original = self.agent._exchange_frame

        def intercept(key, request, **options):
            if request["method"] == "lease.resume":
                run = self.runtime._active[self.run_id]
                run.started = run.paused_at - run.plan["limits"]["activeMs"] / 1000
            return original(key, request, **options)

        with patch.object(self.agent, "_exchange_frame", intercept):
            self.denied("run.resume", params, "LIMIT_EXCEEDED")
        self.agent.resume.assert_not_called()
        self.assertEqual(self.state()["state"], "stopping")

    def test_resume_charges_only_time_after_native_continuation_starts(self):
        self.hold(held=[], target=None)
        self.case.elapsed[0] += 30

        def resume(params):
            self.case.elapsed[0] += 0.05
            return self.agent._resume(params)

        self.agent.resume.side_effect = resume
        self.assertEqual(self.command("resume").result(timeout=2)["state"], "running")
        self.assertAlmostEqual(self.runtime._active[self.run_id].active(self.case.elapsed[0]), 0.05)

    def test_native_resume_honors_extended_request_deadline(self):
        self.hold(held=[], target=None)
        self.runtime.start()
        original = self.agent._exchange_frame
        requested = []

        def measure(key, request, **options):
            if request["method"] == "lease.resume":
                requested.append(request["deadlineMs"])
            return original(key, request, **options)

        with patch.object(self.agent, "_exchange_frame", measure):
            self.case.success("run.resume", self.args(), deadline_ms=30000)
        self.assertEqual(len(requested), 1)
        self.assertLessEqual(requested[0], 30000)
        self.assertGreater(requested[0], 20000)

    def test_confirmed_release_between_pause_commit_and_publication_cancels_run(self):
        original = self.runtime._publish

        def release(change, **kwargs):
            if change.run.state == "paused":
                self.assertEqual(self.case.history(self.run_id)["state"], "paused")
                self.agent.lease_release("lease", 11)
                self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
                self.monitor._poll()
            original(change, **kwargs)

        with patch.object(self.runtime, "_publish", release):
            self.command("pause").result(timeout=2)
        self.runtime.pump()
        self.case.outcome(self.run_id, "cancelled", RELEASED["cleanup"])
        self.agent.resume.assert_not_called()

    def test_release_confirmed_before_disconnect_keeps_exact_cleanup(self):
        self.hold()
        original = self.monitor._save_outcome

        def lose(*args, **kwargs):
            original(*args, **kwargs)
            self.agent.session = "closed"

        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.agent.lease_release("lease", 11)
        with patch.object(self.monitor, "_save_outcome", lose):
            self.monitor._poll()
        self.runtime.pump()
        self.case.outcome(self.run_id, "cancelled", RELEASED["cleanup"])
        self.agent.resume.assert_not_called()

    def test_stale_discard_cannot_undo_expiry_sweep(self):
        self.hold()
        now = [1_800_000_000.0]
        self.controls.plans.clock = lambda: now[0]
        plan = self.prepare()
        now[0] += 4
        self.denied(
            "run.resume.discard",
            self.args(self.version - 1, planId=plan["planId"]),
            "REVISION_CONFLICT",
        )
        result = self.wire("resume.discard", planId=plan["planId"])
        self.assertEqual((result["discarded"], result["state"]), (False, "expired"))
        self.assertNotIn(plan["planId"], self.controls.plans._pending)

    def test_agent_connection_failures_are_not_storage_errors(self):
        self.hold()
        for call in (self.agent.renew, self.agent.lease_status):
            original = call.side_effect
            try:
                for error in (
                    OSError(),
                    ExceptionGroup("closed", [OSError()]),
                    DeskWeaveError("TRANSPORT_CLOSED", "closed"),
                ):
                    with self.subTest(error=type(error).__name__):
                        call.side_effect = error
                        self.denied("run.resume.prepare", self.args(), "SESSION_UNAVAILABLE")
            finally:
                call.side_effect = original
        plan = self.prepare()
        self.agent.register_resume_confirmation.side_effect = OSError()
        with self.assertRaises(DeskWeaveError) as caught:
            self.confirmed(plan)
        self.assertEqual(caught.exception.code, "SESSION_UNAVAILABLE")

    def _timing_pause(self):
        cursor = self.submit_running(relative=False)

        def status(at, identity):
            point = pause_status(
                cursor={**cursor, "nextEventIndex": at, "activeElapsedUs": at * 2000},
                token=self.window_target or "test-only-target",
                identity=identity,
            )
            return {**point, "reason": "INPUT_TIMING_OVERRUN"}

        self.agent.lease_status.return_value = status(3, "previous")
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = self.agent.lease_status.return_value
        self.controls.heartbeat()
        self.runtime.pump()
        snap = self.state()
        self.assertEqual(snap["state"], "paused")
        self.assertEqual(snap["resume"]["reason"], "INPUT_TIMING_OVERRUN")
        self.version = snap["controlVersion"]
        return status

    def test_resuming_into_a_new_pause_keeps_only_the_advanced_checkpoint(self):
        self.use_lease_clock()
        status = self._timing_pause()
        prior = self.prepare()

        def paused_again(args):
            next_status = {**status(5, "next"), "lastResumeAttemptId": args["resumeAttemptId"]}
            self.agent.lease_status.return_value = next_status
            return next_status

        self.agent.resume.side_effect = paused_again
        self.runtime.start()
        args = self.args()
        reply = self.case.success("run.resume", args, request_id="advance")
        self.assertEqual(self.case.success("run.resume", args, request_id="advance"), reply)
        self.agent.resume.assert_called_once()
        self.assertEqual(reply["state"], "paused")
        self.assertEqual(reply["controlVersion"], self.version + 1)
        self.assertEqual(self.state()["resume"]["reason"], "INPUT_TIMING_OVERRUN")
        self.assertEqual(self.state()["resume"]["pauseId"], "next")
        self.assertEqual(
            self.controls.point(self.run_id, self.version + 1).snapshot["cursor"]["nextEventIndex"],
            5,
        )
        with self.case.workspace.transaction() as db:
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute(
                        "SELECT pause_id,ended_by FROM pause_record ORDER BY control_version"
                    )
                ],
                [("previous", "running"), ("next", None)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT state FROM resume_plan WHERE id=?", (prior["planId"],)
                ).fetchone()[0],
                "cancelled",
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM effect_intent").fetchone()[0], 1)
        self.version += 1
        self.assertEqual(self.prepare()["pauseId"], "next")
        self.agent.resume.side_effect = self.agent._resume
        self.assertEqual(self.wire("resume")["state"], "running")
        self.assertEqual(self.agent.resume.call_count, 2)
        self.agent.acquire.assert_called_once()

    def test_resuming_to_a_rewound_cursor_does_not_publish_the_pause(self):
        status = self._timing_pause()
        self.agent.resume.side_effect = lambda args: {
            **status(2, "new"),
            "lastResumeAttemptId": args["resumeAttemptId"],
        }
        self.assertEqual(self.command("resume").exception(timeout=2).code, "EFFECT_UNCERTAIN")
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "stopping")
        self.agent.resume.assert_called_once()

    def test_late_plan_observation_does_not_stop_a_concurrent_resume(self):
        self.hold(held=[], target=None)
        blocked, resumed = threading.Event(), threading.Event()
        status = self.controls.status

        def read(*args):
            if not blocked.is_set():
                blocked.set()
                self.assertTrue(resumed.wait(6))
            return status(*args)

        def reply(args):
            result = self.agent._resume(args)
            resumed.set()
            prepared = plan.result(timeout=5)
            self.assertFalse(prepared["ok"])
            self.assertEqual(prepared["error"]["code"], "REVISION_CONFLICT")
            self.assertNotIn(self.run_id, self.runtime._signals)
            return result

        self.agent.resume.side_effect = reply
        with patch.object(self.controls, "status", read), ThreadPoolExecutor(1) as worker:
            plan = worker.submit(self.case.request, "run.resume.prepare", self.args())
            try:
                self.assertTrue(blocked.wait(3))
                self.assertEqual(self.command("resume").result(timeout=3)["state"], "running")
            finally:
                resumed.set()
        self.runtime.pump()
        self.assertEqual(self.state()["state"], "running")
        self.agent.resume.assert_called_once()

    def test_revoked_run_owner_blocks_preparation_before_contacting_agent(self):
        self.hold()
        entry = self.monitor._inputs[self.run_id]
        with patch.object(
            entry.registration,
            "revalidate",
            side_effect=DeskWeaveError("ACCESS_DENIED", "运行授权已撤销。"),
        ):
            self.denied("run.resume.prepare", self.args(), "ACCESS_DENIED")
        self.agent.renew.assert_not_called()
        self.agent.register_resume_confirmation.assert_not_called()

    def _fail_result_read(self, action):
        original = self.runtime.store.snapshot
        version = self.version

        def read(run_id):
            if self.case.history(run_id)["control_version"] == version + 1:
                raise sqlite3.OperationalError("synthetic failure fetching the committed snapshot")
            return original(run_id)

        with patch.object(self.runtime.store, "snapshot", read):
            self.assertIsInstance(
                self.command(action).exception(timeout=3), sqlite3.OperationalError
            )
        self.assertNotIn(self.run_id, self.runtime._signals)
        self.runtime.pump()
        snapshot = self.state()
        self.assertEqual(snapshot["controlVersion"], version + 1)
        self.version += 1
        return snapshot

    def test_optional_snapshot_failure_does_not_undo_a_committed_checkpoint(self):
        paused = self._fail_result_read("pause")
        self.assertEqual((paused["state"], paused["resume"]["availability"]), ("paused", "ready"))
        active = self._fail_result_read("resume")
        self.assertEqual(
            (active["state"], active["resume"]["availability"]), ("running", "notPaused")
        )
        self.agent.pause.assert_called_once()
        self.agent.resume.assert_called_once()
        self.assertEqual(self.command("stop").result(timeout=2)["state"], "stopping")

    def test_wire_control_returns_committed_result_without_reading_a_new_snapshot(self):
        self.use_lease_clock()
        self.runtime.start()
        with patch.object(
            self.runtime.store, "snapshot", side_effect=sqlite3.OperationalError("read")
        ):
            for action, state in (("pause", "paused"), ("resume", "running")):
                result = self.case.success("run." + action, self.args(), request_id=action)
                self.assertEqual(
                    (result["state"], result["controlVersion"]), (state, self.version + 1)
                )
                self.assertEqual(
                    self.case.success("request.status", {"requestId": action})["result"], result
                )
                self.version += 1
        self.assertEqual(self.state()["state"], "running")
        self.agent.pause.assert_called_once()
        self.agent.resume.assert_called_once()
