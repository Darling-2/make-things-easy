#!/usr/bin/env python3
"""Orca 编排桥（`flow/orca_bridge.py`）契约测试。

钉住六件事（全程离线：假 Orca CLI 脚本，不依赖真 Orca 守护进程）：
  [A] 默认内置/未配置 → 拒绝派发且不调 CLI；不可信任务拒绝；外部绑定探活
      通过才派发；幂等键 `(topic, unit, attempt, wave)` 重复调用不重复派发；
  [B] 映射冲突不静默覆盖（第一次登记的 id 为准）；
  [C] 事件消费归一化（output/question/escalation/blocked/worker_done）、
      游标幂等（重复投递只算 duplicate）、worker_done 只是证据不算交付、
      question/escalation 建阻塞 gate 且绝不自动批准、写转录；
  [D] 存活语义 alive/exited/unknown：只有 proven exit 才释放槽位，长静默/
      读不到 = unknown 不释放；
  [E] 对账只记 divergence 不改写我方状态；
  [F] Orca 查询失败如实返回错误，不拿空事件冒充"没有消息"。
"""
from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents.drivers.orca import OrcaDriver  # noqa: E402
from agent_stack.flow import orca_bridge as B  # noqa: E402
from agent_stack.runtime import capability_host as CH  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):  # noqa: dup（Orca 桥契约测试自包含断言计数器，独立直跑）
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


FAKE = r'''
import json, os, sys
p = os.environ["FAKE_ORCA_STATE"]
state = json.load(open(p, encoding="utf-8"))
args = sys.argv[1:]
state.setdefault("calls", []).append(args)
json.dump(state, open(p, "w", encoding="utf-8"), ensure_ascii=False)
if "--version" in args:
    print("orca 1.0.0"); sys.exit(0)
if args[:1] == ["status"]:
    if state.get("status_fail"):
        print("error: down", file=sys.stderr); sys.exit(1)
    print(json.dumps({"ok": True, "result": {"running": True}})); sys.exit(0)
if args[:2] == ["orchestration", "run-create"]:
    print(json.dumps({"ok": True, "result": {"runId": "run_1"}})); sys.exit(0)
if args[:2] == ["orchestration", "task-create"]:
    print(json.dumps({"ok": True, "result": {"taskId": "task_1"}})); sys.exit(0)
if args[:2] == ["orchestration", "worker-start"]:
    print(json.dumps({"ok": True, "result": {"dispatchId": "disp_1"}})); sys.exit(0)
if args[:2] == ["orchestration", "check"]:
    if state.get("check_fail"):
        print("error: boom", file=sys.stderr); sys.exit(1)
    print(json.dumps({"ok": True,
                      "result": {"messages": state.get("messages", [])}}))
    sys.exit(0)
if args[:2] == ["orchestration", "dispatch-show"]:
    print(json.dumps({"ok": True, "result": {
        "dispatchId": "disp_1", "taskId": "task_1",
        "status": state.get("dispatch_status", "running")}}))
    sys.exit(0)
print("error: unknown_command", file=sys.stderr); sys.exit(2)
'''

tmp = Path(tempfile.mkdtemp(prefix="orca-bridge-"))
script = tmp / "fake_orca.py"
script.write_text(FAKE, encoding="utf-8")
state_path = tmp / "orca_state.json"
state_path.write_text('{"calls": []}', encoding="utf-8")
os.environ["FAKE_ORCA_STATE"] = str(state_path)
bridge_root = tmp / "bridge"
life = tmp / "life"
topics_root = tmp / "topics"
caps = tmp / "capabilities.json"


def read_state() -> dict:
    return json.loads(state_path.read_text(encoding="utf-8"))


def write_state(d: dict) -> None:
    state_path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def make_driver() -> OrcaDriver:
    return OrcaDriver("orca-bridge", {
        "command": [sys.executable, str(script)],
        "agent": "codex",
        "command_timeout_s": 5, "worktree": "new-child"})


print("\n[A] 默认内置 / 不可信拒绝 / 外部绑定派发 + 幂等")
os.environ.pop("AGENT_STACK_CAPABILITIES_FILE", None)
CH.clear_cache()
b = B.execution_binding()
check("未配置 capabilities → 内置 shell（kind=builtin）",
      b.get("kind") == "builtin", str(b))
res = B.create_dispatch(make_driver(), bridge_root, topic_id="t1", unit_id="u1",
                        prompt="做一件事", cwd=tmp, role="executor")
