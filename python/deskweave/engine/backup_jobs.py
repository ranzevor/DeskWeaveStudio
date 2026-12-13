"""Per-Engine admission, cancellation and recovery of full-workspace backups."""

from __future__ import annotations

import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from deskweave.adapters import operation_records as records
from deskweave.adapters.backup import checked_publication
from deskweave.adapters.backup_operations import OperationStore, request_hash
from deskweave.engine.backup_output import OutputSelection, denied, local
from deskweave.engine.backup_task import BackupTask, complete
from deskweave.errors import DeskWeaveError
from deskweave.json import digest
from deskweave.transport.native._common import Budget, Cancellation


class BackupJobs:
    def __init__(self, engine):
        self.engine = engine
        self.workspace = engine.workspace
        self.store = OperationStore(engine.workspace)
        self.closing = threading.Event()
        self.busy = threading.Event()
        self._choices = {}
        self._guard = threading.Lock()
        self._jobs = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deskweave-backup")

    def recover(self):
        # A live output grant is never restored. Work before the manifest
        # barrier cannot have published it. Later work needs read-only proof.
        for identity in self.store.unfinished():
            with self.store.write() as tx:
                row = self.store.read(tx.db, identity)
                self.store.snapshot(row)
                if row["effect_stage"] == "publishing" and row["state"] != "cancelling":
                    outcome = "EFFECT_UNCERTAIN"
                else:
                    outcome = "PROCESS_INTERRUPTED"
                complete(tx, row, outcome)

    def _local(self, session):
        if (
            self.closing.is_set()
            or self.engine._sessions.get(getattr(session, "id", None)) is not session
            or session is None
        ):
            raise denied()
        local(session)

    def _release(self, key):
        choice, _ = self._choices[key]
        choice.close()
        del self._choices[key]

    def release(self, session_id):
        # Disconnecting a view does not cancel already admitted work.
        for key, (choice, _) in tuple(self._choices.items()):
            if choice.session.id == session_id:
                self._release(key)

    def grant(
        self,
        session,
        destination,
        *,
        lifetime=300,
        timeout=30,
        cancel=None,
        authorize=None,
        expected_parent=None,
        revalidate=None,
        not_after=None,
    ):
        budget = Budget(timeout, Cancellation(cancel, self.closing), authorize)
        budget.check()
        self._local(session)
        try:
            choice = OutputSelection(
                self.engine,
                session,
                destination,
                lifetime=lifetime,
                expected_parent=expected_parent,
                not_after=not_after,
            )
        except (OSError, RuntimeError) as error:
            raise denied() from error
        try:
            budget.acquire(self.engine._mutex)
            try:
                self._local(session)
                if self.engine._draining:
                    raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
                for key, (other, _) in tuple(self._choices.items()):
                    if other.due():
                        self._release(key)
                if len(self._choices) >= 128:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "未使用的备份位置过多。")
                if revalidate is not None:
                    revalidate()
                choice.check_new()
                token = secrets.token_urlsafe(32)
                budget.check()
                self._choices[digest(token)] = (choice, revalidate)
            finally:
                self.engine._mutex.release()
        except BaseException:
            choice.close()
            raise
        return token

    def _task(self, identity):
        with self._guard:
            return self._jobs.get(identity)

    def forget(self, job):
        with self._guard:
            if self._jobs.get(job.identity) is job:
                del self._jobs[job.identity]
            if not self._jobs:
                self.busy.clear()

    def _schedule(self, job):
        with self._guard:
            if len(self._jobs) >= 16:
                raise DeskWeaveError("LIMIT_EXCEEDED", "待完成的备份作业过多。")
            self._jobs[job.identity] = job
            self.busy.set()
        try:
            self._pool.submit(job.run)
        except RuntimeError as error:
            raise DeskWeaveError("STORAGE_UNAVAILABLE", "无法启动备份作业。") from error

    def start(self, session, params, request_id):
        self._local(session)
        payload = request_hash(records.BACKUP, params)
        token = params["outputGrant"]
        key = digest(token)
        self.settle_admission(session, request_id, key)
        job = None
        selection = None

        def check():
            if selection is not None:
                choice, current = selection
                if current is not None:
                    current()
                choice.check_new()

        try:
            with self.store.write(authorize=check) as tx:
                replay = self.store.replay(tx.db, session, request_id, records.BACKUP, payload)
                if replay is not None:
                    return replay
                selection = self._choices.get(key)
                if selection is None or selection[0].session is not session:
                    raise denied()
                if token in request_id:
                    raise DeskWeaveError("INVALID_ARGUMENT", "请求标识不能包含目录授权。")
                check()
                choice = selection[0]
                row = tx.create(session, request_id, payload, choice.output_ref)
                job = BackupTask(self, row, choice)
                self._schedule(job)
            # No worker can write the output, or release its handle, before the
            # queued state, event and request receipt have committed together.
            del self._choices[key]
            job.admitted = True
            return records.accepted(job.identity)
        finally:
            if job is not None:
                if not job.admitted:
                    if tx.unknown:
                        # Keep the original worker and reserve the choice until
                        # the exact admission can be read under the writer lock.
                        del self._choices[key]
                        job.unconfirmed = (tx, key, selection)
                    else:
                        self.forget(job)
                job.ready.set()

    def return_unused(self, task, key, selection):
        # Only a proven rollback can return a choice. Disconnected sessions
        # and expired grants no longer own a live parent handle.
        choice, _ = selection
        with self.engine._mutex:
            if self._task(task.identity) is not task:
                return
            if (
                not self.closing.is_set()
                and self.engine._sessions.get(choice.session.id) is choice.session
                and not choice.due()
                and len(self._choices) < 128
            ):
                self._choices[key] = selection
            else:
                task.release_output()
            self.forget(task)

    def settle_admission(self, session, request_id, key=None):
        # If the transaction rolled back there is no receipt to lead a later
        # status query to a worker that exhausted its local cleanup retries.
        if not session.local or "workspace.manage" not in session.permissions:
            return
        with self._guard:
            tasks = tuple(self._jobs.values())
        for task in tasks:
            if not task.done.is_set() or task.unconfirmed is None:
                continue
            change, reserved, _ = task.unconfirmed
            receipt = change.command
            if (
                receipt["client_id"] == session.client_id
                and receipt["authorization_version"] == session.authorization_version
                and (request_id == receipt["request_id"] or key == reserved)
            ):
                self.workspace.require_independent(allow_budget=True)
                task.flush()

    def _settle(self, identity):
        task = self._task(identity)
        if task is not None and task.done.is_set():
            task.flush()

    def get(self, session, params, _request):
        self._local(session)
        identity = params["operationId"]
        self.store.get(identity, session)
        self._settle(identity)
        return self.store.snapshot(self.store.get(identity, session))

    def status(self, session, receipt):
        self._local(session)
        self.store.get(receipt["subject_id"], session)
        self._settle(receipt["subject_id"])
        return self.store.status(session, receipt)

    @contextmanager
    def _publication(self, task):
        if task is None:
            yield
            return
        while not task.fence.acquire(timeout=0.01):
            self.workspace.check_deadline()
        try:
            self.workspace.check_deadline()
            yield
        finally:
            task.fence.release()

    def cancel(self, session, params, request_id):
        self._local(session)
        identity = params["operationId"]
        payload = request_hash(records.CANCEL, params)
        task = self._task(identity)
        with self._publication(task):
            tx = None
            settled = False
            try:
                with self.store.write() as tx:
                    result = self.store.replay(tx.db, session, request_id, records.CANCEL, payload)
                    row = self.store.read(tx.db, identity, session)
                    if task is not None and task.done.is_set():
                        task.release_output()
                        row = complete(tx, row, task.outcome)
                        settled = True
                    if result is None:
                        if row["state"] in {"queued", "running"}:
                            if task is None:
                                raise records.corrupt()
                            if task.entered:
                                row = complete(
                                    tx, row, None if task.published else "EFFECT_UNCERTAIN"
                                )
                            else:
                                row = tx.move(row, "cancelling")
                        result = self.store.snapshot(row)
                        tx.receipt(row, request_id, records.CANCEL, payload, result)
            finally:
                if (
                    task is not None
                    and tx is not None
                    and tx.unknown
                    and tx.operation is not None
                    and tx.operation["state"] == "cancelling"
                ):
                    # Never release the publication fence assuming a rollback.
                    # Cleanup will read the committed state before deciding the outcome.
                    task.cancel_unknown.set()
            if task is not None:
                if row["state"] == "cancelling":
                    task.cancelled.set()
                if settled:
                    self.forget(task)
            return result

    def verify(
        self,
        session,
        operation_id,
        destination,
        *,
        timeout=30,
        cancel=None,
        authorize=None,
        expected_parent=None,
    ):
        # Selection for recovery conveys no permission to write to this location.
        self.workspace.require_independent()
        budget = Budget(timeout, Cancellation(cancel, self.closing), authorize)

        def current():
            budget.check()
            self._local(session)

        current()
        with self.workspace.transaction(
            deadline=budget.deadline, acquire=budget.acquire, authorize=current
        ) as db:
            row = self.store.read(db, operation_id, session)
            if row["state"] != "uncertain":
                raise DeskWeaveError("REVISION_CONFLICT", "此作业不需要核对备份发布结果。")
            point = self.store.point(row)
        try:
            choice = OutputSelection(
                self.engine,
                session,
                destination,
                lifetime=timeout,
                expected_parent=expected_parent,
                existing=True,
            )
        except (OSError, RuntimeError) as error:
            raise denied() from error
        try:
            if choice.output_ref != row["output_ref"]:
                raise denied()

            def unchanged():
                choice.check()
                recheck()

            with (
                checked_publication(
                    choice.path, choice.parent, point, checkpoint=current
                ) as recheck,
                self.store.write(authorize=current, budget=budget, check_wait=unchanged) as tx,
            ):
                actual = self.store.read(tx.db, operation_id, session)
                if actual != row:
                    raise DeskWeaveError("REVISION_CONFLICT", "备份作业已核定。")
                final = tx.move(actual, "succeeded", stage="published")
                result = self.store.snapshot(final)
                unchanged()
            current()
            return result
        finally:
            choice.close()

    def stop_client(self, client_id, version=None):
        with self._guard:
            tasks = tuple(self._jobs.values())
        for task in tasks:
            session = task.selection.session
            if session.client_id == client_id and (
                version is None or version == session.authorization_version
            ):
                task.cancelled.set()

    def close(self):
        self.closing.set()
        self._pool.shutdown(wait=True)
        with self._guard:
            tasks = tuple(self._jobs.values())
        errors = []
        for task in tasks:
            try:
                task.flush()
            except Exception as error:
                errors.append(error)
        if errors:
            raise ExceptionGroup("备份作业收尾失败。", errors)
