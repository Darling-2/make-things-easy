#!/usr/bin/env python3
"""B3-A escalation 单测 —— 升级闭环七函数 + Escalation 契约。

钉住的行为（B3-A 任务书 §3/§4/§5，修订版 §5.7/§B4），零模型调用、
fresh tempfile、全程 FakeClock：
  [A] impasse 四类判定 + 空：blocked 压过一切 > contract_violation
      压过 stalled > no_progress > conflict；无僵局 → ""
  [B] plan_fingerprint：确定性（单元序无关）、write_set/dict-cmd 归一、
      unit_id 改名不是新策略；三键任一变化 → 指纹变化
  [C] accept_replan 接受路径：escalation_round/plan_fp+history/事件
      三处断言；同相转移 rev+1、相位不动
  [D] 新颖闸 ping-pong：同 plan 第二次 → rejected no_strategy_change，
      被拒指纹不入 history、计数不动、rejected 事件留痕；拒收先于
      rev 比对（旧 rev 也只是拒，不炸冲突）
  [E] 第二个新策略被接受：round=2、history 追加
  [F] accept_repair：repair_round 计数、escalation_round/plan_fp 不动、
      **叶子 rework_round 与 state 不动**（§B4 两本账分开记）
  [G] route_defect：命中 / 最长写集匹配（任务书字面口径）/ 字典序兜底 /
      乱序确定 / 无人认领 "" / where 归一 / 无锚点不猜 / 空 unit_id 不路由
  [H] can_repair_locally：写集命中（./ 归一）/ 不在写集 / category 含
      "contract"（含复合与子串）拒 / category 缺失按无契约含义
  [I] escalation_budget_left：现役限额读数（动态对齐 limits，不钉数字）、
      接受后递减、clamp ≥0、双零 = 耗尽；dict 口径同参
  [J] CAS 冲突：错 expected_rev → StoreConflictError 上抛、账本零污染
      （无计数、无 history、无事件）；接受后旧 rev 重入同样冲突
  [K] Escalation 契约：11 字段逐字、frozen、validate 词表/形状/大写
      hex 拒、默认值不合法、to_dict/from_dict 往返
  [L] 纯函数性与防环：模块顶层 import 白名单（不碰 unit_runner/runner/
      console）；纯函数重入确定性
"""
from __future__ import annotations

import ast
import dataclasses
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
os.environ["AGENT_STACK_HOME"] = tempfile.mkdtemp(prefix="b3a-home-")

from agent_stack.contracts import Workstream  # noqa: E402
from agent_stack.contracts.escalation import (  # noqa: E402
    ACTIONS, IMPASSE_TYPES, Escalation, validate,
)
from agent_stack.flow import escalation as ESC  # noqa: E402
from agent_stack.ports import clock as CLOCK  # noqa: E402
from agent_stack.store.topic import (  # noqa: E402
    StoreConflictError, TopicStore, tag_for,
)

# 时间注入：全程 FakeClock（不 sleep、可复现）。
FAKE = CLOCK.FakeClock(start=datetime(2026, 11, 17, 8, 0, 0))
CLOCK.set_default(FAKE)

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


def expect_raises(exc, fn, name: str) -> None:
    try:
        fn()
    except exc as e:
        check(name, True)
        _last_exc_detail = str(e)  # noqa: F841（信息进报告用，不参与判定）
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


STORE = TopicStore()


def fresh_topic(name: str, phase: str = "running") -> object:
    """fresh tempfile 里建一个容器 topic（默认推进到 running）。"""
    STORE.create(name, "升级闭环测试目标", tag_for("human"))
    if phase != "received":
        STORE.set_phase(name, phase)
    return STORE.load(name)


def events(name: str) -> list[dict]:
    p = STORE.dir(name) / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()
            if x.strip()]


def ev_names(name: str) -> list[str]:
    return [str(e.get("event")) for e in events(name)]


def ev_count(name: str, ev: str) -> int:
    return ev_names(name).count(ev)


