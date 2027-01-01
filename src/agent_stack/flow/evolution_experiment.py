"""进化实验契约 —— 提案必须可证伪，落地必须验兑现。

此前闭环的最后一格是假的：fitness 只看 topic 是否 closed 与轮数，
``expected_benefit`` 是自由文本、从不对照真实指标。于是系统学到的是
"哪类提案容易交付"，不是"哪类提案真的让系统变好"——交付一个无用
甚至有害的改动照样拿正分（Goodhart：优化代理指标而非真实目标）。

本模块把每条提案收成一份**实验契约**（确定性纯函数，无 IO）：

    hypothesis   可证伪假设（自由文本，人/检查者读）
    metric       主指标名（只能取注册表内的真实可测指标）
    direction    higher / lower（由注册表定，不由提案自报）
    baseline     立项时该指标的实测值（程序采集，不采信自报）
    target       期望达到的值（提案可报，程序夹在合理区间）
    window_days  落地后观察窗（窗满才判兑现）
    min_samples  观察窗内最少样本（attempt 数），不够 = inconclusive
    guardrails   护栏指标上限/下限：主指标赢了但护栏破了 = regressed

判定（``evaluate``）四态：
- ``pending``      观察窗未满；
- ``confirmed``    主指标达到 target 且护栏未破；
- ``regressed``    主指标显著反向恶化，或护栏被突破；
- ``inconclusive`` 窗满但样本不足/指标测不到/改善未达 target 也未恶化。

机制来源（adopt/adapt，见 docs/SELF_EVOLUTION_ZH.md）：
- DGM/SICA 的"经验验证代替形式证明"（arXiv:2505.22954 /
  2504.15228）：改动必须过实测判据才算数——本系统此前只验
  "交付"，现在验"兑现"。
- GEPA 的 Pareto/护栏思想（arXiv:2507.19457，MIT）：不把多维
  效果压成单标量就完事，主指标之外设不可交易的护栏维度。
- calibration 既有纪律：样本门槛、调后评估、变差回滚——同一
  思想从阈值推广到提案。

纪律：
- 指标只能取注册表（``METRICS``）：提案自创指标 = 无法自动
  复测 = 不算实验，降级为无实验提案（评分扣分、fitness 封顶）。
- baseline 由程序在立项时从内部指标实测回填，提案自报的
  baseline 只作参考不采信（防把基线报差刷改善幅度）。
- 判定只用确定性算术，每项都进 ``detail`` 可核对。
"""
from __future__ import annotations

__all__ = [
    "METRICS", "normalize_experiment", "derive_experiment",
    "metric_value", "evaluate", "experiment_quality",
    "cop_window", "l0_lock_ok",
]


def cop_window(topic_rows: list[dict]) -> dict:
    """窗口级 CoP 聚合：cop_tokens = sum(tokens) / max(1, passed_topics)。"""
    rows = [r for r in (topic_rows or []) if isinstance(r, dict)]
    total = 0
    for r in rows:
        v = r.get("tokens")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            total += int(v)
    passed = sum(1 for r in rows if r.get("delivered_ok") is True)
    return {"topics": len(rows), "passed_topics": passed,
            "total_attempt_tokens": total,
            "cop_tokens": round(total / max(1, passed), 2)}


def l0_lock_ok(prop: dict, *, max_paths: int = 2) -> tuple[bool, str]:
    """系统不变式提案的 L0 稀疏锁：单条最多触及 2 条路径，超限拒止。"""
    touched = [str(p).strip() for p in (prop or {}).get("touched_paths") or []
               if str(p or "").strip()]
    if len(touched) > max_paths:
        return False, (f"系统不变式提案触及 {len(touched)} 条路径"
                       f"（L0>{max_paths}）：一次只锁一条不变式，"
                       "拆分成多个提案")
    return True, ""

def _success_rate(m: dict):
    w = m.get("window_recent") or {}
    v = w.get("success_rate")
    return (float(v) if isinstance(v, (int, float)) else None,
            int(w.get("judged") or 0))


def _tokens_per_attempt(m: dict):
    w = m.get("window_recent") or {}
    v = w.get("tokens_per_attempt")
    if not isinstance(v, (int, float)):
        v = m.get("tokens_per_attempt")
    return (float(v) if isinstance(v, (int, float)) else None,
            int(w.get("attempts") or m.get("attempts") or 0))


def _disagreement_rate(m: dict):
    attempts = int(m.get("attempts") or 0)
    if not attempts:
        return None, 0
    return (round(int(m.get("checker_disagreements") or 0) / attempts, 4),
            attempts)


