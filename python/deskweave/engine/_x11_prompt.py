"""The X server draws a prompt but never supplies a positive response."""

from __future__ import annotations

import math
import time

from PIL import Image, ImageDraw, ImageFont

from deskweave.errors import DeskWeaveError

_CANCEL = (24, 119, 190, 163)
_ACCEPT = (218, 119, 384, 163)


def _button(x, y):
    for box in (_CANCEL, _ACCEPT):
        if box[0] <= x < box[2] and box[1] <= y < box[3]:
            return box
    return None


def _invalid():
    return DeskWeaveError("RESOURCE_DENIED", "未核实确认按钮上的完整物理点击。")


class _Gesture:
    def __init__(self, display):
        self.width, self.height = display.width, display.height
        self.x, self.y = 107, 141
        self.pressed = None
        self.last_time = 0
        self.first_presentation = None
        self.displayed_at = None
        self.ready = False
        self.result = None
        self.dirty = False

    def painted(self, now):
        # Motion arriving during a repaint still changes the next physical position.
        # Only the start of the prompt establishes an input cutoff.
        if self.first_presentation is None:
            self.first_presentation = now
        self.displayed_at = now
        self.dirty = False

    def event(self, event, now):
        sec, usec, kind, code, value = event
        stamp = sec * 1_000_000 + usec
        if stamp < self.last_time or stamp > now or self.ready:
            raise _invalid()
        self.last_time = stamp
        if kind == 0:
            if code != 0:  # Lost records (SYN_DROPPED) cannot delimit a valid click.
                raise _invalid()
            self.ready = self.result is not None
        elif kind == 2 and code in (0, 1):
            if stamp <= self.first_presentation:
                return
            if self.result is not None:
                raise _invalid()
            if code == 0:
                self.x = min(self.width - 1, max(0, self.x + value))
            else:
                self.y = min(self.height - 1, max(0, self.y + value))
            self.dirty = True
            if self.pressed and self.pressed != _button(self.x, self.y):
                raise _invalid()
        elif kind == 1:
            hit = _button(self.x, self.y)
            if (
                code != 272
                or value not in (0, 1)
                or stamp <= self.displayed_at
                or self.dirty
                or hit is None
                or self.result is not None
            ):
                raise _invalid()
            if value == 1 and self.pressed is None:
                self.pressed = hit
            elif value == 0 and hit == self.pressed:
                self.result = hit == _ACCEPT
            else:
                raise _invalid()
        elif kind != 4:  # Mouse scan codes (EV_MSC) are informational.
            raise _invalid()


def _panel(display, generation):
    path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    title, body = (ImageFont.truetype(path, size, index=2) for size in (21, 16))
    panel = Image.new("RGB", (display.width, display.height), "#f6f8fb")
    draw = ImageDraw.Draw(panel)
    draw.rectangle((0, 0, panel.width - 1, panel.height - 1), outline="#203548", width=2)
    draw.text((24, 12), "解除急停？", "#132d45", font=title)
    draw.text((24, 48), f"急停代次  {generation}", "#27455f", font=body)
    draw.text((24, 78), "移动鼠标控制蓝色光标，按任意键取消。", "#27455f", font=body)
    for rect, label, color in ((_CANCEL, "取消", "#42566c"), (_ACCEPT, "解除急停", "#9a311a")):
        x, y, right, bottom = rect
        draw.rectangle((x, y, right - 1, bottom - 1), fill=color)
        draw.text(((x + right) // 2, (y + bottom) // 2), label, "white", font=body, anchor="mm")
    return panel


def _render(panel, gesture):
    frame = panel.copy()
    x, y = gesture.x, gesture.y
    ImageDraw.Draw(frame).ellipse((x - 7, y - 7, x + 7, y + 7), "#0069dd", "white", 2)
    data = bytearray(frame.tobytes("raw", "BGRX"))
    data[3::4] = bytes(len(data) // 4)
    return bytes(data)


def _now():
    return time.monotonic_ns() // 1000


def prompt(display, pointer, generation, budget, checkpoint):
    try:
        panel = _panel(display, generation)
        gesture = _Gesture(display)
        pointer.check()
        pointer.idle()
        checkpoint()
        display.show(budget)
        frame = _render(panel, gesture)
        display.paint(budget, frame)
        pointer.idle()
        gesture.painted(_now())
        while True:
            checkpoint()
            pointer.check()
            events = pointer.read(math.ceil(1000 * budget.check_time()))
            display.check(budget)
            for event in events:
                gesture.event(event, _now())
            if gesture.ready:
                display.verify(budget, frame)
                pointer.check()
                pointer.idle()
                # The modal child and the grab close together after both signatures.
                display.idle(budget)
                return gesture.result
            if gesture.dirty:
                display.verify(budget, frame)
                frame = _render(panel, gesture)
                display.paint(budget, frame)
                gesture.painted(_now())
    except OSError as error:
        raise DeskWeaveError("SESSION_UNAVAILABLE", "X11 窗口绘制或鼠标输入已中断。") from error
