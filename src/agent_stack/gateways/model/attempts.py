from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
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
