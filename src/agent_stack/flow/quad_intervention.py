"""Quad Unit 人工干预：安全点暂停、归档、重规划与级联。"""

from __future__ import annotations

from agent_stack.flow.quad_unit_archive import (
    _LIVE_DIRS,
    _LIVE_FILES,
    _archive_unit,
    _clean_live,
)

import hashlib
import json
import re
import shutil
import stat
import uuid
from pathlib import Path

from agent_stack.contracts import PausedBy
from agent_stack.contracts.unit import ControlState, QuadPhase, ScheduleState
from agent_stack.ports import gitcmd as GITCMD
from agent_stack.ports.state import fsync_dir
from agent_stack.store.jsonio import atomic_json
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import TopicPhase, TopicStore, now

_ID = re.compile(r"^[A-Za-z0-9_-]+$")

#: 树外 Topic Manager 授权通过安全点指令队列执行的治理动作。
GOVERNANCE_ACTIONS = frozenset({
    "inject_directive", "prune_and_replan", "force_split", "force_merge",
    "arbitrate_contract",
    # 树手术一等化（第三批）：真 rebalance / 真 prune，语义见
    # tree_surgery 纯函数；旧 force_*/prune_and_replan 保持兼容不改义。
    "rebalance_shares", "prune_subtree", "reparent_subtree", "merge_siblings",
})


class QuadInterventionError(RuntimeError):
    pass


class QuadInterventionConflict(QuadInterventionError):
    pass


def _safe_id(value: str) -> str:
    out = str(value or "").strip()
    if not _ID.fullmatch(out):
        raise QuadInterventionError(f"request_id 非法：{value!r}")
    return out


def _atomic_json(path: Path, data: dict) -> None:
    atomic_json(path, data, indent=2, sort_keys=True, trailing_newline=True)


def _node_dir(store: TopicStore, topic: str, unit_id: str) -> Path:
    return store.dir(topic) / "nodes" / unit_id


def _request_path(store: TopicStore, topic: str, unit_id: str,
                  request_id: str) -> Path:
    return _node_dir(store, topic, unit_id) / "interventions" / request_id / "request.json"


