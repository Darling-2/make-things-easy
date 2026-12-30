"""MCP 工具协议客户端 —— stdio / Streamable HTTP 的 JSON-RPC 2.0。

纯标准库实现。为什么存在
----------
系统只认协议、不绑定厂商：模型供给交给 magpie/LiteLLM 聚合网关
（gateways/model/external_gateway），工具供给同理交给 MCP
（Model Context Protocol）server。任何说 MCP 的工具服务
（filesystem / git / 数据库 / 浏览器……）只要在配置里声明
command/args/env（本地 stdio）或 url/headers（远程 Streamable
HTTP），agent 工具面就能发现并调用它的工具，不为每个工具写
一份适配代码，也不引入第三方 SDK 依赖（4GB 设备上每多一个
依赖都是一种风险，见 pyproject）。

协议面（缺省请求 protocolVersion 2024-11-05；显式 stateless
走 2026-07-28 每请求 _meta/头、不握手，两种传输同口径）
---------------------------------------------------------
- legacy/auto：``initialize`` 握手 → ``notifications/initialized`` 通知；
  协商接受对端返回的 ``protocolVersion`` 并记录（版本不同不硬
  失败——新版 server 说旧方言通常仍可通话；缺失才算不对端）；
- ``tools/list``（跟随 ``nextCursor`` 分页）/ ``tools/call``；
- 请求 id 单调递增、响应按 id 匹配：通知与迟到响应不冒充
  当前请求的答案；server 反向发来的请求（sampling 等本客户端
  不支持的能力）回 ``-32601``，不让对端挂死等待；
- 每请求超时；错误结构化为 :class:`McpError`（带 code/server/
  kind），不把 JSON-RPC 错误压成一句字符串。

stdio 传输：一行一条 JSON 消息（换行分隔）；进程清理为
关 stdin → 宽限期 → 终止进程树 → 强杀，npx 之类会再拉起
子进程的启动器不留孤儿。

Streamable HTTP 传输：每条消息一个 POST，``Accept:
application/json, text/event-stream``；响应两种形状都认——
单条 JSON，或 SSE 流（``data:`` 行，可夹带通知/反向请求）；
``initialize`` 响应头 ``Mcp-Session-Id`` 保存并在后续请求
回带，协商版本以 ``MCP-Protocol-Version`` 头回带；通知的
202 无响应体是正常结局。关闭时尽力 DELETE 终止会话
（server 不支持回 405 也无妨）。不开 GET SSE 长连接：
server 主动通知只能随 POST 响应流到达，这是刻意的取舍
（无常驻连接、无后台线程，失败不留残局）。

配置声明（``config/agents.json``，样例见 agents.example.json）::

    {"mcp_servers": {
        "filesystem": {"command": "npx",
                       "args": ["-y",
                                "@modelcontextprotocol/server-filesystem",
                                "/data/docs"],
                       "env": {}, "timeout_s": 30,
                       "allowed_tools": ["write_file"],
                       "sandbox_paths": ["/data/docs"],
                       "read_only_paths": [],
                       "allow_network": false},
        "remote": {"url": "https://example.com/mcp",
                   "headers": {"Authorization":
                               "Bearer ${REMOTE_MCP_TOKEN}"},
                   "timeout_s": 30,
                   "allowed_tools": []}}}

``allowed_tools`` 是写类工具的显式放行清单（工具面分级见
``mcp_tools``）：默认空 = 只读，write/external/destructive 工具
一律拒绝；列名（工具名或 ``mcp__<server>__<tool>``，``"*"`` 为
全放行）才允许。server 子进程环境只带安全白名单 + ``env`` 声明
的键，宿主密钥不随进程继承泄漏给第三方 server。``env`` 值可写
引用 ``${VAR}`` / ``$VAR`` / ``env:VAR``，启动时从宿主环境展开，
取不到明确报错（不把字面量传给 server）。

沙箱（默认拒绝最小可见）
--------------------------
server 是第三方代码，默认进 bwrap 沙箱（runtime/sandbox
wrap_overlay_session 同一地基）：可见面 = 系统必需 + 工具链闭包
+ 配置显式声明的路径——``sandbox_paths`` 可写、``read_only_paths``
只读、声明了 ``cwd`` 时 cwd 可写且为工作目录；没声明的宿主路径
在沙箱里不存在（filesystem 类工具只能碰声明过的目录）。网络
默认关（netns），``allow_network: true`` 才开。无 bwrap、或
netns 不可用且未声明 allow_network 时**拒绝启动**
（fail-closed，与 ApiAgent shell 同口径）；运维设
``AGENT_STACK_ALLOW_UNSANDBOXED_MCP=1`` 才放行降级（有 bwrap 时
仍文件系统隔离、仅网络未隔离；无 bwrap 时裸跑），且落
``sandbox.mcp.degraded`` 事件。已在外层沙箱内时不套娃。
远程（url）声明没有本地子进程，沙箱字段对它无效且写了即报错；
``allowed_tools`` 对两种传输都生效（工具面分级同口径）。

``command`` 与 ``url`` 二选一：两者都有或都缺都是声明错误
（fail-closed 点名，不猜传输形态）。``enabled: false`` 的
条目在 :func:`load_mcp_servers` 时跳过（样例默认关，免得
复制样例就自动拉起外部进程或连远程服务）。

凭据不落声明明文：stdio 子进程环境是**白名单**（只传
PATH/HOME/语言/临时目录等运行必需项 + 声明 ``env``），
HTTP 只发声明 ``headers``；两处的值都可用 ``${VAR}`` 显式
引用宿主环境变量（如 ``"env": {"GITHUB_TOKEN":
"${GITHUB_TOKEN}"}``），写了才给，展开发生在启动/发请求时，
归一化声明里仍是 ``${VAR}`` 形状。URL 不得内嵌 userinfo
凭据——凭据走 headers 引用。

高层函数 :func:`discover_tools` / :func:`call_tool` 按声明
形态分发传输，每次调用起一个新会话、用完即关：无连接池、
无常驻状态。需要连续多次调用同一 server 时用
:class:`McpClient` 上下文（url 声明自动得到 HTTP 会话）。
"""
from __future__ import annotations

import json
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

from agent_stack import __version__ as _SYSTEM_VERSION
from agent_stack.ports import process as _process
from agent_stack.runtime.paths import stack_root as _paths_stack_root

__all__ = [
    "PROTOCOL_VERSION", "STATELESS_PROTOCOL_VERSION",
    "PROTOCOL_MODE_AUTO", "PROTOCOL_MODE_LEGACY",
    "PROTOCOL_MODE_STATELESS", "MCP_PROTOCOL_ENV",
    "MCP_PROTOCOL_VERSION_ENV", "McpError", "McpTimeoutError",
    "McpClient", "McpHttpClient", "load_mcp_servers", "discover_tools",
    "call_tool", "ALLOW_UNSANDBOXED_ENV",
]

