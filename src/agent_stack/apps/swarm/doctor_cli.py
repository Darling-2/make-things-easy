"""swarm doctor CLI 参数解析、trend/diff 子模式与 main 入口（自 doctor.py 拆出）。"""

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

from agent_stack.apps.swarm.doctor_diff import (
    DIFF_SCHEMA_VERSION, diff_snapshots, render_diff_text,
)
from agent_stack.apps.swarm.doctor_history import (
    HISTORY_DIR_ENV, HISTORY_KEEP_DEFAULT, HISTORY_KEEP_ENV,
    _history_keep, _keep_value, _load_snapshot_file,
    archive_snapshot, diff_latest,
)
from agent_stack.apps.swarm.doctor_trend import (
    TREND_ALERT_DEFAULT_ERROR_STREAK,
    TREND_ALERT_DEFAULT_WORSENED_STEPS, TREND_DEFAULT_LIMIT,
    TREND_SCHEMA_VERSION, history_trend, render_trend_text,
)
from agent_stack.apps.swarm.doctor_export import (
    EXPORT_DIR_ENV, EXPORT_KEEP_DEFAULT, EXPORT_KEEP_ENV,
    TREND_EXPORT_FORMATS, TREND_EXPORT_SCHEMA_VERSION,
    list_trend_exports, render_trend_export, rotate_trend_export,
    write_trend_export_file,
)
from agent_stack.apps.swarm.doctor_render import render_text
from agent_stack.apps.swarm.doctor_snapshot import (
    schema_compatibility, snapshot, validate_snapshot,
)


# CLI 参数表单一事实源（第六十四批）：薄入口
# scripts/swarm-doctor.py 引用这两张表放行已知参数形状，
# 不再各存一份。布尔开关重复给出幂等；带值参数重复给出
# 是用法错（静默 last-wins 会把存档/导出悄悄改到第二个
# 目的地）。--diff/--help/-h 是模式/说明词，不进两表，
# 但同样不许被当作带值参数的值吞掉。
CLI_BOOLEAN_FLAGS = ("--json", "--no-archive", "--diff-latest",
                     "--trend", "--trend-alert",
                     "--trend-export-stdout")
CLI_VALUE_FLAGS = ("--archive-dir", "--history-keep",
                   "--trend-limit", "--trend-alert-worsened",
                   "--trend-alert-error-streak", "--trend-export",
                   "--trend-export-file", "--trend-export-dir",
                   "--trend-export-keep")
_CLI_KNOWN_FLAGS = frozenset(
    CLI_BOOLEAN_FLAGS + CLI_VALUE_FLAGS
    + ("--diff", "--help", "-h"))
# 模式专属参数：用错模式时明说模式不符，不报笼统未知参数。
_SELF_ONLY_FLAGS = ("--no-archive", "--diff-latest",
                    "--history-keep")
_TREND_ONLY_FLAGS = ("--trend-limit", "--trend-alert",
                     "--trend-alert-worsened",
                     "--trend-alert-error-streak",
                     "--trend-export", "--trend-export-stdout",
                     "--trend-export-file", "--trend-export-dir",
                     "--trend-export-keep")


def _flag_value_error(flag: str, value: str) -> str | None:
    """带值参数的值若是已知参数词，判缺参数值（第六十四批）。

    --archive-dir --trend 此前把 --trend 当目录名并劫持到
    trend 模式跑出 rc=1 的假趋势；目录真叫 --trend 请写
    ./--trend。未知 --词不拦（可能是部署方目录名）。
    """
    if value in _CLI_KNOWN_FLAGS:
        return (f"{flag} 缺参数值（下一项 {value} 是参数，"
                f"不是值）")
    return None


def _trend_usage_error(message: str) -> int:
    print(f"swarm doctor trend: {message}\n{_MAIN_USAGE}", file=sys.stderr)
    return 2


