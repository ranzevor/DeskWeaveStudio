"""Commit a draft, its pinned dependencies and the original request in one transaction."""

from __future__ import annotations

from deskweave.adapters.content import MAX_CONTENT
from deskweave.adapters.draft_storage import draft_summary
from deskweave.adapters.receipts import find_receipt, replay_receipt, write_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.engine.draft_validation import validate_draft
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps, loads


def denied():
    return DeskWeaveError("RESOURCE_DENIED", "当前文档没有该草稿的访问权限。")


def _conflict():
    return DeskWeaveError("REVISION_CONFLICT", "草稿的编辑代次已经改变，请重新读取。")


def _invalid():
    return DeskWeaveError("INVALID_ARGUMENT", "请保留最后有效模型及其原编辑代次。")


def branch(db, session, key):
    row = db.execute("SELECT * FROM draft WHERE workflow_id=? AND editor_id=?", key).fetchone()
    if row is not None and (row["owner_principal"], row["authorization_version"]) != (
        session.client_id,
        session.authorization_version,
    ):
        raise denied()
    return row


# The outer query aliases the draft as d. Use the same checks before
# paginating recoverable branches and when disclosing an asset's owners.
VISIBLE = """
d.owner_principal=:draft_owner AND d.authorization_version=:generation
AND (:workflows IS NULL OR d.workflow_id IN (SELECT value FROM json_each(:workflows)))
AND (:asset_read OR NOT EXISTS (
    SELECT 1 FROM draft_asset_ref a
    WHERE a.workflow_id=d.workflow_id AND a.editor_id=d.editor_id
))
AND ((:workflow_read AND :asset_read AND :workflows IS NULL) OR NOT EXISTS (
    WITH RECURSIVE children(id) AS (
        SELECT link.target_revision FROM draft_workflow_ref link
        WHERE link.workflow_id=d.workflow_id AND link.editor_id=d.editor_id
        UNION
        SELECT r.target_revision FROM revision_workflow_ref r JOIN children c ON c.id=r.revision_id
    )
    SELECT 1 FROM children c JOIN revision f ON f.id=c.id
    WHERE NOT :workflow_read
       OR (:workflows IS NOT NULL AND f.workflow_id NOT IN
           (SELECT value FROM json_each(:workflows)))
       OR (NOT :asset_read AND EXISTS (SELECT 1 FROM revision_asset_ref WHERE revision_id=c.id))
))
"""


def access(session):
    return {
        "draft_owner": session.client_id
        if session.local and "workflow.write" in session.permissions
        else None,
        "generation": session.authorization_version,
        "asset_read": "asset.read" in session.permissions,
        "workflow_read": "workflow.read" in session.permissions,
        "workflows": None
        if session.workflow_ids is None
        else dumps(sorted(session.workflow_ids)).decode(),
    }


def check_references(doc, db, row):
    args = access(doc.session) | {"workflow": row["workflow_id"], "editor": row["editor_id"]}
    if not db.execute(
        "SELECT 1 FROM draft d WHERE workflow_id=:workflow AND editor_id=:editor AND " + VISIBLE,
        args,
    ).fetchone():
        raise DeskWeaveError("ACCESS_DENIED", "当前权限不能读取草稿的全部依赖。")


def _receipt(doc, saved, *, recovery=None):
    if (
        saved["subject_kind"] != "draft"
        or saved["subject_id"] != doc.workflow_id
        or saved["authorization_version"] != doc.session.authorization_version
        or saved["client_id"] != doc.session.client_id
        or saved["method"] not in {"draft.write", "draft.discard"}
    ):
        raise denied()
    if saved["authorization_ref"] != doc.editor_id:
        # A successfully discarded branch can no longer be opened. An
        # authenticated successor may query just that discard's receipt.
        if (
            recovery is None
            or saved["method"] != "draft.discard"
            or not recovery.execute(
                "SELECT 1 FROM draft_tombstone WHERE workflow_id=? AND editor_id=? "
                "AND owner_principal=? AND authorization_version=? AND request_key=?",
                (
                    doc.workflow_id,
                    saved["authorization_ref"],
                    doc.session.client_id,
                    doc.session.authorization_version,
                    saved["request_id"],
                ),
            ).fetchone()
        ):
            raise denied()
    result = loads(saved["result"], checkpoint=doc.workspace.check_deadline)
    return result["snapshot"] if saved["method"] == "draft.write" else result


