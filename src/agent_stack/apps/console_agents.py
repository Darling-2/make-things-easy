"""控制台执行者/路由/沙箱概览数据层（自 apps/console.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/console.py 显式 re-export，
外部调用与测试不感知拆分。只读纪律沿用 console.py 原口径。
"""
from __future__ import annotations

import ast
import json
import os
import re
import threading
import time
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path

from agent_stack.apps.console_core import (
    _cached,
    _stack,
    DRIVER_KINDS,
    KIND_ALIAS,
    ROLE_FILE,
    SERVICE_FILE,
    agents_usage,
)
from agent_stack import __version__ as _VERSION
from agent_stack.contracts import PausedBy, TopicPhase
from agent_stack.runtime.paths import hermes_dir, home, life_dir, stack_root
from agent_stack.store.jsonio import read_json
from agent_stack.store.topic import TopicStore
from agent_stack.apps.needs_human import needs_human as _needs_human
from agent_stack.apps.console_blackboard import blackboard_state


# ── 执行者：本机可用 CLI agent / 路由 / 沙箱（只读）───────────────
def _ao_config(errors):
    from agent_stack.agents import drivers as DRIVERS
    from agent_stack.agents import shell as SHELL
    from agent_stack.runtime.paths import config_file

    agents_path = None
    try:
        agents_path = config_file("agents.json")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（路径解析失败：配置区显示空并明说）
        errors.append(f"agents.json 路径解析失败：{type(exc).__name__}: {exc}")
    cfg_exists = bool(agents_path is not None and agents_path.is_file())
    # DRIVERS.config 对坏 JSON 静默退回出厂默认（起会话热路径的容错），
    # 但视图上必须点名"文件在、解析失败"——否则会画成"配置为空"。
    if cfg_exists:
        try:
            _raw = json.loads(agents_path.read_text(encoding="utf-8"))
            if not isinstance(_raw, dict):
                errors.append("config/agents.json 必须是 JSON 对象")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（坏 JSON：明说后按默认展示）
            errors.append(
                f"config/agents.json 解析失败：{type(exc).__name__}: {exc}")
    raw_cfg: dict = {}
    try:
        raw_cfg = DRIVERS.config(reload=True)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到原始配置：下面 load 会报）
        errors.append(f"agents.json 读取失败：{type(exc).__name__}: {exc}")
    try:
        cfg = SHELL.load_agents_config(raw_cfg)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（坏/未来版本配置：明说后按可读部分展示）
        errors.append(f"agents.json 配置不可用：{exc}")
        cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    drivers_cfg = cfg.get("drivers") if isinstance(cfg.get("drivers"), dict) else {}
    schema_version = None
    sv = cfg.get("schema_version")
    if isinstance(sv, int) and not isinstance(sv, bool):
        schema_version = sv
    return agents_path, cfg_exists, cfg, drivers_cfg, schema_version, DRIVERS, SHELL


def _ao_safe_endpoint(raw: str, urlsplit) -> str:
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        host = sp.hostname or ""
        port = f":{sp.port}" if sp.port else ""
        return (f"{sp.scheme}://{host}{port}{sp.path}"
                if sp.scheme and host else raw.split("?")[0])
    except Exception:  # noqa: BLE001  # noqa: swallow（非法 URL：不显示，不猜）
        return ""


def _ao_agent_manifest(d: dict, name: str, drivers_cfg: dict, MANIFESTS,
                       errors: list[str]) -> dict:
    m = d.get("manifest")
    if isinstance(m, dict) and m:
        return m
    entry_opts = drivers_cfg.get(name)
    try:
        return MANIFESTS.manifest_for(
            name, entry_opts if isinstance(entry_opts, dict)
            else None) or {}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（manifest 坏了：字段留空并明说）
        errors.append(f"{name} 的 manifest 解析失败：{exc}")
        return {}


def _ao_driver_opts(drivers_cfg: dict, name: str) -> dict:
    opts_raw = drivers_cfg.get(name)
    if isinstance(opts_raw, dict):
        return opts_raw
    if isinstance(opts_raw, str):
        return {"type": opts_raw}
    return {}


