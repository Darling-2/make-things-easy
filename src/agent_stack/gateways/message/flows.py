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
- **主体类型**（第十五批）：本地主体是裸名（``coordinator``）；
  远端/外部主体带命名空间前缀，与系统内已有标注同一口径——
  ``a2a:<card>``（A2A 远端 agent，quad_runner 的 producer 标注）、
  ``trigger:<name>``（触发源，triggers 的 ``submitted_by`` 标注）、
  ``tool-approval`` / ``tool-approval:<role>``（工具审批主体，
  decision_gate 的 ``asked_by`` 标注）。类通配必须显式声明
  （``a2a:*>coordinator`` 只放行 a2a 类，不放行本地同名或
  trigger 类）；裸 ``a2a``/``trigger`` 不是合法主体（缺实例名），
  声明时当场炸。群地址同理扩 ``@a2a``/``@a2a:<card>``/
  ``@trigger``/``@trigger:<name>``/``@tool-approval``/
  ``@tool-approval:<role>``，完成类消息禁群发规则一并覆盖；
  群发边与展开后逐成员的直达边仍是两条声明（成员直达可用
  ``coordinator>a2a:*`` 一条覆盖全类）。
- **纯逻辑无 IO**：本模块不读配置、不碰队列文件。接线（第二批已落）：
  ``queue.send`` 入队前过 ``policy.check_message``——传 ``policy``
  参数或设环境变量 ``AGENT_STACK_COMM_FLOWS`` 启用，默认关、关时
  行为与接线前一致；拒绝抛 ``queue.CommunicationDenied`` 不落盘。
  群地址展开仍是调用方职责：先 ``parse_address`` 再用
  ``resolve_group`` 展开成员，逐个收件人再过一遍 ``can_send``。
- **拒绝分类词表**（第六十八批）：``deny_category`` 把拒绝
  理由文案映射为稳定分类（理由文案会演进，分类不漂移），
  拒绝账本（denial_ledger）落账与控制台复核共用同一口径。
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

#: 命名空间主体类：远端/外部主体与本地裸名分开判定，类通配
#: （``a2a:*``）只覆盖同类，不串类、不覆盖本地同名主体。
SUBJECT_KINDS = ("a2a", "trigger", "tool-approval")
#: 本地主体类（裸名，如 ``coordinator`` / ``worker-1``）。
LOCAL_KIND = "local"
#: 通配主体类（裸 ``*``，只在声明里合法）。
WILDCARD_KIND = "wildcard"

# 主体名不许含的字符：空白与声明/地址语法分隔符。名字里出现这些
# 多半是标注拼错，fail-closed 拒绝，不当成一个新主体放行。
_SUBJECT_BAD_CHARS = frozenset(" \t\r\n@>,;*")


@dataclass(frozen=True)
class Subject:
    """解析后的通信主体。``kind``: local / a2a / trigger /
    tool-approval / wildcard；``name`` 是实例名（本地主体即裸名，
    裸 ``tool-approval`` 与类通配 ``a2a:*`` 的 name 分别为 ``""``
    与 ``"*"``）。"""

    kind: str
    name: str = ""

    @property
    def raw(self) -> str:
        if self.kind == WILDCARD_KIND:
            return WILDCARD
        if self.kind == LOCAL_KIND:
            return self.name
        return f"{self.kind}:{self.name}" if self.name else self.kind

    @property
    def is_namespaced(self) -> bool:
        return self.kind in SUBJECT_KINDS

    @property
    def is_class_wildcard(self) -> bool:
        return self.is_namespaced and self.name == WILDCARD

    def __str__(self) -> str:
        return self.raw


def parse_subject(raw: str, *, allow_wildcard: bool = False) -> Subject:
    """主体标注 → ``Subject``。形状非法抛 ValueError（fail-closed）。

    ``"coordinator"`` → local；``"a2a:<card>"`` / ``"trigger:<name>"``
    / ``"tool-approval"`` / ``"tool-approval:<role>"`` → 对应类。
    裸 ``a2a``/``trigger`` 缺实例名非法；``a2a:`` 空实例名非法；
    未知前缀（``foo:bar``）按本地不透明名处理（旧标注兼容，且
    不会被任何类通配误放行）。``allow_wildcard`` 只给声明解析用：
    裸 ``*`` 与 ``kind:*`` 是声明语法，不是运行时主体。
    """
    s = str(raw or "").strip()
    if not s:
        raise ValueError("主体为空")
    if s.startswith("@"):
        raise ValueError(f"群地址不是主体: {s!r}")
    if s == WILDCARD:
        if allow_wildcard:
            return Subject(kind=WILDCARD_KIND)
        raise ValueError("通配 * 不是运行时主体（只许写在声明里）")
    kind, sep, name = s.partition(":")
    if sep and kind in SUBJECT_KINDS:
        if name == WILDCARD:
            if allow_wildcard:
                return Subject(kind=kind, name=WILDCARD)
            raise ValueError(f"类通配 {s!r} 不是运行时主体（只许写在声明里）")
        if not name:
            raise ValueError(f"主体 {kind}: 缺实例名")
        if any(c in _SUBJECT_BAD_CHARS for c in name):
            raise ValueError(f"主体实例名含非法字符: {s!r}")
        return Subject(kind=kind, name=name)
    if s in ("a2a", "trigger"):
        raise ValueError(f"裸 {s} 不是合法主体（须写 {s}:<实例名> 或 {s}:*）")
    if any(c in _SUBJECT_BAD_CHARS for c in s):
        raise ValueError(f"主体含非法字符: {s!r}")
    if s == "tool-approval":
        return Subject(kind="tool-approval")
    return Subject(kind=LOCAL_KIND, name=s)


