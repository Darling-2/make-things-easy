#!/usr/bin/env python3
"""拒绝账本趋势/告警口径（第六十九批）回归。

钉住：denial_trend 以账上最新行时间为锚，近 1 小时逐
分类对前 6 小时基线均值判定激增（近窗 ≥10 且 ≥3× 基线
每小时均值）与绝对爆发（近窗 ≥20 不依赖基线）；基线覆盖
不全且未达爆发写 unknown 不冒充未激增；坏时间戳/坏行
未触发时整体 unknown；阈值参数 > env > 默认、写错判定
unknown 不回默认；关闭/无从定位/读不出 triggered 写
None、账本不存在 no_data。denial_summary 同账带 trend，
doctor 账本面 denial 行带 trend、触发进 warnings 抬
level、阈值写错进 warnings，render 明说；控制台 handoff
面同账、dashboard 渲染触发/未激增/未知/缺失四态，
Node 不可用时明说跳过渲染段。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# console 已拆 html/css/js（main 结构）：接线断言读三件套拼接，
# Swarm 页 section 在 html、样式在 css、渲染在 js。
class _ConsoleAssets:
    def read_text(self, encoding="utf-8"):
        return "".join((ROOT / "dashboard" / name).read_text(
            encoding=encoding)
            for name in ("console.html", "console.css", "console.js"))


HTML = _ConsoleAssets()
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.apps import swarm_views as SV               # noqa: E402
from agent_stack.gateways.message import denial_ledger as DL  # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

_ok = 0
_bad: list[str] = []

_ENVS = (DL.LEDGER_ENV, DL.TREND_MIN_RECENT_ENV,
         DL.TREND_FACTOR_ENV, DL.TREND_BURST_ENV,
         "AGENT_STACK_QUEUE", "AGENT_STACK_HOME", "HOME")
_saved = {k: os.environ.get(k) for k in _ENVS}
for _k in _ENVS:
    os.environ.pop(_k, None)


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


REASONS = {"undeclared_edge": "未声明的通信边: a > b",
           "self_send": "不许给自己发消息",
           "completion_group": "worker_done 禁止群发",
           "other": "别的理由"}


def seed(qroot: Path, rows: list[tuple[str, str, int]],
         env: dict | None = None) -> None:
    for at, cat, n in rows:
        for _ in range(n):
            DL.record_denial(sender="worker:a", recipient="worker:b",
                             type="note", reason=REASONS[cat],
                             content="x", queue_root=qroot,
                             env=env or {}, at=at)


tmp = Path(tempfile.mkdtemp(prefix="swarm-denial-trend-"))
ANCHOR = "2026-12-24 12:00:00"

print("[A] 接线锚点")
html = HTML.read_text(encoding="utf-8")
check("trend API + doctor/dashboard 接线",
      "denial_trend" in DL.__all__
      and "denial_category_surge" in
      (ROOT / "src/agent_stack/apps/swarm/doctor_snapshot.py")
      .read_text(encoding="utf-8")
      and hasattr(SD, "_warnings_denial_trend")
      and "拒绝激增" in html and "Denial trend" in html)

print("[B] 分类激增（基线完整）")
q1 = tmp / "q1"
# 最早行在基线窗起点（05:00）之前，基线 6 小时共 6 次
seed(q1, [("2026-12-24 04:00:00", "other", 1),
          ("2026-12-24 06:00:00", "undeclared_edge", 6),
          ("2026-12-24 11:30:00", "undeclared_edge", 12),
          (ANCHOR, "other", 1)])
t = DL.denial_trend(queue_root=q1, env={})
cat = t["categories"]["undeclared_edge"]
check("激增触发（12 ≥10 且 ≥3×1/hr）",
      t["status"] == "triggered" and t["triggered"] is True
      and t["triggered_categories"] == ["undeclared_edge"]
      and cat["recent"] == 12 and cat["baseline_total"] == 6
      and cat["baseline_per_hour"] == 1.0 and cat["ratio"] == 12.0
      and cat["surge"] is True and cat["burst"] is False,
      json.dumps(t, ensure_ascii=False)[:300])
check("锚点=最新行、基线完整、桶 7 个近窗在末",
      t["anchor_at"] == ANCHOR and t["baseline_complete"] is True
      and len(t["buckets"]) == 7 and t["buckets"][-1]["recent"]
      and t["buckets"][-1]["total"] == 13
      and sum(b["total"] for b in t["buckets"]) == 19)
check("未激增分类不误报",
      t["categories"]["other"]["status"] == "not_triggered"
      and t["categories"]["self_send"]["recent"] == 0)

print("[C] 未激增 / 新分类涌现 / 基线高位")
q2 = tmp / "q2"
seed(q2, [("2026-12-24 04:00:00", "other", 1),
          ("2026-12-24 06:00:00", "undeclared_edge", 30),
          ("2026-12-24 11:30:00", "undeclared_edge", 12),
          (ANCHOR, "other", 1)])
t2 = DL.denial_trend(queue_root=q2, env={})
check("基线 5/hr、近窗 12 <3×5 不激增",
      t2["status"] == "not_triggered" and t2["triggered"] is False
      and t2["categories"]["undeclared_edge"]["ratio"] == 2.4)
q3 = tmp / "q3"
seed(q3, [("2026-12-24 04:00:00", "other", 1),
          ("2026-12-24 11:30:00", "self_send", 10),
          (ANCHOR, "other", 1)])
t3 = DL.denial_trend(queue_root=q3, env={})
check("基线为零的新分类达最小量判激增、ratio 写 None",
      t3["triggered_categories"] == ["self_send"]
      and t3["categories"]["self_send"]["ratio"] is None)

print("[D] 基线覆盖不全与绝对爆发")
q4 = tmp / "q4"
seed(q4, [("2026-12-24 11:30:00", "undeclared_edge", 12),
          (ANCHOR, "undeclared_edge", 1)])
t4 = DL.denial_trend(queue_root=q4, env={})
check("覆盖不全未达爆发写 unknown 不冒充未激增",
      t4["status"] == "unknown" and t4["triggered"] is None
      and t4["baseline_complete"] is False
      and t4["categories"]["undeclared_edge"]["status"]
      == "unknown")
q5 = tmp / "q5"
seed(q5, [("2026-12-24 11:30:00", "completion_group", 20),
          (ANCHOR, "other", 1)])
t5 = DL.denial_trend(queue_root=q5, env={})
check("近窗 20 绝对爆发不依赖基线",
      t5["status"] == "triggered"
      and t5["categories"]["completion_group"]["burst"] is True)
q6 = tmp / "q6"
seed(q6, [("2026-12-24 11:30:00", "other", 3), (ANCHOR, "other", 1)])
t6 = DL.denial_trend(queue_root=q6, env={})
check("覆盖不全但近窗低于最小量判未激增",
      t6["status"] == "not_triggered" and t6["triggered"] is False)

print("[E] 坏时间戳/坏行/空账/五态")
q7 = tmp / "q7"
seed(q7, [("2026-12-24 04:00:00", "other", 1),
          ("不是时间", "undeclared_edge", 3),
          (ANCHOR, "other", 1)])
t7 = DL.denial_trend(queue_root=q7, env={})
check("坏时间戳计数、未触发整体 unknown",
      t7["bad_timestamps"] == 3 and t7["status"] == "unknown"
      and t7["triggered"] is None)
with open(q7 / DL.LEDGER_NAME, "a", encoding="utf-8") as fh:
    fh.write("not json\n")
t7b = DL.denial_trend(queue_root=q7, env={})
check("坏行计数随 trend", t7b["bad_rows"] == 1
      and t7b["status"] == "unknown")
t8 = DL.denial_trend(queue_root=tmp / "nope", env={})
check("账本不存在 no_data、triggered False 只表示账上没有",
      t8["status"] == "no_data" and t8["triggered"] is False
      and t8["categories"] == {})
check("关闭/无从定位 triggered 写 None",
      DL.denial_trend(queue_root=q1,
                      env={DL.LEDGER_ENV: "off"})["status"]
      == "disabled"
      and DL.denial_trend(env={})["status"] == "unconfigured"
      and DL.denial_trend(env={})["triggered"] is None)
q9 = tmp / "q9"
q9.mkdir()
(q9 / DL.LEDGER_NAME).mkdir()
t9 = DL.denial_trend(queue_root=q9, env={})
check("读不出来 unreadable 写 None", t9["status"] == "unreadable"
      and t9["triggered"] is None and t9["error"])

print("[F] 阈值参数/env/写错")
check("参数阈值压默认（min 13 不再激增）",
      DL.denial_trend(queue_root=q1, env={},
                      min_recent=13)["status"] == "not_triggered")
check("env 阈值生效且来源明说",
      DL.denial_trend(
          queue_root=q1,
          env={DL.TREND_FACTOR_ENV: "20"})["status"]
      == "not_triggered"
      and DL.denial_trend(
          queue_root=q1,
          env={DL.TREND_FACTOR_ENV: "20"})["thresholds"]
      ["factor_source"] == "env")
bad = DL.denial_trend(queue_root=q1,
                      env={DL.TREND_MIN_RECENT_ENV: "abc"})
check("env 写错 config_error 不回默认冒充",
      bad["status"] == "config_error" and bad["triggered"] is None
      and bad["thresholds"]["min_recent"] is None and bad["errors"])
check("参数非法/burst<min 同样 config_error",
      DL.denial_trend(queue_root=q1, env={},
                      factor=1)["status"] == "config_error"
      and DL.denial_trend(queue_root=q1, env={}, min_recent=30,
                          burst=20)["status"] == "config_error")
check("参数给定时坏 env 不毒化",
      DL.denial_trend(queue_root=q1,
                      env={DL.TREND_MIN_RECENT_ENV: "abc"},
                      min_recent=10)["status"] == "triggered")

print("[G] summary/doctor/控制台同账")
summ = DL.denial_summary(queue_root=q1, env={})
check("denial_summary 同账带 trend",
      summ["trend"]["status"] == "triggered"
      and summ["trend"]["triggered_categories"]
      == ["undeclared_edge"])
env_q = {"AGENT_STACK_QUEUE": str(q1), "HOME": str(tmp)}
led = SD.ledger_states(env_q)
row = [r for r in led["ledgers"] if r["name"] == "denial"][0]
check("doctor denial 行带 trend",
      row["trend"]["status"] == "triggered")
snap = SD.snapshot(env=env_q)
codes = [w["code"] for w in snap["warnings"]]
check("doctor 激增进 warnings 抬 level",
      "denial_category_surge:undeclared_edge" in codes
      and snap["level"] in ("warn", "error"), str(codes))
check("doctor render 明说趋势",
      "拒绝趋势 triggered" in SD.render_text(snap))
snap_bad = SD.snapshot(env={**env_q, DL.TREND_FACTOR_ENV: "x"})
check("doctor 阈值写错进 warnings",
      "denial_trend_config_error"
      in [w["code"] for w in snap_bad["warnings"]])
store = TopicStore(tmp / "topics")
face = SV.handoff_ledger(store, env=env_q)
dl_face = face["comm"]["denial_ledger"]
check("控制台同账且队列路径不进投影",
      dl_face["trend"]["status"] == "triggered"
      and "path" not in dl_face
      and str(q1) not in json.dumps(face, ensure_ascii=False))

print("[H] dashboard Node 渲染")
node = shutil.which("node")
if not node:
    print("  - node 不可用，明说跳过渲染段")
else:
    start = html.index("// ── Swarm 面（第二十六批")
    end = html.index("let REFRESH_INFLIGHT", start)
    segment = html[start:end]
    harness = r"""
