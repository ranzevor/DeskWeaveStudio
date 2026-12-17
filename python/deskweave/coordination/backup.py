"""A selected backup location crosses only the host's private control channel."""

from __future__ import annotations

import math
import os
import sqlite3
import time
from pathlib import Path

from deskweave.contracts import method_schema, validate
from deskweave.errors import DeskWeaveError
from deskweave.process import _wire as wire
from deskweave.process.control import remaining
from deskweave.transport.native import NativeClient
from deskweave.transport.native._common import Budget, Cancellation

from .directory import Directory


def _denied():
    return DeskWeaveError("ACCESS_DENIED", "备份目录需要当前本地管理宿主的业务连接。")


def _leaf(name):
    if (
        type(name) is not str
        or not name
        or name in {".", ".."}
        or "\x00" in name
        or Path(name).name != name
        or (os.name == "nt" and (":" in name or name.endswith((".", " "))))
    ):
        raise DeskWeaveError("INVALID_ARGUMENT", "请选择一个独立的备份目录。")
    return name


def _selected(host, client, destination, method, extra, timeout, cancel):
    binding = host.grant.binding
    if (
        not binding.policy.local
        or "workspace.manage" not in binding.policy.permissions
        or not isinstance(client, NativeClient)
        or client.connection is None
        or client.connection.closed
        or client.connection.workspace != host.workspace
        or client.channel.local != binding.peer
        or client.channel.peer != host.peer
    ):
        raise _denied()
    session = client.connection.session
    if not session:
        raise _denied()
    budget = Budget(
        timeout, Cancellation(Cancellation(cancel, client._stopped), host.control._stopped)
    )
    budget.check_time()
    client.channel.check_connected()
    host.identity.check(host.workspace)
    if not isinstance(destination, (str, Path)) or "\x00" in str(destination):
        raise DeskWeaveError("INVALID_ARGUMENT", "备份位置无效。")
    path = Path(destination)
    if not path.is_absolute():
        raise DeskWeaveError("INVALID_ARGUMENT", "请选择备份的完整位置。")
    name = _leaf(path.name)
    try:
        with Directory(path.parent) as parent:
            result = host.control._call(
                method,
                {
                    "session": session,
                    "parent": str(path.parent),
                    "parentId": list(parent.identity),
                    "name": name,
                    "deadline": budget.deadline,
                    **extra,
                },
                timeout=remaining(budget),
                cancel=budget.cancel,
            )
            parent.check()
    except (OSError, RuntimeError) as error:
        raise DeskWeaveError("RESOURCE_DENIED", "无法核对所选备份目录。") from error
    host.identity.check(host.workspace)
    client.channel.check_connected()
    budget.check_time()
    return result


def grant_output(host, client, destination, lifetime, timeout, cancel):
    if (
        type(lifetime) not in (int, float)
        or not 0 < lifetime <= 9_007_199_254_740_991
        or not math.isfinite(lifetime)
    ):
        raise ValueError("目录授权期限必须为有限正数。")
    expires = min(host.grant.binding.expires_at, time.monotonic() + lifetime)
    result = _selected(
        host, client, destination, "host.backup.grant", {"expiresAt": expires}, timeout, cancel
    )
    wire.fields(result, ("outputGrant",))
    validate(method_schema("workspace.backup", "params"), result)
    return result["outputGrant"]


def verify_output(host, client, operation_id, destination, timeout, cancel):
    fields = {"operationId": operation_id}
    validate(method_schema("operation.get", "params"), fields)
    result = _selected(host, client, destination, "host.backup.verify", fields, timeout, cancel)
    validate(method_schema("operation.get", "result"), result)
    if result["method"] != "workspace.backup" or result["operationId"] != operation_id:
        raise DeskWeaveError("STORAGE_CORRUPT", "核对结果与原备份作业不一致。")
    return result


def _location(params):
    parent, identity = params["parent"], params["parentId"]
    if (
        type(parent) is not str
        or "\x00" in parent
        or not Path(parent).is_absolute()
        or type(identity) is not list
        or len(identity) != 2
        or any(type(item) is not str or not 1 <= len(item) <= 128 for item in identity)
    ):
        raise DeskWeaveError("INVALID_ARGUMENT", "备份父目录和选择对象无效。")
    return Path(parent) / _leaf(params["name"]), tuple(identity)


