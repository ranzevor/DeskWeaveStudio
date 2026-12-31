"""Exercise the local restore connection with real backups and private launcher state."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from examples.engine import restore as restore_example
from examples.engine.process import development_launch

from deskweave.adapters import backup
from deskweave.adapters.workspace import Workspace
from deskweave.contracts import method_schema, validate
from deskweave.coordination import RestoreBootstrap, WorkspaceCoordinator
from deskweave.errors import DeskWeaveError
from deskweave.transport.native import ProcessBinding
from deskweave.transport.protocol import ConnectionPolicy
from tests.engine.test_workspace_backup import update_database_manifest


class RestoreExampleTests(unittest.TestCase):
    def test_restore_a_workspace_with_a_saved_workflow(self):
        result = restore_example.main()
        validate("urn:deskweave:operation-results:1#/$defs/workspace.restore", result)


class WorkspaceRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launch = development_launch()
        cls.local = ProcessBinding(
            os.getpid(), cls.launch.installation, instance_epoch="restore-test-host"
        )
        cls.addClassCleanup(cls.local.close)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.coordinator = self.enterContext(
            WorkspaceCoordinator(self.launch, self.local, directory=self.root / "runtime")
        )
        self.source, self.destination = self.root / "合成备份", self.root / "恢复副本"
        self.policy = ConnectionPolicy({"workspace.manage"}, local=True)
        self.workspace = self.enterContext(Workspace(self.root / "原件", create=True))
        backup.backup_workspace(self.workspace, self.source)

    def connect(self, policy=None, *, revalidate=None):
        return RestoreBootstrap(
            self.coordinator,
            self.root / "launcher",
            client_id="restore-owner",
            policy=policy if policy is not None else self.policy,
            revalidate=revalidate,
        )

    def select(self, service):
        return {
            "sourceGrant": service.select_source(self.source),
            "destinationGrant": service.select_destination(self.destination),
        }

    def success(self, service, method, params, key=None):
        response = service.call(method, params, request_id=key or uuid4().hex)
        self.assertTrue(response["ok"], response)
        validate("urn:deskweave:message:1", response)
        validate(method_schema(method, "result"), response["result"])
        return response["result"]

    def rejected(self, response, code):
        self.assertFalse(response["ok"], response)
        validate("urn:deskweave:message:1", response)
        self.assertEqual(response["error"]["code"], code, response)

    def terminal(self, service, operation):
        deadline = time.monotonic() + 30
        while True:
            value = self.success(service, "operation.get", operation)
            if value["state"] not in {"queued", "running", "cancelling"}:
                return value
            self.assertLess(time.monotonic(), deadline, value)
            time.sleep(0.02)

    def test_retired_backup_finishes_with_unsupported_format_before_target_creation(self):
        database = self.source / "data/workspace.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("DROP TABLE workspace_settings")
            db.execute("PRAGMA user_version=14")
        raw = database.read_bytes()
        manifest = update_database_manifest(self.source, storage_version=14)

        with (
            self.connect() as service,
            patch.object(backup, "restore_workspace", wraps=backup.restore_workspace) as restore,
        ):
            params = self.select(service)
            accepted = self.success(service, "workspace.restore", params, "retired")
            self.assertTrue(accepted["accepted"])
            operation = {"operationId": accepted["operationId"]}
            done = self.terminal(service, operation)
            self.assertEqual(done["state"], "failed", done)
            self.assertEqual(done["method"], "workspace.restore")
            self.assertIsNone(done["result"])
            self.assertEqual(
                done["error"],
                {
                    "code": "SCHEMA_UNSUPPORTED",
                    "message": "当前版本不支持此备份格式。",
                    "retry": "never",
                },
            )
            replayed = self.success(service, "workspace.restore", params, "retired")
            self.assertEqual(replayed, accepted)
            status = self.success(service, "request.status", {"requestId": "retired"})
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["result"], accepted)
            self.assertEqual(status["operationId"], operation["operationId"])

        restore.assert_called_once()
        self.assertFalse(self.destination.exists())
        self.assertEqual(database.read_bytes(), raw)
        self.assertEqual((self.source / "manifest.json").read_bytes(), manifest)

    @unittest.skipUnless(os.name == "nt", "Windows directory permissions")
    def test_restore_receipts_outlive_the_logon_but_runtime_files_do_not(self):
        from types import SimpleNamespace

        from deskweave.coordination.directory import Directory

        with self.connect():
            pass
        later = SimpleNamespace(
            identity=self.local.identity, process=SimpleNamespace(logon_sid="synthetic-logon")
        )
        with Directory(self.root / "launcher", principal=later):
            pass
        with self.assertRaises(DeskWeaveError):
            with Directory(self.root / "runtime", principal=later):
                self.fail("Session files were accessible to a different logon")

    def test_cancelled_authorization_settles_the_job_and_releases_both_directories(self):
        from asyncio import CancelledError

        caller = threading.current_thread()

        def check():
            if threading.current_thread() is not caller:
                raise CancelledError

        with self.connect(revalidate=check) as service:
            params = self.select(service)
            directories = [service._choices[key].directory for key in params.values()]
            accepted = self.success(service, "workspace.restore", params)
            service._pool.shutdown(wait=True)
            operation = {"operationId": accepted["operationId"]}
            state = self.success(service, "operation.get", operation)
            self.assertEqual(state["state"], "cancelled", state)
            self.assertEqual(state["error"]["code"], "CANCELLED")
            self.assertFalse(service.jobs)
            self.assertTrue(all(directory._closed for directory in directories))
            self.assertFalse(self.destination.exists())

    def test_restored_copy_recovers_unfinished_source_and_its_model_after_explicit_open(self):
        from deskweave.engine.service import Engine
        from deskweave.json import dumps, loads
        from tests.engine.test_drafts import edit
        from tests.engine.test_service import workflow

        definition = workflow()
        model = {"source": dumps(definition).decode(), "definition": definition, "dependencies": {}}
        text = '{\r\n  "name": "未完成'
        engine = Engine(self.workspace, threaded=False)
        try:
            caller = engine.open_session("studio", {"workflow.write"}, local=True)
            with engine.open_document(caller, "hello") as document:
                editor = document.editor_id
                params = edit(document, text, 2, model=model, model_version=1)
                reply = document.call("draft.write", params, request_id="pending")
                self.assertTrue(reply["ok"], reply)
            source = self.root / "含草稿的备份"
            backup.backup_workspace(self.workspace, source)
        finally:
            engine.close()

        with self.connect() as service:
            result = restore_example.restore(service, source, self.destination)
        self.assertFalse(result["opened"])
        self.assertFalse((self.destination / ".engine.lock").exists())
        restored = Engine(Workspace(self.destination), threaded=False)
        try:
            caller = restored.open_session("studio", {"workflow.write"}, local=True)
            with restored.open_document(caller, "hello", editor_id=editor) as document:
                page = document.call(
                    "draft.read",
                    {"workflowId": "hello", "editorId": editor, "cursor": None, "pageSize": 1},
                    request_id="recover",
                )
                self.assertTrue(page["ok"], page)
                (item,) = page["result"]["items"]
                self.assertEqual((item["editVersion"], item["modelEditVersion"]), (2, 1))
                self.assertEqual(document.read(item["sourceResource"]["resourceId"]), text.encode())
                recovered = loads(document.read(item["lastValidModelResource"]["resourceId"]))
                self.assertEqual(recovered, model)
        finally:
            restored.close()

    def test_reconnect_recovers_the_original_job_without_opening_or_recopying(self):
        manifest = (self.source / "manifest.json").read_bytes()
        copy = self.enterContext(
            patch.object(backup, "restore_workspace", wraps=backup.restore_workspace)
        )
        with self.connect() as service:
            params = self.select(service)
            self.assertFalse(self.destination.exists())
            accepted = self.success(service, "workspace.restore", params, "restore")
            self.assertTrue(accepted["accepted"])
            operation = {"operationId": accepted["operationId"]}
            self.assertEqual(
                self.success(service, "workspace.restore", params, "restore"), accepted
            )
            self.rejected(
                service.call("operation.cancel", operation, request_id="restore"),
                "REQUEST_CONFLICT",
            )
            done = self.terminal(service, operation)
            self.assertEqual(done["state"], "succeeded", done)
            self.assertEqual(done["method"], "workspace.restore")
            self.assertEqual(self.success(service, "operation.cancel", operation, "late"), done)
            self.assertNotIn(self.root.name, str(done))
            for grant in params.values():
                self.assertNotIn(grant, str(done))

        with self.connect() as other:
            status = self.success(other, "request.status", {"requestId": "restore"})
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["result"], accepted)
            self.assertEqual(status["operationId"], operation["operationId"])
            self.assertEqual(self.success(other, "operation.get", operation), done)
        self.assertEqual(copy.call_count, 1)
        self.assertEqual((self.source / "manifest.json").read_bytes(), manifest)
        self.assertFalse((self.destination / ".engine.lock").exists())
        self.assertEqual(
            (self.destination / "workspace.json").read_bytes(),
            (self.workspace.path / "workspace.json").read_bytes(),
        )
        self.assertEqual(
            (self.destination / "data/workspace.db").read_bytes(),
            (self.source / "data/workspace.db").read_bytes(),
        )

    def test_only_local_management_can_use_the_two_grants_for_their_own_purposes(self):
        for policy in (
            ConnectionPolicy({"workspace.manage"}),
            ConnectionPolicy({"workflow.read"}, local=True),
        ):
            with self.assertRaises(DeskWeaveError) as error:
                self.enterContext(self.connect(policy))
            self.assertEqual(error.exception.code, "ACCESS_DENIED")
        with self.connect() as service:
            params = self.select(service)
            request = {
                "protocolVersion": "1.0",
                "kind": "request",
                "session": service.session,
                "workspace": "bootstrap",
                "method": "workspace.restore",
                "id": "invalid",
                "deadlineMs": 30000,
                "params": params,
            }
            self.rejected(service.dispatch({**request, "session": "other"}), "ACCESS_DENIED")
            self.rejected(
                service.dispatch({**request, "workspace": self.workspace.id}), "ACCESS_DENIED"
            )
            for changed in (
                {"sourceGrant": str(self.source)},
                {
                    "sourceGrant": params["destinationGrant"],
                    "destinationGrant": params["sourceGrant"],
                },
            ):
                self.rejected(
                    service.dispatch({**request, "params": {**params, **changed}}),
                    "RESOURCE_DENIED",
                )
            status = self.success(service, "request.status", {"requestId": "invalid"})
            self.assertEqual(status["state"], "notReceived")
            self.assertFalse(self.destination.exists())

    def test_failed_worker_start_does_not_admit_a_job_or_consume_the_choices(self):
        with self.connect() as service:
            params = self.select(service)
            with patch.object(service._pool, "submit", side_effect=RuntimeError("unavailable")):
                self.rejected(
                    service.call("workspace.restore", params, request_id="recover"),
                    "WORKSPACE_BUSY",
                )
            status = self.success(service, "request.status", {"requestId": "recover"})
            self.assertEqual(status["state"], "notReceived")
            self.assertFalse(self.destination.exists())
            op = self.success(service, "workspace.restore", params, "recover")
            snapshot = self.terminal(service, {"operationId": op["operationId"]})
            self.assertEqual(snapshot["state"], "succeeded")

    def test_destination_must_still_be_new_at_admission(self):
        with self.connect() as service:
            with self.assertRaises(DeskWeaveError) as error:
                service.select_destination(self.workspace.path)
            self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
            params = self.select(service)
            with Workspace(self.destination, create=True) as active:
                descriptor = (self.destination / "workspace.json").read_bytes()
                self.rejected(
                    service.call("workspace.restore", params, request_id="taken"),
                    "INVALID_ARGUMENT",
                )
                self.assertNotEqual(active.id, self.workspace.id)
                self.assertEqual((self.destination / "workspace.json").read_bytes(), descriptor)
            self.assertEqual(
                self.success(service, "request.status", {"requestId": "taken"})["state"],
                "notReceived",
            )

    def test_cancellation_before_copy_does_not_publish_a_workspace(self):
        entered, release = threading.Event(), threading.Event()
        restore = backup.restore_workspace

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError
            return restore(*args, **kwargs)

        with self.connect() as service, patch.object(backup, "restore_workspace", blocked):
            try:
                accepted = self.success(service, "workspace.restore", self.select(service), "start")
                operation = {"operationId": accepted["operationId"]}
                self.assertTrue(entered.wait(10))
                self.assertEqual(
                    self.success(service, "operation.get", operation)["state"], "running"
                )
                pending = self.success(service, "operation.cancel", operation, "cancel")
                self.assertEqual(pending["state"], "cancelling")
            finally:
                release.set()
            done = self.terminal(service, operation)
            self.assertEqual(done["state"], "cancelled", done)
            self.assertEqual(done["error"]["code"], "CANCELLED")
            self.assertEqual(
                self.success(service, "operation.cancel", operation, "cancel"), pending
            )
            self.assertFalse((self.destination / "workspace.json").exists())
