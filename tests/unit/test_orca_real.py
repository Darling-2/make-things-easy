#!/usr/bin/env python3
"""真 Orca 联调测试（默认跳过，仅 `AGENT_STACK_TEST_REAL_ORCA=1` 时运行）。

隔离边界（不启动任何真实 agent / 不调用模型）：
  · 用本机 `orca` CLI 在临时 HOME + `ORCA_USER_DATA_PATH` + 随机端口起
    headless `orca serve`；
  · 临时 git 仓库（带 github remote 以便项目身份匹配）→
    `project setup-existing-folder` → `worktree create` → `terminal create`
    拿 coordinator 终端 handle；
  · 用我们的 `OrcaDriver` + `orca_bridge` 验证真机 1.4.321 命令面：
    status 多行 pretty JSON + runtime.reachable 判活、run-create /
    task-create --run / task-list --run / dispatch-show（未派发 null）/
    check --peek 解析，以及 ORCA_TERMINAL_HANDLE 身份注入。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.drivers import orca as ORCA  # noqa: E402
from agent_stack.flow import orca_bridge as OB  # noqa: E402
from agent_stack.runtime import capability_host as CH  # noqa: E402

_ENV_FLAG = "AGENT_STACK_TEST_REAL_ORCA"


def _orca_bin() -> str:
    raw = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if raw and os.path.isfile(raw) and os.access(raw, os.X_OK):
        return raw
    return shutil.which("orca") or ""


def _free_port() -> int:  # noqa: dup（测试自包含端口夹具，文件可独立直跑）
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@unittest.skipUnless(
    os.environ.get(_ENV_FLAG) == "1" and _orca_bin(),
    "真 Orca 联调默认跳过（设 AGENT_STACK_TEST_REAL_ORCA=1 且本机有 orca CLI）")
class RealOrcaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bin = _orca_bin()
        cls.tmp = Path(tempfile.mkdtemp(prefix="orca-real-test-"))
        cls.repo = cls.tmp / "repo"
        cls.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(cls.repo)], check=False)
        (cls.repo / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(cls.repo), "add", "."], check=False)
        subprocess.run(["git", "-C", str(cls.repo), "-c",
                        "user.email=a@b.c", "-c", "user.name=t", "commit",
                        "-qm", "init"], check=False)
        subprocess.run(["git", "-C", str(cls.repo), "remote", "add", "origin",
                        "https://github.com/acme/smoke.git"], check=False)
        cls.port = _free_port()
        cls.env = dict(os.environ)
        cls.env.update({
            "HOME": str(cls.tmp),
            "ORCA_USER_DATA_PATH": str(cls.tmp / "orca-data"),
            "ORCA_TEST_SANDBOX": str(cls.tmp),
        })
        (cls.tmp / "orca-data").mkdir(parents=True, exist_ok=True)
        cls.proc = subprocess.Popen(
            [cls.bin, "serve", "--port", str(cls.port), "--bind",
             "127.0.0.1", "--no-pairing", "--json"], env=cls.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True)
        ready = False
        for _ in range(80):
            rc, out, _err = cls._run(["status", "--json"], timeout=6)
            try:
                if rc == 0 and json.loads(out).get("result", {}).get(
                        "runtime", {}).get("reachable"):
                    ready = True
                    break
            except ValueError:  # noqa: swallow（启动中 status 输出还不是 JSON，继续轮询）
                pass
            time.sleep(0.4)
        if not ready:
            cls.tearDownClass()
            raise RuntimeError("真 Orca runtime 未能在超时内启动")
        rc, out, err = cls._run([
            "project", "setup-existing-folder",
            "--project", "github:acme/smoke", "--host", "local",
            "--path", str(cls.repo), "--kind", "git", "--json"])
        if rc != 0:
            cls.tearDownClass()
            raise RuntimeError(f"Orca 项目注册失败：{out} {err}")
        rc, out, err = cls._run([
            "worktree", "create", "--name", "coord-wt",
            "--project", "github:acme/smoke", "--setup", "skip", "--json"])
        if rc != 0:
            cls.tearDownClass()
            raise RuntimeError(f"Orca worktree 创建失败：{out} {err}")
        wt_id = ""
        try:
            res = json.loads(out).get("result") or {}
            wt_id = str((res.get("worktree") or {}).get("id") or "")
        except ValueError:
            wt_id = ""
        if not wt_id:
            cls.tearDownClass()
            raise RuntimeError(f"Orca worktree 未返回 id：{out[:300]}")
        rc, out, err = cls._run([
            "terminal", "create", "--worktree", wt_id,
            "--title", "agent-stack-coord", "--command", "sleep 120",
            "--json"])
        handle = ""
        try:
            res = json.loads(out).get("result") or {}
            handle = str((res.get("terminal") or {}).get("handle") or "")
        except ValueError:
            handle = ""
        if rc != 0 or not handle:
            cls.tearDownClass()
            raise RuntimeError(f"Orca coordinator 终端创建失败：{out} {err}")
        cls.handle = handle
        cls.wt_id = wt_id
        cls.bridge_root = cls.tmp / "bridge"
        cls.caps = cls.tmp / "capabilities.json"
        cls.caps.write_text(json.dumps({"version": 1, "bindings": {
            "agent.execution": {
                "mode": "prefer_external", "external": "orca",
                "builtin": "shell",
                "probe": {"kind": "cli", "command": cls.bin,
                          "version_args": ["--version"], "timeout_s": 5.0},
                "untrusted_allowed": False}}}), encoding="utf-8")
        cls.old_caps = os.environ.get("AGENT_STACK_CAPABILITIES_FILE")
        cls.old_orca_env = {k: os.environ.get(k) for k in (
            "ORCA_USER_DATA_PATH", "ORCA_TEST_SANDBOX")}
        # 我们的 driver 子进程继承测试进程 env：必须指向隔离 runtime，
        # 否则会连到默认 profile（未运行 → runtime unreachable）。
        os.environ["ORCA_USER_DATA_PATH"] = cls.env["ORCA_USER_DATA_PATH"]
        os.environ["ORCA_TEST_SANDBOX"] = str(cls.tmp)
        os.environ["AGENT_STACK_CAPABILITIES_FILE"] = str(cls.caps)
        CH.clear_cache()

    @classmethod
    def _run(cls, args, timeout: float = 30.0):
        proc = subprocess.run([cls.bin, *args], env=cls.env,
                              capture_output=True, text=True,
                              timeout=timeout)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    @classmethod
    def tearDownClass(cls):
        try:
            if getattr(cls, "proc", None) is not None:
                os.killpg(cls.proc.pid, signal.SIGTERM)
                cls.proc.wait(timeout=6)
        except Exception:  # noqa: BLE001（清理尽力而为）
            try:
                os.killpg(cls.proc.pid,
                          getattr(signal, "SIGKILL", signal.SIGTERM))
            except Exception:  # noqa: BLE001  # noqa: swallow（清理收尾：进程可能已退出，不影响断言）
                pass
        try:
            cls.proc.communicate(timeout=2)
        except Exception:  # noqa: BLE001  # noqa: swallow（清理收尾：管道可能已关闭，不影响断言）
            pass
        # Electron serve 会 fork 出 daemon/terminal-host/login（脱离父进程组）；
        # 按本测试临时目录路径精准清理，避免残留进程拖垮后续 fork 密集型测试。
        try:
            ps = subprocess.run(["ps", "-eo", "pid=,command="],
                                capture_output=True, text=True, timeout=10)
            for line in ps.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) != 2 or str(cls.tmp) not in parts[1]:
                    continue
                try:
                    os.kill(int(parts[0]), signal.SIGTERM)
                except (OSError, ValueError):  # noqa: swallow（清理收尾：进程可能已退出）
                    pass
        except Exception:  # noqa: BLE001  # noqa: swallow（清理收尾：ps 不可用不影响断言）
            pass
        old = getattr(cls, "old_caps", None)
        if old is None:
            os.environ.pop("AGENT_STACK_CAPABILITIES_FILE", None)
        else:
            os.environ["AGENT_STACK_CAPABILITIES_FILE"] = old
        for key, value in getattr(cls, "old_orca_env", {}).items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        CH.clear_cache()
        shutil.rmtree(getattr(cls, "tmp", ""), ignore_errors=True)

    def _driver(self, **extra) -> ORCA.OrcaDriver:
        opts = {"command": [self.bin], "agent": "codex",
                "terminal_handle": self.handle,
                "command_timeout_s": 20, "worktree": "current"}
        opts.update(extra)
        return ORCA.OrcaDriver("orca-real", opts)

    def test_real_status_pretty_json_and_version(self):
        driver = self._driver()
        rc, payload, err = driver._call(
            ["status", "--json"], str(self.repo), 20)
        self.assertEqual(rc, 0, err)
        self.assertTrue((payload.get("runtime") or {}).get("reachable"),
                        payload)
        vstate = ORCA.probe_orca_version([self.bin], timeout_s=10.0)
        self.assertTrue(vstate.get("detected_version"),
                        vstate)
        self.assertNotEqual(vstate.get("status"), "unavailable", vstate)

    def test_real_prepare_dispatch_and_queries(self):
        driver = self._driver()
        prep = OB.prepare_dispatch(
            driver, self.bridge_root, topic_id="t-real", unit_id="u-real",
            prompt="real smoke spec", cwd=self.repo, role="executor")
        self.assertTrue(prep.get("ok"), prep)
        link = prep.get("link") or {}
        run_id = link.get("run_id") or ""
        task_id = link.get("task_id") or ""
        self.assertTrue(run_id and task_id, link)
        tasks = driver.list_tasks(str(self.repo), run_id=run_id)
        self.assertTrue(any(t.get("task_id") == task_id for t in tasks),
                        tasks)
        got = driver.get_task(task_id, str(self.repo))
        self.assertEqual(got.get("task_id"), task_id)
        # 真机 task 未派 worker 时 dispatch-show 返回 dispatch=null。
        self.assertIsNone(got.get("dispatch"))
        self.assertIn("尚未派发", str(got.get("dispatch_error") or ""))
        inbox = driver.peek_inbox(run_id, str(self.repo))
        self.assertIsInstance(inbox, list)
        poll = OB.poll_events(driver, self.bridge_root, run_id=run_id,
                              cwd=str(self.repo))
        self.assertTrue(poll.get("ok"), poll)
        self.assertEqual(poll.get("events"), [])

    def test_real_worker_start_requires_agent_or_terminal(self):
        driver = self._driver(agent="")
        driver.terminal = ""
        res = driver.run(ORCA.RunRequest(
            role="executor", prompt="hi", cwd=self.repo, timeout=5))
        self.assertNotEqual(res.rc, 0)
        self.assertIn("--agent", res.error)

    def test_real_worker_start_non_agent_terminal_fails_honestly(self):
        """真机 worker-start 命令面：非 agent 终端被 Orca 拒绝，如实报错且不造 dispatch。

        不启动任何真实 agent / 模型（只复用 sleep 终端），验证 create_dispatch
        确实打到真 Orca、错误原样回传、映射停在 task_created。
        """
        rc, out, err = self._run([
            "terminal", "create", "--worktree", self.wt_id,
            "--title", "not-an-agent", "--command", "sleep 60", "--json"])
        handle = ""
        try:
            res = json.loads(out).get("result") or {}
            handle = str((res.get("terminal") or {}).get("handle") or "")
        except ValueError:
            handle = ""
        self.assertEqual(rc, 0, err)
        self.assertTrue(handle, out)
        driver = self._driver(agent="", terminal=handle)
        prep = OB.prepare_dispatch(
            driver, self.bridge_root, topic_id="t-real-ws", unit_id="u-real-ws",
            prompt="real worker-start smoke", cwd=self.repo, role="executor")
        self.assertTrue(prep.get("ok"), prep)
        res = OB.create_dispatch(
            driver, self.bridge_root, topic_id="t-real-ws", unit_id="u-real-ws",
            prompt="real worker-start smoke", cwd=self.repo, role="executor",
            agent="", trust="")
        self.assertFalse(res.get("ok"), res)
        err_text = str(res.get("error") or "")
        self.assertIn("worker-start", err_text)
        self.assertTrue("agent_unconfigured" in err_text
                        or "not running a recognized agent" in err_text,
                        err_text)
        got = driver.get_task(prep["task_id"], str(self.repo))
        self.assertIsNone(got.get("dispatch"))
        link = OB.link_for(self.bridge_root, topic_id="t-real-ws",
                           unit_id="u-real-ws") or {}
        self.assertEqual(link.get("status"), "task_created")
        self.assertEqual(link.get("dispatch_id") or "", "")


if __name__ == "__main__":
    unittest.main()
