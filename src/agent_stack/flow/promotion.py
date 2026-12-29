"""叶子提升协议（B4-r3，规格 B13 修订版 + §5.10 细化）。

Workstream 证明过大（修复/升级耗尽仍失败，ADaPT 语义）→ 提升为子 Topic
再递归。这不是原地改类型，而是一次身份与责任边界迁移，走 durable intent：

    prepared（落盘）→ 建子容器（盖章 unit_id/depth/root）→ 入册/退役/改写
    ws → committed（线性化提交点）
    任何一步崩溃：reconcile 扫 promotion/*.json —— 子容器已在 → rollforward
    （幂等补齐盖章/名册/ws 标记 → committed）；子容器没建 → abort。

fail-closed 闸（先于一切 durable 写）：
  - 深度闸：child.depth = parent.depth+1 ≤ 树 max_depth（生产默认 1 →
    promotion 必拒——负向测试钉死；深度放开只在 depth_override 树）。
  - 契约闸：带契约 pin 的叶子必须附 §5.10 细化提案（refines={key:
    {guarantee, assumes}}，父 planner 生产、程序裁决）：对每个 pin key 读
    当前契约跑 refines_check（方向序写死：guarantee 强化=compat(原g,新g)；
    assume 弱化=compat(新a,原a)）——缺提案或方向违反 → 拒。
  - quiescent 闸：会话未静默拒绝提升（先停再迁）。
  - roster 闸：ws 不在 parent 名册 → 拒（不能退役一个不入册的单元）。

触发接线：legacy 触发点随旧引擎删除；现役接线在文件末尾的 Quad 原生
promote_failed_children（quad_runner._waiting_children 收口时调用，
unit.adapt_promotion 默认开、每父级终身有界）。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from agent_stack.contracts import WorkstreamState
from agent_stack.flow.plan_check import refines_check
from agent_stack.ports.state import JsonState
from agent_stack.store.topic import now as _now

DIR = "promotion"
COMMITTED_EVENT = "unit.promotion"


def _dir(bb_root) -> Path:
    return Path(bb_root) / DIR


def _state(bb_root) -> JsonState:
    return JsonState(_dir(bb_root))


def write_intent(bb_root, intent: dict) -> bool:
    return _state(bb_root).write(
        f"{intent['promotion_id']}.json", intent)


def read_intents(bb_root) -> list[dict]:
    d = _dir(bb_root)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.json")):
        try:
            row = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（坏 intent 跳过：崩溃矩阵只处理可读账，坏账留盘供审计不阻塞其余）
            continue
        if isinstance(row, dict) and row.get("promotion_id"):
            out.append(row)
    return out


def _plan_goal(store, parent_name: str, part: str) -> str:
    """原叶子目标：unit_plan 的 units[] 里按 part 找 goal，缺失退 part 名。"""
    p = store.dir(parent_name) / "unit_plan.json"
    try:
        plan = json.loads(p.read_text(encoding="utf-8"))
        for u in (plan.get("units") or []):
            if isinstance(u, dict) and str(u.get("name") or "") == part:
                return str(u.get("goal") or part)[:300]
    except Exception:  # noqa: BLE001  # noqa: swallow（计划读不动退 ws 名：目标描述降级不阻断协议）
        pass
    return part


def _free_name(store, base: str) -> str:
    name, i = base, 2
    while store.exists(name):
        name = f"{base}-{i}"
        i += 1
    return name


def _apply(store, intent: dict) -> None:
    """intent 的全部副作用（幂等，崩溃重放安全）。"""
    parent_name = str(intent["parent_topic_id"])
    child = str(intent["child_topic_id"])
    parent = store.load(parent_name)
    # ② 子容器（已存在=重放，补盖章同样幂等）
    if not store.exists(child):
        store.create(child, str(intent["target_goal"]), parent.tag)
    store.set_phase(child, store.load(child).phase,
                    unit_id=str(intent["child_unit_id"]),
                    depth=int(intent["child_depth"]),
                    root_topic_id=str(parent.root_topic_id
                                      or parent.unit_id or parent_name))
    # ③ parent 名册：退役原单元（留审计）+ 子容器入册（同序位接棒）
    store.roster_retire(parent_name, str(intent["origin_unit_id"]),
                        superseded_by=child)
    store.roster_add(parent_name, {
        "unit_id": str(intent["child_unit_id"]),
        "unit_kind": "topic",
        "required_for_join": True,
        "order_key": str(intent.get("order_key") or ""),
        "created_seq": int(intent.get("created_seq") or 0)})
    # ④ 原 ws：终态 + 血统留痕
    store.update_workstream(parent_name, str(intent["origin_workstream_id"]),
                            state=WorkstreamState.CANCELLED.value,
                            evidence=f"promoted → {child}",
                            promoted_to_topic_id=child)
    # ⑤ parent children 追加 + total_units 单调计数（创建即计）
    t = store.load(parent_name)
    kids = [str(c) for c in (t.children or [])]
    if child not in kids:
        store.set_phase(parent_name, t.phase, children=[*kids, child],
                        total_units=int(t.total_units or 0) + 1)


def _refines_problems(bb, pins: dict, refines: dict) -> tuple[dict, list[str]]:
    """对每个契约 pin key 跑 refines_check（§5.10 方向序写死）。

    pins 的键是 dispatch 冻结时的 JSON 串（json.dumps(canonical key)）；
    读当前契约走 bb.read_current（缺失/损坏 → 该键 fail-closed 记问题，
    不静默放行）。返回 (逐键结果 {key: "ok"|违规串}, 违规清单)。
    """
    out: dict = {}
    problems: list[str] = []
    for key_str in sorted(str(k) for k in pins):
        proposal = refines.get(key_str) or refines.get(str(key_str))
        if not isinstance(proposal, dict):
            out[key_str] = "missing_proposal"
            problems.append(f"{key_str}:missing_proposal")
            continue
        try:
            raw = json.loads(key_str)
        except ValueError:
            raw = key_str
        try:
            cur = bb.read_current(raw)
        except Exception:  # noqa: BLE001  # noqa: swallow（当前契约读不动=状态不明，fail-closed 记问题不猜测）
            cur = None
        if cur is None:
            out[key_str] = "no_current"
            problems.append(f"{key_str}:no_current")
            continue
        old_g = cur.get("guarantees") if isinstance(cur, dict) \
            else getattr(cur, "guarantees", None)
        old_a = cur.get("assumes") if isinstance(cur, dict) \
            else getattr(cur, "assumes", None)
        bad = refines_check(old_g, proposal.get("guarantee"),
                            old_a, proposal.get("assumes"))
        if bad:
            out[key_str] = ";".join(bad)[:120]
            problems.extend(f"{key_str}:{x}" for x in bad)
        else:
            out[key_str] = "ok"
    return out, problems


def _resolve_refines(ws, bb, refines) -> tuple[dict, str | None]:
    """契约 pin 细化提案裁决。返回 (refine_out, fail_code)；fail_code 非 None
    表示应拒绝提升（与原 promote 内联分支的返回码一致）。"""
    pins = getattr(ws, "contract_pins", None) or {}
    if not pins:
        return {}, None
    # §5.10 细化提案流（B4-r2）：带契约 pin 的叶子必须附 refines 提案
    # {key: {"guarantee":…, "assumes":…}}——程序对每个 pin key 读当前
    # 契约跑 refines_check（方向序写死在 plan_check）；缺提案或方向
    # 违反 → 拒。提案由父 planner 生产（提升决策点），程序只裁决。
    if not refines:
        return {}, "contract_refinement_required"
    if bb is None:
        return {}, "blackboard_unavailable"
    refine_out, problems = _refines_problems(bb, pins, refines)
    if problems:
        return {}, "refines_violation:" + ";".join(problems)[:140]
    return refine_out, None


def _reuse_existing_intent(store, bb_root, uid: str) -> tuple[bool, str]:
    """重入幂等：该单元已有在途/已提交 intent 时续做或返回。
    返回 (handled, child_topic_id)；无匹配 intent 时 handled=False。"""
    for it in read_intents(bb_root):
        if str(it.get("origin_unit_id") or "") != uid \
                or str(it.get("state")) not in ("prepared", "committed"):
            continue
        if it.get("state") == "committed":
            return True, str(it["child_topic_id"])
        _apply(store, it)
        it["state"] = "committed"
        write_intent(bb_root, it)
        return True, str(it["child_topic_id"])
    return False, ""


def promote(store, bb_root, parent_name: str, ws, *, depth_cap: int,
            quiescent: bool = True, by: str = "unit",
            bb=None, refines: dict | None = None) -> tuple[bool, str]:
    """提升一个叶子为子容器。返回 (ok, child_name 或 reason_code)。

    fail-closed 闸全过才落 prepared intent；intent 落盘后的每一步崩溃由
    reconcile 续做/回滚（promote 本身可安全重入：同 ws 已提升 → 幂等返回）。
    """
    parent = store.load(parent_name)
    uid = str(getattr(ws, "unit_id", "") or "")
    if not uid:
        return False, "ws_unit_id_missing"
    if str(getattr(ws, "promoted_to_topic_id", "") or ""):
        return True, str(ws.promoted_to_topic_id)
    if not quiescent:
        return False, "session_not_quiescent"
    refine_out, refine_error = _resolve_refines(ws, bb, refines)
    if refine_error is not None:
        return False, refine_error
    if int(getattr(parent, "depth", 0) or 0) + 1 > int(depth_cap):
        return False, "depth_cap"
    entries = {str(e.get("unit_id")): e
               for e in (parent.roster or []) if isinstance(e, dict)}
    entry = entries.get(uid)
    if entry is None:
        return False, "ws_not_in_roster"
    # 重入幂等：该单元已有在途/已提交 intent → 续做或返回，绝不建第二个子容器
    handled, existing_child = _reuse_existing_intent(store, bb_root, uid)
    if handled:
        return True, existing_child
    child = _free_name(store, f"{ws.id}-sub")
    intent = {
        "promotion_id": uuid.uuid4().hex[:12],
        "parent_topic_id": parent_name,
        "origin_workstream_id": str(ws.id),
        "origin_unit_id": uid,
        "child_topic_id": child,
        "child_unit_id": uuid.uuid4().hex,
        "child_depth": int(getattr(parent, "depth", 0) or 0) + 1,
        "target_goal": _plan_goal(store, parent_name, str(ws.part or ws.id)),
        "order_key": str(entry.get("order_key") or ""),
        "contract_refines": refine_out,
        "state": "prepared",
        "created_seq": len(entries) + 1,
        "by": str(by),
        "created_at": _now(),
    }
    if not write_intent(bb_root, intent):
        return False, "intent_not_durable"
    _apply(store, intent)
    intent["state"] = "committed"
    write_intent(bb_root, intent)
    store.append_event(parent_name, {
        "event": COMMITTED_EVENT, "promotion_id": intent["promotion_id"],
        "from": str(ws.id), "to": child})
    store.append_event(child, {
        "event": "unit.promoted", "promotion_id": intent["promotion_id"],
        "from": str(ws.id), "goal": intent["target_goal"]})
    return True, child


def reconcile(bb_root, store) -> list[str]:
    """崩溃矩阵：prepared intent 逐条——子容器在 → rollforward committed；
    不在 → abort（无副作用，清理=标记不留孤儿）。返回处理的 intent id。"""
    done: list[str] = []
    for it in read_intents(bb_root):
        st = str(it.get("state") or "")
        if st in ("committed", "aborted"):
            continue
        pid = str(it["promotion_id"])
        done.append(pid)
        if store.exists(str(it.get("child_topic_id") or "")):
            _apply(store, it)
            it["state"] = "committed"
        else:
            it["state"] = "aborted"
            it["verdict"] = "no_child"
        write_intent(bb_root, it)
    return done


def view(bb_root) -> list[dict]:
    """promotion intent 现状（观测用）。"""
    return sorted(read_intents(bb_root),
                  key=lambda x: str(x.get("created_at") or ""))


# ── Quad 原生提升（现役接线）────────────────────────────────────────────
# 上面的 promote() 是 legacy workstream→子 Topic 协议，引擎删除后无调用方；
# Quad 的等价语义：修复耗尽的失败叶子不直接判父级部分交付，而是提升为
# 同父级下的新子 Unit（full 模式强制再拆），原失败分支退役留痕。
# 有界：每父级终身至多 max_promotions 次；确定性 id 保证崩溃重入幂等。

QUAD_MAX_PROMOTIONS_PER_PARENT = 2


def _quad_promotion_id(failed_id: str) -> str:
    return f"promo-{failed_id}"


def _count_promoted_prior(parent, store) -> int:
    prior = 0
    for cid in parent.children_ids or []:
        try:
            row = store.load(cid)
        except Exception:  # noqa: BLE001  # noqa: swallow（坏子记录不计入提升配额，调度层另行隔离）
            continue
        if str((row.inherit_context or {}).get("promotion_of") or ""):
            prior += 1
    return prior


def _promotion_eligible(failed, parent_id: str) -> bool:
    """仅直接父级下、FAILED、无子节点、未被替代/退役且非 direct 的叶子。"""
    return (failed.parent_id == parent_id and failed.phase == "FAILED"
            and not failed.children_ids and not failed.superseded_by
            and failed.control_state != "retired"
            and str(failed.execution_mode or "") != "direct")


def _promotion_raw(failed, fid: str, new_id: str) -> dict:
    """构造提升子 Unit 的 create_children 原始记录。"""
    spec = dict(failed.spec or {})
    return {
        "unit_id": new_id,
        "name": new_id,
        "goal": failed.goal,
        "kind": spec.get("kind") or "",
        "agent": spec.get("agent") or "",
        "deliverable": spec.get("deliverable") or "",
        "acceptance": spec.get("acceptance") or "",
        "interface": spec.get("interface") or "",
        "write_set": list(spec.get("write_set") or []),
        "budget_share": spec.get("budget_share"),
        "shape": "promotion",
        "constraints": {
            "promotion_of": fid,
            "promotion_failure_reason":
                str(failed.failure_reason or "")[:500],
            "promotion_directive": (
                "原叶子修复耗尽仍失败，证明粒度过大：本 Unit 必须"
                "先拆成更小的可独立交付子目标再执行，不得原样重试。"),
        },
    }


def _get_or_create_promoted(store, parent_id: str, failed, fid: str,
                            new_id: str, max_units: int):
    """幂等获取提升子 Unit：已存在则续做，否则新建并强制 full 模式。"""
    existing = None
    try:
        existing = store.load(new_id)
    except Exception:  # noqa: BLE001  # noqa: swallow（不存在即新建；存在走幂等续做）
        existing = None
    if existing is not None:
        return existing
    raw = _promotion_raw(failed, fid, new_id)
    made = store.create_children(parent_id, [raw], append=True,
                                max_units=max_units)
    existing = made[0]
    # full 模式：强制走探索→宏观拆分，不许 direct 原样重试。
    return store.update(new_id, expected_rev=existing.rev,
                       execution_mode="full")


def _retire_failed_leaf(store, fid: str, new_id: str) -> None:
    """退役原失败分支（终态只放行退役类字段）；崩溃重入时补齐。"""
    fresh = store.load(fid)
    if not fresh.superseded_by:
        store.update(fid, expected_rev=fresh.rev,
                     superseded_by=new_id, control_state="retired")


def _promote_failed_leaf(store, parent_id: str, fid: str,
                         max_units: int) -> dict | None:
    """提升单个失败叶子。跳过（读不到/不符合条件）返回 None；成功返回
    {"from": fid, "to": new_id}。"""
    try:
        failed = store.load(fid)
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到的失败叶子不提升，不猜状态）
        return None
    if not _promotion_eligible(failed, parent_id):
        return None
    new_id = _quad_promotion_id(fid)
    _get_or_create_promoted(store, parent_id, failed, fid, new_id,
                            max_units)
    _retire_failed_leaf(store, fid, new_id)
    store.append_event(parent_id, {
        "event": COMMITTED_EVENT, "from": fid, "to": new_id,
        "kind": "quad_failed_leaf"})
    store.append_event(new_id, {
        "event": "unit.promoted", "from": fid, "goal": failed.goal})
    return {"from": fid, "to": new_id}


def promote_failed_children(store, parent_id: str, failed_ids: list[str], *,
                            max_promotions: int = QUAD_MAX_PROMOTIONS_PER_PARENT,
                            max_units: int = 0) -> list[dict]:
    """把失败叶子提升为新子 Unit 再拆。返回 [{from,to}]，无可提升返回 []。

    fail-closed：只提升 FAILED、无子节点、未被替代的直接子 Unit；
    direct 模式叶子不提升（已声明小粒度，失败归父级部分交付决策，
    不是粒度过大证据）；超过每父级终身上限的剩余失败叶子不提升。
    """
    parent = store.load(parent_id)
    prior = _count_promoted_prior(parent, store)
    out: list[dict] = []
    for fid in failed_ids:
        if prior + len(out) >= max(0, int(max_promotions)):
            break
        entry = _promote_failed_leaf(store, parent_id, fid, max_units)
        if entry is not None:
            out.append(entry)
    return out
