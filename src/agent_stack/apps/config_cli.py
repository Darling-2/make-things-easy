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
import math
import os
import re
from pathlib import Path
from urllib.parse import urlparse

from agent_stack.runtime.paths import home, life_dir, stack_root

__all__ = ["validate", "show", "main"]

_JSON_CONFIGS = ("limits.json", "agents.json", "frozen.json",
                 "runtime.json", "life.json", "models.json",
                 "providers.json", "scheduler.json", "selfheal.json",
                 "actions.json", "model-limits.json", "rateplan.json")


def _config_dir(root: Path | None = None) -> Path:
    return (root or stack_root()) / "config"


_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_SENSITIVE_NAME = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|auth[_-]?token|token|password|"
    r"passwd|secret|authorization|cookie|x-api-key)")
_SECRET_LITERAL = re.compile(
    r"(?i)(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
    r"bearer\s+\S+|basic\s+[A-Za-z0-9+/=]{8,})")


def _is_num(v) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v))


def _url_problem(value) -> str:
    """URL 形状：只许 http/https、必须有 host、不许内嵌凭据。"""
    if not isinstance(value, str) or not value.strip():
        return "必须是非空字符串 URL"
    try:
        u = urlparse(value.strip())
    except ValueError:
        return "URL 不可解析"
    if u.scheme not in ("http", "https"):
        return f"scheme 只许 http/https（实际 {u.scheme or '无'}）"
    if not u.netloc or not u.hostname:
        return "URL 缺 host"
    if u.username or u.password:
        return "URL 内嵌凭据（明文密钥不进配置，改走 secrets.env）"
    return ""


def _is_reference(value: str) -> bool:
    """密钥引用形状（${VAR} / $VAR / env:VAR / 空）不是明文。"""
    v = value.strip()
    return (not v or v.startswith("${") and v.endswith("}")
            or v.startswith("env:")
            or bool(re.fullmatch(r"\$[A-Z_][A-Z0-9_]*", v)))


def _secret_literal_problem(where: str, key: str, value) -> str:
    if not isinstance(value, str):
        return ""
    if _SECRET_LITERAL.search(value):
        return f"{where}: {key} 含明文密钥形状（改走 secrets.env / *_env 引用）"
    if _SENSITIVE_NAME.search(key) and not _is_reference(value):
        return f"{where}: {key} 是明文密钥（改走 secrets.env / *_env 引用）"
    return ""


# limits 里非旋钮的结构键：形状在这里钉死，其余未知键一律报错——
# 拼错的旋钮名此前被静默跳过，人以为调了、系统其实没生效。
_LIMITS_STRUCTURAL_BOOL = {
    "unit.dynamic_budget", "unit.require_independent_checker",
    "unit.turnaround", "unit.contracts", "unit.b3_gate_passed",
    "unit.adapt_promotion", "unit.intake_cutover"}
_LIMITS_STRUCTURAL_NONNEG = {
    "unit.max_depth", "unit.max_total_units", "unit.max_repair",
    "unit.max_supplement", "unit.contract_revision_cap",
    "unit.digest_max_tokens", "unit.digest_supplement_max_tokens",
    "unit.infra_pause_streak", "unit.budget_suspend_max_h"}
_LIMITS_STRUCTURAL_POSITIVE = {
    "unit.topic_max_calls", "unit.topic_max_tokens",
    "unit.topic_max_active_wall_h", "unit.session_timeout_s",
    "unit.wave_size", "unit.global_daily_max_calls",
    "unit.global_daily_max_tokens"}


