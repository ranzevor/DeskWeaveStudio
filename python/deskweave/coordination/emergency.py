"""Native window-host control messages on the authenticated workspace connection."""

from __future__ import annotations

import math
import re
import secrets
import sys
import time

from deskweave.domain.execution_control import (
    validate_emergency_status_result,
    validate_emergency_unlock_result,
)
from deskweave.engine.emergency import confirm_window_rearm, read_kde_context
from deskweave.errors import DeskWeaveError
from deskweave.process import _wire as wire
from deskweave.process.control import RemoteFailure, acquire_control, dispatching_for, remaining
from deskweave.transport.native._common import Budget, Cancellation, Resource


def _window_host_required():
    return DeskWeaveError("ACCESS_DENIED", "当前进程没有对应的受信窗口宿主授权。")


def _validate_binding(binding):
    fields = ("agentEpoch", "agentSession", "clientId")
    wire.fields(binding, (*fields, "authorizationVersion"))
    if (
        any(type(binding[key]) is not str or not binding[key] for key in fields)
        or type(binding["authorizationVersion"]) is not int
        or binding["authorizationVersion"] < 1
    ):
        raise DeskWeaveError("AUTHENTICATION_FAILED", "急停窗口授权标识无效。")


def read_window_status(host, agent_epoch, timeout, cancel):
    if not host.grant.binding.emergency_window:
        raise _window_host_required()
    return _read_window_status(
        host, agent_epoch, Budget(timeout, Cancellation(cancel, host.control._stopped))
    )


def _read_window_status(host, agent_epoch, budget):
    result = host.control._call(
        "host.emergency.status",
        {"agentEpoch": agent_epoch, "deadline": budget.deadline},
        timeout=remaining(budget),
        cancel=budget.cancel,
    )
    wire.fields(result, ("binding", "status"))
    _validate_binding(result["binding"])
    validate_emergency_status_result(result["status"])
    return result


def bind_macos_window(host, timeout, cancel):
    if not host.grant.binding.macos_emergency_window:
        raise _window_host_required()
    from deskweave.engine import _macos_emergency as mac

    budget = Budget(timeout, Cancellation(cancel, host.control._stopped))
    budget.deadline = min(budget.deadline, host.grant.binding.expires_at)

    def bind(checks):
        original = _read_window_status(host, None, budget)["binding"]
        checks.check_foreground()
        current = _read_window_status(host, original["agentEpoch"], budget)["binding"]
        if current != original:
            raise DeskWeaveError("ACCESS_DENIED", "macOS 窗口或客户端授权已变化。")
        checks.check_foreground()
        return original

    with mac.window_interaction(), dispatching_for(host.control):
        budget.check_time()
        native = mac.NativeWindow(budget)
        try:
            binding = mac.run_control_exchange(native, budget, bind)
            return HostEmergencyWindow(host, binding, native)
        except BaseException:
            native.close()
            raise


def _read_binding(host, method, budget, validate_context):
    result = host.control._call(
        method,
        {"deadline": budget.deadline},
        timeout=remaining(budget),
        cancel=budget.cancel,
    )
    wire.fields(result, ("binding", "context"))
    _validate_binding(result["binding"])
    validate_context(result["context"], checkpoint=budget.check_time)
    return result


def bind_x11_window(host, xid, pointer_device, timeout, cancel):
    if not host.grant.binding.x11_emergency_window:
        raise _window_host_required()
    if sys.platform != "linux":
        raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "此确认窗口需要 Linux X11 桌面。")
    from deskweave.engine import _x11_emergency as x11

    from ._x11_emergency import X11HostWindow

    x11.validate_window_request(xid, pointer_device)
    budget = Budget(timeout, Cancellation(cancel, host.control._stopped))
    budget.deadline = min(budget.deadline, host.grant.binding.expires_at)

    def read_binding():
        return _read_binding(host, "host.emergency.xorg.context", budget, x11.validate_context)

    original = read_binding()
    display = x11.Display(original["context"], xid, budget)
    try:
        if read_binding() != original:
            raise DeskWeaveError("ACCESS_DENIED", "X11 桌面或窗口授权已变化。")
        display.check_origin(budget)
        return X11HostWindow(host, original["binding"], display, pointer_device)
    except BaseException:
        display.close()
        raise


