"""Short-lived resume plans. Only an embedded host can register a confirmation."""

from __future__ import annotations

import secrets
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime

from deskweave.adapters import run_pauses
from deskweave.domain.execution_control import validate_resume_plan
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps


def _utc(at):
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _expired():
    return DeskWeaveError("RESUME_PLAN_EXPIRED", "继续计划已过期，请重新准备。")


def _denied():
    return DeskWeaveError("RESOURCE_DENIED", "此连接没有有效的原运行继续计划。")


def _local(run_id):
    return DeskWeaveError(
        "LOCAL_CONFIRMATION_REQUIRED",
        "请在本地工作台核对并确认继续此运行。",
        details={"runId": run_id, "method": "run.resume.prepare"},
    )


@dataclass(frozen=True, slots=True)
class ResumeRequest:
    owner: str
    plan_id: str
    grant: str | None


@dataclass(frozen=True, slots=True)
class Checkpoint:
    run_id: str
    version: int
    snapshot: dict
    restore_pointer: bool
    deadline: float
    reason: str | None = None

    @property
    def needs_confirmation(self):
        return bool(self.snapshot["heldInputs"] or self.restore_pointer)


@dataclass(slots=True, eq=False)
class _Plan:
    value: dict
    checkpoint: Checkpoint
    owner: str
    expires: float
    deadline: float
    confirming: bool = False
    grant: str | None = None