#: 运维显式 opt-in 降级开关：无 bwrap 裸跑 / netns 不可用时
#: 文件系统隔离但网络未隔离。默认关 = 拒绝启动（fail-closed）。
ALLOW_UNSANDBOXED_ENV = "AGENT_STACK_ALLOW_UNSANDBOXED_MCP"

PROTOCOL_VERSION = "2024-11-05"
#: 2026-07-28 stateless streamable HTTP：每请求协议头与 _meta 协商。
STATELESS_PROTOCOL_VERSION = "2026-07-28"
PROTOCOL_MODE_AUTO = "auto"
PROTOCOL_MODE_LEGACY = "legacy"
PROTOCOL_MODE_STATELESS = "stateless"
MCP_PROTOCOL_ENV = "AGENT_STACK_MCP_PROTOCOL"
MCP_PROTOCOL_VERSION_ENV = "AGENT_STACK_MCP_PROTOCOL_VERSION"
_PROTOCOL_ALIASES = {
    "auto": PROTOCOL_MODE_AUTO,
    "legacy": PROTOCOL_MODE_LEGACY,
    "v0.2": PROTOCOL_MODE_LEGACY,
    "2024-11-05": PROTOCOL_MODE_LEGACY,
    "stateless": PROTOCOL_MODE_STATELESS,
    "new": PROTOCOL_MODE_STATELESS,
    "v1": PROTOCOL_MODE_STATELESS,
    "2026-07-28": PROTOCOL_MODE_STATELESS,
}
CLIENT_INFO = {"name": "agent-stack", "version": _SYSTEM_VERSION}
DEFAULT_TIMEOUT_S = 30.0
_CLOSE_GRACE_S = 2.0
_STDERR_TAIL_LINES = 20
_EOF = object()  # reader 线程的结束哨兵

# 子进程环境白名单：启动器（npx/uvx/python）与 server 本体运行必需
# 的系统项。密钥类变量（*_KEY/*_TOKEN 等）不在此列，宿主凭据不
# 因"顺手继承"流进外部工具进程；需要哪把钥匙在声明 env 里点名。
_BASE_ENV_KEYS = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "TMPDIR", "TEMP", "TMP", "TZ", "TERM",
    # 出网必需项：企业/校园代理环境下 npx/uvx 拉包与 server 出网
    # 全靠这组变量，剥掉等于生态 server 在代理后全灭（真机实测）。
    # 代理 URL 理论上可内嵌凭据，但它是启动器运行环境的一部分、
    # 与 PATH 同级；真正的业务密钥仍须声明 env 点名。
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "NODE_USE_ENV_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
    "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    # Windows 必需项（缺 SystemRoot/USERPROFILE 多数启动器直接起不来）
    "SystemRoot", "SYSTEMROOT", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PATHEXT", "COMSPEC", "ComSpec", "WINDIR",
)
#: 同一份白名单的可靠性线命名（_server_env 用）；两名一表防分叉。
_ENV_ALLOWLIST = _BASE_ENV_KEYS
#: 代理/CA 一组：沙箱内默认不带（网络默认关），声明 allow_network
#: 时才随启动环境进沙箱——出网 server 在代理后靠它们活。
_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "NODE_USE_ENV_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
    "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
)
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# HTTP 头名合法字符（RFC 9110 token）；声明里写坏的头名在归一化
# 时就点名，不等发请求时被 urllib 抛一句难懂的错。
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
# 由客户端管理的请求头：声明里写了会与协议面打架，归一化拒绝。
_RESERVED_HEADERS = {"accept", "content-type", "content-length",
                     "mcp-session-id", "mcp-protocol-version"}


def _expand_refs(value, *, server: str = "") -> str:
    """展开 ``${VAR}`` 宿主环境引用（HTTP headers 用）。展开发生在
    发请求时而非归一化时：声明 dict 本身不落密钥值，缓存键/审计
    看到的仍是 ``${VAR}`` 形状。引用的变量不存在明确报错
    （fail-closed，与 stdio env 同口径）——把空凭据发出去只会变成
    一个查半天的 401，不如在这里点名。"""
    def _sub(match: re.Match) -> str:
        var = match.group(1)
        if var not in os.environ:
            raise McpError(
                f"mcp headers 引用的宿主变量 {var} 未设置",
                server=server, kind="config")
        return os.environ[var]

    return _ENV_REF_RE.sub(_sub, str(value))


def _child_env(declared: dict, *, server: str = "") -> dict:
    """白名单基础环境 + 声明 env（引用展开 fail-closed）。

    与 _server_env 同一份实现（_expand_env 展开 + 白名单继承），
    保留此名供旧调用点/测试引用。"""
    return _server_env(_expand_env(declared, server=server))


