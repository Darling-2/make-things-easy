"""Stage escalation slot policy: whitelist stages and the topic-level <=5% hard cap."""

from __future__ import annotations

ESCALATION_MAX_SHARE = 0.05
ESCALATION_STAGES = ("c4_decompose", "f1_final", "same_error_diag")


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


__all__ = ["ESCALATION_MAX_SHARE", "ESCALATION_STAGES", "escalation_stage_ok",
           "escalation_quota_remaining", "escalation_allowed"]
