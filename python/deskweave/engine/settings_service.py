"""Publish workspace settings and their command receipt at the same SQLite boundary."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from deskweave.adapters import settings_receipts
from deskweave.adapters.receipts import find_receipt, write_receipt
from deskweave.adapters.runtime_settings import (
    needs_restart_version,
    read_settings_state,
    reserve_restart_version,
    write_runtime_settings,
)
from deskweave.adapters.workspace import utc_time
from deskweave.domain.settings import Settings
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_SAFE_INTEGER, dumps


def snapshot_for(session, snapshot):
    if "platform-settings-v1" in session.capabilities:
        return snapshot
    # A snapshot without a platform uses the original Windows defaults.
    if snapshot["platform"] != "windows":
        raise DeskWeaveError(
            "SCHEMA_UNSUPPORTED", "读取当前平台的设置需要协商 platform-settings-v1。"
        )
    return {key: value for key, value in snapshot.items() if key != "platform"}


def _response(session, result):
    return {**result, "snapshot": snapshot_for(session, result["snapshot"])}


def _reserve(version):
    if version >= MAX_SAFE_INTEGER:
        raise DeskWeaveError("LIMIT_EXCEEDED", "工作空间设置版本已达到上限。")
    return version + 1


@dataclass
class _Publication:
    """Resolve a lost commit acknowledgement using both sides of the same write."""

    before: tuple
    after: tuple | None = None
    receipt: dict | None = None

    def committed(self, db):
        if self.after is None:
            return False
        current = read_settings_state(db)
        expected = self.receipt
        if expected is None:
            # Only the restart version was reserved. No host edit was stored.
            if current == self.before:
                return False
        else:
            row = find_receipt(db, expected["client_id"], expected["request_id"])
            if row is None and current == self.before:
                return False
            if (
                row is None
                or any(row[k] != v for k, v in expected.items() if k != "result")
                or (row["result"] != dumps(expected["result"]).decode())
            ):
                raise DeskWeaveError("STORAGE_CORRUPT", "工作空间设置提交的回执不一致。")
        if current != self.after:
            raise DeskWeaveError("STORAGE_CORRUPT", "无法核对已提交的工作空间设置。")
        return True


class WorkspaceSettings:
    """Serialize host edits, public writes and run admission with the workspace."""

    def __init__(self, workspace, platform, state):
        self.workspace = workspace
        self._stored = state
        _, overrides, restart = state
        self._layers = Settings(platform, workspace=(restart, overrides))
        self._pending = None
        self._resolving = False

    def _resolve(self):
        change = self._pending
        if change is None:
            return
        if self._resolving:
            raise DeskWeaveError("RESOURCE_DENIED", "正在核对上次设置提交。", retry="afterQuery")
        # Do not provide stale settings to run admission while the result of
        # a write is unknown. If readback fails, keep the request for later.
        self._resolving = True
        try:
            with self.workspace.transaction() as db:
                committed = change.committed(db)
        finally:
            self._resolving = False
        if committed:
            self._stored = change.after
            if change.receipt is not None:
                version, overrides, _ = self._stored
                keys = [item["key"] for item in change.receipt["result"]["changes"]]
                self._layers.reconcile(version, overrides, keys)
        self._pending = None

    def _check_state(self, db):
        current = read_settings_state(db)
        if current != self._stored:
            raise DeskWeaveError(
                "SETTINGS_CONFLICT",
                "工作空间设置已由其他实例修改，请重新打开。",
                retry="afterQuery",
                details={
                    "currentVersion": current[2],
                    "currentBaseVersion": self._layers.read("user")["version"],
                },
            )

    @contextmanager
    def _write(self):
        change = _Publication(self._stored)
        try:
            with self.workspace.transaction(
                isolated=True,
                before_commit=self.workspace.check_deadline,
                confirm_commit=change.committed,
            ) as db:
                yield db, change
        except BaseException:
            if change.after is not None:
                self._pending = change
            raise
        if change.after is not None:
            self._stored = change.after

    def read(self, scope):
        with self.workspace.serialized():
            self._resolve()
            return self._layers.read(scope)

    def update(self, params):
        """Keep host values transient, reserving only a version for the next Engine."""
        with self.workspace.serialized():
            self._resolve()
            with self._layers.staged(params) as result:
                if any(item["changed"] for item in result["changes"]):
                    snapshot = result["snapshot"]
                    if snapshot["scope"] == "user":
                        snapshot = self._layers.read("workspace")
                    restart = _reserve(snapshot["version"])
                    version, overrides, previous = self._stored
                    if restart > previous:
                        with self._write() as (db, change):
                            self._check_state(db)
                            reserve_restart_version(db, restart)
                            change.after = version, overrides, restart
            return result

    def _recover(self, session, row, *, payload_hash=None):
        if (
            not session.local
            or "settings.write" not in session.permissions
            or row["client_id"] != session.client_id
            or row["authorization_ref"] != session.client_id
            or row["authorization_version"] != session.authorization_version
            or row["subject_id"] != self.workspace.id
        ):
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此设置回执。")
        if payload_hash is not None and row["payload_hash"] != payload_hash:
            raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")
        self._resolve()
        result = settings_receipts.read_result(row, self.workspace.check_deadline)
        return _response(session, result)

    def _save(self, session, params, request_id, *, limit, clock):
        if not session.local or "settings.write" not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前授权不能写入工作空间设置。")
        checkpoint = self.workspace.check_deadline
        payload_hash = settings_receipts.request_hash(params, checkpoint)
        self._resolve()
        # Dispatch holds the workspace lock. Enter the layer lock after finding
        # no receipt and publish the proposed layer only after SQLite settles.
        with ExitStack() as pending:
            with self._write() as (db, change):
                row = find_receipt(db, session.client_id, request_id)
                if row is not None:
                    if row["method"] != "settings.update":
                        raise DeskWeaveError("REQUEST_CONFLICT", "请求标识已用于另一项修改。")
                    return self._recover(session, row, payload_hash=payload_hash)
                if params["scope"] != "workspace" or any(
                    item["key"] not in settings_receipts.KEYS for item in params["updates"]
                ):
                    self._layers.check_unique_updates(params["updates"])
                    raise DeskWeaveError(
                        "METHOD_UNAVAILABLE", "仅支持保存工作空间的排队上限和接管策略。"
                    )
                self._check_state(db)
                overrides = self._stored[1].copy()
                result = pending.enter_context(self._layers.staged(params, persisted=overrides))
                response = _response(session, result)
                dumps(response, max_bytes=limit, checkpoint=checkpoint)
                for item in params["updates"]:
                    if item["op"] == "set":
                        overrides[item["key"]] = item["value"]
                    else:
                        overrides.pop(item["key"], None)
                snapshot = result["snapshot"]
                version = snapshot["version"]
                restart = (
                    _reserve(version) if needs_restart_version(snapshot, overrides) else version
                )
                if (version, overrides, restart) != self._stored:
                    write_runtime_settings(db, version, overrides, restart_version=restart)
                change.receipt = dict(
                    client_id=session.client_id,
                    request_id=request_id,
                    method="settings.update",
                    subject_kind="settings",
                    subject_id=self.workspace.id,
                    authorization_ref=session.client_id,
                    authorization_version=session.authorization_version,
                    payload_hash=payload_hash,
                    result=result,
                    created_at=utc_time(clock()),
                )
                write_receipt(db, **change.receipt)
                change.after = version, overrides, restart
        return response
