"""Attempt strategy ladder: repeated failure must change something.

Rework used to rerun the same session/model with feedback appended.
The ladder keys on a defect fingerprint (normalized, so rewording does
not reset it): first failure keeps the session for context, second
identical failure forces a fresh session and an explicit strategy
change, third escalates to replan/delegate instead of another retry.
"""
from __future__ import annotations

import hashlib
import re

_WORD = re.compile(r"[a-z0-9_./-]+|[\u4e00-\u9fff]")


def fingerprint(text: str) -> str:
    tokens = sorted(set(_WORD.findall(str(text or "").lower())))
    return hashlib.sha256(" ".join(tokens).encode()).hexdigest()[:16]


def ladder(same_fingerprint_count: int) -> dict:
    """count = previous attempts with this fingerprint (0 = first)."""
    if same_fingerprint_count <= 0:
        return {"level": 1, "fresh_session": False,
                "guidance": "首次失败：保留会话上下文，按缺陷精确修复。"}
    if same_fingerprint_count == 1:
        return {"level": 2, "fresh_session": True,
                "guidance": ("同一缺陷第二次出现：已强制新会话。不要重复上次"
                             "路线，先复述根因假设，再换实现策略或工具路径，"
                             "并用最小复现验证假设后再改。")}
    return {"level": 3, "fresh_session": True,
            "guidance": ("同一缺陷第三次出现：禁止原样重试。优先动态委派隔离"
                         "子问题、请求重规划，或显式降级并说明未满足的验收；"
                         "继续同路线只会烧预算。")}