def _failure_mode_total(m: dict):
    modes = m.get("failure_modes") or []
    total = 0
    for item in modes:
        try:
            total += int(item[1])
        except (TypeError, ValueError, IndexError):  # noqa: swallow（坏条目跳过，其余失败模式照计）
            continue
    attempts = int(m.get("attempts") or 0)
    if not attempts:
        return None, 0
    return round(total / attempts, 4), attempts


METRICS = {
    "success_rate": {
        "direction": "higher", "extract": _success_rate,
        "default_rel_target": 0.05, "regress_rel": 0.05,
        "label": "近窗 attempt 成功率",
    },
    "tokens_per_attempt": {
        "direction": "lower", "extract": _tokens_per_attempt,
        "default_rel_target": 0.10, "regress_rel": 0.15,
        "label": "近窗每 attempt token",
    },
    "checker_disagreement_rate": {
        "direction": "lower", "extract": _disagreement_rate,
        "default_rel_target": 0.20, "regress_rel": 0.25,
        "label": "checker 分歧率",
    },
    "failure_mode_rate": {
        "direction": "lower", "extract": _failure_mode_total,
        "default_rel_target": 0.20, "regress_rel": 0.25,
        "label": "Top 失败模式发生率",
    },
}

_THEME_METRIC = (
    (("context", "token", "成本", "上下文", "记忆"), "tokens_per_attempt"),
    (("checker", "verification", "验证", "审查", "分歧"),
     "checker_disagreement_rate"),
    (("failure-mode", "失败模式", "返工"), "failure_mode_rate"),
)

DEFAULT_WINDOW_DAYS = 7
DEFAULT_MIN_SAMPLES = 20
DEFAULT_NOISE_DELTA = 0.02
_COP_BASELINE_KEYS = ("cop_baseline", "cop_tokens_baseline",
                      "baseline_cop_tokens", "l2_cop_baseline")


def _cop_value(metrics: dict | None):
    """Extract window cop_tokens from metrics (cop_window/cop_tokens/topic_rows)."""
    if not isinstance(metrics, dict):
        return None
    window = metrics.get("cop_window")
    if isinstance(window, dict):
        val = window.get("cop_tokens")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    val = metrics.get("cop_tokens")
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    rows = metrics.get("topic_rows")
    if rows is None:
        rows = metrics.get("topic_window")
    if isinstance(rows, list) and rows:
        return float(cop_window(rows)["cop_tokens"])
    return None


def _cop_baseline(exp: dict):
    for key in _COP_BASELINE_KEYS:
        val = (exp or {}).get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
    return None


def _noise_delta(exp: dict) -> float:
    for key in ("delta", "noise_delta"):
        val = (exp or {}).get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val)
    return DEFAULT_NOISE_DELTA


def metric_value(name: str, metrics: dict | None):
    """(value, samples)；指标不在注册表或测不到 → (None, samples)。"""
    spec = METRICS.get(str(name or ""))
    if spec is None or not isinstance(metrics, dict):
        return None, 0
    return spec["extract"](metrics)


def _clamp_target(name: str, baseline: float, target: float) -> float:
    """target 夹在合理区间：方向必须对、幅度不能荒谬。

    自报 target 若方向反了（声称改善却把目标定得更差）直接
    换成默认幅度——不让提案用一个必达的假目标刷 confirmed。
    """
    spec = METRICS[name]
    rel = spec["default_rel_target"]
    if spec["direction"] == "higher":
        lo = baseline * (1 + rel * 0.2)
        hi = min(1.0, baseline * (1 + rel * 6)) if name == "success_rate" \
            else baseline * (1 + rel * 6)
        if target <= baseline:
            target = baseline * (1 + rel)
        return round(min(max(target, lo), max(hi, lo)), 4)
    hi = baseline * (1 - rel * 0.2)
    lo = baseline * (1 - min(rel * 6, 0.9))
    if target >= baseline:
        target = baseline * (1 - rel)
    return round(max(min(target, hi), lo), 4)


