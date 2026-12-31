"""A backup worker owns its selected directory from admission through cleanup."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager

from deskweave.adapters import backup
from deskweave.adapters.operation_records import TERMINAL, failure
from deskweave.errors import DeskWeaveError


def complete(tx, row, outcome):
    if row["state"] in TERMINAL or row["state"] == "uncertain":
        return row
    if outcome is None:
        return tx.move(row, "succeeded", stage="published")
    if outcome == "EFFECT_UNCERTAIN":
        return tx.move(row, "uncertain", error=failure(outcome))
    if row["state"] == "cancelling" or outcome == "CANCELLED":
        if row["state"] != "cancelling":
            row = tx.move(row, "cancelling")
        return tx.move(row, "cancelled", error=failure("CANCELLED"))
    return tx.move(row, "failed", error=failure(outcome))


class BackupTask:
    def __init__(self, manager, row, selection):
        self.manager = manager
        self.store = manager.store
        self.identity = row["id"]
        self.backup_id = row["backup_id"]
        self.selection = selection
        self.parent = selection.parent
        self.ready = threading.Event()
        self.admitted = False
        self.unconfirmed = None
        self.cancel_unknown = threading.Event()
        self.cancelled = threading.Event()
        self.fence = threading.Lock()
        self.entered = self.published = False
        self._pre_replace_readback_error = None
        self.done = threading.Event()
        self._release_lock = threading.Lock()
        self._released = False
        self.outcome = None

    def check_stop(self):
        if self.cancelled.is_set() or self.manager.closing.is_set():
            raise DeskWeaveError("CANCELLED", "备份正在收尾。")
        if self.cancel_unknown.is_set():
            raise DeskWeaveError("STORAGE_ERROR", "无法核实取消提交，已停止写入。")
        self.selection.check_time()

    def checkpoint(self):
        self.check_stop()
        self.selection.session.revalidate()

    def _start(self, stage, **options):
        with self.store.write(authorize=self.checkpoint) as tx:
            current = self.store.read(tx.db, self.identity)
            if current["state"] == "cancelling":
                raise DeskWeaveError("CANCELLED", "备份正在取消。")
            if self.unconfirmed is not None:
                if not self.unconfirmed[0].confirmed(tx.db):
                    raise DeskWeaveError("STORAGE_ERROR", "无法核实原备份请求。")
                self.unconfirmed = None
            tx.move(current, "running", stage=stage, **options)

    def prepared(self, result, directory):
        self.selection.check()
        self._start("publishing", publication=result, directory=directory)

    @contextmanager
    def publication(self):
        # No workspace writes or service calls while the manifest is being
        # installed. A concurrent cancel either wins here or reads the outcome.
        # The gate holds the cancellation fence. It called the authorization
        # hook outside both locks, immediately before acquiring them.
        self.selection.check_path()
        self.check_stop()
        self.entered = True
        yield
        self.published = True

    def record_pre_replace_readback_error(self, error):
        self._pre_replace_readback_error = error

    def _copy(self):
        self.checkpoint()
        self.selection.check_new()
        self._start("copying")
        backup.backup_workspace(
            self.store.workspace, self.selection.path, checkpoint=self.checkpoint, _job=self
        )
        if not self.published:
            raise DeskWeaveError("STORAGE_ERROR", "备份完成清单未发布。")

    def run(self):
        self.ready.wait()
        if not self.admitted and self.unconfirmed is None:
            return
        try:
            self._copy()
        except BaseException as error:
            from asyncio import CancelledError
            from concurrent.futures import CancelledError as FutureCancelled

            if self.published:
                self.outcome = None
            elif self.entered:
                if (
                    self._pre_replace_readback_error is not None
                    and isinstance(error, DeskWeaveError)
                    and error.code == "STORAGE_ERROR"
                    and error.__cause__ is self._pre_replace_readback_error
                ):
                    self.outcome = error.code
                else:
                    self.outcome = "EFFECT_UNCERTAIN"
            elif (
                self.cancelled.is_set()
                or self.manager.closing.is_set()
                or isinstance(error, (CancelledError, FutureCancelled))
            ):
                self.outcome = "CANCELLED"
            else:
                self.outcome = error.code if isinstance(error, DeskWeaveError) else "STORAGE_ERROR"
            if not isinstance(error, (Exception, CancelledError)):
                raise
        finally:
            self._pre_replace_readback_error = None
            self._settle()

    def _settle(self):
        self.done.set()
        # Retry only local cleanup and settlement. Never invoke the copier twice.
        for delay in (0, 0.05, 0.25):
            if delay and self.manager.closing.wait(delay):
                break
            try:
                self.flush()
            except (OSError, sqlite3.Error, DeskWeaveError, ExceptionGroup):
                continue
            break

    def release_output(self):
        # The worker and a waiting query may both try to settle the result.
        with self._release_lock:
            if not self._released:
                self.selection.close()
                self._released = True

    def flush(self):
        if not self.done.is_set():
            return
        if self.unconfirmed is not None:
            change, key, selection = self.unconfirmed
            with self.store.workspace.transaction() as db:
                absent = change.absent(db)
            if absent:
                self.manager.return_unused(self, key, selection)
                return
        self.release_output()
        with self.store.write() as tx:
            row = self.store.read(tx.db, self.identity)
            complete(tx, row, self.outcome)
        self.manager.forget(self)
