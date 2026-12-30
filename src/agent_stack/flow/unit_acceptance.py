from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from agent_stack.contracts import WorkstreamState
from agent_stack.contracts.delivery import validate_envelope
from agent_stack.flow.workspace import topic_workspace
from agent_stack.ports.state import JsonState

RECORD = "unit-acceptance.json"
GATES = ("assembly", "merged_verify", "final_review")


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _file_sha(root: Path, rel: str) -> str:
    target = root / rel
    if root.is_symlink() or target.is_symlink() \
            or not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"artifact_path_escape:{rel}")
    for parent in target.parents:
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError(f"artifact_symlink:{rel}")
    if target.stat().st_nlink != 1:
        raise ValueError(f"artifact_hardlink:{rel}")
    return hashlib.sha256(target.read_bytes()).hexdigest()


#: 存在性判据：只证明"文件/路径在"，不证明"能用"。
#: 词表口径（程序可判，不是语义猜测）：test/[/ls/stat 的元查询类命中
#: existence；其余（pytest/curl/python/构建/运行类）一律 behavioral——
#: 宁可把 grep -q 这类内容检查算成 behavioral 的高估侧，也不把运行类
#: 误标成"已验证存在"。混合 = mixed（有行为也有存在性，弱项按存在性算）。
_EXISTENCE_RE = re.compile(
    r"^(?:sudo\s+)?(?:test|\[)\s+(?:-[a-zA-Z]+\s+)*-[fdesxwre]\b"
    r"|^ls\s|^stat\s")


def acceptance_strength(commands) -> str:
    """验收命令强度分级（2026-11-21 第一性审计）："能用"必须被运行级判据
    验证——`test -f x.py` 只证明文件在，不证明它能跑。

    返回 "behavioral"（全部运行类）/ "existence"（全部存在性）/ "mixed"
    （混合——弱项按存在性算）/ "none"（无验收）。纯文档单元用 existence
    合法；代码/服务单元的 weak 由检查者材料与 manifest 透出（不硬拒——
    弱模型可能写不出更强判据，拒收只会死循环，透出让裁决者知情）。
    """
    cmds = [str(c).strip() for c in (commands or []) if str(c).strip()]
    if not cmds:
        return "none"
    kinds = {"existence" if _EXISTENCE_RE.match(c) else "behavioral"
             for c in cmds}
    if kinds == {"existence"}:
        return "existence"
    if kinds == {"behavioral"}:
        return "behavioral"
    return "mixed"


WEAK_STRENGTHS = ("existence", "none", "mixed")


def task_acceptance_strength(task: dict) -> str:
    """单个 task 的验收强度；explorer 不交付可执行产物，返回空串（不参与分级）。"""
    if not isinstance(task, dict):
        return ""
    kind = str(task.get("kind") or "executor").strip().lower()
    if kind in {"explore", "research", "explorer"}:
        return ""
    raw = task.get("verify_commands")
    if isinstance(raw, str):
        commands = [raw]
    elif isinstance(raw, (list, tuple)):
        commands = list(raw)
    else:
        commands = []
    return acceptance_strength(commands)


def _overall_strength(values: set[str]) -> str:
    """跨 task 汇总：任一缺失判据即 none；强度混杂即 mixed；单一强度原样。"""
    if not values:
        return ""
    if "none" in values:
        return "none"
    if len(values) == 1:
        return next(iter(values))
    return "mixed"


def plan_acceptance(plan: dict) -> dict:
    """Unit 计划 → 验收强度摘要（控制面确定性分级，不调模型）。

    overall 取跨 task 汇总：任一 executor 没有可执行判据 → none；强弱混杂 →
    mixed；全同一档 → 该档。只有 explorer 任务（无 executor）时 overall 为空串
    （本阶段无可执行验收）。weak 逐项列出弱判据 task（existence/none/mixed）。
    """
    if not isinstance(plan, dict):
        plan = {}
    tasks = plan.get("tasks")
    if not isinstance(tasks, list):
        tasks = plan.get("units")
    if not isinstance(tasks, list):
        tasks = plan.get("parts")
    rows: dict[str, str] = {}
    for i, task in enumerate(tasks if isinstance(tasks, list) else [], 1):
        if not isinstance(task, dict):
            continue
        tid = str(task.get("id") or task.get("name")
                  or task.get("part") or f"t{i}")
        strength = task_acceptance_strength(task)
        if strength:
            rows[tid] = strength
    overall = _overall_strength(set(rows.values()))
    weak = [{"task": tid, "strength": s} for tid, s in rows.items()
            if s in WEAK_STRENGTHS]
    return {"overall": overall, "tasks": rows, "weak": weak}


