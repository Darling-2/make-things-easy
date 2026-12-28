"""多候选计划评分的共享权重（plan_scoring 与 calibration 共用）。"""
from __future__ import annotations

# 未校准初值：经济学占主导，覆盖次之，其余为结构卫生项。
WEIGHTS = {
    "economics": 0.30,
    "coverage": 0.20,
    "write_disjoint": 0.15,
    "critical_path": 0.10,
    "estimate_fit": 0.10,
    "contract_completeness": 0.05,
    "evidence_coverage": 0.10,
}
