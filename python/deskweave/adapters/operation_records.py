"""Durable operation records shared by live queries and snapshot validation."""

from __future__ import annotations

import re
from collections import Counter

from deskweave.contracts import method_schema, validate
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, loads

BACKUP = "workspace.backup"
CANCEL = "operation.cancel"
SUBMIT = "input.submit"
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
QUEUED = ("queued", "queued")
COPYING = ("running", "copying")
PUBLISHING = ("running", "publishing")
PUBLISHED = ("succeeded", "published")


_MESSAGES = {
    "PROCESS_INTERRUPTED": "上次备份在发布完成清单前中断。",
    "CANCELLED": "备份已取消，没有发布完成清单。",
    "EFFECT_UNCERTAIN": "无法确认备份是否发布，请在本地核对原备份目录。",
    "ACCESS_DENIED": "备份授权已失效。",
    "RESOURCE_DENIED": "原备份位置已改变或授权已到期。",
    "WORKSPACE_BUSY": "工作空间正在提交其他写入。",
    "STORAGE_CORRUPT": "工作空间的内容或引用不完整。",
    "LIMIT_EXCEEDED": "工作空间超过备份容量限制。",
    "INVALID_ARGUMENT": "备份需要独立的未占用目录。",
    "SCHEMA_UNSUPPORTED": "工作空间格式不支持备份。",
    "STORAGE_ERROR": "备份读写失败，请检查可用空间和目录权限。",
}


def failure(code):
    # Never persist a native error message, directory, handle or selection.
    if code not in _MESSAGES:
        code = "STORAGE_ERROR"
    return {
        "code": code,
        "message": _MESSAGES[code],
        "retry": "afterQuery" if code == "EFFECT_UNCERTAIN" else "never",
    }


def corrupt():
    return DeskWeaveError("STORAGE_CORRUPT", "作业的检查点、事件或回执不一致。")


def accepted(identity):
    return {"operationId": identity, "accepted": True, "state": "queued"}


def event(row):
    if row["method"] == SUBMIT:
        return {
            "operationId": row["id"],
            "method": SUBMIT,
            "runId": row["run_id"],
            "segmentId": row["segment_id"],
            "paramsHash": row["params_hash"],
            "state": row["state"],
            "stateVersion": row["state_version"],
            "effectStage": row["effect_stage"],
        }
    return {
        "operationId": row["id"],
        "method": BACKUP,
        "backupId": row["backup_id"],
        "state": row["state"],
        "stateVersion": row["state_version"],
        "effectStage": row["effect_stage"],
    }


def follows(previous, current):
    if previous is None:
        return current == QUEUED
    state, stage = previous
    new, step = current
    if state in TERMINAL:
        return False
    if state == "uncertain":
        return current == PUBLISHED
    if new == "cancelling":
        return state in {"queued", "running"} and stage == step
    if new == "cancelled":
        return state == "cancelling" and stage == step
    if new == "failed":
        return stage == step and state != "cancelling"
    if state == "cancelling":
        return False
    if new == "uncertain":
        return stage == step == "publishing"
    return (previous, current) in {
        (QUEUED, COPYING),
        (COPYING, PUBLISHING),
        (PUBLISHING, PUBLISHED),
    }


