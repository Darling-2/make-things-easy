#!/usr/bin/env python3
"""worktree 分支必须与主线共享历史（合并基线不变量）。

背景（2026-11-11 生产实测，epic-提交-v3-…-m2 的 p1）：
  workspace main 根提交 d0b358c，pipe/…/p1 的根提交是执行者的工作提交
  9a18b20（reflog "commit (initial)"）——同仓两个根。merge 里
  `git diff HEAD...br` 永远 "无合并基线"，fail-closed，执行者在注定合不
  回去的分支上烧满 3 轮才 stalled，p1 永远 blocked。

这个文件钉三件事：
  [A] 全新 workspace（无 .git）→ make_worktree 自建根提交，分支可合并。
  [B] 有效仓库 + unborn HEAD（"init" 提交静默失败后的状态）→
      make_worktree 引导出根提交，执行者提交后 merge 真的成功。
  [C] 无效仓库（空 .git 目录）→ 走既有自愈路，自愈后同样可合并。
全程临时目录、真 git、不调模型、不起会话。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

# 本文件在 tests/ 下（不是 tests/unit/）：parents[1] 才是仓库根，多取一层会指到
# 仓库外层目录，导致裸跑 `python3 tests/test-worktree-roots.py` 找不到 src。
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.flow import workspace as WS

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@l",
                           *args], cwd=str(cwd), capture_output=True, text=True)


def _executor_commit(wt: Path, fname: str) -> subprocess.CompletedProcess:
    """模拟执行者在 worktree 里交付：写文件 + 提交。"""
    (wt / fname).parent.mkdir(parents=True, exist_ok=True)
    (wt / fname).write_text("产出\n", encoding="utf-8")
    _git(["add", "-A"], wt)
    return _git(["commit", "-qm", f"pipe: {fname}"], wt)


def _merge_ok(ws: Path, topic: str, tid: str) -> tuple[bool, str]:
    ok, why = WS.merge(topic, {"id": tid, "goal": "x"}, ws)
    return ok, why


tmp = Path(tempfile.mkdtemp(prefix="wtroots-"))

# ══════════════════════════════════════════════════════════
print("\n[A] 全新 workspace：make_worktree 自建根提交")
ws_a = tmp / "a" / "workspace"
ws_a.mkdir(parents=True)
wt = WS.make_worktree(ws_a, "ta", "t1")
check("根提交已出生", WS._head_born(ws_a))
check("分支与主线有合并基线",
      _git(["merge-base", "HEAD", "pipe/ta/t1"], ws_a).returncode == 0)
r = _executor_commit(wt, "docs/a.md")
check("执行者提交成功", r.returncode == 0, r.stderr[:120])
ok, why = _merge_ok(ws_a, "ta", "t1")
check("合并成功（不是 无合并基线）", ok, why)

print("\n[B] 有效仓库 + unborn HEAD：引导根提交而不是造孤儿分支")
ws_b = tmp / "b" / "workspace"
ws_b.mkdir(parents=True)
_git(["init", "-q"], ws_b)  # 只有 init，没有 commit —— HEAD unborn
(wt := WS.make_worktree(ws_b, "tb", "t1"))
check("unborn HEAD 被引导出根提交", WS._head_born(ws_b))
check("分支与主线有合并基线",
      _git(["merge-base", "HEAD", "pipe/tb/t1"], ws_b).returncode == 0)
r = _executor_commit(wt, "docs/b.md")
check("执行者提交不是根提交",
      _git(["rev-list", "--max-parents=0", "HEAD"], wt).stdout.strip().count("\n") == 0
      and r.returncode == 0, r.stderr[:120])
ok, why = _merge_ok(ws_b, "tb", "t1")
check("合并成功", ok, why)

print("\n[C] 无效仓库（空 .git 目录）：自愈路修好后同样可合并")
ws_c = tmp / "c" / "workspace"
(ws_c / ".git").mkdir(parents=True)  # 文档里点名的坑：空 .git 让 ensure_git 误判
wt = WS.make_worktree(ws_c, "tc", "t1")
check("自愈后根提交出生", WS._head_born(ws_c))
check("自愈后分支与主线有合并基线",
      _git(["merge-base", "HEAD", "pipe/tc/t1"], ws_c).returncode == 0)
r = _executor_commit(wt, "docs/c.md")
ok, why = _merge_ok(ws_c, "tc", "t1")
check("合并成功", ok, why)

print("\n[D] ensure_git 的每一步不再吞返回码")
ws_d = tmp / "d" / "workspace"
ws_d.mkdir(parents=True)
WS.ensure_git(ws_d)
check("ensure_git 造出可解析 HEAD", WS._head_born(ws_d))
# 已出生的仓库再调一次是无操作（不抛、不变）
WS.ensure_git(ws_d)
check("已出生仓库上 ensure_git 幂等", WS._head_born(ws_d))

print("\n[E] 分支尖端保留：重建后已提交进度幸存（2026-11-20 孤儿实锤）")
ws_e = tmp / "e" / "workspace"
ws_e.mkdir(parents=True)
wt = WS.make_worktree(ws_e, "te", "t1")
_executor_commit(wt, "services/e/file1.py")  # 第 1 轮：写+提交（增量纪律）
(wt / "services/e/draft.py").write_text("未提交草稿\n", encoding="utf-8")
wt2 = WS.make_worktree(ws_e, "te", "t1")  # 重建（模拟下一轮开工）
check("已提交进度跨重建幸存", (wt2 / "services/e/file1.py").is_file())
check("未提交草稿按纪律清除", not (wt2 / "services/e/draft.py").is_file())
_executor_commit(wt2, "services/e/file2.py")  # 下一轮接着干
ok, why = _merge_ok(ws_e, "te", "t1")
check("续做后合并成功（分支仍可交付）", ok, why)

print("\n[F] 嵌套在外层 git 仓库内的损坏 .git 不逃逸污染外层仓库（P0 边界）")
import shutil

outer = tmp / "outer-parent"
outer.mkdir(parents=True)
_git(["init", "-q"], outer)
(outer / "README.md").write_text("outer repo\n", encoding="utf-8")
_git(["add", "-A"], outer)
_git(["commit", "-qm", "outer-init"], outer)
outer_head0 = _git(["rev-parse", "HEAD"], outer).stdout.strip()

ws_nested = outer / "deep" / "ws"
(ws_nested / ".git").mkdir(parents=True)  # 空 .git 目录（损坏）
(ws_nested / "inner.txt").write_text("inner work\n", encoding="utf-8")
WS.ensure_git(ws_nested)
top_out = _git(["rev-parse", "--show-toplevel"], ws_nested).stdout.strip()
check("嵌套坏 .git 经 ensure_git 后归属自身仓库而非外层父仓库",
      bool(top_out) and Path(top_out).resolve() == ws_nested.resolve()
      and (ws_nested / ".git" / "HEAD").is_file(), top_out)

ws_nested2 = outer / "deep" / "ws2"
(ws_nested2 / ".git").mkdir(parents=True)  # 同样空 .git，走 make_worktree 自愈
wt_n = WS.make_worktree(ws_nested2, "tesc", "u1",
                        root=tmp / "nested-worktrees")
_executor_commit(wt_n, "docs/esc.md")
ok_e, why_e = WS.merge("tesc", {"id": "u1", "goal": "x"}, ws_nested2)
outer_head1 = _git(["rev-parse", "HEAD"], outer).stdout.strip()
outer_status = _git(["status", "--porcelain"], outer).stdout.strip()
outer_branches = _git(["branch", "--list", "pipe/*"], outer).stdout.strip()
check("嵌套坏 .git 的建 worktree + 提交 + merge 成功且落在外层工作区自身",
      ok_e and WS._head_born(ws_nested2)
      and (ws_nested2 / "docs" / "esc.md").is_file(), f"{ok_e} {why_e}")
# outer 本来就包含 deep/ 子目录（未跟踪属正常文件系统事实）；要钉的是
# outer 的 HEAD 未前进、无 tracked 改动、无 deep/ 之外的文件混入、无 pipe 分支。
_outer_dirty_outside = [ln for ln in outer_status.splitlines()
                        if ln.strip() and not ln.startswith("?? deep/")]
check("外层父仓库 HEAD 未变、无已跟踪改动、deep/ 外零混入、无 pipe/* 分支",
      outer_head1 == outer_head0 and not _outer_dirty_outside
      and outer_branches == "",
      f"head_same={outer_head1 == outer_head0} dirty={_outer_dirty_outside} br={outer_branches!r}")
shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
sys.exit(0)
