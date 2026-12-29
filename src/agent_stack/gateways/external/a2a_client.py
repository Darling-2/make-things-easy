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
    card 未声明 oauth2 不走 OAuth（显式传 oauth 参数也明确
    报错）；声明了却取不到 token/凭据缺失一律明确报错，
    **绝不降级匿名或静态 token 裸发**。authorizationCode 等
    其它 flow 不支持，声明了就明确报 unsupported，不假装。
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field

from agent_stack.gateways.external.agent_card import (
    A2A_PROTOCOL_VERSION, WELL_KNOWN_PATH)
from agent_stack.gateways.external.triggers import NormalizedRequest
from agent_stack.gateways.message.flows import a2a_subject

#: 响应体上限：card/任务结果都该是小 JSON，超了就是对面不对劲。
MAX_RESPONSE_BYTES = 1_000_000
#: SSE 流总字节/事件数上限：增量产出可以比同步响应大，但仍须有界，
#: 无界流等于让远端决定本进程的内存与时长。
MAX_STREAM_BYTES = 10_000_000
MAX_STREAM_EVENTS = 10_000
DEFAULT_TIMEOUT = 15.0
#: A2A 终态 state：出现即流应结束（final 标记缺失也不再等）。
_TERMINAL_STATES = frozenset({
    "completed", "failed", "canceled", "cancelled", "rejected",
    "input-required", "auth-required"})
_KILL_SWITCH = "AGENT_STACK_A2A_CLIENT"
#: OAuth client 凭据缺省环境变量名（调用方可点名覆盖）。
OAUTH_CLIENT_ID_ENV = "AGENT_STACK_A2A_OAUTH_CLIENT_ID"
OAUTH_CLIENT_SECRET_ENV = "AGENT_STACK_A2A_OAUTH_CLIENT_SECRET"
#: token 响应没给 expires_in 时的保守缓存秒数（不猜长命）。
_OAUTH_DEFAULT_TTL = 60.0
#: 私网/回环 push URL 的测试/本机部署开关；默认拒绝 SSRF 面。
PUSH_PRIVATE_URL_ENV = "AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS"
PUSH_PRIVATE_URL_ALIASES = (
    "AGENT_STACK_A2A_PUSH_ALLOW_PRIVATE",
    "AGENT_STACK_A2A_PUSH_URL_ALLOW_PRIVATE",
    "AGENT_STACK_A2A_ALLOW_LOCAL_PUSH_URLS",
)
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
#: 强制协议方言的测试/部署开关：auto（默认，按 card 协商）/v1/v0.2。
A2A_PROTOCOL_ENV = "AGENT_STACK_A2A_PROTOCOL"


class A2AClientError(Exception):
    """client 侧一切失败的统一形状：kind 机器可判，message 人可读。

    kind ∈ disabled / bad_url / http / timeout / network /
    bad_shape / rpc_error / unknown_skill / missing_token /
    unsupported / stream_ended / oauth（token 端点失败）

    events_received 只对流式路径有意义：失败前已成功解析的 SSE
    事件数（0 也如实写，不拿它冒充进度之外的东西）。
    """

    def __init__(self, kind: str, message: str, *, status: int = 0,
                 events_received: int = 0):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.events_received = events_received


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

    @property
    def completed(self) -> bool:
        return self.state == "completed"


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
    raw: dict = field(default_factory=dict, repr=False)


def _check_enabled() -> None:
    v = str(os.environ.get(_KILL_SWITCH, "")).strip().lower()
    if v in ("0", "off", "false", "no"):
        raise A2AClientError(
            "disabled", f"A2A client 已被 {_KILL_SWITCH}={v} 拉闸，拒绝联网")


#: 云元数据端点：任何来源声明指向它都拒绝（SSRF 硬线，用户配置
#: 的 base_url 也不例外——把凭据/请求发给元数据服务没有合法用途）。
_METADATA_HOSTS = frozenset({
    "169.254.169.254", "169.254.170.2", "fd00:ec2::254",
    "metadata.google.internal", "metadata.goog"})


def _host_of(parts) -> str:
    return (parts.hostname or "").strip().lower().rstrip(".")


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _push_private_allowed(env: dict | None = None) -> bool:
    values = os.environ if env is None else env
    names = (PUSH_PRIVATE_URL_ENV,) + PUSH_PRIVATE_URL_ALIASES
    return any(str(values.get(name, "")).strip().lower() in (
        "1", "true", "on", "yes", "y") for name in names)


