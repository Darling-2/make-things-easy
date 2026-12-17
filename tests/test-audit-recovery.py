#!/usr/bin/env python3
"""终审/复核的自我恢复 —— 三个"卡死很安静"的坑钉在一处。

实测 2026-11-12 replay-wp7e-entrypoints-docs（2/2 切片成功，却两天闭不了环）：
终审会话槽 handoff 3/3 封死后，每次 resume 续那条死会话 → 预算闸 rc=1 空输出
→ `_verdict_obj` 判"未产出可解析 JSON" → `unparseable=bool(raw)` 在 raw 为空时
是 False → FinalRetry 永不触发 → pause/resume 空转 5+ 个周期（19:24 / 20:18 /
21:40 / 22:32 / 22:48），每次都精确复现同一签名。日志看起来一切正常——
"上游不可用，不计失败"——只有翻会话账本才发现槽早就死了。

这里钉三件事：
  [A] 终审 infra 一律记 unparseable（空输出比"答了不可解析"更没有续的价值）
  [B] 复核槽被交接闸封死（CONTEXT_LIMIT）→ inspect 就地重开新会话重跑一次；
      非 CONTEXT_LIMIT 的 blocked 不触发（闸要精确）
  [C] 连续上游暂停周期 → resume 冷却指数拉长（×2/周期，封顶 16×）；
      有进展清零后回到 base
  [D] 部分声明的深度下限（如 {"min_tool_calls": 16}）→ depth_floor 返回
      三键齐全（缺键继承全局），_is_shallow 不再 KeyError
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts import PausedBy, TopicPhase, Verdict, VerdictKind
from agent_stack.flow import final_review as FIN
from agent_stack.flow import intake
from agent_stack.store.topic import TopicStore, tag_for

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


# ── [A] 终审 infra → unparseable ────────────────────────────
print("\n[A] 终审 infra（空输出/坏输出）一律 unparseable")


class _DeadChecker:
    """inspect 桩：裁判会话没跑成。`raw` 模拟"死在开口前（空）"与"答了但不可解析"。"""

    def __init__(self, raw: str):
        self.raw = raw

    def inspect(self, task, *, store=None, log=None, model="",
                producer_model="", fresh_reason=""):
        v = Verdict(verdict=VerdictKind.ERROR.value, infra=True,
                    reasons=["复核未产出可解析 JSON（rc=1）："])
        return v, self.raw


tmpA = tempfile.mkdtemp(prefix="auditrec-a-")
stA = TopicStore(Path(tmpA))
lam = lambda m: None  # noqa: E731

r_empty = FIN.run(topic="t-auditrec-a", goal="g", workspace=Path(tmpA),
                  checker=_DeadChecker(""), producer_model="fixture/producer-1",
                  store=stA, log=lam)
check("空输出 → unparseable=True", r_empty.unparseable is True,
      f"unparseable={r_empty.unparseable}")
check("空输出 → verdict 仍是 infra", r_empty.verdict.infra is True)
check("空输出 → 不判 passed", r_empty.passed is False)

r_raw = FIN.run(topic="t-auditrec-a", goal="g", workspace=Path(tmpA),
                checker=_DeadChecker("一段非裁决的回答"),
                producer_model="fixture/producer-1",
                store=stA, log=lam)
check("非空坏输出 → unparseable 仍 True", r_raw.unparseable is True)

# ── [B] 复核槽封死 → 就地重开 ────────────────────────────────
print("\n[B] checker.inspect：CONTEXT_LIMIT 封槽就地重开，其它 blocked 不触发")
from agent_stack.agents.base import AgentResult, AgentTask  # noqa: E402
from agent_stack.agents.checker import Checker  # noqa: E402

GOOD_OUT = json.dumps({"verdict": "revise", "score": 4,
                       "reasons": ["一段可解析的复核意见"], "defects": []},
                      ensure_ascii=False)


def make_checker(script: list[AgentResult]):
    c = Checker(gate="final", log=lam)
    calls: list[str] = []

    def fake_act(task, *, store=None, tracker=None, llm=None, log=None,
                 fresh_reason="", toolsets=None, model="", sandbox=False):
        calls.append(fresh_reason)
        return script[min(len(calls), len(script)) - 1]

    c.act = fake_act  # type: ignore[method-assign]（桩注入：instance 属性遮方法）
    return c, calls


tmpB = tempfile.mkdtemp(prefix="auditrec-b-")
taskB = AgentTask(goal="复核", timeout=60, time_budget=60, cwd=Path(tmpB),
                  material="材料", read_set=["r"],
                  session=("t-auditrec-b", "checker:final"),
                  task_id="t-auditrec-b-final", topic="t-auditrec-b",
                  workstream="final")

LIMITED = AgentResult(rc=1, blocked=True, out="",
                      reason="CONTEXT_LIMIT：上下文已超限，这个会话槽已交接 3 次"
                             "（上限 3）。由恢复流程重新拆分未完成目标。")
OKRES = AgentResult(rc=0, out=GOOD_OUT, model="fixture/auditor-1", session_id="")

c1, calls1 = make_checker([LIMITED, OKRES])
v1, raw1 = c1.inspect(taskB, store=TopicStore(Path(tmpB)),
                      model="fixture/auditor-1", producer_model="fixture/producer-1")
check("封槽后重开：act 调了 2 次", len(calls1) == 2, f"calls={len(calls1)}")
check("第 2 次 fresh_reason 非空且带原因",
      # 第 1 次是否带 reason 取决于快照可用性（Windows/沙箱里快照可能不可用，
      # 会先以只读新会话重试）——那不是这条断言的契约；这里钉第 2 次必须
      # 因"交接上限"重开，且必须把原因写进 fresh_reason。
      "交接" in calls1[1], f"fresh={calls1!r}")
check("重跑产出可解析裁决", v1.verdict == "revise", v1.verdict)
check("返回的是第 2 次会话的原文", "复核意见" in raw1)

OTHER_BLOCKED = AgentResult(rc=1, blocked=True, out="",
                            reason="BLOCKED：上游全在冷却")
c2, calls2 = make_checker([OTHER_BLOCKED, OKRES])
c2.inspect(taskB, store=TopicStore(Path(tmpB)),
           model="fixture/auditor-1", producer_model="fixture/producer-1")
check("非 CONTEXT_LIMIT 的 blocked 不触发重开",
      len(calls2) == 1, f"calls={len(calls2)}")

# ── [C] 连续暂停周期 → resume 冷却指数拉长 ───────────────────
print("\n[C] resume 周期退避：×2/周期封顶 16×，有进展清零回 base")

tmpC = tempfile.mkdtemp(prefix="auditrec-c-")
stC = TopicStore(Path(tmpC))
name = "t-resume-backoff"
stC.create(name, "退避测试目标", tag_for("human"))
stC.set_phase(name, TopicPhase.PAUSED.value,
              paused_by=PausedBy.UPSTREAM.value,
              paused_at_phase="final_review")


def last_wait(st: TopicStore, topic: str) -> int:
    p = st.root / topic / "events.jsonl"
    w = -1
    for line in p.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e.get("event") == "resume.deferred":
            w = int(e.get("wait_s", -1))
    return w


stC.bump_round(name, intake.PAUSE_CYCLES)  # 第 1 个暂停周期
resumed = intake.resume_paused(stC, cooldown_s=900)
check("cycles=1 不恢复（冷却未过）", resumed == [], str(resumed))
w1 = last_wait(stC, name)
check("cycles=1 冷却≈base（900）", 850 <= w1 <= 900, f"w={w1}")

for _ in range(3):
    stC.bump_round(name, intake.PAUSE_CYCLES)  # → 4 个周期
resumed = intake.resume_paused(stC, cooldown_s=900)
check("cycles=4 不恢复（退避中）", resumed == [], str(resumed))
w4 = last_wait(stC, name)
check("cycles=4 冷却≈900×8=7200", 7100 <= w4 <= 7200, f"w={w4}")

stC.set_round(name, intake.PAUSE_CYCLES, 1)  # 模拟"有进展后清零回到 1"
resumed = intake.resume_paused(stC, cooldown_s=900)
check("清零后不恢复（冷却未过）", resumed == [], str(resumed))
w0 = last_wait(stC, name)
check("清零后冷却回 base", 850 <= w0 <= 900, f"w={w0}")

# ── [D] 部分深度声明 → 三键齐全 ─────────────────────────────
print("\n[D] depth_floor：部分声明合并全局，_is_shallow 不 KeyError")
from agent_stack.core import workflow_profile as WP  # noqa: E402
from agent_stack.core.capabilities import REVIEW_DEPTH  # noqa: E402

tmpD = tempfile.mkdtemp(prefix="auditrec-d-")
stD = TopicStore(Path(tmpD))
tname = "t-depth-floor"
stD.create(tname, "深度下限测试目标", tag_for("human"))
# 直写 workflow.json（planner 只声明一个键的实测形状：epic-m2）
wdir = stD.dir(tname)
wdir.mkdir(parents=True, exist_ok=True)
(wdir / "workflow.json").write_text(json.dumps(
    {"review_depth_min": {"min_tool_calls": 16}}, ensure_ascii=False),
    encoding="utf-8")
floor = WP.depth_floor(stD, tname)
check("floor 三键齐全", floor is not None
      and all(k in floor for k in REVIEW_DEPTH), str(floor))
check("声明键=16，缺键继承全局",
      floor.get("min_tool_calls") == 16
      and floor.get("min_exec") == REVIEW_DEPTH["min_exec"]
      and floor.get("min_output_tokens") == REVIEW_DEPTH["min_output_tokens"],
      str(floor))
# 没有画像 → None（全局下限，行为不变）
floor0 = WP.depth_floor(stD, "t-depth-floor-none")
check("无画像 → None", floor0 is None, str(floor0))

shutil.rmtree(tmpD, ignore_errors=True)

# ── 收尾 ────────────────────────────────────────────────────
for t in (tmpA, tmpB, tmpC):
    shutil.rmtree(t, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
    sys.exit(1)
print("全部通过")
