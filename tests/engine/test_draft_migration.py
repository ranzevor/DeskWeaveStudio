"""Initialize format 15 atomically and preserve draft storage on restore."""

import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.draft_storage import draft_summary
from deskweave.adapters.receipts import write_receipt
from deskweave.adapters.workspace import Workspace, utc_time
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps

# Referencing tables first for constraint and reserved-object fixtures.
DRAFT_TABLES = ("draft_asset_ref", "draft_workflow_ref", "draft_tombstone", "draft")


def assert_reserved_name_rejected_before_query_reset(case):
    original = case.contents()
    case.assertEqual(original[0], 15)
    statements = []
    connect = sqlite3.connect

    def observed_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    with (
        patch("deskweave.adapters.workspace.sqlite3.connect", side_effect=observed_connect),
        case.assertRaises(DeskWeaveError) as caught,
        Workspace(case.directory),
    ):
        pass
    case.assertEqual(caught.exception.code, "STORAGE_CORRUPT")
    case.assertIn("PRAGMA user_version", statements)
    case.assertNotIn("DROP TABLE IF EXISTS query_cursor", statements)
    case.assertNotIn("DROP TABLE IF EXISTS query_snapshot", statements)
    case.assertEqual(case.contents(), original)


class DraftStorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.directory = self.root / "原件"
        self.database = self.directory / "data/workspace.db"

    def test_new_workspace_initialization_is_atomic_and_can_retry(self):
        connect = sqlite3.connect

        class Interrupted(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql.startswith(stage):
                    raise sqlite3.OperationalError("initialization interrupted")
                return result

            def commit(self):
                if stage == "commit" and self.execute("PRAGMA user_version").fetchone()[0] == 15:
                    raise sqlite3.OperationalError("initialization interrupted")
                super().commit()

        descriptor = self.directory / "workspace.json"
        published = None
        for stage in (
            "CREATE TABLE IF NOT EXISTS run",
            "CREATE TABLE IF NOT EXISTS execution_unhandled",
            "CREATE INDEX IF NOT EXISTS frame_unfinished ON frame",
            "CREATE TABLE run_input_lease",
            "CREATE UNIQUE INDEX run_effect_current",
            "CREATE TABLE pause_record",
            "CREATE INDEX resume_prepared",
            "CREATE TABLE operation",
            "CREATE TABLE asset_tombstone",
            "CREATE TABLE draft_tombstone",
            "CREATE TABLE workspace_settings",
            "INSERT INTO workspace_settings",
            "PRAGMA user_version=15",
            "commit",
        ):
            with (
                self.subTest(stage=stage),
                patch(
                    "deskweave.adapters.workspace.sqlite3.connect",
                    side_effect=lambda *args, **kwargs: connect(
                        *args, factory=Interrupted, **kwargs
                    ),
                ),
            ):
                with self.assertRaisesRegex(sqlite3.OperationalError, "initialization interrupted"):
                    Workspace(self.directory, create=True)
                if published is None:
                    published = descriptor.read_bytes()
                self.assertEqual(descriptor.read_bytes(), published)
                with closing(connect(self.database)) as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
                    self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone())
        with Workspace(self.directory) as workspace, workspace.transaction() as db:
            self.assertEqual(descriptor.read_bytes(), published)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(
                tuple(db.execute("SELECT * FROM workspace_settings").fetchone()),
                (1, 0, None, None, 0),
            )
            for name in DRAFT_TABLES:
                self.assertEqual(db.execute(f"SELECT count(*) FROM {name}").fetchone()[0], 0)
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())

    def test_current_workspace_refuses_a_replaced_draft_table(self):
        with Workspace(self.directory, create=True):
            pass
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("DROP TABLE draft")
            db.execute("CREATE VIEW DRAFT AS SELECT 1")
        before = self.database.read_bytes()
        with self.assertRaises(DeskWeaveError) as error, Workspace(self.directory):
            self.fail("Existing object was silently replaced")
        self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
        self.assertEqual(self.database.read_bytes(), before)

    def test_recovery_verifies_raw_source_receipt_and_dependency_index(self):
        from tests.engine.test_assets import trajectory
        from tests.engine.test_service import workflow
        from tests.engine.test_workspace_backup import update_database_manifest

        raw = "  {\r\n  草稿原文\r\n".encode()
        source = self.root / "备份"
        restored = self.root / "副本"
        with Workspace(self.directory, create=True) as workspace:
            asset = Assets(workspace).put(
                "line", "线条", "trajectory", io.BytesIO(dumps(trajectory()))
            )
            binding = {k: asset[k] for k in ("kind", "assetId", "assetVersion", "sha256")}
            definition = workflow("root") | {"resources": {"line": {"kind": "trajectory"}}}
            model = {
                "source": dumps(definition).decode(),
                "definition": definition,
                "dependencies": {"line": binding},
            }
            text = workspace._put_bytes(raw)
            previous = workspace._put_object(model)
            diagnostics = [{"code": "INVALID_JSON", "message": "源码尚未完成"}]
            issues = workspace._put_object(diagnostics)
            now = utc_time()
            with workspace.transaction() as db:
                db.execute(
                    "INSERT INTO draft VALUES"
                    "('root','editor','owner',1,NULL,2,?,?,1,'invalid',?,?)",
                    (text, previous, issues, now),
                )
                db.execute(
                    "INSERT INTO draft_asset_ref VALUES('root','editor',?)",
                    (asset["assetVersion"],),
                )
                row = db.execute("SELECT * FROM draft").fetchone()
                summary = draft_summary(row)
                snapshot = {
                    **{k: v for k, v in summary.items() if not k.endswith("Hash")},
                    "sourceResource": {
                        "resourceId": "original-source",
                        "mediaType": "text/plain",
                        "length": len(raw),
                        "sha256": text,
                        "expiresAt": now,
                    },
                    "lastValidModelResource": {
                        "resourceId": "original-model",
                        "mediaType": "application/json",
                        "length": len(dumps(model)),
                        "sha256": previous,
                        "expiresAt": now,
                    },
                    "diagnosticCount": 1,
                    "diagnostics": diagnostics,
                    "diagnosticsResource": None,
                }
                write_receipt(
                    db,
                    client_id="owner",
                    request_id="save",
                    method="draft.write",
                    subject_kind="draft",
                    subject_id="root",
                    authorization_ref="editor",
                    authorization_version=1,
                    payload_hash=digest("draft"),
                    result={**summary, "snapshot": snapshot},
                    created_at=now,
                )
            backup_workspace(workspace, source)

        self.assertFalse(restore_workspace(source, restored)["opened"])
        with Workspace(restored) as copy:
            self.assertEqual(copy._read_bytes(text), raw)
            self.assertEqual(copy._read_object(previous), model)
        for replacement in (
            {**snapshot, "editVersion": 3},
            {**snapshot, "sourceResource": {**snapshot["sourceResource"], "sha256": previous}},
            {**snapshot, "diagnostics": []},
        ):
            with closing(sqlite3.connect(restored / "data/workspace.db")) as db, db:
                db.execute(
                    "UPDATE command_receipt SET result=?",
                    (dumps({**summary, "snapshot": replacement}).decode(),),
                )
            with self.assertRaises(DeskWeaveError) as error, Workspace(restored):
                self.fail("Reopened a draft with a mismatched public snapshot")
            self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
        with closing(sqlite3.connect(restored / "data/workspace.db")) as db, db:
            db.execute("DELETE FROM command_receipt")
        with self.assertRaises(DeskWeaveError) as error, Workspace(restored):
            self.fail("Reopened a draft without its write receipt")
        self.assertEqual(error.exception.code, "STORAGE_CORRUPT")

        with closing(sqlite3.connect(source / "data/workspace.db")) as db, db:
            db.execute("DELETE FROM draft_asset_ref")
        update_database_manifest(source)
        target = self.root / "损坏副本"
        with self.assertRaises(DeskWeaveError) as error:
            restore_workspace(source, target)
        self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
        self.assertFalse((target / "workspace.json").exists())
