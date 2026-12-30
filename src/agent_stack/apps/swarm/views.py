"""控制台 swarm 面投影 —— 只读数据层（契约摘要）。

把 swarm 机制面（unit 树拓扑、decision gate、checker 面板、
触发源、tool-approval、A2A 委派/push、guardrail、审计、session、
依赖/gateway、doctor 历史、handoff/通信账本、Orca）投影成控制台
可直接渲染的 dict，接线为 dashboard 的 GET /api/console/swarm。
逐批扩面史与各面来源口径全文见
docs/SWARM_ORCA_REUSE_ZH.md 附录（原模块头迁出）。

纪律（与 apps/console.py 同）：

1. **只读**：不写状态、不建目录、不持锁；Orca 面是唯一调外部
   CLI 的面，显式开关才调，默认关连驱动都不构造。
2. **读不到写 null，不写 0**：0 只在真数过且为零时出现。
3. **每个数字带来源**：各面 source 明说账本/配置出处，密钥与
   路径原文不进投影。
4. overview 十五面逐面计时+错误隔离（单面坏只降级该面），
   可选并行投影；顶层 schema_version 当前 1，同版本只做加法，
   校验/兼容/diff 见 views_contract。

实现分布：本文件留 topology/panel/guardrail/handoff 公开入口与
全部 re-export 面（既有 import 路径、名字与测试 monkeypatch 面
不变）；activity/system/handoff 助手/doctor 历史/overview 组装/
契约分别在 views_activity/views_system/views_handoff/
views_doctor/views_overview/views_contract。
"""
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
from agent_stack.apps.swarm.views_activity import (
    _GATE_STATUSES,
    _GATES_SOURCE,
    _gates_unavailable,
    _gate_expired_item,
    _gate_pending_item,
    pending_gates,
    _PANEL_WORDS,
    _PANEL_TOPOLOGIES,
    _PANEL_SEVERITIES,
    _panel_bucket,
    _panel_int,
    _panel_accumulate_votes,
    _panel_accumulate_defects,
    _panel_accumulate_meta,
    _panel_ledger,
    _event_switch,
    _trigger_source_row,
    triggers_view,
    _is_tool_approval,
    pending_tool_approvals,
    _A2A_EVENTS,
    a2a_delegations,
    _a2a_push_accumulate,
    _a2a_push_recent,
    a2a_push_events,
    _orca_unavailable,
    orca_tasks,
)
from agent_stack.apps.swarm.views_system import (
    _DEPENDENCIES_SOURCE,
    _dep_warn,
    _dep_orca_item,
    _dep_hermes_item,
    _dep_agents_sdk_item,
    _dep_otel_item,
    _dep_tiktoken_item,
    dependencies_view,
    _GATEWAY_SOURCE,
    _GATEWAY_CAP,
    _gw_endpoint,
    _gw_credential,
    _gw_issues,
    _gw_provider_rows,
    _gw_driver_rows,
    _gw_config_out,
    _gw_issue_counts,
    gateway_view,
    _AUDIT_SOURCE,
    _audit_unavailable,
    audit_ledger,
    _SESSION_SOURCE,
    session_items_view,
)
from agent_stack.apps.swarm.views_handoff import (
    _capped_pairs,
    _deny_category,
    _handoff_error_category,
    _comm_queue_root,
    _scan_comm_files,
    _new_handoff_scan_state,
    _accumulate_handoff_payload,
    _scan_topic_handoffs,
    _collect_handoff_ledger,
)
from agent_stack.apps.swarm.views_doctor import (
    _DOCTOR_HISTORY_SOURCE,
    _DOCTOR_HISTORY_WINDOW,
    _DOCTOR_HISTORY_RECENT,
    ALERT_WORSENED_ENV,
    ALERT_ERROR_STREAK_ENV,
    EXPORT_DIR_ENV,
    _EXPORT_FORMATS,
    _EXPORT_HEAD_BYTES,
    EXPORT_SCAN_LIMIT,
    EXPORT_SCAN_LIMIT_ENV,
    _HISTORY_ERROR_CODES,
    _archived_at,
    _history_rows,
    _history_alerts_unknown,
    _alert_threshold_config,
    _probe_export_file,
    _doctor_exports_root,
    _doctor_history_compare,
    _history_error_codes,
    _history_worsened_block,
    _history_new_error_block,
    _history_alerts_summary,
    _export_scan_limit_config,
    _export_scan_window,
    _export_recognized,
    _export_note,
    _doctor_exports_status,
    doctor_history_view,
)
from agent_stack.apps.swarm.views_overview import (
    _run_face,
    _run_faces_parallel,
    _META_SOURCE,
    PARALLEL_ENV,
    PARALLEL_WORKERS_ENV,
    PARALLEL_TIMEOUT_ENV,
    _PARALLEL_DEFAULT_WORKERS,
    _PARALLEL_DEFAULT_TIMEOUT_MS,
    _PARALLEL_MAX_TIMEOUT_MS,
    _parallel_config,
    _overview_probe_default,
    _overview_source,
    _build_overview_meta,
    swarm_overview,
)
from agent_stack.apps.swarm.views_contract import (
    _FACE_KEYS,
    _OPTIONAL_FACES,
    OVERVIEW_SCHEMA_VERSION,
    _LEGACY_CORE_FACES,
    _META_MODES,
    _is_number,
    _validate_meta_scalars,
    _validate_meta_face,
    _validate_meta_faces,
    _validate_meta_lists,
    _validate_meta_counts,
    _validate_meta,
    validate_overview,
    overview_schema_compatibility,
    OVERVIEW_DIFF_SCHEMA_VERSION,
    _DIFF_FACE_LABELS,
    _META_VOLATILE_KEYS,
    _strip_volatile,
    _strip_meta_volatile,
    _failed_faces,
    _overview_diff_side,
    _diff_failed_faces,
    _diff_face_result,
    _diff_verdict,
    diff_overviews,
    render_overview_diff_text,
)

