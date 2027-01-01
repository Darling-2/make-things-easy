#!/usr/bin/env python3
"""Ring 0 / Ring 1 同心权限圈与 Dream-RSI 受控策略自进化。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
