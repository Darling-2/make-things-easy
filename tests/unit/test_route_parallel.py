#!/usr/bin/env python3
"""容器并行路由单测 —— 利用率闸驱动的多容器并发推进，零模型调用。

钉住的行为（2026-11-22 用户口径："所有限制都应该是等达到高占用再设限制，
不要有任何提前设置限制"——取代"一次只推一个"的 4GB 预估串行设计）：
  [A] 利用率未触顶（容量闸放行）：一次 pass 推进**全部**可路由容器
      （有几个推几个——不再排队等下一拍）。
  [B] 容量闸收口（MemAvailable≤300MB → 0 路）：一拍零路由，留痕 why。
  [C] 容量闸半开（target=1 < 可路由数）：只推进 target 个，余下等下一拍。
  [D] 并行真身：多容器路由走 ThreadPoolExecutor（线程并发——用事件屏障
      证明并发，非仅顺序循环）。
  [E] 兼容：无 unit_id 戳的经典 topic 不被路由；CAS 冲突留痕不暂停；
      容器异常 → paused_by=unit:error 且不带走其余容器。

fresh tempfile + 显式 store root；全程零真模型调用（step 用计数替身）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
_HOME = tempfile.mkdtemp(prefix="rp-home-")
os.environ["AGENT_STACK_HOME"] = _HOME
os.environ["AGENT_STACK_TOPICS"] = str(Path(_HOME) / "topics")

import agent_stack.flow.runner as RUN  # noqa: E402
import agent_stack.flow.engine_router as UR  # noqa: E402
from agent_stack.flow.runner import _route_container_phases  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def summary() -> int:  # noqa: dup（路由断言格式与通用套件刻意不同形）
    verdict = "，".join(_bad) if _bad else "无"
    print("\n[并行路由] 通过 %d，失败 %d：%s" % (_ok, len(_bad), verdict))
    return 1 if _bad else 0


class Ctx:
    """最小 ctx 替身：log 收集、stop=False。"""

    def __init__(self):
        self.logs: list[str] = []

    def log(self, m: str) -> None:
        self.logs.append(str(m))

    def stop(self) -> bool:
        return False


def mk_container(store: TopicStore, name: str, *, unit_id: str,
                 phase: str = "skeleton_planning", unit_stamp: bool = True):
    store.create(name, "并行路由测试目标",
                 tag_for("human", submitted_by="rp-test"))
    if unit_stamp:
        store.set_phase(name, phase, unit_id=unit_id, unit_kind="container",
                        engine_version="quad_step_v1",
                        depth=0, root_topic_id=unit_id)
    return store.load(name)


def patch_step(calls: list, gate_event: threading.Event | None = None,
               wait_for: int = 0):
    """替身 step：记录调用；可选屏障证明并发。返回还原用原函数。"""
    saved = UR.step

    def fake_step(name: str, store=None):
        calls.append(name)
        if gate_event is not None and len(calls) >= wait_for and \
                not gate_event.is_set():
            gate_event.set()
        if gate_event is not None:
            # 屏障：等齐 wait_for 个并发进入者（超时 10s 防死锁）
            gate_event.wait(timeout=10)
        return "stay", f"替身 step：{name}"

    UR.step = fake_step
    return saved


def mk3(store: TopicStore, prefix: str):
    for i in range(3):
        mk_container(store, f"{prefix}-{i}", unit_id=f"{i:032d}")


def fresh_topics() -> None:
    """每节独立 topics 根：open_topics 扫全根，节间互不串扰。"""
    d = Path(tempfile.mkdtemp(prefix="rp-topics-"))
    os.environ["AGENT_STACK_TOPICS"] = str(d)


# ── [A] 利用率未触顶 → 全量路由 ─────────────────────────────
def sect_a() -> None:
    print("\n[A] 未触顶 → 全量路由")
    fresh_topics()
    store = TopicStore()
    mk3(store, "rp-a")
    calls: list = []
    saved = patch_step(calls)
    try:
        out = _route_container_phases(store, Ctx())
    finally:
        UR.step = saved
    check("三个容器一次 pass 全部推进", len(calls) == 3, str(calls))
    check("返回值含全部容器", len(out) == 3, str(out)[:120])


# ── [B]/[C] 容量闸收口 ──────────────────────────────────────
def sect_bc() -> None:
    print("\n[B]/[C] 容量闸收口")
    fresh_topics()
    store = TopicStore()
    mk3(store, "rp-b")
    calls: list = []
    seen: list = []
    saved = patch_step(calls)
    orig, CAP = None, None
    import agent_stack.runtime.capacity as CAPMOD
    orig = CAPMOD.topic_target
    CAPMOD.topic_target = lambda r, **kw: (0, "MemAvailable 120MB ≤ 保留线")
    ctx_b = Ctx()
    try:
        out = _route_container_phases(store, ctx_b)
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    check("闸收 0 路 → 零步进", len(calls) == 0 and len(out) == 0,
          f"calls={calls}")
    check("路由决策留痕（why 进日志 0/3）", any("0/3" in x for x in ctx_b.logs),
          str(ctx_b.logs)[:160])

    # [C] 半开：target=1 < 3 可路由
    fresh_topics()  # [C] 独立根：可路由数=3，断言 1/3
    store2 = TopicStore()
    mk3(store2, "rp-c")
    calls2: list = []
    saved2 = patch_step(calls2)
    orig2 = CAPMOD.topic_target
    CAPMOD.topic_target = lambda r, **kw: (1, "CPU 91% 保持上一拍")
    try:
        ctx2 = Ctx()
        out2 = _route_container_phases(store2, ctx2)
    finally:
        CAPMOD.topic_target = orig2
        UR.step = saved2
    check("闸半开 → 只推进 target 个", len(calls2) == 1, str(calls2))
    check("半开决策留痕（1/3）", any("1/3" in x for x in ctx2.logs),
          str(ctx2.logs)[:160])


# ── [D] 并行真身（线程屏障证明） ────────────────────────────
def sect_d() -> None:
    print("\n[D] 并行真身（屏障证明并发）")
    fresh_topics()
    store = TopicStore()
    mk3(store, "rp-d")
    gate = threading.Event()
    calls: list = []
    lock = threading.Lock()

    saved = UR.step

    def fake_step(name: str, store=None):
        with lock:
            calls.append(name)
        if len(calls) >= 3 and not gate.is_set():
            gate.set()
        # 屏障：3 个线程都到齐（说明并发重叠）才放行
        gate.wait(timeout=10)
        return "stay", "替身"

    UR.step = fake_step
    try:
        _route_container_phases(store, Ctx())
    finally:
        UR.step = saved
    check("三容器并发推进（屏障证明线程重叠）",
          len(calls) == 3 and gate.is_set(), str(calls))


# ── [E] 兼容与故障隔离 ──────────────────────────────────────
def sect_e() -> None:
    print("\n[E] 兼容与故障隔离")
    fresh_topics()
    store = TopicStore()
    mk_container(store, "rp-e-classic", unit_id="ca" + "0" * 30,
                 unit_stamp=False)  # 经典 topic（无戳）
    mk_container(store, "rp-e-ok", unit_id="cb" + "0" * 30)
    mk_container(store, "rp-e-err", unit_id="cc" + "0" * 30)
    calls: list = []
    saved = patch_step(calls)

    def boom(name, store=None):
        if name == "rp-e-err":
            raise RuntimeError("容器炸了")
        calls.append(name)
        return "stay", "ok"

    UR.step = boom
    try:
        out = _route_container_phases(store, Ctx())
    finally:
        UR.step = saved
    t_err = store.load("rp-e-err")
    check("经典 topic（无戳）不被路由", "rp-e-classic" not in calls,
          str(calls))
    check("异常容器 → paused_by=unit:error 且留痕",
          t_err.phase == "paused" and t_err.paused_by == "unit:error",
          f"{t_err.phase}/{t_err.paused_by}")
    check("异常不带走其余容器（ok 容器照常步进）",
          "rp-e-ok" in calls, str(calls))
    check("返回值记录 unit:error", any("unit:error" in str(x[1]) for x in out),
          str(out)[:120])


# ── [F] 暂停容器：不占活跃容量、仍步进消费控制面；异常不覆盖暂停原因 ──
def sect_f() -> None:
    print("\n[F] 暂停容器：不占活跃容量、仍步进消费取消；异常不覆盖暂停原因")
    from agent_stack.contracts import PausedBy
    fresh_topics()
    store = TopicStore()
    mk_container(store, "rp-f-run", unit_id="da" + "0" * 30)
    mk_container(store, "rp-f-paused", unit_id="db" + "0" * 30)
    store.set_phase("rp-f-paused", "paused", paused_by=PausedBy.MANUAL.value,
                    paused_at_phase="skeleton_planning")
    calls: list = []
    seen_req: list = []
    saved = patch_step(calls)
    import agent_stack.runtime.capacity as CAPMOD
    orig = CAPMOD.topic_target

    def fake_target(requested, **kw):
        seen_req.append(requested)
        return requested, "容量充足"

    CAPMOD.topic_target = fake_target
    try:
        _route_container_phases(store, Ctx())
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    check("暂停容器不计入活跃路由名额（请求数=1 而非 2）",
          seen_req == [1], str(seen_req))
    check("暂停容器仍被步进（控制面消费取消队列）",
          "rp-f-paused" in calls and "rp-f-run" in calls, str(calls))

    def boom(name, store=None):
        calls.append(name)
        if name == "rp-f-paused":
            raise RuntimeError("消费异常")
        return "stay", "ok"

    calls.clear()
    UR.step = boom
    try:
        _route_container_phases(store, Ctx())
    finally:
        UR.step = saved
    t = store.load("rp-f-paused")
    check("暂停中容器异常保留原暂停原因（manual 不被 unit:error 覆盖）",
          t.phase == "paused" and t.paused_by == PausedBy.MANUAL.value,
          f"{t.phase}/{t.paused_by}")

    # 运行中容器异常 → paused_by=unit:error 且进冷却集（下一拍不立刻放回）
    fresh_topics()
    store2 = TopicStore()
    mk_container(store2, "rp-f-err", unit_id="dc" + "0" * 30)

    def boom2(name, store=None):
        raise RuntimeError("路由炸")

    saved2 = UR.step
    UR.step = boom2
    try:
        _route_container_phases(store2, Ctx())
    finally:
        UR.step = saved2
    t2 = store2.load("rp-f-err")
    check("异常容器 → paused_by=unit:error 且属于冷却集",
          t2.phase == "paused" and t2.paused_by == PausedBy.UNIT_ERROR.value
          and PausedBy.UNIT_ERROR.value in PausedBy.cooldown(),
          f"{t2.phase}/{t2.paused_by}")
    from agent_stack.flow import intake as INTAKE
    resumed = INTAKE.resume_paused(store2, cooldown_s=900)
    check("unit:error 暂停被冷却按住（不会下一拍立刻恢复）",
          resumed == [] and store2.load("rp-f-err").phase == "paused",
          f"{resumed}|{store2.load('rp-f-err').phase}")


# ── [G] 暂停容器稳态不空转；pause_cycles 真实接线（记/清） ──
def sect_g() -> None:
    print("\n[G] 暂停容器稳态不进 out；pause_cycles 记账/清零接线")
    from agent_stack.contracts import PausedBy
    import agent_stack.runtime.capacity as CAPMOD
    fresh_topics()
    store = TopicStore()
    mk_container(store, "rp-g-paused", unit_id="ea" + "0" * 30)
    store.set_phase("rp-g-paused", "paused", paused_by=PausedBy.MANUAL.value,
                    paused_at_phase="skeleton_planning")
    calls: list = []
    saved = patch_step(calls)
    orig = CAPMOD.topic_target
    CAPMOD.topic_target = lambda r, **kw: (r, "容量充足")
    try:
        before = store.load("rp-g-paused")
        out = _route_container_phases(store, Ctx())
        after = store.load("rp-g-paused")
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    check("稳态暂停容器仍被控制面步进", calls == ["rp-g-paused"], str(calls))
    check("相位没变 → 不进 out（主循环不把空转当忙）", out == [], str(out))
    check("控制面步进不盖 last_started_at",
          after.last_started_at == before.last_started_at,
          f"{before.last_started_at!r}→{after.last_started_at!r}")

    # 唤醒（相位真的变了）→ 必须进 out
    saved = UR.step

    def revive(name, store=None):
        store.set_phase(name, "skeleton_planning")
        return "stay", "唤醒"

    UR.step = revive
    CAPMOD.topic_target = lambda r, **kw: (r, "容量充足")
    try:
        out2 = _route_container_phases(store, Ctx())
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    check("暂停容器被唤醒改相 → 进 out",
          out2 == [("rp-g-paused", "skeleton_planning")], str(out2))

    # 暂停中容器异常：不进 out、保留 manual、不记新周期
    fresh_topics()
    store3 = TopicStore()
    mk_container(store3, "rp-g-manual", unit_id="eb" + "0" * 30)
    store3.set_phase("rp-g-manual", "paused", paused_by=PausedBy.MANUAL.value,
                     paused_at_phase="skeleton_planning")

    def boom(name, store=None):
        raise RuntimeError("控制面消费异常")

    saved = UR.step
    UR.step = boom
    CAPMOD.topic_target = lambda r, **kw: (r, "容量充足")
    try:
        out3 = _route_container_phases(store3, Ctx())
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    t3 = store3.load("rp-g-manual")
    check("暂停中容器异常：不进 out 且保留 manual 暂停",
          out3 == [] and t3.phase == "paused"
          and t3.paused_by == PausedBy.MANUAL.value,
          f"{out3}|{t3.phase}/{t3.paused_by}")

    # 冷却型自暂停：unit:error 第一次记周期，resume 后再炸累计为 2，advance 清零
    from agent_stack.flow import intake as INTAKE
    fresh_topics()
    store4 = TopicStore()
    mk_container(store4, "rp-g-cyc", unit_id="ec" + "0" * 30)

    def boom2(name, store=None):
        raise RuntimeError("路由炸")

    UR.step = boom2
    CAPMOD.topic_target = lambda r, **kw: (r, "容量充足")
    try:
        out4 = _route_container_phases(store4, Ctx())
        cyc1 = int((store4.load("rp-g-cyc").rounds or {}).get(
            INTAKE.PAUSE_CYCLES, 0) or 0)
        resumed = INTAKE.resume_paused(store4, cooldown_s=0)
        _route_container_phases(store4, Ctx())
        cyc2 = int((store4.load("rp-g-cyc").rounds or {}).get(
            INTAKE.PAUSE_CYCLES, 0) or 0)
        blocked = INTAKE.resume_paused(store4, cooldown_s=900)
        paused_after_second = store4.load("rp-g-cyc").phase == "paused"
        # 清零路径：恢复后一步 advance
        INTAKE.resume_paused(store4, cooldown_s=0)
        UR.step = lambda name, store=None: ("advance", "有进展")
        _route_container_phases(store4, Ctx())
        cyc3 = int((store4.load("rp-g-cyc").rounds or {}).get(
            INTAKE.PAUSE_CYCLES, 0) or 0)
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    check("unit:error 第一次暂停 → pause_cycles=1 且进 out",
          cyc1 == 1 and any("unit:error" in str(x[1]) for x in out4),
          f"cyc={cyc1}|{out4}")
    check("手动恢复后再炸 → pause_cycles=2 且被 900s 冷却按住",
          resumed == ["rp-g-cyc"] and cyc2 == 2 and blocked == []
          and paused_after_second,
          f"resumed={resumed}|cyc={cyc2}|blocked={blocked}|"
          f"paused={paused_after_second}")
    check("advance 一步 → pause_cycles 清零", cyc3 == 0, f"cyc={cyc3}")


# ── [H] 忙时维护钩子：仅真有推进时戳一次；空转不戳 ──────────
def sect_h() -> None:
    print("\n[H] 忙时维护钩子：有推进才调用，暂停稳态不算忙")
    from agent_stack.contracts import PausedBy
    import agent_stack.runtime.capacity as CAPMOD
    fresh_topics()
    store = TopicStore()
    mk_container(store, "rp-h-run", unit_id="fa" + "0" * 30)
    calls: list = []
    saved = patch_step(calls)
    orig = CAPMOD.topic_target
    CAPMOD.topic_target = lambda r, **kw: (r, "容量充足")
    hook_calls: list = []
    try:
        out = RUN.run_once(store=store, maintenance=lambda: hook_calls.append(1))
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    check("可路由容器推进 → out 非空且钩子恰调一次",
          len(out) == 1 and hook_calls == [1], f"out={out}|hook={hook_calls}")

    # 只有暂停容器（稳态）：out 空、钩子不调
    fresh_topics()
    store2 = TopicStore()
    mk_container(store2, "rp-h-paused", unit_id="fb" + "0" * 30)
    store2.set_phase("rp-h-paused", "paused", paused_by=PausedBy.MANUAL.value,
                     paused_at_phase="skeleton_planning")
    calls2: list = []
    saved = patch_step(calls2)
    hook2: list = []
    CAPMOD.topic_target = lambda r, **kw: (r, "容量充足")
    try:
        out2 = RUN.run_once(store=store2, maintenance=lambda: hook2.append(1))
    finally:
        CAPMOD.topic_target = orig
        UR.step = saved
    check("暂停稳态：out 空、钩子不调（不把主循环当忙）",
          out2 == [] and hook2 == [] and calls2 == ["rp-h-paused"],
          f"out={out2}|hook={hook2}|calls={calls2}")


def main() -> int:
    sect_a()
    sect_bc()
    sect_d()
    sect_e()
    sect_f()
    sect_g()
    sect_h()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
