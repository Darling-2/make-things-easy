#!/usr/bin/env python3
"""控制台指标导出 —— /api/metrics 说的是 Prometheus 方言，不是私有 JSON。

为什么值得钉：Grafana / Uptime-Kuma 只认这种文本格式；格式错了采集器
静默丢弃（Prometheus 对坏行只报警不打断），指标"看起来在接、其实在漏"。
这个文件钉：
  [A] 输出是合法 Prometheus 文本：metric 行带值，TYPE 与指标名配对
  [B] 版本一致性：console._VERSION == pyproject.toml 的 version
      ——"一个系统一个版本"的口径落进代码，两处各写各的迟早说谎
  [C] 阶段分布来自账本：fixture 造的 topic 数得出来，不编 0
  [D] 待人工数来自 needs-human.jsonl
  [E] 备份新鲜度来自 backups/auto 最新目录
全程临时目录，不启 HTTP、不调模型、不碰真 ~/life。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


tmp = tempfile.mkdtemp(prefix="metrics-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(tmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(tmp) / "life")
(Path(tmp) / "life").mkdir(parents=True, exist_ok=True)
(Path(tmp) / "topics").mkdir(parents=True, exist_ok=True)

try:
    from agent_stack.apps import console as C
    from agent_stack.contracts import TopicPhase
    from agent_stack.store.topic import TopicStore, tag_for

    # ── fixture：1 个 running + 1 个 received，1 条待人工，1 份新备份 ──
    st = TopicStore(Path(tmp) / "topics")
    st.create("m-a", "跑起来", tag_for("human", submitted_by="t"))
    st.create("m-b", "另一个", tag_for("human", submitted_by="t"))
    st.set_phase("m-a", TopicPhase.RUNNING.value, rounds={"running": 1})
    life = Path(tmp) / "life"
    (life / "needs-human.jsonl").write_text('{"why":"t"}\n', encoding="utf-8")
    bk = Path(tmp) / "backups" / "auto" / "20261107-080000"
    bk.mkdir(parents=True, exist_ok=True)

    m = C.metrics()
    lines = m.splitlines()

    # [A] 合法 Prometheus 文本：每个非注释行是 name{labels} value；
    #     出现过的指标名必须有自己的 # TYPE 行（没有 TYPE 的指标在
    #     Grafana 里类型是猜的，counter 会被算成速率假数据）。
    metric_rows = [ln for ln in lines if ln and not ln.startswith("#")]
    bad_rows = [ln for ln in metric_rows
                if not re.match(r"^[a-z][a-z0-9_]*(\{[^}]*\})? [0-9.\-eE]+$", ln)]
    check("[A] 指标行都是 name{labels} value 形状", not bad_rows,
          str(bad_rows[:3]))
    typed = {ln.split()[2] for ln in lines if ln.startswith("# TYPE ")}
    named = {ln.split("{")[0].split(" ")[0] for ln in metric_rows}
    check("[A] 每个指标都有 # TYPE", named <= typed, str(named - typed))

    # [B] 版本一致性：pyproject ↔ console._VERSION ↔ 导出行三处同一句话
    proj = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    ver = re.search(r'^version = "([^"]+)"', proj, re.M)
    check("[B] pyproject 有 version", ver is not None)
    if ver:
        check("[B] console._VERSION == pyproject version",
              C._VERSION == ver.group(1), f"{C._VERSION} != {ver.group(1)}")
        check("[B] 导出行带同一版本",
              f'agent_stack_build_info{{version="{C._VERSION}"}} 1' in m)

    # [C] 阶段分布来自账本（TopicPhase 的值是小写）
    check("[C] running 计到 1", 'agent_stack_topics{phase="running"} 1' in m)
    check("[C] received 计到 1", 'agent_stack_topics{phase="received"} 1' in m)

    # [D] 待人工来自 needs-human.jsonl
    check("[D] 待人工计到 1", "agent_stack_needs_human 1" in m)

    # [E] 备份新鲜度来自 fixture 目录（刚建 → <1h）
    row = [ln for ln in metric_rows if ln.startswith("agent_stack_backup_age_hours")]
    check("[E] 备份年龄有输出", bool(row), str(row[:1]))
    val = None
    if row:
        val = float(row[0].rsplit(" ", 1)[1])
        check("[E] 年龄接近 0（fixture 是刚建的）", 0 <= val < 1, str(val))

    # [F] 环境隔离：metrics 读的是 AGENT_STACK_HOME，不是真 home——
    #     真 home 的 backups/auto 有几十份备份，若泄漏进来年龄会 >1h
    check("[F] 未泄漏真 home 的备份目录（年龄 <1h）",
          val is not None and 0 <= val < 1, str(val))

    # [G] 跨进程聚合：事件文件里其它进程的 counter 记录进 metrics，
    # dashboard 不再只读自己进程的空计数器
    from agent_stack.ports import obslog as OBS
    events = life / "events.jsonl"
    foreign = {"ts": "2026-12-22T00:00:00+00:00",
               "ts_utc": "2026-12-22T00:00:00+00:00", "pid": 999999,
               "level": "INFO", "logger": "agent_stack.obslog",
               "event": "obslog.counter",
               "fields": {"name": "agent_stack_intake_accepted_total",
                          "labels": {"origin": "human"}, "value": 3}}
    events.write_text(json.dumps(foreign) + "\n", encoding="utf-8")
    OBS.reset_for_tests()
    check("[G] 其它进程 counter 聚合进 snapshot",
          'agent_stack_intake_accepted_total{origin="human"} 3'
          in OBS.snapshot(), OBS.snapshot())
    check("[G] 其它进程 counter 聚合进 /api/metrics",
          'agent_stack_intake_accepted_total{origin="human"} 3'
          in C.metrics())

    # [H] 关键事件默认 WARNING 下也落事件文件（信封带 ts_utc/pid）
    for k in (OBS.ENV_LEVEL, OBS.ENV_FILE, OBS.ENV_EVENT_FILE):
        os.environ.pop(k, None)
    OBS.reset_for_tests()
    OBS.log_event(OBS.get_logger("agent_stack.flow.intake"),
                  "intake.accepted", topic="m-a", origin="human")
    rows = [json.loads(ln) for ln in
            events.read_text(encoding="utf-8").splitlines() if ln.strip()]
    key_rows = [r for r in rows if r["event"] == "intake.accepted"]
    check("[H] intake.accepted 默认级别下落事件文件", len(key_rows) == 1,
          str(rows))
    if key_rows:
        check("[H] 信封带 ts_utc 与 pid",
              bool(key_rows[0].get("ts_utc"))
              and key_rows[0].get("pid") == os.getpid())
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{'全部通过' if not _bad else 'FAIL'}：{_ok} 过 / {len(_bad)} 挂")
sys.exit(1 if _bad else 0)
