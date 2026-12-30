"""第一批 POSIX/Python 共享 CLI 命令的双入口 parity 测试。

bash 路径只在存在 bash 的环境执行；Windows 原生 CI 仍会运行模块级断言与
隔离 AGENT_STACK_HOME 行为测试。所有子进程都使用临时 home/root，不读真实
用户数据，也不依赖 POSIX-only Python 模块。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
BASH_ENTRY = ROOT / "bin" / "agent-stack"
PY_ENTRY = ROOT / "bin" / "agent-stack.py"
STACK_CLI = ROOT / "src" / "agent_stack" / "apps" / "stack_cli.py"

_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
_BASH_LINE_PREFIX_RE = re.compile(r"^.*?: line \d+(?::\d+)?: ", re.M)
# 外部网关探测失败时 OS/时序不同会给出 genuinely 不同的底层错误
# （Windows 本机偶发静默端口超时 vs 立即 WinError 10061 拒绝连接），
# 但两入口的结构化输出（网关名/URL/未配置密钥）必须一致；这里只归一化
# "未响应"行末尾的异常括号，其它所有行仍逐字比较。
_GATEWAY_PROBE_ERR_RE = re.compile(
    r"^(\s+\S+\s+未响应\s+https?://\S+.*?) \(.*\)$", re.M)


def _normalize(text: str) -> str:
    text = _GATEWAY_PROBE_ERR_RE.sub(r"\1 (<NET-UNAVAILABLE>)", text)
    return _TIME_RE.sub("<TIME>", text)


def _normalize_bash_stderr(text: str) -> str:
    return _BASH_LINE_PREFIX_RE.sub("", text)


def parity_differences(
    bash_out: str,
    py_out: str,
    bash_rc: int,
    py_rc: int,
) -> list[str]:
    """返回不一致项；空列表表示 stdout/stderr/退出码全部一致。"""
    differences: list[str] = []
    if _normalize(bash_out) != _normalize(py_out):
        differences.append("stdout")
    if bash_rc != py_rc:
        differences.append(f"exit:{bash_rc}!={py_rc}")
    return differences


def _make_env(tmp: Path) -> dict[str, str]:
    home = tmp / "home"
    topics = home / "topics"
    life = home / "life"
    private = home / "private-keys"
    topics.mkdir(parents=True, exist_ok=True)
    life.mkdir(parents=True, exist_ok=True)
    private.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "AGENT_STACK_HOME": str(home),
        "AGENT_STACK_TOPICS": str(topics),
        "AGENT_STACK_LIFE_DIR": str(life),
        "AGENT_STACK_PRIVATE_DIR": str(private),
        "AGENT_STACK_ROOT": str(ROOT),
        "AGENT_STACK_KEYS_TEMPLATE": str(ROOT / "config" / "stack.env.example"),
        "AGENT_STACK_PYTHON": sys.executable,
        "PYTHONPATH": str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
        "PYTHONIOENCODING": "utf-8",
    })
    # 宿主环境的密钥不得影响“未配置”快照，也不得被测试输出携带。
    for key in list(env):
        if key.startswith("AGENT_STACK_"):
            continue
        if key.endswith(("_KEY", "_TOKEN", "_SECRET")):
            env.pop(key, None)
    return env


def _run(argv: list[str], env: dict[str, str], *, bash: bool) -> tuple[int, str, str]:
    if bash:
        bash_exe = shutil.which("bash")
        if bash_exe is None:
            raise unittest.SkipTest("bash 不可用")
        command = [bash_exe, str(BASH_ENTRY), *argv]
    else:
        command = [sys.executable, str(PY_ENTRY), *argv]

    result = subprocess.run(
        command,
        cwd=str(ROOT),
        env=env,
        text=True,
        capture_output=True,
        timeout=90,
        check=False,
    )
    return result.returncode, result.stdout, result.stderr


class StackCliParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mte-stack-cli-")
        self.tmp = Path(self._tmp.name)
        self.env = _make_env(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_task_fixture(self) -> None:
        topics = Path(self.env["AGENT_STACK_TOPICS"])

        quad = topics / "quad-demo"
        nodes = quad / "nodes" / "root"
        nodes.mkdir(parents=True)
        (quad / "meta.json").write_text(json.dumps({
            "engine_version": "quad_step_v1",
            "phase": "running",
            "unit_id": "root",
            "terminal_outcome": "",
        }), encoding="utf-8")
        (nodes / "unit.json").write_text(json.dumps({
            "unit_id": "root",
            "control_state": "active",
            "phase": "RUNNING",
        }), encoding="utf-8")
        (nodes / "events.jsonl").write_text("", encoding="utf-8")

        legacy = topics / "legacy-demo"
        legacy.mkdir()
        (legacy / "ledger.json").write_text(json.dumps({
            "tasks": {
                "one": {"state": "succeeded", "updated_at": "2026-12-30T10:00:00"},
            }
        }), encoding="utf-8")

    def _assert_parity(self, argv: list[str], *, compare_stderr: bool = True) -> None:
        bash_rc, bash_out, bash_err = _run(argv, self.env, bash=True)
        py_rc, py_out, py_err = _run(argv, self.env, bash=False)

        diffs = parity_differences(bash_out, py_out, bash_rc, py_rc)
        if compare_stderr:
            bash_err_norm = _normalize_bash_stderr(bash_err)
            py_err_norm = _normalize_bash_stderr(py_err)
            if bash_err_norm != py_err_norm:
                diffs.append("stderr")

        if diffs:
            self.fail(
                f"argv={argv!r} drift={diffs}\n"
                f"--- bash stdout ---\n{bash_out}\n"
                f"--- python stdout ---\n{py_out}\n"
                f"--- bash stderr ---\n{bash_err}\n"
                f"--- python stderr ---\n{py_err}\n"
                f"rc={bash_rc}/{py_rc}"
            )

    def test_migrated_readonly_commands_match(self) -> None:
        cases = [
            ["version"],
            ["tasks"],
            ["keys", "list"],
            ["unit"],
            ["tools"],
            ["inbox", "parity-agent"],
            ["agents"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self._assert_parity(argv)

    def test_tasks_fixture_matches(self) -> None:
        self._write_task_fixture()
        self._assert_parity(["tasks"])

    def test_task_argument_contracts_match(self) -> None:
        cases = [
            ["task", "--help"],
            ["task", "--unknown-flag"],
            ["task", "--tier", "fast"],
            ["task"],
            ["task", "做一件事", "--topic"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self._assert_parity(argv)

    def test_keys_argument_contracts_match(self) -> None:
        cases = [
            ["keys", "login", "telegram"],
            ["keys", "login", "unknown"],
            ["keys", "bogus"],
            ["keys", "test", "--help"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self._assert_parity(argv)

    def test_help_lists_migrated_and_remaining_boundary(self) -> None:
        migrated = ("version", "tasks", "keys", "unit", "tools",
                    "inbox", "agents", "task")
        for argv in (["--help"], ["help"]):
            with self.subTest(argv=argv):
                bash_rc, bash_out, bash_err = _run(argv, self.env, bash=True)
                py_rc, py_out, py_err = _run(argv, self.env, bash=False)

                self.assertEqual(0, bash_rc)
                self.assertEqual(0, py_rc)
                self.assertEqual("", bash_err)
                self.assertEqual("", py_err)
                for command in migrated:
                    self.assertIn(command, bash_out)
                    self.assertIn(command, py_out)
                self.assertIn("仍", bash_out)
                self.assertIn("仍", py_out)
                self.assertIn("尚未", py_out)

    def test_task_submit_acceptance_path_parity(self) -> None:
        # 两个独立 home 避免重复提交状态污染；HERMES_BIN 固定到临时路径，
        # 不依赖开发机真实 agent 安装。
        env_b = dict(self.env)
        home_a = Path(self.env["AGENT_STACK_HOME"])
        home_b = self.tmp / "home-b"
        for key in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
                    "AGENT_STACK_LIFE_DIR", "AGENT_STACK_PRIVATE_DIR"):
            old_path = Path(self.env[key])
            new_path = home_b / old_path.name
            new_path.mkdir(parents=True, exist_ok=True)
            env_b[key] = str(new_path)
        self.env["HERMES_BIN"] = str(home_a / "missing-hermes")
        env_b["HERMES_BIN"] = str(home_b / "missing-hermes")

        bash_rc, bash_out, bash_err = _run(
            ["task", "parity smoke goal"], self.env, bash=True)
        py_rc, py_out, py_err = _run(
            ["task", "parity smoke goal"], env_b, bash=False)

        def normalize_home(text: str, *homes: Path) -> str:
            for home in homes:
                for value in (str(home), str(home.resolve())):
                    # 原始路径、POSIX 斜杠形式，以及 JSON 编码后的反斜杠形式
                    # 都要归一化；Windows 上 stdout 是 JSON 文本，路径分隔符会
                    # 变成 \\，只替换 str(Path) 会漏掉隔离 HOME 前缀。
                    candidates = [value, value.replace("\\", "/")]
                    candidates.extend(
                        json.dumps(value, ensure_ascii=ascii_only)[1:-1]
                        for ascii_only in (False, True)
                    )
                    for candidate in candidates:
                        text = text.replace(candidate, "<HOME>")
            return _normalize(text)

        bash_out = normalize_home(bash_out, home_a)
        py_out = normalize_home(py_out, home_b)
        bash_err = normalize_home(bash_err, home_a)
        py_err = normalize_home(py_err, home_b)

        self.assertEqual(bash_rc, py_rc)
        self.assertEqual(bash_out, py_out)
        self.assertEqual(bash_err, py_err)
        self.assertIn("brief_path", bash_out)
        self.assertIn("parity-smoke-goal", bash_out)

    def test_inbox_missing_agent_exit_and_usage_match(self) -> None:
        bash_rc, bash_out, bash_err = _run(["inbox"], self.env, bash=True)
        py_rc, py_out, py_err = _run(["inbox"], self.env, bash=False)

        self.assertEqual(1, bash_rc)
        self.assertEqual(1, py_rc)
        self.assertEqual("", bash_out)
        self.assertEqual("", py_out)
        self.assertIn("用法: agent-stack inbox <agent>",
                      _normalize_bash_stderr(bash_err))
        self.assertIn("用法: agent-stack inbox <agent>", py_err)

    def test_unit_semantic_failure_stays_zero_directly(self) -> None:
        root = self.tmp / "stack-root"
        config = root / "config"
        config.mkdir(parents=True)
        limits = json.loads((ROOT / "config" / "limits.json").read_text("utf-8"))
        limits.setdefault("unit", {})["wave_size"] = 99
        (config / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

        env = dict(self.env)
        env["AGENT_STACK_ROOT"] = str(root)
        env.pop("AGENT_STACK_UNIT_PROBE", None)

        rc, out, err = _run(["unit"], env, bash=False)
        self.assertEqual(0, rc)
        self.assertIn("unit.wave_size 必须是 [1,8] 的整数", out)
        self.assertIn("unit.* 配置语义问题", out)
        self.assertEqual("", err)

        env["AGENT_STACK_UNIT_PROBE"] = "1"
        rc, _, _ = _run(["unit"], env, bash=False)
        self.assertEqual(1, rc)

    def test_keys_never_prints_secret_values_and_supports_spaces(self) -> None:
        from agent_stack.apps import stack_cli

        secret_value = "super-secret-value-123456"
        self.env["GATEWAY_KEY"] = secret_value
        buffer = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=False), \
                contextlib.redirect_stdout(buffer):
            rc = stack_cli.keys(["list"])
        output = buffer.getvalue()

        self.assertEqual(0, rc)
        self.assertIn("GATEWAY_KEY", output)
        self.assertIn("已配置", output)
        self.assertNotIn(secret_value, output)
        private_dir = Path(self.env["AGENT_STACK_PRIVATE_DIR"])
        self.assertIn(str(private_dir / "secrets.env"), output)

    def test_windows_safe_path_and_no_posix_only_imports(self) -> None:
        source = STACK_CLI.read_text(encoding="utf-8")
        for banned_import in (
            "import fcntl",
            "import pwd",
            "import grp",
            "import resource",
            "import posix",
        ):
            self.assertNotIn(banned_import, source)
        self.assertNotIn("shell=True", source)
        # 所有仓库/用户路径都由 pathlib 或 runtime.paths 产出，不手拼 "/"。
        self.assertIn("from agent_stack.runtime.paths import", source)
        self.assertIn("Path(", source)

    def test_parity_helper_detects_output_and_exit_drift(self) -> None:
        self.assertEqual(
            [], parity_differences("same", "same", 0, 0))
        self.assertTrue(parity_differences("bash", "python", 0, 0))
        self.assertTrue(parity_differences("same", "same", 0, 1))


if __name__ == "__main__":
    unittest.main()
