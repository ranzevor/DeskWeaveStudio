"""Bound source and destination files for complete workspace copies."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from deskweave.adapters.backup_snapshot import references, snapshot_content
from deskweave.adapters.blobs import BLOCK, MAX_BLOB
from deskweave.coordination.directory import Directory, backend
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_FRAME, loads

_DATABASE = "workspace.db"
_DOCUMENT_LIMIT = 33_554_432


def _expect(directory, names, *, writing=False):
    pending = set(names)
    for name in directory.entries():
        if name not in pending:
            if writing:
                raise DeskWeaveError("INVALID_ARGUMENT", "目标目录中已出现其他内容。")
            raise DeskWeaveError("STORAGE_CORRUPT", "备份含有清单以外的文件。")
        pending.remove(name)
    if pending:
        raise DeskWeaveError("STORAGE_CORRUPT", "备份或恢复目录缺少必要内容。")


def _version(stream):
    info = os.fstat(stream.fileno())
    return (
        backend.file_identity(stream),
        backend.file_change_time(stream),
        info.st_mtime_ns,
        info.st_size,
    )


@dataclass(frozen=True)
class Layout:
    parent: Directory
    root: Directory
    data: Directory
    objects: Directory
    content: Directory
    empty: tuple[Directory, ...]
    verified: dict[str, tuple] = field(default_factory=dict)

    def check(self):
        for directory in (
            self.parent,
            self.root,
            self.data,
            self.objects,
            self.content,
            *self.empty,
        ):
            directory.check()

    def verify(self, count, *, writing=False, checkpoint=None, pending=None, recheck=False):
        self.check()
        if writing and pending is None:
            for directory in (
                self.content,
                self.objects,
                self.data,
                *self.empty,
                self.root,
                self.parent,
            ):
                directory.sync()
                checkpoint()
        if writing or recheck:
            self._recheck(self.data, _DATABASE)
        names = {"data", "objects"}
        if pending is not None:
            names.add(pending)
        if self.empty:
            if not writing:
                names.add("workspace.json")
            for directory in self.empty:
                names.add(directory.path.name)
                _expect(directory, (), writing=writing)
        else:
            names.add("descriptor.json")
            if not writing:
                names.add("manifest.json")
        _expect(self.root, names, writing=writing)
        _expect(self.data, {_DATABASE}, writing=writing)
        _expect(self.objects, {"sha256"}, writing=writing)
        actual = 0
        for name in self.content.entries():
            if checkpoint is not None:
                checkpoint()
            if writing or recheck:
                self._recheck(self.content, name)
            actual += 1
        if actual != count:
            raise DeskWeaveError("STORAGE_CORRUPT", "备份对象集合与快照不一致。")

    def _recheck(self, directory, name):
        if name not in self.verified:
            raise DeskWeaveError("RESOURCE_DENIED", "目标文件集合已改变。")
        with directory.open(name) as stream:
            if _version(stream) != self.verified[name]:
                raise DeskWeaveError("RESOURCE_DENIED", "已校验的目标文件被替换或改变。")

    def document_bytes(self, identity):
        with bound_file(self.content, identity) as stream:
            raw = stream.read(_DOCUMENT_LIMIT + 1)
        if len(raw) > _DOCUMENT_LIMIT or hashlib.sha256(raw).hexdigest() != identity:
            raise DeskWeaveError("STORAGE_CORRUPT", "备份文档摘要不匹配。")
        return raw

    def document(self, identity, checkpoint):
        return loads(
            self.document_bytes(identity), max_bytes=_DOCUMENT_LIMIT, checkpoint=checkpoint
        )


@contextmanager
def layout(path: Path, *, source=None, restore=False, selected_parent=None, selected_root=None):
    path = Path(path).absolute()
    if not path.name or path.name == "..":
        raise DeskWeaveError("INVALID_ARGUMENT", "需要独立的工作空间或备份目录。")
    mode = "existing" if source is None else "exclusive"
    if selected_root is not None:
        selected_root.check()
        if source is not None or path != selected_root.path:
            raise DeskWeaveError("RESOURCE_DENIED", "备份来源与原授权不符。")
    with ExitStack() as stack:
        if selected_parent is None:
            parent = stack.enter_context(Directory(path.parent))
        else:
            parent = selected_parent
            parent.check()
            if parent.path != path.parent:
                raise DeskWeaveError("RESOURCE_DENIED", "备份位置与原授权不符。")
        if source is not None:
            # A short Windows name or an extended path can denote the very same
            # directory despite having no common lexical prefix with the source.
            if parent.identity == source.root.identity:
                raise DeskWeaveError("INVALID_ARGUMENT", "目标不能位于源目录中。")
            for path_above in parent.path.parents:
                with Directory(path_above) as ancestor:
                    if ancestor.identity == source.root.identity:
                        raise DeskWeaveError("INVALID_ARGUMENT", "目标不能位于源目录中。")
            source.check()
            parent.check()

        def child(owner, name):
            return stack.enter_context(owner.subdirectory(name, mode=mode))

        root = child(parent, path.name) if selected_root is None else selected_root
        data = child(root, "data")
        objects = child(root, "objects")
        content = child(objects, "sha256")
        empty = (
            tuple(child(root, name) for name in ("staging", "recovery", "exports"))
            if restore
            else ()
        )
        result = Layout(parent, root, data, objects, content, empty)
        result.check()
        yield result


@contextmanager
def bound_file(directory, name, *, create=False):
    with directory.open(name, write=create, exclusive=create) as stream:
        yield stream
        if create:
            stream.flush()
            os.fsync(stream.fileno())
        with directory.open(name) as current:
            if not os.path.samestat(os.fstat(current.fileno()), os.fstat(stream.fileno())):
                raise DeskWeaveError("RESOURCE_DENIED", "备份或恢复文件已被替换。")


def read_metadata(directory, name):
    value = directory.read(name, limit=MAX_FRAME)
    if value is None:
        raise DeskWeaveError("STORAGE_CORRUPT", "缺少工作空间描述或完成清单。")
    return value


def _write(stream, data, checkpoint):
    view = memoryview(data)
    while view:
        checkpoint()
        written = stream.write(view[:BLOCK])
        if not written:
            raise OSError("备份或恢复写入中断。")
        view = view[written:]


@dataclass(frozen=True)
class SnapshotSource:
    path: Path
    on_snapshot: Callable[[int], None]


def copy_snapshot(source: SnapshotSource, destination, checkpoint):
    raw = memoryview(snapshot_content(source.path, checkpoint, on_snapshot=source.on_snapshot))
    digest = hashlib.sha256()
    for offset in range(0, len(raw), BLOCK):
        block = raw[offset : offset + BLOCK]
        _write(destination, block, checkpoint)
        digest.update(block)
    return digest.hexdigest(), len(raw)


def _block(stream, size):
    data = bytearray()
    while len(data) < size:
        part = stream.read(size - len(data))
        if not part:
            raise DeskWeaveError("STORAGE_CORRUPT", "备份文件内容不完整。")
        data.extend(part)
    return data


def transfer(
    directory,
    name,
    checkpoint,
    *,
    destination=None,
    expected=None,
    length=None,
    maximum=None,
    chunks=None,
    verified=None,
):
    """Copy to an exclusive file or re-read it, checking actual bytes in bounded blocks."""
    with ExitStack() as stack:
        stream = stack.enter_context(bound_file(directory, name))
        version = _version(stream)
        size = version[-1]
        if (length is not None and size != length) or (maximum is not None and size > maximum):
            raise DeskWeaveError("STORAGE_CORRUPT", "备份文件长度不匹配。")
        if destination is not None:
            out = stack.enter_context(bound_file(destination, name, create=True))
        digest = hashlib.sha256()
        for offset in range(0, size, BLOCK):
            checkpoint()
            data = _block(stream, min(BLOCK, size - offset))
            digest.update(data)
            if chunks is not None and chunks.fetchone() != (
                offset // BLOCK,
                hashlib.sha256(data).hexdigest(),
            ):
                raise DeskWeaveError("STORAGE_CORRUPT", "资产分块索引与内容不一致。")
            if destination is not None:
                _write(out, data, checkpoint)
        if chunks is not None and chunks.fetchone() is not None:
            raise DeskWeaveError("STORAGE_CORRUPT", "资产分块索引超出范围。")
        if stream.read(1) or (expected is not None and digest.hexdigest() != expected):
            raise DeskWeaveError("STORAGE_CORRUPT", "备份文件内容摘要不匹配。")
        if version != _version(stream):
            raise DeskWeaveError("RESOURCE_DENIED", "复制或校验期间文件已改变。")
        if verified is not None:
            verified[name] = version
        return digest.hexdigest(), size


def transfer_objects(db, source, target, checkpoint, *, copy):
    count, total = 0, 0
    digest = hashlib.sha256()
    for identity, length, document in references(db):
        checkpoint()
        _, size = transfer(
            source.content,
            identity,
            checkpoint,
            destination=target.content if copy else None,
            # A restore binds both ends of the transfer through publication.
            verified=source.verified if target.empty else None,
            expected=identity,
            length=length,
            maximum=_DOCUMENT_LIMIT if document else MAX_BLOB,
        )
        # Each record has a fixed width and is ordered by its binary SHA-256.
        digest.update(bytes.fromhex(identity))
        digest.update(size.to_bytes(8, "big"))
        count += 1
        total += size
    for identity, length, document in references(db):
        chunks = None
        if length is not None:
            chunks = db.execute(
                "SELECT position,sha256 FROM blob_chunk WHERE content_hash=? ORDER BY position",
                (identity,),
            )
        transfer(
            target.content,
            identity,
            checkpoint,
            expected=identity,
            length=length,
            maximum=_DOCUMENT_LIMIT if document else MAX_BLOB,
            chunks=chunks,
            verified=target.verified,
        )
    return {"objectCount": count, "objectsSha256": digest.hexdigest()}, total
