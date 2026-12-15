from contextlib import closing

from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.runs import RunStore
from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from tests.engine import test_run_text as text
from tests.engine.test_runtime import flow, node, operation, path
from tests.engine.test_service import EngineCase


def selected_flow():
    return flow(
        "from-node",
        [
            node(
                "type",
                "keyboard.text",
                {"target": "editor", "text": "skip", "intervalMs": 0},
                next="set",
            ),
            node("set", "data.assign", {"name": "amount", "value": -1}, next="check"),
            node(
                "check",
                "logic.assert",
                {"condition": path("vars", "ready")},
                next="done",
            ),
            node(
                "done",
                "flow.return",
                {
                    "values": {
                        "total": operation("add", path("vars", "amount"), path("run", "extra")),
                        "kept": path("vars", "kept"),
                    }
                },
            ),
        ],
        targets={"editor": {"kind": "window", "required": True}},
        variables={"kept": "原样保留"},
        runVariables={"extra": 1},
    )


class SelectedEntryTests(EngineCase):
    def make_engine(self):
        return Engine(
            self.workspace,
            clock=lambda: self.now[0],
            monotonic=lambda: self.elapsed[0],
            threaded=False,
        )

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session(
            "runner", {"workflow.read", "workflow.write", "run.read", "run.execute"}, local=True
        )

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def saved(self, value, children=None):
        revision = self.success(
            "workflow.save",
            {
                "workflowId": value["id"],
                "draftVersion": 1,
                "baseRevision": None,
                "definition": value,
                "dependencies": children or {},
            },
        )["revision"]
        return {
            "workflowId": value["id"],
            "revision": revision,
            "inputs": {},
            "targets": {},
            "detached": False,
        }

    def params(self):
        return self.saved(selected_flow()) | {
            "startNode": "check",
            "initialVariables": {"amount": 40, "ready": True},
            "runVariables": {"extra": 2},
        }

    def entries(self, plan, kind):
        field = "requirementsQuery" if kind == "runRequirements" else "diagnosticsQuery"
        response = self.success(
            "query.read", {"kind": kind, "collectionId": plan[field]["collectionId"]}
        )
        return [row["value"] for row in response["items"]]

    def start(self, params, request="start"):
        plan = self.success("run.prepare", params)
        self.assertTrue(plan["valid"], self.entries(plan, "diagnostics"))
        start = {**params, "planId": plan["planId"]}
        return self.success("run.start", start, request_id=request), start

    def finish(self, identity):
        self.engine.runs.runtime.pump()
        result = self.engine.runs.runtime.result(
            identity, access=self.engine.run_access(self.editor)
        )
        self.assertEqual(result["state"], "succeeded")
        return result["output"]["value"]

    def test_missing_and_wrong_values_report_only_selected_path(self):
        params = self.params()
        del params["initialVariables"]
        plan = self.success("run.prepare", params)
        self.assertFalse(plan["valid"])
        required = self.entries(plan, "runRequirements")
        self.assertEqual({i["name"] for i in required if not i["satisfied"]}, {"amount", "ready"})
        self.assertNotIn("editor", {i["name"] for i in required})
        error = self.request(
            "run.start", params | {"planId": plan["planId"], "initialVariables": {}}
        )
        self.assertEqual(error["error"]["code"], "INVALID_WORKFLOW")
        params["initialVariables"] = {"ready": "yes", "amount": 2}
        plan = self.success("run.prepare", params)
        self.assertFalse(plan["valid"])
        self.assertIn(
            "/initialVariables/ready", {i["fieldPath"] for i in self.entries(plan, "diagnostics")}
        )
        unknown = self.success("run.prepare", params | {"startNode": "missing"})
        self.assertFalse(unknown["valid"])
        self.assertEqual(self.entries(unknown, "diagnostics")[0]["fieldPath"], "/startNode")

    def test_new_run_skips_desktop_and_persists_effective_values_and_receipt(self):
        params = self.params()
        accepted, start = self.start(params)
        run = accepted["runId"]
        snapshot = RunStore(self.workspace).read(run)["snapshot"]
        self.assertEqual(snapshot["formatVersion"], "1.1")
        self.assertEqual(snapshot["root"]["entry"], "check")
        self.assertNotIn("desktop.input", snapshot["requiredPermissions"])
        self.assertEqual(
            snapshot["initialState"]["variables"], {"amount": 40, "ready": True, "kept": "原样保留"}
        )
        self.assertEqual(self.finish(run), {"total": 42, "kept": "原样保留"})
        self.elapsed[0] += 61
        self.assertEqual(self.success("run.start", start, request_id="start"), accepted)
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM run").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM effect_intent").fetchone()[0], 0)
        root = self.directory.parent
        backup_workspace(self.workspace, root / "backup")
        restore_workspace(root / "backup", root / "restored")
        with closing(Workspace(root / "restored")) as reopened:
            self.assertEqual(RunStore(reopened).read(run)["snapshot"], snapshot)

    def test_plan_rejects_changed_values_entry_budget_owner_and_expiry(self):
        params = self.params()
        plan = self.success("run.prepare", params)
        start = {**params, "planId": plan["planId"]}
        for diff in (
            {"startNode": "done"},
            {"initialVariables": {"ready": False, "amount": 40}},
            {"runVariables": {"extra": 0}},
            {"interruptPolicy": "ignore"},
            {"limits": {**selected_flow()["limits"], "steps": 5}},
        ):
            with self.subTest(change=list(diff)):
                self.assertEqual(
                    self.request("run.start", start | diff)["error"]["code"], "RUN_PLAN_STALE"
                )
        other = self.engine.open_session("another", {"run.execute", "workflow.read"}, local=True)
        self.assertEqual(
            self.request("run.start", start, session=other)["error"]["code"], "RUN_PLAN_EXPIRED"
        )
        self.elapsed[0] += 61
        self.assertEqual(self.request("run.start", start)["error"]["code"], "RUN_PLAN_EXPIRED")
        self.assertFalse(self.request("run.start", params)["ok"])
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM run").fetchone()[0], 0)

    def test_skipped_child_stays_pinned_without_demanding_its_input_rights(self):
        child = selected_flow()
        child["name"] = "有窗口输入的子流程"
        saved_child = self.saved(child)
        value = flow(
            "parent",
            [
                node(
                    "call",
                    "flow.call",
                    {"mode": "wait", "workflow": "child", "inputs": {}},
                    next="done",
                ),
                node("done", "flow.return", {"values": {"answer": 42}}),
            ],
            resources={"child": {"kind": "workflow"}},
        )
        params = self.saved(
            value,
            {
                "child": {
                    "kind": "workflow",
                    "workflowId": child["id"],
                    "revision": saved_child["revision"],
                }
            },
        )
        start = params | {"startNode": "done", "initialVariables": {}}
        accepted, _ = self.start(start)
        run = accepted["runId"]
        self.assertEqual(self.finish(run), {"answer": 42})
        state = RunStore(self.workspace).read(run)["snapshot"]
        self.assertEqual(
            {w["revision"] for w in state["workflows"]},
            {params["revision"], saved_child["revision"]},
        )
        self.assertEqual(
            self.request("run.prepare", start | {"startNode": "call"})["error"]["code"],
            "ACCESS_DENIED",
        )
        restricted = self.engine.open_session(
            "restricted", {"workflow.read", "run.execute"}, workflow_ids={value["id"]}
        )
        self.assertEqual(
            self.request("run.prepare", start, session=restricted)["error"]["code"], "ACCESS_DENIED"
        )
        backup_workspace(self.workspace, self.directory.parent / "backup")

    def test_selected_call_checks_the_pinned_parameter_contract(self):
        child = flow(
            "child",
            [node("done", "flow.return", {"values": {"value": path("inputs", "size")}})],
            parameters={"size": {"required": True, "type": "integer", "sensitive": False}},
        )
        child["name"] = "读取长度"
        saved = self.saved(child)
        call = node(
            "call",
            "flow.call",
            {"mode": "wait", "workflow": "item", "inputs": {"size": path("vars", "n")}},
            next="done",
        )
        call["store"] = "out"
        root = flow(
            "root",
            [
                node("skip", "time.wait", {"durationMs": 60000}, next="call"),
                call,
                node("done", "flow.return", {"values": {"v": path("vars", "out", "value")}}),
            ],
            resources={"item": {"kind": "workflow"}},
        )
        params = self.saved(
            root,
            {"item": {"kind": "workflow", "workflowId": "child", "revision": saved["revision"]}},
        )
        params.update(startNode="call", initialVariables={"n": "wrong"})
        plan = self.success("run.prepare", params)
        self.assertFalse(plan["valid"])
        self.assertIn(
            "/initialVariables/n", {i["fieldPath"] for i in self.entries(plan, "diagnostics")}
        )
        params["initialVariables"]["n"] = 7
        accepted, _ = self.start(params)
        self.assertEqual(self.finish(accepted["runId"]), {"v": 7})
        backup_workspace(self.workspace, self.directory.parent / "child-backup")

    def test_selected_call_uses_the_childs_shared_writes_before_short_circuiting(self):
        writer = flow(
            "writer", [node("set", "data.assign", {"scope": "run", "name": "ready", "value": True})]
        )
        writer["name"] = "写共享状态"
        child = self.saved(writer)
        value = flow(
            "reader",
            [
                node(
                    "call",
                    "flow.call",
                    {"mode": "wait", "workflow": "writer", "inputs": {}},
                    next="done",
                ),
                node(
                    "done",
                    "flow.return",
                    {
                        "values": {
                            "ok": operation("and", path("run", "ready"), path("vars", "approved"))
                        }
                    },
                ),
            ],
            resources={"writer": {"kind": "workflow"}},
        )
        params = self.saved(
            value,
            {"writer": {"kind": "workflow", "workflowId": "writer", "revision": child["revision"]}},
        )
        params["startNode"] = "call"
        incomplete = self.success("run.prepare", params | {"runVariables": {"ready": False}})
        self.assertFalse(incomplete["valid"])
        self.assertIn(
            "/initialVariables/approved",
            {item["fieldPath"] for item in self.entries(incomplete, "diagnostics")},
        )
        complete, _ = self.start(params | {"initialVariables": {"approved": True}})
        self.assertEqual(self.finish(complete["runId"]), {"ok": True})
        backup_workspace(self.workspace, self.directory.parent / "after-call")

    def test_shared_initial_value_is_checked_where_a_nested_call_consumes_it(self):
        leaf = flow(
            "leaf",
            [
                node(
                    "copy",
                    "data.assign",
                    {"name": "duration", "value": path("run", "delay")},
                    next="wait",
                ),
                node("wait", "time.wait", {"durationMs": path("vars", "duration")}),
            ],
        )
        leaf["name"] = "读取等待时长"
        saved = self.saved(leaf)
        for name in ("middle", "outer"):
            value = flow(
                name,
                [
                    node(
                        "init",
                        "data.assign",
                        {"name": "delay", "scope": "run", "value": 0},
                        next="call",
                    ),
                    node("call", "flow.call", {"mode": "wait", "workflow": "job", "inputs": {}}),
                ],
                resources={"job": {"kind": "workflow"}},
            )
            if name == "middle":
                value["nodes"] = value["nodes"][1:]
                value["entry"] = "call"
            value["name"] = name
            saved = self.saved(
                value,
                {
                    "job": {
                        "kind": "workflow",
                        "workflowId": saved["workflowId"],
                        "revision": saved["revision"],
                    }
                },
            )
        params = saved | {"startNode": "call", "initialVariables": {}}
        for supplied in ({}, {"delay": "wrong"}):
            plan = self.success("run.prepare", params | {"runVariables": supplied})
            self.assertFalse(plan["valid"])
            self.assertIn(
                "/runVariables/delay", {i["fieldPath"] for i in self.entries(plan, "diagnostics")}
            )
            self.assertIn(
                {"kind": "variable", "name": "run.delay", "satisfied": False},
                self.entries(plan, "runRequirements"),
            )
        provided = params | {"runVariables": {"delay": 0}}
        ready = self.success("run.prepare", provided)
        self.assertTrue(ready["valid"], self.entries(ready, "diagnostics"))
        from_init = self.success("run.prepare", params | {"startNode": "init"})
        self.assertTrue(from_init["valid"])
        self.assertEqual(self.entries(from_init, "runRequirements"), [])
        accepted, _ = self.start(provided)
        self.finish(accepted["runId"])
        backup_workspace(self.workspace, self.directory.parent / "nested-backup")

    def test_only_a_new_background_call_can_supply_the_childs_join_handle(self):
        worker = flow("worker", [node("finish", "flow.return", {"values": {"n": 2}})])
        worker["name"] = "生成结果"
        waiter = flow(
            "waiter",
            [
                node(
                    "join",
                    "flow.join",
                    {"handle": path("inputs", "handle"), "timeoutMs": 1000},
                )
            ],
            parameters={"handle": {"required": True, "type": "string", "sensitive": False}},
        )
        waiter["name"] = "等待结果"
        bindings = {
            job["id"]: {
                "kind": "workflow",
                "workflowId": job["id"],
                "revision": self.saved(job)["revision"],
            }
            for job in (worker, waiter)
        }
        begin = node(
            "spawn", "flow.call", {"mode": "start", "workflow": "worker", "inputs": {}}, next="call"
        )
        begin["store"] = "ticket"
        value = flow(
            "parent",
            [
                begin,
                node(
                    "call",
                    "flow.call",
                    {
                        "mode": "wait",
                        "workflow": "waiter",
                        "inputs": {
                            "handle": operation(
                                "coalesce", path("vars", "ticket"), path("inputs", "previous")
                            )
                        },
                    },
                ),
            ],
            resources={key: {"kind": "workflow"} for key in bindings},
            parameters={"previous": {"required": False, "type": "string", "sensitive": False}},
        )
        params = self.saved(value, bindings) | {"startNode": "spawn", "initialVariables": {}}
        accepted, _ = self.start(params)
        self.finish(accepted["runId"])
        old = params | {"startNode": "call", "initialVariables": {"ticket": accepted["runId"]}}
        plan = self.success("run.prepare", old)
        self.assertFalse(plan["valid"])
        self.assertIn(
            "/initialVariables/ticket", {i["fieldPath"] for i in self.entries(plan, "diagnostics")}
        )
        self.assertIn(
            {"kind": "variable", "name": "ticket", "satisfied": False},
            self.entries(plan, "runRequirements"),
        )
        supplied = params | {"startNode": "call", "inputs": {"previous": accepted["runId"]}}
        plan = self.success("run.prepare", supplied)
        self.assertFalse(plan["valid"])
        self.assertIn(
            {"kind": "input", "name": "previous", "satisfied": False},
            self.entries(plan, "runRequirements"),
        )
        backup_workspace(self.workspace, self.directory.parent / "after-join")

    def test_waiting_helper_can_return_the_current_background_handle(self):
        worker = flow("worker", [node("done", "flow.return", {"values": {"answer": 42}})])
        worker["name"] = "生成结果"
        handle = path("inputs", "ticket")
        helper = flow(
            "helper",
            [node("echo", "flow.return", {"values": {"direct": handle, "box": [{"id": handle}]}})],
            parameters={"ticket": {"required": True, "type": "string", "sensitive": False}},
        )
        helper["name"] = "转交本次调用"
        bindings = {
            job["id"]: {
                "kind": "workflow",
                "workflowId": job["id"],
                "revision": self.saved(job)["revision"],
            }
            for job in (worker, helper)
        }
        spawn = node(
            "spawn",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="relay",
        )
        spawn["store"] = "ticket"
        relay = node(
            "relay",
            "flow.call",
            {"mode": "wait", "workflow": "helper", "inputs": {"ticket": path("vars", "ticket")}},
            next="direct",
        )
        relay["store"] = "output"
        launcher = flow(
            "launcher",
            [
                spawn,
                relay,
                node(
                    "direct",
                    "flow.join",
                    {"handle": path("vars", "output", "direct"), "timeoutMs": 1000},
                    next="wrapped",
                ),
                node(
                    "wrapped",
                    "flow.join",
                    {"handle": path("calls", "relay", "box", 0, "id"), "timeoutMs": 1000},
                    next="done",
                ),
                node("done", "flow.return", {"values": {"answer": path("prev", "answer")}}),
            ],
            resources={key: {"kind": "workflow"} for key in bindings},
        )
        params = self.saved(launcher, bindings)
        normal, _ = self.start(params, request="default-entry")
        self.assertEqual(self.finish(normal["runId"]), {"answer": 42})
        selected, _ = self.start(
            params | {"startNode": "spawn", "initialVariables": {}}, request="selected-entry"
        )
        self.assertEqual(self.finish(selected["runId"]), {"answer": 42})
        old = params | {"startNode": "relay", "initialVariables": {"ticket": normal["runId"]}}
        self.assertFalse(self.success("run.prepare", old)["valid"])

    def shared_writer(self, *, return_ticket):
        worker = flow("worker", [node("done", "flow.return", {"values": {"answer": 42}})])
        worker["name"] = "后台计算"
        spawn = node(
            "start",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="share",
        )
        spawn["store"] = "ticket"
        writer = flow(
            "writer",
            [
                spawn,
                node(
                    "share",
                    "data.assign",
                    {"name": "ticket", "scope": "run", "value": path("vars", "ticket")},
                ),
            ],
            resources={"worker": {"kind": "workflow"}},
        )
        writer["name"] = "登记本次后台任务"
        worker_binding = {
            "kind": "workflow",
            "workflowId": "worker",
            "revision": self.saved(worker)["revision"],
        }
        if return_ticket:
            writer["nodes"][-1]["on"]["next"] = "return"
            writer["nodes"].append(
                node("return", "flow.return", {"values": {"ticket": path("vars", "ticket")}})
            )
        revision = self.saved(writer, {"worker": worker_binding})["revision"]
        return {"kind": "workflow", "workflowId": "writer", "revision": revision}

    def test_waiting_helper_can_publish_a_new_worker_handle_in_shared_state(self):
        binding = self.shared_writer(return_ticket=False)
        launcher = flow(
            "launcher",
            [
                node(
                    "launch",
                    "flow.call",
                    {"mode": "wait", "workflow": "writer", "inputs": {}},
                    next="join",
                ),
                node(
                    "join",
                    "flow.join",
                    {"handle": path("run", "ticket"), "timeoutMs": 1000},
                    next="done",
                ),
                node(
                    "done",
                    "flow.return",
                    {"values": {"answer": path("prev", "answer"), "ticket": path("run", "ticket")}},
                ),
            ],
            resources={"writer": {"kind": "workflow"}},
        )
        params = self.saved(launcher, {"writer": binding})
        normal, _ = self.start(params, request="ordinary")
        prior = self.finish(normal["runId"])
        self.assertEqual(prior["answer"], 42)
        selected, _ = self.start(
            params | {"startNode": "launch", "initialVariables": {}}, request="selected"
        )
        result = self.finish(selected["runId"])
        self.assertEqual(result["answer"], 42)
        self.assertNotEqual(result["ticket"], prior["ticket"])
        old = params | {"startNode": "join", "runVariables": {"ticket": prior["ticket"]}}
        self.assertFalse(self.success("run.prepare", old)["valid"])
        backup_workspace(self.workspace, self.directory.parent / "after-shared-handle")

    def test_joined_writer_exposes_its_output_and_shared_handle_through_a_relay(self):
        self.check_shared_writer_relay(
            [
                node(
                    "collect",
                    "flow.join",
                    {"handle": path("calls", "start"), "timeoutMs": 1000},
                    next="wait",
                ),
                node(
                    "wait",
                    "flow.join",
                    {"handle": path("calls", "collect", "ticket"), "timeoutMs": 1000},
                ),
            ],
            [],
        )

    def test_parent_can_wait_for_a_returned_writer_before_reading_its_shared_handle(self):
        self.check_shared_writer_relay(
            [node("return", "flow.return", {"values": {"id": path("calls", "start")}})],
            [
                node(
                    "wait",
                    "flow.join",
                    {"handle": path("prev", "id"), "timeoutMs": 1000},
                    next="join",
                )
            ],
        )

    def check_shared_writer_relay(self, relay_steps, caller_steps):
        binding = self.shared_writer(return_ticket=True)
        relay = flow(
            "relay",
            [
                node(
                    "start",
                    "flow.call",
                    {"mode": "start", "workflow": "writer", "inputs": {}},
                    next=relay_steps[0]["id"],
                ),
                *relay_steps,
            ],
            resources={"writer": {"kind": "workflow"}},
        )
        relay["name"] = "转交后台任务"
        revision = self.saved(relay, {"writer": binding})["revision"]
        root = flow(
            "root",
            [
                node(
                    "relay",
                    "flow.call",
                    {"mode": "wait", "workflow": "relay", "inputs": {}},
                    next=caller_steps[0]["id"] if caller_steps else "join",
                ),
                *caller_steps,
                node(
                    "join",
                    "flow.join",
                    {"handle": path("run", "ticket"), "timeoutMs": 1000},
                    next="done",
                ),
                node("done", "flow.return", {"values": {"answer": path("prev", "answer")}}),
            ],
            resources={"relay": {"kind": "workflow"}},
        )
        params = self.saved(
            root, {"relay": {"kind": "workflow", "workflowId": "relay", "revision": revision}}
        )
        ordinary, _ = self.start(params, request="ordinary")
        self.assertEqual(self.finish(ordinary["runId"]), {"answer": 42})
        selected, _ = self.start(params | {"startNode": "relay", "initialVariables": {}})
        self.assertEqual(self.finish(selected["runId"]), {"answer": 42})

    def loop_worker(self):
        worker = flow("worker", [node("done", "flow.return", {"values": {"answer": 42}})])
        worker["name"] = "计算答案"
        return {
            "kind": "workflow",
            "workflowId": "worker",
            "revision": self.saved(worker)["revision"],
        }

    def returning_body(self, name, worker, terminal, *, nested=None, fresh=True):
        spawn = node(
            "spawn",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="finish",
        )
        ticket = path("calls", "spawn") if fresh else "prior-run"
        steps = [spawn, node("finish", terminal, {"values": {"ticket": ticket}})]
        bindings = {"worker": worker}
        if nested:
            bindings["inner"] = nested
            steps.insert(
                0,
                node(
                    "pass",
                    "flow.call",
                    {"mode": "wait", "workflow": "inner", "inputs": {}},
                    next="spawn",
                ),
            )
        body = flow(
            name,
            steps,
            resources={key: {"kind": "workflow"} for key in bindings},
            kind="workflow" if terminal == "flow.return" and not nested else "loopBody",
        )
        body["name"] = "创建任务 " + name
        revision = self.saved(body, bindings)["revision"]
        return {"kind": "workflow", "workflowId": name, "revision": revision}

    def check_last_output(self, binding, action, options, *, valid=True):
        suffix = binding["workflowId"]
        params = {"workflow": "body", "inputs": {}, **options}
        if action == "flow.loop":
            params.update(maxIterations=2, timeoutMs=1000)
        root = flow(
            "root-" + suffix,
            [
                node("iterate", action, params, next="wait"),
                node(
                    "wait",
                    "flow.join",
                    {
                        "handle": path("calls", "iterate", "lastOutput", "ticket"),
                        "timeoutMs": 1000,
                    },
                    next="done",
                ),
                node("done", "flow.return", {"values": {"answer": path("prev", "answer")}}),
            ],
            resources={"body": {"kind": "workflow"}},
        )
        root["name"] = "等待最后一次输出 " + suffix
        request = self.saved(root, {"body": binding})
        entry = request | {"startNode": "iterate", "initialVariables": {}}
        if not valid:
            plan = self.success("run.prepare", entry)
            self.assertFalse(plan["valid"])
            self.assertIn("wait", {p.get("nodeId") for p in self.entries(plan, "diagnostics")})
            return
        direct, _ = self.start(request, request="default-" + suffix)
        self.assertEqual(self.finish(direct["runId"]), {"answer": 42})
        selected, _ = self.start(entry, request="selected-" + suffix)
        self.assertEqual(self.finish(selected["runId"]), {"answer": 42})

    def test_last_output_of_a_completed_iteration_can_supply_a_join_handle(self):
        worker = self.loop_worker()
        for action, terminal, options in (
            ("flow.repeat", "flow.return", {"count": 1}),
            ("flow.loop", "flow.break", {"mode": "while", "condition": True}),
            ("flow.loop", "flow.continue", {"mode": "until", "condition": True}),
        ):
            with self.subTest(action=action, terminal=terminal):
                body = self.returning_body("body-" + terminal.split(".")[1], worker, terminal)
                self.check_last_output(body, action, options)

    def test_nested_loop_signal_skips_the_callers_later_output(self):
        worker = self.loop_worker()
        for signal in ("break", "continue"):
            for fresh in (True, False):
                with self.subTest(signal=signal, fresh=fresh):
                    name = signal + ("-new" if fresh else "-old")
                    leaf = self.returning_body(
                        "leaf-" + name, worker, "flow." + signal, fresh=fresh
                    )
                    body = self.returning_body(
                        "body-" + name, worker, "flow.return", nested=leaf, fresh=not fresh
                    )
                    self.check_last_output(body, "flow.repeat", {"count": 1}, valid=fresh)

    def test_join_accepts_a_fresh_handle_in_a_local_object(self):
        child = flow("worker", [node("return", "flow.return", {"values": {"answer": 42}})])
        child["name"] = "后台计算"
        version = self.saved(child)
        begin = node(
            "start", "flow.call", {"mode": "start", "workflow": "child", "inputs": {}}, next="copy"
        )
        begin["store"] = "handle"
        join = node(
            "join",
            "flow.join",
            {"handle": path("vars", "box", "ref"), "timeoutMs": 1000},
            next="done",
        )
        join["store"] = "out"
        value = flow(
            "launcher",
            [
                begin,
                node(
                    "copy",
                    "data.assign",
                    {"name": "box", "value": {"ref": path("vars", "handle")}},
                    next="join",
                ),
                join,
                node("done", "flow.return", {"values": {"answer": path("vars", "out", "answer")}}),
            ],
            resources={"child": {"kind": "workflow"}},
        )
        params = self.saved(
            value,
            {
                "child": {
                    "kind": "workflow",
                    "workflowId": "worker",
                    "revision": version["revision"],
                }
            },
        )
        params.update(startNode="start", initialVariables={})
        accepted, _ = self.start(params)
        self.assertEqual(self.finish(accepted["runId"]), {"answer": 42})
        old = params | {
            "startNode": "join",
            "initialVariables": {"box": {"ref": accepted["runId"]}},
        }
        self.assertFalse(self.success("run.prepare", old)["valid"])

    def test_backup_requires_the_queued_root_and_every_initial_value(self):
        params = self.params()
        accepted, _ = self.start(params)
        run = accepted["runId"]
        self.finish(run)
        saved = {}
        with self.workspace.transaction() as db:
            for table in ("execution_value", "run_frame_version"):
                saved[table] = [
                    tuple(row)
                    for row in db.execute(
                        f"SELECT * FROM {table} WHERE version=0 AND run_id=?", (run,)
                    )
                ]
        for index, query in enumerate(
            (
                "DELETE FROM execution_value WHERE version=0 AND run_id=?",
                "DELETE FROM run_frame_version WHERE version=0 AND run_id=?",
                "UPDATE run_frame_version SET state='running' WHERE version=0 AND run_id=?",
            )
        ):
            with self.subTest(query=query):
                with self.workspace.transaction() as db:
                    self.assertGreater(db.execute(query, (run,)).rowcount, 0)
                with self.assertRaises(DeskWeaveError) as failure:
                    backup_workspace(self.workspace, self.directory.parent / f"incomplete-{index}")
                self.assertEqual(failure.exception.code, "STORAGE_CORRUPT")
                if index < 2:
                    with self.workspace.transaction() as db:
                        table = ("execution_value", "run_frame_version")[index]
                        rows = saved[table]
                        placeholders = ",".join("?" * len(rows[0]))
                        db.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)

    def test_selected_entry_cannot_be_replaced_in_a_backup(self):
        accepted, _ = self.start(self.params())
        run = accepted["runId"]
        self.finish(run)
        snapshot = RunStore(self.workspace).read(run)["snapshot"]
        snapshot["root"]["entry"] = "type"
        with self.workspace.transaction() as db:
            db.execute(
                "UPDATE run SET snapshot_hash=? WHERE id=?",
                (self.workspace._put_object(snapshot), run),
            )
        with self.assertRaises(DeskWeaveError) as failure:
            backup_workspace(self.workspace, self.directory.parent / "invalid")
        self.assertEqual(failure.exception.code, "STORAGE_CORRUPT")

    def test_cannot_inject_a_previous_call_or_receipt(self):
        params = self.saved(
            flow(
                "joiner",
                [
                    node("join", "flow.join", {"handle": path("vars", "worker"), "timeoutMs": 0}),
                ],
            )
        ) | {"startNode": "join", "initialVariables": {"worker": "old-frame"}}
        self.assertFalse(self.success("run.prepare", params)["valid"])
        bad = self.params()
        bad["initialVariables"]["receipt"] = {
            "segmentId": "prior",
            "state": "sent",
            "cleanup": "notRequired",
        }
        self.assertFalse(self.success("run.prepare", bad)["valid"])


