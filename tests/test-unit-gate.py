#!/usr/bin/env python3
"""unit.* fail-closed 加载闸（B0b W3）的契约测试。

覆盖（B0b 任务书 §3 fail-closed 契约 / §5 W3 行）：
  [A] 默认零违规：空面板、出厂值、真实 config/limits.json 三种输入下
      unit_gate_problems == [] 且 load() 不抛（golden 不变的关键）。
  [B] 规则①：单元模式已启用而四项预算未配齐 → 每项一条违规；配齐后归零。
      改面板值 → 闸结果跟着变（本批 unit.* 键的唯一消费者就是闸）。
  [C] 规则②：contracts ∧ ¬turnaround → 违规，消息点名两个键。
  [D] 规则③：max_depth>1 缺 turnaround/contracts/b3_gate_passed → 各一条；
      depth_override 单独开树不受 ③（但受 ①）。
  [E] depth_override 形状：非列表 / 元素非对象 / 缺 topic、缺 max_depth /
      max_depth 出 [1,4] 域 / topic 非非空字符串 → 各自算违规（fail-closed）。
  [F] AGENT_STACK_TEST=1 豁免：同一份违规配置带上环境变量 load() 不抛、
      拿掉就抛；豁免只免抛出、不免判定。
  [G] 落位钉死：SAFE_FALLBACK["unit"] 与 config/limits.json 的 unit 段逐键
      相等（防两处数字漂移）；闸的「缺省=0/关」口径单独钉住。

跑法：AGENT_STACK_TEST=1 python3 tests/test-unit-gate.py（不带环境变量跑
也必须全绿——文件内部自己切换该变量并在 finally 里还原）。

不碰生产文件：读写都指向临时目录里的 L.LIMITS_FILE（与 tests/test-limits.py
同一套隔离手法）。limits.py 不读 AGENT_STACK_HOME（那是 runtime/paths.py 的
个人目录根，管的是 topics/life，不是面板），所以这里的隔离是模块属性重定向。
"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent  # 仓库根（worktree 也适用）
sys.path.insert(0, str(STACK / "src"))

from agent_stack import limits as L  # noqa: E402

P = F = 0
FAILED: list[str] = []
#: 规则①的四项预算（键名，测试里反复断言用）。
FOUR = ("unit.topic_max_calls", "unit.topic_max_tokens",
        "unit.topic_max_active_wall_h", "unit.max_total_units")


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


# ── 面板沙箱：读写全指向临时文件，绝不碰生产 config/limits.json ────────────
_tmp = Path(tempfile.mkdtemp(prefix="unit-gate-"))
_REAL = {a: getattr(L, a) for a in ("LIMITS_FILE", "AUDIT_LOG")}
L.LIMITS_FILE = _tmp / "config" / "limits.json"
L.AUDIT_LOG = _tmp / "limits-audit.jsonl"
_ENV0 = os.environ.get("AGENT_STACK_TEST")


def use_config(obj: dict) -> None:
    """把一份面板原文落到临时文件，并清掉进程内合并缓存（mtime 可能同拍）。"""
    L.LIMITS_FILE.parent.mkdir(parents=True, exist_ok=True)
    L.LIMITS_FILE.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    L._MERGED.clear()


def raises(fn):
    """fn() 抛异常就返回异常实例，否则返回 None。"""
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        return e
    return None


def merged_problems(raw: dict) -> list[str]:
    """对「出厂值 ⊕ raw」跑闸——这就是 load() 在合并后看到的那份 cfg。"""
    return L.unit_gate_problems(L._merge(copy.deepcopy(L.SAFE_FALLBACK), raw))


def on_disk_problems() -> list[str]:
    """对面板文件**当前的原文**跑闸（不经过 load()：违规时 load() 自己会抛）。"""
    raw = json.loads(L.LIMITS_FILE.read_text(encoding="utf-8"))
    return merged_problems(raw)


try:
    # ── [A] 默认零违规（golden 的前提）─────────────────────────────────
    print("\n[A] 默认零违规（默认配置下决策轨迹与旧版逐项相等的前提）")
    use_config({})
    err = raises(lambda: L.load())
    check("空面板 load() 不抛", err is None, repr(err))
    check("空面板闸判定为空", L.unit_gate_problems(L.load()) == [],
          str(L.unit_gate_problems(L.load())))
    check("合并后 unit 段 = 出厂值（全关/全零）",
          L.load().get("unit") == L.SAFE_FALLBACK["unit"],
          str(L.load().get("unit")))

    use_config(copy.deepcopy(L.SAFE_FALLBACK))     # 出厂值写全 → 闸也必须认
    err = raises(lambda: L.load())
    check("出厂值整份写进面板也不抛、零违规",
          err is None and L.unit_gate_problems(L.load()) == [], repr(err))

    use_config(json.loads(
        (STACK / "config" / "limits.json").read_text(encoding="utf-8")))
    err = raises(lambda: L.load())
    check("真实 config/limits.json（追加 unit 段后）load() 不抛、零违规",
          err is None and L.unit_gate_problems(L.load()) == [], repr(err))

    m = L._merge(copy.deepcopy(L.SAFE_FALLBACK),
                 {"unit": {"turnaround": True,
                           "depth_override": [{"topic": "t", "max_depth": 9}]}})
    snap = copy.deepcopy(m)
    L.unit_gate_problems(m)
    check("闸是纯函数：判定不改输入", m == snap, "cfg 被改动")

    # ── [B] 规则①：单元模式开了，四项预算必须配齐 ─────────────────────
    print("\n[B] 规则①：预算四项必须全 >0（0=未配，不是不限量）")
    os.environ.pop("AGENT_STACK_TEST", None)
    use_config({"unit": {"turnaround": True, "topic_max_calls": 0,
                         "topic_max_tokens": 0, "topic_max_active_wall_h": 0.0,
                         "max_total_units": 0}})
    err = raises(lambda: L.load())
    check("turnaround 开而预算全 0 → load() 抛 UnitGateError",
          isinstance(err, L.UnitGateError), repr(err))
    msg = str(err) if err else ""
    check("违规消息列出全部四项预算键", all(k in msg for k in FOUR), msg[:400])
    check("四项各报一条（不是合并成一句）", msg.count("必须 >0") == 4, msg)

    bare = L.unit_gate_problems({"unit": {"turnaround": True}})
    check("裸 cfg 里四项预算缺省按「未配」报满 4 条（W4 负向①的口径）",
          len(bare) == 4 and all(any(k in p for p in bare) for k in FOUR),
          str(bare))

    use_config({"unit": {"turnaround": True, "topic_max_calls": 5000,
                         "max_total_units": 0}})
    err = raises(lambda: L.load())
    msg3 = str(err) if err else ""
    check("只配一项 → 剩下三项各报一条",
          isinstance(err, L.UnitGateError) and msg3.count("必须 >0") == 3
          and "unit.topic_max_calls 必须 >0" not in msg3, msg3[:400])

    use_config({"unit": {"turnaround": True, "topic_max_calls": 5000,
                         "topic_max_tokens": 2000000,
                         "topic_max_active_wall_h": 2.0,
                         "max_total_units": 40}})
    err = raises(lambda: L.load())
    check("预算配齐后规则①归零（load() 不抛、闸为空）",
          err is None and L.unit_gate_problems(L.load()) == [], repr(err))

    # ── [C] 规则②：contracts 不能脱离 turnaround 单开 ─────────────────
    print("\n[C] 规则②：contracts ∧ ¬turnaround ⇒ 违规")
    use_config({"unit": {"contracts": True}})
    err = raises(lambda: L.load())
    check("contracts 单开 → load() 抛 UnitGateError",
          isinstance(err, L.UnitGateError), repr(err))
    msg = str(err) if err else ""
    check("违规消息同时点名 unit.contracts 与 unit.turnaround",
          "unit.contracts" in msg and "unit.turnaround" in msg, msg[:400])

    use_config({"unit": {"contracts": True, "turnaround": True,
                         "topic_max_calls": 5000, "topic_max_tokens": 2000000,
                         "topic_max_active_wall_h": 2.0,
                         "max_total_units": 40}})
    err = raises(lambda: L.load())
    check("contracts + turnaround + 预算配齐 → 零违规",
          err is None and L.unit_gate_problems(L.load()) == [], repr(err))

    # ── [D] 规则③：max_depth>1 要完整的往返机制与 B3 门禁 ─────────────
    print("\n[D] 规则③：max_depth>1 ⇒ turnaround ∧ contracts ∧ b3_gate_passed")
    use_config({"unit": {"max_depth": 2}})
    err = raises(lambda: L.load())
    check("max_depth=2 什么都不配 → 抛 UnitGateError",
          isinstance(err, L.UnitGateError), repr(err))
    msg = str(err) if err else ""
    for k in ("unit.turnaround", "unit.contracts", "unit.b3_gate_passed"):
        check(f"违规消息点名 {k}", k in msg, msg[:400])
    check("max_depth>1 同时触发规则①（未配的三项预算也在消息里）",
          all(f"unit.{k}" in msg for k in
              ("topic_max_calls", "topic_max_tokens", "topic_max_active_wall_h")),
          msg[:400])
    check("max_total_units 出厂 40 >0：不被报（合并路径永远有值）",
          "unit.max_total_units 必须 >0" not in msg, msg[:400])

    use_config({"unit": {"max_depth": 2, "turnaround": True, "contracts": True,
                         "b3_gate_passed": True, "topic_max_calls": 5000,
                         "topic_max_tokens": 2000000,
                         "topic_max_active_wall_h": 2.0,
                         "max_total_units": 40}})
    err = raises(lambda: L.load())
    check("三件套 + 预算配齐后规则③归零",
          err is None and L.unit_gate_problems(L.load()) == [], repr(err))

    use_config({"unit": {"depth_override": [{"topic": "t-a", "max_depth": 2}]}})
    probs = on_disk_problems()
    check("depth_override 开树触发规则①（预算未配被点名）",
          any("unit.topic_max_calls 必须 >0" in p for p in probs), str(probs))
    check("depth_override 不受规则③（不要求 b3_gate_passed）",
          not any("unit.b3_gate_passed" in p for p in probs), str(probs))
    check("depth_override 不受规则③（不要求三件套，只有预算 3 条）",
          len(probs) == 3, str(probs))

    use_config({"unit": {"depth_override": [{"topic": "t-a", "max_depth": 2}],
                         "topic_max_calls": 5000, "topic_max_tokens": 2000000,
                         "topic_max_active_wall_h": 2.0,
                         "max_total_units": 40}})
    check("depth_override + 预算配齐 → 零违规（开树不动主深度）",
          on_disk_problems() == [], str(on_disk_problems()))

    # ── [E] depth_override 形状校验（形状坏 = 配置不可信 = fail-closed）──
    print("\n[E] depth_override 形状：非列表 / 缺键 / 域外都算违规")
    cases = [
        ({"depth_override": "t-a"}, "unit.depth_override 必须是列表"),
        ({"depth_override": [42]}, "必须是对象"),
        ({"depth_override": [{"topic": "t-a"}]}, "缺 max_depth 键"),
        ({"depth_override": [{"max_depth": 2}]}, "缺 topic 键"),
        ({"depth_override": [{"topic": "t-a", "max_depth": 5}]}, "超出 [1,4]"),
        ({"depth_override": [{"topic": "t-a", "max_depth": 0}]}, "超出 [1,4]"),
        ({"depth_override": [{"topic": "", "max_depth": 2}]}, "非空字符串"),
        ({"depth_override": [{"topic": "t-a", "max_depth": "深"}]},
         "必须是数字"),
    ]
    for raw_u, want in cases:
        probs = L.unit_gate_problems({"unit": dict(raw_u)})
        check(f"{raw_u!r} → 违规含「{want}」", any(want in p for p in probs),
              str(probs))

    okp = L.unit_gate_problems({"unit": {"depth_override": [
        {"topic": "t-a", "max_depth": 1}, {"topic": "t-b", "max_depth": 4}]}})
    # 形状违规的标记只有两种：容器「unit.depth_override 必须是…」与元素
    # 「unit.depth_override[i] …」。规则①的理由文本里那句
    # 「unit.depth_override 非空」是触发原因，不是形状违规。
    check("域内 [1,4] 与非空 topic 不报形状违规（只余规则①的预算违规）",
          not any(("depth_override[" in p) or ("unit.depth_override 必须是" in p)
                  for p in okp), str(okp))
    check("对照：该输入下规则①确实触发（裸 cfg 预算未配 = 4 条）",
          len(okp) == 4, str(len(okp)))
    check("depth_override 缺省 = 未配置（不报形状）",
          not any("depth_override" in p
                  for p in L.unit_gate_problems({"unit": {}})), "")
    check("depth_override: null = 未配置（不报形状）",
          not any("depth_override" in p for p in L.unit_gate_problems(
              {"unit": {"depth_override": None}})), "")

    os.environ.pop("AGENT_STACK_TEST", None)
    use_config({"unit": {"depth_override": [{"topic": "t-a", "max_depth": 9}]}})
    err = raises(lambda: L.load())
    check("域外 max_depth 经 load() 也 fail-closed",
          isinstance(err, L.UnitGateError) and "[1,4]" in str(err), repr(err))

    # ── [F] AGENT_STACK_TEST=1 豁免与组合 ──────────────────────────────
    print("\n[F] AGENT_STACK_TEST=1 豁免：免抛出，不免判定")
    viol = {"unit": {"max_depth": 2, "max_total_units": 0}}
    use_config(viol)
    os.environ["AGENT_STACK_TEST"] = "1"
    err = raises(lambda: L.load())
    check("违规配置 + TEST=1 → load() 不抛", err is None, repr(err))
    probs = L.unit_gate_problems(L.load())
    check("TEST=1 下闸仍列违规（①4 条 + ③3 条 = 7）",
          len(probs) == 7, str(probs))
    os.environ.pop("AGENT_STACK_TEST", None)
    use_config(viol)     # 重写换签名，绕开合并缓存
    err = raises(lambda: L.load())
    check("同一份违规配置拿掉 TEST → 立刻抛",
          isinstance(err, L.UnitGateError), repr(err))
    msg = str(err) if err else ""
    check("异常消息列出全部违规键（四预算 + 三件套）",
          all(k in msg for k in FOUR + ("unit.turnaround", "unit.contracts",
                                        "unit.b3_gate_passed")), msg[:500])

    use_config({"unit": 5})   # unit 段被手改坏成标量
    err = raises(lambda: L.load())
    check("unit 段非对象经 load() 也 fail-closed",
          isinstance(err, L.UnitGateError) and "必须是对象" in str(err),
          repr(err))

    # ── [G] 落位钉死：出厂值表、面板文件、闸缺省口径三者一致 ───────────
    print("\n[G] 落位一致性：SAFE_FALLBACK ⇔ config/limits.json ⇔ 闸缺省")
    unit_defaults = {
        "max_depth": 1, "turnaround": False, "contracts": False,
        "b3_gate_passed": False, "max_total_units": 40, "max_repair": 3,
        "max_supplement": 2, "contract_revision_cap": 3,
        "topic_max_calls": 0, "topic_max_tokens": 0,
        "topic_max_active_wall_h": 0.0, "session_timeout_s": 900,
        "infra_pause_streak": 3, "budget_soft_ratio": 0.8,
        "budget_suspend_max_h": 72, "depth_override": [],
        "intake_cutover": False, "adapt_promotion": True,
        "wave_size": 1, "dynamic_budget": False,
        "require_independent_checker": False}
    check("SAFE_FALLBACK['unit'] 与任务书 §3 默认值逐键相等",
          L.SAFE_FALLBACK.get("unit") == unit_defaults,
          str(L.SAFE_FALLBACK.get("unit")))
    disk = json.loads(
        (STACK / "config" / "limits.json").read_text(encoding="utf-8"))
    disk_unit = disk.get("unit") or {}
    # D2 扳闸时代（2026-11-17 集成裁决）：活文件钉从「逐键相等」升级为
    # 「键集一致 + 闸关时逐键相等 + 闸开时四预算 >0」——合法运维扳闸不再
    # 误红，野键与「闸开但没配钱」仍然拦。
    rogue = sorted(set(disk_unit) - set(unit_defaults) - {"_why"})
    check("config/limits.json 的 unit 段无野键（键集==出厂键集，_why 不计）",
          not rogue, str(rogue))
    live_cutover = disk_unit.get("intake_cutover")
    if live_cutover is True:
        budgets = ("topic_max_calls", "topic_max_tokens",
                   "topic_max_active_wall_h", "max_total_units")
        dynamic = bool(disk_unit.get("dynamic_budget"))
        bad = {}
        for k in budgets:
            v = disk_unit.get(k)
            # 动态预算下 max_total_units=0 是“按真实资源推导”，不是未配置。
            ok = (isinstance(v, (int, float)) and
                  (v >= 0 if (dynamic and k == "max_total_units") else v > 0))
            if not ok:
                bad[k] = v
        check("活文件闸开一致性：cutover=true ⇒ 资源预算 >0；动态预算允许 max_total_units=0",
              not bad, str(bad))
    else:
        drift = {k: (disk_unit.get(k), v) for k, v in unit_defaults.items()
                 if k != "intake_cutover" and disk_unit.get(k) != v}
        check("config/limits.json 的 unit 段与出厂值逐键相等（闸关时；_why 不计）",
              not drift, str(drift))
    check("unit.intake_cutover 落位（D2 切换闸：出厂恒关；不进 BOOLS/LABELS）",
          L.SAFE_FALLBACK["unit"].get("intake_cutover") is False
          and isinstance(live_cutover, bool)
          and "unit.intake_cutover" not in L.BOOLS
          and "unit.intake_cutover" not in L.LABELS, "")
    check("闸缺省口径：空 unit 段与无 unit 段都零违规（向后兼容旧配置）",
          L.unit_gate_problems({"unit": {}}) == []
          and L.unit_gate_problems({}) == [], "")
    check("闸缺省口径：unit 段被写成非对象 → 单条形状违规",
          len(L.unit_gate_problems({"unit": 5})) == 1
          and "必须是对象" in L.unit_gate_problems({"unit": 5})[0], "")
    check("面板自检与受理解闸同源：当前配置零违规（动态预算不误报）",
          L.unit_panel_problems(disk) == [], str(L.unit_panel_problems(disk)))
    _nodyn = json.loads(json.dumps(disk))
    _nodyn["unit"]["dynamic_budget"] = False
    _nodyn["unit"]["max_total_units"] = 0
    check("面板自检：关闭动态预算后 max_total_units=0 仍报违规",
          any("max_total_units" in p for p in L.unit_panel_problems(_nodyn)),
          str(L.unit_panel_problems(_nodyn)))
    _badws = json.loads(json.dumps(disk))
    _badws["unit"]["wave_size"] = 9
    check("面板自检：wave_size 超出 [1,8] 报违规",
          any("wave_size" in p for p in L.unit_panel_problems(_badws)),
          str(L.unit_panel_problems(_badws)))
    _nocut = {"unit": {"intake_cutover": False, "wave_size": 1}}
    check("面板自检：cutover 未开给出受理解闸提示",
          any("intake_cutover" in p for p in L.unit_panel_problems(_nocut)),
          str(L.unit_panel_problems(_nocut)))
    _adap = json.loads(json.dumps(disk))
    _adap["unit"]["b3_gate_passed"] = False
    _adap["unit"]["adapt_promotion"] = True
    check("面板自检：adapt_promotion 开但 b3_gate_passed=false 报违规",
          any("adapt_promotion" in p for p in L.unit_panel_problems(_adap)),
          str(L.unit_panel_problems(_adap)))
finally:
    for _a, _v in _REAL.items():
        setattr(L, _a, _v)
    if _ENV0 is None:
        os.environ.pop("AGENT_STACK_TEST", None)
    else:
        os.environ["AGENT_STACK_TEST"] = _ENV0
    import shutil
    shutil.rmtree(_tmp, ignore_errors=True)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
sys.exit(0)
