"""Draft editing validates historical text separately from the document on screen."""

import json
from dataclasses import replace
from unittest.mock import patch

from deskweave.adapters.assets import Assets
from deskweave.contracts import validate
from deskweave.engine.draft_validation import validate_draft
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps
from tests.engine import test_assets as assets
from tests.engine.test_service import EngineCase, workflow


def model(value, dependencies=None):
    return {
        "source": dumps(value).decode(),
        "definition": value,
        "dependencies": dependencies or {},
    }


class DraftValidationTests(EngineCase):
    asset = assets.AssetsTests.asset
    binding = staticmethod(assets.AssetsTests.binding)
    params = assets.AssetsTests.params
    bound = assets.AssetsTests.bound

    def check(self, text, previous=None, version=None, *, session=None):
        params = {"workflowId": "hello", "editVersion": 3, "modelEditVersion": version}
        with self.workspace.transaction():
            return validate_draft(self.workspace, session or self.editor, params, text, previous)

    def test_history_must_parse_and_match_its_own_definition(self):
        value = workflow()
        value["variables"] = {"n": 1}
        original = model(value)
        current = json.dumps({**value, "variables": {"n": 1.0}}, indent=2)
        self.assertEqual(self.check(current, original, 3), ("valid", [], original, set(), set()))
        for broken in ('{"x":1,"x":2}', '{"x":NaN}', "{"):
            with self.subTest(source=broken):
                state, issues, _, _, _ = self.check(broken, original, 2)
                self.assertEqual(state, "invalid")
                self.assertEqual(issues[0]["code"], "INVALID_JSON")
                with self.assertRaises(DeskWeaveError):
                    self.check(broken, {**original, "source": broken}, 2)
        changed = json.dumps({**value, "variables": {"n": True}})
        for text, history, version in (
            (current, None, None),
            (current, original, 2),
            (changed, original, 3),
            ("{", {**original, "source": changed}, 2),
            ("{", model(workflow("other")), 2),
            ("{", original, 3),
            ("{", original, 4),
        ):
            with self.subTest(version=version), self.assertRaises(DeskWeaveError) as problem:
                self.check(text, history, version)
            self.assertEqual(problem.exception.code, "INVALID_ARGUMENT")

    def test_disconnected_nodes_are_editable_but_a_cycle_is_not_a_valid_model(self):
        value = workflow()
        value["nodes"][0]["on"]["next"] = None
        editable = model(value)
        self.assertEqual(self.check(editable["source"], editable, 3)[0], "valid")
        value["nodes"][0]["on"]["next"] = value["entry"]
        cycle = model(value)
        state, issues, _, _, _ = self.check(cycle["source"])
        self.assertEqual(state, "invalid")
        self.assertIn("GRAPH_CYCLE", {item["code"] for item in issues})
        with self.assertRaises(DeskWeaveError):
            self.check("{", cycle, 2)

    def test_source_errors_return_full_diagnostics_but_deadline_errors_propagate(self):
        source = json.dumps({**workflow(), **{f"extra/{i}": i for i in range(101)}})
        state, issues, _, _, _ = self.check(source)
        self.assertEqual((state, len(issues)), ("invalid", 101))
        self.assertTrue(all(item["fieldPath"].startswith("/extra~1") for item in issues))
        for item in issues:
            validate("urn:deskweave:query:1#/$defs/diagnosticsItem", item)
        with (
            self.workspace.transaction(),
            patch.object(
                self.workspace,
                "check_deadline",
                side_effect=DeskWeaveError("DEADLINE_EXCEEDED", "已超时。"),
            ),
        ):
            with self.assertRaises(DeskWeaveError) as problem:
                validate_draft(self.workspace, self.editor, {"workflowId": "hello"}, "{", None)
            self.assertEqual(problem.exception.code, "DEADLINE_EXCEEDED")

    def test_check_the_full_dependency_graph_and_return_only_direct_references(self):
        self.assets = Assets(self.workspace)
        self.editor = self.engine.open_session(
            "studio-draft", {"workflow.read", "workflow.write", "asset.read"}, local=True
        )
        nested = self.binding(self.asset())
        child = self.bound("child", {"line": nested})
        parent = self.bound("parent", {"nested": child})
        direct = self.binding(self.asset("other", "另一条"))
        bindings = {"parent": parent, "drawing": direct}
        previous = model(self.params("hello", bindings)["definition"], bindings)
        state, _, fixed, versions, revisions = self.check("{", previous, 2)
        self.assertEqual(set(fixed["dependencies"]["parent"]), {"workflowId", "revision", "kind"})
        self.assertEqual(
            (state, versions, revisions),
            ("invalid", {direct["assetVersion"]}, {parent["revision"]}),
        )
        for session in (
            replace(self.editor, workflow_ids={"hello", "parent"}),
            replace(self.editor, permissions={"workflow.read"}),
        ):
            with self.assertRaises(DeskWeaveError) as problem:
                self.check("{", previous, 2, session=session)
            self.assertEqual(problem.exception.code, "ACCESS_DENIED")
        direct["sha256"] = "0" * 64
        with self.assertRaises(DeskWeaveError) as problem:
            self.check("{", previous, 2)
        self.assertEqual(problem.exception.code, "DEPENDENCY_MISMATCH")
