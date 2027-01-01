"""a2a_server —— A2A v1.0 JSON-RPC 服务端任务入口（纯协议翻译层）。

对外把本系统的 Topic 生命周期翻译为 A2A Task；本模块不直接读写账本、
不 import flow/apps（分层：gateways 在 flow 之下）。gateway 注入
``submit/load_task/cancel/list_tasks`` 回调，本模块只负责 JSON-RPC
信封、参数校验、方法分派与方言（v1 PascalCase / v0.2 斜杠）响应形状。

已实现的同步方法（JSON-RPC binding）：
  · ``SendMessage`` / ``message/send``：文本消息提交为外部 Topic，立即
    返回 Task（submitted/working，不阻塞等跑完；调用方用 ``GetTask``
    轮询）。messageId 作幂等 request_id：同 messageId 重放返回同一 Task。
  · ``GetTask`` / ``tasks/get``：按 id 返回当前 Task 状态与摘要产物。
  · ``CancelTask`` / ``tasks/cancel``：关闭未终态任务
    （outcome=cancelled）；已 canceled 幂等返回，completed/failed 返回
    ``TaskNotCancelableError``。
  · ``ListTasks``（仅 v1）：按 contextId / status 过滤 + 分页列出任务。
    默认不返回 artifacts（``includeArtifacts`` 显式 true 才带）。

未实现（明确 -32601，不冒充）：``SendStreamingMessage``、
``SubscribeToTask``、push notification 配置 CRUD、``GetExtendedAgentCard``；
Agent Card 的 capabilities 不声明 streaming/pushNotifications。

映射口径：
  · task id = topic 名（稳定、唯一）；contextId 也等于 topic 名。本服务
    不做多轮上下文续接：传入的 contextId 只校验长度并记入提交 note，
    新任务仍返回自己的 contextId。
  · v1（PascalCase 方法）状态用 ``TASK_STATE_*`` 枚举、role 用
    ``ROLE_AGENT``、``SendMessage`` 结果包在 ``{"task": ...}``；v0.2
    （斜杠方法）用小写状态、role=``agent``、带 ``kind: "task"``，
    Task 直接在 ``result``。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from agent_stack.contracts import TopicPhase
from agent_stack.gateways.external.agent_card import A2A_PROTOCOL_VERSION
from agent_stack.gateways.external.a2a_wire import (
    data_part,
    extract_parts,
    extract_texts,
    text_part,
)

JSONRPC_VERSION = "2.0"

ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_TASK_NOT_FOUND = -32001
ERR_TASK_NOT_CANCELABLE = -32002
ERR_UNSUPPORTED_OPERATION = -32004

V1_METHODS = frozenset({"SendMessage", "GetTask", "CancelTask", "ListTasks"})
_LEGACY_TO_V1 = {
    "message/send": "SendMessage",
    "tasks/get": "GetTask",
    "tasks/cancel": "CancelTask",
}
_TERMINAL_STATES = frozenset({
    "completed", "failed", "canceled", "rejected"})
_KNOWN_STATES = frozenset({
    "submitted", "working", "input-required", "completed", "failed",
    "canceled", "rejected", "auth-required"})
_SUBMITTED_PHASES = frozenset({
    TopicPhase.RECEIVED.value, TopicPhase.TAGGED.value,
    TopicPhase.DISCOVERING.value, TopicPhase.PLANNING.value,
    TopicPhase.DISPATCHED.value})
_WORKING_PHASES = frozenset({
    TopicPhase.RUNNING.value, TopicPhase.ASSEMBLING.value,
    TopicPhase.MERGING.value, TopicPhase.FINAL_REVIEW.value})

MAX_MESSAGE_ID = 200
MAX_CONTEXT_ID = 200
MIN_GOAL = 4
MAX_GOAL = 2000


class RPCError(Exception):
    """协议层错误：携带 JSON-RPC 错误码，由 ``handle_jsonrpc`` 转成信封。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)


def rpc_error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id,
            "error": {"code": int(code), "message": str(message)}}


def rpc_result(request_id: Any, result: Any) -> dict:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def is_v1_method(method: str) -> bool:
    return str(method or "").strip() in V1_METHODS


