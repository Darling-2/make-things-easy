"""树外 Topic Manager 自动治理闭环。

失败升级（quad_escalation）与契约僵局 / 打回触顶都会把请求路由到这里；
Topic Manager（agents/manager.py）给出治理决策，程序通过 quad_intervention
的安全点指令队列自动执行四类动作：
  inject_directive   注入约束（不中断，写入节点治理指令）
  prune_and_replan   局部剪枝重拆（安全点暂停 + 带 steer 重规划）
  force_split/merge  强行改粒度（重规划指令；merge 可先退役指定子单元）
  arbitrate_contract 接口僵局拍板（批准/拒绝 ContractCR 并精准刷新分支）
仅当 Topic Manager 自身也无解或触及全局预算熔断时，才最终停机上报。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agent_stack.flow import quad_escalation as QE
from agent_stack.flow import quad_intervention as QI
from agent_stack.store.jsonio import atomic_json
from agent_stack.store.quad import QuadStore
from agent_stack.store.topic import now

GOVERNANCE_ACTIONS = frozenset({
    "inject_directive", "prune_and_replan", "force_split", "force_merge",
    "arbitrate_contract", "rebalance_shares", "prune_subtree",
    "reparent_subtree", "merge_siblings",
})
FINAL_ACTIONS = frozenset({"keep_failed", "escalate_human"})


def _requests_dir(store, topic: str) -> Path:
    return Path(store.dir(topic)) / "governance" / "requests"


def _request_path(store, topic: str, request_id: str) -> Path:
    rid = QI._safe_id(request_id)
    return _requests_dir(store, topic) / f"{rid}.json"


def request_review(store, topic: str, unit_id: str, *, kind: str,
                   ticket: dict | None = None, reason: str = "",
                   request_id: str = "") -> dict:
    """把升级/僵局/打回触顶路由给树外 Topic Manager（持久化请求）。"""
    rid = str(request_id or "").strip()
    if not rid:
        material = {"topic": topic, "unit_id": unit_id, "kind": kind,
                    "ticket": ticket or {}, "reason": reason}
        raw = json.dumps(material, ensure_ascii=False, sort_keys=True)
        rid = f"{kind}-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    rid = QI._safe_id(rid)
    path = _request_path(store, topic, rid)
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（损坏请求按新建重写）
            pass
    record = {
        "version": 1, "request_id": rid, "topic": topic, "unit_id": str(unit_id),
        "kind": str(kind), "ticket": dict(ticket or {}),
        "reason": str(reason or "")[:1000], "status": "pending",
        "created_at": now(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, record, indent=2, sort_keys=True, trailing_newline=True)
    try:
        qs = QuadStore(store, topic)
        if unit_id:
            qs.append_event(str(unit_id), {
                "event": "unit.manager.requested", "kind": kind,
                "request_id": rid, "why": str(reason or "")[:240]})
    except Exception:  # noqa: BLE001  # noqa: swallow（事件留痕失败不阻断请求落盘）
        pass
    return record


def list_requests(store, topic: str, *, status: str = "") -> list[dict]:
    directory = _requests_dir(store, topic)
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（坏请求跳过，其余照列）
            continue
        if not isinstance(row, dict):
            continue
        if status and row.get("status") != status:
            continue
        rows.append(row)
    return rows


def _update_request(store, topic: str, request_id: str, **fields) -> dict:
    path = _request_path(store, topic, request_id)
    row = {}
    if path.is_file():
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # noqa: swallow（损坏请求按新记录处理）
            row = {}
    row.update(fields)
    row["updated_at"] = now()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, row, indent=2, sort_keys=True, trailing_newline=True)
    return row


def budget_circuit_open(store, topic: str) -> str:
    """全局预算熔断 / Topic 被预算暂停 → 最终停机上报，不再自动治理。"""
    try:
        t = store.load(topic)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到 Topic 按未熔断处理）
        return ""
    if str(getattr(t, "paused_by", "") or "") == "flow:budget":
        return "topic paused by budget circuit breaker"
    if str(getattr(t, "budget_state", "") or "") == "suspended":
        return "topic budget_state=suspended"
    return ""


def _escalation_record(qs: QuadStore, unit_id: str, escalation_id: str) -> dict:
    if escalation_id:
        return qs.load_escalation(unit_id, escalation_id)
    rows = [x for x in qs.list_escalations(unit_id)
            if x.get("status") == "open"]
    if not rows:
        raise QE.QuadEscalationConflict(f"Unit 没有 open 升级：{unit_id}")
    return rows[-1]


def escalation_material(store, topic: str, unit_id: str,
                        escalation_id: str = "") -> dict:
    """采集给 Topic Manager 判断的结构化材料（来自账本，不是模型自述）。"""
    qs = QuadStore(store, topic)
    record = _escalation_record(qs, unit_id, escalation_id)
    unit = qs.load(unit_id)
    units = qs.list()
    children = []
    for cid in unit.children_ids or []:
        try:
            child = qs.load(cid)
            children.append({"unit_id": cid, "goal": child.goal[:160],
                             "phase": child.phase})
        except KeyError:  # noqa: swallow（子节点记录缺失时跳过该子项，材料其余照给）
            continue
    checks = {k: (v.get("verdict") if isinstance(v, dict) else v)
              for k, v in (unit.checks or {}).items()}
    return {
        "topic": topic, "unit_id": unit_id,
        "unit": {"goal": str(unit.goal or "")[:400], "phase": unit.phase,
                 "parent_id": unit.parent_id, "epoch": unit.epoch,
                 "rounds": dict(unit.rounds or {}),
                 "children": children, "checks": checks},
        "escalation": {k: record.get(k) for k in (
            "escalation_id", "cause", "gate", "failed_from_phase", "round",
            "limit", "reason", "reasons", "defects")},
        "tree_units": len(units),
        "budget_circuit": budget_circuit_open(store, topic),
    }


def _needs_human(store, topic: str, unit_id: str, reason: str,
                 action: str = "escalate_human") -> dict:
    """最终停机上报：Topic 级追加账 + 全局 needs-human 清单 + 事件。

    以前只写 topic 内 governance/needs-human.json 单文件覆盖：
    console/doctor 读的是 ~/life/needs-human.jsonl，治理上报人
    看不见，topic 静默死掉无人知；第二次上报还覆盖第一次。
    现在 topic 内改 jsonl 追加（旧 .json 保留最新一条兼容读方），
    并同步全局清单（sig 幂等，同 topic/unit/action/reason 不重复报）。
    """
    record = {"topic": topic, "unit_id": unit_id, "action": action,
              "reason": str(reason or "")[:1000], "at": now()}
    path = Path(store.dir(topic)) / "governance" / "needs-human.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, record, indent=2, sort_keys=True, trailing_newline=True)
    try:
        with open(path.parent / "needs-human.jsonl", "a",
                  encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False,
                                sort_keys=True) + "\n")
    except OSError:  # noqa: swallow（追加账失败不阻断全局上报）
        pass
    try:
        from agent_stack.ports import state as PSTATE
        from agent_stack.runtime.paths import life_dir
        sig = hashlib.sha256(json.dumps(
            {"topic": topic, "unit_id": unit_id, "action": action,
             "reason": record["reason"]},
            ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        js = PSTATE.JsonState(life_dir())
        existing = js.read_lines("needs-human.jsonl", limit=400)
        if not any(str(r.get("sig") or "") == sig and not r.get("resolved")
                   for r in existing if isinstance(r, dict)):
            js.append("needs-human.jsonl", {
                "at": record["at"], "first_seen": record["at"],
                "kind": "quad-governance", "by": "topic-manager",
                "topic": topic, "unit_id": unit_id, "sig": sig,
                "problem": f"治理停机上报：{topic} / {unit_id}（{action}）",
                "reason": record["reason"],
                "needs": "查看 topic 治理请求后处置（恢复/剪枝/归档），"
                         "处理完点已处理",
                "blocked_by": "quad-governance",
            })
        record["sig"] = sig
    except Exception:  # noqa: BLE001  # noqa: swallow（全局清单写失败留痕于事件，不伪造已上报）
        record["global_sync_failed"] = True
    try:
        qs = QuadStore(store, topic)
        qs.append_event(unit_id, {"event": "unit.governance.needs_human",
                                  "action": action, "why": reason[:240]})
    except Exception:  # noqa: BLE001  # noqa: swallow（事件留痕失败不影响上报文件）
        pass
    return record


def _apply_decision(store, topic: str, unit_id: str, escalation_id: str,
                    decision: dict, *, who: str = "topic-manager") -> dict:
    qs = QuadStore(store, topic)
    action = str(decision.get("action") or "").strip()
    reason = str(decision.get("reason") or decision.get("why") or "").strip()[:500]
    if action not in GOVERNANCE_ACTIONS | FINAL_ACTIONS:
        raise ValueError(f"未知治理动作：{action!r}")
    circuit = budget_circuit_open(store, topic)
    if circuit or action in FINAL_ACTIONS:
        why = circuit or reason or "Topic Manager 判定无解"
        # 停机上报：把升级决议标为 keep_failed（若仍 open）。
        record = _escalation_record(qs, unit_id, escalation_id)
        try:
            QE.resolve(store, topic, unit_id, record["escalation_id"],
                       decision="keep_failed",
                       request_id=f"gov-{record['escalation_id']}"[:96],
                       expected_rev=qs.load(unit_id).rev,
                       expected_epoch=qs.load(unit_id).epoch,
                       reason=why[:500], evidence=[], who=who)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（升级已决议/冲突时仍上报人工）
            qs.append_event(unit_id, {
                "event": "unit.governance.keep_failed_skipped",
                "why": f"{type(exc).__name__}: {exc}"[:240]})
        _needs_human(store, topic, unit_id, why,
                     action="escalate_human" if action == "escalate_human" else "keep_failed")
        return {"ok": True, "status": "stopped_reported", "action": action,
                "reason": why}
    record = _escalation_record(qs, unit_id, escalation_id)
    # 先把失败 Unit（及相连失败单元）按既有升级协议受控重开，再由治理指令
    # 在安全点注入约束/剪枝/改粒度/拍板。
    try:
        QE.resolve(store, topic, unit_id, record["escalation_id"],
                   decision="reopen",
                   request_id=f"gov-{record['escalation_id']}"[:96],
                   expected_rev=qs.load(unit_id).rev,
                   expected_epoch=qs.load(unit_id).epoch,
                   reason=f"Topic Manager 治理重开：{reason or action}"[:500],
                   evidence=[f"nodes/{unit_id}/escalations/{record['escalation_id']}.json"],
                   who=who)
    except QE.QuadEscalationConflict as exc:
        return {"ok": False, "status": "reopen_conflict", "error": str(exc)[:300]}
    payload = {
        "instruction": str(decision.get("instruction") or decision.get("prompt")
                           or reason or ""),
        "target_units": list(decision.get("target_units") or []),
        "split": decision.get("split"),
        "merge_units": list(decision.get("merge_units") or []),
        "parent_id": str(decision.get("parent_id") or ""),
        "cr_id": str(decision.get("cr_id") or ""),
        "approve": bool(decision.get("approve", False)),
        "shares": dict(decision.get("shares") or {}),
        "target_unit": str(decision.get("target_unit") or ""),
        "new_parent_id": str(decision.get("new_parent_id") or ""),
        "survivor_id": str(decision.get("survivor_id") or ""),
        "absorbed_id": str(decision.get("absorbed_id") or ""),
        "share": decision.get("share"),
    }
    directive = QI.submit_governance(
        store, topic, unit_id, action, payload,
        request_id=f"gov-{record['escalation_id']}-{action}"[:96], who=who)
    return {"ok": True, "status": "governance_queued", "action": action,
            "request_id": directive["request_id"], "reason": reason}


def handle_escalation(store, topic: str, unit_id: str, escalation_id: str = "",
                      *, decision: dict | None = None, llm=None,
                      who: str = "topic-manager") -> dict:
    """路由一条失败升级给 Topic Manager 并自动执行治理决策。"""
    qs = QuadStore(store, topic)
    try:
        record = _escalation_record(qs, unit_id, escalation_id)
    except (KeyError, QE.QuadEscalationConflict) as exc:
        return {"ok": False, "status": "no_open_escalation", "error": str(exc)[:300]}
    esc_id = record["escalation_id"]
    material = escalation_material(store, topic, unit_id, esc_id)
    if decision is None:
        try:
            from agent_stack.agents.manager import Manager
            decision = Manager().propose_governance(
                json.dumps(material, ensure_ascii=False, sort_keys=True),
                llm=llm)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（管理者不可用：保留升级，下一班再试）
            return {"ok": False, "status": "manager_unavailable",
                    "error": f"{type(exc).__name__}: {exc}"[:300]}
    if not isinstance(decision, dict):
        return {"ok": False, "status": "invalid_decision"}
    try:
        out = _apply_decision(store, topic, unit_id, esc_id, decision, who=who)
    except (ValueError, KeyError, QE.QuadEscalationError) as exc:
        return {"ok": False, "status": "decision_rejected",
                "error": str(exc)[:300]}
    if out.get("ok"):
        status = "handled"
    elif str(out.get("status") or "") == "reopen_conflict":
        # CAS 冲突是可重试的并发状态，不是终局失败：保持 pending，
        # 下一次巡检重新取最新 rev/epoch 再决议。
        status = "pending"
    else:
        status = "failed"
    _update_request(store, topic, f"escalation-{esc_id}",
                    status=status, result=out)
    return out


def resolve_request(store, topic: str, request_id: str, *,
                    decision: dict | None = None, llm=None,
                    who: str = "topic-manager") -> dict:
    """处理 governance/requests 下由升级/僵局/打回触顶路由来的请求。"""
    path = _request_path(store, topic, request_id)
    if not path.is_file():
        return {"ok": False, "status": "request_missing"}
    row = json.loads(path.read_text(encoding="utf-8"))
    if row.get("status") in {"handled", "failed"}:
        return {"ok": True, "status": row.get("status"), "cached": True}
    kind = str(row.get("kind") or "")
    if kind == "escalation":
        ticket = row.get("ticket") or {}
        out = handle_escalation(
            store, topic, str(row.get("unit_id") or ""),
            str(ticket.get("escalation_id") or ""), decision=decision,
            llm=llm, who=who)
    elif kind == "contract_stalemate":
        ticket = row.get("ticket") or {}
        cr_id = str(ticket.get("cr_id") or "")
        parent_id = str(ticket.get("parent_id") or row.get("unit_id") or "")
        if decision is None:
            try:
                from agent_stack.agents.manager import Manager
                material = json.dumps(row, ensure_ascii=False, sort_keys=True)
                decision = Manager().propose_governance(material, llm=llm)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（管理者不可用保留请求）
                return {"ok": False, "status": "manager_unavailable",
                        "error": f"{type(exc).__name__}: {exc}"[:300]}
        approve = bool(decision.get("approve", False))
        try:
            from agent_stack.flow import quad_contracts as QC
            saved = QC.resolve_contract_cr(
                QuadStore(store, topic), parent_id, cr_id, approve=approve,
                reason=str(decision.get("reason") or "Topic Manager 拍板"),
                actor=who)
            out = {"ok": True, "status": "contract_arbitrated",
                   "cr_id": cr_id, "approve": approve,
                   "new_version": saved.get("new_version")}
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（仲裁失败保留请求待重试）
            return {"ok": False, "status": "arbitrate_failed",
                    "error": f"{type(exc).__name__}: {exc}"[:300]}
    elif kind == "reject_limit":
        # 打回触顶：安全点已暂停；交给管理者决定重拆/改粒度或最终上报。
        unit_id = str(row.get("unit_id") or "")
        if decision is None:
            try:
                from agent_stack.agents.manager import Manager
                decision = Manager().propose_governance(
                    json.dumps(row, ensure_ascii=False, sort_keys=True), llm=llm)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（管理者不可用保留暂停）
                return {"ok": False, "status": "manager_unavailable",
                        "error": f"{type(exc).__name__}: {exc}"[:300]}
        action = str(decision.get("action") or "prune_and_replan")
        if action in FINAL_ACTIONS or budget_circuit_open(store, topic):
            out = {"ok": True, "status": "stopped_reported",
                   "action": action}
            _needs_human(store, topic, unit_id,
                         str(decision.get("reason") or "打回触顶且无解"),
                         action=action)
        else:
            if action not in GOVERNANCE_ACTIONS:
                action = "prune_and_replan"
            payload = {
                "instruction": str(decision.get("instruction")
                                   or decision.get("reason") or "打回触顶，重拆或改粒度"),
                "target_units": list(decision.get("target_units") or []),
                "split": decision.get("split"),
                "merge_units": list(decision.get("merge_units") or []),
            }
            directive = QI.submit_governance(
                store, topic, unit_id, action, payload,
                request_id=f"gov-{request_id}-{action}"[:96], who=who)
            out = {"ok": True, "status": "governance_queued",
                   "action": action, "request_id": directive["request_id"]}
    else:
        out = {"ok": False, "status": "unknown_kind", "kind": kind}
    if out.get("ok"):
        _update_request(store, topic, request_id,
                        status="handled", result=out)
    elif str(out.get("status") or "") in {
            "manager_unavailable", "arbitrate_failed", "poll_error",
            "reopen_conflict"}:
        # 可重试失败（管理者暂时不可用/协议异常/仲裁异常）不能把请求
        # 标成终态 failed，否则下一班巡检只轮询 pending，请求永远丢失。
        _update_request(store, topic, request_id,
                        status=str(row.get("status") or "pending"),
                        result=out)
    else:
        _update_request(store, topic, request_id,
                        status="failed", result=out)
    return out


def poll_pending_requests(store, *, topic: str = "", llm=None,
                          limit: int = 3, who: str = "topic-manager") -> list[dict]:
    """自动轮询 governance/requests 待审请求：交 Manager 决策并落安全点队列。"""
    if topic:
        topics = [topic]
    else:
        try:
            topics = [t.name for t in store.list()
                      if getattr(t, "engine_version", "") == "quad_step_v1"]
        except Exception:  # noqa: BLE001  # noqa: swallow（列 Topic 失败时返回空，下一拍重试）
            return []
    results: list[dict] = []
    for name in topics:
        pending = list_requests(store, name, status="pending")
        for row in pending[:max(0, int(limit))]:
            rid = str(row.get("request_id") or "")
            if not rid:
                continue
            try:
                out = resolve_request(store, name, rid, llm=llm, who=who)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（单条请求失败不阻断其余轮询）
                out = {"ok": False, "status": "poll_error",
                       "error": f"{type(exc).__name__}: {exc}"[:300]}
            results.append({"topic": name, "request_id": rid, **out})
    return results


__all__ = [
    "GOVERNANCE_ACTIONS", "FINAL_ACTIONS", "request_review", "list_requests",
    "budget_circuit_open", "escalation_material", "handle_escalation",
    "resolve_request", "poll_pending_requests",
]
