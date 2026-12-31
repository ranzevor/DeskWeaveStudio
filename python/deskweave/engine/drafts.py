"""Local Host document windows. Draft rights never enter the general method router."""

from __future__ import annotations

import math
import secrets
import sqlite3
import uuid
from contextlib import contextmanager

from deskweave.adapters.content import LIFETIME
from deskweave.adapters.draft_storage import draft_summary
from deskweave.adapters.workspace import utc_time
from deskweave.contracts import method_schema, validate
from deskweave.engine import draft_receipts as receipt_checks
from deskweave.engine import draft_records as records
from deskweave.engine.draft_content import MAX_CHUNK, DraftContent
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, dumps, loads

_METHODS = {"draft.read", "draft.write", "draft.discard", "request.status"}
_FIELDS = (
    ("sourceResource", "source_hash"),
    ("lastValidModelResource", "model_hash"),
    ("diagnosticsResource", "diagnostics_hash"),
)


def _authorize(engine, session, workflow_id, revalidate):
    if (
        engine._sessions.get(session.id) is not session
        or not session.local
        or "workflow.write" not in session.permissions
        or engine._draining
    ):
        raise records.denied()
    engine._authorize_workflow(session, workflow_id)
    session.revalidate()
    if revalidate is not None:
        try:
            revalidate()
        except Exception:
            raise records.denied() from None
    if engine._sessions.get(session.id) is not session or engine._draining:
        raise records.denied()


def open_document(
    engine, session, workflow_id, *, editor_id=None, read_only=False, revalidate=None
):
    if (
        type(workflow_id) is not str
        or not 1 <= len(workflow_id) <= 256
        or (
            editor_id is not None and (type(editor_id) is not str or not 1 <= len(editor_id) <= 256)
        )
        or type(read_only) is not bool
    ):
        raise DeskWeaveError("INVALID_ARGUMENT", "文档或编辑窗口标识无效。")
    engine.workspace.require_independent()
    with engine._mutex:

        def check():
            _authorize(engine, session, workflow_id, revalidate)

        check()
        key = workflow_id, editor_id if editor_id is not None else uuid.uuid4().hex
        with engine.workspace.transaction(isolated=True, authorize=check) as db:
            existing = records.branch(db, session, key)
            if (editor_id is None) != (existing is None):
                raise records.denied()
            if db.execute(
                "SELECT 1 FROM draft_tombstone WHERE workflow_id=? AND editor_id=?", key
            ).fetchone():
                raise records.denied()
        if not read_only and any(
            other.key == key and not other.read_only for other in engine._documents
        ):
            raise DeskWeaveError("WORKSPACE_BUSY", "已有窗口正在编辑这份草稿。")
        doc = DocumentSession(engine, session, key, read_only, revalidate)
        engine._documents.add(doc)
        return doc


