#!/usr/bin/env python3
"""swarm 复用第十三批：工具执行前审批。

钉住的语义：
  · 策略分类：只读放行，写/执行/外发/未知需审批，写动词压过读动词；
  · 开关 AGENT_STACK_TOOL_APPROVAL 默认关，关时 api_agent 写工具
    照常执行、meta 不加键（行为与接线前一致）；
  · 开时审批走 decision gate permission 分级：allow 才执行，
    deny/timeout 不执行且理由回给模型，gate 账本留痕；
  · sink 未安装/故障 fail-closed 不执行；批准只对这一次调用，
    timeout 后重试同一调用复用 pending gate；
  · 参数摘要脱敏，密钥形状不进 gate 问题。
真 gate 账本（临时 life 目录）+ 真 HTTP 假模型，裁决由线程在
等待期 resolve——不测替身。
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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import tool_approval as TA            # noqa: E402
from agent_stack.agents.drivers.api_agent import ApiAgent     # noqa: E402
from agent_stack.agents.drivers.base import RunRequest        # noqa: E402
from agent_stack.flow import decision_gate as DG              # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


# ── 策略分类与摘要 ───────────────────────────────────────────────────

def test_classify() -> None:
    cases = [
        ("read_file", False), ("list_dir", False),
        ("write_file", True), ("run_command", True),
        ("mcp__github__create_issue", True),
        ("mcp__github__search_issues", False),
        ("mcp__github__get_issue", False),
        ("mcp__x__frobnicate", True),          # 未知 MCP fail-closed
        ("delete_thing", True), ("get_status", False),
        ("search_and_send", True),             # 写动词压过读动词
        ("frobnicate", True),                  # 未知工具需审批
    ]
    for tool, needs in cases:
        risk = TA.classify_tool(tool)
        check(f"分类 {tool}", risk.needs_approval is needs, str(risk))
    check("write_file 类别", TA.classify_tool("write_file").category
          == TA.WRITE)
    check("run_command 类别", TA.classify_tool("run_command").category
          == TA.EXECUTE)
    check("MCP 写类别外发",
          TA.classify_tool("mcp__github__create_issue").category
          == TA.EXTERNAL)
    secret = "sk-" + "a1" * 16
    summary = TA.summarize_arguments(
        "run_command", {"command": f"echo {secret}"})
    check("命令摘要脱敏", secret not in summary
          and "[REDACTED]" in summary, summary)
    summary = TA.summarize_arguments(
        "write_file", {"path": "a.txt", "content": secret + "x" * 500})
    check("写摘要不带整文件/密钥", secret not in summary
          and "bytes=" in summary and len(summary) <= 800, summary)


def test_request_approval_sink_states() -> None:
    old = TA.APPROVAL_SINK
    try:
        TA.APPROVAL_SINK = None
        out = TA.request_approval("read_file", {"path": "a"})
        check("只读无 sink 也放行", out.allowed
              and out.decision == "read-only", str(out))
        out = TA.request_approval("write_file", {"path": "a"})
        check("需审批无 sink fail-closed", not out.allowed
              and out.decision == "unavailable", str(out))

        def boom(request):
            raise RuntimeError("账本坏了")
        TA.APPROVAL_SINK = boom
        out = TA.request_approval("run_command", {"command": "ls"})
        check("sink 故障 fail-closed", not out.allowed
              and out.decision == "error", str(out))
        TA.APPROVAL_SINK = lambda request: {"decision": "maybe"}
        out = TA.request_approval("run_command", {"command": "ls"})
        check("未知 decision fail-closed", not out.allowed
              and out.decision == "error", str(out))
        TA.APPROVAL_SINK = lambda request: {
            "decision": "allow", "gate_id": "gate_x"}
        out = TA.request_approval("write_file", {"path": "a"})
        check("allow 放行带 gate_id", out.allowed
              and out.gate_id == "gate_x", str(out))
    finally:
        TA.APPROVAL_SINK = old


# ── 真 gate 裁决面 ───────────────────────────────────────────────────

def _request(tool="write_file", args=None, topic="t1", key="root:u1:e0:executor"):
    return {"tool": tool, "category": "write", "reason": "写文件需审批",
            "arguments_summary": TA.summarize_arguments(tool, args or {}),
            "topic": topic, "unit_id": "", "key": key,
            "role": "executor",
            "content_fingerprint": TA.content_fingerprint(tool, args or {}),
            "dedupe_key": TA._dedupe_key(tool, args or {},
                                         {"topic": topic, "key": key})}


def _resolve_when_pending(life: Path, option: str) -> threading.Thread:
    # 不用固定 sleep 猜调用方进度（负载下竞态）：轮询到 pending
    # 出现即裁决；裁决先于调用方进入等待也成立（复用已裁决 gate）。
    # 注意：resolve_gate 业务拒绝时返回 {"ok": False, "why": ...}（不抛异常），
    # 不能因为"调用了它"就退出线程；失败原因/异常记录进 t.errors 供断言回显。
    errs: list[str] = []

    def run():
        saw_pending = False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                items = DG.list_gates(life=life)["items"]
                if items:
                    saw_pending = True
                    r = DG.resolve_gate(items[0]["gate_id"], option,
                                        by="human", life=life)
                    if isinstance(r, dict) and r.get("ok"):
                        return
                    errs.append(str((r or {}).get("why") or r)[:200])
                elif saw_pending:
                    return  # pending 已清空（上次裁决已生效）
            except Exception as exc:  # noqa: BLE001（并发瞬态重试，但留证据）
                errs.append(f"{type(exc).__name__}: {exc}"[:200])
            time.sleep(0.02)
        errs.append("resolver deadline (20s) exhausted")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.errors = errs
    return t


def test_gate_sink(tmp: Path) -> None:
    life = tmp / "life"
    # timeout：wait=0 立即到期，不执行侧结论，gate 留 pending
    out = DG.gate_for_tool_approval(
        _request(args={"path": "a.txt", "content": "hi"}),
        life=life, wait_s=0)
    check("超时结论", out["decision"] == "timeout"
          and out["gate_id"], str(out))
    gates = DG.list_gates(life=life)["items"]
    check("超时 gate 留 pending 且 permission 分级",
          len(gates) == 1 and gates[0]["kind"] == "permission"
          and gates[0]["external"]["source"] == "tool_approval",
          str(gates))
    check("gate 绑定 unit（key 解析）", gates[0]["unit_id"] == "u1",
          str(gates[0]))
    check("gate 账本记录被审对象内容指纹",
          gates[0]["external"].get("content_fingerprint")
          == TA.content_fingerprint("write_file",
                                    {"path": "a.txt", "content": "hi"}),
          str(gates[0].get("external")))
    # 重试同一调用复用 pending gate，裁决 allow 后放行。
    # 竞态防护：若裁决线程在主线程 create_gate(dedupe_key) 之前就把 G1 裁成
    # resolved，dedupe（只复用 status=='pending'）会新建 G2 而裁决线程已退出，
    # G2 必超时。故裁决线程先等 attached 事件（主线程首次 get_gate 即已进入
    # 等待循环、已确定复用 G1）再动手，时序完全确定。
    attached = threading.Event()
    orig_get_gate = DG.get_gate

    def _wrapped_get_gate(gid, **kw):
        row = orig_get_gate(gid, **kw)
        attached.set()
        return row

    # 直接用 Event 包装 _resolve_when_pending 的底层逻辑：先等 attached 再启动
    def _synced_resolver(life_p: Path, opt: str) -> threading.Thread:
        errs: list[str] = []

        def _run():
            if not attached.wait(timeout=10):
                errs.append("attached timeout (10s)")
                return
            inner = _resolve_when_pending(life_p, opt)
            inner.join(timeout=20)
            errs.extend(getattr(inner, "errors", [])[-5:])

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.errors = errs
        return t

    with patch.object(DG, "get_gate", side_effect=_wrapped_get_gate):
        t = _synced_resolver(life, "allow")
        out = DG.gate_for_tool_approval(
            _request(args={"path": "a.txt", "content": "hi"}),
            life=life, wait_s=15, poll_s=0.02)
        t.join(timeout=20)
    check("裁决线程已结束", not t.is_alive())
    check("重试复用 gate 且 allow 放行",
          out["decision"] == "allow"
          and out["gate_id"] == gates[0]["gate_id"]
          and out.get("content_fingerprint")
          == TA.content_fingerprint("write_file",
                                    {"path": "a.txt", "content": "hi"}),
          f"{out} resolver_errs={t.errors[-5:]}")
    check("裁决后无 pending", DG.list_gates(life=life)["count"] == 0)
    # 批准不 blanket：同一调用再来建新 gate，deny 不执行
    t = _resolve_when_pending(life, "deny")
    out = DG.gate_for_tool_approval(
        _request(args={"path": "a.txt", "content": "hi"}),
        life=life, wait_s=15, poll_s=0.02)
    t.join(timeout=20)
    check("裁决线程已结束", not t.is_alive())
    check("再调用重新审批且 deny", out["decision"] == "deny"
          and out["gate_id"] != gates[0]["gate_id"],
          f"{out} resolver_errs={t.errors[-5:]}")
    audit = (life / "human-actions.jsonl").read_text(encoding="utf-8")
    check("审计账本留痕", "gate_create" in audit
          and "gate_resolve" in audit, audit[:200])
    # 审批绑定内容指纹：复用到旧 gate 但被审对象已变 → 拒绝并要重新审批
    life_fp = tmp / "life-fp"
    req_a = _request(args={"path": "a.txt", "content": "hi"})
    out_a = DG.gate_for_tool_approval(req_a, life=life_fp, wait_s=0)
    check("首次建 gate timeout", out_a["decision"] == "timeout", str(out_a))
    req_b = dict(req_a)
    req_b["content_fingerprint"] = TA.content_fingerprint(
        "write_file", {"path": "a.txt", "content": "CHANGED"})
    out_b = DG.gate_for_tool_approval(req_b, life=life_fp, wait_s=0)
    check("同 dedupe_key 但对象指纹变了 → 拒绝并要求重新审批",
          out_b["decision"] == "deny" and "指纹" in out_b.get("detail", "")
          and out_b.get("gate_id") == out_a.get("gate_id"), str(out_b))


# ── api_agent 全链 ───────────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    script: list[str] = []
    bodies: list[dict] = []

    def log_message(self, fmt, *args):  # noqa: N802
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        _Handler.bodies.append(body)
        content = _Handler.script.pop(0) if _Handler.script else "DONE"
        payload = {"id": "api-1", "model": "m",
                   "choices": [{"message": {"content": content}}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _run_agent(port: int, cwd: Path, script: list[str],
               opts: dict | None = None):
    _Handler.script = list(script)
    _Handler.bodies = []
    agent = ApiAgent("api", {"endpoint": f"http://127.0.0.1:{port}/v1",
                            "model": "m", "tools": "files",
                            "timeout_s": 10, **(opts or {})})
    return agent.run(RunRequest(
        role="executor", prompt="干活", cwd=cwd, topic="t1",
        key="root:u1:e0:executor"))


_WRITE = json.dumps({"tool": "write_file",
                     "args": {"path": "out.txt", "content": "hello"}})
_READ = json.dumps({"tool": "read_file", "args": {"path": "seed.txt"}})


def test_api_agent(tmp: Path) -> None:
    server, port = _serve()
    old_sink = TA.APPROVAL_SINK
    try:
        # 关（默认）：写工具照常执行，meta 不加审批键
        work = tmp / "off"
        work.mkdir()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(TA.ENV, None)
            result = _run_agent(port, work, [_WRITE, "DONE"])
        check("关时写执行", (work / "out.txt").read_text() == "hello")
        check("关时 meta 无审批键", "tool_approvals" not in result.meta,
              str(result.meta))

        life = tmp / "life2"
        TA.APPROVAL_SINK = None
        check("安装 sink", DG.install_tool_approval_sink(
            life=life, wait_s=15, poll_s=0.02))
        check("重复安装幂等", DG.install_tool_approval_sink(life=life))

        # 开 + 只读：放行不建 gate
        work = tmp / "read"
        work.mkdir()
        (work / "seed.txt").write_text("seed", encoding="utf-8")
        with patch.dict(os.environ, {TA.ENV: "on"}):
            result = _run_agent(port, work, [_READ, "DONE"])
        check("开时只读放行", result.rc == 0
              and result.meta["tool_approvals"][0]["decision"]
              == "read-only", str(result.meta))
        check("只读不建 gate", DG.list_gates(life=life)["count"] == 0)

        # 开 + 写 + allow：等裁决后执行
        work = tmp / "allow"
        work.mkdir()
        t = _resolve_when_pending(life, "allow")
        with patch.dict(os.environ, {TA.ENV: "on"}):
            result = _run_agent(port, work, [_WRITE, "DONE"])
        t.join(timeout=20)
        check("裁决线程已结束", not t.is_alive())
        check("allow 后写执行", (work / "out.txt").read_text() == "hello")
        check("meta 留痕 allow",
              result.meta["tool_approvals"][0]["decision"] == "allow"
              and result.meta["tool_approvals"][0]["gate_id"],
              str(result.meta))

        # 开 + 写 + deny：不执行，理由回给模型
        work = tmp / "deny"
        work.mkdir()
        t = _resolve_when_pending(life, "deny")
        with patch.dict(os.environ, {TA.ENV: "on"}):
            result = _run_agent(port, work, [_WRITE, "DONE 换路"])
        t.join(timeout=20)
        check("裁决线程已结束", not t.is_alive())
        check("deny 不执行", not (work / "out.txt").exists())
        sent = json.dumps(_Handler.bodies[-1], ensure_ascii=False)
        check("deny 理由回模型", "未获执行前审批" in sent
              and "deny" in sent, sent[:300])

        # opts 显式关压过环境开
        work = tmp / "optoff"
        work.mkdir()
        with patch.dict(os.environ, {TA.ENV: "on"}):
            result = _run_agent(port, work, [_WRITE, "DONE"],
                                opts={"tool_approval": False})
        check("opts 关压过环境开", (work / "out.txt").exists()
              and "tool_approvals" not in result.meta, str(result.meta))
    finally:
        TA.APPROVAL_SINK = old_sink
        server.shutdown()
        server.server_close()


def test_api_agent_timeout_and_no_sink(tmp: Path) -> None:
    server, port = _serve()
    old_sink = TA.APPROVAL_SINK
    try:
        # 开 + sink 未安装：fail-closed 不执行
        TA.APPROVAL_SINK = None
        work = tmp / "nosink"
        work.mkdir()
        with patch.dict(os.environ, {TA.ENV: "on"}):
            result = _run_agent(port, work, [_WRITE, "DONE"])
        check("无 sink 不执行", not (work / "out.txt").exists()
              and result.meta["tool_approvals"][0]["decision"]
              == "unavailable", str(result.meta))
        # 开 + 超时：不执行，gate 留 pending
        life = tmp / "life3"
        DG.install_tool_approval_sink(life=life, wait_s=0.05,
                                      poll_s=0.01)
        work = tmp / "timeout"
        work.mkdir()
        with patch.dict(os.environ, {TA.ENV: "on"}):
            result = _run_agent(port, work, [_WRITE, "DONE"])
        check("超时不执行", not (work / "out.txt").exists()
              and result.meta["tool_approvals"][0]["decision"]
              == "timeout", str(result.meta))
        check("超时 gate 留 pending",
              DG.list_gates(life=life)["count"] == 1)
    finally:
        TA.APPROVAL_SINK = old_sink
        server.shutdown()
        server.server_close()


def main() -> int:
    test_classify()
    test_request_approval_sink_states()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_gate_sink(tmp)
        test_api_agent(tmp)
        test_api_agent_timeout_and_no_sink(tmp)
    print(f"全部通过（{_ok} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