def _hash(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _validate(schema, value, checkpoint):
    try:
        validate(schema, value, checkpoint=checkpoint)
    except DeskWeaveError as error:
        if error.code not in {"INVALID_ARGUMENT", "LIMIT_EXCEEDED"}:
            raise
        raise corrupt() from error


def check_result(row, value, checkpoint):
    _validate("urn:deskweave:operation-results:1#/$defs/workspace.backup", value, checkpoint)
    if (
        value["backupId"] != row["backup_id"]
        or value["workspaceId"] != row["workspace_id"]
        or value["manifestResource"] != "manifest.json"
        or value["formatVersion"] != "1.0"
        or type(value["objectCount"]) is not int
        or type(value["totalBytes"]) is not int
    ):
        raise corrupt()


def read_point(row, read, checkpoint):
    point = read(row["checkpoint_hash"])
    expected = {
        "operationId": row["id"],
        "workspaceId": row["workspace_id"],
        "backupId": row["backup_id"],
        "outputRef": row["output_ref"],
        "stage": row["effect_stage"],
    }
    if (
        type(point) is not dict
        or point.keys() != expected.keys() | {"directory", "publication"}
        or any(point[k] != v for k, v in expected.items())
        or (row["cancel_requested_at"] is not None) != (row["state"] in {"cancelling", "cancelled"})
        or row["authorization_ref"] != row["owner_client_id"]
    ):
        raise corrupt()
    if row["effect_stage"] in {"publishing", "published"}:
        if not _hash(point["directory"]):
            raise corrupt()
        check_result(row, point["publication"], checkpoint)
    elif point["publication"] is not None or point["directory"] is not None:
        raise corrupt()
    return point


def _check_error(value):
    error = value["error"]
    if error is None:
        return
    code = error["code"]
    if (
        error != failure(code)
        or (code == "CANCELLED") != (value["state"] == "cancelled")
        or (code == "EFFECT_UNCERTAIN") != (value["state"] == "uncertain")
    ):
        raise corrupt()


def snapshot(row, read, checkpoint, *, read_record=None):
    def stored(identity, role):
        return read(identity) if read_record is None else read_record(identity, role)

    point = read_point(row, lambda identity: stored(identity, "检查点"), checkpoint)
    value = {
        "operationId": row["id"],
        "method": row["method"],
        "state": row["state"],
        "result": stored(row["result_hash"], "成功结果") if row["result_hash"] else None,
        "error": stored(row["error_hash"], "错误记录") if row["error_hash"] else None,
    }
    _validate(method_schema("operation.get", "result"), value, checkpoint)
    if value["state"] == "succeeded":
        check_result(row, value["result"], checkpoint)
        if value["result"] != point["publication"] or row["effect_stage"] != "published":
            raise corrupt()
    _check_error(value)
    return value


def read_receipt(receipt, row, checkpoint):
    if (
        receipt["method"] not in (row["method"], CANCEL)
        or receipt["subject_kind"] != "operation"
        or receipt["subject_id"] != row["id"]
        or receipt["client_id"] != row["owner_client_id"]
        or receipt["authorization_ref"] != row["authorization_ref"]
        or receipt["authorization_version"] != row["authorization_version"]
        or type(receipt["result"]) is not str
    ):
        raise corrupt()
    try:
        return loads(receipt["result"], checkpoint=checkpoint)
    except DeskWeaveError as error:
        if error.code not in {"INVALID_ARGUMENT", "LIMIT_EXCEEDED"}:
            raise
        raise corrupt() from error


def validate_receipt(receipt, row, checkpoint):
    method = receipt["method"]
    value = read_receipt(receipt, row, checkpoint)
    _validate(method_schema(method, "result"), value, checkpoint)
    if method == BACKUP:
        if value != accepted(row["id"]) or receipt["payload_hash"] != row["params_hash"]:
            raise corrupt()
    else:
        params = {"operationId": row["id"]}
        if (
            receipt["payload_hash"] != digest({"method": CANCEL, "params": params})
            or value["operationId"] != row["id"]
            or value["method"] != BACKUP
            or value["state"] in ("queued", "running")
        ):
            raise corrupt()
        if value["result"] is not None:
            check_result(row, value["result"], checkpoint)
        _check_error(value)
    return value


def rows(cursor):
    keys = [item[0] for item in cursor.description]
    for values in cursor:
        yield dict(zip(keys, values, strict=True))


def check_events(db, row, read, checkpoint, transition):
    previous = None
    cancellation = None
    last = None
    seq = 0
    states = set()
    for seq, identity, when in db.execute(
        "SELECT seq,payload_hash,occurred_at FROM object_event WHERE scope='operation' "
        "AND object_id=? ORDER BY seq",
        (row["id"],),
    ):
        checkpoint()
        item = read(identity)
        if type(item) is not dict or type(item.get("stateVersion")) is not int:
            raise corrupt()
        state, stage = item.get("state"), item.get("effectStage")
        if type(state) is not str or type(stage) is not str:
            raise corrupt()
        if (
            item != event({**row, "state": state, "effect_stage": stage, "state_version": seq})
            or not transition(previous, (state, stage))
            or seq != len(states) + 1
            or (state, stage) in states
            or (seq == 1 and when != row["created_at"])
        ):
            raise corrupt()
        states.add((state, stage))
        previous = (state, stage)
        if state == "cancelling" and cancellation is None:
            cancellation = when
        last = when
    if (
        previous != (row["state"], row["effect_stage"])
        or seq != row["state_version"]
        or cancellation != row["cancel_requested_at"]
        or (row["state"] in TERMINAL and last != row["finished_at"])
    ):
        raise corrupt()
    return states


def check_history(db, workspace_id, read, checkpoint):
    from deskweave.adapters import input_records

    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version < 10:
        if db.execute(
            "SELECT 1 FROM command_receipt WHERE subject_kind='operation' "
            "OR method IN (?,?,?) LIMIT 1",
            (BACKUP, CANCEL, SUBMIT),
        ).fetchone():
            raise corrupt()
        return

    # One pass over receipts in subject order and a bounded event history per
    # operation. Neither cancellation nor recovery can append a second admission.
    receipts = rows(
        db.execute(
            "SELECT * FROM command_receipt WHERE subject_kind='operation' "
            "OR method IN (?,?,?) ORDER BY subject_id",
            (BACKUP, CANCEL, SUBMIT),
        )
    )
    current = next(receipts, None)
    for row in rows(db.execute("SELECT * FROM operation ORDER BY id")):
        checkpoint()
        if row["workspace_id"] != workspace_id:
            raise corrupt()
        is_input = row["method"] == SUBMIT
        if is_input:
            if version < 14:
                raise corrupt()
            point = input_records.read_point(row, read, checkpoint)
            input_records.check_asset(db, row, point)
            final = input_records.snapshot(row, read, checkpoint, point)
        elif row["method"] == BACKUP:
            final = snapshot(row, read, checkpoint)
        else:
            raise corrupt()
        transition = input_records.follows if is_input else follows
        states = check_events(db, row, read, checkpoint, transition)
        counts = Counter()
        while current is not None and current["subject_id"] == row["id"]:
            checkpoint()
            if is_input:
                value = input_records.validate_receipt(
                    current, row, checkpoint, point, states, final
                )
            else:
                value = validate_receipt(current, row, checkpoint)
            counts[current["method"]] += 1
            if current["method"] == CANCEL and (
                not any(state == value["state"] for state, _ in states)
                or (value["state"] == row["state"] and value != final)
            ):
                raise corrupt()
            current = next(receipts, None)
        if counts[row["method"]] != 1:
            raise corrupt()
    if current is not None:
        raise corrupt()
