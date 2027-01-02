"""Quad runner 检查/评审/返工判定辅助（从 quad_runner.py 拆出）。

函数内对 quad_runner 自身编排函数/常量的调用统一经 QuadContext hooks._QR
解析，保证原模块 re-export 与测试 monkeypatch（patch.object(QR, ...)）语义不变。
本文件由 quad_runner.py 原样搬出（逻辑未改）。
"""
from __future__ import annotations

import os
import time

from agent_stack.contracts import FlowAction
from agent_stack.contracts.unit import QuadUnit
from agent_stack.flow import quad_escalation as QE
from agent_stack.flow import attempt_strategy as AS
from agent_stack.flow import feedback_render as FR
from agent_stack.ports import obslog as OBS
from agent_stack.store.topic import now
from agent_stack.flow.quad_context import (  # noqa: F401  再导出：既有引用面不变
    QuadContext,
    QuadInfra,
    _apply_stage_escalation,
    _budgets,
    _ensure_running,
    _metered,
    _reserve_call,
    _settle_reservation,
)
from agent_stack.flow.quad_verdict_rules import (  # noqa: F401  再导出：既有引用面不变（拆分 4）
    _annotate_check_verdict,
    _downgrade_inconsistent_pass,
    _downgrade_low_scores,
)
from agent_stack.flow.quad_plan_views import _node_dir, _write_json, _write_text  # noqa: F401  再导出：既有引用面不变（拆分 3）
from agent_stack.flow.quad_rebuttal import (  # noqa: F401  再导出：既有引用面不变（拆分 4）
    _consume_rebuttal_rulings,
    _pending_rebuttals,
    _rebuttal_material_section,
)
from agent_stack.flow.quad_checker_material import _checker_unit_goal  # noqa: F401  再导出：既有引用面不变（拆分 5）

import agent_stack.flow.quad_runner_planning as _Q_quad_runner_planning


def _primary_producer(models: list[str]) -> str:
    return next((str(model) for model in models if str(model or "").strip()), "")




def _available_model_families() -> set[str]:
    """当前可用模型家族集合（供跨家族盲审默认策略与单家族降级判定）。

    壳把 checker 交给本机 CLI manifest agent 时，闸门判定由该 agent 会话
    执行（见 agents/shell_backend.py），模型网关策略表里的条目根本不参与
    ——能判的家族只有该 agent 声明的 family，单家族降级据此生效。
    """
    try:
        from agent_stack.agents import shell_backend as SB
        ok, manifest = SB.local_cli("checker")
        if ok:
            fam = str(manifest.get("family") or manifest.get("name") or "").strip()
            return {fam} if fam else set()
    except Exception:  # noqa: BLE001  # noqa: swallow（探测失败按原策略表口径继续）
        pass
    try:
        from agent_stack.gateways.model import policy as MP
        rows = MP.entries()
    except Exception:  # noqa: BLE001  # noqa: swallow（策略表不可读时按未知家族处理）
        return set()
    families: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("state") or "ok") in {"no_key", "gone", "unlisted", "dead"}:
            continue
        fam = str(row.get("family") or "").strip()
        if fam:
            families.add(fam)
    return families




def _dispatch_checker(ctx: QuadContext, u: QuadUnit, label: str,
                      material: str, kwargs: dict, *,
                      producer_model: str = "",
                      exclude_family_extra: str = "") -> dict:
    """判位派发：默认单 checker；F1 且 AGENT_STACK_F1_PANEL 开时走面板。

    整合裁决（双裁判二选一）：F1 双裁判主路径是 capability 线的
    规模/degraded 触发 final_review panel（_panel_final_check，默认
    开、缺第二独立家族 fail-closed）；swarm checker_panel 是 opt-in
    拓扑，只在本派发（小交付 F1 / panel infra 回落）与 review_loop
    生效。两条路径在同一尝试内互斥（final_review panel=True 时
    抑制 swarm 面板），不双重烧调用、不出两份终审结论。

    面板额外成员先按预算信封剩余额度少派（spent 已含 _check 预留
    的第 1 次调用），实际额外调用事后记入 root/unit usage 并落
    事件——面板调用计入 topic 预算，不再是账外调用。面板结论
    仍回 _check 走降级/交付闸，不替代确定性评分卡。
    """
    if label != "F1":
        return ctx.checker(material, **kwargs)
    from agent_stack.flow.checker_panel_wiring import (
        f1_panel_mode, panel_allowance, run_panel_dict)
    mode = f1_panel_mode()
    if mode == "off":
        return ctx.checker(material, **kwargs)
    n = max(1, min(7, int(os.environ.get(
        "AGENT_STACK_CHECKER_PANEL_N", "") or 3)
        if str(os.environ.get("AGENT_STACK_CHECKER_PANEL_N", "")).isdigit()
        else 3))
    requested_extra = (2 * n) if mode == "debate" else (n - 1)
    root_usage = ctx.store.load(ctx.root_id).usage or {}
    allowance = panel_allowance(
        caps_calls=int(_budgets(ctx).get("topic_max_calls") or 0),
        spent_calls=int(root_usage.get("calls") or 0),
        requested_extra=requested_extra)

    def judge_dict(text, excl_csv):
        kw = dict(kwargs)
        merged = sorted({x for x in (str(kw.get("exclude_family_extra")
                                          or "").split(",")
                                     + excl_csv.split(",")) if x.strip()})
        if merged:
            kw["exclude_family_extra"] = ",".join(merged)
        return ctx.checker(text, **kw)

    verdict = run_panel_dict(
        judge_dict, material, mode=mode, producer_model=producer_model,
        gate=str(kwargs.get("gate") or "final"),
        exclude_families=exclude_family_extra, allowance=allowance)
    panel_calls = int((verdict.get("effort") or {}).get("panel_calls") or 1)
    extra = max(0, panel_calls - 1)
    if extra:
        ctx.store.adjust_usage(ctx.root_id, calls=extra)
        if u.unit_id != ctx.root_id:
            ctx.store.adjust_usage(u.unit_id, calls=extra)
    panel = (verdict.get("effort") or {}).get("panel") or {}
    ctx.store.append_event(u.unit_id, {
        "event": "unit.checker.panel", "gate": label, "mode": mode,
        "panel_calls": panel_calls, "extra_calls_charged": extra,
        "disagreement_rate": panel.get("disagreement_rate"),
        "budget_capped": bool((panel.get("meta") or {}).get(
            "budget_capped")),
        "allowance": allowance})
    return verdict




