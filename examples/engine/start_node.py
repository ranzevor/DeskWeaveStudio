"""从问候流程的断言节点启动，先查看缺值，再补值并创建新运行。"""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine


def main():
    path = Path(__file__).resolve().parents[1] / "workflows" / "hello.json"
    definition = json.loads(path.read_text(encoding="utf-8"))
    with (
        TemporaryDirectory(prefix="deskweave-node-") as directory,
        Workspace(Path(directory) / "workspace", create=True) as workspace,
        closing(Engine(workspace, threaded=False)) as engine,
    ):
        session = engine.open_session(
            "example", {"workflow.read", "workflow.write", "run.execute", "run.read"}, local=True
        )

        def call(method, params):
            reply = engine.dispatch(
                session.id,
                {
                    "protocolVersion": "1.0",
                    "kind": "request",
                    "id": uuid4().hex,
                    "session": session.id,
                    "workspace": workspace.id,
                    "method": method,
                    "params": params,
                    "deadlineMs": 5000,
                },
            )
            if not reply["ok"]:
                raise RuntimeError(reply["error"]["message"])
            return reply["result"]

        saved = call(
            "workflow.save",
            {
                "workflowId": definition["id"],
                "definition": definition,
                "draftVersion": 1,
                "baseRevision": None,
                "dependencies": {},
            },
        )
        params = {
            "workflowId": definition["id"],
            "revision": saved["revision"],
            "startNode": "assert",
            "inputs": {"message": "早上好"},
            "targets": {},
            "detached": False,
        }
        first = call("run.prepare", params)
        page = call(
            "query.read",
            {
                "kind": "runRequirements",
                "collectionId": first["requirementsQuery"]["collectionId"],
                "filter": {"satisfied": False},
            },
        )
        missing = [item["value"]["name"] for item in page["items"]]
        if first["valid"] or missing != ["greeting"]:
            raise RuntimeError("应先补全被跳过的赋值步骤。")
        params["initialVariables"] = {"greeting": params["inputs"]["message"]}
        ready = call("run.prepare", params)
        if not ready["valid"]:
            raise RuntimeError("补值后准备失败。")
        accepted = call("run.start", {**params, "planId": ready["planId"]})
        engine.runs.runtime.pump()
        snapshot = call("run.snapshot", {"runId": accepted["runId"]})
        if snapshot["state"] != "succeeded":
            raise RuntimeError("指定节点运行未完成。")
        print(f"从 {params['startNode']} 启动，已补齐 {missing[0]}，运行状态 {snapshot['state']}")
        return snapshot["state"]


if __name__ == "__main__":
    main()