class ResumePlans:
    def __init__(self, workspace, controls, clock):
        self.workspace = workspace
        self.controls = controls
        self.clock = clock
        self._guard = threading.Lock()
        self._pending = {}

    def _remaining(self, item):
        return min(item.expires - self.clock(), item.deadline - time.monotonic())

    def _make(self, point, owner, *, local, lease_deadline):
        pause = point.snapshot
        # A direct resume never changes focus. An explicit plan can ask the host
        # to reactivate the one target recorded at the input boundary.
        target = pause["inputTargetToken"] if local else None
        if point.needs_confirmation and target is None:
            raise _local(point.run_id)
        now = self.clock()
        mono = time.monotonic()
        deadline = min(mono + 60, lease_deadline, point.deadline)
        remaining_pause = datetime.fromisoformat(pause["expiresAt"].replace("z", "Z")).timestamp()
        expires = min(now + (deadline - mono), remaining_pause)
        if expires - now < 0.001:
            raise _expired()
        payload = {
            "runId": point.run_id,
            "controlVersion": point.version,
            "pauseId": pause["pauseId"],
            "agentEpoch": pause["agentEpoch"],
            "generation": pause["generation"],
            "heldInputs": deepcopy(pause["heldInputs"]),
            "pointerToRestore": deepcopy(pause["pointer"]) if point.restore_pointer else None,
            "restoreTargetToken": target,
            "expiresAt": _utc(expires),
        }
        value = {
            **payload,
            "planId": secrets.token_hex(16),
            "requiresConfirmation": target is not None,
            "planHash": digest({**payload, "checkpointHash": pause["checkpointHash"]}),
        }
        validate_resume_plan(
            value,
            {
                "runId": point.run_id,
                "controlVersion": point.version,
                "pauseSnapshot": pause,
                "preparedAt": _utc(now),
                "now": _utc(now),
                "currentAgentEpoch": pause["agentEpoch"],
                "currentGeneration": pause["generation"],
                "currentTargets": pause["targets"],
                "planState": "prepared",
            },
        )
        return _Plan(value, point, owner, expires, deadline)

    def _ensure(self, item, *, resuming=False):
        if self._remaining(item) <= 0:
            raise _expired()
        self.controls.check_pause(item.checkpoint, resuming=resuming)

    def _sweep(self, db):
        # Keep the live entries until this transaction actually commits. A
        # rejected discard must not erase the only monotonic expiry witness.
        with self._guard:
            expired = {k: v for k, v in self._pending.items() if self._remaining(v) <= 0}
        db.execute(
            "UPDATE resume_plan SET state='expired' WHERE state='prepared' AND expires_at<=?",
            (self.clock(),),
        )
        for key, old in expired.items():
            run_pauses.invalidate(db, key, old.owner, expired=True)
        return expired

    def _purge(self, expired):
        with self._guard:
            for key, old in expired.items():
                if self._pending.get(key) is old:
                    del self._pending[key]

    def recover(self, db, owner, run_id, receipt, *, status=False):
        key = receipt["planId"]
        state, _ = run_pauses.plan_state(db, run_id, key, owner)
        if "discarded" in receipt:
            return receipt
        with self._guard:
            item = self._pending.get(key)
        if state == "prepared" and item is not None and item.owner == owner:
            if self._remaining(item) > 0:
                self._ensure(item)
                return deepcopy(item.value)
            state = "expired"
        if status:
            return {"planId": key, "state": state}
        if state == "expired":
            raise _expired()
        if state == "consumed":
            raise DeskWeaveError("RESUME_PLAN_CONSUMED", "继续计划已使用。")
        raise _denied()

    def propose(self, owner, point, budget, check):
        lease_deadline = self.controls.verify_pause(point, budget, check)
        return self._make(point, owner, local=True, lease_deadline=lease_deadline)

    def prepare(self, item, receipt, budget, check, render):
        def authorize():
            budget.check()
            check()
            self._ensure(item)

        point = item.checkpoint
        key = item.value["planId"]
        with self.workspace.transaction(
            deadline=budget.deadline,
            authorize=authorize,
            acquire=budget.acquire,
            confirm_commit=lambda db: receipt.matches(db, {"planId": key}),
        ) as db:
            replay = receipt.replay(db, self.workspace.check_deadline)
            if replay is not None:
                return render(self.recover(db, item.owner, point.run_id, replay))
            # Validate the exact envelope and negotiated size before consuming a slot.
            response = render(deepcopy(item.value))
            expired = self._sweep(db)
            with self._guard:
                live = [v for k, v in self._pending.items() if k not in expired]
                if len(live) >= 128 or sum(v.owner == item.owner for v in live) >= 8:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "继续计划数量已满，请关闭已有计划。")
            run_pauses.prepare(
                db, item.value, point.snapshot["checkpointHash"], item.owner, item.expires
            )
            receipt.write(db, {"planId": key})
        self._purge(expired)
        with self._guard:
            self._pending[key] = item
        # A reply timeout after commit still permits recovery by the same session.
        authorize()
        return response

    def _forget(self, key):
        with self._guard:
            self._pending.pop(key, None)

    def end_pause(self, run_id, *, keep=None):
        with self._guard:
            self._pending = {
                k: v
                for k, v in self._pending.items()
                if v.checkpoint.run_id != run_id or v.checkpoint is keep
            }

    def release(self, session_id):
        owner = digest(session_id)
        with self._guard:
            items = [(k, v) for k, v in self._pending.items() if v.owner == owner]
            for key, _ in items:
                del self._pending[key]
        if items and not self.workspace.closed:
            with self.workspace.transaction() as db:
                for key, item in items:
                    run_pauses.invalidate(db, key, owner, expired=self._remaining(item) <= 0)

    def discard(self, owner, params, receipt):
        run_id, key = params["runId"], params["planId"]
        result = None
        with self.workspace.transaction(
            confirm_commit=lambda conn: receipt.matches(conn, result)
        ) as db:
            replay = receipt.replay(db, self.workspace.check_deadline)
            if replay is not None:
                return self.recover(db, owner, run_id, replay)
            expired = self._sweep(db)
            state, version = run_pauses.plan_state(db, run_id, key, owner)
            if version != params["expectedControlVersion"]:
                raise DeskWeaveError("REVISION_CONFLICT", "继续计划的控制版本不符。")
            discarded = state == "prepared" and run_pauses.invalidate(db, key, owner)
            result = {
                "runId": run_id,
                "planId": key,
                "discarded": discarded,
                "state": "cancelled" if discarded else state,
            }
            receipt.write(db, result)
        self._purge(expired)
        self._forget(key)
        return result

    def check_request(self, run_id, selection):
        if selection is None:
            return
        with self.workspace.transaction() as db:
            expired = self._sweep(db)
            state, _ = run_pauses.plan_state(db, run_id, selection.plan_id, selection.owner)
        self._purge(expired)
        if state == "consumed":
            raise DeskWeaveError("RESUME_PLAN_CONSUMED", "继续计划已使用。")
        if state == "expired":
            raise _expired()
        if state != "prepared":
            raise _denied()

    def confirm(self, session, reviewed, confirm, authorize, *, timeout, cancel):
        from deskweave.process.control import remaining
        from deskweave.transport.native._common import Budget, Cancellation

        # The business protocol has no operation to register an affirmative answer.
        budget = Budget(timeout, Cancellation(cancel, self.controls.closed))
        if type(reviewed) is not dict or type(reviewed.get("planId")) is not str:
            raise _denied()
        key = reviewed["planId"]
        authorize()
        with self._guard:
            item = self._pending.get(key)
            if (
                item is None
                or item.owner != digest(session.id)
                or item.confirming
                or item.grant is not None
                or not item.value["requiresConfirmation"]
            ):
                raise _denied()
            item.confirming = True

        def check():
            budget.check()
            authorize()
            self._ensure(item)
            with self._guard:
                if self._pending.get(key) is not item:
                    raise _denied()

        try:
            check()
            if dumps(reviewed, checkpoint=budget.check) != dumps(item.value):
                raise _denied()
            point = item.checkpoint
            self.controls.verify_pause(point, budget, check)
            visible = deepcopy(item.value)
            if confirm(visible) is not True or dumps(visible) != dumps(item.value):
                raise _denied()
            check()
            self.controls.verify_pause(point, budget, check)
            agent = self.controls.check_pause(point)
            pause = point.snapshot
            ttl_ms = int(self._remaining(item) * 1000)
            if ttl_ms < 1:
                raise _expired()
            with self.controls.agent_call(budget, check):
                grant = agent.register_resume_confirmation(
                    lease_id=pause["leaseId"],
                    pause_id=pause["pauseId"],
                    generation=pause["generation"],
                    checkpoint_hash=pause["checkpointHash"],
                    resume_plan_hash=item.value["planHash"],
                    restore_target_token=item.value["restoreTargetToken"],
                    pointer_to_restore=deepcopy(item.value["pointerToRestore"]),
                    ttl_ms=ttl_ms,
                    timeout=remaining(budget),
                    cancel=budget.cancel,
                )
            check()
            with self._guard:
                if self._pending.get(key) is not item or not grant:
                    raise _denied()
                item.grant = grant
            return grant
        finally:
            with self._guard:
                item.confirming = False

    def claim(self, point, selection, receipt, lease_deadline, budget, check):
        if selection is None:
            # A direct continuation has no externally redeemable token.
            item = self._make(
                point, digest(secrets.token_hex(16)), local=False, lease_deadline=lease_deadline
            )
        else:
            with self._guard:
                item = self._pending.get(selection.plan_id)
                if (
                    item is None
                    or item.owner != selection.owner
                    or item.checkpoint is not point
                    or item.confirming
                ):
                    raise _denied()
                if item.value["requiresConfirmation"]:
                    if (
                        not item.grant
                        or not selection.grant
                        or not secrets.compare_digest(item.grant.encode(), selection.grant.encode())
                    ):
                        raise _local(point.run_id)
                elif selection.grant is not None:
                    raise _denied()
        value = item.value
        attempt = secrets.token_hex(16)
        request = receipt.request_id if receipt is not None else attempt

        def authorize():
            check()
            budget.check_time()
            self._ensure(item, resuming=True)

        with self.workspace.transaction(
            deadline=budget.deadline,
            authorize=authorize,
            acquire=budget.acquire,
            confirm_commit=receipt.confirm_reservation if receipt is not None else None,
        ) as db:
            if selection is None:
                run_pauses.prepare(
                    db, value, point.snapshot["checkpointHash"], item.owner, item.expires
                )
            if receipt is not None:
                receipt.reserve(db, attempt)
            run_pauses.consume(
                db,
                value,
                point.snapshot["checkpointHash"],
                item.owner,
                request,
                attempt,
                self.clock(),
            )
        self._forget(value["planId"])
        args = {
            "pauseId": value["pauseId"],
            "resumePlanHash": value["planHash"],
            "resumeAttemptId": attempt,
        }
        if item.grant is not None:
            args["confirmationGrant"] = item.grant
        return args, authorize
