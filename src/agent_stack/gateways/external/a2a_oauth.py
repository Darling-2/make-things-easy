"""a2a_oauth —— A2A OAuth2 client-credentials（a2a_client 拆出）。

card 的 securitySchemes 声明 oauth2 + clientCredentials flow 时
按 tokenUrl 取 token：client_id/secret 只从环境变量读，进程内
缓存到过期前刷新，401 时失效缓存刷新一次重试（重试在
a2a_client 传输层）。声明了却取不到 token/凭据缺失一律明确
报错，绝不降级匿名或静态 token 裸发；tokenUrl 同 origin 纪律
在 a2a_guard._require_token_origin。

客户端认证方式支持 RFC 6749 的 ``client_secret_basic`` 与
``client_secret_post``：RFC 8414 Authorization Server Metadata
可声明 token 端点支持的方法；元数据缺失/404 时保持默认 basic，
显式环境变量可强制指定。元数据畸形、issuer/token_endpoint 矛盾、
显式方法未被元数据支持时 fail-closed，不静默换方法。
a2a_client 原样再导出。
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from agent_stack.gateways.external.a2a_card import RemoteCard, _text  # noqa: F401  RemoteCard 仅类型标注
from agent_stack.gateways.external.a2a_guard import (
    MAX_RESPONSE_BYTES,
    A2AClientError,
    _check_enabled,
    _origin,
    _require_credential_transport,
    _require_token_origin,
    _urlopen,
    _validate_url,
)

#: OAuth client 凭据缺省环境变量名（调用方可点名覆盖）。
OAUTH_CLIENT_ID_ENV = "AGENT_STACK_A2A_OAUTH_CLIENT_ID"
OAUTH_CLIENT_SECRET_ENV = "AGENT_STACK_A2A_OAUTH_CLIENT_SECRET"
#: 显式强制 token 端点客户端认证方式：basic/post。
OAUTH_TOKEN_AUTH_METHOD_ENV = "AGENT_STACK_A2A_OAUTH_TOKEN_AUTH_METHOD"
#: RFC 6749 §2.3.1 / RFC 8414 §2 的两种 client_secret 认证方式。
OAUTH_AUTH_METHOD_BASIC = "client_secret_basic"
OAUTH_AUTH_METHOD_POST = "client_secret_post"
#: token 响应没给 expires_in 时的保守缓存秒数（不猜长命）。
_OAUTH_DEFAULT_TTL = 60.0

#: RFC 8414 metadata 路径插入时，从常见 token URL 反推 issuer path 的
#: 已知后缀；只用于在 token origin 内尝试标准 metadata 位置。
_OAUTH_ISSUER_PATH_SUFFIXES = (
    "/protocol/openid-connect/token",
    "/oauth/token",
    "/token",
)


# --- OAuth2 client-credentials（第二十一批） -------------------------
# 缓存键 (token_url, client_id, scope)：secret 不进键、不进日志；
# 值 (token, valid_until_monotonic)。进程内缓存，重启即失效重取。
_OAUTH_CACHE: dict[tuple, tuple[str, float]] = {}
#: token URL → RFC 8414 metadata（不含 client secret）。
_OAUTH_METADATA_CACHE: dict[str, dict] = {}
_OAUTH_LOCK = threading.RLock()


def clear_oauth_token_cache() -> None:
    """清掉进程内 OAuth token/metadata 缓存（凭据轮换/测试隔离用）。"""
    with _OAUTH_LOCK:
        _OAUTH_CACHE.clear()
        _OAUTH_METADATA_CACHE.clear()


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
    source_url = card.source_url or card.url
    # client_secret 只发给与 card 来源同 origin 的 token 端点，
    # 或用户显式 allowlist 列名的 https IdP origin；无来源时至少
    # 与 card.url 同 origin（两者都是远端自报时，https 硬线在
    # 发送前再挡明文外发）。
    _require_token_origin(
        token_url, source_url, "oauth tokenUrl")
    _require_credential_transport(token_url, "oauth tokenUrl")
    return {"scheme": chosen, "token_url": token_url, "scopes": scopes,
            "source_url": source_url}


def _token_auth_method_from_env(env: dict | None = None) -> str:
    """读取显式认证方式；空值表示按 metadata/默认规则选择。"""
    values = os.environ if env is None else env
    raw = str(values.get(OAUTH_TOKEN_AUTH_METHOD_ENV, "") or "").strip().lower()
    if not raw:
        return ""
    if raw == "basic":
        return OAUTH_AUTH_METHOD_BASIC
    if raw == "post":
        return OAUTH_AUTH_METHOD_POST
    raise A2AClientError(
        "oauth",
        f"{OAUTH_TOKEN_AUTH_METHOD_ENV} 只接受 basic 或 post；"
        f"收到 {raw!r}，拒绝猜认证方式")


def _oauth_metadata_candidates(token_url: str) -> list[tuple[str, str]]:
    """按 RFC 8414 生成 root/path-inserted metadata URL 与期望 issuer。

    我们只有 card 声明的 token endpoint，没有显式 issuer；先试 origin
    根的标准位置，再用常见 token URL 后缀反推 issuer path（例如 Keycloak
    ``/realms/{realm}/protocol/openid-connect/token`` → ``/realms/{realm}``）。
    所有候选都仍受 token origin allowlist 与传输硬线约束。
    """
    scheme, host, port = _origin(token_url)
    origin = f"{scheme}://{host}"
    if port not in (80, 443):
        origin += f":{port}"
    path = urllib.parse.urlsplit(token_url).path.rstrip("/") or "/"
    issuer_path = path
    for suffix in _OAUTH_ISSUER_PATH_SUFFIXES:
        if path.endswith(suffix):
            issuer_path = path[:-len(suffix)]
            break
    if issuer_path in ("", "/"):
        issuer_path = ""
    candidates = [(
        origin + "/.well-known/oauth-authorization-server", origin)]
    if issuer_path:
        candidates.append((
            origin + "/.well-known/oauth-authorization-server" + issuer_path,
            origin + issuer_path))
    return candidates


def _validate_oauth_metadata(metadata: dict, *, expected_issuer: str,
                             token_url: str, source_url: str) -> dict:
    """校验 RFC 8414 metadata 的 issuer/token endpoint/认证方法字段。

    不接受“看起来可用”但 issuer 矛盾、token endpoint 被远端改到别处、
    或方法列表形状非法的文档；调用方据此 fail-closed。
    """
    issuer = metadata.get("issuer")
    if not isinstance(issuer, str) or not issuer:
        raise A2AClientError(
            "oauth", "OAuth authorization-server metadata 缺合法 issuer")
    issuer = _validate_url(issuer, "oauth metadata issuer")
    _require_token_origin(issuer, source_url, "oauth metadata issuer")
    _require_credential_transport(issuer, "oauth metadata issuer")
    if issuer != expected_issuer:
        raise A2AClientError(
            "oauth",
            "OAuth authorization-server metadata issuer 与发现 URL 推导的 "
            "issuer 不一致，拒绝使用该 metadata")

    methods = metadata.get("token_endpoint_auth_methods_supported")
    if methods is not None:
        if (not isinstance(methods, list)
                or not all(isinstance(item, str) and item.strip()
                           for item in methods)):
            raise A2AClientError(
                "oauth",
                "OAuth metadata token_endpoint_auth_methods_supported "
                "不是非空字符串数组，拒绝猜认证方式")

    endpoint = metadata.get("token_endpoint")
    if endpoint is not None:
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise A2AClientError(
                "oauth", "OAuth metadata token_endpoint 不是合法 URL")
        endpoint = _validate_url(endpoint, "oauth metadata token_endpoint")
        _require_token_origin(
            endpoint, source_url, "oauth metadata token_endpoint")
        _require_credential_transport(
            endpoint, "oauth metadata token_endpoint")
        # metadata 是远端自报输入；即使同 origin，也不静默把凭据请求换到
        # 另一条 token 路径。需要换端点时由调用方显式更新 card。
        if endpoint != token_url:
            raise A2AClientError(
                "oauth",
                "OAuth metadata token_endpoint 与 card 声明的 tokenUrl "
                "不一致，拒绝自动切换凭据端点；请对齐 card 或显式配置")
    return {"issuer": issuer, "token_endpoint": endpoint or token_url,
            "methods": methods}


def _fetch_oauth_metadata(token_url: str, *, source_url: str,
                          timeout: float) -> dict | None:
    """发现并校验 RFC 8414 metadata；全部候选 404 时返回 None。

    其他 HTTP 状态、超时、网络错误、超大响应、坏 JSON 均明确 oauth 失败；
    metadata 请求不带 client_secret/Authorization，也不跟随重定向。
    """
    with _OAUTH_LOCK:
        cached = _OAUTH_METADATA_CACHE.get(token_url)
    if cached is not None:
        return cached

    for metadata_url, expected_issuer in _oauth_metadata_candidates(
            token_url):
        _validate_url(metadata_url, "oauth authorization-server metadata")
        _require_token_origin(
            metadata_url, source_url,
            "oauth authorization-server metadata")
        _require_credential_transport(
            metadata_url, "oauth authorization-server metadata")
        req = urllib.request.Request(
            metadata_url, method="GET",
            headers={"Accept": "application/json"})
        try:
            with _urlopen(req, timeout=timeout) as resp:
                body = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            raise A2AClientError(
                "oauth",
                f"OAuth authorization-server metadata {metadata_url} → "
                f"HTTP {exc.code}，拒绝猜认证方式",
                status=exc.code) from exc
        except TimeoutError as exc:
            raise A2AClientError(
                "oauth",
                f"OAuth authorization-server metadata {metadata_url} 超时"
                f"（{timeout}s），拒绝猜认证方式") from exc
        except urllib.error.URLError as exc:
            raise A2AClientError(
                "oauth",
                f"OAuth authorization-server metadata {metadata_url} "
                f"网络失败：{exc.reason}，拒绝猜认证方式") from exc
        if len(body) > MAX_RESPONSE_BYTES:
            raise A2AClientError(
                "oauth", "OAuth authorization-server metadata 响应超过"
                "大小上限，拒绝解析")
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise A2AClientError(
                "oauth", "OAuth authorization-server metadata 不是合法 JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise A2AClientError(
                "oauth", "OAuth authorization-server metadata 不是 JSON 对象")
        normalized = _validate_oauth_metadata(
            parsed, expected_issuer=expected_issuer,
            token_url=token_url, source_url=source_url)
        with _OAUTH_LOCK:
            _OAUTH_METADATA_CACHE[token_url] = normalized
        return normalized
    return None


def _select_token_auth_method(*, metadata: dict | None,
                             explicit: str) -> str:
    """选择 basic/post。

    显式 env 优先，但 metadata 给出方法数组且不支持显式方法时 fail-closed；
    metadata 缺失或未声明方法时按 RFC 8414 默认 basic。metadata 只声明
    post 时选 post；basic 与 post 同时声明时保持既有 basic 默认，避免
    无配置时静默改变真实 IdP 的认证行为。
    """
    if explicit:
        methods = metadata.get("methods") if metadata else None
        if methods is not None and explicit not in methods:
            raise A2AClientError(
                "oauth",
                f"显式指定的 OAuth token 认证方式 {explicit} 未被 IdP "
                "metadata 声明支持，拒绝静默更换")
        return explicit
    if metadata is None:
        return OAUTH_AUTH_METHOD_BASIC
    methods = metadata.get("methods")
    if methods is None:
        return OAUTH_AUTH_METHOD_BASIC
    if (OAUTH_AUTH_METHOD_POST in methods
            and OAUTH_AUTH_METHOD_BASIC not in methods):
        return OAUTH_AUTH_METHOD_POST
    if OAUTH_AUTH_METHOD_BASIC in methods:
        return OAUTH_AUTH_METHOD_BASIC
    if OAUTH_AUTH_METHOD_POST in methods:
        return OAUTH_AUTH_METHOD_POST
    raise A2AClientError(
        "oauth",
        "IdP metadata 未声明 client_secret_basic 或 client_secret_post，"
        "本 client 无法完成 client 认证；不静默改用其他认证方式")


class _OAuthTokenProvider:
    """一个 (token_url, client, scope) 的 token 供给：缓存+刷新。

    get() 命中未过期缓存直接给；过期前（提前量 = min(30s,
    TTL 的 10%)）主动刷新，不等资源端 401。invalidate() 后
    下一次 get 强制重取（401 刷新路径）。取 token 失败抛
    kind=oauth，消息不含 secret/token。
    """

    def __init__(self, requirement: dict, *, client_id: str,
                 client_secret: str, timeout: float,
                 auth_method_override: str = ""):
        self._token_url = requirement["token_url"]
        self._scope = " ".join(requirement["scopes"])
        self._source_url = requirement.get("source_url", "")
        self._client_id = client_id
        self._client_secret = client_secret
        self._timeout = timeout
        self._auth_method_override = auth_method_override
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
        metadata = _fetch_oauth_metadata(
            self._token_url, source_url=self._source_url,
            timeout=self._timeout)
        auth_method = _select_token_auth_method(
            metadata=metadata, explicit=self._auth_method_override)
        form = {"grant_type": "client_credentials"}
        if self._scope:
            form["scope"] = self._scope
        headers = {"Accept": "application/json",
                   "Content-Type": "application/x-www-form-urlencoded"}
        if auth_method == OAUTH_AUTH_METHOD_POST:
            # RFC 6749 §2.3.1：post 方式把 client_id/secret 放入 form body，
            # 不发送 Authorization 头；secret 不进日志/错误消息/缓存键。
            form["client_id"] = self._client_id
            form["client_secret"] = self._client_secret
        else:
            # RFC 6749 §2.3.1：basic 方式先 form-urlencode 再用冒号拼进
            # HTTP Basic。secret 只进这个头，不进 body/日志。
            basic = base64.b64encode(
                f"{urllib.parse.quote_plus(self._client_id)}:"
                f"{urllib.parse.quote_plus(self._client_secret)}"
                .encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {basic}"
        req = urllib.request.Request(
            self._token_url, method="POST",
            data=urllib.parse.urlencode(form).encode("utf-8"),
            headers=headers)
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
    auth_method_override = _token_auth_method_from_env()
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
        client_secret=client_secret, timeout=timeout,
        auth_method_override=auth_method_override)


