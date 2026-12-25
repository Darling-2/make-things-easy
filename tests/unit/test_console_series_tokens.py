#!/usr/bin/env python3
"""控制台生命带 tokens 口径：只累加已知 usage，未知行标 partial。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import console as CONSOLE  # noqa: E402
from agent_stack.gateways.model import usage as U  # noqa: E402


class CallSeriesTokensTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="series-tok-")
        self.addCleanup(self._tmp.cleanup)
        self._old_home = os.environ.get("AGENT_STACK_HOME")
        os.environ["AGENT_STACK_HOME"] = self._tmp.name

        def _restore():
            if self._old_home is None:
                os.environ.pop("AGENT_STACK_HOME", None)
            else:
                os.environ["AGENT_STACK_HOME"] = self._old_home
        self.addCleanup(_restore)

    def _series(self, minutes=5):
        return CONSOLE._call_series(minutes=minutes)

    def test_known_tokens_summed_and_probe_local_excluded(self):
        U.record("m1", kind="chat", ok=True, in_tok=100, out_tok=50,
                 token_usage_known=True)
        U.record("m1", kind="chat", ok=True, in_tok=200, out_tok=25,
                 token_usage_known=True)
        U.record("m1", kind="chat", ok=True, in_tok=999, out_tok=999,
                 probe=True)
        U.record("m1", kind="chat", ok=True, in_tok=888, out_tok=888,
                 local=True)
        s = self._series()
        self.assertTrue(s["ok"])
        self.assertEqual(s["total"], 2)
        self.assertEqual(s["fail"], 0)
        self.assertEqual(s["tokens_total"], 375)
        self.assertTrue(s["tokens_known"])
        self.assertEqual(s["tokens_rows_unknown"], 0)
        self.assertTrue(all("tokens" in b for b in s["buckets"]))
        self.assertEqual(sum(b["tokens"] for b in s["buckets"]), 375)

    def test_unknown_usage_marks_partial_not_zero(self):
        U.record("m1", kind="chat", ok=True, in_tok=60, out_tok=40,
                 token_usage_known=True)
        U.record("m1", kind="chat", ok=False, in_tok=None, out_tok=None,
                 token_usage_known=False)
        s = self._series()
        self.assertEqual(s["total"], 1)
        self.assertEqual(s["fail"], 1)
        self.assertEqual(s["tokens_total"], 100)  # 已知部分，下界
        self.assertFalse(s["tokens_known"])
        self.assertEqual(s["tokens_rows_unknown"], 1)

    def test_all_unknown_reports_unrecorded(self):
        U.record("m1", kind="chat", ok=True, in_tok=0, out_tok=0,
                 token_usage_known=False)
        s = self._series()
        self.assertEqual(s["total"], 1)
        self.assertEqual(s["tokens_total"], 0)
        self.assertFalse(s["tokens_known"])
        self.assertEqual(s["tokens_rows_unknown"], 1)


if __name__ == "__main__":
    unittest.main()
