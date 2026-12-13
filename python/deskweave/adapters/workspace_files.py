"""Workspace initialization primitives shared by embedded and coordinated writers."""

from __future__ import annotations

import ctypes as c
import errno
import os
import sys

RENAME_EXCL = 0x4
RENAME_NOREPLACE = 0x1


def only_engine_locks(directory):
    with os.scandir(directory) as entries:
        return all(entry.name in {".engine.lock", ".engine-start.lock"} for entry in entries)


def publish_new(source, target, *, directory_fd=None):
    if sys.platform == "win32":
        # The embedded writer supplies absolute paths. Windows rename never replaces a file.
        os.rename(source, target)
        return
    if directory_fd is None:
        if not os.path.isabs(source) or not os.path.isabs(target):
            raise ValueError("工作空间描述文件需要绝对路径或已打开的父目录。")
        # Absolute paths ignore both directory descriptors.
        directory_fd = -1
    # No interval with two hard links: a concurrent reader rejects multiply linked metadata.
    name, flag = (
        ("renameatx_np", RENAME_EXCL)
        if sys.platform == "darwin"
        else ("renameat2", RENAME_NOREPLACE)
    )
    rename = getattr(c.CDLL(None, use_errno=True), name, None)
    if rename is None:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))
    rename.argtypes = (c.c_int, c.c_char_p, c.c_int, c.c_char_p, c.c_uint)
    rename.restype = c.c_int
    if rename(directory_fd, os.fsencode(source), directory_fd, os.fsencode(target), flag) != 0:
        code = c.get_errno()
        raise OSError(code, os.strerror(code))
