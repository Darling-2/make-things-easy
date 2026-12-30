#!/usr/bin/env python3
"""supervisor.py — 常驻监督进程：**对事件反应，不做周期轮询**。

为什么要有它
------------
原来系统的"保命"靠五个 systemd timer：

    agent-recover.timer        每 10 分钟 fork 一个 python 检查服务
    agent-daily-review.timer   每天 09:00
    agent-model-refresh.timer  每周
    agent-model-sweep.timer    每周
    agent-maintenance.timer    每周

定时器的问题是**它不知道系统在干什么**：任务正跑着它也会 fork、用户在用额度时它也会调模型、
系统刚重启它也会按老日历再跑一遍。而且每次都是一次性的短命进程，**没有记忆**——
上一轮观察到的东西这一轮全丢。

这里的模型是：**一个活着的监督者**，只在这些事情发生时动：
  · 推进器（conductor 或 flow，看当前启用的是哪个）进程退出（pidfd，内核事件，不是轮询）
  · 网关进程退出（pidfd）
  · 有人往 `~/life/events/` 丢事件（inotify）
  · 配置文件被改（stat 比对 + 内容哈希，代价一次 stat）
  · 心跳停了（说明进程活着但卡死——这是 systemd 看不到的）
  · 磁盘快满了（会静默写坏状态，是长时间运行最常见的死法）

业务侧的周期任务（日报 / 模型重排 / 维护）**不在这里**，而是交给
`scripts/due.py` 由 conductor 在空闲时按"到期条件"决定——那才是
"系统自己判断该不该做"，而不是日历说了算。

设计边界（不做什么）
--------------------
- **不和 systemd 抢重启**：conductor 有 `Restart=on-failure`，进程级崩溃归 systemd。
  这里只管 systemd 看不见的（心跳卡死、网关、配置、磁盘）和 systemd 放弃后的兜底。
- **不重复实现恢复逻辑**：配置自愈/服务重启/网关探测已经在 `recover.py` 里，
  这里只在事件发生时调它，避免两套实现漂移。
- **所有动作限速**：同一类动作每小时最多 3 次，防止"重启风暴"比故障本身更糟。
"""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现
from agent_stack.ports import filelock as FILELOCK  # 跨平台文件锁
from agent_stack.ports import process as PPROC  # 跨平台判活/终止/磁盘
from agent_stack.ports import state as PSTATE  # 唯一状态实现
from agent_stack.ops import engine as EN  # 该看着哪个推进器（唯一事实源）
from agent_stack.ops import services  # 三平台用户服务控制面

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)
LIFE = HOME / "life"
EVENTS = LIFE / "events"
STATE = LIFE / "supervisor.json"
LOG = LIFE / "events" / "supervisor.jsonl"
HEARTBEAT = LIFE / "heartbeat.json"
LOCK = LIFE / "supervisor.lock"

#: 推进器单元**不在这里写死**：`agent-conductor`（v2）与 `agent-flow`（v3）
#: 二选一，判定唯一在 `agent_stack.ops.engine`。这里再钉一个常量，就等于
#: 让监督者在一个没人跟着更新的地方做"该看谁"的决定——切了引擎之后它会把
#: 刚被关掉的 v2 又拉起来，而这件事正好发生在切换的那一刻。
GATEWAY_UNIT = "hermes-gateway.service"
GATEWAY_PORT = 3001

# 心跳超过这么久没更新 = 卡死（不是崩溃）。
# 取 45 分钟：conductor 单件任务实测最长 ~40 分钟（3 轮返工 × 盲审重试），
# 设太短会把"正在干活"误判成"卡死"并杀掉——那比不杀更糟。
STUCK_S = int(os.environ.get("SUPERVISOR_STUCK_S", "2700"))
# 健康时多久醒一次（只做 stat/心跳检查，代价微秒级）；有事件时立刻醒。
IDLE_TICK = int(os.environ.get("SUPERVISOR_IDLE_TICK", "60"))
# 网关探测：健康时退避到 5 分钟一次；连续失败则缩短到 30 秒
PROBE_MIN = 30
PROBE_MAX = 300
DISK_FLOOR_MB = int(os.environ.get("SUPERVISOR_DISK_FLOOR_MB", "2048"))

# inotify 常量与封装的唯一出处：runtime/liveness.py（原两份逐字重复之一，
# 2026-11-15 收编）。liveness 的 watch() 比本地旧版多一层 OSError 防护与
# is_dir() 预检——收编后监督者自动获得这层健壮性。
from agent_stack.runtime.liveness import Inotify  # noqa: E402
from agent_stack.runtime.liveness import (  # noqa: E402
    IN_CLOSE_WRITE,
    IN_CREATE,
    IN_DELETE,
    IN_IGNORED,
    IN_MODIFY,
    IN_MOVED_TO,
)


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str, **fields) -> None:
    line = f"[{now()}] {msg}"
    print(line, flush=True)
    try:
        EVENTS.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now(), "msg": msg, **fields},
                               ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001  # noqa: swallow（日志写不下不能拖垮监督者）
        pass


