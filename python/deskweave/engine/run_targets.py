"""Bind selections to the Agent connection and the original local authorization."""

from __future__ import annotations

import threading
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime

from deskweave.adapters.receipts import find_receipt, write_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.domain.execution_control import validate_target_bind_result
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads


def _acquire(lock, remaining):
    while not lock.acquire(timeout=min(remaining(), 0.02)):
        pass


def _owner(session):
    return session.client_id, session.authorization_version, session.local


def _unavailable():
    return DeskWeaveError("SESSION_UNAVAILABLE", "目标选择所用的桌面 Agent 连接不可用。")


def require_topology_capability(session, topology):
    if (
        isinstance(topology, dict)
        and topology.get("coordinateSpace") == "displayLocalPixels"
        and "display-coordinates-v1" not in session.capabilities
    ):
        raise DeskWeaveError(
            "SCHEMA_UNSUPPORTED", "读取屏内像素拓扑需要协商 display-coordinates-v1。"
        )


def _check_scope(result):
    kind = result["kind"]
    if kind == "window":
        return
    topology = result.get("topology")
    if kind == "region" or topology is None:
        raise DeskWeaveError("METHOD_UNAVAILABLE", "此目标尚不支持选择。")
    # The picker owns the scope. Never reconstruct it from a display name
    # or substitute the current desktop for a missing selection snapshot.
    if kind == "display":
        if len(topology["displays"]) != 1 or topology.get("coverage", "selected") != "selected":
            raise DeskWeaveError("RESOURCE_DENIED", "单屏授权只能包含所选显示区域。")
    elif topology.get("coverage", "all") != "all":
        raise DeskWeaveError("RESOURCE_DENIED", "桌面选择需要覆盖全部显示区域。")


@dataclass(frozen=True, slots=True)
class Selection:
    grant: str = field(repr=False)
    request: str
    identity: str
    payload_hash: str
    agent: object = field(repr=False)
    epoch: str
    agent_session: str = field(repr=False)

    def committed(self, db, session, result):
        row = find_receipt(db, session.client_id, self.request)
        return row is not None and (
            row["method"],
            row["subject_kind"],
            row["subject_id"],
            row["authorization_ref"],
            row["authorization_version"],
            row["payload_hash"],
            row["result"],
        ) == (
            "target.select",
            "target",
            self.identity,
            session.client_id,
            session.authorization_version,
            self.payload_hash,
            dumps(result).decode(),
        )


@dataclass(slots=True, eq=False)
class _Binding:
    owner: tuple
    agent: object
    epoch: str
    session: str
    identity: str
    result: dict = field(repr=False)
    expires: float
    deadline: float
    expired: bool = False

    def live(self, engine):
        if engine.clock() >= self.expires or engine.monotonic() >= self.deadline:
            self.expired = True
        return (
            not self.expired
            and engine._desktop_agent is self.agent
            and self.agent.epoch == self.epoch
            and self.agent.session == self.session
            and self.agent.workspace_id == engine.workspace.id
            and getattr(self.agent, "connection_lost", False) is not True
        )


@dataclass(slots=True, frozen=True)
class SelectionDelivery:
    binding: _Binding = field(repr=False)
    value: dict = field(repr=False)


