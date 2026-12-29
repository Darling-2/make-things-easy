"""人工介入 —— 把人的一句话变成一次**可审计的流程回退**。

这条链路的每一段都有明确的失败模式，所以它被拆成四个纯函数：

    submit()        人提交 → 落盘（一条一个文件，原子写）
    apply_pending() 流程在阶段边界取用 → 换阶段、清轮数、写反馈
    take()          生产者开跑前取反馈（取而不清：跑挂了还要再给一次）
    settle()        生产者**真的跑成了** → 清反馈、记 delivered

检查者那边还有一条平行队列（`for_producer` / `review_carry` / `review_close`），
存在 `topic.review_feedback` 里。它和 `human_feedback` 的区别是生命周期：
人的话说过了就清，检查者的缺陷**改完了才清**。

为什么反馈单独存在 `meta.json` 的 `human_feedback` 里，而不是只留在
intervention 文件里
------------------------------------------------------------------
因为生产者读的是"这一轮我该看到什么"，不是"历史上有什么意见"。把两者
混在一起，会让上一轮已经执行过的意见在重启后被再喂一遍。`human_feedback`
是**待交付队列**，intervention 文件是**审计流水**；前者会被清空，后者只追加。

为什么 `steer` 要清轮数
----------------------
见 `contracts/intervention.py` 的说明：不清零会让介入变成"加速判死"。

为什么 `apply_pending` 在阶段边界而不是在 handler 里
--------------------------------------------------
handler 的契约是"推进当前阶段"。介入要**换阶段**，那是状态机的转移，
只能发生在两个 handler 之间——否则一个正在跑的工作流会在中途被换掉，
留下半个产物和一条 orphaned 租约（和 P0 抢占同一条纪律）。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import (
    Intervention,
    InterventionMode,
    InterventionScope,
    Topic,
    TopicPhase,
    WorkstreamState,
)
from agent_stack.store.jsonio import atomic_json, read_json
from agent_stack.store.topic import TopicStore, now

INTERVENTIONS_DIR = "interventions"
MAX_PROMPT = 4000

#: 反馈键 → 阶段。`topic` 不是阶段，是"当前阶段的生产者都该看到"。
KEY_PLAN = "plan"
KEY_ASSEMBLY = "assembly"
KEY_TOPIC = "topic"

SCOPE_TO_PHASE = {
    InterventionScope.PLAN.value: TopicPhase.PLANNING.value,
    InterventionScope.WORKSTREAM.value: TopicPhase.RUNNING.value,
    InterventionScope.ASSEMBLY.value: TopicPhase.ASSEMBLING.value,
    # 终审的意见不该由终审自己消化：它看到的是整体，改不了局部。
    # 打回汇总者，让它带着人的判断重新拼一遍。
    InterventionScope.FINAL.value: TopicPhase.ASSEMBLING.value,
    InterventionScope.TOPIC.value: "",          # 不换阶段
}

#: 换阶段时要清零的计数器。`final` 打回汇总，两本账都要清：
#: 否则 `final_rounds` 还挂着上一轮的失败，人介入一次也救不回来。
RESET_ROUNDS = {
    TopicPhase.PLANNING.value: (TopicPhase.PLANNING.value,),
    TopicPhase.RUNNING.value: (TopicPhase.RUNNING.value,),
    TopicPhase.ASSEMBLING.value: (TopicPhase.ASSEMBLING.value,
                                  TopicPhase.FINAL_REVIEW.value),
}


def _dir(store: TopicStore, topic: str) -> Path:
    return store.dir(topic) / INTERVENTIONS_DIR


def _path(store: TopicStore, topic: str, iid: str) -> Path:
    return _dir(store, topic) / f"{iid}.json"


def _atomic(path: Path, obj: dict) -> None:
    atomic_json(path, obj)


def _read(path: Path) -> Intervention | None:
    d = read_json(path, None)
    return Intervention.from_dict(d) if isinstance(d, dict) else None


# ── 提交 ────────────────────────────────────────────────────
def submit(store: TopicStore, topic: str, *, scope: str, prompt: str,
           target: str = "", author: str = "human",
           mode: str = InterventionMode.STEER.value,
           tags: list[str] | None = None) -> Intervention:
    """落一条人工意见。非法输入**返回带 error 的记录**，不抛异常。

    为什么不在 API 层校验：CLI、网页、外部 Hermes 三个入口都要同一套规则。
    把规则放在这里，三个入口自然一致；放在 API 层，下一次加入口就会漏。
    """
    text = str(prompt or "").strip()
    scope = str(scope or "").strip().lower()
    mode = str(mode or InterventionMode.STEER.value).strip().lower()
    # 同秒两次提交不能落到同一个文件名：旧格式只有秒级时间+pid，
    # 第二次会原子覆盖第一次的意见文件（人以为提了两条，实际只剩一条）。
    iid = (f"h-{datetime.now().strftime('%Y%m%d-%H%M%S')}-"
           f"{os.getpid() % 1000:03d}-{uuid.uuid4().hex[:6]}")
    iv = Intervention(id=iid, topic=topic, scope=scope, target=str(target or ""),
                      prompt=text[:MAX_PROMPT], author=str(author or "human"),
                      mode=mode, created_at=now(), tags=list(tags or []))

    err = _validate(store, iv)
    if err:
        iv = Intervention(**{**iv.to_dict(), "error": err})
    _atomic(_path(store, topic, iid), iv.to_dict())
    try:
        store.append_event(topic, {
            "event": "intervention.submitted", "id": iid, "scope": scope,
            "target": iv.target, "mode": mode, "author": iv.author,
            "error": err, "chars": len(iv.prompt)})
    except Exception:  # noqa: swallow（事件写不进不影响意见本身）
        pass
    return iv


def _validate(store: TopicStore, iv: Intervention) -> str:
    if not store.exists(iv.topic):
        return f"topic 不存在：{iv.topic}"
    t = store.load(iv.topic)
    if t.phase == TopicPhase.LEGACY.value:
        return "v2 遗留 topic 不参与 v3 流程"
    if t.phase == TopicPhase.QUARANTINED.value:
        return "隔离的 topic 请先由人明确 flow retry，再提交介入意见"
    if not iv.prompt:
        return "prompt 为空"
    if iv.scope not in InterventionScope.values():
        return f"scope 非法：{iv.scope}（可选：{'、'.join(sorted(InterventionScope.values()))}）"
    if iv.mode not in InterventionMode.values():
        return f"mode 非法：{iv.mode}"
    if getattr(t, "engine_version", "") == "quad_step_v1":
        if t.phase in (TopicPhase.CLOSED.value, TopicPhase.FAILED.value):
            return (f"Quad Topic 已终态（{t.phase}）：不能提交介入；"
                    "请新开 topic 或用 quad-escalation 重开")
        if iv.scope == InterventionScope.WORKSTREAM.value:
            return ("Quad Topic 没有 workstream：请改用 scope=topic/plan/"
                    "assembly/final 补话，或走 quad_pause/quad_resume "
                    "做 Unit 级暂停与重规划")
    if iv.scope == InterventionScope.WORKSTREAM.value:
        if not iv.target:
            return "scope=workstream 必须指定 target（工作流 id）"
        ids = {w.id for w in store.load_workstreams(iv.topic)}
        if iv.target not in ids:
            return f"工作流不存在：{iv.target}（现有：{'、'.join(sorted(ids)) or '无'}）"
    return ""


def list_all(store: TopicStore, topic: str) -> list[Intervention]:
    d = _dir(store, topic)
    if not d.is_dir():
        return []
    out = [iv for p in d.glob("h-*.json") if (iv := _read(p)) is not None]
    out.sort(key=lambda x: (x.created_at or "", x.id))
    return out


def pending(store: TopicStore, topic: str) -> list[Intervention]:
    return [x for x in list_all(store, topic) if x.pending]


def mark(store: TopicStore, topic: str, iid: str, **fields) -> Intervention | None:
    p = _path(store, topic, iid)
    iv = _read(p)
    if iv is None:
        return None
    iv = Intervention(**{**iv.to_dict(), **fields})
    _atomic(p, iv.to_dict())
    return iv


# ── 应用 ────────────────────────────────────────────────────
def feedback_key(iv: Intervention, current_phase: str) -> str:
    """这条意见该落到哪个反馈槽。"""
    if iv.scope == InterventionScope.WORKSTREAM.value:
        return f"workstream:{iv.target}"
    if iv.scope == InterventionScope.PLAN.value:
        return KEY_PLAN
    if iv.scope in (InterventionScope.ASSEMBLY.value,
                    InterventionScope.FINAL.value):
        return KEY_ASSEMBLY
    # scope=topic：跟着当前阶段走。规划阶段的生产者是规划者，汇总阶段是
    # 汇总者，运行阶段是每个执行者——"给这个 topic 补一句话"在三个阶段
    # 里指的是同一件事：让正在干活的人看到。
    return current_phase or KEY_TOPIC


def _reject_pending(store: TopicStore, topic: Topic, iv, err: str,
                    log) -> None:
    mark(store, topic.name, iv.id, error=err, applied_at=now())
    store.append_event(topic.name, {"event": "intervention.rejected",
                                    "id": iv.id, "why": err})
    log(f"  ⊘ 介入 {iv.id} 被拒：{err}")


def _merge_feedback(fb: dict, iv, key: str) -> None:
    block = iv.prompt if iv.mode == InterventionMode.NOTE.value else (
        f"人工介入（{iv.author}，{iv.created_at}）：\n{iv.prompt}")
    fb[key] = (fb.get(key, "") + "\n\n" + block).strip() if fb.get(key) else block


def _mark_applied(store: TopicStore, topic: Topic, iv, key: str) -> None:
    # 审计流水：意见已经进了待交付队列
    mark(store, topic.name, iv.id, applied_at=now(),
         applied_phase=topic.phase, feedback_key=key,
         rewind_to=SCOPE_TO_PHASE.get(iv.scope, "") or topic.phase)
    store.append_event(topic.name, {
        "event": "intervention.applied", "id": iv.id, "key": key,
        "mode": iv.mode, "from": topic.phase,
        "to": SCOPE_TO_PHASE.get(iv.scope, "") or topic.phase})


def _reset_phase_rounds(store: TopicStore, topic: Topic,
                        target_phase: str, fb: dict) -> str:
    extra: dict = {"human_feedback": fb, "paused_by": "", "paused_at_phase": ""}
    phase = topic.phase
    if target_phase:
        phase = target_phase
        for r in RESET_ROUNDS.get(target_phase, (target_phase,)):
            extra[f"rounds.{r}"] = 0
    # `set_phase` 的 extra 是"直接覆盖 meta 的键"，不支持 `rounds.x` 这种路径。
    # 所以轮数单独走 `set_round`（它有自己的锁，语义也更清楚）。
    store.set_phase(topic.name, phase, **{k: v for k, v in extra.items()
                                          if not k.startswith("rounds.")})
    for r in RESET_ROUNDS.get(target_phase, ()):
        store.set_round(topic.name, r, 0)
    return phase


def _rewind_running_workstreams(store: TopicStore, topic: Topic,
                               applied: list) -> int:
    # 只有**真的回 RUNNING 重跑工作流**的介入（scope=workstream）才动
    # 工作流账，而且只动点名的那些——人改的是一个部分，不该把别的部分
    # 的成果一起作废。scope_ids 为空时一个都不动（那说明提交方校验
    # 失守了，让 _validate 去拦，不在这里把全部成果悄悄作废）。
    scope_ids = [x.target for x in applied
                 if x.scope == InterventionScope.WORKSTREAM.value]
    rewound = 0
    for w in store.load_workstreams(topic.name):
        if w.id not in scope_ids:
            continue
        if w.state in (WorkstreamState.SUCCEEDED.value,
                       WorkstreamState.STALLED.value,
                       WorkstreamState.BLOCKED.value):
            store.update_workstream(
                topic.name, w.id, state=WorkstreamState.PENDING.value,
                rounds=0,
                evidence=f"{HUMAN_PREFIX}{w.id} 收到人工介入，重新执行")
            rewound += 1
    return rewound


def apply_pending(store: TopicStore, topic: Topic, *,
                  log=None) -> list[Intervention]:
    """取用所有待处理意见。返回**真正生效**的那些。

    调用点在 `runner.run_topic` 的步骤边界。它做三件事，顺序不能换：

      1. 先把反馈写进 `human_feedback`（这样即使下面 set_phase 失败，
         意见也没丢）；
      2. 再换阶段 / 清轮数（状态机的转移）；
      3. 最后标记 applied（审计流水）。

    如果先标记 applied 再写反馈，一次 `OSError` 就会让意见"已应用但从未
    送达"——那是最坏的一种失败：人以为系统听到了。
    """
    log = log or (lambda m: None)
    todo = pending(store, topic.name)
    if not todo:
        return []
    fb = dict(topic.human_feedback or {})
    applied: list[Intervention] = []
    target_phase = ""
    for iv in todo:
        err = _validate(store, iv)
        if err:
            _reject_pending(store, topic, iv, err, log)
            continue
        key = feedback_key(iv, topic.phase)
        _merge_feedback(fb, iv, key)
        applied.append(iv)
        if iv.mode == InterventionMode.STEER.value:
            target_phase = target_phase or SCOPE_TO_PHASE.get(iv.scope, "")
        _mark_applied(store, topic, iv, key)

    if not applied:
        return []

    phase = _reset_phase_rounds(store, topic, target_phase, fb)
    if target_phase == TopicPhase.RUNNING.value:
        rewound = _rewind_running_workstreams(store, topic, applied)
        store.append_event(topic.name, {"event": "topic.rewound",
                                        "to": phase, "rewound": rewound,
                                        "ids": [x.id for x in applied]})
        log(f"  ↺ 人工介入：{len(applied)} 条意见 → 回到 {phase}（重跑 {rewound} 个部分）")
    elif target_phase:
        # 回 PLANNING / ASSEMBLING 的介入**不碰工作流**。原来这里会把全部
        # SUCCEEDED 的工作流重置成 PENDING，而阶段却停在 ASSEMBLING——
        # 汇总只收 SUCCEEDED 的部分，于是"人在汇总阶段说一句话"反而把
        # topic 判死（没有任何路径会回到 RUNNING 重跑它们）。
        # 规划会整表重写工作流，汇总只改拼装方式，各部分成果都该保留。
        store.append_event(topic.name, {"event": "topic.rewound",
                                        "to": phase, "rewound": 0,
                                        "ids": [x.id for x in applied]})
        log(f"  ↺ 人工介入：{len(applied)} 条意见 → 回到 {phase}（各部分成果保留）")
    return applied


#: 工作流证据里"这是人工打回"的前缀。`workstream._rework_reason` 认它。
HUMAN_PREFIX = "人工介入："


# ── 交付 ────────────────────────────────────────────────────
def take(topic: Topic, *keys: str) -> str:
    """取这一轮该给生产者看的**人工**反馈。**取而不清**：跑挂了下一轮还要给。"""
    return _pick(topic.human_feedback, keys)


def _pick(queue: dict, keys) -> str:
    parts = [str((queue or {}).get(k) or "").strip() for k in keys if (queue or {}).get(k)]
    return "\n\n".join(p for p in parts if p)


# ── 检查者的意见：另一条待交付队列 ──────────────────────────
"""`human_feedback` 记的是**人说的话**，这条记的是**检查者上一轮没被消化掉的
缺陷**。为什么要分两条队列：

