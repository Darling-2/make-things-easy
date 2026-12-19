#!/usr/bin/env python3
"""计划检查的角色口径：调研型任务的验证兜底与未知角色拦截。

经典 pipeline 的 `_parse_plan`/规划提示词（MODE_RULES/PLAN_SCHEMA）已随
pipeline 删除；这里保留仍在现役路径上的 `flow/plan_check` 行为：
  1. **没有 verify 的调研任务**由 `ensure_verify` 生成
     "报告存在 + 至少一个标题"的兜底检查；
  2. `check_plan` 接受合法角色，未知角色会被拦下；
  3. `topo_order` 就绪顺序按 priority 降序，但不能越过依赖。
"""
from __future__ import annotations

import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.flow import plan_check as PL  # noqa: E402  实现源（原 pipeline 转发）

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



print("\n[1] ensure_verify 按角色兜底")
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

print("\n[2] check_plan 接受合法 research 角色")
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

print("\n[3] priority 只影响就绪顺序（topo_order）")
_base = {"goal": "调研", "write_set": ["docs/research/x.md"],
         "verify_commands": ["test -f docs/research/x.md"]}
_order = PL.topo_order([
    dict(_base, id="low", priority=1),
    dict(_base, id="high", priority=9),
    dict(_base, id="mid", priority=5),
])
check("就绪任务按 priority 降序", [t["id"] for t in _order] ==
      ["high", "mid", "low"], str([t["id"] for t in _order]))

_dep = PL.topo_order([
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
