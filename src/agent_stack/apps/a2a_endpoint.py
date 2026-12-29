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

#: 显式声明 Agent Card 的 A2A JSON-RPC 接口地址（缺省由 CARD_URL 派生）。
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


def submit(goal: str, message_id: str, context_id: str = "") -> dict:
    """messageId 作幂等 request_id 提交外部任务，返回 SubmitResult dict。"""
    from agent_stack.flow import delivery_dispatch as DD
    note = f"a2a contextId={context_id[:200]}" if context_id else ""
    try:
        result = DD.submit_external(
            goal, submitted_by="a2a", request_id=message_id, note=note)
        return result.to_dict()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（提交异常转成回调失败结果，由协议层回 JSON-RPC 错误，不让网关线程抛裸栈）
        return {"ok": False, "topic": "",
                "error": f"{type(exc).__name__}: {exc}"}


def _delivery_summary(store, topic: str) -> str:
    from agent_stack.flow import delivery_dispatch as DD
    try:
        payload = DD.build_payload(store, topic)
        return str(payload.get("summary") or "").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（摘要产物只是 GetTask 的附加信息：manifest/摘要文件缺失或损坏不应让任务查询整体失败）
        return ""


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
        summary = _delivery_summary(store, topic.name)
        if summary:
            artifacts.append({"artifactId": "result", "name": "result",
                              "text": summary})
    return {"id": topic.name, "context_id": topic.name, "state": state,
            "message": "; ".join(parts), "artifacts": artifacts}


def task_view(topic_id: str) -> dict | None:
    """按 task id（= topic 名）读任务视图；不存在返回 None。"""
    if not _safe_topic_id(topic_id):
        return None
    store = TopicStore()
    if not store.exists(topic_id):
        return None
    return _topic_view(store.load(topic_id), store)


def cancel(topic_id: str) -> dict:
    """CancelTask → 复用控制台 close 动作（outcome=cancelled + 收口）。"""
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
               limit: int = 50, offset: int = 0) -> dict:
    """ListTasks 后端：按更新时间倒序列出 Topic（contextId=task id）。"""
    store = TopicStore()
    rows = []
    for topic in store.list():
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


def jsonrpc_response(payload: Any,
                     version_header: str = "") -> tuple[dict, list[tuple[str, str]]]:
    """gateway POST /v1/a2a 入口：返回 (JSON-RPC 响应对象, 响应头列表)。"""
    response = A2AS.handle_jsonrpc(
        payload, submit=submit, load_task=task_view, cancel=cancel,
        list_tasks=list_tasks)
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