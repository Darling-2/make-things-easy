"""shell —— 系统的统一执行接口：原来“直接使用 Hermes”，现在“使用这个壳”。

系统（`agents/session.py` / `flow/`）只调用一个东西：**壳**。

    resolve(role) -> ShellDecision(kind, driver, meta)

    kind="cli"     壳里是 CLI 后端（默认就是 Hermes / argv 模板）
    kind="driver"  壳里是外部 agent（HTTP / 信箱）或默认 agent + API

壳内可换的东西（`config/agents.json` 的 `type: "shell"` 条目）：

    "drivers": {
      "claude": {"type": "cli"},
      "api-model": {"type": "api", "endpoint": "...", "model": "..."},
      "worker-shell": {
        "type": "shell",
        "agent": "claude",        // 有 agent → 用 agent（cli 走本机 CLI 通路）
        "api": "api-model"        // 只有 api → 默认 agent 包住 API
      }
    }

- 没有配置任何壳时，默认壳 = CLI（行为与 6.54 逐字节一致）；
- 指定 `agent` → 用 agent；`agent: "cli"` 也合法，表示壳里还是本机 CLI；
- 没有 `agent`、只有 `api` → `drivers/api_agent` 的默认 agent；
- 两者都没有、或壳里再套壳 → fail-closed，不静默换人。

壳的选择结果写进日志与转录 `meta.shell / meta.backend`，所以“壳里换成了
谁”对系统是可见的，但流程与角色层不需要改一行。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from agent_stack.agents import drivers as DRIVERS

_CLI_NAMES = {"cli", "hermes", "command"}


@dataclass(frozen=True)
class ShellDecision:
    """壳对“这一轮谁来干”的结论。"""

    kind: str                    # "cli" | "driver"
    driver: object | None = None
    meta: dict = field(default_factory=dict)

    @property
    def external(self) -> bool:
        return self.kind == "driver" and self.driver is not None


def _opts(raw) -> dict:
    if isinstance(raw, str):
        return {"type": raw}
    return dict(raw) if isinstance(raw, dict) else {}


def _ref(ref, drivers_cfg: dict, shell: str) -> tuple[str, dict]:
    """`"name"` / `{"driver": "name"}` / 内联选项 → `(name, opts)`。"""
    if isinstance(ref, str):
        inline: dict = {}
        entry = ref.strip()
    else:
        inline = _opts(ref)
        entry = str(inline.pop("driver", "") or "").strip()
    if entry:
        raw = drivers_cfg.get(entry)
        if raw is None:
            if entry.lower() in _CLI_NAMES:
                return entry, {"type": entry.lower(), **inline}
            raise DRIVERS.DriverConfigError(
                f"壳 {shell!r} 引用的驱动不存在：{entry!r}")
        opts = _opts(raw)
        opts.update(inline)
        opts.setdefault("type", entry)
        return entry, opts
    name = str(inline.get("type") or "api").strip()
    return name, inline


def resolve(role: str, agent: str = "") -> ShellDecision:
    """按角色解析壳；agent 非空时按名选驱动（每 Unit 指定 agent）。

    指定名必须在配置 drivers 中声明，或是已知 CLI 名；未知名字
    fail-closed，绝不静默换人。配置错误抛 `DriverConfigError`。
    """
    if agent:
        drivers_cfg = dict(DRIVERS.config().get("drivers") or {})
        name, opts = _ref(str(agent), drivers_cfg, f"unit-agent:{role}")
        typ = str(opts.get("type") or name).strip().lower()
        if typ == "shell":
            raise DRIVERS.DriverConfigError(
                f"Unit 指定 agent {agent!r} 不能是 shell（禁止嵌套）")
        driver = DRIVERS.build_named(name, opts)
        if driver is None:
            return ShellDecision(
                "cli", None,
                {"shell": "unit", "backend": "agent-cli", "agent": name})
        return ShellDecision(
            "driver", driver,
            {"shell": "unit", "backend": typ, "agent": name})
    name, opts = DRIVERS.select(role)
    typ = str(opts.get("type") or name).strip().lower()
    if typ != "shell":
        driver = DRIVERS.build_named(name, opts)
        if driver is None:
            # 默认壳：本机 CLI（Hermes / argv 模板）。
            return ShellDecision(
                "cli", None,
                {"shell": "default", "backend": "cli", "agent": name})
        return ShellDecision(
            "driver", driver,
            {"shell": "", "backend": typ, "agent": name})

    drivers_cfg = dict(DRIVERS.config().get("drivers") or {})
    agent_ref = opts.get("agent")
    api_ref = opts.get("api")
    if agent_ref:
        agent_name, agent_opts = _ref(agent_ref, drivers_cfg, name)
        agent_type = str(agent_opts.get("type") or agent_name).lower()
        if agent_type == "shell":
            raise DRIVERS.DriverConfigError(
                f"壳 {name!r} 里的 agent 不能是另一个 shell（禁止嵌套）")
        if agent_type in DRIVERS.CLI_TYPES:
            return ShellDecision(
                "cli", None,
                {"shell": name, "backend": "agent-cli",
                 "agent": agent_name})
        driver = DRIVERS.build_named(agent_name, agent_opts)
        return ShellDecision(
            "driver", driver,
            {"shell": name, "backend": "agent", "agent": agent_name,
             "agent_type": agent_type})

    if api_ref:
        api_name, api_opts = _ref(api_ref, drivers_cfg, name)
        from agent_stack.agents.drivers.api_agent import ApiAgent
        api_opts["type"] = "api"
        return ShellDecision(
            "driver", ApiAgent(api_name or name, api_opts),
            {"shell": name, "backend": "api-default-agent",
             "api": api_name})

    raise DRIVERS.DriverConfigError(
        f"壳 {name!r} 既没有 agent 也没有 api：拒绝起会话")


def backend_status(role: str = "executor") -> dict:
    """首次使用闭环的后端可用性判定：现在派发一轮会话，有没有 agent 能跑？

    只做廉价确定性检查（不真起会话、不烧额度）：壳/驱动配置可解析；
    CLI 后端的可执行文件存在且可执行（argv 模板取首 token，Hermes 取
    ``engine_bin()``）；http/api 驱动配了 endpoint；mailbox 配了信箱根
    （外部 worker 是否在监听无法廉价判定，如实标注 unverified）。
    返回 ``{ok, backend, why, hint}``——ok=False 时 why/hint 必须能让
    用户直接照着修，而不是提交后对着 phase=received 猜。
    """
    try:
        decision = resolve(role)
    except Exception as exc:  # noqa: BLE001（配置错误就是后端缺失的一种）
        return {"ok": False, "backend": "unresolved",
                "why": f"agent 后端配置不可解析：{exc}",
                "hint": "检查 config/agents.json（样例 config/agents.example.json）"
                        "后重试；或运行 agent-stack doctor"}
    backend = str(decision.meta.get("backend") or decision.kind)
    if decision.external and decision.driver is not None:
        driver = decision.driver
        endpoint = str(getattr(driver, "endpoint", "") or "")
        if backend in ("http", "api", "api-default-agent") or endpoint:
            if not endpoint:
                return {"ok": False, "backend": backend,
                        "why": f"{backend} 驱动未配置 endpoint",
                        "hint": "在 config/agents.json 给该驱动填 endpoint，"
                                "或改回 cli 后端"}
            return {"ok": True, "backend": backend,
                    "why": f"{backend} 驱动已配置 endpoint（未探活）",
                    "hint": ""}
        root = getattr(driver, "root", None)
        if root is not None:
            return {"ok": True, "backend": backend,
                    "why": f"mailbox 信箱 {root}（外部 worker 是否在监听未验证）",
                    "hint": ""}
        return {"ok": True, "backend": backend,
                "why": f"{backend} 驱动已解析（未探活）", "hint": ""}
    # CLI 后端：可执行文件必须真实存在，否则会话必死、topic 假装在跑。
    import os
    import shutil
    from pathlib import Path

    from agent_stack.core import execution as EXEC
    argv = EXEC.custom_argv(profile="default", tools="", prompt="")
    exe = str(argv[0]) if argv else EXEC.engine_bin()
    found = shutil.which(exe) if "/" not in exe else (
        exe if os.access(Path(exe).expanduser(), os.X_OK) else None)
    if not found:
        return {"ok": False, "backend": backend,
                "why": f"CLI agent 可执行文件不存在或不可执行：{exe}",
                "hint": "安装 Hermes（或设 HERMES_BIN 指向 agent CLI），"
                        "或在 config/agents.json 配置 http/mailbox/api 驱动；"
                        "检查：agent-stack doctor"}
    return {"ok": True, "backend": backend,
            "why": f"CLI agent 可执行：{found}", "hint": ""}


__all__ = ["ShellDecision", "backend_status", "resolve"]
