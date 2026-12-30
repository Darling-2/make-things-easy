#!/usr/bin/env python3
"""探索者召回闸：角色缺席三处泄漏的提示词通电钉（2026-11-13 深检产物）。

2026-11-13 深检实锤：21 个有工作流的 topic 只有 29% 有探索者参与，三道
入口三处泄漏——入口启发式保守（needs_research ≥200 字+≥2 方向词，全史
discovery.required 只触发 1 次）、规划者被「验收必须能失败+不要凑数拆」
合谋压制且零条正向调研指令、检查者的 route_to 纠错回路没通电
（ops/checker.py GATE_SCHEMA 与 roles/checker.md 写了语义，inspect 提示词
漏了，全史触发 1 次）。本文件钉住通电后的三个事实：

  [R1] inspect 提示词内嵌 ROUTE_TO_RULE（可执行与只读两个分支都在），
       且规则里点名的角色集与 ops/checker._ROUTES 逐字一致——两边各改
       各的会静默失配：提示词教了 _ROUTES 没有的角色会被归一成空串。
  [R2] route_to 语义三处同步（本常量 / GATE_SCHEMA / roles/checker.md）——
       这条口径的既有约定是「两处必须一致」，深检发现实为三处，漏一处
       就断一路。
  [R3] planner PLAN_SYS 有正向调研指令（规则 14）：判据、验收范式
       （check_sources.py / grep 关键事实）、depends_on 排序都在——
       只写「调研→explorer」的映射挡不住规则 2/5 的合谋压制。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

if not sys.platform.startswith("linux"):
    print("跳过 test_explorer_recall：需要 fcntl.flock（agents 导入链拉到"
          " store/topic）。真判定在设备上跑。")
    sys.exit(0)

sys.path.insert(0, str(ROOT / "tests"))
from _fixtures import offline_model_config  # noqa: E402

offline_model_config()

from agent_stack.agents import checker as CB            # noqa: E402
from agent_stack.agents import planner as PL            # noqa: E402
from agent_stack.agents.base import AgentTask           # noqa: E402
from agent_stack.ops import checker as GATE             # noqa: E402

PASSED = FAILED = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name}  {detail}")


print("\n[R1] inspect 提示词通电（route_to 语义进判定纪律）")
rule = getattr(CB, "ROUTE_TO_RULE", "")
check("ROUTE_TO_RULE 常量存在", bool(rule), "agents/checker.py 缺常量")
exe = CB.Checker().prompt_body(
    AgentTask(goal="判一份产物", feedback="[review:snapshot] 快照可用"))
ro = CB.Checker().prompt_body(
    AgentTask(goal="判一份产物", feedback="无快照，只读核对"))
check("可执行分支内嵌规则", rule in exe, "prompt_body 未引用 ROUTE_TO_RULE")
check("只读分支内嵌规则", rule in ro, "只读分支漏了路由语义")
check("规则点名 route_to", "route_to" in rule, str(rule[:80]))

# 角色集对齐：提示词教的每个角色必须被 GATE 归一表承认，反之亦然。
# 教了表里没有的 → 归一洗成空串，路由静默失效；表有而提示词没教的
# → 检查者永远想不起来用，等于没配。
taught = set(re.findall(r"explorer|executor|planner|scribe|assembler", rule))
check("规则角色集 == ops/checker._ROUTES",
      taught == set(GATE._ROUTES),
      f"taught={sorted(taught)} routes={sorted(GATE._ROUTES)}")

print("\n[R2] 三处口径同步（inspect 常量 / GATE_SCHEMA / roles/checker.md）")
# route_to 语义行住在 GATE_SCHEMA（GATE_SYS 是判分纪律，不含路由字段）；
# 分段字符串常量 `in` 做的是元素相等不是子串，先拼接再查。
_schema = GATE.GATE_SCHEMA if isinstance(GATE.GATE_SCHEMA, str) \
    else "".join(GATE.GATE_SCHEMA)
check("GATE_SCHEMA 写了 route_to 语义", "route_to" in _schema)
roles_md = (ROOT / "roles" / "checker.md")
check("roles/checker.md 在仓库里", roles_md.is_file(), str(roles_md))
if roles_md.is_file():
    md = roles_md.read_text(encoding="utf-8")
    check("roles/checker.md 写了 route_to", "route_to" in md)
    check("roles/checker.md 点名 explorer", "explorer" in md)

print("\n[R3] planner 正向调研指令（规则 14，抵消规则 2/5 的压制）")
sys_prompt = PL.PLAN_SYS
check("规则 14 在：知识不足先调研", "知识不足先调研" in sys_prompt)
check("给了验收范式 check_sources.py", "check_sources.py" in sys_prompt)
check("给了排序语义 depends_on", "depends_on" in sys_prompt)
check("explorer 可被计划派活", "explorer" in PL.DISPATCHABLE)

print("\n[R4] GATE_SCHEMA 死字段闸（2026-11-13 深检：裁决 dict 经"
      "enforce_verdict→Verdict 收缩，Verdict 没有的键全部被丢——此前九个"
      "字段教给裁判却无人读取）")
_schema_body = GATE.GATE_SCHEMA.replace('{"verdict"', '{\n "verdict"').split("\n", 1)[1]
# 顶层键每行一条、恰好一个前导空格；defects 内嵌键缩进 13 格，不会命中。
top_keys = set(re.findall(r'^ "(\w+)":', _schema_body, re.M))
check("schema 只含有消费者的键",
      top_keys == {"verdict", "route_to", "confidence",
                   "evidence_coverage", "uncertainties", "reasons",
                   "complete", "defects", "suggestions",
                   # 条件字段，均有消费者：rebuttal_rulings 被
                   # quad_rebuttal 消费，prior_defect_status 被
                   # quad_runner_check 跨轮收敛指标消费。
                   "rebuttal_rulings", "prior_defect_status"},
      str(sorted(top_keys)))
check("GATE_HELP 不再教被丢弃的 next_step，改走 suggestions",
      "next_step" not in GATE._GATE_HELP and "suggestions" in GATE._GATE_HELP)
_hp = GATE.gate_prompt("材料", history=["既有工作 X"])
check("history 查重指引改走 reasons", "查重参考" in _hp and "reasons" in _hp)

print("\n[R5] 探索者接棒语义（route_to 闭环最后一段：被指派者知道怎么接）")
_expl = ROOT / "roles" / "explorer.md"
check("roles/explorer.md 在仓库里", _expl.is_file(), str(_expl))
if _expl.is_file():
    _em = _expl.read_text(encoding="utf-8")
    check("explorer.md 讲了 route_to 接棒", "route_to" in _em)
    check("explorer.md 把缺陷清单当调研问题", "调研问题清单" in _em)
    check("explorer.md 仍不越权改码", "不修代码" in _em)

print("\n" + "=" * 52)
print(f"通过 {PASSED} / 失败 {FAILED}")
if FAILED:
    sys.exit(1)
print("test_explorer_recall 通过")
