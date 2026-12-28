import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from agent_stack.flow.progress_ledger import assess, novelty
from agent_stack.contracts.unit_spec import cognitive_type, normalize_spec

class ProgressLedgerTests(unittest.TestCase):
    def test_stall_escalates_on_repeated_defect(self):
        rows = [{"outcome": "fail", "defect_fingerprint": "abc", "tokens": 100}] * 4
        r = assess(rows)
        self.assertTrue(r["stall"]); self.assertEqual(r["action"], "escalate")
    def test_healthy_continues(self):
        rows = [{"outcome": "pass"}, {"outcome": "fail", "defect_fingerprint": "x"}]
        self.assertEqual(assess(rows)["action"], "continue")
    def test_resolved_repeated_defect_clears_stall(self):
        rows = ([{"outcome": "fail", "defect_fingerprint": "abc"}] * 3
                + [{"outcome": "pass"}])
        r = assess(rows)
        self.assertFalse(r["stall"]); self.assertEqual(r["action"], "continue")
        self.assertEqual(r["repeated_fingerprints"], [])
    def test_active_repeated_after_success_replans(self):
        rows = ([{"outcome": "fail", "defect_fingerprint": "abc"}] * 3
                + [{"outcome": "pass"}]
                + [{"outcome": "fail", "defect_fingerprint": "abc"}] * 3)
        r = assess(rows)
        self.assertTrue(r["stall"]); self.assertEqual(r["action"], "replan")
        self.assertEqual(r["repeated_fingerprints"], ["abc"])
    def test_different_defects_are_not_counted_as_repeated(self):
        rows = [{"outcome": "fail", "defect_fingerprint": x}
                for x in ("a", "b", "c")]
        r = assess(rows)
        self.assertFalse(r["stall"]); self.assertEqual(r["repeated_fingerprints"], [])
    def test_novelty_rejects_near_duplicate(self):
        self.assertFalse(novelty("优化调度器性能问题", ["优化调度器性能"])["novel"])
        self.assertTrue(novelty("新增语音入口", ["优化调度器性能"])["novel"])
    def test_cognitive_type(self):
        self.assertEqual(cognitive_type("research", "调研竞品"), "search")
        self.assertEqual(cognitive_type("", "修复登录 bug 并重构"), "code")
        self.assertEqual(normalize_spec({"kind": "write report"})["cognitive_type"], "write")

if __name__ == "__main__":
    unittest.main()