def _is_blocked_push_host(host: str) -> bool:
    """字面 IP/本机名 SSRF 粗筛；不做 DNS 解析，避免离线测试发网络请求。"""
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(".localhost") \
            or lowered.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(addr.is_loopback or addr.is_private
                or addr.is_link_local or addr.is_multicast
                or addr.is_reserved or addr.is_unspecified)


def _validate_push_url(url: str, *, env: dict | None = None) -> str:
    normalized = _validate_url(url, "push_notification.url")
    parsed = urllib.parse.urlsplit(normalized)
    host = _host_of(parsed)
    if not _push_private_allowed(env) and _is_blocked_push_host(host):
        raise A2AClientError(
            "push_url_blocked",
            "push URL 指向回环/私网/链路本地地址；"
            "如确为本机测试，请设置 "
            "AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS=1")
    return url


def _origin(url: str) -> tuple[str, str, int]:
    parts = urllib.parse.urlsplit(str(url or ""))
    scheme = parts.scheme.lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, _host_of(parts), port


def _validate_url(url: str, what: str) -> str:
    url = str(url or "").strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise A2AClientError(
            "bad_url", f"{what} 不是合法 http/https URL：{url[:120]!r}")
    if parts.username or parts.password:
        raise A2AClientError(
            "bad_url", f"{what} 带 userinfo 凭据，拒绝（凭据走 token_env）")
    if _host_of(parts) in _METADATA_HOSTS:
        raise A2AClientError(
            "bad_url", f"{what} 指向云元数据端点，拒绝（SSRF 硬线）")
    return url


def _require_same_origin(url: str, reference_url: str, what: str) -> None:
    """card 自报端点必须与拉 card 的 origin 一致。

    card 是远端未清洗输入：它自报的 url/tokenUrl 若可指向任意
    origin，等于让远端决定我方 bearer token / OAuth client_secret
    发给谁（凭据重定向），也能借我方进程打私网（SSRF）。同 origin
    是硬线；跨 origin 部署须由用户改配置 card_url 指向新 origin
    重新拉卡，不由远端一句话搬走凭据。reference 为空（手工构造
    card、无拉取来源）时不做 origin 判定，凭据面另有 https 硬线。
    """
    if not reference_url:
        return
    if _origin(url) != _origin(reference_url):
        raise A2AClientError(
            "bad_url",
            f"{what} 与 card 来源不同 origin（{url[:120]!r} vs "
            f"{reference_url[:120]!r}），拒绝把凭据/请求发往远端"
            "自报的异地端点；跨 origin 请改配置 card_url 重新拉卡")
    # 同 origin 但私网：origin 本身是用户配置的 card_url，属显式
    # 本地/LAN 部署，放行；元数据已在 _validate_url 硬拒。


def _require_credential_transport(url: str, what: str) -> None:
    """带凭据（bearer/OAuth secret）的请求只走 https 或回环 http。"""
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme == "https" or _is_loopback_host(_host_of(parts)):
        return
    raise A2AClientError(
        "bad_url",
        f"{what} 是明文 http 且非回环地址，拒绝发送凭据"
        f"（{url[:120]!r}）；请改 https 或本机回环")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝跟随重定向：302 能把带 Authorization 的请求搬到异地
    origin（urllib 默认跟随且可能转发头）。A2A 端点应直接应答；
    真要搬家由用户改配置，不由远端响应决定凭据去向。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _urlopen(req, timeout: float):
    return urllib.request.build_opener(_NoRedirect).open(
        req, timeout=timeout)


def _auth_headers(token_env: str) -> dict:
    if not token_env:
        return {}
    token = os.environ.get(token_env, "")
    if not token:
        raise A2AClientError(
            "missing_token",
            f"鉴权环境变量 {token_env} 未设置，联网前拒绝（不裸奔发请求）")
    return {"Authorization": f"Bearer {token}"}


# --- OAuth2 client-credentials（第二十一批） -------------------------
# 缓存键 (token_url, client_id, scope)：secret 不进键、不进日志；
# 值 (token, valid_until_monotonic)。进程内缓存，重启即失效重取。
_OAUTH_CACHE: dict[tuple, tuple[str, float]] = {}
_OAUTH_LOCK = threading.Lock()


