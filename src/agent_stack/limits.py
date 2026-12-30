"""全系统节流的唯一读写口。

设计约束：
  * 只有 config/limits.json 一份真值。各闸门脚本一律从这里取，不再各自持有常量。
  * 网页端（agent-dashboard 的 /api/limits）与 CLI（python3 -m agent_stack.limits）
    写的是同一个文件，原子写 + 校验，下一轮生效，不需要重启。
  * 本文件管的是**节流**，不是**护栏**。frozen.json / allowed_paths / 双盲审计 /
    沙箱 / priv-exec 白名单不从这里取值，调限额不会削弱它们。
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
from pathlib import Path

from agent_stack.core import filecache
from agent_stack.store.jsonio import atomic_json

# 路径唯一推导在 runtime.paths，调用时求值、不在 import 时冻结。
# 旧版 STACK=parents[2] + Path.home()：不认 AGENT_STACK_ROOT /
# AGENT_STACK_HOME——bin/agent-stack 注入的 ROOT 指向另一棵树时面板
# 读写的是源码树那份 limits.json（与 config_cli 校验的那份分叉），
# 隔离环境（只设 AGENT_STACK_HOME）里审计日志/Hermes 配置还会写进
# 真 ~/life、~/.hermes。外部显式赋值（测试重绑 LIMITS_FILE 等）即
# 覆盖：赋值进模块命名空间后内部解析器优先认它，删掉赋值恢复动态。
from agent_stack.runtime.paths import config_file as _config_file
from agent_stack.runtime.paths import home as _home
from agent_stack.runtime.paths import stack_root as _stack_root
from agent_stack.limits_schema import (  # noqa: F401  re-export
    BOOLS, FLOORS, LABELS, LISTS, PRESET_EXEMPT, PRESETS, RANGE,
    SAFE_FALLBACK,
)


def _path(name: str) -> Path:
    """路径常量解析：显式重绑 > runtime.paths 动态推导。"""
    override = globals().get(name)
    if override is not None:
        return Path(override)
    if name == "STACK":
        return _stack_root()
    if name == "LIMITS_FILE":
        return _config_file("limits.json")
    # 自主循环的兜底副本：面板可读时它被 overlay_life() 覆盖，面板读不到
    # 时它就是真值。所以这里的值必须和面板保持一致，否则"限额面板上
    # 关掉的那条限制"会在一次读不到面板的时候自己回来。见 apply_life()。
    if name == "LIFE_CFG":
        return _config_file("life.json")
    if name == "AUDIT_LOG":
        return _home() / "life" / "limits-audit.jsonl"
    hermes = _home() / ".hermes"
    if name == "HERMES":
        return hermes
    if name == "HERMES_CFG":
        return hermes / "config.yaml"
    profile = {"HERMES_LIFE": "life", "HERMES_WORKER": "worker",
               "HERMES_MANAGER": "manager"}.get(name)
    if profile:
        return hermes / "profiles" / profile / "config.yaml"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_PATH_NAMES = ("STACK", "LIMITS_FILE", "LIFE_CFG", "AUDIT_LOG", "HERMES",
               "HERMES_CFG", "HERMES_LIFE", "HERMES_WORKER", "HERMES_MANAGER")


def __getattr__(name: str):
    if name in _PATH_NAMES:
        return _path(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_PATH_NAMES))

# ── unit.* 的 fail-closed 加载闸（B0b）────────────────────────────────────
#
# 闸是本批 unit.* 键（max_depth / turnaround / contracts / b3_gate_passed /
# topic_max_calls / topic_max_tokens / topic_max_active_wall_h / max_total_units /
# depth_override）的唯一消费者：改面板文件里这些键的值会改变 load() 的结果
# （放行 or 抛 UnitGateError），这条行为变化由 tests/test-unit-gate.py 钉住。
# 其余键（max_repair / max_supplement / contract_revision_cap /
# budget_soft_ratio / budget_suspend_max_h）消费者在 flow 层。
# digest_max_tokens / digest_supplement_max_tokens 已删：全仓无消费点，
# digest 注入截断早已由 flow/context_budget 动态口径接管，留着是
# 会撒谎的旋钮（改它什么都不发生）。旧面板文件残留同名键会被合并
# 透传但无人读，下次保存即消失。

#: 闸内的缺省口径：键缺省时按「未配置」处理——开关=关、预算=0（0=未配，
#: 不是不限量）、max_depth=1（单层，不触发规则③）。与 SAFE_FALLBACK["unit"]
#: 的唯一差别：那里 max_total_units 出厂 40（合并路径永远有值），这里按 0 判——
#: 直接喂裸 cfg 的负向用例（W4）里「四项预算未配」必须报满 4 条。
_UNIT_GATE_DEFAULTS: dict[str, object] = {
    "max_depth": 1, "turnaround": False, "contracts": False,
    "b3_gate_passed": False,
    "dynamic_budget": False, "require_independent_checker": False,
    "topic_max_calls": 0, "topic_max_tokens": 0,
    "topic_max_active_wall_h": 0.0, "max_total_units": 0,
    "depth_override": [],
}
#: 规则①要求必须全 >0 的四项预算。
_UNIT_BUDGET_KEYS = ("topic_max_calls", "topic_max_tokens",
                     "topic_max_active_wall_h", "max_total_units")


class UnitGateError(RuntimeError):
    """unit.* 配置未通过 fail-closed 加载闸（违规项全部列在消息里）。"""


def as_bool(v) -> bool:
    """配置布尔读法：bool/None 保持原义；字符串只认 1/true/yes/on。

    手工把配置值改成 "true"/"1" 也算开；intake/quad 的开关读法共用这一份。
    """
    if isinstance(v, bool) or v is None:
        return bool(v)
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _unit_bool(u: dict, key: str) -> bool:
    """布尔读法与 _validate 的写入口径一致：手工把值改成 "true" 也算开。"""
    return as_bool(u.get(key, _UNIT_GATE_DEFAULTS[key]))


def _unit_num(u: dict, key: str):
    """读数值；读不懂（脏值/类型不对）按「未配置」返回 None。"""
    try:
        return float(u.get(key, _UNIT_GATE_DEFAULTS[key]))
    except (TypeError, ValueError):
        return None


def _depth_override_problems(u: dict) -> list[str]:
    """depth_override 的形状校验：形状坏 = 配置不可信 = fail-closed。"""
    ov = u.get("depth_override", _UNIT_GATE_DEFAULTS["depth_override"])
    if ov is None:
        return []
    if not isinstance(ov, list):
        return [f"unit.depth_override 必须是列表（当前 {type(ov).__name__}）"]
    problems: list[str] = []
    for i, el in enumerate(ov):
        if not isinstance(el, dict):
            problems.append(
                f"unit.depth_override[{i}] 必须是对象（当前 {type(el).__name__}）")
            continue
        if "topic" not in el:
            problems.append(f"unit.depth_override[{i}] 缺 topic 键（当前 {el!r}）")
        elif not isinstance(el["topic"], str) or not el["topic"].strip():
            problems.append(f"unit.depth_override[{i}].topic 必须是非空字符串"
                            f"（当前 {el['topic']!r}）")
        if "max_depth" not in el:
            problems.append(
                f"unit.depth_override[{i}] 缺 max_depth 键（当前 {el!r}）")
        else:
            try:
                md = float(el["max_depth"])
            except (TypeError, ValueError):
                problems.append(f"unit.depth_override[{i}].max_depth 必须是数字"
                                f"（当前 {el['max_depth']!r}）")
            else:
                if not 1 <= md <= 4:
                    problems.append(f"unit.depth_override[{i}].max_depth="
                                    f"{el['max_depth']!r} 超出 [1,4]")
    return problems


def unit_gate_problems(cfg: dict) -> list[str]:
    """unit.* 开关组合的 fail-closed 判定（纯函数：不改 cfg、不读盘）。

    规则（B0b 任务书 §3）：
      ① unit.max_depth>1 ∨ depth_override 非空 ∨ turnaround ∨ contracts
         ⇒ topic_max_calls / topic_max_tokens / topic_max_active_wall_h /
         max_total_units 四项预算必须全 >0，缺一项报一条；
      ② contracts ∧ ¬turnaround ⇒ 违规（契约层不能跑在往返机制之外）；
      ③ max_depth>1 ⇒ 必须 turnaround ∧ contracts ∧ b3_gate_passed
        （depth_override 单独开树不受 ③，但仍受 ①）。
    depth_override 的形状违规（非列表 / 元素缺 topic、max_depth /
    max_depth 出 [1,4] 域）各自单报。没有 unit 段或全默认 ⇒ 返回 []。
    """
    if not isinstance(cfg, dict):
        return ["limits 配置必须是对象"]
    u = cfg.get("unit")
    if u is None:
        return []                 # 没有 unit 段 = 一切默认关 = 零违规
    if not isinstance(u, dict):
        return [f"unit 段必须是对象（当前 {type(u).__name__}）"]
    problems: list[str] = []
    problems.extend(_depth_override_problems(u))
    md = _unit_num(u, "max_depth")
    if md is None:
        problems.append(
            f"unit.max_depth 必须是数字（当前 {u.get('max_depth')!r}）")
    elif md < 0:
        problems.append(
            f"unit.max_depth 必须 >=0（当前 {u.get('max_depth')!r}；0=动态）")
    md_on = md is not None and md > 1
    ov = u.get("depth_override", _UNIT_GATE_DEFAULTS["depth_override"])
    ov_on = bool(ov) if ov is not None else False
    ta = _unit_bool(u, "turnaround")
    ct = _unit_bool(u, "contracts")
    problems.extend(_unit_gate_enabled_problems(
        u, md_on=md_on, ov_on=ov_on, ta=ta, ct=ct))
    return problems


def _unit_gate_enabled_problems(u: dict, *, md_on: bool, ov_on: bool,
                                ta: bool, ct: bool) -> list[str]:
    """规则①②③的拆分：校验 unit.* 启用后的预算与开关组合。"""
    problems: list[str] = []
    dyn = _unit_bool(u, "dynamic_budget")
    if md_on or ov_on or ta or ct:            # 规则①
        for key in _UNIT_BUDGET_KEYS:
            n = _unit_num(u, key)
            if dyn and key == "max_total_units":
                # 动态预算：0 = 由真实 calls/tokens/时长推导，不是“未配置”。
                if n is None or n < 0:
                    problems.append(
                        f"unit.{key} 必须是 >=0 的数字（当前 "
                        f"{u.get(key, _UNIT_GATE_DEFAULTS[key])!r}；0=按真实资源动态推导）")
                continue
            if n is None or not n > 0:
                problems.append(
                    f"unit.{key} 必须 >0（当前 {u.get(key, _UNIT_GATE_DEFAULTS[key])!r}，"
                    "0=未配）：单元系统已启用（unit.max_depth>1 / "
                    "unit.depth_override 非空 / unit.turnaround / unit.contracts 任一）")
    if ct and not ta:                          # 规则②
        problems.append(
            "unit.contracts=true 需要 unit.turnaround=true"
            f"（当前 unit.turnaround={u.get('turnaround', _UNIT_GATE_DEFAULTS['turnaround'])!r}）")
    if md_on:                                  # 规则③（depth_override 不受③）
        for on, key in ((ta, "turnaround"), (ct, "contracts"),
                        (_unit_bool(u, "b3_gate_passed"), "b3_gate_passed")):
            if not on:
                problems.append(
                    f"unit.{key} 必须 =true"
                    f"（当前 {u.get(key, _UNIT_GATE_DEFAULTS[key])!r}）："
                    "unit.max_depth>1 需要完整的往返机制与 B3 门禁")
    return problems


def unit_budget(ul: dict | None = None) -> dict:
    """根 Unit 预算快照（四键口径的唯一出处）。

    受理（flow / 外部 gateway intake）、Quad 推进兜底回填、旧 unit_runner
    首戳都写这组键；预算硬闸的读方 `_budgets()` 认 `max_*` 这套名字。
    多写或漏写一个键 = 某项上限静默失效，所以只留这一份推导。
    """
    u = ul if isinstance(ul, dict) else {}
    return {
        "max_calls": int(u.get("topic_max_calls") or 0),
        "max_tokens": int(u.get("topic_max_tokens") or 0),
        "max_active_wall_h": float(u.get("topic_max_active_wall_h") or 0.0),
        "max_total_units": int(u.get("max_total_units") or 0),
    }


def intake_admission_problems(cfg: dict) -> list[str]:
    """新任务受理前的 fail-closed 准入判定（纯函数：不改 cfg、不读盘）。

    flow.intake.submit 与 gateways.external.intake.submit 共用这一份：
    两条入口只要有一条漏了闸，另一条入口的拒绝就能被绕过去。
    返回空列表 = 可受理；第一条即主因（cutover 关直接短路，与历史口径一致）。
    """
    if not isinstance(cfg, dict):
        cfg = {}
    u = cfg.get("unit")
    ul = u if isinstance(u, dict) else {}
    if not as_bool(ul.get("intake_cutover")):
        return ["复杂目标入口已切换为递归容器路径：unit.intake_cutover 未开"
                " → 拒绝提交（旧经典/epic 管道已于 2026-11-19 退役，"
                " Git 历史可查）。简单目标请直接用"
                " Hermes。"]
    problems: list[str] = []
    gate = unit_gate_problems(cfg)
    if gate:
        problems.append(
            "unit.intake_cutover 已开但 unit.* 配置未过闸"
            f"（{len(gate)} 项违规），拒绝提交："
            + "；".join(gate[:5]))
    # 0 = 动态：由真实资源预算决定树深/单元数；负值仍然 fail-closed。
    try:
        md = int(ul.get("max_depth") or 0)
    except (TypeError, ValueError):
        md = 0                       # 非数字已由 unit_gate_problems 报违规
    if md < 0:
        problems.append("unit.max_depth 必须 ≥0（0=动态；负值拒绝提交）")
    engine = str(ul.get("engine") or "quad").strip().lower()
    if engine != "quad" and os.environ.get("AGENT_STACK_ALLOW_LEGACY_INTAKE") != "1":
        problems.append("新任务只允许 Quad-Step（唯一引擎；legacy 已删除）")
    return problems


def unit_panel_problems(cfg: dict) -> list[str]:
    """面板 unit.* 的语义自检（doctor / 控制台共用）。

    受理解闸与 ``intake_admission_problems`` 同源，避免 doctor 手抄一份规则
    后与真实入口分叉（历史上动态预算已允许 max_total_units=0，doctor 仍报
    fail-closed）。``wave_size`` 是面板旋钮约束，不在受理解闸里，单独校验。
    """
    problems = list(intake_admission_problems(cfg))
    u = cfg.get("unit") if isinstance(cfg, dict) else None
    u = u if isinstance(u, dict) else {}
    ws = u.get("wave_size")
    if not (isinstance(ws, int) and not isinstance(ws, bool) and 1 <= ws <= 8):
        msg = f"unit.wave_size 必须是 [1,8] 的整数（当前 {ws!r}）"
        if msg not in problems:
            problems.append(msg)
    if as_bool(u.get("adapt_promotion")) and not _unit_bool(u, "b3_gate_passed"):
        msg = "adapt_promotion 开但 b3_gate_passed=false（提升触发需评测证据+人审）"
        if msg not in problems:
            problems.append(msg)
    return problems


def intake_admission() -> dict:
    """受理入口统一闸：读配置并判定，未过闸 raise ValueError；返回 unit.* 视图。

    load() 在配置违规时自己会抛 UnitGateError——原样转成 ValueError 说明
    「配置未过闸」，不吞成「cutover 未开」误导排障。读盘失败按闸关处理。
    """
    try:
        cfg = load()
    except UnitGateError as exc:
        raise ValueError(str(exc)) from exc
    except Exception:  # noqa: BLE001  # noqa: swallow（读配置失败 = 按闸关处理，下面统一拒绝）
        cfg = {}
    problems = intake_admission_problems(cfg)
    if problems:
        raise ValueError(problems[0] if len(problems) == 1
                         else "；".join(problems))
    u = cfg.get("unit")
    return u if isinstance(u, dict) else {}


#: 间隔类字段的语义：**0 不等于不限量，等于「取地板值」**。
#: 额度类字段（per_day / integrations / backlog）是 0 = 不限量。
#: ⚠ 但「0」在面板里不是一个统一含义，别看这条注释就下判断——以各键的
#:   help 为准：`self_review_every` 的 0 是**关闭**（不是不限量），
#:   `bridge.max_runs_per_hour` 的 0 是**不限量**。写反一次的代价实测过两次：
#:   integrate() 曾经把「0=关掉上限」实现成「一条都落不了地」，
#:   agent-bridge 的 `_runs_budget_ok` 曾经把「0=不限量」实现成 `n < 0` 恒假。
#:   这两种都是**静默死锁**，日志只会说"达上限"。消费端的写法由
#:   tests/test-zero-means-unlimited.py 盯住。
#: 混起来的结果是「把冷却设成 0」→ 同一个候选每轮被重复挑中 → 忙等烧额度。
#: 所以只有出现在 FLOORS 里的路径享受「0 → 地板」这条规则。


_MERGED: dict[tuple[str, tuple[int, int]], dict] = {}


def _raw_view() -> dict:
    """面板文件的**原始内容**（没 merge 出厂值），每次都是独立副本。

    为什么单独一个函数：写路径（`set_value`/`apply_preset`）不能读合并视图。
    合并视图是共享的，谁就地改一下它就活在该进程的缓存里；写路径要是从它出发
    `deepcopy`，就会把那个手滑忠实地写进盘——2026-11-03 加缓存时就是这样，
    测试里一行 `view["__poison__"]=1` 就把野键写进了 limits.json。
    盘上该有什么，只能由"文件里有什么 + 这次要改什么"决定。
    """
    raw = filecache.json_view(_path("LIMITS_FILE"), None)
    return copy.deepcopy(raw) if isinstance(raw, dict) else {}


def load() -> dict:
    """读面板。文件坏了就回退到出厂值并继续跑，绝不让循环因为一次坏写入停摆。

    解析和 merge 都按**文件签名**缓存（`core/filecache`）：选路一次要读这几百遍，
    不缓存的话"解锁额度 → 候选链变长 → 选路从 4ms 涨到 500ms"。
    缓存键是 mtime+size，不是时间 TTL，所以网页端改完仍然立刻生效。
    返回的是**共享只读**视图：只许读，不许就地改。
    视图与文件解析结果**不共享任何对象**（两边都 deepcopy），所以手滑改视图
    只会脏这一次进程的读，不会脏盘——写路径走 `_raw_view`，不看这个缓存。
    合并完成后过一道 fail-closed 闸（`unit_gate_problems`）：unit.* 的开关
    组合不成套时 raise UnitGateError，违规项全部列出；AGENT_STACK_TEST=1 的
    测试上下文豁免。默认配置（全关/全零）零违规。
    """
    limits_file = _path("LIMITS_FILE")
    sig = filecache.signature(limits_file)
    if sig is None:
        # 文件缺失 = 全新安装，出厂默认（含自主开、外部开）。
        return copy.deepcopy(SAFE_FALLBACK)
    # 键里带上路径：只按签名会在"两个不同文件恰好同一纳秒、同一字节数"时串台。
    # 概率极低，但串台的后果是读到手艺错的额度上限，不值得省这一点字典空间。
    key = (str(limits_file), sig)
    hit = _MERGED.get(key)
    if hit is not None:
        return hit
    raw = _raw_view()
    if not raw:
        # 文件存在但解析为空/损坏 ≠ 全新安装：用户可能配过 restrictive
        # 面板，损坏后回退 unrestricted 等于配置损坏即提权。改
        # restrictive 回退：自主关、外部提交关、预算有限，并大声留痕。
        # 只读面照常工作，修好文件即恢复（签名变化自动重读）。
        out = copy.deepcopy(SAFE_FALLBACK)
        out["autonomy"] = {**out["autonomy"], "enabled": False}
        out["external"] = {"submit_enabled": False, "submit_per_day": 0}
        out["attempt_budget"] = {**out["attempt_budget"], "per_day": 12}
        out["_fallback_restrictive"] = True
        try:
            from agent_stack.ports import obslog as _obs
            import logging as _logging
            _obs.log_event(
                _obs.get_logger("agent_stack.limits"),
                "limits.corrupt_restrictive_fallback",
                level=_logging.WARNING, path=str(limits_file))
        except Exception:  # noqa: BLE001  # noqa: swallow（留痕失败不改变回退结论）
            pass
        return out
    out = _merge(copy.deepcopy(SAFE_FALLBACK), raw)
    # fail-closed 闸（B0b）：unit.* 开关组合不成套（开了单元模式却不给预算、
    # contracts 脱离 turnaround、max_depth>1 没过 B3 门禁）就拒绝这次加载，
    # 违规项全部列出。AGENT_STACK_TEST=1 的测试上下文豁免——负向测试要在
    # 违规配置上验证闸本身。默认配置零违规，这一行对既有行为是 no-op。
    problems = unit_gate_problems(out)
    if problems and os.environ.get("AGENT_STACK_TEST") != "1":
        raise UnitGateError(
            f"unit 配置未通过 fail-closed 闸，{len(problems)} 项违规："
            + "；".join(problems))
    _MERGED.clear()          # 只留当前内容：签名换了旧视图就没用了，别攒着
    _MERGED[key] = out
    return out


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def get(path: str, fallback=None):
    """按点号取值，套用地板。`get("attempt_budget.per_day")`。"""
    if path.endswith("role_caps") or path.endswith("paid_allow"):
        return get_nested(path, fallback)
    node = load()
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return _floor(path, fallback)
        node = node[part]
    return _floor(path, node)



def all_values() -> dict:
    """摊平成 {点号路径: 值}，网页端一次拿全。"""
    flat: dict[str, object] = {}

    def walk(node: dict, prefix: str = ""):
        for k, v in node.items():
            if str(k).startswith("_"):
                continue
            p = f"{prefix}{k}"
            if isinstance(v, dict) and not LABELS.get(p):
                walk(v, p + ".")
            else:
                flat[p] = get(p, v)

    walk(load())
    return flat


def _validate_bool(val):
    """布尔旋钮：原生 bool 原样返回，其余按常见真值字符串解析。"""
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _validate_concurrency(val):
    """并发上限：允许字符串 auto，其余转整数（非法值自然抛 ValueError）。"""
    if isinstance(val, str) and val.strip() == "auto":
        return "auto"
    return int(float(val))


def _validate_int_list(path: str, val, spec: dict):
    """整数阶梯旋钮：逗号/空白分隔，逐项校验范围并截断到最大级数。"""
    parts = ([p for p in re.split(r"[,\s]+", val.strip()) if p]
             if isinstance(val, str) else list(val or []))
    try:
        nums = [int(float(p)) for p in parts]
    except (TypeError, ValueError):
        raise ValueError(f"{path} 需要逗号分隔的整数阶梯，收到 {val!r}") from None
    if not nums:
        raise ValueError(f"{path} 至少要留一级阶梯")
    for n in nums:
        if n < spec["min"] or n > spec["max"]:
            raise ValueError(f"{path} 每一级需要在 {spec['min']}~{spec['max']} 之间，收到 {n}")
    return nums[:spec["max_items"]]


def _validate_number(path: str, val, lo_hi) -> int | float:
    """数值范围旋钮：校验区间；*_h 保留三位小数，其余整数化。"""
    lo, hi = float(lo_hi[0]), float(lo_hi[1])
    try:
        n = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"{path} 需要数字，收到 {val!r}") from None
    if n < lo or n > hi:
        raise ValueError(f"{path} 需要在 {lo:g}~{hi:g} 之间，收到 {val}")
    # 整数型旋钮保持整数（网页端滑块按整数走），但 *_h 允许小数：
    # 0.5 小时这种"半个钟头"是真实需求，取整会直接变成 0 或 1。
    if path.endswith("_h"):
        return round(n, 3)
    return int(n) if n == int(n) else round(n, 3)


def _validate(path: str, val):
    if path in BOOLS:
        return _validate_bool(val)
    if path == "concurrency.max_concurrent":
        return _validate_concurrency(val)
    spec = LISTS.get(path)
    if spec is not None:
        return _validate_int_list(path, val, spec)
    lo_hi = RANGE.get(path)
    if lo_hi is None:
        raise KeyError(f"未知限额 {path}")
    return _validate_number(path, val, lo_hi)


def set_value(path: str, val, who: str = "web") -> dict:
    clean = _validate(path, val)
    # 从**文件原文**出发，不从共享视图出发：视图被别人手滑改过时，
    # 这次写盘不能把手滑写进去（见 `_raw_view`）。
    data = _merge(copy.deepcopy(SAFE_FALLBACK), _raw_view())
    node = data
    for p in path.split(".")[:-1]:
        node = node.setdefault(p, {})
    node[path.split(".")[-1]] = clean
    _atomic_write(data)
    _audit(path, clean, who)
    return {"ok": True, "path": path, "value": clean, **_sync_downstream()}


def apply_preset(name: str, who: str = "web") -> dict:
    """整组写入。先逐项校验（任何一项非法就整体不动），再落盘。"""
    preset = PRESETS.get(name)
    if not preset:
        raise KeyError(f"未知预设 {name}")
    cleaned = {k: _validate(k, v) for k, v in preset["values"].items()}
    data = _merge(copy.deepcopy(SAFE_FALLBACK), _raw_view())  # 同上
    for path, val in cleaned.items():
        node = data
        for p in path.split(".")[:-1]:
            node = node.setdefault(p, {})
        node[path.split(".")[-1]] = val
    data["mode"] = name
    _atomic_write(data)
    _audit(f"preset:{name}", cleaned, who)
    return {"ok": True, "mode": name, "applied": len(cleaned), **_sync_downstream()}


def _sync_downstream() -> dict:
    """面板落盘后必须跟着做的两件同步——所以放在写路径**里面**，而不是每个调用方
    自己记得做一次。

    这两步原来只有网页端做了：CLI `limits set turns.agent_max_turns 150` 写完
    limits.json 就返回，Hermes 仍按 config.yaml 跑；而 config/life.json 里那批
    同名影子键一直是旧值，于是"面板读不到时"会静默回到 2026-11-02 之前的限制
    （实测文件里还写着每天 12 次 + 按小时摊开，面板早就归 0 了）。
    谁记得调用谁生效 = 迟早有一个调用方忘记。
    """
    return {"hermes": apply_turns(), "life": apply_life()}


def apply_life() -> dict:
    """把面板值刷进 config/life.json 的同名影子键（自主循环的兜底副本）。

    life.cfg() 的优先级是 DEFAULTS ← life.json ← overlay_life()：面板能读时
    面板赢，所以线上生效的确实是面板的数。但影子键留着旧值有两个后果——
    一个是面板坏掉的那天，限制自己回来了；另一个更常见：自主循环自己读写的
    就是这个文件，它看到 12 就以为自己设了 12，并在文件里写下"已恢复 12 次/天"
    的说明。文件开始替系统说谎，比数值错更难查。

    只改 overlay 映射到的那几个键；其余内容与注释原样保留。
    """
    try:
        life_cfg = _path("LIFE_CFG")
        data = json.loads(life_cfg.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("life.json 不是对象")
    except (OSError, ValueError):
        # 兜底副本读不到/坏了：不能因此挡住调参，也不能凭空造一份。
        return {"ok": False, "changed": {}, "error": "life.json 读不到，跳过兜底同步"}

    changed: dict[str, dict] = {}

    def norm(v):
        # _floor 会把整数值算成 float（7200.0）。写进给的人和模型读的文件时
        # 收回到 int，免得"7200.0 秒"这种写法让人怀疑它是不是有特殊含义。
        if isinstance(v, float) and v == int(v):
            return int(v)
        return v

    for key, want in overlay_life().items():
        want = norm(want)
        if data.get(key) != want:
            changed[key] = {"from": data.get(key), "to": want}
            data[key] = want
    idle = data.get("idle")
    if isinstance(idle, dict):
        for key, want in overlay_idle().items():
            want = norm(want)
            if idle.get(key) != want:
                changed[f"idle.{key}"] = {"from": idle.get(key), "to": want}
                idle[key] = want

    if changed:
        data["_shadow_note"] = (
            "这里以及 idle 段里由限额面板管理的键，是 config/limits.json 的兜底副本："
            "面板可读时以面板为准（overlay_life / overlay_idle 覆盖），面板读不到时才用这里的值。"
            "改这里不会生效，要改请到网页端限额面板改。面板每次写入都会把这些键刷成当时的面板值，"
            "所以两条路都不会出现「文件写着限额、系统其实不限量」那种假象。")
        _backup(life_cfg)
        _atomic_write(data, life_cfg)
    return {"ok": True, "changed": changed, "keys": len(changed)}


def _atomic_write(data: dict, dest: Path | None = None) -> None:
    dest = dest or _path("LIMITS_FILE")
    data.setdefault("_saved_at", "")
    data["_saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_json(dest, data, indent=2, trailing_newline=True)


def _audit(path: str, val, who: str) -> None:
    try:
        audit_log = _path("AUDIT_LOG")
        audit_log.parent.mkdir(parents=True, exist_ok=True)
        with audit_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "who": who, "path": path, "value": val},
                               ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（审计写不进去不能挡住调参）
        pass


def schema_for_ui() -> list[dict]:
    rows = []
    vals = all_values()
    for path, meta in LABELS.items():
        lo_hi = RANGE.get(path)
        rows.append({
            "path": path,
            "label": meta.get("label", path),
            "group": meta.get("group", "其他"),
            "unit": meta.get("unit", ""),
            "help": meta.get("help", ""),
            "value": vals.get(path, meta.get("default")),
            "bool": path in BOOLS,
            # 阶梯型旋钮（一列数）不能用滑块画：滑块只能表达一个数。
            "list": path in LISTS,
            "list_min": LISTS.get(path, {}).get("min"),
            "list_max": LISTS.get(path, {}).get("max"),
            "min": lo_hi[0] if lo_hi else None,
            "max": lo_hi[1] if lo_hi else None,
        })
    return rows


# ── 与既有配置键的桥 ──────────────────────────────────────────────────────
#
# life.py / idle.py / scheduler.py / policy.py 原本各自从自己的 json 里读这些
# 键。与其把 15 个表达式逐个改掉（改一个漏一个，正是这套系统反复出现过的
# 「同一个策略写在两个地方就一定分叉」），不如在这里**一次性**给出旧键形状，
# 让每个消费方在自己的 cfg() 入口覆盖一次。映射只存在这一份。


def overlay_life() -> dict:
    """config/life.json 的同名键，值来自面板。"""
    return {
        "max_attempts_per_day": get("attempt_budget.per_day"),
        "budget_pacing": get("attempt_budget.pacing"),
        "budget_min_burst": get("attempt_budget.min_burst"),
        "max_integrations_per_day": get("integrations_per_day"),
        "defer_when_user_busy": get("defer_when_user_busy"),
        "self_review_every": get("self_review_every"),
        "retry_after_hours": get("cooldowns.retry_after_h"),
        "implement_timeout": get("timeout_budget.implement_s"),
        "propose_timeout": get("timeout_budget.propose_s"),
        "audit_timeout": get("timeout_budget.audit_s"),
        "explore_note_timeout": get("timeout_budget.explore_note_s"),
        "explore_note_hours": float(get("timeout_budget.explore_note_min_interval_s") or 0) / 3600.0,
        "user_busy_grace_s": get("user_busy_grace_s"),
        # 静音与「交人工」计数：它们决定某类问题还会不会变成一次尝试，
        # 原来只能改 life.json 且面板看不见——是限额面板上缺的两个真闸门。
        "mute_after_manual": get("gating.mute_after_manual"),
        "muted_ttl_hours": get("gating.muted_ttl_hours"),
    }


def overlay_idle() -> dict:
    """life.json 里 `idle` 段的冷却键（idle.py 的 _cfg() 只读这一段）。"""
    return {
        "project_cooldown_hours": get("cooldowns.project_h"),
        "capability_cooldown_hours": get("cooldowns.capability_h"),
        "meta_cooldown_days": float(get("cooldowns.meta_h") or 0) / 24.0,
        "curiosity_cooldown_hours": get("cooldowns.curiosity_h"),
        "curiosity_revisit_days": float(get("cooldowns.curiosity_revisit_h") or 0) / 24.0,
        "explorer_backlog_per_day": get("explorer_backlog_per_day"),
        "starvation_after_rounds": get("gating.starvation_after_rounds"),
        "starvation_after_hours": get("gating.starvation_after_hours"),
    }


def overlay_bridge() -> dict:
    return {"max_runs_per_hour": get("bridge.max_runs_per_hour")}


def overlay_external() -> dict:
    """外部 Hermes 提交口的两道闸：开关 + 每日新建 topic 数。

    原来"能不能提交"只有 `AGENT_STACK_EXTERNAL_SUBMIT` 一枚环境变量：
    面板上看不见这一行，也就等于系统里唯一一个"外人能写"的入口没有手柄。
    必须**调用时读**（不是 import 时固化）：出问题时要能当场在面板上关掉。
    """
    v = get("external.submit_enabled", True)
    # 与 `_validate` 对布尔写入的口径一致：手工把 limits.json 改成 "false"
    # 不该被 bool() 读成 True——那正是"面板上关掉了，门还开着"。
    on = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
    return {"submit_enabled": on,
            "submit_per_day": int(get("external.submit_per_day", 0) or 0)}


def overlay_explorer() -> dict:
    """explorer 每轮的采集/转正条数。

    原来写成 `promote(limit=1)` / `collect(limit=8)` 两个默认参数：
    「每天候选写入上限」放开之后，每轮还是只放行一条，池子再大也是排队。
    """
    return {"promote_per_round": get("explorer.promote_per_round"),
            "collect_per_round": get("explorer.collect_per_round")}


def overlay_scheduler() -> dict:
    return {
        "max_concurrent": get("concurrency.max_concurrent"),
        "max_concurrent_ceiling": get("concurrency.ceiling"),
        "per_model_concurrent": get("concurrency.per_model_concurrent"),
        "cooldown_s": get("concurrency.cooldown_s"),
        "admit_backoff_h": get("concurrency.admit_backoff_h"),
        "role_caps": get("concurrency.role_caps"),
    }


def overlay_models_policy() -> dict:
    return {
        "free_only": get("models.free_only"),
        "paid_allow": get("models.paid_allow"),
        "respect_provider_quota": get("models.respect_provider_quota"),
        "hot_calls": get("models.hot_calls_per_window"),
        "window_s": get("models.window_s"),
        "affinity_max_wait": get("models.affinity_max_wait_s"),
        "cooldown_steps": get("models.cooldown_steps_s"),
        "rateplan": get("models.rateplan"),
        "rateplan_max_wait_s": get("models.rateplan_max_wait_s"),
    }


def overlay_pipeline() -> dict:
    """任务线迭代深度旋钮（键名保留 pipeline 前缀，面板/配置兼容）。

    返工几轮（life 零产物抢救）、重规划几次（flow/escalation）、
    交接几次（handoff）。它们原来是模块常量，面板看不见、也就永远
    调不动——「系统有多努力」被写死在代码里了。

    **必须调用时读**，不能在 import 时固化：消费者在长驻进程内调用，
    import 时取值会让"改完下一轮生效"变成"改完重启才生效"。
    """
    return {
        "max_rework": get("pipeline.max_rework"),
        "max_replan": get("pipeline.max_replan"),
        "max_handoffs": get("pipeline.max_handoffs"),
    }


def overlay_flow() -> dict:
    """v3 状态机（`flow/runner.py`）的预算旋钮，键名与 `Context.rounds()` 一致。

    和 `overlay_pipeline` 同一个理由：**必须调用时读**。runner 的 DEFAULTS
    原来只有代码能改——面板上写着"系统有多努力"，实际控制 effort 的那张表
    却读不到它，等于把最贵的一组旋钮做成了死配置。

    返回的是 `runner.DEFAULTS` 的同名键，所以 `Context` 可以直接
    `{**DEFAULTS, **overlay_flow()}`；调用方显式传的 limits 再覆盖在上面
    （测试与 `--limit` 之类的临时压档要能赢过面板）。
    """
    return {
        "discovery_rounds": get("flow.discovery_rounds"),
        "plan_rounds": get("flow.plan_rounds"),
        "review_rounds": get("flow.review_rounds"),
        "running_rounds": get("flow.running_rounds"),
        "assembly_rounds": get("flow.assembly_rounds"),
        "final_rounds": get("flow.final_rounds"),
        "assembly_rework": get("flow.assembly_rework"),
        "max_steps": get("flow.max_steps"),
        "max_topic_slice_s": get("flow.max_topic_slice_s"),
        "infra_rounds": get("flow.infra_rounds"),
        "resume_cooldown_s": get("flow.resume_cooldown_s"),
        # 波内并行与交接预算。消费方有两处：runner（wave_concurrency）与
        # agents/base.act + agents/context.tracker()（其余三条）——它们都
        # 调用时读，改完面板下一轮生效。
        "wave_concurrency": get("flow.wave_concurrency"),
        "max_handoffs": get("flow.max_handoffs"),
        "handoff_window": get("flow.handoff_window"),
        "handoff_compress_limit": get("flow.handoff_compress_limit"),
    }


def overlay_due() -> float:
    """周期任务的节律乘数：<1 更勤，>1 更懒。见 due.py。"""
    return float(get("due.scale", 1.0) or 1.0)


def overlay_restarts() -> dict:
    """supervisor 的自愈动作限速。它是崩溃循环保险丝，不是模型额度。"""
    return {"per_hour": get("restarts.per_hour")}


def get_nested(path: str, fallback=None):
    """concurrency.role_caps 这种字典型旋钮要单独取，不走 _floor。"""
    node = load()
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return fallback
        node = node[part]
    return node


def _floor(path: str, val):
    """间隔类字段：None/负数/0/过小的正数 → 地板。额度类字段原样返回（0 = 不限量）。"""
    floor = FLOORS.get(path)
    if floor is None or isinstance(val, bool) or val is None:
        return val
    try:
        n = float(val)
    except (TypeError, ValueError):
        return floor
    return n if n > floor else floor


def apply_turns() -> dict:
    """把 `turns.*` 真的写进 Hermes 配置。

    为什么必须有这一步：面板里那些"思考深度"旋钮如果只落在 limits.json，
    Hermes 仍然按 config.yaml 的 40/20 跑——网页上拖着滑块，实际什么都没用。
    这是最典型的"看起来改了"。所以写入面板之后必须同步一次，返回值里
    也要能在网页上看到"已经落到哪些文件"。

    只按 **(段落, 键)** 精确改数字，注释与其余内容原样保留。
    `max_concurrent_children` 在 `delegation:` 下——不能因为键名唯一就全局替换：
    同名键在别的段落里含义不同。
    """
    import re

    # delegation.* 必须同时落到**每个 profile**：hermes 解析配置时 profile 覆盖
    # 全局，而三个 profile 文件里本来就写着 `delegation: max_iterations`
    # （life 300 / worker 250 / manager 250，实测 2026-11-02）。只写全局那份的话，
    # 面板上「委派迭代上限 500」这一行拖着有反馈、实际一轮 300 就被掐——
    # 这正是本文件反复在治的那种"看起来改了"。
    _DELEG = [("delegation", "max_iterations", "turns.delegation_max_iterations"),
              ("delegation", "max_concurrent_children", "turns.max_concurrent_children")]
    targets = {
        _path("HERMES_CFG"): [
            ("agent", "max_turns", "turns.agent_max_turns"),
            ("code_execution", "max_tool_calls", "turns.code_execution_max_tool_calls"),
            ("delegation", "max_iterations", "turns.delegation_max_iterations"),
            ("delegation", "max_concurrent_children", "turns.max_concurrent_children"),
        ],
        _path("HERMES_LIFE"): [("agent", "max_turns", "turns.life_profile_max_turns"), *_DELEG],
        _path("HERMES_WORKER"): [("agent", "max_turns", "turns.worker_profile_max_turns"), *_DELEG],
        _path("HERMES_MANAGER"): [("agent", "max_turns", "turns.manager_profile_max_turns"), *_DELEG],
    }
    changed: list[dict] = []
    for path, rules in targets.items():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:  # noqa: swallow（目标文件读不出就跳过这个 profile）
            continue
        lines = text.splitlines(keepends=True)
        section = ""
        dirty = False
        # 先攒"打算改哪些"，写成功才并进 `changed`——否则报告里会出现
        # 一笔根本没落地的改动，而这份报告是"改坏了能不能回滚"的依据。
        pending: list[dict] = []
        for i, line in enumerate(lines):
            if re.match(r"^[A-Za-z_][\w]*:", line):          # 顶层段落名
                section = line.split(":", 1)[0].strip()
                continue
            for sec, key, knob in rules:
                if section != sec:
                    continue
                m = re.match(rf"^(\s+{key}:\s*)(\d+)(\s*(?:#.*)?)$", line.rstrip("\n"))
                if not m:
                    continue
                want = int(get(knob) or 0)
                if want and int(m.group(2)) != want:
                    lines[i] = f"{m.group(1)}{want}{m.group(3)}\n"
                    pending.append({"file": str(path), "key": f"{sec}.{key}",
                                    "from": int(m.group(2)), "to": want})
                    dirty = True
        if not dirty:
            continue
        if not _backup(path):
            # 没留下副本就不改：这条命令"改坏了能回滚"是一半承诺，
            # 没有副本的那一半不能靠假设兑现。前面已经落地的改动照实返回。
            return {"ok": False, "changed": changed,
                    "files": len({c["file"] for c in changed}),
                    "why": f"备份 {path} 失败，它及之后的文件未改动"}
        path.write_text("".join(lines), encoding="utf-8")
        changed.extend(pending)
    return {"ok": True, "changed": changed, "files": len({c["file"] for c in changed})}


def _backup(path: Path) -> bool:
    """改 Hermes 配置前先留一份原样副本（这个文件坏了 hermes 起不来）。

    返回是否**真的**留下了副本。以前失败就静默 `pass`，调用方照样往下写——
    于是"先备份再改"在没有副本的机器上悄悄不成立，而这正是它唯一的用途。
    """
    dst = path.with_name(path.name + ".bak.limits")
    try:
        dst.write_bytes(path.read_bytes())
    except OSError as exc:
        print(f"! 备份 {path} → {dst.name} 失败（{type(exc).__name__}: {exc}）",
              file=sys.stderr)
        return False
    return True


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="limits", description="全系统节流面板")
    ap.add_argument("cmd", nargs="?", default="show",
                    choices=["show", "get", "set", "preset", "unlimit"])
    ap.add_argument("key", nargs="?")
    ap.add_argument("value", nargs="?")
    a = ap.parse_args(argv)

    if a.cmd in ("set", "preset") and not a.key:
        ap.error(f"{a.cmd} 需要参数")
    if a.cmd == "set" and a.value is None:
        ap.error("set 需要 <路径> <值>")

    if a.cmd == "show":
        cur = all_values()
        mode = load().get("mode", "?")
        print(f"模式：{mode}\n")
        group = ""
        for row in schema_for_ui():
            if row["group"] != group:
                group = row["group"]
                print(f"── {group} " + "─" * max(0, 40 - len(group) * 2))
            v = cur.get(row["path"])
            print(f"  {row['path']:<44} {str(v):>8} {row['unit']:<8} {row['label']}")
        return 0
    if a.cmd == "get":
        print(json.dumps(get(a.key), ensure_ascii=False))
        return 0
    if a.cmd == "set":
        print(json.dumps(set_value(a.key, a.value, who="cli"), ensure_ascii=False))
        return 0
    if a.cmd == "preset":
        print(json.dumps(apply_preset(a.key, who="cli"), ensure_ascii=False))
        return 0
    if a.cmd == "unlimit":
        print(json.dumps(apply_preset("unrestricted", who="cli"), ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
