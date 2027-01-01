#!/usr/bin/env python3
"""返工闭环（U9）：取消墙钟超时 / attempts 记账 / 缺陷回传。

系统测试（selfcheck topic）暴露的缺陷，这里逐个钉死：

1. **300 秒硬超时**：调查类任务没有可预估时长，实测同一目标 6 轮全超时、
   零产物。判据应该对准「有没有进展」，不是时长。
2. **attempts 恒 0**：跑了 6 轮账本说没试过。看账的人分不清"从没试过"
   和"试了六次都失败"，这两种情况处置完全相反。

外加一条用户要求：**检查者要指出问题在哪，让执行者按单子改**，
而不是只说"驳回"。

经典 pipeline 的执行循环（stalled 计数 / run_one）已随 pipeline 删除，
无进展判据由 Quad 的轮次上限与升级路径承担（tests/unit 覆盖）；这里
保留仍在现役路径上的 scheduler / checker / executor / workspace /
topic 账本行为。
"""
from __future__ import annotations

import shutil
import subprocess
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


import scheduler as S  # noqa: E402
import topic as TP  # noqa: E402
from agent_stack.agents.base import AgentTask  # noqa: E402
from agent_stack.agents.executor import Executor  # noqa: E402
from agent_stack.flow import workspace as WS  # noqa: E402
from agent_stack.ops import checker as CK  # noqa: E402

print("\n[A] 墙钟超时已取消")
secs, toks = S.task_budget()
check("配置里 max_seconds=0（不设墙钟上限）", secs == 0, str(secs))
check("token 预算仍然保留（只记录不杀）", toks > 0, str(toks))
_sess_src = (STACK / "src" / "agent_stack" / "agents" / "session.py").read_text(
    encoding="utf-8")
check("执行走 wait_session（盯进展，不设墙钟）",
      "LIVE.wait_session(" in _sess_src)

print("\n[A2] 裁决词汇归一：两套词都要认")
# 系统里同时存在盲审 pass/reject 与闸门 accept/revise/abandon。
# 原 pipeline 自己写了一份三分法，只认 pass —— 闸门返回 accept 时
# 会被判成 reject（"通过"变成"不合格"），而且没有任何测试会红。
# 现役归一在 ops/checker.classify（多一个 manual）。
for _v, _want in (("pass", "pass"), ("accept", "pass"),
                  ("reject", "reject"), ("revise", "reject"),
                  ("abandon", "reject"), ("", "infra"), ("error", "infra"),
                  ("manual", "manual")):
    check(f"classify({_v or '空'}) → {_want}",
          CK.classify({"verdict": _v}) == _want,
          CK.classify({"verdict": _v}))
check("classify 认 infra 标记",
      CK.classify({"verdict": "pass", "infra": True}) == "infra")

print("\n[B] 返工意见真的传下去了")
_EX = Executor()
_TASK = AgentTask(goal="写一份分析", cwd=Path("/tmp/wd"),
                  write_set=["docs/A.md"],
                  verify_commands=["test -s docs/A.md"])
p0 = _EX.prompt_body(_TASK)
check("第一轮没有返工段落", "上一轮没通过" not in p0, p0[:80])
check("第一轮列出了允许修改的文件", "docs/A.md" in p0)
check("第一轮列出了验证命令", "test -s docs/A.md" in p0)

fb = "1. 第 3 节的命令 `foo --bar` 不存在\n2. 缺少对超时路径的说明"
p1 = _EX.prompt_body(AgentTask(
    goal=_TASK.goal, cwd=_TASK.cwd, write_set=_TASK.write_set,
    verify_commands=_TASK.verify_commands, feedback=fb))
check("有返工段落", "上一轮没通过" in p1)
check("缺陷逐条编号", "1. 第 3 节的命令" in p1 and "2. 缺少对超时" in p1, p1[-200:])
check("要求逐条说明改了什么", "列出你为每一条做了什么" in p1)

print("\n[B2] 读与改必须分开（否则分析型任务会被冻结区误杀）")
p2 = _EX.prompt_body(AgentTask(
    goal="分析一下", cwd=Path("/tmp/wd"), write_set=["docs/R.md"],
    read_set=["scripts/flow.py", "scripts/manager.py"],
    verify_commands=["test -s docs/R.md"]))
check("执行者知道哪些是只读", "可以读但不要改" in p2, p2[:200])
check("只读文件列出来了", "scripts/manager.py" in p2)
check("只读清单不混进可改清单",
      p2.index("scripts/manager.py") > p2.index("可以读但不要改"),
      "顺序不对，可能被当成可改文件")
check("没有 read_set 时不硬塞段落",
      "可以读但不要改" not in _EX.prompt_body(AgentTask(
          goal="写个文件", cwd=Path("/tmp/wd"), write_set=["docs/R.md"],
          verify_commands=["test -s docs/R.md"])))
check("冻结区只判 write_set（读冻结文件是允许的）",
      WS.frozen_hit(["docs/R.md"]) == [],
      str(WS.frozen_hit(["docs/R.md"])))

print("\n[B4] 交给检查者的产物不能悄悄截断")
# 2026-10-31 实测：86 行的架构文档被切成前 4000 字，检查者据此驳回
# "只有三个 ## 标题，缺第四第五节"——假驳回，执行者会去修一个不存在的问题。
_d = Path(tempfile.mkdtemp())
(_d / "small.md").write_text("# 一\n# 二\n", encoding="utf-8")
(_d / "big.md").write_text("x" * 15000, encoding="utf-8")
_small = WS.collect_changes(_d, ["small.md"])
_big = WS.collect_changes(_d, ["big.md"])
check("小文件完整给出，不提截断", "# 二" in _small and "只给了前" not in _small)
check("大文件说明被截断", "只给了前 12000 字" in _big)
check("明确告诉检查者别据此判缺失", "不要因为看不到某一节" in _big)
shutil.rmtree(_d, ignore_errors=True)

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

print("\n[G] 工作区建不起来不许打崩整条流程")
with tempfile.TemporaryDirectory() as td:
    ws = Path(td) / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(ws))
    (ws / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(ws), capture_output=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], cwd=str(ws), capture_output=True)
    _wt = Path(td) / "wt"
    _wt.mkdir()

    d1 = WS.make_worktree(ws, "t", "x", root=_wt)
    check("正常建出 worktree", d1.is_dir(), str(d1))

    # 复现崩溃场景：目录被手工删掉，但 git 的注册还在
    shutil.rmtree(d1)
    try:
        d2 = WS.make_worktree(ws, "t", "x", root=_wt)
        check("残留注册下能重建（会先 prune）", d2.is_dir(), str(d2))
    except Exception as exc:  # noqa: BLE001
        check("残留注册下能重建（会先 prune）", False,
              f"{type(exc).__name__}: {exc}")

    # 建不出来时必须抛清晰错误，而不是返回一个不存在的路径。
    # 用「父路径是一个已存在的普通文件」做三平台确定不可创建的根
    # （旧写法 /proc 在 macOS/Windows 上语义不同，且会被关键词误判为
    # Linux 专属；这里不依赖任何 POSIX 伪文件系统）。
    blocker = Path(td) / "not-a-directory"
    blocker.write_text("blocker\n", encoding="utf-8")
    try:
        WS.make_worktree(ws, "t", "y", root=blocker)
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
