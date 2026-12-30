"""paper-2027 P1 评测器：Q1/S1 live preflight 就绪检查（fail-closed）（自 scripts/eval_paper.py 拆出）。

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
    LivePreflightError,
    RANK_FILE,
    REPO,
)
from agent_stack.flow.eval_paper_runtime import (
    _sha256_file,
)


_PREFLIGHT_CONFIG_FILES = ("limits.json", "model-rank.json",
                           "providers.json", "models.json")
#: Quad 会话角色（flow/roles.py::_RUNNABLE）：后端逐角色验，不只验 executor。
_PREFLIGHT_ROLES = ("explorer", "planner", "executor", "assembler")


def _positive_budget(value, *, integer: bool):
    """预算值归一：正数（integer 时正整数）才算数，bool/0/负/非数 → None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    if integer:
        return int(num) if num == int(num) else None
    return num


def resolve_task_budgets(task: dict, *, budget_tokens=None,
                         budget_wall_s=None, budget_tool_calls=None) -> dict:
    """逐题预算解析：task 自带优先，CLI 兜底；返回归一后的三元组。

    任一维缺失/非正 → 该维 None（live preflight 会逐条点名拒绝；
    fake 路径不强制，沿用旧行为）。CLI 与 task 同维冲突不在这里裁决，
    由 live_preflight 点名——静默覆盖会让操作者以为的帽与实际帽不一致。
    """
    def pick(task_key, cli_value):
        value = task.get(task_key)
        return cli_value if value is None else value

    return {
        "tokens": _positive_budget(
            pick("budget_tokens", budget_tokens), integer=True),
        "wall_s": _positive_budget(
            pick("budget_wall_s", budget_wall_s), integer=False),
        "tool_calls": _positive_budget(
            pick("budget_tool_calls", budget_tool_calls), integer=True),
    }


def _hidden_cmds(task: dict) -> list[str]:
    raw = task.get("hidden_acceptance")
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, list):
        return [str(c).strip() for c in raw if str(c).strip()]
    return []


def _default_backend_status(role: str) -> dict:
    from agent_stack.agents.shell import backend_status
    return backend_status(role)


def _default_pick_model(kind: str) -> str:
    from agent_stack import llm as LLM
    return str(LLM.pick(kind) or "")


def _default_probe_model(model: str) -> bool:
    from agent_stack import llm as LLM
    return bool(LLM.health(model))


def _default_token_usage_seam() -> dict:
    """token usage 接缝形状自检（不读真账、不烧额度）。

    Q1 live 行的 tokens 来自 Quad root usage、成本账来自 calls.jsonl /
    sessions 水位；接缝函数缺失或 tokens_known 口径坏掉时，pilot 跑完
    也无法证明同预算实测成本，必须在烧额度前拦下。
    """
    missing = []
    try:
        from agent_stack.gateways.model import usage as USG
        for name in ("token_mark", "tokens_since_mark", "tokens_known",
                     "record"):
            if not callable(getattr(USG, name, None)):
                missing.append(f"usage.{name}")
        if not missing:
            if USG.tokens_known({"in_tok": 1, "out_tok": 1,
                                 "token_usage_known": True}) is not True:
                missing.append("usage.tokens_known(known 应为 True)")
            if USG.tokens_known({"in_tok": 0, "out_tok": 0,
                                 "token_usage_known": False}) is not False:
                missing.append("usage.tokens_known(unknown 应为 False)")
    except Exception as exc:  # noqa: BLE001（import 失败就是接缝不可用，点名）
        missing.append(f"usage import: {type(exc).__name__}: {exc}")
    try:
        from agent_stack.agents import session as SESS
        if not callable(getattr(SESS, "run", None)):
            missing.append("agents.session.run")
        from agent_stack.flow import quad_runner
        if not callable(getattr(quad_runner, "default_context", None)):
            missing.append("quad_runner.default_context")
    except Exception as exc:  # noqa: BLE001（同上，点名不吞）
        missing.append(f"session/quad import: {type(exc).__name__}: {exc}")
    return {"ok": not missing, "missing": missing}


