import unittest

from deskweave.adapters.assets import Assets
from deskweave.adapters.input_operations import InputStore
from deskweave.contracts import method_schema, validate
from deskweave.engine.input_actions import prepare
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, loads
from tests.engine import test_assets
from tests.engine.test_runtime import node, operation, path
from tests.engine.test_service import ROOT, EngineCase


def request(action, fields, versions=None):
    item = node("draw", action, {"target": "main", **fields})
    item["title"] = "private title"
    params = {"intentId": "once", "targetToken": "window", "operation": item}
    if versions is not None:
        params["trajectoryVersions"] = versions
    validate(method_schema("input.submit", "params"), params)
    return params


class InputActionTests(unittest.TestCase):
    def test_display_click_checks_the_resolved_point_against_selected_pixels(self):
        layout = loads((ROOT / "examples/platform/macos-topology.json").read_bytes())
        selected = {**layout, "coverage": "selected", "displays": layout["displays"][:1]}
        main = {"kind": "point", "space": "displayPixels", "displayId": "main", "x": 0, "y": 0}

        def click(position):
            fields = {
                "position": position,
                "button": "left",
                "clicks": operation("add", 1, 1),
                "intervalMs": 0,
                "pressDurationMs": 10,
            }
            return prepare(
                None,
                request("pointer.click", fields),
                checkpoint=lambda: None,
                display_topology=selected,
            )

        for point in (main, main | {"x": 3023.75, "y": 1963.5}):
            result = click(operation("coalesce", path("inputs", "missing"), point))
            self.assertEqual(result.operation["params"]["position"], point)
            self.assertEqual(result.operation["params"]["clicks"], 2)
            self.assertEqual(result.event_count, 5)
        for position, code in (
            (main | {"x": 3024}, "INVALID_ARGUMENT"),
            (main | {"y": 1964}, "INVALID_ARGUMENT"),
            (main | {"displayId": "left"}, "RESOURCE_DENIED"),
            (main | {"displayId": "内建显示屏"}, "RESOURCE_DENIED"),
            ({"kind": "point", "space": "desktopPhysical", "x": 0, "y": 0}, "INVALID_ARGUMENT"),
            ({"kind": "location", "token": "location"}, "METHOD_UNAVAILABLE"),
        ):
            with self.subTest(position=position), self.assertRaises(DeskWeaveError) as caught:
                click({"$literal": position})
            self.assertEqual(caught.exception.code, code)
        selected["displays"][0]["pixelToNative"] = None
        with self.assertRaises(DeskWeaveError) as caught:
            click(main)
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")

    def test_display_input_rejects_other_operations_before_loading_assets(self):
        layout = loads((ROOT / "examples/platform/macos-topology.json").read_bytes())
        main = {"kind": "point", "space": "displayPixels", "displayId": "main", "x": 0, "y": 0}
        for params in (
            request("pointer.move", {"position": main, "durationMs": 0}),
            request("pointer.button", {"button": "left", "state": "down"}),
            request("input.trajectory", {"trajectory": "stroke"}, {"stroke": "version"}),
        ):
            with self.subTest(params=params), self.assertRaises(DeskWeaveError) as caught:
                prepare(None, params, checkpoint=lambda: None, display_topology=layout)
            self.assertEqual(caught.exception.code, "RESOURCE_DENIED")

    def test_expression_context_is_empty_and_only_resolved_fields_are_dispatched(self):
        fields = {
            "text": operation("coalesce", path("inputs", "message"), "织🧵"),
            "intervalMs": operation("add", 2, 3),
        }
        params = request("keyboard.text", fields)
        result = prepare(None, params, checkpoint=lambda: None)
        self.assertEqual(result.event_count, 2)
        self.assertEqual(
            result.operation["params"], {"target": "main", "text": "织🧵", "intervalMs": 5}
        )
        self.assertEqual(result.operation["id"], "draw")
        self.assertEqual(result.operation["on"], {})
        self.assertNotIn("private title", str(result.operation))
        self.assertNotIn("织🧵", repr(result))
        self.assertIsNone(result.asset)

    def test_expressions_still_obey_action_and_run_bounds(self):
        for text, interval, code in (
            (path("vars", "missing"), 0, "INVALID_ARGUMENT"),
            ("x", operation("add", 1_000, 1), "INVALID_ARGUMENT"),
            ("x", operation("divide", 1, 2), "INVALID_ARGUMENT"),
            ("x" * 100_001, 0, "LIMIT_EXCEEDED"),
        ):
            params = request("keyboard.text", {"text": text, "intervalMs": interval})
            with self.subTest(code=code), self.assertRaises(DeskWeaveError) as error:
                prepare(None, params, checkpoint=lambda: None)
            self.assertEqual(error.exception.code, code)

    def test_pointer_and_key_actions_use_the_workflow_event_costs(self):
        point = {"kind": "point", "space": "desktopPhysical", "x": 1, "y": -2}
        for action, fields, count in (
            ("keyboard.chord", {"keys": ["ControlLeft", "KeyA"], "pressDurationMs": 1}, 4),
            ("keyboard.down", {"key": "KeyA"}, 1),
            ("keyboard.up", {"key": "KeyA"}, 1),
            ("pointer.button", {"button": "left", "state": "down"}, 1),
            ("pointer.scroll", {"dx": -1.5, "dy": 0.25}, 1),
            ("pointer.delta", {"dx": 24, "dy": -32, "durationMs": 32}, 5),
            ("pointer.move", {"position": {"$literal": point}, "durationMs": 0}, 1),
            ("pointer.drag", {"button": "left", "from": point, "to": point, "durationMs": 0}, 4),
            (
                "pointer.click",
                {"button": "left", "position": point, "clicks": 2, "intervalMs": 10},
                5,
            ),
        ):
            with self.subTest(action=action):
                params = request(action, fields)
                result = prepare(None, params, checkpoint=lambda: None)
                self.assertEqual(result.event_count, count)
                self.assertEqual(result.operation["action"], action)
                validate(
                    method_schema("input.submit", "params"),
                    params | {"operation": result.operation},
                )


