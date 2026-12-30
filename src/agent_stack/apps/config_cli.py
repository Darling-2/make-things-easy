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
import math
import os
import re
from pathlib import Path
from urllib.parse import urlparse

from agent_stack.apps.config_table_checks import validate_table_summary
from agent_stack.ops import model_provenance as MP
from agent_stack.runtime.paths import home, life_dir, stack_root

__all__ = ["validate", "warnings", "show", "explain", "profile", "main"]

#: agents.json 已知顶层键（其余大概率拼错或放错层级）。
_AGENTS_TOP_KEYS = {"schema_version", "default", "roles", "drivers",
                    "fallbacks", "mcp_servers", "supply_pool", "note",
                    "_note"}
#: 驱动条目已知字段（drivers/__init__、shell、api_agent、http、
#: mailbox、registry 实际读取的并集；新增读取方时同步扩这里）。
#: 末尾 5 项是 agents/manifests.py::manifest_for 读取的 CLI manifest
#: 覆盖字段（resume/json_output 等）——它们真的有人读，别误报“没人读”。
_DRIVER_KEYS = {
    "type", "mode", "endpoint", "channel", "root", "poll_s",
    "timeout_s", "model", "api_key_env", "headers", "system_prompt",
    "temperature", "max_tokens", "tools", "max_steps", "mcp",
    "agent", "api", "command", "argv", "argv_template",
    "capabilities", "family", "env", "cwd", "profile", "note",
    "_note", "opts",
    "resume", "session_id_regex", "version_cmd", "native", "json_output",
    "acp_command", "acp_args", "args", "permission_mode", "auth_method",
    "resume_fallback_new", "mcp_servers", "env_names", "visible_paths",
    "sandbox", "script", "script_file", "app", "settle_s", "worktree",
    "terminal", "decision_gate", "session_items", "session_replay",
    "tool_approval", "computer_use", "fallback_endpoints", "provider",
    "supply_weight", "supply_max_inflight", "new_chat_keys",
}
_CLI_TYPES = {"cli", "hermes", "command"}
_DRIVER_TYPES = _CLI_TYPES | {
    "http", "mailbox", "api", "shell", "acp", "orca", "scripted",
    "desktop", "gui", "computer_use", "openai_agents", "agents_sdk"}

_JSON_CONFIGS = ("limits.json", "agents.json", "frozen.json",
                 "runtime.json", "life.json", "models.json",
                 "providers.json", "scheduler.json", "selfheal.json",
                 "actions.json", "model-limits.json", "rateplan.json",
                 "webhooks.json")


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
    if (u.username or u.password) and not (
            "${" in (u.username or "") or "${" in (u.password or "")):
        return "URL 内嵌凭据（明文密钥不进配置，改走 secrets.env）"
    return ""


def _is_reference(value: str) -> bool:
    """密钥引用形状（${VAR} / $VAR / env:VAR / secret:VAR / 空）不是明文。"""
    v = value.strip()
    return (not v or v.startswith("${") and v.endswith("}")
            or v.startswith("env:")
            or v.startswith("secret:")
            or bool(re.fullmatch(r"\$[A-Z_][A-Z0-9_]*", v)))


_ENV_REF_RE = re.compile(
    r"\$(?:\{[A-Z_][A-Z0-9_]*\}|[A-Z_][A-Z0-9_]*)"
    r"|env:[A-Z_][A-Z0-9_]*"
    r"|secret:[A-Z_][A-Z0-9_]*")


def _has_env_reference(value: str) -> bool:
    return bool(_ENV_REF_RE.search(value))


def _secret_literal_problem(where: str, key: str, value) -> str:
    if not isinstance(value, str):
        return ""
    # 先遮蔽环境引用，避免“真实密钥后拼 $VAR”在提前豁免时漏检；
    # 纯引用模板（如 Bearer ${TOKEN}）遮蔽后也不会命中字面密钥形状。
    masked = _ENV_REF_RE.sub("", value)
    if _SECRET_LITERAL.search(masked):
        return f"{where}: {key} 含明文密钥形状（改走 secrets.env / *_env 引用）"
    if key.endswith("_ref") and re.fullmatch(r"[A-Z_][A-Z0-9_]*", value.strip()):
        return ""  # 裸环境变量名引用（outbound_webhook 等通道的显式引用形态）
    if _SENSITIVE_NAME.search(key) and not (
            _is_reference(value) or _has_env_reference(value)):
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
_LIMITS_STRUCTURAL_EXTRA = {
    "mode", "models.paid_allow", "concurrency.max_concurrent",
    "unit.budget_soft_ratio", "unit.depth_override"}


