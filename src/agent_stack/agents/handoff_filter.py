"""Handoff 协议层：类型化交接载荷 + input_filter 式上下文裁剪。

来源与定位
----------
设计借两处成熟实现，stdlib 重写，无代码复制：

* OpenAI Agents SDK（MIT）的 handoff ``input_filter``：交接时不把全量
  历史原样塞给接收方，而是经一层显式过滤决定接收方看见什么。
  本模块把这层过滤做成纯函数 + 保留策略，裁剪了什么必须在结果里
  列明，**不静默丢**——接收方（和审计）要知道自己没看见什么。
* stablyai/orca（MIT）的 ``worker_done`` 语义：完成消息必须同时带
  ``taskId`` 与 ``dispatchId``，``outcome`` 只有 ``succeeded|failed``，
  双 ID 构成恰好一次（exactly-once）的幂等键，重复投递可去重。

与现有交接面的分工（不要混淆三层）：

* ``contracts/handoff.py`` + ``agents/handoff.py``：会话级交接包
  （12 必填段、指纹、drift 校验），管"干到一半的活交给下一个会话"。
* ``flow/quad_handoff.py``：自由文本提取层，从 assembler 报告小节
  保守抠出 decisions/risks/open_questions 等 typed 字段。
* 本模块：**协议层**。载荷形状、校验、幂等键、接收方上下文裁剪。
  它不解析自由文本、不落盘、不调用模型；quad_handoff 抠出的字段
  可以直接组装成 ``HandoffPayload``，Orca driver 回收的
  ``worker_done`` 也可以映射进来（``from_dict`` 认 camelCase 别名）。

落权不变：handoff 在本项目不是模型自由转移的工具。谁交接、交给谁、
预算多少由控制面决定；本模块只保证交接内容形状合法、裁剪可审计、
完成信号可去重。接收方拿到裁剪后上下文不等于任务完成，仍过
确定性验证与 checker。

接线（第四批已落地）：``flow/quad_handoff.build_handoff`` 附加
``payload`` 键，父级整合默认用 ``parent_context`` 的裁剪 context 作子节点
summary（``AGENT_STACK_HANDOFF_FILTER=off`` 可关）；
Orca driver 用 ``WorkerDoneLedger.claim`` 做 worker_done 重复
投递去重（只认第一次，重复记 meta）。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from agent_stack.core import token_count as TC

__all__ = [
    "OUTCOMES", "WORKER_DONE_OUTCOMES", "HandoffPayload",
    "HandoffValidationError", "FilterPolicy", "FilteredHandoff",
    "validate_payload", "validate_worker_done", "idempotency_key",
    "WorkerDoneLedger", "render_handoff", "filter_handoff",
]

#: 一般交接的合法 outcome。worker_done 更严，只许 succeeded/failed：
#: "干完了但结果差"也是 succeeded（问题写进 summary/risks），
#: failed 只表示 worker 没能完成（无权限、环境坏等）。
OUTCOMES = ("succeeded", "failed", "blocked", "cancelled", "in_progress")
WORKER_DONE_OUTCOMES = ("succeeded", "failed")

_TOOL_ROLES = ("tool", "function", "tool_result")


class HandoffValidationError(ValueError):
    """交接载荷不合法。errors 逐条列明，不只报第一条。"""

    def __init__(self, errors: list[str]):
        self.errors = tuple(errors)
        super().__init__("handoff 校验失败：" + "；".join(errors))


def _str_tuple(value) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    return tuple(str(v) for v in value if str(v).strip())


@dataclass(frozen=True)
class HandoffPayload:
    """一次交接的类型化载荷。字段对齐 typed handoff 与 Orca worker_done。

    ``decisions``/``risks``/``open_questions`` 与 quad_handoff 的
    同名字段一致；``files_modified`` 对齐 Orca 的 files-modified；
    ``task_id``+``dispatch_id`` 是完成信号的双 ID（见模块头）。
    """

    from_unit: str = ""
    to_unit: str = ""
    task_id: str = ""
    dispatch_id: str = ""
    outcome: str = ""
    summary: str = ""
    files_modified: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    risks: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    #: 历史对话 [{role, content}]，裁剪时只留最近 N 条。
    history: tuple[dict, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, d: dict) -> "HandoffPayload":
        """从 dict 组装；认 snake_case 与 Orca 式 camelCase 别名。"""
        if not isinstance(d, dict):
            raise HandoffValidationError([f"载荷不是 dict：{type(d).__name__}"])

        def pick(*names):
            for n in names:
                if d.get(n) not in (None, ""):
                    return d[n]
            return ""

        history = d.get("history") or ()
        return cls(
            from_unit=str(pick("from_unit", "fromUnit") or ""),
            to_unit=str(pick("to_unit", "toUnit") or ""),
            task_id=str(pick("task_id", "taskId") or ""),
            dispatch_id=str(pick("dispatch_id", "dispatchId") or ""),
            outcome=str(pick("outcome") or ""),
            summary=str(pick("summary", "body") or ""),
            files_modified=_str_tuple(pick("files_modified", "filesModified",
                                           "files")),
            decisions=_str_tuple(d.get("decisions")),
            risks=_str_tuple(d.get("risks")),
            open_questions=_str_tuple(pick("open_questions", "openQuestions")),
            assumptions=_str_tuple(d.get("assumptions")),
            evidence_refs=_str_tuple(pick("evidence_refs", "evidenceRefs",
                                          "evidence")),
            history=tuple(dict(h) for h in history if isinstance(h, dict)),
        )

    def to_dict(self) -> dict:
        return {
            "from_unit": self.from_unit, "to_unit": self.to_unit,
            "task_id": self.task_id, "dispatch_id": self.dispatch_id,
            "outcome": self.outcome, "summary": self.summary,
            "files_modified": list(self.files_modified),
            "decisions": list(self.decisions), "risks": list(self.risks),
            "open_questions": list(self.open_questions),
            "assumptions": list(self.assumptions),
            "evidence_refs": list(self.evidence_refs),
            "history": [dict(h) for h in self.history],
        }


def _id_errors(payload: HandoffPayload) -> list[str]:
    errors = []
    for name in ("task_id", "dispatch_id"):
        value = str(getattr(payload, name) or "").strip()
        if not value:
            errors.append(f"缺 {name}（worker_done 必须双 ID 齐全）")
        elif any(c.isspace() for c in value) or ":" in value:
            errors.append(f"{name} 含空白或冒号，幂等键会歧义：{value!r}")
    return errors


def validate_payload(payload: HandoffPayload) -> list[str]:
    """一般交接校验，返回错误列表（空 = 合法）。不抛异常。"""
    errors: list[str] = []
    if not str(payload.from_unit or "").strip():
        errors.append("缺 from_unit（交接来源必须可审计）")
    if payload.outcome and payload.outcome not in OUTCOMES:
        errors.append(f"outcome 不合法：{payload.outcome!r}"
                      f"（合法值 {OUTCOMES}）")
    # 双 ID 要么都给（完成信号）要么都不给（普通交接）；只给一个是
    # 半成品信号，必须报错而不是当普通交接放行。
    has_task = bool(str(payload.task_id or "").strip())
    has_dispatch = bool(str(payload.dispatch_id or "").strip())
    if has_task or has_dispatch:
        errors.extend(_id_errors(payload))
    return errors


def validate_worker_done(payload: HandoffPayload) -> None:
    """worker_done 严格校验：双 ID 齐全 + outcome 二值。不合法抛错。"""
    errors = _id_errors(payload)
    if payload.outcome not in WORKER_DONE_OUTCOMES:
        errors.append(f"worker_done outcome 必须是 "
                      f"{WORKER_DONE_OUTCOMES}，收到 {payload.outcome!r}")
    if errors:
        raise HandoffValidationError(errors)


def idempotency_key(payload: HandoffPayload) -> str:
    """恰好一次幂等键。缺双 ID 明确报错，不生成半截键。"""
    errors = _id_errors(payload)
    if errors:
        raise HandoffValidationError(errors)
    return f"worker_done:{payload.task_id.strip()}:{payload.dispatch_id.strip()}"


class WorkerDoneLedger:
    """worker_done 恰好一次账本（纯内存，落盘由调用方负责）。

    ``claim`` 首次返回 True，同一双 ID 重复投递返回 False——
    调用方据此跳过重复处理，而不是重复合并/重复记账。
    """

    def __init__(self, seen=()):
        self._seen: set[str] = set(seen)

    def claim(self, payload: HandoffPayload) -> bool:
        validate_worker_done(payload)
        key = idempotency_key(payload)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True

    def seen_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._seen))


@dataclass(frozen=True)
class FilterPolicy:
    """接收方上下文裁剪策略。预算单位是字符当量（与 context_budget、
    session 回放一致，走 core/token_count 计量：默认字符口径，
    AGENT_STACK_TOKENIZER=tiktoken 时真 token×4 折算）。"""

    budget_chars: int = 6000
    history_keep: int = 10
    strip_tool_results: bool = True
    #: summary 单独上限；None = 只受总预算约束。
    summary_max_chars: int | None = None


@dataclass(frozen=True)
class FilteredHandoff:
    """裁剪结果。dropped/truncated 显式列明裁了什么，不静默丢。"""

    payload: HandoffPayload
    context: str
    dropped: tuple[str, ...] = ()
    truncated: tuple[str, ...] = ()
    original_chars: int = 0
    over_budget: bool = False
    #: 本次裁剪的计量口径标记（core/token_count.counting_mode）：
    #: chars / tiktoken:<编码> / chars(degraded: …)，降级不静默。
    counting_mode: str = "chars"

    @property
    def rendered_chars(self) -> int:
        return len(self.context)


def render_handoff(payload: HandoffPayload) -> str:
    """确定性渲染接收方上下文。顺序即优先级：结论、文件、决策在前。"""
    lines = [
        f"【交接 {payload.from_unit or '?'} → {payload.to_unit or '?'}"
        f" · outcome={payload.outcome or '未声明'}"
        + (f" · task={payload.task_id} dispatch={payload.dispatch_id}"
           if payload.task_id else "") + "】",
    ]
    if payload.summary:
        lines.append(f"## 摘要\n{payload.summary}")
    for title, items in (
            ("改动文件", payload.files_modified),
            ("决策", payload.decisions),
            ("风险", payload.risks),
            ("未决问题", payload.open_questions),
            ("假设", payload.assumptions),
            ("证据", payload.evidence_refs)):
        if items:
            lines.append(f"## {title}\n" + "\n".join(f"- {x}" for x in items))
    if payload.history:
        rows = [f"[{h.get('role', '?')}] {h.get('content', '')}"
                for h in payload.history]
        lines.append("## 历史对话（节选）\n" + "\n".join(rows))
    return "\n\n".join(lines)


def _strip_tool_history(history, dropped: list[str]) -> tuple[dict, ...]:
    out = []
    for h in history:
        role = str(h.get("role") or "")
        content = str(h.get("content") or "")
        if role in _TOOL_ROLES and content:
            dropped.append(f"history 工具结果剥离（{role}，{len(content)} 字符）")
            out.append({**h, "content": f"[工具结果已剥离，{len(content)} 字符]"})
        else:
            out.append(dict(h))
    return tuple(out)


def _apply_history_policy(cur, policy, dropped: list[str]):
    # 1) 历史只留最近 N 条 + 工具结果剥离（与预算无关的先行策略）。
    if len(cur.history) > policy.history_keep:
        n = len(cur.history) - policy.history_keep
        dropped.append(f"history 最早 {n} 条（只留最近 {policy.history_keep} 条）")
        cur = replace(cur, history=cur.history[-policy.history_keep:]
                      if policy.history_keep else ())
    if policy.strip_tool_results and cur.history:
        cur = replace(cur, history=_strip_tool_history(cur.history, dropped))
    return cur


def _cap_summary(cur, policy, truncated: list[str]):
    # 2) summary 单独上限。字符口径走旧路径逐字节不变；真计数口径
    # 按字符当量量、截断后连标记一起压回上限内。
    if (policy.summary_max_chars is None
            or TC.measure(cur.summary) <= policy.summary_max_chars):
        return cur
    if not TC.using_tokenizer():
        cut = len(cur.summary) - policy.summary_max_chars
        truncated.append(f"summary 截断 {cut} 字符（上限 "
                         f"{policy.summary_max_chars}）")
        return replace(cur, summary=cur.summary[:policy.summary_max_chars]
                       + f"…[summary 截断 {cut} 字符]")
    cut = TC.measure(cur.summary) - policy.summary_max_chars
    truncated.append(f"summary 截断 {cut} 字符当量（上限 "
                     f"{policy.summary_max_chars}）")
    suffix = f"…[summary 截断 {cut} 字符当量]"
    keep = TC.clip_units(
        cur.summary,
        max(0, policy.summary_max_chars - TC.measure(suffix) + 1))
    return replace(cur, summary=keep[:-1] + suffix
                   if keep.endswith("…") else keep + suffix)


def _trim_low_priority_fields(cur, policy, dropped: list[str], over):
    # 3) 总预算：先逐条裁低优先级段，再截 summary，最后才裁 risks。
    # risks 是父级整合决策的第一信息（限流/未验证边界），旧顺序
    # 在 summary 还占着几千字时先把 risks 尾条裁掉，保真方向反了。
    for field_name in ("history", "evidence_refs", "assumptions",
                       "open_questions"):
        while over(cur) > 0 and getattr(cur, field_name):
            items = getattr(cur, field_name)
            if field_name == "history":
                dropped.append("history 最早 1 条（预算裁剪）")
                cur = replace(cur, history=items[1:])
            else:
                dropped.append(f"{field_name} 尾条：{items[-1][:60]}")
                cur = replace(cur, **{field_name: items[:-1]})
    return cur


def _trim_summary_budget(cur, policy, over, truncated: list[str]):
    if over(cur) <= 0 or not cur.summary:
        return cur
    if not TC.using_tokenizer():
        keep = max(0, len(cur.summary) - over(cur) - 24)
        cut = len(cur.summary) - keep
        if cut > 0:
            truncated.append(f"summary 截断 {cut} 字符（总预算 "
                             f"{policy.budget_chars}）")
            return replace(cur, summary=cur.summary[:keep]
                           + f"…[summary 截断 {cut} 字符]")
        return cur
    suffix = "…[summary 截断 字符当量]"
    room = TC.measure(cur.summary) - over(cur) - TC.measure(suffix)
    kept = TC.clip_units(cur.summary, max(0, room + 1))
    cut = TC.measure(cur.summary) - TC.measure(kept)
    if cut <= 0:
        return cur
    truncated.append(f"summary 截断 {cut} 字符当量（总预算 "
                     f"{policy.budget_chars}）")
    return replace(
        cur, summary=(kept[:-1] if kept.endswith("…") else kept)
        + f"…[summary 截断 {cut} 字符当量]")


def _trim_risks_budget(cur, over, dropped: list[str]):
    while over(cur) > 0 and cur.risks:
        dropped.append(f"risks 尾条：{cur.risks[-1][:60]}")
        cur = replace(cur, risks=cur.risks[:-1])
    return cur


def filter_handoff(payload: HandoffPayload,
                   policy: FilterPolicy | None = None) -> FilteredHandoff:
    """按策略裁剪接收方上下文。

    保留优先级（高→低）：outcome / files_modified / decisions
    **必留，永不裁**（哪怕单独超预算也保留并标 ``over_budget``，
    因为丢了它们接收方会误判完成状态）；risks 次之——先裁
    history/evidence/assumptions/open_questions 并截断 summary，
    仍超预算才从尾部裁 risks 并逐条记进 ``dropped``。
    """
    policy = policy or FilterPolicy()
    if policy.budget_chars <= 0:
        raise ValueError(f"budget_chars 必须为正：{policy.budget_chars}")
    if policy.history_keep < 0:
        raise ValueError(f"history_keep 不能为负：{policy.history_keep}")
    original = render_handoff(payload)
    dropped: list[str] = []
    truncated: list[str] = []
    cur = _apply_history_policy(payload, policy, dropped)
    cur = _cap_summary(cur, policy, truncated)

    def over(state) -> int:
        return TC.measure(render_handoff(state)) - policy.budget_chars

    cur = _trim_low_priority_fields(cur, policy, dropped, over)
    cur = _trim_summary_budget(cur, policy, over, truncated)
    cur = _trim_risks_budget(cur, over, dropped)

    context = render_handoff(cur)
    return FilteredHandoff(
        payload=cur, context=context, dropped=tuple(dropped),
        truncated=tuple(truncated), original_chars=len(original),
        over_budget=TC.measure(context) > policy.budget_chars,
        counting_mode=TC.counting_mode())
