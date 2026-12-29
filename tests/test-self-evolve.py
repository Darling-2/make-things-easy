#!/usr/bin/env python3
"""自进化基础设施（2026-11-14 三拍板落地）的单元测试。

  [S1] 冻结基准：freeze/verify 往返；考卷文件被改 → verify 拒绝；
       payload 被改 → verify 拒绝（考生改不了考卷）
  [S2] self-evolve 前置：无考卷/考卷被改 → 拒绝评分
  [S3] 沙盒工作流：克隆→应用→（桩回归）→替换包生成；坏 diff 被拒
全程离线：tmp 仓库 + 假 PEXEC 回归，零真模型调用、不碰现役系统。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

# fcntl.flock is POSIX and is available on macOS as well.  The regression
# runner is stubbed, so this file does not require a Linux sandbox.
from agent_stack.ports import exec as PEXEC  # noqa: E402
from agent_stack.ports import state as PSTATE  # noqa: E402
import freeze_benchmark as FB                 # noqa: E402
import self_evolve as SE                      # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=False,
                          capture_output=True, text=True)


# 建一个"主仓库"（含考卷文件的最小 git 仓）
tmp = Path(tempfile.mkdtemp(prefix="self-evolve-"))
main = tmp / "main"
main.mkdir()
tests_dir = main / "tests"
scripts_dir = main / "scripts"
tests_dir.mkdir()
scripts_dir.mkdir()
(tests_dir / "run-local.py").write_text("# exam runner\n", encoding="utf-8")
(tests_dir / "_fixtures.py").write_text("# fixtures\n", encoding="utf-8")
(scripts_dir / "eval_baseline.py").write_text("# eval\n", encoding="utf-8")
(scripts_dir / "eval_replay.py").write_text("# replay\n", encoding="utf-8")
(scripts_dir / "eval_compare.py").write_text("# compare\n", encoding="utf-8")
_git(["init", "-q"], main)
_git(["config", "user.name", "t"], main)
_git(["config", "user.email", "t@t"], main)
_git(["add", "-A"], main)
_git(["commit", "-q", "-m", "init"], main)

os.environ["AGENT_STACK_HOME"] = str(tmp)
os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(tmp / "life")
os.environ["AGENT_STACK_MAIN_REPO"] = str(main)
os.environ.pop("AGENT_STACK_SELF_EVOLVE_EXEC", None)

print("\n[S1] 冻结基准：freeze/verify 往返 + 篡改检测")
FB._stack = lambda: main            # 考卷文件指向测试主仓库
SE._stack = lambda: main            # self-evolve 同指
SE._run_regression = lambda sandbox: (0, "stub-green（测试桩：真实回归在生产路径）")
snap = FB.freeze()
check("快照落盘且带 hash", bool(snap.get("hash")))
ok, why = FB.verify()
check("冻结后 verify 通过", ok, why)
# 考卷文件被改（考生偷改考题）
(tests_dir / "run-local.py").write_text("# exam runner (WEAKENED)\n",
                                        encoding="utf-8")
ok2, why2 = FB.verify()
check("考卷被改 → verify 拒绝", not ok2, why2)
(tests_dir / "run-local.py").write_text("# exam runner\n", encoding="utf-8")
ok3, _ = FB.verify()
check("还原后 verify 恢复", ok3)
# payload 被改（直接改快照内容——分数不许手改）
js = PSTATE.JsonState(tmp / "life")
snap2 = js.read("eval/benchmark-frozen.json")
snap2["payload"]["baseline"] = {"first_pass_rate": 0.99}
js.write("eval/benchmark-frozen.json", snap2)
ok4, why4 = FB.verify()
check("payload 被改 → verify 拒绝", not ok4, why4)
FB.freeze()  # 重冻恢复干净考卷

print("\n[S2] 沙盒工作流：克隆→应用→（桩回归）→替换包")
(diff_dir := tmp / "cand").mkdir(exist_ok=True)
good_diff = (
    "--- a/docs/note.md\n"
    "+++ b/docs/note.md\n"
    "@@ -0,0 +1 @@\n"
    "+候选改动说明行\n"
)
(diff_dir / "good.diff").write_text(good_diff, encoding="utf-8")
res = SE.run_candidate(main, diff_dir / "good.diff", "结构改动冒烟")
check("考卷完好 → 工作流走通并出替换包", res.get("ok") is True,
      json.dumps(res, ensure_ascii=False)[:200])
out = Path(res["out"])
check("替换包三件齐（diff/verdict/SWAP-READY）",
      (out / "candidate.diff").is_file() and (out / "verdict.json").is_file()
      and (out / "SWAP-READY").is_file())
check("verdict=regression 门通过", res["verdict"] == "better-candidate",
      res["verdict"])

print("\n[S3] 坏 diff 被拒（沙盒先行，现役零接触）")
bad_diff = (
    "--- a/docs/note.md\n"
    "+++ b/docs/note.md\n"
    "@@ -1,1 +1,2 @@\n"
    " 这一行在主仓库不存在\n"
    "+新增行\n"
)
(diff_dir / "bad.diff").write_text(bad_diff, encoding="utf-8")
res_bad = SE.run_candidate(main, diff_dir / "bad.diff", "不存在的文件")
check("候选不适用 → 拒绝且给原因", res_bad.get("ok") is False
      and "不适用" in str(res_bad.get("why")), str(res_bad)[:150])
check("主仓库未被坏 diff 触碰（note.md 不存在于主仓库）",
      not (main / "docs" / "note.md").exists())

print("\n" + "=" * 52)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("test-self-evolve 通过")
