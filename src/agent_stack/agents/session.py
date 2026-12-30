#!/usr/bin/env python3
"""session —— 起一个 agent 会话扮演某个角色。**这是全系统唯一的会话入口。**

v6.55 起，会话后端是可插拔的（`agents/drivers/`）：
  · `cli`（默认）—— Hermes 或 `config/runtime.json` 的任意 argv 模板；
  · `http` —— 任意 HTTP agent 端点；
  · `mailbox` —— 文件信箱，重 agent 在系统外取任务、写结果。
流程层（flow）与角色层（agents/*.py）完全不知道后端是哪一种。每轮结束
都会把提示词、输出、用量与产物写进 `store/transcripts` 的转录账本，
因此对话与文件不再只存在于 Hermes 的 state.db 里。

来历
----
v2 里这段逻辑在 `scripts/pipeline.py::run_role`（约 140 行），
`life.py` 与 `agent-bridge.py` 各自又写了一份近似的启动代码。
三份的差别不是有意的：
  · `pipeline` 带 `--provider`，`bridge` 早期不带（模型名发错供应商，先失败再回退）；
  · `life` 不记会话 id，于是每轮都开新会话，"接着上次干"从未生效；
  · `bridge` 不注入 `AGENT_STACK_DEPTH`，深度闸门在它这条路上失效。
一份逻辑写三遍，三份就会分叉，而分叉只在故障时才暴露。

这里收成一份，`pipeline.run_role` / `life` / `bridge` 后续都改为调用它。

设计要点
--------
1. **模型从策略取，不让 profile 默认值决定**。不传 `-m` 的话所有角色都用
   profile 默认模型，"并发 agent 用不同模型"就成了一句空话。
2. **租约键每实例一份**。`role#pid#inst`：同一个进程跑两个执行者线程时，
   只按 `role#pid` 记会让两边拿到同一个模型（违反每模型并发 ≤1）。
3. **判活交给会话账本**，不用墙钟猜（见 `runtime/liveness.py`）。
4. **续不上就换新会话重跑一次**，不让任务失败——记忆断了不该等于活干不成。

可测试性
--------
`set_runner()` 注入一个假的执行器，`set_llm()` 注入一个假的模型策略，
测试里就能在不启动 hermes、不连网关的情况下验证：
argv 拼对没有、provider 带没带、会话 id 记没记、token 计量读没读。
"""

from __future__ import annotations

# flow 层注入的用量桥（agents 不 import flow，注入反转依赖）：
# 会话结束拿到真实 tin/tout 后回调一次——预算账本的写入方。
USAGE_SINK = None


import json
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

# 会话 IO 边界（会话 id 持久化 / token 计量 / 模型租约协议）已下沉到 ports。
# agents 层只负责"扮演一个角色起一次会话"的编排，不再自己实现 IO。
from agent_stack.ports.session import (
    SessionStore,
    is_local_handle,
    latest_session_id,
    session_exists,
    topics_root,
    usage,
)
from agent_stack.runtime import shutdown as SHUTDOWN
from agent_stack.store import session_live as SLIVE
# 根路径推导的唯一出处（原三份逐字重复的 _stack_root 之一，2026-11-15 收编）。
from agent_stack.runtime.paths import stack_root as _stack_root
# 外部/壳内驱动分发、失败分类与限流预算、多路供应池、全局会话槽准入，
# 已按职责迁到 session_dispatch.py。这里显式 re-export 全部既有名字，保持
# `agent_stack.agents.session.<name>` 的直接导入与 monkeypatch 面不变；
# 这些函数运行时经 session 模块的延迟代理读取 _log/USAGE_SINK/_run_inner
# 等状态，故对 session 模块属性的补丁与 flow 注入仍然生效。
from agent_stack.agents.session_dispatch import (
    ROLE_KIND,
    _AUDIO_ONLY_RE,
    _CANNED_SPAM_MARKS,
    _RATE_RETRIES_DEFAULT,
    _RATE_WAIT_S_DEFAULT,
    _UPSTREAM_MARKS,
    _acquire_global_slot,
    _bind_session_module,
    _driver_context,
    _driver_guard,
    _driver_guard_conversation,
    _driver_guard_meta,
    _driver_incarnation,
    _driver_note,
    _driver_prepare,
    _driver_record_meter,
    _driver_record_session,
    _driver_result,
    _driver_run,
    _driver_sid,
    _driver_usage_sink,
    _failure_mod,
    _is_external_agent,
    _looks_like_garbage,
    _looks_like_resume_failure,
    _looks_like_upstream,
    _magpie_active,
    _maybe_wrap_history_driver,
    _pool_execute,
    _pool_reserve,
    _pool_should_stop,
    _rate_retries,
    _rate_wait_s,
    _release_global_slot,
    _report_supply_outcome,
    _run_supply_pool,
    _run_via_driver,
    _soft_affinity,
    _supply_pool_ready,
    _supply_remaining,
)


# ── 结果 ────────────────────────────────────────────────────
@dataclass(frozen=True)
class SessionResult:
    """一次会话调用的完整结论。

    比 v2 的 `(rc, out, model)` 三元组多了三样，每一样都有明确用途：
      · `session_id` —— 续跑与交接的锚点
      · `input_tokens` / `output_tokens` —— 上下文预算的判据（不是轮数）
      · `resumed` —— 区分"接着干"和"重开"，排查记忆断裂时唯一线索
    """

    rc: int = 1
    out: str = ""
    model: str = ""
    session_id: str = ""
    resumed: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    elapsed: float = 0.0
    error: str = ""
    #: **这一轮是我们自己叫停的**：要么在停止之后被闸门拦下（没起进程），
    #: 要么子进程被停止信号打死（rc<0 且停止旗已立）。
    #: 它既不是"产物不合格"也不是"上游挂了"：调用方要靠这一格决定
    #: 不记账、不写缺陷、不重试、不换模型。见 `runtime/shutdown.py`。
    stopped: bool = False
    #: API/资源闸暂缓：会话没起，不是停止，也不是产物失败。
    deferred: bool = False
    #: 多路并发供应：最终承接本轮的供应名；`supply_tried` 是按序尝试过的
    #: 供应链（含失败后当轮自动改派），让调用方/转录看见"换了哪几路"。
    supply: str = ""
    supply_tried: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.rc == 0


# ── 可注入的依赖 ─────────────────────────────────────────────
# LLMPort / ProvidersPort 协议见 ports.session（IO 边界统一定义在那里）。
Runner = Callable[..., tuple[int, str]]
"""`(cmd, cwd, env, timeout, since, session_id) -> (rc, out)`"""

_runner: Runner | None = None
_llm: Any = None
_providers: Any = None
_log: Callable[[str], None] = lambda m: None


def set_runner(fn: Runner | None) -> None:
    """注入执行器。`None` 恢复默认（走 `runtime.liveness.wait_session`）。"""
    global _runner
    _runner = fn


def set_llm(llm: Any, providers: Any = None) -> None:
    """注入模型策略。测试里用假实现，生产里传 `agent_stack.gateways.model`。"""
    global _llm, _providers
    _llm = llm
    _providers = providers


def set_logger(fn: Callable[[str], None] | None) -> None:
    global _log
    _log = fn or (lambda m: None)


def _get_runner() -> Runner:
    if _runner is not None:
        return _runner
    from agent_stack.runtime import liveness as LIVE


    def _default(cmd, cwd, env, timeout=0, since=None, session_id=""):
        # Linux 用会话账本判活（pidfd/inotify/lease）；其他平台没有这些
        # 内核接口，退回"跑命令 + 超时收尸"的可移植执行器。两条路都返回
        # `(rc, out)`，上层不需要知道差别。
        if not sys.platform.startswith("linux"):
            from agent_stack.agents.drivers import local as LOCAL
            return LOCAL.run_process(cmd, cwd, env, timeout=timeout)
        return LIVE.wait_session(
            cmd, cwd, env,
            profile=_execution_profile(),
            since=since if since is not None else time.time(),
            session_cwd=str(cwd),
            session_id=session_id,
            operator_timeout=timeout,
            log_fn=_log,
        )

    return _default


def _get_llm():
    if _llm is not None:
        return _llm, _providers
    from agent_stack.gateways import model as LLM
    return LLM, LLM.providers


