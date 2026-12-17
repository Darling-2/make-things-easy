"""F1 到已完成叶子 Unit 的定向返工。

与人工 ``QE.resolve`` 的区别：目标不是 FAILED，而是已经完成、但其产物在
根终审中被指出需要修复。这里只接受唯一叶子目标，显式计算祖先与传递依赖
下游，并用 request journal + epoch/rev 校验保证重试不会重置新一轮进度。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.contracts.unit import ControlState, QuadPhase, ScheduleState
from agent_stack.store.quad import QuadStore, _json_fingerprint, now

_JOURNAL_DIR = ".targeted-rework"
_ALLOWED_ANCESTOR_PHASES = {
    QuadPhase.COMPLETED.value,
    QuadPhase.WAITING_CHILDREN.value,
    QuadPhase.EXECUTING.value,
    QuadPhase.AGGREGATING.value,
    QuadPhase.MACRO_PLANNING.value,
}


class TargetedReworkError(ValueError):
    """目标或影响集合不满足自动重开条件（产品/契约问题）。"""


class TargetedReworkConflict(RuntimeError):
    """CAS、journal 或恢复冲突；调用方应稍后重试，而不是记产品失败。"""

    def __init__(self, message: str, *, partial_commit: bool = False):
        super().__init__(message)
        self.partial_commit = partial_commit


def target_from_verdict(verdict: dict) -> str:
    """返回唯一 target_unit；未声明返回空串，多值/非字符串直接拒绝。"""
    values: list[str] = []
    raw = verdict.get("target_unit")
    if raw is not None and str(raw).strip():
        values.append(str(raw).strip())
    for issue in verdict.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        value = issue.get("target_unit")
        if value is not None and str(value).strip():
            values.append(str(value).strip())
    unique = sorted(set(values))
    if len(unique) > 1:
        raise TargetedReworkError(
            "F1 一次只能定向一个 target_unit：" + ",".join(unique[:6]))
    if not unique:
        return ""
    target = unique[0]
    try:
        # 复用 Store 的 ID 规则，但不加载任何 Unit。
        if not target or any(c not in
                             "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
                             for c in target):
            raise ValueError
    except ValueError as exc:
        raise TargetedReworkError(f"target_unit 非法：{target!r}") from exc
    return target


def _journal_path(qs: QuadStore, request_id: str) -> Path:
    return qs.root / _JOURNAL_DIR / f"{qs._safe_id(request_id)}.json"


def _write_journal(qs: QuadStore, journal: dict) -> None:
    qs._atomic(_journal_path(qs, journal["request_id"]), journal)


def _check_reopenable(qs: QuadStore, unit, *, root_id: str,
                      acting_attempt: str) -> None:
    uid = unit.unit_id
    if str(unit.topic_id or "") != qs.topic:
        raise TargetedReworkError(f"Unit 不属于当前 Topic：{uid}")
    if unit.control_state == ControlState.RETIRED.value or unit.superseded_by:
        raise TargetedReworkError(f"Unit 已退役/被替代：{uid}")
    if unit.control_state != ControlState.RUNNING.value:
        raise TargetedReworkError(f"Unit 控制态不可自动重开：{uid}/{unit.control_state}")
    active = str(unit.active_attempt_id or "")
    if active and not (uid == root_id and acting_attempt and active == acting_attempt):
        raise TargetedReworkError(f"Unit 有活跃执行会话：{uid}")


def build_plan(qs: QuadStore, root_id: str, target: str, *,
               acting_attempt: str = "", reason: str = "",
               evidence: list[str] | None = None,
               consumed_f1_round: int | None = None) -> dict:
    """计算并校验影响闭包；不修改 Unit、不清理文件。

    ``consumed_f1_round`` 非空时，把本次 F1 失败计数并入根 Unit 的同一笔
    CAS；这样“重开已提交、轮次还没加”的崩溃窗口不会多给一次自动返工。
    """
    units = qs.list()
    by_id = {u.unit_id: u for u in units}
    root_id = qs._safe_id(root_id)
    target = qs._safe_id(target)
    if root_id not in by_id:
        raise TargetedReworkError(f"根 Unit 不存在：{root_id}")
    if target not in by_id:
        raise TargetedReworkError(f"target_unit 不存在：{target}")
    target_unit = by_id[target]
    _check_reopenable(qs, target_unit, root_id=root_id,
                      acting_attempt=acting_attempt)
    if target_unit.phase != QuadPhase.COMPLETED.value:
        raise TargetedReworkError(
            f"target_unit 必须已完成：{target}/{target_unit.phase}")
    if target_unit.children_ids:
        raise TargetedReworkError(f"target_unit 不是叶子，拒绝自动重开容器：{target}")

    ancestors: list[str] = []
    seen = {target}
    current = target_unit
    while current.parent_id:
        parent = current.parent_id
        if parent in seen:
            raise TargetedReworkError(f"target 祖先链存在环：{parent}")
        if parent not in by_id:
            raise TargetedReworkError(f"target 祖先不存在：{parent}")
        ancestors.append(parent)
        seen.add(parent)
        current = by_id[parent]
    if ancestors[-1:] != [root_id] or current.unit_id != root_id:
        raise TargetedReworkError("target 不在当前根 Unit 树内")
    for uid in ancestors:
        unit = by_id[uid]
        _check_reopenable(qs, unit, root_id=root_id,
                          acting_attempt=acting_attempt)
        if unit.phase not in _ALLOWED_ANCESTOR_PHASES:
            raise TargetedReworkError(
                f"祖先当前阶段不能安全撤销完成：{uid}/{unit.phase}")

    affected = {target, *ancestors}

    def add_downstream_ancestors() -> bool:
        """把受影响下游的父链并入等待集；返回是否新增 Unit。"""
        added = False
        for uid in list(affected):
            if uid in ancestors:
                continue
            seen_chain = {uid}
            current = by_id[uid]
            while current.parent_id:
                parent = current.parent_id
                if parent in seen_chain:
                    raise TargetedReworkError(f"下游祖先链存在环：{parent}")
                if parent not in by_id:
                    raise TargetedReworkError(f"下游祖先不存在：{parent}")
                seen_chain.add(parent)
                if parent not in affected:
                    unit = by_id[parent]
                    _check_reopenable(qs, unit, root_id=root_id,
                                      acting_attempt=acting_attempt)
                    if unit.phase not in _ALLOWED_ANCESTOR_PHASES:
                        raise TargetedReworkError(
                            f"下游祖先当前阶段不能撤销完成：{parent}/{unit.phase}")
                    ancestors.append(parent)
                    affected.add(parent)
                    added = True
                current = by_id[parent]
            if current.unit_id != root_id:
                raise TargetedReworkError(f"下游不在当前根 Unit 树内：{uid}")
        return added

    # 下游依赖方与下游祖先会互相扩大闭包：branch 因 down 被加入后，依赖
    # branch 的 consumer 也必须失效；consumer 的祖先又可能带来新的依赖方。
    # 交替扫描到不动点，不能只在传递依赖结束后补一次祖先。
    changed = True
    while changed:
        changed = add_downstream_ancestors()
        for unit in units:
            uid = unit.unit_id
            if uid in affected or not affected.intersection(unit.depends_on or []):
                continue
            _check_reopenable(qs, unit, root_id=root_id,
                              acting_attempt=acting_attempt)
            if unit.phase != QuadPhase.COMPLETED.value:
                raise TargetedReworkError(
                    f"下游不是已完成态，拒绝合并返工：{uid}/{unit.phase}")
            affected.add(uid)
            changed = True

    # 所有要失效 task 状态的 Unit 都必须有可规范化的 C1 计划。旧格式
    # units/parts、缺省 kind/agent 也由同一 normalize_plan 识别。
    from agent_stack.flow.unit_tasks import normalize_plan
    task_ids: dict[str, dict[str, list[str]]] = {}
    for uid in affected:
        # 祖先/下游容器重新整合孩子后仍会跑自己的 executor，因此同样必须
        # 有可识别的 C1 task；不能因为它们当前是容器就跳过失效与校验。
        plan_path = qs.root / uid / "phase1_plan.json"
        try:
            raw_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            tasks = normalize_plan(raw_plan)
        except (OSError, ValueError, TypeError) as exc:
            raise TargetedReworkError(
                f"受影响 Unit 的 C1 计划不可用，拒绝自动重开：{uid}/{exc}") from exc
        task_ids[uid] = {
            "executor": [t["id"] for t in tasks if t.get("kind") == "executor"],
            "explorer": [t["id"] for t in tasks if t.get("kind") == "explorer"],
        }

    expected_revs = {uid: int(by_id[uid].rev) for uid in affected}
    expected_epochs = {uid: int(by_id[uid].epoch) for uid in affected}
    phases: dict[str, str] = {}
    updates: dict[str, dict] = {}
    for uid in affected:
        unit = by_id[uid]
        # 下游本身也可能是容器：它不仅是“依赖目标的下游”，还是其父链上的
        # 整合者。只要有孩子，就必须先等孩子的新版本并重新生成子交付上下文，
        # 不能带着旧 child_deliverables 直接跑自己的 executor。
        if uid in ancestors or unit.children_ids:
            phase = QuadPhase.WAITING_CHILDREN.value
        else:
            phase = QuadPhase.EXECUTING.value
        phases[uid] = phase
        rounds = dict(unit.rounds or {})
        if uid == root_id:
            # F1 轮次是自动返工的总预算，不能随 epoch 清零。
            rounds = {"F1": int(rounds.get("F1") or 0)}
            if consumed_f1_round is not None:
                rounds["F1"] = max(rounds["F1"], int(consumed_f1_round))
        else:
            rounds = {}
        context = dict(unit.inherit_context or {})
        if phase == QuadPhase.WAITING_CHILDREN.value and unit.children_ids:
            context.pop("child_deliverables", None)
            context.pop("child_deliverables_ref", None)
            context.pop("child_deliverables_count", None)
        updates[uid] = {
            "epoch": int(unit.epoch) + 1,
            "rev": int(unit.rev) + 1,
            "checks": {}, "rounds": rounds,
            "failure_reason": "", "replan_pending": False,
            "infra_streak": 0, "last_infra_at": "",
            "inherit_context": context,
            "mode": QuadPhase.EXECUTING.value if phase == QuadPhase.EXECUTING.value
            else unit.mode,
            # WAITING_CHILDREN 的恢复由 children_ids 决定；macro_subdivision_used
            # 保持为 True，防止异常回到 MACRO_PLANNING 时重复拆已经存在的子树。
            "macro_subdivision_used": bool(unit.children_ids)
            if phase == QuadPhase.WAITING_CHILDREN.value
            else unit.macro_subdivision_used,
        }

    simulated = {uid: phases[uid] for uid in affected}
    for uid in affected:
        unit = by_id[uid]

        def incomplete(x: str) -> bool:
            return x not in by_id or simulated.get(x, by_id[x].phase) \
                != QuadPhase.COMPLETED.value

        # 与 _refresh_schedule 同口径：跨父级依赖和未完成孩子都是等待边。
        blockers = [x for x in (unit.depends_on or []) if incomplete(x)]
        if phases[uid] == QuadPhase.WAITING_CHILDREN.value:
            blockers.extend(x for x in unit.children_ids if incomplete(x))
        updates[uid]["blocked_by"] = sorted(set(blockers))
        updates[uid]["schedule_state"] = (
            ScheduleState.BLOCKED.value if blockers else ScheduleState.READY.value)

    plan = {
        "version": 1, "root_id": root_id, "target_unit": target,
        "affected_unit_ids": sorted(affected, key=lambda x: (by_id[x].created_seq, x)),
        "ancestor_ids": ancestors, "phases": phases,
        "expected_revs": expected_revs, "expected_epochs": expected_epochs,
        "task_ids": task_ids,
        "updates": updates, "reason": str(reason or "")[:1000],
        "evidence": [str(x)[:500] for x in (evidence or [])[:8]],
        "status": "prepared", "created_at": now(),
    }
    return plan


def finalize_fingerprint(plan: dict) -> dict:
    """request_id/defects 加入后生成稳定指纹；status 变化不参与。"""
    material = {k: v for k, v in plan.items()
                if k not in {"fingerprint", "status", "completed_at",
                             "abandon_reason", "last_conflict", "partial_commit"}}
    plan["fingerprint"] = _json_fingerprint(material)
    return plan


def _archive(qs: QuadStore, journal: dict) -> None:
    from agent_stack.flow import quad_intervention as QI

    request = {
        "request_id": journal["request_id"],
        "unit_id": journal["root_id"],
        "decision": "targeted_rework",
        "reason": journal["reason"], "evidence": journal["evidence"],
        "who": "quad-f1", "created_at": journal["created_at"],
        "affected_unit_ids": journal["affected_unit_ids"],
        "target_unit": journal["target_unit"],
    }
    for uid in journal["affected_unit_ids"]:
        unit = qs.load(uid)
        node = qs.root / uid
        archive = (node / "interventions" / request["request_id"]
                   / "archive" / uid)
        if archive.is_dir() and (archive / "manifest.json").is_file():
            # 崩溃重放不得把已经清空的 live 目录再归档成一份空快照。
            continue
        if unit.rev == int(journal["expected_revs"][uid]) + 1 \
                and int(unit.epoch) == int(journal["expected_epochs"][uid]) + 1:
            continue
        marked = str((unit.context_handoff or {}).get("last_targeted_rework") or "")
        if marked == journal["request_id"]:
            # 该 Unit 的提交已落盘且新 epoch 已推进：live 目录现在是新
            # epoch 的产物，不能当成旧快照补归档。
            continue
        QI._archive_unit(qs.topics, qs.topic, uid, request)


def _invalidate_tasks(qs: QuadStore, uid: str, journal: dict) -> None:
    """只让 executor task 失去 completed 跳过标记；C1/C2 材料保留。"""
    node = qs.root / uid
    ids = (journal.get("task_ids") or {}).get(uid) or {}
    executor_ids = {str(x) for x in (ids.get("executor") or [])}
    explorer_ids = {str(x) for x in (ids.get("explorer") or [])}
    state_path = node / "task_runs.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8")) \
            if state_path.is_file() else {"tasks": {}}
    except (OSError, ValueError):
        # 损坏状态不能被当成“全部完成”；先归档，再以空 runs 让计划任务重跑。
        state = {"tasks": {}}
    if not isinstance(state, dict) or not isinstance(state.get("tasks"), dict):
        state = {"tasks": {}}
    for tid, row in list(state["tasks"].items()):
        preserve_explorer = tid in explorer_ids and tid not in executor_ids
        if isinstance(row, dict) and not preserve_explorer:
            row.update({"status": "needs_rework", "review_gate": "F1-targeted",
                        "invalidated_by": journal["request_id"]})
    qs._atomic(state_path, state)

    feedback_dir = node / "task_feedback"
    feedback_dir.mkdir(parents=True, exist_ok=True)
    defects = journal.get("defects") or []
    text = journal["reason"] or "根终审要求重新执行"
    if uid == journal["target_unit"] and defects:
        text += "\n" + "\n".join(
            f"- {d.get('where', '')}: {d.get('what', '')} 修复：{d.get('fix', '')}"
            for d in defects if isinstance(d, dict))
    for tid in sorted(executor_ids):
        qs._atomic(feedback_dir / f"executor-{tid}.json", {
            "kind": "targeted_rework", "gate": "F1", "task_id": tid,
            "request_id": journal["request_id"], "target_unit": journal["target_unit"],
            "defects": defects, "feedback": text,
        })


def _cleanup(qs: QuadStore, journal: dict) -> None:
    import shutil

    for uid in journal["affected_unit_ids"]:
        unit = qs.load(uid)
        marked = str((unit.context_handoff or {}).get("last_targeted_rework") or "")
        if marked == journal["request_id"] and (
                unit.rev != int(journal["expected_revs"][uid]) + 1
                or int(unit.epoch) != int(journal["expected_epochs"][uid]) + 1):
            # 提交后新 epoch 已经继续跑过：checks/phase3_aggregated/task_runs
            # 属于新 epoch 的工作，恢复收尾时不能再按旧 journal 清掉。
            continue
        node = qs.root / uid
        for name in ("checks", "phase3_aggregated", "task_feedback"):
            path = node / name
            if path.is_symlink() or path.is_file() \
                or getattr(path, "is_junction", lambda: False)():
                path.unlink(missing_ok=True)
            elif path.exists():
                shutil.rmtree(path)
        if unit.children_ids:
            (node / "child_deliverables.json").unlink(missing_ok=True)
            # 祖先恢复后应等待既有子树，不能按旧 C4 决策重新创建孩子。
            (node / "phase4_subdivision.json").unlink(missing_ok=True)
        for path in node.glob("*_feedback.txt"):
            if path.is_file() and not path.is_symlink():
                path.unlink(missing_ok=True)
        _invalidate_tasks(qs, uid, journal)


def _has_event(qs: QuadStore, uid: str, request_id: str) -> bool:
    path = qs.root / uid / "events.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（事件尾行可能半写；跳过坏行继续查找本 request_id，重复事件不会造成状态推进）
            continue
        if row.get("event") == "unit.rework.targeted" \
                and row.get("request_id") == request_id:
            return True
    return False


def _apply_locked(qs: QuadStore, journal: dict, *, acting_attempt: str) -> dict:
    """在一个 Store 锁内校验并写入所有尚未提交的 Unit。"""
    expected_revs = journal["expected_revs"]
    expected_epochs = journal["expected_epochs"]
    updates = journal["updates"]
    phases = journal["phases"]
    pending: list[str] = []
    recs = {}
    for uid in journal["affected_unit_ids"]:
        rec = qs.load(uid)
        recs[uid] = rec
        marked = str((rec.context_handoff or {}).get("last_targeted_rework") or "")
        if marked == journal["request_id"]:
            # 该 Unit 已提交过这份定向重开；提交后新 epoch 继续推进
            # （rev/epoch 再前进）是正常执行而非冲突：重放/恢复时跳过它，
            # 否则一次崩溃 + 一次正常执行就会让恢复永远卡死。
            continue
        if rec.rev != int(expected_revs[uid]) \
                or int(rec.epoch) != int(expected_epochs[uid]):
            raise TargetedReworkConflict(
                f"定向返工 CAS 冲突：{uid} expected rev={expected_revs[uid]}/"
                f"epoch={expected_epochs[uid]} actual={rec.rev}/{rec.epoch}")
        _check_reopenable(qs, rec, root_id=journal["root_id"],
                          acting_attempt=acting_attempt)
        pending.append(uid)
    for uid in pending:
        rec = recs[uid]
        fields = dict(updates[uid])
        fields["context_handoff"] = {
            **dict(rec.context_handoff or {}),
            "last_targeted_rework": journal["request_id"],
        }
        d = rec.to_dict()
        d.update(fields)
        d["phase"] = phases[uid]
        d["rev"] = rec.rev + 1
        qs._write(type(rec).from_dict(d))
    return recs


def apply(qs: QuadStore, journal: dict, *, acting_attempt: str = "") -> dict:
    """归档、CAS、清理并记事件；同 request_id 重放可恢复。"""
    request_id = journal["request_id"]
    finalize_fingerprint(journal)
    path = _journal_path(qs, request_id)
    with qs.escalation_control_locked():
        if path.exists():
            saved = qs._read(path)
            if saved.get("status") == "abandoned":
                # 旧计划在 CAS 前已失效：保留审计副本，允许同一 F1 回合
                # 用最新 rev/epoch 重建计划，而不是永久阻塞 step。
                archive = path.with_name(
                    path.name + f".abandoned-{__import__('uuid').uuid4().hex[:8]}")
                qs._atomic(archive, saved)
            elif saved.get("fingerprint") != journal.get("fingerprint"):
                raise TargetedReworkConflict("request_id 已用于不同定向返工")
            else:
                journal = saved
        _write_journal(qs, journal)
        _archive(qs, journal)
        with qs._locked():
            try:
                _apply_locked(qs, journal, acting_attempt=acting_attempt)
            except TargetedReworkConflict as exc:
                any_committed = any(
                    str((qs.load(uid).context_handoff or {})
                        .get("last_targeted_rework") or "") == request_id
                    for uid in journal["affected_unit_ids"])
                if any_committed or journal.get("status") == "committed":
                    # 部分 Unit 已进入新 epoch，绝不能把 journal 标成
                    # abandoned：剩余 COMPLETED Unit 会被调度器永久跳过，
                    # 旧 manifest 也可能继续进入 F1。保留 prepared/committed
                    # 状态，交给 step 显式失败升级或人工核对后恢复。
                    journal["last_conflict"] = str(exc)[:300]
                    journal["partial_commit"] = True
                    qs._atomic(path, journal)
                    qs.append_event(journal["root_id"], {
                        "event": "unit.rework.commit_conflict",
                        "request_id": request_id,
                        "target_unit": journal.get("target_unit", ""),
                        "partial_commit": True, "why": str(exc)[:300]})
                    raise TargetedReworkConflict(
                        f"定向返工已有部分提交，拒绝放弃剩余闭包：{exc}",
                        partial_commit=True) from exc
                # 没有任何 Unit 提交：计划在 CAS 前已失效，可保留审计副本并
                # abandoned；F1 下一拍按最新 rev/epoch 重建，不阻塞 step。
                journal["status"] = "abandoned"
                journal["abandon_reason"] = str(exc)[:300]
                journal["partial_commit"] = False
                qs._atomic(path, journal)
                qs.append_event(journal["root_id"], {
                    "event": "unit.rework.abandoned", "request_id": request_id,
                    "target_unit": journal.get("target_unit", ""),
                    "partial_commit": False, "why": str(exc)[:300]})
                return {"ok": False, "abandoned": True, "request_id": request_id,
                        "partial_commit": False, "error": str(exc)}
            journal["status"] = "committed"
            _write_journal(qs, journal)
        _cleanup(qs, journal)
        for uid in journal["affected_unit_ids"]:
            if not _has_event(qs, uid, request_id):
                qs.append_event(uid, {
                    "event": "unit.rework.targeted", "gate": "F1",
                    "request_id": request_id,
                    "target_unit": journal["target_unit"],
                    "affected_unit_ids": journal["affected_unit_ids"],
                    "resume_phase": journal["phases"][uid],
                    "epoch": int(journal["expected_epochs"][uid]) + 1,
                    "reason": journal["reason"][:300],
                    "evidence": journal["evidence"], "who": "quad-f1",
                })
        journal["status"] = "done"
        journal["completed_at"] = now()
        _write_journal(qs, journal)
    return {"ok": True, "request_id": request_id,
            "target_unit": journal["target_unit"],
            "affected_unit_ids": journal["affected_unit_ids"],
            "phases": journal["phases"]}


def request_id_for(root, target: str, f1_round: int) -> str:
    import hashlib

    raw = f"{root.topic_id}|{root.unit_id}|{root.epoch}|{root.rev}|{f1_round}|{target}"
    return "f1-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def recover_pending(qs: QuadStore) -> list[dict]:
    """flow 启动时续做上次未完成的 journal；done 文件直接跳过。"""
    directory = qs.root / _JOURNAL_DIR
    if not directory.is_dir():
        return []
    errors = []
    for path in sorted(directory.glob("*.json")):
        try:
            journal = qs._read(path)
        except (OSError, ValueError) as exc:
            # 损坏到读不出来的 journal 不能每个 step 重复报错把 Topic 卡死；
            # 改名隔离（.corrupt 不再匹配 *.json）留证后继续。
            try:
                path.replace(path.with_name(path.name + ".corrupt"))
            except OSError:  # noqa: BLE001 # noqa: swallow（隔离改名失败：下拍还会再报同一错误，不会更糟）
                pass
            errors.append({"request_id": path.stem,
                           "error": f"journal 不可读：{type(exc).__name__}: {exc}"[:300]})
            continue
        if not journal or journal.get("status") in {"done", "abandoned"}:
            continue
        try:
            apply(qs, journal)
        except Exception as exc:  # noqa: BLE001（逐 journal 汇总给 step，不能静默跳过坏恢复）
            errors.append({"request_id": journal.get("request_id") or path.stem,
                           "error": f"{type(exc).__name__}: {exc}"[:300],
                           "partial_commit": bool(
                               getattr(exc, "partial_commit", False)
                               or journal.get("partial_commit")
                               or journal.get("status") == "committed")})
    return errors


__all__ = [
    "TargetedReworkError", "TargetedReworkConflict", "target_from_verdict",
    "build_plan", "apply", "request_id_for", "recover_pending",
]
