"""One-use selections for an entire backup and a new workspace directory."""

from __future__ import annotations

import hashlib
import math
import os
import time
from pathlib import Path

from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, MAX_SAFE_INTEGER, digest
from deskweave.transport.native._common import Resource

from .directory import Directory


def denied():
    return DeskWeaveError("RESOURCE_DENIED", "请重新选择原备份及恢复位置。")


def selected_path(path):
    if not isinstance(path, (str, Path)) or not path or "\x00" in str(path):
        raise DeskWeaveError("INVALID_ARGUMENT", "请选择本地目录。")
    path = Path(path)
    if (
        not path.is_absolute()
        or not path.name
        or path.name in {".", ".."}
        or (os.name == "nt" and (":" in path.name or path.name.endswith((".", " "))))
    ):
        raise DeskWeaveError("INVALID_ARGUMENT", "请选择独立的备份或恢复目录。")
    return path


class Selection(Resource):
    def __init__(self, path, *, source, lifetime, existing=False):
        if (
            type(lifetime) not in (float, int)
            or not 0 < lifetime <= MAX_SAFE_INTEGER
            or not math.isfinite(lifetime)
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "目录授权期限无效。")
        self.deadline = time.monotonic() + lifetime
        self.expires = time.time() + lifetime
        self._expired = False
        self.source = source
        original = selected_path(path)
        self.locator = original if source else original.parent
        try:
            self.directory = Directory(self.locator)
        except (OSError, RuntimeError) as error:
            raise denied() from error
        try:
            self.path = self.directory.path if source else self.directory.path / original.name
            self.manifest = self._manifest() if source else None
            self.check(new=not existing)
        except BaseException as error:
            self._abort_initialization(error)
            raise

    def _manifest(self):
        raw = self.directory.read("manifest.json", limit=MAX_FRAME)
        if raw is None:
            raise DeskWeaveError("STORAGE_CORRUPT", "所选备份缺少完成清单。")
        return hashlib.sha256(raw).hexdigest()

    def expired(self):
        if time.monotonic() >= self.deadline or time.time() >= self.expires:
            self._expired = True
        return self._expired

    def check_time(self):
        if self.expired():
            raise denied()

    def check(self, *, new=False):
        self.check_time()
        self.directory.check()
        try:
            if self.locator.resolve(strict=True) != self.directory.path:
                raise denied()
            if self.source:
                if self._manifest() != self.manifest:
                    raise denied()
            elif new:
                try:
                    self.path.stat(follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise DeskWeaveError("INVALID_ARGUMENT", "恢复目标必须是尚未创建的新目录。")
        except (OSError, RuntimeError) as error:
            raise denied() from error
        self.check_time()

    def close(self):
        self.directory.close()


def selection_hash(source, destination):
    # A new choice may authorize verification of this location, never a new copy.
    return digest(
        {
            "backup": list(source.directory.identity),
            "manifest": source.manifest,
            "parent": list(destination.directory.identity),
            "name": destination.path.name,
        }
    )
