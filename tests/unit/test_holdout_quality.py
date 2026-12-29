#!/usr/bin/env python3
"""生成式 holdout 判据质量：能失败性实测/行为覆盖/冗余/弱标注。

负向为主：初始就通过的判据剔除、全部无判定力整批降级、
存在性-only 标 weak 随承诺落账不静默放行、环境不可执行标
unknown 不误杀、quality 不含命令原文。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.contracts.unit import QuadPhase  # noqa: E402
from agent_stack.flow import holdout_quality as HQ  # noqa: E402
from agent_stack.flow import quad_runner as QR  # noqa: E402
from agent_stack.flow import task_brief as TB  # noqa: E402
from agent_stack.store.quad import QuadStore  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

def _py_cmd(stmt: str) -> str:
    """三平台可执行的单行 Python 判据：外层双引号包 ``-c``（sh/cmd 都认），
    源码内部只用单引号。Windows 上 ``python3`` 常不存在，必须用当前解释器。
    """
    return f'"{sys.executable}" -c "{stmt}"'


# 真实会被 probe/verify 执行的行为判据（空目录里 import 不存在的 app 必失败）。
BEHAVIOR = _py_cmd("import app; assert app.answer() == 42")
# 仅用于 classify/weak 标注的**静态分类样本**：不真正执行（本文件没有对它
# 做真机 probe）。分类器的 existence 正则按 `test -s` 等 POSIX 形态识别；
# 若改成 Python 存在性断言会被 behavior 优先级吃掉，需要 src 分类器同步支持，
# 故保留为分类输入，而非跨平台执行命令。
EXISTENCE = "test -s dist/app.bin"


def fake_runner(mapping):
    def run(cmd, wd):
        outcome = mapping.get(cmd, "fail")
        if outcome == "pass":
            return True, "✓ rc=0"
        if outcome == "env":
            return False, "✗ 沙箱不可用||VERIFY_ENV"
        return False, "✗ rc=1"
    return run


class ClassifyTests(unittest.TestCase):
    def test_classes(self):
        self.assertEqual(HQ.classify(BEHAVIOR), "behavior")
        self.assertEqual(HQ.classify(EXISTENCE), "existence")
        self.assertEqual(HQ.classify("grep -q hello out.txt"), "behavior")
        self.assertEqual(
            HQ.classify("python3 -c \"import pathlib; "
                        "assert pathlib.Path('a.txt').exists()\""),
            "behavior")
        self.assertEqual(HQ.classify("make check"), "unknown")
        self.assertEqual(HQ.classify(""), "unknown")
        self.assertEqual(HQ.classify(None), "unknown")


class AssessTests(unittest.TestCase):
    def test_initial_pass_removed(self):
        kept, q = HQ.assess(
            ["python3 -c \"assert 1 + 1 == 2\"", BEHAVIOR],
            runner=fake_runner({"python3 -c \"assert 1 + 1 == 2\"": "pass"}))
        self.assertEqual(kept, [BEHAVIOR])
        self.assertEqual(q["removed_initial_pass"], 1)
        self.assertEqual(q["status"], "strong")

    def test_existence_only_is_weak(self):
        kept, q = HQ.assess([EXISTENCE, "test -f dist/lib.so"],
                            runner=fake_runner({}))
        self.assertEqual(len(kept), 2)
        self.assertEqual(q["status"], "weak")
        self.assertIn("existence_only", q["weak_reasons"])

    def test_redundant_removed(self):
        kept, q = HQ.assess(
            [EXISTENCE, "test -f dist/app.bin",
             "test  -s   dist/app.bin", BEHAVIOR],
            runner=fake_runner({}))
        self.assertEqual(kept, [EXISTENCE, BEHAVIOR])
        self.assertEqual(q["removed_redundant"], 2)
        self.assertEqual(q["status"], "strong")

    def test_same_target_behavior_assertions_are_not_redundant(self):
        # 同目标文件的 behavior 命令若断言不同，删掉会削弱隐藏判据覆盖。
        c1 = ("python3 -c \"import app; assert app.answer() == 42\" "
              "dist/app.py")
        c2 = ("python3 -c \"import app; assert app.double(3) == 6\" "
              "dist/app.py")
        self.assertEqual(HQ.classify(c1), "behavior")
        self.assertEqual(HQ.classify(c2), "behavior")
        self.assertEqual(HQ.targets(c1), HQ.targets(c2))
        kept, q = HQ.assess([c1, c2], runner=fake_runner({}))
        self.assertEqual(kept, [c1, c2])
        self.assertEqual(q["removed_redundant"], 0)
        self.assertEqual(q["status"], "strong")

    def test_probe_isolates_each_command_in_fresh_empty_dir(self):
        seen = []

        def runner(cmd, wd):
            seen.append((cmd, wd, sorted(p.name for p in wd.iterdir())))
            if cmd == "first":
                (wd / "leftover.txt").write_text("x", encoding="utf-8")
            return False, "✗ rc=1"

        out = HQ.probe_initial(["first", "second"], runner=runner)
        self.assertEqual(out, ["fail", "fail"])
        self.assertEqual([row[2] for row in seen], [[], []])
        self.assertNotEqual(seen[0][1], seen[1][1])

    def test_env_unknown_not_removed_but_weak(self):
        kept, q = HQ.assess([BEHAVIOR],
                            runner=fake_runner({BEHAVIOR: "env"}))
        self.assertEqual(kept, [BEHAVIOR])
        self.assertEqual(q["status"], "weak")
        self.assertIn("initial_unprobed", q["weak_reasons"])

    def test_empty_and_bad_input(self):
        kept, q = HQ.assess([], runner=fake_runner({}))
        self.assertEqual(kept, [])
        self.assertEqual(q["status"], "empty")
        kept, q = HQ.assess(None, runner=fake_runner({}))
        self.assertEqual(kept, [])

    def test_quality_has_no_command_text(self):
        _, q = HQ.assess([BEHAVIOR], runner=fake_runner({}))
        self.assertNotIn("secret", json.dumps(q))
        self.assertNotIn("answer", json.dumps(q))

    def test_probe_real_empty_dir(self):
        # 真实空目录实测：引用不存在模块必失败，恒真断言必通过。
        outcomes = HQ.probe_initial(
            [BEHAVIOR, _py_cmd("assert True")], timeout_s=15)
        self.assertEqual(outcomes[0], "fail")
        self.assertEqual(outcomes[1], "pass")


class WiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="holdout-quality-")
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        env = {"AGENT_STACK_HOME": str(home),
               "AGENT_STACK_TOPICS": str(home / "topics"),
               "AGENT_STACK_LIFE_DIR": str(home / "life"),
               "AGENT_STACK_WORKTREES": str(home / "worktrees"),
               "AGENT_STACK_DELIVERABLES": str(home / "deliverables"),
               "AGENT_STACK_DELIVERY_OUTBOX": str(home / "outbox"),
               "AGENT_STACK_TEST": "1"}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = TopicStore()
        self.seq = 0

    def topic(self):
        self.seq += 1
        name = f"t{self.seq}"
        goal = "做一个命令行记账工具，必须跨平台"
        self.store.create(name, goal, tag_for("human"))
        self.store.ensure_workspace(name)
        self.store.set_phase(name, "received",
                             engine_version="quad_step_v1",
                             unit_id="root", root_topic_id="root")
        qs = QuadStore(self.store, name)
        qs.init_root("root", goal, {"root_goal": goal})
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        return name, qs

    def ctx(self, name, commands):
        return QR.QuadContext(
            topics=self.store, topic=name, root_id="root",
            llm=lambda *a, **k: {"holdout_commands": commands},
            session=lambda *a, **k: (0, ""),
            checker=lambda *a, **k: {"verdict": "pass", "reasons": []},
            max_check_rounds=3, planner_model="planner-model-x")

    def test_all_initial_pass_degrades(self):
        name, qs = self.topic()
        out = QR._maybe_generate_holdout(
            self.ctx(name, [_py_cmd("assert 1 == 1")]),
            qs.load("root"))
        self.assertTrue(out["degraded"])
        self.assertIn("no_discriminating_commands", out["reason"])
        self.assertEqual(out["commands"], [])

    def test_weak_quality_committed_with_label(self):
        name, qs = self.topic()
        out = QR._maybe_generate_holdout(
            self.ctx(name, [EXISTENCE]), qs.load("root"))
        self.assertEqual(out["commands"], [EXISTENCE])
        self.assertTrue(out["quality_degraded"])
        loaded = TB.load_holdout(self.store, name)
        self.assertEqual(loaded["quality"]["status"], "weak")
        self.assertTrue(loaded["quality_degraded"])
        events = (self.store.dir(name) / "events.jsonl").read_text()
        self.assertIn("weak", events)
        self.assertNotIn("dist/app.bin", events)

    def test_strong_behavior_committed(self):
        name, qs = self.topic()
        out = QR._maybe_generate_holdout(
            self.ctx(name, [BEHAVIOR,
                            _py_cmd("assert 2 == 2")]),
            qs.load("root"))
        self.assertEqual(out["commands"], [BEHAVIOR])
        self.assertFalse(out["quality_degraded"])
        self.assertEqual(out["quality"]["removed_initial_pass"], 1)


if __name__ == "__main__":
    unittest.main()
