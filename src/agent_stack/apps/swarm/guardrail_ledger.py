"""Swarm guardrail 命中账本统计（自 apps/swarm/views.py 拆出）。

guardrail_summary 的常量、解析、扫描与账本汇总助手；只读转录 meta 与
旁路裁决账本，不重跑护栏。视图保留公开入口 guardrail_summary 与
裁决 payload 构造（保持既有导出/源码锚点）。
"""
from __future__ import annotations


# ── guardrail 预筛命中统计 ───────────────────────────────────────────

_GUARDRAIL_KINDS = ("input_prescreen", "output_tripwire",
                    "replay_prescreen")
_GUARDRAIL_CATEGORIES = ("prompt_injection", "secret_leak",
                         "guardrail_error", "unknown")
_ADJUDICATION_ALIASES = {
    "false_positive": "false_positive",
    "false-positive": "false_positive",
    "fp": "false_positive",
    "误报": "false_positive",
    "confirmed": "confirmed",
    "true_positive": "confirmed",
    "true-positive": "confirmed",
    "tp": "confirmed",
    "确认命中": "confirmed",
    "真阳性": "confirmed",
}


def _guardrail_label(value, limit: int = 160) -> str:
    """账本标签脱敏截断：理由可能带护栏故障异常文本，不原样外发。"""
    from agent_stack.ports.obslog import redact

    return redact(str(value or "").strip())[:limit]


def reason_list(raw) -> list[str]:
    """兼容旧调用的理由列表口径（只认字符串/字符串列表）。"""
    items, _bad, _shape = _guardrail_reason_items(raw)
    return items


def _guardrail_reason_items(raw) -> tuple[list[str], int, bool]:
    """解析理由字段：返回 (理由, 坏条目数, 整字段形状坏)。

    生产者写 list[str]（session.py）；单字符串按一条认。dict/int
    等形状不 str() 成假理由，计 bad_shape 明说。
    """
    if raw is None:
        return [], 0, False
    if isinstance(raw, str):
        item = _guardrail_label(raw)
        return ([item] if item else []), (0 if item else 1), False
    if not isinstance(raw, list):
        return [], 0, True
    items, bad = [], 0
    for value in raw:
        if isinstance(value, str) and value.strip():
            items.append(_guardrail_label(value))
        else:
            bad += 1
    return items, bad, False


def _guardrail_name(reason: str, kind: str) -> str:
    """理由 ``name: reason`` 拆护栏名；无前缀不编造（回放面生产者
    固定是 prompt-injection 预筛，名字可认）。"""
    head, sep, _tail = str(reason or "").partition(":")
    head = head.strip()
    if sep and head and len(head) <= 64 and all(
            c.isalnum() or c in "_.-" for c in head):
        return head
    return "prompt-injection" if kind == "replay_prescreen" else "unknown"


def _guardrail_category(name: str, reason: str, kind: str) -> str:
    if "护栏故障" in reason or "guardrail_error" in reason:
        return "guardrail_error"
    if name == "secret-leak" or "密钥形状" in reason:
        return "secret_leak"
    if name == "prompt-injection" or kind in (
            "input_prescreen", "replay_prescreen"):
        return "prompt_injection"
    return "unknown"


def _guardrail_capped(dist: dict, limit: int = 20) -> tuple[dict, int, bool]:
    ranked = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))
    return (dict(ranked[:limit]),
            sum(v for _k, v in ranked[limit:]),
            len(ranked) > limit)


def _adjudication_word(value) -> str | None:
    """显式裁决词归一：只认 false_positive/confirmed 词表。

    bool 口径：True=已裁决误报，False=已裁决非误报（confirmed）。
    词表外返回 "unknown"（计入已裁决但不进误报/确认任一桶）。
    """
    if isinstance(value, bool):
        return "false_positive" if value else "confirmed"
    if isinstance(value, dict):
        for key in ("verdict", "status", "result"):
            if key in value:
                return _adjudication_word(value[key])
        return None
    if isinstance(value, str) and value.strip():
        return _ADJUDICATION_ALIASES.get(
            value.strip().lower(), "unknown")
    return None


