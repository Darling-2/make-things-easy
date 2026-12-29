"""失败恢复策略分级：确定性建议路径，不再全靠模型临场选。

现状恢复手段齐全（定向返工 / replaces 换策略重试 / partial
降级处置 / prune 剪枝 / 升级人工），但失败时选哪条靠父级
模型或人工临场判断：同类失败处置不一致，预算将尽时还开新
重试、证据薄弱时还局部返工，都是能力上限的漏损。本模块把
选择收敛成纯函数策略：

输入：失败分类（verify/checker/infra/budget/unknown）×
剩余预算比 × 证据覆盖 × 已尝试轮次 × 是否有健康兄弟。
输出：建议路径 + 理由 + 置信口径。建议落 partial 账本与
事件；父级可推翻，但推翻须落 override 记录可对账——策略
是默认路径不是硬闸，硬拦仍归 scorecard 处置完整性。

规则要点：
- infra 不是产物失败：不烧返工，建议等待/重试同策略，
  反复 infra 才升级人工；
- 预算将尽（剩余 <15%）不开新重试：有健康兄弟降级交付，
  无兄弟升级人工（不静默剪掉唯一分支）；
- verify 失败 + 证据覆盖高 = 局部问题，定向返工；
  证据覆盖低 = 分解本身没接地，换策略重试（replaces）；
- checker 连续 reject ≥2 轮 = 同策略打转，换策略；
- 分类/预算/覆盖未知时不编造：走保守默认并标 unknown。
阈值未用真实账本校准，对账可按建议 vs 实际处置分组。
"""
from __future__ import annotations

PATHS = ("local_rework", "retry_replace", "degrade", "prune",
         "wait_infra", "escalate_human")

# 建议路径 → partial disposition 对应值（推翻判定用）。
PATH_DISPOSITION = {
    "degrade": "degraded", "prune": "pruned",
    "retry_replace": "replaced_by",
}

_BUDGET_LOW = 0.15
_COVERAGE_HIGH = 0.6
_COVERAGE_LOW = 0.3


def classify_failure(reason: str = "", checks: dict | None = None) -> str:
    """失败分类：只看明示文本/闸门 verdict，不做语义猜测。"""
    text = str(reason or "")
    low = text.lower()
    if any(k in low for k in ("infra", "沙箱", "sandbox", "rc=127",
                              "环境失败", "gateway", "网关")):
        return "infra"
    if any(k in low for k in ("预算", "budget", "配额", "quota",
                              "exceeded", "上限")):
        return "budget"
    if any(k in low for k in ("verify", "验收未通过", "客观验收",
                              "missing", "rc=1")):
        return "verify"
    if isinstance(checks, dict):
        for gate in ("E1", "F1", "C3", "C2"):
            row = checks.get(gate)
            if isinstance(row, dict) and row.get("verdict") == "reject":
                return "checker"
    if "reject" in low or "未过" in text or "审查" in text:
        return "checker"
    return "unknown"


def _ratio(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return max(0.0, min(1.0, v))


def _budget_low(cls: str, remaining) -> bool:
    return cls == "budget" or (remaining is not None
                               and remaining < _BUDGET_LOW)


def _unknown_choice(has_completed_siblings: bool) -> tuple[str, str]:
    if has_completed_siblings:
        return ("local_rework",
                "失败分类未知，保守默认：有健康兄弟先局部返工")
    return ("escalate_human",
            "失败分类未知，保守默认：无健康兄弟升级人工")


def _choose_recovery(cls: str, remaining, coverage, attempts: int,
                     has_completed_siblings: bool,
                     infra_streak: int) -> tuple[str, str]:
    """按固定优先级返回 (建议路径, 理由)。

    规则顺序与原 recommend 内联分支一致：infra → 预算 → checker 打转 →
    verify 证据薄弱 → 局部返工 → 未知保守默认。
    """
    if cls == "infra":
        if infra_streak >= 3:
            return ("escalate_human",
                    f"infra 连发 {infra_streak} 次，环境问题升级人工")
        return ("wait_infra",
                "infra 不是产物失败，不烧返工轮次，等待恢复后同策略重试")
    if _budget_low(cls, remaining):
        if has_completed_siblings:
            return ("degrade",
                    "预算将尽且有健康兄弟完成，降级交付保已完成部分")
        return ("escalate_human",
                "预算将尽且无健康兄弟，不静默剪唯一分支，升级人工决策")
    if cls == "checker" and attempts >= 2:
        return ("retry_replace",
                f"checker 已 reject {attempts} 轮，同策略打转，换策略重试")
    if cls == "verify" and coverage is not None \
            and coverage < _COVERAGE_LOW:
        return ("retry_replace",
                f"证据覆盖 {coverage:.2f} 薄弱，分解未接地，"
                "换策略重试而非局部返工")
    if cls in ("verify", "checker"):
        if coverage is not None and coverage >= _COVERAGE_HIGH:
            return ("local_rework",
                    f"证据覆盖 {coverage:.2f} 扎实，失败是局部问题，定向返工")
        return ("local_rework", "产物类失败且预算允许，先定向返工")
    return _unknown_choice(has_completed_siblings)


def recommend(failure_class: str, *, remaining_ratio=None,
              evidence_coverage=None, attempts: int = 0,
              has_completed_siblings: bool = False,
              infra_streak: int = 0) -> dict:
    """恢复建议纯函数。未知输入标 unknown，不编造数值。"""
    cls = failure_class if failure_class in (
        "verify", "checker", "infra", "budget", "unknown") else "unknown"
    remaining = _ratio(remaining_ratio)
    coverage = _ratio(evidence_coverage)
    try:
        attempts = max(0, int(attempts))
    except (TypeError, ValueError):
        attempts = 0
    unknown = [name for name, val in
               (("remaining_ratio", remaining),
                ("evidence_coverage", coverage)) if val is None]

    path, reason = _choose_recovery(
        cls, remaining, coverage, attempts,
        has_completed_siblings, infra_streak)
    reasons = [reason]
    return {
        "schema": "recovery_recommendation_v1",
        "path": path,
        "failure_class": cls,
        "reasons": reasons,
        "remaining_ratio": remaining,
        "evidence_coverage": coverage,
        "attempts": attempts,
        "unknown_inputs": unknown,
        "disposition_hint": PATH_DISPOSITION.get(path, ""),
    }


def override_record(recommendation: dict, disposition: str) -> dict | None:
    """父级处置与建议不一致时返回推翻记录，一致/未处置返回 None。"""
    if not isinstance(recommendation, dict):
        return None
    disp = str(disposition or "").strip()
    if not disp:
        return None
    hint = str(recommendation.get("disposition_hint") or "")
    if hint and disp == hint:
        return None
    return {"recommended_path": recommendation.get("path", ""),
            "disposition_hint": hint, "actual_disposition": disp,
            "overridden": True}


__all__ = ["PATHS", "PATH_DISPOSITION", "classify_failure",
           "recommend", "override_record"]
