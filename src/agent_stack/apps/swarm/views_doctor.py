"""swarm 视图：doctor 历史面（助手 + doctor_history_view，自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import heapq
import json
import os
import stat as _stat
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


# ── doctor 历史存档面（snapshot 历史，第五十七批；第五十八批
# 收敛复用 doctor history_trend 单一事实源）──────────────────

_DOCTOR_HISTORY_SOURCE = (
    "swarm_doctor history_trend（最近 20 份窗口只读趋势读法，"
    "与 doctor --trend 同一事实源；不跑 doctor、不存档）")
_DOCTOR_HISTORY_WINDOW = 20
_DOCTOR_HISTORY_RECENT = 10
# 告警阈值 env（第六十一批）：overview 经 dependencies_env
# 同包透传到 doctor_history_view，部署方不必改代码调阈值。
# doctor 导出状态（第六十二批）：导出落点无登记表，控制台
# 只扫约定目录一层并验文件头认真导出；目录口径 export_dir
# 参数 > env AGENT_STACK_DOCTOR_EXPORT_DIR > 存档目录同扫。
# 导出扫描有界化（第六十三批）：验头文件数上限。轮转双
# 格式 keep 默认各 20 份共 40，100 留单份导出堆积余量；
# 验头读量随之有界（每份至多 _EXPORT_HEAD_BYTES）。
# 超限只验最近的窗口并 truncated 明说，不冒充全量数。
EXPORT_SCAN_LIMIT = 100
# 扫描上限 env（第六十四批）：参数 > env > 默认，overview
# 经 dependencies_env 同包透传，部署方不必改代码调上限。
EXPORT_SCAN_LIMIT_ENV = "AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT"

def _history_error_codes(error_rule: dict):
    """new_error_code_persistent 规则的 codes 副本与最长新错误连击。"""
    codes = [dict(c) for c in error_rule.get("codes") or []
             if isinstance(c, dict)]
    longest_new = max(
        (c["streak"] for c in codes
         if c.get("is_new_error")
         and isinstance(c.get("streak"), int)), default=0)
    return codes, longest_new


def _history_worsened_block(worsened: dict, thresholds: dict) -> dict:
    """连续恶化规则的控制台块（steps 做浅拷贝）。"""
    return {
        "triggered": bool(worsened.get("triggered")),
        "observed_steps": worsened.get("observed_steps"),
        "threshold": worsened.get(
            "threshold", thresholds["worsened_steps"]),
        "broken_by_skipped": bool(
            worsened.get("broken_by_skipped")),
        "steps": [dict(s) for s in worsened.get("steps") or []]}


def _history_new_error_block(error_rule: dict, codes: list,
                             longest_new: int, thresholds: dict) -> dict:
    """新错误 code 持续规则的控制台块。"""
    return {
        "triggered": bool(error_rule.get("triggered")),
        "threshold": error_rule.get(
            "threshold", thresholds["error_code_streak"]),
        "longest_new_streak": longest_new,
        "codes": codes,
        "codes_total": error_rule.get("codes_total"),
        "codes_omitted": error_rule.get("codes_omitted")}


def _history_alerts_summary(trend_data: dict, thresholds: dict,
                            threshold_source: str, *,
                            latest_unreadable: bool,
                            threshold_errors: list) -> dict:
    """history_trend alerts → 控制台告警摘要（不重判）。

    判定/进度/reasons 全部取 doctor alerts 同账；本面只做
    形状组装与未知口径：无可用样本、alerts 自带 errors、
    阈值非法或最新一份坏档（alerts 只覆盖到上一份可读）
    时 status=unknown、triggered=None，不冒充未触发——
    最新坏档时上一份可读的 reasons/进度保留并在 note
    明说。阈值口径（值/来源/窗口/只报告不作闸）随摘要
    明说，dashboard 不另编一套。
    """
    note = (
        f"阈值：连续 worsened ≥{thresholds['worsened_steps']} 步、"
        f"新 error code 持续 ≥{thresholds['error_code_streak']} 份"
        f"（{threshold_source}，窗口最近 "
        f"{_DOCTOR_HISTORY_WINDOW} 份）；控制台只报告，"
        "不是 doctor --trend-alert 退出码闸")
    alerts = trend_data.get("alerts")
    if not isinstance(alerts, dict):
        return _history_alerts_unknown(
            thresholds, threshold_source,
            note + "；history_trend 无 alerts 面，告警未知")
    errors = list(alerts.get("errors") or []) \
        + list(threshold_errors)
    if errors:
        return _history_alerts_unknown(
            thresholds, threshold_source,
            note + "；阈值/判定不可判，告警未知", errors)
    if not trend_data.get("included"):
        return _history_alerts_unknown(
            thresholds, threshold_source,
            note + "；窗口内无可用存档样本，告警未知"
            "（不是未触发）")
    rules = {r.get("rule"): r for r in alerts.get("rules") or []
             if isinstance(r, dict)}
    worsened = rules.get("consecutive_worsened") or {}
    error_rule = rules.get("new_error_code_persistent") or {}
    codes, longest_new = _history_error_codes(error_rule)
    triggered = bool(alerts.get("triggered"))
    summary = {
        "status": "triggered" if triggered else "not_triggered",
        "triggered": triggered,
        "thresholds": dict(thresholds),
        "threshold_source": threshold_source,
        "reasons": list(alerts.get("reasons") or []),
        "errors": [],
        "worsened": _history_worsened_block(worsened, thresholds),
        "new_error_codes": _history_new_error_block(
            error_rule, codes, longest_new, thresholds),
        "note": note}
    if latest_unreadable:
        # 最新坏档未进 points：alerts 只覆盖到上一份可读，
        # 当前是否触发未知，reasons/进度按上一份口径保留。
        summary["status"] = "unknown"
        summary["triggered"] = None
        summary["note"] = (
            note + "；最新一份存档读不出来未纳入判定，"
            "以下 reasons/进度只覆盖到上一份可读存档，"
            "当前告警状态未知（不是未触发）")
    return summary

def _export_scan_limit_config(env: dict, param):
    """导出扫描上限解析：参数 > env > 默认 EXPORT_SCAN_LIMIT。

    返回 (limit, source, error)：limit 合法时为 ≥1 整数、
    error 为 ""；非法时 limit 为 None、error 明说原值与
    来源（调用方据此把导出计数写未知，不回默认冒充扫描
    过）。param 为 None 是未给参数（第六十四批起），此时
    读 env EXPORT_SCAN_LIMIT_ENV（同包注入保 hermetic）；
    env 空白视为未设、带空白可解析，env 非整数/<1 进
    error 且原值照报。参数给定时 env 不咨询，env 写错不
    毒化已被参数覆盖的上限。source 为 param/env/default。
    """
    if param is not None:
        if isinstance(param, bool) \
                or not isinstance(param, int) or param < 1:
            return None, "param", (
                "导出扫描上限须为 ≥1 的整数"
                f"（scan_limit={param!r}）")
        return param, "param", ""
    raw = env.get(EXPORT_SCAN_LIMIT_ENV)
    text = "" if raw is None else str(raw).strip()
    if not text:
        return EXPORT_SCAN_LIMIT, "default", ""
    if isinstance(raw, bool):
        return None, "env", (
            "导出扫描上限须为 ≥1 的整数"
            f"（env {EXPORT_SCAN_LIMIT_ENV}={raw!r}）")
    if isinstance(raw, int):
        if raw < 1:
            return None, "env", (
                "导出扫描上限须为 ≥1 的整数"
                f"（env {EXPORT_SCAN_LIMIT_ENV}={raw!r}）")
        return raw, "env", ""
    if text.isascii() and text.lstrip("+-").isdigit():
        value = int(text)
        if value < 1:
            return None, "env", (
                "导出扫描上限须为 ≥1 的整数"
                f"（env {EXPORT_SCAN_LIMIT_ENV}={text!r}）")
        return value, "env", ""
    # 非整数原值照报（字符串），不猜不回默认。
    return None, "env", (
        "导出扫描上限须为 ≥1 的整数"
        f"（env {EXPORT_SCAN_LIMIT_ENV}={text!r}）")

def _export_scan_window(root: Path, scan_limit: int):
    # 最近优先有界窗口：同后缀普通文件只以大小 scan_limit 的堆保留最近的，
    # 候选总数照数；非普通文件不占验头名额、全量计 unrecognized。
    window: list = []
    candidate_count = 0
    unrecognized = 0
    for entry in root.iterdir():
        suffix = entry.suffix.lower()
        if suffix not in _EXPORT_FORMATS:
            continue
        try:
            stat = entry.lstat()
        except OSError:  # noqa: swallow（竞态消失按未认出计）
            unrecognized += 1
            continue
        if not _stat.S_ISREG(stat.st_mode):
            # 符号链接/目录等不跟随不冒充导出文件。
            unrecognized += 1
            continue
        candidate_count += 1
        item = (stat.st_mtime, entry.name, entry, suffix, stat.st_size)
        if len(window) < scan_limit:
            heapq.heappush(window, item)
        elif item[:2] > window[0][:2]:
            heapq.heapreplace(window, item)
    return window, candidate_count, unrecognized

def _export_recognized(window: list) -> tuple[list[dict], int]:
    recognized: list[dict] = []
    unrecognized = 0
    for mtime, name, entry, suffix, size in window:
        version = _probe_export_file(entry, suffix)
        if version is None:
            unrecognized += 1
            continue
        recognized.append({
            "name": name, "format": suffix[1:],
            "size_bytes": size,
            "modified_at": datetime.fromtimestamp(
                mtime).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
            "schema_version": version if version >= 0 else None,
            "_mtime": mtime})
    recognized.sort(key=lambda r: (r["_mtime"], r["name"]))
    return recognized, unrecognized


def _export_note(*, truncated: bool, recognized: list[dict],
                 candidate_count: int, scan_limit: int,
                 scanned_count: int, omitted_count: int, scope: str) -> str:
    if truncated:
        note = (
            f"同后缀普通文件共 {candidate_count} 个，超扫描"
            f"上限 {scan_limit}，只验最近 {scanned_count} 个"
            f"（truncated，省略 {omitted_count} 个较旧文件"
            "未验头）；份数/分格式/unrecognized 为窗口口径，"
            "真实值只会更多。")
        if not recognized:
            note += ("窗口内尚无认出的趋势导出，最近一份"
                     "未知（较旧未扫文件里可能有导出，"
                     "不是零份）。")
        return note + scope
    if not recognized:
        return f"约定目录内尚无认出的趋势导出（数过为零）。{scope}"
    return scope

def _doctor_exports_status(env: dict, history_root,
                           export_dir,
                           scan_limit=None) -> dict:
    """doctor 趋势导出状态：约定目录一层扫描（只读）。

    目录口径 export_dir 参数 > env EXPORT_DIR_ENV > 存档
    目录同扫；三者皆无计数写 None 明说未知（导出落点无
    登记表，控制台不知道全部导出）。只认验过文件头的
    .csv/.jsonl 普通文件，符号链接不跟随、同后缀验不过
    单列 unrecognized；最近一份按修改时间（同刻按文件名）
    定序。目录路径不进投影，note 明说只扫该目录、导出
    到别处不可见。

    扫描有界化（第六十三批）：验头只做最近优先窗口——
    同后缀普通文件按 (修改时间, 文件名) 取最近 scan_limit
    个验头，候选以有界堆保留；非普通文件不占验头名额、
    全量计 unrecognized。candidate_count 是同后缀普通
    文件总数、scanned_count 实际验头数、omitted_count
    较旧未验头数，超限 truncated=true 且份数/分格式/
    unrecognized 明说窗口口径（下限）。窗口内认出的最近
    一份仍是全目录最近认出的一份；窗口内零认出且
    truncated 时最近一份未知不写真零。scan_limit 非法
    （bool/非整数/<1）计数写 None + error，不回默认
    冒充扫描过。

    上限 env 透传（第六十四批）：scan_limit 参数 > env
    EXPORT_SCAN_LIMIT_ENV > 默认 EXPORT_SCAN_LIMIT，
    参数 None=未给才读 env；来源进 scan_limit_source
    （param/env/default）明说，env 写错同参数非法口径
    （计数 None + error 明说 env 名与原值、scan_limit
    写 None），参数给定时 env 不咨询。
    """
    root, dir_source = _doctor_exports_root(env, history_root, export_dir)
    # 上限解析（第六十四批）：参数 > env > 默认，来源随
    # 投影明说；非法 limit 为 None、error 明说原值。
    scan_limit, scan_limit_source, limit_error = \
        _export_scan_limit_config(env, scan_limit)
    limit_ok = scan_limit is not None
    base = {"configured": root is not None,
            "dir_source": dir_source, "exists": None,
            "count": None,
            "by_format": {"csv": None, "jsonl": None},
            "unrecognized_count": None, "latest": None,
            "scan_limit": scan_limit,
            "scan_limit_source": scan_limit_source,
            "candidate_count": None, "scanned_count": None,
            "omitted_count": None, "truncated": None,
            "error": "", "note": ""}
    scope = ("只扫约定目录一层并验导出文件头；趋势导出落点"
             "无登记表，导出到别处的文件控制台看不见，"
             "份数不是全部导出数")
    if root is None:
        base["note"] = (
            "导出目录未配置且历史存档未配置，导出份数/最近"
            "一份未知（不是零份）；设 env "
            f"{EXPORT_DIR_ENV} 或配置存档目录后才扫。{scope}")
        if not limit_ok:
            base["error"] = limit_error
        return base
    if dir_source == "history_dir":
        scope = "与存档目录同目录扫描；" + scope
    if not limit_ok:
        return {**base, "exists": root.exists(),
                "error": limit_error + "，导出份数/最近一份未知",
                "note": scope}
    if not root.exists():
        return {**base, "exists": False, "count": 0,
                "by_format": {"csv": 0, "jsonl": 0},
                "unrecognized_count": 0,
                "candidate_count": 0, "scanned_count": 0,
                "omitted_count": 0, "truncated": False,
                "note": f"约定导出目录不存在，数过为零。{scope}"}
    # 最近优先有界窗口（第六十三批）：同后缀普通文件只以
    # 大小 scan_limit 的堆保留最近的，候选总数照数；
    # 非普通文件不占验头名额、全量计 unrecognized。
    try:
        window, candidate_count, unrecognized = _export_scan_window(
            root, scan_limit)
    except OSError as exc:  # noqa: swallow（读不出写未知明说）
        return {**base, "exists": True,
                "error": "导出目录读不出来，导出份数/最近"
                         f"一份未知：{type(exc).__name__}",
                "note": scope}
    scanned_count = len(window)
    omitted_count = candidate_count - scanned_count
    truncated = omitted_count > 0
    recognized, extra_unrecognized = _export_recognized(window)
    unrecognized += extra_unrecognized
    latest = None
    if recognized:
        # 窗口是最近的候选：未扫的都更旧（同刻按文件名
        # 定序），窗口内最近认出即全目录最近认出。
        latest = {k: v for k, v in recognized[-1].items()
                  if not k.startswith("_")}
    note = _export_note(
        truncated=truncated, recognized=recognized,
        candidate_count=candidate_count, scan_limit=scan_limit,
        scanned_count=scanned_count, omitted_count=omitted_count,
        scope=scope)
    return {**base, "exists": True, "count": len(recognized),
            "by_format": {
                fmt: sum(1 for r in recognized
                         if r["format"] == fmt)
                for fmt in ("csv", "jsonl")},
            "unrecognized_count": unrecognized,
            "latest": latest,
            "candidate_count": candidate_count,
            "scanned_count": scanned_count,
            "omitted_count": omitted_count,
            "truncated": truncated,
            "note": note}

def doctor_history_view(env: dict | None = None, *,
                        history_dir: Path | str | None = None,
                        export_dir: Path | str | None = None,
                        export_scan_limit: int | None = None,
                        alert_worsened_steps: int | None = None,
                        alert_error_streak: int | None = None) -> dict:
    """doctor snapshot 历史投影：存档份数/最近 level/趋势。

    读法单一事实源（第五十八批）：窗口内每份存档的好坏、
    level 计数与最新一步方向全部来自 swarm_doctor
    history_trend(limit=20)——current 严查契约、legacy 尽力
    读、坏档逐份跳过，与 doctor --trend 同账，本面只把
    结果组装成轻量投影（recent 封顶 10、目录路径不进
    投影、snapshot 正文不回显），不再自读存档另判坏档。
    轻量窗口口径保留：只看最近 20 份，窗口外更早存档只
    进 count 总数。

    目录口径同 doctor 存档（第五十六批）：history_dir 参数
    优先，否则 env AGENT_STACK_DOCTOR_HISTORY_DIR；env 整包
    注入保 hermetic，两者都不给读 os.environ。未配置 =
    存档未 opt-in，计数全 None + note 明说（不是零份）；
    配置了但目录不存在 = 真零份（从未存过档）；目录读不
    出来（是文件/无权限）计数 None + error 明说。只读：
    不建目录、不存档、不跑 doctor。趋势是最新 vs 上一份
    可读存档的方向（history_trend latest_step，same 映射
    本面 stable）与警告数差；最新一份坏档时趋势 unknown，
    不拿旧档冒充最新；可读不足两份 insufficient_data。
    keep 口径同 doctor（env 可调、默认 20，写错明说）。

    趋势告警摘要（第五十九批，`alerts` 键）：判定/进度
    取 history_trend 的 alerts 同账不重判，阈值默认 doctor
    常量（连续 worsened ≥1 步、新 error code 持续 ≥3
    份），alert_worsened_steps/alert_error_streak 参数可调
    并明说来源；阈值非法时告警写未知（其余面照常，不
    静默回默认冒充判定）。控制台只报告不作退出码闸；
    未配置/读不出/无可用样本/最新坏档时告警未知。

    阈值 env 透传（第六十一批）：逐阈值参数 > env
    AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS /
    AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK > doctor 默认，
    env 与存档目录同包读（env 整包注入保 hermetic，
    overview 经 dependencies_env 透传）；来源随摘要明说
    （混合来源逐项标）。env 写错（非整数/<1）同参数非法
    口径：告警未知带 errors 明说 env 名与原值，不回默认
    冒充判定；参数给定时同名 env 不咨询。

    导出状态（第六十二批，`exports` 键）：趋势导出无登记
    表，本面只扫约定目录一层（export_dir 参数 > env
    AGENT_STACK_DOCTOR_EXPORT_DIR > 存档目录同扫）并验
    .csv/.jsonl 文件头认真导出，报份数/分格式/最近一份；
    未配置计数 None、目录不存在真零、读不出 None+error，
    note 明说导出到别处不可见。历史未配置但导出目录已
    配置时 exports 照常给数。

    导出扫描有界化（第六十三批）：验头只做最近优先窗口，
    export_scan_limit（默认 EXPORT_SCAN_LIMIT=100）封顶
    验头文件数，超限 exports.truncated=true 并明说
    candidate/scanned/omitted 计数与窗口口径，份数是
    下限不冒充全量；窗口内零认出且超限时最近一份未知
    不写真零。export_scan_limit 非法时导出计数 None +
    error，不回默认冒充扫描过。

    上限 env 透传（第六十四批）：export_scan_limit 默认
    None=未给，逐级按参数 > env
    AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT > 默认 100
    解析，env 与存档目录同包读（overview 经
    dependencies_env 透传）；来源进
    exports.scan_limit_source 明说。env 写错（非整数/
    <1）同参数非法口径：导出计数 None + error 明说 env
    名与原值，不回默认冒充扫描过；参数给定时 env 不
    咨询。
    """
    from agent_stack.apps.swarm.doctor import (
        HISTORY_DIR_ENV, HISTORY_KEEP_DEFAULT, HISTORY_KEEP_ENV,
        TREND_ALERT_DEFAULT_ERROR_STREAK,
        TREND_ALERT_DEFAULT_WORSENED_STEPS,
        _history_keep, history_trend)

    env = dict(os.environ) if env is None else dict(env)
    if history_dir is not None and str(history_dir).strip():
        root, dir_source = Path(history_dir), "param"
    elif str(env.get(HISTORY_DIR_ENV) or "").strip():
        root = Path(str(env[HISTORY_DIR_ENV]).strip())
        dir_source = "env"
    else:
        root, dir_source = None, "not_configured"
    keep_raw = str(env.get(HISTORY_KEEP_ENV) or "").strip()
    if keep_raw:
        keep, keep_error = _history_keep(keep_raw, HISTORY_KEEP_ENV)
        keep_source = "env"
    else:
        keep, keep_error = HISTORY_KEEP_DEFAULT, None
        keep_source = "default"
    # 告警阈值（第六十一批）：逐阈值参数 > env > doctor
    # 默认常量，来源随摘要明说。非法阈值（参数或 env）不
    # 静默回默认冒充判定——数据面仍按默认阈值读 trend，
    # 告警摘要写未知带 errors。
    thresholds, threshold_source, threshold_errors = \
        _alert_threshold_config(
            env, alert_worsened_steps, alert_error_streak,
            TREND_ALERT_DEFAULT_WORSENED_STEPS,
            TREND_ALERT_DEFAULT_ERROR_STREAK)
    effective = {
        "worsened_steps": TREND_ALERT_DEFAULT_WORSENED_STEPS
        if threshold_errors else thresholds["worsened_steps"],
        "error_code_streak": TREND_ALERT_DEFAULT_ERROR_STREAK
        if threshold_errors else thresholds["error_code_streak"]}
    base = {"configured": root is not None,
            "dir_source": dir_source,
            "exists": None, "count": None, "window_count": None,
            "included_count": None, "legacy_count": None,
            "unreadable_count": None,
            "level_counts": {"ok": None, "warn": None,
                             "error": None},
            "latest": None, "previous_level": None,
            "trend": "unknown", "trend_note": "",
            "warnings_delta": None, "recent": [],
            "recent_truncated": False,
            "keep": keep, "keep_source": keep_source,
            "keep_error": keep_error or "",
            "alerts": _history_alerts_unknown(
                thresholds, threshold_source,
                "趋势告警未知（不是未触发）", threshold_errors),
            "exports": _doctor_exports_status(
                env, root, export_dir,
                scan_limit=export_scan_limit),
            "error": "", "note": "",
            "source": _DOCTOR_HISTORY_SOURCE}
    if root is None:
        base["note"] = (
            "doctor 历史存档未配置（opt-in：swarm-doctor "
            "--archive-dir 或 env AGENT_STACK_DOCTOR_HISTORY_DIR），"
            "存档份数/最近 level 未知，不是零份")
        base["trend_note"] = "未配置存档目录，趋势未知"
        base["alerts"]["note"] = (
            "未配置存档目录，趋势告警未知（不是未触发）；"
            f"阈值口径 worsened ≥{thresholds['worsened_steps']} "
            f"步、新 error 持续 "
            f"≥{thresholds['error_code_streak']} 份"
            f"（{threshold_source}）")
        return base
    trend_data = history_trend(
        root, limit=_DOCTOR_HISTORY_WINDOW,
        alert_worsened_steps=effective["worsened_steps"],
        alert_error_streak=effective["error_code_streak"])
    if trend_data["errors"]:
        # history_trend 的 errors 带目录路径原文，投影只给
        # 失败类别不回显路径（dir_source 已明说来源）。
        detail = trend_data["errors"][0].replace(
            f"（{root}）", "").replace(f"({root})", "")
        base["exists"] = root.exists()
        base["error"] = ("历史存档目录读不出来，份数/level "
                         f"未知：{detail}")
        base["trend_note"] = "存档目录读不出来，趋势未知"
        base["alerts"]["note"] = (
            "存档目录读不出来，趋势告警未知（不是未触发）；"
            f"阈值口径 worsened ≥{thresholds['worsened_steps']} "
            f"步、新 error 持续 "
            f"≥{thresholds['error_code_streak']} 份"
            f"（{threshold_source}）")
        return base
    rows = _history_rows(trend_data)
    readable = [r for r in rows if r["readable"]]
    latest = rows[-1] if rows else None
    previous, trend, trend_note, warnings_delta = _doctor_history_compare(
        rows, readable, latest, trend_data)
    recent = rows[-_DOCTOR_HISTORY_RECENT:]
    return {**base,
            "exists": root.exists(),
            "count": trend_data["archives_total"],
            "window_count": trend_data["considered"],
            "included_count": trend_data["included"],
            "legacy_count": trend_data["legacy_count"],
            "unreadable_count": len(trend_data["skipped"]),
            "level_counts": dict(trend_data["level"]["counts"]),
            "latest": latest,
            "previous_level": previous["level"]
            if previous is not None else None,
            "trend": trend, "trend_note": trend_note,
            "warnings_delta": warnings_delta,
            "recent": recent,
            "recent_truncated": len(rows) > len(recent),
            "alerts": _history_alerts_summary(
                trend_data, thresholds, threshold_source,
                latest_unreadable=latest is not None
                and not latest["readable"],
                threshold_errors=threshold_errors),
            "note": ("存档目录已配置但尚无存档（数过为零）；"
                     "跑 swarm-doctor --archive-dir/--diff-latest "
                     "后才有历史"
                     if not trend_data["archives_total"] else
                     f"趋势/level 计数只覆盖最近 {len(rows)} 份窗口"
                     f"（共 {trend_data['archives_total']} 份，"
                     "与 doctor --trend 同一读法）")}
