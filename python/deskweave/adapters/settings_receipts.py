"""Validate settings command results without applying their inherited values."""

import sqlite3

from deskweave.adapters.runtime_settings import needs_restart_version, read_settings_state
from deskweave.contracts import method_schema, validate
from deskweave.domain.settings import validate_workspace_snapshot
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_SAFE_INTEGER, digest, dumps, loads

KEYS = frozenset({"runtime.maxQueuedRuns", "runtime.interruptPolicy"})


def request_hash(params, checkpoint):
    return digest({"method": "settings.update", "params": params}, checkpoint=checkpoint)


def _corrupt():
    return DeskWeaveError("STORAGE_CORRUPT", "工作空间运行设置与写入回执不一致。")


def _request(result):
    # set always leaves an explicit override, even for the inherited value.
    # The change list retains request order. No second copy of the batch is needed.
    snapshot = result["snapshot"]
    validate_workspace_snapshot(snapshot)
    overrides = snapshot["overrides"]
    updates = []
    seen = set()
    for change in result["changes"]:
        key = change["key"]
        if key in seen or key not in KEYS or change["activation"] != "nextRun":
            raise _corrupt()
        seen.add(key)
        if key in overrides:
            updates.append({"op": "set", "key": key, "value": overrides[key]})
        else:
            updates.append({"op": "reset", "key": key})
    changed = any(item["changed"] for item in result["changes"])
    if result["activation"] != ("nextRun" if changed else "immediate"):
        raise _corrupt()
    return {
        "scope": "workspace",
        "expectedVersion": snapshot["version"] - int(changed),
        "expectedBaseVersion": snapshot["baseVersion"],
        "updates": updates,
    }


def read_result(row, checkpoint):
    if (
        row["method"] != "settings.update"
        or row["subject_kind"] != "settings"
        or type(row["subject_id"]) is not str
        or not 1 <= len(row["subject_id"]) <= 128
        or type(row["client_id"]) is not str
        or not 1 <= len(row["client_id"]) <= 128
        or type(row["request_id"]) is not str
        or not 1 <= len(row["request_id"]) <= 128
        or row["authorization_ref"] != row["client_id"]
        or type(row["authorization_version"]) is not int
        or not 1 <= row["authorization_version"] <= MAX_SAFE_INTEGER
        or type(row["result"]) is not str
    ):
        raise _corrupt()
    try:
        result = loads(row["result"], checkpoint=checkpoint)
        validate(method_schema("settings.update", "result"), result, checkpoint=checkpoint)
        params = _request(result)
        validate(method_schema("settings.update", "params"), params, checkpoint=checkpoint)
        if (
            row["payload_hash"] != request_hash(params, checkpoint)
            or row["result"] != dumps(result, checkpoint=checkpoint).decode()
        ):
            raise _corrupt()
    except DeskWeaveError as error:
        if error.code not in {"INVALID_ARGUMENT", "LIMIT_EXCEEDED"}:
            raise
        raise _corrupt() from error
    return result


def check_settings_receipts(db, checkpoint, workspace_id=None):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    rows = db.execute(
        "SELECT * FROM command_receipt WHERE subject_kind='settings' OR method='settings.update'"
    )
    rows.row_factory = sqlite3.Row
    if version < 15:
        if rows.fetchone() is not None:
            raise _corrupt()
        return
    current, overrides, restart = read_settings_state(db)
    latest = {}
    high = 0
    for row in rows:
        checkpoint()
        if workspace_id is not None and row["subject_id"] != workspace_id:
            raise _corrupt()
        result = read_result(row, checkpoint)
        snapshot = result["snapshot"]
        number = snapshot["version"]
        if number == current == restart and needs_restart_version(snapshot, overrides):
            # A current receipt still includes a transient layer. Reopening
            # with the same version would make that outdated snapshot writable.
            raise _corrupt()
        high = max(high, number)
        # Only keys in this batch were persisted. A host can also have
        # unrelated memory-only edits in the historical response.
        for change in result["changes"]:
            key = change["key"]
            value = snapshot["overrides"].get(key)
            previous = latest.get(key)
            if previous is None or number > previous[0]:
                latest[key] = number, value
            elif number == previous[0] and value != previous[1]:
                raise _corrupt()
    if high != current or any(overrides.get(k) != latest.get(k, (0, None))[1] for k in KEYS):
        raise _corrupt()
