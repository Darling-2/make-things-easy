"""swarm doctor 文本渲染（自 doctor.py 拆出）。"""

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

from agent_stack.apps.swarm.doctor_snapshot import schema_compatibility

def _dep_line_extras(d: dict) -> str:
    line = ""
    name = d["name"]
    if name == "agents_sdk" and d["available"]:
        line += (f"（版本 {d.get('version') or '未知'}"
                 "；形状面未 import 不探测，run 时核）")
    if name == "otel_sdk":
        line += _dep_otel_desc(d)
    if name == "tiktoken" and d["available"]:
        line += (f"（版本 {d.get('version') or '未知'}"
                 f"、编码 {d.get('encoding') or '未知'}"
                 "；编码形状未 import 不探测）")
    ver = d.get("version") if name == "orca_cli" else None
    if isinstance(ver, dict):
        line += (f"（版本 {ver.get('detected_version') or '未知'}"
                 f"、pin {ver.get('pinned_version') or '未 pin'}"
                 f"、状态 {ver.get('status')}"
                 f"、命令面核实 {ver.get('verified_command_surface')}）")
    if name == "hermes_cli":
        hver = d.get("version") or {}
        line += (f"（引擎 {d.get('engine') or '未知'}"
                 f"、命令来源 {d.get('command_source') or '未知'}"
                 f"、版本 {hver.get('detected_version') or '未知'}"
                 f"、状态 {hver.get('status') or '未知'}）")
    return line


def _render_dependencies(snap: dict, lines: list[str]) -> None:
    lines.append("可选依赖:")
    for d in snap["dependencies"]:
        line = (f"  {d['name']}: "
                f"{'可用' if d['available'] else '未装/不在 PATH'}")
        line += _dep_line_extras(d)
        lines.append(line)








def _render_triggers(snap: dict, lines: list[str]) -> None:
    triggers = snap.get("triggers") or {}
    if not triggers:
        return
    lines.append("触发源:")
    if triggers["error"]:
        lines.append(f"  配置校验失败（{triggers['error']}）")
    elif not triggers["config_exists"]:
        lines.append("  未声明（无 triggers.json，行为不变）")
    elif not triggers["sources"]:
        lines.append("  无 enabled 源")
    else:
        for r in triggers["sources"]:
            lines.append(_render_trigger_row(r))
    tledger = triggers.get("ledger") or {}
    lines.append(_render_trigger_ledger_line(tledger))








def _ledger_audit_extra(r: dict) -> str:
    if r["name"] != "audit" \
            or r.get("action_counts") is None:
        return ""
    out = (f"、action 分布 "
           f"{_dist_text(r['action_counts'])}"
           f"；result 分布 "
           f"{_dist_text(r['result_counts'])}"
           "（尾部窗口）")
    for field in ("who", "target"):
        counts = r.get(f"{field}_counts")
        if counts is not None:
            out += (
                f"；{field} 分布 {_dist_text(counts)}"
                f"（distinct "
                f"{r.get(f'{field}_distinct')}"
                + (f"，清单封顶、其余 "
                   f"{r.get(f'{field}_other_count')} 行"
                   if r.get(f"{field}_truncated")
                   else "")
                + "）")
    for field, zh in (("unknown_actions", "action"),
                      ("unknown_results", "result")):
        if r.get(field):
            out += (f"；词表外 {zh} "
                    f"{r[field]}"
                    + ("（清单截断）" if r.get(
                        f"{field}_truncated")
                       else ""))
    return out






def _ledger_state_desc(r: dict) -> str:
    if r["disabled"]:
        return "已关闭"
    if r["error"]:
        return f"读不出来（{r['error']}）"
    if r["exists"] is False:
        return "不存在（从未落账）"
    state = (f"总行 {r['total_lines']}、"
             + ("窗口" if r.get("scan_window") else "")
             + f"有效 {r['valid_rows']}、坏行 "
               f"{r['bad_rows']}"
             + ("、窗口截断" if r["truncated"] else ""))
    state += _ledger_decision_extra(r)
    state += _ledger_audit_extra(r)
    return state


def _render_ledger_row(r: dict) -> str:
    if r["path"] is None:
        return (f"  {r['label']}: 路径无从定位，"
                "大小/行数未知")
    size = ("未知" if r["size_bytes"] is None
            else f"{r['size_bytes']} 字节")
    state = _ledger_state_desc(r)
    state += _ledger_denial_trend_extra(r)
    rot = r["rotation"] or {}
    arch = _ledger_arch_desc(rot)
    return f"  {r['label']}: {size}、{state}、{arch}（{r['path']}）"


def _render_ledgers(snap: dict, lines: list[str]) -> None:
    ledgers = snap.get("ledgers") or {}
    if not ledgers:
        return
    th = ledgers["thresholds"]
    rot_cfg = th.get("rotation") or {}
    rot_desc = _ledger_rotation_desc(rot_cfg)
    lines.append(
        f"账本文件（{rot_desc}；警告阈值 大小≥{th['warn_bytes']} "
        f"字节/行数≥{th['warn_lines']}，扫描窗口 "
        f"{th['scan_window']} 行）:")
    for r in ledgers["ledgers"]:
        lines.append(_render_ledger_row(r))




