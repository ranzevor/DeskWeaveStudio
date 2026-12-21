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
    def _operation(self, *, writing=False, deadline=None):
        self.workspace.require_independent()
        with self.engine._mutex:
            if self._busy or (writing and self.read_only):
                raise records.denied()
            self._busy = True
            try:
                self._check()
                self._expire()
                with self.workspace.budget(deadline, self.engine.monotonic, authorize=self._check):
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

    def snapshot(self, row):
        value = draft_summary(row)
        for field in ("sourceHash", "modelHash", "diagnosticsHash"):
            del value[field]
        diagnostics = self.workspace._read_object(row["diagnostics_hash"])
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
                value, issued = self.snapshot(row)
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

    def call(self, method, params, *, request_id, deadline_ms=30000):
        return self.dispatch(
            {
                "protocolVersion": "1.0",
                "kind": "request",
                "id": request_id,
                "workspace": self.workspace.id,
                "session": self.session.id,
                "method": method,
                "params": params,
                "deadlineMs": deadline_ms,
            }
        )

    def dispatch(self, request, *, max_frame_bytes=MAX_FRAME):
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
                    try:
                        reply, handles = records.modify(self, method, params, key, response)
                    except sqlite3.Error as error:
                        code = getattr(error, "sqlite_errorcode", None)
                        if (
                            method == "draft.write"
                            and type(code) is int
                            and (code & 0xFF) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                        ):
                            check()
                            raise DeskWeaveError(
                                "STORAGE_UNAVAILABLE",
                                "工作空间数据库正被占用。请先查询原草稿保存请求的结果。",
                                retry="afterQuery",
                            ) from error
                        raise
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
