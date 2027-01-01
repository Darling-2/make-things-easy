"""a2a_wire —— A2A 线形状、标准三元 Part 与协议方言辅助（client/server 共用纯函数）。"""
from __future__ import annotations

import base64
import os
from typing import Any

from agent_stack.gateways.external.agent_card import A2A_PROTOCOL_VERSION

A2A_PROTOCOL_ENV = "AGENT_STACK_A2A_PROTOCOL"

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
_V02_DIALECTS = frozenset({"v0.2", "0.2", "legacy", "slash"})


def _wire_dialect(dialect: str) -> str:
    """归一 Part 方言标签：legacy 词表映射 v0.2，其余按 v1。"""
    value = str(dialect or "").strip().lower()
    return "v0.2" if value in _V02_DIALECTS else "v1"


def text_part(text: str, *, dialect: str = "v1") -> dict:
    """构造 TextPart：v1 ``{"text"}`` / v0.2 ``{"kind":"text","text"}``。"""
    body = str(text or "")
    if _wire_dialect(dialect) == "v0.2":
        return {"kind": "text", "text": body}
    return {"text": body}


def data_part(data: dict, *, dialect: str = "v1") -> dict:
    """构造 DataPart：原生 dict 直接承载，不做字符串二次转义。"""
    if not isinstance(data, dict):
        raise TypeError("DataPart 的 data 必须是 JSON 对象（dict）")
    if _wire_dialect(dialect) == "v0.2":
        return {"kind": "data", "data": data}
    return {"data": data}


def file_part(name: str = "", mime_type: str = "", uri: str = "",
              data: bytes | None = None, *, dialect: str = "v1") -> dict:
    """构造 FilePart：文件元数据与 uri 或 base64 bytes 引用。"""
    descriptor: dict = {}
    if name:
        descriptor["name"] = str(name)
    if mime_type:
        descriptor["mimeType"] = str(mime_type)
    if uri:
        descriptor["uri"] = str(uri)
    if data is not None:
        descriptor["bytes"] = base64.b64encode(bytes(data)).decode("ascii")
    if _wire_dialect(dialect) == "v0.2":
        return {"kind": "file", "file": descriptor}
    return {"file": descriptor}


def _part_kind(part: dict) -> str:
    """判定单个 part 是 text / data / file（兼容 v1 与 v0.2 形状）。"""
    kind = str(part.get("kind") or "").strip().lower()
    ptype = str(part.get("type") or "").strip().lower()
    if kind == "file" or ptype == "file":
        return "file"
    if kind in ("", "text") and ptype in ("", "text") \
            and isinstance(part.get("file"), (dict, str)):
        return "file"
    if kind == "data" or ptype == "data":
        return "data"
    if kind in ("", "text") and ptype in ("", "text") \
            and isinstance(part.get("text"), str) \
            and part.get("text").strip():
        return "text"
    if kind in ("", "data") and ptype in ("", "data") \
            and isinstance(part.get("data"), dict):
        return "data"
    return ""


def _file_descriptor(part: dict) -> dict:
    """提取 FilePart 描述：内层 file 对象或 v0.2 顶层 file 字段容错。"""
    inner = part.get("file")
    if isinstance(inner, dict):
        return {str(k): v for k, v in inner.items() if v is not None}
    if isinstance(inner, str) and inner:
        return {"uri": inner}
    out: dict = {}
    for src, dst in (("name", "name"), ("mimeType", "mimeType"),
                     ("mime_type", "mimeType"), ("uri", "uri"),
                     ("bytes", "bytes"), ("description", "description")):
        if part.get(src) is not None:
            out[dst] = part[src]
    return out


def extract_parts(parts: Any) -> dict:
    """拆分 parts 为 texts（str 列表）/ data（dict 列表）/ files（描述 dict 列表）。"""
    texts: list[str] = []
    data: list[dict] = []
    files: list[dict] = []
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, dict):
                continue
            kind = _part_kind(part)
            if kind == "text":
                texts.append(str(part.get("text") or ""))
            elif kind == "data":
                value = part.get("data")
                if isinstance(value, dict):
                    data.append(value)
            elif kind == "file":
                files.append(_file_descriptor(part))
    return {"texts": texts, "data": data, "files": files}


def extract_texts(parts: Any) -> list[str]:
    """只取非空文本部分（不混入 DataPart/FilePart）。"""
    return [t for t in extract_parts(parts)["texts"] if t.strip()]


def parts_text(parts: Any) -> str:
    """文本部分按行拼接，DataPart/FilePart 不混入。"""
    return "\n".join(extract_texts(parts))


def canonical_state(state: str) -> str:
    """A2A 状态归一：v1 ``TASK_STATE_*`` 与 v0.2 小写映射到同一词表。"""
    text = str(state or "").strip().lower()
    if text.startswith("task_state_"):
        text = text[len("task_state_"):].replace("_", "-")
    return {"cancelled": "canceled"}.get(text, text)


def unwrap_result(result: dict) -> dict:
    """v1 SendMessageResponse 包装解到内层 Task/Message；旧形状原样返回。"""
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
    """v1 StreamResponse（task/statusUpdate/artifactUpdate）→ 旧 kind 形状。"""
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
    "_rpc_method", "text_part", "data_part", "file_part",
    "extract_parts", "extract_texts", "parts_text",
]
