import io
import sqlite3
from contextlib import closing
from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps
from tests.engine import test_backup_jobs
from tests.engine.test_assets import trajectory
from tests.engine.test_draft_migration import drop_draft_tables
from tests.engine.test_service import EngineCase
from tests.engine.test_workspace_backup import update_database_manifest, use_legacy_operations


class AssetMigrationTests(test_backup_jobs.BackupCase):
    def put(self, asset_id="line", *, base=None, x=1):
        return Assets(self.workspace).put(
            asset_id, "线条", "trajectory", io.BytesIO(dumps(trajectory(x))), expected_version=base
        )

    def format_ten(self, *, occupied=False):
        self.engine.close()
        database = self.directory / "data/workspace.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("BEGIN")
            db.execute("DROP TABLE workspace_settings")
            drop_draft_tables(db)
            db.execute("DROP TABLE asset_tombstone")
            use_legacy_operations(db)
            db.execute("PRAGMA user_version=10")
            if occupied:
                db.execute("CREATE VIEW ASSET_TOMBSTONE AS SELECT 1")
        return database

    def test_format_ten_rollback_and_retry_preserve_versions_and_completed_operations(self):
        old = self.put()
        head = self.put(base=old["assetVersion"], x=2)
        operation = self.start()["operationId"]
        self.idle()
        completed = self.get(operation)
        self.assertEqual(completed["state"], "succeeded")
        database = self.format_ten()
        before = database.read_bytes()
        connect = sqlite3.connect

        class Interrupted(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql.startswith(stage):
                    raise sqlite3.OperationalError("migration interrupted")
                return result

            def commit(self):
                if stage == "commit" and self.execute("PRAGMA user_version").fetchone()[0] == 15:
                    raise sqlite3.OperationalError("migration interrupted")
                super().commit()

        for stage in ("CREATE TABLE asset_tombstone", "PRAGMA user_version=15", "commit"):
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
                    Workspace(self.directory)
                self.assertEqual(database.read_bytes(), before)

        self.workspace = Workspace(self.directory)
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertIsNone(db.execute("SELECT 1 FROM asset_tombstone").fetchone())
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
        self.engine = self.make_engine()
        self.editor = self.connect()
        self.assertEqual(self.get(operation), completed)
        self.assertEqual(self.status()["result"]["operationId"], operation)
        for item in (old, head):
            row = Assets(self.workspace).get(item["assetVersion"])
            self.assertEqual(row["content_hash"], item["sha256"])

    def test_migration_refuses_a_reserved_object_without_replacing_it(self):
        database = self.format_ten(occupied=True)
        before = database.read_bytes()
        with self.assertRaises(DeskWeaveError) as caught, Workspace(self.directory):
            self.fail("Reserved name was adopted")
        self.assertEqual(caught.exception.code, "STORAGE_CORRUPT")
        self.assertEqual(database.read_bytes(), before)

    def remove(self):
        old = self.put()
        head = self.put(base=old["assetVersion"], x=2)
        self.editor = self.engine.open_session("manager", {"asset.read", "asset.write"}, local=True)
        params = {"assetId": "line", "expectedCurrentVersion": head["assetVersion"]}
        result = self.success("asset.delete", params, request_id="delete")
        self.assertEqual(result["removedVersionCount"], 2)
        self.assertEqual(result["contentCleanup"], "deferred")
        return params, result

    def test_restored_deletion_replays_without_copying_unreferenced_blobs(self):
        params, result = self.remove()
        self.assertEqual(backup_workspace(self.workspace, self.target)["objectCount"], 0)
        self.assertFalse(list((self.target / "objects/sha256").iterdir()))
        destination = self.root / "restored"
        self.assertFalse(restore_workspace(self.target, destination)["opened"])
        with Workspace(destination) as ws, closing(Engine(ws)) as engine:
            with ws.transaction() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM blob_chunk").fetchone())
            copy = EngineCase()
            copy.workspace, copy.engine = ws, engine
            copy.editor = engine.open_session("manager", {"asset.read", "asset.write"}, local=True)
            self.assertEqual(copy.success("asset.delete", params, request_id="delete"), result)
            self.assertEqual(
                copy.success("request.status", {"requestId": "delete"})["result"], result
            )
            self.assertEqual(
                copy.request("asset.delete", params)["error"]["code"], "ASSET_NOT_FOUND"
            )
            raw = dumps(trajectory())
            new = Assets(ws).put("other", "线条", "trajectory", io.BytesIO(raw))
            self.assertEqual(Assets(ws).read_range(new["assetVersion"], 0, len(raw))[1], raw)
            self.assertEqual(backup_workspace(ws, self.root / "again")["objectCount"], 1)

    def test_restore_checks_both_sides_of_the_deletion_even_with_a_matching_manifest(self):
        self.remove()
        for name, sql in (
            ("missing", "DELETE FROM asset_tombstone"),
            ("missing-receipt", "DELETE FROM command_receipt WHERE method='asset.delete'"),
            ("wrong-version", "UPDATE asset_tombstone SET current_version='other'"),
            ("wrong-count", "UPDATE asset_tombstone SET removed_version_count=1"),
        ):
            with self.subTest(case=name):
                source = self.root / name
                backup_workspace(self.workspace, source)
                with closing(sqlite3.connect(source / "data/workspace.db")) as db, db:
                    db.execute(sql)
                update_database_manifest(source)
                target = self.root / f"restore-{name}"
                with self.assertRaises(DeskWeaveError) as error:
                    restore_workspace(source, target)
                self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
                self.assertFalse((target / "workspace.json").exists())
