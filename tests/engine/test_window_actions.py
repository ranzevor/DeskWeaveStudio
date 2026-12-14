"""Evaluate window actions with the Engine's normal scheduler and a synthetic Agent."""

import threading
from concurrent.futures import ThreadPoolExecutor

from deskweave.domain.execution_control import compute_segment_payload_hash
from tests.engine import test_run_text as text
from tests.engine.test_backup_jobs import BackupCase
from tests.engine.test_runs import definition
from tests.engine.test_runtime import flow, node, operation, path
from tests.engine.test_service import EngineCase


def point(x, y):
    return {"kind": "point", "space": "desktopPhysical", "x": x, "y": y}


def window_run(case, token, steps, *, budget, parameters=None, **inputs):
    nodes = []
    for index, (action, params) in enumerate(steps):
        after = f"step{index + 1}" if index + 1 < len(steps) else "done"
        values = params if action == "time.wait" else {"target": "editor", **params}
        nodes.append(node(f"step{index}", action, values, next=after))
    nodes[-1]["store"] = "delivery"
    nodes.append(node("done", "flow.return", {"values": {"receipt": path("vars", "delivery")}}))
    value = flow(
        "canvas",
        nodes,
        parameters=parameters or {},
        targets={"editor": {"kind": "window", "required": True}},
    )
    value["limits"]["inputEvents"] = budget
    return {**text.launch(value, case.save(value)["revision"], token), "inputs": inputs}


def drawing(case, token):
    start = path("inputs", "start")
    return window_run(
        case,
        token,
        [
            ("keyboard.chord", {"keys": ["ShiftLeft", "KeyA"], "pressDurationMs": 0}),
            ("pointer.move", {"position": start, "durationMs": 0}),
            (
                "pointer.click",
                {
                    "position": start,
                    "button": "left",
                    "clicks": operation("add", 1, 1),
                    "intervalMs": 0,
                },
            ),
            (
                "pointer.drag",
                {
                    "from": start,
                    "to": {"$literal": point(168, 75)},
                    "button": "left",
                    "durationMs": {"$literal": 32},
                },
            ),
        ],
        # Two keys, one move, double click, then six movement steps plus position/down/up.
        budget=4 + 1 + 5 + 9,
        parameters={"start": {"type": "object", "required": True, "sensitive": False}},
        start=point(120, 75),
    )


