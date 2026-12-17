#!/usr/bin/env python3
"""交付链观测独立回归：静默跳过事件化、worktree 真值、verify.gap。

运行：python3 tests/unit/test_delivery_chain.py
B4-r1 实弹教训（测试资产容器终局 failed，事件流零 envelope 痕迹，根因只能
靠考古）钉住：交付包登记的每一条"没写"路径都必须在事件流留痕，写集读
异常不得裸抛炸 tick；成功叶子零交付包在 merged_verify 必须可观测。
"""
from __future__ import annotations

import json
import sys
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from test_unit_runner import (  # noqa: E402
    GOOD_PLAN, PROPOSAL, ScriptLLM, _drive_to_execution_done, ctx_of,
    home_ctx, injected, new_container,
)
from agent_stack.contracts import Verdict  # noqa: E402
from agent_stack.flow import unit_runner as UR  # noqa: E402
from agent_stack.store.topic import TopicStore  # noqa: E402


class _PassChecker:
    def judge(self, material, **kw):
        return Verdict(verdict="pass", reasons=[])


class DeliveryChainTests(unittest.TestCase):
    @contextmanager
    def driven(self):
        """驱动一个容器到全部叶子 succeeded（交付包已登记，phase=assembling）。"""
        with home_ctx() as home:
            store = TopicStore(home / "topics")
            name = new_container(store)
            calls = []
            llm = ScriptLLM({"plan": GOOD_PLAN, "proposal": PROPOSAL,
                             "review": {"verdict": "pass", "reasons": []}}, calls)
            ctx = ctx_of(name, llm)
            # 本文件测交付包登记；固定 Checker，避免真实选模跨用例状态泄漏。
            with injected(calls), patch("agent_stack.agents.checker.Checker",
                                        return_value=_PassChecker()):
                _drive_to_execution_done(store, name, llm)
                self.assertEqual(store.load(name).phase, "assembling")
                rows = store.load_workstreams(name)
                self.assertTrue(
                    rows and all(w.state == "succeeded" for w in rows),
                    [(w.id, w.state, w.evidence, w.last_defects) for w in rows])
                yield ctx, store, rows

    def events(self, ctx):
        raw = (ctx.store.dir(ctx.unit) / "events.jsonl").read_text(
            encoding="utf-8")
        return [json.loads(x) for x in raw.splitlines() if x.strip()]

    def skips(self, ctx):
        return [e for e in self.events(ctx) if e.get("event") == "unit.envelope.skipped"]

    def test_written_reports_missing_files(self):
        """写集部分命中：正常登记，但 missing 清单进 envelope.written。"""
        with self.driven() as (ctx, store, rows):
            w = rows[0]
            wt = Path(ctx.store.dir(ctx.unit) / "_fake-wt")
            (wt / "sub").mkdir(parents=True)
            (wt / "sub" / "hello.txt").write_text("hi", encoding="utf-8")
            fake = replace(w, unit_id="unittest-synth-1",
                           worktree=str(wt), write_set=["sub/hello.txt",
                                                        "sub/absent.txt"],
                           verify_commands=[])
            UR._deliver_leaf(ctx, fake, {})
            env = ctx.bb.read_delivery("unittest-synth-1")
            self.assertEqual([f["path"] for f in env["files"]],
                             ["sub/hello.txt"])
            written = [e for e in self.events(ctx)
                       if e.get("event") == "unit.envelope.written"
                       and e.get("unit_id") == "unittest-synth-1"]
            self.assertTrue(written)
            self.assertEqual(written[-1].get("missing"), ["sub/absent.txt"])

    def test_skip_worktree_missing(self):
        """worktree 记录为空/不存在：envelope.skipped(worktree_missing)，不炸。"""
        with self.driven() as (ctx, store, rows):
            w = rows[0]
            UR._deliver_leaf(ctx, replace(w, worktree=""), {})
            hit = [e for e in self.skips(ctx) if e.get("why") == "worktree_missing"]
            self.assertTrue(hit and hit[-1]["ws"] == w.id)
            UR._deliver_leaf(ctx, replace(w, worktree="/nonexistent/wt-xyz"), {})
            self.assertEqual(
                len([e for e in self.skips(ctx)
                     if e.get("why") == "worktree_missing"]), 2)

    def test_skip_write_set_empty(self):
        """写集为空：envelope.skipped(write_set_empty)——不静默。"""
        with self.driven() as (ctx, store, rows):
            w = rows[0]
            UR._deliver_leaf(ctx, replace(w, write_set=[]), {})
            hit = [e for e in self.skips(ctx) if e.get("why") == "write_set_empty"]
            self.assertTrue(hit and hit[-1]["ws"] == w.id)

    def test_skip_files_missing(self):
        """写集声明了文件但 worktree 里一个都没有：files_missing。"""
        with self.driven() as (ctx, store, rows):
            w = rows[0]
            UR._deliver_leaf(ctx,
                             replace(w, write_set=["docs/nope-a.md",
                                                   "docs/nope-b.md"]), {})
            hit = [e for e in self.skips(ctx)
                   if e.get("why") == "files_missing"]
            self.assertTrue(hit and "docs/nope-a.md" in hit[-1]["detail"])

    def test_read_error_no_raise(self):
        """写集读异常（并发清理/磁盘抖动）：留痕 read_error，不炸 tick。"""
        with self.driven() as (ctx, store, rows):
            w = rows[0]
            from pathlib import Path as _P
            with patch.object(_P, "read_bytes",
                              side_effect=OSError("disk jitter")):
                UR._deliver_leaf(ctx, w, {})
            hit = [e for e in self.skips(ctx) if e.get("why") == "read_error"]
            self.assertTrue(hit and "disk jitter" in hit[-1]["detail"])

    def test_worktree_truth_aligned(self):
        """执行真值=记录真值：SUCCEEDED 行记录的 worktree 实存且含写集文件。

        （B2 遗留"叶子 worktree 命名 WSR.run root 透传"——workstream.py
        在 SUCCEEDED 时已回写 worktree=str(wt)，这里钉住登记侧依赖的
        前提不被将来改坏。）
        """
        with self.driven() as (ctx, store, rows):
            for w in rows:
                wt = Path(w.worktree)
                self.assertTrue(wt.is_dir(), f"{w.id} 记录 worktree 不存在")
                for rel in (w.write_set or []):
                    self.assertTrue((wt / rel).is_file(),
                                    f"{w.id} 写集文件不在记录 worktree：{rel}")

    def test_verify_gap_on_zero_deliveries(self):
        """成功叶子零交付包：merged_verify 落 delivery.verify.gap（warn）。"""
        with self.driven() as (ctx, store, rows):
            uid = rows[0].unit_id
            (ctx.bb.root / "deliveries" / f"{uid}.json").unlink()
            steps = []
            for _ in range(20):
                phase = store.load(ctx.unit).phase
                if phase == "closed" or phase == "tail_planning":
                    break
                steps.append(UR.step(ctx.unit, ctx))
            gaps = [e for e in self.events(ctx)
                    if e.get("event") == "delivery.verify.gap"]
            self.assertTrue(gaps, f"未观察到 gap 事件；steps={steps[:6]}")
            self.assertIn(rows[0].id, gaps[-1]["ws"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
