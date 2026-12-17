#!/usr/bin/env python3
"""review_loop 的单元测试。**零外部依赖**：假 producer + 假 checker。

这个循环是全系统唯一的返工逻辑，五种结局都要有断言。少测一种，
那种结局就会在生产里以"看起来正常"的方式出现（比如 INFRA 被当成 BLOCKED，
于是上游 502 被记成"产物不合格"）。
"""

from __future__ import annotations

import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.contracts import Defect, LoopOutcome, Verdict, VerdictKind
from agent_stack.flow.review_loop import review_loop

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


# ── 夹具 ────────────────────────────────────────────────────
class Unit:
    """可控的 Reviewable。`script` 是每一轮审查后要发生的事。"""

    gate = "execute"
    #: 协议要求每个可审查单元都能回答"这是谁写的"。夹具给一个可断言的名字，
    #: [12] 用它证明循环真的把它交给了检查者。
    producer_model = "fixture/producer-1"
    #: 协议成员（`Reviewable.infra`）：默认"每一轮都跑成了"。
    #: `review_loop` 直接读它，所以夹具必须带着它——缺字段的夹具会在
    #: "返工没跑成"那条分支上 AttributeError，而不是安静地走通。
    infra = False

    def __init__(self, script: list[Verdict]):
        self.script = list(script)
        self.i = 0
        self.accepted = False
        self.revises = 0
        self.can_revise = True
        #: 置 True 模拟"返工时那次调用没跑成"（上游挂了 / 空手而归）。
        self.revise_infra = False
        self.material_text = "一份材料"

    def material(self) -> str:
        return self.material_text

    def revise(self, v: Verdict) -> bool:
        self.revises += 1
        if self.revise_infra:
            self.infra = True
            return False
        return self.can_revise

    def accept(self) -> None:
        self.accepted = True


class FakeChecker:
    """签名与真检查者对齐：`gate` / `round_no` / `producer_model` 三个关键字
    都必须接得住。**故意不写 `**kw`**——吞掉未知参数的假检查者会让
    "接线断了"这件事在单测里永远绿（真 `Checker.judge` 的签名见
    `agents/checker.py`）。"""

    def __init__(self, script: list[Verdict]):
        self.script = list(script)
        self.calls = 0
        self.seen_producers: list[str] = []

    def judge(self, material, *, gate="", round_no=0, producer_model=""):
        self.calls += 1
        self.seen_producers.append(producer_model)
        if self.script:
            return self.script.pop(0)
        return Verdict(verdict=VerdictKind.PASS.value)


def pass_v() -> Verdict:
    return Verdict(verdict=VerdictKind.PASS.value, confidence=1.0)


def reject(*defects: Defect) -> Verdict:
    return Verdict(verdict=VerdictKind.REJECT.value, issues=list(defects))


D1 = Defect(where="a.py:10", what="缺 None 判断", fix="加 if x is None")
D2 = Defect(where="b.py:20", what="变量名拼错", fix="改成 total")
INFRA = Verdict(verdict=VerdictKind.ERROR.value, infra=True,
                reasons=["HTTP 502"])


print("\n[1] 第一轮就通过")
u, c = Unit([]), FakeChecker([pass_v()])
r = review_loop(u, c, max_rounds=3)
check("结局 PASS", r.outcome == LoopOutcome.PASS.value, r.outcome)
check("accept 被调用", u.accepted)
check("只审了一轮", c.calls == 1, str(c.calls))
check("rounds 计数为 1", r.rounds == 1, str(r.rounds))


print("\n[2] 驳回一次后通过")
u = Unit([])
c = FakeChecker([reject(D1), pass_v()])
r = review_loop(u, c, max_rounds=3)
check("结局 PASS", r.outcome == LoopOutcome.PASS.value, r.outcome)
check("返工了一次", u.revises == 1, str(u.revises))
check("审了两轮", c.calls == 2, str(c.calls))
check("accept 被调用", u.accepted)


