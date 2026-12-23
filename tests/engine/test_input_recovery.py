import sqlite3
from functools import partial
from unittest.mock import patch

from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.backup_operations import request_hash
from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import digest
from tests.engine.test_backup_job_recovery import CommitFault
from tests.engine.test_input_jobs import submit, wait_for
from tests.engine.test_run_emergency_monitor import PENDING, RELEASED
from tests.engine.test_run_text import SyntheticAgent
from tests.engine.test_service import EngineCase


class InputRecoveryTests(EngineCase):
    def make_engine(self):
        return Engine(self.workspace, clock=lambda: self.now[0], threaded=False)

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session("owner", {"desktop.input"}, local=True)

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def stage(self, stage, request="original"):
        # Seed the durable prefix only. There is no live worker to finish it on close.
        params = submit("expired-window", intent=request)
        with self.engine.inputs.store.write() as tx:
            row = tx.create(
                self.editor,
                request,
                request_hash("input.submit", params),
                intent_id=request,
                agent_epoch="epoch",
                action="keyboard.text",
            )
            if stage == "queued":
                return row
            row = tx.move(row, "running", stage="acquiring")
            if stage == "acquiring":
                return row
            row = tx.move(row, "running", stage="leased", lease_id="lease", generation=11)
            if stage == "leased":
                return row
            row = tx.move(row, "running", stage="dispatching", payload_hash=digest("segment"))
            if stage == "dispatching":
                return row
            self.assertEqual(stage, "settled")
            return tx.move(
                row,
                "running",
                stage="settled",
                receipt={
                    "segmentId": row["segment_id"],
                    "agentEpoch": "epoch",
                    "state": "sent",
                    "cleanup": "notRequired",
                },
            )

    def reopen(self, *, epoch="epoch"):
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.engine.open_session("owner", {"desktop.input"}, local=True)
        self.agent = self.engine._desktop_agent = SyntheticAgent(self.engine, self.engine.clock)
        self.agent.epoch = epoch
        self.assertFalse(self.engine.has_work)

    def get(self, row):
        return self.success("operation.get", {"operationId": row["id"]})

    def blocked(self):
        with self.assertRaises(DeskWeaveError) as denied:
            self.agent.lease_acquire("fresh", ["target"])
        self.assertEqual(denied.exception.code, "EFFECT_UNCERTAIN")
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()
        self.agent.release.assert_not_called()

    def test_unrequested_and_unconfirmed_grants_are_distinct_after_restart(self):
        queued = self.stage("queued", "queued")
        cancelled = self.stage("queued", "cancelled")
        self.success("operation.cancel", {"operationId": cancelled["id"]})
        pending = self.stage("acquiring")
        self.reopen()
        self.assertEqual(self.get(queued)["error"]["code"], "PROCESS_INTERRUPTED")
        self.assertEqual(self.get(cancelled)["state"], "cancelled")
        self.assertEqual(self.get(pending)["state"], "uncertain")
        result = self.success("request.status", {"requestId": "original"})
        self.assertEqual((result["state"], result["result"]), ("uncertain", None))
        replay = self.request(
            "input.submit", submit("expired-window", intent="original"), request_id="original"
        )
        self.assertEqual(replay["error"]["code"], "EFFECT_UNCERTAIN")
        self.blocked()
        self.agent.lease_status.assert_not_called()
        self.agent.query.assert_not_called()

    def test_interrupted_grant_needs_release_before_cancellation_can_finish(self):
        row = self.stage("leased")
        operation = {"operationId": row["id"]}
        marked = self.success("operation.cancel", operation, request_id="cancel")
        self.reopen()
        self.agent.lease_status.return_value = PENDING
        self.assertEqual(self.get(row)["state"], "uncertain")
        self.blocked()
        self.agent.lease_status.return_value = RELEASED
        self.assertEqual(self.get(row)["state"], "cancelled")
        self.assertEqual(self.success("operation.cancel", operation, request_id="cancel"), marked)
        self.agent.query.assert_not_called()
        self.agent.send.assert_not_called()

    def test_restored_missing_segment_does_not_hide_verified_release(self):
        row = self.stage("dispatching")
        archive = self.directory.parent / "backup"
        backup_workspace(self.workspace, archive)
        self.directory = self.directory.parent / "restored"
        restore_workspace(archive, self.directory)
        self.reopen()

        def missing(_params):
            store = self.engine.inputs.store
            self.assertEqual(store.point(store.get(row["id"]))["cleanup"], "succeeded")
            raise DeskWeaveError("INVALID_ARGUMENT", "原段已过期。")

        self.agent.query.side_effect = missing
        self.assertEqual(self.get(row)["state"], "uncertain")
        self.agent.query.assert_called_once_with(
            {
                "leaseId": "lease",
                "generation": 11,
                "segmentId": row["segment_id"],
                "payloadHash": digest("segment"),
            }
        )
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()
        self.reopen(epoch="replacement")
        self.assertEqual(self.get(row)["state"], "uncertain")
        params = submit("expired-window", intent="original")
        replay = self.success("input.submit", params, request_id="original")
        self.assertEqual(replay["operationId"], row["id"])
        fresh = self.agent.lease_acquire("fresh", ["target"])
        self.assertEqual(fresh["runId"], "fresh")
        self.agent.acquire.assert_called_once()
        self.agent.lease_status.assert_not_called()
        self.agent.query.assert_not_called()
        self.agent.send.assert_not_called()

    def test_recovery_only_accepts_receipt_from_original_agent_lease_and_segment(self):
        row = self.stage("dispatching")
        self.reopen(epoch="replacement")
        self.assertEqual(self.get(row)["state"], "uncertain")
        self.blocked()
        self.agent.lease_status.assert_not_called()
        self.reopen()
        self.agent.lease_status.return_value = RELEASED | {"generation": 10}
        self.blocked()
        self.agent.query.assert_not_called()
        self.agent.lease_status.return_value = RELEASED
        self.agent.query.side_effect = lambda params: (
            self.agent.sent(params) | {"segmentId": "other"}
        )
        self.assertEqual(self.get(row)["state"], "uncertain")
        self.agent.query.side_effect = self.agent.sent
        final = self.get(row)
        self.assertEqual(final["state"], "succeeded")
        self.assertEqual(final["result"]["receipt"]["segmentId"], row["segment_id"])
        self.assertEqual(final["result"]["runId"], row["run_id"])
        self.agent.send.assert_not_called()
        self.agent.acquire.assert_not_called()

    def test_nested_query_never_contacts_the_agent_with_the_workspace_locked(self):
        row = self.stage("settled")
        self.reopen()
        for outer in (self.workspace.transaction(), self.workspace.budget(None)):
            with outer:
                result = self.request("operation.get", {"operationId": row["id"]})
                self.assertEqual(result["error"]["code"], "RESOURCE_DENIED")
        self.agent.lease_status.assert_not_called()
        self.assertEqual(self.get(row)["state"], "succeeded")

    def test_cancelled_before_dispatch_survives_a_late_release_and_restart(self):
        from deskweave.contracts import validate

        self.reopen()
        token = self.success("target.select", {"selectionGrant": "picker"})["targetToken"]
        exchange = self.agent._exchange_frame
        observed = {"entered": False, "request_status": "unobserved", "cancel": "unobserved"}

        def safe_state(reply):
            state = reply.get("state")
            if state in ("accepted", "finished", "notReceived", "cancelling", "uncertain"):
                return state
            if state in ("queued", "running", "cancelled", "failed", "succeeded"):
                return state
            return "unobserved" if state is None else "other"

        def failure_detail(phase, reply):
            error = reply.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if code not in (
                "CANCELLED",
                "DEADLINE_EXCEEDED",
                "EFFECT_UNCERTAIN",
                "LEASE_EXPIRED",
                "PROCESS_INTERRUPTED",
            ):
                code = "none" if code is None else "other"
            calls = {
                name: getattr(self.agent, name).call_count
                for name in ("acquire", "release", "lease_status", "query", "send")
            }
            return (
                f"{phase}: state={safe_state(reply)}, code={code}; "
                f"cancel_callback={observed}; fixture_calls={calls}"
            )

        def cancel(key, request, **options):
            if request["method"] == "segment.submit":
                observed["entered"] = True
                status = self.success("request.status", {"requestId": "cancel-before"})
                observed["request_status"] = safe_state(status)
                cancelled = self.success("operation.cancel", {"operationId": status["operationId"]})
                observed["cancel"] = safe_state(cancelled)
            return exchange(key, request, **options)

        self.agent._exchange_frame = cancel
        self.agent.lease_status.side_effect = lambda *args, **kwargs: PENDING
        admission = self.request("input.submit", submit(token), request_id="cancel-before")
        self.assertTrue(
            admission["ok"], None if admission["ok"] else failure_detail("admission", admission)
        )
        validate("urn:deskweave:message:1", admission)
        job = admission["result"]
        self.assertEqual(wait_for(self, job)["state"], "uncertain")
        self.agent.send.assert_not_called()
        self.agent.query.assert_not_called()
        self.agent.release.assert_called_once()
        self.reopen()
        result = self.success("operation.get", {"operationId": job["operationId"]})
        self.assertEqual(
            result["state"],
            "cancelled",
            None if result["state"] == "cancelled" else failure_detail("after_reopen", result),
        )
        self.agent.lease_status.assert_called_once()
        self.agent.query.assert_not_called()
        self.agent.send.assert_not_called()

    def test_committed_release_unblocks_new_agent_after_lost_acknowledgement(self):
        row = self.stage("dispatching")
        with patch(
            "deskweave.adapters.workspace.sqlite3.connect",
            partial(sqlite3.connect, factory=CommitFault),
        ):
            self.reopen()
        db = self.workspace._connection

        def released(*args, **kwargs):
            db.failure = ("uncertain", "dispatching", "accepted")
            db.read_limit = 2
            return RELEASED

        self.agent.lease_status.side_effect = released
        reply = self.request("operation.get", {"operationId": row["id"]})
        self.assertEqual(reply["error"]["code"], "STORAGE_UNAVAILABLE")
        self.assertEqual(db.failed_reads, 2)
        store = self.engine.inputs.store
        self.assertEqual(store.point(store.get(row["id"]))["cleanup"], "succeeded")
        self.agent.query.assert_not_called()

        replacement = SyntheticAgent(self.engine, self.engine.clock)
        replacement.epoch = "replacement"
        self.engine._desktop_agent = replacement
        self.assertEqual(self.get(row)["state"], "uncertain")
        self.assertEqual(replacement.lease_acquire("fresh", ["target"])["runId"], "fresh")
        replacement.lease_status.assert_not_called()
        replacement.query.assert_not_called()
        replacement.send.assert_not_called()

    def test_saved_segment_only_needs_a_matching_release(self):
        row = self.stage("settled")
        self.reopen()
        self.agent.lease_status.return_value = PENDING
        self.assertEqual(self.get(row)["state"], "uncertain")
        self.agent.lease_status.return_value = RELEASED
        self.assertEqual(self.get(row)["state"], "succeeded")
        self.agent.query.assert_not_called()
        self.agent.send.assert_not_called()
        self.agent.acquire.assert_not_called()
