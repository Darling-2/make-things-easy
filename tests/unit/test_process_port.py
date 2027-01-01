#!/usr/bin/env python3
"""ports.process 跨平台原语：判活 / 终止 / 负载 / 磁盘。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.ports import process as PPROC  # noqa: E402


class ProcessPortTests(unittest.TestCase):
    def test_alive_self_and_invalid(self):
        self.assertTrue(PPROC.alive(os.getpid()))
        for bad in (0, -1, -99999, 2**31 - 1):
            self.assertFalse(PPROC.alive(bad), bad)

    def test_terminate_spawned_child(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(PPROC.alive(child.pid))
            self.assertTrue(PPROC.terminate(child.pid, force=True))
            child.wait(timeout=20)
            deadline = time.time() + 5
            while PPROC.alive(child.pid) and time.time() < deadline:
                time.sleep(0.1)
            self.assertFalse(PPROC.alive(child.pid))
            self.assertFalse(PPROC.terminate(child.pid, force=True))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)

    def test_parent_pid_self_and_invalid(self):
        self.assertEqual(PPROC.parent_pid(os.getpid()), os.getppid())
        for bad in (0, -1, 2**31 - 1):
            self.assertEqual(PPROC.parent_pid(bad), 0, bad)

    def test_loadavg_shape(self):
        la = PPROC.loadavg()
        if os.name == "nt":
            self.assertIsNone(la)
        elif la is not None:
            self.assertEqual(len(la), 3)
            self.assertTrue(all(isinstance(x, float) for x in la))

    def test_disk_free_mb(self):
        with tempfile.TemporaryDirectory() as td:
            free = PPROC.disk_free_mb(td)
        self.assertIsInstance(free, int)
        self.assertGreater(free, 0)


if __name__ == "__main__":
    unittest.main()
