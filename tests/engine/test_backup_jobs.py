import hashlib
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from unittest.mock import patch

from deskweave.adapters import backup, operation_records
from deskweave.adapters.backup_files import Layout
from deskweave.adapters.workspace import Workspace
from deskweave.engine.backup_output import OutputSelection
from deskweave.engine.backup_task import BackupTask
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from tests.engine.test_service import EngineCase


class BackupCase(EngineCase):
    def setUp(self):
        super().setUp()
        self.root = self.directory.parent
        self.target = self.root / "output"
        self.editor = self.connect()

    def connect(self, name="owner", **options):
        return self.engine.open_session(
            name, {"workspace.manage", "workflow.read", "workflow.write"}, local=True, **options
        )

    def tearDown(self):
        try:
            self.engine.close()
        finally:
            super().tearDown()

    def selection(self, target=None, **kwargs):
        token = self.engine.grant_backup_output(self.editor, target or self.target, **kwargs)
        return {"outputGrant": token}

    def start(self, params=None, key="create"):
        if params is None:
            params = self.selection()
        return self.success("workspace.backup", params, request_id=key)

    def get(self, op):
        return self.success("operation.get", {"operationId": op})

    def status(self, key="create"):
        return self.success("request.status", {"requestId": key})

    def cancel(self, op, key="cancel"):
        return self.success("operation.cancel", {"operationId": op}, request_id=key)

    def expect_code(self, code, method, args, **kwargs):
        value = self.request(method, args, **kwargs)
        self.assertFalse(value["ok"], value)
        self.assertEqual(value["error"]["code"], code, value)

    def idle(self):
        end = time.monotonic() + 20
        while self.engine.has_work:
            self.assertLess(time.monotonic(), end, "备份作业未结束")
            time.sleep(0.01)

    def history(self, op):
        with self.workspace.transaction() as db:
            operation_records.check_history(
                db, self.workspace.id, self.workspace._read_object, lambda: None
            )
            self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return [
                self.workspace._read_object(row[0])["state"]
                for row in db.execute(
                    "SELECT payload_hash FROM object_event WHERE object_id=? ORDER BY seq", (op,)
                )
            ]

    @contextmanager
    def blocked_copy(self):
        entered, release = threading.Event(), threading.Event()
        original = backup.copy_snapshot

        def blocked(source, destination, check):
            entered.set()
            if not release.wait(20):
                raise TimeoutError
            check()
            return original(source, destination, check)

        with patch.object(backup, "copy_snapshot", blocked):
            try:
                yield entered
            finally:
                release.set()


