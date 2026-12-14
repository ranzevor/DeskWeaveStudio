import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deskweave.contracts import method_schema, validate
from deskweave.coordination.directory import Directory
from deskweave.coordination.restore_ledger import RestoreLedger
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads
from deskweave.transport.native._common import Budget


def alive():
    pass


def cancellation(identity):
    return digest({"method": "operation.cancel", "params": {"operationId": identity}})


def publication(identity):
    return {
        "restoreId": "restore-" + identity,
        "backupId": "backup",
        "workspaceId": "workspace",
        "formatVersion": "1.0",
        "manifestResource": "manifest.json",
        "manifestSha256": "b" * 64,
        "integrity": "verified",
        "opened": False,
        "completedAt": "2026-12-10T03:05:20Z",
    }


class RestoreLedgerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.enterContext(Directory(root))
        self.owner = "local-test-picker"
        self.selection = digest(["source", "target"])
        self.payload = digest(
            {
                "method": "workspace.restore",
                "params": {
                    "sourceGrant": "source-selection",
                    "destinationGrant": "destination-selection",
                },
            }
        )
        self.open()

    def open(self, *, version=1, owner=None):
        self.book = self.enterContext(
            RestoreLedger(self.directory, owner or self.owner, version, Budget(15))
        )

    def admit(self, identity="item", check=alive):
        return self.book.admit(
            "start-" + identity,
            self.payload,
            identity,
            "restore-" + identity,
            self.selection,
            check=check,
        )

    def prepare(self, identity="item"):
        self.admit(identity)
        self.book.copying(identity, check=alive)
        self.book.prepared(identity, publication(identity), "e" * 64, check=alive)

    def cancel(self, identity="item", request="stop"):
        return self.book.cancel(identity, request, cancellation(identity), check=alive)

    def denied(self, code, call, *args, **kwargs):
        with self.assertRaises(DeskWeaveError) as error:
            call(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_restart_classifies_each_stage_without_a_second_copy(self):
        for identity in ("pending", "prepared-cancel", "published"):
            self.prepare(identity)
        first = self.admit("queued")
        self.admit("copy")
        self.book.copying("copy", check=alive)
        cancelled = self.cancel("prepared-cancel")
        self.assertEqual(cancelled["state"], "cancelling")
        done = self.book.finish("published", None)
        self.book.close()
        self.open()
        for key, code in (
            ("pending", "EFFECT_UNCERTAIN"),
            ("queued", "PROCESS_INTERRUPTED"),
            ("copy", "PROCESS_INTERRUPTED"),
            ("prepared-cancel", "CANCELLED"),
        ):
            state = self.book.get(key)
            validate(method_schema("operation.get", "result"), state)
            self.assertEqual(state["error"]["code"], code)
        self.assertEqual(self.book.get("published"), done)
        self.assertEqual(self.book.status("start-queued")["result"], first)
        self.assertEqual(self.book.status("start-queued")["state"], "finished")
        self.assertEqual(self.book.status("start-pending")["state"], "uncertain")
        self.assertEqual(self.book.status("stop")["result"], cancelled)
        self.assertEqual(self.book.status("stop")["state"], "finished")
        self.assertEqual(self.admit("queued"), first)
        self.assertEqual(self.cancel("prepared-cancel"), cancelled)

    def test_selection_and_receipts_bind_to_the_original_authorization(self):
        self.prepare()
        self.book.finish("item", "EFFECT_UNCERTAIN")
        self.denied("RESOURCE_DENIED", self.book.verification, "item", "1" * 64)
        expected = {"publication": publication("item"), "directory": "e" * 64}
        self.assertEqual(self.book.verification("item", self.selection), expected)
        uncertain = self.cancel()
        self.assertEqual(uncertain["state"], "uncertain")
        result = self.book.finish("item", None)
        self.assertEqual(result["result"], publication("item"))
        self.assertEqual(self.cancel(request="late"), result)
        self.assertEqual(self.book.status("stop")["result"], uncertain)
        self.assertEqual(self.book.status("start-item")["result"]["state"], "queued")
        self.denied("REVISION_CONFLICT", self.book.verification, "item", self.selection)
        self.denied("REQUEST_CONFLICT", self.cancel, request="start-item")
        self.denied(
            "REQUEST_CONFLICT", self.book.cancel, "other", "stop", cancellation("item"), check=alive
        )
        self.denied(
            "REQUEST_CONFLICT", self.book.replay, "start-item", "workspace.restore", "2" * 64
        )
        self.book.close()
        self.open(version=2)
        self.denied("ACCESS_DENIED", self.book.get, "item")
        self.denied("ACCESS_DENIED", self.book.status, "start-item")
        self.denied("ACCESS_DENIED", self.cancel)
        self.open(owner="second-picker")
        self.assertEqual(self.book.status("start-item")["state"], "notReceived")
        self.denied("RESOURCE_NOT_FOUND", self.book.get, "item")

    def test_reentrant_access_and_revoked_commit_cannot_expose_a_queued_operation(self):
        def inspect():
            self.denied("RESOURCE_DENIED", self.book.status, "start-item")
            self.denied("RESOURCE_DENIED", self.book.close)
            raise DeskWeaveError("ACCESS_DENIED", "synthetic")

        self.denied("ACCESS_DENIED", self.admit, check=inspect)
        self.assertEqual(self.book.status("start-item")["state"], "notReceived")
        self.admit()
        self.denied("DEADLINE_EXCEEDED", RestoreLedger, self.directory, self.owner, 2, Budget(0.05))
        self.assertEqual(self.book.get("item")["state"], "queued")

    def test_commit_acknowledgement_loss_only_replays_durable_outcomes(self):
        original = self.directory.write

        def lost(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("synthetic reply loss")

        with patch.object(self.directory, "write", lost):
            queued = self.admit()
            self.assertEqual(self.book.status("start-item")["result"], queued)
            self.book.copying("item", check=alive)
            self.assertEqual(self.cancel()["state"], "cancelling")
            self.denied(
                "CANCELLED", self.book.prepared, "item", publication("item"), "e" * 64, check=alive
            )
            self.assertEqual(self.book.finish("item", "CANCELLED")["state"], "cancelled")
        self.assertEqual(self.book.finish("item", None)["state"], "cancelled")

    def test_unconfirmed_admission_with_no_worker_cannot_strand_a_queued_job(self):
        write, read = self.directory.write, self.directory.read
        failed = False

        def lost(*args, **kwargs):
            nonlocal failed
            write(*args, **kwargs)
            failed = True
            raise OSError("synthetic reply loss")

        def interrupted(*args, **kwargs):
            if failed:
                raise OSError("synthetic read loss")
            return read(*args, **kwargs)

        with (
            patch.object(self.directory, "write", lost),
            patch.object(self.directory, "read", interrupted),
        ):
            self.denied("STORAGE_ERROR", self.admit)
        self.assertEqual(self.book.status("start-item")["state"], "finished")
        self.assertEqual(self.book.get("item")["error"]["code"], "PROCESS_INTERRUPTED")

    def test_corruption_is_not_mistaken_for_an_unused_request_key(self):
        self.prepare()
        self.book.close()
        (name,) = [name for name in self.directory.entries() if name.endswith(".json")]
        raw = self.directory.read(name)
        for private in (
            self.owner,
            "start-item",
            "source-selection",
            "destination-selection",
            str(self.directory.path),
        ):
            self.assertNotIn(private.encode(), raw)
        value = loads(raw)
        value["restore"]["publication"]["workspaceId"] = "changed"
        self.directory.write(name, dumps(value))
        self.denied("STORAGE_CORRUPT", self.open)
        self.directory.write(name, raw)
        self.open()
        self.assertEqual(self.book.get("item")["state"], "uncertain")