# ── 转录：每轮都留下"对话 + 产物"，与后端无关 ─────────────────
def _transcribe(*, root: Path, role: str, driver: str, topic: str, key: str,
                prompt: str, out: str, rc: int, model: str = "",
                session_id: str = "", input_tokens: int = 0,
                output_tokens: int = 0, elapsed: float = 0.0,
                error: str = "", note: str = "", files: list | None = None,
                cwd: Path | str = "", conversation: list | None = None,
                meta: dict | None = None,
                log: Callable[[str], None] | None = None) -> None:
    log = log or _log
    base = Path(root).expanduser()
    if not base.is_absolute():
        # 相对根只出现在测试的假存储里（FakeSessionStore 默认 "."）；
        # 在那里落盘会把转录写进当前工作目录，污染仓库。生产根的
        # `topics_root()` 一定是绝对路径。
        return
    try:
        from agent_stack.store import transcripts as TR
        entry = TR.record(
            base, topic or "_adhoc", key or role, role=role, driver=driver,
            prompt=prompt, output=out, rc=rc, model=model,
            session_id=session_id, input_tokens=input_tokens,
            output_tokens=output_tokens, elapsed=elapsed, error=error,
            note=note, files=list(files or []), cwd=cwd,
            conversation=list(conversation or []),
            meta={**(meta or {}), "sandbox": (meta or {}).get("sandbox", "")})
        for skip in entry.get("skipped_files") or []:
            log(f"  ! 产物未纳入转录：{skip.get('source')}（{skip.get('why')}）")
        if entry.get("_write_error"):
            log(f"  ! 转录写入失败：{entry['_write_error']}")
    except Exception as exc:  # noqa: BLE001
        # 转录是旁路：写不进去只丢一段记录，不能把跑完的会话判成失败。
        log(f"  ! 转录写入失败（{type(exc).__name__}: {exc}）")


# ── guardrails 接线（swarm 复用第二批）────────────────────────────
# 默认政策：output 密钥泄漏护栏**开**（确定性、低误报，tripwire 即
# 本轮判失败且输出脱敏后才落转录/回调用方）；input 注入预筛**只记录
# 不阻断**（启发式预筛，误杀正常任务的代价高于漏报，见
# agents/guardrails.py 定位）。环境变量 AGENT_STACK_GUARDRAILS 可调：
#   off            全部关（行为与接线前一致）
#   output         只开 output 护栏
#   input          只开 input 预筛记录
#   output,input   两者都开（默认）
# 写了不认识的词：日志警告并按默认处理——配置笔误不能悄悄关掉护栏。
# 覆盖两条路径：外部驱动（_run_via_driver）与 CLI/Hermes（_run_inner
# 在完整输出组装后、落转录/回调用方之前的收口点判定；CLI 无流式
# 分段，_execute 返回的即完整输出）。input 预筛两条路径同口径：
# prompt 定稿后、执行前只记录命中（日志 + 转录 meta），永不阻断。
def _guardrail_modes(log: Callable[[str], None]) -> set[str]:
    raw = os.environ.get("AGENT_STACK_GUARDRAILS", "").strip().lower()
    if not raw:
        return {"output", "input"}
    if raw == "off":
        return set()
    modes = {s.strip() for s in raw.split(",") if s.strip()}
    unknown = modes - {"output", "input"}
    if unknown:
        log(f"  ! AGENT_STACK_GUARDRAILS 不认识 {sorted(unknown)}，"
            "按默认（output+input）处理")
        return {"output", "input"}
    return modes


def _input_prescreen(prompt: str, log: Callable[[str], None]) -> list[str]:
    """input 注入预筛：只记录命中理由，永不阻断。返回理由列表。"""
    from agent_stack.agents import guardrails as G
    verdict = G.run_guardrails(
        [G.prompt_injection_guardrail()],
        G.GuardrailContext(kind=G.INPUT, text=prompt))
    reasons = verdict.reasons()
    for r in reasons:
        log(f"  ! input 预筛命中（只记录不阻断）: {r}")
    return reasons


def _output_guardrail(out: str) -> list[str]:
    """output 密钥泄漏护栏：返回 tripwire 理由列表，空 = 放行。"""
    from agent_stack.agents import guardrails as G
    verdict = G.run_guardrails(
        [G.secret_leak_guardrail()],
        G.GuardrailContext(kind=G.OUTPUT, text=out))
    return verdict.reasons()


def _apply_output_guardrail(rc: int, out: str, error: str, *, role: str,
                            modes: set[str],
                            log: Callable[[str], None],
                            ) -> tuple[int, str, str, list[str]]:
    """两条路径共用的 output 护栏判定（口径单一事实源）。

    tripwire 时本轮判失败（原 rc=0 改 1，非零/负值保留）、输出脱敏、
    error 追加理由（不回显密钥）；干净输出或护栏关时逐字节不变。
    返回 `(rc, out, error, hits)`，hits 供调用方写 note/meta 留痕。
    """
    hits = _output_guardrail(out) if "output" in modes else []
    if not hits:
        return rc, out, error, hits
    from agent_stack.ports.obslog import redact
    out = redact(out or "")
    rc = rc or 1
    error = (f"{error}；" if error else "") + \
        "output 护栏 tripwire: " + "；".join(hits)
    log(f"  ! {role} output 护栏 tripwire，本轮判失败: {hits}")
    return rc, out, error, hits


def run(role: str, prompt: str, cwd: Path | str, *,
        timeout: int = 0,
        difficulty: str = "normal",
        session: tuple[str, str] | None = None,
        store: SessionStore | None = None,
        inst: str = "",
        model: str = "",
        toolsets: str | None = None,
        fresh: bool = False,
        fresh_note: str = "",
        log_fn: Callable[[str], None] | None = None,
        sandbox: bool = False,
        agent: str = "",
        role_prompt: bool = True,
        extra_read_only: tuple[Path, ...] = (),
        ) -> SessionResult:
    """起一个会话，并先拿**全局会话槽**（跨项目共享的内存/CPU 边界）。

    多项目并行时，topic/wave 可以放得很开；真正限制同时活着几个 hermes
    会话的是这个槽位管理器，而不是每个调用点的估算。槽位随会话结束释放；
    内存低于 300MB 或 CPU≥90% 且有会话在跑时，新会话等待而不是失败；
    API 已观测饱和时立即暂缓，不占模型租约、不起进程。
    """
    external = _is_external_agent(role, agent)
    if _llm is None and not external:
        try:
            _get_llm()
        except Exception as exc:  # noqa: BLE001（模型层没装好=会话失败）
            return SessionResult(rc=1, error=f"模型层不可用：{exc}")
    supply_key = f"{session[0]}:{session[1]}" if session else ""
    pool_on = False
    if not agent:
        ready = _supply_pool_ready(role, supply_key)
        if isinstance(ready, SessionResult):
            return ready
        pool_on = ready
    blocked, slot = _acquire_global_slot(log_fn)
    if blocked is not None:
        return blocked
    held, managed = slot
    log = log_fn or _log
    try:
        if not pool_on:
            return _run_inner(
                role, prompt, cwd, timeout=timeout, difficulty=difficulty,
                session=session, store=store, inst=inst, model=model,
                toolsets=toolsets, fresh=fresh, fresh_note=fresh_note,
                log_fn=log_fn, sandbox=sandbox, agent=agent,
                role_prompt=role_prompt, extra_read_only=extra_read_only)
        return _run_supply_pool(
            role, prompt, cwd, timeout=timeout, difficulty=difficulty,
            session=session, store=store, inst=inst, model=model,
            toolsets=toolsets, fresh=fresh, fresh_note=fresh_note,
            log_fn=log_fn, sandbox=sandbox, agent=agent,
            role_prompt=role_prompt, extra_read_only=extra_read_only,
            supply_key=supply_key, log=log)
    finally:
        _release_global_slot(held, managed)


@dataclass
class _InnerPrep:
    role: str
    prompt: str
    cwd: Path
    t_start: float
    session: tuple[str, str] | None
    store: SessionStore | None
    fresh: bool
    fresh_note: str
    topic_k: str
    skey: str
    resume_id: str
    full: str
    kind: str
    shell_meta: dict
    manifest_local: bool
    manifest: dict
    envelope: "_CliEnvelope"
    guard_modes: set[str]
    input_hits: list[str]
    sandbox: bool
    sandbox_note: str


