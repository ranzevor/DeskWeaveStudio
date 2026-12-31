"""Resolve logical asset users and page a fixed, permission-filtered reference list."""

from __future__ import annotations

import uuid
from heapq import merge

from deskweave.engine import draft_records
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, loads

# Revisions and run plans are immutable. A new frame can begin in an existing
# run, so its creation sequence needs a separate upper bound.
_REFERENCES = """
WITH versions AS (
    SELECT id FROM asset_version
    WHERE asset_id=:asset AND (:version IS NULL OR id=:version)
), allowed AS (
    SELECT value FROM json_each(:workflows)
), bound_runs AS (
    SELECT r.id, root.name, a.asset_version,
           :run_read AND (:workflows IS NULL OR NOT EXISTS (
               SELECT 1 FROM run_workflow_ref w JOIN revision d ON d.id=w.revision_id
               WHERE w.run_id=r.id AND d.workflow_id NOT IN allowed
           )) AS visible
    FROM versions v JOIN run_asset_ref a ON a.asset_version=v.id
    JOIN run r ON r.id=a.run_id JOIN revision root ON root.id=r.revision_id
    WHERE r.sequence<=:run
), refs(kind, owner, version, label) AS (
    SELECT 'revision', r.id, v.id,
           CASE WHEN :workflow_read AND (:workflows IS NULL OR r.workflow_id IN allowed)
                THEN r.name END
    FROM versions v JOIN revision_asset_ref a ON a.asset_version=v.id
    JOIN revision r ON r.id=a.revision_id WHERE r.sequence<=:revision
    UNION ALL
    SELECT 'run', b.id, b.asset_version, CASE WHEN b.visible THEN b.name END
    FROM bound_runs b
    UNION ALL
    SELECT 'frame', f.id, b.asset_version,
           CASE WHEN b.visible AND :workflow_read THEN r.name WHEN b.visible THEN b.name END
    FROM bound_runs b JOIN frame f ON f.run_id=b.id
    JOIN revision_asset_ref a ON a.revision_id=f.revision_id AND a.asset_version=b.asset_version
    JOIN revision r ON r.id=f.revision_id WHERE f.sequence<=:frame
)
"""


# A mutable branch is counted once per public (editor, asset version) pair.
_DRAFTS = f"""
SELECT r.editor_id AS owner, r.asset_version AS version,
       MAX(CASE WHEN {draft_records.VISIBLE} THEN '本地草稿' END) AS label
FROM asset_version v JOIN draft_asset_ref r ON r.asset_version=v.id
JOIN draft d USING(workflow_id,editor_id)
WHERE v.asset_id=:asset AND (:version IS NULL OR v.id=:version)
GROUP BY r.editor_id,r.asset_version
"""

# Terminal input jobs release their foreign key in the settlement transaction.
_INPUTS = """
SELECT o.id AS owner, o.asset_version AS version,
       CASE WHEN o.owner_client_id=:input_owner AND o.authorization_ref=:input_owner
            AND o.authorization_version=:generation THEN '单次输入' END AS label
FROM asset_version v JOIN operation o ON o.asset_version=v.id
WHERE v.asset_id=:asset AND (:version IS NULL OR v.id=:version)
AND o.method='input.submit'
"""

_MUTABLE = (("draft", _DRAFTS), ("operation", _INPUTS))


def _bounds(db, asset_id, asset_version):
    source = {"asset": asset_id, "version": asset_version}
    for table in ("revision", "run", "frame"):
        source[table] = db.execute(f"SELECT COALESCE(MAX(sequence),0) FROM {table}").fetchone()[0]
    return source


def _access(session):
    return draft_records.access(session) | {
        "run_read": "run.read" in session.permissions,
        "input_owner": session.client_id
        if session.local and {"desktop.input", "asset.read"} <= session.permissions
        else None,
    }


def _catalogs(engine, db, session, asset_id, asset_version):
    # Retire the cursor in the same transaction that releases its pin.
    # A clock adjustment after deletion must not revive a page with missing members.
    db.execute("DELETE FROM query_snapshot WHERE expires_at<=?", (engine.clock(),))
    for row in db.execute(
        "SELECT id,owner,authorization_version,source FROM query_snapshot "
        "WHERE json_extract(source,'$.kind')='asset'"
    ):
        engine.workspace.check_deadline()
        source = loads(row["source"])
        # A catalog holds all matching members, including those on unread pages.
        watermark = source["watermark"]
        match = db.execute(
            "SELECT id FROM asset_version WHERE asset_id=? AND sequence<=? "
            "AND (valid_until IS NULL OR valid_until>?) AND instr(name_key,?)>0",
            (asset_id, watermark, watermark, source["nameContains"]),
        ).fetchone()
        if match is not None and (asset_version is None or match[0] == asset_version):
            visible = (row["owner"], row["authorization_version"]) == (
                session.id,
                session.authorization_version,
            )
            yield "querySnapshot", row["id"], match[0], "资产目录" if visible else None


