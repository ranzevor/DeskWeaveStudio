"""Durable launcher-owned restore operations, before a workspace is open."""

from __future__ import annotations

import base64
import hashlib
import re
import threading
from contextlib import contextmanager
from copy import deepcopy

from deskweave.adapters import operation_records as records
from deskweave.adapters.workspace import utc_time
from deskweave.contracts import validate
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, MAX_SAFE_INTEGER, digest, dumps, loads
from deskweave.transport.native._common import Resource, closed

from .directory import StartupLock, backend

_RESTORE = "workspace.restore"
_MESSAGES = {
    "PROCESS_INTERRUPTED": "恢复在发布工作空间前中断。",
    "CANCELLED": "恢复已取消。",
    "EFFECT_UNCERTAIN": "请重新选择原备份和恢复目录核对结果。",
    "ACCESS_DENIED": "恢复授权已失效。",
    "RESOURCE_DENIED": "恢复位置已改变或授权已到期。",
    "WORKSPACE_BUSY": "工作空间正在使用。",
    "WORKSPACE_MISMATCH": "备份与工作空间不匹配。",
    "STORAGE_CORRUPT": "恢复所需的备份内容不完整。",
    "LIMIT_EXCEEDED": "备份超过恢复容量限制。",
    "INVALID_ARGUMENT": "恢复需要独立的未占用目录。",
    "SCHEMA_UNSUPPORTED": "当前版本不支持此备份格式。",
    "STORAGE_ERROR": "恢复读写失败，请检查可用空间和目录权限。",
}


def _corrupt():
    return DeskWeaveError("STORAGE_CORRUPT", "恢复作业的检查点、状态或回执不一致。")


def _conflict():
    return DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")


def _key(value):
    # Two complete digests must fit a single portable directory entry.
    return base64.b32encode(bytes.fromhex(digest(value))).decode().rstrip("=")


def _stamp(raw):
    # Keep the index small even when completed restores are retained.
    return (len(raw), hashlib.sha256(raw).digest()) if raw is not None else None