class _CliEnvelope:
    """CLI 结果信封拆包器；持有本轮解析出的会话/模型/用量元数据。"""

    def __init__(self, manifest_local: bool, manifest: dict):
        self.manifest_local = manifest_local
        self.manifest = manifest
        self.meta: dict = {}

    def unwrap(self, out_text: str, code: int) -> str:
        if not (self.manifest_local and int(code) == 0):
            return out_text
        from agent_stack.core import execution as _execu
        text, meta = _execu.unwrap_cli_output(
            out_text, self.manifest.get("json_output"))
        if meta:
            self.meta = meta
        return text


@dataclass
class _ModelLease:
    model: str
    hp: str
    hold_key: str
    soft_affinity: bool
    magpie_on: bool
    magpie_sid: str
    llm: Any


def _inject_mcp_tools(full: str, log: Callable[[str], None]) -> str:
    try:
        from agent_stack.gateways.mcp_tools import cached_surface
        from agent_stack.gateways.mcp_tools import tool_prompt_block
        _surface = cached_surface()
        if _surface.servers or _surface.errors:
            _block = tool_prompt_block(_surface.tools(),
                                       errors=_surface.errors,
                                       cli_hint=True)
            if _block:
                full = f"{full}\n\n{_block}"
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（MCP 清单注入失败不阻断会话，日志留痕）
        log(f"  ! MCP 工具清单注入失败（会话照常）：{exc}")
    return full


def _resolve_sandbox_note(role: str, sandbox: bool,
                          log: Callable[[str], None]
                          ) -> tuple[bool, str, SessionResult | None]:
    """返回 (sandbox, sandbox_note, 提前失败结果)；required 沙箱不可用时给失败。"""
    if not sandbox:
        return sandbox, "", None
    from agent_stack.core import sandbox_policy as SPOLICY
    enabled, required, sandbox_why = SPOLICY.decision()
    if required:
        from agent_stack.runtime import sandbox as SANDBOX
        try:
            SANDBOX.require_quad_sandbox()
        except SANDBOX.SandboxUnavailable as exc:
            return sandbox, "", SessionResult(rc=1, out=str(exc), error=str(exc))
    if not enabled:
        log(f"  ! {role} 沙箱按平台策略关闭：{sandbox_why}")
        return False, "off", None
    return True, "on", None


def _resolve_session_resume(role: str, session: tuple[str, str] | None,
                            store: SessionStore | None, fresh: bool,
                            log: Callable[[str], None]):
    """解析会话槽 key 与续跑 id；fresh 或无 session 时不续跑。"""
    topic_k, skey = session if session else ("", "")
    resume_id = "" if fresh else (
        (store or SessionStore(topics_root())).get(topic_k, skey)
        if session else "")
    if resume_id:
        log(f"  · {role} 续会话 {resume_id}")
    return topic_k, skey, resume_id


def _build_full_prompt(role: str, prompt: str, resume_id: str,
                       role_prompt: bool) -> str:
    """需要角色系统提示时拼接分隔符；续跑或关闭角色提示时只用原 prompt。"""
    from agent_stack.core import capabilities as CAP
    sysmsg = ("" if (resume_id or not role_prompt)
              else CAP.role_prompt(role, _stack_root()))
    return f"{sysmsg}\n\n---\n\n{prompt}" if sysmsg else prompt


def _resolve_shell_decision(role: str, agent: str,
                            log: Callable[[str], None]):
    """选择壳；壳配置异常转成 rc=1 的 SessionResult（失败即返回）。"""
    try:
        from agent_stack.agents import shell as SHELL
        return SHELL.resolve(role, agent=agent), None
    except Exception as exc:  # noqa: BLE001
        return None, SessionResult(rc=1, error=f"agent 壳配置错误：{exc}")


def _prepare_inner(role: str, prompt: str, cwd: Path | str, *,
                   timeout: int, difficulty: str,
                   session: tuple[str, str] | None,
                   store: SessionStore | None, inst: str, model: str,
                   toolsets: str | None, fresh: bool, agent: str,
                   fresh_note: str, log: Callable[[str], None],
                   sandbox: bool, role_prompt: bool,
                   extra_read_only: tuple[Path, ...],
                   kind: str) -> _InnerPrep | SessionResult:
    """参数校验、会话槽/提示词准备、壳选择与沙箱策略。"""
    if toolsets is not None and not str(toolsets).strip():
        raise ValueError(
            "toolsets 不能传空串：hermes 的 -t 不接受空值，空串会被当成\"没给\" "
            "从而带上全量工具。要角色默认传 None；要无工具的模型调用请走 "
            "gateways.model.complete_json。（实测 2026-11-04：`-t \"\"` 带着 "
            "terminal 跑掉了规划的 195k token 会话，`-t none` 则 rc=2 被拒）")

    if SHUTDOWN.requested():
        log(f"  ⇢ 停止中，不起 {role} 会话（{SHUTDOWN.reason()}）")
        return SessionResult(rc=SHUTDOWN.STOPPED_RC, stopped=True,
                             error=f"停止中：{SHUTDOWN.reason()}")

    cwd = Path(cwd).expanduser().resolve()
    t_start = time.time()

    topic_k, skey, resume_id = _resolve_session_resume(
        role, session, store, fresh, log)
    full = _build_full_prompt(role, prompt, resume_id, role_prompt)

    decision, shell_error = _resolve_shell_decision(role, agent, log)
    if shell_error is not None:
        return shell_error
    if decision.external:
        return _run_via_driver(
            decision.driver, role=role, prompt=full, cwd=cwd, timeout=timeout,
            difficulty=difficulty, session=session, store=store, model=model,
            log=log, fresh=fresh, fresh_note=fresh_note,
            resume_id=resume_id, topic_k=topic_k, skey=skey,
            sandbox=sandbox, toolsets=toolsets or "",
            shell_meta=decision.meta)
    shell_meta = decision.meta
    _manifest = shell_meta.get("manifest") or {}
    _manifest_local = bool(_manifest.get("argv_template")
                           and not _manifest.get("native"))
    if _manifest_local:
        log(f"  · {role} 本机 CLI agent：{_manifest.get('name', '')}"
            f"（模板来源 {_manifest.get('template_source', '')}，"
            "模型供给归该 agent 自身，不占本机模型租约）")

    envelope = _CliEnvelope(_manifest_local, _manifest)

    full = _inject_mcp_tools(full, log)

    guard_modes = _guardrail_modes(log)
    input_hits = _input_prescreen(full, log) \
        if "input" in guard_modes else []

    sandbox, sandbox_note, sandbox_error = _resolve_sandbox_note(
        role, sandbox, log)
    if sandbox_error is not None:
        return sandbox_error

    return _InnerPrep(
        role=role, prompt=prompt, cwd=cwd, t_start=t_start,
        session=session, store=store, fresh=fresh, fresh_note=fresh_note,
        topic_k=topic_k, skey=skey, resume_id=resume_id, full=full,
        kind=kind, shell_meta=shell_meta, manifest_local=_manifest_local,
        manifest=_manifest, envelope=envelope, guard_modes=guard_modes,
        input_hits=input_hits, sandbox=sandbox, sandbox_note=sandbox_note)


def _magpie_session_id(topic_k: str, skey: str, role: str,
                      resume_id: str, inst: str) -> str:
    """算 Magpie 会话标识；任何失败都退化为空串（不传会话头）。"""
    try:
        from agent_stack.gateways.model import magpie as _MAGPIE
        return _MAGPIE.session_id(topic_k, skey, role, resume_id or inst or "")
    except Exception:  # noqa: BLE001  # noqa: swallow（标识算不出 = 不传会话头）
        return ""


def _hermes_provider_hp(model: str, provs) -> str:
    """查模型对应的 Hermes provider；查不到/异常都返回空串。"""
    if not (model and provs):
        return ""
    try:
        return provs.hermes_provider_of(model)
    except Exception:  # noqa: BLE001
        return ""