def _validate_limits(raw, problems: list[str]) -> None:
    if not isinstance(raw, dict):
        problems.append("config/limits.json: 顶层必须是对象")
        return
    try:
        from agent_stack import limits as LIM
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（limits 不可用也要报，不假装通过）
        problems.append(f"limits 校验不可用：{exc}")
        return
    known = set(LIM.RANGE) | set(LIM.BOOLS) | set(LIM.LISTS)
    structural = (_LIMITS_STRUCTURAL_BOOL | _LIMITS_STRUCTURAL_NONNEG
                  | _LIMITS_STRUCTURAL_POSITIVE
                  | {"mode", "models.paid_allow",
                     "concurrency.max_concurrent", "unit.budget_soft_ratio",
                     "unit.depth_override"})
    for dotted, value in _flatten(raw):
        if dotted in known:
            try:
                LIM._validate(dotted, value)
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（校验失败即问题本身，收集报告）
                problems.append(f"config/limits.json: {dotted} 非法：{exc}")
            continue
        if dotted.startswith("concurrency.role_caps."):
            if not _is_num(value) or int(value) != value or value < 1:
                problems.append(
                    f"config/limits.json: {dotted} 必须是正整数")
            continue
        if dotted not in structural:
            problems.append(
                f"config/limits.json: 未知键 {dotted}（拼错的旋钮不会生效）")
            continue
        if dotted in _LIMITS_STRUCTURAL_BOOL and not isinstance(value, bool):
            problems.append(f"config/limits.json: {dotted} 必须是布尔")
        elif dotted in _LIMITS_STRUCTURAL_NONNEG and (
                not _is_num(value) or value < 0):
            problems.append(f"config/limits.json: {dotted} 必须是非负数")
        elif dotted in _LIMITS_STRUCTURAL_POSITIVE and (
                not _is_num(value) or value <= 0):
            problems.append(
                f"config/limits.json: {dotted} 必须是正数（0 不是不限量）")
        elif dotted == "mode" and (
                not isinstance(value, str) or not value.strip()):
            problems.append("config/limits.json: mode 必须是非空字符串")
        elif dotted == "models.paid_allow" and not (
                isinstance(value, list)
                and all(isinstance(x, str) for x in value)):
            problems.append(
                "config/limits.json: models.paid_allow 必须是字符串数组")
        elif dotted == "concurrency.max_concurrent" and not (
                value == "auto" or (_is_num(value) and value >= 1)):
            problems.append(
                "config/limits.json: concurrency.max_concurrent "
                "必须是 \"auto\" 或正数")
        elif dotted == "unit.budget_soft_ratio" and not (
                _is_num(value) and 0 <= value <= 1):
            problems.append(
                "config/limits.json: unit.budget_soft_ratio 必须在 0..1")
        elif dotted == "unit.depth_override" and not isinstance(value, list):
            problems.append(
                "config/limits.json: unit.depth_override 必须是数组")


def _validate_frozen(frozen, problems: list[str]) -> None:
    entries = frozen.get("frozen") if isinstance(frozen, dict) else frozen
    if not isinstance(entries, list) or not entries:
        problems.append(
            "config/frozen.json: frozen 清单缺失或为空"
            "（空清单=自治环可改一切，fail-closed 拒绝）")
        return
    seen = set()
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            problems.append("config/frozen.json: 条目必须是非空字符串路径")
            continue
        e = entry.strip()
        if e.startswith(("/", "~")) or ".." in Path(e).parts:
            problems.append(
                f"config/frozen.json: 条目必须是仓库内相对路径：{e!r}")
        if e in seen:
            problems.append(f"config/frozen.json: 条目重复：{e!r}")
        seen.add(e)


def _validate_runtime(runtime, problems: list[str]) -> None:
    if not isinstance(runtime, dict):
        problems.append("config/runtime.json: 顶层必须是对象")
        return
    engine = runtime.get("engine", "hermes")
    if engine not in ("hermes", "command"):
        problems.append(
            f"config/runtime.json: engine 只许 hermes/command（实际 {engine!r}）")
    sandbox = runtime.get("sandbox", "auto")
    mode = sandbox.get("mode") if isinstance(sandbox, dict) else sandbox
    if not isinstance(mode, str) or mode.strip().lower() not in (
            "auto", "required", "off"):
        problems.append(
            "config/runtime.json: sandbox 只许 auto/required/off"
            f"（实际 {sandbox!r}，非法值此前被静默当 auto）")
    regex = runtime.get("session_id_regex") or ""
    if regex:
        try:
            re.compile(str(regex))
        except re.error as exc:
            problems.append(
                f"config/runtime.json: session_id_regex 不可编译：{exc}")
    if engine == "command":
        tmpl = runtime.get("argv_template")
        if not isinstance(tmpl, list) or not tmpl:
            problems.append(
                "config/runtime.json: engine=command 必须有非空 argv_template")