def _trend_parse_value_flag(arg: str, value: str, opts: dict):
    if arg == "--trend-export":
        if value not in TREND_EXPORT_FORMATS:
            return _trend_usage_error(
                "--trend-export 须为 " + "/".join(TREND_EXPORT_FORMATS)
                + f"（{value!r}）")
        opts["export"] = value
    elif arg == "--trend-export-file":
        if not value.strip():
            return _trend_usage_error("--trend-export-file 不能是空路径")
        opts["export_file"] = value
    elif arg == "--archive-dir":
        if not value.strip():
            return _trend_usage_error("--archive-dir 不能是空路径")
        opts["archive_dir"] = value
    elif arg == "--trend-export-dir":
        if not value.strip():
            return _trend_usage_error("--trend-export-dir 不能是空路径")
        opts["export_dir"] = value
        opts["export_dir_flag"] = True
    elif arg == "--trend-export-keep":
        keep, err = _keep_value(value, "--trend-export-keep",
                                "至少保留最新一份导出")
        if err is not None:
            return _trend_usage_error(err)
        opts["export_keep"] = keep
    else:
        limit, err = _history_keep(value, arg)
        if err is not None:
            return _trend_usage_error(err)
        if arg == "--trend-limit":
            opts["limit"] = limit
        elif arg == "--trend-alert-worsened":
            opts["alert_worsened"] = limit
            opts["alert_gate"] = True
        else:
            opts["alert_error_streak"] = limit
            opts["alert_gate"] = True
    return None


def _trend_parse_args(args: list[str]):
    opts = {"json": False, "archive_dir": None, "limit": None,
            "alert_gate": False, "alert_worsened": None,
            "alert_error_streak": None, "export": None,
            "export_file": None, "export_dir": None,
            "export_dir_flag": False, "export_keep": None,
            "export_stdout": False}
    seen_value_flags: set[str] = set()
    value_flags = ("--archive-dir", "--trend-limit",
                   "--trend-alert-worsened",
                   "--trend-alert-error-streak",
                   "--trend-export", "--trend-export-file",
                   "--trend-export-dir", "--trend-export-keep")
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--trend":
            pass
        elif arg == "--json":
            opts["json"] = True
        elif arg == "--trend-alert":
            opts["alert_gate"] = True
        elif arg == "--trend-export-stdout":
            opts["export_stdout"] = True
        elif arg in _SELF_ONLY_FLAGS:
            return None, _trend_usage_error(
                f"{arg} 是自检模式参数，不能与 --trend 同用")
        elif arg in value_flags:
            if arg in seen_value_flags:
                return None, _trend_usage_error(
                    f"{arg} 重复给出（带值参数只给一次，不静默取最后一个）")
            seen_value_flags.add(arg)
            if i + 1 >= len(args):
                return None, _trend_usage_error(f"{arg} 缺参数值")
            value = args[i + 1]
            value_err = _flag_value_error(arg, value)
            if value_err is not None:
                return None, _trend_usage_error(value_err)
            i += 1
            rc = _trend_parse_value_flag(arg, value, opts)
            if rc is not None:
                return None, rc
        else:
            return None, _trend_usage_error(f"未知参数 {arg}")
        i += 1
    return opts, None


def _trend_validate_stdout(opts: dict):
    checks = [
        (opts["json"] and opts["export"],
         "--json 与 --trend-export 不能同用（两种 stdout 形态）"),
        (opts["export_stdout"] and not opts["export"],
         "--trend-export-stdout 须配 --trend-export csv|jsonl 明示格式（不猜格式）"),
        (opts["export_stdout"] and opts["export_file"],
         "--trend-export-stdout 与 --trend-export-file 不能同用（stdout 与单份落文件二选一）"),
        (opts["export_stdout"] and opts["export_dir_flag"],
         "--trend-export-stdout 与 --trend-export-dir 不能同用（stdout 与轮转落目录二选一）"),
        (opts["export_stdout"] and opts["export_keep"] is not None,
         "--trend-export-stdout 与 --trend-export-keep 不能同用（keep 只对轮转落目录有意义）"),
    ]
    for bad, message in checks:
        if bad:
            return _trend_usage_error(message)
    return None