__all__ = ["unit_topology", "pending_gates", "panel_summary",
           "triggers_view", "pending_tool_approvals", "a2a_delegations",
           "a2a_push_events", "guardrail_summary", "orca_tasks",
           "handoff_ledger",
           "dependencies_view", "gateway_view", "audit_ledger",
           "session_items_view", "doctor_history_view",
           "swarm_overview", "validate_overview",
           "overview_schema_compatibility",
           "diff_overviews", "render_overview_diff_text",
           "OVERVIEW_SCHEMA_VERSION",
           "OVERVIEW_DIFF_SCHEMA_VERSION"]


# ── unit 树拓扑投影 ──────────────────────────────────────────────────

def unit_topology(store: TopicStore | None = None, name: str = "") -> dict:
    """单 topic 的 unit 树：流语法投影字符串 + 结构化节点/边。

    投影失败（id 含语法字符、根不唯一、成环）不抛给控制台：
    projection 写 None、why 写原因，结构化部分照常给——画不出
    一行字符串不等于整棵树不可见。check 带 check_topology
    结构校验（第六十六批：环/孤儿/重复边/多父/缺引用/父子不
    一致逐类明说），根口径同投影（唯一无 parent_id 者），
    校验只诊断不改调度裁决；无 unit 时 check 照常给（empty
    明说），不写 None 冒充查过没问题。
    """
    from agent_stack.flow import topology_projection as TP
    from agent_stack.store.quad import QuadStore

    store = store or TopicStore()
    try:
        topic = store.load(name)
    except KeyError:
        return {"ok": False, "why": "topic not found", "name": name}
    from agent_stack.flow.engine_router import QUAD_ENGINE
    if topic.engine_version != QUAD_ENGINE:
        return {"ok": False, "why": "topic is not a Quad workflow",
                "name": name}
    units = QuadStore(store, name).list()
    nodes = [{"unit_id": u.unit_id, "parent_id": u.parent_id or "",
              "phase": u.phase, "children_ids": list(u.children_ids),
              "depends_on": list(u.depends_on),
              "execution_mode": u.execution_mode,
              "control_state": u.control_state}
             for u in units]
    edges = [{"src": d, "dst": u.unit_id}
             for u in units for d in u.depends_on]
    phases: dict[str, int] = {}
    for u in units:
        phases[u.phase] = phases.get(u.phase, 0) + 1
    roots = [u.unit_id for u in units if not u.parent_id]
    projection, why = None, ""
    if units:
        try:
            projection = TP.project_tree(
                units, root_id=roots[0] if len(roots) == 1 else "")
        except TP.ProjectionError as exc:
            why = str(exc)
    else:
        why = "topic 尚无 unit 记录"
    check = TP.check_topology(
        units, root_id=roots[0] if len(roots) == 1 else "")
    return {"ok": True, "name": name, "projection": projection,
            "check": check,
            "projection_why": why, "root": roots[0] if len(roots) == 1
            else None, "roots": roots, "nodes": nodes, "edges": edges,
            "phases": phases, "unit_count": len(units),
            "source": "store/quad unit 记录 + flow.topology_projection"}

