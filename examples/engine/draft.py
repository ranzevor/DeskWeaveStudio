"""在临时工作空间中消费草稿保存及必要的原回执读取。"""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from deskweave.adapters.workspace import Workspace
from deskweave.engine.service import Engine


def save(document, params):
    confirmed = None
    for event in document.save_draft(params, request_id=uuid4().hex):
        if event["kind"] == "write":
            reply = event["reply"]
            if reply["ok"]:
                confirmed = reply["result"]
            else:
                print(reply["error"]["message"])
        else:
            observation = event["observation"]
            print(observation["message"])
            if observation["receiptCheck"] == "matched":
                confirmed = observation["snapshot"]
    return confirmed


def main():
    with TemporaryDirectory(prefix="deskweave-draft-") as folder:
        with (
            Workspace(Path(folder) / "workspace", create=True) as workspace,
            closing(Engine(workspace)) as engine,
        ):
            session = engine.open_session(
                "example", {"workflow.read", "workflow.write"}, local=True
            )
            with engine.open_document(session, "hello") as document:
                original = '{"name":'
                saved = save(
                    document,
                    {
                        "workflowId": "hello",
                        "editorId": document.editor_id,
                        "expectedEditVersion": None,
                        "editVersion": 1,
                        "baseRevision": None,
                        "source": {"kind": "inline", "text": original},
                        "lastValidModel": None,
                        "modelEditVersion": None,
                    },
                )
                if saved is not None:
                    print("确认保存代次：", saved["editVersion"])
                    # Recover the current document's own resource, not a
                    # historical receipt's temporary resource description.
                    page = document.call(
                        "draft.read",
                        {
                            "workflowId": "hello",
                            "editorId": document.editor_id,
                            "cursor": None,
                            "pageSize": 1,
                        },
                        request_id=uuid4().hex,
                    )
                    if page["ok"]:
                        current = page["result"]["items"][0]
                        data = document.read(current["sourceResource"]["resourceId"])
                        assert data == original.encode()


if __name__ == "__main__":
    main()
