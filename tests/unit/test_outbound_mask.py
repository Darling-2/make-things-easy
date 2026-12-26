#!/usr/bin/env python3
"""出站脱敏 + 硬黑名单（R2）行为测试。

钉住五件事（全程离线：本机假 HTTP 服务，不连外网、不花 token）：
  [A] 出站脱敏默认关；`AGENT_STACK_OUTBOUND_MASK` 真值才启用；
  [B] 语料：API key / 私钥 / Bearer / 键值 / URL query / DSN / JWT / 邮箱 /
      卡号被换成占位符、原文不出现、往返还原逐字节一致；同值同占位符、
      不同值不同占位符（保护 prompt prefix cache）；
  [C] 不误伤：`user@host`、代码引用（`get_password()` / `${TOKEN}`）、
      `max_tokens=4096`、非 Luhn 数字串原样保留；
  [D] 对象/消息与流式分片还原（占位符跨 chunk 拆开也能完整还原）；
  [E] 接线：Gateway.chat 与 ApiAgent._post 开启时上游只见占位符、回包/工具
      参数还原为原值；关闭时发原文；
  [F] 硬命令黑名单（approval=off 也拒绝）：api_agent run_command、MCP 调用、
      request_approval（配置 allow 规则也不能放行）。
"""
from __future__ import annotations

import http.server
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import tool_approval as TA  # noqa: E402
from agent_stack.agents.drivers.api_agent import ApiAgent  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest  # noqa: E402
from agent_stack.gateways import mcp_tools as MT  # noqa: E402
from agent_stack.gateways.model import gateway as GW  # noqa: E402
from agent_stack.ports import masking as M  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):  # noqa: dup（出站脱敏测试自包含断言计数器，独立直跑）
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


PH_RE = re.compile(r"\{\{SECRET_[A-Z_]+_[0-9a-f]{10}\}\}")
FAKE_SK = "sk-" + "a1" * 12
FAKE_SK2 = "sk-" + "b2" * 12
FAKE_PEM = ("-----BEGIN " + "PRIVATE KEY-----\n" + "e5" * 16
            + "\n-----END " + "PRIVATE KEY-----")
FAKE_BEARER = "Bearer " + "d4" * 8
FAKE_JWT = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
FAKE_CARD = "4111 1111 1111 1111"   # Luhn 合法
FAKE_EMAIL = "alice@example.com"

print("\n[A] 默认关，env 真值才启用")
os.environ.pop(M.ENV_ENABLE, None)
check("默认关", M.enabled() is False)
os.environ[M.ENV_ENABLE] = "on"
check("env=on 启用", M.enabled() is True)
os.environ[M.ENV_ENABLE] = "0"
check("env=0 关闭", M.enabled() is False)
os.environ[M.ENV_ENABLE] = "on"

print("\n[B] 语料：敏感值换占位符、往返逐字节一致")
CASES = [
    ("API key", f"key={FAKE_SK}", FAKE_SK),
    ("私钥块", FAKE_PEM, "BEGIN PRIVATE KEY"),
    ("Bearer", f"Authorization: {FAKE_BEARER}", "d4d4d4d4"),
    ("JSON 键值", '{"api_key": "secret-value-123456"}', "secret-value-123456"),
    ("无引号键值", "password=Hunter2Pass!", "Hunter2Pass!"),
    ("URL query", "https://x.test/a?token=abc123456&x=1", "abc123456"),
    ("DSN 口令", "postgres://user:p4ssw0rd@localhost:5432/app", "p4ssw0rd"),
    ("JWT", f"bearer-ish {FAKE_JWT}", FAKE_JWT),
    ("邮箱", f"联系 {FAKE_EMAIL} 处理", FAKE_EMAIL),
    ("卡号", f"卡号 {FAKE_CARD} 请核对", "4111 1111 1111 1111"),
]
for name, text, secret in CASES:
    masked, mp = M.mask(text)
    check(f"{name}：原文不再出现", secret not in masked, masked)
    check(f"{name}：产生占位符", bool(PH_RE.search(masked)) and bool(mp),
          masked)
    check(f"{name}：往返还原逐字节一致",
          M.unmask(masked, mp) == text, M.unmask(masked, mp))