def clear_oauth_token_cache() -> None:
    """清掉进程内 OAuth token 缓存（凭据轮换/测试隔离用）。"""
    with _OAUTH_LOCK:
        _OAUTH_CACHE.clear()


def _oauth_requirement(card: "RemoteCard") -> dict | None:
    """card → clientCredentials 要求 {scheme, token_url, scopes}。

    未声明 oauth2 → None（不走 OAuth）。声明了但没有
    clientCredentials flow / 多个 oauth2 scheme 且 security
    没点名选哪个 → unsupported 明确报错，绝不降级匿名。
    scopes 取 security 要求里点名的；没点名则空（服务端默认），
    不擅自把 flow 声明的全部 scope 都要来。
    """
    oauth = {name: scheme for name, scheme
             in card.security_schemes.items()
             if isinstance(scheme, dict)
             and _text(scheme.get("type")).lower() == "oauth2"}
    if not oauth:
        return None
    chosen = ""
    scopes: list[str] = []
    for req in card.security:
        for name, req_scopes in req.items():
            if name in oauth:
                chosen, scopes = name, list(req_scopes)
                break
        if chosen:
            break
    if not chosen:
        if len(oauth) > 1:
            raise A2AClientError(
                "unsupported",
                f"card {card.name!r} 声明了多个 oauth2 scheme "
                f"{sorted(oauth)} 且 security 未点名，拒绝猜用哪个")
        chosen = next(iter(oauth))
    flows = oauth[chosen].get("flows")
    flow = flows.get("clientCredentials") if isinstance(flows, dict) else None
    if not isinstance(flow, dict) or not _text(flow.get("tokenUrl")):
        raise A2AClientError(
            "unsupported",
            f"card {card.name!r} 的 oauth2 scheme {chosen!r} 未声明 "
            "clientCredentials flow（tokenUrl），本 client 只支持 "
            "client-credentials，拒绝降级匿名发送")
    token_url = _validate_url(flow["tokenUrl"], "oauth tokenUrl")
    # client_secret 只发给与 card 来源同 origin 的 token 端点；
    # 无来源时至少与 card.url 同 origin（两者都是远端自报时，
    # https 硬线在发送前再挡明文外发）。
    _require_same_origin(
        token_url, card.source_url or card.url, "oauth tokenUrl")
    _require_credential_transport(token_url, "oauth tokenUrl")
    return {"scheme": chosen, "token_url": token_url, "scopes": scopes}


class _OAuthTokenProvider:
    """一个 (token_url, client, scope) 的 token 供给：缓存+刷新。

    get() 命中未过期缓存直接给；过期前（提前量 = min(30s,
    TTL 的 10%)）主动刷新，不等资源端 401。invalidate() 后
    下一次 get 强制重取（401 刷新路径）。取 token 失败抛
    kind=oauth，消息不含 secret/token。
    """

    def __init__(self, requirement: dict, *, client_id: str,
                 client_secret: str, timeout: float):
        self._token_url = requirement["token_url"]
        self._scope = " ".join(requirement["scopes"])
        self._client_id = client_id
        self._client_secret = client_secret
        self._timeout = timeout
        self._key = (self._token_url, client_id, self._scope)

    def get(self, *, force_refresh: bool = False) -> str:
        with _OAUTH_LOCK:
            cached = _OAUTH_CACHE.get(self._key)
            if (cached and not force_refresh
                    and time.monotonic() < cached[1]):
                return cached[0]
            token, ttl = self._fetch()
            margin = min(30.0, ttl * 0.1)
            _OAUTH_CACHE[self._key] = (
                token, time.monotonic() + max(ttl - margin, 0.0))
            return token

    def invalidate(self) -> None:
        with _OAUTH_LOCK:
            _OAUTH_CACHE.pop(self._key, None)

    def _fetch(self) -> tuple[str, float]:
        _check_enabled()
        form = {"grant_type": "client_credentials"}
        if self._scope:
            form["scope"] = self._scope
        # RFC 6749 §2.3.1：client_id/secret 先 form-urlencode 再
        # 用冒号拼进 HTTP Basic。secret 只进这个头，不进 body/日志。
        basic = base64.b64encode(
            f"{urllib.parse.quote_plus(self._client_id)}:"
            f"{urllib.parse.quote_plus(self._client_secret)}"
            .encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            self._token_url, method="POST",
            data=urllib.parse.urlencode(form).encode("utf-8"),
            headers={"Accept": "application/json",
                     "Content-Type": "application/x-www-form-urlencoded",
                     "Authorization": f"Basic {basic}"})
        try:
            _require_credential_transport(self._token_url,
                                          "oauth tokenUrl")
            with _urlopen(req, timeout=self._timeout) as resp:
                body = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise A2AClientError(
                "oauth",
                f"OAuth token 端点 {self._token_url} → HTTP {exc.code}"
                "（凭据/scope 不对或端点拒绝），拒绝降级匿名",
                status=exc.code) from exc
        except TimeoutError as exc:
            raise A2AClientError(
                "oauth",
                f"OAuth token 端点 {self._token_url} 超时"
                f"（{self._timeout}s），拒绝降级匿名") from exc
        except urllib.error.URLError as exc:
            raise A2AClientError(
                "oauth",
                f"OAuth token 端点 {self._token_url} 网络失败："
                f"{exc.reason}，拒绝降级匿名") from exc
        if len(body) > MAX_RESPONSE_BYTES:
            raise A2AClientError(
                "oauth", "OAuth token 响应超过大小上限，拒绝解析")
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise A2AClientError(
                "oauth", "OAuth token 响应不是合法 JSON") from exc
        if not isinstance(parsed, dict):
            raise A2AClientError("oauth", "OAuth token 响应不是 JSON 对象")
        token = parsed.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise A2AClientError(
                "oauth", "OAuth token 响应缺 access_token，拒绝匿名发送")
        token_type = _text(parsed.get("token_type"))
        if token_type and token_type.lower() != "bearer":
            raise A2AClientError(
                "oauth",
                f"OAuth token_type={token_type!r} 不是 Bearer，不支持")
        ttl = parsed.get("expires_in", _OAUTH_DEFAULT_TTL)
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) \
                or ttl <= 0:
            raise A2AClientError(
                "oauth", f"OAuth expires_in 非法：{ttl!r}，拒绝猜有效期")
        return token.strip(), float(ttl)


