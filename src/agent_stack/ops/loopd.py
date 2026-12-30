"""loopd.py —— 常驻推进器的**外壳**：租约、急停、心跳、累计账。

为什么单列一个模块
------------------
v2（`conductor.py` → `life.run()`）和 v3（`flow.py --loop` → `flow.runner`）
是两个互不相干的状态机，但它们作为"一个常驻进程"需要的四件事一模一样：

  1. 认领跨引擎租约（`engine.claim`）——挡住两个循环踩同一批 topic；
  2. 认急停旗（`~/life/HALTED`）——急停对谁都成立，不能只有一边认；
  3. 后台线程写心跳——`supervisor` 靠它区分"进程活着但卡死"和"正在干长活"；
  4. 写自己那本累计账（`engine.state_file`）——看板/日报/管理者读的就是它。

这四件事原先只长在 conductor.py 里。v3 想常驻就得照着抄一遍，而**抄**的部分
最容易抄漏：心跳形状不对，supervisor 会把正在干活的推进器判成卡死并 SIGTERM；
急停不认，`agent-stack halt` 之后 v3 照跑，人以为停了的系统其实没停。
所以放在这里，两边调同一份实现。

判不了就说判不了
----------------
`acquire()` 拿不到租约时把**占用者是谁**说清楚（从租约文件读），
读不出就说读不出。调用方据此退出 0——退出 1 会让 systemd 的
`Restart=on-failure` 把它反复拉起，双跑变成"每隔几秒撞一次锁"。
"""

from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

from agent_stack.ops import engine as EN
from agent_stack.ports import exec as PEXEC
from agent_stack.ports import state as PSTATE

_NOOP: Callable = lambda m: None  # noqa: E731 （默认日志：什么都不写）

#: 心跳间隔。必须显著小于 supervisor 的"心跳停 → 判定卡死"阈值（STUCK_S），
#: 否则阈值一到、心跳还没跟上，正在干长活的进程会被误杀。
BEAT_EVERY = 30

#: 睡得太碎会把 topic 扫成忙等；这里再兜一次（面板的 FLOORS 是同一件事的上游）。
_MIN_TICK_S = 5


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def heartbeat_path() -> Path:
    """心跳文件。两个引擎共用一份：`supervisor.heartbeat_age()` 只看这一个路径，
    各写各的话切换那天起就没人写它了，而 supervisor 会把"没有心跳"读成卡死。
    """
    return EN.home() / "life" / "heartbeat.json"


def acquire(loop: str, log=lambda m: None):
    """认领"我来开车"。拿不到就把占用者说清楚并返回 None。

    返回的句柄**必须持有到进程结束**（flock 认的是打开描述，不是 pid）。
    """
    fh = EN.claim(loop)
    if fh is None:
        d = EN.holder()
        log(f"已有推进器在开车：{d.get('loop') or '（租约内容读不出）'}"
            f" pid={d.get('pid') or '?'} 自 {d.get('at') or '?'}"
            f" → 本实例不启动（两个循环会踩同一批 topic）")
    return fh


def halted() -> bool:
    """急停旗在不在。认的是 `engine.halted()`，与 v2 同一个文件。"""
    return EN.halted().exists()


def tick_interval(knob: str = "flow.tick_s", env: str = "FLOW_TICK_S",
                  default: int = 60) -> int:
    """空转时睡多久。**每次调用都重新读**：面板改完下一轮就该生效。

    优先级与 v2 的 `conductor._lim()` 一致：单元文件里显式写的
    `Environment=` > 面板 > 出厂常量。运维在单元里写死的东西不该被
    配置文件悄悄覆盖——那会让"我明明设了 30"变成没法复现的问题。
    """
    raw = os.environ.get(env)
    if raw:
        try:
            return max(_MIN_TICK_S, int(float(raw)))
        except ValueError:  # noqa: swallow（单元文件写错数字就用出厂值，但别崩）
            pass
    try:
        from agent_stack import limits as L
        v = L.get(knob)
        if v is not None:
            return max(_MIN_TICK_S, int(v))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了照旧跑，用出厂值）
        pass
    return max(_MIN_TICK_S, int(default))


