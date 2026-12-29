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
# 根路径推导的唯一出处（原三份逐字重复的 _stack_root 之一，2026-11-15 收编）。
from agent_stack.runtime.paths import stack_root as _stack_root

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


def _maybe_wrap_history_driver(driver, log: Callable[[str], None]):
    """给未包装、无自带会话库的外部驱动套上跨轮历史存储/回放。

    规则：
    - 已经被 `opts.session_items` / `session_replay` 包装过的不再重复包
      （`SessionHistoryDriver` 本身已支持 `req.history_key`）；
    - 用户显式 `opts.session_items: false`、或环境变量
      `AGENT_STACK_SESSION_HISTORY=0/off/false/no` 时退出；
    - `openai_agents` 自带 SDK Session（`session_opts` 非空）时不包装，
      避免触发“会话历史双开”拦截；
    - 包装层只在 `req.resume` 为空（对端没有可续的原生会话 id）时回放历史，
      不会给已持有服务端状态的 HTTP agent 重复灌上下文。
    """
    try:
        from agent_stack.agents.drivers.session_history import (
            SessionHistoryDriver)
        if isinstance(driver, SessionHistoryDriver):
            return driver
        hopts = getattr(driver, "history_opts", None) or {}
        env_flag = os.environ.get("AGENT_STACK_SESSION_HISTORY", "").strip().lower()
        if env_flag in ("0", "off", "false", "no"):
            return driver
        if hopts.get("session_items") is False or getattr(driver, "session_opts", None):
            return driver
        return SessionHistoryDriver(driver, replay_resume=False)
    except Exception as exc:  # noqa: swallow（包装失败退回原驱动直跑，不阻断会话）
        log(f"  ! 跨轮历史包装不可用（{type(exc).__name__}），本轮原样调用驱动")
        return driver


def _driver_context(driver, shell_meta: dict | None, *, model: str,
                    role: str, log: Callable[[str], None],
                    sandbox: bool) -> tuple[dict, str, str]:
    shell_meta = dict(shell_meta or {})
    shell_name = str(shell_meta.get("shell") or "")
    backend = str(shell_meta.get("backend") or driver.name)
    label = f"{driver.name}" + (
        f"（壳 {shell_name}/{backend}）" if shell_name else "")
    model = model or str(getattr(driver, "default_model", "") or "")
    if sandbox:
        log(f"  ! {role} 走壳内外部 agent {label}："
            f"隔离由对方运行时提供，本机不再套 bwrap")
    return shell_meta, label, model


def _driver_incarnation(st, session, topic_k: str, skey: str, fresh: bool,
                        log: Callable[[str], None]) -> str:
    if not (session and topic_k):
        return ""
    try:
        return st.incarnation(topic_k, skey, fresh=bool(fresh))
    except Exception as exc:  # noqa: swallow（化身句柄是连续性增强，失败退回旧行为）
        log(f"  ! 化身句柄记录不可用（{type(exc).__name__}），本轮按无本地句柄处理")
        return ""


def _driver_prepare(driver, *, role: str, prompt: str, cwd: Path,
                    timeout: int, difficulty: str, session, store,
                    fresh: bool, resume_id: str, topic_k: str, skey: str,
                    toolsets: str, model: str,
                    log: Callable[[str], None]):
    from agent_stack.agents.drivers.base import RunRequest
    # 本地化身句柄：无状态外部驱动（如 OpenAI/Anthropic API）不返回服务端
    # session_id，用化身句柄让同一任 agent 跨轮稳定（`local-...`），交接时
    # 换成新句柄。远端只收它自己认的原生 resume id，不塞 `local-` 句柄。
    st = store or SessionStore(topics_root())
    inc = _driver_incarnation(st, session, topic_k, skey, fresh, log)
    native_resume = "" if is_local_handle(resume_id) else str(resume_id or "")
    history_key = f"inc:{topic_k}:{skey}:{inc}" if inc else ""
    req = RunRequest(role=role, prompt=prompt, cwd=cwd, timeout=timeout,
                     model=model, resume=native_resume,
                     topic=topic_k, key=skey, difficulty=difficulty,
                     toolsets=toolsets or "", history_key=history_key)
    modes = _guardrail_modes(log)
    input_hits = _input_prescreen(prompt, log) if "input" in modes else []
    run_driver = _maybe_wrap_history_driver(driver, log)
    return inc, req, run_driver, modes, input_hits


