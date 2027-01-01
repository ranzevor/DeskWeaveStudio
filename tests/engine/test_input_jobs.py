import io
import sqlite3
import threading
import time
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.adapters.assets import Assets
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from tests.engine.test_assets import trajectory
from tests.engine.test_backup_job_recovery import CommitFault
from tests.engine.test_run_text import SyntheticAgent
from tests.engine.test_runtime import node
from tests.engine.test_service import ROOT, EngineCase


def submit(token, action="keyboard.text", *, intent="draw", **values):
    if not values:
        values = {"text": "织🧵e\u0301", "intervalMs": 0}
    return {
        "intentId": intent,
        "targetToken": token,
        "operation": node("input", action, {"target": "main", **values}),
    }


def display_click(token, display, x, y, intent):
    return submit(
        token,
        "pointer.click",
        intent=intent,
        position={"kind": "point", "space": "displayPixels", "displayId": display, "x": x, "y": y},
        button="left",
        clicks=1,
        intervalMs=0,
    )


def wait_for(case, job, *, until=("succeeded", "cancelled", "failed", "uncertain")):
    end = time.monotonic() + 10
    while True:
        state = case.success("operation.get", {"operationId": job["operationId"]})
        if state["state"] in until:
            return state
        case.assertLess(time.monotonic(), end, state["state"])
        time.sleep(0.01)