def _validate_providers(providers, problems: list[str]) -> None:
    if not isinstance(providers, dict):
        problems.append("config/providers.json: 顶层必须是对象")
        return
    table = providers.get("providers")
    if not isinstance(table, dict) or not table:
        problems.append("config/providers.json: providers 缺失或为空")
        return
    for key in ("default", "egress"):
        ref = providers.get(key)
        if ref and ref not in table:
            problems.append(
                f"config/providers.json: {key} 指向未声明 provider {ref!r}")
    for name, spec in table.items():
        where = f"config/providers.json: providers.{name}"
        if not isinstance(spec, dict):
            problems.append(f"{where} 必须是对象")
            continue
        if spec.get("base_url"):
            why = _url_problem(spec["base_url"])
            if why:
                problems.append(f"{where}.base_url {why}")
        key_env = spec.get("key_env")
        if key_env and not (isinstance(key_env, str)
                            and _ENV_NAME.match(key_env)):
            problems.append(
                f"{where}.key_env 必须是环境变量名（实际 {key_env!r}）")
        for field in ("api_key", "key", "token", "password", "secret"):
            why = _secret_literal_problem(where, field, spec.get(field))
            if why:
                problems.append(why)
        key_file = spec.get("key_file")
        if key_file is not None and not (
                isinstance(key_file, dict)
                and isinstance(key_file.get("path"), str)
                and isinstance(key_file.get("field"), str)):
            problems.append(f"{where}.key_file 必须是 {{path, field}} 对象")
        if "priority" in spec and not _is_num(spec["priority"]):
            problems.append(f"{where}.priority 必须是数字")
        if "models" in spec and not isinstance(spec["models"], list):
            problems.append(f"{where}.models 必须是数组")


def _validate_life(life, problems: list[str]) -> None:
    if not isinstance(life, dict):
        problems.append("config/life.json: 顶层必须是对象")
        return
    if life.get("gateway_url"):
        why = _url_problem(life["gateway_url"])
        if why:
            problems.append(f"config/life.json: gateway_url {why}")
    for key in ("auto_integrate", "sandbox", "smoke_hermes"):
        if key in life and not isinstance(life[key], bool):
            problems.append(f"config/life.json: {key} 必须是布尔")
    for key in ("allowed_paths", "allowed_absolute", "implement_toolsets",
                "muted_findings"):
        if key in life and not (
                isinstance(life[key], list)
                and all(isinstance(x, str) for x in life[key])):
            problems.append(f"config/life.json: {key} 必须是字符串数组")
    for key in ("max_integrations_per_day", "implement_timeout",
                "implement_operator_timeout", "audit_timeout",
                "max_attempts_per_day", "retry_after_hours",
                "muted_ttl_hours"):
        if key in life and (not _is_num(life[key]) or life[key] < 0):
            problems.append(f"config/life.json: {key} 必须是非负数")
    risk = life.get("risk_policy")
    if risk is not None:
        if not isinstance(risk, dict):
            problems.append("config/life.json: risk_policy 必须是对象")
        else:
            for key, value in risk.items():
                if key == "checkpoint_keep":
                    if not _is_num(value) or value < 0:
                        problems.append(
                            "config/life.json: risk_policy.checkpoint_keep "
                            "必须是非负数")
                elif not (isinstance(value, list)
                          and all(isinstance(x, str) for x in value)):
                    problems.append(
                        f"config/life.json: risk_policy.{key} "
                        "必须是字符串数组")


