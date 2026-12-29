"""能力账本聚合报告：分散账本 → 一份只读 markdown。

此前能力信号散在六处：attempt 账本（计量/verify_tier）、
calibration 对账（预测 vs 实际）、decomposition review
（证据覆盖分桶）、partial_delivery（恢复建议/override）、
unit 事件（收敛状态变化）、每成功成本。单看任一处都回答
不了“系统是否在变强、强在哪、弱在哪”。

本模块只聚合不另造口径：对账/分桶复用 calibration 纯函数，
attempt 汇总复用 attempt_ledger.summarize，恢复采纳按
recovery_policy.PATH_DISPOSITION 判定。无数据显式标注
（n=0 / —），永不编造数值；只读，不写任何账本。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.flow import calibration as CAL
from agent_stack.flow.attempt_ledger import read_attempts, summarize
from agent_stack.flow.recovery_policy import PATH_DISPOSITION

__all__ = ["collect_topic", "build_report", "render_report"]


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（坏文件跳过，报告标注缺失不崩）
        return None


def _read_jsonl(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:  # noqa: swallow（账本不存在=无事件，不伪造）
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行跳过保留其余）
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def collect_topic(topic_dir) -> dict:
    """读一个 topic 目录的全部能力账本（只读）。"""
    root = Path(topic_dir)
    partials, events = [], []
    nodes = root / "nodes"
    if nodes.is_dir():
        for path in sorted(nodes.glob("*/partial_delivery.json")):
            data = _read_json(path)
            if isinstance(data, dict):
                partials.append(data)
        for path in sorted(nodes.glob("*/events.jsonl")):
            events.extend(_read_jsonl(path))
    events.extend(_read_jsonl(root / "events.jsonl"))
    return {"topic_dir": str(root), "attempts": read_attempts(root),
            "partials": partials, "events": events}


def _verify_tier_stats(rows: list[dict]) -> dict:
    """按 verify_tier 分组返工率/成功率（attempt 行，排除对账行）。"""
    groups: dict[str, dict] = {}
    for row in rows or []:
        if not isinstance(row, dict) \
                or row.get("record_kind") == "reconciliation":
            continue
        tier = str(row.get("verify_tier") or "unknown")
        g = groups.setdefault(tier, {"n": 0, "rework": 0, "success": 0})
        g["n"] += 1
        g["rework"] += int(bool(row.get("rework")))
        g["success"] += int(
            bool(row.get("verify_ok"))
            or str(row.get("verdict") or "").lower()
            in {"pass", "accept"})
    for g in groups.values():
        g["rework_rate"] = round(g["rework"] / g["n"], 4) if g["n"] else None
        g["success_rate"] = round(g["success"] / g["n"], 4) \
            if g["n"] else None
    return groups


def _recovery_stats(partials: list[dict]) -> dict:
    """恢复建议采纳率：disposition 与建议路径一致=采纳。

    无 disposition=待决（不计入采纳率分母）；有 override 记录
    或 disposition 与建议映射不一致=推翻。无建议的行单列。
    """
    total = adopted = overridden = pending = no_rec = 0
    by_path: dict[str, dict] = {}
    for partial in partials or []:
        for row in (partial.get("failed") or []):
            if not isinstance(row, dict):
                continue
            total += 1
            rec = row.get("recovery_recommendation") or {}
            path = str(rec.get("path") or "")
            disposition = str(row.get("disposition") or "")
            if not path:
                no_rec += 1
                continue
            bucket = by_path.setdefault(
                path, {"n": 0, "adopted": 0, "overridden": 0,
                       "pending": 0})
            bucket["n"] += 1
            if not disposition:
                pending += 1
                bucket["pending"] += 1
            elif row.get("recovery_override") or (
                    PATH_DISPOSITION.get(path)
                    and disposition != PATH_DISPOSITION[path]):
                overridden += 1
                bucket["overridden"] += 1
            else:
                adopted += 1
                bucket["adopted"] += 1
    decided = adopted + overridden
    return {"total_failed": total, "adopted": adopted,
            "overridden": overridden, "pending": pending,
            "no_recommendation": no_rec,
            "adoption_rate": round(adopted / decided, 4)
            if decided else None,
            "by_path": by_path}


def _convergence_history(events: list[dict]) -> list[dict]:
    """收敛状态变化序列（unit.budget.convergence 事件，按 ts 序）。"""
    rows = [e for e in (events or [])
            if isinstance(e, dict)
            and e.get("event") == "unit.budget.convergence"]
    rows.sort(key=lambda e: str(e.get("ts") or ""))
    return [{"ts": e.get("ts"), "from": e.get("from"),
             "to": e.get("to"), "ratio": e.get("ratio")}
            for e in rows]


def _cost_trend(rows: list[dict], *, window: int = 5) -> dict:
    """每成功成本趋势：对账行按账本序滑动窗口 tokens/success。

    窗口内无成功或 actual_tokens 全未知 → None（不编造）。
    """
    items = [r for r in (rows or []) if isinstance(r, dict)
             and r.get("record_kind") == "reconciliation"]
    points = []
    for i in range(len(items)):
        chunk = items[max(0, i - window + 1):i + 1]
        ok = sum(1 for r in chunk if r.get("outcome") == "completed")
        known = [float(r["actual_tokens"]) for r in chunk
                 if isinstance(r.get("actual_tokens"), (int, float))
                 and float(r["actual_tokens"]) > 0]
        points.append(round(sum(known) / ok, 1)
                      if ok and known else None)
    known_points = [p for p in points if p is not None]
    return {"n": len(items), "window": window, "points": points,
            "latest": known_points[-1] if known_points else None,
            "first": known_points[0] if known_points else None}


def build_report(topics: list[dict], *, min_n: int = CAL.MIN_N) -> dict:
    """聚合多 topic 账本为一份能力报告 dict（纯函数，只读）。"""
    attempts: list[dict] = []
    partials: list[dict] = []
    events: list[dict] = []
    for topic in topics or []:
        attempts.extend(topic.get("attempts") or [])
        partials.extend(topic.get("partials") or [])
        events.extend(topic.get("events") or [])
    return {
        "topics": [t.get("topic_dir") for t in (topics or [])],
        "attempt_rows": len(attempts),
        "attempt_summary": summarize(attempts),
        "reconciliation": CAL.reconciliation_summary(
            attempts, min_n=min_n),
        "decomposition": CAL.decomposition_review(
            attempts, min_n=min_n),
        "verify_tier": _verify_tier_stats(attempts),
        "recovery": _recovery_stats(partials),
        "convergence_history": _convergence_history(events),
        "cost_trend": _cost_trend(attempts),
    }


def _fmt(value) -> str:
    return "—" if value is None else str(value)


def _reconciliation_section(rec: dict) -> list[str]:
    """拆分预测 vs 实际对账表；无 shape 时给空记录行。"""
    lines = ["## 拆分预测 vs 实际（对账）", "",
             f"对账样本 total={rec.get('total', 0)}"
             f"（门槛 {rec.get('min_n')}）；{rec.get('note', '')}",
             "", "| shape | n | 成功率 | estimate_ratio "
             "| score↔成功 | net↔成功 | 每成功 tokens |",
             "|---|---|---|---|---|---|---|"]
    if rec.get("shapes"):
        for shape, st in rec["shapes"].items():
            lines.append(
                f"| {shape} | {st['n']} | {_fmt(st['success_rate'])} "
                f"| {_fmt(st['mean_estimate_ratio'])} "
                f"| {_fmt(st['score_success_corr'])} "
                f"| {_fmt(st['net_success_corr'])} "
                f"| {_fmt(st['tokens_per_success'])} |")
    else:
        lines.append("| —（无对账记录） | 0 | — | — | — | — | — |")
    return lines


def _evidence_section(dec: dict) -> list[str]:
    """证据覆盖分桶表与 coverage↔成功相关系数。"""
    lines = ["", "## 证据覆盖分布（预测覆盖分桶）", "",
            "| 桶 | n | 成功率 | 平均返工 | 每成功 tokens |",
            "|---|---|---|---|---|"]
    for name, st in (dec.get("by_evidence_coverage") or {}).items():
        lines.append(
            f"| {name} | {st['n']} | {_fmt(st['success_rate'])} "
            f"| {_fmt(st['mean_rework_rounds'])} "
            f"| {_fmt(st['tokens_per_success'])} |")
    corr = (dec.get("correlations") or {}).get("coverage_success")
    lines += ["", f"coverage↔成功相关：{_fmt(corr)}"
              "（样本不足为 —，不编造）", ""]
    return lines


def _verify_tier_section(report: dict) -> list[str]:
    """验证 tier 返工率表；无 attempt 时给空记录行。"""
    lines = ["## 验证 tier 返工率", "",
             "| tier | n | 返工率 | 成功率 |", "|---|---|---|---|"]
    if report.get("verify_tier"):
        for tier, st in sorted(report["verify_tier"].items()):
            lines.append(
                f"| {tier} | {st['n']} | {_fmt(st['rework_rate'])} "
                f"| {_fmt(st['success_rate'])} |")
    else:
        lines.append("| —（无 attempt 记录） | 0 | — | — |")
    return lines


def _recovery_section(recov: dict) -> list[str]:
    """恢复建议采纳率汇总；有 by_path 时追加路径明细表。"""
    lines = ["", "## 恢复建议采纳率", "",
             f"失败行 {recov.get('total_failed', 0)}：采纳 "
             f"{recov.get('adopted', 0)} / 推翻 "
             f"{recov.get('overridden', 0)} / 待决 "
             f"{recov.get('pending', 0)} / 无建议 "
             f"{recov.get('no_recommendation', 0)}；采纳率 "
             f"{_fmt(recov.get('adoption_rate'))}"
             "（待决不计入分母）", ""]
    if recov.get("by_path"):
        lines += ["| 建议路径 | n | 采纳 | 推翻 | 待决 |",
                  "|---|---|---|---|---|"]
        for path, st in sorted(recov["by_path"].items()):
            lines.append(
                f"| {path} | {st['n']} | {st['adopted']} "
                f"| {st['overridden']} | {st['pending']} |")
        lines.append("")
    return lines


def _history_section(history: list) -> list[str]:
    """收敛状态变化历史；无记录时给占位说明。"""
    lines = ["## 收敛状态历史", ""]
    if history:
        for e in history:
            lines.append(f"- {_fmt(e.get('ts'))}: "
                         f"{_fmt(e.get('from'))} → {_fmt(e.get('to'))}"
                         f"（ratio={_fmt(e.get('ratio'))}）")
    else:
        lines.append("- 无收敛状态变化记录")
    return lines


def _cost_trend_section(trend: dict) -> list[str]:
    """每成功成本滑动窗口趋势与可选序列点。"""
    lines = ["", "## 每成功成本趋势", "",
             f"对账行 {trend.get('n', 0)}，滑动窗口 "
             f"{trend.get('window')}：首个可算 "
             f"{_fmt(trend.get('first'))} → 最新 "
             f"{_fmt(trend.get('latest'))} tokens/success"
             "（窗口无成功/用量未知为 —）", ""]
    points = trend.get("points") or []
    if points:
        lines.append("序列：" + ", ".join(_fmt(p) for p in points))
    return lines


def render_report(report: dict) -> str:
    """markdown 渲染：无数据写 —/无记录，不写 0 冒充。"""
    lines = ["# 能力账本报告", "",
             f"topic 数 {len(report.get('topics') or [])}，"
             f"attempt 行 {report.get('attempt_rows', 0)}"
             "（只读聚合，口径复用 calibration/attempt_ledger）",
             ""]
    lines += _reconciliation_section(report.get("reconciliation") or {})
    lines += _evidence_section(report.get("decomposition") or {})
    lines += _verify_tier_section(report)
    lines += _recovery_section(report.get("recovery") or {})
    lines += _history_section(report.get("convergence_history") or [])
    lines += _cost_trend_section(report.get("cost_trend") or {})
    return "\n".join(lines) + "\n"
