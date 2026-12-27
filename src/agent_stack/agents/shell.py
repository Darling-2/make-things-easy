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

#: agents.json 当前 schema 版本（单一事实源；bootstrap 生成/迁移、
#: config_cli 校验都引用这里）。无此字段的旧配置按 1 兼容读取；
#: 高于此版本的配置是未来格式，旧代码拒绝猜测（fail-closed）。
AGENTS_SCHEMA_VERSION = 1


def load_agents_config(cfg: dict | None = None) -> dict:
    """读 agents 配置并校验 schema_version。

    缺失 = 旧格式，按当前版本兼容；非法类型/小于 1 = 写坏了；
    高于当前版本 = 未来格式，本版代码不许猜字段语义，直接点名
    拒绝（升级系统，或用新版 bootstrap 处理后再跑）。
    """
    if cfg is None:
        cfg = DRIVERS.config()
    if not isinstance(cfg, dict):
        raise DRIVERS.DriverConfigError("agents 配置必须是对象")
    version = cfg.get("schema_version", AGENTS_SCHEMA_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        raise DRIVERS.DriverConfigError(
            f"config/agents.json schema_version 非法：{version!r}"
            f"（应为正整数，当前版本 {AGENTS_SCHEMA_VERSION}）")
    if version > AGENTS_SCHEMA_VERSION:
        raise DRIVERS.DriverConfigError(
            f"config/agents.json schema_version={version} 高于本版"
            f"支持的 {AGENTS_SCHEMA_VERSION}：拒绝按旧语义猜新格式，"
            "请升级 agent-stack 后再跑")
    return cfg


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


def _cli_decision(name: str, opts: dict, shell_label: str,
                  extra: dict | None = None) -> ShellDecision:
    """CLI 决定：把 manifest 带进 meta，会话层据此渲染该 agent 的 argv。

    这是 per-Unit CLI 混用的接线点：claude 与 codex 的决定从此携带
    不同 manifest（不同 argv 模板），不再塌陷成同一个全局引擎。
    manifest 非法（模板缺 {prompt} 等）在此 fail-closed 点名。
    """
    from agent_stack.agents import manifests as MANIFESTS
    try:
        manifest = MANIFESTS.manifest_for(name, opts)
    except MANIFESTS.ManifestError as exc:
        raise DRIVERS.DriverConfigError(str(exc)) from exc
    meta = {"shell": shell_label, "backend": "agent-cli", "agent": name}
    if manifest:
        meta["manifest"] = manifest
        meta["template_source"] = manifest.get("template_source", "")
    meta.update(extra or {})
    return ShellDecision("cli", None, meta)


def _resolve_named(name: str, opts: dict, shell_label: str,
                   extra: dict | None = None) -> ShellDecision:
    typ = str(opts.get("type") or name).strip().lower()
    if typ == "shell":
        raise DRIVERS.DriverConfigError(
            f"agent {name!r} 不能是 shell（禁止嵌套）")
    driver = DRIVERS.build_named(name, opts)
    if driver is None:
        return _cli_decision(name, opts, shell_label, extra)
    meta = {"shell": shell_label, "backend": typ, "agent": name}
    meta.update(extra or {})
    return ShellDecision("driver", driver, meta)


def resolve(role: str, agent: str = "") -> ShellDecision:
    """按角色解析壳；agent 非空时按名选驱动（每 Unit 指定 agent）。

    每 Unit 路由经注册表（``registry.route``）：Unit 指定 > 角色 >
    配置 ``fallbacks`` > 默认。指定者未声明但本机已发现（manifest
    清单内且二进制在 PATH）时零配置可用——装了 claude 就能让某个
    Unit 用 claude，不必先手写 agents.json。指定者不可用且配了
    fallbacks 时显式降级（meta.degraded=True + tried 链进转录）；
    无 fallback 时 fail-closed 点名，绝不静默换人。

    开启 `supply_pool.enabled` 且角色/Unit 未点名时，改从多路并发供应池
    按有效权重抽样（所有可用 agent / Magpie / API 同时在工作，429 只短暂
    降权），决策证据写进 `meta.supply_pool`；池不可用则退回上面的路由。
    """
    cfg = load_agents_config()
    if not agent and not str((cfg.get("roles") or {}).get(str(role)) or "").strip():
        try:
            from agent_stack.agents import supply_pool as _SP
            if _SP.enabled(cfg):
                alloc = _SP.pick(role=role, cfg=cfg)
                if alloc.supply is not None:
                    name = str(alloc.supply.name)
                    drivers_cfg = dict(cfg.get("drivers") or {})
                    extra = {"supply_pool": {
                        "chosen": name, "kind": alloc.supply.kind,
                        "weight": round(alloc.supply.weight, 3),
                        "reason": alloc.reason,
                        "candidates": alloc.candidates,
                        "panic": alloc.panic}}
                    if name in drivers_cfg:
                        _n, _opts = _ref(name, drivers_cfg, f"pool:{role}")
                        return _resolve_named(_n, _opts, "pool", extra)
                    # 本机发现的 CLI agent 或 Magpie 虚拟路：走 CLI manifest
                    if name == "magpie":
                        from agent_stack.gateways.model import magpie as _MAGPIE
                        from agent_stack.gateways.model import external_gateway as _EG
                        ep = _EG.chat_endpoint(_MAGPIE.base_url())
                        from agent_stack.agents.drivers.api_agent import ApiAgent
                        return ShellDecision(
                            "driver", ApiAgent("magpie", {
                                "type": "api", "mode": "openai",
                                "endpoint": ep, "api_key_env": "MAGPIE_KEY"}),
                            {"shell": "pool", "backend": "api-default-agent",
                             "agent": "magpie", **extra})
                    return _cli_decision(name.lower(), {}, "pool", extra)
        except Exception:  # noqa: BLE001  # noqa: swallow（并发池异常不砸掉会话，退回原路由）
            pass
    if agent:
        drivers_cfg = dict(cfg.get("drivers") or {})
        from agent_stack.agents import registry as REGISTRY
        reg = REGISTRY.build_registry(drivers_cfg)
        by_name = {d["name"]: d for d in reg}
        want = str(agent).strip()
        if want == "magpie" and "magpie" not in drivers_cfg:
            # 并发行池的聚合网关虚拟路：无需在 agents.json 里重复声明
            from agent_stack.gateways.model import magpie as _MAGPIE
            from agent_stack.gateways.model import external_gateway as _EG
            from agent_stack.agents.drivers.api_agent import ApiAgent
            return ShellDecision(
                "driver", ApiAgent("magpie", {
                    "type": "api", "mode": "openai",
                    "endpoint": _EG.chat_endpoint(_MAGPIE.base_url()),
                    "api_key_env": "MAGPIE_KEY"}),
                {"shell": "unit", "backend": "api-default-agent",
                 "agent": "magpie"})
        fallbacks = [str(f) for f in (cfg.get("fallbacks") or [])]
        known = want in drivers_cfg or want.lower() in by_name \
            or want.lower() in _CLI_NAMES
        if not known and not fallbacks:
            avail = sorted(n for n, d in by_name.items()
                           if d.get("available"))
            raise DRIVERS.DriverConfigError(
                f"Unit 指定 agent {agent!r} 未声明且本机未发现；"
                f"当前可用：{avail or '（无）'}；"
                "在 config/agents.json 声明驱动，或 config/agents.d/ "
                "放 manifest，或配置 fallbacks 显式降级")
        routed = REGISTRY.route(unit_agent=want, registry=reg,
                                fallbacks=fallbacks,
                                default_agent=str(
                                    cfg.get("default") or "cli"))
        chosen = routed["agent"]
        extra = {"route_source": routed["source"],
                 "degraded": routed["degraded"],
                 "tried": routed["tried"]}
        if routed["degraded"]:
            extra["degraded_from"] = want
        if chosen == want and want not in drivers_cfg \
                and want.lower() not in _CLI_NAMES:
            # 零配置发现路径：manifest 决定启动形状。
            return _cli_decision(want.lower(), {}, "unit", extra)
        name, opts = _ref(chosen, drivers_cfg, f"unit-agent:{role}")
        return _resolve_named(name, opts, "unit", extra)
    name, opts = DRIVERS.select(role)
    typ = str(opts.get("type") or name).strip().lower()
    if typ != "shell":
        driver = DRIVERS.build_named(name, opts)
        if driver is None:
            # 默认壳：本机 CLI。条目声明了 command/argv_template 或
            # 名字在 manifest 清单内时带 manifest；纯默认 cli/hermes
            # 保持原路径（meta 无 manifest = Hermes 原生形状）。
            if opts.get("command") or opts.get("argv_template") \
                    or name.lower() not in _CLI_NAMES:
                return _cli_decision(name, opts, "default")
            return ShellDecision(
                "cli", None,
                {"shell": "default", "backend": "cli", "agent": name})
        return ShellDecision(
            "driver", driver,
            {"shell": "", "backend": typ, "agent": name})

    drivers_cfg = dict(cfg.get("drivers") or {})
    agent_ref = opts.get("agent")
    api_ref = opts.get("api")
    if agent_ref:
        agent_name, agent_opts = _ref(agent_ref, drivers_cfg, name)
        agent_type = str(agent_opts.get("type") or agent_name).lower()
        if agent_type == "shell":
            raise DRIVERS.DriverConfigError(
                f"壳 {name!r} 里的 agent 不能是另一个 shell（禁止嵌套）")
        if agent_type in DRIVERS.CLI_TYPES:
            return _cli_decision(agent_name, agent_opts, name)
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
    manifest = decision.meta.get("manifest") or {}
    if manifest.get("argv_template"):
        exe = str((manifest.get("commands") or [""])[0])
    else:
        argv = EXEC.custom_argv(profile="default", tools="", prompt="")
        exe = str(argv[0]) if argv else EXEC.engine_bin()
    found = shutil.which(exe) if "/" not in exe else (
        exe if os.access(Path(exe).expanduser(), os.X_OK) else None)
    if not found:
        return {"ok": False, "backend": backend,
                "why": f"CLI agent 可执行文件不存在或不可执行：{exe}",
                "hint": "安装该 CLI agent，或运行 scripts/bootstrap.py "
                        "按本机已装 agent 生成配置；"
                        "检查：agent-stack agents / doctor"}
    return {"ok": True, "backend": backend,
            "why": f"CLI agent 可执行：{found}", "hint": ""}


__all__ = ["AGENTS_SCHEMA_VERSION", "ShellDecision", "backend_status",
           "load_agents_config", "resolve"]
