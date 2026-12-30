#!/usr/bin/env python3
"""agent-session-hook —— CLI 标准 hook 的轻量状态上报器（可独立运行）。

谁调用它
--------
CodeBuddy / Copilot / Codex 的 hook 机制会在 SessionStart、PreToolUse 等事件
发生时执行本脚本，把事件 JSON 从 stdin 递进来（Claude Code Hooks 事实标准；
各 CLI 字段有 snake_case 也有 camelCase）。

它只做三件事：
  1. 读 stdin（有界保留 + 排空管道，最多记 1MB，避免大 tool_input 撑爆或断管）；
  2. 仅在**本会话**由 agent-stack 启动时（`AGENT_STACK_LIVE_LEDGER` 与
     `AGENT_STACK_LIVE_TOKEN` 同时存在）追加一条规范化 JSON 到实时状态账本；
  3. 永远 exit 0、stdout 输出 `{}`（不触发任何权限/拦截决策，不阻塞 CLI）。

安全/隐私：不落 `prompt`、`tool_input`、`tool_response`、`last_assistant_message`
等可能含密钥或长正文的字段；只记事件名、session_id、tool 名、model 等元数据。
任何异常都吞掉并照常输出 `{}` —— 状态上报挂了不能影响 agent 本身。

环境变量：
  AGENT_STACK_LIVE_LEDGER   账本文件绝对路径（会话层注入）
  AGENT_STACK_LIVE_TOKEN    本次运行的随机 token（与 session.start 对账）
  AGENT_STACK_LIVE_KEY      会话槽 key（缺省回退 AGENT_STACK_SESSION_KEY）
  AGENT_STACK_SELF          角色（缺省 "hook"）
  AGENT_STACK_TOPIC         主题名
  AGENT_STACK_HOOK_EVENT    事件名兜底（Copilot 等 payload 不带事件名时由
                            安装器/设置注入；payload 内有事件名则优先）
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime

_EVENT_MAP = {
    "sessionstart": "SessionStart",
    "sessionend": "SessionEnd",
    "userpromptsubmit": "UserPromptSubmit",
    "userpromptsubmitted": "UserPromptSubmit",
    "pretooluse": "PreToolUse",
    "posttooluse": "PostToolUse",
    "posttoolusefailure": "PostToolUseFailure",
    "permissionrequest": "PermissionRequest",
    "notification": "Notification",
    "stop": "Stop",
    "agentstop": "Stop",
    "stopfailure": "ErrorOccurred",
    "subagentstart": "SubagentStart",
    "subagentstop": "SubagentStop",
    "precompact": "PreCompact",
    "erroroccurred": "ErrorOccurred",
}


def _drain_stdin(limit: int = 1024 * 1024) -> bytes:
    """读完整个 stdin（防 CLI 写端 EPIPE），只保留前 limit 字节做解析。"""
    kept = bytearray()
    try:
        stream = sys.stdin.buffer
    except Exception:  # noqa: BLE001  # noqa: swallow（没有 stdin：按空 payload 处理）
        return b""
    while True:
        try:
            chunk = stream.read(65536)
        except Exception:  # noqa: BLE001  # noqa: swallow（stdin 读坏了：用已读到的部分）
            break
        if not chunk:
            break
        if len(kept) < limit:
            kept.extend(chunk[: limit - len(kept)])
    return bytes(kept)


def _norm_event(raw: object) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    key = s.replace("_", "").replace("-", "").lower()
    return _EVENT_MAP.get(key, s[:64])


def _pick(obj: dict, *names: str) -> str:
    for name in names:
        val = obj.get(name)
        if isinstance(val, (str, int, float)) and str(val).strip():
            return str(val).strip()
    return ""


def _canonical_payload(raw: bytes) -> dict:
    try:
        obj = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except Exception:  # noqa: BLE001  # noqa: swallow（坏 JSON：按空对象，事件名仍可从环境兜底）
        obj = {}
    return obj if isinstance(obj, dict) else {}


def main() -> int:
    try:
        raw = _drain_stdin()
        ledger = str(os.environ.get("AGENT_STACK_LIVE_LEDGER") or "").strip()
        token = str(os.environ.get("AGENT_STACK_LIVE_TOKEN") or "").strip()
        if not ledger or not token:
            return 0
        payload = _canonical_payload(raw)
        event = _norm_event(_pick(payload, "hook_event_name", "hookEventName",
                                  "event_name", "eventName", "event")
                            or os.environ.get("AGENT_STACK_HOOK_EVENT"))
        if not event:
            return 0
        rec: dict = {
            "event": event,
            "key": str(os.environ.get("AGENT_STACK_LIVE_KEY")
                       or os.environ.get("AGENT_STACK_SESSION_KEY") or ""),
            "token": token,
            "role": str(os.environ.get("AGENT_STACK_SELF") or "hook"),
            "topic": str(os.environ.get("AGENT_STACK_TOPIC") or ""),
            "ts": time.time(),
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": "hook",
        }
        sid = _pick(payload, "session_id", "sessionId", "sessionID")
        if sid:
            rec["session_id"] = sid[:200]
        tool = _pick(payload, "tool_name", "toolName")
        if tool:
            rec["tool"] = tool[:120]
        model = _pick(payload, "model")
        if model:
            rec["model"] = model[:120]
        try:
            parent = os.path.dirname(ledger)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd = os.open(ledger, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, (json.dumps(rec, ensure_ascii=False,
                                         separators=(",", ":")) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        except Exception:  # noqa: BLE001  # noqa: swallow（写账本失败不影响 CLI 会话）
            pass
    except Exception:  # noqa: BLE001  # noqa: swallow（hook 任何异常都必须静默退出 0）
        pass
    return 0


if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
        except Exception:  # noqa: BLE001  # noqa: swallow（stdout 坏了也无法挽回，直接退出）
            pass
    raise SystemExit(0)
