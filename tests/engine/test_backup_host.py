from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from examples.engine.process import development_launch

from deskweave.coordination import StartupAuthority, WorkspaceCoordinator, WorkspaceIdentity
from deskweave.coordination.directory import Directory
from deskweave.engine.backup_task import BackupTask
from deskweave.errors import DeskWeaveError
from deskweave.transport.connection import ClientConnection
from deskweave.transport.native import ProcessBinding
from deskweave.transport.native._common import Budget
from deskweave.transport.protocol import ConnectionPolicy
from tests.engine import test_coordination_state


class BackupHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launch = development_launch()
        cls.local = ProcessBinding(
            os.getpid(), cls.launch.installation, instance_epoch="backup-host"
        )
        cls.addClassCleanup(cls.local.close)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        identity = self.enterContext(WorkspaceIdentity(self.root / "workspace", create=True))
        self.policy = ConnectionPolicy({"workspace.manage"}, local=True)
        authority = StartupAuthority(identity, self.launch.installation)
        grant = authority.register_host(self.local, self.policy, lifetime=240, manager=True)
        coordinator = self.enterContext(
            WorkspaceCoordinator(
                self.launch, self.local, directory=self.root / "runtime", idle_grace=0.2
            )
        )
        self.host = coordinator.open(
            identity, grant, plan=authority.seal(), create=True, timeout=90
        )
        self.addCleanup(self.finish)
        self.client = self.enterContext(self.host.connect())
        self.destination = self.root / "新的备份"

    def finish(self):
        self.host.close()
        self.assertEqual(self.host.control.wait(15), 0, self.host.control.diagnostics)

    def test_selected_directory_admits_one_backup_and_reconnect_reads_original_result(self):
        token = self.host.grant_backup_output(self.client, self.destination)
        self.assertFalse(self.destination.exists())
        self.assertNotIn(str(self.root), token)
        params = {"outputGrant": token}
        with self.host.connect() as other:
            denied = other.call("workspace.backup", params, request_id="other")
            self.assertEqual(denied["error"]["code"], "RESOURCE_DENIED")
        accepted = self.client.call("workspace.backup", params, request_id="one")
        self.assertTrue(accepted["ok"], accepted)
        op = {"operationId": accepted["result"]["operationId"]}
        self.client.close()
        with self.host.connect() as client:
            retry = client.call("workspace.backup", params, request_id="one")
            self.assertEqual(retry["result"], accepted["result"])
            deadline = time.monotonic() + 15
            while True:
                result = client.call("operation.get", op, request_id="poll")["result"]
                if result["state"] not in {"queued", "running"}:
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.assertEqual(result["state"], "succeeded", result)
            self.assertEqual(result["method"], "workspace.backup")
            self.assertNotIn(token, str(result))
            self.assertNotIn(str(self.root), str(result))
            manifest = (self.destination / "manifest.json").read_bytes()
            self.assertEqual(
                result["result"]["manifestSha256"], hashlib.sha256(manifest).hexdigest()
            )
            status = client.call("request.status", {"requestId": "one"}, request_id="read")
            self.assertEqual(status["result"]["operationId"], op["operationId"])
            self.assertEqual(status["result"]["state"], "finished")
            self.assertEqual(
                client.call("operation.cancel", op, request_id="late")["result"], result
            )
            duplicate = client.call("workspace.backup", params, request_id="two")
            self.assertEqual(duplicate["error"]["code"], "RESOURCE_DENIED")
            with self.assertRaises(DeskWeaveError) as error:
                self.host.verify_backup_output(client, op["operationId"], self.destination)
            self.assertEqual(error.exception.code, "REVISION_CONFLICT")
            self.assertEqual((self.destination / "manifest.json").read_bytes(), manifest)

    def test_only_current_default_client_can_select_an_output(self):
        peer = self.host.authorize(self.local, self.policy, lifetime=120)
        with self.host.connect(peer) as delegated:
            for action in (
                lambda: self.host.grant_backup_output(delegated, self.destination),
                lambda: self.host.verify_backup_output(delegated, "other", self.destination),
            ):
                with self.assertRaises(DeskWeaveError) as error:
                    action()
                self.assertEqual(error.exception.code, "ACCESS_DENIED")
        with self.assertRaises(DeskWeaveError) as closed:
            self.host.grant_backup_output(delegated, self.destination)
        self.assertEqual(closed.exception.code, "ACCESS_DENIED")
        with self.assertRaises(DeskWeaveError) as relative:
            self.host.grant_backup_output(self.client, Path("relative"))
        self.assertEqual(relative.exception.code, "INVALID_ARGUMENT")
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(DeskWeaveError) as error:
            self.host.grant_backup_output(self.client, self.destination, cancel=cancelled)
        self.assertEqual(error.exception.code, "CANCELLED")
        token = self.host.grant_backup_output(self.client, self.destination)
        self.host.close()
        result = self.client.call("workspace.backup", {"outputGrant": token}, request_id="closed")
        self.assertEqual(result["error"]["code"], "ACCESS_DENIED")
        self.assertFalse(self.destination.exists())


