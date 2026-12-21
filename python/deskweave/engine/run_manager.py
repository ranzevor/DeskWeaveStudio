from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from functools import cache

from deskweave.adapters.run_leases import RunLeaseStore
from deskweave.adapters.run_lifecycle import RunLifecycleStore
from deskweave.domain.execution import TERMINAL
from deskweave.domain.platform import current_platform_tag
from deskweave.domain.settings import Settings
from deskweave.engine.actions import LOGIC_PORTS
from deskweave.engine.lease_control import LeaseControl
from deskweave.engine.run_effects import RunEffects
from deskweave.engine.run_emergency import DesktopAdmission, RunEmergency
from deskweave.engine.run_planning import RunService
from deskweave.engine.scheduler import EmergencyPreempted, Runtime
from deskweave.errors import DeskWeaveError


class _InputRequired(Exception):
    pass


@dataclass
class PendingRun:
    access: object
    detached: bool
    paused_at: float | None = None
    retry_at: float = 0.0


class RunManager:
    def __init__(
        self,
        workspace,
        *,
        clock,
        threaded=True,
        ports=LOGIC_PORTS,
        desktop_agent=lambda: None,
        wall_clock=time.time,
        read_settings=None,
    ):
        self.workspace, self.clock, self.threaded = workspace, clock, threaded
        self.ports = ports
        self.lifecycle = RunLifecycleStore(workspace)
        self._guard = threading.RLock()
        self._closed, self.busy = threading.Event(), threading.Event()
        self._known, self._pending = {}, {}
        self.runtime = Runtime(
            workspace,
            clock=clock,
            threaded=False,
            max_runs=1,
            ports=ports,
            before_tick=self._advance,
            control_handler=self._control_pending,
            signal_handler=self._signal_pending,
            signal_scope=self._known.keys(),
            on_publish=self._published,
            emergency_handler=self._emergency_pending,
            terminal_guard=lambda run, state: self.emergency.terminal_guard(run, state),
            terminal_cleanup=lambda run: self.emergency.confirmed_cleanup(run),
            draining=self._closed,
        )
        if read_settings is None:
            read_settings = Settings(current_platform_tag().partition("-")[0]).read

        def capacity():
            places = read_settings("workspace")["values"]["runtime.maxQueuedRuns"]
            # JSON Schema integers include values such as 2.0. SQLite's
            # capacity check uses an integer even for in-memory host edits.
            return self.runtime.max_runs + int(places)

        self.planner = RunService(
            workspace,
            ports=ports,
            max_unfinished=capacity,
            read_interrupt_policy=lambda: read_settings("workspace")["values"][
                "runtime.interruptPolicy"
            ],
        )
        self.emergency = RunEmergency(
            workspace.id,
            desktop_agent,
            self.runtime,
            leases=RunLeaseStore(workspace),
            draining=self._closed,
        )
        self.emergency.effects = RunEffects(self.runtime, self.emergency)
        self.control = LeaseControl(self, wall_clock)
        self.runtime.lease_control = self.emergency.controls = self.control
        self.lifecycle.pause_expiry = self.control.plans.expiry_snapshot
        self.runtime.store.pause_expiry = self.control.plans.expiry_snapshot

    def _open(self):
        if self._closed.is_set():
            raise DeskWeaveError("WORKSPACE_CLOSED", "运行服务已关闭。")

    def start(self, access, request_id, params, *, plan_provider=None, defer_input=False):
        # Input admission can leave the workspace and try again after an Agent
        # probe. Only a new, unplanned run needs to sample the setting.
        policy = cache(self.planner.read_interrupt_policy)

        def accept(ticket=None):
            def check_input():
                if ticket is None:
                    # The plan is known and the request is not a replay. Leave the
                    # workspace before reading the Agent; recheck on the write path.
                    raise _InputRequired()
                self.emergency.check(ticket, accepting=True)

            with self.workspace.budget(None, authorize=self._open):
                self._open()
                if self.threaded:
                    self.runtime.start()
                return self.planner.accept(
                    access,
                    request_id,
                    params,
                    plan_provider=plan_provider,
                    default_policy=policy,
                    check_input=check_input,
                    on_accept=lambda result: self._register(
                        result["runId"], access, params["detached"], ticket
                    ),
                )

        try:
            return accept()
        except _InputRequired:
            if defer_input:
                return DesktopAdmission(accept)
            return accept(self.emergency.capture())

    def _register(self, run_id, access, detached, ticket=None):
        with self._guard:
            if run_id not in self._known:
                entry = PendingRun(access, detached)
                with self.runtime._condition:
                    self._known[run_id] = entry
                    self._pending[run_id] = entry
                self.emergency.register(run_id, ticket, access.revalidate)
                self.busy.set()
        self.runtime.wake()

    def _remove(self, run_id):
        with self._guard:
            self.control.end_pause(run_id)
            self.emergency.remove(run_id)
            with self.runtime._condition:
                self.runtime.forget_emergency(run_id)
                self.runtime._signals.pop(run_id, None)
                self._known.pop(run_id, None)
            self._pending.pop(run_id, None)
            if not self._known:
                self.busy.clear()

    def _published(self, change):
        run = change.run
        if run.state in TERMINAL:
            self._remove(run.id)
        else:
            with self._guard:
                self._pending.pop(run.id, None)

    def _emergency_pending(self, run_id, state, cleanup):
        with self._guard:
            if run_id not in self._pending:
                return False
        row = self.lifecycle.read(run_id)
        if row["state"] in TERMINAL:
            self._remove(run_id)
            return False
        self.lifecycle.transition(
            run_id,
            state,
            row["control_version"],
            system=True,
            cleanup=cleanup,
            checkpoint=lambda: self.runtime.check_cleanup(run_id, state, cleanup),
        )
        if state in TERMINAL:
            self._remove(run_id)
        return True

    def _pending_cleanup(self, run_id, state, wait):
        if wait:
            return "pending"
        return self.emergency.confirmed_cleanup(run_id) if state in TERMINAL else None

    def _finish_pending(self, run_id, state, *, error=None):
        row = self.lifecycle.read(run_id)
        if row["state"] in TERMINAL:
            self._remove(run_id)
            return self.lifecycle.response(row)
        with self.runtime.terminal_transition(run_id, state) as wait:
            return self.lifecycle.transition(
                run_id,
                "stopping" if wait else state,
                row["control_version"],
                system=True,
                error=error,
                cleanup=self._pending_cleanup(run_id, state, wait),
                checkpoint=lambda: self.runtime._check_ordinary(run_id),
                on_commit=None if wait else lambda _result: self._remove(run_id),
            )

    def _advance(self):
        if self._closed.is_set():
            return False
        with self._guard:
            pending = tuple(self._pending.items())
        now = self.clock()
        for run_id, entry in pending:
            if (
                now < entry.retry_at
                or self.runtime.emergency_for(run_id) is not None
                or run_id in self.runtime._operating
                or self.emergency.waiting(run_id)
            ):
                continue
            try:
                try:
                    entry.access.revalidate()
                except DeskWeaveError:
                    self._finish_pending(run_id, "cancelled", error={"code": "ACCESS_DENIED"})
                    return True
                if entry.paused_at is not None:
                    if now - entry.paused_at >= 1800:
                        self._finish_pending(run_id, "cancelled", error={"code": "TIMEOUT"})
                        return True
                    continue
                if self.runtime._active:
                    continue
                try:
                    self.runtime.attach(run_id, entry.access)
                except DeskWeaveError as error:
                    if (
                        isinstance(error, EmergencyPreempted)
                        or self.runtime.emergency_for(run_id) is not None
                    ):
                        continue
                    state = "cancelled" if error.code == "ACCESS_DENIED" else "failed"
                    self._finish_pending(run_id, state, error={"code": error.code})
                return True
            except EmergencyPreempted:
                continue
            except (OSError, sqlite3.Error):
                entry.retry_at = self.clock() + 0.1
        return False

    def _control_pending(self, run_id, command, expected, access, receipt, *, desktop=None):
        row = self.lifecycle.read(run_id)
        if type(expected) is not int or row["control_version"] != expected:
            raise DeskWeaveError("REVISION_CONFLICT", "运行控制版本已变化。")
        if row["state"] in TERMINAL:
            if command != "stop":
                raise DeskWeaveError("INVALID_ARGUMENT", "运行已经结束。")
            return self.lifecycle.transition(
                run_id, row["state"], expected, access=access, receipt=receipt
            )
        with self._guard:
            entry = self._pending.get(run_id)
        if entry is None:
            raise DeskWeaveError("INVALID_ARGUMENT", "运行尚未进入当前调度队列。")

        def retention():
            self.runtime._check_ordinary(run_id)
            if desktop is not None:
                desktop.check()
            resumed = None if desktop is None else desktop.resumed_at
            until = self.clock() if resumed is None else resumed
            if (
                command != "stop"
                and entry.paused_at is not None
                and until - entry.paused_at >= 1800
            ):
                raise DeskWeaveError("TIMEOUT", "运行暂停期限已届满。")

        if command == "resume" and row["state"] != "paused":
            raise DeskWeaveError("INVALID_ARGUMENT", "运行未暂停。")
        if command == "resume":
            entry.access.check_snapshot(self.runtime.runs.read(run_id)["snapshot"])
        state = {"pause": "paused", "resume": "queued", "stop": "cancelled"}[command]
        if desktop is not None and desktop.pause is not None:
            state = "paused"

        def publish(result):
            if desktop is not None:
                desktop.committed = True
            if result["state"] in TERMINAL:
                self._remove(run_id)
            elif result["state"] == "paused":
                if entry.paused_at is None or command == "resume":
                    frozen = None if desktop is None else desktop.frozen_at
                    entry.paused_at = self.clock() if frozen is None else frozen
            else:
                entry.paused_at = None
            self.runtime.wake()

        try:
            retention()
            with self.runtime.terminal_transition(run_id, state) as wait:
                return self.lifecycle.transition(
                    run_id,
                    "stopping" if wait else state,
                    expected,
                    access=access,
                    receipt=receipt,
                    cleanup=self._pending_cleanup(run_id, state, wait),
                    on_commit=publish,
                    system=access is None,
                    pause=None if desktop is None else desktop.pause,
                    checkpoint=retention,
                )
        except DeskWeaveError as error:
            if error.code == "TIMEOUT":
                self._finish_pending(run_id, "cancelled", error={"code": "TIMEOUT"})
            raise

    def _signal_pending(self, run_id, command):
        with self._guard:
            entry = self._pending.get(run_id)
        if entry is None:
            return
        if command == "stop":
            self._finish_pending(run_id, "cancelled", error={"code": "CANCELLED"})
        elif entry.paused_at is None:
            row = self.lifecycle.read(run_id)
            self.lifecycle.transition(
                run_id,
                "paused",
                row["control_version"],
                system=True,
                checkpoint=lambda: self.runtime._check_ordinary(run_id),
                on_commit=lambda _result: setattr(entry, "paused_at", self.clock()),
            )

    def has_owned_work(self, client_id):
        with self._guard:
            return any(entry.access.client_id == client_id for entry in self._known.values())

    def client_exited(self, client_id):
        with self._guard:
            selected = [
                key
                for key, entry in self._known.items()
                if entry.access.client_id == client_id and not entry.detached
            ]
        self.runtime._enqueue_signals(selected, "pause")

    def revoke_client(self, client_id, authorization_version=None):
        with self._guard:
            selected = [
                key
                for key, entry in self._known.items()
                if entry.access.client_id == client_id
                and (
                    authorization_version is None
                    or entry.access.authorization_version == authorization_version
                )
            ]
            self.emergency.revoke(selected)
        self.runtime._enqueue_signals(selected, "stop")

    def begin_close(self):
        """Stop scheduler and lease admission before any blocking cleanup."""
        self._closed.set()

    def close(self):
        self.begin_close()
        # A receipt writer may still need the scheduler lock taken by runtime.close().
        self.emergency.join_effects()
        errors = []
        try:
            self.runtime.close(stop_observer=self.emergency.close)
        except BaseException as error:
            errors.append(error)
        with self._guard:
            pending = tuple(self._pending)
        for run_id in pending:
            try:
                outcome = self.runtime.emergency_for(run_id)
                if outcome is None:
                    self._finish_pending(run_id, "cancelled", error={"code": "CANCELLED"})
                else:
                    if outcome[0] == "stopping":
                        outcome = "interrupted", "pending"
                    self._emergency_pending(run_id, *outcome)
            except BaseException as error:
                errors.append(error)
        if errors:
            raise BaseExceptionGroup("运行服务收尾失败。", errors)
