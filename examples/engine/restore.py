"""在临时目录中制作备份，通过本地启动器将它恢复到新目录。"""

from __future__ import annotations

import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

if __package__:
    from .process import development_launch
else:
    from process import development_launch

from deskweave.adapters.backup import backup_workspace
from deskweave.adapters.workspace import Workspace
from deskweave.coordination import RestoreBootstrap, WorkspaceCoordinator
from deskweave.json import loads
from deskweave.transport.native import ProcessBinding
from deskweave.transport.protocol import ConnectionPolicy


def restore(service, source, destination):
    selection = {
        "sourceGrant": service.select_source(source),
        "destinationGrant": service.select_destination(destination),
    }
    accepted = service.call("workspace.restore", selection, request_id="restore-example")
    if not accepted["ok"]:
        raise RuntimeError(accepted["error"]["message"])
    operation = {"operationId": accepted["result"]["operationId"]}
    deadline = time.monotonic() + 60
    while True:
        reply = service.call("operation.get", operation, request_id=uuid4().hex)
        if not reply["ok"]:
            raise RuntimeError(reply["error"]["message"])
        snapshot = reply["result"]
        if snapshot["state"] == "succeeded":
            return snapshot["result"]
        if snapshot["state"] in {"failed", "cancelled", "uncertain"}:
            raise RuntimeError(snapshot["error"]["message"])
        if time.monotonic() >= deadline:
            raise TimeoutError("等待恢复作业超时。")
        time.sleep(0.05)


def main():
    launch = development_launch()
    with TemporaryDirectory(prefix="dw-restore-") as temporary:
        root = Path(temporary).resolve()
        source, destination = root / "备份", root / "恢复副本"
        definition = loads((Path(__file__).parents[1] / "workflows/hello.json").read_bytes())
        with Workspace(root / "原件", create=True) as workspace:
            workspace.save(
                "example",
                "save",
                {
                    "workflowId": definition["id"],
                    "draftVersion": 1,
                    "definition": definition,
                    "baseRevision": None,
                    "dependencies": {},
                },
            )
            backup = backup_workspace(workspace, source)

        with (
            ProcessBinding(os.getpid(), launch.installation, instance_epoch="restore-host") as host,
            WorkspaceCoordinator(launch, host, directory=root / "runtime") as coordinator,
            RestoreBootstrap(
                coordinator,
                root / "launcher",
                client_id="restore-example",
                policy=ConnectionPolicy({"workspace.manage"}, local=True),
            ) as service,
        ):
            result = restore(service, source, destination)
        if (
            result["opened"]
            or result["integrity"] != "verified"
            or result["manifestSha256"] != backup["manifestSha256"]
            or result["workspaceId"] != backup["workspaceId"]
            or result["backupId"] != backup["backupId"]
            or (destination / "workspace.json").read_bytes()
            != (source / "descriptor.json").read_bytes()
        ):
            raise RuntimeError("恢复结果与原备份不一致。")
    return result


if __name__ == "__main__":
    main()
    print("问候流程所在的工作空间已恢复到临时新目录，完整性核验通过，未自动打开。")
