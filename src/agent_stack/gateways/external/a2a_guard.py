"""a2a_guard —— A2A client 的错误类型与 URL/传输守卫（纯 stdlib）。

从 a2a_client 拆出的基础层：统一错误形状 A2AClientError、SSRF/凭据
重定向硬线（_validate_url / _require_same_origin /
_require_token_origin / _require_credential_transport /
_validate_push_url）以及不跟随重定向的 _urlopen。a2a_client 原样
re-export 这些名字，既有调用方与测试不受影响。

OAuth tokenUrl 异 origin（真实 IdP 独立域名，如 Keycloak）默认拒绝；
只有用户显式把该 origin 列入
``AGENT_STACK_A2A_OAUTH_TOKEN_ORIGIN_ALLOWLIST``（逗号/空白分隔的
origin 列表，如 ``https://idp.example.com``，只写 origin 不写路径）
才放行，且仍须 https（回环 http 除外，供本机联调）。与私网 push
URL 放宽同先例：安全放宽走显式环境变量，不由远端 card 自报决定
凭据去向；未列名的 origin 永远收不到 client_secret。
"""
from __future__ import annotations

import ipaddress
import os
import urllib.parse
import urllib.request

#: 响应体上限：card/任务结果/token 响应都该是小 JSON，超了就是
#: 对面不对劲。a2a_client/a2a_oauth 共用，定义在基础层防循环。
MAX_RESPONSE_BYTES = 1_000_000

#: 私网/回环 push URL 的测试/本机部署开关；默认拒绝 SSRF 面。
PUSH_PRIVATE_URL_ENV = "AGENT_STACK_A2A_ALLOW_PRIVATE_PUSH_URLS"
PUSH_PRIVATE_URL_ALIASES = (
    "AGENT_STACK_A2A_PUSH_ALLOW_PRIVATE",
    "AGENT_STACK_A2A_PUSH_URL_ALLOW_PRIVATE",
    "AGENT_STACK_A2A_ALLOW_LOCAL_PUSH_URLS",
)

#: OAuth tokenUrl 异 origin allowlist（显式配置才放宽，默认空=只认
#: 同 origin）。值是逗号/空白分隔的 origin 列表，只接受
#: scheme://host[:port] 形状（无路径/查询/userinfo、无通配符）；
#: 条目形状非法 = fail-closed 报错，不静默忽略拼错的放行意图。
OAUTH_TOKEN_ORIGIN_ALLOWLIST_ENV = \
    "AGENT_STACK_A2A_OAUTH_TOKEN_ORIGIN_ALLOWLIST"

#: 云元数据端点：任何来源声明指向它都拒绝（SSRF 硬线，用户配置
#: 的 base_url 也不例外——把凭据/请求发给元数据服务没有合法用途）。
_METADATA_HOSTS = frozenset({
    "169.254.169.254", "169.254.170.2", "fd00:ec2::254",
    "metadata.google.internal", "metadata.goog"})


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
    addr = _canonical_ip(host) or _loose_ipv4(host)
    if addr is None:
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


def _loose_ipv4(host: str):
    """inet_aton 宽松形 IPv4：2130706433 / 0x7f000001 / 0177.0.0.1 /
    127.1 都解析为 127.0.0.1，字面量 ip_address 判定全漏。"""
    import re
    import socket
    if not re.fullmatch(r"[0-9a-fx.]+", host or ""):
        return None
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except (OSError, ValueError):  # noqa: swallow（inet_aton 解析不了即非宽松形 IPv4，交后续主机名判定）
        return None


def _canonical_ip(host: str):
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:  # noqa: swallow（非 IP 字面量返回 None，交后续主机名/解析判定）
        return None
    mapped = getattr(addr, "ipv4_mapped", None)
    return mapped or addr


def _validate_url(url: str, what: str) -> str:
    url = str(url or "").strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise A2AClientError(
            "bad_url", f"{what} 不是合法 http/https URL：{url[:120]!r}")
    if parts.username or parts.password:
        raise A2AClientError(
            "bad_url", f"{what} 带 userinfo 凭据，拒绝（凭据走 token_env）")
    host = _host_of(parts)
    # 非常规 IP 编码一律拒绝：解析器之间口径不一（urllib/系统
    # resolver/代理各认各的），是 SSRF 硬线的经典绕过面。
    loose = _loose_ipv4(host)
    if loose is not None and _canonical_ip(host) is None:
        raise A2AClientError(
            "bad_url",
            f"{what} 主机是非常规 IP 编码（{host!r} → {loose}），拒绝")
    canon = _canonical_ip(host)
    if host in _METADATA_HOSTS or (
            canon is not None and str(canon) in _METADATA_HOSTS):
        raise A2AClientError(
            "bad_url", f"{what} 指向云元数据端点，拒绝（SSRF 硬线）")
    # query/fragment 凭据：会进日志/账本/错误回显，拒绝。
    for key, _val in urllib.parse.parse_qsl(
            parts.query + "&" + parts.fragment):
        if key.lower() in ("token", "api_key", "apikey", "secret",
                           "password", "auth", "access_token",
                           "signature", "sig", "key"):
            raise A2AClientError(
                "bad_url",
                f"{what} 在 query/fragment 带凭据参数 {key!r}，拒绝"
                "（凭据走 Authorization 头）")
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


