"""per-topic 工作流画像 —— 默认工作流之上的自设计层。

设计口径（用户 2026-11-11/12）
------------------------------
相位骨架（PLANNING→…→FINAL_REVIEW→CLOSED）、合并闸、冻结区、P0 准入
是**默认工作流**，任何画像都不许替换。规划者可以在计划 JSON 里声明
`"workflow"` 段，按项目调的只是**强度**，不是形状：

  · review_depth_min   终审深度下限（三键，只能 ≥ 全局 REVIEW_DEPTH）
  · final_rounds       终审重审上限（1..4）
  · wave_max_parallel  波内并行上界（≥0；0=不限制，上界仍归 capacity）

没有声明就是默认；文件缺失/损坏/键不认识都必须退回默认——**读取永不抛**
（画像是一条增强，不是一条依赖）。

边界（不变量写死在这里，不进配置面板）
--------------------------------------
  · 终审不能关：它是交付前最后一道独立评审；
  · 深度下限只能抬不能降（浅评审骗过终审是 2026-11-07 的实弹事故）；
  · 并行上界只能压不能放（放大的部分永远由 capacity.plan_parallelism 决定）。
"""

from __future__ import annotations

import json
from pathlib import Path

from agent_stack.core.capabilities import REVIEW_DEPTH

FILE = "workflow.json"
#: 终审轮数合法区间（全局默认 2，RANGE 1-6；画像收紧到 1..4）
FINAL_ROUNDS_RANGE = (1, 4)
#: 验证超时可声明区间（秒）。全局默认 120s/条；全量回归这类重验证 12-18
#: 分钟，120s 必死（切片被逼成碎片或验证永远 stalled）。声明方向与深度/
#: 轮数相反——**只能放宽到上限**（可行性，不是质量），低于 60 的声明没有
#: 意义（默认已经够紧），一律抬回 60；上限 1200s（20min）封顶。
VERIFY_TIMEOUT_RANGE = (60, 1200)
_DEPTH_KEYS = ("min_tool_calls", "min_exec", "min_output_tokens")

DEFAULTS: dict = {"review_depth_min": {}, "final_rounds": 0,
                  "wave_max_parallel": 0, "verify_timeout_s": 0}


def _clamp_depth_min(raw: object) -> tuple[dict, list[str]]:
    """深度下限归一：非 dict 丢弃；键只认 REVIEW_DEPTH 的三键；
    值低于全局下限的**自动抬回**（不变量：只能更严），非正整数丢弃。"""
    problems: list[str] = []
    if raw is None:
        return {}, problems
    if not isinstance(raw, dict):
        problems.append("review_depth_min 不是对象，已忽略")
        return {}, problems
    out: dict = {}
    for k, v in raw.items():
        if k not in _DEPTH_KEYS:
            problems.append(f"review_depth_min 有未知键 {k}，已忽略")
            continue
        try:
            n = int(v)
        except (TypeError, ValueError):
            problems.append(f"review_depth_min.{k} 不是整数，已忽略")
            continue
        floor = int(REVIEW_DEPTH[k])
        if n < floor:
            n = floor
        if n <= 0:
            continue
        out[k] = n
    return out, problems


def normalize(wf: object) -> tuple[dict, list[str]]:
    """把声明归一成安全画像。返回 (画像, 问题清单)。

    问题清单只收**类型/未知键**级错误（plan 闸用它拒收并让规划者重报）；
    越界值一律**钳回不变量方向**（深度抬高、轮数收进区间、并行压回 ≥0），
    因为那四个方向都不存在"放宽了也安全"的解释。
    """
    problems: list[str] = []
    if wf is None:
        return dict(DEFAULTS), problems
    if not isinstance(wf, dict):
        return dict(DEFAULTS), ["workflow 不是对象"]
    unknown = [k for k in wf
               if k not in ("review_depth_min", "final_rounds",
                            "wave_max_parallel", "verify_timeout_s")]
    if unknown:
        problems.append("workflow 有未知键：" + "、".join(map(str, unknown[:4])))
    depth, probs = _clamp_depth_min(wf.get("review_depth_min"))
    problems.extend(probs)
    fr = 0
    try:
        fr = int(wf.get("final_rounds") or 0)
    except (TypeError, ValueError):
        problems.append("final_rounds 不是整数，已忽略")
        fr = 0
    if fr:
        fr = max(FINAL_ROUNDS_RANGE[0], min(FINAL_ROUNDS_RANGE[1], fr))
    wp = 0
    try:
        wp = int(wf.get("wave_max_parallel") or 0)
    except (TypeError, ValueError):
        problems.append("wave_max_parallel 不是整数，已忽略")
        wp = 0
    if wp < 0:
        wp = 0
    vto = 0
    try:
        vto = int(wf.get("verify_timeout_s") or 0)
    except (TypeError, ValueError):
        problems.append("verify_timeout_s 不是整数，已忽略")
        vto = 0
    if vto:
        vto = max(VERIFY_TIMEOUT_RANGE[0], min(VERIFY_TIMEOUT_RANGE[1], vto))
    return {"review_depth_min": depth, "final_rounds": fr,
            "wave_max_parallel": wp, "verify_timeout_s": vto}, problems


def _path(store, topic: str) -> Path:
    return store.dir(topic) / FILE


def effective(store, topic: str) -> dict:
    """本 topic 生效的画像。文件缺失/坏 → 全默认（final_rounds=0 等于
    「不覆写」，消费方用自己的全局默认）。"""
    try:
        raw = json.loads(_path(store, topic).read_text(encoding="utf-8"))
        clean, _problems = normalize(raw)
        return clean
    except (OSError, ValueError):  # noqa: swallow（没有画像/坏画像=默认）
        return dict(DEFAULTS)


def depth_floor(store, topic: str) -> dict | None:
    """抬高的终审深度下限；没声明深度键 → None（checker 用全局下限）。

    返回值**三键齐全**：画像允许只声明部分键（归一化逐键抬回，例：
    {"min_tool_calls": 16}），缺的键在这里继承全局 REVIEW_DEPTH——
    `_is_shallow` 直接 `limit[key]` 取三键，缺键会 KeyError 并被上层包装成
    infra verdict（实测 2026-11-12 epic-m2 终审：KeyError: 'min_exec'，
    真 bug 被当成"上游不可用"pause/resume 空转）。合并后逐键仍 ≥ 全局
    （声明的键已被归一化抬回，缺的键就是全局值）。
    """
    eff = effective(store, topic)
    floor = dict(eff["review_depth_min"])
    if not floor:
        return None
    merged = dict(REVIEW_DEPTH)
    merged.update(floor)
    return merged


def verify_timeout(store, topic: str, default: int = 120) -> int:
    """本 topic 声明的验证超时（秒）；没声明/没画像 → 全局默认。

    消费点：workspace.verify 的 timeout 参数（切片验证、返工重验、汇总
    验证共用）。为什么放画像层而不是改 verify_commands 的字符串契约：
    planner 按**项目**知道"这条验证要跑全量回归"，一个声明覆盖全部切片，
    字符串契约和一切既有消费者（plan 闸/检查者/控制台）零改动。
    """
    eff = effective(store, topic)
    vto = int((eff or {}).get("verify_timeout_s") or 0)
    return vto if vto else int(default)
