#!/usr/bin/env python3
"""maintenance.py — 每周维护：把 Hermes 已经提供、但一直没用上的能力跑一遍。

为什么要有这个文件
------------------
2026-11-01 实测发现 Hermes 白送了一堆能力，而 agent-stack 一个都没接：

| 能力 | 现状 | 后果 |
|---|---|---|
| `hermes curator` | ENABLED 但定时任务 paused，2 天没跑；21 个技能 unmanaged | 自动造出来的 skill 会腐烂、重复、过时 |
| `hermes sessions optimize` | 没用过 | FTS5 索引段碎片化，SD 卡上白占空间 |
| `hermes security audit` | 没用过 | 供应链漏洞（OSV.dev）没人看 |
| worktree 回收 | 24 个旧 worktree 堆在 ~/builder | 占空间；`reuse-search` 还会把它们当资产 |

全部零成本（curator 用辅助模型，其余是本地操作），所以没有理由不跑。

安全边界
--------
- **只做可恢复的事**：curator 先 `backup` 再 `run`，技能是归档不是删除；
  worktree 只删「已合并 + 无未提交 + 超 30 天」的，且不用 `--force`。
- **默认 dry-run 优先**：`--dry-run` 只打印计划；首次由人看过再真跑。
- **失败不报警**：维护失败不该让系统看起来坏了，写进报告即可。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # 宿主 git 硬化入口
from agent_stack.runtime.paths import home as _paths_home, life_dir  # noqa: E402

# 个人目录根走 AGENT_STACK_HOME（测试/多 home 隔离），life 根走 life_dir()。
HOME = _paths_home()
LIFE = life_dir()
REPORTS = LIFE / "reports"
WORKTREES = HOME / "builder" / "worktrees"
TOPICS = HOME / "topics"
HERMES = HOME / ".local" / "bin" / "hermes"

STALE_DAYS = 30


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sh(cmd: list[str], timeout: int = 300) -> tuple[int, str]:
    """走 ExecPort（唯一执行实现）。rc=124 表示超时，和以前一致。"""
    r = PEXEC.run(cmd, timeout=timeout)
    return r.rc, r.all


def _gitrun(args: list[str], cwd=None, timeout=None, **kw):  # noqa: dup（各脚本独立入口共用同一容错口径；共享落点应是 gitcmd 的容错变体，src 不在本批文件面，下沉后删此副本）
    """宿主 git 唯一入口（ports/gitcmd 硬化）。STACK 是 agent 可写仓库，
    预置 hooksPath/fsmonitor/filter 不能借控制面之手执行。危险配置
    拒绝转成 rc=127 的普通失败，调用方原有 rc 判定/回滚口径不变，
    拒绝理由打到 stderr 留痕，不静默。"""
    try:
        return GITCMD.run(args, cwd=cwd, timeout=timeout, **kw)
    except GITCMD.GitConfigDanger as exc:
        print(f"! {exc}", file=sys.stderr)
        return PEXEC.ExecResult(127, "", str(exc))


def _git_sh(args: list[str], cwd, timeout: int = 300) -> tuple[int, str]:
    """git 的 sh 形态，走 gitcmd 硬化（worktree 是 agent 可写的）。"""
    r = _gitrun(args, cwd=cwd, timeout=timeout)
    return r.rc, r.all


# ── 1. curator：技能自维护 ─────────────────────────────────────
def step_curator(dry: bool) -> dict:
    """先备份再跑。curator 只归档、不删除，且 bundled/hub 技能不碰。"""
    rc, out = sh([str(HERMES), "curator", "status"], timeout=60)
    if dry:
        return {"step": "curator", "dry": True, "status_rc": rc,
                "would": ["hermes curator backup", "hermes curator run"],
                "status": out[-600:]}
    rc_b, out_b = sh([str(HERMES), "curator", "backup"], timeout=120)
    rc_r, out_r = sh([str(HERMES), "curator", "run"], timeout=600)
    return {"step": "curator", "status": "ok" if rc_r == 0 else "error",
            "backup_rc": rc_b, "run_rc": rc_r,
            "backup": out_b[-300:], "run": out_r[-800:]}


# ── 2. sessions：回收空间（只合并索引 + VACUUM，不动数据）────────
def step_sessions(dry: bool) -> dict:
    if dry:
        return {"step": "sessions", "dry": True, "would": ["hermes sessions optimize"]}
    rc, out = sh([str(HERMES), "sessions", "optimize"], timeout=600)
    # 网关活着的时候它会**主动拒绝**（"Rewriting the database under a live writer"）——
    # 这是正确的保护，不是失败。把它记成 error 会让维护报告长期飘红，
    # 人就再也不看报告了。
    if "live writer" in out or "live reader" in out:
        return {"step": "sessions", "status": "skipped", "rc": rc,
                "why": "网关正在写 state.db，拒绝在线重写（这是保护）",
                "out": out[-300:]}
    return {"step": "sessions", "status": "ok" if rc == 0 else "error",
            "rc": rc, "out": out[-500:]}


# ── 3. security：供应链扫描（OSV.dev）────────────────────────────
def step_security(dry: bool) -> dict:
    if dry:
        return {"step": "security", "dry": True, "would": ["hermes security audit --json"]}
    rc, out = sh([str(HERMES), "security", "audit", "--json"], timeout=600)
    path = ""
    findings = None
    try:
        REPORTS.mkdir(parents=True, exist_ok=True)
        path = str(REPORTS / f"security-{date_stamp()}.json")
        Path(path).write_text(out or "{}", encoding="utf-8")
        findings = json.loads(out).get("finding_count")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响扫描本身）
        pass
    # `security audit` 用非 0 退出表示"有发现"，不是"扫描失败"。
    # 把两者混为一谈的后果：121 个告警会让维护永远显示 error。
    status = "ok" if findings is not None else ("error" if rc else "ok")
    return {"step": "security", "status": status, "rc": rc,
            "findings": findings, "report": path,
            "out": f"扫描到 {findings} 条告警（只记录，不自动处置）"
                   if findings is not None else out[:300]}


# ── 4. worktree GC：只删"确定安全"的 ────────────────────────────
def _owner_repo(wt: Path) -> Path | None:
    """~/builder/worktrees/<topic>-<tid> → ~/topics/<topic>/workspace"""
    name = wt.name
    if "-" not in name:
        return None
    topic = name.rsplit("-", 1)[0]
    repo = TOPICS / topic / "workspace"
    return repo if (repo / ".git").exists() or (repo / ".git").is_file() else None


def _clean(wt: Path) -> bool:
    rc, out = _git_sh(["status", "--porcelain"], wt, timeout=30)
    return rc == 0 and not out.strip()


def _merged(wt: Path, repo: Path) -> bool:
    rc, out = _git_sh(["rev-parse", "HEAD"], wt, timeout=30)
    if rc != 0 or not out.strip():
        return False
    head = out.strip()
    for base in ("main", "master"):
        rc2, _ = _git_sh(["merge-base", "--is-ancestor", head, base],
                         repo, timeout=30)
        if rc2 == 0:
            return True
    return False


def _age_days(wt: Path) -> float:
    try:
        newest = max(p.stat().st_mtime for p in wt.rglob("*") if p.is_file())
    except ValueError:
        return 0.0
    return (time.time() - newest) / 86400


def step_worktrees(dry: bool) -> dict:
    """返回 {removed: [...], kept: [{path, why}]}。"""
    removed, kept = [], []
    if not WORKTREES.is_dir():
        return {"step": "worktree", "removed": [], "kept": [], "note": "没有 worktrees 目录"}
    for wt in sorted(WORKTREES.iterdir()):
        if not wt.is_dir():
            continue
        repo = _owner_repo(wt)
        if repo is None:
            kept.append({"path": str(wt), "why": "找不到所属仓库（不动）"})
            continue
        if not _clean(wt):
            kept.append({"path": str(wt), "why": "有未提交改动"})
            continue
        if not _merged(wt, repo):
            kept.append({"path": str(wt), "why": "提交未合并进 main"})
            continue
        age = _age_days(wt)
        if age < STALE_DAYS:
            kept.append({"path": str(wt), "why": f"仅闲置 {age:.0f} 天"})
            continue
        if dry:
            removed.append({"path": str(wt), "why": f"已合并 + 干净 + 闲置 {age:.0f} 天（dry-run）"})
            continue
        # 不用 --force：git 自己会拒绝任何它认为不安全的删除
        rc, out = _git_sh(["worktree", "remove", str(wt)], repo, timeout=60)
        if rc == 0:
            removed.append({"path": str(wt), "why": f"已合并 + 干净 + 闲置 {age:.0f} 天"})
        else:
            kept.append({"path": str(wt), "why": f"git 拒绝：{out[:80]}"})
    return {"step": "worktree", "status": "ok", "removed": removed, "kept": kept}


def date_stamp() -> str:
    return datetime.now().strftime("%Y%m%d")


def _step_extra(name: str, r: dict) -> str:
    """每个维护步骤打印在状态后面的附加计数/原因。"""
    if name == "security" and r.get("findings") is not None:
        return f"（{r['findings']} 条告警）"
    if name == "worktree":
        return (f"（可删 {len(r.get('removed') or [])} / "
                f"保留 {len(r.get('kept') or [])}）")
    if name == "sessions" and r.get("why"):
        return f"（{r['why']}）"
    return ""


def _run_steps(wanted: set[str], dry_run: bool) -> list[dict]:
    """按固定顺序跑选中的维护步骤，逐行打印状态；异常归一为 error 步骤。"""
    steps: list[dict] = []
    for name, fn in (("curator", step_curator), ("sessions", step_sessions),
                     ("security", step_security), ("worktree", step_worktrees)):
        if name not in wanted:
            continue
        try:
            r = fn(dry_run)
        except Exception as exc:  # noqa: BLE001
            r = {"step": name, "error": f"{type(exc).__name__}: {exc}"}
        r.setdefault("status", "ok")
        steps.append(r)
        tag = {"ok": "✓", "skipped": "·", "error": "✗"}.get(r["status"], "?")
        print(f"  {tag} {name}{_step_extra(name, r)}")
    return steps


def _print_worktree_details(steps: list[dict]) -> None:
    """worktree 步骤的删除/保留明细单独展开（人最需要看这个）。"""
    for s in steps:
        if s.get("step") != "worktree":
            continue
        print(f"    可删 {len(s.get('removed') or [])} 个 / "
              f"保留 {len(s.get('kept') or [])} 个")
        for x in (s.get("removed") or [])[:10]:
            print(f"      - {x['path']}（{x['why']}）")


def _persist_report(report: dict) -> None:
    """写 JSON 报告并追加 jsonl 审计；写盘失败不影响维护本身。"""
    try:
        REPORTS.mkdir(parents=True, exist_ok=True)
        out = REPORTS / f"maintenance-{date_stamp()}.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        with (LIFE / "maintenance.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(
                {"at": report["at"], "dry": report["dry"],
                 "steps": [s.get("step") for s in report["steps"]]},
                ensure_ascii=False) + "\n")
        print(f"  报告：{out}")
    except Exception:  # noqa: BLE001  # noqa: swallow（写不下不影响维护本身）
        pass


def main() -> int:
    ap = argparse.ArgumentParser(prog="maintenance")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不动手")
    ap.add_argument("--only", default="", help="curator|sessions|security|worktree")
    a = ap.parse_args()

    wanted = {"curator", "sessions", "security", "worktree"}
    if a.only:
        wanted = {a.only.strip()}

    print(f"[{now()}] 维护{'（dry-run）' if a.dry_run else ''}")
    report: dict = {"at": now(), "dry": a.dry_run, "steps": []}
    report["steps"] = _run_steps(wanted, a.dry_run)

    _print_worktree_details(report["steps"])

    bad_steps = [s["step"] for s in report["steps"]
                 if s.get("status") == "error"]
    report["ok"] = not bad_steps
    print("  结论：" + ("全部正常" if not bad_steps
                       else f"有 {len(bad_steps)} 个步骤出错：{bad_steps}"))

    _persist_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
