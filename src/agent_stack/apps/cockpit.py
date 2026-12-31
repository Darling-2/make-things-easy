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

#: 短标签（徽章/步进条/表格用）：与上面的句子版同住本模块、
#: 同为唯一事实源。2026-12-30 批4 前 console.js 自带一份
#: PHASE_CN/PHASE_EN/WS_CN/WS_EN，措辞与后端漂移（tagged 后端
#: 「已分级」前端「已标记」）；现由 labels() 随投影下发，
#: 前端只渲染、缺失回退英文原词不编造。
PHASE_LABEL = {
    "received": "收到", "tagged": "已分级", "discovering": "探索",
    "planning": "规划", "dispatched": "已派发", "running": "执行",
    "assembling": "汇总", "merging": "合并", "final_review": "终审",
    "closed": "结束", "paused": "暂停", "failed": "失败",
    "legacy": "旧版遗留", "quarantined": "隔离",
    "executing": "推进中", "planned": "已计划", "landed": "已落地",
    "released": "已发布", "active": "进行中", "pending": "等待",
    "blocked": "阻塞", "stalled": "停滞", "cancelled": "取消",
    "skeleton_planning": "骨架规划", "expanding": "递归展开",
    "research_dispatching": "探索派发",
    "interface_refining": "接口精炼",
    "execution_dispatching": "执行派发",
    "merged_verify": "合并复验", "tail_planning": "收尾规划",
    "INIT": "初始化", "MICRO_PLANNING": "微规划",
    "EXPLORING": "探索", "EXECUTING": "执行",
    "AGGREGATING": "汇总", "MACRO_PLANNING": "宏规划",
    "WAITING_CHILDREN": "等待子单元",
    "COMPLETED": "完成", "FAILED": "失败",
    # workstream 状态（与 phase 同表下发，前端不再分两份查）
    "succeeded": "成功", "verifying": "验收中",
    "reviewing": "审查中", "revising": "返工中",
    "exploring": "探索中", "explorer_check": "回执待检",
}
PHASE_LABEL_EN = {
    "received": "Received", "tagged": "Tagged",
    "discovering": "Discovery", "planning": "Planning",
    "dispatched": "Dispatched", "running": "Execution",
    "assembling": "Assembly", "merging": "Merge",
    "final_review": "Final review", "closed": "Closed",
    "paused": "Paused", "failed": "Failed", "legacy": "legacy",
    "quarantined": "Quarantined", "executing": "Running",
    "planned": "Planned", "landed": "Landed",
    "released": "Released", "active": "Active",
    "pending": "Pending", "blocked": "Blocked",
    "stalled": "Stalled", "cancelled": "Cancelled",
    "skeleton_planning": "Skeleton planning",
    "expanding": "Expanding",
    "research_dispatching": "Research dispatch",
    "interface_refining": "Interface refining",
    "execution_dispatching": "Execution dispatch",
    "merged_verify": "Merged verify",
    "tail_planning": "Tail planning",
    "INIT": "Init", "MICRO_PLANNING": "Micro planning",
    "EXPLORING": "Exploring", "EXECUTING": "Executing",
    "AGGREGATING": "Aggregating",
    "MACRO_PLANNING": "Macro planning",
    "WAITING_CHILDREN": "Waiting children",
    "COMPLETED": "Completed", "FAILED": "Failed",
    "succeeded": "Succeeded", "verifying": "Verifying",
    "reviewing": "Reviewing", "revising": "Reworking",
    "exploring": "Exploring", "explorer_check": "Awaiting check",
}


def labels() -> dict:
    """随投影下发的标签表（单一事实源，批4 同源收敛）。

    console 总览/心跳与驾驶舱 snapshot 都带这一份；前端删掉
    自有 PHASE_CN 等表后只读这里，读不到回退英文原词。
    decision_options 让 console 待办卡与驾驶舱共用同一套
    动作人话与后果（含 resolve 不唤醒明说）。
    """
    return {
        "phase": dict(PHASE_LABEL),
        "phase_en": dict(PHASE_LABEL_EN),
        "topic_phase": dict(TOPIC_PHASE_LABEL),
        "unit_phase": dict(UNIT_PHASE_LABEL),
        "state": dict(STATE_LABEL),
        "decision_options": {
            action: {"label": label, "effect": effect}
            for action, (label, effect) in DECISION_OPTIONS.items()
        },
    }


_RUNNING_PHASES = frozenset({
    "discovering", "planning", "dispatched", "running", "assembling",
    "merging", "final_review", "skeleton_planning", "expanding",
    "research_dispatching", "interface_refining",
    "execution_dispatching", "merged_verify", "tail_planning"})
