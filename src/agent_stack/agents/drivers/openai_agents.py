"""openai_agents —— OpenAI Agents SDK 作可选执行后端。

定位：与 cli / http / mailbox / api 并列的一种 driver，让一个 Unit
可以跑在 Agents SDK（openai/openai-agents-python，MIT，OpenAI Swarm
的官方生产后继）上。它是**可选依赖**：模块 import 时不 import SDK，
核心零依赖定位不受影响；只有配置里显式选了这个 driver 且真正 run
时才惰性 import，缺失就明确失败并给出安装命令，绝不静默换一家
执行、绝不伪造结果。

为什么只作 driver、不作编排层：SDK 的 handoff 是模型驱动的自由
转移，本项目的权威在控制面（拆分/预算/验证/合并/交付）。所以
handoff 在这里被关进一轮 driver 调用内部——转移只影响"这一轮
谁在说话"，不等于 Unit 完成，更不等于交付；轮次结果仍要过
确定性验证与独立 checker。配置了 handoffs 才建，不配就没有。

第二十三批补全三面（都只在配置显式开启/声明时生效，缺 SDK 能力
面时明确失败、不静默降级丢弃配置）：

1. **handoff 工具面**：handoff 条目可带 ``tool_name`` /
   ``tool_description`` / ``input_filter``（``strip_tools`` /
   ``keep_recent:N``）/ ``record``，经 SDK ``handoff()`` 构造
   （工具名/描述覆盖、上下文裁剪、on_handoff 留痕进 meta）。
   ``tools`` 条目经 ``Agent.as_tool()`` 把子 agent 暴露成工具
   （agent-as-tool，不转移控制权，与 handoff 语义分开）。
   名字/工具名重名或非法配置当场明确失败，不静默跳过。
2. **guardrail 接 SDK 原生形状**：本仓 ``agents/guardrails.py``
   的判定包成 SDK ``InputGuardrail`` / ``OutputGuardrail``
   （async guardrail_function → GuardrailFunctionOutput）。
   口径与 session 层一致：input 注入预筛默认只记录不 tripwire
   （``guardrails_input_tripwire: true`` 才真熔断），output
   密钥护栏 tripwire 即判失败。``guardrails`` opts 可选
   ``off|input|output|both``（默认 both）；未显式配置且 SDK
   无 guardrail 面时跳过并在 meta 明说，显式配置了却没有
   该面则明确失败。tripwire 异常映射为 rc=1 + meta 留痕，
   不冒泡、不伪造输出。
3. **session 接 SDK Session 协议**：``session`` opts 开启后，
   用 ``store/session_items.SessionItems``（四方法 + sha256
   完整性）包一层 async 适配器传给 ``Runner.run_sync(session=)``，
   SDK 自己读历史/追加新项；历史篡改在 run 前预检明确失败。
   与 session_history 包装层（opts.session_items/session_replay）
   双开由程序拦截：包装层给本驱动打 SESSION_HISTORY_MARKER
   标记，run 入口检测到标记 + opts.session 同时开就明确失败
   并说明二选一（两边都存历史会重复入账/回放两遍），不执行
   本轮、不写任何一边历史。单开任一边行为不变。

配置（config/agents.json 的驱动条目，注册见 drivers/__init__.py）::

    {"type": "openai_agents", "model": "gpt-...",
     "base_url": "http://127.0.0.1:8317/v1",  # 可选，OpenAI 兼容端点
                                          # （magpie/本地）；别名 endpoint
     "api_style": "chat_completions",     # 可选，chat_completions|responses
     "agent_name": "executor",            # 可选，默认用角色名
     "instructions": "……",                # 可选，追加到角色说明后
     "handoffs": [{"name": "reviewer",    # 可选，driver 内转移目标
                   "instructions": "……", "model": "…",
                   "tool_name": "transfer_to_reviewer",
                   "tool_description": "……",
                   "input_filter": "strip_tools"}],
     "tools": [{"name": "researcher", "instructions": "……",
                "tool_name": "ask_researcher",
                "tool_description": "……"}],
     "guardrails": "both",                # off|input|output|both
     "guardrails_input_tripwire": false,  # input 预筛是否真熔断
     "session": {"id": "槽位键", "path": "…/session-items.db",
                 "max_items": 500},       # 或 true / "session_id"
     "max_turns": 10,                     # 可选，SDK 轮次上限
     "api_key_env": "OPENAI_API_KEY"}     # 可选，只查存在性不读值进日志

密钥口径：密钥只从环境读（`api_key_env` 指定变量名，缺省
OPENAI_API_KEY），不进配置、不落日志/meta；无 base_url 时 SDK
自己读环境，本模块只做存在性预检。base_url 面（真实证明线
批次3，2026-12-30）：opts ``base_url``（别名 ``endpoint``，与
api driver 同名）> 环境变量 OPENAI_BASE_URL；经 SDK
``OpenAIProvider(base_url=, api_key=<环境值直传>, use_responses=)``
+ ``RunConfig(tracing_disabled=True)`` 接入——兼容端点默认走
Chat Completions（``api_style: responses`` 才用 Responses API），
且关 SDK 云端 tracing（本地/magpie 端点的提示词不外发 OpenAI
tracing）。base_url 模式下 model 必填（SDK 默认模型名发到兼容
端点只会错）、密钥环境变量必填（本地端点放占位值即可），缺失
明确失败；base_url 带内嵌凭据（userinfo）/query 一律拒绝，
密钥不许藏进 URL。子 agent（handoff/tools）未写 model 时回落
主模型，不让 SDK 默认模型名漏到兼容端点（真包实测）。

第四十七批版本探测与形状兼容矩阵：import 后先核五面
（core=Agent+Runner.run_sync 必备；handoff/as_tool/guardrails/
session 为配置用到才必备），版本取 ``__version__``、缺失时
真包才回落发行元数据（openai-agents），都读不到写未知不编造。
core 缺面 run 前明确失败；可选面缺失的既有明确失败带版本信息；
成功/失败 meta 都带 ``sdk_version`` 与 ``sdk_surfaces``，部署时
能一眼看出跑的是哪版、缺哪面。doctor 面只读发行元数据报版本，
不 import SDK 探形状（探活无副作用纪律），形状以 run 时为准。

已知限制：真包 openai-agents 0.30.0 已实测（2026-12-30，
五面矩阵全 true，本地 OpenAI 兼容假上游真 HTTP 跑通
core/guardrails/handoff/as_tool/session，opt-in
``tests/unit/test_agents_sdk_real.py``；假上游只证明 SDK 形状
与本驱动接线，不证明真模型质量）；真 OpenAI 云端仍未联调
（无 key）。`RunRequest.timeout` 无法强制中断同步的
`Runner.run_sync`，超时只能靠 SDK 自身与调用方预算闸，meta
里如实标注。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from pathlib import Path
from urllib.parse import urlparse

from agent_stack.agents import guardrails as GR
from agent_stack.agents.drivers.base import (
    SESSION_HISTORY_MARKER, RunRequest, RunResult)
from agent_stack.store.session_items import SessionIntegrityError, SessionItems

INSTALL_HINT = "pip install 'agent-stack[agents]'（或 pip install openai-agents）"

_GUARDRAIL_MODES = ("off", "input", "output", "both")
_API_STYLES = ("chat_completions", "responses")
_TOOL_ITEM_MARKERS = ("function_call", "tool_call", "tool_result",
                      "function_call_output")


class _ConfigError(ValueError):
    """driver 配置非法：明确失败，不静默跳过/降级。"""


# ── 版本探测与形状兼容矩阵（第四十七批）──────────────────────
# 面 -> (必备属性说明, 何时必备, 缺面行为)。core 缺面整轮不跑；
# 其余面只在配置用到时必备，未用到缺面不挡裸跑（旧 SDK 也能
# 跑基础轮次），用到却缺面明确失败不静默丢弃配置。
SDK_COMPATIBILITY = (
    ("core", "Agent + Runner.run_sync", "恒必备",
     "run 前明确失败"),
    ("handoff", "handoff()", "handoff 带 tool_name/description/"
     "input_filter 时", "明确失败不静默丢弃"),
    ("as_tool", "Agent.as_tool", "配置 tools 时",
     "明确失败不静默丢弃"),
    ("guardrails", "InputGuardrail/OutputGuardrail/"
     "GuardrailFunctionOutput", "guardrails 显式配置时",
     "显式配置明确失败；未显式跳过并 meta 明说"),
    ("session", "Runner.run_sync(session=)", "配置 session 时",
     "明确失败不静默丢历史"),
)


def sdk_version(sdk) -> tuple[str | None, str]:
    """读 SDK 版本：__version__ 优先，真包回落发行元数据。

    返回 (版本或 None, 来源)。假模块（无 __spec__）不查发行
    元数据——本机若装了真包，拿真包版本冒充假模块会误导。
    版本值截断防异常形状刷爆 meta/错误文案。
    """
    raw = getattr(sdk, "__version__", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()[:64], "__version__"
    if getattr(sdk, "__spec__", None) is not None:
        try:
            from importlib.metadata import version as _dist_version
            found = _dist_version("openai-agents")
        except Exception:  # noqa: swallow（元数据读不到=版本未知，不编造）
            found = ""
        if found and str(found).strip():
            return str(found).strip()[:64], "distribution"
    return None, "unknown"


def _session_surface(sdk) -> bool:
    """Runner.run_sync 是否认 session=（签名探测，不真跑）。"""
    run_sync = getattr(getattr(sdk, "Runner", None), "run_sync", None)
    if not callable(run_sync):
        return False
    try:
        params = inspect.signature(run_sync).parameters
    except (TypeError, ValueError):  # noqa: swallow（签名读不到=形状未知，按缺面处理）
        return False
    if "session" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params.values())


def sdk_compatibility(sdk) -> dict:
    """形状兼容矩阵实测：版本 + 五面有无 + 缺面清单。"""
    version, source = sdk_version(sdk)
    surfaces = {
        "core": callable(getattr(sdk, "Agent", None)) and callable(
            getattr(getattr(sdk, "Runner", None), "run_sync", None)),
        "handoff": callable(getattr(sdk, "handoff", None)),
        "as_tool": callable(getattr(
            getattr(sdk, "Agent", None), "as_tool", None)),
        "guardrails": all(hasattr(sdk, a) for a in (
            "InputGuardrail", "OutputGuardrail",
            "GuardrailFunctionOutput")),
        "session": _session_surface(sdk),
    }
    return {"version": version, "version_source": source,
            "surfaces": surfaces,
            "missing": [k for k, v in surfaces.items() if not v]}


def _version_label(compat: dict) -> str:
    return compat["version"] or "未知（无 __version__/发行元数据）"


# ── SDK Session 协议适配 ──────────────────────────────────────
class SdkSessionAdapter:
    """把 SessionItems 包成 SDK Session 协议（async 四方法）。

    SDK Runner 每轮 await get_items 读历史、add_items 追加新项；
    本仓存储是同步 sqlite + 完整性校验，适配器只做 async 形状
    转换，不改语义：篡改历史 get_items 照样抛
    SessionIntegrityError（driver 预检会先拦下）。条目形状：
    SDK 传 dict（消息/工具项），原样存取不解释。
    """

    def __init__(self, items: SessionItems) -> None:
        self._items = items
        self.session_id = items.session_id

    async def get_items(self, limit: int | None = None) -> list[dict]:
        return self._items.get_items(limit)

    async def add_items(self, items: list[dict]) -> None:
        self._items.add_items([dict(i) for i in items])

    async def pop_item(self) -> dict | None:
        return self._items.pop_item()

    async def clear_session(self) -> None:
        self._items.clear_session()


# ── handoff input_filter ──────────────────────────────────────
def _is_tool_item(item) -> bool:
    if not isinstance(item, dict):
        return False
    kind = str(item.get("type") or item.get("role") or "")
    return any(m in kind for m in _TOOL_ITEM_MARKERS)


def make_input_filter(spec: str):
    """把配置字符串变成 SDK handoff input_filter 可调用。

    SDK 形状：filter(HandoffInputData) -> HandoffInputData，
    数据面有 input_history / pre_handoff_items / new_items 与
    clone(...)。这里只裁 input_history（转移前历史）：strip_tools
    剥工具调用/结果项（接收方不看工具噪声，与 handoff_filter
    strip_tool_results 同口径），keep_recent:N 只留最近 N 项。
    clone 不可用时退化为就地替换属性——假模块/旧 SDK 形状下
    也不静默不裁。
    """
    spec = str(spec or "").strip()
    if spec == "strip_tools":
        def keep(items):
            return [i for i in items if not _is_tool_item(i)]
    elif spec.startswith("keep_recent:"):
        try:
            n = int(spec.split(":", 1)[1])
        except ValueError:
            raise _ConfigError(f"input_filter 非法: {spec!r}")
        if n <= 0:
            raise _ConfigError(f"input_filter 非法: {spec!r}（N 须为正）")

        def keep(items):
            return list(items)[-n:]
    else:
        raise _ConfigError(
            f"input_filter 不认识: {spec!r}"
            "（可选 strip_tools / keep_recent:N）")

    def _filter(data):
        history = getattr(data, "input_history", None)
        if isinstance(history, (list, tuple)):
            filtered = keep(list(history))
        elif isinstance(history, str):
            filtered = history  # 字符串历史无项可裁，原样
        else:
            filtered = history
        clone = getattr(data, "clone", None)
        if callable(clone):
            return clone(input_history=filtered)
        data.input_history = filtered
        return data

    return _filter


class OpenAIAgentsDriver:
    """Agents SDK 驱动。构造参数来自 config/agents.json 的驱动条目。"""

    def __init__(self, name: str, opts: dict | None = None) -> None:
        opts = dict(opts or {})
        self.name = name
        self.model = str(opts.get("model") or "").strip()
        self.agent_name = str(opts.get("agent_name") or "").strip()
        self.instructions = str(opts.get("instructions") or "")
        raw_handoffs = opts.get("handoffs") or []
        self.handoffs = [h for h in raw_handoffs if isinstance(h, dict)] \
            if isinstance(raw_handoffs, list) else []
        raw_tools = opts.get("tools") or []
        self.tools = [t for t in raw_tools if isinstance(t, dict)] \
            if isinstance(raw_tools, list) else []
        try:
            self.max_turns = max(1, int(opts.get("max_turns") or 10))
        except (TypeError, ValueError):  # noqa: swallow（坏配置回落默认轮次，不砸会话）
            self.max_turns = 10
        self.api_key_env = str(opts.get("api_key_env") or "").strip()
        self.base_url = str(opts.get("base_url") or "").strip()
        self.endpoint = str(opts.get("endpoint") or "").strip()
        self.api_style = str(opts.get("api_style") or "").strip().lower()
        self.guardrails_explicit = "guardrails" in opts
        mode = str(opts.get("guardrails") or "both").strip().lower()
        self.guardrails_mode = mode if mode in _GUARDRAIL_MODES else ""
        self.input_tripwire = bool(opts.get("guardrails_input_tripwire"))
        self.session_opts = opts.get("session")
        # session_history 包装层套上时置 True（见 base 标记常量）；
        # 与 opts.session 双开在 run 入口拦截。
        setattr(self, SESSION_HISTORY_MARKER, False)
        self._handoff_events: list[dict] = []
        self._compat: dict = {"version": None,
                              "version_source": "unknown",
                              "surfaces": {}, "missing": []}

    # ── 配置校验（名字/工具名唯一，非法当场失败）──────────────
    def _validate_entries(self) -> None:
        seen_names: set[str] = set()
        seen_tools: set[str] = set()
        for kind, entries in (("handoffs", self.handoffs),
                              ("tools", self.tools)):
            for e in entries:
                ename = str(e.get("name") or "").strip()
                if not ename:
                    raise _ConfigError(f"{kind} 条目缺 name: {e!r}")
                if ename in seen_names:
                    raise _ConfigError(f"{kind} 名字重名: {ename!r}")
                seen_names.add(ename)
                tool = str(e.get("tool_name") or "").strip()
                if tool:
                    if tool in seen_tools:
                        raise _ConfigError(f"tool_name 重名: {tool!r}")
                    seen_tools.add(tool)
                if e.get("input_filter"):
                    make_input_filter(str(e["input_filter"]))  # 校验形状

    # ── guardrails 原生形状 ───────────────────────────────────
    def _sdk_guardrails(self, sdk) -> tuple[list, list, str]:
        """返回 (input_guardrails, output_guardrails, 状态说明)。

        SDK 无 guardrail 面：显式配置过 → _ConfigError 明确失败；
        未显式配置 → 跳过并明说 unavailable，不假装已接。
        """
        if not self.guardrails_mode:
            raise _ConfigError(
                "guardrails 配置非法（可选 off|input|output|both）")
        if self.guardrails_mode == "off":
            return [], [], "off"
        have = all(hasattr(sdk, a) for a in
                   ("InputGuardrail", "OutputGuardrail",
                    "GuardrailFunctionOutput"))
        if not have:
            if self.guardrails_explicit:
                raise _ConfigError(
                    "配置了 guardrails 但 SDK 无 InputGuardrail/"
                    "OutputGuardrail 面，拒绝静默丢弃护栏"
                    f"（SDK 版本 {_version_label(self._compat)}）")
            return [], [], "unavailable"
        inputs: list = []
        outputs: list = []
        if self.guardrails_mode in ("input", "both"):
            check = GR.prompt_injection_guardrail()

            async def _input_fn(ctx, agent, text, _check=check):
                verdict = GR.run_guardrails(
                    [_check], GR.GuardrailContext(
                        kind=GR.INPUT, text=str(text or "")))
                tripped = verdict.blocked
                return sdk.GuardrailFunctionOutput(
                    output_info={
                        "guardrail": _check.name, "tripped": tripped,
                        "reasons": verdict.reasons()},
                    tripwire_triggered=bool(
                        tripped and self.input_tripwire))

            inputs.append(sdk.InputGuardrail(
                guardrail_function=_input_fn, name=check.name))
        if self.guardrails_mode in ("output", "both"):
            check = GR.secret_leak_guardrail()

            async def _output_fn(ctx, agent, text, _check=check):
                verdict = GR.run_guardrails(
                    [_check], GR.GuardrailContext(
                        kind=GR.OUTPUT, text=str(text or "")))
                return sdk.GuardrailFunctionOutput(
                    output_info={
                        "guardrail": _check.name,
                        "tripped": verdict.blocked,
                        "reasons": verdict.reasons()},
                    tripwire_triggered=verdict.blocked)

            outputs.append(sdk.OutputGuardrail(
                guardrail_function=_output_fn, name=check.name))
        return inputs, outputs, self.guardrails_mode

    # ── handoff / tools 工具面 ────────────────────────────────
    def _sub_agent(self, sdk, entry: dict, fallback_model: str = ""):
        # 子 agent 未写 model 回落主模型：真 SDK 对 model=None 发
        # 自家默认模型名（0.30 实测 gpt-5.6-luna），漏到 magpie/
        # 本地兼容端点只会错；条目显式 model 仍优先。
        return sdk.Agent(
            name=str(entry["name"]).strip(),
            instructions=str(entry.get("instructions") or ""),
            model=str(entry.get("model") or "").strip()
            or fallback_model or None)

    def _sdk_handoffs(self, sdk, fallback_model: str = "") -> list:
        out = []
        for h in self.handoffs:
            agent = self._sub_agent(sdk, h, fallback_model)
            tool_name = str(h.get("tool_name") or "").strip()
            tool_desc = str(h.get("tool_description") or "").strip()
            filt = h.get("input_filter")
            if not (tool_name or tool_desc or filt):
                out.append(agent)  # 裸 handoff：旧形状不变
                continue
            if not callable(getattr(sdk, "handoff", None)):
                raise _ConfigError(
                    "handoff 配置了 tool_name/tool_description/"
                    "input_filter 但 SDK 无 handoff() 面，拒绝静默丢弃"
                    f"（SDK 版本 {_version_label(self._compat)}）")
            kwargs: dict = {}
            if tool_name:
                kwargs["tool_name_override"] = tool_name
            if tool_desc:
                kwargs["tool_description_override"] = tool_desc
            if filt:
                kwargs["input_filter"] = make_input_filter(str(filt))

            # on_handoff 必须恰一参（真 SDK 0.30 签名检查，带默认
            # 参数也算多参当场 UserError——2026-12-30 真包实测）；
            # 名字/工具名用闭包工厂捕获，不用默认参数。
            kwargs["on_handoff"] = self._make_on_handoff(
                agent.name, tool_name)
            out.append(sdk.handoff(agent, **kwargs))
        return out

    def _make_on_handoff(self, name: str, tool_name: str):
        def _on_handoff(ctx):
            self._handoff_events.append(
                {"to": name, "tool": tool_name or ""})
        return _on_handoff

    def _sdk_tools(self, sdk, fallback_model: str = "") -> list:
        out = []
        for t in self.tools:
            agent = self._sub_agent(sdk, t, fallback_model)
            as_tool = getattr(agent, "as_tool", None)
            if not callable(as_tool):
                raise _ConfigError(
                    "配置了 tools 但 SDK Agent 无 as_tool 面，"
                    "拒绝静默丢弃工具"
                    f"（SDK 版本 {_version_label(self._compat)}）")
            out.append(as_tool(
                tool_name=str(t.get("tool_name") or "").strip()
                or f"ask_{agent.name}",
                tool_description=str(t.get("tool_description") or "")
                .strip() or f"向 {agent.name} 提问并取回结果"))
        return out

    # ── session 适配 ──────────────────────────────────────────
    def _sdk_session(self, sdk, req: RunRequest):
        """按 opts.session 建适配器；未配置返回 None。

        true → id 取 resume 或 topic:key:role 槽位键；字符串 →
        当 session_id；dict → {id, path, max_items}。路径缺省与
        session_history 同一默认库；与包装层双开已在 run 入口
        程序拦截（见模块头），走不到这里。
        """
        raw = self.session_opts
        if not raw:
            return None, None
        if not self._compat["surfaces"].get("session"):
            raise _ConfigError(
                "配置了 session 但 SDK Runner.run_sync 不认 "
                "session= 面，拒绝静默丢历史"
                f"（SDK 版本 {_version_label(self._compat)}）")
        sid = ""
        path = ""
        caps: dict = {}
        if isinstance(raw, dict):
            sid = str(raw.get("id") or "").strip()
            path = str(raw.get("path") or "").strip()
            for key in ("max_items", "max_bytes", "max_sessions"):
                if raw.get(key) is not None:
                    try:
                        caps[key] = int(raw[key])
                    except (TypeError, ValueError):
                        raise _ConfigError(
                            f"session.{key} 须为整数") from None
        elif isinstance(raw, str) and raw.strip().lower() not in (
                "true", "1", "yes", "on"):
            sid = raw.strip()
        if not sid:
            sid = (req.resume or "").strip() or \
                f"{req.topic or '-'}:{req.key or '-'}:{req.role or '-'}"
        if not path:
            from agent_stack.agents.drivers.session_history import \
                _default_path
            path = str(_default_path())
        # 未给上限键走存储层默认（500 条/8 MiB/1000 session）。
        items = SessionItems(sid, Path(path), **caps)
        try:
            items.get_items()  # 预检完整性：坏历史 run 前明确失败
        except SessionIntegrityError:
            items.close()
            raise
        return SdkSessionAdapter(items), items

    # ── 构造 SDK Agent ────────────────────────────────────────
    def _agent(self, sdk, req: RunRequest, guardrail_state: list):
        instructions = (
            f"你是本系统的一个执行角色（role={req.role}）。"
            f"工作目录：{req.cwd}。只完成下面这一轮任务并给出结果；"
            "你的输出会被控制面独立验证，自报完成不算证据。")
        if self.instructions:
            instructions += "\n" + self.instructions
        inputs, outputs, state = self._sdk_guardrails(sdk)
        guardrail_state.append(state)
        effective_model = (req.model or self.model) or ""
        kwargs: dict = {
            "name": self.agent_name or req.role or "agent",
            "instructions": instructions,
            "model": effective_model or None,
            "handoffs": self._sdk_handoffs(sdk, effective_model),
        }
        tools = self._sdk_tools(sdk, effective_model)
        if tools:
            kwargs["tools"] = tools
        if inputs:
            kwargs["input_guardrails"] = inputs
        if outputs:
            kwargs["output_guardrails"] = outputs
        return sdk.Agent(**kwargs)

    # ── base_url / endpoint 配置面（批次3）────────────────────
    def _resolve_base_url(self) -> tuple[str, str]:
        """解析兼容端点：opts base_url/endpoint > OPENAI_BASE_URL。

        返回 (url, 来源)；未配置返回 ("", "")。两名同写且不一致
        明确失败不猜；URL 形状非法/带内嵌凭据/query 明确失败
        （密钥不许藏进 URL，meta 也只记脱敏后的 scheme/host/path）。
        """
        if self.base_url and self.endpoint \
                and self.base_url.rstrip("/") != self.endpoint.rstrip("/"):
            raise _ConfigError(
                "base_url 与 endpoint（别名）不一致："
                f"{self.base_url!r} vs {self.endpoint!r}，只写一个")
        url, source = "", ""
        if self.base_url:
            url, source = self.base_url, "opts.base_url"
        elif self.endpoint:
            url, source = self.endpoint, "opts.endpoint"
        elif os.environ.get("OPENAI_BASE_URL", "").strip():
            url = os.environ["OPENAI_BASE_URL"].strip()
            source = "env:OPENAI_BASE_URL"
        if not url:
            return "", ""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise _ConfigError(
                f"base_url 非法（须 http/https 且带 host）: {url!r}")
        if parsed.username or parsed.password:
            raise _ConfigError(
                "base_url 带内嵌凭据（userinfo）：密钥只从环境读"
                "（api_key_env），不许写进 URL")
        if parsed.query or parsed.fragment:
            raise _ConfigError(
                f"base_url 不接受 query/fragment: {url!r}")
        return url.rstrip("/"), source

    def _run_config(self, sdk, req: RunRequest):
        """按 base_url/api_style 建 SDK RunConfig。

        返回 (run_config, meta, provider)；未配置返回 (None, {}, None)。
        provider 由调用方在 run 后 aclose（真 SDK client 不关会
        ResourceWarning 且连接池悬挂）。

        兼容端点默认 Chat Completions + 关云端 tracing；api_style
        单独配置（无 base_url）只切换官方端点 API 形状，tracing
        保持 SDK 默认。SDK 缺 OpenAIProvider/RunConfig 面、base_url
        模式缺 model/密钥环境变量，一律明确失败不静默降级。
        """
        base_url, source = self._resolve_base_url()
        if self.api_style and self.api_style not in _API_STYLES:
            raise _ConfigError(
                f"api_style 非法: {self.api_style!r}"
                "（可选 chat_completions / responses）")
        if not base_url and not self.api_style:
            return None, {}, None
        if not (callable(getattr(sdk, "OpenAIProvider", None))
                and callable(getattr(sdk, "RunConfig", None))):
            raise _ConfigError(
                "配置了 base_url/api_style 但 SDK 无 OpenAIProvider/"
                "RunConfig 面，拒绝静默忽略端点配置"
                f"（SDK 版本 {_version_label(self._compat)}）")
        key_env = self.api_key_env or "OPENAI_API_KEY"
        api_key = os.environ.get(key_env, "")
        if base_url and not api_key:
            raise _ConfigError(
                f"配置了 base_url（{source}）但环境变量 {key_env} "
                "未设置：密钥只从环境读，本地端点也请在该变量放"
                "占位值，不接受配置里写密钥")
        if base_url and not (req.model or self.model):
            raise _ConfigError(
                "配置了 base_url 但未配置 model：兼容端点认不出 "
                "SDK 默认模型名，请在驱动条目写 model")
        style = self.api_style or "chat_completions"
        provider = sdk.OpenAIProvider(
            base_url=base_url or None,
            api_key=api_key or None,
            use_responses=(style == "responses"))
        run_config = sdk.RunConfig(
            model_provider=provider,
            tracing_disabled=bool(base_url))
        meta = {"api_style": style,
                "tracing_disabled": bool(base_url)}
        if base_url:
            meta["base_url"] = base_url
            meta["base_url_source"] = source
        return run_config, meta, provider

    @staticmethod
    def _close_provider(provider) -> None:
        """run 后关 provider 的 HTTP client（有 aclose 才关）。

        同步 driver 里用 asyncio.run 收尾；已有运行中事件循环
        （run_sync 本身在那种环境也跑不了）或关闭失败都不改变
        本轮结果，只是不再悬挂连接。
        """
        aclose = getattr(provider, "aclose", None)
        if not callable(aclose):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # noqa: swallow（无运行中循环才 asyncio.run 收尾）
            pass
        else:
            return
        try:
            asyncio.run(aclose())
        except Exception:  # noqa: swallow（关闭失败不改变本轮结果）
            pass

    def _preflight(self, t0: float):
        """双开/密钥/SDK 安装与形状预检。

        返回 (failure, sdk, compat_meta)：failure 非 None 时调用方直接返回；
        通过时 sdk 为导入的 agents 模块、compat_meta 为版本面元数据。
        """
        # 双开拦截在最前面：配置错误先于密钥/SDK 检查报出，
        # 且不执行本轮、不往任何一边写历史。
        if self.session_opts and getattr(
                self, SESSION_HISTORY_MARKER, False):
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=("会话历史双开：opts.session（SDK Session 协议）"
                       "与 session_history 包装层"
                       "（opts.session_items/session_replay）同时开启，"
                       "两边都存历史会重复入账/回放两遍。请二选一："
                       "留 SDK session 就关掉 session_items/"
                       "session_replay；留包装层就删掉 opts.session。"
                       "本轮未执行"),
                meta={"driver": "openai_agents",
                      "session_double_open": True}), None, None
        if self.api_key_env and not os.environ.get(self.api_key_env):
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=(f"环境变量 {self.api_key_env} 未设置："
                       "Agents SDK driver 需要它提供 API 密钥"),
                meta={"driver": "openai_agents", "api_key_missing": True}), None, None
        try:
            import agents as sdk
        except ImportError:
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=(f"OpenAI Agents SDK 未安装（可选依赖）：{INSTALL_HINT}；"
                       "未静默换用其他 driver"),
                meta={"driver": "openai_agents", "sdk_missing": True,
                      "sdk_version": None,
                      "sdk_version_source": "unknown",
                      "sdk_surfaces": {}}), None, None
        self._compat = sdk_compatibility(sdk)
        compat_meta = {"sdk_version": self._compat["version"],
                       "sdk_version_source":
                           self._compat["version_source"],
                       "sdk_surfaces": dict(self._compat["surfaces"])}
        if not self._compat["surfaces"]["core"]:
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=("OpenAI Agents SDK 形状不兼容：缺 core 面"
                       "（Agent + Runner.run_sync），本轮未执行"
                       f"（SDK 版本 {_version_label(self._compat)}；"
                       f"缺面 {self._compat['missing']}；"
                       f"升级/重装：{INSTALL_HINT}）"),
                meta={"driver": "openai_agents",
                      "sdk_incompatible": True, **compat_meta}), None, compat_meta
        return None, sdk, compat_meta

    def _config_error_result(self, exc: Exception, t0: float,
                             compat_meta: dict) -> RunResult:
        return RunResult(
            rc=1, elapsed=time.monotonic() - t0,
            error=f"Agents SDK driver 配置非法：{exc}",
            meta={"driver": "openai_agents", "config_error": True,
                  **compat_meta})

    def _integrity_error_result(self, exc: Exception, t0: float,
                                compat_meta: dict) -> RunResult:
        return RunResult(
            rc=1, elapsed=time.monotonic() - t0,
            error=f"会话历史完整性校验失败，拒绝续跑：{exc}",
            meta={"driver": "openai_agents",
                  "session_items": "integrity_error",
                  **compat_meta})

    def _generic_error_result(self, exc: Exception, t0: float,
                              compat_meta: dict,
                              guardrail_state: list,
                              endpoint_meta: dict | None = None) -> RunResult:
        meta = {"driver": "openai_agents", **compat_meta,
                **(endpoint_meta or {}),
                "guardrails": guardrail_state[0]
                if guardrail_state else "",
                "handoff_events": list(self._handoff_events)}
        if "GuardrailTripwire" in type(exc).__name__:
            meta["guardrail_tripwire"] = type(exc).__name__
            return RunResult(
                rc=1, elapsed=time.monotonic() - t0,
                error=f"guardrail tripwire 熔断：{type(exc).__name__}",
                meta=meta)
        return RunResult(
            rc=1, elapsed=time.monotonic() - t0,
            error=f"Agents SDK 运行失败：{type(exc).__name__}: {exc}",
            meta=meta)

    def _execute_run(self, sdk, req: RunRequest, t0: float,
                      compat_meta: dict, guardrail_state: list) -> RunResult:
        session_adapter = None
        session_items = None
        endpoint_meta: dict = {}
        provider = None
        try:
            self._validate_entries()
            run_config, endpoint_meta, provider = \
                self._run_config(sdk, req)
            agent = self._agent(sdk, req, guardrail_state)
            session_adapter, session_items = self._sdk_session(sdk, req)
            run_kwargs: dict = {"max_turns": self.max_turns}
            if session_adapter is not None:
                run_kwargs["session"] = session_adapter
            if run_config is not None:
                run_kwargs["run_config"] = run_config
            result = sdk.Runner.run_sync(agent, req.prompt, **run_kwargs)
        except _ConfigError as exc:
            return self._config_error_result(exc, t0, compat_meta)
        except SessionIntegrityError as exc:
            return self._integrity_error_result(exc, t0, compat_meta)
        except Exception as exc:  # noqa: BLE001  # SDK 异常映射为明确失败，不冒泡砸流程
            return self._generic_error_result(
                exc, t0, compat_meta, guardrail_state, endpoint_meta)
        finally:
            if session_items is not None:
                session_items.close()
            if provider is not None:
                self._close_provider(provider)
        return self._success_result(
            result, req, t0, compat_meta, guardrail_state, session_adapter,
            endpoint_meta)

    @staticmethod
    def _coerce_final_output(result) -> str:
        out = getattr(result, "final_output", "")
        if not isinstance(out, str):
            try:
                out = json.dumps(out, ensure_ascii=False)
            except (TypeError, ValueError):  # noqa: swallow（非 JSON 输出转 str 留痕）
                out = str(out)
        return out

    def _success_result(self, result, req: RunRequest, t0: float,
                        compat_meta: dict, guardrail_state: list,
                        session_adapter,
                        endpoint_meta: dict | None = None) -> RunResult:
        out = self._coerce_final_output(result)
        tin, tout, usage_known = self._usage(result)
        last = getattr(result, "last_agent", None)
        meta = {"driver": "openai_agents", **compat_meta,
                **(endpoint_meta or {}),
                "usage_known": usage_known,
                "timeout_enforced": False,
                "final_agent": str(getattr(last, "name", "") or ""),
                "guardrails": guardrail_state[0] if guardrail_state else "",
                "guardrail_results": self._guardrail_results(result),
                "handoff_events": list(self._handoff_events),
                "handoffs": [str(h.get("name") or "")
                             for h in self.handoffs],
                "tools": [str(t.get("tool_name") or
                              f"ask_{t.get('name') or ''}")
                          for t in self.tools]}
        if session_adapter is not None:
            meta["session_id"] = session_adapter.session_id
        if not out.strip():
            return RunResult(rc=1, out=out, model=req.model or self.model,
                             input_tokens=tin, output_tokens=tout,
                             elapsed=time.monotonic() - t0,
                             error="Agents SDK 返回空输出", meta=meta)
        return RunResult(rc=0, out=out, model=req.model or self.model,
                         input_tokens=tin, output_tokens=tout,
                         elapsed=time.monotonic() - t0, meta=meta,
                         session_id=session_adapter.session_id
                         if session_adapter is not None else "")

    def run(self, req: RunRequest) -> RunResult:
        t0 = time.monotonic()
        failure, sdk, compat_meta = self._preflight(t0)
        if failure is not None:
            return failure
        self._handoff_events = []
        guardrail_state: list = []
        return self._execute_run(
            sdk, req, t0, compat_meta, guardrail_state)

    @staticmethod
    def _guardrail_results(result) -> list[dict]:
        """汇总 SDK guardrail 结果面进 meta（读不到就空，不编数）。"""
        out: list[dict] = []
        for attr, kind in (("input_guardrail_results", "input"),
                           ("output_guardrail_results", "output")):
            for r in getattr(result, attr, None) or []:
                info = getattr(getattr(r, "output", None),
                               "output_info", None)
                out.append({
                    "kind": kind,
                    "guardrail": str(getattr(
                        getattr(r, "guardrail", None), "name", "") or ""),
                    "tripped": bool(info.get("tripped"))
                    if isinstance(info, dict) else None,
                })
        return out

    @staticmethod
    def _usage(result) -> tuple:
        """读 SDK usage。读不到写 0 且 usage_known=False，不编数。"""
        usage = getattr(getattr(result, "context_wrapper", None),
                        "usage", None)
        if usage is None:
            return 0, 0, False
        try:
            tin = int(getattr(usage, "input_tokens", 0) or 0)
            tout = int(getattr(usage, "output_tokens", 0) or 0)
        except (TypeError, ValueError):  # noqa: swallow（坏用量当未知，不编数）
            return 0, 0, False
        return max(0, tin), max(0, tout), True


__all__ = ["OpenAIAgentsDriver", "SdkSessionAdapter", "make_input_filter",
           "INSTALL_HINT", "SDK_COMPATIBILITY", "sdk_version",
           "sdk_compatibility"]
