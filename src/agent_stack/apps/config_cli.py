"""``agent-stack config validate|show`` —— 配置面收口。

此前配置散在十余个 JSON + env，坏 JSON 被各读取方静默吞掉回落
默认（drivers.config、config._read_json），人无从知道"现在到底
生效的是什么"。本模块只读：
- ``validate``：逐文件报语法/结构问题，坏配置退出码非 0 点名文件；
  缺失的可选配置（agents.json）不是错误，**存在但坏**才是。
- ``show``：生效路径（推导来源）、驱动、MCP server、自治开关、
  limits 模式一屏看完；密钥只报有无，永不打印值。
- ``warnings``：能跑但大概率写错的形状（未知字段、``opts.mcp``
  误放、cli/api 驱动字段形状、api model 待选、密钥名别名）。
  警告**不改变 validate 退出语义**，只点名不拦路。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from agent_stack.runtime.paths import home, life_dir, stack_root

__all__ = ["validate", "warnings", "show", "main"]

#: agents.json 已知顶层键（其余大概率拼错或放错层级）。
_AGENTS_TOP_KEYS = {"schema_version", "default", "roles", "drivers",
                    "fallbacks", "mcp_servers", "note", "_note"}
#: 驱动条目已知字段（drivers/__init__、shell、api_agent、http、
#: mailbox、registry 实际读取的并集；新增读取方时同步扩这里）。
_DRIVER_KEYS = {
    "type", "mode", "endpoint", "channel", "root", "poll_s",
    "timeout_s", "model", "api_key_env", "headers", "system_prompt",
    "temperature", "max_tokens", "tools", "max_steps", "mcp",
    "agent", "api", "command", "argv", "argv_template",
    "capabilities", "family", "env", "cwd", "profile", "note",
    "_note", "opts",
}
_CLI_TYPES = {"cli", "hermes", "command"}
_DRIVER_TYPES = _CLI_TYPES | {"http", "mailbox", "api", "shell"}

_JSON_CONFIGS = ("limits.json", "agents.json", "frozen.json",
                 "runtime.json", "life.json", "models.json",
                 "providers.json", "scheduler.json", "selfheal.json",
                 "actions.json", "model-limits.json", "rateplan.json")


def _config_dir(root: Path | None = None) -> Path:
    return (root or stack_root()) / "config"


def validate(root: Path | None = None) -> list[str]:
    """返回问题列表（空 = 通过）。每条点名文件与原因。"""
    problems: list[str] = []
    cfg_dir = _config_dir(root)
    parsed: dict[str, object] = {}
    for name in _JSON_CONFIGS:
        path = cfg_dir / name
        if not path.is_file():
            continue
        try:
            parsed[name] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"config/{name}: JSON 不可解析：{exc}")
    # limits：走 limits 自己的校验（区间/类型单一事实源）
    if "limits.json" in parsed:
        try:
            from agent_stack import limits as LIM
            raw = parsed["limits.json"]
            if not isinstance(raw, dict):
                problems.append("config/limits.json: 顶层必须是对象")
            else:
                known = set(LIM.RANGE) | set(LIM.BOOLS) | set(LIM.LISTS)
                for dotted, value in _flatten(raw):
                    if dotted not in known:
                        continue  # 结构键（mode/unit.*/role_caps）非旋钮
                    try:
                        LIM._validate(dotted, value)
                    except Exception as exc:  # noqa: BLE001  # noqa: swallow（校验失败即问题本身，收集后统一报告）
                        problems.append(
                            f"config/limits.json: {dotted} 非法：{exc}")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（limits 模块不可用也要报，不假装通过）
            problems.append(f"limits 校验不可用：{exc}")
    # agents：驱动引用 + MCP 声明（坏声明此前被静默回落 CLI）
    agents = parsed.get("agents.json")
    if agents is not None:
        if not isinstance(agents, dict):
            problems.append("config/agents.json: 顶层必须是对象")
        else:
            drivers = agents.get("drivers") or {}
            if not isinstance(drivers, dict) or not drivers:
                problems.append("config/agents.json: drivers 缺失或为空")
            else:
                for role, ref in (agents.get("roles") or {}).items():
                    if isinstance(ref, str) and ref not in drivers:
                        problems.append(
                            f"config/agents.json: roles.{role} 指向未声明"
                            f"驱动 {ref!r}")
                default = agents.get("default")
                if isinstance(default, str) and default not in drivers:
                    problems.append(
                        f"config/agents.json: default 指向未声明驱动 "
                        f"{default!r}")
            from agent_stack.agents.shell import AGENTS_SCHEMA_VERSION
            version = agents.get("schema_version")
            if version is not None and (
                    isinstance(version, bool)
                    or not isinstance(version, int) or version < 1):
                problems.append(
                    "config/agents.json: schema_version 非法："
                    f"{version!r}（应为正整数，当前 "
                    f"{AGENTS_SCHEMA_VERSION}）")
            elif isinstance(version, int) \
                    and version > AGENTS_SCHEMA_VERSION:
                problems.append(
                    f"config/agents.json: schema_version={version} "
                    f"高于本版支持的 {AGENTS_SCHEMA_VERSION}，"
                    "运行时会拒绝加载，请升级 agent-stack")
            try:
                from agent_stack.gateways.mcp import load_mcp_servers
                load_mcp_servers(agents)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（MCP 声明非法即问题本身，收集报告）
                problems.append(f"config/agents.json: mcp_servers 非法：{exc}")
    frozen = parsed.get("frozen.json")
    if frozen is not None and not isinstance(frozen, (dict, list)):
        problems.append("config/frozen.json: 顶层必须是对象或数组")
    return problems


def warnings(root: Path | None = None) -> list[str]:
    """agents.json 形状警告（空 = 无警告）。不进 validate 退出语义。

    抓的是"写了但没人读"的静默失效：未知字段、嵌套 ``opts.mcp``
    （ApiAgent 读驱动条目顶层 ``mcp``，整个条目即 opts）、cli 驱动
    挂 api 字段、api 驱动 model 留空待选、密钥环境变量历史别名。
    """
    path = _config_dir(root) / "agents.json"
    if not path.is_file():
        return []
    try:
        agents = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（坏 JSON 由 validate 点名，警告层不重复）
        return []
    if not isinstance(agents, dict):
        return []
    out: list[str] = []
    if "schema_version" not in agents:
        from agent_stack.agents.shell import AGENTS_SCHEMA_VERSION
        out.append(
            "config/agents.json: 无 schema_version（旧格式，按 "
            f"{AGENTS_SCHEMA_VERSION} 兼容读取）；跑 "
            "scripts/bootstrap.py --upgrade 迁移到当前格式")
    for key in sorted(set(agents) - _AGENTS_TOP_KEYS):
        out.append(f"config/agents.json: 未知顶层字段 {key!r}"
                   "（没人读，大概率拼错或放错层级）")
    try:
        from agent_stack.gateways.model import external_gateway
        presets, aliases = external_gateway.PRESETS, \
            external_gateway.KEY_ENV_ALIASES
    except Exception:  # noqa: swallow（预设表不可用时跳过密钥名口径检查）
        presets, aliases = {}, {}
    drivers = agents.get("drivers")
    if isinstance(drivers, dict):
        for name in sorted(drivers):
            raw = drivers[name]
            if isinstance(raw, str):
                continue  # 字符串简写 = {"type": raw}，合法形状
            if not isinstance(raw, dict):
                out.append(f"config/agents.json: drivers.{name} "
                           "必须是对象或类型字符串")
                continue
            for key in sorted(set(raw) - _DRIVER_KEYS):
                out.append(f"config/agents.json: drivers.{name} "
                           f"未知字段 {key!r}（没人读）")
            opts = raw.get("opts")
            if isinstance(opts, dict) and opts:
                if "mcp" in opts:
                    out.append(
                        f"config/agents.json: drivers.{name}.opts.mcp "
                        "误放——ApiAgent 读驱动条目顶层 mcp，嵌套 "
                        "opts.mcp 不生效，移到条目顶层")
                rest = sorted(set(opts) - {"mcp"})
                if rest:
                    out.append(
                        f"config/agents.json: drivers.{name}.opts "
                        f"内字段 {rest} 没人读（驱动条目本身即 opts，"
                        "字段放顶层）")
            elif opts is not None and not isinstance(opts, dict):
                out.append(f"config/agents.json: drivers.{name}.opts "
                           "必须是对象")
            typ = str(raw.get("type") or name).strip().lower()
            if typ not in _DRIVER_TYPES:
                out.append(f"config/agents.json: drivers.{name} "
                           f"type={typ!r} 未知（可选 "
                           f"{sorted(_DRIVER_TYPES)}；运行时 fail-closed）")
            if typ in _CLI_TYPES:
                command = raw.get("command")
                if command is not None and not (
                        isinstance(command, str) and command.strip()):
                    out.append(f"config/agents.json: drivers.{name}."
                               "command 必须是非空字符串")
                for field in ("argv", "argv_template"):
                    argv = raw.get(field)
                    if argv is not None and not (
                            isinstance(argv, list) and argv and all(
                                isinstance(a, str) for a in argv)):
                        out.append(f"config/agents.json: drivers.{name}."
                                   f"{field} 必须是非空字符串数组")
                caps = raw.get("capabilities")
                if caps is not None and not (
                        isinstance(caps, list) and all(
                            isinstance(c, str) for c in caps)):
                    out.append(f"config/agents.json: drivers.{name}."
                               "capabilities 必须是字符串数组")
                for field in ("endpoint", "model", "api_key_env", "mode"):
                    if raw.get(field):
                        out.append(f"config/agents.json: drivers.{name} "
                                   f"是 cli 驱动，{field} 没人读"
                                   "（api 驱动字段）")
            if typ == "api":
                if not str(raw.get("model") or "").strip():
                    out.append(f"config/agents.json: drivers.{name} "
                               "model 为空（待选：从网关 /models "
                               "清单选一个填入）")
                if not str(raw.get("endpoint") or "").strip():
                    out.append(f"config/agents.json: drivers.{name} "
                               "endpoint 为空，api 驱动无处可发")
            if typ == "http" and not str(
                    raw.get("endpoint") or "").strip():
                out.append(f"config/agents.json: drivers.{name} "
                           "endpoint 为空，http 驱动无处可发")
            if typ == "shell" and not raw.get("agent") \
                    and not raw.get("api"):
                out.append(f"config/agents.json: drivers.{name} "
                           "是 shell 但既无 agent 也无 api，"
                           "运行时拒绝起会话")
            key_env = str(raw.get("api_key_env") or "")
            if key_env in aliases:
                out.append(f"config/agents.json: drivers.{name}."
                           f"api_key_env={key_env!r} 是历史别名，"
                           f"统一用 {aliases[key_env]!r}"
                           "（与 providers/secrets.env 同名）")
            preset = presets.get(str(name).lower())
            if preset and key_env and key_env != preset.get("key_env"):
                out.append(f"config/agents.json: drivers.{name}."
                           f"api_key_env={key_env!r} 与网关预设统一名 "
                           f"{preset.get('key_env')!r} 不一致")
    roles = agents.get("roles")
    if isinstance(roles, dict):
        for role in sorted(roles):
            ref = roles[role]
            if isinstance(ref, dict):
                for key in sorted(set(ref) - _DRIVER_KEYS - {"driver"}):
                    out.append(f"config/agents.json: roles.{role} "
                               f"未知字段 {key!r}（没人读）")
            elif not isinstance(ref, str):
                out.append(f"config/agents.json: roles.{role} "
                           "必须是驱动名字符串或对象")
    return out


def _flatten(obj: dict, prefix: str = ""):
    for key, value in obj.items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            yield from _flatten(value, dotted)
        else:
            yield dotted, value


def show(root: Path | None = None) -> str:
    root = root or stack_root()
    lines = ["agent-stack 生效配置（密钥只报有无）",
             f"  stack_root : {root}"
             + ("  (AGENT_STACK_ROOT)" if os.environ.get(
                 "AGENT_STACK_ROOT") else "  (文件位置推导)"),
             f"  home       : {home()}",
             f"  life_dir   : {life_dir()}"]
    cfg_dir = _config_dir(root)
    agents_path = cfg_dir / "agents.json"
    if agents_path.is_file():
        try:
            agents = json.loads(agents_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            lines.append(f"  agents.json: 不可解析（{exc}）——驱动回落 CLI")
            agents = {}
    else:
        lines.append("  agents.json: 缺失（默认 CLI 驱动；"
                     "复制 config/agents.example.json 可改）")
        agents = {}
    if isinstance(agents, dict) and agents:
        drivers = agents.get("drivers") or {}
        from agent_stack.agents.shell import AGENTS_SCHEMA_VERSION
        version = agents.get("schema_version")
        lines.append(
            "  schema_version: "
            + (f"{version}（本版支持 {AGENTS_SCHEMA_VERSION}）"
               if version is not None else
               f"缺失（旧格式，按 {AGENTS_SCHEMA_VERSION} 兼容；"
               "bootstrap --upgrade 可迁移）"))
        lines.append(f"  default 驱动: {agents.get('default') or '(未设)'}")
        for name in sorted(drivers):
            drv = drivers[name] if isinstance(drivers[name], dict) else {}
            # model/mcp 在驱动条目顶层（整个条目即 opts），不在嵌套 opts 里
            lines.append(
                f"    driver {name}: type={drv.get('type')}"
                + (f" model={drv.get('model')}" if drv.get("model")
                   else "")
                + (" mcp=on" if drv.get("mcp") else ""))
        mcp = agents.get("mcp_servers") or {}
        for name in sorted(mcp):
            decl = mcp[name] if isinstance(mcp[name], dict) else {}
            target = (f"url={decl.get('url')}" if decl.get("url")
                      else f"command={decl.get('command')}")
            lines.append(
                f"    mcp {name}: "
                f"{'enabled' if decl.get('enabled') else 'disabled'}"
                f" {target}")
    try:
        from agent_stack import limits as LIM
        values = LIM.all_values()
        lines.append(
            f"  autonomy   : enabled={values.get('autonomy.enabled')} "
            f"(install 默认不开启服务，--with-autonomy opt-in)")
        lines.append(f"  limits 模式: {values.get('mode') or '(默认)'}")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（show 是观测面，limits 不可用标注不崩）
        lines.append(f"  limits     : 不可用（{exc}）")
    private = cfg_dir / "private"
    secrets = private / "secrets.env"
    lines.append(f"  secrets.env: {'存在' if secrets.is_file() else '缺失'}"
                 f"（{secrets}，值不显示）")
    problems = validate(root)
    lines.append(f"  validate   : {'通过' if not problems else problems}")
    for warning in warnings(root):
        lines.append(f"  ⚠ {warning}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "show"
    if cmd == "validate":
        problems = validate()
        for warning in warnings():  # 警告只点名，不改变退出语义
            print(f"⚠ {warning}")
        if problems:
            for p in problems:
                print(f"✗ {p}")
            return 1
        print("✓ 配置校验通过")
        return 0
    if cmd == "show":
        print(show())
        return 0
    print("用法: agent-stack config validate|show")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
