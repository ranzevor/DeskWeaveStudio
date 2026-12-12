"""Synthetic evdev frames for an isolated display. Never open an input device."""

from __future__ import annotations

import time
from collections import deque


class Mouse:
    def __init__(self, *frames):
        self.frames = deque(frames)
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def check(self):
        pass

    def idle(self):
        pass

    def now(self):
        return time.monotonic_ns() // 1000

    def read(self, interval):
        if not self.frames:
            raise AssertionError("X11 confirmation did not settle after the last frame")
        frame = self.frames.popleft()
        if callable(frame):
            frame()
            return ()
        sec, usec = divmod(self.now(), 1_000_000)
        return [(sec, usec, *event) for event in (*frame, (0, 0, 0))]


TO_ACCEPT = [(2, 0, 190)]
PRESS = [(1, 272, 1)]
RELEASE = [(1, 272, 0)]