print("\n[3] 上游不可用 → INFRA，且不返工")
u = Unit([])
c = FakeChecker([INFRA])
r = review_loop(u, c, max_rounds=3)
check("结局 INFRA", r.outcome == LoopOutcome.INFRA.value, r.outcome)
check("没有让生产者返工", u.revises == 0, str(u.revises))
check("没有 accept", not u.accepted)
check("标记为可重试", r.retryable)


print("\n[4] 连续两轮同一批缺陷 → STALLED")
u = Unit([])
c = FakeChecker([reject(D1), reject(D1), reject(D2)])
r = review_loop(u, c, max_rounds=5)
check("结局 STALLED", r.outcome == LoopOutcome.STALLED.value, r.outcome)
check("只返工了一次就停", u.revises == 1, str(u.revises))
check("没有跑满 5 轮", c.calls == 2, str(c.calls))
check("STALLED 不可原样重试", not r.retryable)


print("\n[5] 缺陷不同就继续改")
u = Unit([])
c = FakeChecker([reject(D1), reject(D2), pass_v()])
r = review_loop(u, c, max_rounds=5)
check("结局 PASS", r.outcome == LoopOutcome.PASS.value, r.outcome)
check("返工两次", u.revises == 2, str(u.revises))


print("\n[6] 生产者改不动 → BLOCKED")
u = Unit([])
u.can_revise = False
c = FakeChecker([reject(D1)])
r = review_loop(u, c, max_rounds=3)
check("结局 BLOCKED", r.outcome == LoopOutcome.BLOCKED.value, r.outcome)
check("没有 accept", not u.accepted)


print("\n[7] 轮次用尽 → EXHAUSTED")
u = Unit([])
c = FakeChecker([reject(D1), reject(D2), reject(Defect(where="c.py:1",
                                                       what="第三个问题",
                                                       fix="改"))])
r = review_loop(u, c, max_rounds=3)
check("结局 EXHAUSTED", r.outcome == LoopOutcome.EXHAUSTED.value, r.outcome)
check("跑满 3 轮", c.calls == 3, str(c.calls))
check("EXHAUSTED 可重试", r.retryable)


print("\n[8] 材料为空 → BLOCKED，不浪费审查调用")
u = Unit([])
u.material_text = "   "
c = FakeChecker([pass_v()])
r = review_loop(u, c, max_rounds=3)
check("结局 BLOCKED", r.outcome == LoopOutcome.BLOCKED.value, r.outcome)
check("没有调用检查者", c.calls == 0, str(c.calls))


print("\n[9] accept 抛异常不会被吞成 PASS")
class Boom(Unit):
    def accept(self):
        raise OSError("磁盘满了")

u = Boom([])
c = FakeChecker([pass_v()])
try:
    review_loop(u, c, max_rounds=2)
    check("accept 异常向上抛", False, "被吞掉了")
except OSError:
    check("accept 异常向上抛", True)


print("\n[10] 缺陷指纹只看 where|what，不看 fix")
k1 = Defect(where="a.py:1", what="问题A", fix="改法一")
k2 = Defect(where="a.py:1", what="问题A", fix="完全不同的改法")
from agent_stack.agents.checker import defect_keys
check("换了 fix 仍判同一缺陷",
      defect_keys(reject(k1)) == defect_keys(reject(k2)))


print("\n[11] 真 Checker 的签名必须能被 review_loop 调用")
# 这一条是**实测踩出来的**：review_loop 传 `gate=`，而 Checker.judge 一开始
# 没有这个参数，端到端跑第一个 topic 就在规划阶段 TypeError。
# 单元测试用的是假 checker（签名宽松），所以没抓到。
import inspect as _insp
from agent_stack.agents.checker import Checker
_sig = _insp.signature(Checker.judge)
for _p in ("gate", "round_no", "producer_model"):
    check(f"Checker.judge 接受 {_p}", _p in _sig.parameters, str(_sig))
