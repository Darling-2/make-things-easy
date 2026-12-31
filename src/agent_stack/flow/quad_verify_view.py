"""Quad 执行产物的验收视图与 diff 摘要（F1 从 quad_runner 小步拆出的子域）。

从 flow/quad_runner.py 原样搬出（行为等价，逐行未改逻辑）：
  `_cap` / `_stage_view` / `_verify_output` / `_task_diff_text` / `_phase2_verify`
——都是「把 task 执行结果压成给检查者/汇总者看的材料」的纯函数（除
`_task_diff_text` 跑一次 `git show` 读提交 diff）。

`quad_runner.py` 在文件头 re-export 这五个名字（`from ...quad_verify_view import ...`），
`QR._task_diff_text(...)` 等既有引用路径与 patch 面保持不变。

依赖方向：flow(6) → ports(0)（GITCMD）、ops(4)（CHECKER，函数内延迟 import）。
"""

from __future__ import annotations

import re

from pathlib import Path

from agent_stack.ports import gitcmd as GITCMD


def _cap(text, limit: int) -> str:
    """Bounded material section; keeps the head, which is what checkers read."""
    body = str(text or "")
    if len(body) <= limit:
        return body
    return body[:max(0, limit - 24)] + "\n…（已截断，完整内容见节点文件）"


def _stage_view(stage_rows: list[dict]) -> list[dict]:
    """Compact task-run rows for prompts; full rows stay in task_runs.json."""
    return [{
        "task_id": row.get("task_id"),
        "kind": row.get("kind"),
        "status": row.get("status"),
        "verify_ok": row.get("verify_ok"),
        "committed": row.get("committed"),
        "commit": str(row.get("commit") or "")[:64],
        "base_ref": str(row.get("base_ref") or "")[:64],
        "model": str(row.get("model") or "")[:120],
        "verify": str(row.get("verify") or "")[:1200],
        "output": str(row.get("output") or "")[:800],
        "policy_rejected": bool(row.get("policy_rejected")),
    } for row in stage_rows]


def _verify_output(stage_rows: list[dict], tasks: list[dict],
                   *, limit: int = 2200) -> str:
    from agent_stack.ops import checker as CHECKER
    specs = {t.get("id"): t for t in tasks if isinstance(t, dict)}
    lines: list[str] = []
    for row in stage_rows:
        tid = str(row.get("task_id") or "")
        spec = specs.get(tid) or {}
        cmds = [str(c) for c in (spec.get("verify_commands") or []) if str(c).strip()]
        verify = str(row.get("verify") or "")
        lines.append(
            f"- {tid} [{row.get('kind') or spec.get('kind') or '?'}] "
            f"status={row.get('status')} verify_ok={row.get('verify_ok')} "
            f"committed={row.get('committed')} "
            f"commit={str(row.get('commit') or '')[:12] or '-'}")
        if cmds:
            lines.append("  commands: " + " ; ".join(cmds))
            # 证据强度（none/weak/ok）是既有判定口径：恒真/空声明必须让
            # 检查者看见，而不是与普通命令一样只列个命令字符串。
            lines.append("  evidence: " + CHECKER.describe_evidence(
                cmds, changed_files=row.get("changed_files") or []))
            lines.append("  result: " + (verify[:600] or "(empty)"))
        elif row.get("status") == "completed":
            lines.append("  commands: (none declared) — verify=not_required；"
                         "无程序化验收命令，不能视为已验证")
        else:
            lines.append("  commands: (none declared) — "
                         + (verify[:600] or "未运行"))
    return _cap("\n".join(lines) or "(no task results)", limit)