def state_for_topic(phase: str, terminal_outcome: str = "") -> str:
    """Topic 相位/终态 → A2A 规范小写状态（再按方言格式化）。"""
    value = str(phase or "").strip()
    if value in _SUBMITTED_PHASES:
        return "submitted"
    if value in _WORKING_PHASES:
        return "working"
    if value == TopicPhase.PAUSED.value:
        return "input-required"
    if value == TopicPhase.CLOSED.value:
        outcome = str(terminal_outcome or "").strip().lower()
        if outcome == "succeeded":
            return "completed"
        if outcome in ("cancelled", "canceled"):
            return "canceled"
        return "failed"
    return "failed"


def state_name(state: str, *, v1: bool) -> str:
    canonical = str(state or "").strip().lower()
    if not v1:
        return canonical
    return "TASK_STATE_" + canonical.replace("-", "_").upper()


def canonical_state(value: Any) -> str:
    """把 v1 ``TASK_STATE_*`` 或 v0.2 小写状态归一成同一小写词表。"""
    text = str(value or "").strip().lower()
    if text.startswith("task_state_"):
        text = text[len("task_state_"):].replace("_", "-")
    return {"cancelled": "canceled"}.get(text, text)


def parts_text(parts: Any) -> str:
    """从消息 parts 提取文本（兼容 v1 ``text`` 与 v0.2 ``kind:text``）。"""
    return "\n".join(extract_texts(parts)).strip()


def _validate_message(params: dict) -> tuple[dict, str, str]:
    """校验 SendMessage 信封字段并返回 (message, messageId, contextId)。"""
    message = params.get("message")
    if not isinstance(message, dict):
        raise RPCError(ERR_INVALID_PARAMS, "params.message 必须是对象")
    role = str(message.get("role") or "").strip()
    if role not in ("user", "USER", "ROLE_USER"):
        raise RPCError(
            ERR_INVALID_PARAMS,
            f"message.role 必须是 user/ROLE_USER（收到 {role or '空'}）")
    message_id = str(message.get("messageId") or "").strip()
    if not message_id:
        raise RPCError(ERR_INVALID_PARAMS, "message.messageId 必填")
    if len(message_id) > MAX_MESSAGE_ID:
        raise RPCError(
            ERR_INVALID_PARAMS,
            f"message.messageId 超过 {MAX_MESSAGE_ID} 字符")
    context_id = str(message.get("contextId") or "").strip()
    if len(context_id) > MAX_CONTEXT_ID:
        raise RPCError(
            ERR_INVALID_PARAMS,
            f"message.contextId 超过 {MAX_CONTEXT_ID} 字符")
    return message, message_id, context_id


def parse_message_parts(params: dict) -> dict:
    """结构化解析入站消息：text/messageId/contextId 与 data/file parts。"""
    message, message_id, context_id = _validate_message(params)
    bundle = extract_parts(message.get("parts"))
    text = "\n".join(t for t in bundle["texts"] if t.strip()).strip()
    return {"text": text, "message_id": message_id,
            "context_id": context_id, "data_parts": bundle["data"],
            "file_parts": bundle["files"]}


def extract_message_data(params: dict) -> list[dict]:
    """容错提取入站消息里的全部 DataPart（原生 dict 列表）。"""
    message = params.get("message") if isinstance(params, dict) else None
    if not isinstance(message, dict):
        return []
    return extract_parts(message.get("parts"))["data"]


def parse_message(params: dict) -> tuple[str, str, str]:
    """校验 SendMessage 参数并返回 ``(text, messageId, contextId)``。"""
    parsed = parse_message_parts(params)
    if not parsed["text"]:
        raise RPCError(ERR_INVALID_PARAMS, "message.parts 缺文本内容")
    return parsed["text"], parsed["message_id"], parsed["context_id"]


_STRUCTURED_TAG = "\n\n[结构化契约数据] "


