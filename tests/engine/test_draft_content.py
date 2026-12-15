"""Private draft uploads keep exact source bytes, including unfinished JSON."""

import hashlib
import unittest

from deskweave.adapters.content import MAX_CONTENT, MAX_ENTRIES
from deskweave.contracts import validate
from deskweave.engine.draft_content import MAX_CHUNK, DraftContent
from deskweave.errors import DeskWeaveError


def checksum(data):
    return hashlib.sha256(data).hexdigest()


class DraftContentTests(unittest.TestCase):
    def setUp(self):
        self.wall = self.mono = 0
        self.content = DraftContent(lambda: self.wall, lambda: self.mono)
        self.addCleanup(self.content.close)

    def begin(self, data, role="source"):
        return self.content.begin(role, len(data), checksum(data))

    def reject(self, code, call, *args):
        with self.assertRaises(DeskWeaveError) as failure:
            call(*args)
        self.assertEqual(failure.exception.code, code)

    def test_exact_bytes_and_original_chunk_boundaries(self):
        prefix = b" " * (MAX_CHUNK - 1)
        data = prefix + '织{"unfinished":'.encode()
        key = self.begin(data)
        put = self.content.write
        self.reject("CONTENT_OFFSET_CONFLICT", put, key, 1, b"x")
        self.reject("LIMIT_EXCEEDED", put, key, 0, data)
        put(key, 0, data[:MAX_CHUNK])
        self.reject("CONTENT_INCOMPLETE", self.content.seal, key)
        put(key, MAX_CHUNK, data[MAX_CHUNK:])
        put(key, 0, data[:MAX_CHUNK])
        self.reject("CONTENT_OFFSET_CONFLICT", put, key, 0, prefix)
        self.reject("CONTENT_OFFSET_CONFLICT", put, key, MAX_CHUNK, b"x" * (len(data) - MAX_CHUNK))
        ref = self.content.seal(key)
        validate("urn:deskweave:draft:1#/$defs/contentRef", ref)
        self.assertEqual(self.content.seal(key), ref)
        self.assertNotEqual(ref["resourceId"], key)
        self.reject("CONTENT_SEALED", put, key, 0, b"z")
        self.assertEqual(self.content.resolve("source", ref, lambda: None), data)

    def test_reference_is_private_and_matches_its_role_and_descriptor(self):
        key = self.begin(b"0", "model")
        self.content.write(key, 0, b"0")
        ref = self.content.seal(key)
        other = DraftContent(lambda: self.wall, lambda: self.mono)
        self.addCleanup(other.close)
        self.reject("CONTENT_NOT_FOUND", other.seal, key)
        for store, role, descriptor in (
            (other, "model", ref),
            (self.content, "source", ref),
            (self.content, "model", {**ref, "length": True}),
            (self.content, "model", {**ref, "sha256": "0" * 64}),
        ):
            self.reject("CONTENT_REFERENCE_INVALID", store.resolve, role, descriptor, lambda: None)
        other.discard(key)
        self.assertEqual(self.content.resolve("model", ref, lambda: None), b"0")
        self.content.discard(key)
        self.content.discard(key)
        self.reject("CONTENT_REFERENCE_INVALID", self.content.resolve, "model", ref, lambda: None)

    def test_expiry_uses_both_clocks_and_does_not_revive_after_rollback(self):
        key = self.begin(b"ab")
        self.wall = self.mono = 50
        self.content.write(key, 0, b"a")
        self.wall = self.mono = 100
        self.content.write(key, 1, b"b")
        ref = self.content.seal(key)
        self.wall = self.mono = 159
        self.assertEqual(self.content.seal(key), ref)
        self.wall, self.mono = 0, 160
        self.reject("CONTENT_REFERENCE_INVALID", self.content.resolve, "source", ref, lambda: None)
        key = self.begin(b"")
        self.wall = 60
        self.reject("CONTENT_NOT_FOUND", self.content.seal, key)
        self.wall = 0
        self.reject("CONTENT_NOT_FOUND", self.content.seal, key)
        key = self.begin(b"")

        def advance():
            self.mono += 31

        self.reject("CONTENT_NOT_FOUND", self.content.seal, key, advance)

    def test_seal_checks_utf8_digest_and_the_callers_deadline(self):
        key = self.begin(b"x")
        self.content.write(key, 0, b"y")
        self.reject("CONTENT_HASH_MISMATCH", self.content.seal, key)
        for raw in (b"\xe7\xbb", b"\xff", b"\xed\xa0\x80"):
            key = self.begin(raw)
            self.content.write(key, 0, raw)
            self.reject("INVALID_ARGUMENT", self.content.seal, key)

        def timeout():
            raise DeskWeaveError("DEADLINE_EXCEEDED", "处理超时。")

        key = self.begin(b"")
        self.reject("DEADLINE_EXCEEDED", self.content.seal, key, timeout)
        ref = self.content.seal(key)
        self.reject("DEADLINE_EXCEEDED", self.content.resolve, "source", ref, timeout)
        self.assertEqual(self.content.resolve("source", ref, lambda: None), b"")

    def test_capacity_is_bounded_even_for_empty_uploads_and_close_invalidates_them(self):
        for role, length, digest in (
            ("other", 0, checksum(b"")),
            ("source", True, checksum(b"")),
            ("source", 0, "wrong"),
        ):
            self.reject("INVALID_ARGUMENT", self.content.begin, role, length, digest)
        self.reject("LIMIT_EXCEEDED", self.content.begin, "model", MAX_CONTENT + 1, "0" * 64)
        first = self.content.begin("source", MAX_CONTENT, "0" * 64)
        second = self.content.begin("model", MAX_CONTENT, "0" * 64)
        self.reject("LIMIT_EXCEEDED", self.begin, b"x")
        self.content.discard(first)
        self.content.discard(second)
        for _ in range(MAX_ENTRIES):
            key = self.begin(b"")
        self.reject("LIMIT_EXCEEDED", self.begin, b"")
        self.content.discard(key)
        fresh = self.begin(b"")
        self.content.close()
        self.reject("CONTENT_NOT_FOUND", self.content.seal, fresh)
        self.reject("RESOURCE_DENIED", self.begin, b"")
