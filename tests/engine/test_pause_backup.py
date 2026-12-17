import sqlite3
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.run_commands import RunCommand
from deskweave.adapters.workspace import Workspace, register_workspace_sql
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from tests.engine import test_lease_control, test_run_lease_recovery
from tests.engine.test_draft_migration import drop_draft_tables
from tests.engine.test_run_emergency_monitor import RELEASED
from tests.engine.test_workspace_backup import (
    drop_operation_tables,
    drop_pause_tables,
    update_database_manifest,
)


def _history(db):
    tables = (
        "run",
        "run_event",
        "run_input_lease",
        "effect_intent",
        "run_effect_version",
        "pause_record",
        "resume_plan",
        "command_receipt",
    )
    return {
        table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in tables
    }


class LegacyControlBackupTests(unittest.TestCase):
    def setUp(self):
        # Exercise the real queue and interpreter without a native lease.
        case = self.case = test_run_lease_recovery.RunLeaseRecoveryTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        self.run_id = case.start()
        case.editor = case.engine.open_session("control", {"run.control", "run.read"}, local=True)
        self.root = case.directory.parent
        self.backup = self.root / "backup"

    def control(self, action, version, key):
        args = {"runId": self.run_id, "expectedControlVersion": version}
        future = self.case.engine.run_api.control(
            self.case.editor, f"run.{action}", args, key, None, lambda: None
        )
        self.assertTrue(self.case.runtime.tick())
        return RunCommand.result(future.result(timeout=2))

    def make_legacy_backup(self):
        backup_workspace(self.case.workspace, self.backup)
        self.database = self.backup / "data/workspace.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            for name in ("pause_record", "resume_plan"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {name}").fetchone()[0], 0)
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            drop_operation_tables(db)
            drop_pause_tables(db)
            db.execute("PRAGMA user_version=8")
        update_database_manifest(self.backup, storage_version=8)

    def test_legacy_queue_repeat_active_resume_and_stop_keep_their_events(self):
        first = self.control("pause", 0, "first")
        again = self.control("pause", first["controlVersion"], "again")
        self.assertEqual(first, again)
        queued = self.control("resume", again["controlVersion"], "queued")
        self.assertEqual(queued["state"], "queued")
        self.case.runtime.pump()
        active = self.case.history(self.run_id)
        self.assertEqual(active["state"], "running")
        paused = self.control("pause", active["control_version"], "paused")
        resumed = self.control("resume", paused["controlVersion"], "resumed")
        self.assertEqual(resumed["state"], "running")
        stopped = self.control("stop", resumed["controlVersion"], "stop")
        self.assertEqual(stopped["state"], "cancelled")
        terminal = self.control("stop", stopped["controlVersion"], "terminal")
        self.assertEqual(terminal, stopped)
        self.make_legacy_backup()
        original = self.database.read_bytes()
        target = self.root / "restored"
        self.assertFalse(restore_workspace(self.backup, target)["opened"])
        self.assertEqual((target / "data/workspace.db").read_bytes(), original)
        with Workspace(target) as copy:
            with copy.transaction() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
                self.assertEqual(db.execute("SELECT count(*) FROM pause_record").fetchone()[0], 0)
            with closing(Engine(copy, threaded=False)) as engine:
                client = test_run_lease_recovery.RunLeaseRecoveryTests()
                client.workspace, client.engine = copy, engine
                client.editor = engine.open_session(
                    "control", {"run.control", "run.read"}, local=True
                )
                for key, expected in (
                    ("first", first),
                    ("again", again),
                    ("queued", queued),
                    ("paused", paused),
                    ("resumed", resumed),
                    ("stop", stopped),
                    ("terminal", terminal),
                ):
                    status = client.success("request.status", {"requestId": key})
                    self.assertEqual(status["result"], expected)
        self.assertEqual(self.database.read_bytes(), original)

    def test_legacy_backups_reject_native_outcomes_and_wrong_past_states(self):
        paused = self.control("pause", 0, "pause")
        self.control("resume", paused["controlVersion"], "resume")
        self.make_legacy_backup()
        for index, result in enumerate(
            (
                {"pendingControl": "attempt"},
                {"accepted": False, "code": "TARGET_LOST", "retry": "afterQuery"},
                paused | {"state": "running"},
            )
        ):
            with self.subTest(index=index):
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute(
                        "UPDATE command_receipt SET result=? WHERE request_id='pause'",
                        (dumps(result).decode(),),
                    )
                update_database_manifest(self.backup)
                target = self.root / f"failed-{index}"
                with self.assertRaises(DeskWeaveError) as error:
                    restore_workspace(self.backup, target)
                self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
                self.assertFalse((target / "workspace.json").exists())

    def test_pause_and_stop_reject_invalid_receipts_on_live_read_and_replay(self):
        paused = self.control("pause", 0, "pause")
        self.control("stop", paused["controlVersion"], "stop")
        for action, version, raw in (
            ("pause", 0, '{"pendingControl":true}'),
            ("stop", paused["controlVersion"], '{"pendingControl":"attempt"}'),
            ("stop", paused["controlVersion"], '{"accepted":false,"code":"X","retry":"never"}'),
        ):
            with self.subTest(action=action, raw=raw):
                with self.case.workspace.transaction() as db:
                    db.execute(
                        "UPDATE command_receipt SET result=? WHERE request_id=?", (raw, action)
                    )
                status = self.case.request("request.status", {"requestId": action})
                self.assertEqual(status["error"]["code"], "STORAGE_CORRUPT")
                with self.assertRaises(DeskWeaveError) as error:
                    self.control(action, version, action)
                self.assertEqual(error.exception.code, "STORAGE_CORRUPT")