def _ao_probe_item(item: dict, d: dict, m: dict, probe: bool, REGISTRY) -> None:
    # probe=True 时：PATH 上发现的 CLI 已在 build_registry 里探过；
    # 配置声明的 CLI 若二进制存在也补一次有界 --version（同样只证版本）。
    if not (probe and "probe" not in item and item["kind"] in (
            "cli", "hermes", "command") and item["available"]):
        return
    _cmd = str(d.get("command") or "")
    if not _cmd:
        return
    _vcmd = m.get("version_cmd") if isinstance(m, dict) else None
    if not (isinstance(_vcmd, list) and _vcmd):
        _vcmd = None
    try:
        item["probe"] = REGISTRY.probe_cli(_cmd, version_cmd=_vcmd)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（探测失败是结果不是异常）
        item["probe"] = {"ok": False, "version": "",
                         "error": f"{type(exc).__name__}: {exc}",
                         "proves": "binary+version only"}


def _ao_agent_item(d, drivers_cfg, probe, errors, MANIFESTS, REGISTRY, urlsplit):
    name = str(d.get("name") or "")
    m = _ao_agent_manifest(d, name, drivers_cfg, MANIFESTS, errors)
    item = {
        "name": name,
        "kind": str(d.get("kind") or "cli"),
        "available": bool(d.get("available")),
        "why": str(d.get("unavailable_why") or ""),
        "command": str(d.get("command") or ""),
        "configured": bool(d.get("configured")),
        "capabilities": [str(c) for c in (d.get("capabilities") or [])],
        "family": str(d.get("family") or ""),
        "protocols": [str(p) for p in (d.get("protocols") or [])],
        "native": bool(d.get("native") or m.get("native")),
        "template_source": str(
            d.get("template_source") or m.get("template_source") or ""),
        "argv_template": list(m.get("argv_template") or []),
        "resume": bool(m.get("resume")),
        "session_id_regex": bool(m.get("session_id_regex")),
    }
    if isinstance(d.get("probe"), dict):
        item["probe"] = d["probe"]
    # 端点只给脱敏后的 scheme://host:port/path（去掉 userinfo 与查询串，
    # 避免把带 token 的 URL 回显到页面）。
    opts = _ao_driver_opts(drivers_cfg, name)
    item["endpoint"] = _ao_safe_endpoint(str(opts.get("endpoint") or ""), urlsplit)
    _ao_probe_item(item, d, m, probe, REGISTRY)
    return item


def _ao_agents(reg, drivers_cfg, probe, errors, MANIFESTS, REGISTRY, urlsplit):
    agents: list[dict] = []
    by_name: dict[str, dict] = {}
    for d in sorted(reg, key=lambda x: str(x.get("name") or "")):
        item = _ao_agent_item(d, drivers_cfg, probe, errors,
                              MANIFESTS, REGISTRY, urlsplit)
        agents.append(item)
        by_name[str(d.get("name") or "")] = item
    return agents, by_name


def _ao_role_entries(cfg, drivers_cfg, by_name, DRIVERS):
    default = str(cfg.get("default") or "cli")
    fbs = cfg.get("fallbacks")
    fallbacks = [str(f) for f in fbs if str(f)] if isinstance(fbs, list) else []
    roles_cfg = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    roles: list[dict] = []
    for role in sorted(roles_cfg):
        raw = roles_cfg.get(role)
        if isinstance(raw, str):
            ent = {"type": raw}
        elif isinstance(raw, dict):
            ent = raw
        else:
            ent = {}
        driver_name = str(ent.get("driver") or default)
        opts_raw = drivers_cfg.get(driver_name)
        opts = opts_raw if isinstance(opts_raw, dict) else (
            {"type": opts_raw} if isinstance(opts_raw, str) else {})
        typ = str(ent.get("type") or opts.get("type")
                  or ("cli" if driver_name in DRIVERS.CLI_TYPES
                      else driver_name))
        r = by_name.get(driver_name)
        roles.append({
            "role": str(role), "driver": driver_name, "type": typ,
            "available": (bool(r.get("available")) if r else None),
            "why": (str(r.get("why") or "") if r
                    else "未声明且本机未发现（路由时 fail-closed）"),
        })
    return default, fallbacks, roles_cfg, roles


