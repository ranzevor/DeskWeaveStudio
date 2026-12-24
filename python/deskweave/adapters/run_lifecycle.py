from __future__ import annotations

from deskweave.adapters.execution import ExecutionStore, run_commit_matches
from deskweave.adapters.run_effects import end_effects
from deskweave.adapters.run_leases import finish_run_lease
from deskweave.adapters.run_pauses import record_transition
from deskweave.adapters.run_views import record_frame, record_run
from deskweave.adapters.workspace import utc_time
from deskweave.domain.execution import TERMINAL
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps

UNFINISHED = "('queued','preparing','running','pausing','paused','stopping')"


class RunLifecycleStore:
    def __init__(self, workspace):
        self.workspace = workspace
        self.pause_expiry = None

    def read(self, run_id, *, describe_missing_metrics=False):
        join = "LEFT JOIN" if describe_missing_metrics else "JOIN"
        match = "m.run_id AS metrics_run_id," if describe_missing_metrics else ""
        with self.workspace.transaction() as connection:
            row = connection.execute(
                f"SELECT r.*,m.frame_count,{match}"
                "(SELECT count(*) FROM effect_intent e WHERE e.run_id=r.id) AS effect_count "
                f"FROM run r {join} run_metrics m ON m.run_id=r.id "
                "WHERE r.id=?",
                (run_id,),
            ).fetchone()
        if row is None:
            raise DeskWeaveError("RESOURCE_NOT_FOUND", "运行不存在。")
        result = dict(row)
        if describe_missing_metrics and result.pop("metrics_run_id") is None:
            raise DeskWeaveError("STORAGE_CORRUPT", "运行持久记录的调用帧计数记录缺失。")
        return result

    @staticmethod
    def response(row):
        return {
            "accepted": True,
            "runId": row["id"],
            "state": row["state"],
            "controlVersion": row["control_version"],
        }

    def transition(
        self,
        run_id,
        state,
        expected,
        *,
        access=None,
        receipt=None,
        system=False,
        error=None,
        cleanup=None,
        on_commit=None,
        pause=None,
        checkpoint=lambda: None,
    ):
        if type(expected) is not int or not 0 <= expected <= 9007199254740991:
            raise DeskWeaveError("INVALID_ARGUMENT", "运行控制版本无效。")

        def authorize():
            if not system:
                access.require("run.control")
            if receipt is not None:
                receipt.check()
            checkpoint()

        def confirm(db):
            if result["controlVersion"] == expected and receipt is None:
                return False
            return run_commit_matches(db, result, data_version, last_seq, cleanup, receipt)

        # A late control deadline must not undo the in-memory publication of an
        # already committed receipt or leave the cleanup target unregistered.
        with self.workspace.transaction(authorize=authorize, confirm_commit=confirm) as connection:
            if not system:
                ExecutionStore(self.workspace).check_access(run_id, access, "run.control")
            result, data_version, last_seq = self._transition(
                connection, run_id, state, expected, receipt, error, cleanup, pause
            )
        if on_commit is not None:
            on_commit(dict(result))
        return result

    def _transition(self, connection, run_id, state, expected, receipt, error, cleanup, pause):
        row = self.read(run_id)
        if row["control_version"] != expected:
            raise DeskWeaveError("REVISION_CONFLICT", "运行控制版本已变化。")
        if (
            pause is None
            and row["state"] == state
            and (cleanup is None or row["cleanup"] == cleanup)
        ):
            result = self.response(row)
            if receipt is not None:
                receipt.write(connection, result)
            return result, row["data_version"], row["last_seq"]
        if row["state"] in TERMINAL:
            raise DeskWeaveError("REVISION_CONFLICT", "运行已经结束。")
        version, data_version = expected + 1, row["data_version"]
        if state in TERMINAL:
            first = connection.execute(
                "SELECT 1 FROM frame WHERE run_id=? AND state NOT IN "
                "('succeeded','failed','cancelled') LIMIT 1",
                (run_id,),
            ).fetchone()
            unsettled = end_effects(connection, run_id, data_version + 1)
            data_version += first is not None or unsettled
            after = 0
            while True:
                frames = connection.execute(
                    "SELECT sequence,id,node_id FROM frame WHERE run_id=? AND state NOT IN "
                    "('succeeded','failed','cancelled') AND sequence>? "
                    "ORDER BY sequence LIMIT 128",
                    (run_id, after),
                ).fetchall()
                if not frames:
                    break
                for frame in frames:
                    self.workspace.check_deadline()
                    connection.execute(
                        "UPDATE frame SET state='cancelled' WHERE id=?", (frame["id"],)
                    )
                    record_frame(
                        connection,
                        run_id,
                        frame["id"],
                        data_version,
                        "cancelled",
                        frame["node_id"],
                    )
                    connection.execute(
                        "UPDATE execution_frame SET error=? WHERE frame_id=?",
                        (dumps(error).decode(), frame["id"]),
                    )
                after = frames[-1]["sequence"]
            connection.execute(
                "DELETE FROM execution_unhandled WHERE parent_id IN "
                "(SELECT id FROM frame WHERE run_id=?)",
                (run_id,),
            )
            connection.execute(
                "UPDATE execution_run SET version=version+1,background=0,error=? WHERE run_id=?",
                (dumps(error).decode(), run_id),
            )
        created = utc_time()
        last_seq = row["last_seq"] + 1
        payload = self.workspace._put_object(
            {
                "state": state,
                "controlVersion": version,
                "dataVersion": data_version,
            }
        )
        connection.execute(
            "INSERT INTO run_event VALUES(?,?,'run.state.changed',?,?)",
            (run_id, last_seq, payload, created),
        )
        changed = connection.execute(
            "UPDATE run SET state=?,control_version=?,data_version=?,last_seq=?,"
            "updated_at=?,cleanup=COALESCE(?,cleanup) WHERE id=? AND control_version=?",
            (state, version, data_version, last_seq, created, cleanup, run_id, expected),
        )
        if changed.rowcount != 1:
            raise DeskWeaveError("REVISION_CONFLICT", "运行控制版本已变化。")
        record_transition(connection, run_id, state, version, pause, expiry=self.pause_expiry)
        finish_run_lease(connection, run_id, state, cleanup)
        record_run(connection, run_id, state, created)
        result = {
            "accepted": True,
            "runId": run_id,
            "state": state,
            "controlVersion": version,
        }
        if receipt is not None:
            receipt.write(connection, result)
        return result, data_version, last_seq

    def recover(self):
        count, after = 0, 0
        with self.workspace.budget(None), self.workspace.transaction() as connection:
            while True:
                # A plan can be waiting for its final generation check without
                # ever submitting an application. Any possible grant has a row.
                rows = connection.execute(
                    "SELECT r.sequence,r.id,r.control_version, "
                    "CASE WHEN l.run_id IS NULL AND r.state='stopping' AND r.cleanup='pending' "
                    "THEN 'notRequired' ELSE l.cleanup END AS lease_cleanup "
                    "FROM run r LEFT JOIN run_input_lease l ON l.run_id=r.id "
                    f"WHERE r.state IN {UNFINISHED} AND r.sequence>? ORDER BY r.sequence LIMIT 64",
                    (after,),
                ).fetchall()
                if not rows:
                    return count
                for row in rows:
                    self.transition(
                        row["id"],
                        "interrupted",
                        row["control_version"],
                        system=True,
                        cleanup=row["lease_cleanup"],
                        error={"code": "INTERRUPTED", "message": "执行服务已重新启动。"},
                    )
                    count += 1
                after = rows[-1]["sequence"]
