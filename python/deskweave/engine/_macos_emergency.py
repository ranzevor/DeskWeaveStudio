"""AppKit host binding and per-request system authentication for emergency rearm."""

from __future__ import annotations

import os
import queue
import secrets
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager

from deskweave.engine.emergency import (
    EmergencyWindow,
    _check_bound_agent,
    _check_session,
    confirm_window_rearm,
)
from deskweave.errors import DeskWeaveError
from deskweave.transport.native._common import Budget, Cancellation

# AppKit can re-enter the host while LocalAuthentication is presenting its prompt.
_confirming = threading.Lock()


def _denied():
    return DeskWeaveError("RESOURCE_DENIED", "发起确认的 macOS 窗口已失效或失去前台焦点。")


def _unavailable():
    return DeskWeaveError("SESSION_UNAVAILABLE", "当前 macOS 控制台登录会话不可用。")


def _require_main_thread():
    if threading.current_thread() is not threading.main_thread():
        raise _denied()


def _require_host():
    if sys.platform != "darwin":
        raise DeskWeaveError("CAPABILITY_NOT_IMPLEMENTED", "此确认窗口需要 macOS 桌面。")
    _require_main_thread()


@contextmanager
def window_interaction():
    _require_host()
    if not _confirming.acquire(blocking=False):
        raise DeskWeaveError("RESOURCE_DENIED", "当前 macOS 宿主正在确认解除急停。")
    try:
        yield
    finally:
        _confirming.release()


def _frameworks():
    try:
        import AppKit
        import CoreFoundation
        import Foundation
        import LocalAuthentication
        import Quartz
    except (ImportError, OSError) as error:
        raise DeskWeaveError(
            "CAPABILITY_NOT_IMPLEMENTED", "此 macOS 宿主未安装本地急停确认组件。"
        ) from error
    return AppKit, CoreFoundation, Foundation, LocalAuthentication, Quartz


def _active_session(graphics):
    session = graphics.CGSessionCopyCurrentDictionary()
    uid = os.geteuid()
    if (
        not session
        or session.get(graphics.kCGSessionUserIDKey) != uid
        or uid != os.getuid()
        or not session.get(graphics.kCGSessionOnConsoleKey)
        or not session.get(graphics.kCGSessionLoginDoneKey)
        or session.get("CGSSessionScreenIsLocked")
    ):
        raise _unavailable()
    return os.getpid(), uid, session.get(graphics.kCGSessionConsoleSetKey)