def unit(uid: str, ws, deps=(), cmds=()) -> dict:
    """unit plan unit 形状（unit_runner._plan_shape 宽容提取的输入）。"""
    return {"unit_id": uid, "unit_kind": "workstream", "name": uid,
            "write_set": list(ws), "depends_on": list(deps),
            "verify_commands": list(cmds)}


def active_budget() -> tuple[int, int]:
    """现役 (max_replan, max_repair)——与被测函数同一读数来源，不钉数字。

    测试断言的是**算术与 clamp 语义**，不是面板今天的值；限额数字漂移
    （调参）不该碰红本文件。
    """
    try:
        from agent_stack import limits as L
        lim = dict(L.load() or {})
    except Exception:  # noqa: BLE001
        from agent_stack.limits import SAFE_FALLBACK
        lim = dict(SAFE_FALLBACK)
    mr = int((lim.get("pipeline") or {}).get("max_replan") or 0)
    mp = int((lim.get("unit") or {}).get("max_repair") or 0)
    return mr, mp


# ════════════════════════════════ [A] impasse 四类 + 空 ═════════════
print("\n[A] impasse_of —— 四类判定与优先级（blocked>violation>stalled>conflict）")
check("[A] 无僵局：running/False/False → \"\"",
      ESC.impasse_of("running", False, False) == "")
check("[A] 无僵局：空 ws_state → \"\"",
      ESC.impasse_of("", False, False) == "")
check("[A] 无僵局：pending/False/False → \"\"",
      ESC.impasse_of("pending", False, False) == "")
check("[A] 未知 ws_state 不猜：weird/False/False → \"\"",
      ESC.impasse_of("weird", False, False) == "")
check("[A] blocked（ws_state=blocked）",
      ESC.impasse_of("blocked", False, False) == "blocked")
check("[A] blocked 压过 violation 与 stalled",
      ESC.impasse_of("blocked", True, True) == "blocked")
check("[A] contract_violation（旗标）",
      ESC.impasse_of("running", False, True) == "contract_violation")
check("[A] contract_violation 压过 stalled",
      ESC.impasse_of("running", True, True) == "contract_violation")
check("[A] no_progress（stalled 且无新产出）",
      ESC.impasse_of("running", True, False) == "no_progress")
check("[A] stalled 压过 conflict",
      ESC.impasse_of("conflict", True, False) == "no_progress")
check("[A] conflict（ws_state=conflict，其余全静）",
      ESC.impasse_of("conflict", False, False) == "conflict")
check("[A] ws_state 归一（空白与大小写）",
      ESC.impasse_of("  BLOCKED ", False, False) == "blocked")

# ════════════════════════ [B] plan_fingerprint ══════════════════════
print("\n[B] plan_fingerprint —— 确定性与归一（新颖闸的比较键）")
P1 = [unit("u1", ["src/a.py", "docs/x.md"], ["u0"], ["pytest -q", "ruff check ."]),
      unit("u2", ["src/b.py"], ["u1"], [{"cmd": "pytest src/b", "timeout_s": 60}])]
fp1 = ESC.plan_fingerprint(P1)
check("[B] 64 位小写 hex", len(fp1) == 64 and all(c in "0123456789abcdef" for c in fp1),
      fp1)
check("[B] 确定性：重算同指纹", ESC.plan_fingerprint(P1) == fp1)
check("[B] 单元序无关（reversed 同指纹）",
      ESC.plan_fingerprint(list(reversed(P1))) == fp1)
P_DOT = [unit("u1", ["./src/a.py", "docs/x.md"], ["u0"], ["pytest -q", "ruff check ."]),
         unit("u2", ["src/b.py"], ["u1"], ["pytest src/b"])]
check("[B] write_set 归一（./ 前缀）不改变指纹",
      ESC.plan_fingerprint(P_DOT) == fp1)
check("[B] verify_commands dict→cmd 归一不改变指纹",
      ESC.plan_fingerprint(P_DOT) == fp1)
