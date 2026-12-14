"""Host-selected, one-use backup destinations. Only opaque references cross the RPC boundary."""

from __future__ import annotations

import math
import os
import time
from pathlib import Path

from deskweave.coordination.directory import Directory
from deskweave.errors import DeskWeaveError
from deskweave.json import digest


def denied():
    return DeskWeaveError("RESOURCE_DENIED", "请在本地重新选择备份位置。")


def local(session):
    if not session.local or "workspace.manage" not in session.permissions:
        raise DeskWeaveError("ACCESS_DENIED", "备份需要本地工作空间管理权限。")
    session.revalidate()


class OutputSelection:
    """Keep the selected parent open so replacement cannot redirect a write."""

    def __init__(
        self, engine, session, path, *, expected_parent, lifetime, existing=False, not_after=None
    ):
        local(session)
        if (
            type(lifetime) not in (float, int)
            or lifetime <= 0
            or lifetime > 9_007_199_254_740_991
            or not math.isfinite(lifetime)
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "备份位置授权期限无效。")
        if not_after is not None and (
            type(not_after) not in (int, float) or not math.isfinite(not_after)
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "原生目录授权截止时间无效。")
        self.not_after = not_after
        self.session = session
        self.clock, self.monotonic = engine.clock, engine.monotonic
        self.expires = self.clock() + lifetime
        self.deadline = self.monotonic() + lifetime
        self.expired = False
        if not isinstance(path, (str, Path)) or not path or "\x00" in str(path):
            raise DeskWeaveError("INVALID_ARGUMENT", "备份位置无效。")
        original = Path(path)
        if (
            not original.is_absolute()
            or not original.name
            or original.name in {".", ".."}
            or (os.name == "nt" and (":" in original.name or original.name.endswith((".", " "))))
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "请选择独立的备份目录。")
        self.original = original
        self.parent = Directory(original.parent)
        try:
            if expected_parent is not None and self.parent.identity != tuple(expected_parent):
                raise denied()
            self.path = self.parent.path / original.name
            self.output_ref = digest({"parent": list(self.parent.identity), "name": original.name})
            if not existing:
                self.check_new()
            self.check()
        except BaseException:
            engine.backups.discard(self)
            raise

    def due(self):
        if (
            self.clock() >= self.expires
            or self.monotonic() >= self.deadline
            or (self.not_after is not None and time.monotonic() >= self.not_after)
        ):
            self.expired = True
        return self.expired

    def check_time(self):
        if self.due():
            raise denied()

    def check_path(self):
        self.parent.check()
        try:
            if self.original.parent.resolve(strict=True) != self.parent.path:
                raise denied()
        except (OSError, RuntimeError) as error:
            raise denied() from error

    def check(self):
        self.check_time()
        self.session.revalidate()
        self.check_path()
        self.check_time()

    def check_new(self):
        self.check()
        try:
            self.path.stat(follow_symlinks=False)
        except FileNotFoundError:
            return
        raise DeskWeaveError("INVALID_ARGUMENT", "备份目标必须是新目录。")

    def close(self):
        try:
            self.parent.close()
        except ExceptionGroup as error:
            raise DeskWeaveError(
                "STORAGE_UNAVAILABLE", "备份目录暂时无法关闭。", retry="afterQuery"
            ) from error