def _subject_label(kind: str, name: str) -> str:
    """构造主体标注并校验实例名（标注生产方统一入口，避免各处
    手拼字符串拼出矩阵认不出的主体）。"""
    n = str(name or "").strip()
    if not n or any(c in _SUBJECT_BAD_CHARS or c == ":" for c in n):
        raise ValueError(f"{kind} 主体实例名非法: {name!r}")
    return f"{kind}:{n}"


def a2a_subject(card: str) -> str:
    """A2A 远端 agent 主体标注 ``a2a:<card>``。"""
    return _subject_label("a2a", card)


def trigger_subject(name: str) -> str:
    """触发源主体标注 ``trigger:<name>``（与 triggers 的
    ``submitted_by`` 同口径）。"""
    return _subject_label("trigger", name)


def tool_approval_subject(role: str = "") -> str:
    """工具审批主体标注：无 role 时裸 ``tool-approval``，
    有 role 时 ``tool-approval:<role>``（与 decision_gate 的
    ``asked_by`` 同口径）。"""
    return _subject_label("tool-approval", role) if str(role or "").strip() \
        else "tool-approval"


def subject_kind(raw: str) -> str:
    """主体标注的类；形状非法返回 ``"invalid"``（标注/审计用，
    不抛——判定路径请用 parse_subject 的 fail-closed 语义）。"""
    try:
        return parse_subject(raw).kind
    except ValueError:
        return "invalid"


@dataclass(frozen=True)
class Address:
    """解析后的收件地址。``kind``: direct / all / idle / agent /
    worktree / subject。subject 群的 ``value`` 是主体标注或类名
    （``@a2a`` → ``"a2a"`` 全类，``@a2a:<card>`` → 该实例）。"""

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
    """``"worker-1"``/``"a2a:<card>"`` → direct；``"@all"``/``"@idle"``
    → 群；``"@codex"`` → 按 agent 名群发；``"@worktree:<id>"`` →
    工作区群；``"@a2a"``/``"@a2a:<card>"``/``"@trigger"``/
    ``"@trigger:<name>"``/``"@tool-approval"``/
    ``"@tool-approval:<role>"`` → 主体类群。空地址/空实例名抛
    ValueError（发给谁都不知道的消息不许进队列）。"""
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
    kind, sep, name = body.partition(":")
    if kind in SUBJECT_KINDS:
        if sep and name == WILDCARD:
            raise ValueError(f"@{kind}:* 不是群地址（全类群发写 @{kind}）")
        if sep:
            parse_subject(body)  # 空/非法实例名当场炸，不静默成空群
        return Address(kind="subject", value=body)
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


def _idle_members(member_list: list[str], idle: Iterable[str]) -> list[str]:
    """展开 idle 群：成员在空闲集合内的保留（保序）。"""
    idle_set = {str(m) for m in idle}
    return [m for m in member_list if m in idle_set]


def _mapping_members(member_list: list[str],
                     mapping: Mapping[str, str] | None,
                     value: str) -> list[str]:
    """按 ``member -> 某属性`` 映射值等于目标值过滤成员。"""
    mapping = mapping or {}
    return [m for m in member_list
            if str(mapping.get(m, "")) == value]


def _subject_members(address: Address, member_list: list[str]) -> list[str]:
    """展开 subject 群：@a2a 全类 / 单实例 / tool-approval 各 role。

    成员标注形状非法的跳过（不猜它属于哪类）。
    """
    gkind, _, gname = address.value.partition(":")
    picked: list[str] = []
    for m in member_list:
        try:
            subj = parse_subject(m)
        except ValueError:  # noqa: swallow（成员标注非法不猜类别，跳过）
            continue
        if subj.kind == gkind and (not gname or subj.name == gname):
            picked.append(m)
    return picked


