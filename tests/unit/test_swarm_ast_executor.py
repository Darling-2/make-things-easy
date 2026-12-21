#!/usr/bin/env python3
"""AST 白名单执行器（runtime/ast_executor.py，vendoring 自 smolagents）契约测试。

钉住三件事：
  1. 默认关：不显式 acknowledge_not_a_sandbox=True 就拒绝构造
     （它不是安全边界，误接线必须当场炸而不是静默裸跑）。
  2. 白名单放行面：算术/推导式/授权模块/状态跨轮保留/print 捕获。
  3. 拒绝面（负向）：未授权 import、open/eval/__import__、dunder
     逃逸——这些若被放行，说明 vendoring 改坏了上游检查。
超时与操作数上限是上游自带闸，一并钉住。
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_stack.runtime.ast_executor import (  # noqa: E402
    AstExecutor,
    InterpreterError,
    LocalPythonExecutor,
)

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
    else:
        _bad.append(f"{name}: {detail}")
    return bool(cond)


def make(**kw) -> LocalPythonExecutor:
    ex = LocalPythonExecutor([], acknowledge_not_a_sandbox=True, **kw)
    ex.send_tools({})
    return ex


def rejected(ex, code: str) -> bool:
    try:
        ex(code)
    except InterpreterError:
        return True
    except Exception:  # noqa: swallow（任何异常都算拒绝，但下面单独查类型）
        return False
    return False


# --- 1. 默认关闸 ---
try:
    LocalPythonExecutor([])
    check("默认拒绝构造", False, "未传 acknowledge 却构造成功")
except InterpreterError:
    check("默认拒绝构造", True)
check("AstExecutor 别名同类", AstExecutor is LocalPythonExecutor)

# --- 2. 放行面 ---
ex = make()
check("算术与赋值", ex("x = 1 + 2\nx * 3").output == 9)
check("状态跨轮保留", ex("x + 1").output == 4)
check("授权模块 import", ex("import math\nmath.sqrt(16)").output == 4.0)
check("推导式", ex("[i * i for i in range(4)]").output == [0, 1, 4, 9])
out = ex('print("hi")\n42')
check("print 捕获进 logs", out.output == 42 and "hi" in out.logs, repr(out))
check("函数定义与调用",
      ex("def f(a):\n    return a + 1\nf(41)").output == 42)
check("send_variables 注入", (ex.send_variables({"y": 7}),
                              ex("y * 6").output == 42)[1])

# --- 3. 拒绝面（负向）---
for code in (
    "import os",
    "import subprocess",
    "import sys",
    'open("/etc/passwd")',
    'eval("1+1")',
    'exec("x=1")',
    '__import__("os")',
    "().__class__.__bases__",
    "x.__class__",
    "().__class__.__subclasses__()",
):
    check(f"拒绝 {code!r}", rejected(ex, code))

# 授权 import 显式追加才放行（证明白名单是配置不是摆设）
ex2 = LocalPythonExecutor(["json"], acknowledge_not_a_sandbox=True)
ex2.send_tools({})
check("显式授权 import 放行",
      ex2('import json\njson.dumps({"a": 1})').output == '{"a": 1}')
check("未授权仍拒绝", rejected(ex2, "import os"))

# --- 4. 资源闸 ---
ex3 = make(timeout_seconds=1)
try:
    ex3("while True:\n    pass")
    check("死循环被闸住", False, "while True 未被超时/迭代上限拦下")
except Exception:
    check("死循环被闸住", True)

print(f"通过 {_ok} / 失败 {len(_bad)}")
for b in _bad:
    print("FAIL", b)
sys.exit(1 if _bad else 0)
