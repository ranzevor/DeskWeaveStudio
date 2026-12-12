"""X11 status probes within the authenticated host's pending confirmation exchange."""

from __future__ import annotations

import os
import threading

from deskweave.domain.execution_control import validate_emergency_status_result
from deskweave.engine import _x11_emergency as x11
from deskweave.errors import DeskWeaveError
from deskweave.process import _wire as wire
from deskweave.process.control import remaining
from deskweave.transport.native._common import Budget, Cancellation

from .emergency import HostEmergencyWindow, _WindowPeer


def _mismatch():
    return DeskWeaveError("AUTHENTICATION_FAILED", "X11 确认期间的急停状态复核不匹配。")


class X11HostWindow(HostEmergencyWindow):
    def __init__(self, host, binding, display, pointer_device):
        super().__init__(host, binding, display)
        self._pointer_device = pointer_device
        self._pid, self._thread = os.getpid(), threading.current_thread()
        self._used = False

    def confirm_rearm(self, expected_generation: int, *, timeout=30, cancel=None):
        if self._pid != os.getpid() or self._thread is not threading.current_thread() or self._used:
            raise DeskWeaveError("RESOURCE_DENIED", "请在原窗口线程重新发起急停确认。")
        control = self._host.control
        budget = Budget(timeout, Cancellation(cancel, control._stopped))
        budget.deadline = min(budget.deadline, self._host.grant.binding.expires_at)
        self._used = True
        probe = _StatusProbe(control._control, budget)
        with x11.confirmation_scope(self._native, self._pointer_device, probe, budget) as native:
            self._validate_generation(expected_generation)
            return self._confirm_rearm(native, expected_generation, budget, x11_probe=probe)

    def close(self):
        self._used = True
        super().close()


class _StatusProbe:
    def __init__(self, channel, budget):
        self.channel, self.budget = channel, budget
        self.nonce = None
        self.sequence = 0
        self.interrupted = False

    def emergency_status(self, *, timeout, cancel):
        # The control lock is held by rearm. Only its confirm command can be polled,
        # without starting another control request or consuming its request number.
        if self.nonce is None:
            raise _mismatch()
        budget = Budget(timeout, cancel)
        budget.deadline = min(budget.deadline, self.budget.deadline)
        self.sequence += 1
        self.interrupted = True
        self.channel.send({"windowPoll": self.nonce, "sequence": self.sequence}, budget=budget)
        reply = self.channel.receive(budget=budget)
        wire.fields(reply, ("windowStatus", "sequence", "status"))
        if (
            reply["windowStatus"] != self.nonce
            or type(reply["sequence"]) is not int
            or reply["sequence"] != self.sequence
        ):
            raise _mismatch()
        self.interrupted = False
        if reply["status"] is None:
            # Acknowledge refusal before the Engine returns the original control error.
            raise DeskWeaveError("RESOURCE_DENIED", "X11 急停状态复核未通过。")
        return validate_emergency_status_result(reply["status"], checkpoint=budget.check_time)


class X11WindowPeer(_WindowPeer):
    def __init__(self, channel, window_id, generation, budget, context, agent, authorize):
        super().__init__(channel, window_id, generation, budget)
        self._agent, self._authorize = agent, authorize
        self._context = x11.validate_context(context, checkpoint=budget.check_time)
        x11.check_window_context(self._context, window_id)
        self._check_context()

    def _check_context(self):
        self._authorize()
        if x11.read_context(self._agent, self.budget) != self._context:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "X11 确认窗口所属的桌面已变化。")
        self._authorize()

    def confirm_rearm(self, expected_generation, checkpoint):
        super().confirm_rearm(expected_generation, checkpoint)
        # Do not recurse into the Agent while its guarded frame holds the send lock.
        # The Agent revalidates the live Xorg endpoint on registration and redemption.
        self._check_context()
        return True

    def _read_reply(self, command, nonce):
        if command != "confirm":
            return super()._read_reply(command, nonce)
        sequence = 0
        failure = None
        while True:
            reply = self.channel.receive(budget=self.budget)
            if failure is not None:
                wire.fields(reply, ("windowReply", "ok"))
                if reply["windowReply"] != nonce or reply["ok"] is not False:
                    raise _mismatch()
                raise failure
            if "windowPoll" not in reply:
                if not sequence and reply.get("ok") is True:
                    raise _mismatch()
                return reply
            wire.fields(reply, ("windowPoll", "sequence"))
            sequence += 1
            if (
                reply["windowPoll"] != nonce
                or type(reply["sequence"]) is not int
                or reply["sequence"] != sequence
            ):
                raise _mismatch()
            try:
                self._authorize()
                status = self._agent.emergency_status(
                    timeout=min(0.5, remaining(self.budget)), cancel=self.budget.cancel
                )
                self._authorize()
                x11.check_status(status, self.generation)
            except DeskWeaveError as error:
                status, failure = None, error
            self.channel.send(
                {"windowStatus": nonce, "sequence": sequence, "status": status},
                budget=self.budget,
            )
