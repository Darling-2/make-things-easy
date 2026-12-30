"""swarm 视图共享导入与时间解析（自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import json
import os
from datetime import datetime  # noqa: F401  (re-export for views_activity)
from pathlib import Path

from agent_stack.contracts.values import parse_naive_second_datetime as _parse_ts  # noqa: F401
from agent_stack.store.topic import TopicStore
from agent_stack.apps.swarm.doctor_shared import _TRUTHY
from agent_stack.apps.swarm.guardrail_ledger import (
    _guardrail_build_ledger, _guardrail_new_acc, _guardrail_scan_topic)

ORCA_QUERY_ENV = "AGENT_STACK_ORCA_CONSOLE_QUERY"
# _TRUTHY 单一事实源在 doctor_shared（同包共享常量），此处 re-export。
