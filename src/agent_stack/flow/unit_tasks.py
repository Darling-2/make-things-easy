"""C1 单元内 task DAG 契约与可选并行 wave 计划。

只负责把规划输出变成可调度、可拒绝的确定性数据；不调用模型、不执行任务。
探索和执行可以有多个 task。C1 显式允许并行且 task 本身标记 parallel 时才并行，
依赖、阶段顺序和写集冲突始终优先于并行度。
"""
from __future__ import annotations

import re

from agent_stack.core import workspace_paths as WP


class TaskPlanError(ValueError):
    """C1 task plan 无法安全调度。"""


#: task 级文本/列表上限。模型偶尔会把整段报告塞进 goal 或把命令写成
#: 嵌套对象；不设界限会让 JSON 与后续 prompt 随一次规划膨胀。
_MAX_TEXT = 4000
_MAX_DEPS = 64
_MAX_VERIFY = 50
_MAX_WRITE_SET = 200
_MAX_TASKS = 32

#: 验收命令默认/允许超时。长构建或全量回归必须在计划里显式声明，
#: 否则 120 秒会把“还没跑完”误判成“验收失败”。
DEFAULT_VERIFY_TIMEOUT = 120
MIN_VERIFY_TIMEOUT = 60
MAX_VERIFY_TIMEOUT = 1200


def _flag(value) -> bool:
    """布尔读法：JSON true / 字符串 "true"/"1" 都算开，字符串 "false" 算关。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _plain(value, *, field: str, task_id: str) -> str:
    """只接受标量；dict/list 写进字段通常意味着模型输出串形。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple, set)) or isinstance(value, bool):
        raise TaskPlanError(f"{task_id}: {field} 必须是字符串")
    return str(value).strip()


def plan_parallelism(plan: dict) -> tuple[bool, int]:
    """C1 计划的并行开关与并行度。**唯一归一化点**，调用方不要再各自 int()。"""
    if not isinstance(plan, dict):
        return False, 1
    cfg = plan.get("parallelism")
    cfg = cfg if isinstance(cfg, dict) else {}
    enabled = _flag(plan.get("parallel_enabled", cfg.get("enabled", False)))
    raw = plan.get("max_parallel", cfg.get("max", 1))
    if isinstance(raw, bool):
        cap = 1
    else:
        try:
            cap = int(raw)
        except (TypeError, ValueError):
            cap = 1
    return enabled, max(1, min(8, cap))


def plan_verify_timeout(plan: dict) -> int:
    """验收命令超时秒数：默认 120，允许 60..1200。"""
    raw = plan.get("verify_timeout_s") if isinstance(plan, dict) else None
    if isinstance(raw, bool):
        return DEFAULT_VERIFY_TIMEOUT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_VERIFY_TIMEOUT
    return max(MIN_VERIFY_TIMEOUT, min(MAX_VERIFY_TIMEOUT, value))


