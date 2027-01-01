"""闸门候选队列：把可自动检查的教训转成待人工审批的闸门候选（append-only JSONL）。"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agent_stack.ops import learned_gates as _LEARNED_GATES
from agent_stack.ports import filelock as FILELOCK
from agent_stack.runtime.paths import life_dir as _default_life_dir
from agent_stack.runtime.paths import topics_dir as _default_topics_dir

SCHEMA = "gate_candidate_v1"
QUEUE_FILE = "gate-candidates.jsonl"
KINDS = ("test", "lint", "arch", "doc", "verify")
STATUSES = ("pending", "approved", "rejected")
_DECISIONS = ("approved", "rejected")


def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def queue_path(life_dir=None) -> Path:
    root = Path(life_dir) if life_dir else Path(_default_life_dir())
    return root / QUEUE_FILE


@contextmanager
def _locked(path: Path, *, exclusive: bool):
    lock = path.with_suffix(path.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as lf:
        FILELOCK.lock(lf, exclusive=exclusive)
        try:
            yield
        finally:
            FILELOCK.unlock(lf)


def _rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out: list[dict] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（队列坏行跳过，不因一行脏数据丢整条队列）
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _fold(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in rows:
        cid = str(row.get("id") or "").strip()
        if cid:
            out[cid] = {**out.get(cid, {}), **row}
    return out


def _append(path: Path, obj: dict) -> None:
    line = json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _evidence(evidence) -> list[str]:
    if isinstance(evidence, str):
        evidence = [evidence]
    if not isinstance(evidence, (list, tuple)):
        return []
    return [str(e).strip()[:200] for e in evidence if str(e).strip()][:4]


def make_candidate(*, kind, target, description, principle="", category="",
                   topic="", source="", evidence=None, fingerprint="",
                   rule_spec=None) -> dict:
    kind = str(kind or "").strip().lower()
    target = str(target or "").strip()
    description = str(description or "").strip()
    if kind not in KINDS:
        raise ValueError(f"kind 非法：{kind!r}（允许 {'/'.join(KINDS)}）")
    if not target:
        raise ValueError("target 不能为空")
    if not description:
        raise ValueError("description 不能为空")
    topic = str(topic or "").strip()
    fingerprint = str(fingerprint or "").strip()
    key = {"kind": kind, "target": target}
    if fingerprint:
        key["fingerprint"] = fingerprint
    else:
        key.update(description=description, topic=topic)
    cid = "gc-" + hashlib.sha256(
        json.dumps(key, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    candidate = {
        "schema": SCHEMA,
        "id": cid,
        "kind": kind,
        "target": target,
        "description": description,
        "principle": str(principle or "").strip()[:240],
        "category": str(category or "").strip(),
        "topic": topic,
        "source": str(source or "").strip(),
        "evidence": _evidence(evidence),
        "fingerprint": fingerprint,
        "status": "pending",
        "created_at": _ts(),
    }
    if rule_spec is not None:
        candidate["rule_spec"] = rule_spec
    return candidate


def load_candidates(*, life_dir=None) -> list[dict]:
    path = queue_path(life_dir)
    if not path.is_file():
        return []
    with _locked(path, exclusive=False):
        rows = _rows(path)
    items = list(_fold(rows).values())
    items.sort(key=lambda r: (str(r.get("created_at") or ""),
                              str(r.get("id") or "")))
    return items


def record_candidate(candidate, *, life_dir=None) -> tuple[dict, bool]:
    path = queue_path(life_dir)
    with _locked(path, exclusive=True):
        folded = _fold(_rows(path))
        cid = str(candidate.get("id") or "").strip()
        if cid and cid in folded:
            return folded[cid], False
        _append(path, candidate)
    return candidate, True


def decide(candidate_id, decision, *, by="", note="", life_dir=None,
           config_path=None, mount_learned=True) -> dict | None:
    if decision not in _DECISIONS:
        raise ValueError(f"decision 非法：{decision!r}（只允许 approved/rejected）")
    path = queue_path(life_dir)
    if not path.is_file():
        return None
    with _locked(path, exclusive=True):
        cur = _fold(_rows(path)).get(str(candidate_id or "").strip())
        if not cur or cur.get("status") != "pending":
            return None
        updated = {
            **cur,
            "status": decision,
            "decided_at": _ts(),
            "decided_by": str(by or "").strip() or "cli",
            "decision_note": str(note or "").strip()[:300],
        }
        _append(path, updated)
    if decision == "approved" and mount_learned:
        try:
            mounted_on_approve(updated, config_path=config_path)
        except Exception:  # noqa: swallow（规则挂载是批准后的附加动作，失败不得影响队列状态）
            pass
    return updated


def verify_candidate(candidate, *, fault_samples=None, live_samples=None,
                     detector=None, life_dir=None, rule_spec=None) -> dict:
    """静态规则候选验真：正例必拦 + 存量 0 误报，结果以 verified 字段入队。"""
    cand = candidate if isinstance(candidate, dict) else {}
    token = str(cand.get("fingerprint") or "").strip() \
        or str(cand.get("target") or "").strip()
    spec = rule_spec if isinstance(rule_spec, dict) else cand.get("rule_spec")
    rule_errors: list[str] = []
    rule_hit = None
    if isinstance(spec, dict):
        rule_errors = _LEARNED_GATES.validate_rule(spec)
        if not rule_errors:
            def _rule_hit(text: str, _spec=spec) -> bool:
                return bool(_LEARNED_GATES.check_source(text, None, [_spec]))
            rule_hit = _rule_hit

    def _default_hit(text: str) -> bool:
        return bool(token) and token in str(text)

    if callable(detector):
        hit = detector
    elif rule_hit is not None:
        hit = rule_hit
    else:
        hit = _default_hit
    faults = [str(s) for s in (fault_samples or []) if str(s).strip()]
    lives = [str(s) for s in (live_samples or []) if str(s).strip()]
    missed = [s[:80] for s in faults if not hit(s)]
    false_pos = [s[:80] for s in lives if hit(s)]
    verified = {"schema": "gate_candidate_verify_v1",
                "ok": bool(faults or lives) and not missed and not false_pos,
                "fault_samples": len(faults), "live_samples": len(lives),
                "missed": missed[:3], "false_positives": false_pos[:3]}
    if isinstance(spec, dict):
        verified["rule_id"] = str(spec.get("id") or "")
        verified["rule_valid"] = not rule_errors
        if rule_errors:
            verified["ok"] = False
            verified["rule_errors"] = rule_errors[:5]
    if not faults and not lives:
        verified["why"] = "无样本可验真（需至少 1 条故障样本或存量样本）"
    elif rule_errors:
        verified["why"] = "rule_spec 非法：" + "；".join(rule_errors[:3])
    if cand.get("id") and any(faults or lives):
        record_candidate({**cand, "verified": verified}, life_dir=life_dir)
    return verified


def mounted_on_approve(candidate, *, config_path=None) -> dict:
    """验真通过且已批准时幂等挂载声明式规则；任何失败都返回结果而不抛异常。"""
    cand = candidate if isinstance(candidate, dict) else {}
    spec = cand.get("rule_spec")
    if not isinstance(spec, dict):
        return {"mounted": False, "ok": False, "reason": "no_rule_spec"}
    if cand.get("status") != "approved":
        return {"mounted": False, "ok": False, "reason": "not_approved"}
    verified = cand.get("verified")
    if not isinstance(verified, dict) or not verified.get("ok"):
        return {"mounted": False, "ok": False, "reason": "not_verified"}
    try:
        result = _LEARNED_GATES.upsert_rule(config_path, spec)
    except _LEARNED_GATES.LearnedGateConfigError as exc:
        return {"mounted": False, "ok": False, "reason": "invalid_rule",
                "error": str(exc)[:200]}
    except OSError as exc:
        return {"mounted": False, "ok": False, "reason": "write_failed",
                "error": str(exc)[:200]}
    return {"mounted": True, "ok": True, "reason": "mounted", **result}


def format_table(rows) -> str:
    items = [r for r in (rows or []) if isinstance(r, dict)]
    if not items:
        return "（无）"
    cols = ("id", "status", "kind", "topic", "target", "description")
    cells = [[" ".join(str(r.get(c) or "-").split()) or "-" for c in cols]
             for r in items]
    widths = [max(len(c), *(len(row[i]) for row in cells))
              for i, c in enumerate(cols)]

    def _line(vals) -> str:
        return "  ".join(v.ljust(w) for v, w in zip(vals, widths)).rstrip()

    out = [_line(cols), _line("-" * w for w in widths)]
    out += [_line(row) for row in cells]
    counts = " / ".join(f"{s} {sum(1 for r in items if r.get('status') == s)}"
                        for s in STATUSES)
    out.append(f"共 {len(items)} 条：{counts}")
    return "\n".join(out)


def _topics_root(topics_dir) -> Path:
    if topics_dir:
        return Path(topics_dir)
    env = os.environ.get("AGENT_STACK_TOPICS")
    return Path(env).expanduser() if env else Path(_default_topics_dir())


def scan_repeated_defects(topics_dir=None, *, min_count=2, life_dir=None,
                          apply=True) -> list[dict]:
    root = _topics_root(topics_dir)
    seen: dict[str, dict] = {}
    for attempt_file in sorted(root.glob("*/attempts.jsonl")):
        topic = attempt_file.parent.name
        try:
            text = attempt_file.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单个 topic 账本读不到就跳过，不影响其他 topic 的缺陷聚合）
            continue
        for raw in text.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:  # noqa: swallow（坏 attempts 行跳过，半截行不当缺陷计数）
                continue
            if not isinstance(row, dict):
                continue
            fp = str(row.get("defect_fingerprint") or "").strip()
            if not fp:
                continue
            agg = seen.setdefault(fp, {"topics": set(), "count": 0,
                                       "gates": set()})
            agg["topics"].add(topic)
            agg["count"] += 1
            gate = str(row.get("gate") or "").strip()
            if gate:
                agg["gates"].add(gate)
    out: list[dict] = []
    for fp in sorted(seen):
        agg = seen[fp]
        topics = sorted(agg["topics"])
        if len(topics) < min_count:
            continue
        gates = ",".join(sorted(agg["gates"])) or "-"
        desc = (f"缺陷指纹 {fp} 在 {len(topics)} 个主题中重复出现"
                f"（共 {agg['count']} 次，gate: {gates}），应转为自动检查")
        cand = make_candidate(
            kind="test", target=f"defect:{fp}", description=desc,
            source="scan:repeated_defects",
            evidence=[f"topics:{','.join(topics)}"[:200]], fingerprint=fp)
        cid, created = cand["id"], False
        if apply:
            rec, created = record_candidate(cand, life_dir=life_dir)
            cid = rec["id"]
        out.append({"fingerprint": fp, "topic_count": len(topics),
                    "topics": topics, "candidate_id": cid, "created": created})
    return out


__all__ = ["SCHEMA", "QUEUE_FILE", "KINDS", "STATUSES", "queue_path",
           "make_candidate", "record_candidate", "load_candidates", "decide",
           "format_table", "scan_repeated_defects", "verify_candidate",
           "mounted_on_approve"]
