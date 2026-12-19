"""Store only explicit workspace overrides in the caller's SQLite transaction."""

from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_SAFE_INTEGER

_QUEUE = "runtime.maxQueuedRuns"
_POLICY = "runtime.interruptPolicy"


def needs_restart_version(snapshot, persisted):
    """Will dropping the host's memory layers change this public snapshot?"""
    return snapshot["baseVersion"] != 0 or snapshot["overrides"] != persisted


def _valid(version, overrides, restart_version):
    return (
        type(version) is int
        and type(restart_version) is int
        and 0 <= version <= restart_version <= MAX_SAFE_INTEGER
        and type(overrides) is dict
        and overrides.keys() <= {_QUEUE, _POLICY}
        and (version > 0 or not overrides)
        and (
            _QUEUE not in overrides
            or (type(overrides[_QUEUE]) is int and 0 <= overrides[_QUEUE] <= 128)
        )
        and (_POLICY not in overrides or overrides[_POLICY] in ("pause", "ignore"))
    )


def read_settings_state(db):
    rows = db.execute(
        "SELECT id,version,max_queued_runs,interrupt_policy,restart_version "
        "FROM workspace_settings LIMIT 2"
    ).fetchall()
    if len(rows) != 1 or rows[0][0] != 1:
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间运行设置记录缺失或重复。")
    _, version, queue, policy, restart_version = rows[0]
    overrides = {}
    if queue is not None:
        overrides[_QUEUE] = queue
    if policy is not None:
        overrides[_POLICY] = policy
    if not _valid(version, overrides, restart_version):
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间运行设置的版本或覆盖值无效。")
    return version, overrides, restart_version


def read_runtime_settings(db):
    """Return the version and overrides covered by public command receipts."""
    return read_settings_state(db)[:2]


def write_runtime_settings(db, version, overrides, *, restart_version=None):
    if restart_version is None:
        restart_version = version
    queue = overrides.get(_QUEUE) if type(overrides) is dict else None
    if type(queue) is float and queue.is_integer():
        overrides = {**overrides, _QUEUE: int(queue)}
    if not _valid(version, overrides, restart_version):
        raise DeskWeaveError("INVALID_ARGUMENT", "工作空间运行设置的版本或覆盖值无效。")
    result = db.execute(
        "UPDATE workspace_settings SET version=?,max_queued_runs=?,interrupt_policy=?,"
        "restart_version=? WHERE id=1",
        (version, overrides.get(_QUEUE), overrides.get(_POLICY), restart_version),
    )
    if result.rowcount != 1:
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间运行设置记录缺失。")


def reserve_restart_version(db, restart_version):
    """Reserve the next opening's version without storing temporary values."""
    if type(restart_version) is not int or not 0 <= restart_version <= MAX_SAFE_INTEGER:
        raise DeskWeaveError("INVALID_ARGUMENT", "工作空间运行设置的重启版本无效。")
    result = db.execute(
        "UPDATE workspace_settings SET restart_version=? WHERE id=1", (restart_version,)
    )
    if result.rowcount != 1:
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间运行设置记录缺失。")
