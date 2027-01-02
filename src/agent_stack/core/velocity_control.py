"""Progress-slope velocity, elastic step extension and leverage routing."""

from __future__ import annotations

import math

VELOCITY_EPS = 1e-9
DEFAULT_BASE_STEPS = 8
DEFAULT_BATCH = 4
DEFAULT_ZERO_GAIN_LIMIT = 2
FANOUT_FULL_SCALE = 8.0

CHECK_WEIGHT = 0.35
ERROR_WEIGHT = 0.25
ARTIFACT_WEIGHT = 0.25
PROBE_WEIGHT = 0.15
CHECK_SATURATION = 3.0
ERROR_SATURATION = 3.0
ARTIFACT_SATURATION = 2.0

LEVERAGE_WEIGHTS = {
    "routine_base": 0.08,
    "foundation_synthesis": 0.38,
    "shared_contract": 0.24,
    "fanout": 0.16,
    "core_abstraction": 0.14,
}
LEAF_DISCOUNT = 0.35
LEAF_HIGH_FACTOR = 0.5

BLOCKED_WEIGHT = 0.55
ERROR_STREAK_WEIGHT = 0.25
FINGERPRINT_WEIGHT = 0.20
STREAK_NORMALIZE = 3.0
ZERO_GAIN_NORMALIZE = 2.0
FINGERPRINT_NORMALIZE = 3.0

FRONTIER_PRIORITY = 0.35
STRONG_PRIORITY = 0.18
HIGH_LEVERAGE = 0.55
HIGH_UNCERTAINTY = 0.50
STRONG_LEVERAGE = 0.55
STRONG_UNCERTAINTY = 0.30
ECON_LEVERAGE_MAX = 0.45
ECON_UNCERTAINTY_MAX = 0.40
ECON_FOUNDATION_SUPPORT = 0.60
LOW_LEVERAGE = 0.35
LOW_UNCERTAINTY = 0.35

ESCALATE_PRIORITY = 0.25
DYNAMIC_ECON_LEVERAGE = 0.45
DYNAMIC_ECON_UNCERTAINTY = 0.35
DYNAMIC_FOUNDATION_SUPPORT = 0.60
FRONTIER_PRIORITY_STRONG = 0.40
FRONTIER_LEVERAGE = 0.60
FRONTIER_UNCERTAINTY = 0.60


def _finite(value, default=0.0):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(out):
        return default
    return out


def _flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {
        "1", "true", "yes", "y", "on", "matched", "hit"}


def _clamp01(value):
    return max(0.0, min(1.0, _finite(value, 0.0)))


def _first_number(sample, keys, default=None):
    for key in keys:
        if key in sample:
            value = _finite(sample[key], None)
            if value is not None:
                return value
    return default


def _fingerprint_set(value):
    if value is None:
        return ()
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raw = [value]
    return tuple(sorted({str(x).strip() for x in raw if str(x).strip()}))


def _extract_samples(state_or_samples):
    if state_or_samples is None:
        return []
    if isinstance(state_or_samples, dict):
        for key in ("samples", "history", "rounds", "trajectory", "observations"):
            rows = state_or_samples.get(key)
            if isinstance(rows, (list, tuple)):
                return list(rows)
        return [state_or_samples]
    if isinstance(state_or_samples, (list, tuple)):
        return list(state_or_samples)
    return []


def _steps_used(state, current_steps):
    if current_steps is not None:
        return max(0, int(_finite(current_steps, 0)))
    if isinstance(state, dict):
        for key in ("steps_used", "current_steps", "used_steps", "consumed_steps"):
            if key in state:
                return max(0, int(_finite(state[key], 0)))
    return 0


