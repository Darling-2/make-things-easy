"""阶段成本分账：从 attempts.jsonl 把 token 归入生成/验证/返工（只读派生，不编造）。"""
from __future__ import annotations

import json
from pathlib import Path

SCHEMA = "phase_cost_v1"
BUCKETS = ("generation", "verification", "rework", "other")
_GEN_KINDS = {"executor", "explorer", "implementer", "coder"}
_VERIFY_KINDS = {"checker", "verify", "judge", "reviewer", "auditor"}


def _bucket(row: dict) -> str:
    if row.get("rework"):
        return "rework"
    kind = str(row.get("kind") or "").strip().lower()
    if kind in _GEN_KINDS:
        return "generation"
    if kind in _VERIFY_KINDS:
        return "verification"
    return "other"


def _tokens(row: dict) -> tuple[int, bool]:
    total, seen = 0, False
    for key in ("tokens_in", "tokens_out", "tokens"):
        v = row.get(key)
        if isinstance(v, bool) or v is None:
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):  # noqa: swallow（脏 token 字段跳过，不因单行坏数据丢整本账）
            continue
        if n > 0:
            total += n
            seen = True
    return total, seen


def summarize(topic_dir) -> dict:
    """读 <topic_dir>/attempts.jsonl，按互斥桶汇总行数与 token；坏行跳过。"""
    root = Path(topic_dir)
    path = root / "attempts.jsonl"
    buckets = {b: {"rows": 0, "tokens": 0, "measured_rows": 0} for b in BUCKETS}
    bad_lines = 0
    if path.is_file():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:  # noqa: swallow（attempts 坏行跳过，成本报表不因一行坏数据崩）
                bad_lines += 1
                continue
            if not isinstance(row, dict):
                bad_lines += 1
                continue
            bucket = buckets[_bucket(row)]
            bucket["rows"] += 1
            tokens, seen = _tokens(row)
            bucket["tokens"] += tokens
            if seen:
                bucket["measured_rows"] += 1
    total = sum(buckets[b]["tokens"] for b in BUCKETS)
    measured = sum(buckets[b]["measured_rows"] for b in BUCKETS)
    verify = buckets["verification"]["tokens"]
    return {
        "schema": SCHEMA,
        "buckets": buckets,
        "total_tokens": total,
        "measured_rows": measured,
        "rows": sum(buckets[b]["rows"] for b in BUCKETS),
        "bad_lines": bad_lines,
        "verify_token_share": (verify / total) if total > 0 else None,
    }


def cop_summary(topic_dir) -> dict:
    """单 Topic CoP 核算：total_attempt_tokens 与 delivered_ok（对账行 completed 才算）。"""
    report = summarize(topic_dir)
    delivered_ok = False
    path = Path(topic_dir) / "attempts.jsonl"
    if path.is_file():
        for raw in path.read_text(encoding="utf-8",
                                   errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:  # noqa: swallow（坏行跳过，对账判定不受单行脏数据影响）
                continue
            if (isinstance(row, dict)
                    and row.get("record_kind") == "reconciliation"
                    and str(row.get("outcome") or "").strip().lower()
                    == "completed"):
                delivered_ok = True
                break
    return {"schema": "cop_summary_v1",
            "total_attempt_tokens": report["total_tokens"],
            "delivered_ok": delivered_ok}


def format_report(report: dict) -> str:
    rows = [(b, report["buckets"][b]) for b in BUCKETS]
    lines = ["阶段成本（token；0 且 measured_rows=0 表示未计量，不冒充 0 消耗）",
             f"{'bucket':12s} {'rows':>5s} {'tokens':>10s} {'measured':>8s}"]
    for name, row in rows:
        lines.append(f"{name:12s} {row['rows']:5d} {row['tokens']:10d} "
                     f"{row['measured_rows']:8d}")
    share = report.get("verify_token_share")
    lines.append(f"total_tokens={report['total_tokens']} "
                 f"verify_share={('%.2f' % share) if share is not None else 'null'} "
                 f"bad_lines={report['bad_lines']}")
    return "\n".join(lines)


__all__ = ["SCHEMA", "BUCKETS", "summarize", "cop_summary", "format_report"]