def _preflight_basic_checks(arm: str, executor: str, tasks: list,
                            check) -> tuple[bool, list, list[str]]:
    fake = executor == "fake"
    check("arm", arm in ("Q1", "S1"),
          f"arm={arm}" if arm in ("Q1", "S1")
          else f"arm={arm} 不是现役臂 Q1/S1（live pilot 只跑这两臂）")
    check("executor", executor in ("live", "fake"),
          "executor=live（真供给）" if executor == "live"
          else "executor=fake：只验证 harness/账本形状，"
               "capability_claim=false，不是 live 就绪"
          if fake else f"executor={executor!r} 未知（fake|live）")
    tasks = list(tasks or [])
    ids = [str(t.get("id") or "") for t in tasks if isinstance(t, dict)]
    check("tasks", bool(tasks) and len(ids) == len(tasks)
          and all(ids) and len(set(ids)) == len(ids)
          and all(str(t.get("goal") or "").strip() for t in tasks),
          f"{len(tasks)} 题：{','.join(ids)}" if tasks
          else "tasks 为空")
    return fake, tasks, ids


def _preflight_budget_checks(tasks: list, check, *, budget_tokens,
                             budget_wall_s, budget_tool_calls) -> dict:
    # CLI 预算参数本身先验：给了就必须是正数（task 覆盖也不能掩盖误填）。
    for label, value, integer in (
            ("budget_tokens", budget_tokens, True),
            ("budget_wall_s", budget_wall_s, False),
            ("budget_tool_calls", budget_tool_calls, True)):
        if value is not None:
            check(f"budget_param:{label}",
                  _positive_budget(value, integer=integer) is not None,
                  f"{label}={value!r}")
    budgets: dict[str, dict] = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        tid = str(task.get("id") or "?")
        resolved = resolve_task_budgets(
            task, budget_tokens=budget_tokens, budget_wall_s=budget_wall_s,
            budget_tool_calls=budget_tool_calls)
        budgets[tid] = resolved
        for dim, cli_value, task_key in (
                ("tokens", budget_tokens, "budget_tokens"),
                ("wall_s", budget_wall_s, "budget_wall_s"),
                ("tool_calls", budget_tool_calls, "budget_tool_calls")):
            if (cli_value is not None and task.get(task_key) is not None
                    and _positive_budget(cli_value, integer=dim != "wall_s")
                    != resolved[dim]):
                check(f"budget_conflict:{tid}:{dim}", False,
                      f"CLI {task_key}={cli_value!r} 与 task 自带 "
                      f"{task.get(task_key)!r} 冲突，拒绝静默覆盖")
            check(f"budget:{tid}:{dim}", resolved[dim] is not None,
                  f"{tid} budget {dim}={resolved[dim]}"
                  if resolved[dim] is not None
                  else f"{tid} 缺正数 budget {dim}（live 不接受不限/"
                       "靠 limits 默认，同预算无从证明）")
        cmds = _hidden_cmds(task)
        visible = (str(task.get("goal") or "") + "\n"
                   + json.dumps(task.get("acceptance") or {},
                                ensure_ascii=False))
        leaked = [c for c in cmds if c in visible]
        check(f"hidden_acceptance:{tid}", bool(cmds) and not leaked,
              f"{tid} 隐藏验收 {len(cmds)} 条（不进 goal/prompt）"
              if cmds and not leaked
              else f"{tid} 隐藏验收缺失（hidden_acceptance 为空）"
              if not cmds
              else f"{tid} 隐藏验收泄漏进 goal/可见验收：{leaked[0][:80]}")
    return budgets


def _preflight_supply_check(repo_root: Path, check) -> str:
    cfg_dir = Path(repo_root) / "config"
    missing_cfg = [n for n in _PREFLIGHT_CONFIG_FILES
                   if not (cfg_dir / n).is_file()]
    check("supply_config", not missing_cfg,
          f"config/ 供给文件齐（{','.join(_PREFLIGHT_CONFIG_FILES)}）"
          if not missing_cfg
          else f"config/ 缺供给文件：{','.join(missing_cfg)}")
    return (_sha256_file(cfg_dir / RANK_FILE)
            if (cfg_dir / RANK_FILE).is_file() else "")


