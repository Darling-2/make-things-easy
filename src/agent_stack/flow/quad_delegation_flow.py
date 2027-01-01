"""执行期动态委派的子步骤辅助（从 quad_runner._maybe_dynamic_delegation 拆出）。"""
from __future__ import annotations

import hashlib

from agent_stack.contracts.unit import QuadPhase, QuadUnit
from agent_stack.flow import quad_delegation as QDL
from agent_stack.flow import budget_envelope as BE
from agent_stack.flow.quad_context import QuadContext
from agent_stack.flow.quad_plan_views import _node_dir, _write_json


import agent_stack.flow.quad_context as _Q_quad_context
import agent_stack.flow.quad_runner_planning as _Q_quad_runner_planning
from agent_stack.flow.quad_rebuttal import _sanitize_child_constraints


def _retry_fission_eligible(row: dict) -> bool:
    if not isinstance(row, dict):
        return False
    try:
        level = int(row.get("attempt_level") or 0)
    except (TypeError, ValueError):  # noqa: swallow（attempt_level 脏值按非裂变候选处理）
        return False
    return (level >= 1 and bool(row.get("attempt_fingerprints"))
            and row.get("status") == "needs_review"
            and row.get("verify_ok") is False)


def _collect_delegation_requests(ctx: QuadContext, tasks: list[dict],
                                 runs: dict, parent_goal: str):
    requests: list[tuple[dict, dict]] = []
    problems: list[str] = []
    for task in tasks:
        if task.get("kind") != "executor":
            continue
        row = runs.get(task["id"]) or {}
        if row.get("policy_rejected"):
            continue
        try:
            attempt_level = int(row.get("attempt_level") or 0)
        except (TypeError, ValueError):  # noqa: swallow（attempt_level 坏值按 0，跳过裂变判断）
            attempt_level = 0
        if attempt_level >= 1 and not _retry_fission_eligible(row):
            continue
        output = row.get("output")
        from agent_stack.flow import workspace as WS
        workspace = WS.topic_workspace(ctx.topic)
        file_text, read_err = QDL.consume_request_file(
            QDL.delegation_request_path(workspace))
        if read_err:
            problems.append(f"{task['id']}: {read_err}")
            continue
        from_file = file_text is not None
        if from_file:
            payload, decode_problems = QDL.decode_delegation_payload(file_text)
            if decode_problems or payload is None:
                problems.extend(
                    f"{task['id']}: 委派请求文件无效：{x}"
                    for x in decode_problems)
                continue
        else:
            payload, _decode_problems = QDL.decode_delegation_json(output)
        grounded = None
        if payload is not None:
            try:
                from agent_stack.flow import planner_evidence as PE
                child_rows = payload.get("children")
                grounded = PE.grounded_signals(workspace, child_rows)
                boundary = PE.grounded_signals(
                    workspace, [task, *(child_rows or [])])
                for key in ("coupling", "shared_state", "independent_slices"):
                    if key in boundary:
                        grounded[key] = boundary[key]
                evidence = {
                    "children": grounded.pop("_evidence", {}),
                    "task_boundary": boundary.pop("_evidence", {}),
                }
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（证据不可读时拒绝委派，不信任自报信号）
                problems.append(
                    f"{task['id']}: 无法接地委派信号，拒绝本次拆分："
                    f"{type(exc).__name__}: {exc}")
                continue
        if from_file:
            request, found = QDL.parse_delegation_payload(
                payload, parent_goal=parent_goal, grounded_signals=grounded)
        else:
            request, found = QDL.parse_delegation_request(
                output, parent_goal=parent_goal, grounded_signals=grounded)
        if found:
            problems.extend(f"{task['id']}: {x}" for x in found)
        elif request is not None:
            if grounded is not None:
                request["grounded_evidence"] = evidence
                request["decision"]["grounded_evidence"] = evidence
            requests.append((task, request))
    return requests, problems