def _resolve_oauth(card: "RemoteCard", *, token_env: str,
                   oauth_client_id_env: str,
                   oauth_client_secret_env: str,
                   oauth_scope: str,
                   timeout: float) -> _OAuthTokenProvider | None:
    """决定这次请求走不走 OAuth。返回 provider 或 None（非 OAuth）。

    card 声明 oauth2 → 必须走：凭据环境变量缺失联网前拒绝，
    与静态 token_env 同时给 = 口径冲突明确报错。card 未声明
    → 不走；调用方却显式传了 oauth 参数同样明确报错，不静默
    忽略（配置写错了要当场知道）。
    """
    requirement = _oauth_requirement(card)
    explicit = bool(oauth_client_id_env or oauth_client_secret_env
                    or oauth_scope)
    if requirement is None:
        if explicit:
            raise A2AClientError(
                "unsupported",
                f"card {card.name!r} 未声明 oauth2 scheme，"
                "拒绝按 OAuth 参数发送（配置与 card 对不上）")
        return None
    if token_env:
        raise A2AClientError(
            "unsupported",
            f"card {card.name!r} 声明了 oauth2 client-credentials，"
            "与静态 token_env 同时给出是口径冲突，拒绝猜用哪个")
    if oauth_scope:
        requirement = {**requirement,
                       "scopes": oauth_scope.split()}
    id_env = oauth_client_id_env or OAUTH_CLIENT_ID_ENV
    secret_env = oauth_client_secret_env or OAUTH_CLIENT_SECRET_ENV
    client_id = os.environ.get(id_env, "")
    client_secret = os.environ.get(secret_env, "")
    missing = [name for name, value in
               ((id_env, client_id), (secret_env, client_secret))
               if not value]
    if missing:
        raise A2AClientError(
            "missing_token",
            f"card {card.name!r} 要求 OAuth2，但凭据环境变量 "
            f"{'、'.join(missing)} 未设置，联网前拒绝（不降级匿名）")
    return _OAuthTokenProvider(
        requirement, client_id=client_id,
        client_secret=client_secret, timeout=timeout)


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
        # socket.timeout 在 urllib 里以 URLError(reason=timeout) 形态出现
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


