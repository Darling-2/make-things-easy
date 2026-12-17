#!/usr/bin/env python3
"""角色能力注册表：所有角色同一套工具，未知角色也不降级。

用户 2026-11-02：「所有 agent 都能调用工具并修改文件，不限制能力」。
这条测试只断言**注册表本身**（纯标准库、不起会话、不调模型），
所以 Windows 上也能跑。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "src"))

from agent_stack.core import capabilities as CAP  # noqa: E402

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


print("\n[1] 所有角色都有同一套完整工具集")
for _role in sorted(CAP.PIPELINE_ROLES | CAP.LIFE_ROLES):
    _ts = CAP.role_toolsets(_role)
    check(f"{_role}：toolset 非空", bool(_ts.strip()), repr(_ts))

_expected = {"terminal", "file", "skills", "web", "search", "memory", "todo",
             "vision", "code_execution", "session_search", "delegation"}
_base = set(CAP.role_toolsets("executor").split(","))
check("executor 拿到全量工具", _expected <= _base, str(sorted(_base)))
for _role in sorted(CAP.PIPELINE_ROLES | CAP.LIFE_ROLES):
    check(f"{_role} 与 executor 完全同一套",
          set(CAP.role_toolsets(_role).split(",")) == _base,
          CAP.role_toolsets(_role))

print("\n[1b] 管理者是只读复核：不给能改系统的工具")
_mgr = set(CAP.role_toolsets("manager").split(","))
check("manager 工具集 = REVIEW_TOOLSETS",
      _mgr == set(CAP.REVIEW_TOOLSETS.split(",")), str(sorted(_mgr)))
for _t in ("terminal", "code_execution", "delegation"):
    check(f"manager 没有 {_t}", _t not in _mgr)
for _t in ("memory", "vision", "session_search"):
    check(f"manager 不带 {_t}（一次性会话，别撑大系统提示）", _t not in _mgr)
check("manager 仍能读文件/查网页", {"file", "web", "search"} <= _mgr)

print("\n[2] 角色提示词文件存在（propose/audit/implement 内联，登记为 None）")
for _role in ("planner", "executor", "explorer", "checker", "scribe", "manager"):
    _txt = CAP.role_prompt(_role, STACK)
    check(f"{_role}.md 存在且非空", bool(_txt.strip()), CAP.ROLE_PROMPTS.get(_role))
for _role in ("propose", "audit", "implement"):
    check(f"{_role} 登记为内联（不读 md）", CAP.ROLE_PROMPTS.get(_role) is None)
check("未知角色取提示词返回空串（不抛异常）",
      CAP.role_prompt("no-such-role", STACK) == "")

print("\n[3] 环境变量覆盖生效（运行时读，不是 import 时读）")
_old = os.environ.get(CAP.ENV_OVERRIDE)
try:
    os.environ[CAP.ENV_OVERRIDE] = "terminal,file"
    check("覆盖值原样返回", CAP.role_toolsets("executor") == "terminal,file",
          CAP.role_toolsets("executor"))
    check("覆盖对所有角色生效（包括未知角色）",
          CAP.role_toolsets("whoever") == "terminal,file")
finally:
    if _old is None:
        os.environ.pop(CAP.ENV_OVERRIDE, None)
    else:
        os.environ[CAP.ENV_OVERRIDE] = _old

print("\n[4] 未知角色不降级")
check("未知角色 = 全量", CAP.role_toolsets("no-such-role") == CAP.FULL_TOOLSETS,
      CAP.role_toolsets("no-such-role"))
check("任务角色都能派子 agent", all(CAP.can_delegate(r) for r in
                              CAP.PIPELINE_ROLES | CAP.LIFE_ROLES))
check("管理者不能派子 agent（没有 delegation 工具）",
      not CAP.can_delegate("manager"))

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
