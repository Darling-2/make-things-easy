#!/usr/bin/env python3
"""MCP 工具协议客户端（gateways/mcp）：stdio JSON-RPC 2.0。

用一个真的子进程 fake server（临时脚本，标准库）钉协议面，
不测替身：

  1. initialize 握手（protocolVersion/clientInfo）+
     notifications/initialized 真的发到了对端；
  2. tools/list 分页（nextCursor）+ 通知/错 id 响应不串话；
  3. tools/call 参数与 env 真的传到对端；isError 是结果不是异常；
  4. JSON-RPC error → 结构化 McpError（code/server/kind）；
  5. 超时 → McpTimeoutError，且进程被清理（不等 server 睡完）；
  6. server 崩溃/起不来 → transport 错误带 stderr 尾部；
  7. 配置声明 load_mcp_servers：跳过 enabled:false、坏声明报错。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.gateways import mcp  # noqa: E402
from agent_stack.gateways.mcp_tools import (  # noqa: E402
    McpToolSurface, classify_tool)

FAKE_SERVER = r'''
import json, os, sys, time

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
seen = []

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

if mode == "crash":
    sys.stderr.write("fake server exploded on boot\n")
    sys.exit(3)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method", "")
    seen.append(method)
    if "id" not in msg:
        continue
    rid = msg["id"]
    params = msg.get("params") or {}
    if method == "initialize":
        if mode == "badinit":
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32600, "message": "bad handshake"}})
            continue
        assert params["protocolVersion"] == "2024-11-05", params
        assert params["clientInfo"]["name"] == "agent-stack", params
        assert "capabilities" in params, params
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "0"}}})
    elif method == "tools/list":
        if mode == "slow":
            time.sleep(30)
        if not params.get("cursor"):
            # 先发一条通知和一条错 id 的响应：客户端必须按 id 匹配，
            # 不能把它们当成这次 tools/list 的答案。
            send({"jsonrpc": "2.0",
                  "method": "notifications/tools/list_changed"})
            send({"jsonrpc": "2.0", "id": 99999,
                  "result": {"tools": [{"name": "stale"}]}})
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "tools": [{"name": "echo", "description": "回声",
                           "inputSchema": {"type": "object"}}],
                "nextCursor": "page2"}})
        else:
            assert params["cursor"] == "page2", params
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "tools": [{"name": "boom", "description": "会报错",
                           "inputSchema": {"type": "object"}}]}})
    elif method == "tools/call":
        name = params.get("name")
        if name == "echo":
            payload = {"arguments": params.get("arguments"),
                       "seen": list(seen),
                       "marker": os.environ.get("MCP_TEST_MARKER", ""),
                       "host_secret": bool(
                           os.environ.get("MCP_HOST_SECRET")),
                       "ssh_visible": os.path.exists(
                           os.path.expanduser("~/.ssh")),
                       "path_present": bool(os.environ.get("PATH"))}
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(payload)}],
                "isError": False}})
        elif name == "tool_error":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "文件不存在"}],
                "isError": True}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {
                "code": -32602, "message": f"unknown tool {name}",
                "data": {"tool": name}}})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {
            "code": -32601, "message": f"no method {method}"}})
'''


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)
    print(f"  ✓ {name}")


def server_cfg(script: Path, mode: str = "normal", **extra) -> dict:
    # 沙箱口径：脚本目录显式声明只读可见，没声明的宿主路径不存在。
    cfg = {"name": "fake", "command": sys.executable,
           "args": [str(script), mode],
           "env": {"MCP_TEST_MARKER": "from-config"},
           "read_only_paths": [str(script.parent)],
           "timeout_s": 60}
    cfg.update(extra)
    return cfg


def expect_mcp_error(name: str, fn, *, kind: str,
                     code: int | None = None) -> mcp.McpError:
    try:
        fn()
    except mcp.McpError as exc:
        check(name, exc.kind == kind and exc.code == code,
              f"kind={exc.kind} code={exc.code} msg={exc}")
        return exc
    raise AssertionError(f"{name}：没有抛 McpError")


def main() -> int:
    # 本机 netns 不可用 / Windows 无 bwrap 时，沙箱默认拒绝启动；
    # 测试显式 opt-in 降级（有 bwrap 时仍文件系统隔离、仅网络
    # 未隔离），拒绝路径本身在下面单独负向验证。
    os.environ[mcp.ALLOW_UNSANDBOXED_ENV] = "1"
    tmp = Path(tempfile.mkdtemp(prefix="mcp-test-"))
    script = tmp / "fake_mcp_server.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    try:
        # ── 配置声明 ──────────────────────────────────────────
        check("无 mcp_servers 键 → {}（没声明不是错误）",
              mcp.load_mcp_servers({"drivers": {}}) == {})
        loaded = mcp.load_mcp_servers({"mcp_servers": {
            "filesystem": {"command": "npx", "args": ["-y", "srv"],
                           "env": {"A": 1}},
            "off": {"enabled": False, "command": "npx"},
        }})
        check("enabled:false 跳过、其余归一化",
              list(loaded) == ["filesystem"]
              and loaded["filesystem"]["env"] == {"A": "1"}
              and loaded["filesystem"]["timeout_s"] == 30.0,
              f"{loaded}")
        expect_mcp_error(
            "缺 command 的声明报错（不静默丢）",
            lambda: mcp.load_mcp_servers(
                {"mcp_servers": {"x": {"args": []}}}),
            kind="config")
        expect_mcp_error(
            "args 非字符串数组报错",
            lambda: mcp.load_mcp_servers(
                {"mcp_servers": {"x": {"command": "npx",
                                       "args": "srv"}}}),
            kind="config")
        check("allowed_tools 默认空（只读）且可显式列名",
              loaded["filesystem"]["allowed_tools"] == []
              and mcp.load_mcp_servers({"mcp_servers": {"x": {
                  "command": "npx",
                  "allowed_tools": ["write_file"]}}})["x"]["allowed_tools"]
              == ["write_file"])
        expect_mcp_error(
            "allowed_tools 非字符串数组报错",
            lambda: mcp.load_mcp_servers(
                {"mcp_servers": {"x": {"command": "npx",
                                       "allowed_tools": "write_file"}}}),
            kind="config")
        example = json.loads(
            (ROOT / "config" / "agents.example.json")
            .read_text(encoding="utf-8"))
        check("样例配置含 filesystem 示例且默认关（加载为空）",
              "filesystem" in example.get("mcp_servers", {})
              and mcp.load_mcp_servers(example) == {})
        example["mcp_servers"]["filesystem"]["enabled"] = True
        on = mcp.load_mcp_servers(example)
        check("样例打开后可归一化",
              on["filesystem"]["command"] == "npx"
              and "@modelcontextprotocol/server-filesystem"
              in on["filesystem"]["args"], f"{on}")

        # ── 发现：握手 + 分页 + id 匹配 ───────────────────────
        tools = mcp.discover_tools(server_cfg(script))
        check("tools/list 跟随分页拿到全部工具",
              [t["name"] for t in tools] == ["echo", "boom"],
              f"{tools}")
        check("工具标注来源 server 且保留 inputSchema",
              all(t["server"] == "fake" for t in tools)
              and tools[0]["inputSchema"] == {"type": "object"})

        # ── 调用：参数/env/握手顺序真到对端 ──────────────────
        os.environ["MCP_HOST_SECRET"] = "host-only-secret"
        try:
            result = mcp.call_tool(server_cfg(script), "echo",
                                   {"path": "a.txt", "n": 2})
        finally:
            os.environ.pop("MCP_HOST_SECRET", None)
        payload = json.loads(result["content"][0]["text"])
        check("tools/call 参数原样到达",
              payload["arguments"] == {"path": "a.txt", "n": 2},
              f"{payload}")
        check("env 声明传到 server 进程",
              payload["marker"] == "from-config", f"{payload}")
        check("宿主密钥不随 env 继承泄漏给 server（白名单）",
              payload["host_secret"] is False
              and payload["path_present"] is True, f"{payload}")
        from agent_stack.runtime import sandbox as _SB
        if _SB.available():
            check("沙箱内未声明的宿主路径不存在（~/.ssh 不可见）",
                  payload["ssh_visible"] is False, f"{payload}")
        check("握手顺序 initialize → initialized → call",
              payload["seen"] == ["initialize",
                                  "notifications/initialized",
                                  "tools/call"], f"{payload['seen']}")

        # ── 会话级：server_info / 通知 / isError / RPC 错误 ───
        with mcp.McpClient(server_cfg(script)) as client:
            check("initialize 结果留存 server_info/protocol",
                  client.server_info.get("name") == "fake"
                  and client.protocol_version == "2024-11-05")
            client.list_tools()
            check("server 通知被收下不串话",
                  [n.get("method") for n in client.notifications]
                  == ["notifications/tools/list_changed"],
                  f"{client.notifications}")
            err_result = client.call_tool("tool_error")
            check("isError=true 是结果不是异常",
                  err_result.get("isError") is True)
            exc = expect_mcp_error(
                "未知工具 → McpError 带 code/server/kind",
                lambda: client.call_tool("nope"),
                kind="rpc", code=-32602)
            check("错误结构化字段完整",
                  exc.server == "fake"
                  and exc.data == {"tool": "nope"}
                  and exc.to_dict()["ok"] is False, f"{exc.to_dict()}")

        # ── 超时：结构化错误 + 进程清理 ───────────────────────
        started = time.monotonic()
        exc = expect_mcp_error(
            "server 不响应 → McpTimeoutError",
            lambda: mcp.discover_tools(server_cfg(script, "slow"),
                                       timeout=0.3),
            kind="timeout")
        elapsed = time.monotonic() - started
        check("超时后进程被清理（不等 server 睡完 30s）",
              isinstance(exc, mcp.McpTimeoutError) and elapsed < 10,
              f"elapsed={elapsed:.1f}s")

        # ── 崩溃 / 握手错误 / 起不来 ──────────────────────────
        exc = expect_mcp_error(
            "server 启动即崩 → transport 错误",
            lambda: mcp.discover_tools(server_cfg(script, "crash")),
            kind="transport")
        check("崩溃错误带 stderr 尾部便于定位",
              "exploded on boot" in str(exc), f"{exc}")
        expect_mcp_error(
            "initialize 返回 error → rpc 错误带 code",
            lambda: mcp.discover_tools(server_cfg(script, "badinit")),
            kind="rpc", code=-32600)
        expect_mcp_error(
            "command 不存在 → transport 错误",
            lambda: mcp.discover_tools(
                {"name": "ghost",
                 "command": str(tmp / "no-such-binary-xyz")}),
            kind="transport")

        # ── 沙箱形状 / 无 bwrap 拒绝 / env 引用展开 ──────────
        from unittest.mock import patch as _patch
        from agent_stack.runtime import sandbox as SB
        if SB.available():
            argv, _env, _cwd, note = mcp._launch(mcp.load_mcp_servers(
                {"mcp_servers": {"x": {
                    "command": sys.executable, "args": ["-c", "pass"],
                    "read_only_paths": [str(tmp)],
                    "allow_network": True}}})["x"])
            backend = SB.backend_name()
            if backend == "bwrap":
                check("MCP bwrap argv 带 clearenv 最小可见",
                      argv[0] == SB.BWRAP and "--clearenv" in argv
                      and "--tmpfs" in argv and "已隔离" in note,
                      f"{argv[:6]} {note}")
                check("allow_network 声明后不带 unshare-net",
                      "--unshare-net" not in argv, f"{argv}")
            elif backend == "seatbelt":
                joined = " ".join(str(a) for a in argv)
                check("MCP Seatbelt argv 清环境并走 sandbox-exec",
                      argv[:2] == ["/usr/bin/env", "-i"]
                      and "/usr/bin/sandbox-exec" in argv
                      and "已隔离" in note, f"{argv[:6]} {note}")
                check("allow_network 声明后 profile 不 deny network",
                      "deny network" not in joined, joined[:300])
            else:
                check("MCP 使用平台原生沙箱且已隔离",
                      bool(argv) and "已隔离" in note,
                      f"{backend} {argv[:4]} {note}")
        expect_mcp_error(
            "sandbox_paths 非字符串数组报错",
            lambda: mcp.load_mcp_servers({"mcp_servers": {"x": {
                "command": "npx", "sandbox_paths": "/data"}}}),
            kind="config")
        expect_mcp_error(
            "allow_network 非布尔报错",
            lambda: mcp.load_mcp_servers({"mcp_servers": {"x": {
                "command": "npx", "allow_network": "yes"}}}),
            kind="config")
        os.environ["MCP_REF_SECRET"] = "ref-value"
        try:
            ref_cfg = server_cfg(script, env={
                "MCP_TEST_MARKER": "${MCP_REF_SECRET}"})
            ref_result = mcp.call_tool(ref_cfg, "echo", {})
            ref_payload = json.loads(ref_result["content"][0]["text"])
            check("env ${VAR} 引用展开后传到 server",
                  ref_payload["marker"] == "ref-value",
                  f"{ref_payload}")
            ref2_cfg = server_cfg(script, env={
                "MCP_TEST_MARKER": "env:MCP_REF_SECRET"})
            ref2 = mcp.call_tool(ref2_cfg, "echo", {})
            check("env env:VAR 引用展开后传到 server",
                  json.loads(ref2["content"][0]["text"])["marker"]
                  == "ref-value")
        finally:
            os.environ.pop("MCP_REF_SECRET", None)
        expect_mcp_error(
            "env 引用宿主变量未设置明确报错（不传字面量）",
            lambda: mcp.call_tool(
                server_cfg(script, env={
                    "MCP_TEST_MARKER": "${MCP_NOPE_UNSET_XYZ}"}),
                "echo", {}),
            kind="config")
        # 无 bwrap：默认拒绝启动；opt-in 才裸跑
        saved_opt = os.environ.pop(mcp.ALLOW_UNSANDBOXED_ENV, None)
        try:
            with _patch.object(SB, "probe",
                               return_value=(False, "测试模拟原生沙箱不可用")):
                expect_mcp_error(
                    "原生沙箱不可用默认拒绝启动 MCP server",
                    lambda: mcp.discover_tools(server_cfg(script)),
                    kind="transport")
                os.environ[mcp.ALLOW_UNSANDBOXED_ENV] = "1"
                bare_tools = mcp.discover_tools(server_cfg(script))
                check("原生沙箱不可用 opt-in 后裸跑可发现工具",
                      [t["name"] for t in bare_tools]
                      == ["echo", "boom"], f"{bare_tools}")
        finally:
            if saved_opt is not None:
                os.environ[mcp.ALLOW_UNSANDBOXED_ENV] = saved_opt

        # ── 工具面权限：分级 / 已发现清单 / allowlist / 审计先行 ──
        check("工具分级：read/write/external/destructive/未知按 write",
              classify_tool("read_file") == "read"
              and classify_tool("write_file") == "write"
              and classify_tool("send_email") == "external"
              and classify_tool("delete_file") == "destructive"
              and classify_tool("frobnicate") == "write"
              and classify_tool("read_file",
                                {"destructiveHint": True}) == "destructive"
              and classify_tool("directory_tree",
                                {"readOnlyHint": True}) == "read")

        def make_surface(*, allowed=None, audit=None, calls=None):
            servers = {"fs": {"name": "fs", "command": "x", "args": [],
                              "env": {}, "timeout_s": 5,
                              "allowed_tools": allowed or []}}

            def discover(cfg):
                return [{"name": "read_file", "description": "读",
                         "inputSchema": {"type": "object"}},
                        {"name": "write_file", "description": "写",
                         "inputSchema": {"type": "object"}},
                        {"name": "delete_file", "description": "删",
                         "inputSchema": {"type": "object"}}]

            def caller(cfg, tool, args):
                if calls is not None:
                    calls.append(tool)
                return {"content": [{"type": "text", "text": tool}],
                        "isError": False}

            return McpToolSurface(servers, audit=audit,
                                  discover=discover, caller=caller)

        calls: list = []
        rows: list = []
        surface = make_surface(audit=rows.append, calls=calls)
        payload = surface.call("mcp__fs__read_file", {"path": "a"})
        check("read 工具默认放行且审计 intent→result 一条账",
              payload["ok"] and payload["audited"]
              and calls == ["read_file"] and len(rows) == 1
              and rows[0]["phase"] == "result" and rows[0]["ok"],
              f"{payload} {rows}")
        payload = surface.call("mcp__fs__write_file", {"path": "a"})
        check("write 工具默认拒绝且不执行",
              not payload["ok"] and payload["risk"] == "write"
              and calls == ["read_file"], f"{payload} {calls}")
        payload = surface.call("mcp__fs__delete_file", {"path": "a"})
        check("destructive 工具默认拒绝且不执行",
              not payload["ok"] and payload["risk"] == "destructive"
              and calls == ["read_file"], f"{payload} {calls}")
        payload = surface.call("mcp__fs__never_discovered", {})
        check("未发现工具 fail-closed 且不执行",
              not payload["ok"] and calls == ["read_file"],
              f"{payload} {calls}")

        calls2: list = []
        allowed_surface = make_surface(allowed=["write_file"],
                                       audit=[].append, calls=calls2)
        payload = allowed_surface.call("mcp__fs__write_file",
                                       {"path": "a"})
        check("allowed_tools 列名后 write 工具放行",
              payload["ok"] and calls2 == ["write_file"],
              f"{payload} {calls2}")
        payload = allowed_surface.call("mcp__fs__delete_file",
                                       {"path": "a"})
        check("allowlist 只放行列名工具，其余仍拒",
              not payload["ok"] and calls2 == ["write_file"],
              f"{payload} {calls2}")

        def broken_audit(record):
            raise OSError("audit disk full")

        calls3: list = []
        unaudited = make_surface(audit=broken_audit, calls=calls3)
        payload = unaudited.call("mcp__fs__read_file", {"path": "a"})
        check("审计 intent 写失败拒绝执行（审计先行）",
              not payload["ok"] and payload["audited"] is False
              and calls3 == [], f"{payload} {calls3}")

        # ── 工作流 B：2026-07-28 stateless 单 endpoint 协商 ─────
        mode, version = mcp._normalize_protocol(
            "new-http", {"protocolVersion": "2026-07-28"})
        check("显式 2026-07-28 归一为 stateless",
              mode == mcp.PROTOCOL_MODE_STATELESS
              and version == mcp.STATELESS_PROTOCOL_VERSION,
              f"{mode} {version}")
        old_mode, old_version = mcp._normalize_protocol(
            "old-http", {"protocol": "legacy"})
        check("legacy 仍归一为 2024-11-05 握手",
              old_mode == mcp.PROTOCOL_MODE_LEGACY
              and old_version == mcp.PROTOCOL_VERSION,
              f"{old_mode} {old_version}")

        stateless_cfg = mcp.load_mcp_servers({"mcp_servers": {
            "new-http": {
                "url": "http://127.0.0.1:9/mcp",
                "protocol": "stateless",
                "headers": {"X-Test": "yes"},
            }}})["new-http"]
        with mcp.McpHttpClient(stateless_cfg) as http_client:
            check("stateless start 不依赖 initialize/session",
                  http_client.protocol_mode
                  == mcp.PROTOCOL_MODE_STATELESS
                  and http_client.protocol_version
                  == mcp.STATELESS_PROTOCOL_VERSION
                  and http_client._meta_enabled is True)
            http_client._session_id = "must-not-send"
            headers = http_client._request_headers(
                rpc_method="tools/call", rpc_name="echo")
            check("每请求协议头、Mcp-Method/Name 且不回带 session",
                  headers["MCP-Protocol-Version"]
                  == mcp.STATELESS_PROTOCOL_VERSION
                  and headers["Mcp-Method"] == "tools/call"
                  and headers["Mcp-Name"] == "echo"
                  and "Mcp-Session-Id" not in headers
                  and headers["X-Test"] == "yes", str(headers))
            meta_params = http_client._request_meta(
                "tools/call", {"name": "echo", "arguments": {}})
            meta = meta_params["_meta"]
            check("每请求 _meta 带规范命名空间键与兼容别名",
                  meta["io.modelcontextprotocol/protocolVersion"]
                  == mcp.STATELESS_PROTOCOL_VERSION
                  and meta["protocolVersion"]
                  == mcp.STATELESS_PROTOCOL_VERSION
                  and isinstance(
                      meta["io.modelcontextprotocol/clientCapabilities"], dict)
                  and meta["clientInfo"]["name"] == "agent-stack",
                  str(meta))

        legacy_http_cfg = mcp.load_mcp_servers({"mcp_servers": {
            "old-http": {
                "url": "http://127.0.0.1:9/mcp",
                "protocol": "legacy",
            }}})["old-http"]
        legacy_client = mcp.McpHttpClient(legacy_http_cfg)
        legacy_client._session_id = "old-session"
        legacy_headers = legacy_client._request_headers(
            rpc_method="tools/list")
        check("legacy 保留 session 头且不注入新版 _meta",
              legacy_headers["MCP-Protocol-Version"]
              == mcp.PROTOCOL_VERSION
              and legacy_headers["Mcp-Session-Id"] == "old-session"
              and legacy_client._meta_enabled is False,
              str(legacy_headers))

        auto_http_cfg = mcp.load_mcp_servers({"mcp_servers": {
            "auto-http": {
                "url": "http://127.0.0.1:9/mcp",
                "protocol": "auto",
            }}})["auto-http"]
        auto_client = mcp.McpHttpClient(auto_http_cfg)
        with _patch.object(auto_client, "_request", return_value={
                "protocolVersion": mcp.STATELESS_PROTOCOL_VERSION,
                "serverInfo": {"name": "new-server", "version": "1"},
                "capabilities": {"tools": {}}}), \
                _patch.object(auto_client, "_notify"):
            auto_client._initialize()
        check("auto 握手协商到 2026-07-28 后切换 stateless",
              auto_client.protocol_mode
              == mcp.PROTOCOL_MODE_STATELESS
              and auto_client.protocol_version
              == mcp.STATELESS_PROTOCOL_VERSION
              and auto_client._meta_enabled is True,
              f"{auto_client.protocol_mode} {auto_client.protocol_version}")
        negotiated_headers = auto_client._request_headers(
            rpc_method="tools/call", rpc_name="echo")
        check("协商后请求头使用新版且不依赖旧 session",
              negotiated_headers["MCP-Protocol-Version"]
              == mcp.STATELESS_PROTOCOL_VERSION
              and "Mcp-Session-Id" not in negotiated_headers,
              str(negotiated_headers))

        print("全部通过")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1
    finally:
        for child in tmp.iterdir():
            child.unlink()
        tmp.rmdir()


if __name__ == "__main__":
    sys.exit(main())
