"""api_agent —— 只有模型 API 时的默认 agent。

定位
----
“壳”（`agents/shell.py`）里指定了 agent，就用那个 agent；如果没有指定
agent、只给了一个模型 API，就用这里的默认 agent：系统把角色提示词交给
它，它调用 API 拿结果。这样“只换 API、不换系统”与“换 agent、不换系统”
是同一件事。

工具能力是**显式开关**，默认 `tools: "none"`：

    none   纯模型调用（规划/审查/汇总这类不需要动手的角色）
    files  read_file / write_file / list_dir，路径限制在 cwd 内
    full   files + run_command（命令带超时，输出截断）

`run_command` 不是裸 shell：命令经 `runtime.sandbox.wrap` 包裹——
默认拒绝最小可见（tmpfs 根 + 系统必需 + Python 前缀，workspace
可写、`.git` 只读、pydeps 可写），默认不联网；执行走
`ports/exec`（超时杀进程组 + rlimit 资源限额 + 输出上限）。
不可沙箱时（没装 bwrap、netns 不可用等）明确降级：obslog
`sandbox.api_agent.degraded` 事件 + 工具结果里标注「沙箱降级」，
不假装已隔离；沙箱拒绝（如 workspace 为根目录）则不执行。

默认 agent 不假装自己是完整的外部 agent：它不联网、不装依赖、不越界。
需要这些能力时，把壳里的 `agent` 指向真正的 agent（CLI / HTTP / 信箱）。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from agent_stack.agents.drivers.base import RunRequest, RunResult, usage_tokens
from agent_stack.agents.drivers.transport import (
    TRANSIENT_STATUS, auth_headers, openai_content, post_json)
from agent_stack.core import token_budget as _TB
from agent_stack.core.jsonx import extract_json
from agent_stack.runtime import shutdown as SHUTDOWN

PROTOCOL = "agent-stack/api@1"
MAX_READ_BYTES = 256 * 1024
MAX_TOOL_OUTPUT = 8 * 1024
MAX_LIST_ENTRIES = 200

_TOOL_ALIASES = {
    "read": "read_file", "write": "write_file",
    "list": "list_dir", "run": "run_command",
}
_FILES_TOOLS = {"read_file", "write_file", "list_dir"}
_FULL_TOOLS = _FILES_TOOLS | {"run_command"}

# Windows 没有 bwrap 时 run_command 会退化为 cmd /c 无隔离执行；这里加一道
# 保守白名单：只放行工作区内的只读检查与测试类命令，拒绝破坏性/系统/越界/安装
# 类片段。Linux 上仍有 bwrap 默认拒绝最小可见沙箱，不受此白名单影响。
_WIN_ALLOW_PREFIXES = (
    "python ", "python.exe ", "py ", "py.exe ", "pytest ", "python -m ",
    "dir", "type ", "findstr ", "where ", "echo ", "more ",
    "ls", "cat ", "head ", "tail ", "wc ", "grep ",
    "git status", "git diff", "git log", "git show", "git ls-files",
    "git rev-parse", "git branch", "git config --get", "git grep",
)
_WIN_DENY_TOKENS = (
    "del ", "erase ", "rmdir ", "rd /", "rm -", "format ", "shutdown",
    "taskkill", "reg add", "reg delete", "net user", "pip install",
    "curl ", "wget ", "powershell", "pwsh ", "certutil", "bitsadmin",
    "mshta", "os.system", "subprocess", "shutil.rmtree", "..",
    "c:\\", "d:\\", "e:\\", "%userprofile%",
)


def _win_command_allowed(command: str) -> str:
    """Windows 命令护栏：返回拒绝原因（空串 = 放行）。"""
    low = str(command or "").strip().lower()
    if not low:
        return "空命令"
    if any(tok in low for tok in _WIN_DENY_TOKENS):
        return "包含被禁止的破坏性/系统/越界/安装片段"
    if not low.startswith(_WIN_ALLOW_PREFIXES):
        return "不在 Windows 安全命令白名单内（只允许工作区内只读检查与测试）"
    return ""


_TOOL_HELP = """