def dispatch_backup(runtime, state, method, params, reply):
    granting = method == "host.backup.grant"
    fields = ("session", "parent", "parentId", "name", "deadline")
    wire.fields(params, (*fields, "expiresAt" if granting else "operationId"))
    deadline = params["deadline"]
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise DeskWeaveError("INVALID_ARGUMENT", "备份请求期限无效。")
    if type(params["session"]) is not str or not 1 <= len(params["session"]) <= 256:
        raise DeskWeaveError("INVALID_ARGUMENT", "备份业务会话无效。")
    destination, parent = _location(params)
    now = time.monotonic()
    if deadline <= now:
        raise DeskWeaveError("DEADLINE_EXCEEDED", "备份请求已超时。")
    budget = Budget(
        deadline - now, Cancellation(reply.cancel, runtime.cancel), state.channel.check_connected
    )
    authority = runtime.authority
    host, engine = state.host, authority.engine
    binding = host.binding
    if binding.expires_at <= now:
        raise _denied()
    budget.deadline = min(deadline, binding.expires_at)
    budget.acquire(runtime.guard)
    try:
        host_grant = runtime.checked_host(host)
        credential = host.default_client
        if (
            credential is None
            or not runtime.published.is_set()
            or state.channel not in host.channels
            or binding.peer != state.channel.peer
            or binding.directory != runtime.identity.object
            or binding.workspace != engine.workspace.id
            or not host_grant.policy.local
            or "workspace.manage" not in host_grant.policy.permissions
            or not binding.policy.local
            or "workspace.manage" not in binding.policy.permissions
        ):
            raise _denied()
        grant = authority.describe(credential)
    finally:
        runtime.guard.release()

    # Use the selected host's default client, never a caller-supplied identity.
    # No host lock is held while entering the Engine or waiting for verification.
    connection, session = authority.active_connection(grant, binding.peer, params["session"])
    if not session.local or "workspace.manage" not in session.permissions:
        raise _denied()
    ceiling = min(binding.expires_at, host_grant.expires_at, grant.expires_at)
    budget.deadline = min(deadline, ceiling)

    def revalidate():
        if host.retired.is_set() or host.default_client is not credential:
            raise _denied()
        authority.check_grant(host_grant.client_id, host_grant.version)
        authority.check(connection, grant.client_id, grant.version)
        try:
            state.channel.check_connected()
        except DeskWeaveError as error:
            raise _denied() from error

    def authorize():
        budget.check_time()
        revalidate()

    budget.checkpoint = revalidate
    try:
        budget.check()
        runtime.identity.check(binding.workspace)
        options = {
            "expected_parent": parent,
            "authorize": authorize,
            "timeout": remaining(budget),
            "cancel": budget.cancel,
        }
        if granting:
            expiry = params["expiresAt"]
            if type(expiry) not in (int, float) or not math.isfinite(expiry):
                raise DeskWeaveError("INVALID_ARGUMENT", "备份目录授权期限无效。")
            expiry = min(expiry, ceiling)
            lifetime = expiry - time.monotonic()
            if lifetime <= 0:
                raise DeskWeaveError("RESOURCE_DENIED", "所选备份目录已过期。")
            token = engine.grant_backup_output(
                session,
                destination,
                lifetime=lifetime,
                not_after=expiry,
                revalidate=revalidate,
                **options,
            )
            result = {"outputGrant": token}
            budget.deadline = min(budget.deadline, expiry)
        else:
            validate(
                method_schema("operation.get", "params"), {"operationId": params["operationId"]}
            )
            result = engine.verify_backup_output(
                session, params["operationId"], destination, **options
            )
        runtime.identity.check(binding.workspace)
        budget.check()
    except (OSError, sqlite3.Error) as error:
        raise DeskWeaveError(
            "STORAGE_UNAVAILABLE", "备份目录或工作空间暂时不可用。", retry="afterQuery"
        ) from error

    reply.deadline = budget.deadline
    reply.cancel = budget.cancel
    reply.checkpoint = revalidate
    return result
