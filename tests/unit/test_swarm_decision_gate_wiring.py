#!/usr/bin/env python3
"""swarm 复用第六批：decision gate 接线（quad 安全点 + Orca escalation）。

钉住的语义：
  · 开关关时 pending gate 不挡派发（行为与接线前一致）；
  · 开关开时 pending gate 挡对应 unit：STAY、不判失败、不起会话
    不烧预算、留痕事件不刷账；其他 unit 照常推进；
  · 裁决后下一拍自动恢复推进（无需额外唤醒）；
  · Orca escalation/question 自动建 gate，重复投递 dedupe 只建一个；
    开关关不建；sink 未安装如实记 gate_error 不假装。
全程临时目录真文件 IO，假 Orca CLI 契约测试（真 Orca 未联调）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.drivers import orca as ORCA          # noqa: E402
from agent_stack.agents.drivers.base import RunRequest       # noqa: E402
from agent_stack.agents.drivers.orca import OrcaDriver       # noqa: E402
from agent_stack.flow import decision_gate as DG             # noqa: E402
from agent_stack.flow import quad_runner as QR               # noqa: E402
from agent_stack.store.quad import QuadStore                 # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for      # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


FAKE_ORCA = r'''
import json, os, sys
state_path = os.environ["FAKE_ORCA_STATE"]
try:
    state = json.loads(open(state_path, encoding="utf-8").read())
except Exception:
    state = {"checks": 0}
args = sys.argv[1:]
def emit(result):
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    print(json.dumps({"ok": True, "result": result}))
    return 0
if args[:1] == ["status"]:
    sys.exit(emit({"app": {"running": True}}))
if args[:2] == ["orchestration", "run-create"]:
    sys.exit(emit({"run": {"runId": "run_1"}}))
if args[:2] == ["orchestration", "task-create"]:
    sys.exit(emit({"task": {"taskId": "task_1"}}))
if args[:2] == ["orchestration", "worker-start"]:
    sys.exit(emit({"dispatch": {"dispatchId": "disp_1"}}))
if args[:2] == ["orchestration", "check"]:
    state["checks"] += 1
    n = state["checks"]
    esc = {"type": "escalation", "taskId": "task_1",
           "dispatchId": "disp_1", "subject": "需要批准写生产配置",
           "body": "worker 请求权限"}
    if n == 1:
        sys.exit(emit({"messages": [esc]}))
    if n == 2:
        sys.exit(emit({"messages": [esc]}))  # 重复投递同一 escalation
    sys.exit(emit({"messages": [{
        "type": "worker_done", "taskId": "task_1",
        "dispatchId": "disp_1", "outcome": "succeeded",
        "subject": "完成", "body": "已换路完成",
        "filesModified": ["a.txt"]}]}))
sys.exit(emit({}))
'''


def make_topic(home: Path, name: str):
    store = TopicStore(root=home / "topics")
    store.create(name, "root", tag_for("human"))
    store.ensure_workspace(name)
    store.set_phase(name, "received", engine_version="quad_step_v1",
                    unit_id="root", root_topic_id="root")
    qs = QuadStore(store, name)
    qs.init_root("root", "root", {"root_goal": "root"})
    return store, qs


def events_of(home: Path, topic: str, unit: str) -> list[dict]:
    path = home / "topics" / topic / "nodes" / unit / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in
            path.read_text(encoding="utf-8").splitlines() if x.strip()]


with tempfile.TemporaryDirectory() as td:
    home = Path(td)
    env = {
        "AGENT_STACK_HOME": str(home),
        "AGENT_STACK_TOPICS": str(home / "topics"),
        "AGENT_STACK_LIFE_DIR": str(home / "life"),
        "AGENT_STACK_WORKTREES": str(home / "worktrees"),
        "AGENT_STACK_TEST": "1",
    }
    (home / "life").mkdir(parents=True)
    with patch.dict(os.environ, env):
        os.environ.pop("AGENT_STACK_DECISION_GATE", None)
        store, qs = make_topic(home, "dg")
        gate = DG.create_gate("允许改生产配置吗？", kind="permission",
                              topic="dg", unit_id="root",
                              asked_by="test")["gate"]

        print("[A] 显式开关关：pending gate 不挡（opt-out 行为）")
        with patch.dict(os.environ, {"AGENT_STACK_DECISION_GATE": "off"}):
            action, why = QR.step("dg", topics=store)
        check("关时照常推进", action == "advance", f"{action} {why}")
        check("root 已进微观规划",
              qs.load("root").phase == "MICRO_PLANNING")

        print("[B] 开关开：pending gate 挡派发，STAY 不判失败")
        store2, qs2 = make_topic(home, "dg2")
        gate2 = DG.create_gate("选哪条路？", options=["a", "b"],
                               topic="dg2", unit_id="root",
                               asked_by="test")["gate"]
        with patch.dict(os.environ, {"AGENT_STACK_DECISION_GATE": "on"}):
            action, why = QR.step("dg2", topics=store2)
            check("全挡时 STAY", action == "stay", f"{action} {why}")
            check("why 点名 gate", gate2["gate_id"] in why, why)
            root2 = qs2.load("root")
            check("unit 未推进未失败",
                  root2.phase == "INIT" and not root2.terminal)
            check("未烧预算（usage 无 calls）",
                  not (root2.usage or {}).get("calls"))
            ev = [e for e in events_of(home, "dg2", "root")
                  if e.get("event") == "unit.decision_gate.blocked"]
            check("blocked 事件留痕带 gate_ids",
                  len(ev) == 1 and ev[0]["gate_ids"] == [gate2["gate_id"]],
                  str(ev))
            QR.step("dg2", topics=store2)
            ev = [e for e in events_of(home, "dg2", "root")
                  if e.get("event") == "unit.decision_gate.blocked"]
            check("重复咨询不刷事件账", len(ev) == 1, str(len(ev)))

            print("[C] 裁决后自动恢复")
            out = DG.resolve_gate(gate2["gate_id"], "a", by="human")
            check("裁决成功", out["ok"])
            action, why = QR.step("dg2", topics=store2)
            check("裁决后推进", action == "advance", f"{action} {why}")
            check("root 进微观规划",
                  qs2.load("root").phase == "MICRO_PLANNING")

            print("[D] 只挡对应 unit，兄弟照常")
            store3, qs3 = make_topic(home, "dg3")
            qs3.create_children("root", [
                {"unit_id": "c1", "name": "c1", "goal": "c1"}])
            DG.create_gate("c1 等裁决", options=["a", "b"], topic="dg3",
                           unit_id="c1", asked_by="test")
            action, why = QR.step("dg3", topics=store3)
            check("有可派发 unit 时不全停", action == "advance",
                  f"{action} {why}")
            check("c1 被挡未推进", qs3.load("c1").phase == "INIT")
            check("root 已推进",
                  qs3.load("root").phase == "MICRO_PLANNING")

        print("[E] Orca escalation 自动建 gate + dedupe")
        fake = home / "fake_orca.py"
        fake.write_text(FAKE_ORCA, encoding="utf-8")
        state = home / "fake_state.json"
        req = RunRequest(role="executor", prompt="干活", cwd=home,
                         timeout=30, topic="dg", key="root:root:e0:executor")
        ORCA.GATE_SINK = None
        with patch.dict(os.environ,
                        {"FAKE_ORCA_STATE": str(state),
                         "AGENT_STACK_DECISION_GATE": "on"}):
            driver = OrcaDriver("orca", {
                "command": [sys.executable, str(fake)], "poll_s": 0.05,
                "agent": "codex"})
            check("driver 读开关", driver.decision_gate)
            res = driver.run(req)
            check("sink 未安装仍完成 worker", res.rc == 0, res.error)
            notices = res.meta.get("notices") or []
            check("sink 缺失如实记 gate_error",
                  notices and "GATE_SINK" in
                  str(notices[0].get("gate_error")), str(notices))
            check("未安装时没建 gate",
                  DG.list_gates()["count"] == 2)  # [A] 与 [D] 的 gate

            check("安装 sink", DG.install_orca_gate_sink())
            state.write_text('{"checks": 0}', encoding="utf-8")
            driver2 = OrcaDriver("orca", {
                "command": [sys.executable, str(fake)], "poll_s": 0.05,
                "agent": "codex"})
            res2 = driver2.run(req)
            check("建 gate 后 worker 仍完成", res2.rc == 0, res2.error)
            notices2 = res2.meta.get("notices") or []
            check("escalation 带 gate_id",
                  notices2 and notices2[0].get("gate_id"), str(notices2))
            check("重复投递不重复建（driver 指纹层）",
                  len(notices2) == 2
                  and notices2[1].get("gate_result") == "duplicate_notice",
                  str(notices2))
            pending = DG.list_gates()["items"]
            orca_gates = [g for g in pending
                          if g.get("asked_by") == "orca-worker"]
            check("账本只有一个 orca gate（dedupe）",
                  len(orca_gates) == 1, str(orca_gates))
            check("gate 绑 unit 且 permission 选项",
                  orca_gates[0]["unit_id"] == "root"
                  and [o["id"] for o in orca_gates[0]["options"]]
                  == ["allow", "deny"], str(orca_gates[0]))

            print("[F] 开关关：escalation 不建 gate")
            state.write_text('{"checks": 0}', encoding="utf-8")
            driver3 = OrcaDriver("orca", {
                "command": [sys.executable, str(fake)], "poll_s": 0.05,
                "agent": "codex", "decision_gate": False})
            res3 = driver3.run(req)
            notices3 = res3.meta.get("notices") or []
            check("关时 notice 无 gate 字段",
                  notices3 and "gate_id" not in notices3[0]
                  and "gate_error" not in notices3[0], str(notices3))
            check("关时账本不新增",
                  len([g for g in DG.list_gates()["items"]
                       if g.get("asked_by") == "orca-worker"]) == 1)
        ORCA.GATE_SINK = None

print(f"\n全部通过（{_ok} 项）")
