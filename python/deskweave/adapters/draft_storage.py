"""Check live draft references against the last accepted edit of each branch."""

from __future__ import annotations

import re
import sqlite3
from itertools import groupby

from deskweave.contracts import validate
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_SAFE_INTEGER, digest, loads

_FIELDS = {
    "workflowId": "workflow_id",
    "editorId": "editor_id",
    "editVersion": "edit_version",
    "baseRevision": "base_revision",
    "modelEditVersion": "model_edit_version",
    "validationState": "validation_state",
    "savedAt": "saved_at",
    "sourceHash": "source_hash",
    "modelHash": "model_hash",
    "diagnosticsHash": "diagnostics_hash",
}
_COMMANDS = "subject_kind='draft' OR method IN ('draft.write','draft.discard')"


def draft_summary(row):
    return {name: row[column] for name, column in _FIELDS.items()}


def _corrupt():
    return DeskWeaveError("STORAGE_CORRUPT", "草稿内容、依赖版本或编辑回执不一致。")


def _hash(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _version(value):
    return type(value) is int and 0 <= value <= MAX_SAFE_INTEGER


def _check_write(value, created_at, previous, checkpoint):
    if value.keys() != _FIELDS.keys() | {"snapshot"} or value["savedAt"] != created_at:
        raise _corrupt()
    edit, model = value["editVersion"], value["modelEditVersion"]
    if not _version(edit) or (previous and edit <= previous["editVersion"]):
        raise _corrupt()
    if not _hash(value["sourceHash"]) or not _hash(value["diagnosticsHash"]):
        raise _corrupt()
    if model is None:
        if value["modelHash"] is not None:
            raise _corrupt()
    elif not _hash(value["modelHash"]) or not _version(model) or model > edit:
        raise _corrupt()
    if value["validationState"] != ("valid" if model == edit else "invalid"):
        raise _corrupt()

    # Replayed descriptors describe the original response. They do not grant
    # access to superseded bytes or add those bytes to the backup inventory.
    snapshot = value["snapshot"]
    validate("urn:deskweave:draft:1#/$defs/draftSnapshot", snapshot, checkpoint=checkpoint)
    if any(snapshot[key] != value[key] for key in _FIELDS if not key.endswith("Hash")):
        raise _corrupt()
    for field, identity in (
        ("sourceResource", "sourceHash"),
        ("lastValidModelResource", "modelHash"),
        ("diagnosticsResource", "diagnosticsHash"),
    ):
        resource = snapshot[field]
        if resource is not None and resource["sha256"] != value[identity]:
            raise _corrupt()
    count, preview = snapshot["diagnosticCount"], snapshot["diagnostics"]
    if (
        bool(count) != (value["validationState"] == "invalid")
        or len(preview) != min(100, count)
        or (snapshot["diagnosticsResource"] is not None) != (count > 100)
    ):
        raise _corrupt()
    if count <= 100 and digest(preview, checkpoint=checkpoint) != value["diagnosticsHash"]:
        raise _corrupt()


def _history(db, checkpoint):
    # Group by document, not arrival time or client clock. Only one branch's
    # latest write and discard are needed, including on long editing histories.
    rows = db.execute(
        f"SELECT * FROM command_receipt WHERE {_COMMANDS} ORDER BY subject_id,authorization_ref,"
        "CASE WHEN json_valid(result) THEN json_extract(result,'$.editVersion') END,method DESC"
    )
    rows.row_factory = sqlite3.Row
    for key, records in groupby(rows, lambda r: (r["subject_id"], r["authorization_ref"])):
        if any(type(part) is not str or not 1 <= len(part) <= 256 for part in key):
            raise _corrupt()
        latest = discarded = owner = None
        for row in records:
            checkpoint()
            value = loads(row["result"], checkpoint=checkpoint)
            if (
                row["subject_kind"] != "draft"
                or type(value) is not dict
                or (value.get("workflowId"), value.get("editorId")) != key
                or not _hash(row["payload_hash"])
            ):
                raise _corrupt()
            version = value.get("editVersion")
            current = row["client_id"], row["authorization_version"]
            if row["method"] == "draft.discard":
                validate(
                    "urn:deskweave:service:1#/$defs/draft.discard/properties/result",
                    value,
                    checkpoint=checkpoint,
                )
                if not value["discarded"]:
                    continue
                if (
                    discarded
                    or latest is None
                    or owner != current
                    or version != latest["editVersion"]
                ):
                    raise _corrupt()
                discarded = row["request_id"], row["created_at"]
            elif row["method"] == "draft.write" and not discarded:
                _check_write(value, row["created_at"], latest, checkpoint)
                latest, owner = value, current
            else:
                raise _corrupt()
        if latest is not None:
            yield key, owner, latest, discarded


def _check_content(db, key, row, snapshot, read_bytes, checkpoint):
    def content(identity, field):
        data = read_bytes(identity)
        resource = snapshot[field]
        if resource is not None and resource["length"] != len(data):
            raise _corrupt()
        return data

    def document(identity, field):
        return loads(content(identity, field), max_bytes=33_554_432, checkpoint=checkpoint)

    def references(query):
        rows = db.execute(query + " WHERE t.workflow_id=? AND t.editor_id=?", key)
        rows.row_factory = None
        return set(rows)

    # The current text may be syntactically invalid. Preserve every UTF-8 byte.
    content(row["source_hash"], "sourceResource").decode("utf-8")
    diagnostics = document(row["diagnostics_hash"], "diagnosticsResource")
    if (
        type(diagnostics) is not list
        or len(diagnostics) != snapshot["diagnosticCount"]
        or diagnostics[:100] != snapshot["diagnostics"]
    ):
        raise _corrupt()
    for item in diagnostics[100:]:
        validate("urn:deskweave:query:1#/$defs/diagnosticsItem", item, checkpoint=checkpoint)
    assets, workflows = set(), set()
    if row["model_hash"] is not None:
        model = document(row["model_hash"], "lastValidModelResource")
        validate("urn:deskweave:draft:1#/$defs/modelContent", model, checkpoint=checkpoint)
        resources = model["definition"]["resources"]
        if model["definition"]["id"] != key[0] or resources.keys() != model["dependencies"].keys():
            raise _corrupt()
        for name, binding in model["dependencies"].items():
            checkpoint()
            if binding["kind"] != resources[name]["kind"]:
                raise _corrupt()
            if binding["kind"] == "workflow":
                if set(binding) != {"kind", "workflowId", "revision"}:
                    raise _corrupt()
                workflows.add((binding["workflowId"], binding["revision"]))
            else:
                assets.add(
                    (
                        binding["assetId"],
                        binding["assetVersion"],
                        binding["kind"],
                        binding["sha256"],
                    )
                )
    if workflows != references(
        "SELECT r.workflow_id,r.id FROM draft_workflow_ref t "
        "JOIN revision r ON r.id=t.target_revision"
    ) or assets != references(
        "SELECT v.asset_id,v.id,a.kind,v.content_hash FROM draft_asset_ref t "
        "JOIN asset_version v ON v.id=t.asset_version JOIN asset a ON a.id=v.asset_id"
    ):
        raise _corrupt()


def check_drafts(db, read_bytes, checkpoint):
    if db.execute("PRAGMA user_version").fetchone()[0] < 12:
        if db.execute(f"SELECT 1 FROM command_receipt WHERE {_COMMANDS} LIMIT 1").fetchone():
            raise _corrupt()
        return
    for table in ("draft", "draft_workflow_ref", "draft_asset_ref"):
        if db.execute(f"PRAGMA foreign_key_check({table})").fetchone():
            raise _corrupt()
    if db.execute(
        "SELECT 1 FROM draft d JOIN revision r ON d.base_revision=r.id "
        "WHERE d.workflow_id<>r.workflow_id LIMIT 1"
    ).fetchone():
        raise _corrupt()
    remaining = db.execute(
        "SELECT (SELECT count(*) FROM draft)+(SELECT count(*) FROM draft_tombstone)"
    ).fetchone()[0]
    try:
        for key, owner, result, discarded in _history(db, checkpoint):
            table = "draft_tombstone" if discarded else "draft"
            cursor = db.execute(f"SELECT * FROM {table} WHERE workflow_id=? AND editor_id=?", key)
            cursor.row_factory = sqlite3.Row
            row = cursor.fetchone()
            if row is None or (row["owner_principal"], row["authorization_version"]) != owner:
                raise _corrupt()
            remaining -= 1
            if discarded:
                if (
                    row["discarded_version"] != result["editVersion"]
                    or (row["request_key"], row["discarded_at"]) != discarded
                ):
                    raise _corrupt()
            else:
                snapshot = result.pop("snapshot")
                if draft_summary(row) != result:
                    raise _corrupt()
                _check_content(db, key, row, snapshot, read_bytes, checkpoint)
    except UnicodeDecodeError as error:
        raise _corrupt() from error
    except DeskWeaveError as error:
        if error.code not in ("INVALID_ARGUMENT", "LIMIT_EXCEEDED"):
            raise
        raise _corrupt() from error
    if remaining:
        raise _corrupt()