def _validate_capabilities(raw: dict) -> dict:
    caps_raw = raw.get("capabilities")
    capabilities: dict = {}
    if caps_raw is not None:
        if not isinstance(caps_raw, dict):
            raise A2AClientError("bad_shape", "card.capabilities 必须是对象")
        for k, v in caps_raw.items():
            if not isinstance(v, bool):
                raise A2AClientError(
                    "bad_shape", f"card.capabilities.{k} 必须是布尔值")
            capabilities[str(k)] = v
    return capabilities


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
        _require_same_origin(token_url, reference_url, "oauth tokenUrl")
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


def _protocol_dialect(card: RemoteCard) -> str:
    """返回 v1 / v0.2；显式环境开关优先，否则按 card 版本/接口协商。"""
    forced = os.environ.get(A2A_PROTOCOL_ENV, "").strip().lower()
    if forced in {"v1", "1", "1.0", "1.0.1", "new", "pascal"}:
        return "v1"
    if forced in {"v0.2", "0.2", "legacy", "slash"}:
        return "v0.2"
    version = str(card.protocol_version or "")
    if version.startswith("1."):
        return "v1"
    for interface in card.supported_interfaces:
        if str(interface.get("protocolVersion", "")).startswith("1."):
            return "v1"
    return "v0.2"


def _rpc_method(card: RemoteCard, method: str) -> str:
    if _protocol_dialect(card) != "v1":
        return method
    return _V1_RPC_METHODS.get(method, method)


def _rpc_headers(card: RemoteCard) -> dict:
    if _protocol_dialect(card) != "v1":
        return {}
    version = card.protocol_version or A2A_PROTOCOL_VERSION
    return {"A2A-Version": version}


def _rpc(card: RemoteCard, method: str, params: dict, *,
         timeout: float, token_env: str,
         oauth_client_id_env: str = "",
         oauth_client_secret_env: str = "",
         oauth_scope: str = "") -> dict:
    if not card.url:
        raise A2AClientError(
            "bad_shape",
            f"card {card.name!r} 没声明 url 端点，只能发现不能发任务")
    _validate_url(card.url, "card.url")
    _require_same_origin(card.url, card.source_url, "card.url")
    if token_env:
        _require_credential_transport(card.url, "card.url")
    provider = _resolve_oauth(
        card, token_env=token_env,
        oauth_client_id_env=oauth_client_id_env,
        oauth_client_secret_env=oauth_client_secret_env,
        oauth_scope=oauth_scope, timeout=timeout)
    rpc_id = uuid.uuid4().hex
    wire_method = _rpc_method(card, method)
    resp = _request_json(
        card.url, method="POST", timeout=timeout, token_env=token_env,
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
    out = []
    if isinstance(parts, list):
        for p in parts:
            if isinstance(p, dict) and _text(p.get("text")):
                # kind 缺失也认（旧实现），kind 明确非 text 的不冒充文本
                if p.get("kind") in (None, "text"):
                    out.append(str(p["text"]))
    return out


def _normalize_result(card: RemoteCard, result: dict, *,
                      skill_id: str = "", message_id: str = "") -> A2AResult:
    """Task 或 Message 形状 → A2AResult。认不出形状当场报错。"""
    kind = _text(result.get("kind"))
    if kind == "message" or ("parts" in result and "status" not in result):
        return A2AResult(
            card_name=card.name, task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")),
            state="completed",  # 同步 Message 回复即终态（A2A 语义）
            text="\n".join(_parts_text(result.get("parts"))),
            skill_id=skill_id,
            message_id=_text(result.get("messageId")) or message_id)
    status = result.get("status")
    if not isinstance(status, dict) or not _text(status.get("state")):
        raise A2AClientError(
            "bad_shape", f"{card.name} 任务结果缺 status.state，拒绝猜状态")
    texts: list[str] = []
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list):
        for a in artifacts:
            if isinstance(a, dict):
                texts.extend(_parts_text(a.get("parts")))
    if not texts:
        msg = status.get("message")
        if isinstance(msg, dict):
            texts.extend(_parts_text(msg.get("parts")))
    if not texts:
        history = result.get("history")
        if isinstance(history, list):
            for h in reversed(history):
                if isinstance(h, dict) and h.get("role") == "agent":
                    texts.extend(_parts_text(h.get("parts")))
                    if texts:
                        break
    return A2AResult(
        card_name=card.name, task_id=_text(result.get("id")),
        context_id=_text(result.get("contextId")),
        state=_text(status["state"]), text="\n".join(texts),
        skill_id=skill_id, message_id=message_id)


