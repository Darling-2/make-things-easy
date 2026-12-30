"""C1 单元内 task DAG 契约与默认并行 wave 计划。

只负责把规划输出变成可调度、可拒绝的确定性数据；不调用模型、不执行任务。
正向（FORWARD）期允许只规划探索任务，父级容器的反向整合 executor 推迟到
子 Unit 交付后再动态生成；叶子简单任务可用 direct 模式单会话直通。
同阶段无依赖的 task 默认并发，真实并发度交给 runtime/capacity 控制；
依赖、阶段顺序和写集冲突始终优先于并行度（write_set 仅作软分工建议）。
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
_MAX_RUBRIC = 32

#: 验收命令默认/允许超时。长构建或全量回归必须在计划里显式声明，
#: 否则 120 秒会把“还没跑完”误判成“验收失败”。
DEFAULT_VERIFY_TIMEOUT = 120
MIN_VERIFY_TIMEOUT = 60
MAX_VERIFY_TIMEOUT = 1200

#: 并行默认：不显式关闭就允许并发；实际能开几路由容量准入决定。
DEFAULT_PARALLEL_ENABLED = True
DEFAULT_MAX_PARALLEL = 8

#: 调研/设计/文档类任务走结构化 rubric（证据核验清单），不逼模型写无意义
#: 的 grep 命令；代码/工程类任务仍走可执行命令验证。
RUBRIC_PURPOSES = frozenset({"discover", "reference", "design", "deliver"})
COMMAND_PURPOSES = frozenset({"environment", "build", "verify", "integrate"})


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


def _text_list(value, *, limit: int = 16) -> list[str]:
    """把五要素里的列表字段规整成字符串列表（模型偶尔写成单字符串）。"""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for x in items:
        if isinstance(x, (dict, list, tuple, set)):
            continue
        text = str(x).strip()
        if text:
            out.append(text[:_MAX_TEXT])
        if len(out) >= limit:
            break
    return out


def _advisory_text(value) -> str:
    """五要素文本字段规整成有界字符串。

    以前原样透传：模型写成 dict/list 时 plan_advisories 的
    str(value).strip() 非空即算"写了"，且无界文本会随计划落盘膨胀。
    list 逐项拼接；dict 只取文本键，取不到按没写处理（advisory 会报）。
    """
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "；".join(_text_list(value, limit=16))[:_MAX_TEXT]
    if isinstance(value, dict):
        for key in ("text", "note", "what", "description"):
            if str(value.get(key) or "").strip():
                return str(value[key]).strip()[:_MAX_TEXT]
        return ""
    if isinstance(value, bool):
        return ""
    return str(value).strip()[:_MAX_TEXT]


def plan_parallelism(plan: dict) -> tuple[bool, int]:
    """C1 计划的并行开关与并行度。**唯一归一化点**，调用方不要再各自 int()。

    未声明时默认开启并行（`parallel_enabled=True`），并行度默认 8；
    真正并发数仍由 runtime/capacity 的实测资源槽位与 task 依赖决定。
    """
    if not isinstance(plan, dict):
        return False, 1
    cfg = plan.get("parallelism")
    cfg = cfg if isinstance(cfg, dict) else {}
    enabled = _flag(plan.get("parallel_enabled",
                             cfg.get("enabled", DEFAULT_PARALLEL_ENABLED)))
    raw = plan.get("max_parallel", cfg.get("max", DEFAULT_MAX_PARALLEL))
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


def _rubric(raw, task_id: str) -> list[str]:
    """结构化证据核验清单（调研/设计/文档类任务的验收轨道）。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise TaskPlanError(f"{task_id}: rubric 必须是列表")
    if len(raw) > _MAX_RUBRIC:
        raise TaskPlanError(f"{task_id}: rubric 最多 {_MAX_RUBRIC} 项")
    out: list[str] = []
    for i, item in enumerate(raw, 1):
        if isinstance(item, dict):
            text = (item.get("check") or item.get("item") or item.get("criterion")
                    or item.get("what") or "")
            text = str(text).strip()
        elif isinstance(item, str):
            text = item.strip()
        else:
            raise TaskPlanError(f"{task_id}: rubric 第 {i} 项必须是字符串或对象")
        if text and text not in out:
            out.append(text[:_MAX_TEXT])
    return out