def bind_kde_window(host, timeout, cancel):
    if not host.grant.binding.kde_emergency_window:
        raise _window_host_required()
    if sys.platform != "linux":
        raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "此确认窗口需要 KDE Wayland 桌面。")
    from deskweave.engine._kde_emergency import Confirmation, NativeWindow, validate_context

    budget = Budget(timeout, Cancellation(cancel, host.control._stopped))
    budget.deadline = min(budget.deadline, host.grant.binding.expires_at)

    def read_binding():
        return _read_binding(host, "host.emergency.kde.context", budget, validate_context)

    original = read_binding()
    native = NativeWindow(original["context"], budget)
    try:
        # BIND may block while the Agent, grant or compositor changes.
        if read_binding() != original:
            raise DeskWeaveError("ACCESS_DENIED", "KDE 桌面或窗口授权已变化。")
        Confirmation(native, budget).check_foreground()
        return HostEmergencyWindow(host, original["binding"], native)
    except BaseException:
        native.close()
        raise


class HostEmergencyWindow(Resource):
    def __init__(self, host, binding, native):
        self._host, self._binding, self._native = host, binding, native

    @property
    def agent_epoch(self):
        return self._binding["agentEpoch"]

    def status(self, *, timeout=10, cancel=None):
        return self._host.emergency_status(
            agent_epoch=self.agent_epoch, timeout=timeout, cancel=cancel
        )

    @staticmethod
    def _validate_generation(expected_generation):
        if type(expected_generation) is not int or not 0 <= expected_generation <= 2**53 - 1:
            raise ValueError("急停确认代次无效。")

    def confirm_rearm(self, expected_generation: int, *, timeout=30, cancel=None):
        self._validate_generation(expected_generation)
        control = self._host.control
        budget = Budget(timeout, Cancellation(cancel, control._stopped))
        native = self._native
        if self._host.grant.binding.macos_emergency_window:
            from deskweave.engine import _macos_emergency as mac

            budget.deadline = min(budget.deadline, self._host.grant.binding.expires_at)
            with mac.window_interaction(), dispatching_for(control):
                return mac.run_control_exchange(
                    native,
                    budget,
                    lambda checks: self._confirm_rearm(checks, expected_generation, budget),
                )
        if self._host.grant.binding.kde_emergency_window:
            from deskweave.engine._kde_emergency import Confirmation

            budget.deadline = min(budget.deadline, self._host.grant.binding.expires_at)
            native = Confirmation(native, budget)
        return self._confirm_rearm(native, expected_generation, budget)

    def _confirm_rearm(self, native, expected_generation, budget, *, x11_probe=None):
        control = self._host.control
        prompted = accepted = may_submit = False
        local_error = None

        def reply(command):
            nonlocal prompted, accepted, may_submit, local_error
            wire.fields(command, ("windowCommand", "windowId", "generation", "nonce"))
            nonce = command["nonce"]
            if (
                command["windowId"] != native.window_id
                or type(command["generation"]) is not int
                or command["generation"] != expected_generation
                or type(nonce) is not str
                or len(nonce) != 32
                or command["windowCommand"] not in ("foreground", "confirm", "submit")
                or command["windowCommand"] == "confirm"
                and prompted
                or command["windowCommand"] == "submit"
                and not accepted
            ):
                raise DeskWeaveError("AUTHENTICATION_FAILED", "急停窗口核验请求不匹配。")
            try:
                if local_error is None:
                    native.check_foreground()
                    if command["windowCommand"] == "confirm":
                        prompted = True
                        if x11_probe is not None:
                            x11_probe.nonce = nonce
                        if native.confirm_rearm(expected_generation, budget.check_time) is not True:
                            raise DeskWeaveError("CANCELLED", "已取消解除急停。")
                        native.check_foreground()
                        accepted = True
                    budget.check_time()
                    if command["windowCommand"] == "submit":
                        may_submit = True
            except DeskWeaveError as error:
                if x11_probe is not None and x11_probe.interrupted:
                    # A missing or malformed nested reply leaves the frame stream unusable.
                    raise
                local_error = error
            return {"windowReply": nonce, "ok": local_error is None}

        acquire_control(control, budget)
        try:
            native.check_foreground()
            result = control._exchange(
                "host.emergency.rearm",
                {
                    "binding": self._binding,
                    **({"xorgContext": self._native.context} if x11_probe is not None else {}),
                    "windowId": native.window_id,
                    "generation": expected_generation,
                    "deadline": budget.deadline,
                },
                budget,
                window_reply=reply,
            )
            if not may_submit or local_error is not None:
                raise DeskWeaveError("AUTHENTICATION_FAILED", "执行服务未收到有效的本地确认。")
            return validate_emergency_unlock_result(result)
        except RemoteFailure as error:
            if error.code == "EFFECT_UNCERTAIN":
                raise DeskWeaveError(
                    error.code,
                    error.message,
                    retry=error.retry,
                    details={"agentEpoch": self.agent_epoch},
                ) from error
            if local_error is not None and error.code == "RESOURCE_DENIED":
                raise local_error from error
            raise
        except Exception as error:
            if may_submit:
                raise DeskWeaveError(
                    "EFFECT_UNCERTAIN",
                    "解除回执尚未核实，请查询原 Agent 的急停状态和代次。",
                    retry="afterQuery",
                    details={"agentEpoch": self.agent_epoch},
                ) from error
            if local_error is not None:
                raise local_error from error
            raise
        finally:
            control._lock.release()

    def close(self):
        self._native.close()


