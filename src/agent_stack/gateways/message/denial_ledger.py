"""denial_ledger —— 通信拒绝真账本（第六十八批）。

此前通信矩阵拒绝入队只抛 ``queue.CommunicationDenied``
不落盘：第六十七批控制台 handoff 面只能把存量消息按当前
矩阵复核，denied 是「按当前声明会被拒」不是历史拒绝数，
真拒绝（谁在什么时候试图越权发给谁、被哪条规则拦）无账
可查。本账本补的就是这条流水：``queue.send`` 矩阵拒绝时
先落一行拒绝事件再抛原异常，消息本身仍不入队、不敲门。

落点与队列同根：默认 ``<queue_root>/comm-denial-events.jsonl``
（队列根注入即账本注入，测试/多队列部署天然隔离，不另设
路径发现口径）；``AGENT_STACK_COMM_DENIAL_LEDGER=off``
显式关闭（回到只抛不记），设为路径改落点。账本文件在队列
根一层、不是收件人子目录里的消息文件，bridge 按收件人
子目录 glob 不会把它当消息投递，控制台存量扫描同理不计。

纪律（与 trigger 受理账本同口径）：
  · **只追加不改写**：一行一次拒绝尝试；同一发送方反复
    试探是多行，计数口径是「拒绝尝试数」，读面明示。
  · **脱敏不存正文**：只留发送/收件标注（脱敏截断）、
    主体类、消息类型/优先级、拒绝分类（flows.deny_category
    稳定词表）、脱敏截断的理由文本、正文 sha256 指纹与
    字符数（可关联同正文重试，不做正文第二份副本）。
    理由文本含发送/收件标注原文，过 obslog.redact。
  · **写失败不掩盖拒绝**：落账失败抛 OSError 给 queue.send，
    由它挂到 CommunicationDenied.ledger_error 上照常抛
    拒绝——消息绝不因账本坏了就放行入队（fail-closed
    不变），也不把拒绝伪装成基础设施错误让调用方误判
    可重试入队。代价：账本写失败的那次拒绝不在账上，
    计数是下限，读面 note 明说。
  · **轮转共用 ledger_rotation**：写前按行数/字节阈值
    归档、保留最近 N 段（默认 10000 行/8 MiB/留 3 段，
    env 见 ledger_rotation 模块头）；轮转失败不丢新行。
    读面跨保留段拼行，total_lines 是保留段内总行数。
  · **趋势/告警只读判定**（第六十九批）：``denial_trend``
    以账上最新一行时间为锚（不取墙钟，旧账本不因查看
    时点漂移），近 1 小时逐分类与此前 6 小时基线均值
    比：分类近窗 ≥10 且 ≥3× 基线每小时均值判激增，
    近窗 ≥20 判绝对爆发（不依赖基线）；基线窗覆盖不全
    （最早行晚于基线窗起点，账本启用前/轮转清理段的
    拒绝不在账上）且未达爆发时该分类写 unknown 不冒充
    未激增。阈值 env 可调、写错判定写未知不回默认。
    doctor 触发进 warnings、控制台同账渲染；阈值是口径
    选择未实测标定，真部署拒绝量级无数据。
  · **读不到写 null 不写 0**：账本不存在 = 本队列从未
    拒绝过（或账本从未启用过——两者读面分不开，note
    明说，计数 0 是「账上没有」不是「从未被拒」）；
    关闭/路径无从定位计数 null + disabled/unconfigured
    分开明示；读不出来 error + 计数 null。坏行计数跳过。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import time
from pathlib import Path

import agent_stack.gateways.ledger_rotation as ROT
from agent_stack.gateways.message.flows import (
    DENY_CATEGORIES, deny_category, parse_address, subject_kind)
from agent_stack.ports.obslog import redact

LEDGER_ENV = "AGENT_STACK_COMM_DENIAL_LEDGER"
LEDGER_NAME = "comm-denial-events.jsonl"
#: 拒绝分类词表（flows 单一事实源，读面补零计数）。
CATEGORIES = DENY_CATEGORIES
MAX_REASON_CHARS = 400
_MAX_FIELD_CHARS = 300
_DISABLED_WORDS = ("off", "none", "disabled")
#: 趋势判定默认口径（第六十九批，未实测标定）：近窗 1 小时
#: 对此前 6 小时基线均值，分类激增/绝对爆发双规则。
TREND_WINDOW_MINUTES = 60
TREND_BASELINE_MINUTES = 360
TREND_MIN_RECENT = 10
TREND_FACTOR = 3.0
TREND_BURST = 20
TREND_MIN_RECENT_ENV = "AGENT_STACK_DENIAL_TREND_MIN_RECENT"
TREND_FACTOR_ENV = "AGENT_STACK_DENIAL_TREND_FACTOR"
TREND_BURST_ENV = "AGENT_STACK_DENIAL_TREND_BURST"


def ledger_disabled(env: dict | None = None) -> bool:
    """账本是否被显式关闭（env=off/none/disabled）。"""
    return ROT.env_value(env, LEDGER_ENV).lower() in _DISABLED_WORDS


def ledger_path(queue_root: Path | str | None = None,
                env: dict | None = None) -> Path | None:
    """账本路径：env=off 返回 None（已关闭）；env=路径用该
    路径；否则 ``<queue_root>/comm-denial-events.jsonl``。
    queue_root 未给时按 env 的 AGENT_STACK_QUEUE /
    AGENT_STACK_HOME 推导（与 queue.queue_root 同口径，但
    本模块被 queue 引用、不能反向 import 它）；env 注入且
    没给队列根/家目录返回 None 表示无从定位（读面据此写
    null，不偷读真队列）。"""
    raw = ROT.env_value(env, LEDGER_ENV)
    if raw.lower() in _DISABLED_WORDS:
        return None
    if raw:
        return Path(raw).expanduser()
    if queue_root:
        return Path(queue_root) / LEDGER_NAME
    source = os.environ if env is None else env
    q = str(source.get("AGENT_STACK_QUEUE") or "").strip()
    if q:
        return Path(q) / LEDGER_NAME
    home = str(source.get("AGENT_STACK_HOME") or "").strip() \
        or str(source.get("HOME") or "").strip()
    if not home:
        if env is not None:
            return None
        home = str(Path.home())
    return (Path(home) / ".hermes" / "autonomous"
            / "message_queue" / LEDGER_NAME)


def _clean(value, limit: int = _MAX_FIELD_CHARS) -> str:
    return redact(str(value or ""))[:limit]


def _recipient_kind(recipient: str) -> str:
    try:
        addr = parse_address(recipient)
    except ValueError:  # noqa: swallow（坏地址分类 invalid，落账不因标注坏再抛）
        return "invalid"
    return subject_kind(recipient) if addr.kind == "direct" \
        else f"group:{addr.kind}"


def record_denial(*, sender: str, recipient: str, type: str = "",
                  priority: str = "", reason: str, content: str = "",
                  queue_root: Path | str | None = None,
                  env: dict | None = None,
                  at: str | None = None) -> dict | None:
    """append 一行拒绝事件。关闭/无从定位时返回 None 不写。

    分类由 flows.deny_category 从理由现算（单一事实源，
    调用方不自报分类防漂移）。正文只存指纹+字符数。
    写失败抛 OSError（queue.send 挂到异常上明说，见模块头）。
    返回落账行（脱敏后形状，rotation 只进返回值不落账）。
    """
    target = ledger_path(queue_root, env)
    if target is None:
        return None
    body = str(content or "")
    row = {
        "at": at or time.strftime("%Y-%m-%d %H:%M:%S"),
        "sender": _clean(sender, 120),
        "recipient": _clean(recipient, 120),
        "sender_kind": subject_kind(str(sender)),
        "recipient_kind": _recipient_kind(str(recipient)),
        "type": _clean(type, 40),
        "priority": _clean(priority, 40),
        "category": deny_category(reason),
        "reason": _clean(reason, MAX_REASON_CHARS),
        "content_ref": (hashlib.sha256(
            body.encode("utf-8")).hexdigest()[:16] if body else None),
        "content_chars": len(body),
    }
    info = ROT.append_ledger_line(
        target, json.dumps(row, ensure_ascii=False), env=env)
    return {**row, "rotation": info}


def scan_denial_ledger(*, queue_root: Path | str | None = None,
                       env: dict | None = None,
                       scan_limit: int = 2000) -> dict:
    """扫账本尾部 scan_limit 行：有效行/坏行数/是否截断。

    关闭（disabled）与无从定位（unconfigured）分开报，
    两者 exists/rows 都无从谈起、调用方计数写 null；账本
    不存在 exists=False、rows 空（账上没有拒绝行，数过的
    事实）；读不出来抛 OSError 由调用方明说。坏行（非
    JSON/非对象/category 不在词表/缺 sender）计数跳过。
    跨轮转保留段拼行，口径同 trigger 账本扫描。
    """
    target = ledger_path(queue_root, env)
    if target is None:
        return {"disabled": ledger_disabled(env),
                "unconfigured": not ledger_disabled(env),
                "path": None, "exists": None, "rows": [],
                "bad_rows": 0, "total_lines": 0, "truncated": False,
                "segments": None, "archive_segments": None,
                "rotation": ROT.rotation_state(None, env)}
    read = ROT.read_ledger_lines(target)
    if not read["exists"]:
        return {"disabled": False, "unconfigured": False,
                "path": str(target), "exists": False, "rows": [],
                "bad_rows": 0, "total_lines": 0, "truncated": False,
                "segments": 0, "archive_segments": 0,
                "rotation": ROT.rotation_state(target, env)}
    lines = read["lines"]
    window = lines[-max(1, int(scan_limit)):]
    rows: list[dict] = []
    bad = 0
    for line in window:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行计数跳过，读面不因一行坏账全砖）
            bad += 1
            continue
        if not isinstance(row, dict) \
                or row.get("category") not in CATEGORIES \
                or not str(row.get("sender") or "").strip():
            bad += 1
            continue
        rows.append(row)
    return {"disabled": False, "unconfigured": False,
            "path": str(target), "exists": True, "rows": rows,
            "bad_rows": bad, "total_lines": len(lines),
            "truncated": len(lines) > len(window),
            "segments": read["segments"],
            "archive_segments": read["archive_segments"],
            "rotation": ROT.rotation_state(target, env)}


def _parse_at(value) -> datetime.datetime | None:
    try:
        return datetime.datetime.strptime(
            str(value or "").strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:  # noqa: swallow（坏时间戳计数明说，不猜时点）
        return None


def _threshold_prefix(name: str, env_name: str, source: str) -> str:
    """错误信息里的配置名：环境来源用环境变量名，否则用参数名。"""
    return env_name if source == "env" else name


def _resolve_threshold_raw(param, env_name: str, env, default):
    """取值优先级：显式参数 > 环境变量 > 默认；返回 (raw, source)。"""
    raw = param
    source = "param"
    if raw is None:
        raw = ROT.env_value(env, env_name)
        source = "env" if raw else "default"
        if not raw:
            raw = default
    return raw, source


def _coerce_threshold(raw, integer: bool):
    """转成 int/float；bool、非数值、整数口径带小数或多余字符均判失败。

    返回 (value, bad)；bad=True 时 value=None。
    """
    if isinstance(raw, bool):
        return None, True
    try:
        value = int(raw) if integer else float(raw)
        if integer and isinstance(raw, float) \
                and not raw.is_integer():
            raise ValueError
        if integer and isinstance(raw, str) \
                and str(value) != raw.strip().lstrip("+"):
            raise ValueError
    except (TypeError, ValueError):  # noqa: swallow（阈值写错进 errors 明说）
        return None, True
    return value, False


def _threshold_floor_violation(value, name: str, integer: bool) -> bool:
    """下界校验：整数须 >=1、浮点须 >1，且 factor 额外要求 >1。"""
    floor = 1 if integer else 1.0
    return value < floor or (name == "factor" and value <= 1.0)


def _parse_threshold(name: str, param, env_name: str, default,
                     integer: bool, env) -> tuple:
    """单个阈值的取值来源、类型校验与下界校验。

    返回 (value, source, raw, error)；error 非空表示该阈值非法（value=None）。
    """
    raw, source = _resolve_threshold_raw(param, env_name, env, default)
    value, bad = _coerce_threshold(raw, integer)
    error = None
    if bad:
        if isinstance(raw, bool):
            error = f"{name}={raw!r} 不是合法阈值"
        else:
            prefix = _threshold_prefix(name, env_name, source)
            error = f"{prefix}={raw!r} 不是合法阈值"
    elif value is not None and _threshold_floor_violation(
            value, name, integer):
        prefix = _threshold_prefix(name, env_name, source)
        need = ">=1" if integer else ">1"
        error = f"{prefix}={raw!r} 须{need}"
        value = None
    return value, source, raw, error


def _trend_thresholds(env, *, min_recent=None, factor=None,
                      burst=None) -> tuple[dict, list[str]]:
    """阈值解析：参数 > env > 默认。非法不回默认冒充判定，
    errors 明说原值（同控制台告警阈值 env 口径）。"""
    errors: list[str] = []
    out: dict = {}
    specs = (("min_recent", min_recent, TREND_MIN_RECENT_ENV,
              TREND_MIN_RECENT, True),
             ("factor", factor, TREND_FACTOR_ENV, TREND_FACTOR,
              False),
             ("burst", burst, TREND_BURST_ENV, TREND_BURST, True))
    for name, param, env_name, default, integer in specs:
        value, source, raw, error = _parse_threshold(
            name, param, env_name, default, integer, env)
        if error is not None:
            errors.append(error)
        out[name] = value
        out[f"{name}_source"] = source
        out[f"{name}_raw"] = raw if value is None else None
    if out.get("burst") is not None \
            and out.get("min_recent") is not None \
            and out["burst"] < out["min_recent"]:
        errors.append("burst 阈值小于 min_recent，爆发规则永不"
                      "先于激增规则触发，口径自相矛盾")
    return out, errors


def _trend_timed_rows(rows: list[dict]):
    timed: list[tuple[datetime.datetime, str]] = []
    bad_ts = 0
    for r in rows:
        at = _parse_at(r.get("at"))
        if at is None:
            bad_ts += 1
        else:
            timed.append((at, str(r.get("category") or "")))
    return timed, bad_ts


def _trend_buckets(timed: list[tuple[datetime.datetime, str]],
                   anchor: datetime.datetime, win: datetime.timedelta,
                   n_buckets: int, fmt: str) -> list[dict]:
    # 小时桶（基线 6 桶 + 近窗 1 桶，窗长非 60 时按窗长切）
    buckets = []
    for i in range(n_buckets):
        end = anchor - win * (n_buckets - 1 - i)
        start = end - win
        counts = {c: 0 for c in CATEGORIES}
        total = 0
        for at, cat in timed:
            if start < at <= end:
                total += 1
                if cat in counts:
                    counts[cat] += 1
        buckets.append({"start_at": start.strftime(fmt),
                        "end_at": end.strftime(fmt),
                        "total": total, "by_category": counts,
                        "recent": i == n_buckets - 1})
    return buckets


def _trend_reason(status: str, burst_hit: bool, surge: bool) -> str:
    if burst_hit:
        return "绝对爆发：近窗达爆发阈值"
    if surge:
        return "分类激增：近窗达最小量且超基线均值倍数"
    if status == "unknown":
        return "基线覆盖不全且未达爆发，激增未知"
    return ""


def _trend_category_stats(cat: str, timed, recent_start, anchor,
                          baseline_start, hours: float, win_hours: float,
                          thresholds: dict, complete: bool) -> tuple[dict, str]:
    recent = sum(1 for at, c in timed
                 if c == cat and recent_start < at <= anchor)
    baseline = sum(1 for at, c in timed
                   if c == cat
                   and baseline_start < at <= recent_start)
    per_hour = baseline / hours
    expected = per_hour * win_hours
    ratio = (recent / expected) if expected > 0 else None
    burst_hit = recent >= thresholds["burst"]
    surge = bool(complete and recent >= thresholds["min_recent"]
                 and (expected == 0
                      or recent >= thresholds["factor"] * expected))
    if burst_hit or surge:
        status = "triggered"
    elif not complete and recent >= thresholds["min_recent"]:
        status = "unknown"
    else:
        status = "not_triggered"
    return {
        "recent": recent, "baseline_total": baseline,
        "baseline_per_hour": round(per_hour, 4),
        "expected_recent": round(expected, 4),
        "ratio": round(ratio, 4) if ratio is not None else None,
        "burst": burst_hit, "surge": surge, "status": status,
        "reason": _trend_reason(status, burst_hit, surge),
    }, status


def _trend_from_rows(rows: list[dict], *, bad_rows: int = 0,
                     truncated: bool = False, env=None,
                     min_recent=None, factor=None, burst=None,
                     window_minutes: int = TREND_WINDOW_MINUTES,
                     baseline_minutes: int = TREND_BASELINE_MINUTES
                     ) -> dict:
    """逐分类激增判定（纯函数，只读）。

    锚点=账上最新可解析时间；近窗 (锚-窗, 锚]，基线窗
    (锚-窗-基线, 锚-窗]。基线覆盖完整须最早可解析行
    ≤ 基线窗起点（否则启用前/清理段拒绝不在账上，基线
    只是下限）。坏时间戳行排除并计数：未触发时整体
    status 写 unknown（坏行可能藏着激增），触发是下限
    事实照常报。"""
    thresholds, errors = _trend_thresholds(
        env, min_recent=min_recent, factor=factor, burst=burst)
    base = {"window_minutes": window_minutes,
            "baseline_minutes": baseline_minutes,
            "thresholds": thresholds, "errors": errors,
            "anchor_at": None, "earliest_at": None,
            "baseline_complete": None, "bad_timestamps": None,
            "bad_rows": bad_rows, "truncated": truncated,
            "buckets": None, "categories": None,
            "triggered_categories": None,
            "note": "锚点为账上最新一行时间（非墙钟）；近窗"
                    "对此前基线窗每小时均值逐分类判定，"
                    "阈值未实测标定；计数是落账成功拒绝的"
                    "下限（关闭/落账失败期间不在账上）"}
    if errors:
        return {**base, "status": "config_error", "triggered": None}
    if window_minutes < 1 or baseline_minutes < window_minutes:
        return {**base, "status": "config_error", "triggered": None,
                "errors": ["window/baseline 分钟口径非法"]}
    timed, bad_ts = _trend_timed_rows(rows)
    base["bad_timestamps"] = bad_ts
    if not timed:
        return {**base, "status": "no_data",
                "triggered": False if not rows else None,
                "baseline_complete": False, "buckets": [],
                "categories": {}, "triggered_categories": []}
    timed.sort(key=lambda kv: kv[0])
    anchor, earliest = timed[-1][0], timed[0][0]
    win = datetime.timedelta(minutes=window_minutes)
    base_span = datetime.timedelta(minutes=baseline_minutes)
    recent_start = anchor - win
    baseline_start = recent_start - base_span
    complete = earliest <= baseline_start
    fmt = "%Y-%m-%d %H:%M:%S"
    base.update({"anchor_at": anchor.strftime(fmt),
                 "earliest_at": earliest.strftime(fmt),
                 "baseline_complete": complete})
    n_buckets = baseline_minutes // window_minutes + 1
    base["buckets"] = _trend_buckets(timed, anchor, win, n_buckets, fmt)
    hours = baseline_minutes / 60.0
    win_hours = window_minutes / 60.0
    cats: dict[str, dict] = {}
    triggered_cats: list[str] = []
    any_unknown = False
    for cat in CATEGORIES:
        entry, status = _trend_category_stats(
            cat, timed, recent_start, anchor, baseline_start, hours,
            win_hours, thresholds, complete)
        cats[cat] = entry
        if status == "triggered":
            triggered_cats.append(cat)
        elif status == "unknown":
            any_unknown = True
    base["categories"] = cats
    base["triggered_categories"] = triggered_cats
    if triggered_cats:
        base.update({"status": "triggered", "triggered": True})
    elif any_unknown or bad_ts or bad_rows:
        base.update({"status": "unknown", "triggered": None})
    else:
        base.update({"status": "not_triggered", "triggered": False})
    return base


def denial_trend(*, queue_root: Path | str | None = None,
                 env: dict | None = None, scan_limit: int = 2000,
                 min_recent=None, factor=None, burst=None) -> dict:
    """拒绝账本趋势/告警判定（只读，不落账不轮转）。

    关闭/无从定位/读不出来 status 分开明示、triggered
    写 None 不冒充未激增；账本不存在 status=no_data、
    triggered=False 只表示账上没有（同 denial_summary
    零口径）。"""
    try:
        scan = scan_denial_ledger(queue_root=queue_root, env=env,
                                  scan_limit=scan_limit)
    except OSError as exc:  # noqa: swallow（读不出来是报告内容）
        trend = _trend_from_rows([], env=env, min_recent=min_recent,
                                 factor=factor, burst=burst)
        return {**trend, "status": "unreadable", "triggered": None,
                "error": f"{type(exc).__name__}: {exc}"}
    if scan["disabled"] or scan["unconfigured"]:
        trend = _trend_from_rows([], env=env, min_recent=min_recent,
                                 factor=factor, burst=burst)
        return {**trend,
                "status": "disabled" if scan["disabled"]
                else "unconfigured",
                "triggered": None, "error": ""}
    trend = _trend_from_rows(
        scan["rows"], bad_rows=scan["bad_rows"],
        truncated=scan["truncated"], env=env,
        min_recent=min_recent, factor=factor, burst=burst)
    return {**trend, "error": ""}


def _empty_denial_summary() -> dict:
    """读不出/未启用时的全 null 占位（不写 0 冒充没被拒过）。"""
    return {"exists": None, "count": None, "bad_rows": None,
            "total_lines": None, "truncated": None,
            "by_category": None, "directions": None,
            "pairs": None, "pairs_other": None,
            "pairs_truncated": None, "types": None,
            "recent": None, "latest_at": None, "trend": None,
            "segments": None, "archive_segments": None}


def _denial_scan_error(exc, queue_root, env, source: str,
                       empty: dict) -> dict:
    """账本读取 OSError：路径与错误明说，计数一律 null。"""
    target = ledger_path(queue_root, env)
    return {"disabled": False, "unconfigured": False,
            "path": str(target) if target else None, **empty,
            "trend": {**_trend_from_rows([], env=env),
                      "status": "unreadable", "triggered": None,
                      "error": f"{type(exc).__name__}: {exc}"},
            "rotation": ROT.rotation_state(target, env),
            "error": f"{type(exc).__name__}: {exc}",
            "source": source}


def _denial_disabled_summary(scan: dict, env, source: str,
                             empty: dict) -> dict:
    """禁用/未配置分支：状态明示，不产出计数。"""
    return {"disabled": scan["disabled"],
            "unconfigured": scan["unconfigured"],
            "path": None, **empty, "error": "",
            "trend": {**_trend_from_rows([], env=env),
                      "status": "disabled" if scan["disabled"]
                      else "unconfigured",
                      "triggered": None, "error": ""},
            "rotation": ROT.rotation_state(None, env),
            "source": source}


def _aggregate_denial_rows(rows: list[dict]):
    """分类/主体方向/发送→收件对/类型四个计数。"""
    by_category = {c: 0 for c in CATEGORIES}
    directions: dict[str, int] = {}
    pairs: dict[str, int] = {}
    types: dict[str, int] = {}
    for r in rows:
        cat = str(r.get("category") or "")
        by_category[cat] = by_category.get(cat, 0) + 1
        d = (f"{r.get('sender_kind') or 'invalid'}->"
             f"{r.get('recipient_kind') or 'invalid'}")
        directions[d] = directions.get(d, 0) + 1
        p = f"{r.get('sender') or '?'} -> {r.get('recipient') or '?'}"
        pairs[p] = pairs.get(p, 0) + 1
        t = str(r.get("type") or "") or "(空)"
        types[t] = types.get(t, 0) + 1
    return by_category, directions, pairs, types


def _recent_denial_rows(rows: list[dict], recent: int) -> list[dict]:
    """最近 N 条落账行（已脱敏，不含正文）。"""
    return [{
        "at": str(r.get("at") or ""),
        "sender": str(r.get("sender") or ""),
        "recipient": str(r.get("recipient") or ""),
        "sender_kind": str(r.get("sender_kind") or ""),
        "recipient_kind": str(r.get("recipient_kind") or ""),
        "type": str(r.get("type") or ""),
        "category": str(r.get("category") or ""),
        "reason": str(r.get("reason") or "")[:MAX_REASON_CHARS],
        "content_ref": r.get("content_ref"),
        "content_chars": r.get("content_chars")
        if isinstance(r.get("content_chars"), int) else None,
    } for r in rows[-max(1, int(recent)):]]


def denial_summary(*, queue_root: Path | str | None = None,
                   env: dict | None = None, scan_limit: int = 2000,
                   recent: int = 10) -> dict:
    """拒绝账本计数汇总（控制台/doctor 共用形状）。

    count 是扫描窗口内拒绝尝试数，by_category 按词表补零
    （零是窗口内数过为零），directions 是主体类方向分布，
    pairs 是发送→收件对封顶明细。关闭/无从定位/读不出
    计数一律 None + disabled/unconfigured/error 明示，
    不写 0 冒充没被拒过。recent 只给落账行字段（已脱敏、
    不含正文）。path 只给文件名口径由调用方决定是否外发
    ——本汇总带完整 path 供 doctor 文件面定位，控制台投影
    须剥除（同 doctor_history 目录路径纪律）。
    """
    source = ("comm-denial-events.jsonl 通信拒绝账本"
              "（gateways.message.denial_ledger）")
    empty = _empty_denial_summary()
    try:
        scan = scan_denial_ledger(queue_root=queue_root, env=env,
                                  scan_limit=scan_limit)
    except OSError as exc:  # noqa: swallow（读不出来是报告内容，计数写 null）
        return _denial_scan_error(exc, queue_root, env, source, empty)
    if scan["disabled"] or scan["unconfigured"]:
        return _denial_disabled_summary(scan, env, source, empty)
    rows = scan["rows"]
    by_category, directions, pairs, types = _aggregate_denial_rows(rows)
    ordered = sorted(pairs.items(), key=lambda kv: (-kv[1], kv[0]))
    pair_rows = [{"name": k, "count": v} for k, v in ordered[:20]]
    recent_rows = _recent_denial_rows(rows, recent)
    return {
        "disabled": False, "unconfigured": False,
        "path": scan["path"], "exists": scan["exists"],
        "count": len(rows), "bad_rows": scan["bad_rows"],
        "total_lines": scan["total_lines"],
        "truncated": scan["truncated"], "error": "",
        "by_category": by_category,
        "directions": dict(sorted(directions.items())),
        "pairs": pair_rows,
        "pairs_other": sum(v for _, v in ordered[20:]),
        "pairs_truncated": len(ordered) > 20,
        "types": dict(sorted(types.items())),
        "recent": recent_rows,
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "rotation": scan["rotation"],
        "latest_at": (str(rows[-1].get("at") or "") or None)
        if rows else None,
        "trend": _trend_from_rows(
            rows, bad_rows=scan["bad_rows"],
            truncated=scan["truncated"], env=env),
        "source": source,
    }


__all__ = ["LEDGER_ENV", "LEDGER_NAME", "CATEGORIES",
           "MAX_REASON_CHARS", "TREND_WINDOW_MINUTES",
           "TREND_BASELINE_MINUTES", "TREND_MIN_RECENT",
           "TREND_FACTOR", "TREND_BURST", "TREND_MIN_RECENT_ENV",
           "TREND_FACTOR_ENV", "TREND_BURST_ENV",
           "ledger_disabled", "ledger_path", "record_denial",
           "scan_denial_ledger", "denial_summary", "denial_trend"]
