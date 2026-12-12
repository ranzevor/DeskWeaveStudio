"""Local X11 host binding for ordinary, completed-cleanup emergency rearm."""

from __future__ import annotations

import os
import re
import secrets
import threading
import time
from contextlib import closing, contextmanager

from deskweave.engine._x11_display import Display, completion_budget
from deskweave.engine._x11_pointer import PhysicalPointer
from deskweave.engine.emergency import (
    EmergencyWindow,
    _check_bound_agent,
    _check_session,
    confirm_window_rearm,
)
from deskweave.errors import DeskWeaveError
from deskweave.process.control import remaining
from deskweave.transport.native._common import Budget, Cancellation


def validate_context(value, *, checkpoint):
    checkpoint()
    fields = ("displayDevice", "displayInode", "displayCtimeNs", "revision")
    if (
        type(value) is not dict
        or set(value) != {"displayNumber", "screen", *fields}
        or type(value["displayNumber"]) is not int
        or not 0 <= value["displayNumber"] < 65536
        or type(value["screen"]) is not int
        or not 0 <= value["screen"] < 256
        or not all(
            type(value[key]) is str
            and re.fullmatch(r"0|[1-9][0-9]{0,19}", value[key])
            and int(value[key]) < 2**64
            for key in fields
        )
    ):
        raise DeskWeaveError("INVALID_ARGUMENT", "X11 窗口上下文无效。")
    return value


def validate_window_request(xid, pointer_device):
    if type(xid) is not int or not 0 < xid < 2**32:
        raise ValueError("X11 窗口编号无效。")
    if type(pointer_device) is not str or not re.fullmatch(
        r"/dev/input/event[0-9]+", pointer_device
    ):
        raise ValueError("请指定本地鼠标的输入事件设备。")


def read_context(agent, budget):
    try:
        return agent.call(
            "emergency.xorg.context",
            {},
            timeout=remaining(budget),
            cancel=budget.cancel,
            validator=validate_context,
        )
    except DeskWeaveError as error:
        if error.code == "METHOD_UNAVAILABLE":
            raise DeskWeaveError(
                "CAPABILITY_NOT_IMPLEMENTED", "当前 Agent 尚未提供 X11 窗口核验。"
            ) from error
        raise


def _window_prefix(context):
    return f"x11:{context['displayDevice']}:{context['displayInode']}:{context['revision']}:"


def check_window_context(context, window_id):
    # The Agent applies Xorg checks only to X11 origins. Match its canonical XID and nonce.
    prefix = _window_prefix(context)
    if not window_id.startswith(prefix) or not re.fullmatch(
        r"(?!00000000:)[0-9a-f]{8}:[0-9a-f]{32}", window_id[len(prefix) :]
    ):
        raise DeskWeaveError("RESOURCE_DENIED", "X11 确认窗口与当前桌面不匹配。")


def bind_x11_emergency_window(engine, session, xid, *, pointer_device, timeout, cancel):
    validate_window_request(xid, pointer_device)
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
    _check_bound_agent(engine, agent, binding)
    context = read_context(agent, budget)
    native = Display(context, xid, budget)
    try:
        _check_session(engine, session, budget)
        _check_bound_agent(engine, agent, binding)
        return X11EmergencyWindow(engine, session, native, agent, binding, pointer_device)
    except BaseException:
        native.close()
        raise


class X11EmergencyWindow(EmergencyWindow):
    def __init__(self, engine, session, native, agent, binding, pointer_device):
        super().__init__(engine, session, native)
        self._agent, self._binding = agent, binding
        self._thread, self._pid = threading.current_thread(), os.getpid()
        self._pointer_device = pointer_device
        self._used = False

    def confirm_rearm(self, expected_generation, *, timeout=30, cancel=None):
        if self._pid != os.getpid() or self._thread is not threading.current_thread() or self._used:
            raise DeskWeaveError("RESOURCE_DENIED", "请在原窗口线程重新发起急停确认。")
        self._used = True
        engine = self._engine
        budget = Budget(timeout, Cancellation(cancel, engine._desktop_stopping))

        def authorize():
            _check_session(engine, self._session, budget)
            _check_bound_agent(engine, self._agent, self._binding)

        with confirmation_scope(self._native, self._pointer_device, self._agent, budget) as native:
            return confirm_window_rearm(
                engine,
                self._session.client_id,
                native,
                expected_generation,
                budget,
                authorize,
            )


@contextmanager
def confirmation_scope(display, pointer_device, agent, budget):
    # Release the X11 grab only after finishing the held-input check, even on cancellation.
    with closing(display):
        try:
            yield Confirmation(display, pointer_device, agent, budget)
        finally:
            display.finish_input(completion_budget(budget))


def check_status(status, expected_generation):
    if (
        status["state"] != "locked"
        or status["generation"] != expected_generation
        or status["requiresManualTakeover"]
        or status["cleanup"] not in {"succeeded", "notRequired"}
    ):
        raise DeskWeaveError("RESOURCE_DENIED", "急停代次或清理状态已变化。")


class Confirmation:
    def __init__(self, display, pointer_device, agent, budget):
        self._agent = agent
        self._display, self._pointer_device, self._budget = display, pointer_device, budget
        self.window_id = (
            f"{_window_prefix(display.context)}{display.xid:08x}:{secrets.token_hex(16)}"
        )
        self._pointer = None

    def check_foreground(self):
        self._display.check_origin(self._budget)
        if self._pointer is not None:
            self._pointer.check()

    def confirm_rearm(self, expected_generation, checkpoint):
        from deskweave.engine._x11_prompt import prompt

        next_check = 0

        def revalidate():
            nonlocal next_check
            checkpoint()
            if time.monotonic() >= next_check:
                status = self._agent.emergency_status(
                    timeout=min(0.5, remaining(self._budget)), cancel=self._budget.cancel
                )
                check_status(status, expected_generation)
                next_check = time.monotonic() + 0.2

        revalidate()
        with PhysicalPointer(self._display, self._pointer_device) as pointer:
            self._pointer = pointer
            return prompt(self._display, pointer, expected_generation, self._budget, revalidate)