def _load_request(store: TopicStore, topic: str, unit_id: str,
                  request_id: str) -> dict:
    path = _request_path(store, topic, unit_id, request_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise QuadInterventionError(f"干预请求不存在：{topic}/{unit_id}/{request_id}") from exc


def _descendants(qs: QuadStore, unit_id: str) -> set[str]:
    found: set[str] = set()

    def visit(uid: str) -> None:
        for child in qs.load(uid).children_ids:
            if child not in found:
                found.add(child)
                visit(child)

    visit(unit_id)
    return found


def _closure(qs: QuadStore, target: str, discard: bool) -> list[str]:
    """一次干预要锁住的 Unit 集合。

    纯暂停（discard=False）只锁目标 + **非终态**后代：终态单元没有可停的
    东西，把它扫进 affected 会被改成 PAUSED，而恢复时它的 resume_phase
    仍是 COMPLETED/FAILED，`resume_many` 直接拒绝——整个 Topic 从此既不能
    恢复也不能继续。退休单元同理不进任何闭包（退休是终局，不能复活）。
    带 instruction 的重规划（discard=True）锁 target 与传递依赖者（含终态：
    它们会被整体回退重做），但不碰退休单元。
    """
    if not discard:
        candidates = {target, *_descendants(qs, target)}
    else:
        units = qs.list()
        candidates = {target}
        changed = True
        while changed:
            changed = False
            for unit in units:
                if unit.unit_id not in candidates and candidates.intersection(unit.depends_on):
                    candidates.add(unit.unit_id)
                    changed = True
    keep = []
    for uid in candidates:
        unit = qs.load(uid)
        if unit.control_state == ControlState.RETIRED.value:
            continue
        if uid != target and unit.terminal and not discard:
            continue
        keep.append(uid)
    return sorted(keep, key=lambda x: (qs.load(x).created_seq, x))


def _project_root_pause(store: TopicStore, topic: str) -> None:
    t = store.load(topic)
    if not t.unit_id:
        return
    root = QuadStore(store, topic).load(t.unit_id)
    if root.control_state in {
        ControlState.REQUESTED.value, ControlState.PAUSING.value,
        ControlState.PAUSED.value,
    }:
        if t.phase != TopicPhase.PAUSED.value:
            store.set_phase(topic, TopicPhase.PAUSED.value,
                            paused_by=PausedBy.MANUAL.value,
                            paused_at_phase=t.phase, control_state="suspended")










def _discard(store: TopicStore, topic: str, target: str,
             request: dict) -> None:
    qs = QuadStore(store, topic)
    affected = set(request["affected_unit_ids"])
    descendants: set[str] = set()
    for uid in affected:
        descendants.update(_descendants(qs, uid))
    retired = descendants - affected
    for uid in sorted(affected | retired):
        _archive_unit(store, topic, uid, request)
    for uid in sorted(affected | retired):
        _clean_live(store, topic, uid)
    expected = {uid: qs.load(uid).rev for uid in retired}
    if expected:
        qs.cas_many(expected, {
            uid: {"control_state": ControlState.RETIRED.value,
                  "schedule_state": ScheduleState.DONE.value,
                  "blocked_by": [], "active_attempt_id": "",
                  "superseded_by": target}
            for uid in retired
        })
        for uid in retired:
            qs.append_event(uid, {"event": "unit.intervention.retired",
                                  "request_id": request["request_id"],
                                  "superseded_by": target})
    expected = {uid: qs.load(uid).rev for uid in affected}
    updates = {}
    for uid in affected:
        unit = qs.load(uid)
        context = dict(unit.inherit_context or {})
        context["child_deliverables"] = [
            row for row in context.get("child_deliverables") or []
            if not isinstance(row, dict) or row.get("unit_id") not in retired
        ]
        updates[uid] = {
            "control_state": ControlState.PAUSING.value,
            "schedule_state": ScheduleState.BLOCKED.value,
            "blocked_by": ["intervention"], "children_ids": [],
            "depends_on": [x for x in unit.depends_on if x not in retired],
            "checks": {}, "rounds": {}, "mode": "", "worktree": "",
            "producer_models": [], "failure_reason": "",
            "macro_subdivision_used": False, "replan_pending": True,
            "active_attempt_id": "", "inherit_context": context,
        }
    qs.cas_many(expected, updates)


def _restore_terminal_pause_unit(qs: QuadStore, uid: str) -> object:
    current = qs.load(uid)
    records = (qs.list_escalations(uid)
               if current.phase == QuadPhase.FAILED.value else [])
    if current.control_state == ControlState.RETIRED.value:
        if current.pause_id:
            updated = qs.update(uid, expected_rev=current.rev, pause_id="")
        else:
            updated = current
    else:
        updated = qs.update(uid, expected_rev=current.rev, pause_id="",
                            control_state=ControlState.RUNNING.value,
                            schedule_state=(ScheduleState.DONE.value if current.terminal
                                            else ScheduleState.READY.value),
                            blocked_by=[])
    for record in records:
        if record.get("status") == "open" and record.get("applied"):
            qs.save_escalation(uid, {**record, "unit_rev": updated.rev},
                               expected_revision=int(record.get("revision") or 0))
    return updated


def _cancel_terminal_target_pause(qs: QuadStore, request: dict,
                                  target) -> list[str] | None:
    if not (target.terminal or target.control_state == ControlState.RETIRED.value):
        return None
    with qs.escalation_control_locked():
        for uid in list(request["affected_unit_ids"]):
            _restore_terminal_pause_unit(qs, uid)
    cancelled = {**request, "status": "cancelled", "affected_unit_ids": []}
    _atomic_json(_request_path(qs.topics, qs.topic, request["unit_id"],
                               request["request_id"]), cancelled)
    return []


def _filter_effective_pause_units(qs: QuadStore, request: dict) -> list[str]:
    affected = list(request["affected_unit_ids"])
    effective = []
    for uid in affected:
        unit = qs.load(uid)
        if unit.terminal or unit.control_state == ControlState.RETIRED.value:
            continue
        effective.append(uid)
    if effective != affected:
        request["affected_unit_ids"] = effective
        _atomic_json(_request_path(qs.topics, qs.topic, request["unit_id"],
                                   request["request_id"]), request)
    return effective


def _request_pause_cas(qs: QuadStore, request: dict,
                       affected: list[str]) -> None:
    expected = {}
    for uid in affected:
        unit = qs.load(uid)
        if (unit.pause_id == request["request_id"] and unit.control_state in {
                ControlState.REQUESTED.value, ControlState.PAUSING.value,
                ControlState.PAUSED.value}):
            continue
        expected[uid] = unit.rev
    if expected:
        qs.cas_many(expected, {
            uid: {"control_state": ControlState.REQUESTED.value,
                  "pause_id": request["request_id"],
                  "schedule_state": ScheduleState.BLOCKED.value,
                  "blocked_by": ["intervention"], "replan_pending": False}
            for uid in expected
        })
        for uid in expected:
            qs.append_event(uid, {"event": "unit.intervention.requested",
                                  "request_id": request["request_id"],
                                  "discard": bool(request.get("discard")),
                                  "who": request.get("who") or "human",
                                  "recovered": True})


def _ensure_pause_requested(qs: QuadStore, request: dict) -> list[str]:
    affected = list(request["affected_unit_ids"])
    target = qs.load(request["unit_id"])
    cancelled = _cancel_terminal_target_pause(qs, request, target)
    if cancelled is not None:
        return cancelled
    affected = _filter_effective_pause_units(qs, request)
    _request_pause_cas(qs, request, affected)
    return [uid for uid in affected if qs.load(uid).control_state in {
        ControlState.REQUESTED.value, ControlState.PAUSING.value}]


def _supersede_pause_requests(store: TopicStore, topic: str, unit_ids: list[str],
                              keep_id: str) -> None:
    for unit_id in unit_ids:
        directory = _node_dir(store, topic, unit_id) / "interventions"
        for path in sorted(directory.glob("*/request.json")):
            try:
                request = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # noqa: swallow（坏旧请求不阻断新干预，由 advance_pending 单独报告）
                continue
            if request.get("request_id") == keep_id:
                continue
            if request.get("status") in {"resumed", "cancelled", "superseded"}:
                continue
            _atomic_json(path, {**request, "status": "superseded",
                                "superseded_at": now()})


def request_pause(store: TopicStore, topic: str, unit_id: str, *,
                  instruction: str = "", request_id: str = "",
                  who: str = "human") -> dict:
    qs = QuadStore(store, topic)
    with qs.intervention_control_locked():
        return _request_pause(store, topic, unit_id, instruction=instruction,
                              request_id=request_id, who=who)


def _request_pause(store: TopicStore, topic: str, unit_id: str, *,
                   instruction: str = "", request_id: str = "",
                   who: str = "human") -> dict:
    t = store.load(topic)
    if t.engine_version != "quad_step_v1":
        raise QuadInterventionError(f"不是 Quad Topic：{topic}")
    qs = QuadStore(store, topic)
    unit = qs.load(unit_id)
    if unit.terminal or unit.control_state == ControlState.RETIRED.value:
        raise QuadInterventionError(f"Unit 已终态或退休，不能暂停：{unit_id}")
    rid = _safe_id(request_id or uuid.uuid4().hex)
    instruction = str(instruction or "").strip()
    fingerprint = hashlib.sha256(
        (unit_id + "\n" + instruction).encode("utf-8")).hexdigest()
    path = _request_path(store, topic, unit_id, rid)
    if path.exists():
        existing = _load_request(store, topic, unit_id, rid)
        if existing.get("fingerprint") != fingerprint:
            raise QuadInterventionConflict(
                f"request_id 已用于不同干预：{rid}")
        if existing.get("status") in {"cancelled", "resumed", "superseded"}:
            raise QuadInterventionConflict(f"干预请求已结束：{rid}")
        _ensure_pause_requested(qs, existing)
        return advance(store, topic, unit_id, request=existing)
    affected = _closure(qs, unit_id, bool(instruction))
    supersede_ids = set(affected)
    if instruction:
        for uid in affected:
            supersede_ids.update(_descendants(qs, uid))
    _supersede_pause_requests(store, topic, sorted(supersede_ids), rid)
    request = {
        "version": 1, "request_id": rid, "topic": topic, "unit_id": unit_id,
        "instruction": instruction, "discard": bool(instruction),
        "fingerprint": fingerprint, "affected_unit_ids": affected,
        "epoch": unit.epoch, "created_at": now(), "who": str(who or "human"),
    }
    _atomic_json(path, request)
    expected = {uid: qs.load(uid).rev for uid in affected}
    try:
        qs.cas_many(expected, {
            uid: {"control_state": ControlState.REQUESTED.value,
                  "pause_id": rid, "schedule_state": ScheduleState.BLOCKED.value,
                  "blocked_by": ["intervention"], "replan_pending": False}
            for uid in affected
        })
    except RuntimeError as exc:
        raise QuadInterventionConflict(str(exc)) from exc
    for uid in affected:
        qs.append_event(uid, {"event": "unit.intervention.requested",
                              "request_id": rid, "discard": bool(instruction),
                              "who": request["who"]})
    result = advance(store, topic, unit_id)
    _project_root_pause(store, topic)
    return result


def _prepare_advance_request(store: TopicStore, topic: str, unit_id: str,
                             unit, request: dict | None):
    if request is None:
        if unit.control_state not in {
                ControlState.REQUESTED.value, ControlState.PAUSING.value,
        }:
            return None, status(store, topic, unit_id)
        return _load_request(store, topic, unit_id, unit.pause_id), None
    if request.get("unit_id") != unit_id or request.get("topic") != topic:
        raise QuadInterventionConflict("干预请求归属不匹配")
    return request, None


def _advance_early_status(store: TopicStore, topic: str, unit_id: str,
                          request: dict, affected: list[str], qs: QuadStore):
    if request.get("status") in {"cancelled", "resumed", "superseded"}:
        return status(store, topic, unit_id)
    if not any(qs.load(uid).control_state in {
            ControlState.REQUESTED.value, ControlState.PAUSING.value}
            for uid in affected):
        return status(store, topic, unit_id)
    return None


def _pause_on_active_attempts(store: TopicStore, topic: str, unit_id: str,
                              affected: list[str], qs: QuadStore):
    if not any(qs.load(uid).active_attempt_id for uid in affected):
        return None
    expected = {uid: qs.load(uid).rev for uid in affected}
    qs.cas_many(expected, {
        uid: {"control_state": ControlState.PAUSING.value}
        for uid in affected
    })
    _project_root_pause(store, topic)
    return status(store, topic, unit_id)


def _quiesce_discard_descendants(qs: QuadStore,
                                affected: list[str]) -> set[str]:
    descendants: set[str] = set()
    for uid in affected:
        descendants.update(_descendants(qs, uid))
    quiesce = {}
    for uid in descendants:
        current = qs.load(uid)
        if current.terminal or current.control_state == ControlState.RETIRED.value:
            continue
        if (current.control_state != ControlState.PAUSED.value
                or current.schedule_state != ScheduleState.BLOCKED.value):
            quiesce[uid] = current.rev
    if quiesce:
        qs.cas_many(quiesce, {
            uid: {"control_state": ControlState.PAUSED.value,
                  "schedule_state": ScheduleState.BLOCKED.value,
                  "blocked_by": ["intervention"], "replan_pending": False}
            for uid in quiesce
        })
    return descendants


def _pause_for_descendant_attempts(store: TopicStore, topic: str, unit_id: str,
                                  affected: list[str], descendants: set[str],
                                  qs: QuadStore):
    if not any(qs.load(uid).active_attempt_id for uid in descendants):
        return None
    expected = {uid: qs.load(uid).rev for uid in affected}
    qs.cas_many(expected, {
        uid: {"control_state": ControlState.PAUSING.value}
        for uid in affected
    })
    _project_root_pause(store, topic)
    return status(store, topic, unit_id)


def _cas_affected_pausing(qs: QuadStore, affected: list[str]) -> None:
    expected = {uid: qs.load(uid).rev for uid in affected}
    qs.cas_many(expected, {
        uid: {"control_state": ControlState.PAUSING.value}
        for uid in affected
    })


def _complete_advance_pause(store: TopicStore, topic: str, unit_id: str,
                            request: dict, affected: list[str],
                            qs: QuadStore) -> dict:
    expected = {uid: qs.load(uid).rev for uid in affected}
    qs.cas_many(expected, {
        uid: {"control_state": ControlState.PAUSED.value,
              "schedule_state": ScheduleState.BLOCKED.value,
              "blocked_by": ["intervention"],
              "replan_pending": bool(request.get("discard"))}
        for uid in affected
    })
    for uid in affected:
        qs.append_event(uid, {"event": "unit.intervention.paused",
                              "request_id": request["request_id"],
                              "archive": str(_node_dir(store, topic, uid)
                                             / "interventions"
                                             / request["request_id"] / "archive" / uid)
                              if request.get("discard") else ""})
    _project_root_pause(store, topic)
    return status(store, topic, unit_id)


def advance(store: TopicStore, topic: str, unit_id: str, *,
            request: dict | None = None) -> dict:
    qs = QuadStore(store, topic)
    unit = qs.load(unit_id)
    request, early = _prepare_advance_request(
        store, topic, unit_id, unit, request)
    if early is not None:
        return early
    affected = list(request["affected_unit_ids"])
    early = _advance_early_status(
        store, topic, unit_id, request, affected, qs)
    if early is not None:
        return early
    early = _pause_on_active_attempts(
        store, topic, unit_id, affected, qs)
    if early is not None:
        return early
    if request.get("discard"):
        descendants = _quiesce_discard_descendants(qs, affected)
        early = _pause_for_descendant_attempts(
            store, topic, unit_id, affected, descendants, qs)
        if early is not None:
            return early
        _cas_affected_pausing(qs, affected)
        _discard(store, topic, unit_id, request)
    return _complete_advance_pause(
        store, topic, unit_id, request, affected, qs)


def recover_stale_attempts(store: TopicStore, topic: str) -> int:
    qs = QuadStore(store, topic)
    recovered = 0
    for unit in qs.list():
        if not unit.active_attempt_id:
            continue
        qs.update(unit.unit_id, expected_rev=unit.rev, active_attempt_id="")
        qs.append_event(unit.unit_id, {"event": "unit.attempt.recovered",
                                       "attempt_id": unit.active_attempt_id,
                                       "reason": "flow_restart"})
        recovered += 1
    return recovered


def advance_pending(store: TopicStore, topic: str) -> None:
    qs = QuadStore(store, topic)
    with qs.intervention_control_locked():
        return _advance_pending(store, topic)


def _scan_resume_journals(store: TopicStore, topic: str,
                          qs: QuadStore) -> None:
    """恢复中断的 resuming 日志（不可读直接报错，避免静默丢恢复）。"""
    for path in sorted(qs.root.glob("*/interventions/*/resume.json")):
        try:
            journal = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise QuadInterventionError(f"恢复日志不可读：{path}") from exc
        if journal.get("topic") == topic and journal.get("status") == "resuming":
            _finish_resume(store, topic, journal["unit_id"], journal)


def _scan_pending_request_files(store: TopicStore, topic: str,
                                qs: QuadStore, seen: set[str]) -> None:
    """扫描未终结的 pause 请求文件，确保暂停态并推进。"""
    for path in sorted(qs.root.glob("*/interventions/*/request.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏请求文件由真实控制态扫描和 step 错误账兜底）
            continue
        if request.get("topic") != topic or request.get("status") in {
                "cancelled", "resumed", "superseded"}:
            continue
        key = (str(request.get("unit_id") or ""),
               str(request.get("request_id") or ""))
        if not all(key) or key in seen:
            continue
        seen.add(key)
        pending = _ensure_pause_requested(qs, request)
        if pending:
            advance(store, topic, request["unit_id"], request=request)


def _scan_stale_paused_units(store: TopicStore, topic: str,
                             qs: QuadStore, seen: set[str]) -> None:
    """控制态停留在 REQUESTED/PAUSING 的 Unit：请求已终结则复位，否则推进。"""
    for unit in qs.list():
        if unit.control_state not in {
            ControlState.REQUESTED.value, ControlState.PAUSING.value,
        }:
            continue
        key = unit.pause_id or unit.unit_id
        if key in seen:
            continue
        seen.add(key)
        if unit.pause_id:
            stale = _load_request(store, topic, unit.unit_id, unit.pause_id)
            if stale.get("status") in {"cancelled", "resumed", "superseded"}:
                qs.update(unit.unit_id, expected_rev=unit.rev, pause_id="",
                          control_state=ControlState.RUNNING.value,
                          schedule_state=ScheduleState.READY.value, blocked_by=[],
                          replan_pending=False)
                continue
        advance(store, topic, unit.unit_id)


def _advance_pending(store: TopicStore, topic: str) -> None:
    qs = QuadStore(store, topic)
    seen: set[str] = set()
    _scan_resume_journals(store, topic, qs)
    _scan_pending_request_files(store, topic, qs, seen)
    _scan_stale_paused_units(store, topic, qs, seen)


def _resume_path(store: TopicStore, topic: str, unit_id: str,
                 request_id: str) -> Path:
    return _node_dir(store, topic, unit_id) / "interventions" / request_id / "resume.json"


def _resume_fingerprint(journal: dict) -> str:
    payload = {key: journal.get(key) for key in (
        "request_id", "topic", "unit_id", "who", "steer", "replan",
        "affected", "updates",
    )}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _mark_resume_request_file(store: TopicStore, topic: str, unit_id: str,
                             request_id: str) -> None:
    request_path = _request_path(store, topic, unit_id, request_id)
    if request_path.exists():
        request = json.loads(request_path.read_text(encoding="utf-8"))
        _atomic_json(request_path, {**request, "status": "resumed"})


def _validate_resume_journal(store: TopicStore, topic: str, unit_id: str,
                             journal: dict):
    if journal.get("topic") != topic or journal.get("unit_id") != unit_id:
        raise QuadInterventionConflict("恢复日志归属不匹配")
    if journal.get("fingerprint") != _resume_fingerprint(journal):
        raise QuadInterventionConflict("恢复日志指纹不匹配")
    _mark_resume_request_file(
        store, topic, unit_id, journal["request_id"])
    if journal.get("status") in {"applied", "superseded"}:
        return status(store, topic, unit_id)
    if journal.get("status") != "resuming":
        raise QuadInterventionConflict("恢复日志状态非法")
    return None


def _resume_pause_conflict(qs: QuadStore, journal: dict,
                           affected: list[dict]) -> bool:
    return any(qs.load(x["unit_id"]).pause_id not in {"", journal["request_id"]}
               for x in affected)


def _supersede_resume_journal(store: TopicStore, topic: str, unit_id: str,
                              journal: dict) -> dict:
    journal = {**journal, "status": "superseded", "superseded_at": now()}
    _atomic_json(_resume_path(store, topic, unit_id, journal["request_id"]), journal)
    return status(store, topic, unit_id)


def _restore_terminal_resume_unit(qs: QuadStore, item: dict) -> None:
    uid = item["unit_id"]
    rec = qs.load(uid)
    want_rev = int(item["expected_rev"])
    if (rec.rev >= want_rev + 1 and rec.pause_id == ""
            and rec.control_state == ControlState.RUNNING.value):
        return
    if rec.rev != want_rev or rec.control_state != ControlState.PAUSED.value:
        raise QuadInterventionConflict(
            f"终态 Unit 恢复 CAS 冲突：{uid} rev={rec.rev} expected={want_rev}")
    qs.cas_many({uid: rec.rev}, {uid: {
        "control_state": ControlState.RUNNING.value,
        "schedule_state": ScheduleState.DONE.value,
        "blocked_by": [], "pause_id": "", "replan_pending": False,
        "active_attempt_id": ""}})


def _restore_terminal_resume_units(qs: QuadStore,
                                   terminal: list[dict]) -> None:
    for item in terminal:
        _restore_terminal_resume_unit(qs, item)


def _resume_live_units(qs: QuadStore, journal: dict,
                       live: list[dict]) -> dict:
    expected = {x["unit_id"]: int(x["expected_rev"]) for x in live}
    epochs = {x["unit_id"]: int(x["expected_epoch"]) for x in live}
    phases = {x["unit_id"]: x["resume_phase"] for x in live}
    qs.resume_many(expected, {k: journal["updates"][k] for k in expected},
                    expected_epochs=epochs, resume_phases=phases,
                    replan=bool(journal.get("replan")))
    return expected


def _emit_resumed_events(qs: QuadStore, affected: list[dict],
                        journal: dict) -> None:
    for item in affected:
        qs.append_event(item["unit_id"], {
            "event": "unit.intervention.resumed", "request_id": journal["request_id"],
            "who": journal["who"], "replan": bool(journal.get("replan")),
            "steer": bool(journal.get("steer")),
        })


def _finish_resume(store: TopicStore, topic: str, unit_id: str,
                   journal: dict) -> dict:
    early = _validate_resume_journal(store, topic, unit_id, journal)
    if early is not None:
        return early
    qs = QuadStore(store, topic)
    affected = list(journal.get("affected") or [])
    if not affected:
        raise QuadInterventionConflict("恢复日志缺少受影响 Unit")
    if _resume_pause_conflict(qs, journal, affected):
        return _supersede_resume_journal(store, topic, unit_id, journal)
    runnable = {x.value for x in QuadPhase} - {QuadPhase.COMPLETED.value,
                                               QuadPhase.FAILED.value}
    live = [x for x in affected if x.get("resume_phase") in runnable]
    # 旧版本暂停闭包会扫进终态后代（resume_phase=COMPLETED/FAILED），
    # resume_many 会因阶段不可运行而永久拒绝。终态单元没有可恢复的工作：
    # 幂等地把被误停的控制态还原成 RUNNING/DONE，再恢复其余 Unit。
    terminal = [x for x in affected if x.get("resume_phase") not in runnable]
    _restore_terminal_resume_units(qs, terminal)
    if live:
        expected = _resume_live_units(qs, journal, live)
    _emit_resumed_events(qs, affected, journal)
    topic_row = store.load(topic)
    if topic_row.unit_id in expected and topic_row.phase == TopicPhase.PAUSED.value:
        store.set_phase(topic, TopicPhase.RUNNING.value,
                        paused_by="", paused_at_phase="", control_state="active")
        store.append_event(topic, {"event": "topic.resumed", "to": "running",
                                   "who": journal["who"], "by": "quad"})
    journal = {**journal, "status": "applied", "applied_at": now()}
    _atomic_json(_resume_path(store, topic, unit_id, journal["request_id"]), journal)
    return status(store, topic, unit_id)


def resume(store: TopicStore, topic: str, unit_id: str, *, request_id: str,
           expected_epoch: int, steer: str = "", who: str = "human") -> dict:
    qs = QuadStore(store, topic)
    with qs.intervention_control_locked():
        return _resume(store, topic, unit_id, request_id=request_id,
                       expected_epoch=expected_epoch, steer=steer, who=who)


def _check_resume_preconditions(unit, rid: str, expected_epoch: int,
                                request: dict, steer: str) -> str:
    """恢复前的控制态/pause_id/epoch/steer 合法性校验，返回规范化 steer。"""
    if unit.control_state != ControlState.PAUSED.value:
        raise QuadInterventionError(
            f"Unit 不是 paused：{unit.unit_id} control={unit.control_state}")
    if unit.pause_id != rid:
        raise QuadInterventionConflict(f"pause_id 不匹配：{unit.pause_id} != {rid}")
    if int(unit.epoch) != int(expected_epoch):
        raise QuadInterventionConflict(
            f"epoch 不匹配：actual={unit.epoch} expected={expected_epoch}")
    steer = str(steer or "").strip()
    if steer and not request.get("discard"):
        raise QuadInterventionConflict(
            "纯暂停不带 instruction；带 steer 重规划请重新 pause --instruction")
    return steer


def _build_resume_affected(qs: QuadStore, request: dict, rid: str,
                           discard: bool):
    """逐受影响 Unit 校验暂停归属并构造恢复快照与更新字段。"""
    affected = []
    updates = {}
    for uid in request["affected_unit_ids"]:
        current = qs.load(uid)
        if current.control_state != ControlState.PAUSED.value \
                or current.pause_id != rid:
            raise QuadInterventionConflict(f"受影响 Unit 未暂停：{uid}")
        affected.append({"unit_id": uid, "expected_rev": current.rev,
                         "expected_epoch": int(current.epoch),
                         "resume_phase": (QuadPhase.MICRO_PLANNING.value
                                          if discard else current.phase)})
        updates[uid] = {
            "control_state": ControlState.RUNNING.value,
            "schedule_state": ScheduleState.READY.value, "blocked_by": [],
            "pause_id": "", "replan_pending": False, "active_attempt_id": "",
        }
        # 人工/治理显式恢复 = 根因已处理：清掉连续失败计数，否则旧 streak
        # 会让修好后的第一次普通异常/故障立刻再次触发熔断暂停。
        rounds = dict(current.rounds or {})
        if rounds.get("step_error"):
            rounds["step_error"] = 0
            updates[uid]["rounds"] = rounds
        if current.infra_streak or current.last_infra_at:
            updates[uid].update(infra_streak=0, last_infra_at="")
        if discard:
            updates[uid].update({
                "epoch": int(current.epoch) + 1, "children_ids": [],
                "checks": {}, "rounds": {}, "mode": "", "worktree": "",
                "phase_mode": "FORWARD",
                "producer_models": [], "failure_reason": "",
                "macro_subdivision_used": False, "context_handoff": {},
                "session_usage": {},
            })
    return affected, updates


def _append_discard_history(unit, request: dict, steer: str, who: str,
                            rid: str, updates: dict) -> None:
    """discard 重规划：把人类指令追加进 inherit_context 干预历史。"""
    context = dict(unit.inherit_context or {})
    history = list(context.get("human_interventions") or [])
    history.append({"request_id": rid, "epoch": int(unit.epoch) + 1,
                    "instruction": steer or request.get("instruction", ""),
                    "who": str(who or "human")})
    context["human_interventions"] = history
    updates[unit.unit_id]["inherit_context"] = context


def _resume(store: TopicStore, topic: str, unit_id: str, *, request_id: str,
            expected_epoch: int, steer: str = "", who: str = "human") -> dict:
    rid = _safe_id(request_id)
    path = _resume_path(store, topic, unit_id, rid)
    if path.exists():
        journal = json.loads(path.read_text(encoding="utf-8"))
        if journal.get("fingerprint") != _resume_fingerprint(journal):
            raise QuadInterventionConflict("恢复日志指纹不匹配")
        return _finish_resume(store, topic, unit_id, journal)
    qs = QuadStore(store, topic)
    unit = qs.load(unit_id)
    request = _load_request(store, topic, unit_id, rid)
    steer = _check_resume_preconditions(
        unit, rid, expected_epoch, request, steer)
    discard = bool(request.get("discard"))
    affected, updates = _build_resume_affected(qs, request, rid, discard)
    if discard:
        _append_discard_history(unit, request, steer, who, rid, updates)
    journal = {
        "version": 1, "request_id": rid, "topic": topic, "unit_id": unit_id,
        "who": str(who or "human"), "steer": steer,
        "replan": bool(request.get("discard")), "status": "resuming",
        "affected": affected, "updates": updates, "created_at": now(),
    }
    journal["fingerprint"] = _resume_fingerprint(journal)
    _atomic_json(path, journal)
    return _finish_resume(store, topic, unit_id, journal)


def _governance_path(store: TopicStore, topic: str, unit_id: str,
                     request_id: str) -> Path:
    return _node_dir(store, topic, unit_id) / "governance" / f"{request_id}.json"


def submit_governance(store: TopicStore, topic: str, unit_id: str,
                      action: str, payload: dict | None = None, *,
                      request_id: str = "", who: str = "topic-manager") -> dict:
    """写入树外 Topic Manager 的安全点治理指令队列（幂等）。"""
    action = str(action or "").strip()
    if action not in GOVERNANCE_ACTIONS:
        raise QuadInterventionError(f"非法治理动作：{action!r}")
    qs = QuadStore(store, topic)
    unit = qs.load(unit_id)
    rid = _safe_id(request_id or uuid.uuid4().hex)
    payload = dict(payload or {})
    fingerprint = hashlib.sha256(
        json.dumps({"unit_id": unit_id, "action": action, "payload": payload},
                   ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    path = _governance_path(store, topic, unit_id, rid)
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("fingerprint") != fingerprint:
            raise QuadInterventionConflict(f"治理 request_id 已用于不同指令：{rid}")
        return existing
    request = {
        "version": 1, "request_id": rid, "topic": topic,
        "unit_id": unit_id, "action": action, "payload": payload,
        "who": str(who or "topic-manager"), "status": "pending",
        "fingerprint": fingerprint, "epoch": int(unit.epoch),
        "created_at": now(),
    }
    _atomic_json(path, request)
    qs.append_event(unit_id, {"event": "unit.governance.submitted",
                              "request_id": rid, "action": action,
                              "who": request["who"]})
    return request


def list_governance(store: TopicStore, topic: str,
                    status: str = "") -> list[dict]:
    qs = QuadStore(store, topic)
    rows: list[dict] = []
    for path in sorted(qs.root.glob("*/governance/*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏治理文件跳过，其余照列）
            continue
        if not isinstance(row, dict):
            continue
        if status and row.get("status") != status:
            continue
        rows.append(row)
    return rows


def _retire_children(qs: QuadStore, unit_id: str,
                     child_ids: list[str]) -> list[str]:
    """局部剪枝/合并：把指定直接子单元退役并从父 children_ids 移除。"""
    parent = qs.load(unit_id)
    retired: list[str] = []
    keep = list(parent.children_ids or [])
    for cid in child_ids:
        cid = str(cid or "").strip()
        if not cid or cid not in keep:
            continue
        try:
            child = qs.load(cid)
        except KeyError:
            keep.remove(cid)
            continue
        if child.phase not in {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
            continue
        qs.update(cid, expected_rev=child.rev,
                  control_state=ControlState.RETIRED.value,
                  schedule_state=ScheduleState.DONE.value,
                  blocked_by=[], active_attempt_id="", superseded_by=unit_id)
        qs.append_event(cid, {"event": "unit.governance.retired",
                              "superseded_by": unit_id})
        keep.remove(cid)
        retired.append(cid)
    if retired:
        fresh = qs.load(unit_id)
        qs.update(unit_id, expected_rev=fresh.rev, children_ids=keep)
    return retired



def _surgery_journal_path(store: TopicStore, topic: str, unit_id: str,
                          request_id: str) -> Path:
    # 不放 governance/ 目录：list_governance glob 会把 journal 当请求。
    return _node_dir(store, topic, unit_id) / "surgery" / f"{request_id}.json"


def _surgery_plan_rebalance(TS, parent, by_id: dict, payload: dict):
    children = [by_id[c] for c in (parent.children_ids or [])
                if c in by_id]
    plan = TS.rebalance(parent, children, payload.get("shares") or {})
    if not plan["ok"]:
        raise QuadInterventionError(
            "rebalance 计划不合法：" + "；".join(plan["problems"]))
    affected = [c for c in plan["changed"]]
    updates = {}
    for cid in affected:
        child = by_id[cid]
        spec = dict(child.spec or {})
        spec["budget_share"] = plan["shares"][cid]
        updates[cid] = {"spec": spec}
    result = {"shares": plan["shares"], "changed": plan["changed"],
              "total": plan["total"], "reserve": plan["reserve"]}
    return plan, updates, affected, result


def _surgery_plan_prune(TS, parent, uid: str, units: list,
                        by_id: dict, payload: dict):
    target = str(payload.get("target_unit") or
                 (payload.get("target_units") or [""])[0] or "")
    if parent.terminal:
        raise QuadInterventionError("父 Unit 已终态，prune 无意义")
    plan = TS.prune_plan(units, target,
                         reason=str(payload.get("reason") or
                                    payload.get("instruction") or ""))
    if not plan["ok"]:
        raise QuadInterventionError(
            "prune 计划不合法：" + "；".join(plan["problems"]))
    if plan["parent_id"] != uid:
        raise QuadInterventionError(
            f"prune 目标 {target} 的父级是 {plan['parent_id']}，"
            f"不是指令挂载的 {uid}；指令须挂在目标父级")
    affected = [x for x in plan["retire_ids"]
                if x not in plan["already_retired_ids"]]
    updates = {x: {"control_state": ControlState.RETIRED.value,
                   "schedule_state": ScheduleState.DONE.value,
                   "blocked_by": [], "active_attempt_id": "",
                   "superseded_by": uid} for x in affected}
    if target in (parent.children_ids or []):
        updates[uid] = {"children_ids": [
            c for c in parent.children_ids if c != target]}
        affected = [*affected, uid]
    result = {"retire_ids": plan["retire_ids"],
              "untouched_sibling_ids": plan["untouched_sibling_ids"],
              "preserved_completed_ids":
                  plan["preserved_completed_ids"]}
    return plan, updates, affected, result


def _surgery_plan_reparent(TS, parent, uid: str, by_id: dict,
                           payload: dict):
    target = str(payload.get("target_unit") or
                 (payload.get("target_units") or [""])[0] or "")
    new_parent = str(payload.get("new_parent_id") or "")
    plan = TS.reparent_plan(list(by_id.values()), target, new_parent,
                            share=payload.get("share"),
                            reason=str(payload.get("reason") or
                                       payload.get("instruction") or ""))
    if not plan["ok"]:
        raise QuadInterventionError(
            "reparent 计划不合法：" + "；".join(plan["problems"]))
    if plan["old_parent_id"] != uid:
        raise QuadInterventionError(
            f"reparent 目标 {target} 的父级是 {plan['old_parent_id']}，"
            f"不是指令挂载的 {uid}；指令须挂在目标现父级")
    target_unit = by_id[target]
    spec = dict(target_unit.spec or {})
    spec["budget_share"] = plan["share"]
    updates = {
        target: {"parent_id": new_parent, "spec": spec},
        uid: {"children_ids": [c for c in parent.children_ids
                               if c != target]},
        new_parent: {"children_ids": [
            *by_id[new_parent].children_ids, target]},
    }
    affected = [target, uid, new_parent]
    result = {"target_id": target, "old_parent_id": uid,
              "new_parent_id": new_parent, "share": plan["share"],
              "subtree_ids": plan["subtree_ids"]}
    return plan, updates, affected, result


def _merge_children_ids(by_id: dict, survivor: str,
                        adopted: list[str]) -> list[str]:
    """survivor 原 children 加上被收养且尚未在列的子单元。"""
    existing = list(by_id[survivor].children_ids)
    return [*existing, *[c for c in adopted if c not in existing]]


def _merge_depends_on(by_id: dict, survivor: str, absorbed: str) -> list[str]:
    """合并双方依赖：去掉指向被吸收者自身的边，去重排序。"""
    survivor_deps = {d for d in by_id[survivor].depends_on if d != absorbed}
    absorbed_deps = {d for d in by_id[absorbed].depends_on
                     if d not in (survivor, absorbed)}
    return sorted(survivor_deps | absorbed_deps)


def _merge_redirect_updates(by_id: dict, plan: dict, survivor: str,
                             absorbed: str):
    """收养子单元改挂 survivor；依赖者把 absorbed 引用重定向为 survivor。"""
    updates: dict = {}
    affected: list[str] = []
    for cid in plan["adopted_child_ids"]:
        updates[cid] = {"parent_id": survivor}
        affected.append(cid)
    for dep in plan["redirect_dependent_ids"]:
        updates[dep] = {"depends_on": [
            survivor if d == absorbed else d
            for d in by_id[dep].depends_on]}
        affected.append(dep)
    return updates, affected


def _surgery_plan_merge(TS, parent, uid: str, units: list, by_id: dict,
                        payload: dict):
    merge_units = [str(x) for x in (payload.get("merge_units") or [])]
    survivor = str(payload.get("survivor_id") or
                   (merge_units[0] if merge_units else ""))
    absorbed = str(payload.get("absorbed_id") or
                   (merge_units[1] if len(merge_units) > 1 else ""))
    plan = TS.merge_plan(units, survivor, absorbed,
                         share=payload.get("share"),
                         reason=str(payload.get("reason") or
                                    payload.get("instruction") or ""))
    if not plan["ok"]:
        raise QuadInterventionError(
            "merge 计划不合法：" + "；".join(plan["problems"]))
    if plan["parent_id"] != uid:
        raise QuadInterventionError(
            f"merge 双方父级是 {plan['parent_id']}，不是指令挂载的 "
            f"{uid}；指令须挂在共同父级")
    updates = {
        survivor: {
            "spec": plan["merged_spec"],
            "children_ids": _merge_children_ids(
                by_id, survivor, plan["adopted_child_ids"]),
            "depends_on": _merge_depends_on(by_id, survivor, absorbed),
        },
        absorbed: {"control_state": ControlState.RETIRED.value,
                   "schedule_state": ScheduleState.DONE.value,
                   "blocked_by": [], "active_attempt_id": "",
                   "superseded_by": survivor, "children_ids": []},
        uid: {"children_ids": [c for c in parent.children_ids
                               if c != absorbed]},
    }
    affected = [survivor, absorbed, uid]
    redirect_updates, redirect_affected = _merge_redirect_updates(
        by_id, plan, survivor, absorbed)
    updates.update(redirect_updates)
    affected.extend(redirect_affected)
    result = {"survivor_id": survivor, "absorbed_id": absorbed,
              "share": plan["share"],
              "adopted_child_ids": plan["adopted_child_ids"],
              "redirect_dependent_ids": plan["redirect_dependent_ids"]}
    return plan, updates, affected, result


def _surgery_plan(TS, action: str, parent, uid: str, units: list,
                  by_id: dict, payload: dict):
    if action == "rebalance_shares":
        return _surgery_plan_rebalance(TS, parent, by_id, payload)
    if action == "prune_subtree":
        return _surgery_plan_prune(TS, parent, uid, units, by_id, payload)
    if action == "reparent_subtree":
        return _surgery_plan_reparent(TS, parent, uid, by_id, payload)
    if action == "merge_siblings":
        return _surgery_plan_merge(TS, parent, uid, units, by_id, payload)
    raise QuadInterventionError(f"非法手术动作：{action!r}")  # pragma: no cover


def _surgery_commit_locked(qs, affected: list, updates: dict,
                          expected_revs: dict, expected_epochs: dict) -> None:
    with qs._locked():
        pending = []
        for x in affected:
            rec = qs.load(x)
            fields = updates[x]
            if all(getattr(rec, k, None) == v for k, v in fields.items()):
                continue  # 已达目标状态（重放/崩溃恢复），幂等跳过
            if x in expected_revs and (
                    rec.rev != int(expected_revs[x])
                    or int(rec.epoch) != int(expected_epochs.get(x, rec.epoch))):
                raise QuadInterventionConflict(
                    f"手术 CAS 冲突：{x} expected rev={expected_revs[x]}/"
                    f"epoch={expected_epochs.get(x)} actual={rec.rev}/{rec.epoch}")
            pending.append((rec, fields))
        for rec, fields in pending:
            d = rec.to_dict()
            d.update(fields)
            d["rev"] = rec.rev + 1
            qs._write(type(rec).from_dict(d))


def _load_surgery_journal(journal_path: Path) -> dict:
    """读取手术 journal；文件损坏/缺失时按空 journal 走新建流程。"""
    if not journal_path.is_file():
        return {}
    try:
        return json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（坏 journal 按新建重算计划）
        return {}


def _check_surgery_epoch(parent, request: dict, journal: dict,
                         uid: str) -> None:
    """非 prepared 的新手术请求必须携带当前 epoch，否则要求重新提议。"""
    if int(request.get("epoch") or 0) != int(parent.epoch) \
            and journal.get("status") != "prepared":
        raise QuadInterventionConflict(
            f"手术 epoch 已过期：{uid} request epoch={request.get('epoch')} "
            f"actual={parent.epoch}；按当前树重新提议")


def _ensure_prepared_surgery_journal(journal_path: Path, journal: dict,
                                     *, rid: str, action: str, uid: str,
                                     by_id: dict, affected: list,
                                     plan: dict) -> dict:
    """首次执行落 prepared journal（含 rev/epoch 期望）；已 prepared 则保留。"""
    if journal.get("status") == "prepared":
        return journal
    journal = {
        "version": 1, "request_id": rid, "action": action,
        "unit_id": uid, "status": "prepared",
        "expected_revs": {x: by_id[x].rev for x in affected},
        "expected_epochs": {x: int(by_id[x].epoch) for x in affected},
        "plan": {k: v for k, v in plan.items() if k != "problems"},
        "created_at": now(),
    }
    _atomic_json(journal_path, journal)
    return journal


def _emit_surgery_events(qs: QuadStore, uid: str, action: str, rid: str,
                         result: dict, affected: list, who) -> None:
    """手术提交后向挂载点与各受影响 Unit 发事件。"""
    qs.append_event(uid, {"event": f"unit.surgery.{action}",
                          "request_id": rid, "result": result,
                          "who": who})
    for x in affected:
        if x == uid:
            continue
        qs.append_event(x, {"event": f"unit.surgery.{action}",
                            "request_id": rid, "parent_id": uid})


def _apply_surgery(store: TopicStore, topic: str, request: dict) -> dict:
    """执行 rebalance_shares / prune_subtree（journal + epoch/rev CAS）。

    纯函数先算计划（tree_surgery），ok 才在单个 store 锁内校验
    expected rev/epoch 并写入全部受影响 Unit；journal 先落盘
    （prepared），写完标 done。同 request_id 重放幂等：已达目标
    状态的 Unit 跳过，CAS 不符且未达目标状态则冲突失败，不部分
    静默。prune 只退役目标子树并从父 children_ids 摘除，兄弟与
    子树外已完成产物不动；依赖者阻断在计划层报错。
    """
    from agent_stack.flow import tree_surgery as TS

    qs = QuadStore(store, topic)
    rid = str(request.get("request_id") or "")
    uid = str(request.get("unit_id") or "")
    action = str(request.get("action") or "")
    payload = request.get("payload") or {}
    journal_path = _surgery_journal_path(store, topic, uid, rid)
    journal = _load_surgery_journal(journal_path)
    if journal.get("status") == "done":
        return {"request_id": rid, "action": action, "status": "applied",
                "result": journal.get("result") or {}, "cached": True}

    parent = qs.load(uid)
    _check_surgery_epoch(parent, request, journal, uid)
    units = qs.list()
    by_id = {u.unit_id: u for u in units}
    plan, updates, affected, result = _surgery_plan(
        TS, action, parent, uid, units, by_id, payload)

    journal = _ensure_prepared_surgery_journal(
        journal_path, journal, rid=rid, action=action, uid=uid,
        by_id=by_id, affected=affected, plan=plan)
    expected_revs = journal.get("expected_revs") or {}
    expected_epochs = journal.get("expected_epochs") or {}
    _surgery_commit_locked(qs, affected, updates,
                          expected_revs, expected_epochs)
    journal.update({"status": "done", "result": result,
                    "completed_at": now()})
    _atomic_json(journal_path, journal)
    _emit_surgery_events(qs, uid, action, rid, result, affected,
                         request.get("who"))
    return {"request_id": rid, "action": action, "status": "applied",
            "result": result}

def _gov_write_applied(path, request: dict, result=None) -> None:
    row = {**request, "status": "applied", "applied_at": now()}
    if result is not None:
        row["result"] = result
    _atomic_json(path, row)


def _gov_handle_surgery(store: TopicStore, topic: str, request: dict,
                        path, uid: str, action: str) -> dict:
    out = _apply_surgery(store, topic, request)
    _gov_write_applied(path, request, out.get("result") or {})
    return out


def _gov_handle_inject(qs: QuadStore, uid: str, rid, payload: dict,
                       request: dict, path) -> dict:
    unit = qs.load(uid)
    context = dict(unit.inherit_context or {})
    directives = list(context.get("governance_directives") or [])
    directives.append({
        "request_id": rid, "who": request.get("who"),
        "instruction": str(payload.get("instruction") or "")[:2000],
        "at": now()})
    context["governance_directives"] = directives[-20:]
    qs.update(uid, expected_rev=unit.rev, inherit_context=context)
    qs.append_event(uid, {"event": "unit.governance.injected",
                          "request_id": rid})
    _gov_write_applied(path, request)
    return {"request_id": rid, "action": "inject_directive",
            "status": "applied"}


def _gov_handle_arbitrate(qs: QuadStore, uid: str, rid, payload: dict,
                          request: dict, path, action: str) -> dict:
    from agent_stack.flow import quad_contracts as QC
    parent_id = str(payload.get("parent_id") or uid)
    cr_id = str(payload.get("cr_id") or "")
    saved = QC.resolve_contract_cr(
        qs, parent_id, cr_id,
        approve=bool(payload.get("approve", True)),
        reason=str(payload.get("instruction") or "Topic Manager 拍板"),
        actor=str(request.get("who") or "topic-manager"))
    _gov_write_applied(path, request,
                       {"new_version": saved.get("new_version")})
    return {"request_id": rid, "action": action, "status": "applied"}


def _gov_build_instruction(action: str, payload: dict, qs: QuadStore,
                           uid: str) -> str:
    instruction = str(payload.get("instruction") or "").strip()
    if action == "force_split":
        split = payload.get("split")
        if split:
            instruction += ("\n强制拆分粒度：" +
                            json.dumps(split, ensure_ascii=False)[:800])
    if action == "force_merge":
        merge_units = [str(x) for x in (payload.get("merge_units") or [])]
        if merge_units:
            retired = _retire_children(qs, uid, merge_units)
            instruction += f"\n强制合并（已退役子单元：{retired}），重新规划父级整合。"
    if action == "prune_and_replan":
        prune = [str(x) for x in (payload.get("target_units") or [])]
        if prune:
            retired = _retire_children(qs, uid, prune)
            instruction += f"\n局部剪枝（已退役子单元：{retired}）。"
    if not instruction:
        instruction = "Topic Manager 要求重规划并修正当前失败。"
    return instruction


def _gov_handle_replan(store: TopicStore, topic: str, qs: QuadStore,
                       uid: str, rid, action: str, request: dict, path,
                       instruction: str) -> dict | None:
    unit = qs.load(uid)
    who = str(request.get("who") or "topic-manager")
    if request.get("status") == "pausing":
        if (unit.control_state == ControlState.PAUSED.value
                and unit.pause_id == rid):
            _resume(store, topic, uid, request_id=rid,
                    expected_epoch=int(unit.epoch), steer=instruction,
                    who=who)
            _gov_write_applied(path, request)
            return {"request_id": rid, "action": action, "status": "applied"}
        return None
    # pending：安全点暂停（discard=True 带 instruction）；无活跃会话时
    # 立即 pause → resume 触发重规划，有活跃会话时下一拍再收口。
    status_row = _request_pause(
        store, topic, uid, instruction=instruction,
        request_id=rid, who=who)
    fresh = qs.load(uid)
    if (fresh.control_state == ControlState.PAUSED.value
            and fresh.pause_id == rid):
        _resume(store, topic, uid, request_id=rid,
                expected_epoch=int(fresh.epoch), steer=instruction,
                who=who)
        _gov_write_applied(path, request)
        return {"request_id": rid, "action": action, "status": "applied"}
    _atomic_json(path, {**request, "status": "pausing",
                        "pause_state": status_row.get("control_state")})
    return {"request_id": rid, "action": action, "status": "pausing"}


def apply_pending_governance(store: TopicStore, topic: str) -> list[dict]:
    """在安全点执行 Topic Manager 的治理指令（由 flow step 调用）。"""
    qs = QuadStore(store, topic)
    results: list[dict] = []
    with qs.intervention_control_locked():
        for request in list_governance(store, topic):
            if request.get("status") not in {"pending", "pausing"}:
                continue
            rid = request.get("request_id")
            uid = request.get("unit_id")
            action = request.get("action")
            path = _governance_path(store, topic, uid, rid)
            payload = request.get("payload") or {}
            try:
                if action in {"rebalance_shares", "prune_subtree",
                              "reparent_subtree", "merge_siblings"}:
                    results.append(_gov_handle_surgery(
                        store, topic, request, path, uid, action))
                    continue
                if action == "inject_directive":
                    results.append(_gov_handle_inject(
                        qs, uid, rid, payload, request, path))
                    continue
                if action == "arbitrate_contract":
                    results.append(_gov_handle_arbitrate(
                        qs, uid, rid, payload, request, path, action))
                    continue
                instruction = _gov_build_instruction(action, payload, qs, uid)
                row = _gov_handle_replan(store, topic, qs, uid, rid, action,
                                         request, path, instruction)
                if row is not None:
                    results.append(row)
            except Exception as exc:  # noqa: BLE001（治理指令失败留痕，不阻断 flow 推进）
                _atomic_json(path, {**request, "status": "failed",
                                    "error": f"{type(exc).__name__}: {exc}"[:300],
                                    "failed_at": now()})
                results.append({"request_id": rid, "action": action,
                                "status": "failed", "error": str(exc)[:240]})
    return results


def status(store: TopicStore, topic: str, unit_id: str) -> dict:
    qs = QuadStore(store, topic)
    unit = qs.load(unit_id)
    request = (_load_request(store, topic, unit_id, unit.pause_id)
               if unit.pause_id else {})
    affected = list(request.get("affected_unit_ids") or [unit_id])
    return {
        "ok": True, "topic": topic, "unit_id": unit_id,
        "request_id": unit.pause_id, "phase": unit.phase,
        "control_state": unit.control_state, "epoch": unit.epoch,
        "replan_pending": unit.replan_pending,
        "active_attempt_id": unit.active_attempt_id,
        "discard": bool(request.get("discard")),
        "affected_unit_ids": affected,
        "archive_path": str(_node_dir(store, topic, unit_id) / "interventions"
                            / unit.pause_id / "archive" / unit_id)
                        if unit.pause_id and request.get("discard") else "",
    }