def normalize_experiment(raw) -> dict | None:
    """清洗提案自报的实验契约；指标不在注册表 → None（不算实验）。"""
    if not isinstance(raw, dict):
        return None
    metric = str(raw.get("metric") or "").strip()
    if metric not in METRICS:
        return None
    out = {
        "metric": metric,
        "direction": METRICS[metric]["direction"],
        "hypothesis": str(raw.get("hypothesis") or "")[:400],
        "window_days": DEFAULT_WINDOW_DAYS,
        "min_samples": DEFAULT_MIN_SAMPLES,
        "source": "proposed",
    }
    try:
        wd = int(raw.get("window_days") or DEFAULT_WINDOW_DAYS)
        out["window_days"] = min(max(wd, 1), 60)
    except (TypeError, ValueError):  # noqa: swallow（坏值回落默认窗/样本，不猜）
        pass
    try:
        ms = int(raw.get("min_samples") or DEFAULT_MIN_SAMPLES)
        out["min_samples"] = min(max(ms, 1), 10000)
    except (TypeError, ValueError):  # noqa: swallow（坏值回落默认窗/样本，不猜）
        pass
    for key in ("baseline", "target"):
        v = raw.get(key)
        if isinstance(v, (int, float)):
            out[key] = float(v)
    guards = raw.get("guardrails")
    if isinstance(guards, dict):
        clean = {}
        for gname, bound in guards.items():
            if gname in METRICS and gname != metric and \
                    isinstance(bound, (int, float)):
                clean[str(gname)] = float(bound)
        if clean:
            out["guardrails"] = clean
    return out


def _default_guardrails(metric: str, metrics: dict | None) -> dict:
    """默认护栏：成功率不许跌、成本不许爆——除非它就是主指标。"""
    guards = {}
    if metric != "success_rate":
        v, _ = metric_value("success_rate", metrics)
        if v is not None:
            guards["success_rate"] = round(max(v - 0.05, 0.0), 4)
    if metric != "tokens_per_attempt":
        v, _ = metric_value("tokens_per_attempt", metrics)
        if v is not None:
            guards["tokens_per_attempt"] = round(v * 1.2, 2)
    return guards


def derive_experiment(prop: dict, metrics: dict | None) -> dict | None:
    """为提案派生/补全实验契约，baseline 以实测为准。

    提案自报了合法实验 → 保留其 metric/target/hypothesis，
    baseline 用当前实测覆盖（防刷基线）；没报 → 按主题派生
    默认指标与 target。指标测不到（无运行数据）→ 返回契约
    但 baseline=None，判定侧会走 inconclusive，不伪造基线。
    """
    exp = normalize_experiment((prop or {}).get("experiment"))
    if exp is None:
        hay = " ".join(str((prop or {}).get(k) or "") for k in
                       ("theme", "problem", "proposal")).lower()
        metric = "success_rate"
        for keys, name in _THEME_METRIC:
            if any(k in hay for k in keys):
                metric = name
                break
        exp = {
            "metric": metric,
            "direction": METRICS[metric]["direction"],
            "hypothesis": str((prop or {}).get("expected_benefit")
                              or "")[:400],
            "window_days": DEFAULT_WINDOW_DAYS,
            "min_samples": DEFAULT_MIN_SAMPLES,
            "source": "derived",
        }
    baseline, samples = metric_value(exp["metric"], metrics)
    exp["baseline"] = baseline
    exp["baseline_samples"] = samples
    if baseline is not None:
        rel = METRICS[exp["metric"]]["default_rel_target"]
        default_target = baseline * (
            1 + rel if exp["direction"] == "higher" else 1 - rel)
        exp["target"] = _clamp_target(
            exp["metric"], baseline,
            float(exp.get("target") or default_target))
    else:
        exp.pop("target", None)
    if not exp.get("guardrails"):
        guards = _default_guardrails(exp["metric"], metrics)
        if guards:
            exp["guardrails"] = guards
    cop_now = _cop_value(metrics)
    if cop_now is not None and _cop_baseline(exp) is None:
        exp["cop_baseline"] = cop_now
    return exp


def experiment_quality(prop: dict) -> float:
    """实验契约完整度 0..1（评分用）：自报且带假设 > 派生 > 无。"""
    exp = (prop or {}).get("experiment")
    if not isinstance(exp, dict) or exp.get("metric") not in METRICS:
        return 0.0
    q = 0.5
    if exp.get("source") == "proposed":
        q += 0.2
    if str(exp.get("hypothesis") or "").strip():
        q += 0.15
    if isinstance(exp.get("target"), (int, float)):
        q += 0.15
    return round(min(q, 1.0), 3)


def _evaluate_zero_base(spec, current, out: dict) -> dict:
    """基线为 0：相对改善无定义。lower 指标保持 0 = 兑现，
    涨上去 = 回归；higher 指标从 0 涨 = 兑现。"""
    improved = current > 0 if spec["direction"] == "higher" \
        else current == 0
    out["realized_rel"] = 1.0 if improved else -1.0
    out["verdict"] = "confirmed" if improved else "regressed"
    out["detail"] = f"基线为 0，现值 {current}"
    return out