def panel_summary(store: TopicStore | None = None, name: str = "",
                  *, limit: int = 800, recent: int = 10) -> dict:
    """从 topic 事件账本读面板分歧：样本数/均值/峰值/最近几条。

    面板默认关，没开过就没有 panel 事件——count 0、均值 None，
    这是"数过、没有"，不是读不到。坏 panel 字段（非 dict、
    分歧率非数）跳过并计数，不静默当 0 分歧。第六十六批同面
    带 ledger 账本汇总（投票分布/平票/辩论轮次，只读汇总
    已落账 panel dict，口径见 _panel_ledger）。
    """
    from agent_stack.apps import console as C

    store = store or TopicStore()
    rows, panels, bad = [], [], 0
    for e in C.events(store, name, limit=limit):
        panel = e.get("panel")
        if panel is None:
            continue
        if not isinstance(panel, dict):
            bad += 1
            continue
        rate = panel.get("disagreement_rate")
        if not isinstance(rate, (int, float)) or isinstance(rate, bool):
            bad += 1
            continue
        panels.append(panel)
        meta = panel.get("meta")
        rows.append({
            "topic": e.get("topic", ""), "event": e.get("event", ""),
            "ts": e.get("ts", ""), "outcome": e.get("outcome", ""),
            "disagreement_rate": float(rate),
            "topology": panel.get("topology", ""),
            "valid_votes": panel.get("valid_votes"),
            "infra_votes": panel.get("infra_votes"),
            "conclusion": panel.get("conclusion", ""),
            "rounds": panel.get("rounds"),
            "tie": (meta.get("tie") if isinstance(meta, dict)
                    and isinstance(meta.get("tie"), bool) else None),
        })
    rates = [r["disagreement_rate"] for r in rows]
    return {
        "count": len(rows), "bad_rows": bad,
        "avg_disagreement": (round(sum(rates) / len(rates), 4)
                             if rates else None),
        "max_disagreement": (max(rates) if rates else None),
        "unanimous": sum(1 for r in rates if r == 0.0),
        "ledger": _panel_ledger(panels),
        "recent": rows[-recent:],
        "source": "topic events.jsonl 的 panel 字段（review_loop 账本）",
    }

# ── guardrail 助手已拆至 guardrail_ledger.py；此处保留公开入口与裁决 payload ──


def _reason_list(raw) -> list[str]:
    from agent_stack.apps.swarm.guardrail_ledger import reason_list
    return reason_list(raw)

def _guardrail_adjudication_payload(acc: dict, total_hits: int) -> dict:
    adjudicated = acc["adjudicated"]
    marked_fp = acc["marked_fp"]
    return {
        "adjudicated_events": adjudicated,
        "adjudicated_entries": acc["adjudication_entries"],
        "marked_false_positive_events": marked_fp,
        "confirmed_events": acc["confirmed"],
        "unknown_verdict_events": acc["unknown_verdict"],
        "unadjudicated_events": total_hits - adjudicated,
        "false_positive_rate": (
            round(marked_fp / adjudicated, 4) if adjudicated else None),
        "marked_false_positive_share_of_hits": (
            round(marked_fp / total_hits, 4) if total_hits else None),
        "bad_shapes": acc["adjudication_bad"],
        "orphan_markers": acc["adjudication_orphan"],
        "meta_marked_events": acc["adj_meta_events"],
        "ledger_events": acc["adj_ledger_events"],
        "ledger_rows": acc["adj_ledger_rows"],
        "ledger_bad_rows": acc["adj_ledger_bad"],
        "ledger_applied_targets": acc["adj_ledger_applied"],
        "ledger_unapplied_targets": acc["adj_ledger_unapplied"],
        "note": ("误报只认显式裁决：转录 meta 标记"
                 "（guardrail_adjudication/guardrail_review/"
                 "guardrail_false_positive）或旁路裁决账本"
                 "（guardrail-adjudications.jsonl，第六十八批"
                 "回写面，最新行覆盖 meta 标记、指纹对不上"
                 "不应用计 unapplied）；未标记命中不推断误报"
                 "或真阳性，无裁决样本时 false_positive_rate "
                 "写 None"),
    }


