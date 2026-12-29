"""外部模型供应聚合网关适配（magpie / LiteLLM / 任意 OpenAI 兼容端点）。

原则：本系统不做模型聚合，只认协议。聚合交给成熟项目：
- magpie（yetone/magpie）：本地网关 127.0.0.1:3425，同时说
  OpenAI/Anthropic/Gemini 协议，池化订阅计划，任意 agent 共用。
- LiteLLM：100+ provider 统一 OpenAI 格式，proxy 默认 :4000。
- 任意 OpenAI 兼容端点（OpenRouter/Ollama/自建）同理。

厂商/模型更新由网关吸收；本系统只做健康探测与模型列表读取，
不存厂商密钥（密钥归网关），不硬编码模型名。

单一事实源：预设表同时是生成器——``provider_entry`` 生成可写入
``config/providers.json`` 的条目，``driver_entry`` 生成可写入
``config/agents.json`` 的 api 驱动条目，``key_env`` 在三处
（预设 / providers 注册表 / secrets.env 模板）只用一个名字。
此前 magpie 在 agents.example 里叫 ``MAGPIE_API_KEY``、在
providers/secrets 里叫 ``MAGPIE_KEY``，probe 又不带鉴权把活网关
报成未响应——口径不一致的代价由新用户买单，这里收口。
"""
from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

#: 预设：base_url + 协议 + 统一密钥环境变量名（key_env 为空 = 无需密钥）。
#: priority 与 providers.json 注册表同口径（越小越优先）。
PRESETS: dict[str, dict] = {
    "magpie": {"base_url": "http://127.0.0.1:3425/v1",
               "protocols": ["openai", "anthropic", "gemini"],
               "key_env": "MAGPIE_KEY", "priority": 20,
               "note": "yetone/magpie 本地聚合网关，池化订阅计划"},
    "litellm": {"base_url": "http://127.0.0.1:4000/v1",
                "protocols": ["openai", "anthropic"],
                "key_env": "LITELLM_API_KEY", "priority": 30,
                "note": "LiteLLM proxy，100+ provider"},
    "ollama": {"base_url": "http://127.0.0.1:11434/v1",
               "protocols": ["openai"], "key_env": "", "priority": 40,
               "note": "本地模型"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1",
                   "protocols": ["openai"],
                   "key_env": "OPENROUTER_API_KEY", "priority": 90,
                   "note": "云端聚合"},
}

#: 历史别名 → 统一名。只用于校验提示，不静默改写用户配置。
KEY_ENV_ALIASES = {"MAGPIE_API_KEY": "MAGPIE_KEY"}


def resolve(name: str = "", base_url: str = "", *,
            key_env: str = "") -> dict:
    """名字或显式 base_url → 网关描述。未知名字且无 base_url 时报错。"""
    if base_url:
        return {"name": name or "custom", "base_url": base_url.rstrip("/"),
                "protocols": ["openai"], "key_env": str(key_env or ""),
                "note": "custom endpoint"}
    preset = PRESETS.get(str(name or "").lower())
    if not preset:
        raise ValueError(f"未知模型网关预设：{name!r}（可选 {sorted(PRESETS)} 或给 base_url）")
    out = {"name": str(name).lower(), **preset}
    out["protocols"] = list(preset.get("protocols") or [])
    if key_env:
        out["key_env"] = str(key_env)
    return out


def provider_entry(name: str, *, models=None) -> dict:
    """预设 → 可写入 providers.json ``providers.<name>`` 的条目模板。

    ``direct=True``：模型名只存在于该网关（如 magpie 角色路由伪模型），
    不能被 egress 重定向到别家；``dynamic=True``：模型清单由网关
    /models 动态发现，模板不写死模型名。``endpoint`` 是 base_url 的
    别名，供只认 endpoint 口径的消费者（agents.json 驱动）对齐。
    """
    gw = resolve(name)
    entry = {
        "kind": "openai",
        "base_url": gw["base_url"],
        "endpoint": gw["base_url"],
        "key_env": gw.get("key_env") or "",
        "hermes_provider": "",
        "direct": True,
        "dynamic": True,
        "priority": int(gw.get("priority") or 50),
        "models": [{"id": str(m)} if not isinstance(m, dict) else dict(m)
                   for m in (models or [])],
        "notes": f"{gw.get('note') or ''}（由 external_gateway 预设生成；"
                 f"模型清单动态发现，不写死）",
    }
    if not entry["key_env"]:
        entry["keyless"] = True
    return entry


def driver_defaults(name: str) -> dict:
    """预设 → api 驱动的缺省 endpoint/api_key_env（provider 引用展开）。

    agents.json 条目只写 ``"provider": "<name>"``，endpoint 与密钥名
    在运行时从这里补——预设改端口/改密钥名只改一处，用户配置里
    不再硬编码 endpoint。未知名字 resolve 直接报错（fail-closed）。
    """
    gw = resolve(name)
    return {"endpoint": chat_endpoint(gw["base_url"]),
            "api_key_env": gw.get("key_env") or ""}


