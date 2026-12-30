#!/usr/bin/env python3
"""CLI parity（R7/R8）：`skills` / `search` / `memory` 子命令与机器可读契约。

钉住：
  · 三个新入口 `--json` 输出同名字段、失败非零退出并写 `error: <code>: <message>`；
  · `skills get <name>` 取混合存根的权威正文（内置 guide.md），可按版本取归档；
  · `bin/agent-stack` 有 skills/search/memory 分发且帮助可见、bash 语法合法；
  · docscheck 的混合存根闸：真仓库 0 不一致，负向（缺 guide/缺 CLI）必红。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.ops import docscheck as DC  # noqa: E402


def _bash_bin() -> str | None:
    """找可用的 bash 绝对路径：Windows 上 PATH 里的 `bash` 可能先命中
    System32 的 WSL 启动器（没装发行版 → 直接 exit 1，把所有 CLI 冒烟测红）。
    优先找 Git for Windows 自带的 bash（相对于 git 可执行文件定位）。"""
    cands: list[str] = []
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            root = Path(git).resolve().parent.parent
            cands += [str(root / "bin" / "bash.exe"),
                      str(root / "usr" / "bin" / "bash.exe")]
        cands += [r"C:\Program Files\Git\bin\bash.exe",
                  r"C:\Program Files\Git\usr\bin\bash.exe"]
    found = shutil.which("bash")
    if found:
        cands.append(found)
    for c in cands:
        if c and Path(c).is_file() and (
                os.name != "nt" or "system32" not in c.lower()):
            return c
    return None


BASH = _bash_bin()

SKILL_V1 = """---
name: cli-skill
description: "CLI 契约测试技能"
version: "0.1"
---

# CLI Skill