#: planner 字段契约表：schema（C1 prompt）↔ normalize ↔ prompt 渲染
#: （prompt_pack）↔ plan_check 四者共用同一词表。语义字段必须透传到
#: executor/checker，不许白名单静默丢弃；未知字段进 extra 有界透传。
TASK_FIELDS = (
    "id", "kind", "title", "purpose", "goal", "deliverable", "write_set",
    "read_set", "inputs", "outputs", "ports", "verify_commands",
    "rubric", "depends_on", "parallel", "approval", "outreach",
    "requirement_ids", "edge_cases", "human_decisions", "docs_impact",
    "cleanup", "ui_impact", "shared_context",
)
#: planner 别名字段（消费后不进 extra，避免重复渲染）。
TASK_FIELD_ALIASES = frozenset({
    "name", "part", "role_phase", "agent", "acceptance",
    "evidence_checklist", "acceptance_rubric", "shared_contract",
})
#: 方案五要素（plan_advisories 检查、prompt_pack 下达 executor）。
FIVE_ELEMENTS = ("edge_cases", "human_decisions", "docs_impact",
                 "cleanup", "ui_impact")


def _bounded_extra(value, *, depth: int = 0):
    """未知字段有界透传：只留 JSON 形状，字符串/容器都封顶。"""
    if depth > 3:
        return "…[过深省略]"
    if isinstance(value, dict):
        return {str(k)[:80]: _bounded_extra(v, depth=depth + 1)
                for k, v in list(value.items())[:16]}
    if isinstance(value, (list, tuple)):
        return [_bounded_extra(v, depth=depth + 1) for v in list(value)[:16]]
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:1000]


