#!/usr/bin/env python3
"""计划里的 role / mode：调研型 topic 不再被硬塞执行者。

验证三件事（纯函数，不调模型）：
  1. `_parse_plan` 保留 role、非法/缺失 → executor，mode 能取到；
  2. **没有 verify 的调研任务不再被丢弃**，由 `ensure_verify` 生成
     "报告存在 + 至少一个标题"的兜底检查；
  3. `check_plan` 接受合法角色，未知角色会被拦下。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))

# pipeline 依赖 fcntl / bwrap，Windows 上无法加载；这里明确跳过，
# 而不是让一个环境问题伪装成"测试通过"。
if not sys.platform.startswith("linux"):
    print(f"SKIP: 需要 Linux（fcntl/bwrap），当前 {sys.platform}")
    sys.exit(0)

import pipeline as PL  # noqa: E402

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


def _plan(mode: str, tasks: list[dict]) -> str:
    return json.dumps({"mode": mode, "tasks": tasks}, ensure_ascii=False)


print("\n[1] role 解析：保留 / 非法降级 / 缺失降级")
_base = {"id": "t1", "goal": "调研", "write_set": ["docs/research/x.md"],
         "read_set": ["scripts/pipeline.py"], "verify_commands": []}
_t, _m = PL._parse_plan(_plan("research", [{**_base, "role": "explorer"}]), 5,
                        with_mode=True)
check("合法 role 被保留", _t[0]["role"] == "explorer", str(_t[0]))
check("read_set 被保留", _t[0]["read_set"] == ["scripts/pipeline.py"], str(_t[0]))
check("mode=research 被解析", _m == "research", _m)

_t = PL._parse_plan(_plan("build", [{**_base, "role": "hacker"}]), 5)
check("非法 role → executor", _t[0]["role"] == "executor", str(_t[0]))
_t = PL._parse_plan(_plan("build", [_base]), 5)
check("缺失 role → executor", _t[0]["role"] == "executor", str(_t[0]))
_t, _m = PL._parse_plan(_plan("nonsense", [_base]), 5, with_mode=True)
check("非法 mode → build（旧计划的形态）", _m == "build", _m)
check("默认返回单列表（兼容旧调用）", isinstance(PL._parse_plan("{}", 5), list))

print("\n[2] 没给 verify 的调研任务不许被丢掉")
_raw = _plan("research", [dict(_base), dict(_base, id="t2")])
_t = PL._parse_plan(_raw, 5)
check("两个无 verify 的调研任务都保留", len(_t) == 2, str(len(_t)))

print("\n[3] ensure_verify 按角色兜底")
_g = PL.ensure_verify({"role": "explorer", "write_set": ["docs/research/x.md"],
                       "verify_commands": []})
check("explorer：兜底包含 test -s", "test -s" in _g[0], str(_g))
check("explorer：兜底包含标题检查 grep", "grep -Eq" in _g[0], str(_g))
check("explorer：检查的是 markdown 标题",
      "^#{1,3} " in _g[0], str(_g))
_g = PL.ensure_verify({"role": "scribe", "write_set": ["docs/summary.md"],
                       "verify_commands": []})
check("scribe：同样有标题检查", "grep -Eq" in _g[0], str(_g))
_g = PL.ensure_verify({"role": "executor", "write_set": ["a.py"],
                       "verify_commands": []})
check("executor：.py 走语法检查（不是 test -s）",
      "py_compile" in _g[0] and "test -s" not in _g[0], str(_g))
_g = PL.ensure_verify({"role": "explorer", "write_set": ["docs/research/x.md"],
                       "verify_commands": ["grep -q '^## 结论' docs/research/x.md"]})
check("planner 给了内容检查 → 原样用给的", _g == ["grep -q '^## 结论' docs/research/x.md"],
      str(_g))

print("\n[4] check_plan 接受合法 research 角色")
_ok = PL.check_plan([{"id": "t1", "role": "explorer",
                      "write_set": ["docs/research/x.md"],
                      "verify_commands": ["grep -q '^## 结论' docs/research/x.md"]},
                     {"id": "t2", "role": "scribe",
                      "write_set": ["docs/research/summary.md"],
                      "depends_on": ["t1"],
                      "verify_commands": ["grep -q '^## 结论' docs/research/summary.md"]}])
check("合法 research 计划 → 无问题", _ok == {}, str(_ok))
_bad = PL.check_plan([{"id": "t1", "role": "hacker", "write_set": ["a.md"],
                       "verify_commands": ["test -f a.md"]}])
check("未知角色 → 拦住", "t1" in _bad and "未知角色" in _bad["t1"][0], str(_bad))

print("\n[5] 规划提示词里真的有形态规则")
check("MODE_RULES 说明 research 用 explorer",
      "explorer" in PL.MODE_RULES and "research" in PL.MODE_RULES)
check("PLAN_SCHEMA 里有 role 字段", '"role"' in PL.PLAN_SCHEMA)
check("PLAN_SCHEMA 里有 mode 字段", '"mode"' in PL.PLAN_SCHEMA)
check("PLAN_SCHEMA 里有 priority 字段", '"priority"' in PL.PLAN_SCHEMA)
check("PLAN_SCHEMA 说明 priority 不是依赖",
      "不能替代" in PL.PLAN_SCHEMA and "depends_on" in PL.PLAN_SCHEMA)
check("规划提示词拼进了 MODE_RULES",
      "MODE_RULES" in (STACK / "scripts" / "pipeline.py").read_text(encoding="utf-8"))

print("\n[6] planner 的 priority：保留 / 收敛 / 只影响就绪顺序")
_t = PL._parse_plan(_plan("build", [dict(_base, id="t1", priority=9)]), 5)
check("priority 被保留", _t[0]["priority"] == 9, str(_t[0]))
_t = PL._parse_plan(_plan("build", [dict(_base, id="t1")]), 5)
check("缺失 priority → 5", _t[0]["priority"] == 5, str(_t[0]))
_t = PL._parse_plan(_plan("build", [dict(_base, id="t1", priority=99)]), 5)
check("超范围 priority 被夹到 9", _t[0]["priority"] == 9, str(_t[0]))
_t = PL._parse_plan(_plan("build", [dict(_base, id="t1", priority="high")]), 5)
check("非法 priority → 5", _t[0]["priority"] == 5, str(_t[0]))

_order = PL._topo_order([
    dict(_base, id="low", priority=1),
    dict(_base, id="high", priority=9),
    dict(_base, id="mid", priority=5),
])
check("就绪任务按 priority 降序", [t["id"] for t in _order] ==
      ["high", "mid", "low"], str([t["id"] for t in _order]))

_dep = PL._topo_order([
    dict(_base, id="b", priority=9, depends_on=["a"]),
    dict(_base, id="a", priority=0),
])
check("priority 不能越过依赖", [t["id"] for t in _dep] == ["a", "b"],
      str([t["id"] for t in _dep]))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
