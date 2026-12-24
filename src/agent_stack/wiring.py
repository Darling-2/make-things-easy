"""wiring —— 组合根：**唯一**知道"用哪个实现"的地方。

为什么需要它
------------
端口层让模块只依赖 `Protocol`，但总得有人决定"生产环境用 SubprocessExec，
测试用 FakeExec"。这个决定如果散在各处（每个脚本自己 set_default），
就又回到"改一处漏一处"。

这里只做两件事：
  1. `build(profile)` —— 按环境组装一套依赖，返回 `Deps`
  2. `install(profile)` —— 把整套依赖装到各端口的默认位（进程启动时调一次）

约定
----
- **领域模块不许 import 这个文件**。它只在进程入口（conductor / supervisor /
  命令行工具）调用，调用完就没人再提它。
- 加新端口时只改这里，不改调用方——这正是它存在的意义。

用法
----
    # scripts/conductor.py 的 main() 开头
    from agent_stack import wiring
    wiring.install()

    # 测试里
    wiring.install(profile="test", state_root=tmp, exec_port=FakeExec())
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .ports import clock as PCLOCK
from .ports import event as PEVENT
from .ports import exec as PEXEC
from .ports import state as PSTATE
from .runtime.paths import home as _paths_home


@dataclass
class Deps:
    """一套可替换的依赖。字段名与端口模块一一对应。"""

    exec: PEXEC.ExecPort
    state: PSTATE.StatePort
    event: PEVENT.EventPort
    clock: PCLOCK.ClockPort
    home: Path = field(default_factory=_paths_home)

    def describe(self) -> dict:
        return {
            "exec": type(self.exec).__name__,
            "state": type(self.state).__name__,
            "event": type(self.event).__name__,
            "clock": type(self.clock).__name__,
            "home": str(self.home),
        }


def build(profile: str = "", *, home: Path | None = None,
          exec_port=None, state_port=None, event_port=None,
          clock_port=None) -> Deps:
    """按 profile 组装依赖。显式传入的端口优先（测试注入用）。"""
    profile = profile or os.environ.get("AGENT_STACK_PROFILE", "prod")
    h = Path(home) if home else _paths_home()
    life = h / "life"

    return Deps(
        exec=exec_port or PEXEC.SubprocessExec(
            default_timeout=120 if profile == "prod" else 10),
        state=state_port or PSTATE.JsonState(life),
        event=event_port or PEVENT.FileEvent(life / "events"),
        clock=clock_port or (PCLOCK.SystemClock() if profile == "prod"
                             else PCLOCK.FakeClock()),
        home=h,
    )


def install(profile: str = "", **kw) -> Deps:
    """把依赖装到各端口的默认位。进程启动时调一次。"""
    deps = build(profile, **kw)
    PEXEC.set_default(deps.exec)
    PSTATE.set_default(deps.state)
    PEVENT.set_default(deps.event)
    PCLOCK.set_default(deps.clock)
    return deps


def main() -> int:
    """`python3 -m agent_stack.wiring` —— 打印当前生效的实现（排障用）。"""
    import json
    print(json.dumps(build().describe(), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