class Beat:
    """心跳：后台线程持续写"进程活着"，主循环推进 `progress` 证明"在干活"。

    两条信号分开，是审计确认的死角：只有后台线程心跳时，主循环死锁
    （如卡在无超时 flock）心跳照样新鲜，supervisor 永不判卡死。
    现在心跳文件同时带：

    - `ts`/`mono`：后台线程每次写盘的墙钟+单调钟（进程/线程活着）；
    - `progress`/`progress_mono`/`progress_at`：主循环进度计数与它
      最后变化的单调钟+墙钟。`set()` 报告 stage/note 变化、或显式
      `beat(progress)`/`progress()` 才推进；后台线程只转写不推进。
    - `boot_id`：本次进程实例 id，supervisor 靠它区分"重启后计数
      归零"与"同一进程计数停滞"。

    单调钟同机跨进程可比（CLOCK_MONOTONIC），supervisor 用
    `now_mono - progress_mono` 判停滞，墙钟跳变（NTP/手动改时）
    不再误杀或永不判死。长会话期间 progress 不动是常态，停滞阈值
    与旧心跳阈值同档（supervisor STUCK_S），不比旧判据更激进。
    """

    def __init__(self, path: Path | str | None = None, every: int = BEAT_EVERY,
                 loop: str = "") -> None:
        self.path = Path(path) if path else heartbeat_path()
        self.every = max(5, int(every))
        self.loop = loop or EN.resolve()["engine"]
        self._stage = "start"
        self._note = ""
        self._progress = 0
        self._progress_mono = time.monotonic()
        self._progress_at = time.time()
        self.boot_id = uuid.uuid4().hex[:16]
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._th: threading.Thread | None = None

    def _advance_locked(self, value: int | None) -> int:
        new = self._progress + 1 if value is None else int(value)
        if new != self._progress:
            self._progress = new
            self._progress_mono = time.monotonic()
            self._progress_at = time.time()
        return self._progress

    def beat(self, progress: int | None = None) -> int:
        """主循环报进度：`beat(n)` 设计数，`beat()` 自增一格。

        这是给主循环的显式口径（每轮/每步调用）；不调用的旧调用方
        靠 `set()` 的 stage/note 变化推进，语义等价于"主循环走到了
        下一个报告点"。后台线程永远不调用它——它推进就等于伪造进展。
        """
        with self._lock:
            return self._advance_locked(progress)

    def progress(self, value: int | None = None) -> int:
        """同 `beat()`：传值设计数，不传自增。返回当前计数。"""
        return self.beat(value)

    def set(self, stage: str, note: str = "",
            progress: int | None = None) -> None:
        """报告"我现在在做什么"。真正的写盘由后台线程做，所以这里不碰磁盘。

        stage/note 变化 = 主循环走到了新报告点，自动推进 progress；
        同 stage 同 note 重复 set（如急停等待每轮报同一句）不推进——
        那正是"活着但没进展"，由 supervisor 按 stage 豁免急停、
        按停滞判死锁，两件事分开判。
        """
        stage = str(stage or "")
        note = str(note or "")[:200]
        with self._lock:
            changed = (stage, note) != (self._stage, self._note)
            self._stage = stage
            self._note = note
            if progress is not None:
                self._advance_locked(progress)
            elif changed:
                self._advance_locked(None)

    def write(self) -> bool:
        """写一次。失败绝不抛——心跳写不下不该让推进器停。"""
        with self._lock:
            body = {
                "ts": time.time(), "at": _now(), "pid": os.getpid(),
                "loop": self.loop, "stage": self._stage, "note": self._note,
                "mono": time.monotonic(), "boot_id": self.boot_id,
                "progress": self._progress,
                "progress_mono": self._progress_mono,
                "progress_at": self._progress_at}
        try:
            return PSTATE.JsonState(self.path.parent).write(self.path.name, body)
        except Exception:  # noqa: BLE001  # noqa: swallow（心跳写不下返回 False，由调用方处置）
            return False

    def start(self) -> "Beat":
        self.write()
        self._th = threading.Thread(target=self._forever, daemon=True,
                                    name="loopd-beat")
        self._th.start()
        return self

    def _forever(self) -> None:
        while not self._stop.wait(self.every):
            self.write()

    def stop(self) -> None:
        """停线程。**不发终局心跳**：进程要退了，最后一次心跳留在原处，
        让 supervisor 按"心跳变旧"判出它真的停了。
        """
        self._stop.set()
        if self._th:
            self._th.join(timeout=1.0)


def write_state(fields: dict, engine: str = "") -> bool:
    """写推进器那本累计账（路径由 `engine.state_file()` 决定）。"""
    p = EN.state_file(engine)
    body = {"at": _now(), "pid": os.getpid(), "loop": engine or EN.resolve()["engine"]}
    body.update({k: v for k, v in (fields or {}).items() if v is not None})
    return PSTATE.JsonState(p.parent).write(p.name, body)


def read_state(engine: str = "") -> dict:
    p = EN.state_file(engine)
    d = PSTATE.JsonState(p.parent).read(p.name, {})
    return d if isinstance(d, dict) else {}


# ── 空闲维护：两个引擎共用的那一个钩子 ───────────────────────
#: 到期维护用**固定**单元名。一次只跑一件，所以"现在有没有维护在跑"必须有一个
#: 确定的问法；每次起新名（`agent-due-backup-1735`）就变成没人答得出这件事。
DUE_UNIT = "agent-due"

#: 这几个状态都算"还在跑"。`activating` 必须算进去：`systemd-run` 返回的那一刻
#: 单元可能还没进 active，把这一瞬读成"没在跑"就会在同一秒把同一件事再派一遍。
_DUE_RUNNING = frozenset({"active", "activating"})


def due_state(unit: str = DUE_UNIT) -> str:
    """到期维护那个 transient 单元现在的状态。

    取**文本**而不是退出码：`is-active` 对"没在跑"和"单元不存在"都给非 0，
    而 D-Bus 不可达时它给 `unknown`——把"查不到"读成"没在跑"就等于在
    总线断掉的每一秒都新派一件维护。
    """
    r = PEXEC.run(["systemctl", "--user", "is-active", f"{unit}.service"],
                  env=EN.bus_env())
    return (r.out or "").strip() or "unknown"


