"""outcome.py — "这次算不算成功"的唯一定义。

为什么需要它
------------
2026-11-01 实测的两个 bug 有同一个根因：**没有一个地方定义"成功"**。

1. `life.run()` 的成功路径返回 `{"stage": "done", ...}`，**没有 `ok` 字段**；
   `conductor` 用 `r.get("ok")` 判，拿到 `None` → 走失败分支。
   于是"合并了 skills/daily-refresh"的那一轮，日志里是
   `✗ done 未通过（连续 1/3）`——成功被记成失败，还计入三振。
2. `pipeline.run()` 用 `int rc`（0/1/2/3）表达结果，`life` 又把它翻译成
   `stage/ok`，`conductor` 再翻译成"完成/失败/让路"。三次翻译，每次都可能错。

现在：所有返回走 `make()`，`ok` 由 `stage` 推导，调用方不能漏；
`is_success()` 是唯一判据，兼容旧格式（没有 ok 的字典按 stage 推）。

三条口径
--------
- **SUCCESS**：真的推进了。只有这四个。
- **NOT_FAILURE**：没推进，但**不是系统的错**（需要人 / 没活 / 预算 / 上游挂了 / 没验成 / 部分完成）。
  这些不计入三振——把 502 记成"审查没过"会让推进器在免费额度抖动时停摆。
- 其余（propose / error / 未知）：真失败，计入 `fails`。

本文件在冻结区（`config/frozen.json`）。能改它就能改"什么叫成功"，
等于让被审计者修改审计标准。
"""

from __future__ import annotations

# 全部合法阶段。新增阶段必须同时更新这里、conductor 的分支、和 tests/test-contract.py。
STAGES = frozenset({
    # ── 成功 ──
    "done",          # 自改路径落地（或 dry-run）
    "project",       # 项目流水线跑完
    "curiosity",     # 好奇产出了知识/假设
    "hypothesis",    # 假设验证完成
    # ── 不算成功，也不算失败 ──
    "manual",        # 这件事该人来（冻结区/需特权/需决策）
    "idle",          # 没活可做
    "budget",        # 当日预算用完
    "deferred",      # 人在用，让路
    "infra",         # 上游/审计没跑成（不是产物的问题）
    "untested",      # 试了但没能验
    "partial",       # 部分任务合并了、部分没过
    # ── 失败 ──
    "propose",       # 提案阶段失败
    "error",         # 未分类异常
})

SUCCESS = frozenset({"done", "project", "curiosity", "hypothesis"})
NOT_FAILURE = frozenset({"manual", "idle", "budget", "deferred",
                         "infra", "untested", "partial"})


def make(stage: str, *, ok: bool | None = None, **fields) -> dict:
    """构造一个返回结果。**所有路径都必须走这里**，不要手写 dict。

    `ok` 默认由 stage 推导；显式传入只在"stage 是成功类但实际没成"时用
    （例如 dry-run 或产物为空）。
    """
    s = str(stage or "").strip()
    if s not in STAGES:
        # 拼错 stage 会让 conductor 的分支全部落空，静默当成"未知"。
        # 这里直接炸，让错误在测试或第一轮就暴露，而不是半夜悄悄空转。
        raise ValueError(f"未知 stage：{s!r}（合法值见 outcome.STAGES）")
    if ok is None:
        ok = s in SUCCESS
    out = {"stage": s, "ok": bool(ok)}
    out.update(fields)
    return out


def stage(r: dict) -> str:
    """取 stage，永不抛异常。"""
    return str((r or {}).get("stage") or "")


def normalize(r: dict) -> dict:
    """把一个裸 dict 补齐成合格结果。

    给"历史代码里手写的 return {"stage": ...}"用：只要有一个**单一入口**
    调它（`life.run`），所有内部返回就都被收口了，不必逐处改。
    新增代码仍然应该直接调 `make()`。
    """
    if not isinstance(r, dict):
        return make("error", ok=False, reason=f"返回值不是 dict：{type(r).__name__}")
    s = stage(r)
    out = dict(r)
    if s not in STAGES:
        out["_bad_stage"] = s
        out["stage"] = "error"
        out.setdefault("reason", f"非法 stage：{s!r}")
        out["ok"] = False
        return out
    # ok 一律重算：手写的 ok 可能与 stage 矛盾（历史 bug 正是这么来的）
    out["ok"] = bool(r.get("ok", True)) and s in SUCCESS
    return out


def is_success(r: dict) -> bool:
    """唯一判据。兼容没有 ok 的旧返回（按 stage 推）。"""
    s = stage(r)
    if "ok" in (r or {}):
        return bool(r["ok"]) and s in SUCCESS
    return s in SUCCESS


def is_failure(r: dict) -> bool:
    """既不是成功、也不在"不算失败"清单里 → 真失败。"""
    s = stage(r)
    if s in SUCCESS:
        return not is_success(r)
    return s not in NOT_FAILURE


def is_noop(r: dict) -> bool:
    """没推进但不算失败（conductor 用来决定"退避还是换下一件"）。"""
    return stage(r) in NOT_FAILURE


def validate(r: dict) -> list[str]:
    """返回违规项，空列表表示合格。给测试和 doctor 用。"""
    problems: list[str] = []
    if not isinstance(r, dict):
        return [f"结果不是 dict：{type(r).__name__}"]
    s = stage(r)
    if s not in STAGES:
        problems.append(f"stage 不合法：{s!r}")
    if "ok" not in r:
        problems.append(f"缺少 ok 字段（stage={s}）")
    elif not isinstance(r["ok"], bool):
        problems.append(f"ok 不是布尔（stage={s}, ok={r['ok']!r}）")
    elif bool(r["ok"]) and s not in SUCCESS:
        problems.append(f"ok=True 但 stage={s} 不属于成功类")
    elif not bool(r["ok"]) and s in SUCCESS and s != "done":
        problems.append(f"ok=False 但 stage={s} 属于成功类")
    return problems


def summary(r: dict) -> str:
    """一行摘要，给日志用。"""
    s = stage(r) or "?"
    tag = "✓" if is_success(r) else ("·" if is_noop(r) else "✗")
    why = r.get("reason") or r.get("error") or r.get("note") or ""
    return f"{tag} {s}" + (f"：{str(why)[:80]}" if why else "")
