"""Resolve a single input operation against an empty expression context."""

from __future__ import annotations

from dataclasses import dataclass, field

from deskweave.adapters.assets import Assets
from deskweave.domain.frozen import Value
from deskweave.domain.values import evaluate, matches_type
from deskweave.engine.run_planning import DEFAULT_LIMITS
from deskweave.engine.run_text import resolve_input
from deskweave.errors import DeskWeaveError


@dataclass(frozen=True, slots=True)
class PreparedInput:
    operation: dict = field(repr=False)
    asset: dict | None
    event_count: int
    trajectory: bytes | None = field(default=None, repr=False, compare=False)


def _trajectory(workspace, source, versions, checkpoint):
    key = source["trajectory"]
    if versions.keys() != {key}:
        raise DeskWeaveError("INVALID_ARGUMENT", "轨迹版本映射必须只包含当前动作的轨迹键。")
    params = {"target": "main", "trajectory": key}
    if "displayMapping" in source:
        if source["displayMapping"]["mode"] != "original":
            raise DeskWeaveError("METHOD_UNAVAILABLE", "窗口轨迹暂不支持逐屏映射。")
        params["displayMapping"] = {"mode": "original"}

    assets = Assets(workspace)
    row = assets.get(versions[key])
    asset = {
        "assetId": row["asset_id"],
        "assetVersion": row["id"],
        "kind": row["kind"],
        "sha256": row["content_hash"],
        "length": row["byte_length"],
        "mediaType": row["media_type"],
    }
    if asset["kind"] != "trajectory":
        raise DeskWeaveError("DEPENDENCY_MISMATCH", "指定版本不是轨迹资产。")
    data, count = assets.read_window_trajectory(asset, checkpoint=checkpoint)
    return params, count, asset, data


def _check_display_point(point, topology):
    if point["space"] != "displayPixels":
        raise DeskWeaveError("INVALID_ARGUMENT", "点击桌面或单屏需要指定屏内像素位置。")
    display = next((d for d in topology["displays"] if d["displayId"] == point["displayId"]), None)
    if display is None or display["pixelToNative"] is None:
        raise DeskWeaveError("RESOURCE_DENIED", "所选目标不允许在此显示区域输入。")
    size = display["pixelSize"]
    if not (0 <= point["x"] < size["width"] and 0 <= point["y"] < size["height"]):
        raise DeskWeaveError("INVALID_ARGUMENT", "点击位置超出显示区域的像素范围。")


def prepare(workspace, params, *, checkpoint, display_topology=None) -> PreparedInput:
    """Resolve validated input.submit parameters without retaining the target or title."""
    checkpoint()
    node = params["operation"]
    if display_topology is not None and (
        node["action"] != "pointer.click"
        or display_topology["coordinateSpace"] != "displayLocalPixels"
    ):
        raise DeskWeaveError("RESOURCE_DENIED", "所选目标仅允许按屏内像素位置点击。")
    versions = params.get("trajectoryVersions", {})
    asset = data = None
    if node["action"] == "input.trajectory":
        fields, count, asset, data = _trajectory(workspace, node["params"], versions, checkpoint)
    else:
        if versions:
            raise DeskWeaveError("INVALID_ARGUMENT", "仅轨迹回放动作可以绑定轨迹版本。")

        def value(expression, expected="any"):
            return Value.freeze(evaluate(expression, expected_type=expected, checkpoint=checkpoint))

        def integer(expression, minimum, maximum):
            result = evaluate(expression, checkpoint=checkpoint)
            if not matches_type(result, "integer") or not minimum <= result <= maximum:
                raise DeskWeaveError("INVALID_ARGUMENT", "动作整数参数超出范围。")
            return int(result), False

        fields, bounds = resolve_input(
            node, evaluate=value, integer_value=integer, checkpoint=checkpoint
        )
        if display_topology is not None:
            _check_display_point(fields["position"], display_topology)
        count = bounds[1]
    if count > DEFAULT_LIMITS["inputEvents"]:
        raise DeskWeaveError("LIMIT_EXCEEDED", "单次输入超过运行的事件数量上限。")
    operation = {
        "id": node["id"],
        "title": "单次输入",
        "action": node["action"],
        "params": fields,
        "on": {},
    }
    return PreparedInput(operation, asset, count, data)