for _p in ("gate", "producer_model"):
    check(f"{_p} 有默认值（可不传）",
          _sig.parameters[_p].default is not _insp.Parameter.empty,
          str(_sig.parameters[_p].default))
# 三个参数都必须是 keyword-only：位置传参会让"加了个中间参数"变成静默错位。
for _p in ("gate", "round_no", "producer_model"):
    check(f"{_p} 只能按关键字传",
          _sig.parameters[_p].kind is _insp.Parameter.KEYWORD_ONLY,
          str(_sig.parameters[_p].kind))


print("\n[12] Reviewable 协议与 Checker 的接缝")
_u = Unit([])
check("Unit 满足 Reviewable 的形状",
      all(hasattr(_u, a)
          for a in ("gate", "producer_model", "material", "revise", "accept")))
from agent_stack.flow.review_loop import Reviewable
check("runtime_checkable 可用", isinstance(_u, Reviewable))
check("协议里声明了 producer_model",
      "producer_model" in getattr(Reviewable, "__annotations__", {}),
      str(getattr(Reviewable, "__annotations__", {})))


print("\n[12b] 生产者身份真的传到了检查者")
# 双盲的前提：检查者知道"这不是我这一族写的"。断在任意一环（协议没声明、
# 循环没读、检查者没接）都会退化成"同族自审"，而那在日志里看不出来。
_u = Unit([pass_v()])
_c = FakeChecker([pass_v()])
review_loop(_u, _c, max_rounds=2)
check("第一轮就把 unit.producer_model 交给了检查者",
      _c.seen_producers == [Unit.producer_model], str(_c.seen_producers))
# 返工之后生产者可能换人（revise 里重建了产物），下一轮必须重新读。
_u2 = Unit([reject(D1), pass_v()])
_c2 = FakeChecker([reject(D1), pass_v()])
_original = Unit.producer_model
try:
    def _flip(v, _u2=_u2):
        _u2.producer_model = "fixture/producer-2"
        return True
    _u2.revise = _flip
    review_loop(_u2, _c2, max_rounds=3)
    check("返工换人后，下一轮用的是新的生产者",
          _c2.seen_producers == ["fixture/producer-1", "fixture/producer-2"],
          str(_c2.seen_producers))
finally:
    _u2.producer_model = _original


print("\n[13] 两套裁决词汇都必须算「通过」")
# 实测踩过：闸门返回 accept，review_loop 判未通过，规划被无限返工。
for _v in ("pass", "accept"):
    _vd = Verdict(verdict=_v)
    check(f"{_v} 算通过", _vd.passed, _v)
for _v in ("reject", "revise", "abandon", "manual", "error", ""):
    _vd = Verdict(verdict=_v)
    check(f"{_v or '(空)'} 不算通过", not _vd.passed, _v)
check("infra 一律不算通过",
      not Verdict(verdict="pass", infra=True).passed)


print("\n[14] 每个角色都必须实现 prompt_body")
# `inspect()` 走 `act()` → `act()` 调 `prompt_body()`。基类抛
# NotImplementedError，而那个异常会被上层记成"上游不可用"——
# 一个纯代码错误伪装成网络问题。实测连续两轮都没查出来。
from agent_stack.agents.base import Agent as _Agent
from agent_stack.agents.checker import Checker as _Checker
from agent_stack.agents.executor import Executor as _Exec
from agent_stack.agents.explorer import Explorer as _Exp
from agent_stack.agents.assembler import Assembler as _Asm
from agent_stack.agents.manager import Manager as _Mgr
from agent_stack.agents.planner import Planner as _Plan

for _cls in (_Checker, _Exec, _Exp, _Asm, _Mgr, _Plan):
    check(f"{_cls.__name__} 实现了 prompt_body",
          _cls.prompt_body is not _Agent.prompt_body,
          "继承的是基类的 NotImplementedError")


