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
    （`~/life/human-actions.jsonl`，第三十九批起与 human_actions
    共用 append_audit_row 入口接轮转），审计写不进去动作报
    失败，与 human_actions 同口径。

账本：`~/life/decision-gates.jsonl`，状态行整表重写落盘
（flock 临界区 + tmp/os.replace 原子写 + 锁内重定位）。
第三十八批接共用轮转（gateways/external/ledger_rotation，
开关/阈值/保留段与 trigger/push 两本账同一套 env）：
  · **读面跨段**：归档段（旧→新）+ 现役段拼读，同 gate_id
    最新段胜出；读持共享锁、写持独占锁（同一把 .lock），
    轮转改名与读不交错。段读不出来抛错——can_advance 调用方
    据此 fail-closed 挡派发，不假装没人挡。
  · **轮转只在创建时触发**（行数只在创建时增长）：现役段到
    阈值先改名归档，新 gate 进新现役段。保留段内的 pending
    照常可裁决/取消/留言（改行重写其所在段），阻塞谓词照常
    挡——归档不是过期。
  · **清理段 pending 明说过期**：超保留段数的最旧段删除前，
    其中 pending gate 先在现役段落 expired 墓碑行（状态
    expired、resolution/thread 写明轮转清理过期）并落审计，
    墓碑落盘成功才删段；删段失败墓碑仍胜出（最新段口径），
    pending 不复活。过期即解除阻塞——这是保留窗口的固有
    取舍，明说不静默：resolve 过期 gate 明确报过期而非
    「没有 gate」，仍需裁决请建新 gate。已终态行随段删除
    （审计账本 human-actions.jsonl 另有动作记录）。
  · 轮转/配置失败不挡创建：新 gate 写回现役段，rotation
    信息随创建结果返回明说。开关关（AGENT_STACK_LEDGER_
    ROTATION=off）回到单文件只增长，读面仍跨段读已有归档。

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
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from agent_stack.flow.human_ledger import (
    AUDIT_FILE, NEEDS_HUMAN_FILE, append_audit_row, close_mirrored_row)
from agent_stack.gateways.external import ledger_rotation as ROT
from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports import state as PSTATE
from agent_stack.runtime.paths import life_dir

from .decision_gate_approval import (
    _TOOL_APPROVAL_TIMEOUT_ENV,
    _TOOL_APPROVAL_DEFAULT_WAIT_S,
    _TOOL_APPROVAL_CLAIM_WINDOW_ENV,
    _TOOL_APPROVAL_DEFAULT_CLAIM_WINDOW_S,
    _TOOL_APPROVAL_DENY_CACHE_ENV,
    _TOOL_APPROVAL_DEFAULT_DENY_CACHE_S,
    _env_seconds,
    _tool_approval_wait_s,
    _tool_approval_fields,
    _tool_approval_question,
    _claim_allow,
)

GATES_FILE = "decision-gates.jsonl"

#: escalation 分级 → needs-human kind（镜像时写入，旧清单可按 kind 筛）。
ESCALATION_KINDS = {
    "permission": "decision-permission",
    "question": "decision-question",
    "blocker": "decision-blocker",
}
TIMEOUT_POLICIES = ("hold", "escalate", "default_option")
#: expired = 所在段被轮转清理、pending 裁决窗口已过（墓碑行明说）。
TERMINAL = ("resolved", "cancelled", "expired")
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


def _str_field(row: dict, key: str, default: str = "") -> str:
    return str(row.get(key) or default)


def _dict_list_field(row: dict, key: str) -> list[dict]:
    return [dict(o) for o in (row.get(key) or []) if isinstance(o, dict)]


def _dict_field(row: dict, key: str) -> dict:
    return dict(row.get(key) or {})


def _external_field(row: dict) -> dict:
    if isinstance(row.get("external"), dict):
        return dict(row["external"])
    return {}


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
    status: str = "pending"             # pending|resolved|cancelled|expired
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
            gate_id=_str_field(row, "gate_id"),
            question=_str_field(row, "question"),
            options=_dict_list_field(row, "options"),
            kind=_str_field(row, "kind", "blocker"),
            topic=_str_field(row, "topic"),
            unit_id=_str_field(row, "unit_id"),
            task_id=_str_field(row, "task_id"),
            decider=_str_field(row, "decider", "human"),
            asked_by=_str_field(row, "asked_by"),
            status=_str_field(row, "status", "pending"),
            timeout_policy=_str_field(row, "timeout_policy", "hold"),
            default_option=_str_field(row, "default_option"),
            created_at=_str_field(row, "created_at"),
            deadline=_str_field(row, "deadline"),
            escalated_at=_str_field(row, "escalated_at"),
            resolution=_dict_field(row, "resolution"),
            thread=_dict_list_field(row, "thread"),
            dedupe_key=_str_field(row, "dedupe_key"),
            mirrored_sig=_str_field(row, "mirrored_sig"),
            external=_external_field(row),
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
    if gate.kind == "permission" \
            and gate.timeout_policy == "default_option" \
            and gate.default_option == "allow":
        # 创建者（可能是模型驱动的代码）声明「超时自动批准」即绕过
        # 人审：permission 类超时只能 hold/escalate/自动 deny。
        raise DecisionGateError(
            "permission 类 gate 禁止 default_option=allow"
            "（超时自动批准绕过人审）；改 hold/escalate 或自动 deny")
    if not (gate.topic or gate.unit_id or gate.task_id):
        raise DecisionGateError(
            "gate 必须绑定被阻塞的 topic/unit/task 至少一个，"
            "无主 gate 无人知道它在挡什么")
    if not gate.decider.strip():
        raise DecisionGateError("decider（裁决人）不能为空")