class McpError(Exception):
    """结构化 MCP 错误：调用方能按 kind/code 分流，不用解析文案。

    kind: ``rpc``（server 回的 JSON-RPC error，code 为其错误码）/
    ``timeout`` / ``transport``（进程死了、管道断了）/
    ``protocol``（对端不说 MCP）/ ``config``（声明非法）。
    """

    def __init__(self, message: str, *, code: int | None = None,
                 server: str = "", kind: str = "rpc", data=None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.server = server
        self.kind = kind
        self.data = data

    def __str__(self) -> str:
        where = f"[{self.server}] " if self.server else ""
        code = f" (code={self.code})" if self.code is not None else ""
        return f"{where}{self.message}{code}"

    def to_dict(self) -> dict:
        return {"ok": False, "error": self.message, "code": self.code,
                "server": self.server, "kind": self.kind,
                "data": self.data}


class McpTimeoutError(McpError):
    """请求在期限内没等到匹配 id 的响应。连接仍可继续用：
    迟到响应会被 id 匹配跳过，不会污染下一个请求。"""

    def __init__(self, message: str, *, server: str = "") -> None:
        super().__init__(message, server=server, kind="timeout")


def _normalize_protocol(name: str, raw: dict) -> tuple[str, str]:
    """解析 MCP 协议模式。

    auto：先按旧 2024-11-05 initialize/session 握手，服务端在
    initializeResult.protocolVersion 协商到新版本后切换；
    stateless：直接走 2026-07-28 每请求头/_meta，不依赖 session；
    legacy：强制旧握手。
    """
    value = None
    for key in ("protocol", "mcp_protocol", "protocol_mode",
                "protocolVersion", "protocol_version",
                "mcpProtocolVersion"):
        if key in raw and raw[key] not in (None, ""):
            value = raw[key]
            break
    if value is None:
        value = os.environ.get(MCP_PROTOCOL_ENV) \
            or os.environ.get(MCP_PROTOCOL_VERSION_ENV)
    if value is None:
        return PROTOCOL_MODE_AUTO, PROTOCOL_VERSION
    key = str(value).strip().lower()
    mode = _PROTOCOL_ALIASES.get(key)
    if mode is None:
        raise McpError(
            f"mcp_servers.{name}.protocol 不支持：{value!r}；"
            "可选 auto/legacy/stateless 或 2024-11-05/2026-07-28",
            server=name, kind="config")
    version = (STATELESS_PROTOCOL_VERSION if mode == PROTOCOL_MODE_STATELESS
               else PROTOCOL_VERSION)
    return mode, version


def _command_url(name: str, raw: dict):
    """校验 command/url 为字符串（None 允许），返回原始值。"""
    command = raw.get("command")
    url = raw.get("url")
    for field, value in (("command", command), ("url", url)):
        if value is not None and not isinstance(value, str):
            raise McpError(f"mcp_servers.{name}.{field} 必须是字符串",
                           server=name, kind="config")
    return command, url


def _parse_timeout(name: str, raw: dict) -> float:
    """timeout_s 缺省/非法/非正的解析与报错。"""
    try:
        timeout_s = float(raw.get("timeout_s") or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        raise McpError(f"mcp_servers.{name}.timeout_s 不是数字",
                       server=name, kind="config") from None
    if timeout_s <= 0:
        raise McpError(f"mcp_servers.{name}.timeout_s 必须为正数",
                       server=name, kind="config")
    return timeout_s


def _parse_allowed_tools(name: str, raw: dict) -> list[str]:
    """allowed_tools 必须是非空字符串数组，返回去空白后的列表。"""
    allowed_tools = raw.get("allowed_tools") or []
    if not isinstance(allowed_tools, list) or not all(
            isinstance(t, str) and t.strip() for t in allowed_tools):
        raise McpError(
            f"mcp_servers.{name}.allowed_tools 必须是非空字符串数组",
            server=name, kind="config")
    return [t.strip() for t in allowed_tools]


def _is_str_item(value, nonempty: bool) -> bool:
    if not isinstance(value, str):
        return False
    return (not nonempty) or bool(value.strip())


def _parse_str_list(name: str, raw: dict, field: str, *,
                    nonempty: bool, expand: bool) -> list[str]:
    """args/路径类字符串数组校验。

    nonempty=True 时每项必须是非空（去空白后）字符串；否则允许空串。
    expand=True 时对每项做 expanduser（路径/args），否则原样返回。
    """
    value = raw.get(field) or []
    if not isinstance(value, list) or not all(
            _is_str_item(t, nonempty) for t in value):
        label = "非空字符串数组" if nonempty else "字符串数组"
        raise McpError(
            f"mcp_servers.{name}.{field} 必须是{label}",
            server=name, kind="config")
    if expand:
        return [os.path.expanduser(t.strip() if nonempty else t)
                for t in value]
    return list(value)


def _parse_env(name: str, raw: dict) -> dict:
    """env 必须是对象，键值统一转字符串。"""
    env = raw.get("env") or {}
    if not isinstance(env, dict):
        raise McpError(f"mcp_servers.{name}.env 必须是对象",
                       server=name, kind="config")
    return {str(k): str(v) for k, v in env.items()}


def _parse_cwd(name: str, raw: dict) -> str:
    cwd = raw.get("cwd") or ""
    if not isinstance(cwd, str):
        raise McpError(f"mcp_servers.{name}.cwd 必须是字符串",
                       server=name, kind="config")
    return cwd


def _parse_bool(name: str, raw: dict, field: str, default):
    value = raw.get(field, default)
    if not isinstance(value, bool):
        raise McpError(
            f"mcp_servers.{name}.{field} 必须是布尔值",
            server=name, kind="config")
    return value


def _normalize(name: str, raw) -> dict:
    """一条 server 声明 → 归一化 dict。非法即 McpError(config)，
    fail-closed：不猜传输形态、不静默丢参数。

    两种形态二选一：``command``（stdio）或 ``url``（Streamable
    HTTP）。归一化结果两种形态同形状（transport 字段区分，
    对侧字段为空），因此归一化是幂等的——高层函数拿到原始
    声明或归一化声明都走同一条路。对侧字段写了非空值（如
    url 声明带 args、command 声明带 headers）是声明错误：
    那多半是复制粘贴改了一半，静默忽略会让用户以为生效了。
    """
    if not isinstance(raw, dict):
        raise McpError(f"mcp_servers.{name} 必须是对象",
                       server=name, kind="config")
    command, url = _command_url(name, raw)
    has_command = bool((command or "").strip())
    has_url = bool((url or "").strip())
    if has_command and has_url:
        raise McpError(
            f"mcp_servers.{name} 同时声明了 command 与 url："
            "stdio 与 Streamable HTTP 二选一",
            server=name, kind="config")
    if not has_command and not has_url:
        raise McpError(
            f"mcp_servers.{name} 缺少 command（stdio）或 "
            "url（Streamable HTTP）声明",
            server=name, kind="config")
    timeout_s = _parse_timeout(name, raw)
    # allowed_tools 是工具面分级（两种传输同口径），在公共层解析；
    # sandbox_paths/read_only_paths/allow_network 只属 stdio 子进程，
    # http 形状里保留空默认值使归一化幂等、形状统一。
    allowed_tools = _parse_allowed_tools(name, raw)
    protocol_mode, protocol_version = _normalize_protocol(name, raw)
    base = {"name": name, "command": "", "args": [], "env": {},
            "cwd": "", "url": "", "headers": {},
            "timeout_s": timeout_s,
            "allowed_tools": allowed_tools,
            "sandbox_paths": [], "read_only_paths": [],
            "allow_network": False,
            "protocol_mode": protocol_mode,
            "protocol_version": protocol_version}
    if has_url:
        return {**base, "transport": "http",
                **_normalize_http(name, raw, url.strip())}
    return {**base, "transport": "stdio",
            **_normalize_stdio(name, raw, command.strip())}


def _normalize_stdio(name: str, raw: dict, command: str) -> dict:
    if raw.get("headers"):
        raise McpError(
            f"mcp_servers.{name}.headers 只对 url（HTTP）声明有效",
            server=name, kind="config")
    args = _parse_str_list(name, raw, "args", nonempty=False, expand=True)
    env = _parse_env(name, raw)
    cwd = _parse_cwd(name, raw)
    path_fields = {
        field: _parse_str_list(name, raw, field, nonempty=True, expand=True)
        for field in ("sandbox_paths", "read_only_paths")}
    allow_network = _parse_bool(name, raw, "allow_network", False)
    return {
        "command": os.path.expanduser(command),
        "args": args,
        "env": env,
        "cwd": os.path.expanduser(cwd) if cwd else "",
        "sandbox_paths": path_fields["sandbox_paths"],
        "read_only_paths": path_fields["read_only_paths"],
        "allow_network": allow_network,
    }


def _normalize_http(name: str, raw: dict, url: str) -> dict:
    for field in ("args", "env", "cwd", "sandbox_paths",
                  "read_only_paths", "allow_network"):
        if raw.get(field):
            raise McpError(
                f"mcp_servers.{name}.{field} 只对 command（stdio）"
                "声明有效", server=name, kind="config")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise McpError(
            f"mcp_servers.{name}.url 必须是 http(s):// 地址：{url!r}",
            server=name, kind="config")
    if parsed.username or parsed.password:
        # URL 内嵌凭据会进日志/审计/错误文案；凭据走 headers 的
        # ${VAR} 引用，声明里不落明文。
        raise McpError(
            f"mcp_servers.{name}.url 不得内嵌 userinfo 凭据，"
            "改用 headers 的 ${VAR} 引用",
            server=name, kind="config")
    headers = raw.get("headers") or {}
    if not isinstance(headers, dict):
        raise McpError(f"mcp_servers.{name}.headers 必须是对象",
                       server=name, kind="config")
    clean: dict[str, str] = {}
    for key, value in headers.items():
        key = str(key).strip()
        if not _HEADER_NAME_RE.match(key):
            raise McpError(
                f"mcp_servers.{name}.headers 头名非法：{key!r}",
                server=name, kind="config")
        if key.lower() in _RESERVED_HEADERS:
            raise McpError(
                f"mcp_servers.{name}.headers.{key} 由客户端管理，"
                "声明里不要写", server=name, kind="config")
        value = str(value)
        if "\r" in value or "\n" in value:
            raise McpError(
                f"mcp_servers.{name}.headers.{key} 值含换行",
                server=name, kind="config")
        clean[key] = value
    return {"url": url, "headers": clean}


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}"
                      r"|\$([A-Za-z_][A-Za-z0-9_]*)")


