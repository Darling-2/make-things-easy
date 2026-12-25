#!/usr/bin/env python3
"""swarm 第十五批：通信矩阵扩 A2A/远端与触发源主体。

钉住的语义（每条对应一种"看起来没事"的失效）：
  * 类通配串类（a2a:* 放行 trigger:/本地同名）→ 远端主体隔离失效；
    要求只覆盖同类，默认拒绝不变。
  * 裸 a2a/trigger 或空实例名被当合法主体 → 标注拼错静默成新主体；
    要求声明时当场炸、运行时 fail-closed。
  * 群地址不认新主体 → @a2a 展开为空/完成类可群发给远端；
    要求主体类群可解析可展开，worker_done 禁群发一并覆盖。
  * queue 落盘标注与矩阵口径漂移 → 审计猜主体类；
    要求矩阵启用时 sender_kind/recipient_kind 落盘且 extra 不可伪造。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.gateways.message import flows as F         # noqa: E402
from agent_stack.gateways.message import queue as Q         # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


print("\n[A] 主体解析与标注构造")
check("本地裸名 → local",
      F.parse_subject("coordinator").kind == "local"
      and F.parse_subject("coordinator").raw == "coordinator")
check("a2a/trigger/tool-approval 三类解析",
      F.parse_subject("a2a:card-1").kind == "a2a"
      and F.parse_subject("trigger:nightly").kind == "trigger"
      and F.parse_subject("tool-approval").kind == "tool-approval"
      and F.parse_subject("tool-approval:executor").name == "executor")
check("标注构造与系统内口径一致",
      F.a2a_subject("card-1") == "a2a:card-1"
      and F.trigger_subject("nightly") == "trigger:nightly"
      and F.tool_approval_subject() == "tool-approval"
      and F.tool_approval_subject("executor") == "tool-approval:executor")
check("构造器拒绝空/带分隔符实例名",
      _raises(lambda: F.a2a_subject(""))
      and _raises(lambda: F.trigger_subject("a b"))
      and _raises(lambda: F.a2a_subject("a:b"))
      and _raises(lambda: F.tool_approval_subject("a>b")))
check("裸 a2a/trigger、空实例名、群地址冒充主体均非法",
      _raises(lambda: F.parse_subject("a2a"))
      and _raises(lambda: F.parse_subject("trigger:"))
      and _raises(lambda: F.parse_subject("@all"))
      and _raises(lambda: F.parse_subject("")))
check("通配只许在声明里",
      _raises(lambda: F.parse_subject("*"))
      and _raises(lambda: F.parse_subject("a2a:*"))
      and F.parse_subject("a2a:*", allow_wildcard=True).is_class_wildcard)
check("未知前缀按本地不透明名（旧标注兼容）",
      F.parse_subject("foo:bar").kind == "local"
      and F.subject_kind("a2a:") == "invalid"
      and F.subject_kind("trigger:x") == "trigger")

print("\n[B] 矩阵：类通配不串类、默认拒绝不变")
pol = F.CommunicationPolicy([
    "a2a:*>coordinator", "coordinator>trigger:*",
    "tool-approval:*>coordinator", "coordinator>@a2a",
    "coordinator>a2a:*", "trigger:nightly>coordinator",
])
check("类通配放行同类任意实例",
      pol.can_send("a2a:card-1", "coordinator")[0]
      and pol.can_send("coordinator", "trigger:weekly")[0]
      and pol.can_send("tool-approval:executor", "coordinator")[0])
check("类通配不串类：本地同名/trigger 不被 a2a:* 放行",
      not pol.can_send("card-1", "coordinator")[0]
      and not pol.can_send("trigger:card-1", "coordinator")[0])
check("方向性不变：trigger 入边不蕴含出边",
      pol.can_send("trigger:nightly", "coordinator")[0]
      and not pol.can_send("trigger:weekly", "coordinator")[0])
check("裸 tool-approval 不被 tool-approval:* 覆盖（须显式声明）",
      not pol.can_send("tool-approval", "coordinator")[0]
      and F.CommunicationPolicy(["tool-approval>coordinator"])
      .can_send("tool-approval", "coordinator")[0])
check("未声明新主体边默认拒绝且给理由",
      not pol.can_send("a2a:card-1", "worker")[0]
      and "未声明" in pol.can_send("a2a:card-1", "worker")[1])
check("主体标注非法 fail-closed（不匹配任何边）",
      not F.CommunicationPolicy(["*>coordinator"])
      .can_send("a2a:", "coordinator")[0]
      and not pol.can_send("coordinator", "trigger:")[0])
check("声明形状非法当场炸（裸类/群当发送者/通配写错）",
      _raises(lambda: F.CommunicationPolicy(["a2a>coordinator"]))
      and _raises(lambda: F.CommunicationPolicy(["@all>coordinator"]))
      and _raises(lambda: F.CommunicationPolicy(["a2a:**>coordinator"]))
      and _raises(lambda: F.CommunicationPolicy(["coordinator>@a2a:"])))

print("\n[C] 群地址覆盖新主体")
check("@a2a/@trigger/@tool-approval 类群与实例群解析",
      F.parse_address("@a2a").kind == "subject"
      and F.parse_address("@a2a:card-1").value == "a2a:card-1"
      and F.parse_address("@trigger:nightly").kind == "subject"
      and F.parse_address("@tool-approval").value == "tool-approval"
      and F.parse_address("a2a:card-1").kind == "direct")
check("@a2a:* 不是群地址（全类写 @a2a）",
      _raises(lambda: F.parse_address("@a2a:*"))
      and _raises(lambda: F.parse_address("@trigger:")))
members = ["coord", "a2a:card-1", "a2a:card-2", "trigger:nightly",
           "tool-approval", "tool-approval:executor", "a2a:"]
check("resolve @a2a 只取 a2a 类成员（坏标注跳过）",
      F.resolve_group(F.parse_address("@a2a"), members)
      == ["a2a:card-1", "a2a:card-2"])
check("resolve @a2a:<card> 单实例、@tool-approval 含各 role",
      F.resolve_group(F.parse_address("@a2a:card-2"), members)
      == ["a2a:card-2"]
      and F.resolve_group(F.parse_address("@tool-approval"), members)
      == ["tool-approval", "tool-approval:executor"]
      and F.resolve_group(F.parse_address("@tool-approval:executor"),
                          members) == ["tool-approval:executor"])
check("resolve 主体群排除发送者",
      F.resolve_group(F.parse_address("@a2a"), members,
                      exclude="a2a:card-1") == ["a2a:card-2"])
check("完成类消息禁群发覆盖主体群，点对点远端放行",
      not F.validate_message("@a2a", "worker_done")[0]
      and not F.validate_message("@trigger:nightly", "worker_done")[0]
      and F.validate_message("a2a:card-1", "worker_done")[0]
      and F.validate_message("@a2a", "status")[0])
check("群发边：@a2a 全类边覆盖 @a2a:<card>，成员直达认 a2a:*",
      pol.can_send("coordinator", "@a2a")[0]
      and pol.can_send("coordinator", "@a2a:card-1")[0]
      and pol.can_send("coordinator", "a2a:card-1")[0]
      and not pol.can_send("worker", "@a2a")[0])

print("\n[D] queue 接线：主体标注与矩阵一致")
with tempfile.TemporaryDirectory() as td:
    root = Path(td) / "q"
    os.environ.pop("AGENT_STACK_COMM_FLOWS", None)
    m0 = Q.send("worker", "hi", sender="coordinator", root=root)
    d0 = json.loads(m0.path.read_text(encoding="utf-8"))
    check("矩阵关：落盘无 kind 字段（旧行为不变）",
          "sender_kind" not in d0 and "recipient_kind" not in d0)
    check("旧消息 kind 属性按标注现算",
          m0.sender_kind == "local" and m0.recipient_kind == "local")
    m = Q.send("coordinator", "远端结果", sender="a2a:card-1",
               type="worker_done", root=root, policy=pol,
               extra={"sender_kind": "local", "receipt": "r1"})
    d = json.loads(m.path.read_text(encoding="utf-8"))
    check("矩阵开：sender_kind/recipient_kind 落盘且 extra 不可伪造",
          d["sender_kind"] == "a2a" and d["recipient_kind"] == "local"
          and d["receipt"] == "r1", str(d))
    check("QueuedMessage kind 属性读落盘标注",
          m.sender_kind == "a2a" and m.recipient_kind == "local")
    mg = Q.send("@a2a", "广播状态", sender="coordinator", type="status",
                root=root, policy=pol)
    check("群收件人标注 group:subject",
          mg.recipient_kind == "group:subject"
          and mg.sender_kind == "local")
    denied = None
    try:
        Q.send("worker", "越权", sender="trigger:nightly",
               root=root, policy=pol)
    except Q.CommunicationDenied as exc:
        denied = exc
    check("未声明的 trigger 边入队被拦且不落盘",
          denied is not None and "未声明" in denied.reason
          and len(Q.inbox("worker", root=root)) == 1)
    denied2 = None
    try:
        Q.send("@trigger", "done", sender="coordinator",
               type="worker_done", root=root, policy=pol)
    except Q.CommunicationDenied as exc:
        denied2 = exc
    check("worker_done 群发主体群入队被拦",
          denied2 is not None and "禁止群发" in denied2.reason)
    # 主体收件人含冒号：Windows 目录名非法，落盘须编码且读面可逆
    mc = Q.send("a2a:card-9", "直达", sender="coordinator", root=root)
    check("冒号收件人真入队、inbox/counts 按原名读回",
          ":" not in mc.path.parent.name
          and [x.message_id for x in Q.inbox("a2a:card-9", root=root)]
          == [mc.message_id]
          and Q.counts(root=root).get("a2a:card-9") == 1,
          str(mc.path))

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
