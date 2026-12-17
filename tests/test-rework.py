#!/usr/bin/env python3
"""返工闭环（U9）：取消墙钟超时 / attempts 记账 / 无进展判据 / 缺陷回传。

系统测试（selfcheck topic）暴露的三个缺陷，这里逐个钉死：

1. **300 秒硬超时**：调查类任务没有可预估时长，实测同一目标 6 轮全超时、
   零产物。判据应该对准「有没有进展」，不是时长。
2. **attempts 恒 0**：跑了 6 轮账本说没试过。看账的人分不清"从没试过"
   和"试了六次都失败"，这两种情况处置完全相反。
3. **活锁**：3 轮失败 → 重规划 → 同一个任务 → 再 3 轮。缺"连续零产出"判据。

外加一条用户要求：**检查者要指出问题在哪，让执行者按单子改**，
而不是只说"驳回"。
"""
from __future__ import annotations

import ast
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


import pipeline as PL  # noqa: E402
import scheduler as S  # noqa: E402
import topic as TP  # noqa: E402

print("\n[A] 墙钟超时已取消")
secs, toks = S.task_budget()
check("配置里 max_seconds=0（不设墙钟上限）", secs == 0, str(secs))
check("token 预算仍然保留（只记录不杀）", toks > 0, str(toks))
src_pl = (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8")
# 断言"执行走 supervise"，不断言调用点的字面形状。
# 2026-11-01 D 模块把命令交给 `_build()` 组装（为了会话续跑），
# 字面从 `supervise(cmd, cwd, env` 变成 `supervise(_build(...)`——
# 接线没坏，但字符串断言红了。用 AST 找 run_role 里的 Call(supervise)。
_tree_a = ast.parse(src_pl)
_rr_a = next((n for n in _tree_a.body
              if isinstance(n, ast.FunctionDef) and n.name == "run_role"), None)
_names_a = {getattr(c.func, "id", None) or getattr(c.func, "attr", None)
            for c in ast.walk(_rr_a) if isinstance(c, ast.Call)} if _rr_a else set()
check("执行走 supervise（盯进展，不设墙钟）",
      "supervise" in _names_a,
      "run_role 里的调用：" + ", ".join(sorted(x for x in _names_a if x))[:80])

print("\n[A2] 裁决词汇归一：两套词都要认")
# 系统里同时存在盲审 pass/reject 与闸门 accept/revise/abandon。
# pipeline 原来自己写了一份三分法，只认 pass —— 闸门返回 accept 时
# 会被判成 reject（"通过"变成"不合格"），而且没有任何测试会红。
for _v, _want in (("pass", "pass"), ("accept", "pass"),
                  ("reject", "reject"), ("revise", "reject"),
                  ("abandon", "reject"), ("", "infra"), ("error", "infra")):
    check(f"classify_audit({_v or '空'}) → {_want}",
          PL.classify_audit({"verdict": _v}) == _want,
          PL.classify_audit({"verdict": _v}))
check("classify_audit 认 infra 标记",
      PL.classify_audit({"verdict": "pass", "infra": True}) == "infra")

print("\n[B] 返工意见真的传下去了")
TASK = {"goal": "写一份分析", "write_set": ["docs/A.md"],
        "verify_commands": ["test -s docs/A.md"]}
p0 = PL.exec_prompt(TASK, Path("/tmp/wd"))
check("第一轮没有返工段落", "上一轮没通过" not in p0, p0[:80])
check("第一轮列出了允许修改的文件", "docs/A.md" in p0)
check("第一轮列出了验证命令", "test -s docs/A.md" in p0)

fb = ["第 3 节的命令 `foo --bar` 不存在", "缺少对超时路径的说明"]
p1 = PL.exec_prompt(TASK, Path("/tmp/wd"), fb)
check("有返工段落", "上一轮没通过" in p1)
check("缺陷逐条编号", "1. 第 3 节的命令" in p1 and "2. 缺少对超时" in p1, p1[-200:])
check("要求逐条说明改了什么", "列出你为每一条做了什么" in p1)

print("\n[B2] 读与改必须分开（否则分析型任务会被冻结区误杀）")
check("规划 schema 里有 read_set", "read_set" in PL.PLAN_SCHEMA)
T2 = {"goal": "分析一下", "write_set": ["docs/R.md"],
      "read_set": ["scripts/conductor.py", "scripts/idle.py"],
      "verify_commands": ["test -s docs/R.md"]}
p2 = PL.exec_prompt(T2, Path("/tmp/wd"))
check("执行者知道哪些是只读", "需要先读的文件" in p2, p2[:200])
check("只读文件列出来了", "scripts/idle.py" in p2)
check("只读清单不混进可改清单",
      p2.index("scripts/idle.py") > p2.index("需要先读的文件"),
      "顺序不对，可能被当成可改文件")
T3 = {"goal": "写个文件", "write_set": ["docs/R.md"],
      "verify_commands": ["test -s docs/R.md"]}
check("没有 read_set 时不硬塞段落",
      "需要先读的文件" not in PL.exec_prompt(T3, Path("/tmp/wd")))
check("冻结区只判 write_set（读冻结文件是允许的）",
      PL.frozen_hit(T2["write_set"]) == [],
      str(PL.frozen_hit(T2["write_set"])))

print("\n[B3] 执行者要拿到工作区清单与读文件预算")
# 2026-10-31 实测：不注入清单时执行者花 8 分钟、36 次工具调用、456k token
# 在读文件，产物一个字都没写，verify 直接 rc=1。
_tmpwd = Path(tempfile.mkdtemp())
(_tmpwd / "docs").mkdir()
(_tmpwd / "docs" / "BRIEF.md").write_text("x", encoding="utf-8")
(_tmpwd / "scripts").mkdir()
(_tmpwd / "scripts" / "demo.py").write_text("x", encoding="utf-8")
_p3 = PL.exec_prompt(T3, _tmpwd)
check("列出工作区文件（相对路径）",
      "docs/BRIEF.md" in _p3 and "scripts/demo.py" in _p3, _p3[-300:])
check("给出读文件纪律（不要通读整个仓库）",
      "不要通读整个仓库" in _p3,
      "执行者没有「别乱翻」的约束，会退化成 36 次工具调用零产物")
check("新建文件不要去找它", "不要去找它" in _p3)
import shutil as _sh
_sh.rmtree(_tmpwd, ignore_errors=True)

print("\n[B4] 交给检查者的产物不能悄悄截断")
# 2026-10-31 实测：86 行的架构文档被切成前 4000 字，检查者据此驳回
# "只有三个 ## 标题，缺第四第五节"——假驳回，执行者会去修一个不存在的问题。
_d = Path(tempfile.mkdtemp())
(_d / "small.md").write_text("# 一\n# 二\n", encoding="utf-8")
(_d / "big.md").write_text("x" * 15000, encoding="utf-8")
_small = PL.collect_changes(_d, ["small.md"])
_big = PL.collect_changes(_d, ["big.md"])
check("小文件完整给出，不提截断", "# 二" in _small and "只给了前" not in _small)
check("大文件说明被截断", "只给了前 12000 字" in _big)
check("明确告诉检查者别据此判缺失", "不要因为看不到某一节" in _big)
import shutil as _sh
_sh.rmtree(_d, ignore_errors=True)

print("\n[C] 无进展判据")
check("有 STALL_ROUNDS 常量", isinstance(getattr(PL, "STALL_ROUNDS", None), int),
      str(getattr(PL, "STALL_ROUNDS", None)))
check("阈值是 3（与返工轮数对齐）", PL.STALL_ROUNDS == 3, str(PL.STALL_ROUNDS))
tree = ast.parse(src_pl)
# 执行循环的宿主函数：2026-11-01 D 模块把单任务的"执行→验证→盲审→返工"
# 从 run() 抽成了 run_one()（run 只负责规划、波次、合并）。
# 所以这里不能写死函数名，按"哪个函数里有 stalled 计数"去找——
# 抽函数是重构，不是行为变化，测试不该因为重构变红。
_loop_fn = None
for _n in tree.body:
    if not isinstance(_n, ast.FunctionDef):
        continue
    _seg = ast.get_source_segment(src_pl, _n) or ""
    if "stalled += 1" in _seg:
        _loop_fn = _n
        break
run_src = (ast.get_source_segment(src_pl, _loop_fn) or "") if _loop_fn else ""
check("找到无进展判据所在函数", _loop_fn is not None,
      _loop_fn.name if _loop_fn else "没有任何函数含 stalled += 1")
check("执行循环里有 stalled 计数", "stalled += 1" in run_src)
check("零产出时清零（有产出就重置）", "stalled = 0" in run_src)
check("stalled 后不再重规划", "停止重规划" in src_pl, "没找到停止重规划的语句")
check("stalled 判据看的是 changed（有没有产出改动），不是时长",
      "if changed:" in run_src and "stalled" in run_src)
# 顺序断言：上游故障必须先判，否则一次 429 会被记成"这条路走不通"。
check("上游故障判定排在「有没有产出」之前",
      run_src.index('is_upstream_failure(ex["rc"]') < run_src.index("if changed:"),
      "顺序反了：上游故障会被计入 stalled，处置从「等一会儿」变成「换策略或交给人」")

print("\n[D] attempts 记账")
with tempfile.TemporaryDirectory() as td:
    TP.ROOT = Path(td) / "topics"
    TP.ROOT.mkdir(parents=True)
    TP.new("t-acc")
    rc, _ = TP.enqueue("t-acc", "worker", "干活", ["test -f out.txt"])
    tid = list(TP.ledger_load("t-acc")["tasks"])[0]
    check("初始 attempts=0", TP.ledger_load("t-acc")["tasks"][tid]["attempts"] == 0)

    rc, msg = TP.set_attempts("t-acc", tid, 3)
    check("set_attempts 成功", rc == 0, msg)
    check("账本真的记了 3",
          TP.ledger_load("t-acc")["tasks"][tid]["attempts"] == 3,
          str(TP.ledger_load("t-acc")["tasks"][tid]))
    check("不存在的任务被拒", TP.set_attempts("t-acc", "nope", 1)[0] == 1)

print("\n[E] stalled 是合法状态，且和 failed_retryable 分开")
check("VALID_STATES 含 stalled", "stalled" in TP.VALID_STATES, str(TP.VALID_STATES))
with tempfile.TemporaryDirectory() as td:
    TP.ROOT = Path(td) / "topics"
    TP.ROOT.mkdir(parents=True)
    TP.new("t-stall")
    TP.enqueue("t-stall", "worker", "干不动", ["test -f out.txt"])
    tid = list(TP.ledger_load("t-stall")["tasks"])[0]
    rc, msg = TP.set_state("t-stall", tid, "stalled", "连续 3 轮零产出")
    check("可以迁到 stalled", rc == 0, msg)
    check("账本状态是 stalled",
          TP.ledger_load("t-stall")["tasks"][tid]["state"] == "stalled")

print("\n[F] 执行路径真的调用 set_attempts")
check("每轮都写 attempts", "TP.set_attempts(" in run_src)
check("写 attempts 在 execute 之后",
      run_src.index("TP.set_attempts(") > run_src.index("ex = execute("),
      "顺序反了会记成上一轮")

print("\n[G] 工作区建不起来不许打崩整条流程")
import shutil  # noqa: E402
import subprocess  # noqa: E402

with tempfile.TemporaryDirectory() as td:
    ws = Path(td) / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(ws))
    (ws / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(ws), capture_output=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], cwd=str(ws), capture_output=True)
    PL.WORKTREES = Path(td) / "wt"
    PL.WORKTREES.mkdir()

    d1 = PL.make_worktree(ws, "t", "x")
    check("正常建出 worktree", d1.is_dir(), str(d1))

    # 复现崩溃场景：目录被手工删掉，但 git 的注册还在
    shutil.rmtree(d1)
    try:
        d2 = PL.make_worktree(ws, "t", "x")
        check("残留注册下能重建（会先 prune）", d2.is_dir(), str(d2))
    except Exception as exc:  # noqa: BLE001
        check("残留注册下能重建（会先 prune）", False,
              f"{type(exc).__name__}: {exc}")

    # 建不出来时必须抛清晰错误，而不是返回一个不存在的路径
    PL.WORKTREES = Path("/proc/definitely-not-writable")
    try:
        PL.make_worktree(ws, "t", "y")
        check("建不出来时抛错（不返回假路径）", False, "居然没抛")
    except Exception as exc:  # noqa: BLE001
        check("建不出来时抛错（不返回假路径）",
              "worktree" in str(exc).lower() or "失败" in str(exc),
              f"{type(exc).__name__}: {exc}")

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