def _trend_validate_file_dir(opts: dict):
    checks = [
        (opts["export_file"] and not opts["export"],
         "--trend-export-file 须配 --trend-export csv|jsonl 明示格式（不按文件后缀猜）"),
        (opts["export_dir_flag"] and not opts["export"],
         "--trend-export-dir 须配 --trend-export csv|jsonl 明示格式（不按目录猜）"),
        (opts["export_dir_flag"] and opts["export_file"],
         "--trend-export-dir 与 --trend-export-file 不能同用（轮转落目录与单份落文件二选一）"),
        (opts["export_keep"] is not None
         and (not opts["export"] or opts["export_file"]),
         "--trend-export-keep 须配 --trend-export 与轮转目录"
         f"（--trend-export-dir 或 env {EXPORT_DIR_ENV}）"),
    ]
    for bad, message in checks:
        if bad:
            return _trend_usage_error(message)
    return None


def _trend_resolve_options(opts: dict):
    env_export_suppressed = False
    if not opts["export_dir"] and not opts["export_file"]:
        env_export_dir = os.environ.get(EXPORT_DIR_ENV, "").strip()
        if env_export_dir and opts["export_stdout"]:
            env_export_suppressed = True
        elif env_export_dir:
            opts["export_dir"] = env_export_dir
    if opts["export_keep"] is not None and not opts["export_dir"]:
        return False, env_export_suppressed, _trend_usage_error(
            "--trend-export-keep 需要轮转目录：给 --trend-export-dir 或设 env "
            f"{EXPORT_DIR_ENV}")
    rotating = bool(opts["export"] and opts["export_dir"]
                    and not opts["export_file"]
                    and not opts["export_stdout"])
    if rotating and opts["export_keep"] is None:
        env_keep = os.environ.get(EXPORT_KEEP_ENV, "").strip()
        if env_keep:
            keep, err = _keep_value(env_keep, EXPORT_KEEP_ENV,
                                    "至少保留最新一份导出")
            if err is not None:
                return False, env_export_suppressed, _trend_usage_error(err)
            opts["export_keep"] = keep
        else:
            opts["export_keep"] = EXPORT_KEEP_DEFAULT
    if not opts["archive_dir"]:
        env_dir = os.environ.get(HISTORY_DIR_ENV, "").strip()
        if env_dir:
            opts["archive_dir"] = env_dir
    if not opts["archive_dir"]:
        return False, env_export_suppressed, _trend_usage_error(
            f"需要存档目录：给 --archive-dir 或设 env {HISTORY_DIR_ENV}")
    return rotating, env_export_suppressed, None


def _trend_emit(trend: dict, opts: dict, rotating: bool, gate_note: str,
                alert_triggered: bool, env_export_suppressed: bool) -> bool:
    export_failed = False
    if rotating:
        outcome = rotate_trend_export(
            trend, opts["export"], opts["export_dir"], opts["export_keep"])
        if outcome["written"]:
            print(f"  趋势导出已轮转落文件 {outcome['name']}"
                  f"（{outcome['format']}，{outcome['rows']} 行，"
                  f"{outcome['bytes']} 字节，保留 "
                  f"{outcome['kept']}/{outcome['keep']} 份"
                  + (f"，轮转删 {len(outcome['pruned'])} 份"
                     if outcome["pruned"] else "")
                  + "，0600、不覆盖）", file=sys.stderr)
        for err in outcome["errors"]:
            print(f"swarm doctor trend: {err}", file=sys.stderr)
        export_failed = bool(outcome["errors"])
        print(gate_note, file=sys.stderr)
    elif opts["export"] and opts["export_file"]:
        outcome = write_trend_export_file(
            trend, opts["export"], opts["export_file"])
        if outcome["written"]:
            print(f"  趋势导出已原子落文件 {outcome['name']}"
                  f"（{outcome['format']}，{outcome['rows']} 行，"
                  f"{outcome['bytes']} 字节，0600、不覆盖）",
                  file=sys.stderr)
        for err in outcome["errors"]:
            print(f"swarm doctor trend: {err}", file=sys.stderr)
        export_failed = bool(outcome["errors"])
        print(gate_note, file=sys.stderr)
    elif opts["export"]:
        sys.stdout.write(render_trend_export(trend, opts["export"]))
        if env_export_suppressed:
            print("  显式 --trend-export-stdout 压过 env "
                  f"{EXPORT_DIR_ENV} 轮转目录：本次只打 "
                  "stdout，不建目录、不落文件、不轮转",
                  file=sys.stderr)
        print(gate_note, file=sys.stderr)
    elif opts["json"]:
        payload = dict(trend)
        payload["alert_gate"] = {
            "enabled": opts["alert_gate"],
            "triggered": alert_triggered,
            "note": "闸开启时告警触发退出 1；只加严不放松"
                    "无可用/坏存档/最新 error 的既有口径"
                    if opts["alert_gate"] else
                    "闸未开启，告警只报告不影响退出码"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_trend_text(trend))
        print(gate_note)
    return export_failed


