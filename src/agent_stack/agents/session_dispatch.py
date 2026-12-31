#!/usr/bin/env python3
"""session_dispatch —— 会话的外部后端分发、失败分类/限流预算、多路供应与准入。

本模块由 ``session.py`` 按职责迁出（2026-12-29）：

  * 外部/壳内 agent 驱动路径：历史会话包装、请求构造、执行、转录与计量；
  * 输出不可用/上游失败/限流/续跑失败的措辞分类与重试预算；
  * 多路并发供应池（reserve/execute/report/pin）与全局会话槽准入。

设计约束
--------
* 不顶层 import ``session``：``session.py`` 会在导入期反向 import 本模块，
  顶层互引会形成循环。所有留在 ``session.py`` 的状态（``_log``、
  ``USAGE_SINK``、``_run_inner``、端口名字等）都经模块级延迟代理 ``_S``
  在**调用时**解析，因此测试 ``monkeypatch`` / flow 注入仍然作用在
  ``agent_stack.agents.session`` 模块属性上。
* 同块内的辅助函数彼此直接调用（与迁出前同一模块的全局查找一致）。
* 行为与迁出前逐字节等价：只移动与改查找路径，不改分支、默认值、日志文案。
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from agent_stack.runtime import shutdown as SHUTDOWN


_SESSION_MODULE = None


def _bind_session_module(module) -> None:
    """由 ``session.py`` 在导入末尾登记自身模块对象（不反向 import）。"""
    global _SESSION_MODULE
    _SESSION_MODULE = module


class _LazySession:
    """运行时解析 ``agent_stack.agents.session`` 的属性代理。

    不缓存模块对象以外的任何东西；每次取属性都读到 session 模块的最新
    值（含 monkeypatch.setattr / patch.object 与 flow 的延迟注入）。
    """

    __slots__ = ()

    def __getattr__(self, name: str):
        if _SESSION_MODULE is None:
            raise AttributeError(name)
        return getattr(_SESSION_MODULE, name)


_S = _LazySession()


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
    st = store or _S.SessionStore(_S.topics_root())
    inc = _driver_incarnation(st, session, topic_k, skey, fresh, log)
    native_resume = "" if _S.is_local_handle(resume_id) else str(resume_id or "")
    history_key = f"inc:{topic_k}:{skey}:{inc}" if inc else ""
    req = RunRequest(role=role, prompt=prompt, cwd=cwd, timeout=timeout,
                     model=model, resume=native_resume,
                     topic=topic_k, key=skey, difficulty=difficulty,
                     toolsets=toolsets or "", history_key=history_key)
    modes = _S._guardrail_modes(log)
    input_hits = _S._input_prescreen(prompt, log) if "input" in modes else []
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
        _S._transcribe(root=(getattr(store, "root", None) or _S.topics_root()),
                    role=role, driver=driver.name, topic=topic_k, key=skey,
                    prompt=prompt, out="", rc=1, model=model,
                    elapsed=elapsed, error=error, cwd=cwd,
                    meta={**shell_meta,
                          "driver_error": type(exc).__name__}, log=log)
        return _S.SessionResult(rc=1, error=error, elapsed=elapsed)


def _driver_record_session(store, topic_k: str, skey: str, sid: str,
                           res_model: str, model: str, *, fresh: bool,
                           fresh_note: str, resume_id: str,
                           log: Callable[[str], None]) -> None:
    try:
        (store or _S.SessionStore(_S.topics_root())).record(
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
            meter_root=(getattr(store, "root", None) or _S.topics_root()),
            context_tokens=ctx_tok, compressions_delta=comp_delta,
            comp_known=comp_known, output_tokens=int(output_tokens or 0))
    except Exception:  # noqa: swallow（计量旁路失败不阻断会话结果）
        pass


def _driver_usage_sink(role: str, cwd: Path, res, model: str) -> None:
    if _S.USAGE_SINK is None:
        return
    try:
        _S.USAGE_SINK(role=role, cwd=str(cwd), tin=int(res.input_tokens),
                   tout=int(res.output_tokens), model=str(res.model or model))
    except Exception:  # noqa: BLE001  # noqa: swallow（用量桥坏了不炸会话主链路）
        pass


def _driver_guard(res, role: str, modes: set[str],
                  log: Callable[[str], None]):
    # output 护栏在落转录/回调用方**之前**判：tripwire 时本轮判失败，
    # 输出与对话先脱敏再往下走，密钥原文不进转录、不回上层。
    rc, out, error, guard_hits = _S._apply_output_guardrail(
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
                   elapsed: float) -> _S.SessionResult:
    return _S.SessionResult(rc=rc, out=out, model=res.model or model,
                         session_id=sid, resumed=resumed,
                         input_tokens=res.input_tokens,
                         output_tokens=res.output_tokens, elapsed=elapsed,
                         error=error, stopped=res.stopped)


def _open_driver_live(live, driver, model: str, resume_id: str,
                      started: float) -> tuple:
    """发 session.start 并起会话级看门狗；返回 (live_stop, live_thread, slive)。"""
    live_stop = None
    live_thread = None
    slive = None
    if live is not None:
        live.emit("session.start", session_id=str(resume_id or ""),
                  model=str(model or ""), agent=str(getattr(driver, "name", "") or ""),
                  driver=str(getattr(driver, "name", "") or ""),
                  resumed=bool(resume_id))
        from agent_stack.store import session_live as slive
        live_stop = threading.Event()
        live_thread = slive.start_watchdog(live, live_stop, started)
    return live_stop, live_thread, slive


def _settle_driver_result(res, *, driver, role: str, prompt: str, cwd: Path,
                          store, topic_k: str, skey: str, session,
                          model: str, fresh: bool, fresh_note: str,
                          resume_id: str, shell_meta: dict, label: str,
                          started: float, inc, modes, input_hits,
                          log: Callable[[str], None]
                          ) -> tuple[_S.SessionResult, str, int, float, str]:
    """guard 后的记账/转录/计量/收尾；返回 (final, sid, rc, elapsed, error)。"""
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
    _S._transcribe(root=(getattr(store, "root", None) or _S.topics_root()),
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
    final = _driver_result(res, model=model, sid=sid, resumed=resumed,
                           rc=rc, out=out, error=error, elapsed=elapsed)
    return final, sid, rc, elapsed, error


def _cleanup_driver_live(live, slive, live_ended: bool,
                         started: float) -> None:
    """意外异常绕过正常收口分支时也不能在账本里留「运行中」残影。"""
    if live is None or slive is None:
        return
    if not live_ended:
        live.emit("session.end", rc=1,
                  elapsed=round(time.time() - started, 1),
                  error="unexpected exception before session end")
    slive.forget_emit(live.ledger_path, live.key)


def _run_via_driver(driver, *, role: str, prompt: str, cwd: Path,
                    timeout: int, difficulty: str, session, store,
                    model: str, log: Callable[[str], None], fresh: bool,
                    fresh_note: str, resume_id: str, topic_k: str, skey: str,
                    sandbox: bool, toolsets: str,
                    shell_meta: dict | None = None) -> _S.SessionResult:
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
    live = _live_driver_writer(store, topic_k, skey, role)
    live_stop, live_thread, slive = _open_driver_live(
        live, driver, model, resume_id, started)

    def _stop_live_watch() -> None:
        nonlocal live_thread
        if live_stop is not None:
            live_stop.set()
        if live_thread is not None:
            if live_thread.is_alive():
                live_thread.join(timeout=1.0)
            live_thread = None

    def _end_live(**fields) -> None:
        nonlocal live_ended
        _stop_live_watch()
        if live is not None:
            live.emit("session.end", **fields)
            live_ended = True
            if slive is not None:
                slive.forget_emit(live.ledger_path, live.key)

    live_ended = False
    try:
        try:
            res = _driver_run(run_driver, driver, req, role=role, prompt=prompt,
                              topic_k=topic_k, skey=skey, model=model, cwd=cwd,
                              started=started, store=store, shell_meta=shell_meta,
                              log=log)
        except Exception as exc:  # noqa: BLE001
            _end_live(rc=1,
                      elapsed=round(time.time() - started, 1),
                      session_id=str(resume_id or ""),
                      error=f"{type(exc).__name__}: {exc}"[:200])
            raise
        if isinstance(res, _S.SessionResult):
            _end_live(rc=int(res.rc),
                      elapsed=float(res.elapsed or round(time.time() - started, 1)),
                      session_id=str(res.session_id or ""),
                      stopped=bool(getattr(res, "stopped", False)),
                      error=str(res.error or "")[:200],
                      model=str(res.model or model or ""))
            return res
        final, sid, rc, elapsed, error = _settle_driver_result(
            res, driver=driver, role=role, prompt=prompt, cwd=cwd,
            store=store, topic_k=topic_k, skey=skey, session=session,
            model=model, fresh=fresh, fresh_note=fresh_note,
            resume_id=resume_id, shell_meta=shell_meta, label=label,
            started=started, inc=inc, modes=modes, input_hits=input_hits,
            log=log)
        _end_live(rc=int(rc), elapsed=elapsed,
                  session_id=sid or "", stopped=False,
                  error=str(error or "")[:200],
                  model=str(res.model or model or ""))
        return final
    finally:
        _stop_live_watch()
        _cleanup_driver_live(live, slive, live_ended, started)



def _live_driver_writer(store, topic_k: str, skey: str, role: str):
    """外部驱动（HTTP/信箱/API 壳）的实时状态写端；路径非绝对则跳过。"""
    try:
        from agent_stack.store import session_live as SLIVE
        root = Path(getattr(store, "root", None) or _S.topics_root()).expanduser()
    except Exception:  # noqa: BLE001  # noqa: swallow（路径不可得 = 不记实时状态，驱动照常）
        return None
    if not root.is_absolute() or not skey:
        return None
    token = uuid.uuid4().hex
    return SLIVE.LiveWriter(SLIVE.live_path(root, topic_k), key=skey,
                            token=token, role=role, topic=topic_k or "")


# ── 会话存储 / 用量计量 ─────────────────────────────────────
# _S.SessionStore / as_session_store / usage / default_dbs / latest_session_id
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
    # CLI（含默认 Hermes），仍需模型层。配置坏时交给 _S._run_inner 报真因。
    try:
        from agent_stack.agents import shell as SHELL
        decision = SHELL.resolve(role, agent=agent)
        manifest = (decision.meta or {}).get("manifest") or {}
        # 非 Hermes 本机 CLI 自带模型供给：不经过本机模型层租约，
        # 与外部驱动同口径（隔离仍由本机沙箱负责，见 _S._run_inner）。
        return decision.external or bool(
            manifest.get("argv_template") and not manifest.get("native"))
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏由 _S._run_inner fail-closed 报出，这里只决定要不要模型层）
        return True


def _supply_pool_ready(role: str, supply_key: str) -> bool | _S.SessionResult:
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
            return _S.SessionResult(
                rc=CAP.CAPACITY_DEFERRED_RC, deferred=True,
                error=(f"供应池暂缓（{pre.reason}{wait_note}）："
                       "不超发并发/节奏"))
        return True
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到池配置=退回旧路径）
        return False


def _acquire_global_slot(
        log_fn: Callable[[str], None] | None,
        ) -> tuple[_S.SessionResult | None, tuple[Any, bool]]:
    from agent_stack.runtime import capacity as CAP
    managed = False
    try:
        held = CAP.acquire_session_slot()
        managed = True
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（槽位管理器坏了不挡会话）
        log = log_fn or _S._log
        log(f"  ! 会话槽管理器不可用，按无限制继续：{type(exc).__name__}: {exc}")
        held = True      # 降级为"不受槽位管理"，不要误判成停止
    if not held:
        if not SHUTDOWN.requested() and CAP.api_pressure()[0] == "saturated":
            return _S.SessionResult(rc=CAP.CAPACITY_DEFERRED_RC, deferred=True,
                                 error="API 饱和：暂缓新会话"), (held, managed)
        return _S.SessionResult(rc=SHUTDOWN.STOPPED_RC, stopped=True,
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
            return "", _S.SessionResult(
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
        res = _S._run_inner(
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


def _pool_should_stop(res: _S.SessionResult, ev, tried: list[str], _SP) -> bool:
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
                     ) -> _S.SessionResult:
    # 多路并发供应：当轮失败（429/忙/静默/硬失败/垃圾回答）时**不交回上层
    # 等下一轮**，在剩余预算内立刻改派给池中另一路，最多 3 路；
    # 原路已由供应池软降权，稍后自动回轮转。启动前用 reserve() 原子占一个
    # 供应商在途位（受自适应并发/供应商节奏/设备容量约束），结束即释放；
    # 池满则暂缓（deferred）交回调度，不超发。未点名 agent + 开启池才生效。
    from dataclasses import replace as _dc_replace
    from agent_stack.agents import supply_pool as _SP
    started = time.time()
    tried: list[str] = []
    res: _S.SessionResult | None = None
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
    return _S._run_inner(
        role, prompt, cwd, timeout=timeout, difficulty=difficulty,
        session=session, store=store, inst=inst, model=model,
        toolsets=toolsets, fresh=fresh, fresh_note=fresh_note,
        log_fn=log_fn, sandbox=sandbox, agent=agent,
        role_prompt=role_prompt, extra_read_only=extra_read_only)
