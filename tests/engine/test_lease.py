from __future__ import annotations

import hashlib
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from deskweave import agent
from deskweave.adapters.workspace import Workspace
from deskweave.contracts import validate
from deskweave.domain.execution_control import (
    compute_segment_payload_hash,
    pause_snapshot_errors,
    resume_request_errors,
    validate_emergency_status_result,
    validate_lease_acquire_result,
    validate_lease_release_result,
    validate_lease_snapshot,
    validate_pause_snapshot,
    validate_resume_plan,
    validate_resume_request,
    validate_segment_result,
    validate_target_bind_result,
)
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, loads
from deskweave.transport.native import ProcessBinding
from tests.engine.test_agent import (
    _BINARY,
    _SIGNER,
    _agent_fixture_mode,
    _agent_installation,
    _SignatureRequest,
)
from tests.engine.test_native import installation

_ROOT = Path(__file__).resolve().parents[2]
_CONTROL_EXAMPLES = _ROOT / "examples" / "control"
_MESSAGE_EXAMPLES = _ROOT / "examples" / "messages"
_INVALID_EXAMPLES = _ROOT / "examples" / "invalid"
_MACOS_REARM_TEST = sys.platform == "darwin" and os.environ.get("DESKWEAVE_MACOS_REARM_TEST") in {
    "ci",
    "manual",
}
_WINDOWS_REARM_TEST = (
    sys.platform == "win32" and os.environ.get("DESKWEAVE_WINDOWS_REARM_TEST") == "ci"
)
_X11_HOTKEY_TEST = sys.platform == "linux" and os.environ.get("DESKWEAVE_X11_HOTKEY_TEST") == "1"
_WAYLAND_HOTKEY_TEST = (
    sys.platform == "linux" and os.environ.get("DESKWEAVE_WAYLAND_HOTKEY_TEST") == "1"
)


def _load_control(name: str) -> dict:
    data = loads((_CONTROL_EXAMPLES / name).read_bytes())
    assert isinstance(data, dict)
    return data


