"""agent_card —— 把内部 agent 描述符投影成 A2A 形状的 Agent Card。

本项目此前没有 A2A 面（grep a2a/agentcard 零命中）：对外只有自有
HTTP gateway 与 external 工具面。A2A（Agent2Agent）生态的发现入口
是 `/.well-known/agent-card.json` 的 Agent Card——先把这张卡做出来，
外部系统至少能**发现并理解**本系统有哪些 agent、能干什么。

定位说清，避免误读：
  · 这是**对外投影**，不是内部路由语义。`agents/registry.py` 的
    描述符（agent_descriptor_v1）仍是事实源；卡上没有的字段不代表
    内部没有，卡上有也不改变 route() 的降级规则。
  · A2A 任务协议同步入口已由 `gateways/external/a2a_server.py`（协议
    翻译）+ `apps/a2a_endpoint.py`（账本/控制面接线）+ gateway
    `POST /v1/a2a` 提供：SendMessage / GetTask / CancelTask / ListTasks
    与旧 `message/send`、`tasks/get`、`tasks/cancel`。流式与 push
    notification 配置 CRUD 未实现，capabilities 不声明 streaming /
    pushNotifications；接口地址由部署方经 `AGENT_STACK_CARD_A2A_URL`
    或 `AGENT_STACK_CARD_URL` 派生显式写入 `supportedInterfaces`。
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

securitySchemes 声明（第二十二批）：
  · 只有部署方显式声明才发射 `securitySchemes` + `security`
    （OpenAPI/A2A 形状）；未声明时两字段都不出现，card 形状
    与此前逐字节一致——不默认宣称任何鉴权方式。
  · 声明入口是环境变量（与 description/url 同面）：
    `AGENT_STACK_CARD_SECURITY=bearer` / `oauth2` / `bearer,oauth2`；
    oauth2 另需 `AGENT_STACK_CARD_OAUTH_TOKEN_URL`（必填，缺了
    声明无效）、可选 `AGENT_STACK_CARD_OAUTH_AUTHORIZATION_URL`
    （给了走 authorizationCode 流，否则 clientCredentials 流）、
    `AGENT_STACK_CARD_OAUTH_SCOPES`（逗号分隔）。
  · **一致性口径：声明与 gateway 实际鉴权对不上时拒绝发射**，
    不走"警告后照发"。card 是给外部系统的发现契约：声明了
    bearer/oauth2 而 gateway 根本不校验 token（无 token 时只
    认直连回环），等于告诉客户端"带凭证来、这里有人验"，
    实际没人验——误导且危险。拒绝时 gateway 回 503 并在
    响应与日志留痕，部署方要么给 gateway 配 token、要么撤
    声明、要么显式声明鉴权由前置层终止
    （`AGENT_STACK_CARD_SECURITY_EXTERNAL=1`，如反向代理/IdP
    网关已验 OAuth 再转发）。注意 gateway 本体校验的是静态
    bearer token，不验 OAuth JWT：声明 oauth2 意味着部署方
    断言前置层完成 OAuth 校验，gateway token 是第二层。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from agent_stack.store.jsonio import atomic_text

#: A2A 发现入口的 well-known 路径（供 gateway 挂载时引用）。
WELL_KNOWN_PATH = "/.well-known/agent-card.json"
#: 本投影当前对齐的 A2A Agent Card 版本。旧 v0.2 字段继续保留。
A2A_PROTOCOL_VERSION = "1.0.1"
A2A_JSONRPC_BINDING = "JSONRPC"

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


#: 可声明的鉴权方式。声明面只认这两类，其余当场报错不猜形状。
SECURITY_KINDS = ("bearer", "oauth2")


def build_security_schemes(declaration: dict | None) -> tuple[dict, list]:
    """鉴权声明 → (securitySchemes, security) 两字段的值。

    declaration 形状：`{"bearer": True, "oauth2": {"token_url": ...,
    "authorization_url": ..., "scopes": [...]}}`，两键都可缺。
    None/空 → ({}, [])，调用方据此不发射两字段。
    声明写错（未知方式、oauth2 缺 token_url、url 不是 http(s)）
    一律 ValueError：宁可不发 card，也不发一张形状猜出来的卡。
    """
    if not declaration:
        return {}, []
    if not isinstance(declaration, dict):
        raise ValueError("security 声明必须是 dict")
    unknown = sorted(set(declaration) - set(SECURITY_KINDS))
    if unknown:
        raise ValueError(
            f"未知鉴权声明 {unknown}：只认 {list(SECURITY_KINDS)}")
    schemes: dict = {}
    requirements: list = []
    if declaration.get("bearer"):
        schemes["bearer"] = {"type": "http", "scheme": "bearer"}
        requirements.append({"bearer": []})
    oauth = declaration.get("oauth2")
    if oauth:
        if not isinstance(oauth, dict):
            raise ValueError("oauth2 声明必须是 dict（token_url 等）")
        token_url = _text(oauth.get("token_url"))
        if not token_url:
            raise ValueError(
                "声明 oauth2 必须给 token_url"
                "（AGENT_STACK_CARD_OAUTH_TOKEN_URL）")
        auth_url = _text(oauth.get("authorization_url"))
        for label, value in (("token_url", token_url),
                             ("authorization_url", auth_url)):
            if value and not value.startswith(("https://", "http://")):
                raise ValueError(f"oauth2 {label} 必须是 http(s) URL")
        scopes = _str_list(oauth.get("scopes"))
        flow: dict = {"tokenUrl": token_url,
                      "scopes": {s: "" for s in scopes}}
        if auth_url:
            flow = {"authorizationUrl": auth_url, **flow}
            flows = {"authorizationCode": flow}
        else:
            flows = {"clientCredentials": flow}
        schemes["oauth2"] = {"type": "oauth2", "flows": flows}
        requirements.append({"oauth2": scopes})
    return schemes, requirements


def security_declaration_from_env(env=None) -> dict | None:
    """从环境变量读鉴权声明；未声明返回 None。

    `AGENT_STACK_CARD_SECURITY` 逗号分隔（如 `bearer,oauth2`），
    写了不认得的词当场 ValueError——拼写错误不能静默变成
    "没声明鉴权"，那会让部署方以为已声明、客户端却无从得知。
    """
    env = os.environ if env is None else env
    raw = _text(env.get("AGENT_STACK_CARD_SECURITY"))
    if not raw:
        return None
    kinds = [k.strip().lower() for k in raw.split(",") if k.strip()]
    unknown = sorted(set(kinds) - set(SECURITY_KINDS))
    if unknown:
        raise ValueError(
            f"AGENT_STACK_CARD_SECURITY 不认得 {unknown}："
            f"只认 {list(SECURITY_KINDS)}")
    declaration: dict = {}
    if "bearer" in kinds:
        declaration["bearer"] = True
    if "oauth2" in kinds:
        declaration["oauth2"] = {
            "token_url": _text(env.get("AGENT_STACK_CARD_OAUTH_TOKEN_URL")),
            "authorization_url": _text(
                env.get("AGENT_STACK_CARD_OAUTH_AUTHORIZATION_URL")),
            "scopes": [s.strip() for s in _text(
                env.get("AGENT_STACK_CARD_OAUTH_SCOPES")).split(",")
                if s.strip()],
        }
    return declaration or None


def external_auth_attested(env=None) -> bool:
    """部署方是否显式声明鉴权由前置层（反代/IdP 网关）终止。"""
    env = os.environ if env is None else env
    return _text(env.get("AGENT_STACK_CARD_SECURITY_EXTERNAL")).lower() \
        in ("1", "true", "yes")


def security_consistency_problems(declaration: dict | None, *,
                                  gateway_token_configured: bool,
                                  external_auth: bool = False) -> list[str]:
    """声明 vs gateway 实际鉴权的一致性问题清单（空 = 一致）。

    口径（见模块 docstring）：声明了 bearer/oauth2 就必须真有
    token 校验在跑——gateway 配了 token，或部署方显式声明
    前置层终止鉴权。两者都没有时返回问题，调用方拒绝发射
    card 并留痕，而不是警告后照发一张没人执行的声明。
    """
    if not declaration:
        return []
    if gateway_token_configured or external_auth:
        return []
    kinds = [k for k in SECURITY_KINDS if declaration.get(k)]
    return [
        f"card 声明了 {'/'.join(kinds)} 鉴权，但 gateway 未配置 token"
        "（无 token 时只接受直连回环，不校验任何凭证）："
        "给 gateway 配 --token / AGENT_STACK_GATEWAY_TOKEN，"
        "或撤下 AGENT_STACK_CARD_SECURITY 声明，"
        "或鉴权确由前置层终止时设 AGENT_STACK_CARD_SECURITY_EXTERNAL=1"]


def _first_text(*values) -> str:
    """依次取第一个非空文本（_text 归一后）。"""
    for value in values:
        text = _text(value)
        if text:
            return text
    return ""


def _provider_card(provider) -> dict | None:
    """只保留 organization/url 且文本非空的 provider 字段；无有效项返回 None。"""
    if isinstance(provider, dict) and provider:
        block = {k: v for k, v in provider.items()
                 if k in ("organization", "url") and _text(v)}
        return block or None
    return None


def _protocol_capabilities(descriptor: dict) -> dict:
    return {a2a_key: bool(descriptor[src_key])
            for src_key, a2a_key in _PROTOCOL_CAPABILITIES
            if isinstance(descriptor.get(src_key), bool)}


def _supported_interfaces(descriptor: dict) -> list[dict]:
    """归一化 A2A v1.0.1 ``supportedInterfaces``。

    只有描述符显式声明接口（或显式声明 JSON-RPC 任务端点）时才输出；
    仅有旧 ``url`` 不自动推断 JSONRPC binding——任务入口地址要由部署方
    显式给出（gateway 经 ``system_card(rpc_url=...)`` 传入已挂载的
    ``/v1/a2a``）。空数组仍是合法的 v1.0.1 字段，且不会把 discovery URL
    冒充成可调用任务端点。
    """
    explicit = descriptor.get("supported_interfaces")
    if explicit is None:
        explicit = descriptor.get("supportedInterfaces")
    if explicit is None and descriptor.get("a2a_jsonrpc_endpoint"):
        explicit = [{
            "url": descriptor.get("a2a_jsonrpc_endpoint"),
            "protocolBinding": A2A_JSONRPC_BINDING,
            "protocolVersion": A2A_PROTOCOL_VERSION,
        }]
    if not isinstance(explicit, list):
        return []
    interfaces = []
    for item in explicit:
        if not isinstance(item, dict):
            continue
        url = _first_text(item.get("url"), item.get("endpoint"))
        binding = _first_text(item.get("protocolBinding"),
                              item.get("protocol_binding"))
        version = _first_text(item.get("protocolVersion"),
                             item.get("protocol_version"))
        if not url:
            continue
        normalized = {"url": url}
        normalized["protocolBinding"] = binding or A2A_JSONRPC_BINDING
        normalized["protocolVersion"] = version or A2A_PROTOCOL_VERSION
        interfaces.append(normalized)
    return interfaces


_CARD_REQUIRED_FIELDS = (
    "supportedInterfaces", "capabilities",
    "defaultInputModes", "defaultOutputModes", "skills")


def _interface_problems(interfaces) -> list[str]:
    if not isinstance(interfaces, list):
        return ["supportedInterfaces 必须是数组"]
    problems: list[str] = []
    for i, item in enumerate(interfaces):
        if not isinstance(item, dict) or not _text(item.get("url")):
            problems.append(f"supportedInterfaces[{i}] 缺 url")
        elif not _text(item.get("protocolBinding")):
            problems.append(f"supportedInterfaces[{i}] 缺 protocolBinding")
        elif not _text(item.get("protocolVersion")):
            problems.append(f"supportedInterfaces[{i}] 缺 protocolVersion")
    return problems


def _mode_field_problems(card: dict) -> list[str]:
    problems: list[str] = []
    for field in ("defaultInputModes", "defaultOutputModes"):
        value = card.get(field)
        if field in card and (not isinstance(value, list)
                              or not all(isinstance(x, str) and x
                                         for x in value)):
            problems.append(f"{field} 必须是非空字符串数组")
    return problems


def _security_requirement_problems(card: dict) -> list[str]:
    requirements = card.get("securityRequirements")
    if requirements is None and card.get("security") is not None:
        requirements = card.get("security")
    if requirements is None:
        return []
    if not isinstance(requirements, list):
        return ["securityRequirements 必须是数组"]
    schemes = card.get("securitySchemes")
    scheme_names = set(schemes) if isinstance(schemes, dict) else set()
    problems: list[str] = []
    for i, requirement in enumerate(requirements):
        if not isinstance(requirement, dict):
            problems.append(f"securityRequirements[{i}] 必须是对象")
            continue
        for name in requirement:
            if scheme_names and name not in scheme_names:
                problems.append(
                    f"securityRequirements[{i}] 引用未声明的 "
                    f"securityScheme {name!r}")
    return problems


def card_field_consistency_problems(card: dict) -> list[str]:
    """检查 v1.0.1 必填字段、接口与安全要求引用是否自洽。

    只做结构一致性，不替部署方判断真实鉴权是否由前置层终止（那部分
    仍由 security_consistency_problems 负责）。
    """
    if not isinstance(card, dict):
        return ["agent card 不是对象"]
    problems = [f"缺少必填字段 {field}"
                for field in _CARD_REQUIRED_FIELDS if field not in card]
    if "supportedInterfaces" in card:
        problems.extend(_interface_problems(card.get("supportedInterfaces")))
    problems.extend(_mode_field_problems(card))
    skills = card.get("skills")
    if "skills" in card and not isinstance(skills, list):
        problems.append("skills 必须是数组")
    capabilities = card.get("capabilities")
    if "capabilities" in card and not isinstance(capabilities, dict):
        problems.append("capabilities 必须是对象")
    problems.extend(_security_requirement_problems(card))
    # 旧字段与新字段同时出现时，安全要求必须一致，避免客户端选到另一套。
    if isinstance(card.get("securityRequirements"), list) \
            and isinstance(card.get("security"), list) \
            and card["securityRequirements"] != card["security"]:
        problems.append("securityRequirements 与旧 security 字段不一致")
    return problems


def _skill_cards(descriptor: dict) -> list[dict]:
    return [{"id": cap, "name": cap, "tags": [cap]}
            for cap in _str_list(descriptor.get("capabilities"))]


def _descriptor_extensions(descriptor: dict) -> dict:
    ext: dict = {}
    for key in ("schema", "kind", "protocols", "configured"):
        if descriptor.get(key) not in (None, "", []):
            ext[key] = descriptor[key]
    if isinstance(descriptor.get("available"), bool):
        ext["available"] = descriptor["available"]
    # command 是本机路径：只记"有本地命令"这一事实，不记路径本身。
    if _text(descriptor.get("command")):
        ext["local_command"] = True
    return ext


def descriptor_to_card(descriptor: dict, *, url: str = "",
                       version: str = "", description: str = "",
                       provider: dict | None = None,
                       security: dict | None = None,
                       strip_extensions: bool = False) -> dict:
    """一个 registry 描述符 → 一张 A2A 形状的 Agent Card dict。"""
    if not isinstance(descriptor, dict):
        raise ValueError("descriptor 必须是 dict")
    name = _text(descriptor.get("name"))
    if not name:
        raise ValueError("descriptor 缺 name：无名 agent 不生成 card")
    card: dict = {"name": name}
    desc = _first_text(description, descriptor.get("description"))
    if desc:
        card["description"] = desc
    card_url = _first_text(url, descriptor.get("url"),
                           descriptor.get("endpoint"))
    if card_url:
        card["url"] = card_url
    card_version = _first_text(version, descriptor.get("version"))
    if card_version:
        card["version"] = card_version
    # v1.0.1 发现契约：协议版本、接口、能力、模态与技能数组都是必填面。
    # 未知模态不编造：文本是当前系统唯一统一保证的输入/输出形态；
    # 描述符显式给了模态时以描述符为准。
    card["protocolVersion"] = A2A_PROTOCOL_VERSION
    provider_block = _provider_card(provider)
    if provider_block is not None:
        card["provider"] = provider_block
    card["supportedInterfaces"] = _supported_interfaces(descriptor)
    card["capabilities"] = _protocol_capabilities(descriptor)
    input_modes = _str_list(descriptor.get("input_modes"))
    card["defaultInputModes"] = input_modes or ["text"]
    output_modes = _str_list(descriptor.get("output_modes"))
    card["defaultOutputModes"] = output_modes or ["text"]
    card["skills"] = _skill_cards(descriptor)
    # 鉴权声明只在部署方显式给出时发射；旧 security 与新
    # securityRequirements 同时保留，便于 v0.2/v1.0 客户端各取所需。
    schemes, requirements = build_security_schemes(security)
    # v1.0.1 必填面始终存在；无鉴权声明时为空数组。旧 security 仅在
    # 确有声明时发射，保持旧客户端“无 security 字段即无鉴权要求”的口径。
    card["securityRequirements"] = requirements
    if schemes:
        card["securitySchemes"] = schemes
        card["security"] = requirements
    if not strip_extensions:
        ext = _descriptor_extensions(descriptor)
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
                version: str = "",
                security: dict | None = None,
                rpc_url: str = "") -> tuple[dict | None, list[str]]:
    """整个系统的一张 card：能力 = 各可用描述符 capabilities 并集。

    返回 `(card, missing)`：description/url 是 A2A 必填面，缺了就
    返回 `(None, ["description", ...])` 让调用方明确报错——不编造
    一段介绍或一个地址冒充已接入。扩展字段一律剥掉（对外面）。
    `rpc_url` 非空时显式声明 JSON-RPC 任务接口（supportedInterfaces）；
    不传则保持空数组，不把 discovery URL 冒充任务端点。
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
    descriptor: dict = {"name": name, "capabilities": caps}
    rpc = _text(rpc_url)
    if rpc:
        descriptor["a2a_jsonrpc_endpoint"] = rpc
    card = descriptor_to_card(
        descriptor,
        url=url, version=version, description=description,
        security=security, strip_extensions=True)
    return card, []


def write_card(card: dict, path: Path | str) -> Path:
    """把 card 原子写成 JSON 文件（well-known 静态托管用）。"""
    target = Path(path)
    atomic_text(target, json.dumps(card, ensure_ascii=False, indent=2) + "\n")
    return target


__all__ = ["A2A_PROTOCOL_VERSION", "A2A_JSONRPC_BINDING",
           "SECURITY_KINDS", "WELL_KNOWN_PATH",
           "build_security_schemes", "card_field_consistency_problems",
           "cards_for_registry",
           "descriptor_to_card", "external_auth_attested",
           "security_consistency_problems",
           "security_declaration_from_env", "system_card", "write_card"]
