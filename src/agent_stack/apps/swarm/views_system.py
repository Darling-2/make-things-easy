"""swarm 视图：依赖/gateway/审计/session 投影（自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

from agent_stack.apps.swarm.views_common import (
    heapq,
    json,
    os,
    _stat,
    time,
    ThreadPoolExecutor,
    _FutureTimeout,
    datetime,
    Path,
    TopicStore,
    _guardrail_build_ledger,
    _guardrail_new_acc,
    _guardrail_scan_topic,
    ORCA_QUERY_ENV,
    _TRUTHY,
    _parse_ts,
)


# ── 依赖/版本面（Orca / Hermes / Agents SDK / OTel / tokenizer）────

_DEPENDENCIES_SOURCE = ("swarm_doctor dependency_states/switch_states"
                        "（find_spec/which/发行元数据，不 import 包本体）")


def _dep_warn(warnings: list[dict], code: str, message: str) -> None:
    warnings.append({"code": code, "message": message})


def _dep_orca_item(deps: dict, warnings: list[dict],
                   probe_orca_version: bool) -> dict:
    # Orca CLI：命令在场与版本 pin 是两件事，未探测不冒充 match。
    dep = deps.get("orca_cli") or {}
    ver = dep.get("version") if isinstance(dep.get("version"), dict) \
        else {}
    available = dep.get("available") is True
    vstatus = str(ver.get("status") or "unknown")
    if not available:
        status, ready = "unavailable", False
    elif not probe_orca_version:
        status, ready = "not_probed", None
    elif vstatus == "match":
        status, ready = "match", True
    elif vstatus in ("drift", "unpinned", "unknown"):
        status, ready = vstatus, True
        _dep_warn(warnings, f"orca_version_{vstatus}",
                  str(ver.get("warning") or "Orca 版本状态未知"))
    else:
        status, ready = "unknown", None
        _dep_warn(warnings, "orca_version_unknown",
                  str(ver.get("warning") or "Orca 版本状态未知"))
    command = str(ver.get("command") or "")
    return {
        "name": "orca_cli", "label": "Orca CLI",
        "available": available, "ready": ready, "status": status,
        "version": ver.get("detected_version"),
        "version_source": ("cli --version"
                           if ver.get("detected_version")
                           else status),
        "warning": str(ver.get("warning") or "")
        if probe_orca_version else "",
        "note": ("命令在 PATH；控制台查询开关未开，未跑 "
                 "--version，版本未知" if status == "not_probed"
                 else "命令不在 PATH，Orca driver 选型时明确失败"
                 if not available else
                 "版本与 pin 比对见状态；漂移只警告不拦派发"),
        "details": {
            "command": Path(command).name if command else None,
            "pinned_version": ver.get("pinned_version"),
            "detected_version": ver.get("detected_version"),
            "version_status": vstatus,
            "verified_command_surface":
                ver.get("verified_command_surface"),
            "probe_enabled": bool(probe_orca_version),
        },
    }


def _dep_hermes_item(deps: dict, warnings: list[dict],
                     probe_orca_version: bool) -> dict:
    # Hermes CLI（第五十一批）：默认执行引擎，缺失是真故障；
    # engine=command 时非当前引擎，缺失只明说不警告。
    dep = deps.get("hermes_cli")
    if not isinstance(dep, dict):
        _dep_warn(warnings, "hermes_row_missing",
                  "doctor 未返回 hermes_cli 行，Hermes 状态未知")
        return {
            "name": "hermes_cli", "label": "Hermes CLI",
            "available": False, "ready": None, "status": "unknown",
            "version": None, "version_source": "unknown",
            "warning": "doctor 未返回 hermes_cli 行，状态未知",
            "note": "依赖数据缺失，不冒充未装",
            "details": {"engine": None, "command": None,
                        "command_source": None,
                        "detected_version": None,
                        "version_status": "unknown",
                        "probe_enabled": bool(probe_orca_version)},
        }
    ver = dep.get("version") if isinstance(
        dep.get("version"), dict) else {}
    available = dep.get("available") is True
    engine = str(dep.get("engine") or "hermes")
    vstatus = str(ver.get("status") or "unknown")
    warning = ""
    if engine != "hermes":
        status, ready = "not_current_engine", True
        note = (f"当前引擎 engine={engine}（argv 模板），"
                "Hermes 非当前引擎，缺失不影响会话")
    elif not available:
        status, ready = "unavailable", False
        warning = ("默认执行引擎 Hermes 缺失，CLI 会话必失败"
                   "（装 Hermes、设 HERMES_BIN，或改 "
                   "engine=command/外部驱动）")
        note = warning
        _dep_warn(warnings, "hermes_cli_missing", warning)
    elif not probe_orca_version:
        status, ready = "not_probed", None
        note = ("命令在场；控制台查询开关未开，未跑 "
                "--version，版本未知")
    elif vstatus == "detected":
        status, ready = "detected", True
        note = "默认执行引擎，版本已探测"
    else:
        status, ready = "unknown", True
        warning = str(ver.get("warning")
                      or "Hermes 版本探不到")
        note = "命令在场但版本未知，升级/排障时无从比对"
        _dep_warn(warnings, "hermes_version_unknown", warning)
    command = str(dep.get("command") or "")
    return {
        "name": "hermes_cli", "label": "Hermes CLI",
        "available": available, "ready": ready,
        "status": status,
        "version": ver.get("detected_version"),
        "version_source": ("cli --version"
                           if ver.get("detected_version")
                           else status),
        "warning": warning, "note": note,
        "details": {
            "engine": engine,
            "command": Path(command).name if command else None,
            "command_source": dep.get("command_source"),
            "detected_version": ver.get("detected_version"),
            "version_status": vstatus,
            "probe_enabled": bool(probe_orca_version),
        },
    }


def _dep_agents_sdk_item(deps: dict, warnings: list[dict]) -> dict:
    # Agents SDK：发行版本可读，形状面未 import 恒未知。
    dep = deps.get("agents_sdk") or {}
    available = dep.get("available") is True
    if available and not dep.get("version"):
        _dep_warn(warnings, "agents_sdk_version_unknown",
                  "Agents SDK 包在场但发行版本读不到，版本未知")
    return {
        "name": "agents_sdk", "label": "Agents SDK",
        "available": available, "ready": available,
        "status": "available" if available else "missing",
        "version": dep.get("version"),
        "version_source": dep.get("version_source") or "unknown",
        "warning": ("发行版本读不到，版本未知"
                    if available and not dep.get("version") else ""),
        "note": str(dep.get("note") or ""),
        "details": {"distribution": "openai-agents",
                    "surfaces": None,
                    "surfaces_status": "unknown_not_imported"},
    }


_OTEL_SHAPE_STATUS = {
    "installed": ("installed", True),
    "not_installed": ("missing", False),
    "partial": ("partial", False),
}


def _otel_shape_status(shape: str):
    """OTel 安装形状 → (面板状态, ready)；未知形状给 unknown/None。"""
    return _OTEL_SHAPE_STATUS.get(shape, ("unknown", None))


def _otel_pipeline_flags(dep: dict, trace_configured: bool,
                         metrics_configured: bool):
    """trace/metrics 配了 endpoint 但 SDK 管线未就绪的两个布尔信号。"""
    trace_bad = trace_configured and dep.get("trace_ready") is not True
    metrics_bad = (metrics_configured
                   and dep.get("metrics_ready") is not True)
    return trace_bad, metrics_bad


def _otel_distributions(dep: dict) -> dict:
    """只保留 dict 行与四个固定字段；非字典 distributions 归一为空。"""
    raw = dep.get("distributions")
    dists = raw if isinstance(raw, dict) else {}
    return {
        key: {k: (row or {}).get(k) for k in (
            "distribution", "installed", "version", "version_source")}
        for key, row in dists.items()
        if isinstance(row, dict)}


def _dep_otel_item(deps: dict, switches: dict,
                   warnings: list[dict]) -> dict:
    # OTel：命名空间在场不等于 sdk/exporter 管线齐备，partial 明说；
    # endpoint 只报是否配置，值可能带凭据永不进投影。
    dep = deps.get("otel_sdk") or {}
    shape = str(dep.get("shape_status") or "unknown")
    trace_configured = bool(
        (switches.get("otel_endpoint") or {}).get("effective"))
    metrics_configured = bool(
        (switches.get("otel_metrics_endpoint") or {}).get("effective"))
    status, ready = _otel_shape_status(shape)
    trace_bad, metrics_bad = _otel_pipeline_flags(
        dep, trace_configured, metrics_configured)
    if trace_bad:
        _dep_warn(warnings, "otel_no_sdk",
                  f"配了 OTEL endpoint 但管线未就绪（{shape}），只降级不上报")
    if metrics_bad:
        _dep_warn(warnings, "otel_metrics_no_sdk",
                  f"配了 OTEL metrics endpoint 但管线未就绪（{shape}），"
                  "只降级不上报")
    return {
        "name": "otel_sdk", "label": "OTel",
        "available": dep.get("available") is True,
        "ready": ready, "status": status,
        "version": dep.get("version"),
        "version_source": dep.get("version_source") or "unknown",
        "warning": ("endpoint 已配置但管线未就绪，只降级不上报"
                    if (trace_bad or metrics_bad) else ""),
        "note": str(dep.get("note") or ""),
        "details": {
            "shape_status": shape,
            "trace_endpoint_configured": trace_configured,
            "metrics_endpoint_configured": metrics_configured,
            "trace_ready": dep.get("trace_ready"),
            "metrics_ready": dep.get("metrics_ready"),
            "distributions": _otel_distributions(dep),
            "surfaces": None,
            "surfaces_status": "unknown_not_imported",
        },
    }


def _dep_tiktoken_item(deps: dict, switches: dict, env: dict,
                       warnings: list[dict]) -> dict:
    # tokenizer：字符口径是完整可用态，包缺失只在显式 tiktoken
    # 模式下才是降级；编码数据未 import 不探测，真计数时留痕。
    dep = deps.get("tiktoken") or {}
    available = dep.get("available") is True
    raw_mode = str((switches.get("tokenizer") or {}).get("raw")
                   or "").strip().lower()
    encoding = str(dep.get("encoding")
                   or env.get("AGENT_STACK_TOKENIZER_ENCODING")
                   or "cl100k_base").strip()[:64] or "cl100k_base"
    if raw_mode in ("", "chars", "off"):
        status, ready, warning = "chars", True, ""
        note = "字符口径（默认完整可用）；tiktoken 包是否在场不影响"
    elif raw_mode == "tiktoken" and available:
        status, ready, warning = "tiktoken_ready_unverified", True, ""
        note = "tiktoken 包在场；编码形状/数据未 import 不探测"
    elif raw_mode == "tiktoken":
        status, ready = "degraded_chars", False
        warning = "AGENT_STACK_TOKENIZER=tiktoken 但未装 tiktoken，降级字符口径"
        note = warning
        _dep_warn(warnings, "tokenizer_no_tiktoken", warning)
    else:
        status, ready = "unknown_mode_chars", True
        warning = f"tokenizer 模式 {raw_mode[:64]!r} 不认识，按字符口径"
        note = warning
        _dep_warn(warnings, "tokenizer_unknown_mode", warning)
    if available and not dep.get("version"):
        _dep_warn(warnings, "tiktoken_version_unknown",
                  "tiktoken 包在场但发行版本读不到，版本未知")
    return {
        "name": "tiktoken", "label": "Tokenizer",
        "available": available, "ready": ready, "status": status,
        "version": dep.get("version"),
        "version_source": dep.get("version_source") or "unknown",
        "warning": warning, "note": note,
        "details": {"distribution": "tiktoken",
                    "configured_mode": raw_mode or "chars",
                    "encoding": encoding,
                    "surfaces": None,
                    "surfaces_status": "unknown_not_imported"},
    }


def dependencies_view(env: dict | None = None, *,
                      probe_orca_version: bool = False,
                      config_dir: Path | str | None = None) -> dict:
    """可选依赖与版本状态投影：五项逐行报，缺失/未知明说。

    口径单一事实源 = swarm_doctor.dependency_states（探活与
    发行版本）+ switch_states（OTel endpoint/tokenizer 是否
    配置，endpoint 值永不进投影）。包版本只读发行元数据，
    不 import Agents SDK/OTel/tiktoken 本体，形状面恒写未知：
    SDK 兼容矩阵、OTel provider/exporter 类、tiktoken 编码
    数据都要真用时才实测，控制台不拿「包在场」冒充形状可用。

    Orca/Hermes 是仅有两项可能执行外部命令的：
    probe_orca_version 默认关，只探命令在不在，版本状态写
    not_probed、detected 写 None；overview 只在 Orca 控制台
    查询开关开时才传 True 跑带超时的 --version（Hermes
    探测跟随同一开关，doctor 口径）。开关关时看一眼依赖面
    不会执行 CLI。origin/完整路径不进投影，命令只给
    basename。config_dir 给了按注入目录读 runtime.json
    （Hermes 引擎/命令来源，测试 hermetic）。
    """
    from agent_stack.apps.swarm.doctor import (
        dependency_states, switch_states)

    e = dict(os.environ) if env is None else dict(env)
    deps = {d["name"]: d for d in dependency_states(
        e, probe_orca_version=probe_orca_version,
        config_dir=config_dir)}
    switches = {s["name"]: s for s in switch_states(e)}
    warnings: list[dict] = []
    items = [
        _dep_orca_item(deps, warnings, probe_orca_version),
        _dep_hermes_item(deps, warnings, probe_orca_version),
        _dep_agents_sdk_item(deps, warnings),
        _dep_otel_item(deps, switches, warnings),
        _dep_tiktoken_item(deps, switches, e, warnings),
    ]
    by_status: dict[str, int] = {}
    for item in items:
        by_status[item["status"]] = by_status.get(item["status"], 0) + 1
    return {
        "count": len(items),
        "available_count": sum(1 for i in items if i["available"]),
        "missing_count": sum(1 for i in items if not i["available"]),
        "ready_count": sum(1 for i in items if i["ready"] is True),
        "not_ready_count": sum(1 for i in items if i["ready"] is False),
        "unknown_count": sum(1 for i in items if i["ready"] is None),
        "warning_count": len(warnings),
        "by_status": by_status,
        "items": items, "warnings": warnings,
        "error": "", "source": _DEPENDENCIES_SOURCE,
    }

# ── gateway/magpie 配置面（providers/agents/life 互核）──────────────

_GATEWAY_SOURCE = ("swarm_doctor gateway_states（只读配置互核，"
                   "不联网不探活）")
_GATEWAY_CAP = 50


def _gw_endpoint(ep) -> dict | None:
    """endpoint 形状摘要白名单：原文/host 永不进投影。"""
    if not isinstance(ep, dict):
        return None
    return {k: ep.get(k) for k in (
        "set", "valid", "scheme", "host_kind", "loopback", "port",
        "path_shape", "has_userinfo", "has_query", "has_fragment")}


def _gw_credential(cred) -> dict | None:
    """凭据存在性白名单：只报设置与否/来源/env 名，不报值。"""
    if not isinstance(cred, dict):
        return None
    out = {k: cred.get(k) for k in
           ("required", "set", "source", "key_env", "env")}
    key_file = cred.get("key_file")
    if isinstance(key_file, dict):
        out["key_file"] = {k: key_file.get(k) for k in (
            "declared", "shape_valid", "path_set", "exists",
            "field", "field_set", "error")}
    return out


def _gw_issues(rows, cap: int = _GATEWAY_CAP) -> tuple[list, bool]:
    """issue 清单脱敏截断：message/remedy 过 redact 防原文泄漏。"""
    from agent_stack.ports.obslog import redact

    rows = rows if isinstance(rows, list) else []
    out = [{"code": str(r.get("code") or ""),
            "level": str(r.get("level") or ""),
            "message": redact(str(r.get("message") or ""))[:300],
            "remedy": redact(str(r.get("remedy") or ""))[:300],
            "scope": redact(str(r.get("scope") or ""))[:80]}
           for r in rows[:cap] if isinstance(r, dict)]
    return out, len(rows) > cap


def _gw_provider_rows(providers: list) -> list[dict]:
    prov_rows = []
    for r in providers[:_GATEWAY_CAP]:
        if not isinstance(r, dict):
            continue
        route = r.get("route") if isinstance(
            r.get("route"), dict) else {}
        issues, _trunc = _gw_issues(r.get("issues"), cap=10)
        prov_rows.append({
            "name": r.get("name"), "kind": r.get("kind"),
            "role": r.get("role"), "direct": r.get("direct"),
            "dynamic": r.get("dynamic"), "keyless": r.get("keyless"),
            "needs_key": r.get("needs_key"),
            "fallback": r.get("fallback"),
            "models_count": r.get("models_count"),
            "endpoint": _gw_endpoint(r.get("endpoint")),
            "credential": _gw_credential(r.get("credential")),
            "route": {"endpoint_provider": route.get("endpoint_provider"),
                      "via": route.get("via"),
                      "usable": route.get("usable")},
            "issues": issues,
        })
    return prov_rows


def _gw_driver_rows(drivers: list) -> list[dict]:
    driver_rows = []
    for r in drivers[:_GATEWAY_CAP]:
        if not isinstance(r, dict):
            continue
        issues, _trunc = _gw_issues(r.get("issues"), cap=10)
        driver_rows.append({
            "name": r.get("name"), "type": r.get("type"),
            "mode": r.get("mode"), "selected": r.get("selected"),
            "endpoint": _gw_endpoint(r.get("endpoint")),
            "credential": _gw_credential(r.get("credential")),
            "provider_match": r.get("provider_match"),
            "endpoint_matches_provider": r.get("endpoint_matches_provider"),
            "endpoint_matches_route": r.get("endpoint_matches_route"),
            "key_env_matches_provider": r.get("key_env_matches_provider"),
            "issues": issues,
        })
    return driver_rows


def _gw_config_out(config: dict) -> dict:
    config_out = {}
    for name in ("providers", "agents", "life"):
        row = config.get(name) if isinstance(
            config.get(name), dict) else {}
        config_out[name] = {
            "exists": row.get("exists"),
            "error": bool(row.get("error")),
            "duplicate_keys": row.get("duplicate_keys") or []}
    secrets = config.get("secrets") if isinstance(
        config.get("secrets"), dict) else {}
    config_out["secrets"] = {
        name: {"exists": (row or {}).get("exists"),
               "error": bool((row or {}).get("error"))}
        for name, row in secrets.items() if isinstance(row, dict)}
    return config_out


def _gw_issue_counts(all_issues: list) -> dict:
    return {level: sum(
        1 for i in all_issues
        if isinstance(i, dict) and i.get("level") == level)
        for level in ("error", "warn", "info")}


def gateway_view(env: dict | None = None, *,
                 config_dir: Path | str | None = None) -> dict:
    """gateway/magpie 配置一致性投影（第五十一批）。

    口径单一事实源 = swarm_doctor.gateway_states（第四十九
    批）：只读互核 providers/agents/life/GATEWAY_URL 四处
    声明，不联网不探活——usable/consistent 只表示配置形状
    与凭据存在性成立，不证明服务在监听或凭据有效（note
    明说）。endpoint 只透传形状摘要（scheme/host 类别/
    loopback/端口/路径类别），原文与 host 永不进投影；
    密钥只报设置与否、来源类别与 env 名，值永不进投影；
    配置文件路径不进投影，只报存在/解析错误/重复键。
    provider/driver/issue 清单封顶明说。env/config_dir
    注入时 hermetic（不偷读真配置/真密钥分区）；读面
    异常计数写 None + error 明说，不冒充无配置。
    """
    from agent_stack.apps.swarm.doctor import gateway_states

    e = dict(os.environ) if env is None else dict(env)
    try:
        st = gateway_states(e, config_dir)
    except Exception as exc:  # noqa: swallow（读面失败计数写 null 明示）
        return {"registry": None, "config": None,
                "provider_count": None, "usable_count": None,
                "not_usable_count": None, "unknown_usable_count": None,
                "providers": None, "providers_truncated": None,
                "agents": None, "gateway": None, "magpie": None,
                "issue_counts": None, "issues": None,
                "issues_truncated": None,
                "error": f"{type(exc).__name__}: {exc}",
                "note": "gateway 配置面读不出来，状态未知"
                        "（不是没有配置）",
                "source": _GATEWAY_SOURCE}
    providers = st.get("providers") if isinstance(st.get("providers"), list) else []
    prov_rows = _gw_provider_rows(providers)
    agents = st.get("agents") if isinstance(
        st.get("agents"), dict) else {}
    drivers = agents.get("drivers") if isinstance(agents.get("drivers"), list) else []
    driver_rows = _gw_driver_rows(drivers)

    def _summary(name: str) -> dict | None:
        row = st.get(name)
        if not isinstance(row, dict):
            return None
        out = {}
        for key, value in row.items():
            if key == "issues":
                out[key], out["issues_truncated"] = _gw_issues(value)
            elif key in ("endpoint", "agent_endpoint"):
                out[key] = _gw_endpoint(value)
            elif key in ("credential", "agent_credential",
                         "gateway_key"):
                out[key] = _gw_credential(value)
            elif key in ("life_gateway_url", "gateway_url") \
                    and isinstance(value, dict):
                out[key] = {k: (_gw_endpoint(v) if k == "endpoint"
                                else v)
                            for k, v in value.items()}
            elif key == "route" and isinstance(value, dict):
                out[key] = {k: value.get(k) for k in
                            ("endpoint_provider", "via", "usable")}
            else:
                out[key] = value
        return out

    config = st.get("config") if isinstance(
        st.get("config"), dict) else {}
    config_out = _gw_config_out(config)
    issues, issues_truncated = _gw_issues(st.get("issues"))
    all_issues = st.get("issues") if isinstance(st.get("issues"), list) else []
    issue_counts = _gw_issue_counts(all_issues)
    usable = [r["route"]["usable"] for r in prov_rows]
    return {
        "registry": st.get("registry"),
        "config": config_out,
        "provider_count": len(providers),
        "usable_count": sum(1 for u in usable if u is True),
        "not_usable_count": sum(1 for u in usable if u is False),
        "unknown_usable_count": sum(1 for u in usable if u is None),
        "providers": prov_rows,
        "providers_truncated": len(providers) > _GATEWAY_CAP,
        "agents": {"default": agents.get("default"),
                   "selected": agents.get("selected"),
                   "driver_count": len(drivers),
                   "drivers": driver_rows,
                   "drivers_truncated": len(drivers) > _GATEWAY_CAP},
        "gateway": _summary("gateway"),
        "magpie": _summary("magpie"),
        "issue_counts": issue_counts,
        "issues": issues, "issues_truncated": issues_truncated,
        "error": "",
        "note": str(st.get("note") or "")
                + "；usable/consistent 只表示配置形状与凭据"
                  "存在性成立，不证明服务在监听或凭据有效",
        "source": _GATEWAY_SOURCE,
    }

# ── 审计账本面（human-actions.jsonl）────────────────────────────────

_AUDIT_SOURCE = "human-actions.jsonl 审计账本（flow.human_actions）"


def _audit_unavailable(exc: OSError) -> dict:
    """审计账本读不出来：计数/分布/最近行一律 None，不写 0。"""
    return {"count": None, "valid_rows": None, "bad_rows": None,
            "total_lines": None, "truncated": None,
            "ledger_exists": None, "action_counts": None,
            "result_counts": None, "unknown_actions": None,
            "unknown_results": None,
            "who_counts": None, "who_distinct": None,
            "who_truncated": None, "who_other_count": None,
            "target_counts": None, "target_distinct": None,
            "target_truncated": None, "target_other_count": None,
            "recent": None,
            "segments": None, "archive_segments": None,
            "rotation": None,
            "error": f"{type(exc).__name__}: {exc}",
            "source": _AUDIT_SOURCE}


def audit_ledger(*, life: Path | None = None, recent: int = 10,
                 scan_limit: int = 2000) -> dict:
    """审计账本投影：最近审计行（脱敏）+ action/result 分布。

    只读跨轮转保留段拼读（ledger_rotation.read_ledger_lines，
    无锁快照不落 .lock），统计尾部 scan_limit 行窗口
    （truncated 明说窗口外还有，计数/分布都是窗口内真数；
    超保留窗口的历史已被轮转清理，total_lines 不是历史
    全量）。分布词表取 swarm_doctor.AUDIT_ACTIONS/
    AUDIT_RESULTS 单一事实源（第四十二批写入方核实口径），
    词表补零（零是数过为零）+ unknown 桶，词表外原值在
    unknown_actions/unknown_results 列计数（缺失/非字符串
    写 <missing>/JSON 形状，封顶 20 明说截断）。坏行计
    bad_rows 不进分布、不静默跳过。

    最近行只透传白名单字段 who/at/action/target/result/
    detail，其余键不整包透传；who/target/detail 过
    obslog.redact 密钥打码并截断——审计 detail 可能带人
    写的 note/失败原因原文，控制台不原样外泄。who/target
    分布（第四十四批）同窗口同 valid 行，走 doctor 的
    audit_who_target_counts 共用口径（脱敏截断形计数、
    清单封顶 20 明说、other/distinct 真数，封顶清单 +
    other = 窗口 valid 行数）。账本不存在 = 从未落审计，
    计数/分布真零；段读不出来计数全写 None + error 明说，
    不冒充空账本。
    """
    from agent_stack.apps.swarm.doctor import (
        AUDIT_ACTIONS, AUDIT_RESULTS, audit_who_target_counts)
    from agent_stack.flow import human_actions as HA
    from agent_stack.gateways.external import ledger_rotation as ROT
    from agent_stack.ports.obslog import redact

    path = HA.audit_path(life)
    try:
        scan = ROT.read_ledger_lines(path)
    except OSError as exc:  # noqa: swallow（读不出来计数写 null 明示）
        return _audit_unavailable(exc)
    window = scan["lines"][-max(1, int(scan_limit)):]
    action_counts = {a: 0 for a in (*AUDIT_ACTIONS, "unknown")}
    result_counts = {r: 0 for r in (*AUDIT_RESULTS, "unknown")}
    unknown_actions: dict[str, int] = {}
    unknown_results: dict[str, int] = {}
    rows: list[dict] = []
    raw_rows: list[dict] = []

    def _bucket(value, vocab, unknown: dict) -> str:
        if isinstance(value, str) and value in vocab:
            return value
        shown = "<missing>" if value is None else \
            value if isinstance(value, str) else \
            json.dumps(value, ensure_ascii=False)
        shown = redact(shown)[:80]
        unknown[shown] = unknown.get(shown, 0) + 1
        return "unknown"

    for line in window:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:  # noqa: swallow（坏行计数明示，不因一行丢整账）
            continue
        if not isinstance(row, dict):
            continue
        raw_rows.append(row)
        action = _bucket(row.get("action"), AUDIT_ACTIONS,
                         unknown_actions)
        result = _bucket(row.get("result"), AUDIT_RESULTS,
                         unknown_results)
        action_counts[action] += 1
        result_counts[result] += 1
        rows.append({
            "who": redact(str(row.get("who") or ""))[:60],
            "at": str(row.get("at") or ""),
            "action": redact(str(row.get("action") or ""))[:80],
            "target": redact(str(row.get("target") or ""))[:120],
            "result": redact(str(row.get("result") or ""))[:80],
            "detail": redact(str(row.get("detail") or ""))[:200],
        })

    def _capped(unknown: dict) -> tuple[dict, bool]:
        items = sorted(unknown.items(), key=lambda kv: (-kv[1], kv[0]))
        return dict(items[:20]), len(items) > 20

    ua, ua_trunc = _capped(unknown_actions)
    ur, ur_trunc = _capped(unknown_results)
    return {
        "count": len(rows), "valid_rows": len(rows),
        "bad_rows": len(window) - len(rows),
        "total_lines": len(scan["lines"]),
        "truncated": len(scan["lines"]) > max(1, int(scan_limit)),
        "ledger_exists": scan["exists"],
        "action_counts": action_counts,
        "result_counts": result_counts,
        "unknown_actions": ua, "unknown_results": ur,
        "unknown_actions_truncated": ua_trunc,
        "unknown_results_truncated": ur_trunc,
        **audit_who_target_counts(raw_rows),
        "recent": rows[-max(1, int(recent)):],
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "rotation": ROT.rotation_state(path),
        "error": "", "source": _AUDIT_SOURCE,
    }

# ── session 历史库面（session_items.db）─────────────────────────────

_SESSION_SOURCE = ("session_items 库（store.session_items，"
                   "doctor session_states 只读口径）")


def session_items_view(*, env: dict | None = None,
                       path: Path | str | None = None) -> dict:
    """session 历史库投影：库大小/session 数/条数/淘汰计数。

    口径单一事实源 = swarm_doctor.session_states（第四十三/
    四十四批）：只读三态打开（immutable/mode=ro/计数 null
    明说），不建目录不建库不落文件；库不存在计数真零，
    路径无从定位/读不出来计数全 None + error/note 明说，
    不冒充空库；meta 表未迁移累计淘汰/裁剪计数写 None
    不冒充 0，counters_since 明示起算时点。默认上限
    500 条/8 MiB/1000 session 是存储层默认口径，
    per-driver opts 可覆盖/关闭，投影无从核实际值
    （caps_note 明说）。不读 payload 内容、不验 sha256
    （integrity_verified=False 明示）。path 给了按注入
    env 定位（不偷读真库），env 给了整包注入，两者都
    不给读 os.environ 真口径。库路径本身不进投影
    （只给 path_source），控制台不需要文件系统细节。
    """
    from agent_stack.apps.swarm.doctor import session_states
    from agent_stack.store.session_items import SESSION_COUNTER_KEYS

    if path is not None:
        env = {"AGENT_STACK_SESSION_ITEMS_DB": str(path)}
    st = session_states(env)
    keys = ("path_source", "exists", "size_bytes", "wal_bytes",
            "db_file_bytes", "sessions", "total_items",
            "total_payload_bytes", "max_items_per_session",
            "max_payload_bytes_per_session",
            "sessions_over_default_max_items",
            "sessions_over_default_max_bytes", "bad_shape_rows",
            *SESSION_COUNTER_KEYS, "counters_since",
            "meta_table_exists", "oldest_created_at",
            "latest_created_at", "default_caps", "caps_note",
            "integrity_verified", "note")
    return {**{k: st.get(k) for k in keys},
            "error": st.get("error") or "",
            "source": _SESSION_SOURCE}
