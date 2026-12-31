"""Per-Engine admission, cancellation and recovery of full-workspace backups."""

from __future__ import annotations

import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from deskweave.adapters import operation_records as records
from deskweave.adapters.backup import checked_publication
from deskweave.adapters.backup_operations import OperationStore, can_read, request_hash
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
        self._discarded = set()
        self._guard = threading.Lock()
        self._jobs = {}
        self._caller = threading.local()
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

    def _require_session(self, session):
        # The host callback can re-enter the Engine. This last check is
        # local, including when a caller already holds the workspace writer.
        if (
            self.closing.is_set()
            or self.workspace.closed
            or session is None
            or self.engine._sessions.get(getattr(session, "id", None)) is not session
        ):
            raise denied()
        if session._is_revoked():
            raise DeskWeaveError("ACCESS_DENIED", "客户端授权已撤销。")

    def _local(self, session):
        self._require_session(session)
        local(session)
        self._require_session(session)

    def discard(self, choice):
        # Detached outputs have no usable grant. Active jobs retain their own
        # handles until release and settlement, even if an attempt fails.
        try:
            choice.close()
        except BaseException:
            with self._guard:
                self._discarded.add(choice)
            raise

    def _take_discarded(self, session_id=None):
        with self._guard:
            pending = [
                choice
                for choice in self._discarded
                if session_id is None or choice.session.id == session_id
            ]
            self._discarded.difference_update(pending)
        return pending

    def _close_outputs(self, choices):
        failures = []
        for choice in choices:
            try:
                self.discard(choice)
            except BaseException as error:
                failures.append(error)
        self.engine._raise_cleanup(failures)

    def release(self, session_id):
        # Disconnecting a view does not cancel already admitted work.
        pending = self._take_discarded(session_id)
        for key, (choice, _) in tuple(self._choices.items()):
            if choice.session.id == session_id:
                del self._choices[key]
                pending.append(choice)
        self._close_outputs(pending)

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
                    if other.due() and self._choices.pop(key, None) is not None:
                        self.discard(other)
                if revalidate is not None:
                    revalidate()
                choice.check_new()
                token = secrets.token_urlsafe(32)
                budget.check()
                choice.check_time()
                self._require_session(session)
                if self.engine._draining:
                    raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
                if len(self._choices) >= 128:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "未使用的备份位置过多。")
                self._choices[digest(token)] = (choice, revalidate)
            finally:
                self.engine._mutex.release()
        except BaseException:
            self.discard(choice)
            raise
        return token

    def _task(self, identity):
        with self._guard:
            return self._jobs.get(identity)

    def asset_usage_ranges(self, db, session, asset_id, asset_version):
        # Snapshot registration and operation admission both require the
        # workspace writer. A captured upper bound can only narrow the set.
        ranges = self.workspace.backup_ranges()

        def last_version(upper):
            if asset_version is not None:
                row = db.execute(
                    "SELECT sequence FROM asset_version WHERE id=? AND asset_id=?",
                    (asset_version, asset_id),
                ).fetchone()
                return row[0] if row and (upper is None or row[0] <= upper) else None
            if upper is None:
                return db.execute(
                    "SELECT MAX(sequence) FROM asset_version WHERE asset_id=?", (asset_id,)
                ).fetchone()[0]
            return db.execute(
                "SELECT MAX(sequence) FROM asset_version WHERE asset_id=? AND sequence<=?",
                (asset_id, upper),
            ).fetchone()[0]

        for identity, (job, upper) in ranges.items():
            if not job:
                # Storage-only backups do not belong to a business client.
                last = last_version(upper)
                if last is not None:
                    yield "backup", identity, last, None
        for row in db.execute(
            "SELECT * FROM operation WHERE method='workspace.backup' "
            "AND state IN ('queued','running','cancelling')"
        ):
            # An admitted job owns all prospective inputs until SQLite has
            # fixed its snapshot. Each job contributes exactly one range.
            _, upper = ranges.get(row["backup_id"], (True, None))
            last = last_version(upper)
            if last is None:
                continue
            visible = can_read(row, session)
            if upper is None:
                yield "operation", row["id"], last, "工作空间备份作业" if visible else None
            else:
                yield "backup", row["backup_id"], last, "工作空间备份" if visible else None

    def forget(self, job):
        self.workspace.forget_backup(job.backup_id)
        with self._guard:
            if self._jobs.get(job.identity) is job:
                del self._jobs[job.identity]
            if not self._jobs:
                self.busy.clear()

    @contextmanager
    def _active_call(self):
        previous = getattr(self._caller, "active", False)
        self._caller.active = True
        try:
            yield
        finally:
            self._caller.active = previous

    def check_shutdown(self):
        # No worker may wait for itself. The admission transaction also
        # needs its caller until the worker is released, even before submit.
        if getattr(self._caller, "active", False):
            raise DeskWeaveError("RESOURCE_DENIED", "请在备份回调返回后关闭执行服务。")
        if self.busy.is_set() and not self.workspace.closed:
            self.workspace.require_independent()

    def _run(self, job):
        with self._active_call():
            job.run()

    def _schedule(self, job):
        with self._guard:
            if len(self._jobs) >= 16:
                raise DeskWeaveError("LIMIT_EXCEEDED", "待完成的备份作业过多。")
            self._jobs[job.identity] = job
            self.busy.set()
        try:
            self._pool.submit(self._run, job)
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
                self._require_session(session)
                if self._choices.get(key) is not selection:
                    raise denied()

        try:
            with self._active_call(), self.store.write(authorize=check) as tx:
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
                not choice.due()
                and not self.closing.is_set()
                and self.engine._sessions.get(choice.session.id) is choice.session
                and not choice.session._is_revoked()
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
        self.store.query_get(identity, session)
        self._settle(identity)
        return self.store.query_snapshot(self.store.query_get(identity, session))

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

            def before_commit():
                # The transaction has revalidated the host. Do not re-enter
                # it while checking the final inventory and local lifetime.
                choice.check_path()
                recheck(final=True)
                choice.check_time()
                budget.check_time()
                self._require_session(session)

            with (
                checked_publication(
                    choice.path, choice.parent, point, checkpoint=current
                ) as recheck,
                self.store.write(
                    authorize=current, budget=budget, before_commit=before_commit
                ) as tx,
            ):
                actual = self.store.read(tx.db, operation_id, session)
                if actual != row:
                    raise DeskWeaveError("REVISION_CONFLICT", "备份作业已核定。")
                final = tx.move(actual, "succeeded", stage="published")
                result = self.store.snapshot(final)
                choice.check()
                recheck()
            current()
            return result
        finally:
            self.discard(choice)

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
                if self.workspace.closed:
                    # A previous shutdown already closed the database. Only
                    # recovery on the next open may settle its durable row.
                    task.release_output()
                    self.forget(task)
                else:
                    task.flush()
            except Exception as error:
                errors.append(error)
        try:
            self._close_outputs(self._take_discarded())
        except Exception as error:
            errors.append(error)
        if errors:
            raise ExceptionGroup("备份作业收尾失败。", errors)
