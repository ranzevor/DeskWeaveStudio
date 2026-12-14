from unittest.mock import patch

from deskweave.adapters.assets import Assets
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
