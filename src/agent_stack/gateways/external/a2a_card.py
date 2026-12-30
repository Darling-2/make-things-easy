"""a2a_card —— 远端 Agent Card 形状与校验（a2a_client 拆出）。

RemoteCard 只留 client 要用的面；validate_card 形状从严：name
必填、url 须 http/https 且与来源同 origin、skills/capabilities/
securitySchemes/supportedInterfaces 类型逐项校验，形状不对当场
抛 A2AClientError，不拿半张卡去猜能力。a2a_client 原样再导出
本模块名字，调用方与 patch 面不变。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from agent_stack.gateways.external.a2a_guard import (
    A2AClientError,
    _require_same_origin,
    _require_token_origin,
    _validate_url,
)
from agent_stack.gateways.external.a2a_wire import _protocol_dialect


@dataclass
class RemoteCard:
    """校验过的远端 Agent Card（只留 client 要用的面）。"""

    name: str
    url: str = ""                       # 任务端点；缺失=只能发现不能发
    description: str = ""
    version: str = ""
    skills: list[dict] = field(default_factory=list)   # [{id,name,tags}]
    capabilities: dict = field(default_factory=dict)   # {streaming: bool...}
    input_modes: list[str] = field(default_factory=list)
    output_modes: list[str] = field(default_factory=list)
    # securitySchemes 原样保留校验过的形状（name → scheme dict）；
    # security 是要求列表 [{scheme_name: [scopes]}]。两者缺失=空，
    # 不猜远端要什么鉴权。
    security_schemes: dict = field(default_factory=dict)
    security: list[dict] = field(default_factory=list)
    # A2A v1.0.1 发现面；旧字段 url/security 继续保留。
    protocol_version: str = ""
    supported_interfaces: list[dict] = field(default_factory=list)
    security_requirements: list[dict] = field(default_factory=list)
    source_url: str = ""                # card 实际拉取地址（留痕用）

    def skill_ids(self) -> list[str]:
        return [s["id"] for s in self.skills if s.get("id")]

    def has_skill(self, skill_id: str) -> bool:
        return skill_id in self.skill_ids()

    def task_endpoint(self) -> str:
        """实际任务端点：优先 supportedInterfaces 的 JSON-RPC 接口。

        纯 v1 card 可以没有旧 ``url`` 字段，端点只在
        ``supportedInterfaces`` 里声明——此前 client 只 POST
        ``card.url``，纯 v1 card 被误判为「只能发现不能发」。
        选择口径：JSON-RPC binding 的接口里，方言 v1 时优先
        protocolVersion 1.x；无匹配接口时回退旧 ``url``。
        """
        interfaces = [i for i in self.supported_interfaces
                      if isinstance(i, dict)
                      and str(i.get("url") or "").strip()
                      and str(i.get("protocolBinding") or "")
                      .replace("-", "").replace("_", "")
                      .replace(" ", "").lower() == "jsonrpc"]
        if interfaces:
            if _protocol_dialect(self) == "v1":
                for item in interfaces:
                    if str(item.get("protocolVersion") or "") \
                            .startswith("1."):
                        return str(item["url"]).strip()
            if not self.url:
                return str(interfaces[0]["url"]).strip()
        return self.url

    @property
    def supports_streaming(self) -> bool:
        # 只认显式 true：缺失/False 都不许猜它支持流式。
        return self.capabilities.get("streaming") is True

    @property
    def declares_oauth(self) -> bool:
        """card 是否声明了 oauth2 scheme（不论 flow 是否支持）。"""
        return any(isinstance(v, dict)
                   and _text(v.get("type")).lower() == "oauth2"
                   for v in self.security_schemes.values())

    @property
    def supports_push(self) -> bool:
        # 同口径：只认显式 true，缺失不猜它会回调。
        return self.capabilities.get("pushNotifications") is True



def _text(value) -> str:
    return str(value or "").strip()


def _str_list(value, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(
            isinstance(v, str) for v in value):
        raise A2AClientError(
            "bad_shape", f"card.{field_name} 必须是字符串列表")
    return [v.strip() for v in value if v.strip()]


def _validate_skills(raw: dict) -> list[dict]:
    skills_raw = raw.get("skills")
    skills: list[dict] = []
    if skills_raw is not None:
        if not isinstance(skills_raw, list):
            raise A2AClientError("bad_shape", "card.skills 必须是列表")
        for i, s in enumerate(skills_raw):
            if not isinstance(s, dict) or not _text(s.get("id")):
                raise A2AClientError(
                    "bad_shape", f"card.skills[{i}] 缺 id，拒绝采用")
            skills.append({
                "id": _text(s["id"]),
                "name": _text(s.get("name")) or _text(s["id"]),
                "tags": _str_list(s.get("tags"), f"skills[{i}].tags"),
            })
    return skills


#: 能力开关字段：决定 client 是否敢用流式/push，必须是真布尔。
_BOOL_CAPABILITIES = frozenset({"streaming", "pushNotifications"})


def _validate_capabilities(raw: dict) -> dict:
    """capabilities 校验：开关字段取严，未知字段容忍不采用。

    真实 v1 card 的 capabilities 带 ``extensions`` 数组
    （[{uri, description, required, params}]），此前「非布尔
    整卡拒绝」会把合规 v1 card 拒之门外。口径：streaming /
    pushNotifications 非布尔仍整卡拒绝（安全相关，不猜）；
    extensions 校验形状后保留；其余未知字段容忍存在但不进
    capabilities（不据此做任何能力判断）。
    """
    caps_raw = raw.get("capabilities")
    capabilities: dict = {}
    if caps_raw is not None:
        if not isinstance(caps_raw, dict):
            raise A2AClientError("bad_shape", "card.capabilities 必须是对象")
        for k, v in caps_raw.items():
            key = str(k)
            if key in _BOOL_CAPABILITIES:
                if not isinstance(v, bool):
                    raise A2AClientError(
                        "bad_shape",
                        f"card.capabilities.{key} 必须是布尔值")
                capabilities[key] = v
            elif key == "extensions":
                capabilities[key] = _validate_extensions(v)
            elif isinstance(v, bool):
                capabilities[key] = v
            # 未知非布尔字段：容忍存在，不采用、不据此判能力。
    return capabilities


def _validate_extensions(raw) -> list[dict]:
    if not isinstance(raw, list):
        raise A2AClientError(
            "bad_shape", "card.capabilities.extensions 必须是列表")
    extensions: list[dict] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise A2AClientError(
                "bad_shape", f"capabilities.extensions[{i}] 必须是对象")
        uri = _text(item.get("uri"))
        if not uri:
            raise A2AClientError(
                "bad_shape", f"capabilities.extensions[{i}] 缺 uri")
        required = item.get("required", False)
        if not isinstance(required, bool):
            raise A2AClientError(
                "bad_shape",
                f"capabilities.extensions[{i}].required 必须是布尔值")
        extensions.append({
            "uri": uri,
            "description": _text(item.get("description")),
            "required": required,
        })
    return extensions


def _validate_oauth_flow(scheme_name: str, flow_name: str, flow, *,
                         reference_url: str = "") -> None:
    if not isinstance(flow, dict):
        raise A2AClientError(
            "bad_shape",
            f"card.securitySchemes.{scheme_name}.flows."
            f"{flow_name} 必须是对象")
    if flow_name == "clientCredentials":
        token_url = _text(flow.get("tokenUrl"))
        if not token_url:
            raise A2AClientError(
                "bad_shape",
                f"card.securitySchemes.{scheme_name}.flows."
                "clientCredentials 缺 tokenUrl，拒绝采用")
        _validate_url(token_url, "oauth tokenUrl")
        _require_token_origin(token_url, reference_url, "oauth tokenUrl")
        scopes = flow.get("scopes")
        if scopes is not None and (
                not isinstance(scopes, dict) or not all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in scopes.items())):
            raise A2AClientError(
                "bad_shape",
                f"card.securitySchemes.{scheme_name}.flows."
                "clientCredentials.scopes 必须是字符串映射")


def _validate_oauth_scheme(scheme_name: str, scheme: dict, *,
                           reference_url: str = "") -> None:
    flows = scheme.get("flows")
    if flows is not None and not isinstance(flows, dict):
        raise A2AClientError(
            "bad_shape",
            f"card.securitySchemes.{scheme_name}.flows 必须是对象")
    for flow_name, flow in (flows or {}).items():
        _validate_oauth_flow(scheme_name, flow_name, flow,
                             reference_url=reference_url)


def _validate_security_schemes(raw: dict, *,
                               reference_url: str = "") -> dict:
    schemes_raw = raw.get("securitySchemes")
    security_schemes: dict = {}
    if schemes_raw is not None:
        if not isinstance(schemes_raw, dict):
            raise A2AClientError(
                "bad_shape", "card.securitySchemes 必须是对象")
        for scheme_name, scheme in schemes_raw.items():
            if not isinstance(scheme, dict) or not _text(scheme.get("type")):
                raise A2AClientError(
                    "bad_shape",
                    f"card.securitySchemes.{scheme_name} 缺 type，拒绝采用")
            if _text(scheme["type"]).lower() == "oauth2":
                _validate_oauth_scheme(scheme_name, scheme,
                                       reference_url=reference_url)
            security_schemes[str(scheme_name)] = scheme
    return security_schemes


def _validate_requirements(raw: dict, field: str,
                          security_schemes: dict) -> list[dict]:
    requirements_raw = raw.get(field)
    requirements: list[dict] = []
    if requirements_raw is None:
        return requirements
    if not isinstance(requirements_raw, list):
        raise A2AClientError("bad_shape", f"card.{field} 必须是列表")
    for i, req in enumerate(requirements_raw):
        if not isinstance(req, dict):
            raise A2AClientError(
                "bad_shape", f"card.{field}[{i}] 必须是对象")
        parsed_req: dict = {}
        for scheme_name, req_scopes in req.items():
            if str(scheme_name) not in security_schemes:
                raise A2AClientError(
                    "bad_shape",
                    f"card.{field}[{i}] 引用未声明的 scheme "
                    f"{scheme_name!r}，拒绝采用")
            parsed_req[str(scheme_name)] = _str_list(
                req_scopes, f"{field}[{i}].{scheme_name}")
        requirements.append(parsed_req)
    return requirements


def _validate_security(raw: dict, security_schemes: dict) -> list[dict]:
    security = _validate_requirements(raw, "security", security_schemes)
    v1 = _validate_requirements(
        raw, "securityRequirements", security_schemes)
    # 两版字段同时存在时必须表达同一组要求；否则拒绝采用，避免客户端
    # 按旧字段选了与服务端 v1 声明不一致的鉴权方式。
    if raw.get("securityRequirements") is not None \
            and raw.get("security") is not None and security != v1:
        raise A2AClientError(
            "bad_shape",
            "card.securityRequirements 与旧 security 字段不一致")
    return security


def _validate_supported_interfaces(raw: dict, *,
                                   reference_url: str = "") -> list[dict]:
    raw_interfaces = raw.get("supportedInterfaces")
    if raw_interfaces is None:
        return []
    if not isinstance(raw_interfaces, list):
        raise A2AClientError(
            "bad_shape", "card.supportedInterfaces 必须是列表")
    interfaces: list[dict] = []
    for i, item in enumerate(raw_interfaces):
        if not isinstance(item, dict):
            raise A2AClientError(
                "bad_shape", f"supportedInterfaces[{i}] 必须是对象")
        url = _text(item.get("url"))
        if not url:
            raise A2AClientError(
                "bad_shape", f"supportedInterfaces[{i}] 缺 url")
        _validate_url(url, f"supportedInterfaces[{i}].url")
        if reference_url:
            _require_same_origin(
                url, reference_url,
                f"supportedInterfaces[{i}].url")
        binding = _text(item.get("protocolBinding"))
        if not binding:
            raise A2AClientError(
                "bad_shape",
                f"supportedInterfaces[{i}] 缺 protocolBinding")
        version = _text(item.get("protocolVersion"))
        if not version:
            raise A2AClientError(
                "bad_shape",
                f"supportedInterfaces[{i}] 缺 protocolVersion")
        interfaces.append({
            "url": url,
            "protocolBinding": binding,
            "protocolVersion": version,
        })
    return interfaces


def validate_card(raw: dict, *, source_url: str = "") -> RemoteCard:
    """远端 card dict → RemoteCard。形状从严：宁可拒，不猜。"""
    if not isinstance(raw, dict):
        raise A2AClientError("bad_shape", "agent card 不是 JSON 对象")
    name = _text(raw.get("name"))
    if not name:
        raise A2AClientError("bad_shape", "agent card 缺 name，拒绝采用")
    url = _text(raw.get("url"))
    if url:
        _validate_url(url, "card.url")
        _require_same_origin(url, source_url, "card.url")
    skills = _validate_skills(raw)
    capabilities = _validate_capabilities(raw)
    security_schemes = _validate_security_schemes(
        raw, reference_url=source_url or url)
    security = _validate_security(raw, security_schemes)
    security_requirements = _validate_requirements(
        raw, "securityRequirements", security_schemes)
    if not security_requirements:
        security_requirements = security
    supported_interfaces = _validate_supported_interfaces(
        raw, reference_url=source_url or url)
    protocol_version = _text(raw.get("protocolVersion"))
    if not protocol_version and supported_interfaces:
        protocol_version = str(supported_interfaces[0].get(
            "protocolVersion") or "")
    return RemoteCard(
        name=name, url=url,
        description=_text(raw.get("description")),
        version=_text(raw.get("version")),
        skills=skills, capabilities=capabilities,
        input_modes=_str_list(raw.get("defaultInputModes"),
                              "defaultInputModes"),
        output_modes=_str_list(raw.get("defaultOutputModes"),
                               "defaultOutputModes"),
        security_schemes=security_schemes, security=security,
        protocol_version=protocol_version,
        supported_interfaces=supported_interfaces,
        security_requirements=security_requirements,
        source_url=source_url)