def _preflight_backend_checks(backend: dict, probes: dict, check) -> None:
    backend_fn = probes.get("backend_status") or _default_backend_status
    for role in _PREFLIGHT_ROLES:
        try:
            status = dict(backend_fn(role) or {})
        except Exception as exc:  # noqa: BLE001（探针崩 = 后端不可用，点名）
            status = {"ok": False, "backend": "unresolved",
                      "why": f"backend_status 异常："
                             f"{type(exc).__name__}: {exc}", "hint": ""}
        backend[role] = status
        check(f"agent_backend:{role}", bool(status.get("ok")),
              f"{role} backend={status.get('backend')} "
              f"{status.get('why', '')}"
              + (f"；{status['hint']}" if status.get("hint") else ""))


def _preflight_model_checks(checks: list[dict], models: dict, probes: dict, check) -> None:
    pick_fn = probes.get("pick_model") or _default_pick_model
    probe_fn = probes.get("probe_model") or _default_probe_model
    probed: dict[str, bool] = {}
    for kind in ("plan", "review"):
        try:
            model = str(pick_fn(kind) or "")
        except Exception as exc:  # noqa: BLE001（选模崩 = 供应不可用，点名）
            model = ""
            check(f"model_supply:{kind}", False,
                  f"pick({kind}) 异常：{type(exc).__name__}: {exc}")
        models[kind] = model
        if not model:
            if not any(c["name"] == f"model_supply:{kind}"
                       for c in checks):
                check(f"model_supply:{kind}", False,
                      f"pick({kind}) 无可用模型（供应池空/全冷却）")
            continue
        if model not in probed:
            try:
                probed[model] = bool(probe_fn(model))
            except Exception as exc:  # noqa: BLE001（探活崩 = 不可用，点名）
                probed[model] = False
                check(f"model_probe:{model}", False,
                      f"health({model}) 异常："
                      f"{type(exc).__name__}: {exc}")
        check(f"model_supply:{kind}", probed[model],
              f"{kind} 模型 {model} 探活"
              + ("通过" if probed[model] else "失败（health=false）"))


def _preflight_seam_check(probes: dict, check) -> None:
    seam_fn = probes.get("token_usage_seam") or _default_token_usage_seam
    try:
        seam = seam_fn()
    except Exception as exc:  # noqa: BLE001（接缝探针崩 = 接缝不可用）
        seam = {"ok": False,
                "missing": [f"{type(exc).__name__}: {exc}"]}
    if isinstance(seam, bool):
        seam = {"ok": seam, "missing": [] if seam else ["injected"]}
    check("token_usage_seam", bool(seam.get("ok")),
          "token usage 接缝可用（token_mark/tokens_since_mark/"
          "tokens_known/session.run/default_context）"
          if seam.get("ok")
          else "token usage 接缝不可用，缺："
               + ", ".join(str(m) for m in seam.get("missing") or []))


def _preflight_probe_checks(checks: list[dict], check, probes: dict, *,
                            fake: bool, backend: dict, models: dict) -> None:
    if fake:
        for name in ("agent_backend", "model_supply", "token_usage_seam"):
            check(name, False,
                  "fake 模式未执行 live 检查（不冒充 live 就绪）")
        return
    if any(not c["ok"] for c in checks):
        # 确定性检查已判死时不探活烧额度：三项如实标注未执行，
        # 修完上项重跑 preflight 再验后端/供应/接缝。
        for name in ("agent_backend", "model_supply", "token_usage_seam"):
            check(name, False,
                  "前置确定性检查未通过，未执行（修完上项后重跑 preflight）")
        return
    _preflight_backend_checks(backend, probes, check)
    _preflight_model_checks(checks, models, probes, check)
    _preflight_seam_check(probes, check)