def _expand_env(declared: dict, *, server: str = "") -> dict:
    """配置 env 引用展开：``${VAR}`` / ``$VAR``（可嵌入）/ ``env:VAR``
    （整值）从宿主环境取值。取不到明确报错——把字面量 ``${VAR}``
    传给 server 只会变成一个查半天的 401，不如启动时 fail-closed。"""
    out: dict[str, str] = {}
    for key, value in (declared or {}).items():
        text = str(value)
        if text.startswith("env:"):
            var = text[4:].strip()
            if var not in os.environ:
                raise McpError(
                    f"mcp env {key} 引用的宿主变量 {var} 未设置",
                    server=server, kind="config")
            out[str(key)] = os.environ[var]
            continue

        def _sub(match: re.Match) -> str:
            var = match.group(1) or match.group(2)
            if var not in os.environ:
                raise McpError(
                    f"mcp env {key} 引用的宿主变量 {var} 未设置",
                    server=server, kind="config")
            return os.environ[var]

        out[str(key)] = _ENV_REF.sub(_sub, text)
    return out


def _server_env(declared: dict) -> dict:
    """白名单继承 + 配置声明（已展开）覆盖。绝不全量 dict(os.environ)。"""
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    env.update(declared or {})
    return env


def _unsandboxed_opt_in() -> bool:
    return os.environ.get(ALLOW_UNSANDBOXED_ENV, "").strip() == "1"


def _launch(cfg: dict) -> tuple[list[str], dict, str | None, str]:
    """server 启动形状：(argv, popen env, popen cwd, 沙箱 note)。

    默认走平台原生最小可见沙箱（bwrap / Seatbelt / AppContainer，见模块
    docstring）；后端不可用或网络未隔离且未声明 allow_network 时拒绝启动，
    运维 opt-in 才降级并落事件。声明 env 先展开引用，展开失败在此 fail-closed。
    """
    import tempfile
    from agent_stack.runtime import sandbox as SANDBOX

    declared = _expand_env(cfg["env"], server=cfg["name"])
    inner = [cfg["command"], *cfg["args"]]
    cwd_declared = cfg["cwd"] or ""
    ok, why = SANDBOX.probe()
    if not ok:
        if not _unsandboxed_opt_in():
            raise McpError(
                f"MCP server 沙箱不可用（{SANDBOX.backend_name()} 后端：{why}），"
                "拒绝启动；"
                f"运维确需裸跑请设 {ALLOW_UNSANDBOXED_ENV}=1",
                server=cfg["name"], kind="transport")
        SANDBOX.emit_degraded(
            "sandbox.mcp.degraded",
            [f"{cfg['name']} server 原生沙箱不可用（{why}），运维 opt-in 裸跑"],
            fallback="unsandboxed-opt-in")
        return (inner, _server_env(declared), cwd_declared or None,
                "未隔离（运维 opt-in 裸跑）")
    # 工作目录：声明了 cwd 才给它（可写绑定）；没声明时沙箱内
    # 落 /tmp/home（tmpfs），宿主 cwd 不因此可见。
    def _abs(raw: str) -> Path:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else Path.cwd() / path

    if cwd_declared:
        wd = _abs(cwd_declared)
    elif os.name == "nt":
        # Windows 没有 POSIX /tmp；用系统临时目录下的专用空目录当默认 wd。
        wd = Path(tempfile.gettempdir()) / "agent-stack-mcp-home"
        wd.mkdir(parents=True, exist_ok=True)
    else:
        wd = Path(SANDBOX.SANDBOX_HOME)
    # 沙箱内 env = 声明 env；声明 allow_network 时再带代理/CA 一组
    # （代理后出网靠它们，声明值优先覆盖）。网络默认关时不带——
    # 用不上就不暴露。业务密钥仍只经声明 env 点名。
    sandbox_env = dict(declared)
    if cfg["allow_network"]:
        for key in _PROXY_ENV_KEYS:
            if key in os.environ:
                sandbox_env.setdefault(key, os.environ[key])
    writable = [_abs(p) for p in cfg["sandbox_paths"]]
    if cwd_declared and wd not in writable:
        writable.append(wd)
    try:
        argv, note = SANDBOX.wrap_overlay_session(
            inner, wd=wd,
            read_only_paths=tuple(_abs(p)
                                  for p in cfg["read_only_paths"]),
            writable_paths=tuple(writable),
            hide_paths=SANDBOX.secret_partition_paths(_paths_stack_root()),
            env=sandbox_env,
            allow_network=bool(cfg["allow_network"]),
            label=f"mcp-{cfg['name']}")
    except (SANDBOX.SandboxUnavailable, ValueError) as exc:
        raise McpError(f"MCP server 沙箱构造失败：{exc}",
                       server=cfg["name"], kind="config") from exc
    if note.startswith("未隔离"):
        # wrap_overlay 只在 enabled=False/后端返回未隔离 note 时这样返回；
        # 上面已挡后端不可用，这里是防御性 fail-closed。
        raise McpError(f"MCP server 未隔离，拒绝启动（{note}）",
                       server=cfg["name"], kind="transport")
    if "网络未隔离" in note and not cfg["allow_network"]:
        if not _unsandboxed_opt_in():
            raise McpError(
                "MCP server 网络隔离不可用（netns 不可用），拒绝启动；"
                "声明 allow_network: true，或运维设 "
                f"{ALLOW_UNSANDBOXED_ENV}=1 接受降级",
                server=cfg["name"], kind="transport")
        SANDBOX.emit_degraded(
            "sandbox.mcp.degraded",
            [f"{cfg['name']} server 文件系统已隔离但网络未隔离，"
             "运维 opt-in 放行"],
            fallback="net-unsandboxed-opt-in")
    # popen env 只需够 bwrap 本身起：白名单 + 声明（声明经
    # --setenv 进沙箱，clearenv 后宿主侧多给也进不去）。
    return argv, _server_env(declared), None, note


