#!/usr/bin/env python3
"""agent-stack — 跨平台原生 Python 启动器（Windows / macOS / Linux）。

为什么有这个文件
----------------
POSIX 入口 ``bin/agent-stack`` 是一个 2000+ 行的 bash 脚本（选 Python、注入
``PYTHONPATH``、分发子命令、服务状态、配置体检等）。Windows 原生 ``cmd.exe``
/PowerShell 跑不了它；Git Bash 可用但不是所有 Windows 用户都装了。

本文件只做**跨平台可移植的那一层**，不重写业务逻辑：

* 解析仓库根（``AGENT_STACK_ROOT`` 优先，否则取本文件上级目录）；
* 注入 ``PYTHONPATH=<root>/src``、``AGENT_STACK_PYSRC``、``AGENT_STACK_ROOT``，
  保留调用方已设置的 ``AGENT_STACK_HOME``；
* 选择 Python >= 3.10（当前解释器过旧时按 ``AGENT_STACK_PYTHON`` /
  ``py -3.x`` / ``python3.x`` 顺序重新 exec）；
* 把核心子命令**原样委托**给现有 Python 入口（``scripts/flow.py``、
  ``scripts/<cmd>.py``、``python -m agent_stack.apps.*``），退出码透传。

与 POSIX 入口的差异（诚实边界）
------------------------------
``doctor`` 的完整配置/profile 体检、``install``、服务/循环/急停等大量子命令
由 bash 函数与 systemd/launchd 驱动，尚未全部移植到 Windows 原生。这些命令
在本启动器上会明确报错并建议使用 Git Bash/WSL，**不会假装成功**。
已移植的核心：``--help``、``flow`` 全家（``submit/brief/result/status/delivery``
等）、``setup``、``config``、第一批共享轻量命令
（``version/tasks/keys/unit/tools/inbox/agents/task``），以及任何存在对应
``scripts/<name>.py`` 的脚本入口（``skills/search/memory/topic/autonomy/arch/...``）。

源码运行：``python bin/agent-stack.py <cmd>``（或经 ``agent-stack.cmd`` /
``agent-stack.ps1``）。pip 安装形态：见文件末尾与 docs/ENTRYPOINTS.md——
wheel 不打包 ``scripts/`` 与 ``bin/``，打包后可用的是
``agent-stack-bootstrap`` 与 ``python -m agent_stack.apps.*``。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

MIN_PY = (3, 10)
EXIT_PYTHON_MISSING = 127
EXIT_UNKNOWN_COMMAND = 1

# flow.py 自带 argparse 子命令（scripts/flow.py::main）。
FLOW_COMMANDS = {
    "run", "submit", "result", "brief", "retry", "intervene", "reorder",
    "quad-pause", "quad-resume", "quad-escalations", "quad-escalation-resolve",
    "interventions", "status", "topics", "workstreams", "delivery",
    "deliveries", "handoff", "outbox", "strategy", "phases", "tree",
    "cancel-subtree", "setup", "cockpit", "watch", "pause", "resume",
    "steer", "ask", "amend", "accept", "reject",
}

# 顶层简写 → flow.py 默认子命令（与 bin/agent-stack 的 case 一致）。
FLOW_ALIASES = {
    "flow": "run",
    "stack": "status",
}

# 子命令名与 scripts/ 下脚本文件名不一致时的映射（POSIX 入口同样映射）。
SCRIPT_ALIASES = {
    "arch": "arch-map.py",
    "entrypoint-check": "entrypoint-check.py",
    "selftest": "selftest.py",
    "test": "selftest.py",
    "platform": "messaging-platform.py",
    "bench": "quad-bench.py",
    "mcp": "mcp-tools.py",
}

# 经 python -m 调用的模块入口。
MODULE_COMMANDS = {
    "config": "agent_stack.apps.config_cli",
}

# 第一批与 POSIX bash 共享 src/agent_stack/apps/stack_cli.py 的轻量命令。
STACK_CLI_COMMANDS = {
    "version", "tasks", "keys", "unit", "tools", "inbox", "agents", "task",
}

HELP_TEXT = """
agent-stack — 多智能体系统（跨平台 Python 启动器）

  常用（只读 / 交任务，委托 scripts/flow.py）：
    status                 系统总览
    submit "目标"          提交新目标
    brief <topic>          任务书：系统如何理解目标与验收标准
    result <topic>         交付结果卡（产物/验证/评分卡/限制）
    flow [run|status|topics|delivery|handoff|phases ...]
    delivery [topic|--all] 交付物集中
    setup                  首次上手快速体检（便携版；完整 doctor 见下）

  已共享 Python 实现的轻量命令（POSIX bash 与本入口输出/退出码一致）：
    version                打印版本
    tasks                  任务与 Unit 账本概览
    keys [list|test|login] 密钥配置状态（只报有无）
    unit                   unit.* 面板语义自检
    tools                  人工工具清单
    inbox <agent>           查看消息收件箱
    agents                 消息队列视角与本机能力发现
    task "<目标>"          submit 的兼容别名

  脚本入口（存在对应 scripts/<name>.py 时直接转发）：
    skills / search / memory / topic / autonomy / due / arch / lint /
    entrypoint-check / manager / ...

  其他：
    config validate|show   配置校验/生效配置（python -m agent_stack.apps.config_cli）
    --help                 本帮助

  仍主要由 POSIX bash、scripts/ 或平台服务后端承载的命令包括 doctor、
  install、loop/halt/resume、supervisor、tiers、dash/console open、
  platform、needs-human 等；Windows 原生 cmd/PowerShell 尚未迁移的命令
  会明确报错并建议使用 Git Bash/WSL，不会假装成功。
  Windows 原生入口与 POSIX 入口共享同一套 Python 业务模块，不会因 shell
  不同而改变已迁移命令或 flow/result/brief 的结果。
