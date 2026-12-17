"""兼容壳 —— 实现在 `src/agent_stack/runtime/liveness.py`。

为什么整模块替换而不是 `__getattr__` 转发：`tests/test-liveness.py` 会写
`LIVE.HOME = tmp` 把判活指向临时目录。只做转发时，**读**会转发、
**写**只落在壳上，实现仍看原来的 HOME——6 条判死断言全红，
而失败信息看起来像"判活逻辑坏了"。
"""

import sys

import _shell

sys.modules[__name__] = _shell.load("agent_stack.runtime.liveness",
                                    "_agent_stack_liveness")