class BackupControlTests(unittest.TestCase):
    def setUp(self):
        case = self.case = test_coordination_state.SharedStateCase()
        self.addCleanup(case.doCleanups)
        case.setUp()
        # SQLite transaction budgets use a bound monotonic clock. Keep the
        # synthetic host on that same time base, then advance it explicitly.
        case.clock[0] = time.monotonic()
        self.enterContext(patch("time.monotonic", side_effect=lambda: case.clock[0]))
        case.policy = ConnectionPolicy({"workspace.manage"}, local=True)
        host, peer = case.host(102)
        host.binding = replace(host.binding, policy=case.policy, expires_at=case.clock[0] + 100)
        self.state = case.state(host)
        self.state.channel.peer = self.peer = peer.identity
        host.channels.add(self.state.channel)
        self.runtime = case.runtime
        self.runtime.identity.check = Mock()
        self.engine = case.engine
        with self.runtime.guard:
            credential = self.runtime.host_client(self.state.host, Budget(5))
        ticket = case.authority.issue(credential, self.peer)
        self.client = ClientConnection(ticket, self.peer, case.server.identity)
        self.server = self.enterContext(case.authority.accept(self.peer))
        challenge = self.server.receive(self.client.start())
        ready = self.server.receive(self.client.receive(challenge))
        self.client.receive(ready)
        self.addCleanup(self.client.close)
        self.destination = case.directory / "backup"
        with Directory(case.directory) as selected:
            self.params = {
                "parent": str(selected.path),
                "parentId": list(selected.identity),
                "name": self.destination.name,
                "session": self.client.session,
                "deadline": case.clock[0] + 15,
                "expiresAt": case.clock[0] + 60,
            }

    def grant(self, **overrides):
        result = self.case.dispatch(self.state, "host.backup.grant", {**self.params, **overrides})
        return result["outputGrant"]

    def call(self, method, params, request_id=None):
        request = self.client.request(method, params, request_id=request_id)
        return self.client.response(self.server.receive(request), request=request)

    def test_wrong_parent_identity_foreign_session_and_non_leaf_are_rejected(self):
        for change, expected in (
            ({"parentId": ["different", "parent"]}, "RESOURCE_DENIED"),
            ({"name": "../other"}, "INVALID_ARGUMENT"),
            ({"name": ".."}, "INVALID_ARGUMENT"),
            ({"session": "unknown"}, "ACCESS_DENIED"),
            ({"expiresAt": self.case.clock[0]}, "RESOURCE_DENIED"),
            ({"deadline": self.case.clock[0]}, "DEADLINE_EXCEEDED"),
            ({"local": True}, "INVALID_ARGUMENT"),
        ):
            with self.subTest(change=tuple(change)), self.assertRaises(DeskWeaveError) as error:
                self.grant(**change)
            self.assertEqual(error.exception.code, expected)
        self.server.close()
        with self.assertRaises(DeskWeaveError) as released:
            self.grant()
        self.assertEqual(released.exception.code, "ACCESS_DENIED")
        self.assertFalse(self.destination.exists())

    def test_server_requires_active_local_host_channel_and_matching_workspace(self):
        host = self.state.host
        original = host.binding
        for binding in (
            replace(original, workspace="different"),
            replace(original, directory=("another", "parent")),
            replace(original, policy=ConnectionPolicy({"workspace.manage"})),
            replace(original, policy=ConnectionPolicy({"workflow.read"}, local=True)),
            replace(original, peer=self.case.parent.identity),
        ):
            with patch.object(host, "binding", binding), self.assertRaises(DeskWeaveError) as error:
                self.grant()
            self.assertEqual(error.exception.code, "ACCESS_DENIED")
        host.channels.remove(self.state.channel)
        with self.assertRaises(DeskWeaveError) as absent:
            self.grant()
        self.assertEqual(absent.exception.code, "ACCESS_DENIED")
        host.channels.add(self.state.channel)
        self.case.authority.revoke(host.default_client)
        with self.assertRaises(DeskWeaveError) as revoked:
            self.grant()
        self.assertEqual(revoked.exception.code, "ACCESS_DENIED")
        self.assertFalse(self.engine.backups._choices)
        self.assertFalse(self.destination.exists())

    def test_expiry_cannot_be_extended_by_waiting_for_the_engine_lock(self):
        entered = threading.Event()
        grant = self.engine.grant_backup_output

        def waiting(*args, **kwargs):
            entered.set()
            return grant(*args, **kwargs)

        with (
            patch.object(self.engine, "grant_backup_output", waiting),
            ThreadPoolExecutor(1) as pool,
        ):
            with self.engine._mutex:
                expires = self.case.clock[0] + 5
                pending = pool.submit(self.grant, expiresAt=expires)
                self.assertTrue(entered.wait(3))
                self.case.clock[0] = expires
            with self.assertRaises(DeskWeaveError) as error:
                pending.result(timeout=3)
        self.assertEqual(error.exception.code, "RESOURCE_DENIED")
        self.assertFalse(self.engine.backups._choices)
        self.assertFalse(self.destination.exists())

    def test_request_deadline_does_not_extend_or_shorten_the_original_selection(self):
        now = self.case.clock[0]
        token = self.grant(deadline=now + 1, expiresAt=now + 5)
        self.case.clock[0] = now + 5
        result = self.call("workspace.backup", {"outputGrant": token}, "late")
        self.assertEqual(result["error"]["code"], "RESOURCE_DENIED")
        self.assertFalse(self.destination.exists())

    def test_queued_selection_releases_host_guard_and_rechecks_cancellation(self):
        entered = threading.Event()
        grant = self.engine.grant_backup_output

        def wait(*args, **kwargs):
            entered.set()
            return grant(*args, **kwargs)

        with (
            patch.object(self.engine, "grant_backup_output", wait),
            ThreadPoolExecutor(max_workers=2) as pool,
            self.engine._mutex,
        ):
            for reason in ("CANCELLED", "DEADLINE_EXCEEDED", "ACCESS_DENIED"):
                entered.clear()
                cancelled = threading.Event()
                deadline = self.case.clock[0] + 1
                pending = pool.submit(
                    self.runtime.dispatch_control,
                    self.state,
                    "host.backup.grant",
                    {**self.params, "deadline": deadline},
                    Budget(5, cancelled),
                )
                self.assertTrue(entered.wait(3))
                ping = pool.submit(self.case.dispatch, self.case.state(self.state.host), "ping", {})
                self.assertEqual(ping.result(timeout=3), {})
                if reason == "CANCELLED":
                    cancelled.set()
                elif reason == "DEADLINE_EXCEEDED":
                    self.case.clock[0] = deadline
                else:
                    self.state.host.retired.set()
                with self.assertRaises(DeskWeaveError) as error:
                    pending.result(timeout=3)
                self.assertEqual(error.exception.code, reason)
        self.assertFalse(self.engine.backups._choices)
        self.assertFalse(self.destination.exists())

    def test_uncertain_publication_can_only_be_verified_at_the_original_location(self):
        token = self.grant(deadline=self.case.clock[0] + 1)
        self.case.clock[0] += 2
        publish, run = BackupTask.publication, BackupTask.run
        done = threading.Event()

        @contextmanager
        def interrupted(task):
            with publish(task):
                yield
                raise OSError("synthetic acknowledgement lost")

        def observed(task):
            try:
                run(task)
            finally:
                done.set()

        with (
            patch.object(BackupTask, "publication", interrupted),
            patch.object(BackupTask, "run", observed),
        ):
            accepted = self.call("workspace.backup", {"outputGrant": token}, "save")
            self.assertTrue(accepted["ok"], accepted)
            self.assertTrue(done.wait(10))
        identity = accepted["result"]["operationId"]
        op = {"operationId": identity}
        status = self.call("operation.get", op)["result"]
        self.assertEqual(status["state"], "uncertain", status)
        original = {
            item: item.read_bytes() for item in self.destination.rglob("*") if item.is_file()
        }
        self.assertIn(self.destination / "manifest.json", original)
        verify = {**self.params, **op}
        del verify["expiresAt"]
        with self.assertRaises(DeskWeaveError) as denied:
            self.case.dispatch(self.state, "host.backup.verify", {**verify, "name": "other"})
        self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
        self.assertFalse((self.case.directory / "other").exists())
        final = self.case.dispatch(self.state, "host.backup.verify", verify)
        self.assertEqual(final["state"], "succeeded")
        self.assertEqual(final, self.call("operation.get", op)["result"])
        self.assertEqual(
            {item: item.read_bytes() for item in self.destination.rglob("*") if item.is_file()},
            original,
        )
        self.assertEqual(len(self.engine.backups._jobs), 0)
