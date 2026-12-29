"""Typed Unit 交接：把语义结论从自由文本报告提升为可调度数据。

父级整合真正需要的是决策、假设、风险、未决问题和证据引用，而不是
“完成 N 个任务”的计数。本模块只做确定性解析/归一化，不调用模型：
assembler 可在报告中写结构化小节，缺失时从结论/限制小节保守提取，
并明确标记来源，避免把推断冒充事实。

协议层接线（swarm 复用第四批）：``build_handoff`` 附加产出
``payload`` 键——``agents/handoff_filter.HandoffPayload`` 的 dict 形状，
供父级整合按 input_filter 策略裁剪上下文（见 ``parent_context``）。
既有字段语义不变，payload 只是同一份语义结论的协议层投影。
"""
from __future__ import annotations

import os
import re

from agent_stack.agents.handoff_filter import (
    FilterPolicy, HandoffPayload, filter_handoff)

#: 父级整合 prompt 使用裁剪 context 的开关。默认开：父级 summary
#: 是裁剪渲染文本（decisions/risks 优先保留）并带 dropped/truncated
#: 留痕，而不是报告前 500 字；显式 0/false/off/no 才关，关时回退
#: 报告头截断（旧行为，仅作逃生舱）。
ENV_HANDOFF_FILTER = "AGENT_STACK_HANDOFF_FILTER"
#: 裁剪预算字符数（可选覆盖，非法值回退默认并在留痕里注明口径）。
ENV_HANDOFF_FILTER_BUDGET = "AGENT_STACK_HANDOFF_FILTER_BUDGET"

HANDOFF_SCHEMA = "unit_handoff_v1"
_FIELDS = {
    "decisions": ("决策", "decisions", "结论"),
    "assumptions": ("假设", "assumptions"),
    "risks": ("风险", "risks", "限制"),
    "open_questions": ("未决问题", "open questions", "open_questions"),
    "evidence_refs": ("证据", "evidence", "验证"),
}


def _clean_items_traced(text: str, *, limit: int = 8,
                        chars: int = 300) -> tuple[list[str], dict]:
    """抽取条目 + 截断留痕：超条数/超长/重复都不静默消失。

    返回 (items, trace)；trace 只在真有损失时非空，含 dropped
    （超 limit 未收条数）、duplicates、truncated_items/truncated_chars。
    单条超长保留头部并加截断标记，父级能看出这条不完整。
    """
    items: list[str] = []
    dropped = duplicates = truncated_items = truncated_chars = 0
    for raw in str(text or "").splitlines():
        # 只剥行首的 bullet/编号：旧 strip(字符集) 会把行尾数字
        # 一起剥掉（"风险1"→"风险"），不同条目被误判重复丢弃。
        line = re.sub(r"^[-*•]\s*", "", raw.strip())
        line = re.sub(r"^\d+[.、)）]\s*", "", line).strip()
        if not line or line.startswith("#") or line.startswith("```"):
            continue
        if len(line) > chars:
            truncated_items += 1
            truncated_chars += len(line) - chars
            line = line[:chars] + "…[截断]"
        if line in items:
            duplicates += 1
            continue
        if len(items) >= limit:
            dropped += 1
            continue
        items.append(line)
    trace: dict = {}
    if dropped:
        trace["dropped"] = dropped
    if duplicates:
        trace["duplicates"] = duplicates
    if truncated_items:
        trace["truncated_items"] = truncated_items
        trace["truncated_chars"] = truncated_chars
    return items, trace


def _clean_items(text: str, *, limit: int = 8, chars: int = 300) -> list[str]:
    return _clean_items_traced(text, limit=limit, chars=chars)[0]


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


def build_payload(handoff: dict, *, from_unit: str = "",
                  to_unit: str = "", summary: str = "") -> dict:
    """把 typed handoff 投影成协议层 HandoffPayload 的 dict 形状。

    outcome 口径：handoff ``complete`` 为真 → ``succeeded``，否则
    ``in_progress``（不冒充完成）；files_modified 取 deliverables 路径；
    其余语义字段同名直传。task/dispatch 双 ID 在 Unit 交接面不存在，
    留空——这不是 worker_done 完成信号，不伪造幂等键。
    """
    handoff = handoff or {}
    payload = HandoffPayload(
        from_unit=str(from_unit or ""),
        to_unit=str(to_unit or ""),
        outcome="succeeded" if handoff.get("complete") else "in_progress",
        summary=str(summary or ""),
        files_modified=tuple(
            str(row.get("path") or "") for row in handoff.get("deliverables") or []
            if isinstance(row, dict) and str(row.get("path") or "").strip()),
        decisions=tuple(handoff.get("decisions") or ()),
        risks=tuple(handoff.get("risks") or ()),
        open_questions=tuple(handoff.get("open_questions") or ()),
        assumptions=tuple(handoff.get("assumptions") or ()),
        evidence_refs=tuple(handoff.get("evidence_refs") or ()),
    )
    return payload.to_dict()


def handoff_filter_enabled() -> bool:
    """父级裁剪开关：默认开，仅显式 0/false/off/no 才关。

    裁剪带 dropped/truncated 留痕且 decisions/risks 优先保留，
    默认开不会静默丢信息；关掉反而回到报告前 500 字硬截断。
    写错词按默认开处理——笔误不能悄悄把保真通道关掉。
    """
    return os.environ.get(ENV_HANDOFF_FILTER, "").strip().lower() not in (
        "0", "false", "off", "no")