def status(doc, request_id):
    with doc.workspace.transaction() as db:
        saved = find_receipt(db, doc.session.client_id, request_id)
        return {
            "requestId": request_id,
            "state": "finished" if saved else "notReceived",
            "operationId": None,
            "result": _receipt(doc, saved, recovery=db) if saved else None,
        }


def _expected(db, doc, params, *, writing):
    row = branch(db, doc.session, doc.key)
    if row is not None:
        if row["edit_version"] != params["expectedEditVersion"]:
            raise _conflict()
    elif writing:
        if db.execute(
            "SELECT 1 FROM draft_tombstone WHERE workflow_id=? AND editor_id=?", doc.key
        ).fetchone():
            raise denied()
        if params["expectedEditVersion"] is not None:
            raise _conflict()
    return row


def _check_model(previous, params, model_hash):
    version = params["editVersion"]
    generation = params["modelEditVersion"]
    if type(version) is not int or (generation is not None and type(generation) is not int):
        raise _invalid()
    if previous is None:
        return
    if version <= previous["edit_version"]:
        raise _conflict()
    if generation is not None and generation > previous["edit_version"]:
        return
    if (generation, model_hash) != (previous["model_edit_version"], previous["model_hash"]):
        # A model that claims to predate the acknowledged text cannot be
        # introduced or replaced retroactively.
        raise _invalid()


def _prepare(doc, params, previous, attempt):
    attempt.phase = "validation"
    workspace = doc.workspace
    check = workspace.check_deadline
    source = params["source"]
    raw = (
        source["text"].encode("utf-8")
        if source["kind"] == "inline"
        else doc.uploads.resolve("source", source, check)
    )
    spec = params["lastValidModel"]
    model = None
    if spec is not None:
        if spec["kind"] == "inline":
            model = spec["value"]
            dumps(model, max_bytes=MAX_CONTENT - len(raw), checkpoint=check)
        else:
            content = doc.uploads.resolve("model", spec, check)
            if len(content) + len(raw) > MAX_CONTENT:
                raise DeskWeaveError("LIMIT_EXCEEDED", "草稿原文与模型合计超过 32 MiB。")
            model = loads(content, max_bytes=MAX_CONTENT, checkpoint=check)

    state, diagnostics, model, assets, revisions = validate_draft(
        workspace, doc.session, params, raw.decode("utf-8"), model
    )
    encoded = dumps(model, max_bytes=MAX_CONTENT, checkpoint=check) if model is not None else None
    if encoded is not None and len(encoded) + len(raw) > MAX_CONTENT:
        raise DeskWeaveError("LIMIT_EXCEEDED", "草稿原文与模型合计超过 32 MiB。")
    attempt.phase = "modelObject"
    model_hash = workspace._put_bytes(encoded) if encoded is not None else None
    attempt.phase = "validation"
    _check_model(previous, params, model_hash)
    attempt.phase = "sourceObject"
    source_hash = workspace._put_bytes(raw)
    attempt.phase = "diagnosticsObject"
    diagnostics_hash = workspace._put_object(diagnostics)
    return (
        {
            "workflow_id": doc.workflow_id,
            "editor_id": doc.editor_id,
            "owner_principal": doc.session.client_id,
            "authorization_version": doc.session.authorization_version,
            "base_revision": params["baseRevision"],
            "edit_version": params["editVersion"],
            "source_hash": source_hash,
            "model_hash": model_hash,
            "model_edit_version": params["modelEditVersion"],
            "validation_state": state,
            "diagnostics_hash": diagnostics_hash,
        },
        assets,
        revisions,
    )


