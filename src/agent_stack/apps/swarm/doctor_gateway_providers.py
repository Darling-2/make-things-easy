"""swarm doctor 模型 gateway 配置：endpoint/密钥/provider 解析辅助（自 doctor.py 拆出）。"""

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

_GATEWAY_PRESETS = {
    "magpie": "http://127.0.0.1:3425/v1",
    "litellm": "http://127.0.0.1:4000/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLAINTEXT_SECRET_FIELDS = {
    "api_key", "apikey", "key", "token", "access_token",
    "secret", "password", "authorization",
}
_PLAINTEXT_SECRET_HEADERS = {
    "authorization", "x-api-key", "api-key", "cookie",
}
_KNOWN_DRIVER_TYPES = {
    "cli", "hermes", "command", "http", "mailbox", "api", "orca",
    "scripted", "openai_agents", "agents_sdk", "shell",
}


def _gw_issue(issues: list[dict], code: str, level: str,
              message: str, remedy: str, scope: str = "") -> dict:
    issue = {"code": code, "level": level, "message": message,
             "remedy": remedy, "scope": scope}
    issues.append(issue)
    return issue


def _gateway_config_file(path: Path) -> dict:
    """读一份 JSON 配置：缺失/坏/重复键分开报，不冒充空配置。

    重复键用 object_pairs_hook 检出（json 默认后写覆盖先写，
    provider/driver 重名会被静默吞掉一份）；只记键名不记值。
    """
    out: dict = {"path": str(path), "exists": path.exists(),
                 "error": None, "data": None, "duplicate_keys": []}
    if not out["exists"]:
        return out
    duplicates: list[str] = []

    def _pairs(pairs):
        seen: set[str] = set()
        obj = {}
        for key, value in pairs:
            if key in seen and key not in duplicates:
                duplicates.append(str(key))
            seen.add(key)
            obj[key] = value
        return obj

    try:
        out["data"] = json.loads(path.read_text(encoding="utf-8"),
                                 object_pairs_hook=_pairs)
    except Exception as exc:  # noqa: swallow（坏配置是报告内容；只报异常类与解析位置，不回显内容）
        out["error"] = f"{type(exc).__name__}: {exc}"
    out["duplicate_keys"] = duplicates
    return out


