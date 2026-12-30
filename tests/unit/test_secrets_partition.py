#!/usr/bin/env python3
"""敏感文件分区：config.secret 优先级 / 权限体检 / 沙箱树内遮分区。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import config  # noqa: E402
from agent_stack.core import filecache  # noqa: E402
from agent_stack.runtime import sandbox  # noqa: E402


def _mounts(args: list[str], flag: str, arity: int) -> list[list[str]]:
    out: list[list[str]] = []
    i = 0
    while i < len(args):
        if args[i] == flag and i + arity < len(args):
            out.append(args[i:i + arity + 1])
            i += arity + 1
        else:
            i += 1
    return out


class SecretsPartitionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="secrets-part-")
        self.base = Path(self._tmp.name)
        self.stack = self.base / "agent-stack"
        self.cfg = self.stack / "config"
        self.priv = self.cfg / "private"
        self.cfg.mkdir(parents=True)
        self._orig = (config.CONFIG, config.STACK)
        config.CONFIG = self.cfg
        config.STACK = self.stack
        filecache.forget()

    def tearDown(self):
        config.CONFIG, config.STACK = self._orig
        filecache.forget()
        self._tmp.cleanup()

    def _write(self, p: Path, text: str) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        filecache.forget()

    def test_files_and_precedence(self):
        self.assertEqual(config.private_dir(), self.priv)
        self.assertEqual(config.secret_files(),
                         [self.priv / "secrets.env", self.cfg / "stack.env"])
        self._write(self.cfg / "stack.env", "GATEWAY_KEY=legacy\nMAGPIE_KEY=legacy-m\n")
        with patch.dict(os.environ, {"GATEWAY_KEY": "", "MAGPIE_KEY": ""}):
            self.assertEqual(config.secret("GATEWAY_KEY"), "legacy")
            self._write(self.priv / "secrets.env",
                        'GATEWAY_KEY="private"\nMAGPIE_KEY=\n')
            self.assertEqual(config.secret("GATEWAY_KEY"), "private")
            self.assertEqual(config.secret("MAGPIE_KEY"), "legacy-m")
            self.assertEqual(config.secret("NOT_SET", "dflt"), "dflt")
        with patch.dict(os.environ, {"GATEWAY_KEY": "env-key"}):
            self.assertEqual(config.secret("GATEWAY_KEY"), "env-key")

    def test_private_dir_env_override(self):
        vault = self.base / "vault"
        with patch.dict(os.environ, {"AGENT_STACK_PRIVATE_DIR": str(vault)}):
            self.assertEqual(config.private_dir(), vault)
            self.assertEqual(config.secret_files()[0], vault / "secrets.env")

    @unittest.skipIf(os.name == "nt", "POSIX 权限位在 Windows 上不适用（ACL 管权限）")
    def test_permission_issues_posix(self):
        self.priv.mkdir(parents=True, exist_ok=True)
        self._write(self.priv / "secrets.env", "GATEWAY_KEY=top-secret-value\n")
        os.chmod(self.priv, 0o755)
        os.chmod(self.priv / "secrets.env", 0o644)
        issues = config.secret_permission_issues()
        self.assertTrue(any("secrets.env" in x for x in issues), issues)
        self.assertTrue(all("top-secret-value" not in x for x in issues))
        os.chmod(self.priv, 0o700)
        os.chmod(self.priv / "secrets.env", 0o600)
        self.assertEqual(config.secret_permission_issues(), [])

    @unittest.skipUnless(os.name == "nt", "仅 Windows：ACL 平台不按 st_mode 报警")
    def test_permission_audit_skipped_on_windows(self):
        self.priv.mkdir(parents=True, exist_ok=True)
        self._write(self.priv / "secrets.env", "GATEWAY_KEY=top-secret-value\n")
        self.assertEqual(config.secret_permission_issues(), [])

    def test_secret_partition_paths(self):
        # 全盘只读 + secret mask 已删除：最小可见下没点名路径不存在，
        # 仓库被显式挂入时靠 secret_partition_paths 在树内遮分区。
        self.assertFalse(hasattr(sandbox, "secret_mask_args"))
        paths = sandbox.secret_partition_paths(self.stack)
        self.assertIn(self.priv, paths)
        self.assertIn(self.stack / "secrets", paths)
        self.assertIn(self.stack / ".env", paths)
        self.assertIn(self.cfg / "stack.env", paths)

    def test_secret_partitions_hidden_inside_overlay_tree(self):
        self._write(self.cfg / "stack.env", "GATEWAY_KEY=x\n")
        self._write(self.stack / ".env", "A=1\n")
        (self.stack / "secrets").mkdir(parents=True)
        self._write(self.priv / "secrets.env", "GATEWAY_KEY=y\n")
        ws = self.base / "ws"
        ws.mkdir()
        with patch.object(sandbox, "BWRAP", "/usr/bin/bwrap"), \
                patch.object(sandbox, "_overlay_ok", return_value=True), \
                patch.object(sandbox, "backend_name", return_value="bwrap"):
            argv, _note = sandbox.wrap_overlay_session(
                ["/bin/true"], wd=ws, overlay_paths=(self.stack,),
                writable_paths=(ws,),
                hide_paths=sandbox.secret_partition_paths(self.stack),
                label="test")
        self.assertIn(["--tmpfs", str(self.priv)],
                      _mounts(argv, "--tmpfs", 1))
        self.assertIn(["--tmpfs", str(self.stack / "secrets")],
                      _mounts(argv, "--tmpfs", 1))
        self.assertIn(["--ro-bind", "/dev/null", str(self.cfg / "stack.env")],
                      _mounts(argv, "--ro-bind", 2))
        self.assertIn(["--ro-bind", "/dev/null", str(self.stack / ".env")],
                      _mounts(argv, "--ro-bind", 2))
        # 没有任何全盘只读挂载
        self.assertNotIn(["--ro-bind", "/", "/"],
                         _mounts(argv, "--ro-bind", 2))

    def test_gateway_endpoint(self):
        with patch.dict(os.environ, {"GATEWAY_URL": "", "GATEWAY_KEY": ""}):
            self.assertEqual(config.gateway_endpoint(),
                             ("http://127.0.0.1:3001/v1", ""))
            self._write(self.priv / "secrets.env",
                        "GATEWAY_URL=http://127.0.0.1:9/v1/\nGATEWAY_KEY=k\n")
            self.assertEqual(config.gateway_endpoint(),
                             ("http://127.0.0.1:9/v1", "k"))


if __name__ == "__main__":
    unittest.main()
