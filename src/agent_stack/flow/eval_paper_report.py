"""paper-2027 P1 评测器：论文表格/SVG 组装与 report/power/annotate CLI（自 scripts/eval_paper.py 拆出）。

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
    MAST_CATEGORIES,
    MAST_PATTERNS,
    POWER_ALPHA,
    POWER_TARGET,
    _passed,
    achieved_power_two_proportions,
    bar_coords,
    render_bar_svg,
    render_scatter_svg,
    render_stacked_svg,
    required_n_two_proportions,
    scatter_coords,
    stacked_coords,
)
from agent_stack.flow.eval_paper_pilot import (
    _load_rows,
    build_report,
)


REPORT_TABLES = {"main": "main.tex", "ablation": "ablation.tex"}
REPORT_FIGS = {"pareto": "fig-cost-accuracy.svg",
               "ablation": "fig-ablation.svg",
               "capture_levels": "fig-capture-levels.svg"}


def _fmt_pct(x, nd: int = 1) -> str:
    """比例→百分比字符串（×100）；None → '--'（空分母不冒充 0%）。"""
    return "--" if x is None else f"{100.0 * float(x):.{nd}f}"


def _fmt_num(x, nd: int = 1) -> str:
    return "--" if x is None else f"{float(x):.{nd}f}"


def main_table_tex(rep: dict) -> str:
    """主表（booktabs）：臂×{first_pass+CI, 逃逸率+CI, token 均值/中位, pass^k}。

    基线臂 \\textbf 加粗、排首行；百分比口径（×100）；CI = Wilson 95%
    （R5）；逃逸率分母 = 交付数（R4）。基线臂序 = 首行，其余按臂名排序。
    """
    base = str(rep.get("base") or "C0")
    k = int(rep.get("k") or 0)
    arms_map = rep.get("arms") or {}
    order = [base] + sorted(a for a in arms_map if a != base)
    rows = []
    for arm in order:
        m = arms_map.get(arm) or {}
        name = f"\\textbf{{{arm}}} (baseline)" if arm == base else arm
        fpci = m.get("first_pass_ci") or [None, None]
        esci = m.get("escaped_ci") or [None, None]
        pk = (rep.get("pass_k_by_arm") or {}).get(arm)
        rows.append(
            f"{name} & {m.get('n', 0)} & "
            f"{_fmt_pct(m.get('first_pass'))} [{_fmt_pct(fpci[0])}, "
            f"{_fmt_pct(fpci[1])}] & "
            f"{_fmt_pct(m.get('escaped_rate'))} [{_fmt_pct(esci[0])}, "
            f"{_fmt_pct(esci[1])}] & "
            f"{_fmt_num(m.get('tok_all_mean'))} & "
            f"{_fmt_num(m.get('tok_all_median'))} & "
            f"{_fmt_num(pk, 3)} \\\\")
    audit = rep.get("equal_budget") or {}
    claim = bool(rep.get("capability_claim"))
    # caption 不许比证据强：只有 live+同预算+隐藏验收齐全才配叫
    # Equal-budget comparison；fake/证据不齐明确写 descriptive。
    caption = ("Equal-budget comparison across orchestration arms "
               if claim else
               "Descriptive comparison across orchestration arms "
               "(capability claim withheld; see summary.json) ")
    head = (
        "% paper-eval report 主表（booktabs；scripts/eval_paper.py report 生成）。\n"
        f"% 数据 = runs.jsonl 的 {rep.get('n', 0)} runs；除 pass$^k$ 外均为百分比口径（×100）。\n"
        "% 统计：Wilson 95% CI；逃逸率分母 = 交付数；配对检验/效应量见 summary.json。\n"
        f"% 口径：mode={rep.get('mode', 'unknown')} "
        f"capability_claim={str(claim).lower()} "
        f"equal_budget={str(bool(audit.get('equal_budget'))).lower()} "
        f"hidden_complete={str(bool(audit.get('hidden_complete'))).lower()}\n"
        + "".join(f"% 结论 withheld：{r}\n"
                  for r in audit.get("withheld_reasons") or [])
        + "\\begin{table}[t]\n\\centering\n"
        f"\\caption{{{caption}"
        f"(runs={rep.get('n', 0)}, k={k}).}}\n"
        "\\label{tab:paper-eval-main}\n\\small\n"
        "\\begin{tabular}{lrrrrrr}\n\\toprule\n"
        "Arm & $n$ & First-pass [\\%] & Escape rate [\\%] & "
        "Tok.\\ mean & Tok.\\ median & Pass$^{k}$ \\\\\n"
        "\\midrule\n")
    return (head + "\n".join(rows)
            + "\n\\bottomrule\n\\end{tabular}\n\\end{table}\n")


def ablation_table_tex(rep: dict) -> str:
    """消融表骨架（协议 R2）：S0/C0/R1/R0 逐行；缺席臂以注释行占位并注明。

    不伪造数值：R0（递归−契约）在契约旁路落地（B3）前缺席，占位行保持
    LaTeX 注释形态，论文按协议如实声明。Δ escape = 臂 − 基线（百分点）。
    """
    base = str(rep.get("base") or "C0")
    arms_map = rep.get("arms") or {}
    labels = {"S0": "S0 (single agent)",
              "C0": "C0 (flat MAS, baseline)",
              "R1": "R1 (recursive + contracts)",
              "R0": "R0 (recursive, no contracts)",
              "Q1": "Q1 (Quad, current)"}
    esc0 = ((arms_map.get(base) or {}).get("escaped_rate"))
    lines = []
    for arm in ("S0", "C0", "R1", "R0", "Q1"):
        m = arms_map.get(arm)
        name = f"\\textbf{{{labels[arm]}}}" if arm == base else labels[arm]
        if m is None:
            lines.append(f"% {name} & -- & -- & -- \\\\"
                         f"   <- {arm} 缺席：本 runs.jsonl 无该臂数据")
            continue
        esc = m.get("escaped_rate")
        delta = (None if esc is None or esc0 is None
                 else round(100.0 * (esc - esc0), 1))
        dstr = "--" if delta is None else f"{delta:+.1f}"
        lines.append(f"{name} & {_fmt_pct(m.get('first_pass'))} & "
                     f"{_fmt_pct(esc)} & {dstr} \\\\")
    note = ""
    if "R0" not in arms_map:
        note = ("% 注：R0（递归−契约消融）缺席 = 契约旁路待 B3；协议 R2 允许\n"
                "% 缺席并如实声明，占位注释行在 B3 落地后由真实数据替换。\n")
    head = (
        "% paper-eval report 消融表骨架（booktabs；Δ escape 相对基线，百分点）。\n"
        + note +
        "\\begin{table}[t]\n\\centering\n"
        "\\caption{Ablation skeleton: recursive decomposition with vs.\\ "
        "without contracts.}\n"
        "\\label{tab:paper-eval-ablation}\n\\small\n"
        "\\begin{tabular}{lrrr}\n\\toprule\n"
        "Variant & First-pass [\\%] & Escape rate [\\%] & "
        "$\\Delta$ escape [pp] \\\\\n"
        "\\midrule\n")
    return (head + "\n".join(lines)
            + "\n\\bottomrule\n\\end{tabular}\n\\end{table}\n")


def cmd_report(a) -> int:
    """runs.jsonl → 论文级材料：2 tex + 3 SVG + summary.json（全确定性）。"""
    rows = _load_rows(a.runs)
    rep = build_report(rows, a.base, int(a.k))
    rep["runs"] = str(a.runs)
    outdir = Path(a.outdir).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    # 图数据（纯函数）：① Pareto 散点（x=token 中位，y=first_pass）
    # ② 消融条形（first_pass） ③ 缺陷捕获层级三段堆叠。
    pareto = scatter_coords([
        {"arm": arm, "x": m.get("tok_all_median") or 0,
         "y": m.get("first_pass") or 0.0}
        for arm, m in sorted(rep["arms"].items())])
    abl = bar_coords([
        {"arm": arm, "value": m.get("first_pass") or 0.0}
        for arm, m in sorted(rep["arms"].items())])
    st = stacked_coords(rep["capture_levels"])
    arts = {
        REPORT_TABLES["main"]: main_table_tex(rep),
        REPORT_TABLES["ablation"]: ablation_table_tex(rep),
        REPORT_FIGS["pareto"]: render_scatter_svg(
            pareto, xlabel="tokens per run (median, in+out)",
            ylabel="first-pass rate"),
        REPORT_FIGS["ablation"]: render_bar_svg(
            abl, title=f"first-pass rate by arm (k={rep['k']})"),
        REPORT_FIGS["capture_levels"]: render_stacked_svg(
            st, title="defect capture stage distribution"),
    }
    for name, content in arts.items():
        (outdir / name).write_text(content, encoding="utf-8", newline="\n")
    rep["files"] = {"tables": dict(REPORT_TABLES),
                    "figures": dict(REPORT_FIGS)}
    (outdir / "summary.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8", newline="\n")
    print(f"paper-eval report：{len(rows)} runs → {outdir}")
    for name in sorted(arts):
        print(f"  {name}")
    print("  summary.json（机读全部数字，供论文重绘）")
    return 0


def cmd_power(a) -> int:
    """功效分析辅助（R5 样本量预估）：两比例检验每臂所需 n 的正态近似。"""
    p0, p1 = float(a.p0), float(a.p1)
    try:
        req = required_n_two_proportions(p0, p1)
    except ValueError as exc:
        print(f"paper-eval power：{exc}", file=sys.stderr)
        return 2
    print(f"paper-eval power：两比例检验样本量近似"
          f"（α={POWER_ALPHA} 双侧、power={POWER_TARGET:.2f}，钉死预注册口径）")
    print(f"  p0={p0:g} → p1={p1:g}（|Δ|={abs(p1 - p0):g}）"
          f"→ 每臂所需交付数 n ≈ {req}")
    if a.n is not None and int(a.n) > 0:
        n = int(a.n)
        ap = achieved_power_two_proportions(p0, p1, n)
        verdict = "达标" if n >= req else "不足"
        cmp = ">=" if n >= req else "<"
        print(f"  现有每臂 n={n}：达成功效 ≈ {ap:.3f}"
              f"（{verdict}：n {cmp} {req}）")
    print(f"  协议 R5 参照：检测逃逸率 0.6→0.3（相对降 50%）需每臂 "
          f"≥{required_n_two_proportions(0.6, 0.3)} 交付"
          "（10 题×k=5=50/臂 达标）")
    return 0


def cmd_annotate(a) -> int:
    if a.check:
        return _annotate_check(a.check)
    rows = _load_rows(a.runs)
    out = Path(a.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    import csv as _csv
    n = 0
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = _csv.writer(f)
        w.writerow(["run_id", "task", "arm", "defect_ref", "mast_category",
                    "mast_pattern", "severity", "annotator", "agree", "notes"])
        for r in rows:
            if not _passed(r):
                continue          # 只标注交付（R4：缺陷逃逸率的分母）
            defects = list(r.get("defects") or [])
            if not defects:
                w.writerow([r["run_id"], r["task"], r["arm"], "-",
                            "", "", "", "", "", ""])
                n += 1
                continue
            for j, d in enumerate(defects):
                ref = f"defects[{j}]:" + json.dumps(d, ensure_ascii=False)[:140]
                w.writerow([r["run_id"], r["task"], r["arm"], ref,
                            "", "", "", "", "", ""])
                n += 1
    print(f"paper-eval annotate：标注骨架 {n} 行 → {out}")
    print("  列说明：mast_category∈C1/C2/C3，mast_pattern∈1.1…3.4（MAST"
          " 三类十四模式），双标注各写一行 annotator=A/B，分歧用 agree=0 标记")
    return 0


def _annotate_check(csv_path: str) -> int:
    import csv as _csv
    problems = []
    valid_keys = set(MAST_CATEGORIES)
    with open(csv_path, encoding="utf-8", newline="") as f:
        rd = _csv.DictReader(f)
        for i, r in enumerate(rd, 2):
            cat = str(r.get("mast_category") or "").strip()
            pat = str(r.get("mast_pattern") or "").strip()
            ann = str(r.get("annotator") or "").strip()
            if not ann:
                problems.append(f"行{i}: 缺 annotator")
            if cat or pat:
                if cat not in valid_keys:
                    problems.append(f"行{i}: mast_category={cat!r} 不是 "
                                    f"{'/'.join(sorted(valid_keys))}")
                if pat not in MAST_PATTERNS:
                    problems.append(f"行{i}: mast_pattern={pat!r} 不是 14 模式之一")
                elif MAST_PATTERNS[pat][0] != cat:
                    problems.append(f"行{i}: 模式 {pat} 属于 "
                                    f"{MAST_PATTERNS[pat][0]}，与行内 {cat} 不一致")
    if problems:
        print(f"paper-eval annotate --check：{len(problems)} 处不一致")
        for p in problems[:20]:
            print(f"  {p}")
        return 1
    print("paper-eval annotate --check：一致（类别/模式归属/标注人齐备）")
    return 0


def _add_budget_args(parser) -> None:
    """同预算三元组 CLI 参数（run/run-matrix/preflight 共用同一口径）。"""
    parser.add_argument("--budget-tokens", type=int, default=None,
                        help="每 run token 帽（R6；live 必须为正数，"
                             "fake 缺省取 staged limits 的 "
                             "unit.topic_max_tokens）")
    parser.add_argument("--budget-wall-s", type=float, default=None,
                        help="每 run wall 秒帽（live 必须为正数；"
                             "task 自带 budget_wall_s 优先，冲突拒绝）")
    parser.add_argument("--budget-tool-calls", type=int, default=None,
                        help="每 run tool_calls 帽（live 必须为正数；"
                             "task 自带 budget_tool_calls 优先，冲突拒绝）")
