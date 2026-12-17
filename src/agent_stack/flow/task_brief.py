"""任务书生命周期：把目标落成可验收的合同，并供规划/执行/终审读取。

职责边界
--------
· 形状与确定性构建在 ``contracts.brief``（零依赖纯函数）。
· 本模块只管"什么时候建、写在哪、怎么读"：
  ``<topics>/<topic>/brief.json``（机器）与 ``BRIEF.md``（人读）。
· 不调用模型、不改变 Topic 相位；``ensure_brief`` 幂等：
  已有且合法的任务书原样返回，不重写（重提不能偷换验收标准）。

为什么不做模型改写
------------------
任务书是后续所有闸门对齐的"合同"。如果它由模型每次重新生成，
同一目标的验收标准会随轮次漂移，F1 就失去了可对照的基准。
确定性构建保证同一目标得到同一份合同；用户补充的要求通过
人工介入（human_feedback）与外部 delivery 契约进入，不靠重写任务书。
"""

from __future__ import annotations

from agent_stack.contracts.brief import (
    brief_prompt_text,
    brief_summary,
    build_brief,
    validate_brief,
)
from agent_stack.store.jsonio import atomic_json, atomic_text, read_json

BRIEF_JSON = "brief.json"
BRIEF_MD = "BRIEF.md"


def brief_path(store, topic: str):
    return store.dir(topic) / BRIEF_JSON


def load_brief(store, topic: str) -> dict:
    """读任务书；不存在/损坏/形状不合法一律返回空 dict（不猜）。"""
    path = brief_path(store, topic)
    if not path.is_file():
        return {}
    try:
        data = read_json(path, None, errors="replace")
    except Exception:  # noqa: BLE001  # noqa: swallow（任务书读不出=没有有效合同，调用方会重建）
        return {}
    if validate_brief(data):
        return {}
    return data


def ensure_brief(store, topic: str, *, goal: str = "", delivery=None,
                 log=None) -> dict:
    """幂等确保任务书存在并落盘；返回任务书 dict。

    `goal` 为空时取 topic 账本里的 goal；`delivery` 为 None 时取
    topic.delivery。已有合法任务书直接返回，不重写、不追加事件。
    """
    existing = load_brief(store, topic)
    if existing:
        return existing
    t = store.load(topic) if store.exists(topic) else None
    raw = str(goal or (t.goal if t else "") or "").strip()
    if not raw:
        raise ValueError(f"任务书缺少目标：{topic}")
    if delivery is None:
        delivery = dict(t.delivery or {}) if t else {}
    brief = build_brief(raw, delivery=delivery)
    problems = validate_brief(brief)
    if problems:
        raise RuntimeError(f"任务书构建失败（{topic}）：{'; '.join(problems[:6])}")
    target = store.dir(topic)
    target.mkdir(parents=True, exist_ok=True)
    atomic_json(target / BRIEF_JSON, brief, indent=2, sort_keys=True,
                trailing_newline=True)
    from agent_stack.contracts.brief import brief_to_markdown
    atomic_text(target / BRIEF_MD, brief_to_markdown(brief))
    if t is not None:
        store.append_event(topic, {
            "event": "topic.brief.created",
            "task_type": brief.get("task_type"),
            "deliverables": len(brief.get("deliverables") or []),
            "source": brief.get("source"),
        })
    if log:
        log(f"  ⬡ 任务书：{topic} 类型={brief.get('task_type')} "
            f"交付物={len(brief.get('deliverables') or [])}")
    return brief


def brief_text(store, topic: str, *, limit: int = 2200) -> str:
    """任务书提示词文本；没有任务书返回空串（读不到不编造）。"""
    brief = load_brief(store, topic)
    if not brief:
        return ""
    return brief_prompt_text(brief, limit=limit)


def summary(store, topic: str) -> dict:
    """紧凑摘要；没有任务书返回空 dict。"""
    brief = load_brief(store, topic)
    return brief_summary(brief) if brief else {}


__all__ = [
    "BRIEF_JSON", "BRIEF_MD", "brief_path", "load_brief", "ensure_brief",
    "brief_text", "summary",
]