def _driver_run(run_driver, driver, req, *, role: str, prompt: str,
                topic_k: str, skey: str, model: str, cwd: Path,
                started: float, store, shell_meta: dict,
                log: Callable[[str], None]):
    try:
        res = run_driver.run(req)
        _report_supply_outcome(shell_meta, res.rc == 0, str(res.error or ""))
        return res
    except Exception as exc:  # noqa: BLE001
        elapsed = round(time.time() - started, 1)
        error = f"驱动 {driver.name} 执行失败：{type(exc).__name__}: {exc}"
        log(f"  ! {error}")
        _transcribe(root=(getattr(store, "root", None) or topics_root()),
                    role=role, driver=driver.name, topic=topic_k, key=skey,
                    prompt=prompt, out="", rc=1, model=model,
                    elapsed=elapsed, error=error, cwd=cwd,
                    meta={**shell_meta,
                          "driver_error": type(exc).__name__}, log=log)
        return SessionResult(rc=1, error=error, elapsed=elapsed)


def _driver_record_session(store, topic_k: str, skey: str, sid: str,
                           res_model: str, model: str, *, fresh: bool,
                           fresh_note: str, resume_id: str,
                           log: Callable[[str], None]) -> None:
    try:
        (store or SessionStore(topics_root())).record(
            topic_k, skey, sid, res_model or model,
            ((fresh_note or "handoff") if fresh
             else ("resumed" if resume_id else "new")))
    except Exception as exc:  # noqa: BLE001
        log(f"  ! 会话槽记录失败（{type(exc).__name__}: {exc}）")


def _driver_guard_conversation(conversation, guard_hits: list[str]):
    if not guard_hits:
        return conversation
    from agent_stack.ports.obslog import redact
    return [
        {**item, "content": redact(str(item.get("content") or ""))}
        if isinstance(item, dict) else item
        for item in (conversation or [])]


def _driver_record_meter(sid: str, topic_k: str, res_meta: dict,
                         conversation, output_tokens: int, store) -> None:
    try:
        from agent_stack.agents import context as CTX
        ctx_tok, comp_delta, comp_known = CTX.api_meter_observation(
            res_meta, conversation)
        CTX.record_turn_meter(
            session_id=sid, topic=topic_k,
            meter_root=(getattr(store, "root", None) or topics_root()),
            context_tokens=ctx_tok, compressions_delta=comp_delta,
            comp_known=comp_known, output_tokens=int(output_tokens or 0))
    except Exception:  # noqa: swallow（计量旁路失败不阻断会话结果）
        pass


def _driver_usage_sink(role: str, cwd: Path, res, model: str) -> None:
    if USAGE_SINK is None:
        return
    try:
        USAGE_SINK(role=role, cwd=str(cwd), tin=int(res.input_tokens),
                   tout=int(res.output_tokens), model=str(res.model or model))
    except Exception:  # noqa: BLE001  # noqa: swallow（用量桥坏了不炸会话主链路）
        pass


def _driver_guard(res, role: str, modes: set[str],
                  log: Callable[[str], None]):
    # output 护栏在落转录/回调用方**之前**判：tripwire 时本轮判失败，
    # 输出与对话先脱敏再往下走，密钥原文不进转录、不回上层。
    rc, out, error, guard_hits = _apply_output_guardrail(
        res.rc, res.out, res.error, role=role, modes=modes, log=log)
    conversation = _driver_guard_conversation(res.conversation, guard_hits)
    return rc, out, error, guard_hits, conversation


def _driver_sid(res, inc: str) -> str:
    return str(res.session_id or "") or inc


def _driver_note(res, fresh: bool, guard_hits: list[str]) -> str:
    note = "stopped" if res.stopped else ("handoff" if fresh else "")
    if guard_hits:
        note = (note + ";" if note else "") + "guardrail-tripwire"
    return note


def _driver_guard_meta(guard_hits: list[str],
                       input_hits: list[str]) -> dict:
    guard_meta = {}
    if guard_hits:
        guard_meta["guardrail_tripped"] = guard_hits
    if input_hits:
        guard_meta["input_prescreen"] = input_hits
    return guard_meta


def _driver_result(res, *, model: str, sid: str,
                   resumed: bool, rc: int, out: str, error: str,
                   elapsed: float) -> SessionResult:
    return SessionResult(rc=rc, out=out, model=res.model or model,
                         session_id=sid, resumed=resumed,
                         input_tokens=res.input_tokens,
                         output_tokens=res.output_tokens, elapsed=elapsed,
                         error=error, stopped=res.stopped)


