#!/usr/bin/env python3
"""v6.72: sandbox network policy + port fingerprint invalidation."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.runtime import sandbox as SB  # noqa: E402


class SystemTests(unittest.TestCase):
    def test_verify_wrap_no_network_by_default(self):
        if not SB.BWRAP:
            self.skipTest("no bwrap")
        argv, _ = SB.wrap("true", ROOT)
        if SB._netns_ok():
            self.assertIn("--unshare-net", argv)
        else:
            self.assertNotIn("--unshare-net", argv)
        argv2, _ = SB.wrap("true", ROOT, allow_network=True)
        self.assertNotIn("--unshare-net", argv2)

    def test_port_fingerprint_change_bumps_version(self):
        import os
        from agent_stack.store.topic import TopicStore, tag_for
        from agent_stack.store.quad import QuadStore
        with tempfile.TemporaryDirectory() as td:
            os.environ["AGENT_STACK_HOME"] = td
            os.environ["AGENT_STACK_TOPICS"] = str(Path(td) / "topics")
            os.environ["AGENT_STACK_TEST"] = "1"
            store = TopicStore()
            store.create("t1", "goal", tag_for("human"))
            store.ensure_workspace("t1")
            qs = QuadStore(store, "t1")
            qs.init_root("root", "goal", {"root_goal": "goal"})
            child = qs.create_children("root", [
                {"name": "a", "goal": "build a"},
                {"name": "b", "goal": "build b"}])[0]
            r1 = qs.publish_export(child.unit_id, "api",
                                   {"port_sha256": "aaa"})
            r2 = qs.publish_export(child.unit_id, "api",
                                   {"port_sha256": "bbb"})
            self.assertEqual(r2["version"], r1["version"] + 1)
            self.assertEqual(r2["supersedes_port_sha256"], "aaa")
            r3 = qs.publish_export(child.unit_id, "api",
                                   {"port_sha256": "bbb"})
            self.assertEqual(r3["version"], r2["version"])


if __name__ == "__main__":
    unittest.main()
