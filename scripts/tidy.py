#!/usr/bin/env python3
"""目录整洁 —— 每个实体一个文件夹，周边不留垃圾。

项目实体的归属（设计如此，tidy 不改）：
  ~/topics/<topic>/       每个 topic 一个文件夹（meta/workstreams/events/workspace）
  ~/epics/<epic>/         每个 epic 一个文件夹（epic.json/milestones/requirements）
  ~/builder/worktrees/    worktree 检出（<topic>-<tid> 命名）——只该有在跑的
  ~/life/                 各子系统的活状态（根下平铺=热集）+ 子目录归档

tidy 管三件垃圾：
  1. 陈旧 worktree：topic 已到终态（closed/failed/quarantined/legacy）却还
     挂着检出。删了安全——retrial 走 make_worktree 的 remove --force+重建
     常规路径会原样重建；在飞相位（running/planning/paused/…）永不碰。
  2. life 死残留：.bak-* / seed*.log / apt-rollback.log 等零引用文件
     （逐个 grep 过 src/scripts/bin 零引用才进允许清单），移进
     ~/life/archive/tidy-<日期>/，**不删除**。
  3. /tmp 回归临时目录（gspyc-* / rlpyc-*，-mtime +1，两天能攒 5500+ 个）。

默认只报告；--gc 才动手。作为 due 任务（every_h=72）挂进自维护节律。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import exec as PEXEC  # noqa: E402  执行必须走 ExecPort
from agent_stack.ports import gitcmd as GITCMD  # noqa: E402  宿主 git 硬化入口

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
LIFE = HOME / "life"
TOPICS = Path(os.environ.get("AGENT_STACK_TOPICS") or HOME / "topics")
WORKTREES = HOME / "builder" / "worktrees"
STACK = Path(__file__).resolve().parent.parent

#: 在飞相位：这些 topic 的 worktree 一个都不许碰。
#: **枚举派生，不硬编码**（2026-11-22 实锤）：原九相位清单是经典机词表，
#: 递归容器的 11 个相位（skeleton_planning/expanding/research_dispatching/
#: interface_refining/execution_dispatching/merged_verify/tail_planning…）
#: 全被当「终态」——在飞容器的成员 worktree 被 tidy 回收，后续会话 spawn
#: 到已删除的目录全部 rc=127（Popen FileNotFoundError），僵尸容器的补探索
#: nudge 全灭。改从 TopicPhase 全集减终态派生，新相位自动纳入，词表不再漂移。
def _active_phases() -> frozenset[str]:
    from agent_stack.contracts.enums import TopicPhase
    terminal = {TopicPhase.CLOSED.value, TopicPhase.FAILED.value,
                TopicPhase.QUARANTINED.value, TopicPhase.LEGACY.value}
    return frozenset(p.value for p in TopicPhase) - terminal


ACTIVE_PHASES = _active_phases()
#: life 根下的死残留允许清单（2026-11-12 逐个 grep 过：src/scripts/bin 零引用）
#: 注意：允许清单**不含** apt-rollback.log——它被 tests/test-install-perm
#: 钉着（装过东西就一定有记录）；引用核查要连 tests/ 一起扫。
RESIDUE = ("autonomy.jsonl.bak-*", "hypothesis-results.bak-*",
           "needs-human.jsonl.bak", "seed.log", "seed[2-9].log")


def _phase_map() -> dict[str, str]:
    sys.path.insert(0, str(STACK / "src"))
    from agent_stack.store.topic import TopicStore
    return {t.name: t.phase for t in TopicStore().list()}


def stale_worktrees(phases: dict[str, str] | None = None) -> list[tuple[Path, str]]:
    """终态 topic 的 worktree 检出 → [(目录, topic 名)]。

    目录名 = f"{topic}-{tid}"，topic 名本身含连字符——用**最长前缀**
    匹配 topic 名（把 m1-p1 和 m1-p1-p2 这类嵌套归属判对）。
    """
    if not WORKTREES.is_dir():
        return []
    phases = phases if phases is not None else _phase_map()
    out: list[tuple[Path, str]] = []
    for d in sorted(WORKTREES.iterdir()):
        if not d.is_dir():
            continue
        topic = ""
        for name in phases:
            if d.name == name or d.name.startswith(name + "-"):
                if len(name) > len(topic):
                    topic = name
        if not topic:
            continue  # 认不出归属的不动（宁可留着也不误删）
        if phases[topic] not in ACTIVE_PHASES:
            out.append((d, topic))
    return out


def _prune(topic: str) -> None:
    ws = TOPICS / topic / "workspace"
    if (ws / ".git").exists():
        try:
            GITCMD.run(["worktree", "prune"], cwd=ws, timeout=30)
        except GITCMD.GitConfigDanger as exc:
            print(f"! {exc}", file=sys.stderr)


def orphan_topics(phases: dict[str, str] | None = None) -> list[Path]:
    """topics 根下没有 meta 的目录（测试残留/半途崩溃）→ 报告 + 归档。

    TopicStore.list() 会跳过它们——躺在实体区里但谁也不认。移到
    archive 不删除：万一是半途崩溃的真 topic，人还能捞回来。
    """
    phases = phases if phases is not None else _phase_map()
    if not TOPICS.is_dir():
        return []
    return [d for d in sorted(TOPICS.iterdir())
            if d.is_dir() and d.name not in phases]


def _active_tree_refs(phases: dict[str, str]) -> list[str]:
    """在飞 topic 成员行里还登记着的 worktree 路径清单。

    D8 成员树按**根 topic** 建目录（<base>/<root>/main/<uid>）——根终态
    不代表子容器终态：quarantined 根的整棵树下面可能挂着在飞子容器的
    成员检出（2026-11-22 实锤：Fork-GitProfile 隔离回收整树，九个在飞
    子容器的成员会话 spawn 全部 rc=127）。回收前逐行核查引用。
    """
    out: list[str] = []
    for name, ph in phases.items():
        if ph not in ACTIVE_PHASES:
            continue
        wf = TOPICS / name / "workstreams.json"
        if not wf.is_file():
            continue
        try:
            rows = (json.loads(wf.read_text(encoding="utf-8"))
                    or {}).get("workstreams") or []
        except Exception:  # noqa: BLE001  # noqa: swallow（读不了的行不拦回收：单个坏 topic 不该冻结核）
            continue
        for w in rows:
            wt = str((w or {}).get("worktree") or "").strip()
            if wt:
                out.append(wt)
    return out


def gc_worktrees(log=print, phases: dict[str, str] | None = None) -> int:
    stale = stale_worktrees(phases)
    if not stale:
        log("  · worktree 无陈旧检出")
        return 0
    refs = _active_tree_refs(phases if phases is not None else _phase_map())
    n = 0
    for d, topic in stale:
        live_refs = sum(1 for p in refs if p.startswith(str(d)))
        if live_refs:
            log(f"  · {d.name} 有 {live_refs} 条在飞成员引用，跳过回收")
            continue
        try:
            shutil.rmtree(d)
            _prune(topic)
            n += 1
        except OSError as exc:  # noqa: swallow（单个删不掉留待下一班，不中断整批）
            log(f"  ! {d.name} 回收失败：{exc}")
    log(f"  ⊖ 回收陈旧 worktree {n}/{len(stale)} 个"
        f"（终态 topic 的检出；retrial 会按需重建）")
    return n


def archive_residue(log=print) -> int:
    dest = LIFE / "archive" / f"tidy-{time.strftime('%Y%m%d')}"
    moved = 0
    for pattern in RESIDUE:
        for f in LIFE.glob(pattern):
            if not f.is_file():
                continue
            dest.mkdir(parents=True, exist_ok=True)
            target = dest / f.name
            if target.exists():  # 同名已在档：跳过（不覆盖历史）
                continue
            f.rename(target)
            moved += 1
    if moved:
        log(f"  ⊚ 归档 life 死残留 {moved} 个 → {dest}")
    else:
        log("  · life 根下无待归档残留")
    return moved


def gc_tmp(log=print) -> int:
    n = 0
    now = time.time()
    for d in Path("/tmp").glob("*"):
        if not d.name.startswith(("gspyc-", "rlpyc-")) or not d.is_dir():
            continue
        try:
            if now - d.stat().st_mtime > 86400:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        except OSError:  # noqa: swallow（/tmp 竞态：下一班再收）
            pass
    log(f"  ⊖ /tmp 回归临时目录回收 {n} 个")
    return n


def report() -> None:
    stale = stale_worktrees()
    residue = [f.name for pat in RESIDUE for f in LIFE.glob(pat) if f.is_file()]
    tmp_n = sum(1 for d in Path("/tmp").glob("*")
                if d.name.startswith(("gspyc-", "rlpyc-")) and d.is_dir())
    orphans = orphan_topics()
    print(f"[tidy 报告] 陈旧 worktree {len(stale)} ｜ life 残留 {len(residue)} "
          f"｜ /tmp 回归临时目录 {tmp_n} ｜ 孤儿 topic 目录 {len(orphans)}")
    for o in orphans:
        print(f"  - topics/{o.name}（无 meta，TopicStore 不认）")
    for d, topic in stale[:12]:
        print(f"  - {d.name}（{topic}）")
    if len(stale) > 12:
        print(f"  … 其余 {len(stale) - 12} 个")
    for r in residue:
        print(f"  - life/{r}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gc", action="store_true",
                    help="动手：回收陈旧 worktree + 归档残留 + 清 /tmp 临时目录")
    a = ap.parse_args()
    if not a.gc:
        report()
        return 0
    gc_worktrees()
    n_pf = gc_prompt_files()
    print(f"  ⊖ prompt-files 回收 {n_pf} 个（>24h）")
    archive_residue()
    gc_tmp()
    orphans = orphan_topics()
    if orphans:
        dest = LIFE / "archive" / f"tidy-{time.strftime('%Y%m%d')}" / "topics-orphans"
        dest.mkdir(parents=True, exist_ok=True)
        for o in orphans:
            shutil.move(str(o), str(dest / o.name))
        print(f"  ⊚ 孤儿 topic 目录 {len(orphans)} 个 → {dest}")
    return 0




def gc_prompt_files(*, max_age_h: float = 24.0) -> int:
    """回收 execution {prompt_file} 的内容寻址提示词文件（>24h）。"""
    import time
    d = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
         / "builder" / "prompt-files")
    if not d.is_dir():
        return 0
    cut = time.time() - max_age_h * 3600
    n = 0
    for f in d.iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < cut:
                f.unlink()
                n += 1
        except OSError:  # noqa: swallow（这一个过期临时文件删不掉（被占用/权限）：少释放一个文件，下轮 tidy 到期重试，不影响其余文件清理）
            continue
    return n


if __name__ == "__main__":
    sys.exit(main())
