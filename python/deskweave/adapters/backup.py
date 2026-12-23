"""Internal full-workspace backup and restore. No registration or engine startup."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from deskweave import __version__
from deskweave.adapters.backup_control import check_control_history
from deskweave.adapters.backup_files import (
    _DATABASE,
    SnapshotSource,
    bound_file,
    copy_snapshot,
    layout,
    read_metadata,
    transfer,
    transfer_objects,
)
from deskweave.adapters.backup_references import check_bindings, check_plans
from deskweave.adapters.backup_snapshot import RESTORABLE_VERSIONS, checked_snapshot
from deskweave.adapters.draft_storage import check_drafts
from deskweave.adapters.operation_records import check_history as check_operations
from deskweave.adapters.workspace import _STORAGE_VERSION, Workspace, utc_time
from deskweave.contracts import validate
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, dumps, loads
from deskweave.json import digest as json_digest

_MANIFEST = "manifest.json"
_DESCRIPTOR = "descriptor.json"
_FORMAT = "1.0"
_FIELDS = frozenset(
    """manifestVersion backupId workspaceId formatVersion storageVersion sqliteVersion
    engineVersion completedAt descriptorSha256 descriptorBytes databaseSha256 databaseBytes
    objectsSha256 objectCount totalBytes""".split()
)


@contextmanager
def _completion():
    published = False

    def publish(directory, name, raw, guard, *, on_pre_replace_readback_error=None):
        nonlocal published
        options = {}
        if on_pre_replace_readback_error is not None:
            options["on_pre_replace_readback_error"] = on_pre_replace_readback_error
        directory.write(name, raw, exclusive=True, limit=MAX_FRAME, commit_guard=guard, **options)
        published = True

    try:
        yield publish
    except Exception as error:
        if published:
            raise DeskWeaveError(
                "STORAGE_ERROR", "完成标记已发布，收尾失败，请核对目标目录。", retry="afterQuery"
            ) from error
        raise


@contextmanager
def _storage_errors():
    try:
        yield
    except MemoryError as error:
        raise DeskWeaveError("STORAGE_ERROR", "备份或恢复所需内存不足。") from error
    except FileExistsError as error:
        raise DeskWeaveError("INVALID_ARGUMENT", "备份与恢复需要未占用的新目录。") from error
    except FileNotFoundError as error:
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间或备份缺少必要文件。") from error
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.EACCES, errno.EPERM, errno.ENOTDIR, errno.EISDIR):
            raise DeskWeaveError("RESOURCE_DENIED", "备份与恢复目录或文件不可访问。") from error
        if error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            raise DeskWeaveError("STORAGE_ERROR", "备份或恢复存储空间不足。") from error
        raise DeskWeaveError("STORAGE_ERROR", "备份或恢复文件读写失败。") from error
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise DeskWeaveError("WORKSPACE_BUSY", "工作空间数据库被占用。") from error
        if code in (
            sqlite3.SQLITE_FULL,
            sqlite3.SQLITE_IOERR,
            sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_READONLY,
            sqlite3.SQLITE_PERM,
        ):
            raise DeskWeaveError("STORAGE_ERROR", "备份或恢复数据库读写失败。") from error
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间数据库无法通过检查。") from error


@contextmanager
def _stored_data():
    try:
        yield
    except DeskWeaveError as error:
        if error.code not in ("LIMIT_EXCEEDED", "INVALID_ARGUMENT"):
            raise
        raise DeskWeaveError("STORAGE_CORRUPT", "备份或工作空间记录无效。") from error


def _descriptor(source, name, workspace_id):
    with _stored_data():
        raw = read_metadata(source.root, name)
        value = loads(raw)
    if type(value) is not dict or value.get("formatVersion") != _FORMAT:
        raise DeskWeaveError("SCHEMA_UNSUPPORTED", "工作空间描述格式不受支持。")
    if value.get("id") != workspace_id:
        raise DeskWeaveError("WORKSPACE_MISMATCH", "工作空间描述与备份身份不一致。")
    return raw


def _manifest(source, expected):
    with _stored_data():
        raw = read_metadata(source.root, _MANIFEST)
        if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
            raise DeskWeaveError("STORAGE_CORRUPT", "完成清单摘要不匹配。")
        value = loads(raw)
    if type(value) is not dict or value.keys() != _FIELDS:
        raise DeskWeaveError("STORAGE_CORRUPT", "备份完成清单字段不完整或未知。")
    if (
        value["manifestVersion"] != _FORMAT
        or value["formatVersion"] != _FORMAT
        or type(value["storageVersion"]) is not int
        or value["storageVersion"] not in RESTORABLE_VERSIONS
    ):
        raise DeskWeaveError("SCHEMA_UNSUPPORTED", "备份格式不受支持。")
    if (
        any(
            type(value[key]) is not int or value[key] < (0 if key == "objectCount" else 1)
            for key in ("descriptorBytes", "databaseBytes", "objectCount", "totalBytes")
        )
        or any(
            type(value[key]) is not str or not value[key]
            for key in _FIELDS
            - {"descriptorBytes", "databaseBytes", "objectCount", "totalBytes", "storageVersion"}
        )
        or len(value["workspaceId"]) > 128
        or not re.fullmatch("[0-9a-f]{32}", value["backupId"])
        or any(
            not re.fullmatch("[0-9a-f]{64}", value[key])
            for key in ("descriptorSha256", "databaseSha256", "objectsSha256")
        )
    ):
        raise DeskWeaveError("STORAGE_CORRUPT", "备份完成清单内容无效。")
    try:
        datetime.strptime(value["completedAt"], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as error:
        raise DeskWeaveError("STORAGE_CORRUPT", "备份完成时间无效。") from error
    return raw, value


def _payload(
    source,
    target,
    workspace_id,
    descriptor,
    checkpoint,
    database,
    *,
    manifest=None,
    copy_objects=False,
):
    # Bind readback to the actual bytes sent to the exclusive output stream.
    expected, length = database
    digest, size = transfer(target.data, _DATABASE, checkpoint, expected=expected, length=length)
    with (
        bound_file(target.data, _DATABASE),
        checked_snapshot(
            target.data.path / _DATABASE,
            workspace_id,
            checkpoint,
            manifest_version=manifest["storageVersion"] if manifest is not None else None,
        ) as db,
    ):
        objects, total = transfer_objects(db, source, target, checkpoint, copy=copy_objects)

        def read_document(key):
            return target.document(key, checkpoint)

        def byte_length(identity):
            if identity not in target.verified:
                raise DeskWeaveError("STORAGE_CORRUPT", "运行计划引用了未登记的内容。")
            return target.verified[identity][-1]

        with _stored_data():
            check_control_history(db, read_document, checkpoint)
            check_operations(db, workspace_id, read_document, checkpoint)
            check_drafts(db, target.document_bytes, checkpoint)
            bindings = check_bindings(db, read_document, checkpoint)
            check_plans(db, workspace_id, read_document, checkpoint, byte_length, bindings)
    result = {
        "descriptorSha256": hashlib.sha256(descriptor).hexdigest(),
        "descriptorBytes": len(descriptor),
        "databaseSha256": digest,
        "databaseBytes": size,
        **objects,
        "totalBytes": total + size + len(descriptor),
    }
    if manifest is not None and any(manifest[key] != value for key, value in result.items()):
        raise DeskWeaveError("STORAGE_CORRUPT", "备份对象集合与完成清单不一致。")
    transfer(
        target.data, _DATABASE, checkpoint, expected=digest, length=size, verified=target.verified
    )
    return result


def _check_workspace(workspace, source):
    if workspace.closed:
        raise DeskWeaveError("WORKSPACE_CLOSED", "工作空间已关闭。")
    source.check()
    # Closing a second descriptor for the live database can release POSIX record
    # locks held by SQLite. Compare its identity without opening a raw stream.
    database = (source.data.path / _DATABASE).stat(follow_symlinks=False)
    with source.root.open(".engine.lock") as current:
        if (
            not os.path.samestat(
                os.fstat(current.fileno()), os.fstat(workspace._lock_file.fileno())
            )
            or not os.path.samestat(database, workspace._database_stat)
            or database.st_nlink != 1
        ):
            raise DeskWeaveError("RESOURCE_DENIED", "工作空间锁或数据库已被替换。")


def _summary(manifest, raw):
    return {
        "backupId": manifest["backupId"],
        "workspaceId": manifest["workspaceId"],
        "formatVersion": manifest["formatVersion"],
        "manifestResource": _MANIFEST,
        "manifestSha256": hashlib.sha256(raw).hexdigest(),
        "objectCount": manifest["objectCount"],
        "totalBytes": manifest["totalBytes"],
        "completedAt": manifest["completedAt"],
    }


def backup_workspace(
    workspace: Workspace,
    destination: Path,
    *,
    checkpoint: Callable[[], None] = lambda: None,
    _job=None,
) -> dict:
    """Create a complete snapshot under a previously nonexistent directory."""

    def check():
        checkpoint()
        if workspace.closed:
            raise DeskWeaveError("WORKSPACE_CLOSED", "工作空间已关闭。")

    check()
    backup_id = uuid.uuid4().hex if _job is None else _job.backup_id
    with (
        _completion() as publish,
        _storage_errors(),
        workspace._pin_backup(check, backup_id, job=_job is not None) as captured,
        layout(workspace.path) as source,
    ):
        _check_workspace(workspace, source)
        descriptor = _descriptor(source, "workspace.json", workspace.id)
        selection = {} if _job is None else {"selected_parent": _job.parent}
        with layout(destination, source=source, **selection) as target:
            target.root.write(_DESCRIPTOR, descriptor, exclusive=True, limit=MAX_FRAME)
            check()
            _check_workspace(workspace, source)
            with bound_file(target.data, _DATABASE, create=True) as output:
                database = copy_snapshot(
                    SnapshotSource(source.data.path / _DATABASE, captured), output, check
                )
            payload = _payload(
                source, target, workspace.id, descriptor, check, database, copy_objects=True
            )
            manifest = {
                "manifestVersion": _FORMAT,
                "backupId": backup_id,
                "workspaceId": workspace.id,
                "formatVersion": workspace.format_version,
                "storageVersion": _STORAGE_VERSION,
                "engineVersion": __version__,
                "sqliteVersion": sqlite3.sqlite_version,
                "completedAt": utc_time(),
                **payload,
            }
            raw = dumps(manifest)
            check()
            target.verify(payload["objectCount"], writing=True, checkpoint=check)
            result = _summary(manifest, raw)
            if _job is not None:
                # Persist the identity and result before making the manifest visible.
                # Never acquire the SQLite writer while holding the publication lock.
                _job.prepared(result, json_digest(list(target.root.identity)))

            @contextmanager
            def commit(temporary):
                # In a service job the file inventory can outlast the grant.
                # Authorize after that scan and after any wait for cancellation.
                fence = None
                if _job is not None:
                    target.verify(
                        payload["objectCount"], writing=True, pending=temporary, checkpoint=check
                    )
                    fence = _job.fence
                with workspace._backup_gate(check, publication=fence):
                    # A lock wait, or the last authorization check, can coincide
                    # with a change to the destination. Recheck the exact members
                    # and file versions without invoking callbacks in the gate.
                    target.verify(payload["objectCount"], writing=True, pending=temporary)
                    _check_workspace(workspace, source)
                    if (
                        read_metadata(source.root, "workspace.json") != descriptor
                        or read_metadata(target.root, _DESCRIPTOR) != descriptor
                    ):
                        raise DeskWeaveError("RESOURCE_DENIED", "工作空间描述已改变。")
                    with nullcontext() if _job is None else _job.publication():
                        yield

            publish(
                target.root,
                _MANIFEST,
                raw,
                commit,
                on_pre_replace_readback_error=(
                    None if _job is None else _job.record_pre_replace_readback_error
                ),
            )
            return result


@contextmanager
def checked_publication(path, parent, saved, *, checkpoint):
    """Read an uncertain publication in place. Never create or repair its files."""
    with _storage_errors(), layout(path, selected_parent=parent) as selected:
        checkpoint()
        if json_digest(list(selected.root.identity)) != saved["directory"]:
            raise DeskWeaveError("RESOURCE_DENIED", "备份目录已改变，请核对原作业。")
        expected = saved["publication"]
        raw, manifest = _manifest(selected, expected["manifestSha256"])
        if _summary(manifest, raw) != expected:
            raise DeskWeaveError("STORAGE_CORRUPT", "备份完成清单与原作业不一致。")
        descriptor = _descriptor(selected, _DESCRIPTOR, expected["workspaceId"])
        selected.verify(manifest["objectCount"], checkpoint=checkpoint)
        _payload(
            selected,
            selected,
            expected["workspaceId"],
            descriptor,
            checkpoint,
            (manifest["databaseSha256"], manifest["databaseBytes"]),
            manifest=manifest,
        )

        def recheck(*, final=False):
            # The interruptible scan can itself wait for the host. Check the
            # same open directory and file versions without host callbacks
            # immediately before each attempt to commit the settlement.
            selected.verify(
                manifest["objectCount"], checkpoint=None if final else checkpoint, recheck=True
            )
            if (
                read_metadata(selected.root, _MANIFEST) != raw
                or read_metadata(selected.root, _DESCRIPTOR) != descriptor
            ):
                raise DeskWeaveError("RESOURCE_DENIED", "备份在核对期间已改变。")
            selected.check()
            if not final:
                checkpoint()

        yield recheck


def _restore_source(backup, expected, checkpoint):
    raw, manifest = _manifest(backup, expected)
    descriptor = _descriptor(backup, _DESCRIPTOR, manifest["workspaceId"])
    if (
        len(descriptor) != manifest["descriptorBytes"]
        or hashlib.sha256(descriptor).hexdigest() != manifest["descriptorSha256"]
    ):
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间描述摘要或长度不匹配。")
    backup.verify(manifest["objectCount"], checkpoint=checkpoint)
    # An empty object inventory has no per-member cancellation check.
    checkpoint()
    return raw, manifest, descriptor


def _restore_files(backup, target, manifest, descriptor, checkpoint, *, copy):
    # A settlement reads the same database and object inventory on both sides.
    # Only the initial restore owns an exclusive destination.
    database = transfer(
        backup.data,
        _DATABASE,
        checkpoint,
        destination=target.data if copy else None,
        expected=manifest["databaseSha256"],
        length=manifest["databaseBytes"],
        verified=backup.verified,
    )
    _payload(
        backup,
        target,
        manifest["workspaceId"],
        descriptor,
        checkpoint,
        database,
        manifest=manifest,
        copy_objects=copy,
    )


def _recheck_restore(backup, target, raw, descriptor, count, *, pending=None, checkpoint=None):
    backup.verify(count, recheck=True, checkpoint=checkpoint)
    target.verify(
        count, writing=pending is not None, pending=pending, recheck=True, checkpoint=checkpoint
    )
    if (
        read_metadata(backup.root, _MANIFEST) != raw
        or read_metadata(backup.root, _DESCRIPTOR) != descriptor
        or (pending is None and read_metadata(target.root, "workspace.json") != descriptor)
    ):
        raise DeskWeaveError("RESOURCE_DENIED", "恢复来源或目标描述已改变。")
    backup.check()
    target.check()


def _restore_result(manifest, raw, restore_id, completed):
    return {
        "restoreId": restore_id,
        "backupId": manifest["backupId"],
        "workspaceId": manifest["workspaceId"],
        "formatVersion": manifest["formatVersion"],
        "manifestResource": _MANIFEST,
        "manifestSha256": hashlib.sha256(raw).hexdigest(),
        "integrity": "verified",
        "opened": False,
        "completedAt": completed,
    }


def restore_workspace(
    source: Path,
    destination: Path,
    *,
    expected_manifest_sha256: str | None = None,
    checkpoint: Callable[[], None] = lambda: None,
    _job=None,
) -> dict:
    """Verify a full backup in a new directory without opening the restored workspace."""
    checkpoint()
    source_root = None if _job is None else _job.source_root
    parent = None if _job is None else _job.parent
    if _job is not None and (
        source_root is None or parent is None or expected_manifest_sha256 is None
    ):
        raise DeskWeaveError("RESOURCE_DENIED", "恢复作业需要原备份与目标目录授权。")
    with (
        _completion() as publish,
        _storage_errors(),
        layout(source, selected_root=source_root) as backup,
    ):
        raw, manifest, descriptor = _restore_source(backup, expected_manifest_sha256, checkpoint)
        with layout(destination, source=backup, restore=True, selected_parent=parent) as target:
            _restore_files(backup, target, manifest, descriptor, checkpoint, copy=True)
            checkpoint()
            count = manifest["objectCount"]
            target.verify(count, writing=True, checkpoint=checkpoint)
            result = _restore_result(
                manifest, raw, uuid.uuid4().hex if _job is None else _job.restore_id, utc_time()
            )
            if _job is not None:
                _job.prepared(result, json_digest(list(target.root.identity)))

            @contextmanager
            def commit(temporary):
                checkpoint()
                gate = nullcontext() if _job is None else _job.publication()
                with gate as admit:
                    # Revalidate after acquiring the cancellation fence. No
                    # callback may run between this scan and publication.
                    _recheck_restore(backup, target, raw, descriptor, count, pending=temporary)
                    if _job is not None:
                        if not callable(admit):
                            raise DeskWeaveError("RESOURCE_DENIED", "恢复作业缺少发布授权。")
                        admit()
                    yield

            publish(target.root, "workspace.json", descriptor, commit)
            return result


@contextmanager
def checked_restoration(source, destination, source_root, parent, saved, *, checkpoint):
    """Check an interrupted restore in place. Never create, open or upgrade a workspace."""
    checkpoint()
    if source_root is None or parent is None:
        raise DeskWeaveError("RESOURCE_DENIED", "核对恢复结果需要原备份与目标目录授权。")
    expected = saved["publication"]
    with _stored_data():
        validate(
            "urn:deskweave:operation-results:1#/$defs/workspace.restore",
            expected,
            checkpoint=checkpoint,
        )
    with _storage_errors(), layout(source, selected_root=source_root) as backup:
        raw, manifest, descriptor = _restore_source(backup, expected["manifestSha256"], checkpoint)
        if expected != _restore_result(
            manifest, raw, expected["restoreId"], expected["completedAt"]
        ):
            raise DeskWeaveError("STORAGE_CORRUPT", "备份清单与原恢复结果不一致。")
        with layout(destination, restore=True, selected_parent=parent) as target:
            if json_digest(list(target.root.identity)) != saved["directory"]:
                raise DeskWeaveError("RESOURCE_DENIED", "恢复目录已改变，请核对原作业。")
            count = manifest["objectCount"]
            target.verify(count, checkpoint=checkpoint)
            if read_metadata(target.root, "workspace.json") != descriptor:
                raise DeskWeaveError("STORAGE_CORRUPT", "恢复后的工作空间描述与备份不一致。")
            _restore_files(backup, target, manifest, descriptor, checkpoint, copy=False)

            def recheck(*, final=False):
                _recheck_restore(
                    backup, target, raw, descriptor, count, checkpoint=None if final else checkpoint
                )
                if not final:
                    checkpoint()

            recheck()
            yield recheck