def _store(db, doc, prepared, timestamp):
    row, assets, revisions = prepared
    row["saved_at"] = timestamp
    if (
        row["base_revision"] is not None
        and not db.execute(
            "SELECT 1 FROM revision WHERE workflow_id=? AND id=?",
            (row["workflow_id"], row["base_revision"]),
        ).fetchone()
    ):
        raise DeskWeaveError("REVISION_CONFLICT", "未找到该流程的草稿基础版本。")
    for version in assets:
        doc.workspace.check_deadline()
        if not db.execute("SELECT 1 FROM asset_version WHERE id=?", (version,)).fetchone():
            raise DeskWeaveError("ASSET_NOT_FOUND", "草稿依赖的资产版本已不存在。")

    db.execute("DELETE FROM draft WHERE workflow_id=? AND editor_id=?", doc.key)
    db.execute(
        "INSERT INTO draft(workflow_id,editor_id,owner_principal,authorization_version,"
        "base_revision,edit_version,source_hash,model_hash,model_edit_version,validation_state,"
        "diagnostics_hash,saved_at) VALUES(:workflow_id,:editor_id,:owner_principal,"
        ":authorization_version,:base_revision,:edit_version,:source_hash,:model_hash,"
        ":model_edit_version,:validation_state,:diagnostics_hash,:saved_at)",
        row,
    )
    db.executemany(
        "INSERT INTO draft_asset_ref(workflow_id,editor_id,asset_version) VALUES(?,?,?)",
        ((*doc.key, version) for version in assets),
    )
    db.executemany(
        "INSERT INTO draft_workflow_ref(workflow_id,editor_id,target_revision) VALUES(?,?,?)",
        ((*doc.key, revision) for revision in revisions),
    )
    return row


def _discard(db, doc, row, request_id, timestamp):
    if row is not None:
        db.execute("DELETE FROM draft WHERE workflow_id=? AND editor_id=?", doc.key)
        db.execute(
            "INSERT INTO draft_tombstone(workflow_id,editor_id,owner_principal,"
            "authorization_version,discarded_version,request_key,discarded_at,retain_until) "
            "VALUES(?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%SZ',?,'+1 day'))",
            (
                *doc.key,
                doc.session.client_id,
                doc.session.authorization_version,
                row["edit_version"],
                request_id,
                timestamp,
                timestamp,
            ),
        )
    return {
        "workflowId": doc.workflow_id,
        "editorId": doc.editor_id,
        "discarded": row is not None,
        "editVersion": row["edit_version"] if row is not None else None,
    }


def modify(doc, method, params, request_id, response, *, attempt=None):
    if params["editorId"] != doc.editor_id or doc.read_only:
        raise denied()
    workspace = doc.workspace
    owner = doc.session.client_id
    writing = method == "draft.write"
    payload = (
        attempt.payload
        if attempt is not None
        else digest({"method": method, "params": params}, checkpoint=workspace.check_deadline)
    )
    # Resolve a retry before touching expired upload handles. The original
    # descriptors are a receipt, not an authorization to read an older draft.
    with workspace.transaction() as db:
        original = find_receipt(db, owner, request_id)
        if original is not None:
            if attempt is not None:
                return response(attempt._match(original)), {}
            replay_receipt(original, method, payload, workspace.check_deadline)
            return response(_receipt(doc, original)), {}
        if attempt is not None:
            attempt.receipt_check = "absent"
        previous = _expected(db, doc, params, writing=writing)
    prepared = _prepare(doc, params, previous, attempt) if writing else None

    def confirmed(db):
        if attempt is not None:
            return attempt.confirmed_commit(db)
        row = find_receipt(db, owner, request_id)
        return (
            row is not None
            and row["method"] == method
            and row["payload_hash"] == payload
            and loads(row["result"]) == saved
        )

    if attempt is not None:
        attempt.phase = "writeTransaction"
    with workspace.transaction(
        isolated=True,
        confirm_commit=confirmed,
        before_commit=attempt.before_commit if attempt is not None else None,
    ) as db:
        if attempt is not None:
            attempt.write_evidence = "commitBoundaryNotReached"
        original = find_receipt(db, owner, request_id)
        if original is not None:
            if attempt is not None:
                return response(attempt._match(original)), {}
            replay_receipt(original, method, payload, workspace.check_deadline)
            return response(_receipt(doc, original)), {}
        row = _expected(db, doc, params, writing=writing)
        timestamp = utc_time(doc.engine.clock())
        if writing:
            record = _store(db, doc, prepared, timestamp)
            result, handles = doc.snapshot(record)
            saved = {**draft_summary(record), "snapshot": result}
            if attempt is not None:
                attempt.saved = saved
                attempt.handles = handles
        else:
            result = saved = _discard(db, doc, row, request_id, timestamp)
            handles = {}
        reply = response(result)
        write_receipt(
            db,
            client_id=owner,
            request_id=request_id,
            method=method,
            subject_kind="draft",
            subject_id=doc.workflow_id,
            authorization_ref=doc.editor_id,
            authorization_version=doc.session.authorization_version,
            payload_hash=payload,
            result=saved,
            created_at=timestamp,
        )
    if attempt is not None:
        if not attempt.confirmed:
            attempt.write_evidence = "commitReturned"
    return reply, handles
