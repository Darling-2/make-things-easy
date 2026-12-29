#!/usr/bin/env python3
"""交付质量基线：评估回归 harness 的第一块地基。

对标结论（2026-11-07）：agent-stack 缺的不是回放数据（events/sessions/reports
都在），是**消费这些数据的评测器**。本工具做第一步——只读账本，零模型额度，
把「系统交付质量到底怎么样」从印象变成可跟踪的数字：

1. 一次通过率：closed 里多少没进过 failed（retrial 没接手过）？
2. 交付效率：created→closed 的中位耗时、平均终审轮数
3. 质量构成：终审通过 vs 跳过续做（部分交付）的比例
4. 上游损耗：plan/assembly/execute 的 infra 事件占比（烧掉的重试）
5. golden 雏形：每条 closed 的 goal/判据数/工作流成败/耗时/结局 → 存
   eval/baseline-<日期>.json，回放评测器（下一步）直接消费这个文件。

用法：python3 scripts/eval_baseline.py [--json]
"""
from __future__ import annotations

import json
import os
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.store.topic import TopicStore          # noqa: E402
from agent_stack.flow.engine_router import QUAD_ENGINE  # noqa: E402
from agent_stack.ports import state as PSTATE           # noqa: E402

LIFE = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()) / "life"


def _rounds_total(raw) -> int:
    """rounds 兼容旧 int 与新 {gate:n} 字典两种形状。"""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, dict):
        return sum(int(v or 0) if isinstance(v, (int, float)) and not isinstance(v, bool)
                   else 0 for v in raw.values())
    return 0


def _quad_stats(d: Path) -> tuple[int, int, int] | None:
    """Quad topic 的 (ok, total, rounds)，来自活跃 nodes/*/unit.json。

    Quad 没有 legacy 的 workstreams/ledger.json；对 Quad 主题继续调用
    load_workstreams 会得到 0/0，把“读不到”伪装成“零工作流”。返回 None
    表示不是 Quad（调用方走旧账本口径）。
    """
    meta = None
    try:
        meta = PSTATE.JsonState(d).read("meta.json")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 meta 时按 legacy 口径处理）
        meta = None
    if str((meta or {}).get("engine_version") or "") != QUAD_ENGINE:
        return None
    ok = total = rounds = 0
    try:
        paths = sorted((d / "nodes").glob("*/unit.json"))
    except OSError:  # noqa: swallow（无 nodes 目录=零 Unit）
        paths = []
    for path in paths:
        try:
            data = PSTATE.JsonState(path.parent).read("unit.json")
        except Exception:  # noqa: BLE001  # noqa: swallow（单个坏节点文件跳过，其余仍统计）
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("control_state") or "") == "retired" or str(
                data.get("superseded_by") or ""):
            continue
        total += 1
        if str(data.get("phase") or "") == "COMPLETED":
            ok += 1
        rounds += _rounds_total(data.get("rounds"))
    return ok, total, rounds


def _events_of(name: str) -> list[dict]:
    """事件账走 StatePort 读（分层棘轮：账本 IO 不许直接 json.loads）。"""
    p = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
         / "topics" / name / "events.jsonl")
    if os.environ.get("AGENT_STACK_TOPICS"):
        p = Path(os.environ["AGENT_STACK_TOPICS"]) / name / "events.jsonl"
    from agent_stack.ports import state as PSTATE
    return PSTATE.JsonState(p.parent).read_lines(p.name)


def _hours_between(a: str, b: str) -> float | None:
    """两个 '%Y-%m-%d %H:%M:%S' 时间戳之间的小时数；解析不了给 None。"""
    try:
        ta = datetime.strptime(a, "%Y-%m-%d %H:%M:%S").timestamp()
        tb = datetime.strptime(b, "%Y-%m-%d %H:%M:%S").timestamp()
        return max(0.0, (tb - ta) / 3600.0)
    except (ValueError, TypeError):
        return None


def _new_gates() -> dict:
    return {"auto_retry": 0, "auto_retry_infra": 0, "noop_stop": 0,
            "verify_env": 0, "replan_topics": 0, "weak_verify": 0,
            "replan_zero_progress": 0, "review_rounds": 0,
            "review_new": 0, "review_persistent": 0, "review_fixed": 0,
            "review_drift_topics": 0}


