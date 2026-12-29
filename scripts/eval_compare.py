#!/usr/bin/env python3
"""golden v2 并排对照 —— 同题重放 vs 原始账本的机械指标对比。

用法：
  python3 scripts/eval_compare.py <原topic> <重放topic> [--md]

只读账本、零模型调用。指标（对齐 eval_baseline 的口径）：
  · 总耗时（h）：created_at → updated_at
  · 轮数：meta.rounds 各阶段之和（infra_streak 除外，与 note_integrated 同口径）
  · 工作流：ok/total（succeeded 记 ok）
  · infra 事件：events.jsonl 里 infra 类行数（上游不可用/VERIFY_ENV/建 worktree）
  · 结局：终审通过 / 跳过续做 / failed…

v6.3 立的约：replay 闭环后与原账本并排，这是"系统变好/变坏"的第一份
可判定证据。重放未闭环时也能跑（标 in-flight），但结论要等终审。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.store.topic import TopicStore  # noqa: E402
from agent_stack.flow.engine_router import QUAD_ENGINE  # noqa: E402
from agent_stack.ports import state as PSTATE  # noqa: E402


def _rounds_total(raw) -> int:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, dict):
        return sum(int(v or 0) if isinstance(v, (int, float)) and not isinstance(v, bool)
                   else 0 for v in raw.values())
    return 0


def _quad_metrics(d: Path) -> tuple[int, int, int] | None:
    try:
        meta = PSTATE.JsonState(d).read("meta.json")
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 meta 按 legacy 口径）
        meta = None
    if str((meta or {}).get("engine_version") or "") != QUAD_ENGINE:
        return None
    ok = total = rounds = 0
    for path in sorted((d / "nodes").glob("*/unit.json")):
        try:
            data = PSTATE.JsonState(path.parent).read("unit.json")
        except Exception:  # noqa: BLE001  # noqa: swallow（单个坏节点跳过，其余仍统计）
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

_INFRA_RX = re.compile(
    r"上游不可用|HTTP 50[23]|\b429\b|VERIFY_ENV|rc=127|建 worktree|"
    r"无合并基线|index\.lock|基建", re.I)


def _ts(v: str) -> datetime | None:
    try:
        return datetime.strptime(str(v or ""), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def _read_meta(d: Path) -> dict:
    """读 topic meta；缺失/损坏时返回空 dict（指标留空）。"""
    try:
        return PSTATE.JsonState(d).read("meta.json") or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（meta 缺 = 指标留空）
        return {}


def _meta_rounds(meta: dict) -> int:
    """meta.rounds 各阶段之和（infra_streak 除外，与 note_integrated 同口径）。"""
    return sum(int(v) for k, v in (meta.get("rounds") or {}).items()
               if isinstance(v, (int, float)) and k != "infra_streak")


def _workstream_stats(store: TopicStore, name: str) -> tuple[int, int]:
    """legacy 工作流口径：(ok, total)；读不出时为 (0, 0)。"""
    try:
        wss = store.load_workstreams(name)
    except Exception:  # noqa: swallow（读不出工作流 = 0/0）
        return 0, 0
    return sum(1 for w in wss if w.ok), len(wss)


def _count_infra_events(d: Path) -> int:
    """统计 events.jsonl 里的 infra 类事件行数；无事件文件 = 0。"""
    try:
        lines = (d / "events.jsonl").read_text(
            encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（没有事件文件 = 0）
        return 0
    return sum(1 for ln in lines if ln.strip() and _INFRA_RX.search(ln))


def metrics(store: TopicStore, name: str) -> dict:
    t = next((x for x in store.list() if x.name == name), None)
    if t is None:
        return {"name": name, "missing": True}
    d = store.dir(name)
    meta = _read_meta(d)
    c, u = _ts(meta.get("created_at")), _ts(meta.get("updated_at"))
    hours = round((u - c).total_seconds() / 3600, 1) if c and u else None
    rounds = _meta_rounds(meta)
    ok = total = 0
    quad = _quad_metrics(d)
    if quad is not None:
        ok, total, rounds = quad
    else:
        ok, total = _workstream_stats(store, name)
    infra = _count_infra_events(d)
    return {"name": name, "phase": t.phase, "hours": hours, "rounds": rounds,
            "ws_ok": ok, "ws_total": total, "infra_events": infra,
            "closed_reason": str(meta.get("closed_reason") or "")[:80],
            "missing": False}


def _row(m: dict) -> str:
    if m.get("missing"):
        return f"| {m['name']} | （账本里不存在） | | | | |"
    return (f"| {m['name'][:52]} | {m.get('phase','')} | {m.get('hours','?')}h "
            f"| {m.get('rounds','?')} | {m.get('ws_ok','?')}/{m.get('ws_total','?')} "
            f"| {m.get('infra_events','?')} |")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("original")
    ap.add_argument("replay")
    ap.add_argument("--md", action="store_true", help="输出 markdown 表")
    a = ap.parse_args()
    store = TopicStore()
    o, r = metrics(store, a.original), metrics(store, a.replay)
    if a.md:
        print("| topic | 相位 | 耗时 | 轮数 | ws ok | infra 事件 |")
        print("|---|---|---|---|---|---|")
        print(_row(o))
        print(_row(r))
    else:
        print(json.dumps({"original": o, "replay": r}, ensure_ascii=False,
                         indent=1))
    if not o.get("missing") and not r.get("missing"):
        d_h = (r.get("hours") or 0) - (o.get("hours") or 0)
        d_r = (r.get("rounds") or 0) - (o.get("rounds") or 0)
        d_i = (r.get("infra_events") or 0) - (o.get("infra_events") or 0)
        print(f"\nΔ 重放-原始：耗时 {d_h:+.1f}h ｜ 轮数 {d_r:+d} ｜ "
              f"infra 事件 {d_i:+d}")
        if r.get("phase") not in ("closed",):
            print("⚠ 重放未闭环（%s）——以上是中途快照，结论等终审"
                  % r.get("phase"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
