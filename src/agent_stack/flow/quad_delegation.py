"""Unit 委派经济学与动态委派协议。

旧 Quad 树把拆分当阶段仪式：每个 Unit 先规划、审查、探索、聚合、再
宏观规划；执行后发现可隔离子问题时却禁止再拆。这同时犯两个错误：
不该拆时切碎强 agent 的连贯上下文，该拆时又只能塞回一个会话。

本模块只做确定性判断，不调用模型、不写状态：默认 solo，拆分必须证明
收益大于协调成本；子 Unit 必须是可独立交付的契约，而不是角色碎片；
执行者可用显式 DELEGATION_JSON 在工作中动态委派。分数是透明启发式，
用于迫使规划者回答耦合/接口/上下文/验证问题，并供真实基准校准。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_DYNAMIC_CHILDREN = 6
MAX_DELEGATION_WAVES = 3
REQUESTS_DIR = ".agent-stack/requests"
DELEGATION_REQUEST_NAME = "delegation.json"
REBUTTAL_REQUEST_NAME = "rebuttal.json"
WORK_SHAPES = frozenset({
    "solo", "scout_solo", "fanout", "pipeline", "tree", "tournament",
})
_ROLE_ONLY_KINDS = frozenset({
    "explorer", "planner", "executor", "assembler", "checker", "manager",
    "scribe", "handoff", "researcher", "reviewer",
})
_DELEGATION_MARKER = "DELEGATION_JSON:"


def request_path(workspace, filename: str) -> Path:
    """受控请求文件路径：<workspace>/.agent-stack/requests/<filename>。"""
    return Path(workspace) / REQUESTS_DIR / filename


def delegation_request_path(workspace) -> Path:
    """动态委派控制文件路径（优先于回复内联 DELEGATION_JSON）。"""
    return request_path(workspace, DELEGATION_REQUEST_NAME)


def archive_request_file(path, tag: str = "") -> Path | None:
    """把已消费的请求文件移到同目录 archive/，避免重复消费。"""
    src = Path(path)
    if not src.is_file():
        return None
    dest = None
    try:
        dest_dir = src.parent / "archive"
        dest_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{src.stem}-{tag}" if tag else src.stem
        dest = dest_dir / f"{stem}-{time.time_ns()}{src.suffix or '.json'}"
        src.replace(dest)
        return dest
    except OSError:  # noqa: swallow（归档改名失败仍继续尝试删除，避免重复消费）
        dest = None
    try:
        src.unlink()
    except OSError:  # noqa: swallow（删除失败只能交由下次运行去重）
        return None
    return dest


def consume_request_file(path, tag: str = "") -> tuple[str | None, str | None]:
    """读取并归档受控请求文件；不存在返回 (None, None)。"""
    src = Path(path)
    if not src.is_file():
        return None, None
    try:
        text = src.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"读取 {src.name} 失败：{type(exc).__name__}: {exc}"
    archive_request_file(src, tag=tag)
    return text, None


def _clamp(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, number))


def _text(value: object) -> str:
    return str(value or "").strip()


@dataclass(frozen=True)
class WorkSignals:
    """决定是否拆分的最小信号集，全部归一到 0..1，描述工作而非角色。"""

    independent_slices: float = 0.0
    coupling: float = 0.5
    shared_state: float = 0.5
    interface_clarity: float = 0.5
    context_load: float = 0.3
    uncertainty: float = 0.3
    verifiability: float = 0.5
    risk: float = 0.3
    irreversibility: float = 0.2
    latency_pressure: float = 0.3
    budget_pressure: float = 0.3

    @classmethod
    def from_dict(cls, raw: dict | None) -> "WorkSignals":
        raw = raw if isinstance(raw, dict) else {}
        return cls(**{
            name: _clamp(raw.get(name), getattr(cls, name))
            for name in cls.__dataclass_fields__
        })


@dataclass(frozen=True)
class DelegationDecision:
    shape: str
    execution_mode: str
    verification: str
    split_benefit: float
    coordination_cost: float
    net_value: float
    max_children: int
    rationale: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def verification_level(signals: WorkSignals) -> str:
    """验证强度由风险决定，不由阶段数量决定；客观验证优先于模型审查。"""
    exposure = signals.risk * (0.45 + 0.55 * signals.irreversibility)
    judgement_gap = 1.0 - signals.verifiability
    if exposure >= 0.55 or (exposure >= 0.35 and judgement_gap >= 0.6):
        return "objective+independent_review"
    if signals.verifiability >= 0.65:
        return "objective"
    if exposure >= 0.22 or judgement_gap >= 0.65:
        return "objective+targeted_review"
    return "objective_or_rubric"


def _fanout_or_tree(s: WorkSignals):
    """切片可并行时，按上下文/不确定性选择递归树或普通 fanout。"""
    if s.context_load >= 0.75 and s.uncertainty >= 0.55:
        return ("tree", "standard", 6,
                "独立切片仍有高上下文/高不确定性，允许递归所有权")
    return ("fanout", "standard", 6,
            "切片独立、耦合低、接口清楚：并行收益大于协调成本")


def _classify_work_shape(s: WorkSignals, net: float,
                         net_threshold: float, fanout_min: float):
    """按信号与净收益做初始形状分类，返回 (shape, mode, max_children, rationale)。"""
    rationale: list[str] = []
    if (s.risk >= 0.7 and s.verifiability <= 0.4
            and s.coupling <= 0.45 and s.shared_state <= 0.55
            and s.interface_clarity <= 0.55 and s.budget_pressure <= 0.7
            and net > net_threshold):
        shape, mode, max_children = "tournament", "standard", 3
        rationale.append("高风险且难客观判定、净收益过门槛：独立多路尝试的信息价值高于细拆")
    elif (s.independent_slices >= fanout_min and s.coupling <= 0.45
            and s.interface_clarity >= 0.6 and net > net_threshold):
        shape, mode, max_children, note = _fanout_or_tree(s)
        rationale.append(note)
    elif (s.independent_slices >= 0.45 and s.coupling >= 0.6
            and s.interface_clarity >= 0.65 and net > net_threshold):
        shape, mode, max_children = "pipeline", "standard", 4
        rationale.append("切片存在但强耦合，且净收益过门槛：按依赖串行交接，不按并行处理")
    elif s.uncertainty >= 0.65 and s.context_load < 0.85:
        shape, mode, max_children = "scout_solo", "direct", 0
        rationale.append("未知会改变路线：先由同一 lead agent 侦察，再决定是否拆")
    else:
        shape, mode, max_children = "solo", "direct", 0
        rationale.append("拆分收益未证明大于交接、汇总和上下文损失：单 lead agent 直通")
    return shape, mode, max_children, rationale


def _apply_shape_guards(s: WorkSignals, shape: str, mode: str,
                        max_children: int, rationale: list[str]):
    """预算高压与强耦合两条硬性降级/收敛规则，原地追加理由。"""
    if s.budget_pressure >= 0.75 and shape in {"tree", "tournament"}:
        shape, mode, max_children = "fanout", "standard", 3
        rationale.append("预算压力高：限制递归/多路尝试的协调与调用成本")
    if s.coupling >= 0.8 and shape in {"fanout", "tree"}:
        shape, mode, max_children = "solo", "direct", 0
        rationale.append("共享状态过强：拆开会制造接口猜测和合并冲突")
    return shape, mode, max_children


def assess(raw_signals: dict | WorkSignals | None,
           thresholds: dict | None = None) -> DelegationDecision:
    """决定工作形状。默认 solo；拆分必须跨过协调成本门槛。

    ``thresholds`` 为校准层（flow/calibration）有界自调的门槛：
    ``delegation_net_threshold`` / ``fanout_min_slices``。None 时用
    设计默认值（与校准 DEFAULTS 一致）；校准只在有界区间内移动，
    本函数仍是确定性的。
    """
    thr = thresholds or {}
    net_threshold = float(thr.get("delegation_net_threshold", 0.02))
    fanout_min = float(thr.get("fanout_min_slices", 0.65))
    s = (raw_signals if isinstance(raw_signals, WorkSignals)
         else WorkSignals.from_dict(raw_signals))
    benefit = (
        0.34 * s.independent_slices * (1.0 - s.coupling)
        + 0.22 * s.context_load
        + 0.16 * s.uncertainty * s.independent_slices
        + 0.14 * s.latency_pressure * s.independent_slices
        + 0.14 * s.risk * s.interface_clarity
    )
    cost = (
        0.34 * s.coupling
        + 0.24 * s.shared_state
        + 0.22 * (1.0 - s.interface_clarity)
        + 0.20 * s.budget_pressure
    )
    net = round(benefit - cost, 4)
    shape, mode, max_children, rationale = _classify_work_shape(
        s, net, net_threshold, fanout_min)
    shape, mode, max_children = _apply_shape_guards(
        s, shape, mode, max_children, rationale)

    return DelegationDecision(
        shape=shape,
        execution_mode=mode,
        verification=verification_level(s),
        split_benefit=round(benefit, 4),
        coordination_cost=round(cost, 4),
        net_value=net,
        max_children=max_children,
        rationale=rationale,
    )

def blend_signals(reported: dict | None, grounded: dict | None) -> dict:
    """自报信号与确定性接地信号融合：接地证据占主导。

    planner 自报 0..1 想拆就能填成支持拆分；工作区耦合图、契约
    完整度、写集重叠这些程序能测的量不应被自报覆盖。接地值存在
    时权重 0.7、自报 0.3；接地缺失（None）才用自报；两者都缺
    用 WorkSignals 默认。返回可直接喂 assess() 的 dict。
    """
    rep = reported if isinstance(reported, dict) else {}
    gnd = grounded if isinstance(grounded, dict) else {}
    out: dict[str, float] = {}
    for name in WorkSignals.__dataclass_fields__:
        g = gnd.get(name)
        r = rep.get(name)
        if isinstance(g, (int, float)) and not isinstance(g, bool):
            if isinstance(r, (int, float)) and not isinstance(r, bool):
                out[name] = round(0.7 * _clamp(g) + 0.3 * _clamp(r), 4)
            else:
                out[name] = round(_clamp(g), 4)
        elif isinstance(r, (int, float)) and not isinstance(r, bool):
            out[name] = round(_clamp(r), 4)
    return out


def structural_shape(children: list) -> str:
    """从子 Unit DAG 结构本身推导形状（不依赖 planner 自报）。

    有依赖边且成链/多层 → pipeline；无依赖并行 → fanout；
    单子 → solo。用于经济学闸门证据不足时仍给校准账本一个
    真实形状，而不是留空让学习环断掉。
    """
    rows = [c for c in (children or []) if isinstance(c, dict)]
    if len(rows) <= 1:
        return "solo"
    names = {str(c.get("name") or "") for c in rows}
    deps = [d for c in rows for d in (c.get("depends_on") or [])
            if str(d) in names]
    return "pipeline" if deps else "fanout"


def _classify_budget_shares(dicts: list[dict], total: float):
    """已声明且在 [0.03, total] 内的计入 declared，其余进 pending 待分。"""
    declared = 0.0
    pending = []
    for child in dicts:
        share = child.get("budget_share")
        try:
            value = float(share) if share is not None else None
        except (TypeError, ValueError):
            value = None
        if value is not None and 0.03 <= value <= total:
            declared += value
        else:
            pending.append(child)
    return declared, pending


def _estimate_weight(child: dict) -> float:
    """按 tokens（次选 calls/wall_s）取正权重；全缺或非法返回 0。"""
    est = child.get("estimates") if isinstance(
        child.get("estimates"), dict) else {}
    weight = 0.0
    for key in ("tokens", "calls", "wall_s"):
        try:
            weight = float(est.get(key) or 0)
        except (TypeError, ValueError):
            weight = 0.0
        if weight > 0:
            break
    return weight


def _allocate_pending_shares(pending: list[dict], declared: float,
                             total: float) -> None:
    remaining = max(0.03 * len(pending), total - declared)
    weights = []
    for child in pending:
        weight = _estimate_weight(child)
        weights.append(weight if weight > 0 else 1.0)
    wsum = sum(weights) or 1.0
    for child, weight in zip(pending, weights):
        child["budget_share"] = round(
            max(0.03, remaining * weight / wsum), 4)


def _clamp_shares_to_total(dicts: list[dict], total: float) -> None:
    # 舍入/下限可能让合计微超 total：按比例压回，保下限语义优先于精确。
    shares = [float(c["budget_share"]) for c in dicts
              if isinstance(c.get("budget_share"), (int, float))]
    over = sum(shares) - total
    if over > 0.001 and shares:
        scale = total / sum(shares)
        for child in dicts:
            if isinstance(child.get("budget_share"), (int, float)):
                child["budget_share"] = round(
                    max(0.03, float(child["budget_share"]) * scale), 4)


def allocate_budget_shares(children: list, *, total: float = 0.85) -> list[dict]:
    """给子 Unit 真分配预算份额（此前 C4 不产出份额=每人拿父级全额）。

    已声明份额的保留；未声明的按 estimates.tokens（次选 calls）
    比例分剩余， 无估计时均分；单份下限 0.03，合计不超过 total
    （父级保留 ≥15% 整合/验证/返工）。返回新 dict 列表，不改原参。
    """
    rows = [dict(c) if isinstance(c, dict) else c for c in (children or [])]
    dicts = [c for c in rows if isinstance(c, dict)]
    if not dicts:
        return rows
    declared, pending = _classify_budget_shares(dicts, total)
    if pending:
        _allocate_pending_shares(pending, declared, total)
    _clamp_shares_to_total(dicts, total)
    return rows


def _bigrams(text: str) -> set[str]:
    compact = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", text.lower())
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i:i + 2] for i in range(len(compact) - 1)}


def _similarity(left: str, right: str) -> float:
    a, b = _bigrams(left), _bigrams(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _norm_delegated_write(x) -> str:
    return _text(x).replace("\\", "/").strip("/").casefold()


def _delegated_child_problems(index: int, child: dict, names: set[str],
                              parent_goal: str,
                              require_charter: bool) -> tuple[
                                  list[str], tuple[str, str],
                                  tuple[str, set[str]] | None, float]:
    problems: list[str] = []
    name = _text(child.get("name")) or f"child-{index}"
    if name in names:
        problems.append(f"子 Unit name 重复：{name}")
    names.add(name)
    goal = _text(child.get("goal"))
    if len(goal) < 8:
        problems.append(f"{name}: goal 太短，无法形成独立责任边界")
    if parent_goal and _similarity(goal, parent_goal) >= 0.92:
        problems.append(f"{name}: goal 几乎复述父目标，没有产生分解")
    kind = _text(child.get("kind")).lower()
    if kind in _ROLE_ONLY_KINDS:
        problems.append(f"{name}: kind={kind} 是角色不是交付物；按产物拆分")
    if require_charter:
        for field_name, label in (
            ("deliverable", "deliverable（交什么）"),
            ("acceptance", "acceptance（怎样判定完成）"),
            ("interface", "interface（输入/输出/边界）"),
            ("independence", "independence（为何可独立推进）"),
        ):
            if len(_text(child.get(field_name))) < 2:
                problems.append(f"{name}: 缺少 {label}")
    share_value = 0.0
    share = child.get("budget_share")
    if share is not None:
        try:
            value = float(share)
        except (TypeError, ValueError):
            problems.append(f"{name}: budget_share 不是数字")
        else:
            if not 0.03 <= value <= 0.85:
                problems.append(f"{name}: budget_share 必须在 0.03..0.85")
            share_value = value
    raw_write = child.get("write_set") or []
    write_pair = None
    if isinstance(raw_write, list):
        write_pair = (name, {_text(x) for x in raw_write if _text(x)})
    return problems, (name, goal), write_pair, share_value


def _delegated_goal_overlaps(goals: list[tuple[str, str]]) -> list[str]:
    problems: list[str] = []
    for i, (left_name, left_goal) in enumerate(goals):
        for right_name, right_goal in goals[i + 1:]:
            if _similarity(left_goal, right_goal) >= 0.82:
                problems.append(
                    f"{left_name} 与 {right_name} 的 goal 高度重叠")
    return problems


def _delegated_write_overlaps(
        write_sets: list[tuple[str, set[str]]]) -> list[str]:
    problems: list[str] = []
    for i, (left_name, left_writes) in enumerate(write_sets):
        for right_name, right_writes in write_sets[i + 1:]:
            overlap = sorted(
                f"{a}~{b}" for a in left_writes for b in right_writes
                if _norm_delegated_write(a) == _norm_delegated_write(b)
                or _norm_delegated_write(a).startswith(
                    _norm_delegated_write(b) + "/")
                or _norm_delegated_write(b).startswith(
                    _norm_delegated_write(a) + "/"))
            if overlap:
                problems.append(
                    f"{left_name} 与 {right_name} 写集重叠：{overlap[:4]}")
    return problems


def validate_children(children, *, parent_goal="", allow_single=True,
                      require_charter=True):
    """校验子 Unit 契约；动态委派允许单个可隔离子问题。"""
    problems = []
    if not isinstance(children, list) or not children:
        return ["children 必须是非空数组"]
    if len(children) > MAX_DYNAMIC_CHILDREN:
        problems.append(f"一次委派最多 {MAX_DYNAMIC_CHILDREN} 个子 Unit")
    if not allow_single and len(children) < 2:
        problems.append("本次拆分至少需要 2 个子 Unit")
    names: set[str] = set()
    goals: list[tuple[str, str]] = []
    write_sets: list[tuple[str, set[str]]] = []
    budget_total = 0.0
    for index, child in enumerate(children, 1):
        if not isinstance(child, dict):
            problems.append(f"第 {index} 个子 Unit 不是对象")
            continue
        child_problems, goal_pair, write_pair, share = (
            _delegated_child_problems(
                index, child, names, parent_goal, require_charter))
        problems.extend(child_problems)
        goals.append(goal_pair)
        if write_pair is not None:
            write_sets.append(write_pair)
        budget_total += share
    if budget_total > 0.85:
        problems.append(
            f"子 Unit budget_share 合计 {budget_total:.2f} 超过 0.85；"
            "父级至少保留 15% 给整合、验证与返工")
    problems.extend(_delegated_goal_overlaps(goals))
    problems.extend(_delegated_write_overlaps(write_sets))
    return problems


def signals_from_children(children) -> dict:
    """未提供 signals 时由子任务契约保守推导；不替代子契约校验。

    只描述「这组子任务看起来是否像可并行的独立切片」，默认偏向中等耦合，
    让缺失/残缺契约仍被 validate_children 拦下；显式 signals 仍可覆盖。
    """
    rows = [c for c in children if isinstance(c, dict)] if isinstance(children, list) else []
    count = len(rows)
    independent = {0: 0.55, 1: 0.72}.get(count, min(0.88, 0.72 + 0.04 * count))
    interface_ok = all(len(_text(c.get("interface"))) >= 2 for c in rows)
    accept_ok = all(len(_text(c.get("acceptance"))) >= 2 for c in rows)
    return {
        "independent_slices": independent,
        "coupling": 0.22,
        "shared_state": 0.2,
        "interface_clarity": 0.8 if interface_ok else 0.4,
        "context_load": min(0.7, 0.5 + 0.04 * max(1, count)),
        "uncertainty": 0.42,
        "verifiability": 0.78 if accept_ok else 0.45,
        "risk": 0.38,
        "irreversibility": 0.2,
        "latency_pressure": 0.35,
        "budget_pressure": 0.35,
    }


def decode_delegation_payload(payload):
    """校验委派载荷（JSON 文本或已解码对象）必须是对象。"""
    if isinstance(payload, str):
        text = re.sub(r"^```(?:json)?\s*", "", payload.strip())
        text = re.sub(r"\s*```\s*$", "", text)
        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as exc:
            return None, [f"委派请求文件不是合法 JSON：{exc}"]
    if not isinstance(payload, dict):
        return None, ["DELEGATION_JSON 必须是对象"]
    return payload, []


def decode_delegation_json(text):
    """只解析输出尾部的委派 JSON；普通闲聊不触发调度。"""
    raw = str(text or "")
    pos = raw.rfind(_DELEGATION_MARKER)
    if pos < 0:
        return None, []
    payload = raw[pos + len(_DELEGATION_MARKER):].strip()
    payload = re.sub(r"^```(?:json)?\s*", "", payload)
    try:
        # raw_decode 容忍 JSON 后的 Markdown 围栏或后续 *_JSON 标记，
        # 避免同一回复里既委派又声明处置时整段解析失败。
        request, _end = json.JSONDecoder().raw_decode(payload)
    except (TypeError, ValueError) as exc:
        return None, [f"DELEGATION_JSON 不是合法 JSON：{exc}"]
    if not isinstance(request, dict):
        return None, ["DELEGATION_JSON 必须是对象"]
    return request, []


def parse_delegation_payload(request, *, parent_goal="",
                             grounded_signals=None):
    """校验已解码的委派对象并按证据接地评估工作形状。"""
    if not isinstance(request, dict):
        return None, ["DELEGATION_JSON 必须是对象"]
    problems = []
    if len(_text(request.get("reason"))) < 12:
        problems.append("委派必须说明为何收益大于单 agent 继续做的协调成本")
    if len(_text(request.get("parent_retains"))) < 8:
        problems.append("委派必须说明父 agent 保留的整合责任")
    raw_signals = request.get("signals")
    signals_source = "provided"
    if raw_signals is None:
        signals = signals_from_children(request.get("children"))
        signals_source = "derived"
    elif isinstance(raw_signals, dict):
        signals = raw_signals
    else:
        signals = signals_from_children(request.get("children"))
        problems.append("signals 如提供必须是对象；省略即由系统按子任务契约推导")
    if isinstance(grounded_signals, dict):
        signals = blend_signals(signals, grounded_signals)
        signals_source += "+grounded"
    try:
        from agent_stack.flow import calibration as CAL
        thresholds = CAL.current()
    except Exception:  # noqa: BLE001  # noqa: swallow（校准层不可用回落设计门槛，委派判定不被拖垮）
        thresholds = None
    decision = assess(signals, thresholds=thresholds)
    if decision.shape in {"solo", "scout_solo"}:
        problems.append(
            "当前工作形状不支持拆分（耦合/共享状态过高或接口不清）："
            + "；".join(decision.rationale))
    children = request.get("children")
    if (isinstance(children, list) and decision.max_children
            and len(children) > decision.max_children):
        problems.append(
            f"形状 {decision.shape} 最多 {decision.max_children} 个子 Unit，"
            f"本次 {len(children)} 个；收敛切片或改形状")
    problems.extend(validate_children(
        request.get("children"), parent_goal=str(parent_goal or "")))
    if problems:
        return None, problems
    request = dict(request)
    request["signals"] = signals
    request["decision"] = decision.to_dict()
    request["signals_source"] = signals_source
    return request, []


def parse_delegation_request(text, *, parent_goal="", grounded_signals=None):
    """解析并评估委派；普通闲聊不触发调度。

    ``parent_goal`` 用于拒绝把父目标原样转交（子任务必须真正产生分解）；
    ``grounded_signals`` 存在时优先融合程序测量的信号。
    """
    request, parse_problems = decode_delegation_json(text)
    if parse_problems or request is None:
        return None, parse_problems
    return parse_delegation_payload(
        request, parent_goal=parent_goal, grounded_signals=grounded_signals)


def guidance_text() -> str:
    """给 planner / lead agent 的短引导：只给判断原则，不塞协议模板。"""
    try:
        from agent_stack.flow import calibration as CAL
        thr = CAL.current()
        net_t = float(thr.get("delegation_net_threshold", 0.02))
        fan_t = float(thr.get("fanout_min_slices", 0.65))
    except Exception:  # noqa: BLE001 # noqa: swallow（校准层不可用回落设计门槛）
        net_t, fan_t = 0.02, 0.65
    return (
        "【工作形状由你判断】默认由一个负责到底的 agent 连贯完成；只有当存在"
        "边界清晰、可独立验收、并行或上下文隔离收益明显大于协调成本的子问题时才拆分或委派。"
        "按可独立交付的产物切分，不按角色切分；耦合强、共享状态多或接口说不清时不要拆，"
        "先侦察或自己推进。规划阶段把拆分直接写进本阶段 JSON；执行中发现这样的子问题，"
        "可按任务包 `DELEGATION.md` 的简短协议动态委派，父任务始终保留整合与验收责任，不要把父目标原样转交。\n"
        "【经验规模（软引导，硬闸由控制面按信号判定）】单一内聚目标/一个可独立交付物 → "
        "solo（1 个 lead 连贯做完，不要为拆而拆）；2–4 个边界清楚、可各自验收的切片 → "
        "fanout/pipeline；切片独立度低于当前门槛"
        f"（{fan_t:.2f}）或净收益未过 {net_t:.2f} 时不要拆；超过 4 个切片或要递归时先探索再决定。"
        "宏观静态拆分最多 12 个子 Unit；动态委派每 Unit 最多 6 个、最多 3 波；"
        "需要更多时先证明第一波值得。"
    )


def delegation_reference_text() -> str:
    """可选参考文件 DELEGATION.md：只在确实要动态委派时才需要读。"""
    return (
        "## 动态委派（可选）\n\n"
        "只有当你发现在执行中确实存在边界清晰、可独立交付/验收、且并行或上下文隔离"
        "收益大于协调成本的子问题时才用。耦合强、共享状态多、接口说不清时不要拆。\n\n"
        "首选：把干净 JSON 写入项目工作区受控路径 "
        "`.agent-stack/requests/delegation.json`（相对工作区根目录），内容：\n\n"
        "```json\n"
        "{\n"
        "  \"reason\": \"为什么这块值得独立交出去（收益 > 协调成本）\",\n"
        "  \"parent_retains\": \"你保留什么整合/验收责任\",\n"
        "  \"children\": [{\n"
        "    \"name\": \"child-name\",\n"
        "    \"goal\": \"独立可交付的子目标\",\n"
        "    \"kind\": \"build|discover|design|verify|integrate|deliver\",\n"
        "    \"deliverable\": \"最终可检查的产物\",\n"
        "    \"acceptance\": \"怎样判定完成\",\n"
        "    \"interface\": \"输入/输出/边界\",\n"
        "    \"independence\": \"为何可独立推进\",\n"
        "    \"write_set\": [\"只写这里\"],\n"
        "    \"budget_share\": 0.3\n"
        "  }]\n"
        "}\n"
        "```\n\n"
        "写完文件后，在最终回复正文里用一句话说明已提交委派请求即可；控制面读取后会"
        "归档该文件，不会重复消费。旧写法（在最终回复末尾另起一段写 `DELEGATION_JSON:` "
        "跟同一个 JSON 对象）仅作为兼容保留；能用文件通道就用文件通道，不要把手搓大段 "
        "JSON 塞进对话流。\n\n"
        "规则很少但都是硬约束：一次最多 6 个子 Unit、每轮最多 3 波；"
        "`budget_share` 合计 ≤ 0.85（父级保留 ≥15% 给整合、验证和返工）；"
        "兄弟写集不能重叠，子目标不要复述父目标或互相重复；子 Unit 的材料与结果会"
        "受项目可见性边界保护。`signals` 可以省略——控制面会按子任务契约估算拆分收益；"
        "如你有特殊判断，也可以附 `signals` 对象补充（independent_slices / coupling / "
        "shared_state / interface_clarity / context_load / uncertainty / verifiability / "
        "risk 等，0..1）。\n\n"
        "子 Unit 完成后你会被恢复，需要读取它们的交付并整合、自测；"
        "若 partial_delivery 显示失败子 Unit：优先换策略重试并在对应 child 写 "
        "`replaces_unit_id=<失败子 Unit ID>`，旧失败分支会被替代退役，不能藏失败。"
        "若重试后仍决定降级交付/剪枝，首选把处置 JSON 写入项目工作区受控路径 "
        "`.agent-stack/requests/partial_disposition.json`（相对工作区根目录，"
        "控制面读取后归档），再在回复正文用一句话说明已提交处置请求；兼容旧写法："
        "在最终回复末尾另起一段写 `PARTIAL_DISPOSITION_JSON:`，跟一个 JSON 对象：\n\n"
        "```json\n{\"failed\":[{\"unit_id\":\"<失败子 Unit ID>\","
        "\"disposition\":\"degraded|pruned|replaced_by\","
        "\"unmet_acceptance\":[\"未满足的验收项\"],"
        "\"replaced_by\":\"可选已完成替代 Unit ID\"}]}\n```\n\n"
        "degraded/pruned 必须列明未满足验收，replaced_by 必须指向已完成 Unit；"
        "控制面只接受 partial_delivery 中已列出的失败子 Unit。"
    )


__all__ = [
    "MAX_DELEGATION_WAVES", "MAX_DYNAMIC_CHILDREN", "WORK_SHAPES",
    "REQUESTS_DIR", "DELEGATION_REQUEST_NAME", "REBUTTAL_REQUEST_NAME",
    "WorkSignals", "DelegationDecision", "assess", "verification_level",
    "validate_children", "signals_from_children", "parse_delegation_request",
    "decode_delegation_payload", "parse_delegation_payload",
    "request_path", "delegation_request_path", "archive_request_file",
    "consume_request_file",
    "guidance_text", "delegation_reference_text",
    "blend_signals", "structural_shape", "allocate_budget_shares",
]
