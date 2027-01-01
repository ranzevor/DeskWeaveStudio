from __future__ import annotations

import hashlib
import multiprocessing
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave import agent
from deskweave.adapters.workspace import Workspace
from deskweave.coordination.directory import runtime_directory
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from deskweave.process._wire import write_frame
from deskweave.transport.native import Installation, NativeChannel, NativeListener, ProcessBinding
from deskweave.transport.native._common import Budget, InitializationError
from tests.engine.test_native import installation, installed

_ROOT = Path(__file__).resolve().parents[2]
_FIXTURE = _ROOT / "target" / "agent-fixture" / "debug"
_SUFFIX = ".exe" if sys.platform == "win32" else ""
_BINARY = _FIXTURE / ("deskweave-agent" + _SUFFIX)
_SIGNER = _FIXTURE / "examples" / ("agent-test-authority" + _SUFFIX)


def _agent_fixture_mode(installation, flag):
    spawn = subprocess.Popen

    def spawn_fixture(command, **kwargs):
        if command == [str(installation.executable.path)]:
            command = [*command, flag]
        return spawn(command, **kwargs)

    return patch.object(agent.subprocess, "Popen", side_effect=spawn_fixture)


def _sign(claim, budget):
    return subprocess.run(
        [str(_SIGNER)],
        input=claim,
        capture_output=True,
        check=True,
        timeout=agent.remaining(budget),
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    ).stdout


