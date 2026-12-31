"""Arena / Best-of-N：便宜模型多候选，按可执行验证与盲测选择优胜者（纯函数，不调模型）。"""
from __future__ import annotations

import os
import random

SCHEMA = "arena_v1"
MAX_K = 5
_K_ENV = "AGENT_STACK_ARENA_K"
_JUDGE_ENV = "AGENT_STACK_ARENA_JUDGE"
_EXPERIMENT_ENV = "AGENT_STACK_ARENA_ALLOW_EXPERIMENT"
_LENSES = (
    "先写/复跑最小可失败验证，再做最小改动，最后用证据收口。",
    "先读现有实现与接口边界，尽量复用；只改必须改的地方并用 verify 自证。",
    "先列出边界条件和失败路径，再实现并逐条用 verify 证明。",
    "从用户可见行为出发跑通端到端路径，再回头整理实现。",
    "先检查与相邻模块的耦合与兼容约束，再做最小一致改动。",
)


def experiment_enabled(env=None) -> bool:
    environment = os.environ if env is None else env
    return environment.get(_EXPERIMENT_ENV) == "1"


def requested_k(task: dict, role: str, environ=None) -> int:
    """返回本 task 的候选数；不满足门槛时一律 1（不加 K）。"""
    env = os.environ if environ is None else environ
    if not experiment_enabled(env):
        return 1
    if str(role or "") != "executor":
        return 1
    cmds = [str(c).strip() for c in (task.get("verify_commands") or [])
            if str(c).strip()]
    if not cmds:
        return 1
    raw = task.get("arena_k")
    if raw is None:
        raw = env.get(_K_ENV, "")
    try:
        k = int(raw or 0)
    except (TypeError, ValueError):  # noqa: swallow（arena_k 脏值按未开启处理，退回单候选）
        return 1
    if k < 2:
        return 1
    from agent_stack.flow import plan_check as PC
    if all(PC.toothless_verify(c) for c in cmds):
        return 1
    return min(k, MAX_K)


def lenses(k: int) -> list[str]:
    return [_LENSES[i % len(_LENSES)] for i in range(max(1, int(k or 1)))]


def blind_order(labels, seed="") -> list[str]:
    out = [str(x) for x in labels]
    random.Random(str(seed or "")).shuffle(out)
    return out


def _changed_count(row: dict) -> int:
    files = row.get("changed_files")
    if isinstance(files, (list, tuple, set)):
        return len(files)
    try:
        return int(row.get("changed_count") or 0)
    except (TypeError, ValueError):  # noqa: swallow（changed_count 脏值按 0，选择仍由 verify_ok 过滤）
        return 0


def anonymous_view(candidates, seed="") -> list[dict]:
    """去标识视图：只暴露 display 序号、verify_ok、改动文件数，不含模型/分支。"""
    labels = [str(c.get("label") or "") for c in candidates]
    order = blind_order(labels, seed)
    by = {str(c.get("label") or ""): c for c in candidates}
    out: list[dict] = []
    for i, label in enumerate(order):
        row = by.get(label) or {}
        out.append({
            "display": chr(ord("A") + i) if i < 26 else f"X{i}",
            "verify_ok": bool(row.get("verify_ok")),
            "changed_files_count": _changed_count(row),
            "summary": str(row.get("summary") or "")[:600],
        })
    return out


def judge_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(_JUDGE_ENV, "")).strip().lower() in {
        "1", "true", "yes", "on"}


def build_judge_prompt(view, *, goal: str = "") -> str:
    """给盲测裁判的提示：只见匿名 display，不看模型/分支；严格输出 JSON。"""
    import json
    rows = [{k: row.get(k) for k in
             ("display", "verify_ok", "changed_files_count", "summary")}
            for row in (view or []) if isinstance(row, dict)]
    return (
        "你是盲测裁判。以下候选已匿名（只有 display 代号，没有模型/生产者身份），"
        "且都通过同一套可执行验收。请只依据用户目标、证据与改动范围，"
        "选出更优候选（若难分高下优先改动更小、证据更清楚者）。\n"
        + (f"任务目标：{str(goal)[:800]}\n" if goal else "")
        + "候选：" + json.dumps(rows, ensure_ascii=False)
        + '\n只输出 JSON：{"display":"A","why":"一句话理由"}'
    )


def _arena_rows(candidates) -> list[dict]:
    """候选白名单行（只收 dict）。"""
    return [c for c in (candidates or []) if isinstance(c, dict)]


def _arena_survivors(rows: list[dict]):
    """按 verify_ok 分幸存/淘汰；返回 (survivors, rejected_labels)。"""
    survivors = [c for c in rows if c.get("verify_ok")]
    rejected = [str(c.get("label") or "") for c in rows if not c.get("verify_ok")]
    return survivors, rejected


def _arena_apply_judge(judge, survivors, seed, winner):
    """用盲测裁判结果替换默认胜者；返回 (winner, judge_used)。"""
    picked, used = _judge_pick(judge, survivors, seed)
    return (picked if picked is not None else winner), used


def _arena_rank(survivors: list[dict]) -> list[dict]:
    """幸存者排序：改动文件少优先，label 决胜。"""
    return sorted(survivors, key=lambda c: (_changed_count(c),
                                            str(c.get("label") or "")))


def _judge_pick(judge, survivors: list[dict], seed: str):
    """盲测裁判改判：只喂匿名视图；返回 (改判候选|None, judge_used)。"""
    view = anonymous_view(survivors, seed)
    display_to_label = {}
    labels_s = [str(c.get("label") or "") for c in survivors]
    ordered = blind_order(labels_s, seed)
    for i, label in enumerate(ordered):
        display_to_label[chr(ord("A") + i) if i < 26 else f"X{i}"] = label
    try:
        picked = str(judge(view) or "").strip().upper()
    except Exception:  # noqa: BLE001  # noqa: swallow（裁判失败回退执行排序，不阻塞选择）
        picked = ""
    if picked not in display_to_label:
        return None, False
    by_label = {str(c.get("label") or ""): c for c in survivors}
    return by_label.get(display_to_label[picked]), True


def select(candidates: list[dict], *, judge=None, seed: str = "") -> dict:
    """执行结果优先选幸存者（verify_ok→改动文件少→label）；judge 只看到匿名视图，异常回退排序。"""
    rows = _arena_rows(candidates)
    labels = [str(c.get("label") or "") for c in rows]
    order = blind_order(labels, seed)
    survivors, rejected = _arena_survivors(rows)
    result = {"schema": SCHEMA, "winner": None, "winner_label": "",
              "survivors": [str(c.get("label") or "") for c in survivors],
              "rejected": rejected, "blind_order": order,
              "judge_used": False, "rank_by": "verify_ok+min_changed_files"}
    if not survivors:
        result["reason"] = "all_failed"
        return result
    winner = _arena_rank(survivors)[0]
    if judge is not None:
        winner, result["judge_used"] = _arena_apply_judge(
            judge, survivors, seed, winner)
    result["winner"] = winner
    result["winner_label"] = str(winner.get("label") or "")
    return result


__all__ = ["SCHEMA", "MAX_K", "_K_ENV", "_JUDGE_ENV", "_EXPERIMENT_ENV",
           "experiment_enabled", "requested_k", "lenses", "blind_order",
           "anonymous_view", "judge_enabled",
           "build_judge_prompt", "select"]