def _adjudication_field(raw):
    """处理单个裁决字段。

    返回 (kind_map, global_word, bad)：按 kind 分键时 kind_map 非空、
    global_word 为 None；全局词时反之；无法解析时 bad=1。
    """
    if isinstance(raw, dict) and any(
            k in raw for k in _GUARDRAIL_KINDS):
        kind_map: dict[str, str] = {}
        bad = 0
        for kind in _GUARDRAIL_KINDS:
            if kind not in raw:
                continue
            word = _adjudication_word(raw[kind])
            if word is None:
                bad += 1
            else:
                kind_map[kind] = word
        return kind_map, None, bad
    word = _adjudication_word(raw)
    if word is None:
        return None, None, 1
    return None, word, 0


def _split_adjudication_kinds(per_kind: dict, hit_kinds: list):
    """把按 kind 的裁决拆成命中/孤儿两类。"""
    out: dict[str, str] = {}
    orphan = 0
    for kind, word in per_kind.items():
        if kind in hit_kinds:
            out[kind] = word
        else:
            orphan += 1
    return out, orphan


def _apply_global_adjudication(hit_kinds: list, out: dict,
                               global_word) -> int:
    """全局裁决词补到未被 per-kind 覆盖的命中 kind；返回孤儿增量。"""
    if global_word is None:
        return 0
    applied = False
    for kind in hit_kinds:
        if kind not in out:
            out[kind] = global_word
            applied = True
    if not applied and not hit_kinds:
        return 1
    return 0


def _guardrail_adjudication(meta: dict, hit_kinds: list[str],
                            ) -> tuple[dict, int, int]:
    """读显式误报裁决标记（只读口径，第六十七批）。

    现有生产者不写裁决标记——命中不等于误报、也没人裁决过，
    本面绝不把未标记推断成误报或真阳性。只认转录 meta 里
    显式留下的标记（人工/外部复核回写时用）：
    ``guardrail_adjudication`` / ``guardrail_review`` 可为全局词、
    {verdict|status|result}，或按 kind 分键的 dict；
    ``guardrail_false_positive`` 可为 bool 或按 kind 分键 bool。
    按 kind 标记优先于全局标记。返回 (kind->裁决词, 坏形状数,
    孤儿标记数)；孤儿 = 标记指向本条没有的命中 kind（或无命中
    却有全局标记），不进裁决分母。
    """
    per_kind: dict[str, str] = {}
    global_word: str | None = None
    bad = 0
    present = False
    for field in ("guardrail_adjudication", "guardrail_review",
                  "guardrail_false_positive"):
        if field not in meta:
            continue
        present = True
        kind_map, gword, bad_inc = _adjudication_field(meta[field])
        bad += bad_inc
        if kind_map is not None:
            for kind, word in kind_map.items():
                if kind not in per_kind:
                    per_kind[kind] = word
        elif gword is not None and global_word is None:
            global_word = gword
    if not present:
        return {}, 0, 0
    out, orphan = _split_adjudication_kinds(per_kind, hit_kinds)
    orphan += _apply_global_adjudication(hit_kinds, out, global_word)
    return out, bad, orphan


def _parse_replay_markers(markers_raw, kind_ledger: dict, state: dict):
    """解析 markers 字段并更新未知/已知/分桶计数；返回 (markers, labels)。"""
    markers = None
    marker_labels: list[str] = []
    if isinstance(markers_raw, bool):
        state["replay_bad_shapes"] += 1
    elif isinstance(markers_raw, int):
        if markers_raw >= 0:
            markers = markers_raw
        else:
            state["replay_bad_shapes"] += 1
    elif isinstance(markers_raw, list):
        marker_labels, bad_items, _shape = \
            _guardrail_reason_items(markers_raw)
        kind_ledger["replay_prescreen"]["bad_reason_items"] += bad_items
        markers = len(marker_labels)
    elif markers_raw is not None:
        state["replay_bad_shapes"] += 1
    if markers is None:
        state["markers_unknown"] += 1
        state["markers_dist"]["unknown"] += 1
    else:
        state["markers_known"] += 1
        state["markers_total"] += markers
        bucket = str(markers) if markers < 3 else "3+"
        state["markers_dist"][bucket] += 1
    return markers, marker_labels


