#!/usr/bin/env python3
"""Progress velocity, elastic budget extension and leverage routing tests."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from agent_stack.agents.drivers import aci_tools as ACI
from agent_stack.core import velocity_control as VC
from agent_stack.flow import velocity_control as FLOW_VC
from agent_stack.gateways.model.policy_scoring import escalation as ESC
from agent_stack.flow import quad_escalation as QE


def positive_samples():
    return [
        {"passed_checks": 0, "error_count": 3, "artifacts_delta": 0},
        {"passed_checks": 2, "error_count": 1, "artifacts_delta": 1},
    ]


def repeated_failure_samples():
    return [
        {"passed_checks": 0, "error_count": 1, "failure_fingerprints": ["E1"]},
        {"passed_checks": 0, "error_count": 1, "failure_fingerprints": ["E1"]},
    ]


def invalid_call_samples():
    return [
        {"passed_checks": 0, "invalid_calls": 2},
        {"passed_checks": 0, "invalid_calls": 2},
    ]


class ComputeVelocityTests(unittest.TestCase):
    def test_positive_slope_from_checks_errors_and_artifacts(self):
        metrics = VC.compute_velocity(positive_samples())
        self.assertGreater(metrics["velocity"], 0)
        self.assertEqual(metrics["direction"], "positive")
        self.assertEqual(metrics["zero_gain_streak"], 0)
        self.assertEqual(metrics["positive_rounds"], 1)

    def test_negative_slope_when_errors_grow(self):
        metrics = VC.compute_velocity([
            {"passed_checks": 1, "error_count": 1},
            {"passed_checks": 1, "error_count": 4},
        ])
        self.assertLess(metrics["velocity"], 0)
        self.assertEqual(metrics["direction"], "negative")

    def test_zero_gain_from_identical_fingerprints(self):
        metrics = VC.compute_velocity(repeated_failure_samples())
        self.assertEqual(metrics["velocity"], 0.0)
        self.assertEqual(metrics["direction"], "zero")
        self.assertEqual(metrics["zero_gain_streak"], 2)
        self.assertEqual(metrics["repeated_fingerprints"], 1)
        self.assertEqual(metrics["repeated_fingerprint_ids"], ["E1"])

    def test_zero_gain_from_repeated_invalid_tool_calls(self):
        metrics = VC.compute_velocity(invalid_call_samples())
        self.assertEqual(metrics["zero_gain_streak"], 2)
        self.assertEqual(metrics["invalid_call_streak"], 2)
        self.assertEqual(metrics["repeated_invalid_calls"], 4)

    def test_new_fingerprint_with_flat_checks_is_not_exact_repeat(self):
        metrics = VC.compute_velocity([
            {"passed_checks": 0, "failure_fingerprints": ["E1"]},
            {"passed_checks": 0, "failure_fingerprints": ["E1", "E2"]},
        ])
        self.assertEqual(metrics["repeated_fingerprints"], 0)

    def test_probe_pass_counts_as_progress(self):
        metrics = VC.compute_velocity([
            {"passed_checks": 0},
            {"passed_checks": 0, "probe_passed": True},
        ])
        self.assertGreater(metrics["velocity"], 0)

    def test_empty_and_state_dict_inputs(self):
        self.assertEqual(VC.compute_velocity([])["velocity"], 0.0)
        wrapped = VC.compute_velocity({"samples": positive_samples()})
        self.assertGreater(wrapped["velocity"], 0)
        self.assertEqual(VC.compute_velocity(None)["sample_count"], 0)

    def test_explicit_delta_fields_are_used(self):
        metrics = VC.compute_velocity([
            {"passed_checks_delta": 1, "error_reduction": 1, "artifacts_delta": 1},
        ])
        self.assertGreater(metrics["velocity"], 0)

    def test_deterministic_across_runs(self):
        first = VC.compute_velocity(repeated_failure_samples())
        second = VC.compute_velocity(repeated_failure_samples())
        self.assertEqual(first, second)


class AdaptiveExtensionTests(unittest.TestCase):
    def test_positive_velocity_extends_beyond_base_steps(self):
        new_steps, decision = VC.extend_step_budget(
            8, positive_samples(), base_steps=8, batch=4)
        self.assertEqual(decision["action"], "extend")
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["extra_steps"], 4)
        self.assertEqual(new_steps, 12)
        self.assertGreater(new_steps, 8)

    def test_two_repeated_failure_rounds_halt_and_escalate(self):
        decision = VC.adaptive_step_extension(
            repeated_failure_samples(), base_steps=8, batch=4,
            zero_gain_limit=2)
        self.assertEqual(decision["action"], "halt_and_escalate")
        self.assertFalse(decision["allowed"])
        self.assertTrue(decision["halt"])
        self.assertIn("E1", decision["reason"])

    def test_repeated_invalid_calls_halt(self):
        decision = VC.adaptive_step_extension(invalid_call_samples())
        self.assertEqual(decision["action"], "halt_and_escalate")

    def test_no_progress_under_limit_continues_without_extension(self):
        decision = VC.adaptive_step_extension([
            {"passed_checks": 0, "failure_fingerprints": ["E1"]},
        ])
        self.assertEqual(decision["action"], "continue")
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["extra_steps"], 0)

    def test_negative_velocity_does_not_extend(self):
        decision = VC.adaptive_step_extension([
            {"error_count": 1}, {"error_count": 5},
        ])
        self.assertEqual(decision["action"], "continue")
        self.assertEqual(decision["extra_steps"], 0)

    def test_max_steps_cap_returns_remaining_batch(self):
        decision = VC.adaptive_step_extension(
            positive_samples(), current_steps=10, batch=4, max_steps=11)
        self.assertEqual(decision["action"], "extend")
        self.assertEqual(decision["extra_steps"], 1)

    def test_max_steps_exhausted(self):
        decision = VC.adaptive_step_extension(
            positive_samples(), current_steps=11, batch=4, max_steps=11)
        self.assertEqual(decision["action"], "budget_cap")
        self.assertEqual(decision["extra_steps"], 0)

    def test_default_has_no_small_hard_cap(self):
        decision = VC.adaptive_step_extension(
            positive_samples(), current_steps=200, batch=8)
        self.assertEqual(decision["action"], "extend")
        self.assertEqual(decision["extra_steps"], 8)

    def test_empty_samples_do_not_halt(self):
        decision = VC.adaptive_step_extension([])
        self.assertEqual(decision["action"], "continue")
        self.assertFalse(decision["halt"])

    def test_halt_signal_helper(self):
        self.assertIsNone(VC.velocity_halt_signal(positive_samples()))
        signal = VC.velocity_halt_signal(repeated_failure_samples())
        self.assertIsNotNone(signal)
        self.assertEqual(signal["action"], "halt_and_escalate")

    def test_state_dict_reads_steps_used(self):
        decision = VC.adaptive_step_extension(
            {"samples": positive_samples(), "steps_used": 12}, batch=3)
        self.assertEqual(decision["steps_used"], 12)
        self.assertEqual(decision["extra_steps"], 3)


class LeverageRoutingTests(unittest.TestCase):
    def test_root_foundation_contract_high_leverage_and_uncertainty(self):
        result = VC.score_leverage_and_route({
            "foundation_synthesis": True,
            "shared_contract": True,
            "fanout": 10,
            "phase": "c4_decompose",
            "uncertainty": 0.9,
        })
        self.assertGreaterEqual(result["leverage_score"], 0.8)
        self.assertGreaterEqual(result["priority_score"], 0.35)
        self.assertIn(result["route"], ("frontier", "strong"))
        self.assertIn("root_foundation_synthesis", result["reasons"])
        self.assertIn("cross_module_contract", result["reasons"])

    def test_clear_leaf_on_thick_foundation_routes_economy(self):
        result = VC.score_leverage_and_route({
            "leaf_independent": True,
            "foundation_support": 0.9,
            "uncertainty": 0.1,
            "fanout": 0,
        })
        self.assertLess(result["leverage_score"], 0.2)
        self.assertEqual(result["route"], "economy")
        self.assertLess(result["priority_score"], 0.05)

    def test_blocked_pressure_raises_uncertainty_and_priority(self):
        clear = VC.score_leverage_and_route({
            "leaf_independent": True, "foundation_support": 0.9,
            "uncertainty": 0.1,
        })
        blocked = VC.score_leverage_and_route({
            "leaf_independent": True, "foundation_support": 0.9,
            "uncertainty": 0.1, "blocked": True, "zero_gain_streak": 2,
        })
        self.assertGreater(blocked["uncertainty_score"], clear["uncertainty_score"])
        self.assertGreater(blocked["priority_score"], clear["priority_score"])

    def test_high_leverage_with_blockage_reaches_strong_band(self):
        result = VC.score_leverage_and_route({
            "foundation_synthesis": True,
            "fanout": 8,
            "blocked": True,
            "zero_gain_streak": 2,
        })
        self.assertIn(result["route"], ("frontier", "strong"))
        self.assertGreaterEqual(result["priority_score"], 0.25)

    def test_scores_are_bounded_and_deterministic(self):
        for signals in ({}, {"fanout": 99, "uncertainty": 5},
                         {"foundation_synthesis": True, "uncertainty": -1}):
            result = VC.score_leverage_and_route(signals)
            for key in ("leverage_score", "uncertainty_score", "priority_score"):
                self.assertGreaterEqual(result[key], 0.0)
                self.assertLessEqual(result[key], 1.0)
        first = VC.score_leverage_and_route({"fanout": 3, "uncertainty": 0.4})
        second = VC.score_leverage_and_route({"fanout": 3, "uncertainty": 0.4})
        self.assertEqual(first, second)

    def test_thresholds_and_weights_are_overridable(self):
        default = VC.score_leverage_and_route({"uncertainty": 0.5})
        relaxed = VC.score_leverage_and_route(
            {"uncertainty": 0.5}, thresholds={"frontier_priority": 0.99})
        self.assertEqual(default["route"], relaxed["route"])
        weights = VC.score_leverage_and_route(
            {"foundation_synthesis": True},
            weights={"foundation_synthesis": 0.0, "routine_base": 0.0})
        self.assertEqual(weights["leverage_score"], 0.0)


class DynamicEscalationTests(unittest.TestCase):
    def test_hard_cap_and_whitelist_preserved(self):
        self.assertTrue(ESC.escalation_allowed(19, 0, stage="f1_final"))
        self.assertFalse(ESC.escalation_allowed(20, 1, stage="f1_final"))
        self.assertFalse(ESC.escalation_stage_ok("random_stage"))
        self.assertFalse(
            ESC.escalation_stage_ok("same_error_diag", same_error_streak=1))
        self.assertTrue(
            ESC.escalation_stage_ok("same_error_diag", same_error_streak=2))
        self.assertEqual(ESC.ESCALATION_MAX_SHARE, 0.05)

    def test_dynamic_high_priority_consumes_slot(self):
        decision = ESC.dynamic_escalation_decision(
            0.9, 0.9, stage="f1_final", topic_calls=19, escalated_calls=0)
        self.assertTrue(decision["allowed"])
        self.assertTrue(decision["consume_slot"])
        self.assertEqual(decision["action"], "escalate")
        self.assertIn(decision["route"], ("frontier", "strong"))
        self.assertEqual(decision["quota_remaining"], 1)

    def test_dynamic_clear_leaf_defers_even_with_quota(self):
        decision = ESC.dynamic_escalation_decision(
            0.05, 0.1, stage="c4_decompose", topic_calls=19, escalated_calls=0,
            foundation_support=0.9)
        self.assertTrue(decision["allowed"])
        self.assertFalse(decision["consume_slot"])
        self.assertEqual(decision["action"], "economy")
        self.assertEqual(decision["route"], "economy")

    def test_dynamic_quota_exhausted_does_not_consume(self):
        decision = ESC.dynamic_escalation_decision(
            0.9, 0.9, stage="f1_final", topic_calls=20, escalated_calls=1)
        self.assertFalse(decision["allowed"])
        self.assertFalse(decision["consume_slot"])
        self.assertEqual(decision["action"], "quota_exhausted")

    def test_dynamic_stage_rejected(self):
        decision = ESC.dynamic_escalation_decision(
            0.9, 0.9, stage="executing", topic_calls=0, escalated_calls=0)
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["action"], "deny")
        self.assertEqual(decision["reason"], "stage_not_eligible")

    def test_zero_gain_breakthrough_forces_escalation(self):
        decision = ESC.dynamic_escalation_decision(
            0.2, 0.2, stage="same_error_diag", topic_calls=19,
            escalated_calls=0, same_error_streak=2, zero_gain_streak=2)
        self.assertTrue(decision["consume_slot"])
        self.assertEqual(decision["action"], "escalate")
        self.assertEqual(decision["reason"], "zero_gain_breakthrough")

    def test_fixed_mode_keeps_old_semantics(self):
        allowed = ESC.dynamic_escalation_decision(
            0.1, 0.1, stage="f1_final", topic_calls=19, escalated_calls=0,
            dynamic=False)
        self.assertTrue(allowed["allowed"])
        self.assertTrue(allowed["consume_slot"])
        denied = ESC.dynamic_escalation_decision(
            0.9, 0.9, stage="f1_final", topic_calls=20, escalated_calls=1,
            dynamic=False)
        self.assertFalse(denied["allowed"])
        self.assertEqual(denied["action"], "quota_exhausted")

    def test_bad_counts_do_not_raise(self):
        decision = ESC.dynamic_escalation_decision(
            "x", None, stage="f1_final", topic_calls="bad",
            escalated_calls=None, same_error_streak="nope")
        self.assertEqual(decision["leverage_score"], 0.0)
        self.assertEqual(decision["quota_remaining"], 0)


class AciWiringTests(unittest.TestCase):
    def test_extend_step_budget_wrapper(self):
        steps, decision = ACI.extend_step_budget(8, positive_samples(), batch=4)
        self.assertEqual(steps, 12)
        self.assertEqual(decision["action"], "extend")

    def test_halt_wrapper_keeps_steps(self):
        steps, decision = ACI.extend_step_budget(8, repeated_failure_samples())
        self.assertEqual(steps, 8)
        self.assertEqual(decision["action"], "halt_and_escalate")

    def test_velocity_halt_signal_reexport(self):
        self.assertIsNotNone(ACI.velocity_halt_signal(repeated_failure_samples()))
        self.assertIsNone(ACI.velocity_halt_signal(positive_samples()))

    def test_adaptive_step_budget_without_samples_matches_fixed(self):
        req = SimpleNamespace(depth_tier="", difficulty="")
        steps, decision = ACI.adaptive_step_budget(req, None, 8, samples=None)
        self.assertEqual(steps, 8)
        self.assertIsNone(decision)

    def test_adaptive_step_budget_with_samples_extends(self):
        req = SimpleNamespace(depth_tier="medium", difficulty="")
        steps, decision = ACI.adaptive_step_budget(
            req, None, 8, samples=positive_samples(), batch=2)
        self.assertEqual(steps, 34)
        self.assertEqual(decision["extra_steps"], 2)

    def test_existing_step_budget_behavior_unchanged(self):
        self.assertEqual(ACI.resolve_max_steps(None, None, 8), 8)
        self.assertEqual(ACI.resolve_max_steps(12, "heavy", 8), 12)
        self.assertEqual(ACI.resolve_max_steps(None, "heavy", 8), 64)
        req = SimpleNamespace(depth_tier="lite", difficulty="")
        self.assertEqual(ACI.request_step_budget(req, None, 8), 16)
        self.assertEqual(ACI.request_step_budget(req, 5, 8), 5)

    def test_step_progress_sample_and_extension(self):
        ok = ACI.step_progress_sample("edit_file", {"path": "a.py"}, "OK: wrote")
        self.assertEqual(ok["passed_checks_delta"], 1)
        self.assertEqual(ok["artifacts_delta"], 1)
        self.assertEqual(ok["errors_delta"], 0)
        bad = ACI.step_progress_sample(
            "edit_file", {"path": "a.py"}, "ERROR: nope")
        self.assertEqual(bad["errors_delta"], 1)
        self.assertTrue(bad["failure_fingerprints"])
        self.assertEqual(ACI.extend_steps_on_progress(3, []), 3)
        self.assertEqual(ACI.extend_steps_on_progress(3, [ok] * 4), 7)

    def test_repeat_guard_behavior_unchanged(self):
        guard = ACI.RepeatGuard()
        self.assertEqual(guard.observe("edit_file", {"a": 1}, "ERROR x"), "")
        self.assertEqual(guard.observe("edit_file", {"a": 1}, "ERROR y"), "")
        warning = guard.observe("edit_file", {"a": 1}, "ERROR z")
        self.assertIn("连续 3 次", warning)
        self.assertEqual(guard.observe("edit_file", {"a": 1}, "OK"), "")
        self.assertIsNone(guard._key)


class FlowFacadeTests(unittest.TestCase):
    def test_public_api_exported(self):
        for name in ("compute_velocity", "adaptive_step_extension",
                     "score_leverage_and_route", "velocity_halt_signal",
                     "extend_step_budget"):
            self.assertTrue(hasattr(FLOW_VC, name), name)
        self.assertIs(FLOW_VC.compute_velocity, VC.compute_velocity)
        self.assertIs(
            FLOW_VC.score_leverage_and_route, VC.score_leverage_and_route)


class QuadEscalationWiringTests(unittest.TestCase):
    def test_velocity_context_none_on_positive_slope(self):
        self.assertIsNone(QE.velocity_escalation_context(positive_samples()))

    def test_velocity_context_on_halt(self):
        context = QE.velocity_escalation_context(
            repeated_failure_samples(),
            node_signals={"foundation_synthesis": True, "fanout": 8})
        self.assertIsNotNone(context)
        self.assertTrue(context["halt"])
        self.assertEqual(context["stage"], "same_error_diag")
        self.assertIn(context["route"], ("frontier", "strong", "standard", "economy"))
        self.assertIn("priority_score", context)

    def test_build_payload_omits_velocity_by_default(self):
        ctx = SimpleNamespace(topic="t", max_check_rounds=2)
        fresh = SimpleNamespace(
            unit_id="u", rounds={}, epoch=1, rev=1)
        payload = QE._build_fail_payload(
            ctx, fresh, cause="c", label="C1", reason="r",
            verdict={"reasons": ["x"]}, source_ids=None,
            failed_from="executing")
        self.assertNotIn("velocity", payload)

    def test_build_payload_persists_velocity_context(self):
        ctx = SimpleNamespace(topic="t", max_check_rounds=2)
        fresh = SimpleNamespace(
            unit_id="u", rounds={}, epoch=1, rev=1)
        velocity = QE.velocity_escalation_context(repeated_failure_samples())
        payload = QE._build_fail_payload(
            ctx, fresh, cause="c", label="C1", reason="r",
            verdict={"reasons": ["x"]}, source_ids=None,
            failed_from="executing", velocity=velocity)
        self.assertEqual(payload["velocity"]["route"], velocity["route"])
        self.assertEqual(
            payload["velocity"]["zero_gain_streak"],
            velocity["zero_gain_streak"])


if __name__ == "__main__":
    unittest.main()
