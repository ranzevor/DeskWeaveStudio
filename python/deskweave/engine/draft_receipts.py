"""Local document save observations and one host-driven receipt-only follow-up."""

from __future__ import annotations

import errno
import sqlite3
import threading
import time

from deskweave.adapters.receipts import find_receipt, replay_receipt
from deskweave.engine import draft_records as records
from deskweave.errors import DeskWeaveError
from deskweave.json import digest

_AUTH_ERRORS = {"ACCESS_DENIED", "RESOURCE_DENIED", "AUTHENTICATION_FAILED"}


def _native_error(error):
    if isinstance(error, OSError):
        return {"errno": error.errno} if type(error.errno) is int else {"category": "OSError"}
    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", None)
        return {"sqliteCode": code} if type(code) is int else {"category": "sqlite3.Error"}
    raise TypeError("native evidence requires an OS or SQLite exception")


def _native_label(native):
    if "errno" in native:
        return f"OSError（errno={native['errno']}）"
    if "sqliteCode" in native:
        return f"sqlite3.Error（sqliteCode={native['sqliteCode']}）"
    return native["category"]


def admission_failure(error):
    details = {
        "phase": "admission",
        "writeEvidence": "writeNotEntered",
        "receiptCheck": "admissionStopped",
        "receiptAction": "none",
        "failureCause": _storage_reason(error),
    }
    details["failureNative"] = _native_error(error)
    return DeskWeaveError(
        "STORAGE_UNAVAILABLE",
        _storage_message("草稿请求准备", details["failureCause"], details["failureNative"]),
        details={"draftWrite": details},
    )


def authorization_review_failure(error):
    native = _native_error(error)
    return DeskWeaveError(
        "STORAGE_UNAVAILABLE",
        _review_message("原草稿保存", native),
        details={
            "draftWrite": {
                "phase": "authorizationReview",
                "receiptCheck": "authorizationReviewStopped",
                "receiptAction": "none",
                "reviewNative": native,
            }
        },
    )


def sqlite_interrupted(error):
    code = getattr(error, "sqlite_errorcode", None)
    return (
        isinstance(error, sqlite3.Error)
        and type(code) is int
        and code & 0xFF == sqlite3.SQLITE_INTERRUPT
    )


def _storage_reason(error, *, reading=False):
    code = getattr(error, "sqlite_errorcode", None)
    numeric = code & 0xFF if isinstance(error, sqlite3.Error) and type(code) is int else None
    number = error.errno if isinstance(error, OSError) else None
    if numeric == sqlite3.SQLITE_BUSY:
        return "sqliteBusy"
    if numeric == sqlite3.SQLITE_LOCKED:
        return "sqliteLocked"
    if number == errno.ENOSPC or numeric == sqlite3.SQLITE_FULL:
        return "noSpace"
    if number in (errno.EACCES, errno.EPERM) or numeric == sqlite3.SQLITE_PERM:
        return "accessRestricted"
    if number == errno.EROFS or numeric == sqlite3.SQLITE_READONLY:
        return "readOnly"
    if number == errno.EIO or numeric == sqlite3.SQLITE_IOERR:
        return "ioError"
    return "storageReadError" if reading else "storageWriteError"


def _stop_reason(error):
    if isinstance(error, DeskWeaveError):
        if error.code in _AUTH_ERRORS:
            return "authorizationStopped"
        if error.code == "DEADLINE_EXCEEDED":
            return "deadlineStopped"
        if error.code == "WORKSPACE_CLOSED":
            return "workspaceClosed"
        if error.code == "REQUEST_CONFLICT":
            return "requestConflict"
        if error.code == "LIMIT_EXCEEDED":
            return "responseLimit"
        if error.code == "STORAGE_CORRUPT":
            return "invalidReceipt"
    return _storage_reason(error, reading=True)


