#!/usr/bin/env python3
"""控制台监听地址安全默认值：默认回环，非回环必须配置令牌。

不真实监听端口：main() 测试替换 HTTP 服务器并捕获构造参数；进程级
退出码测试在调用真实 main() 前把服务器构造器换成失败哨兵。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "agent-dashboard.py"

_spec = importlib.util.spec_from_file_location("agent_dashboard_bind_test", SCRIPT)
assert _spec is not None and _spec.loader is not None
DASH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(DASH)


class DashboardBindTests(unittest.TestCase):
    def setUp(self):
        environ = patch.dict(os.environ, {}, clear=False)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop("AGENT_DASHBOARD_BIND", None)

    def invoke_main(self, *argv: str, token: str = ""):
        created: list[object] = []

        class FakeServer:
            def __init__(self, address, handler):
                self.address = address
                self.served = False
                created.append(self)

            def serve_forever(self):
                self.served = True

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.object(sys, "argv",
                          ["agent-dashboard.py", "--port", "0", *argv]), \
                patch.object(DASH, "DASH_TOKEN", token), \
                patch.object(DASH, "DashboardHTTPServer", FakeServer), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            try:
                rc = DASH.main()
            except SystemExit as exc:
                rc = exc.code

        if rc is None:
            rc = 0
        return rc, created, stdout.getvalue(), stderr.getvalue()

    def test_default_bind_is_loopback_without_token(self):
        rc, servers, _out, err = self.invoke_main()

        self.assertEqual(rc, 0, err)
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0].address[0], "127.0.0.1")
        self.assertTrue(servers[0].served)

    def test_explicit_loopback_binds_allow_empty_token(self):
        for host in ("127.0.0.1", "::1", "localhost"):
            with self.subTest(host=host):
                rc, servers, _out, err = self.invoke_main("--bind", host)
                self.assertEqual(rc, 0, err)
                self.assertEqual(servers[0].address[0], host)

    def test_non_loopback_without_token_is_rejected_before_listening(self):
        rc, servers, _out, err = self.invoke_main("--bind", "0.0.0.0")

        self.assertNotEqual(rc, 0)
        self.assertEqual(servers, [])
        self.assertIn("DASH_TOKEN", err)
        self.assertIn("127.0.0.1", err)

    def test_environment_bind_is_checked_and_cli_takes_precedence(self):
        with patch.dict(os.environ, {"AGENT_DASHBOARD_BIND": "0.0.0.0"}, clear=False):
            rc, servers, _out, err = self.invoke_main()
            self.assertNotEqual(rc, 0)
            self.assertEqual(servers, [])
            self.assertIn("DASH_TOKEN", err)

            rc, servers, _out, err = self.invoke_main("--bind", "127.0.0.1")
            self.assertEqual(rc, 0, err)
            self.assertEqual(servers[0].address[0], "127.0.0.1")

    def test_non_loopback_with_token_passes_startup_validation(self):
        rc, servers, _out, err = self.invoke_main(
            "--bind", "0.0.0.0", token="test-token")

        self.assertEqual(rc, 0, err)
        self.assertEqual(servers[0].address[0], "0.0.0.0")
        self.assertTrue(servers[0].served)

    def test_once_snapshot_needs_no_token_and_does_not_listen(self):
        with patch.object(DASH, "snapshot", return_value={"ok": True}) as snapshot:
            rc, servers, out, err = self.invoke_main("--once", "--bind", "0.0.0.0")

        self.assertEqual(rc, 0, err)
        self.assertEqual(servers, [])
        snapshot.assert_called_once_with()
        self.assertEqual(json.loads(out), {"ok": True})

    def test_real_main_process_exits_nonzero_without_constructing_server(self):
        # 在真实 main() 前替换构造器：若校验失效，旧实现会立即失败而不是
        # 在测试期间长期监听 0.0.0.0；新实现必须在构造器之前清晰拒绝。
        harness = r"""
import importlib.util
import sys
from pathlib import Path

path = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("dashboard_process_test", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class ForbiddenServer:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("HTTP server constructed before bind safety validation")

module.DashboardHTTPServer = ForbiddenServer
module.DASH_TOKEN = ""
sys.argv = ["agent-dashboard.py", "--port", "0", "--bind", "0.0.0.0"]
raise SystemExit(module.main())
"""
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env.pop("AGENT_DASHBOARD_BIND", None)
        result = subprocess.run(
            [sys.executable, "-c", harness, str(SCRIPT)],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DASH_TOKEN", result.stderr)
        self.assertNotIn("HTTP server constructed before bind safety validation",
                         result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
