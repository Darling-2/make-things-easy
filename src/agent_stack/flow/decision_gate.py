"""Decision gate / escalation —— Orca 语义补全 needs-human 闭环。

来源与定位
----------
设计借 stablyai/orca（MIT）的编排语义：decision gate 是 coordinator
持有的问题，**阻塞对应 task 直到裁决**；worker 的 escalation（权限
提示）/ question 消息进 coordinator 收件箱，只有裁决者能放行。
本项目此前只有 needs-human 清单（`flow/human_actions.py`）：条目是
「该你来」的通知，resolve 只是打收据，**没有结构化问题/选项、没有
「未裁决则对应 unit 不推进」的阻塞语义、没有 ask/reply 线程**。
本模块补这三件，落权仍在程序侧：gate 的创建/裁决/超时都是确定性
状态转移，模型只能提问，不能给自己放行。

与既有面的分工（不重复造）：
  · needs-human 清单：通知出口。gate 默认**不**镜像进清单（不改变
    现有 list 行为）；`mirror_needs_human=True` 时才 append 一行
    带 sig 的条目让旧清单可见，裁决时同步收口该行。
  · quad_intervention：unit 的暂停/恢复/打回执行面。gate 只回答
    「这个 unit 现在能不能推进」（`can_advance` 安全点谓词），
    真正暂停仍走 intervention 的 pause 请求；本模块不碰 quad_runner。
  · human-actions 审计账本：gate 动作 append 同一账本
    （`~/life/human-actions.jsonl`），审计写不进去动作报失败，
    与 human_actions 同口径。

账本：`~/life/decision-gates.jsonl`，经 `ports.state.JsonState.
update_lines` 的 flock 读改写落盘（原子写 + 锁内重定位），行不删
——已裁决 gate 是审计证据，删行等于让阻塞历史消失。

超时策略（创建时显式选，默认最保守）：
  · hold（默认）：永不自动裁决，gate 一直阻塞。超时只在 list 里
    标 overdue，不产生任何自动放行。
  · escalate：到期后 `sweep_timeouts` 标 escalated 并落审计，
    仍然阻塞——升级是提醒，不是放行。
  · default_option：到期后 sweep 按创建时声明的 default_option
    自动裁决（by="timeout-policy"）。这是唯一会自动放行的策略，
    必须创建时显式声明选项，不存在隐式默认。

escalation 分级（与 needs-human kind 的映射见 ESCALATION_KINDS）：
  · permission：权限提示类（Orca escalation）。只有裁决者能 allow，
    选项缺省 allow/deny；deny 不是失败，worker 换路继续。
  · question：信息缺口类（Orca question）。选项由提问方给。
  · blocker：硬阻塞类。无裁决 unit 不推进，超时策略默认 hold。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from agent_stack.flow.human_actions import AUDIT_FILE, NEEDS_HUMAN_FILE
from agent_stack.ports import state as PSTATE
from agent_stack.runtime.paths import life_dir

GATES_FILE = "decision-gates.jsonl"

#: escalation 分级 → needs-human kind（镜像时写入，旧清单可按 kind 筛）。
ESCALATION_KINDS = {
    "permission": "decision-permission",
    "question": "decision-question",
    "blocker": "decision-blocker",
}
TIMEOUT_POLICIES = ("hold", "escalate", "default_option")
TERMINAL = ("resolved", "cancelled")
_PERMISSION_OPTIONS = ({"id": "allow", "label": "允许"},
                       {"id": "deny", "label": "拒绝（换路继续）"})


class DecisionGateError(RuntimeError):
    """gate 形状/状态非法：调用方必须报错，不许猜测放行。"""


def _state(life: Path | None) -> PSTATE.JsonState:
    return PSTATE.JsonState(Path(life) if life else life_dir())


def _fmt(now: datetime | None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def _parse(text: str) -> datetime | None:
    try:
        return datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):  # noqa: swallow（坏时间戳当无期限，不猜）
        return None


@dataclass
class DecisionGate:
    """一个阻塞裁决点。字段即账本行形状，to_dict/from_dict 往返。"""

    gate_id: str
    question: str
    options: list[dict]
    kind: str = "blocker"               # permission|question|blocker
    topic: str = ""
    unit_id: str = ""
    task_id: str = ""
    decider: str = "human"              # 裁决人（人或 coordinator 标识）
    asked_by: str = ""
    status: str = "pending"             # pending|resolved|cancelled
    timeout_policy: str = "hold"        # hold|escalate|default_option
    default_option: str = ""
    created_at: str = ""
    deadline: str = ""                  # 空=无期限
    escalated_at: str = ""
    resolution: dict = field(default_factory=dict)
    thread: list[dict] = field(default_factory=list)
    dedupe_key: str = ""
    mirrored_sig: str = ""
    # 外部来源上下文（如 Orca escalation 的 dispatch/approval id）：
    # 裁决后回推外部系统靠它定位；空 dict 即本系统自建 gate。
    # pushback 收据也记在这里（status/at/detail），不改裁决本身。
    external: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "gate_id": self.gate_id, "question": self.question,
            "options": [dict(o) for o in self.options],
            "kind": self.kind, "topic": self.topic,
            "unit_id": self.unit_id, "task_id": self.task_id,
            "decider": self.decider, "asked_by": self.asked_by,
            "status": self.status,
            "timeout_policy": self.timeout_policy,
            "default_option": self.default_option,
            "created_at": self.created_at, "deadline": self.deadline,
            "escalated_at": self.escalated_at,
            "resolution": dict(self.resolution),
            "thread": [dict(m) for m in self.thread],
            "dedupe_key": self.dedupe_key,
            "mirrored_sig": self.mirrored_sig,
            "external": dict(self.external),
        }

    @classmethod
    def from_dict(cls, row: dict) -> "DecisionGate":
        return cls(
            gate_id=str(row.get("gate_id") or ""),
            question=str(row.get("question") or ""),
            options=[dict(o) for o in row.get("options") or []
                     if isinstance(o, dict)],
            kind=str(row.get("kind") or "blocker"),
            topic=str(row.get("topic") or ""),
            unit_id=str(row.get("unit_id") or ""),
            task_id=str(row.get("task_id") or ""),
            decider=str(row.get("decider") or "human"),
            asked_by=str(row.get("asked_by") or ""),
            status=str(row.get("status") or "pending"),
            timeout_policy=str(row.get("timeout_policy") or "hold"),
            default_option=str(row.get("default_option") or ""),
            created_at=str(row.get("created_at") or ""),
            deadline=str(row.get("deadline") or ""),
            escalated_at=str(row.get("escalated_at") or ""),
            resolution=dict(row.get("resolution") or {}),
            thread=[dict(m) for m in row.get("thread") or []
                    if isinstance(m, dict)],
            dedupe_key=str(row.get("dedupe_key") or ""),
            mirrored_sig=str(row.get("mirrored_sig") or ""),
            external=dict(row["external"])
            if isinstance(row.get("external"), dict) else {},
        )

    @property
    def option_ids(self) -> list[str]:
        return [str(o.get("id") or "") for o in self.options]

    def overdue(self, now: datetime | None = None) -> bool:
        if self.status != "pending" or not self.deadline:
            return False
        dl = _parse(self.deadline)
        return bool(dl and (now or datetime.now()) > dl)


# ── 校验 ─────────────────────────────────────────────────────────────

def _normalize_options(options, kind: str) -> list[dict]:
    if not options and kind == "permission":
        options = _PERMISSION_OPTIONS
    out, seen = [], set()
    for raw in options or []:
        if isinstance(raw, str):
            raw = {"id": raw, "label": raw}
        oid = str((raw or {}).get("id") or "").strip()
        if not oid or any(c.isspace() for c in oid):
            raise DecisionGateError(f"选项 id 非法：{oid!r}（非空、无空白）")
        if oid in seen:
            raise DecisionGateError(f"选项 id 重复：{oid}")
        seen.add(oid)
        out.append({"id": oid,
                    "label": str(raw.get("label") or oid)[:200]})
    if len(out) < 2:
        raise DecisionGateError(
            "decision gate 至少两个选项（单选项不是裁决，是通知，"
            "请走 needs-human 清单）")
    return out


def _validate_new(gate: DecisionGate) -> None:
    if not gate.question.strip():
        raise DecisionGateError("gate 问题不能为空")
    if gate.kind not in ESCALATION_KINDS:
        raise DecisionGateError(
            f"kind {gate.kind!r} 非法，可选 {'/'.join(ESCALATION_KINDS)}")
    if gate.timeout_policy not in TIMEOUT_POLICIES:
        raise DecisionGateError(
            f"timeout_policy {gate.timeout_policy!r} 非法，"
            f"可选 {'/'.join(TIMEOUT_POLICIES)}")
    if gate.timeout_policy == "default_option" \
            and gate.default_option not in gate.option_ids:
        raise DecisionGateError(
            "default_option 策略必须声明合法的 default_option 选项，"
            f"现有选项 {gate.option_ids}")
    if not (gate.topic or gate.unit_id or gate.task_id):
        raise DecisionGateError(
            "gate 必须绑定被阻塞的 topic/unit/task 至少一个，"
            "无主 gate 无人知道它在挡什么")
    if not gate.decider.strip():
        raise DecisionGateError("decider（裁决人）不能为空")


# ── 账本 ─────────────────────────────────────────────────────────────

def _rows(life: Path | None) -> list[dict]:
    return [r for r in _state(life).read_lines(GATES_FILE)
            if isinstance(r, dict) and r.get("gate_id")]


def _audit(life: Path | None, *, who: str, action: str, target: str,
           result: str, detail: str = "",
           now: datetime | None = None) -> bool:
    return _state(life).append(AUDIT_FILE, {
        "who": who or "human", "at": _fmt(now), "action": action,
        "target": target, "result": result, "detail": str(detail)[:500],
    })


def _finish(life: Path | None, out: dict, *, who: str, action: str,
            target: str, now: datetime | None = None) -> dict:
    result = str(out.get("result") or ("ok" if out.get("ok") else "error"))
    detail = str(out.get("why") or out.get("detail") or "")
    if not _audit(life, who=who, action=action, target=target,
                  result=result, detail=detail, now=now):
        out = {**out, "ok": False, "result": "error",
               "why": f"审计账本 {AUDIT_FILE} 写不进去，动作不算闭环"}
    return out


def _mutate(life: Path | None, gate_id: str, apply) -> dict | None:
    """锁内按 gate_id 重定位并改行。apply(gate)->bool 是否落盘。

    返回改后行；gate 不存在返回 None。apply 返回 False 时不写
    （状态已变化/幂等命中，不整表重写）。
    """
    outcome: dict = {"row": None}

    def mut(rows):
        for i, r in enumerate(rows):
            if isinstance(r, dict) and r.get("gate_id") == gate_id:
                gate = DecisionGate.from_dict(r)
                if apply(gate):
                    rows[i] = gate.to_dict()
                    outcome["row"] = rows[i]
                    return rows
                outcome["row"] = r
                return None
        return None

    _state(life).update_lines(GATES_FILE, mut)
    return outcome["row"]


# ── 创建 ─────────────────────────────────────────────────────────────

def create_gate(question: str, *, options=None, kind: str = "blocker",
                topic: str = "", unit_id: str = "", task_id: str = "",
                decider: str = "human", asked_by: str = "",
                timeout_policy: str = "hold", default_option: str = "",
                timeout: timedelta | None = None, dedupe_key: str = "",
                mirror_needs_human: bool = False,
                external: dict | None = None,
                life: Path | None = None,
                now: datetime | None = None) -> dict:
    """建一个阻塞裁决点。dedupe_key 相同且仍 pending → 返回已有 gate
    （result=already，不重复建、不重复阻塞计数）。"""
    base = now or datetime.now()
    gate = DecisionGate(
        gate_id="gate_" + uuid.uuid4().hex[:12],
        question=str(question or "")[:2000],
        options=_normalize_options(options, kind),
        kind=kind, topic=str(topic or ""), unit_id=str(unit_id or ""),
        task_id=str(task_id or ""), decider=str(decider or "human"),
        asked_by=str(asked_by or ""), timeout_policy=timeout_policy,
        default_option=str(default_option or ""),
        created_at=_fmt(base),
        deadline=_fmt(base + timeout) if timeout else "",
        dedupe_key=str(dedupe_key or ""),
        external=dict(external or {}),
        thread=[{"at": _fmt(base), "who": str(asked_by or "system"),
                 "kind": "ask", "body": str(question or "")[:2000]}],
    )
    _validate_new(gate)
    if mirror_needs_human:
        gate.mirrored_sig = "decision-gate:" + hashlib.sha256(
            gate.gate_id.encode("utf-8")).hexdigest()[:16]

    outcome: dict = {"result": "ok", "gate": gate}

    def mut(rows):
        if gate.dedupe_key:
            for r in rows:
                if isinstance(r, dict) \
                        and r.get("dedupe_key") == gate.dedupe_key \
                        and r.get("status") == "pending":
                    outcome.update(
                        result="already",
                        gate=DecisionGate.from_dict(r))
                    return None
        rows.append(gate.to_dict())
        return rows

    if not _state(life).update_lines(GATES_FILE, mut):
        return _finish(life, {"ok": False, "why": "gate 账本写不进去"},
                       who=asked_by or "system", action="gate_create",
                       target=gate.gate_id, now=now)
    gate = outcome["gate"]
    if outcome["result"] == "ok" and gate.mirrored_sig:
        _state(life).append(NEEDS_HUMAN_FILE, {
            "sig": gate.mirrored_sig, "kind": ESCALATION_KINDS[gate.kind],
            "problem": f"decision gate 待裁决：{gate.question[:160]}",
            "reason": (f"阻塞 topic={gate.topic or '-'} "
                       f"unit={gate.unit_id or '-'}，裁决人 {gate.decider}"),
            "needs": "用 decision_gate resolve 裁决（选项 "
                     + "/".join(gate.option_ids) + "）",
            "topic": gate.topic, "by": gate.asked_by or "system",
            "at": gate.created_at, "gate_id": gate.gate_id,
        })
    return _finish(life, {
        "ok": True, "result": outcome["result"], "gate": gate.to_dict(),
        "detail": (f"gate {gate.gate_id} 已创建，阻塞 "
                   f"{gate.unit_id or gate.task_id or gate.topic}，"
                   f"等 {gate.decider} 裁决"
                   if outcome["result"] == "ok"
                   else f"dedupe_key 已有 pending gate {gate.gate_id}，"
                        "不重复建"),
    }, who=asked_by or "system", action="gate_create",
        target=gate.gate_id, now=now)


# ── 查询与阻塞谓词 ───────────────────────────────────────────────────

def list_gates(*, status: str = "pending", life: Path | None = None,
               now: datetime | None = None) -> dict:
    items = []
    for row in _rows(life):
        gate = DecisionGate.from_dict(row)
        if status and gate.status != status:
            continue
        items.append({**gate.to_dict(), "overdue": gate.overdue(now)})
    return {"count": len(items), "items": items}


def get_gate(gate_id: str, *, life: Path | None = None) -> dict | None:
    for row in _rows(life):
        if row.get("gate_id") == gate_id:
            return DecisionGate.from_dict(row).to_dict()
    return None


def blocking_gates(*, topic: str = "", unit_id: str = "",
                   task_id: str = "",
                   life: Path | None = None) -> list[dict]:
    """挡住指定 topic/unit/task 的 pending gate（任一维度命中即挡）。

    unit_id 是 topic 内命名（每个 topic 都有 root）：gate 带 topic
    且与查询 topic 不同时绝不命中，否则 A topic 的 gate 会误挡
    B topic 的同名 unit。
    """
    out = []
    for row in _rows(life):
        gate = DecisionGate.from_dict(row)
        if gate.status != "pending":
            continue
        if topic and gate.topic and gate.topic != topic:
            continue
        if (unit_id and gate.unit_id == unit_id) \
                or (task_id and gate.task_id == task_id) \
                or (topic and gate.topic == topic and not gate.unit_id
                    and not gate.task_id):
            out.append(gate.to_dict())
    return out


def can_advance(*, topic: str = "", unit_id: str = "", task_id: str = "",
                life: Path | None = None) -> tuple[bool, list[dict]]:
    """安全点谓词：有 pending gate 挡着 → (False, gates)，不推进。

    quad_runner/推进器在派发 unit 前咨询本谓词即可获得阻塞语义；
    本模块不改推进器本体。裁决后 gate 转 resolved，谓词自动放行
    ——恢复不需要额外动作，也不会出现「裁决了但没人唤醒」的悬空。
    """
    gates = blocking_gates(topic=topic, unit_id=unit_id,
                           task_id=task_id, life=life)
    return (not gates), gates


# ── 接线开关与 Orca escalation 入口（第六批） ────────────────────────

_WIRING_ENV = "AGENT_STACK_DECISION_GATE"
_TRUTHY = ("1", "on", "true", "yes")


def wiring_enabled() -> bool:
    """推进安全点咨询 can_advance / Orca 自动建 gate 的总开关。

    默认关：关时 quad_runner 不咨询谓词、Orca driver 不建 gate，
    行为与接线前一致。写错词按关处理（笔误不能悄悄改变调度语义）。
    """
    return os.environ.get(_WIRING_ENV, "").strip().lower() in _TRUTHY


def gate_from_orca_notice(notice: dict, *, topic: str = "",
                          unit_id: str = "",
                          life: Path | None = None) -> dict:
    """Orca escalation/question 消息 → decision gate（dedupe 防重复）。

    dedupe_key 由 task/dispatch/type/subject/body 哈希：同一条
    escalation 被 check 重复投递只建一个 gate。escalation 是权限类
    （缺省 allow/deny），question 是信息类（裁决人提供信息或明确
    跳过）。绑定维度：unit_id 优先，其次 topic，再次 Orca task_id
    ——无主 gate 被 create_gate 拒绝，这里保证至少绑一个。
    """
    ntype = str(notice.get("type") or "").strip().lower()
    kind = "permission" if ntype == "escalation" else "question"
    subject = str(notice.get("subject") or "").strip()
    body = str(notice.get("body") or "").strip()
    question = subject or body or f"Orca worker {ntype or 'notice'} 待裁决"
    if body and subject and body not in subject:
        question = f"{subject}\n{body}"
    task_id = str(notice.get("task_id") or "")
    approval_id = str(notice.get("approval_id") or "")
    dedupe_src = "|".join([
        task_id, str(notice.get("dispatch_id") or ""), ntype,
        approval_id, subject, body])
    return create_gate(
        question, kind=kind,
        options=None if kind == "permission" else [
            {"id": "provided", "label": "已提供所需信息（见裁决备注）"},
            {"id": "proceed_without", "label": "无此信息继续（换路）"}],
        topic=topic, unit_id=unit_id,
        task_id="" if (topic or unit_id) else task_id,
        asked_by="orca-worker",
        external={
            "source": "orca", "notice_type": ntype,
            "dispatch_id": str(notice.get("dispatch_id") or ""),
            "approval_id": approval_id,
            "allowed_actions": [str(a) for a in
                                notice.get("allowed_actions") or []],
            "person_only": bool(notice.get("person_only")),
            "message_id": str(notice.get("message_id") or ""),
            "thread_id": str(notice.get("thread_id") or ""),
        },
        dedupe_key="orca:" + hashlib.sha256(
            dedupe_src.encode("utf-8")).hexdigest()[:24],
        life=life)


def install_orca_gate_sink(*, life: Path | None = None) -> bool:
    """把建 gate 的回调注入 Orca driver（agents 不 import flow，
    同 session.USAGE_SINK 的注入反转依赖先例）。

    sink 签名 (notice, context) -> dict：context 带 driver 的
    topic 与 session key（`root:unit:e<epoch>:role` 形状时解析出
    unit_id 绑定 gate，解析不了只绑 topic）。重复安装幂等。
    返回是否已安装（driver 模块不可用时 False，不抛）。
    """
    try:
        from agent_stack.agents.drivers import orca as ORCA
    except Exception:  # noqa: BLE001  # noqa: swallow（driver 不可用则不安装，调用方看返回值）
        return False
    if getattr(ORCA, "GATE_SINK", None) is not None:
        return True

    def sink(notice: dict, context: dict) -> dict:
        topic = str((context or {}).get("topic") or "")
        key = str((context or {}).get("key") or "")
        parts = key.split(":")
        unit_id = parts[1] if len(parts) >= 3 and parts[0] else ""
        return gate_from_orca_notice(
            notice, topic=topic, unit_id=unit_id, life=life)

    ORCA.GATE_SINK = sink
    return True


# ── ask/reply 线程 ───────────────────────────────────────────────────

def add_message(gate_id: str, body: str, *, who: str,
                kind: str = "reply", life: Path | None = None,
                now: datetime | None = None) -> dict:
    """ask/reply 留痕。已终态的 gate 拒绝追加（裁决后的话进新 gate，
    不改写已裁决线程）。"""
    if kind not in ("ask", "reply", "note"):
        return _finish(life, {"ok": False,
                              "why": f"消息 kind {kind!r} 非法"},
                       who=who, action="gate_message", target=gate_id,
                       now=now)
    if not str(body or "").strip():
        return _finish(life, {"ok": False, "why": "消息正文不能为空"},
                       who=who, action="gate_message", target=gate_id,
                       now=now)
    state = {"why": ""}

    def apply(gate: DecisionGate) -> bool:
        if gate.status in TERMINAL:
            state["why"] = f"gate 已 {gate.status}，线程已封存"
            return False
        gate.thread.append({"at": _fmt(now), "who": who or "human",
                            "kind": kind, "body": str(body)[:2000]})
        return True

    row = _mutate(life, gate_id, apply)
    if row is None:
        out = {"ok": False, "why": f"没有 gate {gate_id}"}
    elif state["why"]:
        out = {"ok": False, "why": state["why"]}
    else:
        out = {"ok": True, "result": "ok", "gate": row,
               "detail": f"{kind} 已留痕（线程共 {len(row['thread'])} 条）"}
    return _finish(life, out, who=who, action="gate_message",
                   target=gate_id, now=now)


# ── 裁决 / 取消 / 超时 ───────────────────────────────────────────────

def _resolve_row(gate: DecisionGate, option: str, by: str, note: str,
                 now: datetime | None) -> None:
    gate.status = "resolved"
    gate.resolution = {"option": option, "by": by or "human",
                       "at": _fmt(now), "note": str(note or "")[:800]}
    gate.thread.append({
        "at": _fmt(now), "who": by or "human", "kind": "reply",
        "body": f"裁决：{option}" + (f"（{note}）" if note else "")})


# ── Orca 裁决回推（第十批，命令面已核源码） ──────────────────────────
#
# 核实结论（stablyai/orca @1766ecb，2026-12-22，docs/cli/orchestration
# + src/cli/orchestration/workers/worker-terminal-handlers.ts）：
#   · `orchestration approve|deny --dispatch <id> --prompt <approvalId>
#     --reason <text>` 真实存在，三旗皆必填；deny 恒可用，approve 仅当
#     用户在 Orca 设置开启「Let coordinators approve worker permission
#     prompts」时才被接受（人仍可见 Allow/Deny，先答者胜）。
#   · escalation 消息携带 approval payload（approvalId/allowedActions/
#     personOnly，src/shared/orchestration/approvals/
#     worker-approval-payload.ts）；personOnly 时 Orca 拒绝 agent 的
#     allow，本侧不试、直接留痕 unsupported。
#   · question 回复走 `orchestration send --for <messageId>
#     --subject ... --body ...`（--for 须 message id，源码核实）。
# 回推默认关（AGENT_STACK_ORCA_APPROVE_PUSHBACK）：裁决权威在本系统，
# 回推只是把结果送回 Orca worker；失败/不支持只留痕，绝不改裁决、
# 绝不把 gate 打回 pending。worker 等待期 driver 轮询语义不变。

_PUSHBACK_ENV = "AGENT_STACK_ORCA_APPROVE_PUSHBACK"


def pushback_enabled() -> bool:
    return os.environ.get(_PUSHBACK_ENV, "").strip().lower() in _TRUTHY


def _pushback_argv(gate: dict, option: str, note: str) -> tuple[list, str]:
    """裁决 → Orca argv；无法回推返回 ([], unsupported 原因)。"""
    ext = gate.get("external") or {}
    reason = (note or f"decision gate {gate.get('gate_id')} "
              f"裁决：{option}")[:500]
    if gate.get("kind") == "permission":
        if option not in ("allow", "deny"):
            return [], f"permission gate 选项 {option!r} 非 allow/deny"
        if option == "allow" and ext.get("person_only"):
            return [], ("Orca 标记 personOnly：只有人能在 Orca 里 allow，"
                        "coordinator 回推会被拒，不试")
        allowed = [str(a) for a in ext.get("allowed_actions") or []]
        if allowed and option not in allowed:
            return [], f"Orca allowedActions={allowed} 不含 {option}"
        dispatch = str(ext.get("dispatch_id") or "")
        approval = str(ext.get("approval_id") or "")
        if not dispatch or not approval:
            return [], ("escalation 未带 dispatch_id/approval_id，"
                        "Orca approve/deny 无从定位（unsupported）")
        verb = "approve" if option == "allow" else "deny"
        return (["orchestration", verb, "--dispatch", dispatch,
                 "--prompt", approval, "--reason", reason, "--json"], "")
    if gate.get("kind") == "question":
        message_id = str(ext.get("message_id") or "")
        if not message_id:
            return [], ("question 未带 message_id，send --for 无从定位"
                        "（unsupported）")
        label = next((str(o.get("label") or o.get("id"))
                      for o in gate.get("options") or []
                      if str(o.get("id")) == option), option)
        return (["orchestration", "send", "--for", message_id,
                 "--subject", f"decision gate 裁决：{label}"[:200],
                 "--body", reason, "--json"], "")
    return [], f"kind={gate.get('kind')!r} 无 Orca 回推命令面"


def pushback_to_orca(gate: dict, option: str, *, by: str = "human",
                     note: str = "", life: Path | None = None,
                     command: list | None = None,
                     now: datetime | None = None) -> dict:
    """把已裁决 gate 的结果回推 Orca，收据落 gate.external.pushback。

    返回收据 dict（status: pushed|failed|unsupported|skipped）。
    本函数不抛：命令缺失/超时/非零都记 failed 留痕。调用方须已
    确认开关开启；gate 非 Orca 来源返回 skipped 不落账。
    """
    ext = gate.get("external") or {}
    if ext.get("source") != "orca":
        return {"status": "skipped", "detail": "非 Orca 来源 gate"}
    argv_tail, why = _pushback_argv(gate, option, note)
    if why:
        receipt = {"status": "unsupported", "at": _fmt(now),
                   "option": option, "detail": why}
    else:
        if command is None:
            from agent_stack.agents.drivers.orca import resolve_command
            command = resolve_command()
        argv = [*command, *argv_tail]
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30)
            if proc.returncode == 0:
                receipt = {"status": "pushed", "at": _fmt(now),
                           "option": option,
                           "detail": f"{' '.join(argv_tail[:2])} rc=0"}
            else:
                detail = (proc.stderr or proc.stdout or "").strip()
                receipt = {"status": "failed", "at": _fmt(now),
                           "option": option,
                           "detail": f"rc={proc.returncode}: "
                                     f"{detail[:300] or '无输出'}"}
        except (OSError, subprocess.TimeoutExpired) as exc:
            receipt = {"status": "failed", "at": _fmt(now),
                       "option": option,
                       "detail": f"{type(exc).__name__}: {exc}"[:300]}

    def apply(g: DecisionGate) -> bool:
        g.external = {**g.external, "pushback": receipt}
        return True

    _mutate(life, str(gate.get("gate_id") or ""), apply)
    _audit(life, who=by, action="gate_orca_pushback",
           target=str(gate.get("gate_id") or ""),
           result=receipt["status"], detail=receipt["detail"], now=now)
    return receipt


def resolve_gate(gate_id: str, option: str, *, by: str = "human",
                 note: str = "", life: Path | None = None,
                 now: datetime | None = None,
                 orca_command: list | None = None) -> dict:
    """裁决：选项必须在 gate 选项内；已裁决同选项幂等 already，
    不同选项明确冲突报错（裁决不可被悄悄改判）。"""
    state: dict = {"why": "", "result": "ok"}

    def apply(gate: DecisionGate) -> bool:
        if option not in gate.option_ids:
            state["why"] = (f"选项 {option!r} 不在 gate 选项 "
                            f"{gate.option_ids} 内，拒绝猜测")
            return False
        if gate.status == "resolved":
            prev = str(gate.resolution.get("option") or "")
            if prev == option:
                state["result"] = "already"
            else:
                state["why"] = (f"gate 已裁决为 {prev}，不能改判为 "
                                f"{option}（要改请建新 gate 并说明）")
            return False
        if gate.status == "cancelled":
            state["why"] = "gate 已取消，不能裁决"
            return False
        _resolve_row(gate, option, by, note, now)
        return True

    row = _mutate(life, gate_id, apply)
    if row is None:
        out = {"ok": False, "why": f"没有 gate {gate_id}"}
    elif state["why"]:
        out = {"ok": False, "why": state["why"], "gate": row}
    else:
        out = {"ok": True, "result": state["result"], "gate": row,
               "detail": (f"gate {gate_id} 裁决为 {option}，"
                          "被阻塞 unit 可恢复推进"
                          if state["result"] == "ok"
                          else f"gate {gate_id} 此前已裁决为 {option}")}
        if state["result"] == "ok" and pushback_enabled() \
                and (row.get("external") or {}).get("source") == "orca":
            # 回推失败只留痕（收据进 external.pushback + 审计），
            # 不改裁决、不打回 pending——裁决权威在本系统账本。
            out["orca_pushback"] = pushback_to_orca(
                row, option, by=by, note=note, life=life,
                command=orca_command, now=now)
            refreshed = get_gate(gate_id, life=life)
            if refreshed:
                out["gate"] = refreshed
        if state["result"] == "ok" and row.get("mirrored_sig"):
            from agent_stack.flow import human_actions as HA
            HA.resolve(row["mirrored_sig"],
                       note=f"decision gate 裁决：{option}",
                       who=by, life=life, now=now)
    return _finish(life, out, who=by, action="gate_resolve",
                   target=gate_id, now=now)


def cancel_gate(gate_id: str, *, by: str = "human", reason: str = "",
                life: Path | None = None,
                now: datetime | None = None) -> dict:
    """取消 gate（问题不再成立）。取消即解除阻塞，理由必填留痕。"""
    if not str(reason or "").strip():
        return _finish(life, {"ok": False,
                              "why": "取消 gate 必须给理由（解除阻塞要留痕）"},
                       who=by, action="gate_cancel", target=gate_id,
                       now=now)
    state = {"why": "", "result": "ok"}

    def apply(gate: DecisionGate) -> bool:
        if gate.status == "resolved":
            state["why"] = "gate 已裁决，不能取消"
            return False
        if gate.status == "cancelled":
            state["result"] = "already"
            return False
        gate.status = "cancelled"
        gate.resolution = {"option": "", "by": by or "human",
                           "at": _fmt(now),
                           "note": f"取消：{reason}"[:800]}
        gate.thread.append({"at": _fmt(now), "who": by or "human",
                            "kind": "note", "body": f"取消：{reason}"})
        return True

    row = _mutate(life, gate_id, apply)
    if row is None:
        out = {"ok": False, "why": f"没有 gate {gate_id}"}
    elif state["why"]:
        out = {"ok": False, "why": state["why"], "gate": row}
    else:
        out = {"ok": True, "result": state["result"], "gate": row,
               "detail": f"gate {gate_id} 已取消，阻塞解除"}
    return _finish(life, out, who=by, action="gate_cancel",
                   target=gate_id, now=now)


def sweep_timeouts(*, life: Path | None = None,
                   now: datetime | None = None) -> dict:
    """到期处理（推进器/巡检周期调用）：hold 不动、escalate 标升级
    仍阻塞、default_option 按声明自动裁决。返回本轮动作清单。"""
    base = now or datetime.now()
    actions = []
    for row in _rows(life):
        gate = DecisionGate.from_dict(row)
        if not gate.overdue(base):
            continue
        if gate.timeout_policy == "hold":
            actions.append({"gate_id": gate.gate_id, "action": "hold",
                            "detail": "已超时但策略 hold，继续阻塞等裁决"})
        elif gate.timeout_policy == "escalate":
            if gate.escalated_at:
                continue

            def mark(g: DecisionGate) -> bool:
                if g.status != "pending" or g.escalated_at:
                    return False
                g.escalated_at = _fmt(base)
                g.thread.append({
                    "at": _fmt(base), "who": "system", "kind": "note",
                    "body": "超时升级：仍阻塞，等裁决人处理"})
                return True

            _mutate(life, gate.gate_id, mark)
            _audit(life, who="system", action="gate_escalate",
                   target=gate.gate_id, result="ok",
                   detail="超时升级，仍阻塞", now=base)
            actions.append({"gate_id": gate.gate_id,
                            "action": "escalated",
                            "detail": "已标升级，仍阻塞"})
        elif gate.timeout_policy == "default_option":
            out = resolve_gate(gate.gate_id, gate.default_option,
                               by="timeout-policy",
                               note="到期按创建时声明的默认选项裁决",
                               life=life, now=base)
            actions.append({"gate_id": gate.gate_id,
                            "action": "auto_resolved" if out.get("ok")
                            else "auto_resolve_failed",
                            "detail": str(out.get("detail")
                                          or out.get("why") or "")})
    return {"ok": True, "count": len(actions), "actions": actions}


# ── CLI ──────────────────────────────────────────────────────────────

_USAGE = """用法: decision_gate list
      decision_gate resolve <gate_id> <选项> [--note 说明]
      decision_gate cancel <gate_id> --note 理由
      decision_gate sweep
