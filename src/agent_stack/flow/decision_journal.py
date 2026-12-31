"""决策账本：从 Topic 事件账本只读派生人读的关键决策（DECISIONS.md / decisions.tsv）。

只取白名单事件与短字段，确定性排序；不调模型、不改任何状态。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

SCHEMA = "decision_journal_v1"
DECISIONS_MD = "DECISIONS.md"
DECISIONS_TSV = "decisions.tsv"

_MAX_DECISION = 200
_CHECK_GATES = {"C1", "C2", "E1", "C3", "C4", "F1"}
_KIND_ORDER = ("brief", "split", "check", "rework", "verify", "delivery",
               "holdout", "human")
_COLUMNS = ("time", "kind", "unit", "decision", "evidence_ref")


def _text(value) -> str:
    """任意值 → 单行短文本（不把容器/正文整段带出）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return ""


def _clip(text: str, limit: int = _MAX_DECISION) -> str:
    one = " ".join(str(text).split())
    if len(one) <= limit:
        return one
    return one[:limit - 1] + "…"


def _count(value) -> int:
    if isinstance(value, (list, tuple, dict)):
        return len(value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    return 0


def _ts(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
        except (OverflowError, OSError, ValueError):  # noqa: swallow（越界时间戳无法格式化，time 记空串）
            return ""
    return ""


def _bool(value) -> bool:
    return bool(value)


def _topic_decision(ev: dict) -> tuple[str, str] | None:
    name = str(ev.get("event") or "")
    if name == "topic.brief.created":
        return "brief", (f"建任务书：task_type={_text(ev.get('task_type'))}，"
                         f"交付物 {_count(ev.get('deliverables'))} 项")
    if name == "topic.holdout.degraded":
        return "holdout", (f"holdout 降级：count={_count(ev.get('count'))} "
                           f"reason={_text(ev.get('reason'))}")
    if name == "topic.resumed":
        return "human", (f"人工恢复：{_text(ev.get('from'))}→{_text(ev.get('to'))} "
                         f"by={_text(ev.get('by'))}")
    if name == "intervention.submitted":
        return "human", (f"人工介入提交：scope={_text(ev.get('scope'))} "
                         f"mode={_text(ev.get('mode'))} id={_text(ev.get('id'))}")
    if name == "intervention.applied":
        return "human", (f"人工指令生效：scope={_text(ev.get('scope'))} "
                         f"mode={_text(ev.get('mode'))}")
    if name == "intervention.delivered":
        return "human", f"人工介入送达/清零（{_count(ev.get('ids'))} 项）"
    return None


def _unit_decision(ev: dict) -> tuple[str, str] | None:
    name = str(ev.get("event") or "")
    if name == "unit.decomposition.shape":
        shape = f"拆分形状：{_text(ev.get('shape'))}"
        if ev.get("net_value") is not None:
            shape += f"（net_value={_text(ev.get('net_value'))}）"
        return "split", shape
    if name == "unit.candidates.scored":
        return "split", (f"C4 第二候选：winner_is_second="
                         f"{_text(_bool(ev.get('winner_is_second')))} "
                         f"margin={_text(ev.get('margin')) or 'null'}")
    if name == "check.F1.panel":
        return "check", (f"F1 面板：passed={_text(_bool(ev.get('passed')))} "
                         f"infra={_text(_bool(ev.get('infra')))} "
                         f"reason={_text(ev.get('reason'))}")
    if name.startswith("check.") and name != "check.F1.panel":
        gate = name.split(".", 1)[1]
        if gate not in _CHECK_GATES:
            return None
        verdict = "通过" if ev.get("passed") else "不通过"
        if ev.get("infra"):
            verdict += " (infra)"
        return "check", f"{gate} {verdict}"
    if name == "unit.checker.family_degraded":
        return "check", (f"单家族降级：{_text(ev.get('gate'))} 阈值 "
                         f"{_text(ev.get('confidence_threshold'))}")
    if name == "unit.rework.scheduled":
        targets = ev.get("targets")
        joined = ",".join(_text(x) for x in targets) \
            if isinstance(targets, (list, tuple)) else _text(targets)
        return "rework", f"打回：targets={joined}"
    if name == "unit.rework.convergence":
        return "rework", (f"返工收敛：prior={_text(ev.get('prior'))} "
                          f"fixed={_text(ev.get('fixed'))} "
                          f"persistent={_text(ev.get('persistent'))} "
                          f"new={_text(ev.get('new'))}")
    if name == "unit.rework.route_to":
        return "rework", (f"返工路由：{_text(ev.get('route_to'))} "
                          f"valid={_text(_bool(ev.get('valid')))}")
    if name == "unit.delivery.final_verify":
        holdout = ev.get("holdout_count", ev.get("holdout"))
        return "verify", (f"F1 前复验：ok={_text(_bool(ev.get('ok')))} "
                          f"commands={_count(ev.get('commands'))} "
                          f"holdout={_count(holdout)} "
                          f"env_failure={_text(_bool(ev.get('env_failure')))}")
    if name == "unit.delivery.scorecard":
        return "delivery", (f"评分卡：{_text(ev.get('status'))} "
                            f"分={_text(ev.get('score'))} "
                            f"failures={_count(ev.get('failures'))}")
    if name == "unit.intervention.paused":
        return "human", f"人工暂停：{_text(ev.get('request_id'))}"
    if name == "unit.intervention.resumed":
        by = ev.get("by", ev.get("who"))
        return "human", (f"人工恢复：by={_text(by)} "
                         f"replan={_text(_bool(ev.get('replan')))}")
    return None


def _read_jsonl(path: Path):
    """逐行产出 (1-based 行号, dict)；缺失/坏行/坏 JSON 跳过。"""
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（账本文件不存在/不可读时该目录无事件，决策账本按空处理）
        return
    for lineno, raw in enumerate(body.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:  # noqa: swallow（单行坏 JSON 跳过，其余事件仍要进决策账本）
            continue
        if isinstance(obj, dict):
            yield lineno, obj


def _collect_file(path: Path, prefix: str, unit: str, fn, rows: list) -> None:
    for lineno, ev in _read_jsonl(path):
        picked = fn(ev)
        if picked is None:
            continue
        kind, decision = picked
        rows.append({
            "time": _ts(ev.get("ts")),
            "kind": kind,
            "unit": unit,
            "decision": _clip(decision),
            "evidence_ref": f"{prefix}:{lineno}",
        })


def collect_rows(topic_dir) -> list[dict]:
    """读 Topic 账本与各 Unit 账本，产出白名单决策行，按 (time, evidence_ref) 排序。"""
    root = Path(topic_dir)
    rows: list[dict] = []
    _collect_file(root / "events.jsonl", "events.jsonl", "topic",
                  _topic_decision, rows)
    nodes = root / "nodes"
    if nodes.is_dir():
        for node in sorted(p for p in nodes.iterdir() if p.is_dir()):
            _collect_file(node / "events.jsonl",
                          f"nodes/{node.name}/events.jsonl", node.name,
                          _unit_decision, rows)
    rows.sort(key=lambda r: (r["time"], r["evidence_ref"]))
    return rows


def _flat(value, *, md: bool = False) -> str:
    text = " ".join(str(value).split())
    text = " ".join(text.replace("\t", " ").split())
    if md:
        text = text.replace("|", "\\|")
    return text


def render_tsv(rows: list[dict]) -> str:
    """渲染 decisions.tsv 文本；单元格内换行/tab 替换为空格。"""
    lines = ["\t".join(_COLUMNS)]
    for row in rows or []:
        lines.append("\t".join(_flat(row.get(col, ""))
                               for col in _COLUMNS))
    return "\n".join(lines) + "\n"


def _kind_counts(rows: list[dict]) -> str:
    counts: dict[str, int] = {}
    for row in rows or []:
        kind = str(row.get("kind") or "")
        counts[kind] = counts.get(kind, 0) + 1
    order = [k for k in _KIND_ORDER if k in counts]
    order += sorted(k for k in counts if k not in _KIND_ORDER)
    return " · ".join(f"{k}={counts[k]}" for k in order)


def render_markdown(rows: list[dict], *, topic: str = "") -> str:
    """渲染 DECISIONS.md 文本：标题、说明、kind 计数、表格或“暂无记录”。"""
    lines = [
        "# 决策账本",
        "",
        "由控制面账本只读派生；每行带 evidence_ref；不含对话正文。",
        "",
    ]
    if topic:
        lines.append(f"- Topic：{_flat(topic, md=True)}")
    if rows:
        lines.append(f"- 汇总：{_kind_counts(rows)}")
    lines.append("")
    if not rows:
        lines.append("（暂无记录）")
        lines.append("")
        return "\n".join(lines) + "\n"
    lines.append("| 时间 | 类型 | 单元 | 决策 | 证据 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for row in rows:
        cells = [_flat(row.get(col, ""), md=True)
                 for col in ("time", "kind", "unit", "decision",
                             "evidence_ref")]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return "\n".join(lines) + "\n"


def _atomic_text(path: Path, text: str) -> None:
    try:
        from agent_stack.store.jsonio import atomic_text
    except ImportError:  # noqa: swallow（独立运行无 agent_stack 包时退回直接写盘）
        path.write_text(text, encoding="utf-8")
        return
    atomic_text(path, text)


def write_journal(topic_dir, *, topic: str = "", out_dir=None) -> dict:
    """写 DECISIONS.md 与 decisions.tsv（UTF-8），返回行数与落盘路径。"""
    root = Path(topic_dir)
    rows = collect_rows(root)
    target = Path(out_dir) if out_dir is not None else root
    md_path = target / DECISIONS_MD
    tsv_path = target / DECISIONS_TSV
    _atomic_text(md_path, render_markdown(rows, topic=topic))
    _atomic_text(tsv_path, render_tsv(rows))
    return {"rows": len(rows), "md": str(md_path), "tsv": str(tsv_path)}


__all__ = ["SCHEMA", "DECISIONS_MD", "DECISIONS_TSV", "collect_rows",
           "render_tsv", "render_markdown", "write_journal"]
