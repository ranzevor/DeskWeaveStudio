"""Execute one admitted restore, serializing only publication and status changes."""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager

from deskweave.errors import DeskWeaveError
from deskweave.transport.native._common import cleanup


class RestoreTask:
    def __init__(self, owner, source, destination):
        self.owner = owner
        self.identity = uuid.uuid4().hex
        self.restore_id = uuid.uuid4().hex
        self.source = source
        self.destination = destination
        self.source_root = source.directory
        self.parent = destination.directory
        self.ready = threading.Event()
        self.admitted = False
        self.cancelled = threading.Event()
        self.interrupted = threading.Event()
        self.entered = False
        self.published = False
        self.done = False
        self.outcome = None

    def check_stop(self):
        if self.cancelled.is_set() or self.owner.stopping.is_set():
            raise DeskWeaveError("CANCELLED", "恢复作业已停止。")
        if self.interrupted.is_set():
            raise DeskWeaveError("STORAGE_ERROR", "无法确认取消回执，已停止恢复。")
        self.source.check_time()
        self.destination.check_time()

    def checkpoint(self):
        self.check_stop()
        self.owner.authorize()
        self.check_stop()

    def _begin(self):
        self.checkpoint()
        self.source.check()
        self.destination.check(new=True)
        self.check_stop()

    def prepared(self, result, directory):
        with self.owner.lock:
            self.checkpoint()
            self.owner.ledger.prepared(self.identity, result, directory, check=self.checkpoint)

    @contextmanager
    def publication(self):
        # The storage adapter calls enter after its final checks, immediately
        # before renaming the descriptor. A late cancel can only read the outcome.
        def enter():
            self.check_stop()
            self.entered = True

        self.owner.coordinator.local.check(self.check_stop)
        with self.owner.lock:
            self.checkpoint()
            self.source.check()
            self.destination.check()
            yield enter
            if not self.entered:
                raise DeskWeaveError("STORAGE_ERROR", "恢复没有进入发布阶段。")
            self.published = True

    def _copy(self):
        from deskweave.adapters import backup

        with self.owner.lock:
            self._begin()
            self.owner.ledger.copying(self.identity, check=self._begin)
        backup.restore_workspace(
            self.source.path,
            self.destination.path,
            expected_manifest_sha256=self.source.manifest,
            checkpoint=self.checkpoint,
            _job=self,
        )
        if not self.published:
            raise DeskWeaveError("STORAGE_ERROR", "恢复没有发布工作空间描述。")

    def run(self):
        self.ready.wait()
        if not self.admitted:
            return
        with self.owner.activity():
            try:
                self._copy()
            except BaseException as error:
                if self.published:
                    self.outcome = None
                elif self.entered:
                    self.outcome = "EFFECT_UNCERTAIN"
                elif self.cancelled.is_set() or self.owner.stopping.is_set():
                    self.outcome = "CANCELLED"
                else:
                    self.outcome = (
                        error.code if isinstance(error, DeskWeaveError) else "STORAGE_ERROR"
                    )
                if not isinstance(error, Exception):
                    raise
            finally:
                with self.owner.lock:
                    self.done = True
                    try:
                        self.settle()
                    except (OSError, DeskWeaveError, ExceptionGroup):
                        # A query or close can retry receipt settlement, never the copy.
                        pass

    def settle(self):
        if self.done:
            cleanup(self.source.close, self.destination.close)
            self.owner.ledger.finish(self.identity, self.outcome)
            self.owner.jobs.pop(self.identity, None)

    def before_cancel(self):
        if self.done:
            self.settle()
        elif self.entered:
            outcome = None if self.published else "EFFECT_UNCERTAIN"
            self.owner.ledger.finish(self.identity, outcome)
