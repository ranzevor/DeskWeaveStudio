from __future__ import annotations

import heapq
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from dataclasses import replace

from deskweave.adapters.execution import Change, ExecutionStore
from deskweave.adapters.run_effects import RunEffectStore
from deskweave.adapters.runs import RunStore
from deskweave.domain.execution import TERMINAL, Frame, Run, bind_effects, compile_workflow
from deskweave.domain.frozen import Value
from deskweave.domain.runs import run_permissions
from deskweave.domain.start_scope import program_use, start_scope
from deskweave.engine.actions import LOGIC_PORTS
from deskweave.engine.execution import Kernel, fault
from deskweave.errors import DeskWeaveError
from deskweave.json import digest


class YieldStep(Exception):
    pass


class BudgetExpired(Exception):
    pass


class CallBudgetExpired(Exception):
    pass


class LoopBudgetExpired(Exception):
    def __init__(self, owner: str):
        super().__init__(owner)
        self.owner = owner


class PauseExpired(Exception):
    pass


class EmergencyPreempted(DeskWeaveError):
    def __init__(self):
        super().__init__("REVISION_CONFLICT", "正在核对运行的输入租约或清理状态。")


class Runtime:
    def __init__(
        self,
        workspace,
        *,
        clock=time.monotonic,
        threaded=True,
        max_runs=17,
        ports=LOGIC_PORTS,
        before_tick=None,
        control_handler=None,
        on_publish=None,
        signal_handler=None,
        signal_scope=None,
        emergency_handler=None,
        terminal_guard=None,
        terminal_cleanup=lambda run: None,
        draining=None,
    ):
        self.workspace, self.clock, self.max_runs = workspace, clock, max_runs
        self.ports = ports
        self.signal_handler = signal_handler
        self._signal_scope = signal_scope
        self.emergency_handler = emergency_handler
        self.terminal_guard = terminal_guard
        self.terminal_cleanup = terminal_cleanup
        self.before_tick, self.control_handler, self.on_publish = (
            before_tick,
            control_handler,
            on_publish,
        )
        self.store, self.runs = ExecutionStore(workspace), RunStore(workspace)
        self._condition = threading.Condition()
        self._step_lock = threading.RLock()
        self._active = {}
        self._ready, self._queued = deque(), set()
        self._timers, self._heap, self._timer_seq = {}, [], 0
        self._waiters, self._waiting_on = defaultdict(set), {}
        self._commands, self._faults = [], {}
        self._signals = {}
        self._interrupts = {}
        self._operating = {}
        self._unsettled_resumes = {}
        self.lease_control = None
        self.text_inputs = None
        self._input_permits = {}
        self._released_inputs = {}
        self.effect_store = RunEffectStore(workspace, self.effect_version)
        self._emergencies = {}
        self._emergency_queue = {}
        self._cleanup_goals = {}
        self._lease_holds = set()
        self._closing = False
        self._draining = draining or threading.Event()
        self._thread = None
        self.kernel = Kernel(self.store, self._checkpoint, ports)
        self._executing = None
        self._executing_frame = None
        self._attempted = None
        if threaded:
            self.start()

    def start(self):
        with self._condition:
            if self._closing or self._draining.is_set():
                raise DeskWeaveError("WORKSPACE_CLOSED", "执行器已关闭。")
            if self._thread is None:
                thread = threading.Thread(target=self._serve, name="deskweave-runtime", daemon=True)
                thread.start()
                self._thread = thread

    def wake(self):
        with self._condition:
            self._condition.notify()

    @contextmanager
    def effect_update(self, budget=None):
        # Serialize data-version allocation with step publication. This lock
        # must never be held by a caller while waiting on the desktop.
        if budget is not None:
            budget.acquire(self._step_lock)
        elif not self._step_lock.acquire(timeout=2):
            raise DeskWeaveError(
                "STORAGE_ERROR", "运行仍在提交，输入段回执尚未写入。", retry="afterQuery"
            )
        try:
            yield
        finally:
            self._step_lock.release()

    def effect_version(self, run_id, version):
        run = self._active.get(run_id)
        if run is not None and version is not None:
            run.data_version = version

    def released_input(self, run_id):
        # close() can join the observer under the step lock. The observer
        # only queues work here and never waits for the scheduler to commit.
        with self._condition:
            self._released_inputs[run_id] = 0.0
            self._condition.notify()

    def _finish_released(self, now):
        with self._condition:
            run_id = next(
                (
                    key
                    for key, due in self._released_inputs.items()
                    if due <= now and key not in self._faults
                ),
                None,
            )
            if run_id is None:
                return False
            del self._released_inputs[run_id]
        # A terminal transition already closed all in-flight effects atomically.
        if run_id not in self._active:
            return False
        self._attempted = run_id
        try:
            version = self.effect_store.finish_released(run_id)
        except Exception as error:
            with self._condition:
                self._released_inputs[run_id] = time.monotonic() + 0.1
            if isinstance(error, DeskWeaveError) and error.code == "STORAGE_ERROR":
                # Keep checking budgets and scheduling other work between retries.
                return False
            raise
        self.effect_version(run_id, version)
        return version is not None

    @contextmanager
    def checked_input(self, checkpoint, *, condition=None):
        # A host callback can re-enter the runtime. Sample it outside the
        # condition and repeat after every wait, never while holding the lock.
        gate = self._condition if condition is None else condition
        while True:
            checkpoint()
            if gate.acquire(blocking=False):
                break
            if gate.acquire(timeout=0.01):
                gate.release()
        try:
            yield
        finally:
            gate.release()

    def input_permit(self, run_id):
        """Recheck a running step without waiting on it under the transport send lock."""
        run = self._active.get(run_id)
        if run is None or run.state != "running" or run_id in self._faults:
            raise DeskWeaveError("RESOURCE_DENIED", "只有正在执行的运行才能派发输入段。")
        with self._condition:
            permit = self._input_permits.setdefault(run_id, object())

        def check(checkpoint=None):
            with self._condition if checkpoint is None else self.checked_input(checkpoint):
                if run.active(self.clock()) >= run.plan["limits"]["activeMs"] / 1000:
                    raise DeskWeaveError(
                        "LIMIT_EXCEEDED", "运行主动时间已耗尽，不能派发新的输入段。"
                    )
                if (
                    self._draining.is_set()
                    or self._closing
                    or self._input_permits.get(run_id) is not permit
                    or run_id in self._operating
                    or run_id in self._signals
                    or run_id in self._interrupts.values()
                    or run_id in self._emergencies
                    or run_id in self._lease_holds
                    or run_id in self._faults
                ):
                    raise DeskWeaveError("RESOURCE_DENIED", "输入段等待派发期间运行状态已变化。")

        check()
        return check

    def hold_for_lease(self, run_id, held):
        with self._condition:
            if held:
                if self._closing or run_id in self._emergencies or run_id in self._lease_holds:
                    return
                if len(self._lease_holds) >= 64:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "等待租约核验的运行数量超过限制。")
                self._lease_holds.add(run_id)
            else:
                self._lease_holds.discard(run_id)
            self._condition.notify()

    def held_for_lease(self, run_id):
        with self._condition:
            return run_id in self._lease_holds

    @contextmanager
    def terminal_transition(self, run_id, state):
        if self.terminal_guard is None or self._closing or state not in TERMINAL:
            yield False
            return
        self._check_ordinary(run_id)
        with self.terminal_guard(run_id, state) as wait:
            yield wait
            if wait:
                # 先提交 stopping 和本步产出，再允许观察者确认原终态。
                with self._condition:
                    if run_id not in self._emergencies:
                        self._lease_holds.discard(run_id)
                        self._signals.pop(run_id, None)
                        self._cleanup_goals[run_id] = state
                        self._emergencies[run_id] = "stopping", "pending"

    def finish_cleanup(self, run_id, state, cleanup):
        if state not in {"succeeded", "failed", "cancelled"} or cleanup not in {
            "succeeded",
            "notRequired",
        }:
            raise ValueError("正常结束的运行需要确认输入清理结果。")
        with self._condition:
            if (
                self._closing
                or self._cleanup_goals.get(run_id) != state
                or self._emergencies.get(run_id) != ("stopping", "pending")
            ):
                return
            self._emergencies[run_id] = state, cleanup
            self._emergency_queue[run_id] = 0.0
            self._condition.notify()

    def emergency(self, run_id, state, cleanup):
        if (state, cleanup) not in {
            ("stopping", "pending"),
            ("cancelled", "succeeded"),
            ("cancelled", "notRequired"),
            ("failed", "failed"),
            ("interrupted", "pending"),
        }:
            raise ValueError("急停状态与清理结果不匹配。")
        with self._condition:
            if self._closing:
                return
            self._lease_holds.discard(run_id)
            ordinary = self._cleanup_goals.pop(run_id, None)
            prior = self._emergencies.get(run_id)
            if prior == (state, cleanup) or (ordinary is None and prior and prior[0] in TERMINAL):
                return
            if prior is None and len(self._emergencies) >= 64:
                raise DeskWeaveError("LIMIT_EXCEEDED", "运行急停信号数量超过限制。")
            self._signals.pop(run_id, None)
            self._emergencies[run_id] = state, cleanup
            self._emergency_queue[run_id] = 0.0
            self._condition.notify()

    def emergency_for(self, run_id):
        with self._condition:
            return self._emergencies.get(run_id)

    def forget_emergency(self, run_id):
        with self._condition:
            self._input_permits.pop(run_id, None)
            self._released_inputs.pop(run_id, None)
            self._unsettled_resumes.pop(run_id, None)
            self._emergencies.pop(run_id, None)
            self._emergency_queue.pop(run_id, None)
            self._cleanup_goals.pop(run_id, None)
            self._lease_holds.discard(run_id)

    def _check_ordinary(self, run_id):
        with self._condition:
            if run_id in self._emergencies or run_id in self._lease_holds:
                raise EmergencyPreempted()

    def check_cleanup(self, run_id, state, cleanup, *, ordinary=None):
        with self._condition:
            if state not in TERMINAL:
                return
            current = self._emergencies.get(run_id)
            if (
                self._closing
                and (state, cleanup) == ("interrupted", "pending")
                and current in {None, ("stopping", "pending")}
            ):
                return
            if current != (state, cleanup) or (
                ordinary is not None and ordinary != (run_id in self._cleanup_goals)
            ):
                raise EmergencyPreempted()

    def _continuation(self, run):
        with self._condition:
            operation = self._operating.get(run.id)
            if (
                run.state == "paused"
                and operation is not None
                and operation.command == "resume"
                and operation.version == run.control_version
            ):
                return operation.resumed_at, operation.frozen_at
            pending = self._unsettled_resumes.get(run.id)
            if pending is not None and run.state == "paused" and pending[0] == run.control_version:
                return pending[1], pending[2]
        return None, None

    def _charge_continuation(self, before, change, now):
        # While lease.resume drives the remaining events the durable state is
        # still paused. A preempting stop must account for this active interval.
        if change.run.state in TERMINAL or change.run.state == "stopping":
            start, frozen = self._continuation(before)
            if start is not None:
                change.run.paused_total = before.paused_total + start - before.paused_at
                change.run.paused_at = now if frozen is None else frozen

    def _commit(self, before, change, now, *, checkpoint=None, **options):
        self._charge_continuation(before, change, now)
        if change.run.state != before.state:
            # Invalidate queued writes also on a fast pause followed by resume.
            with self._condition:
                self._input_permits.pop(before.id, None)

        def check():
            if checkpoint is not None:
                checkpoint()
            self._check_ordinary(before.id)

        try:
            with self.terminal_transition(before.id, change.run.state) as wait:
                if wait:
                    change.run.state = "stopping"
                    change.cleanup = "pending"
                    if change.run.paused_at is None:
                        change.run.paused_at = now
                elif change.run.state in TERMINAL and change.cleanup is None:
                    change.cleanup = self.terminal_cleanup(before.id)
                return self.store.commit(before, change, now, checkpoint=check, **options)
        except EmergencyPreempted:
            if self._executing_frame is not None:
                self._enqueue(before.id, self._executing_frame.id)
            raise

    def _stop_for_emergency(self, run, state, cleanup):
        now = self.clock()
        with self._condition:
            ordinary = self._cleanup_goals.get(run.id) == state

        def check():
            self.check_cleanup(run.id, state, cleanup, ordinary=ordinary)

        check()
        if state == "stopping":
            if run.state == state:
                return
            change = Change(
                replace(
                    run,
                    state=state,
                    paused_at=run.paused_at if run.paused_at is not None else now,
                    control_version=run.control_version + 1,
                )
            )
        else:
            if ordinary:
                error = run.error
            elif state == "failed":
                error = fault("INPUT_RELEASE_FAILED", "急停输入释放失败。")
            elif state == "interrupted":
                error = fault("INTERRUPTED", "急停输入清理结果未确认。")
            else:
                error = fault("CANCELLED", "运行已急停。")
            if run.state == "stopping" and not run.frames:
                # 根调用和输出已提交，清理结果只改变运行状态。
                change = Change(
                    replace(run, state=state, error=error, control_version=run.control_version + 1)
                )
            else:
                if ordinary or state == "succeeded":
                    raise DeskWeaveError("REVISION_CONFLICT", "运行仍有未结束的调用。")
                # interrupted 仅用于运行，仍在执行的调用按取消收拢。
                frame_state = "cancelled" if state == "interrupted" else state
                change = self.kernel.terminate(run, frame_state, error)
                change.run.state = state
        change.system = True
        change.cleanup = cleanup
        self._charge_continuation(run, change, now)
        self.store.commit(run, change, now, checkpoint=check)
        self._active[run.id] = change.run
        self._faults.pop(run.id, None)
        self._publish(change, all_frames=True)

    def _apply_emergency(self, run_id, outcome):
        self._attempted = run_id
        run = self._active.get(run_id)
        if run is not None:
            self._stop_for_emergency(run, *outcome)
            handled = True
        else:
            handled = self.emergency_handler is not None and self.emergency_handler(
                run_id, *outcome
            )
        with self._condition:
            if not handled or outcome[0] in TERMINAL:
                self.forget_emergency(run_id)
            elif self._emergencies.get(run_id) == outcome:
                # 保留 stopping，直到同一运行的清理终态到达。
                self._emergency_queue.pop(run_id, None)

    def signal(self, run_id, command):
        self._enqueue_signals((run_id,), command)

    def _enqueue_signals(self, run_ids, command):
        if command not in {"pause", "stop"}:
            raise ValueError("运行生命周期信号无效。")
        with self._condition:
            if self._closing:
                return
            queued = False
            for run_id in run_ids:
                if run_id in self._emergencies:
                    continue
                if self._signal_scope is not None:
                    # The manager changes admitted keys under this same condition.
                    if run_id not in self._signal_scope:
                        continue
                elif run_id not in self._signals and len(self._signals) >= 64:
                    raise DeskWeaveError("LIMIT_EXCEEDED", "运行生命周期信号数量超过限制。")
                self._input_permits.pop(run_id, None)
                if self._signals.get(run_id) != "stop":
                    self._signals[run_id] = command
                queued = True
            if queued:
                self._condition.notify()

    def _can_control(self, run_id, command):
        operation = self._operating.get(run_id)
        return (
            operation is None
            or command == "stop"
            or (command == "pause" and operation.interruptible())
        )

    def _signal(self, run_id, command):
        self._attempted = run_id
        run = self._active.get(run_id)
        if command == "pause" and self.lease_control is not None:
            # Use the same native boundary on loss of an interactive client.
            if self.lease_control.registered(run_id):
                row = self.lease_control.manager.lifecycle.read(run_id)
                with self._condition:
                    if self._signals.get(run_id) != command:
                        return True
                    if row["state"] not in {"running", "preparing", "queued"} and not (
                        run_id in self._operating and self._can_control(run_id, command)
                    ):
                        self._signals.pop(run_id)
                        return True
                # Keep the signal through validation and the native reply.
                return self._command(
                    (run_id, "pause", row["control_version"], None, None, None, None)
                )
        if run is None:
            if self.signal_handler is not None:
                self.signal_handler(run_id, command)
        elif command == "stop":
            self._system_stop(run, self.clock(), "cancelled", fault("CANCELLED", "运行已停止。"))
        elif run.state != "paused":
            change = Change(
                replace(
                    run,
                    state="paused",
                    paused_at=self.clock(),
                    control_version=run.control_version + 1,
                ),
                system=True,
            )
            self._commit(run, change, self.clock())
            self._active[run_id] = change.run
            self._publish(change, all_frames=True)
        with self._condition:
            if self._signals.get(run_id) == command:
                del self._signals[run_id]

    @property
    def supported_actions(self):
        return self.ports.actions

    @staticmethod
    def _check_loop_budget(run, frame, active):
        if frame.loop_timeout is None:
            return
        deadline, owner_id, child_id = frame.loop_timeout
        if active < deadline or frame.deadline <= deadline:
            return
        owner = run.frames.get(owner_id)
        if (
            owner is not None
            and owner.state == "joining"
            and owner.phase.get("kind") == "loop"
            and owner.phase.get("child") == child_id
            and child_id in run.frames
        ):
            raise LoopBudgetExpired(owner_id)

    def _checkpoint(self):
        run = self._executing
        if run is None:
            return
        run.access.revalidate()
        if run.active(self.clock()) >= run.plan["limits"]["activeMs"] / 1000:
            raise BudgetExpired()
        if self._executing_frame is not None:
            active = run.active(self.clock())
            self._check_loop_budget(run, self._executing_frame, active)
            if active >= self._executing_frame.deadline:
                raise CallBudgetExpired()
        with self._condition:
            if (
                self._closing
                or self._draining.is_set()
                or run.id in self._emergencies
                or run.id in self._lease_holds
                or run.id in self._signals
                or run.id in self._interrupts.values()
            ):
                raise YieldStep()

    def attach(self, run_id, access):
        with self._step_lock:
            if self._closing or self._draining.is_set():
                raise DeskWeaveError("WORKSPACE_CLOSED", "执行器已关闭。")
            if run_id in self._active:
                access.check_snapshot(self._active[run_id].plan)
                return self.store.snapshot(run_id)
            if len(self._active) >= self.max_runs:
                raise DeskWeaveError("LIMIT_EXCEEDED", "执行器活动运行数量超过限制。")
            self._check_ordinary(run_id)
            stored = self.runs.read(run_id)
            plan = stored["snapshot"]
            access.check_snapshot(plan)
            if stored["state"] != "queued":
                raise DeskWeaveError("INVALID_ARGUMENT", "运行已启动或已结束。")
            if (
                sum(
                    int(item["definitionLength"]) + int(item["dependenciesLength"])
                    for item in plan["workflows"]
                )
                > 67_108_864
            ):
                raise DeskWeaveError("LIMIT_EXCEEDED", "运行定义总大小超过 64MiB。")
            programs, bindings, uses = {}, {}, {}
            selected = plan["formatVersion"] == "1.1"

            def authorize():
                access.revalidate()
                self._check_ordinary(run_id)

            with self.workspace.budget(None, authorize=authorize):
                for reference in plan["workflows"]:
                    key = reference["workflowId"], reference["revision"]
                    record = self.workspace.read(*key)
                    if (
                        record["definitionHash"] != reference["definitionHash"]
                        or digest(record["dependencies"], checkpoint=self.workspace.check_deadline)
                        != reference["dependenciesHash"]
                    ):
                        raise DeskWeaveError("DEPENDENCY_MISMATCH", "流程版本或固定依赖已变化。")
                    program = compile_workflow(record["definition"], self.workspace.check_deadline)
                    if selected:
                        uses[key[1]] = program_use(
                            record["definition"],
                            record["dependencies"],
                            entry=plan["root"]["entry"]
                            if key[1] == plan["root"]["revision"]
                            else None,
                            checkpoint=self.workspace.check_deadline,
                        )
                    elif any(
                        node["action"] not in self.supported_actions
                        for node in program.nodes.values()
                    ):
                        raise DeskWeaveError("METHOD_UNAVAILABLE", "执行器不支持此流程中的动作。")
                    programs[key], bindings[key] = program, record["dependencies"]
                if selected:
                    scope = start_scope(
                        plan["root"]["revision"], uses, checkpoint=self.workspace.check_deadline
                    )
                    if not scope.actions <= self.supported_actions or scope.location_actions:
                        raise DeskWeaveError("METHOD_UNAVAILABLE", "执行器不支持指定入口中的动作。")
                    if (
                        not scope.actions
                        or scope.incompatible
                        or not scope.targets <= plan["targets"].keys()
                        or set(plan["requiredPermissions"])
                        != run_permissions(scope.actions, has_assets=bool(plan["assets"]))
                    ):
                        raise DeskWeaveError("DEPENDENCY_MISMATCH", "指定入口与运行计划不一致。")
                bind_effects(programs, bindings, self.workspace.check_deadline)
            plan["_bindings"] = bindings
            plan["_assets"] = {item["assetVersion"]: item for item in plan["assets"]}
            state = plan["initialState"]
            inputs = Value.build(
                {
                    name: Value.freeze(value)
                    .marked(name in state["sensitiveInputs"])
                    .declared(
                        programs[(plan["root"]["workflowId"], plan["root"]["revision"])].definition[
                            "parameters"
                        ][name]["type"]
                    )
                    for name, value in state["inputs"].items()
                }
            )
            root = Frame(
                stored["rootFrameId"],
                None,
                (plan["root"]["workflowId"], plan["root"]["revision"]),
                plan["root"]["entry"],
                inputs=inputs,
                variables=Value.freeze(state["variables"]),
                depth_limit=plan["limits"]["callDepth"],
                deadline=plan["limits"]["activeMs"] / 1000,
                targets={
                    name: (token, plan["targetKinds"][name])
                    for name, token in plan["targets"].items()
                },
            )
            now = self.clock()
            before = Run(
                run_id,
                root.id,
                plan,
                programs,
                access,
                {},
                Value.freeze(state["runVariables"]),
                0,
                "queued",
                stored["controlVersion"],
                stored["dataVersion"],
                int(stored["lastSeq"]),
                0,
                now,
            )
            change = Change(
                replace(before, state="preparing", control_version=before.control_version + 1)
            )
            change.frames[root.id] = root
            for scope, values in (
                ("inputs", root.inputs),
                ("local", root.variables),
                ("shared", before.shared),
            ):
                for name, value in values.data.items():
                    change.value("" if scope == "shared" else root.id, scope, name, value)
            change.ready.add(root.id)
            self._commit(before, change, now, initial=True)
            self._active[run_id] = change.run
            self._publish(change)
            return self.store.snapshot(run_id)

    def control(
        self, run_id, command, expected_control_version, *, access, receipt=None, resume=None
    ):
        if command not in {"pause", "resume", "stop"}:
            raise DeskWeaveError("INVALID_ARGUMENT", "运行控制操作无效。")
        future = Future()
        with self.workspace.serialized(), self._condition:
            if self._closing or self._draining.is_set():
                future.set_exception(DeskWeaveError("WORKSPACE_CLOSED", "执行器已关闭。"))
            elif len(self._commands) + len(self._operating) >= 64:
                future.set_exception(DeskWeaveError("LIMIT_EXCEEDED", "控制请求数量超过限制。"))
            else:
                self._commands.append(
                    (run_id, command, expected_control_version, future, access, receipt, resume)
                )
                if command in {"pause", "stop"}:
                    # Dequeueing starts validation. Keep blocking queued input
                    # until the control has either committed or been refused.
                    self._interrupts[future] = run_id
                self._condition.notify()
        return future

    def _active_deadline(self, run):
        limit = run.plan["limits"]["activeMs"] / 1000
        operation = self._operating.get(run.id)
        if (
            run.state == "paused"
            and operation is not None
            and operation.command == "resume"
            and operation.version == run.control_version
        ):
            return min(limit, operation.input_deadline)
        return limit

    def _check_pause_retention(self, run, resumed_at=None, frozen=None, *, deadline=float("inf")):
        now = self.clock()
        active = run.active(now)
        if run.state == "paused":
            until = now if resumed_at is None else resumed_at
            if until - run.paused_at >= 1800:
                raise PauseExpired()
            active += max(0, (now if frozen is None else frozen) - until)
        left = min(self._active_deadline(run), deadline) - active
        if left <= 0:
            raise BudgetExpired()
        return left

    def _join_queued_pause(self, change):
        run_id = change.run_id
        with self._condition:
            if (
                run_id in self._emergencies
                or self._signals.get(run_id) == "stop"
                or self._closing
                or self._draining.is_set()
            ):
                return
            queued = [cmd for cmd in self._commands if cmd[:2] == (run_id, "pause")]
        for cmd in queued:
            with self._condition:
                if cmd not in self._commands:
                    continue
                self._commands.remove(cmd)
            # Reject stale, cancelled and unauthorized requests as in a normal
            # tick. Only an admitted pause can join the in-flight continuation.
            dispatch = self._command(cmd)
            if change.join is not None:
                return dispatch
        with self._condition:
            client_exit = self._signals.get(run_id) == "pause"
        if client_exit:
            return self._command((run_id, "pause", change.version, None, None, None, None))

    def _finish_control(self, item, change, problem):
        run_id = item[0]
        dispatch = None
        # An admitted control holds the workspace until it is queued. Take the
        # same lock before sampling the queue and keep it through publication.
        # Native calls themselves run outside both locks.
        with self._step_lock, self.workspace.serialized():
            # Check authority, replay and version before preempting a continuation.
            with self._condition:
                stops = [cmd for cmd in self._commands if cmd[:2] == (run_id, "stop")]
                self._commands[:] = [cmd for cmd in self._commands if cmd[:2] != (run_id, "stop")]
            for stop in stops:
                self._command(stop)
            if problem is None and change.interruptible():
                dispatch = self._join_queued_pause(change)
            if change.join is not None:
                join = change.join
                joined = join.receive(item, change, problem)
                if joined is not None:
                    item, change, problem = joined
                    self._command(item, change, problem)
                    join.finish()
            else:
                self._command(item, change, problem)
        if callable(dispatch):
            dispatch()

    def _command(self, item, change=None, failure=None):
        run_id, command, expected, future, access, receipt, selection = item
        initial = change is None
        deferred = False
        committed = False
        result = None
        error = None
        try:
            if initial and future is not None and not future.set_running_or_notify_cancel():
                return True
            if failure is not None:
                raise failure
            if access is not None:
                self.store.check_access(run_id, access, "run.control")
            if receipt is not None and not (change is not None and change.verified_pair):
                with self.workspace.transaction(authorize=receipt.check) as connection:
                    replay = receipt.replay(connection, self.workspace.check_deadline)
                if replay is not None:
                    result = replay
                    return True
            self._check_ordinary(run_id)
            if initial and command != "stop" and self.lease_control is not None:
                if command == "pause" and run_id in self._operating:
                    followup = self.lease_control.interrupt(
                        self._operating[run_id], item, self._finish_control
                    )
                    deferred = True
                    return followup
                change = self.lease_control.begin(run_id, command, expected, receipt, selection)
                if change is not None and change.entry is not None:
                    with self._condition:
                        self._operating[run_id] = change
                        self._input_permits.pop(run_id, None)

                    def finish(problem):
                        self._finish_control(item, change, problem)

                    followup = self.lease_control.dispatch(change, finish)
                    deferred = True
                    return followup

            if change is not None:
                change.check()
            result = self._apply_command(item, change)
            committed = True
        except BudgetExpired:
            try:
                active = self._active.get(run_id)
                if active is not None and active.state in {"paused", "running"}:
                    self._system_stop(
                        active,
                        self.clock(),
                        "failed",
                        fault("LIMIT_EXCEEDED", "运行执行预算已耗尽。"),
                    )
            except Exception as stopping:
                error = stopping
            else:
                error = DeskWeaveError("LIMIT_EXCEEDED", "运行主动时间已耗尽。")
        except PauseExpired:
            try:
                self._system_stop(
                    self._active[run_id],
                    self.clock(),
                    "cancelled",
                    fault("TIMEOUT", "运行暂停时间超过限制。"),
                )
            except Exception as stopping:
                error = stopping
            else:
                error = DeskWeaveError("TIMEOUT", "运行暂停期限已届满。")
        except Exception as problem:
            error = problem
        finally:
            if not deferred:
                if change is not None:
                    committed = committed or change.committed
                    if committed and change.verified_pair and error is None:
                        try:
                            if receipt is not None:
                                receipt.check()
                            error = change.join.resume_reply[1]
                        except Exception as problem:
                            error = problem
                    change.finish(committed)
                    if not committed:
                        try:
                            change.record_refusal(error)
                        except Exception as problem:
                            error = problem
                with self._condition:
                    if change is not None:
                        active = self._active.get(run_id)
                        if (
                            not committed
                            and change.submitted
                            and change.resumed_at is not None
                            and active is not None
                            and active.state == "paused"
                            and active.control_version == expected
                            and (self._signals.get(run_id) == "stop" or run_id in self._emergencies)
                        ):
                            # The control transaction rolled back after a native
                            # continuation. Carry only its clock into cleanup.
                            self._unsettled_resumes[run_id] = (
                                expected,
                                change.resumed_at,
                                change.frozen_at,
                            )
                        self._operating.pop(run_id, None)
                    self._interrupts.pop(future, None)
                    if future is None and self._signals.get(run_id) == command:
                        del self._signals[run_id]
                    self._condition.notify_all()
                if future is None:
                    # Client exit cannot leave unattended input active.
                    if error is not None and not committed:
                        self.signal(run_id, "stop")
                elif not future.cancelled():
                    if error is None:
                        future.set_result(result)
                    else:
                        future.set_exception(error)
        return True

    def _apply_command(self, item, desktop):
        run_id, command, expected, _future, access, receipt, _selection = item
        if desktop is not None and desktop.join is not None:
            receipt = desktop.join.receipt(receipt)
        run = self._active.get(run_id)
        if run is None and self.control_handler is not None:
            extra = {} if desktop is None else {"desktop": desktop}
            return self.control_handler(run_id, command, expected, access, receipt, **extra)
        if run is None:
            raise DeskWeaveError("INVALID_ARGUMENT", "运行已结束或尚未接入执行器。")
        if command == "resume":
            run.access.check_snapshot(run.plan)
        resumed_at = None if desktop is None else desktop.resumed_at
        frozen = None if desktop is None else desktop.frozen_at
        if command != "stop":
            self._check_pause_retention(run, resumed_at, frozen)
        if type(expected) is not int or expected != run.control_version:
            raise DeskWeaveError("REVISION_CONFLICT", "运行控制版本已变化。")
        now = self.clock()
        if command == "stop":
            change = self.kernel.terminate(run, "cancelled")
        elif command == "pause":
            if run.state == "paused":

                def authorize():
                    if receipt is not None:
                        receipt.check()
                    elif access is not None:
                        access.revalidate()
                    self._check_ordinary(run_id)

                with self.workspace.transaction(authorize=authorize) as connection:
                    state = self.store.snapshot(run_id)
                    if receipt is not None:
                        receipt.write(connection, receipt.result(state))
                return state
            change = Change(
                replace(run, state="paused", paused_at=now, control_version=run.control_version + 1)
            )
        else:
            if run.state != "paused":
                raise DeskWeaveError("INVALID_ARGUMENT", "运行未暂停。")
            paused_again = desktop is not None and desktop.pause is not None
            change = Change(
                replace(
                    run,
                    state="paused" if paused_again else "running",
                    paused_at=frozen if paused_again else None,
                    paused_total=run.paused_total
                    + (now if resumed_at is None else resumed_at)
                    - run.paused_at,
                    control_version=run.control_version + 1,
                )
            )
        change.system = command in {"pause", "stop"}

        def checkpoint():
            if access is not None:
                access.require("run.control")
            if desktop is not None:
                desktop.check()
            if command != "stop":
                self._check_pause_retention(run, resumed_at, frozen)

        snapshot = self._commit(
            run,
            change,
            self.clock(),
            checkpoint=checkpoint,
            receipt=receipt,
            pause=None if desktop is None else desktop.pause,
        )
        if desktop is not None:
            # The receipt and state are durable. A subsequent read or notification
            # failure must not compensate an action that actually committed.
            desktop.committed = True
        self._active[run_id] = change.run
        self._publish(change, all_frames=True)
        if receipt is not None or _future is None:
            return snapshot
        return self.store.snapshot(run_id)

    def _enqueue(self, run_id, frame_id):
        key = run_id, frame_id
        if key not in self._queued:
            self._ready.append(key)
            self._queued.add(key)

    def _timer(self, key, due):
        self._timer_seq += 1
        value = due, self._timer_seq
        self._timers[key] = value
        heapq.heappush(self._heap, (*value, key))

    def _unlink_wait(self, key):
        child = self._waiting_on.pop(key, None)
        if child is not None:
            self._waiters[child].discard(key)
            if not self._waiters[child]:
                del self._waiters[child]

    def _schedule_frame(self, run, frame):
        key = run.id, frame.id
        self._timers.pop(key, None)
        self._unlink_wait(key)
        if run.state in {"paused", "stopping"}:
            return
        if frame.state == "ready":
            self._enqueue(*key)
            return
        if frame.state == "collecting" and not frame.children:
            self._enqueue(*key)
            return
        child = frame.phase.get("child")
        if child:
            if child not in run.frames:
                self._enqueue(*key)
            else:
                child_key = run.id, child
                self._waiters[child_key].add(key)
                self._waiting_on[key] = child_key
        due = min(
            frame.deadline,
            frame.phase.get("until", frame.deadline),
            frame.phase.get("deadline", frame.deadline),
        )
        self._timer(key, run.started + run.paused_total + due)

    def _publish(self, change, *, all_frames=False):
        run = change.run
        for identity in change.removed:
            key = run.id, identity
            self._timers.pop(key, None)
            self._queued.discard(key)
            self._unlink_wait(key)
            for waiter in self._waiters.pop(key, set()):
                self._waiting_on.pop(waiter, None)
                self._enqueue(*waiter)
        if run.state in TERMINAL:
            self._active.pop(run.id, None)
            self.forget_emergency(run.id)
            self._faults.pop(run.id, None)
            self._timers.pop((run.id, ""), None)
        else:
            if run.state == "paused":
                self._timer((run.id, ""), run.paused_at + 1800)
            else:
                self._timers.pop((run.id, ""), None)
            frames = (
                run.frames.values()
                if all_frames
                else (run.frames[identity] for identity in change.frames if identity in run.frames)
            )
            for frame in frames:
                self._schedule_frame(run, frame)
            if run.state not in {"paused", "stopping"}:
                for identity in change.ready:
                    if identity in run.frames:
                        self._enqueue(run.id, identity)
        if len(self._heap) > 2 * len(self._timers) + 32:
            self._heap = [(due, seq, key) for key, (due, seq) in self._timers.items()]
            heapq.heapify(self._heap)
        if self.text_inputs is not None:
            self.text_inputs.publish(self, change)
        if self.on_publish is not None:
            self.on_publish(change)
        self.wake()

    def _system_stop(self, run, now, state, error):
        change = self.kernel.terminate(run, state, error)
        change.system = True
        self._commit(run, change, self.clock())
        self._active[run.id] = change.run
        self._publish(change)

    def tick(self):
        try:
            result = self._tick()
            if callable(result):
                # Manually driven runtimes also wait outside the step lock.
                result()
                return True
            return result
        except EmergencyPreempted:
            return True

    def _tick(self):
        with self._step_lock:
            self._attempted = None
            with self._condition:
                if self._closing or self._draining.is_set():
                    return False
                now = time.monotonic()
                urgent = next(
                    (key for key, due in self._emergency_queue.items() if due <= now), None
                )
                if urgent is not None:
                    outcome = self._emergencies[urgent]
                signal = min(
                    (
                        item
                        for item in self._signals.items()
                        if item[0] not in self._lease_holds and self._can_control(*item)
                    ),
                    key=lambda item: item[1] != "stop",
                    default=None,
                )
            if urgent is not None:
                self._apply_emergency(urgent, outcome)
                return True
            if signal is not None:
                return self._signal(*signal) or True
            with self._condition:
                index = min(
                    (i for i, item in enumerate(self._commands) if self._can_control(*item[:2])),
                    key=lambda i: {"stop": 0, "pause": 1, "resume": 2}[self._commands[i][1]],
                    default=None,
                )
                command = None if index is None else self._commands.pop(index)
            if command is not None:
                return self._command(command)
            if self._finish_released(now):
                return True
            if self.before_tick is not None and self.before_tick():
                return True
            now = self.clock()
            for run in tuple(self._active.values()):
                self._attempted = run.id
                if (
                    run.id in self._faults
                    or self.emergency_for(run.id) is not None
                    or self.held_for_lease(run.id)
                ):
                    continue
                try:
                    run.access.revalidate()
                except DeskWeaveError:
                    self._system_stop(
                        run, now, "cancelled", fault("ACCESS_DENIED", "运行授权已失效。")
                    )
                    return True
                resumed, frozen = self._continuation(run)
                if run.state == "paused" and (
                    (resumed is None and now - run.paused_at >= 1800)
                    or (frozen is not None and now - frozen >= 1800)
                ):
                    self._system_stop(
                        run, now, "cancelled", fault("TIMEOUT", "运行暂停时间超过限制。")
                    )
                    return True
                end = now if frozen is None else frozen
                active = run.active(now) + (max(0, end - resumed) if resumed is not None else 0)
                if (run.state != "paused" or resumed is not None) and (
                    active >= self._active_deadline(run)
                ):
                    self._system_stop(
                        run, now, "failed", fault("LIMIT_EXCEEDED", "运行执行预算已耗尽。")
                    )
                    return True
            if self.text_inputs is not None:
                work = self.text_inputs.advance(self)
                if work:
                    return work
            while self._heap and self._heap[0][0] <= now:
                due, seq, key = heapq.heappop(self._heap)
                if self._timers.get(key) != (due, seq):
                    continue
                del self._timers[key]
                if key[1]:
                    self._enqueue(*key)
            for _ in range(len(self._ready)):
                key = self._ready.popleft()
                if key[0] in self._operating or self.held_for_lease(key[0]):
                    self._ready.append(key)
                    continue
                self._queued.discard(key)
                run = self._active.get(key[0])
                if (
                    run is None
                    or key[1] not in run.frames
                    or run.state in {"paused", "stopping"}
                    or key[0] in self._faults
                    or self.emergency_for(run.id) is not None
                ):
                    continue
                self._attempted = run.id
                try:
                    if run.state == "preparing":
                        change = Change(
                            replace(run, state="running", control_version=run.control_version + 1)
                        )
                        change.ready.add(key[1])
                    else:
                        self._executing = run
                        self._executing_frame = run.frames[key[1]]
                        self._check_loop_budget(run, self._executing_frame, run.active(now))
                        change = self.kernel.step(run, key[1], now)
                    self._commit(run, change, self.clock(), checkpoint=self._checkpoint)
                except LoopBudgetExpired as error:
                    self._enqueue(run.id, error.owner)
                    return True
                except YieldStep:
                    self._enqueue(*key)
                    return True
                except CallBudgetExpired:
                    change = Change(replace(run))
                    self.kernel._observed = False
                    self.kernel._collect(
                        change,
                        change.edit(key[1]),
                        "failed",
                        Value.freeze(None),
                        fault("LIMIT_EXCEEDED", "调用执行时间超过限制。"),
                    )
                    self._commit(run, change, self.clock())
                    self._active[run.id] = change.run
                    self._publish(change)
                    return True
                except BudgetExpired:
                    self._system_stop(
                        run,
                        self.clock(),
                        "failed",
                        fault("LIMIT_EXCEEDED", "运行执行时间超过限制。"),
                    )
                    return True
                except DeskWeaveError as error:
                    if error.code == "ACCESS_DENIED":
                        self._system_stop(
                            run,
                            self.clock(),
                            "cancelled",
                            fault("ACCESS_DENIED", "运行授权已失效。"),
                        )
                        return True
                    self._enqueue(*key)
                    raise
                except Exception:
                    self._enqueue(*key)
                    raise
                finally:
                    self._executing = None
                    self._executing_frame = None
                self._active[run.id] = change.run
                self._publish(change)
                return True
            return False

    def pump(self, steps=10000):
        for count in range(steps):
            if not self.tick():
                return count
        return steps

    def retry(self, run_id, *, access):
        self.store.check_access(run_id, access, "run.execute")
        with self._step_lock:
            self._faults.pop(run_id, None)
            run = self._active[run_id]
            self._publish(Change(run), all_frames=True)

    def _serve(self):
        while True:
            with self._condition:
                if self._closing:
                    return
            try:
                if self.tick():
                    continue
            except Exception as error:
                with self._step_lock:
                    if self._attempted in self._active:
                        self._faults[self._attempted] = error
                    with self._condition:
                        if self._attempted in self._emergency_queue:
                            # 重试前先调度其他运行，保留未提交的急停通知。
                            self._emergency_queue[self._attempted] = time.monotonic() + 0.1
                            continue
            with self._condition:
                if not self._closing:
                    delay = (
                        max(0.001, min(0.1, self._heap[0][0] - self.clock())) if self._heap else 0.1
                    )
                    self._condition.wait(delay)

    def read_state(self, run_id, *, access):
        self.store.check_access(run_id, access, "run.read")
        state = self.store.snapshot(run_id)
        if run_id in self._faults:
            state["storageFailure"] = {"code": "STORAGE_ERROR", "message": "运行状态保存失败。"}
        access.revalidate()
        if state["error"] and state["error"].get("sensitive"):
            state["error"] = {"code": state["error"]["code"]}
        return state

    def read_value(self, run_id, scope, name, *, access, frame_id=None, version=None):
        root = self.store.check_access(run_id, access, "run.read")
        if scope not in {"inputs", "local", "shared", "previous", "outputs", "calls"}:
            raise DeskWeaveError("INVALID_ARGUMENT", "变量范围无效。")
        if scope == "shared":
            if frame_id is not None:
                raise DeskWeaveError("INVALID_ARGUMENT", "共享变量不属于单个调用。")
            frame_id = ""
        elif frame_id is None:
            frame_id = root
        if frame_id:
            self.store.check_frame(run_id, frame_id)
        value = self.store.value(run_id, frame_id, scope, name, version=version)
        access.revalidate()
        return {"visibility": "unavailable"} if value is None else value.projection()

    def result(self, run_id, *, access):
        state = self.read_state(run_id, access=access)
        state["output"] = self.read_value(
            run_id, "outputs", "", access=access, version=state["dataVersion"]
        )
        return state

    def close(self, *, stop_observer=None):
        self._draining.set()
        if self.text_inputs is not None:
            self.text_inputs.close()
        if self.lease_control is not None:
            self.lease_control.close()
        failures = []
        # Finish publishing the current step before the observer classifies
        # outstanding leases. Join the scheduler only after releasing this lock.
        with self._step_lock if stop_observer is not None else nullcontext():
            if stop_observer is not None:
                try:
                    stop_observer()
                except Exception as error:
                    failures.append(error)
            with self._condition:
                self._closing = True
                self._condition.notify_all()
        with self._step_lock:
            for run in tuple(self._active.values()):
                try:
                    outcome = self.emergency_for(run.id)
                    if outcome is None and (run.state == "stopping" or self.held_for_lease(run.id)):
                        outcome = "interrupted", "pending"
                    if outcome is None:
                        self._system_stop(
                            run, self.clock(), "cancelled", fault("CANCELLED", "执行器已关闭。")
                        )
                    else:
                        if outcome[0] == "stopping":
                            outcome = "interrupted", "pending"
                        self._stop_for_emergency(run, *outcome)
                except Exception as error:
                    failures.append(error)
            with self._condition:
                commands, self._commands = self._commands, []
                self._interrupts.clear()
                self._released_inputs.clear()
                self._signals.clear()
                self._condition.notify_all()
        for _run_id, _command, _expected, future, _access, _receipt, _resume in commands:
            if future.set_running_or_notify_cancel():
                future.set_exception(DeskWeaveError("WORKSPACE_CLOSED", "执行器已关闭。"))
        if self._thread is not None:
            self._thread.join()
        if failures:
            raise ExceptionGroup("执行器收尾失败。", failures)