print("\n[15] 返工时那次调用没跑成 → INFRA，不是 BLOCKED")
# 2026-11-04 生产实测的形状：检查者判不过 → 生产者返工 → 那次会话死了。
# 旧实现把 `revise()` 的 False 一律说成"生产者改不动了"，于是基础设施故障
# 被记进产物账（规划三轮"未通过"就是这么烧掉的）。
u15, c15 = Unit([]), FakeChecker([reject(D1)])
u15.revise_infra = True
r15 = review_loop(u15, c15, max_rounds=3)
check("结局是 INFRA", r15.outcome == LoopOutcome.INFRA.value, r15.outcome)
check("不是 BLOCKED（BLOCKED 会把产物钉死）",
      r15.outcome != LoopOutcome.BLOCKED.value, r15.outcome)
check("unit 的 infra 标记被读到（协议成员，不是 getattr 兜底）",
      u15.infra is True and u15.revises == 1, f"{u15.infra}｜{u15.revises}")
u15b, c15b = Unit([]), FakeChecker([reject(D1)])
u15b.can_revise = False          # 生产者真的改不动
check("对照：改不动仍是 BLOCKED（闸没有被拆掉）",
      review_loop(u15b, c15b, max_rounds=3).outcome
      == LoopOutcome.BLOCKED.value, "对照分支")

print("\n[16] 两条 dict 入口统一严重度、建议与 failclosed 路由")
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch
from agent_stack.agents import checker as AC
from agent_stack.agents.base import AgentTask, AgentResult
from agent_stack.ops import checker as CK
from agent_stack.runtime import shutdown as SD
from agent_stack.flow.review_loop import _stagnation, record

for word in ("pass", "accept"):
    for severity in ("blocker", "major", "MAJOR", "bogus", ""):
        raw = {"verdict": word, "defects": [{"where": "a.py:1", "what": "bug",
                "fix": "fix", "severity": severity}]}
        check(f"{word}/{severity or '缺省'} 两入口均降级 revise",
              CK.normalize(raw)["verdict"] == AC.to_verdict(raw).verdict == "revise")
        check(f"{word}/{severity or '缺省'} 直接 dict 不能放行",
              CK.blocks(raw) and CK.decide(raw) != "accept")
    minor = {"verdict": word, "defects": [{"where": "a.py:1", "what": "建议",
             "fix": "优化", "severity": "minor"}], "route_to": " EXPLORER "}
    mv = AC.to_verdict(minor)
    check(f"{word}/minor 允许建议且保留合法 route_to",
          mv.passed and mv.suggestions and mv.route_to == "explorer"
          and CK.normalize(minor)["verdict"] == word and CK.decide(minor) == "accept")
check("明确 reject 没有 issue 仍 failclosed",
      not AC.to_verdict({"verdict": "reject"}).passed and CK.blocks({"verdict": "reject"}))
check("非法路由被清空", AC.to_verdict({"verdict": "reject", "route_to": "checker"}).route_to == "")
raw_suggestions = {"verdict": "pass", "defects": [{"what": "minor", "severity": "minor"}], "suggestions": []}
CK.normalize(raw_suggestions)
check("normalize 不修改输入 suggestions", raw_suggestions["suggestions"] == [])
check("显式 infra pass 不被 normalize 删除",
      AC.to_verdict({"verdict": "pass", "infra": True}).infra)
check("序列化 issues 中 major 同样阻塞",
      not AC.to_verdict({"verdict": "pass", "issues": [D1.to_dict()]}).passed)
u = Unit([])
rr = review_loop(u, FakeChecker([replace(pass_v(), issues=[replace(D1, severity="major")])]), max_rounds=1)
check("直接构造 pass+major 也不能 accept", not u.accepted and rr.verdict.verdict == "revise")

