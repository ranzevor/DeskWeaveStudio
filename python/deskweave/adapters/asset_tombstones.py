"""Logical asset deletion and the matching durable command result."""

from __future__ import annotations

import sqlite3
from itertools import zip_longest

from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_SAFE_INTEGER, digest, dumps


def deletion_hash(params, checkpoint):
    return digest({"method": "asset.delete", "params": params}, checkpoint=checkpoint)


def deletion_result(asset_id, count):
    return {
        "assetId": asset_id,
        "deleted": True,
        "removedVersionCount": count,
        "contentCleanup": "deferred",
    }


def _inconsistent():
    return DeskWeaveError("STORAGE_CORRUPT", "资产删除记录、当前版本或请求回执不一致。")


_TOMBSTONES = (
    "SELECT t.asset_id,t.current_version,t.removed_version_count,t.deleted_at,a.id,v.id "
    "FROM asset_tombstone t LEFT JOIN asset a ON a.id=t.asset_id "
    "LEFT JOIN asset_version v ON v.id=t.current_version "
)


def _validate(record, row, checkpoint):
    if record is None or row is None:
        raise _inconsistent()
    asset, head, count, deleted, active, version = record
    if (
        active is not None
        or version is not None
        or type(asset) is not str
        or not 1 <= len(asset) <= 256
        or type(head) is not str
        or not 1 <= len(head) <= 256
        or type(count) is not int
        or not 1 <= count <= MAX_SAFE_INTEGER
        or row["method"] != "asset.delete"
        or row["subject_kind"] != "asset"
        or row["subject_id"] != asset
        or row["created_at"] != deleted
        or row["authorization_ref"] is not None
        or type(row["authorization_version"]) is not int
        or not 1 <= row["authorization_version"] <= MAX_SAFE_INTEGER
    ):
        raise _inconsistent()

    params = {"assetId": asset, "expectedCurrentVersion": head}
    result = deletion_result(asset, count)
    if (
        row["payload_hash"] != deletion_hash(params, checkpoint)
        or row["result"] != dumps(result, checkpoint=checkpoint).decode()
    ):
        raise _inconsistent()
    return result


def read_deletion(db, row, checkpoint):
    record = db.execute(_TOMBSTONES + "WHERE t.asset_id=?", (row["subject_id"],)).fetchone()
    return _validate(record, row, checkpoint)


def check_deletions(db, version, checkpoint):
    # Each deletion has exactly one receipt. Old backups must contain neither.
    receipts = db.execute(
        "SELECT * FROM command_receipt WHERE subject_kind='asset' OR method='asset.delete' "
        "ORDER BY subject_id"
    )
    receipts.row_factory = sqlite3.Row
    records = db.execute(_TOMBSTONES + "ORDER BY t.asset_id") if version >= 11 else ()
    for record, row in zip_longest(records, receipts):
        checkpoint()
        _validate(record, row, checkpoint)
