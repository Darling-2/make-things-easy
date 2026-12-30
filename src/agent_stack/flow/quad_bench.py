"""Quad vs single-lead 同预算基准（equal-budget）。

目的不是用 MBPP 分数证明多 agent，而是测分解真正可能赢/输的任务族：
可并行 breadth、强耦合 negative control、接口演化、故障注入、长上下文。
隐藏验收不进入 prompt；每个 arm 共享 token/wall/tool-call 上限与初始状态。
当前提供可复现的 manifest、fake harness 与配对统计；真实 adapter 必须把
模型、供给快照、attempt ledger 与隐藏验收结果写回同一行，不能只报平均分。

报告口径（equal-budget audit，本模块是单一事实源，eval_paper 复用）：
  · fake 行只验证 harness 形状，``capability_claim`` 恒 False；
  · fake/未知模式行混入 live 报告 → 拒绝出报告（ReportRefusedError）；
  · 已知 budget_tokens 在同题各臂间不一致 → 拒绝出结论（同上）；
  · ``capability_claim`` 仅当全部行 live + 同预算（已知正数且一致）
    + 隐藏验收逐行齐全（hidden_acceptance_passed 为 bool）时才为 True；
    其余情况报告只能作描述性汇总，结论 withheld 并逐条点名原因。
单行永远不自称 capability_claim——同预算是跨臂属性，只能由报告层判定。
目的不是用玩具题证明多 agent，而是测分解真正可能赢/输的任务族：
可并行 breadth、强耦合 negative control、接口演化、故障注入、
长上下文。纪律（缺一不可，否则数字没有资格叫 equal-budget）：

- 隐藏验收不进入 prompt，run 后在工作区后置执行；
- 每臂同 token/wall/tool-call 预算帽，超支 = censored 且按失败计
  （intention-to-treat），不删除、不事后剔题；
- 成本由控制面计量（eval_paper 的 meter/账本），外部 adapter
  自报 usage 只作参考且必须标注 usage_source=self_reported，
  缺失记 null + usage_unknown，不把未知写成 0；
- 两臂交错执行（ABBA，seed 钉死）防供给漂移与时段效应；
- 主指标 = 隐藏验收通过率的题级配对差 + bootstrap 95% CI；
  同题多次重复先题内取均值，题数才是有效样本（伪重复不冒充 n）；
- capability_claim 只在真实模式、全行用量已知、模型/供给一致
  （单一已知 model 标签，或全行同一 supply_snapshot 且 model 全已知；
  Q1 跨家族时标签多值拼接，快照一致才是同供给池的控制变量）、
  题数达门槛时为真；fake 永远为假。

真实臂实现见 scripts/eval_paper.py（Q1 Quad 臂 + S1 单 lead 臂，
共用 session driver/供给/预算执法）；本模块是 manifest、外部
adapter 与配对统计的共享底座。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from agent_stack.flow.benchmark_contracts import (
    copy_clean_score_workspace,
    find_integrity_files,
    git_head,
    is_control_plane_usage_source,
    non_control_usage_rows,
    scan_canary_leak,
    scoring_environment,
    task_set_sha256,
)

ARMS = ("single_lead", "quad_direct", "quad_adaptive", "flat_fanout", "Q1")
FAMILIES = ("parallel_breadth", "coupled_negative", "interface_evolution",
            "fault_injection", "long_context", "refactor", "debug",
            "long_horizon", "integration", "performance")
#: 难度分层预算帽（token/题/臂）：easy/medium/hard，逐题 budget_tokens
#: 必须与难度一致（validate_manifest 执法），两臂同帽才叫 equal-budget。
DIFFICULTY_BUDGETS = {"easy": 200000, "medium": 300000, "hard": 500000}
#: capability_claim 的最小题数：低于此只能叫 smoke/pilot 管道验证。
MIN_TASKS_FOR_CLAIM = 10
_BOOTSTRAP_N = 10000
_BOOTSTRAP_SEED = 20271117


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class ReportRefusedError(ValueError):
    """报告口径违规（fake 混入 live / 已知预算不一致）：拒绝出结论。

    与"证据不齐"（预算未知、隐藏验收缺失、纯 fake）区分：后者仍可出
    描述性汇总，只是 capability_claim=False、结论 withheld；前者说明
    数据本身不可比，继续汇总只会产出误导性数字，必须 fail-closed。
    """


def row_mode(row: dict) -> str:
    """单行模式归一：``fake`` / ``live`` / ``unknown``（fail-closed）。

    任一 fake 标记（mode/executor=fake、fake=True、model 以 fake 开头）
    都判 fake——标着 live 却带 fake 标记的行按 fake 处理，不给它混进
    live 报告的机会。quad_bench 的 command 模式是真 adapter 执行，
    归 live；无任何标记的历史行归 unknown（不冒充 live）。
    """
    mode = str(row.get("mode") or row.get("executor") or "").strip().lower()
    model = str(row.get("model") or "").strip().lower()
    if mode == "fake" or row.get("fake") is True or model.startswith("fake"):
        return "fake"
    if mode in ("live", "command"):
        return "live"
    return "unknown"


def row_budget_tokens(row: dict) -> int | None:
    """单行 budget_tokens：顶层字段优先，其次 budget.tokens。

    只认正整数（bool 不是 int、0/负数=不限或未配、非整数一律未知）；
    未知返回 None——读不到的数写 null 不写 0，同预算判定不拿未知充数。
    """
    raw = row.get("budget_tokens")
    if raw is None and isinstance(row.get("budget"), dict):
        raw = row["budget"].get("tokens")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if float(raw) != val or val <= 0:
        return None
    return val


def _row_task(row: dict) -> str:
    return str(row.get("task") or row.get("task_id") or "")


def _row_label(row: dict) -> str:
    return (f"{_row_task(row) or '?'}/{row.get('arm') or '?'}"
            f"/k{row.get('k', '-')}")


def _empty_audit() -> dict:
    """无任何 run 行时的空审计结果。"""
    return {"mode": "empty", "consistent": True, "equal_budget": False,
            "hidden_complete": False, "capability_claim": False,
            "conclusion_allowed": False, "problems": [],
            "withheld_reasons": ["no_rows: 无任何 run 行"],
            "budgets_by_arm": {}, "n": 0, "n_live": 0, "n_fake": 0,
            "n_unknown_mode": 0, "n_hidden_present": 0,
            "n_tasks": 0, "models": [], "supply_snapshots": [],
            "model_consistent": False}


def _bench_mode(rows: list[dict], modes: list[str]) -> tuple[str, list[str]]:
    """模式纯度判定：live / fake / unknown 不得混杂。"""
    problems: list[str] = []
    n_live = modes.count("live")
    n_fake = modes.count("fake")
    n_unknown = modes.count("unknown")
    if n_live and (n_fake or n_unknown):
        bad = [_row_label(r) for r, m in zip(rows, modes) if m != "live"]
        problems.append(
            "fake_or_unknown_mixed_into_live: live 报告混入非 live 行 "
            + ", ".join(bad[:8])
            + (f" 等 {len(bad)} 行" if len(bad) > 8 else ""))
        return "mixed", problems
    if n_live:
        return "live", problems
    if n_fake and not n_unknown:
        return "fake", problems
    if n_unknown and not n_fake:
        return "unknown", problems
    problems.append(
        "fake_and_unknown_mixed: fake 行与未知模式行混杂，口径不可比")
    return "mixed", problems


def _audit_budgets(rows: list[dict]
                   ) -> tuple[dict[tuple[str, str], set[int]],
                              dict[str, set[int]], int, list[str]]:
    """预算：同题同臂内必须单一、同题跨臂必须一致、全部已知才算同预算。"""
    problems: list[str] = []
    by_task_arm: dict[tuple[str, str], set[int]] = {}
    budgets_by_arm: dict[str, set[int]] = {}
    n_budget_known = 0
    for r in rows:
        budget = row_budget_tokens(r)
        arm = str(r.get("arm") or "")
        budgets_by_arm.setdefault(arm, set())
        if budget is None:
            continue
        n_budget_known += 1
        by_task_arm.setdefault((_row_task(r), arm), set()).add(budget)
        budgets_by_arm[arm].add(budget)
    for (task, arm), vals in sorted(by_task_arm.items()):
        if len(vals) > 1:
            problems.append(
                f"budget_mismatch: {task}/{arm} 同臂内 budget_tokens "
                f"不一致 {sorted(vals)}")
    tasks = sorted({_row_task(r) for r in rows})
    for task in tasks:
        per_arm = {arm: sorted(vals) for (t, arm), vals
                   in sorted(by_task_arm.items()) if t == task}
        distinct = {v for vals in per_arm.values() for v in vals}
        if len(distinct) > 1:
            problems.append(
                f"budget_mismatch: task={task} 各臂 budget_tokens 不一致 "
                + ", ".join(f"{a}={v}" for a, v in per_arm.items()))
    return by_task_arm, budgets_by_arm, n_budget_known, problems


def _evidence_withheld(rows: list[dict], mode: str, n_budget_known: int
                       ) -> tuple[list[str], int, bool, int]:
    """证据维度（预算/隐藏验收/模式/用量）的 withheld 原因与计数。"""
    withheld: list[str] = []
    if n_budget_known < len(rows):
        missing = [_row_label(r) for r in rows
                   if row_budget_tokens(r) is None]
        withheld.append(
            "budget_tokens_unknown: 以下行预算未知/不限，无法证明同预算 "
            + ", ".join(missing[:8])
            + (f" 等 {len(missing)} 行" if len(missing) > 8 else ""))
    n_hidden = sum(1 for r in rows
                   if isinstance(r.get("hidden_acceptance_passed"), bool))
    hidden_complete = n_hidden == len(rows)
    if not hidden_complete:
        missing = [_row_label(r) for r in rows
                   if not isinstance(r.get("hidden_acceptance_passed"), bool)]
        withheld.append(
            "hidden_acceptance_missing: 以下行无隐藏验收结果 "
            + ", ".join(missing[:8])
            + (f" 等 {len(missing)} 行" if len(missing) > 8 else ""))
    if mode == "fake":
        withheld.append(
            "mode=fake: fake 数据只验证 harness/账本形状，不是能力分数")
    elif mode == "unknown":
        withheld.append(
            "mode=unknown: 行无 live 标记，不能作能力结论")
    # token usage 明确未知（adapter 没回账）时同预算只是名义帽，
    # 实测成本不可比——只在行显式标 token_usage_known=False 时 withheld，
    # 历史行无此字段不追溯判死。
    n_usage_unknown = sum(1 for r in rows
                          if r.get("token_usage_known") is False
                          or r.get("usage_unknown") is True)
    if n_usage_unknown:
        withheld.append(
            f"token_usage_unknown: {n_usage_unknown} 行 token usage 未知，"
            "实测成本不可比")
    return withheld, n_hidden, hidden_complete, n_usage_unknown


def _non_control_usage_count(rows: list[dict]) -> int:
    return len(non_control_usage_rows(rows))


def _model_tokens(row: dict) -> list[str]:
    """行 model 标签拆成模型名列表（Q1 是 planner+producer 逗号拼接）。"""
    return [t.strip() for t in str(row.get("model") or "").split(",")
            if t.strip()]


def _supply_snapshots(rows: list[dict]) -> list[str]:
    """行 supply_snapshot 的有效值集合（fake/unknown/空不算证据）。"""
    return sorted({str(r.get("supply_snapshot") or "").strip()
                   for r in rows} - {"", "fake", "unknown"})


def _model_consistency(rows: list[dict], models: list[str],
                       snapshots: list[str]) -> tuple[bool, list[str]]:
    """模型/供给一致性判定（取严，跑前可预注册、跑后可审计）。

    两条等价严格路径，任一成立才算一致：
      a) 全行单一已知 model 标签（历史/外部行口径）；
      b) 全行同一 supply_snapshot（preflight 预注册的供给表 sha，
         两臂 staged config 同源）且每行 model 已知——Q1 跨家族审查
         时 model 标签必然是 planner+producer 多值拼接，S1 是单值，
         字符串单一性对真实行不可达；供给快照一致才是「同供给池、
         差异归因于编排」的正确控制变量。快照漂移（多值）、快照缺失
         且标签多值、任一行 model 未知（含拼接中的 unknown）一律
         withheld，不给事后解释留口。
    """
    reasons: list[str] = []
    unknown_rows = [_row_label(r) for r in rows
                    if not _model_tokens(r)
                    or "unknown" in _model_tokens(r)]
    if unknown_rows:
        reasons.append(
            "model_unknown: 以下行模型未知，差异无法归因于编排层 "
            + ", ".join(unknown_rows[:8])
            + (f" 等 {len(unknown_rows)} 行"
               if len(unknown_rows) > 8 else ""))
    if len(snapshots) > 1:
        reasons.append(
            f"supply_snapshot_inconsistent: 供给快照不一致 {snapshots}，"
            "跑中供给漂移，差异无法归因于编排层")
    single_label = len(models) == 1 and models != ["unknown"]
    snapshot_proof = (
        len(snapshots) == 1
        and all(str(r.get("supply_snapshot") or "").strip() == snapshots[0]
                for r in rows))
    if not single_label and not snapshot_proof and not unknown_rows:
        reasons.append(
            f"model_inconsistent: 臂间模型不一致或未知 {models}，"
            "且无同一 supply_snapshot 证明同供给池，"
            "差异无法归因于编排层")
    return not reasons, reasons


def _claim_withheld(mode: str, n_tasks: int, models: list[str],
                    withheld: list[str]) -> None:
    """统计资格（capability 线）不满足时的 withheld 原因。"""
    # 题数不足只能叫 smoke/pilot；模型/供给一致性由 _model_consistency
    # 单独判定（未知模型不冒充一致——量不到 ≠ 已证明）。
    if mode == "live" and n_tasks < MIN_TASKS_FOR_CLAIM:
        withheld.append(
            f"too_few_tasks: 题数 {n_tasks} < {MIN_TASKS_FOR_CLAIM}，"
            "只能叫 smoke/pilot 管道验证")


def equal_budget_audit(rows: list[dict]) -> dict:
    """同预算 + 模式纯度 + 隐藏验收齐全性的确定性审计（纯函数）。

    返回字段：
      mode            fake / live / unknown / mixed / empty
      consistent      无硬违规（fake/未知混入 live、已知预算同题跨臂
                      或同题同臂内不一致）——False 时报告必须拒绝
      equal_budget    全部行预算已知正数且同题各臂一致
      hidden_complete 全部行 hidden_acceptance_passed 为 bool
      capability_claim 仅 live + equal_budget + hidden_complete +
                      用量全已知 + 模型/供给一致 + 题数≥MIN_TASKS_FOR_CLAIM
                      时 True（整合裁决：两线口径合一取严，单一事实源）
      problems        硬违规逐条点名（consistent=False 的原因）
      withheld_reasons 结论 withheld 的原因（证据不齐/纯 fake 等）
      budgets_by_arm  {arm: [已知预算…]}（排序去重）
    预算按题比较：逐题预算可以不同（难题给多），但同题各臂必须相同，
    否则臂间差异无法归因于编排层。
    """
    rows = list(rows or [])
    if not rows:
        return _empty_audit()
    modes = [row_mode(r) for r in rows]
    n_live = modes.count("live")
    n_fake = modes.count("fake")
    n_unknown = modes.count("unknown")
    mode, problems = _bench_mode(rows, modes)
    _, budgets_by_arm, n_budget_known, budget_problems = _audit_budgets(rows)
    problems += budget_problems
    equal_budget = (n_budget_known == len(rows) and not problems)
    withheld, n_hidden, hidden_complete, n_usage_unknown = _evidence_withheld(
        rows, mode, n_budget_known)
    n_non_control_usage = _non_control_usage_count(rows)
    if n_non_control_usage:
        withheld.append(
            f"usage_source_non_control: {n_non_control_usage} 行用量来自"
            "非控制面（自报/fake/未知外部来源），禁止 capability_claim")
    n_tasks = len({t for t in (_row_task(r) for r in rows) if t})
    models = sorted({str(r.get("model") or "unknown") for r in rows})
    snapshots = _supply_snapshots(rows)
    model_consistent, model_reasons = _model_consistency(
        rows, models, snapshots)
    _claim_withheld(mode, n_tasks, models, withheld)
    if mode == "live":
        withheld += model_reasons
    consistent = not problems
    capability = bool(consistent and mode == "live" and equal_budget
                      and hidden_complete and not n_usage_unknown
                      and n_non_control_usage == 0
                      and n_tasks >= MIN_TASKS_FOR_CLAIM
                      and model_consistent)
    return {"mode": mode, "consistent": consistent,
            "equal_budget": bool(equal_budget),
            "hidden_complete": bool(hidden_complete),
            "capability_claim": capability,
            "conclusion_allowed": capability,
            "problems": problems,
            "withheld_reasons": [] if capability else withheld,
            "budgets_by_arm": {a: sorted(v)
                               for a, v in sorted(budgets_by_arm.items())},
            "n": len(rows), "n_live": n_live, "n_fake": n_fake,
            "n_unknown_mode": n_unknown, "n_hidden_present": n_hidden,
            "n_non_control_usage": n_non_control_usage,
            "n_tasks": n_tasks, "models": models,
            "supply_snapshots": snapshots,
            "model_consistent": model_consistent}

def require_reportable(rows: list[dict]) -> dict:
    """报告生成前的强制闸：硬违规抛 ReportRefusedError，否则返回审计。"""
    audit = equal_budget_audit(rows)
    if not audit["consistent"]:
        raise ReportRefusedError(
            "拒绝出结论（报告口径违规）：" + "；".join(audit["problems"]))
    return audit


def _manifest_task_difficulty(task: dict, tid: str, out: list[str]) -> None:
    diff = str(task.get("difficulty") or "")
    if not diff:
        return
    if diff not in DIFFICULTY_BUDGETS:
        out.append(f"{tid}: difficulty 不在 {sorted(DIFFICULTY_BUDGETS)}")
    elif int(task.get("budget_tokens") or 0) != DIFFICULTY_BUDGETS[diff]:
        out.append(
            f"{tid}: budget_tokens 与难度 {diff} 帽 "
            f"{DIFFICULTY_BUDGETS[diff]} 不一致")


def _manifest_task_hidden(task: dict, tid: str, prompt: str,
                          out: list[str]) -> None:
    hidden = task.get("hidden_acceptance")
    hidden_text = hidden if isinstance(hidden, str) else json.dumps(
        hidden, ensure_ascii=False) if hidden else ""
    if not hidden_text.strip():
        out.append(f"{tid}: hidden_acceptance 为空")
    elif hidden_text.strip() in prompt:
        out.append(f"{tid}: 隐藏验收泄漏进 prompt")


def _manifest_task_setup(task: dict, tid: str, out: list[str]) -> None:
    setup = task.get("setup_files") or {}
    if not isinstance(setup, dict):
        out.append(f"{tid}: setup_files 必须是对象")
        return
    for rel in setup:
        parts = Path(str(rel)).parts
        if Path(str(rel)).is_absolute() or ".." in parts:
            out.append(f"{tid}: setup_files 路径逃逸工作区：{rel!r}")


def validate_manifest(data: dict) -> list[str]:
    problems = []
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or not tasks:
        return ["manifest.tasks 必须是非空数组"]
    budget = data.get("budget") or {}
    for key in ("tokens", "wall_s", "tool_calls"):
        if not _is_number(budget.get(key)) or budget[key] <= 0:
            problems.append(f"budget.{key} 必须是正数")
    reps = data.get("repetitions", 1)
    if not isinstance(reps, int) or isinstance(reps, bool) or reps < 1:
        problems.append("repetitions 必须是 ≥1 的整数")
    seen = set()
    for task in tasks:
        if not isinstance(task, dict):
            problems.append("task 必须是对象")
            continue
        tid = str(task.get("id") or "")
        if not tid or tid in seen:
            problems.append(f"task id 缺失或重复：{tid!r}")
        seen.add(tid)
        if task.get("family") not in FAMILIES:
            problems.append(f"{tid}: family 不在 {FAMILIES}")
        _manifest_task_difficulty(task, tid, problems)
        prompt = str(task.get("prompt") or task.get("goal") or "")
        if not prompt.strip():
            problems.append(f"{tid}: prompt 为空")
        _manifest_task_hidden(task, tid, prompt, problems)
        _manifest_task_setup(task, tid, problems)
    return problems


def _task_prompt(task: dict) -> str:
    return str(task.get("prompt") or task.get("goal") or "")


def _manifest_provenance(manifest: dict) -> dict[str, str]:
    explicit_sha = str(manifest.get("task_set_sha256") or "").strip()
    explicit_head = str(manifest.get("git_head") or "").strip()
    return {
        "task_set_sha256": explicit_sha or task_set_sha256(
            manifest.get("tasks") or []),
        "git_head": explicit_head or git_head(manifest.get("repo_root")),
    }


def _hidden_cmds(task: dict) -> list[str]:
    raw = task.get("hidden_acceptance")
    if isinstance(raw, str) and raw.strip():
        return [raw]
    if isinstance(raw, list):
        return [str(c) for c in raw if str(c).strip()]
    return []


def fake_run(manifest: dict, arms: list[str]) -> list[dict]:
    """确定性 harness 自检；分数只验证账本形状，不代表能力。"""
    rows = []
    budget = manifest["budget"]
    reps = int(manifest.get("repetitions") or 1)
    provenance = _manifest_provenance(manifest)
    for rep in range(reps):
        for task in manifest["tasks"]:
            for arm in arms:
                digest = hashlib.sha256(
                    f"{task['id']}|{arm}|{rep}".encode()).hexdigest()
                score = int(digest[:4], 16) / 65535
                cap = int(task.get("budget_tokens") or budget["tokens"])
                rows.append({
                    "schema": "quad_bench_result_v1", "task_id": task["id"],
                    "family": task["family"], "arm": arm, "mode": "fake",
                    "difficulty": str(task.get("difficulty") or ""),
                    "rep": rep, "fake": True,
                    "hidden_acceptance_passed": score >= 0.5,
                    # budget_tokens = 实际生效的难度帽 cap，与
                    # equal_budget_audit 单一源口径一致（取严）。
                    "budget_tokens": int(cap),
                    "score": round(score, 4),
                    "passed": score >= 0.5,
                    "tokens": min(cap,
                                  1000 + int(digest[4:8], 16) % 9000),
                    "wall_s": min(float(budget["wall_s"]),
                                  1 + int(digest[8:12], 16) % 60),
                    "tool_calls": min(int(budget["tool_calls"]),
                                      int(digest[12:14], 16) % 40),
                    "budget": {**budget, "tokens": cap}, "model": "fake",
                    "supply_snapshot": "fake", "usage_source": "fake",
                    "usage_control_plane": False,
                    "task_set_sha256": provenance["task_set_sha256"],
                    "git_head": provenance["git_head"],
                    "usage_unknown": False, "censored": False,
                    "capability_claim": False,
                    "failure_reason": "" if score >= 0.5
                    else "fake_hidden_acceptance",
                })
    return rows


def _run_order(tasks: list, arms: list[str], reps: int) -> list[tuple]:
    """ABBA 交错：同一题两臂相邻、顺序逐题翻转，防时段/供给漂移。"""
    order = []
    for rep in range(reps):
        for index, task in enumerate(tasks):
            seq = list(arms) if (index + rep) % 2 == 0 else list(reversed(arms))
            for arm in seq:
                order.append((rep, task, arm))
    return order


def _setup_task_files(ws: Path, task: dict) -> str:
    """写 setup_files；路径逃逸时返回失败原因（并中止后续文件写入）。"""
    failure = ""
    for rel, content in (task.get("setup_files") or {}).items():
        target = (ws / rel).resolve()
        if not str(target).startswith(str(ws.resolve())):
            failure = f"setup_files 路径逃逸：{rel!r}"
            break
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
    return failure


def _run_adapter(ws: Path, cmd: str, wall_s: float):
    """执行 adapter；返回 (failure, censored)。超时记 censored。"""
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=ws,
            timeout=float(wall_s),
            capture_output=True, text=True)
        if proc.returncode != 0:
            return (f"adapter rc={proc.returncode}: "
                    f"{proc.stderr[-200:]}", False)
    except subprocess.TimeoutExpired:
        return "adapter timeout", True
    return "", False


def _read_usage(ws: Path) -> dict:
    """读 bench_usage.json；缺失或 JSON 损坏都按空用量处理。"""
    usage = {}
    usage_file = ws / "bench_usage.json"
    if usage_file.is_file():
        try:
            usage = json.loads(usage_file.read_text(encoding="utf-8"))
        except ValueError:
            usage = {}
    return usage


def _apply_budget(*, tokens, tool_calls, wall_s, cap: float,
                  budget: dict, failure: str, censored: bool):
    """逐题预算硬执法：超支标记 censored 并追加失败原因（不覆盖已有原因）。"""
    if tokens is not None and tokens > cap:
        censored = True
        failure = failure or (
            f"budget_exceeded tokens={tokens}>{int(cap)}")
    if tool_calls is not None and tool_calls > float(budget["tool_calls"]):
        censored = True
        failure = failure or (
            f"budget_exceeded tool_calls={tool_calls}"
            f">{budget['tool_calls']}")
    if wall_s > float(budget["wall_s"]):
        censored = True
        failure = failure or "budget_exceeded wall_s"
    return failure, censored


def _run_hidden_acceptance(ws: Path, task: dict, env: dict | None = None):
    """运行隐藏验收命令；任一非零即失败并停止，返回 (passed, failure)。"""
    passed = True
    failure = ""
    for verify_cmd in _hidden_cmds(task):
        verify = subprocess.run(
            verify_cmd, shell=True, cwd=ws, env=env,
            timeout=120, capture_output=True, text=True)
        if verify.returncode != 0:
            passed = False
            failure = "hidden_acceptance_failed"
            break
    return passed, failure


def _build_result_row(*, rep, task, arm, passed: bool, tokens, wall_s,
                      tool_calls, usage: dict, failure: str,
                      censored: bool, cap: float, budget: dict,
                      provenance: dict | None = None,
                      integrity_files: list[str] | None = None,
                      canary_hits: list[str] | None = None) -> dict:
    provenance = provenance or {}
    integrity_files = integrity_files or []
    canary_hits = canary_hits or []
    integrity_violation = bool(integrity_files)
    canary_leak = bool(canary_hits)
    hidden_passed = False if integrity_violation else (
        passed if not failure or failure == "hidden_acceptance_failed" else None)
    return {
        "schema": "quad_bench_result_v1", "task_id": task["id"],
        "family": task["family"], "arm": arm, "mode": "command",
        "difficulty": str(task.get("difficulty") or ""),
        "rep": rep, "score": 1.0 if passed else 0.0,
        "passed": passed, "tokens": tokens, "wall_s": wall_s,
        "tool_calls": tool_calls,
        "model": usage.get("model", "unknown"),
        "supply_snapshot": usage.get("supply_snapshot", "unknown"),
        "usage_source": usage.get("usage_source") or (
            "self_reported" if usage else "missing"),
        "usage_control_plane": is_control_plane_usage_source(
            usage.get("usage_source") or ("self_reported" if usage else "")),
        "usage_unknown": tokens is None,
        "fake": False,
        "hidden_acceptance_passed": hidden_passed,
        "budget_tokens": int(cap),
        "token_usage_known": tokens is not None,
        "censored": censored, "capability_claim": False,
        "integrity_flag": integrity_violation,
        "integrity_files": integrity_files,
        "canary_leak": canary_leak,
        "canary_hits": canary_hits,
        "score_workspace_isolated": True,
        "task_set_sha256": provenance.get("task_set_sha256", ""),
        "git_head": provenance.get("git_head", ""),
        "budget": {**budget, "tokens": int(cap)},
        "failure_reason": failure,
    }


def command_run(manifest: dict, arms: list[str], adapter_cmd: str) -> list[dict]:
    """真实外部 adapter：隔离工作区、隐藏验收后置、预算硬执法。

    adapter 模板可用 {arm} {task_id} {workspace} {prompt_file}，
    只拿到 prompt。tokens/tool_calls 由 adapter 写 bench_usage.json
    自报——标注 usage_source=self_reported；超预算帽（token/tool/
    wall）即 censored 且 passed=False（ITT），缺失用量记 null +
    usage_unknown，该行不支撑 capability_claim。
    """
    rows = []
    budget = manifest["budget"]
    reps = int(manifest.get("repetitions") or 1)
    provenance = _manifest_provenance(manifest)
    for rep, task, arm in _run_order(manifest["tasks"], arms, reps):
        started = time.monotonic()
        failure = ""
        censored = False
        with tempfile.TemporaryDirectory(prefix="quad-bench-") as td:
            ws = Path(td)
            failure = _setup_task_files(ws, task)
            prompt_file = ws / "prompt.md"
            prompt_file.write_text(_task_prompt(task), encoding="utf-8")
            cmd = (adapter_cmd.replace("{arm}", arm)
                   .replace("{task_id}", task["id"])
                   .replace("{workspace}", str(ws))
                   .replace("{prompt_file}", str(prompt_file)))
            if not failure:
                failure, censored = _run_adapter(
                    ws, cmd, float(budget["wall_s"]))
            usage = _read_usage(ws)
            tokens = usage.get("tokens") if _is_number(usage.get("tokens")) else None
            tool_calls = (usage.get("tool_calls")
                          if _is_number(usage.get("tool_calls")) else None)
            wall_s = round(time.monotonic() - started, 3)
            canary_scan = scan_canary_leak(
                ws, task.get("canary_tokens") or [])
            canary_hits = canary_scan["hits"]
            if canary_hits:
                failure = failure or (
                    "canary_leak: 产物包含私有 holdout canary "
                    + ", ".join(canary_hits))
            # 预算硬执法：超支不截断成“刚好达标”，如实 censored+失败。
            # 逐题难度帽优先于 manifest 全局帽（两臂同帽）。
            cap = float(task.get("budget_tokens") or budget["tokens"])
            failure, censored = _apply_budget(
                tokens=tokens, tool_calls=tool_calls, wall_s=wall_s,
                cap=cap, budget=budget, failure=failure, censored=censored)
            passed = False
            integrity_files = find_integrity_files(ws)
            with tempfile.TemporaryDirectory(prefix="quad-bench-score-") as td:
                score_ws = Path(td)
                copy_clean_score_workspace(ws, score_ws)
                if integrity_files:
                    failure = failure or (
                        "integrity_violation: 判分工作区含启动钩子 "
                        + ", ".join(integrity_files))
                elif not failure:
                    score_env = scoring_environment(score_ws)
                    passed, failure = _run_hidden_acceptance(
                        score_ws, task, env=score_env)
            rows.append(_build_result_row(
                rep=rep, task=task, arm=arm, passed=passed, tokens=tokens,
                wall_s=wall_s, tool_calls=tool_calls, usage=usage,
                failure=failure, censored=censored, cap=cap, budget=budget,
                provenance=provenance, integrity_files=integrity_files,
                canary_hits=canary_hits))
    return rows


def _bootstrap_ci(diffs: list[float], *, seed: int = _BOOTSTRAP_SEED) -> list:
    if not diffs:
        return [None, None]
    if len(diffs) == 1:
        return [round(diffs[0], 4), round(diffs[0], 4)]
    rng = random.Random(seed)
    means = []
    n = len(diffs)
    for _ in range(_BOOTSTRAP_N):
        means.append(statistics.fmean(diffs[rng.randrange(n)]
                                      for _ in range(n)))
    means.sort()
    return [round(means[int(0.025 * (len(means) - 1))], 4),
            round(means[int(0.975 * (len(means) - 1))], 4)]


def _tasks_by_arm(rows: list[dict]
                  ) -> dict[str, dict[str, list[dict]]]:
    by_task: dict[str, dict[str, list[dict]]] = {}
    for row in rows:
        by_task.setdefault(str(row["task_id"]), {}).setdefault(
            str(row["arm"]), []).append(row)
    return by_task


def _paired_diffs(by_task: dict[str, dict[str, list[dict]]], arm: str,
                  baseline: str) -> list[float]:
    diffs: list[float] = []
    for per_arm in by_task.values():
        if arm in per_arm and baseline in per_arm:
            diffs.append(
                statistics.fmean(float(r["score"]) for r in per_arm[arm])
                - statistics.fmean(float(r["score"]) for r in per_arm[baseline]))
    return diffs


def _arm_summary(arm_rows: list[dict], diffs: list[float]) -> dict:
    known_tokens = [float(r["tokens"]) for r in arm_rows
                    if _is_number(r.get("tokens"))]
    successes = sum(bool(r["passed"]) for r in arm_rows)
    return {
        "n": len(arm_rows),
        "n_tasks": len({str(r["task_id"]) for r in arm_rows}),
        "pass_rate": round(successes / len(arm_rows), 4) if arm_rows else 0,
        "mean_score": round(statistics.fmean(
            float(r["score"]) for r in arm_rows), 4) if arm_rows else 0,
        "mean_tokens": (round(statistics.fmean(known_tokens), 1)
                        if known_tokens else None),
        "tokens_per_success": (round(sum(known_tokens) / successes, 1)
                               if known_tokens and successes else None),
        "censored": sum(bool(r.get("censored")) for r in arm_rows),
        "usage_unknown": sum(bool(r.get("usage_unknown"))
                             for r in arm_rows),
        "paired_score_diff_vs_baseline": (
            round(statistics.fmean(diffs), 4) if diffs else None),
        "paired_diff_ci95": _bootstrap_ci(diffs),
        "paired_n": len(diffs),
    }


def _family_summaries(rows: list[dict], baseline: str) -> dict[str, dict]:
    """per-family 配对差（breadth 应赢、coupled 不应输太多——诊断面）。"""
    families: dict[str, dict] = {}
    for family in sorted({str(r.get("family") or "") for r in rows}):
        fam_rows = [r for r in rows if str(r.get("family") or "") == family]
        fam_tasks = _tasks_by_arm(fam_rows)
        fam_out = {}
        for arm in sorted({str(r["arm"]) for r in fam_rows}):
            if arm == baseline:
                continue
            diffs = _paired_diffs(fam_tasks, arm, baseline)
            fam_out[arm] = {
                "paired_n": len(diffs),
                "paired_score_diff_vs_baseline": (
                    round(statistics.fmean(diffs), 4) if diffs else None),
                "paired_diff_ci95": _bootstrap_ci(diffs),
            }
        families[family] = fam_out
    return families


def paired_summary(rows: list[dict], baseline: str = "single_lead") -> dict:
    """题级配对汇总：同题多 rep 先取均值，题数才是有效样本。

    每臂给 pass_rate、配对差 + bootstrap CI、每成功成本、censored
    与用量未知计数；_claim 派生自 equal_budget_audit（单一事实源）。
    报告口径闸：fake 混入 live / 已知预算不一致时拒绝汇总出结论。
    """
    audit = require_reportable(rows)
    by_task = _tasks_by_arm(rows)
    out: dict = {}
    for arm in sorted({str(r["arm"]) for r in rows}):
        arm_rows = [r for r in rows if r["arm"] == arm]
        diffs = _paired_diffs(by_task, arm, baseline)
        out[arm] = _arm_summary(arm_rows, diffs)
    out["_families"] = _family_summaries(rows, baseline)
    out["_claim"] = {"capability_claim": audit["capability_claim"],
                     "reasons": audit["withheld_reasons"],
                     "n_tasks": audit["n_tasks"],
                     "models": audit["models"], "baseline": baseline}
    return out


def bench_report(rows: list[dict], baseline: str = "single_lead") -> dict:
    """带口径审计的报告：硬违规抛 ReportRefusedError，余者如实标注。

    ``capability_claim`` 仅 live+同预算+隐藏验收齐全（且 token usage
    已知）时 True；fake 报告明确 mode=fake / capability_claim=False，
    结论 withheld 原因逐条列出，不与 summary 数字分离传播。
    """
    audit = require_reportable(rows)
    return {"mode": audit["mode"], "fake": audit["mode"] == "fake",
            "capability_claim": audit["capability_claim"],
            "conclusion_allowed": audit["conclusion_allowed"],
            "equal_budget": audit,
            "summary": paired_summary(rows, baseline)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quad/single 同预算基准")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--arms", default="single_lead,quad_adaptive")
    parser.add_argument("--mode", choices=("fake", "command"), default="fake")
    parser.add_argument("--adapter-cmd", default="")
    parser.add_argument("--baseline", default="single_lead")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    problems = validate_manifest(manifest)
    if problems:
        print(json.dumps({"ok": False, "problems": problems},
                         ensure_ascii=False, indent=2))
        return 2
    arms = [x.strip() for x in args.arms.split(",") if x.strip()]
    if any(x not in ARMS for x in arms):
        print(json.dumps({"ok": False, "problems": [f"未知 arm：{arms}"]},
                         ensure_ascii=False))
        return 2
    if args.mode == "command" and not args.adapter_cmd:
        print(json.dumps({"ok": False,
                          "problems": ["command 模式必须给 --adapter-cmd"]},
                         ensure_ascii=False))
        return 2
    rows = (command_run(manifest, arms, args.adapter_cmd)
            if args.mode == "command" else fake_run(manifest, arms))
    try:
        report = bench_report(rows)
    except ReportRefusedError as exc:
        print(json.dumps({"ok": False, "mode": args.mode,
                          "capability_claim": False,
                          "problems": [str(exc)]},
                         ensure_ascii=False, indent=2))
        return 2
    result = {"ok": True, "mode": args.mode, "rows": rows,
              "fake": report["fake"],
              "capability_claim": report["capability_claim"],
              "conclusion_allowed": report["conclusion_allowed"],
              "equal_budget": report["equal_budget"],
              "summary": report["summary"]}
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
