from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.adapters.workspace import Workspace
from deskweave.coordination.directory import Directory
from deskweave.errors import DeskWeaveError
from tests.engine import test_assets
from tests.engine.test_service import EngineCase


class AssetDeletionTests(EngineCase):
    asset = test_assets.AssetsTests.asset
    binding = staticmethod(test_assets.AssetsTests.binding)
    params = test_assets.AssetsTests.params
    bound = test_assets.AssetsTests.bound

    def setUp(self):
        super().setUp()
        self.assets = Assets(self.workspace)
        self.rights = {"asset.read", "asset.write"}
        self.editor = self.engine.open_session(
            "owner",
            self.rights | {"workflow.read", "workflow.write"},
            capabilities={"contentRefsV1"},
        )

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    @staticmethod
    def removal(asset):
        return {"assetId": asset["assetId"], "expectedCurrentVersion": asset["assetVersion"]}

    def denied(self, code, method, params, **options):
        reply = self.request(method, params, **options)
        self.assertFalse(reply["ok"], reply)
        self.assertEqual(reply["error"]["code"], code, reply)

    def test_removes_all_versions_releases_only_the_name_and_keeps_shared_bytes(self):
        old = self.asset()
        current = self.asset(x=2, base=old["assetVersion"])
        sibling = self.asset("sibling", "同一内容")
        self.assertEqual(sibling["sha256"], old["sha256"])
        self.denied("REVISION_CONFLICT", "asset.delete", self.removal(old))
        page = self.success("asset.references", {"assetId": "line"})
        self.assertEqual((page["versionCount"], page["totalReferences"]), (2, 0))
        params = self.removal(current)
        result = self.success("asset.delete", params, request_id="remove")
        self.assertEqual(
            result,
            {
                "assetId": "line",
                "deleted": True,
                "removedVersionCount": 2,
                "contentCleanup": "deferred",
            },
        )
        self.denied("ASSET_NOT_FOUND", "asset.delete", params)
        self.denied("ASSET_NOT_FOUND", "asset.references", {"assetId": "line"})
        for item in (old, current):
            self.denied(
                "ASSET_NOT_FOUND", "asset.references", {"assetVersion": item["assetVersion"]}
            )
        with self.assertRaises(DeskWeaveError) as deleted:
            self.asset()
        self.assertEqual(deleted.exception.code, "ASSET_NOT_FOUND")
        replacement = self.asset("replacement")
        self.assertNotEqual(replacement["assetVersion"], old["assetVersion"])
        for item in (replacement, sibling):
            self.assertTrue(self.assets.read_range(item["assetVersion"], 0, 32)[1])
        self.denied(
            "RESOURCE_NOT_FOUND", "workflow.save", self.params("late", {"old": self.binding(old)})
        )
        self.assertEqual(self.success("asset.delete", params, request_id="remove"), result)
        self.assertEqual(self.assets.get(replacement["assetVersion"])["asset_id"], "replacement")

        objects = self.directory / "objects/sha256"
        self.assertTrue((objects / current["sha256"]).exists())
        self.engine.close()
        with Workspace(self.directory) as opened:
            self.assertFalse((objects / current["sha256"]).exists())
            self.assertTrue(Assets(opened).read_range(sibling["assetVersion"], 0, 32)[1])
            with opened.transaction() as db:
                self.assertEqual(
                    {r[0] for r in db.execute("SELECT content_hash FROM blob_chunk")},
                    {old["sha256"]},
                )

    def test_only_verified_chunks_are_retired_and_an_interrupted_pass_can_resume(self):
        first = self.asset()
        second = self.asset(x=2, base=first["assetVersion"])
        self.success("asset.delete", self.removal(second))
        objects = self.directory / "objects/sha256"
        loose = self.workspace._put_bytes(b"unregistered")
        original = objects / first["sha256"]
        changed = objects / second["sha256"]
        changed.write_bytes(b"other")
        self.engine.close()
        with patch.object(Directory, "sync", side_effect=OSError), Workspace(self.directory) as ws:
            self.assertFalse(original.exists())
            with ws.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM blob_chunk").fetchone()[0], 2)
        with Workspace(self.directory) as ws:
            self.assertEqual(changed.read_bytes(), b"other")
            self.assertEqual((objects / loose).read_bytes(), b"unregistered")
            with ws.transaction() as db:
                self.assertEqual(
                    [r[0] for r in db.execute("SELECT content_hash FROM blob_chunk")],
                    [second["sha256"]],
                )

    def test_unsynced_removal_still_counts_against_the_batch_limit(self):
        old = self.asset()
        head = self.asset(x=2, base=old["assetVersion"])
        self.success("asset.delete", self.removal(head))
        paths = [self.directory / "objects/sha256" / a["sha256"] for a in (old, head)]
        limit = max(p.stat().st_size for p in paths) + 1
        self.engine.close()
        with (
            patch("deskweave.adapters.asset_reclamation.MAX_BLOB", limit),
            patch.object(Directory, "sync", side_effect=OSError),
            Workspace(self.directory) as ws,
        ):
            self.assertEqual(sum(p.exists() for p in paths), 1)
            with ws.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM blob_chunk").fetchone()[0], 2)
        with Workspace(self.directory) as ws:
            self.assertFalse(any(p.exists() for p in paths))
            with ws.transaction() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM blob_chunk").fetchone())

    def test_reuse_before_maintenance_and_an_open_without_remaining_time(self):
        old = self.asset()
        self.success("asset.delete", self.removal(old))
        original = self.directory / "objects/sha256" / old["sha256"]
        self.engine.close()
        with self.assertRaises(DeskWeaveError) as mismatch:
            Workspace(self.directory, _identity="different")
        self.assertEqual(mismatch.exception.code, "RESOURCE_DENIED")
        self.assertTrue(original.exists())
        with Workspace(self.directory, _open_deadline=0) as ws:
            self.assertTrue(original.exists())
            self.assets = Assets(ws)
            reused = self.asset("new")
        self.assertEqual(reused["sha256"], old["sha256"])
        with Workspace(self.directory) as ws:
            self.assertTrue(Assets(ws).read_range(reused["assetVersion"], 0, 32)[1])

    def test_a_pinned_backup_keeps_ownership_and_a_linked_object_is_left_alone(self):
        old = self.asset()
        head = self.asset(x=2, base=old["assetVersion"])
        self.success("asset.delete", self.removal(head))
        objects = self.directory / "objects/sha256"
        linked = objects / old["sha256"]
        other = self.directory.parent / "other"
        other.hardlink_to(linked)
        with self.workspace._pin_backup(lambda: None, "copy", job=False):
            self.engine.close()
            with self.assertRaises(DeskWeaveError) as busy, Workspace(self.directory):
                self.fail("opened during a live backup")
            self.assertEqual(busy.exception.code, "WORKSPACE_BUSY")
            self.assertTrue((objects / head["sha256"]).exists())
        with Workspace(self.directory):
            self.assertTrue(linked.samefile(other))
            self.assertFalse((objects / head["sha256"]).exists())

    def test_missing_version_without_a_matching_deletion_prevents_reclamation(self):
        old = self.asset()
        head = self.asset(x=2, base=old["assetVersion"])
        other = self.asset("other", "同一内容")
        self.success("asset.delete", self.removal(head))
        with self.workspace.transaction() as db:
            db.execute("DELETE FROM asset_version WHERE id=?", (other["assetVersion"],))
        self.engine.close()
        with Workspace(self.directory):
            for item in (old, head):
                self.assertTrue((self.directory / "objects/sha256" / item["sha256"]).exists())

    def test_current_head_with_no_users_cannot_hide_a_late_reference_to_an_old_version(self):
        first = self.asset()
        head = self.asset(x=3, base=first["assetVersion"])
        self.assertEqual(
            self.success("asset.references", {"assetId": "line"})["totalReferences"], 0
        )
        bound = self.bound("private-workflow", {"old": self.binding(first)})
        manager = self.engine.open_session("manager", self.rights)
        page = self.success("asset.references", {"assetId": "line"}, session=manager)
        self.assertEqual(
            (page["references"], page["totalReferences"], page["hiddenReferences"]), ([], 1, 1)
        )
        self.assertNotIn(bound["revision"], str(page))
        self.denied("ASSET_REFERENCED", "asset.delete", self.removal(head), session=manager)
        self.assertEqual(self.assets.get(head["assetVersion"])["asset_id"], "line")
        with self.assertRaises(DeskWeaveError) as taken:
            self.asset("other")
        self.assertEqual(taken.exception.code, "NAME_CONFLICT")

    def test_slice_handles_keep_the_old_version_in_use_until_release_or_expiry(self):
        first = self.asset()
        current = self.asset(x=2, base=first["assetVersion"])
        params = {"assetVersion": first["assetVersion"], "offset": 0, "length": 20}
        other = self.engine.open_session("other", {"asset.read"}, capabilities={"contentRefsV1"})
        handle = self.success("asset.read", params)["resourceId"]
        self.assertEqual(self.success("asset.read", params)["resourceId"], handle)
        remote = self.success("asset.read", params, session=other)["resourceId"]
        page = self.success("asset.references", {"assetId": "line"})
        self.assertEqual((page["totalReferences"], page["hiddenReferences"]), (2, 1))
        self.assertEqual(page["references"][0]["ownerKind"], "resourceHandle")
        self.assertNotIn(handle, str(page))
        self.assertNotIn(remote, str(page))
        self.success("content.discard", {"resourceId": handle})
        self.denied("ASSET_REFERENCED", "asset.delete", self.removal(current))
        self.assertEqual(
            self.success(
                "resource.read", {"resourceId": remote, "offset": 0, "length": 4}, session=other
            )["length"],
            4,
        )
        self.elapsed[0] += 61
        self.assertTrue(self.success("asset.delete", self.removal(current))["deleted"])
        self.denied(
            "RESOURCE_NOT_FOUND",
            "resource.read",
            {"resourceId": remote, "offset": 0, "length": 4},
            session=other,
        )

    def test_reference_cursor_survives_released_reads_and_asset_name_reuse(self):
        name = "续页轨迹"
        first = self.asset(name=name)
        head = self.asset(name=name, x=2, base=first["assetVersion"])
        versions = [item["assetVersion"] for item in (first, head)]
        handles = [
            self.success("asset.read", {"assetVersion": version, "offset": 0, "length": 20})[
                "resourceId"
            ]
            for version in versions
        ]
        scope = {"assetId": head["assetId"], "pageSize": 1}
        page = self.success("asset.references", scope)
        self.assertEqual(page["currentVersion"], head["assetVersion"])
        self.assertEqual(
            (page["versionCount"], page["totalReferences"], page["hiddenReferences"]),
            (2, 2, 0),
        )
        self.assertEqual(len(page["references"]), 1)
        self.assertIsNotNone(page["nextCursor"])
        continuation = {**scope, "cursor": page["nextCursor"]}

        self.success("content.discard", {"resourceId": handles[0]})
        removal = self.removal(head)
        self.denied("ASSET_REFERENCED", "asset.delete", removal)
        self.success("content.discard", {"resourceId": handles[1]})
        deleted = self.success("asset.delete", removal)
        self.assertEqual(
            (deleted["deleted"], deleted["removedVersionCount"], deleted["contentCleanup"]),
            (True, 2, "deferred"),
        )
        replacement = self.asset("replacement", name=name, x=3)
        replacement_id = replacement["assetId"]
        self.assertNotEqual(replacement_id, head["assetId"])
        self.denied("ASSET_NOT_FOUND", "asset.references", scope)
        fresh = self.success("asset.references", {"assetId": replacement_id})
        self.assertEqual(fresh["assetId"], replacement_id)
        self.assertEqual(fresh["currentVersion"], replacement["assetVersion"])
        self.assertEqual(
            (fresh["versionCount"], fresh["totalReferences"], fresh["references"]), (1, 0, [])
        )

        replacement_cursor = {**continuation, "assetId": replacement_id}
        self.denied("CURSOR_EXPIRED", "asset.references", replacement_cursor)
        other = self.engine.open_session("owner", {"asset.read"})
        self.denied("CURSOR_EXPIRED", "asset.references", continuation, session=other)
        last = self.success("asset.references", continuation)
        for field in (
            "assetId",
            "snapshotId",
            "snapshotAt",
            "expiresAt",
            "currentVersion",
            "versionCount",
            "totalReferences",
            "hiddenReferences",
        ):
            self.assertEqual(last[field], page[field])
        self.assertEqual(last["assetId"], head["assetId"])
        self.assertEqual(len(last["references"]), 1)
        self.assertIsNone(last["nextCursor"])
        references = page["references"] + last["references"]
        self.assertCountEqual(
            [(item["ownerKind"], item["assetVersion"]) for item in references],
            [("resourceHandle", version) for version in versions],
        )
        for handle in handles:
            params = {"resourceId": handle, "offset": 0, "length": 1}
            self.denied("RESOURCE_NOT_FOUND", "resource.read", params)
        self.success("query.close", {"snapshotId": page["snapshotId"]})
        self.denied("CURSOR_EXPIRED", "asset.references", continuation)
        self.success("query.close", {"snapshotId": fresh["snapshotId"]})

    def test_replay_requires_both_permissions_original_client_and_authorization_version(self):
        params = self.removal(self.asset())
        status = {"requestId": "remove"}
        saved = self.success("asset.delete", params, request_id="remove")
        for rights, version in (({"asset.read"}, 1), ({"asset.write"}, 1), (self.rights, 2)):
            restricted = self.engine.open_session("owner", rights, authorization_version=version)
            self.denied(
                "ACCESS_DENIED", "asset.delete", params, session=restricted, request_id="remove"
            )
            self.denied("ACCESS_DENIED", "request.status", status, session=restricted)
        other = self.engine.open_session("other", self.rights)
        self.assertEqual(
            self.success("request.status", status, session=other)["state"], "notReceived"
        )
        reconnected = self.engine.open_session("owner", self.rights)
        self.assertEqual(
            self.success("request.status", status, session=reconnected)["result"], saved
        )
        self.denied(
            "REQUEST_CONFLICT", "asset.delete", {**params, "assetId": "other"}, request_id="remove"
        )
        self.denied(
            "REQUEST_CONFLICT", "workflow.save", self.params("replace", {}), request_id="remove"
        )

    def test_new_read_and_catalog_requests_cannot_enter_the_deletion_writer(self):
        other = self.asset("other", "预览")
        self.success(
            "asset.read", {"assetVersion": other["assetVersion"], "offset": 0, "length": 1}
        )
        for kind in ("asset.read", "workspace.catalog"):
            with self.subTest(method=kind):
                item = self.asset(kind, kind)
                args = (
                    {"assetVersion": item["assetVersion"], "offset": 0, "length": 1}
                    if kind == "asset.read"
                    else {"kind": "asset", "nameContains": kind}
                )
                replies = []

                def inspect(replies=replies, kind=kind, args=args):
                    if not replies and self.workspace._connection.in_transaction:
                        replies.append(None)
                        replies[0] = self.request(kind, args)

                actor = self.engine.open_session("owner", self.rights, revalidate=inspect)
                self.assertTrue(
                    self.success("asset.delete", self.removal(item), session=actor)["deleted"]
                )
                self.assertEqual(len(replies), 1)
                self.assertFalse(replies[0]["ok"])
                self.assertEqual(replies[0]["error"]["code"], "RESOURCE_DENIED")

    def test_rollback_never_exposes_a_finished_result_inside_authorization(self):
        item = self.asset()
        replies = []
        status = {"requestId": "rollback"}

        def inspect():
            db = self.workspace._connection
            if (
                not replies
                and db.in_transaction
                and db.execute(
                    "SELECT 1 FROM command_receipt WHERE request_id='rollback'"
                ).fetchone()
            ):
                replies.append(None)
                replies[0] = self.request("request.status", status)
                raise DeskWeaveError("ACCESS_DENIED", "synthetic")

        actor = self.engine.open_session("owner", self.rights, revalidate=inspect)
        self.denied(
            "ACCESS_DENIED",
            "asset.delete",
            self.removal(item),
            session=actor,
            request_id="rollback",
        )
        self.assertEqual(len(replies), 1)
        self.assertFalse(replies[0]["ok"])
        self.assertEqual(replies[0]["error"]["code"], "RESOURCE_DENIED")
        self.assertEqual(self.success("request.status", status)["state"], "notReceived")
        self.assertTrue(
            self.success("asset.delete", self.removal(item), request_id="rollback")["deleted"]
        )

    def test_skipped_catalog_pins_cannot_reappear_after_clock_rollback(self):
        self.asset("left", "Alpha")
        item = self.asset("right", "Zulu")
        params = {"kind": "asset", "order": "nameAsc", "pageSize": 1}
        first = self.success("workspace.catalog", params)
        cursor = {**params, "cursor": first["nextCursor"]}
        self.assertEqual(self.success("workspace.catalog", cursor)["items"][0]["id"], "right")
        self.now[0] += 301
        self.assertTrue(self.success("asset.delete", self.removal(item))["deleted"])
        self.now[0] -= 10
        self.denied("CURSOR_EXPIRED", "workspace.catalog", cursor)

    def test_revoking_catalog_reader_releases_unread_asset_pins(self):
        first = self.asset("a", "a")
        blocked = self.asset("b", "b")
        last = self.asset("c", "c")
        scope = {"kind": "asset", "order": "nameAsc", "pageSize": 1}
        permissions = {"asset.read"}
        reader = self.engine.open_session("catalog-reader", permissions, authorization_version=1)
        page = self.success("workspace.catalog", scope, session=reader)
        self.assertEqual(
            page["items"], [{"id": "a", "name": "a", "version": first["assetVersion"]}]
        )
        self.assertIsNotNone(page["nextCursor"])
        original = {**scope, "cursor": page["nextCursor"]}
        removal = self.removal(blocked)
        self.denied("ASSET_REFERENCED", "asset.delete", removal, session=self.editor)

        self.engine.revoke_client(reader.client_id)
        self.denied("ACCESS_DENIED", "workspace.catalog", original, session=reader)
        self.denied(
            "ACCESS_DENIED", "query.close", {"snapshotId": page["snapshotId"]}, session=reader
        )
        successor = self.engine.open_session(reader.client_id, permissions, authorization_version=2)
        self.assertNotEqual(successor.id, reader.id)
        self.denied("CURSOR_EXPIRED", "workspace.catalog", original, session=successor)
        self.assertTrue(self.success("asset.delete", removal, session=self.editor)["deleted"])

        fresh = self.success("workspace.catalog", scope, session=successor)
        self.assertNotEqual(fresh["snapshotId"], page["snapshotId"])
        self.assertEqual(fresh["items"], page["items"])
        self.assertIsNotNone(fresh["nextCursor"])
        following = {**scope, "cursor": fresh["nextCursor"]}
        tail = self.success("workspace.catalog", following, session=successor)
        self.assertEqual(tail["items"], [{"id": "c", "name": "c", "version": last["assetVersion"]}])
        self.assertEqual(tail["snapshotId"], fresh["snapshotId"])
        self.assertIsNone(tail["nextCursor"])
        close = {"snapshotId": fresh["snapshotId"]}
        self.assertTrue(self.success("query.close", close, session=successor)["closed"])
        self.denied("CURSOR_EXPIRED", "workspace.catalog", following, session=successor)

    def test_receipt_write_failure_rolls_back_versions_name_and_tombstone(self):
        item = self.asset()
        params = self.removal(item)
        with patch(
            "deskweave.engine.asset_deletion.write_receipt",
            side_effect=DeskWeaveError("STORAGE_ERROR", "synthetic"),
        ):
            self.denied("STORAGE_ERROR", "asset.delete", params, request_id="retry")
        self.assertEqual(
            self.success("request.status", {"requestId": "retry"})["state"], "notReceived"
        )
        self.assertEqual(self.assets.get(item["assetVersion"])["asset_id"], "line")
        with self.assertRaises(DeskWeaveError) as taken:
            self.asset("other")
        self.assertEqual(taken.exception.code, "NAME_CONFLICT")
        self.assertTrue(self.success("asset.delete", params, request_id="retry")["deleted"])