def _parse_origin_allowlist(raw: str) -> set[tuple[str, str, int]]:
    """allowlist 文本 → origin 三元组集合；条目非法 fail-closed。

    只认 origin 形状：https（或回环 http）://host[:port]，路径至多
    一个 "/"，无 userinfo/查询/片段/通配符。http 非回环条目直接
    拒绝——列了名也不许明文发 client_secret。
    """
    origins: set[tuple[str, str, int]] = set()
    for entry in raw.replace(",", " ").split():
        parts = urllib.parse.urlsplit(entry)
        host = _host_of(parts)
        try:
            port = parts.port
        except ValueError:  # noqa: swallow（端口解析失败丢弃具体值，-1 哨兵使该 origin 条目被拒）
            port = -1
        bad = (
            parts.scheme not in ("http", "https") or not host
            or "*" in host or parts.username or parts.password
            or parts.path not in ("", "/") or parts.query
            or parts.fragment or port == -1
            or (parts.scheme == "http" and not _is_loopback_host(host))
            or host in _METADATA_HOSTS)
        if bad:
            raise A2AClientError(
                "bad_url",
                f"{OAUTH_TOKEN_ORIGIN_ALLOWLIST_ENV} 条目非法："
                f"{entry[:120]!r}（只接受 https://host[:port] origin，"
                "回环可 http；不写路径/通配符），拒绝按放宽口径发送凭据")
        origins.add(_origin(entry))
    return origins


def _token_origin_allowlist(env: dict | None = None) -> set:
    values = os.environ if env is None else env
    raw = str(values.get(OAUTH_TOKEN_ORIGIN_ALLOWLIST_ENV, "") or "")
    return _parse_origin_allowlist(raw) if raw.strip() else set()


def _require_token_origin(url: str, reference_url: str, what: str,
                          *, env: dict | None = None) -> None:
    """OAuth tokenUrl 的 origin 硬线：同 origin，或显式 allowlist。

    默认与 _require_same_origin 一致（异 origin 拒绝，凭据不发往
    远端自报的异地端点）。放宽只有一条路：用户把 token origin
    显式列入 AGENT_STACK_A2A_OAUTH_TOKEN_ORIGIN_ALLOWLIST，且该
    origin 是 https（回环 http 除外）。allowlist 只认精确 origin
    （scheme+host+port），无通配符；http 非回环列了名也拒绝。
    reference 为空（手工构造 card）时不做 origin 判定，凭据面
    另有 https 硬线（_require_credential_transport）。
    """
    if not reference_url:
        return
    if _origin(url) == _origin(reference_url):
        return
    if _origin(url) in _token_origin_allowlist(env):
        # allowlist 条目本身已保证 https/回环 http；再过一遍凭据
        # 传输硬线，口径不分叉。
        _require_credential_transport(url, what)
        return
    raise A2AClientError(
        "bad_url",
        f"{what} 与 card 来源不同 origin（{url[:120]!r} vs "
        f"{reference_url[:120]!r}），且其 origin 未列入 "
        f"{OAUTH_TOKEN_ORIGIN_ALLOWLIST_ENV}，拒绝把凭据发往远端"
        "自报的异地端点；真实 IdP 独立域名请把 IdP origin "
        "（https://host[:port]）显式列入该环境变量")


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
    # ProxyHandler({}) 禁用环境代理：HTTP_PROXY 能把带凭据请求
    # 整体搬给代理，且绕过本模块的 SSRF/同源判定。
    return urllib.request.build_opener(
        _NoRedirect, urllib.request.ProxyHandler({})).open(
        req, timeout=timeout)

#: 硬拉闸开关：AGENT_STACK_A2A_CLIENT=off 时显式调用也拒绝联网。
_KILL_SWITCH = "AGENT_STACK_A2A_CLIENT"


def _check_enabled() -> None:
    v = str(os.environ.get(_KILL_SWITCH, "")).strip().lower()
    if v in ("0", "off", "false", "no"):
        raise A2AClientError(
            "disabled", f"A2A client 已被 {_KILL_SWITCH}={v} 拉闸，拒绝联网")


def _auth_headers(token_env: str) -> dict:
    if not token_env:
        return {}
    token = os.environ.get(token_env, "")
    if not token:
        raise A2AClientError(
            "missing_token",
            f"鉴权环境变量 {token_env} 未设置，联网前拒绝（不裸奔发请求）")
    return {"Authorization": f"Bearer {token}"}