def _run_via_driver(driver, *, role: str, prompt: str, cwd: Path,
                    timeout: int, difficulty: str, session, store,
                    model: str, log: Callable[[str], None], fresh: bool,
                    fresh_note: str, resume_id: str, topic_k: str, skey: str,
                    sandbox: bool, toolsets: str,
                    shell_meta: dict | None = None) -> SessionResult:
    """走壳里的外部 agent（HTTP / 信箱 / 默认 agent + API）。

    隔离、模型与用量由对方负责；`shell_meta` 记录这一轮由哪个壳、哪种
    后端执行，写进转录供排查。
    """
    started = time.time()
    shell_meta, label, model = _driver_context(
        driver, shell_meta, model=model, role=role, log=log, sandbox=sandbox)
    inc, req, run_driver, modes, input_hits = _driver_prepare(
        driver, role=role, prompt=prompt, cwd=cwd, timeout=timeout,
        difficulty=difficulty, session=session, store=store, fresh=fresh,
        resume_id=resume_id, topic_k=topic_k, skey=skey,
        toolsets=toolsets, model=model, log=log)
    res = _driver_run(run_driver, driver, req, role=role, prompt=prompt,
                      topic_k=topic_k, skey=skey, model=model, cwd=cwd,
                      started=started, store=store, shell_meta=shell_meta,
                      log=log)
    if isinstance(res, SessionResult):
        return res
    elapsed = float(res.elapsed or round(time.time() - started, 1))
    rc, out, error, guard_hits, conversation = _driver_guard(
        res, role, modes, log)
    sid = _driver_sid(res, inc)
    if sid and session:
        _driver_record_session(store, topic_k, skey, sid, res.model or model,
                               model, fresh=fresh, fresh_note=fresh_note,
                               resume_id=resume_id, log=log)
    note = _driver_note(res, fresh, guard_hits)
    guard_meta = _driver_guard_meta(guard_hits, input_hits)
    _transcribe(root=(getattr(store, "root", None) or topics_root()),
                role=role, driver=driver.name, topic=topic_k, key=skey,
                prompt=prompt, out=out, rc=rc,
                model=res.model or model, session_id=sid,
                input_tokens=res.input_tokens,
                output_tokens=res.output_tokens, elapsed=elapsed,
                error=error, note=note, files=res.files, cwd=cwd,
                conversation=conversation,
                meta={**res.meta, **shell_meta, **guard_meta,
                      "sandbox": "external"},
                log=log)
    if sid and topic_k:
        _driver_record_meter(sid, topic_k, res.meta, conversation,
                             int(res.output_tokens or 0), store)
    _driver_usage_sink(role, cwd, res, model)
    log(f"  ← {role}（{label}）结束 rc={rc}"
        f"（{elapsed}s，输出 {len(out or '')} 字）")
    resumed = bool(resume_id and sid and sid == resume_id)
    return _driver_result(res, model=model, sid=sid, resumed=resumed,
                          rc=rc, out=out, error=error, elapsed=elapsed)


# ── 会话存储 / 用量计量 ─────────────────────────────────────
# SessionStore / as_session_store / usage / default_dbs / latest_session_id
# 已下沉到 ports.session（IO 边界）。本模块只 import 使用，不再实现。


def _looks_like_resume_failure(out: str) -> bool:
    """输出像不像"这条会话续不上"。

    只认明确措辞，不用模糊的 `"resume" in out`：任务正文里出现 resume 这个词
    的概率不低（"resume the work"），误判会白烧一整轮执行。
    """
    t = (out or "").lower()
    return any(k in t for k in (
        "no such session", "session not found", "unknown session",
        "invalid session", "could not find session", "cannot find session",
        "failed to resume", "cannot resume", "can't resume", "resume failed",
    ))


#: 上游"这次没跑成"的措辞。只认明确信号，不用模糊的 `"error" in out`：
#: 任务正文里出现 error 这个词的概率不低，误判会白换一次模型。
_UPSTREAM_MARKS = (
    "rate-limited", "rate limited", "429", "too many requests",
    "temporarily unavailable", "no available", "all attempts",
    "502 bad gateway", "503 service", "504 gateway", "overloaded",
    "quota exceeded", "insufficient quota", "connection refused",
    # 2026-12-26：真无响应的明确措辞（不含泛化的 "error"/"timeout"，避免把
    # 任务自身的报错记到模型头上）。`gateways/model/failure.py` 负责分类。
    "deadline exceeded", "no first token", "read timeout", "connect timeout",
    "request timed out", "upstream timeout", "empty reply", "empty response",
    "did not respond",
)


def _looks_like_upstream(out: str) -> bool:
    t = (out or "").lower()
    return any(k in t for k in _UPSTREAM_MARKS)


# ── 模型失败重试/切换的预算旋钮（2026-12-26）──────────────────
# 临时 429 先在同一模型上等一等再试（保住厂商 prompt cache，不换供应商）；
# 重试用尽或遇到硬失败，才用"每次会话最多换一次"的预算切到另一个家族。
# 等待秒数优先用上游自己说的（Retry-After / resets in），没有才用默认值。
_RATE_RETRIES_DEFAULT = 2
_RATE_WAIT_S_DEFAULT = 15.0


