#!/usr/bin/env python3
"""消息总线与房间的功能测试（U7）。

这是整个系统里唯一**完全没有测试**的一层，而它承担两件事：
  · 每条用户消息、每条 agent 之间的交付都从这里过；
  · 递归闸门（`tell.py`）的深度判据来自这里登记的委派台账。

测试全部在临时目录里跑（把 `QUEUE_DIR` 指过去），不碰真实队列——
否则一次测试就会往 human 的收件箱里塞垃圾，而"收件箱里有东西"本身
是看板判断"待处理"的依据。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import uuid
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

from agent_stack.runtime import paths as _paths  # noqa: E402
from agent_stack.store.jsonio import atomic_json  # noqa: E402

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


_TYPES = ("request", "task_assignment", "response", "status_report", "broadcast")
_PRIORITY_ORDER = {"critical": 0, "high": 1, "normal": 2, "low": 3}


class InvalidMessageError(ValueError):
    pass


class Message:
    def __init__(self, sender="", recipient="", type="request", content="",  # noqa: dup（两个顶层测试各自需要自包含消息夹具，且不能新增共享文件）
                 priority="normal", timestamp="", message_id="", read=False):
        if not content:
            raise InvalidMessageError("content 不能为空")
        if not sender:
            raise InvalidMessageError("sender 不能为空")
        if type not in _TYPES:
            raise InvalidMessageError(f"未知消息类型: {type}")
        if priority not in _PRIORITY_ORDER:
            raise InvalidMessageError(f"未知优先级: {priority}")
        self.sender = sender
        self.recipient = recipient
        self.type = type
        self.content = content
        self.priority = priority
        self.timestamp = timestamp or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.message_id = message_id or uuid.uuid4().hex
        self.read = read


class Bus:
    Message = Message
    InvalidMessageError = InvalidMessageError

    def __init__(self, root=None):
        self.QUEUE_DIR = Path(root) if root else _paths.autonomous_dir() / "message_queue"
        self.BROADCAST_DIR = self.QUEUE_DIR / "_broadcast"

    @property
    def WAKE_FILE(self):
        return self.QUEUE_DIR / ".wake"

    def _dump(self, message, mid):  # noqa: dup（两个顶层测试各自需要自包含消息夹具，且不能新增共享文件）
        return {
            "message_id": mid,
            "sender": getattr(message, "sender", ""),
            "recipient": getattr(message, "recipient", ""),
            "type": getattr(message, "type", "request"),
            "content": getattr(message, "content", ""),
            "priority": getattr(message, "priority", "normal"),
            "timestamp": getattr(message, "timestamp", ""),
            "read": getattr(message, "read", False),
        }

    def _knock(self):  # noqa: dup（两个顶层测试各自需要自包含消息夹具，且不能新增共享文件）
        self.QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        wake = self.WAKE_FILE
        if wake.exists():
            wake.unlink()
        wake.write_text(str(time.time()))

    def _write(self, recipient, message, *, fresh_id=False):  # noqa: dup（两个顶层测试各自需要自包含消息夹具，且不能新增共享文件）
        mid = uuid.uuid4().hex if fresh_id else getattr(message, "message_id", "")
        target_dir = self.QUEUE_DIR / recipient
        target_dir.mkdir(parents=True, exist_ok=True)
        atomic_json(target_dir / f"{mid}.json", self._dump(message, mid))
        self._knock()
        return mid

    def send_message(self, recipient, message):
        return self._write(recipient, message)

    def list_agents(self):  # noqa: dup（两个顶层测试各自需要自包含消息夹具，且不能新增共享文件）
        if not self.QUEUE_DIR.is_dir():
            return []
        return sorted(p.name for p in self.QUEUE_DIR.iterdir()
                      if p.is_dir() and not p.name.startswith((".", "_")))

    def receive_messages(self, agent):  # noqa: dup（两个顶层测试各自需要自包含消息夹具，且不能新增共享文件）
        agent_dir = self.QUEUE_DIR / agent
        if not agent_dir.is_dir():
            return []
        messages = []
        for path in sorted(agent_dir.glob("*.json")):
            data = json.loads(path.read_text())
            messages.append(Message(
                sender=data.get("sender", ""),
                recipient=data.get("recipient", ""),
                type=data.get("type", "request"),
                content=data.get("content", ""),
                priority=data.get("priority", "normal"),
                timestamp=data.get("timestamp", ""),
                message_id=data.get("message_id", path.stem),
                read=data.get("read", False),
            ))
        messages.sort(key=lambda m: _PRIORITY_ORDER.get(m.priority, 9))
        return messages

    def mark_read(self, message_id):
        for path in self.QUEUE_DIR.glob(f"*/{message_id}.json"):
            data = json.loads(path.read_text())
            data["read"] = True
            atomic_json(path, data)

    def broadcast(self, message):  # noqa: dup（两个顶层测试各自需要自包含消息夹具，且不能新增共享文件）
        ids = []
        for agent in self.list_agents():
            ids.append(self._write(agent, message, fresh_id=True))
        ids.append(self._write("_broadcast", message, fresh_id=True))
        return ids


AC = Bus()


def _sandbox(root: Path) -> None:
    """把总线指到临时目录。两个常量都要改：broadcast 用 BROADCAST_DIR。"""
    AC.QUEUE_DIR = root / "message_queue"
    AC.BROADCAST_DIR = AC.QUEUE_DIR / "_broadcast"
    AC.QUEUE_DIR.mkdir(parents=True, exist_ok=True)


print("\n[A] 投递与读取")
with tempfile.TemporaryDirectory() as td:
    _sandbox(Path(td))
    m = AC.Message(sender="human", recipient="worker", type="request",
                   content="你好", priority="normal")
    mid = AC.send_message("worker", m)
    check("send_message 返回 message_id", bool(mid) and mid == m.message_id, str(mid))

    got = AC.receive_messages("worker")
    check("receive 拿回 1 条", len(got) == 1, str(len(got)))
    check("内容一致", got[0].content == "你好")
    check("发送者一致", got[0].sender == "human")
    check("默认未读", got[0].read is False)

    AC.mark_read(mid)
    got2 = AC.receive_messages("worker")
    check("mark_read 之后 read=True", got2 and got2[0].read is True)

    check("不存在的 agent 返回空列表", AC.receive_messages("nobody") == [])

print("\n[B] 校验：坏消息不许进队列")
for label, kwargs in [
    ("空内容", {"content": ""}),
    ("空发送者", {"sender": ""}),
    ("非法类型", {"type": "nonsense"}),
    ("非法优先级", {"priority": "urgent"}),
]:
    base = {"sender": "human", "recipient": "worker",
            "type": "request", "content": "x", "priority": "normal"}
    base.update(kwargs)
    try:
        AC.Message(**base)
        check(f"{label} 应被拒绝", False, "居然构造成功了")
    except Exception as exc:  # noqa: BLE001
        check(f"{label} 被拒绝", type(exc).__name__ == "InvalidMessageError",
              type(exc).__name__)

print("\n[C] 优先级排序（critical 要先被处理）")
with tempfile.TemporaryDirectory() as td:
    _sandbox(Path(td))
    for prio in ("low", "critical", "normal", "high"):
        AC.send_message("worker", AC.Message(
            sender="human", recipient="worker", type="request",
            content=f"prio={prio}", priority=prio))
    order = [m.priority for m in AC.receive_messages("worker")]
    check("critical 排在最前", order[0] == "critical", str(order))
    check("low 排在最后", order[-1] == "low", str(order))
    check("四条都在", len(order) == 4, str(order))

print("\n[D] 广播：每个已知 agent 一份独立副本")
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    _sandbox(root)
    for a in ("worker", "tester", "researcher"):
        (AC.QUEUE_DIR / a).mkdir(parents=True, exist_ok=True)
    ids = AC.broadcast(AC.Message(sender="human", recipient="*",
                                  type="status_report", content="大家好"))
    # 3 个 agent 各一份 + 1 份写进 _broadcast 存档（给"后创建的 agent"补看）
    check("三个 agent + 一份存档 = 4 份", len(ids) == 4, str(ids))
    check("每份 message_id 不同", len(set(ids)) == len(ids), str(ids))
    check("存档确实落盘（新 agent 能补看历史广播）",
          len(list(AC.BROADCAST_DIR.glob("*.json"))) == 1,
          str(list(AC.BROADCAST_DIR.glob("*.json"))))
    for a in ("worker", "tester", "researcher"):
        got = AC.receive_messages(a)
        check(f"{a} 收到广播", len(got) == 1 and got[0].content == "大家好",
              str([m.content for m in got]))

print("\n[E] 房间：发言者不该收到自己的副本")
import room as R  # noqa: E402

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    _sandbox(root)
    R.list_agents = AC.list_agents
    R.send_message = AC.send_message
    R.BROADCAST_DIR = AC.BROADCAST_DIR
    for a in ("worker", "tester"):
        (AC.QUEUE_DIR / a).mkdir(parents=True, exist_ok=True)
    spoken = AC.Message(sender="worker", recipient="*",
                        type="status_report", content="[room] 我是 worker")
    R.broadcast_except_sender(spoken)
    check("发言人自己没收到", len(AC.receive_messages("worker")) == 0,
          str([m.content for m in AC.receive_messages("worker")]))
    check("另一个 agent 收到了", len(AC.receive_messages("tester")) == 1)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
