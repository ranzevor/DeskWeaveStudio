from __future__ import annotations

import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deskweave.adapters.workspace import Workspace
from deskweave.coordination.authority import HostBinding, HostRegistration, StartupPlan
from deskweave.coordination.client import BindingOwner
from deskweave.coordination.server import ControlState, SharedRuntime
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, loads
from deskweave.process import _wire as wire
from deskweave.transport.authority import ConnectionAuthority
from deskweave.transport.native import Installation, InstalledFile
from deskweave.transport.native._common import Budget
from deskweave.transport.native.channel import NativeChannel
from deskweave.transport.protocol import ConnectionPolicy, PeerIdentity


class SharedStateCase(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        source = self.directory / "component.py"
        source.write_bytes(b"")
        item = InstalledFile(
            source, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        )
        self.installation = Installation(item, (item,), "anchor apple")
        self.clock = [100.0]
        self.engine = Engine(
            Workspace(self.directory / "workspace", create=True), monotonic=lambda: self.clock[0]
        )
        self.stack.callback(self.engine.close)
        self.server, self.parent = self.peer(100), self.peer(101)
        self.authority = self.stack.enter_context(
            ConnectionAuthority(self.engine, self.server.identity)
        )
        self.policy = ConnectionPolicy({"workflow.read", "workflow.write"})
        self.host_binding = HostBinding(
            "fixture-authority",
            "root-host",
            ("volume", "file"),
            self.engine.workspace.id,
            self.installation.digest,
            self.parent.identity,
            self.policy,
            220.0,
            True,
        )
        plan = StartupPlan(
            "fixture-authority",
            ("volume", "file"),
            self.engine.workspace.id,
            self.installation.digest,
            (HostRegistration(self.host_binding, self.installation, b"x" * 32),),
        )
        listener = SimpleNamespace(local=self.server, address="business", close=lambda: None)
        host_listener = SimpleNamespace(address="control", close=lambda: None)
        with patch("deskweave.coordination.server.NativeListener", return_value=host_listener):
            self.runtime = SharedRuntime(
                listener,
                self.authority,
                self.parent,
                max_states=12,
                max_bytes=16384,
                identity=SimpleNamespace(key="fixture", object=("volume", "file")),
                runtime_directory=None,
                plan=plan,
                config={"deadline": time.monotonic() + 30, "idleGrace": 0.1},
            )
        self.stack.callback(self.runtime.registry.close)
        self.runtime.published.set()
        self.registry = self.runtime.registry

    def peer(self, pid, installation=None):
        installation = installation or self.installation
        return SimpleNamespace(
            identity=PeerIdentity(
                "windows",
                "fixture-user",
                "fixture-session",
                pid,
                "start",
                installation.digest,
                "instance",
            ),
            installation=installation,
            check=lambda checkpoint: checkpoint(),
            _check_process=lambda: None,
            close=Mock(),
        )

    def client(self, peer=None, owner=None):
        peer, owner = peer or self.parent, owner or self.runtime.root
        with patch("deskweave.process._worker.ProcessBinding", return_value=peer):
            credential = self.registry.add(
                peer.identity, peer.installation, self.policy, 100, Budget(5)
            )
        owner.clients.add(credential.client_id)
        self.runtime.owners[credential.client_id] = owner.binding.grant_id
        return credential

    def host(self, pid, *, parent=None, manager=False):
        peer = self.peer(pid)
        with patch("deskweave.process._worker.ProcessBinding", return_value=peer):
            credential = self.registry.add(
                peer.identity, peer.installation, self.policy, 100, Budget(5)
            )
        binding = replace(
            self.host_binding,
            grant_id="host-" + str(pid),
            peer=peer.identity,
            manager=manager,
            expires_at=200.0,
        )
        record = self.runtime.remember_host(binding, b"y" * 32, credential, parent)
        return record, peer

    def state(self, host=None):
        return ControlState(host or self.runtime.root, Mock())

    def dispatch(self, state, method, params):
        return self.runtime.dispatch_control(state, method, params, Budget(5))

    def begin(self, state, peer, *, host=False):
        params = {
            "peer": peer.identity.as_dict(),
            "installation": wire.manifest_header(peer.installation),
            "policy": self.policy.as_dict(),
            "lifetime": 100,
        }
        if host:
            params["manager"] = False
        return self.dispatch(state, "host.register.begin" if host else "register.begin", params)

    def test_workspace_receipt_requires_the_registered_local_management_channel(self):
        self.stack.enter_context(patch("time.monotonic", side_effect=lambda: self.clock[0]))
        state = self.state()
        host = state.host
        params = {
            "requestId": "open",
            "payloadHash": "1" * 64,
            "replayOnly": False,
            "deadline": time.monotonic() + 15,
        }
        state.channel.peer = host.binding.peer
        host.channels.add(state.channel)
        for policy in (
            ConnectionPolicy({"workspace.manage"}),
            ConnectionPolicy({"workflow.read"}, local=True),
        ):
            host.binding = replace(host.binding, policy=policy)
            with self.assertRaises(DeskWeaveError) as caught:
                self.dispatch(state, "host.workspace.receipt", params)
            self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        host.binding = replace(
            host.binding, policy=ConnectionPolicy({"workspace.manage"}, local=True)
        )
        host.channels.clear()
        with self.assertRaises(DeskWeaveError) as caught:
            self.dispatch(state, "host.workspace.receipt", params)
        self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        with self.assertRaises(DeskWeaveError) as caught:
            self.dispatch(state, "host.workspace.receipt", {**params, "local": True})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertIsNone(host.default_client)
        with self.engine.workspace.transaction() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM command_receipt").fetchone()[0], 0
            )

    def workspace_channel(self):
        state = self.state()
        host = state.host
        permissions = {"workspace.manage"} | {f"service.p{n}" for n in range(63)}
        host.binding = replace(host.binding, policy=ConnectionPolicy(permissions, local=True))
        state.channel.peer = host.binding.peer
        host.channels.add(state.channel)
        self.runtime.identity.check = Mock()
        return state, {
            "requestId": "open",
            "payloadHash": "1" * 64,
            "replayOnly": False,
            "deadline": 115,
        }

    def test_workspace_receipt_checks_directory_at_boundaries(self):
        state, params = self.workspace_channel()
        with patch("time.monotonic", side_effect=lambda: self.clock[0]):
            for replay in (False, True):
                self.runtime.identity.check.reset_mock()
                result = self.dispatch(
                    state, "host.workspace.receipt", {**params, "replayOnly": replay}
                )
                self.assertEqual(len(result["permissions"]), 64)
                self.assertGreaterEqual(self.runtime.identity.check.call_count, 2)
                self.assertLessEqual(self.runtime.identity.check.call_count, 3)
                self.runtime.identity.check.assert_called_with(self.engine.workspace.id)

    def test_workspace_receipt_rechecks_the_object_before_commit(self):
        state, params = self.workspace_channel()
        self.runtime.identity.check.side_effect = [
            None,
            DeskWeaveError("RESOURCE_DENIED", "selected directory changed"),
        ]
        with patch("time.monotonic", return_value=100), self.assertRaises(DeskWeaveError) as caught:
            self.dispatch(state, "host.workspace.receipt", params)
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
        with self.engine.workspace.transaction() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM command_receipt").fetchone()[0], 0
            )

    def test_receipt_wait_releases_host_guard_and_observes_deadline_cancel_and_revocation(self):
        state, params = self.workspace_channel()
        check = self.authority.check_grant
        waiting = threading.Event()

        def verify(*args):
            check(*args)
            waiting.set()

        with (
            patch("time.monotonic", side_effect=lambda: self.clock[0]),
            patch.object(self.authority, "check_grant", verify),
            ThreadPoolExecutor(max_workers=2) as pool,
            self.engine.workspace._mutex,
        ):
            for reason in ("DEADLINE_EXCEEDED", "CANCELLED", "ACCESS_DENIED"):
                waiting.clear()
                cancel = threading.Event()
                deadline = self.clock[0] + 0.05
                pending = pool.submit(
                    self.runtime.dispatch_control,
                    state,
                    "host.workspace.receipt",
                    {**params, "deadline": deadline},
                    Budget(5, cancel),
                )
                self.assertTrue(waiting.wait(2))
                ping = pool.submit(self.dispatch, self.state(), "ping", {})
                self.assertEqual(ping.result(timeout=2), {})
                if reason == "DEADLINE_EXCEEDED":
                    self.clock[0] = deadline
                elif reason == "CANCELLED":
                    cancel.set()
                else:
                    self.dispatch(
                        self.state(), "host.revoke", {"grantId": state.host.binding.grant_id}
                    )
                with self.assertRaises(DeskWeaveError) as caught:
                    pending.result(timeout=2)
                self.assertEqual(caught.exception.code, reason)
        self.runtime.identity.check.assert_not_called()
        with self.engine.workspace.transaction() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM command_receipt").fetchone()[0], 0
            )

    def test_receipt_idle_frame_deadline_does_not_shorten_operation_or_success_reply(self):
        state, params = self.workspace_channel()
        channel = state.channel
        requests, replies = [], []

        def receive(*, budget):
            self.assertEqual(budget.deadline, self.clock[0] + 30)
            self.clock[0] += 4
            number = len(requests)
            deadline = self.clock[0] + (-1, 60, 120, 27)[number]
            requests.append(deadline)
            return {
                "id": number + 1,
                "method": "host.workspace.receipt",
                "params": {
                    **params,
                    "requestId": f"open-{number}",
                    "deadline": deadline,
                },
            }

        def delay(_workspace):
            if len(requests) in {2, 4} and channel.marker != len(requests):
                channel.marker = len(requests)
                self.clock[0] += 27

        def send(response, *, budget):
            budget.check()
            replies.append(response)
            if response["ok"]:
                self.assertEqual(budget.deadline, min(requests[-1], state.host.binding.expires_at))
            if len(replies) == 4:
                state.stop = True

        channel.marker = 0
        channel.receive.side_effect = receive
        channel.send.side_effect = send
        self.runtime.identity.check.side_effect = delay
        with patch("time.monotonic", side_effect=lambda: self.clock[0]):
            self.runtime.control_messages(
                channel,
                state,
                lambda method, arguments, budget: self.runtime.dispatch_control(
                    state, method, arguments, budget
                ),
            )
        self.assertEqual([reply["ok"] for reply in replies], [False, True, True, False])
        for reply in (replies[0], replies[-1]):
            self.assertEqual(reply["error"]["code"], "DEADLINE_EXCEEDED")
        self.assertEqual(replies[1]["result"]["workspaceId"], self.engine.workspace.id)
        with self.engine.workspace.transaction() as connection:
            rows = connection.execute("SELECT request_id FROM command_receipt ORDER BY request_id")
            self.assertEqual([row[0] for row in rows], ["open-1", "open-2"])

    def test_workspace_reply_rechecks_the_grant_during_channel_validation(self):
        state, params = self.workspace_channel()
        channel = state.channel
        channel._write_lock = threading.Lock()
        channel.max_frame_bytes = MAX_FRAME
        sent = []

        def receive(*, budget):
            return {
                "id": len(sent) + 1,
                "method": "host.workspace.receipt",
                "params": {**params, "replayOnly": bool(sent)},
            }

        def validate_peer(checkpoint):
            checkpoint()
            if sent:
                state.stop = True
                self.assertEqual(
                    self.registry.revise(
                        state.host.default_client, ConnectionPolicy(set(), local=True), 1, 30
                    ),
                    2,
                )
            checkpoint()

        def write(frame, budget):
            budget.check()
            sent.append(frame)
            return len(frame)

        channel.receive.side_effect = receive
        channel.check.side_effect = validate_peer
        channel._raw.write.side_effect = write
        channel.send.side_effect = lambda value, budget: NativeChannel.send(
            channel, value, budget=budget
        )
        with patch("time.monotonic", return_value=100), self.assertRaises(DeskWeaveError) as denied:
            self.runtime.control_messages(
                channel,
                state,
                lambda method, arguments, budget: self.runtime.dispatch_control(
                    state, method, arguments, budget
                ),
            )
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.assertTrue(state.stop)
        self.assertEqual(len(sent), 1)
        self.assertTrue(loads(sent[0][4:])["ok"])
        with self.engine.workspace.transaction() as connection:
            rows = connection.execute(
                "SELECT request_id,authorization_version FROM command_receipt"
            )
            self.assertEqual([tuple(row) for row in rows], [("open", 1)])

    def test_window_operation_uses_its_deadline_after_idle_receive(self):
        state = self.state()
        host = state.host
        host.binding = replace(
            host.binding, policy=ConnectionPolicy(set(), local=True), windows_emergency_window=True
        )
        channel = state.channel
        channel.peer = host.binding.peer
        host.channels.add(channel)
        agent = SimpleNamespace(
            running=True, epoch="original-agent", session="connection", emergency_status=Mock()
        )
        with (
            patch("time.monotonic", side_effect=lambda: self.clock[0]),
            patch.object(self.engine, "_desktop_agent", agent),
        ):
            binding = self.dispatch(
                state, "host.emergency.status", {"agentEpoch": None, "deadline": 110}
            )["binding"]
            replies = []

            def receive(*, budget):
                # Each new frame is still subject to the 30 s idle limit.
                self.assertEqual(budget.deadline, self.clock[0] + 30)
                self.clock[0] += 28
                deadline = self.clock[0] - 1 if not replies else self.clock[0] + 60
                return {
                    "id": len(replies) + 1,
                    "method": "host.emergency.rearm",
                    "params": {
                        "binding": binding,
                        "windowId": "owned-window",
                        "generation": 1,
                        "deadline": deadline,
                    },
                }

            def confirm(engine, client_id, window, generation, budget, revalidate, **_options):
                self.assertEqual(budget.deadline, self.clock[0] + 60)
                self.clock[0] += 40
                budget.check()
                revalidate()
                return {"state": "armed", "generation": generation + 1}

            def send(response, *, budget):
                budget.check()
                replies.append(response)
                if len(replies) == 2:
                    state.stop = True

            channel.receive.side_effect = receive
            channel.send.side_effect = send
            with patch(
                "deskweave.coordination.emergency.confirm_window_rearm", side_effect=confirm
            ) as prompt:
                self.runtime.control_messages(
                    channel,
                    state,
                    lambda method, params, budget: self.runtime.dispatch_control(
                        state, method, params, budget
                    ),
                )
            prompt.assert_called_once()
        self.assertFalse(replies[0]["ok"])
        self.assertEqual(replies[0]["error"]["code"], "DEADLINE_EXCEEDED")
        self.assertEqual(
            replies[1], {"id": 2, "ok": True, "result": {"state": "armed", "generation": 2}}
        )

    def test_all_dependent_permissions_expire_before_first_close(self):
        child, _ = self.host(102, parent=self.runtime.root.binding.grant_id)
        credentials = (self.client(), self.client(owner=child))
        other = self.authority.authorize(self.policy, lifetime=100)
        checked = []

        def close():
            for credential in credentials:
                with self.assertRaises(DeskWeaveError):
                    self.authority.describe(credential)
            self.assertEqual(self.authority.describe(other).policy, self.policy)
            checked.append(True)

        channel = Mock(close=close)
        self.runtime.root.channels.add(channel)
        self.runtime.revoke_host(self.runtime.root.binding.grant_id)
        self.assertEqual(checked, [True])
        self.assertEqual(self.runtime.hosts, {})
        self.assertEqual(self.runtime.owners, {})
        self.assertEqual(self.registry.grants, {})

    def test_revoke_failure_keeps_cleanup_owned_and_recovers_quota(self):
        peer = self.peer(102)
        credential = self.client(peer)
        connection = self.authority.accept(peer.identity)
        self.authority._connections[connection].client_id = credential.client_id
        original = connection.close
        with patch.object(connection, "close", side_effect=OSError("temporary close")):
            with self.assertRaises(BaseExceptionGroup):
                self.runtime.revoke_host(self.runtime.root.binding.grant_id)
            self.assertNotIn(credential.client_id, self.registry.grants)
            self.assertEqual(self.runtime.owners, {})
            self.assertTrue(self.registry.retry_authority)
            self.assertIn(peer.identity.process_id, self.registry.peers)
            peer.close.assert_not_called()
        original()
        self.assertEqual(self.registry.prune(), [])
        self.assertNotIn(peer.identity.process_id, self.registry.peers)
        peer.close.assert_called_once()
        self.assertEqual(self.registry.states, 4)

    def test_parent_process_departure_keeps_child_grant_and_expiry(self):
        child, _ = self.host(102, parent=self.runtime.root.binding.grant_id)
        self.parent._check_process = Mock(
            side_effect=DeskWeaveError("AUTHENTICATION_FAILED", "exited")
        )
        self.assertEqual(self.runtime.sweep_hosts(), [])
        self.assertTrue(self.runtime.root.departed)
        self.runtime.checked_host(child)
        self.assertEqual(self.runtime.pending_count, 1)
        self.assertNotIn(self.parent.identity.process_id, self.registry.peers)
        self.clock[0] = 200.0
        self.assertEqual(self.runtime.sweep_hosts(), [])
        self.assertEqual(self.runtime.hosts, {})
        self.assertEqual(self.runtime.pending_count, 0)

    def test_manager_cannot_revoke_ancestor_or_other_tree(self):
        child, _ = self.host(102, parent=self.runtime.root.binding.grant_id, manager=True)
        state = self.state(child)
        with self.assertRaises(DeskWeaveError) as caught:
            self.dispatch(state, "host.revoke", {"grantId": self.runtime.root.binding.grant_id})
        self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        self.runtime.checked_host(self.runtime.root)
        self.dispatch(state, "host.revoke", {"grantId": child.binding.grant_id})
        self.assertTrue(state.stop)
        self.runtime.checked_host(self.runtime.root)

    def test_interleaved_manifests_reserve_global_capacity_and_release_after_error(self):
        first = self.peer(102, replace(self.installation, macos_requirement="first"))
        second = self.peer(103, replace(self.installation, macos_requirement="second"))
        left, right = self.state(), self.state()
        self.assertTrue(self.begin(left, first)["needFiles"])
        self.assertTrue(self.begin(right, second)["needFiles"])
        self.assertEqual(self.runtime.pending_states, 4)
        self.dispatch(
            left, "register.files", {"files": [wire.file_value(first.installation.components[0])]}
        )
        committed_bytes = self.runtime.pending_bytes
        self.assertGreater(committed_bytes, 0)
        with patch.object(self.registry, "max_bytes", self.registry.bytes + committed_bytes):
            with self.assertRaises(DeskWeaveError) as caught:
                self.dispatch(
                    right,
                    "register.files",
                    {"files": [wire.file_value(second.installation.components[0])]},
                )
        self.assertEqual(caught.exception.code, "LIMIT_EXCEEDED")
        self.assertIsNone(right.pending)
        self.assertEqual(self.runtime.pending_states, 2)
        self.assertEqual(self.runtime.pending_bytes, left.reserved_bytes)
        with patch("deskweave.process._worker.ProcessBinding", return_value=first):
            result = self.dispatch(left, "register.commit", {})
        self.assertIn(wire.credential(result).client_id, self.registry.grants)
        self.assertEqual(
            (
                self.runtime.pending_states,
                self.runtime.pending_bytes,
                self.runtime.pending_metadata,
            ),
            (0, 0, 0),
        )
        self.assertTrue(self.begin(right, second)["needFiles"])
        self.runtime.clear_state(right)
        self.runtime.clear_state(right)
        self.assertEqual(
            (
                self.runtime.pending_states,
                self.runtime.pending_bytes,
                self.runtime.pending_metadata,
            ),
            (0, 0, 0),
        )

    def test_host_record_failure_rolls_back_registration(self):
        before = set(self.registry.grants)
        peer, state = self.peer(102), self.state()
        self.begin(state, peer, host=True)
        with (
            patch("deskweave.process._worker.ProcessBinding", return_value=peer),
            patch.object(self.runtime, "remember_host", side_effect=ValueError("host metadata")),
        ):
            with self.assertRaises(ValueError):
                self.dispatch(state, "host.register.commit", {})
        self.assertEqual(set(self.registry.grants), before)
        self.assertEqual(self.registry.states, 4)
        self.assertEqual(self.runtime.pending_hosts, 0)
        self.assertEqual(self.runtime.pending_metadata, 0)
        peer.close.assert_called_once()

    def test_control_close_failure_keeps_admission_until_retry(self):
        from deskweave.process._worker import Admission

        admission = Admission(self.registry)
        self.assertIsNotNone(admission.get(self.parent.identity.process_id))
        channel = Mock()
        channel.close.side_effect = [OSError("temporary close"), None]
        self.runtime.host_capacity.acquire()
        self.runtime.host_channels.add(channel)
        self.runtime.root.channels.add(channel)
        self.runtime.closing_channels.add(channel)
        self.runtime.failed_closes[channel] = (self.runtime.root, admission)
        self.assertEqual(len(self.runtime.retry_controls()), 1)
        self.assertEqual(self.registry.active_users, 1)
        self.assertIn(channel, self.runtime.host_channels)
        self.assertEqual(self.runtime.retry_controls(), [])
        self.assertEqual(self.registry.active_users, 0)
        self.assertNotIn(channel, self.runtime.host_channels)
        self.assertNotIn(channel, self.runtime.root.channels)

    def test_absolute_grant_deadline_is_checked_inside_mutation(self):
        before = set(self.authority._clients)
        for deadline in (99.0, 100.0):
            with self.subTest(deadline=deadline), self.assertRaises(DeskWeaveError):
                self.authority.authorize(self.policy, lifetime=60, not_after=deadline)
        self.assertEqual(set(self.authority._clients), before)
        credential = self.authority.authorize(self.policy, lifetime=60, not_after=110.0)
        self.assertEqual(self.authority.describe(credential).expires_at, 110.0)
        self.clock[0] = 109.0
        version = self.authority.revise(
            credential, self.policy, expected_version=1, lifetime=3600, not_after=110.0
        )
        self.assertEqual(version, 2)
        self.assertEqual(self.authority.describe(credential).expires_at, 110.0)
        self.clock[0] = 110.0
        with self.assertRaises(DeskWeaveError):
            self.authority.revise(
                credential, self.policy, expected_version=2, lifetime=3600, not_after=110.0
            )

    def test_last_activity_and_new_admission_share_exit_barrier(self):
        peer = self.registry.acquire_peer(self.parent.identity.process_id)
        _, generation = self.registry.activity()
        self.assertFalse(self.registry.stop_when_idle(generation))
        self.registry.release_peer(peer)
        self.assertTrue(self.registry.stop_when_idle(generation))
        self.assertIsNone(self.registry.acquire_peer(self.parent.identity.process_id))

    def test_short_admissions_restart_the_full_idle_grace(self):
        from deskweave.process._worker import Admission

        runtime = self.runtime
        pid = self.parent.identity.process_id
        runtime.config["idleGrace"] = 2.0
        runtime.visible.set()
        times = iter((*range(100, 107), 106.5))
        decisions = []
        activity = self.registry.activity
        stop_when_idle = self.registry.stop_when_idle

        def close_starting_host(channel, admission, record):
            runtime.claimed(record, channel)
            self.assertEqual(runtime.finish_host(channel, record, admission), [])

        def short_business_connection(*, end_at=None):
            runtime.capacity.acquire()
            admission = Admission(self.registry)
            self.assertIsNotNone(admission.get(pid))
            if end_at is not None:
                self.clock[0] = end_at
            self.assertEqual(runtime.finish_connection(Mock(), admission), [])

        def tick(_timeout):
            self.clock[0] = next(times)
            if self.clock[0] == 101:
                short_business_connection()
            elif self.clock[0] == 105:
                self.assertIsNone(Admission(self.registry).get(pid + 1000))
            return False

        def observe_activity():
            if self.clock[0] == 104:
                short_business_connection(end_at=104.5)
            return activity()

        def settle(*args):
            decisions.append(self.clock[0])
            if self.clock[0] == 103:
                short_business_connection()
            return stop_when_idle(*args)

        with (
            patch("deskweave.coordination.server.sys", SimpleNamespace(stderr=Mock())),
            patch.object(runtime, "start"),
            patch.object(runtime, "start_host", side_effect=close_starting_host),
            patch.object(runtime, "close"),
            patch.object(runtime.cancel, "wait", side_effect=tick),
            patch.object(self.registry, "activity", side_effect=observe_activity),
            patch.object(self.registry, "stop_when_idle", side_effect=settle),
        ):
            self.assertEqual(runtime.run(Mock()), 0)
        self.assertEqual(decisions, [103, 106.5])
        self.assertIsNone(self.registry.acquire_peer(pid))

    def test_business_close_failure_retains_activity_and_capacity(self):
        from deskweave.process._worker import Admission

        admission = Admission(self.registry)
        self.assertIsNotNone(admission.get(self.parent.identity.process_id))
        channel = Mock()
        channel.close.side_effect = [OSError("temporary business close"), None]
        self.runtime.capacity.acquire()
        self.assertEqual(len(self.runtime.finish_connection(channel, admission)), 1)
        users, generation = self.registry.activity()
        self.assertEqual(users, 1)
        self.assertFalse(self.registry.stop_when_idle(generation))
        self.assertEqual(self.runtime.retry_connections(), [])
        self.assertEqual(self.registry.active_users, 0)
        self.assertEqual(self.runtime.failed_channels, {})

    def test_revoke_retry_is_idempotent_and_other_host_remains_protected(self):
        owned = self.client()
        child, _ = self.host(102, parent=self.runtime.root.binding.grant_id)
        other = self.client(owner=child)
        state = self.state()
        params = {"credential": wire.credential_value(owned)}
        self.assertEqual(self.dispatch(state, "revoke", params), {})
        self.assertEqual(self.dispatch(state, "revoke", params), {})
        with self.assertRaises(DeskWeaveError) as malformed:
            self.dispatch(state, "revoke", {**params, "extra": True})
        self.assertEqual(malformed.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(DeskWeaveError) as caught:
            self.dispatch(state, "revoke", {"credential": wire.credential_value(other)})
        self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        self.assertEqual(self.authority.describe(other).policy, self.policy)

    def test_pid_reuse_after_parent_exit_gets_new_binding(self):
        replacement = self.peer(self.parent.identity.process_id)
        replacement.identity = replace(replacement.identity, process_started="new-instance")
        with patch("deskweave.process._worker.ProcessBinding") as constructor:
            with self.assertRaises(DeskWeaveError) as caught:
                self.registry.add(
                    replacement.identity, self.installation, self.policy, 60, Budget(5)
                )
            self.assertEqual(caught.exception.code, "AUTHENTICATION_FAILED")
            constructor.assert_not_called()
        self.runtime.checked_host(self.runtime.root)
        self.runtime.depart_host(self.runtime.root)
        with patch(
            "deskweave.process._worker.ProcessBinding", return_value=replacement
        ) as constructor:
            credential = self.registry.add(
                replacement.identity, self.installation, self.policy, 60, Budget(5)
            )
            constructor.assert_called_once()
        self.assertEqual(
            self.registry.selected(credential).peer.binding.identity, replacement.identity
        )
        self.assertEqual(self.registry.states, 6)
        self.registry.revoke(credential)
        replacement.close.assert_called_once()
        self.assertEqual(self.registry.states, 4)


class BindingOwnerCase(unittest.TestCase):
    def test_shared_binding_closes_after_last_channel_and_retries_failure(self):
        binding = Mock()
        binding.close.side_effect = [OSError("close failed"), None]
        owner = BindingOwner(binding)
        _, first = owner.acquire()
        _, second = owner.acquire()
        first()
        owner.close()
        binding.close.assert_not_called()
        with self.assertRaises(OSError):
            second()
        self.assertEqual(owner.references, 0)
        self.assertFalse(owner.closed)
        second()
        self.assertTrue(owner.closed)
        self.assertEqual(binding.close.call_count, 2)


class OutboundResourceCase(unittest.TestCase):
    def test_failed_connection_is_retained_until_host_close_succeeds(self):
        from deskweave.coordination.client import AttachedControl
        from deskweave.transport.native._common import InitializationError

        for stage in ("native", "handshake"):
            with self.subTest(stage=stage):
                peer = Mock()
                owner = BindingOwner(peer)
                _, release = owner.acquire()
                control_channel = Mock(close=release)
                control = AttachedControl(Mock(), owner, control_channel, "endpoint", "workspace")
                channel = Mock()
                channel.close.side_effect = OSError("close failed")
                try:
                    with (
                        patch.object(control, "issue", return_value=Mock()),
                        patch("deskweave.process.control.connect", return_value=channel) as connect,
                        patch(
                            "deskweave.process.control.NativeClient",
                            side_effect=ValueError("handshake failed"),
                        ),
                    ):
                        if stage == "native":
                            connect.side_effect = InitializationError(
                                channel, [ValueError("peer failed"), OSError("close failed")]
                            )
                        with self.assertRaises(InitializationError):
                            control.connect(Mock(), Mock())
                    self.assertEqual(len(control._failed_connections), 1)
                    with self.assertRaises(BaseExceptionGroup):
                        control.close()
                    self.assertEqual(owner.references, 1)
                    peer.close.assert_not_called()
                    channel.close.side_effect = None
                    control.close()
                    self.assertEqual(control._failed_connections, set())
                    self.assertEqual(owner.references, 0)
                    self.assertTrue(owner.closed)
                    peer.close.assert_called_once()
                finally:
                    channel.close.side_effect = None
                    control.close()

    def test_host_close_cancels_inflight_connection_initialization(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from deskweave.coordination.client import AttachedControl

        peer = Mock()
        owner = BindingOwner(peer)
        _, release = owner.acquire()
        control = AttachedControl(Mock(), owner, Mock(close=release), "endpoint", "workspace")
        entered = threading.Event()

        def connect(*_args, cancel, **_kwargs):
            entered.set()
            while not cancel.wait(0.025):
                pass
            raise DeskWeaveError("CANCELLED", "connection cancelled")

        try:
            with (
                patch.object(control, "issue", return_value=Mock()),
                patch("deskweave.process.control.connect", connect),
                ThreadPoolExecutor() as pool,
            ):
                pending = pool.submit(control.connect, Mock(), Mock())
                self.assertTrue(entered.wait(5))
                control.close()
                with self.assertRaises(DeskWeaveError) as caught:
                    pending.result(timeout=5)
                self.assertEqual(caught.exception.code, "CANCELLED")
            self.assertEqual(owner.references, 0)
            self.assertTrue(owner.closed)
            self.assertEqual(control._failed_connections, set())
        finally:
            control.close()

    def test_native_connect_returns_failed_raw_resource(self):
        from deskweave.transport.native import ProcessBinding
        from deskweave.transport.native import channel as native
        from deskweave.transport.native._common import InitializationError

        peer = object.__new__(ProcessBinding)
        peer.check = Mock()
        raw = Mock()
        raw.close.side_effect = OSError("raw close failed")
        with (
            patch.object(native, "local_binding"),
            patch.object(native.backend, "connect", return_value=raw),
            patch.object(native, "NativeChannel", side_effect=ValueError("peer invalid")),
        ):
            with self.assertRaises(InitializationError) as caught:
                native.connect("endpoint", Mock(), peer)
        self.assertIs(caught.exception.resource, raw)
        raw.close.side_effect = None
        caught.exception.resource.close()


if __name__ == "__main__":
    unittest.main()
