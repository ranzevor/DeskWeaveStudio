"""Owned AppKit windows for the dedicated macOS rearm test process."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager

import AppKit
import Foundation


class DeskWeaveRearmSwitchView(AppKit.NSView):
    """A click in our test process focuses the other owned window."""

    def mouseDown_(self, event):
        self.clicked = True
        self.destination.makeKeyAndOrderFront_(None)


@contextmanager
def foreground_windows():
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    app.finishLaunching()
    workspace = AppKit.NSWorkspace.sharedWorkspace()
    windows = []

    def create(title, x):
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((x, 180), (480, 140)),
            AppKit.NSWindowStyleMaskTitled,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        window.setReleasedWhenClosed_(False)
        windows.append(window)
        window.setTitle_(title)
        return window

    def focus(window):
        window.makeKeyAndOrderFront_(None)
        app.activateIgnoringOtherApps_(True)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                AppKit.NSAnyEventMask,
                Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.025),
                Foundation.NSDefaultRunLoopMode,
                True,
            )
            if event is not None:
                app.sendEvent_(event)
            app.updateWindows()
            front = workspace.frontmostApplication()
            if (
                front is not None
                and front.processIdentifier() == os.getpid()
                and app.isActive()
                and app.keyWindow() is window
                and app.mainWindow() is window
                and window.isVisible()
                and window.isOnActiveSpace()
            ):
                return
        raise RuntimeError("macOS 未将测试窗口置于前台。")

    try:
        owner = create("DeskWeaveStudio · 解除急停测试", 180)
        other = create("DeskWeaveStudio · 焦点切换测试", 250)
        focus(owner)

        def switch_and_return():
            focus(other)
            focus(owner)

        def queue_switch_click():
            view = DeskWeaveRearmSwitchView.alloc().initWithFrame_(owner.contentView().bounds())
            view.destination = other
            view.clicked = False
            owner.contentView().addSubview_(view)
            selector = (
                "mouseEventWithType_location_modifierFlags_timestamp_windowNumber_"
                "context_eventNumber_clickCount_pressure_"
            )
            click = getattr(AppKit.NSEvent, selector)(
                AppKit.NSEventTypeLeftMouseDown,
                (40, 40),
                0,
                time.monotonic(),
                owner.windowNumber(),
                None,
                1,
                1,
                1.0,
            )
            # Only the local NSApplication queue receives this synthetic click.
            app.postEvent_atStart_(click, True)
            return view

        yield owner, switch_and_return, queue_switch_click
    finally:
        for window in reversed(windows):
            window.close()
