"""调度顾问的**纯逻辑**：模型参与排序，但不碰安全边界。

为什么要有这一层
----------------
控制面原来把"模型参与调度"读成了"控制面替模型决定一切"：planner 给出
DAG 之后，执行顺序只剩输入顺序，并发数只剩内存公式。用户要的是模型
**参与**调度——planner 已经在决定 mode / role / DAG / difficulty，这里
再补两件它当时看不到的事：

1. **同波内的执行顺序**：依赖与写集已经由确定性代码切好，同波任务彼此
   安全；但"先跑哪个"仍值得让模型结合目标、难度、近期失败来判断。
2. **本波并发上限**：资源公式给出硬上限，模型可以**向下**收（例如刚连续
   失败、任务都改同一片区域、或重任务不该一起上），但**绝不允许向上突破**。

边界（必须写死，不能靠提示词）
------------------------------
- 不能增加/删除/改写任务；
- 不能把任务挪出本波（否则它会被下一波跳过）；
- `max_parallel` 必须落在 `1..cap`；
- `order` 必须是本波 id 的一个排列（未知 id 丢掉，缺失 id 按默认序补回）；
- 任何解析失败 → 确定性默认，绝不让坏 JSON 改变调度。

这个模块不 import 模型、不读盘、不写日志，所以能被穷举测试。副作用
（调用模型、落审计）在 `scripts/dispatch.py`。
"""
from __future__ import annotations

import json
import math
import re

DEFAULT_PRIORITY = 5
PRIORITY_MIN = 0
PRIORITY_MAX = 9


def _task_id(task: dict, index: int = 0) -> str:
    """任务 id。缺 id 时用位置占位——调度层不能因为一个坏字段就崩。"""
    tid = str(task.get("id") or "").strip()
    return tid or f"#{index}"


def normalize_priority(value) -> int:
    """把 planner 给的 priority 收进 0..9。缺失/非法一律 5。

    为什么不用 `int(value)` 直接兜：bool 是 int 的子类，`True` 会被悄悄
    当成 1；`"8"` 该接受，`"high"` 该回默认；`inf/nan` 会让排序变成
    不确定行为。这些都在这里收口，测试可以逐条钉住。
    """
    if value is None or isinstance(value, bool):
        return DEFAULT_PRIORITY
    try:
        f = float(value)
    except (TypeError, ValueError):
        return DEFAULT_PRIORITY
    if not math.isfinite(f):
        return DEFAULT_PRIORITY
    return max(PRIORITY_MIN, min(PRIORITY_MAX, int(round(f))))


def default_decision(runnable: list[dict], cap: int) -> dict:
    """确定性默认：planner 优先级降序，同分保持输入顺序；并发用满硬上限。"""
    cap = max(1, int(cap or 1))
    pos = {id(t): i for i, t in enumerate(runnable)}
    # `sorted` 是稳定的：同优先级永远保持输入顺序，审计可比对。
    ordered = sorted(runnable, key=lambda t: (-normalize_priority(t.get("priority")),
                                             pos[id(t)]))
    return {
        "order": [_task_id(t, i) for i, t in enumerate(ordered)],
        "max_parallel": cap,
        "cap": cap,
        "source": "rules",
        "reason": "确定性默认：按 planner 优先级降序，并发用满资源上限",
    }


def _brief(task: dict, index: int = 0) -> dict:
    goal = re.sub(r"\s+", " ", str(task.get("goal") or "")).strip()
    return {
        "id": _task_id(task, index),
        "role": str(task.get("role") or "executor"),
        "priority": normalize_priority(task.get("priority")),
        "difficulty": str(task.get("difficulty") or "normal"),
        "goal": goal[:220],
        "write_set": [str(x) for x in (task.get("write_set") or [])][:8],
    }