def _trend_main(args: list[str]) -> int:
    """--trend [--archive-dir <dir>] [--trend-limit <N>] [--json]
    [--trend-alert] ...（只读已有存档，不生成新 snapshot、不存档、
    不轮转；退出码 0 正常，1 无可用/坏存档/最新 error/告警触发/
    导出失败，2 用法错）。"""
    opts, rc = _trend_parse_args(args)
    if rc is not None:
        return rc
    rc = _trend_validate_stdout(opts)
    if rc is not None:
        return rc
    rc = _trend_validate_file_dir(opts)
    if rc is not None:
        return rc
    rotating, env_export_suppressed, rc = _trend_resolve_options(opts)
    if rc is not None:
        return rc
    trend = history_trend(
        opts["archive_dir"],
        opts["limit"] if opts["limit"] is not None
        else TREND_DEFAULT_LIMIT,
        alert_worsened_steps=opts["alert_worsened"]
        if opts["alert_worsened"] is not None
        else TREND_ALERT_DEFAULT_WORSENED_STEPS,
        alert_error_streak=opts["alert_error_streak"]
        if opts["alert_error_streak"] is not None
        else TREND_ALERT_DEFAULT_ERROR_STREAK)
    alert_triggered = bool(trend["alerts"]["triggered"])
    gate_note = ("  趋势告警闸 "
                 + ("已开启：" + ("触发，退出 1" if alert_triggered
                                   else "未触发")
                    if opts["alert_gate"] else
                    "未开启（告警只报告不影响退出码；"
                    "--trend-alert 开启）"))
    export_failed = _trend_emit(
        trend, opts, rotating, gate_note, alert_triggered,
        env_export_suppressed)
    if trend["errors"] or trend["skipped"] \
            or not trend["included"] \
            or trend["level"]["latest"] == "error" \
            or (opts["alert_gate"] and alert_triggered) \
            or export_failed:
        return 1
    return 0


def _diff_main(args: list[str]) -> int:
    """--diff before.json after.json [--json]（第五十四批）。

    退出码：0 未变差（含 improved/changed/unchanged），1 变差
    或不可比，2 用法/读文件/JSON 错误。不跑新 snapshot，只比
    两份已存报告（部署前后各存一份 --json 即可作回归闸）。
    """
    as_json = "--json" in args
    rest = [a for a in args if a != "--json"]
    if len(rest) != 3 or rest[0] != "--diff":
        print("用法: swarm-doctor.py --diff <before.json> "
              "<after.json> [--json]", file=sys.stderr)
        return 2
    before, err = _load_snapshot_file(rest[1])
    if err is None:
        after, err = _load_snapshot_file(rest[2])
    if err is not None:
        print(f"swarm doctor diff: {err}", file=sys.stderr)
        return 2
    diff = diff_snapshots(before, after)
    if as_json:
        print(json.dumps(diff, ensure_ascii=False, indent=2))
    else:
        print(render_diff_text(diff))
    verdict = diff["summary"]["verdict"]
    return 1 if verdict in ("worsened", "incomparable") else 0


# usage 单一事实源（第六十四批）：薄入口直接引用 CLI_USAGE，
# 不再各存一份。--help 只独立给出（详细说明在薄脚本
# docstring），与其它参数同用是用法错。
CLI_USAGE = ("用法: swarm-doctor.py [--json] "
             "[--archive-dir <dir> | --no-archive] "
             "[--history-keep <N>] [--diff-latest] | "
             "--diff <before.json> <after.json> [--json] | "
             "--trend [--archive-dir <dir>] "
             "[--trend-limit <N>] [--trend-alert] "
             "[--trend-alert-worsened <N>] "
             "[--trend-alert-error-streak <N>] "
             "[--trend-export csv|jsonl "
             "[--trend-export-stdout | "
             "--trend-export-file <path> | "
             "--trend-export-dir <dir> "
             "[--trend-export-keep <N>]]] [--json] | --help")