print("\n[17] 指纹规范路径、分类、描述，不合并不同 bug")
a = Defect(where="./src/../src/a.py:12", what=" Missing   NULL. ", fix="fix")
b = replace(a, where=os.path.join(ROOT, "src", "a.py") + ":99", what="missing null")
check("相对/绝对路径、行号、大小写及空白规一", defect_keys(reject(a)) == defect_keys(reject(b)))
check("category 不同不合并", defect_keys(reject(a)) != defect_keys(reject(replace(a, category="security"))))
check("同文件同分类不同描述不合并", defect_keys(reject(a)) != defect_keys(reject(replace(a, what="another bug"))))
check("运算符不被规一掉", defect_keys(reject(replace(a, what="x != y"))) != defect_keys(reject(replace(a, what="x == y"))))
check("长描述不截断造成碰撞", defect_keys(reject(replace(a, what="x" * 250 + "A"))) != defect_keys(reject(replace(a, what="x" * 250 + "B"))))
check("重复 issue 去重", len(defect_keys(reject(a, a))) == 1)
check("修掉大部剩少量不触发 persistent", not _stagnation([["a", "b", "c", "d"], ["a", "b"], ["a"]]))
check("空缺陷集合不触发 A-B-A", not _stagnation([[], ["a"], []]))

class ArbChecker(FakeChecker):
    def __init__(self, script, candidate):
        super().__init__(script)
        self.candidate = candidate
        self.arb_calls = []

    def arbitrate(self, material, verdict, *, producer_model, gate, round_no, history):
        self.arb_calls.append({"material": material, "original": verdict,
                               "producer": producer_model, "gate": gate,
                               "round": round_no, "history": history})
        return self.candidate() if callable(self.candidate) else self.candidate

original = replace(reject(D1), auditor_model="reviewer/original")
other = replace(reject(D2), auditor_model="reviewer/original")
independent_pass = replace(pass_v(), auditor_model="arbiter/new")
family = lambda m: str(m or "").split("/")[0]

print("\n[18] A-B-A 与 persistent 只仲裁一次，材料和留痕可回放")
with patch.object(CK, "model_family", family):
    u, c = Unit([]), ArbChecker([original, other, original], independent_pass)
    u.producer_model = "producer/current"
    u.material_text = "产物与反驳\n控制面真实 verify: rc=0 输出已核对"
    rr = review_loop(u, c, max_rounds=8)
    check("A-B-A 触发独立仲裁后 accept", rr.passed and u.accepted and c.calls == 3)
    check("每 loop 最多一次仲裁", len(c.arb_calls) == 1 and u.revises == 2)
    seen = c.arb_calls[0]
    check("仲裁见真实材料、原 issue、上一轮 keys",
          seen["material"] == u.material_text and seen["original"].issues == original.issues
          and seen["history"][-2] == defect_keys(other) and seen["round"] == 3)
    events = []
    record(SimpleNamespace(append_event=lambda topic, ev: events.append(ev)), "t", "execute", rr)
    check("仲裁 outcome/auditor/cross_family/history 落入事件",
          events[0]["arbitration"]["outcome"] == "pass"
          and events[0]["arbitration"]["auditor"] == "arbiter/new"
          and events[0]["arbitration"]["cross_family"] and len(events[0]["history"]) == 3)
    shared = [Defect(where="a.py:1", what=f"persistent-{i}", fix="fix") for i in range(3)]
    series = [replace(reject(*shared, Defect(where="b.py:1", what=f"new-{i}", fix="fix")),
                      auditor_model="reviewer/original") for i in range(3)]
    u, c = Unit([]), ArbChecker(series, replace(original, auditor_model="arbiter/new"))
    u.producer_model = "producer/current"
    rr = review_loop(u, c, max_rounds=8)
    check("连续大部 persistent 重叠触发仲裁，否决仍 STALLED",
          rr.outcome == "stalled" and rr.arbitration["trigger"] == "persistent"
          and len(c.arb_calls) == 1 and not u.accepted)