_STORAGE_MESSAGES = {
    "noSpace": "存储空间不足，请释放工作空间所在磁盘的空间",
    "accessRestricted": "存储访问受限，请检查工作空间目录和文件的读取及写入权限",
    "readOnly": "文件系统返回只读错误",
    "sqliteBusy": "工作空间数据库正被占用",
    "sqliteLocked": "工作空间数据库存在锁争用",
    "ioError": "存储出现 I/O 错误",
}
_STAGE_NAMES = {
    "firstRead": "读取原回执和草稿代次",
    "validation": "校验草稿模型和依赖",
    "modelObject": "准备模型对象",
    "sourceObject": "准备原文对象",
    "diagnosticsObject": "准备诊断对象",
    "writeTransaction": "执行草稿独占事务",
    "commit": "提交草稿事务",
    "delivery": "交付草稿保存结果",
    "writeScopeExit": "原保存调用收尾",
}
_READ_MESSAGES = {
    "absent": "原请求键在已提交回执中查询为空",
    "matched": "原草稿回执匹配，确认原保存结果",
    "workspaceClosed": "原工作空间已关闭",
    "transactionStillActive": "原数据库连接仍有活动事务，原键读取因此停止",
    "invalidReceipt": "原回执内容不符合存储约定",
    "writeBudgetClosed": "原保存调用的事务与请求预算已结束",
    "deadlineStopped": "原回执读取达到请求期限",
    "responseLimit": "原回执超出本次读取结果预算",
    "requestConflict": "原请求键与提交内容冲突",
    "authorizationStopped": "当前文档授权核验拒绝本次读取",
    "authorizationRevoked": "原业务客户端授权已撤销",
    "documentClosed": "原文档已关闭",
    "sessionClosed": "原业务会话已关闭",
    "engineClosing": "Engine 已进入关闭流程",
    "registrationReleased": "原回执读取登记已释放",
    "registrationReplaced": "当前文档已登记另一回执读取",
    "callerScopeBlocked": "调用者处于外层事务或请求预算，本次读取要求独立执行",
    "hostThreadMismatch": "本次读取在与原宿主不同的线程请求执行",
}
_STOP_MESSAGES = {
    "DEADLINE_EXCEEDED": "原草稿保存请求达到处理期限。",
    "WORKSPACE_CLOSED": "原工作空间已关闭。",
    "STORAGE_CORRUPT": "草稿存储记录无效。",
    "STORAGE_UNAVAILABLE": "草稿保存调用返回 STORAGE_UNAVAILABLE。",
    "LIMIT_EXCEEDED": "原保存回执超出本次交付预算。",
}


def _storage_message(stage, cause, native):
    reason = _STORAGE_MESSAGES.get(cause)
    label = _native_label(native)
    if reason is None:
        return f"{stage}：发生 {label}。"
    return f"{stage}：{reason}；{label}。"


def _review_message(stage, native):
    return f"{stage}的文档授权复核调用发生 {_native_label(native)}。"


def _receipt_message(stage, state, native, service_code=None):
    if state == "authorizationReviewStopped":
        return _review_message(stage, native)
    parts = []
    if native:
        parts.append(_storage_message(stage, state, native))
    if service_code is not None:
        parts.append(f"{stage}：回执读取调用返回 {service_code}。")
    if state in _READ_MESSAGES:
        parts.append(f"{stage}：{_READ_MESSAGES[state]}。")
    if not parts:
        raise RuntimeError("receipt observation requires an actual result or error")
    return "".join(parts)