def _pick_group_members(address: Address, member_list: list[str], *,
                        idle: Iterable[str],
                        agent_of: Mapping[str, str] | None,
                        worktree_of: Mapping[str, str] | None) -> list[str]:
    """按群地址 kind 展开候选成员（未去重）；非群类型由调用方先行处理。"""
    if address.kind == "all":
        return list(member_list)
    if address.kind == "idle":
        return _idle_members(member_list, idle)
    if address.kind == "agent":
        return _mapping_members(member_list, agent_of, address.value)
    if address.kind == "worktree":
        return _mapping_members(member_list, worktree_of, address.value)
    if address.kind == "subject":
        return _subject_members(address, member_list)
    return []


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
    picked = _pick_group_members(
        address, member_list, idle=idle, agent_of=agent_of,
        worktree_of=worktree_of)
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
    # 端点形状校验：发送方必须是主体（群地址不能当发送者），
    # 收件方是主体或群地址；裸 a2a/trigger、空实例名、类通配
    # 写错（a2a:**）都在声明时当场炸，不留到运行时静默不匹配。
    parse_subject(sender, allow_wildcard=True)
    if recipient.startswith("@"):
        parse_address(recipient)
    else:
        parse_subject(recipient, allow_wildcard=True)
    return sender, recipient


def _sender_wildcards(s: str, subj) -> list[str]:
    """发送方匹配集：字面量、命名空间类通配（如 ``a2a:*``）与全局 ``*``。"""
    senders = [s]
    if subj.is_namespaced and subj.name:
        senders.append(f"{subj.kind}:{WILDCARD}")
    senders.append(WILDCARD)
    return senders


def _group_recipient_wildcards(r: str, addr: Address) -> list[str]:
    """群收件人匹配集：字面群地址、subject 全类（如 ``@a2a``）与全局 ``*``。"""
    recipients = [r]
    if addr.kind == "subject" and ":" in addr.value:
        recipients.append("@" + addr.value.partition(":")[0])
    recipients.append(WILDCARD)
    return recipients


def _subject_recipient_wildcards(r: str, rsubj) -> list[str]:
    """主体收件人匹配集：字面量、命名空间类通配与全局 ``*``。"""
    recipients = [r]
    if rsubj.is_namespaced and rsubj.name:
        recipients.append(f"{rsubj.kind}:{WILDCARD}")
    recipients.append(WILDCARD)
    return recipients


def _edge_allowed(senders: list[str], recipients: list[str],
                 edges: set[tuple[str, str]]) -> bool:
    """任一发送方/收件方组合命中已声明边即放行。"""
    for a in senders:
        for b in recipients:
            if (a, b) in edges:
                return True
    return False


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
        每个成员再逐个过本判定（接线方职责，见模块 docstring）。

        命名空间主体另认显式类通配边：``a2a:*>coordinator`` 放行
        任意 a2a 实例（不放行本地同名/trigger 类），
        ``coordinator>trigger:*`` 同理；主体类群 ``@a2a:<card>``
        认 ``sender>@a2a`` 全类群发边。裸 ``tool-approval`` 边只
        放行裸主体本身，各 role 要 ``tool-approval:*>`` 显式声明。
        主体标注形状非法（``a2a:`` 等）fail-closed 拒绝。"""
        s = str(sender or "").strip()
        r = str(recipient or "").strip()
        if not s or not r:
            return False, "发送者或收件人为空"
        if s == r and not self.allow_self:
            return False, f"不许给自己发消息: {s}（allow_self 未开启）"
        try:
            subj = parse_subject(s)
        except ValueError as exc:
            return False, f"发送者主体标注非法: {exc}"
        senders = _sender_wildcards(s, subj)
        if r.startswith("@"):
            try:
                addr = parse_address(r)
            except ValueError as exc:
                return False, f"收件群地址非法: {exc}"
            recipients = _group_recipient_wildcards(r, addr)
        else:
            try:
                rsubj = parse_subject(r)
            except ValueError as exc:
                return False, f"收件人主体标注非法: {exc}"
            recipients = _subject_recipient_wildcards(r, rsubj)
        if _edge_allowed(senders, recipients, self._edges):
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


#: 拒绝分类词表：undeclared_edge 未声明边、self_send 自发、
#: completion_group 完成类群发、invalid_subject 主体/群地址
#: 标注非法、empty_endpoint 端点为空、other 其余（新理由
#: 文案未归类时落 other，不丢行）。
DENY_CATEGORIES = ("undeclared_edge", "self_send",
                   "completion_group", "invalid_subject",
                   "empty_endpoint", "other")


def deny_category(reason: str) -> str:
    """拒绝理由 → DENY_CATEGORIES 稳定分类（账本/复核共用）。"""
    r = str(reason or "")
    if r.startswith("未声明的通信边"):
        return "undeclared_edge"
    if r.startswith("不许给自己发消息"):
        return "self_send"
    if "禁止群发" in r:
        return "completion_group"
    if "主体标注非法" in r or "群地址非法" in r:
        return "invalid_subject"
    if "为空" in r:
        return "empty_endpoint"
    return "other"


__all__ = [
    "WILDCARD", "COMPLETION_TYPES", "GROUP_ALL", "GROUP_IDLE",
    "DENY_CATEGORIES", "deny_category",
    "SUBJECT_KINDS", "LOCAL_KIND", "WILDCARD_KIND", "Subject",
    "parse_subject", "a2a_subject", "trigger_subject",
    "tool_approval_subject", "subject_kind",
    "Address", "parse_address", "validate_message", "resolve_group",
    "CommunicationPolicy",
]
