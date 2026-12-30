#!/usr/bin/env python3
"""flow 常驻循环段（自 scripts/flow.py 迁出，结构收敛 2026-12-30）。

`run --loop` 的租约/心跳/维护派发与 needs-human 闭环清理。住在
scripts/ 而非 src/apps：due/freeze_benchmark/system_status 都是
scripts 运维模块，src 反向 import 会破分层。flow.py 薄转发再导出，
名字与 patch 面不变。
"""
from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "scripts"))

from agent_stack.ports import exec as PEXEC  # noqa: E402  # 唯一执行实现
from agent_stack.ports import state as PSTATE  # noqa: E402  # 唯一状态实现


def _log(msg: str) -> None:
    from datetime import datetime
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ── 常驻模式 ────────────────────────────────────────────────
LIFE = Path(os.environ.get("AGENT_STACK_HOME") or Path.home()) / "life"
NEEDS_HUMAN = LIFE / "needs-human.jsonl"


def _escalate_failed(st, log=_log) -> int:
    """待人工清单的**闭环清理**（全自动口径 73917d1 ④：needs-human 只收授权类）。

    口径（2026-11-08 用户定）：唯一合法的"等人"是等授权（上传/发布/付费/
    动账号——由管理者巡检的授权闸写入）。判死不再是"等人"的事：failed 的
    topic 由 autonomy.retrial_tick 带缺陷清单自动重试，额度用尽则跳过续做
    或指数冷却自愈——不存在"真正转人工"的终点。

    旧版这里会把每个判死 topic 写成一行"人的决定：放回重跑/改目标/认输"
    并推送催办。实测（2026-11-10 体检）清单里 11 条 topic 早已自愈闭环，
    面板还挂着 12 条"等你决定"的旧账——承诺的出口成了假入口。

    现在唯一留下的职责：把清单里**已经闭环**（topic 相位=closed，自愈交付
    完成）的行摘掉，让面板只显示还没了结的事。判死本身不再进清单：runner
    的判死日志与事件、巡检的 watch、自主线的账本都看得见它。

    读容忍坏行，回写原子（半截清单 = 待办全丢）。
    """
    state = PSTATE.JsonState(LIFE)
    closed = {t.name for t in st.list(phase="closed")}
    active = {t.name for t in st.list() if t.phase != "legacy"}
    removed = 0

    def _clean(rows: list[dict]):
        nonlocal removed
        kept = [r for r in rows if not (
            str(r.get("topic") or "") in closed
            or (str(r.get("topic") or "") in active
                and (r.get("kind") == "exhausted-escalation"
                     or str(r.get("needs") or "").startswith("人的决定：放回重跑"))))]
        removed = len(rows) - len(kept)
        return kept if removed else None

    # update_lines：巡检的授权 escalate 与这里共享一把 flock——
    # 两进程各自"读改写"整表，后写者会把先写者的行覆盖掉。
    state.update_lines(NEEDS_HUMAN.name, _clean)
    if removed:
        log(f"  ↓ {removed} 条已闭环的旧账从待人工清单摘除"
            "（自愈交付完成，不再需要人）")
    return removed



def _topic_tally(st) -> dict:
    """从 topic 账本现算的累计。

    只在**真的推进过**之后才算，且只算账本里看得见的两格：`closed` 与
    `failed`。这两个数是账本状态本身，不是我另记一份流水——另记一份迟早和
    账本分叉，而分叉之后日报会拿着分叉的那一份汇报进度。
    """
    try:
        return {"done": len(st.list(phase="closed")),
                "fails": len(st.list(phase="failed"))}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（账本读不出就少报两格，不编数）
        _log(f"! 累计读不出（{type(exc).__name__}: {exc}）")
        return {}


def _clock_ready(deadline_s: int = 180) -> bool:
    """等 NTP 同步；最多等 deadline_s。失败不阻塞启动，只留一行日志。"""
    import time
    start = time.time()
    while time.time() - start < deadline_s:
        r = PEXEC.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            timeout=5)
        if r.rc == 0 and r.out.strip().lower() in ("yes", "true", "1"):
            return True
        time.sleep(5)
    return False