class ExecutionControlContractTests(unittest.TestCase):
    def test_emergency_status_uses_the_same_private_snapshot_in_both_protocols(self):
        service_result = "urn:deskweave:service:1#/$defs/emergency.status/properties/result"
        takeover_status = _load_control("emergency-status-takeover.json")
        for state, cleanup, takeover in (
            ("armed", "notRequired", False),
            ("locked", "notRequired", False),
            ("locked", "pending", False),
            ("locked", "pending", True),
            ("locked", "succeeded", False),
            ("locked", "failed", True),
            ("locked", "succeeded", True),
        ):
            with self.subTest(state=state, cleanup=cleanup, takeover=takeover):
                status = {
                    "state": state,
                    "generation": takeover_status["generation"],
                    "cleanup": cleanup,
                    "requiresManualTakeover": takeover,
                }
                self.assertEqual(validate_emergency_status_result(status), status)
                validate(service_result, status)

        for invalid in (
            {"state": "locked", "generation": 3, "cleanup": "pending"},
            {**takeover_status, "generation": 2**53},
            {**takeover_status, "leaseId": "lease-private"},
            {**takeover_status, "ownerWorkspace": "workspace-private"},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(DeskWeaveError):
                    validate_emergency_status_result(invalid)
                with self.assertRaises(DeskWeaveError):
                    validate(service_result, invalid)

    def test_local_emergency_unlock_contract_requires_a_signed_native_origin(self):
        request = _load_control("agent-emergency-takeover-complete.json")
        params = request["params"]
        proof = params["localProof"]
        claim_uri = "urn:deskweave:agent:1#/$defs/emergencyConfirmationClaim"
        register = _load_control("agent-emergency-confirmation.json")
        redeem = loads(proof["claim"])
        validate(claim_uri, register)
        validate(claim_uri, redeem)
        self.assertEqual(register["origin"], redeem["origin"])
        self.assertEqual(redeem["purpose"], request["method"])
        self.assertEqual(redeem["expectedGeneration"], params["expectedGeneration"])
        self.assertEqual(redeem["authorization"]["confirmationGrant"], params["confirmationGrant"])
        self.assertEqual(redeem["authorization"]["requestId"], request["id"])
        invalid_origin = {**redeem, "origin": {**redeem["origin"], "clientId": ""}}
        with self.assertRaises(DeskWeaveError):
            validate(claim_uri, invalid_origin)

        for protocol in ("agent", "service"):
            for method in ("emergency.rearm", "emergency.takeover.complete"):
                with self.subTest(protocol=protocol, method=method):
                    schema = f"urn:deskweave:{protocol}:1#/$defs/{method}/properties/params"
                    validate(schema, params)
                    for invalid in (
                        {key: value for key, value in params.items() if key != "localProof"},
                        {**params, "localProof": {**proof, "signature": proof["signature"][:-1]}},
                    ):
                        with self.assertRaises(DeskWeaveError):
                            validate(schema, invalid)

        mcp = loads((_ROOT / "contracts" / "mcp-catalog.json").read_bytes())
        self.assertIn(request["method"], mcp["authorization"]["localOnlyMethods"])
        self.assertNotIn(request["method"], {tool["method"] for tool in mcp["tools"]})

    def test_golden_pause_and_lease_snapshot_examples(self):
        for valid_pause in (
            "pause-held.json",
            "pause-idle.json",
            "pause-between-held-multitarget.json",
        ):
            with self.subTest(valid_pause=valid_pause):
                validate_pause_snapshot(_load_control(valid_pause))

        for invalid_pause in (
            "invalid-cursor-overflow.json",
            "invalid-held-digest.json",
            "invalid-pause-target-outside.json",
            "invalid-pause-target-null.json",
        ):
            with self.subTest(invalid_pause=invalid_pause):
                with self.assertRaises(DeskWeaveError) as caught:
                    validate_pause_snapshot(_load_control(invalid_pause))
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

        for valid_lease in (
            "lease-paused.json",
            "lease-uncertain.json",
            "lease-resumed.json",
        ):
            with self.subTest(valid_lease=valid_lease):
                validate_lease_snapshot(_load_control(valid_lease))

        for invalid_lease in (
            "invalid-paused-cleanup.json",
            "invalid-lease-generation.json",
        ):
            with self.subTest(invalid_lease=invalid_lease):
                with self.assertRaises(DeskWeaveError) as caught:
                    validate_lease_snapshot(_load_control(invalid_lease))
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_pause_timestamp_accepts_rfc3339_offsets_and_nanosecond_ordering(self):
        pause = _load_control("pause-idle.json")
        pause["createdAt"] = "2026-12-01t13:00:00.123456789123+01:00"
        pause["expiresAt"] = "2026-12-01t12:00:00.123456790123z"
        self.assertNotIn("暂停时间格式无效", pause_snapshot_errors(pause))
        self.assertNotIn("暂停期限没有覆盖创建时间", pause_snapshot_errors(pause))

        pause["expiresAt"] = "2026-12-01T12:00:00.123456789Z"
        self.assertIn("暂停期限没有覆盖创建时间", pause_snapshot_errors(pause))

        pause["createdAt"] = "2026-12-01T12:00:00.Z"
        self.assertIn("暂停时间格式无效", pause_snapshot_errors(pause))

    def test_golden_resume_plan_and_request_examples(self):
        for plan_file, ctx_file, expect_ok in (
            ("resume-plan-held.json", "context-held.json", True),
            ("resume-plan-idle.json", "context-idle.json", True),
            ("resume-between-held-multitarget.json", "context-between.json", True),
            ("invalid-plan-hash.json", "context-held.json", False),
            ("invalid-plan-expired.json", "context-expired.json", False),
            ("invalid-plan-epoch.json", "context-epoch.json", False),
            ("invalid-plan-generation.json", "context-generation.json", False),
            ("invalid-plan-consumed.json", "context-consumed.json", False),
            ("invalid-resume-target-substituted.json", "context-between.json", False),
            ("invalid-resume-target-outside.json", "context-between.json", False),
        ):
            with self.subTest(plan_file=plan_file):
                plan = _load_control(plan_file)
                ctx = _load_control(ctx_file)
                if expect_ok:
                    validate_resume_plan(plan, ctx)
                else:
                    with self.assertRaises(DeskWeaveError) as caught:
                        validate_resume_plan(plan, ctx)
                    self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

        plan_held = _load_control("resume-plan-held.json")
        ctx_held = _load_control("context-held.json")
        req_ctx = {
            **ctx_held,
            "resumePlan": plan_held,
            "registeredGrant": "confirm-resume-demo",
            "clientKind": "trustedHost",
        }
        valid_req = {
            "protocolVersion": "1.0",
            "kind": "request",
            "id": "req-resume-1",
            "session": "sess-1",
            "workspace": "ws-1",
            "method": "run.resume",
            "deadlineMs": 5000,
            "params": {
                "runId": plan_held["runId"],
                "expectedControlVersion": plan_held["controlVersion"],
                "resumePlanId": plan_held["planId"],
                "confirmationGrant": "confirm-resume-demo",
            },
        }
        validate_resume_request(valid_req, req_ctx)

        untrusted_ctx = {**req_ctx, "clientKind": "mcp"}
        with self.assertRaises(DeskWeaveError) as caught:
            validate_resume_request(valid_req, untrusted_ctx)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_segment_payload_hash_matches_golden_example_and_result_validators(self):
        seg_msg = loads((_MESSAGE_EXAMPLES / "agent-segment.json").read_bytes())
        assert isinstance(seg_msg, dict)
        params = seg_msg["params"]
        computed = compute_segment_payload_hash(params["targetToken"], params["operation"])
        self.assertEqual(computed, params["payloadHash"])
        self.assertEqual(
            computed,
            "f565b15740b77e732ab635467f04723d37164597e7ffec20424171ff77f24622",
        )

        tref = {"resourceId": "res-1", "sha256": "a" * 64}
        traj_op = {
            "id": "play",
            "title": "回放轨迹",
            "action": "input.trajectory",
            "params": {"target": "main", "trajectory": "stroke"},
            "on": {},
        }
        self.assertEqual(
            compute_segment_payload_hash("target-demo", traj_op, tref),
            digest(
                {
                    "targetToken": "target-demo",
                    "operation": traj_op,
                    "trajectorySha256": "a" * 64,
                }
            ),
        )

        validate_target_bind_result(
            {
                "targetToken": "target-1",
                "displayName": "Window 1",
                "kind": "window",
                "expiresAt": "2099-01-01T00:00:00Z",
            }
        )
        validate_lease_acquire_result(
            {
                "leaseId": "lease-1",
                "runId": "run-1",
                "generation": 1,
                "agentEpoch": "a" * 64,
                "expiresInMs": 2000,
            }
        )
        validate_lease_release_result({"generation": 2, "cleanup": "notRequired"})
        validate_segment_result(
            {
                "segmentId": "seg-1",
                "state": "sent",
                "cleanup": "notRequired",
                "agentEpoch": "a" * 64,
            }
        )

    def test_resume_confirmation_and_context_validation_negative_cases(self):
        plan_held = _load_control("resume-plan-held.json")
        ctx_held = _load_control("context-held.json")
        base_ctx = {
            **ctx_held,
            "resumePlan": plan_held,
            "registeredGrant": "confirm-resume-demo",
            "clientKind": "trustedHost",
        }
        base_req = {
            "protocolVersion": "1.0",
            "kind": "request",
            "id": "req-resume-neg",
            "session": "sess-1",
            "workspace": "ws-1",
            "method": "run.resume",
            "deadlineMs": 5000,
            "params": {
                "runId": plan_held["runId"],
                "expectedControlVersion": plan_held["controlVersion"],
                "resumePlanId": plan_held["planId"],
                "confirmationGrant": "confirm-resume-demo",
            },
        }

        ctx_none_grant = {**base_ctx, "registeredGrant": None}
        req_none_grant = {
            **base_req,
            "params": {**base_req["params"], "confirmationGrant": None},
        }
        # schema rejects None for confirmationGrant, and omission must also fail cleanly
        req_no_grant = {
            **base_req,
            "params": {
                "runId": plan_held["runId"],
                "expectedControlVersion": plan_held["controlVersion"],
                "resumePlanId": plan_held["planId"],
            },
        }
        for bad_req, bad_ctx in (
            (req_none_grant, ctx_none_grant),
            (base_req, ctx_none_grant),
            (req_no_grant, ctx_none_grant),
            (req_no_grant, {k: v for k, v in base_ctx.items() if k != "registeredGrant"}),
            (base_req, {k: v for k, v in base_ctx.items() if k != "registeredGrant"}),
            (base_req, {k: v for k, v in base_ctx.items() if k != "clientKind"}),
        ):
            with self.subTest(bad_req=bad_req["params"], has_reg="registeredGrant" in bad_ctx):
                with self.assertRaises(DeskWeaveError) as caught:
                    validate_resume_request(bad_req, bad_ctx)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertTrue(resume_request_errors(req_none_grant, ctx_none_grant))

        for field, bad_val in (
            ("controlVersion", True),
            ("currentTargets", "bad"),
            ("sameOriginalRequest", 1),
            ("clientKind", 123),
        ):
            with self.subTest(field=field, bad_val=bad_val):
                bad_ctx = {**base_ctx, field: bad_val}
                with self.assertRaises(DeskWeaveError) as caught:
                    validate_resume_plan(plan_held, bad_ctx)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_malformed_and_naive_timestamps_and_trajectory_ref_raise_deskweave_error(self):
        pause_held = _load_control("pause-held.json")
        plan_held = _load_control("resume-plan-held.json")
        ctx_held = _load_control("context-held.json")

        for bad_ts in (
            "not-a-time",
            "2026-10-29T02:00:00",
            "2026-02-30T00:00:00Z",
            "+2026-10-29T02:00:00Z",
        ):
            with self.subTest(bad_ts=bad_ts):
                bad_pause = {**pause_held, "createdAt": bad_ts}
                with self.assertRaises(DeskWeaveError) as c1:
                    validate_pause_snapshot(bad_pause)
                self.assertEqual(c1.exception.code, "INVALID_ARGUMENT")

                bad_plan = {**plan_held, "expiresAt": bad_ts}
                with self.assertRaises(DeskWeaveError) as c2:
                    validate_resume_plan(bad_plan, ctx_held)
                self.assertEqual(c2.exception.code, "INVALID_ARGUMENT")

                bad_ctx = {**ctx_held, "preparedAt": bad_ts}
                with self.assertRaises(DeskWeaveError) as c3:
                    validate_resume_plan(plan_held, bad_ctx)
                self.assertEqual(c3.exception.code, "INVALID_ARGUMENT")

                with self.assertRaises(DeskWeaveError) as c4:
                    validate_target_bind_result(
                        {
                            "targetToken": "target-1",
                            "displayName": "Window 1",
                            "kind": "window",
                            "expiresAt": bad_ts,
                        }
                    )
                self.assertEqual(c4.exception.code, "INVALID_ARGUMENT")

        traj_op = {
            "id": "play",
            "title": "回放轨迹",
            "action": "input.trajectory",
            "params": {"target": "main", "trajectory": "stroke"},
            "on": {},
        }
        for bad_ref in (
            {"resourceId": "", "sha256": "a" * 64},
            {"resourceId": 123, "sha256": "a" * 64},
            {"resourceId": "res\x001", "sha256": "a" * 64},
            {"resourceId": "res-1", "sha256": "A" * 64},
            {"resourceId": "res-1", "sha256": "a" * 63},
        ):
            with self.subTest(bad_ref=bad_ref):
                with self.assertRaises(DeskWeaveError) as caught:
                    compute_segment_payload_hash("target-demo", traj_op, bad_ref)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")


class DesktopLeaseAgentIntegrationTests(unittest.TestCase):
    def setUp(self):
        if not _BINARY.is_file() or not _SIGNER.is_file():
            if os.environ.get("DESKWEAVE_AGENT_TEST_REQUIRED") == "1":
                self.fail("缺少 Rust Desktop Agent 测试构建产物。")
            self.skipTest("尚未构建 Rust Desktop Agent 测试二进制。")
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.runtime = self.root / "agent-runtime"
        # Authenticate the lease fixture and its Agent client on each frame.
        self.engine_installation = installation(
            component_paths=(Path(agent.__file__), Path(__file__))
        )
        self.local = self.stack.enter_context(
            ProcessBinding(os.getpid(), self.engine_installation, instance_epoch="engine-lease")
        )
        self.agent_installation = _agent_installation()
        self.stack.enter_context(patch.object(agent, "_runtime", self._runtime))
        scope = hashlib.sha256(os.fsencode(self.runtime)).hexdigest()
        self.stack.enter_context(patch.object(agent, "_scope", return_value=scope))
        self.authority = agent.AgentAuthority((self.local,), _SignatureRequest)
        self._wayland_backend: str | None = None
        if sys.platform == "linux":
            priv_dir = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="dw-wl-")))
            os.chmod(priv_dir, 0o700)
            wayland_path = priv_dir / "wayland-lease-0"
            wl_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            wl_sock.bind(str(wayland_path))
            wl_sock.listen(1)
            self.stack.callback(wl_sock.close)
            if _WAYLAND_HOTKEY_TEST:
                from tests.engine.wayland_hotkey_fixture import accept_display_probes

                self.stack.enter_context(accept_display_probes(wl_sock))
            self.stack.enter_context(patch.dict(os.environ, {}, clear=False))
            for key in (
                "DISPLAY",
                "XDG_SESSION_ID",
                "XDG_SESSION_TYPE",
                "XDG_RUNTIME_DIR",
                "WAYLAND_DISPLAY",
                "DBUS_SESSION_BUS_ADDRESS",
                "DESKWEAVE_WAYLAND_COMPOSITOR_SOCKET",
                "DESKWEAVE_WAYLAND_BACKEND",
            ):
                os.environ.pop(key, None)
            os.environ.update(
                {
                    "XDG_SESSION_TYPE": "wayland",
                    "XDG_RUNTIME_DIR": str(priv_dir),
                    "WAYLAND_DISPLAY": wayland_path.name,
                }
            )
            self._wayland_backend = "compositor"

    def _runtime(self, local):
        from deskweave.coordination.directory import runtime_directory

        return runtime_directory(local, self.runtime)

    def _start_native_hotkey_agent(self, workspace_id):
        with _agent_fixture_mode(self.agent_installation, "--test-native-emergency-hotkey"):
            return agent.AgentProcess(
                self.local,
                self.agent_installation,
                self.authority,
                workspace_id=workspace_id,
                idle_grace=0.1,
            )

    def _wait_for_hotkey_test(self, read, matches, *, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            value = read()
            self.assertLess(time.monotonic(), deadline, value)
            if matches(value):
                return value
            time.sleep(0.02)

    @staticmethod
    def _native_shortcut_status(client):
        return client.desktop_capabilities()["features"]["control.globalShortcut"]

    def _isolated_x11_display(self):
        from tests.engine.x11_hotkey_fixture import XvfbDisplay, write_authority

        authority = self.root / "X11 test authority"
        write_authority(authority)
        server = XvfbDisplay(authority)
        self.stack.callback(server.stop)
        server.start()
        self.stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "DISPLAY": server.display,
                    "XAUTHORITY": str(authority),
                    "XDG_SESSION_TYPE": "x11",
                    "WAYLAND_DISPLAY": "",
                },
            )
        )
        return server

    def _hotkey_ready(self, client, backend="linux-x11"):
        capabilities = self._wait_for_hotkey_test(
            client.desktop_capabilities,
            lambda caps: caps["features"]["control.globalShortcut"]["state"] == "available",
            timeout=10,
        )
        self.assertEqual(capabilities["backend"], backend)
        return capabilities

    def _hotkey_lease(
        self,
        client,
        *,
        grant="test-grant-win-a",
        segment_id="before-hotkey",
        expected="sent",
        prior_emergency_status=None,
    ):
        target = client.target_bind(grant)["targetToken"]
        try:
            acquired = client.lease_acquire("native-hotkey", [target], wait_ms=0)
        except DeskWeaveError as error:
            if prior_emergency_status is not None and error.code == "RESOURCE_DENIED":
                state, generation = prior_emergency_status
                if state == "locked":
                    self._macos_latch_failure = ("earlier-status-before-lease-acquire", generation)
                error.add_note(
                    "lease.acquire: earlier fixture emergency status "
                    f"state={state}, generation={generation}"
                )
            raise
        lease, generation = acquired["leaseId"], acquired["generation"]
        operation = {
            "id": "hold-shift",
            "title": "合成按键",
            "action": "keyboard.down",
            "params": {"target": "main", "key": "ShiftLeft"},
            "on": {},
        }
        result = client.segment_submit(lease, generation, segment_id, target, operation)
        self.assertEqual(result["state"], expected)
        return lease, generation, target, operation

    def _assert_emergency_lease(self, client, lease_info, emergency_generation):
        status = self._wait_for_hotkey_test(
            client.emergency_status,
            lambda item: item["state"] == "locked" and item["cleanup"] == "succeeded",
        )
        self.assertEqual(status["generation"], emergency_generation + 1)
        lease, generation, target, operation = lease_info
        terminal = client.lease_status(lease)
        self.assertEqual((terminal["state"], terminal["reason"]), ("released", "EMERGENCY_LOCKED"))
        with self.assertRaises(DeskWeaveError) as rejected:
            client.segment_submit(lease, generation, "after-hotkey", target, operation)
        self.assertEqual(rejected.exception.code, "RESOURCE_DENIED")
        return status

    def _assert_x11_hotkey_in_foreground(
        self, *, grab_keyboard=False, modifiers_held=False, ignore_locked_mod4=False
    ):
        display = self._isolated_x11_display()
        with display.connect() as front, ExitStack() as fixtures:
            window = front.focus_window()
            if ignore_locked_mod4:
                front.ignore_locked_mod4()
            if grab_keyboard:
                fixtures.enter_context(front.grab_keyboard(window))
            if modifiers_held:
                fixtures.enter_context(front.hold_shortcut_modifiers())
            client = fixtures.enter_context(
                self._start_native_hotkey_agent("x11-hotkey-foreground")
            )
            self.assertNotEqual(client.pid, os.getpid())
            ready = self._hotkey_ready(client)
            lease = self._hotkey_lease(client)
            before = client.emergency_status()
            self.assertEqual(before["state"], "armed")
            self.assertEqual(front.focused_window(), window)
            front.press_shortcut(caps_lock=not modifiers_held, modifiers_held=modifiers_held)
            self._assert_emergency_lease(client, lease, before["generation"])
            after = client.desktop_capabilities()
            self.assertEqual(after["features"]["control.globalShortcut"]["state"], "available")
            self.assertEqual(after["generation"], ready["generation"])
            self.assertEqual(front.focused_window(), window)

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_hotkey_stops_lease_from_another_window(self):
        self._assert_x11_hotkey_in_foreground()

    @contextmanager
    def _x11_rearm_host(self, *, during_sign=None):
        from contextlib import closing

        display = self._isolated_x11_display()
        claims = []

        def sign_local(claim, budget):
            claims.append(loads(claim))
            if during_sign is not None:
                during_sign(front, claims[-1]["authorization"]["kind"])
            return _SignatureRequest(claim, budget)

        authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=sign_local
        )
        with (
            display.connect() as front,
            closing(Engine(Workspace(self.root / "x11-host", create=True))) as engine,
        ):
            with _agent_fixture_mode(self.agent_installation, "--test-native-emergency-hotkey"):
                client = engine.start_desktop_agent(
                    self.local, self.agent_installation, authority, idle_grace=0.1
                )
            self.assertTrue(client.created)
            self._hotkey_ready(client)
            session = engine.open_session("x11-rearm-test", set(), local=True)
            armed = client.emergency_status()
            lease = self._hotkey_lease(client)
            front.focus_window(width=600, height=380)
            front.press_shortcut()
            locked = self._assert_emergency_lease(client, lease, armed["generation"])
            self.assertFalse(locked["requiresManualTakeover"])
            yield display, front, engine, session, client, claims, locked, lease

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_rearm_rejects_virtual_and_interrupted_prompts(self):
        from tests.engine.x11_rearm_fixture import PRESS, RELEASE, TO_ACCEPT, Mouse

        with self._x11_rearm_host() as (server, front, engine, session, client, claims, locked, _):
            generation = locked["generation"]

            def bind(xid):
                return engine.bind_x11_emergency_window(
                    session, xid, pointer_device="/dev/input/event0"
                )

            # Xvfb may own a verified host window, but it cannot establish a physical seat.
            xid = front.focused_window()
            with bind(xid) as window, self.assertRaises(DeskWeaveError) as denied:
                window.confirm_rearm(generation)
            self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
            with self.assertRaises(DeskWeaveError):
                bind(front.root)
            with bind(xid) as window, self.assertRaises(DeskWeaveError) as stale:
                window.confirm_rearm(generation + 1)
            self.assertEqual(stale.exception.code, "RESOURCE_DENIED")
            with server.foreign_window() as foreign:
                self.assertEqual(front.focused_window(), foreign)
                with self.assertRaises(DeskWeaveError) as wrong_owner:
                    bind(foreign)
                self.assertEqual(wrong_owner.exception.code, "RESOURCE_DENIED")
            for action in ("redirect", "offscreen"):
                with (
                    self.subTest(action=action),
                    server.connect() as compositor,
                    ExitStack() as stack,
                ):
                    xid = front.focus_window(
                        width=600, height=380, x=200 if action == "offscreen" else 0
                    )
                    if action == "redirect":
                        stack.enter_context(compositor.redirect(xid))
                    mouse = Mouse(TO_ACCEPT, PRESS, RELEASE)
                    with (
                        bind(xid) as window,
                        patch(
                            "deskweave.engine._x11_emergency.PhysicalPointer", return_value=mouse
                        ),
                        self.assertRaises(DeskWeaveError) as error,
                    ):
                        window.confirm_rearm(generation)
                    self.assertEqual(error.exception.code, "RESOURCE_DENIED")
                    self.assertTrue(mouse.closed)
                    self.assertEqual(client.emergency_status(), locked)
                    self.assertEqual(claims, [])
            for action, reason in (
                ("enter", "CANCELLED"),
                ("XTEST", "CANCELLED"),
                ("escape", "CANCELLED"),
                ("focus", "RESOURCE_DENIED"),
                ("cover", "RESOURCE_DENIED"),
            ):
                with self.subTest(action=action), server.connect() as other:
                    xid = front.focus_window(width=600, height=380)
                    if action == "escape":
                        front.move(32, 32)
                    else:
                        front.move(390, 240)
                    front.watch_input(xid)
                    # The fake X11 click lands inside the affirmative button. The separate
                    # mouse stays on cancel, even if its button edges coincide with XTEST.
                    inject = {
                        "XTEST": lambda: other.click(390, 240),
                        "escape": lambda: other.press_keys(0xFF1B),
                        "enter": lambda: other.press_keys(0xFF0D),
                        "focus": other.focus_window,
                        "cover": other.cover_prompt,
                    }[action]
                    mouse = Mouse(inject, PRESS, RELEASE)
                    with (
                        bind(xid) as window,
                        patch(
                            "deskweave.engine._x11_emergency.PhysicalPointer", return_value=mouse
                        ),
                        self.assertRaises(DeskWeaveError) as error,
                    ):
                        window.confirm_rearm(generation)
                    self.assertEqual(error.exception.code, reason)
                    self.assertNotIn(inject, mouse.frames)
                    self.assertTrue(window._native._child_focus)
                    self.assertFalse(window._native._entering_prompt)
                    if action == "focus":
                        self.assertNotEqual(front.focused_window(), xid)
                    self.assertEqual(front.take_input(xid), [])
                    self.assertTrue(mouse.closed)
                    self.assertEqual(client.emergency_status(), locked)
                    self.assertEqual(claims, [])

            # The native global shortcut must remain live in the modal child.
            xid = front.focus_window(width=600, height=380)
            with (
                bind(xid) as window,
                patch(
                    "deskweave.engine._x11_emergency.PhysicalPointer",
                    return_value=Mouse(front.press_shortcut, TO_ACCEPT, PRESS, RELEASE),
                ),
                self.assertRaises(DeskWeaveError),
            ):
                window.confirm_rearm(generation)
            after = self._wait_for_hotkey_test(
                client.emergency_status, lambda s: s["generation"] > generation
            )
            self.assertEqual(after["state"], "locked")
            self.assertEqual(claims, [])

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_rearm_keeps_held_input_out_of_the_host(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from tests.engine.x11_rearm_fixture import PRESS, RELEASE, TO_ACCEPT, Mouse

        def on_sign(_, kind):
            if kind == "redeem":
                begin()

        with self._x11_rearm_host(during_sign=on_sign) as (
            server,
            front,
            engine,
            session,
            client,
            claims,
            locked,
            _,
        ):
            generation = locked["generation"]
            for action in ("enter", "cover", "button", "stop"):
                with (
                    self.subTest(action=action),
                    server.connect() as other,
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    xid = front.focus_window(width=600, height=380)
                    front.watch_input(xid)
                    started = Event()
                    jobs = []
                    before = len(claims)

                    def hold(action=action, other=other, started=started):
                        edge = (
                            other.hold_button(1) if action == "button" else other.hold_key(0xFF0D)
                        )
                        with edge:
                            if action == "cover":
                                child = other.focused_window()
                                other.cover_prompt()
                                still_focused = other.focused_window()
                            started.set()
                            if action == "cover":
                                self.assertEqual(still_focused, child)
                            if action == "stop":
                                other.press_shortcut()
                            # Leave the press outstanding across several server round trips.
                            time.sleep(0.9 if action in ("enter", "cover") else 0.35)

                    def begin(pool=pool, hold=hold, jobs=jobs, started=started):
                        jobs.append(pool.submit(hold))
                        self.assertTrue(started.wait(3))

                    frames = (TO_ACCEPT, PRESS, RELEASE)
                    mouse = Mouse(*frames) if action == "button" else Mouse(begin, *frames)
                    with (
                        engine.bind_x11_emergency_window(
                            session, xid, pointer_device="/dev/input/event0"
                        ) as window,
                        patch(
                            "deskweave.engine._x11_emergency.PhysicalPointer", return_value=mouse
                        ),
                        self.assertRaises(DeskWeaveError),
                    ):
                        window.confirm_rearm(generation, timeout=5)
                    self.assertEqual(len(jobs), 1)
                    jobs[0].result(timeout=3)
                    self.assertEqual(front.take_input(xid), [])
                    self.assertTrue(mouse.closed)
                    self.assertEqual(
                        [claim["authorization"]["kind"] for claim in claims[before:]],
                        ["register", "redeem"] if action == "button" else [],
                    )
                    if action == "stop":
                        after = self._wait_for_hotkey_test(
                            client.emergency_status, lambda s: s["generation"] > generation
                        )
                        self.assertEqual(after["state"], "locked")
                    else:
                        self.assertEqual(client.emergency_status(), locked)

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_rearm_with_synthetic_mouse_preserves_receipts(self):
        with self._x11_rearm_host(during_sign=lambda front, _: front.click(390, 240)) as (
            _,
            front,
            engine,
            session,
            client,
            claims,
            locked,
            lease,
        ):
            self._assert_x11_rearm(
                front,
                client,
                locked,
                lease,
                bind=lambda xid: engine.bind_x11_emergency_window(
                    session, xid, pointer_device="/dev/input/event0"
                ),
                read_claims=lambda: claims,
                source={
                    "clientId": session.client_id,
                    "workspaceId": engine.workspace.id,
                    "sessionId": client.session,
                },
            )

    @contextmanager
    def _independent_x11_host(self):
        display = self._isolated_x11_display()
        with (
            display.connect() as front,
            self._signed_window_claims() as read_claims,
            ExitStack() as resources,
        ):
            host, coordinator, identity = self._open_emergency_host(
                resources, x11_emergency_window=True
            )
            observer = resources.enter_context(
                agent.AgentProcess(
                    self.local,
                    self.agent_installation,
                    self.authority,
                    workspace_id="x11-host-observer",
                )
            )
            self.assertFalse(observer.created)
            self.assertNotIn(observer.pid, (os.getpid(), host.peer.process_id))
            self._hotkey_ready(observer)
            armed = observer.emergency_status()
            lease = self._hotkey_lease(observer)
            front.focus_window(width=600, height=380)
            front.press_shortcut()
            locked = self._assert_emergency_lease(observer, lease, armed["generation"])
            self.assertFalse(locked["requiresManualTakeover"])
            self.assertEqual(host.emergency_status(agent_epoch=observer.epoch), locked)
            yield display, front, host, observer, locked, lease, read_claims, coordinator, identity

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归在独立 Xvfb 中核验跨进程原窗口和授权。")
    def test_independent_x11_host_rejects_invalid_confirmation(self):
        from deskweave.process import _wire as wire
        from deskweave.transport.protocol import ConnectionPolicy
        from tests.engine.x11_rearm_fixture import PRESS, RELEASE, TO_ACCEPT, Mouse

        with self._independent_x11_host() as (
            display,
            front,
            host,
            observer,
            locked,
            _,
            read_claims,
            coordinator,
            identity,
        ):
            generation = locked["generation"]

            def bind(xid):
                return host.bind_x11_emergency_window(xid, pointer_device="/dev/input/event0")

            xid = front.focused_window()
            with bind(xid) as window, self.assertRaises(DeskWeaveError) as denied:
                window.confirm_rearm(generation)
            self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
            with bind(xid) as window, self.assertRaises(DeskWeaveError) as stale:
                window.confirm_rearm(generation + 1)
            self.assertEqual(stale.exception.code, "RESOURCE_DENIED")
            with display.foreign_window() as foreign, self.assertRaises(DeskWeaveError) as wrong:
                bind(foreign)
            self.assertEqual(wrong.exception.code, "RESOURCE_DENIED")
            with coordinator.open(identity, host.grant) as other:
                credential = wire.credential(other.control._call("host.client", {}))

                def revise():
                    other.revise(
                        credential,
                        ConnectionPolicy(set(), local=True),
                        expected_version=1,
                        lifetime=60,
                    )

                for action, frames, reason in (
                    ("XTEST", (lambda: front.click(390, 240), PRESS, RELEASE), "CANCELLED"),
                    ("focus", (front.focus_window, TO_ACCEPT, PRESS, RELEASE), "RESOURCE_DENIED"),
                    ("authorization", (revise, TO_ACCEPT, PRESS, RELEASE), "ACCESS_DENIED"),
                ):
                    xid = front.focus_window(width=600, height=380)
                    mouse = Mouse(*frames)
                    with (
                        self.subTest(action=action),
                        bind(xid) as window,
                        patch(
                            "deskweave.engine._x11_emergency.PhysicalPointer", return_value=mouse
                        ),
                        self.assertRaises(DeskWeaveError) as rejected,
                    ):
                        window.confirm_rearm(generation)
                    self.assertEqual(rejected.exception.code, reason)
                    self.assertNotIn(frames[0], mouse.frames)
                    self.assertTrue(mouse.closed)
                    self.assertEqual(observer.emergency_status(), locked)
                    self.assertEqual(read_claims(), [])

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归在独立 Xvfb 中核验跨进程签名和回执。")
    def test_independent_x11_host_rearms_and_preserves_receipts(self):
        from deskweave.coordination.emergency import read_window_status
        from deskweave.process import _wire as wire

        with self._independent_x11_host() as (
            _,
            front,
            host,
            observer,
            locked,
            lease,
            read_claims,
            _,
            _,
        ):
            credential = wire.credential(host.control._call("host.client", {}))
            binding = read_window_status(host, observer.epoch, 10, None)["binding"]
            self.assertNotEqual(binding["agentSession"], observer.session)
            self._assert_x11_rearm(
                front,
                observer,
                locked,
                lease,
                bind=lambda xid: host.bind_x11_emergency_window(
                    xid, pointer_device="/dev/input/event0"
                ),
                read_claims=read_claims,
                source={
                    "clientId": credential.client_id,
                    "workspaceId": host.workspace,
                    "sessionId": binding["agentSession"],
                },
            )
            self.assertEqual(
                host.emergency_status(agent_epoch=observer.epoch), observer.emergency_status()
            )

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归在独立 Xvfb 中核验回执丢失后的状态查询。")
    def test_independent_x11_host_queries_original_agent_after_lost_receipt(self):
        from tests.engine.x11_rearm_fixture import PRESS, RELEASE, TO_ACCEPT, Mouse

        with (
            self._independent_x11_host() as (
                _,
                front,
                host,
                observer,
                locked,
                _,
                read_claims,
                coordinator,
                identity,
            ),
            coordinator.open(identity, host.grant) as caller,
        ):
            channel = caller.control._control
            receive = channel.receive
            lost = []

            def interrupt(*, budget):
                frame = receive(budget=budget)
                if frame.get("result", {}).get("state") == "armed":
                    lost.append(frame["result"])
                    raise DeskWeaveError("TRANSPORT_CLOSED", "测试回执已丢失。")
                return frame

            with (
                caller.bind_x11_emergency_window(
                    front.focused_window(), pointer_device="/dev/input/event0"
                ) as window,
                patch.object(channel, "receive", interrupt),
                patch(
                    "deskweave.engine._x11_emergency.PhysicalPointer",
                    return_value=Mouse(TO_ACCEPT, PRESS, RELEASE),
                ),
                self.assertRaises(DeskWeaveError) as failure,
            ):
                window.confirm_rearm(locked["generation"])
            self.assertEqual(
                (failure.exception.code, failure.exception.retry),
                ("EFFECT_UNCERTAIN", "afterQuery"),
            )
            self.assertEqual(lost, [{"state": "armed", "generation": locked["generation"] + 1}])
            epoch = failure.exception.details["agentEpoch"]
            self.assertEqual(epoch, observer.epoch)
            expected = {**lost[0], "cleanup": "notRequired", "requiresManualTakeover": False}
            self.assertEqual(host.emergency_status(agent_epoch=epoch), expected)
            self.assertEqual(observer.emergency_status(), expected)
            self.assertEqual(
                [c["authorization"]["kind"] for c in read_claims()], ["register", "redeem"]
            )

    def _assert_x11_rearm(self, front, client, locked, lease, *, bind, read_claims, source):
        from tests.engine.x11_rearm_fixture import PRESS, RELEASE, TO_ACCEPT, Mouse

        old, old_generation, target, operation = lease
        generation = locked["generation"]
        terminal = client.lease_status(old)
        digest = compute_segment_payload_hash(target, operation)
        receipt = client.segment_status("before-hotkey", digest)
        self.assertEqual(receipt["state"], "sent")
        xid = front.focused_window()
        front.watch_input(xid)
        front.press_keys(0xFF0D)
        front.click(390, 240)
        self.assertEqual(front.take_input(xid), [2, 3, 4, 5])
        mouse = Mouse(TO_ACCEPT, PRESS, RELEASE)
        with (
            bind(xid) as window,
            patch("deskweave.engine._x11_emergency.PhysicalPointer", return_value=mouse),
        ):
            result = window.confirm_rearm(generation)
            with self.assertRaises(DeskWeaveError):
                window.confirm_rearm(generation)
        self.assertTrue(mouse.closed)
        self.assertEqual(front.take_input(xid), [])
        self.assertFalse(mouse.frames)
        self.assertEqual(result, {"state": "armed", "generation": generation + 1})
        claims = read_claims()
        self.assertEqual(
            [claim["authorization"]["kind"] for claim in claims], ["register", "redeem"]
        )
        origin = claims[0]["origin"]
        self.assertTrue(origin["windowId"].startswith("x11:"))
        self.assertIn(f":{xid:08x}:", origin["windowId"])
        for claim in claims:
            self.assertEqual(claim["purpose"], "emergency.rearm")
            self.assertEqual(claim["expectedGeneration"], generation)
            self.assertEqual(
                claim["origin"],
                {
                    "windowId": origin["windowId"],
                    **source,
                    "agentEpoch": client.epoch,
                },
            )
        fresh = client.lease_acquire("after-x11-rearm", [target], wait_ms=0)
        try:
            self.assertNotEqual(fresh["leaseId"], old)
            with self.assertRaises(DeskWeaveError) as obsolete:
                client.segment_submit(old, old_generation, "old-after-x11", target, operation)
            self.assertEqual(obsolete.exception.code, "LEASE_EXPIRED")
            self.assertEqual(client.lease_status(old), terminal)
            self.assertEqual(client.segment_status("before-hotkey", digest), receipt)
        finally:
            client.lease_release(fresh["leaseId"], fresh["generation"])

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_takeover_rejects_held_and_unverified_input(self):
        self.authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=_SignatureRequest
        )
        display = self._isolated_x11_display()
        origin = {"window_id": "x11-takeover-window", "client_id": "x11-takeover-client"}
        with display.connect() as front, self._start_native_hotkey_agent("x11-takeover") as client:
            window = front.focus_window()
            self._hotkey_ready(client)
            clean = self._hotkey_lease(client)
            armed = client.emergency_status()
            front.press_shortcut()
            cleaned = self._assert_emergency_lease(client, clean, armed["generation"])
            self.assertFalse(cleaned["requiresManualTakeover"])
            generation = cleaned["generation"]
            rearm = "emergency.rearm"
            grant = client.register_emergency_confirmation(rearm, generation, **origin)
            self.assertEqual(
                client.redeem_emergency_confirmation(rearm, generation, grant, **origin),
                {"state": "armed", "generation": generation + 1},
            )

            target = client.target_bind("test-grant-x11-takeover-uncertain")["targetToken"]
            lease = client.lease_acquire("x11-takeover", [target], wait_ms=0)
            lease_id, operation = lease["leaseId"], clean[3]
            segment = "uncertain-down"
            receipt = client.segment_submit(
                lease_id, lease["generation"], segment, target, operation
            )
            self.assertEqual(receipt["state"], "uncertain")
            front.press_shortcut()
            locked = self._wait_for_hotkey_test(
                client.emergency_status,
                lambda s: s["state"] == "locked" and s["cleanup"] == "succeeded",
            )
            self.assertTrue(locked["requiresManualTakeover"])
            original_lease = client.lease_status(lease_id)
            self.assertEqual(original_lease["state"], "uncertain")
            payload_hash = compute_segment_payload_hash(target, operation)
            original_receipt = client.segment_status(segment, payload_hash)
            self.assertEqual(
                (original_receipt["state"], original_receipt["cleanup"]), ("uncertain", "succeeded")
            )
            generation = locked["generation"]
            purpose = "emergency.takeover.complete"
            grant = client.register_emergency_confirmation(purpose, generation, **origin)

            def assert_denied(code, message):
                with self.assertRaises(DeskWeaveError) as denied:
                    client.redeem_emergency_confirmation(purpose, generation, grant, **origin)
                self.assertEqual(denied.exception.code, code)
                self.assertIn(message, denied.exception.message)
                self.assertEqual(client.emergency_status(), locked)

            with ExitStack() as keys:
                keys.enter_context(front.hold_key(ord("a")))
                assert_denied("RESOURCE_DENIED", "按键仍按下")
                # Keep one input down throughout the handoff. Button 8 is outside the core mask.
                with front.hold_button(8):
                    keys.close()
                    assert_denied("RESOURCE_DENIED", "鼠标按钮仍按下")
            assert_denied("CAPABILITY_NOT_IMPLEMENTED", "同一时刻")
            self.assertEqual(front.focused_window(), window)
            rearm_grant = client.register_emergency_confirmation(rearm, generation, **origin)
            with self.assertRaises(DeskWeaveError) as blocked:
                client.redeem_emergency_confirmation(rearm, generation, rearm_grant, **origin)
            self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
            self.assertEqual(client.emergency_status(), locked)
            self.assertEqual(client.lease_status(lease_id), original_lease)
            self.assertEqual(client.segment_status(segment, payload_hash), original_receipt)

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_hotkey_stops_lease_during_foreground_keyboard_grab(self):
        self._assert_x11_hotkey_in_foreground(grab_keyboard=True, ignore_locked_mod4=True)

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_hotkey_recognizes_modifiers_held_before_listener_start(self):
        self._assert_x11_hotkey_in_foreground(grab_keyboard=True, modifiers_held=True)

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_hotkey_applies_ignore_lock_mods_to_initial_state(self):
        self._assert_x11_hotkey_in_foreground(
            grab_keyboard=True, modifiers_held=True, ignore_locked_mod4=True
        )

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_hotkey_conflict_blocks_admission_until_released(self):
        display = self._isolated_x11_display()
        with ExitStack() as fixtures:
            with display.connect() as occupied:
                occupied.reserve_shortcut()
                client = fixtures.enter_context(
                    self._start_native_hotkey_agent("x11-hotkey-conflict")
                )
                denied = self._wait_for_hotkey_test(
                    lambda: self._native_shortcut_status(client),
                    lambda item: item["state"] == "denied",
                )
                self.assertEqual(denied["reason"], "BACKEND_UNAVAILABLE")
                with self.assertRaises(DeskWeaveError) as blocked:
                    client.lease_acquire("conflict", ["unbound-native-target"], wait_ms=0)
                self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
                self.assertIn("Ctrl+Alt+Pause 已被占用", str(blocked.exception))
            self._hotkey_ready(client)
            self.assertEqual(client.emergency_status()["state"], "armed")

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_hotkey_disconnect_revokes_lease_and_restores_only_shortcut(self):
        display = self._isolated_x11_display()
        with self._start_native_hotkey_agent("x11-hotkey-disconnect") as client:
            ready = self._hotkey_ready(client)
            lease = self._hotkey_lease(client)
            before = client.emergency_status()
            display.stop()
            locked = self._assert_emergency_lease(client, lease, before["generation"])
            lost = client.desktop_capabilities()
            self.assertGreater(lost["generation"], ready["generation"])
            shortcut = lost["features"]["control.globalShortcut"]
            self.assertEqual(
                (shortcut["state"], shortcut["reason"]), ("sessionUnavailable", "SESSION_INACTIVE")
            )
            with self.assertRaises(DeskWeaveError) as blocked:
                client.lease_acquire("disconnect", ["unbound-native-target"], wait_ms=0)
            self.assertEqual(blocked.exception.code, "SESSION_UNAVAILABLE")

            display.start()
            restored = self._hotkey_ready(client)
            self.assertGreater(restored["generation"], lost["generation"])
            self.assertEqual(client.emergency_status(), locked)
            with self.assertRaises(DeskWeaveError) as still_locked:
                client.lease_acquire("restored", [lease[2]], wait_ms=0)
            self.assertEqual(still_locked.exception.code, "RESOURCE_DENIED")
            with display.connect() as front:
                front.focus_window()
                front.press_shortcut()
                self._wait_for_hotkey_test(
                    client.emergency_status,
                    lambda item: item["generation"] == locked["generation"] + 1,
                )

    @unittest.skipUnless(_X11_HOTKEY_TEST, "此回归使用独立的 Xvfb 显示。")
    def test_x11_native_hotkey_reports_session_authorization_failure(self):
        from tests.engine.x11_hotkey_fixture import write_authority

        self._isolated_x11_display()
        wrong_authority = self.root / "wrong authority"
        write_authority(wrong_authority)
        fifo = self.root / "authority pipe"
        os.mkfifo(fifo, 0o600)
        for path in (wrong_authority, fifo):
            with self.subTest(file=path.name):
                with (
                    patch.dict(os.environ, {"XAUTHORITY": str(path)}),
                    self._start_native_hotkey_agent("x11-hotkey-authorization") as client,
                ):
                    process = client._process
                    denied = self._wait_for_hotkey_test(
                        lambda: self._native_shortcut_status(client),
                        lambda item: item["state"] == "denied",
                    )
                    self.assertEqual(denied["reason"], "PERMISSION_DENIED")
                    with self.assertRaises(DeskWeaveError) as blocked:
                        client.lease_acquire("authorization", ["unbound-native-target"], wait_ms=0)
                    self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
                    self.assertIn("X11 会话授权失败", str(blocked.exception))
                self.assertEqual(process.wait(timeout=5), 0)

    def _assert_no_portal_reprompt(self, change, binds):
        first = change("stats")
        self.assertEqual(first["binds"], binds)
        observed = self._wait_for_hotkey_test(
            lambda: change("stats"), lambda stats: stats["lists"] >= first["lists"] + 2
        )
        self.assertEqual(observed["binds"], binds)
        return observed

    def _check_portal_initial_failure(self, client, change, mode, state, reason, message):
        def try_lease():
            with self.assertRaises(DeskWeaveError) as blocked:
                client.lease_acquire("unavailable", ["unbound-native-target"], wait_ms=0)
            self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
            return str(blocked.exception)

        self._wait_for_hotkey_test(
            lambda: self._native_shortcut_status(client),
            lambda feature: (feature["state"], feature["reason"]) == (state, reason),
        )
        self._wait_for_hotkey_test(try_lease, lambda text: message in text)
        if mode == "temporary":
            # Repair the same backend without an external grant or a new bus owner.
            change("repair")
        else:
            observed = self._assert_no_portal_reprompt(change, 1)
            expected = "Ctrl+Alt+F9" if mode == "cancel-saved" else None
            self.assertEqual(observed["trigger"], expected)
            change("grant")

        self._hotkey_ready(client, "linux-wayland-portal")
        restored = change("stats")
        self.assertTrue(restored["bound"])
        if mode in ("cancel", "cancel-saved", "not-allowed", "access-denied"):
            self.assertEqual(restored["binds"], 2)
            self.assertGreaterEqual(restored["sessions"], 2)
        if mode != "temporary":
            self.assertEqual(restored["trigger"], "Alt+F10")
        before = client.emergency_status()
        self.assertEqual(before["state"], "armed")
        lease = self._hotkey_lease(client)
        change("activate")
        self._assert_emergency_lease(client, lease, before["generation"])

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归使用私有 D-Bus 和 Portal 故障夹具。")
    def test_wayland_portal_denial_and_empty_binding_keep_lease_closed(self):
        from tests.engine.wayland_hotkey_fixture import fault_portal, private_bus

        for mode, state, reason, message in (
            ("cancel", "permissionRequired", "PERMISSION_MISSING", "已取消"),
            ("cancel-saved", "permissionRequired", "PERMISSION_MISSING", "已取消"),
            ("not-allowed", "denied", "PERMISSION_DENIED", "拒绝"),
            ("access-denied", "denied", "PERMISSION_DENIED", "拒绝"),
            ("empty", "denied", "PERMISSION_DENIED", "未绑定"),
            ("temporary", "denied", "BACKEND_UNAVAILABLE", "未能完成"),
        ):
            with (
                self.subTest(mode=mode),
                private_bus(self.root) as bus,
                fault_portal(bus, mode) as change,
            ):
                with self._start_native_hotkey_agent("portal-permission") as client:
                    process = client._process
                    self._check_portal_initial_failure(client, change, mode, state, reason, message)
                self.assertEqual(process.wait(timeout=5), 0)

    def _check_portal_local_retry(self, client, change, close_mode):
        import signal

        process = client._process
        self.assertEqual(process.pid, client.pid)
        self._hotkey_ready(client, "linux-wayland-portal")
        before = client.emergency_status()
        lease = self._hotkey_lease(client)
        change(close_mode)
        locked = self._assert_emergency_lease(client, lease, before["generation"])
        self._wait_for_hotkey_test(lambda: change("stats"), lambda stats: stats["binds"] == 2)
        unchanged = change("repair")
        cancelled = close_mode == "cancel-on-close"
        self.assertEqual(unchanged["trigger"], "Ctrl+Alt+F9" if cancelled else None)
        self._assert_no_portal_reprompt(change, 2)
        state = self._native_shortcut_status(client)
        expected = (
            ("permissionRequired", "PERMISSION_MISSING")
            if cancelled
            else ("denied", "PERMISSION_DENIED")
        )
        self.assertEqual((state["state"], state["reason"]), expected)

        bind_count = 2
        if cancelled:
            change("hold-next")
            process.send_signal(signal.SIGUSR1)
            pending = self._wait_for_hotkey_test(
                lambda: change("stats"), lambda stats: stats["pending"]
            )
            bind_count += 1
            self.assertEqual(pending["binds"], bind_count)
            process.send_signal(signal.SIGUSR1)
            self.assertEqual(client.emergency_status(), locked)
            self.assertTrue(change("stats")["pending"])
            change("cancel-pending")
            self._assert_no_portal_reprompt(change, bind_count)

        process.send_signal(signal.SIGUSR1)
        self._hotkey_ready(client, "linux-wayland-portal")
        process.send_signal(signal.SIGUSR1)  # An already active binding needs no new request.
        recovered = self._assert_no_portal_reprompt(change, bind_count + 1)
        self.assertTrue(recovered["bound"])
        self.assertEqual(client.emergency_status(), locked)
        with self.assertRaises(DeskWeaveError) as blocked:
            client.lease_acquire("after-user-retry", [lease[2]], wait_ms=0)
        self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
        change("activate")
        self._wait_for_hotkey_test(
            client.emergency_status, lambda status: status["generation"] == locked["generation"] + 1
        )

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归仅向隔离会话的测试 Agent 发送重试信号。")
    def test_wayland_portal_explicit_retry_rebinds_once_and_preserves_lock(self):
        from tests.engine.wayland_hotkey_fixture import fault_portal, private_bus

        for close_mode in ("cancel-on-close", "deny-on-close"):
            with (
                self.subTest(failure=close_mode),
                private_bus(self.root) as bus,
                fault_portal(bus, "ready") as change,
            ):
                with self._start_native_hotkey_agent("portal-user-retry") as client:
                    process = client._process
                    self._check_portal_local_retry(client, change, close_mode)
                self.assertEqual(process.wait(timeout=5), 0)

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归使用私有 D-Bus 和 Portal 故障夹具。")
    def test_wayland_portal_withdrawal_and_session_close_revoke_the_lease(self):
        from tests.engine.wayland_hotkey_fixture import fault_portal, private_bus

        for failure in ("withdraw", "close", "fail-list"):
            with (
                self.subTest(failure=failure),
                private_bus(self.root) as bus,
                fault_portal(bus, "ready") as change,
            ):
                with self._start_native_hotkey_agent("portal-loss") as client:
                    process = client._process
                    ready = self._hotkey_ready(client, "linux-wayland-portal")
                    initial = change("stats")
                    self.assertTrue(initial["bound"])
                    change("unrelated")
                    before = client.emergency_status()
                    self.assertEqual(before["state"], "armed")
                    lease = self._hotkey_lease(client)
                    change(failure)
                    locked = self._assert_emergency_lease(client, lease, before["generation"])
                    if failure == "withdraw":
                        lost = client.desktop_capabilities()
                        self.assertGreater(lost["generation"], ready["generation"])
                        self.assertEqual(
                            lost["features"]["control.globalShortcut"]["state"], "denied"
                        )
                        change("grant")
                    elif failure == "fail-list":
                        change("repair")
                    self._hotkey_ready(client, "linux-wayland-portal")
                    restored = change("stats")
                    self.assertTrue(restored["bound"])
                    if failure == "close":
                        self.assertGreater(restored["sessions"], initial["sessions"])
                    if restored["sessions"] != initial["sessions"]:
                        self.assertGreater(restored["binds"], initial["binds"])
                    self.assertEqual(client.emergency_status(), locked)
                    with self.assertRaises(DeskWeaveError) as blocked:
                        client.lease_acquire("restored", [lease[2]], wait_ms=0)
                    self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
                    change("activate")
                    self._wait_for_hotkey_test(
                        client.emergency_status,
                        lambda item, prev=locked["generation"]: item["generation"] == prev + 1,
                    )
                self.assertEqual(process.wait(timeout=5), 0)

    def _confirm_kde_hotkey(self, client):
        from tests.engine import wayland_hotkey_fixture as desktop

        subprocess.run(
            ["/usr/bin/python3", "-I", desktop.__file__, "confirm"], check=True, timeout=25
        )
        self._hotkey_ready(client, "linux-wayland-portal")

    def _assert_kde_shortcut(self, client, display, function_key):
        from tests.engine.wayland_hotkey_fixture import focused_wayland_target

        ready = self._hotkey_ready(client, "linux-wayland-portal")
        with display.connect() as keyboard, focused_wayland_target(keyboard) as check_marker:
            before = client.emergency_status()
            self.assertEqual(before["state"], "armed")
            check_marker("a")
            lease = self._hotkey_lease(client)
            keyboard.press_keys(0xFFE3, 0xFFE1, function_key)  # Left Control and Left Shift.
            self._assert_emergency_lease(client, lease, before["generation"])
            check_marker("b")
        self.assertEqual(client.desktop_capabilities()["generation"], ready["generation"])

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归使用私有 KWin、Portal 和 Wayland 窗口。")
    def test_wayland_portal_hotkey_stops_lease_from_another_window(self):
        from tests.engine.wayland_hotkey_fixture import kwin_portal

        with (
            kwin_portal(self.root, via_wrapper=True) as display,
            self._start_native_hotkey_agent("kde-key") as client,
        ):
            self._confirm_kde_hotkey(client)
            self._assert_kde_shortcut(client, display, 0xFFC6)  # F9

    @contextmanager
    def _kde_rearm_host(self):
        import json
        from contextlib import closing

        from tests.engine.kde_rearm_fixture import kwin_plugins
        from tests.engine.wayland_hotkey_fixture import kwin_portal

        claims = []

        def sign_local(claim, budget):
            claims.append(loads(claim))
            return _SignatureRequest(claim, budget)

        authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=sign_local
        )
        plugin = "deskweave_kde_rearm"
        with (
            kwin_portal(
                self.root, via_wrapper=True, rearm_stage=_ROOT / "target/kwin-rearm-stage"
            ) as display,
            closing(Engine(Workspace(self.root / "kde-host", create=True))) as engine,
        ):
            self.assertIn(plugin, json.loads(kwin_plugins("get-property", "LoadedPlugins"))["data"])
            with _agent_fixture_mode(self.agent_installation, "--test-native-emergency-hotkey"):
                client = engine.start_desktop_agent(
                    self.local,
                    self.agent_installation,
                    authority,
                    idle_grace=0.1,
                    wayland_backend="portal",
                )
            self.assertTrue(client.created)
            self._confirm_kde_hotkey(client)
            session = engine.open_session("kde-rearm-test", set(), local=True)
            yield display, engine, session, client, claims

    @contextmanager
    def _signed_window_claims(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as signed:
            signed.bind(str(self.root / "signed-rearm"))
            signed.setblocking(False)

            def read_claims():
                claims = []
                while True:
                    try:
                        claims.append(loads(signed.recv(4096)))
                    except BlockingIOError:
                        return claims

            yield read_claims

    @contextmanager
    def _independent_kde_host(self):
        from tests.engine.wayland_hotkey_fixture import kwin_portal

        # Start the independent Engine first. Only its authorized provider may launch the
        # fixture Agent. The test process observes that Agent through a second connection.
        with (
            kwin_portal(
                self.root, via_wrapper=True, rearm_stage=_ROOT / "target/kwin-rearm-stage"
            ) as display,
            self._signed_window_claims() as read_claims,
            ExitStack() as resources,
        ):
            host, _, _ = self._open_emergency_host(resources, kde_emergency_window=True)
            observer = resources.enter_context(
                agent.AgentProcess(
                    self.local,
                    self.agent_installation,
                    self.authority,
                    workspace_id="kde-host-observer",
                    wayland_backend="portal",
                )
            )
            self.assertFalse(observer.created)
            self.assertNotIn(observer.pid, (os.getpid(), host.peer.process_id))
            self._confirm_kde_hotkey(observer)
            self.assertEqual(
                host.emergency_status(agent_epoch=observer.epoch), observer.emergency_status()
            )
            yield display, host, observer, read_claims

    def _check_kde_prompt_refusals(self, display, client, locked, focus, bind):
        from tests.engine.kde_rearm_fixture import interact_with_prompt

        generation = locked["generation"]
        for label, code in (
            (None, "RESOURCE_DENIED"),
            ("取消", "CANCELLED"),
            ("解除急停", "RESOURCE_DENIED"),
        ):
            with self.subTest(button=label):
                focus()
                with (
                    bind() as window,
                    interact_with_prompt(display, generation, click=label),
                    self.assertRaises(DeskWeaveError) as denied,
                ):
                    window.confirm_rearm(generation, timeout=20)
                self.assertEqual(denied.exception.code, code)
                self.assertEqual(client.emergency_status(), locked)

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归仅在私有 KWin 中验证独立窗口宿主。")
    def test_independent_kde_host_rejects_untrusted_confirmation(self):
        from deskweave.process import _wire as wire
        from deskweave.transport.protocol import ConnectionPolicy
        from tests.engine.kde_rearm_fixture import foreground_window
        from tests.engine.wayland_hotkey_fixture import focused_wayland_target

        with self._independent_kde_host() as (display, host, client, read_claims):
            with display.connect() as keyboard, focused_wayland_target(keyboard) as marker:
                marker("a")
                with self.assertRaises(DeskWeaveError) as foreign:
                    host.bind_kde_emergency_window()
                self.assertEqual(foreign.exception.code, "RESOURCE_DENIED")

            with display.connect() as keyboard, foreground_window("KDE window host") as focus:
                armed = client.emergency_status()
                lease = self._hotkey_lease(client)
                keyboard.press_keys(0xFFE3, 0xFFE1, 0xFFC6)
                locked = self._assert_emergency_lease(client, lease, armed["generation"])
                generation = locked["generation"]
                terminal = client.lease_status(lease[0])
                with host.bind_kde_emergency_window() as window:
                    self.assertEqual(window.status(), locked)
                    with self.assertRaises(DeskWeaveError) as stale:
                        window.confirm_rearm(generation - 1)
                    self.assertEqual(stale.exception.code, "RESOURCE_DENIED")
                    with foreground_window("KDE replacement window"):
                        with self.assertRaises(DeskWeaveError) as changed:
                            window.confirm_rearm(generation)
                        self.assertEqual(changed.exception.code, "RESOURCE_DENIED")

                self._check_kde_prompt_refusals(
                    display, client, locked, focus, host.bind_kde_emergency_window
                )

                focus()
                with host.bind_kde_emergency_window() as window:
                    credential = wire.credential(host.control._call("host.client", {}))
                    host.revise(
                        credential,
                        ConnectionPolicy(set(), local=True),
                        expected_version=1,
                        lifetime=60,
                    )
                    with self.assertRaises(DeskWeaveError) as revised:
                        window.confirm_rearm(generation)
                    self.assertEqual(revised.exception.code, "ACCESS_DENIED")
                self.assertEqual(client.emergency_status(), locked)
                self.assertEqual(client.lease_status(lease[0]), terminal)
                self.assertEqual(read_claims(), [])

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归在隔离的 KWin 中加载本地确认组件。")
    def test_kde_native_rearm_rejects_virtual_input_and_preserves_locked_agent(self):
        import json

        from tests.engine.kde_rearm_fixture import (
            check_covered_prompt,
            check_peer_lifetimes,
            check_rejected_window_peers,
            foreground_window,
            kwin_plugins,
        )
        from tests.engine.wayland_hotkey_fixture import focused_wayland_target

        plugin = "deskweave_kde_rearm"
        with self._kde_rearm_host() as (display, engine, session, client, claims):
            with display.connect() as keyboard, focused_wayland_target(keyboard) as marker:
                marker("a")
                with self.assertRaises(DeskWeaveError) as foreign:
                    engine.bind_kde_emergency_window(session)
                self.assertEqual(foreign.exception.code, "RESOURCE_DENIED")
                check_rejected_window_peers()
            with display.connect() as keyboard, foreground_window("DeskWeave host") as focus_host:
                check_peer_lifetimes()
                focus_host()
                armed = client.emergency_status()
                lease = self._hotkey_lease(client)
                keyboard.press_keys(0xFFE3, 0xFFE1, 0xFFC6)  # Ctrl+Shift+F9 on the private output.
                locked = self._assert_emergency_lease(client, lease, armed["generation"])
                generation = locked["generation"]
                terminal = client.lease_status(lease[0])
                check_covered_prompt(generation)
                with engine.bind_kde_emergency_window(session) as window:
                    with self.assertRaises(DeskWeaveError) as stale:
                        window.confirm_rearm(generation - 1)
                    self.assertEqual(stale.exception.code, "RESOURCE_DENIED")

                    with foreground_window("DeskWeave second window"):
                        with self.assertRaises(DeskWeaveError) as changed:
                            window.confirm_rearm(generation)
                        self.assertEqual(changed.exception.code, "RESOURCE_DENIED")
                self._check_kde_prompt_refusals(
                    display,
                    client,
                    locked,
                    focus_host,
                    lambda: engine.bind_kde_emergency_window(session),
                )

                kwin_plugins("call", "UnloadPlugin", "s", plugin)
                self.assertNotIn(
                    plugin, json.loads(kwin_plugins("get-property", "LoadedPlugins"))["data"]
                )
                focus_host()
                with self.assertRaises(DeskWeaveError) as missing:
                    engine.bind_kde_emergency_window(session)
                self.assertEqual(missing.exception.code, "CAPABILITY_NOT_IMPLEMENTED")
                self.assertEqual(client.emergency_status(), locked)
                self.assertEqual(client.lease_status(lease[0]), terminal)
                self.assertEqual(claims, [])

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归使用隔离 KWin 和启用测试签名的 Agent。")
    def test_kde_native_rearm_with_synthetic_confirmation_rearms_and_admits_new_lease(self):
        with self._kde_rearm_host() as (display, engine, session, client, claims):
            self._assert_kde_synthetic_rearm(
                display,
                client,
                bind=lambda: engine.bind_kde_emergency_window(session),
                read_claims=lambda: claims,
                source={
                    "clientId": session.client_id,
                    "workspaceId": engine.workspace.id,
                    "sessionId": client.session,
                },
            )

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归在私有 KWin 中核验跨进程确认与签名。")
    def test_independent_kde_host_rearms_with_synthetic_confirmation(self):
        from deskweave.coordination.emergency import read_window_status
        from deskweave.process import _wire as wire

        with self._independent_kde_host() as (display, host, client, read_claims):
            credential = wire.credential(host.control._call("host.client", {}))
            binding = read_window_status(host, client.epoch, 10, None)["binding"]
            self.assertNotEqual(binding["agentSession"], client.session)
            self._assert_kde_synthetic_rearm(
                display,
                client,
                bind=host.bind_kde_emergency_window,
                read_claims=read_claims,
                source={
                    "clientId": credential.client_id,
                    "workspaceId": host.workspace,
                    "sessionId": binding["agentSession"],
                },
            )
            self.assertEqual(
                host.emergency_status(agent_epoch=client.epoch), client.emergency_status()
            )

    def _assert_kde_synthetic_rearm(self, display, client, *, bind, read_claims, source):
        from tests.engine.kde_rearm_fixture import foreground_window

        with display.connect() as keyboard, foreground_window("DeskWeave synthetic rearm host"):
            armed = client.emergency_status()
            segment = "before-synthetic-kde-rearm"
            lease = self._hotkey_lease(client, segment_id=segment)
            old_id, old_generation, target, operation = lease
            keyboard.press_keys(0xFFE3, 0xFFE1, 0xFFC6)
            locked = self._assert_emergency_lease(client, lease, armed["generation"])
            generation = locked["generation"]
            terminal = client.lease_status(old_id)
            payload_hash = compute_segment_payload_hash(target, operation)
            receipt = client.segment_status(segment, payload_hash)
            self.assertEqual(receipt["state"], "sent")
            self.assertFalse(locked["requiresManualTakeover"])

            with bind() as window:
                native = window._native
                exchange = native.exchange
                confirm = f"CONFIRM {generation}".encode("ascii")
                requests = []

                def synthetic_observation(request, budget, checkpoint=None):
                    requests.append(request)
                    if request == confirm:
                        checkpoint()
                        budget.check_time()
                        return f"CONFIRMED {generation}".encode("ascii")
                    self.assertEqual(request, b"CHECK")
                    return exchange(request, budget, checkpoint)

                # BIND already used the real KWin socket. Each CHECK below uses it again.
                with patch.object(native, "exchange", side_effect=synthetic_observation):
                    result = window.confirm_rearm(generation)
                self.assertEqual(requests.count(confirm), 1)
                index = requests.index(confirm)
                self.assertIn(b"CHECK", requests[:index])
                self.assertIn(b"CHECK", requests[index + 1 :])
                origin = {"windowId": native.window_id, "agentEpoch": client.epoch, **source}

            self.assertEqual(result, {"state": "armed", "generation": generation + 1})
            self.assertEqual(
                client.emergency_status(),
                {**result, "cleanup": "notRequired", "requiresManualTakeover": False},
            )
            claims = read_claims()
            self.assertEqual(
                [claim["authorization"]["kind"] for claim in claims], ["register", "redeem"]
            )
            for claim in claims:
                self.assertEqual(claim["purpose"], "emergency.rearm")
                self.assertEqual(claim["expectedGeneration"], generation)
                self.assertEqual(claim["origin"], origin)
            fresh = client.lease_acquire("after-synthetic-kde-rearm", [target], wait_ms=0)
            try:
                self.assertNotEqual(fresh["leaseId"], old_id)
                with self.assertRaises(DeskWeaveError) as obsolete:
                    client.segment_submit(
                        old_id, old_generation, "expired-kde-input", target, operation
                    )
                self.assertEqual(obsolete.exception.code, "LEASE_EXPIRED")
                self.assertEqual(client.lease_status(old_id), terminal)
                self.assertEqual(client.segment_status(segment, payload_hash), receipt)
            finally:
                client.lease_release(fresh["leaseId"], fresh["generation"])

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归在隔离的 KWin 和 KDE Portal 中核验接管。")
    def test_wayland_takeover_reads_kwin_modifiers_and_preserves_uncertain_lease(self):
        from tests.engine.wayland_hotkey_fixture import focused_wayland_target, kwin_portal

        self.authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=_SignatureRequest
        )
        origin = {"window_id": "kde-takeover-window", "client_id": "kde-takeover-client"}
        with (
            kwin_portal(self.root, via_wrapper=True) as display,
            self._start_native_hotkey_agent("kde-takeover") as client,
        ):
            self._confirm_kde_hotkey(client)
            with display.connect() as keyboard, focused_wayland_target(keyboard) as check_marker:
                check_marker("a")
                armed = client.emergency_status()
                clean = self._hotkey_lease(client)
                shortcut = (0xFFE3, 0xFFE1, 0xFFC6)  # Control, Shift, F9 on the nested display.
                keyboard.press_keys(*shortcut)
                locked = self._assert_emergency_lease(client, clean, armed["generation"])
                generation = locked["generation"]
                rearm = "emergency.rearm"
                grant = client.register_emergency_confirmation(rearm, generation, **origin)
                self.assertEqual(
                    client.redeem_emergency_confirmation(rearm, generation, grant, **origin),
                    {"state": "armed", "generation": generation + 1},
                )

                segment = "uncertain-wayland-down"
                lease, _, target, operation = self._hotkey_lease(
                    client,
                    grant="test-grant-takeover-uncertain",
                    segment_id=segment,
                    expected="uncertain",
                )
                keyboard.press_keys(*shortcut)
                locked = self._wait_for_hotkey_test(
                    client.emergency_status,
                    lambda s: s["state"] == "locked" and s["cleanup"] == "succeeded",
                )
                self.assertTrue(locked["requiresManualTakeover"])
                self.assertEqual(locked["generation"], generation + 2)
                generation = locked["generation"]
                original = client.lease_status(lease)
                payload_hash = compute_segment_payload_hash(target, operation)
                receipt = client.segment_status(segment, payload_hash)
                self.assertEqual(original["state"], "uncertain")
                self.assertEqual((receipt["state"], receipt["cleanup"]), ("uncertain", "succeeded"))
                takeover = "emergency.takeover.complete"
                grant = client.register_emergency_confirmation(takeover, generation, **origin)

                def observe():
                    with self.assertRaises(DeskWeaveError) as failure:
                        client.redeem_emergency_confirmation(takeover, generation, grant, **origin)
                    return failure.exception.code, failure.exception.message

                with keyboard.hold_key(0xFFE1):
                    self._wait_for_hotkey_test(
                        observe, lambda e: e[0] == "RESOURCE_DENIED" and "修饰键仍按下" in e[1]
                    )
                with keyboard.hold_button(8):
                    self._wait_for_hotkey_test(
                        observe,
                        lambda e: e[0] == "CAPABILITY_NOT_IMPLEMENTED" and "同一时刻" in e[1],
                    )
                self.assertEqual(observe()[0], "CAPABILITY_NOT_IMPLEMENTED")
                grant = client.register_emergency_confirmation(rearm, generation, **origin)
                with self.assertRaises(DeskWeaveError) as blocked:
                    client.redeem_emergency_confirmation(rearm, generation, grant, **origin)
                self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
                self.assertEqual(client.emergency_status(), locked)
                self.assertEqual(client.lease_status(lease), original)
                self.assertEqual(client.segment_status(segment, payload_hash), receipt)
                check_marker("b")

    @unittest.skipUnless(_WAYLAND_HOTKEY_TEST, "此回归使用私有 KWin 和已保存的系统快捷键。")
    def test_wayland_portal_honors_user_rebinding_after_restart(self):
        from tests.engine.wayland_hotkey_fixture import change_kde_shortcut_to_f10, kwin_portal

        for launcher in ("direct", "wrapper"):
            root = self.root / launcher
            root.mkdir(mode=0o700)
            runtime = root / "agent"
            scope = hashlib.sha256(os.fsencode(runtime)).hexdigest()
            with (
                self.subTest(launcher=launcher),
                patch.object(self, "runtime", runtime),
                patch.object(agent, "_scope", return_value=scope),
                kwin_portal(root, via_wrapper=launcher == "wrapper") as display,
            ):
                with self._start_native_hotkey_agent("kde-settings") as first:
                    self._confirm_kde_hotkey(first)
                    change_kde_shortcut_to_f10()
                    first_process = first._process
                self.assertEqual(first_process.wait(timeout=5), 0)
                with self._start_native_hotkey_agent("kde-restart") as second:
                    self._assert_kde_shortcut(second, display, 0xFFC7)  # F10
                    second_process = second._process
                self.assertEqual(second_process.wait(timeout=5), 0)

    @unittest.skipUnless(
        sys.platform == "win32" and os.environ.get("DESKWEAVE_WINDOWS_HOTKEY_TEST") == "1",
        "此回归需要前台 Windows 测试窗口和空闲的 Ctrl+Alt+Pause 组合键。",
    )
    def test_windows_native_hotkey_stops_lease_from_another_window(self):
        import ctypes

        from tests.engine.windows_input_fixture import (
            Input,
            Keyboard,
            Payload,
            foreground_fixture,
            input_api,
        )

        user = input_api()

        def start_fixture():
            return self._start_native_hotkey_agent("windows-hotkey-fixture")

        wait_for = self._wait_for_hotkey_test
        shortcut = self._native_shortcut_status

        for key in (0x13, 0x03):  # VK_PAUSE and VK_CANCEL (Break)
            with self.subTest(occupied_key=key):
                if not user.RegisterHotKey(None, 1, 0x0003, key):
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    with start_fixture() as occupied:
                        occupied_process = occupied._process
                        status = wait_for(
                            lambda: shortcut(occupied), lambda item: item["state"] == "denied"
                        )
                        self.assertEqual(status["reason"], "BACKEND_UNAVAILABLE")
                        self.assertEqual(occupied.emergency_status()["state"], "armed")
                        with self.assertRaises(DeskWeaveError) as rejected:
                            occupied.lease_acquire("occupied-hotkey", ["unbound-native"], wait_ms=0)
                        self.assertEqual(rejected.exception.code, "RESOURCE_DENIED")
                        self.assertIn("Ctrl+Alt+Pause 已被占用", rejected.exception.message)
                        if key == 0x03:
                            # A conflict on Break must also relinquish the Pause registration.
                            self.assertTrue(user.RegisterHotKey(None, 2, 0x0003, 0x13))
                            self.assertTrue(user.UnregisterHotKey(None, 2))
                    self.assertEqual(occupied_process.wait(timeout=5), 0)
                finally:
                    self.assertTrue(user.UnregisterHotKey(None, 1))

        _, target_window, foreground_window = foreground_fixture(self, user, "DeskWeave 急停测试")

        def send_chord(key, scan, flags):
            modifiers = ((0x11, 0, 0), (0x12, 0, 0))
            chord = (*modifiers, (key, scan, flags))
            events = [Keyboard(vk, code, mode) for vk, code, mode in chord]
            releases = [Keyboard(vk, code, mode | 2) for vk, code, mode in reversed(chord)]
            inputs = (Input * 6)(
                *(Input(1, Payload(keyboard=event)) for event in events + releases)
            )
            self.assertEqual(foreground_window(), target_window)
            self.assertFalse(
                any(
                    user.GetAsyncKeyState(vk) & 0x8000
                    for vk in (0x10, 0x11, 0x12, 0x13, 0x5B, 0x5C)
                )
            )
            count = user.SendInput(len(inputs), inputs, ctypes.sizeof(Input))
            if 0 < count < len(inputs):
                keyups = (Input * 3)(*(Input(1, Payload(keyboard=event)) for event in releases))
                user.SendInput(len(keyups), keyups, ctypes.sizeof(Input))
            self.assertEqual(count, len(inputs))

        # Windows uses the extended scan code E0 46 for the physical Ctrl+Pause chord.
        for key, scan, flags in ((0x13, 0, 0), (0, 0x46, 0x0009)):
            with self.subTest(key=key, scan=scan):
                with start_fixture() as client:
                    process = client._process
                    self.assertNotEqual(client.pid, os.getpid())
                    wait_for(lambda: shortcut(client), lambda item: item["state"] == "available")
                    target = client.target_bind("test-grant-win-a")["targetToken"]
                    acquire = client.lease_acquire("windows-hotkey", [target], wait_ms=0)
                    lease, generation = acquire["leaseId"], acquire["generation"]
                    operation = {
                        "id": "hold-shift",
                        "title": "合成按键",
                        "action": "keyboard.down",
                        "params": {"target": "main", "key": "ShiftLeft"},
                        "on": {},
                    }
                    receipt = client.segment_submit(
                        lease, generation, "before-hotkey", target, operation
                    )
                    self.assertEqual(receipt["state"], "sent")
                    send_chord(key, scan, flags)

                    status = wait_for(
                        client.emergency_status,
                        lambda item: item["state"] == "locked" and item["cleanup"] != "pending",
                    )
                    self.assertEqual(status["cleanup"], "succeeded")
                    status = client.lease_status(lease)
                    self.assertEqual(
                        (status["state"], status["reason"]), ("released", "EMERGENCY_LOCKED")
                    )
                    with self.assertRaises(DeskWeaveError) as rejected:
                        client.segment_submit(lease, generation, "after-hotkey", target, operation)
                    self.assertEqual(rejected.exception.code, "RESOURCE_DENIED")
                self.assertEqual(process.wait(timeout=5), 0)

    @unittest.skipUnless(
        sys.platform == "win32" and os.environ.get("DESKWEAVE_WINDOWS_TAKEOVER_TEST") == "ci",
        "此回归需显式启用独立 Windows 会话中的前台输入测试。",
    )
    def test_windows_native_takeover_rejects_held_and_unverified_input(self):
        import ctypes
        from ctypes import wintypes

        from tests.engine.windows_input_fixture import (
            Input,
            Keyboard,
            Mouse,
            Payload,
            foreground_fixture,
            input_api,
            native_test_binary,
        )

        native_tests = native_test_binary(_ROOT)
        user = input_api()
        window, hwnd, foreground = foreground_fixture(self, user, "DeskWeave 人工接管测试")
        key_events = []
        window.bind("<KeyPress-F8>", lambda _event: key_events.append("down"))
        window.bind("<KeyRelease-F8>", lambda _event: key_events.append("up"))
        x = window.winfo_rootx() + window.winfo_width() // 2
        y = window.winfo_rooty() + window.winfo_height() // 2
        self.assertTrue(user.SetCursorPos(x, y))

        def assert_target():
            point = wintypes.POINT()
            self.assertEqual(foreground(), hwnd)
            self.assertTrue(user.GetCursorPos(ctypes.byref(point)))
            self.assertEqual(user.GetAncestor(user.WindowFromPoint(point), 2), hwnd)

        assert_target()
        test = "takeover::tests::check_cross_process_access_in_disposable_child"
        with subprocess.Popen(
            [native_tests, "--exact", test, "--ignored", "--nocapture"],
            env={
                **os.environ,
                "DESKWEAVE_TAKEOVER_TEST_PARENT": str(os.getpid()),
                "DESKWEAVE_TAKEOVER_TEST_WINDOW": str(hwnd),
            },
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as child:
            deadline = time.monotonic() + 15
            try:
                while child.poll() is None:
                    window.update()
                    self.assertLess(time.monotonic(), deadline, test)
                    time.sleep(0.002)
            finally:
                if child.poll() is None:
                    child.kill()
            output, _ = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, output)
            self.assertIn("1 passed", output)

        self.authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=_SignatureRequest
        )
        wait_for = self._wait_for_hotkey_test
        with self._start_native_hotkey_agent("windows-takeover") as client:
            self.assertNotEqual(client.pid, os.getpid())
            wait_for(
                lambda: self._native_shortcut_status(client), lambda s: s["state"] == "available"
            )
            origin = {"window_id": "takeover-test-window", "client_id": "takeover-test-client"}
            operation = {
                "id": "held-key",
                "title": "合成按键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": "ShiftLeft"},
                "on": {},
            }
            clean_target = client.target_bind("test-grant-win-a")["targetToken"]
            clean_lease = client.lease_acquire("windows-rearm", [clean_target], wait_ms=0)
            sent = client.segment_submit(
                clean_lease["leaseId"],
                clean_lease["generation"],
                "clean-down",
                clean_target,
                operation,
            )
            self.assertEqual(sent["state"], "sent")
            clean_generation = client.call("emergency.stop", {})["generation"]
            cleaned = wait_for(
                client.emergency_status, lambda status: status["cleanup"] == "succeeded"
            )
            self.assertFalse(cleaned["requiresManualTakeover"])
            rearm = "emergency.rearm"
            rearm_grant = client.register_emergency_confirmation(rearm, clean_generation, **origin)
            self.assertEqual(
                client.redeem_emergency_confirmation(
                    rearm, clean_generation, rearm_grant, **origin
                ),
                {"state": "armed", "generation": clean_generation + 1},
            )
            self.assertEqual(client.lease_status(clean_lease["leaseId"])["state"], "released")

            target = client.target_bind("test-grant-win-takeover-uncertain")["targetToken"]
            lease = client.lease_acquire("windows-takeover", [target], wait_ms=0)
            receipt = client.segment_submit(
                lease["leaseId"], lease["generation"], "down", target, operation
            )
            self.assertEqual(receipt["state"], "uncertain")
            generation = client.call("emergency.stop", {})["generation"]
            locked = wait_for(
                client.emergency_status, lambda status: status["requiresManualTakeover"]
            )
            self.assertEqual(locked["state"], "locked")
            self.assertEqual(locked["cleanup"], "succeeded")
            payload_hash = compute_segment_payload_hash(target, operation)
            original = client.segment_status("down", payload_hash)
            self.assertEqual((original["state"], original["cleanup"]), ("uncertain", "succeeded"))

            purpose = "emergency.takeover.complete"
            grant = client.register_emergency_confirmation(purpose, generation, **origin)

            def complete():
                return client.redeem_emergency_confirmation(purpose, generation, grant, **origin)

            def keyboard(flags):
                return Input(1, Payload(keyboard=Keyboard(0x77, 0, flags)))  # F8

            def button(flags, data=0):
                return Input(0, Payload(mouse=Mouse(0, 0, data, flags)))

            for vk, down, up in (
                (0x77, keyboard(0), keyboard(2)),
                (0x01, button(0x02), button(0x04)),
                (0x02, button(0x08), button(0x10)),
                (0x04, button(0x20), button(0x40)),
                (0x05, button(0x80, 1), button(0x100, 1)),
                (0x06, button(0x80, 2), button(0x100, 2)),
            ):
                with self.subTest(vk=vk):
                    assert_target()
                    self.assertGreaterEqual(user.GetAsyncKeyState(vk), 0)
                    self.assertEqual(user.SendInput(1, ctypes.byref(down), ctypes.sizeof(Input)), 1)
                    try:
                        wait_for(lambda vk=vk: user.GetAsyncKeyState(vk), lambda state: state < 0)
                        with self.assertRaises(DeskWeaveError) as held:
                            complete()
                        self.assertEqual(held.exception.code, "RESOURCE_DENIED")
                        self.assertIn("仍有按键或鼠标按钮按下", held.exception.message)
                        self.assertEqual(client.emergency_status(), locked)
                    finally:
                        self.assertEqual(
                            user.SendInput(1, ctypes.byref(up), ctypes.sizeof(Input)), 1
                        )
                    wait_for(lambda vk=vk: user.GetAsyncKeyState(vk), lambda state: state >= 0)
                    assert_target()
            self.assertGreaterEqual(len(key_events), 2)
            self.assertTrue(all(event == "down" for event in key_events[:-1]))
            self.assertEqual(key_events[-1], "up")
            with self.assertRaises(DeskWeaveError) as unverified:
                complete()
            self.assertEqual(unverified.exception.code, "CAPABILITY_NOT_IMPLEMENTED")
            self.assertIn("无法确认全部输入已释放", unverified.exception.message)
            self.assertEqual(client.emergency_status(), locked)
            self.assertEqual(client.lease_status(lease["leaseId"])["state"], "uncertain")
            self.assertEqual(client.segment_status("down", payload_hash), original)

            rearm_grant = client.register_emergency_confirmation(rearm, generation, **origin)
            with self.assertRaises(DeskWeaveError) as blocked:
                client.redeem_emergency_confirmation(rearm, generation, rearm_grant, **origin)
            self.assertEqual(blocked.exception.code, "RESOURCE_DENIED")
            self.assertEqual(client.emergency_status(), locked)

    def _rearm_host(self, *, native=False):
        fixture = "--test-emergency-desktop"
        if native:
            self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true")
            self.assertEqual(os.environ.get("RUNNER_ENVIRONMENT"), "github-hosted")
            fixture = "--test-native-emergency-hotkey"
        engine = Engine(Workspace(self.root / "windows-host", create=True))
        native_process = None

        def close_host():
            try:
                engine.close()
            finally:
                if native_process is not None:
                    # The next private Agent needs the same Windows session hotkey.
                    self.assertEqual(native_process.wait(timeout=10), 0)

        self.stack.callback(close_host)
        claims = []

        def sign_local(claim, budget):
            claims.append(loads(claim))
            return _SignatureRequest(claim, budget)

        authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=sign_local
        )
        with _agent_fixture_mode(self.agent_installation, fixture):
            client = engine.start_desktop_agent(
                self.local, self.agent_installation, authority, idle_grace=0.1
            )
        self.assertNotEqual(client.pid, os.getpid())
        if native:
            self.assertTrue(client.created)
            native_process = client._process
            self.assertIsNotNone(native_process)
            self._wait_for_hotkey_test(
                lambda: self._native_shortcut_status(client),
                lambda status: status["state"] == "available",
            )
        session = engine.open_session("windows-rearm-test", set(), local=True)
        return engine, session, client, claims

    def _assert_synthetic_window_rearm(self, engine, session, client, claims, locked):
        generation = locked["generation"]
        native = Mock(window_id="synthetic-local-window")

        def relock(expected_generation, checkpoint):
            checkpoint()
            self.assertEqual(expected_generation, generation)
            self.assertEqual(client.call("emergency.stop", {})["generation"], generation + 1)
            return True

        with (
            patch("deskweave.engine.emergency._bind_native_window", return_value=native),
            engine.bind_windows_emergency_window(session, 123) as window,
        ):
            native.confirm_rearm.side_effect = relock
            with self.assertRaises(DeskWeaveError) as stale:
                window.confirm_rearm(generation)
            self.assertEqual(stale.exception.code, "RESOURCE_DENIED")
            generation += 1
            self.assertEqual(client.emergency_status(), {**locked, "generation": generation})
            self.assertEqual(claims, [])

            native.confirm_rearm.side_effect = None
            native.confirm_rearm.return_value = True
            armed = window.confirm_rearm(generation)
        self.assertEqual(armed, {"state": "armed", "generation": generation + 1})
        self.assertEqual(
            client.emergency_status(),
            {**armed, "cleanup": "notRequired", "requiresManualTakeover": False},
        )
        self.assertEqual([c["authorization"]["kind"] for c in claims], ["register", "redeem"])
        for claim in claims:
            self.assertEqual(claim["purpose"], "emergency.rearm")
            self.assertEqual(claim["expectedGeneration"], generation)
            self.assertEqual(
                claim["origin"],
                {
                    "windowId": native.window_id,
                    "clientId": session.client_id,
                    "workspaceId": engine.workspace.id,
                    "sessionId": client.session,
                    "agentEpoch": client.epoch,
                },
            )

    def test_synthetic_window_rearms_only_for_confirmed_generation(self):
        engine, session, client, claims = self._rearm_host()
        client.call("emergency.stop", {})
        self._assert_synthetic_window_rearm(
            engine, session, client, claims, client.emergency_status()
        )

    def test_rearm_revalidates_at_native_lock_and_first_write(self):
        engine, _, client, claims = self._rearm_host()
        generation = client.call("emergency.stop", {})["generation"]
        locked = client.emergency_status()
        channel = client._channel
        original_lock, original_write = channel._write_lock, channel._raw.write

        def check_stage(stage, purpose):
            session = engine.open_session(f"{stage}-{purpose}", set(), local=True)
            native = Mock(window_id="write-test-window")
            native.confirm_rearm.return_value = True
            claims.clear()
            revoked = []

            def revoke():
                engine.revoke_client(session.client_id)
                revoked.append(stage)

            def acquire(*args, **kwargs):
                got = original_lock.acquire(*args, **kwargs)
                if (
                    got
                    and stage == "lock"
                    and claims
                    and claims[-1]["authorization"]["kind"] == purpose
                ):
                    revoke()
                return got

            def write(data, budget):
                if stage == "write" and claims and claims[-1]["authorization"]["kind"] == purpose:
                    frame = loads(data[4:])
                    if purpose == "register":
                        self.assertEqual(frame["kind"], "agent.confirmation.register")
                    else:
                        self.assertEqual(frame["method"], "emergency.rearm")
                    revoke()
                return original_write(data, budget)

            with (
                patch("deskweave.engine.emergency._bind_native_window", return_value=native),
                engine.bind_windows_emergency_window(session, 123) as window,
                patch.object(
                    channel, "_write_lock", Mock(acquire=acquire, release=original_lock.release)
                ),
                patch.object(channel._raw, "write", write),
            ):
                with self.assertRaises(DeskWeaveError) as refusal:
                    window.confirm_rearm(generation)
            self.assertEqual(revoked, [stage])
            self.assertEqual(refusal.exception.code, "ACCESS_DENIED")
            signed = ["register"] if purpose == "register" else ["register", "redeem"]
            self.assertEqual([c["authorization"]["kind"] for c in claims], signed)
            self.assertTrue(client.running)
            self.assertEqual(client.emergency_status(), locked)

        for stage in ("lock", "write"):
            for purpose in ("register", "redeem"):
                with self.subTest(stage=stage, purpose=purpose):
                    check_stage(stage, purpose)

    def test_rearm_without_a_receipt_after_submission_requires_status_query(self):
        engine, session, client, _ = self._rearm_host()
        observer = self.stack.enter_context(
            agent.AgentProcess(
                self.local,
                self.agent_installation,
                self.authority,
                workspace_id=engine.workspace.id,
                idle_grace=0.1,
            )
        )
        self.assertEqual(observer.pid, client.pid)
        self.assertNotEqual(observer.session, client.session)
        channel = client._channel
        write, receive = channel._raw.write, channel.receive
        native = Mock(window_id="receipt-test-window")
        native.confirm_rearm.return_value = True

        def check_lost_receipt(reason):
            generation = client.call("emergency.stop", {})["generation"]
            cancelled, release_reply = threading.Event(), threading.Event()
            request_id = None
            replies = []

            def record_request(data, budget):
                nonlocal request_id
                frame = loads(data[4:])
                if frame.get("method") == "emergency.rearm":
                    request_id = frame["id"]
                return write(data, budget)

            def withhold_receipt(**kwargs):
                frame = receive(**kwargs)
                if request_id is not None and frame.get("replyTo") == request_id:
                    replies.append(frame)
                    if reason == "lost":
                        raise DeskWeaveError("TRANSPORT_CLOSED", "合成断开连接。")
                    cancelled.set()
                    if not release_reply.wait(10):
                        raise TimeoutError("测试未释放已提交解除请求的回执。")
                return frame

            try:
                with (
                    patch("deskweave.engine.emergency._bind_native_window", return_value=native),
                    engine.bind_windows_emergency_window(session, 123) as window,
                    patch.object(channel._raw, "write", record_request),
                    patch.object(channel, "receive", withhold_receipt),
                    self.assertRaises(DeskWeaveError) as failure,
                ):
                    window.confirm_rearm(generation, cancel=cancelled)
            finally:
                release_reply.set()
            self.assertEqual(
                (failure.exception.code, failure.exception.retry),
                ("EFFECT_UNCERTAIN", "afterQuery"),
            )
            self.assertIn("emergency.status", failure.exception.message)
            armed = {"state": "armed", "generation": generation + 1}
            self.assertEqual([frame.get("result") for frame in replies], [armed])
            self.assertEqual(
                observer.emergency_status(),
                {**armed, "cleanup": "notRequired", "requiresManualTakeover": False},
            )
            if reason == "cancelled":
                self.assertEqual(client.emergency_status(), observer.emergency_status())

        for reason in ("cancelled", "lost"):
            with self.subTest(reason=reason):
                check_lost_receipt(reason)

    def test_ordinary_rpc_finishes_partial_frame_after_caller_cancel(self):
        _, _, client, _ = self._rearm_host()
        channel = client._channel
        write, receive = channel._raw.write, channel.receive
        cancel, release_reply = threading.Event(), threading.Event()
        chunks = []
        expected = []

        def split_frame(data, budget):
            if not chunks:
                expected.append(data)
                count = write(data[:3], budget)
                chunks.append(data[:count])
                cancel.set()
                return count
            count = write(data, budget)
            chunks.append(data[:count])
            return count

        def hold_reply(**kwargs):
            frame = receive(**kwargs)
            if not release_reply.wait(10):
                raise TimeoutError("测试未释放原请求回执。")
            return frame

        try:
            with (
                patch.object(channel._raw, "write", split_frame),
                patch.object(channel, "receive", hold_reply),
                self.assertRaises(DeskWeaveError) as cancelled,
            ):
                client.emergency_status(cancel=cancel)
        finally:
            release_reply.set()
        self.assertEqual(cancelled.exception.code, "CANCELLED")
        self.assertGreaterEqual(len(chunks), 2)
        self.assertEqual(expected, [b"".join(chunks)])
        self.assertEqual(client.emergency_status()["state"], "armed")

    def _open_emergency_host(self, stack, **role):
        from examples.engine.process import development_launch

        from deskweave.coordination import StartupAuthority, WorkspaceCoordinator, WorkspaceIdentity
        from deskweave.transport.protocol import ConnectionPolicy

        provider = (
            Path(__file__).parent / "desktop_provider" / "deskweave_desktop_agent_provider.py"
        )
        launch = development_launch((provider,))
        identity = stack.enter_context(
            WorkspaceIdentity(self.root / "window-workspace", create=True)
        )
        startup = StartupAuthority(identity, launch.installation)
        grant = startup.register_host(
            self.local,
            ConnectionPolicy(set(), local=True),
            lifetime=180,
            manager=True,
            **role,
        )
        coordinator = stack.enter_context(
            WorkspaceCoordinator(launch, self.local, directory=self.root / "coord", idle_grace=0.2)
        )
        host = coordinator.open(identity, grant, plan=startup.seal(), create=True)

        def finish():
            host.close()
            self.assertEqual(host.control.wait(30), 0, host.control.diagnostics)
            if role.get("macos_emergency_window"):
                self._macos_latch_host_closed = True

        stack.callback(finish)
        self.assertTrue(host.created)
        self.assertNotEqual(host.peer.process_id, os.getpid())
        return host, coordinator, identity

    def _independent_windows_host(self):
        from tests.engine.desktop_provider.deskweave_desktop_agent_provider import (
            configure_desktop_agent,
        )

        # Both Engines derive their isolated Agent scope from a resolved workspace,
        # including when the test runner supplies an 8.3 alias for its temp directory.
        owner_workspace = Workspace(self.root / "observer-workspace", create=True)
        self.stack.callback(owner_workspace.close)
        installation, authority = self.stack.enter_context(
            configure_desktop_agent(self.local, owner_workspace)
        )
        observer = self.stack.enter_context(
            agent.AgentProcess(
                self.local, installation, authority, workspace_id=owner_workspace.id, idle_grace=0.1
            )
        )
        observer.call("emergency.stop", {})
        host, coordinator, identity = self._open_emergency_host(
            self.stack, windows_emergency_window=True
        )
        self.assertNotEqual(host.peer.process_id, observer.pid)
        self.assertEqual(
            host.emergency_status(agent_epoch=observer.epoch), observer.emergency_status()
        )
        return host, observer, coordinator, identity

    @unittest.skipUnless(sys.platform == "win32", "Windows 独立宿主确认")
    def test_independent_windows_host_rechecks_grant_window_and_generation(self):
        from deskweave.process import _wire as wire
        from deskweave.transport.protocol import ConnectionPolicy

        host, observer, coordinator, identity = self._independent_windows_host()
        other = self.stack.enter_context(coordinator.open(identity, host.grant))
        locked = observer.emergency_status()
        generation = locked["generation"]
        native = Mock(window_id="synthetic-owned-window")
        native.confirm_rearm.return_value = True
        with (
            patch("deskweave.engine.emergency._bind_native_window", return_value=native),
            host.bind_windows_emergency_window(123) as window,
        ):
            self.assertEqual(window.agent_epoch, observer.epoch)
            for window_id, sample in (
                ("window" + chr(0), generation),
                ("window", True),
                ("window", 2**53),
            ):
                with (
                    self.subTest(window_id=window_id, generation=sample),
                    self.assertRaises(DeskWeaveError) as invalid,
                ):
                    host.control._call(
                        "host.emergency.rearm",
                        {
                            "binding": window._binding,
                            "windowId": window_id,
                            "generation": sample,
                            "deadline": time.monotonic() + 30,
                        },
                    )
                self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")
            with self.assertRaises(DeskWeaveError) as stale:
                window.confirm_rearm(generation - 1)
            self.assertEqual(stale.exception.code, "RESOURCE_DENIED")
            native.confirm_rearm.assert_not_called()

            def change_foreground(confirmed_generation, checkpoint):
                self.assertEqual(confirmed_generation, generation)
                checkpoint()
                native.check_foreground.side_effect = DeskWeaveError(
                    "RESOURCE_DENIED", "测试窗口已失去前台。"
                )
                return True

            native.confirm_rearm.side_effect = change_foreground
            with self.assertRaises(DeskWeaveError) as lost:
                window.confirm_rearm(generation)
            self.assertEqual(lost.exception.code, "RESOURCE_DENIED")
            self.assertEqual(observer.emergency_status(), locked)

            native.check_foreground.side_effect = None
            native.confirm_rearm.side_effect = None
            self.assertEqual(
                window.confirm_rearm(generation), {"state": "armed", "generation": generation + 1}
            )
            self.assertEqual(window.status(), observer.emergency_status())

            generation = observer.call("emergency.stop", {})["generation"]
            locked = observer.emergency_status()
            credential = wire.credential(other.control._call("host.client", {}))

            def revise(confirmed_generation, checkpoint):
                checkpoint()
                other.revise(
                    credential, ConnectionPolicy(set(), local=True), expected_version=1, lifetime=60
                )
                return True

            native.confirm_rearm.side_effect = revise
            with self.assertRaises(DeskWeaveError) as revised:
                window.confirm_rearm(generation)
            self.assertEqual(revised.exception.code, "ACCESS_DENIED")
            self.assertEqual(observer.emergency_status(), locked)
            native.confirm_rearm.reset_mock()
            with self.assertRaises(DeskWeaveError) as replaced:
                window.confirm_rearm(generation)
            self.assertEqual(replaced.exception.code, "ACCESS_DENIED")
            native.confirm_rearm.assert_not_called()

            with self.assertRaises(DeskWeaveError) as original:
                host.emergency_status(agent_epoch="another-agent")
            self.assertEqual(original.exception.code, "SESSION_UNAVAILABLE")

        with (
            patch("deskweave.engine.emergency._bind_native_window", return_value=native),
            host.bind_windows_emergency_window(123) as fresh,
        ):

            def revoke(_generation, checkpoint):
                checkpoint()
                other.revoke_host(host.grant.binding.grant_id)
                return True

            native.confirm_rearm.side_effect = revoke
            with self.assertRaises(DeskWeaveError) as revoked:
                fresh.confirm_rearm(generation)
            self.assertNotEqual(revoked.exception.code, "EFFECT_UNCERTAIN")
            self.assertEqual(observer.emergency_status(), locked)

    @unittest.skipUnless(sys.platform == "win32", "Windows 独立宿主回执")
    def test_independent_windows_host_queries_original_agent_after_lost_receipt(self):
        recovery, observer, coordinator, identity = self._independent_windows_host()
        locked = observer.emergency_status()
        generation = locked["generation"]
        # Let the caller's own modal-window deadline expire, then use the surviving
        # authenticated host to verify that the Agent is still locked.
        expired = self.stack.enter_context(coordinator.open(identity, recovery.grant))
        native = Mock(window_id="isolated-expiry-window")

        def expire_prompt(_generation, checkpoint):
            with patch("time.monotonic", return_value=time.monotonic() + 61):
                checkpoint()
            self.fail("过期的窗口确认不得继续")

        native.confirm_rearm.side_effect = expire_prompt
        with (
            patch("deskweave.engine.emergency._bind_native_window", return_value=native),
            expired.bind_windows_emergency_window(123) as window,
            self.assertRaises(DeskWeaveError) as timed_out,
        ):
            window.confirm_rearm(generation, timeout=60)
        self.assertEqual(timed_out.exception.code, "DEADLINE_EXCEEDED")
        native.confirm_rearm.assert_called_once()
        self.assertEqual(recovery.emergency_status(agent_epoch=observer.epoch), locked)
        for stage in ("before-submit", "after-submit"):
            with self.subTest(stage=stage):
                caller = self.stack.enter_context(coordinator.open(identity, recovery.grant))
                native = Mock(window_id="isolated-receipt-window")
                native.confirm_rearm.return_value = True
                with (
                    patch("deskweave.engine.emergency._bind_native_window", return_value=native),
                    caller.bind_windows_emergency_window(123) as window,
                ):
                    channel = caller.control._control
                    receive = channel.receive
                    dropped = []

                    def lose_reply(*, budget, stage=stage, receive=receive, dropped=dropped):
                        frame = receive(budget=budget)
                        armed = frame.get("result", {}).get("state") == "armed"
                        if (
                            stage == "before-submit" and frame.get("windowCommand") == "submit"
                        ) or (stage == "after-submit" and armed):
                            dropped.append(stage)
                            raise DeskWeaveError("TRANSPORT_CLOSED", "测试控制连接已关闭。")
                        return frame

                    with (
                        patch.object(channel, "receive", lose_reply),
                        self.assertRaises(DeskWeaveError) as failure,
                    ):
                        window.confirm_rearm(generation)
                    self.assertEqual(dropped, [stage])
                    if stage == "before-submit":
                        self.assertEqual(failure.exception.code, "TRANSPORT_CLOSED")
                        self.assertEqual(observer.emergency_status(), locked)
                    else:
                        self.assertEqual(
                            (failure.exception.code, failure.exception.retry),
                            ("EFFECT_UNCERTAIN", "afterQuery"),
                        )
                        epoch = failure.exception.details["agentEpoch"]
                        self.assertEqual(epoch, observer.epoch)
                        self.assertEqual(
                            recovery.emergency_status(agent_epoch=epoch),
                            {**locked, "state": "armed", "generation": generation + 1},
                        )
                        self.assertEqual(
                            observer.emergency_status(),
                            recovery.emergency_status(agent_epoch=epoch),
                        )

    @unittest.skipUnless(_WINDOWS_REARM_TEST, "此回归使用专用 Windows CI 前台测试窗口。")
    def test_independent_windows_host_uses_native_confirmation_dialog(self):
        from deskweave.engine import _windows_emergency
        from tests.engine.windows_input_fixture import (
            drive_rearm_dialog,
            foreground_fixture,
            input_api,
        )

        self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true")
        self.assertEqual(os.environ.get("RUNNER_ENVIRONMENT"), "github-hosted")
        host, observer, _, _ = self._independent_windows_host()
        user = input_api()
        _, hwnd, _ = foreground_fixture(self, user, "DeskWeave 独立服务确认测试")
        locked = observer.emergency_status()
        with host.bind_windows_emergency_window(hwnd) as window:
            with drive_rearm_dialog(self, user, hwnd, button_id=1):
                with self.assertRaises(DeskWeaveError) as injected:
                    window.confirm_rearm(locked["generation"])
            self.assertEqual(injected.exception.code, "RESOURCE_DENIED")
            self.assertIn("输入来源", injected.exception.message)
            self.assertEqual(observer.emergency_status(), locked)
            with drive_rearm_dialog(self, user, hwnd, button_id=2):
                with self.assertRaises(DeskWeaveError) as cancelled:
                    window.confirm_rearm(locked["generation"])
            self.assertEqual(cancelled.exception.code, "CANCELLED")
            self.assertEqual(observer.emergency_status(), locked)
            with (
                patch.object(
                    _windows_emergency,
                    "GetCurrentInputMessageSource",
                    side_effect=self._synthetic_mouse_source,
                ),
                drive_rearm_dialog(self, user, hwnd, button_id=1),
            ):
                self.assertEqual(
                    window.confirm_rearm(locked["generation"]),
                    {"state": "armed", "generation": locked["generation"] + 1},
                )
            self.assertEqual(observer.emergency_status(), window.status())

    @staticmethod
    def _synthetic_mouse_source(source):
        source[:] = (2, 1)  # IMDT_MOUSE, IMO_HARDWARE
        return True

    @unittest.skipUnless(_WINDOWS_REARM_TEST, "此回归使用专用 Windows CI 前台测试窗口。")
    def test_windows_real_confirmation_button_rearms_with_synthetic_input_source(self):
        from deskweave.engine import _windows_emergency
        from tests.engine.windows_input_fixture import (
            drive_rearm_dialog,
            foreground_fixture,
            input_api,
        )

        engine, session, client, claims = self._rearm_host(native=True)
        user = input_api()
        _, hwnd, _ = foreground_fixture(self, user, "DeskWeave 原生按钮确认测试")
        previous_generation = client.emergency_status()["generation"]
        lease = self._hotkey_lease(client)
        client.call("emergency.stop", {})
        locked = self._assert_emergency_lease(client, lease, previous_generation)
        generation = locked["generation"]

        with engine.bind_windows_emergency_window(session, hwnd) as window:
            window_id = window._native.window_id
            with (
                patch.object(
                    _windows_emergency,
                    "GetCurrentInputMessageSource",
                    side_effect=self._synthetic_mouse_source,
                ) as read_source,
                drive_rearm_dialog(
                    self, user, hwnd, button_id=1, when_open=lambda: self.assertEqual(claims, [])
                ),
            ):
                armed = window.confirm_rearm(generation)
        self.assertGreaterEqual(read_source.call_count, 2)
        self.assertEqual(armed, {"state": "armed", "generation": generation + 1})
        self.assertEqual(
            client.emergency_status(),
            {**armed, "cleanup": "notRequired", "requiresManualTakeover": False},
        )
        self.assertEqual([c["authorization"]["kind"] for c in claims], ["register", "redeem"])
        for claim in claims:
            self.assertEqual(claim["origin"]["windowId"], window_id)
            self.assertEqual(claim["origin"]["clientId"], session.client_id)
            self.assertEqual(claim["expectedGeneration"], generation)
            self.assertEqual(claim["purpose"], "emergency.rearm")
        self.assertEqual(client.lease_status(lease[0])["state"], "released")
        new_lease = client.lease_acquire("after-native-confirmation", [lease[2]], wait_ms=0)
        self.assertNotEqual(new_lease["leaseId"], lease[0])
        client.lease_release(new_lease["leaseId"], new_lease["generation"])

    @unittest.skipUnless(_WINDOWS_REARM_TEST, "此回归使用专用 Windows CI 前台测试窗口。")
    def test_windows_native_confirmation_preserves_uncertain_lease(self):
        from tests.engine.windows_input_fixture import foreground_fixture, input_api

        engine, session, client, claims = self._rearm_host(native=True)
        _, hwnd, _ = foreground_fixture(self, input_api(), "DeskWeave 不确定租约测试")
        initial = client.emergency_status()
        previous = self._hotkey_lease(client)
        client.call("emergency.stop", {})
        locked = self._assert_emergency_lease(client, previous, initial["generation"])
        self._assert_synthetic_window_rearm(engine, session, client, claims, locked)
        self.assertEqual(client.lease_status(previous[0])["state"], "released")
        claims.clear()

        segment_id = "uncertain-after-rearm"
        lease, _, target, operation = self._hotkey_lease(
            client,
            grant="test-grant-win-takeover-uncertain",
            segment_id=segment_id,
            expected="uncertain",
        )
        generation = client.call("emergency.stop", {})["generation"]
        locked = self._wait_for_hotkey_test(
            client.emergency_status,
            lambda s: s["requiresManualTakeover"] and s["cleanup"] == "succeeded",
        )
        payload = compute_segment_payload_hash(target, operation)
        original = client.segment_status(segment_id, payload)
        self.assertEqual(original["state"], "uncertain")
        with engine.bind_windows_emergency_window(session, hwnd) as window:
            with self.assertRaises(DeskWeaveError) as refused:
                window.confirm_rearm(generation, timeout=6)
        self.assertEqual(refused.exception.code, "RESOURCE_DENIED")
        self.assertEqual(claims, [])
        self.assertEqual(client.emergency_status(), locked)
        self.assertEqual(client.lease_status(lease)["state"], "uncertain")
        self.assertEqual(client.segment_status(segment_id, payload), original)

    @unittest.skipUnless(_WINDOWS_REARM_TEST, "此回归使用专用 Windows CI 前台测试窗口。")
    def test_windows_native_confirmation_rejects_software_click_dismissal_and_focus_loss(self):
        from tests.engine.windows_input_fixture import (
            drive_rearm_dialog,
            foreground_fixture,
            input_api,
        )

        engine, session, client, claims = self._rearm_host(native=True)
        user = input_api()
        _, other, _ = foreground_fixture(self, user, "DeskWeave 第二个测试窗口")
        _, hwnd, _ = foreground_fixture(self, user, "DeskWeave 本地确认测试")
        generation = client.call("emergency.stop", {})["generation"]
        locked = client.emergency_status()
        cancel = threading.Event()
        with engine.bind_windows_emergency_window(session, hwnd) as window:
            for case, button_id, when_open, timeout, expected in (
                ("software affirmative click", 1, None, 15, "RESOURCE_DENIED"),
                ("cancel button", 2, None, 15, "CANCELLED"),
                ("cancel signal", None, cancel.set, 15, "CANCELLED"),
                ("timeout", None, None, 6, "DEADLINE_EXCEEDED"),
            ):
                with (
                    self.subTest(case=case),
                    drive_rearm_dialog(self, user, hwnd, button_id=button_id, when_open=when_open),
                ):
                    cancel.clear()
                    with self.assertRaises(DeskWeaveError) as refused:
                        window.confirm_rearm(generation, timeout=timeout, cancel=cancel)
                    self.assertEqual(refused.exception.code, expected)
                    if case == "software affirmative click":
                        self.assertIn("输入来源", refused.exception.message)
                    self.assertEqual(client.emergency_status(), locked)
                    self.assertEqual(claims, [])

            def switch_window():
                self.assertTrue(user.SetForegroundWindow(other))

            with drive_rearm_dialog(self, user, hwnd, when_open=switch_window):
                with self.assertRaises(DeskWeaveError) as inactive:
                    window.confirm_rearm(locked["generation"], timeout=15)
            self.assertEqual(inactive.exception.code, "RESOURCE_DENIED")
            self.assertEqual(client.emergency_status(), locked)
            self.assertEqual(claims, [])

    def _require_macos_hotkey_session(self):
        import ctypes

        core = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        core.CFRelease.argtypes = (ctypes.c_void_p,)
        core.CFRelease.restype = None
        graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        graphics.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        session = graphics.CGSessionCopyCurrentDictionary()
        self.assertTrue(session, "当前进程不在交互式 macOS 图形会话中。")
        core.CFRelease(session)

    @unittest.skipUnless(
        sys.platform == "darwin"
        and os.environ.get("DESKWEAVE_MACOS_HOTKEY_TEST") in {"ci", "manual"},
        "此回归需要交互式 macOS 会话和空闲的 Ctrl+Alt+F12 组合键。",
    )
    def test_macos_native_hotkey_reports_registration_conflict(self):
        import ctypes

        self._require_macos_hotkey_session()
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")

        class HotkeyId(ctypes.Structure):
            _fields_ = [("signature", ctypes.c_uint32), ("identifier", ctypes.c_uint32)]

        carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
        carbon.RegisterEventHotKey.argtypes = (
            ctypes.c_uint32,
            ctypes.c_uint32,
            HotkeyId,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        carbon.RegisterEventHotKey.restype = ctypes.c_int32
        carbon.UnregisterEventHotKey.argtypes = (ctypes.c_void_p,)
        carbon.UnregisterEventHotKey.restype = ctypes.c_int32

        hotkey = ctypes.c_void_p()
        self.assertEqual(
            carbon.RegisterEventHotKey(
                0x6F,
                0x1800,
                HotkeyId(0x44575453, 1),
                carbon.GetApplicationEventTarget(),
                1,
                ctypes.byref(hotkey),
            ),
            0,
            "测试需要可以独占注册 Ctrl+Alt+F12 的 macOS 会话。",
        )
        try:
            with self._start_native_hotkey_agent("macos-hotkey-conflict") as client:
                process = client._process
                status = self._wait_for_hotkey_test(
                    lambda: self._native_shortcut_status(client),
                    lambda item: item["state"] == "denied",
                )
                self.assertEqual(status["reason"], "BACKEND_UNAVAILABLE")
                with self.assertRaises(DeskWeaveError) as rejected:
                    client.lease_acquire("occupied-hotkey", ["unbound-native"], wait_ms=0)
                self.assertEqual(rejected.exception.code, "RESOURCE_DENIED")
                self.assertIn("Ctrl+Alt+F12 已被占用", rejected.exception.message)
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            self.assertEqual(carbon.UnregisterEventHotKey(hotkey), 0)

    def _send_macos_hotkey_from_test_window(self, read_status):
        script = f"""
            tell application "System Events"
                set activePid to unix id of first application process whose frontmost is true
                if activePid is not {os.getpid()} then error "DeskWeave test window lost foreground"
                key code 111 using {{control down, option down}}
            end tell
        """
        with subprocess.Popen(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        ) as sender:
            deadline = time.monotonic() + 10
            timeout_message = "未在时限内确认 System Events 按键。"
            try:
                while sender.poll() is None:
                    self.assertLess(time.monotonic(), deadline, timeout_message)
                    read_status()
                    time.sleep(0.02)
                _, error = sender.communicate()
                self.assertEqual(sender.returncode, 0, error)
                self.assertLess(time.monotonic(), deadline, timeout_message)
            finally:
                if sender.poll() is None:
                    sender.kill()

    def _macos_test_window(self, title, instruction):
        import ctypes
        import tkinter

        self._require_macos_hotkey_session()
        window = tkinter.Tk()
        self.addCleanup(window.destroy)
        window.title(title)
        window.geometry("390x110")
        text = tkinter.StringVar(value=instruction)
        tkinter.Label(window, textvariable=text).pack(expand=True)
        window.update()
        window.lift()
        window.focus_force()

        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.argtypes = (ctypes.c_char_p,)
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = (ctypes.c_char_p,)
        objc.sel_registerName.restype = ctypes.c_void_p
        send_object = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
            ("objc_msgSend", objc)
        )
        send_pid = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(
            ("objc_msgSend", objc)
        )
        workspace = send_object(
            objc.objc_getClass(b"NSWorkspace"), objc.sel_registerName(b"sharedWorkspace")
        )
        self.assertTrue(workspace)
        frontmost = objc.sel_registerName(b"frontmostApplication")
        process_identifier = objc.sel_registerName(b"processIdentifier")

        def foreground_pid():
            window.update()
            return send_pid(send_object(workspace, frontmost), process_identifier)

        self._wait_for_hotkey_test(foreground_pid, lambda pid: pid == os.getpid(), timeout=40)

        return window, text, foreground_pid

    @unittest.skipUnless(
        sys.platform == "darwin"
        and os.environ.get("DESKWEAVE_MACOS_HOTKEY_TEST") in {"ci", "manual"},
        "此回归需要专用前台 macOS 测试窗口。",
    )
    def test_macos_native_hotkey_stops_lease_from_another_window(self):
        window, text, foreground_pid = self._macos_test_window(
            "DeskWeave 急停测试", "请将此窗口置于前台以验证 macOS 急停"
        )
        with self._start_native_hotkey_agent("macos-hotkey-foreground") as client:
            process = client._process
            self.assertNotEqual(client.pid, os.getpid())
            ready = self._wait_for_hotkey_test(
                client.desktop_capabilities,
                lambda caps: caps["features"]["control.globalShortcut"]["state"] == "available",
            )
            target = client.target_bind("test-grant-win-a")["targetToken"]
            acquired = client.lease_acquire("macos-hotkey", [target], wait_ms=0)
            lease, generation = acquired["leaseId"], acquired["generation"]
            operation = {
                "id": "hold-shift",
                "title": "合成按键",
                "action": "keyboard.down",
                "params": {"target": "main", "key": "ShiftLeft"},
                "on": {},
            }
            result = client.segment_submit(lease, generation, "before-hotkey", target, operation)
            self.assertEqual(result["state"], "sent")

            foreground_lost = threading.Event()
            self.assertEqual(foreground_pid(), os.getpid())
            window.bind("<Deactivate>", lambda _: foreground_lost.set(), add="+")

            def require_foreground():
                self.assertEqual(foreground_pid(), os.getpid())
                self.assertFalse(foreground_lost.is_set(), "急停验证期间测试窗口离开了前台。")

            before_press = client.emergency_status()
            self.assertEqual(before_press["state"], "armed")
            require_foreground()
            text.set("请在此测试窗口处于前台时按 Control + Option + F12")

            renew_after = time.monotonic() + 0.5

            def emergency_status():
                nonlocal renew_after
                require_foreground()
                status = client.emergency_status()
                if status["state"] == "armed" and time.monotonic() >= renew_after:
                    try:
                        client.lease_renew(lease, generation)
                    except DeskWeaveError:
                        status = client.emergency_status()
                        if status["state"] != "locked":
                            raise
                    renew_after = time.monotonic() + 0.5
                return status

            automatic = os.environ.get("DESKWEAVE_MACOS_HOTKEY_TEST") == "ci"
            if automatic:
                self._send_macos_hotkey_from_test_window(emergency_status)
            status = self._wait_for_hotkey_test(
                emergency_status,
                lambda item: item["state"] == "locked" and item["cleanup"] != "pending",
                timeout=10 if automatic else 60,
            )
            self.assertEqual(status["cleanup"], "succeeded")
            self.assertEqual(status["generation"], before_press["generation"] + 1)
            after_press = client.desktop_capabilities()
            self.assertEqual(
                after_press["features"]["control.globalShortcut"]["state"], "available"
            )
            self.assertEqual(after_press["generation"], ready["generation"])
            status = client.lease_status(lease)
            self.assertEqual((status["state"], status["reason"]), ("released", "EMERGENCY_LOCKED"))
            with self.assertRaises(DeskWeaveError) as rejected:
                client.segment_submit(lease, generation, "after-hotkey", target, operation)
            self.assertEqual(rejected.exception.code, "RESOURCE_DENIED")
            require_foreground()
        self.assertEqual(process.wait(timeout=5), 0)

    def _independent_macos_host(self):
        from deskweave.coordination.emergency import read_window_status
        from deskweave.process import _wire as wire

        read_claims = self.stack.enter_context(self._signed_window_claims())
        host, _, _ = self._open_emergency_host(self.stack, macos_emergency_window=True)
        # The provider uses the resolved workspace path, including /private/var on macOS.
        scope = hashlib.sha256(os.fsencode(self.runtime.resolve(strict=True))).hexdigest()
        self.stack.enter_context(patch.object(agent, "_scope", return_value=scope))
        observer = self.stack.enter_context(
            agent.AgentProcess(
                self.local,
                self.agent_installation,
                self.authority,
                workspace_id="macos-host-observer",
            )
        )
        self.assertFalse(observer.created)
        self.assertNotIn(observer.pid, (os.getpid(), host.peer.process_id))
        status = read_window_status(host, observer.epoch, 10, None)
        host_status = status["status"]
        observed = observer.emergency_status()
        try:
            self.assertEqual(host_status, observed)
        except AssertionError:
            generation = observed["generation"]
            if observed["state"] == "locked" and generation != host_status["generation"]:
                self._macos_latch_failure = ("independent-host-initial-status", generation)
            raise
        credential = wire.credential(host.control._call("host.client", {}))
        source = {
            "clientId": credential.client_id,
            "workspaceId": host.workspace,
            "sessionId": status["binding"]["agentSession"],
        }
        self.assertNotEqual(source["sessionId"], observer.session)
        return host.bind_macos_emergency_window, observer, read_claims, source

    def test_macos_window_fixtures_wait_for_the_agent_after_closing_the_engine(self):
        for standalone in (False, True):
            for interrupted in (False, True):
                with self.subTest(standalone=standalone, interrupted=interrupted):
                    self._check_macos_fixture_shutdown(standalone, interrupted)

    def _check_macos_fixture_shutdown(self, standalone, interrupted):
        from contextlib import nullcontext
        from types import SimpleNamespace

        from tests.engine.desktop_provider import deskweave_desktop_agent_provider as provider

        events = []
        process = Mock()

        def wait(*, timeout):
            events.append("exited")
            return 0

        process.wait.side_effect = wait
        engine = Mock()
        engine.close.side_effect = lambda: events.append("closed")
        workspace = SimpleNamespace(path=self.root / "window-workspace")
        signature = SimpleNamespace(stdout="designated => anchor apple", stderr="")

        def start(*_, **_options):
            # Other child processes do not own the native shortcut.
            agent.subprocess.Popen(["signer"])
            return agent.subprocess.Popen([str(self.agent_installation.executable.path)])

        engine.start_desktop_agent.side_effect = start
        expected = (
            self.assertRaisesRegex(RuntimeError, "interrupted") if interrupted else nullcontext()
        )
        with (
            patch.object(provider, "sys", SimpleNamespace(platform="darwin")),
            patch.object(subprocess, "run", return_value=signature),
            patch.object(subprocess, "Popen", return_value=process) as launch,
            patch(__name__ + ".Workspace", return_value=workspace),
            patch(__name__ + ".Engine", return_value=engine),
            expected,
            ExitStack() as resources,
            patch.object(self, "stack", resources),
        ):
            if standalone:
                resources.enter_context(provider.configure_desktop_agent(self.local, workspace))
                resources.callback(engine.close)
                start()
            else:
                self._embedded_macos_host()
            if interrupted:
                raise RuntimeError("interrupted")
        self.assertEqual(launch.call_args.args[0][-1], "--test-native-emergency-hotkey")
        self.assertEqual(events, ["closed", "exited"])
        process.wait.assert_called_once_with(timeout=10)

    def _embedded_macos_host(self):
        from contextlib import closing

        from tests.engine.desktop_provider.deskweave_desktop_agent_provider import fixture_launch

        claims = []

        def sign_local(claim, budget):
            claims.append(loads(claim))
            return _SignatureRequest(claim, budget)

        authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=sign_local
        )
        # ExitStack closes the Engine connection before it waits for the Agent.
        children = self.stack.enter_context(ExitStack())
        engine = self.stack.enter_context(
            closing(Engine(Workspace(self.root / "macos-host", create=True)))
        )
        with fixture_launch(
            self.agent_installation.executable.path,
            "--test-native-emergency-hotkey",
            children,
            latch_scope=(self.root, self.local),
        ):
            client = engine.start_desktop_agent(
                self.local, self.agent_installation, authority, idle_grace=0.1
            )
        session = engine.open_session("macos-rearm-test", set(), local=True)
        source = {
            "clientId": session.client_id,
            "workspaceId": engine.workspace.id,
            "sessionId": client.session,
        }
        return lambda: engine.bind_macos_emergency_window(session), client, lambda: claims, source

    def _macos_rearm_fixture(self, *, independent=False, diagnose_lease_denial=False):
        from types import SimpleNamespace

        from tests.engine.desktop_provider.deskweave_desktop_agent_provider import (
            open_latch_evidence,
            report_latch_evidence,
        )
        from tests.engine.macos_rearm_fixture import foreground_windows

        automatic = os.environ["DESKWEAVE_MACOS_REARM_TEST"] == "ci"
        if automatic:
            self.assertEqual(os.environ.get("RUNNER_ENVIRONMENT"), "github-hosted")
        self._require_macos_hotkey_session()
        windows = self.stack.enter_context(foreground_windows())
        self._macos_latch_failure = None
        self._macos_latch_host_closed = not independent
        evidence = open_latch_evidence(self.root) if automatic else None
        if evidence is not None:
            self.stack.callback(
                report_latch_evidence,
                evidence,
                self._testMethodName,
                lambda: self._macos_latch_failure if self._macos_latch_host_closed else None,
            )
        bind, client, read_claims, source = (
            self._independent_macos_host() if independent else self._embedded_macos_host()
        )
        self.assertNotEqual(client.pid, os.getpid())
        self._hotkey_ready(client, "macos-quartz")
        armed = client.emergency_status()
        segment = "before-macos-rearm"
        prior_status = (armed["state"], armed["generation"]) if diagnose_lease_denial else None
        lease = self._hotkey_lease(client, segment_id=segment, prior_emergency_status=prior_status)
        client.call("emergency.stop", {})
        locked = self._assert_emergency_lease(client, lease, armed["generation"])
        self.assertFalse(locked["requiresManualTakeover"])
        return SimpleNamespace(
            bind=bind,
            source=source,
            independent=independent,
            client=client,
            read_claims=read_claims,
            locked=locked,
            lease=lease,
            segment=segment,
            windows=windows,
            automatic=automatic,
        )

    @unittest.skipUnless(_MACOS_REARM_TEST, "此回归需要独立的 AppKit 宿主与专用 macOS 测试会话。")
    def test_macos_native_rearm_rejects_stale_generation_and_queued_window_switch(self):
        self._assert_macos_window_switch(self._macos_rearm_fixture())

    @unittest.skipUnless(_MACOS_REARM_TEST, "此回归需要独立的 AppKit 宿主与专用 macOS 测试会话。")
    def test_independent_macos_host_rejects_stale_generation_and_queued_window_switch(self):
        from deskweave.coordination import emergency

        fixture = self._macos_rearm_fixture(independent=True, diagnose_lease_denial=True)
        bind = fixture.bind
        binding_host = bind.__self__
        read_status = emergency._read_window_status
        binding_status = []

        def observe_bind():
            reads = []
            binding_status.append(reads)

            def observe_status(host, agent_epoch, budget):
                result = read_status(host, agent_epoch, budget)
                if host is binding_host:
                    status = result["status"]
                    phase = "initial" if agent_epoch is None else "recheck"
                    reads.append((phase, status["generation"], status["state"]))
                return result

            with patch.object(emergency, "_read_window_status", observe_status):
                return bind()

        fixture.bind = observe_bind
        self._assert_macos_window_switch(fixture, binding_status=binding_status)

    def _assert_macos_window_switch(self, fixture, *, binding_status=None):
        from deskweave.engine import _macos_emergency as mac

        generation = fixture.locked["generation"]
        _owner, switch_and_return, queue_switch_click = fixture.windows
        with fixture.bind() as window:
            with patch.object(mac, "_context") as create:
                with self.assertRaises(DeskWeaveError) as stale:
                    window.confirm_rearm(generation - 1)
                self.assertEqual(stale.exception.code, "RESOURCE_DENIED")
                switch_and_return()
                with self.assertRaises(DeskWeaveError) as focus:
                    window.confirm_rearm(generation)
                self.assertEqual(focus.exception.code, "RESOURCE_DENIED")
                create.assert_not_called()

        with fixture.bind() as window:
            view = queue_switch_click()
            with patch.object(mac, "_context", side_effect=AssertionError("失焦后不应提示认证")):
                with self.assertRaises(DeskWeaveError) as focus:
                    window.confirm_rearm(generation)
            self.assertTrue(view.clicked)
            self.assertEqual(focus.exception.code, "RESOURCE_DENIED")
        self.assertEqual(fixture.read_claims(), [])
        final_status = fixture.client.emergency_status()
        try:
            self.assertEqual(final_status, fixture.locked)
        except AssertionError as failure:
            if (
                final_status["state"] == "locked"
                and final_status["generation"] != fixture.locked["generation"]
            ):
                self._macos_latch_failure = ("window-switch-final", final_status["generation"])
            if binding_status is not None:
                failure.add_note(
                    f"macOS bind reads (first/second; phase, generation, state): {binding_status}"
                )
            raise

    @unittest.skipUnless(_MACOS_REARM_TEST, "此回归需要独立的 AppKit 宿主与专用 macOS 测试会话。")
    def test_macos_native_rearm_rejects_unattended_authentication(self):
        self._assert_macos_unattended_authentication(self._macos_rearm_fixture())

    @unittest.skipUnless(_MACOS_REARM_TEST, "此回归需要独立的 AppKit 宿主与专用 macOS 测试会话。")
    def test_independent_macos_host_rejects_unattended_authentication(self):
        self._assert_macos_unattended_authentication(self._macos_rearm_fixture(independent=True))

    def _assert_macos_unattended_authentication(self, fixture):
        from deskweave.engine import _macos_emergency as mac

        with fixture.bind() as window:
            context = mac._context(window._native.authentication)
            context.setInteractionNotAllowed_(True)
            probe = Mock(wraps=context)
            with patch.object(mac, "_context", return_value=probe):
                try:
                    window.confirm_rearm(fixture.locked["generation"])
                except DeskWeaveError as error:
                    if error.code not in {"RESOURCE_DENIED", "CAPABILITY_NOT_IMPLEMENTED"}:
                        raise
                else:
                    self.fail("禁止交互时不能解除急停。")
            probe.evaluatePolicy_localizedReason_reply_.assert_called_once()
            probe.invalidate.assert_called_once_with()
        self.assertEqual(fixture.read_claims(), [])
        self.assertEqual(fixture.client.emergency_status(), fixture.locked)

    @unittest.skipUnless(_MACOS_REARM_TEST, "此回归需要独立的 AppKit 宿主与专用 macOS 测试会话。")
    def test_macos_native_rearm_requires_active_window_and_current_authentication(self):
        self._assert_macos_current_authentication(
            self._macos_rearm_fixture(), diagnose_embedded_rearm=True
        )

    @unittest.skipUnless(_MACOS_REARM_TEST, "此回归需要独立的 AppKit 宿主与专用 macOS 测试会话。")
    def test_independent_macos_host_requires_active_window_and_current_authentication(self):
        self._assert_macos_current_authentication(self._macos_rearm_fixture(independent=True))

    def _confirm_embedded_macos_rearm(self, client, window, generation):
        from traceback import walk_tb

        from deskweave.engine.emergency import confirm_window_rearm
        from tests.engine.desktop_provider.deskweave_desktop_agent_provider import _LATCH_SLOTS

        read_status = client.emergency_status
        sample = None

        def observe_status(*args, **kwargs):
            nonlocal sample
            status = read_status(*args, **kwargs)
            if sample is None:
                frame = sys._getframe(1)
                caller = frame.f_back
                if (
                    frame.f_code.co_name == "check_generation"
                    and caller is not None
                    and caller.f_code is confirm_window_rearm.__code__
                ):
                    sample = frame, status["state"], status["generation"]
            return status

        try:
            with patch.object(client, "emergency_status", observe_status):
                return window.confirm_rearm(generation)
        except DeskWeaveError as error:
            if sample is not None and error.code == "RESOURCE_DENIED":
                checked, state, actual = sample
                if (state, actual) != ("locked", generation) and any(
                    frame is checked for frame, _ in walk_tb(error.__traceback__)
                ):
                    if state == "locked":
                        self._macos_latch_failure = ("embedded-first-rearm-check", actual)
                    error.add_note(
                        f"首次急停代次核对：观察到 state={state}, generation={actual}；"
                        f"预期 state=locked, generation={generation}。"
                    )
            if (
                type(generation) is int
                and 0 <= generation < _LATCH_SLOTS
                and error.code == "RESOURCE_DENIED"
                and error.retry == "never"
                and error.message == "当前急停代次已变化。"
            ):
                tail = [frame for frame, _ in walk_tb(error.__traceback__)][-3:]
                if len(tail) == 3:
                    confirm, redeem, rpc = tail
                    redeem_code = agent.AgentProcess.redeem_emergency_confirmation.__code__
                    rpc_code = agent.AgentProcess._call_with_budget.__code__
                    if (
                        confirm.f_code is confirm_window_rearm.__code__
                        and redeem.f_code is redeem_code
                        and rpc.f_code is rpc_code
                        and confirm.f_locals.get("agent") is client
                        and confirm.f_locals.get("expected_generation") == generation
                        and rpc.f_locals.get("self") is client
                        and rpc.f_locals.get("method") == "emergency.rearm"
                        and rpc.f_locals.get("remote_error") is error
                    ):
                        payload = rpc.f_locals.get("payload")
                        if type(payload) is dict:
                            expected = payload.get("expectedGeneration")
                            if type(expected) is int and expected == generation:
                                self._macos_latch_failure = (
                                    "embedded-redeem-first-lock",
                                    generation + 1,
                                )
            raise

    def _assert_macos_current_authentication(self, fixture, *, diagnose_embedded_rearm=False):
        from contextlib import nullcontext

        from deskweave.engine import _macos_emergency as mac

        client, automatic, locked = fixture.client, fixture.automatic, fixture.locked
        owner, _, _ = fixture.windows
        segment = fixture.segment
        old_id, old_generation, target, operation = fixture.lease
        generation = locked["generation"]
        terminal = client.lease_status(old_id)
        payload_hash = compute_segment_payload_hash(target, operation)
        receipt = client.segment_status(segment, payload_hash)
        self.assertEqual(receipt["state"], "sent")
        owner.setTitle_(f"DeskWeaveStudio · 确认解除第 {generation} 代急停")
        with fixture.bind() as window:
            if fixture.independent:
                self.assertEqual(window.agent_epoch, client.epoch)
                self.assertEqual(window.status(), locked)
            confirmation = nullcontext()
            if automatic:
                # Only replace the affirmative LocalAuthentication reply in CI.
                context = Mock(wraps=mac._context(window._native.authentication))

                def approve(policy, reason, reply):
                    self.assertEqual(policy, 4)
                    self.assertIn(f"解除第 {generation} 代桌面急停", reason)
                    reply(True, None)

                context.evaluatePolicy_localizedReason_reply_.side_effect = approve
                confirmation = patch.object(mac, "_context", return_value=context)
            with confirmation:
                if diagnose_embedded_rearm:
                    result = self._confirm_embedded_macos_rearm(client, window, generation)
                else:
                    try:
                        result = window.confirm_rearm(generation)
                    except DeskWeaveError as error:
                        if (
                            fixture.independent
                            and automatic
                            and error.code == "RESOURCE_DENIED"
                            and error.retry == "never"
                            and error.message == "当前急停代次已变化。"
                        ):
                            from traceback import walk_tb

                            from deskweave.coordination.emergency import HostEmergencyWindow
                            from deskweave.process.control import ControlSession, RemoteFailure

                            tail = [frame for frame, _ in walk_tb(error.__traceback__)][-3:]
                            if type(error) is not RemoteFailure or len(tail) != 3:
                                raise
                            confirm, exchange, remote = tail
                            if (
                                confirm.f_code is not HostEmergencyWindow._confirm_rearm.__code__
                                or exchange.f_code is not ControlSession._exchange.__code__
                                or remote.f_code is not ControlSession._remote_error.__code__
                                or exchange.f_locals.get("method") != "host.emergency.rearm"
                            ):
                                raise
                            local = confirm.f_locals
                            expected = local.get("expected_generation")
                            if (
                                local.get("self") is not window
                                or type(expected) is not int
                                or expected != generation
                            ):
                                raise
                            phase = tuple(
                                local.get(key) for key in ("prompted", "accepted", "may_submit")
                            )
                            if all(type(value) is bool for value in phase):
                                error.add_note(
                                    "独立 macOS 急停窗口本地命令标记："
                                    f"prompted={phase[0]}, accepted={phase[1]}, "
                                    f"may_submit={phase[2]}。"
                                )
                        raise
            if automatic:
                context.evaluatePolicy_localizedReason_reply_.assert_called_once()
                context.invalidate.assert_called_once_with()
            if fixture.independent:
                self.assertEqual(window.status(), client.emergency_status())
            origin = {
                "windowId": window._native.window_id,
                **fixture.source,
                "agentEpoch": client.epoch,
            }
        claims = fixture.read_claims()
        self.assertEqual(result, {"state": "armed", "generation": generation + 1})
        self.assertEqual(
            client.emergency_status(),
            {**result, "cleanup": "notRequired", "requiresManualTakeover": False},
        )
        self.assertEqual(
            [claim["authorization"]["kind"] for claim in claims], ["register", "redeem"]
        )
        for claim in claims:
            self.assertEqual(claim["purpose"], "emergency.rearm")
            self.assertEqual(claim["expectedGeneration"], generation)
            self.assertEqual(claim["origin"], origin)
        fresh = client.lease_acquire("after-macos-rearm", [target], wait_ms=0)
        try:
            self.assertNotEqual(fresh["leaseId"], old_id)
            with self.assertRaises(DeskWeaveError) as obsolete:
                client.segment_submit(
                    old_id, old_generation, "expired-macos-input", target, operation
                )
            self.assertEqual(obsolete.exception.code, "LEASE_EXPIRED")
            self.assertEqual(client.lease_status(old_id), terminal)
            self.assertEqual(client.segment_status(segment, payload_hash), receipt)
        finally:
            client.lease_release(fresh["leaseId"], fresh["generation"], "finished")

    @unittest.skipUnless(
        sys.platform == "darwin"
        and os.environ.get("DESKWEAVE_MACOS_TAKEOVER_TEST") in {"ci", "manual"},
        "此回归需要专用前台 macOS 测试窗口。",
    )
    def test_macos_native_takeover_preserves_uncertain_lease(self):
        from contextlib import nullcontext

        from tests.engine.macos_takeover_fixture import held_quartz_input, quartz_post_allowed

        self.authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=_SignatureRequest
        )
        origin = {"window_id": "macos-takeover-window", "client_id": "macos-takeover-client"}
        window, prompt, foreground_pid = self._macos_test_window(
            "DeskWeave 人工接管测试", "请将此窗口置于前台并松开键鼠"
        )
        automatic = os.environ["DESKWEAVE_MACOS_TAKEOVER_TEST"] == "ci"
        with self._start_native_hotkey_agent("macos-takeover") as client:
            caps = self._hotkey_ready(client, "macos-quartz")
            armed = client.emergency_status()
            clean = self._hotkey_lease(client)
            client.call("emergency.stop", {})
            locked = self._assert_emergency_lease(client, clean, armed["generation"])
            generation = locked["generation"]
            rearm = "emergency.rearm"
            grant = client.register_emergency_confirmation(rearm, generation, **origin)
            self.assertEqual(
                client.redeem_emergency_confirmation(rearm, generation, grant, **origin),
                {"state": "armed", "generation": generation + 1},
            )

            segment = "uncertain-macos-down"
            lease, _, target, operation = self._hotkey_lease(
                client,
                grant="test-grant-takeover-uncertain",
                segment_id=segment,
                expected="uncertain",
            )
            generation = client.call("emergency.stop", {})["generation"]
            locked = self._wait_for_hotkey_test(
                client.emergency_status,
                lambda s: s["state"] == "locked" and s["cleanup"] == "succeeded",
            )
            self.assertTrue(locked["requiresManualTakeover"])
            self.assertEqual(locked["generation"], generation)
            previous = client.lease_status(lease)
            payload_hash = compute_segment_payload_hash(target, operation)
            receipt = client.segment_status(segment, payload_hash)
            self.assertEqual(previous["state"], "uncertain")
            self.assertEqual((receipt["state"], receipt["cleanup"]), ("uncertain", "succeeded"))

            takeover = "emergency.takeover.complete"

            def confirmation_attempt(purpose):
                grant = None
                waiting_for_hotkey = False

                def attempt():
                    nonlocal grant, generation, locked, waiting_for_hotkey
                    if waiting_for_hotkey:
                        if self._native_shortcut_status(client)["state"] != "available":
                            return None
                        waiting_for_hotkey = False
                    try:
                        if grant is None:
                            grant = client.register_emergency_confirmation(
                                purpose, generation, **origin
                            )
                        try:
                            client.redeem_emergency_confirmation(
                                purpose, generation, grant, **origin
                            )
                        except DeskWeaveError as error:
                            if (
                                error.code != "RESOURCE_DENIED"
                                or error.message != "当前急停代次已变化。"
                            ):
                                return error
                            raise
                    except DeskWeaveError as error:
                        if (
                            error.code != "RESOURCE_DENIED"
                            or error.message != "当前急停代次已变化。"
                        ):
                            raise
                        latest = client.emergency_status()
                        self.assertEqual(latest["state"], "locked")
                        self.assertEqual(latest["cleanup"], "succeeded")
                        self.assertTrue(latest["requiresManualTakeover"])
                        self.assertGreater(latest["generation"], generation)
                        self.assertEqual(client.lease_status(lease), previous)
                        self.assertEqual(client.segment_status(segment, payload_hash), receipt)
                        locked, generation = latest, latest["generation"]
                        grant = None
                        waiting_for_hotkey = True
                        return None
                    self.fail("人工接管确认不应成功。")

                return attempt

            def expect_denial(code, reason, marker=None):
                confirm = confirmation_attempt(takeover)

                def observe():
                    self.assertEqual(foreground_pid(), os.getpid())
                    error = confirm()
                    return None if error is None else (error.code, error.message)

                self._wait_for_hotkey_test(
                    observe,
                    lambda e: (
                        e is not None
                        and e[0] == code
                        and reason in e[1]
                        and (marker is None or marker.is_set())
                    ),
                    timeout=5 if automatic else 25,
                )

            record_state = caps["features"]["record.keyboard"]["state"]
            if record_state in {"permissionRequired", "denied"}:
                expect_denial("RESOURCE_DENIED", "输入监控")
            with self.subTest(input_monitoring="granted"):
                if record_state in {"permissionRequired", "denied"}:
                    self.skipTest("此测试 Agent 缺少输入监控授权，已核对权限拒绝。")
                self.assertEqual(record_state, "unimplemented")
                expect_denial("CAPABILITY_NOT_IMPLEMENTED", "同一时刻")
                for control, event, instruction in (
                    ("space", "<KeyPress-space>", "请在此窗口按住空格，直到提示松开"),
                    ("left", "<ButtonPress-1>", "请在此窗口内按住鼠标左键，直到提示松开"),
                ):
                    with self.subTest(held_input=control):
                        if automatic and not quartz_post_allowed():
                            self.skipTest("当前 Python 测试进程缺少 Quartz 事件发送权限。")
                        marker = threading.Event()
                        window.bind(event, lambda _, seen=marker: seen.set(), add="+")
                        prompt.set(instruction)
                        self.assertEqual(foreground_pid(), os.getpid())
                        with held_quartz_input(window, control) if automatic else nullcontext():
                            expect_denial("RESOURCE_DENIED", "按下", marker)
                        prompt.set("请松开键鼠")
                        expect_denial("CAPABILITY_NOT_IMPLEMENTED", "同一时刻")
            blocked = self._wait_for_hotkey_test(
                confirmation_attempt(rearm),
                lambda error: error is not None,
                timeout=5 if automatic else 25,
            )
            self.assertEqual(blocked.code, "RESOURCE_DENIED")
            self.assertEqual(client.emergency_status(), locked)
            self.assertEqual(client.lease_status(lease), previous)
            self.assertEqual(client.segment_status(segment, payload_hash), receipt)

    def test_cross_process_lease_exclusivity_pause_resume_segment_and_disconnect_release(self):
        engine_a = Engine(Workspace(self.root / "ws-a", create=True))
        engine_b = Engine(Workspace(self.root / "ws-b", create=True))
        authority_b = agent.AgentAuthority((self.local,), _SignatureRequest)
        process = None
        stop_renewing = threading.Event()
        renewal = None
        renewal_errors = []
        renewal_trace = (None, None)
        foreground_renewal = None
        down_started = None
        try:
            first = engine_a.start_desktop_agent(
                self.local,
                self.agent_installation,
                self.authority,
                idle_grace=0.25,
                wayland_backend=self._wayland_backend,
            )
            process = first._process
            second = engine_b.start_desktop_agent(
                self.local,
                self.agent_installation,
                authority_b,
                idle_grace=0.25,
                wayland_backend=self._wayland_backend,
            )
            self.assertEqual(first.pid, second.pid)

            # 1. target.bind binds synthetic test targets and enforces one-time selectionGrant.
            bound_a = first.target_bind("test-grant-win-a")
            self.assertEqual(bound_a["targetToken"], "target-win-a")
            self.assertEqual(bound_a["kind"], "window")

            with self.assertRaises(DeskWeaveError) as dup_grant:
                first.target_bind("test-grant-win-a")
            self.assertEqual(dup_grant.exception.code, "RESOURCE_DENIED")

            bound_b = second.target_bind("test-grant-win-b")
            self.assertEqual(bound_b["targetToken"], "target-win-b")

            # 2. Engine A acquires exclusive desktop lease; Engine B wait_ms=0 gets DESKTOP_BUSY.
            acq_a = first.lease_acquire("run-a", ["target-win-a"], wait_ms=0)
            lease_a = acq_a["leaseId"]
            gen_a = acq_a["generation"]
            self.assertEqual(acq_a["expiresInMs"], 2000)
            self.assertEqual(acq_a["agentEpoch"], first.epoch)

            renewal_interval = acq_a["expiresInMs"] / 4000

            def _keep_lease_alive():
                nonlocal renewal_trace
                while not stop_renewing.is_set():
                    started = time.monotonic()
                    last_confirmed = renewal_trace[1]
                    renewal_trace = ((started, None, "pending"), last_confirmed)
                    try:
                        first.lease_renew(lease_a, gen_a, cancel=stop_renewing)
                    except Exception as error:
                        outcome = error.code if isinstance(error, DeskWeaveError) else "failed"
                        renewal_trace = ((started, time.monotonic(), outcome), last_confirmed)
                        if stop_renewing.is_set():
                            return
                        # A concurrent pause can cancel the probe, and native probes share slots.
                        if not isinstance(error, DeskWeaveError) or error.code not in {
                            "SESSION_UNAVAILABLE",
                            "DESKTOP_BUSY",
                        }:
                            renewal_errors.append(error)
                            return
                    else:
                        confirmed = (started, time.monotonic(), "confirmed")
                        renewal_trace = (confirmed, confirmed)
                    # The server extends the lease before the client receives the reply.
                    stop_renewing.wait(max(0, started + renewal_interval - time.monotonic()))

            renewal = threading.Thread(target=_keep_lease_alive, daemon=True)
            renewal.start()

            with self.assertRaises(DeskWeaveError) as busy_err:
                second.lease_acquire("run-b", ["target-win-b"], wait_ms=0)
            self.assertEqual(busy_err.exception.code, "DESKTOP_BUSY")
            self.assertEqual(busy_err.exception.retry, "afterQuery")

            # Cross-workspace lease.status or lease.renew is rejected with ACCESS_DENIED.
            with self.assertRaises(DeskWeaveError) as cross_status:
                second.lease_status(lease_a)
            self.assertEqual(cross_status.exception.code, "ACCESS_DENIED")

            # 3. Engine A renews lease and submits smooth pointer.move, chord, and keyboard.down.
            foreground_started = time.monotonic()
            renewed = first.lease_renew(lease_a, gen_a)
            foreground_renewal = (foreground_started, time.monotonic(), "confirmed")
            self.assertEqual(renewed["leaseId"], lease_a)
            self.assertEqual(renewed["generation"], gen_a)

            op_move = {
                "id": "move-cursor",
                "title": "平滑移动指针",
                "action": "pointer.move",
                "params": {
                    "target": "main",
                    "position": {
                        "kind": "point",
                        "space": "desktopPhysical",
                        "x": 240,
                        "y": 180,
                    },
                    "durationMs": 32,
                },
                "on": {},
            }
            seg_move = first.segment_submit(lease_a, gen_a, "seg-move-1", "target-win-a", op_move)
            self.assertEqual(seg_move["state"], "sent", seg_move)

            op_chord = {
                "id": "save-shortcut",
                "title": "发送保存快捷键",
                "action": "keyboard.chord",
                "params": {
                    "target": "main",
                    "keys": ["ControlLeft", "KeyS"],
                    "pressDurationMs": 20,
                },
                "on": {},
            }
            seg_chord = first.segment_submit(
                lease_a, gen_a, "seg-chord-1", "target-win-a", op_chord
            )
            if seg_chord["state"] != "sent":
                self.assertEqual(
                    seg_chord["state"],
                    "sent",
                    (seg_chord, first.lease_status(lease_a)),
                )

            # Residual $expr in segment.submit is rejected with INVALID_ARGUMENT.
            invalid_expr = loads((_INVALID_EXAMPLES / "agent-expression.json").read_bytes())
            assert isinstance(invalid_expr, dict)
            bad_op = invalid_expr["params"]["operation"]
            with self.assertRaises(DeskWeaveError) as expr_err:
                first.segment_submit(lease_a, gen_a, "seg-bad-expr", "target-win-a", bad_op)
            self.assertEqual(expr_err.exception.code, "INVALID_ARGUMENT")

            # Hold ShiftLeft across nodes; test idempotent replay & conflict on segment RPCs.
            op_down = {
                "id": "hold-shift",
                "title": "按住 ShiftLeft",
                "action": "keyboard.down",
                "params": {"target": "main", "key": "ShiftLeft"},
                "on": {},
            }
            down_hash = compute_segment_payload_hash("target-win-a", op_down)
            down_started = time.monotonic()
            seg_down = first.segment_submit(
                lease_a,
                gen_a,
                "seg-down-1",
                "target-win-a",
                op_down,
                payload_hash=down_hash,
            )
            down_started = None
            self.assertEqual(seg_down["state"], "sent")

            seg_replay = first.segment_submit(
                lease_a,
                gen_a,
                "seg-down-1",
                "target-win-a",
                op_down,
                payload_hash=down_hash,
            )
            self.assertEqual(seg_replay, seg_down)
            self.assertEqual(first.segment_status("seg-down-1", down_hash), seg_down)

            with self.assertRaises(DeskWeaveError) as seg_conflict:
                first.segment_submit(lease_a, gen_a, "seg-down-1", "target-win-a", op_chord)
            self.assertEqual(seg_conflict.exception.code, "REQUEST_CONFLICT")

            with self.assertRaises(DeskWeaveError) as status_conflict:
                first.segment_status("seg-down-1", "0" * 64)
            self.assertEqual(status_conflict.exception.code, "REQUEST_CONFLICT")

            # Renew lease before pausing so slower runners do not hit 2s TTL across earlier RPCs.
            first.lease_renew(lease_a, gen_a)

            # 4. Pause lease -> releases held ShiftLeft and produces RFC 8785 JCS checkpoint.
            paused = first.lease_pause(lease_a, gen_a)
            self.assertEqual(paused["state"], "paused")
            self.assertEqual(paused["cleanup"], "succeeded")
            pause_snap = paused["pauseSnapshot"]
            self.assertIsNotNone(pause_snap)
            validate_pause_snapshot(pause_snap)
            self.assertEqual(pause_snap["heldInputs"], [{"kind": "key", "key": "ShiftLeft"}])
            self.assertEqual(pause_snap["pointer"], {"x": 240, "y": 180})
            self.assertEqual(pause_snap["inputTargetToken"], "target-win-a")

            # Arbitrary unregistered confirmationGrant must be rejected with RESOURCE_DENIED.
            pause_id = pause_snap["pauseId"]
            plan_hash = "e" * 64
            with self.assertRaises(DeskWeaveError) as confirm_req:
                first.lease_resume(lease_a, gen_a, pause_id, "attempt-1", plan_hash)
            self.assertEqual(confirm_req.exception.code, "LOCAL_CONFIRMATION_REQUIRED")

            with self.assertRaises(DeskWeaveError) as confirm_forged:
                first.lease_resume(
                    lease_a,
                    gen_a,
                    pause_id,
                    "attempt-1",
                    plan_hash,
                    confirmation_grant="arbitrary-grant",
                )
            self.assertEqual(confirm_forged.exception.code, "RESOURCE_DENIED")

            # Legacy test-confirm bypass must be rejected cleanly.
            with self.assertRaises(DeskWeaveError) as legacy_forged:
                first.lease_resume(
                    lease_a,
                    gen_a,
                    pause_id,
                    "attempt-1",
                    plan_hash,
                    confirmation_grant=f"test-confirm:{pause_id}:{pause_snap['checkpointHash']}:{plan_hash}",
                )
            self.assertEqual(legacy_forged.exception.code, "RESOURCE_DENIED")

            # Register real Host-signed confirmation via Agent channel and restore held ShiftLeft.
            bound_grant = first.register_resume_confirmation(
                lease_id=lease_a,
                pause_id=pause_id,
                generation=gen_a,
                checkpoint_hash=pause_snap["checkpointHash"],
                resume_plan_hash=plan_hash,
                restore_target_token="target-win-a",
                pointer_to_restore=pause_snap["pointer"],
            )
            resumed = first.lease_resume(
                lease_a,
                gen_a,
                pause_id,
                "attempt-1",
                plan_hash,
                confirmation_grant=bound_grant,
            )
            self.assertEqual(resumed["state"], "active")
            self.assertEqual(resumed["lastResumeAttemptId"], "attempt-1")

            # Idempotent resumeAttemptId replay returns same snapshot; different hash conflicts.
            resumed_replay = first.lease_resume(
                lease_a,
                gen_a,
                pause_id,
                "attempt-1",
                plan_hash,
                confirmation_grant=bound_grant,
            )
            self.assertEqual(resumed_replay, resumed)

            with self.assertRaises(DeskWeaveError) as resume_conflict:
                first.lease_resume(
                    lease_a,
                    gen_a,
                    pause_id,
                    "attempt-1",
                    "d" * 64,
                    confirmation_grant=bound_grant,
                )
            self.assertEqual(resume_conflict.exception.code, "REQUEST_CONFLICT")

            # Release restored ShiftLeft before pointer-only & multiplexing checks.
            op_up = {
                "id": "release-shift",
                "title": "释放 ShiftLeft",
                "action": "keyboard.up",
                "params": {"target": "main", "key": "ShiftLeft"},
                "on": {},
            }
            self.assertEqual(
                first.segment_submit(lease_a, gen_a, "seg-up-1", "target-win-a", op_up)["state"],
                "sent",
            )

            # RFC 8785 fractional tie-breaking parity (1.0000076293945312).
            op_frac = {
                "id": "frac-move",
                "title": "RFC8785 舍入一致性校验",
                "action": "pointer.move",
                "params": {
                    "target": "main",
                    "position": {
                        "kind": "point",
                        "space": "displayPixels",
                        "displayId": "main",
                        "x": 1.0000076293945312,
                        "y": 2.0,
                    },
                    "durationMs": 0,
                },
                "on": {},
            }
            frac_seg = first.segment_submit(lease_a, gen_a, "seg-frac-1", "target-win-a", op_frac)
            self.assertEqual(frac_seg["state"], "sent")

            # Pause with empty heldInputs/cursor, then exercise pointer-only resume.
            ptr_paused = first.lease_pause(lease_a, gen_a)
            self.assertEqual(ptr_paused["state"], "paused")
            ptr_snap = ptr_paused["pauseSnapshot"]
            self.assertIsNotNone(ptr_snap)
            assert ptr_snap is not None
            validate_pause_snapshot(ptr_snap)
            self.assertEqual(ptr_snap["pointer"]["x"], 1.0000076293945312)
            self.assertEqual(ptr_snap["heldInputs"], [])
            self.assertIsNone(ptr_snap["cursor"])
            ptr_plan_hash = "c" * 64
            ptr_grant = first.register_resume_confirmation(
                lease_id=lease_a,
                pause_id=ptr_snap["pauseId"],
                generation=gen_a,
                checkpoint_hash=ptr_snap["checkpointHash"],
                resume_plan_hash=ptr_plan_hash,
                restore_target_token="target-win-a",
                pointer_to_restore=ptr_snap["pointer"],
            )
            ptr_resumed = first.lease_resume(
                lease_a,
                gen_a,
                ptr_snap["pauseId"],
                "attempt-ptr-only",
                ptr_plan_hash,
                confirmation_grant=ptr_grant,
            )
            self.assertEqual(ptr_resumed["state"], "active")

            # Mid-segment multiplexed controls (lease.renew + lease.pause) on the SAME connection.
            op_long = {
                "id": "mux-long-text",
                "title": "并发多路复用测试",
                "action": "keyboard.text",
                "params": {"target": "main", "text": "abcdefghijklmnop", "intervalMs": 400},
                "on": {},
            }
            long_hash = compute_segment_payload_hash("target-win-a", op_long)
            seg_box: dict[str, object] = {}

            def _run_long_segment():
                try:
                    seg_box["result"] = first.segment_submit(
                        lease_a,
                        gen_a,
                        "seg-mux-1",
                        "target-win-a",
                        op_long,
                        payload_hash=long_hash,
                        timeout=12,
                    )
                except BaseException as exc:
                    seg_box["error"] = exc

            seg_thread = threading.Thread(target=_run_long_segment)
            seg_thread.start()
            wait_running = time.monotonic() + 3.0
            while time.monotonic() < wait_running:
                try:
                    running = first.segment_status("seg-mux-1", long_hash)
                except DeskWeaveError as error:
                    if error.code != "INVALID_ARGUMENT":
                        raise
                else:
                    self.assertEqual(running["state"], "running")
                    break
                time.sleep(0.01)
            else:
                self.fail("The multiplexing segment did not start before the wait deadline.")
            mux_renew = first.lease_renew(lease_a, gen_a)
            self.assertEqual(mux_renew["leaseId"], lease_a)
            mux_pause = first.lease_pause(lease_a, gen_a)
            self.assertEqual(mux_pause["state"], "paused")
            seg_thread.join(timeout=5)
            self.assertNotIn("error", seg_box, seg_box.get("error"))
            mux_seg = seg_box["result"]
            assert isinstance(mux_seg, dict)
            self.assertEqual(mux_seg["state"], "paused")
            self.assertEqual(mux_seg["pauseId"], mux_pause["pauseSnapshot"]["pauseId"])

            mux_snap = mux_pause["pauseSnapshot"]
            self.assertIsNotNone(mux_snap["cursor"])
            mux_plan_hash = "b" * 64
            mux_grant = first.register_resume_confirmation(
                lease_id=lease_a,
                pause_id=mux_snap["pauseId"],
                generation=gen_a,
                checkpoint_hash=mux_snap["checkpointHash"],
                resume_plan_hash=mux_plan_hash,
                restore_target_token="target-win-a",
                pointer_to_restore=mux_snap["pointer"],
            )
            mux_resumed = first.lease_resume(
                lease_a,
                gen_a,
                mux_snap["pauseId"],
                "attempt-mux-res",
                mux_plan_hash,
                confirmation_grant=mux_grant,
            )
            self.assertEqual(
                (mux_resumed["leaseId"], mux_resumed["generation"], mux_resumed["agentEpoch"]),
                (lease_a, gen_a, first.epoch),
            )
            self.assertEqual(mux_resumed["lastResumeAttemptId"], "attempt-mux-res")
            mux_receipt = first.call(
                "segment.status",
                {
                    "segmentId": "seg-mux-1",
                    "payloadHash": long_hash,
                    "leaseId": lease_a,
                    "generation": gen_a,
                },
                validator=validate_segment_result,
            )
            self.assertEqual(mux_receipt["segmentId"], "seg-mux-1")
            self.assertEqual(mux_receipt["agentEpoch"], first.epoch)
            if mux_resumed["state"] == "paused":
                # An overrun in the original suffix freezes a new checkpoint before the late event.
                self.assertEqual(mux_resumed["reason"], "INPUT_TIMING_OVERRUN", mux_resumed)
                next_pause = mux_resumed["pauseSnapshot"]
                self.assertNotEqual(next_pause["pauseId"], mux_snap["pauseId"])
                self.assertEqual(next_pause["inputTargetToken"], "target-win-a")
                cursor = next_pause["cursor"]
                self.assertIsNotNone(cursor, mux_resumed)
                self.assertEqual(cursor["segmentId"], "seg-mux-1")
                self.assertEqual(cursor["payloadHash"], long_hash)
                self.assertEqual(cursor["eventCount"], len(op_long["params"]["text"]))
                self.assertGreaterEqual(
                    cursor["nextEventIndex"], mux_snap["cursor"]["nextEventIndex"]
                )
                self.assertLess(cursor["nextEventIndex"], cursor["eventCount"])
                self.assertEqual(cursor["remainingDelayUs"], 0)
                self.assertEqual(mux_receipt["state"], "paused", mux_receipt)
                self.assertEqual(mux_receipt["pauseId"], next_pause["pauseId"])
            else:
                self.assertEqual(mux_resumed["state"], "active", mux_resumed)
                self.assertEqual(mux_receipt["state"], "sent", mux_receipt)

            # 5. FIFO wait queue + Engine A disconnect auto-revocation (Q10 + Q19).
            waiter_result: dict[str, object] = {}

            def _acquire_b():
                try:
                    waiter_result["lease"] = second.lease_acquire(
                        "run-b", ["target-win-b"], wait_ms=3000
                    )
                except BaseException as exc:
                    waiter_result["error"] = exc

            waiter_thread = threading.Thread(target=_acquire_b)
            waiter_thread.start()
            time.sleep(0.08)
            stop_renewing.set()
            engine_a.close()
            renewal.join(timeout=2)
            self.assertFalse(renewal.is_alive())
            self.assertEqual(renewal_errors, [])
            waiter_thread.join(timeout=5)
            self.assertNotIn("error", waiter_result, waiter_result.get("error"))
            acq_b = waiter_result["lease"]
            assert isinstance(acq_b, dict)
            self.assertGreater(acq_b["generation"], gen_a)

            rel_b = second.lease_release(acq_b["leaseId"], acq_b["generation"], reason="finished")
            self.assertEqual(rel_b["cleanup"], "notRequired")
            self.assertGreater(rel_b["generation"], acq_b["generation"])

            # 6. Contending on _send_lock shrinks remaining budget and bounds server execution.
            acq_d = second.lease_acquire("run-deadline", ["target-win-b"], wait_ms=0)
            op_long = {
                "id": "long-send-lock-text",
                "title": "发送锁消耗调用期限",
                "action": "keyboard.text",
                "params": {"target": "main", "text": "abcdefghij", "intervalMs": 250},
                "on": {},
            }
            op_long_hash = compute_segment_payload_hash("target-win-b", op_long)
            lock_held = threading.Event()
            lock_done = threading.Event()

            def _hold_send_lock():
                with second._send_lock:
                    lock_held.set()
                    time.sleep(0.5)
                lock_done.set()

            holder = threading.Thread(target=_hold_send_lock, daemon=True)
            holder.start()
            self.assertTrue(lock_held.wait(2.0))
            t0 = time.monotonic()
            try:
                seg_res = second.segment_submit(
                    acq_d["leaseId"],
                    acq_d["generation"],
                    "seg-send-lock-deadline",
                    "target-win-b",
                    op_long,
                    timeout=1.1,
                )
            except DeskWeaveError as dl_err:
                self.assertEqual(dl_err.code, "DEADLINE_EXCEEDED")
                timed_out_client = True
            else:
                self.assertEqual(seg_res["state"], "uncertain")
                timed_out_client = False
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            holder.join(timeout=2)
            self.assertTrue(lock_done.is_set())
            # Server got decremented deadlineMs (~600ms), so the 2250ms text stopped early.
            time.sleep(0.35)
            try:
                seg_st = second.segment_status("seg-send-lock-deadline", op_long_hash)
            except DeskWeaveError as st_err:
                self.assertTrue(timed_out_client)
                self.assertEqual(st_err.code, "INVALID_ARGUMENT")
            else:
                self.assertEqual(seg_st["state"], "uncertain")

            stopped = second.call("emergency.stop", {})
            self.assertEqual(stopped["state"], "locked")
            status = second.emergency_status()
            self.assertEqual(
                set(status), {"state", "generation", "cleanup", "requiresManualTakeover"}
            )
            self.assertEqual(status["state"], stopped["state"])
            self.assertEqual(status["generation"], stopped["generation"])
            with self.assertRaises(DeskWeaveError) as locked:
                second.lease_acquire("run-locked", ["target-win-b"], wait_ms=0)
            self.assertEqual(locked.exception.code, "RESOURCE_DENIED")
        except DeskWeaveError as error:
            if error.code == "LEASE_EXPIRED" or down_started is not None:
                latest, confirmed = renewal_trace
                caught = time.monotonic()

                def offsets(sample):
                    if sample is None:
                        return None
                    started, ended, outcome = sample
                    return (
                        round((started - caught) * 1000),
                        None if ended is None else round((ended - caught) * 1000),
                        outcome,
                    )

                down_ms = None if down_started is None else round((down_started - caught) * 1000)
                error.add_note(
                    f"{error.code}: client offsets from catch (ms; start, end, outcome); "
                    f"last background attempt={offsets(latest)}; "
                    f"last background confirmation={offsets(confirmed)}; "
                    f"foreground renew={offsets(foreground_renewal)}; seg_down start={down_ms}"
                )
            raise
        finally:
            stop_renewing.set()
            engine_a.close()
            if renewal is not None:
                renewal.join(timeout=2)
            engine_b.close()
            if process is not None:
                self.assertEqual(process.wait(timeout=5), 0)


