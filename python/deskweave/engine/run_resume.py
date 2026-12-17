"""Short-lived resume plans. Only an embedded host can register a confirmation."""

from __future__ import annotations

import secrets
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import chain
from weakref import WeakSet

from deskweave.adapters import run_pauses
from deskweave.domain.execution_control import validate_resume_plan
from deskweave.errors import DeskWeaveError
from deskweave.json import digest, dumps


def _utc(at):
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


class _Expired(DeskWeaveError):
    def __init__(self, item=None):
        super().__init__("RESUME_PLAN_EXPIRED", "继续计划已过期，请重新准备。")
        self.binding = None if item is None else (item.value["planId"], item.owner)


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


@dataclass(slots=True, weakref_slot=True, eq=False)
class _Lifetime:
    run_id: str
    deadline: float
    expires: float = float("inf")
    expired: bool = False

    def remaining(self, now, mono):
        # An observed expiry survives wall-clock adjustments and SQL rollbacks.
        remaining = min(self.expires - now, self.deadline - mono)
        if remaining <= 0:
            self.expired = True
        return 0 if self.expired else remaining


@dataclass(slots=True, eq=False)
class _Plan:
    value: dict
    checkpoint: Checkpoint
    owner: str
    lifetime: _Lifetime
    confirming: bool = False
    grant: str | None = None

    @property
    def deadline(self):
        return self.lifetime.deadline

    def remaining(self, now, verified=None):
        if verified is not None:
            self.lifetime.deadline = min(self.deadline, verified.deadline)
        left = self.lifetime.remaining(now, time.monotonic())
        if left <= 0:
            self.grant = None
            raise _Expired(self)
        return left


