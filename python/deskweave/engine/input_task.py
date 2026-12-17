"""One temporary run on a single Agent lease. No input survives the job."""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass

from deskweave.adapters.input_records import failure
from deskweave.adapters.operation_records import TERMINAL
from deskweave.domain.execution_control import (
    compute_segment_payload_hash,
    validate_lease_acquire_result,
)
from deskweave.engine.input_recovery import (
    checked_receipt,
    conclusion,
    durable,
    query_receipt,
    released,
)
from deskweave.engine.run_effects import _check_params
from deskweave.engine.run_text import _WINDOW_TICK, _wire_milliseconds
from deskweave.errors import DeskWeaveError
from deskweave.transport.native._common import Budget, Cancellation

_ERRORS = (DeskWeaveError, OSError, ExceptionGroup, sqlite3.Error)
_RENEW_INTERVAL = 0.2


def _error(code):
    value = failure(code)
    return DeskWeaveError(value["code"], value["message"], retry=value["retry"])


@dataclass(slots=True)
class _Write:
    before_submit: object
    submitted: bool = False
    refusal: str | None = None
    not_admitted: bool = False


@dataclass(frozen=True, slots=True)
class Outcome:
    """Only identifiers and the verified result are needed for a delayed local commit."""

    lease: tuple | None
    receipt: dict | None
    cleanup: str
    unknown: bool
    cancelled: bool
    code: str
    admission: object = None

    def save(self, store, identity):
        with store.write() as tx:
            # An unreadable first COMMIT can also be a rollback. No Agent
            # call was attempted and there is no local row to settle then.
            if self.admission is not None and self.admission.absent(tx.db):
                return None
            row = store.read(tx.db, identity)
            if row["state"] in TERMINAL or row["state"] == "uncertain":
                return row
            if self.cancelled and row["state"] in ("queued", "running"):
                row = tx.move(row, "cancelling")
            state = conclusion(
                self.receipt,
                self.cleanup,
                unknown=self.unknown,
                cancelling=row["state"] == "cancelling",
            )
            error = self.code if state == "failed" else None
            if error == "EFFECT_UNCERTAIN":
                # A verified refusal is conclusive for this request, even when
                # the Agent could not confirm cleanup of a previous grant.
                error = "RESOURCE_DENIED"
            fields = {}
            if self.lease and row["effect_stage"] == "acquiring":
                fields.update(stage="leased", lease_id=self.lease[0], generation=self.lease[1])
            if self.receipt is not None:
                fields.update(stage="settled", receipt=self.receipt)
            elif row["effect_stage"] == "dispatching" and not self.unknown:
                fields.update(not_sent=True)
            return tx.move(
                row,
                state,
                cleanup=self.cleanup,
                error=error,
                **fields,
            )