def _ao_route_state(reg, default, fallbacks, by_name, REGISTRY, DRIVERS):
    route = None
    if reg:
        try:
            # 默认执行者本身可用时直接命中默认；route() 的链路是
            # 「回退优先于默认」（为 Unit 显式指定设计），直接拿来做预览会
            # 把可用的默认说成被回退掉。
            avail_names = {d.get("name") for d in reg if d.get("available")}
            if default in avail_names:
                route = {"agent": default, "source": "default",
                         "degraded": False, "tried": [default]}
            else:
                route = REGISTRY.route(default_agent=default, registry=reg,
                                       fallbacks=fallbacks)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（预览算不出就留 null，不猜）
            route = {"error": f"{type(exc).__name__}: {exc}"}
    d_row = by_name.get(default)
    default_state = {
        "name": default,
        "known": (default in by_name or default in DRIVERS.CLI_TYPES),
        "available": (bool(d_row.get("available")) if d_row else None),
        "why": (str(d_row.get("why") or "") if d_row
                else ("内建 CLI 名称，由启动模板/二进制解析" if default in DRIVERS.CLI_TYPES
                      else "未在注册表：agents.json 未声明且本机未发现")),
    }
    return route, default_state


def _ao_sandbox(SPOLICY, platform):
    try:
        enabled, required, why = SPOLICY.decision()
        return {"mode": SPOLICY.mode(), "enabled": bool(enabled),
                "required": bool(required), "why": str(why),
                "platform": platform}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（策略读不到：enabled 写 null 不写关）
        return {"mode": "", "enabled": None, "required": None,
                "why": f"读不到沙箱策略：{type(exc).__name__}: {exc}",
                "platform": platform}


def _ao_engine(EXEC):
    try:
        from pathlib import Path as _Path
        ecfg = EXEC.config(reload=True)
        eng_name = str(ecfg.get("engine") or "hermes")
        engine: dict = {"engine": eng_name, "bin": "", "bin_exists": None,
                        "argv_template": [], "argv_template_ok": None}
        if eng_name == "command":
            tmpl = ecfg.get("argv_template")
            engine["argv_template"] = tmpl if isinstance(tmpl, list) else []
            engine["argv_template_ok"] = bool(engine["argv_template"])
        else:
            b = EXEC.engine_bin()
            engine["bin"] = b
            # engine_bin 只算路径（env > 配置 bin > ~/.local/bin），不验证存在；
            # 这里如实标出文件在不在，前端不把「默认路径」画成「已安装」。
            engine["bin_exists"] = bool(b and _Path(b).is_file())
        return engine
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（引擎配置读不到：写 null）
        return {"engine": None, "bin": "", "bin_exists": None,
                "argv_template": [], "argv_template_ok": None,
                "why": f"读不到执行引擎配置：{type(exc).__name__}: {exc}"}


def _ao_mcp_servers(cfg) -> list[dict]:
    mcp_servers: list[dict] = []
    mcp_cfg = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else {}
    for name in sorted(mcp_cfg):
        raw = mcp_cfg.get(name)
        ent = raw if isinstance(raw, dict) else {}
        url = str(ent.get("url") or "")
        cmd = str(ent.get("command") or "")
        mcp_servers.append({
            "name": str(name), "enabled": bool(ent.get("enabled")),
            "transport": "http" if url else ("stdio" if cmd else "unknown"),
            "target": url or cmd,
        })
    return mcp_servers


def _ao_role_prompts(errors):
    role_files: dict[str, dict] = {}
    skipped_prompts = 0
    rdir = _stack() / "roles"
    if rdir.is_dir():
        for f in sorted(rdir.glob("*.md")):
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                skipped_prompts += 1
                continue
            m = re.search(r"模型任务类型：\*\*([A-Za-z_]+)\*\*", text)
            role_files[f.stem] = {
                "file": f"roles/{f.name}", "lines": text.count("\n") + 1,
                "task_type": (m.group(1) if m else ""),
            }
    if skipped_prompts:
        errors.append(f"{skipped_prompts} 个角色提示词文件读不到（roles/*.md）")
    return role_files