def _acquire_exclusive_model(*, role: str, difficulty: str, kind: str,
                            hold_key: str, affinity: str,
                            soft_affinity: bool, llm, provs,
                            log: Callable[[str], None]):
    """无显式模型时向容量策略独占申请一个模型。

    返回 `(model, hp, deferred)`；`deferred` 非 None 表示应直接返回的暂缓
    SessionResult（取模异常或无可用模型）。
    """
    from agent_stack.runtime import capacity as _CAP
    try:
        e = llm.acquire(hold_key, difficulty=difficulty,
                        affinity=affinity, hermes_only=True,
                        kind=kind, hold=not soft_affinity)
    except Exception as exc:
        log(f"  ! 取模型失败，暂缓本轮（不退回 profile 默认）："
            f"{type(exc).__name__}: {exc}")
        return "", "", SessionResult(
            rc=_CAP.CAPACITY_DEFERRED_RC, deferred=True,
            error=f"取模型失败：{type(exc).__name__}: {exc}")
    model = str((e or {}).get("model") or "")
    if not model:
        log("  ! 策略没有可独占的模型（全部被占/冷却/被闸门挡住），"
            "暂缓本轮（不退回 profile 默认：那会绕过并发=1 与免费硬闸）")
        return "", "", SessionResult(
            rc=_CAP.CAPACITY_DEFERRED_RC, deferred=True,
            error="没有可独占的模型：暂缓本轮")
    hp = _hermes_provider_hp(model, provs)
    return model, hp, None


def _acquire_model(role: str, difficulty: str, *,
                   session: tuple[str, str] | None,
                   topic_k: str, skey: str, inst: str, model: str,
                   kind: str, fresh: bool, manifest_local: bool,
                   manifest: dict, resume_id: str,
                   log: Callable[[str], None]) -> _ModelLease | SessionResult:
    """为本轮选择模型并持有模型租约（或返回暂缓结论）。"""
    hp = ""
    _slot = inst or (f"{topic_k}:{skey}" if session else uuid.uuid4().hex[:8])
    hold_key = f"{role}#{os.getpid()}#{_slot}"
    soft_affinity = _soft_affinity()
    magpie_on = _magpie_active()
    magpie_sid = _magpie_session_id(
        topic_k, skey, role, resume_id, inst) if magpie_on else ""
    llm = None
    if manifest_local:
        model = model or str(manifest.get("model") or "")
    elif model:
        llm, provs = _get_llm()
        hp = _hermes_provider_hp(model, provs)
    else:
        llm, provs = _get_llm()
        affinity = (f"ws:{topic_k}:{skey}:{role}"
                    if session and not fresh else "")
        model, hp, deferred = _acquire_exclusive_model(
            role=role, difficulty=difficulty, kind=kind, hold_key=hold_key,
            affinity=affinity, soft_affinity=soft_affinity, llm=llm,
            provs=provs, log=log)
        if deferred is not None:
            return deferred
    if model:
        log(f"  · {role} 用 {model}（难度 {difficulty}）")
    return _ModelLease(model=model, hp=hp, hold_key=hold_key,
                       soft_affinity=soft_affinity, magpie_on=magpie_on,
                       magpie_sid=magpie_sid, llm=llm)


def _build_session_env(*, role: str, topic_k: str, skey: str,
                       session: tuple[str, str] | None,
                       manifest_local: bool, manifest: dict,
                       sandbox: bool, log: Callable[[str], None],
                       live_ledger: str = "", live_token: str = "",
                       ) -> tuple[dict, dict]:
    """构造会话环境与沙箱白名单环境；集中处理 provider/审批/看门狗变量。"""
    env = {**os.environ, "PYTHONUNBUFFERED": "1",
           "AGENT_STACK_DEPTH": "1", "AGENT_STACK_SELF": role}
    if session:
        env["AGENT_STACK_TOPIC"] = str(session[0] or "")
        env["AGENT_STACK_SESSION_KEY"] = str(session[1] or "")
    if live_ledger:
        # 实时状态账本契约：本地执行器写活动快照，CLI 标准 hook 写语义事件；
        # token 每轮随机，用来区分同槽旧轮次的迟到事件。
        env[SLIVE.ENV_LEDGER] = str(live_ledger)
        env[SLIVE.ENV_TOKEN] = str(live_token)
        env[SLIVE.ENV_KEY] = str(skey or "")
        env["AGENT_STACK_TOPIC"] = str(topic_k or env.get("AGENT_STACK_TOPIC") or "")
    provider_env: dict[str, str] = {}
    if manifest_local:
        for k, v in (manifest.get("env") or {}).items():
            env[str(k)] = str(v)
            provider_env[str(k)] = str(v)
    else:
        try:
            _, provs = _get_llm()
            if provs:
                provider_env = {str(k): str(v) for k, v in (provs.hermes_env() or {}).items()}
                env.update(provider_env)
        except Exception:  # noqa: swallow（供应商环境变量拿不到就用当前环境起会话）
            pass

    runner_env = env
    if sandbox:
        from agent_stack.runtime import sandbox as SANDBOX
        allowed = {
            "PATH", "HOME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM",
            "PYTHONUNBUFFERED", "PYTHONPATH", "VIRTUAL_ENV", "TMPDIR",
            "AGENT_STACK_HOME", "AGENT_STACK_DEPTH", "AGENT_STACK_SELF",
            "AGENT_STACK_TOOL_APPROVAL",
            "AGENT_STACK_TOOL_APPROVAL_CONFIG", "AGENT_STACK_TOPIC",
            "AGENT_STACK_SESSION_KEY", "AGENT_STACK_SESSION_STALL_S",
            SLIVE.ENV_LEDGER, SLIVE.ENV_TOKEN, SLIVE.ENV_KEY,
            SLIVE.ENV_HEARTBEAT_S,
            *provider_env,
        }
        runner_env = {k: v for k, v in env.items() if k in allowed}
        runner_env[SANDBOX.SANDBOXED_ENV] = "1"
        runner_env["AGENT_STACK_SANDBOX_POLICY"] = "quad-v1"
        runner_env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        from agent_stack.agents import supply_pool as _SP
        _stall = _SP.stall_s()
        if _stall > 0 and "AGENT_STACK_SESSION_STALL_S" not in env:
            env["AGENT_STACK_SESSION_STALL_S"] = str(_stall)
            # 沙箱内同样要拿到看门狗阈值：runner_env 已经是允许键过滤后的
            # 副本，白名单里有这个键，但只在拷贝时已存在才会带进去。
            runner_env["AGENT_STACK_SESSION_STALL_S"] = str(_stall)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到旋钮 = 看门狗关，退回总超时）
        pass
    return env, runner_env


class _SessionExecutor:
    """负责 argv 构造与一次实际子进程执行；不承担重试/选模决策。"""

    def __init__(self, *, role: str, prompt: str, full: str, cwd: Path,
                 sandbox: bool, manifest_local: bool, manifest: dict,
                 env: dict, runner_env: dict, runner: Callable, log: Callable[[str], None],
                 topic_k: str, extra_read_only: tuple[Path, ...],
                 tools: str, envelope: _CliEnvelope):
        self.role = role
        self.prompt = prompt
        self.full = full
        self.cwd = cwd
        self.sandbox = sandbox
        self.manifest_local = manifest_local
        self.manifest = manifest
        self.env = env
        self.runner_env = runner_env
        self.runner = runner
        self.log = log
        self.topic_k = topic_k
        self.extra_read_only = extra_read_only
        self.tools = tools
        self.envelope = envelope

    def build(self, use_resume: str, use_model: str = "",
              use_provider: str = "") -> list[str]:
        from agent_stack.core import execution as _exec
        if self.manifest_local:
            argv = _exec.render_template(
                list(self.manifest.get("argv_template") or []),
                profile=_execution_profile(), tools=self.tools,
                prompt=(self.prompt if use_resume else self.full),
                model=use_model, provider=use_provider,
                resume=use_resume)
        else:
            custom = _exec.custom_argv(
                profile=_execution_profile(), tools=self.tools,
                prompt=(self.prompt if use_resume else self.full),
                model=use_model, provider=use_provider, resume=use_resume)
            if custom is not None:
                argv = custom
            else:
                argv = [_hermes_bin(), "--profile", _execution_profile(),
                        "-t", self.tools]
                if use_resume:
                    argv += ["--resume", use_resume, "--no-restore-cwd"]
                argv += ["-z", (self.prompt if use_resume else self.full)]
                if use_model:
                    argv += ["-m", use_model]
                    if use_provider:
                        argv += ["--provider", use_provider]
        # 标准 hook 注入（仅本轮，不写用户全局配置）：manifest 声明了
        # hook_settings_flag（CodeBuddy 的 --settings）且会话有实时账本时，
        # 追加一份 inline 设置 JSON。hook 脚本自己按环境变量门控，不是
        # agent-stack 起的会话不受影响。
        flag = str(self.manifest.get("hook_settings_flag") or "").strip()
        if flag and self.env.get(SLIVE.ENV_LEDGER):
            try:
                from agent_stack.ops import agent_hooks as AH
                payload = AH.codebuddy_settings_payload(python_exe=sys.executable)
                argv += [flag, json.dumps(payload, ensure_ascii=False,
                                          separators=(",", ":"))]
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（注入失败退回无 hook 会话，不能挡执行）
                self.log(f"  ! hook 设置注入失败：{type(exc).__name__}: {exc}")
        return argv

    def execute(self, argv: list[str], limit: int, since: float,
                sid: str) -> tuple[int, str]:
        if self.sandbox:
            from agent_stack.runtime import sandbox as SANDBOX
            wrap_kw = {"pydeps_key": self.topic_k}
            if self.extra_read_only:
                wrap_kw["extra_read_only"] = tuple(self.extra_read_only)
            argv, note = SANDBOX.wrap_quad(
                argv, self.cwd, profile=_execution_profile(),
                env=self.runner_env, **wrap_kw)
            self.log(f"  · {self.role} 会话隔离：{note}")
        return self.runner(argv, self.cwd, self.runner_env, limit, since, sid)


