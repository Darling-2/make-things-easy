"""Quad checker 裁决后处理：pass 标注与降级规则（纯函数，从 quad_runner 分出）。"""
from __future__ import annotations

from agent_stack.flow import feedback_render as FR


def _annotate_check_verdict(verdict: dict, *, family_degraded: bool,
                           tier_name: str, verify_tier: dict | None) -> dict:
    if family_degraded:
        # 无论 pass/reject/infra 都标注：这次判定没有独立家族背书。
        verdict = {**verdict, "family_degraded": True}
    if tier_name:
        # 等级与命中理由落 verdict：事后对账能按 tier 分组看
        # 返工率，校准阈值（当前未校准，见 verify_tier）。
        verdict = {**verdict, "verify_tier": tier_name,
                   "verify_tier_reasons":
                       list((verify_tier or {}).get("reasons") or [])[:6]}
    return verdict


def _downgrade_inconsistent_pass(verdict: dict, passed: bool):
    # 纵深防线：即使某条 checker 通道没走 normalize，也不能让"自称 pass
    # 却列出 blocker/major 缺陷（或未分级缺陷）"的裁决通过。与
    # ops.checker.normalize / Verdict.passed 同口径，minor 仍允许 pass。
    if passed:
        _raw_issues = verdict.get("issues")
        if not isinstance(_raw_issues, (list, tuple)):
            _raw_issues = verdict.get("defects")
        _hard_issues: list = []
        for item in (_raw_issues if isinstance(_raw_issues, (list, tuple))
                     else []):
            if isinstance(item, dict):
                _sev = str(item.get("severity") or "blocker").strip().lower()
                # vague 缺陷（无 where/fix）不阻断 pass、不烧轮次：
                # 没有可执行内容的缺陷分流待补证，见 feedback_render。
                if _sev != "minor" and FR.is_actionable(item):
                    _hard_issues.append(item)
            # 字符串缺陷无位置无修复，同样是 vague，不降级 pass。
        if _hard_issues:
            passed = False
            _old_reasons = verdict.get("reasons")
            _old_reasons = (list(_old_reasons)
                            if isinstance(_old_reasons, (list, tuple))
                            else ([str(_old_reasons)] if _old_reasons else []))
            verdict = {
                **verdict, "verdict": "revise", "issues_downgrade": True,
                "downgraded": f"pass 但列出 {len(_hard_issues)} 条 blocker/major 缺陷",
                "reasons": _old_reasons + [
                    f"checker 裁决自相矛盾：verdict=pass 但列出 {len(_hard_issues)} "
                    "条可执行 blocker/major 缺陷，按 revise 处理"]}
    return verdict, passed


def _downgrade_low_scores(verdict: dict, passed: bool, *,
                          family_degraded: bool,
                          confidence_threshold: float,
                          evidence_threshold: float | None):
    # 低置信度/低证据覆盖的 pass 不与高置信度同权：checker 自报
    # confidence 或 evidence_coverage 低于阈值时 pass 降为 rework。
    # 阈值 standard/full 为 0.5、单家族降级时为 0.75（见上方）。
    # 未降级（多家族独立）时无字段（缺席/None/非数值）不惩罚——量不到 ≠ 低；
    # 单家族降级时相反（fail-closed）：缺数值评分就无法核对 0.75 阈值，
    # 不能默认放行，降为返工复核并标注 missing_scores_downgrade。
    if passed:
        def _reported(key: str) -> float | None:
            value = verdict.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            return float(value)

        _downgrades: dict[str, bool] = {}
        _extra_reasons: list[str] = []
        _conf = _reported("confidence")
        _coverage = _reported("evidence_coverage")
        if family_degraded:
            missing = []
            if _conf is None:
                missing.append("confidence")
            if evidence_threshold is not None and _coverage is None:
                missing.append("evidence_coverage")
            if missing:
                _downgrades["missing_scores_downgrade"] = True
                _extra_reasons.append(
                    "单家族降级审查缺少数值评分（"
                    + "、".join(missing)
                    + "），无法核对 0.75 阈值，pass 降为返工复核")
        if _conf is not None and _conf < confidence_threshold:
            _downgrades["low_confidence_downgrade"] = True
            _extra_reasons.append(
                f"checker 置信度过低（{_conf} < {confidence_threshold}），"
                "pass 降为返工复核")
        if (evidence_threshold is not None and _coverage is not None
                and _coverage < evidence_threshold):
            _downgrades["low_evidence_downgrade"] = True
            _extra_reasons.append(
                f"checker 证据覆盖过低（{_coverage} < {evidence_threshold}），"
                "pass 降为返工复核")
        if _downgrades:
            passed = False
            _reasons = verdict.get("reasons")
            _reasons = (list(_reasons) if isinstance(_reasons, (list, tuple))
                        else [str(_reasons)] if _reasons else [])
            verdict = {**verdict, **_downgrades,
                       "reasons": _reasons + _extra_reasons}
    return verdict, passed
