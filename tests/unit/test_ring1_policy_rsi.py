#!/usr/bin/env python3
"""Ring 0 / Ring 1 同心权限圈与 Dream-RSI 受控策略自进化。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import calibration as CAL  # noqa: E402
from agent_stack.flow import context_allocation as CA  # noqa: E402
from agent_stack.flow import evolution as EV  # noqa: E402
from agent_stack.flow import plan_weights as PW  # noqa: E402
from agent_stack.flow import policy_ring as PR  # noqa: E402

T0 = 1_700_000_000.0
SIGNALS = {
    "independent_slices": 0.75, "coupling": 0.2,
    "interface_clarity": 0.9, "shared_state": 0.2,
    "context_load": 0.3, "uncertainty": 0.3,
    "verifiability": 0.8, "risk": 0.2,
}


def _prop(pid, **kw):
    base = {
        "id": pid, "source": "manager", "author": "manager",
        "origin_kind": "internal", "track": EV.TRACK_INV,
        "problem": "校准 Ring 1 策略旋钮以提高委派效率",
        "proposal": "调整 config/policy-knobs.json 的数值旋钮",
        "evidence": ["历史账本统计"], "expected_benefit": "少返工 3 次",
        "cost": "small", "risks": [], "theme": "policy",
        "touched_paths": [PR.POLICY_KNOBS_PATH],
    }
    base.update(kw)
    return base


def _unit(uid, parent, phase, children, tokens, share, signals=None):
    return {
        "unit_id": uid, "parent_id": parent, "phase": phase,
        "goal": f"目标 {uid}", "children_ids": children,
        "usage": {"tokens_in": tokens, "tokens_out": 0},
        "spec": {"budget_share": share, "signals": signals or {}},
        "rounds": {}, "checks": {},
    }


def _write_world_pool(home: Path) -> None:
    nodes = home / "topics" / "t-ring-world" / "nodes"
    for uid in ("root", "c1", "c2"):
        (nodes / uid).mkdir(parents=True)
    (nodes / "root" / "unit.json").write_text(json.dumps(
        _unit("root", None, "COMPLETED", ["c1", "c2"], 1200, 1.0, SIGNALS)),
        encoding="utf-8")
    (nodes / "c1" / "unit.json").write_text(json.dumps(
        _unit("c1", "root", "COMPLETED", [], 500, 0.4)), encoding="utf-8")
    (nodes / "c2" / "unit.json").write_text(json.dumps(
        _unit("c2", "root", "COMPLETED", [], 500, 0.4)), encoding="utf-8")
    (nodes / "root" / "phase1_plan.json").write_text(json.dumps(
        {"parallel_enabled": True, "max_parallel": 2}), encoding="utf-8")
    decision = {
        "schema": "decomposition_v2", "subdivide": True,
        "children": [
            {"name": "slice-a", "kind": "build", "goal": "切片 A",
             "deliverable": "a.py", "write_set": ["a.py"],
             "verify_commands": ["python3 -c 'assert True'"],
             "interface": "A", "acceptance": "通过",
             "budget_share": 0.4, "estimates": {"tokens": 300}},
            {"name": "slice-b", "kind": "build", "goal": "切片 B",
             "deliverable": "b.py", "write_set": ["b.py"],
             "verify_commands": ["python3 -c 'assert True'"],
             "interface": "B", "acceptance": "通过",
             "budget_share": 0.4, "estimates": {"tokens": 300}},
        ],
        "economics": {"grounded_signals": SIGNALS, "signals": SIGNALS},
    }
    (nodes / "root" / "phase4_subdivision.json").write_text(
        json.dumps(decision), encoding="utf-8")


class Ring1PolicyRsiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ring1-rsi-")
        self.home = Path(self.tmp.name)
        self.ledger = self.home / "ledger.jsonl"
        self._env = {
            "AGENT_STACK_HOME": os.environ.get("AGENT_STACK_HOME"),
            "AGENT_STACK_LIFE_DIR": os.environ.get("AGENT_STACK_LIFE_DIR"),
            "AGENT_STACK_EVOLUTION_LEDGER": os.environ.get(
                "AGENT_STACK_EVOLUTION_LEDGER"),
        }
        os.environ["AGENT_STACK_HOME"] = str(self.home)
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.home / "life")
        os.environ["AGENT_STACK_EVOLUTION_LEDGER"] = str(self.ledger)
        _write_world_pool(self.home)

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _record(self, props, now=T0):
        return EV.record_proposals(props, now=now, path=self.ledger)

    def test_ring0_frozen_and_eval_blocked_with_needs_human(self):
        patterns = PR.ring0_patterns()
        frozen = json.loads((ROOT / "config" / "frozen.json").read_text(
            encoding="utf-8"))["frozen"]
        self.assertTrue(set(frozen) <= set(patterns))
        self.assertIn(PR.EVAL_RING0_PATTERN, patterns)
        for pid, path in (("r0-a", "config/frozen.json"),
                          ("r0-b", "src/agent_stack/runtime/sandbox.py"),
                          ("r0-c", "eval/equal_budget.json")):
            scored = EV.score_proposal(_prop(pid, touched_paths=[path]),
                                       frozen=[])
            self.assertEqual(scored["score"], -999.0, pid)
            self.assertTrue(scored["needs_human"], pid)
            self.assertFalse(scored["eligible"], pid)
            self.assertEqual(scored["risk_grade"], "defer")

    def test_track_dom_forbidden_to_touch_ring1(self):
        dom = _prop("dom-1", track=EV.TRACK_DOM,
                    origin_kind="external", source="explorer",
                    author="explorer", touched_paths=[PR.POLICY_KNOBS_PATH])
        scored = EV.score_proposal(dom, frozen=[])
        self.assertEqual(scored["score"], -999.0)
        self.assertFalse(scored["eligible"])
        self.assertIn("DOM", scored["why"])
        out = self._record([dom])
        self.assertEqual(out["added"], [])
        self.assertTrue(any("DOM" in s["reason"] for s in out["suppressed"]))
        self.assertFalse(PR.is_ring1_candidate(dom))

    def test_ring1_out_of_domain_and_normalization_rejected(self):
        bad = _prop("knob-oob", candidate_knobs={
            "delegation_net_threshold": 0.5})
        scored = EV.score_proposal(bad, frozen=[])
        self.assertEqual(scored["score"], -999.0)
        self.assertFalse(scored["eligible"])
        self.assertIn("越界", scored["why"])
        out = self._record([bad])
        self.assertEqual(out["added"], [])
        unnormalized = _prop("knob-norm", candidate_knobs={"economics": 0.35})
        scored2 = EV.score_proposal(unnormalized, frozen=[])
        self.assertEqual(scored2["score"], -999.0)
        self.assertIn("归一化守恒", scored2["why"])
        unknown = _prop("knob-unknown", candidate_knobs={"os.system": 1})
        self.assertFalse(EV.score_proposal(unknown, frozen=[])["eligible"])

    def test_ring1_sparse_slot_lock_max_three_keys(self):
        four = _prop("knob-4keys", candidate_knobs={
            "floor_failed": 250, "floor_critical": 210,
            "floor_normal": 90, "floor_leaf": 50})
        scored = EV.score_proposal(four, frozen=[])
        self.assertEqual(scored["score"], -999.0)
        self.assertFalse(scored["eligible"])
        self.assertIn("稀疏槽位锁", scored["why"])
        out = self._record([four])
        self.assertEqual(out["added"], [])
        self.assertTrue(any("稀疏槽位锁" in s["reason"]
                            for s in out["suppressed"]))

    def test_dream_rsi_replay_ok_false_hard_reject(self):
        bad = _prop("rsi-miscut", candidate_knobs={
            "fanout_min_slices": 0.85})
        scored = EV.score_proposal(bad, frozen=[])
        self.assertEqual(scored["score"], -999.0)
        self.assertFalse(scored["eligible"])
        self.assertFalse(scored["needs_human"])
        self.assertIn("世界池重放拒止", scored["why"])
        self.assertIn("误砍历史成功并行分支", scored["why"])
        out = self._record([bad])
        self.assertEqual(out["added"], [])
        self.assertTrue(any("世界池重放拒止" in s["reason"]
                            for s in out["suppressed"]))

    def test_dream_rsi_replay_ok_true_grants_ring1_guarded(self):
        good = _prop("rsi-ok", candidate_knobs={
            "delegation_net_threshold": 0.03})
        scored = EV.score_proposal(good, frozen=[])
        self.assertTrue(scored["eligible"])
        self.assertFalse(scored["needs_human"])
        self.assertEqual(scored["risk_grade"], EV.RING1_GRADE)
        self.assertTrue(scored["ring1_replay"]["ok"])
        out = self._record([good])
        self.assertEqual(len(out["added"]), 1)
        self.assertEqual(out["added"][0]["candidate_knobs"],
                         {"delegation_net_threshold": 0.03})
        best = EV.select_next(frozen=[])
        self.assertIsNotNone(best)
        self.assertEqual(best["id"], "rsi-ok")
        self.assertEqual(best["risk_grade"], EV.RING1_GRADE)

    def test_defaults_match_live_constants_bit_for_bit(self):
        expected_weights = {
            "economics": 0.30, "coverage": 0.20, "write_disjoint": 0.15,
            "critical_path": 0.10, "estimate_fit": 0.10,
            "contract_completeness": 0.05, "evidence_coverage": 0.10,
        }
        self.assertEqual(PW.WEIGHTS, expected_weights)
        self.assertEqual(PW.DEFAULTS, expected_weights)
        self.assertEqual(PW.effective_weights(), expected_weights)
        ctx = CA.effective_context_weights()
        self.assertEqual(ctx["floor_failed"], CA.FLOOR_FAILED)
        self.assertEqual(ctx["floor_critical"], CA.FLOOR_CRITICAL)
        self.assertEqual(ctx["floor_normal"], CA.FLOOR_NORMAL)
        self.assertEqual(ctx["floor_leaf"], CA.FLOOR_LEAF)
        self.assertEqual(CA.row_weight({})["weight"], 1.0)
        self.assertEqual(CA.row_weight({})["floor"], CA.FLOOR_LEAF)
        cfg = PR.load_policy_knobs()
        for key, value in CAL.DEFAULTS.items():
            self.assertEqual(
                cfg["delegation_thresholds"][key]["value"], value)
            self.assertEqual(list(
                cfg["delegation_thresholds"][key]["domain"]),
                list(CAL.BOUNDS[key]))

    def test_config_normalization_and_explicit_domains(self):
        cfg = PR.load_policy_knobs()
        self.assertEqual(cfg["schema"], PR.POLICY_KNOBS_SCHEMA)
        total = 0.0
        for section in PR.SECTIONS:
            self.assertTrue(cfg[section])
            for key, entry in cfg[section].items():
                domain = entry["domain"]
                self.assertEqual(len(domain), 2)
                self.assertLessEqual(domain[0], entry["value"])
                self.assertLessEqual(entry["value"], domain[1])
                if section == "plan_weights":
                    total += entry["value"]
        self.assertEqual(total, 1.0)
        self.assertEqual(PR.knob_domains()["delegation_net_threshold"],
                         (0.0, 0.10))

    def test_proposal_whitelist_keeps_candidate_knobs(self):
        from agent_stack.flow import autonomy_roles as AR
        from agent_stack.flow import autonomy_state as AS
        self.assertIn("candidate_knobs", AR.PROPOSAL_FIELDS)
        prop = _prop("wl-1", state="proposed", candidate_knobs={
            "delegation_net_threshold": 0.03})
        projected = AS._project_proposal(EV, prop, {})
        self.assertEqual(projected["candidate_knobs"],
                         {"delegation_net_threshold": 0.03})

    def test_ring1_delegation_thresholds_take_effect(self):
        self.assertEqual(CAL.effective_defaults(), CAL.DEFAULTS)
        self.assertEqual(CAL.current(path=self.home / "no-state.json"),
                         CAL.DEFAULTS)
        cfg = json.loads((ROOT / "config" / "policy-knobs.json").read_text(
            encoding="utf-8"))
        cfg["delegation_thresholds"]["delegation_net_threshold"]["value"] = 0.04
        overrides = self.home / "config" / "policy-knobs.json"
        overrides.parent.mkdir(parents=True, exist_ok=True)
        overrides.write_text(json.dumps(cfg), encoding="utf-8")
        original = PR.config_file
        PR.config_file = lambda name="": (overrides if name == "policy-knobs.json"
                                          else original(name))
        try:
            self.assertEqual(CAL.effective_defaults()[
                "delegation_net_threshold"], 0.04)
            self.assertEqual(CAL.current(path=self.home / "no-state.json")[
                "delegation_net_threshold"], 0.04)
            thresholds, _weights, _budget, ignored = CAL._world_split_knobs({})
            self.assertEqual(thresholds["delegation_net_threshold"], 0.04)
            self.assertEqual(ignored, [])
        finally:
            PR.config_file = original


class Ring1ApplyRollbackTests(unittest.TestCase):
    """建议转提案 → 原子应用 → 观察窗退化自动回滚 全闭环钉子。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ring1-apply-")
        self.home = Path(self.tmp.name)
        self.ledger = self.home / "ledger.jsonl"
        self._env = {
            "AGENT_STACK_HOME": os.environ.get("AGENT_STACK_HOME"),
            "AGENT_STACK_LIFE_DIR": os.environ.get("AGENT_STACK_LIFE_DIR"),
            "AGENT_STACK_EVOLUTION_LEDGER": os.environ.get(
                "AGENT_STACK_EVOLUTION_LEDGER"),
        }
        os.environ["AGENT_STACK_HOME"] = str(self.home)
        os.environ["AGENT_STACK_LIFE_DIR"] = str(self.home / "life")
        os.environ["AGENT_STACK_EVOLUTION_LEDGER"] = str(self.ledger)
        _write_world_pool(self.home)
        self.knobs = self._copy_knobs()

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _copy_knobs(self) -> Path:
        target = self.home / "config" / "policy-knobs.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            (ROOT / "config" / "policy-knobs.json").read_bytes())
        return target

    def _record(self, props, now=T0):
        return EV.record_proposals(props, now=now, path=self.ledger)

    def _patch_config_file(self) -> None:
        target = self.knobs
        original = PR.config_file
        PR.config_file = lambda name="": (
            target if name == "policy-knobs.json" else original(name))
        self.addCleanup(setattr, PR, "config_file", original)

    def _entry_value(self, key: str):
        cfg = json.loads(self.knobs.read_text(encoding="utf-8"))
        for section in PR.SECTIONS:
            if key in cfg[section]:
                return cfg[section][key]["value"]
        return None

    def test_apply_and_rollback_roundtrip_bytes(self):
        before = self.knobs.read_bytes()
        res = PR.apply_candidate_knobs(
            {"delegation_net_threshold": 0.04, "fanout_min_slices": 0.7},
            path=self.knobs, reason="t")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reason"], "t")
        self.assertEqual(res["applied"],
                         {"delegation_net_threshold": 0.04,
                          "fanout_min_slices": 0.7})
        self.assertEqual(res["previous"],
                         {"delegation_net_threshold": 0.02,
                          "fanout_min_slices": 0.65})
        after = json.loads(self.knobs.read_text(encoding="utf-8"))
        orig = json.loads(before.decode("utf-8"))
        self.assertEqual(after["schema"], orig["schema"])
        for section in PR.SECTIONS:
            for key, entry in orig[section].items():
                self.assertEqual(list(after[section][key]["domain"]),
                                 list(entry["domain"]), key)
                if key not in res["applied"]:
                    self.assertEqual(after[section][key]["value"],
                                     entry["value"], key)
        self.assertEqual(after["delegation_thresholds"]
                         ["delegation_net_threshold"]["value"], 0.04)
        rb = PR.rollback_knobs(res["previous"], path=self.knobs)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(rb["restored"], res["previous"])
        self.assertEqual(rb["skipped"], [])
        self.assertEqual(self.knobs.read_bytes(), before)

    def test_apply_rejections_leave_file_untouched(self):
        before = self.knobs.read_bytes()
        cases = [
            {"delegation_net_threshold": 0.5},
            {"no_such_knob": 1},
            {"floor_failed": 250, "floor_critical": 210,
             "floor_normal": 90, "floor_leaf": 50},
            {"economics": 0.5},
        ]
        for cand in cases:
            res = PR.apply_candidate_knobs(cand, path=self.knobs)
            self.assertFalse(res["ok"], cand)
            self.assertTrue(res.get("why"), cand)
            self.assertEqual(self.knobs.read_bytes(), before, cand)

    def test_rollback_idempotent_and_invalid_snapshot(self):
        res = PR.apply_candidate_knobs(
            {"delegation_net_threshold": 0.04}, path=self.knobs)
        self.assertTrue(res["ok"], res)
        rb1 = PR.rollback_knobs(res["previous"], path=self.knobs)
        self.assertTrue(rb1["ok"], rb1)
        self.assertEqual(rb1["restored"], res["previous"])
        rb2 = PR.rollback_knobs(res["previous"], path=self.knobs)
        self.assertTrue(rb2["ok"], rb2)
        self.assertEqual(rb2["restored"], {})
        self.assertEqual(rb2["skipped"], ["delegation_net_threshold"])
        bad_unknown = PR.rollback_knobs({"nope": 1}, path=self.knobs)
        self.assertFalse(bad_unknown["ok"])
        bad_oob = PR.rollback_knobs(
            {"delegation_net_threshold": 0.9}, path=self.knobs)
        self.assertFalse(bad_oob["ok"])
        self.assertIn("越界", bad_oob["why"])
        empty = PR.rollback_knobs({}, path=self.knobs)
        self.assertFalse(empty["ok"])

    def test_apply_atomic_when_replace_fails(self):
        before = self.knobs.read_bytes()
        with mock.patch("agent_stack.flow.policy_ring.os.replace",
                        side_effect=OSError("boom")):
            res = PR.apply_candidate_knobs(
                {"delegation_net_threshold": 0.04}, path=self.knobs)
        self.assertFalse(res["ok"])
        self.assertEqual(self.knobs.read_bytes(), before)
        leftovers = [p.name for p in self.knobs.parent.iterdir()
                     if p.name != self.knobs.name]
        self.assertEqual(leftovers, [])

    def test_landing_snapshots_previous_knobs_for_ring1(self):
        from agent_stack.flow import autonomy as A
        self._patch_config_file()
        out = self._record([_prop("land-ok", candidate_knobs={
            "delegation_net_threshold": 0.03})])
        self.assertEqual(len(out["added"]), 1)
        A._record_proposal_outcome(None, "land-ok", True, "topic-land",
                                   store=None)
        rows = {p["id"]: p for p in EV.proposals()}
        self.assertEqual(rows["land-ok"]["state"], "selected")
        exp = rows["land-ok"].get("experiment") or {}
        self.assertEqual(exp.get("previous_knobs"),
                         {"delegation_net_threshold": 0.02})
        self.assertEqual(exp.get("applied_knobs"),
                         {"delegation_net_threshold": 0.03})
        self.assertTrue(exp.get("knobs_applied_at"))
        self.assertEqual(self._entry_value("delegation_net_threshold"), 0.03)

    def test_landing_non_ring1_skips_apply(self):
        from agent_stack.flow import autonomy as A
        self._patch_config_file()
        before = self.knobs.read_bytes()
        out = self._record([_prop("land-plain",
                                  touched_paths=["docs/notes.md"])])
        self.assertEqual(len(out["added"]), 1)
        A._record_proposal_outcome(None, "land-plain", True, "topic-plain",
                                   store=None)
        rows = {p["id"]: p for p in EV.proposals()}
        self.assertEqual(rows["land-plain"]["state"], "selected")
        self.assertNotIn("previous_knobs",
                         rows["land-plain"].get("experiment") or {})
        self.assertEqual(self.knobs.read_bytes(), before)

    def test_regressed_ring1_auto_rollback_via_reconcile(self):
        from agent_stack.flow import autonomy as A
        self._patch_config_file()
        out = self._record([_prop("auto-rb", candidate_knobs={
            "delegation_net_threshold": 0.03})])
        self.assertEqual(len(out["added"]), 1)
        A._record_proposal_outcome(None, "auto-rb", True, "topic-auto-rb",
                                   store=None)
        self.assertEqual(self._entry_value("delegation_net_threshold"), 0.03)
        self.assertTrue(EV.audit_proposal("auto-rb", {
            "metric": "success_rate", "baseline": 0.8, "target": 0.9,
            "window_days": 7, "min_samples": 1}))
        real_now = time.time()
        self.assertTrue(EV.mark_outcome(
            "auto-rb", landed=True, outcome={"topic": "topic-auto-rb"},
            now=real_now - 8 * 86400))
        metrics = {"window_recent": {"success_rate": 0.5, "judged": 30}}
        with mock.patch(
                "agent_stack.flow.autonomy_roles.collect_internal_metrics",
                return_value=metrics):
            A.reconcile_evolution(None)
        rows = {p["id"]: p for p in EV.proposals()}
        self.assertEqual(rows["auto-rb"]["verification"]["verdict"],
                         "regressed")
        exp = rows["auto-rb"]["experiment"]
        self.assertEqual(exp.get("knobs_rolled_back"),
                         ["delegation_net_threshold"])
        self.assertTrue((exp.get("rollback_result") or {}).get("ok"))
        self.assertEqual(self._entry_value("delegation_net_threshold"), 0.02)
        fixes = [p for p in EV.pending() if p["id"] == "rollback-auto-rb"]
        self.assertEqual(len(fixes), 1)
        self.assertIn("已自动回滚", fixes[0]["problem"])
        self.assertIn("仅需复盘", fixes[0]["proposal"])

    def test_auto_rollback_guard_and_failure_paths(self):
        from agent_stack.flow import autonomy as A
        self._patch_config_file()
        before = self.knobs.read_bytes()
        none_case = A._auto_rollback_ring1_knobs(
            {"id": "x3", "experiment": {}}, lambda m: None)
        self.assertIsNone(none_case)
        fail_unknown = A._auto_rollback_ring1_knobs(
            {"id": "x1", "risk_grade": "ring1_guarded",
             "experiment": {"previous_knobs": {"nope": 1}}},
            lambda m: None)
        self.assertIsNotNone(fail_unknown)
        self.assertFalse(fail_unknown["ok"])
        fail_oob = A._auto_rollback_ring1_knobs(
            {"id": "x2", "track": "INV",
             "touched_paths": [PR.POLICY_KNOBS_PATH],
             "candidate_knobs": {"delegation_net_threshold": 0.05},
             "experiment": {"previous_knobs":
                            {"delegation_net_threshold": 0.9}}},
            lambda m: None)
        self.assertIsNotNone(fail_oob)
        self.assertFalse(fail_oob["ok"])
        self.assertIn("越界", fail_oob["why"])
        self.assertEqual(self.knobs.read_bytes(), before)

    def test_bridge_weight_suggestion_to_proposal(self):
        sug = {"signal": "evidence_coverage",
               "success_diff_high_minus_low": 0.18,
               "rework_diff_low_minus_high": 0.4,
               "n_low": 8, "n_high": 9, "action": "review_weight",
               "note": "高桶显著更好，建议上调该维度权重",
               "weight": {"key": "evidence_coverage", "current": 0.10,
                          "suggested": 0.13}}
        prop = EV.proposal_from_weight_suggestion(sug, path=self.knobs)
        self.assertIsNotNone(prop)
        self.assertEqual(prop["track"], EV.TRACK_INV)
        self.assertEqual(prop["touched_paths"], [PR.POLICY_KNOBS_PATH])
        self.assertEqual(prop["source"], "calibration")
        self.assertEqual(prop["analyzer"], "deterministic")
        self.assertEqual(prop["theme"], "calibration")
        self.assertEqual(prop["cost"], "small")
        self.assertTrue(prop["evidence"])
        cand = prop["candidate_knobs"]
        self.assertEqual(set(cand), {"evidence_coverage", "economics"})
        self.assertAlmostEqual(cand["evidence_coverage"], 0.13, places=9)
        self.assertAlmostEqual(cand["economics"], 0.27, places=9)
        self.assertLessEqual(len(cand), PR.RING1_MAX_KEYS)
        plan_keys = PR.section_keys("plan_weights", path=self.knobs)
        defaults = PR.flat_defaults(path=self.knobs)
        total = sum(cand.get(k, defaults[k]) for k in plan_keys)
        self.assertAlmostEqual(total, 1.0, places=9)
        ok, why, _info = PR.validate_candidate_knobs(cand, path=self.knobs)
        self.assertTrue(ok, why)

    def test_bridge_none_cases(self):
        base = {"signal": "evidence_coverage",
                "success_diff_high_minus_low": 0.18,
                "rework_diff_low_minus_high": 0.4,
                "n_low": 8, "n_high": 9, "action": "review_weight",
                "note": "n"}
        self.assertIsNone(EV.proposal_from_weight_suggestion(
            {"signal": "plan_score",
             "success_diff_high_minus_low": 0.2,
             "rework_diff_low_minus_high": None,
             "n_low": 8, "n_high": 9, "action": "review_weight",
             "note": "n"}, path=self.knobs))
        self.assertIsNone(EV.proposal_from_weight_suggestion(
            {**base, "weight": {"key": "delegation_net_threshold",
                                "current": 0.02, "suggested": 0.05}},
            path=self.knobs))
        self.assertIsNone(EV.proposal_from_weight_suggestion(
            {**base, "weight": {"key": "evidence_coverage",
                                "current": 0.10, "suggested": -0.05}},
            path=self.knobs))
        self.assertIsNone(EV.proposal_from_weight_suggestion(
            {**base, "weight": {"key": "evidence_coverage",
                                "current": 0.10, "suggested": 0.10}},
            path=self.knobs))
        self.assertIsNone(EV.proposal_from_weight_suggestion(
            {**base, "weight": {"key": "economics", "current": 0.30,
                                "suggested": 1.0}}, path=self.knobs))
        self.assertIsNone(EV.proposal_from_weight_suggestion(
            {}, path=self.knobs))


if __name__ == "__main__":
    unittest.main()