_MAIN_USAGE = CLI_USAGE


def _main_parse_value_arg(arg: str, args: list[str], i: int,
                          seen_value_flags: set, opts: dict):
    """解析带值参数，返回 (error, next_index, keep_explicit)。"""
    if arg in seen_value_flags:
        return (f"{arg} 重复给出（带值参数只给"
                f"一次，不静默取最后一个）", i, False)
    seen_value_flags.add(arg)
    if i + 1 >= len(args):
        return f"{arg} 缺参数值", i, False
    value = args[i + 1]
    value_err = _flag_value_error(arg, value)
    if value_err is not None:
        return value_err, i, False
    if arg == "--archive-dir":
        if not value.strip():
            return "--archive-dir 不能是空路径", i + 1, False
        opts["archive_dir"] = value
        return None, i + 1, False
    keep, err = _history_keep(value, "--history-keep")
    if err is not None:
        return err, i + 1, False
    opts["keep"] = keep
    return None, i + 1, True


def _main_validate_opts(opts: dict, keep_explicit: bool):
    if opts["no_archive"] and opts["archive_dir"]:
        return "--archive-dir 与 --no-archive 冲突"
    if opts["no_archive"] and opts["diff_latest"]:
        return "--diff-latest 需要存档目录，不能配 --no-archive"
    if not opts["archive_dir"] and not opts["no_archive"]:
        env_dir = os.environ.get(HISTORY_DIR_ENV, "").strip()
        if env_dir:
            opts["archive_dir"] = env_dir
    if keep_explicit and not opts["archive_dir"]:
        # 第六十四批：显式 keep 却无存档目的地此前静默忽略
        # 跑完自检，写错命令假装生效；env keep 无存档时仍
        # 不咨询（部署级 env 不因本次不存档报错）。
        return ("--history-keep 须配存档目录"
                "（--archive-dir 或 env "
                f"{HISTORY_DIR_ENV}）；无存档时保留份数"
                "无意义，不静默忽略")
    if opts["diff_latest"] and not opts["archive_dir"]:
        return ("--diff-latest 需要存档目录：给 --archive-dir "
                f"或设 env {HISTORY_DIR_ENV}")
    return None


def _main_resolve_keep(opts: dict):
    if opts["keep"] is not None:
        return None
    env_keep = os.environ.get(HISTORY_KEEP_ENV, "").strip()
    if env_keep and opts["archive_dir"]:
        keep, err = _history_keep(env_keep, HISTORY_KEEP_ENV)
        if err is not None:
            return err
        opts["keep"] = keep
    else:
        opts["keep"] = HISTORY_KEEP_DEFAULT
    return None


def _parse_main_args(args: list[str]):
    """解析自检模式参数，返回 (opts, error)。

    存档显式 opt-in：--archive-dir 优先于 env
    AGENT_STACK_DOCTOR_HISTORY_DIR，--no-archive 压过 env。
    --diff-latest 必须有存档目录（没有上一份可比的来源）。
    未知参数/缺值/冲突一律 error（退出 2），不静默忽略。
    """
    opts = {"json": False, "archive_dir": None, "no_archive": False,
            "keep": None, "diff_latest": False}
    seen_value_flags: set[str] = set()
    keep_explicit = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--json":
            opts["json"] = True
        elif arg == "--no-archive":
            opts["no_archive"] = True
        elif arg == "--diff-latest":
            opts["diff_latest"] = True
        elif arg in ("--archive-dir", "--history-keep"):
            parse_err, i, flag_keep = _main_parse_value_arg(
                arg, args, i, seen_value_flags, opts)
            if parse_err is not None:
                return None, parse_err
            keep_explicit = keep_explicit or flag_keep
        else:
            return None, f"未知参数 {arg}"
        i += 1
    err = _main_validate_opts(opts, keep_explicit)
    if err is not None:
        return None, err
    err = _main_resolve_keep(opts)
    if err is not None:
        return None, err
    return opts, None


