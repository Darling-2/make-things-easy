"""paper-2027 P1 评测器：常量、纯指标统计与 SVG 渲染（自 scripts/eval_paper.py 拆出）。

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


REPO = Path(__file__).resolve().parents[3]
_SELF = REPO / "scripts" / "eval_paper.py"

RANK_FILE = "model-rank.json"
#: R5 统计方案钉死的参数：bootstrap 10k 重采样、seed 预注册（改 seed = 改协议）。
BOOTSTRAP_N = 10000
BOOTSTRAP_SEED = 20271117
WILSON_Z = 1.96
#: 配对置换检验（E2 扩展）：同一 10k 预算、同一预注册 seed；p 值只对主指标
#: 报（R5：次指标不做 p 值声明，只报效应量）。
PERMUTATION_N = 10000
#: 两比例检验样本量近似的钉死口径（R5 样本量预估：α=0.05 双侧、power=0.8）。
#: 改口径 = 改协议，须先改 PREREGISTRATION——函数会拒绝其他取值。
POWER_ALPHA = 0.05
POWER_TARGET = 0.8
Z_ALPHA = 1.959964    # Φ⁻¹(1−α/2)，α=0.05 双侧
Z_BETA = 0.841621     # Φ⁻¹(power)，power=0.8
#: 缺陷捕获层级（R4 次指标）：按捕获阶段自早到晚排序（堆叠图自下而上）。
CAPTURE_STAGES = ("root", "checking", "merged_verify")
#: R2 变体矩阵的臂集合。Q1 是现役 Quad 臂（唯一可新跑）；R0 仅作显式
#: 报错占位，S0/C0/R1 已退役只留历史数据（见模块 docstring）。
ARMS = ("S0", "C0", "R1", "R0", "Q1", "S1")
#: 终态相位集合（经典链与容器链同值；paused/quarantined 也算停住）。
TERMINAL_PHASES = {"closed", "failed", "paused", "quarantined"}


def default_out() -> str:
    """默认 runs.jsonl：<life>/eval/paper/runs.jsonl。

    调用时求值（认 AGENT_STACK_HOME / AGENT_STACK_LIFE_DIR），不在 import 时
    冻结 Path.home()——隔离运行不应写到真 ~/life。
    """
    from agent_stack.runtime import paths as _paths
    return str(_paths.life_dir() / "eval" / "paper" / "runs.jsonl")
SUBMITTER = "eval-paper"

# MAST 三类十四模式（Cemri et al. 2025, "Why Do Multi-Agent LLM Systems
# Fail?", arXiv 2503.13601）。标注本体人工，本表只做格式与一致性检查。
MAST_CATEGORIES = {
    "C1": "Specification and System Issues",
    "C2": "Inter-Agent Misalignment",
    "C3": "Task Verification and Termination Issues",
}
MAST_PATTERNS = {
    "1.1": ("C1", "unclear or ambiguous specification"),
    "1.2": ("C1", "incomplete specification"),
    "1.3": ("C1", "wrong or non-compliant specification"),
    "1.4": ("C1", "unfeasible step under the environment"),
    "2.1": ("C2", "ignored instructions"),
    "2.2": ("C2", "information loss between agents"),
    "2.3": ("C2", "information not transmitted"),
    "2.4": ("C2", "information not updated after context change"),
    "2.5": ("C2", "action taken out of order or out of context"),
    "2.6": ("C2", "duplicate or conflicting actions"),
    "3.1": ("C3", "premature termination"),
    "3.2": ("C3", "no or incomplete verification"),
    "3.3": ("C3", "weak verification (checks existence, not logic)"),
    "3.4": ("C3", "erroneous or misleading verification"),
}


class RetiredArmError(ValueError):
    """历史实验臂仍可汇总，但不能再启动已删除的经典执行路径。"""


class LivePreflightError(ValueError):
    """Q1 live preflight 未通过：缺项逐条点名，fail-closed 不启动 live run。"""


class R0NotImplemented(NotImplementedError):
    """R0（递归−契约消融）在当前 HEAD 不可行的显式报错。

    核对结论与 B3 指针见模块 docstring。协议 R2 允许该臂缺席，
    论文按「消融不可行」如实声明，而不是假装跑了一个伪 R0。
    """

def wilson_ci(k: int, n: int, z: float = WILSON_Z) -> tuple[float, float]:
    """比例的 Wilson 95% CI（R5）。n<=0 返回 (0,0)——空分母不是 0% 也不是 100%。"""
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1.0 + z * z / n
    center = p + z * z / (2.0 * n)
    # 标准 Wilson 记法：中心 = p̂ + z²/2n，半宽 = z·√(p̂(1−p̂)/n + z²/4n²)，
    # 两者同除 (1 + z²/n)。注意只有第一项带 /n——曾把 z²/4n² 也除过 n，
    # 0/5 的下界会跑出 0.12（正确恒为 0）。
    spread = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n))
    return (max(0.0, (center - spread) / denom),
            min(1.0, (center + spread) / denom))


def bootstrap_ci(diffs: list[float], *, n_resample: int = BOOTSTRAP_N,
                 seed: int = BOOTSTRAP_SEED) -> tuple[float, float]:
    """配对差的 bootstrap percentile CI（R5：10k 重采样、seed 钉死）。"""
    if not diffs:
        return (0.0, 0.0)
    rng = random.Random(seed)
    means = []
    m = len(diffs)
    for _ in range(max(1, int(n_resample))):
        s = 0.0
        for _i in range(m):
            s += diffs[rng.randrange(m)]
        means.append(s / m)
    means.sort()
    lo = means[int(0.025 * (len(means) - 1))]
    hi = means[int(0.975 * (len(means) - 1))]
    return (lo, hi)


def _passed(row: dict) -> bool:
    """单 run 的 pass 判定：终态 closed 即交付（partial 与 failed 都不算）。"""
    return str(row.get("phase") or "") == "closed"


def _escaped(row: dict) -> bool:
    """R4 主指标的机械口径：**交付了却带着终审/验收后缺陷**。

    逃逸 = phase==closed 且（合并后复验失败过 ∨ 终审未一次通过 ∨
    交付闸 bounce>0）。判据全部来自账本持久事实：
    · merge.verify 事件 ok=false（flow/runner.py:1179）——验收后复验发现缺陷；
    · rounds.final_review ≥ 2——runner.py:1356 对**每次**终审裁决都 bump，
      一次通过 closed 的题恒为 1，≥2 说明至少被打回过一次（终审真抓到过缺陷）；
    · rounds.gate_bounces ≥ 1（runner.py:1296）——确定性交付闸发现过缺陷。
    defects[] 是给 MAST 标注的逐条引用，与这里的布尔同源。
    """
    if not _passed(row):
        return False
    for d in (row.get("defects") or []):
        if str(d.get("source") or "") in ("merge.verify", "final_review",
                                          "delivery_gate"):
            return True
    return False


def _arm_rates(rows: list[dict], n: int, deliv: list[dict]) -> dict:
    fp = sum(1 for r in rows if r.get("first_pass"))
    esc = sum(1 for r in rows if _escaped(r))
    lo, hi = wilson_ci(fp, n); elo, ehi = wilson_ci(esc, len(deliv))
    return {"first_pass": round(fp / n, 4) if n else None,
            "first_pass_ci": [round(lo, 4), round(hi, 4)],
            "escaped_rate": round(esc / len(deliv), 4) if deliv else None,
            "escaped_ci": [round(elo, 4), round(ehi, 4)]}


def _arm_tokens(rows: list[dict], deliv: list[dict]) -> dict:
    tok = lambda r: int(r.get("in_tok") or 0) + int(r.get("out_tok") or 0)
    toks = sorted(map(tok, rows)); dtoks = sorted(map(tok, deliv))
    return {"tok_all_mean": round(statistics.fmean(toks), 1) if toks else None,
            "tok_all_median": statistics.median(toks) if toks else None,
            "tok_deliv_mean": round(statistics.fmean(dtoks), 1) if dtoks else None,
            "tok_deliv_median": statistics.median(dtoks) if dtoks else None}


def arm_metrics(rows: list[dict]) -> dict:
    """按臂汇总（R4）：first_pass 率、缺陷逃逸率、单位交付 token。"""
    n = len(rows); deliv = [r for r in rows if _passed(r)]
    hidden = sum(1 for r in rows if r.get("passed"))
    tok = lambda r: int(r.get("in_tok") or 0) + int(r.get("out_tok") or 0)
    out = {"arm": str(rows[0].get("arm")) if rows else "", "n": n,
           "delivered": len(deliv), "censored": sum(1 for r in rows if r.get("censored"))}
    out.update(_arm_rates(rows, n, deliv))
    out.update(_arm_tokens(rows, deliv))
    out.update({"cache_read_total": sum(int(r.get("cache_read") or 0) for r in rows),
                "calls_total": sum(int(r.get("calls") or 0) for r in rows),
                "hidden_pass_rate": round(hidden / n, 4) if n else None,
                "tokens_per_success": round(sum(tok(r) for r in rows) / hidden, 1) if hidden else None,
                "usage_unknown": sum(1 for r in rows if r.get("usage_unknown"))})
    return out


def pass_k(rows: list[dict], k: int) -> dict:
    """pass^k（R4）：按题×臂分组，组内前 k 个 run 全 closed 才算过；
    返回逐组明细与总均值（组数 <1 返回 None）。"""
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        key = (str(r.get("task") or ""), str(r.get("arm") or ""))
        groups.setdefault(key, []).append(r)
    per = {}
    vals = []
    for (task, arm), rs in sorted(groups.items()):
        rs = sorted(rs, key=lambda x: str(x.get("run_ts") or ""))[:max(1, k)]
        ok = all(_passed(r) for r in rs)
        vals.append(1.0 if ok else 0.0)
        per[f"{task}/{arm}"] = {"k_used": len(rs), "pass": ok}
    return {"k": int(k), "groups": per,
            "pass_k": round(statistics.fmean(vals), 4) if vals else None}


def _paired_task_diffs(rows: list[dict], metric: str,
                       base_arm: str) -> dict[str, list[float]]:
    """题级配对差的共享底座（bootstrap/置换/Cohen's d 三家用同一口径）。

    配对单位 = 题：题内两臂各取全部 run 的均值作该臂的题级分值，
    差 = 臂 − base。题目缺席任一臂则不配对（宁缺毋假）。
    metric ∈ passed|score|first_pass|escaped。passed/score 是隐藏
    验收主指标（equal-budget 对照的判读对象）；escaped/first_pass
    是过程次指标。返回 {arm: [题级差, …]}（差按题名排序）。
    """
    if metric == "escaped":
        get = _escaped
    elif metric == "passed":
        get = lambda r: bool(r.get("passed"))  # noqa: E731
    elif metric == "score":
        get = lambda r: float(r.get("score") or 0)  # noqa: E731
    else:
        get = lambda r: bool(r.get("first_pass"))  # noqa: E731
    by_task: dict[str, dict[str, list[float]]] = {}
    for r in rows:
        by_task.setdefault(str(r.get("task") or ""), {}) \
            .setdefault(str(r.get("arm") or ""), []).append(float(get(r)))
    out: dict[str, list[float]] = {}
    for task, per_arm in sorted(by_task.items()):
        if base_arm not in per_arm:
            continue
        base_v = statistics.fmean(per_arm[base_arm])
        for arm in sorted(per_arm):
            if arm == base_arm:
                continue
            out.setdefault(arm, []).append(
                statistics.fmean(per_arm[arm]) - base_v)
    return out


def paired_bootstrap(rows: list[dict], metric: str, base_arm: str,
                     *, seed: int = BOOTSTRAP_SEED) -> list[dict]:
    """题×臂配对差 bootstrap CI（R5）。配对口径见 _paired_task_diffs。"""
    out = []
    for arm, diffs in sorted(_paired_task_diffs(rows, metric, base_arm).items()):
        lo, hi = bootstrap_ci(diffs, seed=seed)
        out.append({"metric": metric, "arm": arm, "vs": base_arm,
                    "n_tasks": len(diffs),
                    "mean_diff": round(statistics.fmean(diffs), 4) if diffs else None,
                    "ci": [round(lo, 4), round(hi, 4)]})
    return out


def paired_permutation(rows: list[dict], metric: str, base_arm: str, *,
                       n_perm: int = PERMUTATION_N,
                       seed: int = BOOTSTRAP_SEED) -> list[dict]:
    """配对置换检验（E2 统计扩展）：同题跨臂配对、符号翻转置换、双侧 p。

    每题的配对差 d_i 在 H0（臂间无差）下分布对称 → 对每个 d_i 独立随机
    翻号构成精确置换零分布；统计量 = 均值差；双侧
    p = (1 + #{|perm| ≥ |obs|}) / (1 + n_perm)（分子加一防 p=0，置换检验
    标准做法）。seed 分轨：rng 以 seed|metric|arm|base 播种 → 每臂的 p
    只依赖自己的配对差，往矩阵里加臂/删臂不改变已报的 p（预注册纪律：
    结果不随报告范围漂移）。
    R5 纪律：collect/report 只对主指标（escaped）调用本函数报 p；次指标
    只报效应量（Cohen's d + bootstrap CI），不做 p 值声明。
    """
    out = []
    for arm, diffs in sorted(_paired_task_diffs(rows, metric, base_arm).items()):
        if not diffs:
            out.append({"metric": metric, "arm": arm, "vs": base_arm,
                        "n_tasks": 0, "mean_diff": None, "p_value": None})
            continue
        obs = statistics.fmean(diffs)
        rng = random.Random(f"{seed}|{metric}|{arm}|{base_arm}")
        hits = 0
        m = len(diffs)
        n_eff = max(1, int(n_perm))
        for _ in range(n_eff):
            s = 0.0
            for d in diffs:
                s += d if rng.random() < 0.5 else -d
            if abs(s / m) >= abs(obs) - 1e-12:
                hits += 1
        out.append({"metric": metric, "arm": arm, "vs": base_arm,
                    "n_tasks": m, "mean_diff": round(obs, 4),
                    "p_value": round((1 + hits) / (1 + n_eff), 5)})
    return out


def cohen_d_paired(diffs: list[float]) -> float | None:
    """配对 Cohen's d（d_z = 均差 / 差值标准差，n−1 口径）。

    样本 <2 或差值恒定（sd=0，恒等对）时未定义 → None——不冒充 0 效应。
    """
    if len(diffs) < 2:
        return None
    sd = statistics.stdev(diffs)
    if sd == 0:
        return None
    return round(statistics.fmean(diffs) / sd, 4)


def paired_cohen_d(rows: list[dict], metric: str, base_arm: str) -> list[dict]:
    """逐臂配对 Cohen's d（效应量，次指标的 R5 合规报告形态）。"""
    out = []
    for arm, diffs in sorted(_paired_task_diffs(rows, metric, base_arm).items()):
        out.append({"metric": metric, "arm": arm, "vs": base_arm,
                    "n_tasks": len(diffs), "d": cohen_d_paired(diffs)})
    return out


def normal_cdf(x: float) -> float:
    """标准正态 CDF（stdlib-only：math.erf）。功效近似用。"""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _check_power_odds(alpha: float, power: float | None = None) -> None:
    """功效分析口径闸：只放行预注册口径（改口径 = 改协议，先改协议文件）。"""
    if abs(alpha - POWER_ALPHA) > 1e-9:
        raise ValueError(f"alpha={alpha}：功效分析钉死预注册口径 α=0.05 双侧"
                         "（R5）；改口径须先改 PREREGISTRATION")
    if power is not None and abs(power - POWER_TARGET) > 1e-9:
        raise ValueError(f"power={power}：功效分析钉死预注册口径 power=0.8"
                         "（R5）；改口径须先改 PREREGISTRATION")


def required_n_two_proportions(p0: float, p1: float, *,
                               alpha: float = POWER_ALPHA,
                               power: float = POWER_TARGET) -> int:
    """两比例检验每臂所需样本量（正态近似，经典教科书公式）：

        n = [ z_{α/2}·√(2p̄q̄) + z_β·√(p0q0+p1q1) ]² / (p1−p0)²，p̄=(p0+p1)/2

    教科书对照：p0=0.6→p1=0.3（α=0.05 双侧、power=0.8）→ 42/臂；
    p0=0.8→p1=0.4 → 23/臂。向上取整。协议 R5 的预估口径
    （逃逸率 ~60%→30%，即相对降 50%）落点 = 42 ≤ 50/臂（10 题×k=5）达标。
    """
    for v in (p0, p1):
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"比例越界：{v}（须 ∈ [0,1]）")
    _check_power_odds(alpha, power)
    d = float(p1) - float(p0)
    if abs(d) < 1e-12:
        raise ValueError("p0==p1：零效应，样本量近似无定义")
    pbar = (p0 + p1) / 2.0
    num = (Z_ALPHA * math.sqrt(2.0 * pbar * (1.0 - pbar))
           + Z_BETA * math.sqrt(p0 * (1.0 - p0) + p1 * (1.0 - p1)))
    return int(math.ceil(num * num / (d * d)))


