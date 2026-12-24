#!/usr/bin/env python3
"""监督者与到期任务（事件驱动替代定时器）的回归测试。零 token、不联网。

为什么这些用例值得写
--------------------
这套改造把 5 个 systemd timer 换成了"常驻监督 + 到期条件"，它有两个
**静默失效**的风险，而且都不会让主流程报错：

1. `due.next_due()` 如果永远返回 None，维护就永远不做了，日志里也看不出来
   （看起来一切正常，只是技能慢慢腐烂、模型顺序慢慢过期）。
2. `supervisor` 的心跳判定如果太敏感，会把"正在跑长任务"误判成"卡死"并杀掉——
   比不监督更糟。

所以这里把"到期判定""事件强制提前""限速""心跳龄""inotify 真的能收到事件"
逐条钉死。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))

import due as DUE          # noqa: E402
import supervisor as SUP   # noqa: E402

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    DUE.STATE = tmp / "due.json"
    DUE.EVENTS = tmp / "events"
    DUE.EVENTS.mkdir()

    print("\n[D1] 从未跑过 → 所有任务都算到期")
    st = {n: DUE._age_h(n, {}) for n in DUE.TASKS}
    check("所有任务 age=inf", all(v == float("inf") for v in st.values()), str(st))
    t = DUE.next_due()
    check("next_due 返回一个任务", bool(t), str(t))
    # 断言"按 TASKS 里的声明顺序取第一个"，不写死任务名——
    # 任务表会增删（2026-11-02 加了 backup），写死名字的测试一加任务就红，
    # 而"顺序 = 优先级"这条规则本身没变。
    _first = next(iter(DUE.TASKS))
    check(f"按声明顺序先做 {_first}", t and t["name"] == _first, str(t))

    print("\n[D2] 刚跑过的任务不再到期")
    DUE._save({_first: {"last_run": _iso(datetime.now()), "last_rc": 0}})
    t2 = DUE.next_due()
    check(f"{_first} 不再到期", t2 and t2["name"] != _first, str(t2))
    check("换成下一个到期的任务", bool(t2), str(t2))

    print("\n[D3] 超期越久越优先")
    old = _iso(datetime.now() - timedelta(hours=24 * 30))
    _now = _iso(datetime.now())
    # 除了 maintenance 全部"刚跑过"（含新增任务），只留 maintenance 超期 30 天
    DUE._save({n: {"last_run": (_now if n != "maintenance" else old), "last_rc": 0}
               for n in DUE.TASKS})
    t3 = DUE.next_due()
    check("超期 30 天的 maintenance 被选中",
          t3 and t3["name"] == "maintenance", str(t3))
    check("原因里写明超期时长", t3 and "h" in str(t3.get("reason")), str(t3))

    print("\n[D4] 事件可以把任务提前（模型全挂时不该等一周）")
    DUE._save({n: {"last_run": _iso(datetime.now()), "last_rc": 0} for n in DUE.TASKS})
    check("全都刚跑过 → 没有到期任务", DUE.next_due() is None)
    (DUE.EVENTS / "model-exhausted.json").write_text(
        json.dumps({"event": "model-exhausted", "at": "now"}), encoding="utf-8")
    t4 = DUE.next_due()
    check("事件触发 model_refresh", t4 and t4["name"] == "model_refresh", str(t4))
    check("原因标为事件触发", t4 and "事件" in str(t4.get("reason")), str(t4))

    print("\n[D5] 坏事件文件不能让判定崩掉")
    (DUE.EVENTS / "broken.json").write_text("{半截", encoding="utf-8")
    try:
        DUE.next_due()
        check("坏文件被跳过", True)
    except Exception as exc:  # noqa: BLE001
        check("坏文件被跳过", False, f"{type(exc).__name__}: {exc}")

    print("\n[D6] 坏状态文件 = 当作从未跑过（不能停摆）")
    DUE.STATE.write_text("not json", encoding="utf-8")
    t6 = DUE.next_due()
    check("坏状态文件仍能给出到期任务", bool(t6), str(t6))

print("\n[S1] 动作限速：同类动作每小时最多 N 次（N 由面板运行时给）")
# `Limiter` 现在**每次调用**都读面板（supervisor 是常驻进程，import 时固化
# 会让网页端改了不生效）。所以这里不能拿生产值断言"3 次"——面板写着 12，
# 测试就会因为"系统按人设的值工作"而变红。把取值钉回构造参数，
# 验的是**机制**（到顶就拦、不同 key 互不影响），不是某个具体数字。
_ph = SUP._panel_per_hour
SUP._panel_per_hour = lambda legacy: legacy
try:
    lim = SUP.Limiter(per_hour=3)
    allowed = [lim.allow("restart") for _ in range(5)]
    check("前 3 次允许", allowed[:3] == [True, True, True], str(allowed))
    check("第 4/5 次被拦", allowed[3:] == [False, False], str(allowed))
    check("不同动作互不影响", lim.allow("other") is True)
finally:
    SUP._panel_per_hour = _ph

print("\n[S2] 心跳龄")
with tempfile.TemporaryDirectory() as td:
    SUP.HEARTBEAT = Path(td) / "heartbeat.json"
    check("没有心跳文件 → 无穷大", SUP.heartbeat_age() == float("inf"))
    SUP.HEARTBEAT.write_text(json.dumps({"ts": time.time() - 120}), encoding="utf-8")
    age = SUP.heartbeat_age()
    check("120 秒前的心跳 ≈ 120s", 118 <= age <= 125, str(age))
    SUP.HEARTBEAT.write_text(json.dumps({"ts": "坏值"}), encoding="utf-8")
    check("坏心跳 → 无穷大（当作卡死，安全侧）",
          SUP.heartbeat_age() == float("inf"))

print("\n[S3] inotify 真的能收到事件（不是轮询）")
if not sys.platform.startswith("linux"):
    print("  - 跳过：本机非 Linux，没有 inotify（supervisor 在非 Linux 上退回等待）")
else:
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        try:
            ino = SUP.Inotify()
            ok_watch = ino.watch(d)
            check("能挂 watch", ok_watch)
            target = d / "evt.json"
            target.write_text("{}", encoding="utf-8")
            got = []
            deadline = time.time() + 3
            import select as _sel
            p = _sel.poll()
            p.register(ino.fd, _sel.POLLIN)
            while time.time() < deadline and not got:
                if p.poll(500):
                    got = ino.read()
            ino.close()
            check("写文件能触发事件", bool(got), str(got))
            check("事件带文件名", any("evt.json" in n for _d, n, _m in got), str(got))
        except OSError as exc:
            check("inotify 可用", False, f"{type(exc).__name__}: {exc}")

print("\n[S4] 磁盘与网关探测不会抛异常")
free = SUP.disk_free_mb()
check("能读到磁盘余量（或 -1）", isinstance(free, int), str(free))
up = SUP.probe_gateway(timeout=0.3)
check("探测返回布尔", isinstance(up, bool), str(up))

print("\n[S6] 队列健康：只观察，不盲目触发执行")
with tempfile.TemporaryDirectory() as td:
    old_home = SUP.HOME
    SUP.HOME = Path(td)
    mq = Path(td) / ".hermes" / "autonomous" / "message_queue" / "worker"
    mq.mkdir(parents=True)
    (mq / "a.json").write_text("{}", encoding="utf-8")
    (mq / "b.processing").write_text("{}", encoding="utf-8")
    q = SUP.queue_health()
    SUP.HOME = old_home
    check("数到 1 条待处理", q["pending"] == 1, str(q))
    check("刚创建的 .processing 不算卡住", q["stuck"] == 0, str(q))
    check("没有桥日志时返回 -1", q["bridge_log_age"] == -1.0, str(q))

print("\n[S5] 定时器已退役：只许 dead-man switch 一个 .timer")
# 维护类 timer 已被常驻监督+到期条件替代；唯一例外是 daily-digest
# dead-man switch——它的语义就是"监督者死了也要有人报平安"，不能由
# 被监督者自己触发，所以必须留在 systemd。新增 timer 先过这道口径。
timers = sorted(t.name for t in (STACK / "systemd").glob("*.timer"))
check("systemd/ 下只有 agent-daily-digest.timer",
      timers == ["agent-daily-digest.timer"], str(timers))
check("daily-digest timer 指向存在的 service",
      (STACK / "systemd" / "agent-daily-digest.service").is_file())
retired_dir = STACK / "systemd" / "retired"
if retired_dir.is_dir():
    retired = sorted(retired_dir.glob("*.timer"))
    check("退役目录保留了历史文件", len(retired) >= 5, str([t.name for t in retired]))
else:
    print("  - 跳过：本检出不含 systemd/retired 历史目录（发行包裁剪）")

print("\n[S7] pidfd 挂进 poller：废话分支、幂等、挂不上要响")
if not hasattr(os, "pidfd_open"):
    print("  - 跳过：本机没有 os.pidfd_open（Linux 5.10+ 才有）")
else:
    import select as _sel
    import subprocess as _sp

    class _SpyPoller:
        """记下每次调用。真实 poller 上"摘没摘"看不出来，只能这样钉。

        两个错误形状按 2026-11-04 Pi 5 实测填：未注册的 fd → `KeyError`，
        负数 → `ValueError: file descriptor cannot be a negative integer`，
        重复注册同一个 fd → ValueError。
        """
        def __init__(self) -> None:
            self.calls: list[tuple] = []
            self.open_fds: set[int] = set()
            self.register_raises = False

        def unregister(self, fd):
            self.calls.append(("unregister", fd))
            if fd < 0:
                raise ValueError(f"file descriptor cannot be a negative integer ({fd})")
            if fd not in self.open_fds:
                raise KeyError(fd)

        def register(self, fd, events):
            self.calls.append(("register", fd))
            if self.register_raises:
                raise ValueError("duplicate fd")
            self.open_fds.add(fd)

    def _w(fd: int, unit: str = "agent-flow.service") -> SUP.ProcWatch:
        watch = SUP.ProcWatch(unit)
        watch.fd, watch.pid = fd, os.getpid()
        return watch

    spy = _SpyPoller()
    SUP._rearm(spy, _w(-1))
    check("单元没在跑（fd<0）时一次 poller 调用都不该有",
          spy.calls == [], str(spy.calls))

    spy = _SpyPoller()
    SUP._rearm(spy, _w(7))
    check("先摘同号旧注册、再挂新的",
          spy.calls == [("unregister", 7), ("register", 7)], str(spy.calls))
    SUP._rearm(spy, _w(7))
    check("同一个 fd 再挂一次不撞号（幂等）",
          spy.calls[2:] == [("unregister", 7), ("register", 7)], str(spy.calls))

    logged: list[tuple] = []
    _old_log = SUP.log
    SUP.log = lambda m, **f: logged.append((m, f))
    try:
        spy = _SpyPoller()
        spy.register_raises = True
        SUP._rearm(spy, _w(9))
    finally:
        SUP.log = _old_log
    # fd 走的是 `log` 的字段（可 grep 的结构化那一半），不在消息文本里。
    check("挂不上必须留下话（「推进器死了没人知道」是最不该静默的失效）",
          any("挂不进 poller" in m and "agent-flow.service" in m
              and f.get("fd") == 9 for m, f in logged), str(logged))

    # 真 pidfd 走一遍：账记对了，事件也要真收得到。
    kid = _sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    fd1 = os.pidfd_open(kid.pid)
    try:
        pol = _sel.poll()
        SUP._rearm(pol, _w(fd1))
        check("进程还活着时不该有事件（负向对照）", pol.poll(0) == [], str(pol.poll(0)))
        kid.terminate()
        ev = pol.poll(3000)
        check("挂上之后退出事件收得到",
              any(f == fd1 and m & _sel.POLLIN for f, m in ev), str(ev))
        # `arm()` 的形状：只关 fd、不动 poller，号码大概率被新 pidfd 复用。
        os.close(fd1)
        fd2 = os.pidfd_open(kid.pid)      # 此刻 kid 是僵尸，号还能开
        pol2 = _sel.poll()
        SUP._rearm(pol2, _w(fd2))
        check("fd 号被复用后重新挂仍盯得住",
              any(f == fd2 and m & _sel.POLLIN for f, m in pol2.poll(1500)),
              f"fd1={fd1} fd2={fd2}（复用={fd1 == fd2}）")
        os.close(fd2)
    finally:
        kid.wait(timeout=30)

print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