def _known_limit_error(lim, dotted: str, value) -> str | None:
    try:
        lim._validate(dotted, value)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（校验失败即问题本身，收集报告）
        return f"config/limits.json: {dotted} 非法：{exc}"
    return None


def _role_cap_limit_error(dotted: str, value) -> str | None:
    if dotted.startswith("concurrency.role_caps.") and (
            not _is_num(value) or int(value) != value or value < 1):
        return f"config/limits.json: {dotted} 必须是正整数"
    return None


def _structural_scalar_limit_error(dotted: str, value) -> str | None:
    if dotted in _LIMITS_STRUCTURAL_BOOL and not isinstance(value, bool):
        return f"config/limits.json: {dotted} 必须是布尔"
    if dotted in _LIMITS_STRUCTURAL_NONNEG and (
            not _is_num(value) or value < 0):
        return f"config/limits.json: {dotted} 必须是非负数"
    if dotted in _LIMITS_STRUCTURAL_POSITIVE and (
            not _is_num(value) or value <= 0):
        return (f"config/limits.json: {dotted} 必须是正数"
                "（0 不是不限量）")
    return None


def _structural_mode_paid_error(dotted: str, value) -> str | None:
    if dotted == "mode" and (
            not isinstance(value, str) or not value.strip()):
        return "config/limits.json: mode 必须是非空字符串"
    if dotted == "models.paid_allow" and not (
            isinstance(value, list)
            and all(isinstance(x, str) for x in value)):
        return "config/limits.json: models.paid_allow 必须是字符串数组"
    return None


def _structural_numeric_depth_error(dotted: str, value) -> str | None:
    if dotted == "concurrency.max_concurrent" and not (
            value == "auto" or (_is_num(value) and value >= 1)):
        return ("config/limits.json: concurrency.max_concurrent "
                "必须是 \"auto\" 或正数")
    if dotted == "unit.budget_soft_ratio" and not (
            _is_num(value) and 0 <= value <= 1):
        return "config/limits.json: unit.budget_soft_ratio 必须在 0..1"
    if dotted == "unit.depth_override" and not isinstance(value, list):
        return "config/limits.json: unit.depth_override 必须是数组"
    return None


def _structural_special_limit_error(dotted: str, value) -> str | None:
    error = _structural_mode_paid_error(dotted, value)
    if error is not None:
        return error
    return _structural_numeric_depth_error(dotted, value)


def _structural_limit_error(dotted: str, value) -> str | None:
    error = _structural_scalar_limit_error(dotted, value)
    if error is not None:
        return error
    return _structural_special_limit_error(dotted, value)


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
                  | _LIMITS_STRUCTURAL_EXTRA)
    for dotted, value in _flatten(raw):
        if dotted in known:
            error = _known_limit_error(LIM, dotted, value)
            if error:
                problems.append(error)
            continue
        role_error = _role_cap_limit_error(dotted, value)
        if role_error is not None:
            problems.append(role_error)
            continue
        if dotted.startswith("concurrency.role_caps."):
            continue
        if dotted not in structural:
            problems.append(
                f"config/limits.json: 未知键 {dotted}（拼错的旋钮不会生效）")
            continue
        error = _structural_limit_error(dotted, value)
        if error:
            problems.append(error)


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


def _validate_provider_refs(providers: dict, table: dict,
                            problems: list[str]) -> None:
    for key in ("default", "egress"):
        ref = providers.get(key)
        if ref and ref not in table:
            problems.append(
                f"config/providers.json: {key} 指向未声明 provider {ref!r}")


def _validate_provider_endpoint(where: str, spec: dict,
                                problems: list[str]) -> None:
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


def _validate_provider_limits(where: str, spec: dict,
                              problems: list[str]) -> None:
    if "priority" in spec and not _is_num(spec["priority"]):
        problems.append(f"{where}.priority 必须是数字")
    if "models" in spec and not isinstance(spec["models"], list):
        problems.append(f"{where}.models 必须是数组")


def _validate_provider_spec(name: str, spec, problems: list[str]) -> None:
    where = f"config/providers.json: providers.{name}"
    if not isinstance(spec, dict):
        problems.append(f"{where} 必须是对象")
        return
    _validate_provider_endpoint(where, spec, problems)
    _validate_provider_limits(where, spec, problems)