def _rate_retries() -> int:
    raw = os.environ.get("AGENT_STACK_MODEL_RATE_RETRIES", "")
    try:
        n = int(raw) if raw.strip() != "" else _RATE_RETRIES_DEFAULT
    except ValueError:
        n = _RATE_RETRIES_DEFAULT
    return max(0, min(5, n))


def _rate_wait_s(ev) -> float:
    raw = os.environ.get("AGENT_STACK_MODEL_RATE_WAIT_S", "")
    try:
        if raw.strip() != "":
            s = float(raw)
        else:
            s = float(getattr(ev, "retry_after_s", 0) or _RATE_WAIT_S_DEFAULT)
    except (TypeError, ValueError):
        s = _RATE_WAIT_S_DEFAULT
    return max(0.0, min(180.0, s))


def _failure_mod():
    # 惰性导入：gateways.model 包体大，不在 import session 时就加载它。
    from agent_stack.gateways.model import failure as _F
    return _F


def _report_supply_outcome(shell_meta: dict, ok: bool, text: str) -> None:
    """把一次真实会话结果回写给多路并发供应池（软升降权）。"""
    try:
        from agent_stack.agents import supply_pool as _SP
        info = (shell_meta or {}).get("supply_pool") or {}
        name = str(info.get("chosen") or "")
        if not name or not _SP.enabled():
            return
        ev = None if ok else _failure_mod().classify(text or "")
        _SP.report(name, ok, kind=(ev.kind if ev is not None else ""),
                   retry_after_s=(ev.retry_after_s if ev is not None else 0.0))
    except Exception:  # noqa: BLE001  # noqa: swallow（记账失败不挡会话主路径）
        pass


def _soft_affinity() -> bool:
    """会话占不占模型锁。

    默认沿用旧行为（hold=True，同模型并发 ≤1）。当能力绑定把 `model.supply`
    解析到外部供给（如 Magpie 在线）时，池化与并发由外部网关负责，这边改成
    软亲和：只记录偏好，**空闲不占锁**——别的会话随时可用同一模型。
    显式 env `AGENT_STACK_MODEL_SOFT_AFFINITY=0|1` 可覆盖。
    """
    raw = os.environ.get("AGENT_STACK_MODEL_SOFT_AFFINITY", "").strip().lower()
    if raw != "":
        return raw not in ("0", "false", "no", "off")
    try:
        from agent_stack.runtime import capability_host as _CH
        return _CH.resolve("model.supply").get("kind") == "external"
    except Exception:  # noqa: BLE001  # noqa: swallow（能力配置坏了退回旧行为：持有租约）
        return False


def _magpie_active() -> bool:
    """模型供给是否由外部 Magpie 负责（与 policy 同一口径）。"""
    try:
        from agent_stack.gateways.model import magpie as _MAGPIE
        return bool(_MAGPIE.active())
    except Exception:  # noqa: BLE001  # noqa: swallow（能力配置不可用 = 本地保底）
        return False


#: 模型偶发把整轮回答吐成一个 `<audio …>` 标签（2026-11-04 多次实测；
#: 2026-11-12 的 scribe 实测又出现一次：49k 字全是把提示词塞进
#: openai.fm 的音频 URL）。这类回答 rc=0，但**一个字的产物都没有**；
#: 不识别就会被当成"这一轮成功但什么都没写"，随后把失败记到产物头上。
_AUDIO_ONLY_RE = re.compile(r"^\s*<audio\b[\s\S]*?</audio>\s*$", re.I)

#: 另一类 rc=0 垃圾：freellmapi 桥到 Copilot 消费版，上游撞墙时回一段
#: 消费版 App 推广文案（HTTP 200/rc=0），同样没有任何产物。2026-11-12
#: worker state.db 实测 sonar-reasoning 连回 4 次。这些是完整的消费版
#: 推广短语，不会出现在真实产物里，故与 `_looks_like_upstream` 同口径
#: 用特征短语子串匹配（不是模糊的单词）。
_CANNED_SPAM_MARKS = (
    "copilot moved to a new app",
    "your request was not processed",
    "install the new copilot app",
)


def _looks_like_garbage(out: str) -> bool:
    """rc=0 但输出不是可用的回答：整段音频标签，或上游 canned 消费版垃圾。

    音频只认**整段**：正文里正常引用一段 `<audio>` 不算——executor/scribe
    的交付里不会整篇都是音频元素；而一个整段音频标签一定不是文件内容。
    canned 垃圾认特征短语：整轮回答就是这段消费版推广文案，命中即无产物。
    """
    t = (out or "").strip()
    if not t:
        return False
    if _AUDIO_ONLY_RE.match(t):
        return True
    low = t.lower()
    return any(k in low for k in _CANNED_SPAM_MARKS)