class InputTask:
    def __init__(self, jobs, session, targets, reference, target, prepared):
        self.jobs = jobs
        self.engine = jobs.engine
        self.session = session
        self.targets = targets
        self.reference = reference
        self.target = target
        self.prepared = prepared
        self.agent = self.engine._desktop_agent
        if self.agent is None or not self.agent.running:
            raise _error("SESSION_UNAVAILABLE")
        self.epoch, self.connection = self.agent.epoch, self.agent.session
        self.identity = self.run = self.segment = None
        self.deadline = None
        self.ticket = None
        self.lease = None
        self.expires = None
        self.payload_hash = None
        self.receipt = None
        self.acquire_write = _Write(self.check_write)
        self.segment_write = _Write(self.check_write)
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.fence = threading.RLock()
        self._stop_renewing = threading.Event()
        self._lost = threading.Event()
        self._failure = None
        self._stop = Cancellation(self.cancel, self._lost)

    def _check(self):
        if self._failure is not None:
            raise self._failure
        if self.cancel.is_set() or self.engine._desktop_stopping.is_set():
            raise _error("CANCELLED")
        if self.session._is_revoked():
            raise _error("ACCESS_DENIED")
        if self.ticket is not None:
            self.jobs.monitor.check(self.ticket)
        if self.expires is not None and self.expires <= time.monotonic():
            raise _error("LEASE_EXPIRED")
        left = self.deadline - self.engine.monotonic()
        if left <= 0:
            raise _error("DEADLINE_EXCEEDED")
        return left

    def remaining(self, current=None):
        self._check()
        # Check authorization after the process probe, then sample the pinned
        # selection and both clocks after that final callback returns.
        left = self.targets.remaining(after_probe=current or self.session.revalidate)
        if left <= 0:
            raise _error("TARGET_LOST")
        return min(left, self._check())

    def _current(self):
        return (
            self.engine._desktop_agent is self.agent
            and self.agent.running
            and self.agent.epoch == self.epoch
            and self.agent.session == self.connection
            and self.agent.workspace_id == self.engine.workspace.id
        )

    def check_write(self, deadline_ms, current=None):
        # Do not call out under the cancellation fence. If a cancellation
        # transaction intervenes, take a fresh sample after it finishes.
        while True:
            left = self.remaining(current)
            if self.fence.acquire(blocking=False):
                try:
                    if deadline_ms / 1000 > min(left, self._check()):
                        raise _error("DEADLINE_EXCEEDED")
                    return
                finally:
                    self.fence.release()
            with self.fence:
                pass

    def _send(self, method, params, attempt):
        # There is no retry of a single input. Reserve up to one renewal
        # interval for the signed write, authorization checks and response.
        left = _wire_milliseconds(self.remaining(), max(_WINDOW_TICK, _RENEW_INTERVAL))
        if left < 1:
            raise _error("DEADLINE_EXCEEDED")
        if method == "segment.submit":
            budget = Budget(left / 1000, self._stop)
            _check_params(method, params, budget)
        else:
            # Stop a cancelled acquire before its first byte. Once submitted,
            # receive a racing grant within the same deadline so we can release
            # the exact lease. No segment can follow a cancelled admission.
            budget = Budget(left / 1000, checkpoint=self._check)
        return self.agent._run_input(method, params, budget, attempt)

    def _record(self, stage, *, current=None, **fields):
        with (
            self.engine.workspace.budget(self.deadline, self.engine.monotonic),
            self.jobs.store.write(before_commit=lambda: self.remaining(current)) as tx,
        ):
            row = self.jobs.store.read(tx.db, self.identity)
            if row["state"] == "cancelling":
                raise _error("CANCELLED")
            self.jobs.store.snapshot(row)
            tx.move(row, "running", stage=stage, **fields)

    def bind(self, current):
        current()
        if self.targets("main", self.reference, "window") != self.target:
            raise _error("TARGET_LOST")
        self.ticket = self.jobs.monitor.capture(timeout=self.remaining())
        if not self.ticket.connection.matches(self.agent, self.engine.workspace.id):
            raise _error("SESSION_UNAVAILABLE")
        current()

    def acquire(self, current):
        self._record("acquiring", current=current)
        self.acquire_write = _Write(lambda ms: self.check_write(ms, current))
        current()
        started = time.monotonic()
        result = self._send(
            "lease.acquire",
            {"runId": self.run, "targets": [self.target], "waitMs": 0, "interruptPolicy": "pause"},
            self.acquire_write,
        )
        validate_lease_acquire_result(result)
        if result["runId"] != self.run or result["agentEpoch"] != self.epoch:
            raise _error("EFFECT_UNCERTAIN")
        self.lease = result["leaseId"], result["generation"]
        self.expires = started + result["expiresInMs"] / 1000
        current()
        self.remaining()
        self._record("leased", current=current, lease_id=self.lease[0], generation=self.lease[1])

    def _renew(self):
        with self.jobs.serving():
            try:
                while not self._stop_renewing.wait(_RENEW_INTERVAL) and not self.cancel.is_set():
                    timeout = min(1.0, self.remaining())
                    started = time.monotonic()
                    if self.expires <= started:
                        raise _error("LEASE_EXPIRED")
                    grant = self.agent.lease_renew(
                        *self.lease, timeout=timeout, cancel=self._stop_renewing
                    )
                    validate_lease_acquire_result(grant)
                    if (
                        (grant["leaseId"], grant["generation"]) != self.lease
                        or grant["runId"] != self.run
                        or grant["agentEpoch"] != self.epoch
                    ):
                        raise _error("LEASE_EXPIRED")
                    self.expires = started + grant["expiresInMs"] / 1000
            except Exception as error:
                if not self._stop_renewing.is_set():
                    self._failure = (
                        error
                        if isinstance(error, DeskWeaveError)
                        else _error("SESSION_UNAVAILABLE")
                    )
                    self._lost.set()

    def _upload(self):
        asset = self.prepared.asset
        # The original immutable bytes were validated before admission. Never
        # parse them again under the workspace lock while holding a lease.
        data = self.prepared.trajectory
        if data is None or len(data) != asset["length"]:
            raise _error("STORAGE_CORRUPT")
        reply = self.agent.upload_trajectory(
            data, timeout=self.remaining(), cancel=self._stop, checkpoint=self.remaining
        )
        if reply["length"] != len(data) or reply["sha256"] != asset["sha256"]:
            raise _error("DEPENDENCY_MISMATCH")
        return {"resourceId": reply["resourceId"], "sha256": reply["sha256"]}

    def _dispatch(self):
        reference = self._upload() if self.prepared.asset is not None else None
        operation = self.prepared.operation
        self.payload_hash = compute_segment_payload_hash(
            self.target, operation, reference, checkpoint=self._check
        )
        params = {
            "leaseId": self.lease[0],
            "generation": self.lease[1],
            "segmentId": self.segment,
            "targetToken": self.target,
            "operation": operation,
            "payloadHash": self.payload_hash,
        }
        if reference is not None:
            params["trajectoryRef"] = reference
        self._record("dispatching", payload_hash=self.payload_hash)
        result = self._send("segment.submit", params, self.segment_write)
        result = checked_receipt(result, self.segment, self.epoch)
        while result["state"] in ("running", "accepted"):
            self._stop.wait(min(self.remaining(), 0.05))
            result = query_receipt(
                self.agent,
                self.epoch,
                self.lease,
                self.segment,
                self.payload_hash,
                timeout=self.remaining(),
                cancel=self._stop,
            )
        self.receipt = durable(result)
        if self.receipt is not None:
            self._record("settled", receipt=self.receipt)
        if result["state"] not in ("sent", "rejected"):
            raise _error("EFFECT_UNCERTAIN")

    def run_input(self):
        error = None
        with self.jobs.serving():
            try:
                thread = threading.Thread(
                    target=self._renew, name="deskweave-input-renew", daemon=True
                )
                thread.start()
                try:
                    self._dispatch()
                finally:
                    self._stop_renewing.set()
                    thread.join()
            except Exception as caught:
                error = self._failure or caught
            finally:
                try:
                    self.finish(error)
                finally:
                    self.jobs.forget(self)

    def _release(self):
        if self.lease is None:
            if self.acquire_write.submitted and self.acquire_write.refusal is None:
                return "pending"
            return "notRequired"
        if not self._current():
            return "pending"
        reason = "finished" if self.receipt and self.receipt["state"] == "sent" else "cancelled"
        try:
            self.agent.lease_release(*self.lease, reason=reason, timeout=2)
        except _ERRORS:
            # A dropped release reply is not evidence that inputs are still held.
            pass
        if self._current():
            try:
                value = self.agent.lease_status(self.lease[0], timeout=2)
                if self._current():
                    return released(value, self.epoch, *self.lease)
            except _ERRORS:
                pass
        return "pending"

    def finish(self, error, *, admission=None):
        # Never reuse the cancelled request's transport budget for cleanup.
        cleanup = self._release()
        unknown = self.segment_write.submitted and not self.segment_write.not_admitted
        if self.receipt is None and unknown and self._current():
            try:
                result = query_receipt(
                    self.agent, self.epoch, self.lease, self.segment, self.payload_hash, timeout=2
                )
                if self._current():
                    self.receipt = durable(result)
            except _ERRORS:
                pass
        code = error.code if isinstance(error, DeskWeaveError) else "INPUT_FAILED"
        if isinstance(error, sqlite3.Error):
            code = "STORAGE_UNAVAILABLE"
        outcome = Outcome(
            self.lease,
            self.receipt,
            cleanup,
            unknown,
            self.cancel.is_set() or code == "CANCELLED",
            code,
            admission,
        )
        return self.jobs.finalize(self.identity, outcome)