def _message_params(card: RemoteCard, text: str,
                    skill_id: str) -> tuple[dict, str]:
    """发送前校验 + message 参数。同步/流式同一口径，联网前拒绝。"""
    text = str(text or "").strip()
    if not text:
        raise A2AClientError("bad_shape", "任务文本为空，拒绝发送")
    if skill_id and not card.has_skill(skill_id):
        raise A2AClientError(
            "unknown_skill",
            f"card {card.name!r} 未声明 skill {skill_id!r}"
            f"（声明了：{card.skill_ids() or '无'}），联网前拒绝")
    message_id = uuid.uuid4().hex
    params: dict = {"message": {
        "role": "user", "messageId": message_id,
        "parts": [{"kind": "text", "text": text}],
    }}
    if skill_id:
        params["metadata"] = {"skillId": skill_id}
    if _protocol_dialect(card) == "v1":
        # v1.0 文本 part 用 type；保留 kind 仅为旧服务端兼容。
        params["message"]["parts"][0]["type"] = "text"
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
    # 凭据缺失先于 URL 私网策略报错：两者都是联网前拒绝，但旧调用方
    # 依赖 missing_token 的具体错误类别。
    credential, _env_name, schemes = _push_credential(
        push_notification, authentication)

    url = _validate_push_url(
        _text(push_notification.get("url")),
        env=push_notification.get("_env")
        if isinstance(push_notification.get("_env"), dict) else None)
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
        # 旧形状：token 仍放在顶层，兼容 v0.2 服务端。
        config["token"] = credential
    return config


def send_task(card: RemoteCard, text: str, *, skill_id: str = "",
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
    params, message_id = _message_params(card, text, skill_id)
    push_config = None
    if push_notification is not None:
        auth = push_notification.get("authentication")
        has_credential = bool(
            _text(push_notification.get("token_env"))
            or _text(push_notification.get("credentials"))
            or (isinstance(auth, dict) and (
                auth.get("credentials") or auth.get("credentials_env")
                or auth.get("token") or auth.get("token_env"))))
        if has_credential:
            # push 凭据会随请求发给远端，同样只走 https/回环。
            _require_credential_transport(card.url, "card.url（push token）")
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
        except OSError:  # noqa: swallow（发送归属账本写失败：任务已发出，网关可走显式白名单兜底）
            # 归属账本写失败不影响已成功发出的任务；网关仍可通过显式
            # 白名单/环境变量配置承接回调。
            pass
    return normalized


def _stream_event(card: RemoteCard, result: dict) -> A2AStreamEvent:
    """一条 SSE result → A2AStreamEvent。认不出形状当场报错。"""
    kind = _text(result.get("kind"))
    if kind == "artifact-update":
        artifact = result.get("artifact")
        if not isinstance(artifact, dict):
            raise A2AClientError(
                "bad_shape", f"{card.name} artifact-update 缺 artifact 对象")
        return A2AStreamEvent(
            kind="artifact", task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")),
            text="".join(_parts_text(artifact.get("parts"))),
            artifact_id=_text(artifact.get("artifactId")),
            append=result.get("append") is True, raw=result)
    if kind == "status-update":
        status = result.get("status")
        if not isinstance(status, dict) or not _text(status.get("state")):
            raise A2AClientError(
                "bad_shape",
                f"{card.name} status-update 缺 status.state，拒绝猜状态")
        state = _text(status["state"])
        msg = status.get("message")
        return A2AStreamEvent(
            kind="status", task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")), state=state,
            text="\n".join(_parts_text(msg.get("parts")))
            if isinstance(msg, dict) else "",
            final=result.get("final") is True
            or state in _TERMINAL_STATES, raw=result)
    if kind == "message" or ("parts" in result and "status" not in result):
        return A2AStreamEvent(
            kind="message", task_id=_text(result.get("taskId")),
            context_id=_text(result.get("contextId")), state="completed",
            text="\n".join(_parts_text(result.get("parts"))),
            final=True, raw=result)
    if kind in ("task", "") and isinstance(result.get("status"), dict):
        snap = _normalize_result(card, result)
        return A2AStreamEvent(
            kind="task", task_id=snap.task_id,
            context_id=snap.context_id, state=snap.state, text=snap.text,
            final=snap.state in _TERMINAL_STATES, raw=result)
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
        card.url, method="POST",
        headers={"Accept": "text/event-stream",
                 "Content-Type": "application/json", **auth},
        data=body_bytes)
    return _urlopen(req, timeout=timeout)


