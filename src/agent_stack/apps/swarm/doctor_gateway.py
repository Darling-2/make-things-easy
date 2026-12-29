"""swarm doctor 模型 gateway/magpie 配置一致性面（自 doctor.py 拆出）。"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit

from agent_stack.runtime.paths import config_dir as _paths_config_dir
from agent_stack.store.session_items import (
    DEFAULT_MAX_BYTES, DEFAULT_MAX_ITEMS, DEFAULT_MAX_SESSIONS,
    SESSION_COUNTER_KEYS)
from agent_stack.store.topic import TopicStore
from agent_stack.apps.swarm.doctor_support import (
    _warnings_switch_config, _warnings_otel, _warnings_orca_hermes,
    _warnings_misc_switches, _warnings_a2a, _warnings_trigger_sources,
    _warnings_ledger_error_tail, _endpoint_desc, _credential_desc,
    _dep_otel_desc, _render_a2a, _render_trigger_row,
    _render_trigger_ledger_line, _ledger_rotation_desc, _dist_text,
    _ledger_decision_extra, _ledger_denial_trend_extra, _ledger_arch_desc,
    _render_session_items, _render_performance, _render_history_lines,
    _render_trend_header, _render_trend_level_lines,
    _render_trend_warnings_lines, _render_trend_slow_lines,
    _render_trend_alert_lines, _export_number, _export_csv_cell,
)

from agent_stack.apps.swarm.doctor_shared import (
    _TRUTHY, _PANEL_MODES, _MAX_TOPICS_SCAN, LEDGER_SCAN_WINDOW, LEDGER_WARN_BYTES, LEDGER_WARN_LINES, PERF_WARN_MS, _PERF_WARN_MS_MAX, SNAPSHOT_SCHEMA_VERSION, _BUILTIN_ARCHIVE_SUFFIX, _ARCHIVE_SUFFIX, _raw, _truthy, _config_path,
)

from agent_stack.apps.swarm.doctor_gateway_providers import (
    _ENV_NAME_RE, _GATEWAY_PRESETS, _KNOWN_DRIVER_TYPES,
    _endpoint_base_key, _endpoint_state, _expand_injected_path,
    _gateway_config_file, _gw_issue, _plaintext_secret_fields,
    _provider_routes, _provider_rows, _secret_file_state,
    _secret_presence,
)

def _adr_entry(drivers: dict, name: str) -> dict:
    raw = drivers.get(name)
    if isinstance(raw, str):
        return {"type": raw}
    return raw if isinstance(raw, dict) else {}


def _adr_ref_name(ref) -> str:
    if isinstance(ref, str):
        return ref.strip()
    if isinstance(ref, dict):
        return str(ref.get("driver") or "").strip()
    return ""


def _adr_selected_closure(drivers: dict, default: str,
                          roles: dict) -> set[str]:
    selected: set[str] = set()
    queue = [n for n in [default, *roles.values()] if n]
    while queue:
        name = queue.pop()
        if name in selected or name not in drivers:
            continue
        selected.add(name)
        entry = _adr_entry(drivers, name)
        if str(entry.get("type") or name).strip().lower() == "shell":
            for field in ("agent", "api"):
                target = _adr_ref_name(entry.get(field))
                if target:
                    queue.append(target)
    return selected


def _adr_parse_roles(data: dict, drivers: dict, issues: list[dict],
                     summary: dict) -> tuple[dict, dict]:
    roles_raw = data.get("roles")
    roles: dict[str, str] = {}
    role_opts: dict[str, dict] = {}
    if roles_raw is not None and not isinstance(roles_raw, dict):
        _gw_issue(issues, "agents_roles_shape", "warn",
                  "agents.json roles 不是对象（运行时当空表）",
                  "roles 写 {角色: 驱动名或 {driver, …}}", "agents")
    elif isinstance(roles_raw, dict):
        for role, ref in roles_raw.items():
            if isinstance(ref, str):
                name = ref.strip()
                opts = {}
            elif isinstance(ref, dict):
                name = str(ref.get("driver") or "").strip()
                opts = {k: v for k, v in ref.items()
                        if k != "driver"}
            else:
                name, opts = "", {}
                _gw_issue(issues, "agents_role_ref_shape", "warn",
                          f"agents.json roles.{role} 引用形状非法",
                          "写驱动名字符串或 {driver: 名字} 对象",
                          "agents")
            if name:
                roles[str(role)] = name
                if opts:
                    role_opts[str(role)] = opts
                if name not in drivers and name not in (
                        "cli", "hermes", "command"):
                    _gw_issue(issues, "agents_role_missing",
                              "error",
                              f"agents.json roles.{role} 指向未"
                              f"声明驱动 {name}",
                              "补声明该驱动或改角色引用", "agents")
    summary["roles"] = roles
    return roles, role_opts


def _adr_role_overrides(role_opts: dict, roles: dict, env: dict,
                        issues: list[dict]) -> list[dict]:
    overrides: list[dict] = []
    for role, opts in sorted(role_opts.items()):
        override_issues: list[dict] = []
        endpoint = None
        if "endpoint" in opts:
            endpoint, _key, problems = _endpoint_state(
                opts.get("endpoint"), kind="agent_openai")
            for code, level, message, remedy in problems:
                _gw_issue(override_issues, code, level,
                          f"roles.{role} 覆盖 {message}", remedy,
                          f"role:{role}")
        key_env = str(opts.get("api_key_env") or "").strip() \
            if isinstance(opts.get("api_key_env"), str) else ""
        if key_env and not _raw(env, key_env):
            _gw_issue(override_issues, "agent_credential_missing",
                      "warn",
                      f"roles.{role} 覆盖 api_key_env={key_env} "
                      "但进程 env 未设置（驱动只读进程 env，"
                      "不读密钥文件）",
                      "在进程 env 设置该变量", f"role:{role}")
        plain = _plaintext_secret_fields(opts)
        if plain:
            _gw_issue(override_issues,
                      "plaintext_secret_in_config", "error",
                      f"roles.{role} 覆盖含明文凭据字段 "
                      f"{', '.join(plain)}（值不回显）",
                      "凭据改走 api_key_env", f"role:{role}")
        overrides.append({
            "role": role, "driver": roles.get(role),
            "endpoint": endpoint,
            "api_key_env": key_env or None,
            "api_key_set": bool(_raw(env, key_env))
            if key_env else None,
            "issues": override_issues})
        issues.extend(override_issues)
    return overrides


def _adr_driver_base(name: str, raw, is_selected: bool,
                     row_issues: list[dict]) -> tuple[dict, str]:
    if isinstance(raw, str):
        entry = {"type": raw}
    elif isinstance(raw, dict):
        entry = raw
    else:
        entry = {}
        _gw_issue(row_issues, "agent_driver_shape", "error",
                  f"驱动 {name} 条目不是对象/字符串",
                  "条目写 {type, endpoint, …} 对象", name)
    typ = str(entry.get("type") or name).strip().lower()
    if typ not in _KNOWN_DRIVER_TYPES:
        _gw_issue(row_issues, "agent_driver_type_unknown",
                  "error" if is_selected else "warn",
                  f"驱动 {name} type={typ!r} 未知（选中时"
                  " fail-closed 报错）",
                  "type 改 cli/http/mailbox/api/orca/"
                  "scripted/openai_agents/shell", name)
    plain = _plaintext_secret_fields(entry)
    if plain:
        _gw_issue(row_issues, "plaintext_secret_in_config",
                  "error",
                  f"驱动 {name} 配置含明文凭据字段 "
                  f"{', '.join(plain)}（值不回显）",
                  "凭据改走 api_key_env + 进程 env", name)
    headers = entry.get("headers")
    if headers is not None and not isinstance(headers, dict):
        _gw_issue(row_issues, "agent_headers_shape", "warn",
                  f"驱动 {name} headers 不是对象",
                  "headers 写 {头名: 值} 对象", name)
    return entry, typ


def _adr_driver_endpoint(name: str, typ: str, entry: dict,
                         is_selected: bool, row_issues: list[dict],
                         keys: dict):
    mode = None
    endpoint = None
    if typ not in ("api", "http"):
        return mode, endpoint
    mode = str(entry.get("mode") or
               ("openai" if typ == "api" else "envelope")
               ).strip().lower()
    if mode not in ("openai", "envelope"):
        _gw_issue(row_issues, "agent_mode_unknown", "warn",
                  f"驱动 {name} mode={mode!r} 不是 "
                  "openai/envelope（运行时按 envelope 发）",
                  "mode 改 openai 或 envelope", name)
    endpoint, key, problems = _endpoint_state(
        entry.get("endpoint"),
        kind="agent_openai" if mode == "openai"
        else "agent_envelope")
    keys[name] = key
    for code, level, message, remedy in problems:
        _gw_issue(row_issues, code, level,
                  f"驱动 {name} {message}", remedy, name)
    if not endpoint["set"]:
        _gw_issue(row_issues, "agent_endpoint_missing",
                  "error" if is_selected else "warn",
                  f"驱动 {name} 未声明 endpoint"
                  "（运行时当场报错）",
                  "补完整 endpoint URL", name)
    elif endpoint["scheme"] == "http" \
            and endpoint["host_kind"] in ("public_ip", "hostname"):
        _gw_issue(row_issues, "agent_endpoint_plain_http",
                  "warn",
                  f"驱动 {name} endpoint 是非回环/非私网 "
                  "http 明文",
                  "改 https，或确认是受信内网主机名", name)
    return mode, endpoint


def _adr_driver_credential(name: str, entry: dict, env: dict,
                           is_selected: bool,
                           row_issues: list[dict]) -> tuple[str, dict]:
    key_env_raw = entry.get("api_key_env")
    key_env = str(key_env_raw).strip() \
        if isinstance(key_env_raw, str) else ""
    if key_env_raw is not None and not key_env:
        _gw_issue(row_issues, "agent_key_env_shape", "warn",
                  f"驱动 {name} api_key_env 不是非空字符串",
                  "api_key_env 写环境变量名或撤掉", name)
    elif key_env and not _ENV_NAME_RE.match(key_env):
        _gw_issue(row_issues, "agent_key_env_name", "warn",
                  f"驱动 {name} api_key_env 名形状非法："
                  f"{key_env}",
                  "环境变量名只用字母/数字/下划线", name)
        key_env = ""
    credential = {"env": key_env or None,
                  "set": bool(_raw(env, key_env))
                  if key_env else None,
                  "source": "process_env" if key_env
                  and _raw(env, key_env) else "none"
                  if key_env else None}
    if key_env and not credential["set"]:
        critical = is_selected or name in (
            "magpie", "litellm", "api-model")
        _gw_issue(row_issues, "agent_credential_missing",
                  "warn" if critical else "info",
                  f"驱动 {name} api_key_env={key_env} 进程 "
                  "env 未设置（驱动只读进程 env，不读密钥"
                  "文件；请求将无 Authorization 头）",
                  "在进程 env 设置该变量（secrets.env 里有"
                  "也不算数）", name)
    return key_env, credential


def _adr_shell_refs(name: str, typ: str, entry: dict, drivers: dict,
                    row_issues: list[dict]) -> dict | None:
    if typ != "shell":
        return None
    refs: dict = {}
    for field in ("agent", "api"):
        target = _adr_ref_name(entry.get(field))
        refs[field] = target or None
        if target and target not in drivers \
                and target not in ("cli", "hermes", "command"):
            _gw_issue(row_issues, "shell_ref_missing",
                      "error",
                      f"壳 {name} {field} 指向未声明驱动 "
                      f"{target}",
                      "补声明目标驱动或改引用", name)
        elif target in drivers and str(
                _adr_entry(drivers, target).get("type") or target
                ).strip().lower() == "shell":
            _gw_issue(row_issues, "shell_nested", "error",
                      f"壳 {name} {field} 指向另一个壳 "
                      f"{target}（禁止嵌套）",
                      "壳里只放 agent/api 驱动", name)
    if not refs["agent"] and not refs["api"]:
        _gw_issue(row_issues, "shell_empty", "error",
                  f"壳 {name} 既没有 agent 也没有 api"
                  "（运行时拒绝起会话）",
                  "给壳指定 agent 或 api 驱动", name)
    elif refs["agent"] and refs["api"]:
        _gw_issue(row_issues, "shell_agent_wins", "info",
                  f"壳 {name} agent 与 api 同声明：运行时"
                  "只用 agent，api 闲置",
                  "确认闲置是有意的，否则删一侧", name)
    return refs


def _adr_driver_row(name: str, raw, drivers: dict, selected: set[str],
                    env: dict, issues: list[dict], keys: dict) -> dict:
    row_issues: list[dict] = []
    is_selected = name in selected
    entry, typ = _adr_driver_base(name, raw, is_selected, row_issues)
    mode, endpoint = _adr_driver_endpoint(
        name, typ, entry, is_selected, row_issues, keys)
    _key_env, credential = _adr_driver_credential(
        name, entry, env, is_selected, row_issues)
    refs = _adr_shell_refs(name, typ, entry, drivers, row_issues)
    row = {
        "name": name, "type": typ, "mode": mode,
        "selected": is_selected, "endpoint": endpoint,
        "model_set": bool(str(entry.get("model") or "")
                          .strip()),
        "credential": credential, "refs": refs,
        "provider_match": None,
        "endpoint_matches_provider": None,
        "endpoint_matches_route": None,
        "key_env_matches_provider": None,
        "issues": row_issues,
    }
    issues.extend(row_issues)
    return row


def _agent_driver_rows(data: dict | None, env: dict,
                       issues: list[dict]) -> tuple[dict, dict]:
    """agents.json endpoint 驱动行 + 引用一致性。

    只核 gateway 相关面：api/http endpoint 形状与 api_key_env
    进程 env 存在性（transport 只读 os.environ，不读密钥
    文件——与 provider 凭据口径不同，doctor 明说）、
    openai_agents 的 api_key_env、shell 的 agent/api 引用、
    default/roles 引用。selected = default/roles 实际会选到
    的驱动（含 shell 展开），其问题升 warn。
    """
    summary: dict = {"default": None, "roles": {}, "drivers": [],
                     "selected": [], "role_overrides": []}
    keys: dict[str, tuple | None] = {}
    if data is None:
        return summary, keys
    drivers = data.get("drivers")
    if not isinstance(drivers, dict) or not drivers:
        _gw_issue(issues, "agents_drivers_shape", "error",
                  "agents.json drivers 缺失/为空/不是对象"
                  "（运行时回落 CLI，声明的 endpoint 驱动永不"
                  "命中）",
                  "drivers 写 {名字: {type, endpoint, …}} 对象",
                  "agents")
        drivers = {}
    default_raw = data.get("default")
    default = str(default_raw).strip() \
        if isinstance(default_raw, str) else ""
    if default_raw is not None and not default:
        _gw_issue(issues, "agents_default_shape", "warn",
                  "agents.json default 不是非空字符串",
                  "default 写驱动名", "agents")
    summary["default"] = default or None
    if default and default not in drivers \
            and default not in ("cli", "hermes", "command"):
        _gw_issue(issues, "agents_default_missing", "error",
                  f"agents.json default 指向未声明驱动 {default}",
                  "补声明该驱动或改 default", "agents")
    roles, role_opts = _adr_parse_roles(data, drivers, issues, summary)
    selected = _adr_selected_closure(drivers, default, roles)
    summary["selected"] = sorted(selected)
    summary["role_overrides"] = _adr_role_overrides(
        role_opts, roles, env, issues)
    rows: list[dict] = []
    for name in drivers:
        rows.append(_adr_driver_row(
            name, drivers[name], drivers, selected, env, issues, keys))
    summary["drivers"] = rows
    return summary, keys


def _gw_duplicate_issues(issues, providers_file, agents_file, life_file):
    for label, state in (("providers.json", providers_file),
                         ("agents.json", agents_file),
                         ("life.json", life_file)):
        if state["duplicate_keys"]:
            _gw_issue(issues, "config_duplicate_keys", "warn",
                      f"{label} 含重复键 "
                      f"{', '.join(state['duplicate_keys'])}"
                      "（后写覆盖先写，一份声明被静默吞掉）",
                      "去重配置键", label)


def _gw_secret_inputs(e, base, env_injected, issues):
    # 密钥分区：private 可由 env 改址（config.private_dir 口径）
    private_raw = _raw(e, "AGENT_STACK_PRIVATE_DIR")
    if private_raw:
        private_dir = _expand_injected_path(
            private_raw, e, env_injected=env_injected)
    else:
        private_dir = base / "private"
    private_state = _secret_file_state(
        private_dir / "secrets.env" if private_dir else None)
    stack_state = _secret_file_state(base / "stack.env")
    secret_files = [("private_secrets", private_state),
                    ("stack_env", stack_state)]
    for source, state in secret_files:
        if state["error"]:
            _gw_issue(issues, "secret_file_unreadable", "warn",
                      f"密钥文件（{source}）读不出来，凭据存在性"
                      "未知",
                      "查文件权限/形状", source)
    if private_dir is None:
        _gw_issue(issues, "private_dir_unresolvable", "info",
                  "AGENT_STACK_PRIVATE_DIR 含 ~ 但注入 env 未给 "
                  "HOME，private 密钥存在性未知",
                  "注入 HOME 或写绝对路径", "private_secrets")
    return private_dir, secret_files


def _gw_life_gateway(life_file, issues):
    # life gateway_url（providers 缺失时的回落基址）
    life_data = life_file["data"] if isinstance(
        life_file["data"], dict) else None
    if life_file["exists"] and life_file["error"]:
        _gw_issue(issues, "life_config_unreadable", "warn",
                  "life.json 不可解析，gateway_url 回落默认回环",
                  "修 life.json JSON 形状", "life.json")
    elif life_file["exists"] and life_data is None:
        _gw_issue(issues, "life_config_shape", "warn",
                  "life.json 顶层不是对象，gateway_url 无从读取",
                  "life.json 写成对象", "life.json")
    life_url_raw = (life_data or {}).get("gateway_url")
    life_endpoint, life_key, life_problems = _endpoint_state(
        life_url_raw, kind="life")
    for code, level, message, remedy in life_problems:
        _gw_issue(issues, code, level, f"life gateway_url {message}",
                  remedy, "life.json")
    return life_url_raw, life_endpoint, life_key


def _gw_implicit_registry_issues(providers_file, issues) -> None:
    if providers_file["error"]:
        _gw_issue(issues, "providers_config_unreadable",
                  "error",
                  "providers.json 不可解析，运行时回落隐式 "
                  "gateway（注册表声明全部失效）",
                  "修 providers.json JSON 形状",
                  "providers.json")
    elif providers_file["exists"]:
        _gw_issue(issues, "providers_registry_fallback",
                  "warn",
                  "providers.json 为空/顶层非对象，运行时回落"
                  "隐式 gateway",
                  "补 providers 注册表或删空文件明说回落",
                  "providers.json")
    else:
        _gw_issue(issues, "providers_registry_fallback",
                  "info",
                  "providers.json 不存在，运行时回落隐式 "
                  "gateway（base 取 life gateway_url 或默认"
                  "回环）",
                  "需要多供应商时补 providers.json",
                  "providers.json")


def _gw_registry_default(reg_data: dict, issues) -> str:
    default_raw = reg_data.get("default")
    default_name = str(default_raw).strip() \
        if isinstance(default_raw, str) and default_raw.strip() \
        else "gateway"
    if default_raw is not None and not (
            isinstance(default_raw, str)
            and default_raw.strip()):
        _gw_issue(issues, "providers_default_shape", "warn",
                  "providers.json default 不是非空字符串"
                  "（运行时回落 gateway）",
                  "default 写 provider 名", "providers.json")
    return default_name


def _gw_registry_egress(reg_data: dict, issues) -> str | None:
    egress_raw = reg_data.get("egress")
    if isinstance(egress_raw, str) and egress_raw.strip():
        return egress_raw.strip()
    if egress_raw is not None and egress_raw != "":
        _gw_issue(issues, "providers_egress_shape", "warn",
                  "providers.json egress 不是非空字符串"
                  "（运行时当未声明）",
                  "egress 写 provider 名或撤掉",
                  "providers.json")
    return None


def _gw_registry(providers_file, life_url_raw, issues):
    # providers 注册表：缺失/坏/空对象时运行时回落隐式 gateway
    reg_data = providers_file["data"]
    source = "registry"
    specs: dict = {}
    default_name: str | None = None
    egress_name: str | None = None
    if not providers_file["exists"] or providers_file["error"] \
            or not isinstance(reg_data, dict) or not reg_data:
        source = "implicit_fallback"
        fallback_base = life_url_raw if isinstance(
            life_url_raw, str) and life_url_raw.strip() \
            else "http://127.0.0.1:3001/v1"
        specs = {"gateway": {"kind": "openai",
                             "base_url": fallback_base,
                             "key_env": "GATEWAY_KEY", "models": []}}
        default_name = "gateway"
        _gw_implicit_registry_issues(providers_file, issues)
    else:
        raw_providers = reg_data.get("providers")
        if isinstance(raw_providers, dict) and raw_providers:
            specs = raw_providers
        else:
            source = "invalid"
            _gw_issue(issues, "providers_registry_empty", "error",
                      "providers.json 顶层非空但 providers 缺失/"
                      "为空（运行时不回落，模型供应表为空）",
                      "补 providers 对象，或删文件走隐式回落",
                      "providers.json")
        default_name = _gw_registry_default(reg_data, issues)
        egress_name = _gw_registry_egress(reg_data, issues)
    if default_name and specs and default_name not in specs:
        _gw_issue(issues, "providers_default_missing", "error",
                  f"providers default 指向未声明的 {default_name}"
                  "（名字解析不到时无处可发）",
                  "补声明该 provider 或改 default",
                  "providers.json")
    if egress_name and egress_name not in specs:
        _gw_issue(issues, "providers_egress_missing", "error",
                  f"providers egress 指向未声明的 {egress_name}"
                  "（运行时当无出口、各家直连，与单一出口意图"
                  "相反）",
                  "补声明出口 provider 或撤 egress",
                  "providers.json")
        egress_name = None
    return source, specs, default_name, egress_name


def _gw_provider_checks(specs, e, base, env_injected, secret_files,
                        default_name, egress_name, issues):
    critical = {n for n in (default_name, egress_name, "gateway",
                            "magpie") if n}
    provider_rows, provider_keys = _provider_rows(
        specs, e, base, env_injected=env_injected,
        secret_files=secret_files, critical=critical)
    if egress_name:
        egress_row = next(r for r in provider_rows
                          if r["name"] == egress_name)
        if egress_row["role"] != "provider":
            _gw_issue(issues, "providers_egress_not_source",
                      "warn",
                      f"egress {egress_name} role="
                      f"{egress_row['role']} 不是模型源，全部请求"
                      "改发到管理器/路由器",
                      "egress 指向 role=provider 的聚合网关",
                      "providers.json")
    _provider_routes(provider_rows, egress_name, issues)
    for row in provider_rows:
        issues.extend(row["issues"])
    return provider_rows, provider_keys, {r["name"]: r for r in provider_rows}


def _gw_agents_state(agents_file, e, issues):
    # agents 驱动面
    agents_data = agents_file["data"] if isinstance(
        agents_file["data"], dict) else None
    if agents_file["exists"] and agents_file["error"]:
        _gw_issue(issues, "agents_config_unreadable", "error",
                  "agents.json 不可解析，驱动回落 CLI（声明的 "
                  "endpoint 驱动全部失效）",
                  "修 agents.json JSON 形状", "agents.json")
    elif agents_file["exists"] and agents_data is None:
        _gw_issue(issues, "agents_config_shape", "error",
                  "agents.json 顶层不是对象，驱动回落 CLI",
                  "agents.json 写成对象", "agents.json")
    agents_summary, agent_keys = _agent_driver_rows(agents_data, e, issues)
    return agents_summary, agent_keys


def _gw_cross_agent_row(row, match, provider, agent_keys, provider_keys,
                        issues):
    agent_base = _endpoint_base_key(agent_keys.get(row["name"]))
    provider_key = provider_keys.get(match)
    route_name = provider["route"]["endpoint_provider"]
    route_key = provider_keys.get(route_name)
    if agent_base is not None and provider_key is not None:
        row["endpoint_matches_provider"] = agent_base == provider_key
        if not row["endpoint_matches_provider"]:
            issue = _gw_issue(
                row["issues"], "agent_provider_endpoint_mismatch",
                "warn",
                f"驱动 {row['name']} endpoint 基址与 "
                f"provider {match} base_url 不一致（两条路"
                "发到不同网关）",
                "对齐 agents.json endpoint 与 providers.json "
                "base_url（agent 侧多 chat 补全后缀）",
                row["name"])
            issues.append(issue)
    if agent_base is not None and route_key is not None:
        row["endpoint_matches_route"] = agent_base == route_key
        if row["endpoint_matches_provider"] \
                and not row["endpoint_matches_route"]:
            issue = _gw_issue(
                row["issues"], "agent_route_endpoint_diverges",
                "info",
                f"驱动 {row['name']} 与 provider {match} "
                f"基址一致，但 provider 实际路由经 "
                f"{route_name} 出网（agent 直连、模型走出口）",
                "确认直连是有意的，否则给 provider 标 "
                "direct 或改 agent endpoint", row["name"])
            issues.append(issue)
    provider_env = provider["credential"]["key_env"]
    agent_env = row["credential"]["env"]
    if provider_env and agent_env:
        row["key_env_matches_provider"] = provider_env == agent_env
        if provider_env != agent_env:
            both_set = provider["credential"]["set"] is True \
                and row["credential"]["set"] is True
            issue = _gw_issue(
                row["issues"], "agent_provider_key_env_mismatch",
                "info" if both_set else "warn",
                f"驱动 {row['name']} api_key_env={agent_env} "
                f"与 provider {match} key_env={provider_env} "
                "名字不同"
                + ("（两侧都已设置，doctor 不比对值、无法确认"
                   "是同一凭据）" if both_set else
                   "（只设一侧时另一条路无凭据）"),
                "统一 key env 名，或确认是两把独立凭据且都已"
                "设置", row["name"])
            issues.append(issue)
        elif provider["credential"]["set"] is True \
                and row["credential"]["set"] is False:
            issue = _gw_issue(
                row["issues"], "agent_key_only_in_secret_file",
                "warn",
                f"驱动 {row['name']} 与 provider {match} 共用 "
                f"{agent_env}，但凭据只在密钥文件里：provider "
                "读得到、agent 驱动只读进程 env 读不到",
                "把该变量 export 到进程 env（systemd "
                "Environment/运行时 .env）", row["name"])
            issues.append(issue)


def _gw_cross_agents(agents_summary, agent_keys, provider_by_name,
                     provider_keys, issues):
    # provider ↔ 同名 agent 驱动互核（api-model 对 gateway）
    for row in agents_summary["drivers"]:
        if row["type"] not in ("api", "http"):
            continue
        match = row["name"] if row["name"] in provider_by_name \
            else "gateway" if row["name"] == "api-model" \
            and "gateway" in provider_by_name else None
        row["provider_match"] = match
        if not match:
            continue
        _gw_cross_agent_row(row, match, provider_by_name[match],
                            agent_keys, provider_keys, issues)


def _gw_find_gateway_url(e, secret_files):
    gateway_url_value = _raw(e, "GATEWAY_URL")
    gateway_url_source = "process_env" if gateway_url_value else None
    if not gateway_url_value:
        for source_name, state in secret_files:
            if state["gateway_url"]:
                gateway_url_value = state["gateway_url"]
                gateway_url_source = source_name
                break
    return gateway_url_value, gateway_url_source


def _gw_gateway_missing_issue(gateway_row, gateway_issues,
                              issues) -> None:
    if gateway_row is None:
        _gw_issue(gateway_issues, "gateway_provider_missing",
                  "warn",
                  "providers 注册表未声明 gateway（life/"
                  "GATEWAY_URL/api-model 指向的网关在模型供应表"
                  "里不存在）",
                  "补 gateway provider，或确认已全走其它出口",
                  "gateway")
        issues.extend(gateway_issues)


def _gw_life_url_issues(gateway_key, life_endpoint, life_key,
                        gateway_issues, issues):
    life_matches = (life_key == gateway_key
                    if life_key is not None
                    and gateway_key is not None else None)
    if life_endpoint["set"] and life_matches is False:
        issue = _gw_issue(
            gateway_issues, "life_gateway_url_mismatch", "warn",
            "life.json gateway_url 与 provider gateway base_url "
            "不一致（life 只在 providers 缺失时回落生效，当前是"
            "陈旧声明；providers 一删就会切到另一网关）",
            "对齐 life gateway_url 与 providers gateway "
            "base_url，或删 life 声明", "gateway")
        issues.append(issue)
    return life_matches


def _gw_env_url_issues(gateway_key, e, secret_files, gateway_issues,
                       issues):
    gateway_url_value, gateway_url_source = _gw_find_gateway_url(e, secret_files)
    gw_url_endpoint, gw_url_key, gw_url_problems = \
        _endpoint_state(gateway_url_value or None, kind="life")
    for code, level, message, remedy in gw_url_problems:
        issue = _gw_issue(gateway_issues, code, level,
                          f"GATEWAY_URL {message}", remedy,
                          "gateway")
        issues.append(issue)
    gw_url_matches = (gw_url_key == gateway_key
                      if gw_url_key is not None
                      and gateway_key is not None else None)
    if gw_url_endpoint["set"] and gw_url_matches is False:
        issue = _gw_issue(
            gateway_issues, "gateway_url_env_mismatch", "warn",
            "GATEWAY_URL 与 provider gateway base_url 不一致"
            "（allocator/refresh 脚本走 GATEWAY_URL，模型供应"
            "走注册表，两条路发到不同网关）",
            "对齐 GATEWAY_URL 与 providers gateway base_url",
            "gateway")
        issues.append(issue)
    return gw_url_endpoint, gateway_url_source, gw_url_matches


def _gw_key_env_issues(gateway_row, gateway_key_presence,
                       gateway_issues, issues) -> None:
    if gateway_row is None:
        return
    provider_env = gateway_row["credential"]["key_env"]
    if provider_env and provider_env != "GATEWAY_KEY":
        both_set = gateway_row["credential"]["set"] is True \
            and gateway_key_presence["set"] is True
        issue = _gw_issue(
            gateway_issues, "gateway_key_env_diverges",
            "info" if both_set else "warn",
            f"provider gateway key_env={provider_env} 与 "
            "脚本面 GATEWAY_KEY 名字不同"
            + ("（两侧都已设置，不比对值）" if both_set
               else "（只设一侧时另一条路无凭据）"),
            "统一为 GATEWAY_KEY，或确认两把独立凭据都已设置",
            "gateway")
        issues.append(issue)


def _gw_consistency(gateway_related: list, gateway_usable) -> bool | None:
    if any(i["level"] in ("warn", "error") for i in gateway_related):
        return False
    if gateway_usable is None:
        return None
    return bool(gateway_usable)


def _gw_gateway_summary(provider_by_name, provider_keys, e, secret_files,
                        life_file, life_endpoint, life_key, agent_by_name,
                        source, issues):
    # gateway 四处声明汇总
    gateway_row = provider_by_name.get("gateway")
    gateway_issues: list[dict] = []
    _gw_gateway_missing_issue(gateway_row, gateway_issues, issues)
    gateway_key = provider_keys.get("gateway")
    life_matches = _gw_life_url_issues(
        gateway_key, life_endpoint, life_key, gateway_issues, issues)
    gw_url_endpoint, gateway_url_source, gw_url_matches = \
        _gw_env_url_issues(gateway_key, e, secret_files,
                           gateway_issues, issues)
    gateway_key_presence = _secret_presence(
        e, "GATEWAY_KEY", secret_files)
    _gw_key_env_issues(gateway_row, gateway_key_presence,
                       gateway_issues, issues)
    api_model_row = agent_by_name.get("api-model")
    gateway_related = gateway_issues + (
        gateway_row["issues"] if gateway_row else []) + (
        api_model_row["issues"] if api_model_row else [])
    gateway_usable = gateway_row["route"]["usable"] \
        if gateway_row else False
    gateway_consistent = _gw_consistency(
        gateway_related, gateway_usable)
    return {
        "provider_declared": gateway_row is not None,
        "provider_source": source if gateway_row else None,
        "usable": gateway_usable,
        "route": gateway_row["route"] if gateway_row else None,
        "endpoint": gateway_row["endpoint"] if gateway_row else None,
        "credential": gateway_row["credential"] if gateway_row else None,
        "life_gateway_url": {
            "config_exists": life_file["exists"],
            "set": life_endpoint["set"], "endpoint": life_endpoint,
            "matches_provider": life_matches},
        "gateway_url": {
            "set": gw_url_endpoint["set"],
            "source": gateway_url_source,
            "endpoint": gw_url_endpoint,
            "matches_provider": gw_url_matches},
        "gateway_key": {"env": "GATEWAY_KEY",
                        **gateway_key_presence},
        "agent_driver_declared": api_model_row is not None,
        "agent_endpoint_matches_provider":
            api_model_row["endpoint_matches_provider"]
            if api_model_row else None,
        "consistent": gateway_consistent,
        "issues": gateway_issues,
    }


def _gw_magpie_checks(magpie_row, magpie_agent, provider_preset_match,
                      magpie_issues, issues):
    if magpie_row is None and magpie_agent is not None:
        issue = _gw_issue(
            magpie_issues, "magpie_agent_without_provider", "warn",
            "agents.json 声明了 magpie 驱动但 providers 注册表"
            "无 magpie（agent 路能发、模型供应表不认识 magpie "
            "伪模型）",
            "补 magpie provider（direct+dynamic），或撤 agent "
            "驱动", "magpie")
        issues.append(issue)
    if magpie_row is None:
        return
    if not magpie_row["direct"]:
        issue = _gw_issue(
            magpie_issues, "magpie_not_direct", "warn",
            "magpie provider 未标 direct：有全局 egress 时"
            "请求会被改发出口，magpie 伪模型名在出口目录里"
            "不存在会 404",
            "magpie 条目加 direct: true", "magpie")
        issues.append(issue)
    if not magpie_row["dynamic"]:
        issue = _gw_issue(
            magpie_issues, "magpie_not_dynamic", "info",
            "magpie provider 未标 dynamic（模型表按静态表"
            "判，伪模型靠显式指定 provider 才可达）",
            "确认静态模型表是有意的，否则加 dynamic: true",
            "magpie")
        issues.append(issue)
    if magpie_row["role"] != "provider":
        issue = _gw_issue(
            magpie_issues, "magpie_role_not_provider", "info",
            f"magpie role={magpie_row['role']}：不进模型源"
            "清单（管理器口径）",
            "作主要模型供应商时 role 改 provider", "magpie")
        issues.append(issue)
    if provider_preset_match is False:
        issue = _gw_issue(
            magpie_issues, "magpie_endpoint_custom", "info",
            "magpie provider endpoint 与预设 "
            "127.0.0.1:3425/v1 不同（部署改端口/地址时"
            "正常，doctor 不联网探活）",
            "确认 magpie 真监听该地址", "magpie")
        issues.append(issue)
    if magpie_agent is None:
        issue = _gw_issue(
            magpie_issues, "magpie_agent_not_declared",
            "info",
            "providers 有 magpie 但 agents.json 未声明 magpie "
            "驱动（模型路可用，agent 路未接）",
            "需要 agent 直连 magpie 时补驱动声明", "magpie")
        issues.append(issue)


def _magpie_provider_fields(row) -> dict:
    """magpie provider 行的投影字段；未声明时全 None。"""
    if row is None:
        return {"direct": None, "dynamic": None, "usable": None,
                "endpoint": None, "credential": None}
    return {
        "direct": row["direct"],
        "dynamic": row["dynamic"],
        "usable": row["route"]["usable"],
        "endpoint": row["endpoint"],
        "credential": row["credential"]}


def _magpie_agent_fields(agent) -> dict:
    """magpie 同名 agent 驱动的投影字段；未声明时全 None。"""
    if agent is None:
        return {"agent_endpoint": None, "agent_credential": None,
                "endpoint_match": None, "key_env_match": None}
    return {
        "agent_endpoint": agent["endpoint"],
        "agent_credential": agent["credential"],
        "endpoint_match": agent["endpoint_matches_provider"],
        "key_env_match": agent["key_env_matches_provider"]}


def _magpie_related_issues(row, agent, base_issues: list) -> list:
    """汇总 magpie 自身检查与 provider/agent 行内 issues。"""
    return (base_issues
            + (row["issues"] if row else [])
            + (agent["issues"] if agent else []))


def _magpie_consistency(row, agent, related: list, usable) -> bool | None:
    """provider/agent 声明与问题、可用性推出的一致性三态。"""
    if row is None and agent is None:
        return None
    if any(i["level"] in ("warn", "error") for i in related):
        return False
    if usable is None:
        return None
    return bool(usable)


def _gw_magpie_summary(provider_by_name, provider_keys, agent_by_name,
                       agent_keys, issues):
    # magpie 汇总：provider + 同名 agent 驱动 + preset 参照
    magpie_row = provider_by_name.get("magpie")
    magpie_agent = agent_by_name.get("magpie")
    magpie_issues: list[dict] = []
    _preset_state, preset_key, _preset_problems = _endpoint_state(
        _GATEWAY_PRESETS["magpie"], kind="provider_base")
    magpie_key = provider_keys.get("magpie")
    magpie_agent_base = _endpoint_base_key(agent_keys.get("magpie"))
    provider_preset_match = (magpie_key == preset_key
                             if magpie_key is not None else None)
    agent_preset_match = (magpie_agent_base == preset_key
                          if magpie_agent_base is not None else None)
    _gw_magpie_checks(magpie_row, magpie_agent, provider_preset_match,
                      magpie_issues, issues)
    magpie_related = _magpie_related_issues(
        magpie_row, magpie_agent, magpie_issues)
    magpie_usable = magpie_row["route"]["usable"] \
        if magpie_row else False
    magpie_consistent = _magpie_consistency(
        magpie_row, magpie_agent, magpie_related, magpie_usable)
    return {
        "provider_declared": magpie_row is not None,
        "agent_declared": magpie_agent is not None,
        **_magpie_provider_fields(magpie_row),
        **_magpie_agent_fields(magpie_agent),
        "provider_preset_match": provider_preset_match,
        "agent_preset_match": agent_preset_match,
        "consistent": magpie_consistent,
        "issues": magpie_issues,
    }


def gateway_states(env: dict | None = None,
                   config_dir: Path | str | None = None) -> dict:
    """模型 gateway/magpie 配置一致性面（第九面，第四十九批）。

    只读互核 providers/agents/life/密钥分区四处声明，不联网、
    不探活：endpoint 只报形状摘要，密钥只报设置与否与来源。
    注入 env/config_dir 时 hermetic——只读注入的配置与密钥
    分区，~ 按注入 HOME 展开。
    """
    e = dict(os.environ) if env is None else dict(env)
    env_injected = env is not None
    base = Path(config_dir) if config_dir else _paths_config_dir()
    issues: list[dict] = []
    providers_file = _gateway_config_file(base / "providers.json")
    agents_file = _gateway_config_file(base / "agents.json")
    life_file = _gateway_config_file(base / "life.json")
    _gw_duplicate_issues(issues, providers_file, agents_file, life_file)
    _private_dir, secret_files = _gw_secret_inputs(e, base, env_injected, issues)
    life_url_raw, life_endpoint, life_key = _gw_life_gateway(life_file, issues)
    source, specs, default_name, egress_name = _gw_registry(
        providers_file, life_url_raw, issues)
    provider_rows, provider_keys, provider_by_name = _gw_provider_checks(
        specs, e, base, env_injected, secret_files, default_name,
        egress_name, issues)
    agents_summary, agent_keys = _gw_agents_state(agents_file, e, issues)
    agent_by_name = {r["name"]: r for r in agents_summary["drivers"]}
    _gw_cross_agents(agents_summary, agent_keys, provider_by_name,
                     provider_keys, issues)
    gateway_summary = _gw_gateway_summary(
        provider_by_name, provider_keys, e, secret_files, life_file,
        life_endpoint, life_key, agent_by_name, source, issues)
    magpie_summary = _gw_magpie_summary(
        provider_by_name, provider_keys, agent_by_name, agent_keys, issues)
    return {
        "config": {
            "providers": {k: providers_file[k] for k in
                          ("path", "exists", "error", "duplicate_keys")},
            "agents": {k: agents_file[k] for k in
                       ("path", "exists", "error", "duplicate_keys")},
            "life": {k: life_file[k] for k in
                     ("path", "exists", "error", "duplicate_keys")},
            "secrets": {
                source_name: {"path": state["path"],
                              "exists": state["exists"],
                              "error": state["error"]}
                for source_name, state in secret_files},
        },
        "registry": {"source": source, "default": default_name,
                     "egress": egress_name,
                     "provider_count": len(provider_rows)},
        "providers": provider_rows,
        "agents": agents_summary,
        "gateway": gateway_summary,
        "magpie": magpie_summary,
        "issues": issues,
        "note": "不联网、不探活：endpoint 只报形状摘要，密钥只报"
                "设置与否与来源；preset 只作参照",
    }
