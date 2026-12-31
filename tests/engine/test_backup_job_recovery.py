import errno
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from unittest.mock import patch

from deskweave.adapters import backup
from deskweave.adapters.backup_files import Layout
from deskweave.adapters.workspace import Workspace
from deskweave.coordination.directory import Directory, backend
from deskweave.engine.backup_task import BackupTask
from deskweave.engine.service import Engine
from deskweave.errors import DeskWeaveError
from tests.engine.test_backup_jobs import BackupCase
from tests.engine.test_service import EngineCase
from tests.engine.test_workspace_backup import update_database_manifest


class CommitFault(sqlite3.Connection):
    failure = None
    read_limit = 0
    failed_reads = 0

    def execute(self, sql, *args, **kwargs):
        if (
            self.failure is None
            and self.failed_reads < self.read_limit
            and sql.startswith("SELECT * FROM operation WHERE")
        ):
            self.failed_reads += 1
            raise sqlite3.OperationalError("synthetic operation read failure")
        return super().execute(sql, *args, **kwargs)

    def commit(self):
        if self.failure is not None:
            state, stage, outcome = self.failure
            if self.execute(
                "SELECT 1 FROM operation WHERE rowid=(SELECT max(rowid) FROM operation) "
                "AND state=? AND effect_stage=?",
                (state, stage),
            ).fetchone():
                self.failure = None
                if outcome == "accepted":
                    super().commit()
                else:
                    self.rollback()
                raise sqlite3.OperationalError("synthetic commit failure")
        return super().commit()


