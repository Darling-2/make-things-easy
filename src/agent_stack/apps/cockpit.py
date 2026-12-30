"""任务驾驶舱 —— 面向人的统一任务状态投影（TaskCockpit v1）。

为什么需要这一层（2026-12-22 产品审计结论）
--------------------------------------------
系统是「运维控制台」不是「任务驾驶舱」：console 数据层有约 20 个
投影端点，各算一遍 phase/角色/调用账，缓存 TTL 各异，天然互相
打架；第一眼看的是机器健康，回答不了用户真正问的五件事——
**现在在干什么、卡在哪、花了多少、还差什么、需要我做什么**。
CLI 侧同样：status/topics 回的是给外部 agent 的 JSON，中途控制
要人手填 unit_id / request_id / epoch 这类内部参数。

本模块是唯一的人读投影契约，CLI、dashboard、通知只渲染这一份，
不再各算状态：

    snapshot() -> {
      contract: "task-cockpit/v1", generated_at, verdict,
      attention: [需要人决定的事，按严重度排序],
      tasks: [{id, title, state{code,label,severity}, headline,
               now{sentence, actor, since}, blocker{kind,label,owner}|None,
               progress{units_done, units_total, units_failed,
                        remaining[], next},
               spend{calls, tokens, active_s, budget, known,
                     unknown_reason},
               decision{question, options[{action,label,effect}],
                        default_if_no_decision, deadline}|None,
               next_actions[{action,label,cmd}], freshness{updated_at,
               age_s, stale}}]}

纪律（沿用 console 数据层既有口径）：
1. 读不到写 null + unknown_reason，不写 0 冒充「没花/没卡」。
2. 内部黑话（phase/gate/unit_id）不进 headline；翻译表只此一份，
   前端与 CLI 共用，不再各写一份 PHASE_CN。
3. next_actions 只列**当前状态下真正可执行**的动作（状态机驱动
   的 affordance），命令可直接复制执行；不可用的动作不出现，
   而不是出现后报错。
4. 只读投影：snapshot 不写任何账本。人话控制（pause/resume/
   steer）走既有受控机制（quad_intervention / intervention），
   内部参数（root unit、pause_id、epoch）由系统自己解析，
   人只报任务名。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from agent_stack.apps.user_error import UserError, not_found
from agent_stack.store.topic import TopicStore, parse_ts

CONTRACT = "task-cockpit/v1"

#: 人类状态枚举：code 稳定（机器读），label 人话，severity 排序用。
STATE_LABEL = {
    "needs_you": "需要你决定",
    "blocked": "卡住了",
    "failed": "失败了",
    "paused": "已暂停",
    "running": "正在推进",
    "queued": "排队等待",
    "done": "已完成",
    "legacy": "旧版遗留（不再推进）",
    "unknown": "状态未知",
}
_SEVERITY = {"needs_you": 0, "blocked": 1, "failed": 2, "paused": 3,
             "running": 4, "queued": 5, "unknown": 6, "legacy": 7,
             "done": 8}

#: Topic phase → 人话。唯一翻译表：CLI/dashboard/通知共用。
TOPIC_PHASE_LABEL = {
    "received": "已收到，等待调度",
    "tagged": "已分级，等待调度",
    "discovering": "正在探索问题",
    "planning": "正在制定计划",
    "dispatched": "已派发，等待执行",
    "running": "正在执行",
    "assembling": "正在汇总成果",
    "merging": "正在合并成果",
    "final_review": "正在终审",
    "skeleton_planning": "正在搭任务骨架",
    "expanding": "正在拆分子任务",
    "research_dispatching": "正在派发探索",
    "interface_refining": "正在对齐子任务接口",
    "execution_dispatching": "正在派发执行",
    "merged_verify": "正在合并后复验",
    "tail_planning": "正在规划收尾",
    "paused": "已暂停",
    "failed": "已失败",
    "quarantined": "已隔离，等待人工处理",
    "closed": "已完成",
    "legacy": "旧版遗留",
}

#: Quad Unit phase → 人话（不出现 C1/C4 等闸门黑话）。
UNIT_PHASE_LABEL = {
    "INIT": "等待开始",
    "MICRO_PLANNING": "在想怎么做",
    "EXPLORING": "在探索",
    "EXECUTING": "在执行",
    "AGGREGATING": "在汇总子成果",
    "MACRO_PLANNING": "在决定是否拆分",
    "WAITING_CHILDREN": "在等子任务",
    "COMPLETED": "已完成",
    "FAILED": "已失败",
}

_RUNNING_PHASES = frozenset({
    "discovering", "planning", "dispatched", "running", "assembling",
    "merging", "final_review", "skeleton_planning", "expanding",
    "research_dispatching", "interface_refining",
    "execution_dispatching", "merged_verify", "tail_planning"})
_QUEUED_PHASES = frozenset({"received", "tagged"})

#: needs-human 动作的人话语义与后果。resolve/snooze 不唤醒工作，
#: 必须明说——旧 UI 只给按钮名，人以为点了任务就会继续。
DECISION_OPTIONS = {
    "resolve": ("标记已处理", "只关闭提醒，不会唤醒任务"),
    "snooze": ("稍后再说", "稍后重新提醒，任务不动"),
    "retry": ("恢复推进", "放回队列继续跑"),
    "recover": ("一键恢复", "恢复到隔离前继续跑"),
}


def _clip(text: object, limit: int = 90) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit] + "…"


def _units(store: TopicStore, name: str) -> tuple[list, str]:
    """读 Quad Unit 树。读不到返回 ([], 原因)——不编造进度。"""
    try:
        from agent_stack.store.quad import QuadStore
        qs = QuadStore(store, name)
        units = qs.list()
        corrupt = list(getattr(qs, "corrupt_units", []) or [])
        note = f"{len(corrupt)} 个子任务记录损坏已隔离" if corrupt else ""
        return units, note
    except Exception as exc:  # noqa: swallow（投影层读不到就标注未知，不让整页崩）
        return [], f"子任务账本读不到：{type(exc).__name__}: {exc}"


def _spend(topic, units: list) -> dict:
    """任务级已花：聚合 Unit usage 账本，与 topic 预算对照。

    账本 token 可能未记录（calls>0 而 tokens=0）：此时 tokens 写
    null + 原因，不写 0 冒充没花。金额不估算——没有价格事实源，
    编一个钱数比没有更糟。
    """
    calls = tokens_in = tokens_out = 0
    active_s = 0.0
    for u in units:
        usage = u.usage if isinstance(u.usage, dict) else {}
        calls += int(usage.get("calls") or 0)
        tokens_in += int(usage.get("tokens_in") or 0)
        tokens_out += int(usage.get("tokens_out") or 0)
        active_s += float(usage.get("active_s") or 0.0)
    budget_raw = topic.budget if isinstance(topic.budget, dict) else {}
    budget = {
        "max_calls": budget_raw.get("max_calls"),
        "max_tokens": budget_raw.get("max_tokens"),
        "max_active_wall_h": budget_raw.get("max_active_wall_h"),
    }
    tokens = tokens_in + tokens_out
    unknown_reason = ""
    if calls > 0 and tokens == 0:
        tokens = None
        unknown_reason = "账本只记了调用次数，token 用量未记录"
    elif not units:
        unknown_reason = "尚无子任务账本（任务未拆分或未开始）"
    return {
        "calls": calls, "tokens": tokens,
        "tokens_in": tokens_in if tokens is not None else None,
        "tokens_out": tokens_out if tokens is not None else None,
        "active_s": round(active_s, 1),
        "budget": budget,
        "calls_pct": (round(calls / budget["max_calls"] * 100, 1)
                      if budget.get("max_calls") else None),
        "known": bool(units),
        "unknown_reason": unknown_reason,
    }


def _decision(item: dict) -> dict:
    """把一条 needs-human 自由文本条目翻译成决策卡。

    条目本身没有结构化选项/后果/截止（写入方只写 problem/needs），
    这里按可执行动作生成选项与后果，并明说不决定的默认结果——
    人至少知道「不点会怎样、点了每个按钮会怎样」。
    """
    options = []
    for action in item.get("actions") or []:
        label, effect = DECISION_OPTIONS.get(
            action, (action, "执行该动作（语义见系统文档）"))
        options.append({"action": action, "label": label,
                        "effect": effect,
                        "cmd": f"agent-stack needs-human {action} "
                               f"{item.get('id', '')}".strip()})
    card = {
        "id": item.get("id", ""),
        "question": _clip(item.get("needs") or item.get("problem")
                          or "需要你处理", 160),
        "problem": _clip(item.get("problem"), 200),
        "options": options,
        "default_if_no_decision": "保持阻塞，任务不会自己推进",
        "deadline": None,
        "deadline_unknown_reason": "条目未记录截止时间",
        "structured": False,
    }
    # 结构化决策行（apps.decision schema）优先：问题/选项后果/
    # 默认结果/截止以写者为准，动作按钮仍按可执行动作生成。
    raw = item.get("decision")
    if isinstance(raw, dict):
        from agent_stack.apps.decision import validate_decision
        if not validate_decision(raw):
            card["question"] = _clip(raw["question"], 200)
            card["default_if_no_decision"] = _clip(
                raw["default_if_no_decision"], 200)
            card["deadline"] = raw.get("deadline")
            card["deadline_unknown_reason"] = (
                "" if raw.get("deadline") else "写者未设截止时间")
            card["choices"] = [
                {"label": _clip(o["label"], 80),
                 "effect": _clip(o["effect"], 160)}
                for o in raw["options"]]
            card["structured"] = True
    return card


def _next_actions(state: str, name: str, *, has_decision: bool) -> list[dict]:
    """当前状态下真正可执行的下一步。不可用的动作不出现。"""
    acts: list[dict] = []

    def add(action: str, label: str, cmd: str) -> None:
        acts.append({"action": action, "label": label, "cmd": cmd})

    if state == "done":
        add("result", "查看成果", f"python3 scripts/flow.py result {name}")
        add("accept", "验收通过", f"python3 scripts/flow.py accept {name}")
        add("reject", "打回返工",
            f'python3 scripts/flow.py reject {name} --reason "<原因>"')
        return acts
    if state == "failed":
        add("result", "查看失败原因",
            f"python3 scripts/flow.py result {name}")
        add("retry", "重跑",
            f"python3 scripts/flow.py retry {name}")
        return acts
    if state == "legacy":
        add("submit", "重新提交",
            'python3 scripts/flow.py submit "<目标>"')
        return acts
    add("watch", "查看进展", f"python3 scripts/flow.py watch {name}")
    if state in ("running", "queued", "blocked"):
        add("pause", "暂停",
            f"python3 scripts/flow.py pause {name}")
        add("steer", "补充要求",
            f'python3 scripts/flow.py steer {name} "<要求>"')
    if state == "paused":
        add("resume", "继续", f"python3 scripts/flow.py resume {name}")
    if has_decision:
        add("decide", "去处理",
            "agent-stack needs-human list")
    add("brief", "查看任务书",
        f"python3 scripts/flow.py brief {name}")
    return acts


def _task_state(phase: str, *, decisions: list[dict], quarantined,
                paused_units: list, blocked_units: list,
                running: list) -> str:
    if decisions or quarantined or phase == "quarantined":
        return "needs_you"
    if phase == "closed":
        return "done"
    if phase == "failed":
        return "failed"
    if phase == "legacy":
        return "legacy"
    if phase == "paused" or paused_units:
        return "paused"
    if phase in _QUEUED_PHASES:
        return "queued"
    if phase in _RUNNING_PHASES:
        return "blocked" if (blocked_units and not running) else "running"
    return "unknown"


def _task_sentence(state: str, topic, phase: str, running: list,
                   paused_units: list, blocked_units: list) -> str:
    if state == "done":
        return "已交付，看结果卡验收"
    if state == "failed":
        return _clip(topic.closed_reason or "已失败，等待处理后重跑", 120)
    if state == "needs_you":
        return "停在需要你决定的地方，不会自行推进"
    if running:
        parts = [f"{UNIT_PHASE_LABEL.get(u.phase, '在推进')}："
                 f"{_clip(u.goal, 60)}" for u in running[:3]]
        sentence = "；".join(parts)
        if len(running) > 3:
            sentence += f"；另有 {len(running) - 3} 个子任务并行"
        return sentence
    if paused_units:
        return "已在安全点暂停，恢复后从原地继续"
    if phase in _QUEUED_PHASES:
        return "排队中，轮到后自动开始"
    if blocked_units:
        return "子任务在等前置依赖完成"
    return TOPIC_PHASE_LABEL.get(phase, "状态未知")


def _task_blocker(topic, *, decisions: list[dict], quarantined,
                  failed: list, state: str, blocked_units: list,
                  live: list):
    if quarantined:
        return {"kind": "quarantine", "owner": "human",
                "label": _clip(quarantined.get("reason")
                               or "任务被隔离", 160)}
    if decisions:
        return {"kind": "needs_human", "owner": "human",
                "label": _clip(decisions[0].get("needs")
                               or decisions[0].get("problem"), 160)}
    if failed and state not in ("done",):
        return {"kind": "unit_failed", "owner": "system",
                "label": _clip(failed[0].failure_reason
                               or f"子任务失败：{failed[0].goal}", 160)}
    if str(getattr(topic, "budget_state", "ok") or "ok") != "ok":
        return {"kind": "budget", "owner": "human",
                "label": f"预算状态异常（{topic.budget_state}），"
                         "需要人确认是否追加预算"}
    if blocked_units:
        deps = []
        by_id = {u.unit_id: u for u in live}
        for u in blocked_units:
            for dep in u.blocked_by or []:
                if dep in by_id:
                    deps.append(_clip(by_id[dep].goal, 50))
        return {"kind": "dependency", "owner": "system",
                "label": ("在等：" + "、".join(deps[:3])) if deps
                         else "子任务被依赖阻塞"}
    return None


def _task_decision(decisions: list[dict], quarantined):
    if decisions:
        return _decision(decisions[0])
    if not quarantined:
        return None
    return {
        "id": quarantined.get("id", ""),
        "question": "任务被隔离了，要恢复推进吗？",
        "problem": _clip(quarantined.get("reason"), 200),
        "options": ([{"action": "recover", "label": "一键恢复",
                      "effect": DECISION_OPTIONS["recover"][1],
                      "cmd": "agent-stack needs-human recover "
                             f"{quarantined.get('id', '')}"}]
                    if quarantined.get("recoverable") else []),
        "default_if_no_decision": "保持隔离：不会自行恢复",
        "deadline": None,
        "deadline_unknown_reason": "隔离无截止时间",
        "why_not_recoverable": quarantined.get("why_not", ""),
    }


def _classify_units(units: list) -> tuple[list, list, list, list, list, list]:
    """按控制/调度状态把活跃 unit 分成六组。"""
    live = [u for u in units
            if u.control_state != "retired" and not u.superseded_by]
    done = [u for u in live if u.phase == "COMPLETED"]
    failed = [u for u in live if u.phase == "FAILED"]
    running = [u for u in live
               if u.schedule_state == "running" and not u.terminal]
    blocked_units = [u for u in live
                     if u.schedule_state == "blocked" and not u.terminal
                     and u.control_state == "running"]
    paused_units = [u for u in live
                    if u.control_state in ("paused", "pausing", "requested")]
    return live, done, failed, running, blocked_units, paused_units


def _topic_age_s(topic, now: datetime):
    updated = parse_ts(str(topic.updated_at or ""))
    if not updated:
        return None
    return round((now - updated.replace(tzinfo=None)).total_seconds())


def _freshness_block(topic, age_s, state: str) -> dict:
    return {
        "updated_at": str(topic.updated_at or "") or None,
        "age_s": age_s,
        "stale": bool(age_s is not None and age_s > 3600
                      and state in ("running", "blocked")),
    }


def task_view(store: TopicStore, topic, *, decisions: list[dict],
              quarantined: dict | None, now: datetime) -> dict:
    """单个任务的人读投影。decisions 为该任务的 needs-human 条目。"""
    name = topic.name
    phase = str(topic.phase or "")
    units, units_note = _units(store, name)
    (live, done, failed, running, blocked_units,
     paused_units) = _classify_units(units)
    state = _task_state(phase, decisions=decisions, quarantined=quarantined,
                        paused_units=paused_units, blocked_units=blocked_units,
                        running=running)
    now_sentence = _task_sentence(state, topic, phase, running,
                                  paused_units, blocked_units)
    blocker = _task_blocker(topic, decisions=decisions,
                            quarantined=quarantined, failed=failed,
                            state=state, blocked_units=blocked_units,
                            live=live)
    remaining = [_clip(u.goal, 80) for u in live if not u.terminal][:8]
    age_s = _topic_age_s(topic, now)
    decision = _task_decision(decisions, quarantined)
    headline = f"{STATE_LABEL[state]} · {now_sentence}"
    return {
        "id": name,
        "title": _clip(topic.goal, 120) or name,
        "state": {"code": state, "label": STATE_LABEL[state],
                  "severity": _SEVERITY[state]},
        "headline": headline,
        "now": {"sentence": now_sentence,
                "actor": "human" if state == "needs_you" else "system",
                "since": str(topic.updated_at or "") or None},
        "blocker": blocker,
        "progress": {
            "units_done": len(done), "units_total": len(live),
            "units_failed": len(failed),
            "units_running": len(running),
            "remaining": remaining,
            "next": remaining[0] if remaining else None,
            "note": units_note,
        },
        "spend": _spend(topic, live),
        "decision": decision,
        "next_actions": _next_actions(
            state, name, has_decision=bool(decision)),
        "freshness": _freshness_block(topic, age_s, state),
        "amendment": _amendment_summary(store, name),
        "_phase": phase,
    }


def _amendment_summary(store: TopicStore, name: str) -> dict:
    try:
        from agent_stack.apps import amendment_ledger as AM
        rows = AM.amendments(store, name)
    except Exception:  # noqa: swallow（修订账读不到时投影标注未知，不整页崩）
        return {"version": None, "latest": None,
                "unknown_reason": "修订账本读取失败"}
    if not rows:
        return {"version": 0, "latest": None}
    last = rows[-1]
    return {"version": int(last.get("version") or len(rows)),
            "latest": {"kind": last.get("kind", ""),
                       "text": _clip(str(last.get("text") or ""), 120),
                       "at": last.get("at", "")}}


def _merge_structured_decisions(life: Path | None, pending: dict) -> None:
    """按 sig 从 needs-human 账本合并结构化 decision；失败静默走翻译兜底。"""
    try:
        from agent_stack.runtime.paths import life_dir as _life_dir
        _ledger = (Path(life) if life else _life_dir()) \
            / "needs-human.jsonl"
        _by_sig = {}
        for _ln in _ledger.read_text(
                encoding="utf-8").splitlines():
            if _ln.strip():
                _row = json.loads(_ln)
                if isinstance(_row, dict) and _row.get("decision"):
                    _by_sig[str(_row.get("sig") or "")] = \
                        _row["decision"]
        for _item in pending.get("items") or []:
            if str(_item.get("sig") or "") in _by_sig:
                _item["decision"] = _by_sig[str(_item["sig"])]
    except Exception:  # noqa: swallow（结构化合并失败时走自由文本翻译兜底）
        pass


def _group_pending_items(store: TopicStore, items: list):
    """有现存 topic 的按 topic 归并，其余进 orphan。"""
    by_topic: dict[str, list[dict]] = {}
    orphans: list[dict] = []
    for item in items:
        topic_name = str(item.get("topic") or "")
        if topic_name and store.exists(topic_name):
            by_topic.setdefault(topic_name, []).append(item)
        else:
            orphans.append(item)
    return by_topic, orphans


def _load_pending_decisions(store: TopicStore, life: Path | None):
    """加载待人工条目并按 topic 归并；返回 (by_topic, orphans, quarantined)。

    待人工账整体读不到时降级为一条 orphan 错误项，不整页崩。
    """
    decisions_by_topic: dict[str, list[dict]] = {}
    orphan_decisions: list[dict] = []
    quarantined: dict = {}
    try:
        from agent_stack.flow import human_actions as HA
        pending = HA.list_pending(life=life, store=store)
        # list_pending 不透传 decision 字段；按 sig 从账本合并结构化决策
        _merge_structured_decisions(life, pending)
        decisions_by_topic, orphan_decisions = _group_pending_items(
            store, pending.get("items") or [])
        quarantined = {q["topic"]: q for q in
                       (HA.list_quarantined(store=store).get("items")
                        or [])}
    except Exception as exc:  # noqa: swallow（待人工账读不到时投影降级并标注，不整页崩）
        quarantined = {}
        orphan_decisions = [{"id": "", "problem":
                             f"待人工清单读不到：{type(exc).__name__}: {exc}",
                             "needs": "检查 life 目录", "actions": []}]
    return decisions_by_topic, orphan_decisions, quarantined


def _build_task_views(store: TopicStore, decisions_by_topic: dict,
                      quarantined: dict, now: datetime,
                      include_done: bool) -> list[dict]:
    tasks = []
    for topic in store.list():
        if topic.phase == "closed" and not include_done:
            continue
        tasks.append(task_view(
            store, topic,
            decisions=decisions_by_topic.get(topic.name, []),
            quarantined=quarantined.get(topic.name), now=now))
    tasks.sort(key=lambda t: (t["state"]["severity"],
                              -(t["freshness"]["age_s"] or 0)))
    return tasks


def _build_attention(tasks: list[dict],
                     orphan_decisions: list[dict]) -> list[dict]:
    attention = []
    for t in tasks:
        if t["decision"]:
            attention.append({"task": t["id"], **t["decision"]})
    for item in orphan_decisions:
        attention.append({"task": None, **_decision(item)})
    return attention


def _count_states(tasks: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t["state"]["code"]] = counts.get(t["state"]["code"], 0) + 1
    return counts


def _verdict(counts: dict[str, int], tasks: list[dict]) -> str:
    if counts.get("needs_you"):
        return f"{counts['needs_you']} 个任务需要你决定"
    if counts.get("blocked"):
        return f"{counts['blocked']} 个任务卡住了"
    if counts.get("running"):
        # 超过 1 小时没有状态更新的 running 任务要点名：否则页面说
        # 「正在推进，无需介入」，实际早就停死在旧账本上。
        stale = sum(1 for t in tasks
                    if (t.get("state") or {}).get("code") == "running"
                    and (t.get("freshness") or {}).get("stale"))
        if stale:
            return (f"{counts['running']} 个任务正在推进"
                    f"（{stale} 个超过 1 小时没有更新，疑似停滞）")
        return f"{counts['running']} 个任务正在推进，无需你介入"
    if tasks:
        return "没有正在推进的任务"
    return "还没有任务"


def snapshot(store: TopicStore | None = None, *,
             life: Path | None = None,
             now: datetime | None = None,
             include_done: bool = False) -> dict:
    """全部任务的驾驶舱投影。只读，不写账本。"""
    store = store or TopicStore()
    now = now or datetime.now()

    (decisions_by_topic, orphan_decisions,
     quarantined) = _load_pending_decisions(store, life)

    tasks = _build_task_views(
        store, decisions_by_topic, quarantined, now, include_done)

    attention = _build_attention(tasks, orphan_decisions)

    counts = _count_states(tasks)
    verdict = _verdict(counts, tasks)
    return {
        "contract": CONTRACT,
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "verdict": verdict,
        "counts": counts,
        "attention": attention,
        "tasks": tasks,
    }


def task_snapshot(store: TopicStore, name: str, *,
                  life: Path | None = None,
                  now: datetime | None = None) -> dict:
    """单个任务投影；不存在时抛带下一步的 UserError。"""
    if not store.exists(name):
        raise not_found("任务", name,
                        list_cmd="python3 scripts/flow.py cockpit")
    snap = snapshot(store, life=life, now=now, include_done=True)
    for t in snap["tasks"]:
        if t["id"] == name:
            return t
    raise not_found("任务", name,
                    list_cmd="python3 scripts/flow.py cockpit")


# ── 人话渲染 ─────────────────────────────────────────────────

def _spend_text(spend: dict) -> str:
    bits = [f"调用 {spend['calls']} 次"]
    if spend.get("calls_pct") is not None:
        bits[0] += f"（预算 {spend['calls_pct']}%）"
    if spend.get("tokens") is not None:
        bits.append(f"token {spend['tokens']:,}")
    elif spend.get("unknown_reason"):
        bits.append(f"token 未知（{spend['unknown_reason']}）")
    if spend.get("active_s"):
        bits.append(f"活跃 {spend['active_s'] / 60:.1f} 分钟")
    return " · ".join(bits)


def render_task(t: dict) -> str:
    lines = [f"[{t['state']['label']}] {t['id']} — {t['title']}",
             f"  现在：{t['now']['sentence']}"]
    if t.get("blocker"):
        who = "等你" if t["blocker"]["owner"] == "human" else "系统处理中"
        lines.append(f"  卡点（{who}）：{t['blocker']['label']}")
    p = t["progress"]
    if p["units_total"]:
        lines.append(f"  进度：子任务 {p['units_done']}/{p['units_total']} "
                     f"完成" + (f"，{p['units_failed']} 个失败"
                                if p["units_failed"] else "")
                     + (f"；还差：{p['next']}" if p.get("next") else ""))
    lines.append(f"  已花：{_spend_text(t['spend'])}")
    if t["freshness"].get("stale"):
        lines.append("  ⚠ 超过 1 小时没有状态更新，可能停滞")
    d = t.get("decision")
    if d:
        lines.append(f"  需要你决定：{d['question']}")
        for opt in d["options"]:
            lines.append(f"    · {opt['label']}：{opt['effect']}")
            lines.append(f"      {opt['cmd']}")
        lines.append(f"    不决定：{d['default_if_no_decision']}")
    if t["next_actions"]:
        lines.append("  你可以：" + "；".join(
            f"{a['label']}（{a['cmd']}）" for a in t["next_actions"][:3]))
    return "\n".join(lines)


def render(snap: dict) -> str:
    lines = [f"任务驾驶舱 · {snap['verdict']}（{snap['generated_at']}）"]
    if not snap["tasks"]:
        lines.append("  还没有任务。提交第一个："
                     'python3 scripts/flow.py submit "<目标>"')
        return "\n".join(lines)
    for t in snap["tasks"]:
        lines.append(render_task(t))
    return "\n".join(lines)


# ── 人话控制：只报任务名，内部参数系统自解 ───────────────────

def _root_unit(store: TopicStore, name: str):
    units, _ = _units(store, name)
    roots = [u for u in units if not u.parent_id]
    if roots:
        return sorted(roots, key=lambda u: u.created_seq)[0]
    return units[0] if units else None


def _require_task(store: TopicStore, name: str):
    if not store.exists(name):
        raise not_found("任务", name,
                        list_cmd="python3 scripts/flow.py cockpit")
    topic = store.load(name)
    if topic.phase in ("closed", "failed", "legacy"):
        raise UserError(
            code="invalid_state",
            what=f"任务 {name} 已{STATE_LABEL.get('done' if topic.phase == 'closed' else 'failed', topic.phase)}，不能再控制",
            why=f"当前阶段 {topic.phase}",
            next_cmd=f"python3 scripts/flow.py result {name}")
    return topic


def pause_task(store: TopicStore, name: str, *, instruction: str = "",
               who: str = "human") -> dict:
    """暂停整个任务（根 Unit 闭包）。带 instruction = 暂停并准备重规划。"""
    _require_task(store, name)
    root = _root_unit(store, name)
    if root is None:
        raise UserError(
            code="invalid_state", what=f"任务 {name} 还没有子任务树",
            why="任务尚在排队/分级，推进器还没建树",
            next_cmd=f"python3 scripts/flow.py watch {name}")
    from agent_stack.flow import quad_intervention as QI
    try:
        out = QI.request_pause(store, name, root.unit_id,
                               instruction=instruction, who=who)
    except QI.QuadInterventionError as exc:
        raise UserError(
            code="invalid_state", what=f"暂停 {name} 被拒绝",
            why=str(exc),
            next_cmd=f"python3 scripts/flow.py cockpit {name}") from exc
    return {"ok": True, "task": name, "action": "pause",
            "replan": bool(instruction), "detail": out,
            "next": f"python3 scripts/flow.py resume {name}"}


def resume_task(store: TopicStore, name: str, *, steer: str = "",
                who: str = "human") -> dict:
    """恢复暂停的任务。pause_id/epoch 从账本自解，人不用填。"""
    _require_task(store, name)
    units, _ = _units(store, name)
    paused = [u for u in units if u.control_state == "paused"
              and u.pause_id]
    if not paused:
        topic = store.load(name)
        # 系统自暂停（infra / upstream / budget / fair / unit:error / p0）只把
        # Topic 投影成 paused，没有 Unit 级 pause_id；此前 resume_task 只查
        # Unit 暂停 → cockpit 提示「恢复推进」但 resume 必报不在暂停状态。
        # 人工点名恢复时清掉 Topic 暂停投影，让下一拍照常推进；冷却/退避
        # 仍是自动恢复的默认节拍，这里等价于「立即试一次」。
        if str(topic.phase) == "paused":
            back = topic.paused_at_phase or "running"
            prev = topic.paused_by or ""
            store.set_phase(name, back, paused_by="", paused_at_phase="",
                            control_state="active")
            # 自暂停还会把根 Unit 标成 blocked_by=infra/budget；清掉它，
            # 否则 resume 后到下一拍前驾驶舱仍显示「卡住了」。
            try:
                from agent_stack.store.quad import QuadStore
                qs = QuadStore(store, name)
                root = qs.load(str(topic.unit_id or "root"))
                if (not root.terminal
                        and str(root.schedule_state) == "blocked"
                        and set(root.blocked_by or ()) <= {"infra", "budget"}):
                    qs.update(root.unit_id, expected_rev=root.rev,
                              schedule_state="ready", blocked_by=[])
            except Exception:  # noqa: BLE001 # noqa: swallow（清投影失败不阻恢复）
                pass
            store.append_event(name, {
                "event": "topic.resumed", "to": back,
                "by": who, "from": prev, "manual": True})
            return {"ok": True, "task": name, "action": "resume",
                    "detail": {"self_pause": True, "from": prev, "to": back},
                    "next": f"python3 scripts/flow.py watch {name}"}
        raise UserError(
            code="invalid_state", what=f"任务 {name} 不在暂停状态",
            why="没有处于 paused 的子任务（可能还在暂停中或已在推进）",
            next_cmd=f"python3 scripts/flow.py cockpit {name}")
    # 暂停闭包的根 = 被暂停且父级未被同一 pause_id 暂停的那个
    paused_ids = {u.unit_id for u in paused}
    roots = [u for u in paused if u.parent_id not in paused_ids]
    target = sorted(roots or paused, key=lambda u: u.created_seq)[0]
    from agent_stack.flow import quad_intervention as QI
    try:
        out = QI.resume(store, name, target.unit_id,
                        request_id=target.pause_id,
                        expected_epoch=int(target.epoch),
                        steer=steer, who=who)
    except QI.QuadInterventionError as exc:
        raise UserError(
            code="invalid_state", what=f"恢复 {name} 被拒绝",
            why=str(exc),
            next_cmd=f"python3 scripts/flow.py cockpit {name}") from exc
    return {"ok": True, "task": name, "action": "resume",
            "detail": out,
            "next": f"python3 scripts/flow.py watch {name}"}


def steer_task(store: TopicStore, name: str, message: str, *,
               who: str = "human") -> dict:
    """中途补一句要求：落人工意见，后续会话注入。不回退阶段——
    要改目标/加硬约束请用 pause --instruction 重规划，明说区别。"""
    _require_task(store, name)
    if not str(message or "").strip():
        raise UserError(
            code="usage", what="steer 需要一句具体要求",
            why="空要求不会改变任何行为",
            next_cmd=f'python3 scripts/flow.py steer {name} "<要求>"')
    from agent_stack.flow import intervention as IV
    iv = IV.submit(store, name, scope="topic", prompt=message,
                   author=who, mode="steer")
    if iv.error:
        raise UserError(
            code="invalid_state", what=f"要求没能送达 {name}",
            why=iv.error,
            next_cmd=f"python3 scripts/flow.py cockpit {name}")
    return {"ok": True, "task": name, "action": "steer", "id": iv.id,
            "note": "已落账，后续会话会带上这条要求；它不回退已完成"
                    "阶段——改目标请 pause --instruction 后 resume",
            "next": f"python3 scripts/flow.py watch {name}"}
