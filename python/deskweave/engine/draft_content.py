"""Private UTF-8 uploads for one authorized draft document session."""

from __future__ import annotations

import codecs
import hashlib
import re
import secrets
from dataclasses import dataclass, field

from deskweave.adapters.content import (
    LIFETIME,
    MAX_CONTENT,
    MAX_ENTRIES,
    MAX_RESERVED,
    ContentStore,
)
from deskweave.errors import DeskWeaveError

MAX_CHUNK = 4_194_304


@dataclass(slots=True, eq=False)
class _Upload:
    role: str
    length: int
    sha256: str
    expires: float
    deadline: float
    data: bytes | bytearray = field(default_factory=bytearray, repr=False)
    boundaries: bytearray = field(default_factory=lambda: bytearray([1]), repr=False)
    resource_id: str | None = field(default=None, repr=False)

    def reference(self):
        return {
            "kind": "resource",
            "resourceId": self.resource_id,
            "length": self.length,
            "sha256": self.sha256,
        }

    def verify(self, checkpoint, *, decode=False):
        if len(self.data) != self.length:
            raise DeskWeaveError("CONTENT_INCOMPLETE", "草稿内容尚未完整接收。")
        data = bytes(self.data)
        actual = hashlib.sha256()
        decoder = codecs.getincrementaldecoder("utf-8")() if decode else None
        view = memoryview(data)
        for start in range(0, len(data), 65_536):
            checkpoint()
            block = view[start : start + 65_536]
            actual.update(block)
            if decoder is not None:
                try:
                    decoder.decode(block, final=start + len(block) == len(data))
                except UnicodeDecodeError:
                    raise DeskWeaveError("INVALID_ARGUMENT", "草稿内容不是有效的 UTF-8。") from None
        checkpoint()
        if actual.hexdigest() != self.sha256:
            raise DeskWeaveError("CONTENT_HASH_MISMATCH", "草稿内容摘要不匹配，请重新上传。")
        return data


class DraftContent:
    """The caller holds the document lock and checks its current authorization."""

    def __init__(self, clock, monotonic):
        self.clock = clock
        self.monotonic = monotonic
        self._uploads = {}
        self._closed = False

    def _expire(self):
        now, mono = self.clock(), self.monotonic()
        for key, item in tuple(self._uploads.items()):
            if now >= item.expires or mono >= item.deadline:
                del self._uploads[key]

    def _get(self, key):
        self._expire()
        item = self._uploads.get(key) if type(key) is str else None
        if item is None:
            raise DeskWeaveError("CONTENT_NOT_FOUND", "草稿上传不存在或已过期。")
        return item

    def begin(self, role, length, sha256):
        if self._closed:
            raise DeskWeaveError("RESOURCE_DENIED", "草稿内容连接已关闭。")
        if (
            type(role) is not str
            or role not in {"source", "model"}
            or type(length) is not int
            or length < 0
            or type(sha256) is not str
            or not re.fullmatch("[0-9a-f]{64}", sha256)
        ):
            raise DeskWeaveError("INVALID_ARGUMENT", "草稿上传用途、长度或摘要无效。")
        self._expire()
        if (
            length > MAX_CONTENT
            or len(self._uploads) >= MAX_ENTRIES
            or sum(item.length for item in self._uploads.values()) + length > MAX_RESERVED
        ):
            raise DeskWeaveError("LIMIT_EXCEEDED", "草稿上传容量不足，请释放已有内容。")
        key = secrets.token_urlsafe(24)
        self._uploads[key] = _Upload(
            role, length, sha256, self.clock() + LIFETIME, self.monotonic() + LIFETIME
        )
        return key

    def write(self, upload_id, offset, data):
        item = self._get(upload_id)
        if item.resource_id is not None:
            raise DeskWeaveError("CONTENT_SEALED", "草稿内容已封存。")
        if type(offset) is not int or offset < 0 or type(data) is not bytes or not data:
            raise DeskWeaveError("INVALID_ARGUMENT", "草稿内容块或偏移无效。")
        if len(data) > MAX_CHUNK:
            raise DeskWeaveError("LIMIT_EXCEEDED", "草稿内容块不能超过 4 MiB。")
        end = offset + len(data)
        received = len(item.data)
        if offset != received or end > item.length:
            if (
                end <= received
                and ContentStore._block_boundary(item.boundaries, offset, end)
                and memoryview(item.data)[offset:end] == data
            ):
                return
            raise DeskWeaveError("CONTENT_OFFSET_CONFLICT", "草稿内容块与上传进度不符。")
        # Track actual chunk boundaries with one bit per byte, never one object per chunk.
        item.boundaries.extend(bytes(max(0, end // 8 + 1 - len(item.boundaries))))
        item.data.extend(data)
        item.boundaries[end // 8] |= 1 << (end % 8)
        item.expires, item.deadline = self.clock() + LIFETIME, self.monotonic() + LIFETIME

    def seal(self, upload_id, checkpoint=lambda: None):
        checkpoint()
        item = self._get(upload_id)
        if item.resource_id is not None:
            return item.reference()
        data = item.verify(checkpoint, decode=True)
        # A budget or authorization callback can outlive the original upload.
        if self._get(upload_id).resource_id is None:
            resource_id = secrets.token_urlsafe(24)
            item.data = data
            item.boundaries.clear()
            item.resource_id = resource_id
            item.expires, item.deadline = self.clock() + LIFETIME, self.monotonic() + LIFETIME
        return item.reference()

    def resolve(self, role, ref, checkpoint):
        checkpoint()
        self._expire()
        if type(ref) is dict and type(ref.get("length")) is int:
            for key, item in self._uploads.items():
                if item.resource_id is not None and item.role == role and item.reference() == ref:
                    data = item.verify(checkpoint)
                    self._get(key)
                    return data
        raise DeskWeaveError("CONTENT_REFERENCE_INVALID", "草稿内容引用不匹配或已失效。")

    def discard(self, upload_id):
        if type(upload_id) is str:
            self._uploads.pop(upload_id, None)

    def close(self):
        self._closed = True
        self._uploads.clear()