def _validate_providers(providers, problems: list[str]) -> None:
    if not isinstance(providers, dict):
        problems.append("config/providers.json: 顶层必须是对象")
        return
    table = providers.get("providers")
    if not isinstance(table, dict) or not table:
        problems.append("config/providers.json: providers 缺失或为空")
        return
    _validate_provider_refs(providers, table, problems)
    for name, spec in table.items():
        _validate_provider_spec(name, spec, problems)


def _validate_life_bool_fields(life: dict, problems: list[str]) -> None:
    for key in ("auto_integrate", "sandbox", "smoke_hermes"):
        if key in life and not isinstance(life[key], bool):
            problems.append(f"config/life.json: {key} 必须是布尔")


def _validate_life_string_list_fields(life: dict,
                                      problems: list[str]) -> None:
    for key in ("allowed_paths", "allowed_absolute", "implement_toolsets",
                "muted_findings"):
        if key in life and not (
                isinstance(life[key], list)
                and all(isinstance(x, str) for x in life[key])):
            problems.append(f"config/life.json: {key} 必须是字符串数组")


def _validate_life_nonneg_fields(life: dict, problems: list[str]) -> None:
    for key in ("max_integrations_per_day", "implement_timeout",
                "implement_operator_timeout", "audit_timeout",
                "max_attempts_per_day", "retry_after_hours",
                "muted_ttl_hours"):
        if key in life and (not _is_num(life[key]) or life[key] < 0):
            problems.append(f"config/life.json: {key} 必须是非负数")


def _validate_life_risk_policy(life: dict, problems: list[str]) -> None:
    risk = life.get("risk_policy")
    if risk is None:
        return
    if not isinstance(risk, dict):
        problems.append("config/life.json: risk_policy 必须是对象")
        return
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


def _validate_life(life, problems: list[str]) -> None:
    if not isinstance(life, dict):
        problems.append("config/life.json: 顶层必须是对象")
        return
    if life.get("gateway_url"):
        why = _url_problem(life["gateway_url"])
        if why:
            problems.append(f"config/life.json: gateway_url {why}")
    _validate_life_bool_fields(life, problems)
    _validate_life_string_list_fields(life, problems)
    _validate_life_nonneg_fields(life, problems)
    _validate_life_risk_policy(life, problems)


def _validate_webhooks(raw, problems: list[str]) -> None:
    """出站 webhook 配置：非法 URL/明文密钥/未知事件/越界参数 fail-closed。

    校验规则的唯一实现是 gateways.external.outbound_webhook.validate_config
    （运行时加载复用同一份），这里只做前缀补全与导入失败的显式报错。
    """
    try:
        from agent_stack.gateways.external.outbound_webhook import (
            validate_config)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（校验器不可用本身要报，不假装通过）
        problems.append(f"config/webhooks.json: 校验器不可用：{exc}")
        return
    for problem in validate_config(raw):
        problems.append(f"config/webhooks.json: {problem}")


def _validate_agent_refs(agents: dict, drivers: dict,
                         problems: list[str]) -> None:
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


def _validate_driver_headers(where: str, opts: dict,
                             problems: list[str]) -> None:
    headers = opts.get("headers")
    if headers is None:
        return
    if not isinstance(headers, dict):
        problems.append(f"{where}.headers 必须是对象")
        return
    for hkey, hval in headers.items():
        if not isinstance(hval, str):
            problems.append(f"{where}.headers.{hkey} 必须是字符串")
            continue
        why = _secret_literal_problem(f"{where}.headers", str(hkey), hval)
        if why:
            problems.append(why)


def _driver_type_endpoint_shell(where: str, typ: str, opts: dict,
                                drivers: dict, problems: list[str]) -> None:
    """校验驱动类型、HTTP endpoint 与 shell 引用的已声明驱动。"""
    if typ not in _DRIVER_TYPES:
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


def _driver_credentials(where: str, opts: dict,
                       problems: list[str]) -> None:
    """校验 api_key_env 形态与各明文字段是否为可疑密钥字面量。"""
    key_env = opts.get("api_key_env")
    if key_env and not (isinstance(key_env, str)
                        and _ENV_NAME.match(key_env)):
        problems.append(
            f"{where}.api_key_env 必须是环境变量名（实际 {key_env!r}）")
    for field in ("api_key", "key", "token", "password", "secret"):
        why = _secret_literal_problem(where, field, opts.get(field))
        if why:
            problems.append(why)


