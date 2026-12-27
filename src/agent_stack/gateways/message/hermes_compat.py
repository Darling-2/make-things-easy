"""`agent_communication` 的本地兼容层（Hermes 缺席时 tell/room 的降级实现）。

Hermes 的 ``~/.hermes/autonomous/agent_communication.py`` 是第三方模块。
没装 Hermes 的机器上 ``scripts/tell.py`` / ``scripts/room.py`` 曾直接
``sys.exit(1)``——可消息队列本身只是磁盘上的目录（``gateways/message/queue.py``
已把契约写死），并不依赖 Hermes 运行。

本模块用 ``gateways.message.queue`` 提供同形 API：
``Message`` / ``send_message`` / ``receive_messages`` / ``mark_read`` /
``list_agents`` / ``broadcast`` / ``get_broadcast_messages`` /
``BROADCAST_DIR`` / ``MESSAGE_TYPES``，让无 Hermes 机器上的
``agent-stack tell / inbox / agents / room`` 照常工作：消息落在
``<queue_root>/<recipient>/<id>.json``，与 ``scripts/agent-bridge.py``
读的是同一份磁盘契约（``~/.hermes/autonomous/message_queue``，
``AGENT_STACK_QUEUE`` 可改根）。

语义对齐（与 agent_communication 的差异，写清楚不假装逐字节相同）：
  · ``broadcast`` 逐个投递给当前已有队列目录的 agent（不含隐藏/下划线目录），
    不自动写 ``_broadcast``——那是 ``room.py::broadcast_except_sender`` 的活。
  · 每条落盘消息都走 ``queue.send``：自带 ``.wake`` 敲门与通信权限矩阵
    （设了 ``AGENT_STACK_COMM_FLOWS`` 时生效，拒绝抛 ``CommunicationDenied``）。
  · ``message_id`` 由 ``queue.send`` 生成（调用方传入的 id 不保留）。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from agent_stack.contracts import MessageType
from agent_stack.gateways.message import queue as Q

#: 与 agent_communication.MESSAGE_TYPES 同口径（契约枚举是单一事实源）
MESSAGE_TYPES = tuple(t.value for t in MessageType)

def queue_root():
    """消息队列根目录（同 ``queue.queue_root``：AGENT_STACK_QUEUE 优先）。"""
    return Q.queue_root()


#: 房间历史目录（room.py 直接 ``.mkdir`` 用）。导入时按当前 queue_root 算。
BROADCAST_DIR = Q.queue_root() / "_broadcast"

#: 读面默认上限：tell/inbox 要能看到整箱（旧的 queued 消息都在里面）
_INBOX_LIMIT = 100000


@dataclass
class Message:
    """与 agent_communication.Message 同形的最小数据类。"""

    sender: str = ""
    recipient: str = ""
    type: str = MessageType.REQUEST.value
    content: str = ""
    priority: str = "normal"
    timestamp: str = ""
    message_id: str = ""
    read: bool = False

    def __post_init__(self) -> None:
        if not self.message_id:
            self.message_id = uuid.uuid4().hex
        if not self.timestamp:
            self.timestamp = time.strftime("%Y-%m-%dT%H:%M:%S",
                                           time.gmtime())


def _local_ts(raw: str) -> str:
    """磁盘时间戳（UTC，``queue.send`` 写的）→ 本机时区的 ``YYYY-MM-DDTHH:MM:SS``。

    展示方（tell inbox 取 [:16]、room read 取 [11:19]）都按本地时间切片；
    原样给 UTC 会差 8 小时。解析不了就原样返回。
    """
    s = str(raw or "")
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:  # noqa: swallow（非 ISO 时间戳（第三方写的怪格式）原样展示）
        return s


def _to_message(m: Q.QueuedMessage) -> Message:
    return Message(sender=m.sender, recipient=m.recipient, type=m.type,
                   content=m.content, priority=m.priority,
                   timestamp=_local_ts(m.timestamp), message_id=m.message_id,
                   read=m.read)


def send_message(recipient: str, message: Message) -> str:
    """投一条消息，返回落盘后的 message_id。"""
    m = Q.send(str(recipient), message.content, sender=message.sender,
               type=message.type, priority=message.priority,
               extra={"recipient": str(recipient)})
    return m.message_id


def receive_messages(agent: str) -> list[Message]:
    """某个收件箱的全部消息（最新在前）。"""
    return [_to_message(m) for m in Q.inbox(str(agent), limit=_INBOX_LIMIT)]


def mark_read(message_id: str) -> bool:
    """按 message_id 标记已读（跨收件箱目录查）。"""
    mid = str(message_id or "")
    if not mid:
        return False
    root = Q.queue_root()
    if not root.is_dir():
        return False
    try:
        paths = list(root.glob(f"*/{mid}.json"))
    except OSError:  # noqa: swallow（读不到目录=没这条消息）
        return False
    for p in paths:
        m = Q.QueuedMessage.from_file(p)
        if m is not None and Q.mark_read(m):
            return True
    return False


def list_agents() -> list[str]:
    """当前已有消息队列的 agent 名（跳过 ``_broadcast`` 等隐藏/下划线目录）。"""
    root = Q.queue_root()
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    return sorted(e.name for e in entries
                  if e.is_dir() and not e.name.startswith((".", "_")))


def broadcast(message: Message) -> list[str]:
    """给当前所有 agent 各投一份（返回落盘的 message_id 列表）。"""
    out: list[str] = []
    for agent in list_agents():
        out.append(send_message(agent, message))
    return out


def get_broadcast_messages() -> list[Message]:
    """房间历史（``_broadcast`` 收件箱），最新在前。"""
    return receive_messages("_broadcast")


__all__ = ["BROADCAST_DIR", "MESSAGE_TYPES", "Message", "broadcast",
           "get_broadcast_messages", "list_agents", "mark_read", "queue_root",
           "receive_messages", "send_message"]