print("\n[19] 同家族、原裁判、infra、major 及降严重度仲裁均不放行")
with patch.object(CK, "model_family", family):
    candidates = [replace(independent_pass, auditor_model="producer/alias", cross_family=True),
                  replace(independent_pass, auditor_model="reviewer/alias", cross_family=True),
                  replace(independent_pass, auditor_model=""),
                  replace(independent_pass, infra=True),
                  replace(independent_pass, issues=[replace(D1, severity="major")]),
                  replace(independent_pass, issues=[replace(D1, severity="minor")])]
    for i, candidate in enumerate(candidates):
        u, c = Unit([]), ArbChecker([original, original], candidate)
        u.producer_model = "producer/current"
        rr = review_loop(u, c, max_rounds=8)
        expected = rr.verdict.verdict == "revise" if i == 4 else rr.verdict == original
        check(f"仲裁 {i} 不放行；有效 major 意见回流，其余保留原裁决",
              rr.outcome == "stalled" and expected and not u.accepted
              and len(c.arb_calls) == 1)

print("\n[20] shutdown 在仲裁前/期间停止，仲裁 accept 异常不吞")
with patch.object(CK, "model_family", family):
    class StopChecker(ArbChecker):
        def judge(self, *args, **kw):
            v = super().judge(*args, **kw)
            if self.calls == 2:
                SD.request("测试仲裁前停止")
            return v
    SD.clear()
    try:
        u, c = Unit([]), StopChecker([original, original], independent_pass)
        u.producer_model = "producer/current"
        rr = review_loop(u, c, max_rounds=5)
        check("shutdown 仲裁前停止", rr.stopped and not c.arb_calls and not u.accepted)
        SD.clear()
        def stop_during():
            SD.request("测试仲裁期间停止")
            return independent_pass
        u, c = Unit([]), ArbChecker([original, original], stop_during)
        u.producer_model = "producer/current"
        rr = review_loop(u, c, max_rounds=5)
        check("shutdown 仲裁期间停止也不 accept", rr.stopped and not u.accepted)
    finally:
        SD.clear()
    u, c = Boom([]), ArbChecker([original, original], independent_pass)
    u.producer_model = "producer/current"
    try:
        review_loop(u, c, max_rounds=5)
        check("仲裁 accept 落盘异常向上抛", False)
    except OSError:
        check("仲裁 accept 落盘异常向上抛", True)

print("\n[21] 真 Checker 薄仲裁传严格排除，失败保留原 issue")
with patch.object(CK, "model_family", family):
    call = Mock(return_value={"verdict": "pass", "auditor_model": "arbiter/new",
                              "producer_model": "producer/current"})
    with patch.object(CK, "judge", call):
        av = Checker().arbitrate("verify 实际输出", original, producer_model="producer/current",
                                gate="execute", round_no=3, history=[["A"], ["B"], ["A"]])
    kw = call.call_args.kwargs
    check("薄调用保持 gate，严格排除生产者和原审查家族",
          av.passed and kw["require_independent"] and kw["gate"] == "execute"
          and set(kw["exclude_family_extra"].split(",")) == {"producer", "reviewer"})
    check("仲裁 prompt 参数含原 issues 与上一轮 keys",
          kw["arbitration"]["original"]["issues"] and kw["arbitration"]["previous_keys"] == ["B"])
    for raw in ({"verdict": "pass", "auditor_model": "producer/alias"},
                {"verdict": "error", "auditor_model": "arbiter/new"}):
        with patch.object(CK, "judge", return_value=raw):
            av = Checker().arbitrate("verify", original, producer_model="producer/current",
                                    gate="execute", round_no=2, history=[["A"], ["A"]])
        check("真 Checker 仲裁不独立/infra 保留原 issue",
              av.verdict == original.verdict and av.issues == original.issues
              and av.effort["arbitration"]["auditor"] == raw["auditor_model"])
    call = Mock()
    with patch.object(CK, "judge", call):
        av = Checker().arbitrate("verify", replace(original, auditor_model=""),
                                producer_model="producer/current", gate="execute",
                                round_no=2, history=[["A"], ["A"]])
    check("原裁判未知不调用仲裁、不放行", not call.called and not av.passed)
    class RealArbitrationChecker(Checker):
        def judge(self, material, **kw):
            return original
    for raw in ({"verdict": "pass", "auditor_model": "arbiter/new", "producer_model": "producer/current"},
                {"verdict": "error", "auditor_model": "arbiter/new", "producer_model": "producer/current"}):
        u = Unit([])
        u.producer_model = "producer/current"
        with patch.object(CK, "judge", return_value=raw):
            rr = review_loop(u, RealArbitrationChecker(), max_rounds=5)
        check("真 Checker 仲裁接入循环并保留实际 outcome/auditor",
              rr.arbitration["auditor"] == "arbiter/new"
              and (rr.passed and u.accepted if raw["verdict"] == "pass" else
                   rr.outcome == "stalled" and not u.accepted
                   and rr.verdict.issues == original.issues and rr.arbitration["outcome"] == "infra"))
