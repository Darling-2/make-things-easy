#!/usr/bin/env python3
"""intake 入口路由独立回归（旧系统退役版，2026-11-19）——stub/替身驱动，零真模型。

钉住的行为（退役语义，Git 历史可查）：
  [A] 闸关（cutover 缺省/false）→ 复杂目标 **ValueError 拒绝**（退役语义：
      不再回落经典/epic），全库零 topic 创建
  [B] 闸开+预算齐（临时面板）：submit → Quad root created、phase=received、
      source="quad_unit"、engine_version=quad_step_v1、B0b 首戳齐；幂等续提不回炉
  [C] 闸开但预算缺 → ValueError 拒提交（违规逐条报）
  [D] 名字撞非容器旧账 → ValueError 拒（不劫持旧账）
  [E] force（skip_complexity_gate=True）→ 同样走容器（路由无条件）
  [F] runner 钩子：容器被 run_once 路由给 unit_runner.step（替身计数）；
      容器抛异常 → paused_by="unit:error" 不炸循环

判别字段注注：单元 topic 的识别用 **unit_id**（默认 ""，仅单元链盖章），
不能用 unit_kind——dataclass 默认值就是 "container"。

fresh tempfile HOME + 面板沙箱（test-unit-gate 同款）；注入面对齐
test_unit_runner。全程零真模型调用、零会话。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY",
           "AGENT_STACK_COMPLEXITY_GATE"):
    os.environ[_k] = "0"

from _fixtures import FakeClock, offline_model_config  # noqa: E402

offline_model_config()

from agent_stack import wiring  # noqa: E402
from agent_stack.contracts import TopicPhase  # noqa: E402
from agent_stack.contracts import FlowAction  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402

_ENV_KEYS = ("HOME", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE", "AGENT_STACK_WORKTREES")

_ok, _bad = 0, []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
        return True
    _bad.append(name)
    print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))
    return False


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
    else:
        print("全部通过")
    return 1 if _bad else 0


@contextmanager
def home_ctx():
    """fresh tempfile HOME + TEST 闸 + FakeClock（test_unit_runner 同款）。"""
    home = Path(tempfile.mkdtemp(prefix="cut-home-"))
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["HOME"] = str(home)
    os.environ["AGENT_STACK_HOME"] = str(home)
    os.environ["AGENT_STACK_ROOT"] = str(home / "agent-stack")
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(home / "life")
    q = home / ".hermes" / "autonomous" / "message_queue"
    os.environ["AGENT_STACK_QUEUE"] = str(q)
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(home / "life" / "handoffs")
    os.environ["AGENT_STACK_PROFILE"] = "test"
    os.environ["AGENT_STACK_TEST"] = "1"
    os.environ["AGENT_STACK_WORKTREES"] = str(home / "worktrees")
    for d in (home / "topics", q, home / "life" / "handoffs"):
        d.mkdir(parents=True, exist_ok=True)
    wiring.install("test", home=home, clock_port=FakeClock())
    try:
        yield home
    finally:
        from agent_stack.agents import session as SESS
        SESS.set_runner(None)
        SESS.set_llm(None)
        wiring.install("prod")
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(home, ignore_errors=True)


_ORIG_LIMITS_FILE: list = []


def sandbox_config(obj: dict) -> None:
    import agent_stack.limits as L
    if not _ORIG_LIMITS_FILE:
        _ORIG_LIMITS_FILE.append(L.LIMITS_FILE)
    p = Path(tempfile.mkdtemp(prefix="cut-cfg-")) / "config" / "limits.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    L.LIMITS_FILE = p
    L._MERGED.clear()


def restore_config() -> None:
    import agent_stack.limits as L
    if _ORIG_LIMITS_FILE:
        L.LIMITS_FILE = _ORIG_LIMITS_FILE[0]
        L._MERGED.clear()


CFG_DEFAULT: dict = {}
CFG_ON: dict = {"unit": {"intake_cutover": True, "max_depth": 1,
                         "topic_max_calls": 100, "topic_max_tokens": 100000,
                         "topic_max_active_wall_h": 2.0,
                         "max_total_units": 10}}
CFG_BAD: dict = {"unit": {"intake_cutover": True, "turnaround": True,
                          "max_total_units": 0}}

COMPLEX_GOAL = ("把整个多智能体系统升级成可审计的交付平台：先调研现有架构与"
                "同类方案，对比开源实现与论文，评估可行性，再设计端到端集成"
                "与迁移路径。要求覆盖执行、审查、交付与知识沉淀。" * 3)


def unit_ids(store: TopicStore) -> list[str]:
    return [t.name for t in store.list() if str(t.unit_id or "").strip()]


def events_of(store: TopicStore, name: str) -> list[str]:
    p = store.dir(name) / "events.jsonl"
    if not p.is_file():
        return []
    return [str(json.loads(ln).get("event") or "")
            for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ── [A] 闸关 → 退役拒绝 ─────────────────────────────────────────
def sect_a():
    print("\n[A] 闸关（退役语义）→ ValueError 拒绝，零创建")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_DEFAULT))
        from agent_stack.flow import intake as IN
        err = None
        try:
            IN.submit(COMPLEX_GOAL, origin="human")
        except ValueError as e:
            err = str(e)
        check("闸关 → ValueError（fail-closed，不回落旧管道）",
              err is not None and "退役" in err, str(err)[:120])
        from agent_stack.store.topic import TopicStore
        store = TopicStore()
        check("全库零 topic 创建", not store.list(), str(store.list()))
        restore_config()


# ── [B] 闸开+预算齐 → 容器 ──────────────────────────────────────
def sect_b():
    print("\n[B] 闸开+预算齐 → 容器创建（幂等续提）")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore
        store = TopicStore()
        ir = IN.submit(COMPLEX_GOAL, origin="human",
                       delivery={"req-1": "机器判据：report.md 非空"})
        t = store.load(ir.topic.name)
        check("Quad 容器 created 且 phase=received",
              ir.created and t.phase == TopicPhase.RECEIVED.value,
              f"{ir.created}|{t.phase}")
        check("source=quad_unit 且引擎戳正确",
              ir.source == "quad_unit" and t.engine_version == "quad_step_v1",
              f"{ir.source}|{t.engine_version}")
        check("B0b 首戳齐（unit_id/root/depth/budget）",
              str(t.unit_id or "") and str(t.root_topic_id or "") == str(t.unit_id)
              and t.depth == 0 and bool(t.budget), str(t.budget)[:80])
        check("delivery cutover 指向 Quad",
              (t.delivery or {}).get("intake_cutover") == "quad_unit",
              str(t.delivery)[:120])
        name1 = ir.topic.name
        ir2 = IN.submit(COMPLEX_GOAL, origin="human")
        check("幂等续提不回炉", ir2.topic.name == name1 and not ir2.created,
              f"{ir2.topic.name}|{ir2.created}")
        restore_config()


# ── [C] 闸开+预算缺 → 拒 ────────────────────────────────────────
def sect_b2():
    print("\n[B2] legacy 选择不得给新任务开启旧工作流")
    with home_ctx():
        cfg = copy.deepcopy(CFG_ON)
        cfg["unit"]["engine"] = "legacy"
        sandbox_config(cfg)
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore
        store = TopicStore()
        err = None
        try:
            IN.submit("旧引擎兼容目标", origin="human", name="legacy-new-topic",
                      store=store)
        except ValueError as exc:
            err = str(exc)
        check("legacy 配置被拒绝并提示 Quad-Step",
              err is not None and "新任务只允许 Quad-Step" in err, str(err))
        check("拒绝前没有创建 Topic", not store.exists("legacy-new-topic"))
        restore_config()


def sect_c():
    print("\n[C] 闸开+预算缺 → ValueError（违规逐条报）")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_BAD))
        from agent_stack.flow import intake as IN
        err = None
        try:
            IN.submit(COMPLEX_GOAL, origin="human")
        except ValueError as e:
            err = str(e)
        check("预算缺 → ValueError", err is not None and "违规" in err,
              str(err)[:120])
        restore_config()


# ── [D] 撞非容器旧账 → 拒 ───────────────────────────────────────
def sect_d():
    print("\n[D] 名字撞非容器旧账 → ValueError")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        store.create("旧账名", "旧目标", tag_for("human", submitted_by="t"))
        err = None
        try:
            IN.submit(COMPLEX_GOAL, origin="human", name="旧账名")
        except ValueError as e:
            err = str(e)
        check("撞旧账 → ValueError（不劫持）",
              err is not None and "旧账" in err, str(err)[:120])
        restore_config()


# ── [E] force 也走容器 ──────────────────────────────────────────
def sect_e():
    print("\n[E] force（skip_complexity_gate）→ 同样走容器（路由无条件）")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore
        ir = IN.submit("修一个错字", origin="human",
                       skip_complexity_gate=True)
        store = TopicStore()
        t = store.load(ir.topic.name)
        check("force 简单目标 → Quad 容器（唯一路径）",
              str(t.unit_id or "") and ir.source == "quad_unit",
              f"{ir.source}|{t.unit_id}")
        restore_config()


# ── [F] runner 钩子路由（Quad 唯一引擎）─────────────────────────
def sect_f():
    print("\n[F] runner 钩子：Quad 路由；legacy 明确不推进")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.store.topic import TopicStore, tag_for
        from agent_stack.flow import runner as RN
        from agent_stack.flow import engine_router as ENGINE
        store = TopicStore()
        name = "cut-hook"
        store.create(name, "交付报告", tag_for("human", submitted_by="t"))
        store.set_phase(name, TopicPhase.RECEIVED.value,
                        engine_version="quad_step_v1", unit_id="root-1")
        calls: list = []
        ctx = RN.Context(store=store, log=lambda m: None,
                         limits={**RN.DEFAULTS})
        with patch.object(ENGINE, "step",
                          side_effect=lambda n, store=None:
                          calls.append(n) or (FlowAction.ADVANCE.value, "替身")):
            RN._route_container_phases(store, ctx)
        check("Quad 容器被路由给 engine_router.step", name in calls, str(calls))
        legacy = "cut-legacy"
        store.create(legacy, "旧任务", tag_for("human", submitted_by="t"))
        store.set_phase(legacy, TopicPhase.RECEIVED.value, unit_id="old-1")
        calls.clear()
        with patch.object(ENGINE, "step",
                          side_effect=lambda n, store=None:
                          calls.append(n) or (FlowAction.ADVANCE.value, "替身")):
            RN._route_container_phases(store, ctx)
        check("legacy topic 不被推进（引擎已删）", legacy not in calls,
              str(calls))
        try:
            ENGINE.step(legacy, store=store)
            check("legacy step 明确报错", False, "未抛错")
        except ENGINE.LegacyEngineRetiredError:
            check("legacy step 明确报错", True)
        restore_config()


# ── [G] 撞名保护：不同长目标不得互相覆盖 ─────────────────────────
def sect_g():
    print("\n[G] 撞名保护：24 字 slug 碰撞另开 topic；显式名撞不同目标拒绝")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore
        store = TopicStore()
        lp = "共同前缀" * 10
        g1 = lp + "甲方案交付物清单"
        g2 = lp + "乙方案交付物清单"
        r1 = IN.submit(g1, origin="human", store=store)
        r2 = IN.submit(g2, origin="human", store=store)
        check("不同长目标撞 24 字 slug → 稳定后缀另开 new topic",
              r1.created and r2.created and r2.topic.name != r1.topic.name
              and r2.topic.name.startswith(r1.topic.name + "-"),
              f"{r1.topic.name}|{r2.topic.name}")
        check("原 topic 的 goal 未被覆盖",
              store.load(r1.topic.name).goal == g1,
              store.load(r1.topic.name).goal[:40])
        r3 = IN.submit(g1, origin="human", store=store)
        check("同一长目标重提幂等回原 topic",
              not r3.created and r3.topic.name == r1.topic.name,
              f"{r3.created}|{r3.topic.name}")
        IN.submit("显式名目标甲", origin="human", name="cut-fixed", store=store)
        err = None
        try:
            IN.submit("显式名目标乙", origin="human", name="cut-fixed",
                      store=store)
        except ValueError as exc:
            err = str(exc)
        check("显式 name 撞不同目标 → ValueError（不劫持）",
              err is not None and "占用" in err, str(err)[:120])
        check("撞名被拒后原 goal 保持不变",
              store.load("cut-fixed").goal == "显式名目标甲",
              store.load("cut-fixed").goal)
        restore_config()


# ── [H] 抢占 + 幂等续提不改写已受理的账 ─────────────────────────
def sect_h():
    print("\n[H] P0 抢占在跑的低优先级 topic；续提不改写运行中/终态的账")
    with home_ctx():
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.contracts import TopicPhase
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        low = "auto-running-low"
        store.create(low, "自主在跑的低优先级目标",
                     tag_for("autonomous", submitted_by="auto"))
        store.set_phase(low, TopicPhase.RUNNING.value, unit_id="u-low",
                        engine_version="quad_step_v1", root_topic_id="u-low")
        ir = IN.submit("人来了：先做这个", origin="human", store=store)
        check("新建提交触发 pause_lower（preempted 含低优先级 topic）",
              ir.preempted == [low], str(ir.preempted))
        lowt = store.load(low)
        check("低优先级 topic 被标暂停（paused_by=抢占者名，paused_at_phase=原相位）",
              lowt.phase == TopicPhase.PAUSED.value
              and lowt.paused_by == ir.topic.name
              and lowt.paused_at_phase == TopicPhase.RUNNING.value,
              f"{lowt.phase}/{lowt.paused_by}/{lowt.paused_at_phase}")
        resumed = IN.resume_paused(store, cooldown_s=900)
        check("抢占者仍在场时低优先级不被恢复", low not in resumed, str(resumed))
        store.set_phase(ir.topic.name, TopicPhase.CLOSED.value,
                        terminal_outcome="succeeded")
        resumed = IN.resume_paused(store, cooldown_s=900)
        low_after = store.load(low)
        check("抢占者离场后低优先级恢复回暂停前相位",
              low in resumed and low_after.phase == TopicPhase.RUNNING.value
              and low_after.paused_by == "",
              f"{resumed}|{low_after.phase}|{low_after.paused_by}")

        # 续提运行中的 topic：不重写 goal/tag/交付契约/相位，也不再抢占
        goal = "运行中目标不可被续提改写"
        r0 = IN.submit(goal, origin="human", submitted_by="alice",
                       delivery={"req-1": "原验收账"}, store=store)
        tname = r0.topic.name
        store.set_phase(tname, TopicPhase.RUNNING.value)
        before = store.load(tname)
        r1 = IN.submit(goal, origin="autonomous", submitted_by="bot",
                       delivery={"req-2": "偷换的验收账"}, store=store)
        after = store.load(tname)
        check("续提已开跑 topic：goal/tag/delivery/相位原样",
              r1.created is False and after.goal == before.goal
              and after.tag == before.tag and after.delivery == before.delivery
              and after.phase == before.phase,
              f"{after.tag}|{after.delivery}|{after.phase}")
        check("续提已开跑 topic 不再触发抢占", r1.preempted == [],
              str(r1.preempted))

        # 续提已关闭的 topic：不重开、不改写交付契约与来源标签
        store.set_phase(tname, TopicPhase.CLOSED.value,
                        terminal_outcome="succeeded")
        closed_before = store.load(tname)
        r2 = IN.submit(goal, origin="human", submitted_by="carol",
                       delivery={"req-3": "事后改写"}, store=store)
        closed_after = store.load(tname)
        check("续提已关闭 topic：不重开、不改写交付契约与来源标签",
              closed_after.phase == TopicPhase.CLOSED.value
              and closed_after.delivery == closed_before.delivery
              and closed_after.tag == closed_before.tag,
              f"{closed_after.phase}|{closed_after.delivery}")
        check("续提终态 topic 返回当前账本（created=False）",
              r2.created is False
              and r2.topic.phase == TopicPhase.CLOSED.value
              and r2.topic.tag.submitted_by == "alice",
              f"{r2.created}|{r2.topic.phase}|{r2.topic.tag.submitted_by}")

        # 未开跑的 received topic：无契约时补挂；已有契约不整体替换
        g2 = "未开跑的续提目标"
        p0 = IN.submit(g2, origin="human", submitted_by="dave", store=store)
        IN.submit(g2, origin="human", submitted_by="dave",
                  delivery={"req-9": "首次挂上的验收账"}, store=store)
        check("received 续提：无契约时挂上交付账",
              (store.load(p0.topic.name).delivery or {}).get("req-9")
              == "首次挂上的验收账",
              str(store.load(p0.topic.name).delivery))
        IN.submit(g2, origin="human", submitted_by="eve",
                  delivery={"req-10": "替换企图"}, store=store)
        pend = store.load(p0.topic.name)
        check("received 续提：已有契约不整体替换、来源标签不改写",
              pend.delivery.get("req-9") == "首次挂上的验收账"
              and "req-10" not in pend.delivery
              and pend.tag.submitted_by == "dave",
              f"{pend.delivery}|{pend.tag.submitted_by}")
        restore_config()


# ── [I] 原子受理：并发/幂等键/journal 续完/handoff 并发 ──────────
def sect_i():
    print("\n[I] 原子受理：并发只建一根、幂等键、journal 续完抢占")
    import threading
    with home_ctx() as home:
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.contracts import TopicPhase
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()

        goal = "并发提交同一目标只建一个根"
        results, errors = [], []

        def _submit():
            try:
                results.append(IN.submit(goal, origin="human", store=store))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_submit) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        names = {r.topic.name for r in results}
        uids = {r.topic.unit_id for r in results}
        check("并发同目标提交只建一个根（8 线程）",
              not errors and len(results) == 8 and len(names) == 1
              and len(uids) == 1
              and sum(1 for r in results if r.created) == 1,
              f"errors={errors} names={names} uids={uids}")

        # 幂等键：同 key 同 payload 返回原 topic；异 payload 报错；
        # 终态后新 key = 新任务另开 topic；无 key 保持旧口径。
        g2 = "幂等键目标"
        k1 = IN.submit(g2, origin="human", submitted_by="alice",
                       idempotency_key="key-1", store=store)
        k1b = IN.submit(g2, origin="human", submitted_by="alice",
                        idempotency_key="key-1", store=store)
        check("同 key 同 payload 返回原 topic 且不重复创建",
              k1.created and not k1b.created
              and k1b.topic.name == k1.topic.name,
              f"{k1.topic.name}|{k1b.topic.name}")
        err = None
        try:
            IN.submit("另一个目标", origin="human", submitted_by="alice",
                      idempotency_key="key-1", store=store)
        except ValueError as exc:
            err = str(exc)
        check("同 key 异 payload 报错", err is not None and "idempotency_key" in err,
              str(err))
        store.set_phase(k1.topic.name, TopicPhase.CLOSED.value,
                        terminal_outcome="succeeded")
        no_key = IN.submit(g2, origin="human", submitted_by="alice",
                           store=store)
        check("终态后无 key 重提返回旧账本（旧口径）",
              not no_key.created and no_key.topic.name == k1.topic.name
              and no_key.topic.phase == TopicPhase.CLOSED.value,
              f"{no_key.topic.name}|{no_key.topic.phase}")
        k2 = IN.submit(g2, origin="human", submitted_by="alice",
                       idempotency_key="key-2", store=store)
        k2b = IN.submit(g2, origin="human", submitted_by="alice",
                        idempotency_key="key-2", store=store)
        check("终态后新 key 另开新 topic 且同 key 重提找回同一个",
              k2.created and k2.topic.name != k1.topic.name
              and not k2b.created and k2b.topic.name == k2.topic.name,
              f"{k1.topic.name}|{k2.topic.name}|{k2b.topic.name}")

        # journal 续完：模拟 init_root 后、pause_lower 前崩溃——
        # journal 未完成 + 低优先级 topic 仍在跑，重提必须补抢占。
        low = "auto-running-low-i"
        store.create(low, "自主在跑的低优先级目标 I",
                     tag_for("autonomous", submitted_by="auto"))
        store.set_phase(low, TopicPhase.RUNNING.value, unit_id="u-low-i",
                        engine_version="quad_step_v1",
                        root_topic_id="u-low-i")
        g3 = "崩溃续提补抢占目标"
        r3 = IN.submit(g3, origin="human", store=store)
        check("首次提交抢占低优先级", r3.preempted == [low], str(r3.preempted))
        jpath = store.dir(r3.topic.name) / IN.INTAKE_JOURNAL
        journal = json.loads(jpath.read_text(encoding="utf-8"))
        journal.update(stage="rooted", complete=False,
                       preempt_done=False, preempted=[])
        jpath.write_text(json.dumps(journal, ensure_ascii=False),
                         encoding="utf-8")
        store.set_phase(low, TopicPhase.RUNNING.value, paused_by="",
                        paused_at_phase="")
        r3b = IN.submit(g3, origin="human", store=store)
        journal = json.loads(jpath.read_text(encoding="utf-8"))
        check("journal 未完成重提补完 pause_lower 并标 complete",
              r3b.preempted == [low]
              and store.load(low).phase == TopicPhase.PAUSED.value
              and journal.get("complete") is True,
              f"{r3b.preempted}|{journal}")

        # handoff 并发：同 task 并发 save seq 不重复不覆盖；
        # 最新一份损坏时 load 回退上一份并明示。
        from agent_stack.contracts import HandoffPackage
        from agent_stack.store import handoff as HF
        base = home / "handoffs-i"
        saved = []

        def _save(n):
            pkg = HandoffPackage(task_id="task-i", seq=HF.next_seq(
                "task-i", base=base), goal=f"目标{n}", next_step="继续")
            HF.save(pkg, base=base)
            saved.append(pkg.seq)

        threads = [threading.Thread(target=_save, args=(n,))
                   for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("handoff 并发 save seq 唯一不覆盖",
              sorted(saved) == list(range(1, 9)), str(sorted(saved)))
        latest = base / "task-i-08.json"
        latest.write_text("{损坏", encoding="utf-8")
        pkg = HF.load("task-i", base=base)
        check("handoff 最新损坏回退上一 seq 并明示",
              pkg is not None and pkg.seq == 7
              and any("回退" in e for e in pkg.evidence),
              f"{pkg.seq if pkg else None}|{pkg.evidence if pkg else ''}")
        check("handoff 点名损坏 seq 不兜底",
              HF.load("task-i", 8, base=base) is None)
        restore_config()


def sect_j():
    print("\n[J] 磁盘水位闸：低水位拒绝新受理、续提不受影响")
    from collections import namedtuple
    with home_ctx() as home:
        sandbox_config(copy.deepcopy(CFG_ON))
        from agent_stack.flow import intake as IN
        from agent_stack.store.topic import TopicStore
        store = TopicStore()
        usage = namedtuple("usage", "total used free")
        low = usage(total=100 * 1024**3, used=100 * 1024**3 - 10 * 1024**2,
                    free=10 * 1024**2)
        with patch.object(IN.shutil, "disk_usage", return_value=low):
            err = None
            try:
                IN.submit("磁盘满时新任务", origin="human", store=store)
            except ValueError as exc:
                err = str(exc)
            check("低水位新受理被拒绝且说明阈值",
                  err is not None and "磁盘低水位" in err, str(err))
            check("被拒的新任务没有建 topic",
                  not store.exists("磁盘满时新任务"))
        # 先正常受理，再低水位续提同目标：不拦（已受理推进不受影响）
        r1 = IN.submit("已受理目标", origin="human", store=store)
        with patch.object(IN.shutil, "disk_usage", return_value=low):
            r2 = IN.submit("已受理目标", origin="human", store=store)
            check("低水位续提已受理目标不被闸拦",
                  r2.topic.name == r1.topic.name and not r2.created)
        restore_config()


sect_a()
sect_b()
sect_b2()
sect_c()
sect_d()
sect_e()
sect_f()
sect_g()
sect_h()
sect_i()
sect_j()
sys.exit(summary())
