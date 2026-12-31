"""acp —— Agent Client Protocol 结构化 agent 驱动（Alma 复用线第一批）。

为什么存在
----------
此前 mte 使用各种 CLI agent 的方式是 argv 模板 + stdout 刮取：
prompt 塞进 argv、会话 id 靠 regex/JSON 字段路径猜、工具调用与
提问/审批在进程内部不可见、完成靠 rc 与文本形状推断。Alma
（yetone/alma，MIT）使用外部 agent 的成熟形状是两层：结构化会话
走 ACP（Agent Client Protocol，JSON-RPC 2.0 over stdio），终端
监督走 herdr。本驱动采纳前者：initialize 能力协商 → session/new
或 session/load → session/prompt，期间 session/update 事件流
（消息块、tool_call、plan、usage）结构化回收，
session/request_permission 进 mte 自己的 tool approval。

边界（不变量不破）
------------------
- 程序仍掌握拆分/预算/验证/合并/交付；ACP 只是一轮会话的传输。
- clientCapabilities 明确不提供 fs/terminal：agent 用自己的工具
  在 mte sandbox 内工作，ACP 不成为沙箱绕过通道；agent 反向
  请求 fs/terminal/elicitation 一律 method-not-found 拒绝并留痕。
- permission 默认 ask：进 tool_approval（硬黑名单优先、decision
  gate 裁决）；只选 allow_once / reject_once，永不选 allow_always
  形成 blanket 放行（Alma 的 auto-approve 默认明确拒绝采纳）。
  无人值守可显式 permission_mode="allow"，仍受硬黑名单约束。
- session/load 失败不静默新开会话（那会丢上下文还假装续跑）；
  显式 resume_fallback_new=true 才降级并在 meta 标注。
- 未知 stopReason / 空输出 / 协议形状错误一律 rc=1 如实失败；
  usage 只认 agent 明报的 input/output tokens，usage_update 的
  context used 只进 meta，不冒充结算用量。

启动命令：opts.command（字符串或 argv 数组）+ opts.args；缺省按
驱动名查 PRESETS（Alma 的 ACP 预设表形状）或 manifest 的
acp_command。不自动下载/执行 vendor installer（npx -y 拉包
同理）：adapter 没装就明确报错并给 install hint。
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

from agent_stack import __version__ as _SYSTEM_VERSION
from agent_stack.agents.drivers.base import RunRequest, RunResult

PROTOCOL = "agent-client-protocol/v1"
PROTOCOL_VERSION = 1

#: 已知 ACP 启动预设（命令形状来自 Alma acp-launch 预设表与各
#: agent 官方 ACP 入口；adapter 本体由用户安装，系统不代装）。
PRESETS: dict[str, dict] = {
    "claude": {"argv": ["acp-extension-claude"],
               "install_hint": "npm install -g acp-extension-claude"},
    "codex": {"argv": ["codex-acp"],
              "install_hint": "npm install -g @agentclientprotocol/codex-acp"},
    "gemini": {"argv": ["gemini", "--experimental-acp"],
               "install_hint": "npm install -g @google/gemini-cli"},
    "opencode": {"argv": ["opencode", "acp"],
                 "install_hint": "npm install -g opencode-ai"},
    "goose": {"argv": ["goose", "acp"],
              "install_hint": "安装 goose 后以 goose acp 启动"},
    "qwen": {"argv": ["qwen", "--acp"],
             "install_hint": "npm install -g @qwen-code/qwen-code"},
    "kimi": {"argv": ["kimi", "acp"],
             "install_hint": "安装 Kimi Code CLI 后以 kimi acp 启动"},
    "copilot": {"argv": ["copilot", "--acp", "--stdio"],
                "install_hint": "安装 GitHub Copilot CLI 后以 copilot --acp 启动"},
    "agy": {"argv": ["agy", "acp"],
            "install_hint": "安装 Antigravity CLI 后先在终端 agy 登录"},
}

_MAX_LINE = 4 * 1024 * 1024
_MAX_EVENTS = 200
_MAX_STDERR = 8000


class AcpError(RuntimeError):
    """ACP 协议/传输错误：如实失败，不归为 agent 产物缺陷。"""


def preset_argv(name: str) -> list[str] | None:
    preset = PRESETS.get(str(name or "").strip().lower())
    return list(preset["argv"]) if preset else None


def resolve_argv(name: str, opts: dict) -> list[str]:
    """驱动条目 → ACP 启动 argv。command 可为字符串或 argv 数组。"""
    command = opts.get("command")
    args = opts.get("args") or []
    if isinstance(args, str):
        args = [args]
    if not isinstance(args, list) or not all(
            isinstance(a, str) for a in args):
        raise AcpError("acp 驱动 args 必须是字符串数组")
    if isinstance(command, list):
        if not command or not all(isinstance(c, str) and c for c in command):
            raise AcpError("acp 驱动 command 数组必须是非空字符串数组")
        return [*command, *args]
    if isinstance(command, str) and command.strip():
        return [command.strip(), *args]
    preset = preset_argv(name)
    if preset:
        return [*preset, *args]
    # 无预设时驱动名本身即 ACP 二进制名（新 agent 不改核心代码）；
    # 二进制不存在在 spawn 时明确报错，不在这里假装可用。
    return [str(name), *args]


def _text_of(content) -> str:
    if isinstance(content, dict) and content.get("type") == "text":
        return str(content.get("text") or "")
    if isinstance(content, list):
        return "".join(_text_of(c) for c in content)
    return ""


class _Connection:
    """一条 ACP stdio 连接：NDJSON 帧、id 匹配、事件与反向请求分发。"""

    def __init__(self, proc, *, on_permission, deadline: float):
        self.proc = proc
        self.on_permission = on_permission
        self.deadline = deadline
        self._next_id = 0
        self._lines: queue.Queue = queue.Queue()
        self._stderr: list[str] = []
        self.events: list[dict] = []
        self.output_chunks: list[dict] = []
        self.events_dropped = 0
        self.rejected_methods: list[str] = []
        self._reader = threading.Thread(
            target=self._read_stdout, daemon=True)
        self._reader.start()
        self._err_reader = threading.Thread(
            target=self._read_stderr, daemon=True)
        self._err_reader.start()

    def _read_stdout(self) -> None:
        try:
            for line in self.proc.stdout:
                if len(line) > _MAX_LINE:
                    self._lines.put(AcpError("ACP 帧超过 4MiB 上限"))
                    return
                line = line.strip()
                if line:
                    self._lines.put(line)
        except Exception as exc:  # noqa: swallow（读端故障经队列上报）
            self._lines.put(AcpError(f"ACP stdout 读取失败：{exc}"))
        finally:
            self._lines.put(None)

    def _read_stderr(self) -> None:
        try:
            for line in self.proc.stderr:
                if sum(len(s) for s in self._stderr) < _MAX_STDERR:
                    self._stderr.append(line)
        except Exception:  # noqa: swallow（stderr 只是诊断材料）
            pass

    def stderr_tail(self) -> str:
        return "".join(self._stderr)[-_MAX_STDERR:].strip()

    def _send(self, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False)
        try:
            self.proc.stdin.write(raw + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise AcpError(f"ACP 写入失败（agent 可能已退出）：{exc}") from exc

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _reply(self, req_id, result=None, error=None) -> None:
        payload = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        self._send(payload)

    def _handle_server_request(self, msg: dict) -> None:
        method = str(msg.get("method") or "")
        if method == "session/request_permission":
            outcome = self.on_permission(msg.get("params") or {})
            self._reply(msg.get("id"), result={"outcome": outcome})
            return
        # fs/terminal/elicitation 等反向能力未声明提供：明确拒绝，
        # 不让 agent 把 mte 当文件/终端服务绕过 sandbox。
        self.rejected_methods.append(method)
        self._reply(msg.get("id"), error={
            "code": -32601,
            "message": f"mte ACP client 不提供 {method} 能力"})

    def request(self, method: str, params: dict, *,
                collect: bool = False) -> dict:
        """发请求并等响应；期间的 update 事件与反向请求就地处理。"""
        self._next_id += 1
        req_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": req_id,
                    "method": method, "params": params})
        while True:
            left = self.deadline - time.time()
            if left <= 0:
                raise TimeoutError(f"ACP {method} 超出时间预算")
            try:
                item = self._lines.get(timeout=min(left, 1.0))
            except queue.Empty:
                if self.proc.poll() is not None:
                    raise AcpError(
                        f"ACP agent 在 {method} 响应前退出"
                        f"（rc={self.proc.returncode}）"
                        + (f"：{self.stderr_tail()[-300:]}"
                           if self.stderr_tail() else ""))
                continue
            if item is None:
                raise AcpError(
                    f"ACP agent 关闭了 stdout（{method} 未响应）"
                    + (f"：{self.stderr_tail()[-300:]}"
                       if self.stderr_tail() else ""))
            if isinstance(item, AcpError):
                raise item
            try:
                msg = json.loads(item)
            except ValueError:
                # 非 JSON 行是 adapter 的日志噪声：记录不吞，但不
                # 当协议帧解析（与 CLI json_output 透传同口径）。
                if len(self.events) < _MAX_EVENTS:
                    self.events.append(
                        {"sessionUpdate": "_non_json_line",
                         "text": item[:200]})
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("method") and "id" in msg:
                self._handle_server_request(msg)
                continue
            if msg.get("method") == "session/update":
                if collect:
                    update = (msg.get("params") or {}).get("update") or {}
                    if isinstance(update, dict):
                        # 输出 chunk 是交付物本身，永不因诊断事件上限被丢；
                        # 上限只约束诊断事件表（tool/plan/usage 等）。
                        if update.get("sessionUpdate") in (
                                "agent_message_chunk",
                                "agent_thought_chunk"):
                            self.output_chunks.append(update)
                        elif len(self.events) < _MAX_EVENTS:
                            self.events.append(update)
                        else:
                            self.events_dropped += 1
                continue
            if msg.get("id") == req_id:
                if isinstance(msg.get("error"), dict):
                    err = msg["error"]
                    raise AcpError(
                        f"ACP {method} 被 agent 拒绝："
                        f"[{err.get('code')}] {err.get('message')}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}
            # 其他 id 的响应/通知：不属于本次请求，忽略不误判。


def _classify_acp_updates(conn) -> tuple[list, list, list, list, object,
                                         "int | None"]:
    """把连接期间累计的输出流分类为正文/思考/工具调用/文件/计划/用量。"""
    chunks, thoughts, tool_calls, files = [], [], [], []
    plan = None
    context_used = None
    for update in conn.output_chunks + conn.events:
        kind = str(update.get("sessionUpdate") or "")
        if kind == "agent_message_chunk":
            chunks.append(_text_of(update.get("content")))
        elif kind == "agent_thought_chunk":
            thoughts.append(_text_of(update.get("content")))
        elif kind in ("tool_call", "tool_call_update"):
            tool_calls.append({
                "id": str(update.get("toolCallId") or ""),
                "title": str(update.get("title") or "")[:200],
                "kind": str(update.get("kind") or ""),
                "status": str(update.get("status") or "")})
            for loc in update.get("locations") or []:
                if isinstance(loc, dict) and loc.get("path"):
                    files.append(str(loc["path"]))
        elif kind == "plan":
            plan = update.get("entries")
        elif kind == "usage_update":
            if isinstance(update.get("used"), (int, float)):
                context_used = int(update["used"])
    return chunks, thoughts, tool_calls, files, plan, context_used


def _acp_usage(result) -> tuple[int, int]:
    usage = result.get("usage") or {}
    tin = int(usage.get("inputTokens") or 0) \
        if isinstance(usage, dict) else 0
    tout = int(usage.get("outputTokens") or 0) \
        if isinstance(usage, dict) else 0
    return tin, tout


class AcpDriver:
    """ACP 驱动。构造参数来自 config/agents.json 的驱动条目。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.opts = opts
        self.argv = resolve_argv(name, opts)
        self.default_model = str(opts.get("model") or "")
        self.timeout_s = max(1, int(opts.get("timeout_s") or 900))
        mode = str(opts.get("permission_mode") or "ask").strip().lower()
        if mode not in ("ask", "allow", "deny"):
            raise AcpError(
                f"acp permission_mode 只认 ask/allow/deny（实际 {mode!r}）")
        self.permission_mode = mode
        self.auth_method = str(opts.get("auth_method") or "")
        self.resume_fallback_new = bool(opts.get("resume_fallback_new"))
        mcp = opts.get("mcp_servers") or []
        if not isinstance(mcp, list) or not all(
                isinstance(m, dict) for m in mcp):
            raise AcpError("acp mcp_servers 必须是对象数组")
        self.mcp_servers = mcp
        env_names = opts.get("env_names") or []
        if not isinstance(env_names, list) or not all(
                isinstance(n, str) and n for n in env_names):
            raise AcpError("acp env_names 必须是环境变量名数组")
        self.env_names = env_names
        self.visible_paths = [str(p) for p in
                              (opts.get("visible_paths") or [])]
        self.sandbox_opt = opts.get("sandbox")
        self._permission_log: list[dict] = []

    # ── 权限 ──────────────────────────────────────────────────────
    def _permission_outcome(self, req: RunRequest, params: dict) -> dict:
        tool_call = params.get("toolCall") or {}
        options = [o for o in (params.get("options") or [])
                   if isinstance(o, dict)]
        title = str(tool_call.get("title") or "")
        kind = str(tool_call.get("kind") or "")
        raw_input = tool_call.get("rawInput")
        arguments = raw_input if isinstance(raw_input, dict) else {
            "command": title} if title else {}
        tool_name = kind or title or "acp_tool"

        def pick(want_kind: str) -> dict | None:
            for opt in options:
                if str(opt.get("kind") or "") == want_kind:
                    return {"outcome": "selected",
                            "optionId": str(opt.get("optionId") or "")}
            return None

        from agent_stack.agents import tool_approval as TA
        hard = TA.hard_deny_reason(tool_name, arguments)
        if hard:
            TA.audit_hard_deny(tool_name, hard, {
                "topic": req.topic, "key": req.key, "role": req.role})
            decision, allowed = "hard-deny", False
        elif self.permission_mode == "deny":
            decision, allowed = "policy-deny", False
        elif self.permission_mode == "allow":
            decision, allowed = "policy-allow", True
        else:
            outcome = TA.request_approval(tool_name, arguments, {
                "topic": req.topic, "key": req.key, "role": req.role})
            decision, allowed = outcome.decision, outcome.allowed
        self._permission_log.append({
            "tool": tool_name, "title": title[:200],
            "decision": decision, "allowed": allowed})
        if allowed:
            # 永不选 allow_always：批准只对这一次调用有效。
            return pick("allow_once") or {"outcome": "cancelled"}
        return pick("reject_once") or {"outcome": "cancelled"}

    # ── 进程与沙箱 ────────────────────────────────────────────────
    def _spawn(self, req: RunRequest, deadline: float):
        exe = self.argv[0]
        found = shutil.which(exe) if "/" not in exe else (
            exe if os.access(Path(exe).expanduser(), os.X_OK) else None)
        if not found:
            hint = (PRESETS.get(self.name.lower()) or {}).get(
                "install_hint", "")
            raise AcpError(
                f"ACP agent 命令不存在或不可执行：{exe}"
                + (f"（{hint}）" if hint else
                   "（在 config/agents.json 写 command 指向已装 adapter）"))
        argv = [found, *self.argv[1:]]
        declared_env = {n: os.environ[n] for n in self.env_names
                        if n in os.environ}
        from agent_stack.core import sandbox_policy as SP
        enabled, required, _reason = SP.decision()
        if isinstance(self.sandbox_opt, bool):
            enabled = self.sandbox_opt
            required = required and enabled
        note = "sandbox=off（配置显式关闭）" if not enabled else ""
        if enabled:
            from agent_stack.runtime import sandbox as SANDBOX
            visible = tuple(Path(p).expanduser()
                            for p in self.visible_paths
                            if Path(p).expanduser().exists())
            argv, note = SANDBOX.wrap_argv(
                argv, Path(req.cwd), read_only_paths=visible,
                allow_network=True, env=declared_env or None)
            if required and "未隔离" in note:
                raise AcpError(
                    f"ACP agent 沙箱不可用且策略要求隔离，拒绝裸跑：{note}")
        env = None if enabled else {**os.environ, **declared_env}
        proc = subprocess.Popen(
            argv, cwd=str(req.cwd), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            env=env, start_new_session=(os.name != "nt"))
        return proc, note

    @staticmethod
    def _terminate(proc) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), 15)
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), 9)
                else:
                    proc.kill()
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
            proc.wait(timeout=5)

    # ── 会话生命周期分步（run 的组成部分） ────────────────────────
    def _authenticate(self, conn, auth_methods) -> None:
        if auth_methods and self.auth_method:
            conn.request("authenticate",
                         {"methodId": self.auth_method})

    def _open_session(self, req, conn, caps, meta) -> tuple[str, bool]:
        """resume 能力协商 + load/new 二选一；返回 (session_id, resumed)。"""
        session_params = {"cwd": str(Path(req.cwd).resolve()),
                          "mcpServers": self.mcp_servers}
        resumed = False
        session_id = ""
        if req.resume and caps.get("loadSession"):
            try:
                conn.request("session/load", {
                    **session_params, "sessionId": req.resume})
                session_id, resumed = req.resume, True
            except AcpError:
                if not self.resume_fallback_new:
                    raise
                meta["resume_degraded"] = "load_failed_new_session"
        elif req.resume:
            if not self.resume_fallback_new:
                raise AcpError(
                    "agent 未声明 loadSession 能力，无法续跑 "
                    f"{req.resume!r}；拒绝静默新开"
                    "（显式 resume_fallback_new=true 才降级）")
            meta["resume_degraded"] = "load_unsupported_new_session"
        if not session_id:
            created = conn.request("session/new", session_params)
            session_id = str(created.get("sessionId") or "")
            if not session_id:
                raise AcpError("session/new 未返回 sessionId")
            meta["session_models"] = created.get("models") or {}
            meta["session_modes"] = created.get("modes") or {}
            meta["session_config_options"] = \
                created.get("configOptions") or []
        meta["resumed"] = resumed
        return session_id, resumed

    def _set_session_model(self, conn, session_id, model, meta) -> None:
        if not model:
            return
        # Alma 实证：新 agent 只认 session/set_config_option 的
        # category=model 选项，session/set_model 是 legacy 不稳定面。
        # 优先已声明的 config option，其次 legacy set_model。
        config_id = ""
        for opt in meta.get("session_config_options") or []:
            if isinstance(opt, dict) and \
                    opt.get("category") == "model" and opt.get("id"):
                config_id = str(opt["id"])
                break
        try:
            if config_id:
                conn.request("session/set_config_option", {
                    "sessionId": session_id,
                    "configId": config_id, "value": model})
                meta["model_set_via"] = "config_option"
            else:
                conn.request("session/set_model", {
                    "sessionId": session_id, "modelId": model})
                meta["model_set_via"] = "set_model"
            meta["model_set"] = model
        except AcpError as exc:
            # 模型没设上必须显形，不能假装用了指定模型。
            meta["model_set_failed"] = str(exc)[:300]

    def _cancel_on_timeout(self, conn, session_id) -> None:
        if conn is not None and session_id:
            try:
                conn.notify("session/cancel",
                            {"sessionId": session_id})
            except AcpError:  # noqa: swallow（cancel 通知发不出去也继续收尸，进程终止才是超时收口）
                pass

    # ── 主入口 ────────────────────────────────────────────────────
    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        budget = int(req.timeout or self.timeout_s)
        deadline = started + budget
        self._permission_log = []
        meta: dict = {"protocol": PROTOCOL, "argv": self.argv,
                      "permission_mode": self.permission_mode}
        proc = None
        conn = None
        session_id = ""
        try:
            proc, note = self._spawn(req, deadline)
            meta["sandbox"] = note
            conn = _Connection(
                proc, deadline=deadline,
                on_permission=lambda p: self._permission_outcome(req, p))
            init = conn.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False},
                "clientInfo": {"name": "mte", "version": _SYSTEM_VERSION}})
            version = init.get("protocolVersion")
            if version != PROTOCOL_VERSION:
                raise AcpError(
                    f"ACP 协议版本不兼容：agent 回 {version!r}，"
                    f"本驱动只说 v{PROTOCOL_VERSION}")
            caps = init.get("agentCapabilities") or {}
            meta["agent_capabilities"] = caps
            meta["agent_info"] = init.get("agentInfo") or {}
            self._authenticate(conn, init.get("authMethods") or [])
            session_id, _resumed = self._open_session(req, conn, caps, meta)
            model = req.model or self.default_model
            self._set_session_model(conn, session_id, model, meta)
            result = conn.request("session/prompt", {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": req.prompt}]},
                collect=True)
            return self._result(req, conn, result, session_id, model,
                                meta, started)
        except TimeoutError as exc:
            self._cancel_on_timeout(conn, session_id)
            return RunResult(
                rc=124, session_id=session_id,
                elapsed=round(time.time() - started, 1),
                error=str(exc), meta=meta)
        except AcpError as exc:
            return RunResult(
                rc=1, session_id=session_id,
                elapsed=round(time.time() - started, 1),
                error=str(exc), meta=meta)
        finally:
            if proc is not None:
                self._terminate(proc)

    def _result(self, req, conn, result, session_id, model, meta,
                started) -> RunResult:
        chunks, thoughts, tool_calls, files, plan, context_used = \
            _classify_acp_updates(conn)
        tin, tout = _acp_usage(result)
        out = "".join(chunks).strip()
        stop = str(result.get("stopReason") or "")
        meta.update({
            "stop_reason": stop, "tool_calls": tool_calls[:50],
            "permission_decisions": list(self._permission_log),
            "rejected_client_methods": list(conn.rejected_methods),
            "context_used": context_used,
            "usage_known": bool(tin or tout),
            "thought_chars": sum(len(t) for t in thoughts),
            "diagnostic_events_dropped": conn.events_dropped})
        if plan is not None:
            meta["plan"] = plan
        elapsed = round(time.time() - started, 1)
        if stop != "end_turn":
            return RunResult(
                rc=1, out=out, model=model, session_id=session_id,
                input_tokens=tin, output_tokens=tout, elapsed=elapsed,
                error=f"ACP turn 以 {stop or '未知 stopReason'} 结束，"
                      "不算完成", files=sorted(set(files)), meta=meta)
        if not out:
            return RunResult(
                rc=1, model=model, session_id=session_id,
                input_tokens=tin, output_tokens=tout, elapsed=elapsed,
                error="EMPTY: ACP turn 正常结束但无 agent_message_chunk 正文",
                files=sorted(set(files)), meta=meta)
        return RunResult(
            rc=0, out=out, model=model, session_id=session_id,
            input_tokens=tin, output_tokens=tout, elapsed=elapsed,
            files=sorted(set(files)),
            conversation=[{"role": "assistant", "content": out}],
            meta=meta)


__all__ = ["AcpDriver", "AcpError", "PRESETS", "PROTOCOL",
           "preset_argv", "resolve_argv"]
