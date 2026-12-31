"""ClockPort —— 时间的唯一入口。

为什么单独抽出来：`datetime.now()` 直接调用会让"时间相关逻辑"没法测。
到期任务（`due.py`）、冷却窗口（`policy`）、心跳（`conductor`）都依赖时间，
而它们最需要的测试恰恰是"假装过了一周，看它会不会触发"。

抽出来之后，测试注入 `FakeClock` 就能把一周压缩成一毫秒，
不需要真的 sleep，也不需要改系统时钟。
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Protocol


class ClockPort(Protocol):
    def now(self) -> datetime: ...
    def ts(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now()

    def ts(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class FakeClock:
    """测试用：时间只在 `advance()` 时前进。"""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 1, 0, 0, 0)

    def now(self) -> datetime:
        return self._now

    def ts(self) -> float:
        return self._now.timestamp()

    def sleep(self, seconds: float) -> None:  # noqa: ARG002  假时钟不真的睡
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


_default: ClockPort = SystemClock()


def set_default(port: ClockPort) -> None:
    global _default
    _default = port


def now() -> datetime:
    return _default.now()


def ts() -> float:
    return _default.ts()


def now_ts(now: float | None = None) -> float:
    """时间戳归一：显式 now 优先，否则取系统时间（测试可传 now 固定时点）。"""
    return float(now if now is not None else time.time())


def sleep(seconds: float) -> None:
    _default.sleep(seconds)