class ResumePlans:
    def __init__(self, workspace, controls, clock):
        self.workspace = workspace
        self.controls = controls
        self.clock = clock
        self._guard = threading.Lock()
        self._pending = {}
        self._closing = {}
        # Follow verification through the final frame write, including the gaps
        # before publication and after consumption. Never retain a plan here.
        self._lifetimes = WeakSet()

    def watch(self, point):
        lifetime = _Lifetime(point.run_id, point.deadline)
        with self._guard:
            self._lifetimes.add(lifetime)
        return lifetime

    def shorten(self, run_id, deadline):
        with self._guard:
            for lifetime in self._lifetimes:
                if lifetime.run_id == run_id:
                    lifetime.deadline = min(lifetime.deadline, deadline)

    def _remaining(self, item, *, now=None, verified=None):
        now = self.clock() if now is None else now
        with self._guard:
            return item.remaining(now, verified)

    def _make(self, point, owner, *, local, lifetime):
        pause = point.snapshot
        # A direct resume never changes focus. An explicit plan can ask the host
        # to reactivate the one target recorded at the input boundary.
        target = pause["inputTargetToken"] if local else None
        if point.needs_confirmation and target is None:
            raise _local(point.run_id)
        now = self.clock()
        mono = time.monotonic()
        pause_end = datetime.fromisoformat(pause["expiresAt"].replace("z", "Z")).timestamp()
        with self._guard:
            lifetime.deadline = min(lifetime.deadline, mono + 60, mono + (pause_end - now))
            expires = lifetime.expires = min(now + (lifetime.deadline - mono), pause_end)
        if expires - now < 0.001:
            raise _Expired()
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
        return _Plan(value, point, owner, lifetime)

    def _ensure(self, item, *, resuming=False):
        if not resuming:
            self._remaining(item)
        try:
            self.controls.check_pause(item.checkpoint, resuming=resuming)
        except DeskWeaveError as error:
            # The original target clock can expire before the Agent's lease.
            # Preserve TARGET_LOST on a fenced write but retire an existing plan.
            if not resuming and error.code == "TARGET_LOST":
                self._remaining(item)
            raise
        self._remaining(item)

    @contextmanager
    def report_expiry(self, budget=None):
        # Never write from a native guard or inside a transaction that will roll
        # back. Only a locally verified expiry carries an immutable plan binding.
        try:
            yield
        except _Expired as error:
            if error.binding is not None:
                run_pauses.commit_expiry(self.workspace, *error.binding, budget=budget)
            raise

    def expiry_snapshot(self, run_id):
        """Sample live limits inside the transaction that closes this pause."""
        now = self.clock()
        with self._guard:
            mono = time.monotonic()
            pending = ((key, item.lifetime) for key, item in self._pending.items())
            closing = (pair for items in self._closing.values() for pair in items.items())
            expired = [
                key
                for key, lifetime in chain(pending, closing)
                if lifetime.run_id == run_id and lifetime.remaining(now, mono) <= 0
            ]
        return now, expired

    def _sweep(self, db):
        # Keep the live entries until this transaction actually commits. A
        # rejected discard must not erase the only monotonic expiry witness.
        now, mono = self.clock(), time.monotonic()
        with self._guard:
            expired = {
                k: v for k, v in self._pending.items() if v.lifetime.remaining(now, mono) <= 0
            }
        run_pauses.expire(db, now)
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
            try:
                self._ensure(item)
            except _Expired:
                if not status:
                    raise
                run_pauses.invalidate(db, key, owner, expired=True)
                state = "expired"
            else:
                return deepcopy(item.value)
        if status:
            return {"planId": key, "state": state}
        if state == "expired":
            raise _Expired()
        if state == "consumed":
            raise DeskWeaveError("RESUME_PLAN_CONSUMED", "继续计划已使用。")
        raise _denied()

    def propose(self, owner, point, budget, check):
        lifetime = self.controls.verify_pause(point, budget, check)
        return self._make(point, owner, local=True, lifetime=lifetime)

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
            authorize()
            response = render(deepcopy(item.value))
            authorize()
            expired = self._sweep(db)
            with self._guard:
                live = [v for k, v in self._pending.items() if k not in expired]
                if len(live) >= 128 or sum(v.owner == item.owner for v in live) >= 8:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "继续计划数量已满，请关闭已有计划。")
            run_pauses.prepare(
                db, item.value, point.snapshot["checkpointHash"], item.owner, item.lifetime.expires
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
            items = self._closing.get(owner, {})
            for key, item in tuple(self._pending.items()):
                if item.owner == owner:
                    item.grant = None
                    items[key] = item.lifetime
                    del self._pending[key]
            if not items:
                return
            # Keep only identifiers and expiry information until COMMIT succeeds.
            self._closing[owner] = items
        if not self.workspace.closed:
            now = self.clock()
            with self._guard:
                for lifetime in items.values():
                    lifetime.remaining(now, time.monotonic())
            with self.workspace.transaction() as db:
                now, mono = self.clock(), time.monotonic()
                with self._guard:
                    expired = {k for k, v in items.items() if v.remaining(now, mono) <= 0}
                for key in items:
                    run_pauses.invalidate(db, key, owner, expired=key in expired)
        with self._guard:
            self._closing.pop(owner, None)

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
            raise _Expired()
        if state != "prepared":
            raise _denied()

    def confirm(self, session, reviewed, confirm, authorize, *, timeout, cancel):
        from deskweave.transport.native._common import Budget, Cancellation

        # The business protocol has no operation to register an affirmative answer.
        budget = Budget(timeout, Cancellation(cancel, self.controls.closed))
        with self.report_expiry(budget):
            return self._confirm(session, reviewed, confirm, authorize, budget)

    def _confirm(self, session, reviewed, confirm, authorize, budget):
        from deskweave.process.control import remaining

        if type(reviewed) is not dict or type(reviewed.get("planId")) is not str:
            raise _denied()
        key = reviewed["planId"]
        authorize()
        now = self.clock()
        with self._guard:
            item = self._pending.get(key)
            if (
                item is None
                or item.owner != digest(session.id)
                or item.confirming
                or not item.value["requiresConfirmation"]
            ):
                raise _denied()
            item.remaining(now)
            if item.grant is not None:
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
            verified = self.controls.verify_pause(point, budget, check)
            self._remaining(item, verified=verified)
            visible = deepcopy(item.value)
            if confirm(visible) is not True or dumps(visible) != dumps(item.value):
                raise _denied()
            check()
            verified = self.controls.verify_pause(point, budget, check)
            agent = self.controls.check_pause(point)
            pause = point.snapshot
            ttl_ms = int(self._remaining(item, verified=verified) * 1000)
            if ttl_ms < 1:
                with self._guard:
                    item.lifetime.expired = True
                raise _Expired(item)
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
            now = self.clock()
            with self._guard:
                if self._pending.get(key) is not item or not grant:
                    raise _denied()
                item.remaining(now)
                item.grant = grant
            return grant
        finally:
            with self._guard:
                item.confirming = False

    def claim(self, point, selection, receipt, lifetime, budget, check):
        if selection is None:
            # A direct continuation has no externally redeemable token.
            item = self._make(point, digest(secrets.token_hex(16)), local=False, lifetime=lifetime)
        else:
            now = self.clock()
            with self._guard:
                item = self._pending.get(selection.plan_id)
                if (
                    item is None
                    or item.owner != selection.owner
                    or item.checkpoint is not point
                    or item.confirming
                ):
                    raise _denied()
                item.remaining(now, lifetime)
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
                    db, value, point.snapshot["checkpointHash"], item.owner, item.lifetime.expires
                )
            if receipt is not None:
                receipt.reserve(db, attempt)
            now = self.clock()
            self._remaining(item, now=now)
            run_pauses.consume(
                db,
                value,
                point.snapshot["checkpointHash"],
                item.owner,
                request,
                attempt,
                now,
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