def _driver_numeric_options(where: str, opts: dict,
                            problems: list[str]) -> None:
    """timeout_s/poll_s 若出现必须为正数。"""
    for key in ("timeout_s", "poll_s"):
        if key in opts and (not _is_num(opts[key]) or opts[key] <= 0):
            problems.append(f"{where}.{key} 必须是正数")


def _validate_driver_options(name: str, raw, drivers: dict,
                             problems: list[str]) -> None:
    where = f"config/agents.json: drivers.{name}"
    opts = {"type": raw} if isinstance(raw, str) else raw
    if not isinstance(opts, dict):
        problems.append(f"{where} 必须是对象或类型字符串")
        return
    typ = str(opts.get("type") or name).strip().lower()
    _driver_type_endpoint_shell(where, typ, opts, drivers, problems)
    _driver_credentials(where, opts, problems)
    _validate_driver_headers(where, opts, problems)
    _driver_numeric_options(where, opts, problems)


def _validate_mcp_servers(agents: dict, problems: list[str]) -> None:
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


def _validate_agents(agents, problems: list[str]) -> None:
    if not isinstance(agents, dict):
        problems.append("config/agents.json: 顶层必须是对象")
        return
    drivers = agents.get("drivers") or {}
    if not isinstance(drivers, dict) or not drivers:
        problems.append("config/agents.json: drivers 缺失或为空")
        drivers = {}
    _validate_agent_refs(agents, drivers, problems)
    for name, raw in drivers.items():
        _validate_driver_options(name, raw, drivers, problems)
    _validate_mcp_servers(agents, problems)

def _canonical_config_name(name: str) -> str:
    if name.endswith(".example.json"):
        return name[:-len(".example.json")] + ".json"
    return name


def _walk_config_leaves(value: object, path: tuple[str, ...] = ()):
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            # 下划线键是文档/注释面（_说明、_comment、_default 等），
            # 不参与结构、密钥与引用扫描。
            if key_text.startswith("_"):
                continue
            yield from _walk_config_leaves(child, path + (key_text,))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk_config_leaves(child, path + (str(index),))
    else:
        yield path, value


def _validate_generic_config_leaves(name: str, data: object,
                                   problems: list[str]) -> None:
    for path, value in _walk_config_leaves(data):
        if not isinstance(value, str):
            continue
        key = path[-1] if path else ""
        where = f"config/{name}: {'.'.join(path) or '<root>'}"
        stripped = value.strip()
        if key.endswith("_env") or key in {
                "secret_env", "token_env", "api_key_env", "key_env"}:
            if stripped and not _ENV_NAME.match(stripped):
                problems.append(
                    f"{where}: 环境变量名非法（实际 {stripped!r}）")
            continue
        is_url_field = (
            key.lower() == "url"
            or key.lower().endswith("_url")
            or key.lower() == "endpoint")
        if is_url_field and stripped:
            url_problem = _url_problem(stripped)
            if url_problem:
                problems.append(f"{where}: {url_problem}")
        if _SENSITIVE_NAME.search(key):
            secret_problem = _secret_literal_problem(where, key, value)
            if secret_problem:
                problems.append(secret_problem)


def _validate_model_provenance(cfg_dir: Path,
                               problems: list[str]) -> None:
    problems.extend(MP.check_manifest(cfg_dir))


def _load_json_configs(cfg_dir: Path,
                       problems: list[str]) -> dict[str, object]:
    parsed: dict[str, object] = {}
    for path in sorted(cfg_dir.glob("*.json")):
        name = path.name
        try:
            parsed[name] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"config/{name}: JSON 不可解析：{exc}")
    return parsed


def _validate_json_object_shapes(parsed: dict[str, object],
                                 problems: list[str]) -> None:
    for name, data in parsed.items():
        if name != "frozen.json" and not isinstance(data, dict):
            problems.append(f"config/{name}: 顶层必须是对象")


def _validate_agents_schema_version(agents, problems: list[str]) -> None:
    # schema_version 形状/版本上限（_validate_agents 未覆盖）：
    # 高于本版支持的版本运行时会拒绝加载，validate 先点名。
    if not isinstance(agents, dict):
        return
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


