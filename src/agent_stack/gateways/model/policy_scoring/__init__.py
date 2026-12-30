"""policy_scoring —— 打分阶段的包门面（实现在 ``scoring.py``）。

与 model 包同法：467 行真实现原先写在本 ``__init__`` 里，policy 顶层
import 本包、本包又 ``from .. import usage`` 回到 model 包初始化，
是 model 顶层 SCC 的一员。实现迁 ``scoring.py`` 后本包只再导出，
既有 ``from .policy_scoring import …`` 与
``_POLICY_SCORING._bind_policy_module(…)`` 路径/对象身份不变；
``KIND_RANK_FILE`` 仍经模块 ``__getattr__`` 延迟求值（委托 scoring），
对实现名字的写入同步进 scoring（patch 面与搬迁前一致）。
"""

from __future__ import annotations

import sys as _sys
import types as _types

import agent_stack.gateways.model.policy_scoring.scoring as _scoring
from agent_stack.gateways.model.policy_scoring.scoring import (  # noqa: F401
    EXPECTED_ROUNDS,
    MID_BAND,
    MIN_RELI_SAMPLES,
    RELI_OK_FLOOR,
    RELI_PENALTY_PER_01,
    ROUNDS_BY_DIFFICULTY,
    SUSTAIN_PEN,
    SUSTAIN_TOK_PER_ROUND,
    _bind_policy_module,
    _by_economy,
    _by_kind_rank,
    _by_latency,
    _by_pool_group,
    _by_reliability,
    _by_tier_preference,
    _daily_calls,
    _group_positions,
    _insufficient,
    _kind_rank_file,
    _platform_scope_penalty,
    _policy,
    _policy_entries,
    _rank_keyed,
    _sustain_penalty,
    usage,
)

__all__ = [
    "EXPECTED_ROUNDS", "MID_BAND", "MIN_RELI_SAMPLES", "RELI_OK_FLOOR",
    "RELI_PENALTY_PER_01", "ROUNDS_BY_DIFFICULTY", "SUSTAIN_PEN",
    "SUSTAIN_TOK_PER_ROUND",
]


class _ScoringFacade(_types.ModuleType):
    """门面写传播 + 延迟名字委托（如 KIND_RANK_FILE 的调用时求值）。"""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name in _scoring.__dict__:
            _scoring.__dict__[name] = value

    def __delattr__(self, name):
        super().__delattr__(name)
        _scoring.__dict__.pop(name, None)

    def __getattr__(self, name):
        return getattr(_scoring, name)


_sys.modules[__name__].__class__ = _ScoringFacade