def _attempt_fenced(ctx: QuadContext, uid: str, epoch0: int,
                    where: str) -> bool:
    """长调用（checker/task 会话）返回后校验 Unit epoch 未前进。

    恢复/返工路径会递增 epoch 并接管 Unit；旧 attempt 此时复活
    写结果/判定，等于用过期结论覆盖新一轮。epoch 已前进 →
    推进 attempt fence 注册表、落事件、返回 True（调用方拒写）。
    读不到 Unit 按未 fence 处理（后续 CAS/ensure_running 兜底），
    不因一次读失败误杀合法结果。
    """
    try:
        fresh = ctx.store.load(uid)
    except Exception:  # noqa: swallow（读不到不误判 fence，后续写路径自有守卫）
        return False
    if int(fresh.epoch) == int(epoch0):
        return False
    try:
        from agent_stack.flow.attempt_ledger import fence_epoch
        fence_epoch(ctx.topics.dir(ctx.topic), uid, int(fresh.epoch))
    except Exception:  # noqa: swallow（fence 注册失败仍拒写本次结果，事件照落）
        pass
    try:
        ctx.store.append_event(uid, {
            "event": "unit.attempt.fenced", "where": where,
            "stale_epoch": int(epoch0), "current_epoch": int(fresh.epoch)})
    except Exception:  # noqa: swallow（事件落不了不改变拒写结论）
        pass
    return True




def _want_independent_checker(ctx: QuadContext, mode: str,
                              require_independent: bool | None) -> bool:
    """显式参数优先；direct 看 ctx 开关；standard/full 默认要求独立。"""
    if require_independent is not None:
        return bool(require_independent)
    if mode == "direct":
        return bool(getattr(ctx, "require_independent_checker", False))
    return True


def _apply_verify_tier_thresholds(confidence_threshold: float,
                                  evidence_threshold,
                                  tier_policy: dict):
    """verify_tier 阈值只抬不降；与单家族降级阈值取 max。"""
    if tier_policy.get("confidence_threshold") is not None:
        confidence_threshold = max(
            confidence_threshold, float(tier_policy["confidence_threshold"]))
    if tier_policy.get("evidence_threshold") is not None:
        evidence_threshold = max(
            evidence_threshold or 0.0,
            float(tier_policy["evidence_threshold"]))
    return confidence_threshold, evidence_threshold


def _emit_family_degraded(ctx: QuadContext, u: QuadUnit, label: str,
                          mode: str, families: list,
                          confidence_threshold, evidence_threshold) -> None:
    """单家族降级告警；事件失败不影响检查执行。"""
    try:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.checker.family_degraded", "gate": label,
            "mode": mode,
            "reason": "仅单模型家族可用，跨家族盲审降级为同家族隔离，"
                      "pass 阈值提高（confidence/evidence_coverage ≥0.75）",
            "families": sorted(families),
            "confidence_threshold": confidence_threshold,
            "evidence_threshold": evidence_threshold})
    except Exception:  # noqa: BLE001  # noqa: swallow（降级告警事件失败不影响检查执行）
        pass


def _build_check_kwargs(u: QuadUnit, gate: str, producer_model: str,
                        independent: bool, exclude_family_extra: str,
                        evidence: str, root_id: str) -> dict:
    """组装 checker 调用参数；独立时带额外排除家族与显式证据。"""
    kwargs = {"gate": gate, "producer_model": producer_model,
              "require_independent": independent,
              "avoid_family": not independent,
              "goal": _checker_unit_goal(u, root_id)}
    if independent and exclude_family_extra:
        kwargs["exclude_family_extra"] = exclude_family_extra
    if str(evidence or "").strip():
        # gate_prompt 会把 evidence 放在未被 12000 字截断的“验证证据”节；
        # 关键验收/diff 不能只依赖 material 末尾，否则真实检查者看不到。
        kwargs["evidence"] = str(evidence)
    return kwargs


def _check_policy(ctx: QuadContext, u: QuadUnit, label: str,
                  producer_model: str, require_independent: bool | None,
                  verify_tier: dict | None, exclude_family_extra: str,
                  evidence: str, gate: str):
    """计算盲审独立性、阈值和 checker 调用参数（含降级事件）。"""
    mode = str(getattr(u, "execution_mode", "standard") or "standard")
    families = ctx.hooks.resolve("_available_model_families")()
    single_family = len(families) == 1
    want_independent = _want_independent_checker(
        ctx, mode, require_independent)
    family_degraded = bool(want_independent and single_family)
    independent = want_independent and not family_degraded
    # pass 阈值：降级时双双抬到 0.75；未降级时 confidence 沿用 0.5，
    # evidence_coverage 仅 standard/full（及降级）设 0.5，direct 不加闸。
    confidence_threshold = 0.75 if family_degraded else 0.5
    evidence_threshold = (0.75 if family_degraded
                          else 0.5 if mode != "direct" else None)
    # 验证强度分级（verify_tier）：high 级阈值只抬不降，与
    # family_degraded 取 max——单家族不成为绕过分级的后门；
    # low/standard policy 阈值为 None，口径与分级前完全一致。
    tier_name = str((verify_tier or {}).get("tier") or "")
    tier_policy = (verify_tier or {}).get("policy") or {}
    confidence_threshold, evidence_threshold = \
        _apply_verify_tier_thresholds(
            confidence_threshold, evidence_threshold, tier_policy)
    if family_degraded:
        _emit_family_degraded(
            ctx, u, label, mode, families,
            confidence_threshold, evidence_threshold)
    kwargs = _build_check_kwargs(
        u, gate, producer_model, independent,
        exclude_family_extra, evidence, ctx.root_id)
    return (mode, family_degraded, confidence_threshold,
            evidence_threshold, tier_name, kwargs)




