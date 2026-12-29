#!/usr/bin/env python3
"""manager_patrol.py — 管理者巡检：确认每个工作流正常且符合预期，错误时调整。

为什么需要
----------
审计（2026-11-07）发现的四类真实缺口，每类都"该有人管但没人管"：
  1. **closed 带 blocked**：1-P0 topic「终审通过」关闭，p1 却是 blocked——
     终审只审产物收敛，没审工作流收敛，闸门漏了一判；
  2. **陪葬的 pending**：failed topic 里 0 轮 pending 的工作流从未派工
     （Keep-Hermes 3 个、Add-hermes_otel 2 个）——整题判死，没开工的部分陪葬；
  3. **烧尽无人问**：全工作流 stalled/blocked 3-4 轮燃尽判死 38h，转人工后
     无人复核（needs-human 积压 9 条，最早 3 天）；
  4. **在飞失联**：running 的工作流长时间没有会话活动，没人看一眼。

怎么管
------
两段式。**第一段纯程序**（零模型成本，每 2h）：扫描全部非 legacy topic，
按信号找异常。**第二段只在有异常时**起一个管理者会话（agents/session 唯一
入口，kind=manager）：给它异常报告，它输出**决策**（严格 JSON），程序执行
白名单动作。管理者"确认"，程序"留痕执行"——和 handoff 降级同一哲学：
判断可以交给 agent，落权必须留在程序里。

白名单动作（每类每次巡检最多 2 个，防失控）：
  retry     失败 topic 整体放回流程（intake.retry 有自己的硬规则闸）——
            未派工的 pending 由引擎自然接手，不内联跑工作流（那会阻塞巡检）
  intervene 经 console.action 走全闸介入（scope=workstream，带管理者写的话）
  escalate  写 needs-human（管理者判了"自动调整不安全"，人才有最终决定权）
  watch     只记录不动手（合法决策：异常但当前不该动）

纪律
----
  · 永不碰 paused_by=manual/human 的 topic（人工终止永不自动碰，v3 起的铁律）
  · 永不碰 legacy
  · 新鲜异常不动手（< min_age_h）：那是引擎正在干的活，抢跑会double派发
  · AGENT_STACK_PATROL_EXEC=0 → 只出报告不执行（测试/观察模式）
  · 所有动作 append_event 留痕到对应 topic，patrol 全量落 ~/life/patrol/

用法
----
    manager_patrol.py            # 巡检一轮（due.py 每 2h 调）
    manager_patrol.py --report   # 只打印异常报告，不决策不执行
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agent_stack.apps import console as CONSOLE          # noqa: E402
from agent_stack.flow import intake                      # noqa: E402
from agent_stack.flow.engine_router import QUAD_ENGINE   # noqa: E402
from agent_stack.ports import state as PSTATE            # noqa: E402
from agent_stack.store.topic import TopicStore           # noqa: E402

HOME = Path(__import__("os").environ.get("AGENT_STACK_HOME") or Path.home())
LIFE = HOME / "life"
PATROL_DIR = LIFE / "patrol"
STACK = Path(__file__).resolve().parent.parent

#: 动作上限——巡检是纠偏不是接管，一轮改太多说明该升级而不是继续改
CAPS = {"retry": 2, "intervene": 2, "escalate": 2, "govern": 2}
#: 异常最小年龄（小时）：比这新的异常可能是引擎正在处理，抢跑会重复派发
MIN_AGE_H = {"never_dispatched": 2.0, "closed_unfinished": 1.0,
             "stale_running": 3.0, "stalled_burnout": 2.0,
             "quad_escalation": 0.0}


def _rounds_of(w) -> int:
    """工作流轮数。契约上是 {gate: n} 的账，但真实账本里新旧混写
    （老 topic 是 int）——两种形状都接，别让一个老字段炸掉整轮巡检。"""
    r = getattr(w, "rounds", None)
    if isinstance(r, dict):
        return sum(r.values())
    if isinstance(r, int):
        return r
    return 0


def _age_h(ts: str | None) -> float:
    if not ts:
        return 1e9
    try:
        return (time.time() - datetime.fromisoformat(str(ts)).timestamp()) / 3600
    except (ValueError, TypeError):
        return 1e9


#: 授权类动作的关键词（用户口径 2026-11-07：唯一合法的"等人"是等授权——
#: 上传/对外发布/花钱/动账号这类需要人点头的步骤）。命中才允许 escalate。
AUTH_WORDS = ("上传", "发布", "推送", "发送到", "提交到", "购买", "付费",
              "充值", "授权", "绑定", "账号", "密码", "支付", "publish",
              "upload", "post to", "purchase", "payment", "credential")


def _is_auth(text: str) -> bool:
    t = str(text or "").lower()
    return any(w in t for w in AUTH_WORDS)


def _is_paused(t) -> bool:
    """暂停中的 topic 巡检不抢——不管是人按的还是引擎按的（P0/上游/预算），
    恢复节奏归引擎管；巡检插手会 double 派发。"""
    return bool(getattr(t, "paused_by", ""))


def _append_closed_unfinished(t, wss, out: list[dict]) -> None:
    """① closed/failed 但工作流没收敛（含"陪葬的 pending"）。"""
    finished = {"succeeded"}
    if t.phase in ("closed", "failed"):
        unfinished = [w for w in wss if w.state not in finished]
        if unfinished:
            out.append({
                "signal": "closed_unfinished", "topic": t.name,
                "ws": [w.id for w in unfinished],
                "detail": f"phase={t.phase}({t.closed_reason or t.failed_at_phase}) "
                          f"但有 {len(unfinished)} 个工作流未收敛: "
                          + ", ".join(f"{w.id}:{w.state}({_rounds_of(w)}轮)"
                                      for w in unfinished),
                "age_h": round(_age_h(t.updated_at), 1),
            })


def _append_stale_running(t, wss, out: list[dict]) -> None:
    """② 在飞失联：running 的工作流 + topic 久无更新。"""
    if t.phase not in ("closed", "failed", "paused"):
        stale = [w for w in wss if w.state == "running"]
        if stale and _age_h(t.updated_at) > MIN_AGE_H["stale_running"]:
            out.append({
                "signal": "stale_running", "topic": t.name,
                "ws": [w.id for w in stale],
                "detail": f"running 工作流 {len(stale)} 个但 topic 已 "
                          f"{_age_h(t.updated_at):.1f}h 无更新",
                "age_h": round(_age_h(t.updated_at), 1),
            })


def _append_stalled_burnout(t, wss, states, out: list[dict]) -> None:
    """③ 烧尽：非 closed topic 全部工作流卡死且轮数燃尽。"""
    if t.phase not in ("closed", "legacy") and wss and \
            all(s in ("stalled", "blocked") for s in states) and \
            max((_rounds_of(w) for w in wss), default=0) >= 3:
        out.append({
            "signal": "stalled_burnout", "topic": t.name,
            "ws": [w.id for w in wss],
            "detail": f"全部 {len(wss)} 个工作流 stalled/blocked，"
                      f"最高 {max(_rounds_of(w) for w in wss)} 轮",
            "age_h": round(_age_h(t.updated_at), 1),
        })


def _append_never_dispatched(store: TopicStore, t, wss,
                             out: list[dict]) -> None:
    """④ 参与缺岗：pending 0 轮且该角色从无会话（该来的 agent 没来过）。"""
    if t.phase not in ("closed", "failed", "paused", "legacy"):
        try:
            sess = CONSOLE.sessions(store, t.name)
        except Exception:  # noqa: swallow（会话库读不到：这一信号跳过，其余照扫）
            sess = []
        seen_roles = {str(s.get("role") or "").split(":")[0] for s in sess}
        idle = [w for w in wss if w.state == "pending" and not _rounds_of(w)
                and w.agent not in seen_roles]
        if idle:
            out.append({
                "signal": "never_dispatched", "topic": t.name,
                "ws": [w.id for w in idle],
                "detail": f"pending 0 轮且 {set(w.agent for w in idle)} "
                          f"从无会话参与（该来的角色没来）",
                "age_h": round(_age_h(t.updated_at), 1),
            })


def _scan_legacy(store: TopicStore, t, wss, states, out: list[dict]) -> None:
    # ① closed/failed 但工作流没收敛（含"陪葬的 pending"）
    _append_closed_unfinished(t, wss, out)
    # ② 在飞失联：running 的工作流 + topic 久无更新
    _append_stale_running(t, wss, out)
    # ③ 烧尽：非 closed topic 全部工作流卡死且轮数燃尽
    _append_stalled_burnout(t, wss, states, out)
    # ④ 参与缺岗：pending 0 轮且该角色从无会话（该来的 agent 没来过）
    _append_never_dispatched(store, t, wss, out)


def _quad_snapshot(store: TopicStore, t) -> tuple:
    """返回 (quad_qs, 活跃 units, 已合法处置 unit 集合)。"""
    from agent_stack.store.quad import QuadStore
    from agent_stack.flow import delivery_standard as DS
    quad_qs = QuadStore(store, t.name)
    quad_units = [u for u in quad_qs.list()
                  if u.control_state != "retired"
                  and not str(u.superseded_by or "")]
    quad_disposed: dict = {}
    if t.phase in ("closed", "failed"):
        quad_disposed = DS.partial_dispositions(store, t.name, quad_units)
    return quad_qs, quad_units, quad_disposed


def _closed_unfinished_signal(t, unfinished_units: list) -> dict | None:
    """已关闭/失败但仍有未收敛 Unit（且非合法跳过/部分交付结局）的信号。"""
    if not (t.phase in ("closed", "failed")
            and "跳过续做" not in str(t.closed_reason or "")
            and "部分交付" not in str(t.closed_reason or "")
            and unfinished_units):
        return None
    return {
        "signal": "closed_unfinished", "topic": t.name,
        "ws": [u.unit_id for u in unfinished_units],
        "detail": (f"Quad phase={t.phase} 但有 "
                   f"{len(unfinished_units)} 个活跃 Unit 未收敛/未合法处置: "
                   + ", ".join(f"{u.unit_id}:{u.phase}"
                               for u in unfinished_units)),
        "age_h": round(_age_h(t.updated_at), 1),
    }


def _stale_running_signal(t, unfinished_units: list) -> dict | None:
    """运行中但长时间无更新的 Unit 未完成信号。"""
    if not (t.phase not in ("closed", "failed", "paused")
            and _age_h(t.updated_at) > MIN_AGE_H["stale_running"]
            and unfinished_units):
        return None
    return {
        "signal": "stale_running", "topic": t.name,
        "ws": [u.unit_id for u in unfinished_units],
        "detail": (f"Quad {len(unfinished_units)} 个 Unit 未完成但 topic 已 "
                   f"{_age_h(t.updated_at):.1f}h 无更新: "
                   + ", ".join(f"{u.unit_id}:{u.phase}"
                               for u in unfinished_units[:6])),
        "age_h": round(_age_h(t.updated_at), 1),
    }


def _stalled_burnout_signal(t, unfinished_units: list) -> dict | None:
    """全部 Unit 卡在 stalled/blocked 且最高轮次 >=3 的烧尽信号。"""
    if not (t.phase not in ("closed", "failed", "paused")
            and unfinished_units
            and all(u.schedule_state in ("stalled", "blocked")
                    for u in unfinished_units)
            and max((_rounds_of(u) for u in unfinished_units),
                    default=0) >= 3):
        return None
    return {
        "signal": "stalled_burnout", "topic": t.name,
        "ws": [u.unit_id for u in unfinished_units],
        "detail": (f"Quad 全部 {len(unfinished_units)} 个活跃 Unit "
                   f"blocked/stalled，最高 "
                   f"{max(_rounds_of(u) for u in unfinished_units)} 轮"),
        "age_h": round(_age_h(t.updated_at), 1),
    }


def _append_quad_unfinished_signals(t, unfinished_units: list,
                                    out: list[dict]) -> None:
    for builder in (_closed_unfinished_signal,
                    _stale_running_signal,
                    _stalled_burnout_signal):
        sig = builder(t, unfinished_units)
        if sig is not None:
            out.append(sig)


def _append_quad_escalations(quad_qs, t, out: list[dict]) -> None:
    try:
        for unit in quad_qs.list():
            for record in quad_qs.list_escalations(unit.unit_id):
                if record.get("status") != "open":
                    continue
                esc_age = _age_h(record.get("created_at"))
                out.append({
                    "signal": "quad_escalation", "topic": t.name,
                    "ws": [unit.unit_id], "unit_id": unit.unit_id,
                    "escalation_id": record.get("escalation_id"),
                    "detail": (f"Unit {unit.unit_id} 失败升级 "
                               f"{record.get('escalation_id')} "
                               f"cause={record.get('cause')} "
                               f"gate={record.get('gate')} "
                               f"reason={str(record.get('reason') or '')[:120]}"),
                    "age_h": round(esc_age, 2),
                })
    except Exception:  # noqa: swallow（Quad 账本读不到：这一信号跳过，其余照扫）
        pass


def _scan_quad(store: TopicStore, t, out: list[dict]) -> None:
    # ④b Quad 巡检：Quad 没有 legacy workstreams，旧信号看不到它的
    # 未收敛/失联/烧尽；这里直接读活跃 nodes 的单元真实状态。
    is_quad = getattr(t, "engine_version", "") == QUAD_ENGINE
    quad_qs = None
    quad_units: list = []
    quad_disposed: dict = {}
    if is_quad:
        try:
            quad_qs, quad_units, quad_disposed = _quad_snapshot(store, t)
        except Exception:  # noqa: swallow（Quad 账读不到：旧信号跳过，其余照扫）
            quad_units = []
    if is_quad and quad_units:
        unfinished_units = [u for u in quad_units
                            if u.phase != "COMPLETED"
                            and u.unit_id not in quad_disposed]
        _append_quad_unfinished_signals(t, unfinished_units, out)
    # ⑤ Quad 失败升级：等待树外 Topic Manager 自动治理裁决
    if is_quad and quad_qs is not None:
        _append_quad_escalations(quad_qs, t, out)

def _scan_needs_human(out: list[dict]) -> None:
    # ⑥ 转人工积压：needs-human 里躺了 48h+ 的（走 StatePort 行级读）
    if not (LIFE / "needs-human.jsonl").exists():
        return
    try:
        for row in PSTATE.JsonState(LIFE).read_lines(
                "needs-human.jsonl", limit=40):
            # 已拍板的（带 resolved 块，如 2026-11-13 供应链三包逐包升级）
            # 不算积压：控制台的 needs_human 计数会看 resolved，这里不看
            # 就成了两边对不上——控制台 0、巡检却报"76h 无人复核"。
            if row.get("resolved"):
                continue
            age = _age_h(row.get("at") or row.get("ts"))
            if age > 48:
                out.append({
                    "signal": "needs_human_backlog", "topic": row.get("topic", "?"),
                    "ws": [],
                    "detail": f"转人工 {age:.0f}h 无人复核",
                    "age_h": round(age, 1),
                })
    except OSError:  # noqa: swallow（账本读不到：少一节）
        pass


def scan(store: TopicStore) -> list[dict]:
    """第一段：纯程序扫描。返回异常清单，每条 {signal, topic, ws, detail}。"""
    out: list[dict] = []
    for t in store.list():
        if t.phase in ("legacy", "quarantined"):
            continue
        # 跳过续做/部分交付是**合法结局**（2026-11-07 口径 73917d1：不需要人
        # 的环节不存在，过不去的部分主动取消、报告如实声明）——其中的
        # cancelled 不是"未收敛"，是决定。巡检把它们当异常反复复活，
        # 实测 wp7e-ops-kit 一天被恢复 4 次、同一条任务在列表里反复出现。
        if t.phase in ("closed", "failed") and (
                "跳过续做" in str(t.closed_reason or "")
                or "部分交付" in str(t.closed_reason or "")):
            continue
        wss = store.load_workstreams(t.name)
        states = [w.state for w in wss]
        _scan_legacy(store, t, wss, states, out)
        _scan_quad(store, t, out)
    _scan_needs_human(out)
    # 新鲜异常滤掉（引擎正在干），paused_by 人手的不碰
    store_rows = {t.name: t for t in store.list()}
    return [a for a in out
            if a["signal"] == "needs_human_backlog"
            or a["age_h"] >= MIN_AGE_H.get(a["signal"], 99)
            and not _is_paused(store_rows.get(a["topic"], None))]


def report_text(anoms: list[dict]) -> str:
    """异常清单 → 给管理者读的报告。"""
    if not anoms:
        return "巡检干净：没有发现异常工作流。"
    L = ["以下是工作流巡检发现的异常（数据全部来自账本，age=距最后更新）："]
    for i, a in enumerate(anoms, 1):
        L.append(f"{i}. [{a['signal']}] {a['topic']} ws={a['ws'] or '-'} "
                 f"age={a['age_h']}h — {a['detail']}")
    L.append("")
    L.append("你是管理者。对每条异常输出一个决策，严格 JSON 数组（不要多余文字）：")
    L.append('[{"topic":"...","ws":["..."],"action":"retry|intervene|govern|escalate|watch",'
             '"prompt":"interven/govern 时给执行者的一句话指导，其余留空",'
             '"why":"一句话理由"}]')
    L.append("规则：action 必须是五个之一；有把握自动修的才 retry/intervene；"
             "quad_escalation 用 govern 交给树外 Topic Manager 自动治理"
             "（注入约束/局部剪枝重拆/改粒度/接口拍板），仅在无解或预算熔断时停机上报；"
             "当前不该动的 watch。escalate **只用于需要用户授权的步骤**"
             "（上传视频/对外发布/花钱/动账号），其余异常一律不许交人——"
             "修不了就 watch 留证。一次最多 3 条非 watch 决策。"
             "绝不建议触碰 paused_by=manual 的 topic。")
    return "\n".join(L)


def fallback_watch(anoms: list[dict]) -> list[dict]:
    """管理者不可用时的程序降级：全部异常降级 watch（零风险留痕）。

    实测 2026-11-10：上游慢时 600s 会话超时，决策空转——扫到 10 个异常
    连一条记录都没留。watch 是"记录在案，不动手"，retry/intervene/
    escalate 仍留给下一班的会话决策；by 标记 program-fallback 供事后区分。
    """
    return [{"action": "watch",
             "topic": str(a.get("topic") or ""),
             "why": f"程序降级（管理者会话超时）：{a.get('signal', '')}",
             "by": "program-fallback"}
            for a in anoms if a.get("topic")]


def decide(text: str) -> list[dict]:
    """管理者输出 → 决策列表。独立出来便于测试注入。

    一次有界重试（2026-11-22 实锤：供给垃圾让会话 rc=1 秒败，整班决策
    直接降级 watch——异常被记录但没人修）。重试是新会话（不带 resume，
    坏会话续跑只会把垃圾上下文带回来）；两连败才交给程序降级。
    """
    from agent_stack.agents import session as SES
    res = SES.run("manager", text, cwd=STACK, timeout=600)
    if res.stopped:
        raise RuntimeError("停止中：管理者会话被叫停")
    if res.rc != 0 or not (res.out or "").strip():
        res = SES.run("manager", text, cwd=STACK, timeout=600)
    if res.rc != 0 or not (res.out or "").strip():
        raise RuntimeError(f"管理者会话未产出（rc={res.rc}）")
    raw = res.out
    a, b = raw.find("["), raw.rfind("]")
    if a < 0 or b <= a:
        raise RuntimeError("管理者输出里没有 JSON 数组")
    data = json.loads(raw[a:b + 1])
    if not isinstance(data, list):
        raise RuntimeError("决策不是数组")
    legal = {"retry", "intervene", "escalate", "watch", "govern"}
    return [d for d in data if isinstance(d, dict) and d.get("action") in legal
            and d.get("topic")]


def _patrol_gate(row: dict, act: str, t, name: str, why: str,
                 exec_ok: bool, used: dict) -> bool:
    """硬边界 + 本轮上限预检；返回 True 才允许真正执行动作。"""
    if act not in ("retry", "intervene", "escalate", "watch", "govern"):
        row["note"] = "非法动作"
    elif t is None:
        row["note"] = "topic 不存在"
    elif t.phase in ("legacy", "quarantined"):
        row["note"] = f"{t.phase} 不自动碰"
    elif _is_paused(t):
        row["note"] = "人工暂停的 topic 不自动碰"
    elif act == "watch":
        row["done"] = True
        row["note"] = "记录在案，不动手"
    elif act == "govern" and getattr(t, "engine_version", "") != QUAD_ENGINE:
        row["action"] = "watch"
        row["done"] = True
        row["note"] = "非 Quad Topic 不走树外治理，降级 watch"
    elif act == "escalate" and not _is_auth(why + " " + name):
        # 授权闸（2026-11-07 口径）：唯一合法的"等人"是等授权。
        # 非授权类异常交人=把自动能做的事推给人——降级为记录在案。
        row["action"] = "watch"
        row["done"] = True
        row["note"] = "非授权类异常不交人（口径），降级 watch"
    elif not exec_ok:
        row["note"] = "观察模式（AGENT_STACK_PATROL_EXEC=0），未执行"
    elif act in CAPS and used[act] >= CAPS[act]:
        row["action"] = "watch"
        row["done"] = True
        row["note"] = "本轮动作上限已达，保留给下一轮，不生成授权请求"
    else:
        used[act] += 1
        return True
    return False


def _exec_retry(row: dict, store: TopicStore, name: str, why: str) -> None:
    """retry：调 intake.retry 并把结果写入 row。"""
    ok, note = intake.retry(store, name, by="manager-patrol",
                            note=f"巡检：{why}")
    row["done"], row["note"] = ok, str(note)[:120]


def _exec_intervene(row: dict, d: dict, name: str, why: str) -> None:
    """intervene：通过 console 动作层介入工作流/topic。"""
    from agent_stack.apps import console as C
    prompt = str(d.get("prompt") or why
                 or "巡检发现异常，请检查该工作流")
    scope = "workstream" if (d.get("ws") or []) else "topic"
    target = (d.get("ws") or [""])[0]
    r = C.action({"action": "intervene", "topic": name,
                  "prompt": prompt, "scope": scope,
                  "target": target}, who="manager-patrol")
    row["done"] = bool(r.get("ok"))
    row["note"] = str(r.get("why") or r.get("error") or "已介入")[:120]


def _exec_govern(row: dict, d: dict, store: TopicStore, name: str) -> None:
    """govern：把 Quad 升级交给树外治理（可带预置 decision）。"""
    from agent_stack.flow import quad_governance as QG
    unit_id = str(d.get("unit_id") or (d.get("ws") or [""])[0] or "")
    escalation_id = str(d.get("escalation_id") or "")
    decision = d["governance"] if isinstance(d.get("governance"), dict) else None
    r = QG.handle_escalation(store, name, unit_id, escalation_id,
                             decision=decision, who="manager-patrol")
    row["done"] = bool(r.get("ok"))
    row["note"] = str(r.get("status") or r.get("error") or "")[:120]


def _exec_escalate(row: dict, d: dict, store: TopicStore,
                   name: str, why: str) -> None:
    """escalate：把待授权的外部动作准备成 outbox 条目，不真正执行。"""
    from agent_stack.store.outbox import Outbox
    files = [p for w in store.load_workstreams(name) if w.ok
             for p in w.write_set if "*" not in p]
    entry = Outbox(store).prepare(name, why, files)
    row["done"] = True
    row["note"] = f"outbox 待审批：{entry['id']}，未执行外部动作"


def _patrol_execute(row: dict, act: str, d: dict, store: TopicStore,
                    name: str, why: str) -> None:
    if act == "retry":
        _exec_retry(row, store, name, why)
    elif act == "intervene":
        _exec_intervene(row, d, name, why)
    elif act == "govern":
        _exec_govern(row, d, store, name)
    elif act == "escalate":
        _exec_escalate(row, d, store, name, why)


def execute(decisions: list[dict], store: TopicStore, *,
            exec_ok: bool = True) -> list[dict]:
    """程序执行白名单动作。每类有上限；每动作在对应 topic 留痕。"""
    rows: list[dict] = []
    used: dict[str, int] = {"retry": 0, "intervene": 0, "escalate": 0, "govern": 0}
    rows_by_name = {t.name: t for t in store.list()}
    for d in decisions:
        act = str(d.get("action") or "")
        name = str(d.get("topic") or "")
        t = rows_by_name.get(name)
        why = str(d.get("why") or "")[:160]
        row = {"action": act, "topic": name, "ws": d.get("ws") or [],
               "why": why, "done": False, "note": ""}
        # ── 硬边界（拒绝不计上限）与上限预检；note 非空 = 已落行跳过 ──
        if _patrol_gate(row, act, t, name, why, exec_ok, used):
            _patrol_execute(row, act, d, store, name, why)
        # 留痕：动作本身进 topic 事件账（watch 不留）
        if t is not None and row["done"] and act in CAPS:
            store.append_event(name, {"event": "patrol.action", "action": act,
                                      "ws": row["ws"], "why": why})
        rows.append(row)
    return rows

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true", help="只打印异常报告")
    a = ap.parse_args()
    store = TopicStore()
    # 树外治理待审请求自动轮询：升级/契约僵局/打回触顶 → Manager 决策 → 安全点队列。
    gov_results = []
    # --report 是严格只读的观察入口：不轮询治理、不写队列、不执行动作。
    if (not a.report
            and __import__("os").environ.get("AGENT_STACK_PATROL_EXEC", "1") != "0"):
        try:
            from agent_stack.flow import quad_governance as QG
            gov_results = QG.poll_pending_requests(store, limit=3,
                                                   who="manager-patrol")
            if gov_results:
                print(f"树外治理待审请求处理 {len(gov_results)} 条")
        except Exception as exc:  # noqa: swallow（治理轮询失败不阻断巡检主流程）
            print(f"治理轮询失败：{type(exc).__name__}: {exc}")
    anoms = scan(store)
    if a.report:
        print(report_text(anoms))
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    PATROL_DIR.mkdir(parents=True, exist_ok=True)
    rec: dict = {"at": datetime.now().isoformat(timespec="seconds"),
                 "anomalies": anoms, "decisions": [], "executed": [],
                 "governance": gov_results}

    if not anoms:
        print(f"巡检干净（{stamp}）")
        PSTATE.JsonState(PATROL_DIR).write("latest.json", rec)
        return 0

    print(f"巡检发现 {len(anoms)} 条异常，交管理者决策…")
    try:
        decisions = decide(report_text(anoms))
    except Exception as exc:  # noqa: swallow（管理者不可用：报告落盘+程序降级，下一班再试会话决策）
        print(f"管理者会话失败：{type(exc).__name__}: {exc}")
        rec["why"] = f"decide-failed: {type(exc).__name__}: {exc}"
        # 程序降级（2026-11-10 实测：上游慢时 600s 会话超时，决策空转，
        # 扫到 10 个异常连一条记录都没留）。全部异常降级 watch——零风险
        # 动作（记录在案，不动手），retry/intervene/escalate 仍留给下一班
        # 的会话决策；by 标记 program-fallback 以便事后区分。
        _exec = __import__("os").environ.get("AGENT_STACK_PATROL_EXEC", "1") != "0"
        fallback = fallback_watch(anoms)
        if fallback:
            rec["decisions"] = fallback
            rec["executed"] = execute(fallback, store, exec_ok=_exec)
        PSTATE.JsonState(PATROL_DIR).write("latest.json", rec)
        return 0
    rec["decisions"] = decisions
    exec_ok = __import__("os").environ.get("AGENT_STACK_PATROL_EXEC", "1") != "0"
    rows = execute(decisions, store, exec_ok=exec_ok)
    rec["executed"] = rows
    for r in rows:
        mark = "✓" if r["done"] else "·"
        print(f"  {mark} {r['action']} {r['topic'][:40]} — {r['note'][:80]}")
    PSTATE.JsonState(PATROL_DIR).write("latest.json", rec)
    PSTATE.JsonState(PATROL_DIR).write(f"patrol-{stamp}.json", rec)

    acted = [r for r in rows if r["action"] in ("retry", "intervene", "escalate")
             and r["done"]]
    if acted:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import notify
            body = "管理者巡检执行了 " + "、".join(
                f"{r['action']}({r['topic'][:28]})" for r in acted[:4])
            notify.send(body, event=f"patrol:{datetime.now():%Y%m%d}", dedupe_h=6)
        except SystemExit:
            raise
        except Exception as exc:  # noqa: swallow（通知失败不影响巡检本身）
            print(f"  (通知未发出: {type(exc).__name__})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