def _validate_config_schema_files(cfg_dir: Path,
                                   parsed: dict[str, object],
                                   problems: list[str]) -> None:
    # 可选 schema 校验：config/schemas/<名>.schema.json 存在才校验，
    # 不存在行为与此前一致。schema 文件本身坏也要报，不静默跳过。
    schema_dir = cfg_dir / "schemas"
    if not schema_dir.is_dir():
        return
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


def _validate_secret_permissions(root: Path | None,
                                 problems: list[str]) -> None:
    # secrets 权限纳入校验（此前 secret_permission_issues 无人调用）。
    try:
        from agent_stack import config as CFG
        problems.extend(
            f"secrets 权限：{issue}"
            for issue in CFG.secret_permission_issues(root))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（权限体检不可用也要报）
        problems.append(f"secrets 权限体检不可用：{exc}")


def validate(root: Path | None = None) -> list[str]:
    """返回问题列表（空 = 通过）。每条点名文件与原因。

    缺失的可选配置不是错误，**存在但坏**才是：坏 JSON、未知键、
    非法枚举、明文密钥、secrets 权限过宽逐条点名，不静默回落。
    """
    problems: list[str] = []
    cfg_dir = _config_dir(root)
    parsed = _load_json_configs(cfg_dir, problems)
    _validate_json_object_shapes(parsed, problems)
    for name, data in parsed.items():
        _validate_generic_config_leaves(name, data, problems)
        validate_table_summary(name, data, problems)

    for name, data in parsed.items():
        canonical = _canonical_config_name(name)
        if canonical == "limits.json":
            _validate_limits(data, problems)
        elif canonical == "agents.json":
            _validate_agents(data, problems)
            _validate_agents_schema_version(data, problems)
        elif canonical == "frozen.json":
            _validate_frozen(data, problems)
        elif canonical == "runtime.json":
            _validate_runtime(data, problems)
        elif canonical == "providers.json":
            _validate_providers(data, problems)
        elif canonical == "life.json":
            _validate_life(data, problems)
        elif canonical == "webhooks.json":
            _validate_webhooks(data, problems)

    manifest_exists = (cfg_dir / MP.MANIFEST_NAME).is_file()
    generated_exists = any((cfg_dir / name).is_file() for name in MP.FILES)
    if manifest_exists or generated_exists:
        _validate_model_provenance(cfg_dir, problems)
    _validate_config_schema_files(cfg_dir, parsed, problems)
    _validate_secret_permissions(root, problems)
    return problems


def _driver_opts_warnings(name: str, raw: dict) -> list[str]:
    out: list[str] = []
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
    return out


def _driver_cli_warnings(name: str, raw: dict) -> list[str]:
    out: list[str] = []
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
    return out


def _driver_type_warnings(name: str, raw: dict, typ: str,
                         *, guidance: bool = True) -> list[str]:
    out: list[str] = []
    if typ not in _DRIVER_TYPES:
        out.append(f"config/agents.json: drivers.{name} "
                   f"type={typ!r} 未知（可选 "
                   f"{sorted(_DRIVER_TYPES)}；运行时 fail-closed）")
    if typ in _CLI_TYPES:
        out.extend(_driver_cli_warnings(name, raw))
    if guidance:
        if typ == "api":
            if not str(raw.get("model") or "").strip():
                out.append(f"config/agents.json: drivers.{name} "
                           "model 为空（待选：从网关 /models "
                           "清单选一个填入）")
            if not str(raw.get("endpoint") or "").strip():
                out.append(f"config/agents.json: drivers.{name} "
                           "endpoint 为空，api 驱动无处可发")
        if typ == "http" and not str(raw.get("endpoint") or "").strip():
            out.append(f"config/agents.json: drivers.{name} "
                       "endpoint 为空，http 驱动无处可发")
    if typ == "acp":
        mode = str(raw.get("permission_mode") or "ask").strip().lower()
        if mode not in ("ask", "allow", "deny"):
            out.append(f"config/agents.json: drivers.{name} "
                       f"permission_mode={mode!r} 只认 ask/allow/deny")
        args = raw.get("args")
        if args is not None and not (
                isinstance(args, list) and all(
                    isinstance(a, str) for a in args)):
            out.append(f"config/agents.json: drivers.{name} "
                       "args 必须是字符串数组")
    if typ == "shell" and not raw.get("agent") and not raw.get("api"):
        out.append(f"config/agents.json: drivers.{name} "
                   "是 shell 但既无 agent 也无 api，"
                   "运行时拒绝起会话")
    return out


