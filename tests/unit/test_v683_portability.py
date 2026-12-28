#!/usr/bin/env python3
"""可移植与生态接入：per-Unit CLI 混用真接线 + 注册表进控制面。

钉住此前是假象的几件事：
  · claude 与 codex 两个 type:cli 驱动产生不同 argv（不再塌陷成
    同一个全局 Hermes 引擎）；
  · 本机已发现的 CLI agent 零配置可被 Unit 指定；
  · 指定者不可用 + fallbacks → 显式降级（degraded/tried 进 meta），
    无 fallback → fail-closed 点名；
  · 配置驱动可用性如实判定（endpoint 没配 ≠ available）；
  · manifest 模板缺 {prompt} 拒绝，不猜。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents import manifests as MANIFESTS  # noqa: E402
from agent_stack.agents import registry as REGISTRY  # noqa: E402
from agent_stack.agents import session as SESSION  # noqa: E402
from agent_stack.agents import shell as SHELL  # noqa: E402


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _fake_cli(bindir: Path, name: str) -> None:
    """在 bindir 放一个当前平台可发现的假 CLI（Windows 写 .cmd，否则 sh 脚本）。"""
    if os.name == "nt":
        (bindir / f"{name}.cmd").write_text(
            "@echo off\r\necho hi\r\n", encoding="utf-8")
        return
    p = bindir / name
    p.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    p.chmod(0o755)


def _cfg(tmp: Path, cfg: dict) -> tuple:
    path = tmp / "agents.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    old = DRIVERS._config_path, DRIVERS._CACHE
    DRIVERS._config_path = lambda: path
    DRIVERS._CACHE = None
    return old


def _restore(old: tuple) -> None:
    DRIVERS._config_path, DRIVERS._CACHE = old


def test_manifests() -> None:
    m = MANIFESTS.manifest_for("claude")
    check("内置 manifest", m and m["template_source"] == "builtin-unverified")
    m2 = MANIFESTS.manifest_for(
        "claude", {"argv_template": ["myclaude", "{prompt}"]})
    check("驱动条目覆盖模板", m2["argv_template"][0] == "myclaude"
          and m2["template_source"] == "configured")
    check("未知 agent 无 manifest", MANIFESTS.manifest_for("nope-x") is None)
    try:
        MANIFESTS.manifest_for("claude", {"argv_template": ["claude", "-p"]})
        check("缺 prompt 占位拒绝", False)
    except MANIFESTS.ManifestError:
        pass
    # 用户 manifest 文件：丢一份 JSON 即新增 agent，零核心改动
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "config" / "agents.d").mkdir(parents=True)
        (root / "config" / "agents.d" / "myagent.json").write_text(
            json.dumps({"commands": ["myagent"],
                        "argv_template": ["myagent", "run", "{prompt}"],
                        "capabilities": ["code"]}), encoding="utf-8")
        m3 = MANIFESTS.manifest_for("myagent", root=root)
        check("用户 manifest 文件", m3["template_source"] == "user-manifest"
              and "myagent" in MANIFESTS.known_names(root))


def test_two_cli_agents_different_argv(tmp: Path) -> None:
    bindir = tmp / "bin"
    bindir.mkdir()
    for name in ("claude", "codex"):
        _fake_cli(bindir, name)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bindir}{os.pathsep}{old_path}"
    old = _cfg(tmp, {"default": "cli", "drivers": {
        "claude": {"type": "cli", "command": "claude"},
        "codex": {"type": "cli", "command": "codex"}}})
    try:
        d1 = SHELL.resolve("executor", agent="claude")
        d2 = SHELL.resolve("executor", agent="codex")
        check("两 CLI 决定不同 manifest",
              d1.meta["manifest"]["argv_template"]
              != d2.meta["manifest"]["argv_template"],
              f"{d1.meta} vs {d2.meta}")
        # 会话层真渲染：注入 runner 捕获 argv，不占模型租约
        seen: list[list[str]] = []

        def fake_runner(cmd, cwd, env, timeout=0, since=None,
                        session_id=""):
            seen.append(list(cmd))
            return 0, "done"

        SESSION.set_runner(fake_runner)
        try:
            r1 = SESSION.run("executor", "任务甲", tmp, agent="claude")
            r2 = SESSION.run("executor", "任务乙", tmp, agent="codex")
        finally:
            SESSION.set_runner(None)
        check("claude argv 形状", seen[0][:2] == ["claude", "-p"]
              and "任务甲" in seen[0][-1], str(seen))
        check("codex argv 形状", seen[1][:2] == ["codex", "exec"]
              and "任务乙" in seen[1][-1], str(seen))
        check("两轮都成功", r1.rc == 0 and r2.rc == 0)
    finally:
        _restore(old)
        os.environ["PATH"] = old_path


def test_zero_config_discovered(tmp: Path) -> None:
    # PATH 上有假 claude、agents.json 没声明：Unit 指定 claude 应可用
    bindir = tmp / "bin"
    bindir.mkdir()
    _fake_cli(bindir, "claude")
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bindir}{os.pathsep}{old_path}"
    old = _cfg(tmp, {"default": "cli", "drivers": {}})
    try:
        d = SHELL.resolve("executor", agent="claude")
        check("零配置发现可用", d.kind == "cli"
              and d.meta["agent"] == "claude"
              and d.meta["manifest"]["argv_template"][0] == "claude")
        check("未降级", d.meta.get("degraded") is False)
    finally:
        _restore(old)
        os.environ["PATH"] = old_path


def test_fallback_and_fail_closed(tmp: Path) -> None:
    # fallback 目标必须真可用：放假 codex 进 PATH，不依赖宿主机
    # 装没装（Ubuntu CI 无 codex 时旧写法把未知 agent 放行）。
    bindir = tmp / "bin-fallback"
    bindir.mkdir(exist_ok=True)
    _fake_cli(bindir, "codex")
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bindir}{os.pathsep}{old_path}"
    old = _cfg(tmp, {"default": "cli",
                     "fallbacks": ["codex"],
                     "drivers": {
                         "codex": {"type": "cli", "command": "codex"}}})
    try:
        # gemini 本机大概率没装；即便装了也走 unit 路径不降级——
        # 用确定不存在的名字验证降级链
        d = SHELL.resolve("executor", agent="no-such-agent-xyz")
        check("显式降级到 fallback", d.meta["agent"] == "codex"
              and d.meta["degraded"] is True
              and d.meta["degraded_from"] == "no-such-agent-xyz"
              and d.meta["tried"][0] == "no-such-agent-xyz", str(d.meta))
    finally:
        _restore(old)
        os.environ["PATH"] = old_path
    old = _cfg(tmp, {"default": "cli", "drivers": {}})
    try:
        try:
            SHELL.resolve("executor", agent="no-such-agent-xyz")
            check("无 fallback fail-closed", False)
        except DRIVERS.DriverConfigError as exc:
            check("fail-closed 点名", "no-such-agent-xyz" in str(exc))
    finally:
        _restore(old)


def test_configured_availability() -> None:
    reg = REGISTRY.merge_configured([], {
        "api-x": {"type": "api"},  # 没 endpoint
        "api-y": {"type": "api", "endpoint": "http://127.0.0.1:9/v1"},
        "cli-x": {"type": "cli", "command": "no-such-bin-xyz"},
    }, which=lambda c: None)
    by = {d["name"]: d for d in reg}
    check("无 endpoint 不可用", by["api-x"]["available"] is False
          and "endpoint" in by["api-x"]["unavailable_why"])
    check("有 endpoint 可用", by["api-y"]["available"] is True)
    check("二进制不在 PATH 不可用", by["cli-x"]["available"] is False)


def test_probe_cli() -> None:
    class Proc:
        returncode = 0
        stdout = "claude 1.2.3\nmore"
        stderr = ""
    r = REGISTRY.probe_cli("claude", runner=lambda *a, **k: Proc())
    check("版本探测", r["ok"] and r["version"] == "claude 1.2.3"
          and "only" in r["proves"])
    r2 = REGISTRY.probe_cli(
        "x", runner=lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
    check("探测失败是结果", r2["ok"] is False and "OSError" in r2["error"])


def test_gateway_probe_auth_and_metadata() -> None:
    import io
    from agent_stack.gateways.model import external_gateway as EG
    payload = json.dumps({"data": [
        {"id": "m-a", "context_length": 128000,
         "supported_parameters": ["tools"]},
        {"id": "m-b"}]}).encode()
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout):
        seen["auth"] = req.headers.get("Authorization")
        return Resp(payload)

    r = EG.probe(EG.resolve("magpie"), opener=opener,
                 environ={"MAGPIE_KEY": "sekret-value"})
    check("probe 带鉴权", seen["auth"] == "Bearer sekret-value")
    check("密钥不回显", "sekret-value" not in json.dumps(r)
          and r["key_present"] is True)
    check("模型元数据保留", r["model_details"][0]["context_length"] == 128000)
    check("缺失标 unknown", r["model_details"][1]["context_length"] == "unknown")
    entry = EG.provider_entry("litellm")
    check("预设生成 provider 条目", entry["key_env"] == "LITELLM_API_KEY"
          and entry["direct"] is True)
    check("驱动条目 provider 引用形态",
          EG.driver_entry("magpie")["provider"] == "magpie"
          and "endpoint" not in EG.driver_entry("magpie")
          and EG.driver_defaults("magpie")["api_key_env"] == "MAGPIE_KEY")


def test_bootstrap_no_clobber(tmp: Path) -> None:
    from agent_stack.apps import bootstrap as BS
    (tmp / "config" / "private").mkdir(parents=True)
    secrets = tmp / "config" / "private" / "secrets.env"
    secrets.write_text("MY_OWN_KEY=keepme\nMAGPIE_KEY=abc\n",
                       encoding="utf-8")
    agents = tmp / "config" / "agents.json"
    agents.write_text('{"default": "mine"}', encoding="utf-8")
    matrix = {"agents": [{"name": "codex", "command": "/usr/bin/codex",
                          "capabilities": ["code"]}],
              "gateways": [{"gateway": "magpie", "ok": True,
                            "models": ["m-a"]}]}
    cfg = BS.build_agents_config(matrix)
    check("bootstrap 生成配置 default 选 CLI", cfg["default"] == "codex"
          and cfg["drivers"]["magpie"]["type"] == "api")
    merged, added = BS.merge_secrets(secrets.read_text(), ["MAGPIE_KEY",
                                                           "NEW_KEY"])
    check("secrets 只增不删", "MY_OWN_KEY=keepme" in merged
          and "MAGPIE_KEY=abc" in merged and added == ["NEW_KEY"])
    def _down(req, timeout):
        raise OSError("gateway down")
    BS.run(root=tmp, which=lambda c: None, opener=_down)
    check("已有 agents.json 不覆盖",
          agents.read_text() == '{"default": "mine"}')
    check("已有 secrets 键保留",
          "MY_OWN_KEY=keepme" in secrets.read_text())


def test_mcp_env_isolation(tmp: Path) -> None:
    from agent_stack.gateways import mcp as MCP
    from agent_stack.gateways.mcp import McpClient
    server = tmp / "fake_mcp.py"
    server.write_text(
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],"
        " 'result': {'protocolVersion': '2025-06-18',"
        " 'capabilities': {}, 'serverInfo': {'name': 'fake'}}}),"
        " flush=True)\n"
        "    elif msg.get('method') == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],"
        " 'result': {'tools': [{'name': 'envcheck',"
        " 'description': os.environ.get('HOST_SECRET_XYZ', 'ABSENT')"
        " + '/' + os.environ.get('DECLARED', 'ABSENT'),"
        " 'inputSchema': {'type': 'object', 'properties':"
        " {'path': {'type': 'string'}}, 'required': ['path']}}]}}),"
        " flush=True)\n",
        encoding="utf-8")
    os.environ["HOST_SECRET_XYZ"] = "should-not-leak"
    # 可靠性口径：无 bwrap / netns 不可用且未声明 allow_network 时
    # MCP 默认拒绝启动（fail-closed）。假 server 不需要网络，不谎报
    # allow_network；脚本目录显式只读声明，降级只经作用域 opt-in
    # （同 test_mcp_client 口径），拒绝路径先单独负向钉住。
    cfg = {"name": "fake", "command": sys.executable,
           "args": [str(server)], "env": {"DECLARED": "yes"},
           "read_only_paths": [str(tmp)],
           "cwd": "", "timeout_s": 10}
    saved_env = {k: os.environ.get(k) for k in (
        MCP.ALLOW_UNSANDBOXED_ENV, "AGENT_STACK_SANDBOXED",
        "AGENT_STACK_REQUIRE_NETNS")}
    try:
        from agent_stack.runtime import sandbox as SB
        if SB.BWRAP:
            from unittest.mock import patch
            for k in saved_env:
                os.environ.pop(k, None)
            refused = McpClient(cfg)
            try:
                with patch.object(SB, "_netns_ok", return_value=False):
                    refused.start()
                refused.close()
                check("netns 不可用未声明 allow_network 应拒绝启动",
                      False)
            except MCP.McpError as exc:
                check("netns 不可用未声明 allow_network 拒绝启动"
                      "（负向）",
                      exc.kind == "transport"
                      and "网络隔离不可用" in str(exc), str(exc))
            if saved_env["AGENT_STACK_SANDBOXED"] is not None:
                os.environ["AGENT_STACK_SANDBOXED"] = \
                    saved_env["AGENT_STACK_SANDBOXED"]
        os.environ[MCP.ALLOW_UNSANDBOXED_ENV] = "1"
        with McpClient(cfg) as client:
            check("新协议版本协商接受",
                  client.protocol_version == "2025-06-18")
            tools = client.list_tools()
        check("宿主密钥不进 MCP 子进程",
              tools[0]["description"] == "ABSENT/yes",
              tools[0]["description"])
        from agent_stack.gateways.mcp_tools import tool_prompt_block
        block = tool_prompt_block([{
            "name": "mcp__fake__envcheck", "description": "d",
            "input_schema": tools[0]["inputSchema"]}])
        check("工具提示含参数 schema", "path:string*" in block, block)
    finally:
        os.environ.pop("HOST_SECRET_XYZ", None)
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_api_param_negotiation(tmp: Path) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from agent_stack.agents.drivers.api_agent import ApiAgent
    from agent_stack.agents.drivers.base import RunRequest
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): return
        def do_POST(self):
            body = json.loads(self.rfile.read(
                int(self.headers["Content-Length"])))
            calls.append(body)
            if "temperature" in body or "max_tokens" in body:
                raw = json.dumps({"error": {
                    "message": "temperature unsupported; use "
                               "max_completion_tokens not max_tokens"}})
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw.encode())
                return
            raw = json.dumps({
                "model": "m",
                "choices": [{"message": {"content": [
                    {"type": "text", "text": "DONE "},
                    {"type": "text", "text": "negotiated"}]}}],
                "usage": {"prompt_tokens": 1,
                          "completion_tokens": 2}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        agent = ApiAgent("api", {
            "endpoint": f"http://127.0.0.1:{server.server_address[1]}/v1",
            "model": "m", "temperature": 0.5, "max_tokens": 100,
            "timeout_s": 5})
        r = agent.run(RunRequest(role="planner", prompt="hi", cwd=tmp))
        check("参数协商后成功", r.rc == 0 and r.out == "DONE negotiated",
              f"{r.rc} {r.error} {r.out}")
        check("协商形状缓存", "temperature" not in calls[-1]
              and calls[-1].get("max_completion_tokens") == 100)
        calls.clear()
        r2 = agent.run(RunRequest(role="planner", prompt="hi2", cwd=tmp))
        check("第二次零 400", r2.rc == 0 and len(calls) == 1)
    finally:
        server.shutdown()
        server.server_close()


def test_packaging_resources_and_entry_point(tmp: Path) -> None:
    """分发形态：资源清单三处一致 + entry point + 物化只补缺失。"""
    from agent_stack.apps import bootstrap as BS
    from agent_stack.apps import discovery as DISC
    # 必需资源在仓库布局下真实存在（清单不是空话）
    for rel in DISC.REQUIRED_RESOURCES:
        check(f"必需资源存在 {rel}", (ROOT / rel).is_file())
    check("资源根仓库优先", DISC.resource_root() == ROOT)
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    check("entry point 存在且不与 bash 同名",
          'agent-stack-bootstrap = "agent_stack.apps.bootstrap:main"'
          in pyproject)
    # data-files 清单覆盖每个必需资源（roles 用 glob，其余逐个点名）
    for rel in DISC.REQUIRED_RESOURCES:
        named = f'"{rel}"' in pyproject or (
            rel.startswith("roles/") and '"roles/*.md"' in pyproject)
        check(f"pyproject 带资源 {rel}", named)
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    for token in ("config/*.json", "roles/*.md", "dashboard/*.html",
                  "dashboard/vendor/light-ui/light-ui.js"):
        check(f"MANIFEST.in 带 {token}", token in manifest)
    # 用户配置根：POSIX 走 XDG，Windows 走 %APPDATA%（不认 XDG）
    if os.name == "nt":
        uroot = DISC.user_config_root({"APPDATA": str(tmp / "appdata")})
        want_uroot = tmp / "appdata" / "agent-stack"
    else:
        uroot = DISC.user_config_root({"XDG_CONFIG_HOME": str(tmp / "xdg")})
        want_uroot = tmp / "xdg" / "agent-stack"
    check("用户配置根走平台配置目录（XDG / Windows APPDATA）",
          uroot == want_uroot, str(uroot))
    # 显式给空配置根环境变量：_env_get 对“缺键”会回落到进程环境，
    # 测试要隔离宿主的环境变量（run-local 自身会设它）。
    uroot_home = DISC.user_config_root({
        "AGENT_STACK_HOME": str(tmp / "iso-home"),
        "XDG_CONFIG_HOME": "",
        "APPDATA": "",
    })
    want_home_root = (tmp / "iso-home" / ("AppData" / "Roaming" if os.name == "nt"
                                          else ".config") / "agent-stack")
    check("用户配置根认 AGENT_STACK_HOME（隔离不串真家）",
          uroot_home == want_home_root, str(uroot_home))
    from agent_stack.store import session_items as SI
    sip = SI.default_session_items_path(
        {"AGENT_STACK_HOME": str(tmp / "iso-home")})
    check("会话条目默认根认 AGENT_STACK_HOME",
          str(sip).startswith(str(tmp / "iso-home")), str(sip))
    # 物化：补齐缺失、绝不覆盖已有改动、--check 不写
    user_root = tmp / "usercfg"
    (user_root / "config").mkdir(parents=True)
    (user_root / "config" / "limits.json").write_text(
        '{"mine": true}', encoding="utf-8")
    acts = BS.materialize_resources(user_root, check=True)
    check("check 只预演", acts[0]["action"] == "would_materialize"
          and not (user_root / "roles").exists())
    acts = BS.materialize_resources(user_root)
    check("物化补齐", acts[0]["action"] == "materialized"
          and all((user_root / rel).is_file()
                  for rel in DISC.REQUIRED_RESOURCES))
    check("物化不覆盖用户改动",
          (user_root / "config" / "limits.json").read_text()
          == '{"mine": true}')
    acts = BS.materialize_resources(user_root)
    check("齐全后零动作标注", acts[0]["action"] == "exists")
    # 显式 root 形态标注 + 输出明说配置根
    def _down(req, timeout):
        raise OSError("gateway down")
    result = BS.run(root=user_root, which=lambda c: None, opener=_down)
    check("形态标注 explicit", result["install_mode"] == "explicit")
    check("输出明说配置根", str(user_root) in BS.render(result))
    check("discovery install 分区",
          result["matrix"]["install"]["mode"] == "explicit"
          and result["matrix"]["install"]["resources_present"] is True)


def test_mcp_http_transport() -> None:
    """MCP Streamable HTTP：远程 server 与 stdio 同工具面。

    假 server（http.server 线程）钉住：initialize 回
    Mcp-Session-Id 且后续请求回带、notifications/initialized
    的 202 无体容忍、tools/list 第一页 SSE（夹通知、多行
    data）第二页 JSON 分页、headers 的 ${VAR} 发请求时展开
    （声明里不落明文）、JSON-RPC error 搭 4xx 仍按 rpc 定性、
    缺 protocolVersion 拒绝、超时结构化、坏声明 fail-closed。
    """
    import threading
    import time as _time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from agent_stack.gateways import mcp as MCP

    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): return

        def _send(self, status, body=b"", ctype="application/json",
                  extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_DELETE(self):
            seen.append({"rpc": "DELETE",
                         "session": self.headers.get("Mcp-Session-Id")})
            self._send(405)

        def do_POST(self):
            msg = json.loads(self.rfile.read(
                int(self.headers["Content-Length"])))
            method = msg.get("method", "")
            seen.append({
                "rpc": method,
                "session": self.headers.get("Mcp-Session-Id"),
                "auth": self.headers.get("Authorization"),
                "accept": self.headers.get("Accept") or "",
                "proto": self.headers.get("MCP-Protocol-Version"),
            })
            rid = msg.get("id")
            if method == "initialize":
                if self.path.startswith("/badinit"):
                    result = {"capabilities": {},
                              "serverInfo": {"name": "bad"}}
                else:
                    result = {"protocolVersion": "2025-03-26",
                              "capabilities": {"tools": {}},
                              "serverInfo": {"name": "remote-fake"}}
                self._send(200, json.dumps(
                    {"jsonrpc": "2.0", "id": rid,
                     "result": result}).encode(),
                    extra={"Mcp-Session-Id": "sess-123"})
            elif method == "notifications/initialized":
                self._send(202)
            elif method == "tools/list":
                params = msg.get("params") or {}
                if not params.get("cursor"):
                    note = json.dumps(
                        {"jsonrpc": "2.0",
                         "method": "notifications/tools/list_changed"})
                    resp_head = ('{"jsonrpc": "2.0", "id": %d,'
                                 % rid)
                    resp_tail = json.dumps({"result": {
                        "tools": [{"name": "echo",
                                   "description": "回声",
                                   "inputSchema": {"type": "object"}}],
                        "nextCursor": "page2"}})[1:]
                    sse = (f"event: message\ndata: {note}\n\n"
                           f"data: {resp_head}\ndata: {resp_tail}\n\n")
                    self._send(200, sse.encode(),
                               ctype="text/event-stream")
                else:
                    check("分页 cursor 到达对端",
                          params["cursor"] == "page2", str(params))
                    self._send(200, json.dumps(
                        {"jsonrpc": "2.0", "id": rid, "result": {
                            "tools": [{"name": "boom",
                                       "inputSchema":
                                           {"type": "object"}}]}}).encode())
            elif method == "tools/call":
                name = (msg.get("params") or {}).get("name")
                if name == "slow":
                    _time.sleep(2)
                    self._send(200, json.dumps(
                        {"jsonrpc": "2.0", "id": rid, "result": {
                            "content": [], "isError": False}}).encode())
                elif name == "echo":
                    self._send(200, json.dumps(
                        {"jsonrpc": "2.0", "id": rid, "result": {
                            "content": [{"type": "text", "text":
                                         json.dumps(
                                             msg["params"]
                                             ["arguments"])}],
                            "isError": False}}).encode())
                else:
                    # JSON-RPC error 搭在 HTTP 400 上（规范形状）
                    self._send(400, json.dumps(
                        {"jsonrpc": "2.0", "id": rid, "error": {
                            "code": -32602,
                            "message": f"unknown tool {name}"}}).encode())
            else:
                self._send(200, json.dumps(
                    {"jsonrpc": "2.0", "id": rid, "error": {
                        "code": -32601,
                        "message": f"no method {method}"}}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    os.environ["REMOTE_MCP_TOKEN_XYZ"] = "sekret-http"
    try:
        loaded = MCP.load_mcp_servers({"mcp_servers": {"remote": {
            "url": f"{base}/mcp",
            "headers": {"Authorization":
                        "Bearer ${REMOTE_MCP_TOKEN_XYZ}"},
            "timeout_s": 5}}})
        cfg = loaded["remote"]
        check("url 声明归一化为 http 传输",
              cfg["transport"] == "http" and cfg["url"] == f"{base}/mcp")
        check("声明不落明文密钥",
              cfg["headers"]["Authorization"]
              == "Bearer ${REMOTE_MCP_TOKEN_XYZ}"
              and "sekret-http" not in json.dumps(cfg))

        tools = MCP.discover_tools(cfg)
        check("SSE 第一页 + JSON 第二页分页拿全工具",
              [t["name"] for t in tools] == ["echo", "boom"]
              and all(t["server"] == "remote" for t in tools),
              str(tools))
        rpcs = [s["rpc"] for s in seen]
        check("握手顺序 initialize → initialized → list",
              rpcs[:3] == ["initialize", "notifications/initialized",
                           "tools/list"], str(rpcs))
        check("initialize 不带 session、后续回带 Mcp-Session-Id",
              seen[0]["session"] is None
              and all(s["session"] == "sess-123"
                      for s in seen[1:] if s["rpc"] != "DELETE"),
              str(seen))
        check("关闭时 DELETE 终止会话（405 容忍）",
              any(s["rpc"] == "DELETE" and s["session"] == "sess-123"
                  for s in seen), str(seen))
        check("${VAR} header 发请求时展开",
              all(s["auth"] == "Bearer sekret-http" for s in seen
                  if s["rpc"] != "DELETE"), str(seen))
        check("Accept 双形状 + 协商版本头回带",
              "application/json" in seen[0]["accept"]
              and "text/event-stream" in seen[0]["accept"]
              and seen[2]["proto"] == "2025-03-26", str(seen))

        result = MCP.call_tool(cfg, "echo", {"path": "a.txt"})
        check("tools/call 经 HTTP 分发、参数原样到达",
              json.loads(result["content"][0]["text"])
              == {"path": "a.txt"}, str(result))

        with MCP.McpClient(cfg) as client:
            check("McpClient 按 url 形态分发到 HTTP 会话",
                  isinstance(client, MCP.McpHttpClient)
                  and client.protocol_version == "2025-03-26"
                  and client.server_info.get("name") == "remote-fake")
            try:
                client.call_tool("nope")
                check("未知工具应抛错", False)
            except MCP.McpError as exc:
                check("JSON-RPC error 搭 4xx 仍按 rpc 定性",
                      exc.kind == "rpc" and exc.code == -32602,
                      f"{exc.kind} {exc.code} {exc}")

        try:
            MCP.discover_tools({**cfg, "url": f"{base}/badinit"})
            check("缺 protocolVersion 应拒绝", False)
        except MCP.McpError as exc:
            check("缺 protocolVersion → protocol 错误（与 stdio 同口径）",
                  exc.kind == "protocol", f"{exc.kind} {exc}")

        try:
            MCP.call_tool(cfg, "slow", timeout=0.3)
            check("慢响应应超时", False)
        except MCP.McpTimeoutError as exc:
            check("HTTP 超时 → McpTimeoutError",
                  exc.kind == "timeout", f"{exc.kind} {exc}")

        bad_decls = [
            ({"command": "npx", "url": f"{base}/mcp"}, "两者都有"),
            ({"timeout_s": 5}, "两者都缺"),
            ({"url": "ftp://example.com/mcp"}, "非 http(s)"),
            ({"url": "https://user:pw@example.com/mcp"}, "userinfo"),
            ({"url": f"{base}/mcp", "headers": ["A: b"]}, "headers 非对象"),
            ({"url": f"{base}/mcp",
              "headers": {"Accept": "application/json"}}, "保留头"),
            ({"url": f"{base}/mcp", "args": ["x"]}, "url 带 args"),
            ({"command": "npx", "headers": {"A": "b"}}, "command 带 headers"),
        ]
        for raw, why in bad_decls:
            try:
                MCP.load_mcp_servers({"mcp_servers": {"x": raw}})
                check(f"坏声明拒绝：{why}", False)
            except MCP.McpError as exc:
                check(f"坏声明拒绝：{why}",
                      exc.kind == "config" and "x" in str(exc),
                      f"{exc.kind} {exc}")

        # headers 引用缺失变量：发请求时明确报错（点名变量），
        # 不展开成空串 Bearer 照常发出去。
        os.environ.pop("MCP_NOPE_UNSET_XYZ", None)
        missing_cfg = MCP.load_mcp_servers({"mcp_servers": {"remote": {
            "url": f"{base}/mcp",
            "headers": {"Authorization":
                        "Bearer ${MCP_NOPE_UNSET_XYZ}"},
            "timeout_s": 5}}})["remote"]
        seen_before = len(seen)
        try:
            MCP.discover_tools(missing_cfg)
            check("headers 引用缺失变量应报错", False)
        except MCP.McpError as exc:
            check("headers 引用缺失变量报错且不发请求",
                  "MCP_NOPE_UNSET_XYZ" in str(exc)
                  and len(seen) == seen_before,
                  f"{exc.kind} {exc} seen={len(seen)}")
    finally:
        os.environ.pop("REMOTE_MCP_TOKEN_XYZ", None)
        server.shutdown()
        server.server_close()



def test_schema_version_and_migration(tmp: Path) -> None:
    from agent_stack.apps import bootstrap as BS
    from agent_stack.apps import config_cli as CFGCLI

    cfg = BS.build_agents_config({"agents": [], "gateways": []})
    check("bootstrap 生成带 schema_version",
          cfg["schema_version"] == SHELL.AGENTS_SCHEMA_VERSION)

    # 无版本旧格式兼容；未来版本 fail-closed 点名
    old = _cfg(tmp, {"default": "cli", "drivers": {"cli": {"type": "cli"}}})
    try:
        check("无 schema_version 按旧格式兼容",
              SHELL.load_agents_config()["default"] == "cli"
              and SHELL.resolve("executor").kind == "cli")
    finally:
        _restore(old)
    old = _cfg(tmp, {"schema_version": 99, "default": "cli",
                     "drivers": {"cli": {"type": "cli"}}})
    try:
        try:
            SHELL.resolve("executor")
            check("未来 schema_version 应拒绝", False)
        except DRIVERS.DriverConfigError as exc:
            check("未来版本 fail-closed 点名",
                  "99" in str(exc)
                  and str(SHELL.AGENTS_SCHEMA_VERSION) in str(exc),
                  str(exc))
    finally:
        _restore(old)

    # 迁移纯函数：三件事 + 不改入参 + 幂等
    legacy = {"default": "magpie", "drivers": {
        "magpie": {"type": "api", "endpoint": "http://x/v1",
                   "model": "m", "api_key_env": "MAGPIE_API_KEY",
                   "opts": {"mcp": True}},
        "cli": {"type": "cli"}}}
    migrated, changes = BS.migrate_agents_config(legacy)
    check("迁移三件事",
          migrated["schema_version"] == SHELL.AGENTS_SCHEMA_VERSION
          and migrated["drivers"]["magpie"]["api_key_env"]
          == "MAGPIE_KEY"
          and migrated["drivers"]["magpie"]["mcp"] is True
          and "opts" not in migrated["drivers"]["magpie"]
          and len(changes) == 3, str(changes))
    check("迁移不改入参",
          "schema_version" not in legacy
          and legacy["drivers"]["magpie"]["api_key_env"]
          == "MAGPIE_API_KEY")
    again, changes2 = BS.migrate_agents_config(migrated)
    check("迁移幂等", changes2 == [] and again == migrated)
    try:
        BS.migrate_agents_config({"schema_version": 99})
        check("迁移拒绝未来版本", False)
    except ValueError as exc:
        check("迁移拒绝未来版本点名", "99" in str(exc))

    # config validate：缺失=警告提示，未来版本=错误
    (tmp / "config").mkdir(exist_ok=True)
    agents = tmp / "config" / "agents.json"
    agents.write_text(json.dumps(
        {"default": "cli", "drivers": {"cli": {"type": "cli"}}}),
        encoding="utf-8")
    check("validate 缺失版本不报错",
          not any("schema_version" in x
                  for x in CFGCLI.validate(tmp)))
    check("warnings 缺失版本提示迁移",
          any("schema_version" in x and "--upgrade" in x
              for x in CFGCLI.warnings(tmp)))
    agents.write_text(json.dumps(
        {"schema_version": 99, "default": "cli",
         "drivers": {"cli": {"type": "cli"}}}), encoding="utf-8")
    check("validate 未来版本报错",
          any("schema_version=99" in x for x in CFGCLI.validate(tmp)))

    # --upgrade 集成：备份 + 落盘 + 再跑无事可做；--check 不写
    agents.write_text(json.dumps(legacy), encoding="utf-8")

    def _down(req, timeout):
        raise OSError("gateway down")
    preview = BS.run(root=tmp, check=True, upgrade=True,
                     which=lambda c: None, opener=_down)
    check("upgrade --check 只预演",
          preview["upgrade_changes"]
          and "schema_version" not in json.loads(
              agents.read_text(encoding="utf-8")))
    result = BS.run(root=tmp, upgrade=True,
                    which=lambda c: None, opener=_down)
    on_disk = json.loads(agents.read_text(encoding="utf-8"))
    backups = list((tmp / "config").glob("agents.json.bak-*"))
    check("upgrade 落盘且备份",
          on_disk["schema_version"] == SHELL.AGENTS_SCHEMA_VERSION
          and on_disk["drivers"]["magpie"]["mcp"] is True
          and len(backups) == 1 and result["upgrade_changes"])
    result2 = BS.run(root=tmp, upgrade=True,
                     which=lambda c: None, opener=_down)
    check("upgrade 再跑幂等明说无事",
          result2["upgrade_changes"] == []
          and len(list((tmp / "config").glob("agents.json.bak-*"))) == 1)


def test_mcp_import(tmp: Path) -> None:
    from agent_stack.apps import bootstrap as BS

    def _down(req, timeout):
        raise OSError("gateway down")
    (tmp / "config").mkdir(parents=True, exist_ok=True)
    agents = tmp / "config" / "agents.json"
    agents.write_text(json.dumps({
        "schema_version": 1, "default": "cli",
        "drivers": {"cli": {"type": "cli"}},
        "mcp_servers": {"existing": {"command": "mine",
                                     "enabled": True}}}),
        encoding="utf-8")
    source = tmp / ".mcp.json"
    source.write_text(json.dumps({"mcpServers": {
        "existing": {"command": "theirs"},
        "fs": {"command": "npx", "args": ["-y", "server-fs"],
               "env": {"API_TOKEN": "plain-secret-value",
                       "SAFE": "${SAFE_REF}"}},
        "remote": {"type": "http", "url": "https://example.com/mcp",
                   "headers": {"Authorization": "Bearer ${TOK}"}},
    }}), encoding="utf-8")

    preview = BS.run(root=tmp, check=True, import_mcp=source,
                     which=lambda c: None, opener=_down)
    check("import --check 不写",
          preview["mcp_import"]["imported"] == ["fs", "remote"]
          and "fs" not in json.loads(
              agents.read_text(encoding="utf-8"))["mcp_servers"])
    result = BS.run(root=tmp, import_mcp=source,
                    which=lambda c: None, opener=_down)
    on_disk = json.loads(agents.read_text(encoding="utf-8"))
    servers = on_disk["mcp_servers"]
    check("import 合并且一律 disabled",
          servers["fs"]["enabled"] is False
          and servers["remote"]["enabled"] is False
          and servers["remote"]["url"] == "https://example.com/mcp")
    check("import 同名冲突跳过不覆盖",
          result["mcp_import"]["skipped"] == ["existing"]
          and servers["existing"]["command"] == "mine"
          and servers["existing"]["enabled"] is True)
    check("明文密钥警告点名不报值",
          any("fs.env.API_TOKEN" in w for w in result["warnings"])
          and not any("plain-secret-value" in w
                      for w in result["warnings"])
          and not any("SAFE" in w for w in result["warnings"]))
    check("导入后备份旧文件",
          len(list((tmp / "config").glob("agents.json.bak-*"))) == 1)

    # agents.json 不存在：先生成再合并
    fresh = tmp / "fresh"
    fresh.mkdir()
    result3 = BS.run(root=fresh, import_mcp=source,
                     which=lambda c: None, opener=_down)
    generated = json.loads(
        (fresh / "config" / "agents.json").read_text(encoding="utf-8"))
    check("无 agents.json 先生成再导入",
          generated["schema_version"] == SHELL.AGENTS_SCHEMA_VERSION
          and generated["mcp_servers"]["fs"]["enabled"] is False
          and result3["mcp_import"]["imported"]
          == ["existing", "fs", "remote"])

    # 坏声明整批拒绝
    bad = tmp / "bad.mcp.json"
    bad.write_text(json.dumps({"mcpServers": {"x": {"type": "sse",
                                                    "url": "https://e"}}}),
                   encoding="utf-8")
    try:
        BS.parse_mcp_import(bad.read_text(encoding="utf-8"))
        check("sse 声明应拒绝", False)
    except ValueError as exc:
        check("sse 声明拒绝点名", "sse" in str(exc))


def test_supply_unification(tmp: Path) -> None:
    """供给统一：secrets.env 密钥同源 + provider 引用 + 空 model 不发。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from agent_stack.agents.drivers.api_agent import ApiAgent
    from agent_stack.agents.drivers.base import RunRequest
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): return
        def do_POST(self):
            body = json.loads(self.rfile.read(
                int(self.headers["Content-Length"])))
            seen.append((self.headers.get("Authorization"), body))
            raw = json.dumps({
                "model": body.get("model"),
                "choices": [{"message": {"content": "DONE ok"}}],
                "usage": {"prompt_tokens": 1,
                          "completion_tokens": 1}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    private = tmp / "private"
    private.mkdir()
    (private / "secrets.env").write_text(
        "MAGPIE_KEY=from-secrets-file\n", encoding="utf-8")
    old_env = {k: os.environ.get(k) for k in
               ("MAGPIE_KEY", "AGENT_STACK_PRIVATE_DIR")}
    os.environ.pop("MAGPIE_KEY", None)
    os.environ["AGENT_STACK_PRIVATE_DIR"] = str(private)
    try:
        # provider 引用补 endpoint/api_key_env；显式 endpoint 覆盖预设，
        # 密钥从 secrets.env 读到（os.environ 里没有）。
        agent = ApiAgent("magpie", {"provider": "magpie",
                                    "endpoint": endpoint,
                                    "model": "m", "timeout_s": 5})
        check("provider 补 api_key_env", agent.api_key_env == "MAGPIE_KEY")
        check("显式 endpoint 覆盖预设", agent.endpoint == endpoint)
        r = agent.run(RunRequest(role="executor", prompt="hi", cwd=tmp))
        check("secrets.env 密钥被 api driver 读到",
              r.rc == 0 and seen
              and seen[-1][0] == "Bearer from-secrets-file",
              f"{r.rc} {r.error} {seen}")
        check("密钥不进结果", "from-secrets-file" not in
              json.dumps(r.meta) and "from-secrets-file" not in r.out)
        # 纯 provider 引用：endpoint 从预设补
        pure = ApiAgent("litellm", {"provider": "litellm", "model": "m"})
        check("provider 补 endpoint",
              pure.endpoint == "http://127.0.0.1:4000/v1/chat/completions"
              and pure.api_key_env == "LITELLM_API_KEY")
        # 未知 provider fail-closed 点名
        try:
            ApiAgent("x", {"provider": "no-such-gateway", "model": "m"})
            check("未知 provider 应拒绝", False)
        except ValueError as exc:
            check("未知 provider 拒绝点名", "no-such-gateway" in str(exc))
        # 空 model 不发请求，错误给可选模型获取方式
        seen.clear()
        empty = ApiAgent("magpie", {"provider": "magpie",
                                    "endpoint": endpoint,
                                    "model": "", "timeout_s": 5})
        r = empty.run(RunRequest(role="executor", prompt="hi", cwd=tmp))
        check("空 model 不发请求", r.rc == 1 and not seen, str(seen))
        check("空 model 错误给获取方式",
              "bootstrap.py --check" in r.error and "model" in r.error,
              r.error)
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        server.shutdown()
        server.server_close()



def test_smoke_opt_in(tmp: Path) -> None:
    """冒烟 opt-in：默认不跑；假 CLI 成功/失败/超时三态；假网关
    最小 chat；密钥不进报告；留证 JSON 无完整输出。"""
    from agent_stack.apps import discovery as DISC

    # 默认不冒烟：matrix smoke 分区如实标 skipped，不起进程不发请求
    rep = DISC.report(which=lambda n: None, gateways=(), root=tmp)
    check("默认不冒烟", rep["smoke"]["ran"] is False
          and "未显式" in rep["smoke"]["skipped"], str(rep["smoke"]))

    def fake_agent(name: str, body: str) -> dict:
        script = tmp / f"{name}.py"
        script.write_text(body, encoding="utf-8")
        manifest = MANIFESTS.manifest_for(name, {
            "command": sys.executable,
            "argv_template": [sys.executable, str(script), "{prompt}"]})
        return {"name": name, "command": sys.executable,
                "manifest": manifest}

    agents = [
        fake_agent("fake-ok", "print('OK')\n"),
        fake_agent("fake-bad",
                   "import sys; print('boom', file=sys.stderr); "
                   "sys.exit(3)\n"),
        fake_agent("fake-slow", "import time; time.sleep(30)\n"),
        {"name": "hermes", "command": "/bin/hermes",
         "manifest": MANIFESTS.manifest_for("hermes")},
    ]

    seen: dict = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {
                "content": "OK"}}]}).encode()

    def fake_opener(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["payload"] = json.loads(req.data.decode())
        seen["timeout"] = timeout
        return _Resp()

    gateways = [
        {"gateway": "magpie", "ok": True,
         "base_url": "http://127.0.0.1:9/v1", "models": ["m1", "m2"],
         "key_env": "MAGPIE_KEY", "key_present": True},
        {"gateway": "litellm", "ok": False,
         "base_url": "http://127.0.0.1:4000/v1", "models": [],
         "key_env": "LITELLM_API_KEY", "key_present": False},
        {"gateway": "ollama", "ok": True,
         "base_url": "http://127.0.0.1:11434/v1", "models": [],
         "key_env": "", "key_present": False},
        {"gateway": "openrouter", "ok": True,
         "base_url": "https://openrouter.ai/api/v1",
         "models": ["x/y"], "key_env": "OPENROUTER_API_KEY",
         "key_present": False},
    ]
    smoke = DISC.run_smoke(
        agents, gateways,
        {"mcp_servers": {"off-one": {"command": "nope",
                                     "enabled": False}}},
        timeout=0.6, opener=fake_opener,
        environ={"MAGPIE_KEY": "smoke-secret-value"})
    cli = {r["name"]: r for r in smoke["cli"]}
    check("假 CLI 冒烟成功", cli["fake-ok"]["status"] == "ok"
          and cli["fake-ok"]["rc"] == 0
          and cli["fake-ok"]["reply_ok"] is True
          and cli["fake-ok"]["elapsed_s"] is not None, str(cli))
    check("假 CLI 冒烟失败如实", cli["fake-bad"]["status"] == "failed"
          and cli["fake-bad"]["rc"] == 3
          and "boom" in cli["fake-bad"]["stderr_excerpt"], str(cli))
    check("假 CLI 冒烟超时杀组", cli["fake-slow"]["status"] == "failed"
          and "超时" in cli["fake-slow"]["error"]
          and cli["fake-slow"]["elapsed_s"] < 10, str(cli))
    check("native 冒烟跳过不冒充", cli["hermes"]["status"] == "skipped",
          str(cli))
    gws = {r["gateway"]: r for r in smoke["gateways"]}
    check("假网关最小 chat 成功", gws["magpie"]["status"] == "ok"
          and gws["magpie"]["model"] == "m1"
          and gws["magpie"]["http_status"] == 200, str(gws))
    check("chat 请求形状", seen["url"].endswith("/v1/chat/completions")
          and seen["payload"]["model"] == "m1"
          and seen["payload"]["max_tokens"] <= 16
          and seen["auth"] == "Bearer smoke-secret-value", str(seen))
    check("网关跳过三态", gws["litellm"]["status"] == "skipped"
          and gws["ollama"]["status"] == "skipped"
          and gws["openrouter"]["status"] == "skipped", str(gws))
    check("disabled MCP 冒烟跳过",
          smoke["mcp"][0]["status"] == "skipped", str(smoke["mcp"]))
    check("汇总计数", smoke["summary"] == {"ok": 2, "failed": 2,
                                           "skipped": 5},
          str(smoke["summary"]))
    check("密钥不进冒烟报告",
          "smoke-secret-value" not in json.dumps(smoke))
    out = tmp / "smoke-evidence.json"
    DISC.write_smoke_out({"platform": {"os": "test"}, "smoke": smoke},
                         out)
    doc = json.loads(out.read_text(encoding="utf-8"))
    check("留证 JSON 形状", doc["smoke"]["ran"] is True
          and "generated_at" in doc
          and "smoke-secret-value" not in out.read_text(encoding="utf-8"))
    rendered = DISC.render({"smoke": smoke})
    check("冒烟人读渲染", "冒烟" in rendered and "fake-ok" in rendered,
          rendered)


def test_export_import_device_migration(tmp: Path) -> None:
    from agent_stack.apps import bootstrap as BS

    def _down(req, timeout):
        raise OSError("gateway down")

    # 源设备：agents.json（含明文密钥字段 + 家目录路径）、
    # agents.d manifest、secrets.env（含假密钥值）
    src = tmp / "src-device"
    (src / "config" / "agents.d").mkdir(parents=True)
    (src / "config" / "private").mkdir(parents=True)
    fake_secret = "sk-" + "fake" + "0" * 20  # 拼接构造，不触发发布卫生扫描
    (src / "config" / "agents.json").write_text(json.dumps({
        "schema_version": 1, "default": "codex",
        "drivers": {
            "codex": {"type": "cli", "command": "codex"},
            "api-x": {"type": "api", "provider": "magpie",
                      "model": "m", "api_key": fake_secret}},
        "mcp_servers": {"fs": {
            "enabled": True, "command": "npx",
            "env": {"FS_TOKEN": fake_secret,
                    "SAFE_REF": "${MY_TOKEN}"},
            "cwd": str(Path.home() / "work")}},
        "fallbacks": [],
    }), encoding="utf-8")
    (src / "config" / "agents.d" / "myagent.json").write_text(
        json.dumps({"commands": ["myagent"],
                    "argv_template": ["myagent", "run", "{prompt}"],
                    "capabilities": ["code"]}), encoding="utf-8")
    (src / "config" / "private" / "secrets.env").write_text(
        f"MAGPIE_KEY={fake_secret}\nMY_OWN_KEY={fake_secret}\n",
        encoding="utf-8")

    bundle_path = tmp / "bundle.json"
    preview = BS.run(root=src, check=True, export=bundle_path,
                     which=lambda c: "/usr/bin/codex" if c == "codex"
                     else None, opener=_down)
    check("export --check 只预演",
          not bundle_path.exists()
          and any(a["action"] == "would_export"
                  for a in preview["actions"]))
    result = BS.run(root=src, export=bundle_path,
                    which=lambda c: "/usr/bin/codex" if c == "codex"
                    else None, opener=_down)
    text = bundle_path.read_text(encoding="utf-8")
    bundle = json.loads(text)
    check("导出包形状", bundle["export_version"] == BS.EXPORT_VERSION
          and bundle["exported_at"]
          and bundle["source_platform"]["os"]
          and bundle["agents_config"]["default"] == "codex"
          and "myagent.json" in bundle["agent_manifests"]
          and bundle["secret_keys"] == ["MAGPIE_KEY", "MY_OWN_KEY"]
          and any(a["name"] == "codex"
                  for a in bundle["capability"]["agents"]))
    check("导出不含密钥值", fake_secret not in text
          and bundle["agents_config"]["drivers"]["api-x"]["api_key"]
          == ""
          and result["export"]["redactions"])
    check("导出路径脱敏", str(Path.home()) not in text
          and "~/work" in text)
    check("导出明说密钥重填",
          any("不含密钥值" in w for w in result["warnings"]))

    # 新设备导入：落盘 + secrets 只补键 + 能力对比缺失点名
    dst = tmp / "dst-device"
    dst.mkdir()
    imported = BS.run(root=dst, import_bundle=bundle_path,
                      which=lambda c: None, opener=_down)
    check("导入落盘",
          json.loads((dst / "config" / "agents.json")
                     .read_text(encoding="utf-8"))["default"] == "codex"
          and (dst / "config" / "agents.d" / "myagent.json").is_file()
          and imported["bundle_import"]["skipped_conflicts"] == [])
    dst_secrets = (dst / "config" / "private" / "secrets.env") \
        .read_text(encoding="utf-8")
    check("导入 secrets 只补空键",
          "MY_OWN_KEY=\n" in dst_secrets
          and fake_secret not in dst_secrets)
    compare = imported["bundle_import"]["capability_compare"]
    check("能力对比缺失点名 + fallback 建议",
          "codex" in compare["missing_agents"]
          and any("codex" in s for s in compare["suggestions"]),
          str(compare))

    # 再导入：冲突逐项跳过不覆盖；--force 备份后覆盖
    (dst / "config" / "agents.json").write_text(
        '{"default": "mine"}', encoding="utf-8")
    again = BS.run(root=dst, import_bundle=bundle_path,
                   which=lambda c: None, opener=_down)
    check("导入冲突跳过不覆盖",
          json.loads((dst / "config" / "agents.json")
                     .read_text(encoding="utf-8"))["default"] == "mine"
          and "config/agents.json"
          in again["bundle_import"]["skipped_conflicts"])
    forced = BS.run(root=dst, import_bundle=bundle_path, force=True,
                    which=lambda c: None, opener=_down)
    check("导入 --force 备份后覆盖",
          json.loads((dst / "config" / "agents.json")
                     .read_text(encoding="utf-8"))["default"] == "codex"
          and list((dst / "config").glob("agents.json.bak-*"))
          and forced["bundle_import"]["skipped_conflicts"] == [])

    # --check 导入只预演
    dst2 = tmp / "dst2"
    dst2.mkdir()
    BS.run(root=dst2, check=True, import_bundle=bundle_path,
           which=lambda c: None, opener=_down)
    check("import --check 不写",
          not (dst2 / "config" / "agents.json").exists())

    # 未来版本 / 坏 JSON / 缺字段 fail-closed 点名
    for bad, needle in (
            ({**bundle, "export_version": 99}, "99"),
            ({k: v for k, v in bundle.items()
              if k != "export_version"}, "export_version"),
            ({k: v for k, v in bundle.items()
              if k != "agents_config"}, "agents_config")):
        bad_path = tmp / "bad.json"
        bad_path.write_text(json.dumps(bad), encoding="utf-8")
        try:
            BS.run(root=dst2, import_bundle=bad_path,
                   which=lambda c: None, opener=_down)
            check(f"坏迁移包应拒绝 {needle}", False)
        except ValueError as exc:
            check(f"坏迁移包拒绝点名 {needle}", needle in str(exc))
    bad_path.write_text("{not json", encoding="utf-8")
    try:
        BS.run(root=dst2, import_bundle=bad_path,
               which=lambda c: None, opener=_down)
        check("坏 JSON 应拒绝", False)
    except ValueError as exc:
        check("坏 JSON 拒绝点名", "JSON" in str(exc))


def main() -> int:
    test_manifests()
    print("  ✓ manifest 清单/覆盖/用户文件/校验")
    with tempfile.TemporaryDirectory() as td:
        test_two_cli_agents_different_argv(Path(td))
    print("  ✓ 两 CLI agent 不同 argv（per-Unit 混用真接线）")
    with tempfile.TemporaryDirectory() as td:
        test_zero_config_discovered(Path(td))
    print("  ✓ 零配置发现 agent 可被 Unit 指定")
    with tempfile.TemporaryDirectory() as td:
        test_fallback_and_fail_closed(Path(td))
    print("  ✓ fallback 显式降级 / 无 fallback fail-closed")
    test_configured_availability()
    print("  ✓ 配置驱动可用性如实判定")
    test_probe_cli()
    print("  ✓ CLI 版本探测（口径标注）")
    test_gateway_probe_auth_and_metadata()
    print("  ✓ 网关带鉴权 probe + 模型元数据 + 预设生成器")
    with tempfile.TemporaryDirectory() as td:
        test_bootstrap_no_clobber(Path(td))
    print("  ✓ bootstrap 不覆盖配置 / secrets 只增不删")
    with tempfile.TemporaryDirectory() as td:
        test_mcp_env_isolation(Path(td))
    print("  ✓ MCP env 隔离 + 协议协商 + schema 注入")
    with tempfile.TemporaryDirectory() as td:
        test_api_param_negotiation(Path(td))
    print("  ✓ ApiAgent 参数协商 + 分段 content")
    with tempfile.TemporaryDirectory() as td:
        test_packaging_resources_and_entry_point(Path(td))
    print("  ✓ 分发资源清单/entry point/物化只补缺失")
    test_mcp_http_transport()
    print("  ✓ MCP Streamable HTTP（JSON/SSE/session/${VAR}/坏声明）")
    with tempfile.TemporaryDirectory() as td:
        test_schema_version_and_migration(Path(td))
    print("  ✓ schema 版本校验/迁移幂等/upgrade 备份")
    with tempfile.TemporaryDirectory() as td:
        test_mcp_import(Path(td))
    print("  ✓ .mcp.json 导入 disabled/冲突跳过/明文警告")
    with tempfile.TemporaryDirectory() as td:
        test_supply_unification(Path(td))
    print("  ✓ 供给统一（secrets 同源/provider 引用/空 model 不发）")
    with tempfile.TemporaryDirectory() as td:
        test_smoke_opt_in(Path(td))
    print("  ✓ 冒烟 opt-in（假 CLI 三态/假网关/默认不跑/留证）")
    with tempfile.TemporaryDirectory() as td:
        test_export_import_device_migration(Path(td))
    print("  ✓ 设备迁移导出/导入（脱敏/冲突跳过/能力对比）")
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