def _hash(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _cancel_hash(identity):
    return digest({"method": records.CANCEL, "params": {"operationId": identity}})


def _point(row):
    return tuple(row["events"][-1][:2]) if row["events"] else None


def _move(row, state, stage=None, code=None):
    previous = _point(row)
    stage = stage or previous[1]
    if not records.follows(previous, (state, stage)):
        if previous and previous[0] == "cancelling":
            raise DeskWeaveError("CANCELLED", "恢复已请求取消。")
        raise DeskWeaveError("REVISION_CONFLICT", "恢复作业已进入其他阶段。")
    row["events"].append([state, stage, code, utc_time()])


def _snapshot(row, version=None):
    state, _, code, _ = row["events"][-1 if version is None else version - 1]
    error = None
    if code is not None:
        error = {
            "code": code,
            "message": _MESSAGES[code],
            "retry": "afterQuery" if state == "uncertain" else "never",
        }
    return {
        "method": _RESTORE,
        "operationId": row["operationId"],
        "state": state,
        "result": deepcopy(row["publication"]) if state == "succeeded" else None,
        "error": error,
    }


def _validate(row, owner):
    if (
        row.keys()
        != {
            "owner",
            "authorizationVersion",
            "operationId",
            "restoreId",
            "request",
            "payload",
            "selection",
            "publication",
            "directory",
            "events",
            "cancels",
        }
        or row["owner"] != owner
    ):
        raise _corrupt()
    version = row["authorizationVersion"]
    if type(version) is not int or not 1 <= version <= MAX_SAFE_INTEGER:
        raise _corrupt()
    for name in ("operationId", "restoreId"):
        if type(row[name]) is not str or not 1 <= len(row[name]) <= 256:
            raise _corrupt()
    if not all(_hash(row[k]) for k in ("selection", "request", "payload")):
        raise _corrupt()
    events = row["events"]
    if type(events) is not list or not events or type(row["cancels"]) is not dict:
        raise _corrupt()
    previous = None
    for state, stage, code, at in events:
        if (
            not records.follows(previous, (state, stage))
            or type(at) is not str
            or (state in {"failed", "cancelled", "uncertain"}) != (code is not None)
            or code is not None
            and code not in _MESSAGES
            or (state == "cancelled") != (code == "CANCELLED")
            or (state == "uncertain") != (code == "EFFECT_UNCERTAIN")
        ):
            raise _corrupt()
        previous = state, stage
    for key, seq in row["cancels"].items():
        if (
            not _hash(key)
            or key == row["request"]
            or type(seq) is not int
            or not 1 <= seq <= len(events)
            or events[seq - 1][0] in ("queued", "running")
        ):
            raise _corrupt()
    publication = row["publication"]
    if previous[1] in {"publishing", "published"}:
        validate("urn:deskweave:operation-results:1#/$defs/workspace.restore", publication)
        if (
            not _hash(row["directory"])
            or publication["restoreId"] != row["restoreId"]
            or publication["manifestResource"] != "manifest.json"
            or publication["formatVersion"] != "1.0"
        ):
            raise _corrupt()
    elif publication is not None or row["directory"] is not None:
        raise _corrupt()


def _decode(raw, owner):
    try:
        value = loads(raw)
        if value.keys() != {"restore", "checksum"} or digest(value["restore"]) != value["checksum"]:
            raise _corrupt()
        _validate(value["restore"], owner)
        return value["restore"]
    except (TypeError, ValueError, KeyError, AttributeError, DeskWeaveError) as error:
        raise _corrupt() from error


class RestoreLedger(Resource):
    """One exclusive client lock. Each atomic record holds the job and all its receipts."""

    def __init__(self, directory, client_id, authorization_version, budget):
        if type(client_id) is not str or not 1 <= len(client_id) <= 128:
            raise ValueError("恢复客户端身份无效。")
        if (
            type(authorization_version) is not int
            or not 1 <= authorization_version <= MAX_SAFE_INTEGER
        ):
            raise ValueError("恢复授权版本无效。")
        self.directory = directory
        self._version = authorization_version
        self._owner = digest(client_id)
        self._prefix = "restore-" + _key(client_id) + "-"
        self._lock_name = self._prefix + "owner.lock"
        self._busy = threading.Lock()
        self._requests = {}
        self._records = {}
        self._pending = None
        self._orphan = None
        self._lock = StartupLock(directory, budget, name=self._lock_name)
        try:
            recovering = []
            for name in directory.entries():
                budget.check_time()
                if not name.startswith(self._prefix) or name == self._lock_name:
                    continue
                raw = directory.read(name, limit=MAX_FRAME)
                row = _decode(raw, self._owner)
                if name != self._name(row["operationId"]):
                    raise _corrupt()
                self._remember(row, raw)
                if row["authorizationVersion"] == self._version:
                    state, stage = _point(row)
                    if state == "cancelling":
                        _move(row, "cancelled", code="CANCELLED")
                    elif state in {"queued", "running"}:
                        if stage == "publishing":
                            _move(row, "uncertain", code="EFFECT_UNCERTAIN")
                        else:
                            _move(row, "failed", code="PROCESS_INTERRUPTED")
                    else:
                        continue
                    recovering.append(row)
            for row in recovering:
                self._write(row, budget.check)
            budget.check_time()
        except BaseException as error:
            self._abort_initialization(error)
            raise

    def _name(self, operation_id):
        return self._prefix + _key(operation_id) + ".json"

    def _remember(self, row, raw):
        identity = row["operationId"]
        for key in (row["request"], *row["cancels"]):
            if self._requests.setdefault(key, identity) != identity:
                raise _corrupt()
        self._records[identity] = _stamp(raw)

    def _check_lock(self):
        if self._lock is None:
            raise closed()
        with self.directory.open(self._lock_name) as stream:
            if backend.file_identity(stream) != backend.file_identity(self._lock.stream):
                raise DeskWeaveError("RESOURCE_DENIED", "恢复登记锁已改变。")

    @contextmanager
    def _access(self):
        if not self._busy.acquire(blocking=False):
            raise DeskWeaveError("RESOURCE_DENIED", "不能重入恢复登记事务。")
        try:
            self._check_lock()
            if self._pending is not None:
                self._resolve()
            if self._orphan is not None:
                self._write(self._orphan, lambda: None)
                self._orphan = None
            yield
        finally:
            self._busy.release()

    def close(self):
        if not self._busy.acquire(blocking=False):
            raise DeskWeaveError("RESOURCE_DENIED", "恢复登记事务尚未结束。")
        try:
            if self._lock is not None:
                self._lock.close()
                self._lock = None
        finally:
            self._busy.release()

    def _resolve(self, *, immediate=False):
        row, raw = self._pending
        identity = row["operationId"]
        actual = self.directory.read(self._name(identity), limit=MAX_FRAME)
        if actual == raw:
            self.directory.sync()
            self._remember(row, raw)
            if not immediate and _point(row) == records.QUEUED:
                # Admission returned without a confirmed receipt. No worker started.
                _move(row, "failed", code="PROCESS_INTERRUPTED")
                self._orphan = row
        elif _stamp(actual) != self._records.get(identity):
            raise _corrupt()
        self._pending = None
        return actual == raw

    def _write(self, row, check):
        identity = row["operationId"]
        name = self._name(identity)
        _validate(row, self._owner)
        raw = dumps({"restore": row, "checksum": digest(row)})

        @contextmanager
        def commit(_temporary):
            check()
            self._check_lock()
            prior = self.directory.read(name, limit=MAX_FRAME)
            if _stamp(prior) != self._records.get(identity):
                raise _corrupt()
            self._pending = row, raw
            yield

        try:
            self.directory.write(
                name,
                raw,
                limit=MAX_FRAME,
                exclusive=identity not in self._records,
                commit_guard=commit,
            )
        except Exception:
            if self._pending is not None:
                try:
                    if self._resolve(immediate=True):
                        return
                except Exception as error:
                    raise DeskWeaveError(
                        "STORAGE_ERROR", "恢复登记结果待核对。", retry="afterQuery"
                    ) from error
            raise
        self._remember(row, raw)
        self._pending = None

    def _read(self, identity):
        expected = self._records.get(identity)
        if expected is None:
            raise DeskWeaveError("RESOURCE_NOT_FOUND", "没有找到此恢复作业。")
        raw = self.directory.read(self._name(identity), limit=MAX_FRAME)
        if _stamp(raw) != expected:
            raise _corrupt()
        job = loads(raw)["restore"]
        if job["authorizationVersion"] != self._version:
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此恢复作业。")
        return job

    def _receipt(self, request_id):
        key = digest(request_id)
        identity = self._requests.get(key)
        if identity is None:
            return None
        row = self._read(identity)
        if key == row["request"]:
            return row, _RESTORE, row["payload"], records.accepted(identity)
        return row, records.CANCEL, _cancel_hash(identity), _snapshot(row, row["cancels"][key])

    def _replay(self, request_id, method, payload_hash):
        saved = self._receipt(request_id)
        if saved is None:
            return None
        if saved[1:3] != (method, payload_hash):
            raise _conflict()
        return saved[3]

    def replay(self, request_id, method, payload_hash):
        with self._access():
            return self._replay(request_id, method, payload_hash)

    def get(self, operation_id):
        with self._access():
            return _snapshot(self._read(operation_id))

    def status(self, request_id):
        with self._access():
            receipt = self._receipt(request_id)
            if receipt is None:
                state, identity, result = "notReceived", None, None
            else:
                row, _, _, result = receipt
                identity = row["operationId"]
                current = _point(row)[0]
                state = (
                    "uncertain"
                    if current == "uncertain"
                    else ("finished" if current in records.TERMINAL else "accepted")
                )
            return {
                "requestId": request_id,
                "operationId": identity,
                "state": state,
                "result": result,
            }

    def admit(self, request_id, payload_hash, operation_id, restore_id, selection_hash, *, check):
        with self._access():
            previous = self._replay(request_id, _RESTORE, payload_hash)
            if previous is not None:
                return previous
            if operation_id in self._records:
                raise _conflict()
            row = {
                "operationId": operation_id,
                "restoreId": restore_id,
                "owner": self._owner,
                "authorizationVersion": self._version,
                "selection": selection_hash,
                "request": digest(request_id),
                "payload": payload_hash,
                "publication": None,
                "directory": None,
                "events": [],
                "cancels": {},
            }
            _move(row, *records.QUEUED)
            self._write(row, check)
            return records.accepted(operation_id)

    def copying(self, operation_id, *, check):
        with self._access():
            row = self._read(operation_id)
            _move(row, *records.COPYING)
            self._write(row, check)

    def prepared(self, operation_id, publication, directory, *, check):
        with self._access():
            row = self._read(operation_id)
            _move(row, *records.PUBLISHING)
            row["publication"] = deepcopy(publication)
            row["directory"] = directory
            self._write(row, check)

    def cancel(self, operation_id, request_id, payload_hash, *, check):
        with self._access():
            if payload_hash != _cancel_hash(operation_id):
                raise _conflict()
            old = self._replay(request_id, records.CANCEL, payload_hash)
            if old is not None:
                return old
            row = self._read(operation_id)
            if _point(row)[0] in {"queued", "running"}:
                _move(row, "cancelling")
            # Leave capacity for the final cancellation or recovery event.
            if self._records[operation_id][0] > MAX_FRAME - 1024:
                raise DeskWeaveError("LIMIT_EXCEEDED", "该恢复作业的请求数量已满。")
            row["cancels"][digest(request_id)] = len(row["events"])
            self._write(row, check)
            return _snapshot(row)

    def verification(self, operation_id, selection_hash):
        with self._access():
            row = self._read(operation_id)
            if row["selection"] != selection_hash:
                raise DeskWeaveError("RESOURCE_DENIED", "恢复位置与原选择不符。")
            if _point(row)[0] != "uncertain":
                raise DeskWeaveError("REVISION_CONFLICT", "恢复作业未处于待核定状态。")
            return {"publication": row["publication"], "directory": row["directory"]}

    def finish(self, operation_id, outcome, *, check=lambda: None):
        with self._access():
            row = self._read(operation_id)
            current = _point(row)[0]
            if current in records.TERMINAL or current == "uncertain" and outcome is not None:
                return _snapshot(row)
            if outcome is None:
                _move(row, *records.PUBLISHED)
            elif current == "cancelling" or outcome == "CANCELLED":
                if current != "cancelling":
                    _move(row, "cancelling")
                _move(row, "cancelled", code="CANCELLED")
            elif outcome == "EFFECT_UNCERTAIN":
                _move(row, "uncertain", code=outcome)
            else:
                _move(row, "failed", code=outcome if outcome in _MESSAGES else "STORAGE_ERROR")
            self._write(row, check)
            return _snapshot(row)