def live_preflight(tasks: list[dict], *, arm: str = "Q1",
                   executor: str = "live", budget_tokens=None,
                   budget_wall_s=None, budget_tool_calls=None,
                   repo_root: Path = REPO, probes: dict | None = None) -> dict:
    """Q1/S1 live adapter 就绪检查：确定性、逐项点名、缺项 fail-closed。

    检查项（顺序固定，problems 与 checks 同序）：
      arm / executor / tasks 形状 → 逐题预算三元组 → 逐题隐藏验收
      （存在且未泄漏进 goal/可见验收）→ 供给 config 文件 →
      agent 后端（backend_status 逐角色）→ 模型供应探活
      （pick plan/review + health 真探）→ token usage 接缝。
    executor=fake 时后端/供应/接缝三项明确标注未执行、live_ready=false
    ——fake 只验证 harness，永远不冒充 live 就绪。
    probes 可注入同名接缝（backend_status/pick_model/probe_model/
    token_usage_seam）供离线测试；缺省走真实现（探活会发极短补全）。
    返回 dict 可 JSON 序列化，可嵌进 run spec 供子进程校验复用。
    """
    probes = dict(probes or {})
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    fake, tasks, ids = _preflight_basic_checks(arm, executor, tasks, check)
    budgets = _preflight_budget_checks(
        tasks, check, budget_tokens=budget_tokens,
        budget_wall_s=budget_wall_s, budget_tool_calls=budget_tool_calls)
    supply_snapshot = _preflight_supply_check(repo_root, check)
    backend: dict[str, dict] = {}
    models: dict[str, str] = {}
    _preflight_probe_checks(checks, check, probes, fake=fake,
                            backend=backend, models=models)
    problems = [f"{c['name']}: {c['detail']}" for c in checks if not c["ok"]]
    ok = not problems
    return {"ok": ok, "live_ready": ok, "mode": executor,
            "fake": fake, "arm": arm, "executor": executor,
            "capability_claim": False,
            "checks": checks, "problems": problems,
            "tasks": ids, "budgets": budgets,
            "backend": backend, "models": models,
            "supply_snapshot": supply_snapshot}


def require_live_preflight(tasks: list[dict], **kw) -> dict:
    """live_preflight 的 fail-closed 形态：不过抛 LivePreflightError。"""
    result = live_preflight(tasks, **kw)
    if not result["ok"]:
        raise LivePreflightError(
            "live preflight 未通过，拒绝启动 live run（缺项逐条）：\n  - "
            + "\n  - ".join(result["problems"]))
    return result


def _gate_live_spec(spec: dict, task: dict, *, budget_tokens,
                    arm: str = "Q1") -> dict:
    """run_one live 闸：嵌套 preflight 结果校验复用，否则现跑一遍。

    父进程（cmd_run/run_matrix）过 preflight 后把结果嵌进 spec，子进程
    只校验它与本格 task/预算匹配（不重复探活烧额度）；嵌套结果对不上
    = spec 被改过或串格，fail-closed 拒绝，不静默重跑掩盖。
    """
    resolved = resolve_task_budgets(
        task, budget_tokens=budget_tokens,
        budget_wall_s=spec.get("budget_wall_s"),
        budget_tool_calls=spec.get("budget_tool_calls"))
    embedded = spec.get("preflight")
    if embedded is None:
        return require_live_preflight(
            [task], arm=arm, executor="live", budget_tokens=budget_tokens,
            budget_wall_s=spec.get("budget_wall_s"),
            budget_tool_calls=spec.get("budget_tool_calls"),
            repo_root=Path(spec.get("repo_root") or REPO),
            probes=spec.get("_preflight_probes"))
    tid = str(task.get("id") or "")
    emb_budgets = (embedded.get("budgets") or {}).get(tid) or {}
    matches = (
        isinstance(embedded, dict) and embedded.get("ok") is True
        and embedded.get("arm") == arm
        and embedded.get("mode") == "live"
        and embedded.get("fake") is False
        and embedded.get("capability_claim") is False
        and tid in (embedded.get("tasks") or [])
        and all(emb_budgets.get(dim) == resolved[dim]
                for dim in ("tokens", "wall_s", "tool_calls")))
    if not matches:
        raise LivePreflightError(
            f"嵌套 preflight 结果与本格不匹配（task={tid} "
            f"budgets={resolved}），拒绝启动 live run；"
            "请重新跑 preflight 后再启动")
    return embedded