def _merge_check_record(ctx: QuadContext, uid: str, u: QuadUnit, label: str,
                        verdict: dict, infra: bool, passed: bool,
                        count_round: bool, epoch0: int):
    """把判定合并进最新 Unit 记录；返回 (更新后的 u, 是否被 fence 丢弃, streak)。"""
    if _attempt_fenced(ctx, uid, epoch0, f"check.{label}"):
        return None, True, 0
    streak = 0
    for attempt in range(4):
        fresh = ctx.store.load(uid)
        _ensure_running(ctx, fresh)
        rec = dict(fresh.checks)
        rec[label] = verdict
        rounds = dict(fresh.rounds)
        if not infra and not passed and count_round:
            rounds[label] = int(rounds.get(label) or 0) + 1
        fields = {"checks": rec, "rounds": rounds}
        if infra:
            streak = int(fresh.infra_streak or 0) + 1
            fields.update(infra_streak=streak, last_infra_at=now())
        try:
            u = ctx.store.update(uid, expected_rev=fresh.rev, **fields)
            break
        except RuntimeError as exc:
            if "CAS" not in str(exc) or attempt == 3:
                raise
    return u, False, streak




def _record_check_calibration(ctx: QuadContext, uid: str, label: str) -> None:
    # 反馈学习环闭环：账本不再只写不读——停滞评估落事件；校准层
    # 按证据有界自动调委派/调度阈值（样本门槛+幅度上限+留痕+
    # 可回滚，见 flow/calibration.py），调整落事件可追溯。
    try:
        from agent_stack.flow import calibration as CAL
        from agent_stack.flow.attempt_ledger import read_attempts, recommend
        from agent_stack.flow.progress_ledger import assess as _assess
        _rows = [r for r in read_attempts(ctx.topics.dir(ctx.topic))
                 if r.get("record_kind") != "reconciliation"]
        _assess_rows = []
        for r in _rows:
            _ok = bool(r.get("verify_ok")) or str(
                r.get("verdict") or "").lower() in {"pass", "accept"}
            _assess_rows.append({
                "outcome": "pass" if _ok else "fail",
                # 只有失败才携带缺陷指纹；
                "defect_fingerprint": "" if _ok else str(
                    r.get("defect_fingerprint") or r.get("gate") or ""),
            })
        _prog = _assess(_assess_rows)
        if _prog.get("stall"):
            ctx.store.append_event(uid, {
                "event": "unit.progress.stall", "gate": label,
                "action": _prog.get("action"), "reasons": _prog.get("reasons")})
        _rec = recommend(_rows)
        if _rec.get("best_arm"):
            ctx.store.append_event(uid, {
                "event": "unit.calibration.advisory", "gate": label,
                "best_arm": _rec.get("best_arm"), "note": _rec.get("note")})
        _tuned = CAL.tune(_rows)
        if _tuned.get("changed"):
            ctx.store.append_event(uid, {
                "event": "unit.calibration.tuned", "gate": label,
                "changes": _tuned.get("changes"),
                "reason": _tuned.get("reason"),
                "version": _tuned.get("version")})
    except Exception:  # noqa: BLE001  # noqa: swallow（学习环失败不阻断判定，阈值保持上次值）
        pass




def _record_check_feedback(ctx: QuadContext, uid: str, label: str, u: QuadUnit,
                           mode: str, verdict: dict, passed: bool, infra: bool,
                           tier_name: str, started: float, meter: dict,
                           epoch0: int, _defect_fp: str) -> None:
    """attempt 账本 + 反馈学习环（失败不阻断判定）。"""
    try:
        from agent_stack.flow.attempt_ledger import append_attempt
        append_attempt(ctx.topics.dir(ctx.topic), {
            "arm": "quad_adaptive", "unit_id": uid, "gate": label,
            "kind": "checker", "model": verdict.get("auditor_model") or "",
            "model_family": verdict.get("auditor_family") or "",
            "execution_mode": mode, "verdict": verdict.get("verdict") or "",
            "shape": str((u.spec or {}).get("shape") or ""),
            "calls": int(meter.get("model_calls") or 0),
            "tokens_in": int(meter.get("tokens_in") or 0),
            "tokens_out": int(meter.get("tokens_out") or 0),
            "wall_s": round(time.monotonic() - started, 3),
            "confidence": verdict.get("confidence"),
            "evidence_coverage": verdict.get("evidence_coverage"),
            "verify_tier": tier_name,
            "defect_fingerprint": _defect_fp,
            "verify_ok": passed, "rework": not passed and not infra,
            "epoch": epoch0,
            "spec": u.spec or {}})
    except Exception:  # noqa: swallow（attempt 账本失败不阻断判定落盘）
        pass
    _record_check_calibration(ctx, uid, label)




def _check_with_rebuttal(ctx: QuadContext, u: QuadUnit,
                         material: str) -> str:
    # 申辩复核段：待复核申辩结构化注入 checker 材料（独立段落，
    # 不改材料装配主线）。无 pending 时 material 逐字节不变。
    section = _rebuttal_material_section(_pending_rebuttals(ctx, u.unit_id))
    if not section:
        return material
    return str(material or "") + section




def _check_apply_rebuttals(ctx: QuadContext, u: QuadUnit,
                           verdict: dict) -> dict:
    verdict = verdict if isinstance(verdict, dict) else {}
    # 申辩裁决消费：withdrawn 的缺陷从 issues 摘除（checker 已判
    # 不成立），upheld 保留；裁决本身不改 verdict、不放行。
    # pending 必须在 consume 清理前快照，内容键摘除靠它。
    pending_before = _pending_rebuttals(ctx, u.unit_id)
    verdict = _consume_rebuttal_rulings(ctx, u, verdict)
    withdrawn = {r["defect_id"] for r in
                 (verdict.get("rebuttal_rulings") or [])
                 if isinstance(r, dict) and r.get("ruling") == "withdrawn"}
    if withdrawn and isinstance(verdict.get("issues"), list):
        # 按 defect_id 或内容键摘除：checker 本轮产出的 issues 通常
        # 不带 defect_id（控制面事后分配），只靠 id 摘除等于靠模型
        # 自觉不重列；pending 记录带 where/what/fix 内容键兜底。
        withdrawn_keys = {
            FR.defect_content_key(r) for r in
            pending_before
            if str(r.get("defect_id") or "") in withdrawn
            and (r.get("where") or r.get("what"))}
        verdict = {**verdict, "issues": [
            d for d in verdict["issues"]
            if not (isinstance(d, dict) and (
                str(d.get("defect_id") or "") in withdrawn
                or FR.defect_content_key(d) in withdrawn_keys))]}
    return verdict