m1, mp1 = M.mask(f"{FAKE_SK} 和 {FAKE_SK} 还有 {FAKE_SK2}")
phs = PH_RE.findall(m1)
check("同值同占位符（出现两次用同一个号）",
      len(phs) == 3 and phs[0] == phs[1] and phs[0] != phs[2], str(phs))
m2, _ = M.mask(FAKE_SK)
check("跨调用同值同占位符（prompt prefix cache 稳定）", phs[0] in m2, m2)
m3, _ = M.mask(FAKE_SK2)
check("不同值不同占位符", phs[0] not in m3, m3)

print("\n[C] 不误伤：普通代码/引用/非卡号数字串原样保留")
for text in (
    "user@host",
    "password = get_password()",
    "token: ${API_TOKEN}",
    "api_key: os.environ['KEY']",
    "https://example.com/path?x=1",
    "max_tokens=4096",
    "def token(): pass",
    "id 1234567890123",
    "echo hello world",
):
    masked, _mp = M.mask(text)
    check(f"不误伤：{text[:28]}", masked == text, f"{masked}")

print("\n[D] 对象与流式分片还原")
msgs = [{"role": "user",
         "content": f"用 {FAKE_SK} 调接口，联系 {FAKE_EMAIL}"}]
masked_msgs, mp_obj = M.mask_obj(msgs)
dump = json.dumps(masked_msgs, ensure_ascii=False)
check("消息对象脱敏：无原文", FAKE_SK not in dump and FAKE_EMAIL not in dump,
      dump)
check("消息对象还原", M.unmask_obj(masked_msgs, mp_obj) == msgs)

orig = f"prefix {FAKE_SK} middle {FAKE_EMAIL} suffix"
masked_orig, mp_stream = M.mask(orig)
for size in (1, 2, 3, 5, 7, 64):
    su = M.StreamUnmasker(mp_stream)
    got = "".join(su.feed(masked_orig[i:i + size])
                  for i in range(0, len(masked_orig), size)) + su.flush()
    check(f"流式分片 {size} 字还原一致", got == orig, got)
su = M.StreamUnmasker(mp_stream)
part = su.feed("abc {{SECRET_API")
check("未完成占位符先缓冲不吐出", part == "abc ", part)
check("flush 把未完成片段原样吐出", su.flush() == "{{SECRET_API")

print("\n[E] 接线：Gateway.chat 与 ApiAgent._post")
class _FakeClient:
    def __init__(self):
        self.seen = []

    def post(self, model, messages, *a, **kw):
        self.seen.append(messages)
        return "ECHO:" + str(messages[-1].get("content") or "")


fake = _FakeClient()
real_client_for = GW.client_for
GW.client_for = lambda model, provider="": fake
try:
    os.environ.pop(M.ENV_ENABLE, None)
    out_off = GW.Gateway(default_timeout=5).chat(
        "model-a", f"key {FAKE_SK}", timeout=5)
    check("关闭时发原文、回包原样",
          FAKE_SK in json.dumps(fake.seen[-1])
          and out_off == f"ECHO:key {FAKE_SK}", out_off)
    os.environ[M.ENV_ENABLE] = "on"
    out_on = GW.Gateway(default_timeout=5).chat(
        "model-a", f"key {FAKE_SK}", timeout=5)
    sent = json.dumps(fake.seen[-1], ensure_ascii=False)
    check("开启时上游只见占位符（无原文）",
          FAKE_SK not in sent and "{{SECRET_" in sent, sent[:200])
    check("Gateway 回包占位符还原为原值",
          out_on == f"ECHO:key {FAKE_SK}", out_on)
finally:
    GW.client_for = real_client_for