def chat_endpoint(base_url: str) -> str:
    """把 OpenAI 兼容 base_url 归一到 chat 端点（唯一拼装点）。"""
    base = str(base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def driver_entry(name: str) -> dict:
    """预设 → 可写入 agents.json ``drivers.<name>`` 的 api 驱动条目。

    provider 引用形态：不写 endpoint/api_key_env（运行时由
    ``driver_defaults`` 从预设补，单一事实源）。model 留空并标注
    待选：选哪个模型是用户的决定，bootstrap 只把路铺到门口。
    """
    gw = resolve(name)
    return {
        "type": "api",
        "mode": "openai",
        "provider": gw["name"],
        "model": "",
        "tools": "none",
        "max_steps": 8,
        "timeout_s": 600,
        "_note": "model 待选：从该网关 /models 清单里选一个填入 model；"
                 "密钥填 config/private/secrets.env 的 "
                 f"{gw.get('key_env') or '（无需密钥）'}",
    }


def _secrets_paths(root) -> list[Path]:
    if root:
        base = Path(root)
    else:
        try:
            from agent_stack.runtime.paths import stack_root
            base = stack_root()
        except Exception:  # noqa: swallow（路径推导失败时只查环境变量）
            return []
    return [base / "config" / "private" / "secrets.env",
            base / "config" / "stack.env"]


def read_key(key_env: str, *, root=None, environ=None) -> str:
    """按统一口径读网关密钥：进程环境 → config/private/secrets.env
    （→ 旧 config/stack.env）。空值视为未设置。**永不回显给报告层**，
    调用方只许报有无。root 可注入（bootstrap --root / 测试）。"""
    name = str(key_env or "").strip()
    if not name:
        return ""
    env = os.environ if environ is None else environ
    value = str(env.get(name) or "").strip()
    if value:
        return value
    for path in _secrets_paths(root):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:  # noqa: swallow（密钥文件缺失=未配置，不是错误）
            continue
        for line in lines:
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() != name:
                continue
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            if v:
                return v
    return ""


def _get_json(url: str, timeout: float, opener=None, headers=None):
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", **(headers or {})})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _model_detail(row: dict) -> dict:
    """一条 /models 记录 → 元数据摘要。存在才记值，缺失标 unknown，
    不编造上下文长度/工具能力（厂商字段名不一，逐个认）。"""
    ctx = None
    for field in ("context_length", "max_model_len", "context_window",
                  "max_context_length", "ctx"):
        raw = row.get(field)
        if isinstance(raw, (int, float)) and raw > 0:
            ctx = int(raw)
            break
    tools = None
    for field in ("supports_tools", "tool_calling", "tools"):
        if isinstance(row.get(field), bool):
            tools = row[field]
            break
    if tools is None:
        caps = row.get("capabilities")
        if isinstance(caps, list) and caps:
            tools = any(str(c).lower() in ("tools", "tool_calling",
                                           "function_calling")
                        for c in caps)
    if tools is None:
        params = row.get("supported_parameters")
        if isinstance(params, list) and params:
            tools = "tools" in [str(p).lower() for p in params]
    detail = {"id": str(row["id"]),
              "context_length": ctx if ctx is not None else "unknown",
              "tools": tools if tools is not None else "unknown"}
    if row.get("owned_by"):
        detail["owned_by"] = str(row["owned_by"])
    return detail


def _resolve_auth(gateway: dict, root=None, environ=None):
    """解析 base/key_env/密钥/请求头/鉴权状态；密钥值不回显。"""
    base = str(gateway.get("base_url") or "").rstrip("/")
    key_env = str(gateway.get("key_env") or "")
    if not key_env and gateway.get("name") in PRESETS:
        key_env = str(PRESETS[gateway["name"]].get("key_env") or "")
    key = read_key(key_env, root=root, environ=environ) if key_env else ""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    auth = "bearer" if key else ("missing-key" if key_env else "none")
    return base, key_env, key, headers, auth


def _missing_key_hint(exc: Exception, auth: str, key_env: str) -> str:
    """鉴权失败且密钥未配置时给一条可操作提示，否则空串。"""
    if auth == "missing-key" and any(
            code in str(exc) for code in ("401", "403")):
        return (f"网关要鉴权但 {key_env} 未配置：填入 "
                f"config/private/secrets.env 或进程环境后重试")
    return ""


def _extract_model_details(data) -> list[dict]:
    """从 /models 响应取 id 行并截断到 200 条；非 dict 响应返回空。"""
    rows = (data.get("data") or []) if isinstance(data, dict) else []
    details = []
    for row in rows:
        if isinstance(row, dict) and row.get("id"):
            details.append(_model_detail(row))
    return details[:200]


def probe(gateway: dict, timeout: float = 3.0, opener=None, *,
          root=None, environ=None) -> dict:
    """健康探测 + 模型列表（OpenAI /models 形状）。失败不抛，返回 ok=False。

    带鉴权：key_env 有值时从环境/secrets.env 读密钥发 Bearer 头
    （此前无鉴权探测把要密钥的活网关报成未响应）。结果只报
    key_env 名与 key_present 有无，永不回显密钥值。``models`` 保持
    id 字符串列表（旧口径），元数据摘要在 ``model_details``。
    """
    base, key_env, key, headers, auth = _resolve_auth(
        gateway, root=root, environ=environ)
    base_result = {"gateway": gateway.get("name", ""), "base_url": base,
                   "key_env": key_env, "key_present": bool(key),
                   "auth": auth}
    try:
        data = _get_json(base + "/models", timeout, opener, headers)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测失败是结果不是异常）
        hint = _missing_key_hint(exc, auth, key_env)
        return {"ok": False, **base_result,
                "error": f"{type(exc).__name__}: {exc}", "hint": hint,
                "models": [], "model_details": []}
    details = _extract_model_details(data)
    return {"ok": True, **base_result, "error": "", "hint": "",
            "models": [d["id"] for d in details],
            "model_details": details}