创建 gate 走程序 API（create_gate），CLI 只做裁决面。"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "list"
    rest = args[1:] if args else []
    note = ""
    if "--note" in rest:
        i = rest.index("--note")
        if i + 1 < len(rest):
            note, rest = rest[i + 1], rest[:i] + rest[i + 2:]
    if cmd in ("list", "ls"):
        out = list_gates()
        if not out["items"]:
            print("没有 pending decision gate。")
        for g in out["items"]:
            print(f"  [{g['gate_id']}] ({g['kind']}) {g['question'][:64]}")
            print(f"    阻塞 topic={g['topic'] or '-'} "
                  f"unit={g['unit_id'] or '-'} 裁决人 {g['decider']}"
                  + (" · 已超时" if g["overdue"] else ""))
            print("    选项：" + " / ".join(
                f"{o['id']}={o['label']}" for o in g["options"]))
        return 0
    if cmd == "resolve" and len(rest) == 2:
        out = resolve_gate(rest[0], rest[1], note=note)
    elif cmd == "cancel" and len(rest) == 1:
        out = cancel_gate(rest[0], reason=note)
    elif cmd == "sweep":
        out = sweep_timeouts()
        print(json.dumps(out, ensure_ascii=False))
        return 0
    else:
        print(_USAGE, file=sys.stderr)
        return 2
    if out.get("ok"):
        print("✓ " + str(out.get("detail") or "ok"))
        return 0
    print("✗ " + str(out.get("why") or "失败"), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
