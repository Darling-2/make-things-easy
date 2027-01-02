"""Quad 失败升级：审计记录、受控重开与崩溃恢复。"""

from __future__ import annotations

import re

from agent_stack.contracts.unit import ControlState, QuadPhase, ScheduleState
from agent_stack.core.velocity_control import (
    adaptive_step_extension,
    score_leverage_and_route,
)
from agent_stack.flow.quad_unit_archive import _archive_unit, _clean_live
from agent_stack.flow import quad_governance_queue as QG
from agent_stack.store.quad import QuadStore, _json_fingerprint
from agent_stack.store.topic import TopicPhase, TopicStore, now

_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_DECISIONS = {"reopen", "keep_failed"}


class QuadEscalationError(RuntimeError):
    pass


class QuadEscalationConflict(QuadEscalationError):
    pass


def _safe_id(value: str, label: str = "request_id") -> str:
    out = str(value or "").strip()
    if not _ID.fullmatch(out):
        raise QuadEscalationError(f"{label} 非法：{value!r}")
    return out


_fingerprint = _json_fingerprint


def _reasons(verdict: dict) -> list[str]:
    return [str(x)[:500] for x in (verdict.get("reasons") or [])[:6]]


def velocity_escalation_context(samples, *, stage: str = "same_error_diag",
                                node_signals: dict | None = None, **kwargs):
    """Build a persisted velocity-halt context, or None while slope stays positive."""
    decision = adaptive_step_extension(samples, **kwargs)
    if decision.get("action") != "halt_and_escalate":
        return None
    routing_signals = {
        "blocked": True,
        "zero_gain_streak": decision.get("zero_gain_streak"),
        "repeated_fingerprints": decision.get("repeated_fingerprints"),
        "repeated_invalid_calls": decision.get("repeated_invalid_calls"),
        "same_error_streak": decision.get("zero_gain_streak"),
    }
    if isinstance(node_signals, dict):
        routing_signals.update(node_signals)
    routing = score_leverage_and_route(routing_signals)
    return {
        "halt": True,
        "stage": str(stage or "same_error_diag"),
        "action": decision.get("action"),
        "reason": decision.get("reason"),
        "route": routing.get("route"),
        "priority_score": routing.get("priority_score"),
        "leverage_score": routing.get("leverage_score"),
        "uncertainty_score": routing.get("uncertainty_score"),
        "zero_gain_streak": decision.get("zero_gain_streak"),
        "repeated_fingerprints": decision.get("repeated_fingerprints"),
        "repeated_invalid_calls": decision.get("repeated_invalid_calls"),
    }


def task_velocity_samples(row: dict) -> list[dict]:
    """Build objective progress samples from one task run's attempt/verify trail."""
    row = row if isinstance(row, dict) else {}
    fingerprints = [str(x) for x in (row.get("attempt_fingerprints") or [])
                    if str(x)]
    if not fingerprints:
        error = str(row.get("verify") or row.get("error") or "").strip()
        if error:
            fingerprints = [f"error:{error[:80]}"]
    samples = [{
        "passed_checks_delta": 0, "error_reduction": 0,
        "artifacts_delta": 0, "failure_fingerprints": [fp],
    } for fp in fingerprints]
    if str(row.get("status") or "") == "completed":
        samples.append({
            "passed_checks_delta": 1, "error_reduction": 1,
            "artifacts_delta": 1, "failure_fingerprints": [],
        })
    return samples


def task_velocity_context(row: dict, *, stage: str = "same_error_diag",
                          node_signals: dict | None = None, **kwargs):
    """Persist a velocity-halt context for one task row, or None while moving."""
    return velocity_escalation_context(
        task_velocity_samples(row), stage=stage,
        node_signals=node_signals, **kwargs)


def unit_velocity_context(task_runs: dict, *, stage: str = "same_error_diag",
                          node_signals: dict | None = None) -> dict | None:
    """Return the first velocity-halt context across a unit's task runs."""
    rows = (task_runs or {}).get("tasks") if isinstance(task_runs, dict) else {}
    for row in (rows or {}).values():
        context = task_velocity_context(row, stage=stage,
                                        node_signals=node_signals)
        if context:
            return context
    return None


