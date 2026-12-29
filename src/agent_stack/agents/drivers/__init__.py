"""agent drivers —— "谁来执行这一轮"的可插拔运行时。

定位
----
编排层（flow）只认角色；角色（agents/*.py）只产出提示词；真正起会话的
`agents/session.py` 向这里要一个驱动。驱动可以是：

    cli      hermes / 任意 argv 模板（现役默认，行为不变）
    http     任意 HTTP agent 端点（envelope 或 OpenAI 兼容协议）
    mailbox  文件信箱：重 agent 在系统外取任务、写结果
    orca     stablyai/orca 编排 CLI（可选外部后端，实验性命令面）
    desktop  桌面 GUI agent 壳（macOS AX/CGEvent 打开 App→输入→读回复→文件改动快照）
    scripted 确定性脚本假 agent（pilot 对照/回归/故障注入）
    acp      Agent Client Protocol 结构化会话（claude/codex/gemini/…）

配置在 `config/agents.json`（不入库，样例见 `config/agents.example.json`）：

    {
      "default": "cli",
      "roles": {"executor": {"driver": "remote"}},
      "drivers": {
        "remote": {"type": "http", "endpoint": "http://127.0.0.1:3000/agent"}
      }
    }

缺文件 / 坏文件 / `default=cli` → 返回 None，session 走原有 Hermes 路径。
**没有隐式回退到外部驱动**：配置写了未知 type 就报错（fail-closed），
不静默换人执行。
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_stack.agents.drivers.base import Driver, RunRequest, RunResult

CLI_TYPES = {"cli", "hermes", "command"}
_CACHE: dict | None = None


class DriverConfigError(RuntimeError):
    """驱动配置非法：调用方必须报错，不许悄悄换一家执行。"""


def _config_path() -> Path:
    """config/agents.json 的位置（测试可 monkeypatch 本函数）。

    走 runtime.paths 的唯一推导：手写 parents[N] 在 v6.80.1 已错过一次
    （parents[3] 落到 src/config/），且不认 AGENT_STACK_ROOT——
    config_cli/mcp_tools 按 ROOT 校验/读取的 agents.json 与驱动实际读的
    会是两份。"""
    from agent_stack.runtime.paths import config_file
    return config_file("agents.json")


def config(*, reload: bool = False) -> dict:
    """读驱动配置（模块级缓存）。缺文件/坏文件 → 出厂 `default=cli`。"""
    global _CACHE
    if _CACHE is not None and not reload:
        return _CACHE
    cfg: dict = {"default": "cli", "roles": {}, "drivers": {}}
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:  # noqa: swallow（缺/坏配置=退回 CLI：起会话是热路径，坏档不能砸掉默认路径）
        pass
    if not isinstance(cfg.get("roles"), dict):
        cfg["roles"] = {}
    if not isinstance(cfg.get("drivers"), dict):
        cfg["drivers"] = {}
    _CACHE = cfg
    return cfg


def _entry(raw) -> dict:
    if isinstance(raw, str):
        return {"type": raw}
    return dict(raw) if isinstance(raw, dict) else {}


def select(role: str) -> tuple[str, dict]:
    """角色 → `(驱动实例名, 合并后的选项)`。默认 `("cli", {})`。"""
    cfg = config()
    raw_role = (cfg.get("roles") or {}).get(str(role or ""))
    role_opts = _entry(raw_role)
    name = str(role_opts.pop("driver", "") or cfg.get("default") or "cli")
    opts = _entry((cfg.get("drivers") or {}).get(name))
    opts.update(role_opts)
    opts.setdefault("type", name)
    return name, opts


def _wrap(driver, opts: dict):
    """opts.session_items 为真时套对话项存储包装层（默认关）。

    顺手在内层驱动上留一份 `history_opts`：session 层默认启用跨轮历史
    存储时需要识别用户是否显式写了 `session_items: false` 退出。
    """
    try:
        setattr(driver, "history_opts", dict(opts or {}))
    except Exception:  # noqa: swallow（不可 setattr 的驱动只是少了 opt-out 元数据）
        pass
    from agent_stack.agents.drivers.session_history import maybe_wrap
    return maybe_wrap(driver, opts)


def build_named(name: str, opts: dict | None = None) -> Driver | None:
    """按驱动条目建实例。`None` = 走 CLI（Hermes / argv 模板）原路径。

    `type=shell` 不在这里构建：壳由 `agents.shell.resolve` 解析，因为它
    还要回答“这一轮走本机 CLI 还是外部 agent”。
    """
    opts = dict(opts or {})
    typ = str(opts.get("type") or name).strip().lower()
    if typ in CLI_TYPES:
        return None
    if typ == "mailbox":
        from agent_stack.agents.drivers.mailbox import MailboxDriver
        return _wrap(MailboxDriver(name, opts), opts)
    if typ == "http":
        from agent_stack.agents.drivers.http import HttpDriver
        return _wrap(HttpDriver(name, opts), opts)
    if typ == "api":
        from agent_stack.agents.drivers.api_agent import ApiAgent
        return _wrap(ApiAgent(name, opts), opts)
    if typ == "orca":
        from agent_stack.agents.drivers.orca import OrcaDriver
        return _wrap(OrcaDriver(name, opts), opts)
    if typ in ("desktop", "gui", "computer_use"):
        from agent_stack.agents.drivers.desktop import DesktopDriver
        return _wrap(DesktopDriver(name, opts), opts)
    if typ == "acp":
        from agent_stack.agents.drivers.acp import AcpDriver, AcpError
        try:
            return _wrap(AcpDriver(name, opts), opts)
        except AcpError as exc:
            raise DriverConfigError(str(exc)) from exc
    if typ == "scripted":
        from agent_stack.agents.drivers.scripted import ScriptedDriver
        return _wrap(ScriptedDriver(name, opts), opts)
    if typ in ("openai_agents", "agents_sdk"):
        from agent_stack.agents.drivers.openai_agents import OpenAIAgentsDriver
        return _wrap(OpenAIAgentsDriver(name, opts), opts)
    if typ == "shell":
        raise DriverConfigError(
            f"驱动 {name!r} 是壳：请用 agents.shell.resolve 解析"
            f"（壳要回答 cli 还是外部 agent，不能当普通驱动构建）")
    raise DriverConfigError(
        f"驱动 {name!r} 类型未知：{typ!r}"
        "（可选 cli / http / mailbox / api / orca / desktop / scripted / "
        "openai_agents / acp / shell）")


def build(role: str) -> Driver | None:
    """按角色建**非壳**驱动。`None` = 走 CLI 原路径。

    这是给测试与旧调用方的兼容入口；生产会话应走 `agents.shell.resolve`，
    因为只有那里知道"壳里指定了 agent 还是只有 api"。
    """
    name, opts = select(role)
    return build_named(name, opts)


def describe() -> dict:
    """给网关/控制台看的驱动清单（不含 headers 与密钥环境变量值）。"""
    cfg = config()
    rows = []
    for name, raw in sorted((cfg.get("drivers") or {}).items()):
        opts = _entry(raw)
        typ = str(opts.get("type") or name)
        row = {"name": name, "type": typ}
        for key in ("mode", "endpoint", "channel", "root", "model",
                    "tools", "agent", "api", "command", "worktree",
                    "script_file", "permission_mode"):
            if opts.get(key):
                row[key] = str(opts[key])
        if opts.get("args"):
            row["args"] = [str(a) for a in opts["args"]] \
                if isinstance(opts["args"], list) else str(opts["args"])
        rows.append(row)
    return {"default": str(cfg.get("default") or "cli"),
            "roles": dict(cfg.get("roles") or {}), "drivers": rows}


__all__ = ["CLI_TYPES", "Driver", "DriverConfigError", "RunRequest",
           "RunResult", "build", "build_named", "config", "describe",
           "select"]