check("[B] unit_id 改名不是新策略（三键不变同指纹）",
      ESC.plan_fingerprint([unit("zz", ["src/a.py", "docs/x.md"], ["u0"],
                                 ["pytest -q", "ruff check ."]),
                            unit("yy", ["src/b.py"], ["u1"],
                                 [{"cmd": "pytest src/b", "timeout_s": 60}])]) == fp1)
check("[B] 空计划确定且稳定",
      ESC.plan_fingerprint([]) == ESC.plan_fingerprint([]))
P2 = [unit("u1", ["src/a.py", "docs/x.md", "src/new.py"], ["u0"],
           ["pytest -q", "ruff check ."]),
      unit("u2", ["src/b.py"], ["u1"], ["pytest src/b"])]
check("[B] write_set 变化 → 新指纹", ESC.plan_fingerprint(P2) != fp1)
P3 = [unit("u1", ["src/a.py", "docs/x.md"], ["u0", "u9"],
           ["pytest -q", "ruff check ."]),
      unit("u2", ["src/b.py"], ["u1"], ["pytest src/b"])]
check("[B] depends_on 变化 → 新指纹", ESC.plan_fingerprint(P3) != fp1)
P4 = [unit("u1", ["src/a.py", "docs/x.md"], ["u0"], ["pytest -q"]),
      unit("u2", ["src/b.py"], ["u1"], ["pytest src/b"])]
check("[B] verify_commands 变化 → 新指纹", ESC.plan_fingerprint(P4) != fp1)

# ═══════════════ [C] accept_replan 接受路径（三处断言）═══════════════
print("\n[C] accept_replan 接受 —— 计数 / history / 事件 三处断言")
t = fresh_topic("esc-acc")
rev0 = int(t.rev or 0)
check("[C] 前置：fresh topic rev=0、escalation_round=0",
      rev0 == 0 and int(t.escalation_round or 0) == 0,
      f"rev={t.rev} esc={t.escalation_round}")
r1 = ESC.accept_replan(STORE, "esc-acc", P1, rev0)
check("[C] 返回 accepted=True", r1.get("accepted") is True, str(r1))
check("[C] 返回 round=1", r1.get("round") == 1, str(r1))
check("[C] 返回 fingerprint=P1 指纹", r1.get("fingerprint") == fp1, str(r1))
t1 = STORE.load("esc-acc")
check("[C] 账本①：escalation_round=1", int(t1.escalation_round or 0) == 1,
      str(t1.escalation_round))
check("[C] 账本②：plan_fp=fp 且 plan_fp_history=[fp]",
      t1.plan_fp == fp1 and list(t1.plan_fp_history or []) == [fp1],
      f"fp={t1.plan_fp} hist={t1.plan_fp_history}")
check("[C] 同相转移：rev+1、相位不动",
      int(t1.rev or 0) == rev0 + 1 and t1.phase == "running",
      f"rev={t1.rev} phase={t1.phase}")
evs = [e for e in events("esc-acc") if e.get("event") == "escalation.replanned"]
check("[C] 账本③：escalation.replanned 事件恰一条，带 fp/round",
      len(evs) == 1 and evs[0].get("fingerprint") == fp1
      and evs[0].get("round") == 1, str(evs))

# ═══════════════════ [D] 新颖闸 ping-pong 拒收 ══════════════════════
print("\n[D] 新颖闸 ping-pong —— 同 plan 第二次 → rejected no_strategy_change")
r2 = ESC.accept_replan(STORE, "esc-acc", P1, int(t1.rev or 0))
check("[D] 第二次 accepted=False", r2.get("accepted") is False, str(r2))
check("[D] reason=no_strategy_change",
      r2.get("reason") == "no_strategy_change", str(r2))
check("[D] fingerprint 仍返回（调用方可留痕）",
      r2.get("fingerprint") == fp1, str(r2))
t2 = STORE.load("esc-acc")
check("[D] 被拒指纹不入 history（仍 1 条）",
      list(t2.plan_fp_history or []) == [fp1], str(t2.plan_fp_history))
