#!/usr/bin/env python3
"""life.chat 的兜底语义：空回复**不是**成功。

为什么专门测这个：推理模型（gpt-oss-120b 等）会把 token 全花在思考上，
正文为空。原来的判断只认 `__ERROR__` 前缀，于是 `""` 被当成成功一路
传下去，调用方看到"没有产出"却不知道为什么——实测 2026-10-31
02:03 和 02:05 好奇连续两轮就这么空转，日志里只有「上游没给结果：」
后面一片空白。
"""
from __future__ import annotations

import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 本测试所在的仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "scripts"))

import life as L  # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


class FakeLLM:
    """按预设顺序返回 chat_as / complete 的结果。"""
    ERR = "__ERROR__"

    def __init__(self, chat_as: str, complete: str = ""):
        self._chat_as = chat_as
        self._complete = complete
        self.calls: list[str] = []

    def chat_as(self, *a, **k):  # noqa: ARG002
        self.calls.append("chat_as")
        return self._chat_as

    def complete(self, *a, **k):  # noqa: ARG002
        self.calls.append("complete")
        return self._complete


real = L.LLM
try:
    print("\n[1] 正常回复直接返回，不浪费第二次调用")
    f = FakeLLM('{"insight":"x"}', "不该被用到")
    L.LLM = f
    check("原样返回", L.chat("m", "p", 10) == '{"insight":"x"}')
    check("没有触发兜底", f.calls == ["chat_as"], str(f.calls))

    print("\n[2] 空回复要当失败，走策略换一家")
    f = FakeLLM("", '{"insight":"来自备用模型"}')
    L.LLM = f
    out = L.chat("m", "p", 10)
    check("拿到了备用模型的结果", out == '{"insight":"来自备用模型"}', repr(out))
    check("确实换了模型", f.calls == ["chat_as", "complete"], str(f.calls))

    print("\n[3] 只有空白字符也算空")
    f = FakeLLM("   \n\t ", "  ")
    L.LLM = f
    out = L.chat("m", "p", 10)
    check("不会把空白当内容返回", out.strip() != "", repr(out))
    check("返回 ERR 并说明是空内容", out.startswith(L.LLM.ERR) and "空内容" in out,
          repr(out))

    print("\n[4] 上游报错仍然透传原文（不要被空内容判断吞掉）")
    f = FakeLLM("__ERROR__ HTTP 429 上游限流", "__ERROR__ HTTP 503")
    L.LLM = f
    out = L.chat("m", "p", 10)
    check("透传 chat_as 的原始错误", "429" in out, repr(out))
    check("没有把 429 改写成空内容", "空内容" not in out, repr(out))

    print("\n[5] chat_as 报错但备用模型成功")
    f = FakeLLM("__ERROR__ HTTP 429", "好")
    L.LLM = f
    check("返回备用结果", L.chat("m", "p", 10) == "好")

finally:
    L.LLM = real

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