def _loop_preflight(st):
    """时钟等待、认领租约、stale attempts 恢复、孤儿 triage、考卷换届、状态卡。

    返回已认领的 lease；拿不到租约返回 None（调用方按退出码 0 结束）。
    """
    from agent_stack.ops import loopd as LOOPD
    from agent_stack.flow import quad_intervention as _QI

    # 启动时先等时钟同步。树莓派 RTC 可能是旧的：2026-11-11 实测启动时
    # 系统时间是 2026-07-28，70 秒后 chronyd 才拨正 106 天。在这段窗口里
    # 写下的 updated_at/lease 会永久落在过去，把队列排序和冷却算乱。
    if not _clock_ready():
        _log("! 时钟在 180s 内仍未同步，继续启动；时间戳已由 store 夹到 created_at")

    lease = LOOPD.acquire("flow", log=_log)
    if lease is None:
        return None

    for _topic in st.list():
        if _topic.engine_version == "quad_step_v1":
            _QI.recover_stale_attempts(st, _topic.name)

    # 重启 triage（checkpoint 最小版，2026-11-14）：推进器刚拿到租约 =
    # 本机没有任何在跑的会话。账本里 state=running 的工作流全是上一次
    # 进程被杀时留下的孤儿——不打理的话，patrol 要等 stale_running 阈值
    # 才介入，期间这些部分卡在"看起来在跑"（实测重启后恢复长尾）。
    # 拨回 pending（轮数账不动——中断的那轮已经花了，诚实），恢复交给
    # 正常管线。AGENT_STACK_NO_TRIAGE=1 关。
    if os.environ.get("AGENT_STACK_NO_TRIAGE", "0") != "1":
        try:
            from agent_stack.flow import runner as _R
            n_tri = _R.triage_orphans(st, log=_log)
            if n_tri:
                _log(f"重启 triage：{n_tri} 个孤儿 running 工作流已拨回 pending")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（triage 失败不挡启动，patrol 兜底）
            _log(f"! 重启 triage 异常：{type(exc).__name__}: {exc}")

    # 考卷换届（freeze_benchmark.refresh_if_stale）：HEAD 变了就重冻基准
    # 快照——考卷随当前代码走；"防改考卷"防的是沙盒评分场景的偷改。
    try:
        import freeze_benchmark as _FB
        if _FB.refresh_if_stale(log=_log):
            _log("基准考卷已随新 HEAD 换届")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（换届失败不挡启动，下次启动再试）
        _log(f"! 考卷换届异常：{type(exc).__name__}: {exc}")

    # 系统状态卡（2026-11-14）：让自主探索/外部 agent 读到「现在」——
    # 版本/指标/最近交付随启动刷新（due 每日再刷一道）。
    try:
        import system_status as _SS
        _SS.main()
        _log("系统状态卡已刷新（life/SYSTEM-STATUS.md）")
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（状态卡失败不挡启动）
        _log(f"! 状态卡刷新异常：{type(exc).__name__}: {exc}")

    return lease


def _make_busy_maintenance(beat, maint_last, stop, LOOPD, DUE):
    """忙时维护钩子工厂：步骤边界每 5 分钟只放行一件超期较深的维护。"""
    import time

    def _busy_maintenance():
        # 忙时维护钩子：随 run_topic 的步骤边界每 5 分钟被戳一次
        # （见 runner.Context.maintenance）。忙时只放行超期较深的那件（≥4h 或 2×节律，取小者），派发走 systemd-run 异步，不占推进器时间片。空闲路径在下面 run_once 返回之后，那边不设门槛、每轮派一件。
        # 步骤边界显式推进 progress：长 run_once（多步、每步真会话）期间靠这里证明主循环在干活，防 supervisor 45 分钟停滞判据误杀合法长轮。
        beat.beat()
        now_ts = time.monotonic()
        if now_ts - maint_last[0] < 300.0:
            return ""
        maint_last[0] = now_ts
        return LOOPD.idle_maintenance(
            due=DUE, log=_log,
            stopped=lambda: stop.is_set() or LOOPD.halted(),
            min_overdue_h=4.0)

    return _busy_maintenance