def parent_context(handoff: dict, *, from_unit: str = "",
                   to_unit: str = "", summary: str = "",
                   budget_chars: int | None = None) -> tuple[str, dict]:
    """父级整合用的裁剪 context + 留痕 dict。

    调用方只在 ``handoff_filter_enabled()`` 时用它替换/补充全量内嵌；
    留痕含 dropped/truncated/over_budget/字符数，裁了什么可审计。
    budget 缺省读环境变量，再缺省用 FilterPolicy 默认。
    """
    if budget_chars is None:
        raw = os.environ.get(ENV_HANDOFF_FILTER_BUDGET, "").strip()
        try:
            budget_chars = int(raw) if raw else FilterPolicy().budget_chars
        except ValueError:
            budget_chars = FilterPolicy().budget_chars
    raw_payload = (handoff or {}).get("payload")
    if isinstance(raw_payload, dict) and raw_payload:
        payload = HandoffPayload.from_dict(raw_payload)
        # 调用方给了更准的身份/摘要时覆盖投影里的空位，不覆盖已有事实。
        if from_unit and not payload.from_unit:
            payload = HandoffPayload(**{**payload.__dict__,
                                        "from_unit": from_unit})
        if to_unit and not payload.to_unit:
            payload = HandoffPayload(**{**payload.__dict__, "to_unit": to_unit})
        if summary and not payload.summary:
            payload = HandoffPayload(**{**payload.__dict__, "summary": summary})
    else:
        payload = HandoffPayload.from_dict(build_payload(
            handoff, from_unit=from_unit, to_unit=to_unit, summary=summary))
    filtered = filter_handoff(
        payload, FilterPolicy(budget_chars=max(1, int(budget_chars))))
    trace = {
        "dropped": list(filtered.dropped),
        "truncated": list(filtered.truncated),
        "original_chars": filtered.original_chars,
        "rendered_chars": filtered.rendered_chars,
        "over_budget": filtered.over_budget,
        "budget_chars": max(1, int(budget_chars)),
    }
    return filtered.context, trace


def _handoff_fields(sections: dict) -> tuple[dict[str, object],
                                             dict[str, dict]]:
    fields: dict[str, object] = {}
    truncation: dict[str, dict] = {}
    for field, aliases in _FIELDS.items():
        text = ""
        for alias in aliases:
            for title, body in sections.items():
                if alias.lower() in title and body:
                    text = body
                    break
            if text:
                break
        items, trace = _clean_items_traced(text)
        fields[field] = items
        if trace:
            truncation[field] = trace
    return fields, truncation


def _handoff_deliverables(manifest: list[dict] | None) -> list[dict]:
    deliverables = []
    for row in manifest or []:
        if not isinstance(row, dict):
            continue
        path = str(row.get("path") or "").strip()
        if not path:
            continue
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
    return deliverables


def _handoff_verification(task_runs: dict | None) -> list[dict]:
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
    return verification


def _handoff_integrity(deliverables: list[dict]) -> tuple[int, list[str]]:
    fingerprint_missing = 0
    integrity_errors: list[str] = []
    for row in deliverables:
        sha = str(row.get("sha256") or "")
        if not sha:
            fingerprint_missing += 1
        elif not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
            integrity_errors.append(
                f"invalid_artifact_fingerprint:{row.get('path') or '?'}")
    return fingerprint_missing, integrity_errors


def _handoff_incomplete(handoff: dict, integrity_errors: list[str]) -> list[str]:
    incomplete: list[str] = []
    if not handoff["decisions"]:
        incomplete.append("missing_decisions")
    if not (handoff["deliverables"] or handoff["verification"]):
        incomplete.append("missing_deliverables_or_verification")
    if not handoff["risks"]:
        incomplete.append("missing_risks")
    if not handoff["open_questions"]:
        incomplete.append("missing_open_questions")
    incomplete.extend(integrity_errors)
    return incomplete


def build_handoff(report: str, *, manifest: list[dict] | None = None,
                  task_runs: dict | None = None,
                  from_unit: str = "", to_unit: str = "") -> dict:
    """从报告/清单/任务运行记录构建有界 typed handoff。

    附加 ``payload`` 键（协议层投影，见 build_payload）；既有字段
    语义与形状不变。
    """
    sections = _sections(report)
    fields, truncation = _handoff_fields(sections)
    handoff: dict[str, object] = {"schema": HANDOFF_SCHEMA, **fields}
    deliverables = _handoff_deliverables(manifest)
    if len(deliverables) > 24:
        truncation["deliverables"] = {"dropped": len(deliverables) - 24}
    handoff["deliverables"] = deliverables[:24]
    fingerprint_missing, integrity_errors = _handoff_integrity(
        handoff["deliverables"])
    if fingerprint_missing:
        handoff["fingerprint_missing"] = fingerprint_missing
    if integrity_errors:
        handoff["integrity_errors"] = integrity_errors
    verification = _handoff_verification(task_runs)
    if len(verification) > 24:
        truncation["verification"] = {"dropped": len(verification) - 24}
    handoff["verification"] = verification[:24]
    if truncation:
        handoff["truncation"] = truncation
    # complete 更严：decisions + 交付/验证证据之外，risks 与
    # open_questions 必须显式出现（没有就写“无”，assembler 提示
    # 已如此要求）；缺失或指纹坏都标 incomplete_reasons，
    # outcome 随之 in_progress，不把没交代风险的交接冒充完成。
    incomplete = _handoff_incomplete(handoff, integrity_errors)
    handoff["complete"] = not incomplete
    if incomplete:
        handoff["incomplete_reasons"] = incomplete
        handoff["incomplete_reason"] = ";".join(incomplete)
    handoff["payload"] = build_payload(
        handoff, from_unit=from_unit, to_unit=to_unit)
    return handoff
