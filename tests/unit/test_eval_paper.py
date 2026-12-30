#!/usr/bin/env python3
"""eval_paper 单测 —— paper-2027 P1 评测器（零真额度，fresh HOME，fake 全链）。

钉住的行为（PREREGISTRATION.md R2/R4/R5/R6/R8.3 + 模块 docstring）：
  [A] Wilson 95% CI 边界：空分母 (0,0)；0%/100% 占比上/下界不越 [0,1]；
      点估计落在区间内
  [B] bootstrap 配对差：seed 钉死 → 同输入同输出（R5 预注册纪律）；
      区间有序且含点估计邻域
  [C] 全部执行臂已退役（S0/C0 经典、R1 legacy unit_runner；R0 待 B3）：
      新执行必须明确报错，禁止改标充当现役臂；统计段用明确标注的
      历史臂夹具（3 task × R1 × k=2 = 6 行）
  [D] collect 指标（纯函数）：臂级 first_pass/逃逸率与 Wilson 区间、
      单位交付 token、pass^k、题×臂配对 bootstrap、pivot、R3 剔除候选
  [E] collect CLI 子进程：--json 与表格两种形态 rc=0
  [F] R6 预算帽账面：censored 行入 collect 计数且不算交付；
      带预算帽的新执行同样因臂退役被拒（不假装触帽 run）
  [G] R0 不可行路径：apply_arm_overlay/run_one 显式 NotImplementedError；
      CLI run --arm R0 rc=2 并说明待 B3
  [H] annotate：MAST 骨架生成（每交付一行）+ --check 一致性
      （合法通过；类别/模式错配拒绝）
  [I] run-matrix（E2 扩展）：断点续跑（预置半份 runs.jsonl → 只补缺格、
      二次调用全跳过）+ 失败隔离（注入单格崩溃 → 记缺不炸矩阵）
  [I2] run-matrix CLI：R1 退役逐格记缺（rc=1、汇总可见、不写行）、
      R0 保持 NotImplementedError 语义（rc=2 待 B3）、未知臂 rc=2
  [J] report（E2 扩展）：main.tex booktabs 主表（基线 \textbf）、
      ablation.tex（R0 缺席注释占位）、三张 stdlib SVG 头部/形状合法、
      summary.json 机读数字、全产物逐字节确定性
  [J2] SVG 生成器纯函数：坐标计算与字符串渲染分离（域合法/确定性/
      矩形计数可复算）
  [K] 配对置换检验：seed 钉死确定性、方向性 p、恒等对 p=1.0、基准反转
      mean_diff 反号、小置换预算仍确定
  [L] Cohen's d（配对）：d_z=均差/差值标准差、退化输入 → None
  [M] 功效分析：两比例样本量正态近似（0.6→0.3=42、0.8→0.4=23 教科书例）
      + 达成功效回算 + power CLI
  [N] collect 扩展：permutation/cohen_d/pass_k_by_arm 入 --json、
      透视带逃逸原始分子/分母（esc_num/esc_den）、表格输出新节
  [O] Q1 现役 Quad 臂 fake 全链：临时 store 提交 → Quad 推进 closed →
      隐藏验收后置真跑 → 账本行含 tokens/wall_s/tool_calls 与同预算
      budget{tokens,wall_s,tool_calls}，标注 fake 非能力分数；隐藏验收
      失败如实 passed=false；run-matrix --arms Q1 CLI 可跑
  [O2] Q1 fake 抗宿主压力（PSI/API 饱和/活跃占满注入仍 closed，不停
      INIT）+ minimal 题 closed + 停滞早停且 step 原因入账
  [P] Q1 live preflight（注入探针离线）：全齐就绪；后端/供应探活/预算/
      隐藏验收/usage 接缝任一缺失逐条点名 fail-closed；fake 明确标注
      非 live 就绪；run_one live 不过 preflight 不启动、嵌套结果串格拒绝
  [Q] equal-budget 报告口径：live+同预算+隐藏验收齐全才
      capability_claim=true；预算不一致/fake 混入 live 拒绝出结论
      （CLI rc=2 不写产物）；纯 fake/预算未知/隐藏缺失只描述性汇总
      并 withheld 点名；逐题预算不同但同题各臂一致仍算同预算
  [R] quad_bench 同口径：fake 行 capability_claim=false、bench_report
      标注 withheld；command adapter 行隐藏验收/usage 如实入账；
      paired_summary 对混入/预算不一致拒绝

全程 fake 执行器（剧本注入面接管 complete_json/会话执行器/租约 LLM），
零真模型调用；每 run fresh tempfile HOME（run_env 隔离，退出还原）。
"""
from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY",
           "AGENT_STACK_COMPLEXITY_GATE"):
    os.environ[_k] = "0"

from _fixtures import Harness  # noqa: E402

import eval_paper as EP  # noqa: E402

h = Harness("eval_paper（paper-2027 P1 评测器）")


def _py_cmd(stmt: str) -> str:
    """三平台可执行的单行 Python 验收命令（替代 test/grep/wc/printf）。

    外层双引号包 `-c`（sh 与 cmd.exe 均认），Python 源码内部只用单引号，
    避免 POSIX 工具与 shell 引号在 Windows 上失效；断言失败即非零退出。
    """
    return f'"{sys.executable}" -c "{stmt}"'


def _py_file(path: str, *, contains=(), absent=(), patterns=(),
             min_lines=None, nonempty=True, must_exist=True) -> str:
    """等价 `test -s f` / `grep -q x f` / `grep -Eq re f` / `wc -l` 组合。"""
    if not must_exist and not (contains or absent or patterns
                               or min_lines or nonempty):
        # 纯文件存在性检查（等价 `test -f f`）。
        return _py_cmd(
            f"from pathlib import Path; assert Path({path!r}).is_file()")
    parts = ["from pathlib import Path",
             f"p=Path({path!r})",
             "assert p.is_file()",
             "t=p.read_text(encoding='utf-8')"]
    if nonempty:
        parts.append("assert t.strip()")
    for needle in contains:
        parts.append(f"assert {needle!r} in t")
    for needle in absent:
        parts.append(f"assert {needle!r} not in t")
    for regex in patterns:
        parts.append(
            "import re; assert re.search("
            f"{regex!r}, t, re.M), 'pattern not found'")
    if min_lines is not None:
        parts.append(f"assert len(t.splitlines()) >= {min_lines}")
    return _py_cmd("; ".join(parts))


def _py_write(path: str, content: str) -> str:
    return _py_cmd(
        "from pathlib import Path; "
        f"Path({path!r}).write_text({content!r}, encoding='utf-8')")


VERIFY_T1 = _py_file(
    "report.md", min_lines=4, patterns=(r"^#{1,3} ",))
VERIFY_T2 = _py_file("notes.md", contains=("设计", "风险"))
# 原 grep 匹配带引号的 JSON 键 "ok"；用 chr(34) 避免外层引号嵌套。
VERIFY_T3 = _py_file(
    "data.json", contains=(chr(34) + "ok" + chr(34),))