class NativeWindow:
    def __init__(self, budget):
        _require_main_thread()
        kit, self._loop, foundation, self.authentication, self._graphics = _frameworks()
        self._event_mask = kit.NSAnyEventMask
        self._event_mode = foundation.NSDefaultRunLoopMode
        self._date = foundation.NSDate
        if not foundation.NSThread.isMainThread():
            raise _denied()
        self._session = _active_session(self._graphics)
        self._app = kit.NSApplication.sharedApplication()
        self._workspace = kit.NSWorkspace.sharedWorkspace()
        self._window = self._app.keyWindow()
        if self._window is None:
            raise _denied()
        self._number = self._window.windowNumber()
        self.window_id = f"macos:{self._number}:{secrets.token_hex(16)}"
        self._invalid = threading.Event()
        self._observers = ExitStack()
        try:
            default = foundation.NSNotificationCenter.defaultCenter()
            for name in (
                kit.NSWindowWillCloseNotification,
                kit.NSWindowDidResignKeyNotification,
                kit.NSWindowDidResignMainNotification,
                kit.NSWindowWillMiniaturizeNotification,
                kit.NSWindowWillBeginSheetNotification,
            ):
                self._watch(default, name, self._window)
            self._watch(default, kit.NSApplicationDidResignActiveNotification, self._app)
            for name in (
                kit.NSWorkspaceSessionDidResignActiveNotification,
                kit.NSWorkspaceActiveSpaceDidChangeNotification,
                kit.NSWorkspaceWillSleepNotification,
                kit.NSWorkspaceScreensDidSleepNotification,
            ):
                self._watch(self._workspace.notificationCenter(), name, None)
            # A temporary switch can be reported by the workspace while the
            # host's synchronous signer is still waiting for an Agent reply.
            invalid = self._invalid
            pid = os.getpid()

            def activated(notification):
                info = notification.userInfo()
                running = info.get(kit.NSWorkspaceApplicationKey) if info else None
                if running is None or running.processIdentifier() != pid:
                    invalid.set()

            self._watch(
                self._workspace.notificationCenter(),
                kit.NSWorkspaceDidActivateApplicationNotification,
                None,
                activated,
            )
            self.drain(budget)
            self.check_foreground()
        except BaseException:
            self.close()
            raise

    def _watch(self, center, name, source, callback=None):
        # Retain only the invalidation flag in the notification block.
        invalid = self._invalid
        observer = center.addObserverForName_object_queue_usingBlock_(
            name, source, None, callback or (lambda _notification: invalid.set())
        )
        if observer is None:
            raise _unavailable()
        self._observers.callback(center.removeObserver_, observer)

    def check_foreground(self):
        _require_main_thread()
        if self._invalid.is_set():
            raise _denied()
        try:
            if self._session != _active_session(self._graphics):
                raise _unavailable()
            front = self._workspace.frontmostApplication()
            window = self._window
            if (
                front is None
                or front.processIdentifier() != os.getpid()
                or not self._app.isActive()
                or self._app.keyWindow() is not window
                or self._app.mainWindow() is not window
                or window.windowNumber() != self._number
                or self._number <= 0
                or not window.isKeyWindow()
                or not window.isVisible()
                or not window.isOnActiveSpace()
                or window.isMiniaturized()
                or window.parentWindow() is not None
                or window.attachedSheet() is not None
            ):
                raise _denied()
            # Check WindowServer independently of AppKit's cached window state.
            q = self._graphics
            entries = q.CGWindowListCopyWindowInfo(
                q.kCGWindowListOptionIncludingWindow, self._number
            )
            if (
                not entries
                or len(entries) != 1
                or entries[0].get(q.kCGWindowOwnerPID) != os.getpid()
                or entries[0].get(q.kCGWindowNumber) != self._number
                or not entries[0].get(q.kCGWindowIsOnscreen)
                or entries[0].get(q.kCGWindowAlpha, 0) <= 0
                or self._invalid.is_set()
            ):
                raise _denied()
        except BaseException:
            self._invalid.set()
            raise

    def poll(self, seconds):
        # The run loop alone does not dispatch an AppKit click to its window.
        event = self._app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            self._event_mask,
            self._date.dateWithTimeIntervalSinceNow_(seconds),
            self._event_mode,
            True,
        )
        if event is None:
            return False
        self._app.sendEvent_(event)
        self._app.updateWindows()
        return True

    def drain(self, budget):
        # Foreground probes alone miss a switch away and back during signing.
        # A zero-duration pass may handle only a timer, reporting TimedOut
        # while a workspace activation is still queued. Give sources time to
        # run and retry if a timer could have consumed the whole interval.
        loop = self._loop
        current = loop.CFRunLoopGetCurrent()
        while not self._invalid.is_set():
            interval = min(0.001, budget.check_time())
            fire = loop.CFRunLoopGetNextTimerFireDate(current, loop.kCFRunLoopDefaultMode)
            status = loop.CFRunLoopRunInMode(loop.kCFRunLoopDefaultMode, interval, True)
            if self._invalid.is_set():
                break
            # AppKit can wake a nested run loop to deliver an event. Stopped
            # does not establish a change to the console login session.
            if self.poll(min(0.001, budget.check_time())):
                continue
            if status not in (loop.kCFRunLoopRunTimedOut, loop.kCFRunLoopRunFinished):
                continue
            if not fire or fire > loop.CFAbsoluteTimeGetCurrent():
                break
        budget.check_time()
        if self._invalid.is_set():
            raise _denied()

    def close(self):
        _require_main_thread()
        self._invalid.set()
        self._observers.close()
        self._window = None


def _context(authentication):
    return authentication.LAContext.alloc().init()


class _Confirmation:
    def __init__(self, native, budget):
        self._native = native
        self._budget = budget
        self.window_id = native.window_id
        self.check_foreground = native.check_foreground

    def confirm_rearm(self, generation, checkpoint):
        auth = self._native.authentication
        context = _context(auth)
        if context is None:
            raise _unavailable()

        # Each reply block owns a separate mailbox. A delayed reply cannot authorize a retry.
        replies = queue.SimpleQueue()

        def reply(success, error):
            replies.put((success, error))

        def check():
            self._budget.check_time()
            checkpoint()
            self.check_foreground()
            return self._budget.check_time()

        try:
            context.setLocalizedCancelTitle_("保持锁定")
            context.setLocalizedFallbackTitle_("")
            context.setTouchIDAuthenticationAllowableReuseDuration_(0)
            policy = auth.LAPolicyDeviceOwnerAuthenticationWithBiometricsOrCompanion
            reason = f"确认解除第 {generation} 代桌面急停，允许重新申请桌面输入"
            check()
            context.evaluatePolicy_localizedReason_reply_(policy, reason, reply)
            while True:
                interval = check()
                try:
                    success, error = replies.get_nowait()
                except queue.Empty:
                    self._native.poll(interval)
                    continue
                if success is True and error is None:
                    return True
                if error is not None and error.domain() == auth.LAErrorDomain:
                    code = error.code()
                    if code in {
                        auth.LAErrorUserCancel,
                        auth.LAErrorAppCancel,
                        auth.LAErrorSystemCancel,
                    }:
                        raise DeskWeaveError("CANCELLED", "已取消解除急停。")
                    if code in {
                        auth.LAErrorBiometryNotAvailable,
                        auth.LAErrorBiometryNotEnrolled,
                        auth.LAErrorCompanionNotAvailable,
                    }:
                        raise DeskWeaveError(
                            "CAPABILITY_NOT_IMPLEMENTED", "此 Mac 未配置可用的本地认证方式。"
                        )
                raise DeskWeaveError("RESOURCE_DENIED", "macOS 未确认本次解除急停。")
        finally:
            context.invalidate()


