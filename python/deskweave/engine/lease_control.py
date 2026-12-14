"""Synchronize runtime controls with the exact Agent session that owns a run's lease."""

from __future__ import annotations

import math
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass

from deskweave.adapters.run_commands import InterruptedResumeReceipt
from deskweave.domain.execution_control import (
    validate_lease_acquire_result,
    validate_lease_snapshot,
)
from deskweave.errors import DeskWeaveError

from .run_resume import Checkpoint, ResumePlans
from .run_text import _WINDOW_TICK, _wire_milliseconds


def _changed():
    return DeskWeaveError("REVISION_CONFLICT", "原运行、租约或控制版本已变化。")


def _lost():
    return DeskWeaveError("LEASE_EXPIRED", "原租约的暂停检查点已失效。")


def _matches(status, entry):
    return (
        status["agentEpoch"] == entry.connection.epoch
        and (status["leaseId"], status["generation"]) == entry.lease
    )


def _ready(entry):
    return not (
        entry.acquiring
        or entry.releasing
        or entry.release_calls
        or entry.undelivered
        or entry.checking
        or entry.stopping
        or entry.finished
        or entry.goal is not None
        or entry.confirmed is not None
    )


class LeaseControl:
    def __init__(self, manager, clock):
        self.manager = manager
        self.runtime = manager.runtime
        self.monitor = manager.emergency
        self.closed = manager._closed
        self.plans = ResumePlans(manager.workspace, self, clock)
        # The observer's condition protects the live entry and its checkpoint together.
        self._points = {}
        self._worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="deskweave-lease")

    def registered(self, run_id):
        with self.monitor._condition:
            return run_id in self.monitor._registered

    def end_pause(self, run_id):
        with self.monitor._condition:
            self._points.pop(run_id, None)
        self.plans.end_pause(run_id)

    def close(self):
        self._worker.shutdown(wait=True)

    def dispatch(self, change, finish):
        def execute():
            try:
                change.exchange()
            except Exception as error:
                finish(error)
            else:
                finish(None)

        if self.runtime._thread is None:
            return execute
        try:
            self._worker.submit(execute)
        except RuntimeError as error:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "无法启动桌面控制请求。") from error
        return True

    def interrupt(self, resume, item, finish):
        run, _, version, _, _, receipt, _ = item
        if (
            not resume.interruptible()
            or type(version) is not int
            or resume.version != version
            or run != resume.run_id
        ):
            raise _changed()
        resume.check()
        row = self.manager.lifecycle.read(run)
        if (row["state"], row["control_version"]) != ("paused", version):
            raise _changed()
        with self.monitor._condition:
            point, entry = self._points.get(run, (None, None))
            # This is a new pause of an already submitted continuation. The
            # previous pause deadline applies only up to the guarded resume write.
            if (
                point is None
                or point.version != version
                or entry is not resume.entry
                or self._binding(point, continuing=resume) is not entry
            ):
                raise _lost()
            pause = LeaseChange(
                self,
                run,
                "pause",
                version,
                resume.registration,
                entry,
                point,
                receipt,
                None,
                resumed_at=resume.resumed_at,
                attempt=resume.attempt,
            )
            resume.join = pause.join = _Interrupt(resume, pause)
        try:
            return self.dispatch(pause, lambda failure: finish(item, pause, failure))
        except BaseException:
            resume.join = pause.join = None
            raise

    def _check_entry(self, run_id, entry):
        m = self.monitor
        m._admit(run_id)
        if (
            m._inputs.get(run_id) is not entry
            or entry.lease is None
            or not _ready(entry)
            or not m._current(entry.connection)
            or m._latest is None
            or m._latest[1:] != (entry.generation, False)
        ):
            raise _lost()

    def _binding(self, point, *, continuing=None):
        with self.monitor._condition:
            item = self._points.get(point.run_id)
            if item is None or item[0] is not point:
                raise _lost()
            entry = item[1]
            if continuing is None:
                if time.monotonic() >= point.deadline:
                    raise _lost()
            elif (
                not continuing.interruptible()
                or not entry.registration.changing
                or continuing.registration is not entry.registration
                or continuing.entry is not entry
            ):
                raise _changed()
            self._check_entry(point.run_id, entry)
            if not _matches(point.snapshot, entry) or not entry.registration.paused:
                raise _lost()
            if entry.restoring_pause:
                raise DeskWeaveError(
                    "DESKTOP_BUSY", "原租约正在核对恢复清理结果。", retry="afterQuery"
                )
            return entry

    def _target_window(self, run_id):
        """Return the native plan deadline and the remaining Engine seconds."""
        # Use the original admission's pinned slots, never the controlling
        # client's current selection. Checks may call into the host, so keep
        # them outside the observer lock and the native write free of SQL.
        run = self.runtime._active.get(run_id)
        if run is None:
            with self.manager._guard:
                waiting = self.manager._pending.get(run_id)
            if waiting is None:
                raise _changed()
            access = waiting.access
            access.revalidate()
        else:
            access = run.access
            if run.plan["targets"]:
                try:
                    access.check_snapshot(run.plan)
                except DeskWeaveError as error:
                    if error.code == "TARGET_LOST" and access.target_remaining() <= 0:
                        self.plans.shorten(run_id, float("-inf"))
                    raise
        # The Engine may use a different monotonic origin than the Agent.
        # Convert only a remaining duration to the clock used by resume plans.
        sampled = time.monotonic()
        left = access.target_remaining()
        deadline = sampled + left
        if left != float("inf"):
            self.plans.shorten(run_id, deadline)
            # Publishing the limit may have waited for a concurrent plan
            # update. Sample the original grant after releasing that lock.
            access.revalidate()
            sampled = time.monotonic()
            left = min(left, access.target_remaining())
            deadline = min(deadline, sampled + left)
        if left <= 0:
            self.plans.shorten(run_id, float("-inf"))
            raise DeskWeaveError("TARGET_LOST", "运行所需的原目标已失效。")
        return deadline, left

    def _checked_binding(self, point, resuming):
        entry = self._binding(point)

        def check():
            entry.registration.revalidate()
            self._target_window(point.run_id)

        with self.runtime.checked_input(check, condition=self.monitor._condition):
            if self._binding(point) is not entry or entry.registration.changing != resuming:
                raise _changed()
            return entry, entry.registration.control_revision

    def check_pause(self, point, *, resuming=False):
        entry, _ = self._checked_binding(point, resuming)
        return entry.connection.agent

    def point(self, run_id, version):
        with self.monitor._condition:
            item = self._points.get(run_id)
            if item is None:
                raise _lost()
            point, entry = item
            if point.version != version or entry.registration.changing:
                raise _changed()
            self._binding(point)
            return point

    def summary(self, run_id, state, version):
        base = {
            "availability": "notPaused",
            "pauseId": None,
            "agentEpoch": None,
            "heldInputs": [],
            "reason": None,
        }
        if state != "paused":
            return base

        def check():
            self.runtime._check_ordinary(run_id)
            self._target_window(run_id)

        try:
            with self.runtime.checked_input(check, condition=self.monitor._condition):
                reg = self.monitor._registered.get(run_id)
                if (
                    reg is not None
                    and reg.paused
                    and not reg.changing
                    and run_id not in self._points
                    and run_id not in self.monitor._revoked
                ):
                    return {**base, "availability": "ready"}
                point = self.point(run_id, version)
                if self._binding(point).expires <= time.monotonic():
                    raise _lost()
        except DeskWeaveError as error:
            reason = "原暂停状态待核验。"
            if error.code in {"TARGET_LOST", "ACCESS_DENIED"}:
                reason = "原运行的目标或授权已失效。"
            return {**base, "availability": "unavailable", "reason": reason}
        return {
            **base,
            "availability": "needsLocalConfirmation" if point.needs_confirmation else "ready",
            "pauseId": point.snapshot["pauseId"],
            "agentEpoch": point.snapshot["agentEpoch"],
            "heldInputs": deepcopy(point.snapshot["heldInputs"]),
            "reason": point.reason,
        }

    def begin(self, run_id, command, version, receipt, selection):
        if selection is not None:
            self.plans.check_request(run_id, selection)
        m = self.monitor
        row = self.manager.lifecycle.read(run_id)
        if type(version) is not int or row["control_version"] != version:
            raise _changed()
        if row["state"] not in {
            "running",
            "queued",
            "preparing",
            "paused",
        }:
            raise DeskWeaveError("INVALID_ARGUMENT", "运行已经结束。")
        pending_deadline = None
        active = self.runtime._active.get(run_id)
        if active is not None:
            if (active.state, active.control_version, active.data_version) != (
                row["state"],
                version,
                row["data_version"],
            ):
                raise _changed()
            self.runtime._check_pause_retention(active)
            if command == "resume":
                active.access.check_snapshot(active.plan)
        elif command == "resume":
            with self.manager._guard:
                waiting = self.manager._pending.get(run_id)
            if waiting is None:
                raise _changed()
            if waiting.paused_at is not None and self.runtime.clock() - waiting.paused_at >= 1800:
                self.manager._finish_pending(run_id, "cancelled", error={"code": "TIMEOUT"})
                raise DeskWeaveError("TIMEOUT", "运行暂停期限已届满。")
            if waiting.paused_at is not None:
                pending_deadline = waiting.paused_at + 1800
            waiting.access.check_snapshot(self.runtime.runs.read(run_id)["snapshot"])
        if command == "resume" and row["state"] != "paused":
            raise DeskWeaveError("INVALID_ARGUMENT", "运行未暂停。")
        with m._condition:
            reg = m._registered.get(run_id)
            if reg is None:
                return None
            m._admit(run_id)
            if command == "pause" and row["state"] == "paused":
                return None
            if reg.changing:
                raise _changed()
            entry = m._inputs.get(run_id)
            if entry is not None and not _ready(entry):
                raise DeskWeaveError("DESKTOP_BUSY", "正在核对原输入租约。", retry="afterQuery")
            if entry is not None and entry.lease is None:
                entry = None
            if entry is not None:
                self._check_entry(run_id, entry)
            point = None
            input_deadline = float("inf")
            if command == "resume":
                if run_id in self._points or entry is not None:
                    point = self.point(run_id, version)
                    if self._binding(point) is not entry:
                        raise _lost()
                    if active is not None and self.runtime.text_inputs is not None:
                        # The paused call tree stays frozen until this operation commits.
                        input_deadline = self.runtime.text_inputs.resume_deadline(
                            active, point, entry
                        )
                        self.runtime._check_pause_retention(active, deadline=input_deadline)
                elif selection is not None:
                    raise _lost()
            reg.changing = True
            reg.control_revision += 1
            return LeaseChange(
                self,
                run_id,
                command,
                version,
                reg,
                entry,
                point,
                receipt,
                selection,
                pending_deadline=pending_deadline,
                input_deadline=input_deadline,
            )

    @staticmethod
    @contextmanager
    def agent_call(budget, check=None):
        try:
            yield
        except (OSError, ExceptionGroup, DeskWeaveError) as error:
            if check is not None:
                check()
            budget.check()
            if not isinstance(error, DeskWeaveError) or error.code == "TRANSPORT_CLOSED":
                raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 连接不可用。") from error
            # The native diagnostic belongs to the original desktop session.
            # Its free text and details may include targets and host-only state.
            message = {
                "TARGET_LOST": "原输入目标或其授权已失效。",
                "LEASE_EXPIRED": "原桌面租约已到期。",
                "RESOURCE_DENIED": "当前桌面状态不允许运行控制。",
                "DESKTOP_BUSY": "桌面正在处理其他输入。",
                "SESSION_UNAVAILABLE": "桌面 Agent 连接不可用。",
                "EFFECT_UNCERTAIN": "桌面控制结果尚未核实。",
                "EMERGENCY_LOCKED": "桌面处于急停锁定状态。",
                "DEADLINE_EXCEEDED": "桌面控制已超时。",
            }.get(error.code, "桌面 Agent 无法完成运行控制。")
            raise DeskWeaveError(error.code, message, retry=error.retry) from error

    @staticmethod
    def _rolling_back(status):
        return (
            status["state"] == "uncertain"
            and status["cleanup"] == "pending"
            and status["reason"] == "RESUME_CLEANUP_PENDING"
        )

    def _check_rollback(self, run_id, entry, budget, revision):
        # A partially restored hold is released asynchronously. While cleanup
        # runs, renew is refused, but the Agent can still restore the same pause.
        status = self.status(entry, budget)
        with self.monitor._condition:
            self._check_entry(run_id, entry)
            item = self._points.get(run_id)
            if (
                item is None
                or item[1] is not entry
                or not _matches(status, entry)
                or entry.registration.control_revision != revision
                or not entry.registration.paused
                or time.monotonic() >= min(entry.expires, item[0].deadline)
            ):
                return
            if self._rolling_back(status) or (
                status["state"] == "paused"
                and status["cleanup"] in {"notRequired", "succeeded"}
                and status["pauseSnapshot"] == item[0].snapshot
            ):
                entry.restoring_pause = True
                raise DeskWeaveError(
                    "DESKTOP_BUSY", "原租约正在核对恢复清理结果。", retry="afterQuery"
                )

    def _renew(self, run_id, entry, budget):
        from deskweave.process.control import remaining

        lease = entry.lease
        if lease is None:
            raise _lost()
        agent = entry.connection.agent
        self.monitor._live(entry.connection)
        with self.monitor._condition:
            entry.renew_sequence += 1
            sequence, revision = entry.renew_sequence, entry.registration.control_revision
        started = time.monotonic()
        try:
            with self.agent_call(budget):
                result = agent.lease_renew(*lease, timeout=remaining(budget), cancel=budget.cancel)
        except DeskWeaveError as error:
            if error.code == "LEASE_EXPIRED" and entry.registration.paused:
                self._check_rollback(run_id, entry, budget, revision)
            raise
        self.monitor._live(entry.connection)
        validate_lease_acquire_result(result, checkpoint=budget.check_time)
        expires = started + result["expiresInMs"] / 1000
        with self.monitor._condition:
            self._check_entry(run_id, entry)
            if (
                not _matches(result, entry)
                or result["runId"] != run_id
                or entry.lease != lease
                or expires <= time.monotonic()
            ):
                raise _lost()
            # The newest renewal may shorten the deadline at a target boundary.
            # Never let an earlier request overwrite its reply.
            if sequence > entry.last_renewal:
                entry.expires = expires
                entry.last_renewal = sequence
                self.plans.shorten(run_id, expires)
            return min(expires, entry.expires)

    def status(self, entry, budget):
        from deskweave.process.control import remaining

        lease = entry.lease
        if lease is None:
            raise _lost()
        self.monitor._live(entry.connection)
        with self.agent_call(budget):
            result = entry.connection.agent.lease_status(
                lease[0], timeout=remaining(budget), cancel=budget.cancel
            )
        self.monitor._live(entry.connection)
        return validate_lease_snapshot(result, checkpoint=budget.check_time)

    def verify_pause(self, point, budget, check, *, resuming=False):
        check()
        entry, revision = self._checked_binding(point, resuming)
        lifetime = self.plans.watch(point)
        try:
            expires = self._renew(point.run_id, entry, budget)
            check()
            status = self.status(entry, budget)
        except DeskWeaveError:
            check()
            raise
        check()
        entry.registration.revalidate()
        target_deadline, _ = self._target_window(point.run_id)
        with self.monitor._condition:
            # A concurrent, valid resume can change the Agent state while a
            # plan is being prepared. Only a current observation can signal stop.
            if entry.registration.control_revision != revision or self._binding(point) is not entry:
                raise _changed()
            if _matches(status, entry) and self._rolling_back(status):
                entry.restoring_pause = True
                raise DeskWeaveError(
                    "DESKTOP_BUSY", "原租约正在核对恢复清理结果。", retry="afterQuery"
                )
            if (
                not _matches(status, entry)
                or status["state"] != "paused"
                or status["cleanup"] not in {"notRequired", "succeeded"}
                or status["pauseSnapshot"] != point.snapshot
            ):
                self.runtime.signal(point.run_id, "stop")
                raise _lost()
            # A heartbeat may shorten the grant and renew it again while
            # lease.status is in flight. Keep the earliest observed deadline.
            lifetime.deadline = min(lifetime.deadline, expires, entry.expires, target_deadline)
            return lifetime

    def heartbeat(self):
        from deskweave.transport.native._common import Budget

        m = self.monitor
        with m._condition:
            active = [
                (run, entry, entry.registration.control_revision)
                for run, entry in m._inputs.items()
                if entry.lease is not None
                and _ready(entry)
                and run not in m._ending
                and run not in m._revoked
            ]
        for run, entry, revision in active:
            if self.closed.is_set() or m._closed.is_set():
                return
            try:
                entry.registration.revalidate()
                with m._condition:
                    self._check_entry(run, entry)
                budget = Budget(1.5, self.closed)
                self._renew(run, entry, budget)
                status = self.status(entry, budget)
                with m._condition:
                    self._check_entry(run, entry)
                    reg = entry.registration
                    if reg.changing or reg.control_revision != revision:
                        continue
                    if not _matches(status, entry):
                        raise _lost()
                    if reg.paused:
                        if run not in self._points:
                            raise _lost()
                        if self._rolling_back(status):
                            entry.restoring_pause = True
                            continue
                        point, owner = self._points[run]
                        if (
                            owner is not entry
                            or time.monotonic() >= point.deadline
                            or status["state"] != "paused"
                            or status["cleanup"] not in {"succeeded", "notRequired"}
                            or status["pauseSnapshot"] != point.snapshot
                        ):
                            raise _lost()
                        entry.restoring_pause = False
                        self._binding(point)
                    elif status["state"] in {"pausing", "paused"}:
                        self.runtime.signal(run, "pause")
                    elif status["state"] != "active":
                        raise _lost()
            except (DeskWeaveError, OSError, ExceptionGroup) as error:
                with m._condition:
                    # A terminal transition reserves the run before its database commit.
                    # A stale heartbeat must not preempt its own stop as an emergency.
                    if (
                        m._inputs.get(run) is not entry
                        or not _ready(entry)
                        or run in m._ending
                        or run in m._revoked
                        or entry.registration.control_revision != revision
                    ):
                        continue
                    if not m._current(entry.connection):
                        m._lost(run, entry)
                    elif (
                        isinstance(error, DeskWeaveError)
                        and error.code in {"DESKTOP_BUSY", "DEADLINE_EXCEEDED"}
                        and time.monotonic() < entry.expires
                    ):
                        continue
                    elif isinstance(error, DeskWeaveError) and error.code == "TARGET_LOST":
                        self.runtime.signal(run, "pause")
                    else:
                        m._stop(run, entry)