def _driver_key_warnings(name: str, key_env: str,
                         presets: dict, aliases: dict) -> list[str]:
    out: list[str] = []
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
    return out


def _driver_warnings(name: str, raw, presets: dict, aliases: dict,
                    *, guidance: bool = True) -> list[str]:
    if isinstance(raw, str):
        return []  # 字符串简写 = {"type": raw}，合法形状
    if not isinstance(raw, dict):
        return [f"config/agents.json: drivers.{name} "
                "必须是对象或类型字符串"]
    out = _driver_opts_warnings(name, raw)
    typ = str(raw.get("type") or name).strip().lower()
    out.extend(_driver_type_warnings(name, raw, typ, guidance=guidance))
    key_env = str(raw.get("api_key_env") or "")
    out.extend(_driver_key_warnings(name, key_env, presets, aliases))
    return out


def _role_warnings(roles: dict) -> list[str]:
    out: list[str] = []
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


def _agent_file_warnings(path: Path, where: str, presets: dict,
                        aliases: dict, *, include_schema: bool) -> list[str]:
    """Return soft shape warnings for one active or example agents file."""
    try:
        agents = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（坏 JSON 由 validate 点名，警告层不重复）
        return []
    if not isinstance(agents, dict):
        return []
    out: list[str] = []
    if include_schema and "schema_version" not in agents:
        from agent_stack.agents.shell import AGENTS_SCHEMA_VERSION
        out.append(
            f"{where}: 无 schema_version（旧格式，按 "
            f"{AGENTS_SCHEMA_VERSION} 兼容读取）；跑 "
            "scripts/bootstrap.py --upgrade 迁移到当前格式")
    for key in sorted(set(agents) - _AGENTS_TOP_KEYS):
        out.append(f"{where}: 未知顶层字段 {key!r}"
                   "（没人读，大概率拼错或放错层级）")
    drivers = agents.get("drivers")
    if isinstance(drivers, dict):
        for name in sorted(drivers):
            out.extend(_driver_warnings(
                name, drivers[name], presets, aliases,
                guidance=include_schema))
    roles = agents.get("roles")
    if isinstance(roles, dict):
        out.extend(_role_warnings(roles))
    return [message.replace("config/agents.json", where) for message in out]


def warnings(root: Path | None = None) -> list[str]:
    """Soft agent-config shape warnings (empty = no warnings).

    The active ``agents.json`` is checked with migration guidance; the tracked
    ``agents.example.json`` template is checked for driver/role shape but not
    asked to carry the active schema migration.  Hard JSON, secret, reference
    and provenance failures remain in :func:`validate`.
    """
    cfg_dir = _config_dir(root)
    try:
        from agent_stack.gateways.model import external_gateway
        presets, aliases = external_gateway.PRESETS, \
            external_gateway.KEY_ENV_ALIASES
    except Exception:  # noqa: swallow（预设表不可用时跳过密钥名口径检查）
        presets, aliases = {}, {}

    out: list[str] = []
    # webhooks 未知字段警告独立于 agents.json 是否存在。
    wh_path = cfg_dir / "webhooks.json"
    if wh_path.is_file():
        try:
            wh_raw = json.loads(wh_path.read_text(encoding="utf-8"))
            from agent_stack.gateways.external.outbound_webhook import (
                config_warnings)
            out.extend(f"config/webhooks.json: {w}"
                       for w in config_warnings(wh_raw))
        except (OSError, ValueError):  # noqa: swallow（坏 JSON 由 validate 点名）
            pass
    active = cfg_dir / "agents.json"
    if active.is_file():
        out.extend(_agent_file_warnings(
            active, "config/agents.json", presets, aliases,
            include_schema=True))
    example = cfg_dir / "agents.example.json"
    if example.is_file():
        out.extend(_agent_file_warnings(
            example, "config/agents.example.json", presets, aliases,
            include_schema=False))
    return out

def _flatten(obj: dict, prefix: str = ""):
    for key, value in obj.items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            yield from _flatten(value, dotted)
        else:
            yield dotted, value