def _flatten_delegation_children(requests: list[tuple[dict, dict]]) -> list[dict]:
    children: list[dict] = []
    for task, request in requests:
        for child in request.get("children") or []:
            spec = dict(child)
            spec["_source_task"] = task["id"]
            spec["_request"] = request
            children.append(spec)
    return children


def _check_delegation_budget(ctx: QuadContext, fresh: QuadUnit,
                             children: list[dict],
                             problems: list[str]) -> int:
    waves = int((fresh.inherit_context or {}).get("delegation_waves") or 0)
    try:
        budgets = _Q_quad_context._budgets(ctx)
        env = BE.envelope(ctx.store.list(), fresh.unit_id, {
            "calls": budgets["topic_max_calls"],
            "tokens": budgets["topic_max_tokens"],
            "active_s": budgets["topic_max_active_wall_h"] * 3600})
        conv = BE.convergence(env)
        recovery = any(str(c.get("replaces_unit_id") or "").strip()
                       for c in children)
        if not conv["actions"]["allow_delegation"] and not recovery:
            problems.append(
                f"收敛模式（{conv['level']}，压力比 {conv['ratio']}）："
                "停新动态委派，剩余预留保整合/验证/返工；"
                "失败分支替代重试（replaces_unit_id）不受此限。")
    except Exception:  # noqa: BLE001  # noqa: swallow（配额读取失败不误杀委派，硬预算仍在）
        pass
    if waves >= QDL.MAX_DELEGATION_WAVES:
        problems.append(
            f"动态委派已达 {QDL.MAX_DELEGATION_WAVES} 波上限；先整合现有结果或升级重规划")
    if len(children) > QDL.MAX_DYNAMIC_CHILDREN:
        problems.append(
            f"本波合计 {len(children)} 个子 Unit，超过上限 {QDL.MAX_DYNAMIC_CHILDREN}")
    if ctx.max_depth and _Q_quad_runner_planning._depth(ctx, fresh) + 1 > ctx.max_depth:
        problems.append(f"已达到显式树深上限 {ctx.max_depth}")
    remaining = _Q_quad_context._remaining_unit_budget(ctx)
    if remaining is not None and len(children) > remaining:
        problems.append(f"Unit 预算不足：剩余 {remaining}，本次要建 {len(children)}")
    return waves


def _check_delegation_replacements(ctx: QuadContext, fresh: QuadUnit,
                                   children: list[dict],
                                   problems: list[str]) -> None:
    replaced_ids: set[str] = set()
    for child in children:
        replaces = str(child.get("replaces_unit_id") or "").strip()
        if not replaces:
            continue
        if replaces in replaced_ids:
            problems.append(f"同一失败子 Unit 不能被多个新分支替代：{replaces}")
            continue
        replaced_ids.add(replaces)
        if replaces not in (fresh.children_ids or []):
            problems.append(f"replaces_unit_id 不是直接子 Unit：{replaces}")
            continue
        try:
            replaced = ctx.store.load(replaces)
        except Exception:  # noqa: BLE001  # noqa: swallow（不存在按契约错误处理）
            problems.append(f"replaces_unit_id 不存在：{replaces}")
            continue
        if replaced.phase != QuadPhase.FAILED.value:
            problems.append(f"只能替代已失败子 Unit：{replaces}/{replaced.phase}")


