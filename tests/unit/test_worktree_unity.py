#!/usr/bin/env python3
"""探索→执行可见性单测 —— 零模型调用。

钉住的行为（2026-11-21 用户口径："单元切换为执行后，探索的输出文件要
保持可见，执行要能参考探索的结果。会话切换，会话内容不可见，但输出
文件等可见"）：
  [A] resolve_worktree（D8 同树统一工具，已测备用）：盖戳树优先返回；
      盖戳树损坏（.git 缺失）→ 摘除死树注册+回落新建；无戳 → 平铺命名
      原行为。
  [B] 非边界叶探索盖章：行里无戳时 _explore_one 建 D8 树并盖章——
      修复多叶共写同一 topic workspace research.md 的碰撞（leaf_c/leaf_d
      互相覆盖实锤路径）。
  [C] digest 全文指针常量：截断版提示 + 黑板归档 + 探索者工作树两处
      落点（会话切换后内容不可见、文件可见，指针是送达面）。

fresh tempfile + 真 git；零模型调用。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="wu-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")
os.environ["AGENT_STACK_WORKTREES"] = str(Path(_HOME) / "worktrees")

from agent_stack.contracts import Workstream  # noqa: E402
from agent_stack.flow.unit_runner import (  # noqa: E402
    _DIGEST_FULLTEXT_PTR, _explore_one)
from agent_stack.flow.workspace import (  # noqa: E402
    ensure_git, make_worktree, resolve_worktree)
from agent_stack.flow.blackboard import Blackboard  # noqa: E402
from agent_stack.flow.unit_runner import UnitContext  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def summary() -> int:
    print("\n" + "=" * 50)
    print(f"通过 {_ok} / 失败 {len(_bad)}")
    if _bad:
        print("失败项：" + ", ".join(_bad))
        sys.exit(1)
    print("全部通过")
    return 0


def mk_ws_row(**kw) -> Workstream:
    base = dict(id="", part="", unit_id="", state="pending",
                write_set=[], worktree="", rework_round=0)
    base.update(kw)
    return Workstream(**base)


def sect_a() -> None:
    print("\n[A] resolve_worktree 决策（D8 同树统一工具）")
    # 用例 1：盖戳树健康 → 优先返回
    repo = Path(tempfile.mkdtemp(prefix="wu-repo-"))
    ensure_git(repo)
    base = repo.parent / "wt" / "root-topic" / "main"
    base.mkdir(parents=True, exist_ok=True)
    stamped = make_worktree(repo, "root-topic", "u1", base=base)
    row = mk_ws_row(id="u1", worktree=str(stamped))
    got = resolve_worktree(row, repo, "root-topic")
    check("盖戳树优先返回（探索/执行同树）", got == stamped,
          f"{got} vs {stamped}")

    # 用例 2：盖戳树损坏 → 摘除死树注册 + 回落新建（独立 repo）
    repo2 = Path(tempfile.mkdtemp(prefix="wu-repo2-"))
    ensure_git(repo2)
    base2 = repo2.parent / "wt2" / "t2" / "main"
    base2.mkdir(parents=True, exist_ok=True)
    stamped2 = make_worktree(repo2, "t2", "u9", base=base2)
    (stamped2 / ".git").unlink()  # 模拟 .git 丢失
    row_bad = mk_ws_row(id="u9", worktree=str(stamped2))
    got2 = resolve_worktree(row_bad, repo2, "t2")
    check("坏树自愈：摘注册+回落新建（.git 恢复）",
          got2 != stamped2 and (got2 / ".git").exists(), str(got2))
    check("死树已被摘除", not stamped2.exists()
          or not (stamped2 / ".git").exists(), str(stamped2))

    # 用例 3：无戳（经典链）→ 原行为
    row_none = mk_ws_row(id="u3", worktree="")
    got3 = resolve_worktree(row_none, repo, "root-topic")
    check("无戳 → 平铺命名原行为", got3.is_dir() and (got3 / ".git").exists()
          and got3.name.endswith("-u3"), str(got3))


def sect_b() -> None:
    print("\n[B] 非边界叶探索盖章（_explore_one）")
    store = TopicStore()
    store.create("wu-b", "同树盖章测试",
                 tag_for("human", submitted_by="wu-test"))
    store.set_phase("wu-b", "received", unit_id="root0" + "0" * 28)
    ctx = UnitContext(store=store, bb=Blackboard(store.dir("wu-b")),
                      root="wu-b", unit="wu-b", depth=0, llm=None, clock=None)
    uid = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    store.save_workstreams("wu-b", [Workstream(
        id="leaf-x", topic="wu-b", part="leaf-x", agent="executor",
        goal="g", write_set=["x.md"], unit_id=uid)])
    # 剧本替身：探索会话写 research.md 后正常退出
    import agent_stack.agents.session as SESS

    def fake_runner(cmd, cwd, env, timeout=0, since=None, session_id=""):
        p = Path(cwd) / "research.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("## 结论\n盖章后探索者的真货。\n", encoding="utf-8")
        return 0, "DONE"

    SESS.set_runner(fake_runner)
    try:
        _explore_one(ctx, "leaf-x", uid, "leaf-x", "root goal")
    finally:
        SESS.set_runner(None)  # None=恢复默认 runner
    row = [w for w in store.load_workstreams("wu-b") if w.id == "leaf-x"][0]
    check("非边界叶行里盖章（D8 布局 worktree+branch）",
          str(row.worktree or "").strip() != ""
          and str(row.branch or "") == f"pipe/wu-b/{uid}",
          f"worktree={row.worktree!r} branch={row.branch!r}")
    check("research.md 落在盖章树根（不再共写 topic workspace）",
          (Path(str(row.worktree)) / "research.md").is_file(), "")
    check("topic workspace 根无 research.md（碰撞修复）",
          not (store.dir("wu-b") / "workspace" / "research.md").exists(), "")


def sect_c() -> None:
    print("\n[C] digest 全文指针")
    archive = "/x/topics/t/blackboard/research/u9/research.md"
    tree = "/x/worktrees/t/main/u9"
    ptr = _DIGEST_FULLTEXT_PTR.format(archive=archive, tree=tree)
    check("两处落点指路（黑板归档/探索者工作树）",
          "截断版" in ptr and archive in ptr
          and f"{tree}/research.md" in ptr, ptr)
    check("指明可读性（直接读）", "直接读" in ptr, ptr)


def main() -> int:
    sect_a()
    sect_b()
    sect_c()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