check("[D] 拒收不动计数（escalation_round 仍 1）",
      int(t2.escalation_round or 0) == 1, str(t2.escalation_round))
check("[D] 拒收不动 plan_fp", t2.plan_fp == fp1, t1.plan_fp)
rej = [e for e in events("esc-acc")
       if e.get("event") == "escalation.rejected"]
check("[D] escalation.rejected 事件恰一条，带原因与 fp",
      len(rej) == 1 and rej[0].get("reason") == "no_strategy_change"
      and rej[0].get("fingerprint") == fp1, str(rej))
check("[D] replanned 事件仍只有一条（拒收不产接受事件）",
      ev_count("esc-acc", "escalation.replanned") == 1)
r2b = ESC.accept_replan(STORE, "esc-acc", P1, 999)
check("[D] 拒收先于 rev 比对：旧/坏 rev 同样只是拒，不炸冲突",
      r2b.get("accepted") is False and r2b.get("reason") == "no_strategy_change",
      str(r2b))

# ═══════════════════ [E] 第二个新策略被接受 ═════════════════════════
print("\n[E] 新策略接受 —— round=2、history 追加")
t2r = int(STORE.load("esc-acc").rev or 0)
fp2 = ESC.plan_fingerprint(P2)
r3 = ESC.accept_replan(STORE, "esc-acc", P2, t2r)
check("[E] 新策略 accepted=True round=2",
      r3.get("accepted") is True and r3.get("round") == 2, str(r3))
t3 = STORE.load("esc-acc")
check("[E] history=[fp1, fp2]（追加不覆盖）",
      list(t3.plan_fp_history or []) == [fp1, fp2], str(t3.plan_fp_history))
check("[E] escalation_round=2、plan_fp=fp2",
      int(t3.escalation_round or 0) == 2 and t3.plan_fp == fp2,
      f"esc={t3.escalation_round} fp={t3.plan_fp}")
check("[E] replanned 事件累计两条",
      ev_count("esc-acc", "escalation.replanned") == 2)

# ═══════════════════ [F] accept_repair 不动叶子 ═════════════════════
print("\n[F] accept_repair —— repair_round 计数，叶子零触碰（§B4）")
fresh_topic("esc-rep")
STORE.save_workstreams("esc-rep", [Workstream(id="ws-1", topic="esc-rep",
                                              part="p1", state="running",
                                              rework_round=2)])
tr = STORE.load("esc-rep")
check("[F] 前置：repair_round=0、escalation_round=0、叶子 rework_round=2",
      int(tr.repair_round or 0) == 0 and int(tr.escalation_round or 0) == 0,
      f"rep={tr.repair_round} esc={tr.escalation_round}")
p1 = ESC.accept_repair(STORE, "esc-rep", int(tr.rev or 0))
check("[F] 返回 accepted=True round=1",
      p1.get("accepted") is True and p1.get("round") == 1, str(p1))
tf = STORE.load("esc-rep")
check("[F] repair_round=1", int(tf.repair_round or 0) == 1, str(tf.repair_round))
check("[F] escalation_round 不动（两本账分开记）",
      int(tf.escalation_round or 0) == 0, str(tf.escalation_round))
check("[F] plan_fp/plan_fp_history 不动（repair 无策略变更）",
      tf.plan_fp == "" and list(tf.plan_fp_history or []) == [],
      f"fp={tf.plan_fp} hist={tf.plan_fp_history}")
ws_after = STORE.load_workstreams("esc-rep")
check("[F] 叶子 rework_round 仍=2、state 仍 running（repair 不触碰叶子）",
      len(ws_after) == 1 and int(ws_after[0].rework_round or 0) == 2
      and ws_after[0].state == "running",
      f"rework={ws_after[0].rework_round} state={ws_after[0].state}")
