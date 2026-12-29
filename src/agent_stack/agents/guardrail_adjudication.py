"""guardrail_adjudication —— guardrail 命中裁决回写面（第六十八批）。

第六十七批控制台账本立了只读口径：误报只认显式裁决标记
（转录 meta 的 ``guardrail_adjudication`` 等），无标记命中计
unadjudicated、误报率无样本写 None。但系统内没有生产者写
这些标记——真部署误报率永远未知。本模块补回写面：

- **不改原命中**：转录是 append-only 审计账本，裁决不回写、
  不改写原行（改了就分不清命中当时是什么样）。裁决落旁路
  账本 ``<topic>/guardrail-adjudications.jsonl``，同样只追加；
  改判 = 再追加一行，最新一行生效，历史全留（审计留痕）。
  旁路账本不放 transcripts/ 目录——那里的 *.jsonl 会被当
  转录槽扫描，污染 guardrail 账本分母。
- **目标绑定指纹**：每行裁决带目标条目的 key + 槽内序号 +
  内容指纹（at/role/driver/model/session_id/rc + 命中 meta
  字段的 sha256，不含裁决标记字段本身）。消费方合并时指纹
  对不上（转录被改/序号漂移）不应用、计 stale 明说，绝不
  把裁决贴到另一条命中上。
- **只裁真命中**：目标条目不存在、该 kind 没命中、裁决词
  非法、actor 为空一律拒绝且不落账——孤儿裁决不进账本，
  误报率分母只由真命中构成。actor 必填（谁裁的要能追），
  reason 脱敏截断（裁决理由同样会进审计面）。
- **裁决词表**与控制台只读口径同一套：false_positive（误报）
  / confirmed（真阳性），别名 fp/tp/误报/真阳性等照认；
  词表外拒绝，不写 unknown 进账本冒充裁决过。
- 消费方是 ``apps.swarm_views.guardrail_summary``：旁路账本
  最新裁决覆盖 meta 标记（回写面是后来的显式裁决），来源
  分开计数；meta 标记口径保留（外部/历史标记照认）。

CLI 入口 ``scripts/guardrail-adjudicate.py``（list/mark/history）。

第六十九批批量面：同理由命中批量标记。``plan_batch`` 先出
dry-run 预览（匹配目标/已裁决跳过/截断明说，零落账），
``adjudicate_batch`` 整批校验后单锁一次追加（共享 batch_id
审计、任一目标失效整批拒绝不落半批）。已裁决 kind 默认跳过
不静默改判，改判须显式 include_adjudicated。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

from agent_stack.ports import filelock as FILELOCK
from agent_stack.ports.obslog import redact
from agent_stack.store import transcripts as TR

#: 命中 kind 词表（与 swarm_views._GUARDRAIL_KINDS 同账）。
KINDS = ("input_prescreen", "output_tripwire", "replay_prescreen")
VERDICTS = ("false_positive", "confirmed")
_ALIASES = {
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
LEDGER_NAME = "guardrail-adjudications.jsonl"
SCHEMA_VERSION = 1
_REASON_LIMIT = 500
_ACTOR_LIMIT = 120


def normalize_verdict(value) -> str | None:
    """裁决词归一；词表外返回 None（拒绝，不写 unknown）。"""
    if isinstance(value, bool):
        return "false_positive" if value else "confirmed"
    if isinstance(value, str):
        return _ALIASES.get(value.strip().lower())
    return None


def _reasons_present(raw) -> bool:
    if isinstance(raw, str):
        return bool(raw.strip())
    if isinstance(raw, list):
        return any(isinstance(v, str) and v.strip() for v in raw)
    return False


def hit_kinds_of(entry: dict) -> list[str]:
    """一条转录的命中 kind（与控制台账本 found 口径一致）。"""
    meta = entry.get("meta")
    if not isinstance(meta, dict):
        return []
    kinds = []
    if _reasons_present(meta.get("input_prescreen")):
        kinds.append("input_prescreen")
    if _reasons_present(meta.get("guardrail_tripped")):
        kinds.append("output_tripwire")
    replay = meta.get("session_items_guardrail")
    if isinstance(replay, dict) and replay.get("tripped") is True:
        kinds.append("replay_prescreen")
    return kinds


def entry_fingerprint(entry: dict) -> str:
    """目标条目指纹：身份字段 + 命中 meta，不含裁决标记。

    转录 append-only 本就不该变；指纹是防序号漂移/手工改账
    把裁决贴错条目的第二道绑定。只落哈希，不落原文。
    """
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) \
        else {}
    payload = {
        "at": entry.get("at", ""), "role": entry.get("role", ""),
        "driver": entry.get("driver", ""),
        "model": entry.get("model", ""),
        "session_id": entry.get("session_id", ""),
        "rc": entry.get("rc", 0),
        "input_prescreen": meta.get("input_prescreen"),
        "guardrail_tripped": meta.get("guardrail_tripped"),
        "session_items_guardrail": meta.get("session_items_guardrail"),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def slot_key(key: str) -> str:
    """会话槽名归一到落盘 stem（exec:a 与 exec__a 同槽）。"""
    return TR.transcript_path(".", "t", key).stem


def ledger_path(root: Path | str, topic: str) -> Path:
    return TR.transcript_dir(root, topic).parent / LEDGER_NAME


def _all_entries(root, topic: str, key: str) -> list[dict]:
    return TR.entries(root, topic, slot_key(key), limit=10 ** 9)


def read_adjudications(root: Path | str,
                       topic: str) -> tuple[list[dict], int]:
    """读旁路账本：返回 (合法行, 坏行数)。坏行计数不静默吞，
    也不砖掉其余裁决（同转录坏行口径）。"""
    path = ledger_path(root, topic)
    rows: list[dict] = []
    bad = 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows, 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行计数跳过，其余裁决照读）
            bad += 1
            continue
        if not isinstance(row, dict) \
                or not isinstance(row.get("key"), str) \
                or not isinstance(row.get("index"), int) \
                or isinstance(row.get("index"), bool) \
                or not isinstance(row.get("fingerprint"), str) \
                or not isinstance(row.get("kinds"), list) \
                or normalize_verdict(row.get("verdict")) is None:
            bad += 1
            continue
        rows.append(row)
    return rows, bad


def latest_verdicts(rows: list[dict]) -> dict[tuple, dict]:
    """(key, index, fingerprint) -> {kind: (verdict, row)}，
    后追加的行覆盖先前的（改判留痕、最新生效）。"""
    out: dict[tuple, dict] = {}
    for row in rows:
        verdict = normalize_verdict(row.get("verdict"))
        target = (row["key"], row["index"], row["fingerprint"])
        bucket = out.setdefault(target, {})
        for kind in row["kinds"]:
            if kind in KINDS:
                bucket[kind] = (verdict, row)
    return out



def reasons_of(entry: dict) -> dict[str, list[str]]:
    """命中理由标签（按 kind）：input/output 取 meta 理由原文
    （脱敏截断），回放取 markers 合成标签。批量同理由匹配与
    清单展示共用；理由可能带异常文本，永不原样外发。"""
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    out: dict[str, list[str]] = {}
    for kind, field in (("input_prescreen", "input_prescreen"),
                        ("output_tripwire", "guardrail_tripped")):
        raw = meta.get(field)
        items = [raw] if isinstance(raw, str) else \
            raw if isinstance(raw, list) else []
        labels = [redact(str(v).strip())[:200] for v in items
                  if isinstance(v, str) and v.strip()]
        if labels:
            out[kind] = labels
    replay = meta.get("session_items_guardrail")
    if isinstance(replay, dict) and replay.get("tripped") is True:
        markers = replay.get("markers")
        label = f"prompt-injection: markers={markers}" \
            if isinstance(markers, int) and not isinstance(markers, bool) \
            else "prompt-injection: replay"
        out["replay_prescreen"] = [label]
    return out


def _append_rows(root, topic: str, rows: list[dict]) -> None:
    """单锁一次追加多行（批量原子面：同批同生共死）。"""
    path = ledger_path(root, topic)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    blob = "".join(json.dumps(r, ensure_ascii=False) + "\n"
                   for r in rows).encode("utf-8")
    with open(lock, "a+") as fh:
        FILELOCK.lock(fh)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                         0o600)
            try:
                os.write(fd, blob)
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            FILELOCK.unlock(fh)


def _locate_by_fingerprint(entries: list, fingerprint: str,
                           index: int | None) -> int:
    """指纹唯一命中时返回其下标；多命中/不一致抛 ValueError。"""
    matches = [i for i, e in enumerate(entries)
               if entry_fingerprint(e) == fingerprint]
    if not matches:
        raise ValueError("指纹对不上任何条目（转录已变或目标不存在）")
    if len(matches) > 1:
        raise ValueError(
            f"指纹命中 {len(matches)} 条不唯一，请用 --index 指定")
    found_index = matches[0]
    if index is not None and index != found_index:
        raise ValueError(
            f"index={index} 与指纹定位 {found_index} 不一致")
    return found_index


def _validate_target_index(index, entries: list, skey: str) -> None:
    if index is None:
        raise ValueError("须给 index 或 fingerprint 定位目标条目")
    if not isinstance(index, int) or isinstance(index, bool) \
            or not 0 <= index < len(entries):
        raise ValueError(
            f"index={index!r} 不在槽 {skey} 的 {len(entries)} 条内")


def _resolve_target_kinds(kinds, hits: list) -> list:
    """缺省取全部命中 kind；显式 kinds 校验合法性/命中/去重，空列表报错。"""
    if kinds is None:
        return list(hits)
    target_kinds = []
    for kind in kinds:
        if kind not in KINDS:
            raise ValueError(f"kind 非法: {kind!r}（可选 {KINDS}）")
        if kind not in hits:
            raise ValueError(
                f"kind={kind} 本条没命中（命中 {hits}），不裁孤儿")
        if kind not in target_kinds:
            target_kinds.append(kind)
    if not target_kinds:
        raise ValueError("kinds 为空")
    return target_kinds


def _previous_verdicts(rows, skey: str, index: int, fp: str,
                       target_kinds: list) -> dict:
    previous = {}
    for kind, (old_word, _row) in latest_verdicts(rows).get(
            (skey, index, fp), {}).items():
        if kind in target_kinds:
            previous[kind] = old_word
    return previous


def adjudicate(root: Path | str, topic: str, key: str, *,
               verdict, actor: str, kinds=None, index: int | None = None,
               fingerprint: str = "", reason: str = "",
               now: str = "") -> dict:
    """给一条真命中追加裁决。拒绝时抛 ValueError 且不落账。

    目标二选一：``index``（槽内序号，0 起）或 ``fingerprint``
    （须唯一命中）；两者都给则须一致。``kinds`` 缺省 = 该条
    全部命中 kind。返回落账行（含 previous 改判前裁决）。
    """
    word = normalize_verdict(verdict)
    if word is None:
        raise ValueError(
            f"裁决词非法: {verdict!r}（可选 false_positive/误报、"
            "confirmed/真阳性）")
    actor_text = redact(str(actor or "").strip())[:_ACTOR_LIMIT]
    if not actor_text:
        raise ValueError("actor 必填（谁裁的要能追）")
    skey = slot_key(key)
    entries = _all_entries(root, topic, skey)
    if fingerprint:
        index = _locate_by_fingerprint(entries, fingerprint, index)
    _validate_target_index(index, entries, skey)
    entry = entries[index]
    hits = hit_kinds_of(entry)
    if not hits:
        raise ValueError("目标条目没有 guardrail 命中，不裁决干净条目")
    target_kinds = _resolve_target_kinds(kinds, hits)
    fp = entry_fingerprint(entry)
    rows, _bad = read_adjudications(root, topic)
    previous = _previous_verdicts(rows, skey, index, fp, target_kinds)
    row = {
        "schema_version": SCHEMA_VERSION,
        "at": now or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "topic": str(topic), "key": skey, "index": index,
        "fingerprint": fp, "kinds": target_kinds, "verdict": word,
        "actor": actor_text,
        "reason": redact(str(reason or "").strip())[:_REASON_LIMIT],
        "previous": previous or None,
    }
    _append_rows(root, topic, [row])
    return row


def list_hits(root: Path | str, topic: str, key: str = "", *,
              only_unadjudicated: bool = False,
              limit: int = 50) -> list[dict]:
    """列命中条目供裁决定位：index/指纹/命中 kind/现裁决。

    现裁决只报旁路账本最新行（meta 标记由控制台账本合并
    口径处理）；正文与理由原文不进清单（理由可能带异常文本，
    定位靠 index+指纹足够）。
    """
    rows, _bad = read_adjudications(root, topic)
    latest = latest_verdicts(rows)
    slots = [slot_key(key)] if key else [
        str(s.get("key") or "") for s in TR.keys(root, topic)]
    out: list[dict] = []
    for skey in slots:
        for index, entry in enumerate(_all_entries(root, topic, skey)):
            hits = hit_kinds_of(entry)
            if not hits:
                continue
            fp = entry_fingerprint(entry)
            verdicts = {kind: word for kind, (word, _r)
                        in latest.get((skey, index, fp), {}).items()
                        if kind in hits}
            if only_unadjudicated and len(verdicts) >= len(hits):
                continue
            out.append({
                "topic": str(topic), "key": skey, "index": index,
                "fingerprint": fp, "at": entry.get("at", ""),
                "role": entry.get("role", ""),
                "driver": entry.get("driver", ""),
                "hit_kinds": hits, "reasons": reasons_of(entry),
                "verdicts": verdicts,
                "unadjudicated_kinds": [k for k in hits
                                        if k not in verdicts],
            })
    limit = max(1, int(limit or 50))
    return out[-limit:]


BATCH_LIMIT_DEFAULT = 200


def _plan_validate(verdict, actor: str, reason: str, match: str,
                   kinds, limit: int) -> tuple[str, str, str]:
    word = normalize_verdict(verdict)
    if word is None:
        raise ValueError(f"裁决词非法: {verdict!r}")
    if not redact(str(actor or "").strip()):
        raise ValueError("actor 必填（谁裁的要能追）")
    selector = redact(str(reason or "").strip())[:200]
    if not selector:
        raise ValueError("reason 选择器必填（同理由批量标记）")
    if match not in ("exact", "contains"):
        raise ValueError(f"match 非法: {match!r}（exact/contains）")
    if kinds is not None:
        for kind in kinds:
            if kind not in KINDS:
                raise ValueError(f"kind 非法: {kind!r}（可选 {KINDS}）")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError(f"limit 非法: {limit!r}（须 ≥1 整数）")
    return word, selector, redact(str(actor).strip())[:_ACTOR_LIMIT]


def _plan_target(skey: str, index: int, entry: dict, word: str,
                 latest: dict, kinds, selector: str, match: str,
                 include_adjudicated: bool) -> dict | None:
    reasons = reasons_of(entry)
    matched = [k for k, labels in reasons.items()
               if (kinds is None or k in kinds)
               and any(label == selector if match == "exact"
                       else selector in label
                       for label in labels)]
    if not matched:
        return None
    fp = entry_fingerprint(entry)
    current = {k: w for k, (w, _r)
               in latest.get((skey, index, fp), {}).items()
               if k in matched}
    mark_kinds = [k for k in matched
                  if k not in current
                  or (include_adjudicated
                      and current[k] != word)]
    if mark_kinds:
        action = "mark"
    elif all(current.get(k) == word for k in matched):
        action = "skip_same"
    else:
        action = "skip_adjudicated"
    return {
        "key": skey, "index": index, "fingerprint": fp,
        "matched_kinds": matched, "mark_kinds": mark_kinds,
        "reasons": {k: reasons[k] for k in matched},
        "current_verdicts": current, "action": action}


def plan_batch(root: Path | str, topic: str, *, reason: str,
               verdict, actor: str, kinds=None, key: str = "",
               match: str = "exact",
               include_adjudicated: bool = False,
               limit: int = BATCH_LIMIT_DEFAULT) -> dict:
    """批量裁决 dry-run 预览：零落账。

    按理由标签匹配命中 kind（exact 精确 / contains 子串），
    逐目标报现裁决与动作：mark（将落账）/ skip_same（已是
    同裁决）/ skip_adjudicated（已裁决为别的值、未显式
    include_adjudicated 不静默改判）。匹配超 limit 明说
    truncated，adjudicate_batch 将整批拒绝（防误伤大批）。
    """
    word, selector, actor_clean = _plan_validate(
        verdict, actor, reason, match, kinds, limit)
    rows, bad = read_adjudications(root, topic)
    latest = latest_verdicts(rows)
    slots = [slot_key(key)] if key else [
        str(s.get("key") or "") for s in TR.keys(root, topic)]
    targets: list[dict] = []
    for skey in slots:
        for index, entry in enumerate(_all_entries(root, topic, skey)):
            target = _plan_target(
                skey, index, entry, word, latest, kinds, selector, match,
                include_adjudicated)
            if target is not None:
                targets.append(target)
    mark_count = sum(1 for t in targets if t["action"] == "mark")
    return {
        "topic": str(topic), "reason_selector": selector,
        "match": match, "verdict": word,
        "actor": actor_clean,
        "include_adjudicated": bool(include_adjudicated),
        "limit": limit, "matched_targets": len(targets),
        "mark_targets": mark_count,
        "skip_same": sum(1 for t in targets
                         if t["action"] == "skip_same"),
        "skip_adjudicated": sum(1 for t in targets
                                if t["action"] == "skip_adjudicated"),
        "truncated": mark_count > limit,
        "ledger_bad_rows": bad, "targets": targets,
        "note": "dry-run 预览零落账；已裁决默认跳过不静默改判",
    }

def adjudicate_batch(root: Path | str, topic: str, *,
                     reason: str, verdict, actor: str, kinds=None,
                     key: str = "", match: str = "exact",
                     include_adjudicated: bool = False,
                     limit: int = BATCH_LIMIT_DEFAULT,
                     dry_run: bool = False, reason_note: str = "",
                     now: str = "") -> dict:
    """同理由批量裁决：先 plan 全校验，再单锁整批追加。

    每行带 batch 审计块（batch_id/选择器/批大小）；无可标记
    目标或超 limit 整批拒绝零落账。dry_run 只回预览。
    """
    plan = plan_batch(root, topic, reason=reason, verdict=verdict,
                      actor=actor, kinds=kinds, key=key, match=match,
                      include_adjudicated=include_adjudicated,
                      limit=limit)
    if dry_run:
        return {**plan, "dry_run": True, "written_rows": 0,
                "batch_id": None}
    if plan["truncated"]:
        raise ValueError(
            f"待标记 {plan['mark_targets']} 超 limit={limit}，"
            "整批拒绝（调大 limit 或收窄选择器）")
    marks = [t for t in plan["targets"] if t["action"] == "mark"]
    if not marks:
        raise ValueError(
            "无可标记目标（未匹配或已裁决跳过），未落账")
    stamp = now or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    batch_id = hashlib.sha256(
        f"{topic}|{plan['reason_selector']}|{plan['verdict']}|"
        f"{plan['actor']}|{stamp}|{len(marks)}".encode()).hexdigest()[:16]
    rows = []
    for t in marks:
        previous = {k: t["current_verdicts"][k]
                    for k in t["mark_kinds"]
                    if k in t["current_verdicts"]}
        rows.append({
            "schema_version": SCHEMA_VERSION, "at": stamp,
            "topic": str(topic), "key": t["key"],
            "index": t["index"], "fingerprint": t["fingerprint"],
            "kinds": t["mark_kinds"], "verdict": plan["verdict"],
            "actor": plan["actor"],
            "reason": redact(str(reason_note or "").strip())
            [:_REASON_LIMIT],
            "previous": previous or None,
            "batch": {"id": batch_id,
                      "reason_selector": plan["reason_selector"],
                      "match": match, "size": len(marks)},
        })
    _append_rows(root, topic, rows)
    return {**plan, "dry_run": False, "written_rows": len(rows),
            "batch_id": batch_id, "rows": rows}



__all__ = ["BATCH_LIMIT_DEFAULT", "KINDS", "LEDGER_NAME",
           "SCHEMA_VERSION", "VERDICTS", "adjudicate",
           "adjudicate_batch", "entry_fingerprint", "hit_kinds_of",
           "latest_verdicts", "ledger_path", "list_hits",
           "normalize_verdict", "plan_batch", "read_adjudications",
           "reasons_of", "slot_key"]
