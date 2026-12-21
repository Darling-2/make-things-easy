"""Typed Unit 交接：把语义结论从自由文本报告提升为可调度数据。

父级整合真正需要的是决策、假设、风险、未决问题和证据引用，而不是
“完成 N 个任务”的计数。本模块只做确定性解析/归一化，不调用模型：
assembler 可在报告中写结构化小节，缺失时从结论/限制小节保守提取，
并明确标记来源，避免把推断冒充事实。
"""
from __future__ import annotations

import re

HANDOFF_SCHEMA = "unit_handoff_v1"
_FIELDS = {
    "decisions": ("决策", "decisions", "结论"),
    "assumptions": ("假设", "assumptions"),
    "risks": ("风险", "risks", "限制"),
    "open_questions": ("未决问题", "open questions", "open_questions"),
    "evidence_refs": ("证据", "evidence", "验证"),
}


def _clean_items(text: str, *, limit: int = 8, chars: int = 300) -> list[str]:
    items: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip().strip("-*•0123456789.、)） ").strip()
        if not line or line.startswith("#") or line.startswith("```"):
            continue
        line = line[:chars]
        if line not in items:
            items.append(line)
        if len(items) >= limit:
            break
    return items


def _sections(report: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current = ""
    for line in str(report or "").splitlines():
        match = re.match(r"^#{2,3}\s+(.+?)\s*$", line)
        if match:
            title = match.group(1).strip().lower()
            # 正式报告后附确定性证据清单，含重复的结论/限制标题；首个
            # 语义小节为准，后续同名模板不能覆盖 assembler 的决策。
            current = "" if title in sections and sections[title] else title
            sections.setdefault(title, [])
            continue
        if current:
            sections[current].append(line)
    return {key: "\n".join(value).strip() for key, value in sections.items()}


def build_handoff(report: str, *, manifest: list[dict] | None = None,
                  task_runs: dict | None = None) -> dict:
    """从报告/清单/任务运行记录构建有界 typed handoff。"""
    sections = _sections(report)
    handoff: dict[str, object] = {"schema": HANDOFF_SCHEMA}
    for field, aliases in _FIELDS.items():
        text = ""
        for alias in aliases:
            for title, body in sections.items():
                if alias.lower() in title and body:
                    text = body
                    break
            if text:
                break
        handoff[field] = _clean_items(text)
    deliverables = []
    for row in manifest or []:
        if not isinstance(row, dict):
            continue
        path = str(row.get("path") or "").strip()
        if path:
            try:
                size = int(row.get("bytes") or 0)
            except (TypeError, ValueError):
                size = 0
            deliverables.append({
                "path": path,
                "sha256": str(row.get("sha256") or "")[:64],
                "bytes": max(0, size),
                # snapshot 是内容与原路径不一致时的真实落点，丢掉它
                # 父级按 path 找文件会拿到另一份内容还不自知。
                "snapshot": str(row.get("snapshot") or "")[:300],
            })
    handoff["deliverables"] = deliverables[:24]
    verification = []
    for task_id, row in sorted((task_runs or {}).items()):
        if not isinstance(row, dict):
            continue
        verification.append({
            "task_id": str(task_id),
            "status": str(row.get("status") or "")[:40],
            "verify": str(row.get("verify") or "")[:300],
            "commit": str(row.get("commit") or "")[:64],
            # model/error 保真：谁产的、失败为什么，是父级整合与
            # 跨家族审查的输入，不能只剩 status 一个词。
            "model": str(row.get("model") or "")[:120],
            "error": str(row.get("error") or "")[:300],
        })
    handoff["verification"] = verification[:24]
    handoff["complete"] = bool(
        handoff["decisions"] and (handoff["deliverables"] or verification))
    return handoff