class _HostChecks:
    """Keep AppKit on the main thread, including the final checks under Agent locks."""

    def __init__(self, native, agent, budget):
        self._native = native
        self._agent = agent
        self._budget = budget
        self._jobs = queue.SimpleQueue()
        self.window_id = native.window_id

    def check_foreground(self):
        self.on_main(self._native.check_foreground)

    def confirm_rearm(self, generation, checkpoint):
        confirmation = _Confirmation(self._native, self._budget)
        return self.on_main(lambda: confirmation.confirm_rearm(generation, checkpoint))

    def on_main(self, check):
        if threading.current_thread() is threading.main_thread():
            return check()
        reply = Future()
        self._jobs.put((check, reply))
        try:
            while not reply.done():
                interval = self._budget.check_time()
                # A run-loop callback may be closing the Agent on the main thread
                # and waiting for this sender to release its locks.
                if self._agent is not None and not self._agent.running:
                    raise _unavailable()
                wait((reply,), timeout=interval)
            self._budget.check_time()
            return reply.result()
        finally:
            reply.cancel()

    def run(self, send):
        # The worker never dispatches AppKit events while owning transport locks.
        # It must receive a fresh main-thread answer for each guarded first write.
        with ThreadPoolExecutor(max_workers=1) as worker:
            result = worker.submit(send)
            result.add_done_callback(lambda _done: self._jobs.put(None))
            idle_error = None
            while True:
                # The independent Engine can spend time in IPC or a signer between
                # window requests. Keep dispatching even when no request is ready.
                if self._agent is None and idle_error is None:
                    try:
                        job = self._jobs.get(timeout=0.025)
                    except queue.Empty:
                        try:
                            self._native.drain(self._budget)
                            self._native.check_foreground()
                        except BaseException as error:
                            # Refuse the next check. If submission already happened,
                            # only the Engine can report the outcome of the operation.
                            idle_error = error
                        continue
                else:
                    job = self._jobs.get()
                if job is None:
                    break
                check, reply = job
                if not reply.set_running_or_notify_cancel():
                    continue
                if idle_error is not None:
                    reply.set_exception(idle_error)
                    continue
                try:
                    self._native.drain(self._budget)
                    answer = check()
                    self._budget.check_time()
                except BaseException as error:
                    reply.set_exception(error)
                else:
                    reply.set_result(answer)
            return result.result()


def run_control_exchange(native, budget, exchange):
    """Use the worker for host IPC and the main thread for AppKit and LocalAuthentication."""
    checks = _HostChecks(native, None, budget)
    return checks.run(lambda: exchange(checks))


class MacEmergencyWindow(EmergencyWindow):
    def __init__(self, engine, session, native, agent, binding):
        super().__init__(engine, session, native)
        self._agent = agent
        self._binding = binding

    def confirm_rearm(self, expected_generation, *, timeout=30, cancel=None):
        _require_main_thread()
        engine = self._engine
        budget = Budget(timeout, Cancellation(cancel, engine._desktop_stopping))

        def authorize():
            _check_session(engine, self._session, budget)
            _check_bound_agent(engine, self._agent, self._binding)
            # The final authorization drains AppKit after the previous foreground probe.
            # Visibility and console lock can change without a window notification.
            self._native.check_foreground()

        with window_interaction():
            host = _HostChecks(self._native, self._agent, budget)
            return host.run(
                lambda: confirm_window_rearm(
                    engine,
                    self._session.client_id,
                    host,
                    expected_generation,
                    budget,
                    lambda: host.on_main(authorize),
                )
            )


def bind_macos_emergency_window(engine, session, *, timeout, cancel):
    _require_host()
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
    native = NativeWindow(budget)
    try:
        _check_session(engine, session, budget)
        _check_bound_agent(engine, agent, binding)
        return MacEmergencyWindow(engine, session, native, agent, binding)
    except BaseException:
        native.close()
        raise
