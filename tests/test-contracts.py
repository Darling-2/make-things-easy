#!/usr/bin/env python3
"""契约层回归：10 个跨模块数据形状的往返与容错。零 token、不联网。

为什么值得写：契约是"所有模块之间说的话"。它坏掉时**不会报错**——
字段名拼错就静默变成 None，缺字段就静默用默认值，等到下游算错才暴露。
这里把三件事钉死：往返不丢字段、未知字段不炸、缺字段有默认。
"""
from __future__ import annotations

import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack import contracts as C  # noqa: E402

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


# 每个契约给一个"填满字段"的样本，用来做往返测试
SAMPLES = {
    C.Target: C.Target(dest="scripts/a.py", artifact="a.py", kind="new"),
    C.Task: C.Task(id="t1-173322", goal="写脚本", write_set=["scripts/a.py"],
                   read_set=["docs/x.md"], verify_commands=["python3 a.py"],
                   depends_on=[], difficulty="normal"),
    C.Proposal: C.Proposal(kind="patch", problem="p", action="a",
                           targets=[C.Target(dest="x")],
                           acceptance=["test -s x"], risk="guarded"),
    C.Verdict: C.Verdict(verdict="pass", defects=["d1"], reasons=["r1"],
                         unresolved=["u1"], confidence=0.97,
                         auditor_model="m", infra=False, audited_at="now"),
    C.Integration: C.Integration(applied=True, files=["a.py"], commit="abc",
                                 checkpoint="cp1", risk="auto", why="ok"),
    C.Message: C.Message(id="m1", type="request", sender="human",
                         recipient="worker", content="hi", depth=1),
    C.Event: C.Event(event="model-exhausted", at="now", payload={"x": 1}),
    C.Health: C.Health(mem_total_mb=3978, mem_avail_mb=2000, disk_free_mb=411000,
                       load1=0.4, temp_c=44.1, queue_pending=3,
                       queue_triggering=1, at="now"),
    C.ModelRef: C.ModelRef(model="gpt-oss-120b", provider="custom", score=46.0,
                           tier="strong", family="oss", within_cap=True),
    C.DueTask: C.DueTask(name="daily_review", reason="20h", every_h=20,
                         cmd=["true"], timeout=60),
    C.LedgerEntry: C.LedgerEntry(task_id="t1", state="succeeded", goal="g",
                                 write_set=["a"], verify_commands=["v"],
                                 attempts=2, note="n", updated_at="now"),
}

print("\n[K1] 往返：to_dict → from_dict 不丢字段")
for cls, obj in SAMPLES.items():
    back = cls.from_dict(obj.to_dict())
    check(f"{cls.__name__} 往返一致", back == obj, f"{obj} != {back}")

print("\n[K2] 容错：未知字段忽略（旧代码写的多余键不能炸）")
t = C.Task.from_dict({"id": "x", "goal": "g", "未来字段": 1, "another": [1, 2]})
check("多余键被忽略", t.id == "x" and t.goal == "g", str(t))

print("\n[K3] 容错：缺字段用默认值（加字段不破坏旧文件）")
t2 = C.Task.from_dict({"id": "only"})
check("缺 goal 用默认空串", t2.goal == "", str(t2))
check("缺列表用空列表（不是 None）",
      t2.write_set == [] and t2.verify_commands == [], str(t2))
v = C.Verdict.from_dict({"verdict": "reject"})
check("缺 defects 用空列表", v.defects == [], str(v))

print("\n[K4] 容错：不是 dict 也不炸")
for cls in SAMPLES:
    got = cls.from_dict("not a dict")
    check(f"{cls.__name__}.from_dict(坏值) 返回默认", isinstance(got, cls))

print("\n[K5] 枚举口径与 core 保持一致")
check("TaskState 终态只有 succeeded/paused",
      C.TaskState.terminal() == {"succeeded", "paused"}, str(C.TaskState.terminal()))
check("MessageType 触发类只有 request/task_assignment",
      C.MessageType.triggering() == {"request", "task_assignment"},
      str(C.MessageType.triggering()))
check("Verdict.passed 在 infra 时为 False",
      not C.Verdict(verdict="pass", infra=True).passed)
check("Verdict.passed 正常为 True", C.Verdict(verdict="pass").passed)
check("Message.triggering 对 response 为 False",
      not C.Message(type="response").triggering)
check("Message.triggering 对 task_assignment 为 True",
      C.Message(type="task_assignment").triggering)

print("\n[K6] ModelRef.key 的格式与 policy 一致（provider::model）")
check("key 格式", C.ModelRef(model="m", provider="gateway").key == "gateway::m",
      C.ModelRef(model="m", provider="gateway").key)

print("\n[K7] Event 把额外键收进 payload（不是丢掉）")
e = C.Event.from_dict({"event": "x", "at": "t", "rc": 1, "task": "m"})
check("payload 收到 rc/task", e.payload.get("rc") == 1 and e.payload.get("task") == "m",
      str(e.payload))
check("event/at 不重复进 payload",
      "event" not in e.payload and "at" not in e.payload, str(e.payload))

print("\n[K8] 全部契约都能 JSON 序列化（不能有 set/datetime 之类）")
import json  # noqa: E402
for cls, obj in SAMPLES.items():
    try:
        json.dumps(obj.to_dict(), ensure_ascii=False)
        check(f"{cls.__name__} 可 JSON 化", True)
    except TypeError as exc:
        check(f"{cls.__name__} 可 JSON 化", False, str(exc))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
