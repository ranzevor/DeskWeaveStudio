"""Route the Engine's input segments through a durable workspace intent before IPC."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from deskweave.adapters.run_effects import conflict
from deskweave.contracts import validate
from deskweave.domain.execution_control import compute_segment_payload_hash, validate_segment_result
from deskweave.errors import DeskWeaveError
from deskweave.json import dumps, loads


def _unconfirmed():
    return DeskWeaveError(
        "EFFECT_UNCERTAIN",
        "输入段结果尚未核实，请通过原 Agent 查询该段回执。",
        retry="afterQuery",
    )


@dataclass(slots=True)
class _Submission:
    before_submit: Callable[[int], None]
    submitted: bool = False
    refusal: str | None = None
    not_admitted: bool = False


def _check_result(effect, result):
    validate_segment_result(result)
    if result["segmentId"] != effect.segment_id or result["agentEpoch"] != effect.agent_epoch:
        raise DeskWeaveError("AUTHENTICATION_FAILED", "输入段回执与原段或 Agent 实例不符。")


def _check_params(method, params, budget):
    validate(
        f"urn:deskweave:agent:1#/$defs/{method}/properties/params",
        params,
        checkpoint=budget.check_time,
    )
    if any("\x00" in params[key] for key in ("segmentId", "leaseId") if key in params):
        raise DeskWeaveError("INVALID_ARGUMENT", "输入段或租约标识不能含有空字符。")
    if method == "segment.submit":
        computed = compute_segment_payload_hash(
            params["targetToken"],
            params["operation"],
            params.get("trajectoryRef"),
            checkpoint=budget.check_time,
        )
        if computed != params["payloadHash"]:
            raise DeskWeaveError("INVALID_ARGUMENT", "输入段参数与摘要不符。")


@dataclass(slots=True)
class _Samples:
    active: int = 0
    issued: int = 0
    applied: int = 0


class RunEffects:
    def __init__(self, runtime, monitor):
        self.store = runtime.effect_store
        self.runtime = runtime
        self.monitor = monitor
        self._lock = threading.Lock()
        self._samples = {}

    @contextmanager
    def _sample(self, segment):
        # Only overlapping requests need ordering. Hold no lock during IPC.
        with self._lock:
            group = self._samples.setdefault(segment, _Samples())
            group.active += 1
            group.issued += 1
            index = group.issued
        try:
            yield group, index
        finally:
            with self._lock:
                group.active -= 1
                if not group.active:
                    del self._samples[segment]

    def _settle(self, effect, state, result=None, *, sample=None, recovery=None):
        # Dispatch and manual lookups finish local writes independently of
        # transport cancellation. Only the reconnect batch can expire here.
        with self.runtime.effect_update(recovery):
            if sample is not None:
                group, index = sample
                # Cleanup can cycle between pending and failed, including a
                # complete retry with no visible change. Preserve the newer
                # observation unless this one proves cleanup has finished.
                if index < group.applied and result["cleanup"] in {"pending", "failed"}:
                    result = None
            try:
                current, version = self.store.settle(effect, state, result, recovery)
            except DeskWeaveError as error:
                if error.code != "STORAGE_ERROR" or result is None:
                    raise
                # Retry the idempotent write of the authenticated receipt only.
                if recovery is not None:
                    recovery.check_time()
                current, version = self.store.settle(effect, state, result, recovery)
            if sample is not None:
                group.applied = max(group.applied, index)
            self.runtime.effect_version(effect.run_id, version)
            if current.state not in {"in_flight", "uncertain"}:
                self.monitor.finish_segment(current)
        return current

    def _received(self, effect, result, check_connection, sample, *, recovery=None):
        _check_result(effect, result)
        state = result["state"]
        if state in {"accepted", "running", "paused"}:
            if recovery is not None:
                # A new session cannot resume an interrupted run's live segment.
                raise _unconfirmed()
            current = self._settle(effect, "in_flight")
            if current.state == "in_flight":
                try:
                    check_connection(effect)
                except (DeskWeaveError, OSError):
                    current = self._settle(effect, "uncertain")
        elif state == "uncertain":
            current = self._settle(effect, state, result, sample=sample, recovery=recovery)
        else:
            current = self._settle(effect, state, result, recovery=recovery)
        saved = current.receipt()
        if saved is not None:
            _check_result(current, saved)
            return saved
        if current.state != "in_flight":
            raise _unconfirmed()
        return result

    def _lookup(self, effect, epoch, exchange, check_connection, *, recovery=None):
        # A live pause contains an ephemeral pauseId. Never reconstruct it from disk.
        if effect.agent_epoch != epoch:
            raise _unconfirmed()
        stored = effect.receipt()
        if stored is not None:
            _check_result(effect, stored)
            if stored["state"] != effect.state:
                raise DeskWeaveError("STORAGE_CORRUPT", "输入段与保存的回执状态不符。")
            if effect.state in {"sent", "rejected"} or stored["cleanup"] not in {
                "pending",
                "failed",
            }:
                return stored
        if effect.state in {"rejected", "not_sent"}:
            # A refused submission must not adopt a receipt from a previous lease.
            raise DeskWeaveError("RESOURCE_DENIED", "此输入段未派发或已被拒绝。")
        with self._sample(effect.segment_id) as sample:
            try:
                result = exchange("segment.status", effect.status_params())
            except DeskWeaveError as error:
                if error.code in {
                    "INVALID_ARGUMENT",
                    "METHOD_UNAVAILABLE",
                    "CAPABILITY_NOT_IMPLEMENTED",
                }:
                    # Missing/evicted receipts and Agents without bound queries
                    # give no evidence about dispatch. Never retry without the binding.
                    raise _unconfirmed() from error
                raise
            return self._received(effect, result, check_connection, sample, recovery=recovery)

    def reconcile(self, connection, budget):
        from deskweave.process.control import remaining

        agent = connection.agent

        def exchange(method, params):
            _check_params(method, params, budget)
            return agent._run_effect_status(
                params, timeout=min(2, remaining(budget)), cancel=budget.cancel
            )

        for effect in self.store.interrupted(connection.epoch, budget, limit=64):
            self.monitor.check_agent(agent, connection.epoch, connection.session)
            try:
                # Re-read the intent and share sample ordering with manual lookups.
                if self.store.lookup(effect.segment_id, budget) == effect:
                    self._lookup(effect, connection.epoch, exchange, None, recovery=budget)
            except (DeskWeaveError, OSError, ExceptionGroup):
                # A missing, unsupported or mismatched receipt says nothing
                # about the next segment, or whether this segment was sent.
                budget.check_time()

    def call(self, agent, method, payload, budget, exchange):
        self.store.require_independent()
        epoch, session = agent.epoch, agent.session
        self.monitor.check_agent(agent, epoch, session)

        def check_connection(effect):
            self.monitor.check_agent(agent, epoch, session)
            run, verify = self.monitor.input_owner(agent, effect.lease_id, effect.generation)
            if run != effect.run_id:
                raise _unconfirmed()
            verify()

        # The hash and the wire message must refer to the same frozen arguments.
        params = loads(dumps(payload, checkpoint=budget.check_time), checkpoint=budget.check_time)
        _check_params(method, params, budget)
        original = self.store.lookup(params["segmentId"], budget)
        if original is not None:
            original.check(params)
            if method == "segment.submit" and epoch != original.agent_epoch:
                raise conflict()
            if method == "segment.status" or original.state != "not_sent":
                return self._lookup(original, epoch, exchange, check_connection)
        if method == "segment.status":
            return exchange(method, params)

        run_id, authorize = self.monitor.input_owner(agent, params["leaseId"], params["generation"])
        if authorize is not None:
            authorize()
        with self.runtime.effect_update(budget):
            if authorize is not None:
                running = self.runtime.input_permit(run_id)
                authorize()
            effect, version = self.store.reserve(params, epoch, run_id, budget)
            if version is not None:
                self.runtime.effect_version(run_id, version)

        if effect is None:
            # Existing low-level callers may have a standalone desktop lease
            # with no accepted Engine run and thus no runEffects collection.
            return exchange(method, params)
        if version is None:
            return self._lookup(effect, epoch, exchange, check_connection)

        def check_write(deadline_ms):
            budget.check_time()
            authorize()
            if self.runtime.text_inputs is not None:
                self.runtime.text_inputs.check_submission(self.runtime, effect, deadline_ms)
            budget.check_time()

        def before_submit(deadline_ms):
            self.monitor.mark_segment(run_id, params)
            running(lambda: check_write(deadline_ms))

        attempt = _Submission(before_submit)
        try:
            with self._sample(effect.segment_id) as sample:
                result = exchange(method, params, attempt)
                return self._received(effect, result, check_connection, sample)
        except BaseException as error:
            # Lease loss, an emergency or a timeout can also interrupt a
            # partially dispatched segment. A transport error code is not a receipt.
            if not attempt.submitted or (
                attempt.not_admitted and attempt.refusal == "DESKTOP_BUSY"
            ):
                self._settle(effect, "not_sent")
                raise
            if attempt.not_admitted or attempt.refusal in {
                "REQUEST_CONFLICT",
                "METHOD_UNAVAILABLE",
            }:
                self._settle(effect, "rejected")
                raise
            self._settle(effect, "uncertain")
            if not isinstance(error, Exception):
                raise
            raise _unconfirmed() from error
