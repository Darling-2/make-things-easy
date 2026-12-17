#!/usr/bin/env python3
"""B3-C 预算账本单测 —— classify 三态边界 / snapshot 整树聚合 / tick 三态
+72h 隔离 / unit_runner.step 头挂点 / compensate_merge 真 git 幂等。
零真模型调用（无会话注入面即无会话）；fresh tempfile HOME + FakeClock。

钉住的行为（b3-taskbook §3 B3-C + 设计附录 §3.6 三态）：
  [A] classify 纯函数：0.8 软线精确边界（==ratio→soft）、硬超各键
      （calls/tokens/active_wall_h，>cap→suspended）、硬超压过 soft、
      未配（cap<=0）维度跳过、ratio 参数生效
  [B] snapshot 递归聚合：root+children 整树 usage jsonl 汇总、
      tokens=in+out、per_topic 明细、坏行计数留证据、环安全、
      active_h_estimated=True（诚实简化标注）、缺 created_at→0
  [C] tick 三态：ok 零写 / soft 落账+事件一次（sticky 不重复）/
      suspended paused CAS+suspend_ts 首戳+子树广播（子容器 topic
      paused+叶子 workstream control_state）/ 72h→quarantined
      （terminal_outcome=partial、degraded+=budget）/ resume 后重暂停
      suspend_ts 不拨回零 / 子容器 scope 只读根态 / ok 清 suspend_ts
  [D] 挂点（unit_runner.step 头）：soft 拦派发相位 STAY budget:soft、
      soft 不拦非闸相位（fall-through）、suspended 恒 STAY+容器已
      paused、ok 正常推进（received CAS）、经典相位零影响
  [E] compensate_merge 真 git fixture：revert 成功+账本 done、二次
      no-op（already）、未找到留痕不落账、冲突留现场+证据+二次不硬来、
      幂等键=sha256(merge_id)[:16]
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY"):
    os.environ[_k] = "0"

from _fixtures import FakeClock  # noqa: E402

from agent_stack import wiring  # noqa: E402
from agent_stack.contracts import TopicPhase, Workstream  # noqa: E402
from agent_stack.flow import budget as BUD  # noqa: E402
from agent_stack.flow import intake  # noqa: E402
from agent_stack.flow import unit_runner as UR  # noqa: E402
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))
    return bool(cond)


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        sys.exit(1)
    print("全部通过")
    return 0


# ── 预算注入值（tripped 闸值同款：calls 1500/tokens 5M/active_wall 48h）──
CAPS = {"topic_max_calls": 1500, "topic_max_tokens": 5000000,
        "topic_max_active_wall_h": 48, "budget_soft_ratio": 0.8,
        "budget_suspend_max_h": 72}


def inject_caps(extra: dict | None = None):
    BUD.UNIT_LIMITS = lambda: {**CAPS, **(extra or {})}


def reset_caps():
    BUD.UNIT_LIMITS = None


# ── 环境与注入面（test_unit_runner.home_ctx 同款瘦身版）────────
_ENV_KEYS = ("HOME", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE", "AGENT_STACK_TEST",
             "AGENT_STACK_WORKTREES")


@contextmanager
def home_ctx():
    """fresh tempfile HOME + TEST 闸 + FakeClock + 隔离 topics 根。"""
    home = Path(tempfile.mkdtemp(prefix="bud-home-"))
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["HOME"] = str(home)
    os.environ["AGENT_STACK_HOME"] = str(home)
    os.environ["AGENT_STACK_ROOT"] = str(home / "agent-stack")
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(home / "life")
    os.environ["AGENT_STACK_QUEUE"] = str(home / "q")
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(home / "life" / "handoffs")
    os.environ["AGENT_STACK_PROFILE"] = "test"
    os.environ["AGENT_STACK_TEST"] = "1"
    os.environ["AGENT_STACK_WORKTREES"] = str(home / "worktrees")
    (home / "topics").mkdir(parents=True, exist_ok=True)
    clock = FakeClock()
    wiring.install("test", home=home, clock_port=clock)
    try:
        yield home, clock, TopicStore(home / "topics")
    finally:
        reset_caps()
        wiring.install("prod")
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(home, ignore_errors=True)


def put_usage(store: TopicStore, topic: str, unit_id: str, *,
              calls: int = 0, tin: int = 0, tout: int = 0) -> None:
    """controller 身份往容器黑板 usage/<unit>.jsonl 记一行（任务书行形状）。"""
    Blackboard(store.dir(topic)).record_usage(unit_id, {
        "ts": "2026-01-01 00:00:00", "unit": unit_id, "role": "explorer",
        "model": "fake-model-x", "calls": calls, "tokens_in": tin,
        "tokens_out": tout})


def events(store: TopicStore, name: str) -> list[dict]:
    p = store.dir(name) / "events.jsonl"
    if not p.exists():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out


def named(events_rows: list[dict], ev: str) -> list[dict]:
    return [x for x in events_rows if x.get("event") == ev]


def mk_tree(store: TopicStore, root: str, child: str) -> None:
    """root+child 两级容器（children 链 + parent/depth 盖章，测试装置）。"""
    store.create(root, "预算测试根", tag_for("human", submitted_by="b3c"))
    store.create(child, "预算测试子", tag_for("autonomous",
                                             submitted_by=f"unit:{root}"))
    store.set_phase(child, TopicPhase.RECEIVED.value, parent=root, depth=1)
    store.set_phase(root, TopicPhase.RECEIVED.value, children=[child])


# ══ [A] classify 三态边界 ════════════════════════════════════
def sect_a():
    print("[A] classify 三态边界（纯函数）")
    b = {"topic_max_calls": 1500, "topic_max_tokens": 5000000,
         "topic_max_active_wall_h": 48}

    def snap(**kw):
        base = {"calls": 0, "tokens": 0, "active_h": 0.0}
        base.update(kw)
        return base

    check("A1 全零 → ok", BUD.classify(snap(), b) == "ok")
    check("A2 calls 软线下（1199<0.8×1500）→ ok",
          BUD.classify(snap(calls=1199), b) == "ok")
    check("A3 calls 恰达 0.8×1500=1200 → soft（≥ratio 边界）",
          BUD.classify(snap(calls=1200), b) == "soft")
    check("A4 calls 软线上硬超下（1499）→ soft",
          BUD.classify(snap(calls=1499), b) == "soft")
    check("A5 calls ==cap（1500）→ soft（不是硬超）",
          BUD.classify(snap(calls=1500), b) == "soft")
    check("A6 calls 硬超（1501>1500）→ suspended",
          BUD.classify(snap(calls=1501), b) == "suspended")
    check("A7 tokens 恰达 0.8×5M=4M → soft",
          BUD.classify(snap(tokens=4000000), b) == "soft")
    check("A8 tokens ==cap（5M）→ soft",
          BUD.classify(snap(tokens=5000000), b) == "soft")
    check("A9 tokens 硬超（5M+1）→ suspended",
          BUD.classify(snap(tokens=5000001), b) == "suspended")
    check("A10 active_h 精确软线（FP 纯净值：40/50=0.8 恰达）→ soft",
          BUD.classify(snap(active_h=40.0),
                       {"topic_max_calls": 0, "topic_max_tokens": 0,
                        "topic_max_active_wall_h": 50.0}) == "soft")
    check("A10b 48h 闸值近软线：38.4h（FP 上 0.7999…<0.8）→ ok、"
          "38.5h → soft（浮点边界诚实口径）",
          BUD.classify(snap(active_h=38.4), b) == "ok"
          and BUD.classify(snap(active_h=38.5), b) == "soft")
    check("A11 active_h ==cap（48.0）→ soft",
          BUD.classify(snap(active_h=48.0), b) == "soft")
    check("A12 active_h 硬超（48.01）→ suspended",
          BUD.classify(snap(active_h=48.01), b) == "suspended")
    check("A13 软+硬并发 → suspended（硬超压过 soft）",
          BUD.classify(snap(calls=1200, tokens=5000001), b) == "suspended")
    check("A14 未配维度（cap=0）跳过：大用量也 ok",
          BUD.classify(snap(calls=999999, tokens=999999999, active_h=9999.0),
                       {"topic_max_calls": 0, "topic_max_tokens": 0,
                        "topic_max_active_wall_h": 0.0}) == "ok")
    check("A15 ratio 参数生效（ratio=0.5：750=0.5×1500 → soft）",
          BUD.classify(snap(calls=750), b, ratio=0.5) == "soft")
    check("A16 缺键 snap 容错（{} → ok）", BUD.classify({}, b) == "ok")


# ══ [B] snapshot 整树聚合 ════════════════════════════════════
def sect_b():
    print("[B] snapshot 递归聚合（root+child+usage 行）")
    home = Path(tempfile.mkdtemp(prefix="bud-snap-"))
    try:
        store = TopicStore(home / "topics")
        mk_tree(store, "snap-root", "snap-child")
        put_usage(store, "snap-root", "u-root", calls=3, tin=100, tout=50)
        put_usage(store, "snap-root", "u-leaf", calls=2, tin=30, tout=20)
        put_usage(store, "snap-child", "u-child", calls=1, tin=10, tout=10)
        s = BUD.snapshot(store, "snap-root")
        check("B1 units=树内 topic 数（root+child=2）", s["units"] == 2,
              str(s["units"]))
        check("B2 calls 树总计=6", s["calls"] == 6, str(s["calls"]))
        check("B3 tokens_in 树总计=140", s["tokens_in"] == 140,
              str(s["tokens_in"]))
        check("B4 tokens_out 树总计=80", s["tokens_out"] == 80,
              str(s["tokens_out"]))
        check("B5 tokens=in+out=220", s["tokens"] == 220, str(s["tokens"]))
        check("B6 per_topic 逐 topic 明细齐全且 tokens=in+out",
              s["per_topic"]["snap-root"] == {"calls": 5, "tokens_in": 130,
                                              "tokens_out": 70, "tokens": 200,
                                              "bad_rows": 0}
              and s["per_topic"]["snap-child"]["tokens"] == 20,
              str(s["per_topic"]))
        # B7（B5b 翻新）：真口径可读 → estimated=False（0 小时也是真读数）；
        # DB 缺失/读不动 → estimated=True（elapsed 近似回退）。
        from unittest.mock import patch as _patch
        with _patch.object(BUD, "_hermes_dbs",
                           lambda root=None: [Path("/nonexistent/state.db")]):
            s_nodb = BUD.snapshot(store, "snap-root")
        check("B7a hermes DB 缺失 → estimated=True（elapsed 近似回退）",
              s_nodb["active_h_estimated"] is True,
              str(s_nodb["active_h_estimated"]))
        expect_est = not any(x.is_file() for x in BUD._hermes_dbs())
        check("B7b estimated 随 DB 可读性翻转（库全集可读→False 真口径）",
              s["active_h_estimated"] is expect_est,
              f"estimated={s['active_h_estimated']} "
              f"dbs={[x.is_file() for x in BUD._hermes_dbs()]}")
        check("B8 active_h>=0 数值", isinstance(s["active_h"], float)
              and s["active_h"] >= 0.0, str(s["active_h"]))
        # 坏行容错：垃圾行计数不炸聚合
        udir = store.dir("snap-root") / "blackboard" / "usage"
        with open(udir / "u-root.jsonl", "a", encoding="utf-8") as f:
            f.write("not-json\n")
        s2 = BUD.snapshot(store, "snap-root")
        check("B9 坏行留证据（bad_rows=1）不炸聚合",
              s2["per_topic"]["snap-root"]["bad_rows"] == 1
              and s2["calls"] == 6, str(s2["per_topic"]))
        # 环安全：child.children 指回 root 不死循环
        store.set_phase("snap-child", TopicPhase.RECEIVED.value,
                        children=["snap-root"])
        s3 = BUD.snapshot(store, "snap-root")
        check("B10 children 环安全（units 仍 2）", s3["units"] == 2,
              str(s3["units"]))
        try:
            BUD.snapshot(store, "no-such-root")
            check("B11 缺根 topic raise KeyError", False)
        except KeyError:
            check("B11 缺根 topic raise KeyError", True)
        # 缺 created_at → active_h=0.0
        d = json.loads((store.dir("snap-root") / "meta.json").read_text())
        d["created_at"] = ""
        (store.dir("snap-root") / "meta.json").write_text(
            json.dumps(d, ensure_ascii=False), encoding="utf-8")
        s4 = BUD.snapshot(store, "snap-root")
        check("B12 缺 created_at → active_h=0.0（不抛）",
              s4["active_h"] == 0.0, str(s4["active_h"]))
    finally:
        shutil.rmtree(home, ignore_errors=True)


# ══ [C] tick 三态 + 72h + 恢复 ═══════════════════════════════
def sect_c():
    print("[C] tick 三态（ok/soft/suspended/72h→quarantined/恢复）")

    # ── C1 ok：零写零影响 ──
    with home_ctx() as _home:
        home, clock, store = _home
        inject_caps()
        mk_tree(store, "c1-root", "c1-child")
        ctx = UR.default_context("c1-root")
        r = BUD.tick(ctx)
        t = store.load("c1-root")
        check("C1 ok 返回 state=ok", r.get("state") == "ok", str(r))
        check("C2 ok 零写（budget_state 恒 ok、无 suspend_ts、无事件）",
              t.budget_state == "ok" and float(t.suspend_ts or 0) == 0.0
              and not events(store, "c1-root"), str(r))

    # ── C2/C3 soft：落账+事件一次（sticky 不重复）──
    with home_ctx() as _home:
        home, clock, store = _home
        inject_caps()
        mk_tree(store, "c2-root", "c2-child")
        put_usage(store, "c2-root", "u1", calls=1300)   # ≥0.8×1500，<硬超
        r1 = BUD.tick(UR.default_context("c2-root"))
        t = store.load("c2-root")
        check("C3 soft：state=soft + budget_state=soft 落账",
              r1.get("state") == "soft" and t.budget_state == "soft", str(r1))
        check("C4 soft 事件 budget.soft 一次",
              len(named(events(store, "c2-root"), "budget.soft")) == 1,
              str(named(events(store, "c2-root"), "budget.soft")))
        r2 = BUD.tick(UR.default_context("c2-root"))
        check("C5 soft sticky：二次 tick 无重复事件",
              r2.get("state") == "soft"
              and len(named(events(store, "c2-root"), "budget.soft")) == 1,
              str(r2))

    # ── C3-C6 suspended：paused CAS+首戳+子树广播+72h→quarantined ──
    with home_ctx() as _home:
        home, clock, store = _home
        inject_caps()
        mk_tree(store, "c3-root", "c3-child")
        # 叶子 workstream 行（control_state 默认 active）
        ws = Workstream(id="c3-leaf", part="叶子", goal="g")
        store.save_workstreams("c3-root", [ws])
        put_usage(store, "c3-root", "u1", calls=1600)   # 硬超
        r = BUD.tick(UR.default_context("c3-root"))
        t = store.load("c3-root")
        st = float(t.suspend_ts or 0.0)
        check("C6 suspended：state=suspended + 容器 CAS→paused",
              r.get("state") == "suspended"
              and t.phase == TopicPhase.PAUSED.value, str(r))
        check("C7 suspend_ts 首戳（>0）+ budget_state=suspended",
              st > 0.0 and t.budget_state == "suspended", str(st))
        check("C8 paused_by=flow:budget（PausedBy.BUDGET 词表）+"
              "paused_at_phase 记回程",
              t.paused_by == "flow:budget"
              and t.paused_at_phase == TopicPhase.RECEIVED.value,
              f"{t.paused_by}/{t.paused_at_phase}")
        check("C9 事件 budget.suspended 一次",
              len(named(events(store, "c3-root"), "budget.suspended")) == 1,
              str(named(events(store, "c3-root"), "budget.suspended")))
        ct = store.load("c3-child")
        wsr = store.load_workstreams("c3-root")[0]
        check("C10 子树广播：子容器 topic paused + 叶子 control_state=paused",
              ct.phase == TopicPhase.PAUSED.value
              and wsr.control_state == "paused",
              f"{ct.phase}/{wsr.control_state}")
        # 重复 tick：幂等（不重戳 suspend_ts、不重复事件）
        r2 = BUD.tick(UR.default_context("c3-root"))
        t2 = store.load("c3-root")
        check("C11 幂等：重复 tick suspend_ts 不拨回零、无重复事件",
              float(t2.suspend_ts or 0.0) == st
              and len(named(events(store, "c3-root"),
                            "budget.suspended")) == 1, str(r2))
        # 72h 计时：超 budget_suspend_max_h → quarantined（诚实 partial）
        clock.advance(72 * 3600 + 60)
        r3 = BUD.tick(UR.default_context("c3-root"))
        t3 = store.load("c3-root")
        check("C12 72h 未恢复 → quarantined",
              r3.get("state") == "quarantined"
              and t3.phase == TopicPhase.QUARANTINED.value, str(r3))
        check("C13 quarantine 诚实 partial：terminal_outcome=partial、"
              "degraded+=budget",
              t3.terminal_outcome == "partial"
              and "budget" in list(t3.degraded or []),
              f"{t3.terminal_outcome}/{t3.degraded}")
        check("C14 事件 budget.quarantined",
              len(named(events(store, "c3-root"),
                        "budget.quarantined")) == 1, str(r3))

    # ── C5 恢复路径重算：resume_paused 接回 → tick 重判（sticky 不重戳）──
    with home_ctx() as _home:
        _, clock, store = _home
        inject_caps()
        mk_tree(store, "c5-root", "c5-child")
        put_usage(store, "c5-root", "u1", calls=1600)
        BUD.tick(UR.default_context("c5-root"))
        t_first = store.load("c5-root")
        first_ts = float(t_first.suspend_ts or 0.0)
        check("C15 前置：c5-root 已 suspended/paused",
              first_ts > 0 and t_first.phase == TopicPhase.PAUSED.value)
        resumed = intake.resume_paused(store)   # cooldown_s=0 立即接回
        t_back = store.load("c5-root")
        # resume_paused 恢复后会把 paused_at_phase 清空（intake 设计），
        # 接回相位以前置捕获的 t_first.paused_at_phase 为准。
        check("C16 resume_paused 通用路径接回（回到挂起前相位 received）",
              "c5-root" in resumed
              and t_back.phase == t_first.paused_at_phase
              and t_back.paused_at_phase == "",
              f"{resumed}/{t_back.phase}/{t_back.paused_at_phase}")
        r5 = BUD.tick(UR.default_context("c5-root"))
        t5 = store.load("c5-root")
        check("C17 恢复后重判仍超 → 重暂停，suspend_ts sticky 不重戳",
              r5.get("state") == "suspended"
              and t5.phase == TopicPhase.PAUSED.value
              and float(t5.suspend_ts or 0.0) == first_ts, str(r5))
        check("C18 重暂停无重复 budget.suspended 事件",
              len(named(events(store, "c5-root"),
                        "budget.suspended")) == 1,
              str(named(events(store, "c5-root"), "budget.suspended")))

    # ── C6 子容器 scope：只读根态 ──
    with home_ctx() as _home:
        home, clock, store = _home
        inject_caps()
        mk_tree(store, "c6-root", "c6-child")
        put_usage(store, "c6-root", "u1", calls=1600)
        BUD.tick(UR.default_context("c6-root"))   # 根先 suspended
        child_ctx = UR.UnitContext(store=store,
                                   bb=Blackboard(store.dir("c6-child")),
                                   root="c6-root", unit="c6-child",
                                   depth=1, llm=None)
        r = BUD.tick(child_ctx)
        ct = store.load("c6-child")
        check("C19 子容器 tick 只读根态（observed=True）",
              r.get("state") == "suspended" and r.get("observed") is True,
              str(r))
        check("C20 子容器不动手（自身无事件、budget_state 默认 ok）",
              ct.budget_state == "ok"
              and not events(store, "c6-child"), str(r))

    # ── C7 ok 清 suspend_ts（恢复重算清账口）──
    with home_ctx() as _home:
        home, clock, store = _home
        inject_caps()
        mk_tree(store, "c7-root", "c7-child")
        store.set_phase("c7-root", TopicPhase.RECEIVED.value,
                        budget_state="suspended", suspend_ts=12345.0)
        r = BUD.tick(UR.default_context("c7-root"))
        t = store.load("c7-root")
        check("C21 classify=ok 清账：suspend_ts 归零 + budget_state=ok",
              r.get("state") == "ok" and r.get("cleared") is True
              and float(t.suspend_ts or 0.0) == 0.0
              and t.budget_state == "ok", str(r))


# ══ [D] unit_runner.step 头挂点 ══════════════════════════════
def sect_d():
    print("[D] 挂点：soft 拦派发相位 / suspended 恒拦 / ok 推进")

    # D1 soft 拦派发相位
    with home_ctx() as _home:
        _, clock, store = _home
        inject_caps()
        mk_tree(store, "d1-root", "d1-child")
        put_usage(store, "d1-root", "u1", calls=1300)   # soft
        store.set_phase("d1-root", TopicPhase.RESEARCH_DISPATCHING.value)
        act, why = UR.step("d1-root")
        t = store.load("d1-root")
        check("D1 soft+research_dispatching → STAY budget:soft（handler 未跑）",
              act == "stay" and why == "budget:soft"
              and t.phase == TopicPhase.RESEARCH_DISPATCHING.value,
              f"{act}/{why}/{t.phase}")

    # D2 soft 不拦非闸相位（fall-through，终态相位不受限）
    with home_ctx() as _home:
        _, clock, store = _home
        inject_caps()
        mk_tree(store, "d2-root", "d2-child")
        put_usage(store, "d2-root", "u1", calls=1300)
        store.set_phase("d2-root", TopicPhase.CLOSED.value)
        act, why = UR.step("d2-root")
        check("D2 soft+终态相位（closed）不拦 → fall-through 到 handler",
              not why.startswith("budget:")
              and act == UR.FlowAction.DONE.value, f"{act}/{why}")

    # D3 suspended：恒 STAY + 容器已被 tick 落 paused
    with home_ctx() as _home:
        _, clock, store = _home
        inject_caps()
        mk_tree(store, "d3-root", "d3-child")
        store.save_workstreams("d3-root", [Workstream(id="d3-leaf")])
        put_usage(store, "d3-root", "u1", calls=1600)   # 硬超
        store.set_phase("d3-root", TopicPhase.RESEARCH_DISPATCHING.value)
        act, why = UR.step("d3-root")
        t = store.load("d3-root")
        check("D3 suspended → STAY budget:suspended + 容器 paused",
              act == "stay" and why == "budget:suspended"
              and t.phase == TopicPhase.PAUSED.value, f"{act}/{why}")
        check("D4 广播：叶子 workstream control_state=paused",
              store.load_workstreams("d3-root")[0].control_state == "paused")

    # D5/D6 ok：正常推进 + 经典相位零影响
    with home_ctx() as _home:
        _, clock, store = _home
        inject_caps()
        mk_tree(store, "d5-root", "d5-child")   # 零 usage
        act, why = UR.step("d5-root")
        t = store.load("d5-root")
        check("D5 ok：received 正常 CAS 推进（挂点放行）",
              act == "advance"
              and t.phase == TopicPhase.SKELETON_PLANNING.value,
              f"{act}/{why}/{t.phase}")
        store.create("d5-classic", "经典流 topic",
                     tag_for("human", submitted_by="b3c"))
        store.set_phase("d5-classic", "tagged")
        act2, why2 = UR.step("d5-classic")
        check("D6 经典相位零影响（hook 放行，无 handler 不推进 DONE）",
              act2 == "done" and "tagged" in why2, f"{act2}/{why2}")


# ══ [E] compensate_merge 真 git fixture ══════════════════════
def _g(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def _git_repo(base: Path, name: str) -> Path:
    repo = base / name
    repo.mkdir(parents=True)
    assert _g(repo, "init", "-q", ".").returncode == 0
    _g(repo, "config", "user.email", "b3c@test")
    _g(repo, "config", "user.name", "b3c")
    return repo


def _commit(repo: Path, msg: str, content: str) -> None:
    (repo / "f.txt").write_text(content, encoding="utf-8")
    _g(repo, "add", "-A")
    assert _g(repo, "commit", "-qm", msg).returncode == 0, msg


def sect_e():
    print("[E] compensate_merge 真 git 幂等（revert/no-op/conflict）")
    base = Path(tempfile.mkdtemp(prefix="bud-git-"))
    try:
        # ── e1/e2/e3：成功 revert + 幂等 + 未找到 ──
        repo = _git_repo(base, "r1")
        _commit(repo, "base", "one\ntwo\nthree\n")
        mid = "urx-main@rev7"
        _commit(repo, f"merge: {mid} apply u1 report",
                "one\ntwo-MERGED\nthree\n")
        r = BUD.compensate_merge(repo, mid)
        check("E1 revert 成功 compensated=True",
              r.get("compensated") is True and r.get("compensation_id"),
              str(r))
        check("E2 内容还原到 base", (repo / "f.txt").read_text()
              == "one\ntwo\nthree\n", (repo / "f.txt").read_text()[:60])
        check("E3 revert commit 在历史（Revert 留痕）",
              "Revert" in _g(repo, "log", "--format=%s").stdout,
              _g(repo, "log", "--oneline").stdout[:120])
        cid = hashlib.sha256(mid.encode("utf-8")).hexdigest()[:16]
        ledger = json.loads((repo / ".git" / "compensations.json")
                            .read_text(encoding="utf-8"))
        check("E4 幂等键=sha256(merge_id)[:16] 落账 status=done",
              ledger["compensations"][0]["compensation_id"] == cid
              and ledger["compensations"][0]["status"] == "done",
              str(ledger))
        n_head = _g(repo, "rev-list", "--count", "HEAD").stdout.strip()
        r2 = BUD.compensate_merge(repo, mid)
        n_head2 = _g(repo, "rev-list", "--count", "HEAD").stdout.strip()
        check("E5 二次调用 no-op（already，不重复 revert）",
              r2.get("compensated") is False and r2.get("already") is True
              and n_head2 == n_head, f"{r2}/{n_head}->{n_head2}")
        r3 = BUD.compensate_merge(repo, "no-such@rev99")
        check("E6 未找到留痕 commit → found=False 不落账",
              r3.get("compensated") is False and r3.get("found") is False
              and len(json.loads((repo / ".git" / "compensations.json")
                                 .read_text())["compensations"]) == 1,
              str(r3))

        # ── e4：冲突留现场+证据，二次不硬来 ──
        repo2 = _git_repo(base, "r2")
        _commit(repo2, "base", "alpha\nbeta\ngamma\n")
        mid2 = "mx@rev2"
        _commit(repo2, f"merge: {mid2} apply u2",
                "alpha\nBETA-MERGE\ngamma\n")
        _commit(repo2, "other change overlaps line2",
                "alpha\nBETA-OTHER\ngamma\n")
        rc = BUD.compensate_merge(repo2, mid2)
        check("E7 revert 冲突：compensated=False + conflict=True + files",
              rc.get("compensated") is False and rc.get("conflict") is True
              and bool(rc.get("files")), str(rc))
        porc = _g(repo2, "status", "--porcelain").stdout
        check("E8 冲突现场留在 staging（UU 未解决，不硬来）",
              any(ln.startswith("UU") for ln in porc.splitlines()),
              porc[:120])
        led2 = json.loads((repo2 / ".git" / "compensations.json")
                          .read_text(encoding="utf-8"))
        check("E9 冲突证据落账 status=conflict",
              led2["compensations"][0]["status"] == "conflict", str(led2))
        n_head3 = _g(repo2, "rev-list", "--count", "HEAD").stdout.strip()
        rc2 = BUD.compensate_merge(repo2, mid2)
        n_head4 = _g(repo2, "rev-list", "--count", "HEAD").stdout.strip()
        check("E10 冲突已在账 → 二次 no-op（不二次硬来）",
              rc2.get("compensated") is False and rc2.get("conflict") is True
              and rc2.get("already") is True and n_head4 == n_head3,
              f"{rc2}/{n_head3}->{n_head4}")
        _g(repo2, "revert", "--abort")   # 测试收尾清理（证据已在账本）
        # ── e5：不同 merge_id → 不同幂等键互不挡 ──
        mid3 = "mx@rev3"
        _commit(repo2, f"merge: {mid3} apply u3",
                "alpha\nBETA-OTHER\ngamma-D3\n")
        rc3 = BUD.compensate_merge(repo2, mid3)
        check("E11 不同 merge_id 独立幂等键（新键正常补偿）",
              rc3.get("compensated") is True, str(rc3))
    finally:
        shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    sect_d()
    sect_e()
    return summary()


if __name__ == "__main__":
    raise SystemExit(main())
