"""A live full-workspace backup protects just the versions it can still copy."""

import base64
import io
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from unittest.mock import patch

from deskweave.adapters import backup
from deskweave.adapters.assets import Assets
from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine
from deskweave.json import dumps
from tests.engine.test_assets import trajectory
from tests.engine.test_backup_jobs import BackupCase
from tests.engine.test_service import EngineCase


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

    def test_restore_of_pre_deletion_backup_keeps_versions_after_name_reuse(self):
        self.editor = self.engine.open_session(
            "owner", self.permissions, local=True, capabilities={"contentRefsV1"}
        )

        def catalog(call):
            page = call("workspace.catalog", {"kind": "asset", "order": "nameAsc"})
            call("query.close", {"snapshotId": page["snapshotId"]})
            return [(item["id"], item["name"], item["version"]) for item in page["items"]]

        def read_asset(call, asset):
            ref = call(
                "asset.read",
                {"assetVersion": asset["assetVersion"], "offset": 0, "length": asset["length"]},
            )
            resource = {"resourceId": ref["resourceId"]}
            page = call("resource.read", {**resource, "offset": 0, "length": ref["length"]})
            call("content.discard", resource)
            return base64.b64decode(page["chunk"], validate=True)

        assets = Assets(self.workspace)
        name = "合成轨迹"
        first_data, head_data, replacement_data = (dumps(trajectory(x)) for x in (1, 4, 9))
        first = assets.put("track", name, "trajectory", io.BytesIO(first_data))
        head = assets.put(
            "track",
            name,
            "trajectory",
            io.BytesIO(head_data),
            expected_version=first["assetVersion"],
        )
        operation = self.start()["operationId"]
        self.idle()
        self.assertEqual(self.get(operation)["state"], "succeeded")
        removal = self.deletion(head["assetVersion"])
        removed = self.success("asset.delete", removal, request_id="drop")
        self.assertEqual(removed["removedVersionCount"], 2)
        replacement = assets.put("replacement", name, "trajectory", io.BytesIO(replacement_data))

        restored = self.root / "restored"
        self.assertFalse(backup.restore_workspace(self.target, restored)["opened"])
        with Workspace(restored) as workspace, closing(Engine(workspace, threaded=False)) as engine:
            self.assertEqual(workspace.id, self.workspace.id)
            copy = EngineCase()
            copy.workspace, copy.engine = workspace, engine
            copy.editor = engine.open_session(
                "owner", self.permissions, local=True, capabilities={"contentRefsV1"}
            )
            status = copy.success("request.status", {"requestId": "drop"})
            self.assertEqual((status["state"], status["result"]), ("notReceived", None))
            self.assertEqual(catalog(copy.success), [("track", name, head["assetVersion"])])
            for asset, raw in ((first, first_data), (head, head_data)):
                with self.subTest(version=asset["assetVersion"]):
                    refs = copy.success("asset.references", {"assetVersion": asset["assetVersion"]})
                    self.assertEqual(
                        (refs["assetId"], refs["currentVersion"], refs["versionCount"]),
                        ("track", head["assetVersion"], 2),
                    )
                    copy.success("query.close", {"snapshotId": refs["snapshotId"]})
                    self.assertEqual(read_asset(copy.success, asset), raw)

        status = self.status("drop")
        self.assertEqual((status["state"], status["result"]), ("finished", removed))
        self.assertEqual(
            catalog(self.success), [("replacement", name, replacement["assetVersion"])]
        )
        self.assertEqual(read_asset(self.success, replacement), replacement_data)
