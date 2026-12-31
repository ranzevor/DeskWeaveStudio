import io
from contextlib import contextmanager

from PIL import Image

from deskweave.adapters.assets import Assets
from deskweave.engine.service import Engine
from tests.engine.test_service import EngineCase, workflow


class CatalogIntervalTests(EngineCase):
    def make_engine(self):
        return Engine(
            self.workspace,
            clock=lambda: self.now[0],
            monotonic=lambda: self.elapsed[0],
            threaded=False,
        )

    def setUp(self):
        super().setUp()
        self.reader = self.engine.open_session("catalog-reader", {"workflow.read", "asset.read"})
        self.assets = Assets(self.workspace)

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def put(self, kind, identity, name, base=None):
        if kind == "workflow":
            version = self.save(workflow(identity, name), base=base)["revision"]
        else:
            with io.BytesIO() as stream:
                Image.new("RGB", (2, 2), "red").save(stream, format="PNG")
                stream.seek(0)
                version = self.assets.put(identity, name, "image", stream, expected_version=base)[
                    "assetVersion"
                ]
        return {"id": identity, "name": name, "version": version}

    def page(self, params):
        return self.success("workspace.catalog", params, session=self.reader)

    def close_page(self, page):
        self.assertEqual(
            self.success("query.close", {"snapshotId": page["snapshotId"]}, session=self.reader),
            {"closed": True},
        )

    def handles(self):
        with self.workspace.transaction() as db:
            return (
                tuple(tuple(row) for row in db.execute("SELECT * FROM query_snapshot ORDER BY id")),
                tuple(
                    tuple(row) for row in db.execute("SELECT * FROM query_cursor ORDER BY token")
                ),
                set(self.engine.contents.resources),
            )

    @contextmanager
    def overlapping_interval(self, table, version, end):
        # Only the synthetic historical interval participates in the fault.
        with self.workspace.transaction() as db:
            original = db.execute(f"SELECT valid_until FROM {table} WHERE id=?", (version,))
            previous = original.fetchone()[0]
            self.assertLess(previous, end)
            self.assertEqual(
                db.execute(f"UPDATE {table} SET valid_until=? WHERE id=?", (end, version)).rowcount,
                1,
            )
        try:
            yield
        finally:
            with self.workspace.transaction() as db:
                db.execute(f"UPDATE {table} SET valid_until=? WHERE id=?", (previous, version))

    def reject(self, params):
        label = "流程" if params["kind"] == "workflow" else "资产"
        before = self.handles()
        reply = self.request("workspace.catalog", params, session=self.reader)
        identities = [item["id"] for item in reply.get("result", {}).get("items", ())]
        duplicate = len(identities) != len(set(identities))
        try:
            self.assertEqual(
                reply.get("error"),
                {
                    "code": "STORAGE_CORRUPT",
                    "message": f"{label}目录快照中同一{label}存在多个有效版本。",
                    "retry": "never",
                },
                f"success={reply['ok']}; duplicateIdentity={duplicate}",
            )
            self.assertNotIn("result", reply)
            self.assertEqual(self.handles(), before)
        finally:
            if reply["ok"] and params.get("cursor") is None:
                self.close_page(reply["result"])

    def asset_catalog_owners(self, version):
        page = self.success("asset.references", {"assetVersion": version}, session=self.reader)
        owners = {
            item["ownerId"] for item in page["references"] if item["ownerKind"] == "querySnapshot"
        }
        self.close_page(page)
        return owners

    def check_catalog(self, kind):
        table = "revision" if kind == "workflow" else "asset_version"
        first = self.put(kind, "a", "Catalog A")
        archived = self.put(kind, "b", "Archived")
        selected = self.put(kind, "b", "Catalog B", archived["version"])
        third = self.put(kind, "c", "Catalog C")
        fourth = self.put(kind, "d", "Catalog D")
        choices = (first, selected, third, fourth)
        snapshots, continuations, affected = [], [], []
        for order, name, expected in (
            ("nameAsc", "CATALOG", choices),
            ("nameDesc", "CATALOG", choices[::-1]),
            ("updatedDesc", "CATALOG", choices[::-1]),
            ("nameAsc", "", choices),
        ):
            params = {"kind": kind, "order": order, "nameContains": name, "pageSize": 1}
            page = self.page(params)
            identity = page["snapshotId"]
            snapshots.append(identity)
            self.assertEqual(page["items"], [expected[0]])
            selected_index = expected.index(selected)
            for index, item in enumerate(expected[1:], 1):
                self.assertIsNotNone(page["nextCursor"])
                reply_params = params | {"cursor": page["nextCursor"]}
                page = self.page(reply_params)
                self.assertEqual((page["snapshotId"], page["items"]), (identity, [item]))
                continuations.append((reply_params, page))
                if index in (selected_index - 1, selected_index):
                    affected.append((reply_params, index == selected_index))
            self.assertIsNone(page["nextCursor"])

        current = self.put(kind, "b", "Catalog B", selected["version"])
        fresh = self.page({"kind": kind})
        self.assertEqual(fresh["items"], [current, fourth, third, first])
        self.close_page(fresh)
        with self.workspace.transaction() as db:
            end = db.execute(
                f"SELECT sequence FROM {table} WHERE id=?", (current["version"],)
            ).fetchone()[0]
        if kind == "asset":
            self.assertEqual(self.asset_catalog_owners(selected["version"]), set(snapshots))

        with self.overlapping_interval(table, archived["version"], end):
            for params, direct in affected:
                with self.subTest(
                    order=params["order"], name=params["nameContains"], direct=direct
                ):
                    self.reject(params)
            # The end of the old interval is exclusive at the new watermark.
            page = self.page({"kind": kind})
            self.assertEqual(page["items"], [current, fourth, third, first])
            self.close_page(page)
        for params, expected in continuations:
            self.assertEqual(self.page(params), expected)
        if kind == "asset":
            self.assertEqual(self.asset_catalog_owners(selected["version"]), set(snapshots))

        with self.overlapping_interval(table, archived["version"], end + 1):
            for params in (
                {"kind": kind, "nameContains": "Catalog B"},
                {"kind": kind, "nameContains": "CATALOG", "order": "nameAsc", "pageSize": 1},
                {"kind": kind},
            ):
                with self.subTest(first_page=params):
                    self.reject(params)
            page = self.page({"kind": kind, "nameContains": "Catalog D"})
            self.assertEqual(page["items"], [fourth])
            self.close_page(page)
        if kind == "asset":
            self.assertEqual(self.asset_catalog_owners(selected["version"]), set(snapshots))

    def test_workflow_catalog_rejects_overlapping_selected_versions(self):
        self.check_catalog("workflow")

    def test_asset_catalog_rejects_overlapping_selected_versions(self):
        self.check_catalog("asset")
