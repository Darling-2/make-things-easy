"""a2a_endpoint —— A2A 服务端协议适配的真实后端接线。

``gateways/external/a2a_server.py`` 只做 JSON-RPC 协议翻译（不 import
flow/apps）；本模块在 apps 层提供回调：外部提交、任务视图、取消与任务
列表，全部走既有账本 / 控制面动作，不另建旁路状态。
"""
from __future__ import annotations

import os
from typing import Any

from agent_stack.contracts import TopicPhase
from agent_stack.gateways.external import a2a_server as A2AS
from agent_stack.gateways.external.agent_card import A2A_PROTOCOL_VERSION
from agent_stack.store.topic import TopicStore

A2A_URL_ENV = "AGENT_STACK_CARD_A2A_URL"


def card_rpc_url(environ=None) -> str:
    """Agent Card 要声明的 JSON-RPC 接口地址；空卡 URL 时返回空串。"""
    env = os.environ if environ is None else environ
    override = str(env.get(A2A_URL_ENV) or "").strip()
    if override:
        return override
    base = str(env.get("AGENT_STACK_CARD_URL") or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1/a2a"):
        return base
    return base + "/v1/a2a"


def _safe_topic_id(topic_id: str) -> bool:
    value = str(topic_id or "")
    if not value or value in (".", ".."):
        return False
    return not any(ch in value for ch in ("/", "\\", "\x00"))


def submit(goal: str, message_id: str, context_id: str = "",
           principal: str = "") -> dict:
    """messageId 作幂等 request_id 提交外部任务，返回 SubmitResult dict。

    幂等键与任务归属都绑 principal（gateway 由 token 指纹派生，
    不可伪造）：旧版 messageId 全局键可被预占/跨主体重放读结果，
    submitted_by 写死 "a2a" 使任一 operate 可读/取消全部 Topic。
    """
    from agent_stack.flow import delivery_dispatch as DD
    note = f"a2a contextId={context_id[:200]}" if context_id else ""
    owner = principal or "a2a"
    request_id = f"{owner}:{message_id}" if principal else message_id
    try:
        result = DD.submit_external(
            goal, submitted_by=owner, request_id=request_id, note=note)
        return result.to_dict()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（提交异常转成回调失败结果，由协议层回 JSON-RPC 错误，不让网关线程抛裸栈）
        return {"ok": False, "topic": "",
                "error": f"{type(exc).__name__}: {exc}"}


def _delivery_payload(store, topic: str) -> dict:
    from agent_stack.flow import delivery_dispatch as DD
    try:
        payload = DD.build_payload(store, topic)
        return dict(payload) if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001  # noqa: swallow（摘要产物只是 GetTask 的附加信息：manifest/摘要文件缺失或损坏不应让任务查询整体失败）
        return {}


def _topic_view(topic, store) -> dict:
    state = A2AS.state_for_topic(topic.phase, topic.terminal_outcome)
    parts = [f"phase={topic.phase}"]
    if topic.terminal_outcome:
        parts.append(f"outcome={topic.terminal_outcome}")
    reason = str(getattr(topic, "closed_reason", "") or "").strip()
    if reason:
        parts.append(f"reason={reason[:200]}")
    artifacts: list[dict] = []
    if topic.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
        payload = _delivery_payload(store, topic.name)
        summary = str(payload.get("summary") or "").strip()
        if summary:
            files = [dict(f) for f in (payload.get("artifacts") or [])
                     if isinstance(f, dict)]
            artifacts.append({
                "artifactId": "result", "name": "result",
                "text": summary, "summary": summary, "files": files,
                "data": {
                    "topic": topic.name,
                    "phase": str(topic.phase or ""),
                    "outcome": str(payload.get("outcome")
                                   or topic.terminal_outcome or ""),
                    "goal": str(payload.get("goal") or ""),
                    "completeness": payload.get("completeness") or {},
                    "verify": payload.get("verify") or {},
                    "artifactCount": len(files),
                },
            })
    return {"id": topic.name, "context_id": topic.name, "state": state,
            "message": "; ".join(parts), "artifacts": artifacts}


def _owned(topic, principal: str, admin: bool) -> bool:
    if admin:
        return True
    owner = str(getattr(getattr(topic, "tag", None), "submitted_by", "")
                or "")
    return owner == (principal or "a2a")


def task_view(topic_id: str, principal: str = "",
              admin: bool = False) -> dict | None:
    """按 task id 读任务视图；不存在或非本人任务都返回 None（同形）。"""
    if not _safe_topic_id(topic_id):
        return None
    store = TopicStore()
    if not store.exists(topic_id):
        return None
    topic = store.load(topic_id)
    if not _owned(topic, principal, admin):
        return None
    return _topic_view(topic, store)


def cancel(topic_id: str, principal: str = "",
           admin: bool = False) -> dict:
    """CancelTask → 复用控制台 close 动作（outcome=cancelled + 收口）。

    非本人任务与不存在同形拒绝，不泄漏存在性。
    """
    if task_view(topic_id, principal, admin) is None:
        return {"ok": False, "not_cancelable": False,
                "error": "task not found"}
    from agent_stack.apps import console as CONSOLE
    try:
        result = CONSOLE.action(
            {"action": "close", "topic": topic_id,
             "reason": "A2A CancelTask"}, who="a2a")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（取消异常转成回调失败结果，由协议层映射为 JSON-RPC 错误）
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if result.get("ok"):
        return {"ok": True}
    why = str(result.get("why") or "取消失败")
    return {"ok": False, "not_cancelable": "不能终止" in why,
            "error": why}


def list_tasks(*, context_id: str = "", state: str = "",
               limit: int = 50, offset: int = 0,
               principal: str = "", admin: bool = False) -> dict:
    """ListTasks 后端：只列本人提交的 A2A 任务（admin 全列）。"""
    store = TopicStore()
    rows = []
    for topic in store.list():
        if not _owned(topic, principal, admin):
            continue
        if context_id and topic.name != context_id:
            continue
        canonical = A2AS.state_for_topic(topic.phase, topic.terminal_outcome)
        if state and canonical != state:
            continue
        rows.append(topic)
    rows.sort(key=lambda t: (str(t.updated_at or ""), t.name), reverse=True)
    total = len(rows)
    page = rows[offset: offset + limit] if 0 <= offset < total else []
    return {"tasks": [_topic_view(topic, store) for topic in page],
            "total": total}


def jsonrpc_response(payload: Any, version_header: str = "",
                     principal: str = "",
                     admin: bool = False) -> tuple[dict, list[tuple[str, str]]]:
    """gateway POST /v1/a2a 入口：返回 (JSON-RPC 响应对象, 响应头列表)。"""
    response = A2AS.handle_jsonrpc(
        payload,
        submit=lambda g, m, c="": submit(g, m, c, principal),
        load_task=lambda t: task_view(t, principal, admin),
        cancel=lambda t: cancel(t, principal, admin),
        list_tasks=lambda **kw: list_tasks(
            principal=principal, admin=admin, **kw))
    method = str(payload.get("method") or "") if isinstance(payload, dict) else ""
    header_version = str(version_header or "").strip()
    v1 = A2AS.is_v1_method(method) or header_version.startswith("1.")
    headers: list[tuple[str, str]] = []
    if v1:
        headers.append(
            ("A2A-Version", header_version or A2A_PROTOCOL_VERSION))
    return response, headers


def parse_error_response(exc: BaseException) -> dict:
    """请求体不是合法 JSON 时的 JSON-RPC ParseError 响应。"""
    return A2AS.rpc_error(None, A2AS.ERR_PARSE,
                          f"Invalid JSON payload: {exc}")


__all__ = ["A2A_URL_ENV", "card_rpc_url", "cancel", "jsonrpc_response",
           "list_tasks", "parse_error_response", "submit", "task_view"]