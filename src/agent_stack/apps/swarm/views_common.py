"""swarm 视图共享导入与时间解析（自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import heapq
import json
import os
import stat as _stat
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
from datetime import datetime
from pathlib import Path

from agent_stack.store.topic import TopicStore
from agent_stack.apps.swarm.doctor_shared import _TRUTHY
from agent_stack.apps.swarm.guardrail_ledger import (
    _guardrail_build_ledger, _guardrail_new_acc, _guardrail_scan_topic)

ORCA_QUERY_ENV = "AGENT_STACK_ORCA_CONSOLE_QUERY"
# _TRUTHY 单一事实源在 doctor_shared（同包共享常量），此处 re-export。


def _parse_ts(text: str) -> datetime | None:
    try:
        return datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):  # noqa: swallow（坏时间戳=算不出等待，写 null 不猜）
        return None