# ── 主入口 ──────────────────────────────────────────────────
#: 角色 → 任务类型（config/models.json task_types 的键）。供给层按 kind
#: 学质量：同一个模型做 review 常败做 code 很稳是常态——不把 kind 带到
#: 选型，"按请求匹配"就只剩难度上限这一根轴。模块级（2026-11-13，原来是
#: run() 里的局部表）：workstream 的返工换模型同样要按角色取 kind——两处
#: 硬编码 kind="code" 让 scribe/explorer 的换人拿着**编码**排行选人，
#: research 池里的候选顺序完全对不上。词汇表只留这一份。
ROLE_KIND: dict = {"planner": "plan", "executor": "code",
                   # 汇总者的主产物是长文交付报告 + 集成结论，按 plan 的
                   # 长上下文/判断力选型；集成测试本身由执行者兜底。
                   "assembler": "plan", "explorer": "research",
                   "scribe": "research", "checker": "review",
                   "manager": "ops", "handoff": "ops"}


def _is_external_agent(role: str, agent: str) -> bool:
    # 壳里若是外部 agent / 默认 API agent，不经过本机模型层；壳里若是
    # CLI（含默认 Hermes），仍需模型层。配置坏时交给 _run_inner 报真因。
    try:
        from agent_stack.agents import shell as SHELL
        decision = SHELL.resolve(role, agent=agent)
        manifest = (decision.meta or {}).get("manifest") or {}
        # 非 Hermes 本机 CLI 自带模型供给：不经过本机模型层租约，
        # 与外部驱动同口径（隔离仍由本机沙箱负责，见 _run_inner）。
        return decision.external or bool(
            manifest.get("argv_template") and not manifest.get("native"))
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏由 _run_inner fail-closed 报出，这里只决定要不要模型层）
        return True


def _supply_pool_ready(role: str, supply_key: str) -> bool | SessionResult:
    """多路并发供应：无副作用准入预检；池满/饱和时返回暂缓结论。"""
    try:
        from agent_stack.agents import supply_pool as _SP
        if not _SP.enabled():
            return False
        pre = _SP.pick(role=role, session=supply_key)
        if pre.supply is None and pre.reason in (
                "saturated", "paced", "device_busy"):
            from agent_stack.runtime import capacity as CAP
            wait_note = f"，等 {pre.wait_s:g}s" if pre.wait_s > 0 else ""
            return SessionResult(
                rc=CAP.CAPACITY_DEFERRED_RC, deferred=True,
                error=(f"供应池暂缓（{pre.reason}{wait_note}）："
                       "不超发并发/节奏"))
        return True
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到池配置=退回旧路径）
        return False


def _acquire_global_slot(
        log_fn: Callable[[str], None] | None,
        ) -> tuple[SessionResult | None, tuple[Any, bool]]:
    from agent_stack.runtime import capacity as CAP
    managed = False
    try:
        held = CAP.acquire_session_slot()
        managed = True
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（槽位管理器坏了不挡会话）
        log = log_fn or _log
        log(f"  ! 会话槽管理器不可用，按无限制继续：{type(exc).__name__}: {exc}")
        held = True      # 降级为"不受槽位管理"，不要误判成停止
    if not held:
        if not SHUTDOWN.requested() and CAP.api_pressure()[0] == "saturated":
            return SessionResult(rc=CAP.CAPACITY_DEFERRED_RC, deferred=True,
                                 error="API 饱和：暂缓新会话"), (held, managed)
        return SessionResult(rc=SHUTDOWN.STOPPED_RC, stopped=True,
                             error="停止中：未取得会话槽"), (held, managed)
    return None, (held, managed)


def _release_global_slot(held, managed: bool) -> None:
    if not managed:
        return
    from agent_stack.runtime import capacity as CAP
    try:
        # 带 token 释放：只删本会话的跨进程租约，重复/错 token
        # 不会扣掉别的进程的槽（租约 TTL 是最终兜底）。
        CAP.release_session_slot(held)
    except Exception:  # noqa: BLE001  # noqa: swallow（释放失败最多少一个槽）
        pass


def _supply_remaining(timeout: int, started: float) -> int:
    if not timeout or timeout <= 0:
        return 0
    return max(1, int(timeout - (time.time() - started)))


def _pool_reserve(role: str, supply_key: str, tried: list[str], _SP):
    alloc = _SP.reserve(role=role, session=supply_key, exclude=set(tried))
    chosen = str(alloc.supply.name) if alloc.supply is not None else ""
    if not chosen:
        if not tried and alloc.reason in (
                "saturated", "paced", "device_busy"):
            from agent_stack.runtime import capacity as CAP
            return "", SessionResult(
                rc=CAP.CAPACITY_DEFERRED_RC, deferred=True,
                error=f"供应池暂缓（{alloc.reason}）：不超发并发/节奏")
        return "", None
    return chosen, None


