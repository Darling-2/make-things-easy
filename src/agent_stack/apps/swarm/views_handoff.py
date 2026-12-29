"""swarm 视图：handoff/通信账本汇总助手（自 apps/swarm/views.py 拆出）。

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


# ── handoff / 通信账本汇总（第六十七批）──────────────────────────────

def _capped_pairs(counter: dict, cap: int = 20) -> tuple:
    """计数 dict → 封顶明细行（count 降序、名升序定序）+
    other 合计 + truncated。分布明细封顶不丢总数：other
    明说封顶外还有多少，不冒充只有这几类。"""
    rows = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    top = [{"name": k, "count": v} for k, v in rows[:cap]]
    other = sum(v for _, v in rows[cap:])
    return top, other, len(rows) > cap


def _deny_category(reason: str) -> str:
    """flows 拒绝理由 → 稳定分类（单一事实源 flows.deny_category，
    拒绝账本落账与本面复核同口径，第六十八批收口）。"""
    from agent_stack.gateways.message.flows import deny_category
    return deny_category(reason)


def _handoff_error_category(error: str) -> str:
    """validate_payload 错误文案 → 稳定分类。"""
    e = str(error or "")
    if e.startswith("缺 from_unit"):
        return "missing_from_unit"
    if e.startswith("outcome 不合法"):
        return "bad_outcome"
    if "缺 task_id" in e or "缺 dispatch_id" in e:
        return "missing_dual_id"
    if "幂等键会歧义" in e:
        return "ambiguous_id"
    return "other"


def _comm_queue_root(queue_root, env_map: dict, env, queue_mod):
    if queue_root is not None:
        return Path(queue_root), "param"
    if str(env_map.get("AGENT_STACK_QUEUE") or "").strip():
        return Path(str(env_map["AGENT_STACK_QUEUE"]).strip()), "env"
    if str(env_map.get("AGENT_STACK_HOME") or "").strip():
        return (Path(str(env_map["AGENT_STACK_HOME"]).strip())
                / ".hermes" / "autonomous" / "message_queue"), "env_home"
    if env is None:
        return queue_mod.queue_root(), "default"
    return None, "unconfigured"


def _comm_file_mtime(p) -> float:
    """stat 失败按最旧时间处理（排序不崩，读时再判坏文件）。"""
    try:
        return p.stat().st_mtime
    except OSError:  # noqa: swallow（stat 失败按最旧排，读时再判坏）
        return 0.0


def _comm_json_files(qroot: Path):
    """收集队列一级子目录下的 *.json；目录不可读返回 (None, 错误串)。"""
    files: list = []
    try:
        for sub in sorted(qroot.iterdir()):
            if sub.is_dir() and not sub.is_symlink():
                files.extend(sub.glob("*.json"))
    except OSError as exc:
        return None, f"队列目录读不出来：{type(exc).__name__}: {exc}"
    return files, ""


def _new_comm_accumulator() -> dict:
    """通信扫描的计数器集合（方向/对端/类型/状态/优先级/拒绝原因）。"""
    from collections import Counter
    return {
        "directions": Counter(), "pairs": Counter(), "types": Counter(),
        "states": Counter(), "priorities": Counter(),
        "read": 0, "triggering": 0, "group": 0, "violations": 0,
        "denied_reasons": Counter(), "denied_recent": [],
    }


def _accumulate_comm_message(m, acc: dict, pol, validate_message,
                             deny_category, recent: int) -> None:
    """把单条消息的维度计数、校验违规与拒绝明细累加进 acc。"""
    acc["directions"][f"{m.sender_kind}->{m.recipient_kind}"] += 1
    acc["pairs"][f"{m.sender} -> {m.recipient}"] += 1
    acc["types"][m.type or "(空)"] += 1
    acc["states"][m.state or "(未认领)"] += 1
    acc["priorities"][m.priority or "(空)"] += 1
    acc["read"] += 1 if m.read else 0
    acc["triggering"] += 1 if m.triggering else 0
    if m.recipient_kind.startswith("group:"):
        acc["group"] += 1
    ok_msg, _ = validate_message(m.recipient, m.type)
    if not ok_msg:
        acc["violations"] += 1
    if pol is not None:
        ok, reason = pol.check_message(m.sender, m.recipient, m.type)
        if not ok:
            cat = deny_category(reason)
            acc["denied_reasons"][cat] += 1
            if len(acc["denied_recent"]) < recent:
                acc["denied_recent"].append({
                    "sender": m.sender,
                    "recipient": m.recipient,
                    "type": m.type, "category": cat})


def _scan_comm_files(qroot: Path, cap: int, recent: int, pol,
                     validate_message, deny_category, Q) -> tuple[str, dict]:
    files, err = _comm_json_files(qroot)
    if err:
        return err, {}

    files.sort(key=lambda p: (-_comm_file_mtime(p), str(p)))
    window = files[:cap]
    messages = []
    bad = 0
    for p in window:
        m = Q.QueuedMessage.from_file(p)
        if m is None:
            bad += 1
        else:
            messages.append(m)
    acc = _new_comm_accumulator()
    for m in messages:
        _accumulate_comm_message(
            m, acc, pol, validate_message, deny_category, recent)
    directions = acc["directions"]
    pairs = acc["pairs"]
    types = acc["types"]
    states = acc["states"]
    priorities = acc["priorities"]
    read_n = acc["read"]
    triggering_n = acc["triggering"]
    group_n = acc["group"]
    violations = acc["violations"]
    denied_reasons = acc["denied_reasons"]
    denied_recent = acc["denied_recent"]
    pair_rows, pair_other, pair_trunc = _capped_pairs(dict(pairs))
    out = {
        "candidate_count": len(files), "truncated": len(files) > cap,
        "scanned_count": len(window), "count": len(messages),
        "bad_files": bad,
        "directions": dict(sorted(directions.items())),
        "pairs": pair_rows, "pairs_other": pair_other,
        "pairs_truncated": pair_trunc,
        "types": dict(sorted(types.items())),
        "states": dict(sorted(states.items())),
        "priorities": dict(sorted(priorities.items())),
        "read": read_n, "unread": len(messages) - read_n,
        "triggering": triggering_n, "group_recipients": group_n,
        "completion_group_violations": violations,
        "recent": [{"sender": m.sender,
                    "recipient": m.recipient, "type": m.type,
                    "state": m.state, "read": m.read,
                    "timestamp": m.timestamp}
                   for m in messages[:recent]],
    }
    if pol is not None:
        out.update(
            denied=sum(denied_reasons.values()),
            denied_reasons=dict(sorted(denied_reasons.items())),
            denied_recent=denied_recent)
    return "", out

def _new_handoff_scan_state() -> dict:
    from collections import Counter
    return {"outcomes": Counter(), "hpairs": Counter(),
            "error_cats": Counter(), "units_scanned": 0,
            "with_handoff": 0, "with_payload": 0, "no_payload": 0,
            "bad_payload": 0, "invalid": 0, "dual_id": 0,
            "duplicate_keys": 0, "corrupt_units": 0,
            "seen_keys": set(), "hrecent": [], "h_truncated": False}


def _accumulate_handoff_payload(st: dict, unit, topic_name: str,
                                raw_payload: dict, recent: int,
                                HandoffPayload, validate_payload,
                                idempotency_key) -> None:
    try:
        payload = HandoffPayload.from_dict(raw_payload)
    except Exception:  # noqa: swallow（坏 payload 计数明说，不拖垮整面）
        st["bad_payload"] += 1
        st["with_payload"] -= 1
        return
    errors = validate_payload(payload)
    if errors:
        st["invalid"] += 1
        for e in errors:
            st["error_cats"][_handoff_error_category(e)] += 1
    st["outcomes"][payload.outcome or "(未声明)"] += 1
    st["hpairs"][f"{payload.from_unit or '?'} -> "
                 f"{payload.to_unit or '?'}"] += 1
    if payload.task_id.strip() and payload.dispatch_id.strip():
        st["dual_id"] += 1
        try:
            key = idempotency_key(payload)
        except ValueError:
            key = ""
        if key:
            if key in st["seen_keys"]:
                st["duplicate_keys"] += 1
            st["seen_keys"].add(key)
    if len(st["hrecent"]) < recent:
        st["hrecent"].append({
            "topic": topic_name, "unit_id": unit.unit_id,
            "from_unit": payload.from_unit,
            "to_unit": payload.to_unit,
            "outcome": payload.outcome,
            "valid": not errors})


def _scan_topic_handoffs(qs, topic_name: str, cap: int, recent: int,
                         st: dict, HandoffPayload, validate_payload,
                         idempotency_key) -> bool:
    if st["units_scanned"] >= cap:
        st["h_truncated"] = True
        return True
    units = qs.list()
    st["corrupt_units"] += len(getattr(qs, "corrupt_units", []) or [])
    for unit in units:
        if st["units_scanned"] >= cap:
            st["h_truncated"] = True
            break
        st["units_scanned"] += 1
        handoff = unit.handoff if isinstance(unit.handoff, dict) else {}
        if not handoff:
            continue
        st["with_handoff"] += 1
        raw_payload = handoff.get("payload")
        if raw_payload is None:
            st["no_payload"] += 1
            continue
        if not isinstance(raw_payload, dict) or not raw_payload:
            st["bad_payload"] += 1
            continue
        st["with_payload"] += 1
        _accumulate_handoff_payload(
            st, unit, topic_name, raw_payload, recent, HandoffPayload,
            validate_payload, idempotency_key)
    return st["h_truncated"]


def _collect_handoff_ledger(store: TopicStore, name: str,
                            cap: int, recent: int) -> dict:
    from agent_stack.agents.handoff_filter import (
        HandoffPayload, idempotency_key, validate_payload)
    from agent_stack.store.quad import QuadStore
    topics = [name] if name else [t.name for t in store.list()]
    st = _new_handoff_scan_state()
    for topic_name in topics:
        qs = QuadStore(store, topic_name)
        if _scan_topic_handoffs(qs, topic_name, cap, recent, st,
                                HandoffPayload, validate_payload,
                                idempotency_key):
            break
    hpair_rows, hpair_other, hpair_trunc = _capped_pairs(dict(st["hpairs"]))
    return {
        "topics_scanned": len(topics),
        "units_scanned": st["units_scanned"],
        "truncated": st["h_truncated"],
        "corrupt_units": st["corrupt_units"],
        "with_handoff": st["with_handoff"],
        "with_payload": st["with_payload"],
        "no_payload": st["no_payload"],
        "bad_payload": st["bad_payload"],
        "invalid": st["invalid"],
        "error_reasons": dict(sorted(st["error_cats"].items())),
        "outcomes": dict(sorted(st["outcomes"].items())),
        "pairs": hpair_rows, "pairs_other": hpair_other,
        "pairs_truncated": hpair_trunc,
        "dual_id_signals": st["dual_id"],
        "duplicate_idempotency_keys": st["duplicate_keys"],
        "recent": st["hrecent"],
    }
