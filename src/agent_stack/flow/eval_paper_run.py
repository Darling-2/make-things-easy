"""paper-2027 P1 评测器：Q1/S1 执行、run_one、矩阵驱动与 run CLI（自 scripts/eval_paper.py 拆出）。

行为与原脚本一致；公开/私有名字仍由 scripts/eval_paper.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_stack.flow.eval_paper_metrics import (
    ARMS,
    LivePreflightError,
    R0NotImplemented,
    RANK_FILE,
    REPO,
    RetiredArmError,
    SUBMITTER,
    TERMINAL_PHASES,
    _SELF,
)
from agent_stack.flow.eval_paper_runtime import (
    _R0_MSG,
    _RETIRED_MSG,
    _artifact_nonempty_verify,
    _budget_cap,
    _cwd_prefixes,
    _drive,
    _install_fake,
    _mark_rowid,
    _sha256_file,
    _submit,
    arm_intake_cutover,
    fake_scripts_for,
    harvest,
    stage_config,
)
from agent_stack.flow.eval_paper_preflight import (
    _gate_live_spec,
    live_preflight,
    require_live_preflight,
    resolve_task_budgets,
)



def run_env(tmp: Path, *, executor: str, repo_root: Path):
    """由 scripts/eval_paper.py 入口注入（组合根 wiring 只在入口层调用）。"""
    raise RuntimeError("run_env 未注入：请经 scripts/eval_paper.py 调用")


_Q1_FAKE_SESSION_TOKENS = (120, 40)
_Q1_FAKE_SESSION_ELAPSED_S = 0.05


def _quad_fake_context(store, topic_name: str, root_id: str, task: dict,
                       counters: dict):
    """确定性 fake QuadContext：fake llm 给单 executor 原子计划（真写
    artifacts、verify 命令真跑）、macro 不拆分、checker 恒 pass。

    隐藏验收（task.hidden_acceptance）**不**进入计划/prompt，只在推进
    结束后由评测器在工作区后置执行——与 quad_bench 同纪律。
    """
    from types import SimpleNamespace

    from agent_stack.flow.quad_runner import QuadContext
    arts = list(task.get("artifacts") or
                [{"path": "report.md",
                  "content": f"# {task.get('id', 'task')} 交付\n\n正文。\n"}])
    paths = [str(a.get("path") or f"artifact-{i}.txt")
             for i, a in enumerate(arts)]
    verifies = [str(v) for v in
                ((task.get("acceptance") or {}).get("verify_commands") or [])]
    if not verifies:
        # 无验收命令的题：兜底必须是**能失败**的产物存在检查——恒真
        # "true" 会被 C1 判无效命令打回，fake 全链假失败（minimal 题实测）。
        # 命令必须三平台可执行：Windows 没有 POSIX test(1)，用当前解释器。
        verifies = [_artifact_nonempty_verify(p) for p in paths]
    goal = str(task.get("goal") or "")

    def llm(prompt, **kw):
        counters["llm_calls"] = counters.get("llm_calls", 0) + 1
        kind = str(kw.get("kind") or "")
        if kind == "plan":
            return {"schema": "micro_plan_v2", "mode": "executing",
                    "parallel_enabled": False, "max_parallel": 1,
                    "tasks": [{"id": "build", "kind": "executor",
                               "purpose": "build", "goal": goal,
                               "deliverable": "、".join(paths),
                               "write_set": paths,
                               "verify_commands": verifies,
                               "depends_on": [], "parallel": False}]}
        if kind == "macro":
            return {"subdivide": False, "reason": "单原子任务无需细分",
                    "children": []}
        raise RuntimeError(f"Q1 fake 剧本没有 kind={kind!r} 的应答")

    def session(role, prompt, cwd, **kw):
        counters["sessions"] = counters.get("sessions", 0) + 1
        cwd = Path(cwd)
        if role == "executor":
            for a in arts:
                f = cwd / str(a["path"])
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(str(a.get("content") or ""), encoding="utf-8")
        elif role == "assembler":
            (cwd / "ASSEMBLY-REPORT.md").write_text(
                "# 汇总报告\n\n## 结论\nfake 汇总。\n\n## 交付物\n见 manifest。\n"
                "\n## 验证\n验收命令真跑。\n\n## 限制\nfake harness。\n",
                encoding="utf-8")
        elif role == "explorer":
            (cwd / "research.md").write_text("research\n", encoding="utf-8")
        else:
            raise RuntimeError(f"Q1 fake 剧本没有角色 {role!r} 的会话脚本")
        return SimpleNamespace(
            rc=0, out="Q1 fake 剧本：产物已写出\nDONE", model="fake-quad",
            input_tokens=_Q1_FAKE_SESSION_TOKENS[0],
            output_tokens=_Q1_FAKE_SESSION_TOKENS[1],
            elapsed=_Q1_FAKE_SESSION_ELAPSED_S,
            session_id=f"q1-fake-{counters['sessions']}")

    def checker(*a, **kw):
        counters["checker_calls"] = counters.get("checker_calls", 0) + 1
        return {"verdict": "pass", "confidence": 1.0,
                "evidence_coverage": 1.0,
                "reasons": ["Q1 fake 剧本：闸门复核通过"]}

    return QuadContext(topics=store, topic=topic_name, root_id=root_id,
                       llm=llm, session=session, checker=checker,
                       max_check_rounds=2, max_units=10, max_depth=2)


def _hidden_acceptance(task: dict, workspace: Path,
                       repo_root: Path | str | None = None) -> bool | None:
    """隐藏验收后置执行：task.hidden_acceptance 或仓库外私有 holdout 在
    任务工作区真跑；未配置返回 None（不冒充通过，passed 退回看终态）。"""
    from agent_stack.flow.benchmark_contracts import resolve_holdout_acceptance
    try:
        holdout = resolve_holdout_acceptance(task, repo_root=repo_root)
    except (FileNotFoundError, ValueError):
        return False
    cmds = holdout.get("commands") or []
    if not cmds:
        return None
    from agent_stack.ports import exec as PEXEC
    for cmd in cmds:
        proc = PEXEC.run(cmd, cwd=str(workspace), timeout=120, shell=True)
        if proc.returncode != 0:
            return False
    return True


def _q1_progress_cap(*, executor: str, cap, budget_wall, budget_tools,
                     tokens_now: int, tools_now: int, t0: float):
    if cap is not None and tokens_now >= cap:
        return True, f"token 预算帽触发（{tokens_now} ≥ {cap}）"
    if budget_wall and time.time() - t0 >= float(budget_wall):
        return True, f"wall 预算帽触发（≥{budget_wall}s）"
    if budget_tools and tools_now >= int(budget_tools):
        return True, f"tool_calls 预算帽触发（{tools_now} ≥ {budget_tools}）"
    return False, ""


def _q1_tool_calls(usage: dict, counters: dict, executor: str) -> int:
    if executor == "fake":
        return sum(int(counters.get(x) or 0) for x in
                   ("llm_calls", "sessions", "checker_calls"))
    return int(usage.get("calls") or 0)


def _run_quad_loop(store, topic_name: str, root_id: str, ctx, *,
                   executor: str, cap, budget_wall, budget_tools,
                   t0: float, max_steps: int, counters: dict):
    from agent_stack.flow import quad_runner
    steps = 0
    censored = False
    why = ""
    last_action, last_why = "", ""
    stall_steps = 0
    # fake 推进期钉死 API 压力：真实供给饱和是宿主状态，不该让确定性
    # harness 停 INIT/EXECUTING（session_budget 直读 api_pressure，
    # ambient 夹具覆盖不到）；live 保持真实准入。退出自动还原 reader。
    from contextlib import ExitStack
    with ExitStack() as _stack:
        if executor == "fake":
            # 先触发 gateways.model 的 reader 安装（import 副作用），
            # 否则推进中首次 import 会覆盖 fixture 钉死的 clear reader，
            # 还原的也会是错的 reader（顺序依赖实测）。
            import agent_stack.gateways.model  # noqa: F401
            from agent_stack.runtime.capacity import api_pressure_fixture
            _stack.enter_context(api_pressure_fixture())
        while steps < max_steps:
            if store.load(topic_name).phase in TERMINAL_PHASES:
                break
            if ctx.store.load(root_id).terminal:
                break
            phase_before = str(ctx.store.load(root_id).phase or "")
            last_action, last_why = quad_runner.step(
                topic_name, topics=store, ctx=ctx)
            steps += 1
            # 停滞必须可见：step 返回 STAY 且根相位没动 = 资源闸/暂停/
            # 无就绪 Unit。此前返回值被丢弃，宿主高压时 fake 根停 INIT
            # 静默烧满 80 步，账本只剩 failure_reason=phase=running。
            if (str(last_action) == "stay"
                    and str(ctx.store.load(root_id).phase or "")
                    == phase_before):
                stall_steps += 1
                if executor == "fake" and stall_steps >= 3:
                    why = (f"fake 推进停滞（根停 {phase_before}，"
                           f"step stay×{stall_steps}：{last_why}）")
                    break
                if executor != "fake":
                    # live 的 STAY 是合法等待（容量/暂停）：退避等下一拍，
                    # 不瞬间烧满步数；wall 帽在下方每轮照常执法。
                    time.sleep(2.0)
            else:
                stall_steps = 0
            usage = ctx.store.load(root_id).usage or {}
            tokens_now = (int(usage.get("tokens_in") or 0)
                          + int(usage.get("tokens_out") or 0))
            tools_now = _q1_tool_calls(usage, counters, executor)
            censored, why = _q1_progress_cap(
                executor=executor, cap=cap, budget_wall=budget_wall,
                budget_tools=budget_tools, tokens_now=tokens_now,
                tools_now=tools_now, t0=t0)
            if censored:
                break
    return steps, censored, why, last_action, last_why


def _q1_preflight_evidence(preflight: dict | None):
    if not preflight:
        return None
    return {"ok": True, "mode": "live",
            "models": preflight.get("models") or {},
            "backend": {r: (s or {}).get("backend")
                        for r, s in
                        (preflight.get("backend") or {}).items()},
            "supply_snapshot": preflight.get("supply_snapshot") or ""}


def _q1_model_label(ctx, root, executor: str) -> str:
    if executor == "fake":
        return "fake-quad"
    return (",".join(sorted({
        str(m) for m in [ctx.planner_model, *(root.producer_models or [])]
        if str(m or "").strip()})) or "unknown")


def _q1_failure_reason(passed: bool, why: str, root, topic,
                       last_action: str, last_why: str) -> str:
    if passed:
        return ""
    return (why or str(root.failure_reason or "")
            or (f"phase={topic.phase} "
                f"root_phase={root.phase} "
                f"last_step={last_action}: {last_why}"))


def _token_usage_known(executor: str, in_tok: int, out_tok: int,
                       usage: dict) -> bool:
    """计量是否可用于报告：fake 恒已知；live 有 token 或零调用也视为已知。"""
    return (executor == "fake"
            or in_tok + out_tok > 0
            or int(usage.get("calls") or 0) == 0)


def _first_pass(topic, root) -> bool:
    """closed 且 F1 轮数 <=1 算一次过。"""
    return (topic.phase == "closed"
            and int((root.rounds or {}).get("F1") or 0) <= 1)


def _budget_fields(cap, budget_wall, budget_tools) -> dict:
    """预算行：wall/tool 帽缺省为 None（不把 0 当帽）。"""
    return {
        "tokens": cap,
        "wall_s": float(budget_wall) if budget_wall else None,
        "tool_calls": int(budget_tools) if budget_tools else None,
    }


def _q1_build_row(*, task_id: str, k: int, run_id: str, run_ts: str,
                  sha: str, sha_post: str, executor: str, preflight,
                  in_tok: int, out_tok: int, usage: dict, cap,
                  budget_wall, budget_tools, topic, root, ctx, hidden,
                  steps: int, censored: bool, why: str, last_action: str,
                  last_why: str, t0: float, tool_calls: int) -> dict:
    passed = bool(hidden) if hidden is not None else (topic.phase == "closed")
    return {
        "run_id": run_id,
        "task": task_id, "arm": "Q1", "k": int(k),
        "run_ts": run_ts,
        "config_sha": sha, "config_sha_post": sha_post,
        "executor": executor, "mode": executor,
        "fake": executor == "fake",
        "capability_claim": False,
        "preflight": _q1_preflight_evidence(preflight),
        # live 有调用却零 token = usage 没回账，实测成本未知，
        # 报告层据此 withheld；fake 是确定性注入计量，恒已知。
        "token_usage_known": _token_usage_known(
            executor, in_tok, out_tok, usage),
        "topic": topic.name, "phase": str(topic.phase or ""),
        "outcome": str(getattr(topic, "terminal_outcome", "") or ""),
        "root_phase": str(root.phase or ""),
        "first_pass": _first_pass(topic, root),
        "passed": passed, "score": 1.0 if passed else 0.0,
        "hidden_acceptance_passed": hidden,
        "in_tok": in_tok, "out_tok": out_tok, "cache_read": 0,
        "tokens": in_tok + out_tok,
        "calls": int(usage.get("calls") or 0),
        "tool_calls": tool_calls,
        "call_fail_rate": 0.0,
        "duration_s": round(time.time() - t0, 3),
        "wall_s": round(time.time() - t0, 3),
        "active_s": round(float(usage.get("active_s") or 0), 3),
        "budget": _budget_fields(cap, budget_wall, budget_tools),
        # 解析后的实际帽（live 经 preflight 必为正数；fake 缺省时
        # 回落 staged limits 帽）——报告审计读这个，不读原始入参。
        "budget_tokens": cap,
        "censored": censored, "censor_why": why,
        "infra_events": 0, "steps": steps, "defects": [],
        "last_step_action": str(last_action or ""),
        "last_step_why": str(last_why or "")[:300],
        "model": _q1_model_label(ctx, root, executor),
        "usage_unknown": executor != "fake" and (in_tok + out_tok) == 0,
        "usage_source": "fake" if executor == "fake" else "control_plane_meter",
        "supply_snapshot": "fake" if executor == "fake" else sha,
        "failure_reason": _q1_failure_reason(
            passed, why, root, topic, last_action, last_why),
    }


def _run_one_quad(spec: dict, task: dict, *, executor: str,
                  budget_tokens, repo_root: Path, task_id: str,
                  k: int, log, preflight: dict | None = None) -> dict:
    """Q1 单 run：临时 store 提交 Quad topic → 推进 → 隐藏验收 → 账本行。

    同预算字段 budget{tokens, wall_s, tool_calls} 与实测 tokens/wall_s/
    tool_calls 同行入账（quad_bench 同口径）；wall/tool 帽由评测器在
    推进步边界执法（censored 如实入账），token 帽经 staged limits 进
    Topic 预算、由 Quad 硬预算闸执法。fake 行标注 mode=fake /
    capability_claim=false，不代表真实能力；live 行 capability_claim
    同样恒 false——同预算是跨臂属性，只能由报告层审计后判定，
    单行只带 preflight 证据与 token_usage_known 供报告层裁决。
    """
    from agent_stack.flow import intake, quad_runner
    tmp = Path(tempfile.mkdtemp(prefix=f"paper-eval-{task_id}-Q1-k{k}-"))
    resolved = resolve_task_budgets(
        task, budget_tokens=budget_tokens,
        budget_wall_s=spec.get("budget_wall_s"),
        budget_tool_calls=spec.get("budget_tool_calls"))
    budget_tokens = resolved["tokens"] or budget_tokens
    budget_wall = resolved["wall_s"]
    budget_tools = resolved["tool_calls"]
    with run_env(tmp, executor=executor, repo_root=repo_root) as home:
        cfg_dir = home / "config"
        sha, _ = stage_config(repo_root, cfg_dir, "Q1", budget_tokens,
                              offline=(executor == "fake"))
        t0 = time.time()
        store = _new_store(home / "topics")
        topic_name = f"paper-{task_id}-q1-k{k}".lower()
        ir = intake.submit(
            str(task.get("goal") or ""), origin="human",
            submitted_by=SUBMITTER, note=f"paper-eval:Q1:{task_id}",
            name=topic_name, store=store,
            delivery=(task.get("delivery") or None), log=log)
        topic_name = ir.topic.name
        if not ir.ok:
            raise RuntimeError(f"Q1 提交失败：{topic_name}")
        _write_setup_files(
            task, store.dir(topic_name) / "workspace",
            run_id=f"{task_id}-q1-k{k}")
        root_id = str(store.load(topic_name).unit_id or "")
        counters: dict = {}
        if executor == "fake":
            ctx = _quad_fake_context(store, topic_name, root_id, task,
                                     counters)
        else:
            ctx = quad_runner.default_context(topic_name, topics=store)
        cap = _budget_cap(budget_tokens, home)
        max_steps = int(spec.get("max_steps") or 80)
        steps, censored, why, last_action, last_why = _run_quad_loop(
            store, topic_name, root_id, ctx, executor=executor, cap=cap,
            budget_wall=budget_wall, budget_tools=budget_tools, t0=t0,
            max_steps=max_steps, counters=counters)
        topic = store.load(topic_name)
        root = ctx.store.load(root_id)
        usage = root.usage or {}
        workspace = store.dir(topic_name) / "workspace"
        hidden = _hidden_acceptance(task, workspace, repo_root)
        in_tok = int(usage.get("tokens_in") or 0)
        out_tok = int(usage.get("tokens_out") or 0)
        tool_calls = _q1_tool_calls(usage, counters, executor)
        passed = bool(hidden) if hidden is not None else (
            topic.phase == "closed")
        sha_post = _sha256_file(cfg_dir / RANK_FILE)
        row = _q1_build_row(
            task_id=task_id, k=k,
            run_id=(f"{task_id}-Q1-{k:02d}-"
                    f"{datetime.now().strftime('%Y%m%dT%H%M%S')}"),
            run_ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            sha=sha, sha_post=sha_post, executor=executor,
            preflight=preflight, in_tok=in_tok, out_tok=out_tok,
            usage=usage, cap=cap, budget_wall=budget_wall,
            budget_tools=budget_tools, topic=topic, root=root,
            ctx=ctx, hidden=hidden, steps=steps, censored=censored,
            why=why, last_action=last_action, last_why=last_why,
            t0=t0, tool_calls=tool_calls)
    if executor == "fake":
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print(f"  (paper-eval) Q1 live run HOME 保留在 {tmp}（排查用）",
              file=sys.stderr)
    return row


def _write_setup_files(task: dict, workspace: Path,
                       run_id: str = "") -> None:
    """任务初始文件落工作区（两臂同初始状态）；路径逃逸直接拒绝。"""
    workspace.mkdir(parents=True, exist_ok=True)
    setup_files = task.get("setup_files") or {}
    if task.get("memory_probe") or task.get("canary_probe"):
        from agent_stack.flow.benchmark_contracts import (
            inject_canary_setup, make_canary_token)
        token = make_canary_token(
            str(task.get("id") or ""), run_id or "run")
        setup_files = inject_canary_setup(setup_files, token)
    for rel, content in setup_files.items():
        target = (workspace / str(rel)).resolve()
        if not str(target).startswith(str(workspace.resolve())):
            raise ValueError(f"setup_files 路径逃逸工作区：{rel!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")


def _visible_verify(task: dict, workspace: Path) -> tuple[bool, str]:
    cmds = [str(v) for v in
            ((task.get("acceptance") or {}).get("verify_commands") or [])]
    if not cmds:
        return True, ""
    from agent_stack.ports import exec as PEXEC
    for cmd in cmds:
        proc = PEXEC.run(cmd, cwd=str(workspace), timeout=120, shell=True)
        if proc.returncode != 0:
            return False, (f"验收命令失败：{cmd}\n"
                           f"{(proc.stdout or '')[-500:]}{(proc.stderr or '')[-500:]}")
    return True, ""


def _single_budget_stop(cap, in_tok: int, out_tok: int, budget_wall,
                        t0: float, budget_tools, turns: int) -> str:
    if cap is not None and in_tok + out_tok >= cap:
        return f"token 预算帽触发（{in_tok + out_tok} ≥ {cap}）"
    if budget_wall and time.time() - t0 >= float(budget_wall):
        return f"wall 预算帽触发（≥{budget_wall}s）"
    if budget_tools and turns >= int(budget_tools):
        return f"tool_calls 预算帽触发（{turns} ≥ {budget_tools}）"
    return ""


def _single_prompt(goal: str, verifies: list, feedback: str) -> str:
    return (
        "你是单 lead agent，独立完成以下任务。你可以调查、改代码、"
        "跑测试、自检迭代；不要拆分给其他 agent。\n"
        f"目标：{goal}\n"
        + (f"可见验收命令：{verifies}\n" if verifies else "")
        + (f"上一轮验收反馈：\n{feedback}\n" if feedback else "")
        + "完成后输出结论、证据和 DONE。")


def _single_fake_turn(task: dict, task_id: str, workspace: Path) -> tuple:
    for a in (task.get("artifacts") or
              [{"path": "report.md",
                "content": f"# {task_id} 交付\n\n正文。\n"}]):
        f = workspace / str(a["path"])
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(str(a.get("content") or ""), encoding="utf-8")
    return (_Q1_FAKE_SESSION_TOKENS[0], _Q1_FAKE_SESSION_TOKENS[1],
            "S1 fake 剧本：产物已写出\nDONE")


def _single_live_turn(spec: dict, task_id: str, k: int, home: Path,
                      workspace: Path, prompt: str, turn: int,
                      budget_wall, t0: float, prev_cum: tuple) -> dict:
    from agent_stack.agents import session as SESS
    from agent_stack.ports import session as PSESSION
    remaining = (int(float(budget_wall) - (time.time() - t0))
                 if budget_wall else 900)
    result = SESS.run(
        "executor", prompt, workspace,
        timeout=max(30, min(900, remaining)),
        session=(f"paper-{task_id}-s1-k{k}", "single-lead"),
        store=PSESSION.SessionStore(home / "topics"),
        fresh=(turn == 1), sandbox=True,
        model=str(spec.get("model") or ""))
    cum = (int(getattr(result, "input_tokens", 0) or 0),
           int(getattr(result, "output_tokens", 0) or 0))
    # Hermes 用量是会话累计、外部驱动是单轮 delta：取
    # max(累计增量, 本轮值) 的保守口径并标注来源。
    in_delta = (max(cum[0] - prev_cum[0], 0)
                if cum[0] >= prev_cum[0] else cum[0])
    out_delta = (max(cum[1] - prev_cum[1], 0)
                 if cum[1] >= prev_cum[1] else cum[1])
    out_text = str(getattr(result, "out", "") or "")
    info = {
        "usage_unknown": cum == (0, 0), "in_delta": in_delta,
        "out_delta": out_delta,
        "prev_cum": (max(prev_cum[0], cum[0]), max(prev_cum[1], cum[1])),
        "model": str(getattr(result, "model", "") or ""),
        "out_text": out_text, "ok": True, "why": "",
    }
    if int(getattr(result, "rc", 0) or 0) != 0:
        info["ok"] = False
        info["why"] = f"session rc={result.rc}: {out_text[:200]}"
    return info


def _single_row(task_id: str, k: int, executor: str, sha: str,
                sha_post: str, cap, budget_wall, budget_tools,
                budget_tokens, hidden, passed: bool, turns: int,
                in_tok: int, out_tok: int, t0: float, censored: bool,
                why: str, model: str, usage_unknown: bool,
                feedback: str, preflight: dict | None = None) -> dict:
    return {
        "run_id": f"{task_id}-S1-{k:02d}-{datetime.now().strftime('%Y%m%dT%H%M%S')}",
        "task": task_id, "arm": "S1", "k": int(k),
        "run_ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "config_sha": sha, "config_sha_post": sha_post,
        "executor": executor, "mode": executor, "fake": executor == "fake",
        "capability_claim": False,  # 单行不自称：报告层 audit 单一判定
        "preflight": _q1_preflight_evidence(preflight),
        "topic": f"paper-{task_id}-s1-k{k}",
        "phase": "closed" if passed else "failed",
        "outcome": "completed" if passed else "failed",
        "root_phase": "", "first_pass": passed and turns <= 1,
        "passed": passed, "score": 1.0 if passed else 0.0,
        "hidden_acceptance_passed": hidden,
        "in_tok": in_tok, "out_tok": out_tok, "cache_read": 0,
        "tokens": in_tok + out_tok, "calls": turns,
        "tool_calls": turns, "call_fail_rate": 0.0,
        "duration_s": round(time.time() - t0, 3),
        "wall_s": round(time.time() - t0, 3), "active_s": 0.0,
        "budget": {"tokens": cap,
                   "wall_s": float(budget_wall) if budget_wall else None,
                   "tool_calls": int(budget_tools) if budget_tools else None},
        "budget_tokens": budget_tokens,
        "censored": censored, "censor_why": why,
        "infra_events": 0, "steps": turns, "defects": [],
        "model": model,
        "supply_snapshot": "fake" if executor == "fake" else sha,
        "usage_unknown": usage_unknown,
        "usage_source": "fake" if executor == "fake" else "session_meter",
        "failure_reason": ("" if passed else
                           why or feedback[:300] or "hidden_acceptance_failed"),
    }


def _single_execute_turn(*, executor: str, task: dict, task_id: str,
                         k: int, workspace: Path, spec: dict, home,
                         budget_wall, t0: float, prev_cum: tuple,
                         prompt: str, turn: int) -> dict:
    """执行 S1 一个会话轮次，归一化计量增量/输出/失败原因/usage 未知标记。"""
    if executor == "fake":
        in_delta, out_delta, out_text = _single_fake_turn(
            task, task_id, workspace)
        return {"in": in_delta, "out": out_delta, "out_text": out_text,
                "usage_unknown": False, "model": "", "ok": True,
                "why": "", "prev_cum": prev_cum}
    info = _single_live_turn(
        spec, task_id, k, home, workspace, prompt, turn,
        budget_wall, t0, prev_cum)
    return {
        "in": info["in_delta"], "out": info["out_delta"],
        "out_text": info["out_text"],
        "usage_unknown": info["usage_unknown"], "model": info["model"],
        "ok": info["ok"], "why": info["why"], "prev_cum": info["prev_cum"]}


def _single_advance_done(ok: bool, out_text: str, verifies: list,
                         done: bool) -> tuple[bool, bool]:
    """按验收结果与 DONE 文本推进 done 状态，返回 (done, 是否结束循环)。

    有验收命令时必须验收通过且输出含 DONE；无验收命令时，未通过也允许
    依据输出里的 DONE 结束（保留旧语义：done 可能在验收失败时被置真）。
    """
    if ok and "DONE" in out_text:
        return True, True
    if ok and not verifies:
        done = "DONE" in out_text
        if done:
            return done, True
    return done, False


def _run_one_single(spec: dict, task: dict, *, executor: str,
                    budget_tokens, repo_root: Path, task_id: str,
                    k: int, log, preflight: dict | None = None) -> dict:
    """S1 单 lead 臂：同一 session driver/供给/沙箱、同一总预算，
    一个 lead 会话循环（自跑可见验收、自检迭代），无分解无 checker。

    公平的定义是同总预算不是同调用数：Quad 把预算花在规划/审查，
    single 把同样的钱花在更长执行/自检——这正是要测的分配问题。
    token 由会话用量计量（累计值取增量），未知用量显式标注；
    超帽 censored 且按失败计。fake 只验 harness，capability_claim=false。
    """
    tmp = Path(tempfile.mkdtemp(prefix=f"paper-eval-{task_id}-S1-k{k}-"))
    # 与 Q1 同一预算解析（逐题优先、CLI 兜底）：此前 spec 里恒有
    # budget_wall_s=None 键，dict.get 缺省永远取不到 task 自带值，
    # S1 的 wall/tool 帽被静默丢弃——两臂执法不对称。
    resolved = resolve_task_budgets(
        task, budget_tokens=budget_tokens,
        budget_wall_s=spec.get("budget_wall_s"),
        budget_tool_calls=spec.get("budget_tool_calls"))
    budget_tokens = resolved["tokens"] or budget_tokens
    budget_wall = resolved["wall_s"]
    budget_tools = resolved["tool_calls"]
    with run_env(tmp, executor=executor, repo_root=repo_root) as home:
        cfg_dir = home / "config"
        sha, _ = stage_config(repo_root, cfg_dir, "S1", budget_tokens,
                              offline=(executor == "fake"))
        t0 = time.time()
        workspace = tmp / "workspace"
        _write_setup_files(
            task, workspace, run_id=f"{task_id}-s1-k{k}")
        goal = str(task.get("goal") or task.get("prompt") or "")
        verifies = [str(v) for v in
                    ((task.get("acceptance") or {}).get("verify_commands")
                     or [])]
        cap = _budget_cap(budget_tokens, home)
        max_turns = int(spec.get("max_turns") or 8)
        in_tok = out_tok = turns = 0
        prev_cum = (0, 0)
        censored = usage_unknown = done = False
        why = feedback = ""
        model = "fake-single" if executor == "fake" else "unknown"
        for turn in range(1, max_turns + 1):
            why_stop = _single_budget_stop(
                cap, in_tok, out_tok, budget_wall, t0, budget_tools, turns)
            if why_stop:
                censored, why = True, why_stop
                break
            prompt = _single_prompt(goal, verifies, feedback)
            turns += 1
            turn_info = _single_execute_turn(
                executor=executor, task=task, task_id=task_id, k=k,
                workspace=workspace, spec=spec, home=home,
                budget_wall=budget_wall, t0=t0, prev_cum=prev_cum,
                prompt=prompt, turn=turn)
            if turn_info["usage_unknown"]:
                usage_unknown = True
            in_tok += turn_info["in"]
            out_tok += turn_info["out"]
            prev_cum = turn_info["prev_cum"]
            if turn_info["model"]:
                model = turn_info["model"]
            out_text = turn_info["out_text"]
            if not turn_info["ok"]:
                why = turn_info["why"]
                break
            ok, feedback = _visible_verify(task, workspace)
            done, should_break = _single_advance_done(
                ok, out_text, verifies, done)
            if should_break:
                break
        hidden = _hidden_acceptance(task, workspace, repo_root)
        passed = bool(hidden) if hidden is not None else done
        if censored:
            passed = False
        sha_post = _sha256_file(cfg_dir / RANK_FILE)
        row = _single_row(task_id, k, executor, sha, sha_post, cap,
                          budget_wall, budget_tools,
                          cap if cap is not None else budget_tokens,
                          hidden, passed, turns, in_tok, out_tok, t0,
                          censored, why, model, usage_unknown, feedback,
                          preflight=preflight)
    if executor == "fake":
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print(f"  (paper-eval) S1 live run HOME 保留在 {tmp}（排查用）",
              file=sys.stderr)
    return row


# ── 单 run 全链 ───────────────────────────────────────────────

def _validate_run_spec(arm: str, executor: str) -> None:
    """进入隔离前校验臂/执行器；R0 与已退役经典臂显式拒绝（不烧资源）。"""
    if arm not in ARMS:
        raise ValueError(f"未知臂 {arm!r}（可选：{'/'.join(ARMS)}）")
    if arm in ("S0", "C0"):
        raise RetiredArmError(_RETIRED_MSG.format(arm=arm))
    if arm == "R0":
        raise R0NotImplemented(_R0_MSG)
    if executor not in ("fake", "live"):
        raise ValueError(f"未知执行器 {executor!r}（fake|live）")


def run_one(spec: dict) -> dict:
    """跑一个 run（task×arm×k 的一格）并返回收割行。

    spec：{task:{...}, arm, k, budget_tokens, executor, repo_root}。
    隔离：fresh HOME + staged config（供给池共享，臂 overlay 唯一差异）+
    limits/usage/config 模块锚重绑。fake 接管三个注入缝；live 用真供给。
    R0/已退役经典臂在进入隔离前就显式拒绝（不烧任何资源）。
    """
    task = dict(spec.get("task") or {})
    arm = str(spec.get("arm") or "")
    executor = str(spec.get("executor") or "fake")
    _validate_run_spec(arm, executor)
    budget_tokens = spec.get("budget_tokens")
    repo_root = Path(spec.get("repo_root") or REPO)
    task_id = str(task.get("id") or f"task-{int(time.time())}")
    k = int(spec.get("k") or 0)
    log = lambda m: print(m, file=sys.stderr)  # noqa: E731（收割日志走 stderr，stdout 只留 JSON 行）
    if arm in ("Q1", "S1"):
        # 两臂同过 live preflight 闸（同预算纪律不因臂而异）：真额度
        # 启动前强制就绪检查，缺项逐条点名 fail-closed，不烧额度。
        preflight = None
        if executor == "live":
            preflight = _gate_live_spec(spec, task, arm=arm,
                                        budget_tokens=budget_tokens)
        runner = _run_one_quad if arm == "Q1" else _run_one_single
        return runner(spec, task, executor=executor,
                      budget_tokens=budget_tokens,
                      repo_root=repo_root, task_id=task_id, k=k,
                      log=log, preflight=preflight)
    tmp = Path(tempfile.mkdtemp(prefix=f"paper-eval-{task_id}-{arm}-k{k}-"))
    with run_env(tmp, executor=executor, repo_root=repo_root) as home:
        cfg_dir = home / "config"
        sha, sha_post = stage_config(repo_root, cfg_dir, arm, budget_tokens,
                                     offline=(executor == "fake"))
        t0 = time.time()
        mark = _mark_rowid(home)
        topics_root = home / "topics"
        wt_root = Path(os.environ["AGENT_STACK_WORKTREES"])
        topic_name = f"paper-{task_id}-{arm.lower()}-k{k}".lower()
        store = _new_store(topics_root)
        cap = _budget_cap(budget_tokens, home)
        scripts = fake_scripts_for(task) if executor == "fake" else {}
        counters: dict = {}
        restore = None
        prefixes = _cwd_prefixes(topics_root, wt_root, topic_name)
        drive = {"steps": 0, "censored": False, "why": "未提交"}
        if executor == "fake":
            restore = _install_fake(scripts, home, counters)
        try:
            ir = _submit(store, task, arm, topic_name, log)
            topic_name = ir.topic.name
            if not ir.ok:
                raise RuntimeError(f"提交失败：{topic_name}")
            prefixes = _cwd_prefixes(topics_root, wt_root, topic_name)
            # fake 计量的 cwd 归因锚：指挥进程内直发的模型调用（planner/
            # 闸裁判）在真系统里记在会话库时挂的是调用方 cwd——剧本侧用题
            # 工作区充当，使收割的前缀归因覆盖全部 fake 行。
            counters["cwd_attribution"] = str(topics_root / topic_name
                                              / "workspace")
            if str(task.get("finding_id") or ""):
                store.set_phase(topic_name, "received",
                                finding_id=str(task["finding_id"]))
            from agent_stack.flow import runner as R
            ctx = R.Context(store=store, log=log,
                            limits={**dict(R.DEFAULTS), **dict(R.panel_limits())})
            drive = _drive(store, topic_name, ctx, home, prefixes, cap, mark,
                           max_steps=int(spec.get("max_steps") or 80), log=log)
            if drive["censored"]:
                # R6：触帽即终止（不再推进）；相位停在触发步，如实入账。
                pass
        finally:
            if restore is not None:
                gwm, saved_gw, sess = restore
                gwm.complete_json = saved_gw
                sess.set_runner(None)
                sess.set_llm(None)
        # config_sha_post：run 结束后重读 staged 供给表（R8.3 前后对照）。
        sha_post = _sha256_file(cfg_dir / RANK_FILE)
        row = harvest(store, topic_name, home, prefixes, mark, t0,
                      censored=drive["censored"], executor=executor, arm=arm,
                      task_id=task_id, k=k, config_sha=sha,
                      config_sha_post=sha_post, budget_tokens=budget_tokens)
    if executor == "fake":
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print(f"  (paper-eval) live run HOME 保留在 {tmp}（排查用）",
              file=sys.stderr)
    return row


def _new_store(topics_root: Path):
    from agent_stack.store.topic import TopicStore
    return TopicStore(topics_root)


# ── 全矩阵驱动（E2 扩展：断点续跑 + 失败隔离）─────────────────

def _run_one_subprocess(spec: dict) -> tuple[bool, dict | None, int]:
    """子进程跑一个 run（cmd_run / run_matrix 共用）。

    每 run 一个子进程：config 模块全局、hermes 子进程 env、供给层缓存
    全部天然归零（R6 一 run 一机会，不做重试）。失败隔离：rc!=0 时把
    子进程尾部日志打上 stderr 并返回 (False, None, rc)——不抛、不重试，
    调用方决定记缺继续还是停。
    """
    with tempfile.TemporaryDirectory(prefix="paper-spec-") as sd:
        sp = Path(sd) / "spec.json"
        sp.write_text(json.dumps(spec, ensure_ascii=False),
                      encoding="utf-8")
        # 层规 L1：执行走唯一端口（ExecPort）；run 的真额度时长可达小时级（预算帽内），timeout 显式放大。
        from agent_stack.ports import exec as PEXEC
        proc = PEXEC.run(
            [sys.executable, str(_SELF), "--_run-one", str(sp)],
            timeout=21600)
    if proc.returncode != 0:
        print(proc.stderr[-2000:], file=sys.stderr)
        return False, None, proc.returncode
    line = [ln for ln in proc.stdout.splitlines() if ln.strip()][-1]
    return True, json.loads(line), proc.returncode


def done_keys(out: str) -> set[tuple[str, str, int]]:
    """断点续跑的已完成格集合：既有 runs.jsonl 里的 (task, arm, k)。

    坏行 fail loud（宁可不续跑也不静默丢账）——runs.jsonl 是 append-only
    的账本，账读不通说明上一轮写坏了，必须人来处置。
    """
    p = Path(out).expanduser()
    if not p.exists():
        return set()
    keys: set[tuple[str, str, int]] = set()
    for ln in p.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        row = json.loads(ln)
        keys.add((str(row.get("task") or ""), str(row.get("arm") or ""),
                  int(row.get("k") or 0)))
    return keys


def _build_matrix_cells(tasks: list[dict], arms: list[str], k: int,
                        budget_tokens) -> list[tuple]:
    """构造笛卡尔积格子；ABBA 交错（同题两臂相邻、逐题翻转）防顺序漂移。"""
    cells = []
    for index, task in enumerate(tasks):
        tb = task.get("budget_tokens")
        cap = int(tb) if tb is not None else budget_tokens
        seq = list(arms) if index % 2 == 0 else list(reversed(arms))
        for i in range(1, max(1, int(k)) + 1):
            for arm in seq:
                cells.append((task, arm, i, cap))
    return cells


def _execute_matrix_cell(spec: dict, one_fn, log, task_id: str,
                         arm: str, i: int) -> tuple[bool, dict | None]:
    """执行单格并把异常/两种 one_fn 契约归一为 (ok, row)；崩格不抛。"""
    try:
        res = one_fn(spec)
        if isinstance(res, tuple):    # _run_one_subprocess 的 (ok, row, rc)
            return bool(res[0]), res[1]
        return res is not None, res  # 注入契约：返回 row 或 None
    except Exception as exc:  # noqa: BLE001（一格崩 = 隔离记缺，矩阵继续）
        log(f"  ! {task_id}/{arm}/k{i} 执行器异常："
            f"{type(exc).__name__}: {exc}")
        return False, None


def run_matrix(tasks: list[dict], arms: list[str], k: int, *,
               budget_tokens: int | None, executor: str, out: str,
               budget_wall_s=None, budget_tool_calls=None,
               max_steps: int = 80, one_fn=None, log=None,
               preflight_probes: dict | None = None) -> dict:
    """全矩阵驱动（R2×R3×R5 的 tasks×arms×k 笛卡尔积）。

    · 断点续跑：out 已有的 (task,arm,k) 格跳过——只补没跑过的格。
    · 失败隔离：每格独立执行（缺省子进程；one_fn 可注入供测试/进程内
      直跑），一格崩不炸矩阵，崩格记缺（R6：失败不重跑）。
    · 进度逐格到 stderr，结束打汇总（返回 dict 供 CLI 打印与测试断言）。
    · executor=live 时先整矩阵 preflight（不过一格不跑；Q1/S1
      单臂或双臂，每臂一份），结果嵌进对应臂每格 spec 供子进程
      校验，不逐格重复探活；供给快照/模型证据进 summary 预注册。
    """
    for arm in arms:
        arm_intake_cutover(arm)
    preflights: dict[str, dict] = {}
    if executor == "live":
        # live 只跑现役两臂 Q1/S1（单臂或双臂）：此前硬性要求恰好
        # ["Q1"]，与 pilot 恰好 Q1,S1 的要求互斥，一键 live pilot
        # 永远在第一格前被自己拒绝。S1 live 单格实现与单臂 live
        # 路径（run --arm S1）本就存在且同过 preflight 闸；usage
        # 未知由行标注 + 报告审计 withheld，不靠禁跑 S1 掩盖。
        if not arms or len(set(arms)) != len(arms) or \
                not set(arms) <= {"Q1", "S1"}:
            raise LivePreflightError(
                f"live pilot 只跑现役臂 Q1/S1（单臂或双臂），"
                f"arms={arms} 拒绝启动")
        for arm in arms:
            preflights[arm] = require_live_preflight(
                tasks, arm=arm, executor="live",
                budget_tokens=budget_tokens,
                budget_wall_s=budget_wall_s,
                budget_tool_calls=budget_tool_calls,
                probes=preflight_probes)
    if one_fn is None:
        one_fn = _run_one_subprocess
    if log is None:
        log = lambda m: print(m, file=sys.stderr)  # noqa: E731（进度走 stderr）
    done = done_keys(out)
    # ABBA 交错：同题两臂相邻、顺序逐题翻转，防供给漂移/时段效应
    # 系统性偏向先跑的臂（此前 tasks×arms×k 顺序全臂跑完才换臂）。
    cells = _build_matrix_cells(tasks, arms, k, budget_tokens)
    total = len(cells)
    n_done = sum(1 for t, a, i, _c in cells
                 if (str(t.get("id") or ""), a, i) in done)
    log(f"paper-eval run-matrix：tasks={len(tasks)} arms={'+'.join(arms)} "
        f"k={k} executor={executor} 共 {total} 格（断点续跑：{n_done} 格"
        f"已完成将跳过）→ {Path(out).expanduser()}")
    n_ran = n_skip = n_fail = 0
    for idx, (task, arm, i, cap) in enumerate(cells, 1):
        task_id = str(task.get("id") or "")
        if (task_id, arm, i) in done:
            n_skip += 1
            log(f"[{idx}/{total}] {task_id}/{arm}/k{i} ↷ 已完成（断点续跑跳过）")
            continue
        spec = {"task": task, "arm": arm, "k": i, "budget_tokens": cap,
                "budget_wall_s": budget_wall_s,
                "budget_tool_calls": budget_tool_calls,
                "executor": executor, "repo_root": str(REPO),
                "max_steps": max_steps}
        if arm in preflights:
            spec["preflight"] = preflights[arm]
        ok, row = _execute_matrix_cell(spec, one_fn, log, task_id, arm, i)
        if not ok:
            n_fail += 1
            log(f"[{idx}/{total}] {task_id}/{arm}/k{i} ✗ 本 run 记缺"
                "（R6：失败不重跑）")
            continue
        _append_row(out, row)
        n_ran += 1
        log(f"[{idx}/{total}] {task_id}/{arm}/k{i} ✓ {row.get('run_id')} "
            f"phase={row.get('phase')} "
            f"tok={row.get('in_tok')}+{row.get('out_tok')}")
    summary = {"total": total, "ran": n_ran, "skipped": n_skip,
               "failed": n_fail, "out": str(Path(out).expanduser())}
    if preflights:
        # 跑前预注册证据进汇总（判读报告 json 随带）：供给快照与
        # plan/review 模型在烧额度前钉死，跑后审计对账行内快照。
        summary["preflight"] = {
            arm: _q1_preflight_evidence(pf)
            for arm, pf in sorted(preflights.items())}
    log(f"paper-eval run-matrix 汇总：{total} 格 = 新跑 {n_ran}"
        f"（失败记缺 {n_fail}）+ 断点续跑跳过 {n_skip} → {summary['out']}")
    return summary


# ── CLI ───────────────────────────────────────────────────────

#: 任务集顶层 budget{} → 逐题字段的映射（逐题自带优先，顶层作缺省）。
_TOP_BUDGET_KEYS = (("tokens", "budget_tokens"),
                    ("wall_s", "budget_wall_s"),
                    ("tool_calls", "budget_tool_calls"))


def load_tasks(path: str) -> list[dict]:
    """读任务集；顶层 budget{tokens,wall_s,tool_calls} 作逐题缺省保留。

    此前顶层 budget 被丢弃：任务集只写逐题 budget_tokens、wall/tool
    写在顶层时，live preflight 预算三元组检查必然逐题点名缺失而
    拒绝——一键 live pilot 在代码层走不通。逐题字段优先于顶层。
    """
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    tasks = doc.get("tasks") if isinstance(doc, dict) else doc
    if not isinstance(tasks, list) or not tasks:
        raise ValueError(f"{path} 里没有 tasks[]")
    top_budget = doc.get("budget") if isinstance(doc, dict) else None
    if top_budget is not None and not isinstance(top_budget, dict):
        raise ValueError(f"{path} 顶层 budget 不是 object")
    for t in tasks:
        if not str(t.get("id") or ""):
            raise ValueError("task 缺 id")
        if not str(t.get("goal") or "").strip():
            raise ValueError(f"task {t['id']} 缺 goal")
        for top_key, task_key in _TOP_BUDGET_KEYS:
            if t.get(task_key) is None and (top_budget or {}).get(
                    top_key) is not None:
                t[task_key] = top_budget[top_key]
    return tasks


def _append_row(out: str, row: dict) -> None:
    p = Path(out).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _run_one_child(spec_path: str) -> int:
    """--_run-one 隐藏子命令：读 spec 文件、跑一个 run、stdout 输出一行 JSON。

    日志全走 stderr，stdout 最后一行才是收割 JSON——父进程只 append 该行。
    """
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    row = run_one(spec)
    print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    return 0


def cmd_preflight(a) -> int:
    """Q1 live 就绪检查 CLI：逐项打印，缺项点名，rc=0 就绪 / rc=2 未就绪。

    executor=fake 明确标注 mode=fake、live_ready=false、rc=2——
    它证明的是"这不是 live"，不是就绪。
    """
    tasks = load_tasks(a.task)
    result = live_preflight(
        tasks, arm=a.arm, executor=a.executor,
        budget_tokens=a.budget_tokens, budget_wall_s=a.budget_wall_s,
        budget_tool_calls=a.budget_tool_calls)
    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(f"paper-eval preflight：arm={a.arm} executor={a.executor} "
              f"mode={result['mode']} live_ready={result['live_ready']} "
              f"capability_claim=false")
        for c in result["checks"]:
            print(f"  {'✓' if c['ok'] else '✗'} {c['name']}: {c['detail']}")
        if result["ok"]:
            print("结论：live pilot 就绪（仍须同预算矩阵 + 隐藏验收齐全"
                  "的报告才可 capability_claim=true）")
        else:
            print(f"结论：未就绪，{len(result['problems'])} 项缺失"
                  "（见上 ✗ 逐条），拒绝启动 live run")
    return 0 if result["ok"] else 2


def cmd_run(a) -> int:
    # 臂先过 R2 映射：退役臂/R0 在父进程 fail-fast（不开任何子进程）。
    if a.arm not in ARMS:
        print(f"未知臂 {a.arm!r}（可选：{'/'.join(ARMS)}）", file=sys.stderr)
        return 2
    arm_intake_cutover(a.arm)
    tasks = load_tasks(a.task)
    budget = a.budget_tokens
    preflight = None
    if a.executor == "live":
        # 父进程先整批 preflight，不过一格不开子进程、不烧额度。
        preflight = require_live_preflight(
            tasks, arm=a.arm, executor="live", budget_tokens=budget,
            budget_wall_s=a.budget_wall_s,
            budget_tool_calls=a.budget_tool_calls)
    rows_out = Path(a.out).expanduser()
    print(f"paper-eval run：arm={a.arm} executor={a.executor} k={a.k} "
          f"tasks={len(tasks)} out={rows_out}", file=sys.stderr)
    for task in tasks:
        for i in range(1, max(1, int(a.k)) + 1):
            tb = task.get("budget_tokens")
            cap = int(tb) if tb is not None else budget
            spec = {"task": task, "arm": a.arm, "k": i,
                    "budget_tokens": cap, "executor": a.executor,
                    "budget_wall_s": a.budget_wall_s,
                    "budget_tool_calls": a.budget_tool_calls,
                    "repo_root": str(REPO)}
            if preflight is not None:
                spec["preflight"] = preflight
            ok, row, rc = _run_one_subprocess(spec)
            if not ok:
                print(f"  ✗ {task['id']} k={i}：子进程 rc={rc}"
                      "（R6：不重跑，本 run 记缺）", file=sys.stderr)
                continue
            _append_row(str(rows_out), row)
            print(f"  ✓ {row['run_id']} phase={row['phase']} "
                  f"fp={row['first_pass']} tok={row['in_tok']}+{row['out_tok']}"
                  f" censored={row['censored']}", file=sys.stderr)
    return 0


def cmd_run_matrix(a) -> int:
    # 臂先过校验与 R2 映射：未知臂/R0 都在父进程 fail-fast（不开任何子进程）。
    arms = [s.strip().upper() for s in str(a.arms).split(",") if s.strip()]
    if not arms:
        print("arms 为空（如 --arms Q1）", file=sys.stderr)
        return 2
    bad = [x for x in arms if x not in ARMS]
    if bad:
        print(f"未知臂 {'/'.join(bad)}（可选：{'/'.join(ARMS)}）",
              file=sys.stderr)
        return 2
    for arm in arms:
        arm_intake_cutover(arm)   # 退役臂/R0 → main 统一解释，rc=2
    tasks = load_tasks(a.task)
    s = run_matrix(tasks, arms, a.k, budget_tokens=a.budget_tokens,
                   budget_wall_s=a.budget_wall_s,
                   budget_tool_calls=a.budget_tool_calls,
                   executor=a.executor, out=a.out)
    # 有格失败 → rc=1 让 pilot/CI 看见（驱动本身成功不代表矩阵完整）。
    return 1 if s["failed"] else 0
