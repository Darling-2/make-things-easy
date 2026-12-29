#!/usr/bin/env python3
"""Agent 壳：系统只调用 agent，壳把 agent / API 的差异包在里面。

钉住四件事：
  · 壳是驱动的一种，`DRIVERS.build(role)` 返回的仍是 agent（对系统透明）；
  · 指定 agent → 委托；只有 api → 默认 agent 包住模型 API；
  · 默认 agent 的单轮、工具循环、路径越界与错误上报；
  · 会话层经由壳跑通“只有 API”的角色，并把 shell/backend 写进转录。
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents import shell as SHELL  # noqa: E402
from agent_stack.agents.drivers.api_agent import ApiAgent  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402
from agent_stack.agents.drivers.http import HttpDriver  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


class _ApiHandler(BaseHTTPRequestHandler):
    script: list[str] = []
    calls: list[dict] = []

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.calls.append({"path": self.path, "body": body})
        if self.path == "/fail":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        content = self.script.pop(0) if self.script else "DONE"
        payload = {"id": f"api-{len(self.calls)}",
                   "model": body.get("model") or "m",
                   "choices": [{"message": {"content": content}}],
                   "usage": {"prompt_tokens": 3, "completion_tokens": 4}}
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _serve() -> tuple[HTTPServer, int, threading.Thread]:
    server = HTTPServer(("127.0.0.1", 0), _ApiHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1], thread


def _agents_cfg(path: Path, cfg: dict) -> tuple:
    old = DRIVERS._config_path, DRIVERS._CACHE
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    DRIVERS._config_path = lambda: path
    DRIVERS._CACHE = None
    return old


def _restore(old: tuple) -> None:
    DRIVERS._config_path, DRIVERS._CACHE = old


def test_shell_resolution(tmp: Path) -> None:
    cfg = tmp / "agents.json"
    old = _agents_cfg(cfg, {
        "default": "cli",
        "roles": {
            "http-role": {"driver": "shell-http"},
            "api-role": {"driver": "shell-api"},
            "cli-role": {"driver": "shell-cli"},
            "empty-role": {"driver": "shell-empty"},
        },
        "drivers": {
            "http-agent": {"type": "http",
                           "endpoint": "http://127.0.0.1:1/x"},
            "api-model": {"type": "api",
                          "endpoint": "http://127.0.0.1:1/v1",
                          "model": "m"},
            "shell-http": {"type": "shell", "agent": "http-agent"},
            "shell-api": {"type": "shell", "api": "api-model"},
            "shell-cli": {"type": "shell", "agent": "cli"},
            "shell-empty": {"type": "shell"},
        },
    })
    try:
        default = SHELL.resolve("nothing")
        check("默认壳走 CLI", default.kind == "cli", default.kind)
        check("默认壳名", default.meta.get("shell") == "default", str(default.meta))

        shell_http = SHELL.resolve("http-role")
        check("壳内 HTTP 是 driver", shell_http.kind == "driver",
              shell_http.kind)
        check("壳内是 HTTP agent",
              isinstance(shell_http.driver, HttpDriver),
              str(type(shell_http.driver)))
        check("壳后端标注 agent",
              shell_http.meta.get("backend") == "agent", str(shell_http.meta))
        check("壳名可见", shell_http.meta.get("shell") == "shell-http")

        shell_api = SHELL.resolve("api-role")
        check("只有 API 时是默认 agent",
              isinstance(shell_api.driver, ApiAgent),
              str(type(shell_api.driver)))
        check("壳后端标注 api",
              shell_api.meta.get("backend") == "api-default-agent",
              str(shell_api.meta))

        shell_cli = SHELL.resolve("cli-role")
        check("壳里也可以是 CLI", shell_cli.kind == "cli", shell_cli.kind)
        check("CLI 壳标注 agent-cli",
              shell_cli.meta.get("backend") == "agent-cli", str(shell_cli.meta))

        try:
            SHELL.resolve("empty-role")
            raise AssertionError("空壳应报错")
        except DRIVERS.DriverConfigError:  # noqa: swallow（空壳必须报错：这里就是预期分支）
            pass
        rows = {row["name"]: row for row in DRIVERS.describe()["drivers"]}
        check("描述里有壳", rows.get("shell-api", {}).get("type") == "shell",
              str(rows))
    finally:
        _restore(old)


def test_api_agent_single(tmp: Path) -> None:
    server, port, _ = _serve()
    try:
        _ApiHandler.calls = []
        _ApiHandler.script = ["DONE single"]
        agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/v1",
                                 "model": "m", "tools": "none",
                                 "timeout_s": 5})
        result = agent.run(RunRequest(role="planner", prompt="写计划", cwd=tmp))
        check("单轮 rc=0", result.rc == 0, str(result.error))
        check("单轮输出", result.out == "DONE single", result.out)
        check("单轮用量", (result.input_tokens, result.output_tokens) == (3, 4))
        check("completion id 不当续跑锚", result.session_id == "",
              result.session_id)
        check("默认 agent 标注",
              result.meta.get("backend") == "api-default-agent", str(result.meta))
        sent = _ApiHandler.calls[-1]["body"]
        check("无工具时不注入协议", "工具协议" not in sent["messages"][-1]["content"],
              sent["messages"][-1]["content"][:80])
        check("模型名进请求体", sent.get("model") == "m", str(sent))
    finally:
        server.shutdown()
        server.server_close()


def test_api_agent_tools(tmp: Path) -> None:
    server, port, _ = _serve()
    try:
        _ApiHandler.calls = []
        _ApiHandler.script = [
            '{"tool":"write_file","args":{"path":"out.txt","content":"hello"}}',
            "DONE",
        ]
        agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/v1",
                                 "model": "m", "tools": "files",
                                 "timeout_s": 5})
        result = agent.run(RunRequest(role="executor", prompt="写文件", cwd=tmp))
        check("工具循环成功", result.rc == 0, str(result.error))
        check("工具循环输出", result.out == "DONE", result.out)
        check("文件已写入",
              (tmp / "out.txt").read_text(encoding="utf-8") == "hello")
        check("步数=2", result.meta.get("steps") == 2, str(result.meta))
        check("用量累计", (result.input_tokens, result.output_tokens) == (6, 8))
        check("对话含工具结果", len(result.conversation) == 4,
              str(result.conversation))
        first = _ApiHandler.calls[0]["body"]["messages"][-1]["content"]
        check("开启工具时注入协议", "工具协议" in first, first[:80])
    finally:
        server.shutdown()
        server.server_close()


def test_api_agent_path_guard(tmp: Path) -> None:
    server, port, _ = _serve()
    try:
        work = tmp / "ws"
        work.mkdir()
        _ApiHandler.calls = []
        _ApiHandler.script = [
            '{"tool":"write_file","args":{"path":"../escape.txt","content":"x"}}',
            "DONE",
        ]
        agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/v1",
                                 "model": "m", "tools": "files",
                                 "timeout_s": 5})
        result = agent.run(RunRequest(role="executor", prompt="越界", cwd=work))
        check("越界不落盘", not (tmp / "escape.txt").exists())
        check("越界如实报告",
              any("路径越界" in str(m.get("content"))
                  for m in result.conversation), str(result.conversation))
        check("模型仍可收尾", result.out == "DONE", result.out)
    finally:
        server.shutdown()
        server.server_close()


def test_api_agent_error(tmp: Path) -> None:
    server, port, _ = _serve()
    try:
        agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/fail",
                                 "model": "m", "timeout_s": 5})
        result = agent.run(RunRequest(role="planner", prompt="x", cwd=tmp))
        check("HTTP 错误如实失败", result.rc == 1, str(result.rc))
        check("错误带状态码", "HTTP 500" in result.error, result.error)
    finally:
        server.shutdown()
        server.server_close()


def test_session_uses_api_shell(tmp: Path) -> None:
    from agent_stack.agents import session as S
    from agent_stack.ports.session import SessionStore
    from agent_stack.runtime import shutdown as SHUTDOWN
    from agent_stack.store import transcripts as TR

    server, port, _ = _serve()
    cfg = tmp / "agents.json"
    old = _agents_cfg(cfg, {
        "default": "cli",
        "roles": {"planner": {"driver": "planner-shell"}},
        "drivers": {
            "planner-api": {"type": "api",
                            "endpoint": f"http://127.0.0.1:{port}/v1",
                            "model": "m", "tools": "none",
                            "timeout_s": 5},
            "planner-shell": {"type": "shell", "api": "planner-api"},
        },
    })
    SHUTDOWN.clear()
    S.set_llm(None, None)
    try:
        _ApiHandler.calls = []
        _ApiHandler.script = ["DONE plan"]
        topics = tmp / "shell-topics"
        store = SessionStore(topics)
        result = S.run("planner", "写计划", tmp, timeout=10,
                       session=("shell-t", "planner:p"), store=store)
        check("会话经由壳成功", result.rc == 0, str(result.error))
        check("输出来自默认 agent", result.out == "DONE plan", result.out)
        rows = TR.entries(topics, "shell-t", "planner:p")
        check("转录已落账", len(rows) == 1, str(rows))
        meta = rows[0].get("meta") or {}
        check("转录记录了壳", meta.get("shell") == "planner-shell", str(meta))
        check("转录记录了后端",
              meta.get("backend") == "api-default-agent", str(meta))
    finally:
        server.shutdown()
        server.server_close()
        _restore(old)
        S.set_llm(None, None)
        SHUTDOWN.clear()


def test_backend_status_and_submit_advance(tmp: Path) -> None:
    """首次使用闭环：后端缺失明确报错（不伪造 running）；后端可用时
    submit 输出明确推进路径（run 命令 + daemon）。"""
    import contextlib
    import io
    import os
    from types import SimpleNamespace
    cfg = tmp / "agents-backend.json"
    old = _agents_cfg(cfg, {"default": "cli", "roles": {}, "drivers": {}})
    saved = {k: os.environ.get(k) for k in
             ("HERMES_BIN", "AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
              "AGENT_STACK_LIFE_DIR", "AGENT_STACK_TEST")}
    try:
        os.environ["HERMES_BIN"] = str(tmp / "no-such-agent-bin")
        status = SHELL.backend_status()
        check("CLI 后端缺失被明确判定", status["ok"] is False, str(status))
        check("缺失原因与修法齐备",
              "不存在" in status["why"] and "doctor" in status["hint"],
              str(status))
        # flow submit：topic 受理但后端缺失 → ok=False/rc=1/推进路径齐备，
        # phase 如实 received，不出现 running 假象。
        home = tmp / "home"
        os.environ["AGENT_STACK_HOME"] = str(home)
        os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(home / "life")
        os.environ["AGENT_STACK_TEST"] = "1"
        sys.path.insert(0, str(ROOT / "scripts"))
        import flow as FLOW
        args = SimpleNamespace(goal="完成交付任务", origin="human",
                               force=False, by="test", name="first-use",
                               json=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = FLOW.cmd_submit(args)
        payload = json.loads(buf.getvalue())
        check("后端缺失 submit rc=1 且 ok=False",
              rc == 1 and payload["ok"] is False, str(payload)[:300])
        check("submit 不伪造 running",
              payload["phase"] == "received", str(payload["phase"]))
        check("submit 给出 run/daemon 推进路径",
              "flow.py run --topic first-use" in payload["advance"]["run"]
              and "run --loop" in payload["advance"]["daemon"],
              str(payload["advance"]))
        check("submit 错误说明含修法",
              "后端不可用" in payload["error"] and payload["next"],
              str(payload.get("error")))
        # 后端可用（指向真实可执行文件）→ ok=True/next 是 run 命令。
        os.environ["HERMES_BIN"] = sys.executable
        check("CLI 后端可用判定", SHELL.backend_status()["ok"] is True)
        args2 = SimpleNamespace(goal="另一个交付任务", origin="human",
                                force=False, by="test", name="first-use-2",
                                json=True)
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = FLOW.cmd_submit(args2)
        payload2 = json.loads(buf2.getvalue())
        check("后端可用 submit ok 且 next=run 命令",
              rc2 == 0 and payload2["ok"] is True
              and "flow.py run --topic first-use-2" in payload2["next"],
              str(payload2)[:300])
    finally:
        _restore(old)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_api_agent_run_command_sandboxed(tmp: Path) -> None:
    """run_command 经 sandbox 包裹：宿主 secret 不可见，降级必标注。"""
    import os
    from unittest.mock import patch

    from agent_stack.ports import obslog
    from agent_stack.runtime import sandbox as SB

    ws = tmp / "api-ws"
    ws.mkdir(exist_ok=True)
    secret = tmp / "api-secret.txt"
    secret.write_text("HOSTSECRET\n", encoding="utf-8")
    server, port, _ = _serve()
    try:
        _ApiHandler.calls = []
        _ApiHandler.script = [
            '{"tool":"run_command","args":{"command":'
            '"cat ../api-secret.txt 2>/dev/null; echo marker; '
            'touch made.txt"}}',
            "DONE",
        ]
        agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/v1",
                                 "model": "m", "tools": "full",
                                 "timeout_s": 5})
        result = agent.run(RunRequest(role="executor", prompt="跑命令",
                                      cwd=ws))
        check("沙箱命令循环成功", result.rc == 0, str(result.error))
        tool_text = "\n".join(str(m.get("content"))
                              for m in result.conversation)
        refused = ("命令未执行" in tool_text
                   or "Windows 安全策略拒绝" in tool_text
                   or "被硬黑名单拒绝" in tool_text)
        if refused:
            # 原生沙箱不可用或 Windows 安全策略拒绝时 fail-closed：命令不跑、
            # workspace 无产物、secret 更不可见——拒绝本身就是正确结果。
            check("网络未隔离或安全策略拒绝时无产物",
                  not (ws / "made.txt").exists(), tool_text[:200])
            if not SB.available():
                check("无原生沙箱时明确拒绝执行",
                      "沙箱降级" in tool_text or "命令未执行" in tool_text,
                      tool_text[:200])
        else:
            check("命令真跑了", "marker" in tool_text, tool_text[:200])
            check("workspace 内可写", (ws / "made.txt").exists())
            if SB.available():
                check("宿主 secret 路径不可见",
                      "HOSTSECRET" not in tool_text, tool_text[:200])
            else:
                check("无原生沙箱时明确标注降级",
                      "沙箱降级" in tool_text, tool_text[:200])

        # 负向：原生沙箱后端不可用（平台无关模拟）→ 拒绝执行 + 降级事件
        before = obslog.counters().get(
            "agent_stack_sandbox_api_agent_degraded_total", 0)
        with patch.object(SB, "wrap",
                          side_effect=SB.SandboxUnavailable("测试模拟无原生沙箱")):
            out = agent._tool(RunRequest(role="executor", prompt="x",
                                         cwd=ws),
                              "run_command", {"command": "echo hi"})
        check("无原生沙箱默认拒绝执行", "命令未执行" in out, out)
        after = obslog.counters().get(
            "agent_stack_sandbox_api_agent_degraded_total", 0)
        check("降级事件计数 +1", after == before + 1, f"{before}->{after}")

        # 负向：workspace 为盘根/根目录 → 沙箱拒绝，命令不执行（三平台同口径）。
        # POSIX 上 wrap 抛 SandboxUnavailable，api_agent 转成 ERROR 字符串；
        # Windows 盘根在 build_spec 阶段抛 WindowsSandboxError，而 api_agent
        # 当前只捕获 SandboxUnavailable（src 待统一成 ERROR 工具结果）。
        # 两种形态都必须证明“命令未执行、拒绝被上报”，不允许静默成功。
        try:
            out = agent._tool(RunRequest(role="executor", prompt="x",
                                         cwd=Path("/")),
                              "run_command", {"command": "echo hi"})
            refused = isinstance(out, str) and out.startswith("ERROR")
        except Exception as exc:  # noqa: BLE001  # Windows 抛沙箱拒绝异常
            out = f"{type(exc).__name__}: {exc}"
            refused = ("Sandbox" in type(exc).__name__
                       or "盘根" in str(exc) or "根目录" in str(exc))
        check("沙箱拒绝时不执行", refused, str(out))
    finally:
        server.shutdown()
        server.server_close()


def test_api_agent_empty_content_retry(tmp: Path) -> None:
    """推理模型偶发只回 reasoning（content=null）：同一步重试，不整轮判死。"""
    server, port, _ = _serve()
    try:
        _ApiHandler.calls = []
        _ApiHandler.script = [None, "DONE after retry"]
        agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/v1",
                                 "model": "m", "tools": "none",
                                 "timeout_s": 10})
        result = agent.run(RunRequest(role="planner", prompt="空回复重试",
                                      cwd=tmp))
        check("空回复重试后成功", result.rc == 0, str(result.error))
        check("空回复重试输出", result.out == "DONE after retry", result.out)
        check("同一步重试（共 2 次请求）", len(_ApiHandler.calls) == 2,
              str(len(_ApiHandler.calls)))
    finally:
        server.shutdown()
        server.server_close()


def test_windows_command_guard() -> None:
    """Windows 无 bwrap 时的命令护栏：只放行工作区内只读检查/测试类命令。"""
    from agent_stack.agents.drivers.api_agent import _win_command_allowed
    for cmd in ("git status", "dir", "type README.md"):
        check(f"Windows 白名单放行 {cmd}", _win_command_allowed(cmd) == "",
              _win_command_allowed(cmd))
    # 解释器命令默认拒绝：模型先 write_file 再 python 执行 = 任意代码，
    # 前缀白名单挡不住；确需裸跑走 AGENT_STACK_ALLOW_UNSANDBOXED_SHELL。
    for cmd in ("python --version", "python -m unittest discover -s tests",
                "del /s /q x", "pip install pytest",
                'python -c "import os; os.system(\'x\')"',
                "powershell -c dir", "type ../secret.txt", "cmd /c dir"):
        check(f"Windows 护栏拒绝 {cmd}", bool(_win_command_allowed(cmd)), cmd)


def test_exec_nproc_limit() -> None:
    """exec 子进程 NPROC 上限：默认不能低于现代桌面已有线程数（否则 fork 即 EAGAIN）。"""
    import os
    if os.name == "nt":
        print("  – NPROC rlimit 是 POSIX 能力：Windows 无 resource.RLIMIT_NPROC"
              "（Job Object 并发上限在 sandbox_windows 的单测覆盖）")
        return
    import resource
    from unittest.mock import patch
    from agent_stack.ports import exec as PEXEC
    with patch.dict(os.environ, {"AGENT_STACK_EXEC_NPROC": ""}):
        limits = dict(PEXEC._desired_limits())
        nproc = limits.get(resource.RLIMIT_NPROC, 0)
        check("默认 NPROC 上限足够高（≥2048）", nproc >= 2048, str(nproc))
    with patch.dict(os.environ, {"AGENT_STACK_EXEC_NPROC": "1234"}):
        limits = dict(PEXEC._desired_limits())
        check("NPROC 可由 env 覆盖",
              limits.get(resource.RLIMIT_NPROC) == 1234)
    with patch.dict(os.environ, {"AGENT_STACK_EXEC_NPROC": "bad"}):
        limits = dict(PEXEC._desired_limits())
        check("坏 env 回落默认",
              limits.get(resource.RLIMIT_NPROC, 0) >= 2048)


def test_minimax_cli_envelope_and_control_plane(tmp: Path) -> None:
    """MiniMax Code CLI（mcode）接入壳：manifest 模板、JSON 信封拆包、
    会话 id/用量/模型回填，以及控制面 planner/checker 经壳调用。"""
    import os
    from agent_stack.agents import manifests as M
    from agent_stack.agents import session as S
    from agent_stack.agents import shell_backend as SB
    from agent_stack.core import execution as EX
    from agent_stack.ports.session import SessionStore
    from agent_stack.runtime import shutdown as SHUTDOWN

    mm = M.BUILTIN.get("minimax") or {}
    check("内置 minimax 清单带 family 与 json_output",
          mm.get("family") == "minimax" and isinstance(mm.get("json_output"), dict),
          str(mm))
    tmpl = mm.get("argv_template") or []
    argv = EX.render_template(tmpl, prompt="hi")
    check("模板默认不带 --session 且以提示词收尾",
          "--session" not in argv and argv[-1] == "hi", str(argv))
    argv2 = EX.render_template(tmpl, prompt="hi", resume="mvs_x")
    check("续会话渲染 --session",
          "--session" in argv2 and argv2[argv2.index("--session") + 1] == "mvs_x"
          and argv2[-1] == "hi", str(argv2))

    spec = mm.get("json_output") or {}
    env = json.dumps({
        "output": "DONE 产物", "sessionId": "mvs_1",
        "usage": {"inputTokens": 11, "outputTokens": 7},
        "model": {"providerId": "minimax", "modelId": "MiniMax-M3.1-Flash"},
    })
    text, meta = EX.unwrap_cli_output(env, spec)
    check("信封拆出正文", text == "DONE 产物", text)
    check("信封拆出会话/用量/模型",
          meta == {"session_id": "mvs_1", "input_tokens": 11, "output_tokens": 7,
                   "model": "minimax/MiniMax-M3.1-Flash"}, str(meta))
    chatter = "warning: something\nnot json"
    text2, meta2 = EX.unwrap_cli_output(chatter, spec)
    check("非 JSON 输出原样透传", text2 == chatter and meta2 == {},
          f"{text2!r} {meta2}")
    empty = json.dumps({"output": "", "sessionId": "mvs_2"})
    text3, meta3 = EX.unwrap_cli_output(empty, spec)
    check("空正文不冒充成功（保留原文报错）",
          text3 == empty and meta3 == {}, f"{text3!r} {meta3}")

    # 假 mcode：按 argv 把结果包成 ExecResult JSON 信封（不碰真额度）
    log = tmp / "fake_mcode_argv.jsonl"
    script = (
        "import json, sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "prompt = ' '.join(sys.argv)\n"
        "if 'GATE_JSON' in prompt:\n"
        "    out = json.dumps({'verdict': 'accept', 'confidence': 0.9,"
        " 'evidence_coverage': 0.9, 'reasons': ['ok']})\n"
        "elif 'PLAN_JSON' in prompt:\n"
        "    out = json.dumps({'schema': 'micro_plan_v2', 'tasks': []})\n"
        "else:\n"
        "    out = 'DONE 壳里干完了'\n"
        "print(json.dumps({'output': out, 'sessionId': 'mvs_fake',"
        " 'usage': {'inputTokens': 5, 'outputTokens': 3},"
        " 'model': {'providerId': 'minimax', 'modelId': 'MiniMax-M3.1-Flash'}},"
        " ensure_ascii=False))\n")
    if os.name == "nt":
        # Windows 不能直接 CreateProcess 无扩展名脚本；.cmd 的 %* 又会拆掉
        # 含换行的 prompt（planner 判定提示带多行），这里用定制 argv_template
        # 直接经 sys.executable 启动假 CLI，仍走 manifest/routing/信封全链。
        fake_py = tmp / "fake_mcode.py"
        fake_py.write_text(script, encoding="utf-8")
        _drv = {"type": "cli", "family": "minimax", "resume": True,
                "command": sys.executable,
                "argv_template": [
                    sys.executable, str(fake_py), "exec",
                    "--output-format", "json",
                    {"when": "resume",
                     "argv": ["--session", "{resume}"]},
                    "--", "{prompt}"]}
    else:
        fake = tmp / "fake_mcode"
        fake.write_text("#!/usr/bin/env python3\n" + script, encoding="utf-8")
        fake.chmod(0o755)
        _drv = {"type": "cli", "command": str(fake),
                "family": "minimax", "resume": True}
    cfg = tmp / "agents-minimax.json"
    old = _agents_cfg(cfg, {
        "schema_version": 1, "default": "minimax", "roles": {},
        "drivers": {"minimax": _drv},
    })
    SHUTDOWN.clear()
    S.set_llm(None, None)
    saved_env = {k: os.environ.get(k) for k in
                 ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS")}
    os.environ["AGENT_STACK_HOME"] = str(tmp / "mm-home")
    os.environ["AGENT_STACK_TOPICS"] = str(tmp / "mm-home" / "topics")
    try:
        check("壳把默认角色解析为本机 CLI",
              SB.local_cli("planner")[0] is True and SB.model_id("planner") == "minimax/cli",
              SB.model_id("planner"))
        store = SessionStore(tmp / "mm-topics")
        r1 = S.run("executor", "干活", tmp, timeout=15,
                   session=("t-mm", "executor:x"), store=store)
        check("mcode 壳会话成功", r1.rc == 0, str(r1.error))
        check("正文已拆包", r1.out == "DONE 壳里干完了", r1.out)
        check("会话 id 来自信封", r1.session_id == "mvs_fake", r1.session_id)
        check("模型来自信封", r1.model == "minimax/MiniMax-M3.1-Flash", r1.model)
        check("用量来自信封", (r1.input_tokens, r1.output_tokens) == (5, 3),
              f"{r1.input_tokens}/{r1.output_tokens}")
        calls = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
        check("首次会话不带 --session", "--session" not in calls[0], str(calls[0]))
        S.run("executor", "继续", tmp, timeout=15,
              session=("t-mm", "executor:x"), store=store)
        calls = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
        check("第二轮用信封会话 id 续会话",
              "--session" in calls[-1] and calls[-1][calls[-1].index("--session") + 1] == "mvs_fake",
              str(calls[-1]))

        plan = SB.llm_complete("PLAN_JSON 请给计划", agent="planner", timeout=15)
        check("壳 planner 返回 JSON", plan.get("schema") == "micro_plan_v2", str(plan))
        verdict = SB.gate_judge("GATE_JSON 请判定", gate="execute",
                                producer_model="minimax/cli", timeout=15)
        check("壳 checker 判定 accept 且不是 infra",
              verdict.get("verdict") == "accept" and not verdict.get("infra"),
              str({k: verdict.get(k) for k in ("verdict", "infra", "reasons")}))
        check("壳 checker 记账模型身份与路由",
              verdict.get("auditor_model") == "minimax/MiniMax-M3.1-Flash"
              and verdict.get("auditor_route") == "shell-cli",
              str({k: verdict.get(k) for k in ("auditor_model", "auditor_route")}))
        check("同家族不伪装跨家族", verdict.get("cross_family") is False,
              str(verdict.get("cross_family")))
        from unittest.mock import patch as _patch
        check("CLI 超时下限兜底模型网关口径", SB._cli_timeout(150) >= 420,
              str(SB._cli_timeout(150)))
        with _patch.dict(os.environ, {"AGENT_STACK_SHELL_CLI_TIMEOUT": "30"}):
            check("CLI 超时下限可由 env 覆盖", SB._cli_timeout(150) == 150,
                  str(SB._cli_timeout(150)))
    finally:
        _restore(old)
        for k, val in saved_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        S.set_llm(None, None)
        SHUTDOWN.clear()


def test_multi_cli_manifest_envelopes_and_routing(tmp: Path) -> None:
    """CodeBuddy / Copilot / 豆包 CLI 清单：JSON 数组、JSONL 事件流、带
    日志行的单对象都能拆出正文/会话 id/用量/模型，并走壳会话续跑。"""
    import os
    from agent_stack.agents import manifests as M
    from agent_stack.agents import session as S
    from agent_stack.core import execution as EX
    from agent_stack.ports.session import SessionStore
    from agent_stack.runtime import shutdown as SHUTDOWN

    for name in ("codebuddy", "copilot", "doubao"):
        m = M.BUILTIN.get(name) or {}
        check(f"内置 {name} 清单带 family/resume/json_output",
              bool(m.get("family")) and m.get("resume") is True
              and isinstance(m.get("json_output"), dict), str(m))

    cb = M.BUILTIN["codebuddy"]
    argv = EX.render_template(cb["argv_template"], prompt="干活")
    check("codebuddy 模板含 -p/--output-format/-y",
          argv[:2] == ["codebuddy", "-p"] and "json" in argv and "-y" in argv
          and "--resume" not in argv, str(argv))
    argv_r = EX.render_template(cb["argv_template"], prompt="继续",
                                resume="cb_sess_1")
    check("codebuddy 续会话渲染 --resume",
          "--resume" in argv_r
          and argv_r[argv_r.index("--resume") + 1] == "cb_sess_1", str(argv_r))

    cp = M.BUILTIN["copilot"]
    argv = EX.render_template(cp["argv_template"], prompt="干活")
    check("copilot 模板含 --allow-all 且默认不续会话",
          "--allow-all" in argv and "--resume" not in argv, str(argv))
    argv_r = EX.render_template(cp["argv_template"], prompt="继续",
                                resume="cp_sess_1")
    check("copilot 续会话渲染 --resume",
          "--resume" in argv_r
          and argv_r[argv_r.index("--resume") + 1] == "cp_sess_1", str(argv_r))

    db = M.BUILTIN["doubao"]
    argv = EX.render_template(db["argv_template"], prompt="干活")
    check("doubao 模板 -p 后紧跟提示词",
          argv[argv.index("-p") + 1] == "干活"
          and "always_allow" in argv, str(argv))
    argv_r = EX.render_template(db["argv_template"], prompt="继续",
                                resume="db_sess_1")
    check("doubao 续会话把 --resume 放在 -p 之前",
          "--resume" in argv_r
          and argv_r[argv_r.index("--resume") + 1] == "db_sess_1"
          and argv_r.index("--resume") < argv_r.index("-p"), str(argv_r))

    # CodeBuddy：JSON 数组，result 在末尾，模型名在 assistant 消息里
    cb_out = json.dumps([
        {"type": "message", "role": "user", "content": []},
        {"type": "message", "role": "assistant",
         "providerData": {"model": "hy4.1-flash-free"},
         "content": [{"type": "output_text", "text": "DONE cb"}]},
        {"type": "result", "subtype": "success", "is_error": False,
         "result": "DONE cb", "session_id": "cb_sess_1",
         "usage": {"input_tokens": 21, "output_tokens": 4}},
    ], ensure_ascii=False)
    text, meta = EX.unwrap_cli_output(cb_out, cb["json_output"])
    check("codebuddy 数组拆出末尾 result 正文", text == "DONE cb", text)
    check("codebuddy 拆出会话/用量/跨对象模型",
          meta == {"session_id": "cb_sess_1", "input_tokens": 21,
                   "output_tokens": 4, "model": "hy4.1-flash-free"},
          str(meta))

    # 豆包：单对象 + stderr 日志混入 stdout（non-Linux 执行器合并输出）
    db_out = ("[cli-chat] {\"level\":\"info\",\"eventName\":\"cli_task_started\"}\n"
              + json.dumps({"type": "result", "subtype": "success",
                            "is_error": False, "session_id": "db_sess_1",
                            "result": {"type": "text", "content": "DONE db"}},
                           ensure_ascii=False)
              + "\n[cli-chat] {\"level\":\"info\",\"eventName\":\"done\"}")
    text, meta = EX.unwrap_cli_output(db_out, db["json_output"])
    check("doubao 日志混行仍拆出 result.content",
          text == "DONE db" and meta == {"session_id": "db_sess_1"},
          f"{text!r} {meta}")

    # Copilot：JSONL 事件流；正文与模型在 assistant.message，sessionId 在 result
    cp_out = "\n".join(json.dumps(x, ensure_ascii=False) for x in [
        {"type": "session.start", "data": {"sessionId": "cp_sess_1"}},
        {"type": "assistant.message_delta", "data": {"deltaContent": "DO"}},
        {"type": "assistant.message",
         "data": {"content": "DONE cp", "model": "mai-code-2-flash"}},
        {"type": "assistant.reasoning", "data": {"content": ""}},
        # 推理事件可能带非空思考文本，同样有 data.content；不能当正文。
        {"type": "assistant.reasoning",
         "data": {"content": "Let me evaluate coverage issues..."}},
        {"type": "result", "sessionId": "cp_sess_1", "exitCode": 0},
    ])
    text, meta = EX.unwrap_cli_output(cp_out, cp["json_output"])
    check("copilot JSONL 拆出 assistant.message 正文（忽略非空 reasoning）",
          text == "DONE cp", text)
    check("copilot JSONL 跨事件拆出 sessionId 与模型",
          meta == {"session_id": "cp_sess_1", "model": "mai-code-2-flash"},
          str(meta))
    empty = json.dumps({"type": "result", "result": "",
                        "session_id": "cb_empty"})
    text, meta = EX.unwrap_cli_output(empty, cb["json_output"])
    check("空正文不冒充成功（保留原文）",
          text == empty and meta == {}, f"{text!r} {meta}")
    # 审查 B2：结果对象带占位空串（providerData.model=""）时不能截断回退，
    # 仍要拿到前面 assistant 事件里的真实模型名。
    cb_blank = json.dumps([
        {"type": "message", "role": "assistant",
         "providerData": {"model": "hy4.1-flash-free"},
         "content": [{"type": "output_text", "text": "DONE cb2"}]},
        {"type": "result", "subtype": "success", "is_error": False,
         "result": "DONE cb2", "session_id": "cb_sess_2",
         "providerData": {"model": "  "},
         "usage": {"input_tokens": 5, "output_tokens": 2}},
    ], ensure_ascii=False)
    text, meta = EX.unwrap_cli_output(cb_blank, cb["json_output"])
    check("结果对象 model 为空白串时不截断元数据回退",
          text == "DONE cb2" and meta.get("model") == "hy4.1-flash-free"
          and meta.get("session_id") == "cb_sess_2", str(meta))

    # 假 codebuddy：数组信封 + 记录 argv，验证会话层拆包与 --resume 续跑
    log = tmp / "fake_codebuddy_argv.jsonl"
    _cb_script = (
        "import json, sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write("
        "json.dumps(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps([\n"
        "  {'type': 'message', 'role': 'assistant',"
        " 'providerData': {'model': 'hy4.1-flash-free'}, 'content': []},\n"
        "  {'type': 'result', 'subtype': 'success', 'is_error': False,"
        " 'result': 'DONE 壳里干完了', 'session_id': 'cb_fake',"
        " 'usage': {'input_tokens': 9, 'output_tokens': 2}}],"
        " ensure_ascii=False))\n")
    if os.name == "nt":
        fake_py = tmp / "fake_codebuddy.py"
        fake_py.write_text(_cb_script, encoding="utf-8")
        _cb_drv = {"type": "cli", "family": "codebuddy", "resume": True,
                   "command": sys.executable,
                   "argv_template": [
                       sys.executable, str(fake_py), "-p", "{prompt}",
                       "--output-format", "json", "-y",
                       {"when": "resume",
                        "argv": ["--resume", "{resume}"]}]}
    else:
        fake = tmp / "fake_codebuddy"
        fake.write_text("#!/usr/bin/env python3\n" + _cb_script,
                        encoding="utf-8")
        fake.chmod(0o755)
        _cb_drv = {"type": "cli", "command": str(fake),
                   "family": "codebuddy", "resume": True}
    cfg = tmp / "agents-codebuddy.json"
    old = _agents_cfg(cfg, {
        "schema_version": 1, "default": "codebuddy", "roles": {},
        "drivers": {"codebuddy": _cb_drv},
    })
    SHUTDOWN.clear()
    S.set_llm(None, None)
    saved_env = {k: os.environ.get(k) for k in
                 ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS")}
    os.environ["AGENT_STACK_HOME"] = str(tmp / "cb-home")
    os.environ["AGENT_STACK_TOPICS"] = str(tmp / "cb-home" / "topics")
    try:
        store = SessionStore(tmp / "cb-topics")
        r1 = S.run("executor", "干活", tmp, timeout=15,
                   session=("t-cb", "executor:x"), store=store)
        check("codebuddy 壳会话成功", r1.rc == 0, str(r1.error))
        check("codebuddy 正文/会话/用量/模型回填",
              r1.out == "DONE 壳里干完了" and r1.session_id == "cb_fake"
              and (r1.input_tokens, r1.output_tokens) == (9, 2)
              and r1.model == "hy4.1-flash-free",
              f"{r1.out!r} {r1.session_id} {r1.input_tokens}/{r1.output_tokens} {r1.model}")
        S.run("executor", "继续", tmp, timeout=15,
              session=("t-cb", "executor:x"), store=store)
        calls = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()
                 if l.strip()]
        check("首轮不带 --resume", "--resume" not in calls[0], str(calls[0]))
        check("第二轮用信封 session_id 续会话",
              "--resume" in calls[-1]
              and calls[-1][calls[-1].index("--resume") + 1] == "cb_fake",
              str(calls[-1]))
    finally:
        _restore(old)
        for k, val in saved_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        S.set_llm(None, None)
        SHUTDOWN.clear()


def test_shell_backend_falls_back_when_not_local_cli(tmp: Path) -> None:
    """未配置本机 CLI manifest 时，控制面两类调用原样转回网关函数。"""
    from agent_stack.agents import shell_backend as SB
    from agent_stack.gateways import model as LLM
    from agent_stack.ops import checker as GATE

    cfg = tmp / "agents-plain.json"
    old = _agents_cfg(cfg, {"schema_version": 1, "default": "cli",
                            "roles": {}, "drivers": {}})
    calls: list[tuple] = []
    old_judge, old_llm = GATE.judge, LLM.complete_json
    GATE.judge = lambda material, **kw: calls.append(("judge", material, kw)) or {
        "verdict": "accept", "delegated": True}
    LLM.complete_json = lambda prompt, **kw: calls.append(("llm", prompt, kw)) or {
        "ok": True, "delegated": True}
    try:
        check("默认 cli 不算本机 CLI manifest", SB.local_cli("planner")[0] is False)
        out = SB.gate_judge("材料", gate="plan", producer_model="x")
        check("闸门回退原 judge",
              out.get("delegated") is True and calls[-1][0] == "judge", str(calls))
        res = SB.llm_complete("问题", agent="planner", kind="plan", timeout=30)
        check("规划回退模型网关",
              res.get("delegated") is True and calls[-1][0] == "llm", str(calls))
    finally:
        GATE.judge, LLM.complete_json = old_judge, old_llm
        _restore(old)


def test_shell_backend_json_retry_attempts(tmp: Path) -> None:
    """壳 CLI 输出散文非 JSON 时最多重问 _JSON_MAX_ATTEMPTS 次（第 3 次给最短
    JSON-only 纠偏），中途拿到 JSON 立刻返回；三次都散文才返回 None。"""
    from types import SimpleNamespace
    from agent_stack.agents import shell_backend as SB
    from agent_stack.agents import session as SESSION

    old_run, old_local = SESSION.run, SB.local_cli
    seen: list[str] = []

    def fake_local(role):
        return True, {"argv_template": ["x", "{prompt}"], "family": "fake"}
    SB.local_cli = fake_local
    try:
        outs = ["我在思考这个材料……没有 JSON",
                "还是只写思考，仍然没有 JSON",
                '{"verdict":"accept","reasons":["ok"]}']

        def run_text(role, text, td, **kw):
            seen.append(text)
            return SimpleNamespace(rc=0, out=outs[len(seen) - 1], error="",
                                   model="fake/cli", session_id="s")
        SESSION.run = run_text
        data, why, meta = SB._run_json("checker", "PROMPT", timeout=10)
        check("第 3 次拿到 JSON 成功",
              data == {"verdict": "accept", "reasons": ["ok"]}, str((data, why)))
        check("共尝试 3 次", len(seen) == 3, str(len(seen)))
        check("第 2 次带通用重问、第 3 次带最短纠偏",
              seen[1].endswith(SB._JSON_RETRY)
              and seen[2].endswith(SB._JSON_RETRY_FINAL), str(seen))
        check("成功返回 meta", meta.get("model") == "fake/cli", str(meta))

        seen.clear()
        SESSION.run = lambda role, text, td, **kw: (
            seen.append(text) or SimpleNamespace(
                rc=0, out="太多思考，没有花括号", error="", model="", session_id=""))
        data2, why2, meta2 = SB._run_json("checker", "PROMPT", timeout=10)
        check("三次全散文 → None 且 why 说明",
              data2 is None and "没输出可解析的 JSON" in why2, str((data2, why2)))
        check("全散文也尝试 3 次", len(seen) == 3, str(len(seen)))
        check("失败 meta 为空", meta2 == {})
    finally:
        SESSION.run, SB.local_cli = old_run, old_local


def test_shell_backend_prose_fallback(tmp: Path) -> None:
    """CLI 三次重问仍散文非 JSON 时的最后兜底：改走网关并如实留痕（不假绿）。"""
    from types import SimpleNamespace
    from agent_stack.agents import shell_backend as SB
    from agent_stack.agents import session as SESSION
    from agent_stack.gateways import model as LLM
    from agent_stack.ops import checker as GATE

    old_run, old_local = SESSION.run, SB.local_cli
    old_judge, old_llm = GATE.judge, LLM.complete_json
    calls: list[tuple] = []
    SB.local_cli = lambda role: (True, {"argv_template": ["x", "{prompt}"],
                                         "family": "fake"})
    try:
        SESSION.run = lambda role, text, td, **kw: SimpleNamespace(
            rc=0, out="全是散文，没有花括号", error="", model="fake/cli",
            session_id="")
        LLM.complete_json = lambda prompt, **kw: calls.append(
            ("llm", prompt, kw)) or {"verdict": "accept", "reasons": ["gw ok"]}
        res = SB.llm_complete("PLAN_JSON 请给计划", agent="planner",
                              kind="plan", timeout=10)
        check("llm_complete 三次散文 → 兜底走网关并带 shell_cli_fallback 留痕",
              res.get("verdict") == "accept" and calls and calls[-1][0] == "llm"
              and isinstance(res.get("shell_cli_fallback"), dict)
              and "没输出可解析的 JSON" in res["shell_cli_fallback"]["error"],
              str(res))

        GATE.judge = lambda material, **kw: calls.append(
            ("judge", material, kw)) or {"verdict": "accept",
                                         "reasons": ["gw judge"]}
        out = SB.gate_judge("材料", gate="execute", producer_model="m")
        check("gate_judge 三次散文 → 兜底 GATE.judge 且标 shell-cli-fallback-gateway",
              out.get("verdict") == "accept" and calls[-1][0] == "judge"
              and out.get("auditor_route") == "shell-cli-fallback-gateway"
              and "没输出可解析的 JSON" in str(out.get("shell_cli_error")),
              str(out))
        GATE.judge = lambda material, **kw: {"verdict": "error", "infra": True,
                                              "reasons": ["gw down"]}
        out2 = SB.gate_judge("材料", gate="execute", producer_model="m")
        check("兜底网关也失败时保持 error（不拼成 accept）",
              out2.get("verdict") == "error" and out2.get("infra") is True,
              str(out2))
    finally:
        SESSION.run, SB.local_cli = old_run, old_local
        GATE.judge, LLM.complete_json = old_judge, old_llm


def test_gate_judge_cli_independent_guard(tmp: Path) -> None:
    """CLI checker 路径不能吞掉 require_independent：冲突时 fail-closed 判 infra。"""
    from agent_stack.agents import shell_backend as SB

    old_local, old_run = SB.local_cli, SB._run_json
    SB.local_cli = lambda role: (True, {"argv_template": ["x", "{prompt}"],
                                         "family": "doubao"})
    try:
        out = SB.gate_judge("材料", gate="final", producer_model="doubao/cli",
                            require_independent=True)
        check("同家族 CLI checker + require_independent → 拒绝并判 infra",
              out.get("verdict") == "error" and out.get("infra") is True
              and out.get("auditor_route") == "shell-cli-refused", str(out))
        out2 = SB.gate_judge("材料", gate="final", producer_model="other/cli",
                             require_independent=True,
                             exclude_family_extra="doubao")
        check("CLI checker 在被排除家族内 → 同样拒绝",
              out2.get("infra") is True, str(out2))
        out3 = SB.gate_judge("材料", gate="final", producer_model="other/cli",
                             require_independent=True, avoid_family=True)
        check("avoid_family=True 要求避开同家族 → CLI 拒绝",
              out3.get("infra") is True, str(out3))
        # 单家族降级路径（require_independent=False）不拦，照常走 CLI
        SB._run_json = lambda role, prompt, **kw: (
            {"verdict": "accept", "reasons": ["ok"],
             "confidence": 0.9, "evidence_coverage": 0.9},
            "", {"model": "doubao/cli"})
        ok = SB.gate_judge("材料", gate="final", producer_model="doubao/cli",
                           require_independent=False)
        check("未要求独立时 CLI checker 照常判定",
              ok.get("verdict") in ("pass", "accept")
              and ok.get("auditor_route") == "shell-cli", str(ok))
    finally:
        SB.local_cli, SB._run_json = old_local, old_run


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            test_shell_resolution(tmp)
            test_backend_status_and_submit_advance(tmp)
            test_api_agent_single(tmp)
            test_api_agent_tools(tmp)
            test_api_agent_path_guard(tmp)
            test_api_agent_error(tmp)
            test_api_agent_empty_content_retry(tmp)
            test_windows_command_guard()
            test_api_agent_run_command_sandboxed(tmp)
            test_session_uses_api_shell(tmp)
            test_minimax_cli_envelope_and_control_plane(tmp)
            test_multi_cli_manifest_envelopes_and_routing(tmp)
            test_shell_backend_falls_back_when_not_local_cli(tmp)
            test_shell_backend_json_retry_attempts(tmp)
            test_shell_backend_prose_fallback(tmp)
            test_gate_judge_cli_independent_guard(tmp)
            test_exec_nproc_limit()
        print("全部通过")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