def fail(ctx, unit, *, cause: str, label: str = "", reason: str,
         verdict: dict | None = None, source_ids: list[str] | None = None,
         resume_phase: str = "", velocity: dict | None = None) -> tuple:
    with ctx.store.escalation_control_locked():
        return _fail(ctx, unit, cause=cause, label=label, reason=reason,
                     verdict=verdict, source_ids=source_ids,
                     resume_phase=resume_phase, velocity=velocity)


def _fail_infra_guard(verdict: dict) -> None:
    if verdict.get("infra") or str(verdict.get("verdict") or "").lower() == "error":
        raise QuadEscalationError("基础设施错误不能生成产品失败升级")


def _fail_phase_from_fresh(ctx, fresh, *, cause: str, label: str,
                           resume_phase: str) -> str:
    if fresh.phase == QuadPhase.FAILED.value:
        candidates = [x for x in ctx.store.list_escalations(fresh.unit_id)
                      if x.get("status") == "open" and x.get("cause") == cause
                      and x.get("gate") == str(label or "")]
        if len(candidates) != 1:
            raise QuadEscalationConflict("Unit 已失败且升级记录不匹配")
        return str(candidates[0].get("failed_from_phase") or "")
    return str(resume_phase or fresh.phase)


def _validate_fail_phase(failed_from: str) -> None:
    if failed_from not in {x.value for x in QuadPhase} - {
            QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}:
        raise QuadEscalationError(f"升级恢复阶段非法：{failed_from}")


def _build_fail_payload(ctx, fresh, *, cause: str, label: str, reason: str,
                        verdict: dict, source_ids: list[str] | None,
                        failed_from: str, velocity: dict | None = None) -> dict:
    rounds = dict(fresh.rounds or {})
    payload = {
        "version": 1,
        "topic_id": ctx.topic,
        "unit_id": fresh.unit_id,
        "cause": str(cause),
        "gate": str(label or ""),
        "failed_from_phase": failed_from,
        "round": int(rounds.get(label) or 0),
        "limit": int(ctx.max_check_rounds),
        "epoch": int(fresh.epoch),
        "reason": str(reason)[:500],
        "reasons": _reasons(verdict),
        "defects": list(verdict.get("issues") or [])[:12],
        "verdict": verdict,
        "source_unit_ids": sorted({str(x) for x in (source_ids or [])}),
    }
    if velocity:
        payload["velocity"] = velocity
    return payload


def _collect_check_evidence(ctx, fresh, label: str) -> list[str]:
    evidence: list[str] = []
    if label:
        rel = f"nodes/{fresh.unit_id}/checks/{label}.json"
        if (ctx.topics.dir(ctx.topic) / rel).is_file():
            evidence.append(rel)
    return evidence


def _build_fail_record(payload: dict, esc_id: str, fingerprint: str, fresh,
                        evidence: list[str]) -> dict:
    return {
        **payload,
        "escalation_id": esc_id,
        "fingerprint": fingerprint,
        "status": "open",
        "applied": False,
        "revision": 0,
        "unit_rev": fresh.rev if fresh.phase == QuadPhase.FAILED.value else fresh.rev + 1,
        "created_at": now(),
        "evidence": evidence,
    }