def achieved_power_two_proportions(p0: float, p1: float, n_per_arm: int, *,
                                   alpha: float = POWER_ALPHA) -> float:
    """给定每臂 n 的达成功效（正态近似，与样本量公式同口径的上尾项；
    下尾项 ~10⁻⁵ 量级忽略）：

        power ≈ Φ( (|Δ|·√n − z_{α/2}·√(2p̄q̄)) / √(p0q0+p1q1) )

    教科书对照：p0=0.6→p1=0.3、n=42 → ≈0.80。零效应按定义返回 α。"""
    if n_per_arm is None or int(n_per_arm) <= 0:
        return 0.0
    for v in (p0, p1):
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"比例越界：{v}（须 ∈ [0,1]）")
    _check_power_odds(alpha)
    d = abs(float(p1) - float(p0))
    if d < 1e-12:
        return float(alpha)
    pbar = (p0 + p1) / 2.0
    denom = math.sqrt(p0 * (1.0 - p0) + p1 * (1.0 - p1))
    x = (d * math.sqrt(int(n_per_arm))
         - Z_ALPHA * math.sqrt(2.0 * pbar * (1.0 - pbar))) / denom
    return round(normal_cdf(x), 4)


def pivot(rows: list[dict]) -> dict:
    """按臂×题透视表（R4 次指标的解读底表）。

    E2 扩展：每格带逃逸率的**原始分子/分母**（esc_num/esc_den/escape_rate
    = 交付中逃逸数/交付数）——MAST 标注前的机械口径全透明：标注只解释
    分子里"真缺陷"的占比，不改变分母，任何人可从 runs.jsonl 复算。
    """
    out: dict[str, dict[str, dict]] = {}
    for r in rows:
        task = str(r.get("task") or "")
        arm = str(r.get("arm") or "")
        cell = out.setdefault(task, {}).setdefault(arm, {"n": 0, "delivered": 0,
                                                         "first_pass": 0,
                                                         "escaped": 0, "tok": 0})
        cell["n"] += 1
        cell["delivered"] += 1 if _passed(r) else 0
        cell["first_pass"] += 1 if r.get("first_pass") else 0
        cell["escaped"] += 1 if _escaped(r) else 0
        cell["tok"] += int(r.get("in_tok") or 0) + int(r.get("out_tok") or 0)
    for cells in out.values():
        for c in cells.values():
            c["esc_num"] = c["escaped"]
            c["esc_den"] = c["delivered"]
            c["escape_rate"] = (round(c["escaped"] / c["delivered"], 4)
                                if c["delivered"] else None)
    return out