def _sample_view(sample, previous):
    s = sample if isinstance(sample, dict) else {}
    has_previous = isinstance(previous, dict)
    prev = previous if has_previous else {}

    checks_delta = _first_number(
        s, ("passed_checks_delta", "checks_gain", "passed_gain", "checks_delta"))
    if checks_delta is None:
        current = _first_number(
            s, ("passed_checks", "checks_passed", "passed_check_count"), 0.0)
        if has_previous:
            checks_delta = current - _first_number(
                prev, ("passed_checks", "checks_passed", "passed_check_count"), 0.0)
        else:
            checks_delta = 0.0

    error_reduction = _first_number(
        s, ("error_reduction", "errors_resolved", "error_shrink"))
    if error_reduction is None:
        error_delta = _first_number(
            s, ("errors_delta", "error_count_delta", "errors_change"))
        if error_delta is not None:
            error_reduction = -error_delta
        elif has_previous:
            current_errors = _first_number(
                s, ("error_count", "errors", "failure_count", "errors_total"), 0.0)
            prev_errors = _first_number(
                prev, ("error_count", "errors", "failure_count", "errors_total"), 0.0)
            error_reduction = prev_errors - current_errors
        else:
            error_reduction = 0.0

    artifacts_delta = _first_number(
        s, ("artifacts_delta", "structured_artifacts_delta", "artifact_gain",
            "new_artifacts"))
    if artifacts_delta is None:
        current_artifacts = _first_number(
            s, ("artifacts", "artifact_count", "structured_artifacts"), None)
        if current_artifacts is not None and has_previous:
            prev_artifacts = _first_number(
                prev, ("artifacts", "artifact_count", "structured_artifacts"), 0.0)
            artifacts_delta = current_artifacts - prev_artifacts
        else:
            artifacts_delta = 0.0

    probes = _first_number(
        s, ("probes_passed", "probe_success_count", "passed_probes", "probes_ok"), 0.0)
    if _flag(s.get("probe_passed", s.get("probe_success", s.get("probe_ok")))):
        probes = max(probes, 1.0)

    invalid = _first_number(
        s, ("invalid_calls", "repeated_invalid_calls", "invalid_tool_calls",
            "duplicate_calls", "repeated_calls"), 0.0)
    calls = s.get("tool_calls", s.get("calls"))
    if isinstance(calls, (list, tuple)):
        for call in calls:
            if not isinstance(call, dict):
                continue
            repeated = _flag(call.get(
                "repeated", call.get("duplicate", call.get("invalid",
                                                             call.get("same_as_previous")))))
            attempts = _finite(call.get("repeat_count", call.get("attempts")), 0.0)
            failed = not _flag(call.get("ok", call.get("success", True)))
            if repeated or (failed and attempts >= 2):
                invalid += 1.0

    fingerprints = _fingerprint_set(s.get(
        "failure_fingerprints", s.get("fingerprints", s.get("error_fingerprints"))))
    explicit_stall = _flag(s.get("zero_gain", s.get("stalled", s.get("no_progress"))))

    return {
        "checks_delta": checks_delta,
        "error_reduction": error_reduction,
        "artifacts_delta": artifacts_delta,
        "probes": probes,
        "invalid": invalid,
        "fingerprints": fingerprints,
        "explicit_stall": explicit_stall,
        "passed_checks": _first_number(
            s, ("passed_checks", "checks_passed", "passed_check_count"), 0.0),
        "error_count": _first_number(
            s, ("error_count", "errors", "failure_count", "errors_total"), 0.0),
    }


def _saturate(value, scale):
    if scale <= 0:
        return 0.0
    return max(-1.0, min(1.0, value / scale))


def compute_velocity(samples):
    """Return deterministic progress-slope metrics over objective samples."""
    rows = _extract_samples(samples)
    views = []
    for index, row in enumerate(rows):
        views.append(_sample_view(row, views[index - 1] if index else None))

    scores = []
    streak = 0
    invalid_streak = 0
    fingerprint_repeats = 0
    fingerprint_ids = set()
    invalid_total = 0
    positive_rounds = 0
    negative_rounds = 0
    zero_rounds = 0

    for index, view in enumerate(views):
        score = (
            CHECK_WEIGHT * _saturate(view["checks_delta"], CHECK_SATURATION)
            + ERROR_WEIGHT * _saturate(view["error_reduction"], ERROR_SATURATION)
            + ARTIFACT_WEIGHT * _saturate(view["artifacts_delta"], ARTIFACT_SATURATION)
            + PROBE_WEIGHT * _saturate(view["probes"], 1.0)
        )
        scores.append(score)
        if score > VELOCITY_EPS:
            positive_rounds += 1
        elif score < -VELOCITY_EPS:
            negative_rounds += 1
        else:
            zero_rounds += 1

        previous = views[index - 1] if index else None
        fingerprints = view["fingerprints"]
        fingerprint_persistent = bool(fingerprints) and (
            previous is None or fingerprints == previous["fingerprints"])
        fingerprint_exact_repeat = (
            previous is not None and bool(fingerprints)
            and fingerprints == previous["fingerprints"])
        if fingerprint_exact_repeat:
            fingerprint_repeats += len(fingerprints)
            fingerprint_ids.update(fingerprints)

        no_gain = (
            view["checks_delta"] <= VELOCITY_EPS
            and view["error_reduction"] <= VELOCITY_EPS
            and view["artifacts_delta"] <= VELOCITY_EPS
            and view["probes"] <= VELOCITY_EPS
        )
        invalid_repeat_round = (
            view["invalid"] >= 2.0
            or (view["invalid"] >= 1.0
                and previous is not None and previous["invalid"] >= 1.0)
        )
        if invalid_repeat_round:
            invalid_streak += 1
            invalid_total += int(view["invalid"])
        else:
            invalid_streak = 0

        stalled = no_gain and (
            view["explicit_stall"] or fingerprint_persistent or invalid_repeat_round)
        if stalled:
            streak += 1
        else:
            streak = 0

    velocity = sum(scores) / len(scores) if scores else 0.0
    velocity = round(velocity, 6)
    if velocity > VELOCITY_EPS:
        direction = "positive"
    elif velocity < -VELOCITY_EPS:
        direction = "negative"
    else:
        direction = "zero"

    return {
        "velocity": velocity,
        "direction": direction,
        "zero_gain_streak": streak,
        "invalid_call_streak": invalid_streak,
        "repeated_fingerprints": fingerprint_repeats,
        "repeated_fingerprint_ids": sorted(fingerprint_ids),
        "repeated_invalid_calls": invalid_total,
        "positive_rounds": positive_rounds,
        "negative_rounds": negative_rounds,
        "zero_gain_rounds": zero_rounds,
        "sample_count": len(views),
    }


