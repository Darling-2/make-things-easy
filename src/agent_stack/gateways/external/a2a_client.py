"""a2a_client —— A2A client 侧：发现远端 agent 并向它发任务。

此前只有 server 侧投影（agent_card.py + well-known 路由）：外部能
发现我们，我们发现不了别人。本模块补 client 半边：

  1. `fetch_card(base_url)` 拉 `/.well-known/agent-card.json` 并校验
     形状（name 必填、url 必须是 http/https、skills/capabilities
     类型从严）——形状不对当场报错，不拿半张卡去猜能力。
  2. `send_task(card, text, skill_id=...)` 按 card 声明的能力发
     A2A JSON-RPC `message/send`；skill 不在 card 上**联网前**就
     拒绝，不把请求发给一个没宣称会干这活的 agent。
  3. `get_task(card, task_id)` 走 `tasks/get` 轮询长任务。
  4. `send_task_stream(card, text, on_event=...)` 走 `message/stream`
     SSE：增量 status/artifact 事件归一化后逐个回调，终态收口成
     与同步路径相同的 A2AResult；card 未声明 streaming 联网前拒绝，
     不拿同步响应冒充流式。
  5. `result_to_intake(...)` 把远端结果归一化成与 triggers 相同的
     NormalizedRequest 形状，受理仍走 api.submit 那条管线
     （闸门/配额/幂等不在这里另造）。

纪律（与本线其余批次一致）：
  · **显式调用才联网**：import 零副作用、没有任何生产路径自动调
    本模块；`AGENT_STACK_A2A_CLIENT=off` 是硬拉闸（显式调用也拒）。
  · **失败明确报错不伪造**：超时/HTTP 错误/JSON-RPC error/形状
    非法一律抛 A2AClientError 带 kind，不返回假的 completed。
  · stdlib urllib，零新依赖；响应体有大小上限；只认 http/https，
    URL 带 userinfo 直接拒（防凭据进日志/账本）；鉴权 token 只从
    调用方点名的环境变量读，不进参数明文、不进错误消息。
  · push notification（第十八批）：send_task 可带
    push_notification={url, token_env}，进
    configuration.pushNotificationConfig；card 未声明
    capabilities.pushNotifications=true 联网前拒绝。接收侧在
    a2a_push.py + gateway POST /v1/a2a/push。
  · OAuth2 client-credentials（第二十一批）：card 的
    securitySchemes 声明 oauth2 + clientCredentials flow 时，
    按 tokenUrl 取 token（client_id/secret 只从环境变量读，
    缺省 AGENT_STACK_A2A_OAUTH_CLIENT_ID/SECRET，可用
    oauth_client_id_env/oauth_client_secret_env 点名），进程内
    缓存到过期前刷新，资源端回 401 时失效缓存、刷新一次重试。
    支持 client_secret_basic 与 client_secret_post；默认按
    RFC 8414 Authorization Server Metadata 的
    token_endpoint_auth_methods_supported 选择（元数据缺失/404
    保持 basic），也可用
    AGENT_STACK_A2A_OAUTH_TOKEN_AUTH_METHOD=basic|post 显式指定。
    card 未声明 oauth2 不走 OAuth（显式传 oauth 参数也明确
    报错）；声明了却取不到 token/凭据缺失一律明确报错，
    **不降级匿名或静态 token 裸发**。authorizationCode 等
    其它 flow 不支持，声明了就明确报 unsupported，不假装。
    tokenUrl/metadata 默认必须与 card 同 origin；真实 IdP 独立
    域名须由用户把 IdP origin 显式列入环境变量
    AGENT_STACK_A2A_OAUTH_TOKEN_ORIGIN_ALLOWLIST（https 精确
    origin，无通配符；回环 http 供本机联调），未列名异 origin
    永远收不到 client_secret，http 非回环列名也拒绝。
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field

from agent_stack.gateways.external.a2a_guard import (
    _KILL_SWITCH,
    MAX_RESPONSE_BYTES,
    OAUTH_TOKEN_ORIGIN_ALLOWLIST_ENV,
    _auth_headers,
    _check_enabled,
    PUSH_PRIVATE_URL_ALIASES,
    PUSH_PRIVATE_URL_ENV,
    A2AClientError,
    _NoRedirect,
    _host_of,
    _is_blocked_push_host,
    _is_loopback_host,
    _origin,
    _push_private_allowed,
    _require_credential_transport,
    _require_same_origin,
    _require_token_origin,
    _urlopen,
    _validate_push_url,
    _validate_url,
)
from agent_stack.gateways.external import a2a_card as _a2a_card
from agent_stack.gateways.external import a2a_oauth as _a2a_oauth
from agent_stack.gateways.external.a2a_card import (  # noqa: F401
    _BOOL_CAPABILITIES,
    RemoteCard,
    _str_list,
    _text,
    _validate_capabilities,
    _validate_extensions,
    _validate_oauth_flow,
    _validate_oauth_scheme,
    _validate_requirements,
    _validate_security,
    _validate_security_schemes,
    _validate_skills,
    _validate_supported_interfaces,
    validate_card,
)
from agent_stack.gateways.external.a2a_oauth import (  # noqa: F401
    OAUTH_AUTH_METHOD_BASIC,
    OAUTH_AUTH_METHOD_POST,
    OAUTH_CLIENT_ID_ENV,
    OAUTH_CLIENT_SECRET_ENV,
    OAUTH_TOKEN_AUTH_METHOD_ENV,
    _OAUTH_CACHE,
    _OAUTH_DEFAULT_TTL,
    _OAUTH_LOCK,
    _OAUTH_METADATA_CACHE,
    _OAuthTokenProvider,
    _fetch_oauth_metadata,
    _oauth_metadata_candidates,
    _oauth_requirement,
    _resolve_oauth,
    _select_token_auth_method,
    _token_auth_method_from_env,
    clear_oauth_token_cache,
)
from agent_stack.gateways.external.agent_card import (
    A2A_PROTOCOL_VERSION, WELL_KNOWN_PATH)
from agent_stack.gateways.external.a2a_wire import (
    A2A_PROTOCOL_ENV,
    _protocol_dialect,
    _rpc_headers,
    _rpc_method,
    canonical_state,
    data_part,
    extract_parts,
    extract_texts,
    text_part,
    unwrap_result,
    unwrap_stream_result,
)
from agent_stack.gateways.external.triggers import NormalizedRequest
from agent_stack.gateways.message.flows import a2a_subject

MAX_STREAM_BYTES = 10_000_000
MAX_STREAM_EVENTS = 10_000
DEFAULT_TIMEOUT = 15.0
_TERMINAL_STATES = frozenset({
    "completed", "failed", "canceled", "cancelled", "rejected",
    "input-required", "auth-required"})


@dataclass
class A2AResult:
    """一次 message/send 或 tasks/get 的归一化结果。"""

    card_name: str
    task_id: str = ""
    context_id: str = ""
    state: str = ""          # 原样保留远端 state，不臆造映射
    text: str = ""           # artifacts/history/message 里的 text parts 拼接
    skill_id: str = ""
    message_id: str = ""
    data_parts: list[dict] = field(default_factory=list)
    file_parts: list[dict] = field(default_factory=list)

    @property
    def completed(self) -> bool:
        return canonical_state(self.state) == "completed"


@dataclass
class A2AStreamEvent:
    """一条 SSE 事件的归一化形状，逐个交给 on_event 回调。

    kind ∈ task（首帧快照）/ message（同步式终态回复）/
    status（status-update）/ artifact（artifact-update）。
    text 是本事件增量文本：status 取 status.message 的 text parts，
    artifact 取本块 parts（append 语义由收口方累计，事件本身
    只报增量，不报累计值冒充增量）。
    """

    kind: str
    task_id: str = ""
    context_id: str = ""
    state: str = ""          # status/task 事件的 state，artifact 为空
    text: str = ""
    artifact_id: str = ""
    append: bool = False     # artifact-update：True=拼到同 id 已有内容
    final: bool = False      # 服务端声明的流终点（或终态 state 推得）
    data_parts: list[dict] = field(default_factory=list)
    file_parts: list[dict] = field(default_factory=list)
    raw: dict = field(default_factory=dict, repr=False)


def _request_json(url: str, *, method: str = "GET", payload: dict | None = None,
                  timeout: float = DEFAULT_TIMEOUT,
                  token_env: str = "",
                  oauth_provider: _OAuthTokenProvider | None = None,
                  extra_headers: dict | None = None) -> dict:
    """一次 HTTP JSON 往返。任何失败抛 A2AClientError，不返回半成品。

    oauth_provider 在场时 Authorization 用它供给的 token；
    资源端回 401（token 被撤销/时钟漂移）→ 失效缓存、刷新
    一次、重试一次；第二次仍 401 如实报 http 错误，不无限刷。
    """
    try:
        return _request_json_once(
            url, method=method, payload=payload, timeout=timeout,
            token_env=token_env, oauth_provider=oauth_provider,
            extra_headers=extra_headers)
    except A2AClientError as exc:
        if oauth_provider is None or exc.status != 401:
            raise
        oauth_provider.invalidate()
        return _request_json_once(
            url, method=method, payload=payload, timeout=timeout,
            token_env=token_env, oauth_provider=oauth_provider,
            force_oauth_refresh=True, extra_headers=extra_headers)


def _request_json_once(url: str, *, method: str = "GET",
                       payload: dict | None = None,
                       timeout: float = DEFAULT_TIMEOUT,
                       token_env: str = "",
                       oauth_provider: _OAuthTokenProvider | None = None,
                       force_oauth_refresh: bool = False,
                       extra_headers: dict | None = None) -> dict:
    _check_enabled()
    _validate_url(url, "请求地址")
    if timeout <= 0:
        raise A2AClientError("bad_url", f"timeout 必须为正数：{timeout}")
    if oauth_provider is not None or token_env:
        _require_credential_transport(url, "带凭据的 A2A 请求地址")
    if oauth_provider is not None:
        auth = {"Authorization": "Bearer " + oauth_provider.get(
            force_refresh=force_oauth_refresh)}
    else:
        auth = _auth_headers(token_env)
    headers = {"Accept": "application/json", **auth}
    if isinstance(extra_headers, dict):
        headers.update({str(k): str(v) for k, v in extra_headers.items()
                        if v is not None})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    try:
        with _urlopen(req, timeout=timeout) as resp:
            body = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise A2AClientError(
            "http", f"{method} {url} → HTTP {exc.code}", status=exc.code
        ) from exc
    except TimeoutError as exc:
        raise A2AClientError(
            "timeout", f"{method} {url} 超时（{timeout}s）") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise A2AClientError(
                "timeout", f"{method} {url} 超时（{timeout}s）") from exc
        raise A2AClientError(
            "network", f"{method} {url} 网络失败：{exc.reason}") from exc
    if len(body) > MAX_RESPONSE_BYTES:
        raise A2AClientError(
            "bad_shape",
            f"{method} {url} 响应超过 {MAX_RESPONSE_BYTES} 字节上限，拒绝解析")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise A2AClientError(
            "bad_shape", f"{method} {url} 响应不是合法 JSON") from exc
    if not isinstance(parsed, dict):
        raise A2AClientError(
            "bad_shape", f"{method} {url} 响应 JSON 不是对象")
    return parsed


def fetch_card(base_url: str, *, timeout: float = DEFAULT_TIMEOUT,
               token_env: str = "") -> RemoteCard:
    """拉远端 well-known card 并校验。base_url 可带路径前缀。"""
    base = _validate_url(base_url, "base_url").rstrip("/")
    if base.endswith(WELL_KNOWN_PATH):
        card_url = base
    else:
        card_url = base + WELL_KNOWN_PATH
    raw = _request_json(card_url, timeout=timeout, token_env=token_env)
    return validate_card(raw, source_url=card_url)


def _rpc(card: RemoteCard, method: str, params: dict, *,
         timeout: float, token_env: str,
         oauth_client_id_env: str = "",
         oauth_client_secret_env: str = "",
         oauth_scope: str = "") -> dict:
    endpoint = card.task_endpoint()
    if not endpoint:
        raise A2AClientError(
            "bad_shape",
            f"card {card.name!r} 没声明任务端点（url/supportedInterfaces "
            "均无 JSON-RPC 接口），只能发现不能发任务")
    _validate_url(endpoint, "card 任务端点")
    _require_same_origin(endpoint, card.source_url, "card 任务端点")
    if token_env:
        _require_credential_transport(endpoint, "card 任务端点")
    provider = _resolve_oauth(
        card, token_env=token_env,
        oauth_client_id_env=oauth_client_id_env,
        oauth_client_secret_env=oauth_client_secret_env,
        oauth_scope=oauth_scope, timeout=timeout)
    rpc_id = uuid.uuid4().hex
    wire_method = _rpc_method(card, method)
    resp = _request_json(
        endpoint, method="POST", timeout=timeout, token_env=token_env,
        oauth_provider=provider, extra_headers=_rpc_headers(card),
        payload={"jsonrpc": "2.0", "id": rpc_id,
                 "method": wire_method, "params": params})
    if resp.get("error") is not None:
        err = resp["error"]
        detail = (err.get("message") if isinstance(err, dict) else str(err))
        code = err.get("code") if isinstance(err, dict) else ""
        raise A2AClientError(
            "rpc_error",
            f"{card.name} {wire_method} 返回 JSON-RPC error {code}: "
            f"{detail}")
    result = resp.get("result")
    if not isinstance(result, dict):
        raise A2AClientError(
            "bad_shape", f"{card.name} {method} 响应缺 result 对象")
    return result


def _parts_text(parts) -> list[str]:
    """只取非空 TextPart 文本列表（DataPart/FilePart 不混入）。"""
    return extract_texts(parts)


def _unique_parts(items: list[dict]) -> list[dict]:
    """保序去重结构化 part 列表（dict 相等判定）。"""
    out: list[dict] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _normalize_result(card: RemoteCard, result: dict, *,
                      skill_id: str = "", message_id: str = "") -> A2AResult:
    """Task 或 Message 形状 → A2AResult。认不出形状当场报错。"""
    result = unwrap_result(result)
    kind = _text(result.get("kind"))
    if kind == "message" or ("parts" in result and "status" not in result):
        bundle = extract_parts(result.get("parts"))
        return A2AResult(
            card_name=card.name, task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")),
            state="completed",  # 同步 Message 回复即终态（A2A 语义）
            text="\n".join(t for t in bundle["texts"] if t.strip()),
            skill_id=skill_id,
            message_id=_text(result.get("messageId")) or message_id,
            data_parts=_unique_parts(bundle["data"]),
            file_parts=_unique_parts(bundle["files"]))
    status = result.get("status")
    if not isinstance(status, dict) or not _text(status.get("state")):
        raise A2AClientError(
            "bad_shape", f"{card.name} 任务结果缺 status.state，拒绝猜状态")
    texts: list[str] = []
    data_parts: list[dict] = []
    file_parts: list[dict] = []
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list):
        for a in artifacts:
            if isinstance(a, dict):
                bundle = extract_parts(a.get("parts"))
                texts.extend(t for t in bundle["texts"] if t.strip())
                data_parts.extend(bundle["data"])
                file_parts.extend(bundle["files"])
    msg = status.get("message")
    if isinstance(msg, dict):
        msg_bundle = extract_parts(msg.get("parts"))
        if not texts:
            texts.extend(t for t in msg_bundle["texts"] if t.strip())
        data_parts.extend(msg_bundle["data"])
        file_parts.extend(msg_bundle["files"])
    if not texts or not data_parts or not file_parts:
        history = result.get("history")
        if isinstance(history, list):
            for h in reversed(history):
                if isinstance(h, dict) and h.get("role") == "agent":
                    hist_bundle = extract_parts(h.get("parts"))
                    if not texts:
                        texts.extend(
                            t for t in hist_bundle["texts"] if t.strip())
                    data_parts.extend(hist_bundle["data"])
                    file_parts.extend(hist_bundle["files"])
                    if texts and data_parts and file_parts:
                        break
    return A2AResult(
        card_name=card.name, task_id=_text(result.get("id")),
        context_id=_text(result.get("contextId")),
        state=_text(status["state"]), text="\n".join(texts),
        skill_id=skill_id, message_id=message_id,
        data_parts=_unique_parts(data_parts),
        file_parts=_unique_parts(file_parts))


def _message_params(card: RemoteCard, text: str, skill_id: str,
                    data: dict | None = None) -> tuple[dict, str]:
    """发送前校验 + message 参数（可选 Standard DataPart，按 card 方言）。"""
    text = str(text or "").strip()
    if not text:
        raise A2AClientError("bad_shape", "任务文本为空，拒绝发送")
    if data is not None and not isinstance(data, dict):
        raise A2AClientError("bad_shape", "data 必须是 JSON 对象（dict）")
    if skill_id and not card.has_skill(skill_id):
        raise A2AClientError(
            "unknown_skill",
            f"card {card.name!r} 未声明 skill {skill_id!r}"
            f"（声明了：{card.skill_ids() or '无'}），联网前拒绝")
    message_id = uuid.uuid4().hex
    dialect = _protocol_dialect(card)
    parts = [text_part(text, dialect=dialect)]
    if data:
        parts.append(data_part(data, dialect=dialect))
    if dialect == "v1":
        params: dict = {"message": {
            "role": "ROLE_USER", "messageId": message_id, "parts": parts,
        }}
    else:
        params = {"message": {
            "role": "user", "messageId": message_id, "parts": parts,
        }}
    if skill_id:
        params["metadata"] = {"skillId": skill_id}
    return params, message_id


def _push_credential_env(push_notification: dict,
                         authentication: dict) -> str:
    return _text(
        authentication.get("credentials_env")
        or authentication.get("credentialsEnv")
        or authentication.get("token_env")
        or authentication.get("tokenEnv")
        or push_notification.get("credentials_env")
        or push_notification.get("credentialsEnv")
        or push_notification.get("token_env")
        or push_notification.get("tokenEnv"))


def _push_credential(push_notification: dict,
                     authentication: dict) -> tuple[str, str, list[str]]:
    """解析 push 凭据；只返回内存中的值，不写日志/错误消息。"""
    schemes_raw = authentication.get("schemes")
    if schemes_raw is None:
        schemes_raw = authentication.get("scheme")
    if isinstance(schemes_raw, str):
        schemes = [schemes_raw]
    elif isinstance(schemes_raw, list):
        schemes = [_text(x) for x in schemes_raw if _text(x)]
    else:
        schemes = []

    literal = authentication.get("credentials")
    if literal is None:
        literal = authentication.get("token")
    if literal is None:
        literal = authentication.get("credential")
    if not isinstance(literal, str) or not literal:
        literal = push_notification.get("credentials")
    if not isinstance(literal, str) or not literal:
        literal = push_notification.get("token")
    if isinstance(literal, str) and literal:
        return literal, "", schemes

    env_name = _push_credential_env(push_notification, authentication)
    if env_name:
        value = os.environ.get(env_name, "")
        if not value:
            raise A2AClientError(
                "missing_token",
                f"push 凭据环境变量 {env_name} 未设置，联网前拒绝"
                "（回调鉴权不能裸奔）")
        return value, env_name, schemes
    return "", "", schemes


def _push_config(card: RemoteCard, push_notification) -> dict:
    """push_notification 入参 → A2A pushNotificationConfig。

    兼容两种凭据形状：

    * 旧 v0.2：``{url, token_env, token?}`` → 顶层 ``token``；
    * v1.0：``{url, id?, taskId?, authentication:
      {schemes:["Bearer"], credentials|credentials_env}}`` →
      ``authentication`` 对象。显式 authentication 时不再默认带旧
      token 字段，除非调用方要求 ``include_legacy_token``。

    URL 私网/回环默认拒绝（本机测试用
    AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS=1 显式放行）。
    """
    if not isinstance(push_notification, dict):
        raise A2AClientError(
            "bad_shape",
            "push_notification 必须是 {url, token_env} 或 "
            "{url, authentication} 对象")
    if not card.supports_push:
        raise A2AClientError(
            "unsupported",
            f"card {card.name!r} 未声明 capabilities.pushNotifications"
            "=true，拒绝带 push 配置发送（不假装它会回调）")
    authentication = push_notification.get("authentication")
    if authentication is None and push_notification.get("credentials"):
        authentication = {
            "schemes": push_notification.get("schemes") or ["Bearer"],
            "credentials": push_notification.get("credentials"),
        }
    if not isinstance(authentication, dict):
        authentication = {}
    credential, _env_name, schemes = _push_credential(
        push_notification, authentication)

    url = _validate_push_url(_text(push_notification.get("url")))
    if credential:
        _require_credential_transport(card.task_endpoint(),
                                      "card 任务端点（push 凭据）")
        _require_credential_transport(url, "push_notification.url")
    config: dict = {"url": url}
    config_id = _text(push_notification.get("id")
                      or push_notification.get("configId"))
    if config_id:
        config["id"] = config_id
    task_id = _text(push_notification.get("taskId")
                    or push_notification.get("task_id"))
    if task_id:
        config["taskId"] = task_id

    explicit_auth = bool(authentication)
    if explicit_auth:
        auth_wire: dict = {}
        if schemes:
            auth_wire["schemes"] = schemes
        elif credential:
            auth_wire["schemes"] = ["Bearer"]
        if credential:
            auth_wire["credentials"] = credential
        config["authentication"] = auth_wire
        if push_notification.get("include_legacy_token") is True:
            config["token"] = credential
    elif credential:
        config["token"] = credential
    return config


def send_task(card: RemoteCard, text: str, *, skill_id: str = "",
              data: dict | None = None,
              timeout: float = DEFAULT_TIMEOUT,
              token_env: str = "",
              push_notification: dict | None = None,
              oauth_client_id_env: str = "",
              oauth_client_secret_env: str = "",
              oauth_scope: str = "") -> A2AResult:
    """按 card 能力发一个任务。skill 不在 card 上 → 联网前拒绝。

    push_notification={url, token_env} 时带
    configuration.pushNotificationConfig 请远端状态变化时回调；
    card 未声明 pushNotifications → 联网前拒绝（unsupported）。
    card 声明 oauth2 client-credentials → 自动走 OAuth（凭据
    环境变量缺省 AGENT_STACK_A2A_OAUTH_CLIENT_ID/SECRET，
    oauth_*_env 点名覆盖，oauth_scope 覆盖 card 要求 scope）；
    取不到 token 明确报错，不降级匿名。
    """
    params, message_id = _message_params(card, text, skill_id, data=data)
    push_config = None
    if push_notification is not None:
        push_config = _push_config(card, push_notification)
        params["configuration"] = {
            "pushNotificationConfig": push_config}
    result = _rpc(card, "message/send", params,
                  timeout=timeout, token_env=token_env,
                  oauth_client_id_env=oauth_client_id_env,
                  oauth_client_secret_env=oauth_client_secret_env,
                  oauth_scope=oauth_scope)
    normalized = _normalize_result(card, result, skill_id=skill_id,
                                  message_id=message_id)
    if push_config is not None and normalized.task_id:
        try:
            from agent_stack.gateways.external.a2a_push import (
                record_sent_task)
            credential = ""
            auth_wire = push_config.get("authentication")
            if isinstance(auth_wire, dict):
                credential = _text(auth_wire.get("credentials"))
            if not credential:
                credential = _text(push_config.get("token"))
            record_sent_task(
                normalized.task_id, push_config=push_config,
                credential=credential)
        except (OSError, ValueError):  # noqa: swallow（发送归属账本写失败/损坏：任务已发出，网关可走显式白名单兜底）
            pass
    return normalized


def _stream_event(card: RemoteCard, result: dict) -> A2AStreamEvent:
    """一条 SSE result → A2AStreamEvent。认不出形状当场报错。"""
    result = unwrap_stream_result(result)
    kind = _text(result.get("kind"))
    if kind == "artifact-update":
        artifact = result.get("artifact")
        if not isinstance(artifact, dict):
            raise A2AClientError(
                "bad_shape", f"{card.name} artifact-update 缺 artifact 对象")
        bundle = extract_parts(artifact.get("parts"))
        return A2AStreamEvent(
            kind="artifact", task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")),
            text="".join(t for t in bundle["texts"] if t.strip()),
            artifact_id=_text(artifact.get("artifactId")),
            append=result.get("append") is True, raw=result,
            data_parts=bundle["data"], file_parts=bundle["files"])
    if kind == "status-update":
        status = result.get("status")
        if not isinstance(status, dict) or not _text(status.get("state")):
            raise A2AClientError(
                "bad_shape",
                f"{card.name} status-update 缺 status.state，拒绝猜状态")
        state = _text(status["state"])
        msg = status.get("message")
        bundle = extract_parts(msg.get("parts")) if isinstance(msg, dict) \
            else {"texts": [], "data": [], "files": []}
        return A2AStreamEvent(
            kind="status", task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")), state=state,
            text="\n".join(t for t in bundle["texts"] if t.strip()),
            final=result.get("final") is True
            or canonical_state(state) in _TERMINAL_STATES, raw=result,
            data_parts=bundle["data"], file_parts=bundle["files"])
    if kind == "message" or ("parts" in result and "status" not in result):
        bundle = extract_parts(result.get("parts"))
        return A2AStreamEvent(
            kind="message", task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")), state="completed",
            text="\n".join(t for t in bundle["texts"] if t.strip()),
            final=True, raw=result,
            data_parts=bundle["data"], file_parts=bundle["files"])
    if kind in ("task", "") and isinstance(result.get("status"), dict):
        snap = _normalize_result(card, result)
        return A2AStreamEvent(
            kind="task", task_id=snap.task_id,
            context_id=snap.context_id, state=snap.state, text=snap.text,
            final=canonical_state(snap.state) in _TERMINAL_STATES,
            raw=result, data_parts=list(snap.data_parts),
            file_parts=list(snap.file_parts))
    raise A2AClientError(
        "bad_shape",
        f"{card.name} SSE 事件 kind={kind or '(缺失)'} 不认识，拒绝猜形状")


def _stream_connect(card: RemoteCard, provider, token_env: str,
                    body_bytes: bytes, timeout: float,
                    force_refresh: bool = False):
    if provider is not None:
        auth = {"Authorization": "Bearer " + provider.get(
            force_refresh=force_refresh)}
    else:
        auth = _auth_headers(token_env)
    req = urllib.request.Request(
        card.task_endpoint(), method="POST",
        headers={"Accept": "text/event-stream",
                 "Content-Type": "application/json",
                 **_rpc_headers(card), **auth},
        data=body_bytes)
    return _urlopen(req, timeout=timeout)


def _open_stream_response(card: RemoteCard, provider, token_env: str,
                          body_bytes: bytes, timeout: float):
    try:
        try:
            resp = _stream_connect(card, provider, token_env, body_bytes,
                                   timeout)
        except urllib.error.HTTPError as exc:
            if provider is None or exc.code != 401:
                raise
            provider.invalidate()
            resp = _stream_connect(card, provider, token_env, body_bytes,
                                   timeout, force_refresh=True)
    except urllib.error.HTTPError as exc:
        raise A2AClientError(
            "http", f"POST {card.task_endpoint()} → HTTP {exc.code}（已收 0 个事件）",
            status=exc.code) from exc
    except TimeoutError as exc:
        raise A2AClientError(
            "timeout",
            f"POST {card.task_endpoint()} 连接超时（{timeout}s，已收 0 个事件）") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise A2AClientError(
                "timeout",
                f"POST {card.task_endpoint()} 连接超时（{timeout}s，已收 0 个事件）"
            ) from exc
        raise A2AClientError(
            "network",
            f"POST {card.task_endpoint()} 网络失败：{exc.reason}（已收 0 个事件）"
        ) from exc
    return resp


def _ensure_event_stream(card: RemoteCard, resp) -> None:
    ctype = str(resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" not in ctype:
        body = resp.read(MAX_RESPONSE_BYTES + 1)
        detail = ""
        try:
            parsed = json.loads(body.decode("utf-8"))
            if isinstance(parsed, dict) and parsed.get("error"):
                err = parsed["error"]
                detail = (err.get("message")
                          if isinstance(err, dict) else str(err))
        except (UnicodeDecodeError, ValueError):  # noqa: swallow（非 JSON 只影响错误文案，下行统一报形状）
            pass
        if detail:
            raise A2AClientError(
                "rpc_error",
                f"{card.name} message/stream 返回 JSON-RPC error: "
                f"{detail}（已收 0 个事件）")
        raise A2AClientError(
            "bad_shape",
            f"{card.name} message/stream 响应 Content-Type="
            f"{ctype or '(缺失)'} 不是 text/event-stream，"
            "拒绝拿非流式响应冒充流式（已收 0 个事件）")


def _read_sse_line(card: RemoteCard, resp, deadline: float,
                   timeout: float, events: int) -> bytes:
    if time.monotonic() > deadline:
        raise A2AClientError(
            "timeout",
            f"{card.name} message/stream 超过总时长 {timeout}s"
            f"（已收 {events} 个事件）", events_received=events)
    try:
        return resp.readline(MAX_STREAM_BYTES + 1)
    except (TimeoutError, http.client.HTTPException,
            ConnectionError, OSError) as exc:
        if isinstance(exc, TimeoutError) or (
                isinstance(exc, OSError)
                and "timed out" in str(exc).lower()):
            raise A2AClientError(
                "timeout",
                f"{card.name} message/stream 读超时"
                f"（{timeout}s，已收 {events} 个事件）",
                events_received=events) from exc
        raise A2AClientError(
            "stream_ended",
            f"{card.name} message/stream 断流：{exc}"
            f"（已收 {events} 个事件，未到终态）",
            events_received=events) from exc


def _decode_sse_line(card: RemoteCard, line: bytes, events: int) -> str:
    try:
        return line.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise A2AClientError(
            "bad_shape",
            f"{card.name} SSE 行不是合法 UTF-8"
            f"（已收 {events} 个事件）",
            events_received=events) from exc


def _apply_stream_event(card: RemoteCard, event: A2AStreamEvent,
                        acc: dict, events: int) -> None:
    if event.task_id:
        if acc["task_id"] and event.task_id != acc["task_id"]:
            raise A2AClientError(
                "bad_shape",
                f"{card.name} SSE 事件 taskId 从 {acc['task_id']} "
                f"变成 {event.task_id}，拒绝拼账"
                f"（已收 {events} 个事件）",
                events_received=events)
        acc["task_id"] = event.task_id
    acc["context_id"] = acc["context_id"] or event.context_id
    if event.state:
        acc["state"] = event.state
    artifacts = acc["artifacts"]
    if event.kind == "artifact":
        key = event.artifact_id or f"#{len(artifacts)}"
        if event.append and key in artifacts:
            artifacts[key] += event.text
        else:
            artifacts[key] = event.text
        acc["data"].extend(event.data_parts)
        acc["files"].extend(event.file_parts)
    elif event.kind == "task":
        for a in event.raw.get("artifacts") or []:
            if isinstance(a, dict):
                artifacts[_text(a.get("artifactId"))
                          or f"#{len(artifacts)}"] = "".join(
                    extract_texts(a.get("parts")))
        acc["status_text"] = acc["status_text"] or event.text
        acc["data"].extend(event.data_parts)
        acc["files"].extend(event.file_parts)
    else:
        if event.text:
            acc["status_text"] = event.text
        acc["data"].extend(event.data_parts)
        acc["files"].extend(event.file_parts)


def _consume_sse_stream(card: RemoteCard, resp, *, timeout: float,
                        on_event, skill_id: str,
                        message_id: str) -> A2AResult:
    events = 0
    total_bytes = 0
    acc = {"task_id": "", "context_id": "", "state": "",
           "artifacts": {}, "status_text": "", "data": [], "files": []}
    deadline = time.monotonic() + timeout
    with resp:
        _ensure_event_stream(card, resp)
        data_lines: list[str] = []
        while True:
            line = _read_sse_line(card, resp, deadline, timeout, events)
            if not line:
                break  # EOF：下面统一判终态/断流
            total_bytes += len(line)
            if total_bytes > MAX_STREAM_BYTES:
                raise A2AClientError(
                    "bad_shape",
                    f"{card.name} SSE 流超过 {MAX_STREAM_BYTES} 字节上限"
                    f"（已收 {events} 个事件）", events_received=events)
            text_line = _decode_sse_line(card, line, events)
            if text_line == "":
                if not data_lines:
                    continue  # 心跳/空块：不算事件
                raw_data, data_lines = "\n".join(data_lines), []
                event = _parse_stream_data(card, raw_data, events)
                events += 1
                if events > MAX_STREAM_EVENTS:
                    raise A2AClientError(
                        "bad_shape",
                        f"{card.name} SSE 事件数超过 {MAX_STREAM_EVENTS} 上限"
                        f"（已收 {events} 个事件）", events_received=events)
                _apply_stream_event(card, event, acc, events)
                if on_event is not None:
                    on_event(event)
                if event.final:
                    texts = [t for t in acc["artifacts"].values() if t]
                    return A2AResult(
                        card_name=card.name, task_id=acc["task_id"],
                        context_id=acc["context_id"], state=acc["state"],
                        text="\n".join(texts) if texts
                        else acc["status_text"],
                        skill_id=skill_id, message_id=message_id,
                        data_parts=_unique_parts(acc["data"]),
                        file_parts=_unique_parts(acc["files"]))
                continue
            if text_line.startswith(":"):
                continue  # SSE 注释/心跳
            field_name, _, value = text_line.partition(":")
            if field_name == "data":
                data_lines.append(value[1:] if value.startswith(" ")
                                  else value)
        if data_lines:
            raise A2AClientError(
                "stream_ended",
                f"{card.name} message/stream 在事件中途断流"
                f"（已收 {events} 个事件，尾部数据不完整）",
                events_received=events)
    raise A2AClientError(
        "stream_ended",
        f"{card.name} message/stream 在终态前结束"
        f"（已收 {events} 个事件，末状态 {acc['state'] or '(无)'}），"
        "不返回半成品冒充完成", events_received=events)


def send_task_stream(card: RemoteCard, text: str, *, skill_id: str = "",
                     data: dict | None = None,
                     on_event=None, timeout: float = DEFAULT_TIMEOUT,
                     token_env: str = "",
                     oauth_client_id_env: str = "",
                     oauth_client_secret_env: str = "",
                     oauth_scope: str = "") -> A2AResult:
    """message/stream SSE 发任务：增量回调 + 终态 A2AResult。

    card 未声明 capabilities.streaming=true → 联网前明确拒绝
    （kind=unsupported），不降级同步、不假装流式。on_event 收
    A2AStreamEvent，逐事件同步调用；回调抛异常原样上抛并断开流
    （调用方自己的 bug 不吞）。timeout 是整条流的总时长上限，
    不是单次读的空闲超时。超时/断流/坏事件一律抛 A2AClientError，
    events_received 与消息都带已成功解析的事件数；流在终态前
    结束不返回半成品结果冒充完成。
    """
    _check_enabled()
    if not card.supports_streaming:
        raise A2AClientError(
            "unsupported",
            f"card {card.name!r} 未声明 capabilities.streaming=true，"
            "拒绝流式发送（不降级同步冒充）")
    endpoint = card.task_endpoint()
    if not endpoint:
        raise A2AClientError(
            "bad_shape",
            f"card {card.name!r} 没声明任务端点（url/supportedInterfaces "
            "均无 JSON-RPC 接口），只能发现不能发任务")
    if timeout <= 0:
        raise A2AClientError("bad_url", f"timeout 必须为正数：{timeout}")
    _validate_url(endpoint, "card 任务端点")
    _require_same_origin(endpoint, card.source_url, "card 任务端点")
    if token_env:
        _require_credential_transport(endpoint, "card 任务端点")
    params, message_id = _message_params(card, text, skill_id, data=data)
    provider = _resolve_oauth(
        card, token_env=token_env,
        oauth_client_id_env=oauth_client_id_env,
        oauth_client_secret_env=oauth_client_secret_env,
        oauth_scope=oauth_scope, timeout=timeout)
    payload = {"jsonrpc": "2.0", "id": uuid.uuid4().hex,
               "method": _rpc_method(card, "message/stream"),
               "params": params}
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    resp = _open_stream_response(card, provider, token_env, body_bytes,
                                 timeout)
    return _consume_sse_stream(card, resp, timeout=timeout,
                               on_event=on_event, skill_id=skill_id,
                               message_id=message_id)

def _parse_stream_data(card: RemoteCard, raw_data: str,
                       events_so_far: int) -> A2AStreamEvent:
    """一块 SSE data → 事件；RPC error/坏 JSON 带已收事件数报错。"""
    try:
        parsed = json.loads(raw_data)
    except ValueError as exc:
        raise A2AClientError(
            "bad_shape",
            f"{card.name} SSE data 不是合法 JSON"
            f"（已收 {events_so_far} 个事件）",
            events_received=events_so_far) from exc
    if not isinstance(parsed, dict):
        raise A2AClientError(
            "bad_shape",
            f"{card.name} SSE data 不是 JSON 对象"
            f"（已收 {events_so_far} 个事件）",
            events_received=events_so_far)
    if parsed.get("error") is not None:
        err = parsed["error"]
        detail = err.get("message") if isinstance(err, dict) else str(err)
        code = err.get("code") if isinstance(err, dict) else ""
        raise A2AClientError(
            "rpc_error",
            f"{card.name} message/stream 返回 JSON-RPC error "
            f"{code}: {detail}（已收 {events_so_far} 个事件）",
            events_received=events_so_far)
    result = parsed.get("result")
    if not isinstance(result, dict):
        raise A2AClientError(
            "bad_shape",
            f"{card.name} SSE 事件缺 result 对象"
            f"（已收 {events_so_far} 个事件）",
            events_received=events_so_far)
    try:
        return _stream_event(card, result)
    except A2AClientError as exc:
        exc.events_received = events_so_far
        raise


def get_task(card: RemoteCard, task_id: str, *,
             timeout: float = DEFAULT_TIMEOUT,
             token_env: str = "",
             oauth_client_id_env: str = "",
             oauth_client_secret_env: str = "",
             oauth_scope: str = "") -> A2AResult:
    """tasks/get 轮询一个已发任务的当前状态（OAuth 口径同 send_task）。"""
    task_id = _text(task_id)
    if not task_id:
        raise A2AClientError("bad_shape", "task_id 为空，拒绝查询")
    result = _rpc(card, "tasks/get", {"id": task_id},
                  timeout=timeout, token_env=token_env,
                  oauth_client_id_env=oauth_client_id_env,
                  oauth_client_secret_env=oauth_client_secret_env,
                  oauth_scope=oauth_scope)
    return _normalize_result(card, result)


def result_to_intake(result: A2AResult, *, goal: str = "",
                     fallback_name: str = "") -> NormalizedRequest:
    """远端结果 → 现有 intake 形状（与 triggers 同一 NormalizedRequest）。

    goal 缺省用结果文本拼装（守 api.submit 2000 字上限，截断留痕）；
    幂等键 = a2a:<card>:<task_id>，同一远端任务重放落同一 topic。
    非 completed 状态也如实标注进 note，不冒充已完成。

    submitted_by 走 flows.a2a_subject 构造器（第十七批，不再手拼）：
    card_name 是远端未清洗输入，拼不出通信矩阵认得的主体（含空格
    等）时处置同 quad_runner producer 口径——回退调用方给的本地
    fallback_name 并在 note/meta 留痕；没给回退名或回退名也非法
    则明确报错，不伪造主体。合法名与手拼逐字节一致。
    """
    body = _text(goal) or _text(result.text)
    if not body:
        raise A2AClientError(
            "bad_shape",
            f"{result.card_name} 任务 {result.task_id or '?'} 无文本结果，"
            "不生成空 intake")
    note = (f"A2A 远端 agent {result.card_name} 任务 "
            f"{result.task_id or '(无 id)'} 状态 {result.state or '(未知)'}"
            + (f"，skill {result.skill_id}" if result.skill_id else ""))
    if len(body) > 2000:
        body = body[:2000]
        note += "；目标文本超 2000 字已截断"
    request_id = (f"a2a:{result.card_name}:{result.task_id}"
                  if result.task_id
                  else f"a2a:{result.card_name}:{result.message_id}")
    meta = {"task_id": result.task_id, "state": result.state,
            "skill_id": result.skill_id,
            "context_id": result.context_id}
    try:
        submitted_by = a2a_subject(result.card_name)
    except ValueError as exc:
        try:
            submitted_by = a2a_subject(fallback_name)
        except ValueError:
            raise A2AClientError(
                "bad_shape",
                f"远端 card 名 {result.card_name!r} 拼不出合法主体标注"
                f"（{exc}），且 fallback_name {fallback_name!r} "
                "也不可用，拒绝伪造 submitted_by") from exc
        note += (f"；card 名 {result.card_name!r} 非法主体实例名，"
                 f"submitted_by 回退 {submitted_by}")
        meta["submitted_by_fallback"] = submitted_by
        meta["card_name"] = result.card_name
    return NormalizedRequest(
        goal=body, submitted_by=submitted_by, note=note,
        request_id=request_id, source="a2a", trigger_name=result.card_name,
        meta=meta)


def dispatch_result(result: A2AResult, *, goal: str = "",
                    fallback_name: str = "", store=None):
    """归一化 + 交现有外部入口受理（api.submit，闸门/配额/幂等全复用）。"""
    from agent_stack.gateways.external.triggers import dispatch
    return dispatch(result_to_intake(result, goal=goal,
                                     fallback_name=fallback_name),
                    store=store)


__all__ = ["A2AClientError", "RemoteCard", "A2AResult", "A2AStreamEvent",
           "canonical_state", "fetch_card", "validate_card", "send_task",
           "send_task_stream", "get_task", "result_to_intake",
           "dispatch_result", "clear_oauth_token_cache", "A2A_PROTOCOL_ENV",
           "PUSH_PRIVATE_URL_ENV", "A2A_PROTOCOL_VERSION",
           "_push_config", "_validate_push_url", "_protocol_dialect",
           "_rpc_method", "_rpc_headers",
           "OAUTH_CLIENT_ID_ENV", "OAUTH_CLIENT_SECRET_ENV",
           "OAUTH_TOKEN_AUTH_METHOD_ENV", "OAUTH_AUTH_METHOD_BASIC",
           "OAUTH_AUTH_METHOD_POST", "MAX_RESPONSE_BYTES",
           "MAX_STREAM_BYTES", "MAX_STREAM_EVENTS", "DEFAULT_TIMEOUT"]


import sys as _sys
import types as _types

_PATCH_SYNC: dict[str, tuple] = {
    "time": (_a2a_oauth,),
    "_urlopen": (_a2a_oauth,),
    "_validate_url": (_a2a_card, _a2a_oauth),
    "_require_same_origin": (_a2a_card,),
    "_require_token_origin": (_a2a_card, _a2a_oauth),
    "_require_credential_transport": (_a2a_oauth,),
    "_check_enabled": (_a2a_oauth,),
    "_text": (_a2a_oauth,),
}


class _FacadeModule(_types.ModuleType):
    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for _mod in _PATCH_SYNC.get(name, ()):
            setattr(_mod, name, value)


_sys.modules[__name__].__class__ = _FacadeModule
