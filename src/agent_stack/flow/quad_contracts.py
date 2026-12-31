"""兄弟接口契约区、正向 CR 协商与跨深度契约级早发布。

- 父级托管 contracts/：C4 拆分时输出兄弟接口契约 v1，子 Unit 正向期仅接口可见。
- ContractCR：子 Unit 正向探索期可提交 diff + 理由；引擎通知受影响兄弟审阅，
  上限 2 轮；升级到 v2 时按版本号仅精准刷新绑定 v1 的受影响分支；僵局交
  Topic Manager 仲裁。
- 跨深度依赖：保留 store/quad.py 的全局等待环检测作为安全网，同时在 LCA 的
  contracts/exports/<key> 做契约级提前发布：单个接口产出并验绿即 READY，
  让另一分支提前消费，不必死等整棵子树。
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from agent_stack.contracts import ag_contract as AGC
from agent_stack.contracts.port import normalize_port, port_fingerprint, validate_port_artifact
from agent_stack.contracts.unit import ControlState, QuadPhase, ScheduleState
from agent_stack.store.quad import QuadStore, _json_fingerprint
from agent_stack.store.topic import now
from agent_stack.flow import quad_governance_queue as QG
from agent_stack.flow.quad_unit_archive import _archive_unit

MAX_CR_ROUNDS = 2


def _name(spec: dict) -> str:
    return str(spec.get("name") or spec.get("unit_id") or "").strip()


def _resolve_ref(ref: str, name_to_id: dict[str, str]) -> str:
    ref = str(ref or "").strip()
    return name_to_id.get(ref, ref)


def _bundle_name_map(specs: list[dict], made_rows: list) -> dict[str, str]:
    """名字/ID → 真实子 Unit ID 的解析表（优先取已创建的子 Unit ID）。"""
    name_to_id: dict[str, str] = {}
    for idx, spec in enumerate(specs):
        name = _name(spec)
        uid = str(spec.get("unit_id") or "").strip()
        if not uid and idx < len(made_rows):
            uid = str(getattr(made_rows[idx], "unit_id", "") or "")
        if name and uid:
            name_to_id[name] = uid
        if uid:
            name_to_id[uid] = uid
    return name_to_id


def _bundle_contracts(decision: dict, name_to_id: dict[str, str]) -> list[dict]:
    """把 C4 决策里的兄弟接口契约解析成 ID 并补默认 key/version。"""
    contracts: list[dict] = []
    for row in decision.get("contracts") or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        item["provider_id"] = _resolve_ref(item.get("provider_id", ""), name_to_id)
        item["consumer_id"] = _resolve_ref(item.get("consumer_id", ""), name_to_id)
        item["version"] = str(item.get("version") or "1")
        item.setdefault("key", AGC.contract_key(
            item["provider_id"], item["consumer_id"],
            item.get("interface_name", "")))
        contracts.append(item)
    return contracts


def _child_uid(spec: dict, name_to_id: dict[str, str]) -> str:
    """子 Unit 的解析后 ID；解析不到时退回名字本身。"""
    name = _name(spec)
    return (name_to_id.get(name)
            or name_to_id.get(str(spec.get("unit_id") or "")) or name)


def _bundle_exports(specs: list[dict], name_to_id: dict[str, str]
                    ) -> tuple[list[dict], dict[str, list[dict]]]:
    """收集子 Unit 的导出承诺与消费声明。"""
    exports: list[dict] = []
    consume_by_child: dict[str, list[dict]] = {}
    for spec in specs:
        name = _name(spec)
        uid = _child_uid(spec, name_to_id)
        for item in spec.get("exports") or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            port = normalize_port({**item, "name": key})
            exports.append({
                "key": key, "provider_id": uid, "provider_name": name,
                "artifact": port["artifact"],
                "interface": port["interface"], "port": port,
                "port_sha256": port_fingerprint(port),
                "producer_task": port["producer_task"],
                "version": port["version"], "consumers": [],
            })
        for item in spec.get("consume_exports") or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            src = _resolve_ref(item.get("from", ""), name_to_id)
            if key and src:
                dep = {"from": src, "key": key}
                expected = str(item.get("expected_version")
                               or item.get("version") or "")
                if expected:
                    dep["expected_version"] = expected
                expected_port = str(
                    item.get("expected_port_sha256") or "")
                if expected_port:
                    dep["expected_port_sha256"] = expected_port
                consume_by_child.setdefault(uid, []).append(dep)
    return exports, consume_by_child


def _wire_export_consumers(exports: list[dict],
                           consume_by_child: dict[str, list[dict]],
                           contracts: list[dict]) -> None:
    """把消费方补进 export.consumers，并补默认兄弟接口契约。"""
    for exp in exports:
        for cid, items in consume_by_child.items():
            for item in items:
                if item["key"] == exp["key"] and item["from"] == exp["provider_id"]:
                    if cid not in exp["consumers"]:
                        exp["consumers"].append(cid)
                    if not any(c.get("provider_id") == exp["provider_id"]
                               and c.get("consumer_id") == cid
                               and c.get("interface_name") == exp["key"]
                               for c in contracts):
                        contracts.append({
                            "provider_id": exp["provider_id"], "consumer_id": cid,
                            "interface_name": exp["key"], "version": "1",
                            "kind": "export", "key": AGC.contract_key(
                                exp["provider_id"], cid, exp["key"]),
                        })


def _add_dependency_contracts(specs: list[dict], name_to_id: dict[str, str],
                              contracts: list[dict]) -> None:
    """兄弟依赖默认生成一条接口契约，带 provider 接口语义。

    此前只有 dep 桩（provider/consumer/interface_name），消费者看不到
    上游到底交什么；现在从 provider spec 复制 deliverable/interface/
    acceptance/write_set 摘要，消费者能按接口提前开工。
    """
    by_uid = {_child_uid(spec, name_to_id): spec for spec in specs}
    for spec in specs:
        name = _name(spec)
        uid = _child_uid(spec, name_to_id)
        for dep in spec.get("depends_on") or []:
            provider = _resolve_ref(dep, name_to_id)
            if not provider or provider == uid:
                continue
            if any(c.get("provider_id") == provider and c.get("consumer_id") == uid
                   for c in contracts):
                continue
            provider_spec = by_uid.get(provider) or {}
            contracts.append({
                "provider_id": provider, "consumer_id": uid,
                "interface_name": f"dep:{name or uid}", "version": "1",
                "kind": "dependency", "key": AGC.contract_key(
                    provider, uid, f"dep:{name or uid}"),
                "provider_deliverable": str(
                    provider_spec.get("deliverable") or "")[:500],
                "provider_interface": str(
                    provider_spec.get("interface") or "")[:500],
                "provider_acceptance": str(
                    provider_spec.get("acceptance") or "")[:500],
                "provider_write_set": list(
                    provider_spec.get("write_set") or [])[:16],
            })


def build_bundle(decision: dict, children: list[dict],
                 made: list | None = None) -> dict:
    """从 C4 决策与已创建子 Unit 生成契约 v1 与导出承诺。"""
    specs = [c for c in (children or []) if isinstance(c, dict)]
    made_rows = list(made or [])
    name_to_id = _bundle_name_map(specs, made_rows)
    contracts = _bundle_contracts(decision, name_to_id)
    exports, consume_by_child = _bundle_exports(specs, name_to_id)
    _wire_export_consumers(exports, consume_by_child, contracts)
    _add_dependency_contracts(specs, name_to_id, contracts)
    return {"version": 1, "contracts": contracts, "exports": exports,
            "name_to_id": name_to_id, "consume_by_child": consume_by_child}

def _finalize_child_context(qs: QuadStore, parent_id: str, uid: str,
                            saved: dict, bundle: dict) -> None:
    """把该子 Unit 可见的兄弟契约、导出承诺与消费声明写入 inherit_context。"""
    unit = qs.load(uid)
    visible = [
        c for c in saved["contracts"]
        if uid in {c.get("provider_id"), c.get("consumer_id")}
    ]
    promises = [
        {"key": e["key"], "artifact": e.get("artifact", ""),
         "interface": e.get("interface") or {}, "port": e.get("port") or {},
         "port_sha256": e.get("port_sha256") or "",
         "producer_task": e.get("producer_task") or "",
         "version": e.get("version") or "1",
         "consumers": list(e.get("consumers") or [])}
        for e in saved["exports"] if e.get("provider_id") == uid
    ]
    export_deps = list(bundle["consume_by_child"].get(uid) or [])
    context = dict(unit.inherit_context or {})
    context.update({
        "sibling_contracts": visible,
        "contracts_ref": f"node:{parent_id}/contracts/current.json",
        "contract_version": 1,
        "export_promises": promises,
        "export_deps": export_deps,
    })
    qs.update(uid, expected_rev=unit.rev, inherit_context=context)


def _merge_contract_bundle(qs: QuadStore, parent_id: str,
                           bundle: dict) -> tuple:
    """merge=True（动态委派波次）：与既有 bundle 合并而非覆盖——Macro
    兄弟契约不能被执行期新波次冲掉。契约按三元组、exports 按
    (provider,key) 去重合并，版本沿用既有 bundle。

    返回 (saved, 合并后的 bundle)。"""
    existing = qs.read_contract_bundle(parent_id) or {}
    old_contracts = [c for c in (existing.get("contracts") or [])
                     if isinstance(c, dict)]
    triples = {_contract_triple(c) for c in old_contracts}
    contracts = old_contracts + [
        c for c in bundle["contracts"]
        if _contract_triple(c) not in triples]
    old_exports = [e for e in (existing.get("exports") or [])
                   if isinstance(e, dict)]
    export_keys = {(str(e.get("provider_id") or ""),
                    str(e.get("key") or "")) for e in old_exports}
    exports = old_exports + [
        e for e in bundle["exports"]
        if (str(e.get("provider_id") or ""),
            str(e.get("key") or "")) not in export_keys]
    version = int(existing.get("version") or 1)
    saved = qs.write_contract_bundle(
        parent_id, contracts, version=version, exports=exports)
    return saved, {**bundle, "contracts": contracts, "exports": exports}


def finalize_contracts(qs: QuadStore, parent_id: str, decision: dict,
                       children: list[dict], made: list, *,
                       merge: bool = False) -> dict:
    """写父级 contracts/ 并把兄弟接口/导出承诺挂到各子 Unit inherit_context。

    merge=True（动态委派波次）：与既有 bundle 合并而非覆盖。
    """
    bundle = build_bundle(decision, children, made)
    if merge:
        saved, bundle = _merge_contract_bundle(qs, parent_id, bundle)
    else:
        saved = qs.write_contract_bundle(
            parent_id, bundle["contracts"], version=1,
            exports=bundle["exports"])
    name_to_id = bundle["name_to_id"]
    made_by_id = {u.unit_id: u for u in made}
    for spec in children:
        if not isinstance(spec, dict):
            continue
        uid = name_to_id.get(_name(spec)) or name_to_id.get(str(spec.get("unit_id") or ""))
        if not uid or uid not in made_by_id:
            continue
        _finalize_child_context(qs, parent_id, uid, saved, bundle)
    return saved


def _contract_triple(row: dict) -> tuple[str, str, str]:
    return (str(row.get("provider_id") or ""), str(row.get("consumer_id") or ""),
            str(row.get("interface_name") or ""))


def _affected_units(qs: QuadStore, parent_id: str, triple: tuple[str, str, str],
                    extra: list[str] | None = None) -> list[str]:
    parent = qs.load(parent_id)
    involved = {triple[0], triple[1]}
    out = []
    for cid in parent.children_ids or []:
        unit = qs.load(cid)
        ctx = unit.inherit_context or {}
        rows = ctx.get("sibling_contracts") or []
        if cid in involved or any(_contract_triple(r) == triple for r in rows if isinstance(r, dict)):
            out.append(cid)
    for uid in extra or []:
        if uid and uid not in out and uid in (parent.children_ids or []):
            out.append(uid)
    return out


def cr_id_for(parent_id: str, cr: dict) -> str:
    material = {"parent_id": parent_id, "provider_id": cr.get("provider_id"),
                "consumer_id": cr.get("consumer_id"),
                "interface_name": cr.get("interface_name"),
                "base_version": cr.get("base_version", 1),
                "diff": cr.get("diff"), "reason": cr.get("reason")}
    return "cr-" + _json_fingerprint(material)[:24]


def _validate_submit_context(qs: QuadStore, unit_id: str, cr: dict):
    """校验 CR 合法性/父级/目标契约/版本基线，返回 (parent_id, triple, 版本)。"""
    bad = AGC.validate_contract_cr(cr)
    if bad:
        raise ValueError("ContractCR 非法：" + "；".join(bad[:6]))
    unit = qs.load(unit_id)
    parent_id = str(unit.parent_id or "")
    if not parent_id:
        raise ValueError("根 Unit 没有兄弟契约可协商")
    bundle = qs.read_contract_bundle(parent_id)
    contracts = bundle.get("contracts") or []
    triple = (str(cr["provider_id"]), str(cr["consumer_id"]),
              str(cr["interface_name"]))
    match = next((c for c in contracts
                  if _contract_triple(c) == triple), None)
    if match is None:
        raise ValueError(f"ContractCR 指向不存在的契约：{triple}")
    base_version = AGC.contract_version_number(cr.get("base_version", 1))
    current_version = AGC.contract_version_number(match.get("version", 1)) or 1
    if base_version != current_version:
        raise ValueError(
            f"ContractCR base_version 过期：{base_version} != {current_version}")
    return parent_id, triple


def _active_rounds(existing: dict, triple: tuple[str, str, str]) -> list[dict]:
    """同一契约仍在协商/僵局中的历史轮次。"""
    return [row for row in existing.values()
            if _contract_triple(row) == triple
            and row.get("status") in {"reviewing", "proposed", "stalemate"}]


def _request_stalemate_review(qs: QuadStore, parent_id: str,
                              saved: dict, reason: str, cr_id: str) -> None:
    """请求 Topic Manager 仲裁僵局；治理失败时降级为事件留痕，不丢僵局状态。"""
    try:
        QG.request_review(qs.topics, qs.topic, parent_id,
                          kind="contract_stalemate", ticket=saved,
                          reason=reason)
    except Exception:  # noqa: BLE001  # noqa: swallow（治理模块失败仍保留 CR 僵局状态）
        qs.append_event(parent_id, {"event": "unit.contract_cr.stalemate",
                                    "cr_id": cr_id})


def _submit_stalemate(qs: QuadStore, parent_id: str, cr: dict, cr_id: str,
                      triple: tuple[str, str, str], rounds: list[dict]) -> dict:
    """协商轮次耗尽：落僵局记录并请求 Topic Manager 拍板。"""
    reason = f"ContractCR 已达 {MAX_CR_ROUNDS} 轮上限，交 Topic Manager 拍板"
    record = {
        **dict(cr), "cr_id": cr_id, "status": "stalemate",
        "round": len(rounds) + 1, "reviews": {},
        "affected_units": _affected_units(qs, parent_id, triple),
        "reason_stalemate": reason,
    }
    saved = qs.save_contract_cr(parent_id, record)
    _request_stalemate_review(qs, parent_id, saved, reason, cr_id)
    return saved


def submit_contract_cr(qs: QuadStore, unit_id: str, cr: dict) -> dict:
    """子 Unit 正向探索期提交 ContractCR；返回待审阅/僵局记录。"""
    parent_id, triple = _validate_submit_context(qs, unit_id, cr)
    cr_id = str(cr.get("cr_id") or cr.get("request_id") or cr_id_for(parent_id, cr))
    existing = {row.get("cr_id"): row for row in qs.list_contract_crs(parent_id)}
    if cr_id in existing:
        return existing[cr_id]
    rounds = _active_rounds(existing, triple)
    if len(rounds) >= MAX_CR_ROUNDS:
        return _submit_stalemate(qs, parent_id, cr, cr_id, triple, rounds)
    record = {
        **dict(cr), "cr_id": cr_id, "status": "reviewing",
        "round": len(rounds) + 1, "reviews": {},
        "affected_units": _affected_units(qs, parent_id, triple),
        "created_at": now(),
    }
    saved = qs.save_contract_cr(parent_id, record)
    for uid in saved["affected_units"]:
        qs.append_event(uid, {"event": "unit.contract_cr.requested",
                              "cr_id": cr_id, "round": saved["round"],
                              "interface": list(triple)})
    return saved


def _refresh_branch(qs: QuadStore, parent_id: str, uid: str,
                    contracts: list[dict], version: int,
                    request: dict) -> bool:
    """按版本号精准刷新绑定旧契约版本的受影响分支。"""
    unit = qs.load(uid)
    ctx = dict(unit.inherit_context or {})
    if AGC.contract_version_number(ctx.get("contract_version", 1)) != int(request.get("old_version") or 1):
        return False
    if unit.control_state == ControlState.RETIRED.value:
        return False
    try:
        _archive_unit(qs.topics, qs.topic, uid, request)
    except Exception:  # noqa: BLE001  # noqa: swallow（归档失败不阻断契约刷新）
        pass
    visible = [c for c in contracts
               if uid in {c.get("provider_id"), c.get("consumer_id")}]
    ctx.update({
        "sibling_contracts": visible,
        "contract_version": int(version),
        "contracts_ref": f"node:{parent_id}/contracts/current.json",
    })
    ctx.pop("child_deliverables", None)
    ctx.pop("child_deliverables_ref", None)
    ctx.pop("child_deliverables_count", None)
    node = qs.root / uid
    for name in ("checks", "phase3_aggregated", "task_feedback",
                 "forward_out", "reverse_out", "private"):
        path = node / name
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        elif path.exists():
            shutil.rmtree(path, ignore_errors=True)
    for name in ("phase1_plan.json", "phase2_deliverable.md",
                 "phase4_subdivision.json", "task_runs.json"):
        (node / name).unlink(missing_ok=True)
    phase = (QuadPhase.WAITING_CHILDREN.value if unit.children_ids
             else QuadPhase.MICRO_PLANNING.value)
    d = unit.to_dict()
    d.update({
        "phase": phase, "epoch": int(unit.epoch) + 1, "rev": int(unit.rev) + 1,
        "checks": {}, "rounds": {}, "mode": "", "failure_reason": "",
        "replan_pending": False, "infra_streak": 0, "last_infra_at": "",
        "inherit_context": ctx,
        "macro_subdivision_used": bool(unit.children_ids),
        "schedule_state": (ScheduleState.BLOCKED.value if unit.children_ids
                           else ScheduleState.READY.value),
        "blocked_by": list(unit.children_ids or []),
    })
    qs._write(type(unit).from_dict(d))
    qs.append_event(uid, {"event": "unit.contracts.refreshed",
                          "parent_id": parent_id, "version": int(version),
                          "old_version": request.get("old_version"),
                          "cr_id": request.get("cr_id")})
    return True


def _reject_contract_cr(qs: QuadStore, parent_id: str, cr: dict, cr_id: str,
                         actor: str, reason: str) -> dict:
    """拒绝 CR：落 rejected 状态并通知事件流。"""
    cr.update({"status": "rejected", "resolved_at": now(),
               "resolved_by": actor, "resolution_reason": str(reason or "")[:500]})
    saved = qs.save_contract_cr(parent_id, cr)
    qs.append_event(parent_id, {"event": "unit.contract_cr.rejected",
                                "cr_id": cr_id, "by": actor})
    return saved


def _handle_incompatible_cr(qs: QuadStore, parent_id: str, cr: dict, cr_id: str,
                            violations: list, round_no: int) -> dict:
    """相容性门禁失败：轮次耗尽转僵局，否则退回下一轮协商；发 incompatible 事件。"""
    cr["compatibility_violations"] = list(violations)[:12]
    if round_no >= MAX_CR_ROUNDS:
        cr.update({
            "status": "stalemate",
            "reason_stalemate": "ContractCR 不相容且协商轮次耗尽："
                                + "；".join(violations[:4]),
            "round": round_no,
        })
        saved_cr = qs.save_contract_cr(parent_id, cr)
        _request_stalemate_review(qs, parent_id, saved_cr,
                                  cr["reason_stalemate"], cr_id)
    else:
        cr.update({
            "status": "reviewing", "round": round_no + 1,
            "reviews": {},
            "last_incompatible_at": now(),
        })
        saved_cr = qs.save_contract_cr(parent_id, cr)
    qs.append_event(parent_id, {
        "event": "unit.contract_cr.incompatible", "cr_id": cr_id,
        "round": cr.get("round"), "status": cr["status"],
        "violations": list(violations)[:8]})
    return saved_cr


def _apply_approved_contract_cr(qs: QuadStore, parent_id: str, cr: dict,
                                cr_id: str, actor: str, reason: str,
                                old_version: int, new_version: int,
                                contracts: list[dict], bundle: dict) -> dict:
    """批准通过：写新版本 bundle、精准刷新受影响分支并落 applied 状态。"""
    saved_bundle = qs.write_contract_bundle(
        parent_id, contracts, version=new_version,
        exports=bundle.get("exports") or [])
    triple = (str(cr.get("provider_id")), str(cr.get("consumer_id")),
              str(cr.get("interface_name")))
    affected = list(cr.get("affected_units")
                    or _affected_units(qs, parent_id, triple))
    request = {"request_id": f"contract-{cr_id}", "parent_id": parent_id,
               "cr_id": cr_id, "old_version": old_version,
               "new_version": new_version, "who": actor,
               "decision": "contract_cr", "created_at": now()}
    refreshed = []
    for uid in affected:
        if _refresh_branch(qs, parent_id, uid, saved_bundle["contracts"],
                           new_version, request):
            refreshed.append(uid)
    cr.update({
        "status": "applied", "resolved_at": now(), "resolved_by": actor,
        "resolution_reason": str(reason or "")[:500],
        "new_version": new_version, "refreshed_units": refreshed,
    })
    saved = qs.save_contract_cr(parent_id, cr)
    qs.append_event(parent_id, {"event": "unit.contract_cr.applied",
                                "cr_id": cr_id, "version": new_version,
                                "refreshed": refreshed, "by": actor})
    return saved


def resolve_contract_cr(qs: QuadStore, parent_id: str, cr_id: str, *,
                        approve: bool, reason: str = "",
                        actor: str = "engine") -> dict:
    """拍板一个 ContractCR：批准则升级 v2 并精准刷新受影响分支。"""
    crs = {row.get("cr_id"): row for row in qs.list_contract_crs(parent_id)}
    cr = crs.get(cr_id)
    if not cr:
        raise KeyError(f"ContractCR 不存在：{parent_id}/{cr_id}")
    if cr.get("status") in {"applied", "rejected"}:
        return cr
    bundle = qs.read_contract_bundle(parent_id)
    contracts = [dict(c) for c in (bundle.get("contracts") or [])]
    triple = (str(cr.get("provider_id")), str(cr.get("consumer_id")),
              str(cr.get("interface_name")))
    if not approve:
        return _reject_contract_cr(qs, parent_id, cr, cr_id, actor, reason)
    old_version = int(bundle.get("version") or 1)
    new_version = old_version + 1
    replaced = False
    candidate_row = None
    for idx, row in enumerate(contracts):
        if _contract_triple(row) != triple:
            continue
        candidate_row = AGC.apply_contract_cr(row, cr)
        candidate_row["version"] = str(new_version)
        violations = AGC.validate_contract_update(row, candidate_row)
        if violations:
            # 确定性相容性门禁：不兼容拒绝自动升版，退回协商或交 Topic Manager。
            return _handle_incompatible_cr(
                qs, parent_id, cr, cr_id, violations,
                int(cr.get("round") or 1))
        contracts[idx] = candidate_row
        replaced = True
        break
    if not replaced or candidate_row is None:
        raise ValueError(f"契约不存在：{triple}")
    return _apply_approved_contract_cr(
        qs, parent_id, cr, cr_id, actor, reason,
        old_version, new_version, contracts, bundle)


def _quarantine_invalid_review(path: Path) -> None:
    try:
        path.replace(path.with_name(path.name + ".invalid"))
    except OSError:  # noqa: swallow（改名失败下次再试，不阻断其他 CR）
        pass


def _handle_sibling_review(qs: QuadStore, parent_id: str, cid: str) -> None:
    # 兄弟可通过节点文件 contract_review_response.json 提交审阅结论。
    path = qs.root / cid / "contract_review_response.json"
    if not path.is_file():
        return
    try:
        resp = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # 坏响应不能每拍重复占位：改名隔离留证，CR 保持待审阅。
        _quarantine_invalid_review(path)
        return
    if not isinstance(resp, dict):
        _quarantine_invalid_review(path)
        return
    cr_id = str(resp.get("cr_id") or "").strip()
    decision = str(resp.get("decision") or "").strip().lower()
    if cr_id and decision in {"approve", "reject", "abstain"}:
        try:
            qs.record_cr_review(parent_id, cr_id, cid, decision,
                                str(resp.get("reason") or ""))
        except (KeyError, ValueError):  # noqa: swallow（CR 已被裁决时丢弃迟到审阅）
            pass
        path.unlink(missing_ok=True)


def _advance_reviewing_crs(qs: QuadStore, parent_id: str) -> list[dict]:
    results: list[dict] = []
    for cr in qs.list_contract_crs(parent_id):
        if cr.get("status") != "reviewing":
            continue
        affected = list(cr.get("affected_units") or [])
        reviews = cr.get("reviews") or {}
        decisions = [str((reviews.get(uid) or {}).get("decision") or "")
                     for uid in affected]
        if any(d == "reject" for d in decisions):
            results.append(resolve_contract_cr(
                qs, parent_id, cr["cr_id"], approve=False,
                reason="受影响兄弟审阅拒绝", actor="siblings"))
            continue
        if affected and all(d == "approve" for d in decisions):
            results.append(resolve_contract_cr(
                qs, parent_id, cr["cr_id"], approve=True,
                reason="受影响兄弟一致通过", actor="siblings"))
            continue
        if int(cr.get("round") or 1) >= MAX_CR_ROUNDS:
            cr["status"] = "stalemate"
            cr["reason_stalemate"] = "ContractCR 审阅僵局，交 Topic Manager 拍板"
            saved = qs.save_contract_cr(parent_id, cr)
            try:
                QG.request_review(qs.topics, qs.topic, parent_id,
                                  kind="contract_stalemate", ticket=saved,
                                  reason=cr["reason_stalemate"])
            except Exception:  # noqa: BLE001  # noqa: swallow（治理请求失败保留僵局状态）
                qs.append_event(parent_id, {"event": "unit.contract_cr.stalemate",
                                            "cr_id": cr["cr_id"]})
            results.append(saved)
    return results


def process_contract_crs(qs: QuadStore, parent_id: str) -> list[dict]:
    """收集受影响兄弟的审阅响应并推进 CR（批准/拒绝/僵局）。"""
    if not parent_id:
        return []
    parent = qs.load(parent_id)
    for cid in parent.children_ids or []:
        _handle_sibling_review(qs, parent_id, cid)
    return _advance_reviewing_crs(qs, parent_id)


def pending_cr_text(qs: QuadStore, unit_id: str, limit: int = 1200) -> str:
    """给子 Unit 提示其需要审阅的 ContractCR（正向协商通道）。"""
    unit = qs.load(unit_id)
    parent_id = str(unit.parent_id or "")
    if not parent_id:
        return ""
    rows = [cr for cr in qs.list_contract_crs(parent_id)
            if cr.get("status") == "reviewing"
            and unit_id in (cr.get("affected_units") or [])
            and unit_id not in (cr.get("reviews") or {})]
    if not rows:
        return ""
    lines = ["【待审阅的兄弟接口 ContractCR（上限 2 轮）】"]
    for cr in rows[:3]:
        lines.append(
            f"- cr_id={cr.get('cr_id')} round={cr.get('round')} "
            f"接口={cr.get('provider_id')}→{cr.get('consumer_id')}:"
            f"{cr.get('interface_name')} 理由={str(cr.get('reason') or '')[:160]} "
            f"diff={json.dumps(cr.get('diff') or {}, ensure_ascii=False)[:400]}")
    lines.append(
        "如同意/反对，请在当前 Unit 节点写 contract_review_response.json："
        "{\"cr_id\":\"...\",\"decision\":\"approve|reject\",\"reason\":\"...\"}；"
        "也可提交自己的 ContractCR（contract_cr.json，含 diff + 理由）。")
    return "\n".join(lines)[:limit]


def _artifact_payload(workspace_dir: Path | str | None,
                       artifact: str) -> tuple[dict, bool]:
    """解析产物字段；返回 (待合并字段, 是否应跳过本次发布)。

    有工作区时必须读到真实文件并计算 sha256；文件缺失/读取失败一律跳过，
    等待下次任务验绿，不能把不存在的产物发布成 READY。
    """
    if not artifact:
        return {}, False
    if workspace_dir is None:
        return {"artifact": artifact}, False
    path = Path(workspace_dir) / artifact
    try:
        if not path.is_file():
            return {}, True
        data = path.read_bytes()
    except OSError:  # noqa: swallow（导出产物读不到时跳过该 key，等待下次任务验绿）
        return {}, True
    return {"artifact": artifact,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data)}, False


def _publish_one_export(qs: QuadStore, unit, item: dict,
                        workspace_dir: Path | str | None,
                        producer_task: str) -> dict | None:
    """校验并发布单条导出承诺；不满足发布条件时返回 None。"""
    key = str(item.get("key") or "").strip()
    if not key:
        return None
    port = normalize_port(item.get("port") or item)
    if port["producer_task"] and producer_task != port["producer_task"]:
        return None
    problems = validate_port_artifact(port, workspace_dir)
    # 旧自由文本 export 保持兼容：没有 typed interface 时仍可由整 Unit
    # 验绿发布；一旦声明 typed port，就必须真校验，不能假 READY。
    if problems and (port["interface"] or port["kind"] != "text"):
        return None
    artifact = str(item.get("artifact") or port["artifact"] or "").strip()
    extra, skip = _artifact_payload(workspace_dir, artifact)
    if skip:
        return None
    payload: dict = {"unit_id": unit.unit_id, "key": key,
                     "port": port, "port_sha256": port_fingerprint(port),
                     "version": port["version"],
                     "producer_task": producer_task}
    payload.update(extra)
    return qs.publish_export(
        unit.unit_id, key, payload,
        consumer_ids=list(item.get("consumers") or []), status="ready")


def publish_unit_exports(qs: QuadStore, unit, workspace_dir: Path | str | None = None,
                         *, producer_task: str = "") -> list[dict]:
    """把 Unit 已验绿的承诺接口发布到 LCA contracts/exports/<key>（READY）。"""
    promises = list((unit.inherit_context or {}).get("export_promises") or [])
    if not promises:
        return []
    published = []
    for item in promises:
        if not isinstance(item, dict):
            continue
        record = _publish_one_export(qs, unit, item, workspace_dir, producer_task)
        if record is not None:
            published.append(record)
    return published


def _dep_record_version_ok(dep: dict, record: dict) -> bool:
    """校验已 READY 的导出记录满足声明的版本/端口指纹约束。"""
    expected = str(dep.get("expected_version") or "")
    actual = str((record.get("payload") or {}).get("version")
                 or record.get("version") or "")
    if expected and actual != expected:
        return False
    expected_port = str(dep.get("expected_port_sha256") or "")
    actual_port = str((record.get("payload") or {}).get("port_sha256") or "")
    return not (expected_port and actual_port != expected_port)


def _one_dep_satisfied(qs: QuadStore, unit, dep_id: str, dep: dict) -> bool:
    """单个消费声明对应的导出是否 READY 且版本/指纹匹配。"""
    record = qs.export_ready(dep_id, str(dep.get("key") or ""), unit.unit_id)
    return record is not None and _dep_record_version_ok(dep, record)


def ready_export_payloads(qs: QuadStore, unit) -> list[dict]:
    """已 READY 且版本/指纹匹配的导出载荷（artifact/sha256/port）。

    此前调度只用 READY 解除等待，不把产物路径与指纹给消费者——
    消费者只知道"可以开工了"，不知道产物在哪。现在推进安全点把
    本清单注入 inherit_context.ready_exports，prompt 直接可见。
    """
    out = []
    for dep in ((unit.inherit_context or {}).get("export_deps") or []):
        if not isinstance(dep, dict):
            continue
        dep_id = str(dep.get("from") or "")
        record = qs.export_ready(dep_id, str(dep.get("key") or ""),
                                 unit.unit_id)
        if record is None or not _dep_record_version_ok(dep, record):
            continue
        payload = dict(record.get("payload") or {})
        out.append({
            "from": dep_id, "key": str(dep.get("key") or ""),
            "artifact": str(payload.get("artifact") or ""),
            "sha256": str(payload.get("sha256") or ""),
            "bytes": payload.get("bytes"),
            "version": str(payload.get("version") or ""),
            "port_sha256": str(payload.get("port_sha256") or ""),
            "producer_task": str(payload.get("producer_task") or ""),
        })
    return out


def export_dep_satisfied(qs: QuadStore, unit, dep_id: str) -> bool:
    """早发布消费：unit 对 dep_id 的承诺接口全部 READY 即可提前解除等待。"""
    deps = [x for x in ((unit.inherit_context or {}).get("export_deps") or [])
            if isinstance(x, dict) and str(x.get("from") or "") == str(dep_id)]
    if not deps:
        return False
    return all(_one_dep_satisfied(qs, unit, dep_id, dep) for dep in deps)


__all__ = [
    "MAX_CR_ROUNDS", "build_bundle", "finalize_contracts",
    "ready_export_payloads", "submit_contract_cr",
    "resolve_contract_cr", "process_contract_crs", "pending_cr_text",
    "publish_unit_exports", "export_dep_satisfied", "cr_id_for",
]
