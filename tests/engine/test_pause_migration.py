import io
import sqlite3
from contextlib import closing
from datetime import datetime
from unittest.mock import patch

from deskweave.adapters import run_pauses
from deskweave.adapters.assets import Assets
from deskweave.adapters.run_commands import RunCommand
from deskweave.adapters.run_effects import RunEffectStore
from deskweave.adapters.run_leases import RunLeaseStore
from deskweave.adapters.run_lifecycle import RunLifecycleStore
from deskweave.adapters.workspace import Workspace, utc_time
from deskweave.domain.execution_control import validate_resume_plan
from deskweave.engine.run_planning import RunService
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads
from tests.engine import test_runs
from tests.engine.test_assets import trajectory
from tests.engine.test_draft_migration import DRAFT_TABLES, drop_draft_tables
from tests.engine.test_service import ROOT, EngineCase


class PauseMigrationTests(EngineCase):
    saved = test_runs.RunTests.saved

    def make_engine(self):
        return Engine(self.workspace, threaded=False)

    def setUp(self):
        super().setUp()
        self.database = self.directory / "data/workspace.db"

    def history(self):
        self.editor = self.engine.open_session(
            "runner",
            {"workflow.write", "workflow.read", "asset.read", "run.execute", "run.control"},
        )
        self.access = self.engine.run_access(self.editor)
        self.raw = dumps(trajectory())
        asset = Assets(self.workspace).put("line", "轨迹", "trajectory", io.BytesIO(self.raw))
        self.asset_version = asset["assetVersion"]
        value = test_runs.definition()
        value["resources"] = {"line": {"kind": "trajectory"}}
        binding = {field: asset[field] for field in ("kind", "assetId", "assetVersion", "sha256")}
        self.params = self.saved(value, {"line": binding})
        self.accepted = RunService(self.workspace).accept(self.access, "start", self.params)
        self.run_id = self.accepted["runId"]
        self.lifecycle = RunLifecycleStore(self.workspace)
        running = self.lifecycle.transition(self.run_id, "running", 0, access=self.access)
        self.context = loads((ROOT / "examples/control/context-held.json").read_bytes())
        self.pause = self.context["pauseSnapshot"]
        self.epoch = self.pause["agentEpoch"]
        lease = self.pause["leaseId"], self.pause["generation"]
        leases = RunLeaseStore(self.workspace)
        leases.reserve(self.run_id, self.epoch, None)
        leases.granted(self.run_id, self.epoch, lease, None)
        effects = RunEffectStore(self.workspace, lambda *_: None)
        segment = {"leaseId": lease[0], "generation": lease[1], "operation": {"id": "drag"}}
        sent, _ = effects.reserve(
            {**segment, "segmentId": "prior", "payloadHash": "b" * 64},
            self.epoch,
            self.run_id,
            None,
        )
        self.receipt = {
            "segmentId": "prior",
            "agentEpoch": self.epoch,
            "state": "sent",
            "cleanup": "notRequired",
        }
        effects.settle(sent, "sent", self.receipt)
        cursor = self.pause["cursor"]
        effects.reserve(
            {**segment, "segmentId": cursor["segmentId"], "payloadHash": cursor["payloadHash"]},
            self.epoch,
            self.run_id,
            None,
        )
        self.version = running["controlVersion"]
        self.pause_command = self.command("pause", self.version)

    def command(self, action, version, **params):
        return RunCommand(
            self.access,
            action,
            f"run.{action}",
            {"runId": self.run_id, "expectedControlVersion": version, **params},
            deadline=None,
            clock=self.engine.monotonic,
            authorize=lambda: None,
        )

    def pause_run(self, checkpoint):
        return self.lifecycle.transition(
            self.run_id,
            "paused",
            self.version,
            access=self.access,
            receipt=self.pause_command,
            pause=checkpoint,
        )

    def format_eight(self):
        with self.workspace.transaction() as db:
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            db.execute("DROP TABLE object_event")
            db.execute("DROP TABLE operation")
            db.execute("DROP TABLE resume_plan")
            db.execute("DROP TABLE pause_record")
            db.execute("PRAGMA user_version=8")
        self.workspace.close()

    def contents(self):
        with closing(sqlite3.connect(self.database)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            schema = db.execute(
                "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
            ).fetchall()
            tables = {name for kind, name, _ in schema if kind == "table"}
            rows = {
                table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in (
                    "workflow",
                    "revision",
                    "revision_asset_ref",
                    "asset",
                    "asset_version",
                    "blob_chunk",
                    "command_receipt",
                    "run",
                    "frame",
                    "run_workflow_ref",
                    "run_asset_ref",
                    "run_event",
                    "run_catalog_version",
                    "run_frame_version",
                    "run_metrics",
                    "run_input_lease",
                    "effect_intent",
                    "run_effect_version",
                    "pause_record",
                    "resume_plan",
                    "operation",
                    "object_event",
                    *DRAFT_TABLES,
                    "asset_tombstone",
                )
                if table in tables
            }
            return version, schema, rows

    def assert_rejected(self, code="STORAGE_CORRUPT"):
        before = self.contents()
        with self.assertRaises(DeskWeaveError) as caught, Workspace(self.directory):
            pass
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.contents(), before)

    def test_upgrade_preserves_history_without_inventing_a_live_pause(self):
        self.history()
        paused = self.pause_run(None)
        # The run pins the previous workflow revision and trajectory version.
        self.saved(test_runs.definition(), base=self.params["revision"])
        Assets(self.workspace).put(
            "line",
            "轨迹",
            "trajectory",
            io.BytesIO(dumps(trajectory(5))),
            expected_version=self.asset_version,
        )
        self.format_eight()
        version, _, before = self.contents()
        self.assertEqual(version, 8)
        self.assertEqual(len(before["revision"]), 2)
        self.assertEqual(len(before["asset_version"]), 2)
        self.assertEqual(before["run_asset_ref"], [(self.run_id, self.asset_version)])
        self.assertNotIn("pause_record", before)
        self.assertNotIn("resume_plan", before)
        for phase in ("upgrade", "reopen"):
            with self.subTest(phase=phase), Workspace(self.directory) as workspace:
                version, _, rows = self.contents()
                self.assertEqual(version, 15)
                self.assertEqual(
                    rows,
                    before
                    | {
                        "pause_record": [],
                        "resume_plan": [],
                        "operation": [],
                        "object_event": [],
                        "asset_tombstone": [],
                        **{name: [] for name in DRAFT_TABLES},
                    },
                )
                self.assertEqual(
                    RunService(workspace).accept(self.access, "start", self.params), self.accepted
                )
                _, raw = Assets(workspace).read_range(self.asset_version, 0, len(self.raw))
                self.assertEqual(raw, self.raw)
                with workspace.transaction() as db:
                    self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
                    self.assertEqual(
                        self.pause_command.replay(db, workspace.check_deadline), paused
                    )
        with patch("deskweave.adapters.workspace._STORAGE_VERSION", 8):
            self.assert_rejected("SCHEMA_UNSUPPORTED")
        with Workspace(self.directory) as workspace:
            lifecycle = RunLifecycleStore(workspace)
            self.assertEqual(lifecycle.recover(), 1)
            self.assertEqual(lifecycle.read(self.run_id)["state"], "interrupted")
            _, _, recovered = self.contents()
            self.assertEqual(recovered["pause_record"], [])
            self.assertEqual(recovered["resume_plan"], [])
            self.assertEqual(recovered["command_receipt"], before["command_receipt"])

    def test_format_eight_rolls_back_partial_ddl_and_commit_then_retries(self):
        self.history()
        self.pause_run(None)
        self.format_eight()
        original = self.contents()
        connect = sqlite3.connect

        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql.startswith(stage):
                    raise sqlite3.OperationalError("migration interrupted")
                return result

            def commit(self):
                if stage == "commit" and self.execute("PRAGMA user_version").fetchone()[0] == 15:
                    raise sqlite3.OperationalError("migration interrupted")
                super().commit()

        for stage in ("CREATE TABLE pause_record", "CREATE INDEX resume_prepared", "commit"):
            with self.subTest(stage=stage):
                with (
                    patch(
                        "deskweave.adapters.workspace.sqlite3.connect",
                        side_effect=lambda *args, **kwargs: connect(
                            *args, factory=FailingConnection, **kwargs
                        ),
                    ),
                    self.assertRaisesRegex(sqlite3.OperationalError, "migration interrupted"),
                ):
                    Workspace(self.directory)
                self.assertEqual(self.contents(), original)
        with Workspace(self.directory):
            version, _, rows = self.contents()
            self.assertEqual(version, 15)
            self.assertEqual(
                rows,
                original[2]
                | {
                    "pause_record": [],
                    "resume_plan": [],
                    "operation": [],
                    "object_event": [],
                    "asset_tombstone": [],
                    **{name: [] for name in DRAFT_TABLES},
                },
            )

    def test_reserved_objects_are_rejected_before_their_query_tables_can_be_dropped(self):
        self.format_eight()
        for statement, drop in (
            ("CREATE TABLE PAUSE_RECORD(id TEXT)", "DROP TABLE PAUSE_RECORD"),
            ("CREATE VIEW Resume_Plan AS SELECT 1", "DROP VIEW Resume_Plan"),
            ("CREATE INDEX pause_current ON query_cursor(token)", "DROP INDEX pause_current"),
            (
                "CREATE TRIGGER RESUME_PREPARED BEFORE DELETE ON query_snapshot "
                "BEGIN SELECT RAISE(IGNORE); END",
                "DROP TRIGGER RESUME_PREPARED",
            ),
        ):
            with self.subTest(statement=statement), closing(sqlite3.connect(self.database)) as db:
                db.execute(statement)
                self.assert_rejected()
                db.execute(drop)
        with Workspace(self.directory):
            self.assertEqual(self.contents()[0], 15)

    def test_format_nine_refuses_missing_objects_or_weakened_constraints(self):
        with self.workspace.transaction() as db:
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            db.execute("DROP TABLE object_event")
            db.execute("DROP TABLE operation")
            db.execute("PRAGMA user_version=9")
        self.workspace.close()
        with closing(sqlite3.connect(self.database)) as db:
            schema = db.execute(
                "SELECT name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL "
                "AND tbl_name IN ('pause_record','resume_plan') ORDER BY rowid"
            ).fetchall()
            missing = [
                (name, None, None)
                for name in ("pause_record", "pause_current", "resume_plan", "resume_prepared")
            ]
            self.assertEqual({name for name, _, _ in schema}, {name for name, _, _ in missing})
            changed = [
                ("pause_record", " REFERENCES run(id)", ""),
                ("pause_record", "length(checkpoint_hash)=64", "length(checkpoint_hash)<=64"),
                ("pause_record", "BETWEEN 0 AND 9007199254740991", ">=0"),
                ("pause_current", " UNIQUE", ""),
                ("pause_current", "IS NULL", "IS NOT NULL"),
                ("resume_plan", "PRIMARY KEY", ""),
                ("resume_plan", "'prepared'", "'accepted'"),
                ("resume_plan", "resume_attempt_id IS NULL", "1=1"),
                ("resume_plan", "REFERENCES pause_record", "REFERENCES other"),
                ("resume_prepared", " WHERE state='prepared'", ""),
            ]
            for target, old, new in missing + changed:
                with self.subTest(target=target, constraint=old):
                    db.execute("DROP TABLE IF EXISTS resume_plan")
                    db.execute("DROP TABLE IF EXISTS pause_record")
                    for name, table, sql in schema:
                        if old is None and target in (name, table):
                            continue
                        if name == target:
                            self.assertIn(old, sql)
                            sql = sql.replace(old, new)
                        db.execute(sql)
                    self.assert_rejected()

    def test_reopen_preserves_nonunique_indexes_but_rejects_extra_constraints_and_triggers(self):
        self.workspace.close()
        for table in ("pause_record", "resume_plan"):
            with closing(sqlite3.connect(self.database)) as db:
                db.execute(f"CREATE INDEX by_{table} ON {table}(run_id)")
                for statement, drop in (
                    (f"CREATE UNIQUE INDEX extra ON {table}(run_id)", "DROP INDEX extra"),
                    (
                        f"CREATE TRIGGER extra BEFORE UPDATE ON {table} "
                        "BEGIN SELECT RAISE(IGNORE); END",
                        "DROP TRIGGER extra",
                    ),
                ):
                    with self.subTest(statement=statement):
                        db.execute(statement)
                        self.assert_rejected()
                        db.execute(drop)
        before = self.contents()
        with Workspace(self.directory):
            self.assertEqual(self.contents(), before)

    def test_mismatched_lease_or_segment_rolls_back_pause_event_and_command(self):
        self.history()
        before = self.contents()
        for delta, expected in (
            ({"generation": self.pause["generation"] + 1}, "LEASE_EXPIRED"),
            ({"cursor": {**self.pause["cursor"], "payloadHash": "0" * 64}}, "EFFECT_UNCERTAIN"),
            (
                {"cursor": {**self.pause["cursor"], "segmentId": "prior", "payloadHash": "b" * 64}},
                "EFFECT_UNCERTAIN",
            ),
        ):
            with self.subTest(change=delta):
                with self.assertRaises(DeskWeaveError) as caught:
                    self.pause_run({**self.pause, **delta})
                self.assertEqual(caught.exception.code, expected)
                self.assertEqual(self.contents(), before)
        self.assertEqual(self.pause_run(self.pause)["state"], "paused")

    def prepare(self, identity, lifetime):
        context = {**self.context, "runId": self.run_id, "controlVersion": self.version + 1}
        expires = datetime.fromisoformat(context["preparedAt"]).timestamp() + lifetime
        fields = {
            **context["resumePlan"],
            "planId": identity,
            "runId": self.run_id,
            "controlVersion": context["controlVersion"],
            "expiresAt": utc_time(expires),
        }
        body = {
            key: value
            for key, value in fields.items()
            if key not in {"planHash", "requiresConfirmation", "planId"}
        }
        fields["planHash"] = digest({**body, "checkpointHash": self.pause["checkpointHash"]})
        validate_resume_plan(fields, {**context, "resumePlan": fields})
        with self.workspace.transaction() as db:
            run_pauses.prepare(db, fields, self.pause["checkpointHash"], digest("host"), expires)
        return fields

    def consume(self, db, plan):
        run_pauses.consume(
            db,
            plan,
            self.pause["checkpointHash"],
            digest("host"),
            "resume",
            "attempt",
            datetime.fromisoformat(self.context["now"]).timestamp(),
        )

    def test_recovery_cancels_live_plans_expires_due_ones_and_never_retries_consumed_plans(self):
        self.history()
        self.pause_run(self.pause)
        self.prepare("pending", 60)
        self.prepare("due", 30)
        plan = self.prepare("used", 45)
        with self.workspace.transaction() as db:
            self.consume(db, plan)
        before = self.contents()[2]
        self.workspace.close()
        # The process stopped after reserving the attempt but before recording a result.
        at_expiry = datetime.fromisoformat(self.context["preparedAt"]).timestamp() + 30
        with Workspace(self.directory) as workspace, patch.object(run_pauses, "time") as clock:
            clock.time.return_value = at_expiry
            lifecycle = RunLifecycleStore(workspace)
            self.assertEqual(lifecycle.recover(), 1)
            self.assertEqual(lifecycle.recover(), 0)
            row = lifecycle.read(self.run_id)
            self.assertEqual((row["state"], row["cleanup"]), ("interrupted", "pending"))
            with workspace.transaction() as db:
                self.assertEqual(
                    db.execute("SELECT ended_by FROM pause_record").fetchone()[0], "interrupted"
                )
                states = db.execute(
                    "SELECT id,state,consumed_by_request,resume_attempt_id "
                    "FROM resume_plan ORDER BY id"
                )
                self.assertEqual(
                    [tuple(row) for row in states],
                    [
                        ("due", "expired", None, None),
                        ("pending", "cancelled", None, None),
                        ("used", "consumed", "resume", "attempt"),
                    ],
                )
                with self.assertRaises(DeskWeaveError) as refused:
                    self.consume(db, plan)
                self.assertEqual(refused.exception.code, "REVISION_CONFLICT")
                self.assertFalse(run_pauses.invalidate(db, "used", digest("host")))
            effects = RunEffectStore(workspace, lambda *_: None)
            self.assertEqual(effects.lookup("prior", None).receipt(), self.receipt)
            self.assertEqual(
                effects.lookup(self.pause["cursor"]["segmentId"], None).state, "uncertain"
            )
            after = self.contents()[2]
            for table in ("run_input_lease", "command_receipt"):
                self.assertEqual(after[table], before[table])
        with Workspace(self.directory) as workspace:
            self.assertEqual(RunLifecycleStore(workspace).recover(), 0)
            self.assertEqual(self.contents()[2], after)

    def test_resume_persists_only_bindings_and_replays_the_original_receipt(self):
        self.history()
        paused = self.pause_run(self.pause)
        plan = self.prepare("approved", 60)
        with self.workspace.transaction() as db:
            self.consume(db, plan)
            with self.assertRaises(DeskWeaveError) as refused:
                self.consume(db, plan)
            self.assertEqual(refused.exception.code, "RESOURCE_DENIED")
        command = self.command(
            "resume",
            paused["controlVersion"],
            resumePlanId=plan["planId"],
            confirmationGrant=self.context["registeredGrant"],
        )
        resumed = self.lifecycle.transition(
            self.run_id, "running", paused["controlVersion"], access=self.access, receipt=command
        )
        self.workspace.close()
        with Workspace(self.directory) as workspace:
            with workspace.transaction() as db:
                self.assertEqual(command.replay(db, workspace.check_deadline), resumed)
                pause = dict(db.execute("SELECT * FROM pause_record").fetchone())
                stored = dict(db.execute("SELECT * FROM resume_plan").fetchone())
            binding = {
                "run_id": self.run_id,
                "control_version": paused["controlVersion"],
                "pause_id": self.pause["pauseId"],
            }
            self.assertEqual(
                pause,
                {
                    **binding,
                    "ended_by": "running",
                    "agent_epoch": self.epoch,
                    "lease_id": self.pause["leaseId"],
                    "generation": self.pause["generation"],
                    "checkpoint_hash": self.pause["checkpointHash"],
                    "held_inputs_hash": self.pause["heldInputsHash"],
                    "target_state_hash": self.pause["targetStateHash"],
                    "input_target_hash": digest(self.pause["inputTargetToken"]),
                    "expires_at": self.pause["expiresAt"],
                },
            )
            self.assertEqual(
                stored,
                {
                    **binding,
                    "id": plan["planId"],
                    "restore_target_hash": pause["input_target_hash"],
                    "plan_hash": plan["planHash"],
                    "owner_hash": digest("host"),
                    "state": "consumed",
                    "expires_at": datetime.fromisoformat(plan["expiresAt"]).timestamp(),
                    "consumed_by_request": "resume",
                    "resume_attempt_id": "attempt",
                },
            )
            persisted = str(self.contents()[2])
            for value in (
                self.context["registeredGrant"],
                self.pause["inputTargetToken"],
                "nextEventIndex",
                "remainingDelayUs",
                "pointerToRestore",
                "confirmationGrant",
            ):
                self.assertNotIn(value, persisted)