class DocumentSession:
    """A single registered window generation; closing it revokes all its handles."""

    def __init__(self, engine, session, key, read_only, revalidate):
        self.engine, self.workspace = engine, engine.workspace
        self._session, self._key = session, key
        self._read_only, self._revalidate = read_only, revalidate
        self.uploads = DraftContent(engine.clock, engine.monotonic)
        self._handles = {}
        self._pages = {}
        self._busy = False

    @property
    def session(self):
        return self._session

    @property
    def key(self):
        return self._key

    @property
    def workflow_id(self):
        return self._key[0]

    @property
    def editor_id(self):
        return self._key[1]

    @property
    def read_only(self):
        return self._read_only

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self):
        with self.engine._mutex:
            self.engine._documents.discard(self)
            followup = self.engine._draft_receipts.pop(self, None)
            if followup is not None:
                followup.cancel("documentClosed")
                self.engine._refresh_draft_receipt_work()
            self.uploads.close()
            self._handles.clear()
            self._pages.clear()

    def _check(self):
        if self not in self.engine._documents:
            raise records.denied()
        _authorize(self.engine, self.session, self.workflow_id, self._revalidate)
        if self not in self.engine._documents:
            raise records.denied()

    @contextmanager
    def _operation(self, *, writing=False, deadline=None, clock=None):
        self.workspace.require_independent()
        with self.engine._mutex:
            if self._busy or (writing and self.read_only):
                raise records.denied()
            self._busy = True
            try:
                self._check()
                self._expire()
                with self.workspace.budget(
                    deadline,
                    self.engine.monotonic if clock is None else clock,
                    authorize=self._check,
                ):
                    yield
                    self.workspace.check_deadline()
            finally:
                self._busy = False

    def begin(self, role, length, sha256):
        with self._operation(writing=True):
            return self.uploads.begin(role, length, sha256)

    def write(self, upload_id, offset, data):
        with self._operation(writing=True):
            self.uploads.write(upload_id, offset, data)

    def seal(self, upload_id):
        with self._operation(writing=True):
            return self.uploads.seal(upload_id, self.workspace.check_deadline)

    def discard_upload(self, upload_id):
        with self._operation(writing=True):
            self.uploads.discard(upload_id)

    def _expire(self):
        now, mono = self.engine.clock(), self.engine.monotonic()
        for cache in (self._handles, self._pages):
            for token, entry in tuple(cache.items()):
                if now >= entry[-2] or mono >= entry[-1]:
                    del cache[token]

    def snapshot(self, row, *, for_read=False):
        value = draft_summary(row)
        for field in ("sourceHash", "modelHash", "diagnosticsHash"):
            del value[field]
        diagnostics = self.workspace._read_object(row["diagnostics_hash"])
        if for_read and type(diagnostics) is not list:
            raise DeskWeaveError("STORAGE_CORRUPT", "已存草稿诊断内容不是数组，已停止读取。")
        value.update(diagnosticCount=len(diagnostics), diagnostics=diagnostics[:100])
        handles = {}
        expires = math.floor(self.engine.clock() + LIFETIME)
        deadline = self.engine.monotonic() + LIFETIME
        for field, column in _FIELDS:
            identity = row[column]
            if identity is None or (column == "diagnostics_hash" and len(diagnostics) <= 100):
                value[field] = None
                continue
            data = self.workspace._read_bytes(identity)
            token = secrets.token_urlsafe(24)
            value[field] = {
                "resourceId": token,
                "mediaType": "text/plain; charset=utf-8"
                if column == "source_hash"
                else "application/json",
                "sha256": identity,
                "length": len(data),
                "expiresAt": utc_time(expires),
            }
            handles[token] = (
                row["editor_id"],
                row["edit_version"],
                column,
                identity,
                expires,
                deadline,
            )
        return value, handles

    def read(self, resource_id, offset=0, length=MAX_CHUNK):
        if (
            type(offset) is not int
            or offset < 0
            or type(length) is not int
            or not 1 <= length <= MAX_CHUNK
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "草稿读取区间无效。")
        with self._operation():
            entry = self._handles.get(resource_id) if type(resource_id) is str else None
            if entry is None:
                raise DeskWeaveError("RESOURCE_NOT_FOUND", "草稿资源已过期或不属于当前窗口。")
            editor, version, column, identity, _, _ = entry
            with self.workspace.transaction(isolated=True) as db:
                row = records.branch(db, self.session, (self.workflow_id, editor))
                if row is None or row["edit_version"] != version or row[column] != identity:
                    raise DeskWeaveError("RESOURCE_NOT_FOUND", "草稿已更新或已丢弃。")
                if column == "model_hash":
                    records.check_references(self, db, row)
                data = self.workspace._read_bytes(identity)
                if offset > len(data):
                    raise DeskWeaveError("INVALID_ARGUMENT", "读取位置超出草稿范围。")
            self._expire()
            if resource_id not in self._handles:
                raise DeskWeaveError("RESOURCE_NOT_FOUND", "草稿资源已过期。")
            return data[offset : offset + length]

    def _read_page(self, params, header, frame_limit, response):
        cursor, editor, size = params["cursor"], params["editorId"], int(params["pageSize"])
        after = ""
        if cursor is not None:
            saved = self._pages.get(cursor)
            if saved is None:
                raise DeskWeaveError("CURSOR_EXPIRED", "草稿列表已过期，请重新读取。")
            if saved[:2] != (editor, size):
                raise DeskWeaveError("INVALID_ARGUMENT", "草稿分页条件与首次读取不一致。")
            after = saved[2]

        result, handles = [], {}
        marker = secrets.token_urlsafe(24)
        # Account for the actual UTF-8 envelope, separators and optional
        # continuation token, validating the assembled page just once.
        base = {**header, "ok": True, "result": {"items": [], "nextCursor": None}}
        remaining = frame_limit - len(dumps(base))
        marker_bytes = len(dumps(marker)) - len(b"null")
        with self.workspace.transaction(isolated=True) as db:
            args = records.access(self.session) | {
                "workflow": self.workflow_id,
                "editor": editor,
                "after": after,
                "limit": size + 1,
            }
            rows = db.execute(
                "SELECT d.* FROM draft d WHERE workflow_id=:workflow "
                "AND owner_principal=:draft_owner AND authorization_version=:generation "
                "AND editor_id>:after "
                "AND (:editor IS NULL OR editor_id=:editor) AND (:editor IS NOT NULL OR ("
                + records.VISIBLE
                + ")) ORDER BY editor_id LIMIT :limit",
                args,
            ).fetchall()
            for index, row in enumerate(rows[:size]):
                if editor is not None:
                    records.check_references(self, db, row)
                value, issued = self.snapshot(row, for_read=True)
                cost = len(dumps(value, checkpoint=self.workspace.check_deadline)) + bool(result)
                if cost + (marker_bytes if index + 1 < len(rows) else 0) > remaining:
                    if not result:
                        raise DeskWeaveError("LIMIT_EXCEEDED", "单份草稿摘要超过连接帧上限。")
                    break
                result.append(value)
                handles.update(issued)
                remaining -= cost

        if len(result) < len(rows):
            self._pages[marker] = (
                editor,
                size,
                result[-1]["editorId"],
                self.engine.clock() + 300,
                self.engine.monotonic() + 300,
            )
        else:
            marker = None
        return response({"items": result, "nextCursor": marker}), handles

    def _message(self, method, params, request_id, deadline_ms):
        return {
            "protocolVersion": "1.0",
            "kind": "request",
            "id": request_id,
            "workspace": self.workspace.id,
            "session": self.session.id,
            "method": method,
            "params": params,
            "deadlineMs": deadline_ms,
        }

    def call(self, method, params, *, request_id, deadline_ms=30000):
        return self.dispatch(self._message(method, params, request_id, deadline_ms))

    def save_draft(self, params, *, request_id, deadline_ms=30000, receipt_deadline_ms=2000):
        """The trusted Host consumes the write reply, then any admitted read, on its own thread."""
        if type(receipt_deadline_ms) is not int or not 1 <= receipt_deadline_ms <= 2000:
            raise ValueError("草稿回执读取预算应为 1 到 2000 毫秒。")
        followup = receipt_checks.DraftReceiptRead(self, receipt_deadline_ms)

        def verify(value):
            check = self.workspace.check_deadline
            try:
                validate("urn:deskweave:draft:1#/$defs/receiptObservation", value, checkpoint=check)
            except DeskWeaveError as error:
                if error.code == "INVALID_ARGUMENT":
                    raise DeskWeaveError("STORAGE_CORRUPT", "原草稿回执无效。") from error
                raise
            dumps(value, max_bytes=MAX_FRAME, checkpoint=check)

        try:
            reply = self.dispatch(
                self._message("draft.write", params, request_id, deadline_ms),
                _draft_followup=followup,
            )
            yield {"kind": "write", "reply": reply}
            if followup.attempt is not None:
                yield {"kind": "receipt", "observation": followup.resolve(verify)}
        finally:
            followup.finish()

    def _draft_error(self, header, attempt, error, followup):
        if attempt is not None and (
            error is None
            or error.code
            in {
                "STORAGE_UNAVAILABLE",
                "STORAGE_CORRUPT",
                "DEADLINE_EXCEEDED",
                "WORKSPACE_CLOSED",
                "ACCESS_DENIED",
                "RESOURCE_DENIED",
                "AUTHENTICATION_FAILED",
            }
            or (
                error.code == "LIMIT_EXCEEDED"
                and (
                    attempt.receipt_check == "matched" or attempt.write_evidence == "commitReturned"
                )
            )
        ):
            # Establish the actual stopped fact before deciding whether a new
            # authorized read can be handed to the active embedded controller.
            rendered = attempt.failure(error)
            if (
                followup is not None
                and attempt.needs_read()
                and (error is None or error.code in {"STORAGE_UNAVAILABLE", "DEADLINE_EXCEEDED"})
            ):
                planned = attempt.failure(error, follow=True)
                validate(
                    "urn:deskweave:draft:1#/$defs/writeFailureDetails",
                    planned.details["draftWrite"],
                )
                if followup.accept(attempt):
                    rendered = planned
            validate(
                "urn:deskweave:draft:1#/$defs/writeFailureDetails", rendered.details["draftWrite"]
            )
            error = rendered
        elif error is None:
            raise RuntimeError("draft.write storage failure requires an authenticated attempt")
        elif error.retry != "never":
            error = DeskWeaveError(error.code, str(error), details=error.details)
        return {**header, "ok": False, "error": error.as_dict()}

    def _draft_write(self, message, header, deadline, frame_limit, followup):
        # Match the existing independent-operation check before acquiring the
        # Engine lock. The extra reentrant scope covers final handle delivery
        # and admission (not execution) of a subsequent receipt-only read.
        attempt = None
        try:
            self.workspace.require_independent()
            with self.engine._mutex:
                reply, handles = None, {}
                try:
                    with self._operation(writing=True, deadline=deadline):
                        params = message["params"]
                        check = self.workspace.check_deadline
                        validate(method_schema("draft.write", "params"), params, checkpoint=check)
                        if (
                            params["workflowId"] != self.workflow_id
                            or params["editorId"] != self.editor_id
                        ):
                            raise records.denied()
                        attempt = receipt_checks.DraftWriteAttempt(self, params, message["id"])

                        def response(result):
                            check()
                            try:
                                validate(
                                    method_schema("draft.write", "result"),
                                    result,
                                    checkpoint=check,
                                )
                            except DeskWeaveError as error:
                                if (
                                    error.code == "INVALID_ARGUMENT"
                                    and result is attempt.matched_snapshot
                                ):
                                    attempt.receipt_check = "invalidReceipt"
                                    raise DeskWeaveError(
                                        "STORAGE_CORRUPT", "原草稿回执无效。"
                                    ) from error
                                raise
                            answer = {**header, "ok": True, "result": result}
                            dumps(answer, max_bytes=frame_limit, checkpoint=check)
                            return answer

                        try:
                            reply, handles = records.modify(
                                self,
                                "draft.write",
                                params,
                                message["id"],
                                response,
                                attempt=attempt,
                            )
                        except (OSError, sqlite3.Error) as error:
                            attempt.note_storage(error)
                            if receipt_checks.sqlite_interrupted(error):
                                # Let the original workspace budget translate its
                                # own interrupted authorization/deadline check.
                                raise
                            check()
                            result = attempt.storage_failure(error)
                            if result is not None:
                                reply = response(result)
                                handles = attempt.handles if attempt.saved is not None else {}
                        if reply is not None:
                            attempt.phase = "delivery"
                    # _operation has finished its final budget/auth check. Do
                    # not install prepared handles if that scope failed.
                    try:
                        self._check()
                    except (OSError, sqlite3.Error) as error:
                        return self._draft_error(
                            header, None, receipt_checks.authorization_review_failure(error), None
                        )
                    if self.engine.monotonic() >= deadline:
                        raise DeskWeaveError("DEADLINE_EXCEEDED", "请求处理超时。")
                    if reply is not None:
                        self._handles.update(handles)
                        return reply
                    return self._draft_error(header, attempt, None, followup)
                except DeskWeaveError as error:
                    return self._draft_error(header, attempt, error, followup)
                except (OSError, sqlite3.Error) as error:
                    # The old budget may already be closed. No new lookup is
                    # made here; only the actual Host continuation can read.
                    if attempt is None:
                        return self._draft_error(
                            header, None, receipt_checks.admission_failure(error), None
                        )
                    attempt.note_storage(error, finishing=True)
                    try:
                        self._check()
                        if self.engine.monotonic() >= deadline:
                            raise DeskWeaveError("DEADLINE_EXCEEDED", "请求处理超时。")
                    except DeskWeaveError as stopped:
                        return self._draft_error(header, attempt, stopped, followup)
                    except (OSError, sqlite3.Error) as review_error:
                        return self._draft_error(
                            header,
                            None,
                            receipt_checks.authorization_review_failure(review_error),
                            None,
                        )
                    return self._draft_error(header, attempt, None, followup)
        except DeskWeaveError as error:
            return self._draft_error(header, attempt, error, None)
        except (OSError, sqlite3.Error) as error:
            # An independent-operation admission check can fail before the
            # write has an authenticated attempt. No receipt may be read here.
            stopped = (
                receipt_checks.admission_failure(error) if attempt is None else records.denied()
            )
            return self._draft_error(header, None, stopped, None)

    def dispatch(self, request, *, max_frame_bytes=MAX_FRAME, _draft_followup=None):
        if type(max_frame_bytes) is not int or not 1024 <= max_frame_bytes <= MAX_FRAME:
            raise ValueError("连接帧上限无效。")
        started = self.engine.monotonic()
        key = request.get("id") if type(request) is dict else None
        if (
            type(key) is not str
            or not 1 <= len(key) <= 128
            or any(0xD800 <= ord(c) <= 0xDFFF for c in key)
        ):
            key = "invalid"
        header = {"protocolVersion": "1.0", "kind": "response", "replyTo": key}
        try:
            message = loads(dumps(request, max_bytes=max_frame_bytes), max_bytes=max_frame_bytes)
            validate("urn:deskweave:message:1#/$defs/requestEnvelope", message)
            if message["workspace"] != self.workspace.id or message["session"] != self.session.id:
                raise records.denied()
            method = message["method"]
            if method not in _METHODS:
                raise DeskWeaveError("METHOD_UNAVAILABLE", "文档连接不接受此方法。")
            deadline = started + message["deadlineMs"] / 1000
            if method == "draft.write":
                return self._draft_write(
                    message, header, deadline, max_frame_bytes, _draft_followup
                )
            with self._operation(deadline=deadline):
                params = message["params"]
                check = self.workspace.check_deadline
                validate(method_schema(method, "params"), params, checkpoint=check)
                if method != "request.status" and params["workflowId"] != self.workflow_id:
                    raise records.denied()

                def response(result):
                    check()
                    validate(method_schema(method, "result"), result, checkpoint=check)
                    reply = {**header, "ok": True, "result": result}
                    dumps(reply, max_bytes=max_frame_bytes, checkpoint=check)
                    return reply

                if method == "request.status":
                    return response(records.status(self, params["requestId"]))
                if method == "draft.read":
                    reply, handles = self._read_page(params, header, max_frame_bytes, response)
                else:
                    reply, handles = records.modify(self, method, params, key, response)
                    if method == "draft.discard" and reply["result"]["discarded"]:
                        self.uploads.close()
                check()
                self._handles.update(handles)
                return reply
        except DeskWeaveError as error:
            return {**header, "ok": False, "error": error.as_dict()}
        except (OSError, sqlite3.Error):
            error = DeskWeaveError("STORAGE_UNAVAILABLE", "无法访问草稿存储。", retry="afterQuery")
            return {**header, "ok": False, "error": error.as_dict()}