def node_plan_acceptance(node_dir: Path) -> str:
    """读 <unit>/phase1_plan.json 计算 Unit 验收强度；无计划/坏计划返回空串（不评级）。"""
    try:
        plan = json.loads((Path(node_dir) / "phase1_plan.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（无计划/坏计划=没有可评级的验收合同，不冒充已验证）
        return ""
    if not isinstance(plan, dict):
        return ""
    try:
        from agent_stack.flow import unit_tasks as UT
        tasks = UT.normalize_plan(plan)
    except Exception:  # noqa: BLE001  # noqa: swallow（归一化失败回退原 tasks 列表，仍做分级披露）
        raw = plan.get("tasks") or plan.get("units") or plan.get("parts") or []
        tasks = raw if isinstance(raw, list) else []
    return plan_acceptance({"tasks": tasks})["overall"]


def record_strength(store, unit_id: str, tasks: list[dict]) -> dict:
    """C1 通过后落一条 `unit.acceptance.strength` 事件（只有弱项才发，事件只挑信号）。"""
    summary = plan_acceptance({"tasks": list(tasks or [])})
    if summary["weak"]:
        store.append_event(unit_id, {
            "event": "unit.acceptance.strength",
            "overall": summary["overall"],
            "weak": summary["weak"][:8]})
    return summary


def delivery_round(envelope: dict) -> int:
    generations = [n["rework_round"] for n in envelope.get("notes") or []
                   if isinstance(n, dict) and "rework_round" in n]
    if not generations:
        return 0
    if len(generations) != 1 or type(generations[0]) is not int or generations[0] < 0:
        raise ValueError("invalid_delivery_generation")
    return generations[0]


def _member_identity(entry: dict, row):
    """按工作流/子单元类型构造 identity，并给出 succeeded 与日志 label。"""
    if entry["unit_kind"] == "workstream":
        identity = {"state": row.state, "commands": row.verify_commands,
                    "write_set": row.write_set, "pins": row.contract_pins,
                    "rework_round": row.rework_round}
        succeeded = row.state == WorkstreamState.SUCCEEDED.value
        label = row.id
    else:
        identity = {"phase": row.phase, "outcome": row.terminal_outcome,
                    "rev": row.rev}
        succeeded = row.phase == "closed" and row.terminal_outcome == "succeeded"
        label = row.name
    return identity, succeeded, label


def _check_delivery_shape(env: dict, entry: dict, row) -> list[str]:
    """交付信封的形状/种类/路径/写集/轮次校验；失败抛 ValueError。

    通过后返回去重前的文件路径列表。
    """
    problems = validate_envelope(env)
    if problems or not env.get("files"):
        raise ValueError("invalid_delivery:" + ";".join(problems))
    if env.get("unit_kind") != entry["unit_kind"]:
        raise ValueError("delivery_kind_mismatch")
    paths = [f["path"] for f in env["files"]]
    if len(paths) != len(set(paths)):
        raise ValueError("duplicate_delivery_path")
    if entry["unit_kind"] == "workstream" and set(paths) != set(row.write_set):
        raise ValueError("delivery_write_set_mismatch")
    if entry["unit_kind"] == "workstream" and delivery_round(env) != row.rework_round:
        raise ValueError("delivery_generation_stale")
    return paths


def _snapshot_member(uid: str, entry: dict, row, workspace, bb,
                     failures: list, accepted: list, evidence: list) -> None:
    """处理单个 roster 成员：缺行/未成功/交付形状与 sha 校验，就地追加结果。"""
    if row is None:
        failures.append({"id": uid, "note": "roster_member_missing"})
        return
    identity, succeeded, label = _member_identity(entry, row)
    item = {"unit_id": uid, "identity": identity}
    evidence.append(item)
    if not succeeded:
        failures.append({"id": label, "note": "member_not_succeeded"})
        return
    try:
        env = bb.read_delivery(uid)
        paths = _check_delivery_shape(env, entry, row)
        item["delivery"] = env
        item["files"] = {rel: _file_sha(workspace, rel) for rel in paths}
        item["file_modes"] = {rel: (workspace / rel).stat().st_mode & 0o777
                              for rel in paths}
        if any(item["files"][f["path"]] != f["sha256"] for f in env["files"]):
            raise ValueError("delivery_sha_mismatch")
        accepted.append(uid)
    except (OSError, ValueError, RuntimeError) as exc:
        failures.append({"id": label, "note": str(exc)[:300]})


def _snapshot_contracts(plan: dict, bb, unit: str,
                        failures: list) -> list:
    """汇总 plan 声明的契约当前提交值；未提交记失败。"""
    contracts = []
    for edge in plan.get("edges") or []:
        current = bb.read_current(edge["key"])
        contracts.append({"key": edge["key"], "current": current})
        if current is None:
            failures.append({"id": unit, "note": "contract_not_committed"})
    return contracts


def _report_hashes(store, unit: str, workspace) -> tuple[str, str]:
    report = store.dir(unit) / "report.md"
    report_sha = (hashlib.sha256(report.read_bytes()).hexdigest()
                  if report.is_file() else "")
    assembly_path = workspace / "ASSEMBLY-REPORT.md"
    assembly_sha = (_file_sha(workspace, "ASSEMBLY-REPORT.md")
                    if assembly_path.exists() else "")
    return report_sha, assembly_sha


def snapshot(ctx) -> dict:
    store, unit, bb = ctx.store, ctx.unit, ctx.bb
    topic = store.load(unit)
    workspace = topic_workspace(unit)
    roster = store.roster_join_set(unit)
    required = {r["unit_id"]: r for r in roster}
    rows = {w.unit_id: w for w in store.load_workstreams(unit)}
    children = {store.load(c).unit_id: store.load(c)
                for c in topic.children if store.exists(c)}
    failures, accepted, evidence = [], [], []
    plan_path = store.dir(unit) / "unit_plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if not roster:
        failures.append({"id": unit, "note": "empty_join_set"})
    for uid, entry in required.items():
        if entry["unit_kind"] == "workstream":
            row = rows.get(uid)
        else:
            row = children.get(uid)
        _snapshot_member(uid, entry, row, workspace, bb,
                         failures, accepted, evidence)
    contracts = _snapshot_contracts(plan, bb, unit, failures)
    report_sha, assembly_sha = _report_hashes(store, unit, workspace)
    pin = _sha({"roster": roster, "evidence": evidence, "contracts": contracts,
                "skeleton": bb.read_skeleton(), "plan": plan,
                "delivery": topic.delivery, "goal": topic.goal,
                "report": report_sha, "assembly_report": assembly_sha})
    return {"pin": pin, "failures": failures, "accepted": accepted}


def record(ctx, gate: str, passed: bool, *, before: dict | None = None,
           failures: list | None = None) -> dict:
    if gate not in GATES:
        raise ValueError(f"unknown_acceptance_gate:{gate}")
    current = snapshot(ctx)
    problems = list(failures or [])
    if before is not None and before["pin"] != current["pin"]:
        passed = False
        problems.append({"id": ctx.unit, "note": "evidence_changed_during_gate"})
    state = JsonState(ctx.store.dir(ctx.unit))
    path = ctx.store.dir(ctx.unit) / RECORD
    # 损坏账本 fail-closed（2026-11-22 深检实锤：'{truncated-json' 直接崩掉
    # 整拍推进——record 是相位推进的必经点，读崩=容器卡死）。读不出/形状不对
    # =「没有有效的已过闸证据」：按空账重记，闸门语义不松（passed 由本次
    # snapshot 真算，不由旧账继承）。
    records: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):  # noqa: swallow（损坏账本读不出=无有效已过闸证据；fail-closed 重记，崩拍比丢证据更危险）
            loaded = None
        if isinstance(loaded, dict):
            records = loaded
    rec = {"pin": current["pin"], "passed": bool(passed), "failures": problems}
    if records.get(gate) != rec:
        records[gate] = rec
        if not state.write(RECORD, records):
            raise OSError("acceptance_record_not_durable")
        ctx.store.append_event(ctx.unit, {"event": "unit.acceptance", "gate": gate, **rec})
    return rec


def problems(ctx, gates=GATES) -> tuple[dict, list[dict]]:
    current = snapshot(ctx)
    records = JsonState(ctx.store.dir(ctx.unit)).read(RECORD, {})
    failures = list(current["failures"])
    if not isinstance(records, dict):
        records = {}
    for gate in gates:
        rec = records.get(gate) or {}
        if not isinstance(rec, dict) or rec.get("passed") is not True \
                or rec.get("pin") != current["pin"]:
            failures.append({"id": gate, "note": "acceptance_missing_failed_or_stale"})
    return current, failures
