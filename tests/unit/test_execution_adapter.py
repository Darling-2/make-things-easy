#!/usr/bin/env python3
"""执行引擎适配缝（core/execution）的模板渲染与回退契约。

出厂路径必须逐字节等价：没有 config/runtime.json / engine=hermes /
坏档 / 模板坏 → custom_argv 一律 None（session 走 hermes 出厂命令）。
engine=command 时的占位符渲染、空值剔除、when 守卫、bin 优先级在这里钉死。
契约文档：docs/RUNTIME-ADAPTER.md。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.core import execution as EX  # noqa: E402
from agent_stack.ports import exec as PEXEC  # noqa: E402
from agent_stack.ports import process as PPROC  # noqa: E402


class ExecutionAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._old_cfg_path = EX._config_path
        self._old_cache = EX._CACHE
        self._old_env = os.environ.get("HERMES_BIN")
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_dir = Path(self._tmp.name)
        os.environ.pop("HERMES_BIN", None)

    def tearDown(self) -> None:
        EX._config_path = self._old_cfg_path
        EX._CACHE = self._old_cache
        if self._old_env is None:
            os.environ.pop("HERMES_BIN", None)
        else:
            os.environ["HERMES_BIN"] = self._old_env
        self._tmp.cleanup()

    def _set_cfg(self, obj, *, raw=None) -> None:
        p = self.cfg_dir / "runtime.json"
        p.write_text(raw if raw is not None
                     else __import__("json").dumps(obj, ensure_ascii=False),
                     encoding="utf-8")
        EX._config_path = lambda: p
        EX._CACHE = None

    # [A] 没有配置文件 = 出厂路径
    def test_a_missing_config_falls_back(self):
        p = self.cfg_dir / "runtime.json"  # 不写
        EX._config_path = lambda: p
        EX._CACHE = None
        self.assertEqual(EX.config()["engine"], "hermes")
        self.assertIsNone(EX.custom_argv(profile="worker", tools="none",
                                         prompt="hi"))
        self.assertEqual(EX.engine_bin(),
                         str(Path.home() / ".local" / "bin" / "hermes"))

    # [B] engine=hermes 显式声明 → None
    def test_b_hermes_engine_returns_none(self):
        self._set_cfg({"engine": "hermes"})
        self.assertIsNone(EX.custom_argv(profile="worker", tools="t",
                                         prompt="hi", model="m"))

    # [C] 空值占位符剔除整条（标志与值必须写成一条）
    def test_c_empty_placeholder_drops_entry(self):
        self._set_cfg({"engine": "command",
                       "argv_template": ["--model={model}", "run-{profile}",
                                         "--tools={tools}"]})
        argv = EX.custom_argv(profile="worker", tools="", prompt="hi", model="")
        self.assertEqual(argv, ["run-worker"])

    # [D] when 守卫：变量空 → 整组剔除；变量在 → 展开
    def test_d_when_guard(self):
        self._set_cfg({"engine": "command",
                       "argv_template": [
                           "run",
                           {"when": "model", "argv": ["-m", "{model}"]},
                           {"when": "resume", "argv": ["--from", "{resume}"]},
                       ]})
        self.assertEqual(EX.custom_argv(profile="w", tools="t", prompt="p"),
                         ["run"])
        self.assertEqual(EX.custom_argv(profile="w", tools="t", prompt="p",
                                        model="gpt-x", resume="s9"),
                         ["run", "-m", "gpt-x", "--from", "s9"])

    # [E] 坏档（非法 JSON）→ 出厂回退，不抛
    def test_e_broken_json_falls_back(self):
        self._set_cfg(None, raw="{oops")
        self.assertEqual(EX.config()["engine"], "hermes")
        self.assertIsNone(EX.custom_argv(profile="w", tools="t", prompt="p"))

    # [F] bin 优先级：env > 配置 bin > 出厂
    def test_f_bin_precedence(self):
        self._set_cfg({"engine": "hermes", "bin": "/cfg/bin/hermes"})
        self.assertEqual(EX.engine_bin(), "/cfg/bin/hermes")
        os.environ["HERMES_BIN"] = "/env/bin/hermes"
        self.assertEqual(EX.engine_bin(), "/env/bin/hermes")

    # [G] 模板类型坏 → None（session 走出厂路径，而不是崩）
    def test_g_bad_template_returns_none(self):
        self._set_cfg({"engine": "command", "argv_template": "claude -p"})
        self.assertIsNone(EX.custom_argv(profile="w", tools="t", prompt="p"))
        self._set_cfg({"engine": "command", "argv_template": []})
        self.assertIsNone(EX.custom_argv(profile="w", tools="t", prompt="p"))

    # [H] {prompt} 大文本原样进 argv（不截断、不转义变形）
    def test_h_prompt_passthrough(self):
        self._set_cfg({"engine": "command", "argv_template": ["run", "{prompt}"]})
        big = "任务" * 5000 + "\n```py\nx=1\n```"
        argv = EX.custom_argv(profile="w", tools="t", prompt=big)
        self.assertEqual(argv[1], big)

    # [I] 非 Hermes 引擎的会话 id 抓取：配了正则才抓，抓不到不伪造
    def test_i_session_id_regex(self):
        self._set_cfg({"engine": "command",
                       "session_id_regex": r'"session_id"\s*:\s*"([^"]+)"'})
        out = '{"type":"result","session_id":"abc123","text":"DONE"}'
        self.assertEqual(EX.session_id_from_output(out), "abc123")
        self.assertEqual(EX.session_id_from_output("没有 id"), "")
        self._set_cfg({"engine": "command"})
        self.assertEqual(EX.session_id_from_output(out), "")
        self._set_cfg({"engine": "command", "session_id_regex": "([unclosed"})
        self.assertEqual(EX.session_id_from_output(out), "")


class ExecHardLimitsTest(unittest.TestCase):
    """ports/exec 资源硬限额：流式截断、timeout 校验、身份校验。"""

    def test_big_output_streamed_and_truncated(self):
        # 5MB 输出：返回被截断且标 truncated，rc 仍是命令真实结论
        # （排空丢弃不杀进程），内存不随输出量增长。
        r = PEXEC.run(
            [sys.executable, "-c",
             "import sys; sys.stdout.write('x' * 5000000);"
             " sys.stderr.write('y' * 3000000)"],
            timeout=60)
        self.assertEqual(r.rc, 0)
        self.assertTrue(r.truncated)
        self.assertLessEqual(len(r.out), PEXEC.MAX_OUTPUT_BYTES + 64)
        self.assertIn("输出截断", r.out)
        self.assertIn("输出截断", r.err)

    def test_timeout_zero_and_negative_rejected(self):
        for bad in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                PEXEC.run([sys.executable, "-c", "pass"], timeout=bad)
        with self.assertRaises(ValueError):
            PEXEC.SubprocessExec(default_timeout=0)

    def test_timeout_branch_output_also_capped(self):
        r = PEXEC.run(
            [sys.executable, "-c",
             "import sys, time; sys.stdout.write('z' * 4000000);"
             " sys.stdout.flush(); time.sleep(30)"],
            timeout=2)
        self.assertEqual(r.rc, 124)
        self.assertTrue(r.timed_out)
        self.assertTrue(r.truncated)
        self.assertLessEqual(len(r.out), PEXEC.MAX_OUTPUT_BYTES + 64)

    def test_terminate_identity_mismatch_refused(self):
        # identity 三平台都有指纹（Linux /proc、macOS ps lstart、
        # Windows GetProcessTimes），不再按平台 skip——CI 就是验证面。
        import subprocess as sp
        child = sp.Popen([sys.executable, "-c",
                          "import time; time.sleep(30)"],
                         stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            ident = PPROC.identity(child.pid)
            self.assertTrue(ident)
            with self.assertRaises(OSError):
                PPROC.terminate(child.pid, force=True,
                                expect_identity="starttime:1")
            self.assertTrue(PPROC.alive(child.pid),
                            "身份不符时不许发信号")
            self.assertTrue(PPROC.terminate(
                child.pid, force=True, expect_identity=ident))
            child.wait(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)

    def test_darwin_identity_independent_of_ps(self):
        # 受限沙箱里外部 ps 可能被拦（EPERM）；macOS 原生 libproc 通道
        # 必须仍能给出非零指纹，且同一进程稳定、不同进程不同。
        if sys.platform != "darwin":
            self.skipTest("仅 macOS 验证 libproc 通道")
        import subprocess as sp
        from unittest import mock

        a = sp.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                     stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        b = sp.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                     stdout=sp.DEVNULL, stderr=sp.DEVNULL)
        try:
            with mock.patch.object(PPROC, "_ps_identity",
                                   side_effect=AssertionError("不应回落到 ps")):
                ia = PPROC.identity(a.pid)
                ib = PPROC.identity(b.pid)
            self.assertTrue(ia)
            self.assertTrue(ib)
            self.assertNotEqual(ia, ib)
            self.assertEqual(ia, PPROC.identity(a.pid))
        finally:
            for proc in (a, b):
                proc.kill()
                proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
