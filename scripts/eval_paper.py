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
`preflight`（函数 live_preflight）是 Q1/S1 live 的确定性就绪检查，逐项
点名、缺项 fail-closed：agent 后端可用（agents.shell.backend_status）、
模型供应探活（pick 计划/审查模型 + gateway health 真探一次，极短补全）、
预算参数齐全为正（tokens/wall_s/tool_calls 逐题解析，live 不接受
"不限/靠 limits 默认"）、每题隐藏验收存在且未泄漏进 goal、token usage
接缝可用（usage.token_mark/tokens_since_mark/tokens_known 形状自检）、
供给 config 文件齐。executor=fake 时明确标注 mode=fake /
live_ready=false / capability_claim=false，绝不冒充 live 就绪。
`run`/`run-matrix`/`run_one` 的 live 路径强制先过 preflight，不过不跑
（父进程过一遍并把结果嵌进 spec，子进程校验嵌套结果与臂/任务/预算匹配；
直调 run_one 无嵌套结果时自己跑一遍）。

报告口径（quad_bench.equal_budget_audit 单一事实源）：collect/report
生成前强制审计——fake/未知行混入 live、或已知 budget_tokens 同题各臂
不一致 → 拒绝出结论（rc=2，不写产物）；capability_claim 仅当全部行
live + 同预算（已知正数且一致）+ 隐藏验收逐行齐全 + 用量控制面来源
+ 模型/供给一致（单一已知标签或全行同一 supply_snapshot）+ 题数
达门槛时为 true，pilot verdict 与此审计取严合一，其余
（纯 fake、预算未知、隐藏验收缺失）只出描述性汇总并逐条列
withheld 原因。单行 capability_claim 恒 false——同预算是跨臂属性，
只能由报告层判定。
"""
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
from agent_stack.flow.eval_annotation import (  # noqa: E402
    annotate_records,
    calibrate_judge,
    read_annotation_csv,
    write_json,
)
from agent_stack.flow.trajectory_export import export_jsonl  # noqa: E402

from agent_stack.runtime.paths import life_dir as _life_dir  # noqa: E402

from agent_stack.flow.eval_paper_metrics import (
    RANK_FILE,
    BOOTSTRAP_N,
    BOOTSTRAP_SEED,
    WILSON_Z,
    PERMUTATION_N,
    POWER_ALPHA,
    POWER_TARGET,
    Z_ALPHA,
    Z_BETA,
    CAPTURE_STAGES,
    ARMS,
    TERMINAL_PHASES,
    default_out,
    SUBMITTER,
    MAST_CATEGORIES,
    MAST_PATTERNS,
    RetiredArmError,
    LivePreflightError,
    R0NotImplemented,
    wilson_ci,
    bootstrap_ci,
    _passed,
    _escaped,
    _arm_rates,
    _arm_tokens,
    arm_metrics,
    pass_k,
    _paired_task_diffs,
    paired_bootstrap,
    paired_permutation,
    cohen_d_paired,
    paired_cohen_d,
    normal_cdf,
    _check_power_odds,
    required_n_two_proportions,
    achieved_power_two_proportions,
    pivot,
    capture_levels,
    exclude_candidates,
    _SVG_NS,
    _SVG_COLORS,
    _SVG_POINT,
    _SVG_BAR,
    _xml_esc,
    scatter_coords,
    render_scatter_svg,
    bar_coords,
    render_bar_svg,
    stacked_coords,
    render_stacked_svg,
)
from agent_stack.flow.eval_paper_runtime import (
    arm_intake_cutover,
    _RETIRED_MSG,
    _R0_MSG,
    apply_arm_overlay,
    stage_config,
    state_dbs_under,
    usage_since_mark,
    usage_since_mark_global,
    calls_window,
    fake_usage_row,
    fake_scripts_for,
    PaperScriptedGateway,
    PaperScriptedRunner,
    PaperFakeLeaseLLM,
    _ENV_KEYS,
    _budget_cap,
    _mark_rowid,
    _cwd_prefixes,
    _terminal,
    _is_container,
    _drive,
    _submit,
    _install_fake,
    _harvest_defects,
    harvest,
)
from agent_stack.flow.eval_paper_preflight import (
    _PREFLIGHT_CONFIG_FILES,
    _PREFLIGHT_ROLES,
    _positive_budget,
    resolve_task_budgets,
    _hidden_cmds,
    _default_backend_status,
    _default_pick_model,
    _default_probe_model,
    _default_token_usage_seam,
    _preflight_basic_checks,
    _preflight_budget_checks,
    _preflight_supply_check,
    _preflight_backend_checks,
    _preflight_model_checks,
    _preflight_seam_check,
    _preflight_probe_checks,
    live_preflight,
    require_live_preflight,
    _gate_live_spec,
)
from agent_stack.flow.eval_paper_run import (
    _Q1_FAKE_SESSION_TOKENS,
    _Q1_FAKE_SESSION_ELAPSED_S,
    _quad_fake_context,
    _hidden_acceptance,
    _q1_progress_cap,
    _q1_tool_calls,
    _run_quad_loop,
    _q1_preflight_evidence,
    _q1_model_label,
    _q1_failure_reason,
    _q1_build_row,
    _run_one_quad,
    _write_setup_files,
    _visible_verify,
    _single_budget_stop,
    _single_prompt,
    _single_fake_turn,
    _single_live_turn,
    _single_row,
    _run_one_single,
    run_one,
    _new_store,
    _run_one_subprocess,
    done_keys,
    run_matrix,
    load_tasks,
    _append_row,
    _run_one_child,
    cmd_preflight,
    cmd_run,
    cmd_run_matrix,
)
from agent_stack.flow.eval_paper_runtime import _sha256_file
from agent_stack.flow.eval_paper_pilot import _load_rows as _load_rows
from agent_stack.flow.eval_paper_pilot import (
    build_report,
    cmd_collect,
    PILOT_GO_DIFF,
    PILOT_GO_CI_LO,
    PILOT_MAX_COST_RATIO,
    PILOT_MIN_TASKS,
    DIFFICULTY_BUDGETS,
    _env_key_names,
    _pilot_task_checks,
    _pilot_done_cells,
    _pilot_local_probe,
    _pilot_provider_checks,
    _pilot_rank_check,
    _pilot_live_checks,
    _pilot_estimate,
    pilot_preflight,
    _pilot_claim_blockers,
    _pilot_verdict_word,
    _pilot_per_family,
    pilot_superiority_gate,
    pilot_verdict,
    render_pilot_markdown,
    cmd_pilot_preflight,
    cmd_pilot,
)
from agent_stack.flow.eval_paper_report import (
    REPORT_TABLES,
    REPORT_FIGS,
    _fmt_pct,
    _fmt_num,
    main_table_tex,
    ablation_table_tex,
    cmd_report,
    cmd_power,
    cmd_annotate,
    _annotate_check,
    _add_budget_args,
)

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


import types as _types

from agent_stack.flow import eval_paper_metrics as _EP_METRICS
from agent_stack.flow import eval_paper_runtime as _EP_RUNTIME
from agent_stack.flow import eval_paper_preflight as _EP_PREFLIGHT
from agent_stack.flow import eval_paper_run as _EP_RUN

_EP_RUN.run_env = run_env
from agent_stack.flow import eval_paper_pilot as _EP_PILOT
from agent_stack.flow import eval_paper_report as _EP_REPORT

_SUPPORT_MODULES = (_EP_METRICS, _EP_RUNTIME, _EP_PREFLIGHT,
                    _EP_RUN, _EP_PILOT, _EP_REPORT)


class _EvalPaperModule(_types.ModuleType):
    """把对 eval_paper 模块全局量的 monkeypatch 透传到支持模块。"""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for mod in _SUPPORT_MODULES:
            if hasattr(mod, name):
                setattr(mod, name, value)

    def __delattr__(self, name):
        super().__delattr__(name)
        for mod in _SUPPORT_MODULES:
            if hasattr(mod, name):
                delattr(mod, name)


sys.modules[__name__].__class__ = _EvalPaperModule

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
    pr.add_argument("--out", default=default_out(),
                    help="runs.jsonl（只追加；默认 <life>/eval/paper/runs.jsonl）")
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
    pm.add_argument("--out", default=default_out(),
                    help="runs.jsonl（只追加；默认 <life>/eval/paper/runs.jsonl）")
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
    ptraj = sub.add_parser(
        "trajectory-export",
        help="Q1 attempt/events 与 S1 session/usage 导出为 trajectory_row_v1")
    ptraj.add_argument("--runs", required=True, help="runs.jsonl 路径")
    ptraj.add_argument("--out", required=True, help="trajectory JSONL 输出路径")
    pmast = sub.add_parser(
        "mast-suggest",
        help="离线生成 MAST 候选标注（不调用模型；人工裁定后再写回）")
    pmast.add_argument("--runs", required=True, help="runs.jsonl 路径")
    pmast.add_argument("--out", required=True, help="候选标注 JSON 输出路径")
    pcal = sub.add_parser(
        "judge-calibrate",
        help="judge 标签与人工 MAST 金标的 kappa/混淆矩阵（离线）")
    pcal.add_argument("--annotations", required=True, help="标注 CSV 路径")
    pcal.add_argument("--human-key", default="human_pattern")
    pcal.add_argument("--judge-key", default="judge_pattern")
    pcal.add_argument("--out", default="", help="可选 JSON 结果路径")
    ppf = sub.add_parser("pilot-preflight",
                         help="pilot 前置校验（任务集/预算/供给/续跑账本，不烧额度；"
                              "live 就绪检查是 preflight 子命令）")
    ppf.add_argument("--task", default="eval/equal-budget-pilot.json")
    ppf.add_argument("--arms", default="Q1,S1")
    ppf.add_argument("--k", type=int, default=3)
    ppf.add_argument("--executor", default="live", choices=["fake", "live"])
    ppf.add_argument("--budget-tokens", type=int, default=None,
                     help="逐题缺 budget_tokens 时的兜底帽（逐题难度分层帽优先）")
    ppf.add_argument("--budget-wall-s", type=float, default=None,
                     help="统一覆盖每题 wall 秒帽（两臂同帽；缺省取任务集顶层 budget）")
    ppf.add_argument("--budget-tool-calls", type=int, default=None,
                     help="统一覆盖每题 tool_calls 帽（两臂同帽；缺省取任务集顶层 budget）")
    ppf.add_argument("--out", default=str(_life_dir() / "eval" / "pilot.jsonl"))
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
    ppi.add_argument("--budget-tokens", type=int, default=None,
                     help="逐题缺 budget_tokens 时的兜底帽（逐题难度分层帽优先）")
    ppi.add_argument("--budget-wall-s", type=float, default=None,
                     help="统一覆盖每题 wall 秒帽（两臂同帽；缺省取任务集顶层 budget）")
    ppi.add_argument("--budget-tool-calls", type=int, default=None,
                     help="统一覆盖每题 tool_calls 帽（两臂同帽；缺省取任务集顶层 budget）")
    ppi.add_argument("--out", default=str(_life_dir() / "eval" / "pilot.jsonl"))
    ppi.add_argument("--report", default="",
                     help="判读报告 md 路径（缺省 <out>.report.md）")
    ppi.add_argument("--yes-live", action="store_true",
                     help="确认 live 烧真实额度（preflight 会先报格数与帽上限）")
    ppi.add_argument("--no-probe", action="store_true")
    p.add_argument("--_run-one", dest="run_one_spec", default="")
    return p.parse_args(argv)


def _read_jsonl(path: str) -> list[dict]:
    records: list[dict] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def cmd_trajectory_export(args) -> int:
    records = _read_jsonl(args.runs)
    count = export_jsonl(records, args.out)
    print(json.dumps({"ok": True, "rows": count, "out": args.out},
                     ensure_ascii=False))
    return 0


def cmd_mast_suggest(args) -> int:
    records = _read_jsonl(args.runs)
    payload = annotate_records(records)
    write_json({"records": payload}, args.out)
    print(json.dumps({"ok": True, "records": len(payload), "out": args.out},
                     ensure_ascii=False))
    return 0


def cmd_judge_calibrate(args) -> int:
    rows = read_annotation_csv(args.annotations)
    result = calibrate_judge(
        rows, human_key=args.human_key, judge_key=args.judge_key)
    if args.out:
        write_json(result, args.out)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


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
        if a.cmd == "trajectory-export":
            return cmd_trajectory_export(a)
        if a.cmd == "mast-suggest":
            return cmd_mast_suggest(a)
        if a.cmd == "judge-calibrate":
            return cmd_judge_calibrate(a)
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
