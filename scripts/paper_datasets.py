#!/usr/bin/env python3
"""paper-2027 R3 权威数据集适配器与下载器 —— MBPP / HumanEval / SWE-bench Lite / tau2-bench。

适配器交付物 = task spec JSON（PREREGISTRATION.md R3：goal/acceptance/预算帽），
形状与 scripts/eval_paper.py 的 tasks.json 对齐（同字段、同键名）。

统一 task schema（逐字段）
--------------------------------------------------------------
    {"id": "swebench-lite-<instance_id>",
     "dataset": "swebench_lite@r3-<commit8>",      # 版本钉死：见 manifest version
     "goal": "...",                                # 题面（MARBLE 场景模板包装，见下）
     "acceptance": {"verify_commands": [...],      # 交付闸逐条执行、全部通过才闭环
                    "fail_to_pass": [...],         # 仅 SWE-bench：必须由红转绿的测试节点
                    "pass_to_pass": [...]},        # 仅 SWE-bench：必须保持绿的测试节点
     "workspace_setup": "...",                     # worktree 落位约定（人类/评测器可读）
     "budget_tokens": 5000000,                     # 逐题帽，eval_paper R6 硬闸消费
     "difficulty": "easy|medium|hard",             # 代理启发式分层（非官方标注，见下）
     "artifacts": [{"path": ..., "content": ...}], # 评测 harness run 前逐条写入 worktree
     "meta": {...}}                                # 来源指纹（repo/commit/MARBLE 场景号）

数据源（commit 全部钉死，URL 带进 manifest；现场探查于 2026-11-18）
--------------------------------------------------------------
  mbpp        google-research/google-research @ f46ca8374b4cddef97ca4208ad986049d74d296a
              主文件 sanitized-mbpp.json（427 题，评测级子集）；mbpp.jsonl（974 题）一并钉存备查。
              raw URL: https://raw.githubusercontent.com/google-research/google-research/
              f46ca8374b4cddef97ca4208ad986049d74d296a/mbpp/sanitized-mbpp.json
  humaneval   openai/human-eval @ b9453e8f1865df0a0057a1383767caa400acfbcf
              data/HumanEval.jsonl.gz（164 题；仓库默认分支 master）。
  swebench    HF 数据集 SWE-bench/SWE-bench_Lite（数据提交 b0dde1093fe417d83b7184254edf8199c1f0dff5）
              main 分支只有 parquet（data/test-00000-of-00001.parquet，2.7MB）——stdlib-only
              环境读 parquet 不可行，因此走官方 datasets-server JSON API（等价的官方投放面）：
              https://datasets-server.huggingface.co/rows?dataset=SWE-bench%2FSWE-bench_Lite
              &config=default&split=test&offset=<0|100|200>&length=100
              split=test 恰 300 实例（num_rows_total 钉死校验）。
  tau2_bench  sierra-research/tau2-bench @ c06b07dd7c4d4ec61ba6ff9bcdf0b15dd7ef36d4
              注意：该版本**没有** domain.json——domain 定义已移进 src/tau2/domains/<d>/ 的
              Python 模块；任务数据在 data/tau2/domains/<d>/tasks.json（retail 114 / telecom
              2285 条，list 形状，字段 id/description/user_scenario/initial_state/
              evaluation_criteria），配套 policy.md（retail）/main_policy.md+db.toml（telecom）。
  marble      ulab-uiuc/MARBLE @ eae9f15e5b9f1e808f8ff61800b129d5538c1b47（MultiAgentBench 官方框架）

MARBLE 现场结构发现（2026-11-18，clone 全仓核对）
--------------------------------------------------------------
  1. 编码场景在 multiagentbench/coding/coding_main.jsonl：100 行 JSONL，字段
     scenario/task_id/relationships/llm/environment/task.content/agents/metrics/
     engine_planner/output。
  2. 100 个场景的 relationships 与 agents 完全相同（实测 distinct 均为 1）：3 个
     CodingAgent（agent1 从零搭框架 / agent2 补全缺失功能 / agent3 修 bug+优化），
     全连通 "collaborates with" 图。task.content 是自由发挥的整应用开发题
     （"Please write a software system called ..."），**不是** MBPP/HumanEval 原题。
  3. MARBLE 自带的测试动作走 pytest（marble/environments/coding_utils/tester.py），
     评分靠 LLM 里程碑评估（evaluator.py）——不可机器复判。MBPP/HumanEval 的
     pass@1 是论文口径，但数据未随仓发布。
  适配决策：base 题目取 MBPP/HumanEval 原题（机器可判验收，符合本仓"程序负责落权"
  不变量），goal 用 MARBLE 编码场景模板包装（场景序号由题目 id 决定，确定性轮转），
  并在 meta 记 scene_ref。LLM 评分一概不用。

验收与落位约定（写死，评测 harness 与被测 agent 共同遵守）
--------------------------------------------------------------
  MBPP：artifacts 预置 test_mbpp_<task_id>.py（官方 test_list 逐行 assert + test_imports，
        结尾 print 通过数）与 solution.py 存根。测试文件用 globals().update(vars(solution))
        并入被测名——`import *` 会跳过下划线名（实测 MBPP 有 _sum 等函数名）。
        验收两条命令，全部通过：
          1. sha256 完整性（防改卷）：[ "$(sha256sum test_mbpp_<id>.py | cut -d' ' -f1)" = "<sha>" ]
          2. python3 test_mbpp_<id>.py
        被测 agent 只许改 solution.py；函数名以测试断言为准（MBPP 题面不含函数名，属官方协议）。
  HumanEval：artifacts 预置 check.py（官方 test 字段原文，定义 check(candidate)）、
        solution.py（官方 prompt 原文=签名+docstring）与 run_check.py（复刻官方 concat
        执行语义：solution.py+check.py 两源文件在同一命名空间 exec——官方 harness 就是
        prompt+补全+test 一次 exec；`from check import check` 的闭包看不到外部 globals，
        实测 4/164 题的 test 引用 prompt 辅助函数（poly/encode_cyclic 等）会 NameError）。
        验收三条，全部通过：
          1. sha256 完整性（防改卷）check.py
          2. sha256 完整性（防改卷）run_check.py
          3. python3 run_check.py
  SWE-bench：不预置文件；goal=problem_statement 原文，验收=FAIL_TO_PASS 节点的
        pytest 命令（PASS_TO_PASS 只记录为审计清单，见下面的偏差声明）。
  artifacts 的权威内容就是任务 spec 里的 content——评测 harness 在 run 前逐条写入
  worktree 根目录（eval_paper fake 模式已支持；live 模式需同样预置，集成缺口已报告）。

SWE-bench 评测偏差声明（进 EXPERIMENT-DESIGN 的原文口径，docstring 同步备份）
--------------------------------------------------------------
  官方 SWE-bench harness 依赖 x86_64 + docker 镜像（eval_script 以 conda/testbed 容器
  为前提），树莓派 aarch64 无法运行官方 harness。本项目不复刻官方环境：
    - problem_statement  → goal（原文）
    - FAIL_TO_PASS 测试节点 → acceptance.verify_commands 的 pytest 命令（由红转绿=交付闸通过）
    - PASS_TO_PASS 测试节点 → acceptance.pass_to_pass 审计清单（不进 verify_commands：
      数量可达数百节点，命令行不可承载；官方"p2p 保持绿"判据改为交付闸的合并后复验语义）
    - 版本钉住 base_commit；workspace_setup 记录 clone+checkout+安装口径。
  该偏差使 SWE-bench 结果只能与"本项目交付闸口径"自身纵向比，不得与官方 leaderboard
  横向比。ARM 过滤：纯 Python repo 标 arm_try=True（实测 300 实例 repo 分布：django 114/
  sympy 77/pytest 17/sphinx 16/requests(psf) 6/pylint 6/xarray 5/seaborn 4/flask 3 →
  可试 237/300），C/Cython 本体重依赖标 False（astropy/matplotlib/scikit-learn）；
  select 默认只取 arm_try=True 的实例（meta.arm_try 记录）。

tau2-bench 只交付 loader（集成缓行）
--------------------------------------------------------------
  对话工具向任务需要 LLM 用户模拟器才能成跑，本工位只实现数据面：load_tau2_domain()
  读 tasks.json+policy（缺数据时抛 DatasetNotAvailable，绝不静默），适配进统一 schema
  的 select 不提供（cmd_select 显式报错）。

难度分层（诚实声明）
--------------------------------------------------------------
  MBPP/HumanEval/SWE-bench 官方都不提供难度标注。这里用**代理启发式**做确定性分层：
  score = 100×测试断言数 + 题面长度，按 (score, id) 排序后三等分位切 easy/medium/hard。
  只服务于分层抽样的均衡，不是官方难度；论文如实表述为"adapter-level proxy strata"。
  swebench_lite 的 difficulty 在（ARM 过滤后的）选择池上重算——过滤会整段抽走某些
  repo，全量分层对过滤后的池失真；MBPP/HumanEval 无过滤，难度即全量分层。

确定性子集选择
--------------------------------------------------------------
  select --dataset X --n N --seed S（默认 seed=20271117，预注册钉死）：
  - rng = random.Random(f"{dataset}:{seed}")：同 (dataset, seed) 同题序，与 n 无关 →
    pilot(n=3) 的题是主实验(n=20)同 stratum 前缀，嵌套无污染。
  - 配额：base = N//3 每 stratum，余量按 [easy, medium, hard] 优先轮转补齐（受池量约束）。
    N=3 → 恰好 简单/中/难 各 1。
  - 输出 meta 无时间戳：同输入字节级可复现。
  - swebench_lite 默认过滤 arm_try=True（--include-noarm 关闭过滤）。

下载幂等与 manifest
--------------------------------------------------------------
  落盘 ~/life/eval/paper/datasets/<name>/<tag>/（运行数据不入库，git 不碰）；
  tag = r3-<commit8>，manifest.json 记 source URL/commit/文件 sha256/字节数/下载时间/题数。
  download 重入：manifest 存在且逐文件 sha 一致 → 零网络跳过；任一文件缺失/损坏 → 只重
  拉该文件。文件原子写（.tmp→rename）。--dataset all 一次全量。

用法
--------------------------------------------------------------
  python3 scripts/paper_datasets.py download --dataset all
  python3 scripts/paper_datasets.py list
  python3 scripts/paper_datasets.py verify --dataset mbpp
  python3 scripts/paper_datasets.py select --dataset mbpp --n 3 --seed 20271117 --out /tmp/pilot-preview.json
  python3 scripts/paper_datasets.py select --dataset humaneval --n 10 --seed 20271117 --out /tmp/he-tasks.json
  python3 scripts/paper_datasets.py select --dataset swebench_lite --n 10 --seed 20271117 --out /tmp/swe-tasks.json

数据根可用 --root 或 env PAPER_DATASETS_ROOT 覆盖（测试用临时目录，零网络）。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import random
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SEED_DEFAULT = 20271117
BUDGET_TOKENS_DEFAULT = 5_000_000
STRATA = ("easy", "medium", "hard")
#: 预算帽默认值写进 schema 的示例值与实现一致——测试钉住这个等式。
SCHEMA_BUDGET_EXAMPLE = 5000000

_DATASETS_ROOT_DEFAULT = "~/life/eval/paper/datasets"

# ── 源版本钉死（现场探查 2026-11-18，见模块 docstring）─────────────────────────
MBPP_COMMIT = "f46ca8374b4cddef97ca4208ad986049d74d296a"
HUMANEVAL_COMMIT = "b9453e8f1865df0a0057a1383767caa400acfbcf"
MARBLE_COMMIT = "eae9f15e5b9f1e808f8ff61800b129d5538c1b47"
TAU2_COMMIT = "c06b07dd7c4d4ec61ba6ff9bcdf0b15dd7ef36d4"
SWEBENCH_DATASET_COMMIT = "b0dde1093fe417d83b7184254edf8199c1f0dff5"
SWEBENCH_TOTAL_ROWS = 300

_RAW = "https://raw.githubusercontent.com"
_ROWS_API = ("https://datasets-server.huggingface.co/rows"
             "?dataset=SWE-bench%2FSWE-bench_Lite&config=default&split=test"
             "&offset={offset}&length=100")


class DatasetNotAvailable(RuntimeError):
    """数据集未下载或下载不完整——调用方必须显式处理，禁止静默空转。"""


# ── SWE-bench Lite 的 ARM（aarch64）可行性分类 ────────────────────────────────
#: True = 纯 Python 本体，Pi 上可试（依赖全部纯 Python 或有 PyPI 官方 aarch64 wheel）；
#: False = 本体即 C/Cython 重依赖（Pi 构建环境不可控）。
#: repo 名以 2026-11-18 实测 300 实例为准（如 requests 实际挂在 psf/requests）。
#: 未知 repo 一律保守 False——宁可漏掉一道题，不可给评测留一个必炸的环境。
ARM_REPO_CLASS: dict[str, tuple[bool, str]] = {
    "django/django": (True, "纯 Python web 框架，aarch64 pip 可装"),
    "sympy/sympy": (True, "纯 Python 符号计算（依赖 mpmath，同为纯 Python）"),
    "sphinx-doc/sphinx": (True, "纯 Python 文档工具链"),
    "psf/requests": (True, "纯 Python HTTP 库"),
    "pytest-dev/pytest": (True, "纯 Python 测试框架（attrs/iniconfig/pluggy 均纯 Python）"),
    "pylint-dev/pylint": (True, "纯 Python 静态检查器（依赖 astroid，纯 Python）"),
    "pallets/flask": (True, "纯 Python web 微框架"),
    "pydata/xarray": (True, "纯 Python 本体；依赖 numpy/pandas（PyPI 官方 aarch64 wheel）"),
    "mwaskom/seaborn": (True, "纯 Python 本体；依赖 numpy/pandas/matplotlib aarch64 wheel"),
    "astropy/astropy": (False, "C/Cython 扩展重，依赖 numpy，Pi 构建环境不可控"),
    "matplotlib/matplotlib": (False, "本体即 C 扩展绘图栈（依赖 numpy/freetype）"),
    "scikit-learn/scikit-learn": (False, "本体即 Cython 编译链（依赖 numpy/scipy）"),
}


def _arm_class(repo: str) -> tuple[bool, str]:
    if repo in ARM_REPO_CLASS:
        flag, note = ARM_REPO_CLASS[repo]
        return flag, note
    return False, "repo 不在已知分类表——保守按不可试处理"


# ── MARBLE 编码场景模板（coding_main.jsonl 全 100 场景共用的固定结构）──────────
#: goal 包装用；关系图与角色档案取自场景原文（见 docstring 发现 2）。
MARBLE_SCENE_PREAMBLE = "Software Development Task:"
MARBLE_SCENE_ROLES = (
    "agent1 — Senior Software Developer：从零搭建代码框架",
    "agent2 — Senior Software Developer：补全缺失功能",
    "agent3 — Senior Software Developer：修复既有问题与优化",
)
MARBLE_SCENE_RELATION = "collaborates with"


def _marble_goal_header(scene_no: int, commit8: str) -> str:
    """MARBLE 编码场景包装头：题目名 + 场景号（确定性轮转）+ 固定协作模板。"""
    roles = "；".join(MARBLE_SCENE_ROLES)
    return (f"{MARBLE_SCENE_PREAMBLE}（MARBLE coding 场景适配，scene#{scene_no}，"
            f"模板 commit {commit8}；协作团队 {len(MARBLE_SCENE_ROLES)} 人全连通 "
            f"\"{MARBLE_SCENE_RELATION}\"：{roles}）")


# ── 数据源登记表 ──────────────────────────────────────────────────────────────
def _mbpp_files() -> list[dict]:
    base = f"{_RAW}/google-research/google-research/{MBPP_COMMIT}/mbpp"
    return [
        {"path": "sanitized-mbpp.json",
         "url": f"{base}/sanitized-mbpp.json",
         "source_commit": MBPP_COMMIT},
        {"path": "mbpp.jsonl",
         "url": f"{base}/mbpp.jsonl",
         "source_commit": MBPP_COMMIT},
    ]


def _humaneval_files() -> list[dict]:
    return [
        {"path": "HumanEval.jsonl.gz",
         "url": f"{_RAW}/openai/human-eval/{HUMANEVAL_COMMIT}/data/HumanEval.jsonl.gz",
         "source_commit": HUMANEVAL_COMMIT},
    ]


def _swebench_files() -> list[dict]:
    # 派生文件由分页 API 拼装而成，manifest 里同时登记三条页 URL 供审计。
    return [{"path": "swebench-lite-test.jsonl", "url": _ROWS_API.format(offset=0),
             "source_commit": SWEBENCH_DATASET_COMMIT,
             "page_urls": [_ROWS_API.format(offset=o) for o in (0, 100, 200)]}]


def _tau2_files() -> list[dict]:
    base = f"{_RAW}/sierra-research/tau2-bench/{TAU2_COMMIT}/data/tau2/domains"
    return [
        {"path": "retail/tasks.json", "url": f"{base}/retail/tasks.json",
         "source_commit": TAU2_COMMIT},
        {"path": "retail/policy.md", "url": f"{base}/retail/policy.md",
         "source_commit": TAU2_COMMIT},
        {"path": "retail/db.json", "url": f"{base}/retail/db.json",
         "source_commit": TAU2_COMMIT},
        {"path": "telecom/tasks.json", "url": f"{base}/telecom/tasks.json",
         "source_commit": TAU2_COMMIT},
        {"path": "telecom/main_policy.md", "url": f"{base}/telecom/main_policy.md",
         "source_commit": TAU2_COMMIT},
        {"path": "telecom/db.toml", "url": f"{base}/telecom/db.toml",
         "source_commit": TAU2_COMMIT},
    ]


def _marble_files() -> list[dict]:
    return [
        {"path": "coding_main.jsonl",
         "url": f"{_RAW}/ulab-uiuc/MARBLE/{MARBLE_COMMIT}"
                f"/multiagentbench/coding/coding_main.jsonl",
         "source_commit": MARBLE_COMMIT},
    ]


def _tag(commit: str) -> str:
    return f"r3-{commit[:8]}"


SOURCES: dict[str, dict] = {
    "mbpp": {"tag": _tag(MBPP_COMMIT), "files": _mbpp_files(),
             "notes": ["主题库=sanitized-mbpp.json（427，评测级子集）；mbpp.jsonl(974) 备查"]},
    "humaneval": {"tag": _tag(HUMANEVAL_COMMIT), "files": _humaneval_files(),
                  "notes": ["164 题；check() 风格验收映射见 docstring"]},
    "swebench_lite": {"tag": _tag(SWEBENCH_DATASET_COMMIT), "files": _swebench_files(),
                      "notes": ["300 实例来自官方 datasets-server rows API（split=test）；"
                                "main 分支 parquet 为官方原始投放（stdlib 不可读）",
                                "官方 harness=x86+docker：Pi 不可行，验收口径偏差见 docstring"]},
    "tau2_bench": {"tag": _tag(TAU2_COMMIT), "files": _tau2_files(),
                   "notes": ["只交付 loader（需 LLM 用户模拟器，集成缓行）；"
                             "该版本无 domain.json，任务在 data/tau2/domains/<d>/tasks.json"]},
    "marble_scenes": {"tag": _tag(MARBLE_COMMIT), "files": _marble_files(),
                      "notes": ["参考数据：MultiAgentBench 编码场景 100 条；"
                                "mbpp/humaneval 的 goal 包装模板出处"]},
}
SELECTABLE = ("mbpp", "humaneval", "swebench_lite")


# ── IO 原语 ───────────────────────────────────────────────────────────────────
def _default_root() -> Path:
    return Path(os.environ.get("PAPER_DATASETS_ROOT", _DATASETS_ROOT_DEFAULT)).expanduser()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fetch(url: str, timeout: int = 300) -> bytes:
    req = urllib.request.Request(
        url, headers={"User-Agent": "agent-stack-paper-datasets/1.0 (paper-2027 R3)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── 下载与 manifest ───────────────────────────────────────────────────────────
def _check_files(ddir: Path, manifest: dict) -> list[str]:
    """逐文件核对磁盘 sha 与 manifest；返回问题清单（空=全部一致）。"""
    problems: list[str] = []
    for f in manifest["files"]:
        p = ddir / f["path"]
        if not p.is_file():
            problems.append(f"缺失 {f['path']}")
            continue
        disk = _sha256(p.read_bytes())
        if disk != f["sha256"]:
            problems.append(f"sha 不一致 {f['path']}（磁盘 {disk[:12]}… manifest {f['sha256'][:12]}…）")
    return problems


def _fetch_file(name: str, file_spec: dict, fetch) -> bytes:
    """取单个文件字节；swebench_lite 走分页 API 拼装。"""
    raw = fetch(file_spec["url"])
    if name == "swebench_lite":
        raw = _assemble_swebench_rows(file_spec, fetch)
    return raw


def _dataset_payload(name: str, fetch) -> dict[str, bytes]:
    """取一个数据集的全部文件字节。"""
    return {f["path"]: _fetch_file(name, f, fetch) for f in SOURCES[name]["files"]}


def _assemble_swebench_rows(file_spec: dict, fetch) -> bytes:
    rows: list[dict] = []
    for url in file_spec["page_urls"]:
        doc = json.loads(fetch(url).decode("utf-8"))
        if doc.get("num_rows_total") != SWEBENCH_TOTAL_ROWS:
            raise RuntimeError(
                f"datasets-server num_rows_total={doc.get('num_rows_total')}"
                f" != 预注册钉死值 {SWEBENCH_TOTAL_ROWS}——上游漂移，拒绝入库")
        rows.extend(r["row"] for r in doc["rows"])
    if len(rows) != SWEBENCH_TOTAL_ROWS:
        raise RuntimeError(f"rows 合计 {len(rows)} != {SWEBENCH_TOTAL_ROWS}")
    lines = [json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _count_tasks(name: str, payload: dict[str, bytes]) -> dict:
    if name == "mbpp":
        return {"sanitized_tasks": len(json.loads(payload["sanitized-mbpp.json"].decode("utf-8"))),
                "full_jsonl_tasks": sum(1 for _ in payload["mbpp.jsonl"].decode("utf-8").splitlines())}
    if name == "humaneval":
        return {"tasks": sum(1 for _ in gzip.decompress(payload["HumanEval.jsonl.gz"]).decode("utf-8").splitlines())}
    if name == "swebench_lite":
        return {"instances": sum(1 for _ in payload["swebench-lite-test.jsonl"].decode("utf-8").splitlines())}
    if name == "tau2_bench":
        return {d: len(json.loads(payload[f"{d}/tasks.json"].decode("utf-8")))
                for d in ("retail", "telecom")}
    if name == "marble_scenes":
        return {"scenes": sum(1 for _ in payload["coding_main.jsonl"].decode("utf-8").splitlines())}
    raise ValueError(f"未知数据集 {name}")


def download_dataset(name: str, root: Path, *, fetch=_fetch) -> dict:
    """下载/校验一个数据集，返回 manifest。幂等：sha 全一致时零网络、不重写 manifest。"""
    spec = SOURCES[name]
    ddir = root / name / spec["tag"]
    mpath = ddir / "manifest.json"
    old: dict | None = None
    if mpath.is_file():
        old = json.loads(mpath.read_text(encoding="utf-8"))
        problems = _check_files(ddir, old)
        if not problems:
            return old
        print(f"[{name}] 现有 manifest 与磁盘不符（{len(problems)} 项），只重拉损坏项")
        old_by_path = {f["path"]: f for f in old["files"]}
        need_rebuild = False
        for f in spec["files"]:
            rec = old_by_path.get(f["path"])
            p = ddir / f["path"]
            if rec is not None and p.is_file() \
                    and _sha256(p.read_bytes()) == rec["sha256"]:
                continue  # 磁盘与 manifest 一致：不重拉
            raw = _fetch_file(name, f, fetch)
            _write_atomic(p, raw)
            if rec is None or _sha256(raw) != rec["sha256"]:
                need_rebuild = True  # 上游内容漂移/结构变更 → 全量重建
                break
        if not need_rebuild and not _check_files(ddir, old):
            return old  # 重拉后内容复原 → 保留原 manifest（registered_at 不漂）
    payload = _dataset_payload(name, fetch)
    files = []
    for f in spec["files"]:
        raw = payload[f["path"]]
        _write_atomic(ddir / f["path"], raw)
        files.append({"path": f["path"], "url": f["url"], "sha256": _sha256(raw),
                      "bytes": len(raw), "source_commit": f["source_commit"],
                      **({"page_urls": f["page_urls"]} if "page_urls" in f else {})})
    manifest = {
        "name": name,
        "version": spec["tag"],
        "registered_at": _now_iso(),
        "files": files,
        "counts": _count_tasks(name, payload),
        "notes": spec["notes"],
    }
    _write_atomic(mpath, json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"))
    return manifest


# ── 数据读取（含 sha 校验，防静默损坏）────────────────────────────────────────
def _load_dir(name: str, root: Path) -> tuple[Path, dict]:
    spec = SOURCES[name]
    ddir = root / name / spec["tag"]
    mpath = ddir / "manifest.json"
    if not mpath.is_file():
        raise DatasetNotAvailable(
            f"{name}@{spec['tag']} 未下载：先跑 "
            f"python3 scripts/paper_datasets.py download --dataset {name}"
            f"（期望目录 {ddir}）")
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    problems = _check_files(ddir, manifest)
    if problems:
        raise DatasetNotAvailable(
            f"{name}@{spec['tag']} 下载不完整/被改动：{'; '.join(problems)}"
            f"——重跑 download 修复")
    return ddir, manifest


def load_mbpp(root: Path) -> list[dict]:
    ddir, _ = _load_dir("mbpp", root)
    return json.loads((ddir / "sanitized-mbpp.json").read_text(encoding="utf-8"))


def load_humaneval(root: Path) -> list[dict]:
    ddir, _ = _load_dir("humaneval", root)
    blob = (ddir / "HumanEval.jsonl.gz").read_bytes()
    text = gzip.decompress(blob).decode("utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def load_swebench_rows(root: Path) -> list[dict]:
    ddir, _ = _load_dir("swebench_lite", root)
    text = (ddir / "swebench-lite-test.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def load_marble_scenes(root: Path) -> list[dict]:
    ddir, _ = _load_dir("marble_scenes", root)
    text = (ddir / "coding_main.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def load_tau2_domain(root: Path, domain: str) -> dict:
    """tau2-bench 数据面 loader：tasks.json + policy 原文 + db 路径。

    只读数据不做适配——对话任务需要 LLM 用户模拟器，集成缓行（docstring 声明）。
    """
    if domain not in ("retail", "telecom"):
        raise ValueError(f"tau2 domain 仅支持 retail/telecom，收到 {domain!r}")
    ddir, manifest = _load_dir("tau2_bench", root)
    tasks = json.loads((ddir / domain / "tasks.json").read_text(encoding="utf-8"))
    if not isinstance(tasks, list) or not tasks:
        raise DatasetNotAvailable(f"tau2 {domain}/tasks.json 形状异常（list 且非空才合法）")
    policy = (ddir / domain / ("main_policy.md" if domain == "telecom" else "policy.md"))
    db = (ddir / domain / ("db.toml" if domain == "telecom" else "db.json"))
    return {"domain": domain, "version": manifest["version"], "tasks": tasks,
            "policy_text": policy.read_text(encoding="utf-8"),
            "policy_path": str(policy), "db_path": str(db)}


# ── PASS_TO_PASS / FAIL_TO_PASS 的字符串二次解析（已知坑）─────────────────────
def _maybe_json_list(value) -> list[str]:
    """HF 数据里 FAIL_TO_PASS/PASS_TO_PASS 可能是 list、JSON 字符串或逗号串。

    统一收敛为 list[str]；三种形状都钉在单测里。
    """
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    text = str(value).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return [s.strip() for s in text.split(",") if s.strip()]
    if isinstance(parsed, list):
        return [str(v) for v in parsed]
    return [str(parsed)]


# ── 难度代理分层 ──────────────────────────────────────────────────────────────
def _rank_strata(keys: list[str], scores: dict[str, int]) -> dict[str, str]:
    """按 (score, key) 排序后三等分位切 easy/medium/hard（位置法，确定性）。"""
    order = sorted(keys, key=lambda k: (scores[k], k))
    total = len(order)
    cut1, cut2 = total // 3, (total * 2) // 3
    out: dict[str, str] = {}
    for i, key in enumerate(order):
        out[key] = "easy" if i < cut1 else ("medium" if i < cut2 else "hard")
    return out


# ── 适配器：数据集记录 → 统一 task spec ───────────────────────────────────────
def _artifact(path: str, content: str) -> dict:
    return {"path": path, "content": content,
            "sha256": _sha256(content.encode("utf-8"))}


def _tamper_check(path: str, sha: str) -> str:
    return f'[ "$(sha256sum {path} | cut -d\' \' -f1)" = "{sha}" ]'


def _marble_scene_no(dataset_key: str, task_id: str) -> int:
    """场景号：sha256 派生的确定性轮转（禁用内置 hash——PYTHONHASHSEED 会漂）。"""
    digest = hashlib.sha256(f"{dataset_key}:{task_id}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 100 + 1


def _marble_meta(dataset_key: str, task_id: str) -> dict:
    return {"marble": {"commit": MARBLE_COMMIT, "scene_file":
                       "multiagentbench/coding/coding_main.jsonl",
                       "scene_no": _marble_scene_no(dataset_key, task_id)}}


def adapt_mbpp(records: list[dict], version: str) -> list[dict]:
    """MBPP sanitized → 统一 task spec。验收 = 官方 test_list 逐行 assert。"""
    scores = {str(r["task_id"]): 100 * len(r["test_list"]) + len(r["prompt"])
              for r in records}
    strata = _rank_strata([str(r["task_id"]) for r in records], scores)
    tasks = []
    for r in records:
        tid = str(r["task_id"])
        imports = list(r.get("test_imports") or [])
        test_list = list(r["test_list"])
        test_code = (
            f"# MBPP task {tid} —— 官方 test_list（sanitized-mbpp.json @ {MBPP_COMMIT[:8]}）\n"
            f"# 由 scripts/paper_datasets.py 生成；落位 worktree 根目录。\n"
            f"# 被测 agent 只许改 solution.py，改本文件=验收作弊。\n"
            + "\n".join(imports) + "\n"
            + "import solution as _solution\n"
            + "# `import *` 会跳过下划线名（MBPP 实测有 _sum 等函数名）——显式并入全部公开名\n"
            + "globals().update({k: v for k, v in vars(_solution).items()\n"
            + "                  if not k.startswith('__')})\n\n"
            + "\n".join(test_list) + "\n"
            + f'print("MBPP {tid}: {len(test_list)} checks passed")\n'
        )
        art_test = _artifact(f"test_mbpp_{tid}.py", test_code)
        solution_stub = (
            f"# solution.py —— MBPP task {tid} 存根（勿放参考答案）。\n"
            f"# 实现题面要求的函数；函数名/签名以 test_mbpp_{tid}.py 断言为准。\n"
        )
        art_solution = _artifact("solution.py", solution_stub)
        scene_no = _marble_scene_no("mbpp", tid)
        goal = (f"{_marble_goal_header(scene_no, MBPP_COMMIT[:8])}\n\n"
                f"{r['prompt']}\n\n"
                f"交付约定：在 worktree 的 solution.py 中实现题面要求的函数"
                f"（函数名与签名以 test_mbpp_{tid}.py 的断言为准，MBPP 题面不含函数名"
                f"是官方协议的一部分）。")
        tasks.append({
            "id": f"mbpp-{tid}",
            "dataset": f"mbpp@{version}",
            "goal": goal,
            "acceptance": {"verify_commands": [
                _tamper_check(art_test["path"], art_test["sha256"]),
                f"python3 test_mbpp_{tid}.py"]},
            "workspace_setup": "评测 harness 在 run 前把 artifacts 逐条写入 worktree 根"
                               "（test_mbpp_%s.py + solution.py 存根）；python3 可用，"
                               "无 pytest/网络。" % tid,
            "budget_tokens": BUDGET_TOKENS_DEFAULT,
            "difficulty": strata[tid],
            "artifacts": [art_test, art_solution],
            "meta": _marble_meta("mbpp", tid),
        })
    return tasks


def adapt_humaneval(records: list[dict], version: str) -> list[dict]:
    """HumanEval → 统一 task spec。验收 = 官方 check() harness。"""
    scores = {r["task_id"]: 100 * max(r["test"].count("\n"), 1) + len(r["prompt"])
              for r in records}
    strata = _rank_strata([r["task_id"] for r in records], scores)
    tasks = []
    for r in records:
        tid = r["task_id"]                      # 形如 HumanEval/0
        fid = tid.replace("/", "_")             # HumanEval_0（路径安全）
        entry = r["entry_point"]
        check_code = (
            f"# HumanEval {tid} —— 官方 test 字段原文（@ {HUMANEVAL_COMMIT[:8]}）\n"
            f"# 由 scripts/paper_datasets.py 生成；落位 worktree 根目录 check.py。\n"
            f"# 被测 agent 只许改 solution.py，改本文件=验收作弊。\n\n"
            + r["test"] + "\n"
        )
        art_check = _artifact("check.py", check_code)
        art_solution = _artifact("solution.py", r["prompt"])
        # 官方 harness 把 prompt+补全+test concat 进同一 exec 命名空间；实测 4/164 题
        # （HumanEval/32/33/38/50）的 test 引用 prompt 里的辅助函数——`from check import
        # check` 的 check 闭包看不到别处的 globals，-c 单行 import 也不行。
        # run_check.py 复刻官方语义：solution.py + check.py 两个源文件 concat 后在
        # 同一命名空间 exec（与官方 execution.py 的 exec(check_program, globals) 等价）。
        runner_code = (
            f"# HumanEval {tid} 验收入口 —— 复刻官方 concat 执行语义。\n"
            f"# 由 scripts/paper_datasets.py 生成；被测 agent 只许改 solution.py。\n"
            "import pathlib\n\n"
            "_src = (pathlib.Path('solution.py').read_text(encoding='utf-8') + '\\n'\n"
            "        + pathlib.Path('check.py').read_text(encoding='utf-8'))\n"
            "exec(compile(_src, '<humaneval-concat>', 'exec'), globals())\n\n"
            f"check({entry})\n"
            f'print("HumanEval {tid}: check() passed")\n'
        )
        art_runner = _artifact("run_check.py", runner_code)
        scene_no = _marble_scene_no("humaneval", tid)
        goal = (f"{_marble_goal_header(scene_no, MARBLE_COMMIT[:8])}\n\n"
                f"补全 solution.py 中函数 {entry} 的实现——签名与 docstring 已按官方 "
                f"prompt 原文就位，不要改动签名（prompt 里的辅助函数保持可用）。"
                f"验收以 check.py（官方 test 字段）为准。")
        tasks.append({
            "id": f"humaneval-{fid}",
            "dataset": f"humaneval@{version}",
            "goal": goal,
            "acceptance": {"verify_commands": [
                _tamper_check("check.py", art_check["sha256"]),
                _tamper_check("run_check.py", art_runner["sha256"]),
                "python3 run_check.py"]},
            "workspace_setup": "评测 harness 在 run 前把 artifacts 逐条写入 worktree 根"
                               "（check.py + run_check.py + solution.py=prompt 存根）；"
                               "被测 agent 只改 solution.py 的函数体；python3 可用，"
                               "无 pytest/网络。",
            "budget_tokens": BUDGET_TOKENS_DEFAULT,
            "difficulty": strata[tid],
            "artifacts": [art_check, art_runner, art_solution],
            "meta": {"human_eval_id": tid, "entry_point": entry,
                     "marble": _marble_meta("humaneval", tid)["marble"]},
        })
    return tasks


def adapt_swebench(rows: list[dict], version: str) -> list[dict]:
    """SWE-bench Lite → 统一 task spec（官方 harness 偏差见 docstring 声明段）。"""
    for r in rows:
        for field in ("instance_id", "repo", "base_commit", "problem_statement"):
            if not r.get(field):
                raise ValueError(f"SWE-bench 记录缺字段 {field}：{r.get('instance_id')!r}")
    scores = {r["instance_id"]:
              100 * len(_maybe_json_list(r.get("FAIL_TO_PASS"))) + len(r["problem_statement"])
              for r in rows}
    strata = _rank_strata([r["instance_id"] for r in rows], scores)
    tasks = []
    for r in rows:
        iid = r["instance_id"]
        repo = r["repo"]
        arm_try, arm_note = _arm_class(repo)
        f2p = _maybe_json_list(r.get("FAIL_TO_PASS"))
        p2p = _maybe_json_list(r.get("PASS_TO_PASS"))
        verify = (f"python3 -m pytest {' '.join(f2p)} -q"
                  if f2p else "echo 'no FAIL_TO_PASS recorded——该实例缺验收锚点，禁用'")
        goal = (f"[SWE-bench Lite | {repo} | base {r['base_commit'][:8]}]\n\n"
                f"{r['problem_statement']}")
        tasks.append({
            "id": f"swebench-lite-{iid}",
            "dataset": f"swebench_lite@{version}",
            "goal": goal,
            "acceptance": {"verify_commands": [verify],
                           "fail_to_pass": f2p, "pass_to_pass": p2p},
            "workspace_setup": f"git clone https://github.com/{repo}.git && "
                               f"git checkout {r['base_commit']}"
                               + (f" && 参考 environment_setup_commit="
                                  f"{r.get('environment_setup_commit')}" if r.get("environment_setup_commit") else "")
                               + "；官方 harness 为 x86+docker，本项目不用（偏差见模块 "
                                 "docstring）；ARM："
                               + ("可试" if arm_try else "不可试")
                               + f"——{arm_note}。",
            "budget_tokens": BUDGET_TOKENS_DEFAULT,
            "difficulty": strata[iid],
            "meta": {"repo": repo, "base_commit": r["base_commit"],
                     "version_tag": r.get("version"), "arm_try": arm_try,
                     "arm_note": arm_note,
                     "strata_score": scores[iid],
                     "hf_dataset": "SWE-bench/SWE-bench_Lite",
                     "hf_commit": SWEBENCH_DATASET_COMMIT},
        })
    return tasks


# ── schema 校验 ───────────────────────────────────────────────────────────────
def _validate_id(task: dict, bad: list[str]) -> None:
    if not isinstance(task.get("id"), str) or not task["id"]:
        bad.append("id 缺失或非字符串")
    elif "/" in task["id"]:
        bad.append("id 含路径分隔符")


def _validate_dataset_goal(task: dict, bad: list[str]) -> None:
    dataset = task.get("dataset") or ""
    name, _, ver = dataset.partition("@")
    if not name or not ver:
        bad.append("dataset 必须形如 name@version")
    elif name not in SOURCES:
        bad.append(f"dataset 未知源 {name!r}")
    elif not task.get("goal"):
        bad.append("goal 缺失")


def _validate_acceptance(task: dict, bad: list[str]) -> None:
    acc = task.get("acceptance") or {}
    vcs = acc.get("verify_commands")
    if not isinstance(vcs, list) or not vcs or not all(
            isinstance(c, str) and c.strip() for c in vcs):
        bad.append("acceptance.verify_commands 必须是非空字符串列表")
    for key in ("fail_to_pass", "pass_to_pass"):
        if key in acc and (not isinstance(acc[key], list)
                           or not all(isinstance(x, str) for x in acc[key])):
            bad.append(f"acceptance.{key} 必须是 list[str]")


def _validate_workspace(task: dict, bad: list[str]) -> None:
    if not isinstance(task.get("workspace_setup"), str) or not task["workspace_setup"]:
        bad.append("workspace_setup 缺失")


def _validate_budget(task: dict, bad: list[str]) -> None:
    budget = task.get("budget_tokens")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
        bad.append(f"budget_tokens 必须是正整数，收到 {budget!r}")


def _validate_difficulty(task: dict, bad: list[str]) -> None:
    if task.get("difficulty") not in STRATA:
        bad.append(f"difficulty 必须取 {STRATA}，收到 {task.get('difficulty')!r}")


def _validate_artifacts(task: dict, bad: list[str]) -> None:
    arts = task.get("artifacts")
    if arts is not None and (not isinstance(arts, list) or not all(
            isinstance(a, dict) and isinstance(a.get("path"), str)
            and isinstance(a.get("content"), str) for a in arts)):
        bad.append("artifacts 必须是 {path, content} 列表")


def validate_task(task: dict) -> list[str]:
    """统一 schema 校验；返回违例清单（空=合法）。"""
    bad: list[str] = []
    _validate_id(task, bad)
    _validate_dataset_goal(task, bad)
    _validate_acceptance(task, bad)
    _validate_workspace(task, bad)
    _validate_budget(task, bad)
    _validate_difficulty(task, bad)
    _validate_artifacts(task, bad)
    return bad


# ── 确定性子集选择 ────────────────────────────────────────────────────────────
def _quotas(n: int, avail: dict[str, int]) -> dict[str, int]:
    """base=N//3 每 stratum，余量按 [easy, medium, hard] 优先轮转，受池量约束。"""
    quotas = {s: min(n // 3, avail[s]) for s in STRATA}
    remaining = n - sum(quotas.values())
    i = 0
    while remaining > 0:
        s = STRATA[i % len(STRATA)]
        if quotas[s] < avail[s]:
            quotas[s] += 1
            remaining -= 1
        i += 1
        if i > 3 * n + 3:
            raise ValueError(f"题池不足以分层取 {n} 题：可用 {avail}")
    return quotas


def select_tasks(tasks: list[dict], *, n: int, seed: int, dataset: str) -> list[dict]:
    """同 (dataset, seed) 同题序（与 n 无关 → pilot 嵌套于主实验，无污染）。"""
    if n <= 0:
        raise ValueError(f"n 必须 >0，收到 {n}")
    pool = list(tasks)
    if len(pool) < n:
        raise ValueError(f"题池 {len(pool)} < 请求 {n}——降低 n 或补数据")
    rng = random.Random(f"{dataset}:{seed}")
    avail = {s: sum(1 for t in pool if t["difficulty"] == s) for s in STRATA}
    quotas = _quotas(n, avail)
    picked: list[dict] = []
    for s in STRATA:
        members = sorted((t for t in pool if t["difficulty"] == s),
                         key=lambda t: t["id"])
        rng.shuffle(members)
        picked.extend(members[:quotas[s]])
    return sorted(picked, key=lambda t: (STRATA.index(t["difficulty"]), t["id"]))


# ── select 子命令 ─────────────────────────────────────────────────────────────
def build_tasks(name: str, root: Path, *, include_noarm: bool = False) -> list[dict]:
    """读数据 → 适配 → 全量 schema 校验。校验失败直接红，不静默。"""
    if name == "mbpp":
        tasks = adapt_mbpp(load_mbpp(root), SOURCES["mbpp"]["tag"])
    elif name == "humaneval":
        tasks = adapt_humaneval(load_humaneval(root), SOURCES["humaneval"]["tag"])
    elif name == "swebench_lite":
        tasks = adapt_swebench(load_swebench_rows(root), SOURCES["swebench_lite"]["tag"])
        if not include_noarm:
            tasks = [t for t in tasks if t["meta"]["arm_try"]]
            if not tasks:
                raise DatasetNotAvailable("ARM 过滤后题池为空——用 --include-noarm 或补分类表")
        # 难度分层在选择池上重算：ARM 过滤会抽走整段代理分层，在全量上定的
        # difficulty 对过滤后的池失真。同 (dataset, seed) 的确定性不受影响。
        rescore = {t["id"]: t["meta"]["strata_score"] for t in tasks}
        strata = _rank_strata([t["id"] for t in tasks], rescore)
        for t in tasks:
            t["difficulty"] = strata[t["id"]]
    else:
        raise ValueError(f"{name} 不可 select："
                         + ("tau2-bench 只交付 loader（需 LLM 用户模拟器，集成缓行），"
                            "适配进统一 schema 属后续工位" if name == "tau2_bench"
                            else "参考数据集，无任务"))
    for t in tasks:
        bad = validate_task(t)
        if bad:
            raise ValueError(f"适配产物违反统一 schema：{t.get('id')!r} → {'; '.join(bad)}")
    return tasks


def cmd_select(args) -> int:
    root = Path(args.root).expanduser() if args.root else _default_root()
    tasks = build_tasks(args.dataset, root, include_noarm=args.include_noarm)
    chosen = select_tasks(tasks, n=args.n, seed=args.seed, dataset=args.dataset)
    strata = {s: sum(1 for t in chosen if t["difficulty"] == s) for s in STRATA}
    doc = {"tasks": chosen, "meta": {
        "dataset": args.dataset,
        "version": SOURCES[args.dataset]["tag"],
        "seed": args.seed, "n": args.n, "strata": strata,
        "arm_filter": args.dataset == "swebench_lite" and not args.include_noarm,
        "note": "PREREGISTRATION R3 适配器交付物；regenerate: "
                f"python3 scripts/paper_datasets.py select --dataset {args.dataset} "
                f"--n {args.n} --seed {args.seed}",
    }}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8")
    print(f"[{args.dataset}] 选中 {len(chosen)} 题（{strata}）→ {out}")
    return 0


def cmd_download(args) -> int:
    root = Path(args.root).expanduser() if args.root else _default_root()
    names = list(SOURCES) if args.dataset == "all" else [args.dataset]
    if args.dataset != "all" and args.dataset not in SOURCES:
        raise SystemExit(f"未知数据集 {args.dataset!r}；可选：{', '.join(SOURCES)} 或 all")
    for name in names:
        m = download_dataset(name, root, fetch=_fetch)
        files = m["files"]
        print(f"[{name}] {m['version']} 题数={m['counts']} 文件="
              + ", ".join(f"{f['path']}({f['bytes']}B sha {f['sha256'][:12]}…)"
                          for f in files))
    return 0


def cmd_verify(args) -> int:
    root = Path(args.root).expanduser() if args.root else _default_root()
    names = list(SOURCES) if args.dataset == "all" else [args.dataset]
    failures = 0
    for name in names:
        try:
            ddir, manifest = _load_dir(name, root)
        except DatasetNotAvailable as exc:
            print(f"[{name}] ✗ {exc}")
            failures += 1
            continue
        problems = _check_files(ddir, manifest)
        if problems:
            print(f"[{name}] ✗ {problems}")
            failures += 1
        else:
            print(f"[{name}] ✓ {manifest['version']} {len(manifest['files'])} 文件 sha 全一致")
    return 1 if failures else 0


def cmd_list(args) -> int:
    root = Path(args.root).expanduser() if args.root else _default_root()
    for name, spec in SOURCES.items():
        ddir = root / name / spec["tag"]
        mpath = ddir / "manifest.json"
        state = "未下载"
        if mpath.is_file():
            m = json.loads(mpath.read_text(encoding="utf-8"))
            problems = _check_files(ddir, m)
            state = f"{m['version']} 题数={m['counts']}" + ("" if not problems
                                                            else f"（损坏 {len(problems)} 项，跑 verify）")
        print(f"{name:14s} {state}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("download", help="下载/幂等校验数据集到数据根")
    p.add_argument("--dataset", required=True, help="mbpp|humaneval|swebench_lite|tau2_bench|marble_scenes|all")
    p.add_argument("--root", default=None)
    p.set_defaults(fn=cmd_download)
    p = sub.add_parser("select", help="确定性子集选择 → 统一 task spec tasks.json")
    p.add_argument("--dataset", required=True, choices=SELECTABLE)
    p.add_argument("--n", type=int, required=True)
    p.add_argument("--seed", type=int, default=SEED_DEFAULT)
    p.add_argument("--out", required=True)
    p.add_argument("--root", default=None)
    p.add_argument("--include-noarm", action="store_true",
                   help="swebench_lite：不过滤 ARM 不可试实例")
    p.set_defaults(fn=cmd_select)
    p = sub.add_parser("verify", help="重算磁盘 sha 与 manifest 比对")
    p.add_argument("--dataset", default="all")
    p.add_argument("--root", default=None)
    p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("list", help="列出各数据集下载状态")
    p.add_argument("--root", default=None)
    p.set_defaults(fn=cmd_list)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
