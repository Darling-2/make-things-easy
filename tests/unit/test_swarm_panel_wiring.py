#!/usr/bin/env python3
"""checker 面板接线测试：开关关不变、平票 manual、分歧留痕、预算上限。

假 checker 经 PanelChecker(judge_fn=...) 注入——注入的是判位函数
形状（material/exclude_families -> Verdict），不是把被测逻辑换掉：
拓扑汇总、预算计数、家族排除传递、review_loop 结局映射都是真代码。
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import Defect, LoopOutcome, Verdict  # noqa: E402
from agent_stack.flow.checker_panel_wiring import (  # noqa: E402
    PanelChecker, maybe_wrap, panel_mode)
from agent_stack.flow.review_loop import record, review_loop  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


def V(word, model, *, cross=True, issues=(), conf=0.9):
    return Verdict(verdict=word, auditor_model=model, cross_family=cross,
                   confidence=conf, issues=list(issues),
                   infra=(word == "infra"))


class Unit:
    gate = "execute"
    producer_model = "fixture/producer-1"
    infra = False

    def __init__(self):
        self.accepted = False
        self.revises = 0

    def material(self):
        return "一份材料"

    def revise(self, v):
        self.revises += 1
        return False

    def accept(self):
        self.accepted = True


class FakeBase:
    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = 0

    def judge(self, material, **kw):
        self.calls += 1
        return self.verdict


def scripted(verdicts, seen_excludes=None):
    it = iter(verdicts)

    def judge_fn(material, *, exclude_families, gate, round_no,
                 producer_model):
        if seen_excludes is not None:
            seen_excludes.append(tuple(sorted(exclude_families)))
        return next(it)

    return judge_fn


print("[A] 开关：默认关、写错词按关、关时不包装")
os.environ.pop("AGENT_STACK_CHECKER_PANEL", None)
check("未设开关 = off", panel_mode() == "off")
base = FakeBase(V("pass", "fam-a/m1"))
check("off 时 maybe_wrap 原样返回", maybe_wrap(base) is base)
os.environ["AGENT_STACK_CHECKER_PANEL"] = "bogus"
check("写错词按 off（不悄悄烧 N 倍调用）", panel_mode() == "off")
os.environ["AGENT_STACK_CHECKER_PANEL"] = "majority"
wrapped = maybe_wrap(base)
check("majority 时包装", isinstance(wrapped, PanelChecker))
check("已包装不重复包装", maybe_wrap(wrapped) is wrapped)
os.environ.pop("AGENT_STACK_CHECKER_PANEL", None)

print("\n[B] 开关关：review_loop 行为不变")
unit = Unit()
res = review_loop(unit, FakeBase(V("pass", "fam-a/m1")), max_rounds=2)
check("单 checker pass 照常", res.outcome == LoopOutcome.PASS.value
      and unit.accepted)
check("面板留痕为空", res.panel == {})

print("\n[C] majority 平票 -> manual，分歧留痕进账本")
excludes: list = []
panel = PanelChecker(
    FakeBase(V("pass", "x")), mode="majority", n=2,
    judge_fn=scripted([V("pass", "claude-sonnet-4"),
                       V("reject", "gpt-5", issues=[
                           Defect(where="a.py:1", what="坏了",
                                  fix="修", severity="major")])],
                      excludes))
unit = Unit()
res = review_loop(unit, panel, max_rounds=1)
check("平票不 pass", not unit.accepted
      and res.verdict.verdict == "manual", res.verdict.verdict)
check("分歧率 0.5 留痕", res.panel.get("disagreement_rate") == 0.5,
      str(res.panel.get("disagreement_rate")))
check("每位原判留痕", len(res.panel.get("votes") or []) == 2)
check("第二位排除了第一位家族",
      excludes[0] == () and len(excludes[1]) == 1, str(excludes))


class FakeStore:
    def __init__(self):
        self.events = []

    def append_event(self, topic, ev):
        self.events.append(ev)


store = FakeStore()
record(store, "t1", "execute", res)
check("record 把 panel 写进账本事件",
      store.events and store.events[0].get("panel", {})
      .get("disagreement_rate") == 0.5)

print("\n[D] 预算上限：触顶少派成员并标注")
panel = PanelChecker(FakeBase(V("pass", "x")), mode="majority", n=3,
                     max_calls=2,
                     judge_fn=scripted([V("pass", "claude-sonnet-4"),
                                        V("pass", "gpt-5")]))
v = panel.judge("材料", producer_model="fixture/producer-1")
check("调用数不超上限", panel.calls == 2, str(panel.calls))
check("budget_capped 留痕",
      panel.last_panel["meta"]["budget_capped"] is True)
check("两票一致 pass", v.verdict == "pass" and v.passed)

print("\n[E] cross_family 诚实性 + 全 infra")
panel = PanelChecker(FakeBase(V("pass", "x")), mode="majority", n=2,
                     judge_fn=scripted([V("pass", "claude-sonnet-4"),
                                        V("pass", "gpt-5", cross=False)]))
v = panel.judge("材料")
check("有一位同家族则整体不谎报 cross_family", v.cross_family is False)
panel = PanelChecker(FakeBase(V("pass", "x")), mode="majority", n=2,
                     judge_fn=scripted([V("infra", "claude-sonnet-4"),
                                        V("infra", "gpt-5")]))
unit = Unit()
res = review_loop(unit, panel, max_rounds=1)
check("全 infra 归 INFRA 不判产物", res.outcome == LoopOutcome.INFRA.value
      and not unit.accepted and unit.revises == 0)

print("\n[F] debate：分歧复判收敛；预算触顶保留原判")
seq = [V("pass", "claude-sonnet-4"),
       V("reject", "gpt-5", issues=[Defect(where="a.py:1", what="坏了",
                                           fix="修", severity="minor")]),
       V("reject", "claude-sonnet-4", issues=[
           Defect(where="a.py:1", what="坏了", fix="修",
                  severity="minor")]),
       V("reject", "gpt-5", issues=[Defect(where="a.py:1", what="坏了",
                                           fix="修", severity="minor")])]
panel = PanelChecker(FakeBase(V("pass", "x")), mode="debate", n=2,
                     judge_fn=scripted(seq))
v = panel.judge("材料")
check("复判后一致 reject", v.verdict == "reject", v.verdict)
check("debate 跑了两轮", panel.last_panel["rounds"] == 2)
check("调用数 = 首轮2 + 复判2", panel.calls == 4, str(panel.calls))
panel = PanelChecker(FakeBase(V("pass", "x")), mode="debate", n=2,
                     max_calls=2,
                     judge_fn=scripted([V("pass", "claude-sonnet-4"),
                                        V("reject", "gpt-5")]))
v = panel.judge("材料")
check("预算触顶不超支", panel.calls == 2)
check("触顶平票交 manual 不猜", v.verdict == "manual", v.verdict)
check("触顶留痕", panel.last_panel["meta"]["budget_capped"] is True)

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败：", _bad)
    sys.exit(1)
print("全部通过")
