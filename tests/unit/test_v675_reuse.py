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
    def test_novelty_rejects_near_duplicate(self):
        self.assertFalse(novelty("优化调度器性能问题", ["优化调度器性能"])["novel"])
        self.assertTrue(novelty("新增语音入口", ["优化调度器性能"])["novel"])
    def test_cognitive_type(self):
        self.assertEqual(cognitive_type("research", "调研竞品"), "search")
        self.assertEqual(cognitive_type("", "修复登录 bug 并重构"), "code")
        self.assertEqual(normalize_spec({"kind": "write report"})["cognitive_type"], "write")

if __name__ == "__main__":
    unittest.main()
