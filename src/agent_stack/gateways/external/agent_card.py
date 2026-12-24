"""agent_card —— 把内部 agent 描述符投影成 A2A 形状的 Agent Card。

本项目此前没有 A2A 面（grep a2a/agentcard 零命中）：对外只有自有
HTTP gateway 与 external 工具面。A2A（Agent2Agent）生态的发现入口
是 `/.well-known/agent-card.json` 的 Agent Card——先把这张卡做出来，
外部系统至少能**发现并理解**本系统有哪些 agent、能干什么。

定位说清，避免误读：
  · 这是**对外投影**，不是内部路由语义。`agents/registry.py` 的
    描述符（agent_descriptor_v1）仍是事实源；卡上没有的字段不代表
    内部没有，卡上有也不改变 route() 的降级规则。
  · **未实现 A2A 任务协议本体**（message/send、tasks/get、流式
    事件等）。卡片声明的 url 指向哪里、对方真发任务过来谁接，
    是后续批次的事；在此之前不要把卡挂到公网假装已接入 A2A。
  · 分层原因本模块不 import agents.registry（gateways 在 agents
    之下）：吃描述符 dict、吐 card dict，调用方负责喂数据。

映射规则（读不到就省略，绝不编造）：
  · name ← descriptor.name（缺失当场 ValueError：无名卡没有意义）
  · description ← 参数或 descriptor.description；都没有就省略
    （A2A 规范要求该字段，调用方对外发布前应补齐，本层不替它编）
  · url ← 参数或 descriptor.url / descriptor.endpoint；没有就省略
  · version ← 参数或 descriptor.version；没有就省略
  · skills ← descriptor.capabilities 逐个映射为 {id, name, tags}
  · capabilities（A2A 协议能力 streaming 等）只在描述符显式给出
    布尔值时映射，不默认宣称支持
  · defaultInputModes/defaultOutputModes 只在描述符给出
    input_modes/output_modes 时映射
  · 本地 command 路径、available、kind、protocols、configured
    收进 `x-agent-stack` 扩展字段——command 是本机路径，
    不进标准字段、更不该原样对外发布，调用方发布前自行决定
    是否剥掉整个扩展字段（`strip_extensions=True` 可直接剥）。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.store.jsonio import atomic_text

#: A2A 发现入口的 well-known 路径（供 gateway 挂载时引用）。
WELL_KNOWN_PATH = "/.well-known/agent-card.json"

_PROTOCOL_CAPABILITIES = (
    ("streaming", "streaming"),
    ("push_notifications", "pushNotifications"),
    ("state_transition_history", "stateTransitionHistory"),
)


def _text(value) -> str:
    return str(value or "").strip()


def _str_list(value) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [s for s in (_text(v) for v in value) if s]


def descriptor_to_card(descriptor: dict, *, url: str = "",
                       version: str = "", description: str = "",
                       provider: dict | None = None,
                       strip_extensions: bool = False) -> dict:
    """一个 registry 描述符 → 一张 A2A 形状的 Agent Card dict。"""
    if not isinstance(descriptor, dict):
        raise ValueError("descriptor 必须是 dict")
    name = _text(descriptor.get("name"))
    if not name:
        raise ValueError("descriptor 缺 name：无名 agent 不生成 card")
    card: dict = {"name": name}
    desc = _text(description) or _text(descriptor.get("description"))
    if desc:
        card["description"] = desc
    card_url = (_text(url) or _text(descriptor.get("url"))
                or _text(descriptor.get("endpoint")))
    if card_url:
        card["url"] = card_url
    card_version = _text(version) or _text(descriptor.get("version"))
    if card_version:
        card["version"] = card_version
    if isinstance(provider, dict) and provider:
        card["provider"] = {k: v for k, v in provider.items()
                            if k in ("organization", "url") and _text(v)}
        if not card["provider"]:
            del card["provider"]
    proto_caps = {a2a_key: bool(descriptor[src_key])
                  for src_key, a2a_key in _PROTOCOL_CAPABILITIES
                  if isinstance(descriptor.get(src_key), bool)}
    if proto_caps:
        card["capabilities"] = proto_caps
    input_modes = _str_list(descriptor.get("input_modes"))
    if input_modes:
        card["defaultInputModes"] = input_modes
    output_modes = _str_list(descriptor.get("output_modes"))
    if output_modes:
        card["defaultOutputModes"] = output_modes
    skills = [{"id": cap, "name": cap, "tags": [cap]}
              for cap in _str_list(descriptor.get("capabilities"))]
    if skills:
        card["skills"] = skills
    if not strip_extensions:
        ext: dict = {}
        for key in ("schema", "kind", "protocols", "configured"):
            if descriptor.get(key) not in (None, "", []):
                ext[key] = descriptor[key]
        if isinstance(descriptor.get("available"), bool):
            ext["available"] = descriptor["available"]
        # command 是本机路径：只记"有本地命令"这一事实，不记路径本身。
        if _text(descriptor.get("command")):
            ext["local_command"] = True
        if ext:
            card["x-agent-stack"] = ext
    return card


def cards_for_registry(descriptors: list[dict], *,
                       only_available: bool = False,
                       **card_kwargs) -> list[dict]:
    """一批描述符 → 一批 card。only_available 时跳过不可用者。"""
    cards = []
    for descriptor in descriptors or []:
        if only_available and not (isinstance(descriptor, dict)
                                   and descriptor.get("available")):
            continue
        cards.append(descriptor_to_card(descriptor, **card_kwargs))
    return cards


def system_card(descriptors: list[dict], *, name: str = "agent-stack",
                description: str = "", url: str = "",
                version: str = "") -> tuple[dict | None, list[str]]:
    """整个系统的一张 card：能力 = 各可用描述符 capabilities 并集。

    返回 `(card, missing)`：description/url 是 A2A 必填面，缺了就
    返回 `(None, ["description", ...])` 让调用方明确报错——不编造
    一段介绍或一个地址冒充已接入。扩展字段一律剥掉（对外面）。
    """
    missing = [k for k, v in (("description", description), ("url", url))
               if not _text(v)]
    if missing:
        return None, missing
    caps: list[str] = []
    for d in descriptors or []:
        if isinstance(d, dict) and d.get("available"):
            for cap in _str_list(d.get("capabilities")):
                if cap not in caps:
                    caps.append(cap)
    card = descriptor_to_card(
        {"name": name, "capabilities": caps},
        url=url, version=version, description=description,
        strip_extensions=True)
    return card, []


def write_card(card: dict, path: Path | str) -> Path:
    """把 card 原子写成 JSON 文件（well-known 静态托管用）。"""
    target = Path(path)
    atomic_text(target, json.dumps(card, ensure_ascii=False, indent=2) + "\n")
    return target


__all__ = ["WELL_KNOWN_PATH", "cards_for_registry", "descriptor_to_card",
           "system_card", "write_card"]
