"""agent 间通信网关 —— 队列的**数据层**。

范围声明（诚实，不假装）
------------------------
这里放的是"消息长什么样、落在哪、怎么认领、怎么回写状态"。
**投递循环仍在 `scripts/agent-bridge.py`**（1523 行）——它同时管进程生命周期、
会话拉起、深度闸门与小时熔断，混了 `runtime/` 的职责。把它整体搬进来
需要先拆进程管理，那是迁移第 4 步的事。

所以这个模块现在做两件事：
1. 给新代码（`flow/`、`gateways/external`）一个**稳定、可测**的队列接口，
   不用 import 1523 行的 bridge；
2. 把队列的**磁盘契约**写成代码，让"消息有哪几个键"这件事只有一处定义。

磁盘契约
--------
```
~/.hermes/autonomous/message_queue/<recipient>/<message_id>.json
```
基础字段（第三方 `agent_communication.py` 写的）：
`sender / recipient / type / content / timestamp / priority / message_id / read`

控制面追加的字段（bridge 与 tell 写的）：
`state / claimed_at / attempts / worker / worker_pid / started_at /
 finished_at / error / verify_commands`

**只有 `request` 与 `task_assignment` 会拉起会话**。这条口径写在
`contracts.MessageType.triggering()` 里，本模块只引用，不重定义——
重定义过一次，后果是 backlog 恒为 0、队列"看起来永远健康"。
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote

from agent_stack.contracts import MessageType
from agent_stack.runtime.paths import hermes_dir as _hermes_dir
from agent_stack.gateways.message import denial_ledger as _DENIAL
from agent_stack.gateways.message.flows import (
    CommunicationPolicy, deny_category, parse_address, subject_kind)
from agent_stack.store.jsonio import atomic_json


class CommunicationDenied(PermissionError):
    """通信权限矩阵拒绝入队。``reason`` 是 flows 给出的人读理由，
    ``category`` 是 flows.deny_category 稳定分类。``ledger_error``
    非空表示拒绝事件落账失败（第六十八批）：拒绝照常成立、
    消息不入队，只是这次拒绝不在账上，调用方据此明说，
    不把账本故障误判成可重试入队的基础设施错误。"""

    def __init__(self, reason: str, *,
                 ledger_error: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.category = deny_category(reason)
        self.ledger_error = ledger_error


def _env_policy() -> CommunicationPolicy | None:
    """环境变量声明的通信矩阵。未设/为空 = 不启用（行为与接线前一致）。

    ``AGENT_STACK_COMM_FLOWS="coordinator>worker,worker>coordinator"``
    （逗号或分号分隔）。声明写错当场 ValueError——权限配置坏了必须
    炸出来，不能静默退回全通。
    """
    raw = os.environ.get("AGENT_STACK_COMM_FLOWS", "").strip()
    if not raw:
        return None
    flows = [s.strip() for s in raw.replace(";", ",").split(",") if s.strip()]
    return CommunicationPolicy(flows) if flows else None

# 队列里"活着"的状态：这些消息正在被处理，GC 不许动
LIVE_STATES = {"claimed", "running"}
# 终态：不会再被重试
DONE_STATES = {"succeeded", "failed_terminal"}


def queue_root() -> Path:
    return Path(os.environ.get("AGENT_STACK_QUEUE")
                or (_hermes_dir() / "autonomous" / "message_queue"))


@dataclass(frozen=True)
class QueuedMessage:
    """一条队列消息。`raw` 保留原样，回写时用它做基底——
    丢掉未知字段会让第三方写的键（比如平台回执）消失。"""

    recipient: str = ""
    message_id: str = ""
    sender: str = ""
    type: str = MessageType.REQUEST.value
    content: str = ""
    priority: str = "normal"
    timestamp: str = ""
    read: bool = False
    state: str = ""
    attempts: int = 0
    path: Path | None = None
    raw: dict = field(default_factory=dict)

    @property
    def sender_kind(self) -> str:
        """发送者主体类（local/a2a/trigger/tool-approval/invalid），
        与 flows 矩阵同一口径；落盘的 ``sender_kind`` 字段优先，
        旧消息无字段时按 sender 标注现算。"""
        return str(self.raw.get("sender_kind") or subject_kind(self.sender))

    @property
    def recipient_kind(self) -> str:
        """收件人主体类；群地址为 ``group:<群类>``（如
        ``group:subject``），口径与 flows.parse_address 一致。"""
        stamped = str(self.raw.get("recipient_kind") or "")
        if stamped:
            return stamped
        try:
            addr = parse_address(self.recipient)
        except ValueError:
            return "invalid"
        return subject_kind(self.recipient) if addr.kind == "direct" \
            else f"group:{addr.kind}"

    @property
    def triggering(self) -> bool:
        return self.type in MessageType.triggering()

    @property
    def live(self) -> bool:
        return self.state in LIVE_STATES

    @classmethod
    def from_file(cls, p: Path) -> "QueuedMessage | None":
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(d, dict):
            return None
        return cls(
            recipient=str(d.get("recipient") or p.parent.name),
            message_id=str(d.get("message_id") or p.stem),
            sender=str(d.get("sender") or ""),
            type=str(d.get("type") or MessageType.REQUEST.value),
            content=str(d.get("content") or ""),
            priority=str(d.get("priority") or "normal"),
            timestamp=str(d.get("timestamp") or ""),
            read=bool(d.get("read")),
            state=str(d.get("state") or ""),
            attempts=int(d.get("attempts") or 0),
            path=p, raw=d,
        )


#: Windows 非法文件名字符 + 路径分隔符。主体收件人
#: ``a2a:<card>`` / ``trigger:<name>`` 含冒号，直接作目录名在
#: Windows 抛 WinError 123；含 ``/`` 的收件人还会逃出队列根。
_UNSAFE_DIR_CHARS = set('<>:"/\\|?*')
_RESERVED_DIR_NAMES = {"con", "prn", "aux", "nul"} | {
    f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)}


def _recipient_dir(recipient: str) -> str:
    """收件人 → 队列子目录名。安全名原样（磁盘契约不变）；
    不安全名 percent-encode（``%`` 本身也编码，读面可逆）。"""
    name = str(recipient)
    if (name and name not in (".", "..")
            and not any(c in _UNSAFE_DIR_CHARS or ord(c) < 32
                        for c in name)
            and name == name.strip() and not name.endswith(".")
            and name.split(".")[0].casefold()
            not in _RESERVED_DIR_NAMES
            and "%" not in name):
        return name
    return quote(name, safe="")


# ── 读 ──────────────────────────────────────────────────────
def inbox(recipient: str, *, limit: int = 50,
          root: Path | None = None) -> list[QueuedMessage]:
    """某个收件箱的消息，按时间倒序（最新在前）。坏文件跳过，不报错。"""
    d = (root or queue_root()) / _recipient_dir(recipient)
    out: list[QueuedMessage] = []
    try:
        files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime,
                       reverse=True)
    except OSError:
        return out
    for p in files[:limit]:
        m = QueuedMessage.from_file(p)
        if m is not None:
            out.append(m)
    return out


def pending(recipient: str, *, root: Path | None = None) -> list[QueuedMessage]:
    """可执行的触发类消息：未读、未认领、类型会拉起会话。"""
    return [m for m in inbox(recipient, limit=200, root=root)
            if m.triggering and not m.read and not m.state]


def counts(root: Path | None = None) -> dict[str, int]:
    r = root or queue_root()
    out: dict[str, int] = {}
    try:
        for p in sorted(r.iterdir()):
            if p.is_dir():
                out[unquote(p.name)] = len(list(p.glob("*.json")))
    except OSError:  # noqa: swallow（队列根不可读时返回空统计）
        pass
    return out


# ── 写 ──────────────────────────────────────────────────────
def _atomic(p: Path, d: dict) -> None:
    atomic_json(p, d)


def send(recipient: str, content: str, *, sender: str = "agent-stack",
         type: str = MessageType.REQUEST.value, priority: str = "normal",
         extra: dict | None = None, root: Path | None = None,
         policy: CommunicationPolicy | None = None) -> QueuedMessage:
    """投一条消息。

    **必须写 `.wake`**：`agent-bridge.path` 用 inotify 监听队列目录，
    而 inotify 对该目录的**非递归**监听看不到子目录里新写的文件。
    不敲门的话消息会一直躺在队列里，直到别的原因触发一次投递——
    表现为"消息发出去了但对方一直没动"。

    **通信权限矩阵（可选，默认关）**：传 ``policy`` 或设环境变量
    ``AGENT_STACK_COMM_FLOWS``（见 ``_env_policy``）后，入队前先过
    ``flows.CommunicationPolicy.check_message``：未声明的方向边拒绝、
    完成类消息（worker_done 等）禁止群发，拒绝抛
    ``CommunicationDenied``，消息不入队、不敲门；拒绝事件本身
    落拒绝账本（第六十八批 denial_ledger，与队列同根、
    ``AGENT_STACK_COMM_DENIAL_LEDGER=off`` 可关，正文只存
    指纹），落账失败挂 ``ledger_error`` 照常抛拒绝不放行。
    两者都不给时行为与接线前逐字节一致（无矩阵无拒绝、
    不建账本文件）。群地址展开仍是调用方职责（队列按收件人目录
    落盘，不做成员展开）；群发边须显式声明如 ``sender>@all``。
    矩阵启用时落盘额外标注 ``sender_kind``/``recipient_kind``
    （主体类，口径同 flows.parse_subject/parse_address），审计
    不必再猜标注属于哪类；``extra`` 不许覆盖这两键（同核心键）。
    """
    pol = policy if policy is not None else _env_policy()
    r = root or queue_root()
    if pol is not None:
        ok, reason = pol.check_message(str(sender), str(recipient),
                                       str(type))
        if not ok:
            ledger_error = ""
            try:
                _DENIAL.record_denial(
                    sender=str(sender), recipient=str(recipient),
                    type=str(type), priority=str(priority),
                    reason=reason, content=str(content),
                    queue_root=r)
            except OSError as exc:  # noqa: swallow（落账失败挂异常明说，拒绝照常成立不放行）
                ledger_error = f"{exc.__class__.__name__}: {exc}"
            raise CommunicationDenied(reason,
                                      ledger_error=ledger_error)
    mid = str(uuid.uuid4())
    d = {
        "sender": str(sender),
        "recipient": str(recipient),
        "type": str(type),
        "content": str(content),
        "priority": str(priority),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S",
                                   time.gmtime()) + ".000000+00:00",
        "message_id": mid,
        "read": False,
    }
    if pol is not None:
        # 主体标注与矩阵一致：判定用的就是这两个类，落盘留痕。
        d["sender_kind"] = subject_kind(str(sender))
        addr = parse_address(str(recipient))
        d["recipient_kind"] = (subject_kind(str(recipient))
                               if addr.kind == "direct"
                               else f"group:{addr.kind}")
    if extra:
        d.update({k: v for k, v in extra.items() if k not in d})
    p = r / _recipient_dir(recipient) / f"{mid}.json"
    _atomic(p, d)
    wake(root=r)
    return QueuedMessage.from_file(p) or QueuedMessage(recipient=recipient,
                                                       message_id=mid)


#: 敲门静默失败只报一次（同一个进程里）。见 `wake()`。
_WAKE_QUIET = False


def wake(root: Path | None = None) -> bool:
    """敲门：先删后建 `.wake`，产生一次 inotify IN_CREATE。

    **不能只 write_text**。systemd 的 path 单元对队列目录是**非递归**监听，
    子目录里新写的消息文件它看不见；能可靠触发的只有"在被监听目录里**新建**
    一个直接子项"。而对已存在的文件 write_text 是**原地改内容**（modify，
    不是 create）——2026-11-02 实测这正是"send_message 一路返回成功、
    agent-bridge 的 journal 却一片空白"的根因。所以每次先 unlink 再 write，
    保证产生 create 事件，与运行时 `agent_communication._wake()` 同一套纪律。
    敲门坏了不该拖累发消息，所以不抛——但**必须让 stderr 看得见**：
    2026-11-02 那次"send_message 一路返回成功、agent-bridge 的 journal 却
    一片空白"就是这条通道静默失败的样子。同一进程只报一次，避免刷屏。
    """
    global _WAKE_QUIET
    r = root or queue_root()
    try:
        r.mkdir(parents=True, exist_ok=True)
        p = r / ".wake"
        try:
            p.unlink()
        except FileNotFoundError:  # noqa: BLE001  # noqa: swallow（没敲过就没有可删的）
            pass
        p.write_text(str(time.time()), encoding="utf-8")
        return True
    except OSError as exc:
        if not _WAKE_QUIET:
            _WAKE_QUIET = True
            print(f"! 敲门文件写不进 {r}（{type(exc).__name__}: {exc}）"
                  f"——消息要等到下一次轮询才被看见（本进程只报这一次）",
                  file=sys.stderr)
        return False


def mark_read(m: QueuedMessage) -> bool:
    """标记已读。**先 mark_read 再执行**（claim-then-execute）：
    反过来会让一条跑不通的消息被反复认领。"""
    if m.path is None:
        return False
    d = dict(m.raw)
    d["read"] = True
    try:
        _atomic(m.path, d)
        return True
    except OSError:
        return False


def set_state(m: QueuedMessage, state: str, **fields) -> bool:
    """回写状态。`raw` 做基底，未知字段保留。"""
    if m.path is None:
        return False
    d = dict(m.raw)
    d["state"] = str(state)
    d.update({k: v for k, v in fields.items() if v is not None})
    try:
        _atomic(m.path, d)
        return True
    except OSError:
        return False


# ── 委派深度 ────────────────────────────────────────────────
_HOPS_MARK = "[[hops:"


def hops_of(content: str) -> int:
    """从正文前 40 字符里读 `[[hops:N]]`。没有就 0。

    只读前 40 字符：正文里提到这个标记（比如讨论它）不该被当成深度。
    """
    head = str(content or "")[:40]
    if not head.startswith(_HOPS_MARK):
        return 0
    try:
        return int(head[len(_HOPS_MARK):head.index("]]")])
    except (ValueError, IndexError):
        return 0


def strip_hops(content: str) -> str:
    """去掉标记，返回正文。**只剥开头那一个**，不剥正文里的。"""
    s = str(content or "")
    if not s.startswith(_HOPS_MARK):
        return s
    i = s.find("]]")
    return s[i + 2:].lstrip() if i >= 0 else s


def with_hops(content: str, depth: int) -> str:
    return f"{_HOPS_MARK}{max(0, int(depth))}]] " + strip_hops(content)


def max_depth(default: int = 5) -> int:
    try:
        return int(os.environ.get("AGENT_STACK_MAX_DEPTH", "") or default)
    except ValueError:
        return default


__all__ = ["LIVE_STATES", "DONE_STATES", "QueuedMessage", "queue_root",
           "CommunicationDenied",
           "inbox", "pending", "counts", "send", "wake", "mark_read",
           "set_state", "hops_of", "strip_hops", "with_hops", "max_depth"]