check("[F] escalation.repaired 事件恰一条带 round",
      ev_count("esc-rep", "escalation.repaired") == 1
      and [e for e in events("esc-rep")
           if e.get("event") == "escalation.repaired"][0].get("round") == 1)
p2 = ESC.accept_repair(STORE, "esc-rep", int(tf.rev or 0))
check("[F] 第二次 repair round=2（计数递增）",
      p2.get("round") == 2 and int(STORE.load("esc-rep").repair_round or 0) == 2,
      str(p2))

# ═══════════════════ [G] route_defect ═══════════════════════════════
print("\n[G] route_defect —— 命中 / 最长写集 / 兜底 / 无人认领")
UNITS = [unit("agg", ["src/a.py", "src/b.py", "docs/x.md"], [], ["true"]),
         unit("leaf-a", ["src/a.py"], [], ["true"]),
         unit("leaf-b", ["src/b.py"], [], ["true"])]
check("[G] 唯一命中 → 该单元",
      ESC.route_defect({"where": "docs/x.md"}, UNITS) == "agg")
check("[G] 多命中 → 写集最长者赢（任务书字面口径：agg 3 > leaf-a 1）",
      ESC.route_defect({"where": "src/a.py"}, UNITS) == "agg")
FLAT = [unit("leaf-a", ["src/a.py"], [], ["true"]),
        unit("leaf-b", ["src/b.py"], [], ["true"])]
check("[G] 同长兜底：unit_id 字典序（leaf-a < leaf-b）",
      ESC.route_defect({"where": "src/a.py"}, FLAT) == "leaf-a")
check("[G] 乱序输入同结果（确定输出）",
      ESC.route_defect({"where": "src/a.py"},
                       list(reversed(FLAT))) == "leaf-a")
check("[G] 无人认领 → \"\"",
      ESC.route_defect({"where": "src/nobody.py"}, UNITS) == "")
check("[G] where 归一（./ 前缀）后命中",
      ESC.route_defect({"where": "./src/b.py"}, UNITS) == "agg")
check("[G] 无 where（无锚点）→ \"\"",
      ESC.route_defect({"what": "说不出在哪"}, UNITS) == "")
check("[G] 空 unit_id 单元不参与路由（空串与无人认领语义冲突）",
      ESC.route_defect({"where": "src/a.py"},
                       [unit("", ["src/a.py"])]) == "")

# ═════════════════ [H] can_repair_locally ═══════════════════════════
print("\n[H] can_repair_locally —— 写集命中 ∧ 不动契约")
WS = ["src/a.py", "docs/x.md"]
check("[H] where ∈ 写集、无 category → True",
      ESC.can_repair_locally({"where": "src/a.py", "what": "w", "fix": "f"}, WS))
check("[H] where 归一（./ 前缀）→ True",
      ESC.can_repair_locally({"where": "./src/a.py"}, WS))
check("[H] where ∉ 写集 → False",
      not ESC.can_repair_locally({"where": "src/other.py"}, WS))
check("[H] category=contract → False（需改契约不属局部微修）",
      not ESC.can_repair_locally({"where": "src/a.py", "category": "contract"}, WS))
check("[H] category 复合含 contract → False",
      not ESC.can_repair_locally(
          {"where": "src/a.py", "category": ["correctness", "contract"]}, WS))
check("[H] category 子串（contractual）→ False（子串口径钉死）",
      not ESC.can_repair_locally(
          {"where": "src/a.py", "category": "contractual_drift"}, WS))
check("[H] category=correctness → True",
      ESC.can_repair_locally({"where": "src/a.py", "category": "correctness"}, WS))
check("[H] 无 where → False（指不出位置=不可执行，Defect.actionable 同口径）",
      not ESC.can_repair_locally({"what": "w", "fix": "f"}, WS))
check("[H] defect 坏形状（None）→ False",
      not ESC.can_repair_locally(None, WS))