def guardrail_summary(store: TopicStore | None = None, name: str = "",
                      *, recent: int = 10,
                      per_key_limit: int = 200) -> dict:
    """guardrail 命中统计：input 预筛 / output tripwire / 回放预筛。

    来源是转录 meta（session 收口点写入）：input_prescreen 与
    guardrail_tripped 是理由列表，session_items_guardrail 是
    {tripped, markers}（markers 是命中标记**数**，旧形状也可能是
    标签列表）。只统计真数过的转录条目：scanned_entries 是
    分母，命中率无分母写 None。坏行（serde 校验不过/meta
    非 dict）计数 bad_rows 不静默当干净，也不进分母冒充条目。
    name 空 = 全部 topic。

    第六十七批同面带 ledger 账本汇总（tripwire 分布/误报标记
    口径，只读汇总已落账 meta，不重跑护栏）：
    - 命中事件与命中条目分开数：一条转录可同时 input+output
      命中，total_hits/hit_rate 是事件口径（hit_rate 可 >1，
      旧口径保留），ledger.entry_hit_rate 才是条目口径；
    - input/output 生产者只在命中时写 meta，检查过多少条无账
      可查——checked_entries 写 None 明说未知，不拿 scanned
      冒充检查分母；回放面每查必写 dict，checked/clean/errors
      是真数；
    - 误报只认显式裁决（meta 标记见 _guardrail_adjudication，
      或第六十八批旁路裁决账本 agents.guardrail_adjudication，
      最新行覆盖 meta、来源分开计数、指纹不符不应用）：
      无标记的命中计 unadjudicated，false_positive_rate 分母
      是已裁决事件、无裁决样本写 None，不把命中当误报、也
      不把没标记当真阳性；校准语料数字不是生产裁决；
    - 坏子字段（理由形状/markers/tripped/error/裁决标记）逐项
      计数，分布封顶 20 + other 明说截断；每 key 只读尾部
      per_key_limit 条，窗口截断的 key 数与省略条数明说。
    """
    store = store or TopicStore()
    names = [name] if name else [t.name for t in store.list()]
    from agent_stack.agents import guardrail_adjudication as GA
    acc = _guardrail_new_acc()
    for topic in names:
        _guardrail_scan_topic(store, topic, per_key_limit, acc, GA)
    ledger = _guardrail_build_ledger(
        acc, names, per_key_limit,
        adjudication_payload=_guardrail_adjudication_payload)
    scanned = acc["scanned"]
    total_hits = sum(acc["hits"].values())
    return {
        "scanned_entries": scanned, "bad_rows": acc["bad"],
        **acc["hits"], "total_hits": total_hits,
        "hit_rate": (round(total_hits / scanned, 4) if scanned else None),
        "by_reason": acc["by_reason"], "by_role": acc["by_role"],
        "ledger": ledger,
        "recent": acc["rows"][-recent:],
        "source": "转录 meta（input_prescreen/guardrail_tripped/"
                  "session_items_guardrail）",
    }

# ── handoff / 通信账本汇总（第六十七批）──────────────────────────────

def _collect_comm_ledger(env_map: dict, env, queue_root, policy,
                         cap: int, recent: int) -> dict:
    from agent_stack.gateways.message import denial_ledger as DLEDGER
    from agent_stack.gateways.message import queue as Q
    from agent_stack.gateways.message.flows import (
        CommunicationPolicy, validate_message)
    qroot, root_source = _comm_queue_root(queue_root, env_map, env, Q)
    comm: dict = {"root_source": root_source, "exists": None,
                  "error": "", "candidate_count": None,
                  "scanned_count": None, "truncated": None,
                  "count": None, "bad_files": None,
                  "directions": None, "pairs": None,
                  "pairs_other": None, "pairs_truncated": None,
                  "types": None, "states": None,
                  "priorities": None, "read": None,
                  "unread": None, "triggering": None,
                  "group_recipients": None,
                  "completion_group_violations": None,
                  "policy_enabled": None, "policy_error": "",
                  "denied": None, "denied_reasons": None,
                  "denied_recent": None, "recent": None,
                  "denial_ledger": None}
    # 矩阵解析：参数优先，env 声明次之；声明坏掉明说不回退全通。
    pol = policy
    if pol is None:
        raw_flows = str(env_map.get("AGENT_STACK_COMM_FLOWS")
                        or "").strip()
        if raw_flows:
            try:
                pol = CommunicationPolicy(
                    [s.strip() for s in raw_flows.replace(";", ",")
                     .split(",") if s.strip()])
            except ValueError as exc:
                comm["policy_error"] = (
                    f"AGENT_STACK_COMM_FLOWS 声明非法：{exc}")
    comm["policy_enabled"] = pol is not None

    if qroot is None:
        comm["error"] = ("注入 env 未给 AGENT_STACK_QUEUE/"
                         "AGENT_STACK_HOME，队列根未配置，"
                         "通信计数未知（不是零条消息）")
    elif not qroot.exists():
        comm.update(exists=False, candidate_count=0, scanned_count=0,
                    truncated=False, count=0, bad_files=0,
                    directions={}, pairs=[], pairs_other=0,
                    pairs_truncated=False, types={}, states={},
                    priorities={}, read=0, unread=0, triggering=0,
                    group_recipients=0,
                    completion_group_violations=0, recent=[])
        if pol is not None:
            comm.update(denied=0, denied_reasons={},
                        denied_recent=[])
    elif not qroot.is_dir():
        comm.update(exists=True,
                    error="队列根不是目录，通信计数未知")
    else:
        comm["exists"] = True
        err, payload = _scan_comm_files(
            qroot, cap, recent, pol, validate_message, _deny_category, Q)
        if err:
            comm["error"] = err
        else:
            comm.update(payload)

    # ── 拒绝真账（第六十八批，与复核 denied 并列不相加）──
    denial = DLEDGER.denial_summary(queue_root=qroot, env=env_map,
                                    scan_limit=cap, recent=recent)
    denial.pop("path", None)  # 队列根路径不进投影（同历史面纪律）
    comm["denial_ledger"] = denial
    return comm

