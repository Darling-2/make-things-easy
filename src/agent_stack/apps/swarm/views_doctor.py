"""swarm 视图：doctor 历史/导出扫描助手（自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

_HISTORY_ERROR_CODES = {
    "bad_json": "bad_json",
    "newer_schema": "newer_schema",
    "unreadable": "unreadable",
    "contract_invalid": "bad_shape",
    "invalid_schema": "bad_shape",
    "bad_shape": "bad_shape",
}
ALERT_WORSENED_ENV = "AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS"
ALERT_ERROR_STREAK_ENV = "AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK"
EXPORT_DIR_ENV = "AGENT_STACK_DOCTOR_EXPORT_DIR"
_EXPORT_FORMATS = (".csv", ".jsonl")
_EXPORT_HEAD_BYTES = 65536


def _archived_at(timestamp: str | None) -> str | None:
    """history_trend 的 ISO 时间戳 → 控制台展示形；缺席写 None。"""
    if not timestamp:
        return None
    return timestamp.replace("T", " ").split(".")[0] + " UTC"


def _history_rows(trend: dict) -> list[dict]:
    """history_trend points+skipped → 窗口摘要行（旧→新）。

    可读行只带 level/警告数/schema/兼容状态，不回显 snapshot
    正文；warnings_count 是 doctor 口径的有效警告数（warn+
    error，坏行另计 warnings_malformed），与 --trend 同账。
    坏档行 level/警告数写 None，error 给本面词表、error_code
    给 doctor 精确分类，不在本面另判坏档。
    """
    rows = []
    for point in trend["points"]:
        warnings = point["warnings"]
        rows.append({
            "name": point["name"],
            "archived_at": _archived_at(point["timestamp"]),
            "level": point["level"],
            "warnings_count": warnings["total"],
            "warnings_malformed": warnings["malformed"],
            "schema_version": point["schema_version"],
            "compatibility": point["compatibility"],
            "readable": True, "error": "", "error_code": ""})
    for skipped in trend["skipped"]:
        code = skipped.get("code") or "bad_shape"
        rows.append({
            "name": skipped["name"],
            "archived_at": _archived_at(skipped.get("timestamp")),
            "level": None, "warnings_count": None,
            "warnings_malformed": None,
            "schema_version": skipped.get("schema_version"),
            "compatibility": None,
            "readable": False,
            "error": _HISTORY_ERROR_CODES.get(code, "bad_shape"),
            "error_code": code})
    # 存档名即时间序（doctor list_history 同口径），points 与
    # skipped 合并后按名定序，不靠两边各自的到达序。
    rows.sort(key=lambda r: r["name"])
    return rows


def _history_alerts_unknown(thresholds: dict, threshold_source: str,
                            note: str,
                            errors: list | None = None) -> dict:
    """告警不可判形状：triggered 写 None 不冒充未触发，
    阈值口径照报（请求值），进度计数写 None 不写 0。"""
    return {
        "status": "unknown", "triggered": None,
        "thresholds": dict(thresholds),
        "threshold_source": threshold_source,
        "reasons": [], "errors": list(errors or []),
        "worsened": {
            "triggered": None, "observed_steps": None,
            "threshold": thresholds["worsened_steps"],
            "broken_by_skipped": None, "steps": []},
        "new_error_codes": {
            "triggered": None,
            "threshold": thresholds["error_code_streak"],
            "longest_new_streak": None, "codes": [],
            "codes_total": None, "codes_omitted": None},
        "note": note}

def _alert_threshold_config(env: dict, worsened_param,
                            error_param, default_worsened: int,
                            default_error: int):
    """告警阈值解析：逐阈值参数 > env > doctor 默认。

    返回 (thresholds, threshold_source, errors)。env 空白
    视为未设；env 非整数/<1 或参数非法进 errors 且原值
    照报进 thresholds（调用方据此把告警写未知，不回默认
    冒充判定）。参数给定时同名 env 不咨询，env 写错不
    毒化已被参数覆盖的阈值。来源逐项标：纯参数/纯 env/
    纯默认/混合（如 参数+env 阈值）。
    """
    specs = (("worsened_steps", ALERT_WORSENED_ENV,
              worsened_param, default_worsened),
             ("error_code_streak", ALERT_ERROR_STREAK_ENV,
              error_param, default_error))
    thresholds: dict = {}
    sources: list[str] = []
    errors: list[str] = []
    for key, env_name, param, default in specs:
        if param is not None:
            value, source = param, "参数"
            if isinstance(value, bool) \
                    or not isinstance(value, int) or value < 1:
                errors.append(
                    f"{key} 须为 ≥1 的整数（参数 {value!r}）")
        else:
            raw = env.get(env_name)
            text = "" if raw is None else str(raw).strip()
            if not text:
                value, source = default, "doctor 默认"
            elif isinstance(raw, bool):
                value, source = raw, "env"
                errors.append(
                    f"{key} 须为 ≥1 的整数（env {env_name}={raw!r}）")
            elif isinstance(raw, int):
                value, source = raw, "env"
                if value < 1:
                    errors.append(
                        f"{key} 须为 ≥1 的整数"
                        f"（env {env_name}={raw!r}）")
            elif text.isascii() \
                    and text.lstrip("+-").isdigit():
                value, source = int(text), "env"
                if value < 1:
                    errors.append(
                        f"{key} 须为 ≥1 的整数"
                        f"（env {env_name}={text!r}）")
            else:
                # 非整数原值照报（字符串），不猜不回默认。
                value, source = text, "env"
                errors.append(
                    f"{key} 须为 ≥1 的整数（env {env_name}={text!r}）")
        thresholds[key] = value
        if source not in sources:
            sources.append(source)
    joined = "+".join(sources)
    return thresholds, joined + (
        " 阈值" if joined.endswith("env") else "阈值"), errors

def _probe_export_file(path: Path, suffix: str):
    """验一个 .csv/.jsonl 是否真趋势导出，返回 schema 版本。

    只读开头有界字节：CSV 须表头列序以 export_schema_
    version,kind,index,name 起头（同版本加法只在尾部加列，
    前缀口径兼容），版本取首数据行第一格；JSONL 须首行是
    带整数 export_schema_version 与 kind 的 JSON 对象。
    验不过/读不出返回 None（调用方计 unrecognized，不
    冒充导出）；版本读不出但形状对返回 0 以外哨兵由调用方
    写 None——这里用 -1 表示形状对、版本未知。
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(_EXPORT_HEAD_BYTES)
    except OSError:  # noqa: swallow（读不出按未认出计，面内明说）
        return None
    text = head.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if not lines:
        return None
    if suffix == ".csv":
        if not lines[0].startswith(
                "export_schema_version,kind,index,name,"):
            return None
        if len(lines) >= 2:
            first = lines[1].split(",", 1)[0].strip()
            if first.isdigit():
                return int(first)
        return -1
    try:
        row = json.loads(lines[0])
    except ValueError:  # noqa: swallow（首行非 JSON 即未认出）
        return None
    if not isinstance(row, dict) \
            or row.get("kind") not in ("summary", "point",
                                       "skipped"):
        return None
    version = row.get("export_schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        return None
    return version

def _doctor_exports_root(env: dict, history_root, export_dir):
    if export_dir is not None and str(export_dir).strip():
        return Path(export_dir), "param"
    if str(env.get(EXPORT_DIR_ENV) or "").strip():
        return Path(str(env[EXPORT_DIR_ENV]).strip()), "env"
    if history_root is not None:
        return history_root, "history_dir"
    return None, "not_configured"

def _doctor_history_compare(rows: list[dict], readable: list[dict],
                            latest: dict | None, trend_data: dict):
    if latest is not None and latest["readable"]:
        previous = readable[-2] if len(readable) >= 2 else None
    else:
        # 最新坏档：previous 是它之前最近一份可读（只作参照，
        # 趋势仍 unknown，不冒充最新）。
        previous = readable[-1] if readable else None
    if latest is not None and not latest["readable"]:
        trend = "unknown"
        trend_note = ("最新一份存档读不出来（见 recent），"
                      "趋势未知，不拿旧档冒充最新")
    elif latest is None:
        trend = "insufficient_data"
        trend_note = "尚无存档，无趋势可判"
    elif previous is None:
        trend = "insufficient_data"
        trend_note = "可读存档不足两份，无趋势可判"
    else:
        # 方向取 history_trend 的 latest_step（同账），本面
        # 只做 same→stable 词表映射，不重算 level 高低。
        step = trend_data["level"]["latest_step"]
        trend = {"worsened": "worsened", "improved": "improved",
                 "same": "stable"}.get(step, "unknown")
        trend_note = (f"最新 {latest['level']} vs 上一份可读 "
                      f"{previous['level']}"
                      f"（窗口最近 {len(rows)} 份）")
    warnings_delta = None
    if latest is not None and latest["readable"] \
            and previous is not None:
        warnings_delta = (latest["warnings_count"]
                          - previous["warnings_count"])
    return previous, trend, trend_note, warnings_delta