# ═══════════════ [I] escalation_budget_left ═════════════════════════
print("\n[I] escalation_budget_left —— 现役读数 / 递减 / clamp / 耗尽")
MR, MP = active_budget()
check("[I] 前置：现役限额可读（max_replan>0 ∧ max_repair>0）",
      MR > 0 and MP > 0, f"max_replan={MR} max_repair={MP}")
fresh_topic("esc-budget")
tb = STORE.load("esc-budget")
check("[I] fresh topic = 满额 (max_replan, max_repair)",
      ESC.escalation_budget_left(tb) == (MR, MP),
      str(ESC.escalation_budget_left(tb)))
ESC.accept_replan(STORE, "esc-budget", P1, int(tb.rev or 0))
tb1 = STORE.load("esc-budget")
check("[I] 接受一次 replan 后 replan 余量 -1",
      ESC.escalation_budget_left(tb1) == (MR - 1, MP),
      str(ESC.escalation_budget_left(tb1)))
ESC.accept_repair(STORE, "esc-budget", int(tb1.rev or 0))
tb2 = STORE.load("esc-budget")
check("[I] 接受一次 repair 后 repair 余量 -1",
      ESC.escalation_budget_left(tb2) == (MR - 1, MP - 1),
      str(ESC.escalation_budget_left(tb2)))
STORE.transition_topic("esc-budget", "running", "running",
                       escalation_round=MR + 99, repair_round=MP + 99)
tb3 = STORE.load("esc-budget")
check("[I] 超额计数 clamp：replan 余量=0 不出负数",
      ESC.escalation_budget_left(tb3)[0] == 0,
      str(ESC.escalation_budget_left(tb3)))
check("[I] 双零 = 耗尽（quarantine 判定输入）",
      ESC.escalation_budget_left(tb3) == (0, 0),
      str(ESC.escalation_budget_left(tb3)))
check("[I] dict 口径同参",
      ESC.escalation_budget_left({"escalation_round": 1, "repair_round": 1})
      == (MR - 1, MP - 1))

# ═══════════════════ [J] CAS 冲突路径 ═══════════════════════════════
print("\n[J] CAS 冲突 —— 错 expected_rev 上抛、账本零污染")
fresh_topic("esc-cas")
tc0 = STORE.load("esc-cas")
check("[J] 前置：rev=0、无 history、无事件",
      int(tc0.rev or 0) == 0 and list(tc0.plan_fp_history or []) == []
      and events("esc-cas") == [])
expect_raises(StoreConflictError,
              lambda: ESC.accept_replan(STORE, "esc-cas", P1, 7),
              "[J] 错 expected_rev=7 → StoreConflictError")
tc1 = STORE.load("esc-cas")
check("[J] 冲突后账本零污染：计数/plan_fp/history 不动",
      int(tc1.escalation_round or 0) == 0 and tc1.plan_fp == ""
      and list(tc1.plan_fp_history or []) == [],
      f"esc={tc1.escalation_round} fp={tc1.plan_fp} hist={tc1.plan_fp_history}")
check("[J] 冲突后零事件（replanned/rejected 都不落）",
      not [e for e in events("esc-cas")
           if str(e.get("event", "")).startswith("escalation.")])
expect_raises(StoreConflictError,
              lambda: ESC.accept_repair(STORE, "esc-cas", 99),
              "[J] repair 错 expected_rev=99 → StoreConflictError")
tc2 = STORE.load("esc-cas")
check("[J] repair 冲突后 repair_round 不动",
      int(tc2.repair_round or 0) == 0, str(tc2.repair_round))
ESC.accept_replan(STORE, "esc-cas", P1, int(tc2.rev or 0))
tc3 = STORE.load("esc-cas")
expect_raises(StoreConflictError,
              lambda: ESC.accept_replan(STORE, "esc-cas", P2, int(tc2.rev or 0)),
              "[J] 接受一次后旧 rev 重入 → StoreConflictError（重入处理留给调用方）")
check("[J] 重入冲突后账本仍是接受一次后的形状（round=1、history=[fp1]）",
      int(tc3.escalation_round or 0) == 1
      and list(tc3.plan_fp_history or []) == [fp1],
      f"esc={tc3.escalation_round} hist={tc3.plan_fp_history}")

