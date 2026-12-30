#!/usr/bin/env python3
"""daily_digest.py — 每日状态摘要（死人开关）。

为什么要"摘要"而不是再加一种"告警"
--------------------------------
self-monitor 的设计是"健康即静默"：不吵人。但这留下一个盲区——
**沉默区分不了"一切正常"和"这台机器已经死了"**。断网、断电、SD 卡挂掉
之后，系统不会替你喊人：所有告警都和死者共命运。解法是把方向反过来：
每天固定时刻主动发一条摘要（服务/任务/设备/备份），于是

    收到 = 至少今天早上机器还活着
    没收到 = 最高级别的告警，不需要任何新代码

这是 healthchecks.io 的 dead-man switch 模式，用已有的 Telegram 通道承载。

纪律
----
  1. 摘要是增益不是主流程：发送失败只打日志、退出码永远 0——cron 不必
     为它报错；它没发出去这个事实本身已经是事故，不需要二次告警。
  2. 每个数据源各自容错：读不到写"读不到"，不编 0（同控制台三条纪律）。
  3. 去重窗口 20h（notify --dedupe-h）：手动重跑不会轰炸。
  4. 期待在岗的服务清单从 ops/engine 取引擎名，**不在这里写死单元名**——
     写死的下场是"换了引擎名字，日报天天报假事故"（units() 同款教训）。

用法
----
    daily_digest.py            # 拼摘要并发送（systemd agent-daily-digest.timer 每日 08:30）
    daily_digest.py --print    # 只打印不发送（调试）
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))   # notify.py 同目录

from agent_stack.apps import console as CONSOLE      # noqa: E402
import notify                                        # noqa: E402

#: 测试隔离口径：AGENT_STACK_HOME 挪走"本地备份"落点，AGENT_STACK_OFFSITE_LOG
#: 挪走异地日志（真路径在 ~/.hermes 下，测试环境没有也不该有）。
HOME = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
OFFSITE_LOG = Path(os.environ.get(
    "AGENT_STACK_OFFSITE_LOG") or (Path.home() / ".hermes" / "memory"
                                   / "daily" / "offsite-backup.log"))


def _expected_units() -> list[str]:
    """这套系统**必须活着**的单元。引擎名从 ops/engine 取唯一事实源。"""
    names = ["agent-autonomy", "agent-supervisor", "agent-system-manager", "agent-dashboard",
             "hermes-gateway"]
    try:
        from agent_stack.ops import engine as EN
        names.insert(0, EN.ENGINE_UNITS["flow"].removesuffix(".service"))
    except Exception:  # noqa: swallow（engine 读不到就少一个期待项，其余照报）
        pass
    return names


def _gather_services(d: dict) -> None:
    # ① 服务（来源：systemctl --user，同控制台）
    try:
        res = CONSOLE.units(refresh=True)
        if not res.get("available"):
            raise RuntimeError("systemd 不可用")
        items = res.get("items") or []
        expected = _expected_units()
        up = {u["unit"].removesuffix(".service"): u["active"] == "active"
              for u in items}
        d["down"] = [n for n in expected if not up.get(n, False)]
        d["up_n"] = len(expected) - len(d["down"])
        # 分母是"期待在岗数"，不是 systemd 里全部单元——桌面服务不算在逃
        d["total_n"] = len(expected)
    except Exception as exc:  # noqa: swallow（systemd 问不到：写说明不编数）
        d["down"] = None
        d["_svc_why"] = f"（{type(exc).__name__}）"


def _gather_topics(d: dict) -> None:
    # ② 任务（来源：topics 账本）
    try:
        counts: dict[str, int] = {}
        for t in CONSOLE.topics():
            p = str(t.get("phase") or "?")
            counts[p] = counts.get(p, 0) + 1
        d["phases"] = counts
    except Exception as exc:  # noqa: swallow（账本读不到：同上）
        d["phases"] = None
        d["_topic_why"] = f"（{type(exc).__name__}）"
    try:
        d["needs_human"] = CONSOLE._needs_human(limit=1).get("count")
    except Exception as exc:  # noqa: swallow（待人工计数读不到记None并附异常类型，日报不报假的0）
        d["needs_human"] = None
        d["_nh_why"] = f"（{type(exc).__name__}）"
    from agent_stack.store.outbox import Outbox
    from agent_stack.store.topic import TopicStore
    store = TopicStore()
    d["outbox_pending"] = sum(1 for r in Outbox(store).list()
                              if r.get("state") == "awaiting_approval")
    d["quarantined"] = len(store.list(phase="quarantined"))


def _gather_device(d: dict) -> None:
    # ③ 设备（来源：平台资源遥测、shutil，同控制台 _device）
    try:
        dev = CONSOLE._device()
        if dev.get("mem_avail_mb") is not None:
            d["mem_avail_gb"] = dev["mem_avail_mb"] / 1024
        d["disk_free_gb"] = dev.get("disk_free_gb")
    except Exception as exc:  # noqa: swallow（设备读不到：同上）
        d["_dev_why"] = f"（{type(exc).__name__}）"
    try:
        from agent_stack.ports import process as PPROC
        la = PPROC.loadavg()
        if la:
            d["load1"] = f"{la[0]:.2f}"
    except Exception:  # noqa: BLE001  # noqa: swallow（无 loadavg 的平台/读不到：不编 0）
        pass


def _backup_age_h(path: Path) -> float:
    # 年龄从**目录名**解析（YYYYMMDD-HHMMSS 就是备份时刻）——
    # 目录 mtime 会被目录内任何文件的一瞬创建/删除重置（实测：
    # 对 state.db 跑一次只读 integrity_check 都会留下一瞬
    # journal，目录 mtime 变成「现在」，备份年龄变 0.0h——
    # 死人开关当场瞎掉）。
    import re as _re
    m = _re.match(r"(\d{8})-(\d{6})$", path.name)
    if m:
        from datetime import datetime as _dt
        bt = _dt.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        return (time.time() - bt.timestamp()) / 3600.0
    return (time.time() - path.stat().st_mtime) / 3600.0


def _gather_backup(d: dict) -> None:
    # ④ 备份新鲜度（来源：~/backups/auto/，同 backup.py 落点）
    try:
        base = HOME.joinpath("backups", "auto")
        subs = sorted((p for p in base.iterdir() if p.is_dir()),
                      reverse=True) if base.is_dir() else []
        if subs:
            age_h = _backup_age_h(subs[0])
            d["backup"] = {"name": subs[0].name, "age_h": round(age_h, 1)}
        else:
            d["backup"] = {"name": None, "age_h": None}
    except OSError as exc:  # noqa: swallow（备份目录读不到：同上）
        d["_bk_why"] = f"（{type(exc).__name__}）"


def _offsite_conclusion(text: str) -> str:
    # 摘要要的是**结论行**（Archive created / FATAL），tar 转发与
    # 脚本中间行（socket ignored / Backing up / Creating archive）
    # 整类剔除。找不到结论行就明说——拿絮叨行充数等于把"异地
    # 备份没跑完"这个最高级别信号藏起来（实测 2026-11-09 起日志
    # 只剩中间行：脚本没跑到结论）。
    rows = [x.strip() for x in text.splitlines()
            if x.strip() and "tar:" not in x
            and "Backing up" not in x and "Creating archive" not in x]
    concl = [x for x in rows
             if ("FATAL" in x or "created" in x or "失败" in x
                 or "成功" in x or "completed" in x)]
    return (concl[-1] if concl
            else "（日志无结论行——最近一次没跑到结论）")[-160:]


def _gather_offsite(d: dict) -> None:
    # ⑤ 异地备份最近一次结果（来源：offsite-backup.log 末行；它由 02:30 cron 写）
    try:
        if OFFSITE_LOG.is_file():
            d["offsite"] = _offsite_conclusion(
                OFFSITE_LOG.read_text(encoding="utf-8", errors="replace"))
        else:
            d["offsite"] = "无日志（脚本从未跑成或未配置）"
    except OSError as exc:  # noqa: swallow（异地备份日志读不到把异常类型写进日报该行，不假装已备份）
        d["offsite"] = f"读不到（{type(exc).__name__}）"


def _gather() -> dict:
    """每个数据源各自容错：失败写 None/说明，不让一个坑拖垮整份摘要。"""
    d: dict = {"at": datetime.now().strftime("%m-%d %H:%M"),
               "down": None, "up_n": 0, "total_n": 0,
               "phases": None, "needs_human": None,
               "mem_avail_gb": None, "disk_free_gb": None, "load1": None,
               "backup": None, "offsite": None}
    _gather_services(d)
    _gather_topics(d)
    _gather_device(d)
    _gather_backup(d)
    _gather_offsite(d)
    return d


#: 账本里的相位是小写（TopicPhase 值），这里只挑"值得出现在日报里"的。
_INTERESTING = ("running", "planning", "dispatched", "assembling", "merging",
                "final_review", "blocked", "stalled", "failed", "paused",
                "received", "discovering")


def _service_line(d: dict) -> str:
    """服务段：读不到 / 不在岗 / 在岗计数三态。"""
    if d.get("down") is None:
        return f"· 服务：读不到{d.get('_svc_why', '')}"
    if d["down"]:
        return f"· 服务：⚠ 不在岗 {', '.join(d['down'])}"
    if d.get("total_n", 0) > 0:
        return f"· 服务：{d.get('up_n', 0)}/{d.get('total_n', 0)} 在岗"
    return "· 服务：在岗"


def _topic_lines(d: dict) -> list[str]:
    """任务相位段、待人工行，以及存在 outbox 数据时的审查箱两行。"""
    lines: list[str] = []
    ph = d.get("phases")
    if ph is None:
        lines.append(f"· 任务：读不到{d.get('_topic_why', '')}")
    else:
        hot = {p: n for p, n in sorted(ph.items()) if p in _INTERESTING}
        closed = ph.get("closed", 0)
        frag = " ｜ ".join(f"{p.lower()} {n}" for p, n in hot.items())
        lines.append("· 任务：" + (frag or "无在跑") +
                     (f" ｜ 累计交付 {closed}" if closed else ""))
    nh = d.get("needs_human")
    lines.append("· 待人工：读不到" + d.get("_nh_why", "")
                 if nh is None else f"· 待人工：{nh}")
    if "outbox_pending" in d:
        lines.append(
            f"· 审查箱：outbox 待批 {d['outbox_pending']}；"
            f"隔离未交付 {d['quarantined']}")
        lines.append("  审查入口：agent-stack flow outbox / "
                     "flow topics --phase quarantined")
    return lines


def _device_line(d: dict) -> str:
    """设备段：读不到时给原因，否则拼内存/磁盘/load 的非空项。"""
    if d.get("_dev_why"):
        return f"· 设备：读不到{d['_dev_why']}"
    mem = d.get("mem_avail_gb")
    dsk = d.get("disk_free_gb")
    ld = d.get("load1")
    frag = " ｜ ".join(x for x in [
        f"内存可用 {mem:.1f}G" if mem is not None else "",
        f"磁盘剩 {dsk:.0f}G" if dsk is not None else "",
        f"load {ld}" if ld else "",
    ] if x)
    return "· 设备：" + (frag or "—")


def _backup_lines(d: dict) -> list[str]:
    """备份段（读不到/一份没有/本地年龄）与异地备份行。"""
    lines: list[str] = []
    bk = d.get("backup")
    if bk is None:
        lines.append(f"· 备份：读不到{d.get('_bk_why', '')}")
    elif bk.get("name") is None:
        lines.append("· 备份：⚠ 一份都没有（agent-stack backup）")
    else:
        mark = "⚠" if bk.get("age_h", 0) > 30 else "✓"
        lines.append(f"· 备份：{mark} 本地 {bk['age_h']}h 前（{bk['name']}）")
    if d.get("offsite"):
        lines.append(f"· 异地：{d['offsite']}")
    return lines


def render(d: dict) -> str:
    """dict → 摘要文本。纯函数，测试只打这里。"""
    L: list[str] = [f"agent-stack 日报 {d.get('at', '')}"]
    L.append(_service_line(d))
    L.extend(_topic_lines(d))
    L.append(_device_line(d))
    L.extend(_backup_lines(d))
    dash_url = os.environ.get("AGENT_STACK_DASHBOARD_URL",
                              "http://127.0.0.1:9200/console")
    L.append(f"· 控制台：{dash_url}")
    return "\n".join(L)


def main() -> int:
    if "--print" in sys.argv:
        print(render(_gather()))
        return 0
    text = render(_gather())
    day = datetime.now().strftime("%Y%m%d")
    sent = notify.send(text, event=f"digest:{day}", dedupe_h=20)
    print("已发送" if sent else "未发送（无通道/网络不通/20h 内已发过）——"
          "摘要没发出去本身就是信号")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