def velocity_halt_signal(samples, *, zero_gain_limit=DEFAULT_ZERO_GAIN_LIMIT,
                         **kwargs):
    """Return the halt decision when velocity control detects a spin, else None."""
    decision = adaptive_step_extension(
        samples, zero_gain_limit=zero_gain_limit, **kwargs)
    if decision.get("action") == "halt_and_escalate":
        return decision
    return None


def adaptive_step_extension(state_or_samples, *,
                            base_steps=DEFAULT_BASE_STEPS,
                            batch=DEFAULT_BATCH,
                            max_steps=None,
                            zero_gain_limit=DEFAULT_ZERO_GAIN_LIMIT,
                            current_steps=None):
    """Extend the step budget in batches on positive slope; halt on a spin."""
    state = state_or_samples if isinstance(state_or_samples, dict) else {}
    samples = _extract_samples(state_or_samples)
    metrics = compute_velocity(samples)
    steps_used = _steps_used(state, current_steps)
    base = max(1, int(_finite(base_steps, DEFAULT_BASE_STEPS)))
    step_batch = max(1, int(_finite(batch, DEFAULT_BATCH)))
    limit = max(1, int(_finite(zero_gain_limit, DEFAULT_ZERO_GAIN_LIMIT)))

    halt = (metrics["zero_gain_streak"] >= limit
            or metrics["invalid_call_streak"] >= limit)
    result = {
        "action": "continue",
        "allowed": False,
        "extra_steps": 0,
        "halt": False,
        "reason": "",
        "velocity": metrics["velocity"],
        "zero_gain_streak": metrics["zero_gain_streak"],
        "invalid_call_streak": metrics["invalid_call_streak"],
        "repeated_fingerprints": metrics["repeated_fingerprints"],
        "repeated_invalid_calls": metrics["repeated_invalid_calls"],
        "steps_used": steps_used,
        "base_steps": base,
        "batch": step_batch,
        "max_steps": max_steps,
        "metrics": metrics,
    }

    if halt:
        fingerprint_ids = ",".join(
            metrics.get("repeated_fingerprint_ids", [])[:6])
        result.update(
            action="halt_and_escalate",
            allowed=False,
            halt=True,
            reason=(
                f"zero_gain_streak={metrics['zero_gain_streak']} "
                f"repeated_fingerprints={metrics['repeated_fingerprints']} "
                f"repeated_invalid_calls={metrics['repeated_invalid_calls']} "
                f"fingerprint_ids={fingerprint_ids}"
            ),
        )
        return result

    if metrics["velocity"] > VELOCITY_EPS:
        extra = step_batch
        if max_steps is not None:
            cap = max(0, int(_finite(max_steps, 0)))
            remaining = cap - steps_used
            if remaining <= 0:
                result.update(
                    action="budget_cap",
                    allowed=False,
                    reason=f"step_budget_exhausted:{steps_used}/{cap}",
                )
                return result
            extra = min(step_batch, remaining)
        result.update(
            action="extend",
            allowed=True,
            extra_steps=extra,
            reason=f"positive_velocity:{metrics['velocity']:.4f}",
        )
        return result

    if metrics["velocity"] < -VELOCITY_EPS:
        result["reason"] = "negative_velocity_no_extension"
    else:
        result["reason"] = "no_positive_progress"
    return result