class DraftWriteAttempt:
    """Facts of a single authenticated draft.write, never an authority or write permit."""

    def __init__(self, doc, params, request_id):
        self.doc = doc
        self.request_id = request_id
        self.payload = digest(
            {"method": "draft.write", "params": params},
            checkpoint=doc.workspace.check_deadline,
        )
        self.phase = "firstRead"
        self.write_evidence = "writeNotEntered"
        self.receipt_check = None
        self.failure_cause = None
        self.failure_phase = None
        self.failure_native = {}
        self.completion_cause = None
        self.completion_phase = None
        self.completion_native = {}
        self.receipt_native = {}
        self.receipt_service_code = None
        self.saved = None
        self.handles = {}
        self.confirmed = False
        self.confirm_attempted = False
        self.matched_snapshot = None

    def before_commit(self):
        self.doc.workspace.check_deadline()
        if self.saved is not None:
            self.phase = "commit"
            self.write_evidence = "commitBoundaryReached"
            # Only reaching a physical commit can invalidate the earlier receipt miss.
            self.receipt_check = None
            self.receipt_native = {}
            self.receipt_service_code = None

    def _match(self, row, *, same_attempt=True):
        check = self.doc.workspace.check_deadline
        check()
        if row is None:
            self.receipt_check = "absent"
            return None
        if row["method"] != "draft.write" or row["payload_hash"] != self.payload:
            self.receipt_check = "requestConflict"
            replay_receipt(row, "draft.write", self.payload, check)
        if (
            row["subject_kind"],
            row["subject_id"],
            row["authorization_ref"],
            row["client_id"],
            row["authorization_version"],
        ) != (
            "draft",
            self.doc.workflow_id,
            self.doc.editor_id,
            self.doc.session.client_id,
            self.doc.session.authorization_version,
        ):
            raise records.denied()
        try:
            replay = replay_receipt(row, "draft.write", self.payload, check)
        except DeskWeaveError as error:
            if error.code == "INVALID_ARGUMENT":
                self.receipt_check = "invalidReceipt"
                raise DeskWeaveError("STORAGE_CORRUPT", "原草稿回执无效。") from error
            raise
        if type(replay) is not dict or type(replay.get("snapshot")) is not dict:
            self.receipt_check = "invalidReceipt"
            raise DeskWeaveError("STORAGE_CORRUPT", "原草稿回执无效。")
        result = records._receipt(self.doc, row)
        if same_attempt and self.saved is not None and replay != self.saved:
            self.receipt_check = "invalidReceipt"
            raise DeskWeaveError("STORAGE_CORRUPT", "原草稿回执与候选记录不一致。")
        self.receipt_check = "matched"
        self.matched_snapshot = result
        return result

    def _read(self, db=None, *, same_attempt=True):
        check = self.doc.workspace.check_deadline
        self.receipt_native = {}
        self.receipt_service_code = None
        try:
            check()
            if db is None:
                readable, row = self.doc.workspace._draft_receipt(
                    self.doc.session.client_id, self.request_id
                )
                if not readable:
                    self.receipt_check = "transactionStillActive"
                    return None
            else:
                self.doc.workspace._set_lock_wait(db)
                row = find_receipt(db, self.doc.session.client_id, self.request_id)
            return self._match(row, same_attempt=same_attempt)
        except (OSError, sqlite3.Error) as error:
            self.receipt_check = _stop_reason(error)
            self.receipt_native = _native_error(error)
            if sqlite_interrupted(error):
                raise
            check()
            return None
        except DeskWeaveError as error:
            self.receipt_check = _stop_reason(error)
            if self.receipt_check == "storageReadError":
                self.receipt_service_code = error.code
            raise

    def confirmed_commit(self, db):
        self.confirm_attempted = True
        self.confirmed = self._read(db) is not None
        return self.confirmed

    def lookup(self, *, same_attempt=True):
        """One ordinary SELECT on the existing idle connection, not another writer."""
        return self._read(same_attempt=same_attempt)

    def note_storage(self, error, *, finishing=False):
        if self.failure_cause is not None and finishing:
            self.completion_cause = _storage_reason(error)
            self.completion_phase = "writeScopeExit"
            self.completion_native = _native_error(error)
        else:
            self.failure_cause = _storage_reason(error)
            self.failure_phase = "writeScopeExit" if finishing else self.phase
            self.failure_native = _native_error(error)

    def storage_failure(self, error):
        self.note_storage(error)
        # Before any write transaction, a completed receipt miss is sufficient.
        if self.write_evidence == "writeNotEntered" and self.receipt_check == "absent":
            return None
        # confirm_commit may already have read the actual terminal receipt.
        if self.confirm_attempted:
            return self.matched_snapshot if self.confirmed else None
        if self.receipt_check == "matched":
            return self.matched_snapshot
        return self.lookup()

    def failure(self, error=None, *, follow=False):
        if error is not None and error.code in _AUTH_ERRORS:
            return DeskWeaveError(
                error.code,
                "当前文档授权不能继续核对草稿回执。",
                details={
                    "draftWrite": {
                        "phase": "authorization",
                        "receiptCheck": "authorizationStopped",
                        "receiptAction": "none",
                    }
                },
            )
        stopped = None
        if error is not None:
            stopped = {
                "DEADLINE_EXCEEDED": "deadlineStopped",
                "WORKSPACE_CLOSED": "workspaceClosed",
                "STORAGE_CORRUPT": "storageCorrupt",
                "LIMIT_EXCEEDED": "responseLimit",
            }.get(error.code)
        if stopped is not None and self.failure_cause is None:
            self.failure_cause = stopped
        if self.receipt_check is None:
            # This rendering happens only after the original operation's scope exits.
            # Its actual deadline/close/response stop takes precedence over scope exit.
            self.receipt_check = (
                stopped
                if stopped in {"deadlineStopped", "workspaceClosed", "responseLimit"}
                else "writeBudgetClosed"
            )
        elif self.receipt_check == "storageReadError" and stopped == "deadlineStopped":
            self.receipt_check = stopped

        messages = []
        if self.failure_native:
            messages.append(
                _storage_message(
                    _STAGE_NAMES[self.failure_phase], self.failure_cause, self.failure_native
                )
            )
        if self.completion_native:
            messages.append(
                _storage_message(
                    _STAGE_NAMES[self.completion_phase],
                    self.completion_cause,
                    self.completion_native,
                )
            )
        # Only an authoritative miss reports that this request did not commit.
        if self.receipt_check == "absent":
            messages.append("原请求的事务未提交，当前编辑继续保留。")
        elif self.write_evidence == "commitReturned":
            messages.append("草稿事务已提交，保存回复交付阶段发生错误。")
        if self.receipt_check != "absent":
            messages.append(
                _receipt_message(
                    "原保存调用内回执核对",
                    self.receipt_check,
                    self.receipt_native,
                    self.receipt_service_code,
                )
            )
        code = "STORAGE_UNAVAILABLE" if error is None else error.code
        if error is not None:
            messages.append(_STOP_MESSAGES[code])
        message = "".join(messages)
        details = {
            "phase": self.phase,
            "writeEvidence": self.write_evidence,
            "receiptCheck": self.receipt_check,
            "receiptAction": "verifyOriginal" if follow else "none",
        }
        if self.failure_cause is not None:
            details["failureCause"] = self.failure_cause
        if self.failure_native:
            details["failurePhase"] = self.failure_phase
            details["failureNative"] = self.failure_native
        if self.completion_cause is not None:
            details["completionCause"] = self.completion_cause
        if self.completion_native:
            details["completionPhase"] = self.completion_phase
            details["completionNative"] = self.completion_native
        if stopped is not None:
            details["stopCause"] = stopped
        if self.receipt_native:
            details["receiptNative"] = self.receipt_native
        if self.receipt_service_code is not None:
            details["receiptServiceCode"] = self.receipt_service_code
        return DeskWeaveError(code, message, details={"draftWrite": details})

    def needs_read(self):
        return self.receipt_check not in {
            "absent",
            "authorizationStopped",
            "invalidReceipt",
            "requestConflict",
            "workspaceClosed",
        }


