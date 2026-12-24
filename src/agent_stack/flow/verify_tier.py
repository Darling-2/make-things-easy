"""checker 验证强度分级：风险决定审查强度，不再一刀切。

此前中间闸门（C2/E1/C3）对所有 Unit 同强度：direct 模式一律
跳过 E1 模型审查只留客观验收，standard 一律跨家族盲审——
高风险改动（碰共享 hub、写集大、spec 明示安全/支付/删除/
迁移）在 direct 下反而审查最弱，低风险小改动在 standard 下
付全价。本模块把风险信号收敛成三级策略：

- low：小写集、无 hub 命中、无风险信号。行为与现状完全一致
  （不加税、也不降级——分级只做加法，不做减法）；
- standard：现状口径；
- high：任一强信号命中（hub 命中 / 写集 ≥8 / 风险关键词 /
  接地 coupling 或 shared_state ≥0.7 / signals.risk ≥0.7）。
  direct 不再跳过 E1 模型审查，checker 必须跨家族独立，
  pass 阈值抬到 0.65，材料深度（diff/verify 截断上限）
  翻倍，等级与命中理由落 verdict 与 attempt 账本可对账。

口径与护栏：
- 纯函数 assess()：输入 spec/write_set/hub_paths，输出
  {tier, reasons, policy}，无 IO 无状态，坏输入不崩；
- 关键词只看 spec.risk/goal/deliverable 明示文本，不猜；
  signals 数值缺席不编造（量不到 ≠ 高风险）；
- 阈值未用真实账本校准（与 plan_scoring 权重同口径标注），
  对账可按 verify_tier 分组看返工率再调；
- 高风险不降级是硬规则：family_degraded 时阈值仍取
  max(0.75, 本级阈值)，单家族不成为绕过分级的后门。
"""
from __future__ import annotations

TIERS = ("low", "standard", "high")

# 明示风险词：只匹配 spec 文本里写出来的，不做语义推断。
_RISK_WORDS = (
    "安全", "支付", "删除", "迁移", "权限", "密钥", "生产",
    "security", "payment", "delete", "migration", "credential",
    "permission", "production", "auth",
)

WRITE_SET_HIGH = 8
WRITE_SET_LOW = 2
SIGNAL_HIGH = 0.7

_POLICY = {
    "low": {"require_independent": None, "skip_model_review": None,
            "confidence_threshold": None, "evidence_threshold": None,
            "material_scale": 1},
    "standard": {"require_independent": None, "skip_model_review": None,
                 "confidence_threshold": None, "evidence_threshold": None,
                 "material_scale": 1},
    "high": {"require_independent": True, "skip_model_review": False,
             "confidence_threshold": 0.65, "evidence_threshold": 0.65,
             "material_scale": 2},
}


def _paths(value) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return [str(p).strip().strip("/") for p in value if str(p).strip()]


def _covers(write: str, hub: str) -> bool:
    return write == hub or write.startswith(hub + "/") \
        or hub.startswith(write + "/")


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def assess(spec: dict | None, write_set=None, hub_paths=None) -> dict:
    """风险定级。返回 {tier, reasons, policy}，policy 为副本。"""
    spec = spec if isinstance(spec, dict) else {}
    writes = _paths(write_set if write_set is not None
                    else spec.get("write_set"))
    hubs = _paths(hub_paths)
    reasons: list[str] = []

    hit_hubs = sorted({h for h in hubs
                       if any(_covers(w, h) for w in writes)})
    if hit_hubs:
        reasons.append(f"写集命中共享 hub：{', '.join(hit_hubs[:3])}")
    if len(writes) >= WRITE_SET_HIGH:
        reasons.append(f"写集规模 {len(writes)} ≥ {WRITE_SET_HIGH}")
    text = " ".join(str(spec.get(k) or "")
                    for k in ("risk", "goal", "deliverable")).lower()
    words = [w for w in _RISK_WORDS if w in text]
    if words:
        reasons.append(f"spec 明示风险词：{', '.join(words[:3])}")
    signals = spec.get("signals") if isinstance(spec.get("signals"), dict) \
        else {}
    for key in ("coupling", "shared_state", "risk"):
        value = _num(signals.get(key))
        if value is not None and value >= SIGNAL_HIGH:
            reasons.append(f"接地信号 {key}={value:.2f} ≥ {SIGNAL_HIGH}")

    if reasons:
        tier = "high"
    elif len(writes) <= WRITE_SET_LOW:
        tier = "low"
    else:
        tier = "standard"
    return {"tier": tier, "reasons": reasons,
            "policy": dict(_POLICY[tier])}


def hub_paths_from_ledger(entries) -> list[str]:
    """从 evidence_ledger 条目提取 hub 路径（source=grounded_hub）。"""
    out = []
    for entry in entries or []:
        if isinstance(entry, dict) and entry.get("source") == "grounded_hub":
            path = str(entry.get("ref") or "").strip()
            if path:
                out.append(path)
    return out


__all__ = ["TIERS", "assess", "hub_paths_from_ledger",
           "WRITE_SET_HIGH", "WRITE_SET_LOW", "SIGNAL_HIGH"]
