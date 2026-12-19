"""Own single-input admission, operation routing and shutdown for one workspace."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass

from deskweave.adapters import input_records
from deskweave.adapters.backup_operations import request_hash
from deskweave.adapters.input_operations import InputStore
from deskweave.adapters.operation_records import CANCEL, SUBMIT
from deskweave.engine.input_actions import prepare
from deskweave.engine.input_recovery import InputRecovery
from deskweave.engine.run_targets import require_topology_capability
from deskweave.errors import DeskWeaveError


@dataclass(frozen=True, slots=True)
class InputRequest:
    # The dispatcher leaves the workspace and Engine locks before any Agent call.
    execute: Callable


def _method(workspace, identity):
    with workspace.transaction() as db:
        row = db.execute("SELECT method FROM operation WHERE id=?", (identity,)).fetchone()
        return row[0] if row else None


def _route(workspace, session, identity):
    if not session.local or not session.permissions & {"workspace.manage", "desktop.input"}:
        raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取本地作业。")
    method = _method(workspace, identity)
    if method is None:
        raise DeskWeaveError("RESOURCE_NOT_FOUND", "没有找到此作业。")
    return method == SUBMIT


class InputJobs:
    def __init__(self, engine):
        self.engine = engine
        self.workspace = engine.workspace
        self.store = InputStore(self.workspace)
        self.monitor = engine.runs.emergency
        self.recovery = InputRecovery(self)
        self.monitor.reconcile_input_jobs = self._reconcile
        self.busy = threading.Event()
        self._guard = threading.Lock()
        self._active = None
        self._pending = {}
        self._caller = threading.local()

    def recover(self):
        self.recovery.recover()

    @contextmanager
    def serving(self):
        previous = getattr(self._caller, "active", False)
        self._caller.active = True
        try:
            yield
        finally:
            self._caller.active = previous

    def check_shutdown(self):
        if getattr(self._caller, "active", False):
            raise DeskWeaveError("RESOURCE_DENIED", "请在单次输入回调返回后关闭执行服务。")
        with self._guard:
            pending = bool(self._pending)
        if (self.busy.is_set() or pending) and not self.workspace.closed:
            self.workspace.require_independent()

    def stop_client(self, client_id, version=None):
        with self._guard:
            task = self._active
            if (
                task is not None
                and task.session.client_id == client_id
                and (version is None or version == task.session.authorization_version)
            ):
                task.cancel.set()

    def stop_all(self):
        with self._guard:
            if self._active is not None:
                self._active.cancel.set()

    def close(self):
        with self._guard:
            task = self._active
        if task is not None:
            task.done.wait()
        with self._guard:
            pending = tuple(self._pending)
        for identity in pending:
            self._flush(identity)

    def finalize(self, identity, outcome):
        if outcome.cleanup not in input_records.CLEAN:
            self.monitor.pending_input_job(identity, True)
        # Only the finishing worker handles a transient write failure. A
        # concurrent reader can still see the last committed checkpoint.
        for _ in range(2):
            try:
                return outcome.save(self.store, identity)
            except (DeskWeaveError, sqlite3.Error, OSError):
                continue
        # No worker remains for this local receipt. Queries and orderly
        # shutdown retry it even if the original admission left no database row.
        with self._guard:
            self._pending[identity] = outcome
        return None

    def _flush(self, identity):
        with self._guard:
            outcome = self._pending.get(identity)
        if outcome is None:
            return None
        row = outcome.save(self.store, identity)
        with self._guard:
            if self._pending.get(identity) is outcome:
                self._pending.pop(identity)
        return row

    def _reconcile(self, identities, agent, budget):
        for identity in identities:
            budget.check()
            self._flush(identity)
        self.recovery.reconcile(identities, agent, budget)

    def forget(self, task):
        task.prepared = None
        with self._guard:
            if self._active is task:
                self._active = None
                self.busy.clear()
            task.done.set()

    def settle_admission(self, session, request_id):
        if not session.local or "desktop.input" not in session.permissions:
            return
        with self._guard:
            pending = tuple(self._pending.items())
        for identity, outcome in pending:
            if outcome.admission is not None:
                command = outcome.admission.command
                if (
                    command["client_id"] == session.client_id
                    and command["authorization_version"] == session.authorization_version
                    and command["request_id"] == request_id
                ):
                    self._flush(identity)

    def start(self, session, params, request_id):
        from deskweave.engine.input_task import InputTask

        self.settle_admission(session, request_id)
        payload = request_hash(SUBMIT, params)
        with self.workspace.transaction() as db:
            replay = self.store.replay(db, session, request_id, SUBMIT, payload)
            if replay is not None:
                return replay
        if (
            params["operation"]["action"] == "input.trajectory"
            and "asset.read" not in session.permissions
        ):
            raise DeskWeaveError("ACCESS_DENIED", "轨迹输入需要读取资产的权限。")
        targets = self.engine.targets
        token = params["targetToken"]
        for identity in (request_id, params["intentId"]):
            if (
                "\x00" in identity
                or session.id in identity
                or targets.contains_token(session, (token,), identity)
            ):
                raise DeskWeaveError("INVALID_ARGUMENT", "输入意图或请求标识无效。")
        authorize_target = targets.authorizer(session)
        target, topology = authorize_target.pin_input(targets.reference(token))
        require_topology_capability(session, topology)

        def submit(deadline, current):
            with self.serving():
                current()
                # Check the connection at the boundaries. Decoding a trajectory
                # performs many local checkpoints per event, not IPC.
                with self.workspace.budget(deadline, self.engine.monotonic):
                    action = prepare(
                        self.workspace,
                        params,
                        checkpoint=self.workspace.check_deadline,
                        display_topology=topology,
                    )
                current()
                if topology is not None:
                    self._check_display(topology, deadline, current)
                task = InputTask(self, session, authorize_target, target, action)
                return self._admit(task, deadline, current, request_id, params["intentId"], payload)

        return InputRequest(submit)

    def _check_display(self, topology, deadline, current):
        # This is a preflight only. The Agent checks the original picker's input
        # grant on lease acquisition and its current mapping on dispatch.
        try:
            capabilities = self.engine._query_desktop_capabilities(deadline, current)
        except (DeskWeaveError, OSError, ExceptionGroup) as error:
            current()
            if isinstance(error, DeskWeaveError) and error.code != "TRANSPORT_CLOSED":
                raise DeskWeaveError(
                    error.code, "桌面 Agent 未能确认点击能力。", retry=error.retry
                ) from error
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 连接不可用。") from error
        current()
        if capabilities is None:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 连接不可用。")
        coverage = capabilities["topologyCoverage"]
        if (
            capabilities["features"]["input.pointerAbsolute"]["state"] != "available"
            or coverage == "unknown"
            or (topology["coverage"] == "all" and coverage != "all")
        ):
            raise DeskWeaveError("RESOURCE_DENIED", "当前桌面不支持所选范围的绝对位置输入。")
        if capabilities["topologyVersion"] != topology["version"]:
            raise DeskWeaveError("DISPLAY_TOPOLOGY_CHANGED", "显示拓扑已变化，请重新选择。")

    def _admit(self, task, deadline, current, request_id, intent, payload):
        engine, session = self.engine, task.session
        task.deadline = deadline
        task.bind(current)
        tx = None
        claimed = False
        try:
            with (
                engine._mutex,
                self.workspace.budget(deadline, engine.monotonic, authorize=current),
            ):
                current()
                if engine._draining:
                    raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
                with self.store.write() as tx:
                    replay = self.store.replay(tx.db, session, request_id, SUBMIT, payload)
                    if replay is not None:
                        return replay
                    task.remaining()
                    asset = task.prepared.asset
                    row = tx.create(
                        session,
                        request_id,
                        payload,
                        intent_id=intent,
                        action=task.prepared.operation["action"],
                        asset_version=asset["assetVersion"] if asset else None,
                        asset_hash=asset["sha256"] if asset else None,
                        agent_epoch=task.epoch,
                    )
                task.identity = row["id"]
                task.run = row["run_id"]
                task.segment = row["segment_id"]
                with self._guard:
                    if self._active is None:
                        self._active = task
                        self.busy.set()
                        claimed = True
            if not claimed:
                raise DeskWeaveError("DESKTOP_BUSY", "桌面正在处理另一项输入。")
            current()
            task.acquire(current)
            worker = threading.Thread(target=task.run_input, name="deskweave-input", daemon=True)
            worker.start()
            return input_records.accepted(task.identity)
        except BaseException as error:
            admission = tx if tx is not None and tx.unknown else None
            if admission is not None:
                task.identity = admission.operation["id"]
            if task.identity is not None:
                try:
                    task.finish(error, admission=admission)
                finally:
                    self.forget(task)
                if isinstance(error, Exception):
                    # Acceptance is durable at the leased checkpoint, even if
                    # starting the worker subsequently fails. Replay that same
                    # receipt or the original refusal, never a new decision.
                    with self.workspace.transaction() as db:
                        original = self.store.replay(db, session, request_id, SUBMIT, payload)
                    if original is not None:
                        return original
            raise

    def _settle(self, identity, session):
        row = self.store.get(identity, session)
        if self._flush(identity) is not None:
            row = self.store.get(identity, session)
        return row

    def get(self, session, params, request_id):
        from deskweave.transport.native._common import Budget

        identity = params["operationId"]
        if not _route(self.workspace, session, identity):
            return self.engine.backups.get(session, params, request_id)
        row = self._settle(identity, session)
        if row["state"] != "uncertain" or self.engine._desktop_agent is None:
            return self.store.snapshot(row)

        def check(deadline, current):
            self.workspace.require_independent()
            current()
            remaining = deadline - self.engine.monotonic()
            if remaining <= 0:
                raise DeskWeaveError("DEADLINE_EXCEEDED", "查询输入作业超时。")
            with self.serving():
                self.recovery.reconcile(
                    (identity,), self.engine._desktop_agent, Budget(remaining, checkpoint=current)
                )
            with self.workspace.budget(deadline, self.engine.monotonic, authorize=current):
                return self.store.snapshot(self.store.get(identity, session))

        return InputRequest(check)

    def cancel(self, session, params, request_id):
        identity = params["operationId"]
        if not _route(self.workspace, session, identity):
            return self.engine.backups.cancel(session, params, request_id)
        if "\x00" in request_id or session.id in request_id:
            raise DeskWeaveError("INVALID_ARGUMENT", "取消请求标识无效。")
        self._settle(identity, session)
        payload = request_hash(CANCEL, params)
        with self._guard:
            task = self._active
            if task is not None and task.identity != identity:
                task = None
        tx = None
        with task.fence if task is not None else nullcontext():
            try:
                with self.store.write() as tx:
                    replay = self.store.replay(tx.db, session, request_id, CANCEL, payload)
                    if replay is not None:
                        return replay
                    row = self.store.read(tx.db, identity, session)
                    if row["state"] in {"queued", "running"}:
                        row = tx.move(row, "cancelling")
                    value = self.store.snapshot(row)
                    tx.receipt(row, request_id, CANCEL, payload, value)
            except BaseException:
                if task is not None and tx is not None and tx.unknown:
                    task.cancel.set()
                raise
            if task is not None and row["state"] == "cancelling":
                task.cancel.set()
            return value

    def status(self, session, row):
        if row["method"] == SUBMIT or (
            row["method"] == CANCEL and _method(self.workspace, row["subject_id"]) == SUBMIT
        ):
            self._settle(row["subject_id"], session)
            return self.store.status(session, row)
        return self.engine.backups.status(session, row)
