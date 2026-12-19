from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from unittest.mock import Mock, patch

from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import loads
from tests.engine import test_effect_agent as effects
from tests.engine import test_run_emergency_monitor as emergency
from tests.engine import test_runtime as runtime
from tests.engine.test_runs import definition
from tests.engine.test_runtime import flow, node, path
from tests.engine.test_service import ROOT, EngineCase
from tests.engine.test_settings import batch, change, reset

RIGHTS = {
    "workflow.read",
    "workflow.write",
    "run.execute",
    "run.read",
    "run.control",
    "desktop.input",
}
WINDOW_ACTIONS = {
    "keyboard.text",
    "keyboard.chord",
    "keyboard.down",
    "keyboard.up",
    "pointer.button",
    "pointer.delta",
    "pointer.scroll",
    "pointer.click",
    "pointer.move",
    "pointer.drag",
}
# Four Unicode scalars, including an astral character and a combining mark.
TEXT = "织🧵e\u0301"


def text_flow(identity="write", *, interval=0):
    write = node(
        "type",
        "keyboard.text",
        {"target": "editor", "text": path("inputs", "message"), "intervalMs": interval},
        next="done",
    )
    write["store"] = "delivery"
    done = node("done", "flow.return", {"values": {"receipt": path("vars", "delivery")}})
    return flow(
        identity,
        [write, done],
        parameters={"message": {"type": "string", "required": True, "sensitive": False}},
        targets={"editor": {"kind": "window", "required": True}},
    )


def launch(value, version, token, text=TEXT):
    return {
        "workflowId": value["id"],
        "revision": version,
        "targets": {"editor": token},
        "inputs": {"message": text},
        "detached": False,
    }


