"""Validate editable workflow text independently from its recoverable model."""

from __future__ import annotations

from deskweave.adapters.content import MAX_CONTENT
from deskweave.adapters.dependencies import Dependencies
from deskweave.contracts import validate
from deskweave.domain.workflow import validate_workflow
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, loads


def _parse(source, checkpoint):
    try:
        value = loads(source, max_bytes=MAX_CONTENT, checkpoint=checkpoint)
    except DeskWeaveError as error:
        if error.code != "INVALID_ARGUMENT":
            raise
        return None, [{"code": "INVALID_JSON", "message": error.message, "fieldPath": ""}]

    # Editing can leave disconnected nodes until the workflow is ready to run.
    diagnostics = [
        item
        for item in validate_workflow(value, checkpoint=checkpoint)
        if item["code"] != "UNREACHABLE_NODE"
    ]
    if len(diagnostics) > 10_000:
        raise DeskWeaveError("LIMIT_EXCEEDED", "草稿诊断超过 10,000 条。")
    return value, diagnostics


def validate_draft(workspace, session, params, source, model):
    """Return diagnostics, the normalized model and its direct reference indexes."""
    checkpoint = workspace.check_deadline
    workflow_id = params["workflowId"]

    def check_scope(identity):
        if session.workflow_ids is not None and identity not in session.workflow_ids:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有此流程的访问权限。")

    def check_workflow(identity):
        if "workflow.read" not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有子流程读取权限。")
        check_scope(identity)

    def check_asset():
        if "asset.read" not in session.permissions:
            raise DeskWeaveError("ACCESS_DENIED", "当前客户端没有资产读取权限。")

    session.revalidate()
    check_scope(workflow_id)
    current, diagnostics = _parse(source, checkpoint)
    version, model_version = params["editVersion"], params["modelEditVersion"]
    if model is None:
        if not diagnostics or model_version is not None:
            raise DeskWeaveError("INVALID_ARGUMENT", "有效源码需要本次编辑的模型。")
        return "invalid", diagnostics, None, set(), set()

    validate("urn:deskweave:draft:1#/$defs/modelContent", model, checkpoint=checkpoint)
    if diagnostics:
        if model_version is None or model_version >= version:
            raise DeskWeaveError("INVALID_ARGUMENT", "无效源码只能保留此前编辑的有效模型。")
    elif model_version != version:
        raise DeskWeaveError("INVALID_ARGUMENT", "有效源码需要本次编辑的模型。")

    definition = model["definition"]
    if definition["id"] != workflow_id:
        raise DeskWeaveError("INVALID_ARGUMENT", "草稿模型与目标流程不一致。")
    # JSON equality must distinguish booleans from numbers and ignore object key order.
    expected = digest(definition, checkpoint=checkpoint)
    if model["source"] == source:
        history, issues = current, diagnostics
    else:
        if not diagnostics and digest(current, checkpoint=checkpoint) != expected:
            raise DeskWeaveError("INVALID_ARGUMENT", "草稿模型与当前源码不一致。")
        history, issues = _parse(model["source"], checkpoint)
    if issues or digest(history, checkpoint=checkpoint) != expected:
        raise DeskWeaveError("INVALID_ARGUMENT", "最后有效模型与其源码不一致。")

    bindings = Dependencies(workspace, check_workflow, check_asset).bind(
        definition, model["dependencies"]
    )
    assets, revisions = set(), set()
    for binding in bindings.values():
        checkpoint()
        if binding["kind"] == "workflow":
            revisions.add(binding["revision"])
        else:
            assets.add(binding["assetVersion"])
    # Embedded workflows are validation inputs. Persist the same fixed
    # references as workflow.save, never the caller's copy of a child.
    fixed = {**model, "dependencies": bindings}
    return "invalid" if diagnostics else "valid", diagnostics, fixed, assets, revisions