def _validate_agents(agents, problems: list[str]) -> None:
    if not isinstance(agents, dict):
        problems.append("config/agents.json: 顶层必须是对象")
        return
    drivers = agents.get("drivers") or {}
    if not isinstance(drivers, dict) or not drivers:
        problems.append("config/agents.json: drivers 缺失或为空")
        drivers = {}
    roles = agents.get("roles") or {}
    if not isinstance(roles, dict):
        problems.append("config/agents.json: roles 必须是对象")
        roles = {}
    for role, ref in roles.items():
        name = ref.get("driver") if isinstance(ref, dict) else ref
        if isinstance(name, str) and name and name not in drivers:
            problems.append(
                f"config/agents.json: roles.{role} 指向未声明驱动 {name!r}")
    default = agents.get("default")
    if isinstance(default, str) and default and default not in drivers:
        problems.append(
            f"config/agents.json: default 指向未声明驱动 {default!r}")
    for name, raw in drivers.items():
        where = f"config/agents.json: drivers.{name}"
        opts = {"type": raw} if isinstance(raw, str) else raw
        if not isinstance(opts, dict):
            problems.append(f"{where} 必须是对象或类型字符串")
            continue
        typ = str(opts.get("type") or name).strip().lower()
        if typ not in ("cli", "hermes", "command", "http", "mailbox",
                       "api", "shell"):
            problems.append(f"{where}.type 未知：{typ!r}")
        if typ in ("http", "api"):
            why = _url_problem(opts.get("endpoint"))
            if why:
                problems.append(f"{where}.endpoint {why}")
        if typ == "shell":
            for ref_key in ("agent", "api"):
                ref = opts.get(ref_key)
                if ref and ref not in drivers:
                    problems.append(
                        f"{where}.{ref_key} 指向未声明驱动 {ref!r}")
        key_env = opts.get("api_key_env")
        if key_env and not (isinstance(key_env, str)
                            and _ENV_NAME.match(key_env)):
            problems.append(
                f"{where}.api_key_env 必须是环境变量名（实际 {key_env!r}）")
        for field in ("api_key", "key", "token", "password", "secret"):
            why = _secret_literal_problem(where, field, opts.get(field))
            if why:
                problems.append(why)
        headers = opts.get("headers")
        if headers is not None:
            if not isinstance(headers, dict):
                problems.append(f"{where}.headers 必须是对象")
            else:
                for hkey, hval in headers.items():
                    if not isinstance(hval, str):
                        problems.append(
                            f"{where}.headers.{hkey} 必须是字符串")
                        continue
                    why = _secret_literal_problem(
                        f"{where}.headers", str(hkey), hval)
                    if why:
                        problems.append(why)
        for key in ("timeout_s", "poll_s"):
            if key in opts and (not _is_num(opts[key]) or opts[key] <= 0):
                problems.append(f"{where}.{key} 必须是正数")
    # MCP 明文密钥：含 disabled 条目（明文在文件里就是明文）。
    servers = agents.get("mcp_servers") or {}
    if isinstance(servers, dict):
        for name, raw in servers.items():
            if not isinstance(raw, dict):
                continue
            env = raw.get("env") or {}
            if isinstance(env, dict):
                for ekey, eval_ in env.items():
                    why = _secret_literal_problem(
                        f"config/agents.json: mcp_servers.{name}.env",
                        str(ekey), eval_)
                    if why:
                        problems.append(why)
    try:
        from agent_stack.gateways.mcp import load_mcp_servers
        load_mcp_servers(agents)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（MCP 声明非法即问题本身，收集报告）
        problems.append(f"config/agents.json: mcp_servers 非法：{exc}")


def validate(root: Path | None = None) -> list[str]:
    """返回问题列表（空 = 通过）。每条点名文件与原因。

    缺失的可选配置不是错误，**存在但坏**才是：坏 JSON、未知键、
    非法枚举、明文密钥、secrets 权限过宽逐条点名，不静默回落。
    """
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
    for name, data in parsed.items():
        if name != "frozen.json" and not isinstance(data, dict):
            problems.append(f"config/{name}: 顶层必须是对象")
    if "limits.json" in parsed:
        _validate_limits(parsed["limits.json"], problems)
    if "agents.json" in parsed:
        _validate_agents(parsed["agents.json"], problems)
    if "frozen.json" in parsed:
        _validate_frozen(parsed["frozen.json"], problems)
    if "runtime.json" in parsed:
        _validate_runtime(parsed["runtime.json"], problems)
    if "providers.json" in parsed:
        _validate_providers(parsed["providers.json"], problems)
    if "life.json" in parsed:
        _validate_life(parsed["life.json"], problems)
    # secrets 权限纳入校验（此前 secret_permission_issues 无人调用）。
    try:
        from agent_stack import config as CFG
        problems.extend(
            f"secrets 权限：{issue}"
            for issue in CFG.secret_permission_issues(root))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（权限体检不可用也要报）
        problems.append(f"secrets 权限体检不可用：{exc}")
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
