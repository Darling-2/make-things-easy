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
        f = bindir / name
        f.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        f.chmod(0o755)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bindir}:{old_path}"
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
    fake = bindir / "claude"
    fake.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    fake.chmod(0o755)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bindir}:{old_path}"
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
    check("驱动条目密钥名统一",
          EG.driver_entry("magpie")["api_key_env"] == "MAGPIE_KEY")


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
    try:
        cfg = {"name": "fake", "command": sys.executable,
               "args": [str(server)], "env": {"DECLARED": "yes"},
               "cwd": "", "timeout_s": 10}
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
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