class PauseBackupTests(unittest.TestCase):
    def setUp(self):
        # The synthetic two-second grant should outlive any filesystem delay.
        wall, mono = time.time(), time.monotonic()
        clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: mono)
        for module in ("engine.run_resume", "engine.lease_control", "adapters.run_pauses"):
            self.enterContext(patch(f"deskweave.{module}.time", clock))
        lease = self.lease = test_lease_control.RunLeaseControlTests()
        self.addCleanup(lambda: self.assertTrue(lease.doCleanups()))
        lease.setUp()
        self.addCleanup(lease.tearDown)
        lease.controls.plans.clock = clock.time
        self.case = lease.case
        self.agent = lease.agent
        self.run_id = lease.run_id
        self.backup = self.case.directory.parent / "backup"
        self.restored = self.case.directory.parent / "restored"

    def confirmed(self):
        self.lease.hold()
        self.plan = self.case.success("run.resume.prepare", self.lease.args(), request_id="prepare")
        self.params = self.lease.confirmed(self.plan)
        self.assertTrue(self.plan["requiresConfirmation"])
        self.agent.register_resume_confirmation.assert_called_once()

    def resume(self, client):
        future = client.engine.run_api.control(
            client.editor, "run.resume", self.params, "continue", None, lambda: None
        )
        self.assertTrue(client.engine.runs.runtime.tick())
        return RunCommand.result(future.result(timeout=2))

    def source_history(self):
        with self.case.workspace.transaction() as db:
            return _history(db)

    def save(self):
        self.original = self.source_history()
        result = backup_workspace(self.case.workspace, self.backup)
        self.assertEqual(self.source_history(), self.original)
        manifest = loads((self.backup / result["manifestResource"]).read_bytes())
        self.assertEqual(manifest["storageVersion"], 15)
        self.assertFalse(self.restored.exists())
        restored = restore_workspace(
            self.backup,
            self.restored,
            expected_manifest_sha256=result["manifestSha256"],
        )
        self.assertIs(restored["opened"], False)
        self.assertEqual(restored["workspaceId"], self.case.workspace.id)
        self.assertFalse((self.restored / ".engine.lock").exists())
        for root in (self.backup, self.restored):
            path = (root / "data/workspace.db").resolve(strict=True)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
                self.assertEqual(_history(db), self.original)
            for item in root.rglob("*"):
                if item.is_file():
                    raw = item.read_bytes()
                    for private in (self.case.editor.id, "a" * 64, "ShiftLeft", "nextEventIndex"):
                        self.assertFalse(private.encode() in raw, item.name)
        self.assertEqual(self.source_history(), self.original)

    def open_copy(self, *, completed=False):
        source = self.source_history()
        client = test_run_lease_recovery.RunLeaseRecoveryTests()
        client.workspace = self.enterContext(Workspace(self.restored))
        # Startup recovery compares the stored expiry against the receiving Engine's clock.
        client.engine = self.enterContext(
            closing(Engine(client.workspace, clock=self.lease.controls.plans.clock, threaded=False))
        )
        client.editor = client.engine.open_session("owner", {"run.control", "run.read"}, local=True)
        if completed:
            self.assertEqual(client.history(self.run_id), self.case.history(self.run_id))
        else:
            snapshot = client.outcome(self.run_id, "interrupted", "pending")
            self.assertEqual(snapshot["resume"]["availability"], "notPaused")
            self.assertEqual(snapshot["resume"]["heldInputs"], [])
            self.assertEqual(client.association(self.run_id), ("epoch", "lease", 11, "pending"))
        self.assertIsNone(client.engine._desktop_agent)
        self.assertEqual(client.engine.runs.control.plans._pending, {})
        self.assertEqual(client.engine.runs.control._points, {})
        self.assertFalse(client.engine.has_work)
        self.assertEqual(client.engine.runs.runtime.pump(), 0)
        self.assertEqual(client.engine.runs.lifecycle.recover(), 0)
        with client.workspace.transaction() as db:
            copied = _history(db)
            self.assertEqual(copied["command_receipt"], self.original["command_receipt"])
            self.assertEqual(copied["run_input_lease"], self.original["run_input_lease"])
            if completed:
                self.assertEqual(copied, self.original)
        self.assertEqual(self.source_history(), source)
        return client

    def assert_plan(self, client, expected, request=None):
        with client.workspace.transaction() as db:
            rows = db.execute(
                "SELECT id,state,consumed_by_request,resume_attempt_id FROM resume_plan"
            )
            attempt = self.agent.resume.call_args.args[0]["resumeAttemptId"] if request else None
            self.assertEqual(
                [tuple(row) for row in rows], [(self.plan["planId"], expected, request, attempt)]
            )

    def assert_pauses(self, client, expected):
        with client.workspace.transaction() as db:
            rows = db.execute("SELECT pause_id,ended_by FROM pause_record ORDER BY control_version")
            self.assertEqual([tuple(row) for row in rows], expected)

    def assert_status(self, client, state, result):
        status = client.success("request.status", {"requestId": "continue"})
        self.assertEqual((status["state"], status["result"]), (state, result))

    def reject_modified(self, statement, *values):
        db_path = self.backup / "data/workspace.db"
        with closing(sqlite3.connect(db_path)) as db, db:
            register_workspace_sql(db)
            self.assertEqual(db.execute(statement, values).rowcount, 1)
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        raw = db_path.read_bytes()
        manifest = update_database_manifest(self.backup)
        with self.assertRaises(DeskWeaveError) as rejected:
            restore_workspace(self.backup, self.restored)
        self.assertEqual(rejected.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((self.restored / "workspace.json").exists())
        self.assertEqual(db_path.read_bytes(), raw)
        self.assertEqual((self.backup / "manifest.json").read_bytes(), manifest)

    def test_corrupt_control_outcomes_never_reach_status_or_replay(self):
        self.confirmed()
        accepted = self.resume(self.case)
        refused = {"accepted": False, "code": "TARGET_LOST", "retry": "never"}
        private = {"confirmationGrant": "private"}
        cases = [
            None,
            [],
            {},
            {"accepted": False},
            {"runId": self.run_id},
            accepted | {"controlVersion": accepted["controlVersion"] + 1, "state": "paused"},
            accepted | {"state": "paused"},
            accepted | {"accepted": 1},
            accepted | {"controlVersion": False},
            accepted | {"runId": "different"},
            accepted | private,
            refused | {"code": ""},
            refused | {"code": "x" * 81},
            refused | {"code": 1},
            refused | {"retry": []},
            refused | {"retry": "again"},
            refused | {"message": "private"},
            refused | {"details": private},
            {"pendingControl": False},
            {"pendingControl": ""},
            {"pendingControl": "unknown"},
            {"pendingControl": "attempt", **private},
        ]
        for index, bad in enumerate([*(dumps(value).decode() for value in cases), "{", b"{}"]):
            with self.subTest(index=index):
                with self.case.workspace.transaction() as db:
                    db.execute(
                        "UPDATE command_receipt SET result=? WHERE request_id='continue'", (bad,)
                    )
                self.lease.denied("request.status", {"requestId": "continue"}, "STORAGE_CORRUPT")
                with self.assertRaises(DeskWeaveError) as error:
                    self.resume(self.case)
                self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
        self.agent.resume.assert_called_once()

    def test_matching_database_hash_does_not_validate_malformed_or_future_receipts(self):
        self.confirmed()
        accepted = self.resume(self.case)
        backup_workspace(self.case.workspace, self.backup)
        sql = "UPDATE command_receipt SET result=? WHERE request_id='continue'"
        for index, bad in enumerate(
            (
                {"accepted": False},
                {"runId": self.run_id},
                accepted | {"state": "paused", "controlVersion": accepted["controlVersion"] + 1},
                accepted | {"confirmationGrant": "private"},
                {"accepted": False, "code": "TARGET_LOST", "retry": "never", "message": "private"},
            )
        ):
            with self.subTest(index=index):
                raw = dumps(bad).decode()
                with self.case.workspace.transaction() as db:
                    db.execute(sql, (raw,))
                target = self.backup.parent / f"damaged-{index}"
                with self.assertRaises(DeskWeaveError) as error:
                    backup_workspace(self.case.workspace, target)
                self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
                self.assertFalse((target / "manifest.json").exists())
                self.restored = self.backup.parent / f"restore-{index}"
                self.reject_modified(sql, raw)
        self.agent.resume.assert_called_once()

    def test_past_resume_must_match_its_state_event_after_later_transitions(self):
        self.confirmed()
        accepted = self.resume(self.case)
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.lease.monitor._poll()
        self.case.elapsed[0] += 2
        self.lease.runtime.pump()
        self.assertGreater(self.lease.state()["controlVersion"], accepted["controlVersion"])
        backup_workspace(self.case.workspace, self.backup)
        self.reject_modified(
            "UPDATE command_receipt SET result=? WHERE request_id='continue'",
            dumps(accepted | {"state": "paused"}).decode(),
        )

    def test_ended_checkpoint_must_reference_a_recorded_pause(self):
        self.lease.hold()
        version = self.lease.version
        self.lease.command("stop").result(timeout=2)
        self.assertGreater(self.lease.state()["controlVersion"], version)
        backup_workspace(self.case.workspace, self.backup)
        self.reject_modified("UPDATE pause_record SET control_version=?", version - 1)

    def test_definite_refusal_roundtrips_without_native_details(self):
        self.lease.hold(held=[], target=None)
        self.params = self.lease.args()
        self.agent.resume.side_effect = DeskWeaveError(
            "TARGET_LOST",
            "private-native-text",
            retry="afterQuery",
            details={"confirmationGrant": "private-native-grant"},
        )
        expected = {"accepted": False, "code": "TARGET_LOST", "retry": "afterQuery"}
        with self.assertRaises(DeskWeaveError) as error:
            self.resume(self.case)
        self.assertEqual(error.exception.code, "TARGET_LOST")
        self.assert_status(self.case, "finished", expected)
        self.save()
        copied = self.open_copy()
        self.assert_status(copied, "finished", expected)
        with self.assertRaises(DeskWeaveError) as replayed:
            self.resume(copied)
        self.assertEqual(
            (replayed.exception.code, replayed.exception.retry), ("TARGET_LOST", "afterQuery")
        )
        self.agent.resume.assert_called_once()

    def test_plan_receipts_are_checked_after_owner_and_client_permissions(self):
        self.confirmed()
        discard = self.lease.args(planId=self.plan["planId"])
        result = self.case.success("run.resume.discard", discard, request_id="discard")
        foreign = self.case.engine.open_session("owner", {"run.control"}, local=True)
        remote = self.case.engine.open_session("owner", {"run.control"})
        for method, key, params, receipt in (
            ("run.resume.prepare", "prepare", self.lease.args(), {"planId": self.plan["planId"]}),
            ("run.resume.discard", "discard", discard, result),
        ):
            with self.subTest(method=method):
                sql = "UPDATE command_receipt SET result=? WHERE request_id=?"
                for bad in ({}, receipt | {"confirmationGrant": "private"}):
                    with self.case.workspace.transaction() as db:
                        db.execute(sql, (dumps(bad).decode(), key))
                    self.lease.denied("request.status", {"requestId": key}, "STORAGE_CORRUPT")
                    self.lease.denied(method, params, "STORAGE_CORRUPT", request_id=key)
                for session, code in ((foreign, "RESOURCE_DENIED"), (remote, "ACCESS_DENIED")):
                    self.lease.denied("request.status", {"requestId": key}, code, session=session)
                    self.lease.denied(method, params, code, request_id=key, session=session)
                with self.case.workspace.transaction() as db:
                    db.execute(sql, (dumps(receipt).decode(), key))
        self.agent.resume.assert_not_called()

    def test_restore_matches_active_checkpoint_and_prepare_to_original_lease(self):
        self.confirmed()
        for index, change in enumerate(
            (
                "UPDATE pause_record SET generation=generation+1",
                "UPDATE pause_record SET ended_by='running'",
                'UPDATE command_receipt SET result=\'{"planId":"different"}\' '
                "WHERE request_id='prepare'",
                "UPDATE command_receipt SET result='[]' WHERE request_id='prepare'",
            )
        ):
            with self.subTest(statement=change):
                self.backup = self.case.directory.parent / f"backup-{index}"
                self.restored = self.case.directory.parent / f"restored-{index}"
                backup_workspace(self.case.workspace, self.backup)
                self.reject_modified(change)
        self.assertEqual(self.resume(self.case)["state"], "running")

    def test_restore_checks_unfinished_resume_against_consumed_request(self):
        self.confirmed()

        def pending(params):
            backup_workspace(self.case.workspace, self.backup)
            return self.agent._resume(params)

        self.agent.resume.side_effect = pending
        result = self.resume(self.case)
        self.assertEqual(result["state"], "running")
        self.reject_modified("UPDATE resume_plan SET consumed_by_request='wrong'")
        self.assert_status(self.case, "finished", result)
        self.agent.resume.assert_called_once()

    def test_restore_does_not_reactivate_a_plan_from_an_ended_pause(self):
        self.confirmed()
        self.resume(self.case)
        backup_workspace(self.case.workspace, self.backup)
        self.reject_modified(
            "UPDATE resume_plan SET state='prepared',"
            "consumed_by_request=NULL,resume_attempt_id=NULL"
        )

    def test_discard_receipt_matches_the_cancelled_plan(self):
        self.confirmed()
        result = self.case.success(
            "run.resume.discard", self.lease.args(planId=self.plan["planId"]), request_id="discard"
        )
        self.assertTrue(result["discarded"])
        self.save()
        self.restored = self.case.directory.parent / "other"
        self.reject_modified("UPDATE resume_plan SET state='expired'")
        self.assert_plan(self.case, "cancelled")
        self.agent.resume.assert_not_called()

    def test_expiry_survives_a_backup_before_the_original_pause_ends(self):
        self.lease.hold()
        self.plan = self.case.success("run.resume.prepare", self.lease.args(), request_id="prepare")
        plans = self.lease.controls.plans
        wall = plans.clock()

        def review(_):
            plans.clock = lambda: wall + 4
            return True

        with self.assertRaises(DeskWeaveError) as denied:
            self.case.engine.confirm_run_resume(self.case.editor, self.plan, review)
        self.assertEqual(denied.exception.code, "RESUME_PLAN_EXPIRED")
        plans.clock = lambda: wall
        # No status lookup, discard, further preparation or stop before backup.
        self.save()
        self.assert_plan(self.case, "expired")
        client = self.open_copy()
        self.assert_plan(client, "expired")
        self.assert_pauses(client, [("point", "interrupted")])
        self.assertEqual(self.lease.state()["state"], "paused")
        self.agent.register_resume_confirmation.assert_not_called()
        self.agent.resume.assert_not_called()

    def test_confirmed_plan_only_continues_the_original_live_run(self):
        self.confirmed()
        self.assert_plan(self.case, "prepared")
        self.save()
        client = self.open_copy()
        self.assert_pauses(client, [("point", "interrupted")])
        self.assert_plan(client, "cancelled")
        review = Mock(return_value=True)
        with self.assertRaises(DeskWeaveError) as rejected:
            client.engine.confirm_run_resume(client.editor, self.plan, review)
        self.assertEqual(rejected.exception.code, "RESOURCE_DENIED")
        review.assert_not_called()
        lookup = client.request("request.status", {"requestId": "prepare"})
        self.assertEqual(lookup["error"]["code"], "RESOURCE_DENIED")
        self.agent.resume.assert_not_called()
        self.assertEqual(self.source_history(), self.original)
        self.assertEqual(self.lease.state()["state"], "paused")
        self.assertEqual(self.resume(self.case)["state"], "running")
        self.assert_plan(self.case, "consumed", "continue")
        self.agent.resume.assert_called_once()
        self.assert_plan(client, "cancelled")
        client.outcome(self.run_id, "interrupted", "pending")

    def test_outstanding_pause_stays_uncertain_even_without_a_resume_plan(self):
        def pending(params):
            self.save()
            return self.agent._pause(params)

        self.agent.pause.side_effect = pending
        args = self.lease.args()
        future = self.case.engine.run_api.control(
            self.case.editor, "run.pause", args, "pause", None, lambda: None
        )
        self.assertTrue(self.lease.runtime.tick())
        self.assertEqual(future.result(timeout=5)["state"], "paused")
        client = self.open_copy()
        self.assertEqual(self.original["resume_plan"], [])
        status = client.success("request.status", {"requestId": "pause"})
        self.assertEqual((status["state"], status["result"]), ("uncertain", None))
        replay = client.engine.run_api.control(
            client.editor, "run.pause", args, "pause", None, lambda: None
        )
        self.assertTrue(client.engine.runs.runtime.tick())
        with self.assertRaises(DeskWeaveError) as error:
            replay.result(timeout=2)
        self.assertEqual(error.exception.code, "EFFECT_UNCERTAIN")
        self.agent.pause.assert_called_once()

    def test_consumed_plan_before_agent_reply_stays_uncertain_in_copy(self):
        self.confirmed()

        def pending(params):
            self.assert_plan(self.case, "consumed", "continue")
            with self.case.workspace.transaction() as db:
                row = db.execute(
                    "SELECT result FROM command_receipt WHERE request_id='continue'"
                ).fetchone()
                self.assertEqual(loads(row[0]), {"pendingControl": params["resumeAttemptId"]})
            self.save()
            return self.agent._resume(params)

        self.agent.resume.side_effect = pending
        result = self.resume(self.case)
        self.assertEqual(result["state"], "running")
        client = self.open_copy()
        self.assert_plan(client, "consumed", "continue")
        self.assert_pauses(client, [("point", "interrupted")])
        self.assert_status(client, "uncertain", None)
        with self.assertRaises(DeskWeaveError) as rejected:
            self.resume(client)
        self.assertEqual(rejected.exception.code, "EFFECT_UNCERTAIN")
        self.assert_status(self.case, "finished", result)
        self.agent.resume.assert_called_once()

    def test_next_pause_keeps_the_previous_resume_receipt_but_no_live_cursor(self):
        point = self.lease._timing_pause()

        def pause_again(params):
            status = {**point(5, "advanced"), "lastResumeAttemptId": params["resumeAttemptId"]}
            self.agent.lease_status.return_value = status
            return status

        self.agent.resume.side_effect = pause_again
        self.params = self.lease.args()
        result = self.resume(self.case)
        self.assertEqual(result["state"], "paused")
        self.assert_pauses(self.case, [("previous", "running"), ("advanced", None)])
        self.save()
        client = self.open_copy()
        self.assert_pauses(client, [("previous", "running"), ("advanced", "interrupted")])
        self.assert_status(client, "finished", result)
        self.assertEqual(self.resume(client), result)
        client.outcome(self.run_id, "interrupted", "pending")
        self.assertEqual(self.lease.state()["resume"]["pauseId"], "advanced")
        self.agent.resume.assert_called_once()

    def test_completed_run_keeps_settled_history_and_consumed_plan(self):
        self.confirmed()
        result = self.resume(self.case)
        self.agent.lease_release("lease", 11)
        self.agent.lease_status.return_value = {**RELEASED, "reason": "finished"}
        self.lease.monitor._poll()
        self.case.elapsed[0] += 2
        self.lease.runtime.pump()
        self.assertEqual(self.lease.state()["state"], "succeeded")
        self.save()
        client = self.open_copy(completed=True)
        self.assert_plan(client, "consumed", "continue")
        self.assert_pauses(client, [("point", "running")])
        self.assert_status(client, "finished", result)
        self.assertEqual(self.resume(client), result)
        self.assertEqual(client.history(self.run_id)["state"], "succeeded")
        self.agent.resume.assert_called_once()
