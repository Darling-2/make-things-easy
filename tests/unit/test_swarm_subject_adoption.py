#!/usr/bin/env python3
"""swarm 第十六批：主体构造器统一手拼标注。

三处标注生产方改走 gateways/message/flows 构造器：
  * quad_runner 的 a2a producer（flow→gateways 向下合法）；
  * triggers 的 submitted_by（gateways 同层）；
  * decision_gate 的 asked_by（flow→gateways 向下合法）。
钉住的语义：
  * 合法实例名标注与手拼逐字节一致（账本/幂等/审计口径不变）；
  * 拼不出合法主体的名字不再产出矩阵认不出的标注：触发源配置期
    TriggerError、工具审批 error fail-closed、远端 card 名非法回退
    本地 delegate 名并留痕、两者都非法 QuadInfra 明确报错；
  * request_id 等幂等键不是主体标注，不在本批改动面。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import decision_gate as DG             # noqa: E402
from agent_stack.flow import quad_runner as QR               # noqa: E402
from agent_stack.gateways.external import triggers as TR     # noqa: E402
from agent_stack.gateways.message import flows as F          # noqa: E402
from agent_stack.store.quad import QuadStore                 # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for      # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1
    print(f"  ✓ {name}")


print("\n[A] triggers submitted_by 走 trigger_subject")
cfg = TR.TriggerConfig(name="ci", kind=TR.WEBHOOK, allow_unsigned=True)
req = TR.normalize_webhook(cfg, {"id": "e1", "title": "跑一次巡检任务"})
check("submitted_by 逐字节不变", req.submitted_by == "trigger:ci",
      req.submitted_by)
check("request_id 幂等键不变", req.request_id == "trigger:ci:e1",
      req.request_id)
long_cfg = TR.TriggerConfig(name="n" * 250, kind=TR.WEBHOOK, allow_unsigned=True)
long_req = TR.normalize_webhook(long_cfg, {"id": "e2",
                                           "title": "长名字触发任务"})
check("submitted_by 200 字截断口径不变",
      long_req.submitted_by == ("trigger:" + "n" * 250)[:200]
      and len(long_req.submitted_by) == 200, long_req.submitted_by)
for bad in ("my trigger", "a:b", "@ci", "ci>root", " ci", "ci "):
    try:
        TR.TriggerConfig(name=bad, kind=TR.WEBHOOK, allow_unsigned=True)
        check(f"非法触发源名配置期拒绝：{bad!r}", False)
    except TR.TriggerError:
        check(f"非法触发源名配置期拒绝：{bad!r}", True)

print("\n[B] decision_gate asked_by 走 tool_approval_subject")
with tempfile.TemporaryDirectory() as td:
    life = Path(td) / "life"
    out = DG.gate_for_tool_approval(
        {"tool": "write_file", "category": "write",
         "arguments_summary": "path=a.txt", "topic": "t1",
         "unit_id": "u1", "role": "executor"},
        life=life, wait_s=0)
    gates = DG.list_gates(life=life)["items"]
    check("asked_by 逐字节不变",
          out["decision"] == "timeout" and len(gates) == 1
          and gates[0]["asked_by"] == "tool-approval:executor",
          str(gates))
    out = DG.gate_for_tool_approval(
        {"tool": "write_file", "category": "write",
         "arguments_summary": "path=b.txt", "topic": "t1",
         "unit_id": "u1"},
        life=life, wait_s=0)
    asked = sorted(g["asked_by"]
                   for g in DG.list_gates(life=life)["items"])
    check("role 缺省 agent 逐字节不变",
          asked == ["tool-approval:agent", "tool-approval:executor"],
          str(asked))
    before = DG.list_gates(life=life)["count"]
    out = DG.gate_for_tool_approval(
        {"tool": "write_file", "category": "write",
         "arguments_summary": "path=c.txt", "topic": "t1",
         "unit_id": "u1", "role": "bad role"},
        life=life, wait_s=0)
    check("非法 role error fail-closed 且不建 gate",
          out["decision"] == "error" and not out["gate_id"]
          and DG.list_gates(life=life)["count"] == before, str(out))

print("\n[C] quad_runner producer 走 a2a_subject（远端名非法回退）")
CARD_NAME = {"name": "Remote Scout"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({
            "name": CARD_NAME["name"], "description": "远端侦察",
            "url": f"http://127.0.0.1:{self.server.server_port}/a2a",
            "capabilities": {"streaming": False},
            "skills": [{"id": "research", "name": "调研"}]})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        json.loads(raw.decode())
        self._send({"jsonrpc": "2.0", "id": "1", "result": {
            "kind": "task", "id": "task-1", "contextId": "ctx-1",
            "status": {"state": "completed"},
            "artifacts": [{"parts": [{"kind": "text",
                                      "text": "远端调研结论"}]}]}})


def make_ctx(home: Path, topic: str, seen: dict):
    store = TopicStore(root=home / "topics")
    store.create(topic, "外部调研根目标", tag_for("human"))
    store.ensure_workspace(topic)
    store.set_phase(topic, "received", engine_version="quad_step_v1",
                    unit_id="root", root_topic_id="root")
    qs = QuadStore(store, topic)
    qs.init_root("root", "做一次外部调研并给出结论", {"root_goal": "x"})
    qs.transition("root", "MICRO_PLANNING")
    unit = qs.transition("root", "EXECUTING")
    node = home / "topics" / topic / "nodes" / "root"
    node.mkdir(parents=True, exist_ok=True)
    (node / "phase1_plan.json").write_text(json.dumps({"tasks": [
        {"id": "t1", "kind": "executor", "goal": "外部调研子任务"}]}),
        encoding="utf-8")

    def checker(material, **kw):
        seen["kw"] = kw
        return {"verdict": "pass", "confidence": 0.9,
                "evidence_coverage": 0.9, "reasons": []}

    ctx = QR.QuadContext(
        topics=store, topic=topic, root_id="root",
        llm=lambda *a, **k: {},
        session=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("委派路径不应起本地会话")),
        checker=checker)
    return qs, ctx, unit, node


def write_config(home: Path, port: int, name: str) -> Path:
    path = home / "a2a-delegates.json"
    path.write_text(json.dumps({"delegates": [{
        "name": name, "card_url": f"http://127.0.0.1:{port}",
        "skill": "research", "goal_contains": ["外部调研"],
        "on_failure": "fail", "timeout_s": 5,
        "poll_attempts": 3, "poll_interval_s": 0}]}),
        encoding="utf-8")
    return path


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory() as td:
    home = Path(td)
    (home / "life").mkdir(parents=True)
    env = {"AGENT_STACK_HOME": str(home),
           "AGENT_STACK_TOPICS": str(home / "topics"),
           "AGENT_STACK_LIFE_DIR": str(home / "life"),
           "AGENT_STACK_WORKTREES": str(home / "worktrees"),
           "AGENT_STACK_TEST": "1",
           "AGENT_STACK_A2A_DELEGATE": "on"}
    with patch.dict(os.environ, env):
        # card 名含空格：回退本地 delegate 名，标注可解析且留痕
        os.environ["AGENT_STACK_A2A_DELEGATES_CONFIG"] = str(
            write_config(home, server.server_port, "remote-research"))
        seen: dict = {}
        qs, ctx, unit, node = make_ctx(home, "fallback", seen)
        action, why = QR._explore_or_execute(ctx, unit)
        check("远端名非法仍推进（不砸委派）", action == "advance",
              f"{action} {why}")
        check("producer 回退本地 delegate 名",
              seen["kw"].get("producer_model") == "a2a:remote-research"
              and F.parse_subject(
                  seen["kw"]["producer_model"]).kind == "a2a",
              str(seen["kw"]))
        ev = [json.loads(x) for x in
              (node / "events.jsonl").read_text(
                  encoding="utf-8").splitlines() if x.strip()]
        fb = [e for e in ev
              if e["event"] == "unit.a2a_delegate.producer_fallback"]
        check("回退留痕事件", len(fb) == 1
              and fb[0]["card_name"] == "Remote Scout"
              and fb[0]["producer"] == "a2a:remote-research", str(ev))
        # card 名合法：逐字节不变、无回退事件
        CARD_NAME["name"] = "remote-scout"
        seen = {}
        qs, ctx, unit, node = make_ctx(home, "legal", seen)
        action, why = QR._explore_or_execute(ctx, unit)
        ev = [json.loads(x) for x in
              (node / "events.jsonl").read_text(
                  encoding="utf-8").splitlines() if x.strip()]
        check("合法 card 名 producer 逐字节不变",
              action == "advance"
              and seen["kw"].get("producer_model") == "a2a:remote-scout"
              and not any(e["event"].endswith("producer_fallback")
                          for e in ev),
              f"{action} {why} {seen['kw']}")
        # 两者都非法：QuadInfra 明确报错
        CARD_NAME["name"] = "Remote Scout"
        os.environ["AGENT_STACK_A2A_DELEGATES_CONFIG"] = str(
            write_config(home, server.server_port, "remote research"))
        seen = {}
        qs, ctx, unit, node = make_ctx(home, "bothbad", seen)
        try:
            QR._explore_or_execute(ctx, unit)
            check("两者都非法 QuadInfra", False)
        except QR.QuadInfra:
            check("两者都非法 QuadInfra", True)
server.shutdown()

print("\n[D] 三处生产方确实走构造器（无手拼残留）")
for rel, ctor in (
        ("src/agent_stack/flow/quad_runner.py", "a2a_subject("),
        ("src/agent_stack/gateways/external/triggers.py",
         "trigger_subject("),
        ("src/agent_stack/flow/decision_gate.py",
         "tool_approval_subject(")):
    src = (ROOT / rel).read_text(encoding="utf-8")
    check(f"{rel} 用 {ctor}", ctor in src)
    # request_id 幂等键（trigger:<name>:<event>）不是主体标注，
    # 不在本批改动面；只禁三处标注本身的手拼。
    check(f"{rel} 无主体手拼 f-string",
          'f"a2a:{' not in src
          and 'submitted_by=f"trigger:{' not in src
          and 'f"tool-approval:{' not in src)

print(f"\n全部通过（{_ok} 项）")
