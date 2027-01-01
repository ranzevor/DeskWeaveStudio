"""Two CLI commands for a trusted Host with an existing authorization context."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

from deskweave.contracts import cli_catalog, validate
from deskweave.coordination import WorkspaceBootstrap
from deskweave.errors import DeskWeaveError
from deskweave.json import check_value, dumps, loads
from deskweave.transport.native._common import closed

_METHODS = {("workspace", "open"): "workspace.open", ("capabilities",): "system.capabilities"}
_MESSAGE = "urn:deskweave:message:1"
_REQUEST_ID = _MESSAGE + "#/$defs/requestEnvelope/properties/id"


class _EngineCall(Protocol):
    def __call__(self, method: str, params: dict, *, request_id: str) -> dict: ...


@dataclass(frozen=True)
class HostCommandOutput:
    stdout: bytes = b""
    stderr: bytes = b""
    result: dict | None = None
    error: dict | None = None


@lru_cache(maxsize=1)
def _entries():
    names = {" ".join(command) for command in _METHODS}
    return {entry["name"]: entry for entry in cli_catalog()["commands"] if entry["name"] in names}


def _human_result(method, result):
    if method == "workspace.open":
        return (
            f"工作空间：{result['workspaceId']}\n"
            f"格式：{result['formatVersion']}\n"
            f"权限：{'，'.join(result['permissions'])}\n"
        )
    components = "，".join(f"{key}={value}" for key, value in result["componentVersions"].items())
    limits = "，".join(f"{key}={value}" for key, value in result["limits"].items())
    return (
        f"平台：{result['platform']}\n组件：{components}\n"
        f"动作：{'，'.join(result['actions'])}\n容量：{limits}\n"
    )


def _failure(error, style):
    diagnostic = (
        dumps(error) + b"\n"
        if style == "json"
        else f"{error['code']}：{error['message']}\n".encode()
    )
    return HostCommandOutput(stderr=diagnostic, error=error)


def invoke_host_command(
    argv: Sequence[str],
    *,
    request_id: str,
    params_json: bytes | None = None,
    bootstrap: WorkspaceBootstrap | None = None,
    engine_call: _EngineCall | None = None,
) -> HostCommandOutput:
    """Dispatch once using the caller's existing authority and original request ID."""
    style = "human"
    try:
        command = tuple(argv)
        if any(type(token) is not str for token in command):
            raise DeskWeaveError("INVALID_ARGUMENT", "命令参数必须是文本。")
        if len(command) >= 2 and command[-2] == "--format":
            style, command = command[-1], command[:-2]
        if style not in {"human", "json"}:
            raise DeskWeaveError("INVALID_ARGUMENT", "单次命令只支持 human 或 json 格式。")
        method = _METHODS.get(command)
        if method is None:
            raise DeskWeaveError(
                "INVALID_ARGUMENT", "此宿主入口只接受 workspace open 或 capabilities。"
            )
        entry = _entries().get(" ".join(command))
        if entry is None or (entry["method"], entry["completion"]) != (method, "result"):
            raise DeskWeaveError("METHOD_UNAVAILABLE", "命令与当前接口目录不一致。")
        try:
            validate(_REQUEST_ID, request_id)
            check_value(request_id)
        except DeskWeaveError as error:
            raise DeskWeaveError(
                "INVALID_ARGUMENT", "请求标识不符合接口要求。", details={"fieldPath": "/id"}
            ) from error
        if params_json is not None and (type(params_json) is not bytes or loads(params_json) != {}):
            raise DeskWeaveError("INVALID_ARGUMENT", "该命令只接受空的业务参数对象。")
        if method == "workspace.open":
            if type(bootstrap) is not WorkspaceBootstrap:
                raise DeskWeaveError("RESOURCE_DENIED", "请先在可信本地宿主中选择工作空间目录。")
            reply = bootstrap.open(request_id=request_id)
        else:
            if not callable(engine_call):
                raise DeskWeaveError("ACCESS_DENIED", "请先接入已认证的工作空间连接。")
            validate(entry["inputSchema"]["$ref"], {})
            try:
                reply = engine_call(method, {}, request_id=request_id)
            except OSError as error:
                raise closed() from error
        check_value(reply)
        validate(_MESSAGE, reply)
        if reply["kind"] != "response" or (
            reply["replyTo"] != request_id
            and not (
                method == "workspace.open" and not reply["ok"] and reply["replyTo"] == "invalid"
            )
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "命令应答与原请求不一致。")
        if not reply["ok"]:
            return _failure(reply["error"], style)
        result = reply["result"]
        validate(entry["outputSchema"]["$ref"], result)
        output = (
            dumps(result) + b"\n" if style == "json" else _human_result(method, result).encode()
        )
        return HostCommandOutput(stdout=output, result=result)
    except DeskWeaveError as error:
        return _failure(error.as_dict(), style)
