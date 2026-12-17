#!/usr/bin/env python3
"""每日摘要 —— dead-man switch 的拼装层。

为什么值得钉：这份摘要每天 08:30 发一条，用户靠"有没有收到"判断机器
死没死。render 拼错行、_gather 把"读不到"写成 0、或者真 home 的数据
泄漏进测试——任何一条都会让"沉默即事故"这个信号失真。这个文件钉：
  [A] render 纯函数：正常 dict → 各段齐全，一行不落
  [B] down 服务点名到单元名；down=None 说"读不到"，不编 0
  [C] 备份缺失 → "一份都没有"；age>30h → ⚠ 标记
  [D] _gather+render 全链路在临时目录里跑通（AGENT_STACK_HOME /
      AGENT_STACK_OFFSITE_LOG 隔离，不碰真 ~/backups 和 ~/.hermes）
全程不发送、不调模型、不碰真 Telegram。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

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


tmp = tempfile.mkdtemp(prefix="digest-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_OFFSITE_LOG"] = str(Path(tmp) / "offsite.log")
os.environ["AGENT_STACK_TOPICS"] = str(Path(tmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(tmp) / "life")
(Path(tmp) / "life").mkdir(parents=True, exist_ok=True)
(Path(tmp) / "topics").mkdir(parents=True, exist_ok=True)

try:
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT / "scripts"))
    import daily_digest as D

    # [A] 正常 dict → 各段齐全
    good = {
        "at": "11-07 08:30",
        "down": [], "up_n": 5, "total_n": 5,
        "phases": {"running": 1, "closed": 12, "failed": 1},
        "needs_human": 0,
        "mem_avail_gb": 1.2, "disk_free_gb": 398, "load1": "1.25",
        "backup": {"name": "20261107-145040", "age_h": 17.8},
        "offsite": "2026-11-07 02:30 备份完成",
    }
    txt = D.render(good)
    for frag in ("agent-stack 日报 11-07 08:30", "5/5 在岗",
                 "running 1", "累计交付 12", "待人工：0", "内存可用 1.2G",
                 "磁盘剩 398G", "17.8h 前", "异地"):
        check(f"[A] 含「{frag}」", frag in txt, txt[:200])

    # [B] down 点名；读不到说读不到
    b = dict(good, down=["agent-flow"])
    check("[B] down 点名", "⚠ 不在岗 agent-flow" in D.render(b))
    c = dict(good, down=None, _svc_why="读不到（OSError）")
    check("[B] down=None 说读不到", "服务：读不到" in D.render(c))
    check("[B] 读不到不编 '0/5'", "0/5" not in D.render(c))

    # [C] 备份三态：无 / 新鲜 / 过期
    none = dict(good, backup={"name": None, "age_h": None})
    check("[C] 无备份警告", "一份都没有" in D.render(none))
    old = dict(good, backup={"name": "20261101-000000", "age_h": 140.0})
    check("[C] 过期备份 ⚠", "⚠ 本地 140.0h 前" in D.render(old))
    check("[C] 新鲜备份 ✓", "✓ 本地 17.8h 前" in txt)

    # [D] 全链路（_gather 真跑）：临时 home 里造 topic + 备份目录
    from agent_stack.contracts import TopicPhase
    from agent_stack.store.topic import TopicStore, tag_for
    st = TopicStore(Path(tmp) / "topics")
    st.create("d-demo", "跑一遍", tag_for("human", submitted_by="t"))
    st.set_phase("d-demo", TopicPhase.RUNNING.value, rounds={"running": 1})
    (Path(tmp) / "backups" / "auto" / "20261107-080000").mkdir(parents=True)
    d = D._gather()
    out = D.render(d)
    check("[D] 全链路产出非空文本", len(out) > 50, out[:120])
    check("[D] fixture 的 running 计进去", "running 1" in out, out[:200])
    check("[D] fixture 的备份认出来", "0.0h 前" in out or "20261107-080000" in out,
          out[:300])
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{'全部通过' if not _bad else 'FAIL'}：{_ok} 过 / {len(_bad)} 挂")
sys.exit(1 if _bad else 0)
