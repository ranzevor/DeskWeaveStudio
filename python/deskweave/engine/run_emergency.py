"""Match Agent emergency generations to the runs using this Engine's desktop connection."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic

from deskweave.adapters.run_leases import unresolved
from deskweave.domain.execution_control import (
    validate_emergency_status_result,
    validate_emergency_stop_result,
    validate_lease_acquire_result,
    validate_lease_snapshot,
)
from deskweave.errors import DeskWeaveError


@dataclass(frozen=True, slots=True)
class _Connection:
    agent: object
    epoch: str
    session: str

    def same(self, other):
        return (
            self.agent is other.agent
            and self.epoch == other.epoch
            and self.session == other.session
        )

    def matches(self, agent, workspace_id):
        return (
            self.agent is agent
            and self.epoch == agent.epoch
            and self.session == agent.session
            and agent.workspace_id == workspace_id
        )


@dataclass(frozen=True, slots=True)
class _EffectCancellation:
    monitor: RunEmergency
    connection: _Connection

    def is_set(self):
        # The transport can call this under its locks, including during reply validation.
        return (
            self.monitor._draining.is_set()
            or not self.monitor._current(self.connection)
            or self.connection.agent.connection_lost
        )


@dataclass(frozen=True, slots=True)
class _Ticket:
    connection: _Connection
    generation: int
    recovery: int


@dataclass(frozen=True, slots=True)
class DesktopAdmission:
    finish: Callable[[_Ticket], dict]


@dataclass(slots=True)
class _LeaseAttempt:
    before_submit: Callable[[int], None]
    previous: _Input | None = None
    may_be_granted: bool = False
    owner: tuple[str, str] | None = None
    receipt: tuple[tuple[str, int], float] | None = None

    def accept(self, result):
        if (result["runId"], result["agentEpoch"]) != self.owner:
            raise DeskWeaveError("AUTHENTICATION_FAILED", "租约回执与原运行或 Agent 不符。")
        # Publish the checked identity on the existing attempt. Shutdown can
        # already see that object, even if it owns the observer lock.
        self.receipt = ((result["leaseId"], result["generation"]), monotonic())


@dataclass(slots=True)
class _TextRequest:
    agent: object
    registration: _Registration
    worker: threading.Thread
    check: Callable[[int], None]
    grant_excluded: bool = False


@dataclass(slots=True)
class _Registration:
    revalidate: Callable[[], None]
    released_cleanup: str = "notRequired"
    paused: bool = False
    changing: bool = False
    control_revision: int = 0


@dataclass(slots=True, eq=False)
class _Input:
    connection: _Connection
    generation: int
    registration: _Registration
    planned: bool = False
    ready: bool = True
    attempt: _LeaseAttempt | None = None
    releasing: bool = False
    undelivered: bool = False
    confirmed: tuple[str, bool] | None = None
    release_calls: int = 0
    release_revision: int = 0
    refused: bool = False
    checking: bool = False
    goal: str | None = None
    ordinary_cleanup: str | None = None
    lease: tuple[str, int] | None = None
    expires: float = 0.0
    renew_sequence: int = 0
    last_renewal: int = 0
    restoring_pause: bool = False
    segments: dict = field(default_factory=dict)
    stopping: bool = False
    finished: bool = False
    interrupted: bool = False

    @property
    def acquiring(self):
        return self.attempt is not None

    @property
    def needs_cleanup(self):
        return self.lease is not None or (
            self.attempt is not None
            and (self.attempt.previous is not None or self.attempt.may_be_granted)
        )


def _unavailable():
    return DeskWeaveError("SESSION_UNAVAILABLE", "运行关联的桌面 Agent 连接已失效。")


def _locked():
    return DeskWeaveError("RESOURCE_DENIED", "桌面已急停，请在解除后重新启动运行。")


def check_summary(status):
    if (
        status["state"] == "armed"
        and (status["cleanup"] != "notRequired" or status["requiresManualTakeover"])
        or status["cleanup"] == "failed"
        and not status["requiresManualTakeover"]
    ):
        raise DeskWeaveError("INTERNAL_ERROR", "桌面 Agent 的急停状态与清理结果不一致。")


class RunEmergency:
    """The observer never holds a service, workspace or scheduler lock across an Agent call."""

    def __init__(self, workspace_id, desktop_agent, runtime, *, leases=None, draining=None):
        self._workspace_id = workspace_id
        self._agent = desktop_agent
        self._runtime = runtime
        self._condition = threading.Condition()
        self._closed = threading.Event()
        self._draining = draining or self._closed
        self._worker = None
        self._effect_worker = None
        self._effect_connection = None
        self._registered = {}
        self._revoked = set()
        self._leases = leases
        self.effects = None
        self.controls = None
        self._recovery = 0
        self._saving = {}
        self._writes = {}
        self._ending = set()
        self._inputs = {}
        self._text_requests = {}
        self._latest = None
        self._pending_input_jobs = set()
        self.reconcile_input_jobs = None

    def pending_input_job(self, identity, pending):
        with self._condition:
            if pending and identity not in self._pending_input_jobs:
                self._pending_input_jobs.add(identity)
                self._recovery += 1
            elif not pending:
                self._pending_input_jobs.discard(identity)

    def capture(self, *, timeout=10):
        from deskweave.transport.native._common import Budget

        budget = Budget(timeout, self._closed)
        if self._leases is not None:
            self._leases.require_independent()
        agent = self._agent()
        if agent is None or not agent.running or not agent.epoch or not agent.session:
            raise _unavailable()
        connection = _Connection(agent, agent.epoch, agent.session)
        generation = self._read(connection, budget)
        recovery = self._reconcile(connection, budget)
        self._live(connection)
        budget.check_time()
        return _Ticket(connection, generation, recovery)

    def _valid(self, ticket):
        return (
            self._current(ticket.connection)
            and ticket.recovery == self._recovery
            and self._latest is not None
            and self._current(self._latest[0])
            and self._latest[1:] == (ticket.generation, False)
        )

    def _settling(self):
        # A captured ticket may predate another run entering cleanup.
        return bool(self._pending_input_jobs) or (
            self._leases is not None
            and any(
                run_id in self._ending and entry.needs_cleanup
                for run_id, entry in self._inputs.items()
            )
        )

    def check(self, ticket, *, accepting=False):
        with self._condition:
            if not self._valid(ticket):
                raise DeskWeaveError("RUN_PLAN_STALE", "桌面连接或急停代次已变化，请重新准备。")
            if self._settling():
                raise unresolved()
            if accepting and self._worker is None:
                # An unavailable worker must not strand a committed input plan.
                self._start()

    def register(self, run_id, ticket=None, revalidate=lambda: None):
        with self._condition:
            registration = self._registered[run_id] = _Registration(revalidate)
            if ticket is not None:
                # The database commit may race a stop. Reconcile once more before
                # attaching a newly accepted input plan to the scheduler.
                entry = _Input(
                    ticket.connection, ticket.generation, registration, planned=True, ready=False
                )
                self._inputs[run_id] = entry
                if not self._valid(ticket) or self._settling():
                    self._stop(run_id, entry)
                else:
                    self._start()

    def confirmed_cleanup(self, run_id):
        # A released grant no longer binds a logic run to the desktop, but
        # its verified cleanup still belongs to the run until terminal commit.
        with self._condition:
            registration = self._registered.get(run_id)
            return registration.released_cleanup if registration is not None else None

    def waiting(self, run_id):
        with self._condition:
            entry = self._inputs.get(run_id)
            return (
                run_id in self._ending or entry is not None and (not entry.ready or entry.checking)
            )

    def revoke(self, run_ids):
        with self._condition:
            self._revoked.update(run for run in run_ids if run in self._registered)

    def _admit(self, run_id):
        if self._draining.is_set() or self._closed.is_set():
            raise DeskWeaveError("WORKSPACE_CLOSED", "运行服务正在关闭。")
        if run_id in self._revoked:
            raise DeskWeaveError("ACCESS_DENIED", "运行授权已撤销。")
        if run_id in self._ending:
            raise DeskWeaveError("RESOURCE_DENIED", "运行已进入收尾阶段。")

    def _admit_acquire(self, run_id):
        self._admit(run_id)
        registration = self._registered.get(run_id)
        if registration is None or registration.paused or registration.changing:
            raise DeskWeaveError("RESOURCE_DENIED", "运行已暂停或正在切换输入状态。")

    def remove(self, run_id):
        with self._condition:
            self._registered.pop(run_id, None)
            self._revoked.discard(run_id)
            self._ending.discard(run_id)
            self._detach_input(run_id)
            self._condition.notify()

    def _detach_input(self, run_id):
        self._inputs.pop(run_id, None)
        self._start_effects()

    @contextmanager
    def terminal_guard(self, run_id, state):
        # Never hold the monitor across a database write. Fence new applications
        # until commit or rollback, even if the run had no lease at entry.
        with self._condition:
            self._ending.add(run_id)
            wait = run_id in self._inputs
        try:
            yield wait
        except BaseException:
            with self._condition:
                self._ending.discard(run_id)
                self._condition.notify()
            raise
        else:
            if wait:
                with self._condition:
                    entry = self._inputs.get(run_id)
                    if entry is not None:
                        entry.goal = state
                        self._condition.notify()

    def _current(self, connection):
        return not self._closed.is_set() and connection.matches(self._agent(), self._workspace_id)

    def _live(self, connection):
        if (
            not self._current(connection)
            or not connection.agent.running
            or not self._current(connection)
        ):
            raise _unavailable()

    def _signal(self, run_id, entry, state, cleanup):
        if entry.finished or self._inputs.get(run_id) is not entry:
            return
        if entry.stopping and state == "stopping":
            return
        if state in {"interrupted", "failed"} and self._leases is not None:
            # Invalidate admissions that checked the workspace before this
            # uncertainty was known, including calls waiting for the send lock.
            self._recovery += 1
        self._runtime.emergency(run_id, state, cleanup)
        entry.stopping = True
        entry.checking = False
        entry.finished = state != "stopping"
        entry.interrupted = state == "interrupted"

    def _hold(self, run_id, entry):
        if not (entry.checking or entry.stopping or entry.finished):
            entry.checking = True
            if entry.goal is None:
                self._runtime.hold_for_lease(run_id, True)

    def _use_confirmation(self, run_id, entry):
        if entry.confirmed is None:
            return False
        cleanup, stopped = entry.confirmed
        entry.confirmed = None
        entry.registration.released_cleanup = cleanup
        entry.lease = None
        entry.attempt = None
        if cleanup == "failed":
            self._signal(run_id, entry, "failed", "failed")
            return True
        if (
            stopped
            or entry.stopping
            or (entry.goal is None and (entry.registration.paused or entry.registration.changing))
        ):
            self._signal(run_id, entry, "cancelled", cleanup)
            return True
        if not entry.planned:
            self._ordinary(run_id, entry, cleanup)
            return True
        return False

    def _lost(self, run_id, entry):
        if entry.finished or self._use_confirmation(run_id, entry):
            return
        if entry.ordinary_cleanup is not None:
            # A later transport failure is not evidence of a stop. A verified
            # lock still reaches the planned run directly through observe().
            return
        if entry.lease is not None:
            self._signal(run_id, entry, "interrupted", "pending")
        elif entry.acquiring:
            # Only the writer can tell whether a grant was possible at disconnect.
            if entry.planned:
                self._stop(run_id, entry)
            else:
                self._hold(run_id, entry)
        elif entry.goal in {"failed", "cancelled"} and not entry.stopping:
            # Losing the connection cannot turn an existing business error
            # into a stop once no lease needs reconciliation.
            self._ordinary(run_id, entry, entry.registration.released_cleanup)
        else:
            self._stop(run_id, entry)

    def _stop(self, run_id, entry):
        if entry.acquiring or entry.lease is not None:
            self._signal(run_id, entry, "stopping", "pending")
        else:
            self._signal(
                run_id,
                entry,
                "cancelled",
                entry.ordinary_cleanup or entry.registration.released_cleanup,
            )

    def observe(self, agent, epoch, agent_session, status):
        """An unlock also advances the generation. A quick stop/unlock still revokes old work."""
        validate_emergency_status_result(status)
        check_summary(status)
        return self._observe_generation(agent, epoch, agent_session, status)

    def observe_stop(self, agent, epoch, agent_session, result):
        # Stop acknowledgements identify the lock but do not report manual takeover.
        validate_emergency_stop_result(result)
        return self._observe_generation(agent, epoch, agent_session, result)

    def _observe_generation(self, agent, epoch, agent_session, status):
        current = _Connection(agent, epoch, agent_session)
        with self._condition:
            if not self._current(current):
                return False
            generation = status["generation"]
            locked = status["state"] == "locked"
            if self._latest is not None:
                old, seen, was_locked = self._latest
                if self._current(old) and (
                    generation < seen or generation == seen and was_locked and not locked
                ):
                    return False
            changed = self._latest is None or self._latest[1:] != (generation, locked)
            self._latest = current, generation, locked
            for run_id, entry in tuple(self._inputs.items()):
                if not self._current(entry.connection):
                    self._lost(run_id, entry)
                elif generation > entry.generation or locked and generation == entry.generation:
                    if entry.planned or entry.lease is None:
                        self._stop(run_id, entry)
                    else:
                        # A borrowed lease may have expired or finished just before
                        # the stop. Pause dispatch while checking its actual outcome.
                        self._hold(run_id, entry)
            if changed:
                self._condition.notify()
            return True

    def _read(self, connection, budget):
        from deskweave.process.control import remaining

        self._live(connection)
        status = connection.agent.emergency_status(timeout=remaining(budget), cancel=budget.cancel)
        self._live(connection)
        accepted = self.observe(connection.agent, connection.epoch, connection.session, status)
        budget.check_time()
        with self._condition:
            if not accepted or not self._current(connection):
                raise _unavailable()
            if self._latest[1] != status["generation"] or self._latest[2]:
                raise _locked()
            return status["generation"]

    def _check_recovery(self, connection, version, *, acquiring=False):
        with self._condition:
            if self._draining.is_set():
                raise DeskWeaveError("WORKSPACE_CLOSED", "运行服务正在关闭。")
            if not self._current(connection):
                raise _unavailable()
            if self._writes or self._recovery != version or (acquiring and self._settling()):
                raise unresolved()

    def _save_reply(self, run_id, entry, grant, prior, budget):
        # From the instant the response becomes visible to the observer, close
        # can finish its database write without depending on the caller's budget.
        update = (entry.connection.epoch, grant, prior)
        with self._condition:
            closed = self._closed.is_set()
            if closed and grant is not None and entry.lease == grant:
                # The observer collected this response during close.
                return
            entry.lease = grant
            if self._leases is None:
                return
            if not closed:
                self._saving[run_id] = update
        saved = False
        try:
            if grant is None:
                self._leases.refused(run_id, entry.connection.epoch, prior)
            else:
                self._leases.granted(
                    run_id, entry.connection.epoch, grant, None if closed else budget
                )
            saved = True
        except DeskWeaveError:
            if grant is not None:
                raise
        finally:
            with self._condition:
                if self._saving.get(run_id) is update:
                    del self._saving[run_id]
                    if not saved:
                        self._writes[run_id] = update
                        self._recovery += 1
                        self._condition.notify()

    def _flush_writes(self):
        with self._condition:
            pending = tuple(self._writes.items())
        failure = None
        for run_id, update in pending:
            epoch, grant, prior = update
            try:
                if grant is None:
                    self._leases.refused(run_id, epoch, prior)
                else:
                    self._leases.granted(run_id, epoch, grant, None)
            except DeskWeaveError as error:
                failure = error
            else:
                with self._condition:
                    if self._writes.get(run_id) is update:
                        del self._writes[run_id]
        return failure

    def _tracked(self, record, connection):
        with self._condition:
            entry = self._inputs.get(record.run_id)
            return (
                entry is not None
                and record.run_id not in self._ending
                and entry.goal is None
                and not (entry.finished or entry.stopping or entry.undelivered or entry.checking)
                and entry.connection.same(connection)
                and record.epoch == connection.epoch
                and record.cleanup == "pending"
                and (entry.acquiring or entry.lease is not None and entry.lease == record.grant)
            )

    def _reconcile(self, connection, budget, *, external_id=None):
        """No IPC under the workspace lock. A fresh session may read, never adopt, old grants."""
        from deskweave.process.control import remaining

        with self._condition:
            jobs = tuple(self._pending_input_jobs)
        if jobs and self.reconcile_input_jobs is not None:
            self.reconcile_input_jobs(jobs, connection.agent, budget)
        with self._condition:
            if self._pending_input_jobs:
                raise unresolved()
            version = self._recovery
        if self._leases is None:
            return version
        self._check_recovery(connection, version)
        pending = self._leases.pending(budget, external_id=external_id)
        for record in pending:
            if self._tracked(record, connection):
                # A live owner or FIFO waiter is coordinated by the same Agent.
                continue
            if record.epoch != connection.epoch or record.grant is None:
                raise unresolved()
            with self._condition:
                tracked = self._inputs.get(record.run_id)
                if tracked is not None and (
                    tracked.finished
                    or tracked.acquiring
                    or tracked.lease != record.grant
                    or not tracked.connection.same(connection)
                ):
                    tracked = None
                if tracked is not None:
                    sample = (tracked.goal, tracked.checking, tracked.release_revision)
            try:
                self._live(connection)
                status = connection.agent.lease_status(
                    record.lease_id, timeout=remaining(budget), cancel=budget.cancel
                )
                validate_lease_snapshot(status)
                self._live(connection)
            except (DeskWeaveError, OSError, ExceptionGroup) as error:
                budget.check_time()
                raise unresolved() from error
            if (
                status["agentEpoch"] != record.epoch
                or status["leaseId"] != record.lease_id
                or status["generation"] < record.generation
            ):
                raise unresolved()
            self._check_recovery(connection, version)
            if status["cleanup"] == "failed":
                if tracked is not None:
                    self._save_outcome(record.run_id, tracked, record.grant, status, budget)
                else:
                    self._leases.confirm(
                        record.run_id, record.epoch, record.grant, "failed", budget
                    )
                raise unresolved()
            if status["state"] != "released" or status["cleanup"] not in {
                "succeeded",
                "notRequired",
            }:
                raise unresolved()
            if tracked is None:
                self._leases.confirm(
                    record.run_id, record.epoch, record.grant, status["cleanup"], budget
                )
            else:
                self._save_outcome(record.run_id, tracked, record.grant, status, budget)
                self._finish_lease(record.run_id, tracked, status, *sample)
        self._check_recovery(connection, version)
        return version

    def _save_outcome(self, run_id, entry, lease, snapshot, budget=None):
        if (
            snapshot["agentEpoch"] != entry.connection.epoch
            or snapshot["leaseId"] != lease[0]
            or snapshot["generation"] < lease[1]
        ):
            return
        cleanup = snapshot["cleanup"]
        if cleanup == "failed" or (
            snapshot["state"] == "released" and cleanup in {"succeeded", "notRequired"}
        ):
            with self._condition:
                if (
                    self._inputs.get(run_id) is entry
                    and not entry.finished
                    and (
                        entry.lease == lease
                        or entry.acquiring
                        and entry.attempt.previous is not None
                        and entry.attempt.previous.lease == lease
                    )
                ):
                    if cleanup == "failed":
                        # Failure belongs to the original run. A later retry or
                        # takeover may permit new input, never rewrite that result.
                        entry.lease = None
                        entry.attempt = None
                        self._signal(run_id, entry, "failed", "failed")
                    else:
                        # Retain the verified result across shutdown and commit.
                        entry.confirmed = (
                            cleanup,
                            snapshot["reason"] in {"EMERGENCY_LOCKED", "MANUAL_TAKEOVER_CONFIRMED"},
                        )
            if self._leases is not None:
                self._leases.confirm(run_id, entry.connection.epoch, lease, cleanup, budget)
                if self.effects is not None:
                    self._runtime.released_input(run_id)

    def _settled_grant(self, run_id, entry, grant, snapshot, *, previous, budget):
        """Use a verified outcome immediately, including when close precedes the next poll."""
        validate_lease_snapshot(snapshot)
        if (
            snapshot["agentEpoch"] != entry.connection.epoch
            or snapshot["leaseId"] != grant[0]
            or snapshot["generation"] < grant[1]
        ):
            raise DeskWeaveError("AUTHENTICATION_FAILED", "原租约标识或代次不匹配。")
        cleanup = snapshot["cleanup"]
        released = snapshot["state"] == "released" and cleanup in {"notRequired", "succeeded"}
        if not released and cleanup != "failed":
            return False
        self._save_outcome(run_id, entry, grant, snapshot, budget)
        if cleanup == "failed":
            raise DeskWeaveError("INPUT_RELEASE_FAILED", "原租约输入清理失败。")
        with self._condition:
            if self._inputs.get(run_id) is not entry or not self._current(entry.connection):
                raise _unavailable()
            if entry.attempt is None or entry.finished:
                raise _unavailable()
            entry.confirmed = None
            entry.attempt.previous = None
            if entry.stopping or snapshot["reason"] in {
                "EMERGENCY_LOCKED",
                "MANUAL_TAKEOVER_CONFIRMED",
            }:
                entry.lease = None
                entry.attempt = None
                self._signal(run_id, entry, "cancelled", cleanup)
                raise _locked()
            entry.registration.released_cleanup = cleanup
            if not previous:
                entry.lease = None
                entry.attempt = None
                if entry.checking:
                    entry.checking = False
                    self._runtime.hold_for_lease(run_id, False)
                if not entry.planned and run_id not in self._ending:
                    self._detach_input(run_id)
        return True

    def _external(self, connection, run_id, budget, request):
        if self._leases is None:
            return request()
        version = self._reconcile(connection, budget, external_id=run_id)
        result = request(
            _LeaseAttempt(lambda _: self._check_recovery(connection, version, acquiring=True))
        )
        validate_lease_acquire_result(result)
        if result["runId"] != run_id or result["agentEpoch"] != connection.epoch:
            raise DeskWeaveError("AUTHENTICATION_FAILED", "租约回执与申请或 Agent 不符。")
        try:
            # The previous run may have lost its connection while this caller
            # was waiting in the Agent's FIFO.
            self._live(connection)
            budget.check_time()
            self._check_recovery(connection, version)
            return result
        except BaseException:
            self._return_grant(connection, (result["leaseId"], result["generation"]), budget)
            raise

    def _return_grant(self, connection, grant, budget):
        from deskweave.process.control import remaining

        agent = connection.agent
        if not connection.matches(agent, self._workspace_id):
            return
        try:
            agent.lease_release(
                *grant, reason="cancelled", timeout=remaining(budget), cancel=budget.cancel
            )
        except (DeskWeaveError, OSError, ExceptionGroup):
            # A stop can already have revoked this exact grant. A release
            # request alone never settles a tracked grant.
            pass

    @contextmanager
    def text_request(self, run_id, agent, check):
        # Associate the write check with this exact synchronous acquisition.
        # Logical runs borrowing a lease do not install an input selection.
        with self._condition:
            self._admit_acquire(run_id)
            if run_id in self._text_requests:
                raise DeskWeaveError("RESOURCE_DENIED", "此运行正在申请输入租约。")
            request = _TextRequest(
                agent, self._registered[run_id], threading.current_thread(), check
            )
            self._text_requests[run_id] = request
        try:
            yield request
        finally:
            with self._condition:
                del self._text_requests[run_id]

    def _submission(self, budget, application, deadline_ms):
        if application is None or deadline_ms is None:
            return self._condition

        def verify():
            budget.check_time()
            application.check(deadline_ms)

        return self._runtime.checked_input(verify, condition=self._condition)

    def acquire(self, agent, run_id, budget, request):
        """Reserve the local association before waiting in the Agent's FIFO."""
        from deskweave.process.control import remaining

        if self._leases is not None:
            self._leases.require_independent()
        with self._condition:
            registration = self._registered.get(run_id) if type(run_id) is str else None
            application = self._text_requests.get(run_id) if type(run_id) is str else None
            if application is not None and (
                registration is not application.registration
                or application.agent is not agent
                or application.worker is not threading.current_thread()
            ):
                raise DeskWeaveError("RESOURCE_DENIED", "此申请与原文本运行不符。")
            if registration is not None:
                self._admit_acquire(run_id)
        connection = _Connection(agent, agent.epoch, agent.session)
        if registration is None:
            return self._external(connection, run_id, budget, request)

        revalidate = registration.revalidate
        revalidate()
        generation = self._read(connection, budget)
        version = self._reconcile(connection, budget)
        with self._condition:
            if not self._current(connection) or self._registered.get(run_id) is not registration:
                raise _unavailable()
            self._admit_acquire(run_id)
            previous = self._inputs.get(run_id)
            if previous is not None:
                if previous.stopping or previous.checking or previous.generation != generation:
                    raise _locked()
                if previous.acquiring:
                    raise DeskWeaveError("RESOURCE_DENIED", "此运行正在申请输入租约。")
            if self._latest[1:] != (generation, False):
                raise _locked()
            attempt = _LeaseAttempt(
                lambda deadline_ms: before_submit(deadline_ms),
                previous=previous if previous is not None and previous.lease is not None else None,
                owner=(run_id, connection.epoch),
            )
            entry = _Input(
                connection,
                generation,
                registration,
                planned=previous is not None and previous.planned,
                attempt=attempt,
            )
            self._start()
            self._inputs[run_id] = entry

        def before_submit(deadline_ms=None):
            writing = deadline_ms is not None
            with self._submission(budget, application, deadline_ms):
                self._check_recovery(connection, version, acquiring=writing)
                if (
                    self._inputs.get(run_id) is not entry
                    or self._registered.get(run_id) is not registration
                ):
                    raise _unavailable()
                self._admit_acquire(run_id)
                if entry.stopping or entry.checking:
                    raise _locked()
                if writing:
                    # Serialize admission to the native write with close(). If
                    # the write fails locally the transport refines this flag.
                    attempt.may_be_granted = True

        reserved = False
        prior_record = None
        try:
            if previous is not None and previous.lease is not None:
                prior = agent.lease_status(
                    previous.lease[0], timeout=remaining(budget), cancel=budget.cancel
                )
                self._live(connection)
                if not self._settled_grant(
                    run_id, entry, previous.lease, prior, previous=True, budget=budget
                ):
                    raise DeskWeaveError("RESOURCE_DENIED", "原输入租约尚未结束。")
                # An old ordinary release must not absorb the next FIFO refusal.
                if previous.planned:
                    previous.lease = None
                    previous.releasing = False
                else:
                    previous = None
            revalidate()
            self._live(connection)
            before_submit()
            if self._leases is not None:
                prior_record = self._leases.reserve(run_id, connection.epoch, budget)
                reserved = True
                revalidate()
                self._live(connection)
            requested = monotonic()
            result = request(attempt)
            if attempt.receipt is None:
                raise DeskWeaveError("AUTHENTICATION_FAILED", "未取得此运行的有效授予回执。")
            grant, received = attempt.receipt
        except BaseException as error:
            if reserved and not attempt.may_be_granted:
                self._save_reply(run_id, entry, None, prior_record, budget)
            self._refused(run_id, entry, previous, error, attempt, budget)
            if application is not None:
                application.grant_excluded = not attempt.may_be_granted and attempt.receipt is None
            raise

        try:
            self._save_reply(run_id, entry, grant, None, budget)
            # The grant may have raced a stop followed by a local unlock. It must
            # never be returned to the input port for the old run in that case.
            if self._read(connection, budget) != generation:
                raise _locked()
            revalidate()
            self._live(connection)
            ttl = result["expiresInMs"] / 1000
            expires = requested + ttl
            if expires <= monotonic() < received + ttl:
                # The original grant may have waited in the FIFO. A delayed
                # active snapshot cannot establish how much time remains.
                fresh = agent.lease_status(
                    result["leaseId"], timeout=remaining(budget), cancel=budget.cancel
                )
                self._live(connection)
                if (
                    self._settled_grant(
                        run_id, entry, entry.lease, fresh, previous=False, budget=budget
                    )
                    or fresh["generation"] != result["generation"]
                    or fresh["state"] != "active"
                ):
                    raise DeskWeaveError("LEASE_EXPIRED", "输入租约在交付前已失效。")
                revalidate()
                self._live(connection)
                before_submit()
                renewed_at = monotonic()
                renewed = agent.lease_renew(
                    *entry.lease, timeout=remaining(budget), cancel=budget.cancel
                )
                validate_lease_acquire_result(renewed)
                if any(
                    renewed[key] != result[key]
                    for key in ("agentEpoch", "leaseId", "runId", "generation")
                ):
                    raise DeskWeaveError("AUTHENTICATION_FAILED", "续租回执与原授予不匹配。")
                expires = renewed_at + renewed["expiresInMs"] / 1000
                result = renewed
                if self._read(connection, budget) != generation:
                    raise _locked()
                revalidate()
                self._live(connection)
            budget.check_time()
            with self._condition:
                if not self._current(connection) or self._inputs.get(run_id) is not entry:
                    raise _unavailable()
                self._check_recovery(connection, version)
                self._admit_acquire(run_id)
                if entry.stopping or entry.checking:
                    raise _locked()
                if monotonic() >= expires:
                    raise DeskWeaveError("LEASE_EXPIRED", "输入租约在交付前已过期。")
                entry.expires = expires
            return result
        except BaseException as error:
            with self._condition:
                if entry.lease is None:
                    raise
                entry.undelivered = True
                if self._leases is not None:
                    self._recovery += 1
                expired = isinstance(error, DeskWeaveError) and error.code == "LEASE_EXPIRED"
                if entry.checking or (
                    not expired and run_id not in self._ending and run_id not in self._revoked
                ):
                    self._stop(run_id, entry)
            self._return_grant(connection, entry.lease, budget)
            raise
        finally:
            with self._condition:
                entry.attempt = None
                self._condition.notify()

    def _refused(self, run_id, entry, previous, error, attempt, budget):
        with self._condition:
            if self._inputs.get(run_id) is not entry or entry.finished:
                return
        code = error.code if isinstance(error, DeskWeaveError) else None
        # A queued refusal can precede the observer. If the caller's deadline
        # expired, the next independent sample must still see the original binding.
        recheck = code == "RESOURCE_DENIED" and not attempt.may_be_granted
        if recheck:
            try:
                self._read(entry.connection, budget)
                recheck = False
            except (DeskWeaveError, OSError, ExceptionGroup):
                pass
        with self._condition:
            if self._inputs.get(run_id) is not entry:
                return
            entry.attempt = None
            if entry.checking:
                entry.checking = False
                self._runtime.hold_for_lease(run_id, False)
            if attempt.may_be_granted:
                self._signal(run_id, entry, "interrupted", "pending")
            elif previous is not None:
                if entry.confirmed is not None:
                    previous.confirmed = entry.confirmed
                previous.goal = entry.goal
                self._inputs[run_id] = previous
                if entry.stopping:
                    self._stop(run_id, previous)
            elif entry.stopping:
                self._stop(run_id, entry)
            elif recheck or run_id in self._ending:
                entry.refused = True
                self._condition.notify()
            else:
                # EFFECT_UNCERTAIN on acquisition concerns the previous lease;
                # it is an explicit refusal, not a grant to this run.
                self._detach_input(run_id)

    def check_agent(self, agent, epoch, session):
        self._live(_Connection(agent, epoch, session))

    def reconnected(self, agent):
        """Coalesce reconnects without blocking emergency polling or the new session."""
        connection = _Connection(agent, agent.epoch, agent.session)
        with self._condition:
            if self._draining.is_set() or not self._current(connection):
                return
            self._effect_connection = connection
            self._start_effects()

    def _start_effects(self):
        connection = self._effect_connection
        if connection is None or self._effect_worker is not None:
            return
        if self._draining.is_set() or not self._current(connection):
            self._effect_connection = None
            return
        # A reconnect can precede the observer's first poll of the lost session.
        # The old grant can be held by an acquisition attempt, or the observer
        # may already have signalled interruption and dropped the attempt.
        if any(
            entry.connection.epoch == connection.epoch
            and not entry.connection.same(connection)
            and (
                entry.interrupted
                or not entry.finished
                and entry.needs_cleanup
                and entry.confirmed is None
            )
            for entry in self._inputs.values()
        ):
            return
        self._effect_connection = None
        worker = threading.Thread(
            target=self._recover_effects,
            args=(connection,),
            name="deskweave-run-effects",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError:
            # Manual lookups remain available on this authenticated connection.
            return
        self._effect_worker = worker

    def _recover_effects(self, connection):
        from deskweave.transport.native._common import Budget

        try:
            self._live(connection)
            self.effects.reconcile(connection, Budget(5, _EffectCancellation(self, connection)))
        except (DeskWeaveError, OSError, ExceptionGroup):
            # No receipt is inferred from loss of an Agent or storage access.
            pass
        finally:
            with self._condition:
                self._effect_worker = None
                self._start_effects()

    def join_effects(self):
        while True:
            with self._condition:
                worker = self._effect_worker
            if worker is None:
                return
            worker.join()

    def input_owner(self, agent, lease_id, generation):
        with self._condition:
            for identity, entry in self._inputs.items():
                if (
                    entry.lease is None
                    or entry.lease[0] != lease_id
                    or not entry.connection.matches(agent, self._workspace_id)
                ):
                    continue
                run_id = identity
                if entry.lease[1] != generation:
                    raise DeskWeaveError("LEASE_EXPIRED", "输入租约代次已变化。")
                break
            else:
                return None, None
            version = self._recovery

        def check():
            entry.registration.revalidate()
            with self._condition:
                self._check_recovery(entry.connection, version)
                self._admit(run_id)
                if (
                    self._inputs.get(run_id) is not entry
                    or entry.lease != (lease_id, generation)
                    or entry.acquiring
                    or entry.checking
                    or entry.finished
                    or entry.stopping
                    or entry.undelivered
                    or entry.releasing
                    or entry.release_calls
                    or entry.confirmed is not None
                    or entry.goal is not None
                    or not entry.ready
                    or self._latest is None
                    or self._latest[1:] != (entry.generation, False)
                ):
                    raise DeskWeaveError("RESOURCE_DENIED", "输入段的原运行或租约不再允许派发。")

        return run_id, check

    def mark_segment(self, run_id, params):
        """Only live input can supply context for a native pause cursor."""
        with self._condition:
            entry = self._inputs.get(run_id)
            if (
                entry is None
                or entry.lease != (params["leaseId"], params["generation"])
                or entry.registration.paused
                or entry.registration.changing
                or entry.releasing
                or entry.stopping
                or entry.goal is not None
            ):
                raise DeskWeaveError("RESOURCE_DENIED", "原租约已不允许发送输入。")
            entry.segments[params["segmentId"]] = (
                params["payloadHash"],
                params["targetToken"],
                params["operation"]["action"],
            )

    def finish_segment(self, effect):
        with self._condition:
            entry = self._inputs.get(effect.run_id)
            if entry is not None and entry.lease == (effect.lease_id, effect.generation):
                entry.segments.pop(effect.segment_id, None)

    def unmanaged_resume(self, agent, lease_id):
        with self._condition:
            for current in self._inputs.values():
                entry = current.attempt.previous if current.acquiring else current
                if (
                    entry is not None
                    and entry.lease is not None
                    and entry.lease[0] == lease_id
                    and entry.connection.matches(agent, self._workspace_id)
                ):
                    raise DeskWeaveError("RESOURCE_DENIED", "此租约必须通过原运行继续。")

    @contextmanager
    def releasing(self, agent, lease_id):
        pending = None
        with self._condition:
            for current in self._inputs.values():
                # An acquisition may be checking the prior lease and restore it
                # on refusal. Keep its in-progress releases attached to that owner.
                entry = (
                    current.attempt.previous
                    if current.acquiring and current.attempt.previous is not None
                    else current
                )
                if (
                    entry.lease is not None
                    and entry.lease[0] == lease_id
                    and entry.connection.matches(agent, self._workspace_id)
                    and not entry.finished
                ):
                    pending = entry
                    pending.release_calls += 1
                    pending.releasing = True
                    self._condition.notify()
                    break
        try:
            yield
        finally:
            if pending is not None:
                with self._condition:
                    pending.release_calls -= 1
                    pending.release_revision += 1
                    self._condition.notify()

    def _start(self):
        if self._worker is None:
            worker = threading.Thread(
                target=self._serve, name="deskweave-run-emergency", daemon=True
            )
            try:
                worker.start()
            except RuntimeError as error:
                raise DeskWeaveError("SESSION_UNAVAILABLE", "无法启动桌面急停状态观察。") from error
            self._worker = worker
        self._condition.notify()

    def close(self):
        with self._condition:
            self._closed.set()
            for run_id, entry in self._inputs.items():
                receipt = entry.attempt.receipt if entry.attempt is not None else None
                if receipt is not None and entry.lease is None and not entry.finished:
                    entry.lease = receipt[0]
                    if self._leases is not None:
                        self._writes[run_id] = (entry.connection.epoch, entry.lease, None)
            self._writes.update(self._saving)
            self._saving.clear()
            self._latest = None
            self._condition.notify_all()
        if self._worker is not None:
            self._worker.join()
        failure = self._flush_writes()
        with self._condition:
            for run_id, entry in tuple(self._inputs.items()):
                if entry.finished or self._use_confirmation(run_id, entry):
                    continue
                if entry.needs_cleanup:
                    self._signal(run_id, entry, "interrupted", "pending")
                elif entry.ordinary_cleanup is None:
                    if entry.checking:
                        self._runtime.hold_for_lease(run_id, False)
                    if entry.stopping or entry.planned and entry.goal == "succeeded":
                        self._signal(
                            run_id, entry, "cancelled", entry.registration.released_cleanup
                        )
                    elif entry.goal is not None:
                        self._runtime.finish_cleanup(
                            run_id, entry.goal, entry.registration.released_cleanup
                        )
        if failure is not None:
            raise failure

    def _ordinary(self, run_id, entry, cleanup):
        """A settled grant can release a temporary association or finish a draining run."""
        entry.registration.released_cleanup = cleanup
        if entry.checking:
            entry.checking = False
            self._runtime.hold_for_lease(run_id, False)
        if entry.goal is not None:
            self._runtime.finish_cleanup(run_id, entry.goal, cleanup)
            # A planned run is still affected by an observed stop until its
            # terminal commit. A borrowed grant is detached once released.
            entry.ordinary_cleanup = cleanup
            entry.lease = None
            entry.finished = not entry.planned
        elif run_id not in self._ending:
            if (
                entry.registration.paused or entry.registration.changing
            ) and entry.lease is not None:
                self._signal(run_id, entry, "cancelled", cleanup)
            elif entry.planned:
                entry.releasing = False
                entry.undelivered = False
                entry.lease = None
            else:
                self._detach_input(run_id)

    def _finish_lease(self, run_id, entry, snapshot, goal, checking, release_revision):
        with self._condition:
            if (
                self._closed.is_set()
                or self._inputs.get(run_id) is not entry
                or entry.finished
                or entry.lease is None
                or (entry.goal, entry.checking) != (goal, checking)
            ):
                # A status sampled before this stop or terminal intent cannot
                # decide what was held after it. Keep the hold and sample again.
                return
            lease_id, granted = entry.lease
            if (
                not self._current(entry.connection)
                or snapshot["agentEpoch"] != entry.connection.epoch
                or snapshot["leaseId"] != lease_id
                or snapshot["generation"] < granted
            ):
                self._lost(run_id, entry)
                return
            # The desktop summary can refer to another workspace. Only this
            # lease's outcome can prove that this run's held input was released.
            cleanup = snapshot["cleanup"]
            released = snapshot["state"] == "released" and cleanup in {"succeeded", "notRequired"}
            emergency = snapshot["reason"] in {"EMERGENCY_LOCKED", "MANUAL_TAKEOVER_CONFIRMED"}
            if emergency or entry.checking and not released:
                self._stop(run_id, entry)
            if cleanup == "failed":
                self._signal(run_id, entry, "failed", "failed")
            elif released:
                entry.confirmed = None
                if entry.stopping:
                    self._signal(run_id, entry, "cancelled", cleanup)
                else:
                    self._ordinary(run_id, entry, cleanup)
            elif (
                not entry.release_calls
                and entry.release_revision == release_revision
                and snapshot["state"] in {"active", "paused"}
            ):
                # An earlier release request may have been rejected (for example
                # a stale generation). It cannot stand in for actual cleanup.
                if entry.stopping or entry.undelivered or entry.goal is not None:
                    return (
                        "finished"
                        if entry.goal == "succeeded" and not entry.stopping
                        else "cancelled"
                    )
                # Only a sample begun after the last release completed can
                # reauthorize a submission on the original generation.
                if snapshot["generation"] == granted:
                    entry.releasing = False
        return None

    def _check_lease(self, run_id, entry, lease, goal):
        with self._condition:
            if (
                self._inputs.get(run_id) is not entry
                or entry.finished
                or entry.goal != goal
                or entry.lease != lease
            ):
                return
            checking = entry.checking
            revision = entry.release_revision
        agent = entry.connection.agent
        try:
            snapshot = agent.lease_status(lease[0], timeout=2, cancel=self._closed)
            self._live(entry.connection)
            validate_lease_snapshot(snapshot)
            self._save_outcome(run_id, entry, lease, snapshot)
            reason = self._finish_lease(run_id, entry, snapshot, goal, checking, revision)
            if reason is not None:
                # The terminal intent is durable. A racing stop can revoke this
                # grant first; the next status read decides the actual outcome.
                try:
                    agent.lease_release(
                        lease[0],
                        snapshot["generation"],
                        reason=reason,
                        timeout=2,
                        cancel=self._closed,
                    )
                except DeskWeaveError as error:
                    if error.code not in {"LEASE_EXPIRED", "RESOURCE_DENIED", "EFFECT_UNCERTAIN"}:
                        raise
        except (DeskWeaveError, OSError, ExceptionGroup) as error:
            with self._condition:
                self._read_failed(run_id, entry, error)

    def _poll(self):
        if self._closed.is_set():
            return
        self._flush_writes()
        with self._condition:
            if self._closed.is_set():
                return
            sample = []
            for run_id, entry in tuple(self._inputs.items()):
                if entry.finished or run_id in self._writes:
                    continue
                if self._current(entry.connection):
                    sample.append((run_id, entry, entry.goal, entry.refused))
                else:
                    self._lost(run_id, entry)
        if not sample:
            return
        connection = sample[0][1].connection
        agent = connection.agent
        try:
            self._live(connection)
            status = agent.emergency_status(timeout=2, cancel=self._closed)
            self._live(connection)
            if not self.observe(agent, connection.epoch, connection.session, status):
                return
        except (DeskWeaveError, OSError, ExceptionGroup) as error:
            with self._condition:
                for run_id, entry, _, _ in sample:
                    if entry.connection.same(connection):
                        self._read_failed(run_id, entry, error)
            return
        pending = []
        with self._condition:
            if not self._current(connection):
                return
            for run_id, entry, goal, refused in sample:
                if (
                    self._inputs.get(run_id) is not entry
                    or entry.finished
                    or not entry.connection.same(connection)
                    or entry.acquiring
                    or entry.ordinary_cleanup is not None
                    or entry.goal != goal
                ):
                    continue
                if entry.lease is not None:
                    if (
                        entry.stopping
                        or entry.undelivered
                        or entry.releasing
                        or entry.checking
                        or goal is not None
                    ):
                        pending.append((run_id, entry, entry.lease, goal))
                elif not entry.stopping:
                    if refused or goal is not None:
                        self._ordinary(run_id, entry, entry.registration.released_cleanup)
                    elif not entry.ready:
                        entry.ready = True
                        self._runtime.wake()
        for pending_lease in pending:
            self._check_lease(*pending_lease)

    def _read_failed(self, run_id, entry, error):
        if self._closed.is_set():
            return
        if (
            isinstance(error, DeskWeaveError)
            and error.code in {"DEADLINE_EXCEEDED", "STORAGE_ERROR"}
            and self._current(entry.connection)
        ):
            return
        self._lost(run_id, entry)

    def _serve(self):
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: (
                        self._closed.is_set()
                        or self._writes
                        or any(not entry.finished for entry in self._inputs.values())
                    )
                )
                if self._closed.is_set():
                    return
            next_poll = monotonic() + 0.2
            self._poll()
            if self.controls is not None:
                self.controls.heartbeat()
            with self._condition:
                if not self._closed.is_set():
                    self._condition.wait(max(0.001, next_poll - monotonic()))
