"""角色级模型分档：`roles.<role>.model` 显式覆盖模型策略。

让强模型只做判断/验证/规划，便宜模型做生成：在 `config/agents.json` 的
`roles` 里按角色写 `model` 即可（例如 executor 用便宜档、checker/F1 用强档）；
不写则保持原模型策略。纯函数，不读写状态、不发起调用。
"""
from __future__ import annotations

ESCALATION_STAGES = ("c4_decompose", "f1_final", "same_error_diag")
ESCALATION_MAX_SHARE = 0.05


def role_model(role: str, cfg: dict | None = None) -> str:
    """返回角色显式配置的模型名；未配置/配置非法返回空串。"""
    if cfg is None:
        try:
            from agent_stack.agents.drivers import config as _config
            cfg = _config()
        except Exception:  # noqa: BLE001  # noqa: swallow（配置读不到=未配置角色模型，走原策略）
            return ""
    if not isinstance(cfg, dict):
        return ""
    roles = cfg.get("roles")
    if not isinstance(roles, dict):
        return ""
    opts = roles.get(str(role or "").strip())
    if not isinstance(opts, dict):
        return ""
    return str(opts.get("model") or "").strip()


def escalation_stage_allowed(stage: str, *, same_error_streak: int = 0) -> bool:
    """Stage whitelist: C4 split, F1 final review, or 2+ same-error diagnosis."""
    st = str(stage or "").strip().lower()
    if st not in ESCALATION_STAGES:
        return False
    if st == "same_error_diag":
        try:
            return int(same_error_streak or 0) >= 2
        except (TypeError, ValueError):  # noqa: swallow（坏同错计数按未达标处理）
            return False
    return True


def resolve_escalation(stage: str, *, topic: str = "",
                       same_error_streak: int = 0,
                       observed_calls: int = 0,
                       dynamic: bool = False,
                       leverage_score: float = 0.0,
                       uncertainty_score: float = 0.0,
                       zero_gain_streak: int = 0,
                       foundation_support: float = 0.0) -> dict:
    """Claim a stage escalation slot and resolve the configured high-tier model."""
    st = str(stage or "").strip().lower()
    try:
        streak = int(same_error_streak or 0)
    except (TypeError, ValueError):  # noqa: swallow（坏同错计数按未达标处理）
        streak = 0
    try:
        observed = max(0, int(observed_calls or 0))
    except (TypeError, ValueError):  # noqa: swallow（坏观测调用数按 0 处理）
        observed = 0
    out = {"stage": st, "topic": str(topic or ""), "same_error_streak": streak,
           "observed_calls": observed,
           "eligible": False, "allowed": False, "model": "",
           "configured_model": "", "claim": {}}
    if not escalation_stage_allowed(st, same_error_streak=streak):
        return out
    out["eligible"] = True
    try:
        configured = escalation_model(st, same_error_streak=streak)
    except Exception:  # noqa: swallow（提权模型配置读不到按未配置处理）
        configured = ""
    out["configured_model"] = configured
    from agent_stack.gateways.model import policy as _policy
    try:
        if dynamic:
            claim = _policy.claim_escalation(
                topic, st, same_error_streak=streak, observed_calls=observed,
                dynamic=True, leverage_score=leverage_score,
                uncertainty_score=uncertainty_score,
                zero_gain_streak=zero_gain_streak,
                foundation_support=foundation_support)
        else:
            claim = _policy.claim_escalation(
                topic, st, same_error_streak=streak, observed_calls=observed)
    except Exception as exc:  # noqa: swallow（配额账本异常按拒绝提权处理）
        claim = {"allowed": False,
                 "why": f"{type(exc).__name__}: {exc}"[:160]}
    out["claim"] = claim if isinstance(claim, dict) else {}
    out["allowed"] = bool(out["claim"].get("allowed"))
    out["consume_slot"] = bool(out["claim"].get("consume_slot",
                                                out["allowed"]))
    out["model"] = configured if out["allowed"] else ""
    return out


def _load_cfg(cfg: dict | None) -> dict:
    if cfg is not None:
        return cfg if isinstance(cfg, dict) else {}
    try:
        from agent_stack.agents.drivers import config as _config
        loaded = _config()
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001  # noqa: swallow（配置读不到=未配置提权模型）
        return {}


def escalation_model(stage: str, *, cfg: dict | None = None,
                     same_error_streak: int = 0,
                     topic_total_calls: int | None = None,
                     escalated_calls: int | None = None) -> str:
    """Return the configured high-tier model for an eligible stage slot, else empty."""
    if not escalation_stage_allowed(stage, same_error_streak=same_error_streak):
        return ""
    if topic_total_calls is not None:
        from agent_stack.gateways.model.policy import escalation_allowed
        if not escalation_allowed(topic_total_calls, escalated_calls or 0,
                                  stage=stage,
                                  same_error_streak=same_error_streak):
            return ""
    data = _load_cfg(cfg)
    esc = {}
    for key in ("escalation", "escalation_slots"):
        if isinstance(data.get(key), dict):
            esc = data[key]
            break
    roles = data.get("roles") if isinstance(data.get("roles"), dict) else {}
    if not esc and isinstance(roles.get("escalation"), dict):
        esc = roles["escalation"]
    models = esc.get("models") if isinstance(esc.get("models"), dict) else {}
    stage_key = str(stage or "").strip().lower()
    value = models.get(stage_key) or esc.get(stage_key) or esc.get("model") \
        or data.get("escalation_model") or ""
    return str(value or "").strip()