def _anchor_check_defects(ctx: QuadContext, u: QuadUnit, label: str,
                          material: str, evidence: str,
                          verdict: dict) -> dict:
    """缺陷 where 可定位性接线：路径不在材料+证据中的缺陷标 anchor_unverified。

    此前 ops.checker.defect_anchors 无生产调用方，编造的 file:line 只要
    where/fix 非空就是 actionable 必修，生产者去改不存在的地方白烧一轮。
    现在标记者在 feedback_render 降为待补证（vague），不进必修、不烧
    返工轮次（vague 退款有界）；判定本身不改 verdict、不放行。
    """
    if not isinstance(verdict, dict):
        return verdict
    try:
        from agent_stack.ops import checker as _CHK
        unanchored = _CHK.defect_anchors(
            str(material or "") + "\n" + str(evidence or ""), verdict)
    except Exception:  # noqa: swallow（锚点核验失败不阻断判定，按原缺陷走）
        return verdict
    if not unanchored:
        return verdict
    bad = {str(x.get("where") or "") for x in unanchored}
    out = dict(verdict)
    for key in ("issues", "defects"):
        rows = out.get(key)
        if isinstance(rows, list):
            out[key] = [
                ({**d, "anchor_unverified": True}
                 if isinstance(d, dict)
                 and str(d.get("where") or "").strip() in bad else d)
                for d in rows]
    ctx.store.append_event(u.unit_id, {
        "event": "unit.rework.defect_anchor_unverified", "gate": label,
        "wheres": sorted(bad)[:12],
        "note": "where 路径未出现在检查材料/证据中，降为待补证不进必修"})
    return out


def _anchor_retry_material(material: str, unanchored: list[dict]) -> str:
    """锚点复核材料：列出材料外定位，要求 checker 补锚或撤回该缺陷。"""
    wheres = [str(x.get("where") or "") for x in (unanchored or [])
              if str(x.get("where") or "").strip()]
    lines = [
        "",
        "## 锚点复核（上一轮某些缺陷的 where 在材料/证据中定位不到）",
        "下列位置在材料里找不到对应文件：",
        *[f"- {w}" for w in wheres[:8]],
        "请重新输出**完整**的判定 JSON：把对应 defect 的 where 改成材料里真实存在的"
        " 文件:行号 / 段落标题 / 原文片段（不要编造），或撤回该 defect"
        "（不再列入 defects 并在 reasons 说明）；其余结论保持与本轮材料一致。",
    ]
    return str(material or "") + "\n".join(lines) + "\n"


def _anchor_retry_once(ctx: QuadContext, u: QuadUnit, label: str,
                       material: str, evidence: str, kwargs: dict,
                       verdict: dict, *, producer_model: str = "",
                       exclude_family_extra: str = "") -> tuple[dict, bool]:
    """有界补锚复核（至多一次）：where 失配时要求 checker 补锚或撤回。

    依据「缺陷锚点必须能在材料中定位」与信息瀑布实验（只基于证据判断）。
    F1 / 带 panel 的判定不重试（避免重烧一次面板）；重试失败或 infra 时保留
    首轮结果，后续 `_anchor_check_defects` 仍会把未验锚点降为待补证。
    """
    if label == "F1" or not isinstance(verdict, dict):
        return verdict, False
    if verdict.get("infra") or verdict.get("panel"):
        return verdict, False
    try:
        from agent_stack.ops import checker as _CHK
        unanchored = _CHK.defect_anchors(
            str(material or "") + "\n" + str(evidence or ""), verdict)
    except Exception:  # noqa: swallow（锚点预检失败交回原流程，不阻断）
        return verdict, False
    if not unanchored:
        return verdict, False
    wheres = [str(x.get("where") or "") for x in unanchored][:8]
    try:
        retried = _dispatch_checker(
            ctx, u, label, _anchor_retry_material(material, unanchored),
            kwargs, producer_model=producer_model,
            exclude_family_extra=exclude_family_extra)
    except Exception as exc:  # noqa: BLE001 # noqa: swallow（重试失败保留首轮结果）
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.defect_anchor_retry", "gate": label,
            "wheres": wheres, "recovered": False,
            "why": f"{type(exc).__name__}: {exc}"[:200]})
        return verdict, False
    ok = isinstance(retried, dict) and not retried.get("infra")
    ctx.store.append_event(u.unit_id, {
        "event": "unit.rework.defect_anchor_retry", "gate": label,
        "wheres": wheres, "recovered": bool(ok)})
    if not ok:
        return verdict, False
    out = dict(retried)
    out["anchor_retry"] = {"wheres": wheres, "recovered": True}
    return out, True


def _check_normalize(verdict: dict, *, family_degraded: bool,
                     tier_name: str, verify_tier: dict | None,
                     confidence_threshold, evidence_threshold):
    infra = bool(verdict.get("infra")) or str(
        verdict.get("verdict") or "").lower() == "error"
    passed = ((not infra)
              and str(verdict.get("verdict") or "").lower() in {"pass", "accept"})
    verdict = _annotate_check_verdict(
        verdict, family_degraded=family_degraded, tier_name=tier_name,
        verify_tier=verify_tier)
    verdict, passed = _downgrade_inconsistent_pass(verdict, passed)
    verdict, passed = _downgrade_low_scores(
        verdict, passed, family_degraded=family_degraded,
        confidence_threshold=confidence_threshold,
        evidence_threshold=evidence_threshold)
    return verdict, passed, infra




def _check_defect_fp(verdict: dict, *, passed: bool, infra: bool,
                     label: str) -> str:
    if passed or infra:
        return ""
    issues = verdict.get("issues")
    issue_text = "；".join(
        f"{d.get('where', '')}: {d.get('what', '')}"
        for d in (issues or []) if isinstance(d, dict))
    reason_text = "；".join(str(x) for x in (verdict.get("reasons") or []))
    basis = issue_text or reason_text or label
    return AS.fingerprint(basis)