def _path_list(raw, task_id: str, field: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise TaskPlanError(f"{task_id}: {field} 必须是列表")
    out = []
    for value in raw[:64]:
        if not isinstance(value, str):
            raise TaskPlanError(f"{task_id}: {field} 路径必须是字符串")
        try:
            normalized = WP.normalize_write_path(value)
        except ValueError:
            raise TaskPlanError(
                f"{task_id}: {field} 路径必须是安全相对路径：{value!r}") from None
        if normalized not in out:
            out.append(normalized)
    return out


def task_track(task: dict) -> str:
    """验收轨道：command（可执行命令）或 rubric（结构化证据核验清单）。

    判据顺序（purpose 定轨道，rubric 不能逃逸客观验证）：
    explorer / discover|reference|design|deliver → rubric；
    environment|build|verify|integrate → command，即使写了 rubric
    也只是补充核验，不能替代可失败的 verify_commands。
    purpose 缺失/未知时才按已声明的验收形状推断。
    """
    purpose = str(task.get("purpose") or "").strip().lower()
    if task.get("kind") == "explorer" or purpose in RUBRIC_PURPOSES:
        return "rubric"
    if purpose in COMMAND_PURPOSES:
        return "command"
    if [str(c).strip() for c in (task.get("verify_commands") or []) if str(c).strip()]:
        return "command"
    if [str(r).strip() for r in (task.get("rubric") or []) if str(r).strip()]:
        return "rubric"
    return "command"


#: 三档弹性快车道：direct（强模型/清晰小任务一步直通）、
#: standard（多 Worker 并发 + 汇总）、full（完整四步微循环）。
EXECUTION_MODES = frozenset({"direct", "standard", "full"})


def _initial_execution_mode(plan: dict, tasks: list[dict]) -> str:
    """按显式配置 → fast_path → 单 executor 任务的顺序初判模式。"""
    raw = str((plan or {}).get("execution_mode") or "").strip().lower()
    if raw in EXECUTION_MODES:
        return raw
    if bool((plan or {}).get("fast_path")):
        return "direct"
    if len(tasks) == 1 and tasks[0].get("kind") == "executor":
        return "direct"
    return "standard"


def _direct_blocked_by_explorer_mix(tasks: list[dict]) -> bool:
    """无 executor 或混入 explorer 时不允许 direct（混合计划需探索先行）。"""
    return (not any(t.get("kind") == "executor" for t in tasks)
            or any(t.get("kind") == "explorer" for t in tasks))


def _direct_blocked_by_missing_verify(tasks: list[dict]) -> bool:
    """存在无客观验收命令的 executor 时不能零审查直通（rubric-only 不够）。"""
    return any(
        t.get("kind") == "executor"
        and not [c for c in (t.get("verify_commands") or [])
                 if str(c).strip()]
        for t in tasks)


def normalize_execution_mode(plan: dict, tasks: list[dict]) -> str:
    """把 C1 计划归一为三档执行模式；direct 仅在存在 executor 任务时生效。"""
    mode = _initial_execution_mode(plan, tasks)
    if mode == "direct" and (
            _direct_blocked_by_explorer_mix(tasks)
            or _direct_blocked_by_missing_verify(tasks)):
        # direct = 单会话探+写+自测；带 explorer 的混合计划退回 standard，
        # 避免静默跳过探索任务；rubric-only 也只能证明自述，保留 E1。
        return "standard"
    return mode


def _normalize_task_id(item: dict, i: int, ids: set) -> str:
    raw_id = item.get("id") or item.get("name") or item.get("part") or f"t{i}"
    task_id = _plain(raw_id, field="id", task_id=f"第 {i} 个 task")
    if not task_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", task_id) \
            or task_id in ids:
        raise TaskPlanError(f"task id 为空或重复：{task_id!r}")
    ids.add(task_id)
    return task_id


def _normalize_deps(task_id: str, raw_deps) -> list[str]:
    if raw_deps is None:
        return []
    if not isinstance(raw_deps, list):
        raise TaskPlanError(f"{task_id}: depends_on 必须是列表")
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
    return deps


def _normalize_verify(task_id: str, item: dict) -> list[str]:
    raw_verify = item.get("verify_commands")
    if raw_verify is None:
        raw_verify = item.get("acceptance")
    if raw_verify is None:
        return []
    if not isinstance(raw_verify, list):
        raise TaskPlanError(f"{task_id}: verify_commands 必须是列表")
    if len(raw_verify) > _MAX_VERIFY:
        raise TaskPlanError(f"{task_id}: verify_commands 最多 {_MAX_VERIFY} 条")
    verify = []
    for j, cmd in enumerate(raw_verify, 1):
        if not isinstance(cmd, str):
            raise TaskPlanError(
                f"{task_id}: verify_commands 第 {j} 条必须是字符串")
        cmd = cmd.strip()
        if len(cmd) > _MAX_TEXT:
            # 验收命令不能静默截断：截断后的 shell 片段可能少引号/少
            # heredoc 结束符，从“一条长断言”变成“另一条错误命令”。
            # 与 holdout 的 command_too_long 一致，明确拒绝让规划者拆短。
            raise TaskPlanError(
                f"{task_id}: verify_commands 第 {j} 条超过 "
                f"{_MAX_TEXT} 字符，请拆短或提炼成可独立执行的断言")
        if cmd and cmd not in verify:
            verify.append(cmd)
    return verify


def _normalize_kind(item: dict, task_id: str) -> str:
    kind = _plain(item.get("kind") or item.get("role_phase")
                  or item.get("agent") or "executor",
                  field="kind", task_id=task_id).lower()
    return ("explorer" if kind in {"explore", "research", "explorer"}
            else "executor")


def _normalize_goal(item: dict, task_id: str) -> str:
    goal = _plain(item.get("goal") or item.get("part"),
                  field="goal", task_id=task_id)
    if not goal:
        raise TaskPlanError(f"{task_id}: 缺少 goal")
    return goal


def _build_task_record(*, task_id: str, kind: str, goal: str, deps: list,
                       verify: list, rubric: str, write_set: list,
                       item: dict) -> dict:
    """组装归一化 task 字典；语义字段与未知字段有界透传，不做白名单丢弃。"""
    return {
        "id": task_id, "kind": kind,
        # title 是给人看的短名（会话卡片/任务书标题/planner 也可写）；
        # 缺省留空，渲染时由 agent_brief.task_title 按目标/写集推导。
        "title": _plain(item.get("title"), field="title",
                        task_id=task_id)[:48],
        "goal": goal[:_MAX_TEXT],
        # purpose/deliverable 不参与调度，但 C1 的拆分契约要检查：
        # 这一块是调研、环境准备还是实现，最终交什么可检查的东西。
        "purpose": _plain(item.get("purpose"), field="purpose",
                          task_id=task_id).lower(),
        "deliverable": _plain(item.get("deliverable"), field="deliverable",
                              task_id=task_id)[:_MAX_TEXT],
        "write_set": write_set,
        "verify_commands": verify,
        "rubric": rubric,
        "depends_on": deps,
        # 默认允许并行；显式 parallel:false 才串行。
        "parallel": _flag(item.get("parallel", True)),
        # 方案五要素字段原样保留：`plan_check.plan_advisories` 要读它们；
        # 以前在这里丢掉，导致补充检查项对所有计划都报"没写"。
        "edge_cases": _text_list(item.get("edge_cases")),
        "human_decisions": _text_list(item.get("human_decisions")),
        "docs_impact": _advisory_text(item.get("docs_impact")),
        "cleanup": _advisory_text(item.get("cleanup")),
        "ui_impact": _advisory_text(item.get("ui_impact")),
        # shared_contract 是 planner 词表（agents/planner.py），
        # plan_advisories 读 shared_context；别名不接等于写了也报没写。
        "shared_context": _advisory_text(
            item.get("shared_context") or item.get("shared_contract")),
        # 语义字段透传（字段契约表 TASK_FIELDS）：checker 批准的
        # read_set/inputs/outputs/ports/approval/requirement_ids
        # 必须到达 executor 与 plan_check，不许白名单静默丢弃。
        "read_set": _path_list(item.get("read_set"), task_id, "read_set"),
        "inputs": _bounded_extra(item.get("inputs")) if item.get("inputs") else [],
        "outputs": _bounded_extra(item.get("outputs")) if item.get("outputs") else [],
        "ports": _bounded_extra(item.get("ports")) if item.get("ports") else [],
        "approval": _plain(item.get("approval"), field="approval",
                           task_id=task_id).lower(),
        "outreach": (_bounded_extra(item.get("outreach"))
                     if isinstance(item.get("outreach"), dict) else {}),
        "requirement_ids": _text_list(item.get("requirement_ids"), limit=32),
        # 未知字段有界透传并标注来源：planner 写了语义就不能
        # 在 normalize 这一跳消失；渲染时标为 planner 附加字段，
        # 不冒充控制面指令。
        "extra": {str(k): _bounded_extra(v) for k, v in item.items()
                  if k not in TASK_FIELDS
                  and k not in TASK_FIELD_ALIASES},
    }


def _normalize_task(item, i: int, ids: set) -> dict:
    if not isinstance(item, dict):
        raise TaskPlanError(f"第 {i} 个 task 不是 object")
    task_id = _normalize_task_id(item, i, ids)
    kind = _normalize_kind(item, task_id)
    goal = _normalize_goal(item, task_id)
    deps = _normalize_deps(task_id, item.get("depends_on"))
    verify = _normalize_verify(task_id, item)
    rubric = _rubric(item.get("rubric") or item.get("evidence_checklist")
                     or item.get("acceptance_rubric"), task_id)
    write_set = _relative_write_set(item.get("write_set"), task_id)
    if kind == "explorer" and not write_set:
        # 调查结论不能只藏在被截断的会话回复里：没有声明写集时给一个
        # 默认调查文档，让 C2/下游能读到完整证据（真实 e2e 2026-12-28：
        # explorer write_set 为空，输出在验收材料里被截断导致证据覆盖降级）。
        write_set = [f"INVESTIGATION-{task_id}.md"]
    return _build_task_record(
        task_id=task_id, kind=kind, goal=goal, deps=deps, verify=verify,
        rubric=rubric, write_set=write_set, item=item)


def _validate_task_graph(tasks: list[dict]) -> None:
    # 正向期只规划探索任务或简单任务直通都是合法的；不再硬性要求
    # 同时存在 explorer + executor。只保留 task DAG 的结构安全校验。
    by_id = {t["id"]: t for t in tasks}
    for task in tasks:
        unknown = [d for d in task["depends_on"] if d not in by_id]
        if unknown:
            raise TaskPlanError(f"{task['id']}: 依赖不存在：{unknown}")
        if task["id"] in task["depends_on"]:
            raise TaskPlanError(f"{task['id']}: 不允许自依赖")
        if task["kind"] == "explorer" and any(
                by_id[d]["kind"] == "executor" for d in task["depends_on"]):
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


def normalize_plan(plan: dict) -> list[dict]:
    """标准化并验证 C1 tasks。

    正向期允许只规划探索任务（或简单任务直通）；不再强制每个 Unit 在 C1
    就同时写死 explorer 与 executor。父级容器的反向整合 executor 在子 Unit
    交付、父级唤醒进入反向阶段后由引擎按真实产出动态生成。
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
        tasks.append(_normalize_task(item, i, ids))
    _validate_task_graph(tasks)
    return tasks

def _wave_cap(max_parallel) -> int:
    if isinstance(max_parallel, bool):
        return 1
    try:
        cap = int(max_parallel)
    except (TypeError, ValueError):
        cap = 1
    return max(1, min(8, cap))


def _parallel_wave_allowed(first: dict, parallel_enabled: bool,
                           cap: int) -> bool:
    return (_flag(parallel_enabled) and cap > 1
            and _flag(first.get("parallel", True)))


def _extend_wave(ready: list[dict], first: dict, kind: str,
                 cap: int) -> list[dict]:
    """按容量与写集重叠规则把后续 ready 任务并入 wave。

    explorer 不做写集冲突判断（调查产物默认追加）；executor 写集重叠则
    留给乐观合并/汇总解决，本函数只决定是否同波并发。
    """
    wave = [first]
    writes = list(first.get("write_set") or [])
    for task in ready[1:]:
        if len(wave) >= cap:
            break
        if not _flag(task.get("parallel", True)):
            continue
        if kind == "explorer":
            wave.append(task)
            writes.extend(task.get("write_set") or [])
            continue
        candidate = list(task.get("write_set") or [])
        if not WP.write_sets_overlap(writes, candidate):
            wave.append(task)
            writes.extend(candidate)
    return wave


def ready_wave(tasks: list[dict], *, kind: str, completed: set[str],
               parallel_enabled: bool = True,
               max_parallel: int = DEFAULT_MAX_PARALLEL) -> list[dict]:
    """返回一个稳定 wave。

    默认并行：同阶段无依赖的探索任务全部默认并发；执行任务写集不重叠
    （或未声明写集）默认并发，显式 `parallel: false` 才串行。写集仅作
    软分工建议——冲突留给乐观合并与汇总 Agent 解决，真实并发度由容量准入
    决定，不在这里硬卡死。
    """
    pending = [t for t in tasks
               if t["kind"] == kind and t["id"] not in completed]
    ready = [t for t in pending if set(t["depends_on"]).issubset(completed)]
    if not ready:
        return []
    cap = _wave_cap(max_parallel)
    first = ready[0]
    if not _parallel_wave_allowed(first, parallel_enabled, cap):
        return [first]
    return _extend_wave(ready, first, kind, cap)


def task_result(task_id: str, *, status: str, output: str = "",
                model: str = "", error: str = "") -> dict:
    """持久化用的结果形状；输出做上限，完整材料由 artifact 保存。"""
    return {"task_id": task_id, "status": status, "output": str(output)[:12000],
            "model": str(model), "error": str(error)[:1000]}


__all__ = ["TaskPlanError", "normalize_plan", "plan_parallelism",
           "plan_verify_timeout", "DEFAULT_VERIFY_TIMEOUT", "ready_wave",
           "task_result", "task_track", "normalize_execution_mode",
           "EXECUTION_MODES", "RUBRIC_PURPOSES", "COMMAND_PURPOSES",
           "DEFAULT_PARALLEL_ENABLED", "DEFAULT_MAX_PARALLEL",
           "TASK_FIELDS", "TASK_FIELD_ALIASES", "FIVE_ELEMENTS"]