class InputJobsTests(EngineCase):
    def make_engine(self):
        return Engine(self.workspace, clock=lambda: self.now[0])

    def setUp(self):
        with patch(
            "deskweave.adapters.workspace.sqlite3.connect",
            partial(sqlite3.connect, factory=CommitFault),
        ):
            super().setUp()
        self.editor = self.engine.open_session("owner", {"desktop.input"}, local=True)
        self.agent = self.engine._desktop_agent = SyntheticAgent(self.engine, self.engine.clock)
        self.token = self.success("target.select", {"selectionGrant": "synthetic-picker"})[
            "targetToken"
        ]
        self.params = submit(self.token)

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def denied(self, code, method, params, **options):
        reply = self.request(method, params, **options)
        self.assertFalse(reply["ok"], reply)
        self.assertEqual(reply["error"]["code"], code)
        return reply["error"]

    def test_submit_uses_one_lease_and_replays_after_disconnect(self):
        job = self.success("input.submit", self.params, request_id="write")
        self.assertEqual(job["state"], "running")
        self.assertTrue(job["accepted"])
        state = wait_for(self, job)
        self.assertEqual(state["state"], "succeeded", state["error"])
        request = self.agent.acquire.call_args.args[0]
        self.assertEqual(request["waitMs"], 0)
        self.assertEqual(request["targets"], [self.token])
        self.assertEqual(state["result"]["runId"], request["runId"])
        self.assertEqual(state["result"]["intentId"], "draw")
        actual = self.agent.send.call_args.args[0]
        self.assertEqual(actual["operation"]["params"], self.params["operation"]["params"])
        self.assertEqual(state["result"]["receipt"]["segmentId"], actual["segmentId"])
        self.assertEqual(state["result"]["receipt"]["state"], "sent")
        self.engine.close_session(self.editor.id)
        self.editor = self.engine.open_session("owner", {"desktop.input"}, local=True)
        self.now[0] += 25
        self.assertEqual(self.success("input.submit", self.params, request_id="write"), job)
        receipt = self.success("request.status", {"requestId": "write"})
        self.assertEqual((receipt["state"], receipt["result"]), ("finished", job))
        self.assertEqual(wait_for(self, job), state)
        self.assertEqual(
            self.success("operation.cancel", {"operationId": job["operationId"]}), state
        )
        self.denied(
            "REQUEST_CONFLICT",
            "input.submit",
            self.params | {"intentId": "new"},
            request_id="write",
        )
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_called_once()
        self.agent.release.assert_called_once()
        with self.workspace.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workflow").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM operation").fetchone()[0], 1)

    def test_window_loss_keeps_the_receipt_and_requires_a_fresh_input(self):
        old_id = "closed-window"
        connection = self.agent.epoch, self.agent.session
        jobs = self.engine.inputs
        observed = []

        def dispatch(params):
            if params["targetToken"] != self.token:
                return self.agent.sent(params)
            with jobs._guard:
                task = jobs._active
            receipt = self.success("request.status", {"requestId": old_id})
            observed.append((task, receipt))
            raise DeskWeaveError(
                "TARGET_LOST",
                "原合成窗口已关闭。",
                details={"segmentAdmitted": False},
            )

        self.agent.send.side_effect = dispatch
        old = self.success("input.submit", self.params, request_id=old_id)
        final = wait_for(self, old)
        self.assertEqual(final["state"], "failed", final)
        self.assertEqual(len(observed), 1)
        [(task, active)] = observed
        self.assertIsNotNone(task)
        self.assertEqual(task.identity, old["operationId"])
        self.assertEqual(
            (active["state"], active["operationId"], active["result"]),
            ("accepted", old["operationId"], old),
        )
        self.assertTrue(old["accepted"])
        self.assertTrue(task.done.wait(5))
        self.assertEqual(
            (final["error"]["code"], final["error"]["retry"]), ("TARGET_LOST", "never")
        )
        self.assertIsNone(final["result"])
        self.assertTrue(task.segment_write.submitted)
        self.assertTrue(task.segment_write.not_admitted)
        self.agent.release.assert_called_once_with(
            {"leaseId": "lease", "generation": 11, "reason": "cancelled"}
        )

        self.assertEqual(self.success("input.submit", self.params, request_id=old_id), old)
        finished = self.success("request.status", {"requestId": old_id})
        self.assertEqual(
            (finished["state"], finished["operationId"], finished["result"]),
            ("finished", old["operationId"], old),
        )
        self.agent.bind.return_value = {
            **self.agent.issued,
            "targetToken": "synthetic-fresh-window",
            "displayName": "新合成窗口",
        }
        selected = self.success("target.select", {"selectionGrant": "replacement-picker"})
        token = selected["targetToken"]
        self.assertEqual(selected["kind"], "window")
        self.assertNotEqual(token, self.token)
        fresh = submit(token, intent="new-window-intent")
        self.denied("REQUEST_CONFLICT", "input.submit", fresh, request_id=old_id)
        same_intent = fresh | {"intentId": self.params["intentId"]}
        self.denied("REQUEST_CONFLICT", "input.submit", same_intent, request_id="used-intent")
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_called_once()
        self.agent.query.assert_not_called()

        new = self.success("input.submit", fresh, request_id="submit-new-window")
        self.assertTrue(new["accepted"])
        self.assertNotEqual(new["operationId"], old["operationId"])
        result = wait_for(self, new)
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(result["result"]["intentId"], fresh["intentId"])
        self.assertEqual(result["result"]["receipt"]["state"], "sent")
        self.assertEqual(self.agent.acquire.call_count, 2)
        self.assertEqual(self.agent.acquire.call_args.args[0]["targets"], [token])
        self.assertEqual(self.agent.send.call_count, 2)
        self.assertEqual(self.agent.send.call_args.args[0]["targetToken"], token)
        self.assertEqual(self.agent.release.call_count, 2)
        self.agent.query.assert_not_called()
        self.assertIs(self.engine._desktop_agent, self.agent)
        self.assertEqual((self.agent.epoch, self.agent.session), connection)
        self.assertEqual(self.success("operation.get", {"operationId": old["operationId"]}), final)

    def test_busy_is_rejected_without_queueing_or_another_call(self):
        self.agent.acquire.side_effect = DeskWeaveError("DESKTOP_BUSY", "正在使用。")
        for _ in range(2):
            self.denied("DESKTOP_BUSY", "input.submit", self.params, request_id="busy")
        receipt = self.success("request.status", {"requestId": "busy"})
        self.assertFalse(receipt["result"]["accepted"])
        self.assertEqual(receipt["state"], "finished")
        self.assertEqual(wait_for(self, receipt)["error"]["code"], "DESKTOP_BUSY")
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_not_called()

    def test_original_authority_and_permissions_are_required(self):
        job = self.success("input.submit", self.params, request_id="write")
        self.assertEqual(wait_for(self, job)["state"], "succeeded")
        for caller in [
            self.engine.open_session("other", {"desktop.input"}, local=True),
            self.engine.open_session(
                "owner", {"desktop.input"}, local=True, authorization_version=2
            ),
            self.engine.open_session("owner", {"desktop.input"}),
            self.engine.open_session("owner", {"workspace.manage"}, local=True),
        ]:
            if caller.client_id == "owner":
                self.denied(
                    "ACCESS_DENIED", "request.status", {"requestId": "write"}, session=caller
                )
            for method in ("operation.get", "operation.cancel"):
                self.denied(
                    "ACCESS_DENIED", method, {"operationId": job["operationId"]}, session=caller
                )
        self.denied("REQUEST_CONFLICT", "input.submit", self.params, request_id="duplicate-intent")
        self.agent.send.assert_called_once()

    def test_failure_to_start_worker_keeps_the_committed_acceptance(self):
        original = threading.Thread.start

        def start(worker):
            if worker.name == "deskweave-input":
                raise RuntimeError("模拟无法启动输入线程。")
            return original(worker)

        with patch.object(threading.Thread, "start", start):
            job = self.success("input.submit", self.params, request_id="accepted")
        self.assertTrue(job["accepted"])
        self.assertEqual(self.success("input.submit", self.params, request_id="accepted"), job)
        self.assertEqual(wait_for(self, job)["state"], "failed")
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_not_called()
        self.agent.release.assert_called_once()
        self.assertFalse(self.engine.has_work)

    def test_unreadable_commit_never_schedules_an_orphan_job(self):
        db = self.workspace._connection
        for outcome in ("rollback", "accepted"):
            db.failure = ("queued", "queued", outcome)
            db.read_limit = db.failed_reads + 2
            self.denied("STORAGE_UNAVAILABLE", "input.submit", self.params, request_id="admit")
            status = self.success("request.status", {"requestId": "admit"})
            self.assertFalse(self.engine.has_work)
            self.assertEqual(
                status["state"], "finished" if outcome == "accepted" else "notReceived"
            )
        self.assertFalse(status["result"]["accepted"])
        self.assertEqual(wait_for(self, status)["state"], "failed")
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_failed_local_settlement_retries_only_the_receipt(self):
        db = self.workspace._connection
        db.failure = ("succeeded", "settled", "rollback")
        job = self.success("input.submit", self.params, request_id="settle")
        self.assertEqual(wait_for(self, job)["state"], "succeeded")
        self.assertIsNone(db.failure)
        self.assertEqual(self.success("input.submit", self.params, request_id="settle"), job)
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_called_once()
        self.agent.release.assert_called_once()

    def test_admission_rechecks_connection_authorization_before_first_byte(self):
        exchange = self.agent._exchange_frame
        revoked = threading.Event()

        def authorize():
            if revoked.is_set():
                raise DeskWeaveError("ACCESS_DENIED", "连接已失效。")

        def stop(key, request, **options):
            if request["method"] == "lease.acquire":
                revoked.set()
            return exchange(key, request, **options)

        with patch.object(self.agent, "_exchange_frame", stop):
            reply = self.engine.dispatch(
                self.editor.id,
                {
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": "check-connection",
                    "session": self.editor.id,
                    "workspace": self.workspace.id,
                    "method": "input.submit",
                    "deadlineMs": 30000,
                    "params": self.params,
                },
                authorize=authorize,
            )
        self.assertEqual(reply["error"]["code"], "ACCESS_DENIED")
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_cancel_or_revoke_during_grant_preserves_the_release_identity(self):
        for command in ("cancel", "revoke"):
            with self.subTest(command=command):

                def grant(params, command=command):
                    reply = self.agent.grant(params)
                    if command == "revoke":
                        self.engine.revoke_client("owner")
                    else:
                        status = self.success("request.status", {"requestId": command})
                        result = self.success(
                            "operation.cancel", {"operationId": status["operationId"]}
                        )
                        self.assertEqual(result["state"], "cancelling")
                    return reply

                self.agent.acquire.side_effect = grant
                self.denied(
                    "CANCELLED" if command == "cancel" else "ACCESS_DENIED",
                    "input.submit",
                    submit(self.token, intent=command),
                    request_id=command,
                )
                if command == "cancel":
                    status = self.success("request.status", {"requestId": command})
                    self.assertEqual(status["state"], "finished")
                    self.assertFalse(status["result"]["accepted"])
                    self.assertEqual(wait_for(self, status)["state"], "cancelled")
                release = self.agent.release.call_args.args[0]
                self.assertEqual((release["leaseId"], release["generation"]), ("lease", 11))
                self.agent.send.assert_not_called()
        self.assertEqual(self.agent.release.call_count, 2)

    def test_probe_cannot_outlive_the_client_authorization_on_either_first_write(self):
        original = self.agent._exchange_frame
        for method in ("lease.acquire", "segment.submit"):
            with self.subTest(method=method):
                expires = self.now[0] + 0.08

                def check(expires=expires):
                    if self.now[0] >= expires:
                        raise DeskWeaveError("ACCESS_DENIED", "客户端授权到期。")

                def probe(agent):
                    self.now[0] += 0.10
                    return True

                def exchange(key, request, method=method, **options):
                    if request["method"] != method:
                        return original(key, request, **options)
                    with patch.object(SyntheticAgent, "running", property(probe)):
                        return original(key, request, **options)

                actor = self.engine.open_session(
                    "owner", {"desktop.input"}, local=True, revalidate=check
                )
                with patch.object(self.agent, "_exchange_frame", exchange):
                    self.request(
                        "input.submit",
                        submit(self.token, intent=method),
                        session=actor,
                        request_id=method,
                    )
                    status = self.success("request.status", {"requestId": method})
                    result = wait_for(self, status)
                self.assertEqual(result["error"]["code"], "ACCESS_DENIED")
                self.agent.send.assert_not_called()
        self.agent.acquire.assert_called_once()
        self.agent.release.assert_called_once()

    def test_reentry_cannot_observe_an_uncommitted_acceptance(self):
        seen = []

        def check():
            db = self.workspace._connection
            if (
                self.agent.acquire.called
                and db.in_transaction
                and not seen
                and db.execute(
                    "SELECT 1 FROM operation WHERE state='running' AND effect_stage='leased'"
                ).fetchone()
            ):
                seen.append(self.request("request.status", {"requestId": "race"}))
                raise DeskWeaveError("ACCESS_DENIED", "提交时授权已撤销。")

        actor = self.engine.open_session("owner", {"desktop.input"}, local=True, revalidate=check)
        self.denied("ACCESS_DENIED", "input.submit", self.params, session=actor, request_id="race")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["error"]["code"], "RESOURCE_DENIED")
        result = self.success("request.status", {"requestId": "race"})
        self.assertFalse(result["result"]["accepted"])
        self.agent.send.assert_not_called()
        self.agent.release.assert_called_once()

    def test_rollback_without_visible_receipt_is_settled_before_retry_or_idle(self):
        db = self.workspace._connection
        for check in (True, False):
            request = "status" if check else "retry"
            db.failure = ("queued", "queued", "rollback")
            db.read_limit = db.failed_reads + 4
            self.denied("STORAGE_UNAVAILABLE", "input.submit", self.params, request_id=request)
            if check:
                status = self.success("request.status", {"requestId": request})
                self.assertEqual(status["state"], "notReceived")
            else:
                value = self.success("input.submit", self.params, request_id=request)
                self.assertEqual(wait_for(self, value)["state"], "succeeded")
                task = self.engine.inputs._active
                if task is not None:
                    self.assertTrue(task.done.wait(5))
            self.assertFalse(self.engine.inputs._pending)
        self.agent.send.assert_called_once()
        self.assertTrue(self.engine.begin_idle_shutdown())

    def test_deletion_before_the_job_pins_an_asset_is_not_corruption(self):
        actor = self.engine.open_session(
            "owner", {"desktop.input", "asset.read", "asset.write"}, local=True
        )
        old = Assets(self.workspace).put(
            "line", "线", "trajectory", io.BytesIO(dumps(trajectory()))
        )
        params = submit(self.token, "input.trajectory", trajectory="stroke")
        params["trajectoryVersions"] = {"stroke": old["assetVersion"]}
        ready = self.agent.emergency_status.return_value

        def delete(**kwargs):
            self.success(
                "asset.delete",
                {"assetId": "line", "expectedCurrentVersion": old["assetVersion"]},
                session=actor,
            )
            return ready

        self.agent.emergency_status.side_effect = delete
        for _ in range(2):
            self.denied(
                "RESOURCE_NOT_FOUND", "input.submit", params, session=actor, request_id="deleted"
            )
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_cancel_before_first_segment_byte_releases_without_dispatch(self):
        exchange = self.agent._exchange_frame
        started, finish = threading.Event(), threading.Event()

        def pause(key, request, **options):
            if request["method"] == "segment.submit":
                started.set()
                self.assertTrue(finish.wait(8))
            return exchange(key, request, **options)

        with patch.object(self.agent, "_exchange_frame", pause):
            job = self.success("input.submit", self.params)
            try:
                self.assertTrue(started.wait(5))
                self.assertTrue(self.engine.has_work)
                args = {"operationId": job["operationId"]}
                marked = self.success("operation.cancel", args, request_id="cancel")
                self.assertEqual(marked["state"], "cancelling")
            finally:
                finish.set()
            final = wait_for(self, job)
        self.assertEqual(final["state"], "cancelled", final)
        self.assertEqual(self.success("operation.cancel", args, request_id="cancel"), marked)
        self.assertEqual(self.success("request.status", {"requestId": "cancel"})["result"], marked)
        self.agent.send.assert_not_called()
        self.agent.release.assert_called_once()


