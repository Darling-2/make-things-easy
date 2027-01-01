"""多候选计划评分的共享权重（plan_scoring 与 calibration 共用）。"""
from __future__ import annotations

from agent_stack.flow.policy_ring import section_values

DEFAULTS = {
    "economics": 0.30,
    "coverage": 0.20,
    "write_disjoint": 0.15,
    "critical_path": 0.10,
    "estimate_fit": 0.10,
    "contract_completeness": 0.05,
    "evidence_coverage": 0.10,
}


def effective_weights() -> dict:
    """安全读取 Ring 1 生效的计划评分权重，缺省逐位一致回落 DEFAULTS。"""
    return section_values("plan_weights", DEFAULTS)


WEIGHTS = effective_weights()

__all__ = ["WEIGHTS", "DEFAULTS", "effective_weights"]