def capture_levels(rows: list[dict]) -> dict[str, dict[str, int]]:
    """缺陷捕获层级分布（R4 次指标「捕获前移」的底表；report 的堆叠图数据）。

    按 defects[] 引用的 source 归三层（自早到晚，见 CAPTURE_STAGES）：
      root          ← ws.last_defects（工作流内自检抓到）
      checking      ← final_review / delivery_gate（终审/交付闸抓到）
      merged_verify ← merge.verify（合并后复验抓到）
    计数对象 = 全部 run 的缺陷引用条数（含未交付 run——未交付的缺陷被
    更早抓到同样说明捕获前移）；未来新增的 source 落 other，不进三段
    堆叠但保留在 JSON 里（不静默丢账）。
    """
    stage_of = {"merge.verify": "merged_verify", "final_review": "checking",
                "delivery_gate": "checking", "ws.last_defects": "root"}
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        arm = str(r.get("arm") or "")
        cells = out.setdefault(arm, {s: 0 for s in CAPTURE_STAGES})
        cells.setdefault("other", 0)
        for d in (r.get("defects") or []):
            stage = stage_of.get(str(d.get("source") or ""), "other")
            cells[stage] = cells.get(stage, 0) + 1
    return out


def exclude_candidates(rows: list[dict], tries: int = 3) -> list[str]:
    """R3 剔除规则：任一臂 tries 次内全部 infra 失败的题 → 标记剔除候选。

    收割行带 infra_events 计数；一臂内 n<=tries 且全部 run 满足
    (未交付 且 infra_events>0) → 该题记入候选（是否剔除由分析者按账定夺，
    本工具只标记）。
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        groups.setdefault((str(r.get("task") or ""), str(r.get("arm") or "")),
                          []).append(r)
    flagged: set[str] = set()
    for (task, _arm), rs in groups.items():
        if len(rs) > tries:
            continue
        if all((not _passed(r)) and int(r.get("infra_events") or 0) > 0
               for r in rs):
            flagged.add(task)
    return sorted(flagged)


# ── SVG 生成（stdlib-only；坐标计算与字符串渲染分离，可测纯函数）──
# 确定性纪律：不含时间戳/随机元素——同输入逐字节同输出（report 产物可
# 复现、可 diff，论文重绘走 summary.json 的机读数字）。

_SVG_NS = "http://www.w3.org/2000/svg"
_SVG_COLORS = {"root": "#2a9d8f", "checking": "#e9c46a",
               "merged_verify": "#e76f51"}
_SVG_POINT = "#264653"
_SVG_BAR = "#457b9d"


def _xml_esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def scatter_coords(data: list[dict], *, w: int = 640, h: int = 420,
                   m: int = 56) -> list[dict]:
    """数据→像素坐标的纯计算（与 SVG 字符串渲染分离，可单测）。

    data: [{"arm": str, "x": float(token 中位), "y": float(first_pass)}]。
    域钉死：y∈[0,1]（比例的天然域，出界裁剪），x∈[0, max·1.15]
    （max≤0 兜底 1，单点不退化）——无随机元素，同输入恒同输出。
    """
    xmax = max((float(d.get("x") or 0.0) for d in data), default=0.0)
    xmax = xmax * 1.15 if xmax > 0 else 1.0
    x0, y0, x1, y1 = float(m), float(h - m), float(w - m), float(m)
    out = []
    for d in data:
        x = float(d.get("x") or 0.0)
        y = max(0.0, min(1.0, float(d.get("y") or 0.0)))
        cx = x0 + (x / xmax) * (x1 - x0)
        cy = y0 - y * (y0 - y1)
        out.append({"arm": str(d.get("arm") or ""), "x": x, "y": y,
                    "cx": round(cx, 1), "cy": round(cy, 1)})
    return out


def render_scatter_svg(pts: list[dict], *, w: int = 640, h: int = 420,
                       m: int = 56,
                       xlabel: str = "tokens per run (median, in+out)",
                       ylabel: str = "first-pass rate") -> str:
    """散点渲染（纯字符串组装）：输入必须是 scatter_coords 的像素坐标。"""
    x0, y0, x1, y1 = float(m), float(h - m), float(w - m), float(m)
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             f'<svg xmlns="{_SVG_NS}" width="{w}" height="{h}" '
             f'viewBox="0 0 {w} {h}" role="img">',
             f'  <title>cost-accuracy Pareto: {_xml_esc(xlabel)} vs '
             f'{_xml_esc(ylabel)}</title>',
             f'  <rect x="0" y="0" width="{w}" height="{h}" fill="#ffffff"/>']
    for v in (0.0, 0.25, 0.5, 0.75, 1.0):
        cy = y0 - v * (y0 - y1)
        parts.append(f'  <line x1="{x0:.1f}" y1="{cy:.1f}" x2="{x1:.1f}" '
                     f'y2="{cy:.1f}" stroke="#dddddd" stroke-width="1"/>')
        parts.append(f'  <text x="{m - 8:.1f}" y="{cy + 4:.1f}" '
                     f'text-anchor="end" font-size="12" fill="#333333">'
                     f'{v:.2f}</text>')
    parts.append(f'  <line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" '
                 f'y2="{y0:.1f}" stroke="#333333" stroke-width="1.5"/>')
    parts.append(f'  <line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x0:.1f}" '
                 f'y2="{y1:.1f}" stroke="#333333" stroke-width="1.5"/>')
    ymid = (y0 + y1) / 2.0
    parts.append(f'  <text x="{(x0 + x1) / 2.0:.1f}" y="{h - 12:.1f}" '
                 f'text-anchor="middle" font-size="13" fill="#333333">'
                 f'{_xml_esc(xlabel)}</text>')
    parts.append(f'  <text x="14" y="{ymid:.1f}" text-anchor="middle" '
                 f'font-size="13" fill="#333333" '
                 f'transform="rotate(-90 14 {ymid:.1f})">'
                 f'{_xml_esc(ylabel)}</text>')
    for p in pts:
        cx, cy = float(p["cx"]), float(p["cy"])
        label = f'{p["arm"]} ({p["x"]:.0f}, {p["y"]:.2f})'
        anchor = "end" if cx > w - 170 else "start"
        lx = cx - 10.0 if anchor == "end" else cx + 10.0
        parts.append(f'  <circle cx="{cx:.1f}" cy="{cy:.1f}" r="5" '
                     f'fill="{_SVG_POINT}"/>')
        parts.append(f'  <text x="{lx:.1f}" y="{cy - 10.0:.1f}" '
                     f'text-anchor="{anchor}" font-size="12" fill="#111111">'
                     f'{_xml_esc(label)}</text>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def bar_coords(data: list[dict], *, w: int = 640, h: int = 420,
               m: int = 56) -> list[dict]:
    """条形图坐标（纯计算）：value∈[0,1] → 底边对齐的像素矩形（出界裁剪）。"""
    n = max(1, len(data))
    plot_w, plot_h = float(w - 2 * m), float(h - 2 * m)
    bw = plot_w / n * 0.55
    out = []
    for i, d in enumerate(data):
        v = max(0.0, min(1.0, float(d.get("value") or 0.0)))
        cx = m + plot_w * (i + 0.5) / n
        bh = v * plot_h
        out.append({"arm": str(d.get("arm") or ""), "value": v,
                    "x": round(cx - bw / 2.0, 1), "y": round(h - m - bh, 1),
                    "w": round(bw, 1), "h": round(bh, 1)})
    return out


def render_bar_svg(bars: list[dict], *, w: int = 640, h: int = 420,
                   m: int = 56, title: str = "first-pass rate by arm",
                   ylabel: str = "first-pass rate") -> str:
    """条形渲染（纯字符串组装）：输入必须是 bar_coords 的像素矩形。"""
    y0, y1 = float(h - m), float(m)
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             f'<svg xmlns="{_SVG_NS}" width="{w}" height="{h}" '
             f'viewBox="0 0 {w} {h}" role="img">',
             f'  <title>{_xml_esc(title)}</title>',
             f'  <rect x="0" y="0" width="{w}" height="{h}" fill="#ffffff"/>']
    for v in (0.0, 0.5, 1.0):
        cy = y0 - v * (y0 - y1)
        parts.append(f'  <line x1="{m}" y1="{cy:.1f}" x2="{w - m}" '
                     f'y2="{cy:.1f}" stroke="#dddddd" stroke-width="1"/>')
        parts.append(f'  <text x="{m - 8}" y="{cy + 4:.1f}" text-anchor="end" '
                     f'font-size="12" fill="#333333">{v:.2f}</text>')
    parts.append(f'  <line x1="{m}" y1="{y0:.1f}" x2="{w - m}" y2="{y0:.1f}" '
                 f'stroke="#333333" stroke-width="1.5"/>')
    parts.append(f'  <text x="{w / 2.0:.1f}" y="20" text-anchor="middle" '
                 f'font-size="14" fill="#111111">{_xml_esc(title)}</text>')
    parts.append(f'  <text x="14" y="{(y0 + y1) / 2.0:.1f}" text-anchor="middle" '
                 f'font-size="12" fill="#333333" '
                 f'transform="rotate(-90 14 {(y0 + y1) / 2.0:.1f})">'
                 f'{_xml_esc(ylabel)}</text>')
    for b in bars:
        parts.append(f'  <rect x="{b["x"]:.1f}" y="{b["y"]:.1f}" '
                     f'width="{b["w"]:.1f}" height="{b["h"]:.1f}" '
                     f'fill="{_SVG_BAR}"/>')
        parts.append(f'  <text x="{b["x"] + b["w"] / 2.0:.1f}" '
                     f'y="{b["y"] - 6:.1f}" text-anchor="middle" '
                     f'font-size="12" fill="#111111">{b["value"]:.2f}</text>')
        parts.append(f'  <text x="{b["x"] + b["w"] / 2.0:.1f}" '
                     f'y="{y0 + 16:.1f}" text-anchor="middle" font-size="12" '
                     f'fill="#111111">{_xml_esc(b["arm"])}</text>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def stacked_coords(data: dict[str, dict[str, int]], *, w: int = 640,
                   h: int = 420, m: int = 56) -> dict:
    """三段堆叠坐标（纯计算）：{arm: {stage: count}} → 每臂一根柱。

    自下而上按 CAPTURE_STAGES（root→checking→merged_verify，捕获自早到晚）
    堆叠；高度按各臂缺陷引用总数线性缩放（max 兜底 1 防除零）。零计数的
    段不出矩形（确定性：段集合由输入决定）。
    """
    arms = sorted(data)
    totals = {a: sum(int((data[a] or {}).get(s) or 0) for s in CAPTURE_STAGES)
              for a in arms}
    tmax = max(totals.values(), default=0)
    tmax = tmax if tmax > 0 else 1
    scale = (h - 2.0 * m) / tmax
    n = max(1, len(arms))
    bw = (w - 2.0 * m) / n * 0.55
    segs = []
    for i, a in enumerate(arms):
        cx = m + (w - 2.0 * m) * (i + 0.5) / n
        y_cursor = h - m
        for s in CAPTURE_STAGES:
            c = int((data[a] or {}).get(s) or 0)
            if c <= 0:
                continue
            sh = c * scale
            y_cursor -= sh
            segs.append({"arm": a, "stage": s, "count": c,
                         "x": round(cx - bw / 2.0, 1), "y": round(y_cursor, 1),
                         "w": round(bw, 1), "h": round(sh, 1)})
    return {"arms": arms, "segments": segs, "totals": totals, "ymax": tmax}


def render_stacked_svg(st: dict, *, w: int = 640, h: int = 420, m: int = 56,
                       title: str = "defect capture stage distribution"
                       ) -> str:
    """堆叠渲染（纯字符串组装）：输入必须是 stacked_coords 的输出。"""
    y0 = float(h - m)
    ymax = int(st.get("ymax") or 1)
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             f'<svg xmlns="{_SVG_NS}" width="{w}" height="{h}" '
             f'viewBox="0 0 {w} {h}" role="img">',
             f'  <title>{_xml_esc(title)}</title>',
             f'  <rect x="0" y="0" width="{w}" height="{h}" fill="#ffffff"/>']
    step = max(1, math.ceil(ymax / 4))
    for v in range(0, ymax + 1, step):
        cy = y0 - v * ((h - 2.0 * m) / ymax)
        parts.append(f'  <line x1="{m}" y1="{cy:.1f}" x2="{w - m}" '
                     f'y2="{cy:.1f}" stroke="#dddddd" stroke-width="1"/>')
        parts.append(f'  <text x="{m - 8}" y="{cy + 4:.1f}" text-anchor="end" '
                     f'font-size="12" fill="#333333">{v}</text>')
    parts.append(f'  <line x1="{m}" y1="{y0:.1f}" x2="{w - m}" y2="{y0:.1f}" '
                 f'stroke="#333333" stroke-width="1.5"/>')
    parts.append(f'  <text x="{w / 2.0:.1f}" y="20" text-anchor="middle" '
                 f'font-size="14" fill="#111111">{_xml_esc(title)}</text>')
    for seg in st.get("segments") or []:
        color = _SVG_COLORS.get(str(seg["stage"]), "#888888")
        parts.append(f'  <rect x="{seg["x"]:.1f}" y="{seg["y"]:.1f}" '
                     f'width="{seg["w"]:.1f}" height="{seg["h"]:.1f}" '
                     f'fill="{color}"/>')
    totals = st.get("totals") or {}
    coords = {a: m + (w - 2.0 * m) * (i + 0.5) / max(1, len(st.get("arms") or [1]))
              for i, a in enumerate(st.get("arms") or [])}
    for a, t in sorted(totals.items()):
        cx = coords.get(a, m)
        parts.append(f'  <text x="{cx:.1f}" y="{y0 + 16:.1f}" '
                     f'text-anchor="middle" font-size="12" fill="#111111">'
                     f'{_xml_esc(a)} ({t})</text>')
    lx = w - m - 168
    for j, s in enumerate(CAPTURE_STAGES):
        ly = 34 + j * 18
        parts.append(f'  <rect x="{lx}" y="{ly}" width="12" height="12" '
                     f'fill="{_SVG_COLORS[s]}"/>')
        parts.append(f'  <text x="{lx + 18}" y="{ly + 10}" font-size="12" '
                     f'fill="#111111">{s}</text>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"