def _reject_dynamic_delegation(ctx: QuadContext, fresh: QuadUnit, node,
                               requests: list[tuple[dict, dict]],
                               problems: list[str]):
    verdict = {"verdict": "reject", "reasons": problems[:6]}
    ctx.hooks.resolve("_record_forced_reject")(ctx, fresh, "DELEGATION", verdict)
    state = _Q_quad_runner_planning._load_task_runs(ctx, fresh)
    state_runs = dict(state["tasks"])
    for task, _request in requests:
        row = dict(state_runs.get(task["id"]) or {})
        row.update({"status": "needs_rework", "review_gate": "DELEGATION"})
        state_runs[task["id"]] = row
        _write_json(node / "task_feedback" / f"executor-{task['id']}.json", {
            "kind": "delegation_rejected", "task_id": task["id"],
            "feedback": "动态委派契约未通过：" + "；".join(problems[:6])
                        + "。修正契约后重新委派，或由你直接完成原任务。",
        })
    _write_json(_Q_quad_runner_planning._task_state_path(ctx, fresh), {"tasks": state_runs})
    ctx.store.append_event(fresh.unit_id, {
        "event": "unit.delegation.rejected", "problems": problems[:6]})
    return ctx.hooks.resolve("_reject")(ctx, ctx.store.load(fresh.unit_id), "DELEGATION",
                      QuadPhase.EXECUTING.value, verdict)


def _recover_delegation_wait(ctx: QuadContext, fresh: QuadUnit,
                             requests: list[tuple[dict, dict]]):
    last = (fresh.inherit_context or {}).get("last_delegation") or {}
    last_children = [str(x) for x in (last.get("child_ids") or [])]
    last_sources = {str(x) for x in (last.get("source_tasks") or [])}
    if (last_children and set(last_children).issubset(set(fresh.children_ids or []))
            and last_sources == {task["id"] for task, _ in requests}):
        with ctx.store.intervention_control_locked():
            fresh = _Q_quad_context._ensure_running(ctx, ctx.store.load(fresh.unit_id))
            fresh = ctx.store.wait_for_children(fresh.unit_id, expected_rev=fresh.rev)
        return "恢复已创建的动态委派子 Unit，直接等待"
    return None


def _build_delegation_specs(fresh: QuadUnit,
                            requests: list[tuple[dict, dict]],
                            children: list[dict], wave: int,
                            brief: dict, *, ctx=None) -> list[dict]:
    specs: list[dict] = []
    for child in children:
        request = child.pop("_request")
        source_task = child.pop("_source_task")
        name = str(child.get("name") or "child").strip()
        digest = hashlib.sha256(
            f"{fresh.unit_id}|{wave}|{source_task}|{name}|{child.get('goal', '')}"
            .encode("utf-8")).hexdigest()[:20]
        constraints = _sanitize_child_constraints(
            child.get("constraints"), ctx=ctx, parent_id=fresh.unit_id)
        constraints.update({
            "parent_brief": brief,
            "child_contract": {
                "kind": str(child.get("kind") or "").strip(),
                "deliverable": str(child.get("deliverable") or "").strip(),
                "acceptance": str(child.get("acceptance") or "").strip(),
                "interface": str(child.get("interface") or "").strip(),
                "independence": str(child.get("independence") or "").strip(),
            },
            "delegation": {
                "wave": wave,
                "source_task": source_task,
                "reason": str(request.get("reason") or ""),
                "parent_retains": str(request.get("parent_retains") or ""),
                "decision": request.get("decision") or {},
                "budget_share": child.get("budget_share"),
            },
        })
        specs.append({
            **child,
            "unit_id": f"dyn-{digest}",
            "name": f"w{wave}-{name}",
            "shape": str((request.get("decision") or {}).get("shape")
                         or QDL.structural_shape(children)),
            "signals": request.get("signals") or {},
            "constraints": constraints,
        })
    for spec, alloc in zip(specs, QDL.allocate_budget_shares(specs)):
        if isinstance(alloc, dict) and spec.get("budget_share") is None:
            spec["budget_share"] = alloc.get("budget_share")
    return specs


def _delegation_wave_payload(wave: int, requests: list[tuple[dict, dict]],
                             specs: list[dict]) -> dict:
    return {
        "wave": wave,
        "requests": [
            {"task_id": task["id"], "reason": request.get("reason"),
             "parent_retains": request.get("parent_retains"),
             "decision": request.get("decision"),
             "children": request.get("children")}
            for task, request in requests
        ],
        "child_ids": [spec["unit_id"] for spec in specs],
    }


