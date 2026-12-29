"""swarm 视图：gate 面板/触发源/审批/A2A/Orca 投影（自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

from agent_stack.apps.swarm.views_common import (
    heapq,
    json,
    os,
    _stat,
    time,
    ThreadPoolExecutor,
    _FutureTimeout,
    datetime,
    Path,
    TopicStore,
    _guardrail_build_ledger,
    _guardrail_new_acc,
    _guardrail_scan_topic,
    ORCA_QUERY_ENV,
    _TRUTHY,
    _parse_ts,
)


# ── pending decision gates ───────────────────────────────────────────

_GATE_STATUSES = ("pending", "resolved", "cancelled", "expired")
_GATES_SOURCE = "flow.decision_gate 账本（life 目录）"


def _gates_unavailable(exc: OSError) -> dict:
    """decision 账本读不出来：计数一律 None，不写 0 冒充没 gate。"""
    return {"count": None, "items": None, "overdue_count": None,
            "gate_count": None, "gate_counts": None,
            "expired_count": None, "expired_items": None,
            "expired_truncated": None,
            "segments": None, "archive_segments": None,
            "rotation": None,
            "error": f"{type(exc).__name__}: {exc}",
            "source": _GATES_SOURCE}


def _gate_expired_item(g: dict) -> dict:
    resolution = g.get("resolution") if isinstance(
        g.get("resolution"), dict) else {}
    return {
        "gate_id": g.get("gate_id", ""), "kind": g.get("kind", ""),
        "question": g.get("question", ""),
        "topic": g.get("topic", ""), "unit_id": g.get("unit_id", ""),
        "task_id": g.get("task_id", ""),
        "decider": g.get("decider", ""),
        "asked_by": g.get("asked_by", ""),
        "created_at": g.get("created_at", ""),
        "expired_at": str(resolution.get("at") or ""),
        "expired_note": str(resolution.get("note") or "")[:300],
        "thread_count": len(g.get("thread") or []),
    }


def _gate_pending_item(g: dict, now: datetime) -> dict:
    created = _parse_ts(g.get("created_at") or "")
    return {
        "gate_id": g.get("gate_id", ""), "kind": g.get("kind", ""),
        "question": g.get("question", ""),
        "options": [{"id": o.get("id", ""), "label": o.get("label", "")}
                    for o in g.get("options") or []
                    if isinstance(o, dict)],
        "topic": g.get("topic", ""), "unit_id": g.get("unit_id", ""),
        "task_id": g.get("task_id", ""),
        "decider": g.get("decider", ""), "asked_by": g.get("asked_by", ""),
        "created_at": g.get("created_at", ""),
        "deadline": g.get("deadline", ""),
        "overdue": bool(g.get("overdue")),
        "wait_seconds": (max(0, int((now - created).total_seconds()))
                         if created else None),
        "thread_count": len(g.get("thread") or []),
    }


def pending_gates(*, life: Path | None = None,
                  now: datetime | None = None, limit: int = 50,
                  expired_limit: int = 10) -> dict:
    """待裁决 gate 清单 + 全状态计数/expired 墓碑/轮转段数。

    一次全量读（list_gates status=""，跨轮转保留段、同 id 最新段
    胜出）派生各面，不为 expired 再读一遍账本：count/items 仍是
    pending 子集（问题/选项/阻塞对象/等待时长，老的在前）；
    gate_counts 是去重后最新状态计数（词表外 status 计 unknown
    明示，这类 gate 既不阻塞也不在 pending 清单）；expired_items
    是轮转清理过期的墓碑行（新在前封顶 expired_limit，封顶明说
    expired_truncated），带 resolution 过期理由——过期解除阻塞
    不能在控制台静默消失。segments/archive_segments/rotation
    透传 list_gates 的轮转状态，计数只覆盖保留段（被清理段的
    终态行不覆盖，墓碑再被清理后 expired 计数随之减少）。

    等待时长 = now - created_at（秒）；created_at 坏或缺失写 None
    不写 0。账本不存在 = 真没有 gate，计数 0/段数 0（数过的
    结果）；账本段读不出来计数全写 None + error 明说，不冒充
    空账本（与 A2A push 面同口径）。
    """
    from agent_stack.flow import decision_gate as DG

    now = now or datetime.now()
    try:
        listed = DG.list_gates(status="", life=life, now=now)
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return _gates_unavailable(exc)
    rows = listed["items"]
    gate_counts = {s: 0 for s in (*_GATE_STATUSES, "unknown")}
    for g in rows:
        status = str(g.get("status") or "pending")
        gate_counts[status if status in gate_counts else "unknown"] += 1
    expired_rows = [g for g in rows
                    if str(g.get("status") or "") == "expired"]
    expired_items = [_gate_expired_item(g) for g in reversed(expired_rows)]
    items = []
    for g in rows:
        if str(g.get("status") or "pending") != "pending":
            continue
        items.append(_gate_pending_item(g, now))
    # 老的在前；算不出等待的排最后（不冒充新/旧）。
    items.sort(key=lambda x: (x["wait_seconds"] is None,
                              -(x["wait_seconds"] or 0)))
    cap = max(1, int(expired_limit))
    return {"count": len(items), "items": items[:limit],
            "overdue_count": sum(1 for i in items if i["overdue"]),
            "gate_count": len(rows), "gate_counts": gate_counts,
            "expired_count": len(expired_items),
            "expired_items": expired_items[:cap],
            "expired_truncated": len(expired_items) > cap,
            "segments": listed.get("segments"),
            "archive_segments": listed.get("archive_segments"),
            "rotation": listed.get("rotation"),
            "error": "", "source": _GATES_SOURCE}


# ── checker 面板分歧率汇总 ───────────────────────────────────────────

_PANEL_WORDS = ("pass", "reject", "manual", "infra")
_PANEL_TOPOLOGIES = ("majority", "debate", "mixture")
_PANEL_SEVERITIES = ("blocker", "major", "minor")


def _panel_bucket(value, allowed: tuple) -> str:
    """账本词表归桶：词表外/缺失写 unknown，不猜、不丢。"""
    word = str(value or "").strip().lower()
    return word if word in allowed else "unknown"


def _panel_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _panel_accumulate_votes(votes, vote_words: dict, checkers: dict,
                            models: dict) -> tuple:
    bad_votes = vote_entries = empty_checker = 0
    if votes is not None and not isinstance(votes, list):
        bad_votes += 1
        votes = []
    for vote in votes or []:
        if not isinstance(vote, dict):
            bad_votes += 1
            continue
        vote_entries += 1
        vote_words[_panel_bucket(vote.get("word"), _PANEL_WORDS)] += 1
        cid = str(vote.get("checker_id") or "").strip()
        if cid:
            checkers[cid] = checkers.get(cid, 0) + 1
        else:
            empty_checker += 1
        model = str(vote.get("auditor_model") or "").strip()
        if model:
            models[model] = models.get(model, 0) + 1
    return bad_votes, vote_entries, empty_checker


def _panel_accumulate_defects(defects, severities: dict) -> tuple:
    bad_defects = defect_total = supporters_total = 0
    if defects is not None and not isinstance(defects, list):
        bad_defects += 1
        defects = []
    for defect in defects or []:
        if not isinstance(defect, dict):
            bad_defects += 1
            continue
        defect_total += 1
        severities[_panel_bucket(defect.get("severity"),
                                 _PANEL_SEVERITIES)] += 1
        sup = _panel_int(defect.get("supporters"))
        supporters_total += sup if sup is not None and sup > 0 else 0
    return bad_defects, defect_total, supporters_total


def _panel_accumulate_meta(meta, judge_words: dict, debate_skipped: dict,
                           first_rates: list) -> tuple:
    bad_meta = tie = tie_known = weighted = downgraded = 0
    judge_blocked = judge = 0
    if meta is not None and not isinstance(meta, dict):
        bad_meta += 1
        meta = None
    if isinstance(meta, dict):
        if isinstance(meta.get("tie"), bool):
            tie_known += 1
            tie += meta["tie"]
        weighted += meta.get("weighted") is True
        downgraded += meta.get("pass_downgraded_by_defects") is True
        judge_blocked += meta.get("judge_pass_blocked_by_defects") is True
        if "judge_word" in meta:
            judge += 1
            word = _panel_bucket(meta.get("judge_word"), _PANEL_WORDS)
            judge_words[word] = judge_words.get(word, 0) + 1
        skipped = meta.get("debate_skipped")
        if isinstance(skipped, str) and skipped.strip():
            key = skipped.strip()[:64]
            debate_skipped[key] = debate_skipped.get(key, 0) + 1
        first = meta.get("first_round")
        if isinstance(first, dict):
            fr = first.get("disagreement_rate")
            if isinstance(fr, (int, float)) and not isinstance(fr, bool):
                first_rates.append(float(fr))
    return bad_meta, tie, tie_known, weighted, downgraded, judge_blocked, judge


def _panel_ledger(panels: list) -> dict:
    """面板结果账本汇总（第六十六批）：投票分布/平票/辩论轮次。

    只汇总已落账的 panel dict（checker_panel.PanelVerdict.to_dict
    形状），不重判、不调模型。口径：
    - conclusion/topology/vote word 按词表归桶，词表外/缺失进
      unknown 桶明说，不丢行也不猜词；
    - votes 是账本原判条目（辩论两轮都在内），vote_words 数
      条目不是独立 checker 数，note 明说；
    - 平票只认 meta.tie 是 bool，meta 缺失/坏形状计 tie_unknown，
      不把没记当没平票；tie_rate 分母是 meta 可判样本，无样本
      写 None；
    - rounds 非正整数进 unknown 桶；multi_round 是 rounds>=2
      样本（辩论真跑了复判轮），debate_skipped/judge 只认
      meta 明记，judge 参与数以 judge_word 在场为准；
    - 缺陷按 severity 归桶，supporters 只汇总正整数；
    - checker/model 参与分布封顶 20 + other 明说截断，空 id
      不进分布另计。坏子字段逐项计数，不静默当零。
    """
    conclusions = {w: 0 for w in (*_PANEL_WORDS, "unknown")}
    topologies = {t: 0 for t in (*_PANEL_TOPOLOGIES, "unknown")}
    vote_words = {w: 0 for w in (*_PANEL_WORDS, "unknown")}
    rounds_dist: dict = {}
    severities = {s: 0 for s in (*_PANEL_SEVERITIES, "unknown")}
    judge_words: dict = {}
    debate_skipped: dict = {}
    checkers: dict = {}
    models: dict = {}
    tie = tie_known = multi_round = debate = 0
    judge = judge_blocked = downgraded = weighted = 0
    valid_total = infra_total = vote_entries = 0
    defect_total = supporters_total = 0
    bad_votes = bad_defects = bad_meta = empty_checker = 0
    confidences: list = []
    first_rates: list = []
    rounds_known: list = []
    for panel in panels:
        conclusions[_panel_bucket(panel.get("conclusion"),
                                  _PANEL_WORDS)] += 1
        topo = _panel_bucket(panel.get("topology"), _PANEL_TOPOLOGIES)
        topologies[topo] += 1
        debate += topo == "debate"
        rounds = _panel_int(panel.get("rounds"))
        if rounds is None or rounds < 1:
            rounds_dist["unknown"] = rounds_dist.get("unknown", 0) + 1
        else:
            key = str(rounds)
            rounds_dist[key] = rounds_dist.get(key, 0) + 1
            rounds_known.append(rounds)
            multi_round += rounds >= 2
        valid = _panel_int(panel.get("valid_votes"))
        infra = _panel_int(panel.get("infra_votes"))
        valid_total += valid if valid is not None and valid > 0 else 0
        infra_total += infra if infra is not None and infra > 0 else 0
        conf = panel.get("confidence")
        if isinstance(conf, (int, float)) and not isinstance(conf, bool):
            confidences.append(float(conf))
        bv, ve, ec = _panel_accumulate_votes(
            panel.get("votes"), vote_words, checkers, models)
        bad_votes += bv
        vote_entries += ve
        empty_checker += ec
        bd, dt, st = _panel_accumulate_defects(
            panel.get("defects"), severities)
        bad_defects += bd
        defect_total += dt
        supporters_total += st
        bm, t, tk, w, dg, jb, j = _panel_accumulate_meta(
            panel.get("meta"), judge_words, debate_skipped, first_rates)
        bad_meta += bm
        tie += t
        tie_known += tk
        weighted += w
        downgraded += dg
        judge_blocked += jb
        judge += j

    def capped(dist: dict) -> tuple:
        ranked = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))
        top = dict(ranked[:20])
        other = sum(v for _, v in ranked[20:])
        return top, other, len(ranked) > 20

    checker_top, checker_other, checker_trunc = capped(checkers)
    model_top, model_other, model_trunc = capped(models)
    return {
        "conclusions": conclusions, "topologies": topologies,
        "vote_words": vote_words, "vote_entries": vote_entries,
        "valid_votes_total": valid_total,
        "infra_votes_total": infra_total,
        "tie_count": tie, "tie_known": tie_known,
        "tie_unknown": len(panels) - tie_known,
        "tie_rate": (round(tie / tie_known, 4) if tie_known else None),
        "rounds": rounds_dist,
        "avg_rounds": (round(sum(rounds_known) / len(rounds_known), 4)
                       if rounds_known else None),
        "max_rounds": (max(rounds_known) if rounds_known else None),
        "multi_round": multi_round, "debate_count": debate,
        "debate_skipped": debate_skipped,
        "first_round_samples": len(first_rates),
        "avg_first_round_disagreement": (
            round(sum(first_rates) / len(first_rates), 4)
            if first_rates else None),
        "judge_count": judge, "judge_words": judge_words,
        "judge_pass_blocked": judge_blocked,
        "pass_downgraded": downgraded, "weighted_count": weighted,
        "avg_confidence": (round(sum(confidences) / len(confidences), 4)
                           if confidences else None),
        "defect_total": defect_total, "defect_severities": severities,
        "supporters_total": supporters_total,
        "checkers": checker_top, "checkers_other": checker_other,
        "checkers_truncated": checker_trunc,
        "empty_checker_votes": empty_checker,
        "models": model_top, "models_other": model_other,
        "models_truncated": model_trunc,
        "bad_votes": bad_votes, "bad_defects": bad_defects,
        "bad_meta": bad_meta,
        "note": ("vote_words 数账本原判条目（辩论两轮都在内），"
                 "不是独立 checker 数；平票只认 meta.tie 明记，"
                 "未记计 tie_unknown；面板结论是证据不是交付许可"),
    }

# ── 触发源清单与最近派发 ─────────────────────────────────────────────

def _event_switch(enabled: tuple, domain: tuple,
                  defaults: tuple) -> dict:
    """事件开关三列：开启集/未开启集/默认关集合（doctor 同口径）。

    默认关类型没开是明示事实不是缺席：default_off_events 列全集，
    与 disabled 交集即「默认关且未开启」，enabled 交集即部署有意
    开启的默认关类型。合法域/默认集取 triggers 常量单一事实源。
    """
    return {
        "enabled": list(enabled),
        "disabled": [ev for ev in domain if ev not in enabled],
        "default_off": [ev for ev in domain if ev not in defaults],
    }


def _trigger_source_row(c, TR, last_run: dict) -> dict:
    """单源投影行：基础字段 + 事件开关/slash 白名单面（第三十四批）。

    开关面只对对应平台源给值，其余源写 None（不适用，不冒充
    默认）：slack 面认 signature_scheme=slack，linear 同理，
    github 面只认 webhook+github（github_issue kind 只认 issues
    形状，声明非默认值配置期已拒）。slash 默认关：空白名单 =
    slack_slash_enabled False 明示未开启，不靠缺席猜。secret
    只报是否配置（secret_configured），环境变量名与值都不进投影。
    """
    scheme = c.signature_scheme
    slack = scheme == "slack"
    linear = scheme == "linear"
    github = c.kind == TR.WEBHOOK and scheme == "github"
    return {
        "name": c.name, "kind": c.kind, "enabled": c.enabled,
        "interval_minutes": c.interval_minutes, "cron": c.cron,
        "last_run_slot": last_run.get(c.name),
        "signature_scheme": scheme,
        "signature_scheme_label": scheme or "generic",
        "secret_configured": bool(c.secret_env),
        "slack_events": _event_switch(
            c.slack_events, TR.SLACK_EVENT_TYPES,
            TR.SLACK_EVENT_TYPES) if slack else None,
        "slack_slash_commands": list(c.slack_slash_commands)
        if slack else None,
        "slack_slash_enabled": bool(c.slack_slash_commands)
        if slack else None,
        "linear_events": _event_switch(
            c.linear_events, TR.LINEAR_EVENT_TYPES,
            TR.LINEAR_DEFAULT_EVENTS) if linear else None,
        "github_events": _event_switch(
            c.github_events, TR.GITHUB_EVENT_TYPES,
            TR.GITHUB_DEFAULT_EVENTS) if github else None,
    }


def triggers_view(store: TopicStore | None = None, *,
                  config_path: Path | str | None = None,
                  state_path: Path | str | None = None,
                  ledger_path: Path | str | None = None,
                  recent: int = 10) -> dict:
    """触发源清单（enabled 的，load_triggers 口径）+ 最近派发。

    每源带事件开关/slash 白名单面（第三十四批，doctor 同口径）：
    slack/linear/github 事件开启集/未开启集/默认关集合三列，
    默认关没开明示不靠缺席猜；slash 空白名单明示未开启（默认
    关）；不适用平台的源该面写 None。secret 只报是否配置。
    最近派发两个来源互相印证：泵状态的 last_run 时隙（schedule
    源）与 topic 来源标签 `submitted_by=trigger:<name>`（所有源
    派发建的 topic）。配置坏掉不抛给控制台：error 字段明说，
    清单写 None（读不到）而不是空表冒充没配置。

    ledger 子面是受理账本计数（第三十四批）：受理/过滤/拒绝
    三态与逐源计数、最近几行（落账已脱敏不含正文）；账本
    关闭（AGENT_STACK_TRIGGER_LEDGER=off）或读不出来时计数
    null 明示，不写 0 冒充没 dispatch 过。配置坏掉时账本
    计数照常给——历史流水不因当前配置坏了就不可见。
    """
    from agent_stack.gateways.external import trigger_ledger as TLEDGER
    from agent_stack.gateways.external import trigger_pump as PUMP
    from agent_stack.gateways.external import triggers as TR

    store = store or TopicStore()
    try:
        configs = TR.load_triggers(config_path)
        error = ""
    except TR.TriggerError as exc:
        configs, error = None, str(exc)
    spath = Path(state_path) if state_path else PUMP._state_path()
    last_run: dict = {}
    try:
        state = json.loads(spath.read_text(encoding="utf-8"))
        if isinstance(state, dict) and isinstance(state.get("last_run"), dict):
            last_run = state["last_run"]
    except (OSError, ValueError):  # noqa: swallow（无泵状态=从未泵过，last_run 空是事实）
        last_run = {}
    sources = None
    if configs is not None:
        sources = [_trigger_source_row(c, TR, last_run) for c in configs]
    dispatched = []
    for t in store.list():
        by = str(getattr(t.tag, "submitted_by", "") or "")
        if by.startswith("trigger:"):
            dispatched.append({
                "trigger": by[len("trigger:"):], "topic": t.name,
                "phase": t.phase, "created_at": t.created_at,
                "goal": str(t.goal or "")[:120],
            })
    dispatched.sort(key=lambda x: str(x["created_at"] or ""))
    return {"sources": sources, "error": error,
            "recent_dispatched": dispatched[-recent:],
            "dispatched_total": len(dispatched),
            "ledger": TLEDGER.ledger_summary(path=ledger_path,
                                             recent=recent),
            "source": "config/triggers.json + 泵状态 + topic 来源标签"
                      " + 受理账本"}

# ── pending tool-approval gates 单列 ─────────────────────────────────

def _is_tool_approval(g: dict) -> bool:
    """tool-approval gate 的账本指纹（gate_for_tool_approval 写入）：
    external.source 为主判据，asked_by/dedupe_key 前缀兜底旧行。"""
    ext = g.get("external") if isinstance(g.get("external"), dict) else {}
    return (ext.get("source") == "tool_approval"
            or str(g.get("asked_by") or "").startswith("tool-approval:")
            or str(g.get("dedupe_key") or "").startswith("tool-approval:"))


def _tool_approval_item(g: dict, now) -> dict:
    """单条工具审批 gate 的控制台行（角色前缀剥离、等待秒数）。"""
    ext = g.get("external") if isinstance(g.get("external"), dict) else {}
    asked_by = str(g.get("asked_by") or "")
    created = _parse_ts(g.get("created_at") or "")
    return {
        "gate_id": g.get("gate_id", ""),
        "tool": str(ext.get("tool") or ""),
        "category": str(ext.get("category") or ""),
        "arguments_summary": str(ext.get("arguments_summary") or ""),
        "role": (asked_by[len("tool-approval:"):]
                 if asked_by.startswith("tool-approval:") else ""),
        "topic": g.get("topic", ""), "unit_id": g.get("unit_id", ""),
        "decider": g.get("decider", ""),
        "created_at": g.get("created_at", ""),
        "deadline": g.get("deadline", ""),
        "overdue": bool(g.get("overdue")),
        "escalated_at": g.get("escalated_at", ""),
        "wait_seconds": (max(0, int((now - created).total_seconds()))
                         if created else None),
    }


def _approval_category_counts(items: list) -> tuple[dict, dict]:
    """按类别/工具聚合计数，空值归到 "(未知)"。"""
    by_category: dict[str, int] = {}
    by_tool: dict[str, int] = {}
    for i in items:
        cat = i["category"] or "(未知)"
        tool = i["tool"] or "(未知)"
        by_category[cat] = by_category.get(cat, 0) + 1
        by_tool[tool] = by_tool.get(tool, 0) + 1
    return by_category, by_tool


def pending_tool_approvals(*, life: Path | None = None,
                           now: datetime | None = None,
                           limit: int = 50) -> dict:
    """待审批的工具调用单列：工具/类别/参数摘要/等待时长，老的在前。

    pending_gates 是全部待裁决（含 question/blocker/orca 权限），
    这里只挑工具执行前审批——它挡的是正在等裁决的 agent 会话，
    控制台要能一眼看到「哪个工具、什么参数、在等谁批」。
    参数摘要建 gate 时已脱敏（tool_approval 口径），原样透传。
    与 pending_gates 同一本账：段读不出来计数全写 None + error
    明说，不抛给控制台、也不写 0 冒充没待审批。
    """
    from agent_stack.flow import decision_gate as DG

    now = now or datetime.now()
    try:
        rows = DG.list_gates(status="pending", life=life, now=now)["items"]
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return {"count": None, "items": None, "overdue_count": None,
                "by_category": None, "by_tool": None,
                "error": f"{type(exc).__name__}: {exc}",
                "source": "flow.decision_gate 账本 tool_approval 子集"}
    items = []
    for g in rows:
        if not _is_tool_approval(g):
            continue
        items.append(_tool_approval_item(g, now))
    items.sort(key=lambda x: (x["wait_seconds"] is None,
                              -(x["wait_seconds"] or 0)))
    by_category, by_tool = _approval_category_counts(items)
    return {"count": len(items), "items": items[:limit],
            "overdue_count": sum(1 for i in items if i["overdue"]),
            "by_category": by_category, "by_tool": by_tool, "error": "",
            "source": "flow.decision_gate 账本 tool_approval 子集"}

# ── A2A 委派记录汇总 ─────────────────────────────────────────────────

_A2A_EVENTS = ("unit.a2a_delegate.started",
               "unit.a2a_delegate.completed",
               "unit.a2a_delegate.failed",
               "unit.a2a_delegate.config_error")


def a2a_delegations(store: TopicStore | None = None, name: str = "",
                    *, limit: int = 800, recent: int = 10) -> dict:
    """A2A 远端委派记录：started/completed/failed/config_error 计数、
    按 delegate 分组、最近几条终态。

    来源是 quad_runner 写进 topic 事件账本的 unit.a2a_delegate.*
    （ledger_row 形状）。没开过委派就没有这类事件——count 0、
    成功率 None（数过、没有），不写 0%。started 无终态的差额
    单列 in_flight_or_lost：可能是正在跑，也可能是进程死在半路，
    账本分不出来，不冒充任何一种。
    """
    from agent_stack.apps import console as C

    store = store or TopicStore()
    counts = {"started": 0, "completed": 0, "failed": 0,
              "config_error": 0}
    by_delegate: dict[str, dict] = {}
    rows = []
    for e in C.events(store, name, limit=limit):
        ev = str(e.get("event") or "")
        if ev not in _A2A_EVENTS:
            continue
        phase = ev.rsplit(".", 1)[-1]
        counts[phase] += 1
        delegate = str(e.get("delegate") or "")
        if delegate:
            d = by_delegate.setdefault(
                delegate, {"started": 0, "completed": 0, "failed": 0})
            if phase in d:
                d[phase] += 1
        if phase == "started":
            continue
        rows.append({
            "topic": e.get("topic", ""), "ts": e.get("ts", ""),
            "phase": phase, "delegate": delegate,
            "card_name": e.get("card_name", ""),
            "skill": e.get("skill", ""), "task_id": e.get("task_id", ""),
            "state": e.get("state", ""), "ok": e.get("ok"),
            "error_kind": e.get("error_kind", ""),
            "why": str(e.get("why") or "")[:200],
            "polls": e.get("polls"), "text_chars": e.get("text_chars"),
            "on_failure": e.get("on_failure", ""),
        })
    terminal = counts["completed"] + counts["failed"]
    return {
        **counts,
        "count": sum(counts.values()),
        "success_rate": (round(counts["completed"] / terminal, 4)
                         if terminal else None),
        "in_flight_or_lost": max(0, counts["started"] - terminal),
        "by_delegate": by_delegate,
        "recent": rows[-recent:],
        "source": "topic events.jsonl 的 unit.a2a_delegate.* 事件",
    }


# ── A2A push 回调事件面 ──────────────────────────────────────────────

def _a2a_push_accumulate(rows: list[dict]):
    by_kind: dict[str, int] = {}
    by_state: dict[str, int] = {}
    terminal_counts: dict[str, int] = {}
    tasks: dict[str, dict] = {}
    for idx, r in enumerate(rows):
        kind = str(r.get("kind") or "(未知)")
        state = str(r.get("state") or "")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        if state:
            by_state[state] = by_state.get(state, 0) + 1
        if r.get("final") is True:
            key = state or "(无 state)"
            terminal_counts[key] = terminal_counts.get(key, 0) + 1
        task_id = str(r.get("task_id") or "")
        t = tasks.setdefault(task_id, {
            "task_id": task_id, "events": 0, "final_events": 0,
            "kinds": {}, "states": {}, "context_id": "",
            "latest_kind": "", "latest_state": "", "latest_at": "",
            "terminal": False, "_last_idx": idx})
        t["events"] += 1
        t["final_events"] += 1 if r.get("final") is True else 0
        t["kinds"][kind] = t["kinds"].get(kind, 0) + 1
        if state:
            t["states"][state] = t["states"].get(state, 0) + 1
        if r.get("context_id"):
            t["context_id"] = str(r["context_id"])
        t["latest_kind"] = kind
        t["latest_state"] = state
        t["latest_at"] = str(r.get("received_at") or "")
        t["terminal"] = r.get("final") is True
        t["_last_idx"] = idx
    return by_kind, by_state, terminal_counts, tasks


def _a2a_push_recent(rows: list[dict], recent: int) -> list[dict]:
    return [{
        "event_id": str(r.get("event_id") or ""),
        "received_at": str(r.get("received_at") or ""),
        "kind": str(r.get("kind") or ""), "task_id": str(r.get("task_id")),
        "context_id": str(r.get("context_id") or ""),
        "state": str(r.get("state") or ""),
        "final": r.get("final") is True,
        "artifact_id": str(r.get("artifact_id") or ""),
        "text_chars": len(str(r.get("text") or "")),
        "text_preview": str(r.get("text") or "")[:200],
    } for r in rows[-max(1, int(recent)):]]


def a2a_push_events(*, path: Path | str | None = None, recent: int = 10,
                    scan_limit: int = 2000, max_tasks: int = 50) -> dict:
    """A2A push 回调账本投影：最近事件/按 task 分组/终态计数。

    只读扫账本尾部 scan_limit 行（truncated 明说窗口外还有），
    计数都是窗口内真数过的。账本不存在 = 从未收到回调，count 0
    是事实；账本读不出来写 error + count None，不冒充空账本。
    坏行计数 bad_rows 不静默。by_task 按最近活动降序封顶
    max_tasks，task_count 是窗口内全部 task 数，封顶明说
    by_task_truncated。terminal 按每 task 最新一条是否 final
    判（final 后续跑的 task 不算终态，与轮询互斥提示同口径）；
    terminal_counts 是 final 事件按 state 的计数。
    文本落账时已脱敏，这里只给预览截断不整包透传。
    """
    from agent_stack.gateways.external import a2a_push as PUSH

    try:
        scan = PUSH.scan_push_ledger(path=path, scan_limit=scan_limit)
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return {"count": None, "error": f"{type(exc).__name__}: {exc}",
                "recent": None, "by_task": None, "task_count": None,
                "terminal_counts": None, "terminal_tasks": None,
                "segments": None, "archive_segments": None,
                "rotation": None,
                "source": "a2a-push-events.jsonl 回调账本"}
    rows = scan["rows"]
    by_kind, by_state, terminal_counts, tasks = _a2a_push_accumulate(rows)
    ordered = sorted(tasks.values(), key=lambda t: -t["_last_idx"])
    by_task = {}
    for t in ordered[:max(1, int(max_tasks))]:
        by_task[t["task_id"]] = {k: v for k, v in t.items()
                                 if not k.startswith("_")}
    recent_rows = _a2a_push_recent(rows, recent)
    return {
        "count": len(rows), "bad_rows": scan["bad_rows"],
        "ledger_exists": scan["exists"],
        # total_lines 是轮转保留段内总行数（被清理段不覆盖），
        # 段数/轮转配置随投影给出，计数覆盖范围明说。
        "total_lines": scan["total_lines"],
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "rotation": scan["rotation"],
        "truncated": scan["truncated"], "error": "",
        "by_kind": by_kind, "by_state": by_state,
        "terminal_counts": terminal_counts,
        "terminal_total": sum(terminal_counts.values()),
        "task_count": len(tasks),
        "terminal_tasks": sum(1 for t in tasks.values() if t["terminal"]),
        "by_task": by_task,
        "by_task_truncated": len(tasks) > len(by_task),
        "recent": recent_rows,
        "latest_at": (str(rows[-1].get("received_at") or "")
                      if rows else None),
        "source": "a2a-push-events.jsonl 回调账本"
                  "（gateways.external.a2a_push）",
    }

# ── Orca task/worker 查询面（显式开关才调 CLI）──────────────────────

def _orca_unavailable(enabled: bool, status: str, why: str) -> dict:
    """没查到数时的统一形状：计数一律 None，不写 0 冒充空。"""
    return {"enabled": enabled, "available": False, "status": status,
            "count": None, "by_status": None, "tasks": None,
            "tasks_truncated": None, "workers": None,
            "error": why if status == "unavailable" else "",
            "why": why,
            "source": "agents.drivers.orca 只读查询"
                      "（orchestration task-list/dispatch-show）"}


def orca_tasks(*, enabled: bool | None = None, driver=None,
               opts: dict | None = None, cwd=None,
               limit: int = 50, worker_limit: int = 20) -> dict:
    """Orca 编排面汇总：task 状态计数 + dispatched worker 摘要。

    这是 swarm_views 里唯一调外部 CLI 的面，纪律单独定：
    1. **显式开关才调**：enabled 缺省读 AGENT_STACK_ORCA_CONSOLE_QUERY
       （truthy 词表同全仓，写错词按关）；关时连 OrcaDriver 都不
       构造、一条命令都不发，status=disabled、计数 None。
    2. **缺失明说 unavailable**：开关开了但 Orca 没装/没运行/编排
       未启用/返回形状坏，一律 status=unavailable + error 原文，
       count/by_status/tasks/workers 全 None——绝不写 0 冒充
       「Orca 里没有任务」。
    3. **只读命令面**：task-list 全量计数（by_status 按文档词表
       补零，零是真数过的），worker 摘要只对 dispatched 的 task
       逐个 dispatch-show（Orca 无 worker-list，这是派生面），
       封顶 worker_limit 并明说 truncated；单个 task 的 dispatch
       读不到记进该行 error，不把整面判死（task 刚派发还没
       dispatch 是合法中间态），也不冒充有 worker。
    driver 可注入（测试假 CLI 经 opts.command 走同一路径；
    直接注入 driver 时仍受 enabled 开关管辖）。
    """
    if enabled is None:
        enabled = str(os.environ.get(ORCA_QUERY_ENV) or "") \
            .strip().lower() in _TRUTHY
    if not enabled:
        return _orca_unavailable(
            False, "disabled",
            f"开关 {ORCA_QUERY_ENV} 未开：默认不调 Orca CLI、不探活")
    from agent_stack.agents.drivers.orca import (
        OrcaDriver, OrcaQueryError, TASK_STATUSES)

    drv = driver if driver is not None else OrcaDriver(
        "orca-console", opts)
    try:
        tasks = drv.list_tasks(cwd)
    except OrcaQueryError as exc:
        return _orca_unavailable(True, "unavailable", str(exc)[:500])
    by_status = {s: 0 for s in TASK_STATUSES}
    for t in tasks:
        by_status[t["status"]] = by_status.get(t["status"], 0) + 1
    rows = [{
        "task_id": t["task_id"], "status": t["status"],
        "title": str(t.get("title") or "")[:120],
        "run_id": t.get("run_id", ""),
        "depends_on": list(t.get("depends_on") or []),
        "note": str(t.get("note") or "")[:200],
    } for t in tasks[:max(1, int(limit))]]
    dispatched = [t for t in tasks if t["status"] == "dispatched"]
    probe = dispatched[:max(0, int(worker_limit))]
    w_items, w_by_status, w_by_agent = [], {}, {}
    w_errors = 0
    for t in probe:
        try:
            d = drv.get_dispatch(t["task_id"], cwd)
        except OrcaQueryError as exc:
            w_errors += 1
            w_items.append({"task_id": t["task_id"],
                            "dispatch_id": None, "status": None,
                            "agent": None, "terminal": None,
                            "stop_reason": None,
                            "error": str(exc)[:300]})
            continue
        w_items.append({
            "task_id": t["task_id"], "dispatch_id": d["dispatch_id"],
            "status": d.get("status", ""), "agent": d.get("agent", ""),
            "terminal": d.get("terminal", ""),
            "stop_reason": d.get("stop_reason", ""), "error": ""})
        skey = d.get("status") or "(未知)"
        w_by_status[skey] = w_by_status.get(skey, 0) + 1
        akey = d.get("agent") or "(未知)"
        w_by_agent[akey] = w_by_agent.get(akey, 0) + 1
    return {
        "enabled": True, "available": True, "status": "ok",
        "count": len(tasks), "by_status": by_status,
        "tasks": rows, "tasks_truncated": len(tasks) > len(rows),
        "workers": {
            "dispatched_tasks": len(dispatched),
            "probed": len(probe),
            "with_dispatch": len(probe) - w_errors,
            "errors": w_errors,
            "truncated": len(dispatched) > len(probe),
            "by_status": w_by_status, "by_agent": w_by_agent,
            "items": w_items,
        },
        "error": "", "why": "",
        "source": "agents.drivers.orca 只读查询"
                  "（orchestration task-list/dispatch-show）",
    }