def build_prompt(runnable: list[dict], cap: int, wave: int = 0,
                 recent: list[dict] | None = None) -> str:
    """给调度顾问的提示词。

    只给它**本波**任务：跨波依赖已由 `schedule()` 保证，告诉它也没用，
    反而会诱导它把任务挪走（那是禁止的）。近期结果只给 id/state/note，
    不给完整报告——这是调度判断，不是复盘。
    """
    cap = max(1, int(cap or 1))
    tasks = [_brief(t, i) for i, t in enumerate(runnable)]
    recent = [{"id": str(r.get("id") or ""),
               "state": str(r.get("state") or ""),
               "note": str(r.get("note") or "")[:140]}
              for r in (recent or [])][-8:]
    payload = {
        "wave": int(wave) + 1,
        "resource_cap": cap,
        "tasks": tasks,
        "recent": recent,
    }
    return """你是执行调度顾问。控制面已经把任务按**依赖**与**写集**切成安全波次，
你只决定本波的两件事，不能越界：

1. `order`：本波任务的执行顺序。必须是下面任务 id 的**完整排列**。
2. `max_parallel`：本波并发上限，整数，范围 1..resource_cap。

硬约束（违反会被丢弃并按默认执行）：
- 不能增加、删除、改写任务；不能改变依赖或写集；不能把任务留到以后。
- 并发**不得超过 resource_cap**；可以调低，但不要无理由压到 1。
- 顺序不改变依赖，只影响谁先拿到线程/模型额度。

判断建议：
- 关键路径、重任务、失败会阻塞更多后续的，优先。
- 近期失败/阻塞过的任务可后置，先让干净的任务产出。
- 多个重任务同时上会争内存和模型额度，适当降低并发；light 任务可以放宽。
- planner 的 priority 是它的判断，不是命令；你有理由时可以覆盖，但要在
  `reason` 里说清依据（一句中文，≤80 字）。

只输出 JSON：
{"order":["t2","t1"],"max_parallel":2,"reason":"一句话依据"}

输入：
""" + json.dumps(payload, ensure_ascii=False, indent=1)


def _as_int(value, default: int) -> tuple[int, bool]:
    """数值化。返回 (值, 是否有效)。bool 不算有效数字。"""
    if value is None or isinstance(value, bool):
        return default, False
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default, False
    if not math.isfinite(f):
        return default, False
    return int(round(f)), True


def _parse_order(raw_order, known_set: set,
                 default_order: list[str]) -> tuple[list[str], bool]:
    """过滤出已知且去重的任务 id；无有效项时回退默认序，再补齐缺失项。"""
    order: list[str] = []
    order_valid = False
    if isinstance(raw_order, list):
        for x in raw_order:
            tid = str(x).strip()
            if tid in known_set and tid not in order:
                order.append(tid)
        # 部分有效也算有效：缺的按默认序补，顺序仍由模型主导。
        order_valid = bool(order)
    if not order_valid:
        order = list(default_order)
    for tid in default_order:
        if tid not in order:
            order.append(tid)
    return order, order_valid


def _fallback_reason(order_valid: bool, mp_valid: bool,
                     used_model: bool) -> str:
    """模型未给自由文本 reason 时，按实际生效字段生成审计说明。"""
    if order_valid and not mp_valid:
        return "模型只给了顺序"
    if mp_valid and not order_valid:
        return "模型只给了并发"
    if used_model:
        return "模型给了顺序与并发"
    return "顾问未给出可用字段，按默认执行"


def parse_decision(raw, runnable: list[dict], cap: int) -> dict:
    """校验并收敛顾问输出。永不抛异常，永远返回可执行的决策。

    `raw` 是 `LLM.complete_json()` 的 dict（测试也直接传 dict）。坏字段
    按字段丢弃，不影响其他字段；但**只要有一个有效字段**就记 source=model，
    这样审计能区分"模型真的管了"和"回落到规则"。
    """
    cap = max(1, int(cap or 1))
    default = default_decision(runnable, cap)
    if not isinstance(raw, dict):
        return default

    known: list[str] = [_task_id(t, i) for i, t in enumerate(runnable)]
    known_set = set(known)
    order, order_valid = _parse_order(
        raw.get("order"), known_set, default["order"])

    max_parallel, mp_valid = _as_int(raw.get("max_parallel"), cap)
    max_parallel = max(1, min(cap, max_parallel))

    used_model = order_valid or mp_valid

    reason = re.sub(r"\s+", " ", str(raw.get("reason") or "")).strip()[:160]
    if not reason:
        reason = _fallback_reason(order_valid, mp_valid, used_model)
    return {
        "order": order,
        "max_parallel": max_parallel,
        "cap": cap,
        "source": "model" if used_model else "rules",
        "reason": reason,
        "auditor_model": str(raw.get("auditor_model") or ""),
    }


def apply_order(runnable: list[dict], decision: dict) -> list[dict]:
    """按决策重排任务，**保证不丢任务**。

    重复 id 在正常计划里不存在；真出现时按出现顺序依次匹配，避免一个
    坏 id 把两条任务折成一条。未知/缺失的 id 追加在末尾——调度层宁可
    多跑，也不能静默少跑。
    """
    by_id: dict[str, list[dict]] = {}
    for i, t in enumerate(runnable):
        by_id.setdefault(_task_id(t, i), []).append(t)
    out: list[dict] = []
    seen: set[int] = set()          # 用对象身份，不用 ==（两个任务内容可能撞）
    for tid in (decision.get("order") or []):
        bucket = by_id.get(str(tid))
        if bucket:
            t = bucket.pop(0)
            out.append(t)
            seen.add(id(t))
    for t in runnable:
        if id(t) not in seen:
            out.append(t)
    return out
