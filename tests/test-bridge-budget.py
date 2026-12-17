#!/usr/bin/env python3
"""bridge 预算与只读消息边界：保留 0 预算规则，并执行隔离负向测试。

测试真实函数体，替换部署依赖；严禁 shell/厚会话/租约/RSS 旁路。
真实 external.status、模型网关和 intake 的 Linux 集成仍需 Pi 验证。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

STACK = Path(__file__).resolve().parent.parent


def load_functions(path: Path) -> ModuleType:
    """执行真实函数 AST，隔离 import 期的 Linux/部署依赖；不跳过负向测试。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")],
                            level=0)]
    nodes += [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    module = ModuleType(path.stem.replace("-", "_"))
    module.__dict__.update(Path=Path, os=os, sys=sys, json=json, re=re,
                           time=time, hashlib=hashlib, subprocess=subprocess,
                           Any=object, argparse=SimpleNamespace(Namespace=SimpleNamespace))
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 str(path), "exec"), module.__dict__)
    return module


B = load_functions(STACK / "scripts" / "agent-bridge.py")
B.STACK = STACK
B.TIMEOUT = None
B.MAX_ATTEMPTS = 3
B.CLAIM_TIMEOUT = 900
B.MAX_DEPTH = 3
B.MAX_RUNS_PER_HOUR = 0
B.STALE_PROCESSING_S = 900
B.TRIGGERING = {"request", "task_assignment"}
B.HUMAN_MAILBOX = {"human"}
B.log = lambda *_: None
B._SCHED = SimpleNamespace(task_budget=lambda: (0, 2000))
B.SHUTDOWN = SimpleNamespace(STOPPED_RC=-1, requested=Mock(return_value=False),
                             reason=lambda: "test stop")
B.LIVE = SimpleNamespace(pid_alive=lambda pid: False)
B._depth_limit = lambda: 5

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


# 这些用例不依赖外部环境：显式传 override，避免本机 env 干扰。
print("\n[1] 0 / 负数 = 不设墙钟（None）")
check("raw=0 → None", B._budget_seconds(0, "") is None)
check("raw=-1 → None", B._budget_seconds(-1, "") is None)
check("raw=0, override='0' → None", B._budget_seconds(0, "0") is None)
check("raw=300, override='0' → None（运维显式不限）",
      B._budget_seconds(300, "0") is None)

print("\n[2] 正数 = 秒")
check("raw=300 → 300", B._budget_seconds(300, "") == 300)
check("raw=0, override='120' → 120", B._budget_seconds(0, "120") == 120)
check("raw=-5, override='90' → 90", B._budget_seconds(-5, "90") == 90)

print("\n[3] 非法 override 不静默变成不限时")
check("override='abc' → 退回 raw=300", B._budget_seconds(300, "abc") == 300,
      str(B._budget_seconds(300, "abc")))
check("override='abc', raw=0 → None（仍按 raw）",
      B._budget_seconds(0, "abc") is None)

print("\n[4] 环境变量 AGENT_BRIDGE_TIMEOUT=0 也视为不限")
_old = os.environ.get("AGENT_BRIDGE_TIMEOUT")
try:
    os.environ["AGENT_BRIDGE_TIMEOUT"] = "0"
    check("env=0 → None", B._budget_seconds(300) is None,
          str(B._budget_seconds(300)))
    os.environ["AGENT_BRIDGE_TIMEOUT"] = "240"
    check("env=240 → 240", B._budget_seconds(0) == 240,
          str(B._budget_seconds(0)))
finally:
    if _old is None:
        os.environ.pop("AGENT_BRIDGE_TIMEOUT", None)
    else:
        os.environ["AGENT_BRIDGE_TIMEOUT"] = _old

print("\n[5] 接线：单次与总预算都走同一个解释器")
_src = (STACK / "scripts" / "agent-bridge.py").read_text(encoding="utf-8")
check("问答已无子进程 communicate/Popen",
      not any(isinstance(n, ast.Call) and getattr(n.func, "attr", "") in
              ("Popen", "communicate") for n in ast.walk(
                  next(n for n in ast.parse(_src).body
                       if isinstance(n, ast.FunctionDef) and n.name == "run_agent"))))
check("TIMEOUT 由 _budget_seconds 产生",
      "TIMEOUT = _budget_seconds(" in _src)
check("总预算也走 _budget_seconds（0 不再变成 0 秒）",
      "_budget = _budget_seconds(_SCHED.task_budget()[0])" in _src)
check("总预算为 None 时跳过判定", "if _budget is not None:" in _src)

