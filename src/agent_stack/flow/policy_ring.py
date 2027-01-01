"""同心权限模型：Ring 0 绝对宪章区与 Ring 1 受控数值策略层。"""
from __future__ import annotations

import json
import math
from pathlib import Path

from agent_stack.runtime.paths import config_file

__all__ = [
    "RING0", "RING1", "POLICY_KNOBS_PATH", "POLICY_KNOBS_SCHEMA",
    "RING1_MAX_KEYS", "EVAL_RING0_PATTERN", "SECTIONS",
    "ring0_patterns", "ring1_path_hits", "load_policy_knobs",
    "section_values", "knob_domains", "flat_defaults",
    "validate_candidate_knobs", "is_ring1_candidate",
]

RING0 = "ring0"
RING1 = "ring1"
POLICY_KNOBS_PATH = "config/policy-knobs.json"
POLICY_KNOBS_SCHEMA = "policy_knobs_v1"
RING1_MAX_KEYS = 3
EVAL_RING0_PATTERN = "eval/**"
SECTIONS = ("plan_weights", "context_allocation", "delegation_thresholds")


def _num(value) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value)))


def clean_path(raw) -> str:
    text = str(raw or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.strip(".,;:()[]{}'\"`")


def ring0_patterns() -> list[str]:
    """Ring 0 绝对宪章区：config/frozen.json 全部路径及 eval/**，读不到即全冻结。"""
    path = config_file("frozen.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（冻结清单不可读时全冻结，绝不降级放行）
        return ["**"]
    patterns = [str(x) for x in (data or {}).get("frozen") or []] \
        if isinstance(data, dict) else []
    if not patterns:
        return ["**"]
    return list(dict.fromkeys([*patterns, EVAL_RING0_PATTERN]))


def ring1_path_hits(text: str = "", touched_paths=None) -> list[str]:
    """定位 Ring 1 唯一可写配置文件 config/policy-knobs.json 的提及与写集项。"""
    rows = touched_paths if isinstance(touched_paths, (list, tuple, set)) \
        else ([touched_paths] if touched_paths else [])
    hits: list[str] = []
    for raw in rows:
        p = clean_path(raw)
        if p == POLICY_KNOBS_PATH or p.endswith("/" + POLICY_KNOBS_PATH):
            hits.append(p)
    body = str(text or "").replace("\\", "/")
    if POLICY_KNOBS_PATH in body:
        hits.append(POLICY_KNOBS_PATH)
    return sorted(set(hits))


def load_policy_knobs(path: Path | None = None) -> dict | None:
    """读取 Ring 1 策略旋钮配置；形状/schema 非法返回 None 触发 fail-closed。"""
    p = path or config_file("policy-knobs.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（配置缺失或损坏时返回 None，消费方回落现役常量）
        return None
    if not isinstance(data, dict) or data.get("schema") != POLICY_KNOBS_SCHEMA:
        return None
    if not all(isinstance(data.get(s), dict) for s in SECTIONS):
        return None
    return data


def _valid_entry(entry) -> tuple[bool, float, tuple[float, float]]:
    if not isinstance(entry, dict) or not _num(entry.get("value")):
        return False, 0.0, (0.0, 0.0)
    domain = entry.get("domain")
    if not isinstance(domain, (list, tuple)) or len(domain) != 2 \
            or not _num(domain[0]) or not _num(domain[1]) \
            or float(domain[0]) > float(domain[1]):
        return False, 0.0, (0.0, 0.0)
    return True, float(entry["value"]), (float(domain[0]), float(domain[1]))


def section_values(section: str, defaults: dict,
                   *, path: Path | None = None) -> dict:
    """安全读取 Ring 1 生效覆盖值；缺省或越界逐位回落 defaults。"""
    cfg = load_policy_knobs(path)
    section_cfg = (cfg or {}).get(section) or {}
    out = dict(defaults)
    for key, default in defaults.items():
        ok, value, (lo, hi) = _valid_entry(section_cfg.get(key))
        if ok and lo <= value <= hi:
            out[key] = value
    return out


def knob_domains(*, path: Path | None = None) -> dict[str, tuple[float, float]]:
    """展平全部 Ring 1 旋钮的 [min, max] 合法域；配置不可读返回空表。"""
    cfg = load_policy_knobs(path)
    if cfg is None:
        return {}
    out: dict[str, tuple[float, float]] = {}
    for section in SECTIONS:
        for key, entry in (cfg[section] or {}).items():
            ok, _value, domain = _valid_entry(entry)
            if ok:
                out[key] = domain
    return out


def flat_defaults(*, path: Path | None = None) -> dict[str, float]:
    """展平全部 Ring 1 旋钮缺省值；配置不可读返回空表。"""
    cfg = load_policy_knobs(path)
    if cfg is None:
        return {}
    out: dict[str, float] = {}
    for section in SECTIONS:
        for key, entry in (cfg[section] or {}).items():
            ok, value, _domain = _valid_entry(entry)
            if ok:
                out[key] = value
    return out


def _flatten_candidate(candidate: dict, domains: dict,
                       sections: dict) -> tuple[dict, str]:
    flat: dict[str, float] = {}
    plan_keys = sections["plan_weights"]
    for key, value in candidate.items():
        if key == "weights" and isinstance(value, dict):
            for wk, wv in value.items():
                if wk not in plan_keys or not _num(wv):
                    return {}, f"Ring 1 未知或非数值计划权重：weights.{wk}"
                flat[wk] = float(wv)
            continue
        if key in SECTIONS and isinstance(value, dict):
            for sk, sv in value.items():
                if sk not in (sections.get(key) or {}) or not _num(sv):
                    return {}, f"Ring 1 未知或非数值旋钮：{key}.{sk}"
                flat[sk] = float(sv)
            continue
        if key not in domains or not _num(value):
            return {}, f"Ring 1 禁止修改未知或非数值旋钮：{key}"
        flat[key] = float(value)
    return flat, ""


def validate_candidate_knobs(candidate, *, path: Path | None = None
                             ) -> tuple[bool, str, dict]:
    """校验 Ring 1 候选旋钮：域内数值、≤3 键稀疏槽位、计划权重归一化守恒。"""
    cfg = load_policy_knobs(path)
    if cfg is None:
        return False, "Ring 1 策略配置不可读，禁止自动立项", {}
    if not isinstance(candidate, dict) or not candidate:
        return False, "Ring 1 提案缺少合法 candidate_knobs", {}
    domains = knob_domains(path=path)
    if not domains:
        return False, "Ring 1 合法域为空，禁止自动立项", {}
    sections = {s: set((cfg.get(s) or {}).keys()) for s in SECTIONS}
    plan_keys = sections["plan_weights"]
    flat, why = _flatten_candidate(candidate, domains, sections)
    if why:
        return False, why, {}
    for key, value in sorted(flat.items()):
        lo, hi = domains[key]
        if not lo <= value <= hi:
            return False, f"Ring 1 数值越界：{key}={value} 不在 [{lo}, {hi}]", {}
    if len(flat) > RING1_MAX_KEYS:
        return False, (f"稀疏槽位锁 L0：单次最多修改 {RING1_MAX_KEYS} 个键"
                       f"（实际 {len(flat)}）"), {}
    defaults = flat_defaults(path=path)
    if any(k in plan_keys for k in flat):
        merged = {k: defaults.get(k, 0.0) for k in plan_keys}
        merged.update({k: v for k, v in flat.items() if k in plan_keys})
        total = sum(merged.values())
        if abs(total - 1.0) > 1e-9:
            return False, f"plan_weights 归一化守恒被破坏：sum={total}", {}
    return True, "", {"flat": flat, "keys": sorted(flat), "count": len(flat)}


def is_ring1_candidate(prop: dict) -> bool:
    """TRACK_INV 且仅声明 config/policy-knobs.json 与 candidate_knobs 的提案。"""
    p = prop if isinstance(prop, dict) else {}
    cand = p.get("candidate_knobs")
    if not isinstance(cand, dict) or not cand:
        return False
    raw = str(p.get("track") or "").strip().upper()
    track = raw if raw in ("DOM", "INV") else (
        "DOM" if str(p.get("origin_kind") or "") == "external" else "INV")
    if track != "INV":
        return False
    paths = p.get("touched_paths")
    rows = paths if isinstance(paths, (list, tuple, set)) \
        else ([paths] if paths else [])
    return all(clean_path(raw_p) == POLICY_KNOBS_PATH for raw_p in rows)
