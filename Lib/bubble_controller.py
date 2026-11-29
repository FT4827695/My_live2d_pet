# -*- coding: utf-8 -*-

"""
bubble_controller.py

负责气泡系统的显示控制。

"""

import threading
import time
from collections import deque
from bubble import BubbleRenderer, resolve_bubble_duration

from bubble import BubbleRenderer
from display_config import (
    BASE_WINDOW_WIDTH,
    BASE_WINDOW_HEIGHT,
    BASE_BUBBLE_X_OFFSET,
    BASE_BUBBLE_Y_OFFSET,
)


DEFAULT_FONT_PATHS = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/SimSun.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"
]


class BubbleController:
    def __init__(self, renderer=None, font_paths=None):
        self.renderer = renderer if renderer is not None else BubbleRenderer()
        self.font_paths = font_paths if font_paths is not None else DEFAULT_FONT_PATHS

        self.win_width = BASE_WINDOW_WIDTH
        self.win_height = BASE_WINDOW_HEIGHT
        self.x_offset = BASE_BUBBLE_X_OFFSET
        self.y_offset = BASE_BUBBLE_Y_OFFSET

        self._pending = deque(maxlen=3)
        self._lock = threading.Lock()
        self._owner_thread = threading.current_thread()
        self._busy_until = 0.0
        
    # ==================== 参数同步 ====================

    def update_metrics(
        self,
        win_width=None,
        win_height=None,
        x_offset=None,
        y_offset=None
    ):
        if win_width is not None:
            self.win_width = win_width

        if win_height is not None:
            self.win_height = win_height

        if x_offset is not None:
            self.x_offset = x_offset

        if y_offset is not None:
            self.y_offset = y_offset

    # ==================== 生命周期 ====================

    def init(self):
        self.renderer.init()

    def cleanup(self):
        self.renderer.cleanup()

    # ==================== 显示 ====================

    PENDING_TTL = 8.0

    def show(self, text, duration=None, vertical_shift=0, protect=False):
        if not text:
            return
        if threading.current_thread() is not self._owner_thread:
            self.queue(text)
            return
        dur = resolve_bubble_duration(text, duration)
        self.renderer.show(
            text,
            win_width=self.win_width,
            duration=dur,
            font_paths=self.font_paths,
            y_offset=self.y_offset,
            x_offset=self.x_offset,
            vertical_shift=vertical_shift
        )
        self._busy_until = time.time() + dur

    def queue(self, text):
        if not text:
            return
        with self._lock:
            self._pending.append((text, time.time()))

    def process_pending(self):
        now = time.time()
        if now < self._busy_until:
            return
        item = None
        with self._lock:
            while self._pending:
                text, ts = self._pending.popleft()
                if now - ts <= self.PENDING_TTL:
                    item = text
                    break
        if item:
            self.show(item)
            
    # ==================== 绘制 ====================

    def draw(self):
        self.renderer.draw(self.win_width, self.win_height)
