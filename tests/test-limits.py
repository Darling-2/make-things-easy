#!/usr/bin/env python3
"""限额面板的"不撒谎"契约（config/limits.json 是唯一真值）。

这个文件测的是**机制**，不是某个具体数值。我们反复踩过的坑是"面板上的滑块
改了却没作用到运行时"（一个会撒谎的滑块）——过去一周就发生了 4 次。所以这里
每条断言都在回答同一个问题：**面板能读写到的每一个旋钮，运行时到底有没有人
在用它？** 以及读写本身是否正确。

刻意**不碰**真实的 config/limits.json：所有读写都指向 monkeypatch 出来的临时
`limits.LIMITS_FILE`（模块级 Path，直接替换即可）。跑这个测试不会改动生产配置，
也不会写审计日志（`AUDIT_LOG` 同样被重定向）。写路径的下游（Hermes 的 4 份
config.yaml、兜底副本 config/life.json）也一样被 redirect 拦住——它们现在由
`set_value`/`apply_preset` 自己负责下发，少拦一个就是在生产系统上做了一次真调参。

覆盖：
  [A] 面板元数据自洽：LABELS 里的每个旋钮都可校验；可校验的每个旋钮都在面板上
  [B] 没有"假旋钮"：每个面板路径都能追到一个真实消费者（overlay 或代码引用）
  [C] set_value 拒绝越界/未知路径、绝不悄悄夹取；get() 对间隔类套地板
  [D] 列表型阶梯：字符串解析、越界拒绝、预设整体写入
  [E] overlays 真的把面板值覆盖到旧键名上（消费者仍在读旧键）
  [F] limits.json 被写坏时 load() restrictive 回退，不抛异常、不提权
"""
from __future__ import annotations

import ast
import copy
import json
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "src"))
sys.path.insert(0, str(STACK / "scripts"))

from agent_stack import limits as L  # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


# ── 把读写口整体搬到临时目录，绝不碰生产文件 ────────────────────────────
#
# 面板的写路径现在会连带下发两处下游（set_value/apply_preset 里的
# _sync_downstream）：turns.* → Hermes 的 4 份 config.yaml，影子键 →
# config/life.json。只搬 LIMITS_FILE 的话，`apply_preset("unrestricted")`
# 这一条用例会真的去改 ~/.hermes 和线上 life.json——测试写完配置，
# 就等于在生产系统里做了一次真实调参。所以四个 hermes 路径和 life.json
# 一起指到临时目录（指向不存在的文件即可：apply_* 读不到就跳过）。
_tmp = Path(tempfile.mkdtemp(prefix="limits-test-"))
_SANDBOXED = ("LIMITS_FILE", "AUDIT_LOG", "LIFE_CFG", "HERMES_CFG",
              "HERMES_LIFE", "HERMES_WORKER", "HERMES_MANAGER")
_real = {a: getattr(L, a) for a in _SANDBOXED}
L.LIMITS_FILE = _tmp / "limits.json"
L.AUDIT_LOG = _tmp / "limits-audit.jsonl"
for _a in _SANDBOXED[2:]:
    setattr(L, _a, _tmp / f"{_a}.absent")


def use_panel(obj: dict) -> None:
    """把一份面板原始内容落到临时文件（load() 会和 SAFE_FALLBACK 合并）。"""
    L.LIMITS_FILE.parent.mkdir(parents=True, exist_ok=True)
    L.LIMITS_FILE.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def raises(fn, *exc_types):
    """fn() 是否抛出 exc_types 之一；返回异常实例或 None。"""
    try:
        fn()
    except exc_types as e:  # noqa: BLE001
        return e
    except Exception as e:  # 类型不符也当作"抛了但不对"，让调用方判负
        return e
    return None


