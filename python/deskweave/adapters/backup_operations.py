"""Atomic state, event and modifying-command receipts for workspace backups."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager

from deskweave.adapters import operation_records as records
from deskweave.adapters.receipts import find_receipt, write_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, loads


def _select(db, identity):
    return db.execute("SELECT * FROM operation WHERE id=?", (identity,)).fetchone()


def _event(db, identity, version):
    return db.execute(
        "SELECT * FROM object_event WHERE scope='operation' AND object_id=? AND seq=?",
        (identity, version),
    ).fetchone()


def can_read(row, session):
    return (
        row["method"] == records.BACKUP
        and session.local
        and "workspace.manage" in session.permissions
        and session.client_id == row["owner_client_id"] == row["authorization_ref"]
        and session.authorization_version == row["authorization_version"]
    )


def _require(row, session):
    session.revalidate()
    if not can_read(row, session):
        raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此备份作业。")


def request_hash(method, params):
    return digest({"method": method, "params": params})


class OperationStore:
    method = records.BACKUP
    isolate_writes = False

    def __init__(self, workspace):
        self.workspace = workspace

    def _change(self):
        return _Change(self)

    @contextmanager
    def write(self, *, authorize=None, budget=None, before_commit=None):
        self.workspace.require_independent(allow_budget=True)
        tx = self._change()
        with self.workspace.transaction(
            authorize=authorize,
            isolated=self.isolate_writes,
            confirm_commit=tx.confirm_commit,
            before_commit=before_commit,
            deadline=None if budget is None else budget.deadline,
            acquire=None if budget is None else budget.acquire,
        ) as db:
            tx.db = db
            yield tx

    def _authorize(self, row, session):
        _require(row, session)

    def _read_query_record(self, identity, role):
        data = self.workspace._read_bytes(identity)
        callback_error = None

        def checkpoint():
            nonlocal callback_error
            try:
                self.workspace.check_deadline()
            except BaseException as error:
                callback_error = error
                raise

        try:
            return loads(data, max_bytes=33_554_432, checkpoint=checkpoint)
        except DeskWeaveError as error:
            if callback_error is not None:
                raise
            if error.code == "INVALID_ARGUMENT":
                message = f"已存备份作业{role}不符合工作空间 JSON 格式。"
            elif error.code == "LIMIT_EXCEEDED":
                message = f"已存备份作业{role}超过工作空间 JSON 大小限制。"
            else:
                raise
            raise DeskWeaveError("STORAGE_CORRUPT", message) from error

    def read(self, db, identity, session=None, *, query=False):
        row = _select(db, identity)
        if row is None or row["method"] != self.method:
            raise DeskWeaveError("RESOURCE_NOT_FOUND", "没有找到此作业。")
        if session is not None:
            self._authorize(row, session)
        if row["workspace_id"] != self.workspace.id:
            raise records.corrupt()
        entry = _event(db, identity, row["state_version"])
        if entry is None:
            raise records.corrupt()
        if query:
            item = self._read_query_record(entry["payload_hash"], "状态事件")
        else:
            item = self.workspace._read_object(entry["payload_hash"])
        if item != records.event(row) or type(item["stateVersion"]) is not int:
            raise records.corrupt()
        return dict(row)

    def get(self, identity, session=None):
        with self.workspace.transaction() as db:
            return self.read(db, identity, session)

    def query_get(self, identity, session):
        with self.workspace.transaction() as db:
            return self.read(db, identity, session, query=True)

    def point(self, row):
        return records.read_point(row, self.workspace._read_object, self.workspace.check_deadline)

    def snapshot(self, row):
        return records.snapshot(row, self.workspace._read_object, self.workspace.check_deadline)

    def query_snapshot(self, row):
        return records.snapshot(
            row,
            self.workspace._read_object,
            self.workspace.check_deadline,
            read_record=self._read_query_record,
        )

    def _receipt(self, db, session, receipt):
        row = self.read(db, receipt["subject_id"], session)
        value = records.validate_receipt(receipt, row, self.workspace.check_deadline)
        if receipt["method"] == records.CANCEL:
            if value["state"] == row["state"]:
                if value != self.snapshot(row):
                    raise records.corrupt()
            else:
                previous = {"cancelled": "cancelling", "succeeded": "uncertain"}.get(row["state"])
                if value["state"] != previous:
                    raise records.corrupt()
                prior = _event(db, row["id"], row["state_version"] - 1)
                if prior is None:
                    raise records.corrupt()
                expected = records.event(
                    {
                        **row,
                        "state": previous,
                        "state_version": row["state_version"] - 1,
                        "effect_stage": "publishing"
                        if previous == "uncertain"
                        else row["effect_stage"],
                    }
                )
                if self.workspace._read_object(prior["payload_hash"]) != expected:
                    raise records.corrupt()
        return row, value

    def replay(self, db, session, request_id, method, payload_hash):
        receipt = find_receipt(db, session.client_id, request_id)
        if receipt is None:
            return None
        if (receipt["method"], receipt["payload_hash"]) != (method, payload_hash):
            raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")
        return self._receipt(db, session, receipt)[1]

    def status(self, session, receipt):
        with self.workspace.transaction() as db:
            row, result = self._receipt(db, session, receipt)
        if row["state"] == "uncertain":
            state = "uncertain"
        elif row["state"] in records.TERMINAL:
            state = "finished"
        else:
            state = "accepted"
        return {
            "requestId": receipt["request_id"],
            "operationId": row["id"],
            "state": state,
            "result": result,
        }

    def unfinished(self):
        with self.workspace.transaction() as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT id FROM operation WHERE method=? AND state IN "
                    "('queued','running','cancelling')",
                    (self.method,),
                )
            ]


class _Change:
    def __init__(self, store):
        self.store = store
        self.workspace = store.workspace
        self.db = None
        self.operation = self.event = self.command = None
        self.unknown = False

    def confirm_commit(self, db):
        # An unreadable acknowledgement is not proof of rollback. Retry only
        # the read, and leave the caller a way to fence unresolved work.
        self.unknown = True
        try:
            accepted = self.confirmed(db)
        except sqlite3.Error:
            accepted = self.confirmed(db)
        self.unknown = False
        return accepted

    def absent(self, db):
        row = self.command
        receipt = find_receipt(db, row["client_id"], row["request_id"])
        return _select(db, self.operation["id"]) is None and (
            receipt is None or receipt["subject_id"] != self.operation["id"]
        )

    def confirmed(self, db):
        # A COMMIT can succeed even when the acknowledgement is lost.
        if self.operation is not None:
            row = self.operation
            actual = _select(db, row["id"])
            if actual is None or dict(actual) != row:
                return False
            if _event(db, row["id"], row["state_version"]) != self.event:
                return False
        if self.command is not None:
            row = self.command
            return find_receipt(db, row["client_id"], row["request_id"]) == row
        return self.operation is not None

    def _event(self, row, now):
        identity, seq = row["id"], row["state_version"]
        content = self.workspace._put_object(records.event(row))
        self.db.execute(
            "INSERT INTO object_event(scope,object_id,seq,kind,payload_hash,occurred_at) "
            "VALUES('operation',?,?,'operation.state.changed',?,?)",
            (identity, seq, content, now),
        )
        self.operation = row
        self.event = _event(self.db, identity, seq)

    def receipt(self, row, request_id, method, payload_hash, value):
        write_receipt(
            self.db,
            client_id=row["owner_client_id"],
            request_id=request_id,
            method=method,
            subject_kind="operation",
            subject_id=row["id"],
            payload_hash=payload_hash,
            result=value,
            created_at=utc_time(),
            authorization_ref=row["authorization_ref"],
            authorization_version=row["authorization_version"],
        )
        self.command = find_receipt(self.db, row["owner_client_id"], request_id)

    def create(self, session, request_id, params_hash, output_ref):
        identity, backup = uuid.uuid4().hex, uuid.uuid4().hex
        point = {
            "operationId": identity,
            "backupId": backup,
            "workspaceId": self.workspace.id,
            "outputRef": output_ref,
            "stage": "queued",
            "directory": None,
            "publication": None,
        }
        now = utc_time()
        self.db.execute(
            "INSERT INTO operation(id,method,workspace_id,owner_client_id,authorization_ref,"
            "authorization_version,params_hash,backup_id,output_ref,state,state_version,"
            "effect_stage,checkpoint_hash,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'queued',1,'queued',?,?)",
            (
                identity,
                records.BACKUP,
                self.workspace.id,
                session.client_id,
                session.client_id,
                session.authorization_version,
                params_hash,
                backup,
                output_ref,
                self.workspace._put_object(point),
                now,
            ),
        )
        row = dict(_select(self.db, identity))
        self._event(row, now)
        self.receipt(row, request_id, records.BACKUP, params_hash, records.accepted(identity))
        return row

    def move(self, row, state, *, stage=None, directory=None, publication=None, error=None):
        stage = row["effect_stage"] if stage is None else stage
        if not records.follows((row["state"], row["effect_stage"]), (state, stage)):
            raise DeskWeaveError("REVISION_CONFLICT", "备份作业已进入其他阶段。")
        point = self.store.point(row)
        if publication is not None:
            point.update(publication=publication, directory=directory)
        point["stage"] = stage
        result = point["publication"] if state == "succeeded" else None
        return self._publish(row, state, point, result, error)

    def _publish(self, row, state, point, result, error):
        now = utc_time()
        current = dict(
            row,
            state=state,
            state_version=row["state_version"] + 1,
            effect_stage=point["stage"],
            checkpoint_hash=self.workspace._put_object(point),
            result_hash=None if result is None else self.workspace._put_object(result),
            error_hash=None if error is None else self.workspace._put_object(error),
            cancel_requested_at=row["cancel_requested_at"]
            or (now if state == "cancelling" else None),
            finished_at=now if state in records.TERMINAL else None,
            asset_version=None if state in records.TERMINAL else row["asset_version"],
        )
        self.store.snapshot(current)
        changed = self.db.execute(
            "UPDATE operation SET state=:state,state_version=:state_version,"
            "effect_stage=:effect_stage,checkpoint_hash=:checkpoint_hash,result_hash=:result_hash,"
            "error_hash=:error_hash,cancel_requested_at=:cancel_requested_at,"
            "finished_at=:finished_at,asset_version=:asset_version "
            "WHERE id=:id AND method=:method AND state_version=:previous "
            "AND checkpoint_hash=:prior_point",
            {
                **current,
                "previous": row["state_version"],
                "prior_point": row["checkpoint_hash"],
            },
        )
        if changed.rowcount != 1:
            raise DeskWeaveError("REVISION_CONFLICT", "作业版本已变化。")
        self._event(current, now)
        return current
