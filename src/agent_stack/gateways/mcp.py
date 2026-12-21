"""MCP 工具协议客户端 —— stdio 传输的 JSON-RPC 2.0（纯标准库）。

为什么存在
----------
系统只认协议、不绑定厂商：模型供给交给 magpie/LiteLLM 聚合网关
（gateways/model/external_gateway），工具供给同理交给 MCP
（Model Context Protocol）server。任何说 MCP 的工具服务
（filesystem / git / 数据库 / 浏览器……）只要在配置里声明
command/args/env，agent 工具面就能发现并调用它的工具，
不为每个工具写一份适配代码，也不引入第三方 SDK 依赖
（4GB 设备上每多一个依赖都是一种风险，见 pyproject）。

协议面（请求 protocolVersion 2024-11-05，stdio 传输）
-------------------------------------------------
- 一行一条 JSON 消息（换行分隔，消息内不得含裸换行）；
- ``initialize`` 握手 → ``notifications/initialized`` 通知；
  协商接受对端返回的 ``protocolVersion`` 并记录（版本不同不硬
  失败——新版 server 说旧方言通常仍可通话；缺失才算不对端）；
- ``tools/list``（跟随 ``nextCursor`` 分页）/ ``tools/call``；
- 请求 id 单调递增、响应按 id 匹配：通知与迟到响应不冒充
  当前请求的答案；server 反向发来的请求（sampling 等本客户端
  不支持的能力）回 ``-32601``，不让对端挂死等待；
- 每请求超时；错误结构化为 :class:`McpError`（带 code/server/
  kind），不把 JSON-RPC 错误压成一句字符串；
- 进程清理：关 stdin → 宽限期 → 终止进程树 → 强杀，
  npx 之类会再拉起子进程的启动器不留孤儿。

配置声明（``config/agents.json``，样例见 agents.example.json）::

    {"mcp_servers": {
        "filesystem": {"command": "npx",
                       "args": ["-y",
                                "@modelcontextprotocol/server-filesystem",
                                "."],
                       "env": {}, "timeout_s": 30}}}

``enabled: false`` 的条目在 :func:`load_mcp_servers` 时跳过
（样例默认关，免得复制样例就自动拉起外部进程）。

子进程环境是**白名单**：只传 PATH/HOME/语言/临时目录等运行必需
项 + 声明里显式写的 ``env``，宿主的模型密钥等一律不继承——外部
工具进程没理由拿到全套凭据。声明值里可用 ``${VAR}`` 显式引用
宿主环境变量（如 ``"env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"}``），
写了才给；未写引用的宿主变量对子进程不存在。

高层函数 :func:`discover_tools` / :func:`call_tool` 每次调用
起一个新进程、用完即关：无连接池、无常驻状态，失败不留残局。
需要连续多次调用同一 server 时用 :class:`McpClient` 上下文。
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque

from agent_stack import __version__ as _SYSTEM_VERSION
from agent_stack.ports import process as _process

__all__ = [
    "PROTOCOL_VERSION", "McpError", "McpTimeoutError", "McpClient",
    "load_mcp_servers", "discover_tools", "call_tool",
]

PROTOCOL_VERSION = "2024-11-05"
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
    "TMPDIR", "TEMP", "TMP", "TZ",
    # Windows 必需项（缺 SystemRoot/USERPROFILE 多数启动器直接起不来）
    "SystemRoot", "SYSTEMROOT", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PATHEXT", "COMSPEC", "WINDIR",
)
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _child_env(declared: dict) -> dict:
    """白名单基础环境 + 声明 env（``${VAR}`` 显式引用宿主变量）。

    引用展开发生在启动时而非归一化时：声明 dict 本身不落密钥值，
    缓存键/审计看到的仍是 ``${VAR}`` 形状。引用的变量不存在时
    展开为空串（shell 语义），server 拿空凭据会自己报错留痕，
    不在这里猜一个默认值。
    """
    env = {k: os.environ[k] for k in _BASE_ENV_KEYS if k in os.environ}
    for key, value in (declared or {}).items():
        env[str(key)] = _ENV_REF_RE.sub(
            lambda m: os.environ.get(m.group(1), ""), str(value))
    return env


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


def _normalize(name: str, raw) -> dict:
    """一条 server 声明 → 归一化 dict。非法即 McpError(config)，
    fail-closed：不猜 command、不静默丢参数。"""
    if not isinstance(raw, dict):
        raise McpError(f"mcp_servers.{name} 必须是对象",
                       server=name, kind="config")
    command = raw.get("command")
    if not isinstance(command, str) or not command.strip():
        raise McpError(f"mcp_servers.{name}.command 缺失或为空",
                       server=name, kind="config")
    args = raw.get("args") or []
    if not isinstance(args, list) or not all(
            isinstance(a, str) for a in args):
        raise McpError(f"mcp_servers.{name}.args 必须是字符串数组",
                       server=name, kind="config")
    env = raw.get("env") or {}
    if not isinstance(env, dict):
        raise McpError(f"mcp_servers.{name}.env 必须是对象",
                       server=name, kind="config")
    try:
        timeout_s = float(raw.get("timeout_s") or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        raise McpError(f"mcp_servers.{name}.timeout_s 不是数字",
                       server=name, kind="config") from None
    if timeout_s <= 0:
        raise McpError(f"mcp_servers.{name}.timeout_s 必须为正数",
                       server=name, kind="config")
    cwd = raw.get("cwd") or ""
    if not isinstance(cwd, str):
        raise McpError(f"mcp_servers.{name}.cwd 必须是字符串",
                       server=name, kind="config")
    return {
        "name": name,
        "command": os.path.expanduser(command.strip()),
        "args": [os.path.expanduser(a) for a in args],
        "env": {str(k): str(v) for k, v in env.items()},
        "cwd": os.path.expanduser(cwd) if cwd else "",
        "timeout_s": timeout_s,
    }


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
    """一个 MCP server 子进程的会话。用法::

        with McpClient(server_cfg) as client:
            tools = client.list_tools()
            result = client.call_tool("read_file", {"path": "x"})

    ``server_cfg`` 是 load_mcp_servers 归一化后的条目，或同形状的
    原始声明 dict（带 command/args/env，可带 name）。
    """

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
        self.notifications: list[dict] = []
        self.server_info: dict = {}
        self.server_capabilities: dict = {}
        # 请求的版本是 PROTOCOL_VERSION；这里记协商结果（对端返回
        # 什么用什么），两者不同不失败，调用方可据此判断方言。
        self.protocol_version: str = ""
        self.negotiated_protocol_version: str = ""

    # ── 生命周期 ──────────────────────────────────────────────
    def start(self) -> "McpClient":
        """拉起子进程并完成 initialize 握手。失败即清理进程后抛错。"""
        if self._proc is not None:
            return self
        env = _child_env(self._cfg["env"])
        argv = [self._cfg["command"], *self._cfg["args"]]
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
                cwd=self._cfg["cwd"] or None, text=True,
                encoding="utf-8", errors="replace", bufsize=1,
                **popen_kw)
        except OSError as exc:
            raise McpError(f"启动 MCP server 失败：{exc}",
                           server=self.name, kind="transport") from exc
        for stream, sink in ((self._proc.stdout, self._pump_stdout),
                             (self._proc.stderr, self._pump_stderr)):
            threading.Thread(target=sink, args=(stream,),
                             daemon=True).start()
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
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method,
                    "params": params or {}})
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
            "protocolVersion": PROTOCOL_VERSION,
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


def discover_tools(server_cfg: dict, *,
                   timeout: float | None = None) -> list[dict]:
    """起进程 → 握手 → tools/list → 关进程。agent 工具面发现入口。"""
    with McpClient(server_cfg, timeout=timeout) as client:
        return client.list_tools()


def call_tool(server_cfg: dict, name: str,
              arguments: dict | None = None, *,
              timeout: float | None = None) -> dict:
    """起进程 → 握手 → tools/call → 关进程。无状态单次调用入口。"""
    with McpClient(server_cfg, timeout=timeout) as client:
        return client.call_tool(name, arguments)
