"""父级上下文预算：把子 Unit 交付压成有界摘要 + 工件引用。

子交付报告本身可以很长，但父级真正需要的是"结论 + 可回查的引用"。
全量报告留在子节点 `phase3_aggregated/report.md`，进入父级上下文的只有
固定预算内的摘要与工件引用。预算是硬上限：先压摘要，仍超就逐步压元数据，
宁可少写几个字段，也不让上下文字符数随子节点数量线性膨胀。
"""
from __future__ import annotations

import json
import os

DEFAULT_MAX_CHARS = 2400
PER_CHILD_MAX = 500
GOAL_MAX = 120
ENV_MAX_CHARS = "AGENT_STACK_CHILD_CONTEXT_MAX_CHARS"


def _clip(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[:max(0, limit - 1)].rstrip() + "…"


def _shape(row: dict, goal_max: int, artifacts_max: int | None,
           files_max: int | None, models_max: int | None) -> dict:
    artifacts = list(row.get("artifacts") or [])
    files = list(row.get("deliverable_files") or [])
    models = list(row.get("producer_models") or [])
    if artifacts_max is not None:
        # 压缩态只留可回查的 URI 与类别；完整 sha256 在
        # child_deliverables.json 里，父级要校验时按 ref 取。
        artifacts = [{"uri": str(x.get("uri") or ""),
                      "kind": str(x.get("kind") or "")}
                     for x in artifacts[:artifacts_max]]
    return {
        "unit_id": str(row.get("unit_id") or ""),
        "goal": _clip(str(row.get("goal") or ""), goal_max),
        "summary": "",
        "artifacts": artifacts,
        "producer_models": models if models_max is None else models[:models_max],
        "deliverable_files": files if files_max is None else files[:files_max],
    }


def bounded_child_results(results: list[dict], *,
                          max_chars: int | None = None,
                          per_child_max: int = PER_CHILD_MAX) -> list[dict]:
    """返回可安全放进父级 prompt 的子交付摘要。

    保留每个子节点的身份与（预算内的）工件引用；只压缩 summary 和元数据。
    全量内容由调用方写到 `child_deliverables.json`，并在上下文中给出 ref。
    `max_chars` 缺省读 `AGENT_STACK_CHILD_CONTEXT_MAX_CHARS`，再缺省 2400。
    """
    if max_chars is None:
        try:
            max_chars = int(os.environ.get(ENV_MAX_CHARS, DEFAULT_MAX_CHARS))
        except (TypeError, ValueError):
            max_chars = DEFAULT_MAX_CHARS
    rows = [dict(x or {}) for x in (results or [])]
    if not rows:
        return []
    # 从完整元数据开始；超预算就逐级压：目标→工件/文件/模型数量→只留身份。
    stages = (
        (GOAL_MAX, None, None, None),
        (60, 1, 1, 1),
        (0, 1, 0, 1),
        (0, 1, 0, 0),
        (0, 0, 0, 0),
    )
    base: list[dict] = []
    base_len = 0
    for stage in stages:
        base = [_shape(row, *stage) for row in rows]
        base_len = len(json.dumps(base, ensure_ascii=False, sort_keys=True))
        if base_len <= int(max_chars):
            break
    remaining = max(0, int(max_chars) - base_len)
    share = min(int(per_child_max), remaining // len(rows)) if remaining else 0
    for row, out in zip(rows, base):
        out["summary"] = _clip(str(row.get("summary") or ""), max(0, share))
    return base


__all__ = ["DEFAULT_MAX_CHARS", "ENV_MAX_CHARS", "PER_CHILD_MAX",
           "bounded_child_results"]
