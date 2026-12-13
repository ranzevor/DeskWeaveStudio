"""Workspace-local lease associations for input admission and recovery."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass

from deskweave.domain.execution import TERMINAL
from deskweave.errors import DeskWeaveError

_LEASE_TABLE_SQL = (
    "CREATE TABLE run_input_lease ("
    "run_id TEXT PRIMARY KEY NOT NULL REFERENCES run(id),"
    "agent_epoch TEXT NOT NULL CHECK(length(agent_epoch) BETWEEN 1 AND 256),"
    "lease_id TEXT, generation INTEGER,"
    "cleanup TEXT NOT NULL DEFAULT 'pending' "
    "CHECK(cleanup IN ('pending','succeeded','notRequired','failed')),"
    "CHECK((lease_id IS NULL AND generation IS NULL AND cleanup='pending') OR "
    "(lease_id IS NOT NULL AND length(lease_id) BETWEEN 1 AND 256 "
    "AND typeof(generation)='integer' AND generation BETWEEN 0 AND 9007199254740991)))"
)


def initialize_run_leases(connection):
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    objects = connection.execute(
        "SELECT type,sql FROM main.sqlite_master WHERE name='run_input_lease' COLLATE NOCASE "
        "OR (type='trigger' AND tbl_name='run_input_lease' COLLATE NOCASE) LIMIT 2"
    ).fetchall()
    if version < 7:
        if objects:
            raise DeskWeaveError("STORAGE_CORRUPT", "旧版工作空间中已有同名的输入租约对象。")
        connection.execute(_LEASE_TABLE_SQL)
        return

    # SQLite stores the original format 7 definition without IF NOT EXISTS.
    # The DDL includes CHECK constraints not exposed by table_info.
    if len(objects) != 1 or tuple(objects[0]) != ("table", _LEASE_TABLE_SQL):
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间的输入租约表缺失或结构不符。")
    indexes = connection.execute("PRAGMA main.index_list(run_input_lease)")
    if [row[3] for row in indexes if row[2]] != ["pk"]:
        raise DeskWeaveError("STORAGE_CORRUPT", "工作空间的输入租约唯一约束不符。")


@dataclass(frozen=True, slots=True)
class LeaseRecord:
    run_id: str
    epoch: str
    lease_id: str | None
    generation: int | None
    cleanup: str

    @property
    def grant(self):
        return (self.lease_id, self.generation) if self.lease_id is not None else None


def unresolved():
    return DeskWeaveError(
        "EFFECT_UNCERTAIN",
        "先前输入租约的释放结果尚未核实，无法开始新的桌面输入。",
        retry="afterQuery",
    )


def finish_run_lease(connection, run_id, state, cleanup):
    """Run history and removal of its settled association commit together."""
    if state not in TERMINAL:
        return
    if cleanup in {"succeeded", "notRequired"}:
        # A cancelled request proven not to have reached the Agent may still
        # have an intent while its caller is leaving the send queue.
        connection.execute("DELETE FROM run_input_lease WHERE run_id=?", (run_id,))
    else:
        if cleanup == "failed":
            connection.execute(
                "UPDATE run_input_lease SET cleanup='failed' WHERE run_id=? "
                "AND lease_id IS NOT NULL AND cleanup='pending'",
                (run_id,),
            )
        # A reconnect may have verified the grant after the terminal outcome
        # was decided. Keep unresolved grants, never rewrite prior run history.
        connection.execute(
            "DELETE FROM run_input_lease WHERE run_id=? AND cleanup IN ('succeeded','notRequired')",
            (run_id,),
        )


class InputStore:
    """Only workspace-owned runs can create records. No Agent calls inside a transaction."""

    def __init__(self, workspace):
        self.workspace = workspace

    def require_independent(self):
        # RLock permits same-thread reentry. Never expose a grant whose
        # apparent commit would only release an outer caller's savepoint.
        if not self.workspace._mutex.acquire(blocking=False):
            return
        try:
            db = self.workspace._connection
            if db is not None and (db.in_transaction or self.workspace._progress is not None):
                raise DeskWeaveError(
                    "RESOURCE_DENIED", "不能在工作空间事务内申请租约或处理输入段。"
                )
        finally:
            self.workspace._mutex.release()

    @contextmanager
    def _transaction(self, budget=None, *, recover=None):
        if budget is not None:
            budget.acquire(self.workspace._mutex)
        elif not self.workspace._mutex.acquire(timeout=2):
            raise DeskWeaveError(
                "STORAGE_ERROR", "工作空间正在写入，尚未保存输入状态。", retry="afterQuery"
            )
        try:
            self.require_independent()
            db = None
            try:
                with self.workspace.transaction(
                    deadline=budget.deadline if budget is not None else None,
                    authorize=budget.check_time if budget is not None else None,
                ) as db:
                    yield db
            except BaseException:
                # An error reported after COMMIT does not prove rollback.
                # Inspect the authoritative value while the writer is still exclusive.
                if recover is not None and db is not None and not db.in_transaction:
                    recover(db)
                raise
        except sqlite3.Error as error:
            raise DeskWeaveError(
                "STORAGE_ERROR", "无法核对工作空间的输入记录。", retry="afterQuery"
            ) from error
        finally:
            self.workspace._mutex.release()


class RunLeaseStore(InputStore):
    def pending(self, budget, *, external_id=None):
        with self._transaction(budget) as db:
            if (
                type(external_id) is str
                and db.execute("SELECT 1 FROM run WHERE id=?", (external_id,)).fetchone()
                is not None
            ):
                raise DeskWeaveError("RESOURCE_DENIED", "运行已结束或不再由此 Engine 调度。")
            return [
                LeaseRecord(*row)
                for row in db.execute(
                    "SELECT run_id,agent_epoch,lease_id,generation,cleanup FROM run_input_lease "
                    "WHERE cleanup IN ('pending','failed') ORDER BY run_id"
                )
            ]

    def reserve(self, run_id, epoch, budget):
        with self._transaction(budget) as db:
            current = db.execute("SELECT state FROM run WHERE id=?", (run_id,)).fetchone()
            if current is None or current[0] in TERMINAL or current[0] == "stopping":
                raise DeskWeaveError("RESOURCE_DENIED", "运行不再接受输入租约。")
            row = db.execute(
                "SELECT run_id,agent_epoch,lease_id,generation,cleanup FROM run_input_lease "
                "WHERE run_id=?",
                (run_id,),
            ).fetchone()
            prior = LeaseRecord(*row) if row else None
            if prior is not None and prior.cleanup not in {"succeeded", "notRequired"}:
                raise unresolved()
            db.execute(
                "INSERT INTO run_input_lease(run_id,agent_epoch) VALUES(?,?) "
                "ON CONFLICT(run_id) DO UPDATE SET agent_epoch=excluded.agent_epoch,"
                "lease_id=NULL,generation=NULL,cleanup='pending'",
                (run_id, epoch),
            )
            return prior

    def refused(self, run_id, epoch, prior):
        """Restore the last confirmed outcome only for an ungranted application."""
        with self._transaction() as db:
            removed = db.execute(
                "DELETE FROM run_input_lease WHERE run_id=? AND agent_epoch=? AND lease_id IS NULL",
                (run_id, epoch),
            )
            if removed.rowcount and prior is not None:
                db.execute(
                    "INSERT INTO run_input_lease(run_id,agent_epoch,lease_id,generation,cleanup) "
                    "VALUES(?,?,?,?,?)",
                    (run_id, prior.epoch, prior.lease_id, prior.generation, prior.cleanup),
                )

    def granted(self, run_id, epoch, lease, budget):
        with self._transaction(budget) as db:
            changed = db.execute(
                "UPDATE run_input_lease SET lease_id=?,generation=? WHERE run_id=? "
                "AND agent_epoch=? AND lease_id IS NULL AND cleanup='pending'",
                (*lease, run_id, epoch),
            )
            if not changed.rowcount:
                previous = db.execute(
                    "SELECT 1 FROM run_input_lease WHERE run_id=? "
                    "AND agent_epoch=? AND lease_id=? AND generation=?",
                    (run_id, epoch, *lease),
                ).fetchone()
                if previous is None:
                    raise unresolved()

    def confirm(self, run_id, epoch, lease, cleanup, budget=None):
        with self._transaction(budget) as db:
            # Only the original binding may be updated, even after a late
            # status reply for an earlier lease of the same run.
            args = (run_id, epoch, *lease)
            if cleanup in {"succeeded", "notRequired"}:
                state = db.execute("SELECT state FROM run WHERE id=?", (run_id,)).fetchone()
                if state is not None and state[0] in TERMINAL:
                    db.execute(
                        "DELETE FROM run_input_lease WHERE run_id=? AND agent_epoch=? "
                        "AND lease_id=? AND generation=?",
                        args,
                    )
                    return
            db.execute(
                "UPDATE run_input_lease SET cleanup=? WHERE run_id=? AND agent_epoch=? "
                "AND lease_id=? AND generation=? AND cleanup IN ('pending','failed')",
                (cleanup, *args),
            )