check("未启用外部执行 → refused 且不调 Orca CLI",
      res.get("refused") is True and read_state()["calls"] == [],
      f"{res} / {read_state()['calls']}")

caps.write_text(json.dumps({"version": 1, "bindings": {
    "agent.execution": {
        "mode": "prefer_external", "external": "orca", "builtin": "shell",
        "probe": {"kind": "cli",
                  "command": f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}",
                  "version_args": ["--version"], "timeout_s": 2.0},
        "untrusted_allowed": False}}}), encoding="utf-8")
os.environ["AGENT_STACK_CAPABILITIES_FILE"] = str(caps)
CH.clear_cache()
b = B.execution_binding()
check("外部绑定探活通过 → kind=external / provider=orca",
      b.get("kind") == "external" and b.get("provider") == "orca", str(b))
b_u = B.execution_binding(trust="untrusted")
check("不可信任务 → trust_refused 回退内置（不绕 bwrap）",
      b_u.get("kind") == "builtin" and b_u.get("reason") == "trust_refused",
      str(b_u))
res_u = B.create_dispatch(make_driver(), bridge_root, topic_id="t1",
                          unit_id="u1", prompt="做一件事", cwd=tmp,
                          trust="untrusted")
check("不可信任务派发被拒绝", res_u.get("refused") is True, str(res_u))

res = B.create_dispatch(make_driver(), bridge_root, topic_id="t1",
                        unit_id="u1", attempt_no=1, wave=0,
                        prompt="做一件事", cwd=tmp, role="executor")
link = res.get("link") or {}
check("派发成功并登记 run/task/dispatch",
      res.get("ok") is True and link.get("run_id") == "run_1"
      and link.get("task_id") == "task_1"
      and link.get("dispatch_id") == "disp_1", str(res))
calls = [c for c in read_state()["calls"] if "--version" not in c]
verbs = [c[1] if c[:1] == ["orchestration"] else c[0] for c in calls]
check("命令序列 status→run-create→task-create→worker-start",
      verbs == ["status", "run-create", "task-create", "worker-start"],
      str(verbs))
worker = next(c for c in calls if "worker-start" in c)
check("worker-start 带 --worktree new-child 且不带跳权限参数",
      "new-child" in worker
      and not any("dangerously" in a or "skip" in a for a in worker),
      str(worker))
check("worker-start 带 --agent 与 --run（真机 1.4.321 必需）",
      "--agent" in worker and "codex" in worker
      and "--run" in worker and "run_1" in worker, str(worker))
task_call = next(c for c in calls if "task-create" in c)
check("task-create 带 --run 归属",
      "--run" in task_call and "run_1" in task_call, str(task_call))
before = len(read_state()["calls"])
res2 = B.create_dispatch(make_driver(), bridge_root, topic_id="t1",
                         unit_id="u1", attempt_no=1, wave=0,
                         prompt="做一件事", cwd=tmp, role="executor")
check("同幂等键重复派发 → duplicate，不再调 Orca",
      res2.get("duplicate") is True and res2.get("created") is False
      and len(read_state()["calls"]) == before, str(res2))
res_w = B.create_dispatch(make_driver(), bridge_root, topic_id="t1",
                          unit_id="u1", attempt_no=1, wave=1,
                          prompt="做一件事", cwd=tmp, role="executor")
check("不同 wave 是新幂等键（可再次派发）",
      res_w.get("ok") is True and res_w.get("key") != res.get("key"),
      str(res_w.get("key")))

print("\n[B] 映射冲突不静默覆盖")
reg = B.register_dispatch(bridge_root, topic_id="t1", unit_id="u1",
                          attempt_no=1, wave=0, dispatch_id="disp_OTHER")
check("同键不同 dispatch id → conflict=True 且保留原值",
      reg.get("conflict") is True
      and reg["link"].get("dispatch_id") == "disp_1", str(reg))
check("link_for 取回同一条映射",
      (B.link_for(bridge_root, topic_id="t1", unit_id="u1") or {})
      .get("task_id") == "task_1")