"""


def _root() -> Path:
    """仓库根：AGENT_STACK_ROOT 优先，否则为 bin/ 的上级。"""
    env_root = os.environ.get("AGENT_STACK_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):  # noqa: swallow（个别流不支持重设编码，保持系统默认即可，不影响子进程输出透传）
                pass


def _python_candidates() -> list[list[str]]:
    """返回候选解释器前缀（含可选的版本参数），按优先级排列。"""
    if os.name == "nt":
        # Windows 官方安装器提供 py.exe；py -3.x 选指定版本。
        prefixes = [["py", f"-{MIN_PY[0]}.{v}"] for v in (14, 13, 12, 11, 10)]
        prefixes += [["python"], ["python3"]]
    else:
        prefixes = [[f"python3.{v}"] for v in (14, 13, 12, 11, 10)]
        prefixes += [["python3"], ["python"]]
    return prefixes


def _pick_python() -> list[str] | None:
    """返回满足 >=3.10 的解释器 argv 前缀；当前解释器合格时直接用它。"""
    if sys.version_info >= MIN_PY:
        return [sys.executable]
    for prefix in _python_candidates():
        exe = shutil.which(prefix[0])
        if not exe:
            continue
        probe = subprocess.run(
            [exe, *prefix[1:], "-c",
             "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)"],
            capture_output=True, timeout=10)
        if probe.returncode == 0:
            return [exe, *prefix[1:]]
    return None


def _maybe_reexec() -> None:
    """当前解释器过旧时，用找到的合格解释器重新执行本脚本。"""
    if sys.version_info >= MIN_PY:
        return
    prefix = _pick_python()
    if prefix is None:
        sys.stderr.write(
            "agent-stack: 需要 Python >=3.10。\n"
            "  可用 AGENT_STACK_PYTHON=/path/to/python 指定，"
            "或安装/启用 Python 3.10+（Windows 可装 py 启动器）。\n")
        raise SystemExit(EXIT_PYTHON_MISSING)
    env = dict(os.environ)
    rc = subprocess.run([*prefix, str(Path(__file__).resolve()), *sys.argv[1:]],
                        env=env).returncode
    raise SystemExit(rc)


def _prepare_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    src = str(root / "src")
    old = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src + (os.pathsep + old if old else "")
    env["AGENT_STACK_PYSRC"] = src
    env["AGENT_STACK_ROOT"] = str(root)
    # 注意：不覆盖调用方设置的 AGENT_STACK_HOME（运行数据根）。
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def _run(prefix: list[str], argv: list[str], root: Path,
         env: dict[str, str]) -> int:
    """以 list argv 启动子进程（不经 shell，路径含空格也安全），透传退出码。"""
    try:
        completed = subprocess.run([*prefix, *argv], cwd=str(root), env=env)
    except OSError as exc:
        sys.stderr.write(f"agent-stack: 无法启动 {argv[0] if argv else '?'}: {exc}\n")
        return EXIT_UNKNOWN_COMMAND
    return completed.returncode


def _script_path(root: Path, cmd: str) -> Path | None:
    name = SCRIPT_ALIASES.get(cmd, f"{cmd}.py")
    path = root / "scripts" / name
    return path if path.is_file() else None


def _unsupported(cmd: str, root: Path) -> int:
    sys.stderr.write(
        f"agent-stack: '{cmd}' 由 POSIX bash 入口/系统服务承载，"
        "Windows 原生 launcher 尚未移植。\n"
        "  请在 Git Bash 或 WSL 中运行 `bin/agent-stack "
        f"{cmd}`，或使用已移植的核心命令（status/brief/result/flow/setup）。\n")
    return EXIT_UNKNOWN_COMMAND


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    _maybe_reexec()

    args = list(sys.argv[1:] if argv is None else argv)
    root = _root()
    env = _prepare_env(root)
    prefix = _pick_python()
    if prefix is None:
        sys.stderr.write("agent-stack: 需要 Python >=3.10。\n")
        return EXIT_PYTHON_MISSING

    if not args or args[0] in ("-h", "--help", "help"):
        print(HELP_TEXT)
        return 0

    cmd, rest = args[0], args[1:]

    # 第一批 POSIX/Python 共享轻量命令。
    if cmd in STACK_CLI_COMMANDS:
        return _run(
            prefix,
            ["-m", "agent_stack.apps.stack_cli", cmd, *rest],
            root,
            env,
        )

    # doctor：完整配置体检是 bash 函数（S3/配置段），Windows 原生先委托
    # 可移植的 setup 体检；--quick 仅用于 POSIX 兼容（被消费，不向下传）。
    if cmd == "doctor":
        rest = [a for a in rest if a != "--quick"]
        flow = root / "scripts" / "flow.py"
        if not flow.is_file():
            return _unsupported("doctor", root)
        sys.stderr.write(
            "agent-stack: Windows 原生入口运行可移植体检 `flow setup`；"
            "完整 POSIX 配置/profile doctor 请用 Git Bash/WSL。\n")
        return _run(prefix, [str(flow), "setup", *rest], root, env)

    # flow 全家（含 flow/stack 别名与直接子命令）。
    if cmd in FLOW_COMMANDS or cmd in FLOW_ALIASES:
        flow = root / "scripts" / "flow.py"
        if not flow.is_file():
            sys.stderr.write(
                "agent-stack: 当前为 pip 安装形态，scripts/flow.py 未随 wheel 分发。\n"
                "  流程/Topic CLI 请在源码检出中运行，或使用 "
                "`agent-stack-bootstrap` 与 `python -m agent_stack.apps.*`。\n")
            return EXIT_UNKNOWN_COMMAND
        if cmd in FLOW_ALIASES:
            # 无参数时补默认子命令（flow→run、stack→status）；有参数原样透传，
            # 与 POSIX 的 "${@:-run}" / "${@:-status}" 一致。
            sub_args = rest if rest else [FLOW_ALIASES[cmd]]
        else:
            sub_args = [cmd, *rest]
        return _run(prefix, [str(flow), *sub_args], root, env)

    # python -m 模块入口。
    if cmd in MODULE_COMMANDS:
        module = MODULE_COMMANDS[cmd]
        return _run(prefix, ["-m", module, *rest], root, env)

    # 通用脚本转发（skills/search/memory/topic/autonomy/...）。
    script = _script_path(root, cmd)
    if script is not None:
        return _run(prefix, [str(script), *rest], root, env)

    return _unsupported(cmd, root)


if __name__ == "__main__":
    raise SystemExit(main())