_QUEUED_PHASES = frozenset({"received", "tagged"})

#: 驾驶舱 snooze 按钮的固定挂起时长。卡片文案、cmd 与服务端
#: （agent-dashboard _cockpit_action）必须同口径——此前服务端写死
#: 168h 而卡片只说「一段时间」，人点「稍后再说」等于挂一周却不知情。
SNOOZE_DURATION = "168h"
SNOOZE_LABEL = "7 天"

#: needs-human 动作的人话语义与后果。resolve/snooze 不唤醒工作，
#: 必须明说——旧 UI 只给按钮名，人以为点了任务就会继续。
#: allow/deny 是 gate 镜像行的真裁决（直达 decision_gate），
#: 与 resolve 的「只关提醒」完全不同，必须分开讲清。
DECISION_OPTIONS = {
    "resolve": ("标记已处理", "只关闭提醒，不会唤醒任务"),
    "snooze": ("稍后再说",
               f"挂起 {SNOOZE_LABEL}后自动重新提醒；任务保持现状，不推进"),
    "retry": ("恢复推进", "放回队列继续跑，并关闭这条提醒"),
    "recover": ("一键恢复", "恢复到隔离前继续跑"),
    "allow": ("允许",
              "裁决放行：被这条 gate 挡住的动作（工具调用/外部委派等）"
              "将真正执行，任务继续推进"),
    "deny": ("拒绝",
             "裁决拒绝：被挡住的动作不会执行，执行者收到拒绝后"
             "换一条路继续，任务不因此终止"),
    "provided": ("已提供所需信息",
                 "裁决为已提供信息：执行者按裁决备注里的信息继续"),
    "proceed_without": ("无此信息继续",
                        "裁决为无此信息继续：执行者换一条路推进"),
}

#: attention 队列上限（防账本异常时整页爆炸）；超出部分计数明说。
ATTENTION_LIMIT = 50
#: 「最近完成」分区默认条数（验收入口，够回看近期交付即可）。
RECENT_DONE_LIMIT = 10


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


def _decision_cmd(action: str, item_id: str) -> str:
    """决策卡选项的等价 CLI 命令，必须真实可执行。

    allow/deny 不是 needs-human 子命令，而是 resolve 的裁决选项
    （human_actions CLI 形状：resolve <编号> [allow|deny]）；
    snooze 必须带时长。此前统一拼 ``needs-human {action} {id}``
    生成的是不存在的命令。
    """
    if action not in ("resolve", "snooze", "retry", "recover"):
        # gate 裁决选项（allow/deny/自定义）统一走 resolve 带选项。
        return f"agent-stack needs-human resolve {item_id} {action}"
    if action == "snooze":
        return (f"agent-stack needs-human snooze {item_id} "
                f"{SNOOZE_DURATION}")
    return f"agent-stack needs-human {action} {item_id}".strip()


def _waiting(item: dict, now: datetime | None) -> dict:
    """待决等待时长：first_seen/at 有据才算，读不到写 null 不编。"""
    first = str(item.get("first_seen") or item.get("at") or "")
    waiting_s = None
    label = ""
    if first and now is not None:
        seen = parse_ts(first)
        if seen is not None:
            waiting_s = max(0, round(
                (now - seen.replace(tzinfo=None)).total_seconds()))
            if waiting_s >= 86400:
                label = f"已等 {waiting_s // 86400} 天"
            elif waiting_s >= 3600:
                label = f"已等 {waiting_s // 3600} 小时"
            elif waiting_s >= 60:
                label = f"已等 {waiting_s // 60} 分钟"
            else:
                label = "刚刚出现"
    return {"first_seen": first or None, "waiting_s": waiting_s,
            "waiting_label": label}


def _decision_options(item: dict) -> list:
    """按可执行动作生成选项；gate 自定义裁决选项的文案以 gate 写者为准。"""
    raw_choices = {}
    raw_decision = item.get("decision")
    if isinstance(raw_decision, dict):
        for i, o in enumerate(raw_decision.get("options") or []):
            if isinstance(o, dict):
                raw_choices[str(o.get("id") or "").strip()
                            or f"opt{i + 1}"] = o
    options = []
    for action in item.get("actions") or []:
        if action in raw_choices and item.get("gate_id"):
            # gate 自定义裁决选项：文案以 gate 写者为准。
            label = _clip(raw_choices[action].get("label")
                          or action, 80)
            effect = _clip(raw_choices[action].get("effect")
                           or "按此裁决继续", 160)
        else:
            label, effect = DECISION_OPTIONS.get(
                action, (action, "执行该动作（语义见系统文档）"))
        options.append({"action": action, "label": label,
                        "effect": effect,
                        "cmd": _decision_cmd(
                            action, str(item.get("id", "")))})
    return options


