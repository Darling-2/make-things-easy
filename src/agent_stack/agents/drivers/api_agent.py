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
不可沙箱时（没装 bwrap、netns 不可用等）**默认拒绝执行**
（fail-closed）：模型命令裸跑宿主等于把控制面权限交给模型，
「标注降级后照跑」不是边界。运维显式设
`AGENT_STACK_ALLOW_UNSANDBOXED_SHELL=1` 才裸跑，且落 obslog
`sandbox.api_agent.degraded` 事件。Windows 无 bwrap 同理，
且解释器类命令（python/pytest——模型先 write_file 再执行即
任意代码）不在只读白名单内。文件工具拒绝 `.git/` 与敏感名
（.env/*.pem/*.key/config/private 等），write 有大小上限，
写入走 O_NOFOLLOW 防 symlink 换位。沙箱拒绝（如 workspace
为根目录）则不执行。已 opt-in 裸跑时，`python -c` 片段可经
AST 白名单降级层执行（双键 opt-in、默认关，
`runtime/ast_fallback`）——比裸 shell 更严，但非真沙箱未
隔离，标注里明说；AST 双键不单独构成裸跑授权（未设
ALLOW_UNSANDBOXED 仍 fail-closed 拒绝），policy required
时 AST 层永不接管。

默认 agent 不假装自己是完整的外部 agent：它不联网、不装依赖、不越界。
需要这些能力时，把壳里的 `agent` 指向真正的 agent（CLI / HTTP / 信箱）。

厂商免疫靠**参数协商**不靠写死：OpenAI 兼容网关对
temperature/max_tokens/tools/response_format 的接受度因模型而异
（推理模型拒 temperature、要 max_completion_tokens、有的网关
不支持 tools）。400 且错误文本点名这些参数时，摘除/改名重试
一次，结论按 (endpoint, model) 进程内缓存，后续请求直接用
协商后的形状；其他 400 照常报错，不无限重试。tools 被拒时
降级回文本 JSON 工具协议——提示词里本来就带着它。

工具调用双轨：tools 开启时请求带原生 tools schema（内置文件
工具 + MCP 工具的 input_schema），模型回 ``tool_calls`` 就执行
并以 ``role=tool`` 回填；模型回文本 JSON 同样认（老模型/降级
路径）。无 tools 时不发 tools 字段，行为与纯模型调用一致。
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

from agent_stack.agents import session_compress as SC
from agent_stack.agents.drivers.base import RunRequest, RunResult, usage_tokens
from agent_stack.agents.drivers.transport import (
    TRANSIENT_STATUS, auth_headers, openai_content, post_json)
from agent_stack.core import token_budget as _TB
from agent_stack.gateways.model import resilience as _RES
from agent_stack.core.jsonx import extract_json
from agent_stack.runtime import shutdown as SHUTDOWN

PROTOCOL = "agent-stack/api@1"
MAX_READ_BYTES = 256 * 1024
MAX_WRITE_BYTES = 2 * 1024 * 1024
#: 运维显式 opt-in 才允许模型命令无沙箱裸跑（见模块 docstring）。
ALLOW_UNSANDBOXED_ENV = "AGENT_STACK_ALLOW_UNSANDBOXED_SHELL"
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
# 解释器（python/py/pytest）不在白名单：模型先 write_file 写脚本
# 再 `python evil.py` 即任意代码，白名单形同虚设。opt-in 裸跑时
# 才放行解释器（_win_command_allowed 的 allow_unsafe）。
_WIN_ALLOW_PREFIXES = (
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


_WIN_INTERPRETER_PREFIXES = (
    "python ", "python.exe ", "python3 ", "python3.exe ", "py ", "py.exe ",
    "pytest ", "python -m ", "py -m ",
)


def _win_command_allowed(command: str, *, allow_unsafe: bool = False) -> str:
    """Windows 命令护栏：返回拒绝原因（空串 = 放行）。

    破坏性片段永远拒绝；解释器类命令仅运维 opt-in 裸跑
    （allow_unsafe）时放行，默认拒绝。
    """
    low = str(command or "").strip().lower()
    if not low:
        return "空命令"
    if any(tok in low for tok in _WIN_DENY_TOKENS):
        return "包含被禁止的破坏性/系统/越界/安装片段"
    if low.startswith(_WIN_INTERPRETER_PREFIXES):
        if allow_unsafe:
            return ""
        return ("解释器命令默认拒绝（模型写文件再执行即任意代码）；"
                f"确需裸跑请设 {ALLOW_UNSANDBOXED_ENV}=1")
    if allow_unsafe:
        return ""
    if not low.startswith(_WIN_ALLOW_PREFIXES):
        return "不在 Windows 安全命令白名单内（只允许工作区内只读检查）"
    return ""


def _unsandboxed_opt_in() -> bool:
    return os.environ.get(ALLOW_UNSANDBOXED_ENV, "").strip() == "1"


# 与 store/transcripts、runtime/sandbox 同口径的敏感面：文件工具
# 读写都拒绝。.git 整体拒绝——写 .git/hooks/config 等于给宿主
# 下一次 git 埋裸跑代码，沙箱内 .git 只读防不住文件工具这条路。
_SENSITIVE_PARTS = {".git", ".ssh", ".aws", ".gnupg", ".kube"}
_SENSITIVE_NAMES = {".env", "id_rsa", "id_ed25519", "credentials",
                    "secrets.env", "stack.env"}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}


def _sensitive_reason(rel: Path) -> str:
    parts = [part.lower() for part in rel.parts]
    if any(part in _SENSITIVE_PARTS for part in parts):
        return "路径在 .git/密钥目录内，文件工具拒绝读写"
    if any(a == "config" and b == "private"
           for a, b in zip(parts, parts[1:])):
        return "路径在 config/private 密钥分区内，文件工具拒绝读写"
    name = parts[-1] if parts else ""
    if (name in _SENSITIVE_NAMES or name.startswith(".env.")
            or Path(name).suffix in _SENSITIVE_SUFFIXES):
        return "敏感文件名（凭据类），文件工具拒绝读写"
    return ""


# 内置工具的原生 schema（OpenAI function calling 形状）。与文本
# 协议 _TOOL_HELP 描述的是同一批工具，参数名必须一致。
_BUILTIN_TOOL_SCHEMAS = {
    "read_file": {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取工作目录内的文件（相对路径）",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    "write_file": {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "把完整内容写入工作目录内的文件（相对路径）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    "list_dir": {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "列出工作目录内某个目录的条目（相对路径）",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": [],
            },
        },
    },
    "run_command": {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "在沙箱内运行命令（默认不联网，输出截断）",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
}

# 参数协商结论缓存：(endpoint, model) → 调整集合，元素形如
# "drop:temperature" / "rename:max_tokens"。只缓存**重试成功证明
# 过**的结论——失败的猜测不进缓存，避免把一次偶发 400 变成
# 进程生命周期内的永久降级。进程内缓存即可：换设备/重启后
# 重新协商一次的代价是一次 400，不值得落盘引入陈旧状态。
_NEGOTIATED: dict[tuple[str, str], frozenset] = {}
_NEGOTIATED_LOCK = threading.Lock()
_NEGOTIABLE_DROPS = ("temperature", "tools", "response_format",
                     "stream_options", "stream")


def _detect_adjustments(body: dict, error_text: str) -> set:
    """400 错误文本 → 可尝试的调整集合（只动请求里真有的字段）。

    错误文本点名哪个参数就调整哪个；没点名或字段本就不在请求
    里则无可协商，返回空集让调用方照常报错。max_tokens 被点名
    一律改名 max_completion_tokens（新模型的参数名），而不是
    直接摘除丢掉输出上限。
    """
    text = str(error_text or "").lower()
    adjustments: set = set()
    for field in _NEGOTIABLE_DROPS:
        if field in body and field in text:
            adjustments.add(f"drop:{field}")
    if "max_tokens" in body and (
            "max_tokens" in text or "max_completion_tokens" in text):
        adjustments.add("rename:max_tokens")
    return adjustments


def _apply_adjustments(body: dict, adjustments) -> dict:
    out = dict(body)
    for adj in adjustments or ():
        if adj.startswith("drop:"):
            out.pop(adj[5:], None)
        elif adj == "rename:max_tokens" and "max_tokens" in out:
            out["max_completion_tokens"] = out.pop("max_tokens")
    return out


def _content_text(content) -> str | None:
    """message.content → 文本。字符串原样；分段列表拼 text 段。

    部分网关/多模态模型把 content 回成
    ``[{"type": "text", "text": ...}, ...]``，只认字符串会把
    正常回复误判成空回复。拼不出任何文本返回 None（与缺失同
    口径，调用方走空回复重试）。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (
                    "text", "output_text"):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts) if parts else None
    return None


def _normalize_tool_calls(message: dict) -> list[dict]:
    """message.tool_calls（及旧式 function_call）→ 归一化列表。

    每条 ``{id, name, args, args_error, raw}``：raw 是补齐 id 后
    的原始形状，回填 assistant 消息时原样带回（网关按 id 配对
    role=tool 结果，形状改了可能被拒）；args 解析失败不抛，
    标记 args_error 让工具结果回给模型自纠。
    """
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list) or not raw_calls:
        legacy = message.get("function_call")
        if isinstance(legacy, dict) and legacy.get("name"):
            raw_calls = [{"id": "call_0", "type": "function",
                          "function": legacy}]
        else:
            return []
    out: list[dict] = []
    for idx, call in enumerate(raw_calls):
        if not isinstance(call, dict):
            continue
        fn = call.get("function")
        fn = fn if isinstance(fn, dict) else {}
        name = str(fn.get("name") or call.get("name") or "")
        if not name:
            continue
        call_id = str(call.get("id") or f"call_{idx}")
        raw_args = fn.get("arguments", call.get("arguments", {}))
        args: dict = {}
        args_error = ""
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    args = parsed
                else:
                    args_error = "工具参数不是 JSON 对象"
            except ValueError:
                args_error = "工具参数不是合法 JSON"
        raw = dict(call)
        raw["id"] = call_id
        raw.setdefault("type", "function")
        raw["function"] = {"name": name,
                           "arguments": raw_args
                           if isinstance(raw_args, str)
                           else json.dumps(args, ensure_ascii=False)}
        out.append({"id": call_id, "name": name, "args": args,
                    "args_error": args_error, "raw": raw})
    return out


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


def _anthropic_append_message(message, out_msgs: list[dict],
                              system_parts: list[str]) -> None:
    """把一条 OpenAI 形状消息并入 Anthropic messages / system 列表。"""
    if not isinstance(message, dict):
        return
    role = str(message.get("role") or "")
    if role == "system":
        text = _content_text(message.get("content")) or ""
        if text:
            system_parts.append(text)
        return
    if role == "tool":
        block = _anthropic_tool_result_block(message)
        prev = out_msgs[-1] if out_msgs else None
        if (isinstance(prev, dict) and prev.get("role") == "user"
                and isinstance(prev.get("content"), list)
                and all(isinstance(b, dict)
                        and b.get("type") == "tool_result"
                        for b in prev["content"])):
            prev["content"].append(block)
        else:
            out_msgs.append({"role": "user", "content": [block]})
        return
    if role == "assistant":
        out_msgs.append({"role": "assistant",
                         "content": _anthropic_assistant_blocks(message)})
        return
    _anthropic_append_user_text(out_msgs,
                                _content_text(message.get("content")) or "")


def _anthropic_tool_result_block(message: dict) -> dict:
    return {"type": "tool_result",
            "tool_use_id": str(message.get("tool_call_id") or ""),
            "content": _content_text(message.get("content")) or ""}


def _anthropic_tool_use_block(call, idx: int) -> dict | None:
    if not isinstance(call, dict):
        return None
    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = str(fn.get("name") or call.get("name") or "")
    if not name:
        return None
    raw_args = fn.get("arguments")
    try:
        args = (json.loads(raw_args)
                if isinstance(raw_args, str) and raw_args.strip()
                else raw_args)
    except ValueError:  # noqa: swallow（坏参数当空对象发，模型可自纠）
        args = {}
    if not isinstance(args, dict):
        args = {}
    return {"type": "tool_use", "id": str(call.get("id") or f"call_{idx}"),
            "name": name, "input": args}


def _anthropic_assistant_blocks(message: dict) -> list[dict]:
    blocks: list[dict] = []
    text = _content_text(message.get("content")) or ""
    if text:
        blocks.append({"type": "text", "text": text})
    for idx, call in enumerate(message.get("tool_calls") or []):
        block = _anthropic_tool_use_block(call, idx)
        if block is not None:
            blocks.append(block)
    return blocks or [{"type": "text", "text": ""}]


def _anthropic_append_user_text(out_msgs: list[dict], text: str) -> None:
    prev = out_msgs[-1] if out_msgs else None
    if isinstance(prev, dict) and prev.get("role") == "user":
        if isinstance(prev.get("content"), str):
            prev["content"] = (prev["content"] + "\n\n" + text).strip()
        elif isinstance(prev.get("content"), list):
            prev["content"].append({"type": "text", "text": text})
    else:
        out_msgs.append({"role": "user", "content": text})


def _anthropic_tool_schemas(tool_schemas: list[dict] | None) -> list[dict]:
    tools: list[dict] = []
    for schema in tool_schemas or []:
        fn = schema.get("function") if isinstance(schema, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        tools.append({
            "name": str(fn["name"]),
            "description": str(fn.get("description") or ""),
            "input_schema": fn.get("parameters") or {
                "type": "object", "properties": {}},
        })
    return tools


class ApiAgent:
    """默认 agent：角色提示词 + 模型 API（可选受限工具循环）。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        # provider 引用：endpoint/api_key_env 缺省从 external_gateway
        # 预设补（单一事实源），条目显式字段优先。未知 provider
        # 在构造期 fail-closed 点名，不等到发请求才 404。
        self.provider = str(opts.get("provider") or "").strip().lower()
        defaults: dict = {}
        if self.provider:
            from agent_stack.gateways.model import external_gateway
            try:
                defaults = external_gateway.driver_defaults(self.provider)
            except ValueError as exc:
                raise ValueError(
                    f"api 驱动 {name!r} 的 provider 不可用：{exc}") from exc
        self.endpoint = str(opts.get("endpoint")
                            or defaults.get("endpoint") or "").strip()
        # 动态备用端点链（对标 LiteLLM fallback / New API 渠道下探）：
        # 同一逻辑模型的多个接入点按序排列，主端点熔断或耗尽后首字节前切下一个。
        # 缺省只有一个端点时完全不改变现有行为。
        raw_fb = opts.get("fallback_endpoints") or opts.get("supply_fallbacks")
        self.fallback_endpoints: list[str] = (
            [str(x).strip() for x in raw_fb
             if isinstance(x, str) and str(x).strip()]
            if isinstance(raw_fb, list) else [])
        self.endpoint_chain: list[str] = list(dict.fromkeys(
            [e for e in [self.endpoint, *self.fallback_endpoints] if e]))
        self._supply_pool = None
        if len(self.endpoint_chain) > 1:
            # 所有端点同时参与加权抽样（没有主备），429/忙只短暂降权
            self._supply_pool = _RES.ConcurrentPool([
                _RES.Supply(name=e, kind="api", weight=1.0, max_inflight=4)
                for e in self.endpoint_chain])
        self.mode = str(opts.get("mode") or "openai").strip().lower()
        # 流式默认开（OpenAI 兼容路径）：事件级判活才能提前发现静默挂死，
        # 思考/推理增量会被识别为活动而不误杀。网关不支持会在 400 协商里
        # 自动摘除 stream/stream_options 退回非流式。
        self.stream = (opts.get("stream", True) is not False
                       and os.environ.get("AGENT_STACK_API_STREAM", "1") != "0")
        self.model = str(opts.get("model") or "")
        self.default_model = self.model
        self.api_key_env = str(opts.get("api_key_env")
                               or defaults.get("api_key_env") or "").strip()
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
        # MCP 工具面：驱动条目顶层 mcp=true/auto 时把配置声明的
        # MCP server 工具注入工具表（调用经控制面审计）。默认关：
        # 复制样例配置不自动拉起外部进程，与 mcp_servers.enabled
        # 同口径。（整个驱动条目即 opts，嵌套 opts.mcp 读不到。）
        mcp_opt = opts.get("mcp")
        self.mcp_enabled = mcp_opt is True or str(
            mcp_opt or "").strip().lower() in ("true", "auto", "on")
        self._mcp_surface = opts.get("_mcp_surface")  # 测试注入
        self._mcp_tools: list[dict] = []
        self._mcp_errors: list[str] = []
        # 工具执行前审批（第十三批）：opts.tool_approval 显式 true/false
        # 覆盖环境开关 AGENT_STACK_TOOL_APPROVAL（默认关）。关时工具
        # 执行点不咨询审批面，行为与接线前逐字节一致（meta 也不加键）。
        ta_opt = opts.get("tool_approval")
        self.tool_approval = ta_opt if isinstance(ta_opt, bool) else None
        self._approval_log: list[dict] = []
        # api 壳自有会话压缩（默认关，见 agents/session_compress.py）：
        # 驱动条目可显式覆盖环境开关；窗口/摘要窗口 0 = 默认/同模型。
        sc_opt = opts.get("session_compress")
        self.compress_opt = sc_opt if isinstance(sc_opt, bool) else None
        self.context_window = int(opts.get("context_window") or 0)
        self.summary_model = str(opts.get("summary_model") or "")
        self.summary_window = int(opts.get("summary_window") or 0)
        # 桌面 GUI 工具面（默认关）：给 agent 用的工具（列 App/看 UI 树/
        # 点击/输入/按键/读文本/文件快照 diff），模型自己决定怎么用这些
        # 桌面 agent；底层是项目自己的 AX/CGEvent（见 agents/computer_use.py）。
        self.computer_use = bool(opts.get("computer_use"))
        self._cu_backend = opts.get("_gui_backend")
        self._cu_tools = opts.get("_computer_use")
        self._cu = None

    def _approval_enabled(self) -> bool:
        if self.tool_approval is not None:
            return self.tool_approval
        from agent_stack.agents import tool_approval as TA
        return TA.enabled()

    def _approve_tool(self, req: RunRequest, name: str,
                      args: dict) -> str:
        """审批闸：返回空串放行，非空是回给模型的未执行理由。

        只读工具在策略面直接放行不建 gate；写/执行/外发/未知类
        走 decision gate（sink 由 flow 层安装，未安装 fail-closed）。
        每次判定进 _approval_log 随 meta 留痕（开关开时）。
        """
        from agent_stack.agents import tool_approval as TA
        outcome = TA.request_approval(name, args, context={
            "topic": getattr(req, "topic", "") or "",
            "key": getattr(req, "key", "") or "",
            "role": getattr(req, "role", "") or ""})
        # 执行前复核被审对象内容指纹：批准后参数/命令被改动 → 拒绝并要求重新审批。
        outcome = TA.verify_approved_call(outcome, name, args)
        self._approval_log.append(outcome.to_dict())
        if outcome.allowed:
            return ""
        gate = f"，gate={outcome.gate_id}" if outcome.gate_id else ""
        return (f"ERROR: 工具 {name} 未获执行前审批"
                f"（{outcome.decision}{gate}），未执行。"
                f"{outcome.detail} 请换路继续，或等裁决后重试同一调用。")

    # ── 协议 ────────────────────────────────────────────────
    def _negotiated(self, model: str) -> frozenset:
        with _NEGOTIATED_LOCK:
            return _NEGOTIATED.get((self.endpoint, model), frozenset())

    def _api_key(self) -> str:
        name = str(self.api_key_env or "").strip()
        if not name:
            return ""
        key = (os.environ.get(name) or "").strip()
        if key:
            return key
        try:
            from agent_stack import config as _cfg
            return str(_cfg.secret(name) or "").strip()
        except Exception:  # noqa: BLE001  # noqa: swallow（密钥源不可用=未配置，不加鉴权头）
            return ""

    def _anthropic_endpoint(self, endpoint: str = "") -> str:
        """Anthropic Messages 端点：以 `/messages` 结尾；基址/`chat/completions` 自动改写。"""
        ep = str(endpoint or self.endpoint or "").rstrip("/")
        if ep.endswith("/messages"):
            return ep
        parts = ep.split("/")
        if len(parts) >= 2 and parts[-2:] == ["chat", "completions"]:
            ep = "/".join(parts[:-2])
        return ep + "/messages"

    def _anthropic_body(self, req: RunRequest, messages: list[dict],
                        max_tokens: int | None,
                        tool_schemas: list[dict] | None) -> dict:
        """OpenAI 形状 messages/tools → Anthropic Messages 请求体。

        支持文本 + 原生工具调用（assistant tool_calls→tool_use；role=tool→
        user tool_result），让上层工具循环无需感知协议差异。
        """
        system_parts: list[str] = []
        out_msgs: list[dict] = []
        for message in messages or []:
            _anthropic_append_message(message, out_msgs, system_parts)
        tokens = self.max_tokens if max_tokens is None else max_tokens
        if tokens <= 0:
            tokens = _TB.API_AGENT_TOKENS
        body: dict = {"model": req.model or self.model, "messages": out_msgs,
                      "max_tokens": tokens}
        if system_parts:
            body["system"] = "\n\n".join(system_parts)
        if self.temperature is not None:
            body["temperature"] = self.temperature
        tools = _anthropic_tool_schemas(tool_schemas)
        if tools:
            body["tools"] = tools
        return body

    def _anthropic_to_openai(self, data: dict) -> dict:
        """Anthropic Messages 响应 → 上层已有的 OpenAI 形状（文本/tool_calls/usage）。"""
        texts: list[str] = []
        calls: list[dict] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text") or ""))
            elif kind == "tool_use":
                calls.append({
                    "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(block.get("name") or ""),
                        "arguments": json.dumps(block.get("input") or {},
                                                ensure_ascii=False),
                    },
                })
        message: dict = {"role": "assistant", "content": "".join(texts)}
        if calls:
            message["tool_calls"] = calls
        stop = str(data.get("stop_reason") or "")
        finish = ("length" if stop == "max_tokens"
                  else ("tool_calls" if calls else "stop"))
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return {
            "id": str(data.get("id") or ""),
            "model": str(data.get("model") or ""),
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {
                "prompt_tokens": int(usage.get("input_tokens") or 0),
                "completion_tokens": int(usage.get("output_tokens") or 0),
            },
        }

    def _body(self, req: RunRequest, messages: list[dict],
              max_tokens: int | None = None,
              tool_schemas: list[dict] | None = None) -> dict:
        model = req.model or self.model
        if self.mode == "anthropic":
            return self._anthropic_body(req, messages, max_tokens, tool_schemas)
        if self.mode == "openai":
            body = {"model": model, "messages": messages,
                    "stream": bool(self.stream)}
            if self.stream:
                body["stream_options"] = {"include_usage": True}
            if self.temperature is not None:
                body["temperature"] = self.temperature
            tokens = self.max_tokens if max_tokens is None else max_tokens
            if tokens > 0:
                body["max_tokens"] = tokens
            if tool_schemas:
                body["tools"] = tool_schemas
            # 已协商结论直接套用：同一 (endpoint, model) 不再
            # 每轮先吃一次 400 才想起这个模型拒什么参数。
            return _apply_adjustments(body, self._negotiated(model))
        return {
            "protocol": PROTOCOL, "role": req.role, "model": model,
            "messages": messages, "cwd": str(req.cwd),
            "session_id": req.resume, "topic": req.topic, "key": req.key,
        }

    def _post(self, req: RunRequest, messages: list[dict],
              tool_schemas: list[dict] | None, *,
              timeout: int,
              max_tokens: int | None = None,
              endpoint: str = "") -> tuple[int, dict | None, str]:
        """一次 POST + 至多一次参数协商重试（仅 OpenAI 模式 400）。

        协商重试成功才把结论写进缓存；重试仍失败则返回重试的
        错误（更接近真相），结论不缓存。tools 被摘除即降级文本
        JSON 协议：提示词里带着协议文本，模型照常能调工具。
        """
        body = self._body(req, messages, max_tokens, tool_schemas)
        masker = None
        try:
            from agent_stack.ports import masking as _MASKING
            if _MASKING.enabled():
                # 出站脱敏（默认关）：请求体里的敏感值换稳定占位符，回包
                # （含 tool call 参数）还原；脱敏失败 fail-closed 不发送。
                masker = _MASKING.Masker()
                body = masker.mask_obj(body)
        except Exception as exc:  # noqa: BLE001（脱敏失败直接拦请求）
            return 0, None, f"OUTBOUND_MASK_FAILED: {type(exc).__name__}: {exc}"
        ep = str(endpoint or self.endpoint or "").strip()
        url = (self._anthropic_endpoint(ep) if self.mode == "anthropic"
               else ep)
        if self.mode == "anthropic":
            headers = {"Content-Type": "application/json",
                       "Accept": "application/json",
                       "anthropic-version": "2023-06-01",
                       **self.headers}
            key = self._api_key()
            if key:
                headers.setdefault("x-api-key", key)
        else:
            headers = auth_headers(self.headers, self.api_key_env)
        status, data, error = post_json(
            url, body, headers=headers, timeout=timeout)
        if masker is not None:
            data = masker.unmask_obj(data)
            if error:
                error = masker.unmask_text(error)
        if data is not None or status != 400 or self.mode != "openai":
            return status, data, error
        adjustments = _detect_adjustments(body, error)
        if not adjustments:
            return status, data, error
        retry_body = _apply_adjustments(body, adjustments)
        status2, data2, error2 = post_json(
            url, retry_body, headers=headers, timeout=timeout)
        if masker is not None:
            data2 = masker.unmask_obj(data2)
            if error2:
                error2 = masker.unmask_text(error2)
        if data2 is None:
            return status2, data2, error2
        model = req.model or self.model
        with _NEGOTIATED_LOCK:
            key = (ep, model)
            _NEGOTIATED[key] = frozenset(
                set(_NEGOTIATED.get(key, frozenset())) | adjustments)
        return status2, data2, error2

    def _parse(self, data: dict) -> tuple[str, int, int, str, str, list]:
        """返回 `(content, tin, tout, session_id, error, tool_calls)`。

        session_id 口径：OpenAI 模式恒为空——completion 的 ``id``
        是单次回复编号不是会话锚，拿它续跑只会续到不存在的会话；
        envelope 模式保留对端给的 ``session_id``（真会话锚）。
        content 为分段列表时拼 text 段；带 tool_calls 时 content
        可以为空（模型只发工具调用是正常形状，不是空回复）。
        """
        tool_calls: list[dict] = []
        if self.mode == "anthropic" and not isinstance(data.get("choices"), list):
            data = self._anthropic_to_openai(data)
        if isinstance(data.get("choices"), list):
            try:
                message = data["choices"][0]["message"]
                if not isinstance(message, dict):
                    raise TypeError("message 不是对象")
            except (IndexError, KeyError, TypeError):
                return "", 0, 0, "", \
                    "响应缺少 choices[0].message.content", []
            tool_calls = _normalize_tool_calls(message)
            content = _content_text(message.get("content"))
            if content is None:
                if not tool_calls:
                    return "", 0, 0, "", "EMPTY: 响应缺少 message.content（只有 reasoning？）", []
                content = ""
        else:
            raw = data.get("output", data.get("stdout",
                                              data.get("text", "")))
            content = _content_text(raw)
            if content is None:
                return "", 0, 0, "", "响应字段 output 必须是字符串", []
        tin, tout = usage_tokens(data)
        # 空/截断守卫（v682）：finish_reason=length 半截、空串/只有
        # reasoning 都不是成功；但原生 tool_calls-only 是正常形状。
        if isinstance(data.get("choices"), list) and not tool_calls:
            _content, _error = openai_content(data)
            if _error:
                return "", tin, tout, "", _error, []
        if not content.strip() and not tool_calls:
            return "", tin, tout, "", "EMPTY: 上游返回空内容", []
        if self.mode in ("openai", "anthropic"):
            sid = ""
        else:
            sid = str(data.get("session_id") or data.get("id") or "")
        return content, tin, tout, sid, "", tool_calls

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
        if self.computer_use:
            from agent_stack.agents import computer_use as CU
            allowed |= set(CU.TOOL_NAMES)
        return allowed

    def _tool_schemas(self, tools: set[str]) -> list[dict]:
        """允许工具 → 原生 tools schema（内置 + MCP input_schema）。

        只在 OpenAI 模式且有工具时非空；envelope 协议形状不变，
        无工具时请求不带 tools 字段。MCP schema 缺 type 时补
        object（多数网关要求 parameters.type == "object"）。
        """
        if self.mode not in ("openai", "anthropic") or not tools:
            return []
        schemas: list[dict] = []
        for name in ("read_file", "write_file", "list_dir",
                     "run_command"):
            if name in tools:
                schemas.append(_BUILTIN_TOOL_SCHEMAS[name])
        if self.computer_use:
            from agent_stack.agents import computer_use as CU
            schemas.extend(CU.SCHEMAS[name] for name in CU.TOOL_NAMES)
        for tool in self._mcp_tools:
            if tool["name"] not in tools:
                continue
            params = tool.get("input_schema")
            params = dict(params) if isinstance(params, dict) else {}
            params.setdefault("type", "object")
            params.setdefault("properties", {})
            schemas.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": str(tool.get("description") or ""),
                    "parameters": params,
                },
            })
        return schemas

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
        if self.computer_use:
            help_text += (
                "\n桌面 GUI 工具（computer_use）：desktop_apps 列运行中的 App；"
                "desktop_open 打开 App；desktop_ui 取带 [ref] 的 UI 树；"
                "desktop_click 点 ref；desktop_type 往输入框写文字；"
                "desktop_key 发组合键（enter/cmd+v/...）；desktop_texts 读窗口"
                "文本；desktop_snapshot/desktop_diff 看工作区文件改动。"
                "先用 desktop_ui 拿 ref 再 click/type。\n")
        return help_text

    def _resolve(self, req: RunRequest, raw: str) -> Path:
        cwd = Path(req.cwd).resolve()
        path = Path(str(raw or ".").strip() or ".")
        target = (cwd / path).resolve() if not path.is_absolute() else path.resolve()
        if target != cwd and cwd not in target.parents:
            raise ValueError(f"路径越界：{raw}")
        # 敏感面按未 resolve 的相对形状也判一遍：symlink 指向
        # .git/hooks 时 resolve 后仍在 .git 内会被抓；反之相对
        # 路径写 .env 但 resolve 到别名同样拒绝。两口径取并集。
        rel = target.relative_to(cwd)
        why = _sensitive_reason(rel) or _sensitive_reason(
            Path(*[part for part in path.parts
                   if part not in ("..", ".", "/", "\\")]))
        if why:
            raise ValueError(f"{why}：{raw}")
        return target

    @staticmethod
    def _check_parent_chain(cwd: Path, target: Path) -> None:
        """写入前逐段校验父目录不是 symlink（防换位把写引出 cwd）。

        resolve 已保证目标在 cwd 内，但 resolve 与 open 之间父目录
        可被换成 symlink（TOCTOU）。逐段 lstat 拒绝 symlink 父级，
        最后一跳靠 O_NOFOLLOW；无 O_NOFOLLOW 的平台（Windows）
        退化为打开前 is_symlink 检查，残余 TOCTOU 窗口明示于报告。
        """
        rel = target.relative_to(cwd)
        cur = cwd
        for part in rel.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"父目录是符号链接，拒绝写入：{cur}")

    def _get_cu(self):
        if self._cu is None:
            from agent_stack.agents import computer_use as CU
            if self._cu_tools is not None:
                self._cu = self._cu_tools
            else:
                self._cu = CU.ComputerUseTools(backend=self._cu_backend)
        return self._cu

    def _tool(self, req: RunRequest, name: str, args: dict) -> str:
        """工具执行唯一拦截点：原生 tool_calls 与 JSON-action 都经此。

        此前审批只挂在 JSON-action 分支，原生 tool_calls（默认主
        路径）直调执行面，审批开关开了也绕过 write/run/MCP/桌面。
        下沉到这里后两条路径同口径、只审一次；deny/timeout 返回
        未执行理由给模型换路，绝不执行。
        """
        if self._approval_enabled():
            deny = self._approve_tool(req, name, args or {})
            if deny:
                return deny
        return self._execute_tool(req, name, args)

    def _execute_tool(self, req: RunRequest, name: str, args: dict) -> str:
        from agent_stack.agents import computer_use as CU
        if name in CU.TOOL_NAMES:
            if not self.computer_use:
                return "ERROR: computer_use 未开启（驱动配置 computer_use 需要 true）"
            return self._get_cu().call(name, args, cwd=str(req.cwd))
        if name.startswith("mcp__"):
            return self._tool_mcp(req, name, args)
        handler = {
            "read_file": self._tool_read_file,
            "write_file": self._tool_write_file,
            "list_dir": self._tool_list_dir,
            "run_command": self._tool_run_command,
        }.get(name)
        if handler is None:
            return f"ERROR: 未知工具 {name}"
        try:
            return handler(req, args)
        except (OSError, ValueError) as exc:
            return f"ERROR: {type(exc).__name__}: {exc}"

    def _tool_mcp(self, req: RunRequest, name: str, args: dict) -> str:
        if not self.mcp_enabled:
            return "ERROR: MCP 工具未开启（驱动配置 mcp 需要 true）"
        surface = self._mcp()
        if name not in {t["name"] for t in self._mcp_tools}:
            return f"ERROR: 未发现的 MCP 工具 {name}（不在工具清单内）"
        payload = surface.call(name, args, actor=f"api_agent:{req.role}")
        return surface.result_text(payload)

    def _tool_read_file(self, req: RunRequest, args: dict) -> str:
        path = self._resolve(req, str(args.get("path") or ""))
        if not path.is_file():
            return f"ERROR: 不是文件：{args.get('path')}"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            if os.fstat(fd).st_size > MAX_READ_BYTES:
                return f"ERROR: 文件超过 {MAX_READ_BYTES} 字节上限"
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                data = fh.read(MAX_READ_BYTES + 1)
        finally:
            if fd >= 0:
                os.close(fd)
        return data.decode("utf-8", "replace")

    def _write_block_reason(self, cwd: Path, path: Path, raw_path: Path,
                            arg_path, ) -> str | None:
        """写文件前的 symlink 检查：目标或任一父目录是链接都拒绝。"""
        candidate = raw_path if raw_path.is_absolute() else cwd / raw_path
        if candidate.is_symlink():
            return f"ERROR: 目标是符号链接，拒绝写入：{arg_path}"
        cur = cwd
        for part in raw_path.parts[:-1]:
            if part in ("..", ".", "/", "\\"):
                continue
            cur = cur / part
            if cur.is_symlink():
                return f"ERROR: 父目录是符号链接，拒绝写入：{arg_path}"
        return None

    def _tool_write_file(self, req: RunRequest, args: dict) -> str:
        path = self._resolve(req, str(args.get("path") or ""))
        content = args.get("content")
        if not isinstance(content, str):
            return "ERROR: write_file 需要字符串 content"
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            return (f"ERROR: 内容 {len(data)} 字节超过 "
                    f"{MAX_WRITE_BYTES} 字节上限，拒绝写入")
        cwd = Path(req.cwd).resolve()
        # 未 resolve 的形状也要查：_resolve 已把 symlink
        # 解析成目标，单看 resolved 路径看不见入口是链接。
        raw_path = Path(str(args.get("path") or ""))
        block = self._write_block_reason(cwd, path, raw_path, args.get("path"))
        if block:
            return block
        self._check_parent_chain(cwd, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._check_parent_chain(cwd, path)
        if path.is_symlink():
            return f"ERROR: 目标是符号链接，拒绝写入：{args.get('path')}"
        flags = (os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, "O_NOFOLLOW", 0))
        fd = os.open(path, flags, 0o644)
        try:
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(data)
        finally:
            if fd >= 0:
                os.close(fd)
        return f"OK: 写入 {path.name}（{len(data)} 字节）"

    def _tool_list_dir(self, req: RunRequest, args: dict) -> str:
        path = self._resolve(req, str(args.get("path") or "."))
        if not path.is_dir():
            return f"ERROR: 不是目录：{args.get('path')}"
        names = []
        for item in sorted(path.iterdir())[:MAX_LIST_ENTRIES]:
            names.append(item.name + ("/" if item.is_dir() else ""))
        return "\n".join(names) or "（空目录）"

    def _run_command_denied(self, req: RunRequest, command: str) -> str | None:
        """run_command 的硬性拒绝检查（硬黑名单/沙箱拒因/Windows 策略）。"""
        # 硬黑名单：即使审批开关关（approval=off）也拒绝极端破坏命令。
        from agent_stack.agents import tool_approval as TA
        hard_why = TA.hard_deny_reason("run_command", {"command": command})
        if hard_why:
            TA.audit_hard_deny("run_command", hard_why, {
                "topic": req.topic, "key": req.key, "role": req.role})
            return (f"ERROR: 命令被硬黑名单拒绝（{hard_why}）："
                    f"{command[:80]}（审批关闭也不放行）")
        from agent_stack.runtime import sandbox as SANDBOX
        why = SANDBOX.refuse_reason(command)
        if why:
            return f"ERROR: 命令被拒绝：{why}"
        if os.name == "nt":
            win_why = _win_command_allowed(
                command, allow_unsafe=_unsandboxed_opt_in())
            if win_why:
                return f"ERROR: 命令被 Windows 安全策略拒绝（{win_why}）：{command[:80]}"
        return None

    def _ast_fallback_result(self, req: RunRequest, command: str) -> str | None:
        """沙箱降级层（默认关）：双键 opt-in 下用 AST 白名单跑 python -c。"""
        from agent_stack.core import sandbox_policy as SPOLICY
        from agent_stack.runtime import ast_fallback as ASTFB
        if SPOLICY.mode() == "required" and ASTFB.enabled():
            return ("ERROR: 沙箱策略 required 且 bwrap 不可用，"
                    "命令未执行（AST 降级层不适用于 required）")
        fb = ASTFB.try_run_python(command, req.cwd, timeout=60)
        if fb is not None:
            return (f"[沙箱降级：{fb.note}]\n"
                    f"rc={fb.rc}\n{fb.output[:MAX_TOOL_OUTPUT]}")
        return None

    def _run_sandboxed_command(self, req: RunRequest, command: str) -> str:
        """把模型命令关进最小可见沙箱后执行（或 fail-closed 拒绝）。"""
        from agent_stack.runtime import sandbox as SANDBOX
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
        if degraded and not _unsandboxed_opt_in():
            # fail-closed：无沙箱/网络未隔离时模型命令默认
            # 不执行。标注后照跑不是边界——裸跑宿主等于把
            # 控制面权限交给模型。运维 opt-in 才放行。
            SANDBOX.emit_degraded(
                "sandbox.api_agent.degraded",
                [f"run_command 沙箱不可用已拒绝执行：{note}"],
                fallback="refused")
            return (f"ERROR: 沙箱不可用，命令未执行（{note}）。"
                    f"运维确需裸跑请设 {ALLOW_UNSANDBOXED_ENV}=1")
        if degraded:
            SANDBOX.emit_degraded(
                "sandbox.api_agent.degraded",
                [f"run_command 运维 opt-in 无沙箱裸跑：{note}"],
                fallback="unsandboxed-opt-in")
            # AST 白名单降级层（第九批，默认关）：已 opt-in
            # 裸跑的前提下，python -c 片段改走白名单求值——
            # 比裸 shell 更严，但**非真沙箱、未隔离**，双键
            # opt-in 才启用（runtime/ast_fallback）。未设
            # ALLOW_UNSANDBOXED 时已在上方 fail-closed 拒绝，
            # AST 双键不单独构成裸跑授权（安全优先）。
            # policy required 时永不降级：该 fail-closed 拒绝。
            fb_result = self._ast_fallback_result(req, command)
            if fb_result is not None:
                return fb_result
        from agent_stack.ports import exec as P_EXEC
        result = P_EXEC.run(argv, cwd=req.cwd, timeout=60)
        text = (result.all or "")[:MAX_TOOL_OUTPUT]
        label = f"[沙箱降级：{note}]\n" if degraded else ""
        return f"{label}rc={result.rc}\n{text}"

    def _tool_run_command(self, req: RunRequest, args: dict) -> str:
        if self.tools != "full":
            return "ERROR: run_command 未开启（tools 需要 full）"
        command = str(args.get("command") or "").strip()
        if not command:
            return "ERROR: run_command 需要 command"
        denied = self._run_command_denied(req, command)
        if denied:
            return denied
        return self._run_sandboxed_command(req, command)

    # ── 会话压缩（默认关） ──────────────────────────────────
    def _make_compressor(self, req: RunRequest, deadline: float):
        """开关开时构造压缩器；摘要调用走同一 endpoint 的单次无工具请求。"""
        if not SC.enabled(self.compress_opt):
            return None
        window = self.context_window or SC.window_from_env()
        model = req.model or self.model
        summary_req = (replace(req, model=self.summary_model)
                       if self.summary_model else req)
        holder: dict = {}

        def _summarize(prompt_messages: list[dict], max_tokens: int) -> str:
            limit = self._call_timeout(deadline)
            if not limit:
                raise RuntimeError("摘要超出时间预算")
            status, data, error = self._post(
                summary_req, prompt_messages, None, timeout=min(limit, 120),
                max_tokens=max_tokens)
            if data is None:
                raise RuntimeError(f"摘要请求失败 HTTP {status}: {error}")
            content, tin, tout, _sid, parse_error, _calls = self._parse(data)
            comp = holder.get("compressor")
            if comp is not None:
                comp.add_summary_usage(tin, tout)
            if parse_error:
                raise RuntimeError(f"摘要响应无效：{parse_error}")
            return content

        compressor = SC.SessionCompressor(
            endpoint=self.endpoint, model=model, window=window,
            summarizer=_summarize,
            summary_window=(self.summary_window or None))
        holder["compressor"] = compressor
        return compressor

    # ── 主入口 ──────────────────────────────────────────────
    def _preflight_error(self, req: RunRequest):
        if not self.endpoint:
            return RunResult(
                rc=1,
                error="api 驱动缺少 endpoint：条目里写 endpoint，"
                      "或写 provider 引用预设"
                      "（magpie/litellm/ollama/openrouter）",
                meta={"protocol": PROTOCOL})
        if self.mode in ("openai", "anthropic") and not (req.model or self.model):
            src = (f"provider {self.provider} 的 /models 清单"
                   if self.provider else "该 endpoint 的 /models 清单")
            return RunResult(
                rc=1,
                error=f"api 驱动 {self.name!r} 未选 model：从{src}里"
                      "选一个填入 agents.json 驱动条目的 model；"
                      "可选清单跑 python3 scripts/bootstrap.py --check"
                      " 或 agent-stack agents 看网关探测结果",
                meta={"protocol": PROTOCOL, "provider": self.provider})
        return None

    def _timeout_result(self, req: RunRequest, *, last: str, total_in: int,
                        total_out: int, started: float, messages: list[dict],
                        compressor, step: int) -> RunResult:
        return RunResult(
            rc=124, out=last, model=req.model or self.model,
            input_tokens=total_in, output_tokens=total_out,
            elapsed=round(time.time() - started, 1),
            error="默认 agent 超出时间预算",
            conversation=messages,
            meta=_with_compress(
                {"protocol": PROTOCOL,
                 "backend": "api-default-agent",
                 "tools": self.tools, "steps": step}, compressor))

    def _http_failure_result(self, req: RunRequest, *, last: str,
                             total_in: int, total_out: int, started: float,
                             error: str, status: int,
                             supply_chain: list[dict], messages: list[dict],
                             compressor, step: int) -> RunResult:
        return RunResult(
            rc=1, out=last, model=req.model or self.model,
            input_tokens=total_in, output_tokens=total_out,
            elapsed=round(time.time() - started, 1), error=error,
            conversation=messages,
            meta=_with_compress(
                {"protocol": PROTOCOL,
                 "backend": "api-default-agent",
                 "tools": self.tools, "steps": step,
                 "http_status": status,
                 **_supply_meta(supply_chain)}, compressor))

    def _parse_failure_result(self, req: RunRequest, *, last: str,
                              total_in: int, total_out: int, started: float,
                              parse_error: str, messages: list[dict],
                              compressor, step: int) -> RunResult:
        return RunResult(
            rc=1, out=last, model=req.model or self.model,
            input_tokens=total_in, output_tokens=total_out,
            elapsed=round(time.time() - started, 1),
            error=parse_error, conversation=messages,
            meta=_with_compress(
                {"protocol": PROTOCOL,
                 "backend": "api-default-agent",
                 "tools": self.tools, "steps": step}, compressor))

    def _tool_disabled_result(self, req: RunRequest, *, last: str,
                              total_in: int, total_out: int, started: float,
                              messages: list[dict], compressor,
                              step: int) -> RunResult:
        return RunResult(
            rc=1, out=last,
            model=req.model or self.model,
            input_tokens=total_in,
            output_tokens=total_out,
            elapsed=round(time.time() - started, 1),
            error="模型返回 tool_calls 但工具未开启",
            conversation=messages,
            meta=_with_compress(
                {"protocol": PROTOCOL,
                 "backend": "api-default-agent",
                 "tools": self.tools, "steps": step},
                compressor))

    def _post_with_overflow(self, req: RunRequest, messages: list[dict],
                            tool_schemas: list[dict], *, deadline: float,
                            limit: float, max_tokens: int, endpoint: str,
                            compressor, compressed_retry: bool):
        status, data, error = self._post(
            req, messages, tool_schemas, timeout=limit,
            max_tokens=max_tokens, endpoint=endpoint)
        if (data is None and compressor is not None
                and not compressed_retry
                and SC.is_context_overflow(status, error)):
            messages, cev = compressor.maybe_compress(
                messages, force_hygiene=True)
            if cev and cev.get("changed"):
                compressed_retry = True
                limit2 = self._call_timeout(deadline)
                if limit2:
                    status, data, error = self._post(
                        req, messages, tool_schemas, timeout=limit2,
                        max_tokens=max_tokens, endpoint=endpoint)
        return status, data, error, compressed_retry, messages

    def _supply_failure_switch(self, ev, *, endpoint: str, status: int,
                               attempt: int, session_key: str, tried: set,
                               supply_chain: list[dict], deadline: float):
        if self._supply_pool is None:
            return None
        self._supply_pool.on_result(
            endpoint, False, kind=ev.kind, retry_after_s=ev.retry_after_s)
        nxt = self._supply_pool.allocate(key=session_key, exclude=tried)
        has_alt = bool(nxt.supply and nxt.supply.name != endpoint)
        dec = _RES.decide(
            ev, mode=_RES.MODE_DIRECT, attempt=attempt,
            budget_s=max(0.0, deadline - time.time()),
            has_alternatives=has_alt)
        supply_chain.append({
            "endpoint": endpoint, "status": status,
            "kind": ev.kind, "action": dec.kind,
            "weight_after": self._supply_pool.states[endpoint].weight,
            "wait_s": round(dec.wait_s, 2)})
        if dec.should_switch and has_alt and attempt < 2:
            return nxt.supply.name
        return None

    def _transient_retry_action(self, ev, *, status: int, error: str,
                                attempt: int, deadline: float,
                                cur_tokens: int):
        if not (attempt < 2 and deadline - time.time() > 3 and (
                status in TRANSIENT_STATUS
                or _TB.is_token_limit_error(f"HTTP {status}: {error}"))):
            return False, cur_tokens
        if _TB.is_token_limit_error(f"HTTP {status}: {error}"):
            nxt = _TB.shrink(cur_tokens)
            if nxt < cur_tokens:
                return True, nxt
            return False, cur_tokens
        if status in TRANSIENT_STATUS:
            wdec = _RES.decide(
                ev, mode=_RES.MODE_DIRECT, attempt=attempt,
                wait_base_s=1.5, wait_cap_s=8.0,
                jitter=os.environ.get(
                    "AGENT_STACK_API_SUPPLY_JITTER", "1") != "0")
            time.sleep(min(wdec.wait_s, (deadline - time.time()) / 4))
            return True, cur_tokens
        return False, cur_tokens

    def _call_step(self, req: RunRequest, messages: list[dict],
                   tool_schemas: list[dict], *, deadline: float,
                   started: float, session_key: str,
                   supply_chain: list[dict], compressor, step: int,
                   last: str, total_in: int, total_out: int, sid: str):
        content, tin, tout, call_sid, parse_error = "", 0, 0, "", ""
        tool_calls: list[dict] = []
        cur_tokens = self.max_tokens
        compressed_retry = False
        endpoint = self.endpoint
        tried: set[str] = set()
        data = None
        for attempt in range(3):
            limit = self._call_timeout(deadline)
            if not limit:
                return self._timeout_result(
                    req, last=last, total_in=total_in, total_out=total_out,
                    started=started, messages=messages,
                    compressor=compressor, step=step), None
            if self._supply_pool is not None and endpoint not in tried:
                alloc = self._supply_pool.allocate(
                    key=session_key, exclude=tried)
                if alloc.supply is not None:
                    endpoint = alloc.supply.name
                    if alloc.panic:
                        supply_chain.append({"endpoint": endpoint,
                                             "panic": True})
            tried.add(endpoint)
            (status, data, error, compressed_retry,
             messages) = self._post_with_overflow(
                req, messages, tool_schemas, deadline=deadline, limit=limit,
                max_tokens=cur_tokens, endpoint=endpoint,
                compressor=compressor, compressed_retry=compressed_retry)
            if data is None:
                ev = _supply_failure(error, status)
                switched = self._supply_failure_switch(
                    ev, endpoint=endpoint, status=status, attempt=attempt,
                    session_key=session_key, tried=tried,
                    supply_chain=supply_chain, deadline=deadline)
                if switched is not None:
                    endpoint = switched
                    continue
                retry, cur_tokens = self._transient_retry_action(
                    ev, status=status, error=error, attempt=attempt,
                    deadline=deadline, cur_tokens=cur_tokens)
                if retry:
                    continue
                return self._http_failure_result(
                    req, last=last, total_in=total_in, total_out=total_out,
                    started=started, error=error, status=status,
                    supply_chain=supply_chain, messages=messages,
                    compressor=compressor, step=step), None
            if self._supply_pool is not None:
                self._supply_pool.on_result(endpoint, True)
                supply_chain.append({"endpoint": endpoint, "ok": True})
            (content, tin, tout, call_sid, parse_error,
             tool_calls) = self._parse(data)
            total_in += tin
            total_out += tout
            sid = call_sid or sid
            if not parse_error:
                break
            if (parse_error.startswith(("EMPTY:", "TRUNCATED:"))
                    and attempt < 2 and deadline - time.time() > 3):
                cur_tokens = _TB.escalate(cur_tokens)
                time.sleep(1.5)
                continue
            break
        return None, {
            "data": data, "content": content, "parse_error": parse_error,
            "tool_calls": tool_calls, "total_in": total_in,
            "total_out": total_out, "sid": sid, "messages": messages,
        }

    def _run_native_tool_calls(self, req: RunRequest, content: str,
                               tool_calls: list[dict], tools: list[str],
                               messages: list[dict]) -> None:
        messages.append({
            "role": "assistant",
            "content": content or None,
            "tool_calls": [c["raw"] for c in tool_calls],
        })
        for call in tool_calls:
            name = _TOOL_ALIASES.get(call["name"], call["name"])
            if call["args_error"]:
                result_text = f"ERROR: {call['args_error']}"
            elif name in tools:
                result_text = self._tool(req, name, call["args"])
            else:
                result_text = f"ERROR: 未知或未开启的工具 {call['name']}"
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"],
                "content": result_text[:MAX_TOOL_OUTPUT],
            })

    def _apply_text_tool_action(self, req: RunRequest, content: str,
                                tools: list[str], messages: list[dict]) -> bool:
        action = extract_json(content)
        name = str(action.get("tool") or action.get("action") or "") \
            if isinstance(action, dict) else ""
        name = _TOOL_ALIASES.get(name, name)
        if not (tools and name in tools):
            return False
        args = action.get("args") if isinstance(action.get("args"), dict) else {}
        # 审批在 _tool 单一拦截点（与原生 tool_calls 同口径），
        # 这里不再单独审，避免双重审批/双建 gate。
        result_text = self._tool(req, name, args)[:MAX_TOOL_OUTPUT]
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user",
                         "content": f"TOOL_RESULT {name}:\n{result_text}"})
        return True

    def _final_text_result(self, req: RunRequest, data: dict, content: str, *,
                           sid: str, total_in: int, total_out: int,
                           started: float, messages: list[dict], compressor,
                           step: int, supply_chain: list[dict]) -> RunResult:
        return RunResult(
            rc=0, out=content, model=str(data.get("model") or
                                         req.model or self.model),
            session_id=sid, input_tokens=total_in,
            output_tokens=total_out,
            elapsed=round(time.time() - started, 1),
            conversation=messages,
            meta=_with_compress(
                {**self._meta(step),
                 "negotiated_params": sorted(self._negotiated(
                     req.model or self.model)),
                 **_supply_meta(supply_chain)}, compressor))

    def run(self, req: RunRequest) -> RunResult:
        started = time.time()
        self._approval_log = []
        preflight = self._preflight_error(req)
        if preflight is not None:
            return preflight
        messages: list[dict] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        tools = self._allowed_tools()
        tool_schemas = self._tool_schemas(tools)
        prompt = req.prompt + (self._tool_help(tools) if tools
                               or self._mcp_errors else "")
        messages.append({"role": "user", "content": prompt})
        budget = int(req.timeout or self.timeout_s)
        deadline = started + budget
        compressor = self._make_compressor(req, deadline)
        total_in = total_out = 0
        sid = ""
        last = ""
        supply_chain: list[dict] = []
        session_key = f"{req.topic or ''}|{req.key or ''}|{req.role}"
        steps = self.max_steps if tools else 1
        for step in range(1, steps + 1):
            if SHUTDOWN.requested():
                return RunResult(rc=SHUTDOWN.STOPPED_RC, stopped=True,
                                 out=last, model=req.model or self.model,
                                 elapsed=round(time.time() - started, 1),
                                 error=f"停止中：{SHUTDOWN.reason()}",
                                 conversation=messages,
                                 meta=_with_compress(
                                     {"protocol": PROTOCOL,
                                      "backend": "api-default-agent"},
                                     compressor))
            if compressor is not None:
                messages, _cev = compressor.maybe_compress(messages)
            failure, outcome = self._call_step(
                req, messages, tool_schemas, deadline=deadline,
                started=started, session_key=session_key,
                supply_chain=supply_chain, compressor=compressor, step=step,
                last=last, total_in=total_in, total_out=total_out, sid=sid)
            if failure is not None:
                return failure
            data = outcome["data"]
            content = outcome["content"]
            parse_error = outcome["parse_error"]
            tool_calls = outcome["tool_calls"]
            total_in = outcome["total_in"]
            total_out = outcome["total_out"]
            sid = outcome["sid"]
            messages = outcome["messages"]
            if parse_error:
                return self._parse_failure_result(
                    req, last=last, total_in=total_in, total_out=total_out,
                    started=started, parse_error=parse_error,
                    messages=messages, compressor=compressor, step=step)
            last = content
            if tool_calls:
                if not tools:
                    if not content:
                        return self._tool_disabled_result(
                            req, last=last, total_in=total_in,
                            total_out=total_out, started=started,
                            messages=messages, compressor=compressor,
                            step=step)
                else:
                    self._run_native_tool_calls(
                        req, content, tool_calls, tools, messages)
                    continue
            if self._apply_text_tool_action(req, content, tools, messages):
                continue
            messages.append({"role": "assistant", "content": content})
            return self._final_text_result(
                req, data, content, sid=sid, total_in=total_in,
                total_out=total_out, started=started, messages=messages,
                compressor=compressor, step=step, supply_chain=supply_chain)
        return RunResult(
            rc=1, out=last, model=req.model or self.model,
            input_tokens=total_in, output_tokens=total_out,
            elapsed=round(time.time() - started, 1),
            error=f"工具循环超过 max_steps={self.max_steps}",
            conversation=messages,
            meta=_with_compress(self._meta(steps), compressor))

    def _meta(self, steps: int) -> dict:
        meta = {"protocol": PROTOCOL, "backend": "api-default-agent",
                "tools": self.tools, "steps": steps}
        if self._approval_log:
            meta["tool_approvals"] = list(self._approval_log)
        return meta


def _with_compress(meta: dict, compressor) -> dict:
    """压缩默认关时 meta 保持原样（不新增键）；开时附统计。"""
    if compressor is not None:
        meta["session_compress"] = compressor.stats()
    return meta


def _supply_failure(error: str, status: int):
    """复用唯一的失败证据分类器（不新增第二套正则）。"""
    from agent_stack.gateways.model import failure as _F
    return _F.classify(str(error or ""), status=int(status or 0))


def _supply_meta(chain: list[dict]) -> dict:
    """逐跳供给决策记录（对标 New API 请求策略决策记录）；无备选链时为空。"""
    return {"supply_chain": list(chain)} if chain else {}


__all__ = ["ApiAgent", "PROTOCOL"]
