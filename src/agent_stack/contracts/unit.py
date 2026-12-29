"""Quad-Step Unit 契约：九态、合法转移、三轴状态合法性矩阵与树形调度字段。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class QuadPhase(str, Enum):
    INIT = "INIT"
    MICRO_PLANNING = "MICRO_PLANNING"
    EXPLORING = "EXPLORING"
    EXECUTING = "EXECUTING"
    AGGREGATING = "AGGREGATING"
    MACRO_PLANNING = "MACRO_PLANNING"
    WAITING_CHILDREN = "WAITING_CHILDREN"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ScheduleState(str, Enum):
    READY = "ready"
    BLOCKED = "blocked"
    RUNNING = "running"
    DONE = "done"


class ControlState(str, Enum):
    RUNNING = "running"
    REQUESTED = "requested"
    PAUSING = "pausing"
    PAUSED = "paused"
    REPLANNING = "replanning"
    RETIRED = "retired"


ALLOWED_TRANSITIONS = {
    QuadPhase.INIT.value: {QuadPhase.MICRO_PLANNING.value, QuadPhase.FAILED.value},
    QuadPhase.MICRO_PLANNING.value: {
        QuadPhase.EXPLORING.value, QuadPhase.EXECUTING.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.EXPLORING.value: {
        QuadPhase.AGGREGATING.value, QuadPhase.FAILED.value,
    },
    QuadPhase.EXECUTING.value: {
        QuadPhase.AGGREGATING.value, QuadPhase.WAITING_CHILDREN.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.AGGREGATING.value: {
        QuadPhase.MACRO_PLANNING.value, QuadPhase.FAILED.value,
    },
    QuadPhase.MACRO_PLANNING.value: {
        QuadPhase.WAITING_CHILDREN.value, QuadPhase.EXECUTING.value, QuadPhase.COMPLETED.value,
        QuadPhase.FAILED.value,
    },
    QuadPhase.WAITING_CHILDREN.value: {
        QuadPhase.EXECUTING.value, QuadPhase.FAILED.value,
    },
    QuadPhase.COMPLETED.value: set(),
    QuadPhase.FAILED.value: set(),
}

# ── 三轴状态合法性矩阵（ADR-0009 / F2）──────────────────────────────
# phase × schedule_state × control_state 的允许组合**只在这一处定义**：
# 调度/干预/返工/诊断问"这个状态合法吗"一律走 validate_state()，不再各自
# 写 if。规则即文档（下面 R1–R7，每条都注了现役写入点）；LEGAL_STATES 由
# 规则程序化展开成全枚举集合，供单测做正向（集合内⇒无违规）+ 负向（集合外
# ⇒有违规）对照。
#
# 兼容口径：from_dict 仍只做原有归一（终态 ready→done 与枚举域校验），**不**
# 因新规则拒收旧记录——旧记录可能带着历史不合规组合（如旧版暂停闭包扫进
# 终态后代的 paused+done）；这类记录用 audit_unit_states() 巡检报告，不自动改。
UNIT_TERMINAL_PHASES = frozenset({QuadPhase.COMPLETED.value,
                                  QuadPhase.FAILED.value})
#: 干预封锁态：被人工暂停/待暂停/请求暂停的 Unit 不得被派活。
INTERVENTION_CONTROL_STATES = frozenset({ControlState.REQUESTED.value,
                                         ControlState.PAUSING.value,
                                         ControlState.PAUSED.value})


def _enum_domain_problems(phase, schedule_state, control_state) -> list[str]:
    """R1：三轴取值必须都在各自枚举里。"""
    phases = {p.value for p in QuadPhase}
    schedules = {s.value for s in ScheduleState}
    controls = {c.value for c in ControlState}
    bad: list[str] = []
    if str(phase) not in phases:
        bad.append(f"R1 phase 非法：{phase!r}")
    if str(schedule_state) not in schedules:
        bad.append(f"R1 schedule_state 非法：{schedule_state!r}")
    if str(control_state) not in controls:
        bad.append(f"R1 control_state 非法：{control_state!r}")
    return bad


def _cross_state_problems(phase, schedule_state, control_state) -> list[str]:
    """R2–R7：枚举域内的跨轴一致性规则（调用方保证 R1 已通过）。"""
    bad: list[str] = []
    terminal = phase in UNIT_TERMINAL_PHASES
    if terminal and schedule_state != ScheduleState.DONE.value:
        bad.append(f"R2 终态 Unit({phase}) 的 schedule_state 必须是 done，"
                   f"实际 {schedule_state!r}")
    if (schedule_state == ScheduleState.DONE.value and not terminal
            and control_state != ControlState.RETIRED.value):
        bad.append(f"R3 非终态且未退役的 Unit({phase}/{control_state}) 不得是 "
                   f"done（会从调度器消失）")
    if (control_state in INTERVENTION_CONTROL_STATES
            and schedule_state != ScheduleState.BLOCKED.value):
        bad.append(f"R4 干预态 control={control_state!r} 必须 blocked，"
                   f"实际 schedule_state={schedule_state!r}")
    if (control_state == ControlState.RETIRED.value
            and schedule_state != ScheduleState.DONE.value):
        bad.append(f"R5 retired 必须 done，实际 schedule_state={schedule_state!r}")
    if schedule_state == ScheduleState.RUNNING.value and (
            terminal or control_state not in {ControlState.RUNNING.value,
                                              ControlState.REPLANNING.value}):
        bad.append(f"R6 running 要求非终态且 control∈{{running,replanning}}，"
                   f"实际 phase={phase!r} control={control_state!r}")
    if control_state == ControlState.REPLANNING.value and terminal:
        bad.append(f"R7 replanning 不能在终态({phase})")
    return bad


def validate_state(phase: str, schedule_state: str,
                   control_state: str) -> list[str]:
    """校验三轴组合；返回违规说明列表（空列表 = 合法）。

    规则：
    R1 枚举域：三轴取值必须都在各自枚举里（其余规则都建立在域内取值上）。
    R2 终态 ⇒ done：COMPLETED/FAILED 的 schedule_state 必须是 done
       （store.transition / complete_unit / escalation 强制写 done）。
    R3 done ⇒ 终态或 retired：非终态且未退役的 Unit 不得是 done——它在调度器
       （只派 ready）和控制台"未完成"视图里都会消失，是幽灵 Unit。
    R4 干预态 ⇒ blocked：requested/pausing/paused 必为 blocked
       （quad_intervention 写这些状态时同时写 BLOCKED + blocked_by=["intervention"]）。
    R5 retired ⇒ done：退役是"收尾"，与终态同口径（quad_intervention /
       quad_runner 替代退役 / promotion 均写 RETIRED+DONE）。
    R6 running ⇒ 非终态且 control ∈ {running, replanning}：正在跑的 Unit 不可能
       同时被暂停/封锁/退役（_step_unit 写 RUNNING 前已拒绝干预态）。
    R7 replanning 不能在终态（重规划态只描述"未完成的活"）。
    """
    bad = _enum_domain_problems(phase, schedule_state, control_state)
    if bad:
        return bad
    return _cross_state_problems(phase, schedule_state, control_state)


def _build_legal_states() -> frozenset[tuple[str, str, str]]:
    return frozenset(
        (p.value, s.value, c.value)
        for p in QuadPhase for s in ScheduleState for c in ControlState
        if not validate_state(p.value, s.value, c.value))


#: 全枚举合法三轴组合（9 phase × 4 schedule × 6 control = 216 里筛选出的合法集）。
LEGAL_STATES: frozenset[tuple[str, str, str]] = _build_legal_states()


def audit_unit_states(records) -> dict:
    """旧记录三轴巡检（**只报告不改**）：records 为 unit dict 或 QuadUnit 的可迭代。

    返回 {"checked": int, "violations": [{"unit_id", "violations": [...]}]}；
    合规记录的 violations 为空列表。坏记录字段缺失按空串处理（R1 会报出来）。
    """
    rows: list[dict] = []
    violations: list[dict] = []
    for rec in records or []:
        d = rec.to_dict() if isinstance(rec, QuadUnit) else dict(rec or {})
        rows.append(d)
        bad = validate_state(str(d.get("phase") or ""),
                             str(d.get("schedule_state") or ""),
                             str(d.get("control_state") or ""))
        if bad:
            violations.append({"unit_id": str(d.get("unit_id") or ""),
                               "violations": bad})
    return {"checked": len(rows), "violations": violations}


@dataclass(frozen=True)
class QuadUnit:
    unit_id: str
    topic_id: str
    parent_id: str | None
    goal: str
    phase: str = QuadPhase.INIT.value
    inherit_context: dict = field(default_factory=dict)
    children_ids: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    session_affinity: str = ""
    schedule_state: str = ScheduleState.READY.value
    blocked_by: list[str] = field(default_factory=list)
    checks: dict = field(default_factory=dict)
    rounds: dict = field(default_factory=dict)
    mode: str = ""
    worktree: str = ""
    producer_models: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"calls": 0, "tokens_in": 0,
                                                     "tokens_out": 0, "active_s": 0.0})
    rev: int = 0
    created_seq: int = 0
    failure_reason: str = ""
    macro_subdivision_used: bool = False
    control_state: str = ControlState.RUNNING.value
    epoch: int = 0
    pause_id: str = ""
    active_attempt_id: str = ""
    replan_pending: bool = False
    superseded_by: str = ""
    infra_streak: int = 0
    last_infra_at: str = ""
    context_handoff: dict = field(default_factory=dict)
    session_usage: dict = field(default_factory=dict)
    #: 弹性执行模式：direct = 单会话探+写+自测（跳过 C2/C3 冗余审查，只留客观校验）；
    #: standard = 默认完整闸门；full = 强制走完 C1→Explore→C2→C3→C4。
    execution_mode: str = "standard"
    #: 双相流转模式：FORWARD（正向探索/拆解）⇄ REVERSE（反向构建/逐层收敛）。
    phase_mode: str = "FORWARD"
    #: Unit 工作契约（kind/deliverable/acceptance/interface/budget/risk/ports）。
    #: 旧记录缺失时为空 dict，调度/验证不得把缺失猜成已声明。
    spec: dict = field(default_factory=dict)
    #: 完成交接（decisions/assumptions/risks/open_questions/evidence）。
    handoff: dict = field(default_factory=dict)
    #: 未知字段保留（前向兼容：新版写的数据被旧版读改写不丢字段）。
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "QuadUnit":
        defaults = {
            "unit_id": "", "topic_id": "", "parent_id": None, "goal": "",
            "phase": QuadPhase.INIT.value, "inherit_context": {},
            "children_ids": [], "depends_on": [], "session_affinity": "",
            "schedule_state": ScheduleState.READY.value, "blocked_by": [],
            "checks": {}, "rounds": {}, "mode": "", "worktree": "",
            "producer_models": [],
            "usage": {"calls": 0, "tokens_in": 0, "tokens_out": 0, "active_s": 0.0},
            "rev": 0, "created_seq": 0, "failure_reason": "",
            "macro_subdivision_used": False,
            "control_state": ControlState.RUNNING.value, "epoch": 0,
            "pause_id": "", "active_attempt_id": "", "replan_pending": False,
            "superseded_by": "", "infra_streak": 0, "last_infra_at": "",
            "context_handoff": {}, "session_usage": {},
            "execution_mode": "standard", "phase_mode": "FORWARD",
            "spec": {}, "handoff": {},
        }
        if not isinstance(d, dict):
            raise ValueError(f"Unit 记录不是 dict：{type(d).__name__}")
        values = {k: d.get(k, default) for k, default in defaults.items()}
        # 枚举域校验：坏数据在入口拒绝，不进调度层靠散落 if 兜底。
        if values["phase"] not in {p.value for p in QuadPhase}:
            raise ValueError(f"Unit phase 非法：{values['phase']!r}")
        if values["schedule_state"] not in {p.value for p in ScheduleState}:
            raise ValueError(
                f"Unit schedule_state 非法：{values['schedule_state']!r}")
        if values["control_state"] not in {p.value for p in ControlState}:
            raise ValueError(
                f"Unit control_state 非法：{values['control_state']!r}")
        for key in ("children_ids", "depends_on", "blocked_by",
                    "producer_models"):
            if not isinstance(values[key], list):
                raise ValueError(f"Unit {key} 不是 list")
        for key in ("inherit_context", "checks", "rounds", "usage",
                    "context_handoff", "session_usage", "spec", "handoff"):
            if not isinstance(values[key], dict):
                raise ValueError(f"Unit {key} 不是 dict")
        # 轴间不变量：终态不得 ready；retired 不得 ready。
        if values["phase"] in {QuadPhase.COMPLETED.value,
                               QuadPhase.FAILED.value} and \
                values["schedule_state"] == ScheduleState.READY.value:
            values["schedule_state"] = ScheduleState.DONE.value
        extra = {k: v for k, v in d.items() if k not in defaults}
        return cls(**values, extra=extra)

    def to_dict(self) -> dict:
        # extra 先铺、已知字段覆盖：extra 里混入同名键不许冒充字段值
        # （手工构造 QuadUnit(extra={"phase": ...}) 曾能改写 phase）。
        return {
            **{k: v for k, v in (self.extra or {}).items()},
            "unit_id": self.unit_id, "topic_id": self.topic_id,
            "parent_id": self.parent_id, "goal": self.goal,
            "phase": self.phase, "inherit_context": self.inherit_context,
            "children_ids": self.children_ids, "depends_on": self.depends_on,
            "session_affinity": self.session_affinity,
            "schedule_state": self.schedule_state,
            "blocked_by": self.blocked_by, "checks": self.checks,
            "rounds": self.rounds, "mode": self.mode,
            "worktree": self.worktree, "producer_models": self.producer_models,
            "usage": self.usage,
            "rev": self.rev,
            "created_seq": self.created_seq,
            "failure_reason": self.failure_reason,
            "macro_subdivision_used": self.macro_subdivision_used,
            "control_state": self.control_state, "epoch": self.epoch,
            "pause_id": self.pause_id, "active_attempt_id": self.active_attempt_id,
            "replan_pending": self.replan_pending, "superseded_by": self.superseded_by,
            "infra_streak": self.infra_streak, "last_infra_at": self.last_infra_at,
            "context_handoff": self.context_handoff, "session_usage": self.session_usage,
            "execution_mode": self.execution_mode, "phase_mode": self.phase_mode,
            "spec": self.spec, "handoff": self.handoff,
        }

    @property
    def terminal(self) -> bool:
        return self.phase in {QuadPhase.COMPLETED.value, QuadPhase.FAILED.value}

    def can_transition(self, to_phase: str) -> bool:
        return str(to_phase) in ALLOWED_TRANSITIONS.get(self.phase, set())

    def state_violations(self) -> list[str]:
        """本 Unit 当前三轴组合的违规列表（空 = 合法）；判断只有 validate_state 一处。"""
        return validate_state(self.phase, self.schedule_state, self.control_state)
