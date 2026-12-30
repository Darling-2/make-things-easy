"""paper-2027 P1 评测器：equal-budget 报告底座、pilot preflight/verdict 与判读（自 scripts/eval_paper.py 拆出）。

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

from agent_stack.flow import pilot_stats as _PS
from agent_stack.flow.benchmark_contracts import resolve_holdout_acceptance
from agent_stack.flow.eval_paper_metrics import (
    BOOTSTRAP_N,
    BOOTSTRAP_SEED,
    PERMUTATION_N,
    RANK_FILE,
    REPO,
    arm_metrics,
    capture_levels,
    exclude_candidates,
    paired_bootstrap,
    paired_cohen_d,
    paired_permutation,
    pass_k,
    pivot,
)
from agent_stack.flow.eval_paper_preflight import resolve_task_budgets
from agent_stack.flow.eval_paper_run import (
    done_keys,
    load_tasks,
    run_matrix,
)
from agent_stack.flow.quad_bench import require_reportable


def _load_rows(path: str) -> list[dict]:
    from paper_common import load_jsonl_rows
    return load_jsonl_rows(path)

def build_report(rows: list[dict], base: str, k: int) -> dict:
    """collect / report 共用的报告底座（全部数字的一次性计算，只读输入）。

    R5 纪律落点：permutation（p 值）只算主指标 escaped；first_pass 等
    次指标只给效应量（Cohen's d + bootstrap CI），不做 p 值声明。
    equal-budget 口径落点：生成前强制审计（quad_bench 单一事实源）——
    fake/未知混入 live 或已知 budget_tokens 同题各臂不一致 →
    ReportRefusedError 拒绝出结论；capability_claim 仅 live+同预算+
    隐藏验收齐全才 true，余者描述性汇总 + withheld 原因逐条带出，
    数字与口径标注不分离传播。

    主指标 = 隐藏验收 passed（有 passed 字段时）；escaped/first_pass
    为过程次指标，只给效应量不报 p。无 passed 的历史行回落 escaped。
    """
    audit = require_reportable(rows)
    primary = "passed" if any("passed" in r for r in rows) else "escaped"
    return {
        "n": len(rows),
        "mode": audit["mode"],
        "fake": audit["mode"] == "fake",
        "capability_claim": audit["capability_claim"],
        "conclusion_allowed": audit["conclusion_allowed"],
        "equal_budget": audit,
        "base": base,
        "k": int(k),
        "arms": {arm: arm_metrics([r for r in rows
                                   if str(r.get("arm")) == arm])
                 for arm in sorted({str(r.get("arm")) for r in rows})},
        "pass_k": pass_k(rows, int(k)),
        "pass_k_by_arm": {arm: pass_k([r for r in rows
                                       if str(r.get("arm")) == arm],
                                      int(k))["pass_k"]
                          for arm in sorted({str(r.get("arm")) for r in rows})},
        "primary_metric": primary,
        "paired_bootstrap": (paired_bootstrap(rows, primary, base)
                             + paired_bootstrap(rows, "first_pass", base)
                             + paired_bootstrap(rows, "escaped", base)),
        "permutation": paired_permutation(rows, primary, base),
        "cohen_d": (paired_cohen_d(rows, primary, base)
                    + paired_cohen_d(rows, "first_pass", base)
                    + paired_cohen_d(rows, "escaped", base)),
        "pivot": pivot(rows),
        "capture_levels": capture_levels(rows),
        "exclude_candidates": exclude_candidates(rows),
        "seed": BOOTSTRAP_SEED, "bootstrap_n": BOOTSTRAP_N,
        "permutation_n": PERMUTATION_N,
    }


def cmd_collect(a) -> int:
    rows = _load_rows(a.runs)
    arms = sorted({str(r.get("arm")) for r in rows})
    report = build_report(rows, a.base, int(a.k))
    report["runs"] = str(a.runs)
    if getattr(a, "md", ""):
        v = pilot_verdict(rows, base=a.base if a.base in ("S1", "Q1") else "S1")
        Path(a.md).expanduser().write_text(
            render_pilot_markdown(v, runs=a.runs), encoding="utf-8",
            newline="\n")
        print(f"判读报告：{a.md}（verdict={v['verdict']}）", file=sys.stderr)
    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    print(f"paper-eval collect：{len(rows)} runs（{a.runs}）")
    audit = report["equal_budget"]
    print(f"口径：mode={report['mode']} "
          f"capability_claim={str(report['capability_claim']).lower()} "
          f"equal_budget={str(audit['equal_budget']).lower()} "
          f"hidden_complete={str(audit['hidden_complete']).lower()}")
    for reason in audit["withheld_reasons"]:
        print(f"  ⚠ 结论 withheld：{reason}")
    print(f"{'臂':4s} {'n':>3s} {'交付':>4s} {'cens':>4s} {'first_pass':>16s} "
          f"{'逃逸率':>16s} {'tok均值':>10s} {'tok中位':>10s} {'cache':>9s} "
          f"{'calls':>7s}")
    for arm in arms:
        m = report["arms"][arm]
        fp = "-" if m["first_pass"] is None else f"{m['first_pass']:.3f}"
        es = "-" if m["escaped_rate"] is None else f"{m['escaped_rate']:.3f}"
        print(f"{arm:4s} {m['n']:3d} {m['delivered']:4d} {m['censored']:4d} "
              f"{fp:>7s}[{m['first_pass_ci'][0]:.2f},{m['first_pass_ci'][1]:.2f}] "
              f"{es:>7s}[{m['escaped_ci'][0]:.2f},{m['escaped_ci'][1]:.2f}] "
              f"{str(m['tok_all_mean']):>10s} {str(m['tok_all_median']):>10s} "
              f"{m['cache_read_total']:9d} {m['calls_total']:7d}")
    pk = report["pass_k"]
    print(f"pass^{pk['k']} = {pk['pass_k']}（{len(pk['groups'])} 组：题×臂）")
    for d in report["paired_bootstrap"]:
        if d["mean_diff"] is None:
            continue
        print(f"  配对差 {d['metric']}: {d['arm']}−{d['vs']} = "
              f"{d['mean_diff']:+.3f} [{d['ci'][0]:+.3f},{d['ci'][1]:+.3f}] "
              f"（{d['n_tasks']} 题，bootstrap seed={report['seed']}）")
    for d in report["permutation"]:
        if d.get("p_value") is None:
            continue
        print(f"  配对置换检验（主指标 {report.get('primary_metric')}，只对主指标报 p）："
              f"{d['arm']}−{d['vs']} p={d['p_value']:.4f} "
              f"（{d['n_tasks']} 题，{report['permutation_n']} 置换 "
              f"seed={report['seed']}）")
    for d in report["cohen_d"]:
        dv = "--" if d.get("d") is None else f"{d['d']:+.2f}"
        print(f"  Cohen's d（配对）{d['metric']}: {d['arm']}−{d['vs']} "
              f"d={dv}（{d['n_tasks']} 题）")
    if report["exclude_candidates"]:
        print(f"  ⚠ R3 剔除候选（任一臂 3 次内全 infra 失败）："
              f"{'、'.join(report['exclude_candidates'])}")
    print("题×臂 透视（逃逸率原始分子/分母，MAST 标注前口径）：")
    for task in sorted(report["pivot"]):
        cells = report["pivot"][task]
        seg = " | ".join(
            f"{arm} 逃逸 {c['esc_num']}/{c['esc_den']}"
            f" fp {c['first_pass']}/{c['n']}"
            for arm, c in sorted(cells.items()))
        print(f"  {task}: {seg}")
    return 0


# ── Pilot 落地包（preflight / 一键 pilot / 判读报告）──────────────
# 目标：用户在自己机器上一条命令跑 equal-budget pilot 并得到可判读
# 报告。缺供给/任务集坏/预算未确认时 preflight 明确报错，绝不假跑；
# 断点续跑复用 run_matrix 的 done_keys；判读按预注册标准机械判定，
# capability_claim 门槛不满足时只报数字不许宣称能力结论。

PILOT_GO_DIFF = 0.10        # go：配对差点估计 ≥ +10pp
PILOT_GO_CI_LO = -0.05      # go：bootstrap CI 下界 > −5pp
PILOT_MAX_COST_RATIO = 1.5  # go：每成功成本 ≤ S1 的 1.5 倍
PILOT_MIN_TASKS = 10        # capability_claim 最小配对题数
#: 难度分层预算帽（与 quad_bench.DIFFICULTY_BUDGETS 同口径）
DIFFICULTY_BUDGETS = {"easy": 200000, "medium": 300000, "hard": 500000}


def _env_key_names(repo_root: Path) -> set[str]:
    """已配置的密钥变量名集合（只读名字，永不读值进报告）。"""
    names = {k for k, v in os.environ.items() if str(v or "").strip()}
    for rel in ("config/stack.env", "config/private/secrets.env"):
        p = repo_root / rel
        if p.is_file():
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#") and "=" in ln:
                    names.add(ln.split("=", 1)[0].strip().removeprefix("export ").strip())
    return names


def _check_pilot_task(t: dict, tid: str, *, budget_tokens,
                      errors: list[str], repo_root: Path | None = None) -> None:
    try:
        holdout = resolve_holdout_acceptance(t, repo_root)
    except (FileNotFoundError, ValueError) as exc:
        errors.append(f"任务 {tid} 私有 holdout 不可用：{exc}")
        holdout = {"commands": []}
    if not holdout.get("commands"):
        errors.append(f"任务 {tid} 缺 hidden_acceptance 命令"
                      "（主指标 passed 无从判定）")
    if not isinstance(t.get("setup_files") or {}, dict):
        errors.append(f"任务 {tid} setup_files 不是 object")
    diff = str(t.get("difficulty") or "")
    if diff and diff not in DIFFICULTY_BUDGETS:
        errors.append(f"任务 {tid} difficulty={diff!r} 不在 "
                      f"{sorted(DIFFICULTY_BUDGETS)}")
    tb = t.get("budget_tokens")
    cap = int(tb) if tb is not None else budget_tokens
    if diff in DIFFICULTY_BUDGETS and cap != DIFFICULTY_BUDGETS[diff]:
        errors.append(f"任务 {tid} 预算帽 {cap} 与难度 {diff} 帽 "
                      f"{DIFFICULTY_BUDGETS[diff]} 不一致（分层口径）")
    if not cap or int(cap) <= 0:
        errors.append(f"任务 {tid} 无 token 预算帽（逐题 budget_tokens "
                      "或 --budget-tokens 必须给正数，equal-budget 前提）")


def _pilot_task_checks(tasks: list[dict], *, budget_tokens,
                       errors: list[str], warnings: list[str],
                       repo_root: Path | None = None) -> dict[str, int]:
    seen: set[str] = set()
    families: dict[str, int] = {}
    for t in tasks:
        tid = str(t.get("id") or "")
        if tid in seen:
            errors.append(f"任务 id 重复：{tid}")
        seen.add(tid)
        fam = str(t.get("family") or "")
        if not fam:
            warnings.append(f"任务 {tid} 缺 family（分 family 判读会缺一格）")
        families[fam] = families.get(fam, 0) + 1
        _check_pilot_task(t, tid, budget_tokens=budget_tokens,
                          errors=errors, repo_root=repo_root)
    return families


def _pilot_done_cells(tasks: list[dict], arms: list[str], k: int,
                      out: str, errors: list[str]) -> int:
    try:
        keys = done_keys(out)
        return sum(1 for t in tasks for a in arms
                   for i in range(1, max(1, int(k)) + 1)
                   if (str(t.get("id") or ""), a, i) in keys)
    except Exception as exc:  # noqa: BLE001（账读不通必须人处置，不静默续跑）
        errors.append(f"已有 runs 账本读不通（{type(exc).__name__}: {exc}）："
                      "先处置坏行再续跑")
        return 0


def _pilot_local_probe(providers: dict, active: set[str],
                       errors: list[str]) -> None:
    import socket
    from urllib.parse import urlparse
    for name in sorted(active):
        base = str((providers.get(name) or {}).get("base_url") or "")
        u = urlparse(base)
        if u.hostname not in ("127.0.0.1", "localhost", "::1"):
            continue
        port = u.port or (443 if u.scheme == "https" else 80)
        try:
            with socket.create_connection((u.hostname, port), timeout=2):
                pass
        except OSError:
            errors.append(f"本地供给 {name} 连不上 {base}"
                          "（网关没起？先启动再跑，或 --no-probe 跳过）")


def _pilot_provider_checks(repo_root: Path, probe: bool,
                           errors: list[str], warnings: list[str]) -> None:
    cfg = repo_root / "config"
    prov_path = cfg / "providers.json"
    if not prov_path.is_file():
        errors.append("缺 config/providers.json（供给配置不存在）")
        return
    try:
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        errors.append(f"config/providers.json 解析失败：{exc}")
        return
    providers = prov.get("providers") or {}
    egress = str(prov.get("egress") or prov.get("default") or "")
    active = {egress} if egress in providers else set(providers)
    key_names = _env_key_names(repo_root)
    usable = []
    for name in sorted(active):
        spec = providers.get(name) or {}
        if spec.get("keyless"):
            usable.append(name)
            continue
        ke = str(spec.get("key_env") or "")
        kf = spec.get("key_file")
        if ke and ke in key_names:
            usable.append(name)
        elif isinstance(kf, dict) and kf.get("path") and Path(
                str(kf["path"])).expanduser().is_file():
            usable.append(name)
        elif ke:
            warnings.append(f"供给 {name} 的 {ke} 未配置"
                            "（环境变量/config/stack.env 均无）")
    if not usable:
        errors.append("live 无可用供给：egress 指向的 provider 全部缺"
                      "密钥/凭据文件——先配 config/stack.env（见 "
                      "config/stack.env.example）再跑，拒绝假跑")
    if probe:
        _pilot_local_probe(providers, active, errors)


def _pilot_rank_check(repo_root: Path, errors: list[str]) -> None:
    rank_path = repo_root / "config" / RANK_FILE
    if not rank_path.is_file():
        errors.append(f"缺 config/{RANK_FILE}（模型供给表不存在）")
        return
    try:
        entries = json.loads(rank_path.read_text(
            encoding="utf-8")).get("entries") or []
        if not any(e.get("alive") for e in entries):
            errors.append(f"config/{RANK_FILE} 无 alive 模型条目")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"config/{RANK_FILE} 解析失败：{exc}")


def _pilot_live_checks(repo_root: Path, probe: bool,
                       errors: list[str], warnings: list[str]) -> None:
    _pilot_provider_checks(repo_root, probe, errors, warnings)
    _pilot_rank_check(repo_root, errors)


def _pilot_estimate(tasks: list[dict], arms: list[str], k: int,
                    budget_tokens, families: dict[str, int],
                    done: int) -> dict:
    cells = len(tasks) * len(arms) * max(1, int(k))
    caps = [int(t["budget_tokens"]) if t.get("budget_tokens") is not None
            else int(budget_tokens or 0) for t in tasks]
    max_tokens = sum(caps) * len(arms) * max(1, int(k))
    difficulties: dict[str, int] = {}
    for t in tasks:
        d = str(t.get("difficulty") or "unknown")
        difficulties[d] = difficulties.get(d, 0) + 1
    return {"tasks": len(tasks), "families": families,
            "difficulties": difficulties, "arms": arms,
            "k": int(k), "cells": cells, "cells_done": done,
            "cells_todo": cells - done,
            "max_tokens_total": max_tokens,
            "max_tokens_todo": (max_tokens * (cells - done) // cells
                                if cells else 0)}


def _pilot_budget_triple_checks(tasks: list[dict], *, budget_tokens,
                                budget_wall_s, budget_tool_calls,
                                executor: str,
                                errors: list[str]) -> None:
    """live 逐题预算三元组完整性（与 live_preflight 同一解析口径）。

    此前 pilot 层不验 wall/tool、cmd_pilot 也不传，任务集顶层
    budget 又被 load_tasks 丢弃，live 到 run_matrix 才被逐题拒绝。
    现在 pilot-preflight 阶段就点名；fake 不强制（行为不变）。
    """
    if executor != "live":
        return
    for t in tasks:
        resolved = resolve_task_budgets(
            t, budget_tokens=budget_tokens, budget_wall_s=budget_wall_s,
            budget_tool_calls=budget_tool_calls)
        missing = [dim for dim in ("tokens", "wall_s", "tool_calls")
                   if resolved[dim] is None]
        if missing:
            errors.append(
                f"任务 {t.get('id')} 缺正数预算 {','.join(missing)}"
                "（live 三元组必须齐：逐题字段/任务集顶层 budget/"
                "--budget-* 兜底，同预算无从证明则拒绝）")


def pilot_preflight(tasks: list[dict], arms: list[str], k: int, *,
                    budget_tokens: int | None, executor: str,
                    out: str, repo_root: Path = REPO,
                    probe: bool = True, budget_wall_s=None,
                    budget_tool_calls=None) -> dict:
    """Pilot 前置校验：任务集/臂/预算/供给/续跑账本。纯检查不烧额度。

    返回 {ok, errors[], warnings[], estimate{...}}。live 缺供给是
    error（明确指出缺哪个 key_env / 哪个本地网关连不上），fake 只
    warning（capability_claim=false）。probe 只对 localhost 供给做
    TCP 连通性检查（不发请求、不带密钥），--no-probe 可关。live
    另验逐题预算三元组（tokens/wall_s/tool_calls 全正数）。
    """
    errors: list[str] = []
    warnings: list[str] = []
    if set(arms) != {"Q1", "S1"}:
        errors.append(f"equal-budget pilot 必须恰好两臂 Q1,S1（收到 {','.join(arms)}）")
    if int(k) < 1:
        errors.append(f"k 必须 ≥1（收到 {k}）")
    families = _pilot_task_checks(
        tasks, budget_tokens=budget_tokens, errors=errors, warnings=warnings,
        repo_root=Path(repo_root))
    _pilot_budget_triple_checks(
        tasks, budget_tokens=budget_tokens, budget_wall_s=budget_wall_s,
        budget_tool_calls=budget_tool_calls, executor=executor,
        errors=errors)
    if len(tasks) < PILOT_MIN_TASKS:
        warnings.append(f"任务集只有 {len(tasks)} 题（< {PILOT_MIN_TASKS}）："
                        "只能验管道，capability_claim 不成立")
    done = _pilot_done_cells(tasks, arms, k, out, errors)
    if executor == "fake":
        warnings.append("executor=fake：只验管道，capability_claim=false，"
                        "结果不代表能力")
    elif executor == "live":
        _pilot_live_checks(repo_root, probe, errors, warnings)
    else:
        errors.append(f"未知 executor {executor!r}（fake|live）")
    estimate = _pilot_estimate(
        tasks, arms, k, budget_tokens, families, done)
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "estimate": estimate}


def _has_fake_row(rows: list[dict]) -> bool:
    """是否含 fake 行（mode=fake 或显式 fake 标记）。"""
    return any(r.get("fake") or str(r.get("mode") or "") == "fake"
               for r in rows)


def _has_usage_unknown(rows: list[dict]) -> bool:
    return any(r.get("usage_unknown") for r in rows)


def _pilot_cell_counts(rows: list[dict]) -> dict[tuple[str, str], int]:
    """统计 (task, arm) 格子数。"""
    cells: dict[tuple[str, str], int] = {}
    for r in rows:
        key = (str(r.get("task") or ""), str(r.get("arm") or ""))
        cells[key] = cells.get(key, 0) + 1
    return cells


def _first_unbalanced_task(cells: dict, arm: str, base: str) -> str | None:
    """按任务名排序找第一个两臂格子不齐/缺格的任务，返回提示文案。"""
    for t in sorted({t for t, _a in cells}):
        if cells.get((t, arm), 0) != cells.get((t, base), 0) or \
                cells.get((t, arm), 0) == 0:
            return (f"任务 {t} 两臂格子不齐"
                    f"（{arm}={cells.get((t, arm), 0)} "
                    f"{base}={cells.get((t, base), 0)}）")
    return None


def _config_sha_drift(rows: list[dict]) -> bool:
    """非 fake 行的供给表 sha 是否出现多个值（跑中供给漂移）。"""
    shas = {str(r.get("config_sha") or "") for r in rows
            if not r.get("fake")}
    return len(shas) > 1


def _pilot_claim_blockers(rows: list[dict], diff, arm: str,
                          base: str) -> list:
    reasons: list[str] = []
    if not rows:
        reasons.append("无 runs 数据")
    if _has_fake_row(rows):
        reasons.append("含 fake 行（只验管道）")
    if _has_usage_unknown(rows):
        reasons.append("含 usage_unknown 行（成本不可比）")
    n_tasks = int((diff or {}).get("n_tasks") or 0)
    if n_tasks < PILOT_MIN_TASKS:
        reasons.append(f"配对题数 {n_tasks} < {PILOT_MIN_TASKS}")
    cells = _pilot_cell_counts(rows)
    unbalanced = _first_unbalanced_task(cells, arm, base)
    if unbalanced is not None:
        reasons.append(unbalanced)
    if _config_sha_drift(rows):
        reasons.append("供给表 config_sha 不一致（跑中供给漂移）")
    return reasons


def _pilot_verdict_word(claimable: bool, mean_diff, ci: list,
                        cost_ratio) -> str:
    return _PS.pilot_verdict_word(
        claimable, mean_diff, ci, cost_ratio, go_diff=PILOT_GO_DIFF,
        go_ci_lo=PILOT_GO_CI_LO, max_cost_ratio=PILOT_MAX_COST_RATIO)


def _pilot_per_family(rows: list[dict], base: str, arm: str) -> dict:
    return _PS.per_family_paired(rows, base, arm, paired_bootstrap)


def pilot_superiority_gate(rows: list[dict], *, base: str = "S1",
                           arm: str = "Q1",
                           _verdict: dict | None = None) -> dict:
    """独立于 go 扩样门槛的严格优越性门槛（默认调 pilot_verdict 取口径/CI）。"""
    v = _verdict if _verdict is not None else pilot_verdict(
        rows, base=base, arm=arm)
    return _PS.superiority_gate(rows, base=base, arm=arm, verdict=v,
                                max_cost_ratio=PILOT_MAX_COST_RATIO)


def pilot_verdict(rows: list[dict], *, base: str = "S1",
                  arm: str = "Q1") -> dict:
    """按预注册标准机械判读（go/no-go/inconclusive/not_claimable）。

    capability_claim 门槛取严合一：本层检查（全部行 live、用量全
    已知、配对题数 ≥10、两臂格子齐全、供给表 sha 不漂移）与
    quad_bench.equal_budget_audit（同预算/隐藏验收齐全/用量控制面
    来源/模型-供给一致/题数门槛）必须同时成立——此前两套口径并存，
    可出现 verdict=go/superiority=true 而 collect 审计 withheld 的
    自相矛盾报告。审计 withheld 原因逐条进 claim_blockers。门槛不
    满足 = not_claimable（数字照报，结论不许宣称）。go 三条件全
    满足才 go（扩样门槛，独立于严格优越性声明）；点估计 ≤0 =
    no-go；其余 inconclusive（加题不加 k）。
    """
    rep = build_report(rows, base, 1)
    diff = next((d for d in rep["paired_bootstrap"]
                 if d["metric"] == "passed" and d["arm"] == arm), None)
    perm = next((d for d in rep["permutation"] if d["arm"] == arm), None)
    m_arm = rep["arms"].get(arm) or {}
    m_base = rep["arms"].get(base) or {}
    cps_arm = m_arm.get("tokens_per_success")
    cps_base = m_base.get("tokens_per_success")
    cost_ratio = (round(cps_arm / cps_base, 4)
                  if cps_arm and cps_base else None)
    reasons = _pilot_claim_blockers(rows, diff, arm, base)
    audit = rep["equal_budget"]
    if not audit["capability_claim"]:
        for reason in audit["withheld_reasons"]:
            tagged = f"equal_budget_audit: {reason}"
            if tagged not in reasons:
                reasons.append(tagged)
    claimable = not reasons and bool(audit["capability_claim"])
    n_tasks = int((diff or {}).get("n_tasks") or 0)
    mean_diff = (diff or {}).get("mean_diff")
    ci = (diff or {}).get("ci") or [None, None]
    verdict = _PS.pilot_verdict_word(
        claimable, mean_diff, ci, cost_ratio, go_diff=PILOT_GO_DIFF,
        go_ci_lo=PILOT_GO_CI_LO, max_cost_ratio=PILOT_MAX_COST_RATIO)
    per_family = _PS.per_family_paired(rows, base, arm, paired_bootstrap)
    v = {"verdict": verdict, "capability_claim": claimable,
         "claim_blockers": reasons, "arm": arm, "base": base,
         "equal_budget_audit": {
             "mode": audit["mode"],
             "capability_claim": audit["capability_claim"],
             "equal_budget": audit["equal_budget"],
             "hidden_complete": audit["hidden_complete"],
             "model_consistent": audit["model_consistent"],
             "models": audit["models"],
             "supply_snapshots": audit["supply_snapshots"],
             "withheld_reasons": audit["withheld_reasons"]},
         "n_rows": len(rows), "n_tasks_paired": n_tasks,
         "passed_diff": mean_diff, "passed_ci": ci,
         "permutation_p": (perm or {}).get("p_value"),
         "arm_pass_rate": m_arm.get("hidden_pass_rate"),
         "base_pass_rate": m_base.get("hidden_pass_rate"),
         "arm_tokens_per_success": cps_arm,
         "base_tokens_per_success": cps_base,
         "cost_ratio": cost_ratio,
         "arm_censored": m_arm.get("censored"),
         "base_censored": m_base.get("censored"),
         "per_family": per_family,
         "thresholds": {"go_diff": PILOT_GO_DIFF,
                        "go_ci_lo": PILOT_GO_CI_LO,
                        "max_cost_ratio": PILOT_MAX_COST_RATIO,
                        "min_tasks": PILOT_MIN_TASKS}}
    # 严格优越性门槛独立于 go 扩样门槛；直接传已算好的 v，避免递归。
    gate = _PS.superiority_gate(rows, base=base, arm=arm, verdict=v,
                                max_cost_ratio=PILOT_MAX_COST_RATIO)
    v.update(_PS.superiority_fields(gate))
    return v


def render_pilot_markdown(v: dict, *, runs: str = "") -> str:
    """判读报告 markdown（结论先说，数字与门槛同表，未证明显式标注）。"""
    def pp(x):
        return "--" if x is None else f"{100.0 * float(x):+.1f}pp"

    def pct(x):
        return "--" if x is None else f"{100.0 * float(x):.1f}%"

    def num(x):
        return "--" if x is None else f"{float(x):,.0f}"

    lines = [
        "# Equal-budget Pilot 判读报告",
        "",
        f"**结论：{v['verdict']}**"
        f"（capability_claim={str(v['capability_claim']).lower()}）",
        "",
    ]
    if v["claim_blockers"]:
        lines.append("不能宣称能力结论的原因：")
        lines += [f"- {r}" for r in v["claim_blockers"]]
        lines.append("")
    lines += [
        f"- 对照：{v['arm']}（Quad 分解）vs {v['base']}（单 lead），"
        f"同总预算；runs={v['n_rows']}，配对题数={v['n_tasks_paired']}"
        + (f"；账本 `{runs}`" if runs else ""),
        f"- 隐藏验收 passed：{v['arm']} {pct(v['arm_pass_rate'])} vs "
        f"{v['base']} {pct(v['base_pass_rate'])}；配对差 {pp(v['passed_diff'])}"
        f"（bootstrap 95% CI [{pp(v['passed_ci'][0])}, "
        f"{pp(v['passed_ci'][1])}]，置换 p="
        f"{'--' if v['permutation_p'] is None else format(v['permutation_p'], '.4f')}）",
        f"- 每成功成本（tokens/success）：{v['arm']} "
        f"{num(v['arm_tokens_per_success'])} vs {v['base']} "
        f"{num(v['base_tokens_per_success'])}；比值 "
        f"{'--' if v['cost_ratio'] is None else format(v['cost_ratio'], '.2f')}×"
        f"（go 门槛 ≤{v['thresholds']['max_cost_ratio']}×）",
        f"- censored（超帽按失败计，ITT）：{v['arm']} {v['arm_censored']}，"
        f"{v['base']} {v['base_censored']}",
        "",
        "预注册判读标准：go = 点估计 ≥+10pp 且 CI 下界 >−5pp 且每成功"
        "成本 ≤1.5× → 扩到 20–40 题确证；no-go = 点估计 ≤0 → 先修"
        "分解经济学/调度再测；中间地带加题不加 k。10 题只能检出大效应，"
        "同题重复是伪重复。",
    ]
    lines += _PS.render_superiority_note(v)
    if v["per_family"]:
        lines += ["", "## 分 family 配对差", "",
                  "| family | 题数 | passed 差 | 95% CI |",
                  "|---|---|---|---|"]
        for fam, d in v["per_family"].items():
            lines.append(f"| {fam} | {d['n_tasks']} | {pp(d['mean_diff'])} "
                         f"| [{pp(d['ci'][0])}, {pp(d['ci'][1])}] |")
        lines.append("")
        lines.append("诊断口径：parallel_breadth 应赢、coupled_negative "
                     "不应输太多；负对照输很多而 breadth 没赢 = 拆分闸太松。")
    return "\n".join(lines) + "\n"


def _apply_pilot_budget_overrides(tasks: list[dict], a) -> None:
    """--budget-wall-s/--budget-tool-calls 显式覆盖：统一写进每题。

    两臂同帽（equal-budget 不破）、写进 task 后 preflight/矩阵/账本
    看到的是同一实际帽，不走 CLI-vs-task 冲突拒绝（那是防静默覆盖；
    这里是操作者显式统一覆盖，判读报告 preflight 段可审计）。
    --budget-tokens 不覆盖：逐题难度分层帽优先，CLI 只作缺省兜底。
    """
    wall = getattr(a, "budget_wall_s", None)
    tools = getattr(a, "budget_tool_calls", None)
    for t in tasks:
        if wall is not None:
            t["budget_wall_s"] = wall
        if tools is not None:
            t["budget_tool_calls"] = tools


def cmd_pilot_preflight(a) -> int:
    """pilot 前置校验 CLI（能力线）：格数/帽上限/警告/错误，不烧额度。

    与 preflight（live 就绪 fail-closed 检查）分工：本命令只算 pilot
    矩阵的规模与续跑状态；capability_claim 口径仍以 equal_budget_audit
    单一事实源为准，本命令不宣称任何能力结论。
    """
    arms = [s.strip().upper() for s in str(a.arms).split(",") if s.strip()]
    try:
        tasks = load_tasks(a.task)
    except Exception as exc:  # noqa: BLE001（任务集坏 = 明确报错不假跑）
        print(f"pilot-preflight ✗ 任务集读不通：{exc}", file=sys.stderr)
        return 2
    _apply_pilot_budget_overrides(tasks, a)
    pf = pilot_preflight(tasks, arms, a.k, budget_tokens=a.budget_tokens,
                         executor=a.executor, out=a.out,
                         probe=not a.no_probe,
                         budget_wall_s=getattr(a, "budget_wall_s", None),
                         budget_tool_calls=getattr(
                             a, "budget_tool_calls", None))
    est = pf["estimate"]
    print(f"pilot-preflight：{est['tasks']} 题 × {','.join(arms)} × k={est['k']}"
          f" = {est['cells']} 格（已完成 {est['cells_done']}，"
          f"待跑 {est['cells_todo']}）；token 帽总上限 "
          f"{est['max_tokens_total']:,}（待跑部分约 "
          f"{est['max_tokens_todo']:,}）")
    for w in pf["warnings"]:
        print(f"  ⚠ {w}")
    for e in pf["errors"]:
        print(f"  ✗ {e}", file=sys.stderr)
    print("pilot-preflight ✓ 可以跑" if pf["ok"] else "pilot-preflight ✗ 先修上面问题",
          file=sys.stderr if not pf["ok"] else sys.stdout)
    return 0 if pf["ok"] else 2


def cmd_pilot(a) -> int:
    """一条命令：preflight → run-matrix（断点续跑）→ 判读报告 md/json。"""
    arms = [s.strip().upper() for s in str(a.arms).split(",") if s.strip()]
    try:
        tasks = load_tasks(a.task)
    except Exception as exc:  # noqa: BLE001
        print(f"pilot ✗ 任务集读不通：{exc}", file=sys.stderr)
        return 2
    _apply_pilot_budget_overrides(tasks, a)
    pf = pilot_preflight(tasks, arms, a.k, budget_tokens=a.budget_tokens,
                         executor=a.executor, out=a.out,
                         probe=not a.no_probe,
                         budget_wall_s=getattr(a, "budget_wall_s", None),
                         budget_tool_calls=getattr(
                             a, "budget_tool_calls", None))
    est = pf["estimate"]
    print(f"pilot preflight：{est['cells']} 格（待跑 {est['cells_todo']}），"
          f"token 帽总上限 {est['max_tokens_total']:,}", file=sys.stderr)
    for w in pf["warnings"]:
        print(f"  ⚠ {w}", file=sys.stderr)
    if not pf["ok"]:
        for e in pf["errors"]:
            print(f"  ✗ {e}", file=sys.stderr)
        print("pilot 中止：preflight 未过，不假跑。", file=sys.stderr)
        return 2
    if a.executor == "live" and not a.yes_live:
        print("pilot 中止：live 会烧真实额度。确认供给与预算后加 --yes-live "
              f"重跑（待跑 {est['cells_todo']} 格，token 帽上限约 "
              f"{est['max_tokens_todo']:,}）。", file=sys.stderr)
        return 2
    summary = run_matrix(
        tasks, arms, a.k, budget_tokens=a.budget_tokens,
        budget_wall_s=getattr(a, "budget_wall_s", None),
        budget_tool_calls=getattr(a, "budget_tool_calls", None),
        executor=a.executor, out=a.out)
    rows = []
    if Path(a.out).expanduser().is_file():
        rows = _load_rows(a.out)
    # 行内补 family（判读分 family 用；账本本身不改写）
    fam_by_task = {str(t.get("id") or ""): str(t.get("family") or "")
                   for t in tasks}
    for r in rows:
        r.setdefault("family", fam_by_task.get(str(r.get("task") or ""), ""))
    v = pilot_verdict(rows)
    md = render_pilot_markdown(v, runs=a.out)
    report_path = Path(a.report).expanduser() if a.report else \
        Path(a.out).expanduser().with_suffix(".report.md")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(md, encoding="utf-8", newline="\n")
    report_path.with_suffix(".json").write_text(
        json.dumps({"verdict": v, "matrix": summary, "preflight": pf},
                   ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8", newline="\n")
    print(md)
    print(f"判读报告：{report_path}（机读 {report_path.with_suffix('.json')}）",
          file=sys.stderr)
    return 1 if summary["failed"] else 0
