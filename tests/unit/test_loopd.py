#!/usr/bin/env python3
"""loopd.py —— 常驻推进器的外壳：租约、急停、心跳、累计账。

这个模块是 v2 与 v3 **共用**的。它薄得很，但它管的三件事一旦两边不一致，
后果都不是"少一行日志"：

  · 心跳形状不对 / 各写各的文件 → `supervisor` 读不到心跳，把正在跑 40 分钟
    会话的推进器判成卡死并 SIGTERM。这不是假设：v2 早期真被误杀过。
  · 急停旗只有一边认 → `agent-stack halt` 之后 v3 照跑，而屏幕上写着"已急停"。
  · 两本累计账同名 → 切换引擎之后看板显示的是**上一任**的成绩，
    而那是整套报表里最难被发现的一种谎。

所以这里验的是"契约"而不是"逻辑"：形状、路径、优先级、互斥。

跨平台：只有租约那一节用文件锁（内核态），非 Linux 时那一节自行跳过并打印
原因；其余三节（心跳/账本/节律）在任何平台都真跑。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.ops import engine as EN     # noqa: E402
from agent_stack.ops import loopd as LOOPD   # noqa: E402

_ok = 0
_bad: list[str] = []
_skipped: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def skip(name: str, why: str) -> None:
    _skipped.append(name)
    print(f"  – {name}（跳过：{why}）")


tmp = Path(tempfile.mkdtemp(prefix="loopd-"))
# 所有路径都从 AGENT_STACK_HOME 现算，所以这一行决定下面每一个断言写在哪儿。
# 用**自己的**临时目录而不是聚合器给的那份：这几节会造 HALTED、心跳、账本，
# 留在共享目录里下一个测试读到的就是这里的残渣。
os.environ["AGENT_STACK_HOME"] = str(tmp)
os.environ.pop("FLOW_TICK_S", None)

print("\n[1] 心跳：supervisor 唯一认的那份文件")
hb = LOOPD.heartbeat_path()
check("心跳文件在 ~/life/heartbeat.json（与 supervisor 读的是同一个相对路径）",
      hb == tmp / "life" / "heartbeat.json", str(hb))
check("心跳文件名固定（supervisor 只认这个名字）",
      LOOPD.heartbeat_path().name == "heartbeat.json")

# 契约的另一半（读心跳的那一方）。supervisor 顶层 `import fcntl`，非 Linux
# 导不进来 —— 只把**依赖它的那两条**跳过，别让整个文件跟着跳过：形状、路径、
# 优先级这三节在哪个平台都是真代码。
try:
    import supervisor as SUP  # noqa: E402
    SUP.HEARTBEAT = hb
except ImportError as exc:
    SUP = None
    skip("supervisor 真读一遍心跳", f"导入失败（{exc}）")

if SUP:
    check("没有心跳文件时 supervisor 读出 inf（而不是 0 —— 0 会被当成'刚跳过'）",
          SUP.heartbeat_age() == float("inf"), str(SUP.heartbeat_age()))

beat = LOOPD.Beat(loop="flow")
check("write() 成功建出目录（调用方不该负责 mkdir）", beat.write() is True and hb.exists(),
      str(hb))
d = json.loads(hb.read_text(encoding="utf-8"))
check("心跳形状：ts/at/pid/loop/stage/note 六个键都在",
      {"ts", "at", "pid", "loop", "stage", "note"} <= set(d), str(sorted(d)))
check("ts 是 float 秒（supervisor 直接做减法，字符串会抛）",
      isinstance(d.get("ts"), float), type(d.get("ts")).__name__)
check("pid 是本合同进程的（supervisor 拿它判'卡死的是不是还活着'）",
      d.get("pid") == os.getpid(), str(d.get("pid")))
check("loop 记的是引擎名（切换之后要知道这份心跳是谁写的）",
      d.get("loop") == "flow", str(d.get("loop")))
if SUP:
    check("写完之后 supervisor 读出的是'刚刚'，不是 inf",
          0 <= SUP.heartbeat_age() < 60, str(SUP.heartbeat_age()))
beat.set("session", "在跑 worker 那一步")
beat.write()
d2 = json.loads(hb.read_text(encoding="utf-8"))
check("set() 之后的下一次写盘带上新的 stage/note（后台线程就是这个语义）",
      d2.get("stage") == "session" and d2.get("note") == "在跑 worker 那一步",
      json.dumps(d2, ensure_ascii=False))
beat.set("x", "长" * 500)
beat.write()
check("note 截到 200 以内（心跳是给活人一眼看完的，不是日志）",
      len(json.loads(hb.read_text(encoding="utf-8")).get("note") or "") <= 200, "")
b2 = LOOPD.Beat(loop="", every=1)
check("不传 loop 时自己问 resolve()（心跳里的 loop 不许是空串）",
      b2.loop in EN.ENGINE_UNITS, str(b2.loop))
check("every 有下限（1 秒的心跳线程在 4GB 板子上就是给自己加负载）",
      b2.every >= 5, str(b2.every))
b2.start()
check("start() 之后后台线程真的活着", b2._th is not None and b2._th.is_alive())
b2.stop()
check("stop() 之后线程退了（不能留一个 daemon 线程在收尾期写心跳）",
      b2._th is not None and not b2._th.is_alive())

print("\n[2] 累计账：换引擎 = 换本子")
LOOPD.write_state({"stage": "idle", "ticks": 3, "topic": ""}, engine="flow")
flow_book = EN.state_file("flow")
check("flow 的账落在 flow.json", flow_book.exists() and flow_book.name == "flow.json",
      str(flow_book))
check("只有一本账（单引擎没有'上一任的账'）",
      EN.state_file("flow").name == "flow.json", str(EN.state_file("flow")))
bd = json.loads(flow_book.read_text(encoding="utf-8"))
check("账里带上 at/pid/loop（运维要能判断这本账是谁、什么时候写的）",
      {"at", "pid", "loop"} <= set(bd) and bd["loop"] == "flow", json.dumps(bd, ensure_ascii=False))
check("读回来的是同一本（read_state 与 write_state 用同一个 resolve）",
      LOOPD.read_state("flow").get("ticks") == 3, str(bd.get("ticks")))
LOOPD.write_state({"stage": "running", "topic": None, "steps": 0}, engine="flow")
bd2 = json.loads(flow_book.read_text(encoding="utf-8"))
check("None 字段不落盘（'没这一步'和'这一步是空串'不是一回事，落盘会盖掉上一轮的线索）",
      "topic" not in bd2, json.dumps(bd2, ensure_ascii=False))
check("0 不算 None（真数字不许被当成'没值'丢掉）", bd2.get("steps") == 0, str(bd2.get("steps")))

print("\n[3] 节律：env > 面板 > 出厂")
from agent_stack import limits as L  # noqa: E402

_real_cfg = L.LIMITS_FILE
fake_panel = tmp / "limits.json"
# 抄一份真面板再改：`load()` 是"出厂兜底 + 文件覆盖"，所以拿一个空文件也能跑，
# 但那样验的是" merge 逻辑"而不是"面板上这一格真的会被人拨到 91"。
fake_panel.write_text((ROOT / "config" / "limits.json").read_text(encoding="utf-8"),
                      encoding="utf-8")
try:
    def put(path: str, value) -> None:
        node = json.loads(fake_panel.read_text(encoding="utf-8"))
        cur = node
        for p in path.split(".")[:-1]:
            cur = cur.setdefault(p, {})
        cur[path.split(".")[-1]] = value
        fake_panel.write_text(json.dumps(node, ensure_ascii=False), encoding="utf-8")
        L.__dict__.pop("_memo", None)

    L.LIMITS_FILE = fake_panel
    put("flow.tick_s", 91)
    check("面板动一下，v3 循环的空转间隔就动（不是单元文件里的死数字）",
          LOOPD.tick_interval() == 91, str(LOOPD.tick_interval()))
    os.environ["FLOW_TICK_S"] = "13"
    check("单元里显式写的 FLOW_TICK_S 赢过面板（和 v2 的节律同一套优先级）",
          LOOPD.tick_interval() == 13, str(LOOPD.tick_interval()))
    os.environ["FLOW_TICK_S"] = "1"
    check("1 秒被夹到下限：常驻进程不能因为一个手滑变成忙等",
          LOOPD.tick_interval() == LOOPD._MIN_TICK_S, str(LOOPD.tick_interval()))
    os.environ["FLOW_TICK_S"] = "别打诳"
    check("环境变量写成非数字 → 退回面板值而不是崩（循环挂了整个自主线就停）",
          LOOPD.tick_interval() == 91, str(LOOPD.tick_interval()))
    os.environ.pop("FLOW_TICK_S", None)
    check("面板上没有这一格时退回调用方给的默认值（不抛 KeyError）",
          LOOPD.tick_interval(knob="这一格面板里没有", default=77) == 77,
          str(LOOPD.tick_interval(knob="这一格面板里没有", default=77)))
finally:
    L.LIMITS_FILE = _real_cfg
    L.__dict__.pop("_memo", None)
    os.environ.pop("FLOW_TICK_S", None)

print("\n[4] 急停：一面旗对所有引擎成立")
flag = EN.halted()
check("急停旗路径就是 ~/life/HALTED（CLI 写的、v2 认的、v3 认的是同一个）",
      flag == tmp / "life" / "HALTED", str(flag))
check("没有旗时 halted() 为假（默认不停摆）", LOOPD.halted() is False)
flag.parent.mkdir(parents=True, exist_ok=True)
flag.write_text("{}", encoding="utf-8")
check("写了旗之后 v3 的外壳认它（不认 = `halt` 之后 v3 照跑，屏幕还说'已急停'）",
      LOOPD.halted() is True)
flag.unlink()
check("拔了旗就恢复（判断是每次现读的，不是启动时缓存的）", LOOPD.halted() is False)

print("\n[5] 租约：两个引擎抢一把锁")
if not sys.platform.startswith("linux"):
    skip("整节", "文件锁是内核态的，非 Linux 上验不出互斥；真判定在设备上跑")
else:
    lines: list[str] = []
    h1 = LOOPD.acquire("flow", log=lines.append)
    check("第一次认领拿到句柄", h1 is not None)
    check("租约文件就在 ~/life/loop.lease（跨引擎，只有这一把）",
          EN.lease_path().exists(), str(EN.lease_path()))
    h2 = LOOPD.acquire("legacy", log=lines.append)
    check("另一个引擎抢不到（这就是切错/双跑时的那道闸）", h2 is None, str(h2))
    check("拿不到时把'谁占着'说清楚（只返回 None 会让运维去查一个看不见的进程）",
          any("flow" in ln and "本实例不启动" in ln for ln in lines), " | ".join(lines))
    _at = str(EN.holder().get("at") or "")
    check("说的还有 pid 和起始时间（能直接 ps 上去核对）",
          bool(_at) and any(str(os.getpid()) in ln and _at in ln for ln in lines),
          " | ".join(lines))
    h1.close()
    h3 = LOOPD.acquire("legacy", log=lines.append)
    check("释放之后另一个引擎能上位（锁不认进程，只认打开的描述）", h3 is not None)
    check("上位之后 holder 改口（报表上'谁在开车'必须跟着换）",
          EN.holder().get("loop") == "legacy", json.dumps(EN.holder(), ensure_ascii=False))
    h3.close()

print("\n[6] flow run：单次 CLI 推进同样认急停与租约（ADR-0002）")
import argparse  # noqa: E402
import contextlib  # noqa: E402
import io  # noqa: E402

from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
# flow run 有后端可用性闸（后端缺失明确拒绝推进）：本节用 mock 推进器，
# 声明一个真实可执行的 CLI 后端，避免在无 Hermes 的机器上被闸拦下。
os.environ["HERMES_BIN"] = sys.executable
import flow as FLOW  # noqa: E402
import agent_stack.flow.runner as RUN  # noqa: E402
import agent_stack.flow.quad_runner as QRUN  # noqa: E402

_st = TopicStore()
_st.create("classic-legacy", "旧目标", tag_for("human", submitted_by="cli"))
_st.create("quad-demo", "Quad 目标", tag_for("human", submitted_by="cli"))
_st.set_phase("quad-demo", "received", engine_version="quad_step_v1",
              unit_id="a" * 32)


def _run_cli(topic="", steps=0):
    ns = argparse.Namespace(loop=False, topic=topic, steps=steps)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = FLOW.cmd_run(ns)
    lines = [x for x in buf.getvalue().splitlines() if x.strip()]
    try:
        payload = json.loads(lines[-1])
    except Exception:  # noqa: BLE001  # noqa: swallow（诊断用：解析失败时保留原文供断言看）
        payload = {"_raw": buf.getvalue()}
    return rc, payload, buf.getvalue()


_calls: list[str] = []
_real_run = RUN.run_once
_real_qrun = QRUN.run_once


def _spy(name, ret):
    def _f(*a, **kw):
        _calls.append(name)
        return ret
    return _f


try:
    # ① 急停旗在 → 单次 run / run --topic 都拒，且拒绝发生在推进之前
    flag = EN.halted()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("{}", encoding="utf-8")
    RUN.run_once = _spy("run_once", [])
    QRUN.run_once = _spy("quad_run_once", {})
    rc, payload, _ = _run_cli()
    check("急停旗在 → flow run 拒绝（rc=1，ok=False，why 说明急停）",
          rc == 1 and payload.get("ok") is False
          and "急停" in str(payload.get("why")),
          json.dumps(payload, ensure_ascii=False))
    rc2, payload2, _ = _run_cli(topic="quad-demo", steps=1)
    check("急停旗在 → flow run --topic 也拒绝",
          rc2 == 1 and payload2.get("ok") is False
          and "急停" in str(payload2.get("why")),
          json.dumps(payload2, ensure_ascii=False))
    check("急停拒绝前没调用任何推进器", _calls == [], str(_calls))
    flag.unlink()

    # ② legacy topic → 显式退役说明（不是已删 R.run_topic 的 AttributeError）
    rc, payload, raw = _run_cli(topic="classic-legacy")
    check("legacy topic → 显式退役说明（不是 AttributeError）",
          rc == 1 and payload.get("ok") is False
          and "legacy" in str(payload.get("why"))
          and "AttributeError" not in raw,
          raw[-200:])

    # ③ 租约被占（常驻循环在开车）→ 单次推进让路
    _held = LOOPD.acquire("flow", log=lambda m: None)
    check("（前置）测试进程占住租约", _held is not None)
    try:
        rc, payload, _ = _run_cli()
        check("租约被占 → flow run 拒绝（rc=1，ok=False）",
              rc == 1 and payload.get("ok") is False
              and "已有推进器在开车" in str(payload.get("why")),
              json.dumps(payload, ensure_ascii=False))
        rc2, payload2, _ = _run_cli(topic="quad-demo")
        check("租约被占 → flow run --topic 也拒绝",
              rc2 == 1 and payload2.get("ok") is False
              and "已有推进器在开车" in str(payload2.get("why")),
              json.dumps(payload2, ensure_ascii=False))
        check("租约拒绝前没调用任何推进器", _calls == [], str(_calls))
    finally:
        _held.close()

    # ④ 单次推进期间持有租约、返回后释放；输出与原来一致
    _lease_seen: list = []

    def _fake_run_once(**kw):
        _lease_seen.append(LOOPD.acquire("probe", log=lambda m: None))
        return [("t1", "closed")]

    RUN.run_once = _fake_run_once
    rc, payload, _ = _run_cli()
    check("无主时可单次推进（rc=0，输出 topic/phase 列表）",
          rc == 0 and payload == [{"topic": "t1", "phase": "closed"}],
          json.dumps(payload, ensure_ascii=False))
    check("推进期间租约在自己手里（别人抢不到）",
          _lease_seen and _lease_seen[0] is None, str(_lease_seen))
    _probe = LOOPD.acquire("probe", log=lambda m: None)
    check("推进结束后租约已释放（不把锁带走）", _probe is not None)
    if _probe:
        _probe.close()

    # ⑤ --topic quad：走 quad_runner.run_once，租约同样持有并释放
    _q_seen: list = []

    def _fake_qrun(topic, *, max_steps=80, topics=None, ctx=None):
        _q_seen.append((topic, max_steps, topics is not None
                        and topics.exists("quad-demo")))
        _lease_seen.append(LOOPD.acquire("probe", log=lambda m: None))
        return {"steps": 1}

    _lease_seen.clear()
    QRUN.run_once = _fake_qrun
    rc, payload, raw = _run_cli(topic="quad-demo", steps=3)
    check("--topic quad 走 quad_runner.run_once（max_steps=3、topics 透传）",
          rc == 0 and _q_seen == [("quad-demo", 3, True)]
          and payload.get("topic") == "quad-demo"
          and payload.get("phase") == "received",
          f"{_q_seen}｜{raw[-200:]}")
    check("--topic 推进期间同样持有租约",
          _lease_seen and _lease_seen[-1] is None, str(_lease_seen))
    _probe = LOOPD.acquire("probe", log=lambda m: None)
    check("--topic 推进结束后租约已释放", _probe is not None)
    if _probe:
        _probe.close()
finally:
    RUN.run_once = _real_run
    QRUN.run_once = _real_qrun

print("\n[7] 进度心跳：心跳新鲜但主循环没进展 = 死锁")
import time as _time  # noqa: E402

bp = LOOPD.Beat(path=tmp / "life" / "hb-progress.json", loop="flow")
bp.set("tick", "第 1 轮")
bp.write()
dp = json.loads((tmp / "life" / "hb-progress.json").read_text(encoding="utf-8"))
check("心跳带 progress/boot_id/mono/progress_mono",
      {"progress", "boot_id", "mono", "progress_mono", "progress_at"} <= set(dp)
      and dp["progress"] >= 1, str(sorted(dp)))
p0 = dp["progress"]
bp.set("tick", "第 1 轮")  # 同 stage 同 note：不推进
bp.write()
dp = json.loads((tmp / "life" / "hb-progress.json").read_text(encoding="utf-8"))
check("同 stage/note 重复 set 不推进 progress（急停等待不伪造进展）",
      dp["progress"] == p0, str(dp["progress"]))
check("beat() 自增、beat(n) 设计数",
      bp.beat() == p0 + 1 and bp.beat(100) == 100 and bp.progress() == 101)

if SUP:
    # 单调钟是开机秒数：CI runner / 刚重启的机器 uptime 常 <1h，
    # 用真 monotonic 构造 now-3600 会得到负数（坏数据口径），
    # 判据正确地退到 watch 观察、stall=0 —— 用例却以为在验停滞。
    # heartbeat_verdict 是纯函数，合成一个足够大的单调钟基准即可，
    # 与机器 uptime 解耦（2026-12-22 CI 红的真因）。
    now_m, now_w = 100_000.0, _time.time()
    fresh = {"ts": now_w, "mono": now_m, "pid": os.getpid(),
             "stage": "tick", "progress": 7, "boot_id": "b1",
             "progress_mono": now_m - 3600}
    v = SUP.heartbeat_verdict(fresh, now_mono=now_m, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("心跳新鲜但 progress 停滞超阈值 → 判死锁",
          v["stuck"] and v["reason"] == "progress-stalled"
          and v["stall_s"] >= 3600, str(v))
    moving = {**fresh, "progress_mono": now_m - 10}
    v = SUP.heartbeat_verdict(moving, now_mono=now_m, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("progress 在动 → 不判卡死", not v["stuck"], str(v))
    halted_hb = {**fresh, "stage": "halted"}
    v = SUP.heartbeat_verdict(halted_hb, now_mono=now_m, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("急停 stage 豁免 progress 判据（主动不接活不是死锁）",
          not v["stuck"] and v["reason"].startswith("stage-exempt"), str(v))
    legacy = {"ts": now_w, "pid": os.getpid(), "stage": "tick"}
    v = SUP.heartbeat_verdict(legacy, now_mono=now_m, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("旧格式心跳降级旧判据并明示 legacy",
          v["legacy"] and not v["stuck"], str(v))
    legacy_old = {"ts": now_w - 3600, "pid": os.getpid(), "stage": "tick"}
    v = SUP.heartbeat_verdict(legacy_old, now_mono=now_m, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("旧格式心跳停了照样判卡死",
          v["stuck"] and v["reason"] == "heartbeat-stopped", str(v))
    jumped = {**moving, "ts": now_w - 86400}  # 墙钟前跳一天，mono 正常
    v = SUP.heartbeat_verdict(jumped, now_mono=now_m, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("墙钟跳变不误杀（单调钟判据）", not v["stuck"], str(v))
    early = {**fresh, "mono": 3600.0, "progress_mono": 0.0}
    v = SUP.heartbeat_verdict(early, now_mono=3600.0, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("开机早期 progress_mono=0 是合法单调钟，停滞照样判",
          v["stuck"] and v["reason"] == "progress-stalled", str(v))
    corrupt = {**fresh, "progress_mono": -5.0}
    v = SUP.heartbeat_verdict(corrupt, now_mono=now_m, now_wall=now_w,
                              stuck_s=2700, watch={})
    check("progress_mono 负数（坏数据/重启残留）退 watch 观察，不立即误杀",
          not v["stuck"] and v["stall_s"] == 0, str(v))
else:
    skip("supervisor progress 判据", "supervisor 导入失败")

print("\n[8] 账本轮转：超限 rename 旧代、新行进新文件")
from agent_stack.ops import ledger_rotate as ROT  # noqa: E402

ev = tmp / "life" / "events.jsonl"
ev.parent.mkdir(parents=True, exist_ok=True)
ev.write_text('{"event": "old"}\n' + "x" * 3000 + "\n", encoding="utf-8")
check("未超限不轮转", ROT.rotate_if_big(ev, limit=10_000, keep=2) is False)
check("超限轮转且旧代保留",
      ROT.rotate_if_big(ev, limit=1024, keep=2) is True
      and (tmp / "life" / "events.jsonl.1").exists()
      and ev.exists() and ev.stat().st_size == 0)
with open(ev, "a", encoding="utf-8") as fh:
    fh.write('{"event": "new"}\n')
gens = ROT.generations(ev)
check("轮转后新行进新文件、多代可枚举（旧→新）",
      gens[-1] == ev and "new" in ev.read_text(encoding="utf-8")
      and len(gens) >= 2, str(gens))
ev.write_text("y" * 3000, encoding="utf-8")
ROT.rotate_if_big(ev, limit=1024, keep=2)
ev.write_text("z" * 3000, encoding="utf-8")
ROT.rotate_if_big(ev, limit=1024, keep=2)
check("保留代数封顶（keep=2 时无 .3）",
      not (tmp / "life" / "events.jsonl.3").exists())

print("\n" + "=" * 52)
print(f"通过 {_ok} / 失败 {len(_bad)} / 跳过 {len(_skipped)}")
for n in _skipped:
    print(f"  – {n}")
if _bad:
    print("失败项：" + "；".join(_bad))
    sys.exit(1)
print("test_loopd 通过")
