"""Unit 工作契约归一化（contracts 层，零依赖）。"""
from __future__ import annotations

from agent_stack.contracts.port import normalize_ports

SPEC_SCHEMA = "unit_spec_v1"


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
    return {
        "schema": SPEC_SCHEMA,
        "kind": str(pick("kind") or ""),
        "goal": str(goal or pick("goal") or ""),
        "deliverable": str(pick("deliverable") or ""),
        "acceptance": str(pick("acceptance") or ""),
        "interface": str(pick("interface") or ""),
        "independence": str(pick("independence") or ""),
        "budget_share": budget_share,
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
