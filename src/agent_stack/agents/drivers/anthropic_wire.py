"""anthropic_wire —— OpenAI 消息/工具形状与 Anthropic 请求之间的纯转换。

供 `api_agent` 的 anthropic 模式复用；不依赖 ApiAgent，不产生 IO。
"""
from __future__ import annotations

import json


def _content_text(content) -> str | None:
    """message.content → 文本。字符串原样；分段列表拼 text 段。

    部分网关/多模态模型把 content 回成
    ``[{"type": "text", "text": ...}, ...]``，只认字符串会把
    正常回复误判成空回复。拼不出任何文本返回 None（与缺失同
    口径，调用方走空回复重试）。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (
                    "text", "output_text"):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts) if parts else None
    return None


def _anthropic_append_message(message, out_msgs: list[dict],
                              system_parts: list[str]) -> None:
    """把一条 OpenAI 形状消息并入 Anthropic messages / system 列表。"""
    if not isinstance(message, dict):
        return
    role = str(message.get("role") or "")
    if role == "system":
        text = _content_text(message.get("content")) or ""
        if text:
            system_parts.append(text)
        return
    if role == "tool":
        block = _anthropic_tool_result_block(message)
        prev = out_msgs[-1] if out_msgs else None
        if (isinstance(prev, dict) and prev.get("role") == "user"
                and isinstance(prev.get("content"), list)
                and all(isinstance(b, dict)
                        and b.get("type") == "tool_result"
                        for b in prev["content"])):
            prev["content"].append(block)
        else:
            out_msgs.append({"role": "user", "content": [block]})
        return
    if role == "assistant":
        out_msgs.append({"role": "assistant",
                         "content": _anthropic_assistant_blocks(message)})
        return
    _anthropic_append_user_text(out_msgs,
                                _content_text(message.get("content")) or "")


def _anthropic_tool_result_block(message: dict) -> dict:
    return {"type": "tool_result",
            "tool_use_id": str(message.get("tool_call_id") or ""),
            "content": _content_text(message.get("content")) or ""}


def _anthropic_tool_use_block(call, idx: int) -> dict | None:
    if not isinstance(call, dict):
        return None
    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = str(fn.get("name") or call.get("name") or "")
    if not name:
        return None
    raw_args = fn.get("arguments")
    try:
        args = (json.loads(raw_args)
                if isinstance(raw_args, str) and raw_args.strip()
                else raw_args)
    except ValueError:  # noqa: swallow（坏参数当空对象发，模型可自纠）
        args = {}
    if not isinstance(args, dict):
        args = {}
    return {"type": "tool_use", "id": str(call.get("id") or f"call_{idx}"),
            "name": name, "input": args}


def _anthropic_assistant_blocks(message: dict) -> list[dict]:
    blocks: list[dict] = []
    text = _content_text(message.get("content")) or ""
    if text:
        blocks.append({"type": "text", "text": text})
    for idx, call in enumerate(message.get("tool_calls") or []):
        block = _anthropic_tool_use_block(call, idx)
        if block is not None:
            blocks.append(block)
    return blocks or [{"type": "text", "text": ""}]


def _anthropic_append_user_text(out_msgs: list[dict], text: str) -> None:
    prev = out_msgs[-1] if out_msgs else None
    if isinstance(prev, dict) and prev.get("role") == "user":
        if isinstance(prev.get("content"), str):
            prev["content"] = (prev["content"] + "\n\n" + text).strip()
        elif isinstance(prev.get("content"), list):
            prev["content"].append({"type": "text", "text": text})
    else:
        out_msgs.append({"role": "user", "content": text})


def _anthropic_tool_schemas(tool_schemas: list[dict] | None) -> list[dict]:
    tools: list[dict] = []
    for schema in tool_schemas or []:
        fn = schema.get("function") if isinstance(schema, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        tools.append({
            "name": str(fn["name"]),
            "description": str(fn.get("description") or ""),
            "input_schema": fn.get("parameters") or {
                "type": "object", "properties": {}},
        })
    return tools
