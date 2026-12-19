from __future__ import annotations

import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

from deskweave.contracts import validate
from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.engine.run_planning import DEFAULT_LIMITS
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from tests.engine import test_run_lease_recovery as recovery
from tests.engine.test_run_emergency_monitor import LOCKED, PENDING, RELEASED


def params(segment="one", text="合成输入"):
    operation = {
        "id": "type",
        "title": "合成键入",
        "action": "keyboard.text",
        "params": {"text": text, "target": "main", "intervalMs": 0},
        "on": {},
    }
    target = "test-only-target"
    return {
        "segmentId": segment,
        "leaseId": "lease",
        "generation": 11,
        "targetToken": target,
        "operation": operation,
        "payloadHash": compute_segment_payload_hash(target, operation),
    }


def receipt(state="sent", **fields):
    return {
        "segmentId": "one",
        "agentEpoch": "epoch",
        "state": state,
        "cleanup": "notRequired",
        **fields,
    }


class RunEffectsTests(unittest.TestCase):
    def setUp(self):
        self.case = recovery.RunLeaseRecoveryTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.case.params["limits"] = {**DEFAULT_LIMITS, "activeMs": 100}
        self.run_id = self.case.borrowed()
        self.sent = []
        self.lookups = []
        self.install_agent()

    def install_agent(self):
        self.agent = self.case.agent
        self.before_write = lambda: None
        self.send = lambda p: receipt(segmentId=p["segmentId"])
        self.lookup = self.send
        previous = self.agent._exchange_frame

        def exchange(key, outgoing, *, guarded_write, **options):
            method = outgoing["method"]
            if method not in {"segment.submit", "segment.status"}:
                return previous(key, outgoing, guarded_write=guarded_write, **options)
            p = outgoing["params"]
            if method == "segment.submit":
                self.before_write()
                guarded_write.before_write()
                guarded_write.submitted = True
                self.sent.append(p)
                call = self.send
            else:
                self.lookups.append(p)
                call = self.lookup
            value = call(p)
            response = {"protocolVersion": "1.0", "kind": "response", "replyTo": key}
            if isinstance(value, DeskWeaveError):
                return dict(response, ok=False, error=value.as_dict())
            return dict(response, ok=True, result=value)

        self.agent._exchange_frame = exchange

    def restart(self, epoch="epoch"):
        self.case.reopen(epoch)
        self.install_agent()

    def record(self, segment="one"):
        with self.case.workspace.transaction() as db:
            row = db.execute(
                "SELECT * FROM effect_intent WHERE segment_id=?", (segment,)
            ).fetchone()
        return dict(row) if row else None

    def state(self):
        return self.case.history(self.run_id)

    def snapshot(self):
        return self.case.success("run.snapshot", {"runId": self.run_id})

    def effects(self, snapshot):
        page = self.case.success(
            "query.read",
            {"kind": "runEffects", "collectionId": snapshot["effectsQuery"]["collectionId"]},
        )
        return [(i["value"]["segmentId"], i["value"]["state"]) for i in page["items"]]

    def submit(self, values=None, **options):
        return self.agent.call("segment.submit", params() if values is None else values, **options)

    def status(self):
        return self.agent.segment_status("one", params()["payloadHash"])

    def fails(self, code, call, *args, **kwargs):
        with self.assertRaises(DeskWeaveError) as failure:
            call(*args, **kwargs)
        self.assertEqual(failure.exception.code, code)
        return failure.exception

    @staticmethod
    def lost(_):
        raise OSError("synthetic missing reply")

    def control(self, command):
        c = self.case
        session = c.engine.open_session("controller", {"run.control"})
        current = self.state()
        future = c.runtime.control(
            self.run_id, command, current["control_version"], access=c.engine.run_access(session)
        )
        c.runtime.pump()
        return future.result(timeout=2)

    def test_frozen_request_and_minimal_storage(self):
        value = params()
        initial = self.snapshot()
        captured = []

        def mutate():
            captured.append(self.snapshot())
            value["operation"]["params"]["text"] = "different"
            value["segmentId"] = "different"

        self.before_write = mutate
        result = self.submit(value)
        self.assertEqual(self.sent, [params()])
        self.assertEqual(self.effects(initial), [])
        self.assertEqual(self.effects(captured[0]), [("one", "in_flight")])
        after = self.snapshot()
        self.assertEqual(self.effects(after), [("one", "sent")])
        self.assertEqual(after["dataVersion"], initial["dataVersion"] + 2)
        self.assertEqual(after["controlVersion"], initial["controlVersion"])
        self.assertEqual(after["lastSeq"], initial["lastSeq"])
        saved = self.record()
        self.assertEqual(saved["payload_hash"], params()["payloadHash"])
        self.assertEqual(saved["node_id"], "type")
        self.assertEqual(saved["attempt"], 1)
        self.assertEqual(loads(saved["agent_receipt"]), result)
        for secret in ("合成输入", "test-only-target", "keyboard.text"):
            self.assertNotIn(secret, dumps(saved).decode())
        self.before_write = lambda: None
        result["state"] = "rejected"
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(self.status(), receipt())
        self.assertEqual(self.snapshot()["dataVersion"], after["dataVersion"])
        self.submit(params("next"))
        self.assertEqual(self.record("next")["attempt"], 2)
        self.assertEqual(len(self.sent), 2)

    def test_bad_hash_or_identifier_cannot_create_an_intent(self):
        for value in (
            {**params(), "payloadHash": "0" * 64},
            {**params(), "segmentId": "a\0b"},
            {**params(), "leaseId": "a\0b"},
            {**params(), "unknown": True},
        ):
            with self.subTest(keys=tuple(value)):
                self.fails("INVALID_ARGUMENT", self.submit, value)
        self.fails("LEASE_EXPIRED", self.submit, {**params(), "generation": 10})
        self.assertEqual(self.state()["effect_count"], 0)
        self.assertFalse(self.sent)

    def test_status_binding_is_paired_and_legacy_reads_remain_valid(self):
        base = {"segmentId": "one", "payloadHash": params()["payloadHash"]}
        binding = {"leaseId": "lease", "generation": 11}
        schema = "urn:deskweave:agent:1#/$defs/segment.status/properties/params"
        validate(schema, base)
        validate(schema, {**base, **binding})
        for invalid in (
            {"leaseId": "lease"},
            {"generation": 11},
            {"leaseId": "lease", "generation": -1},
            {"leaseId": "lease", "generation": 9007199254740992},
        ):
            self.fails("INVALID_ARGUMENT", validate, schema, {**base, **invalid})
        self.submit()
        self.fails(
            "REQUEST_CONFLICT",
            self.agent.call,
            "segment.status",
            {**base, **binding, "generation": 12},
        )
        self.fails("REQUEST_CONFLICT", self.agent.segment_status, "one", "0" * 64)
        self.assertFalse(self.lookups)

    def test_commit_is_independent_and_failed_registration_sends_nothing(self):
        before = self.state()
        with self.case.workspace.transaction():
            self.fails("RESOURCE_DENIED", self.submit)
        with patch(
            "deskweave.adapters.run_effects._publish", side_effect=sqlite3.OperationalError("full")
        ):
            self.fails("STORAGE_ERROR", self.submit)
        self.assertIsNone(self.record())
        self.assertFalse(self.sent)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.submit(), receipt())

    def test_cancellation_before_write_is_not_an_unknown_delivery(self):
        cancel = threading.Event()
        self.before_write = cancel.set
        self.fails("CANCELLED", self.submit, cancel=cancel)
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertFalse(self.sent)
        before = self.snapshot()
        self.before_write = lambda: None
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(self.effects(before), [("one", "not_sent")])
        self.assertEqual(self.state()["effect_count"], 1)
        self.assertEqual(self.record()["attempt"], 1)

    def test_pause_resume_while_waiting_to_write_revokes_the_original_permit(self):
        def change_state():
            self.assertEqual(self.control("pause")["state"], "paused")
            self.assertEqual(self.control("resume")["state"], "running")

        self.before_write = change_state
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertFalse(self.sent)

    def test_pause_blocks_new_input_before_registration(self):
        self.control("pause")
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertIsNone(self.record())
        self.assertFalse(self.sent)

    def test_revocation_while_waiting_to_write_is_checked_again(self):
        self.before_write = lambda: self.case.engine.runs.revoke_client("runner")
        self.fails("ACCESS_DENIED", self.submit)
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertFalse(self.sent)

    def test_emergency_before_write_prevents_delivery(self):
        def stop():
            self.agent.emergency_status.return_value = LOCKED
            self.case.monitor.observe(self.agent, "epoch", self.agent.session, LOCKED)

        self.before_write = stop
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertFalse(self.sent)
        self.assertEqual(self.record()["state"], "not_sent")

    def test_same_id_conflicts_do_not_reach_the_transport(self):
        self.submit()
        for other in (
            params(text="changed"),
            {**params(), "leaseId": "other"},
            {**params(), "generation": 12},
        ):
            self.fails("REQUEST_CONFLICT", self.submit, other)
        self.assertEqual(self.sent, [params()])
        self.assertEqual(self.state()["effect_count"], 1)
        self.assertEqual(self.record()["state"], "sent")

    def test_same_id_during_dispatch_is_a_query_even_if_the_agent_has_no_row_yet(self):
        ready = threading.Event()
        resume = threading.Event()

        def wait(_):
            ready.set()
            self.assertTrue(resume.wait(10))
            return receipt()

        self.send = wait
        self.lookup = lambda _: DeskWeaveError("INVALID_ARGUMENT", "unknown")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.submit)
            try:
                self.assertTrue(ready.wait(5))
                self.fails("EFFECT_UNCERTAIN", self.submit)
                self.fails("REQUEST_CONFLICT", self.submit, params(text="changed"))
                self.assertEqual(self.record()["state"], "in_flight")
                self.assertEqual(len(self.lookups), 1)
            finally:
                resume.set()
            self.assertEqual(pending.result(timeout=5), receipt())
        self.assertEqual(self.sent, [params()])
        self.assertEqual(self.record()["state"], "sent")

    def test_rejected_rpc_cannot_take_a_previous_lease_receipt(self):
        self.send = lambda _: DeskWeaveError("REQUEST_CONFLICT", "old lease")
        self.fails("REQUEST_CONFLICT", self.submit)
        self.assertEqual(self.record()["state"], "rejected")
        self.fails("RESOURCE_DENIED", self.status)
        self.assertFalse(self.lookups)
        self.assertIsNone(self.record()["agent_receipt"])

    def test_agent_refusal_and_uncertain_receipts_do_not_turn_into_sent(self):
        for outcome in ("rejected", "uncertain"):
            self.send = lambda p, v=outcome: receipt(
                v, segmentId=p["segmentId"], cleanup="succeeded"
            )
            sent = self.submit(params(outcome))
            self.assertEqual(sent["state"], outcome)
            self.assertEqual(self.submit(params(outcome)), sent)
            self.assertEqual(self.record(outcome)["state"], outcome)
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.lookups)

    def test_pending_cleanup_can_finish_without_changing_the_effect(self):
        self.send = lambda _: receipt("uncertain", cleanup="pending")
        self.submit()
        pending = self.snapshot()
        self.lookup = lambda _: receipt("uncertain", cleanup="succeeded")
        self.assertEqual(self.status(), receipt("uncertain", cleanup="succeeded"))
        self.assertEqual(self.snapshot()["dataVersion"], pending["dataVersion"])
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.lookups), 1)

    def test_live_receipts_do_not_persist_a_pause_capability(self):
        self.send = lambda _: receipt("accepted")
        self.submit()
        for value in (
            receipt("running"),
            receipt("paused", pauseId="test-pause"),
            receipt("running"),
        ):
            self.lookup = lambda _p, v=value: v
            self.assertEqual(self.status(), value)
            self.assertEqual(self.record()["state"], "in_flight")
            self.assertIsNone(self.record()["agent_receipt"])
        self.lookup = lambda _: receipt()
        self.assertEqual(self.status(), receipt())
        self.assertEqual(self.record()["state"], "sent")

    def test_lost_submit_reply_cannot_be_resolved_by_absence_or_old_protocol(self):
        self.send = self.lost
        error = self.fails("EFFECT_UNCERTAIN", self.submit)
        self.assertEqual(error.retry, "afterQuery")
        for code in ("INVALID_ARGUMENT", "METHOD_UNAVAILABLE", "CAPABILITY_NOT_IMPLEMENTED"):
            self.lookup = lambda _p, c=code: DeskWeaveError(c, "missing")
            self.fails("EFFECT_UNCERTAIN", self.submit)
            self.assertEqual(self.record()["state"], "uncertain")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(
            self.lookups,
            [
                {
                    "segmentId": "one",
                    "leaseId": "lease",
                    "generation": 11,
                    "payloadHash": params()["payloadHash"],
                }
            ]
            * 3,
        )

    def test_unverified_reply_rejected_before_custom_validation(self):
        for index, changes in enumerate(
            ({"agentEpoch": "other"}, {"segmentId": "other"}, {"extra": True})
        ):
            identity = str(index)
            self.send = lambda p, c=changes: {**receipt(segmentId=p["segmentId"]), **c}
            self.fails(
                "EFFECT_UNCERTAIN",
                self.submit,
                params(identity),
                validator=lambda *_args, **_kwargs: receipt(),
            )
            self.assertEqual(self.record(identity)["state"], "uncertain")
            self.assertIsNone(self.record(identity)["agent_receipt"])

    def test_late_live_status_cannot_overwrite_a_confirmed_receipt(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        pending = threading.Event()
        resume = threading.Event()

        def delayed(_):
            pending.set()
            self.assertTrue(resume.wait(10))
            return receipt("running")

        self.lookup = delayed
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.status)
            try:
                self.assertTrue(pending.wait(5))
                self.lookup = lambda _: receipt()
                self.assertEqual(self.status(), receipt())
            finally:
                resume.set()
            self.assertEqual(result.result(timeout=5), receipt())
        self.assertEqual(self.record()["state"], "sent")

    def test_same_epoch_recovery_resolves_without_resending_or_rewriting_controls(self):
        self.send = lambda _: receipt("running")
        self.submit()
        active = self.state()
        self.restart()
        recovered = self.state()
        self.assertEqual(recovered["control_version"], active["control_version"] + 1)
        self.assertEqual(recovered["last_seq"], active["last_seq"] + 1)
        self.assertEqual(self.record()["state"], "uncertain")
        old = self.snapshot()
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(self.effects(old), [("one", "uncertain")])
        self.assertEqual(self.effects(self.snapshot()), [("one", "sent")])
        self.assertEqual(len(self.sent), 1)
        after = self.state()
        self.assertEqual(after["state"], "interrupted")
        self.assertEqual(after["control_version"], recovered["control_version"])
        self.assertEqual(after["last_seq"], recovered["last_seq"])
        self.restart()
        self.assertEqual(self.state(), after)
        self.assertEqual(self.case.start(), self.run_id)

    def reconnect(self):
        self.case.monitor.reconnected(self.agent)
        self.case.monitor.join_effects()

    def test_reconnect_before_interruption_waits_for_the_terminal_commit(self):
        self.send = lambda _: receipt("running")
        self.submit()
        self.case.connect()
        self.install_agent()
        self.reconnect()
        self.assertFalse(self.lookups)
        self.assertEqual(self.record()["state"], "in_flight")
        self.case.monitor._poll()
        self.assertFalse(self.lookups)
        self.case.runtime.pump()
        self.case.monitor.join_effects()
        self.assertEqual(self.state()["state"], "interrupted")
        self.assertEqual(self.record()["state"], "sent")
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.sent, [params()])

    def test_reconnect_during_reacquisition_still_checks_the_previous_lease(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)

        def reconnect_while_reading(*args, **kwargs):
            self.case.connect()
            self.install_agent()
            self.reconnect()
            return RELEASED

        self.agent.lease_status.side_effect = reconnect_while_reading
        self.fails("SESSION_UNAVAILABLE", self.agent.lease_acquire, self.run_id, ["target"])
        self.case.monitor._poll()
        self.case.runtime.pump()
        self.case.monitor.join_effects()
        self.assertEqual(self.state()["state"], "interrupted")
        self.assertEqual(self.record()["state"], "sent")
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.sent, [params()])

    def test_reconnect_after_lost_grant_waits_for_the_signalled_interruption(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.case.monitor._poll()
        self.agent.acquire.side_effect = OSError("lost second grant")
        with self.assertRaises(OSError):
            self.agent.lease_acquire(self.run_id, ["target"])
        self.case.connect()
        self.install_agent()
        self.reconnect()
        self.assertFalse(self.lookups)
        self.case.runtime.pump()
        self.case.monitor.join_effects()
        self.assertEqual(self.state()["state"], "interrupted")
        self.assertEqual(self.record()["state"], "sent")
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.sent, [params()])

    def test_confirmed_cancellation_does_not_delay_an_older_interrupted_receipt(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart()
        other = self.case.start("other")
        self.case.runtime.pump()
        grant = self.agent.lease_acquire(other, ["target"])
        self.agent.emergency_status.return_value = LOCKED
        self.agent.lease_status.return_value = {
            **RELEASED,
            "leaseId": grant["leaseId"],
            "generation": grant["generation"] + 1,
        }
        self.case.monitor._poll()
        self.case.connect()
        self.install_agent()
        self.reconnect()
        self.assertEqual(self.record()["state"], "sent")
        self.assertEqual(len(self.lookups), 1)
        self.case.runtime.pump()
        self.assertEqual(self.case.history(other)["state"], "cancelled")

    def test_one_reconnect_is_bounded_even_when_receipts_are_missing(self):
        self.send = self.lost
        for index in range(65):
            self.fails("EFFECT_UNCERTAIN", self.submit, params(str(index)))
        self.restart()
        self.lookup = lambda _: DeskWeaveError("INVALID_ARGUMENT", "missing")
        before = self.state()
        self.reconnect()
        self.assertEqual([p["segmentId"] for p in self.lookups], list(map(str, range(64, 0, -1))))
        self.assertEqual(self.state(), before)
        self.assertEqual(len(self.sent), 65)

    def test_shutdown_cancels_the_batch_and_discards_its_late_receipt(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.fails("EFFECT_UNCERTAIN", self.submit, params("next"))
        self.restart()
        pending, resume = threading.Event(), threading.Event()

        def delayed(p):
            pending.set()
            self.assertTrue(resume.wait(10))
            return receipt(segmentId=p["segmentId"])

        self.lookup = delayed
        self.case.monitor.reconnected(self.agent)
        try:
            self.assertTrue(pending.wait(5))
            self.case.engine.runs.begin_close()
        finally:
            resume.set()
            self.case.monitor.join_effects()
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.record("next")["state"], "uncertain")
        self.assertIsNone(self.record("next")["agent_receipt"])
        self.assertIsNone(self.case.monitor._effect_worker)

    def test_another_reconnect_supersedes_the_in_progress_lookup(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart()
        pending, resume = threading.Event(), threading.Event()

        def delayed(_):
            pending.set()
            self.assertTrue(resume.wait(10))
            return receipt("rejected")

        self.lookup = delayed
        self.case.monitor.reconnected(self.agent)
        try:
            self.assertTrue(pending.wait(5))
            self.case.connect()
            self.install_agent()
            self.case.monitor.reconnected(self.agent)
        finally:
            resume.set()
            self.case.monitor.join_effects()
        self.assertEqual(len(self.lookups), 2)
        self.assertEqual(loads(self.record()["agent_receipt"]), receipt())
        self.assertEqual(self.sent, [params()])

    def block_recovery_commit(self, invalidate):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart()
        self.lookup = lambda _: receipt("rejected")
        before = self.state()
        pending = threading.Event()
        runtime, monitor = self.case.runtime, self.case.monitor
        update = runtime.effect_update

        @contextmanager
        def waiting(budget=None):
            pending.set()
            with update(budget):
                yield

        with (
            patch.object(runtime, "effect_update", waiting),
            patch.object(monitor.effects, "reconcile", wraps=monitor.effects.reconcile) as recover,
            update(),
        ):
            monitor.reconnected(self.agent)
            self.assertTrue(pending.wait(5))
            invalidate(recover.call_args.args[1])
        monitor.join_effects()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertIsNone(self.record()["agent_receipt"])
        self.assertEqual(self.sent, [params()])

    def test_shutdown_while_a_recovery_receipt_waits_for_the_scheduler(self):
        self.block_recovery_commit(lambda _: self.case.engine.runs.begin_close())

    def test_reconnect_while_a_recovery_receipt_waits_for_the_scheduler(self):
        def replace_connection(_):
            self.case.connect()
            self.install_agent()
            self.lookup = lambda _: DeskWeaveError("INVALID_ARGUMENT", "missing")
            self.case.monitor.reconnected(self.agent)

        self.block_recovery_commit(replace_connection)
        self.assertEqual(len(self.lookups), 2)

    def test_batch_expiry_while_a_recovery_receipt_waits_for_the_scheduler(self):
        def expire(budget):
            budget.deadline = 0

        self.block_recovery_commit(expire)

    def test_cancellation_at_recovery_commit_rolls_back_both_versions(self):
        from deskweave.adapters.run_effects import _publish

        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart()
        before = self.state()

        def cancel(*args):
            _publish(*args)
            self.case.engine.runs.begin_close()

        with patch("deskweave.adapters.run_effects._publish", side_effect=cancel) as publish:
            self.reconnect()
            publish.assert_called_once()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertIsNone(self.record()["agent_receipt"])

    def test_cancelled_recovery_does_not_retry_a_storage_failure(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart()

        def fail(*args):
            self.case.engine.runs.begin_close()
            raise DeskWeaveError("STORAGE_ERROR", "synthetic failure")

        with patch.object(self.case.monitor.effects.store, "settle", side_effect=fail) as settle:
            self.reconnect()
            settle.assert_called_once()
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertIsNone(self.record()["agent_receipt"])

    def test_reconnect_only_queries_unresolved_interrupted_effects_and_keeps_manual_lookup(self):
        self.submit(params("done"))
        self.send = lambda p: receipt("uncertain", segmentId=p["segmentId"], cleanup="succeeded")
        self.submit(params("clean"))
        self.send = self.lost
        for segment in ("one", "missing", "expired", "conflict", "stale", "live", "old"):
            self.fails("EFFECT_UNCERTAIN", self.submit, params(segment))
        self.reconnect()
        self.assertFalse(self.lookups)
        self.restart()
        before = self.snapshot()
        answers = {
            "one": receipt("rejected"),
            "missing": DeskWeaveError("INVALID_ARGUMENT", "missing"),
            "expired": DeskWeaveError("DEADLINE_EXCEEDED", "expired"),
            "conflict": DeskWeaveError("REQUEST_CONFLICT", "another lease"),
            "stale": receipt(segmentId="stale", agentEpoch="another"),
            "live": receipt("paused", segmentId="live", pauseId="old"),
            "old": DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "legacy"),
        }
        self.lookup = lambda p: answers[p["segmentId"]]
        self.reconnect()
        self.assertEqual(
            self.lookups,
            [
                {
                    "segmentId": segment,
                    "payloadHash": params()["payloadHash"],
                    "leaseId": "lease",
                    "generation": 11,
                }
                for segment in reversed(answers)
            ],
        )
        after = self.snapshot()
        self.assertEqual(after["dataVersion"], before["dataVersion"] + 1)
        self.assertEqual(self.effects(before)[2], ("one", "uncertain"))
        self.assertEqual(self.effects(after)[2], ("one", "rejected"))
        for segment in answers.keys() - {"one"}:
            self.assertEqual(self.record(segment)["state"], "uncertain")
            self.assertIsNone(self.record(segment)["agent_receipt"])
        self.lookup = lambda _: receipt(segmentId="old")
        self.assertEqual(self.agent.segment_status("old", params()["payloadHash"])["state"], "sent")
        self.assertEqual(len(self.sent), 9)
        self.agent.acquire.assert_not_called()
        self.agent.release.assert_not_called()
        self.agent.lease_status.assert_not_called()

    def test_recovery_cannot_use_another_workspace_or_a_superseded_session(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart("another")
        self.reconnect()
        self.restart()
        self.agent.workspace_id = "elsewhere"
        self.reconnect()
        self.assertFalse(self.lookups)
        self.agent.workspace_id = self.case.workspace.id

        def changed(_):
            self.agent.session = "different"
            return receipt()

        self.lookup = changed
        self.reconnect()
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertIsNone(self.record()["agent_receipt"])
        self.assertEqual(self.sent, [params()])

    def test_automatic_query_can_overlap_manual_cleanup_and_client_revocation(self):
        self.send = lambda _: receipt("uncertain", cleanup="failed")
        self.submit()
        self.restart()
        before = self.snapshot()
        pending, resume = threading.Event(), threading.Event()

        def delayed(_):
            pending.set()
            self.assertTrue(resume.wait(10))
            return receipt("uncertain", cleanup="pending")

        self.lookup = delayed
        self.case.monitor.reconnected(self.agent)
        try:
            self.assertTrue(pending.wait(5))
            self.assertEqual(self.effects(before), [("one", "uncertain")])
            self.case.engine.revoke_client("runner")
            self.lookup = lambda _: receipt("uncertain", cleanup="succeeded")
            self.assertEqual(self.status(), receipt("uncertain", cleanup="succeeded"))
        finally:
            resume.set()
            self.case.monitor.join_effects()
        self.assertEqual(loads(self.record()["agent_receipt"])["cleanup"], "succeeded")
        self.assertEqual(self.state()["data_version"], before["dataVersion"])
        revoked = self.case.request("run.snapshot", {"runId": self.run_id})
        self.assertEqual(revoked["error"]["code"], "ACCESS_DENIED")
        self.assertEqual(len(self.lookups), 2)
        self.assertEqual(self.sent, [params()])

    def test_replacement_agent_never_certifies_or_repeats_unresolved_input(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart("new-agent")
        self.fails("EFFECT_UNCERTAIN", self.status)
        self.fails("REQUEST_CONFLICT", self.submit)
        self.assertFalse(self.lookups)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.effects(self.snapshot()), [("one", "uncertain")])

    def test_stop_and_successful_lease_cleanup_cannot_confirm_an_input(self):
        self.send = lambda _: receipt("running")
        self.submit()
        submitted = self.snapshot()
        self.control("stop")
        self.agent.lease_status.return_value = RELEASED
        self.case.monitor._poll()
        self.case.runtime.pump()
        final = self.snapshot()
        self.assertEqual((final["state"], final["cleanup"]), ("cancelled", "succeeded"))
        self.assertGreater(final["dataVersion"], submitted["dataVersion"])
        self.assertEqual(self.effects(submitted), [("one", "in_flight")])
        self.assertEqual(self.effects(final), [("one", "uncertain")])
        with self.case.workspace.transaction() as db:
            row = db.execute(
                "SELECT payload_hash FROM run_event WHERE run_id=? AND seq=?",
                (self.run_id, final["lastSeq"]),
            ).fetchone()
            payload = self.case.workspace._read_object(row[0])
        self.assertEqual(payload["dataVersion"], final["dataVersion"])
        self.assertEqual(len(self.sent), 1)
        self.reconnect()
        self.assertFalse(self.lookups)

    def test_lease_loss_after_a_native_write_is_not_proof_of_rejection(self):
        for code in ("LEASE_EXPIRED", "RESOURCE_DENIED", "DEADLINE_EXCEEDED"):
            with self.subTest(error=code):
                value = params(code)
                self.send = lambda _p, c=code: DeskWeaveError(c, "interrupted")
                self.fails("EFFECT_UNCERTAIN", self.submit, value)
                self.assertEqual(self.record(code)["state"], "uncertain")
                # A later bound query may still recover the actual receipt.
                self.assertEqual(self.submit(value), receipt(segmentId=code))
                self.assertEqual(self.record(code)["state"], "sent")
        self.assertEqual(len(self.sent), 3)

    def test_current_agent_can_confirm_live_progress_after_a_missing_reply(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        prior = self.snapshot()
        self.lookup = lambda _: receipt("running")
        self.assertEqual(self.status(), receipt("running"))
        self.assertEqual(self.record()["state"], "in_flight")
        self.assertEqual(self.effects(prior), [("one", "uncertain")])
        self.lookup = lambda _: receipt()
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(len(self.sent), 1)

    def test_recovery_does_not_reactivate_live_samples_after_restart(self):
        self.send = self.lost
        self.fails("EFFECT_UNCERTAIN", self.submit)
        self.restart()
        self.lookup = lambda _: receipt("paused", pauseId="gone")
        self.fails("EFFECT_UNCERTAIN", self.status)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertIsNone(self.record()["agent_receipt"])
        self.assertEqual(self.state()["state"], "interrupted")

    def test_stale_result_cannot_erase_confirmed_uncertainty(self):
        self.send = lambda _: receipt("uncertain", cleanup="pending")
        self.submit()
        self.lookup = lambda _: receipt()
        self.assertEqual(self.status(), receipt("uncertain", cleanup="pending"))
        self.assertEqual(self.record()["state"], "uncertain")

    def test_settlement_failure_retries_storage_without_submitting_twice(self):
        store = self.case.monitor.effects.store
        record = store.settle
        saved = []

        def write(effect, state, result, budget=None):
            saved.append(state)
            if len(saved) == 1:
                raise DeskWeaveError("STORAGE_ERROR", "transient", retry="afterQuery")
            return record(effect, state, result, budget)

        with patch.object(store, "settle", write):
            self.assertEqual(self.submit(), receipt())
        self.assertEqual(saved, ["sent", "sent"])
        self.assertEqual(self.record()["state"], "sent")
        self.assertEqual(self.sent, [params()])

    def test_time_limit_prevents_registration_and_an_already_queued_write(self):
        self.case.elapsed[0] = 0.099
        self.assertEqual(self.submit(), receipt())
        self.before_write = lambda: self.case.elapsed.__setitem__(0, 0.100)
        self.fails("LIMIT_EXCEEDED", self.submit, params("queued"))
        self.assertEqual(self.record("queued")["state"], "not_sent")
        self.case.elapsed[0] = 0.101
        self.fails("LIMIT_EXCEEDED", self.submit, params("expired"))
        self.assertIsNone(self.record("expired"))
        self.assertEqual(self.status(), receipt())
        self.assertEqual(self.sent, [params()])

    def test_pending_stop_blocks_an_unwritten_segment(self):
        session = self.case.engine.open_session("control", {"run.control"})
        pending = []

        def stop():
            pending.append(
                self.case.runtime.control(
                    self.run_id,
                    "stop",
                    self.state()["control_version"],
                    access=self.case.engine.run_access(session),
                )
            )

        self.before_write = stop
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertFalse(self.sent)
        self.case.runtime.pump()
        self.assertEqual(pending[0].result(timeout=1)["state"], "stopping")

    def block_during_control(self, command, *, stale=False):
        runtime = self.case.runtime
        session = self.case.engine.open_session("control", {"run.control"})
        access = self.case.engine.run_access(session)
        version = self.state()["control_version"] + int(stale)
        entered, resume = threading.Event(), threading.Event()
        exchange = self.agent._exchange_frame
        pending = []

        def verify():
            entered.set()
            self.assertTrue(resume.wait(10))
            access.revalidate()

        def unblock(*args, **kwargs):
            try:
                return exchange(*args, **kwargs)
            finally:
                resume.set()

        def before_write():
            future = runtime.control(
                self.run_id, command, version, access=replace(access, revalidate=verify)
            )
            pending.append((future, pool.submit(runtime.tick)))
            self.assertTrue(entered.wait(5))
            self.assertTrue(future.running())

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(self.agent, "_exchange_frame", unblock),
        ):
            self.before_write = before_write
            try:
                self.fails("RESOURCE_DENIED", self.submit)
            finally:
                resume.set()
                self.before_write = lambda: None
        self.assertFalse(self.sent)
        self.assertEqual(self.record()["state"], "not_sent")
        future, tick = pending[0]
        self.assertTrue(tick.result())
        return future

    def test_dequeued_pause_still_prevents_delivery(self):
        self.assertEqual(self.block_during_control("pause").result()["state"], "paused")

    def test_dequeued_stop_still_prevents_delivery(self):
        self.assertEqual(self.block_during_control("stop").result()["state"], "stopping")

    def test_refused_control_allows_an_explicit_retry(self):
        command = self.block_during_control("stop", stale=True)
        self.fails("REVISION_CONFLICT", command.result)
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(self.sent, [params()])

    def release_before_tick(self):
        self.send = lambda _: receipt("running")
        self.submit()
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.case.monitor._poll()
        self.assertEqual(self.case.association(self.run_id)[-1], "succeeded")

    def test_released_terminal_run_cannot_block_the_next_run(self):
        self.release_before_tick()
        other = self.case.start("other")
        session = self.case.engine.open_session("control", {"run.control"})
        future = self.case.runtime.control(
            self.run_id,
            "stop",
            self.state()["control_version"],
            access=self.case.engine.run_access(session),
        )
        self.case.runtime.tick()
        self.assertEqual(future.result(timeout=1)["state"], "cancelled")
        store = self.case.monitor.effects.store
        with patch.object(
            store, "finish_released", side_effect=DeskWeaveError("STORAGE_ERROR", "unavailable")
        ) as write:
            self.case.runtime.pump(10)
            write.assert_not_called()
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertEqual(self.case.history(other)["state"], "running")

    def test_release_write_failure_leaves_time_for_the_run_budget(self):
        self.release_before_tick()
        store = self.case.monitor.effects.store
        self.case.elapsed[0] = 0.101
        with patch.object(
            store, "finish_released", side_effect=DeskWeaveError("STORAGE_ERROR", "unavailable")
        ) as write:
            self.case.runtime.pump(10)
            write.assert_called_once_with(self.run_id)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertEqual(self.state()["state"], "failed")
        self.assertEqual(len(self.sent), 1)

    def test_failed_release_write_is_retried_without_spinning(self):
        self.release_before_tick()
        store = self.case.monitor.effects.store
        with patch("deskweave.engine.scheduler.time") as clock:
            clock.monotonic.return_value = 50.0
            with patch.object(
                store, "finish_released", side_effect=DeskWeaveError("STORAGE_ERROR", "retry")
            ) as write:
                self.case.runtime.pump(10)
                self.case.runtime.pump(10)
                write.assert_called_once_with(self.run_id)
            self.assertEqual(self.record()["state"], "in_flight")
            clock.monotonic.return_value = 50.2
            self.case.runtime.pump()
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(self.sent, [params()])

    def test_release_before_poll_blocks_late_pause_and_new_input(self):
        self.send = lambda _: receipt("running")
        self.submit()

        def delayed(_):
            self.agent.release.return_value = {"generation": 12, "cleanup": "notRequired"}
            self.agent.lease_release("lease", 11)
            return receipt("paused", pauseId="stale")

        self.lookup = delayed
        self.fails("EFFECT_UNCERTAIN", self.status)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertIsNone(self.record()["agent_receipt"])
        self.fails("RESOURCE_DENIED", self.submit, params("new"))
        self.assertIsNone(self.record("new"))
        self.lookup = lambda _: receipt()
        self.assertEqual(self.status(), receipt())
        self.assertEqual(self.sent, [params()])

    def test_release_before_write_prevents_delivery(self):
        self.before_write = lambda: self.agent.lease_release("lease", 11)
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertFalse(self.sent)

    def refuse_release(self):
        self.agent.release.side_effect = DeskWeaveError("LEASE_EXPIRED", "stale generation")
        self.fails("LEASE_EXPIRED", self.agent.lease_release, "lease", 10)
        self.agent.release.side_effect = None
        self.agent.lease_status.return_value = {
            **RELEASED,
            "generation": 11,
            "state": "active",
            "reason": None,
            "cleanup": "notRequired",
        }

    def test_only_a_fresh_active_sample_after_refusal_reopens_input(self):
        self.refuse_release()
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertIsNone(self.record())
        self.case.monitor._poll()
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(self.sent, [params()])

    def test_older_active_sample_cannot_reopen_another_release(self):
        self.refuse_release()

        def before_reply(*args, **kwargs):
            active = self.agent.lease_status.return_value
            self.agent.lease_release("lease", 11)
            return active

        self.agent.lease_status.side_effect = before_reply
        self.case.monitor._poll()
        self.agent.lease_status.assert_called_once()
        self.assertEqual(self.agent.release.call_count, 2)
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertFalse(self.sent)

    def test_newer_active_generation_cannot_reopen_the_original_lease(self):
        self.refuse_release()
        self.agent.lease_status.return_value["generation"] = 12
        self.case.monitor._poll()
        self.fails("RESOURCE_DENIED", self.submit)
        self.assertFalse(self.sent)

    def test_failed_cleanup_may_be_retried_on_the_original_lease(self):
        self.send = lambda _: receipt("uncertain", cleanup="failed")
        self.submit()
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
        self.case.monitor._poll()
        self.case.runtime.pump()
        self.case.outcome(self.run_id, "failed", "failed")
        failed = self.state()
        for cleanup in ("pending", "succeeded"):
            self.lookup = lambda _, c=cleanup: receipt("uncertain", cleanup=c)
            self.assertEqual(self.status(), receipt("uncertain", cleanup=cleanup))
            self.assertEqual(self.record()["state"], "uncertain")
            self.assertEqual(self.state(), failed)
        self.assertEqual(self.submit(), receipt("uncertain", cleanup="succeeded"))
        bound = {k: params()[k] for k in ("segmentId", "payloadHash", "leaseId", "generation")}
        self.assertEqual(self.lookups, [bound, bound])
        self.assertEqual(self.sent, [params()])

    def test_late_cleanup_failure_cannot_replace_verified_success(self):
        self.send = lambda _: receipt("uncertain", cleanup="failed")
        self.submit()
        done = receipt("uncertain", cleanup="succeeded")

        def delayed(_):
            self.lookup = lambda _: done
            self.assertEqual(self.status(), done)
            return receipt("uncertain", cleanup="failed")

        self.lookup = delayed
        self.assertEqual(self.status(), done)
        self.assertEqual(loads(self.record()["agent_receipt"]), done)
        self.assertEqual(len(self.lookups), 2)
        self.assertEqual(self.sent, [params()])

    def test_late_failure_does_not_replace_a_new_cleanup_attempt(self):
        self.send = lambda _: receipt("uncertain", cleanup="failed")
        self.submit()
        pending = receipt("uncertain", cleanup="pending")

        def delayed(_):
            self.lookup = lambda _: pending
            self.assertEqual(self.status(), pending)
            return receipt("uncertain", cleanup="failed")

        self.lookup = delayed
        self.assertEqual(self.status(), pending)
        self.assertEqual(loads(self.record()["agent_receipt"]), pending)
        self.assertEqual(len(self.lookups), 2)
        self.assertEqual(self.sent, [params()])

    def stale_cleanup(self, initial, delayed, updates, *, final=None):
        original = receipt("uncertain", cleanup=initial)
        self.send = lambda _: original
        self.assertEqual(self.submit(), original)
        before = self.state()
        read, release = threading.Event(), threading.Event()
        decode = self.agent._read_rpc_reply

        def hold_first_response(*args, **kwargs):
            result = decode(*args, **kwargs)
            if not read.is_set():
                read.set()
                self.assertTrue(release.wait(10))
            return result

        self.lookup = lambda _: receipt("uncertain", cleanup=delayed)
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(self.agent, "_read_rpc_reply", hold_first_response),
        ):
            old = pool.submit(self.status)
            try:
                self.assertTrue(read.wait(5))
                for cleanup in updates:
                    expected = receipt("uncertain", cleanup=cleanup)
                    self.lookup = lambda _, value=expected: value
                    self.assertEqual(self.status(), expected)
            finally:
                release.set()
            if final is not None:
                expected = receipt("uncertain", cleanup=final)
            self.assertEqual(old.result(timeout=5), expected)
        self.assertEqual(loads(self.record()["agent_receipt"]), expected)
        self.assertEqual(self.state(), before)
        self.assertEqual(len(self.lookups), 1 + len(updates))
        self.assertEqual(self.sent, [params()])

    def test_late_cleanup_cannot_undo_a_complete_retry(self):
        self.stale_cleanup("failed", "pending", ("pending", "failed"))

    def test_late_cleanup_cannot_undo_a_new_release(self):
        self.stale_cleanup("pending", "failed", ("failed", "pending"))

    def test_fresh_confirmation_of_the_same_cleanup_supersedes_an_older_sample(self):
        self.stale_cleanup("failed", "pending", ("failed",))

    def test_final_cleanup_can_complete_after_a_newer_temporary_sample(self):
        self.stale_cleanup("failed", "succeeded", ("pending",), final="succeeded")

    def test_later_failed_query_cannot_discard_a_valid_sample(self):
        self.send = lambda _: receipt("uncertain", cleanup="failed")
        self.submit()

        def delayed(_):
            self.lookup = lambda _: DeskWeaveError("INVALID_ARGUMENT", "missing")
            self.fails("EFFECT_UNCERTAIN", self.status)
            return receipt("uncertain", cleanup="pending")

        self.lookup = delayed
        self.assertEqual(self.status(), receipt("uncertain", cleanup="pending"))
        self.assertEqual(self.sent, [params()])
        self.assertFalse(self.case.monitor.effects._samples)

    def test_refused_reacquisition_preserves_the_original_lease(self):
        self.agent.lease_status.return_value = {
            **RELEASED,
            "generation": 11,
            "state": "active",
            "reason": None,
            "cleanup": "notRequired",
        }
        self.fails("RESOURCE_DENIED", self.agent.lease_acquire, self.run_id, ["target"])
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(self.sent, [params()])

    def test_release_while_reacquiring_keeps_the_old_lease_blocked(self):
        self.send = lambda _: receipt("running")
        self.submit()
        self.agent.lease_status.return_value = {
            **RELEASED,
            "generation": 11,
            "state": "active",
            "reason": None,
            "cleanup": "notRequired",
        }

        def old_active(*args, **kwargs):
            active = self.agent.lease_status.return_value
            self.agent.lease_release("lease", 11)
            return active

        def late_pause(_):
            self.agent.lease_status.side_effect = old_active
            self.fails("RESOURCE_DENIED", self.agent.lease_acquire, self.run_id, ["target"])
            return receipt("paused", pauseId="old-pause")

        self.lookup = late_pause
        self.fails("EFFECT_UNCERTAIN", self.status)
        self.fails("RESOURCE_DENIED", self.submit, params("another"))
        self.assertIsNone(self.record("another"))
        self.agent.lease_status.side_effect = None
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.case.monitor._poll()
        self.case.runtime.pump()
        self.assertEqual(self.case.association(self.run_id)[-1], "succeeded")
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertIsNone(self.record()["agent_receipt"])
        self.assertEqual(self.sent, [params()])

    def test_release_discards_a_late_live_receipt_but_allows_terminal_lookup(self):
        self.send = lambda _: receipt("running")
        self.submit()
        pending = threading.Event()
        resume = threading.Event()

        def paused(_):
            pending.set()
            self.assertTrue(resume.wait(10))
            return receipt("paused", pauseId="old")

        self.lookup = paused
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.status)
            try:
                self.assertTrue(pending.wait(5))
                self.agent.lease_release("lease", 11)
                self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
                self.case.monitor._poll()
                self.case.runtime.pump()
                self.assertEqual(self.case.association(self.run_id)[-1], "succeeded")
            finally:
                resume.set()
            self.fails("EFFECT_UNCERTAIN", result.result, timeout=5)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertEqual(self.state()["state"], "running")
        self.lookup = lambda _: receipt("uncertain", cleanup="succeeded")
        self.assertEqual(self.status(), receipt("uncertain", cleanup="succeeded"))
        self.assertEqual(len(self.sent), 1)

    def test_stale_connection_must_not_publish_a_pause(self):
        self.send = lambda _: receipt("running")
        self.submit()

        def changed(_):
            self.agent.session = "different"
            return receipt("paused", pauseId="old")

        self.lookup = changed
        self.fails("EFFECT_UNCERTAIN", self.status)
        self.assertIsNone(self.record()["agent_receipt"])
        self.assertEqual(self.record()["state"], "uncertain")

    def lost_acknowledgement(self, point):
        original = self.case.workspace.transaction
        fired = False

        @contextmanager
        def lost(*args, **kwargs):
            nonlocal fired
            with original(*args, **kwargs) as db:
                yield db
                row = db.execute(
                    "SELECT state FROM effect_intent WHERE segment_id='one'"
                ).fetchone()
            # The actual SQLite commit has returned. Only its acknowledgement is lost.
            if not fired and row and row[0] == point:
                fired = True
                raise sqlite3.OperationalError("lost commit acknowledgement")

        with patch.object(self.case.workspace, "transaction", lost):
            if point == "sent":
                self.assertEqual(self.submit(), receipt())
                self.assertEqual(self.sent, [params()])
                expected = "sent"
            else:
                self.fails("STORAGE_ERROR", self.submit)
                self.assertFalse(self.sent)
                expected = "not_sent"
        self.assertTrue(fired)
        before = self.snapshot()
        self.assertEqual(self.case.runtime._active[self.run_id].data_version, before["dataVersion"])
        self.control("pause")
        after = self.snapshot()
        self.assertEqual(after["dataVersion"], before["dataVersion"])
        for snap in (before, after):
            self.assertEqual(snap["effectCount"], 1)
            self.assertEqual(self.effects(snap), [("one", expected)])
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.case.monitor._poll()
        self.case.runtime.pump()
        self.control("stop")
        self.assertEqual(self.effects(self.snapshot()), [("one", expected)])

    def test_committed_registration_without_ack_does_not_lose_a_version(self):
        self.lost_acknowledgement("in_flight")

    def test_committed_receipt_without_ack_does_not_lose_a_version(self):
        self.lost_acknowledgement("sent")

    def test_pre_admission_refusal_preserves_the_reason(self):
        for code in (
            "CAPABILITY_NOT_IMPLEMENTED",
            "TARGET_LOST",
            "RESOURCE_DENIED",
            "LEASE_EXPIRED",
        ):
            self.send = lambda _p, c=code: DeskWeaveError(
                c, "refused", details={"segmentAdmitted": False}
            )
            value = params(code)
            self.fails(code, self.submit, value)
            self.assertEqual(self.record(code)["state"], "rejected")
            self.fails("RESOURCE_DENIED", self.submit, value)
        self.assertEqual(len(self.sent), 4)
        self.assertFalse(self.lookups)

    def test_only_a_confirmed_busy_refusal_allows_an_explicit_retry(self):
        self.send = lambda _: DeskWeaveError(
            "DESKTOP_BUSY", "busy", retry="afterQuery", details={"segmentAdmitted": False}
        )
        self.fails("DESKTOP_BUSY", self.submit)
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertEqual(len(self.sent), 1)
        self.send = lambda _: receipt()
        self.assertEqual(self.submit(), receipt())
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.record()["state"], "sent")

    def test_malformed_admission_marker_cannot_downgrade_uncertainty(self):
        for i, v in enumerate((0, "false", True, None)):
            segment = f"bad{i}"
            self.send = lambda _p, marker=v: DeskWeaveError(
                "RESOURCE_DENIED", "late", details={"segmentAdmitted": marker}
            )
            self.fails("EFFECT_UNCERTAIN", self.submit, params(segment))
            self.assertEqual(self.record(segment)["state"], "uncertain")

    def test_refusal_detail_is_optional_and_only_false_proves_no_admission(self):
        error = {"code": "DESKTOP_BUSY", "message": "busy", "retry": "afterQuery"}
        reply = {
            "protocolVersion": "1.0",
            "kind": "response",
            "replyTo": "segment",
            "ok": False,
            "error": error,
        }
        validate("urn:deskweave:message:1", reply)
        error["details"] = {"segmentAdmitted": False}
        validate("urn:deskweave:message:1", reply)
        for marker in (0, "false", True, None):
            error["details"]["segmentAdmitted"] = marker
            self.fails("INVALID_ARGUMENT", validate, "urn:deskweave:message:1", reply)

    def test_release_retires_live_state_without_needing_a_status_request(self):
        self.send = lambda _: receipt("running")
        self.submit()
        saved = self.snapshot()
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.case.monitor._poll()
        self.case.runtime.pump()
        self.assertFalse(self.lookups)
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(self.effects(saved), [("one", "in_flight")])
        self.assertEqual(self.effects(self.snapshot()), [("one", "uncertain")])
        self.assertEqual(self.status(), receipt())
        self.assertEqual(self.effects(self.snapshot()), [("one", "sent")])
        self.assertEqual(len(self.sent), 1)

    def test_late_release_does_not_invalidate_next_lease(self):
        self.send = lambda p: receipt("running", segmentId=p["segmentId"])
        self.submit()
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.case.monitor._poll()
        self.agent.acquire.side_effect = lambda p: {
            **self.agent._grant(p),
            "leaseId": "second",
            "generation": 13,
        }
        self.agent.lease_acquire(self.run_id, ["test-only-target"])
        self.submit({**params("other"), "leaseId": "second", "generation": 13})
        self.case.runtime.pump()
        self.assertEqual(
            self.effects(self.snapshot()), [("one", "uncertain"), ("other", "in_flight")]
        )
        self.assertEqual(len(self.sent), 2)

    def test_control_cannot_publish_an_older_data_version(self):
        self.submit()
        before = self.state()
        active = self.case.runtime._active[self.run_id]
        active.data_version -= 1
        try:
            self.fails("REVISION_CONFLICT", self.control, "pause")
            self.assertEqual(self.state(), before)
            self.assertEqual(self.effects(self.snapshot()), [("one", "sent")])
        finally:
            active.data_version = before["data_version"]
        self.assertEqual(self.control("pause")["state"], "paused")

    def test_final_effect_version_without_new_frames_and_status_payload_agree(self):
        self.send = lambda _: receipt("running")
        self.submit()
        self.case.elapsed[0] = 0.101
        self.case.runtime.pump()
        waiting = self.snapshot()
        self.assertEqual(waiting["state"], "stopping")
        self.agent.lease_status.return_value = {**RELEASED, "reason": "cancelled"}
        self.case.monitor._poll()
        self.case.runtime.pump()
        terminal = self.snapshot()
        self.assertEqual(terminal["state"], "failed")
        self.assertEqual(terminal["dataVersion"], waiting["dataVersion"] + 1)
        self.assertEqual(self.effects(terminal), [("one", "uncertain")])
        with self.case.workspace.transaction() as db:
            row = db.execute(
                "SELECT payload_hash FROM run_event WHERE run_id=? AND seq=?",
                (self.run_id, terminal["lastSeq"]),
            ).fetchone()
            payload = self.case.workspace._read_object(row[0])
        self.assertEqual(payload["dataVersion"], terminal["dataVersion"])