## 工具协议（仅在需要动手时使用）
需要动作时，**只输出一个 JSON 对象**，不要包裹解释：
  {"tool": "read_file", "args": {"path": "相对路径"}}
  {"tool": "write_file", "args": {"path": "相对路径", "content": "完整内容"}}
  {"tool": "list_dir", "args": {"path": "."}}
  {"tool": "run_command", "args": {"command": "命令"}}
不需要动作时，输出最终答复，最后一行写 `DONE` 或 `BLOCKED: <原因>`。
所有路径必须相对工作目录，禁止越界；不要输出多个 JSON 对象。
"""


class ApiAgent:
    """默认 agent：角色提示词 + 模型 API（可选受限工具循环）。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.endpoint = str(opts.get("endpoint") or "").strip()
        self.mode = str(opts.get("mode") or "openai").strip().lower()
        self.model = str(opts.get("model") or "")
        self.default_model = self.model
        self.api_key_env = str(opts.get("api_key_env") or "").strip()
        self.headers = dict(opts.get("headers") or {})
        self.system_prompt = str(opts.get("system_prompt") or "")
        self.timeout_s = max(1, int(opts.get("timeout_s") or 600))
        self.temperature = opts.get("temperature")
        # 未配置时用统一档（core.token_budget.API_AGENT_TOKENS）：原来
        # 不发 max_tokens = 吃供应商默认（常 4096），推理模型 reasoning
        # 烧完就空/截断，且截断的工具 JSON 被当最终答复。显式配置优先；
        # 超过小模型上限时重试环会降档（shrink）。
        self.max_tokens = int(opts.get("max_tokens") or _TB.API_AGENT_TOKENS)
        tools = str(opts.get("tools") or "none").strip().lower()
        self.tools = tools if tools in ("none", "files", "full") else "none"
        self.max_steps = max(1, int(opts.get("max_steps") or 8))
        # MCP 工具面：opts.mcp=true/auto 时把配置声明的 MCP server
        # 工具注入工具表（调用经控制面审计）。默认关：复制样例配置
        # 不自动拉起外部进程，与 mcp_servers.enabled 同口径。
        mcp_opt = opts.get("mcp")
        self.mcp_enabled = mcp_opt is True or str(
            mcp_opt or "").strip().lower() in ("true", "auto", "on")
        self._mcp_surface = opts.get("_mcp_surface")  # 测试注入
        self._mcp_tools: list[dict] = []
        self._mcp_errors: list[str] = []

    # ── 协议 ────────────────────────────────────────────────
    def _body(self, req: RunRequest, messages: list[dict],
              max_tokens: int | None = None) -> dict:
        model = req.model or self.model
        if self.mode == "openai":
            body = {"model": model, "messages": messages, "stream": False}
            if self.temperature is not None:
                body["temperature"] = self.temperature
            tokens = self.max_tokens if max_tokens is None else max_tokens
            if tokens > 0:
                body["max_tokens"] = tokens
            return body
        return {
            "protocol": PROTOCOL, "role": req.role, "model": model,
            "messages": messages, "cwd": str(req.cwd),
            "session_id": req.resume, "topic": req.topic, "key": req.key,
        }

    @staticmethod
    def _parse(data: dict) -> tuple[str, int, int, str, str]:
        """返回 `(content, tin, tout, session_id, error)`。

        openai 形状走 transport.openai_content（与 http 驱动、网关同
        口径）：空串/纯空白/只有 reasoning = EMPTY、finish_reason=
        length = TRUNCATED，都不是成功——空串原来在这里是 rc=0。
        envelope 形状的空 output 同理判 EMPTY，不伪装完成。
        """
        tin, tout = usage_tokens(data)
        sid = str(data.get("id") or data.get("session_id") or "")
        if isinstance(data.get("choices"), list):
            content, error = openai_content(data)
            return content, tin, tout, sid, error
        content = data.get("output", data.get("stdout",
                                               data.get("text", "")))
        if not isinstance(content, str):
            return "", tin, tout, sid, "响应字段 output 必须是字符串"
        if not content.strip():
            return "", tin, tout, sid, "EMPTY: 上游返回空内容"
        return content, tin, tout, sid, ""

    def _call_timeout(self, deadline: float) -> int:
        if not deadline:
            return self.timeout_s
        left = deadline - time.time()
        if left <= 1:
            return 0
        return max(1, int(min(self.timeout_s, left)))

    # ── 工具 ────────────────────────────────────────────────
    def _mcp(self):
        """惰性建 MCP 工具面并发现。失败留痕不抛（降级为无 MCP 工具）。"""
        if self._mcp_surface is None:
            from agent_stack.gateways.mcp_tools import surface_from_config
            self._mcp_surface = surface_from_config()
        if not self._mcp_tools and not self._mcp_errors:
            self._mcp_tools = self._mcp_surface.tools()
            self._mcp_errors = list(self._mcp_surface.errors)
        return self._mcp_surface

    def _allowed_tools(self) -> set[str]:
        if self.tools == "full":
            allowed = set(_FULL_TOOLS)
        elif self.tools == "files":
            allowed = set(_FILES_TOOLS)
        else:
            allowed = set()
        if self.mcp_enabled:
            self._mcp()
            allowed |= {t["name"] for t in self._mcp_tools}
        return allowed

    def _tool_help(self, tools: set[str]) -> str:
        help_text = _TOOL_HELP if tools - {
            t["name"] for t in self._mcp_tools} else ""
        if self.mcp_enabled and (self._mcp_tools or self._mcp_errors):
            from agent_stack.gateways.mcp_tools import tool_prompt_block
            block = tool_prompt_block(self._mcp_tools,
                                      errors=self._mcp_errors)
            if block:
                help_text += (
                    "\n" + block + "\n调用 MCP 工具同样只输出一个 JSON："
                    '\n  {"tool": "mcp__<server>__<tool>", '
                    '"args": {<参数>}}\n')
        return help_text

    def _resolve(self, req: RunRequest, raw: str) -> Path:
        cwd = Path(req.cwd).resolve()
        path = Path(str(raw or ".").strip() or ".")
        target = (cwd / path).resolve() if not path.is_absolute() else path.resolve()
        if target != cwd and cwd not in target.parents:
            raise ValueError(f"路径越界：{raw}")
        return target

    def _tool(self, req: RunRequest, name: str, args: dict) -> str:
        if name.startswith("mcp__"):
            if not self.mcp_enabled:
                return "ERROR: MCP 工具未开启（驱动配置 mcp 需要 true）"
            surface = self._mcp()
            if name not in {t["name"] for t in self._mcp_tools}:
                return f"ERROR: 未发现的 MCP 工具 {name}（不在工具清单内）"
            payload = surface.call(name, args,
                                   actor=f"api_agent:{req.role}")
            return surface.result_text(payload)
        try:
            if name == "read_file":
                path = self._resolve(req, str(args.get("path") or ""))
                if not path.is_file():
                    return f"ERROR: 不是文件：{args.get('path')}"
                if path.stat().st_size > MAX_READ_BYTES:
                    return f"ERROR: 文件超过 {MAX_READ_BYTES} 字节上限"
                return path.read_text(encoding="utf-8", errors="replace")
            if name == "write_file":
                path = self._resolve(req, str(args.get("path") or ""))
                content = args.get("content")
                if not isinstance(content, str):
                    return "ERROR: write_file 需要字符串 content"
                path.parent.mkdir(parents=True, exist_ok=True)
                data = content.encode("utf-8")
                path.write_bytes(data)
                return f"OK: 写入 {path.name}（{len(data)} 字节）"
            if name == "list_dir":
                path = self._resolve(req, str(args.get("path") or "."))
                if not path.is_dir():
                    return f"ERROR: 不是目录：{args.get('path')}"
                names = []
                for item in sorted(path.iterdir())[:MAX_LIST_ENTRIES]:
                    names.append(item.name + ("/" if item.is_dir() else ""))
                return "\n".join(names) or "（空目录）"
            if name == "run_command":
                if self.tools != "full":
                    return "ERROR: run_command 未开启（tools 需要 full）"
                command = str(args.get("command") or "").strip()
                if not command:
                    return "ERROR: run_command 需要 command"
                from agent_stack.runtime import sandbox as SANDBOX
                why = SANDBOX.refuse_reason(command)
                if why:
                    return f"ERROR: 命令被拒绝：{why}"
                if os.name == "nt":
                    win_why = _win_command_allowed(command)
                    if win_why:
                        return f"ERROR: 命令被 Windows 安全策略拒绝（{win_why}）：{command[:80]}"
                # 模型给的命令关进默认拒绝最小可见沙箱：只有 workspace
                # （可写、.git 只读）+ 系统必需 + pydeps 可见，宿主
                # secret 路径不存在；默认不联网。执行走 ports/exec，
                # 资源限额（rlimit/超时杀组/输出上限）复用其地基。
                try:
                    argv, note = SANDBOX.wrap(
                        command, Path(req.cwd), writable_wd=True,
                        allow_network=False)
                except SANDBOX.SandboxUnavailable as exc:
                    SANDBOX.emit_degraded(
                        "sandbox.api_agent.degraded",
                        [f"run_command 沙箱拒绝执行：{exc}"],
                        fallback="refused")
                    return f"ERROR: 沙箱不可用，命令未执行：{exc}"
                degraded = not note.startswith(
                    ("bwrap 已隔离", "已在沙箱内")) or "警告" in note
                if degraded:
                    SANDBOX.emit_degraded(
                        "sandbox.api_agent.degraded",
                        [f"run_command 沙箱降级：{note}"],
                        fallback="explicit-degraded")
                from agent_stack.ports import exec as P_EXEC
                result = P_EXEC.run(argv, cwd=req.cwd, timeout=60)
                text = (result.all or "")[:MAX_TOOL_OUTPUT]
                label = f"[沙箱降级：{note}]\n" if degraded else ""
                return f"{label}rc={result.rc}\n{text}"
        except (OSError, ValueError) as exc:
            return f"ERROR: {type(exc).__name__}: {exc}"
        return f"ERROR: 未知工具 {name}"

    # ── 主入口 ──────────────────────────────────────────────
    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        if not self.endpoint:
            return RunResult(rc=1, error="默认 agent 缺少 API endpoint 配置",
                             meta={"protocol": PROTOCOL})
        messages: list[dict] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        tools = self._allowed_tools()
        prompt = req.prompt + (self._tool_help(tools) if tools
                               or self._mcp_errors else "")
        messages.append({"role": "user", "content": prompt})
        # 总预算：调用方给了就用它的；没给就按一次 API 超时封顶，
        # 不让工具循环把 8 次 600 秒叠成 80 分钟。
        budget = int(req.timeout or self.timeout_s)
        deadline = started + budget
        total_in = total_out = 0
        sid = ""
        last = ""
        steps = self.max_steps if tools else 1
        for step in range(1, steps + 1):
            if SHUTDOWN.requested():
                return RunResult(rc=SHUTDOWN.STOPPED_RC, stopped=True,
                                 out=last, model=req.model or self.model,
                                 elapsed=round(time.time() - started, 1),
                                 error=f"停止中：{SHUTDOWN.reason()}",
                                 conversation=messages,
                                 meta={"protocol": PROTOCOL,
                                       "backend": "api-default-agent"})
            content, tin, tout, call_sid, parse_error = "", 0, 0, "", ""
            status = 0
            cur_tokens = self.max_tokens
            for _try in range(3):
                limit = self._call_timeout(deadline)
                if not limit:
                    return RunResult(
                        rc=124, out=last, model=req.model or self.model,
                        input_tokens=total_in, output_tokens=total_out,
                        elapsed=round(time.time() - started, 1),
                        error="默认 agent 超出时间预算",
                        conversation=messages,
                        meta={"protocol": PROTOCOL, "backend": "api-default-agent",
                              "tools": self.tools, "steps": step})
                status, data, error = post_json(
                    self.endpoint, self._body(req, messages, cur_tokens),
                    headers=auth_headers(self.headers, self.api_key_env),
                    timeout=limit)
                if data is None and _try < 2 \
                        and deadline - time.time() > 3 and (
                            status in TRANSIENT_STATUS
                            or _TB.is_token_limit_error(
                                f"HTTP {status}: {error}")):
                    # 瞬态（429/5xx/网络）有界重试；max_tokens 超小模型
                    # 上限则降档重试。原来两者都是一次判死整轮。
                    if _TB.is_token_limit_error(f"HTTP {status}: {error}"):
                        nxt = _TB.shrink(cur_tokens)
                        if nxt >= cur_tokens:
                            pass    # 降无可降：落到下面如实报错
                        else:
                            cur_tokens = nxt
                            continue
                    elif status in TRANSIENT_STATUS:
                        time.sleep(min(1.5 * (_try + 1),
                                       (deadline - time.time()) / 4))
                        continue
                if data is None:
                    return RunResult(
                        rc=1, out=last, model=req.model or self.model,
                        input_tokens=total_in, output_tokens=total_out,
                        elapsed=round(time.time() - started, 1), error=error,
                        conversation=messages,
                        meta={"protocol": PROTOCOL, "backend": "api-default-agent",
                              "tools": self.tools, "steps": step,
                              "http_status": status})
                content, tin, tout, call_sid, parse_error = self._parse(data)
                total_in += tin
                total_out += tout
                sid = call_sid or sid
                if not parse_error:
                    break
                if parse_error.startswith(("EMPTY:", "TRUNCATED:")) \
                        and _try < 2 and deadline - time.time() > 3:
                    # 推理模型偶发只返回 reasoning / 预算被烧完截断：
                    # 同一步升档重试（有界），不把已完成的工具成果整轮
                    # 判死（否则 explorer 反复从头再来），也不把半截
                    # 工具 JSON 当最终答复。
                    cur_tokens = _TB.escalate(cur_tokens)
                    time.sleep(1.5)
                    continue
                break
            if parse_error:
                return RunResult(
                    rc=1, out=last, model=req.model or self.model,
                    input_tokens=total_in, output_tokens=total_out,
                    elapsed=round(time.time() - started, 1),
                    error=parse_error, conversation=messages,
                    meta={"protocol": PROTOCOL, "backend": "api-default-agent",
                          "tools": self.tools, "steps": step})
            last = content
            action = extract_json(content)
            name = str(action.get("tool") or action.get("action") or "") \
                if isinstance(action, dict) else ""
            name = _TOOL_ALIASES.get(name, name)
            if tools and name in tools:
                args = action.get("args") if isinstance(action.get("args"), dict) else {}
                result_text = self._tool(req, name, args)[:MAX_TOOL_OUTPUT]
                messages.append({"role": "assistant", "content": content})
                messages.append({"role": "user",
                                 "content": f"TOOL_RESULT {name}:\n{result_text}"})
                continue
            messages.append({"role": "assistant", "content": content})
            return RunResult(
                rc=0, out=content, model=str(data.get("model") or
                                             req.model or self.model),
                session_id=sid, input_tokens=total_in,
                output_tokens=total_out,
                elapsed=round(time.time() - started, 1),
                conversation=messages,
                meta={"protocol": PROTOCOL, "backend": "api-default-agent",
                      "tools": self.tools, "steps": step})
        return RunResult(
            rc=1, out=last, model=req.model or self.model,
            input_tokens=total_in, output_tokens=total_out,
            elapsed=round(time.time() - started, 1),
            error=f"工具循环超过 max_steps={self.max_steps}",
            conversation=messages,
            meta={"protocol": PROTOCOL, "backend": "api-default-agent",
                  "tools": self.tools, "steps": steps})


__all__ = ["ApiAgent", "PROTOCOL"]