print("\n[C] 事件归一化 / 游标幂等 / worker_done 只是证据 / gate 不自动批准")
msgs = [
    {"type": "worker_done", "taskId": "task_1", "dispatchId": "disp_1",
     "outcome": "succeeded", "subject": "Completed audit",
     "body": "tests pass", "filesModified": ["src/a.py"], "messageId": "m1"},
    {"type": "escalation", "taskId": "task_1", "dispatchId": "disp_1",
     "subject": "需要权限", "body": "allow shell?", "approvalId": "ap1",
     "allowedActions": ["allow", "deny"], "messageId": "m2"},
    {"type": "question", "taskId": "task_1", "subject": "要哪个环境？",
     "body": "staging or prod", "messageId": "m3"},
    {"type": "blocked", "taskId": "task_1", "subject": "等依赖",
     "body": "dep missing", "messageId": "m4"},
    {"type": "progress", "taskId": "task_1", "subject": "进度",
     "body": "50%", "messageId": "m5"},
]
st = read_state()
st["messages"] = msgs
write_state(st)
poll = B.poll_events(make_driver(), bridge_root, run_id="run_1", cwd=tmp,
                     topic_id="t1", unit_id="u1", life=life,
                     topics_root=topics_root)
evs = poll.get("events") or []
kinds = [e.get("kind") for e in evs]
check("五条消息归一化为 worker_done/escalation/question/blocked/output",
      poll.get("ok") is True and kinds == ["worker_done", "escalation",
                                           "question", "blocked", "output"],
      str(kinds))
wd = evs[0] if evs else {}
check("worker_done 只是证据：evidence_only / counts_as_delivery=False",
      wd.get("evidence_only") is True
      and wd.get("counts_as_delivery") is False
      and wd.get("files") == ["src/a.py"], str(wd))
esc = next((e for e in evs if e["kind"] == "escalation"), {})
q = next((e for e in evs if e["kind"] == "question"), {})
check("escalation/question 建阻塞 gate 且状态 pending（不自动批准）",
      bool(esc.get("gate_id")) and esc.get("gate_status") == "pending"
      and esc.get("awaiting_decision") is True
      and bool(q.get("gate_id")) and q.get("gate_status") == "pending",
      f"{esc} / {q}")
check("worker_done 更新映射状态（outcome=succeeded）",
      (B.link_for(bridge_root, topic_id="t1", unit_id="u1") or {})
      .get("status") == "worker_done"
      and (B.link_for(bridge_root, topic_id="t1", unit_id="u1") or {})
      .get("outcome") == "succeeded")
check("事件写进 transcripts（topics 目录有落盘）",
      any(topics_root.rglob("*.jsonl")),
      str(list(topics_root.rglob("*"))[:5]))

poll2 = B.poll_events(make_driver(), bridge_root, run_id="run_1", cwd=tmp,
                      topic_id="t1", unit_id="u1", life=life,
                      topics_root=topics_root)
check("重复投递只算 duplicate、不重复产出事件",
      poll2.get("ok") is True and poll2.get("events") == []
      and poll2.get("duplicates") == 5, str(poll2))
check("游标 seq 递增（幂等推进）",
      (poll2.get("cursor") or {}).get("seq") == 2, str(poll2.get("cursor")))

print("\n[D] 存活语义：只有 proven exit 才释放槽位")
lk = {"status": "dispatched"}
lv = B.classify_liveness(lk, {"status": "running"})
check("dispatch running → alive 不释放",
      lv["state"] == "alive" and lv["release_slot"] is False, str(lv))
lv = B.classify_liveness(lk, {"status": "completed"})
check("dispatch completed → exited 释放",
      lv["state"] == "exited" and lv["release_slot"] is True, str(lv))
lv = B.classify_liveness(lk, None)
check("读不到状态/长静默 → unknown 且不释放槽位",
      lv["state"] == "unknown" and lv["release_slot"] is False, str(lv))
lv = B.classify_liveness({"status": "worker_done"}, None)
check("worker_done 证据 → exited 释放",
      lv["state"] == "exited" and lv["release_slot"] is True, str(lv))
lv = B.classify_liveness(lk, {"status": "some_new_state"})
check("不认识的 Orca 状态 → unknown 不释放",
      lv["state"] == "unknown" and lv["release_slot"] is False, str(lv))

print("\n[E] 对账只记 divergence，不改写我方状态")
r1 = B.reconcile({"status": "dispatched"}, orca_dispatch={"status": "running"},
                 ours_status="COMPLETED")
check("我方终态 + Orca 仍在跑 → divergence",
      r1["divergence"] is True
      and any(e["code"] == "ours_terminal_orca_active" for e in r1["events"]),
      str(r1))
