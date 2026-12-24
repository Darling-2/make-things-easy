"""flows —— agent 间通信的方向性权限矩阵与群地址语义（gateways/message 层）。

来源与定位
----------
形状借两处成熟设计（均为 MIT，本模块是设计移植、stdlib 重写）：

- Agency Swarm 的 ``communication_flows``：通信不是默认全通，而是
  程序声明的方向边（``coordinator > worker`` 只许单向），agent 只能
  沿声明过的边发消息。这是本项目"程序声明、模型执行"形态在通信面
  的对应物——谁能跟谁说话由控制面定，不由模型临场决定。
- Orca（stablyai/orca）编排层的群地址：``@all`` / ``@idle`` /
  ``@<agent>`` / ``@worktree:<id>``，且完成类消息（``worker_done``）
  **禁止群发**——完成信号必须点对点带任务/派发 ID，群发会让认领
  关系不可审计。

纪律
----
- **默认拒绝**：未声明的边一律不许发。通配必须显式写（``*>coordinator``
  或 ``coordinator>*``），不写就没有，不存在隐式全通。
- **方向性**：``a>b`` 不蕴含 ``b>a``；双向要写两条。
- **纯逻辑无 IO**：本模块不读配置、不碰队列文件。接线（第二批已落）：
  ``queue.send`` 入队前过 ``policy.check_message``——传 ``policy``
  参数或设环境变量 ``AGENT_STACK_COMM_FLOWS`` 启用，默认关、关时
  行为与接线前一致；拒绝抛 ``queue.CommunicationDenied`` 不落盘。
  群地址展开仍是调用方职责：先 ``parse_address`` 再用
  ``resolve_group`` 展开成员，逐个收件人再过一遍 ``can_send``。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

WILDCARD = "*"

#: 完成类消息类型：必须点对点，禁止群发（Orca worker_done 语义）。
COMPLETION_TYPES = frozenset({
    "worker_done", "task_completed", "task_done", "completed", "done",
    "result", "delivery",
})

#: 群地址的保留名：@all 全体、@idle 空闲者；其余 @x 按 agent 名/角色解。
GROUP_ALL = "all"
GROUP_IDLE = "idle"


@dataclass(frozen=True)
class Address:
    """解析后的收件地址。``kind``: direct / all / idle / agent / worktree。"""

    kind: str
    value: str = ""

    @property
    def is_group(self) -> bool:
        return self.kind != "direct"

    def __str__(self) -> str:
        if self.kind == "direct":
            return self.value
        if self.kind == "worktree":
            return f"@worktree:{self.value}"
        return f"@{self.value or self.kind}"


def parse_address(raw: str) -> Address:
    """``"worker-1"`` → direct；``"@all"``/``"@idle"`` → 群；
    ``"@codex"`` → 按 agent 名群发；``"@worktree:<id>"`` → 工作区群。
    空地址抛 ValueError（发给谁都不知道的消息不许进队列）。"""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("收件地址为空")
    if not s.startswith("@"):
        return Address(kind="direct", value=s)
    body = s[1:].strip()
    if not body:
        raise ValueError("群地址为空（只有 @）")
    if body == GROUP_ALL:
        return Address(kind="all", value=GROUP_ALL)
    if body == GROUP_IDLE:
        return Address(kind="idle", value=GROUP_IDLE)
    if body.startswith("worktree:"):
        wid = body[len("worktree:"):].strip()
        if not wid:
            raise ValueError("@worktree: 缺工作区 id")
        return Address(kind="worktree", value=wid)
    return Address(kind="agent", value=body)


def validate_message(recipient: str, message_type: str) -> tuple[bool, str]:
    """消息级规则校验（与权限矩阵正交）：完成类消息禁止群发。

    返回 ``(允许, 理由)``；允许时理由为空串。
    """
    try:
        addr = parse_address(recipient)
    except ValueError as exc:
        return False, str(exc)
    if addr.is_group and str(message_type or "").strip().lower() \
            in COMPLETION_TYPES:
        return False, (f"完成类消息 {message_type!r} 禁止群发到 {addr}："
                       "完成信号必须点对点（带任务/派发标识才可审计）")
    return True, ""


def resolve_group(address: Address, members: Iterable[str], *,
                  idle: Iterable[str] = (),
                  agent_of: Mapping[str, str] | None = None,
                  worktree_of: Mapping[str, str] | None = None,
                  exclude: str = "") -> list[str]:
    """把群地址展开为成员名单（纯函数，成员表由调用方提供）。

    ``agent_of``：成员 → agent 名/角色（``@codex`` 按它匹配）；
    ``worktree_of``：成员 → 工作区 id。``exclude`` 排除发送者自己
    （群发不该发给自己）。direct 地址原样返回单元素列表。
    结果去重且保序（按 members 顺序）。
    """
    member_list = [str(m) for m in members]
    if address.kind == "direct":
        return [address.value]
    if address.kind == "all":
        picked = member_list
    elif address.kind == "idle":
        idle_set = {str(m) for m in idle}
        picked = [m for m in member_list if m in idle_set]
    elif address.kind == "agent":
        mapping = agent_of or {}
        picked = [m for m in member_list
                  if str(mapping.get(m, "")) == address.value]
    elif address.kind == "worktree":
        mapping = worktree_of or {}
        picked = [m for m in member_list
                  if str(mapping.get(m, "")) == address.value]
    else:
        picked = []
    out: list[str] = []
    for m in picked:
        if m and m != exclude and m not in out:
            out.append(m)
    return out


def _parse_flow(raw) -> tuple[str, str]:
    """一条 flow 声明 → ``(sender, recipient)``。

    接受 ``"a>b"`` / ``"a -> b"`` 字符串、``("a", "b")`` 元组、
    ``{"from": "a", "to": "b"}`` / ``{"sender":..,"recipient":..}`` dict。
    形状非法抛 ValueError——权限声明写错必须当场炸，不能静默少一条边
    或多一条边。
    """
    if isinstance(raw, str):
        s = raw.strip()
        for sep in ("->", ">"):
            if sep in s:
                left, _, right = s.partition(sep)
                sender, recipient = left.strip(), right.strip()
                break
        else:
            raise ValueError(f"flow 声明缺方向符（应为 'a>b'）: {raw!r}")
    elif isinstance(raw, Mapping):
        sender = str(raw.get("from") or raw.get("sender") or "").strip()
        recipient = str(raw.get("to") or raw.get("recipient") or "").strip()
    elif isinstance(raw, (tuple, list)) and len(raw) == 2:
        sender, recipient = str(raw[0]).strip(), str(raw[1]).strip()
    else:
        raise ValueError(f"flow 声明形状非法: {raw!r}")
    if not sender or not recipient:
        raise ValueError(f"flow 声明端点为空: {raw!r}")
    return sender, recipient


class CommunicationPolicy:
    """方向性通信权限矩阵。默认拒绝未声明边，通配必须显式声明。

    >>> policy = CommunicationPolicy(["coordinator>worker",
    ...                               "worker>coordinator", "*>auditor"])
    >>> policy.can_send("worker", "coordinator")[0]
    True
    >>> policy.can_send("worker", "worker-2")[0]
    False
    """

    def __init__(self, flows: Iterable = (), *,
                 allow_self: bool = False) -> None:
        self._edges: set[tuple[str, str]] = {_parse_flow(f) for f in flows}
        self.allow_self = bool(allow_self)

    @property
    def edges(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._edges))

    def can_send(self, sender: str, recipient: str) -> tuple[bool, str]:
        """``(允许, 理由)``。群地址收件人按字面边判定：要群发必须
        显式声明 ``sender>@all``（或 ``sender>*``）这类边，展开后的
        每个成员再逐个过本判定（接线方职责，见模块 docstring）。"""
        s = str(sender or "").strip()
        r = str(recipient or "").strip()
        if not s or not r:
            return False, "发送者或收件人为空"
        if s == r and not self.allow_self:
            return False, f"不许给自己发消息: {s}（allow_self 未开启）"
        for a, b in ((s, r), (WILDCARD, r), (s, WILDCARD),
                     (WILDCARD, WILDCARD)):
            if (a, b) in self._edges:
                return True, ""
        return False, (f"未声明的通信边: {s} > {r}"
                       "（默认拒绝；要放行请在 flows 里显式声明）")

    def check_message(self, sender: str, recipient: str,
                      message_type: str = "") -> tuple[bool, str]:
        """权限矩阵 + 消息级规则的一站式校验（接线方入队前调用）。"""
        ok, reason = validate_message(recipient, message_type)
        if not ok:
            return False, reason
        return self.can_send(sender, recipient)


__all__ = [
    "WILDCARD", "COMPLETION_TYPES", "GROUP_ALL", "GROUP_IDLE",
    "Address", "parse_address", "validate_message", "resolve_group",
    "CommunicationPolicy",
]
