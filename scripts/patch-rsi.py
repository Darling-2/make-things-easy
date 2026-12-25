#!/usr/bin/env python3
"""patch-rsi.py — 给 rsi_loop.py 加事件驱动入口（最小改动）

改动只有三处：
  1. tick(force=None) —— 允许跳过时间闸门
  2. 复盘/派活两处的条件加上 force 判断
  3. main() 增加 review / plan 两个一次性模式

原有 loop / once 行为完全不变，定时服务照常可用。
"""
import os
import re
import shutil
from pathlib import Path

P = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
     / ".hermes" / "autonomous" / "rsi_loop.py")
if not P.exists():
    print(f"跳过：找不到 {P}（没装 RSI 模块就不用打这个补丁）")
    raise SystemExit(0)

src = P.read_text(encoding="utf-8")

# 幂等判断必须在备份**之前**。
# 原来先 copy 再判断：install.sh 每次都跑这个脚本，第二次运行时
# `.py.bak-event` 已经被上一次打过补丁的内容覆盖，原始文件永久丢失——
# 想手动回退到一个干净的上游版本就没机会了。
if "def tick(force" in src:
    print("已打过补丁，跳过")
    raise SystemExit(0)

shutil.copy(P, P.with_suffix(".py.bak-event"))

# 1. 函数签名。先断言目标存在，否则替换静默不生效，而下面插入的代码
#    会引用一个未定义的 force → rsi_loop 一跑就 NameError。
assert "def tick() -> dict:" in src, "tick() 签名未找到（上游改过了？），拒绝继续"
src = src.replace("def tick() -> dict:", 'def tick(force: str | None = None) -> dict:', 1)

# 2. 复盘条件
old_review = '    if now - state.get("last_review", 0) >= REVIEW_EVERY_S:'
new_review = ('    if force == "review" or now - state.get("last_review", 0) >= REVIEW_EVERY_S:')
assert old_review in src, "复盘条件未找到"
src = src.replace(old_review, new_review, 1)

# 3. 派活条件
old_plan = '    if now - state.get("last_plan", 0) >= PLAN_EVERY_S:'
new_plan = ('    if force == "plan" or now - state.get("last_plan", 0) >= PLAN_EVERY_S:')
assert old_plan in src, "派活条件未找到"
src = src.replace(old_plan, new_plan, 1)

# 4. main 增加一次性模式
old_main = '''    if mode == "once":
        print(json.dumps(tick(), ensure_ascii=False, indent=2))
        return 0'''
new_main = '''    if mode == "once":
        print(json.dumps(tick(), ensure_ascii=False, indent=2))
        return 0

    # 事件驱动入口：跳过时间闸门，立即做一件事就退出
    if mode in ("review", "plan"):
        print(json.dumps(tick(force=mode), ensure_ascii=False, indent=2))
        return 0'''
assert old_main in src, "main 入口未找到"
src = src.replace(old_main, new_main, 1)

P.write_text(src, encoding="utf-8")

import ast
ast.parse(src)
print("✓ rsi_loop.py 已支持 review / plan 事件入口")