class HotkeyWaitTests(unittest.TestCase):
    def setUp(self):
        self.wait_for = DesktopLeaseAgentIntegrationTests()._wait_for_hotkey_test

    @unittest.skipUnless(sys.platform == "win32", "此用例检查 Windows 确认框测试夹具。")
    def test_waits_for_both_rearm_buttons_to_be_ready(self):
        from tests.engine.windows_input_fixture import _ready_rearm_dialog

        user = Mock()
        dialog, ok_button, cancel_button = 80, 81, 82
        stages = iter(
            (
                (0, None, None),
                (cancel_button, ok_button, None),
                (cancel_button, None, cancel_button),
                (cancel_button, None, None),
            )
        )

        def sample():
            cancel, hidden, disabled = next(stages)
            user.GetDlgItem.side_effect = (ok_button, cancel)
            user.IsWindowVisible.side_effect = lambda button: button != hidden
            user.IsWindowEnabled.side_effect = lambda button: button != disabled
            return _ready_rearm_dialog(user, dialog)

        with patch.object(time, "sleep") as sleep:
            ready = self.wait_for(sample, bool)
        self.assertEqual(ready, (dialog, {1: ok_button, 2: cancel_button}))
        self.assertEqual(sleep.call_count, 3)

    def test_accepts_match_before_deadline(self):
        with (
            patch.object(time, "monotonic", side_effect=(100, 104.99)),
            patch.object(time, "sleep") as sleep,
        ):
            self.assertEqual(
                self.wait_for(lambda: "ready", lambda value: value == "ready"), "ready"
            )
            sleep.assert_not_called()

    def test_rejects_match_at_or_after_deadline(self):
        for finished in (105, 106):
            with (
                self.subTest(finished=finished),
                patch.object(time, "monotonic", side_effect=(100, finished)),
                patch.object(time, "sleep") as sleep,
            ):
                with self.assertRaises(AssertionError):
                    self.wait_for(lambda: "ready", lambda value: value == "ready")
                sleep.assert_not_called()

    def test_retries_until_match_before_deadline(self):
        values = iter(("pending", "ready"))
        with (
            patch.object(time, "monotonic", side_effect=(100, 101, 104)),
            patch.object(time, "sleep") as sleep,
        ):
            self.assertEqual(
                self.wait_for(lambda: next(values), lambda value: value == "ready"), "ready"
            )
            sleep.assert_called_once_with(0.02)

    def test_rejects_unmatched_value_at_deadline(self):
        with (
            patch.object(time, "monotonic", side_effect=(100, 105)),
            patch.object(time, "sleep") as sleep,
        ):
            with self.assertRaises(AssertionError):
                self.wait_for(lambda: "pending", lambda value: value == "ready")
            sleep.assert_not_called()


