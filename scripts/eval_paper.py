#!/usr/bin/env python3
"""eval_paper —— paper-2027 P1 主实验评测器（预注册协议 PREREGISTRATION.md 的落地）。

干什么
------
把协议 R2 变体矩阵逐 run 执行、按 R6 运行纪律收割、按 R4 指标汇总：

    python3 scripts/eval_paper.py run --task <tasks.json> --arm Q1 --k 2 \
        [--executor live|fake] [--budget-tokens N] [--out <runs.jsonl>]
    python3 scripts/eval_paper.py run-matrix --task <tasks.json> \
        --arms Q1 --k 5 [--budget-tokens N] [--executor live|fake] \
        [--out <runs.jsonl>]
    python3 scripts/eval_paper.py preflight --task <tasks.json> --arm Q1 \
        --executor live --budget-tokens N --budget-wall-s S \
        --budget-tool-calls N [--json]   # live pilot 就绪检查（见下）
    python3 scripts/eval_paper.py collect --runs <runs.jsonl> [--base C0] [--json]
    python3 scripts/eval_paper.py power --p0 0.6 --p1 0.3 [--n 50]   # --k 同义
    python3 scripts/eval_paper.py report --runs <runs.jsonl> --outdir <dir> \
        [--base C0] [--k 5]
    python3 scripts/eval_paper.py annotate --runs <runs.jsonl> --out <csv>
    python3 scripts/eval_paper.py annotate --check <csv>

协议映射（docs/research/paper-2027/PREREGISTRATION.md）
----------------------------------------------------
R2 变体矩阵 → 臂配置：
  S0  单 agent 经典臂：**已于 2026-11-19 随经典管道退役**。历史数据仍可
      collect/report；新执行显式 RetiredArmError，禁止改标 R1 充当基线。
  C0  平铺 MAS 经典臂：**已于 2026-11-19 随 epic/经典管道退役**。历史数据
      仍可 collect/report；新执行显式 RetiredArmError。
  R1  递归+契约：历史对照臂，staged config 固定 unit.engine=legacy →
      unit_runner。legacy 引擎已删除，新执行显式退役报错，只留历史数据。
  Q1  现役 Quad 臂（唯一可新跑的臂）：intake.submit 建 Quad Topic（临时
      store）→ quad_runner 推进 → 隐藏验收（task.hidden_acceptance，
      不进 goal/计划/prompt）后置执行 → 账本行含 tokens/wall_s/tool_calls
      与同预算字段 budget{tokens,wall_s,tool_calls}。fake 模式用确定性
      fake llm/session/checker 注入 QuadContext 真推进全链，行内
      mode=fake / capability_claim=false——只验证 harness 与账本形状，
      **不是真实能力分数**；live 模式走 default_context 真供给。
  S1  单 lead 现役基线臂：同一 session driver/供给/沙箱/总预算，
      一个 lead 会话循环自检迭代，无分解无 checker。与 Q1 同 staged
      config（臂间唯一差异 = 编排），equal-budget 对照的对照组。
  R0  递归−契约（消融）：**不可行，显式 NotImplementedError，待 B3**。
      核对结论（HEAD 78802db）：`unit.contracts` 在 flow 层没有任何消费者
      （全仓 grep 只有 limits.py 的闸读它）；容器路径无条件跑契约事务
      （unit_runner._h_interface_refining 提案→校验→commit），且
      _h_execution_dispatching.ready() 硬性要求每个消费边
      bb.read_current(key) 已 committed 才派发——config-only 关不掉。
      协议 R2 的备案近似（「契约闸退化为警告模式」）同样需要改 unit_runner
      代码，归 B3。论文按协议如实声明。

R6 运行纪律：
  · 预算帽：run 前 --budget-tokens（缺省取该臂 limits.json 的
    unit.topic_max_tokens，0=不限）写入臂 overlay；**帽由评测器自己执法**——
    系统侧的 budget 消费者（budget_tick）属 B3（当前 HEAD 的 budget 首戳
    只记账不执法），评测器在每个推进步边界读 sessions 水位（token_mark
    同口径），in+out ≥ 帽 → 终止该 run、censored=true 如实入账，不删除。
  · 失败不重跑：每个 run 一次机会，工具不做重试。
  · 运行数据只追加 runs.jsonl（append-only），collect 只读。

R8.3 供给漂移防线：每 run 前后快照该臂 staged config 的 model-rank.json
  sha256 → config_sha / config_sha_post 两列入行。

R4 成本口径：sessions 总表（in/out/cache_read 分列）为主账，calls.jsonl
  仅作调用数与失败率辅助——与 B0a U7 拍板一致。

E2 扩展（在 run/collect/annotate 之上，不改既有行为）
----------------------------------------------------
run-matrix：全矩阵驱动（tasks×arms×k 笛卡尔积）——①断点续跑：读已有
  runs.jsonl 的 (task,arm,k) 格，已完成的跳过（R6 失败不重跑：续跑只补
  没跑过的格，已跑过的格哪怕失败也绝不重试）；②每 run 独立子进程失败
  隔离（一格崩不炸矩阵，崩格记缺）；③逐格进度到 stderr；④结束打汇总。
  R0 臂保持 run 子命令同语义（NotImplementedError → rc=2）。
统计扩展（collect 内）：①配对置换检验（同题跨臂配对、符号翻转置换、
  10k 置换、seed 钉死、双侧 p；R5 纪律——只对主指标 escaped 报 p，次指标
  不做 p 声明）；②配对 Cohen's d（d_z=均差/差值标准差）；③功效分析辅助
  `power --p0 --p1 [--n]`（两比例检验每臂所需 n 的正态近似，α=0.05 双侧/
  power=0.8 钉死为预注册口径）；④collect 透视带逃逸率原始分子/分母
  （esc_num/esc_den）——MAST 标注前的机械口径透明化。
report：runs.jsonl → 论文级材料到 --outdir：main.tex（booktabs 主表：
  臂×{first_pass+CI, 逃逸率+CI, token 均值/中位, pass^k}，基线臂 \textbf）、
  ablation.tex（消融表骨架，R0 缺席时注释行占位并注明）、三张 stdlib SVG
  （cost-accuracy Pareto 散点/消融条形/缺陷捕获层级三段堆叠——坐标计算与
  SVG 字符串渲染分离的可测纯函数，输出确定性：无时间戳无随机）、
  summary.json（机读全部数字，供论文重绘）。

隔离与控制变量
--------------
每 run：fresh AGENT_STACK_HOME（tempfile）+ 该臂 config overlay（staged 副本，
不动仓库 config）+ **供给池共享**：模型池/供给配置从主 HOME 的仓库 config/
整目录复制（models.json/model-rank.json/model-supply.json/providers.json/
stack.env/life.json 等）——供给池共享 = 控制变量（臂间唯一允许差异 =
R2 变体开关），同池同闸同限额，臂间 token 差才可归因于编排层。
会话账（state.db）按 cwd 前缀归因：经典链 <topics>/<topic>、容器链
<worktrees>/<root>/main（B0a 报告的 worktrees/<topic> 前缀法）。

执行器两模式
------------
live：真供给，intake.submit → runner.step/unit_runner.step 逐相位推进，
  每步边界过预算帽。代码路径完整、真跑会烧真额度——**pilot 才启用**，
  测试与 CI 一律 fake（本文件在 tests/unit/test_eval_paper.py 全程离线）。
fake：接管 gateways.model.complete_json + agents.session 执行器 + 会话租约
  LLM，零模型调用全链离线。R1 剧本由 task spec 的 artifacts/acceptance
  机械生成单原子容器计划（executor 真写文件、verify 命令真跑）；S0/C0
  不再提供执行剧本。缺剧本的 kind 直接抛——宁可红也不许静默漂移。

tasks.json 形状（R3 适配器交付物：goal/acceptance/预算帽）
--------------------------------------------------------
    {"tasks": [{
        "id": "q1",
        "goal": "……",
        "acceptance": {"verify_commands": ["test -s report.md && …"]},
        "artifacts": [{"path": "report.md", "content": "……"}],   # fake 剧本用
        "delivery": {"acceptance": [...]},                        # 可选交付契约
        "finding_id": "paper-f1",                                 # 可选：跳过探索
        "budget_tokens": 5000000                                  # 可选逐题帽
    }]}

live 模式进程模型：`run` 子命令对每个 run 重开一个子进程
（--_run-one 隐藏子命令），env 级 fresh HOME 天然隔离 config 模块全局、
并让会话子进程继承同一份 HOME——pilot 在常驻系统旁边跑也不串账。
fake 模式同走该路径；测试另有进程内 run_one() 直调（隔离靠模块属性
重绑+还原，语义与子进程等价）。

真实 pilot 准备（preflight + equal-budget 报告口径）
----------------------------------------------------
`preflight`（函数 live_preflight）是 Q1 live 的确定性就绪检查，逐项
点名、缺项 fail-closed：agent 后端可用（agents.shell.backend_status）、
模型供应探活（pick 计划/审查模型 + gateway health 真探一次，极短补全）、
预算参数齐全为正（tokens/wall_s/tool_calls 逐题解析，live 不接受
"不限/靠 limits 默认"）、每题隐藏验收存在且未泄漏进 goal、token usage
接缝可用（usage.token_mark/tokens_since_mark/tokens_known 形状自检）、
供给 config 文件齐。executor=fake 时明确标注 mode=fake /
live_ready=false / capability_claim=false，绝不冒充 live 就绪。
`run`/`run-matrix`/`run_one` 的 live 路径强制先过 preflight，不过不跑
（父进程过一遍并把结果嵌进 spec，子进程校验嵌套结果与任务/预算匹配；
直调 run_one 无嵌套结果时自己跑一遍）。

报告口径（quad_bench.equal_budget_audit 单一事实源）：collect/report
生成前强制审计——fake/未知行混入 live、或已知 budget_tokens 同题各臂
不一致 → 拒绝出结论（rc=2，不写产物）；capability_claim 仅当全部行
live + 同预算（已知正数且一致）+ 隐藏验收逐行齐全时为 true，其余
（纯 fake、预算未知、隐藏验收缺失）只出描述性汇总并逐条列
withheld 原因。单行 capability_claim 恒 false——同预算是跨臂属性，
只能由报告层判定。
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

_SELF = Path(__file__).resolve()
# 与 eval_scripted.py/lint.py 同款 sys.path 手术（先移除再置顶）：site-packages
# 的 .pth 会把主仓 src 追加在 sys.path 末尾，worktree 的 editable 安装指向
# 的路径按字母序更靠前——"已在就跳过"会让本仓 src 被劫持（2026-11-16 实锤）。
_SRC = _SELF.parents[1] / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))

REPO = _SELF.parents[1]

# equal-budget 报告口径的单一事实源在 quad_bench（纯 stdlib，import 轻）；
# 本文件只复用，不另写一份判定，避免两处口径漂移。
from agent_stack.flow.quad_bench import (  # noqa: E402
    ReportRefusedError, equal_budget_audit, require_reportable)
#: R8.3 供给表快照的对象（协议点名的文件）。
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
DEFAULT_OUT = str(Path.home() / "life" / "eval" / "paper" / "runs.jsonl")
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


# ── 纯指标函数（R4/R5；全部可离线单测）────────────────────────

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


# ── 臂配置（R2）───────────────────────────────────────────────

def arm_intake_cutover(arm: str) -> bool:
    """Q1/R1=true（R1 新执行在 _submit 处退役报错）；S0/C0 经典执行已
    退役；R0 仍需 B3 契约旁路。"""
    if arm in ("R1", "Q1", "S1"):
        return True
    if arm in ("S0", "C0"):
        raise RetiredArmError(_RETIRED_MSG.format(arm=arm))
    if arm == "R0":
        raise R0NotImplemented(_R0_MSG)
    raise ValueError(f"未知臂 {arm!r}（可选：{'/'.join(ARMS)}）")


_RETIRED_MSG = (
    "{arm} 依赖的单工作流/epic 经典管道已于 2026-11-19 退役；"
    "不得把 R1 容器运行改标成经典基线。该臂仅保留历史 runs.jsonl 的"
    "collect/report 支持，新执行请使用现役 Quad 臂 Q1。")


_R0_MSG = (
    "R0（递归−契约消融）在 HEAD 78802db 不可行：unit.contracts 在 flow 层无"
    "消费者，unit_runner 容器路径硬编码契约事务且 execution_dispatching "
    "ready() 硬性要求契约 committed——config-only 关不掉，协议 R2 的"
    "「警告模式」近似也要改 unit_runner 代码。待 B3 落地契约旁路后再启用该臂。")


def apply_arm_overlay(limits_doc: dict, arm: str,
                      budget_tokens: int | None) -> dict:
    """在 limits.json 副本上落该臂 overlay（返回新 dict，不改入参）。

    预算帽（R6）：budget_tokens 给定且 >0 → unit.topic_max_tokens 覆盖；
    帽写进 config 是为了账面一致（容器链的首戳预算账从这里读），真正的
    执法在评测器 watchdog（系统侧消费者属 B3）。
    """
    if arm == "R0":
        raise R0NotImplemented(_R0_MSG)
    doc = json.loads(json.dumps(limits_doc, ensure_ascii=False))
    unit = doc.get("unit") if isinstance(doc.get("unit"), dict) else {}
    unit["intake_cutover"] = arm_intake_cutover(arm)
    if budget_tokens is not None and int(budget_tokens) > 0:
        unit["topic_max_tokens"] = int(budget_tokens)
    doc["unit"] = unit
    return doc


# ── config staging（隔离 + 供给池共享）────────────────────────

from paper_common import sha256_file as _sha256_file  # 共享助手（paper_common，lint dup 闸）

def stage_config(repo_root: Path, cfg_dir: Path, arm: str,
                 budget_tokens: int | None, *, offline: bool) -> tuple[str, str]:
    """把仓库 config/ 整目录复制进 run 的 staged config 并落臂 overlay。

    模型池/供给配置（models.json / model-rank.json / model-supply.json /
    providers.json / stack.env / life.json …）**原样共享** = 控制变量；
    只允许 limits.json 承载臂差异。返回 (config_sha, config_sha_post) 的
    前半——供给表（model-rank.json）sha 在 overlay 后计算。

    offline=True（fake 执行器）：providers 的 key_file 重定向到临时副本、
    stack.env 写离线假密钥（密钥永不被用，complete_json 已被剧本接管）、
    model-rank.json 顶部插固定裁判/生产者条目——与 eval_scripted.offline_config
    同思路（那边还有 golden 双轨专用条目，这里是评测专用，两份各自显式）。
    """
    src = repo_root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.glob("*.json")):
        shutil.copyfile(p, cfg_dir / p.name)
    env_src = src / "stack.env"
    if offline:
        reg = json.loads((cfg_dir / "providers.json").read_text(encoding="utf-8"))
        keys = []
        for name, spec in (reg.get("providers") or {}).items():
            ke = str(spec.get("key_env") or "")
            if ke:
                keys.append(f"{ke}=offline-eval-key")
            kf = spec.get("key_file")
            if isinstance(kf, dict) and kf.get("path"):
                path = cfg_dir / f"{name}-auth.json"
                fld = str(kf.get("field") or "access_token")
                path.write_text(json.dumps({fld: "offline-eval-key"}),
                                encoding="utf-8")
                kf["path"] = str(path)
        (cfg_dir / "providers.json").write_text(
            json.dumps(reg, ensure_ascii=False), encoding="utf-8")
        (cfg_dir / "stack.env").write_text("\n".join(keys) + "\n",
                                           encoding="utf-8")
        rank = cfg_dir / RANK_FILE
        d = json.loads(rank.read_text(encoding="utf-8"))
        entries = list(d.get("entries") or [])
        entries.insert(0, {
            "model": "paper-eval-auditor", "provider": "gateway",
            "group": "paperevalauditor", "score": 99.0,
            "score_src": "paper-eval", "family": "paper-eval-aud",
            "tier": "strong", "free": True, "alive": True, "state": "ok",
            "source": "paper-eval",
            "note": "eval_paper fake 固定裁判（score 99，仅存在于 staged 副本）"})
        entries.insert(1, {
            "model": "paper-eval-producer", "provider": "gateway",
            "group": "paperevalproducer", "score": 20.0,
            "score_src": "paper-eval", "family": "paper-eval-prod",
            "tier": "light", "free": True, "alive": True, "state": "ok",
            "source": "paper-eval",
            "note": "eval_paper fake 固定生产者（score 20，仅供家族解析）"})
        d["entries"] = entries
        rank.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    elif env_src.is_file():
        # live：密钥原样进 staged 副本（网关/上游要用真供给）。
        shutil.copyfile(env_src, cfg_dir / "stack.env")
    priv_src = src / "private" / "secrets.env"
    if not offline and priv_src.is_file():
        (cfg_dir / "private").mkdir(exist_ok=True)
        shutil.copyfile(priv_src, cfg_dir / "private" / "secrets.env")
    limits_doc = json.loads((cfg_dir / "limits.json").read_text(encoding="utf-8"))
    overlay = apply_arm_overlay(limits_doc, arm, budget_tokens)
    # 论文 R1 是历史“递归+契约”对照，固定旧契约引擎；Q1 是现役 Quad 臂。
    overlay.setdefault("unit", {})["engine"] = (
        "quad" if arm in ("Q1", "S1") else "legacy")
    (cfg_dir / "limits.json").write_text(
        json.dumps(overlay, ensure_ascii=False, indent=1), encoding="utf-8")
    sha = _sha256_file(cfg_dir / RANK_FILE)
    return sha, sha


# ── 计量收割（R4 成本口径 + cwd 前缀归因）─────────────────────

def state_dbs_under(home: Path) -> list[Path]:
    """与 config.state_dbs() 同布局（config.py:69），但锚定给定 HOME。

    为什么不用 config.state_dbs()：那个读 config.HERMES 模块全局（import 时
    定死），评测器的每 run fresh HOME 需要显式传——主库 + profiles/* 的库
    全要扫（漏 profile 库 = token 恒 0，config.py 的实测教训）。
    """
    hermes = home / ".hermes"
    out = [hermes / "state.db"]
    prof = hermes / "profiles"
    if prof.is_dir():
        out += sorted(p / "state.db" for p in prof.iterdir()
                      if (p / "state.db").exists())
    return [p for p in out if p.exists()]


def usage_since_mark(home: Path, mark_rowid: int,
                     cwd_prefixes: list[str]) -> dict:
    """水位之后新增会话的用量；cwd_prefixes 非空时按前缀归因。

    与 usage.tokens_since_mark（usage.py:52）同一 SQL 口径，多了
    cache_read 拆列（R4 的成本口径）。注意：cwd 前缀归因只覆盖**在题
    工作区/worktree 里跑的会话**——指挥进程内直发的 planner/checker 模型
    调用在真系统里 cwd 不带题前缀，会被前缀滤掉；预算帽因此用
    usage_since_mark_global（全量口径）执法，收割行用前缀口径（协议
    点名的 worktrees/<topic> 归因法）。空前缀 = 全量（fresh HOME 里
    该 run 是唯一租户，全量就是它的全部消耗）。
    """
    agg = {"in_tok": 0, "out_tok": 0, "cache_read": 0, "calls": 0, "n": 0}
    if cwd_prefixes:
        cond = " or ".join(["cwd like ?"] * len(cwd_prefixes))
        sql = ("select coalesce(sum(input_tokens),0),"
               " coalesce(sum(output_tokens),0),"
               " coalesce(sum(cache_read_tokens),0),"
               " coalesce(sum(api_call_count),0),"
               f" count(*) from sessions where rowid > ? and ({cond})")
        params: tuple = (mark_rowid, *(f"{p}%" for p in cwd_prefixes))
    else:
        sql = ("select coalesce(sum(input_tokens),0),"
               " coalesce(sum(output_tokens),0),"
               " coalesce(sum(cache_read_tokens),0),"
               " coalesce(sum(api_call_count),0),"
               " count(*) from sessions where rowid > ?")
        params = (mark_rowid,)
    for db in state_dbs_under(home):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute(sql, params).fetchone()
            c.close()
            agg["in_tok"] += int(r[0])
            agg["out_tok"] += int(r[1])
            agg["cache_read"] += int(r[2])
            agg["calls"] += int(r[3])
            agg["n"] += int(r[4])
        except Exception as exc:  # noqa: BLE001（单库读不动 = 该库按 0 计并出声，usage.tokens_since_mark 同宽容）
            print(f"  (usage) {db} 读不动：{type(exc).__name__}",
                  file=sys.stderr)
            continue
    return agg


def usage_since_mark_global(home: Path, mark_rowid: int) -> dict:
    """全量口径（不滤 cwd）——R6 预算帽的执法读数。"""
    return usage_since_mark(home, mark_rowid, [])


def calls_window(home: Path, t0: float, t1: float) -> dict:
    """calls.jsonl 在 [t0,t1] 窗口内的调用数与失败率（辅助口径，B0a U7）。
    local=1（rateplan 闸拦下、没发上游）与探活行不计——usage.today 同口径。
    """
    from agent_stack.ports import state as PSTATE
    try:
        rows = PSTATE.JsonState(home / ".hermes" / "state" / "llm") \
            .read_lines("calls.jsonl")
    except Exception as exc:  # noqa: BLE001（账读不到 = 空窗口，不拦收割）
        print(f"  (calls) 账读不到：{type(exc).__name__}", file=sys.stderr)
        rows = []
    live = [r for r in rows
            if t0 <= float(r.get("ts") or 0) <= t1
            and not r.get("probe") and not r.get("local")]
    n = len(live)
    fail = sum(1 for r in live if not r.get("ok"))
    return {"calls": n, "fail": fail,
            "fail_rate": round(fail / n, 4) if n else None}


def fake_usage_row(home: Path, cwd: str, model: str, i: int) -> None:
    """fake 执行器的计量注入：一次 scripted 调用 = 一行会话账 + 一行调用账。

    写进 run 自己的 fresh HOME（.hermes/state.db 与 calls.jsonl），列名与
    真库一致——收割侧的 SQL/前缀归因代码走的是**真路径**。token 数按
    调用序号确定性生成（测试断言可复算），量级贴近真实小会话。
    """
    hermes = home / ".hermes"
    hermes.mkdir(parents=True, exist_ok=True)
    db = hermes / "state.db"
    c = sqlite3.connect(str(db))
    c.execute(
        "create table if not exists sessions ("
        " id text primary key, started_at real, ended_at real,"
        " model text, input_tokens integer default 0, output_tokens integer default 0,"
        " cache_read_tokens integer default 0, cache_write_tokens integer default 0,"
        " api_call_count integer default 0, cwd text)")
    in_tok = 1200 + 13 * i
    out_tok = 380 + 7 * i
    cache = 900 + 11 * i
    c.execute(
        "insert or replace into sessions (id, started_at, ended_at, model,"
        " input_tokens, output_tokens, cache_read_tokens, api_call_count, cwd)"
        " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f"fake-{i}", time.time(), time.time(), model,
         in_tok, out_tok, cache, 1, cwd))
    c.commit()
    c.close()
    from agent_stack.ports import state as PSTATE
    PSTATE.JsonState(hermes / "state" / "llm").append("calls.jsonl", {
        "ts": time.time(), "attempt_id": f"fake-{i}", "model": model,
        "prov": "paper-eval", "agent": "fake", "kind": "chat", "ok": 1,
        "ms": 10, "err": "", "probe": 0, "in_tok": in_tok, "out_tok": out_tok,
        "local": 0, "token_usage_known": 1,
        "operation_id": "", "operation_attempt": 0})


# ── fake 剧本注入面（eval_scripted 同族）──────────────────────

def fake_scripts_for(task: dict) -> dict:
    """生成 R1 单原子容器剧本：executor 真写 artifacts，验收命令真跑。"""
    arts = list(task.get("artifacts") or
                [{"path": "report.md",
                  "content": f"# {task.get('id', 'task')} 交付\n\n正文。\n"
                             f"\n## 验证结论\n验收命令按剧本通过。\n"}])
    paths = [str(a.get("path") or f"artifact-{i}.txt")
             for i, a in enumerate(arts)]
    verifies = [str(v) for v in
                ((task.get("acceptance") or {}).get("verify_commands") or [])]
    if not verifies:
        # 无验收命令的题：兜底必须是**能失败**的产物存在检查——恒真
        # "true" 会被 C1 判无效命令打回，fake 全链假失败（minimal 题实测）。
        verifies = [f"test -s {p}" for p in paths]
    plan = {
        "skeleton": {"artifacts": [
            {"id": "a1", "producer": "u1", "kind": "doc",
             "depends_on": [], "write_set": paths, "satisfies": ["req-1"],
             "scope": "internal"},
        ]},
        "units": [
            {"unit_kind": "workstream", "name": "u1",
             "goal": str(task.get("goal") or ""),
             "contract_key": "iface-main", "acceptance": verifies,
             "write_set": paths,
             "irreducible_reason": "单个原子交付，验收可独立运行",
             "depends_on": []},
        ],
        "requirements": ["req-1"],
    }
    verdict = json.dumps({"verdict": "pass", "confidence": 1.0,
                          "reasons": ["paper-eval 剧本：终审复核通过"]},
                         ensure_ascii=False)
    return {
        "plan": plan,
        "review": {"verdict": "pass", "confidence": 1.0,
                   "reasons": ["paper-eval 剧本：闸门复核通过"]},
        "macro": {"subdivide": False, "reason": "单原子任务无需细分", "children": []},
        "sessions": {
            "executor": {
                "out": "paper-eval 剧本：产物已写出\nDONE",
                "writes": {a["path"]: str(a.get("content") or "")
                           for a in arts},
            },
            "assembler": {
                "out": "paper-eval 剧本：汇总完成\nDONE",
                "writes": {"ASSEMBLY-REPORT.md":
                           "# 汇总报告\n\n## 验证\n"
                           "集成验证通过：产物已合并，验收命令通过。\n"},
            },
            "checker": {"out": verdict},
        },
    }


class PaperScriptedGateway:
    """接管 gateways.model.complete_json（planner/闸/容器 head planner 共用缝）。

    分派次序：(kind, agent) 命中剧本 → kind 命中；其余直接抛——
    回放/评测宁可红也不许静默漂移（eval_scripted 同纪律）。
    每次调用写一行 fake 计量（sessions + calls.jsonl）。
    """

    def __init__(self, scripts: dict, home: Path, counters: dict):
        self.scripts = scripts
        self.home = home
        self.counters = counters

    def complete_json(self, prompt, **kw):
        kind = str(kw.get("kind") or "")
        agent = str(kw.get("agent") or "")
        self.counters["model_calls"] = self.counters.get("model_calls", 0) + 1
        i = int(self.counters["model_calls"])
        cwd = str(self.counters.get("cwd_attribution") or self.home)
        fake_usage_row(self.home, cwd, agent, i)
        spec = (self.scripts.get("by_agent") or {}).get(agent)
        if spec is not None:
            return json.loads(json.dumps(spec))
        if kind in self.scripts:
            return json.loads(json.dumps(self.scripts[kind]))
        raise RuntimeError(
            f"paper-eval 剧本没有 kind={kind!r}（agent={agent!r}）的应答")


class PaperScriptedRunner:
    """接管 agents.session 执行器：按 AGENT_STACK_SELF 角色分派剧本并写产物；
    会话级的 fake 计量以会话 cwd 落账（cwd 前缀归因的真路径）。"""

    def __init__(self, scripts: dict, home: Path, counters: dict):
        self.scripts = scripts
        self.home = home
        self.counters = counters

    def __call__(self, cmd, cwd, env, timeout=0, since=None, session_id=""):
        role = str((env or {}).get("AGENT_STACK_SELF") or "")
        spec = (self.scripts.get("sessions") or {}).get(role)
        if spec is None:
            raise RuntimeError(f"paper-eval 剧本没有角色 {role!r} 的会话脚本")
        self.counters["sessions"] = self.counters.get("sessions", 0) + 1
        i = int(self.counters["sessions"])
        fake_usage_row(self.home, str(cwd), "paper-eval-producer", i)
        for rel, content in (spec.get("writes") or {}).items():
            f = Path(cwd) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(str(content), encoding="utf-8")
        return 0, str(spec.get("out") or "")


class PaperFakeLeaseLLM:
    """session.set_llm 注入的最小租约策略（eval_scripted.FakeLeaseLLM 同形状）：
    acquire 恒返固定生产者名——终审要求已知生产者家族，名字经 staged
    model-rank.json 里的 paper-eval-producer 条目解析。"""

    def acquire(self, hold_key, **kw):
        return {"model": "paper-eval-producer"}

    def renew(self, hold_key):
        return True

    def report_failure(self, model, provider, reason):
        print(f"  (paper-eval) report_failure {model}: {str(reason)[:80]}",
              file=sys.stderr)


# ── 每 run 隔离上下文 ─────────────────────────────────────────

_ENV_KEYS = ("HOME", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE", "AGENT_STACK_TEST", "AGENT_STACK_LESSONS",
             "AGENT_STACK_STRATEGY", "AGENT_STACK_SUPPLY_JITTER",
             "AGENT_STACK_VERIFY_FALSIFY", "AGENT_STACK_WORKTREES",
             "AGENT_STACK_COMPLEXITY_GATE", "AGENT_STACK_ALLOW_LEGACY_INTAKE")


@contextmanager
def run_env(tmp: Path, *, executor: str, repo_root: Path):
    """fresh HOME + 模块属性重绑（config/limits/usage）+ wiring 还原。

    与 eval_scripted.replay_env 同族，差异：① AGENT_STACK_ROOT 显式指向
    真仓库——roles/*.md 提示词经 runtime.paths.stack_root() 在调用时读 env，
    live 模式缺提示词是真实质量损失（fake 模式剧本不消费提示词，无害）；
    ② config 模块的 HOME/TOPICS/LIFE/HERMES/CONFIG 六个模块全局一并重绑
    （usage/会话账的路径锚点）；③ limits.LIMITS_FILE 重绑到 staged overlay
    （limits.py 用文件位置自己算根，不吃 config.CONFIG）；④ live 模式不设
    AGENT_STACK_TEST（真跑不得走测试豁免），fake 模式设 1。
    """
    offline = executor == "fake"
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    tmp.mkdir(parents=True, exist_ok=True)
    queue = tmp / ".hermes" / "autonomous" / "message_queue"
    os.environ["HOME"] = str(tmp)
    os.environ["AGENT_STACK_HOME"] = str(tmp)
    os.environ["AGENT_STACK_ROOT"] = str(repo_root)
    os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life")
    os.environ["AGENT_STACK_QUEUE"] = str(queue)
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(tmp / "life" / "handoffs")
    os.environ["AGENT_STACK_WORKTREES"] = str(tmp / "builder" / "worktrees")
    os.environ["AGENT_STACK_PROFILE"] = "test" if offline else "prod"
    # R1 是历史 unit_runner 对照臂：评测器显式允许旧引擎受理，
    # 生产入口的 Quad-Step 闸不受影响。
    os.environ["AGENT_STACK_ALLOW_LEGACY_INTAKE"] = "1"
    for k, v in (("AGENT_STACK_TEST", "1" if offline else None),
                 ("AGENT_STACK_LESSONS", "0"),
                 ("AGENT_STACK_STRATEGY", "0"),
                 ("AGENT_STACK_SUPPLY_JITTER", "0"),
                 ("AGENT_STACK_VERIFY_FALSIFY", "0"),
                 ("AGENT_STACK_COMPLEXITY_GATE", None)):
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    for d in (tmp / "topics", queue, tmp / "life" / "handoffs"):
        d.mkdir(parents=True, exist_ok=True)
    from agent_stack import config as CFG
    from agent_stack import wiring
    from agent_stack import limits as LIM
    from agent_stack.core import execution as EXEC
    saved_cfg = {k: getattr(CFG, k) for k in
                 ("HOME", "STACK", "TOPICS", "LIFE", "HERMES", "CONFIG")}
    saved_limits = LIM.LIMITS_FILE
    saved_exec_cache = EXEC._CACHE
    saved_usage = None
    try:
        from agent_stack.gateways.model import usage as USG
        saved_usage = USG.STORE
    except Exception as exc:  # noqa: BLE001（usage 不可用 = 计量侧降级，live 收割另有 sqlite 直读）
        print(f"  (usage) import 失败：{type(exc).__name__}", file=sys.stderr)
    # config 的六个根锚全部指到 tmp（原值只用于还原）；STACK 指向 tmp 下
    # 不存在的路径没关系——CONFIG 单独指 tmp/config，消费方读的是 CONFIG。
    CFG.CONFIG = tmp / "config"
    CFG.HOME = tmp
    CFG.STACK = tmp / "agent-stack"
    CFG.TOPICS = tmp / "topics"
    CFG.LIFE = tmp / "life"
    CFG.HERMES = tmp / ".hermes"
    LIM.LIMITS_FILE = CFG.CONFIG / "limits.json"
    LIM._MERGED.clear()
    # fake 评测器使用注入式会话执行器，不产生 Hermes state.db；
    # 关闭 OS 沙箱（live 模式保持真实 runtime 配置）。
    EXEC._CACHE = ({"engine": "hermes", "sandbox": "off",
                    "session_id_regex": ""} if offline else None)
    wiring.install(os.environ["AGENT_STACK_PROFILE"], home=tmp)
    try:
        yield tmp
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in saved_cfg.items():
            setattr(CFG, k, v)
        LIM.LIMITS_FILE = saved_limits
        LIM._MERGED.clear()
        EXEC._CACHE = saved_exec_cache
        if saved_usage is not None:
            try:
                from agent_stack.gateways.model import usage as USG
                USG.STORE = saved_usage
            except Exception as exc:  # noqa: BLE001（还原失败要出声，不静默吞）
                print(f"  (usage) 还原失败：{type(exc).__name__}",
                      file=sys.stderr)
        wiring.install("prod")


# ── 执行器 ────────────────────────────────────────────────────

def _budget_cap(budget_tokens: int | None, home: Path) -> int | None:
    """run 的 token 帽（R6）：CLI >0 优先，否则 staged limits 的
    topic_max_tokens（0=未配=不限）。返回 None 表示不限。"""
    if budget_tokens is not None and int(budget_tokens) > 0:
        return int(budget_tokens)
    try:
        doc = json.loads((home / "config" / "limits.json")
                         .read_text(encoding="utf-8"))
        v = int(((doc.get("unit") or {}).get("topic_max_tokens")) or 0)
        return v if v > 0 else None
    except Exception as exc:  # noqa: BLE001（limits 读不到 = 不设帽并出声，不静默）
        print(f"  (budget) limits 读不到：{type(exc).__name__}", file=sys.stderr)
        return None


def _mark_rowid(home: Path) -> int:
    """运行前 token 水位（usage.token_mark 同口径，但按显式 HOME）。"""
    mark = 0
    for db in state_dbs_under(home):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            r = c.execute("select coalesce(max(rowid),0) from sessions") \
                .fetchone()
            c.close()
            mark = max(mark, int(r[0]))
        except Exception as exc:  # noqa: BLE001（库还没有 = 水位 0）
            print(f"  (usage) {db} 无表：{type(exc).__name__}", file=sys.stderr)
    return mark


def _cwd_prefixes(topics_root: Path, worktrees_root: Path,
                  topic: str) -> list[str]:
    """cwd 归因前缀：经典链的题工作区 + 容器链的 worktree 树
    （B0a 报告的 worktrees/<topic> 前缀法）。"""
    return [str(topics_root / topic), str(worktrees_root / topic)]


def _terminal(topic_name: str, store) -> bool:
    try:
        return store.load(topic_name).phase in TERMINAL_PHASES
    except Exception as exc:  # noqa: BLE001（meta 读不动 = 视为停住，收割现有账）
        print(f"  (drive) {topic_name} load 失败：{type(exc).__name__}",
              file=sys.stderr)
        return True


def _is_container(store, topic_name: str) -> bool:
    """D2 路由同判据：unit_id 戳（不是 unit_kind，contracts/topic.py 默认值陷阱）。"""
    return bool(str(store.load(topic_name).unit_id or "").strip())


def _drive(store, topic_name: str, ctx, home: Path, prefixes: list[str],
           cap: int | None, mark: int, *, max_steps: int, log) -> dict:
    """逐相位推进到终态/帽/步尽。每步边界过预算帽（R6 watchdog）。

    经典 topic 走 runner.step（eval_scripted 同款单题驱动，绕开 run_once 的
    容量门——评测要的是这个 run 自己跑完，不是跟生产队列抢调度）；容器
    topic 走 unit_runner.step（D2 路由钩子的单题版）。
    """
    from agent_stack.flow import runner as R
    from agent_stack.flow import engine_router as ENGINE
    steps = 0
    censored = False
    why = ""
    while steps < max_steps:
        if _terminal(topic_name, store):
            break
        try:
            if _is_container(store, topic_name):
                act, why = ENGINE.step(topic_name, store=store)
            else:
                act, why = R.step(topic_name, ctx)
        except Exception as exc:  # noqa: BLE001（单步异常 = 该 run 停在这里如实收割，不重跑——R6）
            log(f"  ! step 异常：{type(exc).__name__}: {exc}")
            break
        steps += 1
        if cap is not None:
            u = usage_since_mark_global(home, mark)
            if u["in_tok"] + u["out_tok"] >= cap:
                censored = True
                why = f"预算帽触发（in+out={u['in_tok'] + u['out_tok']} ≥ {cap}）"
                log(f"  ⛔ {why}")
                break
    return {"steps": steps, "censored": censored, "why": why}


def _submit(store, task: dict, arm: str, topic_name: str, log):
    """R1 走历史 unit_runner 对照臂；S0/C0 在调用前就必须已被拒绝。

    生产入口自 2026-11-19 起只允许 Quad-Step；R1 作为论文历史对照臂，
    直接构造 legacy container Topic（与旧 intake 相同的首戳形状），
    由 engine_router 按 unit_id 路由到 unit_runner。生产路径不经过这里。
    """
    from agent_stack.flow import intake
    arm_intake_cutover(arm)
    goal = str(task.get("goal") or "")
    if arm == "R1":
        raise RuntimeError(
            "R1 历史 unit_runner 对照臂已随 legacy 引擎删除而退役："
            "不再能运行，只保留历史结果")
    return intake.submit(
        goal, origin="human", submitted_by=SUBMITTER,
        note=f"paper-eval:{arm}:{task.get('id', '')}",
        name=topic_name, store=store,
        skip_complexity_gate=False,
        delivery=(task.get("delivery") or None),
        log=log)


def _install_fake(scripts: dict, home: Path, counters: dict):
    """fake 执行器注入：complete_json + 会话执行器 + 租约 LLM 三个缝全接管。"""
    from agent_stack.gateways import model as GWM
    from agent_stack.agents import session as SESS
    gw = PaperScriptedGateway(scripts, home, counters)
    runner = PaperScriptedRunner(scripts, home, counters)
    saved_gw = GWM.complete_json
    GWM.complete_json = gw.complete_json
    SESS.set_runner(runner)
    SESS.set_llm(PaperFakeLeaseLLM(), None)
    return (GWM, saved_gw, SESS)


# ── 收割 ──────────────────────────────────────────────────────

def _harvest_defects(events: list[dict], rounds: dict,
                     ws_rows: list[dict]) -> list[dict]:
    def _round(key: str) -> int:
        try:
            return int(rounds.get(key) or 0)
        except (TypeError, ValueError):
            return 0
    defects: list[dict] = []
    for e in events:
        if str(e.get("event") or "") == "merge.verify" and not e.get("ok"):
            defects.append({"source": "merge.verify", "ts": e.get("ts", "")})
    # runner.py:1356 每次终审裁决（过/打回）都 bump：一次通过恒为 1。
    # ≥2 = 至少一次打回 = 终审真发现过缺陷 → 入缺陷引用与逃逸判定。
    if _round("final_review") >= 2:
        defects.append({"source": "final_review",
                        "rounds": _round("final_review")})
    if _round("gate_bounces") > 0:
        defects.append({"source": "delivery_gate",
                        "bounces": _round("gate_bounces")})
    for r in ws_rows:
        for d in (r.get("last_defects") or [])[:6]:
            defects.append({"source": "ws.last_defects",
                            "ws": str(r.get("id") or ""), "text": str(d)[:200]})
    return defects


def harvest(store, topic_name: str, home: Path, prefixes: list[str],
            mark: int, t0: float, *, censored: bool, executor: str,
            arm: str, task_id: str, k: int, config_sha: str,
            config_sha_post: str, budget_tokens: int | None) -> dict:
    """run 终态后读账：meta/events/workstreams + usage + calls → 一行 JSON。

    first_pass 口径对齐 scripts/eval_baseline.py:106：events.jsonl 里没有
    topic.retried 事件（retrial 没接手过）。
    缺陷引用 defects[]：合并后复验（merge.verify 事件 ok=false）、终审轮数
    （closed 但 final_review rounds>0）、交付闸 bounce、工作流 last_defects
    ——前两个进逃逸判定，全部供 MAST 标注引用。
    """
    from agent_stack.ports import state as PSTATE
    tdir = store.dir(topic_name)
    t = store.load(topic_name)
    meta: dict = {}
    try:
        meta = json.loads((tdir / "meta.json").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001（meta 缺 = 事件账兜底）
        print(f"  (harvest) meta 读不到：{type(exc).__name__}", file=sys.stderr)
    try:
        events = PSTATE.JsonState(tdir).read_lines("events.jsonl")
    except Exception as exc:  # noqa: BLE001（事件账缺 = 空表）
        print(f"  (harvest) events 读不到：{type(exc).__name__}", file=sys.stderr)
        events = []
    kinds = [str(e.get("event") or "") for e in events]
    rounds = meta.get("rounds") if isinstance(meta.get("rounds"), dict) else {}
    ws_rows = []
    try:
        doc = json.loads((tdir / "workstreams.json").read_text(
            encoding="utf-8"))
        ws_rows = [r for r in (doc.get("workstreams") or [])
                   if isinstance(r, dict)]
    except Exception as exc:  # noqa: BLE001（工作流账缺 = 缺陷引用少一源）
        print(f"  (harvest) workstreams 读不到：{type(exc).__name__}",
              file=sys.stderr)
    defects = _harvest_defects(events, rounds, ws_rows)

    u = usage_since_mark(home, mark, prefixes)
    cw = calls_window(home, t0, time.time())
    infra = sum(1 for k in kinds if k.endswith(".infra"))
    row = {
        "run_id": f"{task_id}-{arm}-{int(k):02d}-"
                  f"{datetime.now().strftime('%Y%m%dT%H%M%S')}",
        "task": task_id, "arm": arm, "k": int(k),
        "run_ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "config_sha": config_sha, "config_sha_post": config_sha_post,
        "executor": executor, "topic": topic_name,
        "phase": str(t.phase or ""),
        "outcome": str(getattr(t, "terminal_outcome", "") or "") or
                   str(meta.get("closed_reason") or "")[:80],
        "first_pass": "topic.retried" not in kinds,
        "in_tok": u["in_tok"], "out_tok": u["out_tok"],
        "cache_read": u["cache_read"],
        "calls": u["calls"], "call_fail_rate": cw["fail_rate"],
        "duration_s": round(time.time() - t0, 1),
        "censored": bool(censored),
        "infra_events": infra,
        "budget_tokens": budget_tokens,
        "defects": defects,
    }
    return row


# ── Q1 live preflight（真实 pilot 就绪检查，fail-closed）──────

#: live pilot 供给 config 必备文件（stage_config 整目录复制的对象子集）。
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
    """Q1 live adapter 就绪检查：确定性、逐项点名、缺项 fail-closed。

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
            "Q1 live preflight 未通过，拒绝启动 live run（缺项逐条）：\n  - "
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


# ── Q1 现役 Quad 臂 ───────────────────────────────────────────

#: fake 会话的确定性计量（每会话固定）：只验证账本形状，不是能力证据。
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
        verifies = [f"test -s {p}" for p in paths]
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
                "reasons": ["Q1 fake 剧本：闸门复核通过"]}

    return QuadContext(topics=store, topic=topic_name, root_id=root_id,
                       llm=llm, session=session, checker=checker,
                       max_check_rounds=2, max_units=10, max_depth=2)


def _hidden_acceptance(task: dict, workspace: Path) -> bool | None:
    """隐藏验收后置执行：task.hidden_acceptance（命令字符串或列表）在
    任务工作区真跑；未配置返回 None（不冒充通过，passed 退回看终态）。"""
    raw = task.get("hidden_acceptance")
    cmds = [str(raw)] if isinstance(raw, str) and raw.strip() else (
        [str(c) for c in raw if str(c).strip()]
        if isinstance(raw, list) else [])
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
        "token_usage_known": (executor == "fake"
                              or in_tok + out_tok > 0
                              or int(usage.get("calls") or 0) == 0),
        "topic": topic.name, "phase": str(topic.phase or ""),
        "outcome": str(getattr(topic, "terminal_outcome", "") or ""),
        "root_phase": str(root.phase or ""),
        "first_pass": topic.phase == "closed"
                      and int((root.rounds or {}).get("F1") or 0) <= 1,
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
        "budget": {"tokens": cap,
                   "wall_s": (float(budget_wall)
                              if budget_wall else None),
                   "tool_calls": (int(budget_tools)
                                  if budget_tools else None)},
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
        _write_setup_files(task, store.dir(topic_name) / "workspace")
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
        hidden = _hidden_acceptance(task, workspace)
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


def _write_setup_files(task: dict, workspace: Path) -> None:
    """任务初始文件落工作区（两臂同初始状态）；路径逃逸直接拒绝。"""
    workspace.mkdir(parents=True, exist_ok=True)
    for rel, content in (task.get("setup_files") or {}).items():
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
                feedback: str) -> dict:
    return {
        "run_id": f"{task_id}-S1-{k:02d}-{datetime.now().strftime('%Y%m%dT%H%M%S')}",
        "task": task_id, "arm": "S1", "k": int(k),
        "run_ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "config_sha": sha, "config_sha_post": sha_post,
        "executor": executor, "mode": executor, "fake": executor == "fake",
        "capability_claim": False,  # 单行不自称：报告层 audit 单一判定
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
    budget_wall = spec.get("budget_wall_s", task.get("budget_wall_s"))
    budget_tools = spec.get("budget_tool_calls",
                            task.get("budget_tool_calls"))
    with run_env(tmp, executor=executor, repo_root=repo_root) as home:
        cfg_dir = home / "config"
        sha, _ = stage_config(repo_root, cfg_dir, "S1", budget_tokens,
                              offline=(executor == "fake"))
        t0 = time.time()
        workspace = tmp / "workspace"
        _write_setup_files(task, workspace)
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
            if executor == "fake":
                in_delta, out_delta, out_text = _single_fake_turn(
                    task, task_id, workspace)
                in_tok += in_delta
                out_tok += out_delta
            else:
                info = _single_live_turn(
                    spec, task_id, k, home, workspace, prompt, turn,
                    budget_wall, t0, prev_cum)
                if info["usage_unknown"]:
                    usage_unknown = True
                in_tok += info["in_delta"]
                out_tok += info["out_delta"]
                prev_cum = info["prev_cum"]
                model = info["model"] or model
                out_text = info["out_text"]
                if not info["ok"]:
                    why = info["why"]
                    break
            ok, feedback = _visible_verify(task, workspace)
            if ok and "DONE" in out_text:
                done = True
                break
            if ok and not verifies:
                done = "DONE" in out_text
                if done:
                    break
        hidden = _hidden_acceptance(task, workspace)
        passed = bool(hidden) if hidden is not None else done
        if censored:
            passed = False
        sha_post = _sha256_file(cfg_dir / RANK_FILE)
        row = _single_row(task_id, k, executor, sha, sha_post, cap,
                          budget_wall, budget_tools, budget_tokens, hidden,
                          passed, turns, in_tok, out_tok, t0, censored,
                          why, model, usage_unknown, feedback)
    if executor == "fake":
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print(f"  (paper-eval) S1 live run HOME 保留在 {tmp}（排查用）",
              file=sys.stderr)
    return row


# ── 单 run 全链 ───────────────────────────────────────────────

def run_one(spec: dict) -> dict:
    """跑一个 run（task×arm×k 的一格）并返回收割行。

    spec：{task:{...}, arm, k, budget_tokens, executor, repo_root}。
    隔离：fresh HOME + staged config（供给池共享，臂 overlay 唯一差异）+
    limits/usage/config 模块锚重绑。fake 接管三个注入缝；live 用真供给。
    R0/已退役经典臂在进入隔离前就显式拒绝（不烧任何资源）。
    """
    task = dict(spec.get("task") or {})
    arm = str(spec.get("arm") or "")
    if arm not in ARMS:
        raise ValueError(f"未知臂 {arm!r}（可选：{'/'.join(ARMS)}）")
    if arm in ("S0", "C0"):
        raise RetiredArmError(_RETIRED_MSG.format(arm=arm))
    if arm == "R0":
        raise R0NotImplemented(_R0_MSG)
    executor = str(spec.get("executor") or "fake")
    if executor not in ("fake", "live"):
        raise ValueError(f"未知执行器 {executor!r}（fake|live）")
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
    · executor=live 时先整矩阵 preflight（不过一格不跑），结果嵌进
      每格 spec 供子进程校验，不逐格重复探活。
    """
    for arm in arms:
        arm_intake_cutover(arm)
    preflight = None
    if executor == "live":
        if list(arms) != ["Q1"]:
            raise LivePreflightError(
                f"live pilot 只跑现役 Quad 臂 Q1，arms={arms} 拒绝启动")
        preflight = require_live_preflight(
            tasks, arm="Q1", executor="live", budget_tokens=budget_tokens,
            budget_wall_s=budget_wall_s,
            budget_tool_calls=budget_tool_calls, probes=preflight_probes)
    if one_fn is None:
        one_fn = _run_one_subprocess
    if log is None:
        log = lambda m: print(m, file=sys.stderr)  # noqa: E731（进度走 stderr）
    done = done_keys(out)
    # ABBA 交错：同题两臂相邻、顺序逐题翻转，防供给漂移/时段效应
    # 系统性偏向先跑的臂（此前 tasks×arms×k 顺序全臂跑完才换臂）。
    cells = []
    for index, task in enumerate(tasks):
        tb = task.get("budget_tokens")
        cap = int(tb) if tb is not None else budget_tokens
        seq = list(arms) if index % 2 == 0 else list(reversed(arms))
        for i in range(1, max(1, int(k)) + 1):
            for arm in seq:
                cells.append((task, arm, i, cap))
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
        if preflight is not None:
            spec["preflight"] = preflight
        try:
            res = one_fn(spec)
            if isinstance(res, tuple):    # _run_one_subprocess 的 (ok, row, rc)
                ok, row = bool(res[0]), res[1]
            else:                          # 注入 one_fn 的契约：返回 row 或 None
                row, ok = res, res is not None
        except Exception as exc:  # noqa: BLE001（一格崩 = 隔离记缺，矩阵继续）
            log(f"  ! {task_id}/{arm}/k{i} 执行器异常："
                f"{type(exc).__name__}: {exc}")
            ok, row = False, None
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
    log(f"paper-eval run-matrix 汇总：{total} 格 = 新跑 {n_ran}"
        f"（失败记缺 {n_fail}）+ 断点续跑跳过 {n_skip} → {summary['out']}")
    return summary


# ── CLI ───────────────────────────────────────────────────────

def load_tasks(path: str) -> list[dict]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    tasks = doc.get("tasks") if isinstance(doc, dict) else doc
    if not isinstance(tasks, list) or not tasks:
        raise ValueError(f"{path} 里没有 tasks[]")
    for t in tasks:
        if not str(t.get("id") or ""):
            raise ValueError("task 缺 id")
        if not str(t.get("goal") or "").strip():
            raise ValueError(f"task {t['id']} 缺 goal")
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


from paper_common import load_jsonl_rows as _load_rows  # 共享助手（paper_common，lint dup 闸）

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


def _pilot_task_checks(tasks: list[dict], *, budget_tokens,
                       errors: list[str], warnings: list[str]) -> dict[str, int]:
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
        hidden = t.get("hidden_acceptance")
        if isinstance(hidden, dict):
            cmds = hidden.get("verify_commands") or []
        elif isinstance(hidden, list):
            cmds = [c for c in hidden if str(c).strip()]
        elif isinstance(hidden, str) and hidden.strip():
            cmds = [hidden]
        else:
            cmds = []
        if not cmds:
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


def pilot_preflight(tasks: list[dict], arms: list[str], k: int, *,
                    budget_tokens: int | None, executor: str,
                    out: str, repo_root: Path = REPO,
                    probe: bool = True) -> dict:
    """Pilot 前置校验：任务集/臂/预算/供给/续跑账本。纯检查不烧额度。

    返回 {ok, errors[], warnings[], estimate{...}}。live 缺供给是
    error（明确指出缺哪个 key_env / 哪个本地网关连不上），fake 只
    warning（capability_claim=false）。probe 只对 localhost 供给做
    TCP 连通性检查（不发请求、不带密钥），--no-probe 可关。
    """
    errors: list[str] = []
    warnings: list[str] = []
    if set(arms) != {"Q1", "S1"}:
        errors.append(f"equal-budget pilot 必须恰好两臂 Q1,S1（收到 {','.join(arms)}）")
    if int(k) < 1:
        errors.append(f"k 必须 ≥1（收到 {k}）")
    families = _pilot_task_checks(
        tasks, budget_tokens=budget_tokens, errors=errors, warnings=warnings)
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


def _pilot_claim_blockers(rows: list[dict], diff, arm: str,
                          base: str) -> list:
    reasons: list[str] = []
    if not rows:
        reasons.append("无 runs 数据")
    if any(r.get("fake") or str(r.get("mode") or "") == "fake"
           for r in rows):
        reasons.append("含 fake 行（只验管道）")
    if any(r.get("usage_unknown") for r in rows):
        reasons.append("含 usage_unknown 行（成本不可比）")
    n_tasks = int((diff or {}).get("n_tasks") or 0)
    if n_tasks < PILOT_MIN_TASKS:
        reasons.append(f"配对题数 {n_tasks} < {PILOT_MIN_TASKS}")
    cells: dict[tuple[str, str], int] = {}
    for r in rows:
        key = (str(r.get("task") or ""), str(r.get("arm") or ""))
        cells[key] = cells.get(key, 0) + 1
    tasks_seen = {t for t, _a in cells}
    for t in sorted(tasks_seen):
        if cells.get((t, arm), 0) != cells.get((t, base), 0) or \
                cells.get((t, arm), 0) == 0:
            reasons.append(f"任务 {t} 两臂格子不齐"
                           f"（{arm}={cells.get((t, arm), 0)} "
                           f"{base}={cells.get((t, base), 0)}）")
            break
    shas = {str(r.get("config_sha") or "") for r in rows
            if not r.get("fake")}
    if len(shas) > 1:
        reasons.append("供给表 config_sha 不一致（跑中供给漂移）")
    return reasons


def _pilot_verdict_word(claimable: bool, mean_diff, ci: list,
                        cost_ratio) -> str:
    if not claimable:
        return "not_claimable"
    if (mean_diff is not None and mean_diff >= PILOT_GO_DIFF
            and ci[0] is not None and ci[0] > PILOT_GO_CI_LO
            and cost_ratio is not None
            and cost_ratio <= PILOT_MAX_COST_RATIO):
        return "go"
    if mean_diff is not None and mean_diff <= 0:
        return "no-go"
    return "inconclusive"


def _pilot_per_family(rows: list[dict], base: str, arm: str) -> dict:
    fam_rows: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("family"):
            fam_rows.setdefault(str(r["family"]), []).append(r)
    per_family = {}
    for fam, rs in sorted(fam_rows.items()):
        d = next((x for x in paired_bootstrap(rs, "passed", base)
                  if x["arm"] == arm), None)
        if d:
            per_family[fam] = d
    return per_family


def pilot_verdict(rows: list[dict], *, base: str = "S1",
                  arm: str = "Q1") -> dict:
    """按预注册标准机械判读（go/no-go/inconclusive/not_claimable）。

    capability_claim 门槛：全部行 live（非 fake）、用量全已知、
    配对题数 ≥10、两臂格子齐全（同题同 k 数）。门槛不满足 =
    not_claimable（数字照报，结论不许宣称）。go 三条件全满足才 go；
    点估计 ≤0 = no-go；其余 inconclusive（加题不加 k）。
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
    claimable = not reasons
    n_tasks = int((diff or {}).get("n_tasks") or 0)
    mean_diff = (diff or {}).get("mean_diff")
    ci = (diff or {}).get("ci") or [None, None]
    verdict = _pilot_verdict_word(claimable, mean_diff, ci, cost_ratio)
    per_family = _pilot_per_family(rows, base, arm)
    return {"verdict": verdict, "capability_claim": claimable,
            "claim_blockers": reasons, "arm": arm, "base": base,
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
    pf = pilot_preflight(tasks, arms, a.k, budget_tokens=a.budget_tokens,
                         executor=a.executor, out=a.out,
                         probe=not a.no_probe)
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
    pf = pilot_preflight(tasks, arms, a.k, budget_tokens=a.budget_tokens,
                         executor=a.executor, out=a.out,
                         probe=not a.no_probe)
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
    summary = run_matrix(tasks, arms, a.k, budget_tokens=a.budget_tokens,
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


# ── 论文级产物（E2 扩展：booktabs 表 + stdlib SVG + summary.json）──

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


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="eval_paper",
        description="paper-2027 P1 评测器：R2 变体矩阵执行/R6 纪律收割/R4 指标汇总")
    sub = p.add_subparsers(dest="cmd")
    pr = sub.add_parser("run", help="逐 run 执行并收割（追加 runs.jsonl）")
    pr.add_argument("--task", required=True, help="tasks.json 路径")
    pr.add_argument("--arm", required=True,
                    help="Q1=现役 Quad 臂（fake 为 harness 自检，非能力分数） | "
                         "S0/C0/R1=已退役（只留历史数据） | "
                         "R0=不可用（NotImplementedError，待 B3 契约旁路）")
    pr.add_argument("--k", type=int, default=2, help="每题重复次数（R5 主实验 ≥5）")
    pr.add_argument("--executor", default="fake", choices=["fake", "live"],
                    help="fake=剧本离线（默认，测试/CI）；live=真供给真额度"
                         "（**pilot 才启用**，会烧真额度）")
    _add_budget_args(pr)
    pr.add_argument("--out", default=DEFAULT_OUT,
                    help="runs.jsonl（只追加；默认 ~/life/eval/paper/runs.jsonl）")
    ppf = sub.add_parser(
        "preflight",
        help="Q1 live pilot 就绪检查（后端/供应探活/预算/隐藏验收/"
             "usage 接缝，缺项逐条点名 fail-closed；fake 明确标注非就绪）")
    ppf.add_argument("--task", required=True, help="tasks.json 路径")
    ppf.add_argument("--arm", default="Q1", help="只支持现役 Quad 臂 Q1")
    ppf.add_argument("--executor", default="live",
                     choices=["fake", "live"],
                     help="live=真就绪检查（含模型探活）；"
                          "fake=明确标注 mode=fake 非 live 就绪")
    _add_budget_args(ppf)
    ppf.add_argument("--json", action="store_true",
                     help="只输出机器可读 JSON")
    pc = sub.add_parser("collect", help="指标汇总（stdout 表 + --json 机器可读）")
    pc.add_argument("--runs", required=True, help="runs.jsonl 路径")
    pc.add_argument("--base", default="C0", help="配对差的基准臂（默认 C0）")
    pc.add_argument("--k", type=int, default=2, help="pass^k 的 k")
    pc.add_argument("--json", action="store_true", help="只输出机器可读 JSON")
    pc.add_argument("--md", default="", help="另写判读报告 markdown 到该路径")
    pm = sub.add_parser("run-matrix",
                        help="全矩阵驱动（tasks×arms×k）：断点续跑+失败隔离")
    pm.add_argument("--task", required=True, dest="task",
                    help="tasks.json 路径")
    pm.add_argument("--arms", required=True,
                    help="逗号分隔臂列表（如 --arms Q1；S0/C0/R1 退役、R0 rc=2）")
    pm.add_argument("--k", type=int, default=2,
                    help="每题重复次数（R5 主实验 ≥5）")
    pm.add_argument("--executor", default="fake", choices=["fake", "live"],
                    help="fake=剧本离线（默认，测试/CI）；live=真供给真额度"
                         "（**pilot 才启用**，会烧真额度）")
    _add_budget_args(pm)
    pm.add_argument("--out", default=DEFAULT_OUT,
                    help="runs.jsonl（只追加；默认 ~/life/eval/paper/runs.jsonl）")
    ppow = sub.add_parser("power",
                          help="功效分析辅助：两比例检验每臂所需 n 的正态近似"
                               "（α=0.05 双侧、power=0.8 钉死）")
    ppow.add_argument("--p0", type=float, required=True,
                      help="基线比例（如逃逸率 0.6）")
    ppow.add_argument("--p1", type=float, required=True,
                      help="目标比例（如 0.3）")
    ppow.add_argument("--n", "--k", dest="n", type=int, default=None,
                      help="现有每臂交付数（可选；给出则报达成功效与达标判定）")
    prep = sub.add_parser("report",
                          help="runs.jsonl → 论文级材料：booktabs 主表/消融表"
                               "+3 张 stdlib SVG+summary.json（全确定性）")
    prep.add_argument("--runs", required=True, help="runs.jsonl 路径")
    prep.add_argument("--outdir", required=True, help="产物输出目录")
    prep.add_argument("--base", default="C0",
                      help="基线臂（主表加粗/配对差的对照，默认 C0）")
    prep.add_argument("--k", type=int, default=2, help="pass^k 的 k")
    pa = sub.add_parser("annotate", help="MAST 标注辅助（骨架生成/一致性检查）")
    pa.add_argument("--runs", default="", help="runs.jsonl 路径（生成骨架）")
    pa.add_argument("--out", default="", help="骨架 CSV 输出路径")
    pa.add_argument("--check", default="", help="对已填 CSV 做一致性检查")
    ppf = sub.add_parser("pilot-preflight",
                         help="pilot 前置校验（任务集/预算/供给/续跑账本，不烧额度；"
                              "live 就绪检查是 preflight 子命令）")
    ppf.add_argument("--task", default="eval/equal-budget-pilot.json")
    ppf.add_argument("--arms", default="Q1,S1")
    ppf.add_argument("--k", type=int, default=3)
    ppf.add_argument("--executor", default="live", choices=["fake", "live"])
    ppf.add_argument("--budget-tokens", type=int, default=300000)
    ppf.add_argument("--out", default=str(Path.home() / "life" / "eval" / "pilot.jsonl"))
    ppf.add_argument("--no-probe", action="store_true",
                     help="跳过本地网关 TCP 连通性检查")
    ppi = sub.add_parser("pilot",
                         help="一条命令跑 equal-budget pilot：preflight→"
                              "run-matrix（断点续跑）→判读报告 md/json")
    ppi.add_argument("--task", default="eval/equal-budget-pilot.json")
    ppi.add_argument("--arms", default="Q1,S1")
    ppi.add_argument("--k", type=int, default=3)
    ppi.add_argument("--executor", default="live", choices=["fake", "live"],
                     help="live 烧真实额度（须 --yes-live）；fake 只验管道")
    ppi.add_argument("--budget-tokens", type=int, default=300000)
    ppi.add_argument("--out", default=str(Path.home() / "life" / "eval" / "pilot.jsonl"))
    ppi.add_argument("--report", default="",
                     help="判读报告 md 路径（缺省 <out>.report.md）")
    ppi.add_argument("--yes-live", action="store_true",
                     help="确认 live 烧真实额度（preflight 会先报格数与帽上限）")
    ppi.add_argument("--no-probe", action="store_true")
    p.add_argument("--_run-one", dest="run_one_spec", default="")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = _parse_args(list(sys.argv[1:]) if argv is None else list(argv))
    try:
        if a.run_one_spec:
            return _run_one_child(a.run_one_spec)
        if a.cmd == "preflight":
            return cmd_preflight(a)
        if a.cmd == "run":
            return cmd_run(a)
        if a.cmd == "run-matrix":
            return cmd_run_matrix(a)
        if a.cmd == "collect":
            return cmd_collect(a)
        if a.cmd == "power":
            return cmd_power(a)
        if a.cmd == "report":
            return cmd_report(a)
        if a.cmd == "annotate":
            return cmd_annotate(a)
        if a.cmd == "pilot-preflight":
            return cmd_pilot_preflight(a)
        if a.cmd == "pilot":
            return cmd_pilot(a)
    except (LivePreflightError, ReportRefusedError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except RetiredArmError as exc:
        print(f"经典实验臂已退役：{exc}", file=sys.stderr)
        return 2
    except R0NotImplemented as exc:
        print(f"R0 不可用：{exc}", file=sys.stderr)
        print("  该臂待 B3 落地契约旁路（unit_runner 需支持 contracts=false"
              " 的容器路径或契约警告模式）；协议 R2 允许缺席并如实声明。",
              file=sys.stderr)
        return 2
    _parse_args(["--help"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
