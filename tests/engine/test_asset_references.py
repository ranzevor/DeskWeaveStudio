from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.adapters.workspace import utc_time
from deskweave.engine.run_planning import RunService
from tests.engine import test_assets, test_runs
from tests.engine.test_service import EngineCase


class AssetReferenceTests(EngineCase):
    asset = test_assets.AssetsTests.asset
    binding = staticmethod(test_assets.AssetsTests.binding)
    params = test_assets.AssetsTests.params
    bound = test_assets.AssetsTests.bound
    saved = test_runs.RunTests.saved

    def setUp(self):
        super().setUp()
        self.assets = Assets(self.workspace)
        self.editor = self.engine.open_session(
            "manager",
            {
                "workflow.write",
                "workflow.read",
                "asset.read",
                "asset.write",
                "run.execute",
                "run.read",
            },
            local=True,
        )

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def references(self, *, session=None, **params):
        return self.success("asset.references", params, session=session)

    def test_missing_asset_and_version_have_distinct_errors_and_create_no_snapshot(self):
        asset = self.asset()
        snapshots = []
        for scope, params, version in (
            ("asset", {"assetId": asset["assetId"]}, None),
            ("version", {"assetVersion": asset["assetVersion"]}, asset["assetVersion"]),
        ):
            with self.subTest(scope=scope):
                page = self.references(**params)
                self.assertEqual(page["scope"], scope)
                self.assertEqual(page["assetId"], asset["assetId"])
                self.assertEqual(page["assetVersion"], version)
                self.assertEqual(page["currentVersion"], asset["assetVersion"])
                self.assertEqual(page["versionCount"], 1)
                self.assertEqual((page["totalReferences"], page["hiddenReferences"]), (0, 0))
                self.assertEqual(page["references"], [])
                self.assertIsNone(page["nextCursor"])
                snapshots.append(page["snapshotId"])

        for params, message in (
            (
                {"assetId": "missing-asset"},
                "指定资产标识不对应当前工作空间的资产记录。",
            ),
            (
                {"assetVersion": "missing-version"},
                "指定资产版本不对应当前工作空间的资产版本记录。",
            ),
        ):
            with self.subTest(params=params):
                reply = self.request("asset.references", params)
                self.assertFalse(reply["ok"], reply)
                self.assertEqual(
                    reply["error"],
                    {"code": "ASSET_NOT_FOUND", "message": message, "retry": "never"},
                )
                denied = self.request("asset.references", params, session=self.remote)
                self.assertFalse(denied["ok"], denied)
                self.assertEqual(denied["error"]["code"], "ACCESS_DENIED")
                with self.workspace.transaction() as db:
                    self.assertCountEqual(
                        [row[0] for row in db.execute("SELECT id FROM query_snapshot")], snapshots
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM query_cursor").fetchone()[0], 0
                    )

        for snapshot in snapshots:
            self.success("query.close", {"snapshotId": snapshot})

    def test_large_draft_page_retains_members_but_never_pins_the_original_asset(self):
        item = self.asset()
        version = item["assetVersion"]
        now = utc_time()
        with self.workspace.transaction() as db:
            # Only the ownership and reference indexes participate in this query.
            db.executemany(
                "INSERT INTO draft VALUES('doc',?1,?2,1,NULL,1,?3,?3,1,'valid',?3,?4)",
                (
                    (f"{i:032x}", "other" if i == 0 else "manager", item["sha256"], now)
                    for i in range(12_001)
                ),
            )
            db.execute(
                "INSERT INTO draft_asset_ref SELECT workflow_id,editor_id,? FROM draft",
                (version,),
            )

        scope = {"assetId": "line", "pageSize": 1}
        page = self.references(**scope)
        self.assertEqual((page["totalReferences"], page["hiddenReferences"]), (12_001, 1))
        self.assertEqual(page["references"][0]["ownerId"], f"{1:032x}")
        with self.workspace.transaction() as db:
            db.execute("DELETE FROM draft WHERE owner_principal='manager'")
        hidden = self.references(assetVersion=version)
        self.assertEqual((hidden["totalReferences"], hidden["hiddenReferences"]), (1, 1))
        self.assertEqual(hidden["references"], [])
        removal = {"assetId": "line", "expectedCurrentVersion": version}
        self.assertEqual(self.request("asset.delete", removal)["error"]["code"], "ASSET_REFERENCED")
        with self.workspace.transaction() as db:
            db.execute("DELETE FROM draft")
        self.assertTrue(self.success("asset.delete", removal)["deleted"])
        second = self.references(**scope, cursor=page["nextCursor"])
        self.assertEqual(second["references"][0]["ownerId"], f"{2:032x}")
        self.success("query.close", {"snapshotId": page["snapshotId"]})
        with self.workspace.transaction() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM temp.reference_draft").fetchone())

    def test_old_versions_are_deduplicated_and_later_writes_do_not_move_pages(self):
        first = self.asset()
        old = first["assetVersion"]
        dependency = self.binding(first)
        owners = sorted(
            self.bound(identity, {"one": dependency, "same": dependency})["revision"]
            for identity in ("left", "right")
        )
        head = self.asset(base=old)["assetVersion"]
        current = self.references(assetVersion=head)
        self.assertEqual((current["scope"], current["versionCount"]), ("version", 2))
        self.assertEqual((current["totalReferences"], current["references"]), (0, []))
        page = self.references(assetId="line", pageSize=1)
        self.assertEqual((page["scope"], page["assetVersion"]), ("asset", None))
        self.assertEqual((page["totalReferences"], page["hiddenReferences"]), (2, 0))
        self.assertEqual(page["references"][0]["ownerId"], owners[0])
        self.assertEqual(page["references"][0]["assetVersion"], old)
        reader = self.engine.open_session(
            "restricted", {"asset.read", "workflow.read"}, workflow_ids={"left"}
        )
        visible = self.references(assetVersion=old, session=reader)
        self.assertEqual((visible["totalReferences"], visible["hiddenReferences"]), (2, 1))
        self.assertEqual(len(visible["references"]), 1)
        self.bound("later", {"line": dependency})
        latest = self.asset(base=head)["assetVersion"]
        following = {"assetId": "line", "pageSize": 1, "cursor": page["nextCursor"]}
        second = self.references(**following)
        self.assertEqual(self.references(**following), second)
        self.assertEqual(second["references"][0]["ownerId"], owners[1])
        self.assertIsNone(second["nextCursor"])
        for field in ("snapshotId", "snapshotAt", "expiresAt", "currentVersion", "versionCount"):
            self.assertEqual(second[field], page[field])
        self.assertEqual(second["currentVersion"], head)
        fresh = self.references(assetVersion=old)
        self.assertEqual((fresh["currentVersion"], fresh["totalReferences"]), (latest, 3))

    def test_cursor_requires_same_scope_reader_page_size_and_unexpired_snapshot(self):
        asset = self.asset()
        for identity in ("one", "two"):
            self.bound(identity, {"line": self.binding(asset)})
        params = {"assetId": "line", "pageSize": 1}
        page = self.references(**params)
        cursor = page["nextCursor"]
        other = self.engine.open_session("manager", {"asset.read", "workflow.read"})
        for scope, reader in (
            ({"assetVersion": asset["assetVersion"], "pageSize": 1}, self.editor),
            ({"assetId": "line", "pageSize": 2}, self.editor),
            (params, other),
        ):
            reply = self.request("asset.references", {**scope, "cursor": cursor}, session=reader)
            self.assertEqual(reply["error"]["code"], "CURSOR_EXPIRED")
        self.now[0] += 299
        last = self.references(**params, cursor=cursor)
        self.assertEqual(last["expiresAt"], page["expiresAt"])
        self.now[0] += 1
        reply = self.request("asset.references", {**params, "cursor": cursor})
        self.assertEqual(reply["error"]["code"], "CURSOR_EXPIRED")

    def test_reusing_an_asset_name_keeps_revision_and_run_on_the_original_asset(self):
        name, new_name = "线条", "改名线条"
        asset = self.asset("original", name)
        asset_id, version = asset["assetId"], asset["assetVersion"]
        workflow = test_runs.definition("uses-original")
        workflow["resources"] = {"line": {"kind": "trajectory"}}
        start = self.saved(workflow, {"line": self.binding(asset)})
        accepted = self.success("run.start", start)
        self.assertTrue(accepted["accepted"])

        renamed = self.asset(asset_id, new_name, base=version)
        replacement = self.asset("replacement", name, x=9)

        original = self.references(assetId=asset_id)
        self.assertEqual(
            (original["assetId"], original["currentVersion"], original["versionCount"]),
            (asset_id, renamed["assetVersion"], 2),
        )
        self.assertCountEqual(
            [
                (row["ownerKind"], row["ownerId"], row["assetVersion"])
                for row in original["references"]
                if row["ownerKind"] in {"revision", "run"}
            ],
            [("revision", start["revision"], version), ("run", accepted["runId"], version)],
        )
        reused = self.references(assetId=replacement["assetId"])
        self.assertEqual(
            (reused["assetId"], reused["currentVersion"], reused["totalReferences"]),
            (replacement["assetId"], replacement["assetVersion"], 0),
        )
        stored = self.success(
            "workflow.read", {"workflowId": start["workflowId"], "revision": start["revision"]}
        )
        binding = stored["dependencies"]["line"]
        self.assertEqual((binding["assetId"], binding["assetVersion"]), (asset_id, version))

        catalog = self.success("workspace.catalog", {"kind": "asset", "order": "nameAsc"})
        self.assertCountEqual(
            catalog["items"],
            [
                {"id": asset_id, "name": new_name, "version": renamed["assetVersion"]},
                {
                    "id": replacement["assetId"],
                    "name": name,
                    "version": replacement["assetVersion"],
                },
            ],
        )
        self.success("query.close", {"snapshotId": catalog["snapshotId"]})

    def test_run_and_frame_names_require_access_to_the_run_dependency_graph(self):
        asset = self.asset()
        child = self.saved(test_runs.definition("child"))
        root = test_runs.definition()
        root["name"] = "合成报表"
        root["resources"] = {"line": {"kind": "trajectory"}, "child": {"kind": "workflow"}}
        start = self.saved(
            root,
            {
                "line": self.binding(asset),
                "child": {"kind": "workflow", "workflowId": "child", "revision": child["revision"]},
            },
        )
        access = self.engine.run_access(self.editor)
        run = RunService(self.workspace).accept(access, "run", start)["runId"]
        page = self.references(assetId="line")
        self.assertEqual([r["ownerKind"] for r in page["references"]], ["frame", "revision", "run"])
        self.assertEqual(page["references"][-1]["ownerId"], run)
        observer = self.engine.open_session("observer", {"asset.read", "run.read"})
        observed = self.references(assetId="line", session=observer)
        self.assertEqual(observed["hiddenReferences"], 1)
        self.assertEqual([r["ownerKind"] for r in observed["references"]], ["frame", "run"])
        restricted = self.engine.open_session(
            "reader", {"asset.read", "run.read"}, workflow_ids={"root"}
        )
        hidden = self.references(assetId="line", session=restricted)
        self.assertEqual((hidden["totalReferences"], hidden["hiddenReferences"]), (3, 3))
        self.assertEqual(hidden["references"], [])
        self.assertIsNone(hidden["nextCursor"])
        self.assertNotIn("合成报表", str(hidden))
        self.assertNotIn(run, str(hidden))
        self.assertEqual(
            self.request("asset.references", {"assetId": "line"}, session=self.remote)["error"][
                "code"
            ],
            "ACCESS_DENIED",
        )

    def test_filtered_catalog_holds_even_unread_versions_until_its_owner_closes_it(self):
        self.asset("first", "aé")
        item = self.asset("second", "bé")
        scope = {"kind": "asset", "order": "nameAsc", "nameContains": "E\u0301", "pageSize": 1}
        catalog = self.success("workspace.catalog", scope)
        self.assertEqual(catalog["items"][0]["id"], "first")
        new = self.asset("second", "z", base=item["assetVersion"])
        self.success("workspace.catalog", scope)
        self.assertEqual(self.references(assetVersion=new["assetVersion"])["totalReferences"], 0)
        page = self.references(assetId="second")
        self.assertEqual(page["totalReferences"], 1)
        entry = page["references"][0]
        self.assertEqual(
            (entry["ownerKind"], entry["ownerId"]), ("querySnapshot", catalog["snapshotId"])
        )
        self.assertEqual(entry["assetVersion"], item["assetVersion"])
        other = self.engine.open_session("reader", {"asset.read"})
        self.assertEqual(self.references(session=other, assetId="second")["hiddenReferences"], 1)
        params = {"assetId": "second", "expectedCurrentVersion": new["assetVersion"]}
        self.assertEqual(self.request("asset.delete", params)["error"]["code"], "ASSET_REFERENCED")
        self.success("query.close", {"snapshotId": catalog["snapshotId"]})
        self.assertTrue(self.success("asset.delete", params)["deleted"])

    def test_live_backup_can_finish_and_asset_can_be_deleted_between_pages(self):
        first = self.asset()["assetVersion"]
        second = self.asset(base=first)["assetVersion"]
        with self.workspace.transaction() as db:
            upper = db.execute("SELECT MAX(sequence) FROM asset_version").fetchone()[0]
        head = self.asset(base=second)["assetVersion"]
        scope = {"assetId": "line", "pageSize": 1}
        ranges = [
            ("backup", "visible", upper - 1, "备份"),
            ("backup", "visible", upper, "备份"),
            ("backup", "hidden", upper, None),
        ]
        with patch.object(self.engine, "_asset_usage_ranges", return_value=ranges):
            a = self.references(**scope)
            b = self.references(**scope)
        self.assertEqual((a["totalReferences"], a["hiddenReferences"]), (4, 2))
        self.success("query.close", {"snapshotId": a["snapshotId"]})
        self.success("asset.delete", {"assetId": "line", "expectedCurrentVersion": head})
        last = self.references(**scope, cursor=b["nextCursor"])
        self.assertEqual(
            [page["references"][0]["assetVersion"] for page in (b, last)],
            sorted([first, second]),
        )
        self.assertIsNone(last["nextCursor"])
        self.success("query.close", {"snapshotId": b["snapshotId"]})
        result = self.request("asset.references", {**scope, "cursor": b["nextCursor"]})
        self.assertEqual(result["error"]["code"], "CURSOR_EXPIRED")