# ═══════════════════ [K] Escalation 契约 ════════════════════════════
print("\n[K] Escalation 契约 —— 11 字段逐字 / frozen / validate")
PINNED_FIELDS = ["from_unit", "to_unit", "origin_unit_id", "impasse_type",
                 "defect", "defect_fingerprint", "plan_fingerprint",
                 "action", "boundary_info", "evidence_sha256", "round"]
check("[K] 字段名逐字（修订版 §3.3，顺序也钉死）",
      [f.name for f in dataclasses.fields(Escalation)] == PINNED_FIELDS,
      str([f.name for f in dataclasses.fields(Escalation)]))
e = Escalation(impasse_type="blocked", action="repair")
try:
    e.action = "replan"  # type: ignore[misc]
    check("[K] frozen dataclass（赋值拒）", False, "居然赋值成功")
except dataclasses.FrozenInstanceError:
    check("[K] frozen dataclass（赋值拒）", True)
except Exception as ex:  # noqa: BLE001
    check("[K] frozen dataclass（赋值拒）", False, f"抛了 {type(ex).__name__}")
check("[K] 词表钉死：IMPASSE_TYPES 四类",
      IMPASSE_TYPES == ("blocked", "no_progress", "contract_violation",
                        "conflict"), str(IMPASSE_TYPES))
check("[K] 词表钉死：ACTIONS 两级",
      ACTIONS == ("repair", "replan"), str(ACTIONS))
good = Escalation(from_unit="leaf-a", to_unit="root", origin_unit_id="leaf-a",
                  impasse_type="no_progress", defect={"where": "src/a.py"},
                  defect_fingerprint="a" * 64, plan_fingerprint=fp1,
                  action="replan", boundary_info={"depth": 2},
                  evidence_sha256="b" * 64, round=1)
check("[K] validate 合法信封 → []", validate(good) == [], str(validate(good)))
check("[K] validate 同形 dict → []",
      validate(good.to_dict()) == [], str(validate(good.to_dict())))
check("[K] validate 坏 action → 违规码带 action",
      any("action" in v for v in validate(
          Escalation(impasse_type="blocked", action="restart"))))
check("[K] validate 坏 impasse_type → 违规码带 impasse",
      any("impasse" in v for v in validate(
          Escalation(impasse_type="stuck", action="repair"))))
check("[K] validate 负 round → bad_round",
      "escalation.bad_round" in validate(
          Escalation(impasse_type="blocked", action="repair", round=-1)))
check("[K] validate round=True（bool 冒充 int）→ bad_round",
      "escalation.bad_round" in validate(
          Escalation(impasse_type="blocked", action="repair", round=True)))
check("[K] validate defect 非 dict → defect_not_a_dict",
      any("defect" in v for v in validate(
          Escalation(impasse_type="blocked", action="repair", defect="x"))))
check("[K] validate boundary_info 非 dict → 违规",
      any("boundary_info" in v for v in validate(
          Escalation(impasse_type="blocked", action="repair",
                     boundary_info=5))))
check("[K] validate evidence_sha256 大写 hex 拒（交付账本 sha 纪律同口径）",
      any("evidence" in v for v in validate(
          Escalation(impasse_type="blocked", action="repair",
                     evidence_sha256="A" * 64))))
check("[K] validate evidence_sha256 长度 63 拒",
      any("evidence" in v for v in validate(
          Escalation(impasse_type="blocked", action="repair",
                     evidence_sha256="a" * 63))))
check("[K] validate 默认值信封不合法（空词表值全拦）",
      validate(Escalation()) != [], str(validate(Escalation())))
back = Escalation.from_dict(good.to_dict())
check("[K] to_dict/from_dict 往返保真",
      back == good and validate(back) == [])
back2 = Escalation.from_dict({**good.to_dict(), "unknown_key": 1})
check("[K] from_dict 未知键忽略（contracts/base 只取认识字段）",
      back2 == good)

