#!/usr/bin/env python3
"""真 MCP server 联调（默认跳过，`AGENT_STACK_TEST_REAL_MCP=1` 时运行）。

真实证明线批次2（2026-12-30）：此前 MCP client 只连过手写假
server。本测试经项目 McpClient + McpToolSurface 真连官方
``@modelcontextprotocol/server-filesystem``（npm 真包，stdio，
bwrap 沙箱拉起），验证 initialize 协商、tools/list、
read_text_file、沙箱/allowed 目录外路径不可读、write 工具
默认拒绝、审计账落盘。

前置：node + npm 在 PATH（或 AGENT_STACK_MCP_FS_PKG 指向已
装好的包目录，含 node_modules/@modelcontextprotocol/
server-filesystem）。缺条件 skip 并说明，不假绿。npm install
需要外网；包已预装时零外网。allow_network 声明为真仅因部分
环境 netns 不可用（文件系统沙箱仍真隔离）；server 本身不联网。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways.mcp import McpClient       # noqa: E402
from agent_stack.gateways.mcp_tools import surface_from_config  # noqa: E402

_ENV_FLAG = "AGENT_STACK_TEST_REAL_MCP"
_PKG = "@modelcontextprotocol/server-filesystem"


def _node() -> str:
    return shutil.which("node") or ""


@unittest.skipUnless(
    os.environ.get(_ENV_FLAG) == "1" and _node(),
    "真 MCP 联调默认跳过（设 AGENT_STACK_TEST_REAL_MCP=1 且本机有 node）")
class RealMcpFilesystemTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mcp-real-test-"))
        cls.allowed = cls.tmp / "allowed"
        cls.allowed.mkdir()
        (cls.allowed / "note.txt").write_text(
            "hello-mcp-real-proof\n", encoding="utf-8")
        (cls.tmp / "outside.txt").write_text(
            "outside-secret\n", encoding="utf-8")
        preinstalled = os.environ.get("AGENT_STACK_MCP_FS_PKG", "").strip()
        if preinstalled:
            cls.pkg_root = Path(preinstalled).expanduser()
        else:
            npm = shutil.which("npm")
            if not npm:
                raise unittest.SkipTest("无 npm 且未预装 MCP 包，跳过")
            cls.pkg_root = cls.tmp / "pkg"
            cls.pkg_root.mkdir()
            subprocess.run([npm, "init", "-y"], cwd=cls.pkg_root,
                           capture_output=True, timeout=60, check=False)
            proc = subprocess.run(
                [npm, "install", "--no-audit", "--no-fund", _PKG],
                cwd=cls.pkg_root, capture_output=True, text=True,
                timeout=300, check=False)
            if proc.returncode != 0:
                raise unittest.SkipTest(
                    f"npm install {_PKG} 失败（外网不可达？）："
                    f"{proc.stderr[-300:]}")
        cls.entry = (cls.pkg_root / "node_modules"
                     / "@modelcontextprotocol" / "server-filesystem"
                     / "dist" / "index.js")
        if not cls.entry.is_file():
            raise unittest.SkipTest(f"MCP 包入口不存在：{cls.entry}")
        cls.cfg = {
            "name": "fs-real",
            "command": _node(),
            "args": [str(cls.entry), str(cls.allowed)],
            "sandbox_paths": [str(cls.allowed)],
            "read_only_paths": [str(cls.pkg_root)],
            "allow_network": True,
            "timeout_s": 30,
        }

    def test_handshake_and_tools(self):
        with McpClient(dict(self.cfg)) as client:
            self.assertTrue(client.negotiated_protocol_version)
            self.assertEqual(
                client.server_info.get("name"),
                "secure-filesystem-server")
            names = [t.get("name") for t in client.list_tools()]
            self.assertIn("read_text_file", names)
            self.assertIn("list_allowed_directories", names)

    def test_surface_read_outside_denied_and_audit(self):
        audit = self.tmp / "mcp-audit.jsonl"
        os.environ["AGENT_STACK_MCP_AUDIT"] = str(audit)
        try:
            surface = surface_from_config(
                {"mcp_servers": {"fs": dict(self.cfg)}})
            tools = surface.tools()
            self.assertEqual(surface.errors, [])
            names = {t["name"] for t in tools}
            self.assertIn("mcp__fs__read_text_file", names)

            ok = surface.call(
                "mcp__fs__read_text_file",
                {"path": str(self.allowed / "note.txt")})
            self.assertTrue(ok["ok"], ok)
            self.assertIn("hello-mcp-real-proof",
                          json.dumps(ok["result"]))

            outside = surface.call(
                "mcp__fs__read_text_file",
                {"path": str(self.tmp / "outside.txt")})
            self.assertTrue(
                outside["result"].get("isError"), outside)
            self.assertNotIn("outside-secret",
                             json.dumps(outside["result"]))

            write = surface.call(
                "mcp__fs__write_file",
                {"path": str(self.allowed / "x.txt"),
                 "content": "nope"})
            self.assertFalse(write["ok"], write)
            self.assertFalse((self.allowed / "x.txt").exists())
        finally:
            os.environ.pop("AGENT_STACK_MCP_AUDIT", None)
        rows = [json.loads(line) for line in
                audit.read_text(encoding="utf-8").splitlines() if line]
        phases = [r.get("phase") for r in rows]
        self.assertIn("intent", phases)
        self.assertIn("result", phases)
        self.assertIn("denied", phases)


if __name__ == "__main__":
    unittest.main()
