"""ports —— 系统与外界的**能力边界**。模块只依赖这些，不依赖实现。

四个已抽出的端口，对应四类"副作用"：

    exec     跑一条命令          ← 收口 79 处 subprocess.run
    state    读写持久状态        ← 收口 194 处 json 读写
    event    发一条事件          ← 收口散落的事件文件写入
    clock    取当前时间          ← 让时间相关逻辑可测
    session  会话 id/租约/用量   ← 从 agents 层下沉，收口会话 IO 边界
    gitcmd   宿主 git 硬化入口   ← agent 可写 workspace 的 git 只走这里

还有三个（ledger / queue / sandbox）现在仍由领域模块自己实现，
因为它们的语义还在演进；等语义稳定了再抽成端口，**不要为了对称硬抽**。

用法：
    from agent_stack.ports import gitcmd as GITCMD, state as PSTATE
    r = GITCMD.run(["status"], cwd=repo, timeout=30)
    if not r.ok: ...
    PSTATE.write("conductor.json", {...})

测试/组合根可以替换默认实现：
    from agent_stack.ports import exec as PEXEC
    PEXEC.set_default(FakeExec({...}))
"""
from __future__ import annotations

from . import clock, event, exec, gitcmd, obslog, process, session, state  # noqa: F401
from .clock import ClockPort, FakeClock, SystemClock      # noqa: F401
from .event import EventPort, FileEvent                    # noqa: F401
from .exec import ExecPort, ExecResult, SubprocessExec      # noqa: F401
from .session import (                                     # noqa: F401
    LLMPort,
    ProvidersPort,
    SessionStore,
    as_session_store,
    default_dbs,
    latest_session_id,
    topics_root,
    usage,
)
from .state import JsonState, StatePort                     # noqa: F401

__all__ = [
    "exec", "state", "event", "clock", "session", "process", "gitcmd",
    "ExecPort", "ExecResult", "SubprocessExec",
    "StatePort", "JsonState",
    "EventPort", "FileEvent",
    "ClockPort", "SystemClock", "FakeClock",
    "LLMPort", "ProvidersPort", "SessionStore", "as_session_store",
    "default_dbs", "latest_session_id", "topics_root", "usage",
]