def _a2a_push_hints_once(seen: set) -> list[dict]:
    """A2A push 轮询互斥提示巡检（第十九批，只留痕不改推进）。

    开关 AGENT_STACK_A2A_PUSH_HINTS 默认关：关时连账本都不读，
    返回空，巡检行为与接线前一致。开时读 push 账本，最新一条
    已 final 的 task 产提示；seen 按 event_id 去重，同一终态
    只提示一次（supervisor 重启后会再提示一次——留痕面可接受，
    不为它建持久状态）。提示只进日志/state，不取消任何
    a2a_delegate 轮询、不推进 unit：push 可能来自别的 client，
    互斥裁决归上层显式决定。
    """
    from agent_stack.gateways.external import a2a_push

    if not a2a_push.hints_enabled():
        return []
    fresh = []
    for hint in a2a_push.poll_exclusion_hints():
        key = hint["event_id"] or f"{hint['task_id']}:{hint['state']}"
        if key in seen:
            continue
        seen.add(key)
        fresh.append(hint)
    return fresh


def _save_state(d: dict) -> None:
    PSTATE.JsonState(STATE.parent).write(STATE.name, d)


def sh(cmd: list[str], timeout: int = 60) -> tuple[int, str]:
    """走 ExecPort（唯一执行实现）。"""
    r = PEXEC.run(cmd, timeout=timeout)
    return r.rc, r.all


# ── 动作限速：同类动作每小时最多 N 次 ───────────────────────────
def _panel_per_hour(legacy: int) -> int:
    """每小时最多几次同类自愈动作——**调用时**读面板。

    supervisor 是常驻进程，import 时固化会让网页端改了不生效。这道闸挡的是
    "重启→立刻崩→再重启"的崩溃循环，是保险丝不是模型额度；但"一小时几次"
    这个数该由人在运行时定，不该由编译期定死。
    """
    try:
        from agent_stack import limits as _L
        v = _L.overlay_restarts().get("per_hour")
        if v is not None:
            return max(1, int(v))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了照旧跑；面板真坏了 /api/limits 返回 ok:false，该看的是那里）
        pass
    return legacy


class Limiter:
    def __init__(self, per_hour: int = 3) -> None:
        self.per_hour = per_hour
        self.hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        t = time.time()
        hist = [x for x in self.hits.get(key, []) if t - x < 3600]
        if len(hist) >= _panel_per_hour(self.per_hour):
            self.hits[key] = hist
            return False
        hist.append(t)
        self.hits[key] = hist
        return True