try:
    # ── [A] 面板元数据自洽 ───────────────────────────────────────────
    print("\n[A] 面板元数据自洽（不声明无法校验的旋钮，也不藏起可校验的旋钮）")
    validatable = set(L.RANGE) | set(L.LISTS) | set(L.BOOLS)
    labels = set(L.LABELS)
    unvalidatable = sorted(labels - validatable)
    check("每个 LABELS 旋钮都在 RANGE/LISTS/BOOLS 里（面板不会宣传无法校验的键）",
          not unvalidatable, str(unvalidatable))
    invisible = sorted((set(L.RANGE) | set(L.LISTS)) - labels)
    check("每个 RANGE/LISTS 路径都出现在 LABELS 里（没有看不见的旋钮）",
          not invisible, str(invisible))
    # group 元数据存在（网页端按 group 分面板，缺 group 会散成"其他"）
    nogroup = sorted(p for p, m in L.LABELS.items() if not m.get("group"))
    check("每个 LABELS 旋钮都带 group 分组", not nogroup, str(nogroup))

    # ── [B] 没有"假旋钮"（会撒谎的滑块）─────────────────────────────
    print("\n[B] 无假旋钮守卫：每个面板路径都必须有真实消费者")
    # 不依赖 config/limits.json：只读源码文本 + 已导入模块的静态表。
    consumer_paths = [p for p in list((STACK / "scripts").rglob("*.py"))
                      + list((STACK / "src").rglob("*.py"))
                      if p.name != "limits.py"]
    consumer_texts = {str(p): p.read_text(encoding="utf-8", errors="replace")
                      for p in consumer_paths}
    # limits.py 自身的 overlay_* / apply_turns 函数体：面板值→旧键的映射住在这里，
    # 是这些旋钮的合法消费者（例如 turns.* 由 apply_turns 落进 Hermes 配置）。
    _lsrc = (STACK / "src" / "agent_stack" / "limits.py").read_text(encoding="utf-8")
    _ltree = ast.parse(_lsrc)
    _overlay_blob = "\n".join(
        ast.get_source_segment(_lsrc, n) or ""
        for n in _ltree.body
        if isinstance(n, ast.FunctionDef)
        and (n.name.startswith("overlay_") or n.name == "apply_turns"))

    offenders = []
    for path in sorted(labels):
        seg = path.split(".")[-1]
        hit = any(seg in t or path in t for t in consumer_texts.values())
        hit = hit or (path in _overlay_blob)
        if not hit:
            offenders.append(path)
    check("每个面板路径都能追到消费者（脚本/包源码引用，或 overlay_*/apply_turns 映射）",
          not offenders,
          "以下旋钮在面板上可见却没有任何消费者（滑块在撒谎）：" + ", ".join(offenders))

    # ── [C] set_value 拒绝越界/未知，且不夹取；get() 套地板 ──────────
    print("\n[C] 写入校验 + 读取地板")
    use_panel({})  # 干净起步（其余键走 SAFE_FALLBACK）
    lo, hi = L.RANGE["cooldowns.project_h"]
    ok = raises(lambda: L.set_value("cooldowns.project_h", hi))  # 上界合法
    check("边界值合法写入不被拒", ok is None, str(ok))
    check("边界值原样落地（不夹取）", L.get("cooldowns.project_h") == hi,
          str(L.get("cooldowns.project_h")))
    over = raises(lambda: L.set_value("cooldowns.project_h", hi + 1))
    check("越上界被拒（ValueError，而不是悄悄夹到上限）",
          isinstance(over, ValueError), repr(over))
    under = raises(lambda: L.set_value("cooldowns.project_h", lo - 1))
    check("越下界（负数）被拒", isinstance(under, ValueError), repr(under))
    check("非法写入没有改变已存的值（拒绝而非夹取）",
          L.get("cooldowns.project_h") == hi, str(L.get("cooldowns.project_h")))
    unknown = raises(lambda: L.set_value("totally.unknown_knob", 1))
    check("未知路径被拒（KeyError）", isinstance(unknown, KeyError), repr(unknown))
    check("get(未知路径) 返回 fallback 而不抛", L.get("no.such.path", "FB") == "FB")

    # 间隔类 0 → 地板；额度类 0 → 0（0=不限量，不是关掉）
    use_panel({"cooldowns": {"project_h": 0}, "attempt_budget": {"per_day": 0}})
    floor = L.FLOORS["cooldowns.project_h"]
    check("间隔类旋钮 project_h=0 被抬到地板 1/60（避免退化成忙等）",
          abs(float(L.get("cooldowns.project_h")) - floor) < 1e-9,
          str(L.get("cooldowns.project_h")))
    check("额度类旋钮 attempt_budget.per_day=0 保持 0（0=不限量）",
          L.get("attempt_budget.per_day") == 0, str(L.get("attempt_budget.per_day")))
    check("project_h 确实在 FLOORS 里而 per_day 不在（语义前提）",
          "cooldowns.project_h" in L.FLOORS and "attempt_budget.per_day" not in L.FLOORS)

    # ── [D] 列表型阶梯 + 预设整体写入 ───────────────────────────────
    print("\n[D] 列表阶梯解析 + 预设")
    check('_validate("models.cooldown_steps_s", "30, 60, 120") == [30, 60, 120]',
          L._validate("models.cooldown_steps_s", "30, 60, 120") == [30, 60, 120],
          str(L._validate("models.cooldown_steps_s", "30, 60, 120")))
    spec = L.LISTS["models.cooldown_steps_s"]
    bad_hi = spec["max"] + 1
    over_list = raises(lambda: L._validate("models.cooldown_steps_s", f"30, {bad_hi}, 120"))
    check("阶梯里某一档越界则整条拒绝（ValueError）",
          isinstance(over_list, ValueError), repr(over_list))
    over_lo = raises(lambda: L._validate("models.cooldown_steps_s", f"0, {spec['min']}"))
    check("阶梯里某一档低于 min 也被拒", isinstance(over_lo, ValueError), repr(over_lo))
    empty_list = raises(lambda: L._validate("models.cooldown_steps_s", ""))
    check("空阶梯被拒（至少留一级）", isinstance(empty_list, ValueError), repr(empty_list))

    use_panel({})
    before = set(L.load().keys())
    res = L.apply_preset("unrestricted", who="test")
    after = L.load()
    check("apply_preset 返回 mode=unrestricted", res.get("mode") == "unrestricted", str(res))
    check("load()['mode'] 变成 'unrestricted'", after.get("mode") == "unrestricted",
          str(after.get("mode")))
    claimed = L.PRESETS["unrestricted"]["values"]
    unwritten = [k for k, v in claimed.items() if L.get(k) != L._validate(k, v)]
    check("预设声称的每一项都真的写进了面板", not unwritten, str(unwritten))
    check("预设项数非空（下面这条才有意义）", len(claimed) >= 5, str(len(claimed)))
    bad_preset = raises(lambda: L.apply_preset("does-not-exist"))
    check("未知预设被拒（KeyError）", isinstance(bad_preset, KeyError), repr(bad_preset))
    check("apply_preset 不新增顶层未知段（只写它声称的键）",
          set(after.keys()) <= before | {"mode", "_saved_at"},
          str(set(after.keys()) - before))

    # ── [E] overlays 把面板值覆盖到旧键名 ───────────────────────────
    print("\n[E] overlays 真的覆盖旧键（消费者读旧键，值来自面板）")
    use_panel({
        "attempt_budget": {"per_day": 33},
        "cooldowns": {"project_h": 33},
        "concurrency": {"cooldown_s": 44},
        "bridge": {"max_runs_per_hour": 66},
        "explorer": {"promote_per_round": 7},
        "models": {"window_s": 55, "free_only": False},
    })
    check("overlay_life: attempt_budget.per_day=33 → max_attempts_per_day==33",
          L.overlay_life()["max_attempts_per_day"] == 33,
          str(L.overlay_life()["max_attempts_per_day"]))
    check("overlay_idle: cooldowns.project_h=33 → project_cooldown_hours==33",
          L.overlay_idle()["project_cooldown_hours"] == 33,
          str(L.overlay_idle()["project_cooldown_hours"]))
    check("overlay_scheduler: concurrency.cooldown_s=44 → cooldown_s==44",
          L.overlay_scheduler()["cooldown_s"] == 44,
          str(L.overlay_scheduler()["cooldown_s"]))
    check("overlay_bridge: bridge.max_runs_per_hour=66 → max_runs_per_hour==66",
          L.overlay_bridge()["max_runs_per_hour"] == 66,
          str(L.overlay_bridge()["max_runs_per_hour"]))
    check("overlay_explorer: explorer.promote_per_round=7 → promote_per_round==7",
          L.overlay_explorer()["promote_per_round"] == 7,
          str(L.overlay_explorer()["promote_per_round"]))
    check("overlay_models_policy: models.free_only=False → free_only is False",
          L.overlay_models_policy()["free_only"] is False,
          str(L.overlay_models_policy()["free_only"]))
    check("overlay_models_policy: models.window_s=55 → window_s==55",
          L.overlay_models_policy()["window_s"] == 55,
          str(L.overlay_models_policy()["window_s"]))

    # ── [F] 坏文件 restrictive 回退，不抛异常 ──────────────────────
    print("\n[F] 损坏的 limits.json 不能让循环停摆")
    L.LIMITS_FILE.write_text("{ this is not valid json ", encoding="utf-8")
    got = raises(lambda: L.load())
    check("load() 面对垃圾内容不抛异常", got is None, repr(got))
    _fb = L.load()
    check("load() 损坏回退 restrictive（自主/外部关、预算有限）",
          _fb.get("_fallback_restrictive") is True
          and _fb["autonomy"]["enabled"] is False
          and _fb["external"]["submit_enabled"] is False
          and 0 < _fb["attempt_budget"]["per_day"] < 1000,
          str(_fb)[:120])
    # 半截对象（能解析但不是 dict）也要兜住
    L.LIMITS_FILE.write_text("[1, 2, 3]", encoding="utf-8")
    got2 = raises(lambda: L.load())
    check("load() 面对非对象内容也不抛，回退 restrictive",
          got2 is None and L.load().get("_fallback_restrictive") is True,
          repr(got2))

finally:
    for _a, _v in _real.items():
        setattr(L, _a, _v)
    import shutil
    shutil.rmtree(_tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
