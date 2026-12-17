"""Claim a desktop stop before sending it. A second stop advances the lock generation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from deskweave.adapters.receipts import find_receipt, write_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.contracts import method_schema, validate
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads

_METHOD = "emergency.stop"
_PAYLOAD = digest({"method": _METHOD, "params": {}})
_PENDING = {"pending": True}


@dataclass(slots=True)
class _Attempt:
    before_submit: Callable[[int], None]
    submitted: bool | None = None
    refusal: str | None = None
    refusal_retry: str | None = None


def _uncertain():
    return DeskWeaveError(
        "EFFECT_UNCERTAIN",
        "原急停请求尚未核实，请查询原请求回执及桌面急停状态。",
        retry="afterQuery",
    )


def _refused(code, retry):
    return DeskWeaveError(code, "桌面 Agent 未受理本次急停。", retry=retry)


def recover(workspace, session, row, *, status=False):
    if "desktop.stop" not in session.permissions or (
        row["client_id"],
        row["authorization_ref"],
        row["authorization_version"],
    ) != (session.client_id, session.client_id, session.authorization_version):
        raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此急停回执。")
    if (
        row["subject_kind"] != "workspace"
        or row["subject_id"] != workspace.id
        or row["payload_hash"] != _PAYLOAD
        or type(row["result"]) is not str
    ):
        raise DeskWeaveError("STORAGE_CORRUPT", "急停回执与工作空间或请求不符。")
    state = "finished"
    refused = None
    try:
        value = loads(row["result"], checkpoint=workspace.check_deadline)
        if type(value) is dict and value.keys() == {"pending"} and value["pending"] is True:
            if not status:
                raise _uncertain()
            state, value = "uncertain", None
        elif (
            type(value) is dict
            and value.keys() == {"accepted", "code", "retry"}
            and value["accepted"] is False
            and type(value["code"]) is str
            and 1 <= len(value["code"]) <= 80
            and value["retry"] in ("never", "sameRequest", "afterQuery")
        ):
            refused = _refused(value["code"], value["retry"])
        else:
            validate(method_schema(_METHOD, "result"), value, checkpoint=workspace.check_deadline)
    except DeskWeaveError as error:
        if error.code not in ("INVALID_ARGUMENT", "LIMIT_EXCEEDED"):
            raise
        raise DeskWeaveError("STORAGE_CORRUPT", "急停回执损坏。") from error
    if status:
        return {
            "requestId": row["request_id"],
            "state": state,
            "operationId": None,
            "result": value,
        }
    if refused is not None:
        raise refused
    return value


def execute(engine, session, request_id, deadline, remaining, cancel):
    workspace = engine.workspace
    if session.id in request_id or "\x00" in request_id:
        raise DeskWeaveError("INVALID_ARGUMENT", "急停请求标识无效。")

    def acquire(lock):
        while not lock.acquire(timeout=min(remaining(), 0.02)):
            pass

    def write(value):
        def committed(db):
            row = find_receipt(db, session.client_id, request_id)
            return row is not None and (
                row["method"],
                row["subject_kind"],
                row["subject_id"],
                row["payload_hash"],
                row["authorization_ref"],
                row["authorization_version"],
                row["result"],
            ) == (
                _METHOD,
                "workspace",
                workspace.id,
                _PAYLOAD,
                session.client_id,
                session.authorization_version,
                dumps(value).decode(),
            )

        return workspace.transaction(
            deadline=deadline,
            clock=engine.monotonic,
            acquire=acquire,
            authorize=remaining,
            isolated=True,
            confirm_commit=committed,
        )

    with write(_PENDING) as db:
        previous = find_receipt(db, session.client_id, request_id)
        if previous is not None:
            if previous["method"] != _METHOD:
                raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")
            return recover(workspace, session, previous)
        if not cancel.epoch or not cancel.agent_session or cancel.is_set():
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 尚未连接。")
        write_receipt(
            db,
            client_id=session.client_id,
            request_id=request_id,
            method=_METHOD,
            subject_kind="workspace",
            subject_id=workspace.id,
            payload_hash=_PAYLOAD,
            result=_PENDING,
            created_at=utc_time(),
            authorization_ref=session.client_id,
            authorization_version=session.authorization_version,
        )

    def settle(result):
        with write(result) as db:
            updated = db.execute(
                "UPDATE command_receipt SET result=? WHERE client_id=? AND request_id=? "
                "AND method='emergency.stop' AND subject_kind='workspace' AND subject_id=? "
                "AND payload_hash=? AND authorization_ref=? AND authorization_version=? "
                "AND result=?",
                (
                    dumps(result).decode(),
                    session.client_id,
                    request_id,
                    workspace.id,
                    _PAYLOAD,
                    session.client_id,
                    session.authorization_version,
                    dumps(_PENDING).decode(),
                ),
            )
            if updated.rowcount != 1:
                raise DeskWeaveError("REQUEST_CONFLICT", "急停请求已变化。")

    def current():
        left = remaining()
        if cancel.is_set():
            raise DeskWeaveError("SESSION_UNAVAILABLE", "急停请求所用的桌面 Agent 已变化。")
        return left

    agent = cancel.agent
    attempt = _Attempt(lambda _ms: current(), submitted=False)
    try:
        if not agent.running:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 连接不可用。")
        timeout = current()
        # An interrupted call is ambiguous unless the guarded write proves no
        # submission or an authenticated refusal identifies this exact request.
        attempt.submitted = None
        result = agent._run_emergency_stop(attempt, timeout=timeout, cancel=cancel)
    except (DeskWeaveError, OSError, ExceptionGroup) as error:
        remaining()
        if attempt.refusal is not None:
            code, retry = attempt.refusal, attempt.refusal_retry
        elif attempt.submitted is False:
            code, retry = "SESSION_UNAVAILABLE", "afterQuery"
        else:
            raise _uncertain() from error
        settle({"accepted": False, "code": code, "retry": retry})
        remaining()
        raise _refused(code, retry) from error

    current()
    try:
        engine.runs.emergency.observe_stop(agent, cancel.epoch, cancel.agent_session, result)
    except DeskWeaveError as error:
        raise _uncertain() from error
    settle(result)
    current()
    return result