def _parse_replay_error(error_raw, state: dict) -> bool:
    """解析 error 字段；合法字符串计错误类型，其他形状计坏行。返回是否有错误。"""
    if not error_raw:
        return False
    if isinstance(error_raw, str):
        state["replay_errors"] += 1
        etype = _guardrail_label(error_raw.split(":", 1)[0], 64) \
            or "unknown"
        state["replay_error_types"][etype] = \
            state["replay_error_types"].get(etype, 0) + 1
        return True
    state["replay_bad_shapes"] += 1
    return False


def _guardrail_parse_replay(replay, kind_ledger: dict, state: dict):
    """解析一条 session_items_guardrail 记录并更新回放统计。"""
    if not isinstance(replay, dict):
        state["replay_bad_shapes"] += 1
        return None
    state["replay_checked"] += 1
    tripped = replay.get("tripped")
    markers, marker_labels = _parse_replay_markers(
        replay.get("markers"), kind_ledger, state)
    has_error = _parse_replay_error(replay.get("error"), state)
    if not isinstance(tripped, bool):
        state["replay_bad_shapes"] += 1
        return None
    if tripped:
        if markers is not None:
            state["markers_tripped_known"] += 1
            state["markers_tripped_total"] += markers
            if markers == 0:
                state["tripped_without_markers"] += 1
        reasons = marker_labels or [
            "prompt-injection: markers="
            + (str(markers) if markers is not None else "unknown")]
        return ("replay_prescreen", reasons, markers)
    if not has_error:
        state["replay_clean"] += 1
    if markers:
        state["clean_with_markers"] += 1
    return None


def _guardrail_scan_entry(entry, key: str, position: int, kind_ledger: dict,
                          replay_state: dict, adj_latest: dict, GA) -> dict:
    """解析单条转录的护栏命中与裁决（纯计数 helper，不改外层累计器）。"""
    meta = entry.get("meta")
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return {"bad": 1}
    found: list[tuple[str, list[str], int | None]] = []
    for kind, field in (("input_prescreen", "input_prescreen"),
                        ("output_tripwire", "guardrail_tripped")):
        if field not in meta:
            continue
        kind_ledger[kind]["present_entries"] += 1
        reasons, bad_items, bad_shape = _guardrail_reason_items(meta.get(field))
        kind_ledger[kind]["bad_reason_items"] += bad_items
        if bad_shape:
            kind_ledger[kind]["bad_shapes"] += 1
        if reasons:
            found.append((kind, reasons, None))
    replay = meta.get("session_items_guardrail")
    if replay is not None:
        kind_ledger["replay_prescreen"]["present_entries"] += 1
        replay_found = _guardrail_parse_replay(
            replay, kind_ledger, replay_state)
        if replay_found is not None:
            found.append(replay_found)
    hit_kinds = [kind for kind, _r, _m in found]
    verdicts, adj_bad, adj_orphan = _guardrail_adjudication(meta, hit_kinds)
    meta_events = len(verdicts)
    ledger_events = 0
    applied_target = None
    # 旁路账本最新裁决覆盖 meta 标记（后来的显式裁决）；指纹对不上
    # 不应用，目标不在窗口/已漂移的行在 topic 收口计 unapplied 明说。
    if hit_kinds and adj_latest:
        target = (key, position, GA.entry_fingerprint(entry))
        for kind, (word, _row) in adj_latest.get(target, {}).items():
            if kind in hit_kinds:
                # 来源计数：账本应用的 kind 事件数，覆盖 meta 时与
                # meta_marked 重叠
                ledger_events += 1
                verdicts[kind] = word
                applied_target = target
            else:
                adj_orphan += 1
    return {"bad": 0, "found": found, "hit_kinds": hit_kinds,
            "verdicts": verdicts, "meta_events": meta_events,
            "adj_bad": adj_bad,
            "adj_orphan": adj_orphan, "ledger_events": ledger_events,
            "applied_target": applied_target}


