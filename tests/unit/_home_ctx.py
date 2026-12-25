"""共享测试夹具：fresh tempfile HOME + TEST 闸 + FakeClock。

原 test_unit_runner.home_ctx 抽出（legacy 引擎删除后夹具独立保留，
供 budget/cancel 等核心测试复用）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (ROOT / "src", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY"):
    os.environ[_k] = "0"

from _fixtures import FakeClock, offline_model_config  # noqa: E402,F401

_ENV_KEYS = ("HOME", "USERPROFILE", "AGENT_STACK_HOME", "AGENT_STACK_ROOT",
             "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
             "AGENT_STACK_QUEUE", "AGENT_STACK_HANDOFF_DIR",
             "AGENT_STACK_PROFILE", "AGENT_STACK_TEST",
             "AGENT_STACK_WORKTREES")


@contextmanager
def home_ctx():
    """fresh tempfile HOME + TEST 闸 + FakeClock + 隔离 worktrees 根。"""
    from agent_stack import wiring
    home = Path(tempfile.mkdtemp(prefix="ur-home-"))
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["HOME"] = str(home)
    os.environ["USERPROFILE"] = str(home)  # Windows Path.home() 认它不认 HOME
    os.environ["AGENT_STACK_HOME"] = str(home)
    os.environ["AGENT_STACK_ROOT"] = str(home / "agent-stack")
    os.environ["AGENT_STACK_TOPICS"] = str(home / "topics")
    os.environ["AGENT_STACK_LIFE_DIR"] = str(home / "life")
    q = home / ".hermes" / "autonomous" / "message_queue"
    os.environ["AGENT_STACK_QUEUE"] = str(q)
    os.environ["AGENT_STACK_HANDOFF_DIR"] = str(home / "life" / "handoffs")
    os.environ["AGENT_STACK_PROFILE"] = "test"
    os.environ["AGENT_STACK_TEST"] = "1"
    os.environ["AGENT_STACK_WORKTREES"] = str(home / "worktrees")
    for d in (home / "topics", q, home / "life" / "handoffs"):
        d.mkdir(parents=True, exist_ok=True)
    clock = FakeClock()
    wiring.install("test", home=home, clock_port=clock)
    from agent_stack.core import execution as EXEC
    _prev_exec_cache = EXEC._CACHE
    EXEC._CACHE = {"engine": "hermes", "sandbox": "off",
                   "session_id_regex": ""}
    try:
        yield home
    finally:
        EXEC._CACHE = _prev_exec_cache
        from agent_stack.agents import session as SESS
        SESS.set_runner(None)
        SESS.set_llm(None)
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        wiring.install("prod")
        shutil.rmtree(home, ignore_errors=True)