def due_busy(unit: str = DUE_UNIT) -> bool:
    """有没有维护正在跑。

    认 systemd 的状态，不认自己记的旗：自己记的旗要处理"进程死了旗还在"
    （重启之后所有维护永远派不出去）和"旗没了进程还在"（并行两件，
    正是当初不要 timer 的理由）。`--collect` 让单元退出即消失，
    所以这个答案由内核里的事实给，不会说谎。
    """
    return due_state(unit) in _DUE_RUNNING


def spawn_due(due, task: dict, *, unit: str = DUE_UNIT) -> tuple[bool, str]:
    """把一件到期任务交给 systemd 异步跑，推进器不陪着等。返回 `(派出, 说明)`。

    为什么是"派出去"而不是就地 `due.run()`：TASKS 的超时是 120–3600 秒。
    就地跑意味着推进器最长一小时不看 topic——而 v3 的第一优先级是"人插话
    抢占一切"（`intake.submit` 会把在跑的 topic 暂停下来）。一个陪着
    `model_sweep` 睡一小时的循环做不到这件事，而它睡的时候没人知道。

    · `--collect`：跑完自动清掉单元，`due_busy()` 才有干净的读数；
    · `Nice=10`：派出去之后它就脱离推进器控制了，"维护让路给真实工作"
      这件事只能在派的那一刻压低优先级，否则一句设计意图留不到运行时；
    · 命令取 `due.__file__` 而不是拼 `STACK/scripts/due.py`：调用方已经
      把模块解析出来了，再拼一遍路径就会出现"跑的和查的不是同一个文件"。
    """
    name = str(task.get("name") or "")
    if not name:
        return False, "任务没有名字"
    argv = ["systemd-run", "--user", "--quiet", "--collect",
            f"--unit={unit}.service",
            f"--description=agent-stack 到期维护：{name}",
            "--property=Nice=10",
            "--", sys.executable or "/usr/bin/python3",
            str(Path(due.__file__).resolve()), "force", name,
            "--reason", f"到期（{task.get('reason') or '?'}）· 推进器派发"]
    r = PEXEC.run(argv, timeout=20)
    if r.ok:
        return True, f"{unit}.service"
    return False, (r.err or r.out or f"rc={r.rc}")[:200]


def idle_maintenance(*, due, log: Callable = _NOOP,
                     stopped: Callable[[], bool] = lambda: False,
                     busy=None, spawn=None,
                     min_overdue_h: float = 0.0) -> str:
    """空闲时派**一件**到期维护任务出去，返回任务名；没派返回 ""。

    为什么长在 loopd 而不是各自的循环里：这个模块的存在理由就是"v2 和 v3
    作为常驻进程需要的东西只写一遍"。到期维护原本只有 conductor 里有
    （`_due_step`），切到 v3 之后**没有任何调用点**——实测 2026-11-04
    18:00：备份超期 63h、夜间汇总 49h、队列 GC 63h、模型清单 115h。
    系统看起来一切正常（推进器有心跳、topic 在走），而"丢了就找不回来"的
    那份备份已经两天没做。抄漏的代价不是少一行日志，是这个。

    顺序是有意的：先问该不该停，再问有没有在跑，最后才读到期表。
    反过来会在收工途中继续派活——transient 单元不属于推进器，主进程被
    SIGKILL 之后它照样跑，"急停"就只剩屏幕上一句"已急停"。
    """
    if stopped():
        return ""
    _busy = busy or due_busy
    if _busy():
        return ""
    _spawn = spawn or spawn_due

    def eligible(task):
        if min_overdue_h <= 0:
            return True
        need_h = float(task.get("need_h") or 0.0)
        overdue = float(task.get("age_h") or 0.0) - need_h
        gate = min(min_overdue_h, 2.0 * need_h) if need_h > 0 else min_overdue_h
        return overdue >= gate

    try:
        t = due.next_due(eligible=eligible)
    except Exception as exc:  # noqa: BLE001  # 到期表读不出来跳过本轮，不能拖死主循环
        log(f"! 到期检查失败（跳过本轮）：{type(exc).__name__}: {exc}")
        return ""
    if not t:
        return ""
    name = str(t.get("name") or "")
    ok, where = _spawn(due, t)
    if not ok:
        log(f"  ! 到期维护派不出去：{name}｜{where}"
            f"（推进器继续，下一轮再试；维护不是正确性问题，卡住它才会）")
        return ""
    log(f"· 到期维护：{name}（{t.get('reason')}）→ 派给 {where}"
        f"（不占推进器，journalctl --user -u {DUE_UNIT} 看进度）")
    return name


__all__ = ["BEAT_EVERY", "DUE_UNIT", "heartbeat_path", "acquire", "halted",
           "tick_interval", "Beat", "write_state", "read_state",
           "due_state", "due_busy", "spawn_due", "idle_maintenance"]