# ── 账本（跨段读 + 锁内改行，第三十八批接共用轮转） ─────────────────

def _gates_path(life: Path | None) -> Path:
    return (Path(life) if life else life_dir()) / GATES_FILE


@contextmanager
def _locked(life: Path | None, *, exclusive: bool):
    """账本临界区：与 ports.state.update_lines 同一把 .lock 文件。

    写（创建/改行/轮转改名/删段）持独占锁，读持共享锁——轮转
    改名与跨段读不交错，读不到「现役段刚被改名、新段还没写」
    的中间态。Windows 无共享锁退化独占（ports.filelock 口径）。
    """
    path = _gates_path(life)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as lf:
        FILELOCK.lock(lf, exclusive=exclusive)
        try:
            yield
        finally:
            FILELOCK.unlock(lf)


def _segment_rows(segment: Path) -> list:
    """一段的全部解析行（坏行跳过，同 ports.state.read_lines 口径）。

    段读不出来抛 OSError：调用方 fail-closed，不拿读到的部分
    冒充全量（pending 漏读 = 阻塞谓词误放行）。
    """
    rows = []
    for line in segment.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:  # noqa: swallow（坏行跳过，不因一行丢整段）
            continue
    return rows


def _read_segments(life: Path | None) -> list[tuple[Path, list]]:
    """全部保留段（归档旧→新 + 现役在最后）及各段解析行。

    调用方须持锁（读共享/写独占）。现役段不存在但有归档段
    （轮转后新段还没写）照常读归档，不冒充账本为空。
    """
    path = _gates_path(life)
    segments = ROT.ledger_segments(path)
    return [(seg, _segment_rows(seg)) for seg in segments]


def _latest_rows(segments: list[tuple[Path, list]]) -> list[dict]:
    """跨段 gate 行：同 gate_id 最新段胜出，顺序按首次出现。

    墓碑行在现役段、原 pending 行可能还在删段失败的归档段里，
    最新段口径保证过期不复活。
    """
    order: list[str] = []
    latest: dict[str, dict] = {}
    for _seg, rows in segments:
        for r in rows:
            if isinstance(r, dict) and r.get("gate_id"):
                gid = str(r["gate_id"])
                if gid not in latest:
                    order.append(gid)
                latest[gid] = r
    return [latest[gid] for gid in order]


def _has_segments(life: Path | None) -> bool:
    path = _gates_path(life)
    return path.exists() or bool(ROT.archive_segments(path))


def _rows(life: Path | None) -> list[dict]:
    if not _has_segments(life):
        return []   # 空账本读面不落 lock 文件（只读纪律）
    with _locked(life, exclusive=False):
        return _latest_rows(_read_segments(life))


