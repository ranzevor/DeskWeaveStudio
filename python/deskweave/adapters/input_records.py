"""Validate the immutable description and last known effect of a single input job."""

from __future__ import annotations

from functools import cache

from deskweave.adapters import operation_records as records
from deskweave.contracts import method_schema, schema_contents
from deskweave.errors import DeskWeaveError
from deskweave.json import digest

PENDING = {"pending": True}
CLEAN = {"succeeded", "notRequired"}
_STAGES = ("queued", "acquiring", "leased", "dispatching", "settled")
_MESSAGES = {
    "PROCESS_INTERRUPTED": "上次单次输入在完成前中断。",
    "ACCESS_DENIED": "执行输入的授权已失效。",
    "RESOURCE_DENIED": "原目标不允许本次输入。",
    "TARGET_LOST": "原输入目标已失效。",
    "DISPLAY_TOPOLOGY_CHANGED": "显示拓扑已变化，请重新选择。",
    "DESKTOP_BUSY": "桌面忙，未取得输入租约。",
    "EMERGENCY_LOCKED": "桌面已急停。",
    "LEASE_EXPIRED": "输入租约已失效。",
    "SESSION_UNAVAILABLE": "原桌面连接不可用。",
    "TRANSPORT_CLOSED": "原桌面连接已关闭。",
    "DEADLINE_EXCEEDED": "单次输入超过请求期限。",
    "CANCELLED": "单次输入已取消。",
    "EFFECT_UNCERTAIN": "单次输入结果或清理状态尚未核实，请查询原作业。",
    "INPUT_RELEASE_FAILED": "输入清理尚未完成。",
    "WORKSPACE_BUSY": "工作空间正在提交其他写入。",
    "WORKSPACE_CLOSED": "工作空间已关闭。",
    "STORAGE_ERROR": "无法写入单次输入记录。",
    "STORAGE_UNAVAILABLE": "工作空间存储不可用。",
    "STORAGE_CORRUPT": "单次输入的内容或引用不完整。",
    "LIMIT_EXCEEDED": "单次输入超过执行上限。",
    "DEPENDENCY_MISMATCH": "输入轨迹与固定版本不符。",
    "METHOD_UNAVAILABLE": "当前桌面不支持此输入。",
    "INVALID_ARGUMENT": "输入参数无效。",
    "REQUEST_CONFLICT": "输入请求与原登记不符。",
    "INPUT_FAILED": "未能完成单次输入。",
}
_WINDOW_MESSAGES = {
    "RESOURCE_DENIED": "原窗口不允许本次输入。",
    "TARGET_LOST": "原输入窗口已失效。",
}


def failure(code):
    # Only fixed messages are durable, never native error details or input data.
    if code not in _MESSAGES:
        code = "INPUT_FAILED"
    return {
        "code": code,
        "message": _MESSAGES[code],
        "retry": "afterQuery" if code == "EFFECT_UNCERTAIN" else "never",
    }


def _known_failure(error):
    expected = failure(error["code"])
    if error == expected:
        return True
    # Historical snapshots and cancellation receipts contain the window-only wording.
    previous = _WINDOW_MESSAGES.get(error["code"])
    return previous is not None and error == {**expected, "message": previous}


def accepted(identity):
    return {"accepted": True, "operationId": identity, "state": "running"}


def refusal(error):
    return {"accepted": False, "code": error["code"], "retry": error["retry"]}


def follows(previous, current):
    if previous is None:
        return current == records.QUEUED
    state, stage = previous
    new, step = current
    if state in records.TERMINAL or stage not in _STAGES or step not in _STAGES:
        return False
    if new == "cancelling" and step == stage:
        return state in {"queued", "running"}
    if new == "running":
        return state in {"queued", "running"} and _STAGES.index(step) == _STAGES.index(stage) + 1
    # A racing grant or receipt can be recorded after the cancellation request.
    if stage != step and (stage, step) not in {("acquiring", "leased"), ("dispatching", "settled")}:
        return False
    if new == "cancelling":
        return state == "cancelling"
    if new == "uncertain":
        return stage != "queued" and previous != current
    if new == "succeeded":
        return step == "settled"
    if new == "cancelled":
        return state in {"cancelling", "uncertain"}
    return new == "failed" and state != "cancelling"


@cache
def _actions():
    schema = schema_contents(method_schema(records.SUBMIT, "params"))
    return {
        branch["allOf"][0]["$ref"].rsplit("/", 1)[-1]
        for branch in schema["properties"]["operation"]["oneOf"]
    }


def identifier(value):
    return type(value) is str and 1 <= len(value) <= 256 and "\x00" not in value


def binding(row):
    return {
        "operationId": row["id"],
        "workspaceId": row["workspace_id"],
        "runId": row["run_id"],
        "intentId": row["intent_id"],
        "segmentId": row["segment_id"],
        "owner": row["owner_client_id"],
        "authorizationVersion": row["authorization_version"],
        "paramsHash": row["params_hash"],
        "stage": row["effect_stage"],
    }


