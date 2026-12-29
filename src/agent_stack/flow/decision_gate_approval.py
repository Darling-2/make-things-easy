"""工具审批超时、环境窗口、请求字段与问题文案 helper。"""

from __future__ import annotations

import os
from pathlib import Path


_TOOL_APPROVAL_TIMEOUT_ENV = "AGENT_STACK_TOOL_APPROVAL_TIMEOUT_S"
_TOOL_APPROVAL_DEFAULT_WAIT_S = 300.0
#: 迟批 allow 可消费窗口：等待超时后人迟批，同一调用在窗口内
#: 重试可原子 claim 这次批准（只消费一次）；超窗批准作废建新 gate。
_TOOL_APPROVAL_CLAIM_WINDOW_ENV = "AGENT_STACK_TOOL_APPROVAL_CLAIM_WINDOW_S"
_TOOL_APPROVAL_DEFAULT_CLAIM_WINDOW_S = 3600.0
#: deny 负缓存窗口：同调用被拒后窗口内重试直接回 deny 不再建
#: gate 刷审批；超窗可重新申请（情况可能已变）。
_TOOL_APPROVAL_DENY_CACHE_ENV = "AGENT_STACK_TOOL_APPROVAL_DENY_CACHE_S"
_TOOL_APPROVAL_DEFAULT_DENY_CACHE_S = 300.0


def _env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:  # noqa: swallow（写错退默认，不猜测放宽/缩短窗口）
        return default


def _tool_approval_wait_s(explicit: float | None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = os.environ.get(_TOOL_APPROVAL_TIMEOUT_ENV, "").strip()
    try:
        return max(0.0, float(raw)) if raw \
            else _TOOL_APPROVAL_DEFAULT_WAIT_S
    except ValueError:  # noqa: swallow（等待时长写错退默认，不猜测缩短/放宽）
        return _TOOL_APPROVAL_DEFAULT_WAIT_S


def _tool_approval_fields(request: dict) -> tuple:
    tool = str(request.get("tool") or "")
    category = str(request.get("category") or "")
    summary = str(request.get("arguments_summary") or "")
    topic = str(request.get("topic") or "")
    unit_id = str(request.get("unit_id") or "")
    key = str(request.get("key") or "")
    fp = str(request.get("content_fingerprint") or "")
    if not unit_id and key:
        parts = key.split(":")
        unit_id = parts[1] if len(parts) >= 3 and parts[0] else ""
    return tool, category, summary, topic, unit_id, key, fp


def _tool_approval_question(request: dict, tool: str, category: str,
                            summary: str, topic: str, unit_id: str,
                            fp: str) -> str:
    fp_line = f"内容指纹：{fp}\n" if fp else ""
    return (f"工具审批：{tool}（{category}）"
            f"{'，' + str(request.get('reason')) if request.get('reason') else ''}\n"
            f"参数：{summary}\n"
            f"{fp_line}"
            f"来源 role={request.get('role') or '-'} "
            f"topic={topic or '-'} unit={unit_id or '-'}。"
            "allow 只批准这一次调用；deny 后模型换路继续。")


def _claim_allow(life: Path | None, gate_id: str, fp: str, mutate, fmt, gate_error) -> bool:
    """原子 claim 一次 allow：锁内校验 resolved/allow/指纹/未消费
    后写 claimed_at。并发同调用只有一个能 claim 成功，另一个
    必须建新 gate 重新审批——批准只对一次执行有效。"""
    state = {"ok": False}

    def apply(gate):
        if gate.status != "resolved":
            return False
        if str(gate.resolution.get("option") or "") != "allow":
            return False
        ext = gate.external if isinstance(gate.external, dict) else {}
        if ext.get("claimed_at"):
            return False
        bound = str(ext.get("content_fingerprint") or "")
        if fp and bound and bound != fp:
            return False
        gate.external = {**ext, "claimed_at": fmt(None),
                         "claim_count": int(ext.get("claim_count") or 0) + 1}
        state["ok"] = True
        return True

    try:
        mutate(life, gate_id, apply)
    except gate_error:
        return False
    return state["ok"]
