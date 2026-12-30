"""a2a_oauth —— A2A OAuth2 client-credentials（a2a_client 拆出）。

card 的 securitySchemes 声明 oauth2 + clientCredentials flow 时
按 tokenUrl 取 token：client_id/secret 只从环境变量读，进程内
缓存到过期前刷新，401 时失效缓存刷新一次重试（重试在
a2a_client 传输层）。声明了却取不到 token/凭据缺失一律明确
报错，绝不降级匿名或静态 token 裸发；tokenUrl 同 origin 纪律
在 a2a_guard._require_token_origin。a2a_client 原样再导出。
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
    _require_credential_transport,
    _require_token_origin,
    _urlopen,
    _validate_url,
)

#: OAuth client 凭据缺省环境变量名（调用方可点名覆盖）。
OAUTH_CLIENT_ID_ENV = "AGENT_STACK_A2A_OAUTH_CLIENT_ID"
OAUTH_CLIENT_SECRET_ENV = "AGENT_STACK_A2A_OAUTH_CLIENT_SECRET"
#: token 响应没给 expires_in 时的保守缓存秒数（不猜长命）。
_OAUTH_DEFAULT_TTL = 60.0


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
    # client_secret 只发给与 card 来源同 origin 的 token 端点，
    # 或用户显式 allowlist 列名的 https IdP origin；无来源时至少
    # 与 card.url 同 origin（两者都是远端自报时，https 硬线在
    # 发送前再挡明文外发）。
    _require_token_origin(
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