def _expand_injected_path(raw: str, env: dict, *,
                          env_injected: bool) -> Path | None:
    """展开 ~：注入 env 时只认注入 HOME，不偷读真实 home。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text == "~" or text.startswith("~/"):
        home = _raw(env, "HOME") or _raw(env, "AGENT_STACK_HOME")
        if not home and not env_injected:
            home = str(Path.home())
        if not home:
            return None
        return Path(home) / text[2:] if text.startswith("~/") \
            else Path(home)
    return Path(text)


def _secret_file_state(path: Path | None) -> dict:
    """密钥文件只报键存在性；唯一保留值的是 GATEWAY_URL 端点。

    解析口径同 config._secret_from_files（空值=未设置、引号
    剥一层）；其余键的值读完即弃，永不进报告。
    """
    out: dict = {"path": str(path) if path else None,
                 "exists": None if path is None else path.exists(),
                 "error": None, "present": set(), "gateway_url": ""}
    if path is None or not out["exists"]:
        return out
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:  # noqa: swallow（密钥文件读不出=存在性未知，报类别不报内容）
        out["error"] = type(exc).__name__
        out["exists"] = None
        return out
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") \
                or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] \
                and value[0] in "\"'":
            value = value[1:-1]
        if key and value:
            out["present"].add(key)
            if key == "GATEWAY_URL" and not out["gateway_url"]:
                out["gateway_url"] = value
    return out


def _secret_presence(env: dict, name: str,
                     secret_files: list[tuple[str, dict]]) -> dict:
    """provider 密钥存在性：进程 env → private → stack.env。

    set 三态：True 已设置 / False 确认缺失 / None 有一处读不出
    无从确认（不冒充缺失）。只报来源类别，不报值。
    """
    if name and _raw(env, name):
        return {"set": True, "source": "process_env"}
    unknown = False
    for source, state in secret_files:
        if name and name in state["present"]:
            return {"set": True, "source": source}
        if state["exists"] is None or state["error"]:
            unknown = True
    if unknown:
        return {"set": None, "source": "unknown"}
    return {"set": False, "source": "none"}


def _endpoint_precheck(raw) -> tuple:
    state: dict = {"set": False, "valid": False, "scheme": None,
                   "host_kind": None, "loopback": None, "port": None,
                   "path_shape": None, "has_userinfo": False,
                   "has_query": False, "has_fragment": False}
    problems: list[tuple] = []
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return state, problems, None, None
    state["set"] = True
    if not isinstance(raw, str):
        problems.append(("endpoint_not_string", "error",
                         "endpoint 不是字符串",
                         "改成 http(s) URL 字符串"))
        return state, problems, None, None
    text = raw.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        problems.append(("endpoint_whitespace", "error",
                         "endpoint 含空白/控制字符",
                         "去掉空白，URL 里需要编码的字符做百分号编码"))
        return state, problems, None, None
    try:
        parts = urlsplit(text)
        parts.hostname
        parts.port
    except ValueError:  # noqa: swallow（非法 URL 形状是报告内容，不回显原文）
        problems.append(("endpoint_unparsable", "error",
                         "endpoint 不是可解析的 URL（主机/端口形状非法）",
                         "核对 scheme://host:port/path 形状"))
        return state, problems, None, None
    return state, problems, text, parts


def _endpoint_path_shape(path: str) -> str:
    segments = [s for s in path.split("/") if s]
    if not path:
        return "root"
    if segments[-2:] == ["chat", "completions"]:
        return "chat_completions"
    if path.endswith("/models"):
        return "models"
    if re.search(r"/v\d+$", path):
        return "versioned"
    return "other"


def _endpoint_classify_host(state: dict, host: str) -> None:
    host = host.lower()
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:  # noqa: swallow（非 IP 字面量按主机名分类）
        addr = None
    if host == "localhost" or host.endswith(".localhost") \
            or (addr is not None and addr.is_loopback):
        state["host_kind"] = "loopback"
        state["loopback"] = True
    elif addr is not None and (addr.is_private or addr.is_link_local):
        state["host_kind"] = "private"
        state["loopback"] = False
    elif addr is not None:
        state["host_kind"] = "public_ip"
        state["loopback"] = False
    else:
        state["host_kind"] = "hostname"
        state["loopback"] = False


def _endpoint_component_problems(state: dict, problems: list) -> None:
    if state["has_userinfo"]:
        problems.append(("endpoint_userinfo", "warn",
                         "endpoint URL 内嵌 userinfo 凭据",
                         "凭据移出 URL，改走 key_env/api_key_env"))
    if state["has_query"]:
        problems.append(("endpoint_query", "warn",
                         "endpoint 带 query（可能内嵌 token）",
                         "去掉 query，凭据改走环境变量"))
    if state["has_fragment"]:
        problems.append(("endpoint_fragment", "warn",
                         "endpoint 带 fragment（请求时不会发送，"
                         "多半是复制粘贴残留）",
                         "去掉 # 后面的部分"))


def _endpoint_kind_problems(state: dict, kind: str,
                            problems: list) -> None:
    if kind == "provider_base" and state["path_shape"] in (
            "chat_completions", "models"):
        problems.append(("provider_base_is_full_endpoint", "error",
                         "provider base_url 写成了完整请求路径："
                         "网关会再拼 chat 补全与 models 路径",
                         "base_url 只写到版本段（如 /v1）"))
    if kind == "agent_openai" \
            and state["path_shape"] != "chat_completions":
        problems.append(("agent_endpoint_not_chat_completions",
                         "warn",
                         "openai mode 驱动 endpoint 不是完整 "
                         "chat 补全请求 URL（驱动不拼接供应商"
                         "路径，会 POST 到所写地址）",
                         "endpoint 写全版本段后的 chat 补全路径"))


def _endpoint_state(raw, *, kind: str) -> tuple[dict, tuple | None,
                                                list[tuple]]:
    """endpoint 形状校验：只报摘要，原文永不进报告。

    kind: provider_base（拼 /chat/completions 与 /models）/
    agent_openai（完整请求 URL）/ agent_envelope / life。
    返回 (公开摘要, 内部规范化键, [(code, level, message,
    remedy), ...])；规范化键只供内部比对，不进 snapshot。
    """
    state, problems, text, parts = _endpoint_precheck(raw)
    if parts is None:
        return state, None, problems
    host = parts.hostname
    port = parts.port
    scheme = parts.scheme.lower()
    state["scheme"] = scheme or None
    state["has_userinfo"] = bool(parts.username or parts.password)
    state["has_query"] = bool(parts.query)
    state["has_fragment"] = bool(parts.fragment)
    path = parts.path.rstrip("/")
    state["path_shape"] = _endpoint_path_shape(path)
    if scheme not in ("http", "https"):
        problems.append(("endpoint_scheme", "error",
                         f"endpoint scheme 是 {scheme or '缺失'}，"
                         "不是 http/https",
                         "模型 endpoint 只认 http/https"))
    if not host:
        problems.append(("endpoint_no_host", "error",
                         "endpoint 缺主机名",
                         "补全 scheme://host:port/path"))
    else:
        _endpoint_classify_host(state, host)
    state["port"] = port
    _endpoint_component_problems(state, problems)
    _endpoint_kind_problems(state, kind, problems)
    state["valid"] = not any(level == "error"
                             for _c, level, _m, _r in problems) \
        and not state["has_userinfo"] and not state["has_query"] \
        and not state["has_fragment"]
    if not host or scheme not in ("http", "https"):
        return state, None, problems
    effective_port = port or (443 if scheme == "https" else 80)
    return state, (scheme, host, effective_port, path), problems

def _endpoint_base_key(key: tuple | None) -> tuple | None:
    """agent 完整 URL → provider base 键（剥 chat 补全后缀）。"""
    if key is None:
        return None
    scheme, host, port, path = key
    segments = [s for s in path.split("/") if s]
    if segments[-2:] == ["chat", "completions"]:
        path = "/" + "/".join(segments[:-2]) if len(segments) > 2 \
            else ""
    return scheme, host, port, path


def _plaintext_secret_fields(spec: dict) -> list[str]:
    """配置里明文凭据字段名（只报字段名，值永不回显）。"""
    found = []
    for key, value in spec.items():
        name = str(key).strip().lower()
        if name in _PLAINTEXT_SECRET_FIELDS \
                and isinstance(value, (str, int, float)) \
                and str(value).strip():
            found.append(str(key))
    headers = spec.get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).strip().lower() \
                    in _PLAINTEXT_SECRET_HEADERS \
                    and isinstance(value, str) and value.strip():
                found.append(f"headers.{key}")
    return found


def _key_file_state(spec: dict, env: dict, config_dir: Path, *,
                    env_injected: bool,
                    issues: list[dict], scope: str) -> dict:
    """key_file 凭据存在性：文件/JSON/字段三段，只报设置与否。

    运行时口径（providers.Provider.key）：key_file.path 在场
    时只读它、忽略 key_env——两者同声明时明说遮蔽关系。
    """
    raw = spec.get("key_file")
    out: dict = {"declared": bool(raw), "shape_valid": None,
                 "path_set": False, "exists": None, "field": None,
                 "field_set": None, "error": None}
    if not raw:
        return out
    if not isinstance(raw, dict):
        out["shape_valid"] = False
        _gw_issue(issues, "key_file_shape", "warn",
                  f"provider {scope} key_file 不是对象",
                  "key_file 写成 {path, field} 对象", scope)
        return out
    out["shape_valid"] = True
    field = raw.get("field") or "access_token"
    out["field"] = str(field) if isinstance(field, str) else None
    if not isinstance(field, str) or not field.strip():
        out["shape_valid"] = False
        _gw_issue(issues, "key_file_field_shape", "warn",
                  f"provider {scope} key_file.field 不是非空字符串",
                  "field 写 token 所在的 JSON 字段名", scope)
    path_raw = raw.get("path")
    out["path_set"] = isinstance(path_raw, str) \
        and bool(path_raw.strip())
    if not out["path_set"]:
        out["shape_valid"] = False
        _gw_issue(issues, "key_file_path_missing", "warn",
                  f"provider {scope} key_file 缺 path",
                  "补 token 文件路径，或撤 key_file 改 key_env",
                  scope)
        return out
    path = _expand_injected_path(path_raw, env,
                                 env_injected=env_injected)
    if path is None:
        out["error"] = "path_unresolvable"
        _gw_issue(issues, "key_file_path_unresolvable", "info",
                  f"provider {scope} key_file 路径含 ~ 但注入 env "
                  "未给 HOME，存在性未知",
                  "注入 HOME 或写绝对路径", scope)
        return out
    if not path.is_absolute():
        path = config_dir / path
    out["exists"] = path.exists()
    if not out["exists"]:
        _gw_issue(issues, "key_file_missing", "warn",
                  f"provider {scope} key_file 指向的文件不存在",
                  "确认 token 文件落点，或撤 key_file 改 key_env",
                  scope)
        out["field_set"] = False
        return out
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: swallow（token 文件坏形状是报告内容；只报类别不报内容）
        out["error"] = type(exc).__name__
        out["field_set"] = False
        _gw_issue(issues, "key_file_unreadable", "warn",
                  f"provider {scope} key_file 读不出/不是合法 JSON",
                  "修 token 文件（应为 JSON 对象）", scope)
        return out
    if not isinstance(data, dict):
        out["error"] = "not_object"
        out["field_set"] = False
        _gw_issue(issues, "key_file_not_object", "warn",
                  f"provider {scope} key_file 顶层不是 JSON 对象",
                  "token 文件应为 {字段: token} 对象", scope)
        return out
    value = data.get(str(field)) if out["field"] else None
    out["field_set"] = isinstance(value, str) and bool(value.strip())
    if not out["field_set"]:
        _gw_issue(issues, "key_file_field_missing", "warn",
                  f"provider {scope} key_file 字段 "
                  f"{out['field'] or '未知'} 缺失或为空",
                  "确认 token 刷新进程在写该字段", scope)
    return out


def _provider_basic_checks(name, spec, issues: list[dict]):
    if not isinstance(spec, dict):
        _gw_issue(issues, "provider_spec_shape", "error",
                  f"provider {name} 条目不是对象",
                  "条目写成 {kind, base_url, key_env, …} 对象",
                  name)
        spec = {}
    if not str(name).strip():
        _gw_issue(issues, "provider_name_empty", "error",
                  "provider 名为空字符串",
                  "给 provider 起非空名字", name)
    plain = _plaintext_secret_fields(spec)
    if plain:
        _gw_issue(issues, "plaintext_secret_in_config", "error",
                  f"provider {name} 配置含明文凭据字段 "
                  f"{', '.join(plain)}（值不回显）",
                  "凭据移入 private/secrets.env，配置只留 "
                  "key_env 名字", name)
    kind = spec.get("kind")
    if kind is not None and str(kind).strip().lower() != "openai":
        _gw_issue(issues, "provider_kind_unknown", "warn",
                  f"provider {name} kind={kind!r} 不是 openai："
                  "模型网关只按 OpenAI 兼容协议发请求",
                  "kind 改 openai，或确认该条目不走模型网关",
                  name)
    role_raw = str(spec.get("role") or "").strip().lower()
    role = role_raw or ("router" if spec.get("router")
                        else "provider")
    if role not in ("provider", "manager", "router"):
        _gw_issue(issues, "provider_role_unknown", "warn",
                  f"provider {name} role={role_raw!r} 不在 "
                  "provider/manager/router 词表",
                  "role 改词表内值（manager/router 不是模型源）",
                  name)
    flags = {}
    for flag in ("direct", "dynamic", "keyless", "router",
                 "allow_paid", "metered"):
        value = spec.get(flag)
        if value is not None and not isinstance(value, bool):
            _gw_issue(issues, "provider_flag_shape", "warn",
                      f"provider {name} {flag} 不是布尔值"
                      "（运行时按真值判，可能与意图相反）",
                      f"{flag} 写 true/false", name)
        flags[flag] = bool(value)
    priority = spec.get("priority")
    if priority is not None:
        try:
            int(priority)
            if isinstance(priority, bool):
                raise ValueError
        except (TypeError, ValueError):  # noqa: swallow（priority 形状错是报告内容，运行时回落 50）
            _gw_issue(issues, "provider_priority_shape", "warn",
                      f"provider {name} priority 不是整数"
                      "（运行时回落 50）",
                      "priority 写整数", name)
    return spec, kind, role, flags


def _provider_models_checks(name, spec: dict,
                            issues: list[dict]) -> int | None:
    models = spec.get("models")
    if models is None:
        return 0
    if not isinstance(models, list):
        _gw_issue(issues, "provider_models_shape", "warn",
                  f"provider {name} models 不是数组",
                  "models 写 [{id, …}] 数组，动态来源写 []"
                  " 并标 dynamic", name)
        return None
    ids = [str(m.get("id") or "") for m in models
           if isinstance(m, dict)]
    models_count = len([i for i in ids if i])
    if len(ids) != len(models) or models_count != len(ids):
        _gw_issue(issues, "provider_models_entries", "warn",
                  f"provider {name} models 含非对象/缺 id "
                  "条目（运行时跳过）",
                  "每条写 {id: 模型名}", name)
    if len(set(ids)) != len([i for i in ids if i]):
        _gw_issue(issues, "provider_models_duplicate", "info",
                  f"provider {name} models 含重复 id",
                  "去重模型表", name)
    return models_count


def _provider_endpoint_checks(name, spec: dict, critical: set[str],
                              issues: list[dict]):
    endpoint, key, problems = _endpoint_state(
        spec.get("base_url"), kind="provider_base")
    for code, level, message, remedy in problems:
        _gw_issue(issues, code, level,
                  f"provider {name} {message}", remedy, name)
    if not endpoint["set"]:
        _gw_issue(issues, "provider_endpoint_missing",
                  "error" if name in critical else "warn",
                  f"provider {name} 未声明 base_url",
                  "补 base_url（只到版本段，如 /v1）", name)
    elif endpoint["scheme"] == "http" \
            and endpoint["host_kind"] in ("public_ip", "hostname"):
        _gw_issue(issues, "provider_endpoint_plain_http", "warn",
                  f"provider {name} endpoint 是非回环/非私网 "
                  "http 明文（凭据与请求内容裸奔）",
                  "改 https，或确认是受信内网主机名", name)
    return endpoint, key


def _provider_key_env(name, spec: dict, issues: list[dict]) -> str:
    key_env_raw = spec.get("key_env")
    key_env = str(key_env_raw).strip() \
        if isinstance(key_env_raw, str) else ""
    if key_env_raw is not None and not key_env:
        _gw_issue(issues, "provider_key_env_shape", "warn",
                  f"provider {name} key_env 不是非空字符串",
                  "key_env 写环境变量名，或撤掉改 keyless/"
                  "key_file", name)
    elif key_env and not _ENV_NAME_RE.match(key_env):
        _gw_issue(issues, "provider_key_env_name", "warn",
                  f"provider {name} key_env 名形状非法："
                  f"{key_env}",
                  "环境变量名只用字母/数字/下划线且不以数字"
                  "开头", name)
        key_env = ""
    return key_env


def _credential_source(key_file: dict) -> str:
    """key_file 凭据来源标签：已设/明确缺失/未知。"""
    if key_file["field_set"]:
        return "key_file"
    if key_file["field_set"] is False:
        return "none"
    return "unknown"


def _provider_credential_conflicts(name: str, key_env: str,
                                   key_file: dict, keyless: bool,
                                   issues: list[dict]) -> None:
    """keyless 与凭据声明并存、key_file 遮蔽 key_env 两类提示。"""
    if keyless and (key_env or key_file["declared"]):
        _gw_issue(issues, "provider_keyless_conflict", "warn",
                  f"provider {name} 同时声明 keyless 与 "
                  "key_env/key_file（keyless 胜出，凭据声明"
                  "闲置）",
                  "二选一：免密钥删凭据声明，要鉴权删 keyless",
                  name)
    if key_file["declared"] and key_env and not keyless:
        _gw_issue(issues, "provider_key_file_shadows_key_env",
                  "info",
                  f"provider {name} key_file 与 key_env 同"
                  "声明：运行时只读 key_file，key_env 闲置",
                  "确认遮蔽是有意的，否则删一侧", name)


def _provider_credential_dict(name: str, key_file: dict, key_env: str,
                               keyless: bool, env: dict,
                               secret_files, endpoint: dict,
                               issues: list[dict]) -> dict:
    """按 keyless/key_file/key_env/无凭据四态构造 credential 行。"""
    if keyless:
        return {"required": False, "set": None,
                "source": "keyless", "key_env": key_env or None,
                "key_file": key_file}
    if key_file["declared"]:
        return {"required": True,
                "set": key_file["field_set"],
                "source": _credential_source(key_file),
                "key_env": key_env or None, "key_file": key_file}
    if key_env:
        presence = _secret_presence(env, key_env, secret_files)
        return {"required": True, "set": presence["set"],
                "source": presence["source"],
                "key_env": key_env, "key_file": key_file}
    credential = {"required": False, "set": None, "source": "none",
                  "key_env": None, "key_file": key_file}
    if endpoint["set"] and not endpoint["loopback"]:
        _gw_issue(issues, "provider_no_auth_declared",
                  "info",
                  f"provider {name} 非回环 endpoint 未声明"
                  "任何凭据（keyless/key_env/key_file 皆无）",
                  "免密钥显式写 keyless，要鉴权补 key_env",
                  name)
    return credential


def _provider_missing_issue(name: str, critical: set, key_env: str,
                            key_file: dict, needs_key: bool,
                            credential: dict, issues: list[dict]) -> None:
    """需要凭据但实际未设置时，按 key_env/key_file 给出缺失说明。"""
    if not (needs_key and credential["set"] is False):
        return
    detail = (f"（{key_env} 在进程 env/private "
              "secrets/stack.env 皆无）"
              if key_env and not key_file["declared"]
              else "（key_file 字段缺失）")
    _gw_issue(issues, "provider_credential_missing",
              "warn" if name in critical else "info",
              f"provider {name} 凭据未设置" + detail,
              "把凭据填进 private/secrets.env 或进程 env"
              "（值不要写进 providers.json）", name)


def _provider_credential(name, spec: dict, env: dict, config_dir: Path, *,
                         env_injected: bool, critical: set[str],
                         endpoint: dict, flags: dict, key_env: str,
                         issues: list[dict], secret_files):
    key_file = _key_file_state(spec, env, config_dir,
                               env_injected=env_injected,
                               issues=issues, scope=name)
    keyless = flags["keyless"]
    needs_key = (not keyless) and bool(key_env
                                       or key_file["declared"])
    _provider_credential_conflicts(
        name, key_env, key_file, keyless, issues)
    credential = _provider_credential_dict(
        name, key_file, key_env, keyless, env, secret_files,
        endpoint, issues)
    _provider_missing_issue(
        name, critical, key_env, key_file, needs_key, credential, issues)
    return key_file, keyless, needs_key, credential


def _provider_fallback(name, spec: dict, issues: list[dict]) -> str:
    fallback_raw = spec.get("fallback")
    fallback = str(fallback_raw).strip() \
        if isinstance(fallback_raw, str) else ""
    if fallback_raw is not None and not fallback:
        _gw_issue(issues, "provider_fallback_shape", "warn",
                  f"provider {name} fallback 不是非空字符串",
                  "fallback 写 provider 名或撤掉", name)
    return fallback


def _provider_rows(specs: dict, env: dict, config_dir: Path, *,
                   env_injected: bool,
                   secret_files: list[tuple[str, dict]],
                   critical: set[str]) -> tuple[list[dict], dict]:
    """逐 provider 行：形状/endpoint/凭据存在性（路由后填）。

    critical（default/egress/magpie）的 endpoint/凭据问题升
    warn/error；其余可选 provider 缺密钥只记 info——声明了
    不等于必须配齐，policy 会把没凭据的标死，不误报。
    """
    rows: list[dict] = []
    keys: dict[str, tuple | None] = {}
    for name in specs:
        spec = specs[name]
        issues: list[dict] = []
        spec, kind, role, flags = _provider_basic_checks(name, spec, issues)
        models_count = _provider_models_checks(name, spec, issues)
        endpoint, key = _provider_endpoint_checks(
            name, spec, critical, issues)
        keys[name] = key
        key_env = _provider_key_env(name, spec, issues)
        key_file, keyless, needs_key, credential = _provider_credential(
            name, spec, env, config_dir, env_injected=env_injected,
            critical=critical, endpoint=endpoint, flags=flags,
            key_env=key_env, issues=issues, secret_files=secret_files)
        fallback = _provider_fallback(name, spec, issues)
        rows.append({
            "name": name,
            "kind": str(kind).strip().lower() if kind else None,
            "role": role, "direct": flags["direct"],
            "dynamic": flags["dynamic"], "keyless": keyless,
            "needs_key": needs_key, "fallback": fallback or None,
            "models_count": models_count, "endpoint": endpoint,
            "credential": credential, "route": None,
            "issues": issues,
        })
    return rows, keys


def _provider_fallback_issues(rows: list[dict], by_name: dict) -> None:
    for row in rows:
        fallback = row["fallback"]
        if fallback and fallback not in by_name:
            _gw_issue(row["issues"], "provider_fallback_missing",
                      "warn",
                      f"provider {row['name']} fallback 指向未"
                      f"声明的 {fallback}",
                      "改指向已声明 provider 或撤 fallback",
                      row["name"])
        if fallback == row["name"]:
            _gw_issue(row["issues"], "provider_fallback_self",
                      "warn",
                      f"provider {row['name']} fallback 指向自己",
                      "fallback 改指向另一家或撤掉", row["name"])


def _provider_fallback_cycles(rows: list[dict], by_name: dict,
                              issues: list[dict]) -> None:
    reported: set[frozenset] = set()
    for row in rows:
        seen: list[str] = []
        cursor = row["name"]
        while cursor in by_name:
            if cursor in seen:
                cycle = frozenset(seen[seen.index(cursor):])
                if cycle not in reported and len(cycle) > 1:
                    reported.add(cycle)
                    _gw_issue(
                        issues, "provider_fallback_cycle", "warn",
                        "provider fallback 成环："
                        + " → ".join(sorted(cycle))
                        + "（凭据全缺时运行时停在环上报错）",
                        "断开环，fallback 指向环外可用 provider",
                        ",".join(sorted(cycle)))
                break
            seen.append(cursor)
            cursor = by_name[cursor]["fallback"] or ""


def _provider_route_usable(endpoint_row: dict) -> bool | None:
    if not endpoint_row["endpoint"]["valid"]:
        return False
    if not endpoint_row["needs_key"]:
        return True
    credential_set = endpoint_row["credential"]["set"]
    if credential_set is None:
        return None
    if credential_set is False:
        return False
    return True


def _provider_route_for(row: dict, by_name: dict,
                        egress: str | None) -> dict:
    target = row["name"]
    via: list[str] = []
    if egress and egress in by_name and target != egress \
            and row["role"] == "provider" and not row["direct"]:
        target = egress
        via.append("egress")
    seen = {target}
    while True:
        current = by_name[target]
        if not current["needs_key"] \
                or current["credential"]["set"] is not False:
            break
        nxt = current["fallback"] or ""
        if nxt not in by_name or nxt in seen:
            break
        seen.add(nxt)
        target = nxt
        via.append("fallback")
    endpoint_row = by_name[target]
    return {"endpoint_provider": target,
            "via": via or ["self"],
            "usable": _provider_route_usable(endpoint_row)}


def _provider_routes(rows: list[dict], egress: str | None,
                     issues: list[dict]) -> None:
    """按 egress→fallback 真实语义算每家实际路由与可用性。

    凭据未知（set=None）时 usable 写 None 不冒充可用/不可用；
    fallback 缺失/自指/成环逐项报（运行时保持原样由调用方
    报错，doctor 把原因点名）。
    """
    by_name = {r["name"]: r for r in rows}
    _provider_fallback_issues(rows, by_name)
    # fallback 成环检测（每环只报一次）
    _provider_fallback_cycles(rows, by_name, issues)
    for row in rows:
        row["route"] = _provider_route_for(row, by_name, egress)