class _SignatureRequest:
    def __init__(self, claim, budget):
        budget.check_time()
        self.process = subprocess.Popen(
            [str(_SIGNER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        try:
            with self.process.stdin:
                self.process.stdin.write(claim)
        except BaseException as error:
            try:
                self.close()
            except BaseException as closing:
                raise InitializationError(self, [error, closing]) from None
            raise

    def poll(self):
        code = self.process.poll()
        if code is None:
            return None
        return self.process.stdout.read(65) if code == 0 else b""

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        self.process.stdout.close()


def _agent_installation():
    image = installed(_BINARY)
    requirement = None
    if sys.platform == "darwin":
        result = subprocess.run(
            ["/usr/bin/codesign", "-d", "-r-", str(image.path)],
            text=True,
            capture_output=True,
            check=True,
        )
        requirement = (result.stdout + result.stderr).split("designated => ", 1)[1].splitlines()[0]
    schema = installed(_ROOT / "contracts" / "agent.schema.json")
    return Installation(image, (schema,), requirement)


def _contender(root, start, finish, results, workspace_id="contender-ws", idle_grace=0.15):
    scope = hashlib.sha256(os.fsencode(root)).hexdigest()
    with (
        ProcessBinding(os.getpid(), installation(), instance_epoch="contender") as local,
        patch.object(agent, "_runtime", side_effect=lambda _: runtime_directory(local, root)),
        patch.object(agent, "_scope", return_value=scope),
    ):
        peer = _agent_installation()
        if not start.wait(20):
            raise TimeoutError("未收到启动信号。")
        try:
            authority = agent.AgentAuthority((local,), _SignatureRequest)
            with agent.AgentProcess(
                local, peer, authority, workspace_id=workspace_id, idle_grace=idle_grace
            ) as instance:
                epoch = instance.probe()
                results.put(("ready", (instance.pid, epoch, instance.created)))
                if not finish.wait(30):
                    raise TimeoutError("未收到关闭信号。")
        except DeskWeaveError as error:
            results.put((error.code, None))


class DesktopAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (_BINARY.is_file() and _SIGNER.is_file()):
            message = "请先构建 Desktop Agent 和启动授权测试程序。"
            if os.environ.get("DESKWEAVE_AGENT_TEST_REQUIRED") == "1":
                raise RuntimeError(message)
            raise unittest.SkipTest(message)
        cls.host_installation = installation()
        cls.agent_installation = _agent_installation()

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="dw-agent-")))
        self.runtime = self.root / "runtime"
        self.local = self.stack.enter_context(
            ProcessBinding(os.getpid(), self.host_installation, instance_epoch="engine-test")
        )
        self.stack.enter_context(
            patch.object(
                agent, "_runtime", side_effect=lambda _: runtime_directory(self.local, self.runtime)
            )
        )
        scope = hashlib.sha256(os.fsencode(self.runtime)).hexdigest()
        self.stack.enter_context(patch.object(agent, "_scope", return_value=scope))
        self.authority = agent.AgentAuthority((self.local,), _SignatureRequest)

    def _start(
        self,
        *,
        installation=None,
        authority=None,
        cancel=None,
        workspace_id="workspace",
        idle_grace=0.15,
    ):
        return agent.AgentProcess(
            self.local,
            installation if installation is not None else self.agent_installation,
            authority if authority is not None else self.authority,
            workspace_id=workspace_id,
            cancel=cancel,
            idle_grace=idle_grace,
        )

    def _start_with_engine(self, engine, *, authority=None, idle_grace=0.15):
        return engine.start_desktop_agent(
            self.local,
            self.agent_installation,
            authority if authority is not None else self.authority,
            idle_grace=idle_grace,
        )

    def _read_error(self, code, function):
        with self.assertRaises(DeskWeaveError) as caught:
            function()
        self.assertEqual(caught.exception.code, code)

    def test_trajectory_upload_crosses_chunk_boundary_on_independent_connections(self):
        claims = []

        def sign(claim, budget):
            if chunk := loads(claim).get("resourceChunk"):
                claims.append(chunk)
            return _SignatureRequest(claim, budget)

        authority = agent.AgentAuthority((self.local,), sign)
        # Saved assets retain JSON integer-valued floats byte for byte.
        raw = (
            b'{"formatVersion":"1.1","coordinateMode":"event","events":['
            b'{"kind":"text","text":"a","atUs":-0.0},'
            b'{"kind":"text","text":"b","atUs":2.0},'
            b'{"kind":"text","text":"c","atUs":1e3}]}'
        )
        boundary = 4 * 1024 * 1024
        data = b" " * (boundary - 1) + raw
        with _agent_fixture_mode(self.agent_installation, "--test-emergency-desktop"):
            first = self._start(authority=authority)
        with first, self._start(authority=authority) as attached:
            send = NativeChannel._send_resource_chunk

            def send_block(channel, block, *, budget):
                # While the block stream is waiting for bytes, the control session stays usable.
                self.assertIsNot(channel, attached._channel)
                self.assertEqual(attached.probe(), attached.epoch)
                send(channel, block, budget=budget)

            with patch.object(NativeChannel, "_send_resource_chunk", send_block):
                result = attached.upload_trajectory(data)
            self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(result["length"], len(data))
            self.assertEqual(result["mediaType"], "application/json")
            self.assertEqual(len(claims), 2)
            upload = claims[0]["uploadId"]
            for chunk, offset in zip(claims, (0, boundary), strict=True):
                self.assertEqual(
                    chunk,
                    {
                        "session": attached.session,
                        "uploadId": upload,
                        "offset": offset,
                        "length": min(boundary, len(data) - offset),
                    },
                )
            self.assertNotEqual(upload, result["resourceId"])
            self.assertEqual(attached.resource_seal(upload), result)
            self._read_error("RESOURCE_DENIED", lambda: attached.resource_write(upload, 0, raw))
            self.assertEqual(first.probe(), attached.probe())

    def test_trajectory_pause_before_chunk_write_keeps_control_session(self):
        data = (
            b'{"formatVersion":"1.1","coordinateMode":"event",'
            b'"events":[{"kind":"text","text":"a","atUs":0}]}'
        )
        uploads = []
        paused = False
        send = NativeChannel._send_resource_chunk

        def sign(claim, budget):
            if chunk := loads(claim).get("resourceChunk"):
                uploads.append(chunk["uploadId"])
            return _SignatureRequest(claim, budget)

        def pause_before_write(channel, block, *, budget):
            nonlocal paused
            paused = True
            send(channel, block, budget=budget)

        def check():
            if paused:
                raise DeskWeaveError("RESOURCE_DENIED", "合成运行已经暂停。")

        authority = agent.AgentAuthority((self.local,), sign)
        with _agent_fixture_mode(self.agent_installation, "--test-emergency-desktop"):
            instance = self._start(authority=authority)
        with instance:
            with patch.object(NativeChannel, "_send_resource_chunk", pause_before_write):
                self._read_error(
                    "RESOURCE_DENIED", lambda: instance.upload_trajectory(data, checkpoint=check)
                )
            self.assertTrue(paused)
            self.assertEqual(instance.probe(), instance.epoch)
            # Accepting offset zero proves the paused transfer did not advance the upload.
            (upload,) = uploads
            self.assertEqual(instance.resource_write(upload, 0, data), len(data))
            self.assertEqual(instance.resource_seal(upload)["length"], len(data))

    def test_trajectory_upload_is_owned_by_the_preparing_control_session(self):
        data = (_ROOT / "examples" / "authoring" / "edited-trajectory.json").read_bytes()
        with _agent_fixture_mode(self.agent_installation, "--test-emergency-desktop"):
            first = self._start()
        with first, self._start() as other:
            prepared = first.resource_prepare(len(data), hashlib.sha256(data).hexdigest())
            upload = prepared["uploadId"]
            self._read_error("RESOURCE_DENIED", lambda: other.resource_write(upload, 0, data))
            self._read_error("RESOURCE_DENIED", lambda: other.resource_seal(upload))
            self.assertEqual(first.resource_write(upload, 0, data[:7]), 7)
            self._read_error("CONTENT_INCOMPLETE", lambda: first.resource_seal(upload))
            self._read_error(
                "CONTENT_OFFSET_CONFLICT", lambda: first.resource_write(upload, 0, data)
            )
            self.assertEqual(first.resource_write(upload, 7, data[7:]), len(data))
            self.assertEqual(first.resource_seal(upload)["length"], len(data))
            first.close()
            with self._start() as reconnected:
                self.assertEqual(reconnected.epoch, other.epoch)
                self._read_error("RESOURCE_DENIED", lambda: reconnected.resource_seal(upload))
                self.assertEqual(reconnected.probe(), other.probe())

    def test_trajectory_owner_change_during_transfer_revokes_original_connection(self):
        with _agent_fixture_mode(self.agent_installation, "--test-emergency-desktop"):
            first = self._start()
        with first, self._start() as other:
            data = b"{}"
            upload = first.resource_prepare(len(data), hashlib.sha256(data).hexdigest())["uploadId"]
            send = NativeChannel._send_resource_chunk
            check = agent._check_owner
            transferred = False

            def send_last_block(channel, block, *, budget):
                nonlocal transferred
                send(channel, block, budget=budget)
                transferred = True

            def check_owner(runtime, expected):
                if transferred:
                    raise DeskWeaveError("RESOURCE_DENIED", "合成所有权变更。")
                check(runtime, expected)

            with (
                patch.object(NativeChannel, "_send_resource_chunk", send_last_block),
                patch.object(agent, "_check_owner", check_owner),
            ):
                self._read_error("RESOURCE_DENIED", lambda: first.resource_write(upload, 0, data))
            self.assertTrue(transferred)
            self.assertFalse(first.running)
            self.assertEqual(other.probe(), other.epoch)

    def test_trajectory_bad_digest_and_unpaired_events_discard_the_upload(self):
        unpaired = (_ROOT / "examples" / "invalid" / "unpaired-trajectory.json").read_bytes()
        with _agent_fixture_mode(self.agent_installation, "--test-emergency-desktop"):
            instance = self._start()
        with instance:
            fractional = (
                _ROOT / "examples" / "platform" / "invalid-v10-fractional.json"
            ).read_bytes()
            future = dumps(
                {
                    "formatVersion": "2.0",
                    "coordinateMode": "event",
                    "events": [{"kind": "text", "text": "ok", "atUs": 0}],
                }
            )
            for data, digest, code in (
                (unpaired, "0" * 64, "CONTENT_HASH_MISMATCH"),
                (unpaired, hashlib.sha256(unpaired).hexdigest(), "INVALID_CONTENT"),
                (future, hashlib.sha256(future).hexdigest(), "SCHEMA_UNSUPPORTED"),
                (fractional, hashlib.sha256(fractional).hexdigest(), "SCHEMA_UNSUPPORTED"),
            ):
                upload = instance.resource_prepare(float(len(data)), digest)["uploadId"]
                instance.resource_write(upload, 0, data)
                for expected in (code, "RESOURCE_DENIED"):
                    with self.assertRaises(DeskWeaveError) as caught:
                        instance.resource_seal(upload)
                    self.assertEqual(caught.exception.code, expected)
            self.assertEqual(instance.probe(), instance.epoch)

    def test_local_emergency_confirmation_round_trips_with_signed_origin(self):
        claims = []

        def sign_local(claim, budget):
            claims.append(loads(claim))
            return _SignatureRequest(claim, budget)

        authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=sign_local
        )
        # Keep the real native channel and Agent process, with a simulated ready hotkey.
        with _agent_fixture_mode(self.agent_installation, "--test-emergency-desktop"):
            first = self._start(authority=authority)
        with first, self._start(authority=authority) as other:
            self.assertEqual(first.pid, other.pid)
            self.assertEqual(first.workspace_id, other.workspace_id)
            self.assertNotEqual(first.session, other.session)

            purpose = "emergency.rearm"
            origin = {"window_id": "native-window", "client_id": "local-client"}
            old_generation = first.call("emergency.stop", {})["generation"]
            old_grant = first.register_emergency_confirmation(purpose, old_generation, **origin)
            old_nonce = claims[-1]["authorization"]["nonce"]

            generation = first.call("emergency.stop", {})["generation"]
            self.assertEqual(generation, old_generation + 1)
            self._read_error(
                "RESOURCE_DENIED",
                lambda: first.redeem_emergency_confirmation(
                    purpose, old_generation, old_grant, **origin
                ),
            )

            grant = first.register_emergency_confirmation(purpose, generation, **origin)
            registration = claims[-1]
            self.assertEqual(registration["authorization"]["kind"], "register")
            self.assertEqual(len(bytes(registration["authorization"]["nonce"])), 32)
            self.assertNotEqual(registration["authorization"]["nonce"], old_nonce)
            self.assertEqual(
                registration["origin"],
                {
                    "agentEpoch": first.epoch,
                    "sessionId": first.session,
                    "workspaceId": first.workspace_id,
                    "windowId": origin["window_id"],
                    "clientId": origin["client_id"],
                },
            )

            for case, client, source in (
                ("different session", other, origin),
                ("different window", first, {**origin, "window_id": "other-window"}),
                ("different client", first, {**origin, "client_id": "other-client"}),
            ):
                with self.subTest(case=case):
                    with self.assertRaises(DeskWeaveError) as denied:
                        client.redeem_emergency_confirmation(purpose, generation, grant, **source)
                    self.assertEqual(denied.exception.code, "RESOURCE_DENIED")

            exchange = first._call_with_budget

            def with_changed_envelope(*, changed_method=None, changed_id=False):
                def call(method, params, budget, validator, *, request_id, before_submit=None):
                    wire_id = request_id
                    if changed_id:
                        first_digit = "1" if request_id[0] == "0" else "0"
                        wire_id = first_digit + request_id[1:]
                    return exchange(
                        changed_method or method,
                        params,
                        budget,
                        validator,
                        request_id=wire_id,
                        before_submit=before_submit,
                    )

                return patch.object(first, "_call_with_budget", side_effect=call)

            # Keep the valid signed claim and change one wire field at a time.
            for mismatch in (
                {"changed_method": "emergency.takeover.complete"},
                {"changed_id": True},
            ):
                with self.subTest(mismatch=mismatch), with_changed_envelope(**mismatch):
                    self._read_error(
                        "ACCESS_DENIED",
                        lambda: first.redeem_emergency_confirmation(
                            purpose, generation, grant, **origin
                        ),
                    )

            self.assertEqual(
                first.emergency_status(),
                {
                    "state": "locked",
                    "generation": generation,
                    "cleanup": "notRequired",
                    "requiresManualTakeover": False,
                },
            )
            armed = first.redeem_emergency_confirmation(purpose, generation, grant, **origin)
            self.assertEqual(armed, {"state": "armed", "generation": generation + 1})
            self._read_error(
                "RESOURCE_DENIED",
                lambda: first.redeem_emergency_confirmation(purpose, generation, grant, **origin),
            )
            self.assertEqual(first.emergency_status()["generation"], armed["generation"])

    def test_bound_rearm_rechecks_window_and_client_after_registration(self):
        engine = Engine(Workspace(self.root / "window-host", create=True))
        self.stack.callback(engine.close)
        authority = agent.AgentAuthority(
            (self.local,), _SignatureRequest, submit_local_emergency_signature=_SignatureRequest
        )
        with _agent_fixture_mode(self.agent_installation, "--test-emergency-desktop"):
            client = self._start_with_engine(engine, authority=authority)
        generation = client.call("emergency.stop", {})["generation"]
        locked = client.emergency_status()
        register = client.register_emergency_confirmation

        def confirm(expected_generation, checkpoint):
            self.assertEqual(expected_generation, generation)
            checkpoint()
            return True

        def check_change(change, error):
            session = engine.open_session("test-window-host", set(), local=True)
            native = Mock(window_id="test-owned-window")
            native.confirm_rearm.side_effect = confirm
            signed = []

            def sign_local(claim, budget):
                proof = loads(claim)
                kind = proof["authorization"]["kind"]
                self.assertEqual(proof["origin"]["windowId"], native.window_id)
                signed.append(kind)
                request = _SignatureRequest(claim, budget)
                if kind == "redeem" and change == "revoke-during-signature":
                    engine.revoke_client(session.client_id)
                return request

            def register_then_change(*args, **kwargs):
                grant = register(*args, **kwargs)
                if change == "foreground":
                    native.check_foreground.side_effect = DeskWeaveError(
                        "RESOURCE_DENIED", "合成窗口已离开前台。"
                    )
                elif change == "new-session":
                    engine.close_session(session.id)
                    replacement = engine.open_session(session.client_id, set(), local=True)
                    self.assertNotEqual(replacement.id, session.id)
                elif change == "revoked":
                    engine.revoke_client(session.client_id)
                return grant

            with (
                patch.object(authority, "submit_local_emergency_signature", sign_local),
                patch("deskweave.engine.emergency._bind_native_window", return_value=native),
                patch.object(client, "register_emergency_confirmation", register_then_change),
                engine.bind_windows_emergency_window(session, 123) as window,
            ):
                self._read_error(error, lambda: window.confirm_rearm(generation))
            native.confirm_rearm.assert_called_once()
            native.close.assert_called_once()
            expected = (
                ["register", "redeem"] if change == "revoke-during-signature" else ["register"]
            )
            self.assertEqual(signed, expected)
            self.assertEqual(client.emergency_status(), locked)

        for case, expected in (
            ("foreground", "RESOURCE_DENIED"),
            ("new-session", "ACCESS_DENIED"),
            ("revoked", "ACCESS_DENIED"),
            ("revoke-during-signature", "ACCESS_DENIED"),
        ):
            with self.subTest(change=case):
                check_change(case, expected)

    def test_engine_connects_reuses_and_reaps_agent(self):
        engine = Engine(Workspace(self.root / "workspace", create=True))
        try:
            self.assertNotIn("agent.ping", engine.methods)
            instance = self._start_with_engine(engine)
            process = instance._process
            self.assertTrue(instance.created)
            self.assertEqual(instance.workspace_id, engine.workspace.id)
            self.assertTrue(agent._is_session_id(instance.session))
            self.assertNotEqual(instance.pid, os.getpid())
            self.assertEqual(instance.probe(), instance.epoch)
            self.assertIs(instance, self._start_with_engine(engine))
            with self.assertRaises(ValueError):
                self._start_with_engine(engine, idle_grace=0.01)
        finally:
            engine.close()
        self.assertEqual(process.wait(timeout=5), 0)
        self._read_error("TRANSPORT_CLOSED", instance.probe)

    def test_concurrent_engines_share_single_agent(self):
        context = multiprocessing.get_context("spawn")
        start, finish, results = context.Event(), context.Event(), context.Queue()
        contenders = [
            context.Process(
                target=_contender,
                args=(self.runtime, start, finish, results, f"ws-{index}", 0.15),
            )
            for index in range(2)
        ]
        with runtime_directory(self.local, self.runtime):
            pass
        active = []
        exit_codes = []
        try:
            for contender in contenders:
                contender.start()
                active.append(contender)
            start.set()
            records = [results.get(timeout=25), results.get(timeout=25)]
            self.assertEqual([record[0] for record in records], ["ready", "ready"])
            pids = {record[1][0] for record in records}
            epochs = {record[1][1] for record in records}
            created_flags = [record[1][2] for record in records]
            self.assertEqual(len(pids), 1)
            self.assertEqual(len(epochs), 1)
            self.assertCountEqual(created_flags, [True, False])
        finally:
            finish.set()
            start.set()
            for contender in active:
                contender.join(8)
                if contender.is_alive():
                    contender.kill()
                    contender.join(5)
                exit_codes.append(contender.exitcode)
                if contender.exitcode is not None:
                    contender.close()
            results.close()
            results.join_thread()
        self.assertEqual(exit_codes, [0, 0])
        with self._start() as instance:
            self.assertEqual(instance.probe(), instance.epoch)

    def test_shared_agent_survives_launcher_exit_and_exits_after_idle_grace(self):
        engine_a = Engine(Workspace(self.root / "workspace-a", create=True))
        engine_b = Engine(Workspace(self.root / "workspace-b", create=True))
        authority_b = agent.AgentAuthority((self.local,), _SignatureRequest)
        try:
            first = self._start_with_engine(engine_a, idle_grace=0.15)
            process = first._process
            second = self._start_with_engine(engine_b, authority=authority_b, idle_grace=0.15)
            self.assertTrue(first.created)
            self.assertFalse(second.created)
            self.assertEqual(second.pid, first.pid)
            self.assertEqual(second.epoch, first.epoch)
            self.assertNotEqual(second.session, first.session)
            self.assertEqual(second.workspace_id, engine_b.workspace.id)
            engine_a.close()
            threading.Event().wait(0.35)
            self.assertIsNone(process.poll())
            self.assertEqual(second.probe(), first.epoch)
        finally:
            engine_a.close()
            engine_b.close()
        self.assertEqual(process.wait(timeout=5), 0)

    def test_public_input_submit_has_one_winner_across_workspaces(self):
        from queue import SimpleQueue

        from deskweave.engine.input_task import InputTask
        from tests.engine.test_input_jobs import submit
        from tests.engine.test_run_text_agent import transmitted_inputs

        def open_client(name):
            workspace = self.stack.enter_context(Workspace(self.root / name, create=True))
            engine = Engine(workspace, clock=lambda: 1_800_000_000.0, monotonic=lambda: 0.0)
            self.stack.callback(engine.close)
            session = engine.open_session(name, {"desktop.input"}, local=True)

            def request(method, params, *, request_id=None, ok=True):
                reply = engine.dispatch(
                    session.id,
                    {
                        "protocolVersion": "1.0",
                        "kind": "request",
                        "id": request_id or secrets.token_hex(16),
                        "session": session.id,
                        "workspace": workspace.id,
                        "method": method,
                        "deadlineMs": 30000,
                        "params": params,
                    },
                )
                self.assertEqual(reply["ok"], ok, (method, (reply.get("error") or {}).get("code")))
                return reply["result" if ok else "error"]

            return engine, request

        def assert_finished(request, peer, task, job, request_id, intent, writes, previous=()):
            self.assertEqual(task.identity, job["operationId"])
            self.assertTrue(task.done.wait(5))
            final = request("operation.get", {"operationId": job["operationId"]})
            self.assertEqual(final["state"], "succeeded", (final["error"] or {}).get("code"))
            self.assertEqual(final["result"]["intentId"], intent)
            receipt = final["result"]["receipt"]
            self.assertEqual(receipt["state"], "sent")
            status = request("request.status", {"requestId": request_id})
            self.assertEqual((status["state"], status["result"]), ("finished", job))
            self.assertEqual(
                [method for method, _ in writes],
                [*previous, "lease.acquire", "segment.submit", "lease.release"],
            )
            segment = writes[-2][1]
            key = {k: segment[k] for k in ("leaseId", "generation", "segmentId", "payloadHash")}
            self.assertEqual(peer.call("segment.status", key), receipt)
            lease = peer.lease_status(segment["leaseId"])
            self.assertEqual(
                (lease["state"], lease["reason"], lease["cleanup"]),
                ("released", "finished", "notRequired"),
            )

        process = None

        def reap():
            if process is not None:
                self.assertEqual(process.wait(timeout=5), 0)

        self.stack.callback(reap)
        self.stack.enter_context(
            _agent_fixture_mode(self.agent_installation, "--test-workspace-contention")
        )
        engine_a, a = open_client("workspace-a")
        engine_b, b = open_client("workspace-b")
        first = self._start_with_engine(engine_a)
        process = first._process
        second = self._start_with_engine(engine_b)
        self.assertEqual((first.created, second.created), (True, False))
        self.assertEqual((first.pid, first.epoch), (second.pid, second.epoch))
        self.assertNotEqual(first.session, second.session)
        self.assertEqual(first.workspace_id, engine_a.workspace.id)
        self.assertEqual(second.workspace_id, engine_b.workspace.id)
        self.assertNotEqual(first.workspace_id, second.workspace_id)
        target_a = a("target.select", {"selectionGrant": "contention-grant-window-a"})
        target_b = b("target.select", {"selectionGrant": "contention-grant-window-b"})
        self.assertEqual((target_a["kind"], target_b["kind"]), ("window", "window"))
        self.assertNotEqual(target_a["targetToken"], target_b["targetToken"])
        win = submit(target_a["targetToken"], intent="intent-a", text="a", intervalMs=0)
        busy = submit(target_b["targetToken"], intent="intent-b-busy", text="b", intervalMs=0)
        old_request = {"requestId": "input-b-busy"}
        workers, proceed = SimpleQueue(), threading.Event()
        dispatch = InputTask._dispatch

        def before_dispatch(task):
            if task.engine in (engine_a, engine_b):
                workers.put(task)
            if task.engine is engine_a:
                proceed.wait()
            return dispatch(task)

        with (
            patch.object(InputTask, "_dispatch", before_dispatch),
            transmitted_inputs(first) as first_writes,
            transmitted_inputs(second) as second_writes,
        ):
            try:
                job = a("input.submit", win, request_id="input-a")
                self.assertEqual((job["accepted"], job["state"]), (True, "running"))
                task = workers.get(timeout=5)
                self.assertIs(task.engine, engine_a)
                self.assertEqual(task.identity, job["operationId"])
                refusal = b("input.submit", busy, request_id="input-b-busy", ok=False)
                self.assertEqual((refusal["code"], refusal["retry"]), ("DESKTOP_BUSY", "never"))
                original = b("request.status", old_request)
                self.assertEqual(original["state"], "finished")
                self.assertEqual(
                    original["result"],
                    {"accepted": False, "code": "DESKTOP_BUSY", "retry": "never"},
                )
                self.assertEqual([method for method, _ in first_writes], ["lease.acquire"])
                self.assertEqual(
                    [(method, payload.get("waitMs")) for method, payload in second_writes],
                    [("lease.acquire", 0)],
                )
            finally:
                proceed.set()

            assert_finished(a, first, task, job, "input-a", win["intentId"], first_writes)
            self.assertEqual(b("input.submit", busy, request_id="input-b-busy", ok=False), refusal)
            self.assertEqual(b("request.status", old_request), original)
            rejected = b("operation.get", {"operationId": original["operationId"]})
            self.assertEqual(
                (rejected["state"], rejected["error"]["code"]), ("failed", "DESKTOP_BUSY")
            )
            self.assertEqual([method for method, _ in second_writes], ["lease.acquire"])

            fresh = busy | {"intentId": "intent-b-new"}
            job = b("input.submit", fresh, request_id="input-b-new")
            self.assertEqual((job["accepted"], job["state"]), (True, "running"))
            self.assertNotEqual(job["operationId"], original["operationId"])
            task = workers.get(timeout=5)
            self.assertIs(task.engine, engine_b)
            assert_finished(
                b,
                second,
                task,
                job,
                "input-b-new",
                fresh["intentId"],
                second_writes,
                ("lease.acquire",),
            )

    def test_reattach_within_idle_grace_cancels_exit(self):
        engine_a = Engine(Workspace(self.root / "workspace-a", create=True))
        engine_b = Engine(Workspace(self.root / "workspace-b", create=True))
        try:
            first = self._start_with_engine(engine_a, idle_grace=2.0)
            process = first._process
            original_pid, original_epoch = first.pid, first.epoch
            engine_a.close()
            threading.Event().wait(0.2)
            self.assertIsNone(process.poll())
            second = self._start_with_engine(engine_b, idle_grace=2.0)
            self.assertFalse(second.created)
            self.assertEqual(second.pid, original_pid)
            self.assertEqual(second.epoch, original_epoch)
            threading.Event().wait(2.1)
            self.assertIsNone(process.poll())
            self.assertEqual(second.probe(), original_epoch)
        finally:
            engine_a.close()
            engine_b.close()
        self.assertEqual(process.wait(timeout=8), 0)

    def test_disconnect_and_restart_reject_old_epoch(self):
        with self._start() as first:
            old_epoch = first.probe()
            first._process.kill()
            first._process.wait(timeout=5)
            with self._start() as second:
                process = second._process
                self.assertNotEqual(second.probe(), old_epoch)
                with self.assertRaises(DeskWeaveError) as caught:
                    first.probe()
                self.assertIn(caught.exception.code, {"AUTHENTICATION_FAILED", "TRANSPORT_CLOSED"})
                with self._start(workspace_id="ws-healthy") as healthy:
                    self.assertEqual(healthy.pid, second.pid)
                    second._channel.send({"kind": "agent.ping", "agentEpoch": old_epoch})
                    self._read_error("TRANSPORT_CLOSED", lambda: second._channel.receive(timeout=5))
                    self.assertEqual(healthy.probe(), second.epoch)
            self.assertEqual(process.wait(timeout=5), 0)
        with self._start() as third:
            self.assertEqual(third.probe(), third.epoch)

    def _launch_probe(self, engine_pid, accept):
        with (
            runtime_directory(self.local, self.runtime) as runtime,
            runtime.open(agent._OWNER, write=True, create=True) as owner,
            NativeListener(self.local) as listener,
        ):
            process = subprocess.Popen(
                [str(_BINARY)],
                stdin=subprocess.PIPE,
                stdout=owner,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            epoch = secrets.token_hex(32)
            secret = secrets.token_bytes(32)
            try:
                with process.stdin:
                    write_frame(
                        process.stdin,
                        {
                            "version": 1,
                            "enginePid": engine_pid,
                            "agentEpoch": epoch,
                            "address": listener.address,
                            "secret": list(secret),
                        },
                    )
                accept(listener, process, epoch, owner, runtime, secret)
                self.assertNotEqual(process.wait(timeout=5), 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            self.assertTrue(agent.backend.acquire(owner))
            agent.backend.release(owner)

    def test_agent_rejects_endpoint_with_wrong_native_pid(self):
        def accept(listener, process, _epoch, _owner, _runtime, _secret):
            try:
                with listener._raw.accept(Budget(5)):
                    self.assertNotEqual(process.wait(timeout=5), 0)
            except DeskWeaveError as error:
                self.assertEqual(error.code, "TRANSPORT_CLOSED")

        self._launch_probe(os.getpid() + 1, accept)

    def _assert_bootstrap_rejected(self, rewrite):
        def accept(listener, process, epoch, owner, runtime, secret):
            with (
                ProcessBinding(
                    process.pid, self.agent_installation, instance_epoch=epoch
                ) as binding,
                listener.accept({process.pid: binding}) as channel,
            ):
                challenge = channel.receive(timeout=5)
                budget = Budget(5)
                claim = self.authority.registration(
                    self.local, binding, owner, runtime, bytes(challenge["nonce"]), budget
                )
                hello = {
                    "kind": "agent.hello",
                    "proof": list(agent._proof(secret, b"engine", os.getpid(), process.pid, epoch)),
                    "registration": claim.decode("utf-8"),
                    "signature": list(_sign(claim, budget)),
                }
                rewrite(hello)
                channel.send(hello)
                self.assertNotEqual(process.wait(timeout=5), 0)

        self._launch_probe(os.getpid(), accept)

    def test_agent_rejects_incorrect_bootstrap_proof(self):
        self._assert_bootstrap_rejected(lambda hello: hello.update(proof=[0] * 32))

    def test_agent_rejects_correct_proof_without_trusted_registration(self):
        self._assert_bootstrap_rejected(lambda hello: hello.update(signature=[0] * 64))

    def test_agent_rejects_signed_registration_for_another_owner(self):
        def rewrite(hello):
            claim = loads(hello["registration"])
            claim["owner"] = ["0", "0"]
            encoded = dumps(claim)
            hello.update(
                registration=encoded.decode("utf-8"), signature=list(_sign(encoded, Budget(5)))
            )

        self._assert_bootstrap_rejected(rewrite)

    def test_engine_rejects_incorrect_agent_proof_and_reaps_process(self):
        original_receive = NativeChannel.receive
        original_spawn = agent.AgentProcess._spawn
        children = []

        def receive(channel, **kwargs):
            value = original_receive(channel, **kwargs)
            if value.get("kind") == "agent.ready":
                value["proof"][0] ^= 1
            return value

        def spawn(instance, *args):
            process = original_spawn(instance, *args)
            children.append(process)
            return process

        with (
            patch.object(NativeChannel, "receive", receive),
            patch.object(agent.AgentProcess, "_spawn", spawn),
        ):
            self._read_error("AUTHENTICATION_FAILED", self._start)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        with self._start() as instance:
            self.assertEqual(instance.probe(), instance.epoch)

    def test_changed_installation_and_cancelled_start_do_not_spawn(self):
        changed = replace(
            self.agent_installation,
            executable=replace(self.agent_installation.executable, sha256="0" * 64),
        )
        cancel = threading.Event()
        cancel.set()
        with patch.object(agent.subprocess, "Popen") as spawn:
            changed_component = replace(
                self.agent_installation,
                components=(replace(self.agent_installation.components[0], sha256="0" * 64),),
            )
            for invalid in (changed, changed_component):
                self._read_error(
                    "AUTHENTICATION_FAILED",
                    lambda invalid=invalid: self._start(installation=invalid),
                )
            self._read_error("CANCELLED", lambda: self._start(cancel=cancel))
            self._read_error(
                "AUTHENTICATION_FAILED",
                lambda: self._start(authority=agent.AgentAuthority((), _SignatureRequest)),
            )
            spawn.assert_not_called()

    def test_listener_installation_scan_uses_startup_cancel(self):
        cancel = threading.Event()

        def scan(checkpoint):
            cancel.set()
            checkpoint()
            self.fail("监听器扫描没有使用启动取消信号。")

        def listener(local, **kwargs):
            with patch.object(local, "check", scan):
                return NativeListener(local, **kwargs)

        with (
            patch.object(agent, "NativeListener", listener),
            patch.object(agent.subprocess, "Popen") as spawn,
        ):
            self._read_error("CANCELLED", lambda: self._start(cancel=cancel))
            spawn.assert_not_called()

    def test_engine_retries_pending_launch_resource_on_close(self):
        pending = Mock()
        pending.close.side_effect = [OSError("first"), OSError("second"), None]
        engine = Engine(Workspace(self.root / "workspace", create=True))
        try:
            with patch.object(
                agent, "ProcessBinding", side_effect=InitializationError(pending, [OSError("open")])
            ):
                with self.assertRaises(InitializationError):
                    self._start_with_engine(engine)
            self.assertEqual(pending.close.call_count, 2)
        finally:
            engine.close()
        self.assertEqual(pending.close.call_count, 3)

    def test_engine_retries_registration_directory_on_close(self):
        resources = []
        closing = []

        def runtime(_local):
            directory = runtime_directory(self.local, self.runtime)
            resources.append(directory)
            if len(resources) == 2:
                original_close = directory.close

                def close():
                    closing.append(None)
                    if len(closing) <= 3:
                        raise OSError("registration directory temporarily unavailable")
                    original_close()

                directory.close = close
            return directory

        engine = Engine(Workspace(self.root / "workspace", create=True))
        try:
            with patch.object(agent, "_runtime", runtime):
                with self.assertRaises(InitializationError):
                    self._start_with_engine(engine)
            self.assertEqual(len(closing), 3)
        finally:
            engine.close()
        self.assertEqual(len(closing), 4)

    def test_engine_close_cancels_pending_signature(self):
        submitted = threading.Event()
        request = Mock()
        request.poll.return_value = None

        def submit(_claim, _budget):
            submitted.set()
            return request

        engine = Engine(Workspace(self.root / "workspace", create=True))
        authority = agent.AgentAuthority((self.local,), submit)
        with ThreadPoolExecutor(max_workers=2) as pool:
            starting = pool.submit(
                engine.start_desktop_agent, self.local, self.agent_installation, authority
            )
            try:
                self.assertTrue(submitted.wait(5))
            finally:
                pool.submit(engine.close).result(timeout=5)
            self._read_error("CANCELLED", lambda: starting.result(timeout=5))
        request.close.assert_called_once()

    def test_occupied_native_scope_returns_busy_even_with_another_file(self):
        with self._start() as first:
            alternate_runtime = self.root / "alternate-runtime"
            other = agent.AgentAuthority((self.local,), _SignatureRequest)
            with patch.object(
                agent,
                "_runtime",
                side_effect=lambda _: runtime_directory(self.local, alternate_runtime),
            ):
                self._read_error("DESKTOP_BUSY", lambda: self._start(authority=other))
            self.assertEqual(first.probe(), first.epoch)

    def test_installation_update_excludes_startup(self):
        with (
            self.authority.installation_update(self.local),
            patch.object(agent.subprocess, "Popen") as spawn,
        ):
            with (
                runtime_directory(self.local, self.runtime) as runtime,
                runtime.open(agent._STARTUP, write=True) as startup_lock,
            ):
                self.assertFalse(agent.backend.acquire(startup_lock))
            self._read_error(
                "DEADLINE_EXCEEDED",
                lambda: agent.AgentProcess(
                    self.local, self.agent_installation, self.authority, timeout=0.5
                ),
            )
            spawn.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux", "Linux 原生命名空间场景。")
    def test_linux_registration_rejects_another_namespace(self):
        with patch.object(agent, "_linux_namespaces", return_value=(("1", "2"), ("3", "4"))):
            self._read_error("AUTHENTICATION_FAILED", self._start)

    def _assert_contender_busy(self):
        context = multiprocessing.get_context("spawn")
        start, finish, results = context.Event(), context.Event(), context.Queue()
        start.set()
        contender = context.Process(target=_contender, args=(self.runtime, start, finish, results))
        try:
            contender.start()
            self.assertEqual(results.get(timeout=25), ("DESKTOP_BUSY", None))
        finally:
            finish.set()
            contender.join(8)
            if contender.is_alive():
                contender.kill()
                contender.join(5)
            exit_code = contender.exitcode
            if exit_code is not None:
                contender.close()
            results.close()
            results.join_thread()
        self.assertEqual(exit_code, 0)

    @unittest.skipIf(sys.platform == "win32", "POSIX 所有权文件替换场景。")
    def test_replaced_owner_cannot_be_registered_or_probed(self):
        with self._start() as first:
            path = self.runtime / agent._OWNER
            path.rename(self.runtime / "original.lock")
            with (
                runtime_directory(self.local, self.runtime) as runtime,
                runtime.open(agent._OWNER, write=True, create=True),
            ):
                pass
            with patch.object(agent.subprocess, "Popen") as spawn:
                self._read_error("RESOURCE_DENIED", self._start)
                spawn.assert_not_called()
            self._assert_contender_busy()
            self._read_error("RESOURCE_DENIED", first.probe)
            self.assertFalse(first.running)

    @unittest.skipIf(sys.platform == "win32", "POSIX 运行目录替换场景。")
    def test_replaced_runtime_directory_still_blocks_second_process(self):
        with self._start() as first:
            process = first._process
            self.runtime.rename(self.root / "moved-runtime")
            with (
                runtime_directory(self.local, self.runtime) as runtime,
                runtime.open(agent._OWNER, write=True, create=True),
            ):
                pass
            self._assert_contender_busy()
            self._read_error("RESOURCE_DENIED", first.probe)
            self.assertFalse(first.running)
        self.assertEqual(process.wait(timeout=5), 0)
        other = agent.AgentAuthority((self.local,), _SignatureRequest)
        with self._start(authority=other) as second:
            self.assertEqual(second.probe(), second.epoch)

    def test_tampered_discovery_and_incompatible_protocol_do_not_spawn_duplicate(self):
        with runtime_directory(self.local, self.runtime) as runtime:
            runtime.write(agent._DISCOVERY, dumps({"version": "2.0"}))
        with self._start() as recovered:
            self.assertTrue(recovered.created)
            self.assertEqual(recovered.probe(), recovered.epoch)
            other = agent.AgentAuthority((self.local,), _SignatureRequest)
            with runtime_directory(self.local, self.runtime) as runtime:
                original_bytes = runtime.read(agent._DISCOVERY)
                runtime.write(agent._DISCOVERY, dumps({"version": "2.0"}))
            with patch.object(agent.subprocess, "Popen") as spawn:
                self._read_error("PROTOCOL_UNSUPPORTED", lambda: self._start(authority=other))
                spawn.assert_not_called()
            with runtime_directory(self.local, self.runtime) as runtime:
                forged = loads(original_bytes)
                forged["peer"] = self.local.identity.as_dict()
                forged["peer"]["instanceEpoch"] = forged["agentEpoch"]
                runtime.write(agent._DISCOVERY, dumps(forged))
            with patch.object(agent.subprocess, "Popen") as spawn:
                self._read_error("AUTHENTICATION_FAILED", lambda: self._start(authority=other))
                spawn.assert_not_called()
            with runtime_directory(self.local, self.runtime) as runtime:
                runtime.write(agent._DISCOVERY, original_bytes)
            bool_challenge = SimpleNamespace(
                max_frame_bytes=0,
                receive=lambda **_: {
                    "kind": "agent.attach.challenge",
                    "version": True,
                    "agentEpoch": recovered.epoch,
                    "scope": agent._scope(self.local),
                    "nonce": [1] * 32,
                },
                close=lambda: None,
            )
            with (
                patch.object(agent, "connect", return_value=bool_challenge),
                patch.object(agent.subprocess, "Popen") as spawn,
            ):
                self._read_error("AUTHENTICATION_FAILED", lambda: self._start(authority=other))
                spawn.assert_not_called()
            unicode_workspace = "工作空间-" + ("甲" * 60)
            with self._start(authority=other, workspace_id=unicode_workspace) as attached:
                self.assertFalse(attached.created)
                self.assertEqual(attached.pid, recovered.pid)
                self.assertEqual(attached.workspace_id, unicode_workspace)
                self.assertEqual(attached.probe(), recovered.epoch)

    @unittest.skipUnless(sys.platform == "win32", "Windows 登录 SID 命名空间场景。")
    def test_windows_reused_session_number_does_not_reuse_acl_directory(self):
        identity = SimpleNamespace(user_id="fixture-user", os_session_id="3:0:1")
        original = SimpleNamespace(identity=identity, process=SimpleNamespace(logon_sid="logon-a"))
        renewed = SimpleNamespace(identity=identity, process=SimpleNamespace(logon_sid="logon-b"))
        self.assertNotEqual(agent._runtime_key(original), agent._runtime_key(renewed))