class BackupJobTests(BackupCase):
    def test_original_admission_and_final_result_survive_disconnect_and_backup(self):
        self.save()
        params = self.selection()
        with self.blocked_copy() as copying:
            admission = self.start(params)
            op = admission["operationId"]
            self.assertEqual(admission, {"operationId": op, "state": "queued", "accepted": True})
            self.assertTrue(copying.wait(10))
            self.assertEqual(self.get(op)["state"], "running")
            self.assertTrue(self.engine.has_work)
            self.assertFalse(self.engine.begin_idle_shutdown())
            self.engine.close_session(self.editor.id)
            self.editor = self.connect()
            self.assertEqual(self.start(params), admission)
            self.assertEqual(
                self.status(),
                {
                    "requestId": "create",
                    "operationId": op,
                    "state": "accepted",
                    "result": admission,
                },
            )
            self.expect_code("RESOURCE_DENIED", "workspace.backup", params, request_id="reuse")
            self.expect_code(
                "REQUEST_CONFLICT", "operation.cancel", {"operationId": op}, request_id="create"
            )
            self.expect_code(
                "REQUEST_CONFLICT",
                "workspace.backup",
                {"outputGrant": "another"},
                request_id="create",
            )
        self.idle()
        final = self.get(op)
        self.assertEqual(final["state"], "succeeded", final)
        manifest = (self.target / "manifest.json").read_bytes()
        self.assertEqual(final["result"]["manifestSha256"], hashlib.sha256(manifest).hexdigest())
        self.assertEqual(self.start(params), admission)
        self.assertEqual(self.status()["state"], "finished")
        self.assertEqual(self.status()["result"], admission)
        self.assertEqual(self.cancel(op), final)
        self.assertEqual(self.status("cancel")["result"], final)
        self.assertEqual(self.history(op), ["queued", "running", "running", "succeeded"])
        other = self.root / "second"
        backup.backup_workspace(self.workspace, other)
        for source, expected in ((self.target, "failed"), (other, "succeeded")):
            for path in source.rglob("*"):
                if path.is_file():
                    raw = path.read_bytes()
                    for private in (str(self.target), params["outputGrant"], self.editor.id):
                        self.assertNotIn(private.encode(), raw, path.name)
            restored = self.root / ("from-" + source.name)
            self.assertFalse(backup.restore_workspace(source, restored)["opened"])
            with Workspace(restored) as ws, closing(Engine(ws)) as service:
                case = EngineCase()
                case.workspace, case.engine = ws, service
                case.editor = service.open_session("owner", {"workspace.manage"}, local=True)
                value = case.success("operation.get", {"operationId": op})
                self.assertEqual(value["state"], expected)
                if expected == "failed":
                    self.assertEqual(value["error"]["code"], "PROCESS_INTERRUPTED")
                else:
                    self.assertEqual(value, final)
                self.assertEqual(
                    case.success("workspace.backup", params, request_id="create"), admission
                )
                self.assertFalse(service.has_work)
        self.assertEqual((self.target / "manifest.json").read_bytes(), manifest)

    def test_grant_belongs_to_exact_session_and_history_to_authorized_owner(self):
        local = self.engine.open_session("owner", set(), local=True)
        remote = self.engine.open_session("owner", {"workspace.manage"})
        for client in (local, remote, replace(self.editor)):
            with self.assertRaises(DeskWeaveError):
                self.engine.grant_backup_output(client, self.target)
        params = self.selection()
        for client in (local, remote):
            self.expect_code("ACCESS_DENIED", "workspace.backup", params, session=client)
        self.expect_code("RESOURCE_DENIED", "workspace.backup", params, session=self.connect())
        self.expect_code(
            "INVALID_ARGUMENT", "workspace.backup", {**params, "directory": str(self.target)}
        )
        self.expect_code(
            "INVALID_ARGUMENT", "workspace.backup", params, request_id=params["outputGrant"]
        )
        admission = self.start(params)
        op = admission["operationId"]
        self.idle()
        changed = self.connect(authorization_version=2)
        for client in (changed, local, remote, self.connect("other")):
            for method in ("operation.get", "operation.cancel"):
                self.expect_code("ACCESS_DENIED", method, {"operationId": op}, session=client)
            if client.client_id == "owner":
                self.expect_code(
                    "ACCESS_DENIED", "request.status", {"requestId": "create"}, session=client
                )
                self.expect_code(
                    "ACCESS_DENIED", "workspace.backup", params, session=client, request_id="create"
                )
        self.assertEqual(self.start(params), admission)
        self.expect_code("RESOURCE_NOT_FOUND", "operation.get", {"operationId": "missing"})
        self.assertEqual(self.status("missing")["state"], "notReceived")

    def test_operation_get_reports_invalid_persisted_json_by_record(self):
        selection = self.selection()
        accepted = self.start(selection)
        self.idle()
        op = accepted["operationId"]
        succeeded = self.get(op)
        self.assertEqual(succeeded["state"], "succeeded")

        with patch.object(backup, "copy_snapshot", side_effect=OSError("synthetic copy failure")):
            failed_admission = self.start(self.selection(self.root / "failed"), key="failed")
            self.idle()
        failed_op = failed_admission["operationId"]
        failed = self.get(failed_op)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"]["code"], "STORAGE_ERROR")
        other = self.connect("other")

        cases = (
            (accepted, "create", succeeded, "payload_hash", "状态事件", b"{"),
            (accepted, "create", succeeded, "checkpoint_hash", "检查点", b"\xff"),
            (accepted, "create", succeeded, "result_hash", "成功结果", b'{"result":'),
            (failed_admission, "failed", failed, "error_hash", "错误记录", b'{"error":'),
        )
        for admission, key, snapshot, column, role, raw in cases:
            with self.subTest(role=role):
                identity = admission["operationId"]
                params = {"operationId": identity}
                if column == "payload_hash":
                    table = "object_event"
                    predicate = (
                        "scope='operation' AND object_id=? AND seq="
                        "(SELECT state_version FROM operation WHERE id=?)"
                    )
                    args = (identity, identity)
                else:
                    table, predicate, args = "operation", "id=?", (identity,)
                with self.workspace.transaction() as db:
                    original = db.execute(
                        f"SELECT {column} FROM {table} WHERE {predicate}", args
                    ).fetchone()[0]
                    malformed = self.workspace._put_bytes(raw)
                    update = f"UPDATE {table} SET {column}=? WHERE {predicate}"
                    self.assertEqual(db.execute(update, (malformed, *args)).rowcount, 1)
                try:
                    result = self.request("operation.get", params)
                    self.assertFalse(result["ok"], result)
                    self.assertEqual(
                        result["error"],
                        {
                            "code": "STORAGE_CORRUPT",
                            "message": f"已存备份作业{role}不符合工作空间 JSON 格式。",
                            "retry": "never",
                        },
                    )
                    self.expect_code("ACCESS_DENIED", "operation.get", params, session=other)
                    with self.workspace.transaction() as db:
                        self.assertEqual(
                            db.execute(
                                f"SELECT {column} FROM {table} WHERE {predicate}", args
                            ).fetchone()[0],
                            malformed,
                        )
                finally:
                    with self.workspace.transaction() as db:
                        self.assertEqual(db.execute(update, (original, *args)).rowcount, 1)
                self.assertEqual(self.get(identity), snapshot)
                self.assertEqual(
                    self.status(key),
                    {
                        "requestId": key,
                        "operationId": identity,
                        "state": "finished",
                        "result": admission,
                    },
                )
        self.assertEqual(self.start(selection), accepted)

    def test_operation_get_preserves_original_checkpoint_error(self):
        admission = self.start()
        self.idle()
        op = admission["operationId"]
        snapshot = self.get(op)
        self.assertEqual(snapshot["state"], "succeeded")
        with self.workspace.transaction() as db:
            event = db.execute(
                "SELECT payload_hash FROM object_event WHERE scope='operation' AND object_id=? "
                "AND seq=(SELECT state_version FROM operation WHERE id=?)",
                (op, op),
            ).fetchone()[0]
        read = self.workspace._read_bytes

        def check_error(code):
            original = DeskWeaveError(code, "合成宿主授权检查失败。")
            pending = observed = False

            def read_event(identity):
                nonlocal pending
                value = read(identity)
                if identity == event:
                    pending = True
                return value

            def current():
                nonlocal pending, observed
                if pending:
                    pending = False
                    observed = True
                    raise original

            client = self.connect(revalidate=current)
            try:
                with patch.object(self.workspace, "_read_bytes", side_effect=read_event):
                    response = self.request("operation.get", {"operationId": op}, session=client)
                self.assertTrue(observed)
                self.assertFalse(response["ok"], response)
                self.assertEqual(response["error"], original.as_dict())
            finally:
                self.engine.close_session(client.id)

        for code in ("INVALID_ARGUMENT", "LIMIT_EXCEEDED"):
            with self.subTest(code=code):
                check_error(code)
                self.assertEqual(self.get(op), snapshot)
                self.assertEqual(self.status()["result"], admission)

    def test_selection_expiry_closure_and_replaced_target_never_write(self):
        for lifetime in (0, -1, True, float("nan"), float("inf")):
            with self.assertRaises(DeskWeaveError):
                self.selection(lifetime=lifetime)
        expired = self.selection(lifetime=10)
        self.elapsed[0] += 11
        self.expect_code("RESOURCE_DENIED", "workspace.backup", expired, request_id="expired")
        self.elapsed[0] = 0
        self.expect_code("RESOURCE_DENIED", "workspace.backup", expired)
        unused = self.selection()
        self.engine.close_session(self.editor.id)
        self.editor = self.connect()
        self.expect_code("RESOURCE_DENIED", "workspace.backup", unused)
        claimed = self.selection()
        self.target.mkdir()
        self.expect_code("INVALID_ARGUMENT", "workspace.backup", claimed, request_id="occupied")
        self.assertEqual(self.status("occupied")["state"], "notReceived")
        self.assertEqual(list(self.target.iterdir()), [])
        with self.assertRaises(DeskWeaveError):
            self.selection()
        below = self.directory / "data" / "nested"
        op = self.start(self.selection(below))["operationId"]
        self.idle()
        self.assertEqual(self.get(op)["error"]["code"], "INVALID_ARGUMENT")
        self.assertFalse(below.exists())

    def test_cancel_queue_and_copy_is_durable_and_idempotent(self):
        with self.blocked_copy() as copying:
            first = self.start()["operationId"]
            self.assertTrue(copying.wait(10))
            second = self.start(self.selection(self.root / "queued"), "queue")["operationId"]
            self.assertEqual(self.get(second)["state"], "queued")
            intent = self.cancel(second)
            self.assertEqual(intent["state"], "cancelling")
            self.assertIsNone(intent["result"])
            self.expect_code(
                "REQUEST_CONFLICT", "operation.cancel", {"operationId": first}, request_id="cancel"
            )
            self.assertEqual(self.get(first)["state"], "running")
            self.assertEqual(self.cancel(first, "first")["state"], "cancelling")
            self.assertEqual(self.status("cancel")["state"], "accepted")
        self.idle()
        for op, states in ((first, ["queued", "running"]), (second, ["queued"])):
            final = self.get(op)
            self.assertEqual(final["state"], "cancelled")
            self.assertEqual(final["error"]["code"], "CANCELLED")
            self.assertEqual(self.cancel(op, "late-" + op), final)
            self.assertEqual(self.history(op), states + ["cancelling", "cancelled"])
        self.assertEqual(self.cancel(second), intent)
        self.assertEqual(self.status("cancel")["result"], intent)
        self.assertEqual(self.status("cancel")["state"], "finished")
        self.assertFalse((self.target / "manifest.json").exists())
        self.assertFalse((self.root / "queued").exists())

    def test_cancel_before_publication_is_honoured_after_checkpoint(self):
        prepared, release = threading.Event(), threading.Event()
        original = BackupTask.prepared

        def wait(task, *args):
            original(task, *args)
            prepared.set()
            if not release.wait(15):
                raise TimeoutError

        with patch.object(BackupTask, "prepared", wait):
            try:
                op = self.start()["operationId"]
                self.assertTrue(prepared.wait(10))
                self.assertEqual(self.cancel(op)["state"], "cancelling")
            finally:
                release.set()
            self.idle()
        self.assertEqual(
            self.history(op), ["queued", "running", "running", "cancelling", "cancelled"]
        )
        self.assertFalse((self.target / "manifest.json").exists())

    def test_completed_rename_wins_even_if_worker_has_not_recorded_its_result(self):
        published, release = threading.Event(), threading.Event()
        original = BackupTask._copy

        def wait(task):
            original(task)
            published.set()
            if not release.wait(15):
                raise TimeoutError

        with patch.object(BackupTask, "_copy", wait):
            try:
                op = self.start()["operationId"]
                self.assertTrue(published.wait(10))
                self.assertTrue((self.target / "manifest.json").is_file())
                result = self.cancel(op)
                self.assertEqual(result["state"], "succeeded")
            finally:
                release.set()
            self.idle()
        self.assertEqual(self.get(op), result)
        self.assertEqual(self.history(op), ["queued", "running", "running", "succeeded"])

    def test_expiry_during_copy_does_not_publish(self):
        with self.blocked_copy() as copying:
            op = self.start(self.selection(lifetime=20))["operationId"]
            self.assertTrue(copying.wait(10))
            self.now[0] += 21
        self.idle()
        self.assertEqual(self.get(op)["error"]["code"], "RESOURCE_DENIED")
        self.assertFalse((self.target / "manifest.json").exists())

    def test_revoked_client_stops_only_its_own_jobs(self):
        with self.blocked_copy() as copying:
            op = self.start()["operationId"]
            self.assertTrue(copying.wait(10))
            self.editor = self.connect("another")
            other = self.start(self.selection(self.root / "other"))["operationId"]
            self.engine.revoke_client("owner")
        self.idle()
        self.assertEqual(self.get(other)["state"], "succeeded")
        self.assertFalse((self.target / "manifest.json").exists())
        self.assertEqual(self.history(op)[-1], "cancelled")

    def test_storage_failure_does_not_echo_native_details(self):
        params = self.selection()
        with patch.object(
            backup, "copy_snapshot", side_effect=OSError(str(self.target) + params["outputGrant"])
        ):
            op = self.start(params)["operationId"]
            self.idle()
        result = self.get(op)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"]["code"], "STORAGE_ERROR")
        self.assertNotIn(str(self.target), str(result))
        self.assertNotIn(params["outputGrant"], str(result))
        self.assertEqual(self.history(op), ["queued", "running", "failed"])

    def test_outer_rollback_never_admits_a_worker_or_releases_a_cancel_signal(self):
        params = self.selection()
        with self.assertRaisesRegex(RuntimeError, "rollback"), self.workspace.transaction():
            self.expect_code("RESOURCE_DENIED", "workspace.backup", params, request_id="create")
            raise RuntimeError("rollback")
        self.assertFalse(self.engine.has_work)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.status()["state"], "notReceived")
        with self.blocked_copy() as copying:
            op = self.start(params)["operationId"]
            self.assertTrue(copying.wait(10))
            with self.assertRaisesRegex(RuntimeError, "rollback"), self.workspace.transaction():
                self.expect_code(
                    "RESOURCE_DENIED", "operation.cancel", {"operationId": op}, request_id="cancel"
                )
                raise RuntimeError("rollback")
            self.assertEqual(self.status("cancel")["state"], "notReceived")
            self.assertFalse(self.engine.backups._task(op).cancelled.is_set())
        self.idle()
        self.assertEqual(self.get(op)["state"], "succeeded")
        self.assertEqual(self.history(op), ["queued", "running", "running", "succeeded"])

    def test_capacity_is_reusable_and_failed_admission_does_not_consume_grant(self):
        with self.blocked_copy() as copying:
            ids = [self.start()["operationId"]]
            self.assertTrue(copying.wait(10))
            for index in range(1, 16):
                args = self.selection(self.root / f"queued-{index}")
                ids.append(self.start(args, f"save-{index}")["operationId"])
            extra = self.selection(self.root / "extra")
            self.expect_code("LIMIT_EXCEEDED", "workspace.backup", extra, request_id="extra")
            self.assertEqual(self.status("extra")["state"], "notReceived")
            for key, op in enumerate(reversed(ids)):
                self.assertEqual(self.cancel(op, f"cancel-{key}")["state"], "cancelling")
        self.idle()
        op = self.start(extra, "extra")["operationId"]
        self.idle()
        self.assertEqual(self.get(op)["state"], "succeeded")
        self.assertEqual(len(self.engine.backups._jobs), 0)
        self.assertFalse(list(self.root.glob("queued-*")))

    @contextmanager
    def fail_detached_close(self):
        # Force the first parent handle to fail once, even when construction
        # does not return a selection to the caller.
        attempts = []
        original = OutputSelection.close

        def close(choice):
            attempts.append(choice.parent)
            if len(attempts) == 1:
                with patch.object(choice.parent._raw, "close", side_effect=OSError("busy")):
                    original(choice)
            else:
                original(choice)

        try:
            with patch.object(OutputSelection, "close", close):
                yield attempts
        finally:
            for parent in set(attempts):
                parent.close()

    def cleanup_unused(self, finish):
        self.selection()
        self.selection(self.root / "another")
        with self.fail_detached_close() as attempts:
            with self.assertRaises(DeskWeaveError) as failure:
                finish()
            self.assertEqual(failure.exception.code, "STORAGE_UNAVAILABLE")
            self.assertFalse(self.engine.backups._choices)
            self.assertEqual(len(attempts), 2)
            self.assertIsNot(attempts[0], attempts[1])
            self.assertTrue(attempts[1].stopped.is_set())
            self.engine.close()
            self.engine.close()
            self.assertEqual(attempts, [attempts[0], attempts[1], attempts[0]])
            self.assertFalse(self.engine.backups._discarded)
        self.assertFalse(self.target.exists())

    def test_closed_session_does_not_strand_an_unused_directory(self):
        self.cleanup_unused(lambda: self.engine.close_session(self.editor.id))

    def test_revoked_client_does_not_strand_an_unused_directory(self):
        self.cleanup_unused(lambda: self.engine.revoke_client(self.editor.client_id))

    def test_shutdown_closes_other_directories_before_retrying_the_first(self):
        self.cleanup_unused(self.engine.close)

    def test_reentrant_close_before_scheduling_cannot_close_the_admission_transaction(self):
        self.check_reentrant_close(scheduled=False)

    def test_reentrant_close_during_backup_admission_never_waits_for_its_worker(self):
        self.check_reentrant_close(scheduled=True)

    def check_reentrant_close(self, *, scheduled):
        attempted = threading.Event()
        registered = False

        def close_during_commit():
            if (
                registered
                and self.engine.backups.busy.is_set() == scheduled
                and not attempted.is_set()
            ):
                attempted.set()
                self.engine.close()

        params = self.selection(revalidate=close_during_commit)
        registered = True
        # Fail promptly if the admission thread ever attempts to wait for
        # the worker that is waiting for admission to finish.
        with patch.object(
            self.engine.backups._pool, "shutdown", side_effect=AssertionError("worker not ready")
        ) as shutdown:
            self.expect_code("RESOURCE_DENIED", "workspace.backup", params, request_id="create")
            shutdown.assert_not_called()
        self.assertTrue(attempted.is_set())
        self.assertFalse(self.workspace.closed)
        self.assertFalse(self.engine.has_work)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.status()["state"], "notReceived")
        op = self.start(params)["operationId"]
        self.idle()
        self.assertEqual(self.get(op)["state"], "succeeded")

    def test_worker_callback_cannot_close_its_own_engine(self):
        caller = threading.current_thread()
        attempted = threading.Event()
        outcome = []

        def revalidate():
            if threading.current_thread() is caller or attempted.is_set():
                return
            try:
                self.engine.close()
            except Exception as error:
                outcome.append(error)
            finally:
                attempted.set()

        self.editor = self.connect(revalidate=revalidate)
        op = self.start()["operationId"]
        self.assertTrue(attempted.wait(10))
        self.assertEqual(len(outcome), 1)
        self.assertIsInstance(outcome[0], DeskWeaveError)
        self.assertEqual(outcome[0].code, "RESOURCE_DENIED")
        self.assertFalse(self.workspace.closed)
        self.idle()
        self.assertEqual(self.get(op)["state"], "succeeded")
        self.engine.close()
        self.assertTrue(self.workspace.closed)

    def test_host_cannot_register_output_after_its_callback_closes_session(self):
        with self.assertRaises(DeskWeaveError) as failure:
            self.selection(revalidate=lambda: self.engine.close_session(self.editor.id))
        self.assertEqual(failure.exception.code, "RESOURCE_DENIED")
        self.assertFalse(self.engine.backups._choices)
        self.assertFalse(self.target.exists())

    def test_failed_selection_cleanup_survives_construction_and_registration_errors(self):
        def reject():
            raise DeskWeaveError("RESOURCE_DENIED", "synthetic rejection")

        for existing in (False, True):
            with self.subTest(existing=existing), self.fail_detached_close() as attempts:
                self.editor = self.connect()
                with self.assertRaises(DeskWeaveError) as error:
                    if existing:
                        self.selection(self.directory)
                    else:
                        self.selection(revalidate=reject)
                self.assertEqual(error.exception.code, "STORAGE_UNAVAILABLE")
                self.assertFalse(self.engine.backups._choices)
                self.engine.close_session(self.editor.id)
                self.assertEqual(attempts, [attempts[0]] * 2)
                self.assertFalse(self.engine.backups._discarded)

    def test_shutdown_retry_releases_output_without_reopening_the_closed_database(self):
        finished = threading.Event()
        run = BackupTask.run

        def observed(task):
            try:
                run(task)
            finally:
                finished.set()

        with patch.object(BackupTask, "run", observed), ExitStack() as faults:
            with self.blocked_copy() as copying:
                params = self.selection()
                accepted = self.start(params)
                op = accepted["operationId"]
                self.assertTrue(copying.wait(10))
                task = self.engine.backups._task(op)
                faults.enter_context(
                    patch.object(task.parent._raw, "close", side_effect=OSError("busy"))
                )
            self.assertTrue(finished.wait(10))
            self.assertTrue(task.published)
            with self.assertRaises(ExceptionGroup):
                self.engine.close()
            self.assertTrue(self.workspace.closed)
            self.assertTrue(self.engine.has_work)

        self.engine.close()
        self.engine.close()
        self.assertFalse(self.engine.has_work)
        self.assertTrue(task._released)
        self.workspace = Workspace(self.directory)
        self.engine = self.make_engine()
        self.editor = self.connect()
        with patch.object(backup, "copy_snapshot") as copy:
            self.assertEqual(self.start(params), accepted)
            self.assertEqual(self.get(op)["state"], "uncertain")
            with self.fail_detached_close() as attempts:
                with self.assertRaises(DeskWeaveError) as failure:
                    self.engine.verify_backup_output(self.editor, op, self.target)
                self.assertEqual(failure.exception.code, "STORAGE_UNAVAILABLE")
                self.assertEqual(self.get(op)["state"], "succeeded")
                self.engine.close()
                self.assertEqual(attempts, [attempts[0]] * 2)
            copy.assert_not_called()

    def test_cancelling_is_not_terminal_until_output_handles_are_closed(self):
        finished = threading.Event()
        run = BackupTask.run

        def observed(task):
            try:
                run(task)
            finally:
                finished.set()

        with patch.object(BackupTask, "run", observed):
            with self.blocked_copy() as copying:
                op = self.start()["operationId"]
                self.assertTrue(copying.wait(10))
                job = self.engine.backups._task(op)
                self.assertEqual(self.cancel(op)["state"], "cancelling")
                failed_close = patch.object(job.selection, "close", side_effect=OSError("busy"))
                failed_close.start()
            try:
                self.assertTrue(finished.wait(10))
                self.assertTrue(self.engine.has_work)
                self.assertEqual(self.history(op), ["queued", "running", "cancelling"])
                self.expect_code("STORAGE_UNAVAILABLE", "operation.get", {"operationId": op})
            finally:
                failed_close.stop()
        self.assertEqual(self.get(op)["state"], "cancelled")
        self.assertFalse(self.engine.has_work)
        self.assertFalse((self.target / "manifest.json").exists())

    def test_drain_blocks_new_work_but_allows_owner_to_read_the_result(self):
        started = self.start()
        op = started["operationId"]
        self.idle()
        self.assertTrue(self.engine.begin_idle_shutdown())
        self.assertEqual(self.status()["result"], started)
        self.assertEqual(self.get(op)["state"], "succeeded")
        self.assertEqual(self.cancel(op), self.get(op))
        with self.assertRaises(DeskWeaveError) as closed:
            self.selection(self.root / "another")
        self.assertEqual(closed.exception.code, "WORKSPACE_CLOSED")
        self.expect_code("WORKSPACE_CLOSED", "workspace.backup", {"outputGrant": "closed"})

    def test_late_revocation_of_an_old_version_does_not_stop_newer_work(self):
        with self.blocked_copy() as copying:
            first = self.start()["operationId"]
            self.assertTrue(copying.wait(10))
            self.editor = self.connect(authorization_version=2)
            current = self.start(self.selection(self.root / "current"), "current")["operationId"]
            self.engine.backups.stop_client(self.editor.client_id, 1)
        self.idle()
        self.assertEqual(self.history(first)[-1], "cancelled")
        self.assertEqual(self.get(current)["state"], "succeeded")
        self.assertFalse((self.target / "manifest.json").exists())

    def test_native_handle_failure_is_queryable_and_late_cancel_releases_slot(self):
        finished = threading.Event()
        run = BackupTask.run

        def observed(task):
            try:
                run(task)
            finally:
                finished.set()

        with patch.object(BackupTask, "run", observed), ExitStack() as faults:
            with self.blocked_copy() as copying:
                op = self.start()["operationId"]
                self.assertTrue(copying.wait(10))
                task = self.engine.backups._task(op)
                close = faults.enter_context(
                    patch.object(
                        task.selection.parent._raw, "close", side_effect=OSError("synthetic busy")
                    )
                )
            self.assertTrue(finished.wait(10))
            self.assertEqual(close.call_count, 3)
            self.assertTrue((self.target / "manifest.json").exists())
            self.assertTrue(self.engine.has_work)
            self.expect_code("STORAGE_UNAVAILABLE", "operation.get", {"operationId": op})
            self.expect_code("STORAGE_UNAVAILABLE", "request.status", {"requestId": "create"})
        final = self.cancel(op)
        self.assertEqual(final["state"], "succeeded")
        self.assertFalse(self.engine.has_work)
        self.assertIsNone(self.engine.backups._task(op))
        self.assertTrue(self.engine.begin_idle_shutdown())
        self.assertEqual(final, self.cancel(op))
        self.assertEqual(self.history(op), ["queued", "running", "running", "succeeded"])

    def test_revocation_during_last_inventory_check_prevents_publication(self):
        expired = threading.Event()
        checked = threading.Event()
        verify = Layout.verify

        def current():
            if expired.is_set():
                checked.set()
                raise DeskWeaveError("ACCESS_DENIED", "synthetic expiry")

        def after_scan(layout, *args, **kwargs):
            verify(layout, *args, **kwargs)
            if kwargs.get("pending") is not None:
                expired.set()

        self.editor = self.connect(revalidate=current)
        with patch.object(Layout, "verify", after_scan):
            op = self.start()["operationId"]
            self.idle()
        self.assertTrue(checked.is_set())
        self.editor = self.connect()
        result = self.get(op)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"]["code"], "ACCESS_DENIED")
        self.assertFalse((self.target / "manifest.json").exists())
        self.assertEqual(self.history(op), ["queued", "running", "running", "failed"])

    def test_publication_wait_rechecks_authorization_outside_both_locks(self):
        expired = threading.Event()

        def current():
            if expired.is_set():
                self.assertFalse(self.workspace._backup_lock.locked())
                raise DeskWeaveError("ACCESS_DENIED", "synthetic expiry")

        class Waiting:
            def acquire(self, *, blocking):
                if blocking:
                    raise AssertionError
                expired.set()
                return False

        self.editor = self.connect(revalidate=current)
        with self.blocked_copy() as copying:
            op = self.start()["operationId"]
            self.assertTrue(copying.wait(10))
            task = self.engine.backups._task(op)
            task.fence = Waiting()
        self.idle()
        self.editor = self.connect()
        self.assertEqual(self.get(op)["error"]["code"], "ACCESS_DENIED")
        self.assertFalse((self.target / "manifest.json").exists())

    def test_final_inventory_covers_changes_during_publication_wait(self):
        for item in ("database", "object", "extra", "unchanged"):
            with self.subTest(item=item):
                self.check_publication_wait(item)

    def check_publication_wait(self, item):
        waiting = threading.Event()
        gate = threading.Lock()
        target = self.root / item

        class Observed:
            def acquire(self, *, blocking):
                acquired = gate.acquire(blocking=blocking)
                if not acquired:
                    waiting.set()
                return acquired

            def release(self):
                gate.release()

        with gate:
            with self.blocked_copy() as copying:
                op = self.start(self.selection(target), item)["operationId"]
                self.assertTrue(copying.wait(10))
                self.engine.backups._task(op).fence = Observed()
            self.assertTrue(waiting.wait(10))
            self.assertFalse((target / "manifest.json").exists())
            if item == "database":
                with (target / "data/workspace.db").open("ab") as out:
                    out.write(b"!")
            elif item == "object":
                path = next((target / "objects/sha256").iterdir())
                path.write_bytes(path.read_bytes() + b"!")
            elif item == "extra":
                (target / "extra").write_bytes(b"extra")
        self.idle()
        value = self.get(op)
        if item == "unchanged":
            self.assertEqual(value["state"], "succeeded", value)
            restored = backup.restore_workspace(
                target,
                self.root / "restored",
                expected_manifest_sha256=value["result"]["manifestSha256"],
            )
            self.assertEqual(restored["integrity"], "verified")
        else:
            self.assertEqual(value["state"], "failed", value)
            self.assertFalse((target / "manifest.json").exists())

    def test_worker_unavailable_does_not_consume_selection_or_admit(self):
        params = self.selection()
        with patch.object(self.engine.backups._pool, "submit", side_effect=RuntimeError):
            self.expect_code("STORAGE_UNAVAILABLE", "workspace.backup", params, request_id="create")
        self.assertFalse(self.engine.has_work)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.status()["state"], "notReceived")
        with self.workspace.transaction() as db:
            for table in ("operation", "object_event", "command_receipt"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        op = self.start(params)["operationId"]
        self.idle()
        self.assertEqual(self.get(op)["state"], "succeeded")
