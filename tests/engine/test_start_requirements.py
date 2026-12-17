from __future__ import annotations

import unittest

from deskweave.contracts import validate
from deskweave.domain.start_requirements import (
    merge_inherited,
    reachable,
    return_origins,
    start_requirements,
)
from tests.engine.test_runtime import node, operation, path


def finish(**values):
    return node("finish", "flow.return", {"values": values})


def assign(name, value, **outlets):
    return node("set", "data.assign", {"name": name, "value": value}, **outlets)


class StartRequirementTests(unittest.TestCase):
    def inspect(
        self,
        nodes,
        *,
        entry=None,
        local=None,
        shared=None,
        inputs=None,
        children=None,
        writes=None,
        inherited=None,
        on_call=None,
        returns=None,
    ):
        required, diagnostics = start_requirements(
            {"nodes": nodes},
            entry or nodes[0]["id"],
            local or {},
            shared or {},
            inputs or {},
            checkpoint=lambda: None,
            child_parameters=children,
            child_writes=writes,
            inherited=inherited,
            on_call=on_call,
            child_returns=returns,
        )
        for item in required:
            validate("urn:deskweave:query:1#/$defs/runRequirementsItem", item)
        for problem in diagnostics:
            validate("urn:deskweave:query:1#/$defs/diagnosticsItem", problem)
        self.assertEqual(len(required), len({item["name"] for item in required}))
        return {item["name"]: item["satisfied"] for item in required}, diagnostics

    def test_only_paths_from_the_selected_node_need_values(self):
        nodes = [
            assign("month", path("vars", "skipped"), next="finish"),
            finish(month=path("vars", "month"), attempts=path("run", "attempts")),
        ]
        self.assertEqual(reachable({"nodes": nodes}, "finish", checkpoint=lambda: None), {"finish"})
        required, problems = self.inspect(nodes, entry="finish", local={"month": "2026-10"})
        self.assertEqual(required, {"month": True, "run.attempts": False})
        self.assertEqual(problems[0]["fieldPath"], "/runVariables/attempts")
        self.assertEqual(problems[0]["nodeId"], "finish")

    def test_both_branches_must_produce_a_value_before_the_join(self):
        nodes = [
            node("branch", "logic.branch", {"condition": True}, yes="set", no="other"),
            assign("x", 1, next="finish"),
            finish(value=path("vars", "x")),
            node("other", "time.wait", {"durationMs": 0}, next="finish"),
        ]
        self.assertEqual(self.inspect(nodes)[0], {"x": False})
        nodes[-1]["store"] = "x"
        self.assertEqual(self.inspect(nodes), ({}, []))
        nodes[-1]["on"]["error"] = "finish"
        self.assertEqual(self.inspect(nodes)[0], {"x": False})
        self.assertEqual(self.inspect(nodes, local={"x": 1}), ({"x": True}, []))

    def test_initial_value_is_not_used_to_prune_a_branch_that_replaces_it(self):
        nodes = [
            node("branch", "logic.branch", {"condition": True}, yes="set", no="finish"),
            assign("ready", True, next="finish"),
            finish(ok=operation("and", path("vars", "ready"), path("vars", "needed"))),
        ]
        required, problems = self.inspect(nodes, local={"ready": False})
        self.assertEqual(required, {"ready": True, "needed": False})
        self.assertEqual(problems[0]["fieldPath"], "/initialVariables/needed")

    def test_shared_write_and_nested_update_have_distinct_preconditions(self):
        write = assign("x", 9, next="finish")
        write["params"]["scope"] = "run"
        nodes = [write, finish(shared=path("run", "x"), local=path("vars", "x"))]
        self.assertEqual(self.inspect(nodes)[0], {"x": False})
        write["params"]["path"] = ["items", 1]
        for shared in ({}, {"x": {"items": [1]}}, {"x": False}):
            self.assertFalse(self.inspect(nodes, shared=shared)[0]["run.x"])
        required, problems = self.inspect(
            nodes, local={"x": False}, shared={"x": {"items": [0, 1]}}
        )
        self.assertEqual(required, {"x": True, "run.x": True})
        self.assertEqual(problems, [])

    def test_runtime_expression_types_short_circuit_and_raw_literals(self):
        wait = node("wait", "time.wait", {"durationMs": path("vars", "time")}, next="finish")
        result = finish(
            optional=operation("coalesce", path("run", "missing"), False),
            quiet=operation("or", True, path("vars", "ignored")),
            raw={"$literal": path("vars", "preserved")},
            value=path("vars", "data"),
        )
        initial = {"time": 12.0, "data": path("vars", "not-an-expression")}
        self.assertEqual(
            self.inspect([wait, result], local=initial),
            ({"time": True, "data": True}, []),
        )
        for bad in (True, "12", -1, 0.5):
            required, problems = self.inspect([wait], local={"time": bad})
            self.assertEqual(required, {"time": False})
            self.assertEqual(problems[0]["fieldPath"], "/initialVariables/time")
        arithmetic = finish(amount=operation("add", path("vars", "subtotal"), 1))
        self.assertEqual(
            self.inspect([arithmetic], local={"subtotal": False})[0], {"subtotal": False}
        )

    def test_dynamic_operand_does_not_hide_other_requirements(self):
        first = assign("calculated", path("runtime", "runVariablesVersion"), next="finish")
        last = finish(total=operation("add", path("vars", "calculated"), path("run", "tax")))
        self.assertEqual(self.inspect([first, last])[0], {"run.tax": False})
        self.assertEqual(self.inspect([first, last], shared={"tax": False})[0], {"run.tax": False})
        self.assertEqual(self.inspect([first, last], shared={"tax": 0}), ({"run.tax": True}, []))

    def test_known_assignment_can_short_circuit_but_missing_inputs_still_fail(self):
        first = assign("ready", False, next="finish")
        last = finish(ok=operation("and", path("vars", "ready"), path("vars", "unread")))
        self.assertEqual(self.inspect([first, last]), ({}, []))
        last = finish(total=operation("add", path("vars", "before"), path("run", "tax")))
        required, problems = self.inspect([last], local={"before": True}, shared={"tax": 0})
        self.assertEqual(required, {"before": False, "run.tax": True})
        self.assertEqual(problems[0]["fieldPath"], "/initialVariables/before")

    def test_child_inputs_use_fixed_parameter_types_and_runtime_outputs_are_deferred(self):
        children = {"child": ({"count": "integer", "optional": "boolean"}, {"count"})}
        for action, extra in (
            ("flow.call", {"mode": "wait"}),
            (
                "flow.loop",
                {"mode": "while", "condition": True, "timeoutMs": 100, "maxIterations": 1},
            ),
            ("flow.repeat", {"count": 1}),
        ):
            with self.subTest(action=action):
                params = {"workflow": "child", **extra}
                step = node("child", action, params, next="finish")
                for invalid in ({}, {"count": 1, "extra": 0}, {"count": False}):
                    params["inputs"] = invalid
                    self.assertTrue(self.inspect([step], children=children)[1])
                    self.assertEqual(
                        self.inspect([step, finish()], entry="finish", children=children), ({}, [])
                    )
                params["inputs"] = {"count": path("vars", "number")}
                required, problems = self.inspect([step], local={"number": "1"}, children=children)
                self.assertEqual(required, {"number": False})
                self.assertEqual(problems[0]["fieldPath"], "/initialVariables/number")
                self.assertEqual(
                    self.inspect([step], local={"number": 1.0}, children=children),
                    ({"number": True}, []),
                )
                params["inputs"] = {"count": path("runtime", "iterationIndex")}
                self.assertEqual(self.inspect([step], children=children), ({}, []))

    def test_join_requires_a_handle_produced_on_the_selected_path(self):
        call = node(
            "call", "flow.call", {"workflow": "child", "mode": "start", "inputs": {}}, next="join"
        )
        call["store"] = "h"
        join = node("join", "flow.join", {"handle": path("vars", "h"), "timeoutMs": 0})
        for handle in (path("vars", "h"), path("calls", "call"), path("prev")):
            join["params"]["handle"] = handle
            self.assertEqual(self.inspect([call, join]), ({}, []))
            self.assertTrue(self.inspect([call, join], entry="join", local={"h": "x"})[1])
        join["params"]["handle"] = path("inputs", "handle")
        self.assertTrue(self.inspect([join], inputs={"handle": "old-frame"})[1])
        self.assertEqual(
            self.inspect([finish(name=path("inputs", "handle"))], inputs={"handle": "old-frame"}),
            ({}, []),
        )

    def test_handle_can_be_wrapped_copied_and_written_to_a_member(self):
        call = node(
            "call", "flow.call", {"workflow": "job", "mode": "start", "inputs": {}}, next="set"
        )
        call["store"] = "h"
        store = assign("box", {"rows": [{"id": path("vars", "h")}]}, next="join")
        store["store"] = "status"
        join = node("join", "flow.join", {"timeoutMs": 10})
        for prefix in (("vars", "box"), ("prev", "value"), ("vars", "status", "value")):
            join["params"]["handle"] = path(*prefix, "rows", 0, "id")
            self.assertEqual(self.inspect([call, store, join]), ({}, []))
        store["params"]["value"] = path("vars", "h")
        join["params"]["handle"] = path("prev", "value")
        self.assertEqual(self.inspect([call, store, join]), ({}, []))
        store["params"]["path"] = ["ids", 0]
        join["params"]["handle"] = path("vars", "box", "ids", 0)
        original = {"box": {"ids": ["old"]}}
        self.assertEqual(self.inspect([call, store, join], local=original), ({"box": True}, []))
        store["params"]["value"] = "old"
        self.assertTrue(self.inspect([call, store, join], local=original)[1])

    def test_shared_writes_are_guaranteed_only_on_successful_completion(self):
        call = node(
            "call", "flow.call", {"workflow": "job", "mode": "wait", "inputs": {}}, next="finish"
        )
        last = finish(ok=operation("and", path("run", "ready"), path("vars", "needed")))
        writes = {"call": ({"ready"}, {"ready"})}
        for initial in ({}, {"ready": False}):
            required, _ = self.inspect([call, last], shared=initial, writes=writes)
            self.assertEqual(required, {"needed": False})
        last = finish(ok=path("run", "ready"))
        call["on"]["error"] = "finish"
        self.assertEqual(self.inspect([call, last], writes=writes)[0], {"run.ready": False})
        del call["on"]["error"]
        call["params"]["mode"] = "start"
        self.assertEqual(self.inspect([call, last], writes=writes)[0], {"run.ready": False})
        join = node(
            "join", "flow.join", {"handle": path("calls", "call"), "timeoutMs": 100}, next="finish"
        )
        call["on"]["next"] = "join"
        self.assertEqual(self.inspect([call, join, last], writes=writes), ({}, []))

    def test_join_uses_the_writes_common_to_all_possible_fresh_handles(self):
        branch = node("choose", "logic.branch", {"condition": True}, yes="a", no="b")
        nodes = [branch]
        for name in ("a", "b"):
            call = node(
                name,
                "flow.call",
                {"workflow": name, "mode": "start", "inputs": {}},
                next="wrap" + name,
            )
            wrap = node(
                "wrap" + name,
                "data.assign",
                {"name": "box", "value": {"id": path("prev")}},
                next="join",
            )
            nodes.extend((call, wrap))
        join = node(
            "join",
            "flow.join",
            {"handle": path("vars", "box", "id"), "timeoutMs": 10},
            next="finish",
        )
        nodes.extend((join, finish(both=path("run", "ready"), one=path("run", "onlyA"))))
        writes = {"a": ({"ready", "onlyA"}, {"ready", "onlyA"}), "b": ({"ready"}, {"ready"})}
        required, problems = self.inspect(nodes, writes=writes)
        self.assertEqual(required, {"run.onlyA": False})
        self.assertEqual([item["nodeId"] for item in problems], ["finish"])
        nodes[4]["params"]["value"]["id"] = "old"
        self.assertIn("join", {item["nodeId"] for item in self.inspect(nodes, writes=writes)[1]})

    def test_until_condition_sees_child_writes_but_inputs_and_while_do_not(self):
        params = {
            "workflow": "job",
            "mode": "until",
            "condition": path("run", "done"),
            "inputs": {},
            "timeoutMs": 100,
            "maxIterations": 1,
        }
        loop = node("loop", "flow.loop", params)
        writes = {"loop": ({"done"}, {"done"})}
        self.assertEqual(self.inspect([loop], writes=writes), ({}, []))
        params["inputs"]["value"] = path("run", "done")
        self.assertEqual(self.inspect([loop], writes=writes)[0], {"run.done": False})
        params["inputs"].clear()
        params["mode"] = "while"
        self.assertEqual(self.inspect([loop], writes=writes)[0], {"run.done": False})

    def test_child_inherits_only_run_values_and_its_explicit_arguments(self):
        states = {}
        start = node(
            "start", "flow.call", {"workflow": "job", "mode": "start", "inputs": {}}, next="set"
        )
        start["store"] = "h"
        write = assign("ready", True, next="child")
        write["params"]["scope"] = "run"
        call = node(
            "child",
            "flow.call",
            {
                "workflow": "child",
                "mode": "wait",
                "inputs": {"enabled": path("run", "ready"), "copied": path("vars", "h")},
            },
        )
        self.inspect([start, write, call], local={"private": 42}, on_call=states.__setitem__)
        state = states["child"]
        self.assertEqual(
            state.keys(), {("run", "ready"), ("inputs", "enabled"), ("inputs", "copied")}
        )
        self.assertIs(state["inputs", "enabled"].data, True)
        child = finish(ok=operation("and", path("inputs", "enabled"), path("run", "needed")))
        self.assertEqual(self.inspect([child], inherited=state)[0], {"run.needed": False})
        join = node("join", "flow.join", {"handle": path("inputs", "copied"), "timeoutMs": 1})
        self.assertEqual(self.inspect([join], inherited=state), ({}, []))

    def test_child_failures_trace_actual_root_fields_and_keep_child_local_names_private(self):
        states = {}
        call = node(
            "forward",
            "flow.call",
            {
                "workflow": "child",
                "mode": "wait",
                "inputs": {"handle": path("vars", "old"), "delay": path("inputs", "duration")},
            },
        )
        self.inspect(
            [call], local={"old": "a" * 32}, inputs={"duration": -1}, on_call=states.__setitem__
        )
        state = states["child"]
        join = node("join", "flow.join", {"handle": path("inputs", "handle"), "timeoutMs": 1})
        needs, errors = self.inspect([join], inherited=state)
        self.assertEqual(needs, {"old": False})
        self.assertEqual(errors[0]["fieldPath"], "/initialVariables/old")
        wait = node("wait", "time.wait", {"durationMs": path("vars", "delay")})
        for source, expected in (
            (path("run", "delay"), "/runVariables/delay"),
            (path("inputs", "delay"), "/inputs/duration"),
            (path("vars", "private"), "/startNode"),
        ):
            child = [assign("delay", source, next="wait"), wait]
            needs, errors = self.inspect(
                child, inherited=state, shared={"delay": "late"}, local={"private": False}
            )
            self.assertEqual([error["fieldPath"] for error in errors], [expected])
            self.assertNotIn("private", needs)
        wait["params"]["durationMs"] = operation("add", path("run", "delay"), path("run", "offset"))
        needs, errors = self.inspect([wait], shared={"delay": 1, "offset": -2}, inherited=state)
        self.assertEqual(needs, {"run.delay": False, "run.offset": False})
        self.assertEqual(
            {e["fieldPath"] for e in errors}, {"/runVariables/delay", "/runVariables/offset"}
        )

    def test_fresh_handle_keeps_its_creators_writes_across_calls_with_repeated_node_ids(self):
        start = node(
            "start", "flow.call", {"workflow": "job", "mode": "start", "inputs": {}}, next="set"
        )
        start["store"] = "h"
        write = assign("shared", path("vars", "h"), next="forward")
        write["params"]["scope"] = "run"
        call = node(
            "forward",
            "flow.call",
            {"workflow": "child", "mode": "wait", "inputs": {"handle": path("vars", "h")}},
        )
        states = {}
        self.inspect(
            [start, write, call],
            writes={"start": ({"ready"}, {"ready"})},
            on_call=states.__setitem__,
        )
        for handle in (path("inputs", "handle"), path("run", "shared")):
            join = node("join", "flow.join", {"handle": handle, "timeoutMs": 1}, next="finish")
            needs, errors = self.inspect(
                [join, finish(ok=path("run", "ready"), other=path("run", "unrelated"))],
                inherited=states["child"],
                writes={"start": ({"unrelated"}, {"unrelated"})},
            )
            self.assertEqual(needs, {"run.unrelated": False})
            self.assertEqual([error["fieldPath"] for error in errors], ["/runVariables/unrelated"])

    def test_inherited_merge_retains_equal_arguments_and_checks_possible_writes(self):
        def incoming(enabled, assign_first=False):
            states = {}
            call = node(
                "call",
                "flow.call",
                {"workflow": "child", "mode": "wait", "inputs": {"enabled": enabled}},
            )
            write = assign("ready", True, next="call")
            write["params"]["scope"] = "run"
            self.inspect([write, call] if assign_first else [call], on_call=states.__setitem__)
            return states["child"]

        common = merge_inherited(incoming(False), incoming(False), checkpoint=lambda: None)
        child = finish(ok=operation("and", path("inputs", "enabled"), path("run", "ready")))
        self.assertEqual(self.inspect([child], inherited=common), ({}, []))
        merged = merge_inherited(common, incoming(True, True), checkpoint=lambda: None)
        self.assertEqual(self.inspect([child], inherited=merged)[0], {"run.ready": False})
        self.assertEqual(
            self.inspect([child], inherited=merged, shared={"ready": True}),
            ({"run.ready": True}, []),
        )

    def test_zero_iteration_calls_are_skipped_and_later_inputs_observe_writes(self):
        condition = operation("and", path("run", "ready"), path("vars", "needed"))
        repeat = node(
            "repeat", "flow.repeat", {"workflow": "job", "inputs": {"flag": condition}, "count": 0}
        )
        writes = {"repeat": ({"ready"}, {"ready"})}
        for count in (0, 1, 2, 10000):
            repeat["params"]["count"] = count
            called = []
            required, errors = self.inspect(
                [repeat],
                shared={"ready": False},
                writes=writes,
                on_call=lambda name, state, seen=called: seen.append(name),
            )
            self.assertEqual(called, ["job"] if count else [])
            self.assertEqual("needed" in required, count > 1)
            self.assertEqual(bool(errors), count > 1)
        loop = node(
            "loop",
            "flow.loop",
            {
                "workflow": "job",
                "inputs": {},
                "condition": False,
                "mode": "while",
                "timeoutMs": 100,
                "maxIterations": 3,
            },
        )
        self.assertEqual(
            self.inspect([loop], on_call=lambda *_: self.fail("zero iterations")), ({}, [])
        )
        loop["params"]["condition"] = operation(
            "or", operation("not", path("run", "ready")), path("vars", "needed")
        )
        required, _ = self.inspect(
            [loop], shared={"ready": False}, writes={"loop": writes["repeat"]}
        )
        self.assertEqual(required, {"run.ready": True, "needed": False})

    def test_helper_preserves_other_fields_in_a_shared_object(self):
        spawn = node(
            "spawn", "flow.call", {"mode": "start", "workflow": "worker", "inputs": {}}, next="set"
        )
        save = assign("bundle", {"ticket": path("calls", "spawn"), "comment": ""}, next="call")
        save["params"]["scope"] = "run"
        call = node(
            "call", "flow.call", {"mode": "wait", "workflow": "helper", "inputs": {}}, next="join"
        )
        join = node(
            "join", "flow.join", {"handle": path("run", "bundle", "ticket"), "timeoutMs": 10}
        )
        for member in ("comment", "ticket"):
            with self.subTest(member=member):
                edit = assign("bundle", "tag")
                edit["params"].update(scope="run", path=[member])
                child = return_origins(
                    {"entry": "set", "nodes": [edit]},
                    child_returns={},
                    child_writes={},
                    checkpoint=lambda: None,
                )
                _, problems = self.inspect(
                    [spawn, save, call, join],
                    writes={"call": ({"bundle"}, {"bundle"})},
                    returns={"helper": child},
                )
                self.assertEqual(bool(problems), member == "ticket")

    def test_shared_handles_require_successful_uncontested_writes(self):
        spawn = node(
            "spawn",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="set",
        )
        write = assign("ticket", path("calls", "spawn"))
        write["params"]["scope"] = "run"
        call = node(
            "helper",
            "flow.call",
            {"mode": "wait", "workflow": "helper", "inputs": {}},
            next="join",
        )
        join = node("join", "flow.join", {"handle": path("run", "ticket"), "timeoutMs": 100})
        effects = {"helper": ({"ticket"}, {"ticket"})}

        def accepted(nodes, *, workers=None, caller=None):
            summary = return_origins(
                {"entry": "spawn", "nodes": nodes},
                child_returns={},
                child_writes=workers or {},
                checkpoint=lambda: None,
            )
            return not self.inspect(
                caller or [call, join], writes=effects, returns={"helper": summary}
            )[1]

        self.assertTrue(accepted([spawn, write]))
        self.assertFalse(accepted([spawn, write], workers={"spawn": (set(), {"ticket"})}))
        call["on"]["error"] = "join"
        self.assertFalse(accepted([spawn, write]))
        del call["on"]["error"]
        call["params"]["mode"] = "start"
        self.assertFalse(accepted([spawn, write]))
        waited = node(
            "waited", "flow.join", {"handle": path("calls", "helper"), "timeoutMs": 10}, next="join"
        )
        call["on"]["next"] = "waited"
        self.assertTrue(accepted([spawn, write], caller=[call, waited, join]))
        again = node("again", "flow.join", dict(waited["params"]), next="join")
        waited["on"]["next"] = "again"
        self.assertTrue(accepted([spawn, write], caller=[call, waited, again, join]))
        waited["on"]["next"] = "join"
        replace = node(
            "replace",
            "data.assign",
            {"scope": "run", "name": "ticket", "value": "old"},
            next="waited",
        )
        call["on"]["next"] = "replace"
        self.assertFalse(accepted([spawn, write], caller=[call, replace, waited, join]))

    def test_shared_handle_summary_keeps_only_common_bound_origins(self):
        branch = node("choose", "logic.branch", {"condition": True}, yes="set", no="other")
        incoming = path("inputs", "ticket")
        write = assign("shared", {"ticket": incoming})
        write["params"]["scope"] = "run"
        other = node("other", "data.assign", dict(write["params"]))
        spawn = node(
            "spawn",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="repeat",
        )
        repeat = node(
            "repeat",
            "flow.repeat",
            {"count": 2, "workflow": "helper", "inputs": {"ticket": path("calls", "spawn")}},
            next="join",
        )
        join = node(
            "join", "flow.join", {"handle": path("run", "shared", "ticket"), "timeoutMs": 10}
        )
        writes = ({"shared"}, {"shared"})

        def accepted():
            inner = return_origins(
                {"entry": "choose", "nodes": [branch, write, other]},
                child_returns={},
                child_writes={},
                checkpoint=lambda: None,
            )
            call = node(
                "call",
                "flow.call",
                {"mode": "wait", "workflow": "inner", "inputs": {"ticket": incoming}},
            )
            outer = return_origins(
                {"entry": "call", "nodes": [call]},
                child_returns={"inner": inner},
                child_writes={"call": writes},
                checkpoint=lambda: None,
            )
            return not self.inspect(
                [spawn, repeat, join], writes={"repeat": writes}, returns={"helper": outer}
            )[1]

        self.assertTrue(accepted())
        repeat["params"]["count"] = 0
        self.assertFalse(accepted())
        repeat["params"]["count"] = 2
        repeat["params"]["inputs"]["ticket"] = "old"
        self.assertFalse(accepted())
        repeat["params"]["inputs"]["ticket"] = path("calls", "spawn")
        other["params"]["value"] = {"ticket": "old"}
        self.assertFalse(accepted())

    def test_joined_writes_become_guaranteed_only_on_the_success_path(self):
        spawn = node(
            "spawn", "flow.call", {"workflow": "worker", "mode": "start", "inputs": {}}, next="set"
        )
        write = assign("ticket", path("prev"))
        write["params"]["scope"] = "run"
        writer = return_origins(
            {"entry": "spawn", "nodes": [spawn, write]},
            child_returns={},
            child_writes={},
            checkpoint=lambda: None,
        )
        start = node(
            "source",
            "flow.call",
            {"workflow": "writer", "mode": "start", "inputs": {}},
            next="collect",
        )
        collect = node("collect", "flow.join", {"handle": path("prev"), "timeoutMs": 10})
        call = node(
            "relay", "flow.call", {"workflow": "relay", "mode": "start", "inputs": {}}, next="wait"
        )
        wait = node("wait", "flow.join", {"handle": path("prev"), "timeoutMs": 10}, next="join")
        join = node("join", "flow.join", {"handle": path("run", "ticket"), "timeoutMs": 10})

        def accepted():
            relay = return_origins(
                {"entry": "source", "nodes": [start, collect, finish()]},
                child_returns={"writer": writer},
                child_writes={"source": ({"ticket"}, {"ticket"})},
                checkpoint=lambda: None,
            )
            return not self.inspect(
                [call, wait, join],
                returns={"relay": relay},
                writes={"relay": (set(), {"ticket"})},
            )[1]

        self.assertTrue(accepted())
        collect["on"]["error"] = "finish"
        self.assertFalse(accepted())
        start["on"]["next"] = "finish"
        self.assertFalse(accepted())

    def test_returned_writer_is_matched_to_its_call_before_trusting_shared_handles(self):
        spawn = node(
            "spawn", "flow.call", {"workflow": "worker", "mode": "start", "inputs": {}}, next="set"
        )
        write = assign("ticket", path("prev"), next="finish")
        write["params"]["scope"] = "run"
        launch = node(
            "launch",
            "flow.call",
            {"workflow": "writer", "mode": "start", "inputs": {}},
            next="finish",
        )
        params = {"workflow": "helper", "mode": "wait", "inputs": {}}
        first = node("first", "flow.call", params, next="wait")
        second = node("second", "flow.call", params, next="wait")
        wait = node(
            "wait", "flow.join", {"handle": path("prev", "id"), "timeoutMs": 10}, next="join"
        )
        join = node("join", "flow.join", {"handle": path("run", "ticket"), "timeoutMs": 10})
        possible = (set(), {"ticket"})

        def accepted(*steps, race=False):
            writer = return_origins(
                {"entry": "spawn", "nodes": [spawn, write, finish(id=path("calls", "spawn"))]},
                child_returns={},
                child_writes={"spawn": possible} if race else {},
                checkpoint=lambda: None,
            )
            helper = return_origins(
                {"entry": "launch", "nodes": [launch, finish(id=path("calls", "launch"))]},
                child_returns={"writer": writer},
                child_writes={"launch": ({"ticket"}, {"ticket"})},
                checkpoint=lambda: None,
            )
            return not self.inspect(
                [first, *steps, join],
                writes={"first": possible, "second": possible},
                returns={"helper": helper},
            )[1]

        self.assertTrue(accepted(wait))
        again = node(
            "again",
            "flow.join",
            {"handle": path("calls", "first", "id"), "timeoutMs": 10},
            next="join",
        )
        wait["on"]["next"] = "again"
        self.assertTrue(accepted(wait, again))
        overwrite = node(
            "overwrite",
            "data.assign",
            {"scope": "run", "name": "ticket", "value": "old"},
            next="again",
        )
        wait["on"]["next"] = "overwrite"
        self.assertFalse(accepted(wait, overwrite, again))
        wait["on"]["next"] = "join"
        write["on"].clear()
        self.assertTrue(accepted(wait))
        self.assertFalse(accepted(wait, race=True))
        wait["on"]["error"] = "join"
        self.assertFalse(accepted(wait))
        del wait["on"]["error"]
        first["on"]["next"] = "join"
        self.assertFalse(accepted())
        first["on"]["next"] = "second"
        self.assertTrue(accepted(second, wait))
        wait["params"]["handle"] = path("calls", "first", "id")
        self.assertFalse(accepted(second, wait))
        replace = node(
            "replace",
            "data.assign",
            {"scope": "run", "name": "ticket", "value": "old"},
            next="wait",
        )
        first["on"]["next"] = "replace"
        self.assertFalse(accepted(replace, wait))
        first["on"]["next"] = "wait"
        write["params"]["value"] = "old"
        self.assertFalse(accepted(wait))

    def test_last_output_requires_a_guaranteed_successful_iteration_and_a_fresh_handle(self):
        shape = return_origins(
            {"entry": "finish", "nodes": [finish(ticket=path("inputs", "ticket"))]},
            child_returns={},
            child_writes={},
            checkpoint=lambda: None,
        )
        start = node(
            "start", "flow.call", {"mode": "start", "workflow": "worker", "inputs": {}}, next="each"
        )
        params = {"workflow": "helper", "inputs": {"ticket": path("calls", "start")}, "count": 2}
        each = node("each", "flow.repeat", params, next="join")
        each["store"] = "iteration"
        join = node(
            "join",
            "flow.join",
            {"handle": path("vars", "iteration", "lastOutput", "ticket"), "timeoutMs": 10},
        )

        def accepted():
            return not self.inspect([start, each, join], returns={"helper": shape})[1]

        self.assertTrue(accepted())
        each["on"]["error"] = "join"
        self.assertFalse(accepted())
        del each["on"]["error"]
        params["count"] = 0
        self.assertFalse(accepted())
        params["count"] = path("runtime", "iterationIndex")
        self.assertFalse(accepted())
        del params["count"]
        each["action"] = "flow.loop"
        params.update(mode="while", condition=False, maxIterations=2, timeoutMs=1000)
        self.assertFalse(accepted())
        params["condition"] = operation("less", path("runtime", "loop", "index"), 1)
        self.assertFalse(accepted())
        params.update(mode="until", condition=True)
        self.assertTrue(accepted())
        params["inputs"]["ticket"] = "prior-run"
        self.assertFalse(accepted())

    def test_nested_loop_signals_bypass_wait_successors_and_preserve_error_paths(self):
        def summary(nodes, children=None, writes=None):
            return return_origins(
                {"entry": nodes[0]["id"], "nodes": nodes},
                child_returns=children or {},
                child_writes=writes or {},
                checkpoint=lambda: None,
            )

        start = node(
            "spawn", "flow.call", {"workflow": "worker", "mode": "start", "inputs": {}}, next="set"
        )
        share = assign("shared", path("calls", "spawn"), next="signal")
        share["params"]["scope"] = "run"
        signal = node("signal", "flow.break", {"values": {"ticket": path("calls", "spawn")}})
        wait = node(
            "wait", "flow.call", {"workflow": "leaf", "mode": "wait", "inputs": {}}, next="replace"
        )
        replace = node(
            "replace",
            "data.assign",
            {"scope": "run", "name": "shared", "value": "old"},
            next="finish",
        )
        unreachable = finish(ticket=path("vars", "skipped"))
        effects = ({"shared"}, {"shared"})
        each = node(
            "each", "flow.repeat", {"workflow": "mid", "count": 1, "inputs": {}}, next="join"
        )
        join = node(
            "join",
            "flow.join",
            {"handle": path("calls", "each", "lastOutput", "ticket"), "timeoutMs": 10},
            next="shared",
        )
        check = node("shared", "flow.join", {"handle": path("run", "shared"), "timeoutMs": 10})

        def inspect():
            leaf = summary([start, share, signal])
            mid = [wait, replace, unreachable]
            self.assertEqual(
                self.inspect(mid, writes={"wait": effects}, returns={"leaf": leaf}), ({}, [])
            )
            result = summary(mid, {"leaf": leaf}, {"wait": effects})
            return self.inspect(
                [each, join, check], writes={"each": effects}, returns={"mid": result}
            )[1]

        for kind in ("flow.break", "flow.continue"):
            signal["action"] = kind
            with self.subTest(kind=kind):
                self.assertFalse(inspect())
                wait["on"]["error"] = "replace"
                leaf = summary([start, share, signal])
                self.assertEqual(
                    self.inspect([wait, replace, unreachable], returns={"leaf": leaf})[0],
                    {"skipped": False},
                )
                del wait["on"]["error"]

        each["action"] = "flow.loop"
        each["params"] = {
            "workflow": "mid",
            "inputs": {},
            "mode": "until",
            "condition": path("vars", "condition"),
            "maxIterations": 1,
            "timeoutMs": 100,
        }
        self.assertEqual(
            [problem["fieldPath"] for problem in inspect()], ["/initialVariables/condition"]
        )
        signal["action"] = "flow.break"
        self.assertFalse(inspect())

    def test_signal_and_normal_outputs_are_intersected_only_by_the_owning_loop(self):
        def summary(nodes, children=None):
            return return_origins(
                {"entry": nodes[0]["id"], "nodes": nodes},
                child_returns=children or {},
                child_writes={},
                checkpoint=lambda: None,
            )

        start = node(
            "worker",
            "flow.call",
            {"workflow": "worker", "mode": "start", "inputs": {}},
            next="choose",
        )
        choose = node("choose", "logic.branch", {"condition": True}, yes="signal", no="finish")
        signal = node("signal", "flow.continue", {"values": {"ticket": "old"}})
        wait = node(
            "wait", "flow.call", {"workflow": "leaf", "inputs": {}, "mode": "wait"}, next="spawn"
        )
        spawn = node(
            "spawn",
            "flow.call",
            {"workflow": "worker", "mode": "start", "inputs": {}},
            next="finish",
        )
        each = node(
            "each", "flow.repeat", {"workflow": "mid", "count": 1, "inputs": {}}, next="join"
        )
        join = node(
            "join", "flow.join", {"handle": path("prev", "lastOutput", "ticket"), "timeoutMs": 10}
        )

        def accepted():
            leaf = summary([start, choose, signal, finish()])
            mid = summary([wait, spawn, finish(ticket=path("prev"))], {"leaf": leaf})
            return not self.inspect([each, join], returns={"mid": mid})[1]

        self.assertFalse(accepted())
        signal["params"]["values"]["ticket"] = path("calls", "worker")
        self.assertTrue(accepted())
        signal["params"]["values"]["ticket"] = "old"
        choose["on"]["no"] = "signal"
        self.assertFalse(accepted())
        wait["action"] = "flow.repeat"
        wait["params"] = {"workflow": "leaf", "inputs": {}, "count": 1}
        self.assertTrue(accepted())

    def test_join_output_keeps_the_original_background_call_arguments(self):
        source = return_origins(
            {"entry": "finish", "nodes": [finish(ticket=path("inputs", "id"))]},
            child_returns={},
            child_writes={},
            checkpoint=lambda: None,
        )
        launch = node(
            "source",
            "flow.call",
            {"mode": "start", "workflow": "source", "inputs": {"id": path("inputs", "id")}},
            next="finish",
        )
        relay = return_origins(
            {"entry": "source", "nodes": [launch, finish(handle=path("prev"))]},
            child_returns={"source": source},
            child_writes={},
            checkpoint=lambda: None,
        )

        def invoke(name, value, after):
            params = {"mode": "wait", "workflow": "relay", "inputs": {"id": value}}
            return node(name, "flow.call", params, next=after)

        spawn = node(
            "spawn",
            "flow.call",
            {"workflow": "worker", "mode": "start", "inputs": {}},
            next="first",
        )
        wait = node(
            "wait",
            "flow.join",
            {"handle": path("calls", "first", "handle"), "timeoutMs": 10},
            next="join",
        )
        join = node(
            "join", "flow.join", {"handle": path("calls", "wait", "ticket"), "timeoutMs": 10}
        )
        steps = [
            spawn,
            invoke("first", path("prev"), "second"),
            invoke("second", "old", "wait"),
            wait,
            join,
        ]
        self.assertEqual(self.inspect(steps, returns={"relay": relay}), ({}, []))
        wait["params"]["handle"] = path("calls", "second", "handle")
        self.assertEqual(self.inspect(steps, returns={"relay": relay})[1][0]["nodeId"], "join")

    def test_sync_output_is_bound_separately_for_each_call_site_and_nested_helper(self):
        def summary(nodes, children=None):
            return return_origins(
                {"nodes": nodes, "entry": nodes[0]["id"]},
                child_returns=children or {},
                child_writes={},
                checkpoint=lambda: None,
            )

        def call(name, resource, ticket, after):
            return node(
                name,
                "flow.call",
                {
                    "workflow": resource,
                    "mode": "wait",
                    "inputs": {"id": ticket},
                },
                next=after,
            )

        inner = summary(
            [
                assign("copy", path("inputs", "id"), next="finish"),
                finish(box=[path("prev", "value")]),
            ]
        )
        outer = summary(
            [
                call("pass", "inner", path("inputs", "id"), "finish"),
                finish(ticket=path("prev", "box", 0)),
            ],
            {"inner": inner},
        )
        launch = node(
            "launch",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="first",
        )
        first = call("first", "helper", path("prev"), "second")
        second = call("second", "helper", path("vars", "old"), "join")
        join = node(
            "join", "flow.join", {"handle": path("calls", "first", "ticket"), "timeoutMs": 100}
        )
        steps = [launch, first, second, join]
        result = self.inspect(steps, local={"old": "old"}, returns={"helper": outer})
        self.assertEqual(result[1], [])
        join["params"]["handle"] = path("calls", "second", "ticket")
        result = self.inspect(steps, local={"old": "old"}, returns={"helper": outer})
        self.assertEqual(result[1][0]["fieldPath"], "/initialVariables/old")

    def test_forwarded_handle_survives_branch_merge_and_sibling_updates(self):
        ticket = path("inputs", "ticket")
        helper = return_origins(
            {"entry": "finish", "nodes": [finish(ticket=ticket, rows=[{"ticket": ticket}])]},
            child_returns={},
            child_writes={},
            checkpoint=lambda: None,
        )
        spawn = node(
            "spawn",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="branch",
        )
        spawn["store"] = "h"
        branch = node("branch", "logic.branch", {"condition": True}, yes="left", no="right")

        def relay(name):
            params = {"mode": "wait", "workflow": "helper", "inputs": {"ticket": path("vars", "h")}}
            return {**node(name, "flow.call", params, next="join"), "store": "box"}

        left, right = relay("left"), relay("right")
        join = node(
            "join", "flow.join", {"handle": path("vars", "box", "ticket"), "timeoutMs": 100}
        )
        steps = [spawn, branch, left, right, join]

        def accepted():
            return not self.inspect(steps, returns={"helper": helper})[1]

        with self.subTest(route="merge"):
            self.assertTrue(accepted())
            right["params"]["inputs"]["ticket"] = "old"
            self.assertFalse(accepted())

        spawn["on"]["next"] = "left"
        left["on"]["next"] = "set"
        write = assign("box", "tag", next="join")
        steps = [spawn, left, write, join]
        for prefix in ([], ["rows", 0]):
            with self.subTest(route="update", prefix=prefix):
                join["params"]["handle"] = path("vars", "box", *prefix, "ticket")
                write["params"]["path"] = [*prefix, "comment"]
                self.assertTrue(accepted())
                write["params"]["path"] = [*prefix, "ticket"]
                self.assertFalse(accepted())

    def test_only_guaranteed_returns_can_supply_a_waited_handle(self):
        launch = node(
            "launch",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="helper",
        )
        helper = node(
            "helper",
            "flow.call",
            {
                "mode": "wait",
                "workflow": "helper",
                "inputs": {"fresh": path("prev")},
            },
            next="join",
        )
        join = node("join", "flow.join", {"handle": path("prev", "ticket"), "timeoutMs": 100})

        def accepted(nodes):
            summary = return_origins(
                {"entry": "choose", "nodes": nodes},
                child_returns={},
                child_writes={},
                checkpoint=lambda: None,
            )
            return not self.inspect([launch, helper, join], returns={"helper": summary})[1]

        fresh = path("inputs", "fresh")
        branch = node("choose", "logic.branch", {"condition": True}, yes="finish", no="other")
        other = node("other", "flow.return", {"values": {"ticket": fresh}})
        self.assertTrue(accepted([branch, finish(ticket=fresh), other]))
        for ordinary in ("old", {"$literal": fresh}):
            other["params"]["values"]["ticket"] = ordinary
            self.assertFalse(accepted([branch, finish(ticket=fresh), other]))
        self.assertFalse(
            accepted([branch, finish(ticket=fresh), node("other", "time.wait", {"durationMs": 0})])
        )
        branch["on"]["no"] = "set"
        self.assertFalse(
            accepted(
                [
                    branch,
                    assign("old", "stale", next="finish"),
                    finish(ticket=operation("coalesce", path("vars", "old"), fresh)),
                ]
            )
        )

        branch["on"] = {"yes": "set", "no": "spawn"}
        write_old = assign("old", "stale", next="spawn")
        own_worker = node(
            "spawn",
            "flow.call",
            {"mode": "start", "workflow": "worker", "inputs": {}},
            next="finish",
        )
        output = finish(ticket=operation("coalesce", path("vars", "old"), path("calls", "spawn")))
        self.assertFalse(accepted([branch, write_old, own_worker, output]))

    def test_no_reuse_of_nested_location_or_receipt_from_a_prior_run(self):
        for value in (
            {"kind": "location", "token": "location-demo"},
            {"locationToken": "location-demo"},
            {"segmentId": "segment-demo", "state": "sent", "cleanup": "succeeded"},
        ):
            with self.subTest(value=value):
                _, problems = self.inspect([finish()], inputs={"data": [value]})
                self.assertEqual(problems[0]["fieldPath"], "/inputs/data")
                self.assertNotIn("demo", str(problems))
        self.assertEqual(self.inspect([finish()], local={"x": {"state": "sent"}}), ({}, []))

    def test_reachability_is_iterative_and_honors_cancellation(self):
        chain = [
            node(f"n{i}", "time.wait", {"durationMs": 0}, next=f"n{i + 1}") for i in range(999)
        ]
        chain.append(node("n999", "time.wait", {"durationMs": 0}))
        self.assertEqual(len(reachable({"nodes": chain}, "n0", checkpoint=lambda: None)), 1000)

        def stop():
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            start_requirements({"nodes": chain}, "n0", {}, {}, {}, checkpoint=stop)
