"""Stage escalation slot policy: whitelist stages and the topic-level <=5% hard cap."""

from __future__ import annotations

from agent_stack.core.velocity_control import priority_from_scores

ESCALATION_MAX_SHARE = 0.05
ESCALATION_STAGES = ("c4_decompose", "f1_final", "same_error_diag")

DYNAMIC_ESCALATE_PRIORITY = 0.25
DYNAMIC_FRONTIER_PRIORITY = 0.40
DYNAMIC_FRONTIER_LEVERAGE = 0.60
DYNAMIC_FRONTIER_UNCERTAINTY = 0.60
DYNAMIC_ECON_LEVERAGE = 0.45
DYNAMIC_ECON_UNCERTAINTY = 0.35
DYNAMIC_FOUNDATION_SUPPORT = 0.60
DYNAMIC_HALT_STREAK = 2


def escalation_stage_ok(stage: str, *, same_error_streak: int = 0) -> bool:
    """Only root/domain C4 split, F1 review, and 2x same-error diagnosis may escalate."""
    st = str(stage or "").strip().lower()
    if st not in ESCALATION_STAGES:
        return False
    if st == "same_error_diag":
        try:
            return int(same_error_streak or 0) >= 2
        except (TypeError, ValueError):  # noqa: swallow（坏同错计数按未达标处理）
            return False
    return True


def escalation_quota_remaining(topic_calls, escalated_calls) -> int:
    """Remaining escalation slots under the topic-level <=5% hard share cap."""
    try:
        calls = max(0, int(topic_calls))
        escalated = max(0, int(escalated_calls))
    except (TypeError, ValueError):  # noqa: swallow（坏计数按零配额处理，不放开提权）
        return 0
    quota = int((calls + 1) * ESCALATION_MAX_SHARE)
    return max(0, quota - escalated)


def escalation_allowed(topic_calls, escalated_calls, *, stage: str,
                       same_error_streak: int = 0) -> bool:
    """Stage eligibility plus hard topic-level quota check for escalation slots."""
    if not escalation_stage_ok(stage, same_error_streak=same_error_streak):
        return False
    return escalation_quota_remaining(topic_calls, escalated_calls) >= 1


def _clamp_score(value):
    try:
        out = float(value)
    except (TypeError, ValueError):  # noqa: swallow（坏分数按零处理，不放开提权）
        return 0.0
    if out != out or out in (float("inf"), float("-inf")):
        return 0.0
    return max(0.0, min(1.0, out))


def _nonneg_int(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):  # noqa: swallow（坏计数按零处理，不放开提权）
        return 0


def dynamic_escalation_decision(leverage_score, uncertainty_score, *,
                                stage: str = "", topic_calls=0,
                                escalated_calls=0, same_error_streak: int = 0,
                                dynamic: bool = True, zero_gain_streak: int = 0,
                                foundation_support=0.0,
                                priority_threshold=None) -> dict:
    """Hard quota/stage gate plus continuous leverage-uncertainty routing."""
    leverage = _clamp_score(leverage_score)
    uncertainty = _clamp_score(uncertainty_score)
    priority = priority_from_scores(leverage, uncertainty)
    quota_remaining = escalation_quota_remaining(topic_calls, escalated_calls)
    stage_ok = escalation_stage_ok(stage, same_error_streak=same_error_streak)
    threshold = (DYNAMIC_ESCALATE_PRIORITY if priority_threshold is None
                 else _clamp_score(priority_threshold))
    support = _clamp_score(foundation_support)

    decision = {
        "stage": str(stage or "").strip().lower(),
        "dynamic": bool(dynamic),
        "leverage_score": leverage,
        "uncertainty_score": uncertainty,
        "priority_score": priority,
        "quota_remaining": quota_remaining,
        "stage_ok": stage_ok,
        "allowed": False,
        "consume_slot": False,
        "action": "deny",
        "route": "economy",
        "reason": "",
    }

    if not dynamic:
        allowed = stage_ok and quota_remaining >= 1
        decision.update(
            allowed=allowed,
            consume_slot=allowed,
            action="escalate" if allowed else (
                "quota_exhausted" if stage_ok else "deny"),
            route="strong" if allowed else "economy",
            reason="fixed_quota_policy" if allowed else (
                "topic_escalation_quota_exhausted" if stage_ok
                else "stage_not_eligible"),
        )
        return decision

    if not stage_ok:
        decision["reason"] = "stage_not_eligible"
        return decision
    if quota_remaining < 1:
        decision.update(action="quota_exhausted",
                        reason="topic_escalation_quota_exhausted")
        return decision

    halt_breakthrough = (
        _nonneg_int(zero_gain_streak) >= DYNAMIC_HALT_STREAK
        or _nonneg_int(same_error_streak) >= DYNAMIC_HALT_STREAK
    )
    clear_leaf = (leverage <= DYNAMIC_ECON_LEVERAGE
                  and uncertainty <= DYNAMIC_ECON_UNCERTAINTY)

    if priority >= threshold or halt_breakthrough:
        if (priority >= DYNAMIC_FRONTIER_PRIORITY
                or (leverage >= DYNAMIC_FRONTIER_LEVERAGE
                    and uncertainty >= DYNAMIC_FRONTIER_UNCERTAINTY)):
            route = "frontier"
        else:
            route = "strong"
        decision.update(
            allowed=True,
            consume_slot=True,
            action="escalate",
            route=route,
            reason=("zero_gain_breakthrough" if halt_breakthrough
                    else f"high_priority:{priority:.3f}"),
        )
        return decision

    if clear_leaf and support >= DYNAMIC_FOUNDATION_SUPPORT:
        decision.update(
            allowed=True,
            consume_slot=False,
            action="economy",
            route="economy",
            reason="clear_leaf_thick_foundation",
        )
        return decision

    if clear_leaf:
        decision.update(
            allowed=True,
            consume_slot=False,
            action="defer",
            route="economy",
            reason="low_priority_no_escalation_needed",
        )
        return decision

    decision.update(
        allowed=True,
        consume_slot=False,
        action="defer",
        route="standard",
        reason="below_escalation_priority",
    )
    return decision


def dynamic_claim(stage, topic_calls, escalated_calls,
                  same_error_streak: int = 0, leverage_score=0.0,
                  uncertainty_score=0.0, zero_gain_streak: int = 0,
                  foundation_support=0.0) -> dict:
    """Evaluate one atomic dynamic claim under the stage whitelist and hard cap."""
    decision = dynamic_escalation_decision(
        leverage_score, uncertainty_score, stage=stage,
        topic_calls=topic_calls, escalated_calls=escalated_calls,
        same_error_streak=same_error_streak, dynamic=True,
        zero_gain_streak=zero_gain_streak,
        foundation_support=foundation_support)
    return {key: decision.get(key) for key in (
        "dynamic", "consume_slot", "route", "priority_score", "action",
        "reason", "leverage_score", "uncertainty_score")}


__all__ = ["ESCALATION_MAX_SHARE", "ESCALATION_STAGES", "escalation_stage_ok",
           "escalation_quota_remaining", "escalation_allowed",
           "dynamic_escalation_decision", "dynamic_claim"]