class BackupRecoveryTests(BackupCase):
    def setUp(self):
        with patch(
            "deskweave.adapters.workspace.sqlite3.connect",
            partial(sqlite3.connect, factory=CommitFault),
        ):
            super().setUp()
        self.db = self.workspace._connection

    def test_admission_rollback_cannot_start_worker_or_consume_selection(self):
        params = self.selection()
        self.db.failure = ("queued", "queued", "rollback")
        with patch.object(backup, "backup_workspace") as copier:
            self.expect_code("STORAGE_UNAVAILABLE", "workspace.backup", params, request_id="create")
            self.assertIsNone(self.db.failure)
            self.assertFalse(self.engine.has_work)
            self.assertEqual(self.status()["state"], "notReceived")
            self.assertFalse(self.target.exists())
            copier.assert_not_called()
        self.assertEqual(self.db.execute("SELECT count(*) FROM operation").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM object_event").fetchone()[0], 0)
        op = self.start(params)["operationId"]
        self.idle()
        self.assertEqual(self.get(op)["state"], "succeeded")

    def test_commit_acknowledgement_loss_at_each_step_never_repeats_work(self):
        for state, stage in (
            ("queued", "queued"),
            ("running", "copying"),
            ("running", "publishing"),
            ("succeeded", "published"),
        ):
            with (
                self.subTest(stage=stage),
                patch.object(backup, "backup_workspace", wraps=backup.backup_workspace) as copier,
            ):
                self.db.failure = (state, stage, "accepted")
                params = self.selection(self.root / stage)
                result = self.start(params, stage)
                self.idle()
                self.assertIsNone(self.db.failure)
                self.assertEqual(self.start(params, stage), result)
                op = result["operationId"]
                self.assertEqual(self.get(op)["state"], "succeeded")
                self.assertEqual(self.history(op), ["queued", "running", "running", "succeeded"])
                copier.assert_called_once()

    def test_publication_checkpoint_rollback_does_not_publish(self):
        self.db.failure = ("running", "publishing", "rollback")
        op = self.start()["operationId"]
        self.idle()
        self.assertIsNone(self.db.failure)
        self.assertEqual(self.get(op)["state"], "failed")
        self.assertFalse((self.target / "manifest.json").exists())
        self.assertEqual(self.history(op), ["queued", "running", "failed"])

    def test_settlement_rollback_retries_only_the_database_write(self):
        self.db.failure = ("succeeded", "published", "rollback")
        with patch.object(backup, "backup_workspace", wraps=backup.backup_workspace) as copier:
            op = self.start()["operationId"]
            self.idle()
            copier.assert_called_once()
        self.assertIsNone(self.db.failure)
        self.assertEqual(self.get(op)["state"], "succeeded")
        self.assertEqual(self.history(op), ["queued", "running", "running", "succeeded"])

    def test_cancel_rollback_does_not_signal_worker_until_acknowledged(self):
        with self.blocked_copy() as copying:
            op = self.start()["operationId"]
            self.assertTrue(copying.wait(10))
            self.db.failure = ("cancelling", "copying", "rollback")
            self.expect_code(
                "STORAGE_UNAVAILABLE", "operation.cancel", {"operationId": op}, request_id="cancel"
            )
            self.assertIsNone(self.db.failure)
            self.assertFalse(self.engine.backups._task(op).cancelled.is_set())
            self.assertEqual(self.get(op)["state"], "running")
            self.assertEqual(self.status("cancel")["state"], "notReceived")
            self.db.failure = ("cancelling", "copying", "accepted")
            intent = self.cancel(op)
            self.assertIsNone(self.db.failure)
            self.assertTrue(self.engine.backups._task(op).cancelled.is_set())
        self.idle()
        self.assertEqual(self.get(op)["state"], "cancelled")
        self.assertEqual(self.cancel(op), intent)
        self.assertEqual(self.history(op), ["queued", "running", "cancelling", "cancelled"])

    @contextmanager
    def lost_reads(self, failure, persistent):
        self.db.failure = failure
        self.db.failed_reads = 0
        self.db.read_limit = float("inf") if persistent else 1
        try:
            yield
            if persistent:
                # Keep the outage through the single worker's settlement attempts.
                self.engine.backups._pool.submit(lambda: None).result(timeout=10)
        finally:
            self.db.read_limit = 0
        self.assertIsNone(self.db.failure)
        self.assertGreaterEqual(self.db.failed_reads, 2 if persistent else 1)

    def check_admission(self, persistent):
        for outcome in ("accepted", "rollback"):
            target = self.root / outcome
            params = self.selection(target)
            committed = outcome == "accepted"
            with (
                self.subTest(outcome=outcome),
                patch.object(backup, "backup_workspace", wraps=backup.backup_workspace) as copier,
            ):
                with (
                    self.lost_reads(("queued", "queued", outcome), persistent),
                    self.workspace.serialized(),
                ):
                    # Keep the worker out until we know the reply and token state.
                    if committed and not persistent:
                        admission = self.start(params, outcome)
                        self.expect_code(
                            "RESOURCE_DENIED", "workspace.backup", params, request_id="reuse"
                        )
                    else:
                        self.expect_code(
                            "STORAGE_UNAVAILABLE", "workspace.backup", params, request_id=outcome
                        )
                    self.assertFalse(target.exists())
                status = self.status(outcome)
                if committed:
                    self.assertIn(status["state"], {"accepted", "finished"})
                    if not persistent:
                        self.assertEqual(status["result"], admission)
                    self.expect_code(
                        "RESOURCE_DENIED", "workspace.backup", params, request_id="reuse"
                    )
                    self.assertEqual(self.start(params, outcome), status["result"])
                    op = status["operationId"]
                else:
                    self.assertEqual(status["state"], "notReceived")
                    copier.assert_not_called()
                    self.assertFalse(target.exists())
                    op = self.start(params, outcome)["operationId"]
                self.idle()
                final = self.get(op)
                if persistent and committed and final["state"] == "failed":
                    self.assertFalse((target / "manifest.json").exists())
                    self.assertLessEqual(copier.call_count, 1)
                    self.assertEqual(self.history(op)[-1], "failed")
                else:
                    self.assertEqual(final["state"], "succeeded", final)
                    copier.assert_called_once()
                    self.assertTrue((target / "manifest.json").exists())
                    self.assertEqual(
                        self.history(op), ["queued", "running", "running", "succeeded"]
                    )
                self.assertEqual(self.status(outcome)["state"], "finished")
                self.assertEqual(self.status("reuse")["state"], "notReceived")

    def test_admission_lost_ack_and_first_read_follow_actual_commit(self):
        self.check_admission(persistent=False)

    def test_admission_lost_ack_and_persistent_read_failure_release_or_settle(self):
        self.check_admission(persistent=True)

    @contextmanager
    def after_preparation(self, target, key):
        prepared, release = threading.Event(), threading.Event()
        original = BackupTask.prepared

        def wait(task, *args):
            original(task, *args)
            prepared.set()
            if not release.wait(15):
                raise TimeoutError

        with patch.object(BackupTask, "prepared", wait):
            try:
                op = self.start(self.selection(target), key)["operationId"]
                self.assertTrue(prepared.wait(10))
                yield op
            finally:
                release.set()

    def check_prepared_cancel(self, persistent):
        for outcome in ("accepted", "rollback"):
            key, target = "cancel-" + outcome, self.root / outcome
            committed = outcome == "accepted"
            with self.subTest(outcome=outcome):
                with (
                    self.lost_reads(("cancelling", "publishing", outcome), persistent),
                    self.after_preparation(target, outcome) as op,
                ):
                    if committed and not persistent:
                        self.assertEqual(self.cancel(op, key)["state"], "cancelling")
                    else:
                        self.expect_code(
                            "STORAGE_UNAVAILABLE",
                            "operation.cancel",
                            {"operationId": op},
                            request_id=key,
                        )
                    if not persistent:
                        task = self.engine.backups._task(op)
                        self.assertEqual(task.cancelled.is_set(), committed)
                        self.assertEqual(
                            self.get(op)["state"], "cancelling" if committed else "running"
                        )
                status = self.status(key)
                self.get(op)
                self.idle()
                final = self.get(op)
                states = ["queued", "running", "running"]
                manifest = target / "manifest.json"
                if committed:
                    self.assertEqual(status["result"]["state"], "cancelling")
                    self.assertEqual(self.cancel(op, key), status["result"])
                    self.assertEqual(self.status(key)["state"], "finished")
                    self.assertEqual(final["state"], "cancelled")
                    self.assertFalse(manifest.exists())
                    self.assertEqual(self.history(op), states + ["cancelling", "cancelled"])
                else:
                    self.assertEqual(status["state"], "notReceived")
                    if persistent:
                        self.assertIn(final["state"], {"failed", "succeeded"})
                    else:
                        self.assertEqual(final["state"], "succeeded")
                    self.assertEqual(manifest.exists(), final["state"] == "succeeded")
                    self.assertEqual(self.history(op), states + [final["state"]])

    def test_prepared_cancel_lost_ack_and_first_read_follow_actual_commit(self):
        self.check_prepared_cancel(persistent=False)

    def test_prepared_cancel_lost_ack_and_persistent_read_failure_block_publication(self):
        self.check_prepared_cancel(persistent=True)

    def test_manifest_readback_failure_requires_original_error_and_normal_cleanup(self):
        source = self.save()
        for failure in ("readback", "cleanup", "close"):
            with self.subTest(failure=failure):
                self.check_manifest_readback_failure(failure)
        loaded = self.success(
            "workflow.read", {"workflowId": "hello", "revision": source["revision"]}
        )
        self.assertEqual(loaded["definition"]["name"], "问候")

    def check_manifest_readback_failure(self, failure):
        key = f"readback-{failure}"
        target = self.root / key
        params = self.selection(target)
        publication = BackupTask.publication
        remove_pending = Directory.remove_pending
        close = Directory.close
        replace = backend.Directory.replace
        readbacks, replacements, cleaned = [], [], []
        cleanup_errors, close_errors = [], []

        output = None

        def fail_readback(stream, _limit):
            nonlocal output
            output = stream.owner
            raise OSError(errno.EIO, "synthetic manifest readback failure")

        @contextmanager
        def unreadable(task):
            with (
                publication(task),
                patch(
                    "deskweave.coordination.directory.read_bounded",
                    side_effect=fail_readback,
                ) as readback,
            ):
                readbacks.append(readback)
                yield

        def cleanup(directory, stream):
            if directory is not output:
                return remove_pending(directory, stream)
            if failure == "cleanup" and not cleanup_errors:
                cleanup_errors.append(True)
                raise OSError(errno.EIO, "synthetic temporary cleanup failure")
            remove_pending(directory, stream)
            cleaned.append(True)

        def close_output(directory):
            close(directory)
            if failure == "close" and directory is output and not close_errors:
                close_errors.append(True)
                raise OSError(errno.EIO, "synthetic output close failure")

        def observe_replace(directory, stream, old, new, **options):
            if new == "manifest.json":
                replacements.append(new)
            return replace(directory, stream, old, new, **options)

        with (
            patch.object(BackupTask, "publication", unreadable),
            patch.object(Directory, "remove_pending", cleanup),
            patch.object(Directory, "close", close_output),
            patch.object(backend.Directory, "replace", observe_replace),
            patch.object(backup, "backup_workspace", wraps=backup.backup_workspace) as copier,
        ):
            accepted = self.start(params, key)
            self.idle()
            operation = accepted["operationId"]
            self.assertEqual(len(readbacks), 1)
            readbacks[0].assert_called_once()
            self.assertEqual(len(cleanup_errors), int(failure == "cleanup"))
            self.assertEqual(len(close_errors), int(failure == "close"))
            self.assertEqual(cleaned, [True])
            self.assertEqual(replacements, [])
            self.assertTrue((target / "data/workspace.db").is_file())
            self.assertFalse((target / "manifest.json").exists())
            result = self.get(operation)
            state = "failed" if failure == "readback" else "uncertain"
            self.assertEqual((result["state"], result["result"]), (state, None))
            self.assertEqual(
                (result["error"]["code"], result["error"]["retry"]),
                ("STORAGE_ERROR", "never")
                if failure == "readback"
                else ("EFFECT_UNCERTAIN", "afterQuery"),
            )
            self.assertNotIn("synthetic", result["error"]["message"])
            self.assertEqual(
                self.status(key),
                {
                    "requestId": key,
                    "operationId": operation,
                    "state": "finished" if failure == "readback" else "uncertain",
                    "result": accepted,
                },
            )
            self.assertEqual(self.start(params, key), accepted)
            copier.assert_called_once()
        self.assertEqual(self.history(operation), ["queued", "running", "running", state])

    def uncertain(self):
        original = BackupTask.publication

        @contextmanager
        def lost(task):
            with original(task):
                yield
                raise OSError("synthetic publication acknowledgement lost")

        with patch.object(BackupTask, "publication", lost):
            op = self.start()["operationId"]
            self.idle()
        result = self.get(op)
        self.assertEqual(result["state"], "uncertain")
        self.assertEqual(result["error"]["code"], "EFFECT_UNCERTAIN")
        self.assertEqual(self.status()["state"], "uncertain")
        return op

    def test_uncertain_reverification_is_read_only_and_validates_every_object(self):
        self.save()
        op = self.uncertain()
        intent = self.cancel(op)
        self.assertEqual(intent["state"], "uncertain")
        self.assertEqual(self.status("cancel")["state"], "uncertain")
        verify = self.engine.verify_backup_output
        for client in (self.connect("other"), self.connect(authorization_version=2)):
            with self.assertRaises(DeskWeaveError) as denied:
                verify(client, op, self.target)
            self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        untouched = self.root / "other"
        with self.assertRaises(DeskWeaveError):
            verify(self.editor, op, untouched)
        self.assertFalse(untouched.exists())
        for path in (
            self.target / "data/workspace.db",
            self.target / "manifest.json",
            next((self.target / "objects/sha256").iterdir()),
        ):
            original = path.read_bytes()
            path.write_bytes(original + b"!")
            with self.assertRaises(DeskWeaveError):
                verify(self.editor, op, self.target)
            self.assertEqual(path.read_bytes(), original + b"!")
            self.assertEqual(self.get(op), intent)
            path.write_bytes(original)
        self.db.failure = ("succeeded", "published", "accepted")
        result = verify(self.editor, op, self.target)
        self.assertIsNone(self.db.failure)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result, self.get(op))
        self.assertEqual(self.cancel(op), intent)
        self.assertEqual(self.status("cancel")["state"], "finished")
        self.assertEqual(self.status("cancel")["result"], intent)
        self.assertEqual(
            self.history(op), ["queued", "running", "running", "uncertain", "succeeded"]
        )
        with self.assertRaises(DeskWeaveError) as conflict:
            verify(self.editor, op, self.target)
        self.assertEqual(conflict.exception.code, "REVISION_CONFLICT")

    def test_publication_cannot_be_confirmed_in_an_outer_transaction(self):
        op = self.uncertain()
        with self.workspace.transaction(), self.assertRaises(DeskWeaveError) as error:
            self.engine.verify_backup_output(self.editor, op, self.target)
        self.assertEqual(error.exception.code, "RESOURCE_DENIED")
        self.assertEqual(self.get(op)["state"], "uncertain")
        self.assertEqual(
            self.engine.verify_backup_output(self.editor, op, self.target)["state"], "succeeded"
        )

    def test_recheck_after_writer_wait_catches_publication_changes(self):
        op = self.uncertain()
        store = self.engine.backups.store
        write = store.write
        marker = self.target / "manifest.json"
        content = marker.read_bytes()

        @contextmanager
        def changed(*args, **kwargs):
            with write(*args, **kwargs) as tx:
                marker.write_bytes(content + b"!")
                yield tx

        with patch.object(store, "write", changed), self.assertRaises(DeskWeaveError) as error:
            self.engine.verify_backup_output(self.editor, op, self.target)
        self.assertEqual(error.exception.code, "RESOURCE_DENIED")
        self.assertEqual(marker.read_bytes(), content + b"!")
        self.assertEqual(self.get(op)["state"], "uncertain")
        self.assertEqual(self.history(op), ["queued", "running", "running", "uncertain"])

    def test_authorization_cannot_change_files_already_rechecked(self):
        self.save()
        op = self.uncertain()
        history = self.history(op)
        database = self.target / "data/workspace.db"
        marker = self.target / "manifest.json"
        descriptor = self.target / "descriptor.json"
        obj = next((self.target / "objects/sha256").iterdir())
        metadata = backup.read_metadata
        recheck = Layout._recheck

        def after_database(layout, directory, name):
            nonlocal ready
            recheck(layout, directory, name)
            if stage == "database" and name == "workspace.db":
                ready = True

        def after_metadata(directory, name):
            nonlocal ready
            raw = metadata(directory, name)
            if stage == "metadata" and name == "descriptor.json" and self.db.in_transaction:
                ready = True
            return raw

        def authorize():
            nonlocal changed
            if ready and not changed and self.db.in_transaction:
                changed = True
                path.write_bytes(original + b"!")

        for stage, path in (
            ("database", database),
            ("metadata", database),
            ("metadata", obj),
            ("metadata", marker),
            ("metadata", descriptor),
        ):
            ready = changed = False
            original = path.read_bytes()
            with self.subTest(stage=stage, item=path.name):
                with (
                    patch.object(Layout, "_recheck", after_database),
                    patch.object(backup, "read_metadata", after_metadata),
                    self.assertRaises(DeskWeaveError) as error,
                ):
                    self.engine.verify_backup_output(
                        self.editor, op, self.target, authorize=authorize
                    )
                self.assertTrue(changed)
                self.assertEqual(error.exception.code, "RESOURCE_DENIED")
                self.assertEqual(path.read_bytes(), original + b"!")
                self.assertEqual(self.get(op)["state"], "uncertain")
                self.assertEqual(self.history(op), history)
                path.write_bytes(original)
        result = self.engine.verify_backup_output(self.editor, op, self.target)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(self.history(op), [*history, "succeeded"])

    def test_last_authorization_after_write_body_cannot_confirm_a_changed_manifest(self):
        op = self.uncertain()
        store = self.engine.backups.store
        write = store.write
        marker = self.target / "manifest.json"
        original = marker.read_bytes()
        exiting = False

        @contextmanager
        def finish(**options):
            nonlocal exiting
            with write(**options) as tx:
                yield tx
                exiting = True

        def authorize():
            if exiting and self.db.in_transaction:
                marker.write_bytes(original + b"!")

        with patch.object(store, "write", finish), self.assertRaises(DeskWeaveError) as error:
            self.engine.verify_backup_output(self.editor, op, self.target, authorize=authorize)
        self.assertEqual(error.exception.code, "RESOURCE_DENIED")
        self.assertEqual(marker.read_bytes(), original + b"!")
        self.assertEqual(self.get(op)["state"], "uncertain")
        self.assertEqual(self.history(op), ["queued", "running", "running", "uncertain"])

    def test_local_authority_and_time_limits_still_apply_during_final_inventory(self):
        op = self.uncertain()
        verify = Layout.verify
        cancel = threading.Event()

        def interrupt(layout, *args, **options):
            verify(layout, *args, **options)
            if options.get("recheck") and options.get("checkpoint") is None:
                if cause == "expired":
                    self.elapsed[0] += 31
                elif cause == "cancel":
                    cancel.set()
                else:
                    self.engine.revoke_client(session.client_id)

        for cause, code in (
            ("expired", "RESOURCE_DENIED"),
            ("cancel", "CANCELLED"),
            ("revoked", "RESOURCE_DENIED"),
        ):
            cancel.clear()
            session = self.connect()
            with self.subTest(cause=cause):
                with (
                    patch.object(Layout, "verify", interrupt),
                    self.assertRaises(DeskWeaveError) as error,
                ):
                    self.engine.verify_backup_output(session, op, self.target, cancel=cancel)
                self.assertEqual(error.exception.code, code)
                self.editor = self.connect()
                self.assertEqual(self.get(op)["state"], "uncertain")
                self.assertEqual(self.history(op), ["queued", "running", "running", "uncertain"])

    def verify_after_busy_commit(self, *, changed):
        op = self.uncertain()
        marker = self.target / "manifest.json"
        content = marker.read_bytes()
        commit = self.db.commit
        blocked = 0

        def observe():
            nonlocal blocked
            state = self.db.execute("SELECT state FROM operation WHERE id=?", (op,)).fetchone()
            if state[0] == "succeeded" and blocked == 0:
                # Only contend with the final write, not the initial checkpoint read.
                reader.execute("BEGIN")
                prior = reader.execute("SELECT state FROM operation WHERE id=?", (op,)).fetchone()
                self.assertEqual(prior[0], "uncertain")
            try:
                return commit()
            except sqlite3.OperationalError as error:
                self.assertEqual(error.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                self.assertTrue(self.db.in_transaction)
                self.assertEqual(state[0], "succeeded")
                blocked += 1
                if blocked == 2:
                    if changed:
                        marker.write_bytes(content + b"!")
                    reader.rollback()
                raise

        with (
            closing(sqlite3.connect(self.directory / "data/workspace.db")) as reader,
            patch.object(self.db, "commit", observe),
        ):
            if changed:
                with self.assertRaises(DeskWeaveError) as error:
                    self.engine.verify_backup_output(self.editor, op, self.target)
                self.assertEqual(error.exception.code, "RESOURCE_DENIED")
            else:
                result = self.engine.verify_backup_output(self.editor, op, self.target)
                self.assertEqual(result["state"], "succeeded")
        self.assertEqual(blocked, 2)
        self.assertEqual(marker.read_bytes(), content + (b"!" if changed else b""))
        states = ["queued", "running", "running", "uncertain"]
        if not changed:
            states.append("succeeded")
        self.assertEqual(self.get(op)["state"], states[-1])
        self.assertEqual(self.history(op), states)

    def test_verify_rejects_changed_manifest_after_blocked_commit(self):
        self.verify_after_busy_commit(changed=True)

    def test_verify_commits_once_if_manifest_unchanged_after_blocked_commit(self):
        self.verify_after_busy_commit(changed=False)

    def test_replaced_directory_with_identical_files_is_not_the_original_publication(self):
        op = self.uncertain()
        moved = self.root / "moved"
        self.target.rename(moved)
        self.target.mkdir()
        for item in sorted(moved.rglob("*")):
            path = self.target / item.relative_to(moved)
            if item.is_dir():
                path.mkdir()
            else:
                path.write_bytes(item.read_bytes())
        with self.assertRaises(DeskWeaveError) as error:
            self.engine.verify_backup_output(self.editor, op, self.target)
        self.assertEqual(error.exception.code, "RESOURCE_DENIED")
        self.assertEqual(self.get(op)["state"], "uncertain")

    def test_backup_rejects_inconsistent_events_receipts_or_terminal_payload(self):
        admission = self.start()
        op = admission["operationId"]
        self.idle()
        self.cancel(op)
        for index, sql in enumerate(
            (
                "DELETE FROM object_event WHERE seq=2",
                "UPDATE object_event SET payload_hash="
                "(SELECT payload_hash FROM object_event WHERE seq=3) WHERE seq=2",
                "UPDATE command_receipt SET result='{}' WHERE method='operation.cancel'",
                "DELETE FROM command_receipt WHERE method='workspace.backup'",
                "UPDATE operation SET result_hash=checkpoint_hash",
                "UPDATE operation SET authorization_version=2",
                "UPDATE operation SET output_ref=params_hash",
            )
        ):
            with self.subTest(sql=sql):
                archive = self.root / f"archive-{index}"
                backup.backup_workspace(self.workspace, archive)
                with closing(sqlite3.connect(archive / "data/workspace.db")) as db, db:
                    self.assertEqual(db.execute(sql).rowcount, 1)
                update_database_manifest(archive)
                copy = self.root / f"copy-{index}"
                with self.assertRaises(DeskWeaveError) as error:
                    backup.restore_workspace(archive, copy)
                self.assertEqual(error.exception.code, "STORAGE_CORRUPT")
                self.assertFalse((copy / "workspace.json").exists())
        self.assertEqual(self.get(op)["state"], "succeeded")


def _interrupt(stage, folder):
    """A synthetic worker in an isolated child exits at a real transaction boundary."""
    case = EngineCase()
    root = Path(folder)
    case.workspace = Workspace(root / "workspace", create=True)
    case.engine = Engine(case.workspace)
    case.editor = case.engine.open_session("owner", {"workspace.manage"}, local=True)
    key = case.engine.grant_backup_output(case.editor, root / "backup")

    def stop(*_):
        os._exit(83)

    def stop_after(original):
        def wrapped(*args):
            original(*args)
            stop()

        return wrapped

    if stage == "queued":
        BackupTask._copy = stop
    elif stage == "copying":
        backup.copy_snapshot = stop
    elif stage == "prepared":
        BackupTask.prepared = stop_after(BackupTask.prepared)
    elif stage == "published":
        BackupTask._copy = stop_after(BackupTask._copy)
    elif stage == "cancelling":

        def blocked(*_):
            threading.Event().wait(20)
            os._exit(84)

        BackupTask._copy = blocked
    else:
        raise ValueError(stage)
    admission = case.success("workspace.backup", {"outputGrant": key}, request_id="start")
    if stage == "cancelling":
        value = case.success(
            "operation.cancel", {"operationId": admission["operationId"]}, request_id="cancel"
        )
        if value["state"] == "cancelling":
            stop()
    threading.Event().wait(20)
    os._exit(84)


class BackupProcessRecoveryTests(unittest.TestCase):
    def test_interruptions_do_not_repeat_writes_or_assume_publication(self):
        for stage, expected in (
            ("queued", "failed"),
            ("copying", "failed"),
            ("cancelling", "cancelled"),
            ("prepared", "uncertain"),
            ("published", "uncertain"),
        ):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                child = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        "import sys; from tests.engine.test_backup_job_recovery "
                        "import _interrupt; _interrupt(*sys.argv[1:])",
                        stage,
                        folder,
                    ],
                    capture_output=True,
                    timeout=60,
                )
                self.assertEqual(child.returncode, 83, child.stderr[-1000:])
                target = root / "backup"

                def files(target=target):
                    return {p: p.read_bytes() for p in target.rglob("*") if p.is_file()}

                before = files()
                self.assertEqual((target / "manifest.json").exists(), stage == "published")
                for attempt in range(2):
                    with (
                        patch.object(backup, "backup_workspace") as copier,
                        Workspace(root / "workspace") as ws,
                        closing(Engine(ws, threaded=False)) as service,
                    ):
                        case = EngineCase()
                        case.workspace, case.engine = ws, service
                        case.editor = service.open_session(
                            "owner", {"workspace.manage"}, local=True
                        )
                        status = case.success("request.status", {"requestId": "start"})
                        op = status["operationId"]
                        self.assertEqual(status["result"]["operationId"], op)
                        self.assertEqual(
                            status["state"], "uncertain" if expected == "uncertain" else "finished"
                        )
                        result = case.success("operation.get", {"operationId": op})
                        self.assertEqual(result["state"], expected)
                        if expected == "failed":
                            self.assertEqual(result["error"]["code"], "PROCESS_INTERRUPTED")
                        if stage == "prepared":
                            with self.assertRaises(DeskWeaveError):
                                service.verify_backup_output(case.editor, op, target)
                        if stage == "published" and not attempt:
                            result = service.verify_backup_output(case.editor, op, target)
                            expected = "succeeded"
                            self.assertEqual(result["state"], expected)
                        self.assertFalse(service.has_work)
                        copier.assert_not_called()
                    self.assertEqual(files(), before)
                    self.assertEqual(target.exists(), stage not in {"queued", "cancelling"})