class _AttemptLoop:
    """一次会话尝试及其失败恢复：续会话回退、限流重试、换模型一次。"""

    def __init__(self, *, prep: _InnerPrep, lease: _ModelLease,
                 executor: _SessionExecutor, log: Callable[[str], None],
                 live_writer: Any = None):
        self.prep = prep
        self.lease = lease
        self.executor = executor
        self.log = log
        self.live_writer = live_writer
        self.role = prep.role
        self.kind = prep.kind
        self.difficulty = ""
        self.session = prep.session
        self.topic_k = prep.topic_k
        self.skey = prep.skey
        self.timeout = 0
        self.t_start = prep.t_start
        self.model = lease.model
        self.hp = lease.hp
        self.llm = lease.llm
        self.manifest_local = prep.manifest_local
        self.manifest = prep.manifest
        self.resume_id = prep.resume_id
        self.rc = 0
        self.out = ""
        self.garbage = False
        self.killed_by_us = False
        self.deadline = 0.0
        self.reported: set[str] = set()
        self.upstreamish = False
        self.external_busy = False
        self.resumed = False
        self._FAIL = None
        self.can_failover = False

    def _remaining(self) -> int:
        return int(self.deadline - time.time()) if self.deadline else 0

    def _begin_live_attempt(self, resume_id: str = "") -> None:
        """重试/换模型前换新 token 并写新的 session.start。

        否则上一轮 hook 的 SessionEnd（ended 终态）或迟到事件会按同 token
        终态守卫挡住本轮重试的 hook / 心跳，控制台只能停在「已结束」。
        换 token 同时让旧尝试的迟到事件自然失效；token 同步写回执行环境
        （含沙箱过滤后的 runner_env），子进程与 hook 才能对上账。
        """
        w = self.live_writer
        if w is None:
            return
        token = uuid.uuid4().hex
        w.token = token
        for env in (self.executor.env, self.executor.runner_env):
            if isinstance(env, dict) and env.get(SLIVE.ENV_LEDGER):
                env[SLIVE.ENV_TOKEN] = token
        w.emit(
            "session.start",
            session_id=str(resume_id or ""),
            model=str(self.model or ""),
            agent=str(self.manifest.get("name")
                      or ("hermes" if not self.manifest_local else "cli")),
            driver=("cli" if self.manifest_local else "hermes"),
            resumed=bool(resume_id),
        )

    def _report(self, model_name: str, kind: str, text: str) -> None:
        if not model_name or self.llm is None or model_name in self.reported:
            return
        self.reported.add(model_name)
        try:
            self.llm.report_failure(model_name, kind, text)
        except Exception:  # noqa: BLE001  # noqa: swallow（上报失败不该挡住主流程）
            pass

    def _resume_fallback(self) -> None:
        log = self.log
        log(f"  ! 会话 {self.resume_id} 续不上（{self.out.strip()[:80]}），改用新会话重跑")
        self._begin_live_attempt("")
        self.t_start = time.time()
        self.rc, self.out = self.executor.execute(
            self.executor.build("", self.model, self.hp), self.timeout,
            self.t_start, "")
        self.out = self.prep.envelope.unwrap(self.out, self.rc)
        self.resume_id = ""
        self.garbage = bool(self.rc == 0 and _looks_like_garbage(self.out))
        if self.garbage:
            log("  ! 模型输出不可用（整段音频标签或上游 canned 垃圾，没有任何产物），按坏回答处理")

    def _rate_retry_allowed(self) -> bool:
        """是否允许同模型限流重试：可故障转移、非 Magpie 外部供给、未启用供给池。"""
        if not self.can_failover or self.lease.magpie_on:
            return False
        try:
            from agent_stack.agents import supply_pool as _SP
            if _SP.enabled():
                return False
        except Exception:  # noqa: BLE001  # noqa: swallow（读不到开关 = 沿用旧重试）
            pass
        return True

    def _current_upstream_failure(self):
        """当前输出若像上游失败则返回分类结果，否则 None。"""
        if self.rc != 0 and _looks_like_upstream(self.out):
            return self._FAIL.classify(self.out)
        return None

    def _rate_retry_attempt(self, ev0, waits: int):
        """执行一次限流退避+同模型重试。

        返回 `(waits, ev0, stop)`：`stop=True` 表示决策不允许再试、重试成功
        或输出是垃圾，循环应结束；否则用新的分类结果继续。
        """
        from agent_stack.gateways.model import resilience as _RES
        budget = (float(self._remaining()) - 60.0) if self.deadline else 0.0
        dec = _RES.decide(
            ev0, mode=_RES.MODE_DIRECT, attempt=waits,
            budget_s=budget, retry_wait_s=_rate_wait_s(ev0))
        if not dec.should_retry:
            return waits, ev0, True
        wait_s = dec.wait_s
        waits += 1
        self.log(f"  ⏳ 上游限流（{self.model}）：等 {wait_s:g}s 后用同一模型重试"
                 f"（{waits}/{_rate_retries()}，{dec.reason}），不切换供应商")
        # 退避等待期间没有子进程写心跳：先开启本轮新 token 的 session.start，
        # 会话级看门狗会在等待窗口里补 waiting_output 心跳，控制台不会误报
        # 心跳超时，也不会被上一轮 hook 的终态挡住。
        self._begin_live_attempt(str(self.resume_id or ""))
        if wait_s > 0:
            time.sleep(wait_s)
        self.t_start = time.time()
        self.rc, self.out = self.executor.execute(
            self.executor.build(self.resume_id, self.model, self.hp),
            self._remaining() if self.deadline else self.timeout,
            self.t_start, self.resume_id)
        self.out = self.prep.envelope.unwrap(self.out, self.rc)
        self.garbage = bool(self.rc == 0 and _looks_like_garbage(self.out))
        self.log(f"  ← {self.role} 限流重试后结束 rc={self.rc} "
                 f"（{round(time.time() - self.t_start, 1)}s，"
                 f"输出 {len(self.out or '')} 字）")
        ev0 = self._current_upstream_failure()
        if self.rc == 0 and not self.garbage:
            return waits, ev0, True
        if self.garbage:
            self.log("  ! 模型输出不可用（整段音频标签或上游 canned 垃圾，没有任何产物），按坏回答处理")
            return waits, ev0, True
        return waits, ev0, False

    def _rate_retry(self) -> None:
        if not self._rate_retry_allowed():
            return
        _FAIL = self._FAIL
        ev0 = self._current_upstream_failure()
        waits = 0
        while (ev0 is not None and ev0.kind == _FAIL.RATE_LIMITED
               and waits < _rate_retries()):
            waits, ev0, stop = self._rate_retry_attempt(ev0, waits)
            if stop:
                break

    def _external_busy(self) -> bool:
        if not (self.lease.magpie_on and self.upstreamish and not self.garbage):
            return False
        try:
            from agent_stack.gateways.model import magpie as _MAGPIE
            verdict = _MAGPIE.failure_verdict(self.out, self.lease.magpie_sid)
            busy = verdict.get("verdict") == "busy"
            if busy:
                self.log("  · 外部供给（Magpie）报告全员忙/等超时：不换模型、"
                         "不记本地失败，保留上下文")
            return busy
        except Exception:  # noqa: BLE001  # noqa: swallow（判定失败 = 按本地保底）
            return False

    def _current_family(self) -> str:
        fam = ""
        try:
            _, provs2 = _get_llm()
            fam = provs2.family(self.model) if provs2 else ""
        except Exception:  # noqa: BLE001
            fam = ""
        return fam

    def _release_lease(self) -> None:
        try:
            self.llm.release(self.lease.hold_key)
        except Exception:  # noqa: swallow（释放失败也会到期回收）
            pass

    def _acquire_alternative(self, fam: str) -> str:
        alt = ""
        try:
            e2 = self.llm.acquire(
                self.lease.hold_key, difficulty=self.difficulty, kind=self.kind,
                affinity=(f"ws:{self.topic_k}:{self.skey}:{self.role}"
                          if self.session else ""),
                hermes_only=True, exclude_family=fam,
                hold=not _soft_affinity())
            alt = str((e2 or {}).get("model") or "")
        except Exception as exc:  # noqa: BLE001
            self.log(f"  ! 换模型失败：{type(exc).__name__}: {exc}")
        return alt

    def _retry_with_alternative(self, alt: str, fam: str) -> None:
        left = self._remaining()
        if not (alt and alt != self.model
                and (not self.deadline or left >= 60)):
            return
        hp2 = ""
        try:
            _, provs2 = _get_llm()
            hp2 = provs2.hermes_provider_of(alt) if provs2 else ""
        except Exception:  # noqa: BLE001
            hp2 = ""
        reason = "模型输出不可用" if self.garbage else "上游不可用"
        kind_s = self._FAIL.classify(self.out, garbage=self.garbage).kind
        self.log(f"  ↻ {reason}（{self.model}，{kind_s}），换 {alt} 重试一次"
                 f"（家族 {fam or '?'} 已排除）")
        self.model, self.hp = alt, hp2
        self.t_start = time.time()
        self.resume_id = ""
        self._begin_live_attempt("")
        self.rc, self.out = self.executor.execute(
            self.executor.build("", self.model, self.hp),
            (left if self.deadline else self.timeout), self.t_start, "")
        self.out = self.prep.envelope.unwrap(self.out, self.rc)
        self.log(f"  ← {self.role} 换模型后结束 rc={self.rc} "
                 f"（{round(time.time() - self.t_start, 1)}s，"
                 f"输出 {len(self.out or '')} 字）")
        if self.rc == 0 and _looks_like_garbage(self.out):
            self.rc = 1
            self.log("  ! 换模型后仍是垃圾回答（音频标签/canned 垃圾）：如实记这一轮失败")

    def _maybe_failover(self) -> None:
        if not (self.can_failover and (self.upstreamish or self.garbage)
                and not self.external_busy):
            return
        fam = self._current_family()
        self._report(self.model, "model" if self.garbage else "gateway",
                     (self.out or "")[:200])
        self._release_lease()
        alt = self._acquire_alternative(fam)
        self._retry_with_alternative(alt, fam)

    def _mark_first_run_outcome(self, log: Callable[[str], None]) -> None:
        """记录首跑的被杀/截止/垃圾判定、失败分类器与可故障转移标志。"""
        self.killed_by_us = self.rc < 0 and SHUTDOWN.requested()
        self.deadline = (self.t_start + self.timeout) \
            if self.timeout and self.timeout > 0 else 0.0
        self.garbage = bool(self.rc == 0 and _looks_like_garbage(self.out))
        if self.garbage:
            log("  ! 模型输出不可用（整段音频标签或上游 canned 垃圾，没有任何产物），按坏回答处理")
        self._FAIL = _failure_mod()
        self.can_failover = bool(
            self.model and self.llm is not None and not self.killed_by_us
            and not self.manifest_local
            and (_llm is not None or not _is_injected()))

    def _maybe_resume_fallback(self) -> None:
        """续跑会话失败时丢弃 resume_id 用新会话重跑一次。"""
        if (self.resume_id and not self.killed_by_us and self.rc != 0
                and _looks_like_resume_failure(self.out)):
            self._resume_fallback()

    def _report_gateway_failure(self) -> None:
        """非外部忙等的上游失败上报网关（仅在有模型/租约且非被杀时）。"""
        if not (self.rc != 0 and self.model and self.llm is not None
                and not self.killed_by_us):
            return
        if _looks_like_upstream(self.out) and not self.external_busy:
            self._report(self.model, "gateway", self.out[:200])

    def run(self, *, timeout: int, difficulty: str) -> None:
        self.timeout = timeout
        self.difficulty = difficulty
        log = self.log
        log(f"  → {self.role} 会话启动（cwd={self.prep.cwd}）")
        self.rc, self.out = self.executor.execute(
            self.executor.build(self.resume_id, self.model, self.hp),
            self.timeout, self.t_start, self.resume_id)
        self.out = self.prep.envelope.unwrap(self.out, self.rc)
        log(f"  ← {self.role} 会话结束 rc={self.rc} "
            f"（{round(time.time() - self.t_start, 1)}s，输出 {len(self.out or '')} 字）")
        self._mark_first_run_outcome(log)

        self._maybe_resume_fallback()

        self._rate_retry()
        self.upstreamish = bool(self.rc != 0 and _looks_like_upstream(self.out))
        self.external_busy = self._external_busy()
        self._maybe_failover()
        self.resumed = bool(self.resume_id)
        self._report_gateway_failure()


