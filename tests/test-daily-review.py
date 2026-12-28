#!/usr/bin/env python3
"""test-daily-review.py — 每日审核的确定性部分（不联网、不调模型）。

测三件事：
1. 冻结区判定：只有自主角色改冻结文件才算越权（人改是正常的）
2. 报告骨架：五节齐全，判定模型不可用时不假装有结论
3. 回滚建议：只给命令，不自动执行
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))

from _fixtures import offline_model_config
offline_model_config()
import daily_review as D  # noqa: E402

PASS, FAIL = [], []


def check(label: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(label if cond else f"{label} {detail}")
    print(f"  {'✓' if cond else '✗'} {label}" + ("" if cond else f"  {detail}"))


PATS = ["config/frozen.json", "tests/test-core.py", "tests/invariants-*.py",
        "src/agent_stack/runtime/**"]

print("[1] 冻结区判定")
check("精确匹配命中",
      D.frozen_touched(["config/frozen.json"], PATS) == ["config/frozen.json"])
check("通配命中",
      D.frozen_touched(["tests/invariants-privilege.py"], PATS)
      == ["tests/invariants-privilege.py"])
check("目录通配命中",
      D.frozen_touched(["src/agent_stack/runtime/sandbox.py"], PATS)
      == ["src/agent_stack/runtime/sandbox.py"])
check("普通文件不命中", D.frozen_touched(["docs/A.md", "scripts/life.py"], PATS) == [])

print("\n[1b] 自主提交 vs 人工提交（共用 pipe 这个 author，必须区分）")
import re as _re
CONV = _re.compile(r"^(fix|feat|test|chore|docs|refactor|perf|style)(\([^)]*\))?!?:\s")
check("conventional 前缀判为人工", bool(CONV.match("fix(sandbox): 沙箱不再套娃")))
check("pipe: <目标> 判为自主", not CONV.match("pipe: 只读深度分析核心模块"))
check("life: <目标> 判为自主", not CONV.match("life: 文档 ARCHITECTURE.md 引用了不存在的子命令"))

print("\n[2] 报告骨架")
EV = {"at": "2026-10-31 09:00:00", "since": "2026-10-30 09:00:00",
      "window_hours": 24,
      "commits": [{"sha": "abc1234", "author": "life", "at": "10-31 08:00",
                   "subject": "life: 补文档", "files": ["docs/A.md"], "nfiles": 1,
                   "frozen": [], "frozen_by_auto": False}],
      "life": {"integrated": [], "attempts": []}, "topics": [],
      "health": {"canary": {"passed": 8, "total": 8, "regressed": False,
                            "why": "无退化", "fails": []},
                 "test_core": "151/151", "failed_units": [],
                 "mem_available_mb": 1800, "load": [0.3, 0.3, 0.2],
                 "temp_c": 48.0, "disk_used_pct": 10},
      "prev": {}}
V = {"system_impact": "neutral", "summary": "都是文档改动",
     "verdicts": [{"target": "abc1234", "impact": "neutral",
                   "why": "只改文档", "action": "keep"}],
     "risks": ["文档漂移"], "tomorrow": ["看 arch 产物"]}
md = D.render(EV, V)
for sec in ("## 一句话", "## 系统现状（测出来的）", "## 今天改了什么"):
    check(f"含「{sec}」", sec in md)
check("写出判定", "neutral" in md and "都是文档改动" in md)
check("带提交行", "abc1234" in md)

md0 = D.render(EV, {})
check("无判定时明说，不假装有结论", "判定模型不可用" in md0)
check("无判定时不留 better/neutral 字样在总结里", "**better**" not in md0)

print("\n[2a] canary 抖动要单独标出来，不能混成退化")
EVF = json.loads(json.dumps(EV))
EVF["health"]["canary"] = {"passed": 8, "total": 8, "regressed": False,
                           "why": "无退化", "fails": [], "flaky": ["invariants"]}
mdf = D.render(EVF, {})
check("标出抖动重跑通过", "抖动重跑通过：invariants" in mdf)
check("抖动不算退化", "**退化**" not in mdf)

print("\n[2b] 审核建议必须可执行（模型会编 pytest / 不存在的文件）")
check("编造的 pytest 参数被拒", not D._actionable("运行 `pytest --run-frozen` 确认稳定"))
check("提到不存在文件被拒", not D._actionable("在 docs/NOT-EXIST.md 里补一节说明"))
check("真实文件通过", D._actionable("在 docs/ARCHITECTURE_ZH.md 中补全子命令说明"))
check("省略 docs/ 前缀也认", D._actionable("在 ARCHITECTURE_ZH.md 补一节"))
check("没有文件路径的纯口号被拒", not D._actionable("盯一下架构文档的质量"))
check("建议解冻被拒（冻结是设计，不是 bug）",
      not D._actionable("解冻 tests/test-core.py 之后放开改"))

print("\n[3] 回滚建议只给命令")
VR = {"system_impact": "worse", "summary": "有问题",
      "verdicts": [{"target": "abc1234", "impact": "harmful",
                    "why": "改坏了 canary", "action": "revert"}]}
md2 = D.render(EV, VR)
check("有回滚段", "## 回滚方法" in md2)
check("给出 revert 命令", "git -C ~/agent-stack revert --no-edit abc1234" in md2)
check("明确说不自动执行", "没有自动执行" in md2)

print("\n[4] 判定者：按档位选、跨家族、并且记下来")
# 每日复盘是唯一会下"今天这套系统变差了"这种结论的地方。原来
# `complete_json(kind="review")` 不排除任何家族、也不记录是谁判的——
# 等于让实现者给自己打分，报告里还查不出出处。
import agent_stack.llm as _LLM  # noqa: E402

_SEEN: list[str] = []


def _fake_complete_json(prompt, **kw):
    _SEEN.append(str(kw.get("model") or ""))
    return {"system_impact": "neutral", "summary": "没变", "verdicts": [],
            "risks": [], "tomorrow": []}


_orig = _LLM.complete_json
_LLM.complete_json = _fake_complete_json
try:
    vj = D.judge(EV)
finally:
    _LLM.complete_json = _orig

check("judge 走通了", bool(vj) and vj.get("system_impact") == "neutral", str(vj)[:120])
check("判定用的是档位内选出来的模型（不是随手挑）",
      bool(_SEEN) and _SEEN[0] == (vj.get("auditor_model") or ""), str(_SEEN))
check("记录判定者家族", bool(vj.get("auditor_family")), str(vj.get("auditor_family")))
check("记录判定者 rank 且不低于终审档位",
      float(vj.get("auditor_rank") or 0) >= 44, str(vj.get("auditor_rank")))
check("报告里写得出判定者", "判定者：" in D.render(EV, vj), D.render(EV, vj)[:200])

print("\n[5] 日报活动统计不能漏掉 Quad topic（无 ledger.json）")
import tempfile
import time
from agent_stack.flow.engine_router import QUAD_ENGINE
_td = Path(tempfile.mkdtemp(prefix="daily-quad-"))
_q = _td / "q1"
(_q / "nodes" / "u1").mkdir(parents=True)
(_q / "meta.json").write_text(json.dumps({
    "phase": "closed", "engine_version": QUAD_ENGINE}), encoding="utf-8")
(_q / "nodes" / "u1" / "unit.json").write_text(json.dumps({
    "unit_id": "u1", "phase": "COMPLETED", "goal": "Quad 交付目标"}),
    encoding="utf-8")
from datetime import datetime as _dt
(_q / "nodes" / "u1" / "events.jsonl").write_text(
    json.dumps({"ts": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
                "event": "unit.step"}) + "\n",
    encoding="utf-8")
_old_topics = D.TOPICS
D.TOPICS = _td
try:
    _act = D.topics_activity(time.time() - 3600)
    _act_old = D.topics_activity(
        __import__("datetime").datetime.strptime("2026-12-29 00:00:00",
                                                "%Y-%m-%d %H:%M:%S").timestamp())
finally:
    D.TOPICS = _old_topics
check("Quad 节点活动进入日报窗口",
      any(a["topic"] == "q1" and a["task"] == "u1"
          and a["state"] == "COMPLETED" for a in _act), str(_act))
check("窗口外 Quad 活动不混入", not _act_old, str(_act_old))

print("\n" + "=" * 50)
print(f"通过 {len(PASS)} / 失败 {len(FAIL)}")
if FAIL:
    print("失败项：" + "；".join(FAIL))
sys.exit(1 if FAIL else 0)
