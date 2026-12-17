"""Verify publication and read-only settlement of interrupted restores."""

from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from deskweave.adapters.backup import backup_workspace, checked_restoration, restore_workspace
from deskweave.adapters.workspace import Workspace
from deskweave.contracts import validate
from deskweave.coordination.directory import Directory
from deskweave.errors import DeskWeaveError
from tests.engine.test_service import workflow


class RestoreStorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "完整备份"
        self.destination = self.root / "新工作空间"
        with Workspace(self.root / "原件", create=True) as workspace:
            value = workflow()
            saved = workspace.save(
                "editor",
                "save",
                {
                    "workflowId": value["id"],
                    "draftVersion": 1,
                    "definition": value,
                    "baseRevision": None,
                    "dependencies": {},
                },
            )
            self.object = Path("objects/sha256") / saved["definitionHash"]
            self.expected = backup_workspace(workspace, self.source)["manifestSha256"]
        self.source_root = self.enterContext(Directory(self.source))
        self.parent = self.enterContext(Directory(self.root))
        self.restore_id = "selected-restore"
        self.marker = self.destination / "workspace.json"
        self.saved = None
        self.entered = False
        self.gated = False

    def checkpoint(self):
        self.assertFalse(self.gated)

    def prepared(self, result, directory):
        self.assertFalse(self.marker.exists())
        self.assertEqual(result["restoreId"], self.restore_id)
        self.assertFalse(result["opened"])
        self.saved = {"publication": result, "directory": directory}

    def admit(self):
        self.assertTrue(self.gated)
        self.assertFalse(self.entered)
        self.assertFalse(self.marker.exists())
        self.entered = True

    @contextmanager
    def publication(self):
        self.assertIsNotNone(self.saved)
        self.gated = True
        try:
            yield self.admit
            self.assertTrue(self.entered)
            self.assertTrue(self.marker.is_file())
        finally:
            self.gated = False

    def restore(self):
        return restore_workspace(
            self.source,
            self.destination,
            expected_manifest_sha256=self.expected,
            checkpoint=self.checkpoint,
            _job=self,
        )

    def verify(self):
        return checked_restoration(
            self.source,
            self.destination,
            self.source_root,
            self.parent,
            self.saved,
            checkpoint=self.checkpoint,
        )

    def test_lost_acknowledgement_can_be_verified_without_writing_or_opening(self):
        original = self.publication

        @contextmanager
        def lost_after_rename():
            with original() as admit:
                yield admit
            raise OSError("synthetic lost reply")

        with (
            patch.object(self, "publication", lost_after_rename),
            self.assertRaises(DeskWeaveError),
        ):
            self.restore()
        self.assertTrue(self.marker.exists())
        result = self.saved["publication"]
        validate("urn:deskweave:operation-results:1#/$defs/workspace.restore", result)
        self.assertEqual(result["manifestSha256"], self.expected)
        with patch.object(Directory, "write", side_effect=AssertionError("unexpected write")):
            with self.verify() as recheck:
                recheck()
                self.gated = True
                recheck(final=True)
                self.gated = False
        self.assertFalse((self.destination / ".engine.lock").exists())
        self.assertEqual(self.marker.read_bytes(), (self.source / "descriptor.json").read_bytes())

    def test_cancel_at_publication_leaves_no_workspace_and_cannot_be_verified(self):
        with patch.object(self, "admit", side_effect=DeskWeaveError("CANCELLED", "cancelled")):
            with self.assertRaises(DeskWeaveError) as cancelled:
                self.restore()
        self.assertEqual(cancelled.exception.code, "CANCELLED")
        self.assertTrue((self.destination / self.object).is_file())
        self.assertFalse(self.marker.exists())
        with self.assertRaises(DeskWeaveError), self.verify():
            self.fail("Unpublished restore was accepted")
        self.assertFalse(self.marker.exists())

    def test_selection_cannot_be_redirected_to_another_source_or_parent(self):
        other = self.root / "其他目录"
        other.mkdir()
        with Directory(other) as changed:
            for attribute in ("source_root", "parent"):
                with self.subTest(attribute=attribute), patch.object(self, attribute, changed):
                    with self.assertRaises(DeskWeaveError) as denied:
                        self.restore()
                    self.assertEqual(denied.exception.code, "RESOURCE_DENIED")
                    self.assertFalse(self.destination.exists())

    def test_changed_source_after_copy_prevents_publication(self):
        original = self.publication

        @contextmanager
        def change_source():
            with original() as admit:
                (self.source / self.object).write_bytes(b"changed")
                yield admit

        with patch.object(self, "publication", change_source), self.assertRaises(DeskWeaveError):
            self.restore()
        self.assertFalse(self.entered)
        self.assertFalse(self.marker.exists())

    def test_final_recheck_detects_new_target_content_and_reopen_never_repairs_it(self):
        self.assertEqual(self.restore(), self.saved["publication"])
        member = self.destination / self.object
        with self.verify() as recheck:
            member.write_bytes(b"changed")
            with self.assertRaises(DeskWeaveError):
                recheck(final=True)
        with self.assertRaises(DeskWeaveError), self.verify():
            self.fail("Modified workspace was accepted")
        self.assertEqual(member.read_bytes(), b"changed")