class _WindowPeer:
    def __init__(self, channel, window_id, generation, budget):
        self.channel, self.window_id, self.generation, self.budget = (
            channel,
            window_id,
            generation,
            budget,
        )

    def _request(self, command):
        nonce = secrets.token_hex(16)
        self.channel.send(
            {
                "windowCommand": command,
                "windowId": self.window_id,
                "generation": self.generation,
                "nonce": nonce,
            },
            budget=self.budget,
        )
        reply = self._read_reply(command, nonce)
        wire.fields(reply, ("windowReply", "ok"))
        if reply["windowReply"] != nonce or type(reply["ok"]) is not bool:
            raise DeskWeaveError("AUTHENTICATION_FAILED", "急停窗口核验应答不匹配。")
        if not reply["ok"]:
            raise DeskWeaveError("RESOURCE_DENIED", "当前窗口未确认解除急停。")

    def _read_reply(self, command, nonce):
        return self.channel.receive(budget=self.budget)

    def check_submission(self):
        self._request("submit")

    def check_foreground(self):
        self._request("foreground")

    def confirm_rearm(self, expected_generation, checkpoint):
        checkpoint()
        self._request("confirm")
        checkpoint()
        return True


def dispatch_emergency(runtime, state, method, params, budget):
    host, engine = state.host, runtime.authority.engine
    reading = method == "host.emergency.status"
    binding_kde = method == "host.emergency.kde.context"
    binding_x11 = method == "host.emergency.xorg.context"
    if (
        not host.binding.emergency_window
        or (binding_kde and not host.binding.kde_emergency_window)
        or (binding_x11 and not host.binding.x11_emergency_window)
    ):
        raise _window_host_required()
    if reading:
        wire.fields(params, ("agentEpoch", "deadline"))
    elif binding_kde or binding_x11:
        wire.fields(params, ("deadline",))
    else:
        fields = ("binding", "windowId", "generation", "deadline")
        wire.fields(
            params, (*fields, "xorgContext") if host.binding.x11_emergency_window else fields
        )
    deadline = params["deadline"]
    if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= 0:
        raise DeskWeaveError("INVALID_ARGUMENT", "窗口操作期限无效。")
    now = time.monotonic()
    if host.binding.expires_at <= now:
        raise _window_host_required()
    if deadline <= now:
        raise DeskWeaveError("DEADLINE_EXCEEDED", "窗口操作已超时。")
    # The complete request has passed the idle frame deadline. Its operation and final
    # reply now share the caller's same-machine monotonic deadline and host grant.
    budget.deadline = min(deadline, host.binding.expires_at)
    budget.cancel = runtime.cancel

    def check_host():
        runtime.checked_host(host)
        if (
            not host.binding.emergency_window
            or host.binding.peer != state.channel.peer
            or state.channel not in host.channels
            or not runtime.published.is_set()
        ):
            raise _window_host_required()

    budget.acquire(runtime.guard)
    try:
        check_host()
        credential = runtime.host_client(host, budget)
        grant = runtime.authority.describe(credential)
        if not grant.policy.local:
            raise _window_host_required()
    finally:
        runtime.guard.release()
    budget.acquire(engine._desktop_lock)
    try:
        agent = engine._desktop_agent
        if agent is None or not agent.running or not agent.epoch or not agent.session:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 尚未连接。")
        binding = {
            "agentEpoch": agent.epoch,
            "agentSession": agent.session,
            "clientId": credential.client_id,
            "authorizationVersion": grant.version,
        }
    finally:
        engine._desktop_lock.release()

    def check_authorization():
        budget.acquire(runtime.guard)
        try:
            check_host()
            if (
                host.default_client is not credential
                or runtime.authority.authorization_version(credential) != grant.version
                or engine._desktop_agent is not agent
                or (agent.epoch, agent.session) != (binding["agentEpoch"], binding["agentSession"])
            ):
                raise DeskWeaveError("ACCESS_DENIED", "窗口宿主、客户端或 Agent 的授权已变化。")
        finally:
            runtime.guard.release()

    if binding_x11:
        from deskweave.engine._x11_emergency import read_context

        context = read_context(agent, budget)
        check_authorization()
        return {"binding": binding, "context": context}
    if binding_kde:
        context = read_kde_context(agent, budget)
        check_authorization()
        return {"binding": binding, "context": context}
    if reading:
        if params["agentEpoch"] not in (None, agent.epoch):
            raise DeskWeaveError("SESSION_UNAVAILABLE", "请求查询的原桌面 Agent 已变化。")
        status = agent.emergency_status(timeout=remaining(budget), cancel=budget.cancel)
        check_authorization()
        return {"binding": binding, "status": status}
    if (
        params["binding"] != binding
        or type(params["binding"].get("authorizationVersion")) is not int
    ):
        raise DeskWeaveError("ACCESS_DENIED", "急停确认与当前 Agent 或客户端授权不匹配。")
    window_id = params["windowId"]
    if type(window_id) is not str or not 1 <= len(window_id) <= 128 or "\x00" in window_id:
        raise DeskWeaveError("INVALID_ARGUMENT", "急停窗口身份无效。")
    if host.binding.macos_emergency_window and not re.fullmatch(
        r"macos:[1-9][0-9]*:[0-9a-f]{32}", window_id
    ):
        raise DeskWeaveError("RESOURCE_DENIED", "此授权仅适用于原 macOS 窗口。")
    if host.binding.kde_emergency_window:
        from deskweave.engine._kde_emergency import check_window_context

        check_window_context(read_kde_context(agent, budget), window_id)
        check_authorization()
    if host.binding.x11_emergency_window:
        from ._x11_emergency import X11WindowPeer

        window = X11WindowPeer(
            state.channel,
            window_id,
            params["generation"],
            budget,
            params["xorgContext"],
            agent,
            check_authorization,
        )
    else:
        window = _WindowPeer(state.channel, window_id, params["generation"], budget)
    return confirm_window_rearm(
        engine,
        credential.client_id,
        window,
        params["generation"],
        budget,
        check_authorization,
        check_submission=window.check_submission,
    )