def _open_stream_response(card: RemoteCard, provider, token_env: str,
                          body_bytes: bytes, timeout: float):
    try:
        try:
            resp = _stream_connect(card, provider, token_env, body_bytes,
                                   timeout)
        except urllib.error.HTTPError as exc:
            # OAuth token 被资源端拒（401）且还没收任何事件：
            # 失效缓存、刷新一次、重连一次。流中途的 401 不存在
            # （连接已建立），所以这里重试不会重复派发已开始的流。
            if provider is None or exc.code != 401:
                raise
            provider.invalidate()
            resp = _stream_connect(card, provider, token_env, body_bytes,
                                   timeout, force_refresh=True)
    except urllib.error.HTTPError as exc:
        raise A2AClientError(
            "http", f"POST {card.url} → HTTP {exc.code}（已收 0 个事件）",
            status=exc.code) from exc
    except TimeoutError as exc:
        raise A2AClientError(
            "timeout",
            f"POST {card.url} 连接超时（{timeout}s，已收 0 个事件）") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise A2AClientError(
                "timeout",
                f"POST {card.url} 连接超时（{timeout}s，已收 0 个事件）"
            ) from exc
        raise A2AClientError(
            "network",
            f"POST {card.url} 网络失败：{exc.reason}（已收 0 个事件）"
        ) from exc
    return resp


def _ensure_event_stream(card: RemoteCard, resp) -> None:
    ctype = str(resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" not in ctype:
        # 对面回了普通 JSON：可能是 RPC error，也可能是不支持
        # 流式却回了同步结果。error 如实报，其余明确拒绝——
        # 拿同步响应冒充流式等于假装增量发生过。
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
    elif event.kind == "task":
        for a in event.raw.get("artifacts") or []:
            if isinstance(a, dict):
                artifacts[_text(a.get("artifactId"))
                          or f"#{len(artifacts)}"] = "".join(
                    _parts_text(a.get("parts")))
        acc["status_text"] = acc["status_text"] or event.text
    elif event.text:
        acc["status_text"] = event.text


def _consume_sse_stream(card: RemoteCard, resp, *, timeout: float,
                        on_event, skill_id: str,
                        message_id: str) -> A2AResult:
    events = 0
    total_bytes = 0
    acc = {"task_id": "", "context_id": "", "state": "",
           "artifacts": {}, "status_text": ""}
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
                        skill_id=skill_id, message_id=message_id)
                continue
            if text_line.startswith(":"):
                continue  # SSE 注释/心跳
            field_name, _, value = text_line.partition(":")
            if field_name == "data":
                data_lines.append(value[1:] if value.startswith(" ")
                                  else value)
            # event:/id:/retry: 与未知字段按 SSE 规范忽略，不猜语义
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
    if not card.url:
        raise A2AClientError(
            "bad_shape",
            f"card {card.name!r} 没声明 url 端点，只能发现不能发任务")
    if timeout <= 0:
        raise A2AClientError("bad_url", f"timeout 必须为正数：{timeout}")
    _validate_url(card.url, "card.url")
    _require_same_origin(card.url, card.source_url, "card.url")
    if token_env:
        _require_credential_transport(card.url, "card.url")
    params, message_id = _message_params(card, text, skill_id)
    provider = _resolve_oauth(
        card, token_env=token_env,
        oauth_client_id_env=oauth_client_id_env,
        oauth_client_secret_env=oauth_client_secret_env,
        oauth_scope=oauth_scope, timeout=timeout)
    payload = {"jsonrpc": "2.0", "id": uuid.uuid4().hex,
               "method": "message/stream", "params": params}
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
           "fetch_card", "validate_card", "send_task", "send_task_stream",
           "get_task", "result_to_intake", "dispatch_result",
           "clear_oauth_token_cache", "A2A_PROTOCOL_ENV",
           "PUSH_PRIVATE_URL_ENV", "A2A_PROTOCOL_VERSION",
           "_push_config", "_validate_push_url", "_protocol_dialect",
           "_rpc_method", "_rpc_headers",
           "OAUTH_CLIENT_ID_ENV", "OAUTH_CLIENT_SECRET_ENV",
           "MAX_RESPONSE_BYTES", "MAX_STREAM_BYTES", "MAX_STREAM_EVENTS",
           "DEFAULT_TIMEOUT"]
