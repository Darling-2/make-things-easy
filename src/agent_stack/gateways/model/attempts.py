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


@dataclass
class UsageCollector:
    """一次派发内所有真实 HTTP 尝试的 token 用量累加（用量接缝）。

    网关 chat() 只回正文，usage 以前只落 calls.jsonl 账本，Quad
    硬预算闸结算时 LLM/checker 派发一律记 0——预算数字在真实模型
    路径上系统性偏低（STATUS 限制 3）。收集器经 contextvar 挂在
    派发点上，_Client.post 每次真发 HTTP 后把上游回报的
    prompt/completion tokens 累进来（含失败/截断尝试——钱已经花了）。
    上游不回报 usage 的尝试计 unknown_calls：结算时如实标注
    usage_known=False，不把未知冒充 0 已知。
    """

    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    unknown_calls: int = 0

    def record(self, in_tok, out_tok) -> None:
        self.calls += 1
        if in_tok is None or out_tok is None:
            self.unknown_calls += 1
            return
        self.tokens_in += max(0, int(in_tok))
        self.tokens_out += max(0, int(out_tok))

    @property
    def known(self) -> bool:
        return self.unknown_calls == 0


usage_collector: ContextVar[UsageCollector | None] = ContextVar(
    "model_usage_collector", default=None)


@contextmanager
def collect_usage():
    """挂一个收集器并产出它；嵌套时内层独立计数（不双记外层）。"""
    collector = UsageCollector()
    token = usage_collector.set(collector)
    try:
        yield collector
    finally:
        usage_collector.reset(token)