def _start_heartbeat(llm, hold_key: str, stop_hb: threading.Event,
                     log: Callable[[str], None], *, enabled: bool) -> None:
    def _heartbeat() -> None:
        try:
            interval = getattr(getattr(llm, "policy", None), "HOLD_HEARTBEAT", 30)
        except Exception:  # noqa: BLE001  # noqa: swallow（拿不到旋钮就用出厂间隔，不值得让心跳线程起不来）
            interval = 30
        miss = 0
        while not stop_hb.wait(interval):
            try:
                if not llm.renew(hold_key):
                    return
                miss = 0
            except Exception as exc:
                miss += 1
                if miss in (1, 20):
                    log(f"  ! 模型租约续租异常 ×{miss}（并发保护可能已失效）："
                        f"{type(exc).__name__}: {exc}")

    if not enabled:
        return
    hb = threading.Thread(target=_heartbeat, daemon=True)
    hb.start()


def _reset_rss_sample() -> None:
    try:
        from agent_stack.runtime import liveness as _LIVE0
        _reset = getattr(_LIVE0, "reset_last_rss", None)
        if callable(_reset):
            _reset()
    except Exception:  # noqa: BLE001  # noqa: swallow（清不掉残留样本：最坏把一条旧峰值重复记一次，不阻断会话）
        pass


def _cleanup_session(role: str, llm, hold_key: str,
                     stop_hb: threading.Event) -> None:
    stop_hb.set()
    if _runner is None:
        try:
            from agent_stack.runtime import admission as ADM
            from agent_stack.runtime import liveness as _LIVE
            read = getattr(_LIVE, "last_rss_mb", None)
            mb = read() if callable(read) else getattr(
                _LIVE, "last_session_rss_mb", 0.0)
            if mb > 0:
                ADM.observe(role, mb)
        except Exception:  # noqa: swallow（采样失败 = 少一条样本）
            pass
    try:
        llm.release(hold_key)
    except Exception:  # noqa: swallow（不释放也会被租约到期回收）
        pass


def _discover_session_id(prep: _InnerPrep, attempt: _AttemptLoop) -> str:
    if prep.sandbox and attempt.resumed and session_exists(attempt.resume_id):
        return attempt.resume_id
    return latest_session_id(attempt.t_start, str(prep.cwd))


