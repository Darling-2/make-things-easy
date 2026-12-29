"""生成式 holdout 的显式降级与失败判据仲裁（从 quad_runner 拆出）。

只负责两条窄路径：
  · `degrade_holdout`：生成/复核失败时把 topic 私有 holdout 记录与 unit
    事件同源落账（`unit.holdout.degraded`），不编造命令；
  · `maybe_arbitrate_holdout`：F1 干净快照复验失败可归因于 holdout 断言
    与任务书矛盾时，请独立 checker 上下文仲裁，**只允许删除**判错命令
    （`task_brief.amend_generated_holdout` 禁止新增/改写），再重跑终审。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from agent_stack.flow import task_brief as TB
from agent_stack.flow.quad_context import (
    QuadBudgetExceeded, QuadContext, QuadPauseRequested, _call_llm,
)
from agent_stack.store.jsonio import atomic_json, read_json

if TYPE_CHECKING:  # pragma: no cover
    from agent_stack.contracts.unit import QuadUnit


def _read_json(path, default=None):
    return read_json(path, default, errors="replace")


def _write_json(path, d: dict) -> None:
    atomic_json(path, d, indent=2, sort_keys=True, trailing_newline=True)


HOLDOUT_ARBITRATION_JSON = "holdout_arbitration.json"


def _failed_holdout_indices(final_verify: dict) -> list[int]:
    """终审复验失败行 → 生成式 holdout 命令序号列表。

    新记录的行带 ``holdout_index``（collect_verify_commands 按原始 holdout
    列表编号；与 plan 命令重复的 holdout 命令保留 plan 归属、没有该行，
    但其余行的编号不偏移）。旧记录没有该字段时按 holdout 行顺序回退计数。
    holdout 失败行按设计不带原文/detail。
    """
    out: list[int] = []
    legacy_idx = 0
    for row in (final_verify.get("commands") or []):
        if not isinstance(row, dict) or row.get("source") != "holdout":
            continue
        raw_idx = row.get("holdout_index")
        if (isinstance(raw_idx, int) and not isinstance(raw_idx, bool)
                and raw_idx >= 0):
            idx = raw_idx
        else:
            idx = legacy_idx
        legacy_idx += 1
        if (not row.get("ok") and not row.get("env_failure")
                and not row.get("censored")):
            out.append(idx)
    return list(dict.fromkeys(out))


def _arbitration_meta(ctx: QuadContext,
                      topic: str) -> tuple[Path, dict]:
    meta_path = ctx.topics.dir(topic) / HOLDOUT_ARBITRATION_JSON
    meta = _read_json(meta_path, {}) if meta_path.exists() else {}
    return meta_path, meta if isinstance(meta, dict) else {}


def _arbitration_prompt(u: QuadUnit, brief_text: str, failed_idx: list[int],
                        cmds: list) -> str:
    numbered = "\n".join(f"[{i}]\n{cmd}" for i, cmd in enumerate(cmds))
    return (
        "你是独立 holdout 仲裁者，与 executor/复核者隔离。下面这些隐藏"
        "验收命令在终审干净快照复验中失败（执行者始终看不到它们）；"
        "交付物已通过其它确定性检查。请逐条判断：失败是因为产物未达标，"
        "还是命令本身的断言与任务书矛盾/超出任务书规定/期望值算错。\n"
        f"目标：{u.goal}\n"
        "【任务书（交付合同，唯一判准）】\n" + brief_text
        + f"\n【复验失败的命令序号】{failed_idx}\n"
        "【全部 holdout 命令（编号）】\n" + numbered + "\n\n"
        "审查方法：对失败序号对应的每条命令，逐个 assert 按任务书规则"
        "重新计算（并列/等长取哪个、先后、大小写、空白、排序、空输入、"
        "异常、输出格式）；任务书没有唯一规定的期望值视为越界。"
        "只有确证断言与任务书矛盾才列入 reject_indexes；无法确证或"
        "产物可能只是没做到时不要剔除。\n"
        '只输出 JSON：{"verdict":"holdout_wrong|holdout_right",'
        '"reject_indexes":[0],"why":"逐条重算依据"}'
    )


def _rejected_indexes(raw_idx: list, cmds: list,
                      failed_idx: list[int]) -> set[int]:
    bad: set[int] = set()
    for raw in raw_idx:
        try:
            idx = int(raw)
        except (TypeError, ValueError):  # noqa: swallow（坏索引忽略，不据此删命令）
            continue
        if 0 <= idx < len(cmds) and idx in failed_idx:
            bad.add(idx)
    return bad


def _amend_and_record(ctx: QuadContext, u: QuadUnit, TB, cmds: list,
                      bad: set[int], failed_idx: list[int], res: dict,
                      verdict: str, meta: dict, meta_path: Path) -> bool:
    kept = [cmd for i, cmd in enumerate(cmds) if i not in bad]
    try:
        amended = TB.amend_generated_holdout(
            ctx.topics, ctx.topic, kept,
            reason="arbitration_rejected_all",
            arbitration={"removed_indexes": sorted(bad),
                         "failed_indexes": failed_idx,
                         "why": str(res.get("why") or "")[:400]})
    except Exception:  # noqa: BLE001 # noqa: swallow（修正落盘失败按不可用处理，不阻断走原打回）
        return False
    meta.update({"done": not kept, "last_verdict": verdict,
                 "removed_indexes": sorted(bad),
                 "remaining": len(amended.get("commands") or [])})
    _write_json(meta_path, meta)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.holdout.arbitrated",
        "verdict": verdict,
        "removed": len(bad),
        "remaining": len(amended.get("commands") or []),
        "degraded": bool(amended.get("degraded")),
        "sha256": str(amended.get("sha256") or "")})
    return not amended.get("degraded")


def _arbitration_context(ctx: QuadContext, final_verify: dict):
    """仲裁前置资格检查；不满足返回 None，否则返回 (TB, cmds, failed_idx,
    meta_path, meta)。本函数只读 meta，不递增 attempts。"""
    from agent_stack.flow import task_brief as TB
    if not isinstance(final_verify, dict) or not final_verify:
        return None
    failed_idx = _failed_holdout_indices(final_verify)
    if not failed_idx:
        return None
    holdout = TB.load_holdout(ctx.topics, ctx.topic)
    if str(holdout.get("source") or "") != "generated_verify":
        return None
    cmds = list(holdout.get("commands") or [])
    if not cmds:
        return None
    meta_path, meta = _arbitration_meta(ctx, ctx.topic)
    attempts = int(meta.get("attempts") or 0)
    if meta.get("done") or attempts >= 2:
        return None
    return TB, cmds, failed_idx, meta_path, meta


def _invoke_arbitrator(ctx: QuadContext, u: QuadUnit, prompt: str,
                        kw: dict):
    """调用仲裁 LLM；暂停/预算异常原样上抛，其余异常归一为 None。"""
    try:
        return _call_llm(ctx, u, prompt, **kw)
    except (QuadPauseRequested, QuadBudgetExceeded):
        raise
    except Exception:  # noqa: BLE001 # noqa: swallow（仲裁失败按不可用处理，走原打回）
        return None


def _mark_arbitration_done(meta_path, meta: dict, last_verdict: str) -> None:
    """终结本次仲裁（done=True 并记录最后裁决），落盘。"""
    meta["done"] = True
    meta["last_verdict"] = last_verdict
    _write_json(meta_path, meta)


def _maybe_arbitrate_holdout(ctx: QuadContext, u: QuadUnit,
                             final_verify: dict) -> bool:
    """F1 失败归属 holdout 时做一次独立仲裁，剔除与任务书矛盾的断言。

    背景：生成式 holdout 一次承诺后不可改，若其中一条断言写错（与任务书
    矛盾），executor 看不到判据只能空转改报告直到 rounds 耗尽。仲裁者是
    独立 checker 上下文，只读任务书 + 编号命令 + 失败序号，逐字重算；
    判 holdout_wrong 时**只允许删除**被判错的命令（amend_generated_holdout
    不允许新增/改写），然后返回 True 让 F1 重跑终审（不烧 F1 轮次）。
    判 holdout_right / 不可用 / 无有效索引时返回 False，走既有打回。
    同一 topic 最多仲裁 2 次（attempts），防反复烧调用。
    """
    from agent_stack.flow.quad_plan_views import _brief_text, _producer_families
    eligible = _arbitration_context(ctx, final_verify)
    if eligible is None:
        return False
    TB, cmds, failed_idx, meta_path, meta = eligible
    meta["attempts"] = int(meta.get("attempts") or 0) + 1
    _write_json(meta_path, meta)
    brief_text = _brief_text(ctx, limit=1800) or "（无）"
    prompt = _arbitration_prompt(u, brief_text, failed_idx, cmds)
    kw = {"kind": "holdout_arbitration", "agent": "checker",
          "timeout": 150, "max_tokens": 2048}
    excluded = _producer_families([ctx.planner_model])
    if excluded:
        kw["exclude_family"] = excluded
    res = _invoke_arbitrator(ctx, u, prompt, kw)
    if res is None:
        return False
    if (not isinstance(res, dict) or res.get("verdict") == "error"
            or res.get("error")):
        return False
    verdict = str(res.get("verdict") or "").strip().lower()
    raw_idx = res.get("reject_indexes")
    if verdict != "holdout_wrong" or not isinstance(raw_idx, list):
        _mark_arbitration_done(meta_path, meta, verdict or "invalid")
        return False
    bad = _rejected_indexes(raw_idx, cmds, failed_idx)
    if not bad:
        _mark_arbitration_done(meta_path, meta, "no_valid_index")
        return False
    return _amend_and_record(ctx, u, TB, cmds, bad, failed_idx, res, verdict,
                             meta, meta_path)


def _degrade_holdout(ctx: QuadContext, u: QuadUnit, reason: str) -> dict:
    """生成式 holdout 显式降级：topic 私有记录 + unit 事件同源落账。"""
    from agent_stack.flow import task_brief as TB
    out = TB.mark_holdout_degraded(ctx.topics, ctx.topic, reason)
    ctx.store.append_event(u.unit_id, {
        "event": "unit.holdout.degraded",
        "count": 0,
        "sha256": str(out.get("sha256") or ""),
        "source": "generated_verify",
        "reason": str(out.get("reason") or reason)})
    return out