def _pool_execute(role: str, prompt: str, cwd: Path | str, *,
                  left: int, difficulty: str, session, store,
                  inst: str, model: str, toolsets: str | None, fresh: bool,
                  fresh_note: str, log_fn, sandbox: bool, chosen: str,
                  role_prompt: bool, extra_read_only: tuple[Path, ...],
                  _SP):
    try:
        res = _run_inner(
            role, prompt, cwd, timeout=left, difficulty=difficulty,
            session=session, store=store, inst=inst, model=model,
            toolsets=toolsets, fresh=fresh, fresh_note=fresh_note,
            log_fn=log_fn, sandbox=sandbox, agent=chosen,
            role_prompt=role_prompt, extra_read_only=extra_read_only)
    finally:
        _SP.release(chosen)
    ev = None
    if not res.ok and not res.stopped and not res.deferred:
        ev = _failure_mod().classify(
            f"{res.error or ''}\n{(res.out or '')[:800]}")
    _SP.report(chosen, res.ok,
               kind=(ev.kind if ev is not None else ""),
               retry_after_s=(ev.retry_after_s if ev is not None else 0.0))
    return res, ev


def _pool_should_stop(res: SessionResult, ev, tried: list[str], _SP) -> bool:
    if res.stopped or res.deferred:
        return True
    if ev is None or ev.kind not in _failure_mod().SUPPLY_KINDS:
        return True
    return (len(tried) >= 3
            or len(tried) >= max(1, len(_SP.build_pool().supplies)))


def _run_supply_pool(role: str, prompt: str, cwd: Path | str, *,
                     timeout: int, difficulty: str, session, store,
                     inst: str, model: str, toolsets: str | None, fresh: bool,
                     fresh_note: str, log_fn, sandbox: bool, agent: str,
                     role_prompt: bool, extra_read_only: tuple[Path, ...],
                     supply_key: str, log: Callable[[str], None],
                     ) -> SessionResult:
    # 多路并发供应：当轮失败（429/忙/静默/硬失败/垃圾回答）时**不把失败
    # 交回上层等下一轮**，而是在剩余预算内立刻改派给池中另一路，最多 3 路；
    # 原路已由供应池软降权，稍后自动回轮转。启动前用 reserve() 原子占一个
    # 供应商在途位（受自适应并发/供应商节奏/设备容量约束），结束即释放；
    # 池满则暂缓（deferred）交回调度，不超发。未点名 agent + 开启池才生效。
    from dataclasses import replace as _dc_replace
    from agent_stack.agents import supply_pool as _SP
    started = time.time()
    tried: list[str] = []
    res: SessionResult | None = None
    for _attempt in range(3):
        if tried and timeout and timeout > 0 \
                and _supply_remaining(timeout, started) < 30:
            break
        chosen, deferred = _pool_reserve(role, supply_key, tried, _SP)
        if deferred is not None:
            return deferred
        if not chosen:
            break
        tried.append(chosen)
        left = timeout if len(tried) == 1 else _supply_remaining(
            timeout, started)
        res, ev = _pool_execute(
            role, prompt, cwd, left=left, difficulty=difficulty,
            session=session, store=store, inst=inst, model=model,
            toolsets=toolsets, fresh=fresh, fresh_note=fresh_note,
            log_fn=log_fn, sandbox=sandbox, chosen=chosen,
            role_prompt=role_prompt, extra_read_only=extra_read_only,
            _SP=_SP)
        res = _dc_replace(res, supply=chosen, supply_tried=tuple(tried))
        if res.ok:
            if supply_key:
                _SP.pin(role, supply_key, chosen)
            break
        if _pool_should_stop(res, ev, tried, _SP):
            break
        log(f"  ↻ 供应 {chosen} 本轮失败（{ev.kind}），剩余预算内改派下一路"
            f"（已试 {len(tried)} 路）")
    if res is not None:
        return res
    return _run_inner(
        role, prompt, cwd, timeout=timeout, difficulty=difficulty,
        session=session, store=store, inst=inst, model=model,
        toolsets=toolsets, fresh=fresh, fresh_note=fresh_note,
        log_fn=log_fn, sandbox=sandbox, agent=agent,
        role_prompt=role_prompt, extra_read_only=extra_read_only)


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

    topic_k, skey = session if session else ("", "")
    resume_id = "" if fresh else (
        (store or SessionStore(topics_root())).get(topic_k, skey)
        if session else "")
    if resume_id:
        log(f"  · {role} 续会话 {resume_id}")

    from agent_stack.core import capabilities as CAP
    sysmsg = ("" if (resume_id or not role_prompt)
              else CAP.role_prompt(role, _stack_root()))
    full = f"{sysmsg}\n\n---\n\n{prompt}" if sysmsg else prompt

    try:
        from agent_stack.agents import shell as SHELL
        decision = SHELL.resolve(role, agent=agent)
    except Exception as exc:  # noqa: BLE001
        return SessionResult(rc=1, error=f"agent 壳配置错误：{exc}")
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
    magpie_sid = ""
    if magpie_on:
        try:
            from agent_stack.gateways.model import magpie as _MAGPIE
            magpie_sid = _MAGPIE.session_id(topic_k, skey, role,
                                            resume_id or inst or "")
        except Exception:  # noqa: BLE001  # noqa: swallow（标识算不出 = 不传会话头）
            magpie_sid = ""
    if manifest_local:
        model = model or str(manifest.get("model") or "")
        llm = None
    elif model:
        llm, provs = _get_llm()
        try:
            hp = provs.hermes_provider_of(model) if provs else ""
        except Exception:
            hp = ""
    else:
        llm, provs = _get_llm()
        affinity = (f"ws:{topic_k}:{skey}:{role}"
                    if session and not fresh else "")
        from agent_stack.runtime import capacity as _CAP
        try:
            e = llm.acquire(hold_key, difficulty=difficulty,
                            affinity=affinity, hermes_only=True,
                            kind=kind, hold=not soft_affinity)
            model = str((e or {}).get("model") or "")
            if model and provs:
                try:
                    hp = provs.hermes_provider_of(model)
                except Exception:
                    hp = ""
        except Exception as exc:
            log(f"  ! 取模型失败，暂缓本轮（不退回 profile 默认）："
                f"{type(exc).__name__}: {exc}")
            return SessionResult(rc=_CAP.CAPACITY_DEFERRED_RC, deferred=True,
                                 error=f"取模型失败：{type(exc).__name__}: {exc}")
        if not model:
            log("  ! 策略没有可独占的模型（全部被占/冷却/被闸门挡住），"
                "暂缓本轮（不退回 profile 默认：那会绕过并发=1 与免费硬闸）")
            return SessionResult(rc=_CAP.CAPACITY_DEFERRED_RC, deferred=True,
                                 error="没有可独占的模型：暂缓本轮")
    if model:
        log(f"  · {role} 用 {model}（难度 {difficulty}）")
    return _ModelLease(model=model, hp=hp, hold_key=hold_key,
                       soft_affinity=soft_affinity, magpie_on=magpie_on,
                       magpie_sid=magpie_sid, llm=llm)