def handoff_ledger(store: TopicStore | None = None, name: str = "",
                   *, queue_root: Path | str | None = None,
                   policy=None, env: dict | None = None,
                   limit: int = 2000, recent: int = 10) -> dict:
    """handoff/通信账本只读汇总：方向分布 + 拒绝原因复核。

    通信账：队列存量消息的方向（sender_kind→recipient_kind、
    发送→收件对封顶）、类型/状态/优先级/已读/触发类/群发
    分布，完成类群发违规单列。拒绝两数并列（第六十八批）：
    comm.denial_ledger 是拒绝真账汇总（denial_ledger，
    路径剥除不进投影）；comm.denied 是矩阵启用（policy 参数
    或 env AGENT_STACK_COMM_FLOWS）时存量消息逐条过
    check_message 的复核数——按当前声明会被拒，与真账
    不是同一数。矩阵未启用/声明坏掉 denied 写 None 明说，
    不写 0 冒充没被拒过，真账不受影响照常给。队列根不
    存在真零（从未用过队列），是文件/读不出来计数
    None + error。坏消息文件计数不丢行。

    handoff 账：各 topic（name 给了只扫该 topic）unit 的
    handoff.payload 现场校验汇总——outcome 分布、from→to
    方向对封顶、校验错误分类、双 ID 完成信号数与重复幂等
    键数（重复投递痕迹）、无 payload 的 handoff 数、坏
    payload 形状数。unit 坏账（corrupt_units）计数明说。

    正文纪律：消息 content 与 handoff summary 永不进投影，
    recent 只给方向/类型/状态/outcome 元数据。扫描有界：
    队列文件与 unit 各封顶 limit（队列按 mtime 最近优先），
    超限 truncated 明说窗口口径，计数是窗口内真数不是全量。
    """
    env_map = dict(os.environ) if env is None else dict(env)
    cap = max(1, int(limit))
    comm = _collect_comm_ledger(env_map, env, queue_root, policy, cap, recent)
    handoff_part = _collect_handoff_ledger(
        store or TopicStore(), name, cap, recent)
    return {
        "comm": comm,
        "handoff": handoff_part,
        "note": ("denial_ledger.count 是拒绝真账上的拒绝尝试数"
                 "（落账失败/账本关闭期间的拒绝不在账上，计数"
                 "是下限；账本不存在写 0 只表示账上没有，从未"
                 "拒绝与账本从未启用分不开）；denied 是存量消息"
                 "按当前通信矩阵复核的结果，与真账不是同一数、"
                 "不相加；矩阵未启用时 denied 写未知、真账照常"
                 "给；denial_ledger.trend 逐分类激增判定（近窗对基线"
                 "均值，覆盖不全写 unknown）。handoff 校验错误同为存量 payload 现场"
                 "复核。消息正文与 handoff summary 不进投影"
                 "（真账正文只存指纹）。"),
        "source": ("通信队列存量消息文件 + comm-denial-events.jsonl "
                   "拒绝真账 + 各 topic unit 的 handoff.payload"
                   "（只读汇总，不调模型）"),
    }