TASKS = [
    {"id": "t1", "goal": "写一份带标题的交付报告 report.md（至少 4 行，含验证结论）",
     "acceptance": {"verify_commands": [VERIFY_T1]},
     "artifacts": [{"path": "report.md",
                    "content": "# 交付报告 t1\n\n## 概述\n报告正文，"
                               "由评测剧本生成。\n\n## 验证结论\n"
                               "标题结构、行数与验收命令均通过。\n"}],
     "finding_id": "paper-eval-f1"},
    {"id": "t2", "goal": "整理设计说明 notes.md：设计一节、风险一节，落盘可验证",
     "acceptance": {"verify_commands": [VERIFY_T2]},
     "artifacts": [{"path": "notes.md",
                    "content": "# 设计说明 t2\n\n## 设计\n方案与取舍。\n\n"
                               "## 风险\n已知风险与缓解。\n"}],
     "finding_id": "paper-eval-f2"},
    {"id": "t3", "goal": "产出机器可读结果 data.json，字段含 ok 与统计",
     "acceptance": {"verify_commands": [VERIFY_T3]},
     "artifacts": [{"path": "data.json",
                    "content": "{\"ok\": true, \"count\": 3, \"note\": "
                               "\"paper-eval 剧本产物\"}\n"}],
     "finding_id": "paper-eval-f3"},
]

REQUIRED_ROW_KEYS = ("run_id", "task", "arm", "k", "run_ts", "config_sha",
                     "phase", "first_pass", "in_tok", "out_tok", "cache_read",
                     "calls", "duration_s", "censored", "defects")


def _spec(task: dict, arm: str, k: int, **kw) -> dict:
    d = {"task": task, "arm": arm, "k": k, "budget_tokens": None,
         "executor": "fake", "repo_root": str(ROOT)}
    d.update(kw)
    return d


def _fixture_row(task: dict, arm: str, k: int, **kw) -> dict:
    """历史臂 runs.jsonl 夹具行（明确标注：不是新执行产出）。

    全部执行臂退役后，collect/report/matrix 的统计与续跑逻辑只能用
    历史行形状验证；字段与 harvest() 的行契约对齐（REQUIRED_ROW_KEYS）。
    """
    sha = "a" * 64
    row = {"run_id": f"fixture-{task['id']}-{arm.lower()}-k{k}",
           "task": task["id"], "arm": arm, "k": k,
           "run_ts": "2026-11-19 00:00:00", "config_sha": sha,
           "config_sha_post": sha, "executor": "fake",
           "topic": f"paper-{task['id']}-{arm.lower()}-k{k}",
           "phase": "closed", "outcome": "", "first_pass": True,
           "in_tok": 1000 + 10 * k, "out_tok": 200 + k,
           "cache_read": 50, "calls": 5, "call_fail_rate": 0.0,
           "duration_s": 1.0, "censored": False, "infra_events": 0,
           "budget_tokens": None, "defects": []}
    row.update(kw)
    return row


print("\n[A] Wilson 95% CI 边界（纯函数）")
h.check("空分母 → (0,0)", EP.wilson_ci(0, 0) == (0.0, 0.0))
lo0, hi0 = EP.wilson_ci(0, 5)
h.check("0/5：下界 0、上界在 (0,1)", lo0 == 0.0 and 0.0 < hi0 < 1.0)
lo1, hi1 = EP.wilson_ci(5, 5)
h.check("5/5：下界 >0、上界 ≤1（Wilson 对 p̂=1 的解析上界恰为 1）",
        hi1 <= 1.0 and lo1 > 0.0)
lo2, hi2 = EP.wilson_ci(3, 10)
h.check("3/10：0<下界≤0.3≤上界<1", 0.0 < lo2 <= 0.3 <= hi2 < 1.0)

print("\n[B] bootstrap 配对差：seed 钉死确定性（R5）")
diffs = [0.1, 0.35, 0.5, 0.62, 0.88, 0.22]
c1 = EP.bootstrap_ci(diffs)
c2 = EP.bootstrap_ci(diffs)
c3 = EP.bootstrap_ci(diffs, seed=987654321)
h.check("同 seed 两次调用完全一致", c1 == c2)
h.check("区间有序", c1[0] <= c1[1])
h.check("区间含样本均值邻域", c1[0] <= 0.445 <= c1[1] or abs(c1[0] - 0.445) < 0.15)
h.check("换 seed 结果不同（重采样真在动）", c1 != c3)

print("\n[C] R1 臂已退役：新执行明确报错；统计用历史夹具 3 task × R1 × k=2")
tmp_root = Path(tempfile.mkdtemp(prefix="paper-eval-test-"))
tasks_file = tmp_root / "tasks.json"
tasks_file.write_text(json.dumps({"tasks": TASKS}, ensure_ascii=False),
                      encoding="utf-8")