def _wait_session_id(prep: _InnerPrep, attempt: _AttemptLoop, out: str) -> str:
    envelope = prep.envelope
    sid = ""
    if prep.manifest_local and envelope.meta.get("session_id"):
        sid = str(envelope.meta["session_id"])
    if prep.session or prep.sandbox:
        deadline = time.monotonic() + 2.0 if prep.sandbox else 0.0
        while True:
            if prep.manifest_local:
                break
            sid = _discover_session_id(prep, attempt)
            if sid or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if not sid:
            from agent_stack.core import execution as _exec
            sid = _exec.session_id_from_output(
                out, str(prep.manifest.get("session_id_regex") or ""))
        # 标准 hook 在 SessionStart 就递来了 session_id：CLI 输出信封缺字段时
        # 用它兜底（只在同一轮 token 下取，旧轮次不冒充本轮）。
        if not sid and prep.manifest_local:
            try:
                env = getattr(getattr(attempt, "executor", None), "env", {}) or {}
                token = str(env.get(SLIVE.ENV_TOKEN) or "")
                base = Path(getattr(prep.store, "root", None)
                            or topics_root()).expanduser()
                if token and base.is_absolute():
                    sid = SLIVE.last_session_id(base, prep.topic_k, prep.skey, token)
            except Exception:  # noqa: BLE001  # noqa: swallow（hook 兜底失败退回原有判空）
                pass
        if not sid and prep.manifest_local and attempt.resumed:
            sid = attempt.resume_id
    return sid


def _guard_sandbox_error(error: str, prep: _InnerPrep,
                         log: Callable[[str], None]) -> str:
    _, error, _guard_error, _hits = _apply_output_guardrail(
        1, error, "", role=prep.role,
        modes=prep.guard_modes, log=log)
    if _hits:
        error = f"{error}；{_guard_error}"
    return error


def _final_session_id(prep: _InnerPrep, attempt: _AttemptLoop, out: str,
                      log: Callable[[str], None],
                      ) -> tuple[str, SessionResult | None]:
    sid = _wait_session_id(prep, attempt, out)
    if prep.sandbox and not sid and not prep.manifest_local:
        detail = (out or "").strip()[-300:]
        error = ("沙箱会话已执行但未持久化 session id（拒绝冒充成功）"
                 + (f"：{detail}" if detail else ""))
        error = _guard_sandbox_error(error, prep, log)
        log(f"  ! {error}")
        return "", SessionResult(
            rc=1, out=error, model=attempt.model, resumed=attempt.resumed,
            elapsed=round(time.time() - prep.t_start, 1), error=error)
    return sid, None


def _final_record_session(prep: _InnerPrep, attempt: _AttemptLoop,
                          envelope: _CliEnvelope, model: str, sid: str,
                          resumed: bool) -> None:
    _rec_model = ((str(envelope.meta.get("model") or "") or model)
                  if prep.manifest_local else model)
    (prep.store or SessionStore(topics_root())).record(
        prep.topic_k, prep.skey, sid, _rec_model,
        ((prep.fresh_note or "handoff") if prep.fresh
         else ("resumed" if resumed else "new")))


def _final_usage(prep: _InnerPrep, envelope: _CliEnvelope, sid: str,
                 model: str) -> tuple[str, int, int]:
    if prep.manifest_local and envelope.meta:
        model = str(envelope.meta.get("model") or "") or model
    tin, tout = usage(sid) if sid else (0, 0)
    if prep.manifest_local and envelope.meta:
        if int(envelope.meta.get("input_tokens") or 0) > 0:
            tin = int(envelope.meta["input_tokens"])
        if int(envelope.meta.get("output_tokens") or 0) > 0:
            tout = int(envelope.meta["output_tokens"])
    return model, tin, tout


def _final_usage_sink(role: str, cwd: Path, tin: int, tout: int,
                      model: str) -> None:
    if USAGE_SINK is None:
        return
    try:
        USAGE_SINK(role=role, cwd=str(cwd), tin=int(tin),
                   tout=int(tout), model=str(model))
    except Exception:  # noqa: BLE001  # noqa: swallow（用量桥坏了不炸会话主链路：账少一笔 ≠ 会话失败）
        pass


def _final_guard(prep: _InnerPrep, lease: _ModelLease, attempt: _AttemptLoop,
                 rc: int, out: str, sandbox_note: str,
                 log: Callable[[str], None]):
    rc, out, guard_error, guard_hits = _apply_output_guardrail(
        int(rc), out or "", "", role=prep.role,
        modes=prep.guard_modes, log=log)
    note = "stopped" if attempt.killed_by_us else \
        ("sandbox-off" if sandbox_note == "off" else "")
    if guard_hits:
        note = (note + ";" if note else "") + "guardrail-tripwire"
    guard_meta = {}
    if guard_hits:
        guard_meta["guardrail_tripped"] = guard_hits
    if prep.input_hits:
        guard_meta["input_prescreen"] = prep.input_hits
    if lease.magpie_on:
        guard_meta["supply"] = "magpie"
        if lease.magpie_sid:
            guard_meta["magpie_session"] = lease.magpie_sid
    return rc, out, guard_error, guard_hits, note, guard_meta


def _final_emit(prep: _InnerPrep, attempt: _AttemptLoop, model: str, sid: str,
                tin: int, tout: int, elapsed: float, rc: int, out: str,
                guard_error: str, guard_hits: list[str], note: str,
                guard_meta: dict, sandbox_note: str, resumed: bool,
                log: Callable[[str], None]) -> None:
    _report_supply_outcome(
        prep.shell_meta, int(rc) == 0 and not attempt.garbage,
        "" if int(rc) == 0 else str(out or ""))
    _transcribe(
        root=(getattr(prep.store, "root", None) or topics_root()),
        role=prep.role, driver="cli", topic=prep.topic_k, key=prep.skey,
        prompt=prep.full, out=(out or ""), rc=int(rc), model=model,
        session_id=sid, input_tokens=tin, output_tokens=tout,
        elapsed=elapsed,
        error=(guard_error if guard_hits else
               ("" if int(rc) == 0 else str(out or "")[:400])),
        note=(note or ("stopped" if attempt.killed_by_us else
              ("sandbox-off" if sandbox_note == "off" else ""))),
        cwd=prep.cwd, meta={**{k: v for k, v in prep.shell_meta.items()
                               if k != "manifest"},
                            "manifest": {k: v for k, v in
                                         (prep.shell_meta.get("manifest")
                                          or {}).items() if k != "env"},
                            **guard_meta,
                            "sandbox": sandbox_note or "off",
                            "resumed": resumed}, log=log)


def _final_meter(prep: _InnerPrep, sid: str, tout: int) -> None:
    if not (sid and prep.topic_k):
        return
    try:
        from agent_stack.agents import context as CTX
        # 非 Hermes CLI（如 CodeBuddy）的上下文遥测在运行时自己的会话文件里；
        # 有就读真实 contextTokens 与压缩收缩次数，没有则如实记遥测不可用。
        cb_ctx, cb_comp, cb_known = CTX.codebuddy_context_meter(sid)
        CTX.record_turn_meter(
            session_id=sid, topic=prep.topic_k,
            meter_root=(getattr(prep.store, "root", None) or topics_root()),
            context_tokens=(cb_ctx if cb_ctx else None),
            compressions_abs=(cb_comp if cb_known else None),
            comp_known=(True if cb_known else None),
            output_tokens=int(tout or 0))
    except Exception:  # noqa: swallow（CLI 计量旁路失败不阻断会话结果）
        pass


def _finalize_inner(prep: _InnerPrep, lease: _ModelLease,
                    attempt: _AttemptLoop, log: Callable[[str], None]) -> SessionResult:
    """会话收口：会话 id、记账、用量、输出护栏、转录与返回。"""
    role = prep.role
    model = attempt.model
    resumed = attempt.resumed
    rc, out = attempt.rc, attempt.out
    sandbox_note = prep.sandbox_note
    envelope = prep.envelope
    sid, early = _final_session_id(prep, attempt, out, log)
    if early is not None:
        return early
    if sid and prep.session:
        _final_record_session(prep, attempt, envelope, model, sid, resumed)
    model, tin, tout = _final_usage(prep, envelope, sid, model)
    _final_usage_sink(role, prep.cwd, tin, tout, model)
    elapsed = round(time.time() - prep.t_start, 1)
    rc, out, guard_error, guard_hits, note, guard_meta = _final_guard(
        prep, lease, attempt, rc, out, sandbox_note, log)
    _final_emit(prep, attempt, model, sid, tin, tout, elapsed, rc, out,
                guard_error, guard_hits, note, guard_meta, sandbox_note,
                resumed, log)
    _final_meter(prep, sid, tout)
    return SessionResult(rc=rc, out=out, model=model, session_id=sid,
                         resumed=resumed, input_tokens=tin,
                         output_tokens=tout, stopped=attempt.killed_by_us,
                         elapsed=elapsed, error=guard_error)


