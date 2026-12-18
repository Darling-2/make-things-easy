import json, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from agent_stack.contracts.unit import QuadUnit
from agent_stack.store.quad import QuadStore

class EnterpriseTests(unittest.TestCase):
    def test_from_dict_validation_and_extra_preserved(self):
        u = QuadUnit.from_dict({"unit_id": "a", "phase": "COMPLETED",
                                "schedule_state": "ready", "future_field": 42})
        self.assertEqual(u.schedule_state, "done")
        self.assertEqual(u.to_dict()["future_field"], 42)
        with self.assertRaises(ValueError):
            QuadUnit.from_dict({"phase": "BOGUS"})
        with self.assertRaises(ValueError):
            QuadUnit.from_dict({"children_ids": "notalist"})
    def test_terminal_structural_lock_and_corrupt_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            class T:
                def dir(self, topic): return Path(td)
            store = QuadStore(T(), "t")
            store.init_root("root", "goal")
            store.transition("root", "MICRO_PLANNING")
            # force terminal via direct file for brevity
            p = Path(td) / "nodes" / "root" / "unit.json"
            d = json.loads(p.read_text()); d["phase"] = "COMPLETED"; d["schedule_state"] = "done"
            p.write_text(json.dumps(d))
            with self.assertRaises(ValueError):
                store.update("root", spec={"agent": "claude"})
            store.update("root", failure_reason="note")  # cleanup allowed
            bad = Path(td) / "nodes" / "bad" / "unit.json"; bad.parent.mkdir()
            bad.write_text("{broken")
            units = store.list()
            self.assertEqual([u.unit_id for u in units], ["root"])
            self.assertEqual(len(store.corrupt_units), 1)

if __name__ == "__main__":
    unittest.main()
