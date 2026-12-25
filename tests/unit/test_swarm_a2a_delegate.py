#!/usr/bin/env python3
"""swarm 复用第十四批：A2A 远端委派编排接线（flow/a2a_delegate.py）。

钉住的语义：
  · 开关默认关：不读配置、不联网（假服务器零命中），行为不变；
  · 配置声明 card URL+skill+匹配条件，坏配置明确报错不静默；
  · 远端只是生产者：结果进 phase2 材料走既有 E1 checker，
    checker 拒绝则不进汇总（不直信远端 completed）；
  · 失败按策略：fallback_local 降级本地继续，fail 记强制拒绝
    烧一轮；两种都留痕事件 + a2a_delegation.json 记录；
  · 长任务有界轮询，轮询耗尽/非 completed 终态明确失败。
本地假 HTTP 服务器（随机端口）+ 真临时 store，不连外网。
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

from agent_stack.flow import a2a_delegate as AD              # noqa: E402
from agent_stack.flow import quad_runner as QR               # noqa: E402
from agent_stack.store.quad import QuadStore                 # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for      # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1
    print(f"  ✓ {name}")


HITS: list[tuple[str, str]] = []
MODE = {"mode": "completed"}   # completed/working_then_done/failed/empty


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
        HITS.append(("GET", self.path))
        self._send({
            "name": "remote-scout", "description": "远端侦察",
            "url": f"http://127.0.0.1:{self.server.server_port}/a2a",
            "capabilities": {"streaming": False},
            "skills": [{"id": "research", "name": "调研"}]})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        HITS.append(("POST", self.path))
        req = json.loads(raw.decode())
        mode = MODE["mode"]
        if req.get("method") == "tasks/get":
            state, text = "completed", "轮询后拿到的远端产物"
        elif mode == "working_then_done":
            state, text = "working", ""
        elif mode == "failed":
            state, text = "failed", "远端自己挂了"
        elif mode == "empty":
            state, text = "completed", ""
        else:
            state, text = "completed", "远端调研结论：证据 A 与 B"
        self._send({"jsonrpc": "2.0", "id": req.get("id"), "result": {
            "kind": "task", "id": "task-1", "contextId": "ctx-1",
            "status": {"state": state},
            "artifacts": [{"parts": [{"kind": "text", "text": text}]}]
            if text else []}})


def make_ctx(home: Path, topic: str, checker, plan_kind="executor"):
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
        {"id": "t1", "kind": plan_kind, "goal": "外部调研子任务"}]}),
        encoding="utf-8")
    ctx = QR.QuadContext(
        topics=store, topic=topic, root_id="root",
        llm=lambda *a, **k: {},
        session=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("委派路径不应起本地会话")),
        checker=checker)
    return store, qs, ctx, unit


def events_of(home: Path, topic: str) -> list[dict]:
    path = home / "topics" / topic / "nodes" / "root" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in
            path.read_text(encoding="utf-8").splitlines() if x.strip()]


def write_config(home: Path, port: int, on_failure: str) -> Path:
    path = home / "a2a-delegates.json"
    path.write_text(json.dumps({"delegates": [{
        "name": "remote-research",
        "card_url": f"http://127.0.0.1:{port}",
        "skill": "research", "goal_contains": ["外部调研"],
        "on_failure": on_failure, "timeout_s": 5,
        "poll_attempts": 3, "poll_interval_s": 0}]}),
        encoding="utf-8")
    return path


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_port
threading.Thread(target=server.serve_forever, daemon=True).start()

with tempfile.TemporaryDirectory() as td:
    home = Path(td)
    env = {"AGENT_STACK_HOME": str(home),
           "AGENT_STACK_TOPICS": str(home / "topics"),
           "AGENT_STACK_LIFE_DIR": str(home / "life"),
           "AGENT_STACK_WORKTREES": str(home / "worktrees"),
           "AGENT_STACK_TEST": "1"}
    (home / "life").mkdir(parents=True)
    cfg_path = write_config(home, port, "fallback_local")
    with patch.dict(os.environ, env):
        os.environ.pop("AGENT_STACK_A2A_DELEGATE", None)
        os.environ.pop("AGENT_STACK_A2A_CLIENT", None)
        os.environ["AGENT_STACK_A2A_DELEGATES_CONFIG"] = str(cfg_path)

        print("[A] 开关关：不委派、不联网")
        seen = {}

        def checker_pass(material, **kw):
            seen["material"] = material
            seen["kw"] = kw
            return {"verdict": "pass", "confidence": 0.9,
                    "evidence_coverage": 0.9, "reasons": []}

        store, qs, ctx, unit = make_ctx(home, "off", checker_pass)
        check("关时 delegate_for_unit 为 None",
              AD.delegate_for_unit(unit) is None)
        node = home / "topics" / "off" / "nodes" / "root"
        check("关时接线返回 None（走本地）",
              QR._maybe_a2a_delegate(ctx, unit, "executor", "E1",
                                     "execute", node) is None)
        check("服务器零命中", HITS == [], str(HITS))

        print("[B] 配置负向：坏配置明确报错")
        bad = home / "bad.json"
        for payload, why in (
                ({"delegates": [{"name": "x", "card_url": "http://a"}]},
                 "无匹配条件"),
                ({"delegates": [{"name": "x", "card_url": "http://a",
                                  "unit_ids": ["root"],
                                  "on_failure": "shrug"}]}, "未知策略"),
                ({"delegates": [{"name": "x", "unit_ids": ["root"]}]},
                 "缺 card_url")):
            bad.write_text(json.dumps(payload), encoding="utf-8")
            try:
                AD.load_delegates(bad)
                check(f"坏配置拒绝：{why}", False)
            except AD.A2ADelegateConfigError:
                check(f"坏配置拒绝：{why}", True)
        check("配置不存在 = 空表",
              AD.load_delegates(home / "absent.json") == [])

        with patch.dict(os.environ, {"AGENT_STACK_A2A_DELEGATE": "on"}):
            print("[C] 开关开 + 远端 completed + checker pass → 汇总")
            MODE["mode"] = "completed"
            store, qs, ctx, unit = make_ctx(home, "ok", checker_pass)
            action, why = QR._explore_or_execute(ctx, unit)
            check("advance 进汇总", action == "advance", f"{action} {why}")
            check("unit 已 AGGREGATING",
                  qs.load("root").phase == "AGGREGATING")
            check("checker 看到远端产物",
                  "远端调研结论" in seen["material"])
            check("checker 材料标注不可信生产者",
                  "不可信生产者" in seen["material"])
            check("生产者身份是远端 card",
                  seen["kw"].get("producer_model") == "a2a:remote-scout",
                  str(seen["kw"]))
            ev = [e["event"] for e in events_of(home, "ok")]
            check("started/completed 事件留痕",
                  "unit.a2a_delegate.started" in ev
                  and "unit.a2a_delegate.completed" in ev, str(ev))
            rec = json.loads((home / "topics" / "ok" / "nodes" / "root"
                              / "a2a_delegation.json").read_text())
            check("委派记录落账本", rec["ok"] and rec["task_id"] == "task-1"
                  and rec["text_sha256"], str(rec))
            check("委派调用计入 usage",
                  (qs.load("root").usage or {}).get("calls", 0) >= 2,
                  str(qs.load("root").usage))

            print("[D] 远端 completed 但 checker 拒绝 → 不进汇总")
            def checker_reject(material, **kw):
                return {"verdict": "reject", "confidence": 0.9,
                        "evidence_coverage": 0.9,
                        "reasons": ["远端产物证据不足"]}
            store, qs, ctx, unit = make_ctx(home, "rej", checker_reject)
            action, why = QR._explore_or_execute(ctx, unit)
            check("stay 返工", action == "stay", f"{action} {why}")
            check("unit 仍 EXECUTING",
                  qs.load("root").phase == "EXECUTING")
            check("E1 轮次已记",
                  (qs.load("root").rounds or {}).get("E1") == 1)

            print("[E] 长任务轮询到 completed")
            MODE["mode"] = "working_then_done"
            store, qs, ctx, unit = make_ctx(home, "poll", checker_pass)
            action, why = QR._explore_or_execute(ctx, unit)
            check("轮询后 advance", action == "advance", f"{action} {why}")
            check("checker 看到轮询产物",
                  "轮询后拿到的远端产物" in seen["material"])

            print("[F] 远端 failed + fallback_local → 降级本地")
            MODE["mode"] = "failed"
            store, qs, ctx, unit = make_ctx(home, "fb", checker_pass,
                                        plan_kind="explorer")
            action, why = QR._explore_or_execute(ctx, unit)
            check("本地路径继续（无任务直接汇总）",
                  action == "advance" and "无任务" in why,
                  f"{action} {why}")
            ev = [e for e in events_of(home, "fb")
                  if e["event"] == "unit.a2a_delegate.failed"]
            check("失败事件留痕带策略",
                  len(ev) == 1
                  and ev[0]["on_failure"] == "fallback_local"
                  and ev[0]["error_kind"] == "remote_state", str(ev))

            print("[G] 远端 empty + fail 策略 → 判失败烧一轮")
            MODE["mode"] = "empty"
            write_config(home, port, "fail")
            store, qs, ctx, unit = make_ctx(home, "failcase", checker_pass)
            action, why = QR._explore_or_execute(ctx, unit)
            check("stay 不进汇总", action == "stay", f"{action} {why}")
            check("unit 仍 EXECUTING",
                  qs.load("root").phase == "EXECUTING")
            check("E1 强制拒绝记轮",
                  (qs.load("root").rounds or {}).get("E1") == 1)
            check("checks 落拒绝结论",
                  (qs.load("root").checks or {}).get("E1", {})
                  .get("verdict") == "reject")

            print("[H] 未命中匹配条件不委派")
            MODE["mode"] = "completed"
            write_config(home, port, "fallback_local")
            store, qs, ctx, unit = make_ctx(home, "nomatch", checker_pass)
            fresh = qs.load("root")
            qs.update("root", expected_rev=fresh.rev, goal="本地重构任务")
            hits_before = len(HITS)
            node = home / "topics" / "nomatch" / "nodes" / "root"
            check("不命中返回 None",
                  QR._maybe_a2a_delegate(ctx, qs.load("root"), "executor",
                                         "E1", "execute", node) is None)
            check("未联网", len(HITS) == hits_before)

server.shutdown()
print(f"\n全部通过（{_ok} 项）")