# ── 进程监视（pidfd：内核在进程退出时把它标可读，零轮询）─────────
class ProcWatch:
    def __init__(self, unit: str) -> None:
        self.unit = unit
        self.pid = 0
        self.fd = -1

    def arm(self) -> int:
        self.disarm()
        pid, queried = services.pid_state(self.unit)
        self.pid = pid if queried and pid and pid > 0 else 0
        if self.pid <= 0:
            return -1
        try:
            self.fd = os.pidfd_open(self.pid)
        except OSError:
            self.fd = -1
        return self.fd

    def disarm(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:  # noqa: BLE001  # noqa: swallow（fd 已被别处关过：这里要的效果是「不再持有」，紧接着 self.fd=-1 照常执行）
                pass
        self.fd = -1


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    return PPROC.alive(pid)


def read_heartbeat() -> dict:
    try:
        d = json.loads(HEARTBEAT.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001  # noqa: swallow（没有心跳文件 = 从未跑过）
        return {}


def heartbeat_age() -> float:
    d = read_heartbeat()
    if not d:
        return float("inf")
    # 单调钟优先：墙钟跳变（NTP 校时/手动改时）时 ts 差会误报
    # "心跳停了几小时"或负龄永不判死；mono 同机跨进程可比。
    mono = d.get("mono")
    if isinstance(mono, (int, float)) and mono > 0:
        age = time.monotonic() - float(mono)
        if age >= 0:
            return age
    try:
        return time.time() - float(d.get("ts") or 0)
    except (TypeError, ValueError):  # noqa: swallow（ts 坏了按没心跳处理）
        return float("inf")


#: 这些 stage 是"主动不接活"，progress 不动是预期行为，不判卡死。
_PROGRESS_EXEMPT_STAGES = frozenset({"halted", "stopping"})


def heartbeat_verdict(hb: dict, *, now_mono: float, now_wall: float,
                      stuck_s: float, watch: dict) -> dict:
    """判推进器是否卡死。纯函数（watch 是跨拍观察状态，由调用方持有）。

    三条判据，任一成立即 stuck：
    1. 心跳本身停了（mono 龄 > stuck_s）：后台线程/进程死了但 pid 还在；
    2. progress 停滞 > stuck_s：心跳新鲜但主循环没进展（死锁）——
       旧判据看不见这一类，后台线程会一直替死锁的主循环报平安；
    3. 旧格式心跳（无 progress）：降级旧判据（只看心跳龄），
       verdict 里 `legacy=True` 明示，不假装有进度证据。

    progress 停滞时长优先用心跳里的 `progress_mono`（单调钟，
    supervisor 重启也不丢）；它不可用（缺失/比 now 还大=重启过/
    异机文件）时退到 watch 观察：同 (pid, boot_id, progress)
    连续观察的时长。stage=halted/stopping 豁免 progress 判据。
    """
    out = {"stuck": False, "reason": "", "legacy": False,
           "progress": None, "stall_s": None, "beat_age_s": None,
           "stage": str(hb.get("stage") or "")}
    if not hb:
        out["legacy"] = True
        out["reason"] = "no-heartbeat"
        return out
    mono = hb.get("mono")
    # 单调钟是开机秒数：刚开机时 mono 可以接近 0，>0 守卫会把合法的
    # 早期心跳当坏数据；负数才是坏数据（或异机/重启前的残留文件）。
    if isinstance(mono, (int, float)) and 0 <= float(mono) <= now_mono:
        beat_age = now_mono - float(mono)
    else:
        try:
            beat_age = now_wall - float(hb.get("ts") or 0)
        except (TypeError, ValueError):
            beat_age = float("inf")
    out["beat_age_s"] = round(beat_age, 1) if beat_age != float("inf") else None
    if beat_age > stuck_s:
        out.update(stuck=True, reason="heartbeat-stopped")
        return out
    progress = hb.get("progress")
    if not isinstance(progress, (int, float)):
        out["legacy"] = True
        out["reason"] = "legacy-heartbeat"
        return out
    out["progress"] = int(progress)
    if out["stage"] in _PROGRESS_EXEMPT_STAGES:
        watch.clear()
        out["reason"] = f"stage-exempt:{out['stage']}"
        return out
    pmono = hb.get("progress_mono")
    if isinstance(pmono, (int, float)) and 0 <= float(pmono) <= now_mono:
        stall = now_mono - float(pmono)
    else:
        key = (hb.get("pid"), hb.get("boot_id"), int(progress))
        if watch.get("key") != key:
            watch.clear()
            watch.update(key=key, since_mono=now_mono)
        stall = now_mono - float(watch.get("since_mono") or now_mono)
    out["stall_s"] = round(stall, 1)
    if stall > stuck_s:
        out.update(stuck=True, reason="progress-stalled")
    return out


def disk_free_mb() -> int:
    free = PPROC.disk_free_mb(HOME)
    return -1 if free is None else free


#: 磁盘低水位旗：supervisor 写、intake 磁盘闸与状态页读。低水位时
#: 新受理被 intake 按数据根可用空间拒绝（真闸在 intake），此旗是
#: 给自治/运维的显式信号——"暂停开新活"不能只活在 supervisor 日志里。
DISK_LOW_FLAG = LIFE / "DISK-LOW"


def _disk_low_flag(low: bool, free_mb: int) -> None:
    try:
        if low:
            LIFE.mkdir(parents=True, exist_ok=True)
            DISK_LOW_FLAG.write_text(json.dumps(
                {"at": now(), "free_mb": free_mb,
                 "floor_mb": DISK_FLOOR_MB}, ensure_ascii=False),
                encoding="utf-8")
        elif DISK_LOW_FLAG.exists():
            DISK_LOW_FLAG.unlink()
            log("磁盘水位恢复，撤下 DISK-LOW 旗", free_mb=free_mb)
    except OSError:  # noqa: swallow（旗写不下不拖垮监督；intake 闸独立生效）
        pass


def _rotate_ledgers(state: dict) -> None:
    """events.jsonl 与 supervisor 自己的日志按大小轮转（保留 N 代）。

    attempts.jsonl 在 append 时自轮转（attempt_ledger 持锁轮转），
    这里不扫 topics——空闲 topic 的账不增长，不需要监督者代劳。
    obslog 路径只读引用其 event_file() 口径，不改 obslog 本身。
    """
    try:
        from agent_stack.ops import ledger_rotate as ROT
        from agent_stack.ports import obslog as OBS
        targets = [LOG]
        event_path = OBS.event_file()
        if event_path is not None:
            targets.append(event_path)
        rotated = [str(p) for p in targets if ROT.rotate_if_big(p)]
        if rotated:
            log("账本轮转完成", files=rotated)
            state["actions"].append({"at": now(), "do": "ledger-rotate",
                                     "files": rotated})
    except Exception as exc:  # noqa: BLE001  # 轮转失败下一小时重试，不拖垮监督
        log(f"账本轮转失败（下轮重试）：{type(exc).__name__}: {exc}")


def queue_health() -> dict:
    """待投递数 / 卡住的 .processing 数 / 桥日志龄。

    只**观察**不**触发执行**：队列里可能有依赖未满足的消息，
    盲目 kick bridge 会把它们当成可执行任务跑起来——那比卡着更糟。
    真正的恢复动作只有两个，都是安全的：
      1. `agent-bridge.path` 不 active → 拉起来（它是事件驱动的入口）
      2. `.processing` 超过 15 分钟 → 改回 .json（bridge 自己的逻辑也是这么做的）
    """
    pending = stuck = triggering = 0
    t = time.time()
    roots = [HOME / ".hermes" / "autonomous" / "message_queue"]
    topics = HOME / "topics"
    if topics.is_dir():
        roots += [d / "queue" for d in topics.glob("*") if (d / "queue").is_dir()]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for f in root.glob("*/*.json"):
                pending += 1
                # 分开数：只有 request / task_assignment 会真的拉起会话，
                # 其余是给人看的回执。混在一起报"积压 68 条"会让人误以为
                # 投递卡死了（实测 2026-11-01：68 条里只有 14 条是触发类）。
                try:
                    # 变量名不能叫 t：上面 t 是 time.time()，这里覆盖掉会让
                    # 后面的 `t - st_mtime` 变成 str - float（实测 19:29 崩了一次）。
                    mtype = str(json.loads(f.read_text(encoding="utf-8")).get("type") or "")
                except Exception:  # noqa: BLE001  # noqa: swallow（半截消息文件解析不了记空类型不计触发数，监督巡检继续扫）
                    mtype = ""
                if mtype in ("request", "task_assignment"):
                    triggering += 1
            for f in root.glob("*/*.processing"):
                try:
                    if t - f.stat().st_mtime > 900:
                        stuck += 1
                except OSError:  # noqa: BLE001  # noqa: swallow（.processing 在 stat 前被投递线程取走：这条不算卡住，它已经有人接手了）
                    pass
        except OSError:  # noqa: BLE001  # noqa: swallow（队列根目录此刻不可读：这一轮 triggering/stuck 记 0，下一拍重新扫描）
            pass
    log_p = HOME / ".hermes" / "autonomous" / "logs" / "agent-bridge.log"
    try:
        age = t - log_p.stat().st_mtime
    except OSError:
        age = -1.0
    return {"pending": pending, "triggering": triggering, "stuck": stuck,
            "bridge_log_age": round(age, 1)}


def probe_gateway(timeout: float = 2.0) -> bool:
    import socket
    try:
        with socket.create_connection(("127.0.0.1", GATEWAY_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _handle_kernel_events(events, *, read_fd, ino, cond, gw, poller,
                          state: dict, limiter) -> object:
    # ── 1. 内核事件：进程退出 / 文件变化 ──
    for fd, _ev in events:
        if fd == read_fd:
            try:
                os.read(read_fd, 4096)
            except OSError:  # noqa: BLE001  # noqa: swallow（自管道已被排空（EAGAIN）：唤醒已由本轮 poll 触发，丢的只是那次多余的读取）
                pass
            continue
        if fd == ino.fd:
            for d, name, mask in ino.read():
                _on_fs_event(d, name, mask, state, limiter)
        elif fd == cond.fd:
            log("推进器退出（pidfd）", unit=cond.unit, pid=cond.pid)
            state["actions"].append({"at": now(), "do": "loop-exit",
                                     "unit": cond.unit})
            want = EN.loop_unit()
            if want != cond.unit:
                # **切换，不是崩溃。** `agent-stack switch` 会 stop 掉
                # 刚下车的那个单元，那个 stop 一定会变成一个 pidfd 退出
                # 事件；按"崩了"处理就会把刚关掉的车重新拉起来，
                # 于是两个推进器又同时在跑（注释与文档都拦不住这一刻）。
                log(f"当前该跑的是 {want} → 不复活 {cond.unit}，改为跟随")
                cond = _adopt_loop(poller, cond, want, state)
            elif (LIFE / "HALTED").exists():
                # 急停期间推进器会主动 return 0 退出。这时候拉起它
                # 就是和"急停"对着干——而且会变成每 15 秒一次的空转。
                log("系统处于急停（HALTED）→ 不拉起推进器")
            elif limiter.allow("restart-loop"):
                services.reset_failed(want)
                start_ok, out2 = services.start(want)
                log("已重新拉起推进器", unit=want,
                    rc=0 if start_ok else 1, out=str(out2)[-200:])
            else:
                log("推进器重启被限速（1 小时内已 3 次），先观察")
            time.sleep(2)
            cond.arm()
            _rearm(poller, cond)
            state["loop_pid"] = cond.pid
        elif fd == gw.fd:
            log("gateway 进程退出（pidfd）", pid=gw.pid)
            if limiter.allow("restart-gateway"):
                ok, message = services.restart(GATEWAY_UNIT)
                log("已重启 hermes-gateway" if ok else "重启 hermes-gateway 失败",
                    rc=0 if ok else 1, out=str(message)[-200:])
            time.sleep(2)
            gw.arm()
            _rearm(poller, gw)
    return cond


def _supervise_heartbeat(cond, state: dict, limiter, beat_watch: dict) -> None:
    # ── 2. 心跳+进度：进程活着但没进展（systemd 看不见）──
    # age 可能是 inf（没有心跳文件 = 从未跑过，例如刚部署/刚清过状态）。
    # 直接 `int(age)` 会抛 OverflowError，把整个监督循环打断——
    # 实测 2026-11-01 19:17 部署后每轮都炸一次，日志刷屏但系统看起来"正常"。
    age = heartbeat_age()
    state["last_beat_age"] = round(age, 1) if age != float("inf") else -1
    verdict = heartbeat_verdict(
        read_heartbeat(), now_mono=time.monotonic(),
        now_wall=time.time(), stuck_s=STUCK_S, watch=beat_watch)
    state["heartbeat"] = verdict
    if verdict["stuck"] and cond.pid and _pid_alive(cond.pid):
        if verdict["reason"] == "progress-stalled":
            log(f"心跳新鲜但主循环 progress={verdict['progress']} "
                f"已停滞 {int(verdict['stall_s'] or 0)}s"
                f"（阈值 {STUCK_S}s，stage={verdict['stage']}）"
                "→ 判定死锁，发 SIGTERM", pid=cond.pid)
        else:
            log(f"心跳已停 {int(age)}s（阈值 {STUCK_S}s）"
                "→ 判定卡死，发 SIGTERM", pid=cond.pid)
        if limiter.allow("kill-stuck"):
            try:
                if not PPROC.terminate(cond.pid, force=False):
                    log(f"进程 {cond.pid} 已不在")
            except OSError as exc:
                log(f"SIGTERM 失败：{exc}")
            state["actions"].append(
                {"at": now(), "do": "kill-stuck",
                 "reason": verdict["reason"]})


def _supervise_disk(state: dict, limiter, next_rotate: float) -> float:
    # ── 3. 磁盘水位（长时间运行最常见的静默死法）──
    free = disk_free_mb()
    state["disk_free_mb"] = free
    disk_low = 0 <= free < DISK_FLOOR_MB
    state["disk_low"] = disk_low
    _disk_low_flag(disk_low, free)
    if disk_low and limiter.allow("disk-gc"):
        log(f"磁盘只剩 {free}MB（阈值 {DISK_FLOOR_MB}MB）→ 清队列 + 记事件；"
            "新受理已被 intake 磁盘闸拒绝，自治新活暂停（DISK-LOW 旗）")
        sh([sys.executable, str(STACK / "scripts" / "queue-gc.py")], 120)
        state["actions"].append({"at": now(), "do": "disk-gc", "free_mb": free})
    # 账本轮转：events/supervisor 日志按大小轮转（attempts 在
    # append 时自轮转）。每小时查一次足够，stat 代价可忽略。
    if time.time() >= next_rotate:
        next_rotate = time.time() + 3600
        _rotate_ledgers(state)
    return next_rotate


def _supervise_queue_bridge(state: dict, limiter,
                            next_queue_check: float) -> float:
    # ── 3.5 队列与桥：事件驱动的入口不能死 ──
    q = queue_health()
    state["queue"] = q
    if time.time() < next_queue_check:
        return next_queue_check
    next_queue_check = time.time() + 120
    if not _unit_active("agent-bridge.path"):
        if limiter.allow("restart-bridge-path"):
            log("agent-bridge.path 不 active → 重新启动（消息投递入口）")
            ok, message = services.start("agent-bridge.path")
            if not ok:
                log("启动 agent-bridge.path 失败", out=str(message)[-200:])
            state["actions"].append({"at": now(), "do": "restart-bridge-path"})
    if q["stuck"]:
        if limiter.allow("requeue-stuck"):
            log(f"{q['stuck']} 个 .processing 卡超 15 分钟 → 改回 .json")
            _requeue_stuck()
    # 单元 active ≠ 投递活着：见 _delivery_liveness 的实测教训。
    # 这里**不**替 bridge 跑队列（队列里可能有依赖未满足的消息，
    # 盲目 kick 比卡着更糟，理由同 queue_health 的说明），
    # 只做一件确定安全的事：重挂 inotify。
    dl = _delivery_liveness()
    state["delivery"] = dl
    if dl["broken"] and limiter.allow("restart-bridge-path"):
        log("⚠ 投递链路静默：门被敲过但 agent-bridge.service "
            f"没被叫起来（wake 龄 {dl['wake_age_s']}s，最近启动 "
            f"{dl['last_run_age_s']}s"
            f"{'，从未启动过' if dl['never_invoked'] else ''}）"
            "→ 重启 agent-bridge.path 重挂 inotify")
        ok, message = services.restart("agent-bridge.path")
        if not ok:
            log("重启 agent-bridge.path 失败", out=str(message)[-200:])
        state["actions"].append({"at": now(),
                                 "do": "restart-bridge-path-silent"})
    return next_queue_check


def _supervise_triggers(state: dict, next_trigger_pump: float) -> float:
    # ── 3.6 触发源巡检：定时到期 + 文件投递扫描 ──
    # 无 config/triggers.json 时 pump_once 直接返回空汇总，
    # 不建状态文件、不碰 intake，默认部署行为不变。
    if time.time() < next_trigger_pump:
        return next_trigger_pump
    next_trigger_pump = time.time() + 60
    try:
        from agent_stack.gateways.external import trigger_pump
        summary = trigger_pump.pump_once()
        acted = [r for r in summary["dispatched"] if r.get("ok")]
        if acted or summary["errors"]:
            log("触发源巡检", dispatched=len(acted),
                errors=summary["errors"])
            state["triggers"] = {
                "at": summary["at"],
                "dispatched": len(acted),
                "errors": summary["errors"]}
    except Exception as exc:  # noqa: BLE001
        # 配置坏了要喊出来，但不能拖死监督循环。
        log(f"触发源巡检失败（已忽略）：{type(exc).__name__}: {exc}")
    return next_trigger_pump


def _supervise_push_hints(state: dict, next_push_hints: float,
                          push_hints_seen: set) -> float:
    # ── 3.7 A2A push 轮询互斥提示：只留痕，不改推进 ──
    # 开关 AGENT_STACK_A2A_PUSH_HINTS 默认关，关时不读账本。
    if time.time() < next_push_hints:
        return next_push_hints
    next_push_hints = time.time() + 60
    try:
        fresh = _a2a_push_hints_once(push_hints_seen)
        if fresh:
            log("A2A push 轮询互斥提示（仅留痕）",
                hints=[{"task_id": h["task_id"],
                        "state": h["state"]} for h in fresh])
            state["a2a_push_hints"] = {
                "at": now(), "count": len(fresh),
                "tasks": [h["task_id"] for h in fresh]}
    except Exception as exc:  # noqa: BLE001
        # 账本读坏要喊出来，但不能拖死监督循环。
        log(f"A2A push 提示巡检失败（已忽略）："
            f"{type(exc).__name__}: {exc}")
    return next_push_hints


def _probe_gateway_loop(state: dict, limiter, probe_every: float,
                        next_probe: float, gw_fail: int):
    # ── 4. 网关可达性（唯一的时间驱动，且自适应退避）──
    if time.time() < next_probe:
        return probe_every, next_probe, gw_fail
    up = probe_gateway()
    state["gateway_up"] = up
    if up:
        gw_fail = 0
        probe_every = min(PROBE_MAX, probe_every * 2)
    else:
        gw_fail += 1
        probe_every = PROBE_MIN
        log(f"网关 :{GATEWAY_PORT} 不可达（第 {gw_fail} 次）")
        if gw_fail >= 3 and limiter.allow("recover-gateway"):
            log("连续不可达 → 交给 recover.py 处理（它知道怎么修）")
            rc, out = sh([sys.executable, str(STACK / "scripts" / "recover.py")], 300)
            log("recover.py 结束", rc=rc, out=out[-300:])
            gw_fail = 0
    next_probe = time.time() + probe_every
    return probe_every, next_probe, gw_fail


def _check_config_change(cfg, cfg_sig, state: dict, limiter):
    # ── 5. 配置文件变更（stat + 哈希）──
    sig = _file_sig(cfg)
    if sig and sig != cfg_sig:
        cfg_sig = sig
        log("检测到 config.yaml 变更 → 校验")
        if limiter.allow("config-check"):
            rc, out = sh([sys.executable, str(STACK / "scripts" / "recover.py"),
                          "--status"], 60)
            log("配置校验完成", rc=rc, out=out[-300:])
            state["actions"].append({"at": now(), "do": "config-check", "rc": rc})
    return cfg_sig


def _supervise_loop_rearm(cond, poller, state: dict,
                          next_rearm: float):
    # ── 6. 推进器：换引擎要跟、pid 变了要重挂 ──
    # 限频：`systemctl show` / `is-enabled` 都是 fork，不能每个 tick 都来一遍。
    if time.time() < next_rearm:
        return cond, next_rearm
    next_rearm = time.time() + 30
    want = EN.loop_unit()
    if want != cond.unit:
        log(f"推进器换了：{cond.unit} → {want}（跟随，不复活旧的）")
        cond = _adopt_loop(poller, cond, want, state)
    elif cond.fd < 0 or not _pid_alive(cond.pid):
        cond.arm()
        _rearm(poller, cond)
    state["loop_pid"] = cond.pid
    return cond, next_rearm


def main() -> int:
    from agent_stack import wiring
    wiring.install()

    LIFE.mkdir(parents=True, exist_ok=True)
    EVENTS.mkdir(parents=True, exist_ok=True)

    fh = open(LOCK, "a+")
    try:
        FILELOCK.lock(fh, exclusive=True, blocking=False)
    except OSError:
        fh.close()
        print(f"[{now()}] 已有 supervisor 在跑，本实例退出")
        return 0
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()

    stop = {"flag": False}
    # 自管道：SIGTERM 只设一个布尔量是**唤不醒** poll() 的。
    # 实测 2026-11-01 19:21：restart 时 systemd 等了 20s 拿不到退出，
    # 直接 "Failed with result 'timeout'" 把它杀掉——优雅退出形同虚设。
    _r, _w = os.pipe()
    os.set_blocking(_r, False)
    os.set_blocking(_w, False)

    def _term(_s, _f):  # noqa: ARG001
        stop["flag"] = True
        try:
            os.write(_w, b"x")
        except OSError:  # noqa: BLE001  # noqa: swallow（管道满了/已关，不重要）
            pass

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    ino = Inotify()
    ino.watch(EVENTS)
    # 配置文件用"stat + 哈希"而不是 inotify：apply-config 走的是
    # 写临时文件再 os.replace，inotify 的 watch 会跟着 inode 失效（IN_IGNORED）。
    # 代价只是一次 stat，比反复重挂 watch 可靠。
    cfg = HOME / ".hermes" / "config.yaml"
    cfg_sig = _file_sig(cfg)

    cond = ProcWatch(EN.loop_unit())
    gw = ProcWatch(GATEWAY_UNIT)
    cond.arm()
    gw.arm()

    limiter = Limiter(per_hour=3)
    state = {"started": now(), "pid": os.getpid(), "actions": [],
             "loop_pid": cond.pid, "gateway_pid": gw.pid,
             # `loop_unit` = 现在该看着哪个推进器。它是**每次判定现算的**，
             # 这一格只是把最后一次结论留给状态页看。
             "loop_unit": cond.unit,
             "last_beat_age": 0, "gateway_up": None}
    _save_state(state)

    log("supervisor 启动", pid=os.getpid(), loop=cond.unit, loop_pid=cond.pid, gateway=gw.pid,
        stuck_s=STUCK_S, tick=IDLE_TICK)

    # 先探一次再进循环：poll() 会阻塞到 IDLE_TICK（默认 60s），
    # 如果不在进循环前做一次，`agent-stack supervisor` 头一分钟看到的
    # 全是 None（实测 2026-11-01 19:18 就是这样）。
    state["gateway_up"] = probe_gateway()
    state["disk_free_mb"] = disk_free_mb()
    state["last_beat_age"] = (lambda a: round(a, 1) if a != float("inf") else -1)(
        heartbeat_age())
    state["queue"] = queue_health()
    _save_state(state)

    poller = select.poll()
    poller.register(_r, select.POLLIN)
    poller.register(ino.fd, select.POLLIN)
    if cond.fd >= 0:
        poller.register(cond.fd, select.POLLIN)
    if gw.fd >= 0:
        poller.register(gw.fd, select.POLLIN)

    probe_every = PROBE_MIN
    next_probe = time.time() + 5
    next_rearm = 0.0
    next_queue_check = 0.0
    next_trigger_pump = 0.0
    next_rotate = 0.0
    beat_watch: dict = {}
    next_push_hints = 0.0
    push_hints_seen: set = set()
    gw_fail = 0

    while not stop["flag"]:
        try:
            events = poller.poll(IDLE_TICK * 1000)
            cond = _handle_kernel_events(
                events, read_fd=_r, ino=ino, cond=cond, gw=gw,
                poller=poller, state=state, limiter=limiter)
            _supervise_heartbeat(cond, state, limiter, beat_watch)
            next_rotate = _supervise_disk(state, limiter, next_rotate)
            next_queue_check = _supervise_queue_bridge(
                state, limiter, next_queue_check)
            next_trigger_pump = _supervise_triggers(
                state, next_trigger_pump)
            next_push_hints = _supervise_push_hints(
                state, next_push_hints, push_hints_seen)
            probe_every, next_probe, gw_fail = _probe_gateway_loop(
                state, limiter, probe_every, next_probe, gw_fail)
            cfg_sig = _check_config_change(cfg, cfg_sig, state, limiter)
            cond, next_rearm = _supervise_loop_rearm(
                cond, poller, state, next_rearm)
            _save_state(state)
        except Exception as exc:  # noqa: BLE001
            # 监督者自己不能死：单次异常记下来继续。
            log(f"监督循环异常（已忽略）：{type(exc).__name__}: {exc}")

    log("supervisor 退出")
    cond.disarm()
    gw.disarm()
    ino.close()
    for _fd in (_r, _w):
        try:
            os.close(_fd)
        except OSError:  # noqa: BLE001  # noqa: swallow（退出收尾时这个 fd 已关：进程马上结束，不存在再使用它的路径）
            pass
    return 0

def _parse_ts(v: str) -> float | None:
    """systemd 的时间戳 → epoch。`n/a` / 空 → None（这个单元从没跑过）。"""
    parts = (v or "").strip().split()
    if len(parts) < 3 or parts[1] == "n/a":
        return None
    try:
        return time.mktime(time.strptime(" ".join(parts[-3:-1]), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OSError):  # noqa: BLE001
        return None


def _delivery_liveness() -> dict:
    """投递链路是否真的活着——**不看单元 active，看它有没有被叫起来过**。

    2026-11-02 实测的教训：`is-active agent-bridge.path` 一直是 active，
    这一层因此日复一日报告"事件入口正常"，而 agent-bridge.service 的
    journal 是**空的**：path 单元不递归监听子目录，消息落在
    message_queue/<agent>/ 里不构成目录内容变化，事件从来没产生过。
    "单元在不在"和"事件能不能传下去"是两件事。这里测后者：
    发信方每次投递都会在被监听目录里新建 `.wake`，敲门之后 bridge
    必须有一次启动；敲了门却没有启动 = 链路死了。
    """
    out = {"wake_age_s": None, "last_run_age_s": None,
           "broken": False, "never_invoked": False}
    wake = HOME / ".hermes" / "autonomous" / "message_queue" / ".wake"
    if not wake.is_file():
        return out          # 没人敲过门：无从判断，也没有待发投递
    w = wake.stat().st_mtime
    out["wake_age_s"] = int(time.time() - w)
    o = services.show_property(
        "agent-bridge.service", "ExecMainStartTimestamp"
    ) or ""
    last = _parse_ts(o)
    if last is None:
        out["never_invoked"] = out["broken"] = True
        return out
    out["last_run_age_s"] = int(time.time() - last)
    # 门敲过 3 分钟、而 bridge 最后一次启动还在这之前 → 事件没传下去。
    # 阈值按"一次处理"给而不是按"一条消息"给：服务激活期间的触发会被
    # systemd 合并，bridge 自己有排空循环兜住那一段。
    out["broken"] = (w - last) > 180
    return out


def _unit_active(unit: str) -> bool:
    status = services.status(unit)
    if status.active is not True:
        return False
    # Preserve the old strict semantics: "activating" is not yet active.
    return (status.substate or "").strip().lower() in ("active", "running", "")


def _requeue_stuck() -> None:
    """把卡住的 .processing 改回 .json。bridge 自己的崩溃恢复也做这件事，
    但它只在"下一次被触发"时做——没人发消息就永远不做。"""
    t = time.time()
    roots = [HOME / ".hermes" / "autonomous" / "message_queue"]
    topics = HOME / "topics"
    if topics.is_dir():
        roots += [d / "queue" for d in topics.glob("*") if (d / "queue").is_dir()]
    for root in roots:
        if not root.is_dir():
            continue
        for f in root.glob("*/*.processing"):
            try:
                if t - f.stat().st_mtime > 900:
                    f.rename(f.with_suffix(".json"))
            except OSError:  # noqa: BLE001  # noqa: swallow（被别的进程同时处理了）
                pass


def _adopt_loop(poller: select.poll, old: ProcWatch, unit: str,
                state: dict) -> ProcWatch:
    """把监督对象换成另一个推进器单元，返回新的 watch（调用方负责替换 `cond`）。

    顺序是**先摘旧的、再挂新的**：`disarm()` 会把 fd 关掉，而那个号码很可能
    立刻被新的 pidfd 复用。如果 poll 里还留着旧注册，就变成"以为在盯新进程，
    其实在盯一个已经关掉的号码"——这类 bug 的表现是"推进器崩了但监督者
    一声不响"，正好是这套系统最不该有的失效方式。
    """
    was = old.fd
    old.disarm()
    if was >= 0:
        try:
            poller.unregister(was)
        except (KeyError, ValueError, OSError):  # noqa: BLE001  # noqa: swallow（旧的 pidfd 本来就没注册进 poller：换人只需注册新的，这条路径没有事件可丢）
            pass
    new = ProcWatch(unit)
    new.arm()
    state["loop_unit"] = unit
    _rearm(poller, new)
    return new


def _rearm(poller: select.poll, w: ProcWatch) -> None:
    """把 `w` 现在的 pidfd 挂进 poller；挂不上要响。

    先摘同号的旧注册、再挂新的是为了**幂等**：`select.poll` 重复注册同一个
    fd 会抛 ValueError（实测 2026-11-04 Pi 5），而调用方 `arm()` 之后总会
    跟着一次 `_rearm`——没有"先摘"，同一 watch 走第二次就撞号。旧写法把
    摘的动作写在 `if w.fd < 0` 这个永远不该成立的条件上，等于没摘；
    而 `unregister(-1)` 抛的 `ValueError: file descriptor cannot be a
    negative integer (-1)`（实测）正好被同处的 swallow 吃掉——于是那行废话
    唯一的产出是一条没人能看见的异常。真正会致命的形状（`register` 失败 →
    推进器死了没人知道）也一起被吞在同一条 except 里。

    现在：fd<0 什么都不做；先摘同号旧注册（摘不到是常态：内核在关 fd 时已
    自动把它从 epoll 摘掉，实测）；挂不上就记一行。
    回归见 tests/test-supervisor.py 的 [S7]。
    """
    if w.fd < 0:
        return            # 单元没在跑（arm 拿不到 pid/fd）：没有可盯的东西，也不是错误
    try:
        poller.unregister(w.fd)
    except (KeyError, ValueError, OSError):  # noqa: BLE001  # noqa: swallow（本来就没注册；内核在关 fd 时已自动摘掉）
        pass
    try:
        poller.register(w.fd, select.POLLIN)
    except (KeyError, ValueError) as exc:
        # 挂不上 = 这个推进器死了不会有任何人知道，就是 `_adopt_loop` 上面
        # 那段说的失效方式。
        log(f"pidfd 挂不进 poller（盯不住 {w.unit}）：{type(exc).__name__}: {exc}",
            fd=w.fd, pid=w.pid)


def _file_sig(p: Path) -> str:
    try:
        st = p.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


_EVENT_SEEN: dict[str, float] = {}


def _on_fs_event(d: Path, name: str, mask: int, state: dict, limiter: Limiter) -> None:
    """`~/life/events/*.json` 是业务侧发事件的地方（conductor / life / bridge 都能写）。"""
    if not name.endswith(".json") or (mask & IN_DELETE):
        return
    p = d / name
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（半截文件：下一轮事件会补上）
        return
    kind = str(payload.get("event") or payload.get("kind") or name)
    # 一次 `echo > file` 会同时触发 IN_MODIFY + IN_CLOSE_WRITE，
    # 一次 `mv` 会触发 IN_MOVED_TO —— 同一文件 2 秒内只记一次，
    # 否则日志会被同一个事件刷三遍（实测 2026-11-01 19:18）。
    key = f"{p}"
    last = _EVENT_SEEN.get(key, 0.0)
    if time.time() - last < 2.0:
        return
    _EVENT_SEEN[key] = time.time()
    log(f"收到事件：{kind}", payload=str(payload)[:300])
    state["actions"].append({"at": now(), "do": f"event:{kind}"})
    # 事件只在"需要外部动作"时才处理；其余由 conductor 自己读。
    if kind in ("model-exhausted", "gateway-down") and limiter.allow("event-recover"):
        sh([sys.executable, str(STACK / "scripts" / "recover.py")], 300)


if __name__ == "__main__":
    raise SystemExit(main())