def _check_report(ctx: QuadContext, uid: str, u: QuadUnit, label: str,
                  verdict: dict, *, passed: bool, infra: bool, mode: str,
                  family_degraded: bool, streak: int, tier_name: str,
                  started: float, meter: dict, epoch0: int,
                  defect_fp: str) -> None:
    _record_check_feedback(ctx, uid, label, u, mode, verdict, passed, infra,
                           tier_name, started, meter, epoch0, defect_fp)
    ctx.store.append_event(uid, {"event": f"check.{label}",
                                 "passed": passed, "infra": infra,
                                 "reasons": list(verdict.get("reasons") or [])[:6]})
    # 结构化检查判定事件（obslog）：infra 判定抬 WARNING 默认可见；
    # reasons 原文只留账本，日志只记判定形状供聚合。
    OBS.log_event(OBS.get_logger(__name__), "quad.check.verdict",
                  level=OBS.WARNING if infra else OBS.INFO,
                  topic=ctx.topic, unit_id=uid, gate=label,
                  passed=passed, infra=infra, mode=mode,
                  family_degraded=family_degraded)
    OBS.counter("quad_check_verdicts",
                {"gate": label,
                 "verdict": "infra" if infra else "pass" if passed else "reject"})
    if infra and streak >= ctx.infra_pause_streak:
        raise QuadInfra(f"{label} checker 连续基础设施失败 {streak} 次")




def _prior_defects_section(u: QuadUnit, label: str) -> tuple[str, list[dict]]:
    """上一轮缺陷原始记录（checker 跨轮记忆）：防 target drift，且只带证据不带结论。

    此前 checker 每轮全量重审、看不到上轮缺陷，旧问题修完新问题
    不断产生无机制抑制。现在把上轮 actionable 缺陷作为受保护小节
    放进 evidence 头部（不被材料装配省略），要求逐条标注
    fixed/persistent；控制面另行按内容键确定性算收敛指标。

    防信息瀑布（引用 Anthropic 多 agent 治理实验的 quotes-only）：只列
    上一轮的**位置与现象**（原始记录），不再带上轮的 severity/fix 结论；
    严重度与修复方式要求本轮按材料独立判断，防止后来者照抄前轮判断。
    """
    prior = (u.checks or {}).get(label) or {}
    issues = [d for d in (prior.get("issues") or prior.get("defects") or [])
              if isinstance(d, dict) and (d.get("where") or d.get("what"))]
    if not issues:
        return "", []
    annotated = FR.annotate_defects(
        {"issues": issues}, gate=label,
        round_no=max(0, int((u.rounds or {}).get(label) or 1) - 1))
    lines = ["## 上一轮缺陷原始记录（只列位置与现象，逐条核对 fixed/persistent）",
             "以下是上一轮检查者记录的原始缺陷（位置 + 现象），不含严重度与修复建议；"
             "请按本轮材料**独立判断**严重度与修法，不要照抄上轮结论。"
             "已修的不要再列入 defects；仍在的列入 defects 并在 "
             "prior_defect_status 标 persistent；认为上轮缺陷不成立的填 "
             "withdrawn 并在 note 写理由。"]
    for d in annotated[:12]:
        lines.append(
            f"- [{d['defect_id']}] {d.get('where') or '（无位置）'}："
            f"{d.get('what') or ''}")
    return "\n".join(lines) + "\n\n", annotated


def _convergence_metrics(prior: list[dict], verdict: dict) -> dict:
    """确定性收敛指标：按缺陷内容键算 fixed/persistent/new。"""
    prior_keys = {FR.defect_content_key(d) for d in prior}
    current = [d for d in (verdict.get("issues") or [])
               if isinstance(d, dict) and (d.get("where") or d.get("what"))]
    current_keys = {FR.defect_content_key(d) for d in current}
    return {
        "prior": len(prior_keys),
        "fixed": len(prior_keys - current_keys),
        "persistent": len(prior_keys & current_keys),
        "new": len(current_keys - prior_keys),
    }


def _check(ctx: QuadContext, u: QuadUnit, label: str, gate: str,
           material: str, producer_model: str = "", *,
           exclude_family_extra: str = "",
           require_independent: bool | None = None,
           evidence: str = "",
           count_round: bool = True,
           verify_tier: dict | None = None,
           stage: str = "",
           same_error_streak: int = 0) -> tuple[dict, bool, bool]:
    _ensure_running(ctx, u)
    u = ctx.store.load(u.unit_id)
    epoch0 = int(u.epoch)
    esc_model = ""
    if stage:
        escalation = _apply_stage_escalation(
            ctx, stage, same_error_streak, unit_id=u.unit_id, dynamic=True)
        esc_model = str(escalation.get("model") or "")
    # 上一轮缺陷 + 待复核申辩放 evidence 头部（受保护节，不被材料12K 章节装配省略）；
    prior_section, prior_defects = _prior_defects_section(u, label)
    rebuttal_section = _rebuttal_material_section(
        _pending_rebuttals(ctx, u.unit_id))
    evidence = prior_section + rebuttal_section + str(evidence or "")
    (mode, family_degraded, confidence_threshold, evidence_threshold,
     tier_name, kwargs) = _check_policy(
        ctx, u, label, producer_model, require_independent, verify_tier,
        exclude_family_extra, evidence, gate)
    if stage and esc_model:
        kwargs["escalation_model"] = esc_model
    # 预留紧贴派发：预留与 try 之间不再有可抛错的裸奔窗口泄漏租约。
    reservation = _reserve_call(ctx, u, label)
    started = time.monotonic()
    meter: dict = {}
    verdict = None
    anchor_retried = False
    try:
        with _metered() as meter:
            verdict = _dispatch_checker(ctx, u, label, material, kwargs,
                                        producer_model=producer_model,
                                        exclude_family_extra=exclude_family_extra)
            verdict, anchor_retried = _anchor_retry_once(
                ctx, u, label, material, evidence, kwargs, verdict,
                producer_model=producer_model,
                exclude_family_extra=exclude_family_extra)
    except Exception as exc:
        raise QuadInfra(f"{label} checker 没跑成：{type(exc).__name__}: {exc}") from exc
    finally:
        _settle_reservation(ctx, u, reservation,
                            active_s=time.monotonic() - started,
                            meter=meter, result=verdict)
    if anchor_retried:
        try:
            ctx.store.adjust_usage(ctx.root_id, calls=1)
            if u.unit_id != ctx.root_id:
                ctx.store.adjust_usage(u.unit_id, calls=1)
        except Exception:  # noqa: BLE001 # noqa: swallow（补锚额外调用记账失败不阻断判定）
            pass
    verdict = _check_apply_rebuttals(ctx, u, verdict)
    verdict = _anchor_check_defects(ctx, u, label, material, evidence,
                                        verdict)
    verdict, passed, infra = _check_normalize(
        verdict, family_degraded=family_degraded, tier_name=tier_name,
        verify_tier=verify_tier, confidence_threshold=confidence_threshold,
        evidence_threshold=evidence_threshold)
    if prior_defects and isinstance(verdict, dict):
        verdict = {**verdict, "convergence": _convergence_metrics(
            prior_defects, verdict)}
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.convergence", "gate": label,
            **verdict["convergence"]})
    # checker 是长模型调用；返回后必须把结论合并进**最新**的 Unit 记录。
    # 拿调用前的 rev 快照写回，期间任何并发写入（人类介入请求、记账等）
    # 都会 CAS 冲突，把已经花掉一次检查的判定整份丢掉并记成步骤异常。
    uid = u.unit_id
    u, fenced, streak = _merge_check_record(ctx, uid, u, label, verdict, infra,
                                            passed, count_round, epoch0)
    if fenced:
        # 旧 epoch 的判定不合并进新一轮 Unit、不进 attempt 账；
        # 按 infra 返回，调用方走重试/恢复口径，不采信过期结论。
        return ({"verdict": "error", "infra": True, "fenced": True,
                 "reasons": [f"attempt 已被 epoch fence："
                             f"stale={epoch0}，判定丢弃"]},
                False, True)
    _write_json(_node_dir(ctx, uid) / "checks" / f"{label}.json", verdict)
    defect_fp = _check_defect_fp(verdict, passed=passed, infra=infra,
                                 label=label)
    _check_report(ctx, uid, u, label, verdict, passed=passed, infra=infra,
                  mode=mode, family_degraded=family_degraded, streak=streak,
                  tier_name=tier_name, started=started, meter=meter,
                  epoch0=epoch0, defect_fp=defect_fp)
    return verdict, passed, infra