def _collect_autonomy_gates(gates: dict) -> None:
    try:
        from agent_stack.ports import state as PSTATE
        for row in PSTATE.JsonState(LIFE).read_lines("autonomy.jsonl"):
            k = str(row.get("kind", ""))
            if k == "auto_retry":
                gates["auto_retry"] += 1
            elif k == "auto_retry_infra":
                gates["auto_retry_infra"] += 1
            elif k == "replan" and str(row.get("reason") or "") == "zero_progress":
                gates["replan_zero_progress"] += 1
    except Exception:  # noqa: BLE001  # noqa: swallow（自愈账读不到：该栏留 0）
        pass


def _baseline_golden(store: TopicStore, t, evs: list[dict],
                     retried: set) -> dict:
    kinds = [e.get("event", "") for e in evs]
    if "topic.retried" in kinds:
        retried.add(t.name)
    quad_stats = _quad_stats(store.dir(t.name))
    if quad_stats is not None:
        ok_n, total_n, quad_rounds = quad_stats
        rounds_n = quad_rounds
    else:
        wss = []
        try:
            wss = store.load_workstreams(t.name)
        except Exception:  # noqa: swallow（工作流账读不到：golden 行少 ws 统计，主字段仍在）
            pass
        ok_n = sum(1 for w in wss if w.state == "succeeded")
        total_n = len(wss)
        rounds_n = _rounds_total(t.rounds)
    hours = _hours_between(t.created_at or "", t.updated_at or "")
    return {
        "topic": t.name,
        "goal": str(t.goal or "")[:300],
        "ending": t.closed_reason or "",
        "first_pass": t.name not in retried,
        "hours": round(hours, 1) if hours is not None else None,
        "rounds": rounds_n,
        "ws_ok": ok_n, "ws_total": total_n,
        "events": len(evs),
    }


def _collect_closed_goldens(store: TopicStore, closed: list, gates: dict,
                            retried: set) -> tuple[list[dict], dict]:
    goldens: list[dict] = []
    infra = {"plan": 0, "assembly": 0, "execute": 0}
    for t in closed:
        evs = _events_of(t.name)
        kinds = [e.get("event", "") for e in evs]
        gates["weak_verify"] += kinds.count("verify.weak")
        for e in evs:
            ev_name = str(e.get("event", ""))
            if ev_name.endswith(".infra"):
                stage = ev_name.rsplit(".", 1)[0]
                infra[stage] = infra.get(stage, 0) + 1
        goldens.append(_baseline_golden(store, t, evs, retried))
    return goldens, infra


def _workstream_evidence_hits(wss_all: list) -> tuple[bool, bool]:
    """从工作流证据里识别「快速止损」与「verify 不可执行」两类命中。"""
    noop = any("快速止损" in str(w.evidence or "") for w in wss_all)
    verify_env = any(
        "VERIFY_ENV" in str(w.evidence or "")
        or "verify 命令不可执行" in str(w.evidence or "")
        for w in wss_all)
    return noop, verify_env


def _planning_replanned(t) -> bool:
    """planning 阶段轮数 >1 视为发生过重规划；rounds 形状异常时不算。"""
    try:
        return int((t.rounds or {}).get("planning", 0) or 0) > 1
    except (TypeError, ValueError):  # noqa: swallow（rounds 新旧混写）
        return False


def _collect_gate_hits(store: TopicStore, gates: dict) -> None:
    for t in store.list():
        if t.phase == "legacy":
            continue
        try:
            wss_all = store.load_workstreams(t.name)
        except Exception:  # noqa: BLE001  # noqa: swallow（账读不到：跳过该 topic）
            wss_all = []
        noop, verify_env = _workstream_evidence_hits(wss_all)
        if noop:
            gates["noop_stop"] += 1
        if verify_env:
            gates["verify_env"] += 1
        if _planning_replanned(t):
            gates["replan_topics"] += 1
        if _collect_review_drift(store, t.name, gates):
            gates["review_drift_topics"] += 1


def _collect_review_drift(store: TopicStore, name: str, gates: dict) -> bool:
    drift = False
    for e in _events_of(name):
        if not str(e.get("event", "")).endswith(".review"):
            continue
        for row in ((e.get("metrics") or {}).get("rounds") or []):
            try:
                gates["review_rounds"] += 1
                gates["review_new"] += int(row.get("new") or 0)
                gates["review_persistent"] += int(row.get("persistent") or 0)
                gates["review_fixed"] += int(row.get("fixed") or 0)
                if (int(row.get("new") or 0) > 0
                        and int(row.get("fixed") or 0) == 0):
                    drift = True
            except (TypeError, ValueError):  # noqa: swallow（坏指标行不聚合：该轮 new/fixed 计数少一行，收敛趋势统计不完整，但不影响交付判定）
                pass
    return drift


def _ratio(numer: int, denom: int) -> float | None:
    """比率保留三位；分母为 0（无样本）时给 None，而不是 0 或除零异常。"""
    return round(numer / denom, 3) if denom else None


