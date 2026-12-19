"""外部模型供应聚合网关适配（magpie / LiteLLM / 任意 OpenAI 兼容端点）。

原则：本系统不做模型聚合，只认协议。聚合交给成熟项目：
- magpie（yetone/magpie）：本地网关 127.0.0.1:3425，同时说
  OpenAI/Anthropic/Gemini 协议，池化订阅计划，任意 agent 共用。
- LiteLLM：100+ provider 统一 OpenAI 格式，proxy 默认 :4000。
- 任意 OpenAI 兼容端点（OpenRouter/Ollama/自建）同理。

厂商/模型更新由网关吸收；本系统只做健康探测与模型列表读取，
不存厂商密钥（密钥归网关），不硬编码模型名。
"""
from __future__ import annotations

import json
import urllib.request

PRESETS: dict[str, dict] = {
    "magpie": {"base_url": "http://127.0.0.1:3425/v1",
               "protocols": ["openai", "anthropic", "gemini"],
               "note": "yetone/magpie 本地聚合网关，池化订阅计划"},
    "litellm": {"base_url": "http://127.0.0.1:4000/v1",
                "protocols": ["openai", "anthropic"],
                "note": "LiteLLM proxy，100+ provider"},
    "ollama": {"base_url": "http://127.0.0.1:11434/v1",
               "protocols": ["openai"], "note": "本地模型"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1",
                   "protocols": ["openai"], "note": "云端聚合"},
}


def resolve(name: str = "", base_url: str = "") -> dict:
    """名字或显式 base_url → 网关描述。未知名字且无 base_url 时报错。"""
    if base_url:
        return {"name": name or "custom", "base_url": base_url.rstrip("/"),
                "protocols": ["openai"], "note": "custom endpoint"}
    preset = PRESETS.get(str(name or "").lower())
    if not preset:
        raise ValueError(f"未知模型网关预设：{name!r}（可选 {sorted(PRESETS)} 或给 base_url）")
    return {"name": str(name).lower(), **preset}


def _get_json(url: str, timeout: float, opener=None):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def probe(gateway: dict, *, timeout: float = 3.0, opener=None) -> dict:
    """健康探测 + 模型列表（OpenAI /models 形状）。失败不抛，返回 ok=False。"""
    base = str(gateway.get("base_url") or "").rstrip("/")
    try:
        data = _get_json(base + "/models", timeout, opener)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测失败是结果不是异常）
        return {"ok": False, "gateway": gateway.get("name", ""),
                "base_url": base, "error": f"{type(exc).__name__}: {exc}",
                "models": []}
    models = []
    for row in (data.get("data") or []) if isinstance(data, dict) else []:
        if isinstance(row, dict) and row.get("id"):
            models.append(str(row["id"]))
    return {"ok": True, "gateway": gateway.get("name", ""),
            "base_url": base, "error": "", "models": models[:200]}