def read_point(row, read, checkpoint):
    point = read(row["checkpoint_hash"])
    fixed = binding(row)
    keys = {
        "requestId",
        "action",
        "agentEpoch",
        "assetVersion",
        "assetHash",
        "leaseId",
        "generation",
        "payloadHash",
        "notSent",
        "receipt",
        "cleanup",
    }
    if (
        type(point) is not dict
        or point.keys() != fixed.keys() | keys
        or any(point[k] != v for k, v in fixed.items())
        or type(point["authorizationVersion"]) is not int
        or row["method"] != records.SUBMIT
        or row["owner_client_id"] != row["authorization_ref"]
        or not identifier(point["requestId"])
        or not identifier(point["agentEpoch"])
        or type(point["action"]) is not str
        or point["action"] not in _actions()
        or point["cleanup"] not in ("pending", "failed", "succeeded", "notRequired")
    ):
        raise records.corrupt()
    state, stage = row["state"], row["effect_stage"]
    if state in {"cancelling", "cancelled"} and row["cancel_requested_at"] is None:
        raise records.corrupt()
    if type(point["notSent"]) is not bool or (
        point["notSent"]
        and (stage != "dispatching" or state not in {"uncertain", "cancelled", "failed"})
    ):
        raise records.corrupt()
    version = point["assetVersion"]
    if point["action"] == "input.trajectory":
        if not identifier(version) or not records._hash(point["assetHash"]):
            raise records.corrupt()
    elif version is not None or point["assetHash"] is not None:
        raise records.corrupt()
    if row["asset_version"] != (None if state in records.TERMINAL else version):
        raise records.corrupt()
    if stage in {"leased", "dispatching", "settled"}:
        if (
            not identifier(point["leaseId"])
            or type(point["generation"]) is not int
            or not 0 <= point["generation"] <= 9_007_199_254_740_991
        ):
            raise records.corrupt()
    elif point["leaseId"] is not None or point["generation"] is not None:
        raise records.corrupt()
    if stage in {"dispatching", "settled"}:
        if not records._hash(point["payloadHash"]):
            raise records.corrupt()
    elif point["payloadHash"] is not None:
        raise records.corrupt()
    receipt = point["receipt"]
    if stage == "settled":
        records._validate(
            "urn:deskweave:agent:1#/$defs/segment.status/properties/result", receipt, checkpoint
        )
        if (
            receipt["state"] in {"accepted", "running", "paused"}
            or receipt["segmentId"] != row["segment_id"]
            or receipt["agentEpoch"] != point["agentEpoch"]
        ):
            raise records.corrupt()
    elif receipt is not None:
        raise records.corrupt()
    if state in records.TERMINAL:
        if stage == "dispatching" and not point["notSent"]:
            raise records.corrupt()
        if point["cleanup"] not in CLEAN or (
            receipt is not None and receipt["cleanup"] not in CLEAN
        ):
            raise records.corrupt()
        if state == "succeeded":
            if receipt is None or receipt["state"] != "sent":
                raise records.corrupt()
        elif receipt is not None and receipt["state"] != "rejected":
            raise records.corrupt()
    return point


def check_asset(db, row, point, *, admitting=False):
    if row["asset_version"] is None:
        return
    asset = db.execute(
        "SELECT a.kind,v.content_hash FROM asset_version v JOIN asset a ON a.id=v.asset_id "
        "WHERE v.id=?",
        (row["asset_version"],),
    ).fetchone()
    if asset is None and admitting:
        raise DeskWeaveError("RESOURCE_NOT_FOUND", "资产版本不存在。")
    if asset is None or tuple(asset) != ("trajectory", point["assetHash"]):
        raise records.corrupt()


def success(row, point):
    return {"intentId": row["intent_id"], "runId": row["run_id"], "receipt": point["receipt"]}


def _check_snapshot(row, value, point, checkpoint):
    records._validate(method_schema("operation.get", "result"), value, checkpoint)
    if value["operationId"] != row["id"] or value["method"] != records.SUBMIT:
        raise records.corrupt()
    if value["state"] == "succeeded" and value["result"] != success(row, point):
        raise records.corrupt()
    error = value["error"]
    if error is not None and (
        not _known_failure(error)
        or (error["code"] == "CANCELLED") != (value["state"] == "cancelled")
        or (error["code"] == "EFFECT_UNCERTAIN") != (value["state"] == "uncertain")
    ):
        raise records.corrupt()


def snapshot(row, read, checkpoint, point=None):
    point = read_point(row, read, checkpoint) if point is None else point
    value = {
        "operationId": row["id"],
        "method": row["method"],
        "state": row["state"],
        "result": read(row["result_hash"]) if row["result_hash"] else None,
        "error": read(row["error_hash"]) if row["error_hash"] else None,
    }
    _check_snapshot(row, value, point, checkpoint)
    return value


def validate_receipt(receipt, row, checkpoint, point, states, final):
    value = records.read_receipt(receipt, row, checkpoint)
    if receipt["method"] == records.CANCEL:
        _check_snapshot(row, value, point, checkpoint)
        params = {"operationId": row["id"]}
        if (
            receipt["payload_hash"] != digest({"method": records.CANCEL, "params": params})
            or value["state"] in {"queued", "running"}
            or not any(state == value["state"] for state, _ in states)
            or (value["state"] == row["state"] and value != final)
        ):
            raise records.corrupt()
    else:
        if ("running", "leased") in states:
            expected = accepted(row["id"])
        elif row["state"] in records.TERMINAL:
            if final["error"] is None:
                raise records.corrupt()
            expected = refusal(final["error"])
        else:
            expected = PENDING
        if (
            receipt["payload_hash"] != row["params_hash"]
            or receipt["request_id"] != point["requestId"]
            or value != expected
            or type(value.get("accepted", value.get("pending"))) is not bool
        ):
            raise records.corrupt()
    return value
