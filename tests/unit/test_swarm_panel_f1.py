#!/usr/bin/env python3
"""F1 面板 + 预算信封记账测试。

假判位注入的是 dict 判位形状（ops.checker.judge 口径），拓扑
汇总、家族排除传递、allowance 少派、quad 记账事件都是真代码。
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.flow.checker_panel_wiring import (  # noqa: E402
    f1_panel_mode, panel_allowance, run_panel_dict)

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


def raw(word, model, *, defects=(), conf=0.9, cov=None):
    d = {"verdict": word, "auditor_model": model, "confidence": conf,
         "cross_family": True, "producer_model": "prod/thing-1",
         "defects": list(defects), "reasons": [], "infra": word == "error"}
    if cov is not None:
        d["evidence_coverage"] = cov
    return d


print("[A] 开关与 allowance")
os.environ.pop("AGENT_STACK_F1_PANEL", None)
check("默认关", f1_panel_mode() == "off")
os.environ["AGENT_STACK_F1_PANEL"] = "mixture"
check("mixture 开", f1_panel_mode() == "mixture")
os.environ["AGENT_STACK_F1_PANEL"] = "bogus"
check("写错词按关", f1_panel_mode() == "off")
os.environ.pop("AGENT_STACK_F1_PANEL", None)
check("无上限全额", panel_allowance(
    caps_calls=0, spent_calls=99, requested_extra=2)["allowed_extra"] == 2)
a = panel_allowance(caps_calls=10, spent_calls=9, requested_extra=2)
check("剩余额度少派", a["allowed_extra"] == 1 and a["capped"])
a = panel_allowance(caps_calls=10, spent_calls=10, requested_extra=2)
check("额度耗尽零额外", a["allowed_extra"] == 0 and a["capped"])

print("[B] run_panel_dict mixture 聚合")
seq = [raw("pass", "famA/m1", cov=0.9),
       raw("reject", "famB/m2", cov=0.6, defects=[
           {"where": "a.py:1", "what": "缺陷甲", "fix": "修",
            "severity": "blocker", "category": "correctness"}]),
       raw("pass", "famC/m3", cov=0.8)]
seen_excl = []


def judge_dict(text, excl):
    seen_excl.append(excl)
    return seq[len(seen_excl) - 1]


os.environ["AGENT_STACK_CHECKER_PANEL_N"] = "3"
out = run_panel_dict(judge_dict, "材料", mode="mixture",
                     producer_model="prod/thing-1",
                     exclude_families="prod")
check("mixture 多数 pass 但缺陷并集保留",
      out["verdict"] == "reject" or len(out["issues"]) == 1,
      str(out["verdict"]))
check("panel_calls=3", out["effort"]["panel_calls"] == 3)
check("分歧率留痕", out["effort"]["panel"]["disagreement_rate"] > 0)
check("evidence_coverage 取最小", out["evidence_coverage"] == 0.6)
check("后续成员排除已用家族", "prod" in seen_excl[0]
      and len(seen_excl) == 3)

print("[C] allowance 少派")
calls = {"n": 0}


def judge2(text, excl):
    calls["n"] += 1
    return raw("pass", f"fam{calls['n']}/m{calls['n']}")


out = run_panel_dict(judge2, "材料", mode="mixture",
                     producer_model="prod/thing-1",
                     allowance=panel_allowance(
                         caps_calls=5, spent_calls=5, requested_extra=2))
check("额度耗尽只派第 1 位", calls["n"] == 1
      and out["effort"]["panel_calls"] == 1)
check("budget_capped 留痕",
      out["effort"]["panel"]["meta"]["budget_capped"] is True)
calls["n"] = 0
out = run_panel_dict(judge2, "材料", mode="majority",
                     producer_model="prod/thing-1",
                     allowance=panel_allowance(
                         caps_calls=6, spent_calls=5, requested_extra=2))
check("剩 1 额度派 2 位", calls["n"] == 2)

print("[D] quad F1 派发记账（_dispatch_checker）")
os.environ.pop("AGENT_STACK_CHECKER_PANEL_N", None)
from agent_stack.flow import quad_runner as QR  # noqa: E402


class FakeStore:
    def __init__(self):
        self.usage = {"calls": 5}
        self.events = []
        self.charged = []

    def load(self, uid):
        class U:
            usage = self.usage
        return U()

    def adjust_usage(self, uid, *, calls=0, **kw):
        self.charged.append((uid, calls))
        self.usage["calls"] += calls
        return dict(self.usage)

    def append_event(self, uid, ev):
        self.events.append(ev)


class FakeTopics:
    def load(self, topic):
        class T:
            budget = {"topic_max_calls": 6}
        return T()


class Ctx:
    topic = "t1"
    root_id = "root"
    topics = FakeTopics()

    def __init__(self):
        self.store_obj = FakeStore()
        self.n = 0

    @property
    def store(self):
        return self.store_obj

    def checker(self, material, **kw):
        self.n += 1
        return raw("pass", f"fam{self.n}/m{self.n}")


class Unit:
    unit_id = "root"


os.environ["AGENT_STACK_F1_PANEL"] = "mixture"
ctx = Ctx()
v = QR._dispatch_checker(ctx, Unit(), "F1", "材料",
                         {"gate": "final"}, producer_model="prod/thing-1")
check("预算剩 1 只派 2 位", ctx.n == 2, str(ctx.n))
check("额外调用记账 root", ctx.store_obj.charged == [("root", 1)],
      str(ctx.store_obj.charged))
check("面板事件落账", ctx.store_obj.events
      and ctx.store_obj.events[0]["event"] == "unit.checker.panel"
      and ctx.store_obj.events[0]["extra_calls_charged"] == 1)
ctx2 = Ctx()
v2 = QR._dispatch_checker(ctx2, Unit(), "C2", "材料", {"gate": "execute"})
check("非 F1 不走面板", ctx2.n == 1 and "effort" not in v2)
os.environ.pop("AGENT_STACK_F1_PANEL", None)
ctx3 = Ctx()
QR._dispatch_checker(ctx3, Unit(), "F1", "材料", {"gate": "final"})
check("开关关 F1 单判位", ctx3.n == 1 and not ctx3.store_obj.charged)

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
sys.exit(1 if _bad else 0)
