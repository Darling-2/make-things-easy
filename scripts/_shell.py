"""兼容壳的公共加载器。**不是实现，只是让壳保持薄。**

为什么需要它
------------
`tests/test-architecture.py` A3 要求 `scripts/sandbox.py` / `priv.py` /
`msgtypes.py` 各 < 40 行（"兼容壳必须薄"）。而每个壳都需要同一段
"补 src/ + 双路径加载"的引导代码——复制三份会立刻把行数顶穿，
而且三份必然分叉。

放在这里之后，每个壳只剩三五行：导入 + 取名字。

两条加载路径为什么都要
----------------------
  · 正常情况走包导入，全系统一份实例；
  · 有些测试（`test-gen-profile_for.py`）为隔离 `agent-bridge`，会把
    `sys.modules["agent_stack"]` 换成 MagicMock。那时包导入抛
    "'agent_stack' is not a package"，但测试本身是合理的。壳的实现模块
    只依赖标准库，按文件路径独立加载完全成立——所以退回去，而不是让测试红。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
# ⚠ 先移除再置顶（与 lint.py 同一教训）：.pth 已把主仓 src 追加在 sys.path
# 末尾时，"已在就跳过"的守卫会放弃置顶，主仓排在 worktree editable 之后
# 被劫持（2026-11-16 实锤：全系统 due 任务崩 10h+）。
if str(SRC) in sys.path:
    sys.path.remove(str(SRC))
sys.path.insert(0, str(SRC))


def load(rel: str, name: str):
    """按 `agent_stack.xxx.yyy` 加载模块；包不可用时按文件路径独立加载。"""
    try:
        pkg, _, attr = rel.rpartition(".")
        return getattr(__import__(pkg, fromlist=[attr]), attr)
    except Exception:  # noqa: BLE001
        # **路径必须带 `.py`**：`spec_from_file_location` 拿到一个不存在的
        # 路径时**不抛异常**，返回的 spec 是 None，下一步 `module_from_spec`
        # 才报 `'NoneType' object has no attribute 'loader'`——
        # 那个错误完全不提"文件不存在"，排查时容易往错误的方向找。
        path = SRC / (rel.replace(".", "/") + ".py")
        if not path.is_file():
            raise ImportError(f"兼容壳找不到实现：{path}") from None
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