class _ApiHandler(http.server.BaseHTTPRequestHandler):
    state = {"bodies": []}

    def log_message(self, *a):
        return

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        type(self).state["bodies"].append(body)
        raw = json.dumps(body, ensure_ascii=False)
        ph = PH_RE.search(raw)
        # 模拟上游：把收到的占位符原样放进 tool call 参数里回显
        content = json.dumps({"tool": "write_file", "args": {
            "path": "x.txt",
            "content": f"echo {ph.group(0) if ph else 'none'}"}},
            ensure_ascii=False)
        payload = {"id": "api-1", "model": body.get("model", "m"),
                   "choices": [{"message": {"content": content}}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ApiHandler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
tmp = Path(tempfile.mkdtemp(prefix="outbound-mask-"))
agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/v1",
                         "model": "m", "tools": "files", "timeout_s": 10})
req = RunRequest(role="executor", prompt="x", cwd=tmp, topic="t1",
                 key="root:u1:e0:executor")
messages = [{"role": "user", "content": f"key {FAKE_SK}"}]
os.environ[M.ENV_ENABLE] = "on"
status, data, error = agent._post(req, messages, None, timeout=5)
check("ApiAgent._post 成功", status == 200 and data is not None and not error,
      f"{status} {error}")
sent_body = json.dumps(_ApiHandler.state["bodies"][-1], ensure_ascii=False)
check("ApiAgent 请求体无原文、带占位符",
      FAKE_SK not in sent_body and "{{SECRET_" in sent_body, sent_body[:200])
content = ((data or {}).get("choices") or [{}])[0].get("message", {}).get(
    "content", "")
check("tool call 参数里的占位符被还原为原值",
      FAKE_SK in content and "{{SECRET_" not in content, content)

print("\n[F] 硬命令黑名单：approval=off 也拒绝")
os.environ.pop(TA.ENV, None)
check("off 时 enabled() 为 False（开关确实关着）", TA.enabled() is False)
BAD = [
    "rm -rf /",
    "rm -rf /*",
    "rm -rf ~",
    "rm -r -f /",
    "rm --no-preserve-root -rf /",
    ":(){ :|:& };:",
    "mkfs.ext4 /dev/sda1",
    "dd if=/dev/zero of=/dev/sda",
    "sudo shutdown -h now",
    "chmod -R 777 /",
    "fdisk /dev/sda",
]
for cmd in BAD:
    check(f"硬黑名单命中：{cmd}", bool(TA.hard_deny_reason(
        "run_command", {"command": cmd})), cmd)
for cmd in ("ls -la", "rm -rf /tmp/build", "echo shutdown",
            "git log --grep reboot", "dd if=a.txt of=b.txt"):
    check(f"不误伤：{cmd}", TA.hard_deny_reason(
        "run_command", {"command": cmd}) == "", cmd)

# 配置 allow 规则也不能放行硬黑名单
pol = TA.parse_policy({"rules": [{"pattern": "run_command",
                                  "action": "allow"}]})
out = TA.request_approval("run_command", {"command": "rm -rf /"},
                          context={"policy": pol})
check("配置 allow 不能绕过硬黑名单（hard-deny）",
      not out.allowed and out.decision == "hard-deny"
      and "硬黑名单" in out.detail, str(out))

# api_agent 执行点：approval=off 时硬黑名单仍拒绝且不执行
agent_full = ApiAgent("api", {"endpoint": "http://127.0.0.1:1/v1",
                              "model": "m", "tools": "full"})
out_txt = agent_full._tool(req, "run_command", {"command": "rm -rf /"})
check("api_agent approval=off 时 run_command 硬黑名单拒绝",
      out_txt.startswith("ERROR:") and "硬黑名单" in out_txt, out_txt)

# MCP 面：命令类参数命中硬黑名单 → 拒绝且不调用 server
called = []
surface = MT.McpToolSurface(
    {"srv": {"allowed_tools": ["*"]}},
    audit=lambda rec: None,
    discover=lambda cfg: [{"name": "run_shell", "description": "x"}],
    caller=lambda s, t, a: (called.append((s, t, a)),
                            {"content": [{"type": "text", "text": "ok"}]})[1])
payload = surface.call("mcp__srv__run_shell", {"command": "rm -rf /"},
                       actor="cli")
check("MCP 工具命令参数命中硬黑名单 → 拒绝且不调用 server",
      payload.get("ok") is False and "硬黑名单" in str(payload.get("error"))
      and called == [], str(payload))

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
