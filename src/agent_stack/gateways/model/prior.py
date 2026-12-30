"""厂商/平台限速规则（参考先验）与真实观测（事实）的统一读取口。

用户口径（2026-12-27）：**硬规则只当参考，模型真实状态才是事实。**

- **参考（reference）**：`config/rateplan.json`（手写厂商规则与 source）、
  `config/model-limits.json`（逐模型 rpm/rpd/tpm/tpd，由网关生成）。它们是
  公开文档/社区口径，常常过期、偏保守或偏乐观——只作为并发与启动节奏的
  **起点**，不是不可越过的硬墙。
- **事实（fact）**：`config/model-supply.json`（`supply.learn` 从真实 429
  间隔与突发峰值学出来的节奏）与运行期供应池观察到的 429/成功序列。事实
  与参考冲突时**以事实为准**：参考说能打更快但已被 429 打回 → 收紧；参考
  偏保守但连续成功无 429 → 逐步放宽。

本模块只读配置、零副作用（不写、不发请求），读不到即返回空参考：没有
规则时由调用方的类型默认与自适应兜底。按文件签名缓存，规则改动即时生效。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ...core import filecache

__all__ = ["Reference", "get", "hard_rules", "observed", "clear_cache"]


@dataclass(frozen=True)
class Reference:
    """一路供应商的参考先验 + 已学到的实测事实。"""

    provider: str
    rpm: float = 0.0
    rpd: float = 0.0
    tpm: float = 0.0
    tpd: float = 0.0
    scope: str = ""
    retry_after: bool = False
    daily_reset: str = ""
    source: str = ""              # 硬规则出处（rateplan 的 source / model-limits）
    origin: str = ""              # "rateplan" | "model-limits" | "learned" | ""
    spacing_s: float = 0.0        # 参考启动间隔 = 60/rpm
    learned_spacing_s: float = 0.0  # 真实 429 经验学到的间隔（事实）
    observed_burst60: int = 0     # 本机真实打出的 60s 突发峰值（事实）
    observed_ok_rate: float | None = None

    @property
    def effective_spacing_s(self) -> float:
        """有效节奏：真实学到的（事实）优先于硬规则折算（参考）。"""
        if self.learned_spacing_s > 0:
            return self.learned_spacing_s
        return self.spacing_s

    def as_dict(self) -> dict:
        return {
            "provider": self.provider, "rpm": self.rpm, "rpd": self.rpd,
            "tpm": self.tpm, "tpd": self.tpd, "scope": self.scope,
            "source": self.source, "origin": self.origin,
            "spacing_s": self.spacing_s,
            "learned_spacing_s": self.learned_spacing_s,
            "effective_spacing_s": round(self.effective_spacing_s, 3),
            "observed_burst60": self.observed_burst60,
            "observed_ok_rate": self.observed_ok_rate,
        }


def _num(v) -> float:
    if v is None or v == "":
        return 0.0
    try:
        n = float(v)
        return n if n > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _rateplan_path() -> Path:
    env = os.environ.get("AGENT_STACK_RATEPLAN_FILE", "").strip()
    if env:
        return Path(env).expanduser()
    try:
        import agent_stack.gateways.model.rateplan as _RP
        return Path(_RP._plan_path())
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到计划=无参考）
        return Path("config/rateplan.json")


def _limits_path() -> Path:
    env = os.environ.get("AGENT_STACK_MODEL_LIMITS_FILE", "").strip()
    if env:
        return Path(env).expanduser()
    try:
        import agent_stack.gateways.model.rateplan as _RP
        return Path(_RP._config_path("MODEL_LIMITS_FILE", "model-limits.json"))
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到逐模型表=无参考）
        return Path("config/model-limits.json")


def _supply_path() -> Path:
    env = os.environ.get("AGENT_STACK_SUPPLY_FILE", "").strip()
    if env:
        return Path(env).expanduser()
    try:
        import agent_stack.gateways.model.supply as _S
        return Path(_S._supply_file())
    except Exception:  # noqa: BLE001  # noqa: swallow（读不到学习结果=无事实）
        return Path("config/model-supply.json")


def hard_rules() -> dict:
    d = filecache.json_view(_rateplan_path(), None)
    return d if isinstance(d, dict) else {}


def observed() -> dict:
    d = filecache.json_view(_supply_path(), None)
    return d if isinstance(d, dict) else {}


def _model_limits() -> dict:
    d = filecache.json_view(_limits_path(), None)
    if not isinstance(d, dict):
        return {}
    m = d.get("models")
    return m if isinstance(m, dict) else {}


def clear_cache() -> None:
    """测试/热更新用：清掉已加载的配置视图（按签名缓存本身会自动失效）。"""
    for p in (_rateplan_path(), _limits_path(), _supply_path()):
        try:
            cache = getattr(filecache, "_CACHE", None)
            if isinstance(cache, dict):
                cache.pop(str(p), None)
        except Exception:  # noqa: BLE001  # noqa: swallow（缓存内部结构变化不外溢）
            pass


def _clean_model_key(model: str) -> str:
    m = str(model or "").strip()
    return m.split("::", 1)[1] if "::" in m else m


def _plan_provider(prov: str) -> dict:
    plan = hard_rules()
    provs = plan.get("providers") if isinstance(plan.get("providers"), dict) else {}
    return provs.get(prov) if isinstance(provs.get(prov), dict) else {}


def _override_fields(fields: dict, rows: list[str], ent: dict) -> None:
    """rateplan 的 models 覆盖（如 openrouter/free）> model-limits 逐模型表。"""
    overrides = ent.get("models") if isinstance(ent.get("models"), dict) else {}
    for m in rows:
        ov = overrides.get(m) or overrides.get(_clean_model_key(m))
        if isinstance(ov, dict):
            fields["rpm"] = _num(ov.get("rpm")) or fields["rpm"]
            fields["rpd"] = _num(ov.get("rpd")) or fields["rpd"]
            fields["tpm"] = _num(ov.get("tpm")) or fields["tpm"]
            fields["tpd"] = _num(ov.get("tpd")) or fields["tpd"]
            fields["source"] = fields["source"] or "rateplan:models"
            fields["origin"] = "rateplan"
            break


def _matched_model_limits(ml: dict, prov: str, rows: list[str]) -> list[dict]:
    """按精确模型名优先、同厂前缀兜底挑出 model-limits 条目。"""
    matched: list[dict] = []
    prefix = f"{prov}::"
    for key, val in ml.items():
        if not isinstance(val, dict):
            continue
        if rows and any(key == f"{prov}::{m}" or key == f"{prov}::{_clean_model_key(m)}"
                        or key == m for m in rows):
            matched.insert(0, val)
        elif key.startswith(prefix):
            matched.append(val)
    return matched


def _apply_model_limits(fields: dict, prov: str, rows: list[str]) -> None:
    """用 model-limits 逐模型表补全 rpm/rpd/tpm/tpd/scope 等字段。"""
    ml = _model_limits()
    if not ml:
        return
    for val in _matched_model_limits(ml, prov, rows):
        if fields["rpm"] > 0:
            break
        r = _num(val.get("rpm"))
        if r > 0:
            fields.update({
                "rpm": r,
                "rpd": fields["rpd"] or _num(val.get("rpd")),
                "tpm": fields["tpm"] or _num(val.get("tpm")),
                "tpd": fields["tpd"] or _num(val.get("tpd")),
                "scope": fields["scope"] or str(val.get("scope") or ""),
                "daily_reset": fields["daily_reset"] or str(val.get("daily_reset") or ""),
                "source": str(val.get("source") or "model-limits"),
                "origin": "model-limits",
            })
            break


def _apply_supply_facts(fields: dict, prov: str, rows: list[str]) -> None:
    """事实：model-supply.json 的供应商观测与按模型学到的 429 节奏。"""
    sup = observed()
    prov_fact = ((sup.get("providers") or {}).get(prov)
                 if isinstance(sup.get("providers"), dict) else {}) or {}
    learned = 0.0
    models_fact = sup.get("models") if isinstance(sup.get("models"), dict) else {}
    for m in rows:
        for key in (m, f"{prov}::{m}", _clean_model_key(m)):
            e = models_fact.get(key)
            if isinstance(e, dict):
                learned = max(learned, _num(e.get("spacing_s")))
    # 无模型名可对应时不猜：learned 保持 0.0（避免把别家节奏套到本家）。
    # 旧实现在这里写了 `learned = 0.0` 的自赋值死分支（审查 A4），已删。
    fields["learned"] = learned
    fields["burst"] = int(_num(prov_fact.get("burst60_peak")))
    ok_rate = prov_fact.get("ok_rate") if prov_fact else None
    fields["ok_rate"] = float(ok_rate) if ok_rate is not None else None


def get(provider: str, models: list[str] | tuple[str, ...] = ()) -> Reference:
    """合成一路供应商的参考先验与实测事实。

    `models` 给出该供应商实际会跑的模型（可选）：优先命中
    `provider::model` 的逐模型参考，以及 `model-supply.json` 里该模型
    真实学到的节奏。查不到时退回供应商级参考。
    """
    prov = str(provider or "").strip()
    if not prov:
        return Reference(provider="")
    rows = [str(m) for m in (models or ()) if str(m or "").strip()]
    ent = _plan_provider(prov)
    fields = {
        "rpm": _num(ent.get("rpm")),
        "rpd": _num(ent.get("rpd")),
        "tpm": _num(ent.get("tpm")),
        "tpd": _num(ent.get("tpd")),
        "scope": str(ent.get("scope") or ""),
        "retry_after": bool(ent.get("retry_after")),
        "daily_reset": str(ent.get("daily_reset") or ""),
        "source": str(ent.get("source") or ""),
        "origin": "rateplan" if ent else "",
    }
    _override_fields(fields, rows, ent)
    _apply_model_limits(fields, prov, rows)
    _apply_supply_facts(fields, prov, rows)
    spacing = (60.0 / fields["rpm"]) if fields["rpm"] > 0 else 0.0
    return Reference(
        provider=prov, rpm=fields["rpm"], rpd=fields["rpd"],
        tpm=fields["tpm"], tpd=fields["tpd"], scope=fields["scope"],
        retry_after=fields["retry_after"], daily_reset=fields["daily_reset"],
        source=fields["source"], origin=fields["origin"], spacing_s=spacing,
        learned_spacing_s=fields["learned"],
        observed_burst60=fields["burst"],
        observed_ok_rate=fields["ok_rate"],
    )