def _audit(life: Path | None, *, who: str, action: str, target: str,
           result: str, detail: str = "",
           now: datetime | None = None) -> bool:
    # 与 human_actions 同一写入入口（共用轮转 + fsync），不另写一份。
    return append_audit_row(life, {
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
    """锁内跨段按 gate_id 重定位并改行。apply(gate)->bool 是否落盘。

    改的是最新段的那份（归档段里的 pending 照常可裁决，改行
    重写其所在段）；返回改后行，gate 不存在返回 None。apply
    返回 False 时不写（状态已变化/幂等命中）。所在段写不进去
    抛 DecisionGateError 明说——改行没落盘不能报裁决成功。
    """
    with _locked(life, exclusive=True):
        segments = _read_segments(life)
        found: tuple[Path, list, int, dict] | None = None
        for seg, rows in segments:
            for i, r in enumerate(rows):
                if isinstance(r, dict) and r.get("gate_id") == gate_id:
                    found = (seg, rows, i, r)   # 后段覆盖前段，取最新
        if found is None:
            return None
        seg, rows, i, row = found
        gate = DecisionGate.from_dict(row)
        if not apply(gate):
            return row
        rows[i] = gate.to_dict()
        if not _state(life).write_lines(seg.name, rows):
            raise DecisionGateError(
                f"gate 账本段 {seg.name} 写不进去，改行未落盘")
        return rows[i]


def _expire_tombstone(row: dict, *, now: datetime | None) -> dict:
    """被清理段 pending 的墓碑行：原行改 expired，理由写明。

    保留问题/选项/阻塞对象供 list(status="expired") 与审计
    追溯；过期解除阻塞是保留窗口取舍，明说不静默消失。
    """
    gate = DecisionGate.from_dict(row)
    gate.status = "expired"
    gate.resolution = {
        "option": "", "by": "system", "at": _fmt(now),
        "note": "轮转清理过期：所在账本段超保留段数被清理，"
                "pending 裁决窗口已过，阻塞解除；仍需裁决请建新 gate"}
    gate.thread.append({
        "at": _fmt(now), "who": "system", "kind": "note",
        "body": "轮转清理过期：所在段被清理，未裁决即过期，"
                "阻塞解除（明说过期，不是裁决通过）"})
    return gate.to_dict()


# ── 创建 ─────────────────────────────────────────────────────────────

def _dedupe_pending_gate(segments, gate: DecisionGate):
    if not gate.dedupe_key:
        return None
    for r in _latest_rows(segments):
        if (r.get("dedupe_key") == gate.dedupe_key
                and r.get("status") == "pending"):
            return DecisionGate.from_dict(r)
    return None


def _active_segment_rows(path, segments) -> list:
    for seg, rows in segments:
        if seg == path:
            return list(rows)
    return []


def _rotation_rows(life, path, segments, cfg: dict, gate: DecisionGate,
                   now, rotation: dict) -> tuple[list, list, list[dict]]:
    active_rows = _active_segment_rows(path, segments)
    if not cfg["enabled"]:
        return [*active_rows, gate.to_dict()], [], []
    due, error = ROT.rotation_due(path, cfg)
    if error:
        rotation["rotation_error"] = error
    elif due:
        archive, error = ROT.archive_active_segment(path)
        if archive is None:
            rotation["rotation_error"] = error
        else:
            rotation["rotated"] = True
            rotation["archive"] = str(archive)
            segments = _read_segments(life)
            active_rows = []
    # 清理超保留段（轮转后、或保留数被调小）：pending 先落墓碑进
    # 现役段，墓碑落盘成功才删段。
    archives = ROT.archive_segments(path)
    excess = archives[:max(0, len(archives) - cfg["keep_segments"])]
    tombstones: list[dict] = []
    if excess:
        excess_names = {seg.name for seg in excess}
        for r in _latest_rows(segments):
            seg_name = next(
                (seg.name for seg, rows in reversed(segments)
                 if any(isinstance(x, dict)
                        and x.get("gate_id") == r.get("gate_id")
                        for x in rows)), "")
            if seg_name in excess_names and r.get("status") == "pending":
                tombstones.append(_expire_tombstone(r, now=now))
    return [*active_rows, *tombstones, gate.to_dict()], excess, tombstones


def _delete_excess_segments(excess: list, rotation: dict) -> None:
    for seg in excess:
        try:
            seg.unlink()
            rotation["pruned"] += 1
        except OSError as exc:  # noqa: swallow（墓碑已落盘胜出，删段失败明说）
            rotation["rotation_error"] = (
                (rotation["rotation_error"] + "；")
                if rotation["rotation_error"] else "") \
                + f"旧段 {seg.name} 删除失败：{exc}"


#: gate 选项的通用后果文案（allow/deny 等已知 id 给真语义，
#: 其余选项明说按裁决结果继续/换路，不编造业务细节）。
_GATE_OPTION_EFFECTS = {
    "allow": "裁决放行：被挡住的动作将真正执行，任务继续推进",
    "deny": "裁决拒绝：被挡住的动作不执行，执行者换一条路继续",
    "provided": "裁决为已提供信息：执行者按裁决备注里的信息继续",
    "proceed_without": "裁决为无此信息继续：执行者换路推进",
}


def _gate_decision(gate: DecisionGate) -> dict:
    """gate → 结构化 decision 字段（镜像行与驾驶舱同源渲染）。

    此前镜像只透传 question 前 160 字 + 选项 id 串，options
    label/deadline/timeout_policy 全丢，卡片比自由文本行还简陋。
    """
    from agent_stack.flow.human_decision import build_decision
    options = [{
        "id": str(o.get("id") or ""),
        "label": str(o.get("label") or o.get("id") or ""),
        "effect": _GATE_OPTION_EFFECTS.get(
            str(o.get("id") or ""),
            f"裁决为「{o.get('label') or o.get('id')}」："
            "被阻塞的动作按此结果继续或换路"),
    } for o in gate.options if isinstance(o, dict)]
    if gate.timeout_policy == "default_option":
        default_label = next(
            (str(o.get("label") or o.get("id"))
             for o in gate.options
             if isinstance(o, dict)
             and str(o.get("id") or "") == gate.default_option),
            gate.default_option)
        default = (f"到截止未裁决将自动按「{default_label}」裁决"
                   "（创建时显式声明的默认选项）")
    elif gate.timeout_policy == "escalate":
        default = "到截止未裁决只标升级、仍保持阻塞，永不自动放行"
    else:
        default = "不裁决一直阻塞，永不自动放行"
    return build_decision(
        question=gate.question[:500], options=options,
        default_if_no_decision=default,
        deadline=gate.deadline or None)


def _mirror_gate_needs_human(life, gate: DecisionGate) -> None:
    _state(life).append(NEEDS_HUMAN_FILE, {
        "sig": gate.mirrored_sig, "kind": ESCALATION_KINDS[gate.kind],
        "problem": f"decision gate 待裁决：{gate.question[:160]}",
        "reason": (f"阻塞 topic={gate.topic or '-'} "
                   f"unit={gate.unit_id or '-'}，裁决人 {gate.decider}"),
        "needs": "请裁决（选项 "
                 + "/".join(gate.option_ids) + "）",
        "topic": gate.topic, "by": gate.asked_by or "system",
        "at": gate.created_at, "first_seen": gate.created_at,
        "gate_id": gate.gate_id,
        "decision": _gate_decision(gate),
    })


def _gate_create_output(outcome: dict, gate: DecisionGate,
                        rotation: dict) -> dict:
    out: dict = {
        "ok": True, "result": outcome["result"], "gate": gate.to_dict(),
        "detail": (f"gate {gate.gate_id} 已创建，阻塞 "
                   f"{gate.unit_id or gate.task_id or gate.topic}，"
                   f"等 {gate.decider} 裁决"
                   if outcome["result"] == "ok"
                   else f"dedupe_key 已有 pending gate {gate.gate_id}，"
                        "不重复建"),
    }
    if outcome["result"] == "ok" and (
            rotation["rotated"] or rotation["pruned"]
            or rotation["expired"] or rotation["rotation_error"]
            or rotation["config_error"]):
        # 轮转/清理/过期/失败明说，不静默改账本形状。
        out["rotation"] = rotation
        if rotation["expired"]:
            out["detail"] += (
                f"；轮转清理使 {len(rotation['expired'])} 个 pending "
                "gate 明说过期（墓碑行已落账，阻塞解除）")
    return out


def _build_new_gate(question: str, *, options=None, kind: str = "blocker",
                   topic: str = "", unit_id: str = "", task_id: str = "",
                   decider: str = "human", asked_by: str = "",
                   timeout_policy: str = "hold", default_option: str = "",
                   timeout: timedelta | None = None, dedupe_key: str = "",
                   external: dict | None = None,
                   base: datetime) -> DecisionGate:
    """构造未持久化的 DecisionGate（统一各字段的 None/空值归一化）。"""
    return DecisionGate(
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


def _persist_gate_creation(life: Path | None, gate: DecisionGate,
                           base: datetime, rotation: dict,
                           asked_by: str) -> tuple[dict, dict | None]:
    """锁内执行去重/轮转/写盘。

    返回 ``(outcome, error_response)``：写盘失败时 ``error_response`` 是
    已收尾的失败返回（调用方直接 return）；dedupe 命中时 outcome 为 already，
    且不触发轮转。
    """
    path = _gates_path(life)
    with _locked(life, exclusive=True):
        segments = _read_segments(life)
        duplicate = _dedupe_pending_gate(segments, gate)
        if duplicate is not None:
            return {"result": "already", "gate": duplicate}, None
        # 轮转只在真创建时触发：dedupe 命中不轮转、不清理，
        # 不能把刚返回的 pending gate 顺手过期掉。
        cfg = ROT.rotation_config()
        rotation["config_error"] = cfg["error"]
        rotation["rotation_enabled"] = cfg["enabled"]
        new_active, excess, tombstones = _rotation_rows(
            life, path, segments, cfg, gate, base, rotation)
        if not _state(life).write_lines(GATES_FILE, new_active):
            error_response = _finish(
                life, {"ok": False, "why": "gate 账本写不进去",
                       "rotation": rotation},
                who=asked_by or "system", action="gate_create",
                target=gate.gate_id, now=base)
            return None, error_response
        rotation["expired"] = [t["gate_id"] for t in tombstones]
        rotation["_expired_mirrored_sigs"] = [
            t["mirrored_sig"] for t in tombstones
            if t.get("mirrored_sig")]
        rotation["expired_sigs"] = rotation["_expired_mirrored_sigs"]
        _delete_excess_segments(excess, rotation)
    return {"result": "ok", "gate": gate}, None


def _audit_rotated_expirations(life: Path | None, rotation: dict,
                               now: datetime) -> None:
    """为本次轮转清理掉的 pending gate 写过期审计行并关镜像行。"""
    for sig in rotation.get("expired_sigs") or []:
        close_mirrored_row(
            life, sig, note="decision gate 轮转过期，阻塞解除",
            who="system", now=now)
    for gid in rotation["expired"]:
        _audit(life, who="system", action="gate_expire_rotation",
               target=gid, result="expired",
               detail="所在账本段被轮转清理，pending 明说过期，阻塞解除",
               now=now)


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
    gate = _build_new_gate(
        question, options=options, kind=kind, topic=topic, unit_id=unit_id,
        task_id=task_id, decider=decider, asked_by=asked_by,
        timeout_policy=timeout_policy, default_option=default_option,
        timeout=timeout, dedupe_key=dedupe_key, external=external, base=base)
    _validate_new(gate)
    if mirror_needs_human:
        gate.mirrored_sig = "decision-gate:" + hashlib.sha256(
            gate.gate_id.encode("utf-8")).hexdigest()[:16]

    rotation: dict = {"rotated": False, "archive": None, "pruned": 0,
                      "expired": [], "rotation_error": "",
                      "config_error": "", "rotation_enabled": True}
    outcome, error_response = _persist_gate_creation(
        life, gate, base, rotation, asked_by)
    if error_response is not None:
        return error_response
    _audit_rotated_expirations(life, rotation, base)
    for _sig in rotation.pop("_expired_mirrored_sigs", []):
        # 轮转过期同步收口镜像行，与 resolve/cancel 同口径，
        # 不留指向已过期 gate 的僵尸卡。
        close_mirrored_row(
            life, _sig, note="decision gate 轮转清理过期，阻塞解除",
            who="system", now=base)
    gate = outcome["gate"]
    if outcome["result"] == "ok" and gate.mirrored_sig:
        _mirror_gate_needs_human(life, gate)
    return _finish(life, _gate_create_output(outcome, gate, rotation),
                   who=asked_by or "system", action="gate_create",
                   target=gate.gate_id, now=base)


# ── 查询与阻塞谓词 ───────────────────────────────────────────────────

def list_gates(*, status: str = "pending", life: Path | None = None,
               now: datetime | None = None) -> dict:
    """跨保留段列 gate（同 id 最新段胜出）+ 轮转状态明说覆盖范围。

    status="expired" 可列轮转清理过期的墓碑行；status="" 列全部。
    """
    path = _gates_path(life)
    if _has_segments(life):
        with _locked(life, exclusive=False):
            segments = _read_segments(life)
            rows = _latest_rows(segments)
            rotation = ROT.rotation_state(path)
    else:
        segments, rows = [], []
        rotation = ROT.rotation_state(path)
    archive_segments = len(segments) - (
        1 if segments and segments[-1][0] == path else 0)
    items = []
    for row in rows:
        gate = DecisionGate.from_dict(row)
        if status and gate.status != status:
            continue
        items.append({**gate.to_dict(), "overdue": gate.overdue(now)})
    return {"count": len(items), "items": items,
            "segments": len(segments),
            "archive_segments": archive_segments,
            "rotation": rotation}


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


_FALSY = ("0", "off", "false", "no")


def wiring_enabled() -> bool:
    """推进安全点咨询 can_advance / Orca 自动建 gate 的总开关。

    默认开（交互协议深化）：gate 是本地 agent 提问（QUESTION:）与
    裁决回注的默认主路径，默认关等于装了没通电——建了 gate 也不挡
    派发、答案也不回流。无 pending gate 时咨询成本只是一次账本读。
    显式 AGENT_STACK_DECISION_GATE=0/off/false/no 才关；写错词按开
    处理（笔误不能悄悄关掉阻塞语义）。
    """
    return os.environ.get(_WIRING_ENV, "").strip().lower() not in _FALSY


def gate_from_question(question: str, *, topic: str, unit_id: str,
                       task_id: str = "", asked_by: str = "",
                       life: Path | None = None) -> dict:
    """本地 agent 的 QUESTION: → question gate（镜像 needs-human）。

    此前提示词教 agent 写 QUESTION:、解析器解析、然后无人消费——
    提问被静默吞掉。现在建 gate 绑 topic/unit/task，unit 停在推进
    安全点等裁决，裁决 option+note 经 resolved_answers 回注下一拍
    prompt。dedupe_key 按 topic/unit/task/问题哈希，重复提问不重复建。
    """
    q = str(question or "").strip()[:1000]
    dedupe = "question:" + hashlib.sha256(
        "|".join([topic, unit_id, task_id, q]).encode("utf-8")
    ).hexdigest()[:24]
    return create_gate(
        q, kind="question",
        options=[{"id": "provided",
                  "label": "已提供所需信息（见裁决备注）"},
                 {"id": "proceed_without",
                  "label": "无此信息继续（换路/做可逆假设）"}],
        topic=topic, unit_id=unit_id, task_id=task_id,
        asked_by=asked_by or "agent", dedupe_key=dedupe,
        mirror_needs_human=True, life=life)


def resolved_answers(*, topic: str = "", unit_id: str = "",
                     life: Path | None = None) -> list[dict]:
    """已裁决 gate 的答案（question/option/note），供回注 agent prompt。

    此前 resolve_gate 只改状态放行，裁决备注 agent 永远看不到——
    question 类 gate 的"已提供信息（见备注）"是空话。现在推进安全点
    把答案写进 unit inherit_context.decision_answers，下一拍派发
    的 prompt 带上，提问—裁决—回注才成闭环。
    """
    out = []
    for row in _rows(life):
        gate = DecisionGate.from_dict(row)
        if gate.status != "resolved":
            continue
        if topic and gate.topic and gate.topic != topic:
            continue
        if unit_id and gate.unit_id != unit_id:
            continue
        res = gate.resolution or {}
        out.append({
            "gate_id": gate.gate_id, "question": gate.question[:500],
            "option": str(res.get("option") or ""),
            "note": str(res.get("note") or "")[:1000],
            "by": str(res.get("by") or ""), "at": str(res.get("at") or ""),
            "kind": gate.kind, "task_id": gate.task_id})
    return out


def _orca_notice_question(ntype: str, subject: str, body: str) -> str:
    """把 Orca 通知的 subject/body 合成给裁决人的问题文案。"""
    question = subject or body or f"Orca worker {ntype or 'notice'} 待裁决"
    if body and subject and body not in subject:
        question = f"{subject}\n{body}"
    return question


def _orca_notice_dedupe_key(task_id: str, dispatch_id: str, ntype: str,
                            approval_id: str, subject: str,
                            body: str) -> str:
    """task/dispatch/type/subject/body 哈希，同一条重复投递只建一个 gate。"""
    dedupe_src = "|".join([
        task_id, dispatch_id, ntype, approval_id, subject, body])
    return "orca:" + hashlib.sha256(
        dedupe_src.encode("utf-8")).hexdigest()[:24]


def _orca_notice_external(notice: dict, ntype: str,
                          approval_id: str) -> dict:
    """透传给 gate.external 的 Orca 通知上下文字段。"""
    return {
        "source": "orca", "notice_type": ntype,
        "dispatch_id": str(notice.get("dispatch_id") or ""),
        "approval_id": approval_id,
        "allowed_actions": [str(a) for a in
                            notice.get("allowed_actions") or []],
        "person_only": bool(notice.get("person_only")),
        "message_id": str(notice.get("message_id") or ""),
        "thread_id": str(notice.get("thread_id") or ""),
    }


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
    question = _orca_notice_question(ntype, subject, body)
    task_id = str(notice.get("task_id") or "")
    approval_id = str(notice.get("approval_id") or "")
    dispatch_id = str(notice.get("dispatch_id") or "")
    dedupe_key = _orca_notice_dedupe_key(
        task_id, dispatch_id, ntype, approval_id, subject, body)
    external = _orca_notice_external(notice, ntype, approval_id)
    options = None if kind == "permission" else [
        {"id": "provided", "label": "已提供所需信息（见裁决备注）"},
        {"id": "proceed_without", "label": "无此信息继续（换路）"}]
    # 绑定维度：unit_id 优先，其次 topic，再次 Orca task_id；
    # 已有 topic/unit 绑定时不再用 task_id，避免无主维度歧义。
    bound_task_id = "" if (topic or unit_id) else task_id
    return create_gate(
        question, kind=kind, options=options,
        topic=topic, unit_id=unit_id, task_id=bound_task_id,
        asked_by="orca-worker", external=external,
        dedupe_key=dedupe_key, life=life,
        # Orca escalation 此前不镜像：gate 挡住人却在
        # needs-human/驾驶舱完全不可见。统一镜像出口。
        mirror_needs_human=True)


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


# ── 工具执行前审批 sink（第十三批） ──────────────────────────────────
#
# agents/tool_approval 的策略面判定「这次工具调用需不需要审批」，
# 本 sink 是裁决面：建 permission gate（allow/deny）并同步等裁决。
# 等待是 Orca permission 语义（worker 阻塞等批）；超时不执行、
# gate 留 pending（escalate 策略标升级仍阻塞），模型重试同一调用
# 经 dedupe 复用同一 gate 继续等——近似 Agents SDK 的中断/恢复，
# 不形成 blanket 放行：裁决后同调用再来会建新 gate 重新批。
# 镜像 needs-human 清单让旧清单可见（裁决时 resolve_gate 同步收口）。

_PRIOR_ROW_SKIP = object()


def _prior_row_context(row: dict, *, dedupe_key: str, fp: str):
    """校验既往裁决是否适用；返回 ext 字典 / None（停止）/ SKIP。"""
    if row.get("dedupe_key") != dedupe_key:
        return _PRIOR_ROW_SKIP
    if row.get("status") == "pending":
        return None  # 有 pending 在等：复用等待，不看更旧裁决
    if row.get("status") != "resolved":
        return _PRIOR_ROW_SKIP
    ext = row.get("external") if isinstance(
        row.get("external"), dict) else {}
    bound = str(ext.get("content_fingerprint") or "")
    if fp and bound and bound != fp:
        return _PRIOR_ROW_SKIP
    return ext


def _prior_allow_decision(life: Path | None, gate_id: str, fp: str,
                          age, claim_window: float):
    if age is not None and age <= claim_window:
        if _claim_allow(life, gate_id, fp, _mutate, _fmt, DecisionGateError):
            return {"decision": "allow", "gate_id": gate_id,
                    "detail": "迟批批准已原子消费（只对这一次"
                              "调用有效）",
                    "content_fingerprint": fp}
        return None  # 被并发抢先 claim：建新 gate
    return None  # 批准已超窗作废：建新 gate


def _prior_deny_decision(gate_id: str, age, deny_window: float):
    if deny_window > 0 and age is not None and age <= deny_window:
        return {"decision": "deny", "gate_id": gate_id,
                "detail": (f"同一调用 {int(age)}s 前已被拒绝"
                           f"（负缓存 {deny_window:g}s 内不重复"
                           "建 gate 刷审批），未执行，换路继续")}
    return None


def _prior_row_decision(row: dict, *, dedupe_key: str, fp: str, now,
                        claim_window: float, deny_window: float,
                        life: Path | None) -> object:
    """评估单条既往裁决。

    返回 ``_PRIOR_ROW_SKIP`` 表示该行不适用、继续看更旧记录；
    返回 dict 表示可直接定案；返回 None 表示停止扫描并建新 gate/等待。
    """
    ext = _prior_row_context(row, dedupe_key=dedupe_key, fp=fp)
    if ext is _PRIOR_ROW_SKIP:
        return _PRIOR_ROW_SKIP
    if ext is None:
        return None
    option = str((row.get("resolution") or {}).get("option") or "")
    resolved_at = _parse(str(
        (row.get("resolution") or {}).get("at") or ""))
    age = (now - resolved_at).total_seconds() \
        if resolved_at else None
    gate_id = str(row.get("gate_id") or "")
    if option == "allow" and not ext.get("claimed_at"):
        return _prior_allow_decision(life, gate_id, fp, age, claim_window)
    if option == "deny":
        return _prior_deny_decision(gate_id, age, deny_window)
    return None  # 最近裁决已消费/超窗：建新 gate


def _prior_tool_decision(life: Path | None, dedupe_key: str,
                         fp: str) -> dict | None:
    """同 dedupe_key 的既往裁决处置（迟批 allow / deny 负缓存）。

    返回 sink 结论 dict 表示可直接定案；None 表示无可用既往裁决，
    走正常建 gate/等待。pending 不在这里定案（等待环复用它）。
    指纹不一致的既往裁决一律不适用（被审对象已变）。
    """
    if not dedupe_key:
        return None
    now = datetime.now()
    claim_window = _env_seconds(
        _TOOL_APPROVAL_CLAIM_WINDOW_ENV,
        _TOOL_APPROVAL_DEFAULT_CLAIM_WINDOW_S)
    deny_window = _env_seconds(
        _TOOL_APPROVAL_DENY_CACHE_ENV,
        _TOOL_APPROVAL_DEFAULT_DENY_CACHE_S)
    for row in reversed(_rows(life)):
        decision = _prior_row_decision(
            row, dedupe_key=dedupe_key, fp=fp, now=now,
            claim_window=claim_window, deny_window=deny_window, life=life)
        if decision is _PRIOR_ROW_SKIP:
            continue
        return decision
    return None


def _create_tool_approval_gate(request: dict, *, tool: str, category: str,
                               summary: str, topic: str, unit_id: str,
                               key: str, fp: str, asked_by: str,
                               wait: float, life: Path | None):
    question = _tool_approval_question(
        request, tool, category, summary, topic, unit_id, fp)
    return create_gate(
        question, kind="permission",
        topic=topic, unit_id=unit_id,
        task_id="" if (topic or unit_id) else (key or "tool-approval"),
        asked_by=asked_by,
        timeout_policy="escalate",
        timeout=timedelta(seconds=wait) if wait > 0 else None,
        dedupe_key=str(request.get("dedupe_key") or ""),
        mirror_needs_human=True,
        external={"source": "tool_approval", "tool": tool,
                  "category": category,
                  "policy_source": str(
                      request.get("policy_source") or "verb"),
                  "arguments_summary": summary[:500],
                  "content_fingerprint": fp},
        life=life)


def _tool_approval_row_result(row: dict, gate_id: str, fp: str,
                              *, life: Path | None = None):
    """已收口 gate → sink 结论；pending 返回 None。"""
    if row.get("status") == "resolved":
        option = str((row.get("resolution") or {}).get("option") or "")
        if option == "allow":
            row_ext = (row.get("external")
                       if isinstance(row.get("external"), dict) else {})
            row_fp = str(row_ext.get("content_fingerprint") or "")
            if fp and row_fp and row_fp != fp:
                return {"decision": "deny", "gate_id": gate_id,
                        "detail": ("批准的对象内容指纹与当前调用不一致"
                                   "（被审对象已变化），原批准不适用；"
                                   "请重新发起审批")}
            # 原子 claim：并发等同一 gate 的两个调用只有一个
            # 能消费这次批准，另一个建新 gate 重新审批。
            if not _claim_allow(life, gate_id, fp, _mutate, _fmt, DecisionGateError):
                return {"decision": "deny", "gate_id": gate_id,
                        "detail": ("批准已被并发的同一调用消费"
                                   "（批准只对一次执行有效），"
                                   "未执行；重试将建新 gate")}
            return {"decision": "allow", "gate_id": gate_id,
                    "detail": "裁决人已批准这一次调用",
                    "content_fingerprint": fp}
        return {"decision": "deny", "gate_id": gate_id,
                "detail": f"裁决人拒绝（{option or 'deny'}），"
                          "未执行，换路继续"}
    if row.get("status") == "cancelled":
        return {"decision": "cancelled", "gate_id": gate_id,
                "detail": "审批 gate 已取消，未执行"}
    if row.get("status") == "expired":
        return {"decision": "cancelled", "gate_id": gate_id,
                "detail": "审批 gate 已因账本轮转清理过期，未执行；"
                          "重试同一调用将建新 gate 重新审批"}
    return None


def gate_for_tool_approval(request: dict, *,
                           life: Path | None = None,
                           wait_s: float | None = None,
                           poll_s: float = 0.2) -> dict:
    """工具审批请求 → permission gate + 等裁决。返回 sink 结论 dict。

    decision: allow|deny|timeout|cancelled|error。建 gate 失败是
    error（调用方 fail-closed 不执行）；等待期间 gate 被取消是
    cancelled；到期仍 pending 是 timeout 且 gate 留账。
    """
    tool, category, summary, topic, unit_id, key, fp = \
        _tool_approval_fields(request)
    wait = _tool_approval_wait_s(wait_s)
    # asked_by 走 flows 主体构造器（flow→gateways 向下合法，局部
    # import 免 decision_gate 常规加载拉起 message 队列面）：标注与
    # 手拼逐字节一致；role 拼不出合法主体时按建 gate 失败口径
    # 返回 error，调用方 fail-closed 不执行，不产不可解析标注。
    from agent_stack.gateways.message.flows import tool_approval_subject
    try:
        asked_by = tool_approval_subject(request.get("role") or "agent")
    except ValueError as exc:
        return {"decision": "error", "gate_id": "",
                "detail": f"工具审批主体标注非法，未执行：{exc}"}
    prior = _prior_tool_decision(
        life, str(request.get("dedupe_key") or ""), fp)
    if prior is not None:
        return prior
    out = _create_tool_approval_gate(
        request, tool=tool, category=category, summary=summary,
        topic=topic, unit_id=unit_id, key=key, fp=fp,
        asked_by=asked_by, wait=wait, life=life)
    if not out.get("ok"):
        return {"decision": "error", "gate_id": "",
                "detail": f"decision gate 创建失败："
                          f"{out.get('why') or '未知'}"}
    gate = out["gate"]
    gate_id = str(gate.get("gate_id") or "")
    # 审批绑定被审对象内容指纹：复用的 gate 若绑的是另一份内容，
    # 原批准不适用，拒绝并要求重新审批（dedupe 命中旧 gate 也走这里）。
    gate_ext = gate.get("external") if isinstance(gate.get("external"), dict) else {}
    bound_fp = str(gate_ext.get("content_fingerprint") or "")
    if fp and bound_fp and bound_fp != fp:
        return {"decision": "deny", "gate_id": gate_id,
                "detail": ("审批 gate 绑定的对象内容指纹与本次请求不一致"
                           "（被审对象已变化），原批准不适用；请重新发起审批")}
    deadline = time.monotonic() + wait
    while True:
        row = get_gate(gate_id, life=life)
        if row is None:
            return {"decision": "error", "gate_id": gate_id,
                    "detail": "gate 账本读不到已建 gate，fail-closed"}
        result = _tool_approval_row_result(row, gate_id, fp, life=life)
        if result is not None:
            return result
        if time.monotonic() >= deadline:
            return {"decision": "timeout", "gate_id": gate_id,
                    "detail": f"等待审批 {wait:g}s 超时未裁决，未执行；"
                              f"gate {gate_id} 仍 pending，迟批 allow "
                              "后在消费窗口内重试同一调用可原子消费"
                              "该批准（只一次）"}
        time.sleep(max(0.01, min(poll_s,
                                 deadline - time.monotonic())))


def install_tool_approval_sink(*, life: Path | None = None,
                               wait_s: float | None = None,
                               poll_s: float = 0.2) -> bool:
    """把 gate 裁决回调注入 agents/tool_approval（分层反转，
    同 install_orca_gate_sink 先例）。重复安装幂等；模块不可用
    返回 False 不抛。"""
    try:
        from agent_stack.agents import tool_approval as TA
    except Exception:  # noqa: BLE001  # noqa: swallow（模块不可用则不安装，调用方看返回值）
        return False
    if getattr(TA, "APPROVAL_SINK", None) is not None:
        return True

    def sink(request: dict) -> dict:
        return gate_for_tool_approval(
            request, life=life, wait_s=wait_s, poll_s=poll_s)

    TA.APPROVAL_SINK = sink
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


def _pushback_reason(gate: dict, option: str, note: str) -> str:
    """回推给 Orca 的裁决理由（优先用户备注，截断 500 字）。"""
    return (note or f"decision gate {gate.get('gate_id')} "
            f"裁决：{option}")[:500]


def _permission_pushback(gate: dict, ext: dict, option: str,
                         reason: str) -> tuple[list, str]:
    """permission 类 gate 的 approve/deny argv；不可回推时返回错误原因。"""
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


def _question_pushback(gate: dict, ext: dict, option: str,
                        reason: str) -> tuple[list, str]:
    """question 类 gate 的 send --for argv；缺 message_id 时返回错误原因。"""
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


def _pushback_argv(gate: dict, option: str, note: str) -> tuple[list, str]:
    """裁决 → Orca argv；无法回推返回 ([], unsupported 原因)。"""
    ext = gate.get("external") or {}
    reason = _pushback_reason(gate, option, note)
    kind = gate.get("kind")
    if kind == "permission":
        return _permission_pushback(gate, ext, option, reason)
    if kind == "question":
        return _question_pushback(gate, ext, option, reason)
    return [], f"kind={kind!r} 无 Orca 回推命令面"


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
        if gate.status == "expired":
            state["why"] = ("gate 已因账本轮转清理过期（pending 裁决"
                            "窗口已过，阻塞已解除），不能裁决；"
                            "仍需裁决请建新 gate")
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
            close_mirrored_row(
                life, row["mirrored_sig"],
                note=f"decision gate 裁决：{option}",
                who=by, now=now)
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
        if gate.status == "expired":
            state["why"] = ("gate 已因账本轮转清理过期，阻塞已解除，"
                            "无需取消")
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
        if state["result"] == "ok" and row.get("mirrored_sig"):
            # 与 resolve 同口径收口镜像行，不留指向已取消
            # gate 的僵尸卡。
            close_mirrored_row(
                life, row["mirrored_sig"],
                note=f"decision gate 已取消：{reason}"[:200],
                who=by, now=now)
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


def _extract_cli_note(rest: list[str]) -> tuple[str, list[str]]:
    """从参数里取出 ``--note <text>``，返回 (note, 剩余参数)。"""
    note = ""
    if "--note" in rest:
        i = rest.index("--note")
        if i + 1 < len(rest):
            note, rest = rest[i + 1], rest[:i] + rest[i + 2:]
    return note, rest


def _print_gate_list(out: dict) -> None:
    """打印 pending gate 列表（含超时标记与选项）。"""
    if not out["items"]:
        print("没有 pending decision gate。")
        return
    for g in out["items"]:
        print(f"  [{g['gate_id']}] ({g['kind']}) {g['question'][:64]}")
        print(f"    阻塞 topic={g['topic'] or '-'} "
              f"unit={g['unit_id'] or '-'} 裁决人 {g['decider']}"
              + (" · 已超时" if g["overdue"] else ""))
        print("    选项：" + " / ".join(
            f"{o['id']}={o['label']}" for o in g["options"]))


def _run_cli_action(cmd: str, rest: list[str], note: str) -> int | None:
    """执行 resolve/cancel/sweep 动作并打印结果。

    命令不匹配（参数个数不对或未知动作）时返回 None，由调用方打印用法。
    """
    if cmd == "resolve" and len(rest) == 2:
        out = resolve_gate(rest[0], rest[1], note=note)
    elif cmd == "cancel" and len(rest) == 1:
        out = cancel_gate(rest[0], reason=note)
    elif cmd == "sweep":
        out = sweep_timeouts()
        print(json.dumps(out, ensure_ascii=False))
        return 0
    else:
        return None
    if out.get("ok"):
        print("✓ " + str(out.get("detail") or "ok"))
        return 0
    print("✗ " + str(out.get("why") or "失败"), file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "list"
    rest = args[1:] if args else []
    note, rest = _extract_cli_note(rest)
    if cmd in ("list", "ls"):
        _print_gate_list(list_gates())
        return 0
    rc = _run_cli_action(cmd, rest, note)
    if rc is None:
        print(_USAGE, file=sys.stderr)
        return 2
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