class DisplayInputTests(EngineCase):
    make_engine = InputJobsTests.make_engine
    denied = InputJobsTests.denied

    def setUp(self):
        super().setUp()
        self.editor = self.engine.open_session(
            "owner", {"desktop.input"}, local=True, capabilities={"display-coordinates-v1"}
        )
        self.agent = self.engine._desktop_agent = SyntheticAgent(self.engine, self.engine.clock)
        topology = loads((ROOT / "examples/platform/macos-topology.json").read_bytes())
        self.agent.issued.update(kind="desktop", topology=topology)
        self.capabilities = loads((ROOT / "examples/platform/macos-capabilities.json").read_bytes())
        self.agent.desktop_capabilities = Mock(return_value=self.capabilities)
        self.token = self.success("target.select", {"selectionGrant": "synthetic-picker"})[
            "targetToken"
        ]
        self.params = display_click(self.token, "main", 3023.5, 1963.5, "click")

    def tearDown(self):
        self.engine.close()
        super().tearDown()

    def test_new_click_requires_current_negotiation_local_permission_and_original_owner(self):
        rights, coordinate = {"desktop.input"}, {"display-coordinates-v1"}
        for caller, code in (
            (self.engine.open_session("owner", rights, local=True), "SCHEMA_UNSUPPORTED"),
            (self.engine.open_session("owner", rights, capabilities=coordinate), "ACCESS_DENIED"),
            (self.engine.open_session("owner", set(), local=True), "ACCESS_DENIED"),
            (self.engine.open_session("other", rights, local=True), "RESOURCE_DENIED"),
            (
                self.engine.open_session("owner", rights, local=True, authorization_version=2),
                "RESOURCE_DENIED",
            ),
        ):
            with self.subTest(code=code):
                self.denied(code, "input.submit", self.params, session=caller)
        self.denied("RESOURCE_DENIED", "input.submit", submit(self.token))
        self.assertNotIn("pointer.click", self.success("system.capabilities", {})["actions"])
        self.agent.desktop_capabilities.assert_not_called()
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_click_requires_current_absolute_input_and_matching_topology_before_admission(self):
        denied = {"state": "denied", "reason": "PERMISSION_DENIED", "nextAction": "none"}
        self.capabilities["features"]["record.allDisplays"] = denied
        features = self.capabilities["features"] | {"input.pointerAbsolute": denied}
        for changes, code in (
            ({"topologyVersion": 8}, "DISPLAY_TOPOLOGY_CHANGED"),
            ({"features": features}, "RESOURCE_DENIED"),
            ({"topologyCoverage": "selected"}, "RESOURCE_DENIED"),
        ):
            with self.subTest(changes=changes.keys()):
                self.agent.desktop_capabilities.return_value = self.capabilities | changes
                self.denied(code, "input.submit", self.params)
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_single_display_uses_only_the_original_selection_and_preserves_fractions(self):
        layout = self.agent.issued["topology"]
        selected = layout | {"coverage": "selected", "displays": layout["displays"][1:]}
        self.agent.issued.update(kind="display", topology=selected, targetToken="another-target")
        target = self.success("target.select", {"selectionGrant": "left-picker"})
        target["topology"]["displays"].append(layout["displays"][0])
        self.agent.issued["topology"] = layout
        token = target["targetToken"]
        self.denied("RESOURCE_DENIED", "input.submit", display_click(token, "main", 0, 0, "main"))
        params = display_click(token, "left", 1919.5, 1079.25, "left")
        job = self.success("input.submit", params, request_id="once")
        status = wait_for(self, job)
        self.assertEqual(
            status["state"],
            "succeeded",
            f"operation error code={(status.get('error') or {}).get('code')}; "
            f"agent calls: acquire={self.agent.acquire.call_count}, "
            f"send={self.agent.send.call_count}, query={self.agent.query.call_count}, "
            f"release={self.agent.release.call_count}",
        )
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_called_once()
        write = self.agent.send.call_args.args[0]
        self.assertEqual(write["targetToken"], token)
        self.assertEqual(write["operation"]["params"], params["operation"]["params"])
        self.agent.release.assert_called_once()

    def test_replacing_the_selection_during_capability_query_invalidates_the_click(self):
        def replace(**kwargs):
            self.engine.targets.clear()
            self.success("target.select", {"selectionGrant": "replacement-picker"})
            return self.capabilities

        self.agent.desktop_capabilities.side_effect = replace
        self.denied("TARGET_LOST", "input.submit", self.params)
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_failed_capability_query_refuses_without_forwarding_agent_details(self):
        self.agent.desktop_capabilities.side_effect = DeskWeaveError(
            "SESSION_UNAVAILABLE", self.token, details={"targetToken": self.token}
        )
        error = self.denied("SESSION_UNAVAILABLE", "input.submit", self.params)
        self.assertNotIn(self.token, str(error))
        self.agent.acquire.assert_not_called()
        self.agent.send.assert_not_called()

    def test_agent_must_authorize_the_selection_even_when_absolute_input_is_available(self):
        self.agent.acquire.side_effect = DeskWeaveError("RESOURCE_DENIED", "只读选择。")
        for _ in range(2):
            self.denied("RESOURCE_DENIED", "input.submit", self.params, request_id="refused")
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_not_called()
        self.agent.desktop_capabilities.assert_called_once()

    def test_topology_change_at_dispatch_keeps_the_refusal_and_does_not_resend(self):
        self.agent.send.side_effect = DeskWeaveError(
            "DISPLAY_TOPOLOGY_CHANGED", "原拓扑已失效。", details={"segmentAdmitted": False}
        )
        job = self.success("input.submit", self.params, request_id="changed")
        status = wait_for(self, job)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"]["code"], "DISPLAY_TOPOLOGY_CHANGED")
        self.assertEqual(self.success("input.submit", self.params, request_id="changed"), job)
        self.agent.acquire.assert_called_once()
        self.agent.send.assert_called_once()
        self.agent.query.assert_not_called()
        self.agent.release.assert_called_once()

    def test_expiry_before_segment_write_releases_the_original_lease_without_resending(self):
        exchange = self.agent._exchange_frame
        write_leases = []

        def expire(key, request, **options):
            if request["method"] == "segment.submit":
                params = request["params"]
                write_leases.append((params["leaseId"], params["generation"]))
                self.now[0] += 25
            return exchange(key, request, **options)

        # Expire only the target; scheduler delays must not age the synthetic lease.
        lease_clock = SimpleNamespace(monotonic=lambda: 0.0)
        with (
            patch("deskweave.engine.input_task.time", lease_clock),
            patch.object(self.agent, "_exchange_frame", expire),
        ):
            job = self.success("input.submit", self.params, request_id="expiring")
            status = wait_for(self, job)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"]["code"], "TARGET_LOST")
        self.assertEqual(self.success("input.submit", self.params, request_id="expiring"), job)
        self.assertEqual(write_leases, [("lease", 11)])
        self.agent.acquire.assert_called_once()
        self.agent.release.assert_called_once_with(
            {"leaseId": "lease", "generation": 11, "reason": "cancelled"}
        )
        self.agent.send.assert_not_called()
        self.agent.query.assert_not_called()
