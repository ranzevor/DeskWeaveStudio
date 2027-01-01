from __future__ import annotations

import json
import math
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deskweave.engine import lease_control, run_resume
from deskweave.errors import DeskWeaveError
from deskweave.transport.native import _common as native
from tests.engine import test_lease_control


class ResumeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.lease = test_lease_control.RunLeaseControlTests()
        self.addCleanup(self.cleanup_lease)
        window_checks = {
            "test_waiting_for_the_other_reply_does_not_charge_a_verified_pause",
            "test_expired_pause_reply_does_not_freeze_active_time_or_repeat_input",
        }
        self.lease.setUp(independent_window=self._testMethodName in window_checks)
        self.addCleanup(self.lease.tearDown)
        self.case = self.lease.case
        self.agent = self.lease.agent
        self.runtime = self.lease.runtime
        self.run_id = self.lease.run_id
        self.point = self.lease._timing_pause()
        self.agent.pause.reset_mock()
        self.args = self.lease.args()

    def cleanup_lease(self):
        self.assertTrue(self.lease.doCleanups())
        if hasattr(self, "case"):
            self.assertFalse(Path(self.case.temporary.name).exists())

    def assert_advanced(self):
        snapshot = self.lease.state()
        version = self.lease.version + 1
        self.assertEqual((snapshot["state"], snapshot["controlVersion"]), ("paused", version))
        self.assertEqual(snapshot["resume"]["pauseId"], "advanced")
        checkpoint = self.lease.controls.point(self.run_id, version).snapshot
        self.assertEqual(checkpoint["cursor"], self.point(5, "advanced")["pauseSnapshot"]["cursor"])
        with self.case.workspace.transaction() as db:
            rows = db.execute(
                "SELECT pause_id,ended_by FROM pause_record "
                "WHERE run_id=? ORDER BY control_version",
                (self.run_id,),
            )
            self.assertEqual(
                [tuple(row) for row in rows], [("previous", "running"), ("advanced", None)]
            )
            self.assertEqual(db.execute("SELECT count(*) FROM effect_intent").fetchone()[0], 1)
        self.agent.acquire.assert_called_once()
        self.agent.resume.assert_called_once()

    def enqueue_repeat(self, pool, args):
        queued = threading.Event()
        control = self.runtime.control

        def enqueue(*positional, **options):
            result = control(*positional, **options)
            queued.set()
            return result

        with patch.object(self.runtime, "control", enqueue):
            repeated = pool.submit(self.case.request, "run.pause", args, request_id="hold")
            self.assertTrue(queued.wait(5))
        return repeated

    def interrupt_resume(self, first_reply):
        active, observed, interrupted = threading.Event(), threading.Event(), threading.Event()
        release = {name: threading.Event() for name in ("pause", "resume")}
        received = {name: threading.Event() for name in ("pause", "resume")}
        finish = self.runtime._finish_control
        previous = self.agent.lease_status.return_value
        stale_status = first_reply == "resume"

        def resume(params):
            self.agent._resume(params)
            active.set()
            self.assertTrue(release["resume"].wait(15))
            return self.agent.lease_status.return_value

        def status(*_args, **_options):
            nonlocal stale_status
            reply = self.agent.lease_status.return_value
            if active.is_set() and reply["state"] == "active":
                if stale_status:
                    # Admission can trail the first poll. The old pause is not a new boundary.
                    stale_status = False
                    return previous
                attempt = self.agent.resume.call_args.args[0]["resumeAttemptId"]
                self.assertEqual(reply["lastResumeAttemptId"], attempt)
                observed.set()
            return reply

        def pause(params):
            self.assertTrue(observed.is_set())
            self.assertEqual((params["leaseId"], params["generation"]), ("lease", 11))
            reply = {
                **self.point(5, "advanced"),
                "lastResumeAttemptId": self.agent.lease_status.return_value["lastResumeAttemptId"],
            }
            self.agent.lease_status.return_value = reply
            interrupted.set()
            self.assertTrue(release["pause"].wait(15))
            return reply

        def received_reply(item, change, problem):
            finish(item, change, problem)
            received[change.command].set()

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = pause
        self.agent.lease_status.side_effect = status
        self.runtime.start()
        with (
            patch.object(self.runtime, "_finish_control", received_reply),
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            continuing = pool.submit(self.case.request, "run.resume", self.args, request_id="go")
            try:
                self.assertTrue(active.wait(5))
                version = self.lease.state()["controlVersion"]
                self.assertEqual(version, self.lease.version)
                args = self.lease.args(version)
                pausing = pool.submit(self.case.request, "run.pause", args, request_id="hold")
                self.assertTrue(interrupted.wait(5))
                if first_reply == "stop":
                    stopped = pool.submit(self.case.success, "run.stop", args).result(timeout=4)
                    self.assertEqual(stopped["state"], "stopping")
                else:
                    repeated = self.enqueue_repeat(pool, args)
                    release[first_reply].set()
                    self.assertTrue(received[first_reply].wait(5))
                    self.assertFalse(continuing.done())
                    self.assertFalse(pausing.done())
                    self.assertFalse(repeated.done())
                    self.assertEqual(self.lease.state()["controlVersion"], version)
                    for key in ("go", "hold"):
                        receipt = self.case.success("request.status", {"requestId": key})
                        self.assertEqual((receipt["state"], receipt["result"]), ("uncertain", None))
            finally:
                release["resume"].set()
                release["pause"].set()
            resumed = continuing.result(timeout=5)
            paused = pausing.result(timeout=5)
        self.agent.pause.assert_called_once()
        self.agent.resume.assert_called_once()
        if first_reply == "stop":
            self.assertFalse(resumed["ok"])
            self.assertFalse(paused["ok"])
            self.assertEqual(self.lease.state()["state"], "stopping")
            with self.case.workspace.transaction() as db:
                self.assertIsNone(
                    db.execute("SELECT 1 FROM pause_record WHERE pause_id='advanced'").fetchone()
                )
            return

        self.assertTrue(resumed["ok"], resumed)
        self.assertTrue(paused["ok"], paused)
        self.assertEqual(paused["result"], resumed["result"])
        self.assertEqual(repeated.result(timeout=5), paused)
        self.assertEqual(resumed["result"]["state"], "paused")
        self.assertEqual(resumed["result"]["controlVersion"], version + 1)
        for method, key in (("run.pause", "hold"), ("run.resume", "go")):
            replay = self.case.success(method, args, request_id=key)
            self.assertEqual(replay, paused["result"])
            receipt = self.case.success("request.status", {"requestId": key})
            self.assertEqual((receipt["state"], receipt["result"]), ("finished", replay))
        self.lease.denied("run.pause", args, "REVISION_CONFLICT", request_id="other")
        self.agent.pause.assert_called_once()
        self.assert_advanced()

    def test_pause_reply_first_waits_for_the_same_resume_attempt(self):
        self.interrupt_resume("pause")

    def test_resume_reply_first_waits_for_the_same_interrupting_pause(self):
        self.interrupt_resume("resume")

    def test_stop_preempts_both_outstanding_native_replies(self):
        self.interrupt_resume("stop")

    def test_stale_pause_cannot_interrupt_the_active_resume_attempt(self):
        active, release = threading.Event(), threading.Event()

        def resume(params):
            reply = self.agent._resume(params)
            active.set()
            self.assertTrue(release.wait(10))
            return reply

        self.agent.resume.side_effect = resume
        self.runtime.start()
        with ThreadPoolExecutor(max_workers=2) as pool:
            request = pool.submit(self.case.success, "run.resume", self.args)
            try:
                self.assertTrue(active.wait(5))
                stale = self.lease.args(self.lease.version - 1)
                rejected = pool.submit(self.case.request, "run.pause", stale).result(timeout=4)
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["error"]["code"], "REVISION_CONFLICT")
            finally:
                release.set()
            self.assertEqual(request.result(timeout=5)["state"], "running")
        self.assertEqual(self.lease.state()["state"], "running")
        self.agent.pause.assert_not_called()
        self.agent.resume.assert_called_once()

    def assert_active_ms(self, expected):
        with self.case.workspace.transaction() as db:
            stored = db.execute(
                "SELECT active_ms FROM execution_run WHERE run_id=?", (self.run_id,)
            ).fetchone()[0]
        self.assertAlmostEqual(stored, expected, delta=1)

    def resume_across_pause_deadline(self, *, stop=False, exhaust=False):
        run = self.runtime._active[self.run_id]
        if exhaust:
            run.plan["limits"]["activeMs"] = 100
        self.case.elapsed[0] = run.paused_at + 1799.95

        def resume(params):
            reply = self.agent._resume(params)
            # Ensure the synthetic clock crosses the budget even after float subtraction.
            self.case.elapsed[0] = math.nextafter(self.case.elapsed[0] + 0.1, math.inf)
            self.lease.controls.heartbeat()
            if stop:
                result = self.lease.command("stop").result(timeout=2)
                self.assertEqual(result["state"], "stopping")
            elif not exhaust:
                self.runtime.tick()
            return reply

        self.agent.resume.side_effect = resume
        return self.lease.command("resume")

    def test_old_pause_expiry_no_longer_applies_after_the_continuation_starts(self):
        result = self.resume_across_pause_deadline().result(timeout=2)
        self.assertEqual(result["state"], "running")
        self.assertEqual(self.lease.state()["state"], "running")
        self.assertNotIn(self.run_id, self.runtime._cleanup_goals)
        self.assert_active_ms(100)

    def test_a_preempting_stop_charges_the_unfinished_continuation(self):
        self.assertIsNotNone(self.resume_across_pause_deadline(stop=True).exception(timeout=2))
        self.assertEqual(self.lease.state()["state"], "stopping")
        self.assertEqual(self.runtime._cleanup_goals[self.run_id], "cancelled")
        self.assert_active_ms(100)

    def test_budget_exhaustion_persists_the_unfinished_continuation_time(self):
        error = self.resume_across_pause_deadline(exhaust=True).exception(timeout=2)
        self.assertEqual(error.code, "LIMIT_EXCEEDED")
        self.assertEqual(self.lease.state()["state"], "stopping")
        self.assertEqual(self.runtime._cleanup_goals[self.run_id], "failed")
        self.assert_active_ms(100)

    def test_expired_pause_cannot_begin_a_native_continuation(self):
        self.case.elapsed[0] = self.runtime._active[self.run_id].paused_at + 1800
        error = self.lease.command("resume").exception(timeout=2)
        self.assertEqual(error.code, "TIMEOUT")
        self.assertEqual(self.runtime._cleanup_goals[self.run_id], "cancelled")
        self.agent.resume.assert_not_called()
        self.assert_active_ms(0)

    def pending_release(self, *, lost_reply):
        observations = []

        def resume(params):
            pending = {
                **self.agent._resume(params),
                "state": "pausing",
                "reason": "INPUT_RELEASE_PENDING",
                "cleanup": "pending",
            }
            advanced = {
                **self.point(5, "advanced"),
                "lastResumeAttemptId": params["resumeAttemptId"],
            }

            def read(*_args, **_options):
                reply = pending if lost_reply and not observations else advanced
                observations.append(reply["state"])
                self.agent.lease_status.return_value = reply
                return reply

            self.agent.lease_status.side_effect = read
            if lost_reply:
                raise OSError("synthetic lost resume response")
            return pending

        self.agent.resume.side_effect = resume
        result = self.lease.command("resume").result(timeout=3)
        self.assertEqual(result["state"], "paused")
        self.assertEqual(observations, ["pausing", "paused"] if lost_reply else ["paused"])
        self.agent.pause.assert_not_called()
        self.assert_advanced()

    def test_resume_waits_for_pending_release_to_reach_a_new_checkpoint(self):
        self.pending_release(lost_reply=False)

    def test_lost_resume_reply_rechecks_pending_release_on_the_same_lease(self):
        self.pending_release(lost_reply=True)

    def advanced_reply(self):
        return {
            **self.point(5, "advanced"),
            "lastResumeAttemptId": self.agent.resume.call_args.args[0]["resumeAttemptId"],
        }

    def publish_pause(self, _params):
        reply = self.advanced_reply()
        self.agent.lease_status.return_value = reply
        return reply

    def assert_paired_receipts(self, responses, *, timed_out=None):
        expected = {
            "accepted": True,
            "runId": self.run_id,
            "state": "paused",
            "controlVersion": self.lease.version + 1,
        }
        self.runtime.start()
        for action, key in (("resume", "go"), ("pause", "hold")):
            response = responses[action]
            if action == timed_out:
                self.assertFalse(response["ok"])
                self.assertEqual(response["error"]["code"], "DEADLINE_EXCEEDED")
            else:
                self.assertTrue(response["ok"], response)
                self.assertEqual(response["result"], expected)
            status = self.case.success("request.status", {"requestId": key})
            self.assertEqual((status["state"], status["result"]), ("finished", expected))
            replay = self.case.success("run." + action, self.args, request_id=key)
            self.assertEqual(replay, expected)
        self.agent.pause.assert_called_once()
        self.assert_advanced()

    def interrupt_before_queue(self, command, *, stale=False, session=None):
        # Keep the wire request inside its workspace budget until the native
        # reply actually tries to reacquire that workspace. Neither side sleeps.
        started, admitted, checking = (threading.Event() for _ in range(3))
        control = self.runtime.control
        lock = self.case.workspace._mutex
        worker = None

        class Probe:
            def __getattr__(self, name):
                return getattr(lock, name)

            def __enter__(self):
                if threading.current_thread() is worker:
                    checking.set()
                return lock.__enter__()

            def __exit__(self, *exc):
                return lock.__exit__(*exc)

        def resume(params):
            nonlocal worker
            reply = self.agent._resume(params)
            started.set()
            self.assertTrue(admitted.wait(5))
            worker = threading.current_thread()
            return reply

        def submit(run, action, *args, **options):
            if action == command:
                admitted.set()
                self.assertTrue(checking.wait(5))
            return control(run, action, *args, **options)

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = self.publish_pause
        self.runtime.start()
        with (
            patch.object(self.case.workspace, "_mutex", Probe()),
            patch.object(self.runtime, "control", submit),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            continuing = pool.submit(self.case.request, "run.resume", self.args, request_id="go")
            self.assertTrue(started.wait(5))
            params = self.lease.args(self.lease.version - 1) if stale else self.args
            interrupt = pool.submit(
                self.case.request, "run." + command, params, request_id="hold", session=session
            )
            return {"resume": continuing.result(timeout=8), command: interrupt.result(timeout=8)}

    def test_stop_in_admission_precedes_the_resume_reply(self):
        results = self.interrupt_before_queue("stop")
        self.assertFalse(results["resume"]["ok"])
        self.assertTrue(results["stop"]["ok"], results["stop"])
        self.assertEqual(results["stop"]["result"]["state"], "stopping")
        self.assertEqual(self.lease.state()["state"], "stopping")
        self.agent.resume.assert_called_once()
        self.agent.pause.assert_not_called()

    def test_pause_in_admission_joins_the_resume_reply(self):
        self.assert_paired_receipts(self.interrupt_before_queue("pause"))

    def test_stale_stop_in_admission_cannot_preempt_the_resume_reply(self):
        results = self.interrupt_before_queue("stop", stale=True)
        self.assertEqual(results["stop"]["error"]["code"], "REVISION_CONFLICT")
        self.assertEqual(results["resume"]["result"]["state"], "running")
        self.assertEqual(self.lease.state()["state"], "running")
        self.agent.resume.assert_called_once()

    def test_stop_outside_workflow_scope_cannot_preempt_the_resume_reply(self):
        session = self.case.engine.open_session(
            "limited", {"run.control"}, workflow_ids={"unrelated"}
        )
        results = self.interrupt_before_queue("stop", session=session)
        self.assertEqual(results["stop"]["error"]["code"], "ACCESS_DENIED")
        self.assertEqual(results["resume"]["result"]["state"], "running")
        self.assertEqual(self.lease.state()["state"], "running")
        self.agent.resume.assert_called_once()

    def test_queued_pause_is_admitted_before_the_resume_reply_can_commit(self):
        queued = {action: threading.Event() for action in ("pause", "resume")}
        control = self.runtime.control
        pending = {}

        def submit(run, action, *args, **options):
            result = control(run, action, *args, **options)
            queued[action].set()
            return result

        def resume(params):
            active = self.agent._resume(params)
            pending["pause"] = pool.submit(
                self.case.request, "run.pause", self.args, request_id="hold"
            )
            self.assertTrue(queued["pause"].wait(5))
            return active

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = self.publish_pause
        with (
            ThreadPoolExecutor(max_workers=2) as pool,
            patch.object(self.runtime, "control", submit),
        ):
            pending["resume"] = pool.submit(
                self.case.request, "run.resume", self.args, request_id="go"
            )
            self.assertTrue(queued["resume"].wait(5))
            # No worker can dequeue the pause between its submission and the resume reply.
            self.assertTrue(self.runtime.tick())
            self.runtime.pump()
            responses = {name: request.result(timeout=5) for name, request in pending.items()}
        self.assert_paired_receipts(responses)

    def paired_requests(self, active, release, *, short=None):
        self.runtime.start()
        with ThreadPoolExecutor(max_workers=2) as pool:
            continuing = pool.submit(
                self.case.request,
                "run.resume",
                self.args,
                request_id="go",
                deadline_ms=500 if short == "resume" else 9000,
            )
            try:
                self.assertTrue(active.wait(5))
                pausing = pool.submit(
                    self.case.request,
                    "run.pause",
                    self.args,
                    request_id="hold",
                    deadline_ms=500 if short == "pause" else 9000,
                )
                pausing.add_done_callback(lambda _: release.set())
                return {"resume": continuing.result(timeout=7), "pause": pausing.result(timeout=7)}
            finally:
                release.set()

    def test_a_new_pause_can_interrupt_after_the_previous_pause_deadline(self):
        self.lease.controls.plans.clock = lambda: self.case.now[0]
        active, release = threading.Event(), threading.Event()
        previous = self.lease.controls.point(self.run_id, self.lease.version)
        elapsed = self.case.elapsed
        epoch = previous.deadline - 1800 - self.runtime._active[self.run_id].paused_at
        clock = SimpleNamespace(monotonic=lambda: epoch + elapsed[0])
        elapsed[0] = self.runtime._active[self.run_id].paused_at + 1799.95

        def resume(params):
            self.assertLess(clock.monotonic(), previous.deadline)
            self.agent._resume(params)
            elapsed[0] += 0.1
            self.assertGreater(clock.monotonic(), previous.deadline)
            active.set()
            self.assertTrue(release.wait(10))
            return self.agent.lease_status.return_value

        def pause(params):
            reply = self.publish_pause(params)
            release.set()
            return reply

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = pause
        with patch.object(lease_control, "time", clock), patch.object(run_resume, "time", clock):
            self.assert_paired_receipts(self.paired_requests(active, release))
            self.assert_active_ms(100)

    def test_old_status_delivered_after_resume_reply_requires_another_lookup(self):
        active, sampled, joined = threading.Event(), threading.Event(), threading.Event()
        previous = self.agent.lease_status.return_value
        observations = []
        finish = self.runtime._finish_control

        def resume(params):
            response = self.agent._resume(params)
            active.set()
            self.assertTrue(sampled.wait(5))
            return response

        def status(*_args, **_options):
            if active.is_set():
                if not sampled.is_set():
                    sampled.set()
                    self.assertTrue(joined.wait(5))
                    observations.append("previous")
                    return previous
                observations.append(self.agent.lease_status.return_value["state"])
            return self.agent.lease_status.return_value

        def receive(item, change, error):
            finish(item, change, error)
            if change.command == "resume":
                joined.set()

        def pause(params):
            self.assertEqual(observations[:2], ["previous", "active"])
            return self.publish_pause(params)

        self.agent.resume.side_effect = resume
        self.agent.lease_status.side_effect = status
        self.agent.pause.side_effect = pause
        with patch.object(self.runtime, "_finish_control", receive):
            self.assert_paired_receipts(self.paired_requests(active, sampled))

    def control_replies(self, *, short=None, conflict=False):
        active, release = threading.Event(), threading.Event()

        def resume(params):
            self.agent._resume(params)
            active.set()
            self.assertTrue(release.wait(10))
            if conflict:
                return {
                    **self.point(6, "conflict"),
                    "lastResumeAttemptId": params["resumeAttemptId"],
                }
            return self.agent.lease_status.return_value

        def pause(params):
            reply = self.publish_pause(params)
            if short:
                # Both native writes have occurred. Expire only the issuing caller's deadline.
                self.case.elapsed[0] += 1
            release.set()
            return reply

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = pause
        responses = self.paired_requests(active, release, short=short)
        self.runtime.pump()
        return responses

    def test_resume_confirms_the_new_pause_even_if_the_pause_request_expires(self):
        self.assert_paired_receipts(self.control_replies(short="pause"), timed_out="pause")

    def test_pause_confirms_the_new_point_even_if_the_resume_request_expires(self):
        self.assert_paired_receipts(self.control_replies(short="resume"), timed_out="resume")

    def assert_unconfirmed_pair(self, responses):
        for action, key in (("resume", "go"), ("pause", "hold")):
            self.assertFalse(responses[action]["ok"])
            status = self.case.success("request.status", {"requestId": key})
            self.assertEqual((status["state"], status["result"]), ("uncertain", None))
        self.assertEqual(self.lease.state()["state"], "stopping")
        self.agent.resume.assert_called_once()
        self.agent.pause.assert_called_once()

    def test_contradictory_progress_cannot_publish_a_successful_control(self):
        self.assert_unconfirmed_pair(self.control_replies(conflict=True))

    def test_lost_replies_without_a_status_witness_cannot_publish_a_pause(self):
        active, release = threading.Event(), threading.Event()

        def resume(params):
            self.agent._resume(params)
            active.set()
            self.assertTrue(release.wait(10))
            raise OSError("resume reply lost")

        def pause(_params):
            self.agent.lease_status.side_effect = OSError("status unavailable")
            release.set()
            raise OSError("pause reply lost")

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = pause
        try:
            responses = self.paired_requests(active, release)
        finally:
            self.agent.lease_status.side_effect = None
        self.runtime.pump()
        self.assert_unconfirmed_pair(responses)

    @contextmanager
    def nested_pause_reply_clock(self, offset):
        read_reply = self.agent._read_rpc_reply
        clock = native.time
        local = threading.local()

        def monotonic():
            return local.sample if hasattr(local, "sample") else clock.monotonic()

        with ExitStack() as scope:
            scope.enter_context(patch.object(native, "time", SimpleNamespace(monotonic=monotonic)))

            def observe(response, request_id, validator, budget, **options):
                change = budget.cancel
                if (
                    isinstance(change, lease_control.LeaseChange)
                    and change.command == "pause"
                    and change.join is not None
                    and response["ok"]
                ):
                    check_time = budget.check_time
                    sample = budget.deadline + offset

                    def check():
                        local.sample = sample
                        try:
                            return check_time()
                        finally:
                            del local.sample

                    scope.enter_context(patch.object(budget, "check_time", check))
                return read_reply(response, request_id, validator, budget, **options)

            scope.enter_context(patch.object(self.agent, "_read_rpc_reply", observe))
            yield

    def resume_with_pause_reply(self, offset, *, frozen_at):
        self.runtime._active[self.run_id].plan["limits"]["activeMs"] = 100
        pauses = []

        def resume(params):
            self.agent._resume(params)
            self.case.elapsed[0] = 0.05
            with self.nested_pause_reply_clock(offset):
                pauses.append(self.lease.command("pause"))
            self.agent.pause.assert_called_once()
            self.assertFalse(pauses[0].done())
            self.assertEqual(self.runtime._operating[self.run_id].frozen_at, frozen_at)
            self.case.elapsed[0] = 0.2
            self.runtime.tick()
            return self.agent.lease_status.return_value

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = self.publish_pause
        return self.lease.command("resume"), pauses

    def test_waiting_for_the_other_reply_does_not_charge_a_verified_pause(self):
        resume, pauses = self.resume_with_pause_reply(-0.001, frozen_at=0.05)
        result = resume.result(timeout=3)
        paused = pauses[0].result(timeout=3)
        for response in (result, paused):
            self.assertEqual(response["state"], "paused")
            self.assertEqual(response["controlVersion"], self.lease.version + 1)
        self.assertNotIn(self.run_id, self.runtime._cleanup_goals)
        self.assert_active_ms(50)
        self.assert_advanced()

    def test_expired_pause_reply_does_not_freeze_active_time_or_repeat_input(self):
        resume, pauses = self.resume_with_pause_reply(0.001, frozen_at=None)
        with self.assertRaises(DeskWeaveError) as changed:
            resume.result(timeout=3)
        self.assertEqual(changed.exception.code, "REVISION_CONFLICT")
        with self.assertRaises(DeskWeaveError) as expired:
            pauses[0].result(timeout=3)
        self.assertEqual(expired.exception.code, "DEADLINE_EXCEEDED")
        snapshot = self.lease.state()
        self.assertEqual((snapshot["state"], snapshot["cleanup"]), ("stopping", "pending"))
        self.assertEqual(self.runtime._cleanup_goals[self.run_id], "failed")
        self.agent.acquire.assert_called_once()
        self.agent.resume.assert_called_once()
        self.agent.send.assert_not_called()
        with self.case.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM effect_intent").fetchone()[0], 1)

    @staticmethod
    def native_error(code):
        return DeskWeaveError(
            code,
            "synthetic-native-message",
            retry="afterQuery",
            details={"targetToken": "synthetic-native-target"},
        )

    def assert_expired_control(self, action, key, args, response, *, uncertain=False):
        self.assertFalse(response["ok"], response)
        self.assertEqual(response["error"]["code"], "DEADLINE_EXCEEDED")
        status = self.case.success("request.status", {"requestId": key})
        replay = self.case.request("run." + action, args, request_id=key)
        getattr(self.agent, action).assert_called_once()
        self.assertFalse(replay["ok"], replay)
        with self.case.workspace.transaction() as db:
            row = db.execute(
                "SELECT result FROM command_receipt WHERE client_id=? AND request_id=?",
                ("owner", key),
            ).fetchone()
        self.assertIsNotNone(row)
        for private in ("synthetic-native-message", "synthetic-native-target"):
            self.assertNotIn(private, repr((response, status, replay, row[0])))
        if uncertain:
            self.assertEqual((status["state"], status["result"]), ("uncertain", None))
            self.assertEqual(replay["error"]["code"], "EFFECT_UNCERTAIN")
        else:
            refusal = {"accepted": False, "code": "TARGET_LOST", "retry": "afterQuery"}
            self.assertEqual((status["state"], status["result"]), ("finished", refusal))
            self.assertEqual(json.loads(row[0]), refusal)
            self.assertEqual(
                (replay["error"]["code"], replay["error"]["retry"]), ("TARGET_LOST", "afterQuery")
            )

    def expire_after_native_error(self, action, code):
        args = self.args
        if action == "pause":
            running = self.lease.command("resume").result(timeout=3)
            self.assertEqual(running["state"], "running")
            args = self.lease.args(running["controlVersion"])
        getattr(self.agent, action).side_effect = self.native_error(code)
        original = self.agent._run_lease_control
        observed = []

        def expire(method, params, budget, attempt):
            try:
                return original(method, params, budget, attempt)
            finally:
                observed.append((method, attempt.submitted, attempt.refusal))
                self.case.elapsed[0] += 5.1

        self.runtime.start()
        with patch.object(self.agent, "_run_lease_control", expire):
            response = self.case.request("run." + action, args, request_id="late", deadline_ms=5000)
        self.assertEqual(observed, [("lease." + action, True, code)])
        self.assert_expired_control(action, "late", args, response, uncertain=code != "TARGET_LOST")

    def test_expired_pause_retains_the_verified_native_refusal(self):
        self.expire_after_native_error("pause", "TARGET_LOST")

    def test_expired_resume_retains_the_verified_native_refusal(self):
        self.expire_after_native_error("resume", "TARGET_LOST")

    def test_expired_pause_with_an_unavailable_session_remains_uncertain(self):
        self.expire_after_native_error("pause", "SESSION_UNAVAILABLE")

    def test_expired_resume_with_uncertain_effect_is_not_a_refusal(self):
        self.expire_after_native_error("resume", "EFFECT_UNCERTAIN")

    def test_refused_pause_expires_while_waiting_for_the_successful_resume(self):
        active, release = threading.Event(), threading.Event()
        finish = self.runtime._finish_control
        observed = []

        def resume(params):
            running = self.agent._resume(params)
            active.set()
            self.assertTrue(release.wait(5))
            self.assertTrue(observed)
            self.case.elapsed[0] += 1
            return running

        def receive(item, change, problem):
            finish(item, change, problem)
            if change.command == "pause":
                observed.append((change.submitted, change.refusal, problem.code, problem.retry))
                release.set()

        self.agent.resume.side_effect = resume
        self.agent.pause.side_effect = self.native_error("TARGET_LOST")
        with patch.object(self.runtime, "_finish_control", receive):
            responses = self.paired_requests(active, release, short="pause")
        self.assertEqual(observed, [(True, "TARGET_LOST", "TARGET_LOST", "afterQuery")])
        self.agent.resume.assert_called_once()
        self.assertTrue(responses["resume"]["ok"], responses)
        running = responses["resume"]["result"]
        self.assertEqual(running["state"], "running")
        self.assertEqual(running["controlVersion"], self.lease.version + 1)
        status = self.case.success("request.status", {"requestId": "go"})
        self.assertEqual((status["state"], status["result"]), ("finished", running))
        self.assert_expired_control("pause", "hold", self.args, responses["pause"])
