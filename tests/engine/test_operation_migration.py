import sqlite3
import unittest
import uuid
from contextlib import closing
from unittest.mock import patch

from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.backup_operations import OperationStore
from deskweave.adapters.backup_snapshot import references
from deskweave.adapters.workspace import Workspace, utc_time
from deskweave.engine.run_planning import RunService
from deskweave.errors import DeskWeaveError
from deskweave.json import digest
from tests.engine import test_pause_migration
from tests.engine.test_draft_migration import DRAFT_TABLES, drop_draft_tables
from tests.engine.test_workspace_backup import (
    drop_operation_tables,
    update_database_manifest,
    use_legacy_operations,
)


class OperationMigrationTests(unittest.TestCase):
    def setUp(self):
        case = self.case = test_pause_migration.PauseMigrationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        self.database = case.database

    def format_nine(self):
        case = self.case
        case.history()
        self.paused = case.pause_run(case.pause)
        case.prepare("pending", 60)
        used = case.prepare("used", 45)
        with case.workspace.transaction() as db:
            case.consume(db, used)
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            drop_operation_tables(db)
            db.execute("PRAGMA user_version=9")
        case.workspace.close()
        version, schema, rows = case.contents()
        self.assertEqual(version, 9)
        self.assertEqual(len(rows["pause_record"]), 1)
        self.assertEqual(len(rows["resume_plan"]), 2)
        self.assertFalse({"operation", "object_event"} & rows.keys())
        return version, schema, rows

    def assert_upgraded(self, original):
        case = self.case
        with Workspace(case.directory) as workspace:
            version, _, rows = case.contents()
            self.assertEqual(version, 14)
            self.assertEqual(
                rows,
                original[2]
                | {"operation": [], "object_event": [], "asset_tombstone": []}
                | {name: [] for name in DRAFT_TABLES},
            )
            self.assertEqual(
                RunService(workspace).accept(case.access, "start", case.params), case.accepted
            )
            with workspace.transaction() as db:
                self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall()[0][0], "ok")
                self.assertEqual(
                    case.pause_command.replay(db, workspace.check_deadline), self.paused
                )

    def test_upgrading_format_nine_preserves_controls_and_never_invents_operations(self):
        original = self.format_nine()
        self.assert_upgraded(original)
        with patch("deskweave.adapters.workspace._STORAGE_VERSION", 9):
            self.case.assert_rejected("SCHEMA_UNSUPPORTED")
        self.assert_upgraded(original)

    def assert_rolls_back(self, original, stages):
        connect = sqlite3.connect

        class Interrupted(sqlite3.Connection):
            def execute(self, sql, *args):
                cursor = super().execute(sql, *args)
                if sql.startswith(stage):
                    raise sqlite3.OperationalError("migration interrupted")
                return cursor

            def commit(self):
                if stage == "commit" and self.execute("PRAGMA user_version").fetchone()[0] == 14:
                    raise sqlite3.OperationalError("migration interrupted")
                super().commit()

        for stage in (*stages, "PRAGMA user_version=14", "commit"):
            with self.subTest(stage=stage):
                with (
                    patch(
                        "deskweave.adapters.workspace.sqlite3.connect",
                        side_effect=lambda *args, **kwargs: connect(
                            *args, factory=Interrupted, **kwargs
                        ),
                    ),
                    self.assertRaisesRegex(sqlite3.OperationalError, "migration interrupted"),
                ):
                    Workspace(self.case.directory)
                self.assertEqual(self.case.contents(), original)

    def test_migration_and_version_change_roll_back_together_and_can_retry(self):
        original = self.format_nine()
        self.assert_rolls_back(
            original,
            ("CREATE TABLE operation", "CREATE INDEX operation_state", "CREATE TABLE object_event"),
        )
        self.assert_upgraded(original)

    def test_format_thirteen_preserves_backup_jobs_events_indexes_and_receipts(self):
        case = self.case
        session = case.engine.open_session("owner", {"workspace.manage"}, local=True)
        store = OperationStore(case.workspace)
        with store.write() as tx:
            row = tx.create(session, "queued", digest("request"), digest("output"))
        with store.write() as tx:
            row = tx.move(row, "running", stage="copying")
        saved = store.snapshot(row)
        root = case.directory.parent
        source, target = root / "backup", root / "restored"
        backup_workspace(case.workspace, source)
        with closing(sqlite3.connect(source / "data/workspace.db")) as db, db:
            use_legacy_operations(db)
            db.execute("CREATE INDEX owner_lookup ON operation(owner_client_id)")
            db.execute("PRAGMA user_version=13")
        update_database_manifest(source, storage_version=13)
        self.assertFalse(restore_workspace(source, target)["opened"])
        original = (source / "data/workspace.db").read_bytes()
        self.assertEqual((target / "data/workspace.db").read_bytes(), original)
        with Workspace(target) as restored, restored.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 14)
            self.assertIsNotNone(
                db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_lookup'").fetchone()
            )
            self.assertEqual(db.execute("SELECT count(*) FROM object_event").fetchone()[0], 2)
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            upgraded = OperationStore(restored)
            job = upgraded.read(db, row["id"])
            self.assertEqual(job, row)
            self.assertEqual(upgraded.snapshot(job), saved)
            self.assertEqual(
                upgraded.replay(db, session, "queued", "workspace.backup", row["params_hash"])[
                    "operationId"
                ],
                row["id"],
            )
        self.assertEqual((source / "data/workspace.db").read_bytes(), original)
        with patch("deskweave.adapters.workspace._STORAGE_VERSION", 13):
            with self.assertRaises(DeskWeaveError) as error, Workspace(target):
                self.fail("Opened a newer operation format")
            self.assertEqual(error.exception.code, "SCHEMA_UNSUPPORTED")

        with case.workspace.transaction() as db:
            use_legacy_operations(db)
            db.execute("PRAGMA user_version=13")
        case.workspace.close()
        self.assert_rolls_back(
            case.contents(),
            (
                "DROP TABLE main.operation",
                "INSERT INTO operation(",
                "CREATE INDEX operation_asset_target",
            ),
        )
        with Workspace(case.directory) as reopened:
            self.assertEqual(OperationStore(reopened).get(row["id"]), row)

    def test_format_thirteen_rolls_back_invalid_jobs_and_orphaned_events(self):
        case = self.case
        session = case.engine.open_session("owner", {"workspace.manage"}, local=True)
        with OperationStore(case.workspace).write() as tx:
            row = tx.create(session, "queued", digest("request"), digest("output"))
        with case.workspace.transaction() as db:
            use_legacy_operations(db)
            db.execute("PRAGMA user_version=13")
        case.workspace.close()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE operation SET backup_id='damaged'")
            db.commit()
            case.assert_rejected()
            db.execute("UPDATE operation SET backup_id=?", (row["backup_id"],))
            db.execute("UPDATE object_event SET object_id=?", (uuid.uuid4().hex,))
            db.commit()
            case.assert_rejected()

    def test_format_thirteen_refuses_reserved_names_and_extra_write_constraints(self):
        with self.case.workspace.transaction() as db:
            use_legacy_operations(db)
            db.execute("PRAGMA user_version=13")
        self.case.workspace.close()
        with closing(sqlite3.connect(self.database)) as db:
            for sql, undo in (
                (
                    "CREATE INDEX operation_asset_target ON operation(owner_client_id)",
                    "DROP INDEX operation_asset_target",
                ),
                ("CREATE UNIQUE INDEX extra ON operation(output_ref)", "DROP INDEX extra"),
                (
                    "CREATE TABLE extra(id TEXT REFERENCES operation(id) ON DELETE CASCADE)",
                    "DROP TABLE extra",
                ),
            ):
                with self.subTest(sql=sql):
                    db.execute(sql)
                    self.case.assert_rejected()
                    db.execute(undo)

    def test_format_nine_rejects_reserved_names_before_rebuilding_queries(self):
        original = self.format_nine()
        for sql, undo in (
            ("CREATE TABLE OPERATION (id TEXT)", "DROP TABLE OPERATION"),
            ("CREATE VIEW Object_Event AS SELECT 1", "DROP VIEW Object_Event"),
            ("CREATE INDEX operation_state ON query_cursor(token)", "DROP INDEX operation_state"),
            (
                "CREATE TRIGGER OPERATION BEFORE DELETE ON query_snapshot "
                "BEGIN SELECT RAISE(IGNORE); END",
                "DROP TRIGGER OPERATION",
            ),
        ):
            with self.subTest(sql=sql), closing(sqlite3.connect(self.database)) as db:
                db.execute(sql)
                self.case.assert_rejected()
                db.execute(undo)
        self.assert_upgraded(original)

    def test_format_ten_rejects_missing_objects_and_altered_ddl_without_repair(self):
        with self.case.workspace.transaction() as db:
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            use_legacy_operations(db)
            db.execute("PRAGMA user_version=10")
        self.case.workspace.close()
        with closing(sqlite3.connect(self.database)) as db:
            schema = db.execute(
                "SELECT name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL "
                "AND tbl_name IN ('operation','object_event') ORDER BY rowid"
            ).fetchall()
            self.assertEqual(
                {name for name, _, _ in schema}, {"operation", "object_event", "operation_state"}
            )
            cases = [(name, None, None) for name, _, _ in schema] + [
                ("operation", " UNIQUE", ""),
                ("operation", "length(checkpoint_hash)=64", "length(checkpoint_hash)<=64"),
                ("operation", "state='succeeded'", "state='failed'"),
                ("operation_state", "(state,id)", "(id,state)"),
                ("object_event", " REFERENCES operation(id)", ""),
                ("object_event", "PRIMARY KEY(scope,object_id,seq)", "PRIMARY KEY(scope,seq)"),
            ]
            for target, old, new in cases:
                with self.subTest(target=target, clause=old):
                    db.execute("DROP TABLE IF EXISTS object_event")
                    db.execute("DROP TABLE IF EXISTS operation")
                    for name, table, sql in schema:
                        if old is None and target in (name, table):
                            continue
                        if name == target:
                            self.assertIn(old, sql)
                            sql = sql.replace(old, new)
                        db.execute(sql)
                    self.case.assert_rejected()

    def test_reopen_retains_lookup_indexes_but_rejects_triggers_and_extra_uniqueness(self):
        self.case.workspace.close()
        for name, column in (("operation", "state"), ("object_event", "kind")):
            for statement, undo in (
                (f"CREATE UNIQUE INDEX extra ON {name}({column})", "DROP INDEX extra"),
                (
                    f"CREATE TRIGGER extra BEFORE UPDATE ON {name} BEGIN SELECT RAISE(IGNORE); END",
                    "DROP TRIGGER extra",
                ),
            ):
                with self.subTest(sql=statement), closing(sqlite3.connect(self.database)) as db:
                    db.execute(statement)
                    self.case.assert_rejected()
                    db.execute(undo)
            with closing(sqlite3.connect(self.database)) as db:
                db.execute(f"CREATE INDEX lookup_{column} ON {name}({column})")
        original = self.case.contents()
        with Workspace(self.case.directory):
            self.assertEqual(self.case.contents(), original)


class OperationSchemaTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.execute("PRAGMA foreign_keys=ON")
        Workspace._initialize_storage(self.db)
        self.now = utc_time()

    def insert(self, **values):
        row = {
            "id": uuid.uuid4().hex,
            "method": "workspace.backup",
            "workspace_id": "workspace",
            "owner_client_id": "owner",
            "authorization_ref": "grant-reference",
            "authorization_version": 1,
            "params_hash": digest("params"),
            "backup_id": uuid.uuid4().hex,
            "output_ref": digest("destination"),
            "state": "queued",
            "state_version": 1,
            "effect_stage": "queued",
            "checkpoint_hash": digest("checkpoint"),
            "result_hash": None,
            "error_hash": None,
            "cancel_requested_at": None,
            "created_at": self.now,
            "finished_at": None,
        }
        row.update(values)
        self.db.execute(
            "INSERT INTO operation(" + ",".join(row) + ") VALUES(:" + ",:".join(row) + ")", row
        )
        return row

    def test_snapshot_references_only_stored_documents_and_deduplicates_shared_payloads(self):
        first = self.insert(
            state="succeeded",
            effect_stage="published",
            result_hash=digest("result"),
            finished_at=self.now,
        )
        self.insert(state="uncertain", effect_stage="publishing", error_hash=digest("error"))
        event = ("operation", first["id"], 1, "operation.state.changed", digest("event"), self.now)
        self.db.execute("INSERT INTO object_event VALUES(?,?,?,?,?,?)", event)
        self.assertCountEqual(
            references(self.db),
            [(digest(key), None, 1) for key in ("checkpoint", "result", "error", "event")],
        )

    def test_operation_enforces_scoped_ids_versions_and_terminal_references(self):
        queued = self.insert()
        for field, value in (
            ("id", queued["id"]),
            ("id", "0" * 32),
            ("backup_id", queued["backup_id"]),
            ("backup_id", uuid.uuid4().hex + "\x00"),
            ("owner_client_id", ""),
            ("authorization_ref", "x\x00tail"),
            ("authorization_version", 0),
            ("params_hash", "g" * 64),
            ("output_ref", "a" * 63),
            ("method", "workspace.restore"),
            ("state_version", 1.1),
            ("state", "accepted"),
            ("state", "succeeded"),
            ("state", "failed"),
            ("state", "uncertain"),
            ("effect_stage", "complete"),
            ("checkpoint_hash", "a" * 64 + "\x00"),
            ("result_hash", digest("result")),
            ("error_hash", digest("error")),
            ("created_at", "invalid"),
            ("finished_at", self.now),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(sqlite3.IntegrityError):
                self.insert(**{field: value})
        for state in ("failed", "cancelled"):
            with self.subTest(state=state):
                self.insert(state=state, error_hash=digest("error"), finished_at=self.now)
                with self.assertRaises(sqlite3.IntegrityError):
                    self.insert(state=state, error_hash=digest("error"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert(state="uncertain", error_hash=digest("error"), finished_at=self.now)

    def test_input_columns_are_exclusive_and_intents_are_scoped_to_the_owner(self):
        def prepare(**values):
            defaults = {
                "method": "input.submit",
                "run_id": uuid.uuid4().hex,
                "intent_id": uuid.uuid4().hex,
                "segment_id": uuid.uuid4().hex,
                "backup_id": None,
                "output_ref": None,
            }
            return self.insert(**(defaults | values))

        queued = prepare()
        prepare(owner_client_id="other", intent_id=queued["intent_id"])
        for field, value in (
            ("run_id", queued["run_id"]),
            ("segment_id", queued["segment_id"]),
            ("intent_id", queued["intent_id"]),
            ("intent_id", "bad\x00id"),
            ("run_id", None),
            ("segment_id", "bad"),
            ("asset_version", "missing"),
            ("backup_id", uuid.uuid4().hex),
            ("output_ref", digest("destination")),
            ("effect_stage", "copying"),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(sqlite3.IntegrityError):
                prepare(**{field: value})
        for values in (
            {"intent_id": "input"},
            {"backup_id": None},
            {"output_ref": None},
            {"effect_stage": "leased"},
        ):
            with self.subTest(fields=values), self.assertRaises(sqlite3.IntegrityError):
                self.insert(**values)

    def test_events_require_an_existing_operation_and_unique_positive_sequence(self):
        identity = self.insert()["id"]
        row = ["operation", identity, 1, "operation.state.changed", digest("event"), self.now]
        sql = "INSERT INTO object_event VALUES(?,?,?,?,?,?)"
        self.db.execute(sql, row)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(sql, row)
        for field, value in (
            (0, "run"),
            (1, uuid.uuid4().hex),
            (2, 0),
            (2, 2.1),
            (3, "run.state.changed"),
            (4, "x"),
            (5, ""),
        ):
            # Change the sequence so failure cannot be masked by the first primary key.
            changed = list(row)
            changed[2] = 2
            changed[field] = value
            with self.subTest(field=field), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql, changed)
        self.assertIsNone(self.db.execute("PRAGMA foreign_key_check").fetchone())
