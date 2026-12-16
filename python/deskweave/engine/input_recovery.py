"""Resolve a temporary input run without replaying its action or adopting its lease."""

from __future__ import annotations

from deskweave.adapters.input_records import CLEAN
from deskweave.adapters.operation_records import TERMINAL
from deskweave.domain.execution_control import validate_lease_snapshot, validate_segment_result
from deskweave.errors import DeskWeaveError


def checked_receipt(value, segment, epoch):
    validate_segment_result(value)
    if value["segmentId"] != segment or value["agentEpoch"] != epoch:
        raise DeskWeaveError("AUTHENTICATION_FAILED", "输入回执与原始输入段或 Agent 实例不符。")
    return value


def query_receipt(agent, epoch, lease, segment, payload_hash, **options):
    # An earlier lease can have the same segment id and payload. Never fall
    # back to an unbound query when an Agent cannot verify this grant.
    value = agent.call(
        "segment.status",
        {
            "leaseId": lease[0],
            "generation": lease[1],
            "segmentId": segment,
            "payloadHash": payload_hash,
        },
        validator=validate_segment_result,
        **options,
    )
    return checked_receipt(value, segment, epoch)


def durable(receipt):
    # A live pause id belongs to the Agent and is never resumable by a job.
    if receipt and receipt["state"] not in {"accepted", "running", "paused"}:
        return receipt
    return None


def released(snapshot, epoch, lease, generation):
    validate_lease_snapshot(snapshot)
    if (
        snapshot["agentEpoch"] != epoch
        or snapshot["leaseId"] != lease
        or snapshot["generation"] < generation
    ):
        raise DeskWeaveError("AUTHENTICATION_FAILED", "租约状态与原输入记录不符。")
    if snapshot["state"] == "released" and snapshot["cleanup"] in CLEAN:
        return snapshot["cleanup"]
    return "failed" if snapshot["cleanup"] == "failed" else "pending"


def conclusion(receipt, cleanup, *, unknown, cancelling):
    if cleanup not in CLEAN:
        return "uncertain"
    if receipt is not None:
        if receipt["cleanup"] not in CLEAN:
            return "uncertain"
        if receipt["state"] == "sent":
            return "succeeded"
        if receipt["state"] != "rejected":
            return "uncertain"
    elif unknown:
        return "uncertain"
    return "cancelled" if cancelling else "failed"


class InputRecovery:
    def __init__(self, jobs):
        self.store = jobs.store
        self.monitor = jobs.monitor
        self.workspace = jobs.workspace

    def recover(self):
        for identity in self.store.unfinished():
            with self.store.write() as tx:
                row = self.store.read(tx.db, identity)
                if row["effect_stage"] == "queued":
                    state = "cancelled" if row["state"] == "cancelling" else "failed"
                    tx.move(row, state)
                else:
                    tx.move(row, "uncertain")
        for identity in self.store.uncertain():
            with self.workspace.transaction() as db:
                row = self.store.read(db, identity)
                point = self.store.point(row)
                self.monitor.pending_input_job(identity, point["cleanup"] not in CLEAN)

    def reconcile(self, identities, agent, budget):
        from deskweave.process.control import remaining

        if agent is None:
            return
        epoch, session = agent.epoch, agent.session
        for identity in identities:
            budget.check()
            with self.workspace.transaction(deadline=budget.deadline, acquire=budget.acquire) as db:
                row = self.store.read(db, identity)
                point = self.store.point(row)
            if row["state"] in TERMINAL:
                self.monitor.pending_input_job(identity, False)
                continue
            if row["state"] != "uncertain":
                continue
            # COMMIT can succeed without its acknowledgement. A durable release
            # still clears the local hold after the original Agent has exited.
            if point["cleanup"] in CLEAN:
                self.monitor.pending_input_job(identity, False)
            if point["agentEpoch"] != epoch or point["leaseId"] is None:
                continue
            receipt = point["receipt"]
            lease = point["leaseId"], point["generation"]
            cleanup = point["cleanup"]
            if cleanup not in CLEAN:
                try:
                    self.monitor.check_agent(agent, epoch, session)
                    status = agent.lease_status(
                        lease[0], timeout=remaining(budget), cancel=budget.cancel
                    )
                    cleanup = released(status, epoch, *lease)
                    self.monitor.check_agent(agent, epoch, session)
                except (DeskWeaveError, OSError, ExceptionGroup):
                    budget.check()
                    continue
                if cleanup not in CLEAN:
                    continue
            possible = point["payloadHash"] is not None and not point["notSent"]
            if possible and (not receipt or receipt["state"] not in {"sent", "rejected"}):
                # Settle the known release before waiting for an independent
                # segment query. A timeout or eviction must not re-lock input.
                if point["cleanup"] not in CLEAN:
                    row = self._save(row, "uncertain", receipt, cleanup, budget)
                    if row is None:
                        continue
                self.monitor.pending_input_job(identity, False)
                try:
                    self.monitor.check_agent(agent, epoch, session)
                    result = query_receipt(
                        agent,
                        epoch,
                        lease,
                        row["segment_id"],
                        point["payloadHash"],
                        timeout=remaining(budget),
                        cancel=budget.cancel,
                    )
                    self.monitor.check_agent(agent, epoch, session)
                    receipt = durable(result)
                except (DeskWeaveError, OSError, ExceptionGroup):
                    budget.check()
                    continue
                if receipt is None or receipt == point["receipt"]:
                    continue
            state = conclusion(
                receipt,
                cleanup,
                unknown=possible,
                cancelling=row["cancel_requested_at"] is not None,
            )
            if self._save(row, state, receipt, cleanup, budget) is not None:
                self.monitor.pending_input_job(identity, False)

    def _save(self, row, state, receipt, cleanup, budget):
        with self.store.write(budget=budget) as tx:
            latest = self.store.read(tx.db, row["id"])
            if (
                latest["state_version"] != row["state_version"]
                or latest["checkpoint_hash"] != row["checkpoint_hash"]
            ):
                return None
            return tx.move(
                row,
                state,
                stage="settled" if receipt else None,
                receipt=receipt,
                cleanup=cleanup,
            )
