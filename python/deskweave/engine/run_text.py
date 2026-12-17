"""Dispatch evaluated window inputs through the run's original desktop connection."""

from __future__ import annotations

import math
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial

from deskweave.adapters.assets import Assets
from deskweave.contracts import schema_issues
from deskweave.domain.execution import TERMINAL
from deskweave.domain.execution_control import compute_segment_payload_hash
from deskweave.domain.frozen import Value
from deskweave.engine.execution import fault
from deskweave.errors import DeskWeaveError
from deskweave.json import loads

_PAUSED_BEFORE_ADMISSION = object()

# Leave one transport polling interval or clock tick for encoding and the
# first write. The final check still uses the actual remaining time.
_WINDOW_TICK = max(
    0.025, time.get_clock_info("monotonic").resolution, time.get_clock_info("time").resolution
)


def _wire_milliseconds(left, tick):
    # A short but valid budget can have less than one polling interval
    # left. Preserve at least half the whole milliseconds in that case.
    whole = int(left * 1000)
    return max((whole + 1) // 2, int((left - tick) * 1000))


def _denied():
    return DeskWeaveError("RESOURCE_DENIED", "当前调用不再允许发送输入。")


def _lost():
    return DeskWeaveError("SESSION_UNAVAILABLE", "原桌面输入连接已失效。")


def _uncertain():
    return DeskWeaveError("EFFECT_UNCERTAIN", "无法核实原输入段的效果。", retry="afterQuery")


def _motion_bounds(params):
    # Match platform-api's smooth_step_count. Only the Agent knows the live
    # pointer origin for a move, or the mapping between different displays.
    duration = params["durationMs"]
    extra = 3 if "from" in params else 0  # Drag start, button down and button up.
    if duration == 0:
        return extra + 1, extra + 1
    cap = min(2_000, max(2, duration // 4))
    minimum = min(cap, max(2, duration // 8))
    maximum = min(cap, max(minimum, 250))
    distance = None
    if "dx" in params:
        distance = math.hypot(params["dx"], params["dy"])
    elif "from" in params:
        start, end = params["from"], params["to"]
        if start.get("displayId") == end.get("displayId"):
            distance = math.hypot(end["x"] - start["x"], end["y"] - start["y"])
    if distance is not None:
        minimum = maximum = min(maximum, max(minimum, math.ceil(distance / 8)))
    return minimum + extra, maximum + extra


def _trajectory(kernel, change, frame, source):
    run = change.run
    run.access.require("asset.read")
    key = source["trajectory"]
    binding = run.plan["_bindings"][frame.workflow][key]
    pinned = run.plan["_assets"].get(binding.get("assetVersion"))
    if (
        not pinned
        or pinned["kind"] != "trajectory"
        or any(pinned[k] != binding.get(k) for k in ("assetId", "kind", "sha256"))
    ):
        raise DeskWeaveError("DEPENDENCY_MISMATCH", "轨迹与运行固定的资产版本不符。")
    # Reserve the event count before the waiting frame is committed. The input
    # worker checks the bytes against this count before it can upload anything.
    row = Assets(kernel.store.workspace).get(pinned["assetVersion"])
    metadata = loads(row["metadata"], checkpoint=kernel.checkpoint)
    count = metadata.get("eventCount") if type(metadata) is dict else None
    if type(count) is not int or not 1 <= count <= 100_000:
        raise DeskWeaveError("STORAGE_CORRUPT", "轨迹事件数量无效。")
    params = {"target": "main", "trajectory": key}
    if "displayMapping" in source:
        params["displayMapping"] = source["displayMapping"]
    return params, (count, count), pinned


def resolve_input(node, *, evaluate, integer_value, checkpoint, guard=lambda _sensitive: None):
    """Use the same action fields and event costs for workflow and single input."""
    action, source = node["action"], node["params"]
    params = {"target": "main"}

    def integer(key, minimum, maximum):
        params[key], _ = integer_value(source[key], minimum, maximum)

    def position(key):
        value = evaluate(source[key], "object")
        guard(value.sensitive)
        point = value.raw()
        # Validate the resolved branch only. A value read from a variable
        # cannot supply another expression or a second literal wrapper.
        schema = (
            f"urn:deskweave:actions:1#/$defs/{action}/properties/params/properties/{key}/oneOf/0"
        )
        if next(schema_issues(schema, point, checkpoint), None) is not None:
            raise DeskWeaveError("INVALID_ARGUMENT", "指针位置不符合坐标要求。")
        if point["kind"] == "location":
            raise DeskWeaveError("METHOD_UNAVAILABLE", "窗口输入暂不支持定位令牌。")
        if point["space"] == "desktopPhysical":
            point["x"], point["y"] = int(point["x"]), int(point["y"])
        params[key] = point

    if action == "keyboard.text":
        text = evaluate(source["text"], "string")
        integer("intervalMs", 0, 1_000)
        guard(text.sensitive)
        if len(text.data) > 262_144 or "\x00" in text.data:
            raise DeskWeaveError("INVALID_ARGUMENT", "文本超过长度上限或含空字符。")
        params["text"] = text.data
        count = len(text.data)
    elif action == "keyboard.chord":
        keys = source["keys"]
        if any("\x00" in key for key in keys):
            raise DeskWeaveError("INVALID_ARGUMENT", "组合键名称不能含空字符。")
        params["keys"] = list(keys)
        integer("pressDurationMs", 0, 10_000)
        count = 2 * len(keys)
    elif action in {"keyboard.down", "keyboard.up"}:
        if "\x00" in source["key"]:
            raise DeskWeaveError("INVALID_ARGUMENT", "按键名称不能含空字符。")
        params["key"] = source["key"]
        count = 1
    elif action == "pointer.button":
        params["button"] = source["button"]
        params["state"] = source["state"]
        count = 1
    elif action == "pointer.scroll":
        for key in ("dx", "dy"):
            value = evaluate(source[key])
            guard(value.sensitive)
            if value.kind != "number" or not -10_000 <= value.data <= 10_000:
                error = DeskWeaveError("INVALID_ARGUMENT", "滚动量应为 -10000 至 10000 的数值。")
                error.sensitive = value.sensitive
                raise error
            params[key] = value.data
        count = 1
    elif action == "pointer.click":
        position("position")
        params["button"] = source["button"]
        integer("clicks", 1, 10)
        integer("intervalMs", 0, 86_400_000)
        if "pressDurationMs" in source:
            integer("pressDurationMs", 0, 10_000)
        count = 1 + 2 * params["clicks"]
    elif action in {"pointer.move", "pointer.drag", "pointer.delta"}:
        if action == "pointer.delta":
            for key in ("dx", "dy"):
                integer(key, -2_147_483_648, 2_147_483_647)
        elif action == "pointer.drag":
            position("from")
            position("to")
            params["button"] = source["button"]
        else:
            position("position")
        integer("durationMs", 0, 86_400_000)
        return params, _motion_bounds(params)
    else:
        raise DeskWeaveError("METHOD_UNAVAILABLE", "执行器不支持此输入动作。")
    return params, (count, count)


@dataclass(slots=True, eq=False)
class _Input:
    run_id: str
    frame_id: str
    slot: str
    reference: str = field(repr=False)
    token: str = field(repr=False)
    operation: dict = field(repr=False)
    event_bounds: tuple[int, int] = field(repr=False)
    asset: dict | None = field(default=None, repr=False)
    segment: str = field(default_factory=lambda: uuid.uuid4().hex)
    cancel: threading.Event = field(default_factory=threading.Event)
    payload_hash: str = ""
    checking: bool = False
    awaiting_resume: bool = False
    version: int = 0
    deadline: float = 0
    shorter_deadline: bool = False
    due: float = 0
    outcome: dict | DeskWeaveError | None = None
    future: Future | None = None

    @property
    def key(self):
        return self.run_id, self.frame_id

    def presses(self, held):
        action, params = self.operation["action"], self.operation["params"]
        if action == "keyboard.down":
            return held == [{"kind": "key", "key": params["key"]}]
        if action == "pointer.button" and params["state"] == "down":
            return held == [{"kind": "button", "button": params["button"]}]
        return False


@dataclass(slots=True)
class _Reservation:
    agent: object
    epoch: str
    session: str
    targets: tuple[str, ...] = field(repr=False)
    lease: tuple[str, int] | None = None
    owner: str | None = None
    target: str | None = field(default=None, repr=False)
    held: set[tuple[str, str]] = field(default_factory=set, repr=False)

    def sent(self, task):
        # Mirror only the end of a confirmed segment. The Agent owns the
        # actual press order, intermediate events and cleanup during a pause.
        action, params = task.operation["action"], task.operation["params"]
        if action == "keyboard.down":
            self.held.add(("key", params["key"]))
        elif action == "keyboard.up":
            self.held.discard(("key", params["key"]))
        elif action == "keyboard.chord":
            self.held.difference_update(("key", key) for key in params["keys"])
        elif action == "pointer.button" and params["state"] == "down":
            self.held.add(("button", params["button"]))
        elif action in {"pointer.button", "pointer.click", "pointer.drag"}:
            self.held.discard(("button", params["button"]))
        self.owner = task.frame_id if self.held else None
        self.target = task.token if self.held else None


class TextInputs:
    """One input segment at a time, across all calls of an Engine's active root."""

    actions = frozenset(
        {
            "input.trajectory",
            "keyboard.text",
            "keyboard.chord",
            "keyboard.down",
            "keyboard.up",
            "pointer.button",
            "pointer.click",
            "pointer.move",
            "pointer.drag",
            "pointer.delta",
            "pointer.scroll",
        }
    )

    def __init__(self):
        self._pending = {}
        self._reservations = {}
        self._active = None
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deskweave-input")
        self._closed = threading.Event()

    @staticmethod
    def _charge(kernel, change, frame, count):
        # Parent frames include all descendants. Reserve the complete segment
        # once, even if its native execution crosses several pauses.
        current = frame
        while True:
            maximum = kernel._program(change, current).definition["limits"]["inputEvents"]
            if current.parent is None:
                maximum = min(maximum, change.run.plan["limits"]["inputEvents"])
            if current.input_events + count > maximum:
                raise DeskWeaveError("LIMIT_EXCEEDED", "输入事件数量超过运行或调用上限。")
            current.input_events += count
            if current.parent is None:
                break
            current = change.edit(current.parent)

    def execute(self, kernel, change, frame, node, now):
        run = change.run
        if frame.phase.get("kind") == "input":
            task = self._pending[(run.id, frame.id)]
            if task.segment != frame.phase["segmentId"] or task.outcome is None:
                raise DeskWeaveError("INTERNAL_ERROR", "等待中的输入段与回执不匹配。")
            if isinstance(task.outcome, DeskWeaveError):
                raise task.outcome
            value = Value.freeze(task.outcome).marked(frame.phase["sensitive"])
            kernel._complete(change, frame, node, value)
            return

        run.access.require("desktop.input")
        slot = node["params"]["target"]
        if slot not in frame.targets:
            raise _denied()
        reference, kind = frame.targets[slot]
        token = run.access.target(slot, reference, kind)
        if kind != "window":
            raise DeskWeaveError("METHOD_UNAVAILABLE", "输入动作仅支持已绑定的窗口。")
        reservation = self._reservations.get(run.id)
        if reservation and reservation.owner == frame.id and reservation.target != token:
            raise DeskWeaveError("RESOURCE_DENIED", "按住键鼠期间不能切换输入窗口。")
        asset = None
        if node["action"] == "input.trajectory":
            params, bounds, asset = _trajectory(kernel, change, frame, node["params"])
        else:
            params, bounds = resolve_input(
                node,
                evaluate=partial(kernel._value, change, frame),
                integer_value=partial(kernel._integer, change, frame),
                checkpoint=kernel.checkpoint,
                guard=partial(kernel._guard, change, frame),
            )
        kernel._guard(change, frame, frame.sensitive)
        self._charge(kernel, change, frame, bounds[1])
        operation = {
            "id": node["id"],
            "action": node["action"],
            "title": node["title"],
            "params": params,
            "on": {},
        }
        task = _Input(run.id, frame.id, slot, reference, token, operation, bounds, asset=asset)
        frame.state = "waiting"
        frame.phase = {"kind": "input", "segmentId": task.segment, "sensitive": frame.sensitive}
        change.pending_input = task

    def publish(self, runtime, change):
        """Called under the step lock only after the corresponding commit."""
        run = change.run
        if change.pending_input is not None:
            task = change.pending_input
            self._pending[task.key] = task
        ending = run.state in TERMINAL or run.state == "stopping"
        for key, task in tuple(self._pending.items()):
            if task.run_id != run.id:
                continue
            frame = run.frames.get(task.frame_id)
            if not ending and frame is not None and frame.phase.get("segmentId") == task.segment:
                continue
            task.cancel.set()
            del self._pending[key]
            if not ending and task.outcome is None and (task.future is not None or task.checking):
                # An abandoned child may still have events at the Agent.
                # Releasing the original lease takes priority over sibling input.
                runtime.signal(run.id, "stop")
        if ending:
            self._reservations.pop(run.id, None)
        else:
            slot = self._reservations.get(run.id)
            if slot is not None and slot.owner is not None and slot.owner in change.removed:
                # A completed or cancelled child cannot hand its pressed
                # keys to another frame. Stop and release the original lease.
                runtime.signal(run.id, "stop")

    @staticmethod
    def _deadline(run, task):
        frames = run.frames.copy()
        frame = frames.get(task.frame_id)
        if (
            frame is None
            or frame.state != "waiting"
            or frame.phase.get("kind") != "input"
            or frame.phase.get("segmentId") != task.segment
        ):
            raise _denied()
        return TextInputs._frame_deadline(run, frames, frame)

    @staticmethod
    def _frame_deadline(run, frames, frame):
        cancellations = {}

        def limit(current):
            deadline = current.deadline
            while current is not None:
                deadline = min(deadline, current.deadline, cancellations.get(current.id, deadline))
                current = frames.get(current.parent)
            return deadline

        # A join may target another branch. Apply cancellations in order,
        # skipping a waiter which itself ends before it can cancel a child.
        waiters = []
        for waiter in frames.values():
            phase = waiter.phase
            if phase.get("child") not in frames:
                continue
            if phase["kind"] == "loop":
                waiters.append((phase["deadline"], waiter.id, phase["child"]))
            elif phase["kind"] == "join":
                waiters.append((phase["until"], waiter.id, phase["child"]))
        for due, waiter_id, child in sorted(waiters):
            waiter = frames[waiter_id]
            if due < waiter.deadline and due <= limit(waiter):
                cancellations.setdefault(child, due)
        return min(limit(frame), run.plan["limits"]["activeMs"] / 1000)

    def resume_deadline(self, run, point, entry):
        slot = self._reservations.get(run.id)
        pause = point.snapshot
        cursor = pause["cursor"]
        if slot is None or (cursor is None and not pause["heldInputs"]):
            return float("inf")
        if (
            slot.agent is not entry.connection.agent
            or slot.session != entry.connection.session
            or slot.epoch != pause["agentEpoch"]
            or slot.lease != (pause["leaseId"], pause["generation"])
        ):
            raise _uncertain()
        if cursor is None:
            # Between nodes, resuming still presses the held inputs again.
            # Preserve the owner's call and join deadlines, even during a wait.
            if slot.owner is not None:
                frame = run.frames.get(slot.owner)
                if frame is None or slot.target != pause["inputTargetToken"]:
                    raise _uncertain()
                return self._frame_deadline(run, run.frames, frame)
            # The Agent may have finished the first press just before pausing
            # while its receipt is still in flight or being queried.
            for task in self._pending.values():
                if (
                    task.run_id == run.id
                    and (task is self._active or task.checking)
                    and task.outcome is None
                    and task.payload_hash
                    and task.token == pause["inputTargetToken"]
                    and task.presses(pause["heldInputs"])
                ):
                    return self._deadline(run, task)
            raise _uncertain()
        for task in self._pending.values():
            if task.run_id == run.id and task.segment == cursor["segmentId"]:
                if (
                    task.outcome is None
                    and task.payload_hash == cursor["payloadHash"]
                    and task.token == pause["inputTargetToken"]
                    and task.event_bounds[0] <= cursor["eventCount"] <= task.event_bounds[1]
                ):
                    # An Agent-resolved movement keeps its original event
                    # list across all subsequent pauses, even after cleanup.
                    task.event_bounds = cursor["eventCount"], cursor["eventCount"]
                    return self._deadline(run, task)
                break
        raise _uncertain()

    def _current(self, runtime, task):
        run = runtime._active.get(task.run_id)
        if (
            run is None
            or run.state != "running"
            or run.control_version != task.version
            or self._closed.is_set()
            or task.cancel.is_set()
        ):
            raise _denied()
        return run

    def _check(self, runtime, task, *, deadline_ms=None, acquiring=False):
        access = self._current(runtime, task).access
        access.require("desktop.input")
        if task.asset is not None:
            access.require("asset.read")
        # An expired target forbids a new write, but the original segment
        # still has to be resolved through its Agent, lease and payload hash.
        if not task.checking and access.target(task.slot, task.reference, "window") != task.token:
            raise _denied()
        # Both the host and the Agent can block. A sibling may publish a
        # new join without changing the control version during either wait.
        target_left = float("inf") if task.checking else access.target_remaining()
        if target_left <= 0:
            raise DeskWeaveError("TARGET_LOST", "运行所需的原目标已到期。")
        run = self._current(runtime, task)
        if run.access is not access:
            raise _denied()
        deadline = self._deadline(run, task)
        now = runtime.clock()
        active_left = deadline - run.active(now)
        if active_left <= 0:
            raise DeskWeaveError("LIMIT_EXCEEDED", "输入动作的执行时间已耗尽。")
        left = min(active_left, target_left)
        if deadline_ms is not None:
            # The Agent starts a relative timer on receipt. An unchanged
            # absolute expiry does not cover time spent waiting after encoding.
            if deadline < task.deadline or deadline_ms / 1000 > left:
                # A new join or loop deadline invalidates a pending lease request.
                # Only an unsent segment may adapt to a different frame deadline.
                task.shorter_deadline = not acquiring or deadline == task.deadline
                raise _denied()
            return run, left

        task.deadline = deadline
        if not task.checking:
            left = _wire_milliseconds(left, _WINDOW_TICK) / 1000
            if left <= 0:
                raise DeskWeaveError("DEADLINE_EXCEEDED", "输入剩余时间不足以发出请求。")
        return run, left

    def check_submission(self, runtime, effect, deadline_ms):
        # The host can still borrow leases for ordinary logic runs. On a
        # workflow input lease only the committed waiting frame can write.
        slot = self._reservations.get(effect.run_id)
        if slot is None:
            return
        task = self._active
        if (
            task is None
            or task.run_id != effect.run_id
            or task.segment != effect.segment_id
            or task.checking
            or task.payload_hash != effect.payload_hash
            or slot.lease != (effect.lease_id, effect.generation)
        ):
            raise _denied()
        self._check(runtime, task, deadline_ms=deadline_ms)

    def _reservation(self, runtime, task, retry_deadline=None):
        monitor = runtime.lease_control.monitor
        run, _ = self._check(runtime, task)
        permit = runtime.input_permit(run.id)
        with monitor._condition:
            entry = monitor._inputs.get(run.id)
            if entry is None or not entry.planned or not monitor._current(entry.connection):
                raise _lost()
            conn = entry.connection
            current = entry.lease
        agent = conn.agent
        if not agent.running or getattr(agent, "_run_emergency", None) is not monitor:
            raise _lost()
        run.access.check_snapshot(run.plan)
        targets = tuple(
            dict.fromkeys(
                run.access.target(slot, ref, run.plan["targetKinds"][slot])
                for slot, ref in run.plan["targets"].items()
            )
        )
        if not 1 <= len(targets) <= 32:
            raise DeskWeaveError("LIMIT_EXCEEDED", "桌面租约要求 1 至 32 个有效目标。")
        with runtime.effect_update():
            permit()
            slot = self._reservations.setdefault(
                run.id, _Reservation(agent, conn.epoch, conn.session, targets)
            )
        if (
            slot.agent is not agent
            or slot.epoch != conn.epoch
            or slot.session != conn.session
            or slot.lease != current
            or slot.targets != targets
        ):
            raise _lost()
        if slot.lease is None:

            def authorize_request(deadline_ms):
                if (
                    self._reservations.get(run.id) is not slot
                    or self._active is not task
                    or slot.lease is not None
                    or task.checking
                ):
                    raise _denied()
                monitor.check_agent(agent, slot.epoch, slot.session)
                self._check(runtime, task, deadline_ms=deadline_ms, acquiring=True)

            def check_request(deadline_ms):
                permit(lambda: authorize_request(deadline_ms))

            with monitor.text_request(run.id, agent, check_request) as request:
                permit()
                _, left = self._check(runtime, task)
                wait_ms = min(60_000, max(0, int(left * 1000) - 2000))
                if retry_deadline is not None and (not wait_ms or task.deadline != retry_deadline):
                    raise _denied()
                try:
                    result = agent.lease_acquire(
                        run.id,
                        list(targets),
                        wait_ms=wait_ms,
                        interrupt_policy=run.plan["interruptPolicy"],
                        timeout=left,
                        cancel=task.cancel,
                    )
                except DeskWeaveError as error:
                    # The local write guard rejected the encoded deadline. A
                    # refusal code alone cannot rule out a grant on the Agent.
                    if (
                        wait_ms > 0
                        and task.shorter_deadline
                        and request.grant_excluded
                        and error.code == "RESOURCE_DENIED"
                    ):
                        return None
                    raise
            slot.lease = result["leaseId"], result["generation"]
        permit()
        monitor.check_agent(agent, slot.epoch, slot.session)
        return slot

    def _upload(self, runtime, task, slot):
        monitor = runtime.lease_control.monitor
        permit = runtime.input_permit(task.run_id)
        _, left = self._check(runtime, task)
        expires = time.monotonic() + left

        def reading():
            self._current(runtime, task)
            if time.monotonic() >= expires:
                raise DeskWeaveError("DEADLINE_EXCEEDED", "读取轨迹超过可用时间。")

        def revalidate():
            permit()
            monitor.check_agent(slot.agent, slot.epoch, slot.session)
            _, remaining = self._check(runtime, task)
            return remaining

        # Read on the input worker, outside the step lock. Only the immutable
        # dependency and the segment digest belong to the run, never upload ids.
        with runtime.workspace.budget(expires, authorize=reading):
            data, count = Assets(runtime.workspace).read_window_trajectory(task.asset)
        if count != task.event_bounds[1] or len(data) != task.asset["length"]:
            raise DeskWeaveError("STORAGE_CORRUPT", "轨迹与输入段的事件预算或长度不符。")
        sealed = slot.agent.upload_trajectory(
            data, timeout=revalidate(), cancel=task.cancel, checkpoint=revalidate
        )
        revalidate()
        if sealed["sha256"] != task.asset["sha256"] or sealed["length"] != len(data):
            raise DeskWeaveError("DEPENDENCY_MISMATCH", "封存内容与固定轨迹版本不符。")
        return {"resourceId": sealed["resourceId"], "sha256": sealed["sha256"]}

    def _paused_before_admission(self, runtime, task, slot, effect):
        from deskweave.transport.native._common import Budget

        # A native pause between segments may precede the heartbeat. Query
        # the original lease on the worker, without holding the step lock.
        control = runtime.lease_control
        monitor = control.monitor
        _, left = self._check(runtime, task)
        with monitor._condition:
            entry = monitor._inputs.get(task.run_id)
            if (
                entry is None
                or entry.connection.agent is not slot.agent
                or entry.connection.session != slot.session
                or entry.connection.epoch != slot.epoch
                or entry.lease != slot.lease
                or effect.run_id != task.run_id
                or effect.agent_epoch != slot.epoch
                or (effect.lease_id, effect.generation) != slot.lease
                or effect.payload_hash != task.payload_hash
            ):
                raise _lost()
            control._check_entry(task.run_id, entry)
        status = control.status(entry, Budget(min(left, 5), task.cancel))
        self._check(runtime, task)
        with monitor._condition:
            control._check_entry(task.run_id, entry)
            if (
                entry.lease != slot.lease
                or status["agentEpoch"] != slot.epoch
                or (status["leaseId"], status["generation"]) != slot.lease
                or status["state"] not in {"active", "pausing", "paused"}
            ):
                raise _lost()
        return status["state"] in {"pausing", "paused"}

    def _exchange(self, runtime, task):
        resource = None
        retry_deadline = None
        while not task.checking:
            task.shorter_deadline = False
            slot = self._reservation(runtime, task, retry_deadline)
            if slot is None:
                # Recheck the original selection, permissions and remaining wait.
                retry_deadline = task.deadline
                continue
            if task.asset is not None and resource is None:
                resource = self._upload(runtime, task, slot)
            task.payload_hash = compute_segment_payload_hash(task.token, task.operation, resource)
            _, left = self._check(runtime, task)
            try:
                return slot.agent.segment_submit(
                    *slot.lease,
                    task.segment,
                    task.token,
                    task.operation,
                    payload_hash=task.payload_hash,
                    **({"trajectory_ref": resource} if resource is not None else {}),
                    timeout=left,
                    cancel=task.cancel,
                )
            except DeskWeaveError as error:
                # Even a local storage failure can follow delivery. Only a
                # missing intent, a fenced write or an explicit rejection
                # rules out a pending effect. Never submit a second time.
                task.checking = True
                effect = runtime.effect_store.lookup(task.segment, None)
                if effect is None or effect.state in {"not_sent", "rejected"}:
                    task.checking = False
                    if task.shorter_deadline and effect is not None and effect.state == "not_sent":
                        # Rebuild the same unsubmitted segment with its new budget.
                        continue
                    if (
                        effect is not None
                        and effect.state == "not_sent"
                        and error.code == "DESKTOP_BUSY"
                        and (error.details or {}).get("segmentAdmitted") is False
                        and self._paused_before_admission(runtime, task, slot, effect)
                    ):
                        return _PAUSED_BEFORE_ADMISSION
                    raise
        slot = self._reservations.get(task.run_id)
        if slot is None or slot.lease is None:
            raise _lost()
        runtime.lease_control.monitor.check_agent(slot.agent, slot.epoch, slot.session)
        _, left = self._check(runtime, task)
        return slot.agent.segment_status(
            task.segment, task.payload_hash, timeout=min(left, 5), cancel=task.cancel
        )

    def _exchange_done(self, runtime, task, run):
        try:
            reply = task.future.result()
        except DeskWeaveError as error:
            # A pause that won before delivery may be followed by an explicit
            # resume. A query always remains a query, never a new submission.
            if run.control_version != task.version:
                if error.code == "RESOURCE_DENIED":
                    if task.checking:
                        return
                    effect = runtime.effect_store.lookup(task.segment, None)
                    if effect is None or effect.state == "not_sent":
                        return
            # A failed status check, including loss of authorization before
            # the query, cannot be handled as a rejected write by on.error.
            task.outcome = _uncertain() if task.checking else error
            return
        if reply is _PAUSED_BEFORE_ADMISSION:
            if run.state == "running" and run.control_version == task.version:
                task.awaiting_resume = True
                runtime.signal(run.id, "pause")
            return
        if reply["state"] in {"running", "accepted", "paused"}:
            task.checking = True
            task.due = time.monotonic() + 0.05
            if (
                reply["state"] == "paused"
                and run.state == "running"
                and run.control_version == task.version
            ):
                runtime.signal(run.id, "pause")
        elif reply["state"] == "sent" and reply["cleanup"] in {"notRequired", "succeeded"}:
            self._reservations[task.run_id].sent(task)
            task.outcome = {key: reply[key] for key in ("segmentId", "state", "cleanup")}
        elif reply["state"] == "rejected":
            task.outcome = DeskWeaveError("RESOURCE_DENIED", "桌面 Agent 拒绝了输入段。")
        else:
            task.outcome = _uncertain()

    def _launch(self, runtime, task):
        future = task.future = Future()
        self._active = task

        def work():
            try:
                reply = self._exchange(runtime, task)
            except BaseException as error:
                # The scheduler follows this future, not the executor's own.
                # An interrupted worker must also unblock the next lease.
                code = error.code if isinstance(error, DeskWeaveError) else "EFFECT_UNCERTAIN"
                future.set_exception(DeskWeaveError(code, "桌面输入未完成。"))
                if not isinstance(error, Exception):
                    raise
            else:
                future.set_result(reply)
            finally:
                runtime.wake()

        def dispatch():
            if runtime._thread is None:
                work()
            else:
                try:
                    self._worker.submit(work)
                except RuntimeError:
                    future.set_exception(_lost())
                    runtime.wake()

        return dispatch

    def _held_task(self, run, owner):
        # A parallel call waits its turn. If the owner itself joins a
        # blocked call, fail that input instead of waiting on each other.
        waiting = [owner]
        seen = set()
        while waiting:
            identity = waiting.pop()
            if identity in seen or identity not in run.frames:
                continue
            seen.add(identity)
            task = self._pending.get((run.id, identity))
            if task is not None:
                if identity != owner and task.outcome is None:
                    task.outcome = DeskWeaveError("DESKTOP_BUSY", "其他调用仍按住键鼠。")
                return task
            frame = run.frames[identity]
            if frame.phase.get("child"):
                waiting.append(frame.phase["child"])
            if frame.state == "collecting":
                waiting.extend(frame.children)
        return None

    def advance(self, runtime):
        """Sample completions under the step lock. Run IPC after releasing it."""
        if self._active is not None:
            task = self._active
            if not task.future.done() or task.run_id in runtime._operating:
                return
            run = runtime._active.get(task.run_id)
            if run is not None and self._pending.get(task.key) is task:
                self._exchange_done(runtime, task, run)
            task.future = None
            self._active = None

        if not self._pending:
            return
        task = next(iter(self._pending.values()))
        run = runtime._active.get(task.run_id)
        if (
            run is None
            or run.state != "running"
            or run.id in runtime._faults
            or run.id in runtime._operating
            or runtime.held_for_lease(run.id)
            or runtime.emergency_for(run.id) is not None
        ):
            return
        slot = self._reservations.get(run.id)
        if slot is not None and slot.owner is not None:
            task = self._held_task(run, slot.owner)
        if task is None or task.due > time.monotonic():
            return
        if task.outcome is not None:
            if isinstance(task.outcome, DeskWeaveError) and task.outcome.code == "ACCESS_DENIED":
                runtime._system_stop(
                    run, runtime.clock(), "cancelled", fault("ACCESS_DENIED", "运行授权已失效。")
                )
                return True
            if isinstance(task.outcome, DeskWeaveError) and task.outcome.code in {
                "EFFECT_UNCERTAIN",
                "SESSION_UNAVAILABLE",
                "TRANSPORT_CLOSED",
            }:
                runtime._system_stop(
                    run,
                    runtime.clock(),
                    "failed",
                    fault(task.outcome.code, "无法核实原桌面输入，运行已停止。"),
                )
                return True
            runtime._enqueue(*task.key)
            return
        if task.awaiting_resume and run.control_version == task.version:
            return
        task.awaiting_resume = False
        task.version = run.control_version
        return self._launch(runtime, task)

    def close(self):
        self._closed.set()
        active = self._active
        if active is not None:
            active.cancel.set()
        self._worker.shutdown(wait=True)
