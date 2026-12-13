"""One local directory selection and its launcher-only workspace.open connection."""

from __future__ import annotations

import hmac
import os
import secrets
import threading
import time

from deskweave.contracts import method_schema, validate
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads
from deskweave.process.control import remaining
from deskweave.transport.native._common import Budget, Cancellation, Resource, closed

from .authority import HostGrant, StartupPlan, check_expiry
from .client import HostSession, WorkspaceCoordinator
from .directory import WorkspaceIdentity


class WorkspaceBootstrap(Resource):
    """The trusted picker supplies a live selection, never a locator from a request."""

    def __init__(
        self,
        coordinator: WorkspaceCoordinator,
        selected: WorkspaceIdentity,
        grant: HostGrant,
        *,
        lifetime: float,
        plan: StartupPlan | None = None,
        create: bool = False,
    ):
        if (
            type(coordinator) is not WorkspaceCoordinator
            or type(selected) is not WorkspaceIdentity
            or type(grant) is not HostGrant
            or plan is not None
            and type(plan) is not StartupPlan
        ):
            raise TypeError("目录授权需要受信启动器、实际目录和宿主授权。")
        if type(create) is not bool:
            raise ValueError("工作空间创建选项无效。")
        check_expiry(lifetime)
        self._coordinator = coordinator
        self._grant = grant
        self._plan = plan
        self._selected = selected
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._request_id = None
        self._payload_hash = None
        self._host = None
        self._transferred_peer = None
        self._locator = selected.path
        binding = grant.binding
        self._expires = min(time.monotonic() + lifetime, binding.expires_at)
        self._check_source()
        if binding.directory != selected.object:
            raise DeskWeaveError("RESOURCE_DENIED", "所选目录不属于本次授权。")
        if plan is not None:
            plan.select(grant, coordinator.local)
        if binding.engine_installation != coordinator.launch.installation.digest:
            raise DeskWeaveError("AUTHENTICATION_FAILED", "宿主授权与执行服务安装不匹配。")
        coordinator.local.check()
        workspace = selected.check(binding.workspace, allow_missing=True)
        if workspace is None and not create:
            raise DeskWeaveError("WORKSPACE_NOT_FOUND", "目录中没有工作空间。")
        if workspace is None and plan is None:
            raise DeskWeaveError("ACCESS_DENIED", "新建工作空间需要已授权的启动计划。")
        self._create = workspace is None
        self._check_source()
        self._session = secrets.token_urlsafe(24)
        self._reference = secrets.token_urlsafe(32)

    @property
    def session(self) -> str:
        return self._session

    @property
    def directory_grant(self) -> str:
        return self._reference

    def _check_source(self):
        if self._stopped.is_set() or self._coordinator.stopped.is_set():
            raise closed()
        binding = self._grant.binding
        if (
            binding.peer != self._coordinator.local.identity
            or binding.peer.process_id != os.getpid()
            or not binding.policy.local
            or "workspace.manage" not in binding.policy.permissions
            or time.monotonic() >= binding.expires_at
        ):
            raise DeskWeaveError("ACCESS_DENIED", "本地工作空间管理授权无效。")
        if (
            self._host is None
            and self._transferred_peer is None
            and time.monotonic() >= self._expires
        ):
            raise DeskWeaveError("RESOURCE_DENIED", "目录授权已到期。")

    def open(self, *, request_id: str, deadline_ms: int = 30000, cancel=None) -> dict:
        return self.dispatch(
            {
                "protocolVersion": "1.0",
                "kind": "request",
                "id": request_id,
                "session": self.session,
                "method": "workspace.open",
                "workspace": "bootstrap",
                "deadlineMs": deadline_ms,
                "params": {"directoryGrant": self.directory_grant},
            },
            cancel=cancel,
        )

    def dispatch(self, request: dict, *, cancel=None) -> dict:
        """Validate a complete request on this particular protected local connection."""
        started = time.monotonic()
        reply = request.get("id") if type(request) is dict else None
        if type(reply) is not str or not 1 <= len(reply) <= 128 or self._reference in reply:
            reply = "invalid"
        try:
            reply.encode("utf-8")
        except UnicodeEncodeError:
            reply = "invalid"
        header = {"protocolVersion": "1.0", "kind": "response", "replyTo": reply}
        try:
            self._check_source()
            requested = request.get("deadlineMs") if type(request) is dict else None
            timeout = (
                requested / 1000
                if type(requested) in (int, float) and 1 <= requested <= 86400000
                else 30.0
            )
            budget = Budget(timeout, Cancellation(cancel, self._stopped))
            budget.deadline = started + timeout
            request = loads(
                dumps(request, checkpoint=budget.check_time), checkpoint=budget.check_time
            )
            validate(
                "urn:deskweave:message:1#/$defs/requestEnvelope",
                request,
                checkpoint=budget.check_time,
            )
            # Request IDs are persisted and echoed. A selection reference must stay local.
            if self._reference in request["id"]:
                raise DeskWeaveError("INVALID_ARGUMENT", "请求标识不能包含目录授权。")
            header["replyTo"] = request["id"]
            if request["session"] != self.session or request["workspace"] != "bootstrap":
                raise DeskWeaveError("ACCESS_DENIED", "请求不属于本次启动器连接。")
            budget.deadline = started + request["deadlineMs"] / 1000
            budget.acquire(self._lock)
            try:
                return self._dispatch(request, header, budget)
            finally:
                self._lock.release()
        except DeskWeaveError as error:
            detail = error.as_dict()
            if detail["retry"] not in {"never", "sameRequest", "afterQuery"}:
                detail["retry"] = "never"
        except OSError:
            detail = DeskWeaveError(
                "STORAGE_UNAVAILABLE", "无法打开选定的工作空间。", retry="afterQuery"
            ).as_dict()
        response = {**header, "ok": False, "error": detail}
        try:
            dumps(response)
        except DeskWeaveError as error:
            response = {**header, "ok": False, "error": error.as_dict()}
        return response

    def _dispatch(self, request, header, budget):
        self._check_source()
        request_id, params = request["id"], request["params"]
        same_request = self._request_id == request_id
        if request["method"] != "workspace.open":
            if same_request:
                raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于打开工作空间。")
            raise DeskWeaveError("METHOD_UNAVAILABLE", "启动器只接受打开工作空间请求。")
        validate(method_schema("workspace.open", "params"), params, checkpoint=budget.check_time)
        if not hmac.compare_digest(params["directoryGrant"].encode(), self._reference.encode()):
            if same_request:
                raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项目录授权。")
            raise DeskWeaveError("RESOURCE_DENIED", "目录授权不属于本次选择。")
        if self._request_id is not None and (
            not same_request or self._host is None and self._transferred_peer is None
        ):
            raise DeskWeaveError("RESOURCE_DENIED", "目录授权已使用。")
        binding = self._grant.binding
        budget.deadline = min(budget.deadline, binding.expires_at)
        if not same_request:
            budget.deadline = min(budget.deadline, self._expires)
        self._coordinator.local.check(budget.check_time)
        if self._transferred_peer is not None:
            # A cancelled exchange closes its channel. Never borrow the transferred one.
            with (
                WorkspaceIdentity(self._locator, _expected_object=binding.directory) as selected,
                self._coordinator.open(
                    selected,
                    self._grant,
                    timeout=remaining(budget),
                    cancel=budget.cancel,
                    _expected_peer=self._transferred_peer,
                ) as replay,
            ):
                response = self._receipt(replay, header, budget, replay_only=True)
            budget.check_time()
            return response

        host = self._host
        if host is None:
            # Bind the reference before any startup side effect. Only receipt reads may follow.
            self._payload_hash = digest(
                {"method": "workspace.open", "params": params}, checkpoint=budget.check_time
            )
            self._request_id = request_id
            self._selected.check(binding.workspace, allow_missing=self._create)
            host = self._coordinator.open(
                self._selected,
                self._grant,
                plan=self._plan,
                create=self._create,
                timeout=remaining(budget),
                cancel=budget.cancel,
            )
        try:
            response = self._receipt(host, header, budget, replay_only=same_request)
        except BaseException as error:
            self._host = None
            host._abort(error)
            raise
        self._host = host
        return response

    def _receipt(self, host, header, budget, *, replay_only):
        result = self._confirm(host, budget, replay_only=replay_only)
        response = {**header, "ok": True, "result": result}
        dumps(response, checkpoint=budget.check_time)
        self._before_delivery(host, budget)
        return response

    def _confirm(self, host, budget, *, replay_only):
        self._check_source()
        binding = self._grant.binding
        if not replay_only:
            self._selected.check(binding.workspace)
            budget.cancel = Cancellation(budget.cancel, self._selected.directory.stopped)
        host.identity.check(binding.workspace)
        result = host.control._call(
            "host.workspace.receipt",
            {
                "requestId": self._request_id,
                "payloadHash": self._payload_hash,
                "deadline": budget.deadline,
                "replayOnly": replay_only,
            },
            timeout=remaining(budget),
            cancel=budget.cancel,
        )
        validate(method_schema("workspace.open", "result"), result, checkpoint=budget.check_time)
        if (
            result["workspaceId"] != binding.workspace
            or result["formatVersion"] != "1.0"
            or "workspace.manage" not in result["permissions"]
            or not set(result["permissions"]) <= binding.policy.permissions
        ):
            raise DeskWeaveError("AUTHENTICATION_FAILED", "工作空间结果与宿主授权不匹配。")
        return result

    def _before_delivery(self, host, budget):
        host.identity.check(self._grant.binding.workspace)
        self._check_source()
        if host.control._stopped.is_set() or host.control._closed:
            raise closed()
        host.control._control.check_connected()
        budget.check_time()

    def take_host(self, *, timeout=30.0, cancel=None) -> HostSession:
        """Revalidate the original client and transfer its live host connection once."""
        if self._stopped.is_set() or self._coordinator.stopped.is_set():
            raise closed()
        stopping = Cancellation(Cancellation(cancel, self._coordinator.stopped), self._stopped)
        budget = Budget(timeout, stopping)
        budget.acquire(self._lock)
        try:
            host = self._host
            if host is None:
                self._check_source()
                raise DeskWeaveError("ACCESS_DENIED", "没有可移交的工作空间连接。")
            try:
                budget.deadline = min(budget.deadline, self._grant.binding.expires_at)
                # A delegated host may have been revoked since its last heartbeat.
                self._confirm(host, budget, replay_only=True)
                self._before_delivery(host, budget)
            except BaseException as error:
                self._host = None
                host._abort(error)
                raise
            self._transferred_peer = host.peer
            self._host = None
            return host
        finally:
            self._lock.release()

    def close(self):
        self._stopped.set()
        with self._lock:
            if self._host is not None:
                self._host.close()
                self._host = None
