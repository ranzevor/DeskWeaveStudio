"""Trusted desktop host entry points for local emergency rearm confirmation."""

from __future__ import annotations

import sys

from deskweave.engine.service import Session
from deskweave.errors import DeskWeaveError
from deskweave.process.control import remaining
from deskweave.transport.native._common import Budget, Cancellation, Resource


def _bind_native_window(hwnd):
    if sys.platform != "win32":
        raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "此确认窗口需要 Windows 桌面。")
    from deskweave.engine._windows_emergency import NativeWindow

    return NativeWindow(hwnd)


def _check_session(engine, session, budget):
    budget.acquire(engine._mutex)
    try:
        if (
            type(session) is not Session
            or engine._sessions.get(session.id) is not session
            or session.local is not True
        ):
            raise DeskWeaveError("ACCESS_DENIED", "解除急停需要当前有效的本地宿主会话。")
        session.revalidate()
    finally:
        engine._mutex.release()


def bind_windows_emergency_window(engine, session, hwnd):
    _check_session(engine, session, Budget(10, engine._desktop_stopping))
    return EmergencyWindow(engine, session, _bind_native_window(hwnd))


def _check_bound_agent(engine, agent, binding):
    if (
        engine._desktop_agent is not agent
        or not all(binding)
        or (agent.epoch, agent.session) != binding
        or not agent.running
        or agent.workspace_id != engine.workspace.id
    ):
        raise DeskWeaveError("SESSION_UNAVAILABLE", "绑定窗口的桌面 Agent 连接已变化。")


def read_kde_context(agent, budget):
    from deskweave.engine._kde_emergency import validate_context

    try:
        return agent.call(
            "emergency.kde.context",
            {},
            timeout=remaining(budget),
            cancel=budget.cancel,
            validator=validate_context,
        )
    except DeskWeaveError as error:
        if error.code == "METHOD_UNAVAILABLE":
            raise DeskWeaveError(
                "CAPABILITY_NOT_IMPLEMENTED", "当前 Agent 尚未提供 KDE 窗口核验。"
            ) from error
        raise


def bind_kde_emergency_window(engine, session, *, timeout=10, cancel=None):
    if sys.platform != "linux":
        raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "此确认窗口需要 KDE Wayland 桌面。")
    from deskweave.engine._kde_emergency import NativeWindow

    budget = Budget(timeout, Cancellation(cancel, engine._desktop_stopping))
    _check_session(engine, session, budget)
    budget.acquire(engine._desktop_lock)
    try:
        agent = engine._desktop_agent
        if agent is None or not agent.running:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 尚未连接。")
        binding = agent.epoch, agent.session
    finally:
        engine._desktop_lock.release()

    def authorize():
        _check_session(engine, session, budget)
        _check_bound_agent(engine, agent, binding)

    authorize()
    context = read_kde_context(agent, budget)
    authorize()
    native = NativeWindow(context, budget)
    try:
        authorize()
        return KdeEmergencyWindow(engine, session, native, agent, binding)
    except BaseException:
        native.close()
        raise


class EmergencyWindow(Resource):
    def __init__(self, engine, session, native):
        self._engine = engine
        self._session = session
        self._native = native

    def confirm_rearm(self, expected_generation: int, *, timeout=30, cancel=None) -> dict:
        engine = self._engine
        budget = Budget(timeout, Cancellation(cancel, engine._desktop_stopping))
        return confirm_window_rearm(
            engine,
            self._session.client_id,
            self._native,
            expected_generation,
            budget,
            lambda: _check_session(engine, self._session, budget),
        )

    def close(self):
        self._native.close()


class KdeEmergencyWindow(EmergencyWindow):
    def __init__(self, engine, session, native, agent, binding):
        super().__init__(engine, session, native)
        self._agent = agent
        self._binding = binding

    def confirm_rearm(self, expected_generation: int, *, timeout=30, cancel=None) -> dict:
        from deskweave.engine._kde_emergency import Confirmation

        engine = self._engine
        budget = Budget(timeout, Cancellation(cancel, engine._desktop_stopping))

        def authorize():
            _check_session(engine, self._session, budget)
            _check_bound_agent(engine, self._agent, self._binding)

        return confirm_window_rearm(
            engine,
            self._session.client_id,
            Confirmation(self._native, budget),
            expected_generation,
            budget,
            authorize,
        )


def confirm_window_rearm(
    engine,
    client_id,
    native,
    expected_generation,
    budget,
    check_authorization,
    *,
    check_submission=None,
):
    if type(expected_generation) is not int or not 0 <= expected_generation <= 2**53 - 1:
        raise ValueError("急停确认代次无效。")
    budget.acquire(engine._desktop_lock)
    try:
        agent = engine._desktop_agent
        if agent is None or not agent.running:
            raise DeskWeaveError("SESSION_UNAVAILABLE", "桌面 Agent 尚未连接。")
        if agent.authority.submit_local_emergency_signature is None:
            raise DeskWeaveError("RESOURCE_DENIED", "本地宿主尚未配置急停确认签名。")
        connection = (agent.epoch, agent.session)
    finally:
        engine._desktop_lock.release()

    def check_connection():
        check_authorization()
        if (
            engine._desktop_agent is not agent
            or not all(connection)
            or (agent.epoch, agent.session) != connection
            or agent.workspace_id != engine.workspace.id
            or not agent.running
        ):
            raise DeskWeaveError("RESOURCE_DENIED", "急停确认的桌面 Agent 连接已变化。")

    def check_origin():
        check_connection()
        native.check_foreground()
        check_authorization()
        budget.check_time()

    def check_generation():
        status = agent.emergency_status(timeout=remaining(budget), cancel=budget.cancel)
        if status["state"] != "locked" or status["generation"] != expected_generation:
            raise DeskWeaveError("RESOURCE_DENIED", "当前急停代次已变化。")
        if status["requiresManualTakeover"] or status["cleanup"] not in {
            "succeeded",
            "notRequired",
        }:
            raise DeskWeaveError("RESOURCE_DENIED", "急停输入清理尚未确认。")

    check_origin()
    check_generation()
    check_origin()
    if native.confirm_rearm(expected_generation, check_connection) is not True:
        raise DeskWeaveError("CANCELLED", "已取消解除急停。")
    check_origin()
    check_generation()
    origin = {
        "window_id": native.window_id,
        "client_id": client_id,
        "revalidate": check_origin,
        "cancel": budget.cancel,
    }
    grant = agent.register_emergency_confirmation(
        "emergency.rearm", expected_generation, timeout=remaining(budget), **origin
    )
    check_origin()
    if check_submission is not None:

        def authorize_submission():
            check_connection()
            check_submission()
            check_connection()
            budget.check_time()

        origin["before_submit"] = authorize_submission
    return agent.redeem_emergency_confirmation(
        "emergency.rearm", expected_generation, grant, timeout=remaining(budget), **origin
    )
