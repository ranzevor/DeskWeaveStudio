import sqlite3
from contextlib import closing
from unittest.mock import patch

from deskweave.adapters.workspace import Workspace
from deskweave.engine.run_planning import RunAccess, RunService
from deskweave.errors import DeskWeaveError
from tests.engine.test_draft_migration import DRAFT_TABLES, drop_draft_tables
from tests.engine.test_runs import definition
from tests.engine.test_service import EngineCase


class EffectMigrationTests(EngineCase):
    def setUp(self):
        super().setUp()
        self.database = self.directory / "data/workspace.db"
        value = definition()
        revision = self.save(value, request_id="save")["revision"]
        access = RunAccess("runner", "grant", 1, frozenset({"workflow.read", "run.execute"}))
        params = {
            "workflowId": value["id"],
            "revision": revision,
            "inputs": {},
            "targets": {},
            "detached": False,
        }
        runs = RunService(self.workspace)
        self.run = runs.accept(access, "first", params)["runId"]
        self.other = runs.accept(access, "second", params)["runId"]
        with self.workspace.transaction() as db:
            db.execute(
                "INSERT INTO run_input_lease VALUES(?, 'epoch', 'lease', 0, 'failed')",
                (self.run,),
            )
            db.execute(
                "INSERT INTO run_input_lease(run_id,agent_epoch) VALUES(?, 'other')",
                (self.other,),
            )

    def legacy_format(self, version):
        with self.workspace.transaction() as db:
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            db.execute("DROP TABLE object_event")
            db.execute("DROP TABLE operation")
            db.execute("DROP TABLE resume_plan")
            db.execute("DROP TABLE pause_record")
            if version == 7:
                db.execute("DROP TABLE run_effect_version")
                db.execute("DROP TABLE effect_intent")
            db.execute(f"PRAGMA user_version={version}")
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
                    "command_receipt",
                    "run",
                    "run_workflow_ref",
                    "frame",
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
        original = self.contents()
        with self.assertRaises(DeskWeaveError) as caught, Workspace(self.directory):
            pass
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.contents(), original)

    def assert_upgraded(self, previous):
        version, _, rows = self.contents()
        self.assertEqual(version, 15)
        new_tables = (
            "effect_intent",
            "run_effect_version",
            "pause_record",
            "resume_plan",
            "operation",
            "object_event",
            *DRAFT_TABLES,
            "asset_tombstone",
        )
        self.assertEqual(rows, previous | {name: [] for name in new_tables})

    def test_upgrade_preserves_runs_receipts_and_leases_without_inventing_effects(self):
        self.legacy_format(7)
        version, _, rows = self.contents()
        self.assertEqual(version, 7)
        self.assertEqual(len(rows["run_input_lease"]), 2)
        for opening in ("upgrade", "reopen"):
            with self.subTest(opening=opening), Workspace(self.directory) as workspace:
                with workspace.transaction() as db:
                    self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
                self.assert_upgraded(rows)

    def test_failed_ddl_or_commit_restores_format_seven_then_retries(self):
        self.legacy_format(7)
        original = self.contents()
        connect = sqlite3.connect

        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if stage == "ddl" and sql.startswith("CREATE UNIQUE INDEX run_effect_current"):
                    raise sqlite3.OperationalError("failed after effect index")
                return result

            def commit(self):
                if stage == "commit" and self.execute("PRAGMA user_version").fetchone()[0] == 15:
                    self.execute("SELECT segment_id FROM run_effect_version")
                    raise sqlite3.OperationalError("failed after version change")
                super().commit()

        for stage in ("ddl", "commit"):
            with self.subTest(stage=stage):
                with (
                    patch(
                        "deskweave.adapters.workspace.sqlite3.connect",
                        side_effect=lambda *args, **kwargs: connect(
                            *args, factory=FailingConnection, **kwargs
                        ),
                    ),
                    self.assertRaisesRegex(sqlite3.OperationalError, "failed after"),
                ):
                    Workspace(self.directory)
                self.assertEqual(self.contents(), original)
        with Workspace(self.directory):
            self.assert_upgraded(original[2])

    def test_older_formats_reject_existing_effect_schema_even_if_empty(self):
        self.legacy_format(8)
        with closing(sqlite3.connect(self.database)) as db:
            for version in reversed(range(8)):
                with self.subTest(version=version):
                    if version == 6:
                        db.execute("DROP TABLE run_input_lease")
                    db.execute(f"PRAGMA user_version={version}")
                    self.assert_rejected()

    def test_reserved_names_checked_before_query_tables_are_dropped(self):
        self.legacy_format(7)
        for statement, remove in (
            ("CREATE TABLE EFFECT_INTENT (id TEXT)", "DROP TABLE EFFECT_INTENT"),
            ("CREATE VIEW run_effect_version AS SELECT 1", "DROP VIEW run_effect_version"),
            (
                "CREATE INDEX effect_run_sequence ON query_cursor(token)",
                "DROP INDEX effect_run_sequence",
            ),
            (
                "CREATE TRIGGER RUN_EFFECT_CURRENT BEFORE DELETE ON query_snapshot "
                "BEGIN SELECT RAISE(IGNORE); END",
                "DROP TRIGGER RUN_EFFECT_CURRENT",
            ),
        ):
            with self.subTest(statement=statement), closing(sqlite3.connect(self.database)) as db:
                db.execute(statement)
                self.assert_rejected()
                db.execute(remove)
        with Workspace(self.directory):
            self.assertEqual(self.contents()[0], 15)

    def test_format_eight_requires_original_constraints_and_indexes(self):
        self.legacy_format(8)
        with closing(sqlite3.connect(self.database)) as db:
            schema = db.execute(
                "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL "
                "AND tbl_name IN ('effect_intent','run_effect_version') ORDER BY rowid"
            ).fetchall()
            for target, old, new in (
                ("effect_intent", " UNIQUE", ""),
                ("effect_intent", " REFERENCES run(id)", ""),
                ("effect_intent", "attempt>=1", "attempt>=0"),
                ("run_effect_version", " REFERENCES effect_intent(segment_id)", ""),
                ("run_effect_version", "PRIMARY KEY(segment_id,version)", "PRIMARY KEY(version)"),
                ("run_effect_version", "'verified'", "'accepted'"),
                ("effect_run_sequence", "run_id,sequence", "sequence,run_id"),
                ("effect_run_attempt", "node_id,attempt", "attempt,node_id"),
                ("run_effect_current", " UNIQUE", ""),
                ("run_effect_current", "IS NULL", "IS NOT NULL"),
            ):
                with self.subTest(target=target, constraint=old):
                    db.execute("DROP TABLE run_effect_version")
                    db.execute("DROP TABLE effect_intent")
                    self.assertIn(old, dict(schema)[target])
                    for name, sql in schema:
                        db.execute(sql.replace(old, new) if name == target else sql)
                    self.assert_rejected()

    def insert(self, db, segment, run):
        db.execute(
            "INSERT INTO effect_intent(segment_id,run_id,agent_epoch,lease_id,generation,"
            "payload_hash,node_id,attempt,state) "
            "VALUES(?,?,'epoch','lease',0,?,'done',1,'not_sent')",
            (segment, run, "a1" * 32),
        )

    def test_reopen_rejects_triggers_and_extra_uniqueness_but_keeps_ordinary_indexes(self):
        with self.workspace.transaction() as db:
            self.insert(db, "segment", self.run)
            db.execute("INSERT INTO run_effect_version VALUES('segment',0,'not_sent',NULL)")
            db.execute("CREATE INDEX intent_state ON effect_intent(state)")
            db.execute("CREATE INDEX history_state ON run_effect_version(state)")
        original = self.contents()
        self.legacy_format(8)
        self.assertEqual(self.contents()[0], 8)
        with patch("deskweave.adapters.workspace._STORAGE_VERSION", 7):
            self.assert_rejected("SCHEMA_UNSUPPORTED")
        for table in ("effect_intent", "run_effect_version"):
            for kind, statement in (
                ("INDEX", f"CREATE UNIQUE INDEX extra ON {table}(state)"),
                (
                    "TRIGGER",
                    f"CREATE TRIGGER extra BEFORE UPDATE ON {table} "
                    "BEGIN SELECT RAISE(IGNORE); END",
                ),
            ):
                with (
                    self.subTest(table=table, kind=kind),
                    closing(sqlite3.connect(self.database)) as db,
                ):
                    db.execute(statement)
                    self.assert_rejected()
                    db.execute(f"DROP {kind} extra")
        with Workspace(self.directory):
            self.assertEqual(self.contents(), original)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute(
                "CREATE TRIGGER effect_intent AFTER INSERT ON query_cursor BEGIN SELECT 1; END"
            )
            self.assert_rejected()

    def test_format_eight_never_recreates_a_missing_effect_table_or_index(self):
        self.legacy_format(8)
        for kind, name in (
            ("INDEX", "effect_run_sequence"),
            ("INDEX", "effect_run_attempt"),
            ("INDEX", "run_effect_current"),
            ("TABLE", "run_effect_version"),
            ("TABLE", "effect_intent"),
        ):
            with self.subTest(missing=name), closing(sqlite3.connect(self.database)) as db:
                definitions = db.execute(
                    "SELECT sql FROM sqlite_master WHERE (name=? OR tbl_name=?) "
                    "AND sql IS NOT NULL ORDER BY rowid",
                    (name, name),
                ).fetchall()
                db.execute(f"DROP {kind} {name}")
                self.assert_rejected()
                for (sql,) in definitions:
                    db.execute(sql)
        with Workspace(self.directory):
            self.assertEqual(self.contents()[0], 15)

    def test_workspace_identity_effect_fields_and_historical_intervals(self):
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.insert(db, "segment", self.run)
            with self.assertRaises(sqlite3.IntegrityError):
                self.insert(db, "segment", self.other)
            for column, invalid in {
                "segment_id": (None, "", "x" * 257, b"id", "x\x00tail"),
                "run_id": ("missing", None),
                "agent_epoch": ("", None, "x" * 257, "x\x00tail"),
                "lease_id": ("", None, "x" * 257, "x\x00tail"),
                "generation": (None, -1, 1.25, 9007199254740992),
                "payload_hash": (None, "a" * 63, "A" * 64, "g" * 64, "a" * 64 + "\x00"),
                "node_id": (None, "", "0abc", "abc.", "a" * 65, "a\x00"),
                "attempt": (None, 0, -1, 1.25),
                "target_version": ("", "x" * 257, "x\x00tail"),
                "state": (None, "accepted", "running", "paused"),
                "agent_receipt": (b"binary",),
            }.items():
                for bad in invalid:
                    with (
                        self.subTest(column=column, bad=bad),
                        self.assertRaises(sqlite3.IntegrityError),
                    ):
                        db.execute(f"UPDATE effect_intent SET {column}=?", (bad,))
            db.execute(
                "UPDATE effect_intent SET node_id=?,target_version=?,agent_receipt='{}',"
                "agent_epoch=?,lease_id=?,generation=9007199254740991",
                ("N_9-" * 16, "目" * 256, "代" * 256, "租" * 256),
            )
            self.insert(db, "段" * 256, self.other)
            for state in ("not_sent", "in_flight", "sent", "verified", "rejected", "uncertain"):
                db.execute("UPDATE effect_intent SET state=?", (state,))
            insert = "INSERT INTO run_effect_version VALUES(?,?,?,?)"
            for row in (
                ("missing", 0, "sent", None),
                ("segment", 0, "accepted", None),
                ("segment", -1, "sent", None),
                ("segment", 1.5, "sent", None),
                ("segment", 1, "sent", 1),
                ("segment", 1, "sent", 0),
                ("segment", 1, "sent", 2.5),
            ):
                with self.subTest(row=row), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(insert, row)
            db.execute(insert, ("segment", 0, "not_sent", 1))
            db.execute(insert, ("segment", 1, "uncertain", None))
            db.execute(insert, ("段" * 256, 1, "uncertain", None))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(insert, ("segment", 0, "sent", 2))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(insert, ("segment", 2, "sent", None))
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
