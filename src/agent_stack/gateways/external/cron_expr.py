"""五字段 cron 表达式求值 —— stdlib 自写，不引 croniter。

补全 triggers 的 schedule 形状：此前 cron 只存字符串、判定归部署层，
泵对 cron 型源只能跳过明说。本模块是纯逻辑求值器，trigger_pump
据此真派发。

语法（分 时 日 月 周）
----------------------
每字段支持：`*`、`*/n`、单值 `a`、范围 `a-b`、`a-b/n`、`a/n`
（= a 到字段上限每 n）、逗号列表的任意组合。月/周字段另认三字母
英文名（JAN-DEC / SUN-SAT，大小写不敏感）。周字段 0 与 7 都是周日。
不支持 `?`/`L`/`W`/`#`/`@daily` 等扩展语法——出现即明确报错，
不猜、不静默降级。字段数不是 5、值越界、步进为 0、范围倒置
同样抛 `CronError`。

语义
----
- **本地时间**：表达式按运行机器的本地墙钟时间求值（与系统 crontab
  一致）。传入 aware datetime 时先换算到本地时区再匹配，返回带
  本地时区的 aware 结果；传入 naive 时按本地墙钟原样返回 naive。
  DST 跳变日的重复/缺失小时不做特殊处理（墙钟语义，明示）。
- **日/周 OR 规则**（Vixie cron 标准）：日与周字段都受限时，
  任一命中即命中；只有一个受限时由它决定；都不受限时每天命中。
  "受限"按值集判定（`*/1` 等于全集，算不受限）。
- **不可能的表达式**（如 `0 0 30 2 *` 2 月 30 日）：parse 不报错
  （字段各自合法），next_after/prev 搜索 10 年无果后抛 CronError
  明说，调用方能区分"表达式写错"与"永远不会触发"。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

#: 首次运行（无 last_run 记录）时的补派窗口：最近时隙在此窗口内
#: 才补派，防新部署/状态丢失时把陈年时隙（如去年 2 月 29 日）
#: 当成到期任务派出去。有 last_run 时不设窗口：只派最近一个
#: 错过的时隙，不逐个补历史。
DEFAULT_CATCHUP = timedelta(hours=2)

#: next/prev 搜索上限（年）：覆盖闰年世纪间隔（2096→2104 共 8 年）。
_SEARCH_YEARS = 10

_MONTH_NAMES = {name: i + 1 for i, name in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"))}
_DOW_NAMES = {name: i for i, name in enumerate(
    ("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"))}

# (字段名, 最小值, 最大值, 名称表)
_FIELDS = (
    ("分", 0, 59, None),
    ("时", 0, 23, None),
    ("日", 1, 31, None),
    ("月", 1, 12, _MONTH_NAMES),
    ("周", 0, 7, _DOW_NAMES),
)


class CronError(ValueError):
    """cron 表达式非法或永不触发：明确拒绝，不猜。"""


@dataclass(frozen=True)
class CronExpr:
    """解析后的 cron 表达式：各字段的值集 + 日/周受限标记。"""

    expression: str
    minutes: frozenset
    hours: frozenset
    days_of_month: frozenset
    months: frozenset
    days_of_week: frozenset      # 0=周日 … 6=周六（7 已归一为 0）
    dom_restricted: bool
    dow_restricted: bool


def _value(token: str, lo: int, hi: int, names: dict | None,
           field_name: str, expr: str) -> int:
    if names and token.upper() in names:
        return names[token.upper()]
    if not token.isdigit():
        raise CronError(
            f"cron 表达式 {expr!r} 的{field_name}字段值非法：{token!r}")
    value = int(token)
    if not lo <= value <= hi:
        raise CronError(
            f"cron 表达式 {expr!r} 的{field_name}字段值越界："
            f"{value} 不在 {lo}-{hi}")
    return value


def _parse_field(text: str, lo: int, hi: int, names: dict | None,
                 field_name: str, expr: str) -> frozenset:
    values: set[int] = set()
    for item in text.split(","):
        if not item:
            raise CronError(
                f"cron 表达式 {expr!r} 的{field_name}字段有空列表项")
        base, slash, step_text = item.partition("/")
        if "/" in step_text:
            raise CronError(
                f"cron 表达式 {expr!r} 的{field_name}字段步进非法：{item!r}")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) <= 0:
                raise CronError(
                    f"cron 表达式 {expr!r} 的{field_name}字段步进非法："
                    f"{item!r}（步进须为正整数）")
            step = int(step_text)
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            lo_text, _, hi_text = base.partition("-")
            if not lo_text or not hi_text or "-" in hi_text:
                raise CronError(
                    f"cron 表达式 {expr!r} 的{field_name}字段范围非法："
                    f"{item!r}")
            start = _value(lo_text, lo, hi, names, field_name, expr)
            end = _value(hi_text, lo, hi, names, field_name, expr)
            if start > end:
                raise CronError(
                    f"cron 表达式 {expr!r} 的{field_name}字段范围倒置："
                    f"{item!r}（不支持跨界回绕）")
        else:
            start = _value(base, lo, hi, names, field_name, expr)
            # a/n = a 到上限每 n；裸 a = 单值。
            end = hi if slash else start
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse(expr: str | CronExpr) -> CronExpr:
    """解析五字段 cron 表达式。非法即抛 CronError，不返回半成品。"""
    if isinstance(expr, CronExpr):
        return expr
    text = str(expr or "").strip()
    parts = text.split()
    if len(parts) != 5:
        raise CronError(
            f"cron 表达式须为五字段（分 时 日 月 周）：{expr!r}"
            f"（得到 {len(parts)} 段；@daily 等别名不支持）")
    parsed = [_parse_field(part, lo, hi, names, name, text)
              for part, (name, lo, hi, names) in zip(parts, _FIELDS)]
    minutes, hours, dom, months, dow = parsed
    dow = frozenset(0 if d == 7 else d for d in dow)
    return CronExpr(
        expression=text, minutes=minutes, hours=hours,
        days_of_month=dom, months=months, days_of_week=dow,
        dom_restricted=dom != frozenset(range(1, 32)),
        dow_restricted=dow != frozenset(range(7)))


def _day_matches(cron: CronExpr, day) -> bool:
    if day.month not in cron.months:
        return False
    dom_hit = day.day in cron.days_of_month
    # Python weekday(): 周一=0…周日=6；cron: 周日=0…周六=6。
    dow_hit = (day.weekday() + 1) % 7 in cron.days_of_week
    if cron.dom_restricted and cron.dow_restricted:
        return dom_hit or dow_hit
    if cron.dom_restricted:
        return dom_hit
    if cron.dow_restricted:
        return dow_hit
    return True


def _to_local_wall(dt: datetime) -> tuple[datetime, object]:
    """aware → 本地墙钟 naive + 本地 tz；naive 原样（tz=None）。"""
    if dt.tzinfo is None:
        return dt, None
    local = dt.astimezone()
    return local.replace(tzinfo=None), local.tzinfo


def _from_wall(wall: datetime, tz) -> datetime:
    return wall.replace(tzinfo=tz) if tz is not None else wall


def matches(expr: str | CronExpr, dt: datetime) -> bool:
    """dt（本地墙钟）是否落在触发分钟内（秒/微秒忽略）。"""
    cron = parse(expr)
    wall, _tz = _to_local_wall(dt)
    return (wall.minute in cron.minutes and wall.hour in cron.hours
            and _day_matches(cron, wall.date()))


def next_after(expr: str | CronExpr, dt: datetime, *,
               inclusive: bool = False) -> datetime:
    """dt 之后（inclusive 时含 dt 所在分钟）的下一个触发时刻。

    结果秒/微秒为 0；aware 输入返回本地时区 aware，naive 返回 naive。
    10 年内无触发（不可能的表达式）抛 CronError。
    """
    cron = parse(expr)
    wall, tz = _to_local_wall(dt)
    times = sorted((h, m) for h in cron.hours for m in cron.minutes)
    day = wall.date()
    for offset in range(366 * _SEARCH_YEARS + 2):
        current = day + timedelta(days=offset)
        if not _day_matches(cron, current):
            continue
        for hour, minute in times:
            candidate = datetime(current.year, current.month, current.day,
                                 hour, minute)
            if candidate > wall or (inclusive and candidate == wall):
                return _from_wall(candidate, tz)
    raise CronError(
        f"cron 表达式 {cron.expression!r} 在 {_SEARCH_YEARS} 年内无触发时刻"
        "（如 2 月 30 日这类不可能的日期）")


def prev_at_or_before(expr: str | CronExpr, dt: datetime) -> datetime:
    """dt 或之前最近的触发时刻。10 年内无触发抛 CronError。"""
    cron = parse(expr)
    wall, tz = _to_local_wall(dt)
    times = sorted(((h, m) for h in cron.hours for m in cron.minutes),
                   reverse=True)
    day = wall.date()
    for offset in range(366 * _SEARCH_YEARS + 2):
        current = day - timedelta(days=offset)
        if not _day_matches(cron, current):
            continue
        for hour, minute in times:
            candidate = datetime(current.year, current.month, current.day,
                                 hour, minute)
            if candidate <= wall:
                return _from_wall(candidate, tz)
    raise CronError(
        f"cron 表达式 {cron.expression!r} 在过去 {_SEARCH_YEARS} 年内"
        "无触发时刻（不可能的日期）")


def due_slot(expr: str | CronExpr, now: datetime, *,
             last_run: datetime | None = None,
             catchup: timedelta = DEFAULT_CATCHUP) -> datetime | None:
    """到期时隙：应派发的触发时刻，未到期返回 None。

    时隙 = now 或之前最近的触发时刻。last_run 是上次已派发的时隙：
    时隙比它新才到期（同一时隙重泵不重复派，错过多个只派最近一个）。
    无 last_run（首次/状态丢失）时只补派 catchup 窗口内的时隙，
    更旧的视为部署前历史不补。last_run 与 now 时区口径不一致时
    统一换算到本地墙钟比较。
    """
    slot = prev_at_or_before(expr, now)
    if last_run is not None:
        last_wall, _ = _to_local_wall(last_run)
        slot_wall, _ = _to_local_wall(slot)
        return slot if slot_wall > last_wall else None
    now_wall, _ = _to_local_wall(now)
    slot_wall, _ = _to_local_wall(slot)
    return slot if now_wall - slot_wall <= catchup else None


def is_due(expr: str | CronExpr, now: datetime, *,
           last_run: datetime | None = None,
           catchup: timedelta = DEFAULT_CATCHUP) -> bool:
    """是否到期（due_slot 非空）。非法表达式抛 CronError。"""
    return due_slot(expr, now, last_run=last_run, catchup=catchup) is not None


__all__ = ["CronError", "CronExpr", "DEFAULT_CATCHUP", "parse", "matches",
           "next_after", "prev_at_or_before", "due_slot", "is_due"]
