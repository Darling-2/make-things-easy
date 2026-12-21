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

协议面（protocolVersion 2024-11-05，stdio 传输）
-------------------------------------------------
- 一行一条 JSON 消息（换行分隔，消息内不得含裸换行）；
- ``initialize`` 握手 → ``notifications/initialized`` 通知；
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
                                "/data/docs"],
                       "env": {}, "timeout_s": 30,
                       "allowed_tools": ["write_file"],
                       "sandbox_paths": ["/data/docs"],
                       "read_only_paths": [],
                       "allow_network": false}}}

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

``enabled: false`` 的条目在 :func:`load_mcp_servers` 时跳过
（样例默认关，免得复制样例就自动拉起外部进程）。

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
from pathlib import Path

from agent_stack.ports import process as _process

__all__ = [
    "PROTOCOL_VERSION", "McpError", "McpTimeoutError", "McpClient",
    "load_mcp_servers", "discover_tools", "call_tool",
    "ALLOW_UNSANDBOXED_ENV",
]

#: 运维显式 opt-in 降级开关：无 bwrap 裸跑 / netns 不可用时
#: 文件系统隔离但网络未隔离。默认关 = 拒绝启动（fail-closed）。
ALLOW_UNSANDBOXED_ENV = "AGENT_STACK_ALLOW_UNSANDBOXED_MCP"

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "agent-stack", "version": "1"}
DEFAULT_TIMEOUT_S = 30.0
_CLOSE_GRACE_S = 2.0
_STDERR_TAIL_LINES = 20
_EOF = object()  # reader 线程的结束哨兵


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
    allowed_tools = raw.get("allowed_tools") or []
    if not isinstance(allowed_tools, list) or not all(
            isinstance(t, str) and t.strip() for t in allowed_tools):
        raise McpError(
            f"mcp_servers.{name}.allowed_tools 必须是非空字符串数组",
            server=name, kind="config")
    path_fields: dict[str, list[str]] = {}
    for field in ("sandbox_paths", "read_only_paths"):
        value = raw.get(field) or []
        if not isinstance(value, list) or not all(
                isinstance(t, str) and t.strip() for t in value):
            raise McpError(
                f"mcp_servers.{name}.{field} 必须是非空字符串数组",
                server=name, kind="config")
        path_fields[field] = [os.path.expanduser(t.strip())
                              for t in value]
    allow_network = raw.get("allow_network", False)
    if not isinstance(allow_network, bool):
        raise McpError(
            f"mcp_servers.{name}.allow_network 必须是布尔值",
            server=name, kind="config")
    return {
        "name": name,
        "command": os.path.expanduser(command.strip()),
        "args": [os.path.expanduser(a) for a in args],
        "env": {str(k): str(v) for k, v in env.items()},
        "cwd": os.path.expanduser(cwd) if cwd else "",
        "timeout_s": timeout_s,
        "allowed_tools": [t.strip() for t in allowed_tools],
        "sandbox_paths": path_fields["sandbox_paths"],
        "read_only_paths": path_fields["read_only_paths"],
        "allow_network": allow_network,
    }


#: server 子进程可继承的宿主环境白名单：只给运行必需的定位/语言/
#: 临时目录项。GATEWAY_KEY、DASH_TOKEN、云厂商 key 等一律不带——
#: server 要什么密钥，由配置 ``env`` 显式声明（声明即授权）。
_ENV_ALLOWLIST = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM",
    "TMPDIR", "USER", "LOGNAME",
    # Windows 启动器（npx.cmd 等）必需项
    "SystemRoot", "WINDIR", "ComSpec", "PATHEXT", "APPDATA",
    "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP",
)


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

    默认 bwrap 最小可见（见模块 docstring）；无 bwrap / netns
    不可用且未声明 allow_network 时拒绝启动，运维 opt-in 才降级
    并落事件。声明 env 先展开引用，展开失败在此 fail-closed。
    """
    from agent_stack.runtime import sandbox as SANDBOX

    declared = _expand_env(cfg["env"], server=cfg["name"])
    inner = [cfg["command"], *cfg["args"]]
    cwd_declared = cfg["cwd"] or ""
    if not SANDBOX.BWRAP:
        if not _unsandboxed_opt_in():
            raise McpError(
                "MCP server 沙箱不可用（未安装 bwrap），拒绝启动；"
                f"运维确需裸跑请设 {ALLOW_UNSANDBOXED_ENV}=1",
                server=cfg["name"], kind="transport")
        SANDBOX.emit_degraded(
            "sandbox.mcp.degraded",
            [f"{cfg['name']} server 无 bwrap，运维 opt-in 裸跑"],
            fallback="unsandboxed-opt-in")
        return (inner, _server_env(declared), cwd_declared or None,
                "未隔离（运维 opt-in 裸跑）")
    # 工作目录：声明了 cwd 才给它（可写绑定）；没声明时沙箱内
    # 落 /tmp/home（tmpfs），宿主 cwd 不因此可见。
    def _abs(raw: str) -> Path:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else Path.cwd() / path

    wd = _abs(cwd_declared) if cwd_declared else Path(SANDBOX.SANDBOX_HOME)
    writable = [_abs(p) for p in cfg["sandbox_paths"]]
    if cwd_declared and wd not in writable:
        writable.append(wd)
    try:
        argv, note = SANDBOX.wrap_overlay_session(
            inner, wd=wd,
            read_only_paths=tuple(_abs(p)
                                  for p in cfg["read_only_paths"]),
            writable_paths=tuple(writable),
            hide_paths=SANDBOX.secret_partition_paths(
                Path(__file__).resolve().parents[3]),
            env=declared,
            allow_network=bool(cfg["allow_network"]),
            label=f"mcp-{cfg['name']}")
    except (SANDBOX.SandboxUnavailable, ValueError) as exc:
        raise McpError(f"MCP server 沙箱构造失败：{exc}",
                       server=cfg["name"], kind="config") from exc
    if note.startswith("未隔离"):
        # wrap_overlay 只在 enabled=False/无 bwrap 时这样返回；
        # 上面已挡无 bwrap，这里是防御性 fail-closed。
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
        self.sandbox_note: str = ""
        self.notifications: list[dict] = []
        self.server_info: dict = {}
        self.server_capabilities: dict = {}
        self.protocol_version: str = ""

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
        self.protocol_version = str(result.get("protocolVersion") or "")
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