r2 = B.reconcile({"status": "dispatched"}, orca_dispatch={"status": "completed"},
                 ours_status="EXECUTING")
check("Orca 退出 + 我方未终态 → divergence（worker_done 不算交付）",
      r2["divergence"] is True
      and any(e["code"] == "orca_exited_ours_running" for e in r2["events"]),
      str(r2))
r3 = B.reconcile({"status": "dispatched"}, orca_task={"status": "running"},
                 orca_dispatch={"status": "running"}, ours_status="EXECUTING")
check("两边一致 → 无 divergence",
      r3["divergence"] is False and r3["events"] == [], str(r3))
r4 = B.reconcile({"status": "dispatched"}, orca_task={"status": "completed"},
                 orca_dispatch={"status": "failed"}, ours_status="EXECUTING")
check("task 与 dispatch 状态不一致 → divergence",
      r4["divergence"] is True
      and any(e["code"] == "orca_task_dispatch_mismatch" for e in r4["events"]),
      str(r4))

print("\n[F] Orca 查询失败如实返回")
st = read_state()
st["check_fail"] = True
write_state(st)
bad = B.poll_events(make_driver(), bridge_root, run_id="run_1", cwd=tmp)
check("check 失败 → ok=False + error，不拿空事件冒充没有消息",
      bad.get("ok") is False and bad.get("events") == []
      and bool(bad.get("error")), str(bad))

print("\n[G] prepare_dispatch（只建 Run+Task）/ wait_for_done")
write_state({"calls": []})
prep = B.prepare_dispatch(make_driver(), bridge_root, topic_id="t2",
                          unit_id="u2", prompt="准备任务", cwd=tmp,
                          role="executor")
pverbs = [c[1] if c[:1] == ["orchestration"] else c[0]
          for c in read_state()["calls"] if "--version" not in c]
check("prepare 只调 status→run-create→task-create（不派 worker）",
      prep.get("ok") is True and pverbs == ["status", "run-create",
                                            "task-create"]
      and prep["link"].get("task_id") == "task_1", f"{prep} {pverbs}")
before_prep = len(read_state()["calls"])
prep2 = B.prepare_dispatch(make_driver(), bridge_root, topic_id="t2",
                           unit_id="u2", prompt="准备任务", cwd=tmp)
check("prepare 幂等：已有 task 不重复调 Orca",
      prep2.get("duplicate") is True
      and len(read_state()["calls"]) == before_prep, str(prep2))

write_state({"calls": [], "messages": [
    {"type": "worker_done", "taskId": "task_1", "dispatchId": "disp_1",
     "outcome": "succeeded", "subject": "Done", "body": "all good",
     "filesModified": ["a.txt"], "messageId": "wd1"}]})
wait = B.wait_for_done(make_driver(), bridge_root, key=prep["key"],
                       topic_id="t2", unit_id="u2", run_id="run_1",
                       cwd=tmp, timeout_s=2, poll_s=0.02)
check("wait_for_done 收到匹配 worker_done → 输出 + 证据标记",
      wait.get("ok") is True and wait.get("done") is True
      and "Done" in (wait.get("output") or "")
      and (wait.get("event") or {}).get("counts_as_delivery") is False,
      str(wait))
check("wait_for_done 推进映射状态 worker_done",
      (B.link_for(bridge_root, topic_id="t2", unit_id="u2") or {})
      .get("status") == "worker_done")
write_state({"calls": [], "messages": []})
wait_to = B.wait_for_done(make_driver(), bridge_root, key=prep["key"],
                          topic_id="t2", unit_id="u2", run_id="run_1",
                          cwd=tmp, timeout_s=0.15, poll_s=0.02)
check("wait_for_done 超时如实返回未完成",
      wait_to.get("ok") is False and wait_to.get("done") is False
      and "超时" in (wait_to.get("error") or ""), str(wait_to))

print("\n[H] Quad 调度接线（agent.execution=external 才走 Orca，默认关闭）")
from types import SimpleNamespace  # noqa: E402
from agent_stack.flow import quad_runner as QR  # noqa: E402


class _Store:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def append_event(self, uid: str, ev: dict) -> None:
        self.events.append((uid, ev))


class _Ctx:
    topic = "t-quad"
    session_timeout_s = 5

    def __init__(self) -> None:
        self.store = _Store()


