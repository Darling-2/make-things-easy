#!/usr/bin/env python3
"""swarm 复用线本块的回归：JSON 抽取收敛 + checker 面板 + Agents SDK driver。

钉住三件事：
  1. JSON 抽取只有 core.jsonx 一份实现，planner/explorer/manager/
     checker/model 五个入口行为一致，字符串字面量里的 `}` 不再截断
     （model 版旧实现正是这个 bug 形状）。
  2. checker 面板三拓扑（majority/debate/mixture）的裁决口径：
     平票不 pass、全 infra 不伪装、pass 带硬缺陷降级、少数派缺陷
     不因投票输掉而消失。
  3. OpenAI Agents SDK driver 缺 SDK 时明确失败不伪造；假模块只
     验证映射形状（真 SDK 未联调，见交付报告未证明项）。
"""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import Defect, Verdict          # noqa: E402
from agent_stack.core.jsonx import extract_json            # noqa: E402
from agent_stack.flow.checker_panel import (               # noqa: E402
    PanelVote, debate_judge, majority_vote, mixture_aggregate)

P = F = 0
FAILED: list = []


def check(name: str, cond, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


# ── 1. JSON 收敛 ─────────────────────────────────────────────
print("\n[J1] 五入口同一实现")
from agent_stack.gateways.model import parse_json           # noqa: E402
check("model.parse_json 就是 core.extract_json 同一对象",
      parse_json is extract_json)
check("字符串内 } 不截断（旧 model 版 bug 形状）",
      parse_json('{"cmd": "echo ${HOME}"}') == {"cmd": "echo ${HOME}"})
check("嵌套对象 + 尾随正文",
      parse_json('好的：{"a": {"b": {"c": 1}}} 以上') == {"a": {"b": {"c": 1}}})
check("围栏 JSON", parse_json('```json\n{"a": 1}\n```') == {"a": 1})
check("无 JSON 返回 {}（旧行为）", parse_json("没有对象") == {})
check("坏 JSON 返回 {} 不抛", parse_json("{bad json}") == {})

from agent_stack.agents.planner import parse_plan           # noqa: E402
_plan_raw = ('计划如下：\n```json\n{"parts": [{"id": "p1", "part": "做甲",'
             ' "agent": "executor", "goal": "甲完成",'
             ' "verify_commands": ["echo ${HOME} && test -f a.txt"]}]}\n'
             '```\n以上。')
_pr = parse_plan(_plan_raw, topic="t")
check("planner 围栏+嵌套+字符串内括号可解析", _pr.ok, _pr.note)
check("planner 无 JSON 仍 rc=1 带说明",
      parse_plan("我先想想").rc == 1
      and "没有 JSON" in parse_plan("我先想想").note)
check("planner 坏 JSON 仍报错不修复",
      parse_plan('{"parts": [}').rc == 1)

from agent_stack.agents.explorer import parse_finding       # noqa: E402
_f = parse_finding('结论：{"problem": "p", "evidence": ["e"],'
                   ' "proposal": "x"} 完')
check("explorer 带前后文可解析", _f is not None and _f.problem == "p")
check("explorer 无 JSON 返回 None（旧行为）", parse_finding("无") is None)

from agent_stack.agents.manager import (                    # noqa: E402
    parse_flow_report, parse_governance_decision)
_g = parse_governance_decision('裁决：{"action": "force_merge",'
                               ' "reason": "r"}')
check("manager 治理决策带前后文可解析", _g["action"] == "force_merge")
check("manager 无 JSON 仍 parse_error",
      parse_governance_decision("无")["parse_error"] == "没有 JSON")
check("manager 报告无 JSON 仍 unknown 不 healthy",
      parse_flow_report("无")["verdict"] == "unknown")

from agent_stack.agents.checker import _verdict_obj         # noqa: E402
_res = types.SimpleNamespace(
    rc=0, out='我的判断如下 {"verdict": "pass", "confidence": 0.9} 完')
check("checker 会话裁决带前后文可解析",
      _verdict_obj(_res, lambda m: None).get("verdict") == "pass")
_res2 = types.SimpleNamespace(rc=0, out="音频标签")
check("checker 不可解析仍归 error 留原文",
      _verdict_obj(_res2, lambda m: None).get("verdict") == "error")


# ── 2. checker 面板 ──────────────────────────────────────────
def vote(cid, word, conf=0.8, issues=(), weight=1.0, infra=False):
    return PanelVote(checker_id=cid, weight=weight, verdict=Verdict(
        verdict=word, confidence=conf, issues=list(issues),
        auditor_model=f"m-{cid}", infra=infra))


def defect(where="a.py:1", what="坏了", severity="blocker"):
    return Defect(where=where, what=what, fix="改掉", severity=severity)


print("\n[P1] majority")
check("2 pass 1 reject → pass，分歧率 1/3",
      (lambda p: p.conclusion == "pass"
       and abs(p.disagreement_rate - 1 / 3) < 1e-3)(
          majority_vote([vote("a", "pass"), vote("b", "accept"),
                         vote("c", "reject")])))
check("平票 → manual 不 pass",
      majority_vote([vote("a", "pass"), vote("b", "reject")])
      .conclusion == "manual")
check("infra 票不进分母",
      (lambda p: p.conclusion == "pass" and p.disagreement_rate == 0
       and p.infra_votes == 1)(
          majority_vote([vote("a", "pass"), vote("b", "error")])))
check("全 infra → infra 不伪装",
      majority_vote([vote("a", "error"), vote("b", "pass", infra=True)])
      .conclusion == "infra")
check("无票 → infra", majority_vote([]).conclusion == "infra")
check("少数派 blocker 使多数 pass 降级 reject",
      majority_vote([vote("a", "pass"), vote("b", "pass"),
                     vote("c", "reject", issues=[defect()])])
      .conclusion == "reject")
check("pass 自带 blocker 先归 reject 票",
      majority_vote([vote("a", "pass", issues=[defect()]),
                     vote("b", "pass")]).conclusion == "manual")
check("加权投票改胜负",
      majority_vote([vote("a", "pass", weight=3),
                     vote("b", "reject"), vote("c", "reject")],
                    weighted=True).conclusion == "pass")
check("不认的裁决词归 infra",
      majority_vote([vote("a", "whatever")]).conclusion == "infra")
_p = majority_vote([vote("a", "reject", issues=[defect()]),
                    vote("b", "reject", issues=[defect(),
                                                defect("b.py:2", "也坏")])])
check("缺陷并集去重 + 支持者计数",
      len(_p.defects) == 2
      and _p.defects[0].supporters == 2
      and _p.to_dict()["votes"][0]["checker_id"] == "a")

print("\n[P2] mixture")
_m = mixture_aggregate([vote("a", "pass", conf=0.6),
                        vote("b", "pass", conf=0.9),
                        vote("c", "error", conf=0.0,
                             issues=[defect(severity="minor")])])
check("mixture 保留 infra 票的 minor 缺陷且结论 pass",
      _m.conclusion == "pass" and len(_m.defects) == 1)
check("mixture 置信度为有效票均值",
      abs(_m.confidence - 0.75) < 1e-9, str(_m.confidence))

print("\n[P3] debate")
_calls = []
_d = debate_judge([vote("a", "pass"), vote("b", "pass")],
                  lambda v, others: _calls.append(v) or v)
check("一致时跳过辩论不烧复判",
      _d.conclusion == "pass" and _d.rounds == 1 and not _calls)


def _revise(v, others):
    # 看到对方 blocker 后改判 reject（模拟复判函数，真实接线调模型）
    if others:
        return vote(v.checker_id, "reject", issues=[others[0].defect])
    return v


_d2 = debate_judge(
    [vote("a", "pass"), vote("b", "reject", issues=[defect()])], _revise)
check("辩论复判后收敛 reject 且两轮留痕",
      _d2.conclusion == "reject" and _d2.rounds == 2
      and len(_d2.votes) == 4)
_d3 = debate_judge([vote("a", "pass"), vote("b", "reject")],
                   lambda v, others: v,
                   judge=lambda vs, panel: "reject")
check("仍平票时 judge 裁决生效",
      _d3.conclusion == "reject" and _d3.meta.get("judge_word") == "reject")
_d4 = debate_judge(
    [vote("a", "pass"), vote("b", "reject", issues=[defect()])],
    lambda v, others: v, judge=lambda vs, panel: "pass")
check("judge pass 带 blocker 降级 manual",
      _d4.conclusion == "manual"
      and _d4.meta.get("judge_pass_blocked_by_defects") is True)
_d5 = debate_judge([vote("a", "pass"), vote("b", "reject")],
                   lambda v, others: v, judge=lambda vs, panel: "嗯")
check("judge 给非法词归 manual 不猜", _d5.conclusion == "manual")


# ── 3. Agents SDK driver ─────────────────────────────────────
print("\n[D1] openai_agents driver")
from agent_stack.agents.drivers.base import RunRequest      # noqa: E402
from agent_stack.agents.drivers.openai_agents import (      # noqa: E402
    OpenAIAgentsDriver)

_req = RunRequest(role="executor", prompt="做甲", cwd=Path(ROOT))
_saved = sys.modules.get("agents", "ABSENT")
sys.modules["agents"] = None      # 强制 ImportError，模拟未装 SDK
try:
    _r = OpenAIAgentsDriver("oa", {}).run(_req)
finally:
    if _saved == "ABSENT":
        sys.modules.pop("agents", None)
    else:
        sys.modules["agents"] = _saved
check("缺 SDK 明确失败 + 安装提示 + 不伪造",
      _r.rc == 1 and "pip install openai-agents" in _r.error
      and _r.meta.get("sdk_missing") is True and _r.out == "")

os.environ.pop("MTE_TEST_KEY_XYZ", None)
_r = OpenAIAgentsDriver("oa", {"api_key_env": "MTE_TEST_KEY_XYZ"}).run(_req)
check("密钥环境变量缺失先行明确失败",
      _r.rc == 1 and _r.meta.get("api_key_missing") is True)

# 假模块只验证映射形状：Agent/Runner 构造参数、usage、handoff 传递。
_fake = types.ModuleType("agents")
_seen = {}


class _FakeAgent:
    def __init__(self, name, instructions="", model=None, handoffs=None):
        self.name, self.instructions = name, instructions
        self.model, self.handoffs = model, handoffs or []


class _FakeRunner:
    @staticmethod
    def run_sync(agent, prompt, max_turns=10):
        _seen.update(agent=agent, prompt=prompt, max_turns=max_turns)
        usage = types.SimpleNamespace(input_tokens=11, output_tokens=7)
        return types.SimpleNamespace(
            final_output="甲完成",
            last_agent=types.SimpleNamespace(name="reviewer"),
            context_wrapper=types.SimpleNamespace(usage=usage))


_fake.Agent, _fake.Runner = _FakeAgent, _FakeRunner
sys.modules["agents"] = _fake
try:
    _r = OpenAIAgentsDriver("oa", {
        "model": "gpt-x", "max_turns": 3,
        "handoffs": [{"name": "reviewer", "instructions": "复核"}],
    }).run(_req)
    check("假 SDK 映射：out/usage/final_agent",
          _r.rc == 0 and _r.out == "甲完成"
          and (_r.input_tokens, _r.output_tokens) == (11, 7)
          and _r.meta["final_agent"] == "reviewer"
          and _r.meta["usage_known"] is True)
    check("假 SDK 映射：model/handoff/max_turns 传递",
          _seen["agent"].model == "gpt-x" and _seen["max_turns"] == 3
          and [h.name for h in _seen["agent"].handoffs] == ["reviewer"])

    class _BoomRunner:
        @staticmethod
        def run_sync(agent, prompt, max_turns=10):
            raise RuntimeError("上游炸了")

    _fake.Runner = _BoomRunner
    _r = OpenAIAgentsDriver("oa", {}).run(_req)
    check("SDK 异常映射 rc=1 带原因",
          _r.rc == 1 and "上游炸了" in _r.error)

    class _EmptyRunner:
        @staticmethod
        def run_sync(agent, prompt, max_turns=10):
            return types.SimpleNamespace(final_output="  ",
                                         last_agent=None,
                                         context_wrapper=None)

    _fake.Runner = _EmptyRunner
    _r = OpenAIAgentsDriver("oa", {}).run(_req)
    check("空输出 rc=1 且 usage 未知不编数",
          _r.rc == 1 and _r.meta["usage_known"] is False
          and _r.input_tokens == 0)
finally:
    if _saved == "ABSENT":
        sys.modules.pop("agents", None)
    else:
        sys.modules["agents"] = _saved

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
