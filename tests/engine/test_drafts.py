"""Exercise local draft writes, recovery and discard through the document boundary."""

import hashlib
from uuid import uuid4

from deskweave.adapters.assets import Assets
from deskweave.adapters.workspace import Workspace
from deskweave.contracts import method_schema, validate
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from tests.engine import test_assets
from tests.engine.test_service import EngineCase, workflow


def edit(document, text, version=1, expected=None, *, model=None, model_version=None):
    return {
        "workflowId": "hello",
        "editorId": document.editor_id,
        "editVersion": version,
        "expectedEditVersion": expected,
        "baseRevision": None,
        "source": {"kind": "inline", "text": text},
        "lastValidModel": {"kind": "inline", "value": model} if model is not None else None,
        "modelEditVersion": model_version,
    }


def upload(document, role, data):
    key = document.begin(role, len(data), hashlib.sha256(data).hexdigest())
    for start in range(0, len(data), 524_288):
        document.write(key, start, data[start : start + 524_288])
    return document.seal(key)


class DraftTests(EngineCase):
    asset = test_assets.AssetsTests.asset

    def setUp(self):
        super().setUp()
        self.editor = self.connect()
        definition = workflow()
        self.model = {
            "source": dumps(definition).decode(),
            "definition": definition,
            "dependencies": {},
        }

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def connect(self, owner="local-studio", version=1):
        return self.engine.open_session(
            owner,
            {"workflow.read", "workflow.write", "asset.read", "asset.write"},
            local=True,
            authorization_version=version,
            capabilities={"contentRefsV1"},
        )

    def call(self, document, method, params, key=None, *, error=None):
        reply = document.call(method, params, request_id=key or uuid4().hex)
        validate("urn:deskweave:message:1", reply)
        if error is not None:
            self.assertFalse(reply["ok"], reply)
            self.assertEqual(reply["error"]["code"], error, reply)
            return
        self.assertTrue(reply["ok"], reply)
        validate(method_schema(method, "result"), reply["result"])
        return reply["result"]

    def page(self, document, editor=None, cursor=None):
        return self.call(
            document,
            "draft.read",
            {"workflowId": "hello", "editorId": editor, "cursor": cursor, "pageSize": 1},
        )

    def test_reopen_preserves_unfinished_text_and_the_last_valid_model_separately(self):
        text = '{\r\n  "name": "未完成的编辑🧵'
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            first = edit(document, self.model["source"], model=self.model, model_version=1)
            self.assertEqual(self.call(document, "draft.write", first)["validationState"], "valid")
            self.call(document, "draft.write", edit(document, text, 2, 1), error="INVALID_ARGUMENT")
            later = edit(document, text, 3, 1, model=self.model, model_version=1)
            result = self.call(document, "draft.write", later, "last")
            self.assertEqual(result["validationState"], "invalid")
            self.assertGreater(result["diagnosticCount"], 0)

        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()
        with self.engine.open_document(self.editor, "hello", editor_id=identity) as restored:
            status = self.call(restored, "request.status", {"requestId": "last"})
            self.assertEqual((status["state"], status["result"]["editVersion"]), ("finished", 3))
            (item,) = self.page(restored, identity)["items"]
            self.assertEqual((item["editVersion"], item["modelEditVersion"]), (3, 1))
            self.assertEqual(restored.read(item["sourceResource"]["resourceId"]), text.encode())
            self.assertEqual(
                loads(restored.read(item["lastValidModelResource"]["resourceId"])), self.model
            )
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM revision").fetchone()[0], 0)

    def test_a_delayed_write_and_a_replayed_receipt_do_not_replace_a_newer_edit(self):
        with self.engine.open_document(self.editor, "hello") as document:
            first = edit(document, "{")
            self.call(document, "draft.write", first, "one")
            self.call(document, "draft.write", edit(document, "{{", 2, 1))
            replay = self.call(document, "draft.write", first, "one")
            self.assertEqual(replay["editVersion"], 1)
            late = edit(document, "{{{", 3, 1)
            self.call(document, "draft.write", late, "one", error="REQUEST_CONFLICT")
            self.call(document, "draft.write", late, error="REVISION_CONFLICT")
            (item,) = self.page(document, document.editor_id)["items"]
            self.assertEqual(item["editVersion"], 2)
            self.assertEqual(document.read(item["sourceResource"]["resourceId"]), b"{{")

    def test_separate_editors_share_discovery_but_not_write_access(self):
        with (
            self.engine.open_document(self.editor, "hello") as left,
            self.engine.open_document(self.editor, "hello") as right,
        ):
            self.assertNotEqual(left.editor_id, right.editor_id)
            self.call(left, "draft.write", edit(left, "["))
            self.call(right, "draft.write", edit(right, "{"))
            with self.assertRaises(DeskWeaveError) as busy:
                self.engine.open_document(self.editor, "hello", editor_id=left.editor_id)
            self.assertEqual(busy.exception.code, "WORKSPACE_BUSY")
            self.call(right, "draft.write", edit(left, "late", 2, 1), error="RESOURCE_DENIED")
            first = self.page(left)
            self.assertIsNotNone(first["nextCursor"])
            second = self.page(left, cursor=first["nextCursor"])
            self.assertIsNone(second["nextCursor"])
            items = first["items"] + second["items"]
            self.assertEqual(
                {item["editorId"] for item in items}, {left.editor_id, right.editor_id}
            )
            self.assertEqual([item["editVersion"] for item in items], [1, 1])
        for outsider in (self.connect("other"), self.connect(version=2)):
            with self.assertRaises(DeskWeaveError) as denied:
                self.engine.open_document(outsider, "hello", editor_id=left.editor_id)
            self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        with self.assertRaises(DeskWeaveError):
            self.engine.open_document(self.remote, "hello")

    def test_large_source_and_model_are_bound_to_their_document(self):
        source = b" " * 1_048_576 + self.model["source"].encode()
        with (
            self.engine.open_document(self.editor, "hello") as window,
            self.engine.open_document(self.editor, "hello") as other,
        ):
            args = edit(window, "", model_version=1)
            args["source"] = upload(window, "source", source)
            args["lastValidModel"] = upload(window, "model", dumps(self.model))
            self.call(
                other,
                "draft.write",
                {**args, "editorId": other.editor_id},
                error="CONTENT_REFERENCE_INVALID",
            )
            item = self.call(window, "draft.write", args)
            ref = item["sourceResource"]
            self.assertEqual(ref["length"], len(source))
            self.assertEqual(window.read(ref["resourceId"]), source)
            with self.assertRaises(DeskWeaveError):
                other.read(ref["resourceId"])
            public = self.request(
                "resource.read", {"resourceId": ref["resourceId"], "offset": 0, "length": 1}
            )
            self.assertEqual(public["error"]["code"], "RESOURCE_NOT_FOUND")

    def test_invalid_source_recovery_includes_the_full_diagnostics_resource(self):
        value = {**workflow(), **{f"extra-{n}": n for n in range(101)}}
        with self.engine.open_document(self.editor, "hello") as document:
            self.call(document, "draft.write", edit(document, dumps(value).decode()))
            (item,) = self.page(document, document.editor_id)["items"]
            self.assertEqual((item["validationState"], item["diagnosticCount"]), ("invalid", 101))
            self.assertIsNone(item["lastValidModelResource"])
            diagnostics = loads(document.read(item["diagnosticsResource"]["resourceId"]))
            self.assertEqual(len(diagnostics), 101)
            self.assertEqual(item["diagnostics"], diagnostics[:100])

    def test_discard_blocks_a_late_initial_write_and_a_reopen(self):
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            self.call(document, "draft.write", edit(document, "{"))
            discard = {"workflowId": "hello", "editorId": identity, "expectedEditVersion": 1}
            self.call(
                document,
                "draft.discard",
                {**discard, "expectedEditVersion": 2},
                error="REVISION_CONFLICT",
            )
            result = self.call(document, "draft.discard", discard)
            self.assertEqual((result["discarded"], result["editVersion"]), (True, 1))
            delayed = document.call("draft.write", edit(document, "old"), request_id="late")
            self.assertFalse(delayed["ok"], delayed)
        with self.assertRaises(DeskWeaveError) as denied:
            self.engine.open_document(self.editor, "hello", editor_id=identity)
        self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        with self.engine.open_document(self.editor, "hello") as fresh:
            self.assertNotEqual(fresh.editor_id, identity)
            self.assertEqual(self.page(fresh)["items"], [])

    def test_restart_can_query_only_the_confirmed_discard_of_another_editor(self):
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            self.call(document, "draft.write", edit(document, "{"), "write-old")
            result = self.call(
                document,
                "draft.discard",
                {"workflowId": "hello", "editorId": identity, "expectedEditVersion": 1},
                "discard-old",
            )
            with self.assertRaises(DeskWeaveError):
                document.begin("source", 0, hashlib.sha256(b"").hexdigest())
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()
        params = {"requestId": "discard-old"}
        with self.engine.open_document(self.editor, "hello") as recovery:
            status = self.call(recovery, "request.status", params)
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["result"], result)
            self.call(
                recovery, "request.status", {"requestId": "write-old"}, error="RESOURCE_DENIED"
            )
        for session, flow in ((self.connect(version=2), "hello"), (self.editor, "another")):
            with self.engine.open_document(session, flow) as other:
                self.call(other, "request.status", params, error="RESOURCE_DENIED")
        with self.assertRaises(DeskWeaveError):
            self.engine.open_document(self.editor, "hello", editor_id=identity)

    def test_successor_reads_the_original_receipt_after_committing_a_newer_edit(self):
        first_session = self.editor
        with self.engine.open_document(first_session, "hello") as first:
            editor_id = first.editor_id
            original = self.call(
                first,
                "draft.write",
                edit(first, self.model["source"], model=self.model, model_version=1),
                "first-edit",
            )
        self.engine.close_session(first_session.id)

        second_session = self.connect(first_session.client_id, first_session.authorization_version)
        self.assertNotEqual(second_session.id, first_session.id)
        text = '{\r\n  "name": "未完成的编辑🧵'
        with self.engine.open_document(second_session, "hello", editor_id=editor_id) as second:
            updated = self.call(
                second,
                "draft.write",
                edit(second, text, 2, 1, model=self.model, model_version=1),
                "second-edit",
            )
            self.assertEqual(updated["editVersion"], 2)

            status = self.call(second, "request.status", {"requestId": "first-edit"})
            self.assertEqual(
                status,
                {
                    "requestId": "first-edit",
                    "state": "finished",
                    "operationId": None,
                    "result": original,
                },
            )
            self.assertEqual(status["result"]["editVersion"], 1)
            self.call(
                second,
                "draft.write",
                edit(second, "{", 3, 1, model=self.model, model_version=1),
                "stale-edit",
                error="REVISION_CONFLICT",
            )

            (item,) = self.page(second, editor_id)["items"]
            self.assertEqual((item["editVersion"], item["modelEditVersion"]), (2, 1))
            self.assertEqual(second.read(item["sourceResource"]["resourceId"]), text.encode())
            self.assertEqual(
                loads(second.read(item["lastValidModelResource"]["resourceId"])), self.model
            )

    def test_only_fixed_child_references_can_be_recovered_and_scope_is_rechecked(self):
        child = workflow("child")
        revision = self.save(child)["revision"]
        binding = {"kind": "workflow", "workflowId": "child", "revision": revision}
        root = workflow()
        root["resources"] = {"child": {"kind": "workflow"}}
        model = {
            "source": dumps(root).decode(),
            "definition": root,
            "dependencies": {"child": {**binding, "definition": child, "dependencies": {}}},
        }
        with self.engine.open_document(self.editor, "hello") as doc:
            identity = doc.editor_id
            item = self.call(
                doc, "draft.write", edit(doc, model["source"], model=model, model_version=1)
            )
            ref = item["lastValidModelResource"]
            self.assertEqual(loads(doc.read(ref["resourceId"]))["dependencies"], {"child": binding})
            model["dependencies"] = {"child": binding}
            self.call(doc, "draft.write", edit(doc, "{", 2, 1, model=model, model_version=1))
        for rights in ({"workflow.write"}, {"workflow.write", "workflow.read"}):
            restricted = self.engine.open_session(
                "local-studio", rights, local=True, workflow_ids={"hello"}
            )
            with self.engine.open_document(restricted, "hello", editor_id=identity) as window:
                self.call(
                    window,
                    "draft.read",
                    {"workflowId": "hello", "editorId": identity, "cursor": None, "pageSize": 1},
                    error="ACCESS_DENIED",
                )

    def test_discovery_filters_denied_descendants_before_paging_and_hides_the_owner(self):
        self.assets = Assets(self.workspace)
        asset = self.asset()
        leaf_id = self.save(workflow("leaf"))["revision"]
        leaf = {"kind": "workflow", "workflowId": "leaf", "revision": leaf_id}
        child = workflow("child")
        child["resources"] = {"leaf": {"kind": "workflow"}}
        child_id = self.success(
            "workflow.save",
            {
                "workflowId": "child",
                "definition": child,
                "draftVersion": 1,
                "baseRevision": None,
                "dependencies": {"leaf": leaf},
            },
        )["revision"]

        root = workflow()
        root["resources"] = {"call": {"kind": "workflow"}, "line": {"kind": "trajectory"}}
        model = {
            "source": dumps(root).decode(),
            "definition": root,
            "dependencies": {
                "call": {"kind": "workflow", "workflowId": "child", "revision": child_id},
                "line": test_assets.AssetsTests.binding(asset),
            },
        }
        with self.engine.open_document(self.editor, "hello") as doc:
            hidden = doc.editor_id
            self.call(doc, "draft.write", edit(doc, model["source"], model=model, model_version=1))
        allowed = set()
        for raw in ("{", "["):
            with self.engine.open_document(self.editor, "hello") as doc:
                self.call(doc, "draft.write", edit(doc, raw))
                allowed.add(doc.editor_id)

        limited = self.engine.open_session(
            "local-studio", self.editor.permissions, local=True, workflow_ids={"hello", "child"}
        )
        with self.engine.open_document(limited, "hello", read_only=True) as recovery:
            first = self.page(recovery)
            self.assertIsNotNone(first["nextCursor"])
            last = self.page(recovery, cursor=first["nextCursor"])
            self.assertIsNone(last["nextCursor"])
            self.assertEqual({r["editorId"] for r in first["items"] + last["items"]}, allowed)
            self.call(
                recovery,
                "draft.read",
                {"workflowId": "hello", "editorId": hidden, "cursor": None, "pageSize": 1},
                error="ACCESS_DENIED",
            )
        query = {"assetVersion": asset["assetVersion"]}
        private = self.success("asset.references", query, session=limited)
        self.assertEqual((private["totalReferences"], private["hiddenReferences"]), (1, 1))
        self.assertEqual(private["references"], [])
        visible = self.success("asset.references", query)
        self.assertEqual(visible["references"][0]["ownerId"], hidden)
        denied = self.request(
            "asset.delete",
            {"assetId": "line", "expectedCurrentVersion": asset["assetVersion"]},
            session=limited,
        )
        self.assertEqual(denied["error"]["code"], "ASSET_REFERENCED")

    def test_draft_text_with_identical_bytes_survives_asset_reclamation(self):
        self.assets = Assets(self.workspace)
        item = self.asset()
        original = self.directory / "objects/sha256" / item["sha256"]
        text = original.read_text(encoding="utf-8")
        with self.engine.open_document(self.editor, "hello") as document:
            identity = document.editor_id
            self.call(document, "draft.write", edit(document, text))
        self.success(
            "asset.delete", {"assetId": "line", "expectedCurrentVersion": item["assetVersion"]}
        )
        self.engine.close()
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()
        with self.engine.open_document(self.editor, "hello", editor_id=identity) as document:
            (entry,) = self.page(document, identity)["items"]
            self.assertEqual(document.read(entry["sourceResource"]["resourceId"]), text.encode())
            self.call(
                document,
                "draft.discard",
                {"workflowId": "hello", "editorId": identity, "expectedEditVersion": 1},
            )
        self.engine.close()
        with Workspace(self.directory):
            self.assertFalse(original.exists())

    def test_an_old_version_in_the_retained_model_protects_the_entire_asset(self):
        self.assets = Assets(self.workspace)
        old = self.asset()
        head = self.asset(x=2, base=old["assetVersion"])
        definition = workflow()
        definition["resources"] = {"line": {"kind": "trajectory"}}
        model = {
            "definition": definition,
            "source": dumps(definition).decode(),
            "dependencies": {"line": test_assets.AssetsTests.binding(old)},
        }
        removal = {"assetId": "line", "expectedCurrentVersion": head["assetVersion"]}
        with self.engine.open_document(self.editor, "hello") as document:
            self.call(
                document,
                "draft.write",
                edit(document, model["source"], model=model, model_version=1),
            )
            self.call(
                document, "draft.write", edit(document, "{", 2, 1, model=model, model_version=1)
            )
            refs = self.success("asset.references", {"assetVersion": old["assetVersion"]})
            self.assertEqual(refs["totalReferences"], 1)
            self.assertEqual(
                self.request("asset.delete", removal)["error"]["code"], "ASSET_REFERENCED"
            )
            self.call(
                document,
                "draft.discard",
                {"workflowId": "hello", "editorId": document.editor_id, "expectedEditVersion": 2},
            )
        self.assertEqual(self.success("asset.delete", removal)["removedVersionCount"], 2)
