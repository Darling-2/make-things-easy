#!/usr/bin/env python3
"""health.py — 长期健康档案：只记录，不动作

为什么要单独一个
----------------
之前有三套东西在"看系统"：
- cron `self-monitor.sh`（15 分钟）→ 会重启 gateway
- cron `health-check.sh`（30 分钟）→ 只写日志，还会 drop_caches（有害）
- `self_healing`（10 分钟）→ 也会重启 gateway

两个组件都能重启同一个服务，而且没有一个能回答"过去七天到底稳不稳"。

职责重新划分：
    self-monitor.sh   看门狗 —— 只负责 gateway 存活（cron 独立于 user 服务，最抗挂）
    self_healing      恢复器 —— 资源与任务卫生（磁盘/内存/卡死进程/任务停滞）
    health.py         档案员 —— 只采样、只记录，**绝不动作**
    dashboard         展示

只记录不动作，是刻意的：一个既采样又修复的组件，出问题时你分不清
是"它修坏了"还是"本来坏了"。

用法
----
    health.py --sample        采一次样，追加到历史（cron 每 10 分钟）
    health.py --digest 7      最近 7 天的汇总
    health.py --json          机器可读
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import process as PPROC  # 跨平台负载读数
from agent_stack.runtime.paths import home as _paths_home  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import msgtypes as MSGTYPES  # noqa: E402  消息类型口径

import priv as PRIV  # noqa: E402  特权动作唯一通路（docker 组已摘）

# docker stats 的输出单位 → MB。docker 用 1024 进制（MiB/GiB），
# 但也有镜像会打 "MB"，两种都按 1024 算，误差在判断阈值面前可以忽略。
_TO_MB = {
    "B": 1 / 1048576, "KB": 1 / 1024, "KIB": 1 / 1024,
    "MB": 1.0, "MIB": 1.0,
    "GB": 1024.0, "GIB": 1024.0,
    "TB": 1048576.0, "TIB": 1048576.0,
}

HOME = _paths_home()
HIST = HOME / ".hermes" / "state" / "health.jsonl"
MAX_BYTES = 2 * 1024 * 1024      # 超过就轮转一份，避免无限增长

SERVICES = ["hermes-gateway", "hermes-dashboard", "agent-dashboard",
            "agent-bridge.path", "bot-desktop", "bot-novnc"]


def _sh(cmd: list[str], timeout: int = 10) -> str:
    """通用只读执行口（docker stats 等非服务查询）。

    服务状态不再走这里（S3b）：统一用 agent_stack.ops.services，
    并由 services 内部处理 user bus 环境与跨平台差异。
    """
    try:
        r = PEXEC.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception:  # noqa: BLE001  # noqa: swallow（健康探针命令跑不起来返回空串，对应指标按缺失显示）
        return ""


def _mem_sample() -> tuple[int, int, int]:
    total = avail = 0
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if reading.known:
            total = int(reading.total_mb or 0)
            avail = int(reading)
    except Exception:  # noqa: BLE001  # noqa: swallow（遥测读不出 → 下面按 0 显示：这一格分不出"缺数"和"真没内存"）
        pass
    swap_used = 0
    try:
        swap_total = swap_free = 0
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("SwapTotal:"):
                swap_total = int(line.split()[1]) // 1024
            elif line.startswith("SwapFree:"):
                swap_free = int(line.split()[1]) // 1024
        swap_used = max(0, swap_total - swap_free)
    except Exception:  # noqa: BLE001  # noqa: swallow（非 Linux 没有 /proc/meminfo：swap 格留 0）
        swap_used = 0
    return total, avail, swap_used


def _service_fields() -> dict:
    """逐单元经统一服务层取态（S3b）。

    - 确认掉线（inactive/failed/deactivating 等已知非 active 态）进
      services_down；
    - unknown（后端/总线不可达、输出无法识别）单独计数，**不冒充掉线**；
    - not-installed（本机确实没装该单元）单列，不算需要重启的掉线；
    - 全部 unknown，或"全部已知掉线且无失败单元"时标 collector_suspect，
      沿用旧启发式，避免 digest/自愈被采集失败带偏。
    """
    try:
        from agent_stack.ops import services
        from agent_stack.ops.loopd import service_state_text, _service_base
    except Exception:  # noqa: BLE001  # noqa: swallow（服务层缺失：整批 unknown）
        return {
            "services_down": [], "services_down_n": 0,
            "services_unknown": list(SERVICES),
            "services_unknown_n": len(SERVICES),
            "services_not_installed": [],
            "services_not_installed_n": 0,
            "collector_suspect": True,
            "services_state": {n: "unknown" for n in SERVICES},
        }

    # failed 单元在非运行态不回填 substate，需用 failed_units 成员判定补。
    failed_bases: set[str] = set()
    try:
        if services.has_bus():
            failed_bases = {_service_base(u)
                            for u in (services.failed_units() or [])}
    except Exception:  # noqa: BLE001  # noqa: swallow（问不到失败列表就不补）
        failed_bases = set()

    states: dict[str, str] = {}
    for n in SERVICES:
        try:
            st = services.status(n)
            states[n] = service_state_text(
                st, failed=_service_base(n) in failed_bases)
        except Exception:  # noqa: BLE001  # noqa: swallow（单单元异常=unknown）
            states[n] = "unknown"

    # 与旧实现一致：除 active / unknown / 明确未安装外，都算"不在跑"。
    down = [n for n, s in states.items()
            if s not in ("active", "unknown", "not-installed")]
    unknown = [n for n, s in states.items() if s == "unknown"]
    not_installed = [n for n, s in states.items() if s == "not-installed"]
    n_down = len(down)
    collector_suspect = (
        len(unknown) == len(SERVICES)
        or (not unknown and n_down == len(SERVICES))
    )
    return {
        "services_down": down,
        "services_down_n": n_down,
        "services_unknown": unknown,
        "services_unknown_n": len(unknown),
        "services_not_installed": not_installed,
        "services_not_installed_n": len(not_installed),
        "services_state": states,
        # 所有服务都报掉线、但没有失败单元 —— 这只可能是采集失败（没有 user bus），
        # 不是真的全挂了。标记出来，避免 digest 和自愈被假数据带偏。
        "collector_suspect": collector_suspect,
    }


def _failed_units_n():
    """失败单元数；问不到（总线/后端不可用）返回 None，不写 0。"""
    try:
        from agent_stack.ops import services
        if not services.has_bus():
            return None
        return len(services.failed_units() or [])
    except Exception:  # noqa: BLE001  # noqa: swallow（服务层不可用或查询失败返回 None，失败单元数按未知显示而不是伪造 0）
        return None


def _containers_mem_mb() -> int:
    # 容器总内存
    #
    # 单位必须按真表换算。原来的写法是 `unit[-3:]` 再判断 `"GI" in unit`：
    # docker 对小容器输出 "512KiB"，unit 变成 "KIB"，`"GI" in "KIB"` 为假
    # → 512 KiB 被当成 512 **MB** 累加，虚高 1000 倍。
    # 这个数字直接喂给"内存压力"判断，而内存压力又决定自愈要不要动手，
    # 所以量纲错一次，行为就错一次。
    st = _sh(PRIV.docker(["docker", "stats"]), timeout=25)
    total_mb = 0.0
    for line in st.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        try:
            raw = parts[1].split("/")[0].strip()
            m = re.match(r"([0-9]*\.?[0-9]+)\s*([A-Za-z]*)", raw)
            if not m:
                continue
            num = float(m.group(1))
            unit = (m.group(2) or "B").upper()
            total_mb += num * _TO_MB.get(unit, 1.0)
        except Exception:  # noqa: BLE001  # noqa: swallow（某个条目格式不认识就跳过，容器内存合计少算这一个）
            continue
    return round(total_mb)


def _queue_sample() -> tuple[int, int]:
    # 队列与 agent
    #
    # 只算"可执行的积压"。message_queue 里有 response 类型的消息——它们本来就
    # 不触发执行，会永远停在 pending。按全部 pending 算的话，积压数会一直是 6，
    # 看起来像队列堵了，实际什么也没堵。
    q = HOME / ".hermes" / "autonomous" / "message_queue"
    # 口径统一到 msgtypes：原来这里写 {request, broadcast, task}，
    # 把真实的 task_assignment 排除在外 → 积压恒为 0，队列永远"健康"。
    TRIGGERING = MSGTYPES.TRIGGERING
    pending = 0
    inert = 0
    if q.is_dir():
        for f in q.glob("*/*.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001  # noqa: swallow（队列文件读不出就跳过（多半是正在写的半截文件），pending 少计这一条）
                continue
            st = d.get("state") or ("succeeded" if d.get("read") else "pending")
            if st != "pending":
                continue
            if (d.get("type") or "") in TRIGGERING:
                pending += 1
            else:
                inert += 1
    return pending, inert


def _agent_procs() -> int | None:
    try:
        procs = PEXEC.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=10)
        return sum(1 for l in (procs.stdout or "").splitlines()
                   if "hermes" in l and " -z " in l)
    except Exception:  # noqa: BLE001  # noqa: swallow（hermes进程数探不到返回None，健康报告不把未知写成0）
        return None


def _dashboard_ms() -> int | None:
    # 看板响应（证明服务真的能用，不只是 active）
    t0 = time.time()
    try:
        with urllib.request.urlopen("http://127.0.0.1:9200/api/state", timeout=5) as r:
            r.read(64)
        return int((time.time() - t0) * 1000)
    except Exception:  # noqa: BLE001  # noqa: swallow（看板响应探不到返回None，健康报告把延迟记为未知）
        return None


def sample() -> dict:
    s: dict = {"ts": datetime.now().isoformat(timespec="seconds")}
    total, avail, swap_used = _mem_sample()
    s["mem_total_mb"] = total
    s["mem_avail_mb"] = avail
    s["mem_used_pct"] = round((total - avail) / total * 100, 1) if total else 0
    s["swap_used_mb"] = swap_used

    try:
        du = shutil.disk_usage("/")
        s["disk_used_pct"] = round(du.used / du.total * 100, 1)
    except Exception:  # noqa: BLE001  # noqa: swallow（磁盘用量探不到记None，健康报告该项留空不编数）
        s["disk_used_pct"] = None
    try:
        s["temp_c"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except Exception:  # noqa: BLE001  # noqa: swallow（热区温度探不到记None，健康报告温度项留空）
        s["temp_c"] = None
    la = PPROC.loadavg()
    s["load1"] = round(la[0], 2) if la else None

    s.update(_service_fields())
    s["failed_units_n"] = _failed_units_n()
    s["containers_mem_mb"] = _containers_mem_mb()
    s["queue_pending"], s["queue_inert"] = _queue_sample()
    s["agent_procs"] = _agent_procs()
    s["dashboard_ms"] = _dashboard_ms()
    return s


def rotate() -> None:
    try:
        if HIST.exists() and HIST.stat().st_size > MAX_BYTES:
            HIST.replace(HIST.with_suffix(".jsonl.1"))
    except Exception:  # noqa: BLE001  # noqa: swallow（轮转失败就不轮转：历史文件继续长，下一轮再试，不影响本次采集）
        pass


def append(s: dict) -> None:
    HIST.parent.mkdir(parents=True, exist_ok=True)
    with HIST.open("a", encoding="utf-8") as f:
        f.write(json.dumps(s, ensure_ascii=False) + "\n")


def history(days: int = 7) -> list[dict]:
    out = []
    cutoff = datetime.now() - timedelta(days=days)
    for p in (HIST, HIST.with_suffix(".jsonl.1")):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(line)
                if datetime.fromisoformat(d["ts"]) >= cutoff:
                    out.append(d)
            except Exception:  # noqa: BLE001  # noqa: swallow（坏行/坏时间戳跳过，其余样本照样取出来）
                continue
    out.sort(key=lambda d: d.get("ts", ""))
    return out


def digest(days: int = 7) -> dict:
    rows = history(days)
    if not rows:
        return {"samples": 0, "days": days}

    def col(k):
        return [r[k] for r in rows if r.get(k) is not None]

    def stat(vals):
        if not vals:
            return {}
        vals = sorted(vals)
        return {"min": vals[0], "p50": vals[len(vals) // 2], "max": vals[-1]}

    gaps = []
    for a, b in zip(rows, rows[1:]):
        try:
            d = (datetime.fromisoformat(b["ts"]) - datetime.fromisoformat(a["ts"])).total_seconds()
            if d > 1800:          # 超过 30 分钟没采样 = 采集中断
                gaps.append(b["ts"])
        except Exception:  # noqa: BLE001  # noqa: swallow（这一对时间戳算不出就差分出这一对，中断检测看能算的那些）
            continue

    # 只统计可信的掉线：全挂但没失败单元 = 采集失败（没有 user bus），
    # 不是真事故。老样本没有 collector_suspect 字段，按 services_down_n 判。
    def _real_down(r: dict) -> bool:
        n = r.get("services_down_n") or 0
        if n <= 0:
            return False
        if r.get("collector_suspect"):
            return False
        if n >= len(SERVICES) and not (r.get("failed_units_n") or 0):
            return False
        return True

    down_events = sum(1 for r in rows if _real_down(r))
    suspect = sum(1 for r in rows if (r.get("services_down_n") or 0) > 0 and not _real_down(r))
    return {
        "samples": len(rows),
        "days": days,
        "from": rows[0]["ts"],
        "to": rows[-1]["ts"],
        "mem_used_pct": stat(col("mem_used_pct")),
        "swap_used_mb": stat(col("swap_used_mb")),
        "disk_used_pct": stat(col("disk_used_pct")),
        "temp_c": stat(col("temp_c")),
        "load1": stat(col("load1")),
        "dashboard_ms": stat(col("dashboard_ms")),
        "samples_with_service_down": down_events,
        "samples_collector_suspect": suspect,
        "sampling_gaps": len(gaps),
        "gap_at": gaps[:3],
        "swap_growth_mb": (rows[-1].get("swap_used_mb", 0) - rows[0].get("swap_used_mb", 0))
        if len(rows) > 1 else 0,
    }


def render(d: dict) -> str:
    if not d.get("samples"):
        return f"还没有健康采样（最近 {d.get('days')} 天）。先跑 health.py --sample"
    L = [f"健康档案（最近 {d['days']} 天，{d['samples']} 个采样）", "─" * 52,
         f"  区间      {d['from']} → {d['to']}"]

    def line(label, st, unit=""):
        if not st:
            return f"  {label:<10} —"
        return (f"  {label:<10} 最低 {st['min']}{unit}  "
                f"中位 {st['p50']}{unit}  最高 {st['max']}{unit}")

    L.append(line("内存占用", d["mem_used_pct"], "%"))
    L.append(line("swap 用量", d["swap_used_mb"], "MB"))
    L.append(line("磁盘占用", d["disk_used_pct"], "%"))
    L.append(line("温度", d["temp_c"], "°C"))
    L.append(line("负载", d["load1"]))
    L.append(line("看板延迟", d["dashboard_ms"], "ms"))
    L.append("")
    L.append(f"  服务掉线采样  {d['samples_with_service_down']} / {d['samples']}")
    L.append(f"  采集中断      {d['sampling_gaps']} 次"
             + (f"（最近 {d['gap_at'][0]}）" if d.get("gap_at") else ""))
    growth = d.get("swap_growth_mb", 0)
    flag = "⚠ 持续增长" if growth > 200 else "✓ 平稳"
    L.append(f"  swap 变化     {growth:+} MB  {flag}")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="长期健康档案（只记录不动作）")
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--digest", type=int, default=7, metavar="DAYS")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.sample:
        rotate()
        s = sample()
        append(s)
        if args.json:
            print(json.dumps(s, ensure_ascii=False))
        return 0

    d = digest(args.digest)
    print(json.dumps(d, ensure_ascii=False, indent=2) if args.json else render(d))
    return 0


if __name__ == "__main__":
    sys.exit(main())
