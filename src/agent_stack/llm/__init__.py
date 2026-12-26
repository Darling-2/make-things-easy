"""兼容壳 —— 实现在 `src/agent_stack/gateways/model/`。

为什么要搬：`llm/` 这个名字只说明"这是模型相关"，说明不了它在架构里的位置。
v3 把系统模块收进 `gateways/`——**模型供应商网关**与 **agent 间通信网关**
是同一层的两个对外通道，放在一起才能一眼看出"系统有几条出口"。

为什么保留这个路径：`ops/checker.py`、`scripts/agent-bridge.py`、
以及一批测试都还写着 `from agent_stack.llm import ...`。

**为什么整模块替换 `sys.modules[__name__]`，而不是只做 `__getattr__` 转发**：

`tests/test-policy.py` 会写 `LLM.chain = lambda ...` / `LLM.chat_capable = ...`
来构造"链上全是同族"的场景。只做 `__getattr__` 时，**读**会转发、
**写**只落在壳模块上，实现模块内部的 `chain(...)` 调用仍然看原来的函数——
于是 C7b 那条断言失败，而失败信息看起来像"跨家族过滤逻辑坏了"。

整模块替换之后，`from agent_stack import llm as LLM` 拿到的就是实现模块，
读写一致，monkeypatch 生效。子模块也一并注册进 `sys.modules`，
`import agent_stack.llm.policy` / `from agent_stack.llm import policy` 照常可用。

**这个目录里只有本文件，没有第二份实现。** 搬迁时如果把 `policy.py` 之类
留在原地（曾经留过），就会出现"两份 48KB 的同名代码，只有一份真的被执行"：
读代码的人会读到不被执行的那一份，`config/frozen.json` 冻的是死文件，
而两边只要有人改一次就开始分叉。锁在 `tests/unit/test_llm_shim.py`。

`python -m agent_stack.llm.catalog` **不可用**（壳把实现注册成
`agent_stack.gateways.model.catalog`，runpy 的加载器按名字找不到文件就报错）。
命令行入口请用真实路径：`python3 -m agent_stack.gateways.model.catalog`。
"""

from __future__ import annotations

import importlib
import sys

from agent_stack.gateways import model as _impl

_SUBMODULES = ("allocator", "catalog", "failure", "gateway", "magpie",
               "policy", "probe", "providers", "rateplan", "router", "supply",
               "usage")

for _n in _SUBMODULES:
    try:
        _m = importlib.import_module(f"agent_stack.gateways.model.{_n}")
        sys.modules[f"{__name__}.{_n}"] = _m
    except Exception:  # noqa: BLE001  # noqa: swallow（某个子模块导不进来不该让整个包不可用）
        pass

# 整模块替换：之后任何 `import agent_stack.llm` 都直接拿到实现。
sys.modules[__name__] = _impl