def _individual(engine, db, session, asset_id, asset_version):
    yield from _catalogs(engine, db, session, asset_id, asset_version)
    yield from engine._asset_live_uses(db, session, asset_id, asset_version)


def _ranges(engine, db, session, asset_id, version):
    # Overlapping ranges of one owner must count each version only once.
    owners = {}
    for kind, owner, upper, label in engine._asset_usage_ranges(db, session, asset_id, version):
        key = (kind, owner)
        if key not in owners or upper > owners[key][0]:
            owners[key] = (upper, label)
    for (kind, owner), (upper, label) in owners.items():
        yield kind, owner, upper, label


def uses(engine, db, session, asset_id, asset_version=None):
    """Check current users in the caller's transaction, including inaccessible owners."""
    arguments = _bounds(db, asset_id, asset_version) | _access(session)
    for row in db.execute(_REFERENCES + "SELECT * FROM refs", arguments):
        yield tuple(row)
    for kind, query in _MUTABLE:
        for owner, version, label in db.execute(query, arguments):
            yield kind, owner, version, label
    yield from _individual(engine, db, session, asset_id, asset_version)
    for kind, owner, upper, label in _ranges(engine, db, session, asset_id, asset_version):
        for (version,) in db.execute(
            "SELECT id FROM asset_version WHERE asset_id=? AND sequence<=? AND (? IS NULL OR id=?)",
            (asset_id, upper, asset_version, asset_version),
        ):
            yield kind, owner, version, label


def _keep_members(db, source, arguments, kind, query):
    # Neither draft branches nor unresolved inputs are bounded by the control frame.
    # Keep only visible member IDs on this connection, never the original content.
    total, visible = db.execute(
        f"SELECT COUNT(*),COUNT(label) FROM ({query})", arguments
    ).fetchone()
    if visible:
        key = f"{kind}UseKey"
        db.execute(
            f"CREATE TEMP TABLE IF NOT EXISTS reference_{kind} (snapshot_key TEXT, "
            "owner TEXT,version TEXT,PRIMARY KEY(snapshot_key,owner,version)) WITHOUT ROWID"
        )
        db.execute(
            f"CREATE TEMP TRIGGER IF NOT EXISTS release_reference_{kind}s "
            "AFTER DELETE ON main.query_snapshot "
            f"WHEN json_extract(OLD.source,'$.{key}') IS NOT NULL BEGIN "
            f"DELETE FROM reference_{kind} "
            f"WHERE snapshot_key=json_extract(OLD.source,'$.{key}'); END"
        )
        source[key] = uuid.uuid4().hex
        db.execute(
            f"INSERT INTO temp.reference_{kind} SELECT :key,owner,version FROM ({query}) "
            "WHERE label IS NOT NULL",
            arguments | {"key": source[key]},
        )
    return total, visible


def _keep_versions(db, asset_id, upper):
    # Finished backups no longer prevent deletion. Their earlier reference pages
    # still need the old version IDs. Share a metadata-only version index
    # per asset across all of its open backup ranges on this connection.
    db.execute(
        "CREATE TEMP TABLE IF NOT EXISTS reference_version (asset_key TEXT, "
        "version TEXT, seq INTEGER, PRIMARY KEY(asset_key,version)) WITHOUT ROWID"
    )
    db.execute(
        "CREATE TEMP TRIGGER IF NOT EXISTS release_reference_versions "
        "AFTER DELETE ON main.query_snapshot "
        "WHEN json_extract(OLD.source,'$.rangeKey') IS NOT NULL BEGIN "
        "DELETE FROM reference_version WHERE asset_key=json_extract(OLD.source,'$.rangeKey') "
        "AND NOT EXISTS (SELECT 1 FROM query_snapshot "
        "WHERE json_extract(source,'$.rangeKey')=json_extract(OLD.source,'$.rangeKey')); END"
    )
    key = digest(asset_id)
    db.execute(
        "INSERT INTO temp.reference_version SELECT ?,id,sequence FROM asset_version "
        "WHERE asset_id=? AND sequence<=? AND sequence>(SELECT COALESCE(MAX(seq),0) "
        "FROM temp.reference_version WHERE asset_key=?)",
        (key, asset_id, upper, key),
    )
    return key