def _reject(ctx: QuadContext, u: QuadUnit, label: str, phase: str,
            verdict: dict, *, extra: str = "") -> tuple[str, str]:
    verdict = verdict if isinstance(verdict, dict) else {}
    reasons = "；".join(str(x) for x in (verdict.get("reasons") or [])[:6])
    fresh = ctx.store.load(u.unit_id)
    round_no = int((fresh.rounds or {}).get(label) or 0)
    # 统一渲染（flow/feedback_render）：结构化缺陷带 defect_id 全字段进反馈，不再只剩 reasons[:6] 让生产者猜。
    defects = FR.annotate_defects(verdict, gate=label, round_no=round_no)
    feedback = FR.render_feedback(
        verdict, gate=label, round_no=round_no, defects=defects,
        extra=extra)
    _write_text(_Q_quad_runner_planning._feedback_path(ctx, u, phase), feedback)
    route, route_valid, _note = FR.route_note(verdict)
    if route:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.route_to", "gate": label,
            "route_to": route, "valid": route_valid,
            "consumed": "pending_scout" if route in ("explorer", "planner")
            else False,
            "note": "返工前先遣侦察注入上下文" if route in
            ("explorer", "planner") else "该工种不走先遣，原生产者返工"})
    must, vague = FR.split_defects(defects)
    n = round_no
    low_score_only = bool(
        verdict.get("low_confidence_downgrade")
        or verdict.get("low_evidence_downgrade")
        or verdict.get("missing_scores_downgrade"))
    if (vague or low_score_only) and not must and not extra.strip():
        # 无可行动缺陷的拒绝不烧返工轮次：vague 缺陷无位置/无修复，
        # 低分降级只有分数理由，生产者都无从执行；退还本轮计数并
        # 留痕，下一轮靠补材料/复判解决。退还有界（每 gate ≤2 次），
        # 防 checker 反复 vague/低分造成无限循环烧预算。阈值不降、
        # fail-closed 不变，只是不把无可行动降级算生产者的轮次。
        refunded = _refund_vague_round(ctx, u.unit_id, label)
        if refunded:
            ctx.store.append_event(u.unit_id, {
                "event": "unit.rework.vague_defect_refund", "gate": label,
                "vague": len(vague),
                "defect_ids": [d["defect_id"] for d in vague][:12],
                "note": "vague 缺陷分流待补证，本轮不计入返工轮次"})
            n = int((ctx.store.load(u.unit_id).rounds or {}).get(label) or 0)
    if n >= ctx.max_check_rounds:
        velocity = None
        try:
            velocity = QE.unit_velocity_context(
                _Q_quad_runner_planning._load_task_runs(ctx, u))
        except Exception:  # noqa: BLE001  # noqa: swallow（速度上下文读不到保持原升级路径）
            velocity = None
        u, _ = QE.exhausted(ctx, u, label=label,
                            reason=f"{label} 连续未过：{reasons[:200]}",
                            verdict=verdict, velocity=velocity)
        ctx.store.append_event(u.unit_id, {"event": "unit.failed", "why": u.failure_reason})
        return FlowAction.ABORT.value, u.failure_reason
    return FlowAction.STAY.value, f"{label} 未过：{reasons[:160]}"




def _refund_vague_round(ctx: QuadContext, uid: str, label: str) -> bool:
    """vague-only 拒绝退还一轮计数，每 gate 上限 2 次（CAS 重试）。"""
    for attempt in range(4):
        fresh = ctx.store.load(uid)
        rounds = dict(fresh.rounds or {})
        if int(rounds.get(label) or 0) <= 0:
            return False
        merged = dict(fresh.inherit_context or {})
        refunds = dict(merged.get("vague_refunds") or {})
        if int(refunds.get(label) or 0) >= 2:
            return False
        refunds[label] = int(refunds.get(label) or 0) + 1
        merged["vague_refunds"] = refunds
        rounds[label] = int(rounds[label]) - 1
        try:
            ctx.store.update(uid, expected_rev=fresh.rev, rounds=rounds,
                             inherit_context=merged)
            return True
        except RuntimeError as exc:
            if "CAS" not in str(exc) or attempt == 3:
                raise
    return False




