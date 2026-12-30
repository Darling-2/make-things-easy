#!/usr/bin/env python3
"""控制台「agent 会话卡片」投影 —— 每个 agent 一句话说清在做什么、到哪一步。

`sessions.json` 只有裸 key（长哈希）与会话 id；桌面端「会话」页要像子智能体卡片一样
展示「谁在做什么 / 到哪一步 / 最近进展」。这个投影是只读派生，不写账本、不造完成态。

这个文件钉：
  [A] headline：剥套话开场（工作区当前为空…）、取第一个实义分句、超长在分句符/空白收口
  [B] parse_key：Quad 新键 / 带 epoch 键 / task 后缀 / 旧引擎键
  [C] 状态：done / failed / started（已开始）/ pending；同槽多轮以末轮为准并累加用时与 token
  [D] 标题与摘要：任务 goal 优先、角色动作兜底、失败取 error、完成取输出首行
  [E] 集成：decorate_sessions 保留原字段并补 card；unit 详情与 session_messages 带 card
全程临时目录，不启 HTTP、不调模型。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import console as C
from agent_stack.apps import console_sessions as CS
from agent_stack.store import transcripts as TR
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


print("\n[A] headline 一句话标题")
check("[A] 剥掉「工作区当前为空…」套话，在冒号处收口",
      CS.headline("工作区当前为空，直接实现即可，无需探索。在当前工作区实现 Python 模块 strutil.py：提供 reverse_words 与 is_palindrome。")
      == "在当前工作区实现 Python 模块 strutil.py…",
      CS.headline("工作区当前为空，直接实现即可，无需探索。在当前工作区实现 Python 模块 strutil.py：提供 reverse_words 与 is_palindrome。"))
check("[A] 句号开场白之后取第一个实义句",
      CS.headline("工作区当前为空。请实现 strutil.py：提供 reverse_words。") == "请实现 strutil.py…",
      CS.headline("工作区当前为空。请实现 strutil.py：提供 reverse_words。"))
check("[A] 短句整句保留（不加省略号）",
      CS.headline("阅读 beta/REQUIREMENTS.md") == "阅读 beta/REQUIREMENTS.md")
check("[A] 超长在空白/斜杠处收口，不把英文词切半",
      CS.headline("按 alpha/REQUIREMENTS.md 使用标准库实现 alpha/metrics.py 与 alpha/cli.py，并编写测试") == "按 alpha/REQUIREMENTS.md…",
      CS.headline("按 alpha/REQUIREMENTS.md 使用标准库实现 alpha/metrics.py 与 alpha/cli.py，并编写测试"))
check("[A] 空输入返回空串", CS.headline("") == "" and CS.headline(None) == "")

print("\n[B] parse_key 键解析")
check("[B] 带 epoch 的 executor 任务键",
      CS.parse_key("root:unitA:e0:executor:task:t1")
      == {"root": "root", "unit": "unitA", "role": "executor", "task_id": "t1"})
check("[B] 无 epoch 键",
      CS.parse_key("root:unitA:assembler")
      == {"root": "root", "unit": "unitA", "role": "assembler", "task_id": ""})
check("[B] 旧引擎键 executor:ws1",
      CS.parse_key("executor:ws1")
      == {"root": "", "unit": "", "role": "executor", "task_id": ""})
check("[B] checker:final 旧键", CS.parse_key("checker:final")["role"] == "checker")

_BASE = tempfile.mkdtemp(prefix="console-cards-")
_KEYS = ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
         "AGENT_STACK_DELIVERABLES")
_OLD_ENV = {k: os.environ.get(k) for k in _KEYS}
try:
    os.environ["AGENT_STACK_HOME"] = _BASE
    os.environ["AGENT_STACK_TOPICS"] = str(Path(_BASE) / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(_BASE) / "life")
    os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(_BASE) / "deliverables")
    (Path(_BASE) / "life").mkdir(parents=True, exist_ok=True)
    Path(os.environ["AGENT_STACK_TOPICS"]).mkdir(parents=True, exist_ok=True)

    from agent_stack.store.quad import QuadStore

    st = TopicStore(Path(_BASE) / "topics")
    st.create("cards", "卡片投影测试", tag_for("human"))
    st.set_phase("cards", "received", engine_version="quad_step_v1", unit_id="root")
    qs = QuadStore(st, "cards")
    qs.init_root("root", "卡片投影测试", {"root_goal": "卡片投影测试"})
    unit_dir = qs.root / "root"
    (unit_dir / "phase1_plan.json").write_text(json.dumps({
        "tasks": [
            {"id": "t1", "kind": "executor",
             "goal": "工作区当前为空。请实现 strutil.py：提供 reverse_words 与 is_palindrome。",
             "deliverable": "strutil.py"},
            {"id": "t2", "kind": "executor",
             "goal": "实现 notes.py 并附一份简短的 README。", "deliverable": "notes.py"},
            {"id": "t3", "kind": "executor",
             "goal": "补齐 cli.py 参数解析并写单测。", "deliverable": "cli.py"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    K_T1 = "root:root:e0:executor:task:t1"
    K_T2 = "root:root:e0:executor:task:t2"
    K_T3 = "root:root:e0:executor:task:t3"
    K_ASM = "root:root:e0:assembler"
    K_PLAN = "root:root:e0:planner"
    K_OLD = "executor:ws1"
    (st.dir("cards") / "sessions.json").write_text(json.dumps({"sessions": {
        K_T1: [{"id": "sid-t1", "model": "m1", "at": "2026-12-30 10:00:00"}],
        K_T2: [{"id": "sid-t2", "model": "m2", "at": "2026-12-30 10:05:00"}],
        K_T3: [{"id": "sid-t3", "model": "m1", "at": "2026-12-30 10:06:00"}],
        K_ASM: [{"id": "sid-asm", "model": "m1", "at": "2026-12-30 10:07:00"}],
        K_PLAN: [],
        K_OLD: [{"id": "sid-old", "at": "2026-12-30 09:00:00"}],
    }}, ensure_ascii=False), encoding="utf-8")

    # t1：同一会话两轮转录 —— 先失败后被重跑成功（状态必须看末轮，用时/token 累加）
    TR.record(st.root, "cards", K_T1, role="executor", driver="cli",
              prompt="p1", output="", rc=1, session_id="sid-t1",
              error="第一次失败", elapsed=10.0, model="m1")
    TR.record(st.root, "cards", K_T1, role="executor", driver="cli",
              prompt="p2", output="已完成 `strutil.py` 的实现并通过全部测试。\n\n更多细节",
              rc=0, session_id="sid-t1", input_tokens=100, output_tokens=20,
              elapsed=25.5, model="m1", meta={"agent": "doubao"})
    # t3：末轮失败
    TR.record(st.root, "cards", K_T3, role="executor", driver="cli",
              prompt="p3", output="", rc=143, session_id="sid-t3",
              error="驱动执行失败：timeout", elapsed=30.0)
    # assembler：成功
    TR.record(st.root, "cards", K_ASM, role="assembler", driver="cli",
              prompt="pa", output="阶段汇总已写入 report.md。", rc=0,
              session_id="sid-asm", elapsed=12.0, model="m1")

    rows = CS.decorate_sessions(st, "cards", C.sessions(st, "cards"))
    by_key = {r["key"]: r for r in rows}

    print("\n[C] 状态判定")
    c1 = by_key[K_T1]["card"]
    check("[C] 末轮 rc=0 判已完成，且不因前面失败轮翻成失败",
          c1["status"] == "done" and c1["status_label"] == "已完成" and c1["tone"] == "ok",
          str(c1))
    check("[C] 多轮用时与 token 累加，模型/执行者带上",
          c1["elapsed"] == 35.5 and c1["tokens_in"] == 100 and c1["tokens_out"] == 20
          and c1["model"] == "m1" and c1["agent"] == "doubao",
          str(c1))
    check("[C] 有会话登记但没有转录 → 已开始（不冒充完成）",
          by_key[K_T2]["card"]["status"] == "started"
          and by_key[K_T2]["card"]["status_label"] == "已开始",
          str(by_key[K_T2]["card"]))
    check("[C] 末轮 rc!=0 / error 非空 → 失败，摘要取 error",
          by_key[K_T3]["card"]["status"] == "failed"
          and by_key[K_T3]["card"]["status_label"] == "失败"
          and "timeout" in by_key[K_T3]["card"]["summary"],
          str(by_key[K_T3]["card"]))
    check("[C] 空历史槽位 → 待开始",
          by_key[K_PLAN]["card"]["status"] == "pending"
          and by_key[K_PLAN]["card"]["status_label"] == "待开始",
          str(by_key[K_PLAN]["card"]))
    check("[C] 旧引擎键也能出卡片（有记录未完成 → 已开始，不崩）",
          by_key[K_OLD]["card"]["role"] == "executor"
          and by_key[K_OLD]["card"]["status"] == "started",
          str(by_key[K_OLD].get("card")))

    print("\n[D] 标题 / 摘要 / 单元")
    check("[D] 任务会话标题是动宾短名（去套话 + 收口）",
          c1["title"] == "实现 strutil.py" and c1["task_id"] == "t1"
          and c1["unit"] == "根单元",
          str(c1))
    check("[D] 完成摘要取输出首行（去 Markdown 修饰）",
          c1["summary"] == "已完成 `strutil.py` 的实现并通过全部测试。",
          c1["summary"])
    check("[D] 未开始摘要退回任务目标摘要",
          by_key[K_T2]["card"]["summary"].startswith("实现 notes.py 并附一份简短的 README"),
          by_key[K_T2]["card"]["summary"])
    check("[D] 无任务的角色会话用角色动作；单元单独放 unit 字段",
          by_key[K_ASM]["card"]["title"] == "汇总交付"
          and by_key[K_ASM]["card"]["unit"] == "根单元"
          and by_key[K_ASM]["card"]["summary"] == "阶段汇总已写入 report.md。",
          str(by_key[K_ASM]["card"]))
    check("[D] 原字段原样保留（key/count/history/current）",
          by_key[K_T1]["key"] == K_T1 and by_key[K_T1]["count"] == 1
          and len(by_key[K_T1]["history"]) == 1
          and by_key[K_T1]["current"].get("id") == "sid-t1")

    check("[D] 单元英文 slug 名称人话化（根整合 / beta 实现）",
          CS.human_unit_name("root-integration") == "根整合"
          and CS.human_unit_name("beta-impl") == "beta 实现"
          and CS.human_unit_name("alpha_impl") == "alpha 实现"
          and CS.human_unit_name("自定义单元") == "自定义单元"
          and CS.human_unit_name("") == "",
          str([CS.human_unit_name(x) for x in ("root-integration", "beta-impl", "alpha_impl")]))

    print("\n[E] 集成：unit 详情与 session_messages 带 card")
    unit_detail = C.quad_unit_detail(st, "cards", "root")
    u_rows = {x["key"]: x for x in (unit_detail.get("sessions") or [])}
    check("[E] quad_unit_detail 的会话行带 card",
          (u_rows.get(K_T1) or {}).get("card", {}).get("status") == "done"
          and (u_rows.get(K_T2) or {}).get("card", {}).get("status_label") == "已开始",
          str(unit_detail.get("sessions"))[:400])
    msgs = C.session_messages(st, "cards", K_T1, seq=0)
    check("[E] session_messages 返回同一张 card（选中会话的 session_id 判状态）",
          msgs.get("ok") and msgs.get("source") == "transcript"
          and (msgs.get("card") or {}).get("status") == "done"
          and (msgs.get("card") or {}).get("title") == "实现 strutil.py",
          str(msgs)[:300])
    msgs2 = C.session_messages(st, "cards", K_T2, seq=0)
    check("[E] 没有转录的会话：消息读不到时如实失败，不伪造卡片完成态",
          msgs2.get("ok") is False,
          str(msgs2)[:200])
    direct = CS.session_card(st, "cards", K_T3, session_id="sid-t3")
    check("[E] session_card 可按指定 session_id 单取",
          isinstance(direct, dict) and direct["status"] == "failed",
          str(direct))

    print("\n[F] 正在进行（running 主题的「已开始」agent）")
    check("[F] 主题未在运行时不挂「正在进行」",
          CS.live_agents(st, "cards") == [],
          str(CS.live_agents(st, "cards")))
    st.set_phase("cards", "running")
    # 事件时间相对「此刻」生成：topic_detail 走真实时钟，固定 10:00 会在
    # 6 小时时效之外被当成残留，测试就会随运行时刻漂移。
    from datetime import timedelta
    _t0 = datetime.now().replace(microsecond=0)
    def _ts(sec: int) -> str:
        return (_t0 + timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")
    (unit_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in [
        {"ts": _ts(0), "event": "unit.budget.reserve",
         "role": "executor", "reservation_id": "r-exec"},
        {"ts": _ts(1), "event": "unit.task_prompt.delivered",
         "task_id": "t1", "role": "executor"},
        {"ts": _ts(2), "event": "unit.budget.reserve",
         "role": "llm", "reservation_id": "r-llm"},
        {"ts": _ts(2), "event": "unit.budget.settle",
         "role": "llm", "reservation_id": "r-llm"},
        {"ts": _ts(3), "event": "unit.budget.reserve",
         "role": "C1", "reservation_id": "r-c1"},
        {"ts": _ts(4), "event": "unit.task.completed",
         "task_id": "t2"},
    ]) + "\n", encoding="utf-8")
    _now = _t0.timestamp() + 60
    live = CS.live_agents(st, "cards", now=_now)
    _by_tid = {c.get("task_id"): c for c in live if c.get("task_id")}
    _gates = [c for c in live if c.get("role") == "C1"]
    check("[F] 已派发未完成的任务 + 未结算预留 → 已开始 卡片",
          len(live) == 2 and "t1" in _by_tid and len(_gates) == 1,
          str(live))
    check("[F] 任务卡沿用任务短名标题与耗时",
          _by_tid["t1"]["status_label"] == "已开始"
          and _by_tid["t1"]["title"] == "实现 strutil.py"
          and _by_tid["t1"]["elapsed"] == 59.0,
          str(_by_tid.get("t1")))
    check("[F] 检查者预留 → 检查卡；已结算的 llm 预留不出现",
          _gates[0]["title"] == "C1 计划检查"
          and all(c.get("role") != "llm" for c in live),
          str(_gates))
    check("[F] 被 executor 任务覆盖的预留不重复出卡（t1 只出现一次）",
          sum(1 for c in live if c.get("role") == "executor") == 1,
          str([c.get("role") for c in live]))
    with open(unit_dir / "events.jsonl", "a", encoding="utf-8") as fh:
        for e in [
            {"ts": (_t0 - timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S"),
             "event": "unit.budget.reserve",
             "role": "C2", "reservation_id": "r-stale"},
            {"ts": _ts(5), "event": "unit.budget.reserve",
             "role": "assembler", "reservation_id": "r-rec"},
            {"ts": _ts(6), "event": "unit.budget.reservation_reclaimed",
             "role": "assembler", "reservation_id": "r-rec"},
        ]:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    _live2 = CS.live_agents(st, "cards", now=_now)
    check("[F] 超过时限的残留预留与已回收预留都不冒充「正在运行」",
          len(_live2) == 2 and all(c.get("role") != "C2" for c in _live2)
          and all(c.get("role") != "assembler" for c in _live2),
          str(_live2))
    _detail = C.topic_detail(st, "cards")
    check("[F] topic_detail 带 live_agents",
          len(_detail.get("live_agents") or []) == 2
          and all(c["status_label"] == "已开始" for c in _detail["live_agents"]),
          str(_detail.get("live_agents"))[:300])
finally:
    for _k, _v in _OLD_ENV.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    shutil.rmtree(_BASE, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")