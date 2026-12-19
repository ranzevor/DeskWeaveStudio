from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from deskweave.adapters import input_records
from deskweave.adapters import operation_records as records
from deskweave.adapters.assets import Assets
from deskweave.adapters.backup import backup_workspace, restore_workspace
from deskweave.adapters.backup_operations import OperationStore, request_hash
from deskweave.adapters.input_operations import InputStore
from deskweave.adapters.receipts import find_receipt
from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Session
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps
from tests.engine.test_assets import trajectory


class InputOperationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = self.enterContext(closing(Workspace(self.root / "workspace", create=True)))
        self.store = InputStore(self.workspace)
        self.owner = Session("ui", "owner", frozenset({"desktop.input"}), None, True)
        self.key = digest({"input": "synthetic"})

    def create(self, *, request="submit", intent="action", **kwargs):
        with self.store.write() as tx:
            return tx.create(
                self.owner,
                request,
                self.key,
                intent_id=intent,
                agent_epoch="desktop",
                action="input.trajectory" if kwargs else "keyboard.text",
                **kwargs,
            )

    def move(self, row, state, **kwargs):
        with self.store.write() as tx:
            return tx.move(row, state, **kwargs)

    def admit(self):
        row = self.move(self.create(), "running", stage="acquiring")
        return self.move(row, "running", stage="leased", lease_id="lease", generation=0)

    def replay(self, request="submit", method=records.SUBMIT, key=None):
        with self.workspace.transaction() as db:
            return self.store.replay(db, self.owner, request, method, key or self.key)

    def status(self):
        with self.workspace.transaction() as db:
            return self.store.status(self.owner, find_receipt(db, self.owner.client_id, "submit"))

    def history(self):
        with self.workspace.transaction() as db:
            records.check_history(db, self.workspace.id, self.workspace._read_object, lambda: None)

    def cancel(self, row):
        key = request_hash(records.CANCEL, {"operationId": row["id"]})
        with self.store.write() as tx:
            row = tx.move(row, "cancelling")
            tx.receipt(row, "cancel", records.CANCEL, key, self.store.snapshot(row))
        return row, key

    def test_unsent_refusal_and_ownership_survive_reconnect(self):
        row = self.create()
        self.assertEqual(self.store.unfinished(), [row["id"]])
        other = OperationStore(self.workspace)
        self.assertEqual(other.unfinished(), [])
        with self.assertRaises(DeskWeaveError) as missing:
            other.get(row["id"])
        self.assertEqual(missing.exception.code, "RESOURCE_NOT_FOUND")
        self.assertEqual(self.status()["state"], "uncertain")
        self.assertIsNone(self.status()["result"])
        with self.assertRaises(DeskWeaveError) as pending:
            self.replay()
        self.assertEqual(pending.exception.code, "EFFECT_UNCERTAIN")
        with self.assertRaises(DeskWeaveError) as conflict:
            self.create(request="new")
        self.assertEqual(conflict.exception.code, "REQUEST_CONFLICT")
        with self.assertRaises(DeskWeaveError) as conflict:
            self.replay(key=digest("different"))
        self.assertEqual(conflict.exception.code, "REQUEST_CONFLICT")
        row = self.move(row, "running", stage="acquiring")
        with self.workspace.transaction() as db:
            pending = find_receipt(db, self.owner.client_id, "submit")
        row = self.move(row, "failed", error="DESKTOP_BUSY", cleanup="notRequired")
        self.owner = replace(self.owner, id="new-session")
        self.assertEqual(self.store.status(self.owner, pending), self.status())
        with self.assertRaises(DeskWeaveError) as busy:
            self.replay()
        self.assertEqual(busy.exception.code, "DESKTOP_BUSY")
        self.assertEqual(
            self.status()["result"], {"accepted": False, "code": "DESKTOP_BUSY", "retry": "never"}
        )
        for changes in (
            {"local": False},
            {"client_id": "other"},
            {"authorization_version": 2},
            {"permissions": frozenset({"workspace.manage"})},
        ):
            with self.subTest(changes=changes), self.assertRaises(DeskWeaveError) as denied:
                self.store.get(row["id"], replace(self.owner, **changes))
            self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.history()

    def test_late_grant_does_not_publish_acceptance_or_repeat_cancel(self):
        queued = self.create()
        row = self.move(queued, "running", stage="acquiring")
        row, key = self.cancel(row)
        with self.assertRaises(DeskWeaveError) as conflict:
            self.move(queued, "running", stage="acquiring")
        self.assertEqual(conflict.exception.code, "REVISION_CONFLICT")
        row = self.move(row, "cancelling", stage="leased", lease_id="lease", generation=4)
        self.assertEqual(self.status()["state"], "uncertain")
        self.move(row, "cancelled", cleanup="succeeded")
        self.assertEqual(self.replay("cancel", records.CANCEL, key)["state"], "cancelling")
        self.assertEqual(self.status()["result"]["code"], "CANCELLED")
        self.history()

    def test_original_window_failure_snapshots_survive_display_input_support(self):
        for code, message in (
            ("RESOURCE_DENIED", "原窗口不允许本次输入。"),
            ("TARGET_LOST", "原输入窗口已失效。"),
        ):
            with self.subTest(code=code):
                row = self.create(request=code, intent=code)
                with patch.dict(input_records._MESSAGES, {code: message}):
                    row = self.move(row, "failed", error=code, cleanup="notRequired")
                self.assertEqual(self.store.snapshot(row)["error"]["message"], message)
                with self.assertRaises(DeskWeaveError) as refused:
                    self.replay(request=code)
                self.assertEqual(refused.exception.code, code)
                self.history()

    def test_only_matching_receipt_can_finish_after_recovery_and_cancel(self):
        row = self.admit()
        original = self.replay()
        row = self.move(row, "running", stage="dispatching", payload_hash=digest("segment"))
        row, key = self.cancel(row)
        row = self.move(row, "uncertain", cleanup="pending")
        self.assertEqual(self.store.uncertain(), [row["id"]])
        self.assertEqual(self.status()["state"], "uncertain")
        self.assertEqual(self.replay(), original)
        receipt = {
            "segmentId": row["segment_id"],
            "agentEpoch": "desktop",
            "state": "sent",
            "cleanup": "notRequired",
        }
        for change in ({"segmentId": "other"}, {"agentEpoch": "other"}, {"cleanup": "pending"}):
            with self.subTest(change=change), self.assertRaises(DeskWeaveError) as caught:
                self.move(
                    row, "succeeded", stage="settled", receipt=receipt | change, cleanup="succeeded"
                )
            self.assertEqual(caught.exception.code, "STORAGE_CORRUPT")
        row = self.move(row, "succeeded", stage="settled", receipt=receipt, cleanup="succeeded")
        self.assertEqual(self.replay(), original)
        self.assertEqual(
            self.store.snapshot(row)["result"],
            {"intentId": "action", "runId": row["run_id"], "receipt": receipt},
        )
        self.assertEqual(self.status()["state"], "finished")
        self.assertEqual(self.replay("cancel", records.CANCEL, key)["state"], "cancelling")
        self.history()
        backup_workspace(self.workspace, self.root / "archive")
        restore_workspace(self.root / "archive", self.root / "copy")
        with closing(Workspace(self.root / "copy")) as restored:
            new = InputStore(restored)
            self.assertEqual(new.snapshot(new.get(row["id"], self.owner)), self.store.snapshot(row))

    def test_late_release_does_not_add_a_duplicate_state_or_allow_stale_commit(self):
        row = self.move(self.admit(), "running", stage="dispatching", payload_hash=digest("frame"))
        pending = self.move(row, "uncertain", cleanup="pending")
        clean = self.move(pending, "uncertain", cleanup="succeeded")
        self.assertEqual(clean["state_version"], pending["state_version"])
        self.assertEqual(self.store.point(clean)["cleanup"], "succeeded")
        self.assertEqual(self.status()["state"], "uncertain")
        with self.assertRaises(DeskWeaveError) as stale:
            self.move(
                pending,
                "succeeded",
                stage="settled",
                cleanup="notRequired",
                receipt={
                    "segmentId": pending["segment_id"],
                    "agentEpoch": "desktop",
                    "state": "sent",
                    "cleanup": "notRequired",
                },
            )
        self.assertEqual(stale.exception.code, "REVISION_CONFLICT")
        with self.workspace.transaction() as db:
            count = db.execute("SELECT count(*) FROM object_event").fetchone()[0]
        self.assertEqual(count, clean["state_version"])
        with self.assertRaises(DeskWeaveError) as missing:
            self.move(clean, "failed", cleanup="succeeded")
        self.assertEqual(missing.exception.code, "STORAGE_CORRUPT")
        self.history()

    def test_trajectory_release_preserves_original_asset_access_requirement(self):
        asset = Assets(self.workspace).put(
            "line", "线条", "trajectory", io.BytesIO(dumps(trajectory()))
        )
        limited = self.owner
        self.owner = replace(limited, permissions=limited.permissions | {"asset.read"})
        row = self.create(asset_version=asset["assetVersion"], asset_hash=asset["sha256"])
        self.history()
        row = self.move(row, "failed", error="PROCESS_INTERRUPTED")
        self.assertIsNone(row["asset_version"])
        self.assertEqual(self.store.point(row)["assetVersion"], asset["assetVersion"])
        with self.assertRaises(DeskWeaveError) as denied:
            self.store.get(row["id"], limited)
        self.assertEqual(denied.exception.code, "ACCESS_DENIED")
        self.history()

    def test_backup_history_rejects_forged_admission_and_stage(self):
        row = self.admit()
        admission = self.replay()
        with self.workspace.transaction() as db:
            db.execute(
                "UPDATE command_receipt SET result=? WHERE request_id='submit'",
                (dumps({"pending": True}).decode(),),
            )
        with self.assertRaises(DeskWeaveError) as invalid:
            self.history()
        self.assertEqual(invalid.exception.code, "STORAGE_CORRUPT")
        with self.workspace.transaction() as db:
            db.execute(
                "UPDATE command_receipt SET result=? WHERE request_id='submit'",
                (dumps(admission).decode(),),
            )
            db.execute("DELETE FROM object_event WHERE object_id=? AND seq=2", (row["id"],))
        with self.assertRaises(DeskWeaveError) as invalid:
            self.history()
        self.assertEqual(invalid.exception.code, "STORAGE_CORRUPT")