@dataclass(slots=True)
class _Interrupt:
    """Join the two native replies before publishing one new pause boundary."""

    resume: LeaseChange
    pause: LeaseChange
    resume_reply: tuple | None = None
    pause_reply: tuple | None = None
    verified: bool = False

    @staticmethod
    def _late(change, error, witness):
        if (
            not witness.paused_again
            or not change.submitted
            or change.refusal is not None
            or not isinstance(error, DeskWeaveError)
            or error.code not in {"DEADLINE_EXCEEDED", "CANCELLED", "ACCESS_DENIED"}
        ):
            return False
        seen = change.observed
        if seen is None:
            return True
        if not _matches(seen, change.entry) or seen["lastResumeAttemptId"] != change.attempt:
            return False
        if seen["state"] == "paused":
            return seen["pauseSnapshot"] == witness.point.snapshot
        return seen["state"] == "pausing" or (
            change.command == "resume" and seen["state"] == "active"
        )

    def receive(self, item, change, error):
        # Both callbacks run under the scheduler step lock. Never wait for
        # either native call with a workspace or scheduler lock held.
        if change is self.resume:
            self.resume_reply = item, error
        else:
            self.pause_reply = item, error
        if self.resume_reply is None or self.pause_reply is None:
            return None
        request, problem = self.resume_reply
        _, refusal = self.pause_reply
        if refusal is None and (problem is None or self._late(self.resume, problem, self.pause)):
            if self.resume.paused_again and self.resume.point.snapshot != self.pause.point.snapshot:
                problem = _lost()
            else:
                self.resume.point = self.pause.point
                self.resume.paused_again = True
                self.verified = True
                problem = None
        elif problem is None and self._late(self.pause, refusal, self.resume):
            self.verified = True
        elif (
            problem is None
            and self.pause.submitted
            and self.pause.refusal
            in {None, "EFFECT_UNCERTAIN", "SESSION_UNAVAILABLE", "LEASE_EXPIRED"}
        ):
            problem = DeskWeaveError(
                "EFFECT_UNCERTAIN", "继续期间的暂停结果尚未核实。", retry="afterQuery"
            )
        return request, self.resume, problem

    def receipt(self, original):
        if self.verified and (original is not None or self.pause.receipt is not None):
            return InterruptedResumeReceipt(original, self.pause.receipt)
        return original

    def finish(self):
        item, error = self.pause_reply
        run, _, expected, future, access, receipt, _ = item
        runtime = self.resume.owner.runtime
        accepted = self.verified and self.resume.committed
        self.resume.join = self.pause.join = None
        with runtime._condition:
            runtime._interrupts.pop(future, None)
            if future is None and runtime._signals.get(run) == "pause":
                del runtime._signals[run]
            runtime._condition.notify_all()
        if future is None:
            if not accepted:
                runtime.signal(run, "stop")
            return
        try:
            # A verified refusal settles the original reservation even if the
            # waiting caller's deadline elapsed while joining the two replies.
            if not accepted and error is not None:
                self.pause.record_refusal(error)
            if access is not None:
                access.require("run.control")
            if receipt is not None:
                receipt.check()
            if error is not None:
                raise error
            if not accepted:
                raise _changed()
        except Exception as problem:
            future.set_exception(problem)
        else:
            future.set_result(
                {"accepted": True, "runId": run, "state": "paused", "controlVersion": expected + 1}
            )