def _diff_budget_text(commits: list[tuple[str, str, list[str]]],
                      limit: int) -> str:
    """按「提交 → 文件」两级公平分配 diff 预算并拼回可读文本。"""
    if not commits:
        return ""
    headers = [f"\n--- diff {i + 1} ---\n# task {tid} commit {sha}\n"
               for i, (tid, sha, _chunks) in enumerate(commits)]
    pool = max(0, limit - sum(len(h) for h in headers))
    flat: list[tuple[int, int]] = []
    for ci, (_tid, _sha, chunks) in enumerate(commits):
        for fi in range(len(chunks)):
            flat.append((ci, fi))
    if not flat:
        return ""
    alloc = [min(len(commits[ci][2][fi]), pool // len(flat))
             for ci, fi in flat]
    left = pool - sum(alloc)
    for idx, (ci, fi) in enumerate(flat):
        if left <= 0:
            break
        body = commits[ci][2][fi]
        need = len(body) - alloc[idx]
        if need <= 0:
            continue
        extra = min(need, left)
        alloc[idx] += extra
        left -= extra
    per_commit: dict[int, list[str]] = {}
    skipped: dict[int, int] = {}
    for idx, (ci, fi) in enumerate(flat):
        body = commits[ci][2][fi]
        if alloc[idx] <= 0:
            skipped[ci] = skipped.get(ci, 0) + 1
            continue
        if alloc[idx] < len(body):
            piece = body[:max(0, alloc[idx] - 30)] + "\n…[diff truncated]"
        else:
            piece = body
        per_commit.setdefault(ci, []).append(piece)
    out: list[str] = []
    for ci, (_tid, _sha, chunks) in enumerate(commits):
        pieces = per_commit.get(ci)
        if not pieces:
            out.append(headers[ci].rstrip("\n")
                       + f"\n…该提交 {len(chunks)} 个文件的 diff 超出审查材料预算，未展开")
            continue
        body = "\n".join(pieces)
        if skipped.get(ci):
            body += f"\n…另有 {skipped[ci]} 个文件的 diff 超出审查材料预算，未展开"
        out.append(headers[ci] + body)
    return "".join(out).strip()


def _row_write_paths(row: dict) -> list[str]:
    """合并 write_set 与 changed_files 去重后的路径（保持出现顺序）。"""
    paths: list[str] = []
    for key in ("write_set", "changed_files"):
        raw_paths = row.get(key)
        if not isinstance(raw_paths, (list, tuple)):
            continue
        for value in raw_paths:
            text = str(value or "").strip()
            if text and text not in paths:
                paths.append(text)
    return paths


def _fetch_commit_diff(wt: Path, commit: str, base: str,
                      paths: list[str]) -> tuple[str, str, bool]:
    """取一个提交的 diff；返回 (raw, label, show_failed)。

    返工任务优先 base..commit 的累计 diff；base 不可用或为空时退回单提交
    `git show`。show 失败时 show_failed=True（调用方记一条读不到说明）。
    """
    label = commit[:12]
    raw = ""
    if base and paths and base != commit:
        res = GITCMD.run(
            ["diff", "--no-ext-diff", "--unified=3", base, commit, "--", *paths],
            cwd=str(wt), capture_output=True, text=True)
        if getattr(res, "returncode", 1) == 0:
            raw = (getattr(res, "stdout", "") or "").strip()
            if raw:
                label = f"{base[:12]}..{commit[:12]}"
    if not raw:
        res = GITCMD.run(["show", "--format=", "--no-ext-diff", "--unified=3", commit],
            cwd=str(wt), capture_output=True, text=True)
        if getattr(res, "returncode", 1) != 0:
            return "", label, True
        raw = (getattr(res, "stdout", "") or "").strip()
    return raw, label, False


def _task_diff_text(wt: Path, stage_rows: list[dict], *, limit: int = 3200) -> str:
    """Committed per-task diffs; `git diff HEAD` is empty after task commits.

    预算按「提交 → 文件」两级公平分配：先保证每个提交里的每个文件都有
    份额，再用剩余预算补给被截断的大文件。原来只在提交间分配，一个
    任务提交了多个文件时，按路径排序靠前的 REPORT.md 会吃光整段预算，
    检查者完全看不到代码/测试 diff（真实 e2e 2026-12-28：E1 因此把
    evidence_coverage 压到 0.72 触发返工）。
    """
    commits: list[tuple[str, str, list[str]]] = []
    for row in stage_rows:
        commit = str(row.get("commit") or "").strip()
        if not commit:
            continue
        tid = str(row.get("task_id") or "?")
        # 返工任务必须展示从原基线到最新提交的累计 diff：只看最后一次
        # 提交会把之前已落下的代码/测试隐藏掉，验收者看不到任务全貌。
        # 限制在该任务声明的 write_set + 实际 changed_files，避免把
        # 期间其他 task 合并进来的改动算到本任务头上。
        base = str(row.get("original_base_ref") or row.get("base_ref") or "").strip()
        paths = _row_write_paths(row)
        raw, label, show_failed = _fetch_commit_diff(wt, commit, base, paths)
        if show_failed:
            commits.append((tid, label, [f"# task {tid}: 读不到提交 {commit[:12]} 的 diff"]))
            continue
        if not raw:
            continue
        chunks = [c for c in re.split(r"(?m)(?=^diff --git )", raw) if c.strip()]
        commits.append((tid, label, chunks if chunks else [raw]))
    return _diff_budget_text(commits, limit)


def _cumulative_diff_text(wt: Path, stage_rows: list[dict], paths: list[str],
                          *, limit: int = 3200) -> str:
    """从本 Unit 最早基线到当前 HEAD 的累计 diff（只看指定交付路径）。

    C3 汇总审查要判断“整条链是否真的交付了”，只看最后一次返工提交的
    增量 diff 看不到之前落下的代码/报告；真实 e2e 2026-12-28 中 C3 因
    材料只见报告/清单不见完整改动，把 evidence_coverage 压到 0.65 触发
    单家族降级返工。
    """
    bases = [str(row.get("base_ref") or "").strip()
             for row in stage_rows if str(row.get("base_ref") or "").strip()]
    clean_paths = [str(p).strip() for p in paths if str(p).strip()]
    if not bases or not clean_paths:
        return ""
    base = ""
    for ref in bases:
        if not base:
            base = ref
            continue
        anc = GITCMD.run(["merge-base", "--is-ancestor", ref, base],
                         cwd=str(wt), capture_output=True, text=True)
        if getattr(anc, "returncode", 1) == 0:
            base = ref
    res = GITCMD.run(["diff", "--no-ext-diff", "--unified=3", base, "HEAD", "--",
                      *clean_paths], cwd=str(wt), capture_output=True, text=True)
    if getattr(res, "returncode", 1) != 0:
        return ""
    raw = (getattr(res, "stdout", "") or "").strip()
    if not raw:
        return ""
    chunks = [c for c in re.split(r"(?m)(?=^diff --git )", raw) if c.strip()]
    return _diff_budget_text([("all", f"{base[:12]}..HEAD", chunks or [raw])], limit)

def _phase2_verify(text: str) -> str:
    """Extract the Verify Output section from a Phase 2 deliverable."""
    body = str(text or "")
    if "## Verify Output" not in body:
        return "(Phase 2 Deliverable 缺少 Verify Output 节)"
    return body.split("## Verify Output", 1)[1].split("## Diff", 1)[0].strip()