def _configure_stdio_utf8() -> None:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")


def _main_early(args: list[str]) -> int | None:
    if args in (["--help"], ["-h"]):
        # 与薄脚本同口径（第六十四批）：独立 --help/-h 退出
        # 0；详细说明在薄脚本 docstring，模块入口给 usage
        # 并指过去，不报未知参数。与其它参数同用仍用法错。
        print(CLI_USAGE)
        print("详细说明: scripts/swarm-doctor.py --help")
        return 0
    for flag in _TREND_ONLY_FLAGS:
        if flag in args and "--trend" not in args:
            print(f"swarm doctor: {flag} 是 trend 模式参数，"
                  f"须配 --trend\n{_MAIN_USAGE}",
                  file=sys.stderr)
            return 2
    if "--diff" in args and "--trend" in args:
        print(f"swarm doctor: --diff 与 --trend 不能同用\n"
              f"{_MAIN_USAGE}", file=sys.stderr)
        return 2
    if "--diff" in args:
        return _diff_main(args)
    if "--trend" in args:
        return _trend_main(args)
    return None


def _main_diff_latest(snap: dict, opts: dict, errors: list) -> int:
    outcome = diff_latest(snap, opts["archive_dir"],
                          opts["keep"])
    diff, history = outcome["diff"], outcome["history"]
    if opts["json"]:
        payload = dict(diff) if diff is not None else {
            "diff_schema_version": DIFF_SCHEMA_VERSION,
            "comparable": False, "summary": None}
        payload["history"] = history
        print(json.dumps(payload, ensure_ascii=False, indent=2,
                         default=str))
    else:
        if diff is not None:
            print(render_diff_text(diff))
        for line in _render_history_lines(history):
            print(line)
    if errors:
        print("swarm doctor: snapshot 契约校验失败："
              + "；".join(errors), file=sys.stderr)
        return 1
    if history["errors"]:
        return 1
    if diff is not None and diff["summary"]["verdict"] in (
            "worsened", "incomparable"):
        return 1
    return 1 if snap["level"] == "error" else 0


def _main_emit_snapshot(snap: dict, opts: dict, history) -> None:
    if opts["json"]:
        # 发射前自校验（第五十三批）：坏契约不静默当正常报告
        # 发出去——JSON 仍打 stdout 供诊断，stderr 明说校验
        # 失败并以退出 1 信号（doctor 自身坏了，不是 level 口径）。
        # 存档结果走 stderr，不污染 stdout 的 snapshot 契约。
        print(json.dumps(snap, ensure_ascii=False, indent=2,
                         default=str))
        if history is not None:
            for line in _render_history_lines(
                    {**history, "first": False, "previous": None}):
                print(line, file=sys.stderr)
    else:
        print(render_text(snap))
        if history is not None:
            for line in _render_history_lines(
                    {**history, "first": False, "previous": None}):
                print(line)


def main(argv: list[str] | None = None) -> int:
    return _main_impl(argv, snapshot_fn=snapshot)


def _main_impl(argv: list[str] | None = None, *,
               snapshot_fn=None) -> int:
    # 中文报告/闸注走 stdout/stderr：Windows 管道默认 cp1252
    # 会 UnicodeEncodeError，入口钉 UTF-8（同 run-local 口径）。
    _configure_stdio_utf8()
    args = list(sys.argv[1:] if argv is None else argv)
    early = _main_early(args)
    if early is not None:
        return early
    opts, parse_err = _parse_main_args(args)
    if parse_err is not None:
        print(f"swarm doctor: {parse_err}\n{_MAIN_USAGE}",
              file=sys.stderr)
        return 2
    snap = (snapshot_fn or snapshot)()
    errors = validate_snapshot(snap)
    if opts["diff_latest"]:
        return _main_diff_latest(snap, opts, errors)
    history = None
    if opts["archive_dir"] and not errors:
        history = archive_snapshot(snap, opts["archive_dir"],
                                   opts["keep"])
    _main_emit_snapshot(snap, opts, history)
    if errors:
        print("swarm doctor: snapshot 契约校验失败："
              + "；".join(errors), file=sys.stderr)
        return 1
    if history is not None and history["errors"]:
        return 1
    return 1 if snap["level"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
