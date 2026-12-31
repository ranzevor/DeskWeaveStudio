from __future__ import annotations

import copy
import errno
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version

import rfc8785

from deskweave.adapters.assets import Assets
from deskweave.adapters.content import MAX_CONTENT, Content, ContentStore
from deskweave.adapters.dependencies import Dependencies
from deskweave.adapters.execution import ExecutionStore
from deskweave.adapters.receipts import find_receipt, replay_receipt, write_receipt
from deskweave.adapters.run_commands import (
    CONTROL_METHODS,
    PLAN_METHODS,
    RunCommand,
    read_control_result,
    read_plan_result,
)
from deskweave.adapters.runtime_settings import read_settings_state
from deskweave.adapters.workspace import Workspace, utc_time
from deskweave.contracts import method_schema, schema_contents, validate
from deskweave.domain.platform import current_platform_tag, topology_errors
from deskweave.domain.values import evaluate
from deskweave.domain.workflow import validate_workflow
from deskweave.engine import asset_deletion, asset_references, emergency_stop, settings_service
from deskweave.engine.actions import ActionPorts, LogicActions
from deskweave.engine.input_jobs import InputJobs, InputRequest
from deskweave.engine.inspection import Inspection
from deskweave.engine.pagination import Pages
from deskweave.engine.run_api import ResumePreparation, RunAPI
from deskweave.engine.run_emergency import DesktopAdmission, check_summary
from deskweave.engine.run_events import RunEvents
from deskweave.engine.run_manager import RunManager
from deskweave.engine.run_planning import DEFAULT_LIMITS, RunAccess
from deskweave.engine.run_queries import RunQueries
from deskweave.engine.run_targets import (
    Selection,
    SelectionDelivery,
    TargetBindings,
    require_topology_capability,
)
from deskweave.engine.run_text import TextInputs
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, digest, dumps, loads


def _workflow_save_storage_message(error: OSError | sqlite3.Error) -> str | None:
    system_code = error.errno if isinstance(error, OSError) else None
    database_code = (getattr(error, "sqlite_errorcode", 0) or 0) & 0xFF
    if (
        system_code in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
        or database_code == sqlite3.SQLITE_FULL
    ):
        return "工作空间存储空间不足，请检查可用空间和配额，再查询原保存请求。"
    if system_code in (errno.EACCES, errno.EPERM) or database_code in (
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_READONLY,
    ):
        return "工作空间存储访问受限，请检查文件和目录权限，再查询原保存请求。"
    if database_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return "工作空间数据库暂时被占用，请稍后查询原保存请求。"
    return None


@contextmanager
def _workflow_save_storage_errors(workspace: Workspace):
    try:
        yield
    except (OSError, sqlite3.Error) as error:
        message = _workflow_save_storage_message(error)
        if message is None:
            raise
        if isinstance(error, sqlite3.Error):
            # Retain the outer budget's authorization and deadline check before translation.
            workspace.check_deadline()
        raise DeskWeaveError("STORAGE_UNAVAILABLE", message, retry="afterQuery") from error


def _engine_version() -> str:
    try:
        return package_version("deskweave")
    except PackageNotFoundError:
        return "0.1.0"


@dataclass(frozen=True, slots=True)
class _PendingCapabilities:
    base: dict