def load_mcp_servers(cfg: dict) -> dict:
    """整份 agents 配置 dict → {server 名: 归一化声明}。

    没有 ``mcp_servers`` 键 = 没声明工具服务，返回 {}（不是错误）；
    声明了但写坏 = McpError(config)，不静默吞掉一家。
    ``enabled: false`` 的条目跳过。
    """
    if not isinstance(cfg, dict):
        raise McpError("agents 配置必须是对象", kind="config")
    raw_servers = cfg.get("mcp_servers")
    if raw_servers is None:
        return {}
    if not isinstance(raw_servers, dict):
        raise McpError("mcp_servers 必须是对象", kind="config")
    out: dict[str, dict] = {}
    for name, raw in raw_servers.items():
        if isinstance(raw, dict) and raw.get("enabled") is False:
            continue
        out[str(name)] = _normalize(str(name), raw)
    return out


class McpClient:
    """一个 MCP server 会话（stdio 子进程）。用法::

        with McpClient(server_cfg) as client:
            tools = client.list_tools()
            result = client.call_tool("read_file", {"path": "x"})

    ``server_cfg`` 是 load_mcp_servers 归一化后的条目，或同形状的
    原始声明 dict（带 command/args/env 或 url/headers，可带
    name）。url 声明经 ``__new__`` 分发到 :class:`McpHttpClient`，
    调用方只认这一个入口与同一套方法面。
    """

    def __new__(cls, server_cfg=None, **_kw):
        if cls is McpClient and isinstance(server_cfg, dict):
            url = server_cfg.get("url")
            command = server_cfg.get("command")
            if isinstance(url, str) and url.strip() and not (
                    isinstance(command, str) and command.strip()):
                return super().__new__(McpHttpClient)
        return super().__new__(cls)

    def __init__(self, server_cfg: dict, *,
                 timeout: float | None = None) -> None:
        if not isinstance(server_cfg, dict):
            raise McpError("server_cfg 必须是对象", kind="config")
        self._cfg = _normalize(str(server_cfg.get("name") or "mcp"),
                               server_cfg)
        self.name = self._cfg["name"]
        self.timeout = (float(timeout) if timeout is not None
                        else self._cfg["timeout_s"])
        if self.timeout <= 0:
            raise McpError("timeout 必须为正数",
                           server=self.name, kind="config")
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue = queue.Queue()
        self._stderr_tail: deque = deque(maxlen=_STDERR_TAIL_LINES)
        self._next_id = 0
        self._write_lock = threading.Lock()
        self.sandbox_note: str = ""
        self.notifications: list[dict] = []
        self.server_info: dict = {}
        self.server_capabilities: dict = {}
        # 请求的版本是配置/初始版本；这里记协商结果（对端返回
        # 什么用什么），两者不同不失败，调用方可据此判断方言。
        self.protocol_mode = self._cfg.get(
            "protocol_mode", PROTOCOL_MODE_AUTO)
        self.protocol_version = self._cfg.get(
            "protocol_version") or PROTOCOL_VERSION
        self.negotiated_protocol_version: str = ""
        self._meta_enabled = (
            self.protocol_mode == PROTOCOL_MODE_STATELESS
            or self.protocol_version == STATELESS_PROTOCOL_VERSION)

    def _request_meta(self, method: str, params: dict | None) -> dict:
        """2026-07-28：每个请求自描述的 _meta。

        旧 initialize 握手和显式 legacy 模式不注入，避免改变已兼容
        服务端的请求形状；auto 模式在握手协商到新版后才开启。
        """
        if not self._meta_enabled:
            return params or {}
        merged = dict(params or {})
        meta = dict(merged.get("_meta") if isinstance(
            merged.get("_meta"), dict) else {})
        version = self.protocol_version or STATELESS_PROTOCOL_VERSION
        # 规范键是命名空间键；同时保留无命名空间别名，方便旧测试/
        # 简化网关读取。
        meta.setdefault("io.modelcontextprotocol/protocolVersion", version)
        meta.setdefault("protocolVersion", version)
        meta.setdefault("io.modelcontextprotocol/clientCapabilities", {})
        meta.setdefault("clientCapabilities", {})
        meta.setdefault("io.modelcontextprotocol/clientInfo",
                        dict(CLIENT_INFO))
        meta.setdefault("clientInfo", dict(CLIENT_INFO))
        merged["_meta"] = meta
        return merged

    # ── 生命周期 ──────────────────────────────────────────────
    def start(self) -> "McpClient":
        """拉起子进程并完成 initialize 握手。失败即清理进程后抛错。"""
        if self._proc is not None:
            return self
        argv, env, popen_cwd, self.sandbox_note = _launch(self._cfg)
        popen_kw: dict = {}
        if os.name == "nt":
            popen_kw["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP)
        else:
            # 独立进程组：清理时整组收掉，启动器拉起的子进程不留孤儿
            popen_kw["start_new_session"] = True
        try:
            self._proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=env,
                cwd=popen_cwd, text=True,
                encoding="utf-8", errors="replace", bufsize=1,
                **popen_kw)
        except OSError as exc:
            raise McpError(f"启动 MCP server 失败：{exc}",
                           server=self.name, kind="transport") from exc
        for stream, sink in ((self._proc.stdout, self._pump_stdout),
                             (self._proc.stderr, self._pump_stderr)):
            threading.Thread(target=sink, args=(stream,),
                             daemon=True).start()
        if self.protocol_mode == PROTOCOL_MODE_STATELESS:
            # 与 HTTP 口径一致：stateless 不发 initialize/initialized，
            # 每请求 _meta 自描述（此前 stdio 无条件握手，两传输不一致）。
            self.protocol_version = (
                self.protocol_version or STATELESS_PROTOCOL_VERSION)
            self.negotiated_protocol_version = self.protocol_version
            self._meta_enabled = True
            return self
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> None:
        """关 stdin → 宽限 → 终止进程树 → 强杀。幂等，永不抛。"""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):  # noqa: swallow（对端已退，关管道失败不影响后续清理）
            pass
        if self._wait(proc, _CLOSE_GRACE_S):
            return
        self._kill_tree(proc, force=False)
        if self._wait(proc, _CLOSE_GRACE_S):
            return
        self._kill_tree(proc, force=True)
        self._wait(proc, _CLOSE_GRACE_S)

    @staticmethod
    def _wait(proc: subprocess.Popen, seconds: float) -> bool:
        try:
            proc.wait(timeout=seconds)
            return True
        except subprocess.TimeoutExpired:  # noqa: swallow（没退就是没退，调用方升级清理手段）
            return False

    def _kill_tree(self, proc: subprocess.Popen, *, force: bool) -> None:
        # ports.process.terminate 按进程树收（Windows taskkill /T、
        # POSIX 信号）；POSIX 上再对整个进程组补一刀，覆盖启动器
        # fork 出去又改了父进程的子进程。
        try:
            _process.terminate(proc.pid, force=force)
        except OSError:  # noqa: swallow（已退/无权限时下面还有进程组与 proc 级兜底）
            pass
        if os.name != "nt":
            import signal
            try:
                os.killpg(proc.pid,
                          signal.SIGKILL if force else signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):  # noqa: swallow（进程组已空是清理的常态结局）
                pass
        try:
            proc.kill() if force else proc.terminate()
        except OSError:  # noqa: swallow（进程已退，terminate/kill 无对象可作用）
            pass

    def __enter__(self) -> "McpClient":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    # ── 管道泵 ────────────────────────────────────────────────
    def _pump_stdout(self, stream) -> None:
        # 独立线程读行 + 队列：超时等待在 Windows 上也成立
        # （select 不能等管道），且不阻塞调用线程。
        try:
            for line in stream:
                self._lines.put(line)
        except (OSError, ValueError):  # noqa: swallow（管道被关是关闭流程的一部分，EOF 哨兵照常投递）
            pass
        finally:
            self._lines.put(_EOF)

    def _pump_stderr(self, stream) -> None:
        # stderr 必须有人读：server 日志写满管道会反压卡死协议。
        # 只留尾部若干行，进程死了拿来拼错误信息。
        try:
            for line in stream:
                self._stderr_tail.append(line.rstrip("\n"))
        except (OSError, ValueError):  # noqa: swallow（管道被关是关闭流程的一部分，尾巴留多少算多少）
            pass

    # ── JSON-RPC 核心 ─────────────────────────────────────────
    def _send(self, payload: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise McpError("MCP client 未启动或已关闭",
                           server=self.name, kind="transport")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise McpError(
                    f"写 MCP server stdin 失败：{exc}{self._death_note()}",
                    server=self.name, kind="transport") from exc

    def _death_note(self) -> str:
        proc = self._proc
        bits = []
        if proc is not None and proc.poll() is not None:
            bits.append(f"进程已退出 rc={proc.returncode}")
        tail = [ln for ln in self._stderr_tail if ln.strip()]
        if tail:
            bits.append("stderr 尾部：" + " | ".join(tail[-3:]))
        return "（" + "；".join(bits) + "）" if bits else ""

    def _request(self, method: str, params: dict | None = None,
                 *, timeout: float | None = None):
        if self._proc is None:
            raise McpError("MCP client 未启动或已关闭",
                           server=self.name, kind="transport")
        self._next_id += 1
        req_id = self._next_id
        request_params = self._request_meta(method, params)
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method,
                    "params": request_params})
        limit = self.timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + limit
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpTimeoutError(
                    f"{method} 超时（{limit:g}s 内无响应）",
                    server=self.name)
            try:
                item = self._lines.get(timeout=remaining)
            except queue.Empty:  # noqa: swallow（队列空=到期未响应，转成结构化超时错误抛出）
                raise McpTimeoutError(
                    f"{method} 超时（{limit:g}s 内无响应）",
                    server=self.name) from None
            if item is _EOF:
                raise McpError(
                    f"MCP server 在 {method} 响应前关闭了 stdout"
                    f"{self._death_note()}",
                    server=self.name, kind="transport")
            msg = self._parse_line(item)
            if msg is None:
                continue
            if "method" in msg:
                self._handle_inbound(msg)
                continue
            if msg.get("id") != req_id:
                # 迟到/串话的响应：id 对不上就不是这次的答案，继续等
                continue
            return self._result_or_raise(method, msg)

    def _result_or_raise(self, method: str, msg: dict):
        """匹配 id 的响应 → result；error → McpError(rpc)；
        两者皆无 → McpError(protocol)。两种传输同口径。"""
        if "error" in msg:
            err = msg.get("error") or {}
            if not isinstance(err, dict):
                err = {"message": str(err)}
            code = err.get("code")
            raise McpError(
                str(err.get("message") or f"{method} 返回错误"),
                code=code if isinstance(code, int) else None,
                server=self.name, kind="rpc",
                data=err.get("data"))
        if "result" not in msg:
            raise McpError(
                f"{method} 响应既无 result 也无 error：{msg!r}",
                server=self.name, kind="protocol")
        return msg["result"]

    def _parse_line(self, line: str) -> dict | None:
        text = line.strip()
        if not text:
            return None
        try:
            msg = json.loads(text)
        except ValueError:  # noqa: swallow（个别 server 往 stdout 打横幅/日志，跳过非 JSON 行等真响应）
            return None
        return msg if isinstance(msg, dict) else None

    def _handle_inbound(self, msg: dict) -> None:
        """server 主动发来的消息：通知收下备查；请求回 -32601。"""
        if "id" not in msg:
            self.notifications.append(msg)
            return
        # 本客户端不声明 sampling/roots 等能力；对端若仍发请求，
        # 明确回 method not found，不让它挂死等一个永不到的答案。
        try:
            self._send({"jsonrpc": "2.0", "id": msg["id"],
                        "error": {"code": -32601,
                                  "message": "method not supported "
                                             "by this client"}})
        except McpError:  # noqa: swallow（回话时管道已断，当前请求的等待会以 transport 错误收口）
            pass

    def _notify(self, method: str, params: dict | None = None) -> None:
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params:
            payload["params"] = params
        self._send(payload)

    # ── MCP 方法 ──────────────────────────────────────────────
    def _initialize(self) -> None:
        result = self._request("initialize", {
            "protocolVersion": self.protocol_version or PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": dict(CLIENT_INFO),
        })
        if not isinstance(result, dict):
            raise McpError(f"initialize 结果不是对象：{result!r}",
                           server=self.name, kind="protocol")
        negotiated = result.get("protocolVersion")
        if not isinstance(negotiated, str) or not negotiated.strip():
            # 缺失 = 对端没在说 MCP（或形状坏了），fail-closed；
            # 版本与请求不同则接受并记录：协议向前兼容靠协商，
            # 不靠把新版 server 拒之门外。
            raise McpError(
                "initialize 结果缺少 protocolVersion，无法协商",
                server=self.name, kind="protocol")
        self.negotiated_protocol_version = negotiated.strip()
        self.protocol_version = self.negotiated_protocol_version
        if self.protocol_version == STATELESS_PROTOCOL_VERSION:
            # auto 握手成功协商到无状态新版：后续请求改为每请求自描述，
            # 但已经发出的 initialize/initialized 不撤回。
            self.protocol_mode = PROTOCOL_MODE_STATELESS
            self._meta_enabled = True
        info = result.get("serverInfo")
        self.server_info = info if isinstance(info, dict) else {}
        caps = result.get("capabilities")
        self.server_capabilities = caps if isinstance(caps, dict) else {}
        self._notify("notifications/initialized")

    def list_tools(self, *, timeout: float | None = None) -> list[dict]:
        """全部工具（跟随 nextCursor 分页），每条标注来源 server。"""
        tools: list[dict] = []
        cursor: str | None = None
        while True:
            params = {"cursor": cursor} if cursor else {}
            result = self._request("tools/list", params,
                                   timeout=timeout)
            if not isinstance(result, dict) or not isinstance(
                    result.get("tools"), list):
                raise McpError(
                    f"tools/list 结果形状不对：{result!r}",
                    server=self.name, kind="protocol")
            for tool in result["tools"]:
                if isinstance(tool, dict):
                    tools.append({**tool, "server": self.name})
            cursor = result.get("nextCursor") or None
            if not cursor:
                return tools

    def call_tool(self, name: str, arguments: dict | None = None,
                  *, timeout: float | None = None) -> dict:
        """调用一个工具，返回原始 result（含 content / isError）。

        工具层失败（isError=true）是结果不是异常——那是给模型看的
        反馈；只有协议层错误（未知工具、参数非法等 JSON-RPC error）
        才抛 McpError。
        """
        if not str(name or "").strip():
            raise McpError("工具名为空", server=self.name, kind="config")
        if arguments is not None and not isinstance(arguments, dict):
            raise McpError("arguments 必须是对象",
                           server=self.name, kind="config")
        result = self._request(
            "tools/call",
            {"name": str(name), "arguments": arguments or {}},
            timeout=timeout)
        if not isinstance(result, dict):
            raise McpError(f"tools/call 结果不是对象：{result!r}",
                           server=self.name, kind="protocol")
        return result


