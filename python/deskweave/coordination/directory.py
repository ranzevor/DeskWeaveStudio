from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import sys
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path

from deskweave.adapters.workspace_files import only_engine_locks
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads
from deskweave.transport.native._common import InitializationError, Resource, closed

if sys.platform == "win32":
    from . import _windows as backend
else:
    from . import _posix as backend


def read_bounded(stream, limit):
    data = bytearray()
    while len(data) <= limit:
        block = stream.read(min(8192, limit + 1 - len(data)))
        if not block:
            return bytes(data)
        data.extend(block)
    raise DeskWeaveError("LIMIT_EXCEEDED", "协调记录超过大小限制。")


class OwnedFile(Resource):
    def __init__(self, owner, stream):
        self.owner, self.stream = owner, stream

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def close(self):
        with self.owner._lock:
            try:
                self.stream.close()
            except BaseException:
                self.owner._failed.add(self)
                raise
            self.owner._failed.discard(self)
            self.owner._streams.discard(self)


class Directory(Resource):
    def __init__(self, path, *, principal=None, _parent=None, _mode="ensure"):
        if _parent is None:
            self.path = Path(path).resolve(strict=True)
        else:
            if _mode == "ensure":
                self._name(path)
            elif (
                _mode not in {"existing", "exclusive"}
                or not path
                or path in {".", ".."}
                or "\x00" in path
                or Path(path).name != path
                or (os.name == "nt" and (":" in path or path.endswith((".", " "))))
            ):
                raise DeskWeaveError("INVALID_ARGUMENT", "工作空间目录名称无效。")
            self.path = _parent.path / path
        self._lock = threading.RLock()
        self._closed = False
        self.stopped = threading.Event()
        self.principal = principal
        self._raw = None
        self._failed, self._streams = set(), set()
        self._pending_removals = {}
        try:
            if _parent is None:
                self._raw = backend.Directory(self.path, principal=principal)
            else:
                self._raw = backend.Directory(path, parent=_parent._raw, mode=_mode)
            self.identity = self._raw.identity
        except InitializationError as error:
            self._raw = error.resource
            self._abort_initialization(error)
            raise

    @staticmethod
    def _name(value):
        if (
            type(value) is not str
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value)
            or value in {".", ".."}
        ):
            raise ValueError("协调文件名无效。")
        return value

    def remove_pending(self, stream):
        name = self._pending_removals[stream]
        try:
            self._raw.unlink(stream, name)
        except FileNotFoundError:
            pass
        del self._pending_removals[stream]
        stream.close()

    def retry(self):
        for stream in tuple(self._pending_removals):
            self.remove_pending(stream)
        for resource in tuple(self._failed):
            resource.close()
            self._failed.discard(resource)

    def check(self):
        with self._lock:
            if self._closed:
                raise closed()
            self.retry()
            try:
                current = backend.Directory(self.path, principal=self.principal)
            except InitializationError as error:
                self._failed.add(error.resource)
                raise
            except (OSError, RuntimeError) as error:
                raise DeskWeaveError("RESOURCE_DENIED", "目录对象已改变。") from error
            self._failed.add(current)
            try:
                if current.identity != self.identity:
                    raise DeskWeaveError("RESOURCE_DENIED", "目录对象已改变。")
            except BaseException as error:
                current._abort(error)
                self._failed.discard(current)
                raise
            else:
                current.close()
                self._failed.discard(current)

    def open(self, name, *, write=False, create=False, exclusive=False, delete=False):
        with self._lock:
            self.check()
            try:
                stream = self._raw.open(
                    self._name(name), write=write, create=create, exclusive=exclusive, delete=delete
                )
            except InitializationError as error:
                self._failed.add(error.resource)
                raise
            result = OwnedFile(self, stream)
            self._streams.add(result)
            return result

    def take_file(self, name, *, write=False, create=False):
        """Transfer lifetime to the workspace, independent of directory teardown."""
        with self._lock:
            owned = self.open(name, write=write, create=create)
            self._streams.remove(owned)
            return owned.stream

    @contextmanager
    def subdirectory(self, name, *, mode="ensure"):
        with self._lock:
            self.check()
            try:
                child = Directory(name, _parent=self, _mode=mode)
            except InitializationError as error:
                self._failed.add(error.resource)
                raise
        try:
            self.check()
            child.check()
            yield child
        finally:
            try:
                child.close()
            except BaseException:
                with self._lock:
                    self._failed.add(child)
                raise

    @contextmanager
    def writable_file(self, name):
        """Create in the held directory, then verify the named file around a path-only API."""

        def selected(*, create=False):
            try:
                return self.open(name, write=create, create=create)
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ELOOP, errno.EISDIR, errno.ENOTDIR):
                    raise
                raise DeskWeaveError("RESOURCE_DENIED", "工作空间文件已改变。") from error

        with selected(create=True) as held:
            self.check()
            try:
                yield self.path / name
            finally:
                with selected() as current:
                    if backend.file_identity(held) != backend.file_identity(current):
                        raise DeskWeaveError("RESOURCE_DENIED", "工作空间文件已改变。")
                self.check()

    def sync(self):
        self.check()
        if sys.platform != "win32":
            os.fsync(self._raw.fd)

    def entries(self):
        self.check()
        target = self.path if sys.platform == "win32" else self._raw.fd
        with os.scandir(target) as entries:
            for entry in entries:
                yield entry.name
        self.check()

    def only_engine_locks(self):
        with self._lock:
            self.check()
            target = self.path if sys.platform == "win32" else self._raw.fd
            empty = only_engine_locks(target)
            self.check()
            return empty

    def read(self, name, *, limit=16384):
        try:
            stream = self.open(name)
        except FileNotFoundError:
            return None
        with stream:
            data = read_bounded(stream, limit)
        self.check()
        return data

    def _matches_file(self, name, held):
        try:
            with self._raw.open(name) as current:
                return backend.file_identity(held) == backend.file_identity(current)
        except (OSError, DeskWeaveError):
            return False

    def write(
        self,
        name,
        data,
        *,
        exclusive=False,
        limit=16384,
        commit_guard=None,
        on_pre_replace_readback_error=None,
    ):
        if type(data) is not bytes or len(data) > limit:
            raise ValueError("协调记录应为限制范围内的字节。")
        name = self._name(name)
        temporary = ".tmp-" + secrets.token_hex(16)
        stream = self.open(temporary, write=True, exclusive=True, delete=True)
        published = attempted = False
        readback_error = None
        try:
            offset = 0
            while offset < len(data):
                count = stream.write(data[offset:])
                if not count:
                    raise OSError("协调记录写入中断。")
                offset += count
            stream.flush()
            os.fsync(stream.fileno())
            guard = commit_guard(temporary) if commit_guard is not None else nullcontext()
            with guard, self._lock:
                self.check()
                if commit_guard is not None:
                    stream.seek(0)
                    matches = self._matches_file(temporary, stream)
                    if matches:
                        try:
                            matches = read_bounded(stream, limit) == data
                        except OSError as failure:
                            if (
                                on_pre_replace_readback_error is not None
                                and failure.errno == errno.EIO
                            ):
                                readback_error = failure
                            raise
                    if not matches:
                        raise DeskWeaveError("RESOURCE_DENIED", "待发布的工作空间记录已改变。")
                attempted = True
                self._raw.replace(stream, temporary, name, exclusive=exclusive)
                published = True
                self.check()
                if commit_guard is not None:
                    stream.close()
        except BaseException as error:
            uncertain = False
            try:
                with self._lock:
                    # A failed directory sync can follow a successful rename.
                    # On Windows an unlink by handle could then delete the result.
                    remove = not published
                    if commit_guard is not None and remove:
                        remove = self._matches_file(temporary, stream)
                        if attempted and not remove:
                            published = self._matches_file(name, stream)
                            uncertain = not published
                    if remove:
                        self._pending_removals[stream] = temporary
                        self.remove_pending(stream)
                    else:
                        stream.close()
            except BaseException as closing:
                raise BaseExceptionGroup("协调记录写入与清理失败。", [error, closing]) from None
            if (
                on_pre_replace_readback_error is not None
                and readback_error is error
                and not attempted
                and not published
                and not uncertain
                and remove
            ):
                # The original temporary was removed and the marker was not attempted.
                on_pre_replace_readback_error(error)
            if (
                commit_guard is not None
                and (published or uncertain)
                and isinstance(error, Exception)
            ):
                message = (
                    "完成标记已发布，确认失败，请核对目标目录。"
                    if published
                    else "无法确认完成标记的发布结果，请核对目标目录。"
                )
                raise DeskWeaveError("STORAGE_ERROR", message, retry="afterQuery") from error
            raise
        else:
            if commit_guard is None:
                stream.close()

    def remove(self, name, *, matches):
        def verify(stream):
            try:
                data = read_bounded(stream, 16384)
            except DeskWeaveError:
                return False
            return matches(data)

        return self.remove_verified(name, matches=verify)

    def remove_verified(self, name, *, matches):
        """Keep the verified file open until the bound directory unlinks it."""
        try:
            stream = self.open(name, write=True, delete=True)
        except FileNotFoundError:
            return False
        with stream:
            if not matches(stream):
                return False
            with self._lock:
                self.check()
                self._raw.unlink(stream, self._name(name))
            return True

    def close(self):
        self.stopped.set()
        with self._lock:
            self._closed = True
            errors = []
            for stream in tuple(self._pending_removals):
                try:
                    self.remove_pending(stream)
                except BaseException as error:
                    errors.append(error)
            for resource in self._streams | self._failed:
                if resource in self._pending_removals:
                    continue
                try:
                    resource.close()
                    self._failed.discard(resource)
                except BaseException as error:
                    errors.append(error)
            if self._raw is not None and not self._pending_removals:
                try:
                    self._raw.close()
                except BaseException as error:
                    errors.append(error)
            if errors:
                raise BaseExceptionGroup("目录资源关闭失败。", errors)


