#!/usr/bin/env python3
"""agent 驱动层：配置选择、文件信箱、HTTP 端点、可移植进程执行、沙箱策略。

钉住的是"系统可以换 agent，而流程零改动"这件事的最小事实：
  · 默认必须是 cli（装了新版本但没配置 = 行为不变）；
  · mailbox 的派发/回收集约与超时语义；
  · http 两种协议的请求体与响应解析；
  · 非 Linux 平台有可执行的 CLI 通路（不依赖 Linux 专有内核接口）；
  · 沙箱策略在 Linux 上仍 fail-closed，在无沙箱能力的平台显式降级。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import isolated_agents_config              # noqa: E402

from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents.drivers import local as LOCAL  # noqa: E402
from agent_stack.agents.drivers import mailbox as MB  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402
from agent_stack.agents.drivers.http import HttpDriver  # noqa: E402
from agent_stack.core import execution as EX  # noqa: E402
from agent_stack.core import sandbox_policy as SP  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _set_agents_cfg(path: Path, cfg: dict) -> None:
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    DRIVERS._CACHE = None


def _wait_for(pred, timeout: float = 5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_registry(tmp: Path) -> None:
    cfg = tmp / "agents.json"
    old = DRIVERS._config_path
    old_cache = DRIVERS._CACHE
    DRIVERS._config_path = lambda: cfg
    try:
        # [A] 没有配置 = 默认 cli，build 返回 None（行为与旧版逐字节一致）
        DRIVERS._CACHE = None
        check("缺配置默认 cli", DRIVERS.select("executor")[0] == "cli")
        check("缺配置 build=None", DRIVERS.build("executor") is None)

        # [B] 角色级覆盖
        _set_agents_cfg(cfg, {
            "default": "cli",
            "roles": {"executor": {"driver": "ext"}},
            "drivers": {"ext": {"type": "mailbox", "channel": "w",
                                "root": str(tmp / "mb")}},
        })
        name, opts = DRIVERS.select("executor")
        check("角色覆盖驱动名", name == "ext", name)
        check("类型合并", opts.get("type") == "mailbox", str(opts))
        drv = DRIVERS.build("executor")
        check("build mailbox", isinstance(drv, MB.MailboxDriver), str(type(drv)))
        check("其他角色仍 cli", DRIVERS.build("planner") is None)

        # [C] 未知类型 fail-closed，不静默回退
        _set_agents_cfg(cfg, {"default": "bogus",
                              "drivers": {"bogus": {"type": "nope"}}})
        try:
            DRIVERS.build("executor")
            raise AssertionError("未知驱动类型应报错")
        except DRIVERS.DriverConfigError:
            pass
    finally:
        DRIVERS._config_path = old
        DRIVERS._CACHE = old_cache


def test_mailbox_roundtrip(tmp: Path) -> None:
    root = tmp / "mailbox"
    drv = MB.MailboxDriver("ext", {"channel": "worker", "root": str(root),
                                   "poll_s": 0.05, "timeout_s": 10})
    artifact = tmp / "report.md"
    artifact.write_text("hello artifact\n", encoding="utf-8")
    holder: dict = {}

    def _run() -> None:
        try:
            holder["result"] = drv.run(RunRequest(
                role="executor", prompt="做一份报告", cwd=tmp,
                timeout=10, model="m1", topic="demo", key="executor:p1"))
        except Exception as exc:  # noqa: BLE001
            holder["error"] = f"{type(exc).__name__}: {exc}"

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    inbox = MB.channel_dir(root, "worker") / "inbox"
    check("任务信封出现", _wait_for(lambda: any(inbox.glob("*.json"))))
    task_file = next(inbox.glob("*.json"))
    task = json.loads(task_file.read_text(encoding="utf-8"))
    check("信封协议", task.get("protocol") == MB.PROTOCOL, str(task))
    check("信封角色", task.get("role") == "executor")
    check("提示词全文落盘", Path(task["prompt_file"]).read_text(
        encoding="utf-8") == "做一份报告")
    check("待办可见", len(MB.pending_tasks(root, "worker")) == 1)

    MB.save_result(root, "worker", task["task_id"], {
        "rc": 0, "output": "DONE\n报告已写", "session_id": "ext-1",
        "model": "m1", "usage": {"input": 11, "output": 22},
        "files": [str(artifact)],
        "conversation": [{"role": "user", "content": "做一份报告"},
                         {"role": "assistant", "content": "DONE\n报告已写"}],
        "meta": {"agent": "fake-heavy"}})
    thread.join(10)
    check("驱动没有抛异常", "error" not in holder, holder.get("error", ""))
    result = holder.get("result")
    check("结果存在", result is not None)
    check("rc=0", result.rc == 0, str(result))
    check("输出回收", "报告已写" in result.out, result.out)
    check("会话 id", result.session_id == "ext-1")
    check("用量", (result.input_tokens, result.output_tokens) == (11, 22))
    check("产物路径", result.files == [str(artifact)], str(result.files))
    check("完整对话回收", len(result.conversation) == 2,
          str(result.conversation))
    check("结果文件后不再待办", MB.pending_tasks(root, "worker") == [])
    check("非法任务 id 读不到", MB.load_task(root, "worker", "../escape") is None)
    try:
        MB.save_result(root, "worker", "../escape", {"rc": 0})
        raise AssertionError("非法任务 id 应被拒绝")
    except ValueError:
        pass


def test_mailbox_timeout(tmp: Path) -> None:
    root = tmp / "mailbox-timeout"
    drv = MB.MailboxDriver("ext", {"channel": "w", "root": str(root),
                                   "poll_s": 0.05, "timeout_s": 1})
    started = time.time()
    result = drv.run(RunRequest(role="executor", prompt="x", cwd=tmp,
                                timeout=1))
    elapsed = time.time() - started
    check("超时 rc=124", result.rc == 124, str(result.rc))
    check("超时原因含任务 id", "超时" in result.error, result.error)
    check("超时不伪装成功", not result.ok)
    check("按超时等待", 0.8 <= elapsed <= 5.0, str(elapsed))


class _HttpHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.calls.append({"path": self.path, "body": body,
                           "auth": self.headers.get("Authorization", "")})
        if self.path == "/fail":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        if self.path == "/v1":
            payload = {"id": "chat-1", "model": "gpt-x",
                       "choices": [{"message": {"content": "DONE openai"}}],
                       "usage": {"prompt_tokens": 3, "completion_tokens": 4}}
        else:
            payload = {"output": "DONE envelope", "session_id": "env-1",
                       "usage": {"input": 5, "output": 6},
                       "files": [], "meta": {"agent": "remote"}}
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def test_http(tmp: Path) -> None:
    server = HTTPServer(("127.0.0.1", 0), _HttpHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        env_name = "AGENT_STACK_TEST_HTTP_KEY"
        os.environ[env_name] = "secret"
        try:
            env = HttpDriver("env", {"endpoint": base + "/agent",
                                     "mode": "envelope",
                                     "api_key_env": env_name,
                                     "timeout_s": 5})
            res = env.run(RunRequest(role="planner", prompt="P", cwd=tmp))
            check("envelope rc=0", res.rc == 0, str(res))
            check("envelope 输出", res.out == "DONE envelope", res.out)
            check("envelope 会话 id", res.session_id == "env-1")
            check("envelope 用量", (res.input_tokens, res.output_tokens) == (5, 6))
            last = _HttpHandler.calls[-1]
            check("鉴权头", last["auth"] == "Bearer secret", last["auth"])
            check("角色进请求体", last["body"].get("role") == "planner")
        finally:
            os.environ.pop(env_name, None)

        oai = HttpDriver("oai", {"endpoint": base + "/v1", "mode": "openai",
                                 "model": "gpt-x", "timeout_s": 5})
        res = oai.run(RunRequest(role="executor", prompt="P", cwd=tmp))
        check("openai rc=0", res.rc == 0, str(res))
        check("openai 输出", res.out == "DONE openai", res.out)
        check("openai 用量", (res.input_tokens, res.output_tokens) == (3, 4))
        last = _HttpHandler.calls[-1]
        check("openai messages", last["body"]["messages"][-1]["content"] == "P")

        bad = HttpDriver("bad", {"endpoint": base + "/fail", "timeout_s": 5})
        res = bad.run(RunRequest(role="executor", prompt="P", cwd=tmp))
        check("HTTP 500 如实失败", res.rc == 1 and "HTTP 500" in res.error,
              res.error)
    finally:
        server.shutdown()
        server.server_close()


def test_local_process(tmp: Path) -> None:
    rc, out = LOCAL.run_process(
        [sys.executable, "-c", "import sys;print('ok');sys.exit(3)"], tmp,
        timeout=30)
    check("端口 rc 透传", rc == 3, str(rc))
    check("合并输出", "ok" in out, out)
    rc, out = LOCAL.run_process(
        [sys.executable, "-c", "print('x')"], tmp, timeout=30)
    check("成功 rc=0", rc == 0, str(rc))


def test_inbox_cli(tmp: Path) -> None:
    """外部 agent 只靠命令行就能取任务、交结果。"""
    import subprocess

    root = tmp / "cli-mailbox"
    env = {**os.environ, "AGENT_STACK_MAILBOX": str(root),
           "PYTHONPATH": str(ROOT / "src")}
    script = str(ROOT / "scripts" / "agent-inbox.py")
    drv = MB.MailboxDriver("ext", {"channel": "worker", "root": str(root),
                                   "poll_s": 0.05, "timeout_s": 10})
    holder: dict = {}

    def _run() -> None:
        holder["result"] = drv.run(RunRequest(
            role="executor", prompt="CLI 任务", cwd=tmp, timeout=10))

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    inbox = MB.channel_dir(root, "worker") / "inbox"
    check("CLI 场景任务出现", _wait_for(lambda: any(inbox.glob("*.json"))))
    task_id = next(inbox.glob("*.json")).stem

    def _cli(*args):
        return subprocess.run([sys.executable, script, *args], env=env,
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30)

    listed = _cli("list", "--channel", "worker")
    check("list 退出码 0", listed.returncode == 0, listed.stderr)
    payload = json.loads(listed.stdout)
    check("list 看到任务", payload.get("count") == 1, listed.stdout)

    shown = _cli("show", task_id, "--channel", "worker")
    check("show 退出码 0", shown.returncode == 0, shown.stderr)
    check("show 带完整提示词",
          "CLI 任务" in json.loads(shown.stdout).get("prompt", ""))

    artifact = tmp / "cli-report.md"
    artifact.write_text("cli artifact", encoding="utf-8")
    done = _cli("complete", task_id, "--channel", "worker",
                "--output-file", str(artifact), "--file", str(artifact),
                "--agent", "cli-fake")
    check("complete 退出码 0", done.returncode == 0, done.stderr)
    thread.join(10)
    result = holder.get("result")
    check("CLI 结果回收", result is not None and result.rc == 0)
    check("CLI 产物回收", result.files == [str(artifact)],
          str(getattr(result, "files", [])))


def test_session_dispatch(tmp: Path) -> None:
    """会话层真的按配置换后端，并把这一轮写进转录。"""
    from agent_stack.agents import session as S
    from agent_stack.agents.drivers.base import RunResult
    from agent_stack.ports.session import SessionStore
    from agent_stack.runtime import shutdown as SHUTDOWN
    from agent_stack.store import transcripts as TR

    class FakeDriver:
        name = "fake"

        def run(self, req):
            return RunResult(rc=0, out="DONE\nworks", model="m-fake",
                             session_id="fake-1", input_tokens=7,
                             output_tokens=9)

    class FakeLLM:
        policy = None

        def acquire(self, *a, **k):
            return {"model": "m-fake"}

        def renew(self, *a, **k):
            return True

        def release(self, *a, **k):
            return None

        def report_failure(self, *a, **k):
            return None

    class FakeProvs:
        def hermes_provider_of(self, model):
            return ""

        def hermes_env(self):
            return {}

    old_build = DRIVERS.build_named
    old_cfg_path, old_cache = DRIVERS._config_path, DRIVERS._CACHE
    SHUTDOWN.clear()
    S.set_llm(FakeLLM(), FakeProvs())
    # 隔离仓库级 config/agents.json：本机若配置了非 cli 默认驱动，不应影响本用例。
    DRIVERS._config_path = lambda: tmp / "no-agents.json"
    DRIVERS._CACHE = None
    DRIVERS.build_named = lambda name, opts=None: (
        FakeDriver() if name == "cli" else None)
    try:
        topics = tmp / "dispatch-topics"
        store = SessionStore(topics)
        result = S.run("executor", "干活", tmp, timeout=5,
                       session=("demo", "executor:p1"), store=store)
        check("外部驱动 rc=0", result.rc == 0, str(result.error))
        check("外部驱动输出", "works" in result.out, result.out)
        check("外部驱动会话 id", result.session_id == "fake-1")
        check("会话槽已记录",
              store.get("demo", "executor:p1") == "fake-1")
        rows = TR.entries(topics, "demo", "executor:p1")
        check("转录已落账", len(rows) == 1, str(rows))
        check("转录驱动名", rows[0].get("driver") == "fake", str(rows[0]))
        check("转录含提示词", "干活" in rows[0].get("prompt", ""))
        check("转录含用量", rows[0].get("input_tokens") == 7, str(rows[0]))
    finally:
        DRIVERS.build_named = old_build
        DRIVERS._config_path, DRIVERS._CACHE = old_cfg_path, old_cache
        S.set_llm(None, None)
        SHUTDOWN.clear()


def test_config_path_points_to_repo_config() -> None:
    """[回归] config/agents.json 必须解析到仓库根 config/，不是 src/config/。"""
    path = DRIVERS._config_path()
    check("agents.json 在仓库 config/ 下",
          path == ROOT / "config" / "agents.json", str(path))
    check("路径不落进 src/", "src" not in path.parts, str(path))


def test_external_driver_without_model_layer(tmp: Path) -> None:
    """外部驱动不依赖本机模型层：没有模型配置也能起会话。"""
    from agent_stack.agents import session as S
    from agent_stack.agents.drivers.base import RunResult
    from agent_stack.ports.session import SessionStore
    from agent_stack.runtime import shutdown as SHUTDOWN

    class FakeDriver:
        name = "fake"

        def run(self, req):
            return RunResult(rc=0, out="DONE", session_id="ext-1")

    old_build = DRIVERS.build_named
    old_get = S._get_llm
    SHUTDOWN.clear()
    S.set_llm(None, None)

    def _boom():
        raise RuntimeError("model layer unavailable")

    S._get_llm = _boom
    DRIVERS.build_named = lambda name, opts=None: (
        FakeDriver() if name == "cli" else None)
    try:
        # 出厂默认配置（等价于本机没有 config/agents.json）：本用例按名
        # "cli" 打桩，不能被本机 agents.json 的 default=其他 CLI 顶掉。
        with isolated_agents_config():
            store = SessionStore(tmp / "nolayer-topics")
            result = S.run("executor", "不靠模型层", tmp, timeout=5,
                           session=("demo", "executor:x"), store=store)
            check("无模型层仍可走外部驱动", result.rc == 0, str(result.error))
            check("外部会话 id 保留", result.session_id == "ext-1")
    finally:
        DRIVERS.build_named = old_build
        S._get_llm = old_get
        S.set_llm(None, None)
        SHUTDOWN.clear()


def test_sandbox_policy(tmp: Path) -> None:
    cfg = tmp / "runtime.json"
    old_path, old_cache = EX._config_path, EX._CACHE
    EX._config_path = lambda: cfg
    try:
        cfg.write_text("{}", encoding="utf-8")
        EX._CACHE = None
        enabled, required, why = SP.decision("linux")
        check("Linux auto 启用", enabled and required, why)
        enabled, required, why = SP.decision("win32")
        check("Windows auto 要求原生沙箱（不降级 off）",
              enabled and required and "AppContainer" in why
              and "不降级" in why, why)
        enabled, required, why = SP.decision("darwin")
        check("macOS auto 要求原生 Seatbelt（不降级 off）",
              enabled and required and "Seatbelt" in why
              and "不降级" in why, why)
        enabled, required, why = SP.decision("plan9")
        check("未知平台 auto fail-closed", enabled and required
              and "fail-closed" in why, why)

        cfg.write_text(json.dumps({"sandbox": "required"}), encoding="utf-8")
        EX._CACHE = None
        enabled, required, _ = SP.decision("win32")
        check("required 任何平台都启用", enabled and required)

        cfg.write_text(json.dumps({"sandbox": {"mode": "off"}}), encoding="utf-8")
        EX._CACHE = None
        enabled, required, _ = SP.decision("linux")
        check("off 显式关闭", (not enabled) and (not required))
    finally:
        EX._config_path, EX._CACHE = old_path, old_cache


def test_api_agent_boundaries(tmp: Path) -> None:
    """ApiAgent 文件边界 + 降级 fail-closed（负向）。"""
    from agent_stack.agents.drivers.api_agent import (
        ALLOW_UNSANDBOXED_ENV, ApiAgent, _win_command_allowed)
    ws = tmp / "api-ws"
    (ws / ".git" / "hooks").mkdir(parents=True)
    (ws / ".env").write_text("SECRET=1", encoding="utf-8")
    (ws / "key.pem").write_text("pem", encoding="utf-8")
    (ws / "config" / "private").mkdir(parents=True)
    (ws / "config" / "private" / "secrets.env").write_text(
        "K=1", encoding="utf-8")
    agent = ApiAgent("x", {"tools": "full"})
    req = RunRequest(role="executor", prompt="p", cwd=ws)
    out = agent._tool(req, "write_file",
                      {"path": ".git/hooks/pre-commit", "content": "evil"})
    check("write .git/hooks 被拒", out.startswith("ERROR"), out)
    check("hook 未落盘", not (ws / ".git/hooks/pre-commit").exists())
    out = agent._tool(req, "write_file",
                      {"path": ".git/config", "content": "evil"})
    check("write .git/config 被拒", out.startswith("ERROR"), out)
    out = agent._tool(req, "read_file", {"path": ".env"})
    check("read .env 被拒", out.startswith("ERROR") and "SECRET" not in out,
          out)
    out = agent._tool(req, "read_file", {"path": "key.pem"})
    check("read *.pem 被拒", out.startswith("ERROR"), out)
    out = agent._tool(req, "read_file",
                      {"path": "config/private/secrets.env"})
    check("read config/private 被拒", out.startswith("ERROR"), out)
    out = agent._tool(req, "write_file",
                      {"path": "big.txt", "content": "x" * 3_000_000})
    check("write 超限被拒", out.startswith("ERROR"), out[:80])
    check("超限文件未落盘", not (ws / "big.txt").exists())
    out = agent._tool(req, "write_file",
                      {"path": "ok.txt", "content": "hi"})
    check("正常 write 放行", out.startswith("OK"), out)
    # symlink 目标写入被拒（平台建不了 symlink 时跳过）
    try:
        (ws / "link.txt").symlink_to(ws / "ok.txt")
        out = agent._tool(req, "write_file",
                          {"path": "link.txt", "content": "evil"})
        check("write symlink 被拒", out.startswith("ERROR"), out)
        check("symlink 目标未被改写",
              (ws / "ok.txt").read_text(encoding="utf-8") == "hi")
    except (OSError, NotImplementedError):
        pass
    # Windows 护栏：解释器默认拒，只读命令放行，opt-in 放行解释器
    check("win python 默认拒", bool(_win_command_allowed("python evil.py")))
    check("win pytest 默认拒", bool(_win_command_allowed("pytest -q")))
    check("win 只读放行", _win_command_allowed("dir") == "")
    check("win opt-in 解释器放行",
          _win_command_allowed("python ok.py", allow_unsafe=True) == "")
    check("win opt-in 破坏性仍拒",
          bool(_win_command_allowed("del x", allow_unsafe=True)))
    # 无沙箱降级 fail-closed：伪造 wrap 返回未隔离 note
    from agent_stack.runtime import sandbox as SANDBOX
    old_wrap = SANDBOX.wrap
    old_env = os.environ.pop(ALLOW_UNSANDBOXED_ENV, None)
    SANDBOX.wrap = lambda cmd, wd, **kw: (["/bin/sh", "-c", cmd],
                                          "未安装 bwrap，命令未隔离")
    try:
        out = agent._tool(req, "run_command", {"command": "echo hello"})
        check("无沙箱默认拒绝执行",
              out.startswith("ERROR") and "未执行" in out, out)
        os.environ[ALLOW_UNSANDBOXED_ENV] = "1"
        if os.name != "nt":
            out = agent._tool(req, "run_command",
                              {"command": "echo hello"})
            check("opt-in 后裸跑并标注",
                  "hello" in out and "沙箱降级" in out, out)
    finally:
        SANDBOX.wrap = old_wrap
        os.environ.pop(ALLOW_UNSANDBOXED_ENV, None)
        if old_env is not None:
            os.environ[ALLOW_UNSANDBOXED_ENV] = old_env


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            test_registry(tmp)
            test_mailbox_roundtrip(tmp)
            test_mailbox_timeout(tmp)
            test_http(tmp)
            test_local_process(tmp)
            test_inbox_cli(tmp)
            test_session_dispatch(tmp)
            test_external_driver_without_model_layer(tmp)
            test_config_path_points_to_repo_config()
            test_sandbox_policy(tmp)
            test_api_agent_boundaries(tmp)
        print("全部通过")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