class McpHttpClient(McpClient):
    """Streamable HTTP 传输的 MCP 会话（远程 server）。

    握手/list/call 逻辑与 stdio 共用（继承），只换传输层：
    每条消息 POST 到声明 url，响应 JSON 或 SSE 都解析。
    ``Mcp-Session-Id``（initialize 响应头）保存后每请求回带；
    协商出的协议版本以 ``MCP-Protocol-Version`` 头回带。
    声明 headers 的 ``${VAR}`` 在发请求时展开，声明本身不落
    密钥。错误口径与 stdio 一致：HTTP 层/连接问题 kind=
    transport，JSON-RPC error kind=rpc（哪怕它搭在 4xx 上），
    对端不说 MCP kind=protocol，超时 McpTimeoutError。
    """

    def __init__(self, server_cfg: dict, *,
                 timeout: float | None = None) -> None:
        super().__init__(server_cfg, timeout=timeout)
        if self._cfg["transport"] != "http":
            raise McpError("McpHttpClient 需要 url 声明",
                           server=self.name, kind="config")
        self._started = False
        self._session_id = ""
        self._http_lock = threading.RLock()

    # ── 生命周期 ──────────────────────────────────────────────
    def start(self) -> "McpHttpClient":
        """initialize 握手。失败即尽力终止会话后抛错。"""
        if self._started:
            return self
        self._started = True
        if self.protocol_mode == PROTOCOL_MODE_STATELESS:
            # 2026-07-28 无会话核心：不发 initialize/initialized，
            # 不依赖 Mcp-Session-Id；每个请求自行带版本/_meta。
            self.protocol_version = (
                self.protocol_version or STATELESS_PROTOCOL_VERSION)
            self._meta_enabled = True
            return self
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> None:
        """尽力 DELETE 终止会话（规范可选面）。幂等，永不抛：
        server 不支持回 405、网络已断，都不影响本地收口。"""
        was_started, self._started = self._started, False
        session_id, self._session_id = self._session_id, ""
        if not was_started or not session_id:
            return
        try:
            self._raw_request(
                "DELETE", None, timeout=min(self.timeout, 5.0),
                session_id=session_id)
        except McpError:  # noqa: swallow（终止会话是尽力而为，失败不掩盖调用方已拿到的结果）
            pass

    # ── HTTP 传输核心 ─────────────────────────────────────────
    def _request_headers(self, session_id: str | None = None,
                         rpc_method: str = "",
                         rpc_name: str = "") -> dict:
        headers = {k: _expand_refs(v, server=self.name)
                   for k, v in self._cfg["headers"].items()}
        headers["Accept"] = "application/json, text/event-stream"
        sid = self._session_id if session_id is None else session_id
        # 2026-07-28 已移除协议级会话；无状态模式不再回带 session。
        if sid and not self._meta_enabled:
            headers["Mcp-Session-Id"] = sid
        protocol_version = (
            self.protocol_version
            or self.negotiated_protocol_version
            or PROTOCOL_VERSION)
        if protocol_version:
            headers["MCP-Protocol-Version"] = protocol_version
        # Mcp-Method/Mcp-Name 是 2026-07-28 stateless 的每请求头；
        # legacy/auto 未协商到新版前不发——不发未协商的头，严格
        # server 可能拒未知头（此前 legacy 请求无条件带）。
        if self._meta_enabled and rpc_method:
            headers["Mcp-Method"] = rpc_method
        if self._meta_enabled and rpc_name:
            headers["Mcp-Name"] = rpc_name
        return headers

    @staticmethod
    def _rpc_target_name(payload: dict | None) -> str:
        if not isinstance(payload, dict):
            return ""
        params = payload.get("params")
        if not isinstance(params, dict):
            return ""
        method = str(payload.get("method") or "")
        if method in ("tools/call", "prompts/get"):
            return str(params.get("name") or "")
        if method == "resources/read":
            return str(params.get("uri") or "")
        return ""

    def _raw_request(self, method: str, payload: dict | None, *,
                     timeout: float,
                     session_id: str | None = None,
                     rpc_method: str = "",
                     rpc_name: str = ""):
        """一次 HTTP 往返 → (status, 响应头小写 dict, body bytes)。

        非 2xx 不在这里抛：JSON-RPC error 可能搭在 4xx 上，
        由调用方先解析 body 再定性。连接/超时在此结构化。
        """
        data = None
        headers = self._request_headers(
            session_id,
            rpc_method=rpc_method or str((payload or {}).get("method") or ""),
            rpc_name=rpc_name or self._rpc_target_name(payload))
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode(
                "utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self._cfg["url"], data=data, headers=headers,
            method=method)
        try:
            from agent_stack.ports.httpguard import urlopen_no_redirect
            with urlopen_no_redirect(req, timeout=timeout) as resp:
                # 有界读：远程 server 可用无界响应 OOM 控制面。
                body = resp.read(4 * 1024 * 1024 + 1)
                if len(body) > 4 * 1024 * 1024:
                    raise McpError(
                        "HTTP 响应超过 4MiB 上限", server=self.name)
                return (resp.status,
                        {k.lower(): v for k, v in resp.headers.items()},
                        body)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except OSError:  # noqa: swallow（错误响应体读不到就按空体定性，状态码仍在）
                body = b""
            hdrs = ({k.lower(): v for k, v in exc.headers.items()}
                    if exc.headers else {})
            return exc.code, hdrs, body
        except (TimeoutError, socket.timeout) as exc:
            raise McpTimeoutError(
                f"HTTP 请求超时（{timeout:g}s）：{self._cfg['url']}",
                server=self.name) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise McpTimeoutError(
                    f"HTTP 请求超时（{timeout:g}s）："
                    f"{self._cfg['url']}",
                    server=self.name) from exc
            raise McpError(
                f"连接 MCP server 失败：{exc.reason}"
                f"（{self._cfg['url']}）",
                server=self.name, kind="transport") from exc
        except OSError as exc:
            raise McpError(
                f"HTTP 传输失败：{exc}（{self._cfg['url']}）",
                server=self.name, kind="transport") from exc

    def _post(self, payload: dict, *, timeout: float) -> list[dict]:
        """POST 一条 JSON-RPC 消息 → 响应里的消息列表。

        202/204/空体 → []（通知的正常结局）。JSON 体 → [msg]；
        SSE 体 → 每事件一条。非 2xx：body 里有 JSON-RPC error
        就原样交回上层按 rpc 定性，否则 transport 点名状态码
        （404 且带 session 多半是会话已失效，不自动重连重试——
        tools/call 不幂等，自动重试可能重复执行）。
        """
        status, headers, body = self._raw_request(
            "POST", payload, timeout=timeout)
        sid = headers.get("mcp-session-id", "").strip()
        if sid:
            self._session_id = sid
        messages = self._parse_body(headers, body)
        if 200 <= status < 300:
            return messages
        for msg in messages:
            if "error" in msg and msg.get("id") == payload.get("id"):
                return messages
        note = ""
        if status == 404 and self._session_id:
            note = "（会话可能已失效，需重新 initialize）"
        excerpt = body.decode("utf-8", "replace").strip()[:200]
        raise McpError(
            f"MCP server 回 HTTP {status}{note}"
            + (f"：{excerpt}" if excerpt else ""),
            server=self.name, kind="transport")

    def _parse_body(self, headers: dict, body: bytes) -> list[dict]:
        if not body.strip():
            return []
        ctype = headers.get("content-type", "").lower()
        text = body.decode("utf-8", "replace")
        if "text/event-stream" in ctype:
            return self._parse_sse(text)
        if "json" in ctype or not ctype:
            try:
                msg = json.loads(text)
            except ValueError:
                # 个别 server 不标 content-type 却回 SSE；形状
                # 明确是 data: 行才按 SSE 认，其余是不说 MCP。
                if text.lstrip().startswith(("data:", "event:", ":")):
                    return self._parse_sse(text)
                raise McpError(
                    f"响应不是 JSON 也不是 SSE：{text.strip()[:200]!r}",
                    server=self.name, kind="protocol") from None
            if isinstance(msg, dict):
                return [msg]
            raise McpError(f"响应 JSON 不是对象：{msg!r}",
                           server=self.name, kind="protocol")
        raise McpError(
            f"响应 Content-Type 不是 JSON/SSE：{ctype!r}",
            server=self.name, kind="protocol")

    def _parse_sse(self, text: str) -> list[dict]:
        """SSE 事件流 → JSON-RPC 消息列表。只认 data: 行
        （多行 data 以换行拼接），event/id/retry/注释行忽略；
        data 不是 JSON 对象的事件跳过——流里可能夹心跳。"""
        messages: list[dict] = []
        data_lines: list[str] = []

        def flush() -> None:
            if not data_lines:
                return
            raw = "\n".join(data_lines)
            data_lines.clear()
            try:
                msg = json.loads(raw)
            except ValueError:  # noqa: swallow（非 JSON 的 SSE 事件不是协议消息，跳过等真响应）
                return
            if isinstance(msg, dict):
                messages.append(msg)

        for line in text.splitlines():
            if not line.strip():
                flush()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            # 其余字段（event:/id:/retry:/注释）与本客户端无关
        flush()
        return messages

    # ── JSON-RPC 核心（与 stdio 同语义）───────────────────────
    def _request(self, method: str, params: dict | None = None,
                 *, timeout: float | None = None):
        if not self._started:
            raise McpError("MCP client 未启动或已关闭",
                           server=self.name, kind="transport")
        limit = self.timeout if timeout is None else float(timeout)
        with self._http_lock:
            self._next_id += 1
            req_id = self._next_id
            request_params = self._request_meta(method, params)
            try:
                messages = self._post(
                    {"jsonrpc": "2.0", "id": req_id, "method": method,
                     "params": request_params}, timeout=limit)
            except McpTimeoutError:
                raise McpTimeoutError(
                    f"{method} 超时（{limit:g}s 内无响应）",
                    server=self.name) from None
            answer = None
            for msg in messages:
                if "method" in msg:
                    self._handle_inbound_http(msg, timeout=limit)
                elif msg.get("id") == req_id:
                    answer = msg
                # id 对不上的响应是迟到/串话，不冒充本次答案
            if answer is None:
                raise McpError(
                    f"{method} 响应里没有 id={req_id} 的答案"
                    "（空体/202 只对通知合法）",
                    server=self.name, kind="protocol")
            return self._result_or_raise(method, answer)

    def _handle_inbound_http(self, msg: dict, *, timeout: float) -> None:
        """响应流里夹带的 server 消息：通知收下；反向请求单独
        POST 回 -32601（规范形状），回话失败不拖垮当前请求。"""
        if "id" not in msg:
            self.notifications.append(msg)
            return
        try:
            self._post({"jsonrpc": "2.0", "id": msg["id"],
                        "error": {"code": -32601,
                                  "message": "method not supported "
                                             "by this client"}},
                       timeout=timeout)
        except McpError:  # noqa: swallow（回话失败不掩盖当前请求已拿到的响应）
            pass

    def _notify(self, method: str, params: dict | None = None) -> None:
        if not self._started:
            raise McpError("MCP client 未启动或已关闭",
                           server=self.name, kind="transport")
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params:
            payload["params"] = params
        with self._http_lock:
            messages = self._post(payload, timeout=self.timeout)
        # 202 无体是规范结局；若对端回了 JSON-RPC error，
        # 通知没被接受，诚实抛错不假装握手完成。
        for msg in messages:
            if "error" in msg:
                self._result_or_raise(method, msg)


def discover_tools(server_cfg: dict, *,
                   timeout: float | None = None) -> list[dict]:
    """起会话 → 握手 → tools/list → 关会话。agent 工具面发现
    入口；command/url 声明按形态分发传输，调用方无感。"""
    with McpClient(server_cfg, timeout=timeout) as client:
        return client.list_tools()


def call_tool(server_cfg: dict, name: str,
              arguments: dict | None = None, *,
              timeout: float | None = None) -> dict:
    """起会话 → 握手 → tools/call → 关会话。无状态单次调用入口。"""
    with McpClient(server_cfg, timeout=timeout) as client:
        return client.call_tool(name, arguments)