class SyntheticAgent(emergency._Agent):
    """Exercise the normal AgentProcess transport guards with controlled replies."""

    def __init__(self, engine, clock):
        super().__init__(engine.runs.emergency)
        self.workspace_id = engine.workspace.id
        self.close = Mock()
        self.acquire.side_effect = self.grant
        self.release.side_effect = self.finish
        self.issued = {
            "targetToken": "synthetic-target",
            "kind": "window",
            "displayName": "测试编辑器",
            "expiresAt": datetime.fromtimestamp(clock() + 20, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        self.bind = Mock(return_value=self.issued)
        self.send = Mock(side_effect=self.sent)
        self.query = Mock(side_effect=self.sent)

    def grant(self, params):
        result = self._grant(params)
        self.lease_status.return_value = {
            **emergency.RELEASED,
            "generation": result["generation"],
            "state": "active",
            "reason": None,
            "cleanup": "notRequired",
        }
        return result

    def finish(self, params):
        self.lease_status.return_value = {
            **emergency.RELEASED,
            "reason": params["reason"],
            "cleanup": "notRequired",
        }
        return {"generation": 12, "cleanup": "notRequired"}

    def sent(self, params):
        return {
            "segmentId": params["segmentId"],
            "agentEpoch": self.epoch,
            "state": "sent",
            "cleanup": "notRequired",
        }

    def _exchange_frame(self, key, outgoing, *, guarded_write, **options):
        method = outgoing["method"]
        handler = {
            "target.bind": self.bind,
            "segment.submit": self.send,
            "segment.status": self.query,
        }.get(method)
        if handler is None:
            return super()._exchange_frame(key, outgoing, guarded_write=guarded_write, **options)
        if method == "segment.submit":
            guarded_write.before_write()
            guarded_write.submitted = True
        reply = {"protocolVersion": "1.0", "kind": "response", "replyTo": key}
        try:
            value = handler(outgoing["params"])
        except DeskWeaveError as error:
            return {**reply, "ok": False, "error": error.as_dict()}
        return {**reply, "ok": True, "result": value}


class TextRunTests(EngineCase):
    save_flow = runtime.RuntimeTests.save_flow
    child = runtime.RuntimeTests.child
    assert_effects = effects.EffectAgentTests.assert_effects

    def make_engine(self):
        return Engine(self.workspace, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session("runner", RIGHTS, local=True)
        self.agent = self.engine._desktop_agent = SyntheticAgent(self.engine, self.engine.clock)
        self.grant = {"selectionGrant": "synthetic-selection"}

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def select(self):
        return self.success("target.select", self.grant)["targetToken"]

    def params(self, value=None, *, text=TEXT):
        value = value or text_flow()
        return launch(value, self.save(value)["revision"], self.select(), text)

    def denied(self, method, params, code, **options):
        reply = self.request(method, params, **options)
        self.assertFalse(reply["ok"], reply)
        self.assertEqual(reply["error"]["code"], code)
        return reply["error"]

    def no_run(self):
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM run").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM effect_intent").fetchone()[0], 0)
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def terminal(self, run, expected="succeeded"):
        limit = time.monotonic() + 8
        while (state := self.engine.runs.lifecycle.read(run)["state"]) != expected:
            self.assertNotIn(state, {"succeeded", "cancelled", "interrupted", "failed"})
            self.assertLess(time.monotonic(), limit, state)
            time.sleep(0.01)
        snapshot = self.success("run.snapshot", {"runId": run})
        self.assertEqual(snapshot["state"], expected)
        return snapshot

    def actions(self, session=None):
        return self.success("system.capabilities", {}, session=session)["actions"]

    def result(self, run):
        return self.engine.runs.runtime.result(run, access=self.engine.run_access(self.editor))

    def test_target_select_requires_a_local_picker_and_bound_agent(self):
        remote = self.engine.open_session("runner", RIGHTS)
        self.denied("target.select", self.grant, "ACCESS_DENIED", session=remote)
        self.denied("target.select", {"windowTitle": "测试编辑器"}, "INVALID_ARGUMENT")
        self.agent.bind.assert_not_called()
        self.assertFalse(WINDOW_ACTIONS.intersection(self.actions()))
        self.assertEqual(self.success("target.select", self.grant), self.agent.issued)
        self.agent.bind.assert_called_once_with(self.grant)
        self.assertEqual(WINDOW_ACTIONS.intersection(self.actions()), WINDOW_ACTIONS)
        self.assertFalse(WINDOW_ACTIONS.intersection(self.actions(remote)))
        self.no_run()

    def test_selected_display_replay_uses_the_original_snapshot_and_current_negotiation(self):
        layout = loads((ROOT / "examples/platform/macos-topology.json").read_bytes())
        selected = {**layout, "coverage": "selected", "displays": layout["displays"][1:]}
        self.agent.issued.update(kind="display", topology=selected)
        self.denied("target.select", self.grant, "SCHEMA_UNSUPPORTED", request_id="legacy")
        self.assert_refusal("legacy", "SCHEMA_UNSUPPORTED")
        viewer = self.engine.open_session(
            "runner", set(), local=True, capabilities={"display-coordinates-v1"}
        )
        first = self.success("target.select", self.grant, session=viewer, request_id="left")
        first["topology"]["displays"][0]["pixelToNative"][4] = 0
        self.agent.issued["topology"] = layout
        self.denied("target.select", self.grant, "SCHEMA_UNSUPPORTED", request_id="left")
        query = {"requestId": "left"}
        self.denied("request.status", query, "SCHEMA_UNSUPPORTED")
        status = self.success("request.status", query, session=viewer)
        self.assertEqual(status["result"]["topology"]["displays"][0]["pixelToNative"][4], -1920)
        status["result"]["topology"]["displays"].clear()
        again = self.success("target.select", self.grant, session=viewer, request_id="left")
        self.assertEqual([d["displayId"] for d in again["topology"]["displays"]], ["left"])
        self.assertEqual(self.agent.bind.call_count, 2)
        with self.workspace.transaction() as db:
            row = db.execute(
                "SELECT result FROM command_receipt WHERE request_id='left'"
            ).fetchone()
            self.assertEqual(loads(row["result"]), {"accepted": True})

    def test_selection_scope_cannot_expand_to_other_displays(self):
        layout = loads((ROOT / "examples/platform/macos-topology.json").read_bytes())
        self.editor = self.engine.open_session(
            "runner", RIGHTS, local=True, capabilities={"display-coordinates-v1"}
        )
        for kind, coverage, count in (
            ("display", "selected", 2),
            ("display", "all", 1),
            ("desktop", "selected", 1),
        ):
            with self.subTest(kind=kind, coverage=coverage):
                topology = {**layout, "coverage": coverage, "displays": layout["displays"][:count]}
                self.agent.issued.update(kind=kind, topology=topology)
                key = f"{kind}-{coverage}"
                self.denied("target.select", self.grant, "RESOURCE_DENIED", request_id=key)
                self.assert_refusal(key, "RESOURCE_DENIED")
        self.no_run()

    def test_reconnecting_viewer_loses_authorization_during_the_final_agent_probe(self):
        layout = loads((ROOT / "examples/platform/macos-topology.json").read_bytes())
        self.agent.issued.update(kind="desktop", topology=layout)
        negotiated = {"display-coordinates-v1"}
        viewer = self.engine.open_session("viewer", set(), local=True, capabilities=negotiated)
        self.success("target.select", self.grant, session=viewer, request_id="screens")
        self.engine.close_session(viewer.id)
        revoked = threading.Event()

        def revalidate():
            if revoked.is_set():
                raise DeskWeaveError("ACCESS_DENIED", "本地授权已撤销。")

        viewer = self.engine.open_session(
            "viewer", set(), local=True, capabilities=negotiated, revalidate=revalidate
        )

        def probe(_agent):
            revoked.set()
            return True

        with patch.object(SyntheticAgent, "running", property(probe)):
            self.denied("request.status", {"requestId": "screens"}, "ACCESS_DENIED", session=viewer)
        self.assertTrue(revoked.is_set())
        self.agent.bind.assert_called_once()

    def test_physical_desktop_selection_cannot_enable_or_lease_window_input(self):
        physical = loads((ROOT / "examples/platform/physical-v11.json").read_bytes())
        self.agent.issued.update(kind="desktop", topology=physical["source"]["topology"])
        result = self.success("target.select", self.grant)
        self.assertEqual(result, self.agent.issued)
        self.assertFalse(WINDOW_ACTIONS.intersection(self.actions()))
        token = result["targetToken"]
        operation = node("input", "keyboard.text", {"target": "main", "text": "a", "intervalMs": 0})
        self.denied(
            "input.submit",
            {"intentId": "type", "targetToken": token, "operation": operation},
            "RESOURCE_DENIED",
        )
        value = text_flow()
        value["targets"]["editor"]["kind"] = "desktop"
        params = launch(value, self.save(value)["revision"], token)
        for method in ("run.prepare", "run.start"):
            self.denied(method, params, "METHOD_UNAVAILABLE")
        self.no_run()

    def test_outer_rollback_cannot_leave_a_usable_selection_or_redeem_a_grant(self):
        with self.assertRaisesRegex(RuntimeError, "rollback"), self.workspace.transaction():
            self.denied("target.select", self.grant, "RESOURCE_DENIED", request_id="select")
            raise RuntimeError("rollback")
        with self.workspace.budget(None):
            self.denied("target.select", self.grant, "RESOURCE_DENIED", request_id="select")
        self.agent.bind.assert_not_called()
        status = self.success("request.status", {"requestId": "select"})
        self.assertEqual(status["state"], "notReceived")
        self.assertNotIn("keyboard.text", self.actions())
        self.assertEqual(
            self.success("target.select", self.grant, request_id="select"), self.agent.issued
        )
        self.agent.bind.assert_called_once()

    def assert_refusal(self, key, code):
        calls = self.agent.bind.call_count
        refusal = self.success("request.status", {"requestId": key})
        self.assertEqual(refusal["state"], "finished")
        self.assertEqual(refusal["result"], {"accepted": False, "code": code, "retry": "never"})
        self.denied("target.select", self.grant, code, request_id=key)
        self.assertEqual(self.agent.bind.call_count, calls)

    def test_known_local_refusals_survive_replay_without_rerunning_the_picker(self):
        self.agent.running = False
        self.denied("target.select", self.grant, "SESSION_UNAVAILABLE", request_id="stopped")
        self.agent.bind.assert_not_called()
        self.agent.running = True
        self.assert_refusal("stopped", "SESSION_UNAVAILABLE")
        for key, reply, code in (
            ("region", {"kind": "region"}, "METHOD_UNAVAILABLE"),
            ("display", {"kind": "display"}, "METHOD_UNAVAILABLE"),
            ("due", {"expiresAt": "2020-01-01T00:00:00Z"}, "TARGET_LOST"),
        ):
            with self.subTest(key=key):
                self.agent.bind.return_value = {**self.agent.issued, **reply}
                self.denied("target.select", self.grant, code, request_id=key)
                self.assert_refusal(key, code)
        self.assertNotIn("keyboard.text", self.actions())
        self.agent.bind.return_value = self.agent.issued
        self.select()
        self.denied("target.select", self.grant, "RESOURCE_DENIED", request_id="duplicate")
        self.assert_refusal("duplicate", "RESOURCE_DENIED")
        self.assertIn("keyboard.text", self.actions())

    def test_incomplete_binding_replies_are_not_verified_refusals(self):
        from deskweave.transport.native import NativeChannel

        def receive(channel, prefix, *args, **kwargs):
            return NativeChannel._exact(channel, 4 if prefix else 12, None, prefix=prefix)

        for key, first, prefix in (
            ("closed", b"", True),
            ("short-header", b"\x12\x00", True),
            ("short-body", b'{"kind"', False),
        ):
            with self.subTest(key=key):
                channel = Mock()
                channel._raw.read.side_effect = [first, b""]

                with patch.object(
                    self.agent, "_exchange_frame", side_effect=partial(receive, channel, prefix)
                ) as exchange:
                    self.denied("target.select", self.grant, "SESSION_UNAVAILABLE", request_id=key)
                    self.denied("target.select", self.grant, "EFFECT_UNCERTAIN", request_id=key)
                exchange.assert_called_once()
                status = self.success("request.status", {"requestId": key})
                self.assertEqual((status["state"], status["result"]), ("uncertain", None))
        self.assertNotIn("keyboard.text", self.actions())

    def test_error_code_alone_cannot_confirm_a_target_refusal(self):
        invalid = DeskWeaveError("INVALID_ARGUMENT", "synthetic diagnostic")
        with patch.object(self.agent, "_exchange_frame", side_effect=invalid) as exchange:
            self.denied("target.select", self.grant, invalid.code, request_id="incomplete")
            self.denied("target.select", self.grant, "EFFECT_UNCERTAIN", request_id="incomplete")
        exchange.assert_called_once()
        status = self.success("request.status", {"requestId": "incomplete"})
        self.assertEqual((status["state"], status["result"]), ("uncertain", None))
        self.agent.bind.side_effect = invalid
        self.denied("target.select", self.grant, invalid.code, request_id="refused")
        self.assert_refusal("refused", invalid.code)
        self.agent.bind.assert_called_once()

    def test_invalid_retry_field_cannot_break_the_selection_response(self):
        for index, retry in enumerate(([], {}, None, "unknown")):
            with self.subTest(retry=retry), patch.object(self.agent, "_abort") as abort:
                key = f"bad-retry-{index}"
                self.agent.bind.side_effect = DeskWeaveError(
                    "RESOURCE_DENIED", "invalid", retry=retry
                )
                self.denied("target.select", self.grant, "AUTHENTICATION_FAILED", request_id=key)
                abort.assert_called_once()
                self.denied("target.select", self.grant, "EFFECT_UNCERTAIN", request_id=key)
                status = self.success("request.status", {"requestId": key})
                self.assertEqual((status["state"], status["result"]), ("uncertain", None))
                self.assertEqual(self.agent.bind.call_count, index + 1)

    def test_unconfirmed_selection_stays_pending_without_a_second_exchange(self):
        self.agent.bind.side_effect = DeskWeaveError("TRANSPORT_CLOSED", "lost")
        self.denied("target.select", self.grant, "SESSION_UNAVAILABLE", request_id="lost")
        self.agent.bind.side_effect = None
        self.denied("target.select", self.grant, "EFFECT_UNCERTAIN", request_id="lost")
        status = self.success("request.status", {"requestId": "lost"})
        self.assertEqual((status["state"], status["result"]), ("uncertain", None))
        self.agent.bind.assert_called_once()
        self.assertNotIn("keyboard.text", self.actions())

    def test_agent_stop_during_render_blocks_publication(self):
        render = self.engine._response

        def stop(*args, **kw):
            reply = render(*args, **kw)
            self.agent.running = False
            return reply

        with patch.object(self.engine, "_response", stop):
            self.denied("target.select", self.grant, "SESSION_UNAVAILABLE", request_id="render")
        self.agent.running = True
        self.assert_refusal("render", "SESSION_UNAVAILABLE")
        self.agent.bind.assert_called_once()
        self.assertNotIn("keyboard.text", self.actions())

    def test_selection_rechecks_agent_and_authority_while_waiting_for_commit(self):
        for case in ("stopped", "expired", "deadline", "unchanged"):
            with self.subTest(case=case):
                self.check_selection_commit(case)

    def check_selection_commit(self, case):
        connection = self.workspace._connection
        token = self.agent.issued["targetToken"]
        elapsed = [time.monotonic()]
        self.engine.monotonic = lambda: elapsed[0]
        self.agent.running = True
        self.agent.issued["expiresAt"] = datetime.fromtimestamp(self.now[0] + 20, UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        commits = []

        # A second reader lets the receipt update run but prevents COMMIT.
        # The first retry must account for a changed grant or elapsed budget.
        with closing(sqlite3.connect(self.directory / "data/workspace.db")) as reader:

            def observe(sql):
                if sql == "COMMIT":
                    commits.append(sql)
                    if len(commits) > 1:
                        reader.rollback()
                    elif case == "stopped":
                        self.agent.running = False
                    elif case == "expired":
                        self.now[0] += 21
                    elif case == "deadline":
                        elapsed[0] += 3

            def bind(_params):
                reader.execute("BEGIN")
                reader.execute("SELECT count(*) FROM command_receipt").fetchone()
                connection.set_trace_callback(observe)
                return self.agent.issued

            self.agent.bind.reset_mock()
            self.agent.bind.side_effect = bind
            try:
                reply = self.request("target.select", self.grant, request_id=case, deadline_ms=2000)
            finally:
                connection.set_trace_callback(None)
                self.agent.bind.side_effect = None
        self.assertTrue(commits)
        self.agent.bind.assert_called_once()
        if case == "unchanged":
            self.assertGreaterEqual(len(commits), 2)
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(reply["result"]["targetToken"], token)
            self.assertEqual(
                self.success("request.status", {"requestId": case})["result"], reply["result"]
            )
        else:
            code = {
                "stopped": "SESSION_UNAVAILABLE",
                "expired": "TARGET_LOST",
                "deadline": "DEADLINE_EXCEEDED",
            }[case]
            self.assertFalse(reply["ok"], reply)
            self.assertEqual(reply["error"]["code"], code)
            self.assertFalse(self.engine.targets._items)
            if case == "deadline":
                self.assertEqual(
                    self.success("request.status", {"requestId": case})["state"], "uncertain"
                )
                self.denied("target.select", self.grant, "EFFECT_UNCERTAIN", request_id=case)
            else:
                self.assert_refusal(case, code)
            self.agent.bind.assert_called_once()

    def test_delivery_losing_the_agent_after_commit_cannot_return_a_live_target(self):
        settle = self.engine.targets._settle

        def stop_after_commit(*args, **options):
            settle(*args, **options)
            self.agent.running = False

        with patch.object(self.engine.targets, "_settle", stop_after_commit):
            self.denied("target.select", self.grant, "TARGET_LOST", request_id="commit")
        self.agent.running = True
        self.denied("request.status", {"requestId": "commit"}, "TARGET_LOST")
        self.denied("target.select", self.grant, "TARGET_LOST", request_id="commit")
        self.agent.bind.assert_called_once()
        self.assertNotIn("keyboard.text", self.actions())

    def test_delivery_timeout_keeps_the_committed_selection_available_by_its_original_key(self):
        elapsed = [0.0]
        self.engine.monotonic = lambda: elapsed[0]
        settle = self.engine.targets._settle

        def after(*args, **kwargs):
            settle(*args, **kwargs)
            elapsed[0] += 3

        with patch.object(self.engine.targets, "_settle", after):
            self.denied(
                "target.select",
                self.grant,
                "DEADLINE_EXCEEDED",
                request_id="late",
                deadline_ms=2000,
            )
        self.assertEqual(
            self.success("request.status", {"requestId": "late"})["result"], self.agent.issued
        )
        self.assertEqual(
            self.success("target.select", self.grant, request_id="late"), self.agent.issued
        )
        self.agent.bind.assert_called_once()

    def test_only_pinned_windows_constrain_the_original_authorization_lifetime(self):
        elapsed = [0.0]
        self.engine.monotonic = lambda: elapsed[0]
        registry = self.engine.targets
        targets = registry.authorizer(self.editor)
        self.assertEqual(targets.remaining(), float("inf"))

        def choose(name, seconds):
            self.agent.bind.return_value = {
                **self.agent.issued,
                "targetToken": "window-" + name,
                "expiresAt": datetime.fromtimestamp(self.now[0] + seconds, UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
            return self.success("target.select", {"selectionGrant": "pick-" + name})["targetToken"]

        choose("unrelated", 1)
        first = choose("first", 20)
        second = choose("second", 9)
        self.assertEqual(targets("a", registry.reference(first), "window"), first)
        self.assertEqual(targets("b", registry.reference(second), "window"), second)
        self.now[0] += 2
        elapsed[0] = 3.5
        self.assertEqual(targets.remaining(), 5.5)
        self.now[0] += 7
        self.assertEqual(targets.remaining(), 0)
        self.now[0] -= 9
        self.assertEqual(targets.remaining(), 0)
        self.assertEqual(choose("second", 30), second)
        with self.assertRaises(DeskWeaveError) as stale:
            targets.remaining()
        self.assertEqual(stale.exception.code, "TARGET_LOST")

    def test_replays_and_capabilities_check_the_window_after_response_encoding(self):
        render = self.engine._response
        for method in ("target.select", "request.status", "system.capabilities"):
            for stage in ("expired", "stopped", "switched", "live"):
                with self.subTest(method=method, stage=stage):
                    self.check_replay_delivery(method, stage, render)

    def check_replay_delivery(self, method, stage, render):
        key = method + "-" + stage
        self.agent.running = True
        self.agent.session = "original-" + key
        self.agent.bind.return_value = {
            **self.agent.issued,
            "targetToken": "window-" + key,
            "expiresAt": datetime.fromtimestamp(self.now[0] + 20, UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        }
        result = self.success("target.select", self.grant, request_id=key)
        binds = self.agent.bind.call_count
        changes = []

        def change(*args, **kw):
            reply = render(*args, **kw)
            if args[1] == method and not changes:
                changes.append(stage)
                if stage == "stopped":
                    self.agent.running = False
                elif stage == "expired":
                    self.now[0] += 20
                elif stage == "switched":
                    self.agent.session = "new-" + key
            return reply

        with patch.object(self.engine, "_response", change):
            if method == "system.capabilities":
                self.assertEqual(
                    WINDOW_ACTIONS.intersection(self.actions()),
                    WINDOW_ACTIONS if stage == "live" else set(),
                )
            else:
                params = self.grant if method == "target.select" else {"requestId": key}
                if stage == "live":
                    reply = self.success(method, params, request_id=key)
                    self.assertEqual(
                        reply if method == "target.select" else reply["result"], result
                    )
                else:
                    self.denied(method, params, "TARGET_LOST", request_id=key)
        self.assertEqual(changes, [stage])
        self.assertEqual(self.agent.bind.call_count, binds)

    def test_repeated_selection_cannot_outlive_its_transaction(self):
        self.success("target.select", self.grant, request_id="blocked")
        with closing(sqlite3.connect(self.directory / "data/workspace.db")) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM command_receipt").fetchone()
            commits = []

            def observe(sql):
                if sql == "COMMIT":
                    commits.append(sql)
                    if len(commits) == 1:
                        self.now[0] += 21
                    else:
                        reader.rollback()

            self.workspace._connection.set_trace_callback(observe)
            try:
                self.denied("target.select", self.grant, "TARGET_LOST", request_id="blocked")
            finally:
                self.workspace._connection.set_trace_callback(None)
        self.assertGreaterEqual(len(commits), 2)
        self.agent.bind.assert_called_once()
        self.no_run()

    def test_admission_rechecks_the_original_window_and_plan_during_commit_waits(self):
        for text in (True, False):
            for planned in (True, False):
                for stage in ("expired", "stopped", "switched", "plan"):
                    if stage == "plan" and not planned:
                        continue
                    with self.subTest(text=text, planned=planned, stage=stage):
                        self.check_admission(text, planned, stage)
        self.no_run()
        key = self.check_admission(True, True, "live")
        self.terminal(key)
        self.agent.send.assert_called_once()

    def check_admission(self, text, planned, stage):
        key = ("text" if text else "logic") + ("-plan" if planned else "") + "-" + stage
        self.agent.running = True
        self.agent.session = "session-" + key
        self.agent.bind.return_value = {
            **self.agent.issued,
            "targetToken": "bound-" + key,
            "expiresAt": datetime.fromtimestamp(
                self.now[0] + (90 if stage == "plan" else 20), UTC
            ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if text:
            params = self.params(text_flow(key))
        else:
            value = definition(key)
            value["targets"] = {"main": {"kind": "window", "required": True}}
            params = {
                "workflowId": key,
                "revision": self.save(value)["revision"],
                "inputs": {},
                "targets": {"main": self.select()},
                "detached": False,
            }
        if planned:
            params["planId"] = self.success("run.prepare", params)["planId"]

        commits = []
        with closing(sqlite3.connect(self.directory / "data/workspace.db")) as reader:

            def observe(sql):
                if sql.startswith("INSERT INTO run("):
                    reader.execute("BEGIN")
                    reader.execute("SELECT count(*) FROM command_receipt").fetchone()
                if sql == "COMMIT" and reader.in_transaction:
                    commits.append(sql)
                    if len(commits) > 1:
                        reader.rollback()
                    elif stage == "expired":
                        self.now[0] += 20
                    elif stage == "plan":
                        self.now[0] += 61
                    elif stage == "switched":
                        self.agent.session = "changed-" + key
                    elif stage == "stopped":
                        self.agent.running = False

            self.workspace._connection.set_trace_callback(observe)
            try:
                reply = self.request("run.start", params, request_id=key)
            finally:
                self.workspace._connection.set_trace_callback(None)
        self.assertTrue(commits)
        if stage == "live":
            self.assertTrue(reply["ok"], reply)
            self.assertGreaterEqual(len(commits), 2)
            return reply["result"]["runId"]
        self.assertFalse(reply["ok"], reply)
        code = {"stopped": "SESSION_UNAVAILABLE", "plan": "RUN_PLAN_EXPIRED"}.get(
            stage, "RUN_PLAN_STALE" if planned else "TARGET_LOST"
        )
        self.assertEqual(reply["error"]["code"], code)
        self.assertEqual(self.success("request.status", {"requestId": key})["state"], "notReceived")
        self.engine.close_session(self.editor.id)
        self.editor = self.engine.open_session("runner", RIGHTS, local=True)

    def test_lease_rebuild_cannot_extend_the_original_window_grant(self):
        # Advance both target clocks together, independent of time spent setting up the run.
        wall, mono = self.now[0], time.monotonic()
        self.engine.monotonic = lambda: mono + (self.now[0] - wall)
        params = self.params()
        exchange = self.agent._exchange_frame
        attempts = []

        def expire(key, request, **options):
            if request["method"] != "lease.acquire":
                return exchange(key, request, **options)
            guard = options["guarded_write"]
            attempts.append(guard)
            self.now[0] += 1
            try:
                return exchange(key, request, **options)
            finally:
                # Expire the target after the stale first frame has been refused.
                self.now[0] += 20

        with patch.object(self.agent, "_exchange_frame", expire):
            run = self.success("run.start", params)["runId"]
            self.terminal(run, "failed")
        self.assertEqual(self.result(run)["error"]["code"], "TARGET_LOST")
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0].refused)
        self.assertFalse(attempts[0].submitted)
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_verified_lease_refusal_does_not_rebuild_or_send_input(self):
        self.agent.acquire.side_effect = DeskWeaveError("RESOURCE_DENIED", "目标不可用。")
        run = self.success("run.start", self.params())["runId"]
        self.terminal(run, "failed")
        self.assertEqual(self.result(run)["error"]["code"], "RESOURCE_DENIED")
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_not_called()

    def test_final_scheduler_lock_wait_revalidates_the_original_window_before_writing(self):
        params = self.params()
        runtime = self.engine.runs.runtime
        condition = runtime._condition
        acquire = condition.acquire
        check = runtime.text_inputs.check_submission
        locked = threading.Event()
        attempted = threading.Event()
        holders = []

        def block():
            with condition:
                locked.set()
                self.assertTrue(attempted.wait(5))
                self.now[0] += 21

        def contend(*args):
            check(*args)
            if not holders:
                holders.append(pool.submit(block))
                self.assertTrue(locked.wait(5))

        def observe(*args, **kwargs):
            acquired = acquire(*args, **kwargs)
            if locked.is_set() and not acquired:
                attempted.set()
            return acquired

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch.object(runtime.text_inputs, "check_submission", contend),
            patch.object(condition, "acquire", observe),
        ):
            run = self.success("run.start", params)["runId"]
            self.terminal(run, "failed")
            self.assertEqual(len(holders), 1)
            holders[0].result(timeout=5)
        self.agent.send.assert_not_called()
        with self.workspace.transaction() as db:
            self.assertEqual(
                db.execute("SELECT state FROM effect_intent").fetchone()[0], "not_sent"
            )

    def test_small_reply_frame_records_refusal_instead_of_pending_selection(self):
        self.agent.bind.return_value = {**self.agent.issued, "displayName": "🧵" * 256}
        limited = partial(self.engine.dispatch, max_frame_bytes=1024)
        with patch.object(self.engine, "dispatch", limited):
            self.denied("target.select", self.grant, "LIMIT_EXCEEDED", request_id="small")
        self.assert_refusal("small", "LIMIT_EXCEEDED")
        self.agent.bind.assert_called_once()
        self.assertNotIn("keyboard.text", self.actions())

    def test_logical_flow_also_checks_pinned_window_when_preparing_and_starting(self):
        doc = definition()
        doc["targets"] = {"main": {"kind": "window", "required": True}}
        params = {
            "workflowId": doc["id"],
            "revision": self.save(doc)["revision"],
            "targets": {"main": self.select()},
            "inputs": {},
            "detached": False,
        }
        plan = self.success("run.prepare", params)
        self.assertTrue(plan["valid"])
        self.agent.running = False
        for method in ("run.prepare", "run.start"):
            self.denied(method, params, "SESSION_UNAVAILABLE")
        self.agent.running = True
        self.now[0] += 20
        self.agent.bind.return_value = {**self.agent.issued, "expiresAt": "2099-01-01T00:00:00Z"}
        self.assertEqual(self.select(), params["targets"]["main"])
        self.denied("run.start", {**params, "planId": plan["planId"]}, "RUN_PLAN_STALE")
        self.no_run()
        run = self.success("run.start", params)["runId"]
        self.terminal(run)
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_request_id_cannot_persist_an_actual_selection_token(self):
        params = self.params()
        token = params["targets"]["editor"]
        for request in (token, "run-" + token, self.editor.id):
            with self.subTest(request=request):
                self.denied("run.start", params, "INVALID_ARGUMENT", request_id=request)
                status = self.success("request.status", {"requestId": request})
                self.assertEqual(status["state"], "notReceived")
        self.no_run()

    def test_expired_selection_does_not_become_available_again_after_clock_rollback(self):
        self.select()
        self.now[0] += 20
        self.assertNotIn("keyboard.text", self.actions())
        self.now[0] -= 20
        self.assertNotIn("keyboard.text", self.actions())
        self.no_run()

    def test_stopped_agent_disables_preparation_and_unplanned_start(self):
        params = self.params()
        self.agent.running = False
        self.assertNotIn("keyboard.text", self.actions())
        for method in ("run.prepare", "run.start"):
            self.denied(method, params, "SESSION_UNAVAILABLE")
        self.no_run()

    def test_unavailable_agent_and_refused_binding_do_not_publish_a_target(self):
        self.engine._desktop_agent = None
        self.denied("target.select", self.grant, "SESSION_UNAVAILABLE")
        self.engine._desktop_agent = self.agent
        self.agent.bind.side_effect = DeskWeaveError(
            "RESOURCE_DENIED",
            "synthetic-window",
            details={"selectionGrant": self.grant["selectionGrant"]},
        )
        error = self.denied("target.select", self.grant, "RESOURCE_DENIED")
        self.assertNotIn("synthetic-window", str(error))
        self.assertNotIn(self.grant["selectionGrant"], str(error))
        self.assertNotIn("keyboard.text", self.actions())
        self.no_run()

    def test_revoke_during_selection_drops_the_late_reply_and_releases_the_workspace(self):
        entered, release = threading.Event(), threading.Event()

        def stalled(_params):
            entered.set()
            self.assertTrue(release.wait(10))
            return self.agent.issued

        self.agent.bind.side_effect = stalled
        with ThreadPoolExecutor(2) as pool:
            selecting = pool.submit(self.request, "target.select", self.grant)
            try:
                self.assertTrue(entered.wait(5))
                pool.submit(self.engine.revoke_client, "runner").result(timeout=4)
            finally:
                release.set()
            reply = selecting.result(timeout=4)
        self.assertEqual(reply["error"]["code"], "ACCESS_DENIED")
        fresh = self.engine.open_session("runner", RIGHTS, local=True)
        self.assertNotIn("keyboard.text", self.actions(fresh))
        self.no_run()

    def test_prepare_reports_missing_slot_and_never_acquires_a_lease(self):
        params = self.params()
        missing = {**params, "targets": {}}
        plan = self.success("run.prepare", missing)
        self.assertFalse(plan["valid"])
        self.assertEqual(plan["diagnosticCount"], 1)
        requirements = self.success(
            "query.read",
            {"kind": "runRequirements", "collectionId": plan["requirementsQuery"]["collectionId"]},
        )
        self.assertCountEqual(
            [entry["value"] for entry in requirements["items"]],
            [
                {"name": "message", "kind": "input", "satisfied": True},
                {"name": "editor", "kind": "target", "satisfied": False},
            ],
        )
        error = self.denied("run.start", missing, "INVALID_ARGUMENT")
        self.assertEqual(error["details"]["fieldPath"], "/targets/editor")
        unknown = {**params, "targets": {"editor": "other-target"}}
        for method in ("run.prepare", "run.start"):
            self.denied(method, unknown, "RESOURCE_DENIED")
        plan = self.success("run.prepare", params)
        self.assertTrue(plan["valid"])
        self.denied(
            "run.start",
            {**params, "planId": plan["planId"], "inputs": {"message": "changed"}},
            "RUN_PLAN_STALE",
        )
        self.no_run()

    def test_binding_requires_run_permissions_and_matching_local_owner(self):
        params = self.params()
        for permission in ("workflow.read", "run.execute", "desktop.input"):
            with self.subTest(permission=permission):
                session = self.engine.open_session("runner", RIGHTS - {permission}, local=True)
                for method in ("run.prepare", "run.start"):
                    self.denied(method, params, "ACCESS_DENIED", session=session)
                if permission == "desktop.input":
                    self.assertFalse(WINDOW_ACTIONS.intersection(self.actions(session)))

        restricted = self.engine.open_session("runner", RIGHTS, local=True, workflow_ids={"other"})
        for method in ("run.prepare", "run.start"):
            self.denied(method, params, "ACCESS_DENIED", session=restricted)
        for session in (
            self.engine.open_session("runner", RIGHTS),
            self.engine.open_session("different", RIGHTS, local=True),
            self.engine.open_session("runner", RIGHTS, local=True, authorization_version=2),
        ):
            self.assertNotIn("keyboard.text", self.actions(session))
            for method in ("run.prepare", "run.start"):
                self.denied(method, params, "RESOURCE_DENIED", session=session)
        self.no_run()

    def test_same_local_client_can_reconnect_but_a_new_agent_session_cannot_inherit(self):
        params = self.params()
        self.engine.close_session(self.editor.id)
        self.editor = self.engine.open_session("runner", RIGHTS, local=True)
        plan = self.success("run.prepare", params)
        self.assertTrue(plan["valid"])
        self.agent.session = "new-agent-session"
        self.assertNotIn("keyboard.text", self.actions())
        self.denied("run.start", {**params, "planId": plan["planId"]}, "RUN_PLAN_STALE")
        self.denied("run.start", params, "TARGET_LOST")
        self.no_run()

    def test_rebinding_an_expired_token_does_not_revive_a_prepared_plan(self):
        params = self.params()
        plan = self.success("run.prepare", params)
        self.now[0] += 20
        self.denied("run.prepare", params, "TARGET_LOST")
        self.denied("run.start", params, "TARGET_LOST")
        self.agent.bind.return_value = {**self.agent.issued, "expiresAt": "2099-01-01T00:00:00Z"}
        self.assertEqual(self.select(), params["targets"]["editor"])
        self.denied("run.start", {**params, "planId": plan["planId"]}, "RUN_PLAN_STALE")
        self.assertTrue(self.success("run.prepare", params)["valid"])
        self.no_run()

    def test_window_binding_cannot_fill_a_display_slot(self):
        value = text_flow()
        value["targets"]["editor"]["kind"] = "display"
        params = self.params(value)
        for method in ("run.prepare", "run.start"):
            self.denied(method, params, "RESOURCE_DENIED")
        self.no_run()

    def pointer_child(self, token, identity, action, params):
        targets = {"editor": {"kind": "window", "required": True}}
        child = flow(
            identity,
            [node("input", action, {"target": "editor", **params})],
            targets=targets,
            variables={"point": {"kind": "point", "space": "desktopPhysical", "x": -1, "y": 0}},
        )
        call = {"workflow": "child", "inputs": {}, "mode": "wait"}
        parent = flow(
            "parent-" + identity,
            [node("call", "flow.call", call)],
            resources={"child": {"kind": "workflow"}},
            targets=targets,
        )
        revision = self.save_flow(parent, {"child": self.child(child)})
        return {**launch(parent, revision, token), "inputs": {}}

    def test_prepare_and_start_reject_literal_locations_in_child_workflows(self):
        token = self.select()
        location = {"kind": "location", "token": "synthetic-location"}
        point = path("vars", "point")
        drag = {"button": "left", "durationMs": 0}
        click = {"button": "left", "clicks": 1, "intervalMs": 0}
        for name, action, params in (
            ("move", "pointer.move", {"position": location, "durationMs": 0}),
            ("click", "pointer.click", {**click, "position": {"$literal": location}}),
            ("start", "pointer.drag", {**drag, "from": location, "to": point}),
            ("end", "pointer.drag", {**drag, "from": point, "to": {"$literal": location}}),
        ):
            with self.subTest(name=name):
                request = self.pointer_child(token, name, action, params)
                for method in ("run.prepare", "run.start"):
                    error = self.denied(method, request, "METHOD_UNAVAILABLE")
                    self.assertEqual(error["details"], {"action": action})
        self.no_run()

    def test_child_pointer_expression_needs_input_permission_and_a_live_window(self):
        params = self.pointer_child(
            self.select(),
            "move",
            "pointer.move",
            {"position": path("vars", "point"), "durationMs": 0},
        )
        limited = self.engine.open_session("runner", RIGHTS - {"desktop.input"}, local=True)
        for method in ("run.prepare", "run.start"):
            self.denied(method, params, "ACCESS_DENIED", session=limited)
        plan = self.success("run.prepare", params)
        self.assertTrue(plan["valid"])
        self.now[0] += 20
        self.denied("run.start", params, "TARGET_LOST")
        self.denied("run.start", {**params, "planId": plan["planId"]}, "RUN_PLAN_STALE")
        self.no_run()

    def test_unicode_budget_counts_scalars_before_acquiring_the_lease(self):
        value = text_flow()
        params = self.params(value)
        limits = {**value["limits"], "inputEvents": 3}
        run = self.success("run.start", {**params, "limits": limits})["runId"]
        failed = self.terminal(run, "failed")
        self.assertEqual(failed["effectCount"], 0)
        self.assertEqual(self.result(run)["error"]["code"], "LIMIT_EXCEEDED")
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

        limits["inputEvents"] = 4
        run = self.success("run.start", {**params, "limits": limits})["runId"]
        self.assertEqual(self.terminal(run)["effectCount"], 1)
        self.agent.send.assert_called_once()
        self.assertEqual(self.agent.send.call_args.args[0]["operation"]["params"]["text"], TEXT)

    def child_params(self, *, child_limit, parent_limit):
        child = text_flow("nested")
        child["limits"]["inputEvents"] = child_limit
        params = {"workflow": "child", "inputs": {"message": TEXT}, "mode": "wait"}
        parent = flow(
            "parent",
            [
                node("first", "flow.call", params, next="second"),
                node("second", "flow.call", params),
            ],
            resources={"child": {"kind": "workflow"}},
            targets=child["targets"],
        )
        parent["limits"]["inputEvents"] = parent_limit
        revision = self.save_flow(parent, {"child": self.child(child)})
        return {**launch(parent, revision, self.select()), "inputs": {}}

    def test_child_has_its_own_budget_even_when_the_parent_can_afford_both_calls(self):
        params = self.child_params(child_limit=3, parent_limit=8)
        run = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(run, "failed")["effectCount"], 0)
        self.assertEqual(self.result(run)["error"]["code"], "LIMIT_EXCEEDED")
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_sibling_calls_share_the_same_root_budget_and_inherit_the_window(self):
        params = self.child_params(child_limit=4, parent_limit=7)
        run = self.success("run.start", params)["runId"]
        self.assertEqual(self.terminal(run, "failed")["effectCount"], 1)
        self.assertEqual(self.result(run)["error"]["code"], "LIMIT_EXCEEDED")
        self.agent.send.assert_called_once()
        self.assertEqual(
            self.agent.send.call_args.args[0]["targetToken"], params["targets"]["editor"]
        )
        self.agent.release.assert_called_once()

    def test_invalid_evaluated_text_or_interval_fails_before_any_lease(self):
        value = text_flow(interval=path("inputs", "gap"))
        value["parameters"]["gap"] = {"type": "integer", "required": True, "sensitive": False}
        params = self.params(value)
        for text, interval in (("a\x00b", 0), (TEXT, -1), (TEXT, 1001)):
            with self.subTest(text=text, interval=interval):
                inputs = {"message": text, "gap": interval}
                run = self.success("run.start", {**params, "inputs": inputs})["runId"]
                self.assertEqual(self.terminal(run, "failed")["effectCount"], 0)
                self.assertEqual(self.result(run)["error"]["code"], "INVALID_ARGUMENT")
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_sensitive_text_redacts_the_stored_result_without_hiding_the_effect_state(self):
        value = text_flow()
        value["parameters"]["message"]["sensitive"] = True
        run = self.success("run.start", self.params(value))["runId"]
        snapshot = self.terminal(run)
        self.assertEqual(
            self.result(run)["output"], {"visibility": "redacted", "valueType": "object"}
        )
        self.assertNotIn(TEXT, str(snapshot))
        self.agent.send.assert_called_once()
        segment = self.agent.send.call_args.args[0]["segmentId"]
        self.assert_effects(run, (segment, "sent"))

    def checked_query(self):
        self.agent.send.assert_called_once()
        segment = self.agent.send.call_args.args[0]
        self.agent.query.assert_called_once_with(
            {key: segment[key] for key in ("segmentId", "payloadHash", "leaseId", "generation")}
        )
        return segment["segmentId"]

    def test_agent_probe_cannot_change_the_policy_of_a_prepared_or_direct_run(self):
        settings = self.engine.settings
        key = "runtime.interruptPolicy"
        params = self.params()
        capture = self.engine.runs.emergency.capture

        def change_during_probe(**options):
            settings.update(batch(settings.read("workspace"), reset(key)))
            return capture(**options)

        for prepare in (True, False):
            settings.update(batch(settings.read("workspace"), change(key, "ignore")))
            with patch.object(self.engine.runs.emergency, "capture", change_during_probe):
                if prepare:
                    plan = self.success("run.prepare", params)
                    start = {**params, "planId": plan["planId"]}
                else:
                    start = params
                accepted = self.success("run.start", start)
            self.terminal(accepted["runId"])
            self.assertEqual(self.agent.acquire.call_args.args[0]["interruptPolicy"], "ignore")
            self.assertEqual(settings.read("workspace")["values"][key], "pause")
        self.assertEqual(self.agent.acquire.call_count, 2)

    def test_agent_pause_before_admission_waits_for_explicit_resume_on_the_same_lease(self):
        params = self.params()
        status = emergency.pause_status(token=params["targets"]["editor"])

        def interrupted(segment):
            if self.agent.send.call_count == 1:
                self.agent.lease_status.return_value = status
                raise DeskWeaveError(
                    "DESKTOP_BUSY",
                    "租约已暂停。",
                    retry="afterQuery",
                    details={"segmentAdmitted": False},
                )
            return self.agent.sent(segment)

        self.agent.send.side_effect = interrupted
        self.agent.pause.side_effect = lambda _: status
        # The next segment reaches the Agent before the regular lease heartbeat.
        with patch.object(self.engine.runs.control, "heartbeat"):
            run = self.success("run.start", params)["runId"]
            paused = self.terminal(run, "paused")
            self.agent.send.assert_called_once()
            first = self.agent.send.call_args.args[0]
            self.assert_effects(run, (first["segmentId"], "not_sent"))
            self.agent.release.assert_not_called()
            self.assertEqual(paused["resume"]["availability"], "ready")
            self.success(
                "run.resume", {"runId": run, "expectedControlVersion": paused["controlVersion"]}
            )
            self.terminal(run)
        self.assertEqual(self.agent.send.call_count, 2)
        self.assertEqual(self.agent.send.call_args.args[0], first)
        self.agent.acquire.assert_called_once()
        self.agent.resume.assert_called_once()
        self.agent.release.assert_called_once()
        self.agent.query.assert_not_called()
        self.assert_effects(run, (first["segmentId"], "sent"))

    def test_busy_before_admission_with_an_active_lease_does_not_retry_or_pause(self):
        self.agent.send.side_effect = DeskWeaveError(
            "DESKTOP_BUSY", "租约忙。", retry="afterQuery", details={"segmentAdmitted": False}
        )
        run = self.success("run.start", self.params())["runId"]
        self.terminal(run, "failed")
        self.assertEqual(self.result(run)["error"]["code"], "DESKTOP_BUSY")
        self.agent.send.assert_called_once()
        self.agent.pause.assert_not_called()
        self.agent.query.assert_not_called()
        self.assert_effects(run, (self.agent.send.call_args.args[0]["segmentId"], "not_sent"))

    def test_retry_while_in_flight_and_lost_reply_use_only_a_bound_status_query(self):
        entered, release = threading.Event(), threading.Event()

        def lose_reply(_params):
            entered.set()
            self.assertTrue(release.wait(10))
            raise OSError("synthetic reply loss")

        self.agent.send.side_effect = lose_reply
        params = self.params()
        accepted = self.success("run.start", params, request_id="write")
        with ThreadPoolExecutor(1) as pool:
            try:
                self.assertTrue(entered.wait(5))
                replay = pool.submit(self.success, "run.start", params, request_id="write")
                self.assertEqual(replay.result(timeout=4), accepted)
                conflict = pool.submit(
                    self.denied,
                    "run.start",
                    {**params, "inputs": {"message": "changed"}},
                    "REQUEST_CONFLICT",
                    request_id="write",
                )
                conflict.result(timeout=4)
            finally:
                release.set()
        run = accepted["runId"]
        self.terminal(run)
        segment = self.checked_query()
        self.assert_effects(run, (segment, "sent"))
        self.assertEqual(self.result(run)["output"]["value"]["receipt"]["segmentId"], segment)
        self.agent.release.assert_called_once()

    def test_unknown_effect_stops_the_graph_even_with_an_error_outlet(self):
        value = text_flow()
        value["nodes"][0]["on"]["error"] = "retry"
        value["nodes"].append(
            node(
                "retry",
                "keyboard.text",
                {
                    "target": "editor",
                    "text": "second",
                    "intervalMs": 0,
                },
            )
        )
        self.agent.send.side_effect = OSError("synthetic reply loss")
        self.agent.query.side_effect = OSError("synthetic status loss")
        run = self.success("run.start", self.params(value))["runId"]
        self.terminal(run, "failed")
        self.assertEqual(self.result(run)["error"]["code"], "EFFECT_UNCERTAIN")
        self.assert_effects(run, (self.checked_query(), "uncertain"))
        self.agent.release.assert_called_once()