class InputAssetTests(EngineCase):
    asset = test_assets.AssetsTests.asset

    def setUp(self):
        super().setUp()
        self.assets = Assets(self.workspace)

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def test_replay_uses_pinned_bytes_and_requires_the_exact_trajectory_key(self):
        first = self.asset()
        self.asset(x=40, base=first["assetVersion"])
        binding = {"stroke": first["assetVersion"]}
        fields = {"trajectory": "stroke", "displayMapping": {"mode": "original"}}
        params = request("input.trajectory", fields, binding)
        result = prepare(self.workspace, params, checkpoint=self.workspace.check_deadline)
        self.assertEqual(result.asset["assetVersion"], first["assetVersion"])
        self.assertEqual(result.asset["sha256"], first["sha256"])
        self.assertEqual(result.event_count, 4)
        with (ROOT / "examples/trajectories/drawing-cross-screen.json").open("rb") as stream:
            cross = self.assets.put("screen", "跨屏", "trajectory", stream)
        for candidate, code in (
            (request("input.trajectory", fields, {"other": binding["stroke"]}), "INVALID_ARGUMENT"),
            (
                request("input.trajectory", fields, {"stroke": cross["assetVersion"]}),
                "METHOD_UNAVAILABLE",
            ),
            (request("keyboard.down", {"key": "KeyA"}, binding), "INVALID_ARGUMENT"),
        ):
            with self.subTest(code=code), self.assertRaises(DeskWeaveError) as error:
                prepare(self.workspace, candidate, checkpoint=self.workspace.check_deadline)
            self.assertEqual(error.exception.code, code)

    def test_pending_input_pins_old_version_only_until_settlement(self):
        item = self.asset()
        version = item["assetVersion"]
        head = self.asset(base=version)["assetVersion"]
        rights = {"asset.read", "desktop.input"}
        actor = self.engine.open_session("input-client", rights, local=True)
        store = InputStore(self.workspace)
        rows = []
        for key in ("first", "second"):
            with store.write() as tx:
                rows.append(
                    tx.create(
                        actor,
                        key,
                        digest(key),
                        intent_id=key,
                        action="input.trajectory",
                        asset_version=version,
                        asset_hash=item["sha256"],
                        agent_epoch="epoch",
                    )
                )
        with store.write() as tx:
            rows[1] = tx.move(rows[1], "running", stage="acquiring")
        with store.write() as tx:
            rows[1] = tx.move(rows[1], "uncertain")
        query = {"assetVersion": version, "pageSize": 1}
        page = self.success("asset.references", query, session=actor)
        self.assertEqual((page["totalReferences"], page["hiddenReferences"]), (2, 0))
        self.assertEqual(page["references"][0]["ownerKind"], "operation")
        self.assertEqual(
            self.success("asset.references", {"assetVersion": head}, session=actor)[
                "totalReferences"
            ],
            0,
        )
        manager = self.engine.open_session(
            "input-client", {"asset.read", "asset.write"}, local=True
        )
        for client in (
            self.engine.open_session("another", rights, local=True),
            self.engine.open_session("input-client", rights, local=True, authorization_version=2),
            self.engine.open_session("input-client", rights),
            manager,
        ):
            hidden = self.success("asset.references", query, session=client)
            self.assertEqual((hidden["references"], hidden["hiddenReferences"]), ([], 2))
        deletion = {"assetId": "line", "expectedCurrentVersion": head}
        self.assertEqual(
            self.request("asset.delete", deletion, session=manager)["error"]["code"],
            "ASSET_REFERENCED",
        )
        for row in rows:
            with store.write() as tx:
                tx.move(row, "failed", error="PROCESS_INTERRUPTED", cleanup="notRequired")
        self.assertTrue(self.success("asset.delete", deletion, session=manager)["deleted"])
        second = self.success(
            "asset.references", query | {"cursor": page["nextCursor"]}, session=actor
        )
        self.assertEqual(
            [data["references"][0]["ownerId"] for data in (page, second)],
            sorted(row["id"] for row in rows),
        )
