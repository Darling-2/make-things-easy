"""Orca 接入面：escalation/question 建 gate + 裁决回推。

从 decision_gate.py 拆出（2026-12-30 结构收敛）：notice 解析、
gate sink 注入、approve/deny/send 回推收据都在这里；gate 状态机
本体（create_gate/_mutate/_audit）在 decision_gate.py，由后者导入
本模块后调用 ``_bind_core`` 注入自身，本模块调用时读取，避免成环。
回推语义与核实结论见下方 pushback 段注释。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime
from pathlib import Path

from agent_stack.flow.decision_gate_store import _fmt

_CORE = None


def _bind_core(module) -> None:
    """Bind ``flow.decision_gate`` so this facade can call its state machine."""
    global _CORE
    _CORE = module


def _core_module():
    if _CORE is None:
        raise RuntimeError(
            "decision_gate_orca 未绑定 decision_gate；请经 decision_gate 导入")
    return _CORE



_TRUTHY = ("1", "on", "true", "yes")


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
    return _core_module().create_gate(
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
# 回推只是把结果送回 Orca worker；失败/不支持只留痕，不改裁决、
# 不把 gate 打回 pending。worker 等待期 driver 轮询语义不变。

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

    def apply(g) -> bool:
        g.external = {**g.external, "pushback": receipt}
        return True

    core = _core_module()
    core._mutate(life, str(gate.get("gate_id") or ""), apply)
    core._audit(life, who=by, action="gate_orca_pushback",
           target=str(gate.get("gate_id") or ""),
           result=receipt["status"], detail=receipt["detail"], now=now)
    return receipt