const els = {};
function mkEl() { return { innerHTML: "", textContent: "", value: "",
  dataset: {}, style: {}, classList: { toggle() {}, add() {}, remove() {} },
  querySelectorAll: () => [], querySelector: () => null }; }
global.document = { querySelector: (s) => els[s] || (els[s] = mkEl()),
  querySelectorAll: () => [] };
const $ = (s) => document.querySelector(s);
const $$ = () => [];
const esc = (v) => String(v ?? "").replace(/&/g, "&amp;")
  .replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const state = { lang: "zh", topics: [], swarmTopic: "", swarm: null,
  swarmAt: 0, tab: "swarm" };
const tr = (zh, en) => state.lang === "en" ? en : zh;
const when = (t) => t || "";
let apiImpl = async () => null;
const api = (p) => apiImpl(p);
const loadTopics = async () => {};
"""
    script = harness + segment + r"""
const fixture = JSON.parse(process.argv[2]);
const out = swHandoff(fixture);
const base = {count: 1, bad_rows: 0, segments: 1, exists: true,
  by_category: {}, directions: {}, recent: []};
const missing = swDenialLedger({...base});
const unknown = swDenialLedger({...base, trend: {status: "unknown",
  triggered: null, baseline_complete: false}});
const calm = swDenialLedger({...base, trend: {status: "not_triggered",
  triggered: false, anchor_at: "2026-12-24 12:00:00",
  categories: {other: {recent: 2}}}});
state.lang = "en";
const en = swHandoff(fixture);
console.log(JSON.stringify({out, missing, unknown, calm, en}));
"""
    js = tmp / "render.js"
    js.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(js), json.dumps(face)],
                          capture_output=True, text=True, timeout=60)
    check("node 渲染不抛", proc.returncode == 0, proc.stderr[-400:])
    if proc.returncode == 0:
        r = json.loads(proc.stdout)
        check("渲染激增分类/近窗/基线",
              "拒绝激增" in r["out"] and "undeclared_edge" in r["out"]
              and "近 60 分钟 12 次" in r["out"])
        check("缺失/未知不写未激增、未激增明说",
              "激增未知" in r["missing"]
              and "不是未激增" in r["unknown"]
              and "未激增" in r["calm"])
        check("英文渲染", "denial surge" in r["en"])

for _k, _v in _saved.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
