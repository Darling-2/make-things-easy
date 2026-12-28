#!/usr/bin/env python3
"""管理者巡检 —— 确认每个工作流正常且符合预期，错误时调整。

为什么值得钉：2026-11-07 审计出四类"该有人管但没人管"的实锤
（closed 带 blocked、failed 陪葬 pending、烧尽 38h 无人复核、在飞失联），
巡检就是给这四类缺口补的岗。钉不住的话，下一次重构会把这些信号当
"误报"删掉。这个文件钉：
  [A] closed/failed 但工作流未收敛（含陪葬的 0 轮 pending）
  [B] 参与缺岗：pending 0 轮且该角色从无会话
  [C] 烧尽（全 stalled/blocked ≥3 轮）与在飞失联（running 久无更新）
  [D] execute 硬边界：暂停中不碰、legacy 不碰、上限降级 escalate、动作留痕
  [E] 观察模式不执行；decide 注入后全链闭环跑通
全程临时目录、零模型调用（decide 打桩）。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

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


tmp = tempfile.mkdtemp(prefix="patrol-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(tmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(tmp) / "life")
os.environ["AGENT_STACK_PATROL_EXEC"] = "0"
(Path(tmp) / "life").mkdir(parents=True, exist_ok=True)
(Path(tmp) / "topics").mkdir(parents=True, exist_ok=True)

try:
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT / "scripts"))
    import manager_patrol as MP
    from agent_stack.contracts import TopicPhase
    from agent_stack.store.topic import TopicStore, tag_for
    from agent_stack.contracts import Workstream

    def _age(t, name, iso):
        """把 topic 的 updated_at 拨旧（巡检只看陈旧异常，新鲜的不抢）。"""
        meta = t.dir(name) / "meta.json"
        d = json.loads(meta.read_text(encoding="utf-8"))
        d["updated_at"] = iso
        meta.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    st = TopicStore(Path(tmp) / "topics")
    OLD = "2026-11-05T00:00:00"

    # [A] closed 带未收敛 + failed 陪葬 pending
    st.create("p-closed", "关了但没干完", tag_for("human", submitted_by="t"))
    st.set_phase("p-closed", TopicPhase.RUNNING.value)
    st.save_workstreams("p-closed", [
        Workstream(id="c1", topic="p-closed", part="完了", agent="executor",
                   write_set=["a"], state="succeeded"),
        Workstream(id="c2", topic="p-closed", part="没完", agent="executor",
                   write_set=["b"], state="blocked", rounds={"r": 2}),
    ])
    st.set_phase("p-closed", TopicPhase.CLOSED.value, closed_reason="终审通过")
    _age(st, "p-closed", OLD)
    st.create("p-failed", "死了带陪葬", tag_for("human", submitted_by="t"))
    st.set_phase("p-failed", TopicPhase.RUNNING.value)
    st.save_workstreams("p-failed", [
        Workstream(id="f1", topic="p-failed", part="干完了", agent="executor",
                   write_set=["a"], state="succeeded"),
        Workstream(id="f2", topic="p-failed", part="没开过工", agent="executor",
                   write_set=["b"], state="pending", rounds=0),
    ])
    st.set_phase("p-failed", TopicPhase.FAILED.value, failed_at_phase="running")
    _age(st, "p-failed", OLD)
    # [A2] 跳过续做 = 合法结局（73917d1 口径）：cancelled 是主动决定，不是
    # 未收敛。实测巡检曾把旧 SKIP topic 一天复活 4 次（wp7e-ops-kit）。
    st.create("p-skip", "部分交付", tag_for("human", submitted_by="t"))
    st.set_phase("p-skip", TopicPhase.RUNNING.value)
    st.save_workstreams("p-skip", [
        Workstream(id="s1", topic="p-skip", part="成了", agent="executor",
                   write_set=["a"], state="succeeded"),
        Workstream(id="s2", topic="p-skip", part="主动跳过", agent="scribe",
                   write_set=["b"], state="cancelled",
                   evidence="跳过续做：自动重试 1 次仍未收敛"),
    ])
    st.set_phase("p-skip", TopicPhase.CLOSED.value,
                 closed_reason="跳过续做交付：重试 1 次后部分交付（成功 1，取消 1）")
    _age(st, "p-skip", OLD)

    # [B] 参与缺岗：running 里 pending 0 轮（会话库为空 → 角色必然没来过）
    st.create("p-idle", "该来的没来", tag_for("human", submitted_by="t"))
    st.set_phase("p-idle", TopicPhase.RUNNING.value)
    st.save_workstreams("p-idle", [
        Workstream(id="i1", topic="p-idle", part="在跑", agent="executor",
                   write_set=["a"], state="running", rounds={"r": 1}),
        Workstream(id="i2", topic="p-idle", part="没人管", agent="scribe",
                   write_set=["b"], state="pending", rounds=0),
    ])
    _age(st, "p-idle", OLD)

    # [C] 烧尽 + 在飞失联
    st.create("p-burn", "全卡死", tag_for("human", submitted_by="t"))
    st.set_phase("p-burn", TopicPhase.RUNNING.value)
    st.save_workstreams("p-burn", [
        Workstream(id="b1", topic="p-burn", part="卡", agent="executor",
                   write_set=["a"], state="stalled", rounds={"r": 4}),
        Workstream(id="b2", topic="p-burn", part="死", agent="executor",
                   write_set=["b"], state="blocked", rounds={"r": 3}),
    ])
    _age(st, "p-burn", OLD)
    st.create("p-stale", "在飞失联", tag_for("human", submitted_by="t"))
    st.set_phase("p-stale", TopicPhase.RUNNING.value)
    st.save_workstreams("p-stale", [
        Workstream(id="s1", topic="p-stale", part="跑了没影", agent="executor",
                   write_set=["a"], state="running", rounds={"r": 1}),
    ])
    _age(st, "p-stale", OLD)

    # [Q] Quad 巡检：没有 legacy workstreams 也必须看得到未收敛/失联/烧尽
    from agent_stack.flow.engine_router import QUAD_ENGINE
    from agent_stack.store.quad import QuadStore

    def _quad_topic(name, phase, *, unit_phase, sched="running",
                    rounds=None, updated_iso=OLD):
        st.create(name, f"Quad {name}", tag_for("human", submitted_by="t"))
        st.set_phase(name, phase)
        _age(st, name, updated_iso)
        meta_p = st.dir(name) / "meta.json"
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        meta["engine_version"] = QUAD_ENGINE
        meta_p.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        qs = QuadStore(st, name)
        root = qs.init_root("root", f"Quad {name} 目标")
        if phase not in ("closed", "failed"):
            qs.transition("root", "MICRO_PLANNING")
        if unit_phase not in ("INIT", "MICRO_PLANNING"):
            if qs.load("root").phase == "MICRO_PLANNING":
                qs.transition("root", "EXPLORING")
            if unit_phase not in ("EXPLORING",):
                qs.transition("root", unit_phase)
        qs.update("root", expected_rev=qs.load("root").rev,
                  schedule_state=sched, rounds=dict(rounds or {}))
        return qs

    _quad_topic("q-stale", "running", unit_phase="EXPLORING",
                sched="running", rounds={"C2": 1})
    _quad_topic("q-burn", "running", unit_phase="EXPLORING",
                sched="blocked", rounds={"C2": 4})
    _quad_topic("q-closed", "closed", unit_phase="FAILED",
                sched="blocked", rounds={"C3": 2})
    _quad_topic("q-fresh", "running", unit_phase="EXPLORING",
                sched="running", rounds={"C2": 1},
                updated_iso="2099-01-01T00:00:00")

    anoms = MP.scan(st)
    sig = {(a["signal"], a["topic"]) for a in anoms}
    check("[A] closed 带未收敛被抓", ("closed_unfinished", "p-closed") in sig,
          str(sig))
    check("[A] failed 陪葬 pending 被抓", ("closed_unfinished", "p-failed") in sig)
    check("[A2] 跳过续做关闭不算未收敛（不复活）",
          ("closed_unfinished", "p-skip") not in sig)
    check("[B] 参与缺岗被抓（scribe 从没来过）",
          ("never_dispatched", "p-idle") in sig)
    check("[C] 烧尽被抓", ("stalled_burnout", "p-burn") in sig)
    check("[C] 在飞失联被抓", ("stale_running", "p-stale") in sig)
    check("[Q] Quad 运行中失联被抓", ("stale_running", "q-stale") in sig, str(sig))
    check("[Q] Quad 全 blocked 烧尽被抓",
          ("stalled_burnout", "q-burn") in sig, str(sig))
    check("[Q] Quad closed 带未处置 failed Unit 被抓",
          ("closed_unfinished", "q-closed") in sig, str(sig))
    check("[Q] 新鲜 Quad 不误报",
          not any(a["topic"] == "q-fresh" for a in anoms))

    # 新鲜异常不抢（引擎正在干）：把 p-stale 的更新时间拨回现在
    st.create("p-fresh", "刚更新", tag_for("human", submitted_by="t"))
    st.set_phase("p-fresh", TopicPhase.RUNNING.value)
    st.save_workstreams("p-fresh", [
        Workstream(id="x1", topic="p-fresh", part="新鲜", agent="executor",
                   write_set=["a"], state="running", rounds={"r": 1}),
    ])
    anoms2 = MP.scan(st)
    check("[D] 新鲜异常（0.0h）不进清单",
          not any(a["topic"] == "p-fresh" for a in anoms2))

    # [D] execute 硬边界
    decisions = [
        {"topic": "p-failed", "action": "retry", "why": "陪葬 pending 该救回"},
        {"topic": "p-burn", "action": "intervene", "ws": ["b1"],
         "prompt": "换 python3 跑 verify", "why": "卡 4 轮"},
        {"topic": "p-closed", "action": "escalate", "why": "closed 带 blocked"},
        {"topic": "不存在", "action": "retry", "why": "x"},
        {"topic": "p-failed", "action": "frobnicate", "why": "非法动作"},
        {"topic": "p-idle", "action": "watch", "why": "先看看"},
    ]
    rows = MP.execute(decisions, st)
    by = {(r["action"], r["topic"]): r for r in rows}
    r_retry = by.get(("retry", "p-failed"), {})
    # legacy 引擎已删除：retry 仍走 intake.retry 闸，但闸对 legacy
    # topic 明确拒绝——巡检不得把账本 topic 假装救回流程。
    check("[D] retry 走 intake.retry 闸且 legacy 被明确拒绝",
          r_retry.get("done") is False
          and "legacy" in r_retry.get("note", "")
          and st.load("p-failed").phase == TopicPhase.FAILED.value,
          str(r_retry))
    check("[D] 非法动作被拒", "非法动作" in by.get(
        ("frobnicate", "p-failed"), {}).get("note", ""))
    check("[D] 未知 topic 被拒", "不存在" in by.get(
        ("retry", "不存在"), {}).get("note", ""))
    check("[D] watch 记录不动手", by.get(("watch", "p-idle"), {}).get("done")
          is True)
    # 留痕从事件账断言（append_event 的落点）：只有真执行了的动作
    # （done）才留 patrol.action；被闸拒绝的 retry 不冒充已执行。
    # 本批 done 动作是 p-closed 的 escalate（非授权降级 watch 落行）。
    ledger = (st.dir("p-closed") / "events.jsonl")
    check("[D] 动作留痕进事件账（done 动作）",
          ledger.exists() and "patrol.action" in ledger.read_text(encoding="utf-8"),
          ledger.read_text(encoding="utf-8")[:100] if ledger.exists() else "无账")
    failed_ledger = (st.dir("p-failed") / "events.jsonl")
    check("[D] 被拒 retry 不留 patrol.action（不冒充已执行）",
          not failed_ledger.exists()
          or "patrol.action" not in failed_ledger.read_text(encoding="utf-8"),
          failed_ledger.read_text(encoding="utf-8")[:100]
          if failed_ledger.exists() else "无账")

    # 上限降级：3 个 retry 决策，CAPS=2 → 第 3 个降级 escalate
    st.create("p-r1", "r1", tag_for("human", submitted_by="t"))
    st.create("p-r2", "r2", tag_for("human", submitted_by="t"))
    st.create("p-r3", "r3", tag_for("human", submitted_by="t"))
    for n in ("p-r1", "p-r2", "p-r3"):
        st.set_phase(n, TopicPhase.FAILED.value, failed_at_phase="running")
        _age(st, n, OLD)
    rows3 = MP.execute([{"topic": n, "action": "retry", "why": "上限测试"}
                        for n in ("p-r1", "p-r2", "p-r3")], st)
    acts = [r["action"] for r in rows3]
    check("[D] 第 3 个 retry 留给下一轮，不越过授权闸", acts[-1] == "watch", str(acts))
    check("[D] 降级 watch 留痕而不制造审批任务",
          rows3[-1]["done"] is True, str(rows3[-1]))
    nh = Path(tmp) / "life" / "needs-human.jsonl"
    check("[D] 非授权异常不新增待人工", not nh.exists())

    # [E] 观察模式：EXEC=0 已设 → 不执行
    rows4 = MP.execute([{"topic": "p-r1", "action": "retry",
                         "why": "观察"}], st, exec_ok=False)
    check("[E] 观察模式不执行", rows4[0]["done"] is False
          and "观察模式" in rows4[0]["note"], str(rows4[0]))

    # [E] decide 注入：伪造管理者输出 → 全链跑通（报告→决策→执行→落盘）
    MP.decide = lambda text: [{"topic": "p-closed", "action": "escalate",
                               "why": "注入的决策"}]
    os.environ["AGENT_STACK_PATROL_EXEC"] = "1"
    rec_anoms = MP.scan(st)
    text = MP.report_text(rec_anoms)
    check("[E] 报告含异常行与决策格式说明",
          "closed_unfinished" in text and "严格 JSON" in text)
    dec = MP.decide(text)
    rows5 = MP.execute(dec, st)
    check("[E] 注入决策闭环执行", rows5 and rows5[0]["done"] is True,
          str(rows5[:1]))

    # [E2] 程序降级（2026-11-10 实测：上游慢时 600s 会话超时，决策空转）：
    # decide 抛异常时全部异常降级 watch——零风险留痕，不空转。
    fb = MP.fallback_watch(rec_anoms)
    check("[E2] fallback 全是 watch 且带 program-fallback 标记",
          fb and all(d["action"] == "watch"
                     and d.get("by") == "program-fallback" for d in fb),
          str(fb[:2]))
    rows_fb = MP.execute(fb, st)
    check("[E2] fallback watch 全部落库（done=True，不动手）",
          bool(rows_fb) and all(r["done"] for r in rows_fb)
          and all(r["action"] == "watch" for r in rows_fb),
          str(rows_fb[:2]))
    os.environ["AGENT_STACK_PATROL_EXEC"] = "0"

    # 授权闸（2026-11-07 口径）：唯一合法的"等人"是等授权
    rows6 = MP.execute([
        {"topic": "p-r1", "action": "escalate", "why": "查一下原因"},
        {"topic": "p-r1", "action": "escalate",
         "why": "需要用户授权上传视频到频道"},
    ], st)
    check("[D] 非授权 escalate 降级 watch（不把自动能做的事推给人）",
          rows6[0]["action"] == "watch" and "不交人" in rows6[0]["note"],
          str(rows6[0]))
    check("[D] 授权类转入 outbox，未执行外部动作",
          rows6[1]["done"] is True and rows6[1]["action"] == "escalate"
          and "outbox" in rows6[1]["note"],
          str(rows6[1]))

    # [Q2] --report 严格只读：即使 PATROL_EXEC 未关也不轮询治理/不写文件
    import contextlib
    import io
    from unittest.mock import patch
    calls = []
    old_argv = sys.argv
    os.environ["AGENT_STACK_PATROL_EXEC"] = "1"
    try:
        with patch("agent_stack.flow.quad_governance.poll_pending_requests",
                   side_effect=lambda *a, **k: calls.append(1) or []):
            sys.argv = ["manager_patrol.py", "--report"]
            with contextlib.redirect_stdout(io.StringIO()):
                rc = MP.main()
    finally:
        sys.argv = old_argv
        os.environ["AGENT_STACK_PATROL_EXEC"] = "0"
    check("[Q] --report 只读不轮询治理", rc == 0 and not calls)

    # 暂停中的 topic 不碰
    st.create("p-pause", "被人按住", tag_for("human", submitted_by="t"))
    st.set_phase("p-pause", TopicPhase.RUNNING.value)
    st.save_workstreams("p-pause", [
        Workstream(id="z1", topic="p-pause", part="卡死", agent="executor",
                   write_set=["a"], state="stalled", rounds={"r": 4})])
    st.set_phase("p-pause", TopicPhase.PAUSED.value,
                paused_by="flow:manual")
    _age(st, "p-pause", OLD)
    anoms3 = MP.scan(st)
    check("[D] 暂停中的 topic 不进巡检",
          not any(a["topic"] == "p-pause" for a in anoms3))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{'全部通过' if not _bad else 'FAIL'}：{_ok} 过 / {len(_bad)} 挂")
sys.exit(1 if _bad else 0)