def _apply_structured_decision(card: dict, item: dict) -> None:
    """结构化决策行（apps.decision schema）优先：问题/选项后果/
    默认结果/截止以写者为准，动作按钮仍按可执行动作生成。"""
    raw = item.get("decision")
    if not isinstance(raw, dict):
        return
    from agent_stack.flow.human_decision import validate_decision
    if not validate_decision(raw):
        card["question"] = _clip(raw["question"], 200)
        card["default_if_no_decision"] = _clip(
            raw["default_if_no_decision"], 200)
        card["deadline"] = raw.get("deadline")
        card["deadline_unknown_reason"] = (
            "" if raw.get("deadline") else "写者未设截止时间")
        card["choices"] = [
            {"id": str(o.get("id") or "").strip()
                   or f"opt{i + 1}",
             "label": _clip(o["label"], 80),
             "effect": _clip(o["effect"], 160)}
            for i, o in enumerate(raw["options"])]
        card["structured"] = True


def _apply_legacy_proposal(card: dict, item: dict) -> None:
    """旧行（批3 前自由文本）同样给推进/不做可点选项：
    此前 Web resolve 不收 note，点了等于把提案埋掉。
    choice id 与 human_actions._KIND_CHOICE_IDS 同口径。"""
    if card.get("choices") or card["kind"] != "personal-proposal":
        return
    card["question"] = _clip(
        item.get("problem") or card["question"], 200)
    card["choices"] = [
        {"id": "approve", "label": "推进",
         "effect": "按提案目标自主立项交付（已过检查者评审）"},
        {"id": "reject", "label": "不做",
         "effect": "归档该提案，不立项"},
    ]
    card["default_if_no_decision"] = (
        "提案一直挂着等你拍板，系统不立项")


