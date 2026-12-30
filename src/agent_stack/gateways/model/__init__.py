"""gateways.model —— 模型中间件的**唯一门面**（实现在 ``service.py``）。

为什么实现不在 ``__init__`` 里
------------------------------
原先 646 行真实现（pick/chain/complete/chat_as…）就写在本文件，且顶层
import allocator/gateway/policy/providers/router/usage；子模块又
``from . import …`` 回头依赖包初始化——顶层 import 图形成全仓唯一的
真循环 SCC（5 模块：model/gateway/policy/policy_scoring/router；
全口径含函数内延迟导入 11 模块）。实现迁到 ``service.py``、包内子模块
改直达子模块导入（``import …model.usage as usage``，同一模块对象）后，
包只做再导出，顶层与全口径 SCC 均消除。

兼容契约（调用方零改动）
------------------------
* ``from agent_stack.gateways.model import X`` / ``model.X`` 名字与对象
  身份不变（同一函数对象再导出，含 ``_candidates``/``_is_down``/``_gw``
  等既有私有面）。
* **写传播**：测试会写 ``LLM.chain = lambda …`` / ``LLM.chat_capable = …``
  并指望包内部 ``_candidates`` 看到替换（见 ``llm/__init__`` 整模块替换
  说明）。实现搬走后若只再导出，写只落在门面上、service 内部仍看旧
  函数——所以门面模块的 ``__setattr__`` 把对实现名字的写入同步到
  ``service`` 模块字典，读/写/恢复三者一致。
* 门面上没有的名字经 ``__getattr__`` 委托 service（实现新增名字自动可见）。
"""

from __future__ import annotations

import sys as _sys
import types as _types

import agent_stack.gateways.model.service as _service
from agent_stack.gateways.model.service import (  # noqa: F401  再导出即接口
    ERR,
    Gateway,
    acquire,
    api_pressure,
    catalog_rows,
    chain,
    chat_as,
    chat_capable,
    complete,
    complete_json,
    discover_models,
    family,
    health,
    health_apply,
    health_of,
    holders,
    lease,
    model_inventory,
    parse_json,
    pick,
    policy,
    policy_snapshot,
    providers,
    providers_summary,
    reap,
    refresh_health,
    register_models,
    release,
    release_agent,
    release_lease,
    renew,
    report_failure,
    report_ok,
    review,
    save_inventory,
    select,
    status,
    tier,
    token_mark,
    tokens_since,
    tokens_since_mark,
    usage_report,
    # 既有私有面（测试直达，保持同一对象）
    _candidates,
    _chat_with_budget,
    _fail_unless_truncated,
    _gw,
    _is_down,
    _json_attempt_one,
    _looks_truncated_json,
    _rt,
    _TB,
    _wait_if_all_cooling,
    allocator,
    bounded,
    current,
    usage,
)

__all__ = list(_service.__all__)

# api_pressure reader 注册：service 顶层已注册一次，这里在门面再注册一遍
# 是为了 importlib.reload(model) —— reload 只重跑门面、不重跑 service，
# 若不在此注册，reload 后 reader 会停留在被清掉的 None（test_api_pressure
# 的 test_model_layer_registers_reader 钉的就是这条）。
from agent_stack.runtime import capacity as _capacity

_capacity.set_api_pressure_reader(api_pressure)


class _ModelFacade(_types.ModuleType):
    """门面写传播：对实现名字的赋值同步进 service，内部调用看得到 patch。"""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name in _service.__dict__:
            _service.__dict__[name] = value

    def __delattr__(self, name):
        super().__delattr__(name)
        _service.__dict__.pop(name, None)

    def __getattr__(self, name):
        return getattr(_service, name)


_sys.modules[__name__].__class__ = _ModelFacade