def _guardrail_replay_payload(replay_state: dict, replay_hits: int) -> dict:
    checked = replay_state["replay_checked"]
    return {
        "checked_entries": checked,
        "tripped_entries": replay_hits,
        "clean_entries": replay_state["replay_clean"],
        "error_entries": replay_state["replay_errors"],
        "bad_shapes": replay_state["replay_bad_shapes"],
        "trip_rate": (round(replay_hits / checked, 4) if checked else None),
        "markers_total": replay_state["markers_total"],
        "markers_known_entries": replay_state["markers_known"],
        "markers_unknown_entries": replay_state["markers_unknown"],
        "markers_distribution": replay_state["markers_dist"],
        "avg_markers_per_checked": (
            round(replay_state["markers_total"] / replay_state["markers_known"], 4)
            if replay_state["markers_known"] else None),
        "avg_markers_per_tripped": (
            round(replay_state["markers_tripped_total"]
                  / replay_state["markers_tripped_known"], 4)
            if replay_state["markers_tripped_known"] else None),
        "tripped_without_markers": replay_state["tripped_without_markers"],
        "clean_with_markers": replay_state["clean_with_markers"],
        "error_types": replay_state["replay_error_types"],
    }


def _guardrail_window_payload(names: list, topics_with_transcripts: int,
                              keys_scanned: int, per_key_limit: int,
                              truncated_keys: int,
                              omitted_entries: int) -> dict:
    return {
        "topics_scanned": len(names),
        "topics_with_transcripts": topics_with_transcripts,
        "keys_scanned": keys_scanned,
        "per_key_limit": per_key_limit,
        "truncated_keys": truncated_keys,
        "omitted_entries": omitted_entries,
        "truncated": truncated_keys > 0,
    }


def _guardrail_new_acc() -> dict:
    return {
        "scanned": 0, "bad": 0,
        "hits": {kind: 0 for kind in _GUARDRAIL_KINDS},
        "by_reason": {}, "by_role": {}, "rows": [],
        "entries_with_hits": 0,
        "combinations": {}, "by_guardrail": {},
        "by_category": {c: 0 for c in _GUARDRAIL_CATEGORIES},
        "by_driver": {}, "by_topic": {},
        "kind_ledger": {kind: {
            "hits": 0, "reasons": 0, "present_entries": 0,
            "checked_entries": None, "clean_entries": None,
            "errors": 0, "bad_shapes": 0, "bad_reason_items": 0,
        } for kind in _GUARDRAIL_KINDS},
        "replay_state": {
            "replay_checked": 0, "replay_clean": 0, "replay_errors": 0,
            "replay_bad_shapes": 0, "markers_total": 0, "markers_known": 0,
            "markers_unknown": 0,
            "markers_dist": {"0": 0, "1": 0, "2": 0, "3+": 0, "unknown": 0},
            "markers_tripped_known": 0, "markers_tripped_total": 0,
            "tripped_without_markers": 0, "clean_with_markers": 0,
            "replay_error_types": {},
        },
        "adjudicated": 0, "marked_fp": 0, "confirmed": 0,
        "unknown_verdict": 0, "adjudication_bad": 0,
        "adjudication_orphan": 0, "adjudication_entries": 0,
        "adj_ledger_rows": 0, "adj_ledger_bad": 0, "adj_ledger_applied": 0,
        "adj_meta_events": 0, "adj_ledger_events": 0,
        "adj_ledger_unapplied": 0,
        "topics_with_transcripts": 0, "keys_scanned": 0,
        "truncated_keys": 0, "omitted_entries": 0,
    }