步骤一
"""
SKILL_V2 = SKILL_V1.replace("步骤一", "步骤一\n步骤二")


def _base_env(tmp: Path) -> dict:
    env = dict(os.environ)
    for key in ("AGENT_STACK_SESSION_COMPRESS",
                "AGENT_STACK_PROFILE_INJECT",
                "AGENT_STACK_OUTBOUND_MASK",
                "AGENT_STACK_TOOL_APPROVAL"):
        env.pop(key, None)
    env.update({
        "HOME": str(tmp),
        # Windows 的 Path.home() 读 USERPROFILE 不读 HOME：不设它隔离会漏到真实用户目录。
        "USERPROFILE": str(tmp),
        "AGENT_STACK_HOME": str(tmp),
        "AGENT_STACK_LIFE_DIR": str(tmp / "life"),
        "AGENT_STACK_SKILLS_DIR": str(tmp / "skills"),
        "AGENT_STACK_PROFILE_DIR": str(tmp / "profile"),
        "AGENT_STACK_GLOBAL_INDEX": str(tmp / "index" / "global.sqlite3"),
        "PYTHONIOENCODING": "utf-8",
    })
    return env


def _run(argv: list[str], env: dict, *, script: bool = True):
    cmd = [sys.executable, *argv] if script else argv
    return subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                          text=True, timeout=60)


class SkillsCliTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="cli-skills-")
        self.tmp = Path(self._td.name)
        self.env = _base_env(self.tmp)
        self.v1 = self.tmp / "v1.md"
        self.v2 = self.tmp / "v2.md"
        self.v1.write_text(SKILL_V1, encoding="utf-8")
        self.v2.write_text(SKILL_V2, encoding="utf-8")

    def tearDown(self):
        self._td.cleanup()

    def _skills(self, *args: str):
        return _run([str(ROOT / "scripts" / "skills.py"), *args], self.env)

    def test_full_lifecycle_json_contract(self):
        r = self._skills("list", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        listed = json.loads(r.stdout)
        self.assertIn("skills", listed)
        self.assertIn("errors", listed)
        self.assertIn("root", listed)
        # 内置存根通过 get 取权威正文（guide.md，而非存根）。
        got = self._skills("get", "skill-capture", "--json")
        self.assertEqual(got.returncode, 0, got.stderr)
        payload = json.loads(got.stdout)
        self.assertTrue(payload["stub"])
        self.assertIn("沉淀（skill-capture）", payload["content"])
        # 草稿 → 审查 → 发布。
        draft = self._skills("draft", "cli-skill", "--content-file",
                             str(self.v1), "--author", "planner",
                             "--topic", "t-1", "--evidence", "e-1", "--json")
        self.assertEqual(draft.returncode, 0, draft.stderr)
        self.assertEqual(json.loads(draft.stdout)["status"], "open")
        bad = self._skills("review", "cli-skill", "--checker", "planner",
                           "--verdict", "pass")
        self.assertEqual(bad.returncode, 1)
        self.assertRegex(bad.stderr.strip(), r"^error: self_review: ")
        review = self._skills("review", "cli-skill", "--checker", "checker-2",
                              "--verdict", "pass", "--json")
        self.assertEqual(review.returncode, 0, review.stderr)
        self.assertTrue(json.loads(review.stdout)["independent"])
        pub = self._skills("publish", "cli-skill", "--version", "1.0.0",
                           "--actor", "human", "--json")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        published = json.loads(pub.stdout)
        self.assertEqual(published["version"], "1.0.0")
        self.assertTrue(Path(published["path"]).is_file())
        # 第二版 + 回滚 + 按版本取。
        self._skills("draft", "cli-skill", "--content-file", str(self.v2),
                     "--author", "planner", "--topic", "t-2", "--json")
        self._skills("review", "cli-skill", "--checker", "checker-2",
                     "--verdict", "pass")
        pub2 = self._skills("publish", "cli-skill", "--version", "1.1.0",
                            "--json")
        self.assertEqual(pub2.returncode, 0, pub2.stderr)
        rb = self._skills("rollback", "cli-skill", "--to-version", "1.0.0",
                          "--actor", "human", "--json")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertTrue(json.loads(rb.stdout)["byte_identical"])
        archived = self._skills("get", "cli-skill", "--version", "1.0.0",
                                "--json")
        self.assertEqual(archived.returncode, 0, archived.stderr)
        self.assertEqual(json.loads(archived.stdout)["source"], "archive")
        latest = self._skills("get", "cli-skill")
        self.assertEqual(latest.returncode, 0, latest.stderr)
        self.assertIn("步骤一", latest.stdout)
        self.assertNotIn("步骤二", latest.stdout)
        status = self._skills("status", "cli-skill", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertGreaterEqual(len(json.loads(status.stdout)["archives"]), 1)
        # 错误契约：非零退出 + error: <code>: <message>。
        missing = self._skills("get", "does-not-exist")
        self.assertEqual(missing.returncode, 1)
        self.assertRegex(missing.stderr.strip(), r"^error: not_found: ")
        invalid = self._skills("draft", "../evil", "--content-file",
                               str(self.v1), "--author", "a", "--topic", "t")
        self.assertEqual(invalid.returncode, 1)
        self.assertRegex(invalid.stderr.strip(), r"^error: invalid_name: ")
        # help 退出 0。
        help_out = self._skills("--help")
        self.assertEqual(help_out.returncode, 0)
        self.assertIn("publish", help_out.stdout)


class SearchAndMemoryCliTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="cli-search-")
        self.tmp = Path(self._td.name)
        self.env = _base_env(self.tmp)
        topics = self.tmp / "topics"
        (topics / "t1" / "phase3_aggregated").mkdir(parents=True)
        (topics / "t1" / "phase3_aggregated" / "report.md").write_text(
            "跨主题检索验证：FTS5 命中中文关键词。", encoding="utf-8")
        self.topics = topics

    def tearDown(self):
        self._td.cleanup()

    def _search(self, *args: str):
        return _run([str(ROOT / "scripts" / "search.py"), *args], self.env)

    def _memory(self, *args: str):
        return _run([str(ROOT / "scripts" / "memory.py"), *args], self.env)

    def test_search_cli_contract(self):
        status = self._search("--status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        before = json.loads(status.stdout)
        self.assertEqual(before["status"], "unknown")
        self.assertIsNone(before["files"])
        self.assertIsNone(before["topics"])
        # 库不存在时查询：非零 + index_missing。
        missing = self._search("中文关键词")
        self.assertEqual(missing.returncode, 1)
        self.assertRegex(missing.stderr.strip(), r"^error: index_missing: ")
        indexed = self._search("--index", "--topics-dir", str(self.topics),
                               "--json")
        self.assertEqual(indexed.returncode, 0, indexed.stderr)
        report = json.loads(indexed.stdout)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["indexed"], 1)
        found = self._search("中文关键词", "--json")
        self.assertEqual(found.returncode, 0, found.stderr)
        rows = json.loads(found.stdout)["results"]
        self.assertEqual(rows[0]["topic"], "t1")
        self.assertIn("FTS5", rows[0]["snippet"])
        self.assertEqual(len(rows[0]["sha256"]), 64)
        again = self._search("中文关键词", "--index", "--topics-dir",
                             str(self.topics), "--json")
        payload = json.loads(again.stdout)
        self.assertIn("index", payload)
        self.assertEqual(payload["index"]["indexed"], 0)
        help_out = self._search("--help")
        self.assertEqual(help_out.returncode, 0)

    def test_memory_cli_contract(self):
        status = self._memory("status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        payload = json.loads(status.stdout)
        self.assertEqual(payload["limits"], {"USER": 1375, "MEMORY": 2200})
        self.assertFalse(payload["inject_enabled"])
        self.assertEqual(payload["items"]["USER"]["status"], "unknown")
        wrote = self._memory("write", "USER", "--content", "偏好简洁",
                             "--json")
        self.assertEqual(wrote.returncode, 0, wrote.stderr)
        self.assertEqual(json.loads(wrote.stdout)["chars"], 4)
        got = self._memory("get", "USER", "--json")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(json.loads(got.stdout)["content"], "偏好简洁")
        over = self._memory("write", "USER", "--content", "x" * 1376)
        self.assertEqual(over.returncode, 1)
        self.assertRegex(over.stderr.strip(), r"^error: memory_limit: ")
        kept = self._memory("get", "USER")
        self.assertEqual(kept.stdout.strip(), "偏好简洁")
        help_out = self._memory("--help")
        self.assertEqual(help_out.returncode, 0)


class BinAndDocscheckParityTests(unittest.TestCase):
    def test_bin_dispatch_and_help_and_bash_syntax(self):
        if not BASH:
            self.skipTest("没有可用的 bash（Windows 仅找到未安装发行版的 WSL 启动器）")
        bin_file = ROOT / "bin" / "agent-stack"
        text = bin_file.read_text(encoding="utf-8")
        for name in ("skills", "search", "memory"):
            self.assertRegex(text, rf"(?m)^\s*{name}\)\s+shift;")
            self.assertIn(f"scripts/{name}.py", text)
        syntax = subprocess.run([BASH, "-n", str(bin_file)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(syntax.returncode, 0,
                         f"{syntax.stdout!r} {syntax.stderr!r}")
        help_run = subprocess.run(
            [BASH, str(bin_file), "--help"], capture_output=True, text=True,
            timeout=60, env=dict(os.environ, AGENT_STACK_HOME=str(ROOT)))
        self.assertEqual(help_run.returncode, 0,
                         f"{help_run.stdout[:300]!r} {help_run.stderr[:300]!r}")
        for needle in ("skills list|get", "search [关键词]",
                       "memory status|get|write"):
            self.assertIn(needle, help_run.stdout)
        with tempfile.TemporaryDirectory(prefix="bin-mem-") as td:
            env = _base_env(Path(td))
            run = subprocess.run(
                [BASH, str(bin_file), "memory", "status", "--json"],
                capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(run.returncode, 0,
                             f"out={run.stdout[:300]!r} err={run.stderr[:300]!r}")
            self.assertEqual(json.loads(run.stdout)["limits"]["USER"], 1375)

    def test_status_uses_portable_memory_reader_and_labels_lease_record(self):
        if not BASH:
            self.skipTest("没有可用的 bash（Windows 仅找到未安装发行版的 WSL 启动器）")
        with tempfile.TemporaryDirectory(prefix="bin-status-") as td:
            home = Path(td)
            life = home / "life"
            life.mkdir()
            (life / "loop.lease").write_text(
                json.dumps({"loop": "flow", "pid": 2147483647,
                            "at": "2026-12-27 12:00:00"}),
                encoding="utf-8")
            env = _base_env(home)
            run = subprocess.run(
                [BASH, str(ROOT / "bin" / "agent-stack"), "status"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                timeout=60)
        output = run.stdout + run.stderr
        self.assertEqual(run.returncode, 0, output[-1000:])
        self.assertNotIn("free: command not found", output)
        self.assertRegex(output, r"内存\s+(可用|未知)")
        self.assertIn("租约文件记录：", output)
        self.assertIn("（仅为文件记录）", output)
        self.assertNotIn("谁真的在推 topic", output)

    def test_topic_status_list_and_tasks_show_quad_state(self):
        if not BASH:
            self.skipTest("没有可用的 bash（Windows 仅找到未安装发行版的 WSL 启动器）")
        with tempfile.TemporaryDirectory(prefix="quad-topic-cli-") as td:
            home = Path(td)
            tdir = home / "topics" / "q1"
            node = tdir / "nodes" / "root"
            node.mkdir(parents=True)
            (tdir / "meta.json").write_text(json.dumps({
                "engine_version": "quad_step_v1", "phase": "closed",
                "terminal_outcome": "succeeded", "unit_id": "root",
                "root_topic_id": "root", "created_at": "2026-12-28 10:00:00",
            }, ensure_ascii=False), encoding="utf-8")
            (node / "unit.json").write_text(json.dumps({
                "unit_id": "root", "parent_id": None, "phase": "COMPLETED",
                "control_state": "running", "superseded_by": "",
            }), encoding="utf-8")
            (node / "events.jsonl").write_text(
                '{"event":"unit.done"}\n{"event":"unit.closed"}\n',
                encoding="utf-8")
            env = _base_env(home)
            env["AGENT_STACK_TOPICS"] = str(home / "topics")
            status = _run(["scripts/topic.py", "status", "q1"], env)
            out = status.stdout + status.stderr
            self.assertEqual(status.returncode, 0, out)
            self.assertIn("closed/succeeded", out)
            self.assertIn("Quad", out)
            self.assertIn("Unit 活跃 1/1", out)
            self.assertNotIn("运行中", out)
            listed = _run(["scripts/topic.py", "list"], env)
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertIn("q1", listed.stdout)
            self.assertIn("closed/succeeded", listed.stdout)
            tasks = subprocess.run(
                [BASH, str(ROOT / "bin" / "agent-stack"), "tasks"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                timeout=60)
            tout = tasks.stdout + tasks.stderr
            self.assertEqual(tasks.returncode, 0, tout[-1000:])
            self.assertIn("q1", tout)
            self.assertIn("Quad closed/succeeded", tout)
            self.assertNotIn("还没有任何 topic 账本", tout)
            # bin tasks 也必须走 runtime.paths（AGENT_STACK_HOME），
            # 不能写死 $HOME/topics 读错隔离实例。
            env2 = dict(env)
            env2["HOME"] = str(home / "empty-home")
            (home / "empty-home").mkdir()
            tasks2 = subprocess.run(
                [BASH, str(ROOT / "bin" / "agent-stack"), "tasks"],
                cwd=str(ROOT), env=env2, capture_output=True, text=True,
                timeout=60)
            t2 = tasks2.stdout + tasks2.stderr
            self.assertEqual(tasks2.returncode, 0, t2[-1000:])
            self.assertIn("q1", t2)
            self.assertIn("Quad closed/succeeded", t2)

    def test_docscheck_skill_stub_gate_positive_and_negative(self):
        self.assertEqual(DC.skill_stub_mismatches(20, ROOT), [])
        with tempfile.TemporaryDirectory(prefix="stub-gate-") as td:
            stack = Path(td)
            (stack / "skills" / "demo").mkdir(parents=True)
            (stack / "skills" / "demo" / "SKILL.md").write_text(
                "---\nname: demo\ndescription: \"d\"\nstub: true\n---\n\n"
                "运行 agent-stack skills get demo\n", encoding="utf-8")
            (stack / "bin").mkdir()
            (stack / "bin" / "agent-stack").write_text(
                "case \"$1\" in\n  help) ;;\nesac\n", encoding="utf-8")
            found = DC.skill_stub_mismatches(20, stack)
            titles = " | ".join(m["title"] for m in found)
            self.assertIn("guide.md", titles)
            self.assertIn("CLI 入口缺失", titles)
            # 修复：补 guide.md + CLI 分发后 0 不一致。
            (stack / "skills" / "demo" / "guide.md").write_text(
                "# 正文\n", encoding="utf-8")
            (stack / "bin" / "agent-stack").write_text(
                "case \"$1\" in\n  skills) ;;\nesac\n", encoding="utf-8")
            self.assertEqual(DC.skill_stub_mismatches(20, stack), [])
            # 坏 frontmatter 也红。
            (stack / "skills" / "bad").mkdir()
            (stack / "skills" / "bad" / "SKILL.md").write_text(
                "no frontmatter", encoding="utf-8")
            bad = DC.skill_stub_mismatches(20, stack)
            self.assertTrue(any("缺 frontmatter" in m["title"] for m in bad))


    def test_docscheck_bare_and_flow_commands_negative(self):
        # 批4：裸 agent-stack / flow.py 子命令 / 根 README 纳入
        # 扫描；写错必红，写对（含版本散文）不误报。
        with tempfile.TemporaryDirectory(prefix="docscheck-") as td:
            stack = Path(td)
            (stack / "bin").mkdir()
            (stack / "bin" / "agent-stack").write_text(
                "case \"$1\" in\n  setup) ;;\n  doctor) ;;\nesac\n",
                encoding="utf-8")
            (stack / "scripts").mkdir()
            (stack / "scripts" / "flow.py").write_text(
                'sub.add_parser("cockpit")\n', encoding="utf-8")
            (stack / "docs").mkdir()
            (stack / "docs" / "A.md").write_text(
                "跑 agent-stack setup 与 flow.py cockpit；"
                "基线 agent-stack v6.85。\n", encoding="utf-8")
            (stack / "README.md").write_text(
                "agent-stack nosuchcmd\nflow.py nosuchverb\n",
                encoding="utf-8")
            found = DC.docs_mismatches(20, stack)
            titles = " | ".join(m["title"] for m in found)
            self.assertIn("nosuchcmd", titles)
            self.assertIn("nosuchverb", titles)
            self.assertNotIn("v6", titles)
            # 修好后 0 不一致
            (stack / "README.md").write_text(
                "agent-stack setup\n", encoding="utf-8")
            self.assertEqual(DC.docs_mismatches(20, stack), [])
            # help 反向：核心命令不在 --help 必红
            (stack / "bin" / "agent-stack").write_text(
                "#!/bin/sh\necho 'setup doctor'\n", encoding="utf-8")
            (stack / "bin" / "agent-stack").chmod(0o755)
            (stack / "scripts" / "flow.py").write_text(
                "print('cockpit watch')\n", encoding="utf-8")
            help_found = DC.help_mismatches(stack)
            help_titles = " | ".join(m["title"] for m in help_found)
            self.assertIn("submit", help_titles)
            self.assertIn("steer", help_titles)


class ShellCliPortabilityTests(unittest.TestCase):
    """macOS/跨平台 CLI 冒烟：不依赖 Linux 的 hostname -I，且无失效脚本引用。"""

    def test_dash_commands_do_not_call_linux_hostname_flag(self):
        if not BASH:
            self.skipTest("没有可用的 bash（Windows 仅找到未安装发行版的 WSL 启动器）")
        with tempfile.TemporaryDirectory(prefix="bin-dash-") as td:
            env = _base_env(Path(td))
            for sub in ("dash", "console"):
                run = subprocess.run(
                    [BASH, str(ROOT / "bin" / "agent-stack"), sub, "token"],
                    cwd=str(ROOT), env=env, capture_output=True, text=True,
                    timeout=60)
                self.assertEqual(run.returncode, 0,
                                 f"out={run.stdout[:300]!r} err={run.stderr[:300]!r}")
                self.assertNotIn("hostname", run.stderr)
                self.assertNotIn("illegal option", run.stderr)

    def test_keys_list_is_self_contained_and_never_prints_secret(self):
        if not BASH:
            self.skipTest("没有可用的 bash（Windows 仅找到未安装发行版的 WSL 启动器）")
        with tempfile.TemporaryDirectory(prefix="bin-keys-") as td:
            env = _base_env(Path(td))
            env["GATEWAY_KEY"] = "super-secret-value-for-test"
            run = subprocess.run(
                [BASH, str(ROOT / "bin" / "agent-stack"), "keys", "list"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                timeout=60)
        self.assertEqual(run.returncode, 0,
                         f"out={run.stdout[:300]!r} err={run.stderr[:300]!r}")
        self.assertIn("GATEWAY_KEY", run.stdout)
        self.assertIn("已配置", run.stdout)
        self.assertNotIn("super-secret-value-for-test", run.stdout + run.stderr)
        self.assertNotIn("add-key.sh", run.stderr)

    def test_flow_phases_prints_current_engines_without_stale_import(self):
        run = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "flow.py"), "phases"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertIn("MICRO_PLANNING", run.stdout)
        self.assertIn("WAITING_CHILDREN", run.stdout)
        self.assertIn("received", run.stdout)


if __name__ == "__main__":
    unittest.main()