def _build_session_env(*, role: str, topic_k: str, skey: str,
                       session: tuple[str, str] | None,
                       manifest_local: bool, manifest: dict,
                       sandbox: bool, log: Callable[[str], None],
                       ) -> tuple[dict, dict]:
    """构造会话环境与沙箱白名单环境；集中处理 provider/审批/看门狗变量。"""
    env = {**os.environ, "PYTHONUNBUFFERED": "1",
           "AGENT_STACK_DEPTH": "1", "AGENT_STACK_SELF": role}
    if session:
        env["AGENT_STACK_TOPIC"] = str(session[0] or "")
        env["AGENT_STACK_SESSION_KEY"] = str(session[1] or "")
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
            if not sandbox:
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
            return _exec.render_template(
                list(self.manifest.get("argv_template") or []),
                profile=_execution_profile(), tools=self.tools,
                prompt=(self.prompt if use_resume else self.full),
                model=use_model, provider=use_provider,
                resume=use_resume)
        custom = _exec.custom_argv(
            profile=_execution_profile(), tools=self.tools,
            prompt=(self.prompt if use_resume else self.full),
            model=use_model, provider=use_provider, resume=use_resume)
        if custom is not None:
            return custom
        c = [_hermes_bin(), "--profile", _execution_profile(), "-t", self.tools]
        if use_resume:
            c += ["--resume", use_resume, "--no-restore-cwd"]
        c += ["-z", (self.prompt if use_resume else self.full)]
        if use_model:
            c += ["-m", use_model]
            if use_provider:
                c += ["--provider", use_provider]
        return c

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
                 executor: _SessionExecutor, log: Callable[[str], None]):
        self.prep = prep
        self.lease = lease
        self.executor = executor
        self.log = log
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
        self.t_start = time.time()
        self.rc, self.out = self.executor.execute(
            self.executor.build("", self.model, self.hp), self.timeout,
            self.t_start, "")
        self.out = self.prep.envelope.unwrap(self.out, self.rc)
        self.resume_id = ""
        self.garbage = bool(self.rc == 0 and _looks_like_garbage(self.out))
        if self.garbage:
            log("  ! 模型输出不可用（整段音频标签或上游 canned 垃圾，没有任何产物），按坏回答处理")

    def _rate_retry(self) -> None:
        if not self.can_failover:
            return
        if self.lease.magpie_on:
            return
        try:
            from agent_stack.agents import supply_pool as _SP
            if _SP.enabled():
                return
        except Exception:  # noqa: BLE001  # noqa: swallow（读不到开关 = 沿用旧重试）
            pass
        _FAIL = self._FAIL
        ev0 = (_FAIL.classify(self.out)
               if self.rc != 0 and _looks_like_upstream(self.out) else None)
        waits = 0
        while (ev0 is not None and ev0.kind == _FAIL.RATE_LIMITED
               and waits < _rate_retries()):
            from agent_stack.gateways.model import resilience as _RES
            budget = (float(self._remaining()) - 60.0) if self.deadline else 0.0
            dec = _RES.decide(
                ev0, mode=_RES.MODE_DIRECT, attempt=waits,
                budget_s=budget, retry_wait_s=_rate_wait_s(ev0))
            if not dec.should_retry:
                break
            wait_s = dec.wait_s
            waits += 1
            self.log(f"  ⏳ 上游限流（{self.model}）：等 {wait_s:g}s 后用同一模型重试"
                     f"（{waits}/{_rate_retries()}，{dec.reason}），不切换供应商")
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
            ev0 = (_FAIL.classify(self.out)
                   if self.rc != 0 and _looks_like_upstream(self.out) else None)
            if self.rc == 0 and not self.garbage:
                break
            if self.garbage:
                self.log("  ! 模型输出不可用（整段音频标签或上游 canned 垃圾，没有任何产物），按坏回答处理")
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

        if (self.resume_id and not self.killed_by_us and self.rc != 0
                and _looks_like_resume_failure(self.out)):
            self._resume_fallback()

        self._rate_retry()
        self.upstreamish = bool(self.rc != 0 and _looks_like_upstream(self.out))
        self.external_busy = self._external_busy()
        self._maybe_failover()
        self.resumed = bool(self.resume_id)
        if self.rc != 0 and self.model and self.llm is not None \
                and not self.killed_by_us:
            if _looks_like_upstream(self.out) and not self.external_busy:
                self._report(self.model, "gateway", self.out[:200])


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


