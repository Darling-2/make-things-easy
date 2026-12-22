"""``agent-stack config validate|show`` —— 配置面收口。

此前配置散在十余个 JSON + env，坏 JSON 被各读取方静默吞掉回落
默认（drivers.config、config._read_json），人无从知道"现在到底
生效的是什么"。本模块只读：
- ``validate``：逐文件报语法/结构问题，坏配置退出码非 0 点名文件；
  缺失的可选配置（agents.json）不是错误，**存在但坏**才是。
- ``show``：生效路径（推导来源）、驱动、MCP server、自治开关、
  limits 模式一屏看完；密钥只报有无，永不打印值。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from agent_stack.runtime.paths import home, life_dir, stack_root

__all__ = ["validate", "show", "main"]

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
            try:
                from agent_stack.gateways.mcp import load_mcp_servers
                load_mcp_servers(agents)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（MCP 声明非法即问题本身，收集报告）
                problems.append(f"config/agents.json: mcp_servers 非法：{exc}")
    frozen = parsed.get("frozen.json")
    if frozen is not None and not isinstance(frozen, (dict, list)):
        problems.append("config/frozen.json: 顶层必须是对象或数组")
    # 可选 schema 校验：config/schemas/<名>.schema.json 存在才校验，
    # 不存在行为与此前一致。schema 文件本身坏也要报，不静默跳过。
    schema_dir = cfg_dir / "schemas"
    if schema_dir.is_dir():
        from agent_stack.contracts.port import validate_json_schema
        for name, value in sorted(parsed.items()):
            schema_path = schema_dir / f"{name.removesuffix('.json')}.schema.json"
            if not schema_path.is_file():
                continue
            try:
                schema = json.loads(
                    schema_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                problems.append(
                    f"config/schemas/{schema_path.name}: "
                    f"schema 不可解析：{exc}")
                continue
            if not isinstance(schema, dict):
                problems.append(
                    f"config/schemas/{schema_path.name}: "
                    "schema 顶层必须是对象")
                continue
            for p in validate_json_schema(value, schema):
                problems.append(f"config/{name}: schema 校验 {p}")
    return problems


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
        lines.append(f"  default 驱动: {agents.get('default') or '(未设)'}")
        for name in sorted(drivers):
            drv = drivers[name] if isinstance(drivers[name], dict) else {}
            opts = drv.get("opts") or {}
            lines.append(
                f"    driver {name}: type={drv.get('type')}"
                + (f" model={opts.get('model')}" if opts.get("model")
                   else "")
                + (" mcp=on" if opts.get("mcp") else ""))
        mcp = agents.get("mcp_servers") or {}
        for name in sorted(mcp):
            decl = mcp[name] if isinstance(mcp[name], dict) else {}
            lines.append(
                f"    mcp {name}: "
                f"{'enabled' if decl.get('enabled') else 'disabled'}"
                f" command={decl.get('command')}")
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
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "show"
    if cmd == "validate":
        problems = validate()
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