def compose_goal(text: str, data_parts: list[dict], file_parts: list[dict],
                 *, limit: int = MAX_GOAL) -> str:
    """把入站 DataPart/FilePart 以清晰 JSON 附在目标后（总长守 limit）。"""
    body = str(text or "")
    if not data_parts and not file_parts:
        return body
    payload: dict = {}
    if data_parts:
        payload["data"] = data_parts
    if file_parts:
        payload["files"] = file_parts
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"))
    except (TypeError, ValueError):
        return body
    budget = limit - len(body) - len(_STRUCTURED_TAG)
    if budget <= 0:
        return body
    if len(encoded) > budget:
        raw_bytes = encoded.encode("utf-8")
        compact = json.dumps(
            {"truncated": True, "bytes": len(raw_bytes),
             "sha256": hashlib.sha256(raw_bytes).hexdigest(),
             "dataParts": len(data_parts), "fileParts": len(file_parts)},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(compact) <= budget:
            return body + _STRUCTURED_TAG + compact
        return body
    return body + _STRUCTURED_TAG + encoded


def _message_payload(message_id: str, role: str, text: str,
                     *, v1: bool) -> dict:
    part = {"text": text} if v1 else {"kind": "text", "text": text}
    return {"messageId": message_id, "role": role, "parts": [part]}


def _normalize_files(raw: Any) -> list[dict]:
    """交付清单 files 规范为 dict 列表（字符串条目转 name）。"""
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    out: list[dict] = []
    for item in items:
        if isinstance(item, dict):
            out.append(dict(item))
        elif isinstance(item, str) and item.strip():
            out.append({"name": item.strip()})
    return out


def _task_artifacts(raw: Any, *, v1: bool, task_id: str = "",
                    context_id: str = "", state: str = "") -> list[dict]:
    """artifact 条目 → TextPart 人类报告 + DataPart 交付清单/状态元数据。"""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    dialect = "v1" if v1 else "v0.2"
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        artifact_id = str(item.get("artifactId") or f"artifact-{index}")
        name = str(item.get("name") or "result")
        text = str(item.get("text") or "").strip()
        summary = str(item.get("summary") or "").strip()
        item_data = item.get("data") if isinstance(item.get("data"), dict) \
            else {}
        files = _normalize_files(item.get("files"))
        if not files and item_data.get("files"):
            files = _normalize_files(item_data.get("files"))
        if not (text or summary or files or item_data):
            continue
        segments: list[str] = []
        if text:
            segments.append(text)
        if summary and summary != text:
            segments.append(summary)
        if files:
            listing = ["交付清单："]
            for f in files:
                label = str(f.get("name") or f.get("path")
                            or f.get("uri") or "未命名文件")
                listing.append(f"- {label}")
            segments.append("\n".join(listing))
        human = "\n\n".join(segments).strip()
        if not human:
            human = f"产物 {name}（{artifact_id}）共 {len(files)} 个文件"
        payload: dict = dict(item_data)
        payload.update({
            "taskId": task_id, "state": state, "artifactId": artifact_id,
            "name": name, "summary": summary or human[:500], "files": files,
        })
        if context_id:
            payload["contextId"] = context_id
        parts = [text_part(human, dialect=dialect),
                 data_part(payload, dialect=dialect)]
        out.append({"artifactId": artifact_id, "name": name, "parts": parts})
    return out


def build_task(view: dict, *, v1: bool,
               include_artifacts: bool = True) -> dict:
    """内部任务视图（gateway/endpoint 回调给 dict）→ A2A Task dict。"""
    task_id = str(view.get("id") or "").strip()
    canonical = canonical_state(view.get("state")) or "failed"
    task: dict = {
        "id": task_id,
        "contextId": str(view.get("context_id") or task_id),
        "status": {"state": state_name(canonical, v1=v1)},
    }
    message_text = str(view.get("message") or "").strip()
    if message_text:
        task["status"]["message"] = _message_payload(
            f"status-{task_id}-{canonical}",
            "ROLE_AGENT" if v1 else "agent", message_text, v1=v1)
    if not v1:
        task["kind"] = "task"
    if include_artifacts:
        artifacts = _task_artifacts(
            view.get("artifacts"), v1=v1, task_id=task_id,
            context_id=task["contextId"], state=canonical)
        if artifacts:
            task["artifacts"] = artifacts
    return task


def _task_id_param(params: dict) -> str:
    task_id = str(params.get("id") or "").strip()
    if not task_id:
        raise RPCError(ERR_INVALID_PARAMS, "params.id 必填")
    return task_id


def _require_view(load_task, task_id: str) -> dict:
    view = load_task(task_id)
    if not isinstance(view, dict):
        raise RPCError(ERR_TASK_NOT_FOUND, f"任务不存在：{task_id}")
    return view


def _handle_send(params: dict, *, submit, load_task, v1: bool) -> dict:
    configuration = params.get("configuration")
    if isinstance(configuration, dict) and \
            configuration.get("pushNotificationConfig") is not None:
        raise RPCError(
            ERR_UNSUPPORTED_OPERATION,
            "pushNotificationConfig 不支持：本服务不发送 push 回调，"
            "请用 GetTask 轮询")
    parsed = parse_message_parts(params)
    text, message_id, context_id = (
        parsed["text"], parsed["message_id"], parsed["context_id"])
    if not text:
        raise RPCError(ERR_INVALID_PARAMS, "message.parts 缺文本内容")
    if len(text) < MIN_GOAL:
        raise RPCError(
            ERR_INVALID_PARAMS, f"文本太短（至少 {MIN_GOAL} 个字符）")
    if len(text) > MAX_GOAL:
        raise RPCError(
            ERR_INVALID_PARAMS, f"文本太长（上限 {MAX_GOAL} 字符）")
    goal = compose_goal(text, parsed["data_parts"], parsed["file_parts"])
    result = submit(goal, message_id, context_id)
    if not isinstance(result, dict) or not result.get("ok"):
        detail = (result or {}).get("error") if isinstance(result, dict) else ""
        raise RPCError(ERR_INTERNAL, f"提交被拒：{detail or '未知原因'}")
    task_id = str(result.get("topic") or "").strip()
    view = load_task(task_id) if task_id else None
    if not isinstance(view, dict):
        raise RPCError(ERR_INTERNAL, "任务已受理但读不到任务视图")
    task = build_task(view, v1=v1)
    return {"task": task} if v1 else task


def _handle_get(params: dict, *, load_task, v1: bool) -> dict:
    task_id = _task_id_param(params)
    view = _require_view(load_task, task_id)
    return build_task(view, v1=v1)


def _handle_cancel(params: dict, *, cancel, load_task, v1: bool) -> dict:
    task_id = _task_id_param(params)
    view = _require_view(load_task, task_id)
    canonical = canonical_state(view.get("state")) or "failed"
    if canonical == "canceled":
        return build_task(view, v1=v1)
    if canonical in _TERMINAL_STATES:
        raise RPCError(
            ERR_TASK_NOT_CANCELABLE, f"任务已是 {canonical}，不可取消")
    result = cancel(task_id)
    if not isinstance(result, dict) or not result.get("ok"):
        detail = (result or {}).get("error") if isinstance(result, dict) else ""
        if isinstance(result, dict) and result.get("not_cancelable"):
            raise RPCError(
                ERR_TASK_NOT_CANCELABLE, f"任务不可取消：{detail or '状态已变'}")
        raise RPCError(ERR_INTERNAL, f"取消失败：{detail or '未知原因'}")
    updated = load_task(task_id)
    if not isinstance(updated, dict):
        raise RPCError(ERR_INTERNAL, "取消后读不到任务视图")
    return build_task(updated, v1=v1)


def _parse_list_params(params: dict) -> tuple[str, str, int, int, bool]:
    context_id = params.get("contextId")
    if context_id is not None and not isinstance(context_id, str):
        raise RPCError(ERR_INVALID_PARAMS, "contextId 必须是字符串")
    raw_status = params.get("status")
    state_filter = ""
    if raw_status not in (None, ""):
        state_filter = canonical_state(raw_status)
        if state_filter not in _KNOWN_STATES:
            raise RPCError(ERR_INVALID_PARAMS, f"未知 status：{raw_status}")
    page_size = params.get("pageSize", 50)
    if isinstance(page_size, bool) or not isinstance(page_size, int) \
            or not (1 <= page_size <= 100):
        raise RPCError(ERR_INVALID_PARAMS, "pageSize 必须是 1..100 的整数")
    token = params.get("pageToken")
    offset = 0
    if token not in (None, ""):
        if not isinstance(token, str) or not token.isdigit():
            raise RPCError(ERR_INVALID_PARAMS, "pageToken 非法")
        offset = int(token)
    include = params.get("includeArtifacts", False)
    if not isinstance(include, bool):
        raise RPCError(ERR_INVALID_PARAMS, "includeArtifacts 必须是布尔值")
    return str(context_id or "").strip(), state_filter, page_size, offset, include


def _handle_list(params: dict, *, list_tasks, v1: bool) -> dict:
    if not v1 or list_tasks is None:
        raise RPCError(ERR_METHOD_NOT_FOUND, "Method not found: ListTasks")
    context_id, state_filter, page_size, offset, include = \
        _parse_list_params(params)
    result = list_tasks(context_id=context_id, state=state_filter,
                        limit=page_size, offset=offset)
    if not isinstance(result, dict):
        raise RPCError(ERR_INTERNAL, "ListTasks 回调返回非法结果")
    raw_tasks = result.get("tasks")
    views = raw_tasks if isinstance(raw_tasks, list) else []
    tasks = [build_task(item, v1=True, include_artifacts=include)
             for item in views if isinstance(item, dict)]
    raw_total = result.get("total")
    total = raw_total if isinstance(raw_total, int) \
        and not isinstance(raw_total, bool) else len(tasks)
    next_offset = offset + len(tasks)
    return {
        "tasks": tasks,
        "nextPageToken": str(next_offset) if next_offset < total else "",
        "pageSize": page_size,
        "totalSize": total,
    }


def _envelope(payload: Any) -> tuple[Any, str, dict]:
    if not isinstance(payload, dict):
        raise RPCError(ERR_INVALID_REQUEST, "JSON-RPC 请求必须是对象")
    if payload.get("jsonrpc") != JSONRPC_VERSION:
        raise RPCError(ERR_INVALID_REQUEST, 'jsonrpc 必须为 "2.0"')
    if "id" not in payload:
        raise RPCError(ERR_INVALID_REQUEST, "缺少请求 id")
    request_id = payload.get("id")
    if not (request_id is None
            or (isinstance(request_id, (str, int))
                and not isinstance(request_id, bool))):
        raise RPCError(ERR_INVALID_REQUEST, "id 必须是字符串或整数")
    method = payload.get("method")
    if not isinstance(method, str) or not method.strip():
        raise RPCError(ERR_INVALID_REQUEST, "method 必须是非空字符串")
    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise RPCError(ERR_INVALID_REQUEST, "params 必须是对象")
    return request_id, method.strip(), params


def _dialect_for(method: str) -> str:
    if method in V1_METHODS:
        return "v1"
    if method in _LEGACY_TO_V1:
        return "v0.2"
    return ""


def handle_jsonrpc(payload: Any, *, submit, load_task, cancel,
                   list_tasks=None) -> dict:
    """一个 JSON-RPC 请求 → 一个 JSON-RPC 响应（永不抛异常）。"""
    request_id = payload.get("id") if isinstance(payload, dict) else None
    try:
        request_id, method, params = _envelope(payload)
        dialect = _dialect_for(method)
        if not dialect:
            raise RPCError(
                ERR_METHOD_NOT_FOUND,
                f"Method not found: {method}（仅支持 SendMessage/GetTask/"
                "CancelTask/ListTasks 及旧 message/send/tasks/get/tasks/cancel；"
                "流式与 push 配置未实现）")
        v1 = dialect == "v1"
        canonical = method if method in V1_METHODS else _LEGACY_TO_V1[method]
        if canonical == "SendMessage":
            result = _handle_send(
                params, submit=submit, load_task=load_task, v1=v1)
        elif canonical == "GetTask":
            result = _handle_get(params, load_task=load_task, v1=v1)
        elif canonical == "CancelTask":
            result = _handle_cancel(
                params, cancel=cancel, load_task=load_task, v1=v1)
        else:
            result = _handle_list(params, list_tasks=list_tasks, v1=v1)
        return rpc_result(request_id, result)
    except RPCError as exc:
        return rpc_error(request_id, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（协议层兜底：回调异常转 JSON-RPC Internal error，不向网关线程抛裸栈）
        return rpc_error(
            request_id, ERR_INTERNAL, f"Internal error: {type(exc).__name__}: {exc}")


__all__ = [
    "A2A_PROTOCOL_VERSION", "ERR_INTERNAL", "ERR_INVALID_PARAMS",
    "ERR_INVALID_REQUEST", "ERR_METHOD_NOT_FOUND", "ERR_PARSE",
    "ERR_TASK_NOT_CANCELABLE", "ERR_TASK_NOT_FOUND",
    "ERR_UNSUPPORTED_OPERATION", "RPCError", "V1_METHODS",
    "build_task", "canonical_state", "compose_goal",
    "extract_message_data", "handle_jsonrpc", "is_v1_method",
    "parse_message", "parse_message_parts", "parts_text", "rpc_error",
    "rpc_result", "state_for_topic", "state_name",
]