def _render_gateway_line(gw: dict) -> str:
    life = gw.get("life_gateway_url") or {}
    gw_url = gw.get("gateway_url") or {}
    return (
        f"  gateway: provider "
        f"{'已声明' if gw.get('provider_declared') else '未声明'}"
        f"、endpoint {_endpoint_desc(gw.get('endpoint'))}"
        f"、凭据 {_credential_desc(gw.get('credential'))}"
        f"、可用 {gw.get('usable')}"
        f"、life gateway_url "
        f"{'已设置' if life.get('set') else '未设置'}"
        f"（与 provider 一致 {life.get('matches_provider')}）"
        f"、GATEWAY_URL "
        f"{'已设置' if gw_url.get('set') else '未设置'}"
        f"（来源 {gw_url.get('source') or '无'}、一致 "
        f"{gw_url.get('matches_provider')}）"
        f"、api-model 驱动 "
        f"{'已声明' if gw.get('agent_driver_declared') else '未声明'}"
        f"、一致性 {gw.get('consistent')}")


def _render_magpie_line(magpie: dict) -> str:
    return (
        f"  magpie: provider "
        f"{'已声明' if magpie.get('provider_declared') else '未声明'}"
        f"、direct {magpie.get('direct')}"
        f"、dynamic {magpie.get('dynamic')}"
        f"、endpoint {_endpoint_desc(magpie.get('endpoint'))}"
        f"、凭据 {_credential_desc(magpie.get('credential'))}"
        f"、agent 驱动 "
        f"{'已声明' if magpie.get('agent_declared') else '未声明'}"
        f"、endpoint 一致 {magpie.get('endpoint_match')}"
        f"、key env 一致 {magpie.get('key_env_match')}"
        f"、preset 一致 {magpie.get('provider_preset_match')}"
        f"、一致性 {magpie.get('consistent')}")


def _render_provider_line(row: dict) -> str:
    route = row.get("route") or {}
    return (
        f"  provider {row['name']}: {row.get('role')}"
        f"、endpoint {_endpoint_desc(row.get('endpoint'))}"
        f"、凭据 {_credential_desc(row.get('credential'))}"
        f"、路由 {route.get('endpoint_provider')}"
        f"（{'/'.join(route.get('via') or [])}）"
        f"、可用 {route.get('usable')}")


def _gateway_driver_lines(gateway: dict) -> list[str]:
    lines = []
    for row in (gateway.get("agents") or {}).get("drivers") \
            or []:
        if row.get("type") not in ("api", "http",
                                   "openai_agents",
                                   "agents_sdk"):
            continue
        cred = row.get("credential") or {}
        lines.append(
            f"  驱动 {row['name']}: {row.get('type')}"
            f"/{row.get('mode') or '-'}"
            f"、endpoint {_endpoint_desc(row.get('endpoint'))}"
            f"、api_key_env {cred.get('env') or '未声明'}"
            f"（进程 env {'已设置' if cred.get('set') else '缺失' if cred.get('set') is False else '不适用'}）"
            f"、选中 {row.get('selected')}")
    return lines


def _render_gateway(snap: dict, lines: list[str]) -> None:
    gateway = snap.get("model_gateway") or {}
    if not gateway:
        return
    registry = gateway.get("registry") or {}
    lines.append(
        "模型 gateway/magpie（不联网，endpoint 只报形状、"
        "密钥只报设置与否）:")
    lines.append(
        f"  providers: 来源 {registry.get('source')}、"
        f"default {registry.get('default') or '无'}、"
        f"egress {registry.get('egress') or '无'}、"
        f"共 {registry.get('provider_count')} 家")
    lines.append(_render_gateway_line(gateway.get("gateway") or {}))
    lines.append(_render_magpie_line(gateway.get("magpie") or {}))
    for row in gateway.get("providers") or []:
        lines.append(_render_provider_line(row))
    lines.extend(_gateway_driver_lines(gateway))
    info_count = sum(1 for i in gateway.get("issues") or []
                     if i.get("level") == "info")
    if info_count:
        lines.append(f"  gateway 面 info 提示 {info_count} 条"
                     "（只记行内，不进 warnings）")




def render_text(snap: dict) -> str:
    compat = schema_compatibility(snap)
    if compat["status"] == "current":
        schema_desc = f"schema v{compat['schema_version']}"
    elif compat["status"] == "legacy_unversioned":
        schema_desc = "schema 未版本化（遗留形状）"
    elif compat["status"] == "newer":
        schema_desc = (f"schema v{compat['schema_version']} "
                       "高于本模块支持版本")
    else:
        schema_desc = "schema 非法"
    lines = [f"swarm doctor: {snap['level']}（{schema_desc}）"]
    lines.append("开关:")
    for s in snap["switches"]:
        lines.append(f"  {s['name']}: {s['effective']}"
                     f"（默认 {s['default']}）"
                     + (f" — {s['note']}" if s["note"] else ""))
    lines.append("配置:")
    for c in snap["configs"]:
        state = f"{c['count']} 条" if c["exists"] and c["level"] == "ok" \
            else "校验失败" if c["exists"] else "不存在"
        lines.append(f"  {c['name']}: {state}（{c['path']}）")
    _render_dependencies(snap, lines)
    led = snap["ledger"]
    lines.append(f"账本隔离: 坏 topic {led['corrupt_topics']}、"
                 f"坏 unit {led['corrupt_units']}"
                 + ("（partial 扫描）" if led.get("partial") else ""))
    _render_a2a(snap, lines)
    _render_triggers(snap, lines)
    _render_ledgers(snap, lines)
    _render_session_items(snap, lines)
    _render_gateway(snap, lines)
    _render_performance(snap, lines)
    if snap["warnings"]:
        lines.append("警告:")
        for w in snap["warnings"]:
            lines.append(f"  [{w['level']}] {w['message']}"
                         f" → {w['remedy']}")
    return "\n".join(lines)