def _recent_closed(closed: list, days: int = 7) -> list:
    """最近 N 天更新过的已闭环 topic（时间戳为字符串，按字典序比较）。"""
    cut = (datetime.now() - timedelta(days=days)).strftime(
        "%Y-%m-%d %H:%M:%S")
    return [t for t in closed if str(t.updated_at or "") >= cut]


def _baseline_metrics(closed: list, goldens: list[dict], infra: dict,
                      failed_now: int, live: int, gates: dict) -> dict:
    recent_closed = _recent_closed(closed)
    n = len(closed)
    recent_skip = sum(1 for t in recent_closed
                      if "跳过续做" in str(t.closed_reason or ""))
    hours = sorted(g["hours"] for g in goldens if g["hours"] is not None)
    return {
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "closed_total": n,
        "first_pass_rate": _ratio(
            sum(1 for g in goldens if g["first_pass"]), n),
        "skip_continue_rate": _ratio(
            sum(1 for g in goldens if "跳过续做" in str(g["ending"])), n),
        "median_hours": round(statistics.median(hours), 1) if hours else None,
        "median_rounds": statistics.median([g["rounds"] for g in goldens])
        if goldens else None,
        "infra_events": sum(infra.values()),
        "failed_now": failed_now, "live_now": live,
        "closed_recent": len(recent_closed),
        "skip_continue_recent": _ratio(recent_skip, len(recent_closed)),
        "gates": gates,
        "goldens": sorted(goldens, key=lambda g: g["hours"] or 0),
    }


def collect() -> dict:
    store = TopicStore()
    closed, failed_now, live = [], 0, 0
    for t in store.list():
        if t.phase == "legacy":
            continue
        if t.phase == "closed":
            closed.append(t)
        elif t.phase == "failed":
            failed_now += 1
        else:
            live += 1

    gates = _new_gates()
    _collect_autonomy_gates(gates)
    retried = set()
    goldens, infra = _collect_closed_goldens(store, closed, gates, retried)
    _collect_gate_hits(store, gates)
    return _baseline_metrics(closed, goldens, infra, failed_now, live, gates)


def main() -> int:
    base = collect()
    if "--json" in sys.argv:
        print(json.dumps(base, ensure_ascii=False, indent=2))
    else:
        print(f"交付质量基线（{base['at']}）")
        print(f"  已闭环 {base['closed_total']} ｜ 在跑 {base['live_now']} ｜ "
              f"failed {base['failed_now']}")
        print(f"  一次通过率 {base['first_pass_rate']} ｜ "
              f"跳过续做占 {base['skip_continue_rate']}")
        _scr = base.get("skip_continue_recent")
        print(f"  近 7 天闭环 {base.get('closed_recent', 0)} 个｜"
              f"其中跳过续做 "
              f"{('%.0f%%' % (_scr * 100)) if _scr is not None else '–'}"
              f"（流量口径）")
        print(f"  中位耗时 {base['median_hours']}h ｜ "
              f"中位轮数 {base['median_rounds']}")
        print(f"  上游 infra 事件（最近 closed 各自账本合计）"
              f" {base['infra_events']}")
        _g = base.get("gates") or {}
        print(f"  闸命中：自愈重试 {_g.get('auto_retry', 0)}"
              f"（其中 infra {_g.get('auto_retry_infra', 0)}）｜ "
              f"空转止损 {_g.get('noop_stop', 0)} ｜ "
              f"verify 环境 {_g.get('verify_env', 0)} ｜ "
              f"重规划 topic {_g.get('replan_topics', 0)} ｜ "
              f"弱验收 {_g.get('weak_verify', 0)} ｜ "
              f"零进展重规划 {_g.get('replan_zero_progress', 0)}")
        print(f"  评审收敛：{_g.get('review_rounds', 0)} 轮｜"
              f"修复 {_g.get('review_fixed', 0)} / 持续 "
              f"{_g.get('review_persistent', 0)} / 新增 "
              f"{_g.get('review_new', 0)}｜漂移 topic "
              f"{_g.get('review_drift_topics', 0)}")
        slow = base["goldens"][-1] if base["goldens"] else None
        if slow:
            _h = round(slow["hours"], 1) if slow["hours"] is not None else "?"
            print(f"  最慢一单：{slow['topic'][:40]}（{_h}h，"
                  f"ws {slow['ws_ok']}/{slow['ws_total']}）")
    out = LIFE / "eval"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"baseline-{datetime.now().strftime('%Y%m%d')}.json").write_text(
        json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
