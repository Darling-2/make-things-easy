"""Unit 工作契约归一化（contracts 层，零依赖）。"""
from __future__ import annotations

from agent_stack.contracts.port import normalize_ports

SPEC_SCHEMA = "unit_spec_v1"

#: 分解决策形状词表（与 flow.quad_delegation.WORK_SHAPES 同步；contracts
#: 零依赖不能反向 import flow，词表在此声明、由测试锁一致）。
WORK_SHAPES = frozenset({
    "solo", "scout_solo", "fanout", "pipeline", "tree", "tournament",
})
_SIGNAL_KEYS = (
    "independent_slices", "coupling", "shared_state", "interface_clarity",
    "context_load", "uncertainty", "verifiability", "risk",
    "irreversibility", "latency_pressure", "budget_pressure",
)

_COGNITIVE_HINTS = (
    ("search", ("search", "research", "investigat", "explore", "调研", "搜索", "探索", "查")),
    ("code", ("code", "implement", "fix", "refactor", "build", "开发", "实现", "修复", "重构")),
    ("write", ("write", "report", "doc", "draft", "写作", "报告", "文档")),
)


def cognitive_type(kind: str, goal: str = "") -> str:
    """借鉴 ROMA/WriteHERE 的 type specification：分解时标注认知类型。

    think/write/search/code 四类，供选模与 effort 路由；未知归 think。
    """
    text = f"{kind} {goal}".lower()
    for name, hints in _COGNITIVE_HINTS:
        if any(h in text for h in hints):
            return name
    return "think"


def normalize_spec(raw: dict | None, *, goal: str = "") -> dict:
    """把子 Unit 契约归一成一等 spec；旧记录缺字段时保持空值而非编造。"""
    raw = raw if isinstance(raw, dict) else {}
    contract = raw.get("child_contract") if isinstance(
        raw.get("child_contract"), dict) else {}
    delegation = raw.get("delegation") if isinstance(
        raw.get("delegation"), dict) else {}

    def pick(*keys: str):
        for source in (raw, contract, delegation):
            for key in keys:
                value = source.get(key)
                if value not in (None, "", [], {}):
                    return value
        return ""

    def text(*keys: str) -> str:
        """文本字段规整：模型偶尔把 acceptance/deliverable 写成列表，
        str(list) 会把 Python repr 塞进契约；逐项拼接才是原意。"""
        value = pick(*keys)
        if isinstance(value, (list, tuple)):
            return "；".join(str(x).strip() for x in value
                             if str(x).strip())[:2000]
        if isinstance(value, dict):
            return ""
        return str(value or "")

    budget_share = pick("budget_share")
    try:
        budget_share = float(budget_share) if budget_share != "" else None
    except (TypeError, ValueError):
        budget_share = None
    ports = raw.get("ports") if isinstance(raw.get("ports"), dict) else {}
    if not ports:
        ports = contract.get("ports") if isinstance(contract.get("ports"), dict) else {}
    write_set = pick("write_set")
    if not isinstance(write_set, list):
        write_set = []
    shape = str(pick("shape") or "").strip().lower()
    if shape not in WORK_SHAPES:
        shape = ""
    raw_signals = pick("signals")
    signals = {}
    if isinstance(raw_signals, dict):
        for key in _SIGNAL_KEYS:
            try:
                signals[key] = round(max(0.0, min(1.0, float(raw_signals[key]))), 4)
            except (KeyError, TypeError, ValueError):  # noqa: swallow（坏信号键丢弃，其余保留）
                continue
    raw_estimates = pick("estimates")
    estimates = {}
    if isinstance(raw_estimates, dict):
        for key in ("calls", "tokens", "wall_s", "files"):
            try:
                estimates[key] = max(0.0, float(raw_estimates[key]))
            except (KeyError, TypeError, ValueError):  # noqa: swallow（坏信号键丢弃，其余保留）
                continue
    return {
        "schema": SPEC_SCHEMA,
        # name/shape 保真：shape 是 attempt 账本与校准层分组的键
        # （quad_runner 读 u.spec.shape），以前 normalize 在这里丢掉，
        # 校准的 shape 统计永远是空组。
        "name": text("name"),
        "shape": text("shape"),
        "kind": str(pick("kind") or ""),
        "agent": str(pick("agent") or ""),
        "cognitive_type": cognitive_type(str(pick("kind") or ""),
                                         str(goal or pick("goal") or "")),
        "goal": str(goal or pick("goal") or ""),
        "deliverable": text("deliverable"),
        "acceptance": text("acceptance"),
        "interface": text("interface"),
        "independence": text("independence"),
        "budget_share": budget_share,
        "shape": shape,
        "signals": signals,
        "estimates": estimates,
        "risk": pick("risk"),
        "uncertainty": pick("uncertainty"),
        "write_set": [str(x) for x in write_set if str(x).strip()][:32],
        "ports": {
            "inputs": normalize_ports(
                ports.get("inputs") if isinstance(ports.get("inputs"), list)
                else pick("inputs")),
            "outputs": normalize_ports(
                ports.get("outputs") if isinstance(ports.get("outputs"), list)
                else pick("outputs")),
        },
    }