old_life = os.environ.get("AGENT_STACK_LIFE_DIR")
old_agent = os.environ.get("AGENT_STACK_ORCA_AGENT")
old_poll = os.environ.get("AGENT_STACK_ORCA_POLL_S")
os.environ["AGENT_STACK_LIFE_DIR"] = str(life)
os.environ["AGENT_STACK_ORCA_AGENT"] = "codex"
os.environ["AGENT_STACK_ORCA_POLL_S"] = "0.02"
try:
    # 默认（无 capabilities）→ 返回 None 走原会话，不调 Orca CLI。
    os.environ.pop("AGENT_STACK_CAPABILITIES_FILE", None)
    CH.clear_cache()
    write_state({"calls": []})
    ctx0 = _Ctx()
    u0 = SimpleNamespace(unit_id="u-off", epoch=1, spec={})
    out0 = QR._maybe_orca_dispatch(ctx0, u0, "executor", "hi", tmp)
    check("默认内置 → 不走 Orca 且无调用",
          out0 is None and read_state()["calls"] == [], str(out0))

    os.environ["AGENT_STACK_CAPABILITIES_FILE"] = str(caps)
    CH.clear_cache()
    # 外部绑定 + worker_done succeeded → 返回输出并写证据事件。
    write_state({"calls": [], "messages": [
        {"type": "worker_done", "taskId": "task_1", "dispatchId": "disp_1",
         "outcome": "succeeded", "subject": "Orca done",
         "body": "verified by worker", "messageId": "qd1"}]})
    ctx1 = _Ctx()
    u1 = SimpleNamespace(unit_id="u-on", epoch=1, spec={})
    out1 = QR._maybe_orca_dispatch(ctx1, u1, "executor", "干活", tmp)
    kinds1 = [e.get("event") for _uid, e in ctx1.store.events]
    check("external 绑定 → 派发并返回输出（仍由调用方验绿）",
          isinstance(out1, tuple) and "Orca done" in out1[0],
          str(out1))
    check("写 dispatched/worker_done 事件且 evidence_only",
          "unit.orca.dispatched" in kinds1
          and "unit.orca.worker_done" in kinds1
          and all(e.get("counts_as_delivery") is False
                  for _u, e in ctx1.store.events
                  if e.get("event") == "unit.orca.worker_done"),
          str(kinds1))

    # 不可信任务 → trust_refused 回退内置（记 fallback 事件，不调 Orca）。
    write_state({"calls": []})
    ctx2 = _Ctx()
    u2 = SimpleNamespace(unit_id="u-untrusted", epoch=1,
                         spec={"trust": "untrusted"})
    out2 = QR._maybe_orca_dispatch(ctx2, u2, "executor", "干活", tmp)
    kinds2 = [e.get("event") for _uid, e in ctx2.store.events]
    check("不可信任务回退内置并记 fallback",
          out2 is None and "unit.orca.fallback" in kinds2
          and read_state()["calls"] == [], f"{out2} {kinds2}")

    # worker_done failed → 失败不伪装成功。
    write_state({"calls": [], "messages": [
        {"type": "worker_done", "taskId": "task_1", "dispatchId": "disp_1",
         "outcome": "failed", "subject": "Failed", "body": "boom",
         "messageId": "qf1"}]})
    ctx3 = _Ctx()
    u3 = SimpleNamespace(unit_id="u-failed", epoch=1, spec={})
    try:
        QR._maybe_orca_dispatch(ctx3, u3, "executor", "干活", tmp)
        raise AssertionError("failed outcome 应抛 QuadInfra")
    except QR.QuadInfra as exc:
        check("Orca failed → QuadInfra 不伪装成功",
              "failed" in str(exc), str(exc))

    # 超时 → QuadInfra 带未完成原因。
    write_state({"calls": [], "messages": []})
    ctx4 = _Ctx()
    ctx4.session_timeout_s = 0.2
    u4 = SimpleNamespace(unit_id="u-timeout", epoch=1, spec={})
    try:
        QR._maybe_orca_dispatch(ctx4, u4, "executor", "干活", tmp)
        raise AssertionError("超时应抛 QuadInfra")
    except QR.QuadInfra as exc:
        check("Orca 超时 → QuadInfra 如实报未完成",
              "未完成" in str(exc) or "超时" in str(exc), str(exc))
finally:
    for key, old in (("AGENT_STACK_LIFE_DIR", old_life),
                     ("AGENT_STACK_ORCA_AGENT", old_agent),
                     ("AGENT_STACK_ORCA_POLL_S", old_poll)):
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