def _guardrail_breaches(exp: dict, metrics: dict | None) -> list[dict]:
    """护栏先判：主指标赢了但把系统别处搞坏，整体算 regressed。"""
    breaches: list[dict] = []
    for gname, bound in (exp.get("guardrails") or {}).items():
        gval, _ = metric_value(gname, metrics)
        if gval is None:
            continue
        gdir = METRICS[gname]["direction"]
        breached = gval < bound if gdir == "higher" else gval > bound
        if breached:
            breaches.append(
                {"metric": gname, "value": gval, "bound": bound})
    return breaches


def evaluate(exp: dict, metrics: dict | None, *,
             elapsed_days: float) -> dict:
    """观察窗判定。返回 {verdict, metric, baseline, current,
    target, realized_rel, samples, guardrail_breaches, detail}。

    realized_rel 是带符号的相对改善（正=变好），fitness 与
    战绩直接吃它——学习信号从"交付了"升级为"改善了多少"。
    """
    exp = exp or {}
    metric = str(exp.get("metric") or "")
    spec = METRICS.get(metric)
    base = exp.get("baseline")
    out = {"verdict": "inconclusive", "metric": metric,
           "baseline": base, "target": exp.get("target"),
           "current": None, "realized_rel": None, "samples": 0,
           "guardrail_breaches": [], "detail": "",
           "delta": _noise_delta(exp), "cop_tokens": None,
           "cop_baseline": _cop_baseline(exp), "l2_breached": False}
    if spec is None or not isinstance(base, (int, float)):
        out["detail"] = "无合法实验契约或基线未实测，无法判定兑现"
        return out
    if elapsed_days < float(exp.get("window_days")
                            or DEFAULT_WINDOW_DAYS):
        out["verdict"] = "pending"
        out["detail"] = (f"观察窗未满（{elapsed_days:.1f}/"
                         f"{exp.get('window_days')} 天）")
        return out
    current, samples = metric_value(metric, metrics)
    out["current"] = current
    out["samples"] = samples
    if current is None or samples < int(exp.get("min_samples")
                                         or DEFAULT_MIN_SAMPLES):
        out["detail"] = (f"样本不足（{samples}/"
                         f"{exp.get('min_samples')}）或指标测不到")
        return out
    cur_cop = _cop_value(metrics)
    if cur_cop is not None:
        out["cop_tokens"] = cur_cop
    if cur_cop is not None and out["cop_baseline"] is not None \
            and cur_cop > out["cop_baseline"]:
        out["l2_breached"] = True
    if base == 0:
        _evaluate_zero_base(spec, current, out)
        if out["l2_breached"]:
            out["verdict"] = "regressed"
            out["detail"] = (f"L2 购买力基线锁突破：cop_tokens "
                             f"{out['cop_tokens']} > {out['cop_baseline']}")
        return out
    delta_rel = (current - base) / abs(base)
    realized = delta_rel if spec["direction"] == "higher" else -delta_rel
    out["realized_rel"] = round(realized, 4)
    out["guardrail_breaches"] = _guardrail_breaches(exp, metrics)
    target = exp.get("target")
    hit = False
    if isinstance(target, (int, float)):
        hit = current >= target if spec["direction"] == "higher" \
            else current <= target
    delta = out["delta"]
    if out["guardrail_breaches"]:
        out["verdict"] = "regressed"
        out["detail"] = f"护栏突破 {out['guardrail_breaches']}"
    elif out["l2_breached"]:
        out["verdict"] = "regressed"
        out["detail"] = (f"L2 购买力基线锁突破：cop_tokens "
                         f"{out['cop_tokens']} > {out['cop_baseline']}")
    elif hit and realized >= delta:
        out["verdict"] = "confirmed"
        out["detail"] = (f"{spec['label']} {base} → {current}"
                         f"（目标 {target}，相对改善 {realized:+.1%}"
                         f"，跨过噪声带 δ={delta:.2%}）")
    elif hit:
        out["detail"] = (f"{spec['label']} {base} → {current}"
                         f"（相对改善 {realized:+.1%} 未跨过噪声带 δ={delta:.2%}）")
    elif realized <= -spec["regress_rel"]:
        out["verdict"] = "regressed"
        out["detail"] = (f"{spec['label']} {base} → {current}"
                         f"（相对恶化 {realized:+.1%}，超噪声带 "
                         f"{spec['regress_rel']:.0%}）")
    else:
        out["detail"] = (f"{spec['label']} {base} → {current}"
                         f"（相对变化 {realized:+.1%}，未达目标也未"
                         "显著恶化）")
    return out
