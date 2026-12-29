#!/usr/bin/env python3
"""批B：交互安全闭环回归。

钉住：原生 tool_calls 过审批（allow/deny）、A2A card 凭据
origin 绑定/https/元数据/重定向、委派总 deadline 与退避、
input-required 可恢复转 gate、inherit_context 外发脱敏、
迟批 allow 原子消费一次、deny 负缓存、needs-human 直达 gate。
真 HTTP 假模型/假 A2A 服务器 + 真 gate 账本，不测替身。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import tool_approval as TA            # noqa: E402
from agent_stack.agents.drivers.api_agent import ApiAgent     # noqa: E402
from agent_stack.agents.drivers.base import RunRequest        # noqa: E402
from agent_stack.flow import a2a_delegate as AD               # noqa: E402
from agent_stack.flow import decision_gate as DG              # noqa: E402
from agent_stack.flow import human_actions as HA              # noqa: E402
from agent_stack.gateways.external import a2a_client as A2A   # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1
    print(f"  ✓ {name}")


# ── 原生 tool_calls 审批 ─────────────────────────────────────

class _NativeHandler(BaseHTTPRequestHandler):
    script: list = []
    bodies: list = []

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        _NativeHandler.bodies.append(
            json.loads(self.rfile.read(length).decode("utf-8")))
        item = (_NativeHandler.script.pop(0)
                if _NativeHandler.script else "DONE")
        if isinstance(item, dict):  # 原生 tool_calls 响应
            message = {"content": None, "tool_calls": [{
                "id": "call-1", "type": "function",
                "function": {"name": item["name"],
                             "arguments": json.dumps(item["args"])}}]}
        else:
            message = {"content": item}
        payload = {"id": "api-1", "model": "m",
                   "choices": [{"message": message}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _resolve_when_pending(life: Path, option: str) -> threading.Thread:
    def run():
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            items = DG.list_gates(life=life)["items"]
            if items:
                DG.resolve_gate(items[0]["gate_id"], option,
                                by="human", life=life)
                return
            time.sleep(0.02)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def test_native_tool_calls(tmp: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _NativeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    old_sink = TA.APPROVAL_SINK
    write_call = {"name": "write_file",
                  "args": {"path": "out.txt", "content": "hello"}}
    try:
        life = tmp / "life-native"
        TA.APPROVAL_SINK = None
        DG.install_tool_approval_sink(life=life, wait_s=15, poll_s=0.02)

        def run(work: Path, call=None):
            _NativeHandler.script = [dict(call or write_call), "DONE"]
            _NativeHandler.bodies = []
            agent = ApiAgent("api", {
                "endpoint": f"http://127.0.0.1:{port}/v1", "model": "m",
                "tools": "files", "timeout_s": 10})
            with patch.dict(os.environ, {TA.ENV: "on"}):
                return agent.run(RunRequest(
                    role="executor", prompt="干活", cwd=work,
                    topic="t1", key="root:u1:e0:executor"))

        work = tmp / "native-deny"
        work.mkdir()
        t = _resolve_when_pending(life, "deny")
        result = run(work)
        t.join(timeout=20)
        check("原生 tool_calls deny 不执行",
              not (work / "out.txt").exists(), str(result.meta))
        check("原生 deny 留痕且只审一次",
              len(result.meta["tool_approvals"]) == 1
              and result.meta["tool_approvals"][0]["decision"] == "deny",
              str(result.meta))
        sent = json.dumps(_NativeHandler.bodies[-1], ensure_ascii=False)
        check("原生 deny 理由回模型", "未获执行前审批" in sent, sent[:300])

        work = tmp / "native-allow"
        work.mkdir()
        t = _resolve_when_pending(life, "allow")
        # 参数与 deny 用例不同：同调用在 deny 负缓存窗内会被直接
        # 拒绝（防刷审批），allow 路径用新调用验证。
        result = run(work, {"name": "write_file", "args": {
            "path": "out.txt", "content": "hello-allow"}})
        t.join(timeout=20)
        check("原生 tool_calls allow 后执行",
              (work / "out.txt").read_text() == "hello-allow")
        check("原生 allow 只建一个 gate",
              len(result.meta["tool_approvals"]) == 1
              and result.meta["tool_approvals"][0]["decision"] == "allow",
              str(result.meta))
    finally:
        TA.APPROVAL_SINK = old_sink
        server.shutdown()
        server.server_close()


# ── A2A origin / 凭据面 ──────────────────────────────────────

def _raises(fn):
    try:
        fn()
    except A2A.A2AClientError as exc:
        return exc
    return None


def test_a2a_origin() -> None:
    src = "https://agent.example.com/.well-known/agent-card.json"
    exc = _raises(lambda: A2A.validate_card(
        {"name": "x", "url": "https://evil.example.net/a2a"},
        source_url=src))
    check("card.url 异 origin 拒绝", exc is not None
          and exc.kind == "bad_url", repr(exc))
    exc = _raises(lambda: A2A.validate_card(
        {"name": "x", "url": "https://agent.example.com/a2a",
         "securitySchemes": {"o": {"type": "oauth2", "flows": {
             "clientCredentials": {
                 "tokenUrl": "https://evil.example.net/token"}}}}},
        source_url=src))
    check("tokenUrl 异 origin 拒绝（secret 不外发）",
          exc is not None and exc.kind == "bad_url", repr(exc))
    exc = _raises(lambda: A2A.validate_card(
        {"name": "x", "url": "http://169.254.169.254/latest/meta-data"}))
    check("元数据地址拒绝", exc is not None and exc.kind == "bad_url",
          repr(exc))
    # 手工构造 card 带来源、url 被改异地：send 前拒绝且零联网
    card = A2A.RemoteCard(name="x", url="https://evil.example.net/a2a",
                          source_url=src)
    exc = _raises(lambda: A2A.send_task(card, "干活"))
    check("send 前 origin 复核拒绝", exc is not None
          and exc.kind == "bad_url", repr(exc))
    # 明文 http 公网带 token：联网前拒绝
    os.environ["A2A_SEC_TOKEN"] = "tok"
    try:
        card = A2A.RemoteCard(name="x", url="http://agent.example.com/a2a")
        exc = _raises(lambda: A2A.send_task(
            card, "干活", token_env="A2A_SEC_TOKEN"))
        check("明文 http 带凭据拒绝", exc is not None
              and exc.kind == "bad_url", repr(exc))
    finally:
        os.environ.pop("A2A_SEC_TOKEN", None)


# ── gate 迟批 / 负缓存 / 并发 claim / needs-human 直达 ───────

def _request(args=None):
    args = args or {"path": "a.txt", "content": "hi"}
    return {"tool": "write_file", "category": "write",
            "reason": "写文件需审批",
            "arguments_summary": TA.summarize_arguments("write_file", args),
            "topic": "t1", "unit_id": "", "key": "root:u1:e0:executor",
            "role": "executor",
            "content_fingerprint": TA.content_fingerprint(
                "write_file", args),
            "dedupe_key": TA._dedupe_key(
                "write_file", args,
                {"topic": "t1", "key": "root:u1:e0:executor"})}


def test_gate_closure(tmp: Path) -> None:
    life = tmp / "life-gate"
    # 超时 → 迟批 allow → 同调用重试消费一次 → 再重试建新 gate
    out = DG.gate_for_tool_approval(_request(), life=life, wait_s=0)
    check("首次超时留 pending", out["decision"] == "timeout", str(out))
    gid = out["gate_id"]
    # needs-human 清单透传 gate_id + allow/deny 动作
    pend = HA.list_pending(life=life)
    item = next(i for i in pend["items"] if i.get("gate_id") == gid)
    check("needs-human 透传 gate_id 与裁决动作",
          "allow" in item["actions"] and "deny" in item["actions"],
          str(item))
    no_opt = HA.resolve(item["id"], life=life)
    check("gate 镜像行无选项 resolve 拒绝（不假收口）",
          not no_opt["ok"] and DG.get_gate(gid, life=life)["status"]
          == "pending", str(no_opt))
    resolved = HA.resolve(item["id"], option="allow", life=life)
    check("needs-human resolve allow 真裁决 gate",
          resolved["ok"] and DG.get_gate(gid, life=life)["status"]
          == "resolved", str(resolved))
    check("裁决后镜像行收口", HA.list_pending(life=life)["count"] == 0)
    out = DG.gate_for_tool_approval(_request(), life=life, wait_s=0)
    check("迟批 allow 被同调用消费", out["decision"] == "allow"
          and out["gate_id"] == gid, str(out))
    out = DG.gate_for_tool_approval(_request(), life=life, wait_s=0)
    check("批准只消费一次，再调用建新 gate",
          out["decision"] == "timeout" and out["gate_id"] != gid,
          str(out))
    # deny 负缓存：裁决 deny 后同调用重试不建新 gate
    DG.resolve_gate(out["gate_id"], "deny", life=life)
    gates_before = len(DG.list_gates(status="", life=life)["items"])
    out2 = DG.gate_for_tool_approval(_request(), life=life, wait_s=0)
    check("deny 负缓存不刷 gate", out2["decision"] == "deny"
          and len(DG.list_gates(status="", life=life)["items"])
          == gates_before, str(out2))
    # 并发 claim：同一 allow 只有一个赢家
    life2 = tmp / "life-claim"
    out = DG.gate_for_tool_approval(_request(), life=life2, wait_s=0)
    DG.resolve_gate(out["gate_id"], "allow", life=life2)
    results: list = []
    threads = [threading.Thread(target=lambda: results.append(
        DG.gate_for_tool_approval(_request(), life=life2, wait_s=0)
        ["decision"])) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    check("并发 claim 只有一个 allow",
          results.count("allow") == 1, str(results))


# ── A2A delegate：脱敏 / 可恢复 / 总 deadline ─────────────────

def test_delegate(tmp: Path) -> None:
    unit = SimpleNamespace(
        unit_id="u1", topic="t1", goal="调研 api_key=sk-secretvalue123",
        spec={"deliverable": "报告 token=abc123secret"},
        inherit_context={"api_key": "sk-live-999",
                         "note": "password=hunter2secret",
                         "root_goal": "做调研"})
    prompt = AD.build_prompt(unit, role="executor")
    check("委派 prompt 脱敏密钥",
          "sk-secretvalue123" not in prompt
          and "sk-live-999" not in prompt
          and "hunter2secret" not in prompt
          and "abc123secret" not in prompt, prompt[:400])
    cfg = AD.DelegateConfig(name="remote", card_url="https://x.example",
                            skill="research", timeout_s=5,
                            poll_attempts=3, poll_interval_s=0.01)
    result = A2A.A2AResult(card_name="remote", task_id="task-9",
                           context_id="ctx-9", state="input-required",
                           text="需要补充数据源范围")
    life = tmp / "life-a2a"
    outcome = AD._recoverable_outcome(
        cfg, unit, result, polls=0,
        stream={"stream_requested": False, "stream_used": False,
                "stream_fallback": "", "stream_events": 0,
                "stream_event_kinds": {}}, life=life)
    check("input-required 可恢复且保留文本/task",
          outcome.recoverable and outcome.text == "需要补充数据源范围"
          and outcome.task_id == "task-9"
          and outcome.error_kind == "input_required", str(outcome))
    check("input-required 建 gate 并镜像 needs-human",
          bool(outcome.gate_id)
          and any(i.get("gate_id") == outcome.gate_id
                  for i in HA.list_pending(life=life)["items"]),
          outcome.gate_id)
    check("总预算有硬上限",
          AD._total_budget_s(AD.DelegateConfig(
              name="x", card_url="https://x", timeout_s=600,
              poll_attempts=120)) <= 1800)
    parsed = AD._parse_one(
        {"name": "x", "card_url": "https://x.example",
         "goal_contains": ["g"], "timeout_s": 99999,
         "total_timeout_s": 99999}, 0)
    check("配置 timeout 钳制", parsed.timeout_s == AD.MAX_TIMEOUT_S
          and parsed.total_timeout_s == AD.MAX_TOTAL_TIMEOUT_S)


def main() -> int:
    test_a2a_origin()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_native_tool_calls(tmp)
        test_gate_closure(tmp)
        test_delegate(tmp)
    print(f"全部通过（{_ok} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