def _decision(item: dict, now: datetime | None = None) -> dict:
    """把一条 needs-human 自由文本条目翻译成决策卡。

    条目本身没有结构化选项/后果/截止（写入方只写 problem/needs），
    这里按可执行动作生成选项与后果，并明说不决定的默认结果——
    人至少知道「不点会怎样、点了每个按钮会怎样」。
    """
    card = {
        "id": item.get("id", ""),
        "kind": str(item.get("kind") or ""),
        "gate_id": str(item.get("gate_id") or ""),
        "question": _clip(item.get("needs") or item.get("problem")
                          or "需要你处理", 160),
        "problem": _clip(item.get("problem"), 200),
        "options": _decision_options(item),
        "default_if_no_decision": "保持阻塞，任务不会自己推进",
        "deadline": None,
        "deadline_unknown_reason": "条目未记录截止时间",
        "structured": False,
        **_waiting(item, now),
    }
    _apply_structured_decision(card, item)
    _apply_legacy_proposal(card, item)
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
        # submit 只受理不推进：没常驻推进器时 queued 任务不会自己动，
        # run 必须出现在下一步里（与 onboarding/submit 同一口径）。
        # 常驻在跑时 run 会被租约明确拒绝，不会双跑。
        add("run", "没人推进时手动推进一轮",
            f"python3 scripts/flow.py run --topic {name}")
        add("pause", "暂停（可带新要求重规划）",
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


def _task_decision(decisions: list[dict], quarantined,
                   now: datetime | None = None):
    if decisions:
        return _decision(decisions[0], now)
    if not quarantined:
        return None
    return {
        "id": quarantined.get("id", ""),
        "kind": "quarantine",
        "gate_id": "",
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
        "structured": False,
        "why_not_recoverable": quarantined.get("why_not", ""),
        **_waiting({"first_seen": quarantined.get("updated_at")}, now),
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
    decision = _task_decision(decisions, quarantined, now)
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
        # 该任务全部待决条数：decision 只放第一条（卡片主问题），
        # attention 队列含全部；条数让任务卡能明说「另有 N 件」。
        "decision_count": len(decisions),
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
        # list_pending 已透传结构化 decision，不再回账本二次合并。
        pending = HA.list_pending(life=life, store=store)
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
                     decisions_by_topic: dict[str, list[dict]],
                     orphan_decisions: list[dict],
                     now: datetime) -> list[dict]:
    """待决定队列：一个任务的全部待决都进队列，不只第一条。

    此前只取 task.decision（第一条），同一任务挂 3 条待决时其余
    2 条在驾驶舱不存在——人处理完第一条以为清零，其实还有。
    隔离卡（无 needs-human 条目时的 task.decision）仍进队列。
    """
    attention = []
    for t in tasks:
        items = decisions_by_topic.get(t["id"]) or []
        if items:
            for item in items:
                attention.append({"task": t["id"],
                                  **_decision(item, now)})
        elif t["decision"]:
            attention.append({"task": t["id"], **t["decision"]})
    for item in orphan_decisions:
        attention.append({"task": None, **_decision(item, now)})
    return attention


def _recent_done(store: TopicStore,
                 decisions_by_topic: dict[str, list[dict]],
                 quarantined: dict, now: datetime,
                 limit: int) -> list[dict]:
    """最近完成分区：closed 任务按更新时间倒序限量。

    验收（accept/reject）只在 done 状态可执行；此前 snapshot 默认
    把 closed 全部过滤，驾驶舱的验收按钮永远等不到数据——交付
    闭环在 UI 上是断的。主 tasks 列表仍不含 done（进行中视图
    不被历史淹没），完成区单独成段。
    """
    if limit <= 0:
        return []
    closed = [t for t in store.list() if t.phase == "closed"]
    # 同一秒内关闭多条时 updated_at 分不出先后，名作确定性 tie-break，
    # 不让分区顺序随 store.list() 的内部次序漂移。
    closed.sort(key=lambda t: (str(t.updated_at or ""), t.name),
                reverse=True)
    return [task_view(store, t,
                      decisions=decisions_by_topic.get(t.name, []),
                      quarantined=quarantined.get(t.name), now=now)
            for t in closed[:limit]]


def _count_states(tasks: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t["state"]["code"]] = counts.get(t["state"]["code"], 0) + 1
    return counts


def _verdict(counts: dict[str, int], tasks: list[dict],
             attention_count: int) -> str:
    """一句话结论。待决按「件」计（含无任务归属的 orphan 条目）——
    此前只数 needs_you 任务，只有 orphan 待决时第一句话是
    「没有正在推进的任务」，而下方挂着待决定卡，自相矛盾。"""
    if attention_count:
        return f"{attention_count} 件需要你决定"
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
             include_done: bool = False,
             recent_done_limit: int = RECENT_DONE_LIMIT) -> dict:
    """全部任务的驾驶舱投影。只读，不写账本。

    tasks = 进行中任务（include_done 时含 closed，单任务查询用）；
    recent_done = 最近完成分区（验收入口，默认 10 条，0 关闭）；
    attention = 全部待决（上限 ATTENTION_LIMIT，超出计数明说）。
    """
    store = store or TopicStore()
    now = now or datetime.now()

    (decisions_by_topic, orphan_decisions,
     quarantined) = _load_pending_decisions(store, life)

    tasks = _build_task_views(
        store, decisions_by_topic, quarantined, now, include_done)
    recent_done = _recent_done(
        store, decisions_by_topic, quarantined, now, recent_done_limit)

    attention_all = _build_attention(
        tasks, decisions_by_topic, orphan_decisions, now)
    attention = attention_all[:ATTENTION_LIMIT]

    counts = _count_states(tasks)
    counts["attention"] = len(attention_all)
    counts["recent_done"] = len(recent_done)
    verdict = _verdict(counts, tasks, len(attention_all))
    return {
        "contract": CONTRACT,
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "verdict": verdict,
        "counts": counts,
        "attention": attention,
        "attention_truncated": max(
            0, len(attention_all) - ATTENTION_LIMIT),
        "tasks": tasks,
        "recent_done": recent_done,
        "labels": labels(),
    }


#: console 总览内嵌摘要的 attention 显示条数（总数另计，
#: 超出部分前端明说「还有 N 件，去驾驶舱」）。
SUMMARY_ATTENTION_LIMIT = 4


