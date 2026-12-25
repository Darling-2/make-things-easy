#!/usr/bin/env python3
"""cron 求值器 + trigger_pump cron 派发测试。

钉住的语义：五字段语法（*/n、范围、列表、步进、名称）正负例、
next_after 跨日/跨月/闰年、日/周 OR 规则、本地时间口径、
不可能表达式明说、pump cron 真派发与时隙幂等、首次补派窗口、
非法表达式进 errors 不装没事。全程临时目录，pump 用例按本地
时间反推表达式，不依赖运行机器时区。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import cron_expr as CRON        # noqa: E402
from agent_stack.gateways.external import trigger_pump as PUMP     # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402
from agent_stack.store.topic import TopicStore                     # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（要的就是异常本身）
        return exc
    return None


print("[A] 解析：合法形状")
c = CRON.parse("*/15 9-17 * * MON-FRI")
check("步进+范围+名称", c.minutes == frozenset({0, 15, 30, 45})
      and c.hours == frozenset(range(9, 18))
      and c.days_of_week == frozenset({1, 2, 3, 4, 5}), str(c))
c = CRON.parse("0,30 3 1,15 JAN,MAR *")
check("列表+月名", c.minutes == frozenset({0, 30})
      and c.days_of_month == frozenset({1, 15})
      and c.months == frozenset({1, 3}), str(c))
c = CRON.parse("5/20 * * * 0,7")
check("a/n 步进 + 周日 0/7 归一", c.minutes == frozenset({5, 25, 45})
      and c.days_of_week == frozenset({0}), str(c))
c = CRON.parse("0 9-17/2 * * *")
check("范围步进", c.hours == frozenset({9, 11, 13, 15, 17}), str(c))
check("parse 幂等传 CronExpr", CRON.parse(c) is c)

print("[B] 解析：非法明确报错（负向）")
for expr, why in [
        ("", "空"), ("* * * *", "四字段"), ("* * * * * *", "六字段"),
        ("@daily", "别名不支持"), ("60 * * * *", "分越界"),
        ("* 24 * * *", "时越界"), ("* * 0 * *", "日越界"),
        ("* * * 13 *", "月越界"), ("* * * * 8", "周越界"),
        ("*/0 * * * *", "步进 0"), ("*/x * * * *", "步进非数字"),
        ("5-1 * * * *", "范围倒置"), ("1,,2 * * * *", "空列表项"),
        ("? * * * *", "? 不支持"), ("0 0 L * *", "L 不支持"),
        ("0 0 * FOO *", "月名非法"), ("1/2/3 * * * *", "双斜杠"),
        ("-5 * * * *", "负数")]:
    exc = _raises(lambda e=expr: CRON.parse(e))
    check(f"非法表达式报错：{why} {expr!r}",
          isinstance(exc, CRON.CronError), repr(exc))

print("[C] next_after：跨日/跨月/闰年/边界")
check("同日稍后", CRON.next_after("30 10 * * *",
      datetime(2026, 12, 22, 10, 5)) == datetime(2026, 12, 22, 10, 30))
check("严格之后（整点不算）", CRON.next_after("5 10 * * *",
      datetime(2026, 12, 22, 10, 5)) == datetime(2026, 12, 23, 10, 5))
check("inclusive 含当前分钟", CRON.next_after(
      "5 10 * * *", datetime(2026, 12, 22, 10, 5), inclusive=True)
      == datetime(2026, 12, 22, 10, 5))
check("带秒不算命中当前分钟", CRON.next_after(
      "5 10 * * *", datetime(2026, 12, 22, 10, 5, 30), inclusive=True)
      == datetime(2026, 12, 23, 10, 5))
check("跨月", CRON.next_after("0 0 1 * *", datetime(2026, 12, 22, 10, 5))
      == datetime(2027, 1, 1, 0, 0))
check("跨年", CRON.next_after("0 0 1 1 *", datetime(2026, 12, 22, 10, 5))
      == datetime(2027, 1, 1, 0, 0))
check("闰年 2/29", CRON.next_after("0 0 29 2 *", datetime(2027, 3, 1))
      == datetime(2028, 2, 29, 0, 0))
check("世纪非闰 2096→2104", CRON.next_after(
      "0 0 29 2 *", datetime(2096, 3, 1)) == datetime(2104, 2, 29, 0, 0))
check("月末 31 日跳过小月", CRON.next_after(
      "0 0 31 * *", datetime(2026, 4, 1)) == datetime(2026, 5, 31, 0, 0))
check("工作日范围跳周末", CRON.next_after(
      "0 9 * * MON-FRI", datetime(2026, 12, 25, 10, 0))  # 2026-12-25 周五
      == datetime(2026, 12, 28, 9, 0))
exc = _raises(lambda: CRON.next_after("0 0 30 2 *", datetime(2026, 1, 1)))
check("不可能日期（2/30）明说", isinstance(exc, CRON.CronError), repr(exc))

print("[D] 日/周 OR 规则 + matches/prev")
# 2026-12-22 是周二。dom=25（周五）与 dow=二 都受限 → 任一命中。
check("OR：25 日或周二取近者", CRON.next_after(
      "0 0 25 * 2", datetime(2026, 12, 23, 10, 0))
      == datetime(2026, 12, 25, 0, 0))
check("OR：周二比下月 25 近", CRON.next_after(
      "0 0 25 * 2", datetime(2026, 12, 26, 10, 0))
      == datetime(2026, 12, 29, 0, 0))
check("只有 dom 受限", CRON.next_after(
      "0 0 25 * *", datetime(2026, 12, 26, 10, 0))
      == datetime(2027, 1, 25, 0, 0))
check("matches 命中/不命中",
      CRON.matches("5 10 * * *", datetime(2026, 12, 22, 10, 5, 59))
      and not CRON.matches("5 10 * * *", datetime(2026, 12, 22, 10, 6)))
check("prev_at_or_before", CRON.prev_at_or_before(
      "0 3 * * *", datetime(2026, 12, 22, 10, 5))
      == datetime(2026, 12, 22, 3, 0))
check("prev 跨月", CRON.prev_at_or_before(
      "0 0 1 * *", datetime(2026, 12, 22, 10, 5))
      == datetime(2026, 12, 1, 0, 0))

print("[E] is_due / due_slot 口径")
now = datetime(2026, 12, 22, 10, 5)
check("首次运行窗口内补派", CRON.is_due("0 10 * * *", now))
check("首次运行窗口外不补陈年时隙", not CRON.is_due("0 3 * * *", now))
check("有 last_run 且时隙更新 → 到期",
      CRON.is_due("0 3 * * *", now, last_run=datetime(2026, 12, 21, 3, 0)))
check("同槽已派 → 未到期",
      not CRON.is_due("0 3 * * *", now,
                      last_run=datetime(2026, 12, 22, 3, 0)))
check("due_slot 返回触发时刻",
      CRON.due_slot("0 10 * * *", now) == datetime(2026, 12, 22, 10, 0))
cfg = TR.TriggerConfig(name="c", kind="schedule", cron="0 10 * * *",
                       goal_template="跑巡检任务并汇总")
check("triggers.is_due cron 分支", TR.is_due(cfg, last_run=None, now=now))
bad_cfg = TR.TriggerConfig(name="b", kind="schedule", cron="99 * * * *",
                           goal_template="跑巡检任务并汇总")
exc = _raises(lambda: TR.is_due(bad_cfg, last_run=None, now=now))
check("triggers.is_due 非法 cron 抛错不装未到期",
      isinstance(exc, CRON.CronError), repr(exc))

print("[F] pump cron 派发与幂等（本地时间反推，不依赖机器时区）")
with tempfile.TemporaryDirectory() as raw_tmp:
    tmp = Path(raw_tmp)
    os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
    os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
    os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
    LIM.LIMITS_FILE = tmp / "limits.json"
    LIM.AUDIT_LOG = tmp / "limits-audit.jsonl"
    for attr in ("LIFE_CFG", "HERMES_CFG", "HERMES_LIFE",
                 "HERMES_WORKER", "HERMES_MANAGER"):
        setattr(LIM, attr, tmp / f"{attr}.absent")
    LIM.LIMITS_FILE.write_text(json.dumps(
        {"external": {}, "unit": {"intake_cutover": True},
         "__pad": "x" * 64}), encoding="utf-8")
    store_root = tmp / "pump-topics"
    store_root.mkdir()
    store = TopicStore(root=store_root)

    # 以一个固定 UTC 时刻为 now，按本地墙钟反推 cron 表达式：
    # 触发时刻 = now 前 30 分钟（首次补派窗口内）。
    now_utc = datetime(2026, 12, 22, 10, 5, tzinfo=timezone.utc)
    slot_local = (now_utc - timedelta(minutes=30)).astimezone()
    cron_expr = f"{slot_local.minute} {slot_local.hour} * * *"
    stale_local = (now_utc - timedelta(hours=5)).astimezone()
    stale_expr = f"{stale_local.minute} {stale_local.hour} * * *"
    cfg_path = tmp / "triggers.json"
    cfg_path.write_text(json.dumps({"triggers": [
        {"name": "cronjob", "kind": "schedule", "cron": cron_expr,
         "goal_template": "跑 cron 巡检并汇总异常"},
        {"name": "cronstale", "kind": "schedule", "cron": stale_expr,
         "goal_template": "跑陈年时隙巡检任务"},
        {"name": "cronbad", "kind": "schedule", "cron": "99 * * * *",
         "goal_template": "跑非法表达式巡检"},
        {"name": "cronnone", "kind": "schedule",
         "goal_template": "跑没配时间的巡检"},
    ]}), encoding="utf-8")
    state = tmp / "pump-state.json"

    s1 = PUMP.pump_once(now=now_utc, config_path=cfg_path,
                        state_path=state, store=store)
    rows = [r for r in s1["dispatched"] if r["trigger"] == "cronjob"]
    check("cron 到期真派发", len(rows) == 1 and rows[0]["ok"]
          and rows[0]["created"], str(s1))
    check("时隙键=cron 触发时刻（本地）",
          rows and rows[0]["slot"] == slot_local.replace(
              second=0, microsecond=0).isoformat(), str(rows))
    check("首次窗口外时隙不补派、明说跳过",
          any(r["trigger"] == "cronstale" for r in s1["skipped"])
          and not any(r["trigger"] == "cronstale"
                      for r in s1["dispatched"]), str(s1))
    check("非法表达式进 errors 明说",
          any(r["trigger"] == "cronbad" for r in s1["errors"]), str(s1))
    check("没配 interval/cron 明说跳过",
          any(r["trigger"] == "cronnone" for r in s1["skipped"]), str(s1))

    s2 = PUMP.pump_once(now=now_utc + timedelta(minutes=10),
                        config_path=cfg_path, state_path=state, store=store)
    check("同槽重泵不重复派发",
          not any(r["trigger"] == "cronjob" for r in s2["dispatched"])
          and any(r["trigger"] == "cronjob" for r in s2["skipped"]),
          str(s2))

    # 状态丢失（删状态文件）同槽重泵：intake 幂等键兜底不新建。
    state.unlink()
    s3 = PUMP.pump_once(now=now_utc + timedelta(minutes=20),
                        config_path=cfg_path, state_path=state, store=store)
    rows3 = [r for r in s3["dispatched"] if r["trigger"] == "cronjob"]
    check("状态丢失重泵幂等落同一 topic（不新建）",
          len(rows3) == 1 and rows3[0]["ok"]
          and rows3[0]["created"] is False
          and rows3[0]["topic"] == rows[0]["topic"], str(s3))

    s4 = PUMP.pump_once(now=now_utc + timedelta(days=1),
                        config_path=cfg_path, state_path=state, store=store)
    rows4 = [r for r in s4["dispatched"] if r["trigger"] == "cronjob"]
    check("下一时隙再派发新 topic",
          len(rows4) == 1 and rows4[0]["ok"] and rows4[0]["created"],
          str(s4))

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败：", "、".join(_bad))
    sys.exit(1)
print("全部通过")
