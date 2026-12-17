#!/usr/bin/env python3
"""B2/U1 状态层单测 —— transition CAS + roster，零模型调用、fresh tempfile。

钉住的行为（B2 任务书 §3 U1 / §5 U1，修订版 R5/B2）：
  [A] 枚举词表安全：7 个新容器相位 + 2 个新单元角色态**只追加**——
      PHASE_ORDER / TERMINAL_PHASES / WorkstreamState.terminal() 一字不动，
      新值不在其中（新相位不是终态，由 round2 unit_runner 消费）
  [B] transition_topic：成功（phase+rev+updated_at+extra 合并）/
      expected 不符 → StoreConflictError（信息含期望与实际）/
      to_phase 非法 → ValueError（R5：拒任意字符串）/
      未知 extra 键 → ValueError（写者从严）/ topic 不存在 → KeyError
  [C] transition_workstream：同款 CAS，返回经 from_dict 构造的
      Workstream 对象；新角色态 exploring 可合法转移
  [D] roster：形状校验拒违规 / unit_id 重复幂等 / join_set 排序稳定
      （乱序输入 → (order_key, created_seq, unit_id) 确定输出）/
      retire 留痕不删除 + superseded_by / 不存在 → KeyError /
      join_set 不含 retired 与非 required
  [E] 并发 CAS：两 subprocess 同时 transition 同 topic 同 expected
      → 恰一成功一冲突（3 轮；复用 B1 崩溃测试的 subprocess 模式）
  [F] legacy 兜底：7 个新相位经 runner.step() 一律 DONE 不推进、
      不抛异常（runner.py:1450-1464——新枚举值对旧 runner 零影响）

并发注入用 go 文件放行 + 双 Popen（同 test_blackboard.py §J 的模式）；
时间用 ports.clock.FakeClock 注入，updated_at 断言不 sleep、可复现。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
os.environ["AGENT_STACK_HOME"] = tempfile.mkdtemp(prefix="u1-home-")

from agent_stack.contracts import (  # noqa: E402
    FlowAction, PHASE_ORDER, TERMINAL_PHASES, TopicPhase, TopicTag,
    Workstream, WorkstreamState,
)
from agent_stack.ports import clock as CLOCK  # noqa: E402
from agent_stack.store.topic import (  # noqa: E402
    StoreConflictError, TopicStore, tag_for,
)

# 时间注入：全程 FakeClock（子进程 driver 是独立解释器，用真实时钟无妨）。
FAKE = CLOCK.FakeClock(start=datetime(2026, 11, 17, 8, 0, 0))
CLOCK.set_default(FAKE)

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


def expect_raises(exc, fn, name: str) -> None:
    try:
        fn()
    except exc as e:
        check(name, True)
        return
    except Exception as e:  # noqa: BLE001
        check(name, False, f"抛了 {type(e).__name__}: {e}")
        return
    check(name, False, "没有抛异常")


def fresh(prefix: str = "u1-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def read_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def write_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def entry(uid, kind="workstream", req=True, key="01", seq=1):
    return {"unit_id": uid, "unit_kind": kind, "required_for_join": req,
            "order_key": key, "created_seq": seq}


NEW_PHASES = ("skeleton_planning", "expanding", "research_dispatching",
              "interface_refining", "execution_dispatching", "merged_verify",
              "tail_planning")
NEW_STATES = ("exploring", "explorer_check")

# ════════════════════ §A 枚举词表安全（只增不改）════════════════════
print("\n—— §A 枚举追加：新值存在，PHASE_ORDER/TERMINAL_PHASES/terminal 不动 ——")
phase_values = {x.value for x in TopicPhase}
check("7 个新容器相位全部存在", set(NEW_PHASES) <= phase_values,
      str(phase_values))
state_values = {x.value for x in WorkstreamState}
check("2 个新单元角色态全部存在", set(NEW_STATES) <= state_values)
check("PHASE_ORDER 仍是经典 10 相位、一字未动",
      tuple(x.value for x in PHASE_ORDER)
      == ("received", "tagged", "discovering", "planning", "dispatched",
          "running", "assembling", "merging", "final_review", "closed"),
      str([x.value for x in PHASE_ORDER]))
check("TERMINAL_PHASES 仍是 4 值",
      TERMINAL_PHASES == {"closed", "failed", "quarantined", "legacy"},
      str(TERMINAL_PHASES))
check("新相位不进 PHASE_ORDER",
      not (set(NEW_PHASES) & {x.value for x in PHASE_ORDER}))
check("新相位不进 TERMINAL_PHASES（不是终态，round2 unit_runner 消费）",
      not (set(NEW_PHASES) & TERMINAL_PHASES))
check("新角色态不进 terminal()（不是终态）",
      not (set(NEW_STATES) & WorkstreamState.terminal()),
      str(WorkstreamState.terminal()))
check("WorkstreamState.successful() 不变",
      WorkstreamState.successful() == {"succeeded"})
check("经典相位值无一丢失",
      {"received", "planning", "running", "assembling", "merging",
       "final_review", "closed", "paused", "failed", "quarantined",
       "legacy"} <= phase_values)

# ════════════════════ §B transition_topic CAS ════════════════════
print("\n—— §B transition_topic：CAS 成功 / 冲突 / 非法值 / extra 从严 ——")
tmp = fresh()
st = TopicStore(tmp)
st.create("cas-t", "做一条 B2 容器", tag_for("human"))
T0 = st.load("cas-t").created_at
check("创建后 rev=0（B0b 字段默认）", st.load("cas-t").rev == 0)
FAKE.advance(3600)  # FakeClock：把钟拨快 1h，updated_at 可断言

meta = st.transition_topic("cas-t", "received", TopicPhase.PLANNING.value)
check("转移成功：phase=planning", meta["phase"] == "planning", str(meta.get("phase")))
check("rev 首次真实递增 → 1", int(meta.get("rev") or 0) == 1,
      str(meta.get("rev")))
check("updated_at 已刷新（FakeClock +1h）",
      meta.get("updated_at") == "2026-11-17 09:00:00"
      and meta["updated_at"] > T0, f"{meta.get('updated_at')} vs {T0}")
check("磁盘上的 meta.json 同步（load 读回一致）",
      st.load("cas-t").phase == "planning" and st.load("cas-t").rev == 1)

meta2 = st.transition_topic("cas-t", "planning", "skeleton_planning",
                            unit_id="root-1", depth=2)
check("新相位值可作合法 to_phase", meta2["phase"] == "skeleton_planning")
check("rev 累计到 2", meta2["rev"] == 2)
check("extra 合并进契约字段",
      meta2.get("unit_id") == "root-1" and meta2.get("depth") == 2,
      str((meta2.get("unit_id"), meta2.get("depth"))))
check("None 值 extra 跳过不写",
      st.transition_topic("cas-t", "skeleton_planning", "expanding",
                          final_commit=None).get("final_commit", "") == "")

expect_raises(StoreConflictError,
              lambda: st.transition_topic("cas-t", "received", "planning"),
              "expected 不符 → StoreConflictError")
try:
    st.transition_topic("cas-t", "received", "planning")
except StoreConflictError as e:
    msg = str(e)
    check("冲突信息含期望与实际",
          "received" in msg and "expanding" in msg, msg)
check("冲突后账本未被覆盖（rev/phase 不动）",
      st.load("cas-t").rev == 3 and st.load("cas-t").phase == "expanding")
expect_raises(ValueError,
              lambda: st.transition_topic("cas-t", "expanding", "not-a-phase"),
              "to_phase 非法 → ValueError（R5 拒任意字符串）")
expect_raises(ValueError,
              lambda: st.transition_topic("cas-t", "expanding", "expanding",
                                          bogus_key=1),
              "extra 未知键 → ValueError（写者从严）")
expect_raises(KeyError,
              lambda: st.transition_topic("no-such-topic", "received", "planning"),
              "topic 不存在 → KeyError（拒绝凭空转移）")

# ════════════════════ §C transition_workstream CAS ════════════════════
print("\n—— §C transition_workstream：CAS + from_dict 对象 + 新角色态 ——")
tmp = fresh()
stw = TopicStore(tmp)
stw.create("cas-w", "带工作流的 topic", tag_for("human"))
stw.save_workstreams("cas-w", [
    Workstream(id="p1", topic="cas-w", part="写 A", goal="a",
               write_set=["a.md"], verify_commands=["test -s a.md"]),
    Workstream(id="p2", topic="cas-w", part="探 B", goal="b",
               write_set=["b.md"], verify_commands=["test -s b.md"]),
])
ws = stw.transition_workstream("cas-w", "p1", "pending", "running",
                               dispatch_id="d-001")
check("返回 Workstream 对象（from_dict 构造）", isinstance(ws, Workstream))
check("state=running 且 rev=1",
      ws.state == "running" and ws.rev == 1, f"{ws.state}/{ws.rev}")
check("extra 合并：dispatch_id 留痕", ws.dispatch_id == "d-001")
check("其他工作流不受影响",
      stw.load_workstreams("cas-w")[1].state == "pending"
      and stw.load_workstreams("cas-w")[1].rev == 0)

ws2 = stw.transition_workstream("cas-w", "p2", "pending",
                                WorkstreamState.EXPLORING.value)
check("新角色态 exploring 合法转移",
      ws2.state == "exploring" and ws2.rev == 1, f"{ws2.state}/{ws2.rev}")
ws2b = stw.transition_workstream("cas-w", "p2", "exploring", "explorer_check")
check("exploring → explorer_check 连续转移",
      ws2b.state == "explorer_check" and ws2b.rev == 2)

expect_raises(StoreConflictError,
              lambda: stw.transition_workstream("cas-w", "p1", "pending",
                                                "verifying"),
              "expected 不符 → StoreConflictError")
try:
    stw.transition_workstream("cas-w", "p1", "pending", "verifying")
except StoreConflictError as e:
    check("冲突信息含期望与实际",
          "pending" in str(e) and "running" in str(e), str(e))
expect_raises(ValueError,
              lambda: stw.transition_workstream("cas-w", "p1", "running",
                                                "flying"),
              "to_state 非法 → ValueError")
expect_raises(ValueError,
              lambda: stw.transition_workstream("cas-w", "p1", "running",
                                                "verifying", nope=1),
              "extra 未知键 → ValueError")
expect_raises(KeyError,
              lambda: stw.transition_workstream("cas-w", "ghost", "pending",
                                                "running"),
              "ws 不存在 → KeyError（不静默创建）")

# ════════════════════ §D roster：入册/幂等/加入集/退役 ════════════════════
print("\n—— §D roster：形状校验 / 幂等 / 排序稳定 / retire 留痕不删除 ——")
tmp = fresh()
str_ = TopicStore(tmp)
str_.create("roster-t", "容器名册", tag_for("human"))
str_.roster_add("roster-t", entry("u3", key="02", seq=1))
str_.roster_add("roster-t", entry("u1", key="01", seq=2))
str_.roster_add("roster-t", entry("u2", key="01", seq=1))
str_.roster_add("roster-t", entry("ub", key="01", seq=5))
str_.roster_add("roster-t", entry("ua", key="01", seq=5))
str_.roster_add("roster-t", entry("opt", kind="topic", req=False, key="00", seq=0))
check("6 条全部入册", len(str_.load("roster-t").roster) == 6)

before_any = str_.roster_join_set("roster-t")
check("乱序输入 → (order_key,created_seq,unit_id) 确定输出",
      [x["unit_id"] for x in before_any] == ["u2", "u1", "ua", "ub", "u3"],
      str([x["unit_id"] for x in before_any]))
check("两次调用结果稳定", str_.roster_join_set("roster-t") == before_any)
check("非 required 不进加入集", "opt" not in {x["unit_id"] for x in before_any})
check("join_set 返回 dict 列表且键完整",
      all(set(x) == {"unit_id", "unit_kind", "required_for_join",
                     "order_key", "created_seq"} for x in before_any))

str_.roster_add("roster-t", entry("u2", key="zzz"))  # 同 id 异字段
check("unit_id 重复 → 幂等（条数不变）",
      len(str_.load("roster-t").roster) == 6)
check("幂等保留首次字段（不被后写覆盖）",
      [x for x in str_.load("roster-t").roster
       if x["unit_id"] == "u2"][0]["order_key"] == "01")

str_.roster_retire("roster-t", "u1", superseded_by="u2")
roster_rows = {x["unit_id"]: x for x in str_.load("roster-t").roster}
check("retire 不删除（名册仍是 6 条）", len(roster_rows) == 6)
check("retired=True 留痕",
      roster_rows["u1"].get("retired") is True, str(roster_rows["u1"]))
check("superseded_by 留痕", roster_rows["u1"].get("superseded_by") == "u2")
after = str_.roster_join_set("roster-t")
check("join_set 不含 retired",
      [x["unit_id"] for x in after] == ["u2", "ua", "ub", "u3"],
      str([x["unit_id"] for x in after]))

expect_raises(KeyError,
              lambda: str_.roster_retire("roster-t", "ghost"),
              "retire 不存在的 unit_id → KeyError")
expect_raises(KeyError,
              lambda: str_.roster_add("no-such-topic", entry("x")),
              "roster_add 到不存在的 topic → KeyError")
expect_raises(ValueError,
              lambda: str_.roster_add("roster-t", {"unit_id": "x"}),
              "entry 缺键 → ValueError")
expect_raises(ValueError,
              lambda: str_.roster_add(
                  "roster-t", dict(entry("x"), surprise=1)),
              "entry 未知键 → ValueError")
expect_raises(ValueError,
              lambda: str_.roster_add("roster-t", entry("x", kind="person")),
              "unit_kind 越词表 → ValueError")
expect_raises(ValueError,
              lambda: str_.roster_add(
                  "roster-t", dict(entry("x"), required_for_join="yes")),
              "required_for_join 非 bool → ValueError")
expect_raises(ValueError,
              lambda: str_.roster_add(
                  "roster-t", dict(entry("x"), created_seq=True)),
              "created_seq=bool（int 子类）→ ValueError")
expect_raises(ValueError,
              lambda: str_.roster_add("roster-t", entry("   ")),
              "unit_id 空白 → ValueError")

# ════════════════ §E 并发 CAS：双 subprocess 恰一成功一冲突 ════════════════
print("\n—— §E 并发 CAS：2 进程 × 3 轮，同 expected 同 to ——")
CAS_DRIVER = '''\
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
os.environ["AGENT_STACK_TEST"] = "1"
go = Path(cfg["go"])
t0 = time.time()
while not go.exists():
    if time.time() - t0 > 30:
        sys.exit("go 超时：主进程没有放行")
    time.sleep(0.005)
from agent_stack.store.topic import TopicStore, StoreConflictError
st = TopicStore(cfg["root"])
out = {"ok": False, "conflict": False, "err": "", "rev": -1, "phase": ""}
try:
    meta = st.transition_topic(cfg["name"], cfg["expected"], cfg["to"])
    out["ok"] = True
    out["rev"] = int(meta.get("rev") or 0)
    out["phase"] = str(meta.get("phase") or "")
except StoreConflictError as e:
    out["conflict"] = True
    out["err"] = str(e)
except Exception as e:
    out["err"] = type(e).__name__ + ": " + str(e)
Path(cfg["out"]).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
'''
SRC = str(ROOT / "src")
drv = fresh("u1drv-") / "cas_driver.py"
drv.write_text(CAS_DRIVER, encoding="utf-8")

for rnd in (1, 2, 3):
    tmp = fresh("u1race-")
    stq = TopicStore(tmp)
    name = f"race-r{rnd}"
    stq.create(name, "并发目标", tag_for("human"))
    go = tmp / "go"
    cfgs, procs = [], []
    for w in ("wa", "wb"):
        cfg = tmp / f"cfg-{w}.json"
        write_json(cfg, {"root": str(tmp), "name": name,
                         "expected": TopicPhase.RECEIVED.value,
                         "to": TopicPhase.PLANNING.value,
                         "go": str(go), "out": str(tmp / f"out-{w}.json")})
        cfgs.append(cfg)
        procs.append(subprocess.Popen(
            [sys.executable, str(drv), SRC, str(cfg)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ)))
    go.write_text("go", encoding="utf-8")
    outs = [p.communicate() for p in procs]
    check(f"[r{rnd}] 双进程正常退出", all(p.returncode == 0 for p in procs),
          "; ".join((o[1] or "")[:160] for o in outs))
    ra = read_json(tmp / "out-wa.json")
    rb = read_json(tmp / "out-wb.json")
    check(f"[r{rnd}] 恰一成功一冲突",
          sorted([ra["ok"], rb["ok"]]) == [False, True],
          f"wa={ra} wb={rb}")
    loser = ra if rb["ok"] else rb
    check(f"[r{rnd}] 败者收到 StoreConflictError（含期望/实际）",
          loser["conflict"] and "received" in loser["err"]
          and "planning" in loser["err"], loser["err"][:160])
    final = read_json(tmp / name / "meta.json")
    check(f"[r{rnd}] rev 恰为 1（不双计）", int(final.get("rev") or 0) == 1,
          str(final.get("rev")))
    check(f"[r{rnd}] phase 恰为 planning", final.get("phase") == "planning")

# ════════════════════ §F legacy 兜底（经典机已拆除，钉现状）════════════════════
print("\n—— §F 经典机已拆除：runner 不再有相位机可漏 ——")
from agent_stack.flow import runner as RUNNER  # noqa: E402

check("runner.HANDLERS 不存在（经典机整体拆除，见 _deprecated）",
      not hasattr(RUNNER, "HANDLERS"), "")
check("runner.step 不存在（经典驱动随机走）",
      not hasattr(RUNNER, "step"), "")
check("run_once 仍在（容器驱动核心）",
      callable(getattr(RUNNER, "run_once", None)), "")
check("_route_container_phases 仍在（容器头部路由）",
      callable(getattr(RUNNER, "_route_container_phases", None)), "")
# （legacy/bad-phase 直驱断言已随经典机退役——runner 再无可驱动的相位机。）

# ════════════════════════════════ 汇总 ══════════════════════════════════
print(f"\n通过 {_ok} 项断言，失败 {len(_bad)}。")
if _bad:
    print("失败项：")
    for name in _bad:
        print(f"  - {name}")
sys.exit(1 if _bad else 0)