def _idle_maintenance(out, *, stop, LOOPD, DUE):
    """空闲/饥饿维护：无产出时常规派一件；有产出但维护未派出时再走 24h 饥饿保护。"""
    did = "" if out else LOOPD.idle_maintenance(
        due=DUE, log=_log,
        stopped=lambda: stop.is_set() or LOOPD.halted())
    if not did and out:
        # 饥饿保护：重试/自愈链能让推进器一天不歇（实测 2026-11-09
        # 07:47 机器重启后 17h 一件维护都没派），"只有没活才派维护"在忙系统上等于"永远不派"。忙时只放行超期超过 24h 的那件：真饿的才插队，systemd-run 异步跑，不占推进器时间片。
        did = LOOPD.idle_maintenance(
            due=DUE, log=_log,
            stopped=lambda: stop.is_set() or LOOPD.halted(),
            min_overdue_h=24.0)
    return did


def _loop(st) -> int:
    """`run --loop`：给 systemd 用的常驻循环。

    与 v2 的 conductor 是**并列**关系，不是替换——两者读同一批
    `~/topics/*/meta.json`，同时跑会把同一个 topic 各推一步、把返工计数
    互相拨快。所以第一件事是认领租约（`ops/loopd.acquire`），拿不到就退 0。
    退出码 0 是有意的：`Restart=on-failure` 不会重拉正常退出的进程，否则
    双跑会变成"每隔几秒撞一次锁"。

    睡多久（空转间隔）由统一限额面板的 `flow.tick_s` 给，**每轮重新读**，
    所以网页端改完下一轮生效。以前这个数写死在单元文件的 `--interval 60`
    里：面板上看不见它，切档也动不了它——一个调不动的数比没有这个数更糟，
    它看起来像节律，实际是常量。
    """
    import signal
    import threading
    import time
    import due as DUE
    from agent_stack.flow import runner as R
    from agent_stack.ops import loopd as LOOPD
    from agent_stack.runtime import shutdown as SHUTDOWN

    lease = _loop_preflight(st)
    if lease is None:
        return 0

    stop = threading.Event()
    sig_at: list[float] = []      # 收到停止信号的那一刻，用来量"优雅"到底优不优雅

    def _term(signum, frame):  # noqa: ARG001
        # 只置标志：信号处理器里做真事情（写盘/起会话）不安全，而且
        # "做完当前这一轮再退"才是 systemd 要的语义。
        _log(f"收到信号 {signum}，做完当前这一轮就退")
        sig_at.append(time.time())
        stop.set()
        # **同时告诉全进程"别再起会话了"**。只置本函数的 `stop` 是不够的：
        # 环（验证返工、审查返工、交接）不看这个局部变量，实测 2026-11-04
        # 08:57:59 就在收到 SIGTERM 的同一秒里又起了一条会话，主进程因此
        # 越过 TimeoutStopUSec 被 SIGKILL。见 `runtime/shutdown.py`。
        SHUTDOWN.request(f"收到信号 {signum}")

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    # 急停文件和 SIGTERM 在"别起下一个会话"这件事上是同一件事，所以把它们
    # 合成一个判定挂给全进程；下面 `run_once(should_stop=…)` 用的仍是同一个
    # lambda，两处不会各说各话。
    SHUTDOWN.install_check(lambda: stop.is_set() or LOOPD.halted())

    beat = LOOPD.Beat(loop="flow").start()
    _log(f"v3 常驻循环启动（pid={os.getpid()}，租约已认领）")
    ticks = steps = errors = 0
    # 忙时维护节流（单调钟秒，定义在 while 外：闭包每轮重建，状态不能跟着重置）。
    maint_last = [0.0]
    busy_maintenance = _make_busy_maintenance(
        beat, maint_last, stop, LOOPD, DUE)
    try:
        while not stop.is_set():
            nap = LOOPD.tick_interval()
            if LOOPD.halted():
                # 急停是"别开新活"，不是"立刻死"：正在跑的那一轮让它跑完，
                # 否则半成品会被另一个引擎当成已完成捡走。
                beat.set("halted", "急停旗在，不接活")
                _log(f"系统处于急停状态（~/life/HALTED）→ {nap}s 后再看")
                LOOPD.write_state({"stage": "halted", "topic": "",
                                   "ticks": ticks, "steps": steps,
                                   "errors": errors})
                stop.wait(nap)
                continue
            ticks += 1
            try:
                beat.set("tick", f"第 {ticks} 轮")
                beat.beat()  # 显式进度：主循环走到新一轮报告点
                # 停止探针要**一路传到编排层的边界**（见 `Context.stop`）。
                # 只在这里 `while not stop` 是不够的：一次 `run_once` 会把整条
                # topic 流程（最长 `max_steps`=80 步，每步都可能起真会话）跑完，
                # systemd 只给 120 秒——于是"优雅停止"实际总在 SIGKILL 收场。
                # 两个来源合成一个判断：SIGTERM 说"做完手上这件就退"，HALTED 说
                # "别开新活"；在步骤/波/会话边界上它们是同一件事——别起下一个会话。
                out = R.run_once(store=st, log=_log,
                                 should_stop=lambda: stop.is_set()
                                 or LOOPD.halted(),
                                 maintenance=busy_maintenance) or []
                beat.beat()  # run_once 返回 = 一轮推进完成
                steps += len(out)
                now_topic = out[0][0] if out else ""
                LOOPD.write_state({"stage": "running" if out else "idle",
                                   "topic": now_topic, "ticks": ticks,
                                   "steps": steps, "errors": errors,
                                   **_topic_tally(st)})
                # 判死是"这一步之后账本里的状态"，不是这一步的返回值——
                # 所以在这里问账本，而不是散着往 9 个判死点插播报。
                _escalate_failed(st, _log)
                # 只有**确实没活**这一支才轮到维护。理由和 v2 一样，写在这里
                # 而不是只写在 conductor 里，是因为切到 v3 之后没人抄这一行，
                # 备份/日审/队列 GC 就再也没有调用点（实测超期 63h/49h/63h）。
                # 不传 `due` 会怎样？传，且传模块本身：到期表是 scripts 里的
                # 运维账本，不该被 src 反向 import（见 ops/loopd 的说明）。
                did = _idle_maintenance(out, stop=stop, LOOPD=LOOPD, DUE=DUE)
                # 有产出立刻再来一轮（不等节律）；刚派出一件维护也立刻再看一眼
                # ——可能同时有几件到期，而一次只派一件。空转才睡。
                stop.wait(1 if (out or did) else nap)
            except Exception as exc:  # noqa: BLE001
                # 循环不能因为一轮出错就死掉——那会让整个系统停摆，
                # 而"某一轮失败"是可以重试的。
                errors += 1
                _log(f"! 本轮异常（{type(exc).__name__}: {exc}），5s 后继续")
                # **栈也要写出来**。只写类型和信息，遇到 `raise NotImplementedError`
                # 这种空消息的裸抛就只剩一行没用的字：实测 2026-11-04 06:30:59
                # journal 里是 `本轮异常（NotImplementedError: ）`——哪个角色、
                # 哪一步、谁调的都看不见，只能靠猜。截断在 1800 字：一轮里
                # 最贵的仍然是"查不出原因"。
                _log("  " + "│".join(
                    traceback.format_exc().strip().splitlines()[-14:]))
                beat.set("error", f"{type(exc).__name__}"[:120])
                beat.beat()  # 异常轮也是一轮进展（循环活着在处理）
                LOOPD.write_state({"stage": "error", "note": str(exc)[:200],
                                   "topic": "", "ticks": ticks, "steps": steps,
                                   "errors": errors})
                stop.wait(5)
    finally:
        beat.set("stopping", "收尾")
        beat.stop()
        # 放租约放在最后：先放锁、后退出，中间那段"我还活着但锁没了"会让
        # 另一个引擎合法上位，变成最坏的一种双跑。
        lease.close()
    # **把停止耗时写在日志里**：systemd 只给 TimeoutStopUSec，"优雅停止"是不是
    # 真的优雅，得有一条可查的数字，而不是靠 unit 状态没有 `result 'timeout'` 反推。
    if sig_at:
        _log(f"已退出常驻循环（租约已释放，距停止信号 "
             f"{round(time.time() - sig_at[0], 1)}s）")
    else:
        _log("已退出常驻循环（租约已释放）")
    return 0


# ── 子命令 ──────────────────────────────────────────────────