long_material = "x" * 13000 + "真实 verify 末尾输出"
prompt = CK.gate_prompt(long_material, arbitration={"previous_keys": ["B"], "original": {"issues": ["原问题"]}})
check("仲裁材料不截掉末尾 verify", "真实 verify 末尾输出" in prompt and "原问题" in prompt and "B" in prompt)

print("\n[22] snapshot 失败首次/浅评审重派均只读，repro 不碰真实目录")
from pathlib import Path
from agent_stack.core import capabilities as CAP
res = AgentResult(rc=0, out='{"verdict":"pass","defects":[{"where":"a.py:1","what":"bug","fix":"fix","severity":"major","repro":{"cmd":"danger"}}]}',
                  model="arbiter/new", session_id="test-session")
for fail in (None, OSError("copy failed")):
    act = Mock(return_value=res)
    copy = patch.object(AC, "_snapshot_workspace", side_effect=fail) if fail else patch.object(AC, "_snapshot_workspace", return_value=None)
    shallow_effort = {"found": True, "tool_calls": 0, "executions": 0, "output_tokens": 0}
    deep_effort = {"found": True, "tool_calls": 20, "executions": 0, "output_tokens": 2000}
    with copy, patch.object(AC, "_git_state", return_value=(None, None)), \
         patch.object(AC, "_session_effort", side_effect=[shallow_effort, deep_effort]), \
         patch.object(AC, "_replay_repro") as replay, patch.object(Checker, "act", act), \
         patch.object(CK, "model_family", family):
        v, _ = Checker().inspect(AgentTask(cwd=Path(ROOT), goal="终审"), producer_model="producer/current")
    check("快照失败的初审/重派均仅只读",
          act.call_count == 2 and all(c.kwargs["toolsets"] == CAP.REVIEW_TOOLSETS for c in act.call_args_list))
    check("快照失败不重放且 major 不放行", not replay.called and not v.passed and v.issues[0].severity == "major")
    readonly_prompt = Checker().prompt_body(act.call_args.args[0])
    check("只读 prompt 无要求执行的矛盾", "不得运行任何命令" in readonly_prompt and "用命令验证产物" not in readonly_prompt)

snap = Path(ROOT) / "fixture-snapshot"
act = Mock(return_value=res)
with patch.object(AC, "_snapshot_workspace", return_value=snap), \
     patch.object(AC, "_git_state", return_value=(None, None)), \
     patch.object(AC, "_session_effort", return_value={"found": False}), \
     patch.object(AC, "_replay_repro", return_value=(False, "not reproduced")) as replay, \
     patch.object(Checker, "act", act), patch.object(CK, "model_family", family):
    v, _ = Checker().inspect(AgentTask(cwd=Path(ROOT)), producer_model="producer/current")