class WindowActionTests(EngineCase):
    make_engine = text.TextRunTests.make_engine
    save_flow = text.TextRunTests.save_flow
    child = text.TextRunTests.child
    terminal = text.TextRunTests.terminal
    result = text.TextRunTests.result

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session("runner", text.RIGHTS, local=True)
        self.agent = self.engine._desktop_agent = text.SyntheticAgent(
            self.engine, self.engine.clock
        )
        selected = self.success("target.select", {"selectionGrant": "synthetic-selection"})
        self.token = selected["targetToken"]

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def test_one_lease_carries_evaluated_steps_and_returns_the_last_receipt(self):
        params = drawing(self, self.token)
        plan = self.success("run.prepare", params)
        self.assertTrue(plan["valid"])
        self.agent.acquire.assert_not_called()
        run = self.success("run.start", {**params, "planId": plan["planId"]})["runId"]
        self.assertEqual(self.terminal(run)["effectCount"], 4)
        self.agent.acquire.assert_called_once()
        self.agent.release.assert_called_once()
        segments = [call.args[0] for call in self.agent.send.call_args_list]
        self.assertEqual(len({segment["segmentId"] for segment in segments}), 4)
        for segment in segments:
            op = segment["operation"]
            self.assertEqual(segment["targetToken"], self.token)
            self.assertEqual(segment["payloadHash"], compute_segment_payload_hash(self.token, op))
            self.assertEqual(op["params"]["target"], "main")
            self.assertEqual(op["on"], {})
            self.assertNotIn("store", op)
        chord, move, click, drag = (segment["operation"]["params"] for segment in segments)
        self.assertEqual(chord["keys"], ["ShiftLeft", "KeyA"])
        self.assertEqual(move["position"], point(120, 75))
        self.assertEqual((click["clicks"], click["position"]), (2, move["position"]))
        self.assertEqual(
            (drag["from"], drag["to"], drag["durationMs"]), (move["position"], point(168, 75), 32)
        )
        self.assertEqual(
            self.result(run)["output"]["value"]["receipt"],
            {"segmentId": segments[-1]["segmentId"], "state": "sent", "cleanup": "notRequired"},
        )

    def test_cancelled_key_release_authorization_frees_the_next_input_run(self):
        from asyncio import CancelledError

        worker = None
        cancelled = False

        def sent(params):
            nonlocal worker
            worker = threading.current_thread()
            return self.agent.sent(params)

        def revalidate():
            nonlocal cancelled
            task = self.engine.runs.runtime.text_inputs._active
            if (
                not cancelled
                and threading.current_thread() is worker
                and task is not None
                and task.operation["action"] == "keyboard.up"
            ):
                cancelled = True
                raise CancelledError

        self.agent.send.side_effect = sent
        self.editor = self.engine.open_session(
            "runner", text.RIGHTS, local=True, revalidate=revalidate
        )
        key = {"key": "ShiftLeft"}
        params = window_run(
            self, self.token, [("keyboard.down", key), ("keyboard.up", key)], budget=2
        )
        first = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(first, "cancelled")["effectCount"], 1)
        self.assertTrue(cancelled)
        self.agent.release.assert_called_once()
        self.assertEqual(self.agent.send.call_count, 1)
        second = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(second)["effectCount"], 2)
        self.assertEqual(self.agent.send.call_count, 3)

    def test_relative_motion_uses_exact_budget_and_scroll_keeps_fractions(self):
        params = window_run(
            self,
            self.token,
            [
                (
                    "pointer.delta",
                    {"dx": operation("add", 50, -2), "dy": 0, "durationMs": {"$literal": 32}},
                ),
                ("pointer.scroll", {"dx": {"$literal": -0.5}, "dy": path("inputs", "amount")}),
            ],
            budget=7,
            parameters={"amount": {"type": "number", "required": True, "sensitive": True}},
            amount=1.25,
        )
        limits = {**definition()["limits"], "inputEvents": 5}
        failed = self.success("run.start", {**params, "limits": limits})["runId"]
        self.assertEqual(self.terminal(failed, "failed")["effectCount"], 0)
        self.assertEqual(self.result(failed)["error"]["code"], "LIMIT_EXCEEDED")
        self.agent.acquire.assert_not_called()

        run = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(run)["effectCount"], 2)
        steps = [call.args[0]["operation"]["params"] for call in self.agent.send.call_args_list]
        self.assertEqual(steps[0], {"target": "main", "dx": 48, "dy": 0, "durationMs": 32})
        self.assertEqual(steps[1], {"target": "main", "dx": -0.5, "dy": 1.25})
        self.assertEqual(self.result(run)["output"]["visibility"], "redacted")

    def test_out_of_range_scroll_stops_before_lease_acquisition(self):
        params = window_run(
            self,
            self.token,
            [("pointer.scroll", {"dx": path("inputs", "amount"), "dy": 0})],
            budget=1,
            parameters={"amount": {"type": "number", "required": True, "sensitive": False}},
            amount=-10000.5,
        )
        run = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(run, "failed")["effectCount"], 0)
        self.assertEqual(self.result(run)["error"]["code"], "INVALID_ARGUMENT")
        self.agent.acquire.assert_not_called()

    def held_call(self, mode):
        targets = {"editor": {"kind": "window", "required": True}}
        key = {"target": "editor", "key": "ShiftLeft"}
        button = {"target": "editor", "button": "left"}
        child = flow(
            "wheel",
            [node("wheel", "pointer.scroll", {"target": "editor", "dx": 0, "dy": -1})],
            targets=targets,
        )
        call = {"workflow": "child", "inputs": {}, "mode": mode}
        parent = flow(
            "drag",
            [
                node("key", "keyboard.down", key, next="press"),
                node("press", "pointer.button", {**button, "state": "down"}, next="call"),
                node("call", "flow.call", call, next="lift"),
                node("lift", "keyboard.up", key, next="move"),
                node(
                    "move",
                    "pointer.delta",
                    {"target": "editor", "dx": -12, "dy": 8, "durationMs": 0},
                    next="release",
                ),
                node("release", "pointer.button", {**button, "state": "up"}),
            ],
            resources={"child": {"kind": "workflow"}},
            targets=targets,
        )
        revision = self.save_flow(parent, {"child": self.child(child)})
        params = {**text.launch(parent, revision, self.token), "inputs": {}}
        return self.success("run.start", params)["runId"]

    def test_background_input_waits_until_the_call_releases_its_last_button(self):
        run = self.held_call("start")
        self.assertEqual(self.terminal(run)["effectCount"], 6)
        sent = [call.args[0]["operation"]["id"] for call in self.agent.send.call_args_list]
        self.assertEqual(sent, ["key", "press", "lift", "move", "release", "wheel"])
        self.agent.acquire.assert_called_once()
        self.agent.release.assert_called_once()

    def test_synchronous_child_cannot_borrow_a_held_button_or_deadlock_the_owner(self):
        run = self.held_call("wait")
        self.assertEqual(self.terminal(run, "failed")["effectCount"], 2)
        self.assertEqual(self.result(run)["error"]["code"], "DESKTOP_BUSY")
        self.assertEqual(self.agent.send.call_count, 2)
        self.agent.release.assert_called_once()

    def test_shutdown_stops_queued_inputs_before_waiting_for_a_backup(self):
        owner = self.engine.open_session("backup", {"workspace.manage"}, local=True)
        output = self.directory.parent / "copy"
        grant = self.engine.grant_backup_output(owner, output)
        params = drawing(self, self.token)
        agent_closed = threading.Event()
        self.agent.close.side_effect = agent_closed.set

        with ThreadPoolExecutor(max_workers=1) as host:
            with BackupCase.blocked_copy(self) as copying:
                self.success("workspace.backup", {"outputGrant": grant}, session=owner)
                self.assertTrue(copying.wait(5))
                # Hold the scheduler between accepting the run and its first step.
                with self.engine.runs.runtime._step_lock:
                    self.success("run.start", params)
                    closing = host.submit(self.engine.close)
                    self.assertTrue(self.engine.backups.closing.wait(5))
                self.assertTrue(agent_closed.wait(5))
                self.assertFalse(closing.done())
                self.agent.acquire.assert_not_called()
            closing.result(timeout=10)
        self.agent.send.assert_not_called()
        self.assertFalse((output / "manifest.json").exists())

    def test_one_event_short_refuses_the_entire_drag_before_dispatch(self):
        params = drawing(self, self.token)
        params["limits"] = {**definition()["limits"], "inputEvents": 18}
        run = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(run, "failed")["effectCount"], 3)
        self.assertEqual(self.result(run)["error"]["code"], "LIMIT_EXCEEDED")
        self.assertEqual(
            [call.args[0]["operation"]["action"] for call in self.agent.send.call_args_list],
            ["keyboard.chord", "pointer.move", "pointer.click"],
        )
        self.agent.release.assert_called_once()

    def test_timed_move_reserves_for_an_unknown_start_and_marks_a_sensitive_position(self):
        params = window_run(
            self,
            self.token,
            [("pointer.move", {"position": path("inputs", "end"), "durationMs": 32})],
            budget=8,
            parameters={"end": {"type": "object", "required": True, "sensitive": True}},
            end={"kind": "point", "space": "displayPixels", "displayId": "panel", "x": 1.5, "y": 3},
        )
        limits = {**definition()["limits"], "inputEvents": 7}
        failed = self.success("run.start", {**params, "limits": limits})["runId"]
        self.assertEqual(self.terminal(failed, "failed")["effectCount"], 0)
        self.assertEqual(self.result(failed)["error"]["code"], "LIMIT_EXCEEDED")
        self.agent.acquire.assert_not_called()
        run = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(run)["effectCount"], 1)
        self.agent.send.assert_called_once()
        self.assertEqual(
            self.agent.send.call_args.args[0]["operation"]["params"]["position"],
            params["inputs"]["end"],
        )
        self.assertEqual(self.result(run)["output"]["visibility"], "redacted")

    def test_invalid_evaluated_click_does_not_acquire_a_lease(self):
        click = {
            "position": path("inputs", "position"),
            "button": "left",
            "clicks": path("inputs", "count"),
            "intervalMs": 0,
        }
        params = window_run(
            self,
            self.token,
            [("pointer.click", click)],
            budget=21,
            parameters={
                "position": {"type": "object", "required": True, "sensitive": False},
                "count": {"type": "integer", "required": True, "sensitive": False},
            },
        )
        for position, count in ((point(True, 1), 1), (point(1, 1), 11)):
            with self.subTest(position=position, count=count):
                inputs = {"position": position, "count": count}
                run = self.success("run.start", {**params, "inputs": inputs})["runId"]
                self.assertEqual(self.terminal(run, "failed")["effectCount"], 0)
                self.assertEqual(self.result(run)["error"]["code"], "INVALID_ARGUMENT")
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()