def _run_inner(role: str, prompt: str, cwd: Path | str, *,
        timeout: int = 0,
        difficulty: str = "normal",
        session: tuple[str, str] | None = None,
        store: SessionStore | None = None,
        inst: str = "",
        model: str = "",
        toolsets: str | None = None,
        fresh: bool = False,
        agent: str = "",
        fresh_note: str = "",
        log_fn: Callable[[str], None] | None = None,
        sandbox: bool = False,
        role_prompt: bool = True,
        extra_read_only: tuple[Path, ...] = (),
        ) -> SessionResult:
    """起一个会话。返回 `SessionResult`。

    `session=(topic, key)` 时自动续上上次那条；没有就新开。
    `fresh=True` 时**不续**旧会话，但仍把新会话 id 记到同一个 `(topic,key)`
    槽——这是交接（handoff）专用的：旧会话已接近窗口上限，续它只会更糟，
    于是开一条全新会话**代替**它；记到同一个槽，后续轮次 `get` 到的就是
    新会话，不会再次读到旧的、再次触发交接（那会是死循环）。
    `fresh_note` 只改账本里那条记录的"原因"（默认写 `handoff`）。调用方
    换人不换原因会看不清是谁开的这条会话。
    `model` 显式指定时不再走策略（用于固定模型的场景，如自检）。
    """
    log = log_fn or _log
    kind = ROLE_KIND.get(str(role or ""), "")
    prep = _prepare_inner(
        role, prompt, cwd, timeout=timeout, difficulty=difficulty,
        session=session, store=store, inst=inst, model=model,
        toolsets=toolsets, fresh=fresh, agent=agent, fresh_note=fresh_note,
        log=log, sandbox=sandbox, role_prompt=role_prompt,
        extra_read_only=extra_read_only, kind=kind)
    if isinstance(prep, SessionResult):
        return prep

    lease = _acquire_model(
        role, difficulty, session=session, topic_k=prep.topic_k,
        skey=prep.skey, inst=inst, model=model, kind=kind, fresh=fresh,
        manifest_local=prep.manifest_local, manifest=prep.manifest,
        resume_id=prep.resume_id, log=log)
    if isinstance(lease, SessionResult):
        return lease

    from agent_stack.core import capabilities as CAP
    tool_str = CAP.role_toolsets(role) if toolsets is None else toolsets.strip()
    live_writer, live_ledger, live_token = _live_context(prep, role)
    env, runner_env = _build_session_env(
        role=role, topic_k=prep.topic_k, skey=prep.skey, session=session,
        manifest_local=prep.manifest_local, manifest=prep.manifest,
        sandbox=prep.sandbox, log=log,
        live_ledger=live_ledger, live_token=live_token)
    runner = _get_runner()
    llm = lease.llm
    stop_hb = threading.Event()
    _start_heartbeat(
        llm, lease.hold_key, stop_hb, log,
        enabled=bool(lease.model and llm is not None and not _is_injected()
                     and not lease.soft_affinity))
    _reset_rss_sample()
    executor = _SessionExecutor(
        role=role, prompt=prompt, full=prep.full, cwd=prep.cwd,
        sandbox=prep.sandbox, manifest_local=prep.manifest_local,
        manifest=prep.manifest, env=env, runner_env=runner_env, runner=runner,
        log=log, topic_k=prep.topic_k, extra_read_only=extra_read_only,
        tools=tool_str, envelope=prep.envelope)
    attempt = _AttemptLoop(prep=prep, lease=lease, executor=executor, log=log,
                           live_writer=live_writer)
    live_stop = threading.Event()
    live_thread = None
    try:
        if live_writer is not None:
            live_writer.emit(
                "session.start",
                session_id=str(prep.resume_id or ""),
                model=str(lease.model or ""),
                agent=str(prep.manifest.get("name")
                          or ("hermes" if not prep.manifest_local else "cli")),
                driver=("cli" if prep.manifest_local else "hermes"),
                resumed=bool(prep.resume_id),
            )
            # 会话级看门狗：本地子进程没在写心跳的窗口（重试退避、
            # 外部执行器/无本地心跳平台）保持 heartbeat_fresh 为真。
            live_thread = SLIVE.start_watchdog(
                live_writer, live_stop, float(prep.t_start or time.time()))
        attempt.run(timeout=timeout, difficulty=difficulty)
        res = _finalize_inner(prep, lease, attempt, log)
        _stop_live_watchdog(live_stop, live_thread)
        if live_writer is not None:
            live_writer.emit(
                "session.end", rc=int(res.rc), elapsed=float(res.elapsed or 0),
                session_id=str(res.session_id or ""),
                stopped=bool(getattr(res, "stopped", False)),
                error=str(res.error or "")[:200],
                model=str(res.model or ""))
        return res
    except Exception as exc:  # noqa: BLE001
        _stop_live_watchdog(live_stop, live_thread)
        if live_writer is not None:
            live_writer.emit(
                "session.end", rc=1,
                elapsed=round(time.time() - prep.t_start, 1),
                session_id=str(attempt.resume_id or ""),
                error=f"{type(exc).__name__}: {exc}"[:200])
        return SessionResult(rc=1, out=f"{type(exc).__name__}: {exc}",
                             model=attempt.model, session_id=attempt.resume_id,
                             elapsed=round(time.time() - prep.t_start, 1),
                             error=f"{type(exc).__name__}: {exc}")
    finally:
        _stop_live_watchdog(live_stop, live_thread)
        if live_writer is not None:
            SLIVE.forget_emit(live_writer.ledger_path, live_writer.key)
        _cleanup_session(role, llm, lease.hold_key, stop_hb)


def _stop_live_watchdog(stop_event: threading.Event | None,
                        thread: threading.Thread | None) -> None:
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=1.0)


def _live_context(prep: _InnerPrep, role: str
                  ) -> tuple[SLIVE.LiveWriter | None, str, str]:
    """本次会话的实时状态账本上下文；路径非绝对（测试假存储）时不记，防污染。"""
    try:
        base = Path(getattr(prep.store, "root", None)
                    or topics_root()).expanduser()
    except Exception:  # noqa: BLE001  # noqa: swallow（根路径拿不到 = 不记状态，会话照常）
        return None, "", ""
    if not base.is_absolute():
        return None, "", ""
    ledger = str(SLIVE.live_path(base, prep.topic_k))
    token = uuid.uuid4().hex
    writer = SLIVE.LiveWriter(ledger, key=prep.skey, token=token,
                              role=role, topic=prep.topic_k)
    return writer, ledger, token

def _is_injected() -> bool:
    return _runner is not None


_PROFILE_CACHE: str | None = None


def _execution_profile() -> str:
    """栈的会话固定跑在哪个 hermes profile（适配契约的单一事实源）。

    读 `config/hermes-profiles.json`（本机文件，不入库，样例
    `config/hermes-profiles.example.json`；execution_profile），
    读不到退回出厂契约 "worker"——**热路径，读一次缓存**。hermes 的 profile
    决定工具集/MCP/会话库，模型由调用方逐次 `-m` 指定，与 profile 无关。
    """
    global _PROFILE_CACHE
    if _PROFILE_CACHE is None:
        try:
            from agent_stack.runtime.paths import config_file
            cfg = config_file("hermes-profiles.json")
            import json as _json
            d = _json.loads(cfg.read_text(encoding="utf-8"))
            _PROFILE_CACHE = str(d.get("execution_profile") or "worker")
        except Exception:  # noqa: swallow（契约文件读不到退回出厂 profile：会话照常起，只是丢了自定义映射）
            _PROFILE_CACHE = "worker"
    return _PROFILE_CACHE


def _hermes_bin() -> str:
    # v6.5：bin 解析进执行引擎适配缝（env > 配置 bin > 出厂路径），见 core/execution
    from agent_stack.core import execution as _exec
    return _exec.engine_bin()


_bind_session_module(sys.modules[__name__])
