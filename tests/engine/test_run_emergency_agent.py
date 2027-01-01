import hashlib
import os
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from deskweave import agent
from deskweave.coordination.directory import runtime_directory
from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.transport.native import ProcessBinding
from tests.engine.test_agent import (
    _BINARY,
    _SIGNER,
    _agent_fixture_mode,
    _agent_installation,
    _SignatureRequest,
)
from tests.engine.test_native import installation
from tests.engine.test_runs import definition
from tests.engine.test_service import EngineCase


class RunEmergencyAgentTests(EngineCase):
    @classmethod
    def setUpClass(cls):
        if not (_BINARY.is_file() and _SIGNER.is_file()):
            message = "请先构建 Desktop Agent 和启动授权测试程序。"
            if os.environ.get("DESKWEAVE_AGENT_TEST_REQUIRED") == "1":
                raise RuntimeError(message)
            raise unittest.SkipTest(message)

    def make_engine(self):
        return Engine(self.workspace)

    @contextmanager
    def _desktop(self, *, mode="--test-emergency-desktop"):
        runtime = self.directory.parent / "runtime"
        scope = hashlib.sha256(os.fsencode(runtime)).hexdigest()
        host = installation(component_paths=(Path(agent.__file__), Path(__file__)))
        binary = _agent_installation()
        with (
            ProcessBinding(os.getpid(), host, instance_epoch="engine-run") as local,
            patch.object(
                agent, "_runtime", side_effect=lambda _: runtime_directory(local, runtime)
            ),
            patch.object(agent, "_scope", return_value=scope),
            _agent_fixture_mode(binary, mode),
        ):
            authority = agent.AgentAuthority(
                (local,), _SignatureRequest, submit_local_emergency_signature=_SignatureRequest
            )
            client = self.engine.start_desktop_agent(local, binary, authority, idle_grace=0.1)
            process = client._process
            try:
                self.assertTrue(client.created)
                with agent.AgentProcess(
                    local, binary, authority, workspace_id="other-workspace"
                ) as other:
                    self.assertEqual(client.epoch, other.epoch)
                    self.assertNotEqual(client.workspace_id, other.workspace_id)
                    self.assertNotEqual(client.session, other.session)
                    yield client, other
            finally:
                self.engine.close()
                if process is not None:
                    self.assertEqual(process.wait(timeout=5), 0)

    def _wait_for_state(self, run, expected, *, timeout_note=None):
        deadline = time.monotonic() + 5
        # Poll committed state without invoking any desktop or Engine request handler.
        while (row := self.engine.runs.lifecycle.read(run))["state"] != expected:
            now = time.monotonic()
            try:
                self.assertLess(now, deadline, row["state"])
            except self.failureException as error:
                if timeout_note is not None:
                    error.add_note(timeout_note(row))
                raise
            time.sleep(0.02)
        snapshot = self.success("run.snapshot", {"runId": run})
        self.assertEqual(snapshot["state"], expected)
        return snapshot

    def _start_waiting_runs(self):
        workflow = definition("wait")
        workflow["entry"] = "wait"
        workflow["nodes"] = [
            {
                "id": "wait",
                "title": "等待",
                "action": "time.wait",
                "params": {"durationMs": 60000},
                "on": {},
            }
        ]
        params = {
            "workflowId": workflow["id"],
            "revision": self.save(workflow)["revision"],
            "inputs": {},
            "targets": {},
            "detached": True,
        }
        accepted = self.success("run.start", params, request_id="leased")
        self._wait_for_state(accepted["runId"], "running")
        unbound = self.success("run.start", params, request_id="unbound")
        self.assertEqual(unbound["state"], "queued")
        return accepted, unbound["runId"]

    def _hold(self, client, run):
        target = client.target_bind("test-grant-win-a")["targetToken"]
        lease = client.lease_acquire(run, [target])
        operation = {
            "id": "hold",
            "title": "合成按住",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {},
        }
        receipt = client.segment_submit(
            lease["leaseId"], lease["generation"], "hold", target, operation
        )
        self.assertEqual(receipt["state"], "sent")
        return target, lease, operation, receipt

    def test_cross_workspace_stop_cancels_only_the_leased_run_without_a_status_request(self):
        self.editor = self.engine.open_session(
            "runner", {"workflow.read", "workflow.write", "run.execute", "run.read"}, local=True
        )
        reader = self.engine.open_session("observer", {"desktop.stop"})
        with self._desktop() as (client, other):
            accepted, unbound = self._start_waiting_runs()
            run = accepted["runId"]
            subscription = self.success("event.subscribe", {"runId": run})
            target, lease, operation, receipt = self._hold(client, run)
            stopped = other.call("emergency.stop", {})
            self.assertEqual(stopped["state"], "locked")

            terminal = self._wait_for_state(run, "cancelled")
            self.assertEqual(terminal["cleanup"], "succeeded")
            before = subscription["snapshot"]
            self.assertGreater(terminal["controlVersion"], before["controlVersion"])
            events = self.success(
                "event.read",
                {
                    "runId": run,
                    "instanceEpoch": subscription["instanceEpoch"],
                    "afterSeq": before["lastSeq"],
                    "limit": 32,
                },
            )
            self.assertFalse(events["resyncRequired"])
            cancelled = [
                item
                for item in events["events"]
                if item["event"] == "run.state.changed" and item["payload"]["state"] == "cancelled"
            ]
            self.assertEqual(len(cancelled), 1)
            self.assertEqual(cancelled[0]["seq"], terminal["lastSeq"])
            self.assertEqual(cancelled[0]["payload"]["controlVersion"], terminal["controlVersion"])
            self._wait_for_state(unbound, "running")

            released = client.lease_status(lease["leaseId"])
            self.assertEqual(released["state"], "released")
            self.assertEqual(released["reason"], "EMERGENCY_LOCKED")
            self.assertEqual(released["cleanup"], "succeeded")
            payload_hash = compute_segment_payload_hash(target, operation)
            self.assertEqual(client.segment_status("hold", payload_hash), receipt)
            denied = self.request("emergency.status", {})
            self.assertEqual(denied["error"]["code"], "ACCESS_DENIED")
            status = self.success("emergency.status", {}, session=reader)
            self.assertEqual(
                status, {**stopped, "cleanup": "succeeded", "requiresManualTakeover": False}
            )
            native = Mock(window_id="synthetic-local-window")
            native.confirm_rearm.return_value = True
            with (
                patch("deskweave.engine.emergency._bind_native_window", return_value=native),
                self.engine.bind_windows_emergency_window(self.editor, 123) as window,
            ):
                armed = window.confirm_rearm(status["generation"])
            self.assertEqual(armed, {"state": "armed", "generation": status["generation"] + 1})
            self.assertEqual(
                self.success("emergency.status", {}, session=reader),
                {**armed, "cleanup": "notRequired", "requiresManualTakeover": False},
            )
            after = self.success("run.snapshot", {"runId": run})
            self.assertEqual(after["state"], "cancelled")
            self.assertEqual(after["lastSeq"], terminal["lastSeq"])
            self.assertEqual(self.success("run.snapshot", {"runId": unbound})["state"], "running")
            original = self.success("request.status", {"requestId": "leased"})
            self.assertEqual(original["result"], accepted)
            self.assertEqual(client.lease_status(lease["leaseId"]), released)
            self.assertEqual(client.segment_status("hold", payload_hash), receipt)

    def test_public_stop_releases_the_held_key_and_replays_only_the_original_receipt(self):
        self.editor = self.engine.open_session(
            "runner", {"workflow.read", "workflow.write", "run.execute", "run.read"}, local=True
        )
        caller = self.engine.open_session("stopper", {"desktop.stop"})
        with self._desktop() as (client, other):
            accepted, unbound = self._start_waiting_runs()
            run = accepted["runId"]
            _, lease, _, _ = self._hold(client, run)
            reply = self.success("emergency.stop", {}, session=caller, request_id="stop")
            self.assertEqual(reply["state"], "locked")
            self.assertEqual(self._wait_for_state(run, "cancelled")["cleanup"], "succeeded")
            self.assertEqual(client.lease_status(lease["leaseId"])["reason"], "EMERGENCY_LOCKED")
            self._wait_for_state(unbound, "running")
            self.engine.close_session(caller.id)
            reconnected = self.engine.open_session("stopper", {"desktop.stop"})
            status = self.success("request.status", {"requestId": "stop"}, session=reconnected)
            self.assertEqual(status["result"], reply)
            self.assertEqual(
                self.success("emergency.stop", {}, session=reconnected, request_id="stop"), reply
            )
            self.assertEqual(other.emergency_status()["generation"], reply["generation"])

    def test_lost_public_stop_reply_never_advances_another_generation(self):
        caller = self.engine.open_session("stopper", {"desktop.stop"})
        with self._desktop() as (client, other):
            exchange = client._exchange_frame
            original = other.emergency_status()["generation"]

            def lost(key, request, **kwargs):
                reply = exchange(key, request, **kwargs)
                if request.get("method") == "emergency.stop":
                    raise DeskWeaveError("TRANSPORT_CLOSED", "模拟急停回执丢失。")
                return reply

            with patch.object(client, "_exchange_frame", lost):
                first = self.request("emergency.stop", {}, session=caller, request_id="stop")
            self.assertEqual(first["error"]["code"], "EFFECT_UNCERTAIN")
            status = self.success("request.status", {"requestId": "stop"}, session=caller)
            self.assertEqual(status["state"], "uncertain")
            self.assertIsNone(status["result"])
            retry = self.request("emergency.stop", {}, session=caller, request_id="stop")
            self.assertEqual(retry, first)
            desktop = other.emergency_status()
            self.assertEqual((desktop["state"], desktop["generation"]), ("locked", original + 1))

    def test_ordinary_stop_checks_actual_release_after_a_stale_request(self):
        self.editor = self.engine.open_session(
            "runner",
            {"workflow.read", "workflow.write", "run.execute", "run.read", "run.control"},
            local=True,
        )
        with self._desktop() as (client, _other):
            accepted, unbound = self._start_waiting_runs()
            run = accepted["runId"]
            target, lease, operation, held = self._hold(client, run)
            with self.assertRaises(DeskWeaveError) as refused:
                client.lease_release(lease["leaseId"], lease["generation"] + 1)
            self.assertEqual(refused.exception.code, "LEASE_EXPIRED")
            self.assertEqual(client.lease_status(lease["leaseId"])["state"], "active")
            current = self.success("run.snapshot", {"runId": run})
            params = {"runId": run, "expectedControlVersion": current["controlVersion"]}
            receipt = self.success("run.stop", params, request_id="stop")
            self.assertEqual(receipt["state"], "stopping")
            final = self._wait_for_state(run, "cancelled")
            self.assertEqual(final["cleanup"], "succeeded")
            self.assertGreater(final["controlVersion"], receipt["controlVersion"])
            released = client.lease_status(lease["leaseId"])
            self.assertEqual(
                (released["state"], released["cleanup"], released["reason"]),
                ("released", "succeeded", "cancelled"),
            )
            self.assertEqual(client.emergency_status()["state"], "armed")
            self.assertEqual(
                client.segment_status("hold", compute_segment_payload_hash(target, operation)), held
            )
            self.assertEqual(self.success("run.stop", params, request_id="stop"), receipt)
            self._wait_for_state(unbound, "running")

    def test_reconnect_checks_the_interrupted_lease_before_granting_another(self):
        self.editor = self.engine.open_session(
            "runner",
            {"workflow.read", "workflow.write", "run.execute", "run.read", "run.control"},
            local=True,
        )
        with self._desktop() as (client, other):
            accepted, next_run = self._start_waiting_runs()
            run = accepted["runId"]
            target, lease, operation, held = self._hold(client, run)
            client.close()
            interrupted = self._wait_for_state(run, "interrupted")
            self.assertEqual(interrupted["cleanup"], "pending")
            current = self._wait_for_state(next_run, "running")
            fresh = self.engine.start_desktop_agent(
                client.local, client.installation, client.authority, idle_grace=0.1
            )
            self.assertFalse(fresh.created)
            self.assertEqual(fresh.epoch, other.epoch)
            self.assertEqual(fresh.workspace_id, client.workspace_id)
            self.assertNotEqual(fresh.session, client.session)

            # Record the validated status reply before the next acquire reaches the wire.
            checked = []
            call = fresh._call_with_budget

            def observe(method, payload, *args, **kwargs):
                if method == "lease.acquire":
                    self.assertEqual(len(checked), 1)
                result = call(method, payload, *args, **kwargs)
                if method == "lease.status" and payload["leaseId"] == lease["leaseId"]:
                    checked.append(result)
                return result

            with patch.object(fresh, "_call_with_budget", observe):
                granted = fresh.lease_acquire(next_run, [target])
            self.assertEqual(len(checked), 1)
            previous = checked[0]
            self.assertEqual(previous["agentEpoch"], lease["agentEpoch"])
            self.assertEqual(previous["leaseId"], lease["leaseId"])
            self.assertEqual(
                (previous["state"], previous["reason"], previous["cleanup"]),
                ("released", "SESSION_CLOSED", "succeeded"),
            )
            self.assertEqual(granted["runId"], next_run)
            self.assertNotEqual(granted["leaseId"], lease["leaseId"])
            self.assertGreater(granted["generation"], previous["generation"])

            sent = fresh.segment_submit(
                granted["leaseId"], granted["generation"], "new-hold", target, operation
            )
            self.assertEqual(sent["state"], "sent")
            self.success(
                "run.stop", {"runId": next_run, "expectedControlVersion": current["controlVersion"]}
            )
            self.assertEqual(self._wait_for_state(next_run, "cancelled")["cleanup"], "succeeded")
            released = fresh.lease_status(granted["leaseId"])
            self.assertEqual((released["state"], released["cleanup"]), ("released", "succeeded"))
            after = self.success("run.snapshot", {"runId": run})
            for field in ("state", "cleanup", "controlVersion", "lastSeq"):
                self.assertEqual(after[field], interrupted[field])
            original = self.success("request.status", {"requestId": "leased"})
            self.assertEqual(original["result"], accepted)
            payload_hash = compute_segment_payload_hash(target, operation)
            self.assertEqual(fresh.segment_status("hold", payload_hash), held)
            self.assertEqual(fresh.lease_status(lease["leaseId"]), previous)
