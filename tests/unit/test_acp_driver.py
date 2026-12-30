#!/usr/bin/env python3
"""ACP 驱动契约：结构化会话、permission 审批、续跑与失败语义。

fake ACP server 只证明协议形状（initialize/session/prompt/update/
request_permission/cancel），不证明真实 Claude/Codex adapter 联调。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import drivers as DRIVERS  # noqa: E402
from agent_stack.agents import manifests as MANIFESTS  # noqa: E402
from agent_stack.agents import registry as REGISTRY  # noqa: E402
from agent_stack.agents import tool_approval as TA  # noqa: E402
from agent_stack.agents.drivers.acp import (  # noqa: E402
    PRESETS, AcpDriver, resolve_argv)
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402

FAKE = r'''
import json, os, sys, time
mode = os.environ.get("FAKE_ACP_MODE", "happy")
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()
def update(u):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": "sess-1", "update": u}})
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        caps = {} if mode == "no_load" else {"loadSession": True}
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": 1, "agentCapabilities": caps,
            "agentInfo": {"name": "fake-acp", "version": "0.1"}}})
    elif method == "session/new":
        result = {"sessionId": "sess-1"}
        if mode == "config_model":
            result["configOptions"] = [
                {"id": "model", "category": "model", "type": "select",
                 "currentValue": "m0",
                 "options": [{"value": "m1", "name": "M1"}]}]
        send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
    elif method == "session/set_config_option":
        assert mode == "config_model", mode
        assert msg["params"]["configId"] == "model", msg
        assert msg["params"]["value"] == "m1", msg
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
    elif method == "session/load":
        if mode == "load_fail":
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {
                "code": -32000, "message": "session gone"}})
        else:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
    elif method == "session/set_model":
        if mode == "model_fail":
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {
                "code": -32602, "message": "unknown model"}})
        else:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
    elif method == "session/cancel":
        pass
    elif method == "session/prompt":
        if mode == "slow":
            time.sleep(30)
            continue
        if mode == "fs_request":
            send({"jsonrpc": "2.0", "id": 98,
                  "method": "fs/read_text_file",
                  "params": {"path": "/etc/passwd"}})
            reply = json.loads(sys.stdin.readline())
            assert reply["error"]["code"] == -32601, reply
        update({"sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": "thinking"}})
        update({"sessionUpdate": "tool_call", "toolCallId": "t1",
                "title": "Write file", "kind": "edit",
                "status": "in_progress",
                "locations": [{"path": "out.txt"}]})
        if mode in ("permission", "hard_deny", "read_tool"):
            raw = ({"command": "rm -rf /"} if mode == "hard_deny"
                   else {"path": "out.txt", "content": "x"})
            title = "run_command" if mode == "hard_deny" else (
                "read_file" if mode == "read_tool" else "write_file")
            send({"jsonrpc": "2.0", "id": 99,
                  "method": "session/request_permission",
                  "params": {"sessionId": "sess-1",
                             "toolCall": {"toolCallId": "t1",
                                          "title": title,
                                          "rawInput": raw},
                             "options": [
                                 {"optionId": "once", "name": "Allow once",
                                  "kind": "allow_once"},
                                 {"optionId": "always", "name": "Always",
                                  "kind": "allow_always"},
                                 {"optionId": "no", "name": "Reject",
                                  "kind": "reject_once"}]}})
            reply = json.loads(sys.stdin.readline())
            outcome = reply["result"]["outcome"]
            text = "permission=" + str(outcome.get("optionId")
                                       or outcome["outcome"])
        else:
            text = "DONE acp"
        if mode == "many_chunks":
            for i in range(300):
                update({"sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"c{i};"}})
            text = ""
        update({"sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text}})
        update({"sessionUpdate": "usage_update", "used": 1234,
                "size": 200000})
        stop = "refusal" if mode == "refusal" else "end_turn"
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "stopReason": stop,
            "usage": {"inputTokens": 10, "outputTokens": 5}}})
'''


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        raise AssertionError(f"{name} {detail}".strip() or name)


def _driver(tmp: Path, mode: str = "happy", **opts) -> AcpDriver:
    script = tmp / "fake_acp.py"
    script.write_text(FAKE, encoding="utf-8")
    os.environ["FAKE_ACP_MODE"] = mode
    return AcpDriver("fake", {
        "command": [sys.executable, str(script)],
        "env_names": ["FAKE_ACP_MODE"], "sandbox": False, **opts})


def _run(tmp: Path, mode: str = "happy", **kw):
    opts = kw.pop("opts", {})
    return _driver(tmp, mode, **opts).run(RunRequest(
        role="executor", prompt="do it", cwd=tmp, timeout=10, **kw))


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)

            res = _run(tmp)
            check("happy rc", res.rc == 0, res.error)
            check("happy out", res.out == "DONE acp", res.out)
            check("session id", res.session_id == "sess-1")
            check("usage 明报才入账",
                  (res.input_tokens, res.output_tokens) == (10, 5))
            check("context used 只进 meta",
                  res.meta["context_used"] == 1234)
            check("tool call 事件回收",
                  res.meta["tool_calls"][0]["kind"] == "edit")
            check("files 来自 locations", res.files == ["out.txt"])

            res = _run(tmp, "refusal")
            check("refusal 不算完成", res.rc == 1 and "refusal" in res.error)

            # permission 默认 ask：sink 未装时写工具 fail-closed 拒绝
            old_sink = TA.APPROVAL_SINK
            TA.APPROVAL_SINK = None
            try:
                res = _run(tmp, "permission")
                check("ask 无 sink 拒绝", res.out == "permission=no", res.out)
                check("拒绝留痕",
                      res.meta["permission_decisions"][0]["decision"]
                      == "unavailable")
                res = _run(tmp, "read_tool")
                check("只读工具放行", res.out == "permission=once", res.out)
                # gate 裁决 allow 也只选 allow_once，永不 allow_always
                TA.APPROVAL_SINK = lambda req: {"decision": "allow",
                                                "gate_id": "g1"}
                res = _run(tmp, "permission")
                check("gate allow 选 once", res.out == "permission=once",
                      res.out)
            finally:
                TA.APPROVAL_SINK = old_sink

            # permission_mode=allow 仍受硬黑名单约束
            res = _run(tmp, "hard_deny", opts={"permission_mode": "allow"})
            check("硬黑名单拒绝", res.out == "permission=no", res.out)
            check("硬黑名单留痕",
                  res.meta["permission_decisions"][0]["decision"]
                  == "hard-deny")
            res = _run(tmp, "permission", opts={"permission_mode": "allow"})
            check("allow 模式放行 once", res.out == "permission=once")

            # fs 反向能力未声明：拒绝并留痕，不成为沙箱绕过通道
            res = _run(tmp, "fs_request")
            check("fs 请求被拒", res.rc == 0
                  and res.meta["rejected_client_methods"]
                  == ["fs/read_text_file"], str(res.meta))

            # 续跑：load 成功标 resumed；load 失败不静默新开
            res = _run(tmp, resume="sess-1")
            check("load 续跑", res.rc == 0 and res.meta["resumed"] is True)
            res = _run(tmp, "load_fail", resume="sess-1")
            check("load 失败如实失败", res.rc == 1
                  and "session/load" in res.error, res.error)
            res = _run(tmp, "load_fail", resume="sess-1",
                       opts={"resume_fallback_new": True})
            check("显式降级新开并标注", res.rc == 0
                  and res.meta["resume_degraded"]
                  == "load_failed_new_session")
            res = _run(tmp, "no_load", resume="sess-1")
            check("无 loadSession 拒绝假续跑", res.rc == 1
                  and "loadSession" in res.error, res.error)

            # 输出 chunk 不受诊断事件上限截断（>200 chunk 全保留）
            res = _run(tmp, "many_chunks")
            check("300 chunk 输出完整", res.rc == 0
                  and res.out.startswith("c0;c1;")
                  and res.out.endswith("c299;"), res.out[-40:])

            # 模型优先走 set_config_option(category=model)，不碰 legacy
            res = _run(tmp, "config_model", model="m1")
            check("config_option 设模型", res.rc == 0
                  and res.meta.get("model_set") == "m1"
                  and res.meta.get("model_set_via") == "config_option",
                  str(res.meta))

            # 模型没设上显形，不假装用了指定模型
            res = _run(tmp, "model_fail", model="nope-1")
            check("model_set_failed 显形",
                  "model_set_failed" in res.meta, str(res.meta))

            # 超时：rc=124 且进程被收尸（run 返回即证明未挂死）
            res = _driver(tmp, "slow").run(RunRequest(
                role="executor", prompt="x", cwd=tmp, timeout=1))
            check("超时 rc124", res.rc == 124, res.error)

            # 命令不存在：明确报错 + install hint，不自动安装
            res = AcpDriver("claude", {"sandbox": False}).run(RunRequest(
                role="executor", prompt="x", cwd=tmp, timeout=5)) \
                if not __import__("shutil").which("acp-extension-claude") \
                else None
            if res is not None:
                check("adapter 缺失报错", res.rc == 1
                      and "acp-extension-claude" in res.error, res.error)

            # 预设与 manifest/registry 接线
            check("claude 预设", resolve_argv("claude", {})
                  == ["acp-extension-claude"])
            check("codex 预设", resolve_argv("codex", {}) == ["codex-acp"])
            check("未知 agent 名即二进制",
                  resolve_argv("newagent", {}) == ["newagent"])
            check("预设表含 agy", "agy" in PRESETS)
            m = MANIFESTS.manifest_for("claude")
            check("manifest acp 字段",
                  m["acp_command"] == "acp-extension-claude")
            found = REGISTRY.discover(which=lambda c: "/bin/" + c
                                      if c in ("claude",
                                               "acp-extension-claude")
                                      else None)
            check("discover 报 acp 协议",
                  found and found[0]["protocols"] == ["cli", "acp"]
                  and found[0]["discovery_state"] == "installed",
                  str(found))
            merged = REGISTRY.merge_configured(
                [], {"x": {"type": "acp", "command": "missing-acp-bin"}})
            check("configured acp 不可用如实标",
                  merged[0]["available"] is False
                  and merged[0]["discovery_state"] == "not_installed")
            drv = DRIVERS.build_named("claude", {"type": "acp"})
            check("build_named acp", isinstance(
                getattr(drv, "inner", drv), AcpDriver))
            try:
                DRIVERS.build_named("x", {"type": "acp",
                                          "permission_mode": "yolo"})
                check("坏 permission_mode 拒绝", False)
            except DRIVERS.DriverConfigError:
                pass
        print("全部通过")
        return 0
    except AssertionError as exc:
        print(f"✗ {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