def _guardrail_apply_entry(entry: dict, topic: str, key: str, result: dict,
                           acc: dict, adj_applied_targets: set) -> None:
    acc["scanned"] += 1
    kind_ledger = acc["kind_ledger"]
    found = result["found"]
    hit_kinds = result["hit_kinds"]
    verdicts = result["verdicts"]
    acc["adjudication_bad"] += result["adj_bad"]
    acc["adjudication_orphan"] += result["adj_orphan"]
    acc["adj_meta_events"] += result["meta_events"]
    acc["adj_ledger_events"] += result["ledger_events"]
    if result["applied_target"] is not None:
        adj_applied_targets.add(result["applied_target"])
    if verdicts:
        acc["adjudication_entries"] += 1
        for word in verdicts.values():
            acc["adjudicated"] += 1
            if word == "false_positive":
                acc["marked_fp"] += 1
            elif word == "confirmed":
                acc["confirmed"] += 1
            else:
                acc["unknown_verdict"] += 1
    if found:
        acc["entries_with_hits"] += 1
        combo = "+".join(
            k for k in _GUARDRAIL_KINDS if k in hit_kinds)
        acc["combinations"][combo] = acc["combinations"].get(combo, 0) + 1
    role = _guardrail_label(entry.get("role"), 80) or "(未知)"
    driver = _guardrail_label(entry.get("driver"), 80) or "(未知)"
    for kind, reasons, markers in found:
        acc["hits"][kind] += 1
        kind_ledger[kind]["hits"] += 1
        kind_ledger[kind]["reasons"] += len(reasons)
        acc["by_role"][role] = acc["by_role"].get(role, 0) + 1
        acc["by_driver"][driver] = acc["by_driver"].get(driver, 0) + 1
        acc["by_topic"][topic] = acc["by_topic"].get(topic, 0) + 1
        names_here = []
        cats_here = []
        for r in reasons:
            acc["by_reason"][r] = acc["by_reason"].get(r, 0) + 1
            gname = _guardrail_name(r, kind)
            category = _guardrail_category(gname, r, kind)
            acc["by_guardrail"][gname] = \
                acc["by_guardrail"].get(gname, 0) + 1
            acc["by_category"][category] += 1
            if category == "guardrail_error":
                kind_ledger[kind]["errors"] += 1
            if gname not in names_here:
                names_here.append(gname)
            if category not in cats_here:
                cats_here.append(category)
        acc["rows"].append({
            "topic": topic, "key": key,
            "at": entry.get("at", ""), "role": role,
            "driver": driver,
            "kind": kind, "reasons": reasons,
            "guardrails": names_here,
            "categories": cats_here,
            "markers": markers,
            "adjudication": verdicts.get(kind),
        })


def _guardrail_scan_slot(store, topic: str, slot: dict, per_key_limit: int,
                         acc: dict, adj_latest: dict, GA,
                         adj_applied_targets: set) -> None:
    from agent_stack.store import transcripts as TR
    acc["keys_scanned"] += 1
    slot_entries = slot.get("entries")
    if isinstance(slot_entries, int) \
            and slot_entries > per_key_limit:
        acc["truncated_keys"] += 1
        acc["omitted_entries"] += slot_entries - per_key_limit
    key = str(slot.get("key") or "")
    rows_in = TR.entries(store.root, topic, key,
                         limit=per_key_limit)
    # _rows 把 serde 坏行跳过并记在 corrupt_count（每次调用
    # 重置），紧跟读一次才是这个文件的坏行数。
    acc["bad"] += int(getattr(TR, "corrupt_count", 0) or 0)
    index_offset = (slot_entries - len(rows_in)
                    if isinstance(slot_entries, int) else 0)
    for pos, entry in enumerate(rows_in):
        result = _guardrail_scan_entry(
            entry, key, index_offset + pos, acc["kind_ledger"],
            acc["replay_state"], adj_latest, GA)
        if result["bad"]:
            acc["bad"] += 1
            continue
        _guardrail_apply_entry(entry, topic, key, result, acc,
                               adj_applied_targets)


def _guardrail_scan_topic(store, topic: str, per_key_limit: int,
                          acc: dict, GA) -> None:
    from agent_stack.store import transcripts as TR
    adj_rows, adj_bad_rows = GA.read_adjudications(store.root, topic)
    adj_latest = GA.latest_verdicts(adj_rows)
    acc["adj_ledger_rows"] += len(adj_rows)
    acc["adj_ledger_bad"] += adj_bad_rows
    adj_applied_targets: set = set()
    slots = TR.keys(store.root, topic)
    if slots:
        acc["topics_with_transcripts"] += 1
    for slot in slots:
        _guardrail_scan_slot(store, topic, slot, per_key_limit, acc,
                             adj_latest, GA, adj_applied_targets)
    acc["adj_ledger_applied"] += len(adj_applied_targets)
    acc["adj_ledger_unapplied"] += (
        len(adj_latest) - len(adj_applied_targets))