def _final_session_id(prep: _InnerPrep, attempt: _AttemptLoop, out: str,
                      log: Callable[[str], None],
                      ) -> tuple[str, SessionResult | None]:
    envelope = prep.envelope
    sid = ""
    if prep.manifest_local and envelope.meta.get("session_id"):
        sid = str(envelope.meta["session_id"])
    if prep.session or prep.sandbox:
        deadline = time.monotonic() + 2.0 if prep.sandbox else 0.0
        while True:
            if prep.manifest_local:
                break
            sid = (attempt.resume_id
                   if prep.sandbox and attempt.resumed
                   and session_exists(attempt.resume_id)
                   else latest_session_id(attempt.t_start, str(prep.cwd)))
            if sid or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if not sid:
            from agent_stack.core import execution as _exec
            sid = _exec.session_id_from_output(
                out, str(prep.manifest.get("session_id_regex") or ""))
        if not sid and prep.manifest_local and attempt.resumed:
            sid = attempt.resume_id
        if prep.sandbox and not sid and not prep.manifest_local:
            detail = (out or "").strip()[-300:]
            error = ("沙箱会话已执行但未持久化 session id（拒绝冒充成功）"
                     + (f"：{detail}" if detail else ""))
            _, error, _guard_error, _hits = _apply_output_guardrail(
                1, error, "", role=prep.role,
                modes=prep.guard_modes, log=log)
            if _hits:
                error = f"{error}；{_guard_error}"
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
    env, runner_env = _build_session_env(
        role=role, topic_k=prep.topic_k, skey=prep.skey, session=session,
        manifest_local=prep.manifest_local, manifest=prep.manifest,
        sandbox=prep.sandbox, log=log)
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
    attempt = _AttemptLoop(prep=prep, lease=lease, executor=executor, log=log)
    try:
        attempt.run(timeout=timeout, difficulty=difficulty)
        return _finalize_inner(prep, lease, attempt, log)
    except Exception as exc:  # noqa: BLE001
        return SessionResult(rc=1, out=f"{type(exc).__name__}: {exc}",
                             model=attempt.model, session_id=attempt.resume_id,
                             elapsed=round(time.time() - prep.t_start, 1),
                             error=f"{type(exc).__name__}: {exc}")
    finally:
        _cleanup_session(role, llm, lease.hold_key, stop_hb)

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