r1_file = tmp_root / "runs-r1.jsonl"
runs_file = tmp_root / "runs-stats-fixture.jsonl"
rows: list[dict] = []
try:
    try:
        EP.run_one(_spec(TASKS[0], "R1", 1))
        h.check("run_one(R1) 拒绝（legacy 引擎已删）", False)
    except RuntimeError as exc:
        h.check("run_one(R1) 明确退役报错",
                "R1" in str(exc) and "退役" in str(exc), str(exc))
    for k in (1, 2):
        for task in TASKS:
            rows.append(_fixture_row(task, "R1", k))
    for r in rows:
        EP._append_row(str(r1_file), r)
    # S0/C0 只作为 collect/report 的历史臂统计夹具，不再执行已退役经典管线。
    for r in rows:
        for arm in ("S0", "C0"):
            fixture = dict(r)
            fixture["arm"] = arm
            fixture["run_id"] = "fixture-" + r["run_id"] + "-" + arm
            EP._append_row(str(runs_file), fixture)
    h.check("历史 R1 夹具 6 行", len(rows) == 6)
    h.check("行含协议必填字段", all(all(k in r for k in REQUIRED_ROW_KEYS)
                                   for r in rows))
    h.check("历史 R1 夹具全部交付（phase=closed）",
            all(r["arm"] == "R1" and r["phase"] == "closed" for r in rows))
    h.check("first_pass 全真（无 topic.retried）",
            all(r["first_pass"] is True for r in rows))
    h.check("config_sha 是 64 位十六进制（R8.3 快照）",
            all(len(r["config_sha"]) == 64
                and all(ch in "0123456789abcdef" for ch in r["config_sha"])
                for r in rows))
    h.check("config_sha 前后一致（fake 不动供给表）",
            all(r["config_sha"] == r["config_sha_post"] for r in rows))
    h.check("计量列全正（夹具行形状与 harvest 契约一致）",
            all(r["in_tok"] > 0 and r["out_tok"] > 0 and r["cache_read"] > 0
                and r["calls"] > 0 for r in rows))
    h.check("censored 全 False（默认帽未触）",
            all(r["censored"] is False for r in rows))
    h.check("defects 是列表", all(isinstance(r["defects"], list) for r in rows))
    h.check("run_id 唯一", len({r["run_id"] for r in rows}) == 6)
    h.check("R1 runs.jsonl 只追加成行（6 行）",
            len(r1_file.read_text(encoding="utf-8").strip().splitlines()) == 6)
    h.check("历史臂统计夹具 12 行（不冒充经典执行）",
            len(runs_file.read_text(encoding="utf-8").strip().splitlines()) == 12)

    print("\n[D] collect 指标（纯函数，读 runs.jsonl）")
    back = [json.loads(ln) for ln in
            runs_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    s0 = [r for r in back if r["arm"] == "S0"]
    m = EP.arm_metrics(s0)
    h.check("S0：n=6、交付 6", m["n"] == 6 and m["delivered"] == 6)
    h.check("S0：first_pass=1.0 且区间与 wilson_ci(6,6) 一致",
            m["first_pass"] == 1.0
            and m["first_pass_ci"] == [round(x, 4)
                                       for x in EP.wilson_ci(6, 6)])
    h.check("S0：逃逸率 0.0", m["escaped_rate"] == 0.0)
    tok_sums = sorted(r["in_tok"] + r["out_tok"] for r in s0)
    h.check("S0：token 均值/中位与行内合计一致",
            abs(m["tok_all_mean"] - sum(tok_sums) / 6) < 0.5
            and m["tok_all_median"] == (tok_sums[2] + tok_sums[3]) / 2)
    h.check("cache_read 拆列合计>0", m["cache_read_total"] > 0)
    pk = EP.pass_k(back, 2)
    h.check("pass^2 = 1.0（6 组全过）", pk["pass_k"] == 1.0
            and len(pk["groups"]) == 6)
    pv = EP.pivot(back)
    h.check("pivot：3 题 × 2 臂，每格 n=2",
            len(pv) == 3 and all(set(cells) == {"S0", "C0"} for cells in
                                 pv.values())
            and all(c["n"] == 2 for cells in pv.values()
                    for c in cells.values()))
    pb = EP.paired_bootstrap(back, "first_pass", "C0")
    s0pb = next(d for d in pb if d["arm"] == "S0")
    h.check("配对差 S0−C0：3 题、均值 0（两臂全 1.0）",
            s0pb["n_tasks"] == 3 and s0pb["mean_diff"] == 0.0)
    h.check("R3 剔除候选为空", EP.exclude_candidates(back) == [])

    print("\n[E] collect CLI 子进程（stdout 表 + --json）")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "collect", "--runs", str(runs_file), "--json"],
        capture_output=True, text=True)
    h.check("--json rc=0", proc.returncode == 0, proc.stderr[-300:])
    try:
        doc = json.loads(proc.stdout)
        ok_json = set(doc["arms"]) == {"S0", "C0"} and doc["n"] == 12
    except Exception as exc:  # noqa: BLE001（解析失败要进断言细节，不静默）
        doc = {}
        ok_json = False
        print(f"      解析失败：{type(exc).__name__}: {exc}")
    h.check("--json 输出可解析且臂齐", ok_json)
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "collect", "--runs", str(runs_file)],
        capture_output=True, text=True)
    h.check("表格形态 rc=0 且含臂行", proc2.returncode == 0
            and "S0" in proc2.stdout and "C0" in proc2.stdout)

    print("\n[F] R6 预算帽账面：censored 入账不算交付；新执行仍退役拒绝")
    try:
        EP.run_one(_spec(TASKS[0], "R1", 1, budget_tokens=1))
        h.check("带预算帽 run_one(R1) 拒绝", False)
    except RuntimeError as exc:
        h.check("带预算帽也不假装触帽 run（退役报错）",
                "退役" in str(exc), str(exc))
    crow = _fixture_row(TASKS[0], "R1", 1, censored=True, phase="running",
                        budget_tokens=1)
    cm = EP.arm_metrics([crow])
    h.check("censored=True 入 collect 计数且未交付（不假装 closed）",
            cm["censored"] == 1 and cm["delivered"] == 0
            and crow["phase"] != "closed")
    h.check("触帽行带计量列", crow["in_tok"] + crow["out_tok"] > 0)
    EP._append_row(str(tmp_root / "runs-censored.jsonl"), crow)

    print("\n[G] R0 不可行路径（显式 NotImplementedError，待 B3）")
    try:
        EP.apply_arm_overlay({"unit": {}}, "R0", None)
        h.check("apply_arm_overlay(R0) 抛错", False)
    except NotImplementedError:
        h.check("apply_arm_overlay(R0) 抛 NotImplementedError", True)
    try:
        EP.run_one(_spec(TASKS[0], "R0", 1))
        h.check("run_one(R0) 抛错", False)
    except NotImplementedError:
        h.check("run_one(R0) 抛 NotImplementedError", True)
    proc3 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "run", "--task", str(tasks_file), "--arm", "R0",
         "--executor", "fake", "--k", "1", "--out",
         str(tmp_root / "runs-r0.jsonl")],
        capture_output=True, text=True)
    h.check("CLI run --arm R0 rc=2", proc3.returncode == 2)
    h.check("报错说明待 B3", "B3" in proc3.stderr and "R0" in proc3.stderr)

    print("\n[G2] S0/C0 经典臂退役：入口与 CLI 都必须 fail-fast")
    for arm in ("S0", "C0"):
        try:
            EP.apply_arm_overlay({"unit": {}}, arm, None)
            h.check(f"apply_arm_overlay({arm}) 拒绝", False)
        except ValueError as exc:
            h.check(f"apply_arm_overlay({arm}) 明确退役",
                    arm in str(exc) and "退役" in str(exc), str(exc))
        try:
            EP.run_one(_spec(TASKS[0], arm, 1))
            h.check(f"run_one({arm}) 拒绝", False)
        except ValueError as exc:
            h.check(f"run_one({arm}) 明确退役",
                    arm in str(exc) and "退役" in str(exc), str(exc))
    proc_retired = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "run", "--task", str(tasks_file), "--arm", "S0",
         "--executor", "fake", "--k", "1", "--out",
         str(tmp_root / "runs-retired.jsonl")],
        capture_output=True, text=True)
    h.check("CLI run --arm S0 rc=2", proc_retired.returncode == 2)
    h.check("报错说明经典臂已退役",
            "S0" in proc_retired.stderr and "退役" in proc_retired.stderr)

    print("\n[H] annotate：MAST 骨架生成 + --check 一致性")
    csv_path = tmp_root / "mast-skeleton.csv"
    proc4 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "annotate", "--runs", str(runs_file), "--out", str(csv_path)],
        capture_output=True, text=True)
    h.check("annotate rc=0", proc4.returncode == 0, proc4.stderr[-300:])
    lines = csv_path.read_text(encoding="utf-8").strip().splitlines()
    h.check("骨架行数 = 交付数 12 + 表头", len(lines) == 13)
    filled = tmp_root / "mast-filled.csv"
    out_lines = [lines[0]]
    for ln in lines[1:]:
        cells = ln.split(",")
        cells[4] = "C1"        # mast_category
        cells[5] = "1.1"       # mast_pattern（与 C1 配对合法）
        cells[6] = "major"
        cells[7] = "A"
        out_lines.append(",".join(cells))
    filled.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    proc5 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "annotate", "--check", str(filled)],
        capture_output=True, text=True)
    h.check("--check 合法 CSV rc=0", proc5.returncode == 0, proc5.stdout[-200:])
    bad = tmp_root / "mast-bad.csv"
    bad_lines = [lines[0]]
    for ln in lines[1:]:
        cells = ln.split(",")
        cells[4] = "C3"
        cells[5] = "2.1"       # 2.1 属 C2，与行内 C3 错配
        cells[7] = "A"
        bad_lines.append(",".join(cells))
    bad.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")
    proc6 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "annotate", "--check", str(bad)],
        capture_output=True, text=True)
    h.check("--check 类别错配 rc=1", proc6.returncode == 1)

    print("\n[I] run-matrix：断点续跑 + 失败隔离（one_fn 注入，进程内离线）")
    mfile = tmp_root / "runs-matrix.jsonl"
    seed_rows = [r for r in rows if r["arm"] == "R1" and r["task"] == "t1"]
    for r in seed_rows:        # 预置半份：t1/R1 的 k=1、k=2 两格视为已完成
        EP._append_row(str(mfile), r)
    m_tasks = [TASKS[0], TASKS[1]]
    def _fake_one(spec):
        return _fixture_row(spec["task"], spec["arm"], spec["k"])

    s1 = EP.run_matrix(m_tasks, ["R1"], 2, budget_tokens=None,
                       executor="fake", out=str(mfile), one_fn=_fake_one)
    h.check("预置 2 格 → 只补跑 2 格（ran=2 skipped=2 failed=0）",
            s1["ran"] == 2 and s1["skipped"] == 2 and s1["failed"] == 0)
    h.check("续跑后文件 4 行（预置 2 + 新跑 2，不重复）",
            len(mfile.read_text(encoding="utf-8").strip().splitlines()) == 4)
    s2 = EP.run_matrix(m_tasks, ["R1"], 2, budget_tokens=None,
                       executor="fake", out=str(mfile), one_fn=_fake_one)
    h.check("二次调用全跳过（ran=0 skipped=4 failed=0）",
            s2["ran"] == 0 and s2["skipped"] == 4 and s2["failed"] == 0)
    h.check("二次调用不再追加行",
            len(mfile.read_text(encoding="utf-8").strip().splitlines()) == 4)

    def _flaky(spec):
        if spec["task"]["id"] == "t2" and spec["k"] == 2:
            raise RuntimeError("注入的单格崩溃")
        return _fake_one(spec)

    mfile2 = tmp_root / "runs-matrix2.jsonl"
    s3 = EP.run_matrix(m_tasks, ["R1"], 2, budget_tokens=None,
                       executor="fake", out=str(mfile2), one_fn=_flaky)
    h.check("单格崩溃被隔离：failed=1、其余 3 格照跑",
            s3["failed"] == 1 and s3["ran"] == 3 and s3["skipped"] == 0)
    h.check("崩溃格不写行（文件 3 行）",
            len(mfile2.read_text(encoding="utf-8").strip().splitlines()) == 3)

    print("\n[I2] run-matrix CLI：R1 退役逐格记缺 + R0/未知臂 fail-fast")
    mfile3 = tmp_root / "runs-matrix3.jsonl"
    proc7 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "run-matrix", "--task", str(tasks_file), "--arms", "R1",
         "--k", "1", "--executor", "fake", "--out", str(mfile3)],
        capture_output=True, text=True)
    h.check("run-matrix CLI R1 退役 → rc=1（格失败记缺）",
            proc7.returncode == 1, proc7.stderr[-400:])
    h.check("退役格不写行（无 runs 或 0 行）",
            not mfile3.exists()
            or not mfile3.read_text(encoding="utf-8").strip())
    h.check("stderr 有逐格进度与汇总", "[1/3]" in proc7.stderr
            and "汇总" in proc7.stderr)
    proc8 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "run-matrix", "--task", str(tasks_file), "--arms", "R1,R0",
         "--k", "1", "--executor", "fake", "--out",
         str(tmp_root / "runs-r0m.jsonl")],
        capture_output=True, text=True)
    h.check("arms 含 R0 → rc=2（NotImplementedError 语义保持）",
            proc8.returncode == 2)
    h.check("报错说明待 B3", "B3" in proc8.stderr and "R0" in proc8.stderr)
    proc9 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "run-matrix", "--task", str(tasks_file), "--arms", "S0,XX",
         "--k", "1", "--executor", "fake", "--out",
         str(tmp_root / "runs-xm.jsonl")],
        capture_output=True, text=True)
    h.check("未知臂 rc=2", proc9.returncode == 2)
    proc_retired_matrix = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "run-matrix", "--task", str(tasks_file), "--arms", "S0,R1",
         "--k", "1", "--executor", "fake", "--out",
         str(tmp_root / "runs-retired-m.jsonl")],
        capture_output=True, text=True)
    h.check("run-matrix 含退役臂 → rc=2", proc_retired_matrix.returncode == 2)
    h.check("矩阵报错说明 S0 已退役",
            "S0" in proc_retired_matrix.stderr and "退役" in proc_retired_matrix.stderr)

    print("\n[J] report：booktabs 主表/消融表 + 3 张 stdlib SVG + summary.json")
    rdir = tmp_root / "report"
    proc10 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "report", "--runs", str(runs_file), "--outdir", str(rdir),
         "--base", "C0", "--k", "2"],
        capture_output=True, text=True)
    h.check("report CLI rc=0", proc10.returncode == 0, proc10.stderr[-400:])
    main_tex = (rdir / "main.tex").read_text(encoding="utf-8")
    h.check("main.tex：booktabs 三件套 + 基线臂 \\textbf 加粗",
            all(t in main_tex for t in ("\\toprule", "\\midrule",
                                        "\\bottomrule"))
            and "\\textbf{C0}" in main_tex)
    data_rows = [ln for ln in main_tex.splitlines()
                 if ln.startswith(("\\textbf{C0}", "S0"))]
    h.check("main.tex 数据行数 = 臂数 2", len(data_rows) == 2)
    abl_tex = (rdir / "ablation.tex").read_text(encoding="utf-8")
    h.check("ablation.tex：R0 缺席 → 注释行占位并注明待 B3",
            "% R0 (recursive, no contracts)" in abl_tex and "B3" in abl_tex)
    svg_names = ("fig-cost-accuracy.svg", "fig-ablation.svg",
                 "fig-capture-levels.svg")
    svgs = {n: (rdir / n).read_text(encoding="utf-8") for n in svg_names}
    h.check("三张 SVG 头部合法（<?xml + <svg xmlns= + </svg>）",
            all(s.startswith("<?xml")
                and '<svg xmlns="http://www.w3.org/2000/svg"' in s
                and s.rstrip().endswith("</svg>") for s in svgs.values()))
    h.check("pareto SVG：散点数 = 臂数 2",
            svgs["fig-cost-accuracy.svg"].count("<circle") == 2)
    h.check("capture SVG：三段标签齐（root/checking/merged_verify）",
            all(s in svgs["fig-capture-levels.svg"]
                for s in ("root", "checking", "merged_verify")))
    summ = json.loads((rdir / "summary.json").read_text(encoding="utf-8"))
    h.check("summary.json：n=12、双臂、统计键齐"
            "（permutation/cohen_d/pass_k_by_arm）",
            summ["n"] == 12 and set(summ["arms"]) == {"S0", "C0"}
            and isinstance(summ["permutation"], list)
            and isinstance(summ["cohen_d"], list)
            and isinstance(summ["pass_k_by_arm"], dict))
    pv0 = next(iter(summ["pivot"].values()))
    h.check("summary.json 透视带逃逸原始分子/分母",
            all("esc_num" in c and "esc_den" in c for c in pv0.values()))
    rdir2 = tmp_root / "report2"
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "report", "--runs", str(runs_file), "--outdir", str(rdir2),
         "--base", "C0", "--k", "2"], capture_output=True, text=True)
    same = all((rdir / n).read_bytes() == (rdir2 / n).read_bytes()
               for n in (*svg_names, "main.tex", "ablation.tex",
                         "summary.json"))
    h.check("report 全产物逐字节确定性（无随机/时间元素）", same)

    print("\n[J2] SVG 生成器纯函数：坐标/渲染分离、域合法、确定性")
    pts = EP.scatter_coords([{"arm": "A", "x": 100.0, "y": 0.5},
                             {"arm": "B", "x": 900.0, "y": 1.0}],
                            w=640, h=420, m=56)
    h.check("scatter_coords：像素落在绘图区内且两次调用相等",
            all(56 <= p["cx"] <= 584 and 56 <= p["cy"] <= 364 for p in pts)
            and pts == EP.scatter_coords(
                [{"arm": "A", "x": 100.0, "y": 0.5},
                 {"arm": "B", "x": 900.0, "y": 1.0}], w=640, h=420, m=56))
    h.check("y=1 → cy 顶到上边界（比例域 [0,1] 钉死）", pts[1]["cy"] == 56)
    s1svg = EP.render_scatter_svg(pts)
    h.check("render_scatter_svg 两次逐字节一致",
            s1svg == EP.render_scatter_svg(pts))
    bars = EP.bar_coords([{"arm": "A", "value": 0.25},
                          {"arm": "B", "value": 1.0}], w=640, h=420, m=56)
    bsvg = EP.render_bar_svg(bars)
    h.check("bar SVG：矩形数 = 背景1+条数2，且逐字节一致",
            bsvg.count("<rect") == 3 and bsvg == EP.render_bar_svg(bars))
    st = EP.stacked_coords(
        {"S0": {"root": 1, "checking": 2, "merged_verify": 3},
         "C0": {"root": 0, "checking": 1, "merged_verify": 1}})
    ssvg = EP.render_stacked_svg(st)
    h.check("stacked SVG：矩形数 = 背景1+段5+图例3，且逐字节一致",
            ssvg.count("<rect") == 9 and ssvg == EP.render_stacked_svg(st))
    h.check("stacked totals 透明（分母 = 引用总数）",
            st["totals"] == {"C0": 2, "S0": 6})

    print("\n[K] 配对置换检验：seed 钉死确定性 + p 值语义")
    perm_rows = []
    for i in range(8):
        perm_rows.append({"task": f"p{i}", "arm": "C0", "phase": "closed",
                          "first_pass": False, "defects": []})
        perm_rows.append({"task": f"p{i}", "arm": "R1", "phase": "closed",
                          "first_pass": True,
                          "defects": [{"source": "final_review"}]})
    pr1 = EP.paired_permutation(perm_rows, "escaped", "C0")
    pr2 = EP.paired_permutation(perm_rows, "escaped", "C0")
    r1d = next(d for d in pr1 if d["arm"] == "R1")
    h.check("同 seed 两次完全一致（确定性）且 mean_diff=+1.0",
            pr1 == pr2 and r1d["mean_diff"] == 1.0)
    h.check("8 题全正向差 → p<0.01（方向性显著）",
            r1d["p_value"] is not None and 0.0 < r1d["p_value"] < 0.01)
    pr3 = EP.paired_permutation(perm_rows, "escaped", "R1")
    c0d = next(d for d in pr3 if d["arm"] == "C0")
    h.check("基准反转 → mean_diff 反号（−1.0）", c0d["mean_diff"] == -1.0)
    same_rows = []
    for i in range(3):
        for arm in ("C0", "R1"):
            same_rows.append({"task": f"s{i}", "arm": arm,
                              "phase": "closed", "first_pass": True,
                              "defects": []})
    pr4 = EP.paired_permutation(same_rows, "escaped", "C0")
    h.check("恒等对（差全 0）→ p=1.0",
            next(d for d in pr4 if d["arm"] == "R1")["p_value"] == 1.0)
    pr5 = EP.paired_permutation(perm_rows, "escaped", "C0", n_perm=199)
    h.check("小置换预算仍确定且 p∈(0,1]",
            pr5 == EP.paired_permutation(perm_rows, "escaped", "C0",
                                         n_perm=199)
            and 0.0 < pr5[0]["p_value"] <= 1.0)

    print("\n[L] Cohen's d（配对）")
    diffs_b = [0.1, 0.35, 0.5, 0.62, 0.88, 0.22]
    d = EP.cohen_d_paired(diffs_b)
    h.check("d = 均差/差值标准差（n−1，4 位舍入，与 statistics.stdev 一致）",
            d is not None
            and d == round(statistics.fmean(diffs_b)
                           / statistics.stdev(diffs_b), 4))
    h.check("常数差（sd=0）/空/单点 → None（不冒充 0 效应）",
            EP.cohen_d_paired([1.0, 1.0, 1.0]) is None
            and EP.cohen_d_paired([]) is None
            and EP.cohen_d_paired([0.5]) is None)
    h.check("负效应 → d 为负", EP.cohen_d_paired([-0.3, -0.5, -0.4]) < 0)

    print("\n[M] 功效分析：两比例样本量近似（教科书例对照，R5 口径钉死）")
    h.check("required_n(0.6→0.3) == 42/臂（经典教科书例）",
            EP.required_n_two_proportions(0.6, 0.3) == 42)
    h.check("required_n(0.8→0.4) == 23/臂",
            EP.required_n_two_proportions(0.8, 0.4) == 23)
    h.check("微小效应（0.6→0.59）→ n>5000（爆炸方向正确）",
            EP.required_n_two_proportions(0.6, 0.59) > 5000)
    h.check("n=42 → 达成功效 ≈0.80（±0.02）",
            abs(EP.achieved_power_two_proportions(0.6, 0.3, 42) - 0.80)
            <= 0.02)
    h.check("功效随 n 单调增且 n=10 明显不足",
            EP.achieved_power_two_proportions(0.6, 0.3, 10)
            < EP.achieved_power_two_proportions(0.6, 0.3, 42) <= 1.0
            and EP.achieved_power_two_proportions(0.6, 0.3, 10) < 0.5)
    proc12 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "power", "--p0", "0.6", "--p1", "0.3", "--k", "50"],
        capture_output=True, text=True)
    h.check("power CLI rc=0 且含所需 42 与现有 50 的达标判定",
            proc12.returncode == 0 and "42" in proc12.stdout
            and "50" in proc12.stdout and "达标" in proc12.stdout,
            proc12.stderr[-200:])

    print("\n[N] collect 扩展：permutation/cohen_d/透视透明化")
    proc13 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "collect", "--runs", str(runs_file), "--json"],
        capture_output=True, text=True)
    doc2 = json.loads(proc13.stdout)
    h.check("collect --json 含 permutation/cohen_d/pass_k_by_arm 且 p∈[0,1]",
            isinstance(doc2.get("permutation"), list)
            and isinstance(doc2.get("cohen_d"), list)
            and isinstance(doc2.get("pass_k_by_arm"), dict)
            and all(0.0 <= d["p_value"] <= 1.0
                    for d in doc2["permutation"]
                    if d["p_value"] is not None))
    h.check("collect --json 透视单元格带 esc_num/esc_den",
            all("esc_num" in c and "esc_den" in c
                for cells in doc2["pivot"].values()
                for c in cells.values()))
    proc14 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "collect", "--runs", str(runs_file)],
        capture_output=True, text=True)
    h.check("collect 表格含置换检验/Cohen/透视节",
            proc14.returncode == 0 and "置换" in proc14.stdout
            and "Cohen" in proc14.stdout and "透视" in proc14.stdout)

    print("\n[O] Q1 现役 Quad 臂 fake 全链 + 隐藏验收 + 同预算账本")
    q1_task = {"id": "q1t", "goal": "完成交付任务",
               "acceptance": {"verify_commands": [_py_file("report.md")]},
               "artifacts": [{"path": "report.md",
                              "content": "# 报告\n\n正文 done。\n"}],
               "hidden_acceptance": _py_file("report.md", contains=("done",)),
               "budget_wall_s": 600, "budget_tool_calls": 100}
    q1 = EP.run_one(_spec(q1_task, "Q1", 1, budget_tokens=1000000))
    h.check("Q1 fake 全链 closed/COMPLETED",
            q1["phase"] == "closed" and q1["root_phase"] == "COMPLETED",
            str({k: q1.get(k) for k in ("phase", "root_phase",
                                        "failure_reason")}))
    h.check("Q1 隐藏验收后置真跑通过",
            q1["hidden_acceptance_passed"] is True and q1["passed"] is True)
    h.check("Q1 账本行含 tokens/wall/tool_calls 同预算字段",
            q1["tokens"] == q1["in_tok"] + q1["out_tok"] > 0
            and q1["wall_s"] > 0 and q1["tool_calls"] > 0
            and q1["budget"] == {"tokens": 1000000, "wall_s": 600.0,
                                 "tool_calls": 100}, str(q1.get("budget")))
    h.check("Q1 fake 标注明确（非能力分数）",
            q1["mode"] == "fake" and q1["fake"] is True
            and q1["capability_claim"] is False
            and q1["model"] == "fake-quad")
    h.check("Q1 行含协议必填字段",
            all(k in q1 for k in REQUIRED_ROW_KEYS))
    q1_bad = EP.run_one(_spec(
        {**q1_task, "id": "q1bad",
         # 原 `grep -q NOT-PRESENT report.md`：bad 报告里没有该标记，
         # grep 非零 → 隐藏验收失败。等价为“必须包含 NOT-PRESENT”。
         "hidden_acceptance": _py_file(
             "report.md", contains=("NOT-PRESENT",))},
        "Q1", 1, budget_tokens=1000000))
    h.check("Q1 隐藏验收失败如实入账（不冒充通过）",
            q1_bad["hidden_acceptance_passed"] is False
            and q1_bad["passed"] is False and q1_bad["score"] == 0.0)
    q1_file = tmp_root / "tasks-q1.json"
    q1_file.write_text(json.dumps({"tasks": [q1_task]}, ensure_ascii=False),
                       encoding="utf-8")
    q1_out = tmp_root / "runs-q1.jsonl"
    proc15 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "run-matrix", "--task", str(q1_file), "--arms", "Q1",
         "--k", "1", "--executor", "fake", "--budget-tokens", "1000000",
         "--out", str(q1_out)], capture_output=True, text=True)
    q1_rows = [json.loads(ln) for ln in
               q1_out.read_text(encoding="utf-8").splitlines() if ln.strip()] \
        if q1_out.exists() else []
    h.check("run-matrix --arms Q1 CLI 可跑并落账一行",
            proc15.returncode == 0 and len(q1_rows) == 1
            and q1_rows[0]["arm"] == "Q1"
            and q1_rows[0]["phase"] == "closed",
            proc15.stderr[-300:])
    print("\n[O2] Q1 fake 抗宿主压力 + minimal 题 + 停滞原因入账（INIT 回归）")
    from agent_stack.runtime import capacity as _CAP
    from agent_stack.runtime import platform_resources as _PR
    _saved_psi = _PR.psi_pressure
    try:
        # 宿主高压：PSI 高压（patch 平台层模拟宿主读数）+ 真实供给
        # 饱和（经 reader 注入，与生产同路径）。fake 是确定性
        # harness，TEST 准入夹具 + fake 期 api_pressure_fixture 必须
        # 把它们挡在判定外，否则根 Unit 停 INIT 烧满 80 步（并行
        # 批次打满宿主时实测，PSI cpu some=77）。
        _PR.psi_pressure = lambda *a, **kw: _PR.PsiReading(
            cpu_some=85.0, memory_some=0.0, memory_full=0.0,
            source="injected")
        import agent_stack.gateways.model  # noqa: F401（先装真实 reader）
        _CAP.set_api_pressure_reader(
            lambda: ("saturated", 1.0, "injected"))
        q1_pressured = EP.run_one(_spec(q1_task, "Q1", 1,
                                        budget_tokens=1000000))
        _reader_restored = _CAP.api_pressure()[0] == "saturated"
    finally:
        _PR.psi_pressure = _saved_psi
        _CAP.set_api_pressure_reader(None)
    h.check("fake 退出后 API 压力 reader 还原（不给宿主留状态）",
            _reader_restored)
    h.check("宿主高压注入下 Q1 fake 仍 closed（不被资源闸停 INIT）",
            q1_pressured["phase"] == "closed"
            and q1_pressured["root_phase"] == "COMPLETED",
            str({k: q1_pressured.get(k) for k in
                 ("phase", "root_phase", "steps", "failure_reason")}))
    q1_minimal = EP.run_one(_spec(
        {"id": "q1min", "goal": "完成交付任务"}, "Q1", 1,
        budget_tokens=1000000))
    h.check("minimal 题（无 acceptance/artifacts/隐藏验收）fake closed",
            q1_minimal["phase"] == "closed"
            and q1_minimal["hidden_acceptance_passed"] is None,
            str({k: q1_minimal.get(k) for k in
                 ("phase", "root_phase", "failure_reason")}))
    from agent_stack.flow import quad_runner as _QR
    _saved_step = _QR.step
    try:
        _QR.step = lambda *a, **kw: (
            "stay", "资源闸门暂缓启动 Unit：注入停滞")
        q1_stalled = EP.run_one(_spec(q1_task, "Q1", 1,
                                      budget_tokens=1000000))
    finally:
        _QR.step = _saved_step
    h.check("fake 停滞早停（3 步）且原因入账，不静默烧满 80 步",
            q1_stalled["root_phase"] == "INIT"
            and q1_stalled["steps"] == 3
            and "停滞" in q1_stalled["failure_reason"]
            and "注入停滞" in q1_stalled["failure_reason"]
            and "注入停滞" in q1_stalled["last_step_why"],
            str({k: q1_stalled.get(k) for k in
                 ("phase", "root_phase", "steps", "failure_reason")}))
    print("\n[P] Q1 live preflight：注入探针全齐就绪，缺项逐条点名")
    ok_probes = {
        "backend_status": lambda role: {"ok": True, "backend": "cli",
                                        "why": "可执行", "hint": ""},
        "pick_model": lambda kind: f"model-{kind}",
        "probe_model": lambda model: True,
        "token_usage_seam": lambda: {"ok": True, "missing": []},
    }
    pf = EP.live_preflight([q1_task], budget_tokens=1000000,
                           probes=ok_probes)
    h.check("全齐 → live_ready 且 capability_claim 仍 false（未跑不宣称）",
            pf["ok"] is True and pf["live_ready"] is True
            and pf["capability_claim"] is False and pf["problems"] == [])
    h.check("preflight 记录后端/模型/逐题预算/供给快照",
            pf["models"] == {"plan": "model-plan", "review": "model-review"}
            and pf["budgets"]["q1t"] == {"tokens": 1000000, "wall_s": 600.0,
                                         "tool_calls": 100}
            and len(pf["supply_snapshot"]) == 64
            and set(pf["backend"]) == {"explorer", "planner",
                                       "executor", "assembler"})

    def _pf_problems(task=None, probes=None, **kw):
        kw.setdefault("budget_tokens", 1000000)
        result = EP.live_preflight(
            [task if task is not None else q1_task],
            probes=probes if probes is not None else ok_probes, **kw)
        return result, "\n".join(result["problems"])

    bad_backend = dict(ok_probes, backend_status=lambda role: {
        "ok": role != "executor", "backend": "cli",
        "why": "CLI 不存在" if role == "executor" else "可执行",
        "hint": "装 Hermes"})
    r, probs = _pf_problems(probes=bad_backend)
    h.check("后端不可用 → 点名 agent_backend:executor 且不就绪",
            r["ok"] is False and "agent_backend:executor" in probs
            and "装 Hermes" in probs)
    r, probs = _pf_problems(probes=dict(ok_probes,
                                        pick_model=lambda kind: ""))
    h.check("供应池无模型 → 点名 model_supply:plan/review",
            r["ok"] is False and "model_supply:plan" in probs
            and "model_supply:review" in probs)
    r, probs = _pf_problems(probes=dict(ok_probes,
                                        probe_model=lambda model: False))
    h.check("探活失败 → 点名 model_supply 且注明 health=false",
            r["ok"] is False and "探活失败" in probs)
    r, probs = _pf_problems(budget_tokens=None)
    h.check("缺 budget_tokens → 点名且不探活（确定性检查先判死）",
            r["ok"] is False and "budget:q1t:tokens" in probs
            and "未执行" in probs)
    no_wall = {k2: v for k2, v in q1_task.items() if k2 != "budget_wall_s"}
    r, probs = _pf_problems(task=no_wall)
    h.check("缺 budget_wall_s → 逐题点名", "budget:q1t:wall_s" in probs)
    no_hidden = {k2: v for k2, v in q1_task.items()
                 if k2 != "hidden_acceptance"}
    r, probs = _pf_problems(task=no_hidden)
    h.check("缺隐藏验收 → 点名 hidden_acceptance:q1t",
            r["ok"] is False and "hidden_acceptance:q1t" in probs)
    leaked = {**q1_task, "goal": q1_task["goal"]
              + " " + q1_task["hidden_acceptance"]}
    r, probs = _pf_problems(task=leaked)
    h.check("隐藏验收泄漏进 goal → 拒绝", "泄漏" in probs)
    r, probs = _pf_problems(budget_wall_s=999)
    h.check("CLI 与 task 预算冲突 → 点名拒绝静默覆盖",
            "budget_conflict:q1t:wall_s" in probs)
    r, probs = _pf_problems(probes=dict(
        ok_probes,
        token_usage_seam=lambda: {"ok": False,
                                  "missing": ["usage.tokens_known"]}))
    h.check("token usage 接缝缺失 → 点名",
            "token_usage_seam" in probs and "usage.tokens_known" in probs)
    r, probs = _pf_problems(arm="R1")
    h.check("非 Q1 臂 live preflight → 拒绝", "arm" in probs)
    r = EP.live_preflight([q1_task], executor="fake",
                          budget_tokens=1000000, probes=ok_probes)
    h.check("fake preflight 明确标注非 live 就绪",
            r["ok"] is False and r["mode"] == "fake" and r["fake"] is True
            and r["live_ready"] is False
            and r["capability_claim"] is False
            and any("fake" in p for p in r["problems"]))
    try:
        EP.require_live_preflight([no_hidden], budget_tokens=None,
                                  probes=ok_probes)
        h.check("require_live_preflight 缺项抛错", False)
    except EP.LivePreflightError as exc:
        h.check("require_live_preflight 一次点名多项缺失",
                "hidden_acceptance:q1t" in str(exc)
                and "budget:q1t:tokens" in str(exc))
    try:
        EP.run_one(_spec(no_hidden, "Q1", 1, executor="live",
                         budget_tokens=None,
                         _preflight_probes=ok_probes))
        h.check("run_one live 不过 preflight 不启动", False)
    except EP.LivePreflightError as exc:
        h.check("run_one live 不过 preflight 不启动（不烧额度）",
                "hidden_acceptance" in str(exc))
    try:
        EP.run_one(_spec(q1_task, "Q1", 1, executor="live",
                         budget_tokens=500, preflight=pf))
        h.check("嵌套 preflight 与本格预算串格拒绝", False)
    except EP.LivePreflightError as exc:
        h.check("嵌套 preflight 与本格预算串格拒绝", "不匹配" in str(exc))
    proc_pf = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "preflight", "--task", str(q1_file), "--executor", "fake",
         "--budget-tokens", "1000000"],
        capture_output=True, text=True)
    h.check("preflight CLI fake rc=2 且明确标注",
            proc_pf.returncode == 2 and "mode=fake" in proc_pf.stdout
            and "live_ready=False" in proc_pf.stdout)
    proc_pf2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "preflight", "--task", str(tasks_file), "--executor", "live",
         "--json"], capture_output=True, text=True)
    pf_doc = json.loads(proc_pf2.stdout)
    h.check("preflight CLI live 缺预算/隐藏验收 rc=2 逐条点名（不探活）",
            proc_pf2.returncode == 2 and pf_doc["ok"] is False
            and any("hidden_acceptance:t1" in p for p in pf_doc["problems"])
            and any("budget:t1:tokens" in p for p in pf_doc["problems"]))

    print("\n[Q] equal-budget 报告口径：capability_claim 三条件缺一不可")

    def _live_row(task, arm, budget, **kw):
        row = {"run_id": f"{task}-{arm}", "task": task, "arm": arm, "k": 1,
               "run_ts": "2026-12-22 00:00:00", "phase": "closed",
               "first_pass": True, "in_tok": 100, "out_tok": 50,
               "cache_read": 0, "calls": 3, "defects": [],
               "mode": "live", "executor": "live", "fake": False,
               "capability_claim": False, "budget_tokens": budget,
               "hidden_acceptance_passed": True, "model": "m1",
               "token_usage_known": True}
        row.update(kw)
        return row

    live_rows = [_live_row(f"t{i}", arm, 1000 + i)
                 for i in range(10) for arm in ("Q1", "C0")]
    rep_live = EP.build_report(live_rows, "C0", 1)
    h.check("live+同预算+隐藏齐全+模型一致+题数达门槛 → claim=true",
            rep_live["capability_claim"] is True
            and rep_live["conclusion_allowed"] is True
            and rep_live["mode"] == "live"
            and rep_live["equal_budget"]["equal_budget"] is True)
    h.check("live 主表 caption 才配 Equal-budget",
            "Equal-budget comparison" in EP.main_table_tex(rep_live))
    rep_no_hidden = EP.build_report(
        [_live_row("t1", "Q1", 1000, hidden_acceptance_passed=None),
         _live_row("t1", "C0", 1000)], "C0", 1)
    h.check("隐藏验收缺失 → 描述性汇总、结论 withheld 点名",
            rep_no_hidden["capability_claim"] is False
            and any("hidden_acceptance_missing" in x
                    for x in rep_no_hidden["equal_budget"]
                    ["withheld_reasons"]))
    rep_no_budget = EP.build_report(
        [_live_row("t1", "Q1", None), _live_row("t1", "C0", None)],
        "C0", 1)
    h.check("预算未知 → 不冒充同预算，withheld 点名",
            rep_no_budget["capability_claim"] is False
            and rep_no_budget["equal_budget"]["equal_budget"] is False
            and any("budget_tokens_unknown" in x
                    for x in rep_no_budget["equal_budget"]
                    ["withheld_reasons"]))
    try:
        EP.build_report([_live_row("t1", "Q1", 1000),
                         _live_row("t1", "C0", 2000)], "C0", 1)
        h.check("各臂 budget_tokens 不一致拒绝出结论", False)
    except EP.ReportRefusedError as exc:
        h.check("各臂 budget_tokens 不一致拒绝出结论并点名数值",
                "budget_mismatch" in str(exc) and "1000" in str(exc)
                and "2000" in str(exc))
    try:
        EP.build_report([_live_row("t1", "Q1", 1000),
                         _live_row("t1", "C0", 1000, mode="fake",
                                   executor="fake", fake=True)], "C0", 1)
        h.check("fake 混入 live 报告拒绝", False)
    except EP.ReportRefusedError as exc:
        h.check("fake 混入 live 报告拒绝并点名行",
                "fake_or_unknown_mixed_into_live" in str(exc))
    try:
        EP.build_report([_live_row("t1", "Q1", 1000),
                         _live_row("t1", "C0", 1000, fake=True)], "C0", 1)
        h.check("标 live 却带 fake 标记的行按 fake 拒绝混入", False)
    except EP.ReportRefusedError:
        h.check("标 live 却带 fake 标记的行按 fake 拒绝混入", True)
    fake_rows = [_live_row("t1", "Q1", 1000, mode="fake",
                           executor="fake", fake=True),
                 _live_row("t1", "C0", 1000, mode="fake",
                           executor="fake", fake=True)]
    rep_fake = EP.build_report(fake_rows, "C0", 1)
    h.check("纯 fake 同预算也只描述性汇总（mode=fake 标注）",
            rep_fake["mode"] == "fake" and rep_fake["fake"] is True
            and rep_fake["capability_claim"] is False
            and any("mode=fake" in x for x in
                    rep_fake["equal_budget"]["withheld_reasons"])
            and "Descriptive comparison" in EP.main_table_tex(rep_fake))
    mixed_file = tmp_root / "runs-mixed.jsonl"
    for r in [_live_row("t1", "Q1", 1000),
              _live_row("t1", "C0", 1000, mode="fake", executor="fake",
                        fake=True)]:
        EP._append_row(str(mixed_file), r)
    mixed_dir = tmp_root / "report-mixed"
    proc_mix = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "report", "--runs", str(mixed_file), "--outdir", str(mixed_dir),
         "--base", "C0", "--k", "1"], capture_output=True, text=True)
    h.check("report CLI 混入 fake rc=2 且不写产物",
            proc_mix.returncode == 2
            and not (mixed_dir / "summary.json").exists()
            and "拒绝出结论" in proc_mix.stderr)
    unequal_file = tmp_root / "runs-unequal.jsonl"
    for r in [_live_row("t1", "Q1", 1000), _live_row("t1", "C0", 999)]:
        EP._append_row(str(unequal_file), r)
    proc_uneq = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_paper.py"),
         "collect", "--runs", str(unequal_file), "--json"],
        capture_output=True, text=True)
    h.check("collect CLI 预算不一致 rc=2 拒绝出结论",
            proc_uneq.returncode == 2
            and "budget_mismatch" in proc_uneq.stderr)

    print("\n[R] quad_bench 同口径：fake 标注 / command 行 / 汇总拒绝")
    from agent_stack.flow import quad_bench as QB
    manifest = {"budget": {"tokens": 100000, "wall_s": 600,
                           "tool_calls": 100},
                "tasks": [{"id": "b1", "family": "parallel_breadth",
                           "prompt": "做事",
                           "hidden_acceptance": _py_file(
                               "out.txt", nonempty=False)}]}
    fake_bench = QB.fake_run(manifest, ["single_lead", "Q1"])
    bench_rep = QB.bench_report(fake_bench)
    h.check("quad_bench fake 行/报告 capability_claim=false 明确标注",
            all(r["capability_claim"] is False and r["fake"] is True
                for r in fake_bench)
            and bench_rep["mode"] == "fake"
            and bench_rep["capability_claim"] is False
            and bench_rep["equal_budget"]["withheld_reasons"])
    cmd_rows = QB.command_run(
        manifest, ["Q1"],
        _py_cmd(
            "import json; from pathlib import Path; "
            "Path('out.txt').write_text('x'); "
            "Path('bench_usage.json').write_text("
            "json.dumps({'tokens': 10, 'tool_calls': 1, 'model': 'm1'}), "
            "encoding='utf-8')"))
    h.check("command adapter 行：隐藏验收/usage 入账、单行不自称能力",
            cmd_rows[0]["hidden_acceptance_passed"] is True
            and cmd_rows[0]["token_usage_known"] is True
            and cmd_rows[0]["capability_claim"] is False
            and QB.bench_report(cmd_rows)["capability_claim"] is False
            and any("too_few_tasks" in x for x in
                    QB.bench_report(cmd_rows)["equal_budget"]
                    ["withheld_reasons"]))
    fail_rows = QB.command_run(
        manifest, ["Q1"], _py_cmd("import sys; sys.exit(1)"))
    h.check("adapter 先崩 → 隐藏验收 None、报告 withheld",
            fail_rows[0]["hidden_acceptance_passed"] is None
            and QB.bench_report(fail_rows)["capability_claim"] is False)
    try:
        QB.paired_summary(fake_bench + cmd_rows)
        h.check("quad_bench fake+live 混汇总拒绝", False)
    except QB.ReportRefusedError:
        h.check("quad_bench fake+live 混汇总拒绝", True)
    unequal_bench = [dict(cmd_rows[0]),
                     dict(cmd_rows[0], arm="single_lead",
                          budget_tokens=999,
                          budget={"tokens": 999, "wall_s": 600,
                                  "tool_calls": 100})]
    try:
        QB.bench_report(unequal_bench)
        h.check("quad_bench 预算不一致报告拒绝", False)
    except QB.ReportRefusedError as exc:
        h.check("quad_bench 预算不一致报告拒绝",
                "budget_mismatch" in str(exc))

    # [S] 默认输出路径调用时求值：认 AGENT_STACK_HOME / AGENT_STACK_LIFE_DIR，
    # 不在 import 时冻结真家目录（隔离运行不写真实 ~/life）。
    from agent_stack.flow import eval_paper_metrics as EPM
    saved_home = os.environ.get("AGENT_STACK_HOME")
    saved_life = os.environ.get("AGENT_STACK_LIFE_DIR")
    try:
        iso = tmp_root / "iso-default-out"
        os.environ["AGENT_STACK_HOME"] = str(iso)
        os.environ.pop("AGENT_STACK_LIFE_DIR", None)
        expect = str(iso / "life" / "eval" / "paper" / "runs.jsonl")
        h.check("default_out 认 AGENT_STACK_HOME（不冻结真家目录）",
                EPM.default_out() == expect and EP.default_out() == expect)
        os.environ["AGENT_STACK_LIFE_DIR"] = str(iso / "custom-life")
        h.check("default_out 认 AGENT_STACK_LIFE_DIR",
                EPM.default_out() == str(iso / "custom-life" / "eval"
                                         / "paper" / "runs.jsonl"))
        h.check("pilot 默认输出同口径认 life_dir",
                str(EP._life_dir() / "eval" / "pilot.jsonl").startswith(
                    str(iso / "custom-life")))
    finally:
        if saved_home is None:
            os.environ.pop("AGENT_STACK_HOME", None)
        else:
            os.environ["AGENT_STACK_HOME"] = saved_home
        if saved_life is None:
            os.environ.pop("AGENT_STACK_LIFE_DIR", None)
        else:
            os.environ["AGENT_STACK_LIFE_DIR"] = saved_life
finally:
    shutil.rmtree(tmp_root, ignore_errors=True)

sys.exit(h.summary())