def forbidden(*args, **kwargs):
    raise AssertionError("消息通道不允许执行、厚会话、记忆/租约或 RSS 并发旁路")


MODEL = ModuleType("agent_stack.gateways.model")
MODEL.ERR = "__ERROR__"
MODEL.complete = Mock(return_value="仅信息回复")
EXT = ModuleType("agent_stack.gateways.external")
EXT.status = Mock(return_value={"ok": True, "topics": {"total": 2,
    "by_phase": {"running": 1}}, "health": {"mem_avail_mb": 512},
    "queues": {"worker": 3}, "inflight": [{}], "external": {"can_submit": True}})
INTAKE = ModuleType("agent_stack.flow.intake")
accepted = {}


def accept(goal, **kw):
    created = kw["name"] not in accepted
    accepted[kw["name"]] = (goal, kw)
    return SimpleNamespace(ok=True, created=created,
                           topic=SimpleNamespace(name=kw["name"]))


INTAKE.submit = Mock(side_effect=accept)
GW = ModuleType("agent_stack.gateways")
GW.model, GW.external = MODEL, EXT
FLOW = ModuleType("agent_stack.flow")
FLOW.intake = INTAKE
PACKAGE = ModuleType("agent_stack")
PACKAGE.gateways, PACKAGE.flow = GW, FLOW
AC = ModuleType("agent_communication")
AC.Message = lambda **kw: SimpleNamespace(**kw)
AC.broadcast = Mock(return_value=[])
DELEG = ModuleType("delegation")
DELEG.max_depth = lambda: 5
modules = {"agent_stack": PACKAGE, "agent_stack.gateways": GW,
           "agent_stack.gateways.model": MODEL, "agent_stack.gateways.external": EXT,
           "agent_stack.flow": FLOW, "agent_stack.flow.intake": INTAKE,
           "agent_communication": AC, "delegation": DELEG}
B.Message = AC.Message
B.PEXEC = SimpleNamespace(run=forbidden)
for name in ("_alloc_model", "_release_model", "_hermes_env", "session_lock",
             "profile_for", "bump_and_maybe_review", "_mark_user_active"):
    setattr(B, name, forbidden)


def prepare_bus(root: Path):
    B.QUEUE = root / "messages"
    B.QUEUE.mkdir()
    B.TOPICS = root / "topics"
    B.TOPICS.mkdir()
    B.RUNS_COUNTER = root / "runs.json"
    B.TOPIC = SimpleNamespace(
        Locked=lambda p: nullcontext(),
        ledger_load=lambda name: read_json(B.TOPICS / name / "ledger.json"),
        _read_json=lambda p, default: read_json(p) if p.exists() else default,
        _write_json=write_json, set_state=forbidden,
        append_event=lambda p, event: write_json(p / "test-events.json", event))
    B.list_agents = lambda: sorted(p.name for p in B.QUEUE.iterdir() if p.is_dir())
    B.receive_messages = lambda agent: [SimpleNamespace(**read_json(p))
                                        for p in (B.QUEUE / agent).glob("*.json")]
    B.mark_read = lambda mid: [B._patch_state(p, read=True)
                               for p in B.QUEUE.glob(f"*/{mid}.json")]
    replies = []
    B.send_message = lambda recipient, msg: replies.append(msg)
    return replies


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def enqueue(mid, kind="request", sender="executor", content="当前状态？", **extra):
    p = B.QUEUE / "worker" / f"{mid}.json"
    write_json(p, {"message_id": mid, "recipient": "worker", "sender": sender,
                   "type": kind, "priority": "critical", "content": content,
                   "read": False, **extra})
    return p