def _load_show_agents(cfg_dir: Path) -> tuple[object, list[str]]:
    """读取 agents.json；缺失/不可解析时返回空配置与回落说明行。"""
    agents_path = cfg_dir / "agents.json"
    if not agents_path.is_file():
        return {}, ["  agents.json: 缺失（默认 CLI 驱动；"
                    "复制 config/agents.example.json 可改）"]
    try:
        agents = json.loads(agents_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"  agents.json: 不可解析（{exc}）——驱动回落 CLI"]
    return agents, []


def _agents_summary_lines(agents: dict) -> list[str]:
    """agents.json 有效非空时的 schema/default/driver/mcp 摘要行。"""
    lines: list[str] = []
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
    return lines


def _limits_summary_lines() -> list[str]:
    """limits 旋钮摘要；观测面取数失败时返回不可用说明（不崩 show）。"""
    try:
        from agent_stack import limits as LIM
        values = LIM.all_values()
        return [
            f"  autonomy   : enabled={values.get('autonomy.enabled')} "
            f"(install 默认不开启服务，--with-autonomy opt-in)",
            f"  limits 模式: {values.get('mode') or '(默认)'}",
        ]
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（show 是观测面，limits 不可用标注不崩）
        return [f"  limits     : 不可用（{exc}）"]


def show(root: Path | None = None) -> str:
    root = root or stack_root()
    lines = ["agent-stack 生效配置（密钥只报有无）",
             f"  stack_root : {root}"
             + ("  (AGENT_STACK_ROOT)" if os.environ.get(
                 "AGENT_STACK_ROOT") else "  (文件位置推导)"),
             f"  home       : {home()}",
             f"  life_dir   : {life_dir()}"]
    cfg_dir = _config_dir(root)
    agents, agent_notice = _load_show_agents(cfg_dir)
    lines.extend(agent_notice)
    if isinstance(agents, dict) and agents:
        lines.extend(_agents_summary_lines(agents))
    lines.extend(_limits_summary_lines())
    private = cfg_dir / "private"
    secrets = private / "secrets.env"
    lines.append(f"  secrets.env: {'存在' if secrets.is_file() else '缺失'}"
                 f"（{secrets}，值不显示）")
    problems = validate(root)
    lines.append(f"  validate   : {'通过' if not problems else problems}")
    for warning in warnings(root):
        lines.append(f"  ⚠ {warning}")
    lines.append("  提示：config explain [旋钮] 看生效域；"
                 "config profile [starter|balanced|research] 看场景对照")
    return "\n".join(lines)


#: 场景预设解释器（只读，绝不写 config/limits.json——它在冻结区）。
#: 每项: (中文名, 生效域, 说明, {starter, balanced, research})
_KNOBS: dict[str, tuple[str, str, str, dict[str, object]]] = {
    "models.free_only": ("免费模型优先", "选模策略（全局）",
                         "只选免费模型；复杂任务要更强模型时关掉并配好密钥",
                         {"starter": True, "balanced": False,
                          "research": False}),
    "attempt_budget.pacing": ("预算节奏", "attempt 账本调度",
                              "按预算余量调节尝试节奏，防前期烧光额度",
                              {"starter": False, "balanced": True,
                               "research": True}),
    "unit.dynamic_budget": ("动态预算", "Unit 树规划",
                            "由真实 calls/tokens/时长推导上限，0=不设固定树深",
                            {"starter": True, "balanced": True,
                             "research": True}),
    "unit.require_independent_checker": ("独立检查器", "仅 direct 模式",
                                         "standard/full 已硬编码跨家族盲审；"
                                         "此开关只控制 direct 模式是否也要求独立审查",
                                         {"starter": False, "balanced": False,
                                          "research": True}),
    "unit.max_repair": ("单 Unit 修复上限", "E1/C3 返工",
                        "客观验收失败后的有界修复轮次，超次升级治理",
                        {"starter": 3, "balanced": 3, "research": 4}),
    "unit.topic_max_calls": ("单 Topic 调用上限", "全局硬预算",
                             "一个目标累计 agent 会话次数上限",
                             {"starter": 1500, "balanced": 3000,
                              "research": 6000}),
    "concurrency.system_budget_mb": ("并发内存预算", "容量准入",
                                     "按实测会话峰值折算并发槽位，4GB 设备默认",
                                     {"starter": 2048, "balanced": 4096,
                                      "research": 4096}),
    "autonomy.enabled": ("自主提案开关", "自治循环",
                         "开关为 True ≠ 服务已启动；服务启停另看 systemd",
                         {"starter": False, "balanced": False,
                          "research": True}),
    "defer_when_user_busy": ("用户活跃时推迟", "调度优先级",
                             "检测到用户活动时把重活让位",
                             {"starter": True, "balanced": True,
                              "research": True}),
}
PROFILES: dict[str, str] = {
    "starter": "零成本上手：免费模型、保守预算、不启自主提案",
    "balanced": "日常交付：放开模型档位、启用预算节奏与并发预算",
    "research": "高质量探索：direct 也要求独立审查、更高修复与调用上限",
}


