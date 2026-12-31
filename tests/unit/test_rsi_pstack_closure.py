import importlib.util
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

QD = importlib.import_module("agent_stack.flow.quad_decomposition")
DISC = importlib.import_module("agent_stack.flow.discovery")
CAL = importlib.import_module("agent_stack.flow.calibration")
EE = importlib.import_module("agent_stack.flow.evolution_experiment")
GC = importlib.import_module("agent_stack.flow.gate_candidates")
AU = importlib.import_module("agent_stack.flow.autonomy")
AS = importlib.import_module("agent_stack.flow.autonomy_seed")
from agent_stack.contracts import Finding

_LINT_SPEC = importlib.util.spec_from_file_location(
    "b3_lint", ROOT / "scripts" / "lint.py")
LINT = importlib.util.module_from_spec(_LINT_SPEC)
_LINT_SPEC.loader.exec_module(LINT)

GOAL = "把仓库部署脚本全部迁移到新框架并保证全量测试绿直到上线"


def _plan(restate_goal):
    return {"schema": QD.MICRO_SCHEMA,
            "restate": {"goal": restate_goal, "success": "部署成功"},
            "tasks": []}


class RsiPstackClosureTests(unittest.TestCase):
    def test_restate_verbatim_goal_is_rejected(self):
        problems = QD.micro_problems(_plan(GOAL), [], goal=GOAL)
        self.assertTrue(any("逐字相同" in x for x in problems), problems)
        paraphrased = QD.micro_problems(
            _plan("目标是用新框架重写部署链路，并以全量回归保持绿灯为验收"),
            [], goal=GOAL)
        self.assertFalse(any("逐字相同" in x for x in paraphrased),
                         paraphrased)
        short = QD.micro_problems(
            _plan("同一个很短的照抄"),
            [], goal="同一个很短的照抄")
        self.assertFalse(any("逐字相同" in x for x in short), short)

    def test_discovery_gap_slices_recorded_as_blocked(self):
        scopes = [{"title": "现状盘点"}, {"title": "竞品对比"},
                  {"title": "落地路径"}]
        good = Finding(problem="有结论", evidence=["file:1"], proposal="做 X")
        hollow = Finding(problem="", evidence=[], proposal="",
                         risks=[], alternatives=[])
        merged = DISC._merge_findings([good, None, hollow], scopes, seed="s")
        blocked = [r for r in merged.risks if "BLOCKED/INCONCLUSIVE" in r]
        self.assertTrue(any("竞品对比" in r and "无产出" in r for r in blocked),
                        merged.risks)
        self.assertTrue(any("落地路径" in r and "空壳" in r for r in blocked),
                        merged.risks)
        self.assertEqual(len(blocked), 2, merged.risks)
        self.assertTrue(all("现状盘点" not in r for r in blocked),
                        merged.risks)

    def test_lint_blocks_benchmark_leakage_in_autonomy_modules(self):
        probe = (ROOT / "src" / "agent_stack" / "flow" / "calibration.py")
        hit = LINT.check_benchmark_leakage(probe, 'X = "equal-budget-pilot"\n')
        self.assertTrue(hit and hit[0]["kind"] == "benchmark_leak", hit)
        guided = LINT._with_guide(dict(hit[0]))
        self.assertIn("修复指引", guided["msg"], guided)
        self.assertIn("评测集", guided["msg"])
        self.assertIn("line", hit[0])
        clean = LINT.check_benchmark_leakage(
            probe, 'X = "verified-work"\nY = 1\n')
        self.assertEqual(clean, [])
        outside = LINT.check_benchmark_leakage(
            ROOT / "src" / "agent_stack" / "ops" / "checker.py",
            'Y = "equal-budget-pilot"\n')
        self.assertEqual(outside, [])

    def test_l0_lock_rejects_more_than_two_paths(self):
        ok, _ = EE.l0_lock_ok({"touched_paths": ["a.py", "b.py"]})
        self.assertTrue(ok)
        bad, why = EE.l0_lock_ok(
            {"touched_paths": ["a.py", "b.py", "c.py"]})
        self.assertFalse(bad)
        self.assertIn("L0>2", why)
        ok2, _ = EE.l0_lock_ok({"touched_paths": []})
        self.assertTrue(ok2)

    def test_preview_tune_rejects_cost_worsening(self):
        def row(net, outcome, tokens):
            return {"predicted_net": net, "outcome": outcome,
                    "tokens_in": tokens,
                    "shape": "fanout" if net >= 0.02 else "solo"}
        worse_rows = ([row(0.05, "completed", 100) for _ in range(20)]
                      + [row(0.01, "completed", 10) for _ in range(5)]
                      + [row(0.01, "failed", 1000) for _ in range(25)])
        worse = CAL.preview_tune(worse_rows,
                                 {"delegation_net_threshold": 0.0})
        self.assertFalse(worse["ok"], worse)
        self.assertGreater(worse.get("cost_ratio", 0), 1.5)
        self.assertIn("恶化", worse["why"])
        better_rows = ([row(0.05, "completed", 100) for _ in range(20)]
                       + [row(0.01, "completed", 10) for _ in range(30)])
        better = CAL.preview_tune(better_rows,
                                  {"delegation_net_threshold": 0.0})
        self.assertTrue(better["ok"], better)
        no_signal = CAL.preview_tune(
            [row(0.05, "failed", 10)], {"delegation_net_threshold": 0.0})
        self.assertTrue(no_signal["ok"], no_signal)

    def test_bounty_quota_7030(self):
        home = tempfile.mkdtemp(prefix="rsi-bounty-")
        env = {"AGENT_STACK_HOME": home,
               "AGENT_STACK_TOPICS": home + "/topics",
               "AGENT_STACK_LIFE_DIR": home + "/life",
               "AGENT_STACK_WORKTREES": home + "/wt",
               "AGENT_STACK_TEST": "1"}
        with patch.dict(os.environ, env):
            class FakeStore:
                def list(self, phase=None):
                    return []
            for i in range(12):
                self.assertTrue(AU.push_bounty(
                    f"fp-seed-{i:02d}", count=5, topics=3,
                    source="manager"))
            picks = []
            for i in range(50):
                st = AU.load_state()
                bounty = AS._bounty_seed(st)
                st["bounty_picks"] = int(st.get("bounty_picks") or 0) + 1
                if bounty is not None:
                    picks.append("bounty")
                    st["bounty_used"] = int(st.get("bounty_used") or 0) + 1
                    fp = str(bounty[0]).split("缺陷指纹 ", 1)[-1].split(" ", 1)[0]
                    st["bounties"] = [b for b in (st.get("bounties") or [])
                                      if str(b.get("fingerprint")) != fp]
                else:
                    picks.append("rotation")
                AU._save(st)
                AU.push_bounty(f"fp-refill-{i:03d}", count=5, topics=3)
            self.assertEqual(AU.load_state()["bounty_picks"], 50)
            ratio = picks.count("bounty") / len(picks)
            self.assertGreaterEqual(ratio, 0.65, picks)
            self.assertLessEqual(ratio, 0.75, picks)

    def test_gate_candidate_verify_positive_and_zero_false_positive(self):
        cand = GC.make_candidate(kind="lint", target="defect:fp-x",
                                 description="拦截 fp-x 复发",
                                 fingerprint="fp-x")
        ok = GC.verify_candidate(
            cand, fault_samples=["log shows fp-x happened"],
            live_samples=["clean source without the marker"])
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["fault_samples"], 1)
        self.assertEqual(ok["live_samples"], 1)
        miss = GC.verify_candidate(
            cand, fault_samples=["unrelated failure"],
            live_samples=["clean"])
        self.assertFalse(miss["ok"], miss)
        self.assertTrue(miss.get("missed"))
        fp = GC.verify_candidate(
            cand, fault_samples=["hits fp-x"],
            live_samples=["source mentioning fp-x accidentally"])
        self.assertFalse(fp["ok"], fp)
        self.assertTrue(fp.get("false_positives"))
        empty = GC.verify_candidate(cand, fault_samples=[], live_samples=[])
        self.assertFalse(empty["ok"], empty)
        self.assertIn("无样本", empty.get("why") or "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