def _ao_rolebook(roles_cfg, role_files, DRIVERS, SHELL, errors):
    # ── 内建角色名册：agents/roles 的 6 个角色 + 配置里出现的额外角色 ──
    # 事实源：ROLE_FILE（职责）/ flow.roles.runnable_roles（能否被规划者派活）/
    # roles/<role>.md（提示词档案与模型任务类型）/ backend_status(role)
    # （这个角色现在派发一轮能不能跑、不能跑怎么修）。
    try:
        from agent_stack.flow import roles as FLOW_ROLES
        runnable_set = set(FLOW_ROLES.runnable_roles())
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（读不到写 null 不写空集合）
        runnable_set = None
        errors.append(f"可派角色表读取失败：{type(exc).__name__}: {exc}")
    rolebook: list[dict] = []
    for role in sorted(set(ROLE_FILE) | set(roles_cfg)):
        raw_decl = roles_cfg.get(role)
        decl_driver = None
        if isinstance(raw_decl, str):
            decl_driver = raw_decl
        elif isinstance(raw_decl, dict):
            decl_driver = str(raw_decl.get("driver") or "") or None
        try:
            eff_name, eff_opts = DRIVERS.select(role)
            eff_type = str(eff_opts.get("type") or eff_name)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（解析不了明说）
            eff_name, eff_type = "", f"未解析：{type(exc).__name__}: {exc}"
        try:
            st = SHELL.backend_status(role)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（判定失败是结果不是异常）
            st = {"ok": None, "backend": "", "why": f"后端判定失败：{type(exc).__name__}: {exc}",
                  "hint": ""}
        pf = role_files.get(role)
        rolebook.append({
            "role": str(role),
            "desc": ROLE_FILE.get(role, ""),
            "builtin": role in ROLE_FILE,
            "runnable": (role in runnable_set) if runnable_set is not None else None,
            "prompt_file": (pf["file"] if pf else f"roles/{role}.md"),
            "prompt_exists": bool(pf),
            "prompt_lines": (pf["lines"] if pf else None),
            "task_type": (pf["task_type"] if pf else ""),
            "declared": role in roles_cfg,
            "declared_driver": decl_driver,
            "effective_agent": str(eff_name or ""),
            "effective_type": str(eff_type or ""),
            "can_dispatch": st.get("ok"),
            "backend": str(st.get("backend") or ""),
            "why": str(st.get("why") or ""),
            "hint": str(st.get("hint") or ""),
        })
    return rolebook


def _ao_kind_catalog(agents) -> list[dict]:
    # ── 驱动类型目录：当前代码真能构建的 kind，各被哪些已声明驱动使用 ──
    used_by: dict[str, list[str]] = {}
    for a in agents:
        k = KIND_ALIAS.get(str(a.get("kind") or "").lower(),
                           str(a.get("kind") or "").lower())
        if k:
            used_by.setdefault(k, []).append(str(a.get("name") or ""))
    catalog_kinds = {spec["kind"] for spec in DRIVER_KINDS}
    kinds: list[dict] = []
    for spec in DRIVER_KINDS:
        item = {k: v for k, v in spec.items() if k != "probe_opts"}
        item["used_by"] = used_by.get(spec["kind"], [])
        kinds.append(item)
    for k in sorted(set(used_by) - catalog_kinds):
        kinds.append({
            "kind": k, "aliases": [], "unknown": True,
            "label": f"未知类型 {k}", "label_en": f"Unknown kind {k}",
            "desc": "配置里写了当前代码不认识的驱动类型：起会话会 fail-closed 点名，不会静默换人执行。",
            "desc_en": "A driver kind this code does not recognise: starting a session fails closed by name instead of silently switching executors.",
            "needs": "改成 cli / acp / http / api / mailbox / orca / scripted / desktop / openai_agents / shell 之一",
            "needs_en": "use one of cli / acp / http / api / mailbox / orca / scripted / desktop / openai_agents / shell",
            "used_by": used_by[k],
        })
    return kinds


def _ao_onboarding(backend):
    # ── 首次上手判定（只读）：现在能不能跑第一个任务、差了哪一步 ──
    try:
        from agent_stack.apps import onboarding as ONBOARD
        ob = ONBOARD.quick_check(backend=backend)
        return {
            "ready": bool(ob.get("ready")),
            "verdict": str(ob.get("verdict") or ""),
            "checks": [c for c in (ob.get("checks") or []) if isinstance(c, dict)],
            "next_step": ob.get("next_step") if isinstance(ob.get("next_step"), dict) else None,
            "example_task": str(ob.get("example_task") or ""),
        }
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（判定读不到就留 null 并明说）
        return {"ready": None, "verdict": f"上手判定不可用：{type(exc).__name__}: {exc}",
                "checks": [], "next_step": None, "example_task": ""}


def _ao_backend(SHELL):
    # ── 默认后端能不能跑：系统自己的「首次使用闭环」判定 ──────────
    # 与 scripts/flow.py 受理、manager 巡检、autonomy 立项用的是同一个
    # 函数（agents/shell.backend_status），不是本页另编一套口径。
    try:
        return SHELL.backend_status()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（判定失败是结果不是异常）
        return {"ok": None, "backend": "", "why": f"后端判定失败：{type(exc).__name__}: {exc}",
                "hint": ""}