def _limits_values() -> dict:
    try:
        from agent_stack import limits as LIM
        return LIM.all_values()
    except Exception:  # noqa: BLE001  # noqa: swallow（观测面不可用时标注不崩）
        return {}


def explain(knob: str | None = None, *, as_json: bool = False) -> str | None:
    """解释旋钮的当前值、生效域与适用档位；未知旋钮返回 None。"""
    if knob and knob not in _KNOBS:
        return None
    cur = _limits_values()
    keys = [knob] if knob else list(_KNOBS)
    if as_json:
        return json.dumps({
            "contract": "config-explain/v1",
            "knobs": {k: {"current": cur.get(k), "label": _KNOBS[k][0],
                          "scope": _KNOBS[k][1], "desc": _KNOBS[k][2],
                          "profiles": _KNOBS[k][3]} for k in keys},
        }, ensure_ascii=False, indent=1)
    lines = ["旋钮生效域解释（只读；改配置后跑 agent-stack config validate）"]
    for k in keys:
        label, scope, desc, presets = _KNOBS[k]
        lines.append(f"  {k} = {cur.get(k, '(未设)')}   [{label}]")
        lines.append(f"    生效域：{scope}")
        lines.append(f"    说明：{desc}")
        lines.append("    档位：" + " / ".join(
            f"{n}={presets[n]}" for n in PROFILES))
    return "\n".join(lines)


def profile(name: str | None = None, *, as_json: bool = False) -> str | None:
    """场景预设与当前配置的差异对照（只读，输出建议不落盘）。"""
    if name and name not in PROFILES:
        return None
    cur = _limits_values()
    if not name:
        if as_json:
            return json.dumps({"contract": "config-profile/v1",
                               "profiles": PROFILES},
                              ensure_ascii=False, indent=1)
        return "\n".join(
            ["场景预设（只读对照，用 agent-stack config profile <name> 看差异）"]
            + [f"  {n:9s} {desc}" for n, desc in PROFILES.items()])
    diff = {k: {"current": cur.get(k), "recommended": meta[3][name]}
            for k, meta in _KNOBS.items()
            if cur.get(k) != meta[3][name]}
    if as_json:
        return json.dumps({"contract": "config-profile/v1",
                           "profile": name, "diff": diff},
                          ensure_ascii=False, indent=1)
    lines = [f"预设 {name}：{PROFILES[name]}", f"  与当前配置不同的旋钮：{len(diff)} 项"]
    for k, d in diff.items():
        lines.append(f"    {k}: {d['current']} → {d['recommended']}"
                     f"（{_KNOBS[k][0]}，{_KNOBS[k][1]}）")
    lines.append("  只读建议：编辑 config/limits.json 后跑 agent-stack config validate")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "show"
    if cmd == "validate":
        strict = "--strict" in args[1:]
        problems = validate()
        warns = warnings()
        if strict:
            problems = problems + warns  # 发布前闸：警告也算失败
        else:
            for w in warns:
                print(f"⚠ {w}")
        if problems:
            for p in problems:
                print(f"✗ {p}")
            return 1
        print("✓ 配置校验通过" + ("（strict）" if strict else ""))
        return 0
    if cmd == "warnings":
        for warning in warnings():
            print(f"⚠ {warning}")
        return 0
    if cmd == "show":
        print(show())
        return 0
    if cmd in ("explain", "profile"):
        fn = explain if cmd == "explain" else profile
        target = next((a for a in args[1:] if not a.startswith("--")), None)
        as_json = "--json" in args[1:]
        out = fn(target, as_json=as_json)
        if out is None:
            print(f"未知{'旋钮' if cmd == 'explain' else '预设'}：{target}"
                  f"（agent-stack config {cmd} 列出全部）")
            return 2
        print(out)
        return 0
    print("用法: agent-stack config validate[--strict]|warnings|show|"
          "explain [旋钮]|profile [预设]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
