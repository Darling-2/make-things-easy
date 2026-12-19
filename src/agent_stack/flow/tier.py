"""任务分级（T0/T1/T2）——调度参数的确定性判定。

原住 `scripts/pipeline.py`（经典管道）；自治落地改走 Quad intake 后
pipeline 删除，分级判据迁到这里，`life.run_project` 与后续调用方共用
同一份。判据只用目标文本，不看模型——分级是调度参数，不能让 agent
自己声明（否则每个任务都会自称 T0 来省审计）。
"""

from __future__ import annotations

TIER_HINT = {
    "T0": ("改一行", "加注释", "改个错别字", "格式化", "rename"),
    "T2": ("多个文件", "重构", "流水线", "拆分", "迁移", "新增模块", "端到端"),
}

TIERS = ("T0", "T1", "T2")


def decide_tier(goal: str, explicit: str = "") -> tuple[str, str]:
    """T0/T1/T2 判定。**外部可显式指定；模糊默认 T1**（规格要求）。"""
    if explicit in TIERS:
        return explicit, "外部显式指定"
    g = goal or ""
    for kws in TIER_HINT["T2"]:
        if kws in g:
            return "T2", f"含「{kws}」→ 多文件/结构性改动"
    for kws in TIER_HINT["T0"]:
        if kws in g:
            return "T0", f"含「{kws}」→ 单点小改"
    return "T1", "无明确线索，默认 T1"


__all__ = ["TIER_HINT", "TIERS", "decide_tier"]