def _route_fail_review(ctx, fresh, *, esc_id: str, cause: str, label: str,
                       failed_from: str, reason: str) -> None:
    # 失败升级直接路由给树外 Topic Manager（无人值守自动治理闭环）。
    try:
        QG.request_review(
            ctx.topics, ctx.topic, fresh.unit_id, kind="escalation",
            ticket={"escalation_id": esc_id, "cause": cause, "gate": label,
                    "failed_from_phase": failed_from},
            reason=str(reason or "")[:500],
            request_id=f"escalation-{esc_id}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（路由失败不破坏升级记录本身）
        ctx.store.append_event(fresh.unit_id, {
            "event": "unit.manager.routed_failed",
            "escalation_id": esc_id,
            "why": f"{type(exc).__name__}: {exc}"[:240]})


def _fail(ctx, unit, *, cause: str, label: str = "", reason: str,
          verdict: dict | None = None, source_ids: list[str] | None = None,
          resume_phase: str = "", velocity: dict | None = None) -> tuple:
    verdict = verdict if isinstance(verdict, dict) else {}
    _fail_infra_guard(verdict)
    fresh = ctx.store.load(unit.unit_id)
    failed_from = _fail_phase_from_fresh(
        ctx, fresh, cause=cause, label=label, resume_phase=resume_phase)
    _validate_fail_phase(failed_from)
    payload = _build_fail_payload(
        ctx, fresh, cause=cause, label=label, reason=reason, verdict=verdict,
        source_ids=source_ids, failed_from=failed_from, velocity=velocity)
    fingerprint = _fingerprint(payload)
    esc_id = "esc-" + fingerprint[:24]
    evidence = _collect_check_evidence(ctx, fresh, label)
    record = _build_fail_record(payload, esc_id, fingerprint, fresh, evidence)
    expected_rev = fresh.rev - 1 if fresh.phase == QuadPhase.FAILED.value else fresh.rev
    failed, saved = ctx.store.fail_with_escalation(
        fresh.unit_id, record, expected_rev=expected_rev)
    ctx.store.append_event(fresh.unit_id, {
        "event": "unit.escalated", "escalation_id": esc_id,
        "cause": cause, "gate": label, "failed_from_phase": failed_from,
    })
    if velocity:
        ctx.store.append_event(fresh.unit_id, {
            "event": "unit.escalation.velocity_halt",
            "escalation_id": esc_id,
            "route": velocity.get("route"),
            "priority_score": velocity.get("priority_score"),
            "leverage_score": velocity.get("leverage_score"),
            "uncertainty_score": velocity.get("uncertainty_score"),
            "reason": velocity.get("reason"),
            "zero_gain_streak": velocity.get("zero_gain_streak"),
        })
    _route_fail_review(
        ctx, fresh, esc_id=esc_id, cause=cause, label=label,
        failed_from=failed_from, reason=reason)
    return failed, saved


def exhausted(ctx, unit, *, label: str, reason: str,
              verdict: dict | None = None, resume_phase: str = "",
              velocity: dict | None = None) -> tuple:
    fresh = ctx.store.load(unit.unit_id)
    current = int((fresh.rounds or {}).get(label) or 0)
    if current < int(ctx.max_check_rounds):
        raise QuadEscalationError(
            f"{label} 尚未耗尽轮数：{current}/{ctx.max_check_rounds}")
    cause = ("aggregation_rounds_exhausted" if label == "aggregation"
             else "check_rounds_exhausted")
    return fail(ctx, fresh, cause=cause, label=label, reason=reason,
                verdict=verdict, resume_phase=resume_phase, velocity=velocity)


def list_topic(store: TopicStore, topic: str) -> dict:
    topic_row = store.load(topic)
    if topic_row.engine_version != "quad_step_v1":
        raise QuadEscalationError(f"不是 Quad Topic：{topic}")
    qs = QuadStore(store, topic)
    rows = []
    for unit in qs.list():
        for record in qs.list_escalations(unit.unit_id):
            rows.append({**record, "unit_id": unit.unit_id,
                         "unit_phase": unit.phase, "unit_rev": unit.rev,
                         "epoch": unit.epoch,
                         "failed_unit_rev": record.get("unit_rev"),
                         "failed_epoch": record.get("epoch")})
    rows.sort(key=lambda x: (x.get("created_at") or "", x["unit_id"],
                             x.get("escalation_id") or ""))
    return {"ok": True, "topic": topic, "escalations": rows}


def _open_record(qs: QuadStore, unit_id: str, required_id: str = "") -> dict:
    rows = [x for x in qs.list_escalations(unit_id) if x.get("status") == "open"]
    if required_id:
        rows = [x for x in rows if x.get("escalation_id") == required_id]
    if len(rows) != 1:
        raise QuadEscalationConflict(
            f"Unit 必须恰有一条未决议升级：{unit_id} count={len(rows)}")
    return rows[0]


def _affected_units(qs: QuadStore, target: str) -> list[str]:
    units = qs.list()
    by_id = {u.unit_id: u for u in units}
    affected = {target}
    changed = True
    while changed:
        changed = False
        parents = {by_id[x].parent_id for x in affected if x in by_id}
        for unit in units:
            if (unit.unit_id in affected or unit.phase != QuadPhase.FAILED.value
                    or unit.control_state == ControlState.RETIRED.value):
                continue
            if (unit.parent_id in affected or unit.unit_id in parents
                    or affected.intersection(unit.depends_on)):
                affected.add(unit.unit_id)
                changed = True
    return sorted(affected, key=lambda x: (by_id[x].created_seq, x))


def _request_fingerprint(topic: str, unit_id: str, escalation_id: str,
                         decision: str, expected_rev: int, expected_epoch: int,
                         reason: str, evidence: list[str]) -> str:
    return _fingerprint({
        "topic": topic, "unit_id": unit_id, "escalation_id": escalation_id,
        "decision": decision, "expected_rev": int(expected_rev),
        "expected_epoch": int(expected_epoch), "reason": reason,
        "evidence": evidence,
    })


def _existing_resolution(qs: QuadStore, unit_id: str, escalation_id: str,
                         request_id: str) -> dict:
    for row in qs.list_resolutions(unit_id, escalation_id):
        if row.get("request_id") == request_id:
            return row
    return {}


def _validate_request(decision: str, reason: str, evidence: list[str],
                      who: str) -> tuple[str, str, list[str], str]:
    decision = str(decision or "").strip()
    if decision not in _DECISIONS:
        raise QuadEscalationError("决议只能是 reopen 或 keep_failed")
    reason = str(reason or "").strip()
    if not reason:
        raise QuadEscalationError("升级决议必须填写理由")
    if len(reason) > 500:
        raise QuadEscalationError("升级决议理由过长")
    if not isinstance(evidence, list) or any(
            not isinstance(x, str) or not x.strip() or len(x) > 500 for x in evidence):
        raise QuadEscalationError("证据必须是非空字符串列表")
    evidence = [x.strip() for x in evidence[:8]]
    if decision == "reopen" and not evidence:
        raise QuadEscalationError("重开必须提供可核对证据")
    who = str(who or "").strip()
    if not who or len(who) > 80:
        raise QuadEscalationError("决议必须记录合法操作者")
    return decision, reason, evidence, who


def _view(store: TopicStore, topic: str, unit_id: str, escalation_id: str,
          resolution: dict) -> dict:
    unit = QuadStore(store, topic).load(unit_id)
    return {
        "ok": True, "topic": topic, "unit_id": unit_id,
        "escalation_id": escalation_id, "request_id": resolution["request_id"],
        "decision": resolution["decision"], "status": resolution["status"],
        "phase": unit.phase, "epoch": unit.epoch,
        "affected_unit_ids": [x["unit_id"] for x in resolution.get("affected") or []],
    }


def _validate_linked_identity(topic: str, unit_id: str, escalation_id: str,
                               resolution: dict) -> tuple[list[dict], dict]:
    affected = list(resolution.get("affected") or [])
    if not affected:
        raise QuadEscalationConflict("升级决议缺少受影响 Unit")
    if (resolution.get("topic") != topic or resolution.get("unit_id") != unit_id
            or resolution.get("escalation_id") != escalation_id):
        raise QuadEscalationConflict("升级决议归属不匹配")
    targets = [x for x in affected if x.get("unit_id") == unit_id
               and x.get("escalation_id") == escalation_id]
    if len(targets) != 1:
        raise QuadEscalationConflict("升级决议缺少目标 Unit")
    return affected, targets[0]


def _validate_linked_fingerprints(topic: str, unit_id: str, escalation_id: str,
                                   resolution: dict, affected: list[dict],
                                   target: dict) -> None:
    expected = _request_fingerprint(
        topic, unit_id, escalation_id, resolution.get("decision"),
        target.get("expected_rev"), target.get("expected_epoch"),
        resolution.get("reason"), resolution.get("evidence"))
    if resolution.get("fingerprint") != expected:
        raise QuadEscalationConflict("升级决议指纹不匹配")
    if resolution.get("affected_fingerprint") != _fingerprint({"affected": affected}):
        raise QuadEscalationConflict("升级决议受影响集合指纹不匹配")


def _validate_linked_item(qs: QuadStore, item: dict, resolution: dict,
                           seen: set[str]) -> None:
    uid = _safe_id(item.get("unit_id"), "unit_id")
    esc_id = _safe_id(item.get("escalation_id"), "escalation_id")
    if uid in seen:
        raise QuadEscalationConflict(f"升级决议重复 Unit：{uid}")
    seen.add(uid)
    record = qs.load_escalation(uid, esc_id)
    if (int(record.get("unit_rev") or 0) != int(item["expected_rev"])
            or int(record.get("epoch") or 0) != int(item["expected_epoch"])
            or record.get("failed_from_phase") != item["resume_phase"]):
        raise QuadEscalationConflict(f"升级决议与审计记录不一致：{uid}/{esc_id}")
    if record.get("status") == "reopened":
        if record.get("resolution_request_id") != resolution.get("request_id"):
            raise QuadEscalationConflict(f"升级记录已由其他决议重开：{uid}/{esc_id}")
    elif record.get("status") == "kept_failed":
        if (resolution.get("decision") != "keep_failed"
                or record.get("resolution_request_id") != resolution.get("request_id")):
            raise QuadEscalationConflict(f"升级记录已保留失败：{uid}/{esc_id}")
    elif record.get("status") != "open":
        raise QuadEscalationConflict(f"升级记录已决议：{uid}/{esc_id}")


def _validate_reopen_completeness(qs: QuadStore, unit_id: str, decision: str,
                                  seen: set[str]) -> None:
    if decision != "reopen":
        return
    missing_failed = set(_affected_units(qs, unit_id)) - seen
    if missing_failed:
        raise QuadEscalationConflict(
            f"升级决议遗漏相连失败 Unit：{sorted(missing_failed)[:6]}")


def _validate_linked_resolution(qs: QuadStore, topic: str, unit_id: str,
                                escalation_id: str, resolution: dict) -> list[dict]:
    affected, target = _validate_linked_identity(
        topic, unit_id, escalation_id, resolution)
    _validate_linked_fingerprints(
        topic, unit_id, escalation_id, resolution, affected, target)
    seen: set[str] = set()
    for item in affected:
        _validate_linked_item(qs, item, resolution, seen)
    _validate_reopen_completeness(
        qs, unit_id, resolution.get("decision"), seen)
    return affected


def _apply_keep_failed(store: TopicStore, topic: str, unit_id: str,
                       escalation_id: str, resolution: dict) -> dict:
    qs = QuadStore(store, topic)
    _validate_linked_resolution(qs, topic, unit_id, escalation_id, resolution)
    record = qs.load_escalation(unit_id, escalation_id)
    if record.get("status") == "open":
        qs.save_escalation(unit_id, {
            **record, "status": "kept_failed",
            "resolution_request_id": resolution["request_id"],
            "resolved_at": now(), "resolved_by": resolution["who"],
        }, expected_revision=int(record.get("revision") or 0))
    elif record.get("status") != "kept_failed":
        raise QuadEscalationConflict("升级记录不能保留失败")
    resolution = qs.save_resolution(unit_id, escalation_id, {
        **resolution, "status": "kept_failed", "applied_at": now(),
    }, expected_revision=int(resolution.get("revision") or 0))
    qs.append_event(unit_id, {"event": "unit.escalation.kept_failed",
                              "escalation_id": escalation_id,
                              "request_id": resolution["request_id"],
                              "who": resolution["who"], "reason": resolution["reason"]})
    return _view(store, topic, unit_id, escalation_id, resolution)


def _archive_idle_failed_units(store: TopicStore, topic: str, qs: QuadStore,
                               affected: list[dict], resolution: dict) -> None:
    """CAS 命中的空闲失败 Unit 先归档（reopen 前保留现场）。"""
    for item in affected:
        current = qs.load(item["unit_id"])
        if current.rev != int(item["expected_rev"]):
            continue
        if current.phase != QuadPhase.FAILED.value or current.active_attempt_id:
            raise QuadEscalationConflict(
                f"Unit 已不是空闲失败态：{item['unit_id']}")
        _archive_unit(store, topic, item["unit_id"], {
            "request_id": resolution["request_id"],
            "unit_id": item["unit_id"], "escalation_id": item["escalation_id"],
            "decision": "reopen", "reason": resolution["reason"],
            "evidence": resolution["evidence"], "who": resolution["who"],
            "created_at": resolution["created_at"],
            "affected_unit_ids": [x["unit_id"] for x in affected],
        })


def _build_reopen_updates(qs: QuadStore, affected: list[dict]):
    """构造 reopen 期望 rev/epoch/阶段与每 Unit 重置字段。"""
    expected = {x["unit_id"]: int(x["expected_rev"]) for x in affected}
    epochs = {x["unit_id"]: int(x["expected_epoch"]) for x in affected}
    phases = {x["unit_id"]: x["resume_phase"] for x in affected}
    updates = {}
    for item in affected:
        uid = item["unit_id"]
        reset_plan = item["resume_phase"] in {
            QuadPhase.INIT.value, QuadPhase.MICRO_PLANNING.value}
        current = qs.load(uid)
        updates[uid] = {
            "epoch": int(item["expected_epoch"]) + 1,
            "schedule_state": ScheduleState.READY.value,
            "blocked_by": [], "checks": {}, "rounds": {},
            "worktree": "" if reset_plan else current.worktree,
            "producer_models": ([] if reset_plan else current.producer_models),
            "failure_reason": "", "active_attempt_id": "",
            "pause_id": "", "replan_pending": False, "context_handoff": {},
            "session_usage": {}, "infra_streak": 0, "last_infra_at": "",
            "control_state": ControlState.RUNNING.value,
            # 回到 INIT/MICRO_PLANNING 是一次全新规划：清掉旧 mode 与
            # “已拆过”标记，否则上一轮的 EXECUTING 状态会挡住这一轮细分。
            "mode": "" if reset_plan else current.mode,
            "macro_subdivision_used": (False if reset_plan
                                       else current.macro_subdivision_used),
        }
    return expected, epochs, phases, updates


def _post_reopen_cleanup(store: TopicStore, topic: str, qs: QuadStore,
                         affected: list[dict], reopened: dict,
                         resolution: dict) -> None:
    """新规划起点清 live 残留，并把仍 open 的升级记录置为 reopened。"""
    for item in affected:
        uid = item["unit_id"]
        if (reopened[uid].rev == int(item["expected_rev"]) + 1
                and item["resume_phase"] in {
                    QuadPhase.INIT.value, QuadPhase.MICRO_PLANNING.value}):
            _clean_live(store, topic, uid)
        record = qs.load_escalation(uid, item["escalation_id"])
        if record.get("status") != "open":
            continue
        qs.save_escalation(uid, {
            **record, "status": "reopened",
            "resolution_request_id": resolution["request_id"],
            "resolved_at": now(), "resolved_by": resolution["who"],
        }, expected_revision=int(record.get("revision") or 0))


def _reopen_failed_topic(store: TopicStore, topic: str,
                         expected: dict, resolution: dict) -> None:
    """若根 Topic 处于 FAILED 且在本次 reopen 集合内，复位为 RUNNING。"""
    topic_row = store.load(topic)
    if topic_row.unit_id not in expected \
            or topic_row.phase != TopicPhase.FAILED.value:
        return
    store.set_phase(topic, TopicPhase.RUNNING.value, control_state="active",
                    terminal_outcome="", failed_at_phase="", closed_reason="")
    store.append_event(topic, {"event": "topic.escalation.reopened",
                                "request_id": resolution["request_id"],
                                "who": resolution["who"], "by": "quad"})


def _emit_reopened_events(qs: QuadStore, affected: list[dict],
                          resolution: dict) -> None:
    """向每个受影响 Unit 发 reopened 事件。"""
    for item in affected:
        qs.append_event(item["unit_id"], {
            "event": "unit.escalation.reopened",
            "escalation_id": item["escalation_id"],
            "request_id": resolution["request_id"],
            "who": resolution["who"],
            "resume_phase": item["resume_phase"],
        })


def _apply_resolution(store: TopicStore, topic: str, unit_id: str,
                      escalation_id: str, resolution: dict) -> dict:
    qs = QuadStore(store, topic)
    affected = _validate_linked_resolution(
        qs, topic, unit_id, escalation_id, resolution)
    _archive_idle_failed_units(store, topic, qs, affected, resolution)
    expected, epochs, phases, updates = _build_reopen_updates(qs, affected)
    reopened = qs.reopen_many(
        expected, updates, expected_epochs=epochs, resume_phases=phases)
    _post_reopen_cleanup(store, topic, qs, affected, reopened, resolution)
    _reopen_failed_topic(store, topic, expected, resolution)
    resolution = qs.save_resolution(unit_id, escalation_id, {
        **resolution, "status": "applied", "applied_at": now(),
    }, expected_revision=int(resolution.get("revision") or 0))
    _emit_reopened_events(qs, affected, resolution)
    return _view(store, topic, unit_id, escalation_id, resolution)


def resolve(store: TopicStore, topic: str, unit_id: str, escalation_id: str, *,
            decision: str, request_id: str, expected_rev: int, expected_epoch: int,
            reason: str, evidence: list[str], who: str) -> dict:
    qs = QuadStore(store, topic)
    with qs.escalation_control_locked():
        return _resolve(store, topic, unit_id, escalation_id, decision=decision,
                        request_id=request_id, expected_rev=expected_rev,
                        expected_epoch=expected_epoch, reason=reason,
                        evidence=evidence, who=who)


def _idempotent_resolution(store: TopicStore, topic: str, uid: str, esc_id: str,
                           rid: str, fingerprint: str, qs: QuadStore):
    existing = _existing_resolution(qs, uid, esc_id, rid)
    if not existing:
        return None
    if existing.get("fingerprint") != fingerprint:
        raise QuadEscalationConflict("request_id 已用于不同升级决议")
    if existing.get("status") == "reopening":
        return _apply_resolution(store, topic, uid, esc_id, existing)
    if existing.get("status") == "keeping_failed":
        return _apply_keep_failed(store, topic, uid, esc_id, existing)
    return _view(store, topic, uid, esc_id, existing)


def _check_new_resolution_state(qs: QuadStore, uid: str, esc_id: str,
                               expected_rev: int, expected_epoch: int):
    unit = qs.load(uid)
    record = qs.load_escalation(uid, esc_id)
    if record.get("status") != "open" or not record.get("applied"):
        raise QuadEscalationConflict("升级记录不是 open/applied")
    if unit.phase != QuadPhase.FAILED.value or unit.active_attempt_id:
        raise QuadEscalationConflict("Unit 不是空闲失败态")
    if unit.control_state != ControlState.RUNNING.value:
        raise QuadEscalationConflict(f"Unit 控制态不允许升级决议：{unit.control_state}")
    if int(unit.rev) != int(expected_rev) or int(record.get("unit_rev") or 0) != int(expected_rev):
        raise QuadEscalationConflict(
            f"Unit revision 不匹配：actual={unit.rev} expected={expected_rev}")
    if int(unit.epoch) != int(expected_epoch) or int(record.get("epoch") or 0) != int(expected_epoch):
        raise QuadEscalationConflict(
            f"Unit epoch 不匹配：actual={unit.epoch} expected={expected_epoch}")
    return unit, record


def _keep_failed_affected(uid: str, esc_id: str, expected_rev: int,
                          expected_epoch: int, failed_from_phase: str) -> list[dict]:
    return [{
        "unit_id": uid, "escalation_id": esc_id,
        "expected_rev": int(expected_rev), "expected_epoch": int(expected_epoch),
        "resume_phase": failed_from_phase,
    }]


def _collect_reopen_affected(qs: QuadStore, uid: str, esc_id: str,
                             affected_ids: list[str]) -> list[dict]:
    affected = []
    for affected_id in affected_ids:
        current = qs.load(affected_id)
        open_record = _open_record(qs, affected_id, esc_id if affected_id == uid else "")
        if (current.phase != QuadPhase.FAILED.value or current.active_attempt_id
                or current.control_state != ControlState.RUNNING.value):
            raise QuadEscalationConflict(f"受影响 Unit 不可重开：{affected_id}")
        if (int(current.rev) != int(open_record.get("unit_rev") or 0)
                or int(current.epoch) != int(open_record.get("epoch") or 0)):
            raise QuadEscalationConflict(f"受影响 Unit 账本与升级记录不一致：{affected_id}")
        affected.append({
            "unit_id": affected_id, "escalation_id": open_record["escalation_id"],
            "expected_rev": int(current.rev), "expected_epoch": int(current.epoch),
            "resume_phase": open_record["failed_from_phase"],
        })
    return affected


def _resolve(store: TopicStore, topic: str, unit_id: str, escalation_id: str, *,
             decision: str, request_id: str, expected_rev: int, expected_epoch: int,
             reason: str, evidence: list[str], who: str) -> dict:
    topic_row = store.load(topic)
    if topic_row.engine_version != "quad_step_v1":
        raise QuadEscalationError(f"不是 Quad Topic：{topic}")
    uid = _safe_id(unit_id, "unit_id")
    esc_id = _safe_id(escalation_id, "escalation_id")
    rid = _safe_id(request_id)
    decision, reason, evidence, who = _validate_request(
        decision, reason, evidence, who)
    fingerprint = _request_fingerprint(topic, uid, esc_id, decision,
                                       expected_rev, expected_epoch, reason, evidence)
    qs = QuadStore(store, topic)
    replay = _idempotent_resolution(
        store, topic, uid, esc_id, rid, fingerprint, qs)
    if replay is not None:
        return replay

    unit, record = _check_new_resolution_state(
        qs, uid, esc_id, expected_rev, expected_epoch)

    resolution = {
        "version": 1, "request_id": rid, "topic": topic, "unit_id": uid,
        "escalation_id": esc_id, "decision": decision, "status": "reopening",
        "fingerprint": fingerprint, "reason": reason, "evidence": evidence,
        "who": who, "created_at": now(), "revision": 0, "affected": [],
    }
    if decision == "keep_failed":
        resolution["status"] = "keeping_failed"
        affected = _keep_failed_affected(
            uid, esc_id, expected_rev, expected_epoch,
            record["failed_from_phase"])
        resolution["affected"] = affected
        resolution["affected_fingerprint"] = _fingerprint({"affected": affected})
        resolution = qs.save_resolution(uid, esc_id, resolution)
        return _apply_keep_failed(store, topic, uid, esc_id, resolution)

    affected_ids = _affected_units(qs, uid)
    affected = _collect_reopen_affected(qs, uid, esc_id, affected_ids)
    resolution["affected"] = affected
    resolution["affected_fingerprint"] = _fingerprint({"affected": affected})
    resolution = qs.save_resolution(uid, esc_id, resolution)
    return _apply_resolution(store, topic, uid, esc_id, resolution)


def recover_pending(store: TopicStore, topic: str) -> list[dict]:
    qs = QuadStore(store, topic)
    with qs.escalation_control_locked():
        return _recover_pending(store, topic)


def _recover_pending(store: TopicStore, topic: str) -> list[dict]:
    qs = QuadStore(store, topic)
    errors = []
    for unit in qs.list():
        try:
            records = qs.list_escalations(unit.unit_id)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            errors.append({"unit_id": unit.unit_id, "escalation_id": "",
                           "request_id": "", "error": f"{type(exc).__name__}: {exc}"})
            continue
        for record in records:
            if record.get("status") == "open" and not record.get("applied"):
                try:
                    qs.fail_with_escalation(unit.unit_id, record,
                                            expected_rev=int(record["unit_rev"]) - 1)
                except (OSError, RuntimeError, ValueError, KeyError) as exc:
                    errors.append({"unit_id": unit.unit_id,
                                   "escalation_id": record["escalation_id"],
                                   "request_id": "",
                                   "error": f"{type(exc).__name__}: {exc}"})
            try:
                resolutions = qs.list_resolutions(unit.unit_id, record["escalation_id"])
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                errors.append({"unit_id": unit.unit_id,
                               "escalation_id": record["escalation_id"],
                               "request_id": "", "error": f"{type(exc).__name__}: {exc}"})
                continue
            for resolution in resolutions:
                if resolution.get("status") not in {"reopening", "keeping_failed"}:
                    continue
                try:
                    if resolution["status"] == "keeping_failed":
                        _apply_keep_failed(store, topic, unit.unit_id,
                                           record["escalation_id"], resolution)
                    else:
                        _apply_resolution(store, topic, unit.unit_id,
                                          record["escalation_id"], resolution)
                except (OSError, RuntimeError, ValueError, KeyError) as exc:
                    errors.append({"unit_id": unit.unit_id,
                                   "escalation_id": record["escalation_id"],
                                   "request_id": resolution.get("request_id"),
                                   "error": f"{type(exc).__name__}: {exc}"})
    return errors