class _AuthorizedTargets:
    """Pin each slot to the actual selection, including across local clock changes."""

    def __init__(self, registry, owner):
        self.registry = registry
        self.owner = owner
        self._pinned = {}

    def __call__(self, slot, token, kind):
        return self._pin(slot, token, (kind,), workflow=True)["targetToken"]

    def pin_input(self, token):
        """Pin a single input without widening the target kinds accepted by workflows."""
        result = self._pin("main", token, ("window", "desktop", "display"), workflow=False)
        topology = None if result["kind"] == "window" else deepcopy(result["topology"])
        return result["targetToken"], topology

    def _pin(self, slot, token, kinds, *, workflow):
        registry = self.registry
        with registry._lock:
            item = registry._items.get(token)
            if item is None or item.owner != self.owner or item.result["kind"] not in kinds:
                raise DeskWeaveError("RESOURCE_DENIED", "当前客户端没有符合目标槽的授权。")
            if workflow and item.result["kind"] != "window":
                raise DeskWeaveError("METHOD_UNAVAILABLE", "当前运行仅支持已绑定的窗口。")
        if item.agent is registry.engine._desktop_agent and not item.agent.running:
            raise _unavailable()
        with registry._lock:
            if (
                registry._items.get(token) is not item
                or not item.live(registry.engine)
                or self._pinned.setdefault(slot, (token, item))[1] is not item
            ):
                raise DeskWeaveError("TARGET_LOST", "运行所需的原目标已失效。")
            return item.result

    def remaining(self, *, after_probe=None):
        registry = self.registry
        engine = registry.engine
        with registry._lock:
            if not self._pinned:
                return float("inf")
            first = next(iter(self._pinned.values()))[1]
        # The process probe is local and may wait. Never hold the registry
        # lock for it. All slots must still name that single Agent afterwards.
        if not first.agent.running:
            raise DeskWeaveError("TARGET_LOST", "原目标的桌面连接已结束。")
        if after_probe is not None:
            after_probe()
        with registry._lock:
            remaining = float("inf")
            wall, mono = engine.clock(), engine.monotonic()
            for token, item in self._pinned.values():
                if registry._items.get(token) is not item or item.agent is not first.agent:
                    raise DeskWeaveError("TARGET_LOST", "运行所需的原目标已被替换。")
                if not item.live(engine):
                    if item.expired:
                        return 0.0
                    raise DeskWeaveError("TARGET_LOST", "运行所需的原目标已失效。")
                remaining = min(remaining, item.expires - wall, item.deadline - mono)
            return remaining


