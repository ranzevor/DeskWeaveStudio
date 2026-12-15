"""A live full-workspace backup protects just the versions it can still copy."""

import io
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

from deskweave.adapters import backup
from deskweave.adapters.assets import Assets
from deskweave.adapters.workspace import Workspace
from deskweave.json import dumps
from tests.engine.test_assets import trajectory
from tests.engine.test_backup_jobs import BackupCase


class AssetBackupTests(BackupCase):
    def setUp(self):
        super().setUp()
        self.permissions = {"workspace.manage", "asset.read", "asset.write"}
        self.editor = self.engine.open_session("owner", self.permissions, local=True)

    def put(self, asset="track", base=None):
        return Assets(self.workspace).put(
            asset, asset, "trajectory", io.BytesIO(dumps(trajectory())), expected_version=base
        )["assetVersion"]

    @staticmethod
    def deletion(head, asset="track"):
        return {"assetId": asset, "expectedCurrentVersion": head}

    @contextmanager
    def frozen_backup(self):
        captured, release = threading.Event(), threading.Event()
        original = backup.copy_snapshot

        def freeze(*args):
            result = original(*args)
            captured.set()
            if not release.wait(20):
                raise TimeoutError
            return result

        with patch.object(backup, "copy_snapshot", freeze):
            try:
                yield captured
            finally:
                release.set()

    def test_snapshot_blocks_history_but_not_new_versions_or_shared_content(self):
        first = self.put()
        second = self.put(base=first)
        page = {"assetId": "track", "pageSize": 1}
        with self.frozen_backup() as captured:
            op = self.start()["operationId"]
            self.assertTrue(captured.wait(10))
            third = self.put(base=second)
            other = self.put("another")
            result = self.success("asset.references", page)
            self.assertEqual(result["totalReferences"], 2)
            self.assertEqual(result["references"][0]["ownerKind"], "backup")
            self.assertEqual(
                self.success("asset.references", {"assetVersion": third})["totalReferences"], 0
            )
            self.expect_code("ASSET_REFERENCED", "asset.delete", self.deletion(third))
            self.success("asset.delete", self.deletion(other, "another"))

        self.idle()
        receipt = self.get(op)
        self.assertEqual(receipt["state"], "succeeded")
        self.success("asset.delete", self.deletion(third))
        more = self.success("asset.references", {**page, "cursor": result["nextCursor"]})
        self.assertEqual(more["snapshotId"], result["snapshotId"])
        refs = result["references"] + more["references"]
        self.assertEqual([ref["assetVersion"] for ref in refs], sorted([first, second]))
        self.assertEqual({ref["ownerId"] for ref in refs}, {receipt["result"]["backupId"]})

    def test_queue_and_copy_each_hold_one_reference_until_cancellation_or_failure(self):
        head = self.put()
        with self.blocked_copy() as copying:
            first = self.start()["operationId"]
            self.assertTrue(copying.wait(10))
            second = self.start(self.selection(self.root / "waiting"), "queue")["operationId"]
            query = {"assetId": "track"}
            visible = self.success("asset.references", query)
            self.assertEqual(
                [(row["ownerKind"], row["ownerId"]) for row in visible["references"]],
                [("operation", key) for key in sorted([first, second])],
            )
            for reader in (
                self.engine.open_session("other", self.permissions, local=True),
                self.engine.open_session(
                    "owner", self.permissions, local=True, authorization_version=2
                ),
                self.engine.open_session("owner", self.permissions),
            ):
                hidden = self.success("asset.references", query, session=reader)
                self.assertEqual(hidden["references"], [])
                self.assertEqual((hidden["totalReferences"], hidden["hiddenReferences"]), (2, 2))
                self.expect_code(
                    "ASSET_REFERENCED", "asset.delete", self.deletion(head), session=reader
                )
            self.cancel(second)
            self.cancel(first, "stop")

        self.idle()
        self.assertEqual(self.get(first)["state"], "cancelled")
        self.assertEqual(self.get(second)["state"], "cancelled")
        with patch.object(backup, "copy_snapshot", side_effect=OSError):
            failed = self.start(self.selection(self.root / "failed"), "fail")["operationId"]
            self.idle()
        self.assertEqual(self.get(failed)["state"], "failed")
        self.assertEqual(self.workspace.backup_ranges(), {})
        self.success("asset.delete", self.deletion(head))

    def test_cancelled_authorization_releases_queued_asset_references(self):
        from asyncio import CancelledError

        caller = threading.current_thread()

        def check():
            if threading.current_thread() is not caller:
                raise CancelledError

        head = self.put()
        self.editor = self.engine.open_session(
            "owner", self.permissions, local=True, revalidate=check
        )
        operation = self.start()["operationId"]
        self.engine.backups._pool.shutdown(wait=True)
        self.assertEqual(self.get(operation)["state"], "cancelled")
        self.assertFalse(self.engine.has_work)
        self.assertFalse(self.target.exists())
        refs = self.success("asset.references", {"assetId": "track"})
        self.assertEqual(refs["totalReferences"], 0)
        self.success("asset.delete", self.deletion(head))

    def test_storage_only_backup_is_hidden_and_releases_after_copy(self):
        head = self.put()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.frozen_backup() as captured:
                task = pool.submit(backup.backup_workspace, self.workspace, self.target)
                self.assertTrue(captured.wait(10))
                hidden = self.success("asset.references", {"assetVersion": head})
                self.assertEqual(hidden["references"], [])
                self.assertEqual((hidden["totalReferences"], hidden["hiddenReferences"]), (1, 1))
                self.expect_code("ASSET_REFERENCED", "asset.delete", self.deletion(head))
            task.result(timeout=10)
        self.success("asset.delete", self.deletion(head))
        self.engine.close()
        with Workspace(self.directory) as ws, ws.transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM blob_chunk").fetchone())
        restored = self.root / "restored"
        backup.restore_workspace(self.target, restored)
        with Workspace(restored) as ws:
            self.assertEqual(Assets(ws).read_range(head, 0, 4096)[1], dumps(trajectory()))
