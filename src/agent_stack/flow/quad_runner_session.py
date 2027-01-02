"""Quad runner 会话/交接/外部驱动与隔离合并辅助（从 quad_runner.py 拆出）。

函数内对 quad_runner 自身编排函数/常量的调用统一经 QuadContext hooks._QR
解析，保证原模块 re-export 与测试 monkeypatch（patch.object(QR, ...)）语义不变。
本文件由 quad_runner.py 原样搬出（逻辑未改）。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from agent_stack.contracts import FlowAction
from agent_stack.contracts.unit import QuadUnit
from agent_stack.flow import quad_delegation as QDL
from agent_stack.ports import gitcmd as GITCMD
from agent_stack.flow.quad_context import (  # noqa: F401  再导出：既有引用面不变
    QuadBudgetExceeded,
    QuadContext,
    QuadInfra,
    QuadPauseRequested,
    _apply_stage_escalation,
    _ensure_running,
    _extract_usage,
    _metered,
    _record_usage,
    _reserve_call,
    _settle_reservation,
)
from agent_stack.flow.quad_human_text import _human_text  # noqa: F401  再导出：既有引用面不变（F1 拆分 2）
from agent_stack.flow.quad_plan_views import _node_dir, _write_json  # noqa: F401  再导出：既有引用面不变（拆分 3）
from agent_stack.flow.quad_delegation_flow import (
    _build_delegation_specs, _check_delegation_budget,
    _check_delegation_replacements, _collect_delegation_requests,
    _commit_delegation_wave, _delegation_wave_payload,
    _flatten_delegation_children, _record_delegation_created,
    _recover_delegation_wait, _reject_dynamic_delegation,
)
from agent_stack.flow.quad_checker_material import _context_text  # noqa: F401  再导出：既有引用面不变（拆分 5）



def _ensure_worktree(ctx: QuadContext, u: QuadUnit) -> Path:
    """返回整个项目唯一的隔离工作区，并把戳盖到当前 Unit 上。

    Quad 不再给每个 Unit 开 worktree：一个 Topic 一个工作区。所有 Unit
    的 `worktree` 字段都指向同一个路径；这样探索阶段看到的文件，执行阶段
    和父级整合都能直接看到，不再需要跨树同步。
    """
    from agent_stack.flow import workspace as WS
    _ensure_running(ctx, u)
    try:
        ws = WS.ensure_project_workspace(ctx.topic)
    except Exception as exc:
        raise QuadInfra(f"项目工作区创建失败：{type(exc).__name__}: {exc}") from exc
    if str(u.worktree or "") != str(ws):
        u = ctx.store.update(u.unit_id, expected_rev=u.rev, worktree=str(ws))
        _ensure_running(ctx, u)
    return ws




def _session_key(ctx: QuadContext, u: QuadUnit, role: str,
                 task_id: str = "") -> tuple[str, str]:
    """逻辑会话槽：同一 (unit, role, task) 跨 epoch 复用同一条会话。

    历史实现把 `e{epoch}` 编进键里：Unit 每次被打回/定向重开 epoch 就 +1，
    下一个 epoch 必然换成新槽、开新会话，再把约束/背景重新灌进 prompt，
    表面像"同一位 agent 连续在干"，实际旧会话的上下文永远接不上。
    会话延续只认"是不是同一份工作"；只有 handoff（同会话压缩多次）
    或显式 fresh 策略才允许换人。epoch 仍要用于 attempt fence，但不参与
    会话槽身份。
    """
    task_suffix = f":task:{task_id}" if task_id else ""
    return ctx.topic, f"{ctx.root_id}:{u.unit_id}:{role}{task_suffix}"




def _legacy_session_candidate(rows: dict, prefix: str, want: str):
    best = None
    for key, hist in rows.items():
        key = str(key)
        if not key.startswith(prefix):
            continue
        head, sep, tail = key[len(prefix):].partition(":")
        if not sep or not head.isdigit() or tail != want:
            continue
        items = [x for x in (hist or [])
                 if isinstance(x, dict) and str(x.get("id") or "")]
        if not items:
            continue
        last = items[-1]
        at = str(last.get("at") or "")
        epoch = int(head)
        if best is None or epoch > best[0] or (epoch == best[0] and at > best[1]):
            best = (epoch, at, str(last.get("id") or ""),
                    str(last.get("model") or ""), key)
    return best




def _adopt_legacy_session(store, topic: str, session: tuple[str, str], *,
                          root_id: str, unit_id: str, role: str,
                          task_id: str = "") -> None:
    """把旧版带 epoch 的会话槽迁到无 epoch 槽（只迁同 unit/role/task 的最近一条）。

    升级后第一次跑旧项目时新槽还是空的：不能直接开新会话，否则旧项目
    也失去上下文。找到 `root:unit:eN:role[:task:id]` 里最近一次记录，
    把它的 session id 记入新槽（note=adopted-legacy），后续照常 resume。
    只在真实会话存储上做（测试的假 store 没有 load/record 时跳过）。
    """
    if not (hasattr(store, "load") and hasattr(store, "record")):
        return
    try:
        if store.get(*session):
            return
        rows = (store.load(topic) or {}).get("sessions") or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（读失败按没有旧槽处理，新会话照常开）
        return
    if not isinstance(rows, dict):
        return
    suffix = f":task:{task_id}" if task_id else ""
    prefix = f"{root_id}:{unit_id}:e"
    want = f"{role}{suffix}"
    best = _legacy_session_candidate(rows, prefix, want)
    if best is None:
        return
    _best_epoch, _best_at, best_id, best_model, best_key = best
    if best_id and best_key != session[1]:
        try:
            store.record(topic, session[1], best_id, best_model,
                         note="adopted-legacy")
        except Exception:  # noqa: BLE001  # noqa: swallow（迁移失败退化为新会话，不阻断执行）
            pass




def _session_store(ctx: QuadContext):
    from agent_stack.ports import session as PSESSION
    return PSESSION.SessionStore(ctx.topics.root)




def _usage_baseline(ctx: QuadContext, u: QuadUnit, sid: str) -> tuple[int, int]:
    if not sid:
        return 0, 0
    from agent_stack.ports import session as PSESSION
    cur = PSESSION.usage(sid)
    prev = (ctx.store.load(u.unit_id).session_usage or {}).get(sid) or {}
    return (max(int(cur[0]), int(prev.get("input_tokens") or 0)),
            max(int(cur[1]), int(prev.get("output_tokens") or 0)))




def _record_session_usage(ctx: QuadContext, u: QuadUnit, sid: str,
                          result, baseline: tuple[int, int],
                          reservation: dict | None = None) -> None:
    from agent_stack.ports import session as PSESSION
    fresh = ctx.store.load(u.unit_id)
    records = dict(fresh.session_usage or {})
    prev = records.get(sid) or {}
    cur = PSESSION.usage(sid) if sid else (0, 0)
    result_in = int(getattr(result, "input_tokens", 0) or 0)
    result_out = int(getattr(result, "output_tokens", 0) or 0)
    total_in = max(int(cur[0]), result_in, int(prev.get("input_tokens") or baseline[0]))
    total_out = max(int(cur[1]), result_out, int(prev.get("output_tokens") or baseline[1]))
    if sid:
        total = ctx.store.record_session_usage(
            u.unit_id, sid, input_tokens=total_in, output_tokens=total_out)
        total_in = int(total["input_tokens"])
        total_out = int(total["output_tokens"])
    _tin, _tout, extra_calls, _found = _extract_usage(result)
    _record_usage(ctx, u,
                  tokens_in=max(0, total_in - baseline[0]),
                  tokens_out=max(0, total_out - baseline[1]),
                  active_s=float(getattr(result, "elapsed", 0.0) or 0.0),
                  reservation=reservation, extra_calls=extra_calls,
                  raise_on_exceed=False)




def _handoff_count(store, topic: str, key: str) -> int:
    try:
        history = store.history(topic, key)
    except Exception as exc:
        raise QuadInfra(f"交接历史读失败，拒绝继续：{type(exc).__name__}: {exc}") from exc
    return sum(1 for row in history if isinstance(row, dict)
               and row.get("note") == "handoff")




def _set_handoff(ctx: QuadContext, u: QuadUnit, status: str, **fields) -> QuadUnit:
    fresh = ctx.store.load(u.unit_id)
    journal = dict(fresh.context_handoff or {})
    journal.update({"status": status, **fields})
    out = ctx.store.update(u.unit_id, expected_rev=fresh.rev, context_handoff=journal)
    ctx.store.append_event(u.unit_id, {"event": "unit.handoff", "status": status,
                                       "old_sid": journal.get("old_sid", ""),
                                       "seq": journal.get("seq", 0)})
    return out




def _handoff_precheck(ctx: QuadContext, u: QuadUnit, store, session):
    from agent_stack import limits as LIMITS
    old_sid = store.get(*session)
    count = _handoff_count(store, *session)
    cap = max(0, int(LIMITS.get("flow.max_handoffs", 3) or 0))
    if count >= cap:
        raise QuadBudgetExceeded(f"context_handoffs={count}/{cap}")
    journal = dict(ctx.store.load(u.unit_id).context_handoff or {})
    status = str(journal.get("status") or "")
    if status == "rotating" and journal.get("old_sid") == old_sid:
        raise QuadInfra("交接轮换结果不确定，拒绝重复开工（需人工恢复）")
    if status == "done" and journal.get("old_sid") == old_sid:
        raise QuadInfra("交接账本已完成但会话槽未更新，拒绝重复开工")
    recover = (journal.get("old_sid") == old_sid
               and status in {"claimed", "summarizing", "saved"})
    return old_sid, journal, status, recover




def _handoff_summarize(ctx: QuadContext, u: QuadUnit, *, role: str,
                       old_sid: str, task_id: str, seq: int, base: Path,
                       spec: dict, cwd: Path, budget, store, session,
                       model: str, toolsets: str | None, sandbox: bool):
    from agent_stack.agents import handoff as HF
    _set_handoff(ctx, u, "summarizing", old_sid=old_sid, seq=seq,
                 task_id=task_id, epoch=u.epoch)

    def _resume(sid: str, summary_prompt: str, timeout: int):
        _ensure_running(ctx, u)
        baseline = _usage_baseline(ctx, u, sid)
        reservation = _reserve_call(
            ctx, ctx.store.load(ctx.root_id), "handoff-summary")
        result = None
        started = time.monotonic()
        try:
            result = ctx.session(
                role, summary_prompt, cwd, timeout=min(int(timeout), ctx.session_timeout_s),
                session=session, store=store, sandbox=sandbox,
                fresh=False, toolsets=toolsets, model=model)
        finally:
            if result is not None:
                _record_session_usage(ctx, u, sid, result, baseline,
                                      reservation=reservation)
            else:
                _settle_reservation(
                    ctx, u, reservation,
                    active_s=time.monotonic() - started)
        rc = int(result[0]) if isinstance(result, tuple) else int(getattr(result, "rc", 1))
        if rc != 0:
            return None
        return str(result[1]) if isinstance(result, tuple) else str(getattr(result, "out", "") or "")

    class _SummaryLLM:
        def complete_json(self, summary_prompt: str, **kw):
            _ensure_running(ctx, u)
            reservation = _reserve_call(
                ctx, ctx.store.load(ctx.root_id), "handoff-summary")
            started = time.monotonic()
            meter: dict = {}
            result = None
            try:
                with _metered() as meter:
                    result = ctx.llm(summary_prompt, **kw)
                return result
            finally:
                _settle_reservation(
                    ctx, u, reservation,
                    active_s=time.monotonic() - started,
                    meter=meter, result=result)

    constraints = [f"只能改：{', '.join(spec.get('write_set') or []) or '（未指定）'}",
                   _context_text(u)]
    human = _human_text(ctx, "execute")
    if human:
        constraints.append("人工指令：" + human)
    log = lambda message: ctx.store.append_event(
        u.unit_id, {"event": "unit.handoff.note", "note": str(message)[:240]})
    pkg = HF.summarize(
        role=role, task_id=task_id, topic=ctx.topic, workstream=u.unit_id,
        session_id=old_sid, goal=str(spec.get("goal") or u.goal),
        constraints=constraints, write_set=list(spec.get("write_set") or []),
        verify_results={}, verify_commands=list(spec.get("verify_commands") or []),
        cwd=cwd, seq=seq, reason="context", tokens_used=budget.input_tokens,
        window=budget.window, llm=_SummaryLLM(), resume=_resume, log=log)
    HF.save(pkg, base=base)
    _set_handoff(ctx, u, "saved", old_sid=old_sid, seq=seq,
                 task_id=task_id, epoch=u.epoch)
    return pkg




def _handoff_session(ctx: QuadContext, u: QuadUnit, role: str,
                     cwd: Path, model: str, task: dict | None,
                     toolsets: str | None, budget):
    from agent_stack.agents import handoff as HF

    store = ctx.hooks.resolve("_session_store")(ctx)
    session = _session_key(ctx, u, role, str((task or {}).get("id") or ""))
    old_sid, journal, status, recover = _handoff_precheck(ctx, u, store, session)
    base = _node_dir(ctx, u.unit_id) / "handoffs"
    if recover:
        seq = int(journal.get("seq") or 0)
        task_id = str(journal.get("task_id") or "")
    else:
        task_id = f"{u.unit_id}-e{u.epoch}-{role}"
        seq = HF.next_seq(task_id, base=base)
        _set_handoff(ctx, u, "claimed", old_sid=old_sid, seq=seq,
                     task_id=task_id, epoch=u.epoch)
    pkg = HF.load(task_id, seq, base=base) if status == "saved" or recover else None
    sandbox = _sandbox_requested(role)
    if pkg is None:
        pkg = _handoff_summarize(
            ctx, u, role=role, old_sid=old_sid, task_id=task_id, seq=seq,
            base=base, spec=task or {}, cwd=cwd, budget=budget,
            store=store, session=session, model=model, toolsets=toolsets,
            sandbox=sandbox)
    _ensure_running(ctx, u)
    _set_handoff(ctx, u, "rotating", old_sid=old_sid, seq=seq,
                 task_id=task_id, epoch=u.epoch)
    reservation = _reserve_call(ctx, ctx.store.load(ctx.root_id),
                                "handoff-rotate")
    started = time.monotonic()
    try:
        result = HF.rotate(
            role=role, cwd=cwd, pkg=pkg, store=store,
            log=lambda message: ctx.store.append_event(
                u.unit_id, {"event": "unit.handoff.note", "note": str(message)[:240]}),
            timeout=ctx.session_timeout_s, session=session, toolsets=toolsets,
            model=model, sandbox=sandbox)
    except Exception:
        _settle_reservation(ctx, u, reservation,
                            active_s=time.monotonic() - started)
        raise
    _record_session_usage(ctx, u, str(getattr(result, "session_id", "") or ""),
                          result, (0, 0), reservation=reservation)
    _ensure_running(ctx, u)
    rc = int(result[0]) if isinstance(result, tuple) else int(getattr(result, "rc", 1))
    sid = str(getattr(result, "session_id", "") or "")
    if rc != 0 or not sid or store.get(*session) != sid:
        raise QuadInfra("交接轮换未确认成功（rc/session 槽不一致），拒绝重复开工")
    _set_handoff(ctx, u, "done", old_sid=old_sid, new_sid=sid, seq=seq,
                 task_id=task_id, epoch=u.epoch)
    return result




def _external_driver(role: str, agent: str = "") -> bool:
    """这个角色（或 Unit 指定 agent）是否由外部 agent / API 执行。

    壳里是 CLI（含默认 Hermes 与 manifest 本机 CLI）时返回 False：
    仍按本机会话处理（沙箱照套）。必须带 Unit 的 spec.agent 判定：
    只按角色判时，Unit 指定 http agent 却被套本机沙箱要求、或指定
    本机 CLI 却被当外部放行，两层结论互相矛盾。配置错误返回
    False，真正的报错留给会话层。
    """
    try:
        from agent_stack.agents import shell as SHELL
        return SHELL.resolve(role, agent=agent).external
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏档由会话层 fail-closed 报出，这里只决定沙箱）
        return False




def _sandbox_requested(role: str = "") -> bool:
    """本机会话是否**要求**隔离。外部驱动由对方运行时负责，本机不套。

    注意这里返回的是"意图"（CLI 会话 = True），不是"平台能不能"：
    无 bwrap 的平台由 `agents/session.py` 按 `core/sandbox_policy` 统一降级，
    避免同一件事在 flow 与 agents 两层各判一次、说出不同的话。
    """
    return not (role and _external_driver(role))




def _orca_binding_raw() -> dict:
    """读 `agent.execution` 原始绑定（含 agent/worktree/command 等驱动选项）。"""
    try:
        from agent_stack.runtime import capability_host as CH
        raw = (CH.load_bindings().get("agent.execution") or {})
        return dict(raw) if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001  # noqa: swallow（配置坏由 execution_binding 报 fail-closed）
        return {}




def _orca_dispatch_config(raw: dict) -> tuple[str, dict]:
    """从 Orca 绑定配置/环境变量解析出 (agent, driver opts)。"""
    probe = raw.get("probe") if isinstance(raw.get("probe"), dict) else {}
    agent = str(os.environ.get("AGENT_STACK_ORCA_AGENT")
                or raw.get("agent") or "").strip()
    worktree = str(os.environ.get("AGENT_STACK_ORCA_WORKTREE")
                   or raw.get("worktree") or "current").strip()
    command = str(raw.get("command") or probe.get("command")
                  or os.environ.get("ORCA_CLI_COMMAND") or "").strip()
    handle = str(os.environ.get("ORCA_TERMINAL_HANDLE")
                 or raw.get("terminal_handle") or "").strip()
    opts: dict = {"worktree": worktree or "current", "agent": agent,
                  "terminal_handle": handle}
    if command:
        import shlex
        parts = shlex.split(command)
        opts["command"] = parts if len(parts) > 1 else (parts[0] if parts else "")
    return agent, opts




def _orca_wait_worker(ctx: QuadContext, u: QuadUnit, driver, root: Path,
                      res: dict, *, role: str, attempt_no: int, wave: int,
                      cwd: Path) -> str:
    """等待 Orca worker 完成并把证据事件记入 store；返回输出文本。"""
    from agent_stack.flow import orca_bridge as OB
    link = res.get("link") or {}
    ctx.store.append_event(u.unit_id, {
        "event": "unit.orca.dispatched", "role": role,
        "key": str(res.get("key") or ""),
        "run_id": str(link.get("run_id") or ""),
        "task_id": str(link.get("task_id") or ""),
        "dispatch_id": str(link.get("dispatch_id") or ""),
        "evidence_only": True})
    timeout_s = min(float(getattr(ctx, "session_timeout_s", 600) or 600),
                    600.0)
    poll_s = float(os.environ.get("AGENT_STACK_ORCA_POLL_S") or 1.0)
    raw_root = getattr(getattr(ctx, "store", None), "root", None)
    topics_root = raw_root if isinstance(raw_root, (str, Path)) else None
    waited = OB.wait_for_done(
        driver, root, key=str(res.get("key") or ""), topic_id=ctx.topic,
        unit_id=u.unit_id, attempt_no=attempt_no, wave=wave,
        run_id=str(link.get("run_id") or ""), cwd=cwd,
        timeout_s=timeout_s, poll_s=poll_s, topics_root=topics_root)
    if not waited.get("ok"):
        raise QuadInfra(f"Orca worker 未完成：{waited.get('error')}")
    ev = waited.get("event") or {}
    outcome = str(ev.get("outcome") or "").lower()
    ctx.store.append_event(u.unit_id, {
        "event": "unit.orca.worker_done", "role": role,
        "outcome": outcome, "evidence_only": True,
        "counts_as_delivery": False,
        "dispatch_id": str(ev.get("dispatch_id") or ""),
        "files": list(ev.get("files") or [])[:20]})
    if outcome != "succeeded":
        raise QuadInfra(
            f"Orca worker outcome={outcome or 'unknown'}："
            f"{(waited.get('output') or '')[:200]}")
    return str(waited.get("output") or "")




def _maybe_orca_dispatch(ctx: QuadContext, u: QuadUnit, role: str, prompt: str,
                         cwd: Path, model: str = "",
                         task: dict | None = None) -> tuple[str, str] | None:
    """能力绑定 `agent.execution=external` 时经 Orca 桥派 worker（默认关闭）。

    默认无 `config/capabilities.json` → 内置 shell，直接返回 None 走原会话。
    外部执行只把 worker_done 当证据：返回输出后仍由 `_run_shared_task`
    跑 verify_commands / 提交 / 检查，不直接判 Unit 完成。
    """
    from agent_stack.flow import orca_bridge as OB
    spec = u.spec or {}
    trust = "untrusted" if spec.get("untrusted") else str(
        spec.get("trust") or "")
    binding = OB.execution_binding(trust=trust)
    kind = str(binding.get("kind") or "")
    if kind == "unavailable":
        raise QuadInfra(
            "Orca 外部执行不可用（fail-closed）："
            f"{binding.get('reason') or 'unknown'}")
    if kind != "external":
        if binding.get("fallback"):
            ctx.store.append_event(u.unit_id, {
                "event": "unit.orca.fallback", "role": role,
                "provider": str(binding.get("provider") or ""),
                "reason": str(binding.get("reason") or "")[:200]})
        return None
    raw = _orca_binding_raw()
    agent, opts = _orca_dispatch_config(raw)
    from agent_stack.agents.drivers.orca import OrcaDriver
    driver = OrcaDriver("orca", opts)
    task_id = str((task or {}).get("id") or "")
    wave = int((task or {}).get("wave") or 0)
    attempt = int(getattr(u, "epoch", 1) or 1)
    root = OB.root_dir()
    res = OB.create_dispatch(
        driver, root, topic_id=ctx.topic, unit_id=u.unit_id,
        attempt_no=attempt, wave=wave, prompt=prompt, cwd=cwd, role=role,
        agent=agent, trust=trust,
        title=(f"{ctx.topic}/{u.unit_id}/{role}"
               f"{('/' + task_id) if task_id else ''}"))
    if not res.get("ok"):
        ctx.store.append_event(u.unit_id, {
            "event": "unit.orca.dispatch_failed", "role": role,
            "error": str(res.get("error") or "")[:300]})
        if str(binding.get("mode") or "") == "external_only":
            raise QuadInfra(
                f"Orca 派发失败（external_only）：{res.get('error')}")
        return None
    output = _orca_wait_worker(ctx, u, driver, root, res, role=role,
                               attempt_no=attempt, wave=wave, cwd=cwd)
    return (output, "")




def _accepts_param(fn, name: str) -> bool:
    """函数签名是否显式接收 name 或 **kwargs（兼容旧测试注入的会话/账本函数）。"""
    import inspect as _inspect
    try:
        params = _inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        v.kind == _inspect.Parameter.VAR_KEYWORD for v in params.values())




def _session_budget(fn, sid: str, ctx: QuadContext):
    if _accepts_param(fn, "topic"):
        return fn(sid, topic=ctx.topic, meter_root=ctx.topics.root)
    return fn(sid)




def _session_budget_handoff(ctx: QuadContext, u: QuadUnit, role: str,
                            cwd: Path, model: str, task: dict | None,
                            toolsets: str | None,
                            sid: str) -> tuple[str, str] | None:
    """已有会话预算耗尽时转 handoff；未触发返回 None。"""
    from agent_stack.agents import context as CTX
    budget = _session_budget(CTX.tracker().budget, sid, ctx)
    if not budget.should_handoff:
        return None
    result = _handoff_session(ctx, u, role, cwd, model,
                              task, toolsets, budget)
    if isinstance(result, tuple):
        return str(result[1]), ""
    return (str(getattr(result, "out", "") or ""),
            str(getattr(result, "model", "") or ""))




def _session_kwargs(ctx: QuadContext, u: QuadUnit, role: str, *,
                    fresh: bool, session: tuple, store, toolsets: str | None,
                    model: str, extra_read_only: tuple[Path, ...],
                    external: bool) -> dict:
    kw = {"timeout": ctx.session_timeout_s, "fresh": fresh,
          "session": session, "store": store, "sandbox": not external}
    if fresh:
        kw["fresh_note"] = f"{role}-fresh"
    if toolsets is not None:
        kw["toolsets"] = toolsets
    if model:
        kw["model"] = model
    unit_agent = str((u.spec or {}).get("agent") or "")
    if unit_agent and _accepts_param(ctx.session, "agent"):
        kw["agent"] = unit_agent
    if extra_read_only and _accepts_param(ctx.session, "extra_read_only"):
        kw["extra_read_only"] = tuple(extra_read_only)
    return kw




def _settle_session_result(ctx: QuadContext, u: QuadUnit, sid: str,
                           baseline: tuple, result, reservation, started: float
                           ) -> None:
    if result is not None:
        result_sid = str(getattr(result, "session_id", "") or sid)
        _record_session_usage(ctx, u, result_sid, result,
                              baseline if result_sid == sid else (0, 0),
                              reservation=reservation)
    else:
        _settle_reservation(ctx, u, reservation,
                            active_s=time.monotonic() - started)




def _session_outcome(result) -> tuple[int, str]:
    if isinstance(result, tuple):
        return int(result[0]), str(result[1])
    return (int(getattr(result, "rc", 0) or 0),
            str(getattr(result, "out", "") or ""))




def _record_agent_questions(ctx: QuadContext, u: QuadUnit, role: str,
                            task: dict | None, out: str) -> None:
    """agent 输出 QUESTION: → decision gate（提问协议主路径）。

    此前提示词教写 QUESTION:、agents.base 解析进 questions、然后
    全仓无人消费，提问被静默吞掉。现在每条问题建 question gate
    （镜像 needs-human、dedupe 防重复），unit 在推进安全点停等
    裁决，裁决答案经 decision_answers 回注下一拍 prompt。
    建 gate 失败只留痕不阻断会话结果（产物判定仍走既有闸门）。
    """
    try:
        from agent_stack.agents.base import parse_output
        _done, blocked, _reason, questions = parse_output(out or "")
    except Exception:  # noqa: swallow（解析失败不阻断会话收尾）
        return
    if blocked or not questions:
        return
    from agent_stack.flow import decision_gate as DG
    for question in questions[:2]:
        try:
            created = DG.gate_from_question(
                question, topic=ctx.topic, unit_id=u.unit_id,
                task_id=str((task or {}).get("id") or ""),
                asked_by=role)
            gate = created.get("gate") or {}
            ctx.store.append_event(u.unit_id, {
                "event": "unit.question.gate_created",
                "gate_id": gate.get("gate_id", ""),
                "question": question[:300], "asked_by": role,
                "result": created.get("result", "")})
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（建 gate 失败留痕，不吞产物）
            ctx.store.append_event(u.unit_id, {
                "event": "unit.question.gate_failed",
                "question": question[:300],
                "why": f"{type(exc).__name__}: {exc}"[:240]})


def _record_session_capabilities(ctx: QuadContext, u: QuadUnit, role: str,
                                 toolsets: str | None, external: bool) -> None:
    """每 Unit 每角色首跑留一条能力事件：明确 web/search 是否可用（审计可见）。"""
    try:
        from agent_stack.core import capabilities as CAP
        events = _node_dir(ctx, u.unit_id) / "events.jsonl"
        if events.exists():
            for line in events.read_text(encoding="utf-8",
                                         errors="replace").splitlines():
                if ('"unit.session.capabilities"' in line
                        and f'"role": "{role}"' in line):
                    return
        profile = CAP.session_capabilities(role, toolsets)
        profile.update({"event": "unit.session.capabilities",
                        "external_driver": bool(external),
                        "agent": str((u.spec or {}).get("agent") or "default")})
        ctx.store.append_event(u.unit_id, profile)
    except Exception:  # noqa: BLE001 # noqa: swallow（能力审计失败不影响会话）
        pass


def _save_timeout_checkpoint(ctx: QuadContext, u: QuadUnit,
                            task: dict | None, cwd: Path, *,
                            rc: int | str = 0, out: str = "",
                            error: str = "") -> dict | None:
    from agent_stack.flow import worktree_checkpoint as WCP
    task_id = str((task or {}).get("id") or "")
    try:
        saved = WCP.maybe_save_timeout_checkpoint(
            cwd, ctx.topic, u.unit_id, task_id, rc=rc, output=out,
            error=error, task=task)
        if isinstance(saved, dict) and saved.get("saved"):
            ctx.store.append_event(u.unit_id, {
                "event": "unit.task.timeout_checkpoint_saved",
                "task_id": task_id, "ref": saved.get("ref"),
                "files": len(saved.get("files") or []),
                "bytes": saved.get("bytes")})
        return saved
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（检查点失败只留痕，原始会话异常仍由调用方抛出）
        try:
            ctx.store.append_event(u.unit_id, {
                "event": "unit.task.timeout_checkpoint_failed",
                "task_id": task_id,
                "why": f"{type(exc).__name__}: {exc}"[:240]})
        except Exception:  # noqa: BLE001  # noqa: swallow（事件落库失败不改变原始异常）
            pass
        return {"saved": False, "error": str(exc)}


LONG_SESSION_TIMEOUT_S = 1800
HEAVY_TOOLSET_TOKENS = {"code_execution", "delegation"}
TIMEOUT_CONVERGENCE_MARKER = "[TIMEOUT_CONVERGENCE]"


def _is_shared_project_cwd(ctx: QuadContext, u: QuadUnit, cwd: Path) -> bool:
    """cwd 是否为 Topic 唯一共享工作区（隔离 worktree 在其目录之外）。"""
    raw = str(getattr(u, "worktree", "") or "").strip()
    if not raw:
        topics = getattr(ctx, "topics", None)
        try:
            raw = (str(topics.dir(ctx.topic) / "workspace")
                   if topics is not None else "")
        except Exception:  # noqa: BLE001  # noqa: swallow（topics 不可用时无法定位共享根，保守跳过恢复）
            raw = ""
    if not raw:
        return False
    try:
        cwd_resolved = Path(cwd).resolve()
        root = Path(raw).resolve()
    except OSError:  # noqa: swallow（路径无法规范化时不做写集恢复）
        return False
    return cwd_resolved == root or str(cwd_resolved).startswith(
        str(root) + os.sep)


def _append_checkpoint_event(ctx: QuadContext, unit_id: str, task_id: str,
                             event: str, **fields) -> None:
    try:
        ctx.store.append_event(
            unit_id, {"event": event, "task_id": task_id, **fields})
    except Exception:  # noqa: BLE001  # noqa: swallow（恢复事件落库失败不阻断会话主路径）
        pass


def _checkpoint_resume_prompt(ctx: QuadContext, u: QuadUnit,
                              task: dict | None, cwd: Path) -> str:
    """共享工作区重试前写集内恢复超时检查点，并返回续做摘要；失败只留事件。"""
    if not isinstance(task, dict):
        return ""
    task_id = str(task.get("id") or "")
    if not task_id or not _is_shared_project_cwd(ctx, u, cwd):
        return ""
    from agent_stack.flow import worktree_checkpoint as WCP
    try:
        level = int(task.get("attempt_level") or 1)
    except (TypeError, ValueError):  # noqa: swallow（attempt_level 非数字时按首轮处理）
        level = 1
    try:
        result = WCP.restore_task_checkpoint(
            cwd, ctx.topic, u.unit_id, task_id,
            write_set=task.get("write_set") or [], attempt_level=level)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（检查点恢复异常只记事件，原始会话仍继续）
        _append_checkpoint_event(
            ctx, u.unit_id, task_id,
            "unit.task.checkpoint_restore_failed",
            why=f"{type(exc).__name__}: {exc}"[:240])
        return ""
    if not isinstance(result, dict) or not result.get("restored"):
        return ""
    _append_checkpoint_event(
        ctx, u.unit_id, task_id, "unit.task.checkpoint_restored",
        files=len(result.get("restored_files") or []),
        mount_count=result.get("mount_count"))
    return WCP.build_resume_prompt("", result)


def _timeout_convergence_note(role: str, timeout_s, toolsets: str | None,
                              task: dict | None) -> str:
    """执行角色在长超时或重型工具集会话前得到确定性的落盘提醒。"""
    if str(role or "") != "executor":
        return ""
    try:
        timeout = float(timeout_s or 0)
    except (TypeError, ValueError):  # noqa: swallow（超时值非法时不触发长会话提醒）
        timeout = 0.0
    difficulty = str((task or {}).get("difficulty") or "").lower()
    tokens = {str(t).strip().lower()
              for t in str(toolsets or "").split(",") if str(t).strip()}
    heavy_toolset = ("heavy" in tokens
                     or HEAVY_TOOLSET_TOKENS <= tokens)
    if (timeout < LONG_SESSION_TIMEOUT_S and difficulty != "heavy"
            and not heavy_toolset):
        return ""
    return (
        f"{TIMEOUT_CONVERGENCE_MARKER} 本轮可能在超时前被中断："
        "请边做边把已完成改动落盘（保存文件或提交），并在输出末尾用一行"
        "“当前进度/未完成项”总结；不要等到最后才写盘，避免超时丢失工作树。"
    )


def _run_session(ctx: QuadContext, u: QuadUnit, role: str, prompt: str, cwd: Path,
                 model: str = "", *, fresh: bool = False,
                 toolsets: str | None = None,
                 task: dict | None = None,
                 extra_read_only: tuple[Path, ...] = (),
                 stage: str = "",
                 same_error_streak: int = 0) -> tuple[str, str]:
    from agent_stack.runtime import sandbox as SANDBOX
    from agent_stack.core import sandbox_policy as SPOLICY
    _ensure_running(ctx, u)
    if stage:
        escalation = _apply_stage_escalation(
            ctx, stage, same_error_streak, unit_id=u.unit_id, dynamic=True)
        if escalation.get("model"):
            model = str(escalation["model"])
    try:
        from agent_stack.flow import field_guide as FG
        ws = str(getattr(u, "worktree", "") or "").strip() \
            or str(ctx.topics.dir(ctx.topic) / "workspace")
        snippet = FG.for_unit(ctx.topics.dir(ctx.topic), ws, limit=1200)
        if snippet and snippet not in str(prompt):
            prompt = (str(prompt) + "\n\n" + snippet) if prompt else snippet
    except Exception:  # noqa: BLE001  # noqa: swallow（Field Guide 注入失败不阻断会话）
        pass
    orca_result = _maybe_orca_dispatch(ctx, u, role, prompt, cwd, model, task)
    if orca_result is not None:
        return orca_result
    external = _external_driver(
        role, str((u.spec or {}).get("agent") or ""))
    required = False if external else SPOLICY.decision()[1]
    if required:
        try:
            SANDBOX.require_quad_sandbox()
        except SANDBOX.SandboxUnavailable as exc:
            raise QuadInfra(f"Quad 沙箱不可用：{exc}") from exc
    _record_session_capabilities(ctx, u, role, toolsets, external)
    store = ctx.hooks.resolve("_session_store")(ctx)
    task_id = str((task or {}).get("id") or "")
    session = _session_key(ctx, u, role, task_id)
    if not fresh:
        _adopt_legacy_session(store, ctx.topic, session,
                              root_id=ctx.root_id, unit_id=u.unit_id,
                              role=role, task_id=task_id)
    sid = "" if fresh else store.get(*session)
    if not fresh and sid:
        handoff = _session_budget_handoff(ctx, u, role, cwd, model,
                                          task, toolsets, sid)
        if handoff is not None:
            return handoff
    baseline = _usage_baseline(ctx, u, sid)
    reservation = _reserve_call(ctx, u=ctx.store.load(ctx.root_id), role=role)
    result = None
    started = time.monotonic()
    resume_note = _checkpoint_resume_prompt(ctx, u, task, cwd)
    if resume_note:
        prompt = f"{prompt}\n\n{resume_note}" if prompt else resume_note
    convergence_note = _timeout_convergence_note(
        role, getattr(ctx, "session_timeout_s", 0), toolsets, task)
    if convergence_note and TIMEOUT_CONVERGENCE_MARKER not in str(prompt):
        prompt = f"{prompt}\n\n{convergence_note}" if prompt else convergence_note
    try:
        kw = _session_kwargs(ctx, u, role, fresh=fresh, session=session,
                             store=store, toolsets=toolsets, model=model,
                             extra_read_only=extra_read_only,
                             external=external)
        result = ctx.session(role, prompt, cwd, **kw)
    except Exception as exc:
        _save_timeout_checkpoint(
            ctx, u, task, cwd, error=f"{type(exc).__name__}: {exc}")
        raise QuadInfra(f"{role} 会话没跑成：{type(exc).__name__}: {exc}") from exc
    finally:
        _settle_session_result(ctx, u, sid, baseline, result,
                               reservation, started)
    _ensure_running(ctx, u)
    rc, out = _session_outcome(result)
    if rc != 0:
        _save_timeout_checkpoint(ctx, u, task, cwd, rc=rc, out=out)
        raise QuadInfra(f"{role} 会话 rc={rc}：{out[:200]}")
    _record_agent_questions(ctx, u, role, task, out)
    return out, str(getattr(result, "model", "") or "")




def _rollback_shared_verify(ctx: QuadContext, u: QuadUnit, task: dict,
                            wt: Path, base_ref: str) -> list[str]:
    from agent_stack.flow import workspace as WS
    # 共享回退路径没有隔离分支可丢弃：验红改动必须回滚，不能先提交
    # 进共享主线再等返工，兄弟 task 会依赖已知坏代码。
    # changed_files 统一走 workspace 的 porcelain 解析（含重命名两端与
    # 含空格路径），不能手切 line[3:]，否则漏回滚或传错路径变成静默脏树。
    try:
        changed = WS.changed_files(wt)
    except Exception as exc:  # noqa: BLE001（读不出工作区状态不能放行脏改动）
        raise QuadInfra(f"{task['id']} 验收失败后无法读取工作区状态：{exc}")
    ok_reset, why = WS.restore_paths(
        wt, list(task.get("write_set") or []) + changed, base_ref)
    if not ok_reset:
        raise QuadInfra(
            f"{task['id']} 验收失败后项目工作区无法安全复位：{why[:160]}")
    ctx.store.append_event(u.unit_id, {
        "event": "unit.task.shared_verify_rolled_back",
        "task_id": task["id"], "changed": changed[:12]})
    return changed




def _reverify_merged(ctx: QuadContext, u: QuadUnit, wt: Path,
                     result: dict, pre_head: str) -> dict:
    """合并后在新主线上复验：隔离树验绿，组合后未必仍绿。

    复验失败则把主线退回合并前 HEAD（合并提交是控制面刚做的，退回
    不丢任何已验收工作），task 标 verify 失败走返工。
    """
    commands = list(result.get("verify_commands") or [])
    if not commands or result.get("no_change"):
        return result
    from agent_stack.flow import workspace as WS
    ok, detail = WS.verify({"verify_commands": commands}, wt)
    if ok:
        result["merge_reverify"] = "passed"
        return result
    if pre_head:
        GITCMD.run(["reset", "--hard", pre_head], cwd=str(wt),
                  capture_output=True)
    result.update({"committed": False, "merged": False, "verify_ok": False,
                   "merge_reverify": "failed",
                   "verify": f"merge reverify failed, mainline rolled back: {detail[:400]}"})
    ctx.store.append_event(u.unit_id, {
        "event": "unit.task.merge_reverify_failed",
        "task_id": result.get("task_id")})
    return result




def _merge_isolated_result(ctx: QuadContext, u: QuadUnit, wt: Path,
                           result: dict) -> dict:
    """把隔离 task 分支合回主线；冲突交单元内汇总 Agent 解决。"""
    from agent_stack.flow import workspace as WS
    branch = str(result.get("branch") or "")
    if not branch:
        return result
    path = str(result.get("worktree_path") or "")
    if not result.get("verify_ok") and not result.get("no_change"):
        # 验绿才合入：失败改动留在隔离分支的证据里，不污染共享主线，
        # 兄弟 task 不会依赖坏代码。返工会话带着 verify 反馈重新实现。
        WS.remove_isolated_tree(wt, path, branch)
        result["committed"] = False
        result["merged"] = False
        result["verify"] = (
            "verify failed before merge; isolated change discarded: "
            + str(result.get("verify") or "")[:500])
        ctx.store.append_event(u.unit_id, {
            "event": "unit.task.merge_withheld_verify_failed",
            "task_id": result.get("task_id")})
        return result
    msg = f"pipe: merge {u.unit_id}/{result.get('task_id')}"
    pre = GITCMD.run(["rev-parse", "HEAD"], cwd=str(wt),
                    capture_output=True, text=True)
    pre_head = (pre.stdout or "").strip()
    merged = WS.merge_isolated_branch(wt, branch, msg)
    if merged.get("status") == "merged":
        result["changed_files"] = list(dict.fromkeys(
            [*(result.get("changed_files") or []), *(merged.get("changed") or [])]))
        result["merged"] = True
        WS.remove_isolated_tree(wt, path, branch)
        return _reverify_merged(ctx, u, wt, result, pre_head)
    if merged.get("status") == "conflict":
        # 真撞车：保留冲突标记，交给单元内汇总 Agent（assembler）解决。
        left = WS.merge_isolated_branch(wt, branch, msg, leave_conflicts=True)
        conflicts = list(left.get("conflicts") or merged.get("conflicts") or [])
        prompt = (
            f"单元 {u.unit_id} 的并行 task {result.get('task_id')} 合并回主线时发生冲突。\n"
            f"冲突文件：{conflicts}\n"
            "请读取冲突标记（<<<<<<< / ======= / >>>>>>>），综合两边意图解决冲突，"
            "保留双方有效改动，解决后输出 DONE。只处理冲突文件，不要引入无关改动。\n"
            f"目标：{u.goal}")
        try:
            out, model = ctx.hooks.resolve("_run_session")(ctx, ctx.store.load(u.unit_id), "assembler",
                                      prompt, wt, u.session_affinity, fresh=True)
            _ = out
            done, detail, changed = WS.finish_conflict_resolution(
                wt, message=msg, base_head=pre_head)
            if done:
                result["changed_files"] = list(dict.fromkeys(
                    [*(result.get("changed_files") or []), *changed]))
                result["conflict_resolved"] = True
                result["merged"] = True
                if model:
                    result["merge_model"] = model
                ctx.store.append_event(u.unit_id, {
                    "event": "unit.task.merge_conflict_resolved",
                    "task_id": result.get("task_id"), "conflicts": conflicts[:12]})
                WS.remove_isolated_tree(wt, path, branch)
                return _reverify_merged(ctx, u, wt, result, pre_head)
            detail = detail or "冲突未解决"
        except (QuadPauseRequested, QuadBudgetExceeded):
            WS.abort_conflict_merge(wt)
            WS.remove_isolated_tree(wt, path, branch)
            raise
        except Exception as exc:  # noqa: BLE001（解决会话失败：abort 合并并标失败，不静默丢改动）
            detail = f"{type(exc).__name__}: {exc}"
        WS.abort_conflict_merge(wt)
        WS.remove_isolated_tree(wt, path, branch)
        result["committed"] = False
        result["verify_ok"] = False
        result["verify"] = f"merge conflict unresolved: {detail[:240]}"
        ctx.store.append_event(u.unit_id, {
            "event": "unit.task.merge_failed",
            "task_id": result.get("task_id"), "conflicts": conflicts[:12],
            "why": detail[:240]})
        return result
    WS.remove_isolated_tree(wt, path, branch)
    result["committed"] = False
    result["verify_ok"] = False
    result["verify"] = f"merge failed: {merged.get('detail', '')[:240]}"
    return result




def _discard_uncommitted(ctx: QuadContext, u: QuadUnit, wt: Path,
                         base_ref: str, paths: list[str],
                         task_id: str, why: str) -> None:
    """会话被暂停/异常中断时，只把本 task 的写集路径退回基线。

    并行写场景下不能 `git reset --hard`：别的 task 可能有未提交改动。
    清理失败只留痕，不掩盖原始异常；后续提交/终审会 fail-closed。
    """
    from agent_stack.flow import workspace as WS
    ok, detail = WS.restore_paths(wt, paths, base_ref)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.task.discarded" if ok else "unit.task.discard_failed",
        "task_id": task_id, "why": why[:240],
        "detail": (detail or "")[:240] if not ok else ""})




def _maybe_dynamic_delegation(ctx: QuadContext, u: QuadUnit, role: str,
                              tasks: list[dict], runs: dict) -> tuple[str, str] | None:
    """执行期动态委派：树从真实发现中生长，不必只在执行前猜测。"""
    if role != "executor":
        return None
    requests, problems = _collect_delegation_requests(
        ctx, tasks, runs, str(u.goal or ""))
    if not requests and not problems:
        return None
    node = _node_dir(ctx, u.unit_id)
    fresh = ctx.store.load(u.unit_id)
    children = _flatten_delegation_children(requests)
    waves = _check_delegation_budget(ctx, fresh, children, problems)
    _check_delegation_replacements(ctx, fresh, children, problems)
    # 跨 task 合并后仍要检查重叠/写集冲突，单个请求合法不保证整波合法。
    if children and not problems:
        problems.extend(QDL.validate_children(children, parent_goal=fresh.goal))
    if problems:
        return _reject_dynamic_delegation(ctx, fresh, node, requests, problems)
    recovered = _recover_delegation_wait(ctx, fresh, requests)
    if recovered is not None:
        return FlowAction.ADVANCE.value, recovered
    wave = waves + 1
    brief = ctx.hooks.resolve("_parent_brief")(ctx, fresh)
    specs = _build_delegation_specs(fresh, requests, children, wave, brief, ctx=ctx)
    _write_json(node / "delegations" / f"wave-{wave}.json",
                _delegation_wave_payload(wave, requests, specs))
    fresh, made = _commit_delegation_wave(ctx, fresh, specs, requests, wave)
    _record_delegation_created(ctx, fresh, node, requests, wave, made)
    return FlowAction.ADVANCE.value, (
        f"动态委派第 {wave} 波：等待 {len(made)} 个子 Unit，父级随后恢复整合")