def agents_overview(*, probe: bool = False) -> dict:
    """执行者视图：本机能干活的是谁、怎么路由、沙箱怎么管（只读）。

    数据源全是既有事实源，不另立口径：
      · `agents/registry.build_registry`：PATH 发现 + agents.json 合并，
        available 只表示"二进制在 / endpoint 配了"，不证明登录态与 flag 语义；
      · `agents/manifests`：启动模板与 template_source（builtin-unverified /
        user-manifest / configured）；
      · `agents/shell.load_agents_config`：default / roles / fallbacks / mcp_servers；
      · `core/sandbox_policy`：平台沙箱决策（auto/required/off）。
    `probe=True` 时才逐个跑 `--version`（有界 2s），默认不起子进程。
    坏配置/读不到明说进 `errors`，不伪造可用；密钥面只给名字与目标，不回显值。
    """
    import sys as _sys
    from urllib.parse import urlsplit as _urlsplit
    from agent_stack.agents import manifests as MANIFESTS
    from agent_stack.agents import registry as REGISTRY
    from agent_stack.core import execution as EXEC
    from agent_stack.core import sandbox_policy as SPOLICY

    errors: list[str] = []
    (agents_path, cfg_exists, cfg, drivers_cfg, schema_version,
     DRIVERS, SHELL) = _ao_config(errors)
    try:
        reg = REGISTRY.build_registry(drivers_cfg, probe=bool(probe))
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（注册表构建失败：空表 + errors，不判整页死）
        reg = []
        errors.append(f"注册表构建失败：{type(exc).__name__}: {exc}")
    agents, by_name = _ao_agents(
        reg, drivers_cfg, probe, errors, MANIFESTS, REGISTRY, _urlsplit)
    default, fallbacks, roles_cfg, roles = _ao_role_entries(
        cfg, drivers_cfg, by_name, DRIVERS)
    route, default_state = _ao_route_state(
        reg, default, fallbacks, by_name, REGISTRY, DRIVERS)
    platform = _sys.platform
    sandbox = _ao_sandbox(SPOLICY, platform)
    engine = _ao_engine(EXEC)
    mcp_servers = _ao_mcp_servers(cfg)
    try:
        known_manifests = MANIFESTS.known_names()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（agents.d 坏文件：清单留空并明说）
        known_manifests = []
        errors.append(f"已知 CLI 清单读取失败：{type(exc).__name__}: {exc}")
    backend = _ao_backend(SHELL)
    role_files = _ao_role_prompts(errors)
    rolebook = _ao_rolebook(roles_cfg, role_files, DRIVERS, SHELL, errors)
    kinds = _ao_kind_catalog(agents)
    onboarding = _ao_onboarding(backend)
    mechanisms = [{"role": k, "desc": v} for k, v in SERVICE_FILE.items()]
    try:
        usage = _cached("agents", 30.0, agents_usage)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（画像读不到：留 null 不写零调用）
        usage = {"hermes": [], "gateway": None, "hermes_ok": False, "gateway_ok": False,
                 "why": f"{type(exc).__name__}: {exc}"}
    return {
        "ok": not errors,
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "platform": platform,
        "config": {
            "path": str(agents_path) if agents_path is not None else "",
            "exists": cfg_exists,
            "schema_version": schema_version,
            "probed": bool(probe),
        },
        "default": default,
        "default_state": default_state,
        "fallbacks": fallbacks,
        "roles": roles,
        "route": route,
        "agents": agents,
        "summary": {
            "total": len(agents),
            "available": sum(1 for a in agents if a.get("available")),
            "configured": sum(1 for a in agents if a.get("configured")),
            "builtin_known": len(MANIFESTS.BUILTIN),
        },
        "known_manifests": known_manifests,
        "sandbox": sandbox,
        "engine": engine,
        "mcp_servers": mcp_servers,
        "backend": backend,
        "rolebook": rolebook,
        "kinds": kinds,
        "onboarding": onboarding,
        "mechanisms": mechanisms,
        "usage": usage,
        "errors": errors,
    }


__all__ = ["overview", "topics", "topic_detail", "sessions", "events",
           "agents_overview",
           "architecture", "settings", "action", "units", "topology",
           "topic_graph", "session_messages", "topic_timeline", "topic_topology",
           "topic_trace", "diagnostics",
           "tasks_topology", "blackboard_state", "metrics", "LAYERS", "LAYER_DESC",
           "ROLE_FILE",
           "SERVICE_FILE",
           "ENTRYPOINTS", "PIPELINE", "PIPELINE_CN", "SIDES"]