class DraftReceiptRead:
    """A same-thread embedded Host continuation with an independent read deadline."""

    def __init__(self, doc, budget_ms):
        self.doc = doc
        self.budget = budget_ms / 1000
        self.thread = threading.get_ident()
        self.started = None
        self.wall_started = None
        self.attempt = None
        self.cancelled = threading.Event()
        self._stop_lock = threading.Lock()
        self._terminal_reason = None

    def cancel(self, reason):
        if self.attempt is not None and self.elapsed() >= self.budget:
            reason = "deadlineStopped"
        with self._stop_lock:
            if self._terminal_reason is None:
                self._terminal_reason = reason
                self.cancelled.set()

    def stopped(self):
        with self._stop_lock:
            return self._terminal_reason

    def elapsed(self):
        return max(self.doc.engine.monotonic() - self.started, time.monotonic() - self.wall_started)

    def accept(self, attempt):
        engine = self.doc.engine
        if (
            threading.get_ident() != self.thread
            or attempt.doc is not self.doc
            or self.doc not in engine._documents
            or engine._sessions.get(self.doc.session.id) is not self.doc.session
            or engine._draining
        ):
            return False
        old = engine._draft_receipts.get(self.doc)
        if old is not None:
            if old.active():
                return False
            old.cancel("deadlineStopped")
        self.started = engine.monotonic()
        self.wall_started = time.monotonic()
        # Across the write reply retain identity and observations only.
        # Unpublished resource handles and a transient candidate cannot
        # become resources of the later read.
        attempt.saved = None
        attempt.handles = {}
        attempt.matched_snapshot = None
        self.attempt = attempt
        engine._draft_receipts[self.doc] = self
        engine._refresh_draft_receipt_work()
        return True

    def active(self):
        return (
            self.attempt is not None
            and not self.cancelled.is_set()
            and self.elapsed() < self.budget
        )

    def acquire(self, lock):
        left = self.budget - self.elapsed()
        if left <= 0 or not lock.acquire(timeout=left):
            raise DeskWeaveError("DEADLINE_EXCEEDED", "草稿回执核对超时。")
        if self.elapsed() >= self.budget:
            lock.release()
            raise DeskWeaveError("DEADLINE_EXCEEDED", "草稿回执核对超时。")

    def finish(self):
        self.cancel("consumerReleased")
        engine = self.doc.engine
        # The deadline also bounds admission-lock waiting; do not wait again
        # simply to remove an expired bookkeeping entry.
        if engine._mutex.acquire(blocking=False):
            try:
                if engine._draft_receipts.get(self.doc) is self:
                    del engine._draft_receipts[self.doc]
                engine._refresh_draft_receipt_work()
            finally:
                engine._mutex.release()

    def resolve(self, verify):
        attempt = self.attempt
        # Receipt errors describe this independent read only, including a stop
        # before locking. Replacing the dict preserves the original reply.
        attempt.receipt_native = {}
        attempt.receipt_service_code = None
        if threading.get_ident() != self.thread:
            self.cancel("hostThreadMismatch")
            self.finish()
            return self._result("hostThreadMismatch", None, native=False)
        doc = self.doc
        result = None
        try:
            if (stopped := self.stopped()) is not None:
                return self._result(stopped, None, native=False)
            self.acquire(doc.engine._mutex)
            try:
                if (stopped := self.stopped()) is not None:
                    return self._result(stopped, None, native=False)
                current = doc.engine._draft_receipts.get(doc)
                if current is not self:
                    self.cancel(
                        "registrationReleased" if current is None else "registrationReplaced"
                    )
                    return self._result(self.stopped(), None, native=False)
                if doc.engine._draining:
                    self.cancel("engineClosing")
                    return self._result(self.stopped(), None, native=False)
                with doc.workspace._bounded_lock(self.acquire):
                    try:
                        doc.workspace.require_independent()
                    except DeskWeaveError as error:
                        if error.code != "RESOURCE_DENIED":
                            raise
                        self.cancel("callerScopeBlocked")
                        return self._result(self.stopped(), None, native=False)
                    with doc._operation(deadline=self.budget, clock=self.elapsed):
                        # A later, explicitly authorized same-key call may
                        # have completed the original logical request. Match
                        # the persisted identity and payload, not unstored
                        # resource descriptions from the failed attempt.
                        result = attempt.lookup(same_attempt=False)
                        verify(self._result(attempt.receipt_check, result))
                    try:
                        doc._check()
                    except (OSError, sqlite3.Error) as review_error:
                        if (stopped := self.stopped()) is not None:
                            return self._result(stopped, None, native=False)
                        attempt.receipt_check = "authorizationReviewStopped"
                        attempt.receipt_native = _native_error(review_error)
                        attempt.receipt_service_code = None
                        return self._result(attempt.receipt_check, None)
                    if self.elapsed() >= self.budget:
                        raise DeskWeaveError("DEADLINE_EXCEEDED", "草稿回执核对超时。")
            finally:
                doc.engine._mutex.release()
        except (DeskWeaveError, OSError, sqlite3.Error) as error:
            stopped = self.stopped()
            if stopped is not None:
                attempt.receipt_check = stopped
                attempt.receipt_native = {}
                attempt.receipt_service_code = None
            else:
                attempt.receipt_check = _stop_reason(error)
                if isinstance(error, (OSError, sqlite3.Error)):
                    attempt.receipt_native = _native_error(error)
                elif error.code in _AUTH_ERRORS:
                    attempt.receipt_native = {}
                    attempt.receipt_service_code = None
                elif attempt.receipt_check == "storageReadError":
                    attempt.receipt_service_code = error.code
            result = None
        finally:
            self.finish()
        return self._result(attempt.receipt_check, result)

    def _result(self, state, snapshot, *, native=True):
        evidence = self.attempt.receipt_native if native else {}
        service_code = self.attempt.receipt_service_code if native else None
        value = {
            "requestId": self.attempt.request_id,
            "receiptCheck": state,
            "snapshot": snapshot,
            "message": _receipt_message("独立原回执读取", state, evidence, service_code),
        }
        if evidence:
            value["nativeError"] = evidence
        if service_code is not None:
            value["serviceErrorCode"] = service_code
        return value
