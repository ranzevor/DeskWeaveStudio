"""Delete one whole logical asset without reclaiming shared content."""

from __future__ import annotations

from deskweave.adapters.asset_tombstones import deletion_hash, deletion_result, read_deletion
from deskweave.adapters.receipts import find_receipt, replay_receipt, write_receipt
from deskweave.adapters.workspace import utc_time
from deskweave.engine import asset_references
from deskweave.errors import DeskWeaveError


def receipt(db, row, session, checkpoint):
    if (
        not {"asset.read", "asset.write"} <= session.permissions
        or session.authorization_version != row["authorization_version"]
        or session.client_id != row["client_id"]
    ):
        raise DeskWeaveError("ACCESS_DENIED", "当前授权不能读取此删除回执。")
    return read_deletion(db, row, checkpoint)


def delete(engine, session, params, request_id):
    workspace = engine.workspace
    asset_id = params["assetId"]
    head = params["expectedCurrentVersion"]
    payload_hash = deletion_hash(params, workspace.check_deadline)

    def confirmed(db):
        saved = find_receipt(db, session.client_id, request_id)
        return (
            saved is not None
            and saved["payload_hash"] == payload_hash
            and receipt(db, saved, session, lambda: None) == result
        )

    with workspace.transaction(isolated=True, confirm_commit=confirmed) as db:
        original = find_receipt(db, session.client_id, request_id)
        if original is not None:
            replay_receipt(original, "asset.delete", payload_hash, workspace.check_deadline)
            result = receipt(db, original, session, workspace.check_deadline)
            return result
        asset = db.execute("SELECT current_version FROM asset WHERE id=?", (asset_id,)).fetchone()
        if asset is None:
            raise DeskWeaveError("ASSET_NOT_FOUND", "资产不存在或已删除。")
        if asset[0] != head:
            raise DeskWeaveError("REVISION_CONFLICT", "资产已更新，请重新核对全部版本的引用。")

        # The listing may be stale or hide owners. Recompute occupancy here
        # while holding the same writer that removes the version index.
        if next(asset_references.uses(engine, db, session, asset_id), None) is not None:
            raise DeskWeaveError("ASSET_REFERENCED", "资产仍有版本被使用。")
        removed = db.execute("DELETE FROM asset_version WHERE asset_id=?", (asset_id,)).rowcount
        released = db.execute("DELETE FROM asset_name_claim WHERE asset_id=?", (asset_id,)).rowcount
        deleted = db.execute(
            "DELETE FROM asset WHERE id=? AND current_version=?", (asset_id, head)
        ).rowcount
        if not removed or released != 1 or deleted != 1:
            raise DeskWeaveError("STORAGE_CORRUPT", "资产索引、版本或名称占用不一致。")
        now = utc_time()
        db.execute(
            "INSERT INTO asset_tombstone(asset_id,current_version,"
            "removed_version_count,deleted_at) "
            "VALUES(?,?,?,?)",
            (asset_id, head, removed, now),
        )
        result = deletion_result(asset_id, removed)
        write_receipt(
            db,
            client_id=session.client_id,
            request_id=request_id,
            method="asset.delete",
            subject_kind="asset",
            subject_id=asset_id,
            payload_hash=payload_hash,
            result=result,
            created_at=now,
            authorization_version=session.authorization_version,
        )
    return result
