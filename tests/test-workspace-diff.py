#!/usr/bin/env python3
"""改动清单必须包含**未跟踪文件**，否则越界/冻结两道闸都能被绕过。

原实现用 `git diff --name-only HEAD`：新建文件根本不在里面。执行者最常干的
就是"新建一个文件"，于是越界检查看不见它、`git add -A` 又把它提交合并。
这里用临时仓库锁住 `changed_files()` 与 `commit_worktree()` 的行为。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.flow import workspace as PL  # noqa: E402  实现源（原 pipeline 转发）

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


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=str(repo), check=True, capture_output=True, text=True)


print("\n[1] 纯函数：porcelain 解析")
_text = ("?? new.md\n"
         " M tracked.py\n"
         "A  staged.py\n"
         "R  old.md -> renamed.md\n"
         " D gone.md\n")
_paths = PL._parse_porcelain(_text)
for _p in ("new.md", "tracked.py", "staged.py", "old.md", "renamed.md", "gone.md"):
    check(f"解析出 {_p}", _p in _paths, str(_paths))
check("重命名两端都算改动（移出 write_set 也能被发现）",
      {"old.md", "renamed.md"} <= set(_paths), str(_paths))
check("带引号的路径被还原",
      PL._parse_porcelain('?? "sp ace.md"\n') == ["sp ace.md"],
      str(PL._parse_porcelain('?? "sp ace.md"\n')))
# PEXEC.run 会 strip 整段输出，未暂存修改会从 `" M tracked.py"` 变成
# `"M tracked.py"`。固定切第 3 个字符会吃掉文件名首字母。
check("首列空格被 strip 后仍能还原路径",
      PL._parse_porcelain("M tracked.py\n") == ["tracked.py"],
      str(PL._parse_porcelain("M tracked.py\n")))
check("标准 `' M path'` 也不会切错",
      PL._parse_porcelain(" M tracked.py\n") == ["tracked.py"],
      str(PL._parse_porcelain(" M tracked.py\n")))

print("\n[2] 临时仓库：未跟踪文件必须出现在 changed_files")
_td = Path(tempfile.mkdtemp(prefix="ws-diff-"))
try:
    git(_td, "init", "-q")
    (_td / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    (_td / "old.md").write_text("old\n", encoding="utf-8")
    git(_td, "add", "-A")
    git(_td, "commit", "-qm", "init")

    (_td / "new_report.md").write_text("# 报告\n", encoding="utf-8")
    _changed = PL.changed_files(_td)
    check("未跟踪的新文件在清单里", "new_report.md" in _changed, str(_changed))

    (_td / "tracked.py").write_text("x = 2\n", encoding="utf-8")
    _changed = PL.changed_files(_td)
    check("已跟踪的修改也在清单里", "tracked.py" in _changed, str(_changed))

    git(_td, "mv", "old.md", "renamed.md")
    _changed = PL.changed_files(_td)
    check("重命名的旧路径在清单里", "old.md" in _changed, str(_changed))
    check("重命名的新路径在清单里", "renamed.md" in _changed, str(_changed))

    print("\n[3] 越界判定：未跟踪文件也参与")
    _stray = PL.stray_files(_changed, ["tracked.py"])
    check("越界的未跟踪文件被拦住", "new_report.md" in _stray, str(_stray))
    check("write_set 内的文件不算越界",
          "tracked.py" not in PL.stray_files(["tracked.py"], ["tracked.py"]))
    check(".git 内部路径继续忽略",
          PL.stray_files([".git/index"], ["a.md"]) == [])
    check(".github 不再被误当成 .git 内部",
          PL.stray_files([".github/workflows/ci.yml"], ["a.md"])
          == [".github/workflows/ci.yml"])
    check("write_set 的 ./ 前缀不影响判定",
          PL.stray_files(["./tracked.py"], ["tracked.py"]) == [])
    check("write_set 用反斜杠也不影响判定",
          PL.stray_files(["docs\\x.md"], ["./docs/x.md"]) == [])

    print("\n[4] commit_worktree 在 add 前用同一份清单挡越界")
    _before = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=str(_td),
                             capture_output=True, text=True).stdout.strip()
    _ok, _msg = PL.commit_worktree(_td, {"goal": "x", "write_set": ["tracked.py"]})
    _after = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=str(_td),
                            capture_output=True, text=True).stdout.strip()
    check("有越界文件时不提交", _ok is False, _msg)
    check("拒绝理由说明是越界", "越界" in _msg, _msg)
    check("没有产生新 commit", _before == _after, f"{_before} -> {_after}")
    check("越界文件没有被 add 进 index",
          "new_report.md" not in subprocess.run(
              ["git", "diff", "--cached", "--name-only"], cwd=str(_td),
              capture_output=True, text=True).stdout)
finally:
    shutil.rmtree(_td, ignore_errors=True)

print("\n[5] 冲突解决会话已自行提交：finish_conflict_resolution 不误报失败")
_td2 = Path(tempfile.mkdtemp(prefix="ws-conflict-"))
try:
    git(_td2, "init", "-q")
    (_td2 / "shared.py").write_text("v = 0\n", encoding="utf-8")
    git(_td2, "add", "-A")
    git(_td2, "commit", "-qm", "init")
    _main = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"],
                           cwd=str(_td2), capture_output=True, text=True).stdout.strip()
    git(_td2, "checkout", "-qb", "feat")
    (_td2 / "shared.py").write_text("v = 2\n", encoding="utf-8")
    git(_td2, "add", "-A")
    git(_td2, "commit", "-qm", "feat")
    git(_td2, "checkout", "-q", _main)
    (_td2 / "shared.py").write_text("v = 1\n", encoding="utf-8")
    git(_td2, "add", "-A")
    git(_td2, "commit", "-qm", "main")
    _base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(_td2),
                           capture_output=True, text=True).stdout.strip()
    _m = subprocess.run(["git", "-c", "user.name=t",
                         "-c", "user.email=t@example.invalid",
                         "merge", "--no-ff", "-m", "merge feat", "feat"],
                        cwd=str(_td2), capture_output=True, text=True)
    check("构造出合并冲突", _m.returncode != 0, _m.stdout + _m.stderr)
    # 模拟冲突解决会话自行完成解决并 git commit。
    (_td2 / "shared.py").write_text("v = 3\n", encoding="utf-8")
    git(_td2, "add", "-A")
    git(_td2, "commit", "-qm", "resolved by session")
    _done, _detail, _changed = PL.finish_conflict_resolution(
        _td2, base_head=_base)
    check("已自行提交的冲突解决判成功", _done is True, _detail)
    check("变更清单基于解决前基线", "shared.py" in _changed, str(_changed))
finally:
    shutil.rmtree(_td2, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
