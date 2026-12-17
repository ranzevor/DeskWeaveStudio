"""Restart the launcher on either side of publishing a restored workspace."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from examples.engine.process import development_launch

from deskweave.adapters import backup
from deskweave.adapters.workspace import Workspace
from deskweave.coordination import RestoreBootstrap, WorkspaceCoordinator
from deskweave.coordination.restore_task import RestoreTask
from deskweave.errors import DeskWeaveError
from deskweave.transport.native import ProcessBinding
from deskweave.transport.protocol import ConnectionPolicy


@contextmanager
def _launcher(root):
    launch = development_launch()
    with (
        ProcessBinding(os.getpid(), launch.installation, instance_epoch="restore-launcher") as host,
        WorkspaceCoordinator(launch, host, directory=root / "runtime") as coordinator,
        RestoreBootstrap(
            coordinator,
            root / "state",
            client_id="owner",
            policy=ConnectionPolicy({"workspace.manage"}, local=True),
        ) as client,
    ):
        yield client


def _interrupt(folder, stage):
    root = Path(folder)
    with _launcher(root) as client:
        args = {
            "sourceGrant": client.select_source(root / "backup"),
            "destinationGrant": client.select_destination(root / "new"),
        }
        publish = RestoreTask.publication

        @contextmanager
        def boundary(task):
            with publish(task) as check:
                if stage == "before":
                    os._exit(83)
                yield check
            os._exit(83)

        with patch.object(RestoreTask, "publication", boundary):
            reply = client.call("workspace.restore", args, request_id="restore")
            if not reply["ok"]:
                raise AssertionError(reply["error"]["code"])
            client._pool.shutdown(wait=True)
            raise AssertionError("publication was never reached")


class RestoreRestartTests(unittest.TestCase):
    def test_restart_only_settles_the_original_complete_copy(self):
        for stage in ("before", "after"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                source, target = root / "backup", root / "new"
                with Workspace(root / "workspace", create=True) as original:
                    backup_id = backup.backup_workspace(original, source)["backupId"]
                child = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        "import sys; from tests.engine.test_restore_restart import _interrupt; "
                        "_interrupt(*sys.argv[1:])",
                        str(root),
                        stage,
                    ],
                    capture_output=True,
                    timeout=90,
                )
                self.assertEqual(child.returncode, 83, child.stderr[-500:])
                self.assertEqual((target / "workspace.json").exists(), stage == "after")
                before = {f.relative_to(target): f.stat().st_mtime_ns for f in target.rglob("*")}
                with patch.object(backup, "restore_workspace") as copier, _launcher(root) as client:

                    def status():
                        response = client.call(
                            "request.status", {"requestId": "restore"}, request_id="status"
                        )
                        self.assertTrue(response["ok"], response)
                        return response["result"]

                    pending = status()
                    self.assertEqual(pending["state"], "uncertain")
                    op = pending["operationId"]
                    self.assertEqual(op, pending["result"]["operationId"])
                    with self.assertRaises(DeskWeaveError):
                        client.verify(op, source, root / "different")
                    self.assertFalse((root / "different").exists())
                    if stage == "after":
                        result = client.verify(op, source, target)
                        self.assertEqual(result["state"], "succeeded")
                        self.assertEqual(result["result"]["backupId"], backup_id)
                        self.assertFalse(result["result"]["opened"])
                        self.assertEqual(status()["state"], "finished")
                    else:
                        with self.assertRaises(DeskWeaveError):
                            client.verify(op, source, target)
                        self.assertEqual(status(), pending)
                    self.assertEqual(status()["result"], pending["result"])
                    copier.assert_not_called()
                self.assertEqual(
                    before, {f.relative_to(target): f.stat().st_mtime_ns for f in target.rglob("*")}
                )