def _record_forced_reject(ctx: QuadContext, u: QuadUnit, label: str,
                          verdict: dict) -> QuadUnit:
    """Count deterministic policy failures even when the LLM checker said pass."""
    fresh = ctx.store.load(u.unit_id)
    checks = dict(fresh.checks or {})
    checks[label] = verdict
    rounds = dict(fresh.rounds or {})
    rounds[label] = int(rounds.get(label) or 0) + 1
    updated = ctx.store.update(fresh.unit_id, expected_rev=fresh.rev,
                               checks=checks, rounds=rounds)
    _write_json(_node_dir(ctx, u.unit_id) / "checks" / f"{label}.json", verdict)
    ctx.store.append_event(u.unit_id, {"event": f"check.{label}",
                                       "passed": False, "infra": False,
                                       "forced": True,
                                       "reasons": list(verdict.get("reasons") or [])[:6]})
    return updated




def _record_verdict_no_round(ctx: QuadContext, u: QuadUnit, label: str,
                             verdict: dict) -> None:
    """记录确定性拒绝（不预先烧轮次：F1 的轮次在判定被消费时统一记）。"""
    uid = u.unit_id
    for attempt in range(4):
        fresh = ctx.store.load(uid)
        _ensure_running(ctx, fresh)
        rec = dict(fresh.checks)
        rec[label] = verdict
        try:
            ctx.store.update(uid, expected_rev=fresh.rev, checks=rec)
            break
        except RuntimeError as exc:
            if "CAS" not in str(exc) or attempt == 3:
                raise
    _write_json(_node_dir(ctx, uid) / "checks" / f"{label}.json", verdict)
    ctx.store.append_event(uid, {
        "event": f"check.{label}", "passed": False, "infra": False,
        "forced": True, "reasons": list(verdict.get("reasons") or [])[:6]})




def _bump_round(ctx: QuadContext, uid: str, label: str) -> int:
    """在最新记录上记一轮检查失败（CAS 冲突时重读重试，不覆盖并发写入）。"""
    for attempt in range(4):
        fresh = ctx.store.load(uid)
        rounds = dict(fresh.rounds or {})
        rounds[label] = int(rounds.get(label) or 0) + 1
        try:
            ctx.store.update(uid, expected_rev=fresh.rev, rounds=rounds)
            return rounds[label]
        except RuntimeError as exc:
            if "CAS" not in str(exc) or attempt == 3:
                raise
    return 0




def _review_targets(verdict: dict, tasks: list[dict], *, kind: str | None = None) -> list[dict]:
    """Map structured checker defects to task IDs; fail closed to the whole stage.

    归属走 feedback_render.attribute_defects：显式 target_task 优先，
    where 路径与 write_set 边界精确匹配（a.py 不误命中 xa.py）。
    无任何归属证据时 fail-closed 整段返工（旧口径保留）。
    """
    eligible = [t for t in tasks if kind is None or t.get("kind") == kind]
    ids = {t["id"]: t for t in eligible}
    requested: set[str] = set()
    for key in ("target_tasks", "task_ids"):
        values = verdict.get(key)
        if isinstance(values, list):
            requested.update(str(x) for x in values)
    defects = FR.annotate_defects(verdict)
    assigned, _unassigned = FR.attribute_defects(defects, eligible)
    requested.update(tid for tid, rows in assigned.items() if rows)
    selected = [ids[x] for x in sorted(requested) if x in ids]
    return selected or eligible




def _merge_task_result(previous: dict, result: dict, status: str) -> dict:
    """合并 task 新结果，同时保留返工谱系（策略阶梯/原始基线）。

    以前直接 ``{**result, "status": ...}`` 覆盖整行：一次返工成功后
    attempt_fingerprints / original_base_ref 全丢，下一次同缺陷再现时
    策略阶梯又从 level 1 开始，验收 diff 也只剩最后一次增量。
    """
    prev = previous if isinstance(previous, dict) else {}
    res = result if isinstance(result, dict) else {}
    merged = {**prev, **res}
    original = str(prev.get("original_base_ref") or "").strip()
    if not original:
        original = str(prev.get("base_ref") or res.get("base_ref") or "").strip()
    if original:
        merged["original_base_ref"] = original
    for key in ("attempt_fingerprints", "attempt_level", "review_gate"):
        if key not in res and key in prev:
            merged[key] = prev[key]
    merged["status"] = status
    return merged




def _expand_rework_targets(tasks: list[dict], target_ids: set[str]) -> set[str]:
    changed = True
    while changed:
        changed = False
        for task in tasks:
            if task["id"] in target_ids:
                continue
            if any(dep in target_ids for dep in task.get("depends_on") or []):
                target_ids.add(task["id"])
                changed = True
    return target_ids




def _task_rework_note(task: dict, tid: str, direct_ids: set[str],
                      assigned: dict, unassigned: list,
                      target_ids: set[str]) -> tuple[list, str]:
    if tid not in direct_ids:
        task_defects = []
        upstream = sorted(
            dep for dep in task.get("depends_on") or []
            if dep in target_ids)
        dependency_note = (
            f"本 task 无自身缺陷，因依赖上游 {upstream} 返工而连带重跑："
            "上游产物变化后重新验证本 task，不要去改上游的缺陷。")
        return task_defects, dependency_note
    own = assigned.get(tid) or []
    task_defects = own + unassigned
    dependency_note = ""
    if not own and not unassigned:
        dependency_note = (
            "本 task 被检查者点名返工（target_tasks），"
            "无结构化缺陷归属到本 task；按下方阶段级理由处理。")
    return task_defects, dependency_note