def _relative_write_set(raw, task_id: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TaskPlanError(f"{task_id}: write_set 必须是列表")
    if len(raw) > _MAX_WRITE_SET:
        raise TaskPlanError(f"{task_id}: write_set 最多 {_MAX_WRITE_SET} 项")
    out = []
    for value in raw:
        if not isinstance(value, str):
            raise TaskPlanError(f"{task_id}: 写集路径必须是字符串")
        try:
            normalized = WP.normalize_write_path(value)
        except ValueError:
            raise TaskPlanError(
                f"{task_id}: 写集路径必须是安全相对路径：{value!r}") from None
        if normalized not in out:
            out.append(normalized)
    return out


def normalize_plan(plan: dict) -> list[dict]:
    """标准化并验证 C1 tasks。

    每个 Unit 必须同时有 explorer 和 executor 两段；executor 负责交付本
    Unit 自己的目标（父 Unit 在子 Unit 完成后做集成），不允许只有子叶执行。
    """
    if not isinstance(plan, dict):
        raise TaskPlanError("plan 必须是 JSON object")
    raw = plan.get("tasks") or plan.get("units") or plan.get("parts") or []
    if not isinstance(raw, list) or not raw:
        raise TaskPlanError("计划必须包含非空 tasks/units/parts")
    if len(raw) > _MAX_TASKS:
        raise TaskPlanError(f"单个 Unit 最多 {_MAX_TASKS} 个 task；更细的拆法应下沉到子 Unit")
    tasks, ids = [], set()
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise TaskPlanError(f"第 {i} 个 task 不是 object")
        raw_id = item.get("id") or item.get("name") or item.get("part") or f"t{i}"
        task_id = _plain(raw_id, field="id", task_id=f"第 {i} 个 task")
        if not task_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", task_id) or task_id in ids:
            raise TaskPlanError(f"task id 为空或重复：{task_id!r}")
        ids.add(task_id)
        kind = _plain(item.get("kind") or item.get("role_phase")
                      or item.get("agent") or "executor",
                      field="kind", task_id=task_id).lower()
        kind = "explorer" if kind in {"explore", "research", "explorer"} else "executor"
        goal = _plain(item.get("goal") or item.get("part"), field="goal", task_id=task_id)
        if not goal:
            raise TaskPlanError(f"{task_id}: 缺少 goal")
        raw_deps = item.get("depends_on")
        if raw_deps is None:
            deps = []
        elif not isinstance(raw_deps, list):
            raise TaskPlanError(f"{task_id}: depends_on 必须是列表")
        else:
            if len(raw_deps) > _MAX_DEPS:
                raise TaskPlanError(f"{task_id}: depends_on 最多 {_MAX_DEPS} 项")
            deps = []
            for j, dep in enumerate(raw_deps, 1):
                if not isinstance(dep, str):
                    raise TaskPlanError(
                        f"{task_id}: depends_on 第 {j} 项必须是字符串")
                dep = dep.strip()
                if dep and dep not in deps:
                    deps.append(dep)
        raw_verify = item.get("verify_commands")
        if raw_verify is None:
            raw_verify = item.get("acceptance")
        if raw_verify is None:
            verify = []
        elif not isinstance(raw_verify, list):
            raise TaskPlanError(f"{task_id}: verify_commands 必须是列表")
        else:
            if len(raw_verify) > _MAX_VERIFY:
                raise TaskPlanError(f"{task_id}: verify_commands 最多 {_MAX_VERIFY} 条")
            verify = []
            for j, cmd in enumerate(raw_verify, 1):
                if not isinstance(cmd, str):
                    raise TaskPlanError(
                        f"{task_id}: verify_commands 第 {j} 条必须是字符串")
                cmd = cmd.strip()
                if cmd and cmd not in verify:
                    verify.append(cmd[:_MAX_TEXT])
        tasks.append({
            "id": task_id, "kind": kind, "goal": goal[:_MAX_TEXT],
            # purpose/deliverable 不参与调度，但 C1 的拆分契约要检查：
            # 这一块是调研、环境准备还是实现，最终交什么可检查的东西。
            "purpose": _plain(item.get("purpose"), field="purpose",
                              task_id=task_id).lower(),
            "deliverable": _plain(item.get("deliverable"), field="deliverable",
                                  task_id=task_id)[:_MAX_TEXT],
            "write_set": _relative_write_set(item.get("write_set"), task_id),
            "verify_commands": verify,
            "depends_on": deps,
            "parallel": _flag(item.get("parallel", False)),
        })
    # 每个 Unit 都必须有自己的“探索 → 执行”两段：
    #   · explorer 提供资料/可能性，executor 交付本 Unit 的目标；
    #   · 父 Unit 的 executor 在子 Unit 完成后运行，负责把子结果集成为父交付。
    # 只有最底层子叶执行、父级只做转发，不满足这条契约。
    kinds = {t["kind"] for t in tasks}
    if "explorer" not in kinds:
        raise TaskPlanError(
            "每个 Unit 必须至少规划 1 个 explorer task（提供资料/可能性）")
    if "executor" not in kinds:
        raise TaskPlanError(
            "每个 Unit 必须至少规划 1 个 executor task（交付本 Unit 的目标）")
    if not any(t["kind"] == "executor" and t["write_set"] for t in tasks):
        raise TaskPlanError("至少 1 个 executor task 必须有非空 write_set（本 Unit 的交付文件）")

    by_id = {t["id"]: t for t in tasks}
    for task in tasks:
        unknown = [d for d in task["depends_on"] if d not in by_id]
        if unknown:
            raise TaskPlanError(f"{task['id']}: 依赖不存在：{unknown}")
        if task["id"] in task["depends_on"]:
            raise TaskPlanError(f"{task['id']}: 不允许自依赖")
        if task["kind"] == "explorer" and any(by_id[d]["kind"] == "executor"
                                                   for d in task["depends_on"]):
            raise TaskPlanError(f"{task['id']}: 探索 task 不能依赖后续执行 task")
    visiting, visited = set(), set()

    def visit(task_id: str) -> None:
        if task_id in visiting:
            raise TaskPlanError(f"task 依赖环：{task_id}")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dep in by_id[task_id]["depends_on"]:
            visit(dep)
        visiting.remove(task_id)
        visited.add(task_id)

    for task in tasks:
        visit(task["id"])
    return tasks


def ready_wave(tasks: list[dict], *, kind: str, completed: set[str],
               parallel_enabled: bool, max_parallel: int = 1) -> list[dict]:
    """返回一个稳定 wave；写集相交的任务不能同 wave。"""
    pending = [t for t in tasks if t["kind"] == kind and t["id"] not in completed]
    ready = [t for t in pending if set(t["depends_on"]).issubset(completed)]
    if not ready:
        return []
    if isinstance(max_parallel, bool):
        cap = 1
    else:
        try:
            cap = int(max_parallel)
        except (TypeError, ValueError):
            cap = 1
    cap = max(1, min(8, cap))
    first = ready[0]
    if not _flag(parallel_enabled) or not first["parallel"] or cap <= 1:
        return [first]
    wave = [first]
    writes = list(first["write_set"])
    for task in ready[1:]:
        if len(wave) >= cap:
            break
        if not task["parallel"]:
            continue
        candidate = list(task["write_set"])
        if not WP.write_sets_overlap(writes, candidate):
            wave.append(task)
            writes.extend(candidate)
    return wave


def task_result(task_id: str, *, status: str, output: str = "",
                model: str = "", error: str = "") -> dict:
    """持久化用的结果形状；输出做上限，完整材料由 artifact 保存。"""
    return {"task_id": task_id, "status": status, "output": str(output)[:12000],
            "model": str(model), "error": str(error)[:1000]}


__all__ = ["TaskPlanError", "normalize_plan", "plan_parallelism",
           "plan_verify_timeout", "DEFAULT_VERIFY_TIMEOUT", "ready_wave",
           "task_result"]