class SelectedWindowTests(EngineCase):
    make_engine = text.TextRunTests.make_engine
    terminal = text.TextRunTests.terminal

    def test_prepared_start_rechecks_same_token_and_only_sends_the_selected_action(self):
        self.addCleanup(self.engine.close)
        self.editor = self.engine.open_session("writer", text.RIGHTS, local=True)
        agent = self.engine._desktop_agent = text.SyntheticAgent(self.engine, self.engine.clock)
        value = text.text_flow()
        value["nodes"].insert(
            0,
            node(
                "skip",
                "keyboard.text",
                {"target": "editor", "text": "skip", "intervalMs": 0},
                next="type",
            ),
        )
        value["entry"] = "skip"
        target = {"selectionGrant": "synthetic-selection"}
        token = self.success("target.select", target)["targetToken"]
        params = text.launch(value, self.save(value)["revision"], token, text="本次输入")
        params.update(startNode="type", initialVariables={})
        first = self.success("run.prepare", params)
        self.assertTrue(first["valid"])
        self.now[0] += 20
        agent.bind.return_value = {**agent.issued, "expiresAt": "2099-01-01T00:00:00Z"}
        self.assertEqual(self.success("target.select", target)["targetToken"], token)
        refused = self.request("run.start", params | {"planId": first["planId"]})
        self.assertEqual(refused["error"]["code"], "RUN_PLAN_STALE")
        agent.acquire.assert_not_called()
        agent.send.assert_not_called()
        second = self.success("run.prepare", params)
        result = self.success("run.start", params | {"planId": second["planId"]})
        self.terminal(result["runId"])
        agent.send.assert_called_once()
        self.assertEqual(agent.send.call_args.args[0]["operation"]["params"]["text"], "本次输入")
