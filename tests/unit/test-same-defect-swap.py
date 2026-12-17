#!/usr/bin/env python3
"""同缺陷循环止损（2026-11-15，explore_otlp_standards 连烧 4 轮实弹）的单测。

  [S1] 第一轮返工：亲和照旧（不钉模型、续会话）
  [S2] 连续两轮打在同一位置（where 归一后相交）→ 换家族模型 + 重开会话
  [S3] 第二轮打在**不同**位置 → 不止损（正常迭代不是怪癖循环）
  [S4] where 带行号后缀也能归一匹配（docs/a.md:300 == docs/a.md）
  [S5] minor 缺陷不参与判定；无位置缺陷不触发
全程离线：假 agent + monkeypatch policy.available，零模型调用。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test-same-defect-swap：需要 linux 模块布局。")
    sys.exit(0)

tmp = Path(tempfile.mkdtemp(prefix="same-defect-"))
os.environ["HOME"] = str(tmp)
os.environ["AGENT_STACK_HOME"] = str(tmp)
os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life")
(tmp / "topics").mkdir()
(tmp / "life").mkdir()

sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import offline_model_config  # noqa: E402

offline_model_config()

from agent_stack.contracts import Defect, Verdict          # noqa: E402
from agent_stack.contracts import Workstream               # noqa: E402
from agent_stack.flow import workstream as WSMod           # noqa: E402
from agent_stack.flow.workstream import WorkUnit           # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


# 假供给：排除 nemotron 家族后给一个备选。
import agent_stack.gateways.model.policy as POL  # noqa: E402

POL.available = lambda **k: [{"model": "gpt/alt-family-1"}]


class FakeAgent:
    def __init__(self):
        self.calls: list[dict] = []

    def act(self, task, *, store=None, log=None, model="", fresh_reason=""):
        self.calls.append({"model": model, "fresh": fresh_reason})
        used = model or "nemotron/quirky-free"   # 亲和链默认回到同一模型
        return SimpleNamespace(stopped=False, blocked=False, rc=0,
                               out="改了一点", model=used)


def _unit() -> tuple[WorkUnit, FakeAgent]:
    agent = FakeAgent()
    ws = Workstream(id="w1", topic="t-swap", part="写研究文档",
                    agent="explorer", write_set=["docs/a.md"],
                    state="running", model="nemotron/quirky-free")
    u = WorkUnit(ws=ws, agent=agent, store=SimpleNamespace(
        append_event=lambda *a, **k: None),
        worktree=tmp, topic="t-swap")
    return u, agent


def _v(where: str) -> Verdict:
    return Verdict(verdict="revise", issues=[Defect(
        where=where, what="表格畸形", fix="修成单竖线",
        category="correctness", severity="blocker")], gate="execute")


print("\n[S1] 第一轮返工：亲和照旧")
u, ag = _unit()
u.revise(_v("docs/a.md"))
c = ag.calls[0]
check("第一轮不钉模型", c["model"] == "", str(c))
check("第一轮续会话（fresh 为空）", c["fresh"] == "", str(c))
check("rounds=1", u.rounds == 1, str(u.rounds))

print("\n[S2] 连续两轮同位置 → 换家族模型重开")
u.revise(_v("docs/a.md:300"))
c = ag.calls[-1]
check("第二轮钉了备选模型", c["model"] == "gpt/alt-family-1", str(c))
check("第二轮重开会话", "重开" in c["fresh"], str(c))
check("rounds=2", u.rounds == 2, str(u.rounds))

print("\n[S3] 第二轮打在不同位置 → 不止损")
u2, ag2 = _unit()
u2.revise(_v("docs/a.md"))
u2.revise(_v("docs/b.md"))
c = ag2.calls[-1]
check("不同位置不换模型", c["model"] == "", str(c))
check("不同位置续会话", c["fresh"] == "", str(c))

print("\n[S4] 行号后缀归一后仍算同位置")
u3, ag3 = _unit()
u3.revise(_v("docs/a.md:300"))
u3.revise(_v("docs/a.md:305"))
check("带行号也识别为同缺陷循环",
      ag3.calls[-1]["model"] == "gpt/alt-family-1", str(ag3.calls[-1]))

print("\n[S5] minor / 无位置缺陷不参与")
u4, ag4 = _unit()
minor = Verdict(verdict="revise", issues=[Defect(
    where="docs/a.md", what="措辞", fix="润色",
    category="style", severity="minor")], gate="execute")
u4.revise(minor)
u4.revise(minor)
check("minor 缺陷连续两轮也不止损",
      ag4.calls[-1]["model"] == "", str(ag4.calls[-1]))
u5, ag5 = _unit()
vague = Verdict(verdict="revise", issues=[Defect(
    where="", what="说不出哪里不对", fix="", severity="blocker")],
    gate="execute")
u5.revise(vague)
u5.revise(vague)
check("无位置缺陷不触发止损",
      ag5.calls[-1]["model"] == "", str(ag5.calls[-1]))

print()
if _bad:
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    for b in _bad:
        print("  ✗", b)
    sys.exit(1)
print(f"test-same-defect-swap 通过 {_ok} / 失败 0")
