"""Format 9 stores corroborating digests, never a replayable cursor or grant."""

from __future__ import annotations

import sqlite3
import time

from deskweave.errors import DeskWeaveError
from deskweave.json import digest


def _target_hash(token):
    return None if token is None else digest(token)


def record_transition(db, run_id, state, version, pause=None, *, expiry=None):
    """Called inside the same transaction as the state, control receipt and event."""
    if state == "paused":
        if pause is None:
            return
        binding = db.execute(
            "SELECT agent_epoch,lease_id,generation FROM run_input_lease "
            "WHERE run_id=? AND cleanup='pending'",
            (run_id,),
        ).fetchone()
        if binding is None or tuple(binding) != (
            pause["agentEpoch"],
            pause["leaseId"],
            pause["generation"],
        ):
            raise DeskWeaveError("LEASE_EXPIRED", "原输入租约已变化，无法保存暂停检查点。")
        cursor = pause["cursor"]
        if cursor is not None:
            row = db.execute(
                "SELECT 1 FROM effect_intent WHERE run_id=? AND agent_epoch=? "
                "AND lease_id=? AND generation=? AND segment_id=? AND payload_hash=? "
                "AND state IN ('in_flight','uncertain')",
                (run_id, *binding, cursor["segmentId"], cursor["payloadHash"]),
            ).fetchone()
            if row is None:
                raise DeskWeaveError("EFFECT_UNCERTAIN", "暂停游标无法关联原输入段。")
        # A successful continuation may reach the next pause in the original
        # segment before its reply. Close the old checkpoint in this same commit.
        _close(db, run_id, "running", expiry)
        db.execute(
            "INSERT INTO pause_record(run_id,control_version,pause_id,agent_epoch,lease_id,"
            "generation,checkpoint_hash,held_inputs_hash,target_state_hash,input_target_hash,"
            "expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                version,
                pause["pauseId"],
                *binding,
                pause["checkpointHash"],
                pause["heldInputsHash"],
                pause["targetStateHash"],
                _target_hash(pause["inputTargetToken"]),
                pause["expiresAt"],
            ),
        )
        return
    _close(db, run_id, state, expiry)


def _close(db, run_id, state, expiry):
    closed = db.execute(
        "UPDATE pause_record SET ended_by=? WHERE run_id=? AND ended_by IS NULL",
        (state, run_id),
    )
    if closed.rowcount:
        # A shorter renewal or a previously observed expiry can precede the
        # original wall-clock deadline. Restart recovery has only the stored time.
        now, expired = (time.time(), ()) if expiry is None else expiry(run_id)
        if expired:
            db.executemany(
                "UPDATE resume_plan SET state='expired' "
                "WHERE id=? AND run_id=? AND state='prepared'",
                ((key, run_id) for key in expired),
            )
        db.execute(
            "UPDATE resume_plan SET state=CASE WHEN expires_at<=? THEN 'expired' "
            "ELSE 'cancelled' END WHERE run_id=? AND state='prepared'",
            (now, run_id),
        )


def _active(db, plan, checkpoint_hash):
    row = db.execute(
        "SELECT 1 FROM pause_record p JOIN run r ON r.id=p.run_id "
        "JOIN run_input_lease l ON l.run_id=p.run_id "
        "WHERE p.run_id=? AND p.control_version=? AND p.pause_id=? AND p.ended_by IS NULL "
        "AND r.state='paused' AND r.control_version=p.control_version "
        "AND p.checkpoint_hash=? AND l.agent_epoch=p.agent_epoch AND l.lease_id=p.lease_id "
        "AND l.generation=p.generation AND l.cleanup='pending'",
        (plan["runId"], plan["controlVersion"], plan["pauseId"], checkpoint_hash),
    ).fetchone()
    if row is None:
        raise DeskWeaveError("REVISION_CONFLICT", "暂停状态或输入租约已变化。")


def prepare(db, plan, checkpoint_hash, owner_hash, expires):
    _active(db, plan, checkpoint_hash)
    db.execute(
        "INSERT INTO resume_plan(id,run_id,control_version,pause_id,owner_hash,plan_hash,"
        "restore_target_hash,expires_at,state) VALUES(?,?,?,?,?,?,?,?,'prepared')",
        (
            plan["planId"],
            plan["runId"],
            plan["controlVersion"],
            plan["pauseId"],
            owner_hash,
            plan["planHash"],
            _target_hash(plan["restoreTargetToken"]),
            expires,
        ),
    )


def plan_state(db, run_id, plan_id, owner_hash):
    row = db.execute(
        "SELECT state,control_version FROM resume_plan WHERE id=? AND run_id=? AND owner_hash=?",
        (plan_id, run_id, owner_hash),
    ).fetchone()
    if row is None:
        raise DeskWeaveError("RESOURCE_DENIED", "当前连接没有此继续计划。")
    return tuple(row)


def expire(db, now):
    db.execute(
        "UPDATE resume_plan SET state='expired' WHERE state='prepared' AND expires_at<=?",
        (now,),
    )


def invalidate(db, plan_id, owner_hash, *, expired=False):
    state = "expired" if expired else "cancelled"
    return (
        db.execute(
            "UPDATE resume_plan SET state=? WHERE id=? AND owner_hash=? AND state='prepared'",
            (state, plan_id, owner_hash),
        ).rowcount
        == 1
    )


def commit_expiry(workspace, plan_id, owner_hash, *, budget=None):
    """Preserve an observed expiry after the failed request has rolled back."""

    def confirmed(db):
        return (
            db.execute(
                "SELECT 1 FROM resume_plan WHERE id=? AND owner_hash=? AND state='expired'",
                (plan_id, owner_hash),
            ).fetchone()
            is not None
        )

    try:
        with workspace.transaction(
            deadline=None if budget is None else budget.deadline,
            acquire=None if budget is None else budget.acquire,
            confirm_commit=confirmed,
        ) as db:
            invalidate(db, plan_id, owner_hash, expired=True)
    except sqlite3.Error as error:
        raise DeskWeaveError(
            "STORAGE_UNAVAILABLE", "无法保存继续计划的过期状态，请核对原请求。", retry="afterQuery"
        ) from error


def consume(db, plan, checkpoint_hash, owner_hash, request_id, attempt_id, now):
    # Commit the one-use decision before handing an attempt to the Agent.
    # Only the subsequent run receipt confirms a successful continuation.
    _active(db, plan, checkpoint_hash)
    result = db.execute(
        "UPDATE resume_plan SET state='consumed',consumed_by_request=?,resume_attempt_id=? "
        "WHERE id=? AND run_id=? AND control_version=? AND pause_id=? AND plan_hash=? "
        "AND owner_hash=? AND state='prepared' AND expires_at>?",
        (
            request_id,
            attempt_id,
            plan["planId"],
            plan["runId"],
            plan["controlVersion"],
            plan["pauseId"],
            plan["planHash"],
            owner_hash,
            now,
        ),
    )
    if result.rowcount != 1:
        raise DeskWeaveError("RESOURCE_DENIED", "继续计划已失效，请重新准备。")