check("有快照才开放执行且仅在副本重放",
      act.call_args.kwargs["toolsets"] == CAP.REVIEW_EXEC_TOOLSETS
      and act.call_args.args[0].cwd == snap and replay.call_args.args[1] == snap)
check("重放失败不降低 major 严重度、不自动通过", v.issues[0].severity == "major" and not v.passed)
check("快照 prompt 仅要求在副本执行", "仅在当前快照中用命令验证产物" in Checker().prompt_body(act.call_args.args[0]))

print("\n[23] 仲裁选人兜底仍排除两家族、不降 rank，HTTP 防身份替换")
rows = [{"model": "producer/one", "family": "producer", "score": 43, "provider": "p"},
        {"model": "reviewer/alias", "family": "reviewer", "score": 42, "provider": "p"},
        {"model": "third/lowband", "family": "third", "score": 39, "provider": "q"}]
policy = SimpleNamespace(available=Mock(side_effect=RuntimeError("available failed")))
with patch.object(CK, "model_family", family), patch.object(CK, "_rank_rows", return_value=rows), \
     patch.object(CK, "_policy", policy):
    pick = CK.choose_auditor("producer/one", exclude_family_extra="reviewer", require_independent=True)
    # 2026-11-15 口径：中段闸门下限 40→36——39 分独立候选从此在档内可用，
    # 独立裁判照常产生（不回退同族、不空模型）；同族/被排除的仍然进不来。
    check("档内 39 分独立候选可用（不回退同族）",
          pick["model"] == "third/lowband" and not pick.get("degraded"),
          str(pick)[:180])
    rows.append({"model": "arbiter/new", "family": "arbiter", "score": 42, "provider": "q"})
    pick = CK.choose_auditor("producer/one", exclude_family_extra="reviewer", require_independent=True)
    check("available 失败后 rank 兜底仍排除生产者和原裁判", pick["model"] == "arbiter/new")
    check("所有仲裁候选都独立且不降档", all(c["family"] not in {"producer", "reviewer"}
          and c["score"] >= CK.GATE_POLICY["execute"]["min"] for c in pick["candidates"]))

import agent_stack as stack
http = SimpleNamespace(complete_json=Mock(), report_failure=Mock())
def fake_pick(model):
    return {"model": model, "provider": "q", "score": 42, "degraded": False, "why": "fixture",
            "candidates": [{"model": model, "provider": "q", "score": 42}]}
with patch.object(CK, "model_family", family), patch.dict(sys.modules, {"agent_stack.llm": http}), \
     patch.object(stack, "llm", http, create=True):
    with patch.object(CK, "choose_auditor", return_value=fake_pick("producer/alias")):
        raw = CK.judge("verify", producer_model="producer/one", exclude_family_extra="reviewer",
                       require_independent=True)
    check("同族候选即便选择器误报也不能发 HTTP/通过", raw["infra"] and not http.complete_json.called)
    http.complete_json.return_value = {"verdict": "pass", "auditor_model": "reviewer/alias"}
    with patch.object(CK, "choose_auditor", return_value=fake_pick("arbiter/new")):
        raw = CK.judge("verify", producer_model="producer/one", exclude_family_extra="reviewer",
                       require_independent=True)
    check("仲裁 HTTP 回报原裁判/身份替换时 infra", raw["infra"])
    http.complete_json.reset_mock()
    http.complete_json.return_value = {"verdict": "pass", "infra": True}
    with patch.object(CK, "choose_auditor", return_value=fake_pick("arbiter/new")):
        raw = CK.judge("verify", producer_model="producer/one", exclude_family_extra="reviewer",
                       require_independent=True)
    check("仲裁 HTTP 显式 infra 的 pass 不能通过", raw["infra"] and raw["verdict"] == "error")

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