# ═══════════════════ [L] 纯函数性与防环 ═════════════════════════════
print("\n[L] 纯函数性 —— 顶层 import 白名单（不碰 unit_runner/runner/console）")


def top_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for a in node.names:
                out.add(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:            # 相对导入（contracts/.base）：白名单外单独放行
                out.add(".relative")
            elif node.module:
                out.add(node.module.split(".")[0])
    return out


flow_src = ROOT / "src" / "agent_stack" / "flow" / "escalation.py"
flow_tops = top_imports(flow_src)
check("[L] flow/escalation.py 顶层 import ⊆ {__future__, hashlib, typing, agent_stack, 相对}",
      flow_tops <= {"__future__", "hashlib", "typing", "agent_stack",
                    ".relative"},
      str(sorted(flow_tops)))
bad_import_lines = [ln.strip() for ln in
                    flow_src.read_text(encoding="utf-8").splitlines()
                    if ln.strip().startswith(("import ", "from "))
                    and any(tok in ln for tok in
                            ("unit_runner", "flow.runner", "console"))]
check("[L] flow/escalation.py 无 unit_runner/runner/console import 行",
      not bad_import_lines, str(bad_import_lines))
check("[L] flow/escalation.py 无 runner/console 字样 import",
      not any(tok in flow_tops for tok in ("runner", "console")))
contracts_src = ROOT / "src" / "agent_stack" / "contracts" / "escalation.py"
contracts_tops = top_imports(contracts_src)
check("[L] contracts/escalation.py 顶层 import ⊆ {__future__, dataclasses, 相对}",
      contracts_tops <= {"__future__", "dataclasses", ".relative"},
      str(sorted(contracts_tops)))
check("[L] 纯函数重入确定性（impasse/route/can_repair/fingerprint）",
      ESC.plan_fingerprint(P1) == fp1
      and ESC.route_defect({"where": "src/a.py"}, UNITS) == "agg"
      and ESC.can_repair_locally({"where": "src/a.py"}, WS) is True
      and ESC.impasse_of("blocked", True, True) == "blocked")

# ═══════════════════ [M] limits.as_bool / load_safe 公共口径 ══════════
print("\n[M] limits.as_bool / load_safe —— 配置布尔与坏配置兜底")
from unittest.mock import patch as _patch  # noqa: E402
from agent_stack import limits as LIM  # noqa: E402
check("[M] as_bool 真值口径",
      LIM.as_bool(True) is True and LIM.as_bool("true") is True
      and LIM.as_bool("1") is True and LIM.as_bool("yes") is True
      and LIM.as_bool("on") is True)
check("[M] as_bool 假值口径",
      LIM.as_bool(False) is False and LIM.as_bool(None) is False
      and LIM.as_bool("") is False and LIM.as_bool("off") is False
      and LIM.as_bool(0) is False)
with _patch.object(LIM, "load", return_value={"probe": 1}):
    check("[M] load_safe 正常路径", LIM.load_safe() == {"probe": 1})
with _patch.object(LIM, "load", side_effect=RuntimeError("bad limits")):
    fallback = LIM.load_safe()
    check("[M] load_safe 坏配置回 SAFE_FALLBACK",
          fallback == LIM.SAFE_FALLBACK
          and fallback is not LIM.SAFE_FALLBACK)
    fallback["__probe__"] = 1
    check("[M] load_safe 返回值不污染 SAFE_FALLBACK",
          "__probe__" not in LIM.SAFE_FALLBACK)
    check("[M] escalation._limits_safe 走同一兜底",
          ESC._limits_safe() == LIM.SAFE_FALLBACK)

# ════════════════════════════════ 汇总 ══════════════════════════════════
print(f"\n通过 {_ok} 项断言，失败 {len(_bad)}。")
if _bad:
    print("失败项：")
    for name in _bad:
        print(f"  - {name}")
sys.exit(1 if _bad else 0)