@dataclass(frozen=True)
class Session:
    id: str
    client_id: str
    permissions: frozenset[str]
    workflow_ids: frozenset[str] | None
    local: bool
    authorization_version: int = 1
    capabilities: frozenset[str] = frozenset()
    revalidate: Callable = field(default=lambda: None, repr=False, compare=False)
    _is_revoked: Callable = field(default=lambda: False, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class _StatusCancellation:
    engine: Engine
    session: Session
    agent: object
    epoch: str
    agent_session: str

    def is_set(self):
        # The transport polls this inside its locks. Do not invoke authorization callbacks here.
        return (
            self.engine._desktop_stopping.is_set()
            or self.engine._sessions.get(self.session.id) is not self.session
            or self.engine._desktop_agent is not self.agent
            or (self.agent.epoch, self.agent.session) != (self.epoch, self.agent_session)
            or self.agent.workspace_id != self.engine.workspace.id
        )


@dataclass(frozen=True)
class Method:
    handler: Callable
    permissions: frozenset[str]
    defaults: dict
    local: bool = False
    params_bytes: int = MAX_FRAME
    result_bytes: int = MAX_FRAME


class Engine:
    def __init__(
        self, workspace: Workspace, *, clock=time.time, monotonic=time.monotonic, threaded=True
    ):
        self.workspace = workspace
        self.clock = clock
        self.monotonic = monotonic
        self.pages = Pages(workspace, clock)
        self.contents = ContentStore(
            clock=clock, monotonic=lambda: self.monotonic(), checkpoint=workspace.check_deadline
        )
        self._mutex = threading.RLock()
        self._settings_lock = threading.Lock()
        self._settings: settings_service.WorkspaceSettings | None = None
        with workspace.transaction() as db:
            self._initial_settings = read_settings_state(db)
        self._desktop_lock = threading.Lock()
        self._desktop_stopping = threading.Event()
        self._desktop_agent = None
        self._desktop_caps_future: Future | None = None
        self._desktop_caps_agent = None
        self._revocations = {}
        self._draining = False
        self._frame_limit = MAX_FRAME
        self._response_overhead = 256
        self.targets = TargetBindings(self)
        text = TextInputs()
        self.runs = RunManager(
            workspace,
            ports=ActionPorts(LogicActions(), text),
            clock=monotonic,
            wall_clock=clock,
            threaded=threaded,
            desktop_agent=lambda: self._desktop_agent,
            read_settings=lambda scope: self.settings.read(scope),
        )
        self.runs.runtime.text_inputs = text
        self.runs.lifecycle.recover()
        self.run_api = RunAPI(self)
        self.run_queries = RunQueries(self)
        self.inspection = Inspection(self)
        self.events = RunEvents(self)
        self._documents = set()
        self._draft_receipts = {}
        self._draft_receipt_until = (0.0, 0.0)
        self._sessions: dict[str, Session] = {}
        self._closing_sessions: dict[str, Session] = {}
        self._collections: dict[str, dict] = {}
        from deskweave.engine.backup_jobs import BackupJobs

        self.backups = BackupJobs(self)
        self.backups.recover()
        self.inputs = InputJobs(self)
        self.inputs.recover()
        self._methods: dict[str, Method] = {}
        self.register(
            "expression.preview",
            self._preview,
            {"workflow.read"},
            {"context": {}, "expectedType": "any"},
            local=True,
        )
        self.register("workflow.save", self._save, {"workflow.write"})
        self.register("workflow.read", self._read, {"workflow.read"}, {"contentMode": "auto"})
        self.register("workflow.validate", self._validate, {"workflow.read"})
        self.register(
            "workflow.revisions",
            self._revisions,
            {"workflow.read"},
            {"cursor": None, "pageSize": 50},
        )
        self.register(
            "workspace.catalog",
            self._catalog,
            set(),
            {
                "cursor": None,
                "pageSize": 50,
                "nameContains": "",
                "states": [],
                "order": "updatedDesc",
            },
        )
        self.register(
            "query.read",
            self._query,
            set(),
            {"filter": {}, "order": "asc", "cursor": None, "pageSize": 50, "includeTotal": False},
        )
        self.register("query.close", self._close_query, set())
        self.register("request.status", self._request_status, set())
        self.register("workspace.backup", self.backups.start, {"workspace.manage"}, local=True)
        self.register("input.submit", self.inputs.start, {"desktop.input"}, local=True)
        self.register("operation.get", self.inputs.get, set(), local=True)
        self.register("operation.cancel", self.inputs.cancel, set(), local=True)
        self.register("content.begin", self._content_begin, set())
        self.register("content.write", self._content_write, set())
        self.register("content.seal", self._content_seal, set())
        self.register("content.discard", self._content_discard, set())
        self.register("resource.read", self._resource_read, set())
        self.register("asset.read", self._asset_read, {"asset.read"})
        self.register(
            "asset.references",
            self._asset_references,
            {"asset.read"},
            {"cursor": None, "pageSize": 50},
        )
        self.register("asset.delete", self._asset_delete, {"asset.read", "asset.write"})
        self.register("target.select", self.targets.select, set(), local=True)
        self.register("run.prepare", self.run_api.prepare, {"run.execute"})
        self.register("run.start", self.run_api.start, {"run.execute"})
        self.register(
            "run.resume.prepare", self.run_api.prepare_resume, {"run.control"}, local=True
        )
        self.register(
            "run.resume.discard", self.run_api.discard_resume, {"run.control"}, local=True
        )
        for method in ("run.pause", "run.resume", "run.stop"):
            self.register(method, self.run_api.control, {"run.control"})
        self.register(
            "run.snapshot",
            lambda session, params, _id: self.run_queries.snapshot(session, params["runId"]),
            {"run.read"},
        )
        self.register(
            "debug.variables.read",
            lambda session, params, _id: self.inspection.read(session, params),
            {"run.read"},
            {"cursor": None, "pageSize": 50},
        )
        self.register("event.subscribe", self.events.subscribe, {"run.read"})
        self.register("event.read", self.events.read_public, {"run.read"})
        self.register("event.unsubscribe", self.events.unsubscribe, set())
        self.register("system.capabilities", self._system_capabilities, set())
        self.register("settings.read", self._read_settings, {"settings.read"}, local=True)
        self.register("settings.update", self._update_settings, {"settings.write"}, local=True)
        self.register("desktop.topology", self._desktop_request, set(), local=True)
        self.register("emergency.status", self._desktop_request, {"desktop.stop"})
        self.register("emergency.stop", self._desktop_request, {"desktop.stop"})

    @property
    def methods(self) -> tuple[str, ...]:
        return tuple(sorted(self._methods))

    def register(
        self,
        name: str,
        handler: Callable,
        permissions: set[str],
        defaults: dict | None = None,
        *,
        local: bool = False,
    ) -> None:
        if name in self._methods:
            raise ValueError("服务方法重复：" + name)
        from deskweave.contracts import contract_registry

        schemas, _ = contract_registry()
        if name not in schemas["urn:deskweave:service:1"]["$defs"]:
            raise ValueError("服务方法不在公共契约中：" + name)
        self._methods[name] = Method(
            handler,
            frozenset(permissions),
            defaults or {},
            local,
            schema_contents(method_schema(name, "params")).get("x-maxUtf8Bytes", MAX_FRAME),
            schema_contents(method_schema(name, "result")).get("x-maxUtf8Bytes", MAX_FRAME),
        )

    def open_session(
        self,
        client_id: str,
        permissions: set[str],
        *,
        local: bool = False,
        workflow_ids: set[str] | None = None,
        capabilities: set[str] | None = None,
        authorization_version: int = 1,
        revalidate: Callable | None = None,
    ) -> Session:
        with self._mutex:
            if self.workspace.closed or self._draining:
                raise DeskWeaveError("WORKSPACE_CLOSED", "工作空间已关闭。")
            if not client_id or len(client_id) > 128:
                raise ValueError("客户端身份长度应为 1～128。")
            if (
                type(authorization_version) is not int
                or not 1 <= authorization_version <= 9007199254740991
            ):
                raise ValueError("授权版本无效。")
            revoked = (
                self._revocations.setdefault(client_id, threading.Event())
                if revalidate is None
                else threading.Event()
            )

            def current():
                if revoked.is_set():
                    raise DeskWeaveError("ACCESS_DENIED", "客户端授权已撤销。")
                if revalidate is not None:
                    revalidate()

            current()
            session = Session(
                secrets.token_urlsafe(24),
                client_id,
                frozenset(permissions),
                None if workflow_ids is None else frozenset(workflow_ids),
                local,
                authorization_version=authorization_version,
                capabilities=frozenset(capabilities or ()),
                revalidate=current,
                _is_revoked=revoked.is_set,
            )
            self._sessions[session.id] = session
            return session

    def run_access(self, session):
        targets = self.targets.authorizer(session)
        return RunAccess(
            session.client_id,
            session.client_id,
            session.authorization_version,
            session.permissions,
            session.workflow_ids,
            revalidate=session.revalidate,
            authorize_target=targets,
            target_remaining=targets.remaining,
            reference_target=self.targets.reference,
        )

    def result_limit(self, method):
        return min(self._methods[method].result_bytes, self._frame_limit - self._response_overhead)

    def _refresh_draft_receipt_work(self):
        for doc, task in tuple(self._draft_receipts.items()):
            if not task.active():
                task.cancel("deadlineStopped")
                del self._draft_receipts[doc]
        active = tuple(self._draft_receipts.values())
        self._draft_receipt_until = (
            max((task.wall_started + task.budget for task in active), default=0.0),
            max((task.started + task.budget for task in active), default=0.0),
        )

    def _cancel_draft_receipts(self, reason, *, session_id=None):
        for doc, task in tuple(self._draft_receipts.items()):
            if session_id is None or doc.session.id == session_id:
                task.cancel(reason)
                del self._draft_receipts[doc]
        self._refresh_draft_receipt_work()

    @property
    def has_work(self):
        real_end, engine_end = self._draft_receipt_until
        return (
            self.runs.busy.is_set()
            or self.inputs.busy.is_set()
            or self.backups.busy.is_set()
            or (real_end > 0 and time.monotonic() < real_end and self.monotonic() < engine_end)
        )

    def begin_idle_shutdown(self):
        with self._mutex:
            self._refresh_draft_receipt_work()
            if self.has_work:
                return False
            self._draining = True
            self._cancel_draft_receipts("engineClosing")
            self._desktop_stopping.set()
            return True

    def open_document(
        self, session, workflow_id, *, editor_id=None, read_only=False, revalidate=None
    ):
        """Register one local Host window without exposing draft methods to generic clients."""
        from deskweave.engine.drafts import open_document

        return open_document(
            self,
            session,
            workflow_id,
            editor_id=editor_id,
            read_only=read_only,
            revalidate=revalidate,
        )

    def grant_backup_output(
        self,
        session: Session,
        destination,
        *,
        lifetime=300,
        timeout=30,
        cancel=None,
        authorize=None,
        expected_parent=None,
        revalidate=None,
        not_after=None,
    ) -> str:
        """Register a local selection for one backup in this session."""
        return self.backups.grant(
            session,
            destination,
            lifetime=lifetime,
            timeout=timeout,
            cancel=cancel,
            authorize=authorize,
            expected_parent=expected_parent,
            revalidate=revalidate,
            not_after=not_after,
        )

    def verify_backup_output(
        self,
        session: Session,
        operation_id,
        destination,
        *,
        timeout=30,
        cancel=None,
        authorize=None,
        expected_parent=None,
    ) -> dict:
        """Reconcile an interrupted manifest publication using the original output."""
        return self.backups.verify(
            session,
            operation_id,
            destination,
            timeout=timeout,
            cancel=cancel,
            authorize=authorize,
            expected_parent=expected_parent,
        )

    def start_desktop_agent(
        self,
        local,
        installation,
        authority,
        *,
        timeout=10,
        cancel=None,
        idle_grace=2.0,
        wayland_backend=None,
    ):
        from deskweave.agent import start_agent

        return start_agent(
            self,
            local,
            installation,
            authority,
            timeout=timeout,
            cancel=cancel,
            idle_grace=idle_grace,
            wayland_backend=wayland_backend,
        )

    def confirm_run_resume(self, session: Session, plan: dict, confirm, *, timeout=10, cancel=None):
        """Embedded host entry. The confirmation callback is never provided over business IPC."""

        def authorize():
            if (
                type(session) is not Session
                or self._sessions.get(session.id) is not session
                or session.local is not True
                or "run.control" not in session.permissions
                or self._draining
            ):
                raise DeskWeaveError("ACCESS_DENIED", "继续确认需要有效的本地宿主控制会话。")
            session.revalidate()

        authorize()
        if type(plan) is not dict or type(plan.get("runId")) is not str:
            raise DeskWeaveError("INVALID_ARGUMENT", "请提供本次准备的继续计划。")
        self.runs.runtime.store.check_access(plan["runId"], self.run_access(session), "run.control")
        return self.runs.control.plans.confirm(
            session, plan, confirm, authorize, timeout=timeout, cancel=cancel
        )

    def bind_macos_emergency_window(self, session: Session, *, timeout=10, cancel=None):
        """Bind the trusted host's current AppKit key window on its main thread."""
        from deskweave.engine._macos_emergency import bind_macos_emergency_window

        return bind_macos_emergency_window(self, session, timeout=timeout, cancel=cancel)

    def bind_windows_emergency_window(self, session: Session, hwnd: int):
        """Bind a trusted host session to its native window on the owning UI thread."""
        from deskweave.engine.emergency import bind_windows_emergency_window

        return bind_windows_emergency_window(self, session, hwnd)

    def bind_x11_emergency_window(
        self, session: Session, xid: int, *, pointer_device: str, timeout=10, cancel=None
    ):
        """Bind the host's foreground X11 window and explicitly selected local mouse."""
        if sys.platform != "linux":
            raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "此确认窗口需要 Linux X11 桌面。")
        from deskweave.engine._x11_emergency import bind_x11_emergency_window

        return bind_x11_emergency_window(
            self, session, xid, pointer_device=pointer_device, timeout=timeout, cancel=cancel
        )

    def bind_kde_emergency_window(self, session: Session, *, timeout=10, cancel=None):
        """Bind this host's currently focused native Wayland window through KWin."""
        from deskweave.engine.emergency import bind_kde_emergency_window

        return bind_kde_emergency_window(self, session, timeout=timeout, cancel=cancel)

    def close(self) -> None:
        self.inputs.check_shutdown()
        self.backups.check_shutdown()
        with self._mutex:
            self.runs.begin_close()
            self._draining = True
            self._cancel_draft_receipts("engineClosing")
            self._desktop_stopping.set()
            self.backups.closing.set()
            self.inputs.stop_all()
        failures = []
        # Keep the original Agent available until single-input leases are released.
        try:
            self.inputs.close()
        except BaseException as error:
            failures.append(error)
        with self._desktop_lock:
            self._desktop_caps_future = None
            self._desktop_caps_agent = None
            if self._desktop_agent is not None:
                try:
                    self._desktop_agent.close()
                except BaseException as error:
                    failures.append(error)
                else:
                    self._desktop_agent = None
        try:
            self.runs.close()
        except BaseException as error:
            failures.append(error)
        # A backup may be blocked in filesystem I/O. Stop input first and
        # keep the database available for both kinds of terminal receipts.
        try:
            self.backups.close()
        except BaseException as error:
            failures.append(error)
        with self._mutex:
            for owner in tuple(self._sessions):
                try:
                    self.close_session(owner)
                except BaseException as error:
                    failures.append(error)
            self._collections.clear()
            self.run_api.plans.clear()
            self.targets.clear()
            self.run_queries.collections.clear()
            try:
                self.contents.close()
                self._closing_sessions.clear()
            except BaseException as error:
                failures.append(error)
            finally:
                self.workspace.close()
        self._raise_cleanup(failures)

    def client_exited(self, client_id):
        self.inputs.stop_client(client_id)
        self.backups.stop_client(client_id)
        self.runs.client_exited(client_id)

    def revoke_client(self, client_id: str) -> None:
        with self._mutex:
            revoked = self._revocations.pop(client_id, None)
            if revoked is not None:
                revoked.set()
            self.inputs.stop_client(client_id)
            self.backups.stop_client(client_id)
            self.targets.revoke(client_id)
            self.runs.revoke_client(client_id)
            failures = []
            for session in tuple({**self._sessions, **self._closing_sessions}.values()):
                if session.client_id == client_id:
                    try:
                        self._cancel_draft_receipts("authorizationRevoked", session_id=session.id)
                        self.close_session(session.id)
                    except BaseException as error:
                        failures.append(error)
            self._raise_cleanup(failures)

    @staticmethod
    def _raise_cleanup(failures) -> None:
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("会话资源关闭失败。", failures)

    def close_session(self, session_id: str) -> None:
        with self._mutex:
            session = self._sessions.pop(session_id, None)
            self._cancel_draft_receipts("sessionClosed", session_id=session_id)
            for document in tuple(self._documents):
                if document.session.id == session_id:
                    document.close()
            if session is not None:
                self._closing_sessions[session.id] = session
            failures = []
            releases = [
                self.backups.release,
                self.inspection.release,
                self.run_api.release,
                self.run_queries.release,
                self.events.release,
                self.contents.release,
            ]
            if not self.workspace.closed:
                releases.append(self.pages.release)
            for release in releases:
                try:
                    release(session_id)
                except BaseException as error:
                    failures.append(error)
            self._collections = {
                key: value
                for key, value in self._collections.items()
                if value["owner"] != session_id
            }
            self._raise_cleanup(failures)
            self._closing_sessions.pop(session_id, None)

    def dispatch(
        self,
        session_id: str,
        request: dict,
        *,
        authorize: Callable[[], None] | None = None,
        max_frame_bytes: int = MAX_FRAME,
    ) -> dict:
        if type(max_frame_bytes) is not int or not 1024 <= max_frame_bytes <= MAX_FRAME:
            raise ValueError("连接帧上限无效。")
        reply_id = request.get("id", "invalid") if type(request) is dict else "invalid"
        if type(reply_id) is not str or not 1 <= len(reply_id) <= 128:
            reply_id = "invalid"
        try:
            reply_id.encode("utf-8")
        except UnicodeEncodeError:
            reply_id = "invalid"
        header = {"protocolVersion": "1.0", "kind": "response", "replyTo": reply_id}
        started = self.monotonic()
        try:
            checkpoint = authorize or (lambda: None)
            checkpoint()
            dumps(request, max_bytes=max_frame_bytes, checkpoint=checkpoint)
            validate(
                "urn:deskweave:message:1#/$defs/requestEnvelope", request, checkpoint=checkpoint
            )
            deadline = started + request["deadlineMs"] / 1000
            name = request["method"]
            if name == "expression.preview":
                deadline = min(deadline, started + 1)
            is_query = name in {
                "query.read",
                "workspace.catalog",
                "workflow.revisions",
                "asset.references",
                "run.snapshot",
                "event.subscribe",
                "event.read",
                "debug.variables.read",
            }
            if is_query:
                deadline = min(
                    deadline, started + (5 if request["params"].get("includeTotal") else 2)
                )

            def current():
                checkpoint()
                if self._sessions.get(session_id) is not session:
                    raise DeskWeaveError("ACCESS_DENIED", "客户端会话已关闭。")
                session.revalidate()

            # Desktop reads and emergency control make their own bounded calls
            # without holding the Engine lock or a workspace transaction.
            desktop_request = name in {"desktop.topology", "emergency.status", "emergency.stop"}
            if name in {
                "target.select",
                "asset.delete",
                "emergency.stop",
                "input.submit",
                "settings.update",
                "desktop.topology",
            }:
                self.workspace.require_independent()
            with nullcontext() if desktop_request else self._mutex:
                session = self._sessions.get(session_id)
                if session is None or request["session"] != session_id:
                    raise DeskWeaveError("ACCESS_DENIED", "客户端会话无效。")
                current()
                if request["workspace"] != self.workspace.id:
                    raise DeskWeaveError("ACCESS_DENIED", "请求不属于当前工作空间。")
                method = self._methods.get(name)
                if method is None:
                    raise DeskWeaveError("METHOD_UNAVAILABLE", "此服务方法尚未实现。")
                if (
                    not method.permissions <= session.permissions
                    or method.local
                    and not session.local
                ):
                    raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有此操作权限。")
                if self._draining and name in {
                    "run.start",
                    "run.prepare",
                    "workspace.backup",
                    "input.submit",
                    "settings.update",
                }:
                    raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
                if desktop_request:
                    return method.handler(
                        session,
                        name,
                        request["params"],
                        deadline,
                        current,
                        header,
                        method,
                        max_frame_bytes,
                    )
                self._frame_limit = max_frame_bytes
                empty = rfc8785.dumps({**header, "ok": True, "result": {}})
                self._response_overhead = len(empty) - 2
                scope = (
                    self.workspace.transaction(
                        deadline=deadline, clock=self.monotonic, authorize=current
                    )
                    if is_query
                    else self.workspace.budget(deadline, self.monotonic, authorize=current)
                )
                with scope:
                    dumps(
                        request["params"],
                        max_bytes=method.params_bytes,
                        checkpoint=self.workspace.check_deadline,
                    )
                    validate(
                        method_schema(name, "params"),
                        request["params"],
                        checkpoint=self.workspace.check_deadline,
                    )
                    params = copy.deepcopy(method.defaults)
                    params.update(copy.deepcopy(request["params"]))
                    if "workflowId" in params:
                        self._authorize_workflow(session, params["workflowId"])
                    if name in {"run.pause", "run.resume", "run.stop"}:
                        result = self.run_api.control(
                            session, name, params, request["id"], deadline, current
                        )
                    else:
                        result = method.handler(session, params, request["id"])
                    if not isinstance(
                        result,
                        (
                            Future,
                            _PendingCapabilities,
                            DesktopAdmission,
                            InputRequest,
                            ResumePreparation,
                            Selection,
                        ),
                    ):
                        value = result.value if isinstance(result, SelectionDelivery) else result
                        response = self._response(header, name, method, value, max_frame_bytes)
            if isinstance(result, SelectionDelivery):
                self.targets.check_delivery(session, result.binding, deadline, current)
                return response
            if isinstance(result, InputRequest):
                value = result.execute(deadline, current)
                with (
                    self._mutex,
                    self.workspace.budget(deadline, self.monotonic, authorize=current),
                ):
                    return self._response(header, name, method, value, max_frame_bytes)
            if isinstance(result, Selection):
                return self.targets.exchange(
                    result,
                    session,
                    deadline,
                    current,
                    lambda value, check: self._response(
                        header, name, method, value, max_frame_bytes, checkpoint=check
                    ),
                )
            if isinstance(result, DesktopAdmission):

                def admission_remaining():
                    current()
                    if self._sessions.get(session_id) is not session:
                        raise DeskWeaveError("ACCESS_DENIED", "客户端会话已关闭。")
                    if self._draining or self.workspace.closed:
                        raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
                    left = deadline - self.monotonic()
                    if left <= 0:
                        raise DeskWeaveError("DEADLINE_EXCEEDED", "运行准备已超时。")
                    return left

                left = admission_remaining()
                try:
                    ticket = self.runs.emergency.capture(timeout=left)
                except (DeskWeaveError, OSError, ExceptionGroup) as error:
                    # A failed Agent call can race revocation or expiry just like a valid reply.
                    admission_remaining()
                    if not isinstance(error, DeskWeaveError) or error.code == "TRANSPORT_CLOSED":
                        raise DeskWeaveError(
                            "SESSION_UNAVAILABLE", "桌面 Agent 连接不可用。"
                        ) from error
                    raise
                admission_remaining()
                with (
                    self._mutex,
                    self.workspace.budget(deadline, self.monotonic, authorize=current),
                ):
                    if self._draining:
                        raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
                    self._frame_limit = max_frame_bytes
                    self._response_overhead = len(empty) - 2
                    result = result.finish(ticket)
                    response = self._response(header, name, method, result, max_frame_bytes)
            elif isinstance(result, ResumePreparation):
                from deskweave.transport.native._common import Budget

                budget = Budget(max(1e-9, deadline - self.monotonic()), self._desktop_stopping)

                def live():
                    budget.check_time()
                    current()
                    if self.monotonic() >= deadline:
                        raise DeskWeaveError("DEADLINE_EXCEEDED", "继续计划准备已超时。")

                plans = self.runs.control.plans
                proposed = plans.propose(result.owner, result.point, budget, live)
                with (
                    self._mutex,
                    self.workspace.budget(deadline, self.monotonic, authorize=current),
                    plans.report_expiry(budget),
                ):
                    response = plans.prepare(
                        proposed,
                        result.receipt,
                        budget,
                        live,
                        # Validate the caller and deadline during encoding.
                        # The plan checks the live Agent at both boundaries.
                        lambda value: self._response(
                            header, name, method, value, max_frame_bytes, checkpoint=live
                        ),
                    )
            elif isinstance(result, _PendingCapabilities):
                payload = result.base
                desktop_report = None
                if "platform-capabilities-v1" in session.capabilities:
                    desktop_report = self._query_desktop_capabilities(
                        deadline, current, include_agent=True
                    )
                self._drop_unavailable_inputs(session, payload)
                if desktop_report is not None:
                    reported_agent, desktop = desktop_report
                    versions = dict(payload["componentVersions"])
                    if 1 <= len(desktop["backendVersion"]) <= 64:
                        versions["agent"] = desktop["backendVersion"]
                    payload = {
                        **payload,
                        "componentVersions": versions,
                        "desktop": desktop,
                    }
                with (
                    self._mutex,
                    self.workspace.budget(deadline, self.monotonic, authorize=current),
                ):
                    response = self._response(header, name, method, payload, max_frame_bytes)
                    if self._drop_unavailable_inputs(session, payload):
                        response = self._response(header, name, method, payload, max_frame_bytes)
                if desktop_report is not None and self._desktop_agent is not reported_agent:
                    raise DeskWeaveError("SESSION_UNAVAILABLE", "查询期间桌面 Agent 连接已变化。")
            elif isinstance(result, Future):
                try:
                    result = result.result(timeout=max(0, deadline - self.monotonic()))
                except FutureTimeout:
                    raise DeskWeaveError(
                        "DEADLINE_EXCEEDED", "运行控制请求已超时。", retry="afterQuery"
                    ) from None
                with (
                    self._mutex,
                    self.workspace.budget(deadline, self.monotonic, authorize=current),
                ):
                    response = self._response(
                        header, name, method, RunCommand.result(result), max_frame_bytes
                    )
            return response
        except DeskWeaveError as error:
            response = {**header, "ok": False, "error": error.as_dict()}
        except (OSError, sqlite3.Error):
            response = {
                **header,
                "ok": False,
                "error": DeskWeaveError(
                    "STORAGE_UNAVAILABLE",
                    "工作空间存储不可用，请检查目录访问和剩余空间。",
                    retry="afterQuery",
                ).as_dict(),
            }
        try:
            dumps(response, max_bytes=max_frame_bytes)
        except DeskWeaveError as error:
            response = {**header, "ok": False, "error": error.as_dict()}
        return response

    def _response(self, header, name, method, result, max_frame_bytes, *, checkpoint=None):
        checkpoint = checkpoint or self.workspace.check_deadline
        checkpoint()
        try:
            validate(method_schema(name, "result"), result, checkpoint=checkpoint)
        except DeskWeaveError as error:
            if error.code != "INVALID_ARGUMENT":
                raise
            raise DeskWeaveError("INTERNAL_ERROR", "服务结果不符合接口要求。") from error
        dumps(result, max_bytes=method.result_bytes, checkpoint=checkpoint)
        response = {**header, "ok": True, "result": result}
        dumps(response, max_bytes=max_frame_bytes, checkpoint=checkpoint)
        return response

    @staticmethod
    def _authorize_workflow(session: Session, workflow_id: str) -> None:
        if session.workflow_ids is not None and workflow_id not in session.workflow_ids:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有此流程的访问权限。")

    def _preview(self, _session, params, _request_id):
        return {
            "value": evaluate(
                params["value"],
                params["context"],
                params["expectedType"],
                checkpoint=self.workspace.check_deadline,
            )
        }

    def _save(self, session, params, request_id):
        request_params = None
        if "modelRef" in params:
            self._require_content(session)
            with _workflow_save_storage_errors(self.workspace):
                receipt = self.workspace.save_receipt(session.client_id, request_id, params)
            if receipt is not None:
                return receipt
            item = self.contents.resource(session.id, params["modelRef"]["resourceId"])
            self._authorize_content(session, item)
            model = self.contents.resolve(item, params["modelRef"], "workflowModel")
            request_params = params
            params = {key: value for key, value in params.items() if key != "modelRef"} | model
        if params["workflowId"] != params["definition"]["id"]:
            raise DeskWeaveError("INVALID_ARGUMENT", "流程定义与保存目标不一致。")
        diagnostics = validate_workflow(
            params["definition"], checkpoint=self.workspace.check_deadline
        )
        if diagnostics:
            raise DeskWeaveError("INVALID_WORKFLOW", "流程存在结构或连接错误，请先校验流程。")
        with _workflow_save_storage_errors(self.workspace):
            return self.workspace.save(
                session.client_id,
                request_id,
                params,
                request_params=request_params,
                authorize_workflow=lambda identity: self._authorize_dependency_workflow(
                    session, identity
                ),
                authorize_asset=lambda: self._authorize_asset(session),
            )

    def _read(self, session, params, _request_id):
        mode = params["contentMode"]
        if mode == "resource":
            self._require_content(session)
        result = self.workspace.read(
            params["workflowId"], params["revision"], describe_missing=True
        )
        Dependencies(
            self.workspace,
            lambda identity: self._authorize_dependency_workflow(session, identity),
            lambda: self._authorize_asset(session),
        ).bind(result["definition"], result["dependencies"])
        if mode == "inline" or "contentRefsV1" not in session.capabilities:
            return result
        model = {key: result[key] for key in ("definition", "dependencies")}
        data = dumps(model, max_bytes=MAX_CONTENT, checkpoint=self.workspace.check_deadline)
        if mode == "auto" and len(data) <= 262144:
            return result
        resource = self.contents.export(session.id, params["workflowId"], data)
        return {key: result[key] for key in ("workflowId", "revision", "definitionHash")} | {
            "modelResource": resource
        }

    def _authorize_dependency_workflow(self, session, identity):
        if "workflow.read" not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有子流程读取权限。")
        self._authorize_workflow(session, identity)

    @staticmethod
    def _authorize_asset(session):
        if "asset.read" not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有资产读取权限。")

    def _asset_references(self, session, params, _request_id):
        return asset_references.read(self, session, params)

    def _asset_live_uses(self, db, session, asset_id, asset_version):
        for reader in tuple(self.workspace.asset_readers):
            for item in reader.asset_handles():
                self.workspace.check_deadline()
                if asset_version is not None and asset_version != item.asset_version:
                    continue
                if db.execute(
                    "SELECT 1 FROM asset_version WHERE asset_id=? AND id=?",
                    (asset_id, item.asset_version),
                ).fetchone():
                    # Reference metadata must not contain a usable resource ID.
                    visible = item.owner == session.id and reader is self.contents
                    yield (
                        "resourceHandle",
                        digest(["resourceHandle", item.resource_id]),
                        item.asset_version,
                        "资产读取" if visible else None,
                    )

    def _asset_usage_ranges(self, db, session, asset_id, asset_version):
        return self.backups.asset_usage_ranges(db, session, asset_id, asset_version)

    def _asset_delete(self, session, params, request_id):
        return asset_deletion.delete(self, session, params, request_id)

    def _asset_read(self, session, params, _request_id):
        self._require_content(session)
        self.workspace.asset_readers.add(self.contents)
        row, data = Assets(self.workspace).read_range(
            params["assetVersion"], int(params["offset"]), int(params["length"])
        )
        return self.contents.export(
            session.id,
            None,
            data,
            permission="asset.read",
            purpose="asset",
            media_type=row["media_type"],
            asset_version=params["assetVersion"],
        )

    @staticmethod
    def _require_content(session: Session) -> None:
        if "contentRefsV1" not in session.capabilities:
            raise DeskWeaveError("CAPABILITY_REQUIRED", "此会话未协商内容引用功能。")

    @staticmethod
    def _content_permission(session: Session, purpose: str) -> str:
        permission = "workflow.write" if purpose == "workflowModel" else "asset.write"
        if permission not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有上传此类内容的权限。")
        return permission

    def _authorize_content(self, session: Session, item: Content) -> None:
        self._require_content(session)
        if item.permission not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有访问此内容的权限。")
        if item.inspection_id is not None:
            self.inspection.check(session, item.inspection_id)
        if item.workflow_id is not None:
            self._authorize_workflow(session, item.workflow_id)

    def _content_begin(self, session, params, _request_id):
        self._require_content(session)
        permission = self._content_permission(session, params["purpose"])
        return self.contents.begin(session.id, params, permission)

    def _content_write(self, session, params, _request_id):
        self._require_content(session)
        item = self.contents.upload(session.id, params["uploadId"])
        self._authorize_content(session, item)
        return self.contents.write(item, params)

    def _content_seal(self, session, params, _request_id):
        self._require_content(session)
        item = self.contents.upload(session.id, params["uploadId"])
        self._authorize_content(session, item)

        def validate_content(purpose, value):
            reference = (
                "urn:deskweave:content:1#/$defs/workflowModel"
                if purpose == "workflowModel"
                else "urn:deskweave:trajectory:1"
            )
            try:
                validate(reference, value, checkpoint=self.workspace.check_deadline)
            except DeskWeaveError as error:
                if error.code != "INVALID_ARGUMENT":
                    raise
                details = {"contentPath": error.details["fieldPath"]} if error.details else None
                raise DeskWeaveError(
                    "INVALID_CONTENT", "上传内容不符合所选格式。", details=details
                ) from error
            if purpose == "workflowModel":
                identity = value["definition"]["id"]
                self._authorize_workflow(session, identity)
                return identity
            return None

        return self.contents.seal(item, validate_content)

    def _content_discard(self, session, params, _request_id):
        self._require_content(session)
        item = self.contents.discard_target(session.id, params)
        if item is not None:
            self._authorize_content(session, item)
        self.contents.discard(session.id, params)
        return {"discarded": True}

    def _resource_read(self, session, params, _request_id):
        self._require_content(session)
        item = self.contents.resource(session.id, params["resourceId"])
        self._authorize_content(session, item)
        return self.contents.read(item, params["offset"], params["length"])

    def _validate(self, session, params, _request_id):
        definition = params.get("definition")
        workflow_id = params.get("workflowId")
        if definition is None:
            definition = self.workspace.read(workflow_id, params["revision"])["definition"]
        else:
            identity = definition.get("id")
            if type(identity) is str and 1 <= len(identity) <= 128:
                self._authorize_workflow(session, identity)
                workflow_id = identity
        diagnostics = validate_workflow(definition, checkpoint=self.workspace.check_deadline)
        version = digest(definition, checkpoint=self.workspace.check_deadline)
        self.workspace.check_deadline()
        now = self.clock()
        active = self.pages.active_collections()
        self._collections = {
            key: value for key, value in self._collections.items() if value["expires"] > now
        }
        owned = [key for key, value in self._collections.items() if value["owner"] == session.id]
        if len(owned) >= 8 or len(self._collections) >= 32:
            candidates = owned if len(owned) >= 8 else self._collections
            oldest = next((key for key in candidates if key not in active), None)
            if oldest is None:
                raise DeskWeaveError("LIMIT_EXCEEDED", "诊断集合数量已满，请关闭已有诊断集合。")
            del self._collections[oldest]
        identity = uuid.uuid4().hex
        self._collections[identity] = {
            "owner": session.id,
            "workflow": workflow_id,
            "version": version,
            "expires": now + 300,
            "items": diagnostics,
        }
        return {
            "valid": not diagnostics,
            "diagnosticCount": len(diagnostics),
            "diagnosticsQuery": {
                "collectionId": identity,
                "kind": "diagnostics",
                "itemCount": len(diagnostics),
                "expiresAt": utc_time(now + 300),
            },
        }

    def _revisions(self, session, params, _request_id):
        binding = digest({"method": "workflow.revisions", **params, "cursor": None})

        def factory(connection):
            workflow = connection.execute(
                "SELECT head_revision,sequence FROM workflow WHERE id=?", (params["workflowId"],)
            ).fetchone()
            if workflow is None:
                raise DeskWeaveError("RESOURCE_NOT_FOUND", "流程不存在。")
            return {"workflowId": params["workflowId"], "watermark": workflow["sequence"]}, {
                "headRevision": workflow["head_revision"]
            }

        def project(page):
            page.update(
                workflowId=params["workflowId"], headRevision=page.pop("extra")["headRevision"]
            )
            return page

        return self.pages.read(
            session.id,
            session.authorization_version,
            binding,
            params["pageSize"],
            factory=factory,
            reader=self.workspace.revision_rows,
            project=project,
            max_bytes=self._methods["workflow.revisions"].result_bytes,
            cursor=params["cursor"],
        )

    def _catalog(self, session, params, _request_id):
        if params["kind"] == "run":
            return self.run_queries.catalog(session, params)
        if params["kind"] not in {"workflow", "asset"}:
            raise DeskWeaveError("METHOD_UNAVAILABLE", "此对象目录服务尚未实现。")
        permission = "asset.read" if params["kind"] == "asset" else "workflow.read"
        if permission not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有此目录的读取权限。")
        params["nameContains"] = unicodedata.normalize("NFC", params["nameContains"]).casefold()
        binding = digest({"method": "workspace.catalog", **params, "cursor": None})

        def factory(connection):
            table = "asset_version" if params["kind"] == "asset" else "revision"
            watermark = connection.execute(
                f"SELECT COALESCE(MAX(sequence),0) FROM {table}"
            ).fetchone()[0]
            return {
                "kind": params["kind"],
                "watermark": watermark,
                "order": params["order"],
                "nameContains": params["nameContains"],
                "workflowIds": None
                if session.workflow_ids is None
                else sorted(session.workflow_ids),
            }, {}

        def project(page):
            page.pop("extra")
            return page

        return self.pages.read(
            session.id,
            session.authorization_version,
            binding,
            params["pageSize"],
            factory=factory,
            reader=self.workspace.catalog_rows,
            project=project,
            max_bytes=self._methods["workspace.catalog"].result_bytes,
            cursor=params["cursor"],
        )

    def _query(self, session, params, _request_id):
        if not ({"workflow.read", "run.read", "run.execute"} & session.permissions):
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端缺少所需权限。")
        if params["collectionId"] in self.run_queries.collections:
            return self.run_queries.read(session, params)
        collection = self._collections.get(params["collectionId"])
        if (
            collection is None
            or collection["owner"] != session.id
            or params["kind"] != "diagnostics"
        ):
            raise DeskWeaveError("COLLECTION_NOT_FOUND", "结果集合不存在。")
        if "workflow.read" not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端缺少所需权限。")
        if collection["workflow"] is not None:
            self._authorize_workflow(session, collection["workflow"])
        if collection["expires"] <= self.clock():
            raise DeskWeaveError("CURSOR_EXPIRED", "结果集合已过期，请重新校验流程。")
        filters = {"text": "", "codes": [], **params["filter"]}
        filters["text"] = unicodedata.normalize("NFC", filters["text"]).casefold()
        filters["codes"] = sorted(set(filters["codes"]))
        params["filter"] = filters
        binding = digest({"method": "query.read", **params, "cursor": None})

        def matches(row):
            self.workspace.check_deadline()
            return (
                (
                    not filters["text"]
                    or any(
                        filters["text"] in unicodedata.normalize("NFC", row[key]).casefold()
                        for key in ("message", "code")
                    )
                )
                and (not filters["codes"] or row["code"] in filters["codes"])
                and ("nodeId" not in filters or row.get("nodeId") == filters["nodeId"])
            )

        def factory(_connection):
            count = (
                sum(matches(row) for row in collection["items"]) if params["includeTotal"] else None
            )
            return {}, {
                "count": count,
                "sourceVersion": collection["version"],
                "collectionId": params["collectionId"],
            }

        def reader(_connection, _source, position, _limit):
            if params["order"] == "desc":
                indices = range(
                    len(collection["items"]) - 1 if position is None else position - 1, -1, -1
                )
            else:
                indices = range(0 if position is None else position + 1, len(collection["items"]))
            for index in indices:
                row = collection["items"][index]
                if matches(row):
                    yield index, {"index": index, "value": row}

        def project(page):
            return {
                "collectionId": params["collectionId"],
                "kind": "diagnostics",
                "querySnapshot": {
                    key: page[key] for key in ("snapshotId", "snapshotAt", "expiresAt")
                }
                | {"sourceVersion": page["extra"]["sourceVersion"]},
                "items": page["items"],
                "nextCursor": page["nextCursor"],
                "matchedCount": page["extra"]["count"],
                "countState": "exact" if params["includeTotal"] else "notComputed",
            }

        return self.pages.read(
            session.id,
            session.authorization_version,
            binding,
            params["pageSize"],
            factory=factory,
            reader=reader,
            project=project,
            max_bytes=self._methods["query.read"].result_bytes,
            cursor=params["cursor"],
            expires_at=collection["expires"],
        )

    def _close_query(self, session, params, _request_id):
        if "snapshotId" in params:
            return self.pages.close(session.id, params["snapshotId"])
        identity = params["collectionId"]
        self.run_queries.close(session.id, identity)
        self.pages.release_collection(session.id, identity)
        collection = self._collections.get(identity)
        if collection is not None and collection["owner"] == session.id:
            del self._collections[identity]
        return {"closed": True}

    def _desktop_request(
        self, session, name, params, deadline, authorize, header, method, max_frame_bytes
    ):
        def check_budget():
            if self._sessions.get(session.id) is not session:
                raise DeskWeaveError("ACCESS_DENIED", "客户端会话已关闭。")
            if self._desktop_stopping.is_set() or self.workspace.closed:
                raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
            left = deadline - self.monotonic()
            if left <= 0:
                if name == "emergency.stop":
                    raise DeskWeaveError(
                        "DEADLINE_EXCEEDED", "急停请求已超时。", retry="afterQuery"
                    )
                if name == "desktop.topology":
                    raise DeskWeaveError("DEADLINE_EXCEEDED", "显示拓扑查询已超时。")
                raise DeskWeaveError("DEADLINE_EXCEEDED", "急停状态查询已超时。")
            return left

        def remaining():
            authorize()
            return check_budget()

        validate(method_schema(name, "params"), params, checkpoint=remaining)
        while not self._desktop_lock.acquire(timeout=min(remaining(), 0.05)):
            pass
        try:
            agent = self._desktop_agent
            epoch = getattr(agent, "epoch", None)
            agent_session = getattr(agent, "session", None)
        finally:
            self._desktop_lock.release()
        cancel = _StatusCancellation(self, session, agent, epoch, agent_session)
        if name == "emergency.stop":
            result = emergency_stop.execute(
                self, session, header["replyTo"], deadline, remaining, cancel
            )
            return self._response(
                header, name, method, result, max_frame_bytes, checkpoint=remaining
            )
        if not epoch or not agent_session:
            remaining()
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 尚未连接。")

        def check_connection():
            # The liveness probe checks the native process and consumes the caller's budget.
            running = agent.running
            left = remaining()
            # Revalidation can close the channel without changing its identity.
            if not running or cancel.is_set() or getattr(agent, "connection_lost", False) is True:
                raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 连接已变化。")
            return left

        timeout = check_connection()
        try:
            query = agent.desktop_topology if name == "desktop.topology" else agent.emergency_status
            result = query(timeout=timeout, cancel=cancel)
        except (DeskWeaveError, OSError, ExceptionGroup) as error:
            # Resolve a concurrent close or revocation before reporting a transport failure.
            check_connection()
            if not isinstance(error, DeskWeaveError) or error.code == "TRANSPORT_CLOSED":
                raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 连接不可用。") from error
            raise
        check_connection()
        if name == "desktop.topology":
            require_topology_capability(session, result)
            # Check the full frame locally. The potentially blocking peer and
            # Agent probes belong at the boundaries, not at every coordinate.
            response = self._response(
                header, name, method, result, max_frame_bytes, checkpoint=check_budget
            )
            if topology_errors(result):
                raise DeskWeaveError("INTERNAL_ERROR", "桌面 Agent 返回的显示拓扑不一致。")
            check_connection()
            return response

        response = self._response(
            header, name, method, result, max_frame_bytes, checkpoint=remaining
        )
        check_summary(result)
        check_connection()
        accepted = self.runs.emergency.observe(agent, epoch, agent_session, result.copy())
        check_connection()
        if accepted is False:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "急停状态已变化，请重新查询。")
        return response

    def _run_desktop_capabilities(self, desktop_agent, future: Future) -> None:
        result = None
        error = None
        try:
            result = desktop_agent.desktop_capabilities(timeout=5, cancel=self._desktop_stopping)
        except BaseException as exc:
            error = exc
        finally:
            with self._desktop_lock:
                if self._desktop_caps_future is future:
                    self._desktop_caps_future = None
                    self._desktop_caps_agent = None
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

    def _query_desktop_capabilities(
        self, deadline: float, authorize: Callable[[], None], *, include_agent=False
    ) -> dict | tuple[object, dict] | None:
        acquired = False
        while not acquired:
            authorize()
            if self._desktop_stopping.is_set():
                raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
            left = deadline - self.monotonic()
            if left <= 0:
                raise DeskWeaveError("DEADLINE_EXCEEDED", "请求已超过截止时间。")
            acquired = self._desktop_lock.acquire(timeout=min(left, 0.05))
        try:
            authorize()
            if self._desktop_stopping.is_set():
                raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
            if deadline - self.monotonic() <= 0:
                raise DeskWeaveError("DEADLINE_EXCEEDED", "请求已超过截止时间。")
            desktop_agent = (
                self._desktop_agent
                if self._desktop_agent is not None and self._desktop_agent.running
                else None
            )
            if desktop_agent is None:
                return None
            future = self._desktop_caps_future
            if future is None or self._desktop_caps_agent is not desktop_agent:
                future = Future()
                self._desktop_caps_future = future
                self._desktop_caps_agent = desktop_agent
                try:
                    threading.Thread(
                        target=self._run_desktop_capabilities,
                        args=(desktop_agent, future),
                        name="deskweave-agent-capabilities",
                        daemon=True,
                    ).start()
                except BaseException:
                    self._desktop_caps_future = None
                    self._desktop_caps_agent = None
                    raise
        finally:
            self._desktop_lock.release()
        while True:
            authorize()
            if self._desktop_stopping.is_set():
                raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
            left = deadline - self.monotonic()
            if left <= 0:
                raise DeskWeaveError("DEADLINE_EXCEEDED", "请求已超过截止时间。")
            try:
                report = copy.deepcopy(future.result(timeout=min(left, 0.05)))
                return (desktop_agent, report) if include_agent and report is not None else report
            except FutureTimeout:
                continue
            except DeskWeaveError:
                if self._desktop_stopping.is_set():
                    raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。") from None
                raise

    def _drop_unavailable_inputs(self, session, payload):
        actions = payload["actions"]
        if TextInputs.actions.isdisjoint(actions) or self.targets.usable_window(session):
            return False
        payload["actions"] = [action for action in actions if action not in TextInputs.actions]
        return True

    @property
    def settings(self) -> settings_service.WorkspaceSettings:
        """The embedded host and run admission share the last published settings."""
        # Run admission already owns the workspace lock. Do not acquire the
        # Engine dispatch lock in the opposite order on the first read.
        with self._settings_lock:
            if self._settings is None:
                self._settings = settings_service.WorkspaceSettings(
                    self.workspace, current_platform_tag().partition("-")[0], self._initial_settings
                )
            return self._settings

    def _read_settings(self, session, params, _request_id):
        return settings_service.snapshot_for(session, self.settings.read(params["scope"]))

    def _update_settings(self, session, params, request_id):
        return self.settings._save(
            session,
            params,
            request_id,
            limit=self.result_limit("settings.update"),
            clock=self.clock,
        )

    def _system_capabilities(self, session, _params, _request_id):
        actions = self.runs.ports.actions
        if not self.targets.has_window(session):
            actions = actions - TextInputs.actions
        elif "asset.read" not in session.permissions:
            actions = actions - {"input.trajectory"}
        base = {
            "platform": current_platform_tag(),
            "componentVersions": {"engine": _engine_version()},
            "actions": sorted(actions),
            "limits": {
                **DEFAULT_LIMITS,
                "maxFrameBytes": self._frame_limit,
                "maxContentBytes": MAX_CONTENT,
            },
        }
        if "platform-capabilities-v1" in session.capabilities or actions & TextInputs.actions:
            return _PendingCapabilities(base)
        return base

    def _opened_workspace(self, policy):
        if not policy.local or "workspace.manage" not in policy.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "打开工作空间需要本地工作空间管理权限。")
        return {
            "workspaceId": self.workspace.id,
            "formatVersion": self.workspace.format_version,
            "permissions": sorted(policy.permissions),
        }

    def _checked_open_receipt(self, row, policy, client_id, version):
        expected = self._opened_workspace(policy)
        if (
            row["subject_kind"] != "workspace"
            or row["subject_id"] != self.workspace.id
            or row["authorization_ref"] != client_id
            or row["authorization_version"] != version
        ):
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此工作空间回执。")
        if loads(row["result"], checkpoint=self.workspace.check_deadline) != expected:
            raise DeskWeaveError("STORAGE_CORRUPT", "工作空间回执与原授权不匹配。")
        return expected

    def _record_workspace_open(
        self,
        grant,
        request_id,
        payload_hash,
        *,
        replay_only,
        deadline,
        authorize,
        acquire,
        check_object,
    ):
        """Finish a launcher admission on the authenticated host control connection."""
        result = self._opened_workspace(grant.policy)
        with self.workspace.transaction(
            deadline=deadline,
            clock=self.monotonic,
            authorize=authorize,
            acquire=acquire,
            check_wait=check_object,
        ) as connection:
            check_object()
            row = find_receipt(connection, grant.client_id, request_id)
            if row is not None:
                replay_receipt(row, "workspace.open", payload_hash, self.workspace.check_deadline)
                return self._checked_open_receipt(row, grant.policy, grant.client_id, grant.version)
            if replay_only:
                raise DeskWeaveError("ACCESS_DENIED", "无法读取原工作空间回执。")
            validate(
                method_schema("workspace.open", "result"),
                result,
                checkpoint=self.workspace.check_deadline,
            )
            write_receipt(
                connection,
                client_id=grant.client_id,
                request_id=request_id,
                method="workspace.open",
                subject_kind="workspace",
                subject_id=self.workspace.id,
                payload_hash=payload_hash,
                result=result,
                created_at=utc_time(self.clock()),
                authorization_ref=grant.client_id,
                authorization_version=grant.version,
            )
            check_object()
        return result

    def _request_status(self, session, params, _request_id):
        self.backups.settle_admission(session, params["requestId"])
        self.inputs.settle_admission(session, params["requestId"])
        with self.workspace.transaction() as connection:
            row = find_receipt(connection, session.client_id, params["requestId"])
            if row is not None and row["method"] == "settings.update":
                return {
                    "requestId": params["requestId"],
                    "state": "finished",
                    "operationId": None,
                    "result": self.settings._recover(session, row),
                }
            if row is not None and row["method"] == "emergency.stop":
                return emergency_stop.recover(self.workspace, session, row, status=True)
            if row is not None and row["method"] == "asset.delete":
                return {
                    "requestId": params["requestId"],
                    "state": "finished",
                    "operationId": None,
                    "result": asset_deletion.receipt(
                        connection, row, session, self.workspace.check_deadline
                    ),
                }
        if row is not None and row["method"] == "target.select":
            return self.targets.recover(session, row, status=True)
        if row is not None:
            if row["subject_kind"] == "run" and row["method"] in {
                "run.start",
                "run.pause",
                "run.resume",
                "run.resume.prepare",
                "run.resume.discard",
                "run.stop",
            }:
                access = self.run_access(session)
                permission = "run.execute" if row["method"] == "run.start" else "run.control"
                ExecutionStore(self.workspace).check_access(row["subject_id"], access, permission)
                if (row["authorization_ref"], row["authorization_version"]) != (
                    access.authorization_ref,
                    access.authorization_version,
                ):
                    raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此请求回执。")
            elif row["subject_kind"] == "operation" and row["method"] in {
                "workspace.backup",
                "input.submit",
                "operation.cancel",
            }:
                return self.inputs.status(session, row)
            elif row["method"] == "workspace.open":
                self._checked_open_receipt(
                    row, session, session.client_id, session.authorization_version
                )
            elif row["subject_kind"] == "workflow" and row["method"] == "workflow.save":
                self._authorize_workflow(session, row["subject_id"])
                if "workflow.write" not in session.permissions:
                    raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有此请求的访问权限。")
            else:
                raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有此请求的访问权限。")
        state = "finished" if row else "notReceived"
        if row and row["method"] in CONTROL_METHODS:
            with self.workspace.transaction() as db:
                result = read_control_result(db, row, self.workspace.check_deadline)
            if "pendingControl" in result:
                state, result = "uncertain", None
        elif row and row["method"] in PLAN_METHODS:
            if not session.local:
                raise DeskWeaveError("ACCESS_DENIED", "当前连接不能读取本地计划回执。")
            owner = digest(session.id)
            with self.workspace.transaction() as db:
                receipt = read_plan_result(
                    db,
                    row["method"],
                    row["subject_id"],
                    row["result"],
                    self.workspace.check_deadline,
                    owner=owner,
                )
                result = self.runs.control.plans.recover(
                    db, owner, row["subject_id"], receipt, status=True
                )
        else:
            result = loads(row["result"], checkpoint=self.workspace.check_deadline) if row else None
        return {
            "requestId": params["requestId"],
            "state": state,
            "operationId": None,
            "result": result,
        }