def _guardrail_build_ledger(acc: dict, names: list,
                            per_key_limit: int, *,
                            adjudication_payload) -> dict:
    hits = acc["hits"]
    scanned = acc["scanned"]
    kind_ledger = acc["kind_ledger"]
    replay_state = acc["replay_state"]
    total_hits = sum(hits.values())
    replay_ledger = kind_ledger["replay_prescreen"]
    replay_ledger["checked_entries"] = replay_state["replay_checked"]
    replay_ledger["clean_entries"] = replay_state["replay_clean"]
    replay_ledger["errors"] = replay_state["replay_errors"]
    replay_ledger["bad_shapes"] = replay_state["replay_bad_shapes"]
    for kind in _GUARDRAIL_KINDS:
        entry_ledger = kind_ledger[kind]
        entry_ledger["hit_share"] = (
            round(entry_ledger["hits"] / total_hits, 4)
            if total_hits else None)
        entry_ledger["hits_per_scanned_entry"] = (
            round(entry_ledger["hits"] / scanned, 4) if scanned else None)
    reason_top, reason_other, reason_trunc = _guardrail_capped(acc["by_reason"])
    guardrail_top, guardrail_other, guardrail_trunc = \
        _guardrail_capped(acc["by_guardrail"])
    driver_top, driver_other, driver_trunc = _guardrail_capped(acc["by_driver"])
    topic_top, topic_other, topic_trunc = _guardrail_capped(acc["by_topic"])
    role_top, role_other, role_trunc = _guardrail_capped(acc["by_role"])
    return {
        "entries_with_hits": acc["entries_with_hits"],
        "entries_without_hits": scanned - acc["entries_with_hits"],
        "entry_hit_rate": (round(acc["entries_with_hits"] / scanned, 4)
                           if scanned else None),
        "hit_events": total_hits,
        "hit_events_per_scanned_entry": (
            round(total_hits / scanned, 4) if scanned else None),
        "reasons_total": sum(acc["by_reason"].values()),
        "by_kind": kind_ledger,
        "combinations": acc["combinations"],
        "by_guardrail": guardrail_top,
        "by_guardrail_other": guardrail_other,
        "by_guardrail_truncated": guardrail_trunc,
        "by_category": acc["by_category"],
        "by_reason": reason_top,
        "by_reason_other": reason_other,
        "by_reason_truncated": reason_trunc,
        "by_role": role_top, "by_role_other": role_other,
        "by_role_truncated": role_trunc,
        "by_driver": driver_top, "by_driver_other": driver_other,
        "by_driver_truncated": driver_trunc,
        "by_topic": topic_top, "by_topic_other": topic_other,
        "by_topic_truncated": topic_trunc,
        "replay": _guardrail_replay_payload(
            replay_state, hits["replay_prescreen"]),
        "adjudication": adjudication_payload({
            "adjudicated": acc["adjudicated"],
            "marked_fp": acc["marked_fp"],
            "adjudication_entries": acc["adjudication_entries"],
            "confirmed": acc["confirmed"],
            "unknown_verdict": acc["unknown_verdict"],
            "adjudication_bad": acc["adjudication_bad"],
            "adjudication_orphan": acc["adjudication_orphan"],
            "adj_meta_events": acc["adj_meta_events"],
            "adj_ledger_events": acc["adj_ledger_events"],
            "adj_ledger_rows": acc["adj_ledger_rows"],
            "adj_ledger_bad": acc["adj_ledger_bad"],
            "adj_ledger_applied": acc["adj_ledger_applied"],
            "adj_ledger_unapplied": acc["adj_ledger_unapplied"],
        }, total_hits),
        "window": _guardrail_window_payload(
            names, acc["topics_with_transcripts"], acc["keys_scanned"],
            per_key_limit, acc["truncated_keys"], acc["omitted_entries"]),
        "note": ("input/output 只在命中时落 meta，检查分母未知"
                 "（checked_entries=None），hits_per_scanned_entry "
                 "不是检查命中率；回放面 checked/clean/errors 是真数；"
                 "命中是预筛信号不是误报判定"),
    }