class MuxChannelRegressionTests(unittest.TestCase):
    def _make_stub_process(self, channel):
        class _Closable:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class _StubPeer(_Closable):
            def _check_process(self):
                pass

        seen_nonces: list[bytes] = []

        def _confirmation_claim(_local, _peer, _owner, _ws, nonce, **_kw):
            seen_nonces.append(bytes(nonce))
            return b'{"claim":1}'

        proc = object.__new__(agent.AgentProcess)
        proc.session = "0" * 32
        proc.workspace_id = "ws-mux"
        proc.epoch = "a" * 64
        proc._stopping = threading.Event()
        proc._io = threading.RLock()
        proc._runtime_dir = _Closable()
        proc._owner_identity = ("dev", "ino")
        proc._channel = channel
        proc._signature = proc._registration_dir = proc._listener = None
        proc._process = proc._owner = None
        proc._peer = _StubPeer()
        proc._published = False
        proc.authority = type(
            "_StubAuth",
            (),
            {
                "seen_nonces": seen_nonces,
                "confirmation_claim": staticmethod(_confirmation_claim),
                "submit_signature": staticmethod(
                    lambda _c, _b: type("_Sig", (), {"close": lambda s: None})()
                ),
            },
        )()
        proc.local = object()
        return proc

    def test_frame_deadline_rounds_only_fractional_milliseconds_up(self):
        clock = Mock()
        with (
            patch("deskweave.transport.native._common.time", clock),
            patch("deskweave.process.control.time", clock),
        ):
            for origin in (0.0, 20.0, 100.0, 8192.0):
                clock.monotonic.return_value = origin
                for timeout, expected in (
                    (0.0001, 1),
                    (1.001, 1001),
                    (4.968, 4968),
                    (4.984, 4984),
                    (math.nextafter(4.984, math.inf), 4985),
                    (4.9840001, 4985),
                    (86_401, 86_400_000),
                ):
                    with self.subTest(origin=origin, timeout=timeout):
                        budget = agent.Budget(timeout)
                        self.assertEqual(agent.AgentProcess._deadline_ms(budget), expected)

    def test_frame_deadline_distinguishes_whole_waits_and_fractional_remainders(self):
        clock = Mock()
        with (
            patch("deskweave.transport.native._common.time", clock),
            patch("deskweave.process.control.time", clock),
        ):
            for origin, timeout, now, expected in (
                (20.0, 4.984, 20.125, 4859),
                (20.0, 4.984, 20.002, 4982),
                (20.0, 4.984, math.nextafter(20.002, -math.inf), 4983),
                (20.0, 4.984, 20.0020001, 4982),
                (8192.0, 4.984, 8192.005, 4979),
                (3.112, 27.295, 9.978, 20_429),
                (0.001, 1.001, 0.009, 993),
                (0.001, 4.98425, 0.001 + 0.00125, 4983),
                (4194304.000000007, 4.984, 4194304.001000007, 4983),
                (8388608.001, 4.984, 8388608.006, 4979),
            ):
                with self.subTest(origin=origin, timeout=timeout, now=now):
                    clock.monotonic.return_value = origin
                    budget = agent.Budget(timeout)
                    clock.monotonic.return_value = now
                    self.assertEqual(agent.AgentProcess._deadline_ms(budget), expected)

            # Lease resume narrows the deadline before wrapping the budget.
            clock.monotonic.return_value = 3.112
            budget = agent.Budget(40)
            budget.deadline = math.nextafter(3.112 + 27.295, -math.inf)
            clock.monotonic.return_value = 9.978
            self.assertEqual(agent.AgentProcess._deadline_ms(budget), 20_429)
            wrapped = agent.GuardedFrameWrite(budget, threading.Event())
            self.assertEqual(agent.AgentProcess._deadline_ms(wrapped), 20_429)

            clock.monotonic.return_value = 20.0
            budget = agent.Budget(4.984)
            budget.deadline = 20.125
            self.assertEqual(agent.AgentProcess._deadline_ms(budget), 125)
            clock.monotonic.return_value = budget.deadline
            with self.assertRaises(DeskWeaveError) as expired:
                agent.AgentProcess._deadline_ms(budget)
            self.assertEqual(expired.exception.code, "DEADLINE_EXCEEDED")

    def test_frame_deadline_deducts_wait_before_send_without_adding_a_tick(self):
        clock = Mock()
        clock.monotonic.return_value = 20.0
        channel = Mock()
        proc = self._make_stub_process(channel)

        def check_owner(*args):
            clock.monotonic.return_value = 20.002

        def reply(*, budget):
            return {
                "protocolVersion": "1.0",
                "kind": "response",
                "replyTo": channel.send.call_args.args[0]["id"],
                "ok": True,
                "result": {},
            }

        channel.receive.side_effect = reply
        with (
            patch("deskweave.transport.native._common.time", clock),
            patch("deskweave.process.control.time", clock),
            patch.object(agent, "_check_owner", check_owner),
        ):
            try:
                proc.call("lease.status", timeout=4.984)
                channel.send.assert_called_once()
                self.assertEqual(channel.send.call_args.args[0]["deadlineMs"], 4982)
            finally:
                proc.close()

    def test_caller_timeout_in_send_or_wait_preserves_healthy_concurrent_call(self):
        import queue

        class _DuplexChannel:
            def __init__(self):
                self.inbox: queue.Queue[dict | BaseException] = queue.Queue()
                self.sent: list[dict] = []
                self.closed = False
                self.send_gate = threading.Event()
                self.send_gate.set()
                self.send_entered = threading.Event()

            def send(self, value, *, budget):
                while not self.send_gate.is_set():
                    self.send_entered.set()
                    delay = budget.check()
                    self.send_gate.wait(delay)
                self.sent.append(value)

            def receive(self, *, budget):
                while True:
                    delay = budget.check()
                    if self.closed:
                        raise agent.closed()
                    try:
                        item = self.inbox.get(timeout=min(delay, 0.02))
                    except queue.Empty:
                        continue
                    if isinstance(item, BaseException):
                        raise item
                    return item

            def close(self):
                self.closed = True
                self.send_gate.set()
                self.inbox.put(agent.closed())

        chan = _DuplexChannel()
        proc = self._make_stub_process(chan)
        with (
            patch.object(agent, "_check_owner", return_value=None),
            patch.object(agent, "_signature_result", return_value=b"\x01" * 64),
        ):
            try:
                # 1. Slow caller times out waiting for its reply while reader is active.
                with self.assertRaises(DeskWeaveError) as caught:
                    proc.call("segment.submit", {"leaseId": "l1"}, timeout=0.05)
                self.assertEqual(caught.exception.code, "DEADLINE_EXCEEDED")
                self.assertFalse(chan.closed)
                slow_id = chan.sent[0]["id"]

                # 2. Healthy concurrent caller succeeds over the same intact channel.
                def _deliver_fast_then_late():
                    deadline = time.monotonic() + 2.0
                    while len(chan.sent) < 2:
                        if time.monotonic() >= deadline:
                            return
                        time.sleep(0.01)
                    fast_id = chan.sent[1]["id"]
                    chan.inbox.put(
                        {
                            "protocolVersion": "1.0",
                            "kind": "response",
                            "replyTo": fast_id,
                            "ok": True,
                            "result": {"leaseId": "l1", "generation": 1, "agentEpoch": "a" * 64},
                        }
                    )
                    chan.inbox.put(
                        {
                            "protocolVersion": "1.0",
                            "kind": "response",
                            "replyTo": slow_id,
                            "ok": True,
                            "result": {},
                        }
                    )

                feeder = threading.Thread(target=_deliver_fast_then_late, daemon=True)
                feeder.start()
                renew_res = proc.call("lease.renew", {"leaseId": "l1"}, timeout=2.0)
                self.assertEqual(renew_res["leaseId"], "l1")
                feeder.join(timeout=2)
                time.sleep(0.05)
                self.assertFalse(chan.closed)

                # 3. Caller timing out on _send_lock before writing does not abort shared channel.
                chan.send_gate.clear()
                chan.send_entered.clear()
                holder_results: list[dict] = []
                holder_errors: list[BaseException] = []

                def _run_holder():
                    try:
                        holder_results.append(
                            proc.call("lease.status", {"leaseId": "l1"}, timeout=2.0)
                        )
                    except BaseException as exc:
                        holder_errors.append(exc)

                holder = threading.Thread(target=_run_holder, daemon=True)
                holder.start()
                self.assertTrue(chan.send_entered.wait(2.0))
                with self.assertRaises(DeskWeaveError) as send_wait_err:
                    proc.call("segment.submit", {"leaseId": "l1"}, timeout=0.04)
                self.assertEqual(send_wait_err.exception.code, "DEADLINE_EXCEEDED")
                self.assertFalse(chan.closed)
                chan.send_gate.set()
                deadline = time.monotonic() + 2.0
                while not any(item.get("method") == "lease.status" for item in chan.sent[2:]):
                    if time.monotonic() >= deadline:
                        self.fail("Timed out waiting for lease.status frame")
                    time.sleep(0.01)
                status_id = next(
                    item["id"] for item in chan.sent[2:] if item["method"] == "lease.status"
                )
                chan.inbox.put(
                    {
                        "protocolVersion": "1.0",
                        "kind": "response",
                        "replyTo": status_id,
                        "ok": True,
                        "result": {"state": "active"},
                    }
                )
                holder.join(timeout=2)
                self.assertEqual(holder_errors, [])
                self.assertEqual(holder_results, [{"state": "active"}])
                self.assertFalse(chan.closed)
            finally:
                proc.close()

    def test_orphaned_probe_and_confirmation_replies_drain_without_breaking_session(self):
        import queue

        class _CtrlChannel:
            def __init__(self):
                self.inbox: queue.Queue[dict | BaseException] = queue.Queue()
                self.sent: list[dict] = []
                self.closed = False

            def send(self, value, *, budget):
                budget.check()
                self.sent.append(value)

            def receive(self, *, budget):
                while True:
                    delay = budget.check()
                    if self.closed:
                        raise agent.closed()
                    try:
                        item = self.inbox.get(timeout=min(delay, 0.02))
                    except queue.Empty:
                        continue
                    if isinstance(item, BaseException):
                        raise item
                    return item

            def close(self):
                self.closed = True
                self.inbox.put(agent.closed())

        chan = _CtrlChannel()
        proc = self._make_stub_process(chan)
        with (
            patch.object(agent, "_check_owner", return_value=None),
            patch.object(agent, "_signature_result", return_value=b"\x01" * 64),
        ):
            try:
                # 1. Timed-out probe orphans __pong__; delayed pong drains alongside RPC.
                with self.assertRaises(DeskWeaveError) as p_err:
                    proc.probe(timeout=0.04)
                self.assertEqual(p_err.exception.code, "DEADLINE_EXCEEDED")

                def _feed_pong_and_rpc():
                    deadline = time.monotonic() + 2.0
                    while not any(m.get("kind") == "request" for m in chan.sent):
                        if time.monotonic() >= deadline:
                            return
                        time.sleep(0.01)
                    rpc_id = next(m["id"] for m in chan.sent if m.get("kind") == "request")
                    chan.inbox.put({"kind": "agent.pong", "agentEpoch": "a" * 64})
                    chan.inbox.put(
                        {
                            "protocolVersion": "1.0",
                            "kind": "response",
                            "replyTo": rpc_id,
                            "ok": True,
                            "result": {"ok": True},
                        }
                    )

                feeder = threading.Thread(target=_feed_pong_and_rpc, daemon=True)
                feeder.start()
                res = proc.call("lease.status", {"leaseId": "l1"}, timeout=2.0)
                self.assertEqual(res, {"ok": True})
                feeder.join(timeout=2)
                self.assertFalse(chan.closed)

                # 2. Timed-out confirmation challenge drains stale nonce before retry.
                with self.assertRaises(DeskWeaveError) as c_err:
                    proc.register_resume_confirmation(
                        lease_id="l1",
                        pause_id="p1",
                        generation=1,
                        checkpoint_hash="0" * 64,
                        resume_plan_hash="1" * 64,
                        timeout=0.04,
                    )
                self.assertEqual(c_err.exception.code, "DEADLINE_EXCEEDED")

                def _feed_confirm_sequence():
                    time.sleep(0.02)
                    # Stale challenge from timed-out call
                    chan.inbox.put(
                        {
                            "kind": "agent.confirmation.challenge",
                            "version": 1,
                            "agentEpoch": "a" * 64,
                            "nonce": [1] * 32,
                        }
                    )
                    deadline = time.monotonic() + 2.0
                    req_kind = "agent.confirmation.challenge.request"
                    while sum(1 for m in chan.sent if m.get("kind") == req_kind) < 2:
                        if time.monotonic() >= deadline:
                            return
                        time.sleep(0.01)
                    chan.inbox.put(
                        {
                            "kind": "agent.confirmation.challenge",
                            "version": 1,
                            "agentEpoch": "a" * 64,
                            "nonce": [2] * 32,
                        }
                    )
                    reg_kind = "agent.confirmation.register"
                    while not any(m.get("kind") == reg_kind for m in chan.sent):
                        if time.monotonic() >= deadline:
                            return
                        time.sleep(0.01)
                    chan.inbox.put(
                        {
                            "kind": "agent.confirmation.registered",
                            "confirmationGrant": "f" * 64,
                            "expiresInMs": 5000,
                        }
                    )

                c_feeder = threading.Thread(target=_feed_confirm_sequence, daemon=True)
                c_feeder.start()
                grant = proc.register_resume_confirmation(
                    lease_id="l1",
                    pause_id="p1",
                    generation=1,
                    checkpoint_hash="0" * 64,
                    resume_plan_hash="1" * 64,
                    timeout=2.0,
                )
                self.assertEqual(grant, "f" * 64)
                self.assertEqual(proc.authority.seen_nonces, [bytes([2] * 32)])
                c_feeder.join(timeout=2)
                self.assertFalse(chan.closed)
            finally:
                proc.close()

    def test_concurrent_close_during_exchange_frame_raises_transport_closed(self):
        import queue

        class _ClosingChannel:
            def __init__(self):
                self.inbox: queue.Queue[dict | BaseException] = queue.Queue()
                self.sent_event = threading.Event()
                self.closed = False

            def send(self, _value, *, budget):
                budget.check()
                self.sent_event.set()

            def receive(self, *, budget):
                while True:
                    delay = budget.check()
                    if self.closed:
                        raise agent.closed()
                    try:
                        item = self.inbox.get(timeout=min(delay, 0.02))
                    except queue.Empty:
                        continue
                    if isinstance(item, BaseException):
                        raise item
                    return item

            def close(self):
                self.closed = True
                self.inbox.put(agent.closed())

        chan = _ClosingChannel()
        proc = self._make_stub_process(chan)
        with patch.object(agent, "_check_owner", return_value=None):
            close_errors: list[BaseException] = []

            def _close_proc():
                try:
                    chan.sent_event.wait(2.0)
                    proc.close()
                except BaseException as exc:
                    close_errors.append(exc)

            closer = threading.Thread(target=_close_proc, daemon=True)
            closer.start()
            with self.assertRaises(DeskWeaveError) as caught:
                proc.call("lease.acquire", {"runId": "r1"}, timeout=2.0)
            self.assertEqual(caught.exception.code, "TRANSPORT_CLOSED")
            closer.join(timeout=2)
            self.assertEqual(close_errors, [])

    def test_reader_fatal_error_while_draining_orphan_marks_not_running_and_aborts_on_next_call(
        self,
    ):
        import queue

        class _QueueChannel:
            def __init__(self):
                self.inbox: queue.Queue[dict | BaseException] = queue.Queue()
                self.sent: list[dict] = []
                self.closed = False

            def send(self, value, *, budget):
                budget.check()
                self.sent.append(value)

            def receive(self, *, budget):
                while True:
                    delay = budget.check()
                    if self.closed:
                        raise agent.closed()
                    try:
                        item = self.inbox.get(timeout=min(delay, 0.02))
                    except queue.Empty:
                        continue
                    if isinstance(item, BaseException):
                        raise item
                    return item

            def close(self):
                self.closed = True
                self.inbox.put(agent.closed())

        chan = _QueueChannel()
        proc = self._make_stub_process(chan)
        runtime_dir = proc._runtime_dir
        peer = proc._peer
        with patch.object(agent, "_check_owner", return_value=None):
            try:
                self.assertTrue(proc.running)
                with self.assertRaises(DeskWeaveError) as t_err:
                    proc.call("segment.submit", {"leaseId": "l1"}, timeout=0.04)
                self.assertEqual(t_err.exception.code, "DEADLINE_EXCEEDED")

                chan.inbox.put(DeskWeaveError("RESOURCE_DENIED", "owner mismatch"))
                deadline = time.monotonic() + 2.0
                while True:
                    with proc._mux_lock:
                        if proc._reader_thread is None:
                            break
                    if time.monotonic() >= deadline:
                        self.fail("Timed out waiting for reader thread exit on fatal error")
                    time.sleep(0.01)

                self.assertFalse(proc.running)
                with self.assertRaises(DeskWeaveError) as p_err:
                    proc.probe(timeout=1.0)
                self.assertEqual(p_err.exception.code, "RESOURCE_DENIED")
                self.assertTrue(proc._stopping.is_set())
                self.assertTrue(runtime_dir.closed)
                self.assertTrue(peer.closed)
                self.assertFalse(proc.running)
            finally:
                proc.close()

    def test_caller_cancel_during_channel_send_preserves_healthy_concurrent_call(self):
        import queue

        class _CancelOnSendChannel:
            def __init__(self, cancel_ev: threading.Event):
                self.inbox: queue.Queue[dict | BaseException] = queue.Queue()
                self.sent: list[dict] = []
                self.closed = False
                self._cancel_ev = cancel_ev

            def send(self, value, *, budget):
                if value.get("method") == "segment.submit":
                    self._cancel_ev.set()
                    budget.check()
                self.sent.append(value)

            def receive(self, *, budget):
                while True:
                    delay = budget.check()
                    if self.closed:
                        raise agent.closed()
                    try:
                        item = self.inbox.get(timeout=min(delay, 0.02))
                    except queue.Empty:
                        continue
                    if isinstance(item, BaseException):
                        raise item
                    return item

            def close(self):
                self.closed = True
                self.inbox.put(agent.closed())

        cancel_ev = threading.Event()
        chan = _CancelOnSendChannel(cancel_ev)
        proc = self._make_stub_process(chan)
        with patch.object(agent, "_check_owner", return_value=None):
            try:
                h_results: list[dict] = []
                h_errors: list[BaseException] = []

                def _run_healthy():
                    try:
                        h_results.append(proc.call("lease.status", {"leaseId": "l1"}, timeout=2.0))
                    except BaseException as exc:
                        h_errors.append(exc)

                healthy = threading.Thread(target=_run_healthy, daemon=True)
                healthy.start()
                deadline = time.monotonic() + 2.0
                while not any(m.get("method") == "lease.status" for m in chan.sent):
                    if time.monotonic() >= deadline:
                        self.fail("Timed out waiting for healthy caller send")
                    time.sleep(0.01)

                with self.assertRaises(DeskWeaveError) as c_err:
                    proc.call(
                        "segment.submit",
                        {"leaseId": "l1"},
                        timeout=2.0,
                        cancel=cancel_ev,
                    )
                self.assertEqual(c_err.exception.code, "CANCELLED")
                self.assertFalse(chan.closed)

                h_id = next(m["id"] for m in chan.sent if m.get("method") == "lease.status")
                t_id = next(m["id"] for m in chan.sent if m.get("method") == "segment.submit")
                chan.inbox.put(
                    {
                        "protocolVersion": "1.0",
                        "kind": "response",
                        "replyTo": h_id,
                        "ok": True,
                        "result": {"state": "active"},
                    }
                )
                chan.inbox.put(
                    {
                        "protocolVersion": "1.0",
                        "kind": "response",
                        "replyTo": t_id,
                        "ok": True,
                        "result": {},
                    }
                )
                healthy.join(timeout=2)
                self.assertEqual(h_errors, [])
                self.assertEqual(h_results, [{"state": "active"}])
                deadline = time.monotonic() + 2.0
                while True:
                    with proc._mux_lock:
                        if proc._reader_thread is None:
                            break
                    if time.monotonic() >= deadline:
                        self.fail("Timed out waiting for orphan drain")
                    time.sleep(0.01)
                self.assertFalse(chan.closed)
            finally:
                proc.close()

    def test_send_lock_wait_decrements_deadline_ms_and_bounds_channel_send_budget(self):
        import queue

        class _SendBudgetChannel:
            def __init__(self):
                self.inbox: queue.Queue[dict | BaseException] = queue.Queue()
                self.sent: list[dict] = []
                self.send_budgets: list[object] = []
                self.closed = False
                self.block_send = False

            def send(self, value, *, budget):
                self.send_budgets.append(budget)
                if self.block_send:
                    while True:
                        delay = budget.check()
                        time.sleep(min(delay, 0.02))
                budget.check()
                self.sent.append(value)

            def receive(self, *, budget):
                while True:
                    delay = budget.check()
                    if self.closed:
                        raise agent.closed()
                    try:
                        item = self.inbox.get(timeout=min(delay, 0.02))
                    except queue.Empty:
                        continue
                    if isinstance(item, BaseException):
                        raise item
                    return item

            def close(self):
                self.closed = True
                self.inbox.put(agent.closed())

        chan = _SendBudgetChannel()
        proc = self._make_stub_process(chan)
        proc._ensure_mux()
        with patch.object(agent, "_check_owner", return_value=None):
            try:
                # 1. Holding _send_lock for ~140ms decrements request deadlineMs and send_budget.
                lock_held = threading.Event()

                def _hold_lock(duration_s: float):
                    with proc._send_lock:
                        lock_held.set()
                        time.sleep(duration_s)

                t_hold = threading.Thread(target=_hold_lock, args=(0.14,), daemon=True)
                t_hold.start()
                self.assertTrue(lock_held.wait(1.0))

                def _reply_when_sent():
                    deadline = time.monotonic() + 2.0
                    while not chan.sent:
                        if time.monotonic() >= deadline:
                            return
                        time.sleep(0.01)
                    req = chan.sent[-1]
                    chan.inbox.put(
                        {
                            "protocolVersion": "1.0",
                            "kind": "response",
                            "replyTo": req["id"],
                            "ok": True,
                            "result": {"state": "active"},
                        }
                    )

                replier = threading.Thread(target=_reply_when_sent, daemon=True)
                replier.start()
                res = proc.call("lease.status", {"leaseId": "l1"}, timeout=0.4)
                self.assertEqual(res, {"state": "active"})
                t_hold.join(timeout=2)
                replier.join(timeout=2)
                self.assertEqual(len(chan.sent), 1)
                self.assertLessEqual(chan.sent[0]["deadlineMs"], 320)
                rem_at_send = chan.send_budgets[0].deadline - time.monotonic()
                self.assertLess(rem_at_send, 0.35)

                # 2. Blocking inside channel.send respects remaining caller budget (not 10s).
                chan.block_send = True
                t_start = time.monotonic()
                with self.assertRaises(DeskWeaveError) as send_err:
                    proc.call("segment.submit", {"leaseId": "l2"}, timeout=0.08)
                self.assertEqual(send_err.exception.code, "DEADLINE_EXCEEDED")
                self.assertLess(time.monotonic() - t_start, 0.5)
                self.assertTrue(chan.closed)
            finally:
                proc.close()

        # 3. _send_lock contention past caller timeout raises DEADLINE_EXCEEDED safely.
        chan2 = _SendBudgetChannel()
        proc2 = self._make_stub_process(chan2)
        proc2._ensure_mux()
        with patch.object(agent, "_check_owner", return_value=None):
            try:
                lock_held2 = threading.Event()

                def _hold_long():
                    with proc2._send_lock:
                        lock_held2.set()
                        time.sleep(0.14)

                t_hold2 = threading.Thread(target=_hold_long, daemon=True)
                t_hold2.start()
                self.assertTrue(lock_held2.wait(1.0))
                with self.assertRaises(DeskWeaveError) as wait_err:
                    proc2.call("segment.submit", {"leaseId": "l3"}, timeout=0.05)
                self.assertEqual(wait_err.exception.code, "DEADLINE_EXCEEDED")
                t_hold2.join(timeout=2)
                self.assertEqual(chan2.sent, [])
                self.assertFalse(chan2.closed)
            finally:
                proc2.close()


if __name__ == "__main__":
    unittest.main()