def _snapshot(engine, db, session, params):
    version = params.get("assetVersion")
    row = db.execute(
        "SELECT id,current_version,(SELECT COUNT(*) FROM asset_version WHERE asset_id=a.id) "
        "FROM asset a WHERE a.id=COALESCE(?,(SELECT asset_id FROM asset_version WHERE id=?))",
        (params.get("assetId"), version),
    ).fetchone()
    if row is None:
        message = (
            "指定资产版本不对应当前工作空间的资产版本记录。"
            if version is not None
            else "指定资产标识不对应当前工作空间的资产记录。"
        )
        raise DeskWeaveError("ASSET_NOT_FOUND", message)
    asset_id, head, count = row
    source = _bounds(db, asset_id, version)
    arguments = source | _access(session)
    total, visible = db.execute(
        _REFERENCES + "SELECT COUNT(*),COUNT(label) FROM refs", arguments
    ).fetchone()
    for kind, query in _MUTABLE:
        members, shown = _keep_members(db, source, arguments, kind, query)
        total += members
        visible += shown

    # Catalog, resource and job limits bound the number of mutable owners.
    # The query retains visible metadata without acquiring new content pins.
    items = {}
    ranges = []
    for kind, owner, item, label in _individual(engine, db, session, asset_id, version):
        items[kind, owner, item] = label
    for kind, owner, upper, label in _ranges(engine, db, session, asset_id, version):
        if version is not None:
            items[kind, owner, version] = label
            continue
        size = db.execute(
            "SELECT COUNT(*) FROM asset_version WHERE asset_id=? AND sequence<=?",
            (asset_id, upper),
        ).fetchone()[0]
        total += size
        if label is not None:
            visible += size
            ranges.append([kind, owner, upper, label])
    if ranges:
        source["rangeKey"] = _keep_versions(db, asset_id, max(r[2] for r in ranges))
        source["ranges"] = sorted(ranges)
    source["items"] = sorted([*k, v] for k, v in items.items() if v is not None)
    total += len(items)
    visible += len(source["items"])
    return source, {
        "assetId": asset_id,
        "currentVersion": head,
        "versionCount": count,
        "scope": "version" if version is not None else "asset",
        "assetVersion": version,
        "totalReferences": total,
        "hiddenReferences": total - visible,
    }


def _member_rows(db, source, position, limit, kind, label):
    key = f"{kind}UseKey"
    if key not in source or position[0] > kind:
        return
    after = position[1:] if position[0] == kind else ("", "")
    for owner, version in db.execute(
        f"SELECT owner,version FROM temp.reference_{kind} WHERE snapshot_key=? "
        "AND (owner,version)>(?,?) ORDER BY owner,version LIMIT ?",
        (source[key], *after, limit),
    ):
        yield kind, owner, version, label


def _range_rows(db, source, position, limit):
    for kind, owner, upper, label in source.get("ranges", ()):
        if (kind, owner) < position[:2]:
            continue
        after = position[2] if (kind, owner) == position[:2] else ""
        for (version,) in db.execute(
            "SELECT version FROM temp.reference_version WHERE asset_key=? AND version>? AND seq<=? "
            "ORDER BY version LIMIT ?",
            (source["rangeKey"], after, upper, limit),
        ):
            yield kind, owner, version, label


def read(engine, session, params):
    def reader(db, source, position, limit):
        after = tuple(position or ("", "", ""))
        rows = db.execute(
            _REFERENCES
            + "SELECT * FROM refs WHERE label IS NOT NULL AND (kind,owner,version)>(:k,:o,:v) "
            "ORDER BY kind,owner,version LIMIT :limit",
            source
            | _access(session)
            | {"k": after[0], "o": after[1], "v": after[2], "limit": limit},
        )
        live = (tuple(item) for item in source["items"] if tuple(item[:3]) > after)
        for kind, owner, version, label in merge(
            map(tuple, rows),
            live,
            _member_rows(db, source, after, limit, "draft", "本地草稿"),
            _member_rows(db, source, after, limit, "operation", "单次输入"),
            _range_rows(db, source, after, limit),
        ):
            yield (
                [kind, owner, version],
                {
                    "ownerKind": kind,
                    "ownerId": owner,
                    "assetVersion": version,
                    "displayName": label,
                },
            )

    def project(page):
        return {
            **page.pop("extra"),
            "references": page.pop("items"),
            **page,
        }

    return engine.pages.read(
        session.id,
        session.authorization_version,
        digest({"method": "asset.references", **params, "cursor": None}),
        params["pageSize"],
        factory=lambda db: _snapshot(engine, db, session, params),
        reader=reader,
        project=project,
        max_bytes=engine.result_limit("asset.references"),
        cursor=params["cursor"],
    )