def extend_step_budget(current_steps, samples, *,
                       base_steps=DEFAULT_BASE_STEPS,
                       batch=DEFAULT_BATCH,
                       max_steps=None,
                       zero_gain_limit=DEFAULT_ZERO_GAIN_LIMIT,
                       **kwargs):
    """Return (new_steps, extension_decision); steps stay flat on halt/continue."""
    steps = max(0, int(_finite(current_steps, 0)))
    decision = adaptive_step_extension(
        samples,
        base_steps=base_steps,
        batch=batch,
        max_steps=max_steps,
        zero_gain_limit=zero_gain_limit,
        current_steps=steps,
        **kwargs,
    )
    extra = int(decision.get("extra_steps") or 0) if decision.get("action") == "extend" else 0
    return steps + extra, decision


def priority_from_scores(leverage_score, uncertainty_score):
    """Continuous leverage-by-uncertainty priority in [0, 1]."""
    return round(_clamp01(leverage_score) * _clamp01(uncertainty_score), 6)


def _contains(text, needles):
    lowered = str(text or "").lower()
    return any(str(needle).lower() in lowered for needle in needles)


def _signal_flag(signals, keys):
    return any(key in signals and _flag(signals[key]) for key in keys)


def _raw_path(signals):
    for key in ("path", "node_path", "file", "module", "location", "id"):
        value = signals.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def score_leverage_and_route(signals, *, weights=None, thresholds=None):
    """Score node leverage and uncertainty continuously and choose a route band."""
    s = signals if isinstance(signals, dict) else {}
    w = dict(LEVERAGE_WEIGHTS)
    if isinstance(weights, dict):
        w.update({k: _finite(v, w.get(k, 0.0)) for k, v in weights.items()})
    t = {
        "frontier_priority": FRONTIER_PRIORITY,
        "strong_priority": STRONG_PRIORITY,
        "high_leverage": HIGH_LEVERAGE,
        "high_uncertainty": HIGH_UNCERTAINTY,
        "strong_leverage": STRONG_LEVERAGE,
        "strong_uncertainty": STRONG_UNCERTAINTY,
        "econ_leverage_max": ECON_LEVERAGE_MAX,
        "econ_uncertainty_max": ECON_UNCERTAINTY_MAX,
        "econ_foundation_support": ECON_FOUNDATION_SUPPORT,
        "low_leverage": LOW_LEVERAGE,
        "low_uncertainty": LOW_UNCERTAINTY,
    }
    if isinstance(thresholds, dict):
        t.update({k: _finite(v, t.get(k, 0.0)) for k, v in thresholds.items()})

    path = _raw_path(s)
    role_phase = " ".join(str(s.get(k, "")) for k in ("role", "phase", "node_type", "kind"))
    foundation_synthesis = _signal_flag(s, (
        "foundation_synthesis", "root_foundation", "cross_source_melt",
        "is_foundation", "foundation_melt", "root_level_foundation"))
    if not foundation_synthesis and (
            ".foundation" in path.lower()
            or ("foundation" in path.lower() and _contains(path, ("root", "global", "cross")))):
        foundation_synthesis = True
    if not foundation_synthesis and _contains(role_phase, ("foundation", "melt", "cross_source")):
        foundation_synthesis = True

    shared_contract = _signal_flag(s, (
        "cross_module_contract", "shared_contract", "defines_contract",
        "contract_definition", "is_contract", "defines_interface"))
    if not shared_contract and (
            "/contracts/" in path.lower() or path.lower().startswith("contracts/")):
        shared_contract = True

    fanout = _finite(s.get("fanout", s.get("downstream_count",
                                         s.get("children_count",
                                               s.get("dependents_count",
                                                     s.get("out_degree"))))), 0.0)
    fanout_score = _clamp01(fanout / FANOUT_FULL_SCALE)

    core_abstraction = _signal_flag(s, (
        "core_abstraction", "architecture_core", "is_core", "shared_kernel",
        "abstraction", "high_leverage_abstract"))
    if not core_abstraction and _contains(
            role_phase, ("c4_decompose", "decompose", "planner", "architecture",
                         "abstract", "kernel", "routing")):
        core_abstraction = True

    leaf_independent = _signal_flag(s, (
        "leaf_independent", "is_leaf", "leaf", "independent_impl", "standalone"))
    high_factor = max(
        1.0 if foundation_synthesis else 0.0,
        1.0 if shared_contract else 0.0,
        fanout_score,
        1.0 if core_abstraction else 0.0,
    )
    if not leaf_independent and fanout <= 0 and high_factor < LEAF_HIGH_FACTOR:
        leaf_independent = True

    foundation_support = _clamp01(s.get(
        "foundation_support", s.get("thick_foundation",
                                    s.get("foundation_underpinning",
                                          s.get("base_support", 0.0)))))

    leverage = (
        w["routine_base"]
        + w["foundation_synthesis"] * (1.0 if foundation_synthesis else 0.0)
        + w["shared_contract"] * (1.0 if shared_contract else 0.0)
        + w["fanout"] * fanout_score
        + w["core_abstraction"] * (1.0 if core_abstraction else 0.0)
    )
    if leaf_independent and high_factor < LEAF_HIGH_FACTOR:
        leverage *= 1.0 - LEAF_DISCOUNT
    leverage = _clamp01(leverage)

    explicit_uncertainty = None
    for key in ("uncertainty", "uncertainty_score", "uncertain"):
        if key in s:
            explicit_uncertainty = _clamp01(s[key])
            break

    blocked = _signal_flag(s, ("blocked", "stalled", "is_blocked", "halt"))
    negative_slope = _clamp01(-_finite(s.get("velocity"), 0.0))
    zero_streak = _clamp01(_finite(s.get("zero_gain_streak"), 0.0) / ZERO_GAIN_NORMALIZE)
    blocked_pressure = _clamp01(max(
        1.0 if blocked else 0.0, negative_slope, zero_streak))
    error_streak = _clamp01(
        _finite(s.get("same_error_streak", s.get("failure_streak")), 0.0)
        / STREAK_NORMALIZE)
    fingerprint_pressure = _clamp01(
        _finite(s.get("repeated_fingerprints", s.get("fingerprint_repeats")), 0.0)
        / FINGERPRINT_NORMALIZE)
    pressure = _clamp01(
        BLOCKED_WEIGHT * blocked_pressure
        + ERROR_STREAK_WEIGHT * error_streak
        + FINGERPRINT_WEIGHT * fingerprint_pressure)
    uncertainty = pressure if explicit_uncertainty is None else max(
        explicit_uncertainty, pressure)

    priority = priority_from_scores(leverage, uncertainty)

    reasons = []
    if foundation_synthesis:
        reasons.append("root_foundation_synthesis")
    if shared_contract:
        reasons.append("cross_module_contract")
    if fanout_score > 0:
        reasons.append("high_fanout")
    if core_abstraction:
        reasons.append("core_abstraction")
    if leaf_independent:
        reasons.append("leaf_independent")
    if foundation_support >= t["econ_foundation_support"]:
        reasons.append("thick_foundation_support")
    if blocked or zero_streak > 0 or error_streak > 0:
        reasons.append("stall_or_error_pressure")

    if (priority >= t["frontier_priority"]
            or (leverage >= t["high_leverage"]
                and uncertainty >= t["high_uncertainty"])):
        route = "frontier"
    elif (priority >= t["strong_priority"]
          or (leverage >= t["strong_leverage"]
              and uncertainty >= t["strong_uncertainty"])):
        route = "strong"
    elif (foundation_support >= t["econ_foundation_support"]
          and leverage <= t["econ_leverage_max"]
          and uncertainty <= t["econ_uncertainty_max"]):
        route = "economy"
    elif leverage <= t["low_leverage"] and uncertainty <= t["low_uncertainty"]:
        route = "economy"
    else:
        route = "standard"

    return {
        "leverage_score": round(leverage, 6),
        "uncertainty_score": round(uncertainty, 6),
        "priority_score": priority,
        "route": route,
        "foundation_synthesis": foundation_synthesis,
        "shared_contract": shared_contract,
        "fanout_score": round(fanout_score, 6),
        "core_abstraction": core_abstraction,
        "leaf_independent": leaf_independent,
        "foundation_support": round(foundation_support, 6),
        "reasons": reasons,
    }


__all__ = [
    "DEFAULT_BASE_STEPS",
    "DEFAULT_BATCH",
    "DEFAULT_ZERO_GAIN_LIMIT",
    "compute_velocity",
    "adaptive_step_extension",
    "velocity_halt_signal",
    "extend_step_budget",
    "priority_from_scores",
    "score_leverage_and_route",
]