class TargetBindings:
    def __init__(self, engine):
        self.engine = engine
        self._lock = threading.Lock()
        self._items = {}

    @staticmethod
    def reference(token):
        return digest({"targetToken": token})

    def select(self, session, params, request_id):
        grant = params["selectionGrant"]
        if (
            "\x00" in grant
            or grant == request_id
            or session.id in request_id
            or (len(grant) >= 16 and grant in request_id)
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "目标选择能力或请求标识无效。")
        payload_hash = digest({"method": "target.select", "params": params})
        item = None
        self.engine.workspace.require_independent(allow_budget=True)
        with self.engine.workspace.transaction(
            confirm_commit=lambda db: (
                item is not None and item.committed(db, session, {"pending": True})
            )
        ) as db:
            previous = find_receipt(db, session.client_id, request_id)
            if previous is not None:
                if (
                    previous["method"] != "target.select"
                    or previous["payload_hash"] != payload_hash
                ):
                    raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")
                return self.recover(session, previous)
            agent = self.engine._desktop_agent
            if agent is None or not agent.epoch or not agent.session:
                raise _unavailable()
            # Claim the key before redeeming a one-use picker grant. No
            # target, native handle or selection material is written to disk.
            item = Selection(
                grant, request_id, uuid.uuid4().hex, payload_hash, agent, agent.epoch, agent.session
            )
            write_receipt(
                db,
                client_id=session.client_id,
                request_id=request_id,
                method="target.select",
                subject_kind="target",
                subject_id=item.identity,
                payload_hash=payload_hash,
                result={"pending": True},
                created_at=utc_time(),
                authorization_ref=session.client_id,
                authorization_version=session.authorization_version,
            )
        return item

    def recover(self, session, row, *, status=False):
        def response(state, result):
            if not status:
                return result
            return {
                "requestId": row["request_id"],
                "state": state,
                "operationId": None,
                "result": result,
            }

        if not session.local or (
            row["subject_kind"],
            row["authorization_ref"],
            row["authorization_version"],
        ) != ("target", session.client_id, session.authorization_version):
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此本地选择。")
        if type(row["result"]) is not str:
            raise DeskWeaveError("STORAGE_CORRUPT", "目标选择回执损坏。")
        try:
            value = loads(row["result"], checkpoint=self.engine.workspace.check_deadline)
        except DeskWeaveError as error:
            if error.code not in ("INVALID_ARGUMENT", "LIMIT_EXCEEDED"):
                raise
            raise DeskWeaveError("STORAGE_CORRUPT", "目标选择回执损坏。") from error
        if type(value) is dict and value.keys() == {"pending"} and value["pending"] is True:
            if status:
                return response("uncertain", None)
            raise DeskWeaveError("EFFECT_UNCERTAIN", "原目标选择尚未核实。", retry="afterQuery")
        if (
            type(value) is dict
            and value.keys() == {"accepted", "code", "retry"}
            and value["accepted"] is False
            and type(value["code"]) is str
            and 1 <= len(value["code"]) <= 80
            and value["retry"] in ("never", "sameRequest", "afterQuery")
        ):
            if status:
                return response("finished", value)
            raise DeskWeaveError(value["code"], "原目标选择未获准。", retry=value["retry"])
        if type(value) is not dict or value.keys() != {"accepted"} or value["accepted"] is not True:
            raise DeskWeaveError("STORAGE_CORRUPT", "目标选择回执损坏。")
        with self._lock:
            binding = next(
                (b for b in self._items.values() if b.identity == row["subject_id"]), None
            )
        if binding is None or binding.owner != _owner(session):
            raise DeskWeaveError("TARGET_LOST", "原目标选择已失效，请重新选择。")
        with self._lock:
            if not binding.live(self.engine):
                raise DeskWeaveError("TARGET_LOST", "原目标选择已失效，请重新选择。")
        require_topology_capability(session, binding.result.get("topology"))
        return SelectionDelivery(binding, response("finished", deepcopy(binding.result)))

    def _settle(self, selection, session, result, current, deadline):
        self.engine.workspace.require_independent()
        with self.engine.workspace.transaction(
            deadline=deadline,
            clock=self.engine.monotonic,
            acquire=lambda lock: _acquire(lock, current),
            authorize=current,
            confirm_commit=lambda db: selection.committed(db, session, result),
        ) as db:
            written = db.execute(
                "UPDATE command_receipt SET result=? WHERE client_id=? AND request_id=? "
                "AND method='target.select' AND subject_kind='target' AND subject_id=? "
                "AND payload_hash=? AND authorization_ref=? "
                "AND authorization_version=? AND result=?",
                (
                    dumps(result).decode(),
                    session.client_id,
                    selection.request,
                    selection.identity,
                    selection.payload_hash,
                    session.client_id,
                    session.authorization_version,
                    dumps({"pending": True}).decode(),
                ),
            )
            if written.rowcount != 1:
                raise DeskWeaveError("REQUEST_CONFLICT", "目标选择请求已变化。")

    def exchange(self, selection, session, deadline, authorize, render):
        from deskweave.engine.service import _StatusCancellation

        engine = self.engine

        def remaining():
            authorize()
            if engine._sessions.get(session.id) is not session:
                raise DeskWeaveError("ACCESS_DENIED", "本地选择会话已结束。")
            if engine._desktop_stopping.is_set() or engine.workspace.closed:
                raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
            seconds = deadline - engine.monotonic()
            if seconds <= 0:
                raise DeskWeaveError("DEADLINE_EXCEEDED", "选择目标已超时。", retry="afterQuery")
            return seconds

        remaining()
        agent = selection.agent
        cancel = _StatusCancellation(
            engine, session, agent, selection.epoch, selection.agent_session
        )

        def current():
            left = remaining()
            if cancel.is_set() or getattr(agent, "connection_lost", False) is True:
                raise _unavailable()
            return left

        def refused(error):
            # A local refusal is conclusive even when the original Agent has
            # stopped. Keep the client authorization and request deadline checks.
            self._settle(
                selection,
                session,
                {"accepted": False, "code": error.code, "retry": error.retry},
                remaining,
                deadline,
            )
            remaining()

        try:
            if not agent.running:
                raise _unavailable()
            timeout = current()
        except DeskWeaveError as error:
            if error.code == "SESSION_UNAVAILABLE":
                refused(error)
            raise

        offset = engine.monotonic() - engine.clock()
        try:
            result = agent.target_bind(selection.grant, timeout=timeout, cancel=cancel)
        except (DeskWeaveError, OSError, ExceptionGroup) as error:
            from deskweave.agent import UnconfirmedTargetBinding

            remaining()
            if not isinstance(error, DeskWeaveError) or error.code in {
                "TRANSPORT_CLOSED",
                "TRANSPORT_TRUNCATED",
            }:
                raise _unavailable() from error
            # A lost reply gives no evidence that the grant was unused.
            if not isinstance(error, UnconfirmedTargetBinding) and error.code not in {
                "CANCELLED",
                "DEADLINE_EXCEEDED",
                "SESSION_UNAVAILABLE",
                "EFFECT_UNCERTAIN",
            }:
                refused(error)
            # A rejected selection must not echo native diagnostics or capabilities.
            raise DeskWeaveError(
                error.code, "桌面 Agent 未能绑定所选目标。", retry=error.retry
            ) from error
        try:
            response, binding = self._publish(
                selection, session, offset, result, current, render, deadline
            )
        except DeskWeaveError as error:
            if error.code in {
                "SESSION_UNAVAILABLE",
                "TARGET_LOST",
                "METHOD_UNAVAILABLE",
                "SCHEMA_UNSUPPORTED",
                "RESOURCE_DENIED",
                "LIMIT_EXCEEDED",
                "INVALID_ARGUMENT",
            }:
                refused(error)
            raise

        # A delivery failure cannot turn a committed binding into a refusal.
        remaining()
        self.check_delivery(session, binding, deadline, authorize)
        return response

    def check_delivery(self, session, binding, deadline, authorize):
        # The receipt can wait for a transaction or for response encoding.
        # Neither wait extends the original binding.
        engine = self.engine
        running = binding.agent.running
        authorize()
        if binding.owner != _owner(session) or engine._sessions.get(session.id) is not session:
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此本地选择。")
        if engine._desktop_stopping.is_set() or engine.workspace.closed:
            raise DeskWeaveError("WORKSPACE_CLOSED", "执行服务正在关闭。")
        reference = self.reference(binding.result["targetToken"])
        with self._lock:
            if not running or not binding.live(engine) or self._items.get(reference) is not binding:
                binding.expired = True
                raise DeskWeaveError("TARGET_LOST", "原目标选择已失效，请重新选择。")
        if engine.monotonic() >= deadline:
            raise DeskWeaveError("DEADLINE_EXCEEDED", "选择目标已超时。", retry="afterQuery")

    def _publish(self, selection, session, offset, result, current, render, deadline):
        engine = self.engine
        agent = selection.agent
        current()
        validate_target_bind_result(result, checkpoint=current)
        _check_scope(result)
        require_topology_capability(session, result.get("topology"))
        key = result["targetToken"]
        if "\x00" in key or not agent.running:
            raise _unavailable()
        response = render(result, current)
        expires = (
            datetime.fromisoformat(result["expiresAt"]) - datetime(1970, 1, 1, tzinfo=UTC)
        ).total_seconds()
        reference = self.reference(key)
        binding = _Binding(
            _owner(session),
            agent,
            selection.epoch,
            selection.agent_session,
            selection.identity,
            deepcopy(result),
            expires,
            expires + min(offset, engine.monotonic() - engine.clock()),
        )

        def publishable():
            left = current()
            if not agent.running:
                raise _unavailable()
            if not binding.live(engine):
                raise DeskWeaveError("TARGET_LOST", "所选目标已失效。")
            return left

        # No Engine, workspace or registry lock is held over an Agent call.
        _acquire(engine._mutex, publishable)
        try:
            publishable()
            with self._lock:
                self._items = {k: v for k, v in self._items.items() if v.live(engine)}
                if reference in self._items:
                    raise DeskWeaveError("RESOURCE_DENIED", "目标令牌已绑定。")
                # Matches the maximum set retained by a single Agent.
                if len(self._items) >= 512:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "有效的目标绑定已达上限。")
            self._settle(selection, session, {"accepted": True}, publishable, deadline)
            with self._lock:
                self._items[reference] = binding
        finally:
            engine._mutex.release()
        return response, binding

    def contains_token(self, session, tokens, request_id):
        # Resolve collisions against actual selections. A logical target name
        # from a different action port can share a request label.
        for token in tokens:
            if token == request_id or (len(token) >= 16 and token in request_id):
                ref = self.reference(token)
                with self._lock:
                    item = self._items.get(ref)
                    if item is not None and item.owner == _owner(session):
                        return True
        return False

    def authorizer(self, session):
        return _AuthorizedTargets(self, _owner(session))

    def usable_window(self, session):
        agent = self.engine._desktop_agent
        return (
            agent is not None
            and agent.running
            and self.has_window(session)
            and agent is self.engine._desktop_agent
        )

    def has_window(self, session):
        if not session.local or "desktop.input" not in session.permissions:
            return False
        with self._lock:
            return any(
                b.owner == _owner(session) and b.result["kind"] == "window" and b.live(self.engine)
                for b in self._items.values()
            )

    def clear(self):
        with self._lock:
            self._items.clear()

    def revoke(self, client_id):
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if v.owner[0] != client_id}
