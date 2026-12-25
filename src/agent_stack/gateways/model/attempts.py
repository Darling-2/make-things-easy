from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from contextlib import contextmanager
from functools import wraps
from uuid import uuid4
import time


@dataclass
class Budget:
    limit: int = 3
    used: int = 0
    operation: str = field(default_factory=lambda: uuid4().hex)
    deadline: float = field(default_factory=lambda: time.monotonic() + 180)

    def remaining_s(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def deny_message(self) -> str:
        if self.remaining_s() <= 0:
            return "ATTEMPT_DEADLINE 本次操作的 HTTP 尝试时限已到"
        if self.used >= self.limit:
            return (f"ATTEMPT_BUDGET 本次操作的 HTTP 尝试已达上限"
                    f"（{self.used}/{self.limit}）")
        return ""

    def take(self) -> bool:
        if self.deny_message():
            return False
        self.used += 1
        return True


current: ContextVar[Budget | None] = ContextVar("model_attempt_budget", default=None)


@dataclass
class Meter:
    """一次派发（planner/checker/会话外 LLM 调用）的真实用量累加器。

    与 attempt Budget 分开：Budget 限单次操作的 HTTP 尝试数，Meter 只
    记账不拦截。网关每次真实 HTTP 调用都往当前 Meter 累加 in/out
    token；上游不回 usage 时记 unknown_calls——未知不等于免费，
    结算方（flow 预算闸 / 基准）据此按预留估算收费并显式标注，
    而不是把规划与审查的成本写成 0（那会让多 agent 臂在
    equal-budget 对照里系统性占便宜）。
    """

    tokens_in: int = 0
    tokens_out: int = 0
    model_calls: int = 0
    unknown_usage_calls: int = 0

    def record(self, in_tok: int | None, out_tok: int | None) -> None:
        self.model_calls += 1
        if in_tok is None or out_tok is None:
            self.unknown_usage_calls += 1
            return
        self.tokens_in += max(0, int(in_tok))
        self.tokens_out += max(0, int(out_tok))

    def snapshot(self) -> dict:
        return {"tokens_in": self.tokens_in, "tokens_out": self.tokens_out,
                "model_calls": self.model_calls,
                "unknown_usage_calls": self.unknown_usage_calls}

    def delta_since(self, snap: dict) -> dict:
        return {k: self.snapshot()[k] - int(snap.get(k) or 0)
                for k in self.snapshot()}


current_meter: ContextVar[Meter | None] = ContextVar(
    "model_usage_meter", default=None)


def bounded(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        if current.get() is not None:
            return fn(*args, **kwargs)
        timeout = float(kwargs.get("timeout") or 180)
        token = current.set(Budget(deadline=time.monotonic() + timeout))
        try:
            return fn(*args, **kwargs)
        finally:
            current.reset(token)
    return run