def _commit_delegation_wave(ctx: QuadContext, fresh: QuadUnit,
                            specs: list[dict],
                            requests: list[tuple[dict, dict]], wave: int):
    with ctx.store.intervention_control_locked():
        fresh = _Q_quad_context._ensure_running(ctx, ctx.store.load(fresh.unit_id))
        existing_ids = set(fresh.children_ids or [])
        wanted_ids = [spec["unit_id"] for spec in specs]
        if set(wanted_ids).issubset(existing_ids):
            # 崩溃恢复：子节点已提交、等待状态未落盘。直接恢复等待，
            # 不重复创建，也不把同一波委派算成新波次。
            made = [ctx.store.load(x) for x in wanted_ids]
        else:
            made = ctx.store.create_children(
                fresh.unit_id, specs,
                max_units=_Q_quad_context._unit_total_budget(ctx), append=True)
            # 动态委派与 Macro 共用契约 finalize（merge 不覆盖既有
            # 兄弟契约）：本波子 Unit 同样拿到 sibling contracts /
            # export promises / export deps，不再是二等公民。
            try:
                from agent_stack.flow import quad_contracts as QC
                QC.finalize_contracts(ctx.store, fresh.unit_id, {},
                                      specs, made, merge=True)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（契约区失败留痕，不阻断委派）
                ctx.store.append_event(fresh.unit_id, {
                    "event": "unit.contracts.error",
                    "why": f"{type(exc).__name__}: {exc}"[:240]})
        context = dict(fresh.inherit_context or {})
        context["delegation_waves"] = wave
        context["last_delegation"] = {
            "wave": wave,
            "child_ids": [x.unit_id for x in made],
            "source_tasks": [task["id"] for task, _ in requests],
        }
        for spec, made_unit in zip(specs, made):
            replaces = str(spec.get("replaces_unit_id") or "").strip()
            if replaces:
                old = ctx.store.load(replaces)
                ctx.store.update(
                    old.unit_id, expected_rev=old.rev,
                    superseded_by=made_unit.unit_id, control_state="retired")
                ctx.store.append_event(fresh.unit_id, {
                    "event": "unit.child.replaced", "failed": replaces,
                    "replacement": made_unit.unit_id})
        fresh = ctx.store.load(fresh.unit_id)
        fresh = ctx.store.update(
            fresh.unit_id, expected_rev=fresh.rev, inherit_context=context)
        fresh = _Q_quad_context._ensure_running(ctx, fresh)
        fresh = ctx.store.wait_for_children(fresh.unit_id, expected_rev=fresh.rev)
    return fresh, made


def _record_delegation_created(ctx: QuadContext, fresh: QuadUnit, node,
                               requests: list[tuple[dict, dict]], wave: int,
                               made: list[QuadUnit]) -> None:
    state = _Q_quad_runner_planning._load_task_runs(ctx, fresh)
    state_runs = dict(state["tasks"])
    for task, request in requests:
        row = dict(state_runs.get(task["id"]) or {})
        row.update({
            "status": "delegated",
            "delegation_wave": wave,
            "delegation_children": [x.unit_id for x in made],
        })
        state_runs[task["id"]] = row
        _write_json(node / "task_feedback" / f"executor-{task['id']}.json", {
            "kind": "delegation_completed",
            "task_id": task["id"],
            "feedback": (
                "你动态委派的子 Unit 已完成。先读取继承约束中的 "
                "child_deliverables 与子 Unit 工件，核对证据和接口，"
                "再继续并完成原 task；整合责任仍在你，不要原样转发子结果。"
                f"父级保留责任：{request.get('parent_retains', '')}"),
        })
    _write_json(_Q_quad_runner_planning._task_state_path(ctx, fresh), {"tasks": state_runs})
    ctx.store.append_event(fresh.unit_id, {
        "event": "unit.delegation.created",
        "wave": wave,
        "children": [x.unit_id for x in made],
        "source_tasks": [task["id"] for task, _ in requests],
    })