class StartupLock(Resource):
    def __init__(self, directory, budget, *, name=".engine-start.lock", create=True):
        self.directory = directory
        self.stream = directory.open(name, write=True, create=create)
        self.acquired = False
        wake = budget.cancel or threading.Event()
        try:
            while True:
                budget.check_time()
                if backend.acquire(self.stream):
                    self.acquired = True
                    break
                wake.wait(budget.check_time())
            directory.check()
            with directory.open(name) as current:
                if backend.file_identity(current) != backend.file_identity(self.stream):
                    raise DeskWeaveError("RESOURCE_DENIED", "启动锁对象已改变。")
            budget.check_time()
        except BaseException as error:
            self._abort_initialization(error)
            raise

    def close(self):
        if self.stream is not None:
            if self.acquired:
                backend.release(self.stream)
                self.acquired = False
            self.stream.close()
            self.stream = None


class WorkspaceIdentity(Resource):
    def __init__(self, path, *, create=False, _expected_object=None):
        if type(create) is not bool:
            raise ValueError("工作空间创建选项无效。")
        path = Path(path)
        # A selected directory must never be recreated from its locator on reopen.
        if create and _expected_object is None:
            path.mkdir(parents=True, exist_ok=True)
        try:
            self.directory = Directory(path)
        except (FileNotFoundError, NotADirectoryError, RuntimeError) as error:
            if _expected_object is None:
                raise
            raise DeskWeaveError("RESOURCE_DENIED", "工作空间目录已改变。") from error
        self.path = self.directory.path
        self.object = self.directory.identity
        self.workspace = None
        try:
            if _expected_object is not None and self.object != _expected_object:
                raise DeskWeaveError("RESOURCE_DENIED", "工作空间目录已改变。")
            self.workspace = self.read_workspace()
            if self.workspace is None and not create:
                raise DeskWeaveError("WORKSPACE_NOT_FOUND", "目录中没有工作空间。")
            self.key = hashlib.sha256(dumps(list(self.object))).hexdigest()
        except BaseException as error:
            self._abort_initialization(error)
            raise

    def read_workspace(self):
        data = self.directory.read("workspace.json", limit=1048576)
        if data is None:
            return None
        value = loads(data)
        if type(value) is not dict or value.get("formatVersion") != "1.0":
            raise DeskWeaveError("SCHEMA_UNSUPPORTED", "工作空间格式不受支持。")
        identity = value.get("id")
        if type(identity) is not str or not 1 <= len(identity) <= 128:
            raise DeskWeaveError("INVALID_ARGUMENT", "工作空间身份无效。")
        return identity

    def check(self, expected=None, *, allow_missing=False):
        self.directory.check()
        identity = self.read_workspace()
        selected = self.workspace if expected is None else expected
        if identity is None and self.workspace is None and allow_missing:
            return None
        if selected is not None and identity != selected:
            raise DeskWeaveError("RESOURCE_DENIED", "工作空间身份已改变。")
        return identity

    def check_creation(self, expected, *, before_lock=False):
        if self.check(expected, allow_missing=True) is not None:
            return
        if self.directory.only_engine_locks():
            return
        if before_lock:
            # The winner may be publishing its descriptor. Recheck under the existing lock.
            try:
                with self.directory.open(".engine-start.lock"):
                    return
            except FileNotFoundError:
                pass
        if self.check(expected, allow_missing=True) is None:
            raise DeskWeaveError("INVALID_ARGUMENT", "新工作空间需要空目录。")

    def lock(self, budget, *, create=True):
        self.check()
        try:
            return StartupLock(self.directory, budget, create=create)
        except FileNotFoundError as error:
            if create:
                raise
            raise DeskWeaveError("TRANSPORT_CLOSED", "工作空间执行服务尚未启动。") from error

    def close(self):
        self.directory.close()


def restore_directory(local, path):
    # Durable operation receipts must remain readable after a new logon.
    if sys.platform == "win32":
        backend.make_private(path, local, persistent=True)
    else:
        backend.make_private(path, local)
    return Directory(path, principal=local)


def runtime_directory(local, path=None):
    if path is None:
        key = hashlib.sha256(
            dumps([local.identity.user_id, local.identity.os_session_id])
        ).hexdigest()[:12]
        base = backend.runtime_base()
        if sys.platform != "win32":
            selected = Directory(base, principal=local)
            try:
                selected.close()
            except BaseException as error:
                raise InitializationError(selected, [error]) from None
        path = base / ("dw-" + key)
    path = Path(path).absolute()
    backend.make_private(path, local)
    return Directory(path, principal=local)
