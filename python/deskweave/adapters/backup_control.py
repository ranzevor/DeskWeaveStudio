"""Match control outcomes and checkpoints to immutable state events in one pass."""

from heapq import merge

from deskweave.adapters.run_commands import (
    CONTROL_METHODS,
    check_control_version,
    decode_control_result,
)
from deskweave.errors import DeskWeaveError


def _inconsistent():
    return DeskWeaveError("STORAGE_CORRUPT", "运行控制回执、暂停检查点与运行事件不一致。")


def _receipts(db, checkpoint, *, native):
    # SQLite orders the rows, so no per-run receipt list is kept in memory.
    rows = db.execute(
        "SELECT c.method,r.id,c.result,r.control_version,r.state,CASE WHEN json_valid(c.result) "
        "THEN json_extract(c.result,'$.controlVersion') END AS version, "
        "CASE WHEN json_valid(c.result) THEN json_extract(c.result,'$.pendingControl') END "
        "FROM command_receipt c LEFT JOIN run r ON c.subject_kind='run' AND c.subject_id=r.id "
        "WHERE c.method IN (?,?,?) ORDER BY r.id,version",
        CONTROL_METHODS,
    )
    for method, run_id, raw, current_version, current_state, version, pending in rows:
        checkpoint()
        result = decode_control_result(method, run_id, raw, checkpoint, native=native)
        if result.get("controlVersion") != version or result.get("pendingControl") != pending:
            raise _inconsistent()
        if result.get("accepted") is True:
            check_control_version(result, current_version, current_state)
            yield run_id, version, result["state"]


def _reservations(db):
    # A native continuation without a client command has no receipt. Only
    # outstanding client reservations must join a consumed plan, once each.
    if db.execute(
        "WITH pending AS ("
        "SELECT json_extract(result,'$.pendingControl') AS attempt,subject_id,request_id "
        "FROM command_receipt WHERE method='run.resume' "
        "AND json_type(result,'$.pendingControl')='text') "
        "SELECT 1 FROM pending GROUP BY attempt HAVING count(*)>1 "
        "UNION ALL SELECT 1 FROM (SELECT * FROM pending EXCEPT "
        "SELECT resume_attempt_id,run_id,consumed_by_request FROM resume_plan "
        "WHERE state='consumed') LIMIT 1"
    ).fetchone():
        raise _inconsistent()


def check_control_history(db, read_document, checkpoint):
    native = db.execute("PRAGMA user_version").fetchone()[0] >= 9
    receipts = _receipts(db, checkpoint, native=native)
    if native:
        pauses = db.execute(
            "SELECT run_id,control_version,'paused' FROM pause_record "
            "ORDER BY run_id,control_version"
        )
        required = merge(receipts, pauses, key=lambda item: item[:2])
    else:
        if db.execute(
            "SELECT 1 FROM command_receipt WHERE method IN "
            "('run.resume.prepare','run.resume.discard') LIMIT 1"
        ).fetchone():
            raise _inconsistent()
        required = receipts

    # An event sequence counts other events too. Read the control version from
    # the payload, including early queued events with no dataVersion.
    wanted = next(required, None)
    for run_id, identity in db.execute(
        "SELECT run_id,payload_hash FROM run_event "
        "WHERE kind='run.state.changed' ORDER BY run_id,seq"
    ):
        if wanted is None:
            break
        checkpoint()
        if type(run_id) is not str:
            raise _inconsistent()
        if run_id < wanted[0]:
            continue
        if run_id != wanted[0]:
            raise _inconsistent()
        event = read_document(identity)
        if type(event) is not dict or type(event.get("controlVersion")) is not int:
            raise _inconsistent()
        version = event["controlVersion"]
        if version < wanted[1]:
            continue
        # A repeated pause or two joined native requests can share one event.
        while wanted is not None and wanted[:2] == (run_id, version):
            if wanted[2] != event.get("state"):
                raise _inconsistent()
            wanted = next(required, None)
        if wanted is not None and wanted[:2] < (run_id, version):
            raise _inconsistent()
    if wanted is not None:
        raise _inconsistent()
    if native:
        _reservations(db)