· 人的话取走即清 —— 说过了，再喂一遍是重复劳动；
· 检查者的话要**留到那条缺陷被判通过为止** —— 一轮改不完是常态，清掉就等于
  下一轮让生产者从空白重新想一遍（实测 2026-11-04：规划被打回三次，三次都是
  从零重规划，`plan_rounds` 烧完判死，而检查者每轮挑的是同一批缺陷）。

它同时是"这套流程到底在不在循环"的证据：`events.jsonl` 里有 `plan.rejected`
而下一轮的规划者没看到那句意见，就是断链。
"""


def review_take(topic: Topic, *keys: str) -> str:
    """取检查者留下的意见（同样取而不清：没跑成的一轮不能把它算消费掉）。"""
    return _pick(topic.review_feedback, keys)


def review_set(store: TopicStore, topic: str, key: str, text: str) -> None:
    """写检查者队列。`text` 为空 = 这条意见已经了结，清掉。"""
    t = store.load(topic)
    cur = str((t.review_feedback or {}).get(key) or "")
    if cur == text:
        return
    rf = dict(t.review_feedback or {})
    if text:
        rf[key] = text
    else:
        rf.pop(key, None)
    store.set_phase(topic, t.phase, review_feedback=rf)


def review_carry(store: TopicStore, topic: str, key: str, loop) -> None:
    """这一轮**没过**：把检查者的意见存成下一轮的输入。

    只在检查者**真的判过**时写。`loop` 是 INFRA / STOPPED（那次调用压根没跑成，
    或我们在收工）时 verdict 是空的 —— 写进去会把"模型没答话"伪装成
    "检查者挑了什么"，而下一轮的生产者会去修一批并不存在的缺陷。
    """
    if loop is None or loop.infra or loop.stopped:
        return
    v = loop.verdict
    if v is None or not (v.issues or v.defects or v.reasons or v.suggestions):
        return
    review_set(store, topic, key, str(v.feedback_text() or "").strip()[:MAX_PROMPT])


def review_close(store: TopicStore, topic: str, *keys: str) -> None:
    """这一轮的产物通过了：把这些槽位上的检查意见清掉，别去 haunt 下一份材料。"""
    for k in keys:
        review_set(store, topic, k, "")


def for_producer(topic: Topic, *keys: str) -> str:
    """开跑前该给生产者看的全部话：**先检查者的缺陷，后人的指示**。

    顺序是有意的。人的话通常是一句方向（"别拆这么多"），检查者的话是一串
    必须逐条回应的缺陷；把人的话放在最后，生产者在读到最后一段时看到的是
    优先级最高的那条约束。
    """
    parts = []
    rv = review_take(topic, *keys)
    if rv:
        parts.append("检查者上一轮的未通过意见（针对这些改，不要从头另想）：\n" + rv)
    hb = take(topic, *keys)
    if hb:
        parts.append(hb)
    return "\n\n".join(parts)


def settle(store: TopicStore, topic: str, *keys: str) -> None:
    """生产者真的跑成了 → 清反馈并标记 delivered。

    只在 `rc==0` 且不是 infra 时调用。上游 429 也算"没送到"：模型根本没
    看到这句话，人却以为看到了——那比不介入更糟。
    """
    t = store.load(topic)
    fb = dict(t.human_feedback or {})
    hit = [k for k in keys if fb.get(k)]
    if not hit:
        return
    for k in hit:
        fb.pop(k, None)
    store.set_phase(topic, t.phase, human_feedback=fb)
    for iv in list_all(store, topic):
        if iv.pending or iv.delivered:
            continue
        if getattr(iv, "feedback_key", "") in hit:
            mark(store, topic, iv.id, delivered_at=now())
    store.append_event(topic, {"event": "intervention.delivered",
                               "keys": hit})
    # 教训层：**人为什么要说话**。人的原话是"系统哪里不合期望"的最高质量
    # 信号——话送达并跑成之后，把它提炼成可泛化的教训（人纠的是哪一类
    # 问题、下次怎么不犯），而不是只留一份审计流水。失败不影响交付。
    try:
        from agent_stack.flow import lessons as LS
        if LS is not None and LS.lessons_enabled():
            from agent_stack.runtime.paths import life_dir
            life = life_dir()
            prompt = "\n".join(
                f"[{k}] {fb0}" for k, fb0 in hit_items(store, topic, hit))
            LS.distill(store, topic, kind="human_fix", life_dir=life,
                       human_prompt=prompt)
    except Exception:  # noqa: BLE001  # noqa: swallow（教训提炼失败不拖交付：少一条教训，介入照常生效）
        pass


def hit_items(store: TopicStore, topic: str, keys: list[str]):
    """settle 刚清掉的反馈原文（从介入流水里找回，用于教训提炼）。"""
    for iv in list_all(store, topic):
        if getattr(iv, "feedback_key", "") in keys and iv.prompt:
            yield (getattr(iv, "feedback_key", ""), iv.prompt)


def summary(store: TopicStore, topic: str) -> dict:
    """给控制台的一页摘要：待处理 / 已应用 / 已送达 / 被拒。"""
    rows = list_all(store, topic)
    return {
        "total": len(rows),
        "pending": sum(1 for x in rows if x.pending),
        "applied": sum(1 for x in rows if x.applied_at and not x.delivered),
        "delivered": sum(1 for x in rows if x.delivered),
        "rejected": sum(1 for x in rows if x.error),
        "items": [x.to_dict() for x in rows[-20:]],
    }


__all__ = ["submit", "list_all", "pending", "mark", "apply_pending",
           "take", "settle", "summary", "feedback_key", "HUMAN_PREFIX",
           "review_take", "review_set", "review_carry", "review_close",
           "for_producer",
           "INTERVENTIONS_DIR", "KEY_PLAN", "KEY_ASSEMBLY", "KEY_TOPIC",
           "MAX_PROMPT"]
