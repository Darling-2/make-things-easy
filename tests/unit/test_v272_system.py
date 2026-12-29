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
        backend = SB.backend_name()
        if backend == "bwrap" and not SB.BWRAP:
            self.skipTest("Linux 未安装 bwrap")
        argv, _ = SB.wrap("true", ROOT)
        argv2, _ = SB.wrap("true", ROOT, allow_network=True)
        if backend == "bwrap":
            if SB._netns_ok():
                self.assertIn("--unshare-net", argv)
            else:
                self.assertNotIn("--unshare-net", argv)
            self.assertNotIn("--unshare-net", argv2)
        elif backend == "seatbelt":
            # 默认 deny network*；显式 allow_network 才出现 allow network*。
            p1 = next(a for a in argv if "(deny default)" in a)
            p2 = next(a for a in argv2 if "(deny default)" in a)
            self.assertIn("(deny network*)", p1)
            self.assertNotIn("(allow network*)", p1)
            self.assertIn("(allow network*)", p2)
            self.assertNotIn("(deny network*)", p2)
        elif backend == "windows":
            from agent_stack.runtime import sandbox_windows as W
            # launcher_argv = [python, launcher.py, spec, "--", comspec, ...]，
            # 编码后的 spec 固定在下标 2（下标 3 是 "--"）。
            self.assertEqual(W.decode_spec(argv[2])["allow_network"], False)
            self.assertEqual(W.decode_spec(argv2[2])["allow_network"], True)
        else:
            self.fail(f"未知沙箱后端：{backend}")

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
