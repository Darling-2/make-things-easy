#!/usr/bin/env python3
"""分解闸（flow/decompose.py）纯函数测试 —— 零模型调用、零 IO。

验证六件事（B2 任务书 §5 U2 行 + 工位判据）：
  1. 合法多成果单元（多文件 + 对外 key + 独立验收 + 不可再分理由）→ 零违规；
     unit 必备键形状钉死；
  2. 七个违规码逐条触发 ≥1 例（含兄弟写集交集元素出现在违规串）；
  3. 电线反例逐条拒：wire_examples() 清单与判定不漂移（反例捏成 unit
     喂回 cohesion_check，对应码真的拦下来）；
  4. complexity_scale 边界：全零 facts → {1,1}；1 需求 → fanout 1；
     requirements=50/artifacts=40 → fanout≤16 且 reason 提天花板；
     deps_depth=9 → depth≤4；16+ 工件 → fanout≤16；
  5. skill_first：双关键词命中 / 单 ≥4 字关键词命中 / 未命中 None /
     大小写不敏感 / 中英标点切词；
  6. 纯函数：同输入连续调用结果逐字相等、返回新列表（无隐藏状态）。

设计依据：修订版 §5.1 功能内聚判据（"插座不电线"）+ B2 任务书 §3 U2。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.flow.decompose import (  # noqa: E402
    cohesion_check, complexity_scale, skill_first, wire_examples)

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


def codes(violations: list[str]) -> list[str]:
    """违规串的码部分（串形如 "code: 中文说明"）。"""
    return [v.split(":", 1)[0] for v in violations]


def has(vs: list[str], code: str, needle: str = "") -> bool:
    """某码出现，且（可选）串里含某片段。"""
    return any(v.split(":", 1)[0] == code and needle in v for v in vs)


def _unit(**over) -> dict:
    """合法基准单元：多文件 + 对外 key + 独立验收 + 不可再分理由。"""
    base = {
        "name": "u-delivery",
        "goal": "实现 DeliveryEnvelope 交付包契约与校验",
        "contract_key": "delivery.envelope.v1",
        "acceptance": [
            "python3 tests/test-delivery.py 全绿",
            {"cmd": "python3 -m py_compile src/agent_stack/contracts/delivery.py",
             "refs": []},
        ],
        "write_set": [
            "src/agent_stack/contracts/delivery.py",
            "tests/test-delivery.py",
            "docs/research/delivery-notes.md",
        ],
        "irreducible_reason": "契约、校验与配套测试共用同一组字段形状，"
                              "拆开任何一刀都要跨单元对字段",
    }
    base.update(over)
    return base


def _siblings() -> list[dict]:
    """两个合法兄弟：写集与 u-delivery 不相交。"""
    return [
        _unit(name="u-ledger", goal="单元 I/O 账本",
              contract_key="unit.ledger.v1",
              acceptance=["python3 tests/test-ledger.py 全绿"],
              write_set=["src/agent_stack/flow/ledger.py",
                         "tests/test-ledger.py"]),
        _unit(name="u-dispatch", goal="派工信封",
              contract_key="unit.dispatch.v1",
              acceptance=["python3 tests/test-dispatch.py 全绿"],
              write_set=["src/agent_stack/flow/dispatch.py"]),
    ]


# ────────────────────────────────────────────────────────────
print("\n[1] 合法单元相容 + 形状钉死")
_r = cohesion_check(_unit(), _siblings())
check("合法多成果单元 → 零违规", _r == [], str(_r))
check("无兄弟也零违规", cohesion_check(_unit(), []) == [],
      str(cohesion_check(_unit(), [])))
check("unit 必备键 = 任务书 §3 U2 钉死的六个",
      set(_unit()) == {"name", "goal", "contract_key", "acceptance",
                       "write_set", "irreducible_reason"},
      str(sorted(_unit())))

# ────────────────────────────────────────────────────────────
print("\n[2] 七个违规码逐条触发")
_v = cohesion_check(_unit(contract_key=""), [])
check("missing.contract_key（空串）", has(_v, "missing.contract_key"), str(_v))
check("违规串含'插座不电线'隐喻",
      any("插座不电线" in v for v in _v), str(_v))
check("missing.contract_key（None 同判）",
      has(cohesion_check(_unit(contract_key=None), []),
          "missing.contract_key"), "")
_v = cohesion_check(_unit(acceptance=[]), [])
check("missing.acceptance（空列表）", has(_v, "missing.acceptance"), str(_v))
check("missing.acceptance（全空串）",
      has(cohesion_check(_unit(acceptance=["", "  "]), []),
          "missing.acceptance"), "")
check("missing.acceptance（None 同判）",
      has(cohesion_check(_unit(acceptance=None), []),
          "missing.acceptance"), "")
check("missing.irreducible_reason（空串）",
      has(cohesion_check(_unit(irreducible_reason=""), []),
          "missing.irreducible_reason"), "")
check("missing.irreducible_reason（None 同判）",
      has(cohesion_check(_unit(irreducible_reason=None), []),
          "missing.irreducible_reason"), "")
check("write_set.empty（空列表）",
      has(cohesion_check(_unit(write_set=[]), []), "write_set.empty"), "")
check("write_set.empty（全空白项归一后为空）",
      has(cohesion_check(_unit(write_set=["", "   "]), []),
          "write_set.empty"), "")

_v = cohesion_check(_unit(write_set=["src/agent_stack/contracts/delivery.py"]),
                    [_unit(name="u-a", write_set=["a.py"]),
                     _unit(name="u-b", write_set=[
                         "src/agent_stack/contracts/delivery.py", "b.py"])])
check("write_set.sibling_overlap（norm_rel 后相交）",
      has(_v, "write_set.sibling_overlap"), str(_v))
check("交集元素出现在违规串",
      any("src/agent_stack/contracts/delivery.py" in v for v in _v), str(_v))
_v = cohesion_check(_unit(write_set=["b.py", "a.py"]),
                    [_unit(name="sib", write_set=["a.py", "b.py", "c.py"])])
check("交集多元素排序进串（a.py、b.py）",
      any("a.py、b.py" in v for v in _v), str(_v))
_v = cohesion_check(_unit(),
                    [_unit(name="z-b", write_set=["docs/research/delivery-notes.md"]),
                     _unit(name="a-a", write_set=["tests/test-delivery.py"])])
check("两个相交兄弟 → 各一条，按兄弟名稳定排序",
      len([v for v in _v if v.startswith("write_set.sibling_overlap")]) == 2
      and "a-a" in _v[0] and "z-b" in _v[1], str(_v))
check("./ 前缀不躲过相交判定",
      has(cohesion_check(_unit(write_set=["./shared.py"]),
                         [_unit(name="s", write_set=["shared.py"])]),
          "write_set.sibling_overlap"), "")

_v = cohesion_check(_unit(write_set=["solo.py"], contract_key="",
                          acceptance=[]), [])
check("wire.single_file_no_contract（单根电线）",
      has(_v, "wire.single_file_no_contract"), str(_v))
check("电线反例与 missing.* 叠加出现（不互相掩盖）",
      has(_v, "missing.contract_key") and has(_v, "missing.acceptance"),
      str(_v))

_v = cohesion_check(_unit(name="u-half", contract_key="u.half.v1",
                          write_set=["half.py"],
                          acceptance=[{"cmd": "cat u-a/out.md",
                                       "refs": ["u-a"]}]), [])
check("wire.half_function 恰好一条违规",
      _v == ["wire.half_function: 半个函数（acceptance 共 1 条、"
             "全部引用他人产物：u-a，没有一条验证自身交付）"], str(_v))
check("纯字符串验收项跳过 half_function 判定",
      not has(cohesion_check(_unit(acceptance=["pytest 自己的测试"]), []),
              "wire.half_function"), "")
check("混合形状（字符串 + dict）跳过判定",
      not has(cohesion_check(_unit(acceptance=[
          "pytest 自己的",
          {"cmd": "cat u-a/out.md", "refs": ["u-a"]}]), []),
          "wire.half_function"), "")
check("refs 含自己 → 不是半个函数",
      not has(cohesion_check(_unit(name="u-half", acceptance=[
          {"cmd": "pytest", "refs": ["u-half", "u-a"]}]), []),
          "wire.half_function"), "")
check("refs 为空 → 独立验收，不触发",
      not has(cohesion_check(_unit(acceptance=[
          {"cmd": "pytest", "refs": []}]), []), "wire.half_function"), "")
check("自己按 unit_id 优先识别",
      not has(cohesion_check(_unit(name="zzz", unit_id="u9", acceptance=[
          {"cmd": "pytest", "refs": ["u9"]}]), []), "wire.half_function"), "")

# ────────────────────────────────────────────────────────────
print("\n[3] 电线反例清单与判定不漂移")
_we = wire_examples()
check("清单四条", len(_we) == 4, str(len(_we)))
_flat = "\n".join(_we)
for kw in ("单根电线", "半个函数", "无独立验收", "写集重叠"):
    check(f"清单含反例：{kw}", kw in _flat, _flat)
_extracted = []
for ex in _we:
    m = re.search(r"（([a-z_.]+)）\Z", ex)
    _extracted.append(m.group(1) if m else "(无码)")
check("每条反例以（违规码）收尾", "(无码)" not in _extracted, str(_extracted))
check("反例码都在七码表内",
      set(_extracted) <= {"missing.contract_key", "missing.acceptance",
                          "missing.irreducible_reason",
                          "write_set.sibling_overlap", "write_set.empty",
                          "wire.single_file_no_contract",
                          "wire.half_function"}, str(_extracted))


def _wire_unit(code: str):
    """把每条反例捏成 unit（含兄弟），断言对应码真的拦下来。"""
    if code == "wire.single_file_no_contract":
        return _unit(name="w1", write_set=["solo.py"], contract_key="",
                     acceptance=[]), []
    if code == "wire.half_function":
        return _unit(name="w2", contract_key="w.v1", write_set=["half.py"],
                     acceptance=[{"cmd": "cat u-a/out.md",
                                  "refs": ["u-a"]}]), []
    if code == "missing.acceptance":
        return _unit(name="w3", acceptance=[]), []
    return _unit(name="w4", write_set=["shared.py"]), [
        _unit(name="sib", write_set=["shared.py"])]


for _code in dict.fromkeys(_extracted):        # 去重保序
    _u, _s = _wire_unit(_code)
    check(f"反例成真拒：{_code}", has(cohesion_check(_u, _s), _code),
          str(cohesion_check(_u, _s)))

# ────────────────────────────────────────────────────────────
print("\n[4] complexity_scale 边界")
_r0 = complexity_scale("任意目标", {})
check("全零 facts → {1,1}",
      _r0["fanout_hint"] == 1 and _r0["depth_hint"] == 1, str(_r0))
check("reason 提天花板与'能单单元完成就不拆'",
      "天花板" in _r0["reason"] and "能单单元完成就不拆" in _r0["reason"],
      _r0["reason"])
_r = complexity_scale("g", {"requirements": 1})
check("1 需求 → fanout 1", _r["fanout_hint"] == 1, str(_r))
_r = complexity_scale("g", {"requirements": 50, "artifacts": 40})
check("requirements=50/artifacts=40 → fanout=16（天花板）",
      _r["fanout_hint"] == 16 and "天花板" in _r["reason"], str(_r))
_r = complexity_scale("g", {"deps_depth": 9})
check("deps_depth=9 → depth=4（天花板）",
      _r["depth_hint"] == 4 and _r["fanout_hint"] == 1, str(_r))
_r = complexity_scale("g", {"artifacts": 16})
check("16 工件 → fanout 9（≤16）", _r["fanout_hint"] == 9, str(_r))
_r = complexity_scale("g", {"artifacts": 100})
check("100 工件 → fanout 钉在 16", _r["fanout_hint"] == 16, str(_r))
_r = complexity_scale("g", {"external_integrations": 8})
check("外部集成 8 → depth 3", _r["depth_hint"] == 3, str(_r))
_r = complexity_scale("g", {"requirements": 48})
check("48 需求 → fanout 17 溢出钳回 16", _r["fanout_hint"] == 16, str(_r))
_r = complexity_scale("g", {"requirements": 6})
check("缺键按 0（只给 requirements=6 → fanout 3）",
      _r["fanout_hint"] == 3 and _r["depth_hint"] == 1, str(_r))
_r = complexity_scale("g", {"requirements": "abc", "deps_depth": None})
check("非法值按 0", _r["fanout_hint"] == 1 and _r["depth_hint"] == 1, str(_r))
_r = complexity_scale("g", None)
check("facts=None → {1,1}", _r["fanout_hint"] == 1 and _r["depth_hint"] == 1,
      str(_r))

# ────────────────────────────────────────────────────────────
print("\n[5] skill_first 命中与未命中（软信号，不拦门）")
_IDX = [
    {"name": "delivery-pack", "keywords": ["delivery", "envelope", "交付包"],
     "path": "skills/delivery-pack/SKILL.md"},
    {"name": "ledger-probe", "keywords": ["blackboard"],
     "path": "skills/ledger-probe/SKILL.md"},
]
_hit = skill_first("实现 delivery envelope 校验", _IDX)
check("双关键词命中，返回逐字形状",
      _hit == {"skill": "delivery-pack",
               "path": "skills/delivery-pack/SKILL.md",
               "suggest": "no_split"}, str(_hit))
check("大小写不敏感（DELIVERY Envelope）",
      skill_first("DELIVERY Envelope 落盘", _IDX) == _hit,
      str(skill_first("DELIVERY Envelope 落盘", _IDX)))
_hit2 = skill_first("重构 blackboard 索引", _IDX)
check("单 ≥4 字关键词命中（blackboard）",
      _hit2 is not None and _hit2["skill"] == "ledger-probe", str(_hit2))
check("未命中 → None",
      skill_first("写一首关于春天的诗", _IDX) is None, "")
check("3 字中文关键词单词覆盖不够（交付包）",
      skill_first("实现 交付包", _IDX) is None, "")
check("双中文关键词覆盖 ≥2 → 命中",
      skill_first("实现 交付包 与 envelope", _IDX) == _hit, "")
_long = [{"name": "d4", "keywords": ["结构化交付"], "path": "p/d4.md"}]
check("≥4 字中文关键词单覆盖命中",
      skill_first("实现 结构化交付（D4）", _long) is not None, "")
check("中英标点参与切词（逗号/连字符）",
      skill_first("delivery,envelope", _IDX) == _hit
      and skill_first("delivery-envelope", _IDX) == _hit, "")
check("空 goal / 空 index / None → None",
      skill_first("", _IDX) is None and skill_first("blackboard", []) is None
      and skill_first("blackboard", None) is None, "")
_idx_junk = [None, "junk",
             {"name": "x", "keywords": ["blackboard"], "path": "p/x.md"}]
check("非法条目跳过不抛",
      (skill_first("blackboard 优化", _idx_junk) or {}).get("skill") == "x",
      str(skill_first("blackboard 优化", _idx_junk)))
_idx2 = [{"name": "first", "keywords": ["blackboard"], "path": "a.md"},
         {"name": "second", "keywords": ["blackboard"], "path": "b.md"}]
check("多命中取首条（原顺序，确定性）",
      skill_first("blackboard 优化", _idx2)["skill"] == "first", "")

# ────────────────────────────────────────────────────────────
print("\n[6] 纯函数：同输入逐字相等，无隐藏状态")
_u, _s = _unit(), _siblings()
_r1 = cohesion_check(_u, _s)
_r2 = cohesion_check(_u, _s)
check("cohesion_check 同输入两次逐字相等",
      _r1 == _r2 and _r1 is not _r2, str((_r1, _r2)))
_dirty = cohesion_check(_unit(contract_key=""), [])
_snap = list(_dirty)
_dirty.append("调用方塞进来的脏数据")
check("返回列表是新建的（污染不影响下次）",
      cohesion_check(_unit(contract_key=""), []) == _snap,
      str(cohesion_check(_unit(contract_key=""), [])))
check("complexity_scale 同输入两次逐字相等",
      complexity_scale("g", {"requirements": 7, "artifacts": 3})
      == complexity_scale("g", {"requirements": 7, "artifacts": 3}), "")
check("skill_first 同输入两次逐字相等",
      skill_first("delivery envelope", _IDX)
      == skill_first("delivery envelope", _IDX), "")
_w1 = wire_examples()
_w1.append("脏数据")
check("wire_examples 每次返回新清单",
      len(wire_examples()) == 4 and "脏数据" not in wire_examples(), "")
check("unit=None 不抛，fail-closed 全部 missing + 电线",
      set(codes(cohesion_check(None, []))) == {
          "missing.contract_key", "missing.acceptance",
          "missing.irreducible_reason", "write_set.empty",
          "wire.single_file_no_contract"},
      str(cohesion_check(None, [])))
check("兄弟列表混入 None/字符串忽略不抛",
      cohesion_check(_unit(), [None, "junk", 42]) == [],
      str(cohesion_check(_unit(), [None, "junk", 42])))

# ────────────────────────────────────────────────────────────
print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
