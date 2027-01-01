from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from examples.engine.process import development_launch

from deskweave.adapters.workspace import Workspace
from deskweave.adapters.workspace_files import publish_new
from deskweave.contracts import method_schema, validate
from deskweave.coordination import (
    StartupAuthority,
    WorkspaceBootstrap,
    WorkspaceCoordinator,
    WorkspaceIdentity,
)
from deskweave.coordination.directory import backend
from deskweave.coordination.server import ControlState, SharedRuntime
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps
from deskweave.process import _wire as wire
from deskweave.process.control import ControlSession
from deskweave.transport.authority import ConnectionAuthority
from deskweave.transport.native import NativeListener, ProcessBinding, connect
from deskweave.transport.native._common import Budget
from deskweave.transport.protocol import ConnectionPolicy


class WorkspaceOpenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launch = development_launch()
        cls.local = ProcessBinding(
            os.getpid(), cls.launch.installation, instance_epoch="workspace-open-host"
        )
        cls.addClassCleanup(cls.local.close)

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="dw-open-")))
        self.selected = self.stack.enter_context(
            WorkspaceIdentity(self.root / "parent" / "合成工作空间", create=True)
        )
        self.coordinator = self.stack.enter_context(
            WorkspaceCoordinator(
                self.launch, self.local, directory=self.root / "runtime", idle_grace=0.2
            )
        )
        self.policy = ConnectionPolicy({"workflow.read", "workspace.manage"}, local=True)
        self.grant, self.plan = self.authorize(self.policy)
        self.processes = []
        self.stack.callback(self.finish)
        original = self.coordinator.open

        def track(*args, **kwargs):
            host = original(*args, **kwargs)
            if host.created:
                self.processes.append(host.control)
            return host

        self.open_host = self.stack.enter_context(
            patch.object(self.coordinator, "open", side_effect=track)
        )

    def finish(self):
        self.coordinator.close()
        for process in self.processes:
            self.assertEqual(process.wait(15), 0, process.diagnostics)

    def authorize(self, policy):
        authority = StartupAuthority(self.selected, self.launch.installation)
        grant = authority.register_host(self.local, policy, lifetime=240, manager=True)
        return grant, authority.seal()

    def bootstrap(self, *, attach=False):
        return self.stack.enter_context(
            WorkspaceBootstrap(
                self.coordinator,
                self.selected,
                self.grant,
                lifetime=120,
                plan=None if attach else self.plan,
                create=not attach,
            )
        )

    @staticmethod
    def message(bootstrap, **overrides):
        return {
            "protocolVersion": "1.0",
            "kind": "request",
            "session": bootstrap.session,
            "workspace": "bootstrap",
            "method": "workspace.open",
            "id": "open",
            "deadlineMs": 90000,
            "params": {"directoryGrant": bootstrap.directory_grant},
            **overrides,
        }

    def rejected(self, response, code):
        validate("urn:deskweave:message:1", response)
        self.assertFalse(response["ok"], response)
        self.assertEqual(response["error"]["code"], code, response)

    def test_requires_live_selection_and_authorized_local_host(self):
        def issue(selected, grant, plan, **options):
            return WorkspaceBootstrap(
                self.coordinator, selected, grant, lifetime=60, plan=plan, **options
            )

        with self.assertRaises(TypeError):
            issue(str(self.selected.path), self.grant, self.plan)
        with self.assertRaises(DeskWeaveError) as caught:
            issue(self.selected, self.grant, self.plan)
        self.assertEqual(caught.exception.code, "WORKSPACE_NOT_FOUND")
        with self.assertRaises(DeskWeaveError) as caught:
            issue(self.selected, self.grant, None, create=True)
        self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        for policy in (
            ConnectionPolicy({"workspace.manage"}),
            ConnectionPolicy({"workflow.read"}, local=True),
        ):
            grant, plan = self.authorize(policy)
            with self.subTest(policy=policy), self.assertRaises(DeskWeaveError) as caught:
                issue(self.selected, grant, plan, create=True)
            self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        binding = self.grant.binding
        for grant in (
            replace(self.grant, secret=b"0" * 32),
            replace(self.grant, binding=replace(binding, expires_at=time.monotonic() - 1)),
            replace(
                self.grant,
                binding=replace(binding, peer=replace(binding.peer, instance_epoch="other")),
            ),
        ):
            with self.assertRaises(DeskWeaveError):
                issue(self.selected, grant, self.plan, create=True)
        with WorkspaceIdentity(self.root / "other", create=True) as other:
            with self.assertRaises(DeskWeaveError) as caught:
                issue(other, self.grant, self.plan, create=True)
            self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
            self.assertEqual(list(other.path.iterdir()), [])
        self.open_host.assert_not_called()
        self.assertEqual(list(self.selected.path.iterdir()), [])

    def test_bootstrap_rejects_injected_paths_identity_and_wrong_connection(self):
        bootstrap, other = self.bootstrap(), self.bootstrap()
        self.assertNotEqual(bootstrap.directory_grant, other.directory_grant)
        self.assertNotEqual(bootstrap.session, other.session)
        valid = self.message(bootstrap)
        for overrides, code in (
            ({"workspace": self.plan.workspace}, "ACCESS_DENIED"),
            ({"session": other.session}, "ACCESS_DENIED"),
            ({"method": "workspace.catalog"}, "METHOD_UNAVAILABLE"),
            ({"method": "workspace.restore"}, "METHOD_UNAVAILABLE"),
            ({"local": True}, "INVALID_ARGUMENT"),
            ({"params": {"directoryGrant": str(self.selected.path)}}, "RESOURCE_DENIED"),
            ({"params": {"directoryGrant": other.directory_grant}}, "RESOURCE_DENIED"),
            ({"params": {"directoryGrant": "x" * 257}}, "INVALID_ARGUMENT"),
            ({"params": {"directoryGrant": True}}, "INVALID_ARGUMENT"),
            ({"params": {"directoryGrant": "x" * 1048576}}, "LIMIT_EXCEEDED"),
            ({"deadlineMs": True}, "INVALID_ARGUMENT"),
            ({"deadlineMs": 0}, "INVALID_ARGUMENT"),
            ({"params": {}}, "INVALID_ARGUMENT"),
        ):
            with self.subTest(code=code):
                self.rejected(bootstrap.dispatch({**valid, **overrides}), code)
        echoed = bootstrap.open(request_id="id-" + bootstrap.directory_grant)
        self.rejected(echoed, "INVALID_ARGUMENT")
        self.assertNotIn(bootstrap.directory_grant, str(echoed))
        for key in ("create", "path", "permissions", "local", "clientId", "outputGrant"):
            params = {**valid["params"], key: True}
            self.rejected(bootstrap.dispatch({**valid, "params": params}), "INVALID_ARGUMENT")
        with self.assertRaises(DeskWeaveError):
            bootstrap.take_host()
        self.open_host.assert_not_called()
        self.assertEqual(list(self.selected.path.iterdir()), [])

    def test_selection_expiry_cancellation_and_close(self):
        bootstrap = self.bootstrap()
        cancel = threading.Event()
        cancel.set()
        self.rejected(bootstrap.open(request_id="cancel", cancel=cancel), "CANCELLED")
        with patch("deskweave.coordination.bootstrap.time") as clock:
            clock.monotonic.return_value = time.monotonic() + 125
            self.rejected(bootstrap.open(request_id="expired"), "RESOURCE_DENIED")
        bootstrap.close()
        self.rejected(bootstrap.open(request_id="closed"), "TRANSPORT_CLOSED")
        current = self.bootstrap()
        self.selected.close()
        self.rejected(current.open(request_id="stale"), "TRANSPORT_CLOSED")
        self.open_host.assert_not_called()
        self.assertEqual(list(self.selected.path.iterdir()), [])

    def test_replaced_directory_with_same_workspace_id_is_not_opened(self):
        bootstrap = self.bootstrap()
        location = self.selected.path
        location.rename(self.root / "original")
        location.mkdir()
        descriptor = location / "workspace.json"
        data = dumps({"id": self.plan.workspace, "formatVersion": "1.0"})
        descriptor.write_bytes(data)
        self.rejected(bootstrap.open(request_id="replace"), "RESOURCE_DENIED")
        self.assertEqual(list(location.iterdir()), [descriptor])
        self.assertEqual(descriptor.read_bytes(), data)
        self.assertEqual(list((self.root / "original").iterdir()), [])
        self.open_host.assert_not_called()

    def test_missing_selection_is_not_recreated_by_coordinator(self):
        bootstrap = self.bootstrap()
        location = self.selected.path
        original = WorkspaceCoordinator.open

        def move(*args, **kwargs):
            location.rename(self.root / "moved")
            return original(self.coordinator, *args, **kwargs)

        self.open_host.side_effect = move
        self.rejected(bootstrap.open(request_id="missing"), "RESOURCE_DENIED")
        self.assertFalse(location.exists())
        self.assertEqual(list((self.root / "moved").iterdir()), [])
        self.assertEqual(self.coordinator.pending, 0)

    def test_parent_change_before_reopen_cannot_redirect_to_another_directory(self):
        bootstrap = self.bootstrap()
        location = self.selected.path
        original = WorkspaceCoordinator.open

        def swap(*args, **kwargs):
            location.rename(self.root / "held")
            location.parent.rename(self.root / "old-parent")
            location.mkdir(parents=True)
            return original(self.coordinator, *args, **kwargs)

        self.open_host.side_effect = swap
        self.rejected(bootstrap.open(request_id="parent"), "RESOURCE_DENIED")
        self.assertEqual(list(location.iterdir()), [])
        self.assertEqual(list((self.root / "held").iterdir()), [])
        self.assertEqual(self.coordinator.sessions, set())

    def test_attach_only_cannot_create_startup_files_in_an_inactive_workspace(self):
        descriptor = self.selected.path / "workspace.json"
        descriptor.write_bytes(dumps({"id": self.plan.workspace, "formatVersion": "1.0"}))
        self.rejected(self.bootstrap(attach=True).open(request_id="attach"), "TRANSPORT_CLOSED")
        self.assertEqual(list(self.selected.path.iterdir()), [descriptor])

    def test_nonempty_directory_is_unchanged_with_and_without_existing_locks(self):
        folder = self.selected.path
        expected = {}
        for item in ("document.txt", ".engine-start.lock", ".engine.lock"):
            expected[item] = ("existing-" + item).encode()
            (folder / item).write_bytes(expected[item])
            self.rejected(self.bootstrap().open(request_id="nonempty"), "INVALID_ARGUMENT")
            self.assertEqual(
                {entry.name: entry.read_bytes() for entry in folder.iterdir()}, expected
            )
        self.assertEqual(self.processes, [])

    def create_in_selection(self):
        return Workspace(
            self.selected.path,
            create=True,
            _identity=self.plan.workspace,
            _directory=self.selected.directory,
        )

    def test_old_workspace_format_is_rejected_before_service_publication(self):
        with self.create_in_selection() as workspace, workspace.transaction() as db:
            db.execute("PRAGMA user_version=14")
        database = self.selected.path / "data/workspace.db"
        before = database.read_bytes()
        descriptor = (self.selected.path / "workspace.json").read_bytes()
        bootstrap = self.bootstrap()
        response = bootstrap.open(request_id="retired", deadline_ms=90000)
        self.rejected(response, "SCHEMA_UNSUPPORTED")
        self.assertEqual(response["error"]["retry"], "never")
        self.assertEqual(self.coordinator.sessions, set())
        self.assertEqual(self.coordinator.pending, 0)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual((self.selected.path / "workspace.json").read_bytes(), descriptor)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 14)
            self.assertIsNone(db.execute("SELECT 1 FROM command_receipt").fetchone())

    def test_nonempty_zero_header_is_rejected_at_the_workspace_open_entry(self):
        with self.create_in_selection() as workspace, workspace.transaction() as db:
            db.execute("PRAGMA user_version=0")
        database = self.selected.path / "data/workspace.db"
        before = database.read_bytes()
        response = self.bootstrap().open(request_id="invalid-zero", deadline_ms=90000)
        self.rejected(response, "STORAGE_CORRUPT")
        self.assertEqual(response["error"]["retry"], "never")
        self.assertEqual(self.coordinator.sessions, set())
        self.assertEqual(database.read_bytes(), before)

    def test_empty_database_reconnect_initializes_same_workspace_id(self):
        with (
            patch.object(
                Workspace,
                "_initialize_storage",
                side_effect=sqlite3.OperationalError("interrupted"),
            ),
            self.assertRaisesRegex(sqlite3.OperationalError, "interrupted"),
        ):
            self.create_in_selection()
        descriptor = self.selected.path / "workspace.json"
        before = descriptor.read_bytes()
        database = self.selected.path / "data/workspace.db"
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_schema").fetchone())
        bootstrap = self.bootstrap()
        response = bootstrap.open(request_id="reconnect", deadline_ms=90000)
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["result"]["workspaceId"], self.plan.workspace)
        self.assertEqual(descriptor.read_bytes(), before)
        host = bootstrap.take_host()
        host.close()
        self.finish()
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(
                db.execute("SELECT request_id FROM command_receipt").fetchall(), [("reconnect",)]
            )

    def test_new_descriptor_does_not_replace_a_concurrent_publication(self):
        folder = self.selected.path
        descriptor = folder / "workspace.json"
        winning = dumps({"formatVersion": "1.0", "id": "concurrent-workspace"})
        directory = self.selected.directory._raw
        publish = directory.replace

        def race(stream, source, target, **options):
            self.assertEqual(target, "workspace.json")
            with descriptor.open("xb") as other:
                other.write(winning)
            return publish(stream, source, target, **options)

        with patch.object(directory, "replace", race), self.assertRaises(DeskWeaveError) as caught:
            with self.create_in_selection():
                self.fail("a new workspace replaced a concurrent descriptor")
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
        self.assertEqual(descriptor.read_bytes(), winning)
        self.assertEqual(
            {item.name for item in folder.iterdir()}, {".engine.lock", "workspace.json"}
        )
        self.assertEqual(self.selected.directory._streams, set())

    def test_embedded_writer_rejects_nonempty_selection_and_descriptor_collision(self):
        occupied = self.root / "occupied"
        occupied.mkdir()
        original = occupied / "existing"
        original.write_bytes(b"preserve")
        with self.assertRaises(DeskWeaveError) as caught:
            with Workspace(occupied, create=True):
                self.fail("unexpected workspace creation")
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(list(occupied.iterdir()), [original])
        self.assertEqual(original.read_bytes(), b"preserve")

        folder = self.root / "new"
        winning = dumps({"formatVersion": "1.0", "id": "first"})

        def compete(source, target):
            with target.open("xb") as stream:
                stream.write(winning)
            return publish_new(source, target)

        with (
            patch("deskweave.adapters.workspace.publish_new", compete),
            self.assertRaises(DeskWeaveError) as caught,
        ):
            with Workspace(folder, create=True):
                self.fail("embedded writer replaced a concurrent workspace")
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
        self.assertEqual((folder / "workspace.json").read_bytes(), winning)
        self.assertEqual(
            {entry.name for entry in folder.iterdir()}, {".engine.lock", "workspace.json"}
        )
        with Workspace(folder, create=True) as existing:
            self.assertEqual(existing.id, "first")

    def test_selected_database_cannot_be_a_hard_link_to_another_file(self):
        folder = self.selected.path
        (folder / "workspace.json").write_bytes(
            dumps({"formatVersion": "1.0", "id": self.plan.workspace})
        )
        other = self.root / "other.db"
        other.write_bytes(b"other file")
        (folder / "data").mkdir()
        os.link(other, folder / "data" / "workspace.db")
        with self.assertRaises(DeskWeaveError) as caught:
            with self.create_in_selection():
                self.fail("a linked database was opened")
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
        self.assertEqual(other.read_bytes(), b"other file")

    def test_database_renamed_at_sqlite_open_is_neither_recreated_nor_replaced(self):
        connect = sqlite3.connect
        database = self.selected.path / "data/workspace.db"
        for replacement in (False, True):
            held = self.root / f"approved-{replacement}.db"

            def race(target, held=held, replacement=replacement, **options):
                database.rename(held)
                if replacement:
                    database.write_bytes(b"different file")
                return connect(target, **options)

            with self.subTest(replacement=replacement), patch.object(sqlite3, "connect", race):
                with self.assertRaises(DeskWeaveError) as caught:
                    with self.create_in_selection():
                        self.fail("SQLite used a substituted file")
                self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
                self.assertEqual(held.read_bytes(), b"")
                if replacement:
                    self.assertEqual(database.read_bytes(), b"different file")
                else:
                    self.assertFalse(database.exists())

    @unittest.skipIf(os.name == "nt", "POSIX directory descriptor relative creation")
    def test_renamed_root_does_not_recreate_the_locator_at_mkdir(self):
        folder = self.selected.path
        moved = self.root / "renamed"
        mkdir = os.mkdir
        raced = threading.Event()

        def race(path, mode=0o777, *, dir_fd=None):
            if Path(path).name == "data" and not raced.is_set():
                raced.set()
                folder.rename(moved)
            return mkdir(path, mode, dir_fd=dir_fd)

        with patch.object(os, "mkdir", race), self.assertRaises(DeskWeaveError) as caught:
            with self.create_in_selection():
                self.fail("the old locator was reopened")
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
        self.assertTrue(raced.is_set())
        self.assertFalse(folder.exists())
        self.assertFalse((moved / "data/workspace.db").exists())

    @unittest.skipIf(os.name == "nt", "POSIX directories can be renamed with open descendants")
    def test_renamed_root_cannot_create_or_write_a_database_in_the_replacement(self):
        connect = sqlite3.connect
        folder = self.selected.path
        moved = self.root / "approved"
        replacement = folder / "data" / "workspace.db"

        def race(target, **options):
            self.assertTrue(replacement.is_file())
            folder.rename(moved)
            replacement.parent.mkdir(parents=True)
            return connect(target, **options)

        with patch.object(sqlite3, "connect", race), self.assertRaises(DeskWeaveError) as caught:
            with self.create_in_selection():
                self.fail("SQLite used a substituted working directory")
        self.assertEqual(caught.exception.code, "RESOURCE_DENIED")
        self.assertEqual(list(replacement.parent.iterdir()), [])
        self.assertEqual((moved / "data/workspace.db").read_bytes(), b"")

    def test_withdrawing_original_selection_during_startup_wait_never_launches(self):
        active = self.bootstrap()
        contended = threading.Event()
        acquire = backend.acquire

        def attempt(stream):
            acquired = acquire(stream)
            if not acquired:
                contended.set()
            return acquired

        with (
            WorkspaceIdentity(self.selected.path, create=True) as competitor,
            ThreadPoolExecutor() as pool,
            competitor.lock(Budget(5)),
            patch.object(backend, "acquire", attempt),
            patch("deskweave.coordination.client.EngineProcess") as start,
        ):
            pending = pool.submit(active.open, request_id="selected")
            self.assertTrue(contended.wait(15))
            self.selected.close()
            self.rejected(pending.result(timeout=5), "CANCELLED")
            start.assert_not_called()
        self.assertEqual(self.coordinator.pending, 0)
        self.assertEqual(
            [item.name for item in self.selected.path.iterdir()], [".engine-start.lock"]
        )

    def test_cancellation_while_waiting_for_startup_lock(self):
        active = self.bootstrap()
        original = WorkspaceIdentity.lock
        entered = threading.Event()

        def waiting(identity, budget, **options):
            entered.set()
            return original(identity, budget, **options)

        with (
            self.selected.lock(Budget(5)),
            patch.object(WorkspaceIdentity, "lock", waiting),
            ThreadPoolExecutor() as pool,
        ):
            pending = pool.submit(active.open, request_id="queued")
            self.assertTrue(entered.wait(15))
            active.close()
            self.rejected(pending.result(timeout=10), "CANCELLED")
            timed = self.bootstrap()
            self.rejected(timed.open(request_id="late", deadline_ms=100), "DEADLINE_EXCEEDED")
        self.assertEqual(self.coordinator.pending, 0)
        self.assertEqual(self.coordinator.sessions, set())
        self.assertEqual(
            [item.name for item in self.selected.path.iterdir()], [".engine-start.lock"]
        )

    def test_same_request_single_exchange_and_concurrent_selectors_share_engine(self):
        first, second = self.bootstrap(), self.bootstrap()
        request = self.message(first)
        validate("urn:deskweave:message:1", request)
        with ThreadPoolExecutor() as pool:
            left = pool.submit(first.dispatch, request)
            duplicate = pool.submit(first.dispatch, request)
            right = pool.submit(second.open, request_id="second", deadline_ms=90000)
            responses = [item.result(timeout=100) for item in (left, duplicate, right)]
        self.assertEqual(responses[0], responses[1])
        expected = {
            "workspaceId": self.plan.workspace,
            "formatVersion": "1.0",
            "permissions": ["workflow.read", "workspace.manage"],
        }
        for response in responses:
            validate("urn:deskweave:message:1", response)
            self.assertTrue(response["ok"], response)
            validate(method_schema("workspace.open", "result"), response["result"])
            self.assertEqual(response["result"], expected)
        responses[0]["result"]["permissions"].clear()
        self.assertEqual(first.dispatch(request), responses[1])
        self.rejected(first.open(request_id="again"), "RESOURCE_DENIED")
        self.rejected(
            first.dispatch(self.message(first, params={"directoryGrant": "other"})),
            "REQUEST_CONFLICT",
        )
        self.rejected(
            first.dispatch(self.message(first, method="workspace.catalog")), "REQUEST_CONFLICT"
        )
        self.assertEqual(self.open_host.call_count, 2)
        self.assertEqual(len(self.processes), 1)
        original, attached = first.take_host(), second.take_host()
        self.assertEqual(original.peer, attached.peer)
        self.assertNotEqual(original.created, attached.created)
        with self.assertRaises(DeskWeaveError):
            first.take_host()
        first.close()
        second.close()
        original.close()
        with attached.connect() as client:
            status = client.call("request.status", {"requestId": "open"}, request_id="lookup")
            self.assertEqual(status["result"]["state"], "finished")
            self.assertEqual(status["result"]["result"], expected)
            response = client.call("workspace.open", request["params"], request_id="wrong-route")
            self.rejected(response, "METHOD_UNAVAILABLE")
        other = attached.authorize(self.local, self.policy, lifetime=60)
        with attached.connect(other) as client:
            status = client.call("request.status", {"requestId": "open"}, request_id="other")
            self.assertEqual(status["result"]["state"], "notReceived")
        attached.close()
        self.finish()
        database = self.selected.path / "data" / "workspace.db"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 15)
            rows = connection.execute(
                "SELECT request_id, payload_hash, result FROM command_receipt ORDER BY request_id"
            ).fetchall()
        self.assertEqual([row[0] for row in rows], ["open", "second"])
        self.assertEqual(
            rows[0][1], digest({"method": "workspace.open", "params": request["params"]})
        )
        self.assertNotIn(first.directory_grant, str(rows))
        self.assertNotIn(str(self.selected.path), str(rows))

    def test_receipt_cancellation_isolated_after_transfer_and_no_stale_handoff(self):
        first = self.bootstrap()
        receipt = first.open(request_id="owner", deadline_ms=90000)
        self.assertTrue(receipt["ok"], receipt)
        host = first.take_host()
        self.assertEqual(first.open(request_id="owner"), receipt)
        self.assertEqual(self.coordinator.sessions, {host})

        entered = threading.Event()
        exchanged = []
        exchange = ControlSession._exchange

        def intercept(control, method, params, budget, **options):
            if method != "host.workspace.receipt" or not params["replayOnly"]:
                return exchange(control, method, params, budget, **options)
            exchanged.append(control)
            receive = control._control.receive

            def wait_for_close(*, budget):
                entered.set()
                if params["requestId"] == "owner":
                    while not budget.cancel.wait(budget.check_time()):
                        pass
                else:
                    budget.deadline = time.monotonic()
                return receive(budget=budget)

            with patch.object(control._control, "receive", wait_for_close):
                return exchange(control, method, params, budget, **options)

        with patch.object(ControlSession, "_exchange", intercept), ThreadPoolExecutor() as pool:
            pending = pool.submit(first.open, request_id="owner", deadline_ms=60000)
            try:
                self.assertTrue(entered.wait(45))
            finally:
                first.close()
            self.rejected(pending.result(timeout=5), "CANCELLED")
            self.assertIsNot(exchanged[0], host.control)
            self.assertTrue(exchanged[0]._closed)
            self.assertFalse(host.control._closed)
            self.assertEqual(self.coordinator.sessions, {host})

            unattached = self.bootstrap(attach=True)
            opened = unattached.open(request_id="before-transfer")
            self.assertTrue(opened["ok"], opened)
            self.rejected(unattached.open(request_id="before-transfer"), "DEADLINE_EXCEEDED")
            self.assertTrue(exchanged[1]._closed)
            with self.assertRaises(DeskWeaveError):
                unattached.take_host()

        self.assertEqual(self.coordinator.sessions, {host})
        with host.connect() as client:
            status = client.call("request.status", {"requestId": "owner"}, request_id="lookup")
            self.assertEqual(status["result"]["result"], receipt["result"])
        self.assertEqual(len(self.processes), 1)
        host.close()

    def test_handoff_checks_the_delegated_host_and_current_business_grant(self):
        master = self.coordinator.open(
            self.selected, self.grant, plan=self.plan, create=True, timeout=90
        )
        delegated = master.register_host(self.local, self.policy, lifetime=120)
        with WorkspaceBootstrap(self.coordinator, self.selected, delegated, lifetime=90) as opening:
            reply = opening.open(request_id="delegated", deadline_ms=60000)
            self.assertTrue(reply["ok"], reply)
            master.revoke_host(delegated.binding.grant_id)
            with self.assertRaises(DeskWeaveError) as caught:
                opening.take_host()
            self.assertIn(caught.exception.code, {"TRANSPORT_CLOSED", "ACCESS_DENIED"})
        self.assertEqual(self.coordinator.sessions, {master})

        business = self.bootstrap(attach=True)
        reply = business.open(request_id="business")
        self.assertTrue(reply["ok"], reply)
        credential = wire.credential(master.control._call("host.client", {}))
        master.revise(
            credential, ConnectionPolicy(set(), local=True), expected_version=1, lifetime=60
        )
        with self.assertRaises(DeskWeaveError) as caught:
            business.take_host()
        self.assertEqual(caught.exception.code, "ACCESS_DENIED")
        self.assertEqual(self.coordinator.sessions, {master})
        self.assertEqual(master.status()["hosts"], 1)
        master.close()

    def test_closing_bootstrap_cancels_handoff_confirmation(self):
        opening = self.bootstrap()
        reply = opening.open(request_id="handoff", deadline_ms=90000)
        self.assertTrue(reply["ok"], reply)
        host = opening._host
        control = host.control
        exchange = control._exchange
        received = threading.Event()

        def intercept(method, params, budget):
            if method != "host.workspace.receipt":
                return exchange(method, params, budget)
            self.assertTrue(params["replayOnly"])
            self.assertLessEqual(params["deadline"], host.grant.binding.expires_at)
            receive = control._control.receive

            def pause(*, budget):
                received.set()
                while not budget.cancel.wait(budget.check_time()):
                    pass
                return receive(budget=budget)

            with patch.object(control._control, "receive", pause):
                return exchange(method, params, budget)

        with patch.object(control, "_exchange", intercept), ThreadPoolExecutor() as pool:
            pending = pool.submit(opening.take_host, timeout=60)
            try:
                self.assertTrue(received.wait(45))
            finally:
                opening.close()
            with self.assertRaises(DeskWeaveError) as caught:
                pending.result(timeout=5)
            self.assertEqual(caught.exception.code, "CANCELLED")
        self.assertTrue(control._closed)
        self.assertEqual(self.coordinator.sessions, set())
        with self.assertRaises(DeskWeaveError) as caught:
            opening.take_host()
        self.assertEqual(caught.exception.code, "TRANSPORT_CLOSED")

    def receipt_channel(self):
        workspace = self.stack.enter_context(self.create_in_selection())
        engine = Engine(workspace, threaded=False)
        self.stack.callback(engine.close)
        authority = self.stack.enter_context(ConnectionAuthority(engine, self.local.identity))
        listener = self.stack.enter_context(NativeListener(self.local))
        runtime = SharedRuntime(
            listener,
            authority,
            self.local,
            max_states=100000,
            max_bytes=16777216,
            identity=self.selected,
            runtime_directory=self.coordinator.runtime,
            plan=self.plan,
            config={"deadline": time.monotonic() + 60},
        )
        self.stack.callback(runtime.close)
        runtime.published.set()
        client = self.stack.enter_context(connect(listener.address, self.local, self.local))
        channel = self.stack.enter_context(listener.accept({os.getpid(): self.local}))
        runtime.claimed(runtime.root, channel)
        state = ControlState(runtime.root, channel)

        def serve():
            runtime.control_messages(
                channel,
                state,
                lambda method, params, budget: runtime.dispatch_control(
                    state, method, params, budget
                ),
            )

        return client, engine, authority, serve

    @staticmethod
    def receipt_params():
        return {
            "requestId": "withdrawn",
            "payloadHash": "1" * 64,
            "deadline": time.monotonic() + 60,
            "replayOnly": False,
        }

    def test_cancelled_control_does_not_admit_a_queued_open(self):
        client, engine, authority, serve = self.receipt_channel()
        control = self.stack.enter_context(
            ControlSession(self.local, self.local, client, "unused", engine.workspace.id)
        )
        waiting, cancel = threading.Event(), threading.Event()
        check = authority.check_grant

        def observe(*args):
            check(*args)
            waiting.set()

        with (
            patch.object(authority, "check_grant", observe),
            ThreadPoolExecutor(max_workers=2) as pool,
            engine.workspace._mutex,
        ):
            service = pool.submit(serve)
            request = pool.submit(
                control._call,
                "host.workspace.receipt",
                self.receipt_params(),
                timeout=60,
                cancel=cancel,
            )
            try:
                self.assertTrue(waiting.wait(45))
            finally:
                cancel.set()
            with self.assertRaises(DeskWeaveError) as caught:
                request.result(timeout=5)
            self.assertEqual(caught.exception.code, "CANCELLED")
            self.assertTrue(control._closed)
            # The service must notice EOF while the workspace is still locked.
            with self.assertRaises(DeskWeaveError) as caught:
                service.result(timeout=10)
            self.assertEqual(caught.exception.code, "TRANSPORT_CLOSED")
        with engine.workspace.transaction() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM command_receipt").fetchone())

    def test_disconnect_at_last_directory_check_rolls_back_uncommitted_receipt(self):
        client, engine, _authority, serve = self.receipt_channel()
        check = self.selected.check
        calls = 0

        def disconnect(*args, **kwargs):
            nonlocal calls
            value = check(*args, **kwargs)
            calls += 1
            if calls == 2:
                client.close()
            return value

        client.send({"id": 1, "method": "host.workspace.receipt", "params": self.receipt_params()})
        with (
            patch.object(self.selected, "check", disconnect),
            self.assertRaises(DeskWeaveError) as caught,
        ):
            serve()
        self.assertEqual(caught.exception.code, "TRANSPORT_CLOSED")
        self.assertEqual(calls, 2)
        with engine.workspace.transaction() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM command_receipt").fetchone())

    def test_live_client_ceiling_and_lost_response(self):
        first = self.bootstrap()
        self.assertTrue(first.open(request_id="original", deadline_ms=90000)["ok"])
        host = first.take_host()
        credential = wire.credential(host.control._call("host.client", {}))
        reduced = ConnectionPolicy({"workspace.manage"}, local=True)
        self.assertEqual(host.revise(credential, reduced, expected_version=1, lifetime=120), 2)
        self.rejected(first.open(request_id="original"), "ACCESS_DENIED")
        with host.connect() as client:
            self.rejected(
                client.call("request.status", {"requestId": "original"}, request_id="old"),
                "ACCESS_DENIED",
            )
        with WorkspaceIdentity(self.selected.path) as separate:
            with WorkspaceBootstrap(
                self.coordinator, separate, self.grant, lifetime=60
            ) as closing_selection:
                acquire = self.open_host.side_effect

                def withdraw(*args, **kwargs):
                    ready = acquire(*args, **kwargs)
                    separate.close()
                    return ready

                with patch.object(self.open_host, "side_effect", withdraw):
                    self.rejected(
                        closing_selection.open(request_id="withdrawn"), "TRANSPORT_CLOSED"
                    )
        self.assertEqual(self.coordinator.sessions, {host})
        with host.connect() as client:
            absent = client.call("request.status", {"requestId": "withdrawn"}, request_id="lookup")
            self.assertEqual(absent["result"]["state"], "notReceived")
        conflict = self.bootstrap(attach=True)
        self.rejected(conflict.open(request_id="original"), "REQUEST_CONFLICT")
        self.assertEqual(self.coordinator.sessions, {host})
        current = self.bootstrap(attach=True)
        response = current.open(request_id="current")
        self.assertEqual(response["result"]["permissions"], ["workspace.manage"])
        current.close()
        pending = self.bootstrap(attach=True)
        original = ControlSession._call

        def drop(control, method, params, **kwargs):
            result = original(control, method, params, **kwargs)
            if method == "host.workspace.receipt":
                raise DeskWeaveError("TRANSPORT_CLOSED", "synthetic lost reply")
            return result

        with patch.object(ControlSession, "_call", drop):
            self.rejected(pending.open(request_id="lost"), "TRANSPORT_CLOSED")
        self.assertEqual(self.coordinator.sessions, {host})
        self.rejected(pending.open(request_id="lost"), "RESOURCE_DENIED")
        with host.connect() as client:
            status = client.call("request.status", {"requestId": "lost"}, request_id="check")
            self.assertEqual(status["result"]["result"], response["result"])
        self.assertEqual(
            host.revise(
                credential, ConnectionPolicy(set(), local=True), expected_version=2, lifetime=60
            ),
            3,
        )
        self.rejected(self.bootstrap(attach=True).open(request_id="denied"), "ACCESS_DENIED")
        with host.connect() as client:
            status = client.call("request.status", {"requestId": "denied"}, request_id="absent")
            self.assertEqual(status["result"]["state"], "notReceived")
        self.assertEqual(self.coordinator.sessions, {host})
        host.close()
