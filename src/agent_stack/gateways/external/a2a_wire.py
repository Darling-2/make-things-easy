"""a2a_wire —— A2A 线形状与协议方言辅助（a2a_client / 服务端共用口径）。

只放纯函数：方言选择（v1 PascalCase vs v0.2 斜杠）、请求头、状态归一与
v1 SendMessage/StreamResponse 包装解包。不碰网络与文件系统。
"""
from __future__ import annotations

import os
from typing import Any

from agent_stack.gateways.external.agent_card import A2A_PROTOCOL_VERSION

#: 强制协议方言的测试/部署开关：auto（默认，按 card 协商）/v1/v0.2。
A2A_PROTOCOL_ENV = "AGENT_STACK_A2A_PROTOCOL"

#: A2A v1.0 JSON-RPC 方法名；v0.2 斜杠方法仍作为兼容回退。
_V1_RPC_METHODS = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "ResubscribeTask",
    "tasks/pushNotificationConfig/set": "SetTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/get": "GetTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/list": "ListTaskPushNotificationConfigs",
    "tasks/pushNotificationConfig/delete": "DeleteTaskPushNotificationConfig",
}


def canonical_state(state: str) -> str:
    """A2A 状态归一：v1 ``TASK_STATE_*`` 与 v0.2 小写映射到同一词表。"""
    text = str(state or "").strip().lower()
    if text.startswith("task_state_"):
        text = text[len("task_state_"):].replace("_", "-")
    return {"cancelled": "canceled"}.get(text, text)


def unwrap_result(result: dict) -> dict:
    """v1 SendMessageResponse：``{"task": ...}`` / ``{"message": ...}``
    包装解到内层对象；旧版直接 Task/Message 形状原样返回。"""
    if not isinstance(result, dict):
        return result
    task = result.get("task")
    if isinstance(task, dict):
        return task
    message = result.get("message")
    if isinstance(message, dict) and "status" not in result \
            and "parts" not in result:
        return message
    return result


def unwrap_stream_result(result: dict) -> dict:
    """v1 StreamResponse（task/statusUpdate/artifactUpdate）→ 旧 kind 形状；
    无法识别的形状原样返回交给调用方严格校验。"""
    if not isinstance(result, dict):
        return result
    for key, kind in (("task", ""), ("statusUpdate", "status-update"),
                      ("artifactUpdate", "artifact-update")):
        inner = result.get(key)
        if isinstance(inner, dict):
            return {**inner, "kind": kind} if kind else inner
    return result


def _protocol_dialect(card: Any) -> str:
    """返回 v1 / v0.2；显式环境开关优先，否则按 card 版本/接口协商。"""
    forced = os.environ.get(A2A_PROTOCOL_ENV, "").strip().lower()
    if forced in {"v1", "1", "1.0", "1.0.1", "new", "pascal"}:
        return "v1"
    if forced in {"v0.2", "0.2", "legacy", "slash"}:
        return "v0.2"
    version = str(getattr(card, "protocol_version", "") or "")
    if version.startswith("1."):
        return "v1"
    for interface in getattr(card, "supported_interfaces", None) or []:
        if str(interface.get("protocolVersion", "")).startswith("1."):
            return "v1"
    return "v0.2"


def _rpc_method(card: Any, method: str) -> str:
    if _protocol_dialect(card) != "v1":
        return method
    return _V1_RPC_METHODS.get(method, method)


def _rpc_headers(card: Any) -> dict:
    if _protocol_dialect(card) != "v1":
        return {}
    version = getattr(card, "protocol_version", "") or A2A_PROTOCOL_VERSION
    return {"A2A-Version": version}


__all__ = [
    "A2A_PROTOCOL_ENV", "canonical_state", "unwrap_result",
    "unwrap_stream_result", "_protocol_dialect", "_rpc_headers",
    "_rpc_method",
]