@dataclass(slots=True, eq=False)
class LeaseChange:
    owner: LeaseControl
    run_id: str
    command: str
    version: int
    registration: object
    entry: object
    point: Checkpoint | None
    receipt: object
    selection: object
    submitted: bool = False
    committed: bool = False
    resumed_at: float | None = None
    pending_deadline: float | None = None
    input_deadline: float = float("inf")
    paused_again: bool = False
    paused_on_reply: float | None = None
    observed: dict | None = None
    refusal: str | None = None
    refusal_retry: str | None = None
    _write_check: object = None
    _awaiting_write_ms: int | None = None
    _window_bound: bool = False
    attempt: str | None = None
    join: _Interrupt | None = None

    @property
    def frozen_at(self):
        join = self.join
        if join is None:
            return self.paused_on_reply
        # The first verified new pause ends the active interval, even if the
        # other command's reply is still in transit.
        return min(
            (c.paused_on_reply for c in (join.pause, join.resume) if c.paused_on_reply is not None),
            default=None,
        )

    def interruptible(self):
        return (
            self.command == "resume"
            and self.resumed_at is not None
            and self.attempt is not None
            and self.join is None
        )

    def _ending(self):
        return self.owner.closed.is_set() or self.entry.stopping or self.entry.releasing

    def _cancelled_locked(self):
        runtime = self.owner.runtime
        signal = runtime._signals.get(self.run_id)
        return (
            self._ending()
            or self.run_id in runtime._emergencies
            or signal == "stop"
            or (signal == "pause" and self.command == "resume" and self.resumed_at is None)
        )

    def is_set(self):
        if self._ending():
            return True
        with self.owner.runtime._condition:
            return self._cancelled_locked()

    def wait(self, timeout):
        if not self.is_set():
            self.owner.closed.wait(timeout)
        return self.is_set()

    @property
    def verified_pair(self):
        return self.join is not None and self.join.verified

    def check(self):
        if self.receipt is not None:
            if self.verified_pair:
                self.receipt.check_authority()
            else:
                self.receipt.check()
        if self.owner.closed.is_set():
            raise DeskWeaveError("WORKSPACE_CLOSED", "运行服务正在关闭。")
        m = self.owner.monitor
        if self.entry is not None:
            self.registration.revalidate()
            if self.is_set():
                raise _changed()
        with m._condition:
            m._admit(self.run_id)
            if (
                m._registered.get(self.run_id) is not self.registration
                or not self.registration.changing
            ):
                raise _changed()
            if self.entry is not None:
                self.owner._check_entry(self.run_id, self.entry)

    def _remaining_active(self, *, start=None):
        runtime = self.owner.runtime
        resumed_at = self.resumed_at if start is None else start
        run = runtime._active.get(self.run_id)
        if run is not None:
            if run.control_version != self.version:
                raise _changed()
            return runtime._check_pause_retention(
                run, resumed_at, self.frozen_at, deadline=self.input_deadline
            )
        if (
            self.pending_deadline is not None
            and (runtime.clock() if resumed_at is None else resumed_at) >= self.pending_deadline
        ):
            raise DeskWeaveError("TIMEOUT", "运行暂停期限已届满。")
        return float("inf")

    def before_submit(self, deadline_ms):
        self.check()
        if self.command == "resume":
            # GuardedFrameWrite still checks its caller's cancellation after
            # this hook. Mark active time only once that last wait has ended.
            self._awaiting_write_ms = deadline_ms
        else:
            self._remaining_active()

    def _limit_resume(self, budget):
        # The wire rounds up to one millisecond. Keep the encoded request
        # entirely inside the selected window, even across clock quantization.
        deadline, _ = self.owner._target_window(self.run_id)
        if deadline == float("inf"):
            return
        now = time.monotonic()
        milliseconds = min(
            _wire_milliseconds(deadline - now, _WINDOW_TICK),
            math.floor((budget.deadline - now) * 1000),
        )
        if milliseconds < 1:
            raise DeskWeaveError("DEADLINE_EXCEEDED", "窗口剩余授权时间不足以发出请求。")
        duration = milliseconds / 1000
        self._window_bound = True
        budget.deadline = min(budget.deadline, math.nextafter(now + duration, -math.inf))

    def _start_resume(self, deadline, transport_clock, deadline_ms):
        runtime = self.owner.runtime

        def check():
            self._write_check()
            # The observer wait can outlive the controlling client's own
            # authorization or deadline, independently of the target clocks.
            if self.receipt is not None:
                self.receipt.check()
            if self._window_bound:
                # This duration will run from receipt, even if the window
                # aged while the encoded frame was waiting to be written.
                _, left = self.owner._target_window(self.run_id)
                if deadline_ms / 1000 > left:
                    raise DeskWeaveError("TARGET_LOST", "原窗口的剩余有效期已不足以继续。")
            active = self._remaining_active()
            if self._window_bound and deadline_ms / 1000 > active:
                raise DeskWeaveError("LIMIT_EXCEEDED", "继续请求超过输入段剩余主动时间。")

        with runtime.checked_input(check):
            if self._cancelled_locked() or self.run_id in runtime._interrupts.values():
                raise _changed()
            # The transport deadline and the pause are on separate clocks.
            if transport_clock() >= deadline or (
                self.receipt is not None
                and self.receipt.deadline is not None
                and self.receipt.clock() >= self.receipt.deadline
            ):
                raise DeskWeaveError(
                    "DEADLINE_EXCEEDED", "运行控制请求已超时。", retry="afterQuery"
                )
            if self.resumed_at is None:
                start = runtime.clock()
                self._remaining_active(start=start)
                self.resumed_at = start
                runtime._condition.notify_all()

    def _wire_budget(self, budget):
        if self.command != "resume":
            return budget
        from deskweave.transport.native import _common as native

        class ResumeBudget(native.Budget):
            def __init__(self, original):
                self.deadline = original.deadline
                self.cancel = original.cancel
                self.checkpoint = original.checkpoint

            def check_time(self):
                deadline_ms = self.cancel._awaiting_write_ms
                self.cancel._awaiting_write_ms = None
                delay = super().check_time()
                if deadline_ms is not None:
                    self.cancel._start_resume(self.deadline, native.time.monotonic, deadline_ms)
                return delay

        # _write_check uses the original budget, never this one-shot guard.
        return ResumeBudget(budget)

    @property
    def pause(self):
        if self.point is not None and (self.command == "pause" or self.paused_again):
            return self.point.snapshot
        return None

    def _accepted_pause(self, status):
        pause = status["pauseSnapshot"]
        if (
            status["state"] != "paused"
            or pause is None
            or status["cleanup"] not in {"notRequired", "succeeded"}
        ):
            raise _lost()
        cursor = pause["cursor"]
        if self.attempt is not None:
            previous = self.point.snapshot
            old = previous["cursor"]
            if (
                status["lastResumeAttemptId"] != self.attempt
                or pause["pauseId"] == previous["pauseId"]
                or pause["inputTargetToken"] != previous["inputTargetToken"]
                or (cursor is None and self.join is None)
                or (
                    cursor is not None
                    and (
                        old is None
                        or any(
                            cursor[k] != old[k] for k in ("segmentId", "payloadHash", "eventCount")
                        )
                        or cursor["nextEventIndex"] < old["nextEventIndex"]
                        or cursor["activeElapsedUs"] < old["activeElapsedUs"]
                    )
                )
            ):
                raise DeskWeaveError(
                    "EFFECT_UNCERTAIN", "无法核对继续后的输入段游标。", retry="afterQuery"
                )
            self.paused_again = True
        pointer = any(held["kind"] == "button" for held in pause["heldInputs"])
        if cursor is not None:
            with self.owner.monitor._condition:
                segment = self.entry.segments.get(cursor["segmentId"])
            if segment is None or segment[:2] != (cursor["payloadHash"], pause["inputTargetToken"]):
                raise DeskWeaveError("EFFECT_UNCERTAIN", "无法核对原输入段和暂停目标。")
            next_event = cursor["nextEventIndex"]
            if next_event < cursor["eventCount"]:
                # A click positions the pointer once, before all press/release
                # pairs. A later press would otherwise use the user's new position.
                action = segment[2]
                pointer = (
                    pointer
                    or action in {"pointer.delta", "pointer.drag", "input.trajectory"}
                    or (action == "pointer.click" and next_event > 0)
                )
        self.point = Checkpoint(
            self.run_id,
            self.version + 1,
            deepcopy(pause),
            pointer,
            time.monotonic() + 1800,
            status["reason"],
        )
        if self.paused_again:
            self.paused_on_reply = self.owner.runtime.clock()

    def _await_continuation(self, budget):
        # Frame order alone does not prove that the Agent's resume worker has
        # admitted this attempt. Never mistake the original pause for a new one.
        after_reply = False
        while True:
            self.check()
            self._remaining_active()
            status = self.owner.status(self.entry, budget)
            if not _matches(status, self.entry):
                raise _lost()
            if status["lastResumeAttemptId"] == self.attempt:
                if status["state"] not in {"active", "pausing", "paused"}:
                    raise _lost()
                return
            if status["pauseSnapshot"] != self.point.snapshot:
                raise _changed()
            reply = self.join.resume_reply
            if reply is not None:
                # A query may have sampled the original checkpoint before the
                # successful reply arrived. Read once more after that reply.
                if reply[1] is not None or after_reply:
                    raise _changed()
                after_reply = True
                continue
            self.wait(budget.check())

    def exchange(self):
        from deskweave.transport.native._common import Budget

        self.check()
        seconds = 10.0
        if self.receipt is not None and self.receipt.deadline is not None:
            seconds = max(1e-9, self.receipt.deadline - self.receipt.clock())
        budget = Budget(seconds, self)
        entry = self.entry
        connection = entry.connection
        lease = entry.lease
        if lease is None:
            raise _lost()
        args = {"leaseId": lease[0], "generation": lease[1]}
        if self.command == "resume":
            lifetime = self.owner.verify_pause(self.point, budget, self.check, resuming=True)
            with self.owner.plans.report_expiry(budget):
                extra, self._write_check = self.owner.plans.claim(
                    self.point, self.selection, self.receipt, lifetime, budget, self.check
                )
            args.update(extra)
            self.attempt = args["resumeAttemptId"]
        elif self.join is not None:
            self._await_continuation(budget)
        if self.command == "pause" and self.receipt is not None:
            with self.owner.manager.workspace.transaction(
                deadline=budget.deadline,
                authorize=self.check,
                acquire=budget.acquire,
                confirm_commit=self.receipt.confirm_reservation,
            ) as db:
                self.receipt.reserve(db, secrets.token_hex(16))
        self.check()
        budget.deadline = min(budget.deadline, time.monotonic() + self._remaining_active())
        if self.command == "resume":
            self._limit_resume(budget)
        self.owner.monitor._live(connection)
        try:
            with self.owner.agent_call(budget, self.check):
                status = connection.agent._run_lease_control(
                    "lease." + self.command, args, self._wire_budget(budget), self
                )
        except DeskWeaveError:
            self._remaining_active()
            if not self.submitted or self.refusal is not None:
                raise
            # A lost reply is not authorization to repeat the native command.
            self.check()
            status = self.owner.status(entry, budget)
        self._remaining_active()
        self.owner.monitor._live(connection)
        validate_lease_snapshot(status, checkpoint=budget.check_time)
        self.observed = status
        self.check()
        while status["state"] == "pausing" and _matches(status, entry):
            if (
                self.command == "resume"
                and status["lastResumeAttemptId"] != args["resumeAttemptId"]
            ):
                raise DeskWeaveError(
                    "EFFECT_UNCERTAIN", "无法核对继续请求结果。", retry="afterQuery"
                )
            self.wait(budget.check())
            self.check()
            self._remaining_active()
            status = self.owner.status(entry, budget)
            self.observed = status
        if not _matches(status, entry):
            raise _lost()
        if self.command == "pause":
            self._accepted_pause(status)
        elif status["lastResumeAttemptId"] != args["resumeAttemptId"]:
            raise DeskWeaveError("EFFECT_UNCERTAIN", "无法核对继续请求结果。", retry="afterQuery")
        elif status["state"] == "paused":
            self._accepted_pause(status)
        elif status["state"] != "active" or status["pauseSnapshot"] is not None:
            raise DeskWeaveError("EFFECT_UNCERTAIN", "无法核对继续请求结果。", retry="afterQuery")
        self.check()

    def record_refusal(self, error):
        if self.receipt is None or self.receipt.reservation is None:
            return
        if self.submitted:
            # After submission only a verified negative reply can settle this
            # request. Its result is independent of a later local timeout.
            if self.refusal is None or self.refusal_retry is None:
                return
            error = DeskWeaveError(self.refusal, "原桌面控制未获准执行。", retry=self.refusal_retry)
        if isinstance(error, DeskWeaveError) and error.code not in {
            "EFFECT_UNCERTAIN",
            "SESSION_UNAVAILABLE",
            "TRANSPORT_CLOSED",
        }:
            with self.owner.manager.workspace.transaction() as db:
                self.receipt.refuse(db, error)

    def finish(self, committed):
        m = self.owner.monitor
        with m._condition:
            reg = self.registration
            reg.changing = False
            reg.control_revision += 1
            if committed and m._registered.get(self.run_id) is reg:
                reg.paused = self.command == "pause" or self.paused_again
                if reg.paused and self.point is not None:
                    self.owner._points[self.run_id] = (self.point, self.entry)
                elif not reg.paused:
                    self.owner._points.pop(self.run_id, None)
            m._condition.notify_all()
        if committed and self.command == "resume":
            self.owner.plans.end_pause(self.run_id, keep=self.point if self.paused_again else None)
        if (
            not committed
            and self.submitted
            and self.refusal in {None, "EFFECT_UNCERTAIN", "LEASE_EXPIRED", "SESSION_UNAVAILABLE"}
        ):
            # A native effect with no committed Engine transition must not
            # leave an apparently runnable workflow on an unknown desktop.
            self.owner.runtime.signal(self.run_id, "stop")
