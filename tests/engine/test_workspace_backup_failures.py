from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

from deskweave.adapters import backup, backup_snapshot
from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.workspace import Workspace, register_workspace_sql
from deskweave.coordination.directory import Directory, backend
from deskweave.engine.run_planning import RunAccess, RunService
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps
from tests.engine.test_draft_migration import drop_draft_tables
from tests.engine.test_service import workflow
from tests.engine.test_workspace_backup import (
    drop_operation_tables,
    drop_pause_tables,
    update_database_manifest,
    use_legacy_operations,
)


class WorkspaceBackupFailureTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="dw-backup-"))
        self.root = Path(temporary).resolve()
        self.workspace = self.enterContext(Workspace(self.root / "原件", create=True))
        self.definition = workflow()
        saved = self.workspace.save(
            "studio",
            "save",
            {
                "workflowId": self.definition["id"],
                "definition": self.definition,
                "dependencies": {},
                "baseRevision": None,
                "draftVersion": 1,
            },
        )
        self.revision = saved["revision"]
        self.member = Path("objects/sha256") / saved["definitionHash"]

    def assert_original(self):
        actual = self.workspace.read(self.definition["id"], self.revision)
        self.assertEqual(actual["definition"], self.definition)

    @contextmanager
    def rejected(self, code):
        with self.assertRaises(DeskWeaveError) as caught:
            yield
        self.assertEqual(caught.exception.code, code, caught.exception)

    def make_backup(self, name="备份"):
        source = self.root / name
        backup_workspace(self.workspace, source)
        return source

    def reject_restore(self, source, code="STORAGE_CORRUPT", *, label="恢复", **options):
        destination = self.root / f"{label}-{source.name}"
        with self.rejected(code):
            restore_workspace(source, destination, **options)
        self.assertFalse((destination / "workspace.json").exists())
        self.assert_original()

    def operations(self):
        backup = self.make_backup()
        yield backup_workspace, self.workspace, self.root / "新备份", "manifest.json"
        yield restore_workspace, backup, self.root / "新工作空间", "workspace.json"

    def test_closed_workspace_and_open_transaction_are_not_snapshot_sources(self):
        destination = self.root / "备份"
        with self.workspace.transaction() as db:
            with self.rejected("RESOURCE_DENIED"):
                backup_workspace(self.workspace, destination)
            self.assertTrue(db.in_transaction)
        self.assert_original()
        self.workspace.close()
        with self.rejected("WORKSPACE_CLOSED"):
            backup_workspace(self.workspace, self.root / "关闭后")
        self.assertFalse((destination / "manifest.json").exists())
        self.assertFalse((self.root / "关闭后/manifest.json").exists())

    @staticmethod
    def change_version(db, version):
        current = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 15 <= current:
            db.execute("DROP TABLE workspace_settings")
        if 10 <= version < 14 <= current:
            use_legacy_operations(db)
        if version < 12 <= current:
            drop_draft_tables(db)
        if version < 11 <= current:
            db.execute("DROP TABLE asset_tombstone")
        if version < 10 <= current:
            drop_operation_tables(db)
        if version < 9 <= current:
            drop_pause_tables(db)
        if version == 7:
            db.execute("DROP TABLE run_effect_version")
            db.execute("DROP TABLE effect_intent")
        db.execute(f"PRAGMA user_version={version}")

    def test_backup_refuses_unsupported_storage_without_migrating_it(self):
        for version in (16, 14, 13, 12, 11, 10, 9, 8, 7):
            with self.subTest(version=version):
                with self.workspace.transaction() as db:
                    self.change_version(db, version)
                target = self.root / str(version)
                with self.rejected("SCHEMA_UNSUPPORTED"):
                    backup_workspace(self.workspace, target)
                self.assertFalse((target / "manifest.json").exists())
                with self.workspace.transaction() as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
                self.assert_original()

    def test_backup_rejects_missing_and_same_size_corrupt_referenced_content(self):
        member = self.workspace.path / self.member
        original = member.read_bytes()
        for name, damaged in (("损坏", b"!" + original[1:]), ("缺失", None)):
            with self.subTest(name=name):
                if damaged is None:
                    member.unlink()
                else:
                    member.write_bytes(damaged)
                target = self.root / name
                with self.rejected("STORAGE_CORRUPT"):
                    backup_workspace(self.workspace, target)
                self.assertFalse((target / "manifest.json").exists())
                if damaged is None:
                    self.assertFalse(member.exists())
                else:
                    self.assertEqual(member.read_bytes(), damaged)

    def test_restore_rejects_missing_and_damaged_members_without_repairing_them(self):
        for member in ("manifest.json", "descriptor.json", "data/workspace.db", self.member):
            with self.subTest(member=member):
                source = self.make_backup(Path(member).name)
                path = source / member
                original = path.read_bytes()
                damaged = b"!" + original[1:]
                path.write_bytes(damaged)
                self.reject_restore(source)
                self.assertEqual(path.read_bytes(), damaged)
                path.unlink()
                self.reject_restore(source, label="缺失")
                self.assertFalse(path.exists())

    def test_expected_manifest_digest_is_bound_to_the_selected_backup(self):
        source = self.make_backup()
        other = self.make_backup("另一次备份")
        digest = hashlib.sha256((other / "manifest.json").read_bytes()).hexdigest()
        self.reject_restore(source, expected_manifest_sha256=digest)
        restored = self.root / "匹配"
        restore_workspace(other, restored, expected_manifest_sha256=digest)
        with Workspace(restored) as opened:
            actual = opened.read(self.definition["id"], self.revision)
            self.assertEqual(actual["definition"], self.definition)

    def test_restore_checks_manifest_versions_identity_and_totals(self):
        source = self.make_backup()
        path = source / "manifest.json"
        manifest = json.loads(path.read_bytes())
        for name, field, value, code in (
            ("old", "storageVersion", 7, "SCHEMA_UNSUPPORTED"),
            ("future", "storageVersion", 16, "SCHEMA_UNSUPPORTED"),
            ("format", "formatVersion", "2.0", "SCHEMA_UNSUPPORTED"),
            ("manifest", "manifestVersion", "2.0", "SCHEMA_UNSUPPORTED"),
            ("identity", "workspaceId", "different", "WORKSPACE_MISMATCH"),
            ("count", "objectCount", 0, "STORAGE_CORRUPT"),
            ("total", "totalBytes", 1, "STORAGE_CORRUPT"),
            ("digest", "objectsSha256", "0" * 64, "STORAGE_CORRUPT"),
        ):
            with self.subTest(name=name):
                path.write_bytes(dumps({**manifest, field: value}))
                self.reject_restore(source, code, label=name)

    def test_false_is_not_a_valid_count_even_in_a_backup_with_no_objects(self):
        source = self.root / "空备份"
        with Workspace(self.root / "空白", create=True) as empty:
            backup_workspace(empty, source)
        path = source / "manifest.json"
        manifest = json.loads(path.read_bytes())
        self.assertEqual(manifest["objectCount"], 0)
        path.write_bytes(dumps({**manifest, "objectCount": False}))
        self.reject_restore(source)

    def test_restore_rejects_duplicate_manifest_keys_even_if_values_match(self):
        source = self.make_backup()
        path = source / "manifest.json"
        raw = path.read_bytes()
        self.assertEqual(json.loads(raw)["storageVersion"], 15)
        path.write_bytes(b'{"storageVersion":15,' + raw.lstrip()[1:])
        self.reject_restore(source)

    def test_matching_digest_cannot_hide_unsupported_or_inconsistent_sqlite_data(self):
        for case in ("7", "16", "foreign-key", "missing-head", "corrupt"):
            with self.subTest(case=case):
                source = self.make_backup(case)
                database = source / "data/workspace.db"
                if case == "corrupt":
                    database.write_bytes(b"!" + database.read_bytes()[1:])
                else:
                    with closing(sqlite3.connect(database)) as db, db:
                        if case == "foreign-key":
                            db.execute("PRAGMA foreign_keys=OFF")
                            db.execute(
                                "INSERT INTO revision_workflow_ref VALUES(?, 'missing')",
                                (self.revision,),
                            )
                            self.assertIsNotNone(db.execute("PRAGMA foreign_key_check").fetchone())
                        elif case == "missing-head":
                            db.execute("UPDATE workflow SET head_revision='missing'")
                        else:
                            self.change_version(db, int(case))

                code = "SCHEMA_UNSUPPORTED" if case in ("7", "16") else "STORAGE_CORRUPT"
                self.reject_modified_database(source, code)

    def reject_modified_database(self, source, code="STORAGE_CORRUPT", *, storage_version=None):
        database = source / "data/workspace.db"
        raw = database.read_bytes()
        manifest = update_database_manifest(source, storage_version=storage_version)
        self.reject_restore(source, code)
        self.assertEqual(database.read_bytes(), raw)
        self.assertEqual((source / "manifest.json").read_bytes(), manifest)

    @contextmanager
    def invalid_snapshot(self, name, workspace=None, *, storage_version=None):
        source = self.root / name
        backup_workspace(workspace or self.workspace, source)
        with closing(sqlite3.connect(source / "data/workspace.db")) as db, db:
            register_workspace_sql(db)
            yield db
            self.assertEqual(db.execute("PRAGMA integrity_check(1)").fetchall(), [("ok",)])
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
        self.reject_modified_database(source, storage_version=storage_version)

    def test_manifest_and_database_must_agree_even_when_both_versions_are_supported(self):
        for declared, actual in permutations((8, 9, 10, 11, 12, 13, 14, 15), 2):
            with (
                self.subTest(declared=declared, actual=actual),
                self.invalid_snapshot(f"db-{actual}-{declared}", storage_version=declared) as db,
            ):
                self.change_version(db, actual)
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], actual)

    def test_matching_versions_cannot_hide_extra_or_missing_pause_tables(self):
        for version in (8, 9):
            with (
                self.subTest(version=version),
                self.invalid_snapshot(f"v{version}", storage_version=version) as db,
            ):
                self.change_version(db, 9)
                if version == 8:
                    # Both headers say 8, but the two format 9 tables are still present.
                    db.execute("PRAGMA user_version=8")
                else:
                    drop_pause_tables(db)

    def test_restore_refuses_settings_in_an_older_format(self):
        with self.invalid_snapshot("premature-settings", storage_version=14) as db:
            db.execute("PRAGMA user_version=14")

    def test_restore_rejects_incomplete_or_damaged_version_specific_schema(self):
        for version, name, sql in (
            (8, "no-history", "DROP TABLE run_effect_version"),
            (8, "bad-effect", "ALTER TABLE effect_intent RENAME COLUMN agent_receipt TO other"),
            (9, "no-plan", "DROP TABLE resume_plan"),
            (9, "bad-pause", "ALTER TABLE pause_record RENAME COLUMN checkpoint_hash TO other"),
            (9, "bad-plan", "ALTER TABLE resume_plan RENAME COLUMN owner_hash TO other"),
            (9, "no-current", "DROP INDEX pause_current"),
            (10, "no-events", "DROP TABLE object_event"),
            (10, "no-operations", "DROP TABLE operation"),
            (10, "wrong-identity", "ALTER TABLE operation RENAME COLUMN backup_id TO other"),
            (10, "no-operation-index", "DROP INDEX operation_state"),
            (11, "no-tombstones", "DROP TABLE asset_tombstone"),
            (11, "no-head", "ALTER TABLE asset_tombstone RENAME COLUMN current_version TO other"),
            (12, "no-discard", "DROP TABLE draft_tombstone"),
            (12, "bad-draft", "ALTER TABLE draft RENAME COLUMN source_hash TO other"),
            (12, "missing-draft-ref", "DROP TABLE draft_asset_ref"),
            (13, "unexpected-input", "ALTER TABLE operation ADD COLUMN segment_id TEXT"),
            (14, "no-input-index", "DROP INDEX operation_asset_target"),
            (14, "bad-intent", "ALTER TABLE operation RENAME COLUMN intent_id TO other"),
            (15, "no-settings", "DROP TABLE workspace_settings"),
            (15, "no-layer", "DELETE FROM workspace_settings"),
            (
                15,
                "missing-receipt",
                "UPDATE workspace_settings SET version=1,restart_version=1,max_queued_runs=0",
            ),
            (15, "wrong-key", "ALTER TABLE workspace_settings RENAME COLUMN id TO other"),
        ):
            with (
                self.subTest(version=version, name=name),
                self.invalid_snapshot(name, storage_version=version) as db,
            ):
                self.change_version(db, version)
                db.execute(sql)

    def test_backup_rejects_damaged_pause_storage_without_publishing_a_manifest(self):
        for name, sql in (
            ("no-plan", "DROP TABLE resume_plan"),
            ("no-tombstones", "DROP TABLE asset_tombstone"),
            ("no-drafts", "DROP TABLE draft"),
            ("no-events", "DROP TABLE object_event"),
            ("no-operations", "DROP TABLE operation"),
            ("no-layer", "DELETE FROM workspace_settings"),
            ("wrong-key", "ALTER TABLE pause_record RENAME COLUMN held_inputs_hash TO other"),
        ):
            with self.subTest(name=name), Workspace(self.root / name, create=True) as workspace:
                with workspace.transaction() as db:
                    db.execute(sql)
                target = self.root / f"backup-{name}"
                with self.rejected("STORAGE_CORRUPT"):
                    backup_workspace(workspace, target)
                self.assertFalse((target / "manifest.json").exists())

    def test_swapped_positional_columns_are_rejected_even_without_rows(self):
        with Workspace(self.root / "empty", create=True) as empty:
            with self.invalid_snapshot("order", empty) as db:
                db.execute("DROP TABLE workflow")
                db.execute(
                    "CREATE TABLE workflow (id TEXT PRIMARY KEY, head_revision TEXT NOT NULL, "
                    "name TEXT NOT NULL, updated_at TEXT NOT NULL, sequence INTEGER NOT NULL)"
                )

    def test_changed_uniqueness_predicates_and_required_indexes_are_rejected(self):
        for name, statement in (
            ("extra-unique", "CREATE UNIQUE INDEX one_receipt ON command_receipt(client_id)"),
            ("missing-unique", "DROP INDEX run_catalog_current"),
            (
                "wrong-predicate",
                "DROP INDEX run_frame_current; CREATE UNIQUE INDEX run_frame_current "
                "ON run_frame_version(run_id,frame_id) WHERE valid_until IS NOT NULL",
            ),
            ("missing-index", "DROP INDEX run_catalog_updated"),
            (
                "wrong-direction",
                "DROP INDEX run_catalog_updated; CREATE INDEX run_catalog_updated ON "
                "run_catalog_version(updated_at ASC,run_id ASC,sequence DESC)",
            ),
        ):
            with self.subTest(name=name), self.invalid_snapshot(name) as db:
                db.executescript(statement)

    def test_additional_nonunique_index_does_not_change_the_storage_contract(self):
        with self.workspace.transaction() as db:
            db.execute("CREATE INDEX by_client ON command_receipt(client_id)")
        target = self.root / "恢复"
        restore_workspace(self.make_backup(), target)
        with Workspace(target) as restored, restored.transaction() as db:
            indexes = {row[1] for row in db.execute("PRAGMA index_list(command_receipt)")}
            self.assertIn("by_client", indexes)
            actual = restored.read(self.definition["id"], self.revision)
            self.assertEqual(actual["definition"], self.definition)

    def test_run_catalog_cannot_have_two_current_rows(self):
        access = RunAccess("runner", "ref", 1, frozenset({"workflow.read", "run.execute"}))
        RunService(self.workspace).accept(
            access,
            "start",
            {
                "workflowId": self.definition["id"],
                "revision": self.revision,
                "inputs": {},
                "targets": {},
                "detached": False,
            },
        )
        with self.invalid_snapshot("duplicate-current") as db:
            db.execute("DROP INDEX run_catalog_current")
            db.execute(
                "INSERT INTO run_catalog_version"
                "(run_id,name,name_key,revision_id,state,updated_at) "
                "SELECT run_id,name,name_key,revision_id,state,updated_at "
                "FROM run_catalog_version WHERE valid_until IS NULL"
            )
            rows = db.execute("SELECT count(*) FROM run_catalog_version WHERE valid_until IS NULL")
            self.assertEqual(rows.fetchone()[0], 2)

    def test_heads_and_revision_intervals_must_match_saved_history(self):
        self.workspace.save(
            "studio",
            "second",
            {
                "workflowId": self.definition["id"],
                "definition": {**self.definition, "name": "第二版"},
                "dependencies": {},
                "baseRevision": self.revision,
                "draftVersion": 2,
            },
        )
        for name, statement in (
            (
                "stale-head",
                "UPDATE workflow SET (head_revision,name,updated_at,sequence)="
                "(SELECT id,name,created_at,sequence FROM revision WHERE parent_id IS NULL)",
            ),
            ("cycle", "UPDATE revision SET parent_id=id WHERE valid_until IS NULL"),
            ("overlap", "UPDATE revision SET valid_until=valid_until+1 WHERE parent_id IS NULL"),
            ("two-heads", "UPDATE revision SET valid_until=NULL WHERE parent_id IS NULL"),
        ):
            with self.subTest(name=name), self.invalid_snapshot(name) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM revision").fetchone()[0], 2)
                db.execute(statement)

    def test_existing_directories_are_never_reused_even_when_empty(self):
        for operation, source, target, _ in self.operations():
            with self.subTest(operation=operation.__name__):
                target.mkdir()
                with self.rejected("INVALID_ARGUMENT"):
                    operation(source, target)
                self.assertEqual(list(target.iterdir()), [])
                kept = target / "已有文件"
                kept.write_bytes(b"keep")
                with self.rejected("INVALID_ARGUMENT"):
                    operation(source, target)
                self.assertEqual(list(target.iterdir()), [kept])
                self.assertEqual(kept.read_bytes(), b"keep")
                self.assert_original()

    def test_destination_inside_source_is_rejected_without_creating_it(self):
        for operation, source, _, _ in self.operations():
            with self.subTest(operation=operation.__name__):
                folder = self.workspace.path if operation is backup_workspace else source
                target = folder / "子目录"
                with self.rejected("INVALID_ARGUMENT"):
                    operation(source, target)
                self.assertFalse(target.exists())
                self.assert_original()

    def test_cancellation_after_copy_preserves_an_unpublished_incomplete_directory(self):
        expected = (self.workspace.path / self.member).read_bytes()
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                copied = target / self.member

                def cancel(copied=copied):
                    if copied.is_file() and copied.stat().st_size == len(expected):
                        raise DeskWeaveError("CANCELLED", "取消复制。")

                with self.rejected("CANCELLED"):
                    operation(source, target, checkpoint=cancel)
                self.assertEqual(copied.read_bytes(), expected)
                self.assertFalse((target / marker).exists())
                with self.rejected("INVALID_ARGUMENT"):
                    operation(source, target)
                if operation is backup_workspace:
                    self.reject_restore(target)
                else:
                    with self.rejected("WORKSPACE_NOT_FOUND"), Workspace(target):
                        self.fail("An unfinished restore was opened")
                self.assert_original()

    def test_competing_publication_keeps_its_bytes(self):
        publish = backend.Directory.replace
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                claimed = target / marker

                def compete(directory, stream, old, new, *, claimed=claimed, **options):
                    if new == claimed.name:
                        with claimed.open("xb") as other:
                            other.write(b"concurrent")
                    return publish(directory, stream, old, new, **options)

                with patch.object(backend.Directory, "replace", compete):
                    with self.rejected("INVALID_ARGUMENT"):
                        operation(source, target)
                self.assertEqual(claimed.read_bytes(), b"concurrent")
                self.assert_original()

    def test_replaced_destination_does_not_receive_any_writes(self):
        open_child = Directory.subdirectory
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                moved = self.root / f"原目标-{target.name}"
                kept = target / "other"

                # Replace the selected root before any open child can block a Windows rename.
                def replace(parent, name, *, moved=moved, kept=kept, **options):
                    if parent.path == kept.parent and not moved.exists():
                        parent.path.rename(moved)
                        kept.parent.mkdir()
                        kept.write_bytes(b"keep")
                    return open_child(parent, name, **options)

                with patch.object(Directory, "subdirectory", replace):
                    with self.rejected("RESOURCE_DENIED"):
                        operation(source, target)
                self.assertEqual(list(target.iterdir()), [kept])
                self.assertEqual(kept.read_bytes(), b"keep")
                self.assertFalse((moved / marker).exists())
                self.assert_original()

    def test_replaced_file_is_not_overwritten_during_transfer(self):
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                copied = target / self.member
                moved = self.root / f"已移动-{target.name}"

                def replace(copied=copied, moved=moved):
                    if copied.is_file() and not moved.exists():
                        copied.rename(moved)
                        with copied.open("xb") as other:
                            other.write(b"keep")

                with self.rejected("RESOURCE_DENIED"):
                    operation(source, target, checkpoint=replace)
                self.assertEqual(copied.read_bytes(), b"keep")
                self.assertFalse((target / marker).exists())
                self.assert_original()

    def test_readback_detects_damage_after_copy(self):
        original = (self.workspace.path / self.member).read_bytes()
        damaged = b"!" + original[1:]
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                copied = target / self.member

                def damage(copied=copied):
                    if copied.is_file() and copied.read_bytes() == original:
                        copied.write_bytes(damaged)

                with self.rejected("STORAGE_CORRUPT"):
                    operation(source, target, checkpoint=damage)
                self.assertEqual(copied.read_bytes(), damaged)
                self.assertFalse((target / marker).exists())
                self.assert_original()

    def test_object_replacement_after_readback_prevents_publication(self):
        sync = Directory.sync
        original = (self.workspace.path / self.member).read_bytes()
        replacement = b"!" + original[1:]
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                copied = target / self.member
                moved = self.root / f"已校验-{target.name}"

                def swap(directory, *, copied=copied, moved=moved):
                    sync(directory)
                    if directory.path == copied.parent and not moved.exists():
                        copied.rename(moved)
                        with copied.open("xb") as other:
                            other.write(replacement)

                with patch.object(Directory, "sync", swap):
                    with self.rejected("RESOURCE_DENIED"):
                        operation(source, target)
                self.assertEqual(moved.read_bytes(), original)
                self.assertEqual(copied.read_bytes(), replacement)
                self.assertFalse((target / marker).exists())
                self.assert_original()

    def test_hard_link_to_referenced_content_is_rejected_in_both_directions(self):
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                folder = self.workspace.path if operation is backup_workspace else source
                alias = self.root / f"别名-{folder.name}"
                alias.hardlink_to(folder / self.member)
                original = alias.read_bytes()
                with self.rejected("RESOURCE_DENIED"):
                    operation(source, target)
                self.assertFalse((target / marker).exists())
                self.assertEqual(alias.read_bytes(), original)

    def test_redirected_content_directory_is_rejected(self):
        source = self.make_backup()
        content = (source / self.member).parent
        external = content.rename(self.root / "外部资料")
        original = (external / self.member.name).read_bytes()
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(external), str(content))
            self.assertTrue(content.is_junction())
        else:
            content.symlink_to(external, target_is_directory=True)
            self.assertTrue(content.is_symlink())
        self.reject_restore(source, "RESOURCE_DENIED")
        self.assertEqual((external / self.member.name).read_bytes(), original)

    def test_unavailable_or_failed_snapshot_serialization_leaves_no_backup(self):
        connect = sqlite3.connect

        class Unsupported(sqlite3.Connection):
            serialize = None

        class AllocationFailed(sqlite3.Connection):
            def serialize(self):
                raise MemoryError

        for factory in (Unsupported, AllocationFailed):
            with self.subTest(factory=factory.__name__):
                target = self.root / factory.__name__

                def open_database(database, *, factory=factory, **options):
                    if database == "":
                        options["factory"] = factory
                    return connect(database, **options)

                with patch.object(sqlite3, "connect", open_database):
                    with self.rejected("STORAGE_ERROR"):
                        backup_workspace(self.workspace, target)
                self.assertFalse((target / "manifest.json").exists())
                self.assert_original()

    def test_snapshot_over_the_serialization_limit_is_not_published(self):
        target = self.root / "备份"
        with patch.object(backup_snapshot, "_MAX_SERIALIZED_BYTES", 1):
            with self.rejected("LIMIT_EXCEEDED"):
                backup_workspace(self.workspace, target)
        self.assertFalse((target / "manifest.json").exists())
        self.assert_original()

    def test_snapshot_never_writes_to_another_database_at_the_same_path(self):
        target = self.root / "备份"
        database = target / "data/workspace.db"
        held = self.root / "已选数据库"
        original = backup.copy_snapshot
        expected = None

        def compete(source, destination, checkpoint):
            nonlocal expected
            database.rename(held)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("CREATE TABLE kept(value TEXT)")
                db.execute("INSERT INTO kept VALUES('preserve')")
            expected = database.read_bytes()
            return original(source, destination, checkpoint)

        with patch.object(backup, "copy_snapshot", compete), self.rejected("RESOURCE_DENIED"):
            backup_workspace(self.workspace, target)
        self.assertTrue(held.is_file())
        self.assertEqual(database.read_bytes(), expected)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT value FROM kept").fetchall(), [("preserve",)])
        self.assertFalse((target / "manifest.json").exists())
        self.assert_original()

    @unittest.skipUnless(os.name == "nt", "Windows extended paths")
    def test_windows_extended_paths_support_independent_backup_and_restore(self):
        extended = Path("\\\\?\\" + str(self.root))
        self.workspace.close()
        with Workspace(extended / self.workspace.path.name) as opened:
            result = backup_workspace(opened, extended / "备份")
        restore_workspace(
            extended / "备份", extended / "恢复", expected_manifest_sha256=result["manifestSha256"]
        )
        with Workspace(self.root / "恢复") as restored:
            self.assertEqual(restored.id, self.workspace.id)
            actual = restored.read(self.definition["id"], self.revision)
            self.assertEqual(actual["definition"], self.definition)

    @unittest.skipUnless(os.name == "nt", "Windows extended paths")
    def test_windows_extended_path_still_identifies_a_source_descendant(self):
        for operation, source, _, _ in self.operations():
            with self.subTest(operation=operation.__name__):
                folder = self.workspace.path if operation is backup_workspace else source
                extended = Path("\\\\?\\" + str(folder))
                self.assertTrue(extended.samefile(folder))
                with self.rejected("INVALID_ARGUMENT"):
                    operation(source, extended / "data/nested")
                self.assertFalse((folder / "data/nested").exists())

    @unittest.skipUnless(os.name == "nt", "Windows short paths")
    def test_windows_short_backup_name_still_identifies_a_source_descendant(self):
        import ctypes
        from ctypes import wintypes

        source = self.make_backup("workspace-backup-with-long-name")
        short_path = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        short_path.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        short_path.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        count = short_path(str(source), buffer, len(buffer))
        if not count:
            raise ctypes.WinError(ctypes.get_last_error())
        self.assertLess(count, len(buffer))
        short = Path(buffer.value)
        if short.name.casefold() == source.name.casefold():
            self.skipTest("This volume did not create an 8.3 alias")
        self.assertTrue(short.samefile(source))
        target = source / "data/nested"
        with self.rejected("INVALID_ARGUMENT"):
            restore_workspace(short, target)
        self.assertFalse(target.exists())

    def test_cancellation_during_directory_sync_prevents_publication(self):
        sync = Directory.sync
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                cancelled = threading.Event()

                def cancel(directory, *, target=target, cancelled=cancelled):
                    sync(directory)
                    if directory.path == target:
                        cancelled.set()

                def checkpoint(cancelled=cancelled):
                    if cancelled.is_set():
                        raise DeskWeaveError("CANCELLED", "同步时取消。")

                with patch.object(Directory, "sync", cancel), self.rejected("CANCELLED"):
                    operation(source, target, checkpoint=checkpoint)
                self.assertTrue(cancelled.is_set())
                self.assertFalse((target / marker).exists())
                self.assert_original()

    def test_manifest_readback_failure_without_a_job_keeps_storage_error(self):
        write = Directory.write
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                readbacks = []

                def fail(directory, name, data, *, marker=marker, readbacks=readbacks, **options):
                    if name != marker:
                        return write(directory, name, data, **options)
                    self.assertIsNone(options.get("on_pre_replace_readback_error"))
                    guard = options["commit_guard"]

                    @contextmanager
                    def unreadable(temporary):
                        with (
                            guard(temporary),
                            patch(
                                "deskweave.coordination.directory.read_bounded",
                                side_effect=OSError(errno.EIO, "synthetic marker readback failure"),
                            ) as readback,
                        ):
                            readbacks.append(readback)
                            yield

                    options["commit_guard"] = unreadable
                    return write(directory, name, data, **options)

                with (
                    patch.object(Directory, "write", fail),
                    self.assertRaises(DeskWeaveError) as raised,
                ):
                    operation(source, target)
                self.assertEqual(
                    (raised.exception.code, raised.exception.retry), ("STORAGE_ERROR", "never")
                )
                self.assertEqual(len(readbacks), 1)
                readbacks[0].assert_called_once()
                self.assertFalse((target / marker).exists())
                self.assert_original()

    def test_waiting_for_another_manifest_is_cancellable_without_blocking_writers(self):
        publishing, finish = threading.Event(), threading.Event()
        waiting, cancel = threading.Event(), threading.Event()
        first, second = self.root / "首份", self.root / "次份"
        replace = backend.Directory.replace
        gate = self.workspace._backup_lock
        contended = threading.Event()

        def acquire(*args, **options):
            acquired = gate.acquire(*args, **options)
            if not acquired and publishing.is_set():
                contended.set()
            return acquired

        def hold(directory, stream, old, new, **options):
            if new == "manifest.json":
                publishing.set()
                self.assertTrue(finish.wait(30))
            return replace(directory, stream, old, new, **options)

        def checkpoint():
            if not contended.is_set():
                return
            waiting.set()
            self.assertTrue(cancel.wait(15))
            raise DeskWeaveError("CANCELLED", "等待时取消。")

        with (
            patch.object(backend.Directory, "replace", hold),
            patch.object(self.workspace, "_backup_lock", wraps=gate) as observed,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            observed.acquire.side_effect = acquire
            active = workers.submit(backup_workspace, self.workspace, first)
            try:
                self.assertTrue(publishing.wait(10))
                pending = workers.submit(
                    backup_workspace, self.workspace, second, checkpoint=checkpoint
                )
                self.assertTrue(waiting.wait(10))
                self.assertTrue(self.workspace._mutex.acquire(blocking=False))
                try:
                    self.assert_original()
                finally:
                    self.workspace._mutex.release()
                cancel.set()
                with self.rejected("CANCELLED"):
                    pending.result(timeout=10)
                self.assertFalse(second.exists())
            finally:
                cancel.set()
                finish.set()
            active.result(timeout=10)
        self.assertTrue((first / "manifest.json").is_file())

    def test_coordinated_close_keeps_ownership_until_backup_reader_exits(self):
        path = self.root / "协调目录"
        path.mkdir()
        directory = self.enterContext(Directory(path))
        workspace = self.enterContext(Workspace(path, create=True, _directory=directory))
        target = self.root / "备份"

        def close_owner():
            if (target / "data/workspace.db").exists():
                workspace.close()
                directory.close()
                with self.rejected("WORKSPACE_BUSY"), Workspace(path):
                    self.fail("Workspace lock released before the backup reader exited")

        with self.rejected("WORKSPACE_CLOSED"):
            backup_workspace(workspace, target, checkpoint=close_owner)
        self.assertFalse((target / "manifest.json").exists())
        with Workspace(path) as reopened:
            self.assertEqual(reopened.id, workspace.id)

    @staticmethod
    def fail_after_rename(path, stage):
        if stage == "check":
            check = Directory.check

            def fail_check(directory):
                check(directory)
                if directory.path == path.parent and path.exists():
                    raise DeskWeaveError("RESOURCE_DENIED", "目录已变化。")

            return patch.object(Directory, "check", fail_check)
        if os.name == "nt":
            replace = backend.Directory.replace

            def fail_replace(directory, stream, old, new, **options):
                replace(directory, stream, old, new, **options)
                if new == path.name:
                    raise OSError(errno.EIO, "publication acknowledgement lost")

            return patch.object(backend.Directory, "replace", fail_replace)

        sync = os.fsync

        def fail_sync(fd):
            if path.exists() and os.path.samestat(os.fstat(fd), path.parent.stat()):
                raise OSError(errno.EIO, "directory fsync failed")
            return sync(fd)

        return patch.object(os, "fsync", fail_sync)

    def test_failed_confirmation_preserves_published_result_for_reconciliation(self):
        for operation, source, base, marker in self.operations():
            for stage in ("check", "sync"):
                with self.subTest(operation=operation.__name__, stage=stage):
                    target = base.with_name(f"{base.name}-{stage}")
                    with self.fail_after_rename(target / marker, stage):
                        with self.assertRaises(DeskWeaveError) as caught:
                            operation(source, target)
                    error = caught.exception
                    self.assertEqual((error.code, error.retry), ("STORAGE_ERROR", "afterQuery"))
                    self.assertTrue((target / marker).is_file())
                    if operation is backup_workspace:
                        restored = self.root / f"核对-{stage}"
                        restore_workspace(target, restored)
                    else:
                        restored = target
                    with Workspace(restored) as opened:
                        actual = opened.read(self.definition["id"], self.revision)
                        self.assertEqual(actual["definition"], self.definition)
                    self.assert_original()

    def test_sync_failure_cannot_publish_a_completion_marker(self):
        for operation, source, target, marker in self.operations():
            with self.subTest(operation=operation.__name__):
                full = OSError(errno.ENOSPC, "no space")
                with patch.object(os, "fsync", side_effect=full) as sync:
                    with self.rejected("STORAGE_ERROR"):
                        operation(source, target)
                    sync.assert_called()
                self.assertFalse((target / marker).exists())
                self.assert_original()