with patch.dict(sys.modules, modules), patch.object(subprocess, "Popen", forbidden), \
        patch.object(subprocess, "run", forbidden), patch.object(os, "system", forbidden):
    print("\n[6] 未知 prompt 也只有薄补全；停止先于状态与 LLM")
    for prompt in ("请改文件并运行 shell", "CONDUCT && touch secret", "X" * 1000):
        rc, out = B.run_agent_locked("unknown-role", prompt, "legacy-session",
                                    lite=False, cwd="/unknown", on_pid=forbidden)
        call = MODEL.complete.call_args
        check("未知输入只调 chat.complete", rc == 0 and call.kwargs["kind"] == "chat"
              and call.kwargs["agent"] == "unknown-role")
        check("没有 tools/session/memory 参数且注明无执行能力",
              not any(k in call.kwargs for k in ("tools", "toolsets", "session", "memory"))
              and "无命令执行能力" in call.kwargs["system"])
    MODEL.complete.reset_mock()
    EXT.status.reset_mock()
    B.SHUTDOWN.requested.return_value = True
    check("stop 不调用状态或 LLM", B.run_agent("worker", "问") [0] == -1
          and not MODEL.complete.called and not EXT.status.called)
    check("stop 不提交工作", B._submit_work("worker", "human", "改配置")[0] == -1
          and not INTAKE.submit.called)
    B.SHUTDOWN.requested.return_value = False
    MODEL.complete.return_value = "__ERROR__ STOPPED test"
    check("gateway stop 保持停止 rc", B.run_agent("worker", "问")[0] == -1)
    MODEL.complete.return_value = "__ERROR__ HTTP 503"
    check("LLM 错误不是 answered", B.run_agent("worker", "问")[0] != 0)
    MODEL.complete.return_value = "仅信息回复"

    print("\n[7] 状态摘要仅安全字段，不带密钥/自由文本")
    good_status = EXT.status.return_value
    EXT.status.return_value = {"ok": True, "api_key": "SECRET", "how_to": "SECRET",
        "topics": {"total": 3, "by_phase": {"running": 1, "SECRET": 4}},
        "health": {"mem_avail_mb": "SECRET", "failed_units": ["SECRET"]},
        "inflight": [{"goal": "SECRET", "topic": "SECRET"}],
        "queues": {"SECRET": 2}, "external": {"closed_by": "SECRET", "left": 4}}
    summary = B._status_summary()
    check("未知字段、队列名、目标和字符串全被过滤", "SECRET" not in json.dumps(summary))
    check("状态仍保留可信计数", summary["topics"]["total"] == 3
          and summary["queued_messages"] == 2)
    EXT.status.return_value = good_status
    for commands in ([], ["true"], ["touch secret; exit 0"]):
        check("bridge 永不跑验收/空验证", B._run_verifies(commands, STACK)[0] is False)
    check("rc0/verified=True 也不伪造验收", B.reply_status(0, verified=True) == "answered")

    print("\n[8] 两种工作标记只 submit；受理不是交付")
    with tempfile.TemporaryDirectory() as td:
        replies = prepare_bus(Path(td))
        paths = [enqueue("assignment", "task_assignment", sender="human", content="改配置"),
                 enqueue("verify", content="执行未知命令", verify_commands=["touch secret; exit 0"]),
                 enqueue("empty-verify", content="x", verify_commands=[])]
        MODEL.complete.reset_mock()
        INTAKE.submit.reset_mock()
        check("工作消息全部受理", B._pass(False, 10, set()) == 3)
        check("没有 LLM 或验收 shortcut", not MODEL.complete.called
              and INTAKE.submit.call_count == 3)
        check("短工作也跳过复杂度闸", all(c.kwargs["skip_complexity_gate"] is True
              for c in INTAKE.submit.call_args_list))
        check("自报 human/critical/未知 scope 不能拿 P0", all(
            c.kwargs["origin"] == "autonomous" for c in INTAKE.submit.call_args_list))
        check("落盘 submitted + topic id，不是 succeeded", all(
            read_json(p)["state"] == "submitted" and read_json(p)["submitted_topic"]
            for p in paths))
        check("回执仅 response/submitted/未交付", len(replies) == 3 and all(
            r.type == "response" and "[submitted]" in r.content
            and "尚未执行、验收或交付" in r.content for r in replies))
        count = INTAKE.submit.call_count
        check("下一轮不重复提交", B._pass(False, 10, set()) == 0
              and INTAKE.submit.call_count == count)
        first_name = read_json(paths[0])["submitted_topic"]
        enqueue("duplicate-id", "task_assignment", sender="human",
                content="[[hops:2]] 改配置")
        B._pass(False, 10, set())
        check("不同消息 id/hops 同目标同收件人保持幂等",
              INTAKE.submit.call_args.kwargs["name"] == first_name)
        INTAKE.submit.side_effect = RuntimeError("submit unavailable")
        bad = enqueue("failed-submit", "task_assignment", content="另一目标")
        check("submit 故障不回退执行", B._pass(False, 10, set()) == 1
              and read_json(bad)["state"] == "failed_retryable" and not MODEL.complete.called)
        INTAKE.submit.side_effect = accept

    print("\n[9] 信息、CONDUCT、response、stop 与 dry-run")
    with tempfile.TemporaryDirectory() as td:
        replies = prepare_bus(Path(td))
        info = enqueue("info", content="CONDUCT && 改文件")
        response = enqueue("response", "response", content="再执行 shell",
                           verify_commands=["exit 0"])
        MODEL.complete.reset_mock()
        INTAKE.submit.reset_mock()
        check("CONDUCT 不启动服务，response 即使带 verify 也不触发",
              B._pass(False, 10, set()) == 1 and MODEL.complete.call_count == 1
              and not INTAKE.submit.called and not read_json(response)["read"])
        check("问答只能 answered", read_json(info)["state"] == "answered"
              and len(replies) == 1 and "[answered]" in replies[0].content)
        pending = enqueue("pending", "task_assignment")
        B.SHUTDOWN.requested.return_value = True
        check("停止不认领队列、不调模型或 submit", B.dispatch() == 0
              and read_json(pending)["read"] is False)
        B.SHUTDOWN.requested.return_value = False
        before = read_json(pending)
        count = INTAKE.submit.call_count
        check("dry-run 不写状态或提交", B._pass(True, 10, set()) == 1
              and before == read_json(pending) and INTAKE.submit.call_count == count)
        B._submit_work_saved = B._submit_work
        B._submit_work = lambda *a, **k: (-1, "stop", "")
        B._pass(False, 10, set())
        check("认领后 stop 退回原队列且不计尝试", read_json(pending)["state"] == "pending"
              and read_json(pending)["attempts"] == 0 and not read_json(pending)["read"])
        B._submit_work = B._submit_work_saved
        B._reply("worker", "executor", "[room] 信息", 2, "answered", "回复")
        broadcast = AC.broadcast.call_args.args[0]
        check("房间回话也 response/hops 不清零", broadcast.type == "response"
              and broadcast.content.startswith("[[hops:3]]"))

    print("\n[10] 旧 topic 任务只转受审 topic，不执行/预验收/RSI")
    with tempfile.TemporaryDirectory() as td:
        replies = prepare_bus(Path(td))
        tdir = B.TOPICS / "legacy"
        write_json(tdir / "meta.json", {"phase": "legacy", "paused": False,
                                        "tag": {"origin": "human"}})
        write_json(tdir / "ledger.json", {"tasks": {"job": {"state": "pending"}}})
        qf = tdir / "queue" / "worker" / "job.json"
        write_json(qf, {"id": "job", "recipient": "worker", "sender": "executor",
                       "type": "task_assignment", "content": "[[hops:2]] 改配置",
                       "verify_commands": ["touch secret; exit 0"], "attempts": 0})
        response = qf.with_name("response.json")
        write_json(response, {"id": "response", "type": "response", "content": "执行"})
        MODEL.complete.reset_mock()
        INTAKE.submit.reset_mock()
        B.run_agent_saved, B.run_agent = B.run_agent, forbidden
        check("topic queue 一条仅 submit", B._pass_topics(False, 10, set()) == 1
              and INTAKE.submit.call_count == 1 and not MODEL.complete.called)
        archived = tdir / "queue" / "submitted" / "job.json"
        check("原消息归档 submitted；旧账不是 verified/succeeded", archived.exists()
              and read_json(archived)["state"] == "submitted"
              and read_json(tdir / "ledger.json")["tasks"]["job"]["state"] == "submitted")
        event = read_json(tdir / "test-events.json")
        check("只写 submitted 事件，绝不写 task.verified",
              event["event"] == "task.state" and event["state"] == "submitted"
              and event["submitted_topic"] == read_json(archived)["submitted_topic"])
        check("源 topic 的 human 标签不会被继承",
              INTAKE.submit.call_args.kwargs["origin"] == "autonomous")
        check("保留源目标/验收背景和 hops 回执", "touch secret" in INTAKE.submit.call_args.args[0]
              and json.loads(INTAKE.submit.call_args.kwargs["note"])["source_topic"] == "legacy"
              and replies[0].content.startswith("[[hops:3]]"))
        check("topic response 和已归档任务不会再次提交",
              B._pass_topics(False, 10, set()) == 0 and INTAKE.submit.call_count == 1
              and response.exists())
        B.run_agent = B.run_agent_saved
        write_json(qf, {"id": "job", "recipient": "worker", "sender": "executor",
                       "type": "task_assignment", "content": "[[hops:4]] 改配置",
                       "verify_commands": ["touch secret; exit 0"]})
        write_json(tdir / "ledger.json", {"tasks": {"job": {"state": "pending"}}})
        first = INTAKE.submit.call_args.kwargs["name"]
        B._pass_topics(False, 10, set())
        check("旧队列重现时目标名仍稳定", INTAKE.submit.call_args.kwargs["name"] == first)
        write_json(qf, {"id": "job2", "recipient": "worker", "sender": "executor",
                       "type": "request", "content": "无 verify 的旧 topic 工作"})
        snapshot = read_json(qf)
        count = INTAKE.submit.call_count
        check("topic dry-run 不提交/改文件", B._pass_topics(True, 10, set()) == 1
              and read_json(qf) == snapshot and INTAKE.submit.call_count == count)
        B._submit_work_saved = B._submit_work
        B._submit_work = lambda *a, **k: (-1, "stop", "")
        check("topic 认领后 stop 归还文件且不计尝试", B._pass_topics(False, 10, set()) == 0
              and qf.exists() and read_json(qf) == snapshot)
        B._submit_work = B._submit_work_saved
        B._pass_topics(False, 10, set())
        check("无 verify 的 topic request 也只能 submit",
              INTAKE.submit.call_count == count + 1 and not MODEL.complete.called)
        B.SHUTDOWN.requested.return_value = True
        check("stop topic queue 无 submit", B._pass_topics(False, 10, set()) == 0)
        B.SHUTDOWN.requested.return_value = False
    first = B._submit_work("worker", "executor", "同目标")[2]
    second = B._submit_work("checker", "executor", "同目标")[2]
    check("不同收件目标不会因命名碰撞合并", first != second)
    check("已知 manager 也不能获得 P0", B._submission_origin("manager") == "manager")

    print("\n[11] plugin 与 CLI 不新增执行旁路；拒绝派活/验收")
    PL = load_functions(STACK / "plugins" / "agent_stack" / "__init__.py")
    PL.STACK, PL.SCRIPTS = STACK, STACK / "scripts"
    PL._current_depth = lambda: (0, "test")
    PL._max_depth = lambda: 5
    PL._running_children = forbidden
    PL._run = Mock(return_value="仅已投递问答")
    with patch.dict(os.environ, {"AGENT_STACK_SELF": "executor"}):
        for extra in ({"type": "task_assignment"}, {"verify_commands": []},
                      {"verify": ["touch secret"]}):
            check("agent_tell 拒绝工作/验收", "stack_submit" in PL.agent_tell(
                {"agent": "worker", "message": "改文件", **extra}) and not PL._run.called)
        PL.agent_tell({"agent": "worker", "message": "未知 prompt", "sender": "human"})
        cmd = PL._run.call_args.args[0]
        check("工具忽略 sender=human，只有 tell send 问答",
              Path(cmd[0]).name == "tell.py" and cmd[1] == "send"
              and cmd[cmd.index("--sender") + 1] == "executor"
              and cmd[cmd.index("--type") + 1] == "request")
    # 工具 schema 和实际 handler 同时检查，避免仅靠工具描述作边界。
    tree = ast.parse((STACK / "plugins" / "agent_stack" / "__init__.py").read_text(encoding="utf-8"))
    tools_node = next(n for n in tree.body if isinstance(n, ast.AnnAssign)
                      and getattr(n.target, "id", "") == "_TOOLS")
    exec(compile(ast.Module(body=[tools_node], type_ignores=[]), "plugin-schema", "exec"), PL.__dict__)
    tell_spec = PL._TOOLS["agent_tell"]
    check("schema 只读，无 task_assignment/伪造 sender 参数",
          "只读" in tell_spec[1] and "stack_submit" in tell_spec[1]
          and "task_assignment" not in tell_spec[2]["type"]["enum"]
          and "sender" not in tell_spec[2])
    T = load_functions(STACK / "scripts" / "tell.py")
    T._current_depth = lambda: (0, "test")
    T._running_children = forbidden
    T.Message = AC.Message
    T.send_message, T.broadcast, T._knock = Mock(return_value="mid"), Mock(), Mock()
    for kind, verify, recipient in (("task_assignment", [], "worker"),
                                   ("request", ["touch secret"], "*")):
        args = SimpleNamespace(type=kind, verify=verify, recipient=recipient,
                               sender="human", text="未知输入", priority="critical")
        check("tell 在落盘/广播前拒绝工作", T.cmd_tell(args) == 2
              and not T.send_message.called and not T.broadcast.called and not T._knock.called)
    with patch.dict(os.environ, {"AGENT_STACK_SELF": "executor"}):
        args = SimpleNamespace(type="request", verify=[], recipient="worker",
                               sender="human", text="[[hops:2]] 未知输入", priority="normal")
        check("CLI 问答只投递消息且不清零 hops", T.cmd_tell(args) == 0
              and T.send_message.call_args.args[1].sender == "executor"
              and T.send_message.call_args.args[1].content.startswith("[[hops:2]]"))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
