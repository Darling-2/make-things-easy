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
            lines.append("  evidence: " + CHECKER.describe_evidence(cmds))
            lines.append("  result: " + (verify[:600] or "(empty)"))
        elif row.get("status") == "completed":
            lines.append("  commands: (none declared) — verify=not_required；"
                         "无程序化验收命令，不能视为已验证")
        else:
            lines.append("  commands: (none declared) — "
                         + (verify[:600] or "未运行"))
    return _cap("\n".join(lines) or "(no task results)", limit)


def _task_diff_text(wt: Path, stage_rows: list[dict], *, limit: int = 3200) -> str:
    """Committed per-task diffs; `git diff HEAD` is empty after task commits.

    预算按提交公平分配：先给每个提交一份份额（pool // n），没用完的份额
    再按顺序补给被截断的提交。原来单趟先到先得，前面的任务把预算吃光后，
    后面的任务只剩一句"超出预算未展开"——检查者看不到它们改了什么。
    """
    items: list[tuple[str, str]] = []       # (task_id, body)
    for row in stage_rows:
        commit = str(row.get("commit") or "").strip()
        if not commit:
            continue
        res = GITCMD.run(["show", "--format=", "--no-ext-diff", "--unified=3", commit],
            cwd=str(wt), capture_output=True, text=True)
        if getattr(res, "returncode", 1) != 0:
            body = f"# task {row.get('task_id')}: 读不到提交 {commit[:12]} 的 diff"
        else:
            body = (getattr(res, "stdout", "") or "").strip()
            if not body:
                continue
            body = f"# task {row.get('task_id')} commit {commit[:12]}\n{body}"
        items.append((str(row.get("task_id") or "?"), body))
    if not items:
        return ""
    n = len(items)
    headers = [f"\n--- diff {i + 1} ---\n" for i in range(n)]
    pool = max(0, limit - sum(len(h) for h in headers))
    alloc = [min(len(body), pool // n) for _tid, body in items]
    left = pool - sum(alloc)
    for i, (_tid, body) in enumerate(items):
        if left <= 0:
            break
        need = len(body) - alloc[i]
        if need <= 0:
            continue
        extra = min(need, left)
        alloc[i] += extra
        left -= extra
    chunks: list[str] = []
    skipped = 0
    for i, (_tid, body) in enumerate(items):
        if alloc[i] <= 0:
            skipped += 1
            continue
        if alloc[i] < len(body):
            piece = body[:max(0, alloc[i] - 30)] + "\n…[diff truncated]"
        else:
            piece = body
        chunks.append(headers[i] + piece)
    if skipped:
        chunks.append(f"\n…另有 {skipped} 个提交的 diff 超出审查材料预算，未展开")
    return "".join(chunks).strip()


def _phase2_verify(text: str) -> str:
    """Extract the Verify Output section from a Phase 2 deliverable."""
    body = str(text or "")
    if "## Verify Output" not in body:
        return "(Phase 2 Deliverable 缺少 Verify Output 节)"
    return body.split("## Verify Output", 1)[1].split("## Diff", 1)[0].strip()