def _schedule_task_rework(ctx: QuadContext, u: QuadUnit, verdict: dict,
                          tasks: list[dict], *, kind: str | None = None,
                          label: str) -> list[str]:
    """Persist actionable review feedback and reopen only targeted tasks when known.

    反馈按 task 过滤：归属本 task 的缺陷 + 未归属缺陷（显式标注）；
    仅因依赖连带重跑的下游只收到连带说明，不把上游缺陷冒充自己的。
    """
    targets = _review_targets(verdict, tasks, kind=kind)
    direct_ids = {task["id"] for task in targets}
    target_ids = set(direct_ids)
    target_ids = _expand_rework_targets(tasks, target_ids)
    targets = [task for task in tasks if task["id"] in target_ids]
    node = _node_dir(ctx, u.unit_id)
    state = _Q_quad_runner_planning._load_task_runs(ctx, u)
    runs = dict(state["tasks"])
    round_no = int((ctx.store.load(u.unit_id).rounds or {}).get(label) or 0)
    defects = FR.annotate_defects(verdict, gate=label, round_no=round_no)
    eligible = [t for t in tasks if kind is None or t.get("kind") == kind]
    assigned, unassigned = FR.attribute_defects(defects, eligible)
    route, route_valid, _note = FR.route_note(verdict)
    if route:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.route_to", "gate": label,
            "route_to": route, "valid": route_valid,
            "consumed": "pending_scout" if route in ("explorer", "planner")
            else False,
            "note": "返工前先遣侦察注入上下文" if route in
            ("explorer", "planner") else "该工种不走先遣，原生产者返工"})
    for task in targets:
        tid = task["id"]
        previous = dict(runs.get(tid) or {})
        if previous.get("base_ref") and not previous.get("original_base_ref"):
            previous["original_base_ref"] = previous["base_ref"]
        task_defects, dependency_note = _task_rework_note(
            task, tid, direct_ids, assigned, unassigned, target_ids)
        feedback = FR.render_feedback(
            verdict, gate=label, round_no=round_no, defects=task_defects,
            dependency_note=dependency_note)
        fp = FR.feedback_fingerprint(verdict, task_defects)
        history = list(previous.get("attempt_fingerprints") or [])
        strategy = AS.ladder(history.count(fp))
        strategy_feedback = feedback + "\n【策略阶梯】" + strategy["guidance"]
        if strategy["level"] == 1:
            strategy_feedback += (
                "\n如果本轮仍是同一缺陷且验收失败，先拆成独立根因；"
                "在输出尾部给出 DELEGATION_JSON 原子子任务，系统会在本节点原地追加；"
                "不要重复扩大当前 task 的抽象或 write_set。")
        history.append(fp)
        previous.update({"status": "needs_rework", "review_gate": label,
                         "attempt_fingerprints": history[-12:],
                         "attempt_level": strategy["level"]})
        runs[tid] = previous
        velocity = QE.task_velocity_context(previous)
        feedback_doc = {
            "kind": "checker_rework", "gate": label, "task_id": tid,
            "round": round_no,
            "defects": task_defects,
            "defect_ids": [d["defect_id"] for d in task_defects],
            "feedback": strategy_feedback,
            "attempt_fingerprint": fp, "attempt_level": strategy["level"],
            "fresh_session": strategy["fresh_session"],
            "route_to": route,
            "route_to_next": route if route in ("explorer", "planner")
            and route != task.get("kind") else "",
            "route_to_consumed": False,
        }
        if velocity:
            previous["velocity_halt"] = velocity
            feedback_doc["velocity"] = velocity
            ctx.store.append_event(u.unit_id, {
                "event": "unit.rework.velocity_halt", "gate": label,
                "task_id": tid, "route": velocity.get("route"),
                "zero_gain_streak": velocity.get("zero_gain_streak"),
                "reason": velocity.get("reason")})
        _write_json(node / "task_feedback" / f"{task['kind']}-{tid}.json",
                    feedback_doc)
    _write_json(_Q_quad_runner_planning._task_state_path(ctx, u), {"tasks": runs})
    return [t["id"] for t in targets]




def _maybe_reject_child(ctx: QuadContext, u: QuadUnit, verdict: dict,
                        gate: str) -> tuple[str, str] | None:
    """检查裁决是否把缺陷定位到某个子 Unit：是则严格逐层打回直接子节点。

    父级反向验收不通过时：先判断是否某个直接子节点的交付问题；若是则签发
    RejectTicket 打回该直接子节点（深层目标自动逐层传导），其余合格兄弟
    保留 COMPLETED 直接复用。返回 None 表示不是子节点问题，按本层返工处理。
    """
    if not isinstance(verdict, dict):
        return None
    from agent_stack.flow import quad_rework as QR
    try:
        target = QR.target_from_verdict(verdict)
    except QR.TargetedReworkError as exc:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.target_rejected", "gate": gate,
            "why": str(exc)[:300]})
        return None
    if not target or target == u.unit_id:
        return None
    units = ctx.store.list()
    by_id = {row.unit_id: row for row in units}
    try:
        direct = QR._direct_child_on_path(by_id, u.unit_id, target)
    except QR.TargetedReworkError:
        return None
    defects = list(verdict.get("issues") or [])[:12]
    reasons = [str(x) for x in (verdict.get("reasons") or [])[:6]]
    ticket = QR.make_reject_ticket(
        u.unit_id, direct, gate=gate, target_unit=target, defects=defects,
        failure_logs=reasons,
        unmet_goals=[f"{d.get('where', '')}: {d.get('what', '')}"
                     for d in defects if isinstance(d, dict)],
        reason="；".join(reasons),
        evidence=[f"nodes/{u.unit_id}/checks/{gate}.json"])
    try:
        result = QR.reject_child(
            ctx.store, u.unit_id, direct, ticket, root_id=ctx.root_id,
            acting_attempt=str(u.active_attempt_id or ""),
            acting_unit=u.unit_id)
    except QR.TargetedReworkConflict as exc:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.target_conflict", "gate": gate,
            "target_unit": target, "why": str(exc)[:300]})
        return FlowAction.STAY.value, f"{gate} 打回 CAS 冲突，下一拍重试：{exc}"
    except QR.TargetedReworkError as exc:
        ctx.store.append_event(u.unit_id, {
            "event": "unit.rework.target_rejected", "gate": gate,
            "target_unit": target, "why": str(exc)[:300]})
        return None
    if result.get("escalated"):
        return FlowAction.STAY.value, (
            f"{gate} 打回触顶，已暂停并通知 Topic Manager：{result.get('reason', '')}")
    if result.get("abandoned"):
        return FlowAction.STAY.value, (
            f"{gate} 打回计划因 CAS 变化作废，下一拍重建："
            + str(result.get("error") or "")[:160])
    return FlowAction.STAY.value, (
        f"{gate} 缺陷已逐层打回直接子 Unit {direct}（目标 {target}），等待重新交付")




def _plan_advisories(tasks: list[dict]) -> str:
    """C1 方案的补充检查项（五要素缺口）。程序给事实，不在这里判失败。"""
    from agent_stack.flow import plan_check as PC
    try:
        rows = PC.plan_advisories(tasks)
    except Exception:  # noqa: BLE001  # noqa: swallow（建议清单算不出来不影响拒绝本身）
        return ""
    return "\n".join(f"- {row}" for row in rows[:8])
