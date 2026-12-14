"""Trusted launcher connection for restoring a workspace before opening it."""

from __future__ import annotations

import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from deskweave.contracts import method_schema, validate
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads
from deskweave.transport.native._common import (
    Budget,
    Cancellation,
    InitializationError,
    Resource,
    cleanup,
    closed,
)
from deskweave.transport.protocol import ConnectionPolicy

from .client import WorkspaceCoordinator
from .directory import restore_directory
from .restore_selection import Selection, denied, selected_path, selection_hash
from .restore_task import RestoreTask

_METHODS = frozenset({"workspace.restore", "operation.get", "operation.cancel", "request.status"})


class RestoreBootstrap(Resource):
    """One authenticated local client, with receipts independent of the source and target."""

    def __init__(
        self,
        coordinator: WorkspaceCoordinator,
        state_directory,
        *,
        client_id: str,
        policy: ConnectionPolicy,
        authorization_version: int = 1,
        revalidate=None,
        timeout=30,
        cancel=None,
    ):
        from .restore_ledger import RestoreLedger

        if type(coordinator) is not WorkspaceCoordinator or type(policy) is not ConnectionPolicy:
            raise TypeError("恢复需要本地工作空间协调器和连接策略。")
        if not policy.local or "workspace.manage" not in policy.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "恢复需要本地工作空间管理权限。")
        self.coordinator = coordinator
        self._revalidate = revalidate
        self._stopped = threading.Event()
        self.stopping = Cancellation(coordinator.stopped, self._stopped)
        self._caller = threading.local()
        self.lock = threading.Lock()
        self._idle = threading.Condition(self.lock)
        self._verifying = 0
        self._close_lock = threading.Lock()
        self._session = secrets.token_urlsafe(24)
        self._prefix = secrets.token_urlsafe(16) + "."
        self._choices = {}
        self._discarded = set()
        self.jobs = {}
        self.ledger = self._directory = self._pool = None
        self._closed = False
        budget = self._budget(timeout, cancel)
        try:
            with self.activity():
                budget.check()
                coordinator.local.check(budget.check_time)
                self._directory = restore_directory(
                    coordinator.local, selected_path(state_directory)
                )
                self.ledger = RestoreLedger(
                    self._directory, client_id, authorization_version, budget
                )
                budget.check()
                self._pool = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="deskweave-restore"
                )
                with coordinator.lock:
                    if coordinator.closed:
                        raise closed()
                    count = (
                        len(coordinator.sessions)
                        + coordinator.pending
                        + len(coordinator.failed_closes)
                    )
                    if count >= coordinator.max_sessions:
                        raise DeskWeaveError("LIMIT_EXCEEDED", "启动器连接已满。")
                    coordinator.sessions.add(self)
        except BaseException as error:
            if isinstance(error, InitializationError):
                self._discarded.add(error.resource)
            self._abort_initialization(error)
            raise

    @property
    def session(self):
        return self._session

    def authorize(self):
        if self.stopping.is_set():
            raise closed()
        if self.coordinator.local.identity.process_id != os.getpid():
            raise DeskWeaveError("ACCESS_DENIED", "本次恢复属于其他启动器。")
        if self._revalidate is not None:
            try:
                self._revalidate()
            except BaseException as error:
                from asyncio import CancelledError
                from concurrent.futures import CancelledError as FutureCancelled

                if isinstance(error, (CancelledError, FutureCancelled)):
                    raise DeskWeaveError("CANCELLED", "恢复授权检查已取消。") from None
                if not isinstance(error, Exception):
                    raise
                raise DeskWeaveError("ACCESS_DENIED", "本次恢复授权已失效。") from None
        if self.stopping.is_set():
            raise closed()

    def _budget(self, timeout, cancel):
        return Budget(timeout, Cancellation(cancel, self.stopping), self.authorize)

    @contextmanager
    def activity(self):
        if getattr(self._caller, "active", False):
            raise DeskWeaveError("RESOURCE_DENIED", "恢复处理期间不能重入同一连接。")
        self._caller.active = True
        try:
            yield
        finally:
            self._caller.active = False

    @contextmanager
    def _transaction(self, budget):
        budget.acquire(self.lock)
        try:
            yield
        finally:
            self.lock.release()

    def _release(self, item):
        self._discarded.add(item)
        item.close()
        self._discarded.discard(item)

    def _select(self, path, source, lifetime):
        budget = self._budget(30, None)
        with self.activity(), self._transaction(budget):
            for item in tuple(self._discarded):
                self._release(item)
            for key, prior in tuple(self._choices.items()):
                if prior.expired():
                    self._release(self._choices.pop(key))
            if len(self._choices) >= 32:
                raise DeskWeaveError("LIMIT_EXCEEDED", "恢复目录选择已满。")
            try:
                item = Selection(path, source=source, lifetime=lifetime)
            except InitializationError as error:
                self._discarded.add(error.resource)
                raise
            try:
                token = self._prefix + secrets.token_urlsafe(24)
                budget.check()
                item.check(new=True)
                budget.check_time()
                self._choices[token] = item
                return token
            except BaseException:
                self._release(item)
                raise

    def select_source(self, backup_directory, *, lifetime=300):
        """Authorize a complete backup, including the files named by its manifest."""
        return self._select(backup_directory, True, lifetime)

    def select_destination(self, new_path, *, lifetime=300):
        """Pin the parent and a still-unused leaf name."""
        return self._select(new_path, False, lifetime)

    def call(self, method, params, *, request_id, deadline_ms=30000, cancel=None):
        return self.dispatch(
            {
                "protocolVersion": "1.0",
                "kind": "request",
                "id": request_id,
                "session": self.session,
                "workspace": "bootstrap",
                "deadlineMs": deadline_ms,
                "method": method,
                "params": params,
            },
            cancel=cancel,
        )

    def _valid_id(self, value):
        return (
            type(value) is str
            and 1 <= len(value) <= 128
            and self._prefix not in value
            and self.session not in value
            and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)
        )

    def dispatch(self, request, *, cancel=None):
        started = time.monotonic()
        key = request.get("id") if type(request) is dict else None
        header = {
            "protocolVersion": "1.0",
            "kind": "response",
            "replyTo": key if self._valid_id(key) else "invalid",
        }
        try:
            with self.activity():
                requested = request.get("deadlineMs") if type(request) is dict else None
                timeout = (
                    requested / 1000
                    if type(requested) in (int, float) and 1 <= requested <= 86_400_000
                    else 30
                )
                budget = self._budget(timeout, cancel)
                budget.deadline = started + timeout
                budget.check()
                message = loads(
                    dumps(request, checkpoint=budget.check_time), checkpoint=budget.check_time
                )
                validate(
                    "urn:deskweave:message:1#/$defs/requestEnvelope",
                    message,
                    checkpoint=budget.check_time,
                )
                if message["session"] != self.session or message["workspace"] != "bootstrap":
                    raise DeskWeaveError("ACCESS_DENIED", "请求不属于本次恢复连接。")
                method, params = message["method"], message["params"]
                if method not in _METHODS:
                    raise DeskWeaveError("METHOD_UNAVAILABLE", "恢复连接不接受此方法。")
                validate(method_schema(method, "params"), params, checkpoint=budget.check_time)
                if not self._valid_id(message["id"]) or (
                    method == "request.status" and not self._valid_id(params["requestId"])
                ):
                    raise DeskWeaveError("INVALID_ARGUMENT", "恢复请求标识无效。")
                self.coordinator.local.check(budget.check_time)
                with self._transaction(budget):
                    value = self._dispatch(method, params, message["id"], budget)
                    validate(method_schema(method, "result"), value, checkpoint=budget.check_time)
                    response = {**header, "ok": True, "result": value}
                    dumps(response, checkpoint=budget.check_time)
                    budget.check()
                return response
        except DeskWeaveError as error:
            detail = error.as_dict()
            if detail["retry"] not in {"never", "sameRequest", "afterQuery"}:
                detail["retry"] = "never"
        except (OSError, ExceptionGroup):
            detail = DeskWeaveError(
                "STORAGE_ERROR", "恢复作业的存储暂时不可用。", retry="afterQuery"
            ).as_dict()
        return {**header, "ok": False, "error": detail}

    def _dispatch(self, method, params, request_id, budget):
        if method == "request.status":
            value = self.ledger.status(params["requestId"])
            task = self.jobs.get(value["operationId"])
            if task is not None and task.done:
                task.settle()
                value = self.ledger.status(params["requestId"])
            return value
        if method == "operation.get":
            identity = params["operationId"]
            task = self.jobs.get(identity)
            if task is not None:
                task.settle()
            return self.ledger.get(identity)

        payload = digest({"method": method, "params": params})
        original = self.ledger.replay(request_id, method, payload)
        if original is not None:
            return original
        if method == "workspace.restore":
            return self._start(params, request_id, payload, budget)

        identity = params["operationId"]
        task = self.jobs.get(identity)
        if task is not None:
            task.before_cancel()
        try:
            value = self.ledger.cancel(identity, request_id, payload, check=budget.check)
        except DeskWeaveError as error:
            if task is not None and error.retry == "afterQuery":
                task.interrupted.set()
            raise
        if task is not None and value["state"] == "cancelling":
            task.cancelled.set()
        return value

    def _start(self, params, request_id, payload, budget):
        source = self._choices.get(params["sourceGrant"])
        dest = self._choices.get(params["destinationGrant"])
        if source is None or dest is None or not source.source or dest.source:
            raise denied()
        if len(self.jobs) >= 16:
            raise DeskWeaveError("LIMIT_EXCEEDED", "恢复作业已满。")

        def check():
            budget.check()
            source.check()
            dest.check(new=True)
            source.check_time()
            budget.check_time()

        check()
        task = RestoreTask(self, source, dest)
        # Reserve the worker before committing. No filesystem copy is allowed
        # until the admission record has been durably acknowledged.
        try:
            try:
                self._pool.submit(task.run)
            except RuntimeError as error:
                raise DeskWeaveError("WORKSPACE_BUSY", "暂时无法启动恢复作业。") from error
            reply = self.ledger.admit(
                request_id,
                payload,
                task.identity,
                task.restore_id,
                selection_hash(source, dest),
                check=check,
            )
            self.jobs[task.identity] = task
            del self._choices[params["sourceGrant"]], self._choices[params["destinationGrant"]]
            task.admitted = True
            return reply
        except DeskWeaveError as error:
            if error.retry == "afterQuery":
                # A lost acknowledgement can hide committed admission.
                # A fresh selection is required if the result is uncertain.
                del self._choices[params["sourceGrant"]], self._choices[params["destinationGrant"]]
                cleanup(lambda: self._release(source), lambda: self._release(dest))
            raise
        finally:
            task.ready.set()

    @contextmanager
    def _verification(self, budget):
        # Keep both directory selections alive until the check exits. Bulk
        # reads must leave the ledger available to another job's cancellation.
        with self._transaction(budget):
            self._verifying += 1
        try:
            yield
        finally:
            with self._idle:
                self._verifying -= 1
                self._idle.notify_all()

    @contextmanager
    def _reselect(self, path, source, timeout):
        try:
            choice = Selection(path, source=source, lifetime=timeout, existing=True)
        except InitializationError as error:
            with self.lock:
                self._discarded.add(error.resource)
            raise
        try:
            yield choice
        finally:
            with self.lock:
                self._release(choice)

    def verify(self, operation_id, source, destination, *, timeout=30, cancel=None):
        """Reconcile the original copy using two new selections of the same locations."""
        from deskweave.adapters.backup import checked_restoration

        budget = self._budget(timeout, cancel)
        validate(method_schema("operation.get", "params"), {"operationId": operation_id})
        with (
            self.activity(),
            self._verification(budget),
            self._reselect(source, True, timeout) as first,
            self._reselect(destination, False, timeout) as last,
        ):
            self.coordinator.local.check(budget.check_time)
            with self._transaction(budget):
                task = self.jobs.get(operation_id)
                if task is not None:
                    task.settle()
                saved = self.ledger.verification(operation_id, selection_hash(first, last))
            with checked_restoration(
                first.path,
                last.path,
                first.directory,
                last.directory,
                saved,
                checkpoint=budget.check,
            ) as recheck:

                def final():
                    budget.check()
                    first.check()
                    last.check()
                    recheck(final=True)
                    budget.check_time()

                with self._transaction(budget):
                    result = self.ledger.finish(operation_id, None, check=final)
                    budget.check()
                    return result

    def close(self):
        if getattr(self._caller, "active", False):
            raise DeskWeaveError("RESOURCE_DENIED", "恢复处理期间不能关闭自身连接。")
        self._stopped.set()
        with self._close_lock:
            if self._closed:
                return
            with self._idle:
                while self._verifying:
                    self._idle.wait()
                pool = self._pool
            if pool is not None:
                pool.shutdown(wait=True)
            with self.lock:
                self._discarded.update(self._choices.values())
                self._choices.clear()
                cleanup(
                    *(job.settle for job in tuple(self.jobs.values())),
                    *(lambda item=item: self._release(item) for item in tuple(self._discarded)),
                )
                if self.ledger is not None:
                    self.ledger.close()
                if self._directory is not None:
                    self._directory.close()
                self._closed = True
            with self.coordinator.lock:
                self.coordinator.sessions.discard(self)
