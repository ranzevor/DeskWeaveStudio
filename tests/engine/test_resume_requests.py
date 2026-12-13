from __future__ import annotations

import sqlite3
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deskweave.adapters.run_commands import RunCommand
from deskweave.errors import DeskWeaveError
from tests.engine import test_lease_control
from tests.engine.test_run_emergency_monitor import pause_status
from tests.engine.test_service import workflow


class ResumeRequestTests(unittest.TestCase):
    def setUp(self):
        self.lease = test_lease_control.RunLeaseControlTests()
        self.addCleanup(self.cleanup_lease)
        self.lease.setUp()
        self.addCleanup(self.lease.tearDown)
        self.case = self.lease.case
        self.engine = self.lease.engine
        self.agent = self.lease.agent

    def cleanup_lease(self):
        self.assertTrue(self.lease.doCleanups())
        if hasattr(self, "case"):
            self.assertFalse(Path(self.case.temporary.name).exists())

    def status(self, key, **options):
        result = self.case.success("request.status", {"requestId": key}, **options)
        self.assertEqual(result["requestId"], key)
        self.assertIsNone(result["operationId"])
        return result["state"], result["result"]

    def prepare(self, key="prepare", **options):
        return self.case.success("run.resume.prepare", self.lease.args(), request_id=key, **options)

    def plans(self):
        with self.case.workspace.transaction() as db:
            return [tuple(row) for row in db.execute("SELECT id,state FROM resume_plan")]

    def test_prepare_replays_one_plan_and_status_in_the_original_session(self):
        point = self.lease.hold()
        plan = self.prepare()
        self.assertEqual(plan["heldInputs"], point["heldInputs"])
        self.assertEqual(self.prepare(), plan)
        self.assertEqual(self.status("prepare"), ("finished", plan))
        self.assertEqual(self.plans(), [(plan["planId"], "prepared")])
        self.agent.resume.assert_not_called()

    def test_discard_replays_the_original_result_and_invalidates_the_plan(self):
        self.lease.hold()
        plan = self.prepare()
        args = self.lease.args(planId=plan["planId"])
        discard = partial(self.case.success, "run.resume.discard", args)
        first = discard(request_id="discard")
        self.assertIs(first["discarded"], True)
        self.assertEqual(discard(request_id="discard"), first)
        self.assertEqual(self.status("discard"), ("finished", first))
        self.assertIs(discard(request_id="again")["discarded"], False)
        self.assertEqual(
            self.status("prepare"), ("finished", {"planId": plan["planId"], "state": "cancelled"})
        )
        self.lease.denied(
            "run.resume.prepare", self.lease.args(), "RESOURCE_DENIED", request_id="prepare"
        )
        self.assertEqual(self.plans(), [(plan["planId"], "cancelled")])

    def test_simultaneous_prepare_requests_share_one_result(self):
        self.lease.hold()
        start = threading.Barrier(2, timeout=5)

        def prepare():
            start.wait()
            return self.prepare()

        with ThreadPoolExecutor(max_workers=2) as workers:
            requests = [workers.submit(prepare) for _ in range(2)]
            first, second = (item.result(timeout=5) for item in requests)
        self.assertEqual(first, second)
        self.assertEqual(self.plans(), [(first["planId"], "prepared")])

    def test_another_session_cannot_discard_or_replay_the_original_cancellation(self):
        self.lease.hold()
        plan = self.prepare()
        args = self.lease.args(planId=plan["planId"])
        client = self.case.editor.client_id
        sessions = (
            (self.engine.open_session(client, {"run.control"}, local=True), "RESOURCE_DENIED"),
            (self.engine.open_session(client, {"run.control"}), "ACCESS_DENIED"),
        )
        for session, code in sessions:
            self.lease.denied("run.resume.discard", args, code, session=session)
        self.assertEqual(self.plans(), [(plan["planId"], "prepared")])
        result = self.case.success("run.resume.discard", args, request_id="discard")
        self.assertIs(result["discarded"], True)
        self.engine.close_session(self.case.editor.id)
        for session, code in sessions:
            self.lease.denied(
                "run.resume.discard", args, code, request_id="discard", session=session
            )
            self.lease.denied("request.status", {"requestId": "discard"}, code, session=session)

    def test_native_refusal_cannot_return_private_details_to_a_remote_client(self):
        self.lease.hold(held=[], target=None)
        remote = self.engine.open_session("remote", {"run.control"})
        self.agent.resume.side_effect = DeskWeaveError(
            "TARGET_LOST",
            "模拟目标 native-window 已变化。",
            retry="afterQuery",
            details={
                "targetToken": "native-target",
                "confirmationGrant": "native-grant",
                "heldInputs": [{"kind": "key", "key": "ShiftLeft"}],
                "cursor": {"remainingDelayUs": 500},
            },
        )
        self.lease.runtime.start()
        send = partial(
            self.case.request, "run.resume", self.lease.args(), request_id="native", session=remote
        )
        first = send()
        state, receipt = self.status("native", session=remote)
        replay = send()
        self.assertEqual(state, "finished")
        self.assertIs(receipt["accepted"], False)
        for response in (first, replay):
            self.assertFalse(response["ok"])
        for value in (first["error"], receipt, replay["error"]):
            self.assertEqual((value["code"], value["retry"]), ("TARGET_LOST", "afterQuery"))
            for private in (
                "native-window",
                "native-target",
                "native-grant",
                "ShiftLeft",
                "remainingDelayUs",
            ):
                self.assertNotIn(private, str(value))
        self.agent.resume.assert_called_once()

    def test_expired_request_cannot_recreate_a_plan_or_expose_held_inputs(self):
        self.lease.hold()
        now = [1_800_000_000.0]
        self.lease.controls.plans.clock = lambda: now[0]
        plan = self.prepare()
        now[0] += 61
        self.assertEqual(
            self.status("prepare"), ("finished", {"planId": plan["planId"], "state": "expired"})
        )
        self.lease.denied(
            "run.resume.prepare", self.lease.args(), "RESUME_PLAN_EXPIRED", request_id="prepare"
        )
        replacement = self.prepare("new-plan")
        self.assertNotEqual(replacement["planId"], plan["planId"])
        self.assertCountEqual(
            self.plans(), [(plan["planId"], "expired"), (replacement["planId"], "prepared")]
        )

    def paused_clock(self):
        now = [1_800_000_000.0]
        start = time.monotonic()
        clock = SimpleNamespace(monotonic=lambda: start)
        self.enterContext(patch("deskweave.engine.lease_control.time", clock))
        self.enterContext(patch("deskweave.engine.run_resume.time", clock))
        self.lease.controls.plans.clock = lambda: now[0]
        self.lease.hold()
        return now

    def assert_expired(self, plan):
        self.assertEqual(
            self.status("prepare"), ("finished", {"planId": plan["planId"], "state": "expired"})
        )
        self.lease.denied(
            "run.resume.prepare", self.lease.args(), "RESUME_PLAN_EXPIRED", request_id="prepare"
        )
        self.assertEqual(self.plans(), [(plan["planId"], "expired")])
        self.agent.resume.assert_not_called()

    def resume_error(self, params):
        pending = self.engine.run_api.control(
            self.case.editor, "run.resume", params, "go", None, lambda: None
        )
        self.assertTrue(self.lease.runtime.tick())
        self.assertEqual(pending.exception(timeout=2).code, "RESUME_PLAN_EXPIRED")

    def test_status_expiry_survives_wall_clock_rollback_and_blocks_a_registered_grant(self):
        now = self.paused_clock()
        plan = self.prepare()
        params = self.lease.confirmed(plan)
        now[0] += 4
        self.assertEqual(self.status("prepare")[1]["state"], "expired")
        now[0] -= 4
        self.assert_expired(plan)
        self.resume_error(params)
        self.agent.resume.assert_not_called()

    def test_expiry_observed_by_the_confirmation_cannot_be_reversed(self):
        now = self.paused_clock()
        plan = self.prepare()

        def review(_visible):
            now[0] += 4
            return True

        with self.assertRaises(DeskWeaveError) as rejected:
            self.engine.confirm_run_resume(self.case.editor, plan, review)
        self.assertEqual(rejected.exception.code, "RESUME_PLAN_EXPIRED")
        now[0] -= 4
        with self.assertRaises(DeskWeaveError) as retry:
            self.lease.confirmed(plan)
        self.assertEqual(retry.exception.code, "RESUME_PLAN_EXPIRED")
        self.agent.register_resume_confirmation.assert_not_called()
        self.assert_expired(plan)

    def test_stop_preserves_observed_expiry_without_an_intervening_status_query(self):
        now = self.paused_clock()
        first = self.prepare()
        now[0] += 1
        second = self.prepare("second")

        def review(_):
            now[0] += 1.25
            return True

        with self.assertRaises(DeskWeaveError) as rejected:
            self.engine.confirm_run_resume(self.case.editor, first, review)
        self.assertEqual(rejected.exception.code, "RESUME_PLAN_EXPIRED")
        now[0] -= 1.25
        with patch("deskweave.adapters.run_pauses.time", SimpleNamespace(time=lambda: now[0])):
            self.assertEqual(self.lease.command("stop").result(timeout=2)["state"], "stopping")
        self.assertCountEqual(
            self.plans(), [(first["planId"], "expired"), (second["planId"], "cancelled")]
        )
        self.assertEqual(self.status("prepare")[1]["state"], "expired")
        self.assertEqual(self.status("second")[1]["state"], "cancelled")
        self.agent.resume.assert_not_called()

    def test_rejected_prepare_replay_retains_expiry_after_transaction_rollback(self):
        now = self.paused_clock()
        plan = self.prepare()
        now[0] += 4
        self.lease.denied(
            "run.resume.prepare", self.lease.args(), "RESUME_PLAN_EXPIRED", request_id="prepare"
        )
        now[0] -= 4
        self.assert_expired(plan)

    def test_rejected_discard_rolls_back_the_expiry_write_but_not_its_observation(self):
        now = self.paused_clock()
        plan = self.prepare()
        now[0] += 4
        self.lease.denied(
            "run.resume.discard",
            self.lease.args(self.lease.version - 1, planId=plan["planId"]),
            "REVISION_CONFLICT",
        )
        self.assertEqual(self.plans(), [(plan["planId"], "prepared")])
        now[0] -= 4
        self.assert_expired(plan)

    def test_claim_expiry_rolls_back_the_reservation_without_restoring_the_grant(self):
        now = self.paused_clock()
        plan = self.prepare()
        params = self.lease.confirmed(plan)
        reserve = RunCommand.reserve

        def expire(receipt, db, attempt):
            reserve(receipt, db, attempt)
            now[0] += 4

        with patch.object(RunCommand, "reserve", expire):
            self.resume_error(params)
        self.assertEqual(self.plans(), [(plan["planId"], "expired")])
        now[0] -= 4
        self.assertEqual(self.status("go"), ("notReceived", None))
        self.resume_error(params)
        self.assert_expired(plan)

    def test_close_retries_persistent_cleanup_without_keeping_live_confirmations(self):
        now = self.paused_clock()
        first = self.prepare()
        self.lease.confirmed(first)
        now[0] += 1
        second = self.prepare("second")
        self.lease.confirmed(second)
        session = self.case.editor.id
        now[0] += 1.5
        with (
            patch(
                "deskweave.adapters.run_pauses.invalidate",
                side_effect=sqlite3.OperationalError("simulated storage failure"),
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.engine.close_session(session)
        self.assertIn(session, self.engine._closing_sessions)
        self.assertFalse(self.lease.controls.plans._pending)
        self.assertCountEqual(
            self.plans(), [(first["planId"], "prepared"), (second["planId"], "prepared")]
        )
        now[0] -= 1.5
        self.engine.close_session(session)
        self.assertNotIn(session, self.engine._closing_sessions)
        self.assertFalse(self.lease.controls.plans._closing)
        self.assertCountEqual(
            self.plans(), [(first["planId"], "expired"), (second["planId"], "cancelled")]
        )
        self.agent.resume.assert_not_called()

    def test_plan_keys_reject_another_version_method_or_discard_target(self):
        self.lease.hold()
        first = self.prepare()
        second = self.prepare("second")
        args = self.lease.args(planId=first["planId"])
        self.lease.denied(
            "run.resume.prepare",
            self.lease.args(version=self.lease.version + 1),
            "REQUEST_CONFLICT",
            request_id="prepare",
        )
        self.lease.denied("run.resume.discard", args, "REQUEST_CONFLICT", request_id="prepare")
        self.assertEqual(self.status("prepare"), ("finished", first))
        self.case.success("run.resume.discard", args, request_id="discard")
        self.lease.denied(
            "run.resume.discard",
            self.lease.args(planId=second["planId"]),
            "REQUEST_CONFLICT",
            request_id="discard",
        )
        self.lease.denied(
            "run.resume.prepare", self.lease.args(), "REQUEST_CONFLICT", request_id="discard"
        )
        self.assertEqual(self.status("second"), ("finished", second))
        self.assertCountEqual(
            self.plans(), [(first["planId"], "cancelled"), (second["planId"], "prepared")]
        )

    def test_plan_replay_requires_the_original_local_session_and_authorization(self):
        self.lease.hold()
        plan = self.prepare()
        client = self.case.editor.client_id
        for session, code in (
            (self.engine.open_session(client, {"run.control"}, local=True), "RESOURCE_DENIED"),
            (self.engine.open_session(client, {"run.control"}), "ACCESS_DENIED"),
            (self.engine.open_session(client, {"run.read"}, local=True), "ACCESS_DENIED"),
            (
                self.engine.open_session(
                    client, {"run.control"}, local=True, authorization_version=2
                ),
                "ACCESS_DENIED",
            ),
        ):
            for method, params, key in (
                ("run.resume.prepare", self.lease.args(), "prepare"),
                ("request.status", {"requestId": "prepare"}, "lookup"),
            ):
                with self.subTest(method=method, code=code):
                    response = self.case.request(method, params, session=session, request_id=key)
                    self.assertFalse(response["ok"])
                    self.assertEqual(response["error"]["code"], code)
                    for value in (plan["planId"], plan["restoreTargetToken"], "ShiftLeft"):
                        self.assertNotIn(value, str(response))
        self.assertEqual(self.plans(), [(plan["planId"], "prepared")])
        other = self.engine.open_session("other", {"run.control"}, local=True)
        self.assertEqual(self.status("prepare", session=other), ("notReceived", None))
        other_plan = self.prepare(session=other)
        self.assertNotEqual(other_plan["planId"], plan["planId"])
        self.assertEqual(self.status("prepare"), ("finished", plan))

    def test_native_cursor_target_keys_and_confirmation_are_not_stored_in_receipts(self):
        cursor = self.lease.submit_running(relative=True)
        status = pause_status(
            token="test-only-target",
            held=[{"kind": "key", "key": "ShiftLeft"}],
            cursor=cursor,
        )
        self.agent.pause.side_effect = None
        self.agent.pause.return_value = status
        self.agent.lease_status.return_value = status
        self.lease.version = self.lease.command("pause").result(timeout=2)["controlVersion"]
        plan = self.prepare()
        self.assertEqual(plan["restoreTargetToken"], "test-only-target")
        self.assertEqual(plan["heldInputs"], status["pauseSnapshot"]["heldInputs"])
        params = self.lease.confirmed(plan)
        self.assertEqual(self.status("prepare"), ("finished", plan))
        for value in ("cursor", "remainingDelayUs", params["confirmationGrant"]):
            self.assertNotIn(value, str(plan))
        self.lease.runtime.start()
        resumed = self.case.success("run.resume", params, request_id="confirmed")
        self.assertEqual(self.status("confirmed"), ("finished", resumed))
        self.assertEqual(
            self.status("prepare"), ("finished", {"planId": plan["planId"], "state": "consumed"})
        )
        self.lease.denied(
            "run.resume.prepare", self.lease.args(), "RESUME_PLAN_CONSUMED", request_id="prepare"
        )
        with self.case.workspace.transaction() as db:
            receipts = [
                tuple(row)
                for table in ("pause_record", "resume_plan", "command_receipt")
                for row in db.execute("SELECT * FROM " + table)
            ]
        for value in (
            "remainingDelayUs",
            "nextEventIndex",
            "test-only-target",
            "ShiftLeft",
            self.case.editor.id,
            params["confirmationGrant"],
        ):
            self.assertNotIn(value, str(receipts))
            self.assertNotIn(value, str(resumed))
        self.agent.resume.assert_called_once()

    def test_unconfirmed_resume_stays_uncertain_without_a_second_native_attempt(self):
        self.lease.hold(held=[], target=None)
        self.agent.resume.side_effect = OSError("synthetic lost response")
        self.lease.runtime.start()
        args = self.lease.args()
        self.lease.denied("run.resume", args, "EFFECT_UNCERTAIN", request_id="uncertain")
        self.assertEqual(self.status("uncertain"), ("uncertain", None))
        self.agent.resume.side_effect = self.agent._resume
        self.lease.denied("run.resume", args, "EFFECT_UNCERTAIN", request_id="uncertain")
        self.assertEqual(self.status("uncertain"), ("uncertain", None))
        self.agent.resume.assert_called_once()

    def test_oversize_responses_do_not_occupy_the_eight_plan_slots(self):
        held = [{"kind": "key", "key": f"Key{key}"} for key in "ABCDEFGHIJKLMNOPQRSTUVWX"]
        self.lease.hold(held=held)
        small = partial(self.engine.dispatch, max_frame_bytes=1024)
        with patch.object(self.engine, "dispatch", small):
            for index in range(8):
                self.lease.denied(
                    "run.resume.prepare",
                    self.lease.args(),
                    "LIMIT_EXCEEDED",
                    request_id=f"small-{index}",
                )
        plan = self.prepare("normal")
        self.assertEqual(plan["heldInputs"], held)
        self.assertEqual(
            [key for key, state in self.plans() if state == "prepared"], [plan["planId"]]
        )

    def test_definite_refusal_replays_without_dispatch_but_a_new_request_can_retry(self):
        self.lease.hold(held=[], target=None)
        self.agent.resume.side_effect = DeskWeaveError("TARGET_LOST", "目标已变化。")
        self.lease.runtime.start()
        args = self.lease.args()
        self.lease.denied("run.resume", args, "TARGET_LOST", request_id="refused")
        self.agent.resume.side_effect = self.agent._resume
        self.lease.denied("run.resume", args, "TARGET_LOST", request_id="refused")
        self.agent.resume.assert_called_once()
        rejected = self.status("refused")
        self.assertEqual(rejected[0], "finished")
        self.assertIs(rejected[1]["accepted"], False)
        self.assertEqual(rejected[1]["code"], "TARGET_LOST")
        self.assertEqual(self.lease.state()["state"], "paused")
        result = self.case.success("run.resume", args, request_id="retry")
        self.assertEqual(result["state"], "running")
        self.assertEqual(self.agent.resume.call_count, 2)
        self.assertEqual(self.status("refused"), rejected)
        self.assertEqual(self.status("retry"), ("finished", result))

    def test_submitted_resume_reserves_the_request_across_sessions_and_methods(self):
        self.lease.hold(held=[], target=None)
        other = self.engine.open_session(
            self.case.editor.client_id,
            {"run.control", "workflow.write", "workflow.read"},
            local=True,
        )
        key, args = "pending", self.lease.args()
        entered, release = threading.Event(), threading.Event()

        def blocked(params):
            entered.set()
            self.assertTrue(release.wait(10))
            return self.agent._resume(params)

        self.agent.resume.side_effect = blocked
        self.lease.runtime.start()
        save = {
            "workflowId": "sibling",
            "draftVersion": 1,
            "baseRevision": None,
            "definition": workflow("sibling"),
            "dependencies": {},
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            resume = pool.submit(self.case.request, "run.resume", args, request_id=key)
            try:
                self.assertTrue(entered.wait(5))
                pending = pool.submit(self.status, key, session=other).result(timeout=3)
                conflict = pool.submit(
                    self.case.request, "workflow.save", save, session=other, request_id=key
                ).result(timeout=3)
            finally:
                release.set()
            response = resume.result(timeout=5)
        self.assertFalse(conflict["ok"], conflict)
        self.assertEqual(conflict["error"]["code"], "REQUEST_CONFLICT")
        self.assertEqual(pending, ("uncertain", None))
        self.assertTrue(response["ok"], response)
        original = response["result"]
        self.assertEqual(original["state"], "running")
        self.assertEqual(self.status(key, session=other), ("finished", original))
        replay = self.case.success("run.resume", args, request_id=key, session=other)
        self.assertEqual(replay, original)
        self.agent.resume.assert_called_once()
        self.case.success("workflow.save", save, request_id="fresh-save", session=other)