def summary(store: TopicStore | None = None, *,
            life: Path | None = None,
            now: datetime | None = None) -> dict:
    """给 console 总览内嵌的驾驶舱摘要（批4 同源收敛）。

    此前 console hero 结论是前端现算的优先级链、ov-human 卡
    自己拼按钮，与驾驶舱 verdict/attention 两套口径，同一时刻
    两页答案不同。现总览直接内嵌同一份 snapshot 的摘要：
    verdict/counts/attention（前 N + 总数）/generated_at，
    前端只渲染。读不到时由调用方写 null + 原因，不编造。
    """
    snap = snapshot(store, life=life, now=now, recent_done_limit=0)
    attention = snap["attention"]
    return {
        "contract": CONTRACT,
        "generated_at": snap["generated_at"],
        "verdict": snap["verdict"],
        "counts": snap["counts"],
        "attention": attention[:SUMMARY_ATTENTION_LIMIT],
        "attention_total": snap["counts"].get(
            "attention", len(attention)),
        "attention_truncated": snap["attention_truncated"],
        "labels": snap["labels"],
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
        extra = (f"（另有 {t['decision_count'] - 1} 件待决，见待决定队列）"
                 if t.get("decision_count", 0) > 1 else "")
        wait = f"（{d['waiting_label']}）" if d.get("waiting_label") else ""
        lines.append(f"  需要你决定：{d['question']}{wait}{extra}")
        for choice in d.get("choices") or []:
            lines.append(f"    选项 · {choice['label']}：{choice['effect']}")
        for opt in d["options"]:
            lines.append(f"    · {opt['label']}：{opt['effect']}")
            lines.append(f"      {opt['cmd']}")
        lines.append(f"    不决定：{d['default_if_no_decision']}")
        if d.get("deadline"):
            lines.append(f"    截止：{d['deadline']}")
    if t["next_actions"]:
        lines.append("  你可以：" + "；".join(
            f"{a['label']}（{a['cmd']}）" for a in t["next_actions"][:3]))
    return "\n".join(lines)


def render(snap: dict) -> str:
    lines = [f"任务驾驶舱 · {snap['verdict']}（{snap['generated_at']}）"]
    if not snap["tasks"] and not snap.get("recent_done"):
        if snap.get("attention"):
            for card in snap["attention"]:
                wait = (f"（{card['waiting_label']}）"
                        if card.get("waiting_label") else "")
                lines.append(f"  需要你决定：{card['question']}{wait}")
                for opt in card["options"]:
                    lines.append(f"    · {opt['label']}：{opt['effect']}")
                    lines.append(f"      {opt['cmd']}")
            return "\n".join(lines)
        lines.append("  还没有任务。提交第一个："
                     'python3 scripts/flow.py submit "<目标>"')
        return "\n".join(lines)
    for t in snap["tasks"]:
        lines.append(render_task(t))
    if snap.get("recent_done"):
        lines.append(f"最近完成（{len(snap['recent_done'])}，可验收）：")
        for t in snap["recent_done"]:
            lines.append(render_task(t))
    if snap.get("attention_truncated"):
        lines.append(f"  ⚠ 待决定队列另有 {snap['attention_truncated']} "
                     "件未显示：agent-stack needs-human list")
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


def _resume_self_paused_topic(store: TopicStore, name: str, topic,
                              who: str) -> dict:
    """系统自暂停（infra / upstream / budget / fair / unit:error / p0）只把
    Topic 投影成 paused，没有 Unit 级 pause_id；此前 resume_task 只查
    Unit 暂停 → cockpit 提示「恢复推进」但 resume 必报不在暂停状态。
    人工点名恢复时清掉 Topic 暂停投影，让下一拍照常推进；冷却/退避
    仍是自动恢复的默认节拍，这里等价于「立即试一次」。"""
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
        fields: dict = {}
        if (not root.terminal
                and str(root.schedule_state) == "blocked"
                and set(root.blocked_by or ()) <= {"infra", "budget"}):
            fields.update(schedule_state="ready", blocked_by=[])
        # 人工显式 resume = 「根因已处理，立即再试一次」：清掉熔断计数，
        # 否则旧 streak 残留会让修好环境后的第一次普通故障再次立刻暂停。
        if not root.terminal and (root.infra_streak or root.last_infra_at):
            fields.update(infra_streak=0, last_infra_at="")
        rounds = dict(root.rounds or {})
        if not root.terminal and rounds.get("step_error"):
            rounds["step_error"] = 0
            fields["rounds"] = rounds
        if fields and not root.terminal:
            qs.update(root.unit_id, expected_rev=root.rev, **fields)
    except Exception:  # noqa: BLE001 # noqa: swallow（清投影失败不阻恢复）
        pass
    store.append_event(name, {
        "event": "topic.resumed", "to": back,
        "by": who, "from": prev, "manual": True})
    return {"ok": True, "task": name, "action": "resume",
            "detail": {"self_pause": True, "from": prev, "to": back},
            "next": f"python3 scripts/flow.py watch {name}"}


def resume_task(store: TopicStore, name: str, *, steer: str = "",
                who: str = "human") -> dict:
    """恢复暂停的任务。pause_id/epoch 从账本自解，人不用填。"""
    _require_task(store, name)
    units, _ = _units(store, name)
    paused = [u for u in units if u.control_state == "paused"
              and u.pause_id]
    if not paused:
        topic = store.load(name)
        if str(topic.phase) == "paused":
            return _resume_self_paused_topic(store, name, topic, who)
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
