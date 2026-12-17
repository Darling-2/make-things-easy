#!/usr/bin/env python3
"""活闸门移植钉子（2026-11-19 深度升级）：经典机拆除后，四个仍活着的闸
从经典场景套件里移植出来，用容器时代的最小夹具重新钉住。

运行：python3 tests/unit/test_live_gates.py
  [A] limits 四表一致（DEFAULTS ⇔ balanced 预设 ⇔ SAFE_FALLBACK ⇔ overlay
      ⇔ RANGE/LABELS/FLOORS 可见可校验 + 外壳旋钮接线）——出自 test_flow_budget
  [B] frozen_match 匹配形状 + check_plan 冻结拦截（纯函数，autonomy 复检
      仍在消费）——出自 test_frozen_gate
  [C] runtime/shutdown 单一停止答案（旗/原因/外部条件/自炸不静默）——
      出自 test_graceful_stop
  [D] 生产者血统契约（model 字段进得了账本出得来 + _res 装配点）——
      出自 test_auditor_independence
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

os.environ.setdefault("AGENT_STACK_TEST", "1")

from _fixtures import FakeClock  # noqa: E402

_ok, _bad = 0, []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


tmp = Path(tempfile.mkdtemp(prefix="live-gates-"))

# ═══ [A] limits 四表一致 ═══════════════════════════════════
print("\n[A] DEFAULTS 与面板是同一张表（不是三份各写一份的数字）")
import agent_stack.limits as L  # noqa: E402
from agent_stack.flow import runner as R  # noqa: E402
from agent_stack.ops import loopd  # noqa: E402

LOOP_KNOBS = {"tick_s"}
flow_rows = {k.split(".", 1)[1]: v
             for k, v in L.PRESETS["balanced"]["values"].items()
             if k.startswith("flow.")}
check("balanced 预设覆盖 flow 的每一行（不多不少）",
      set(flow_rows) == set(R.DEFAULTS) | LOOP_KNOBS,
      f"预设 {sorted(flow_rows)}｜DEFAULTS {sorted(R.DEFAULTS)}")
check("balanced 预设与 DEFAULTS 逐行相等",
      {k: v for k, v in flow_rows.items() if k not in LOOP_KNOBS}
      == dict(R.DEFAULTS), "")
check("面板读不到时的兜底也等于 DEFAULTS（tick_s 外壳豁免）",
      {k: v for k, v in (L.SAFE_FALLBACK.get("flow") or {}).items()
       if k not in LOOP_KNOBS} == dict(R.DEFAULTS),
      str(L.SAFE_FALLBACK.get("flow")))
check("overlay_flow 的键就是 DEFAULTS 的键",
      set(L.overlay_flow()) == set(R.DEFAULTS),
      f"{sorted(L.overlay_flow())}")
unseen = [k for k in R.DEFAULTS
          if f"flow.{k}" not in L.RANGE or f"flow.{k}" not in L.LABELS]
check("DEFAULTS 每一行在面板上可见且可校验", not unseen, str(unseen))
_sig = inspect.signature(loopd.tick_interval)
check("外壳旋钮有唯一消费者且在循环外壳",
      all(f"flow.{k}" == _sig.parameters["knob"].default for k in LOOP_KNOBS)
      and loopd.tick_interval.__module__ == "agent_stack.ops.loopd", "")
check("出厂默认=balanced 预设那个数",
      all(_sig.parameters["default"].default == flow_rows[k]
          for k in LOOP_KNOBS), "")

# ═══ [B] frozen_match 匹配形状 ═════════════════════════════
print("\n[B] frozen_match 匹配形状 + check_plan 冻结拦截")
from agent_stack.flow import plan_check as PC  # noqa: E402

FROZEN_LIST = ["config/frozen.json", ".git/hooks/**",
               "src/agent_stack/contracts/**"]
check("精确路径命中",
      PC.frozen_match(["config/frozen.json"], FROZEN_LIST)
      == ["config/frozen.json"])
check("子树 glob 跨目录",
      PC.frozen_match(["src/agent_stack/contracts/base.py"], FROZEN_LIST)
      == ["src/agent_stack/contracts/base.py"])
check("git 钩子命中",
      PC.frozen_match([".git/hooks/pre-commit"], FROZEN_LIST)
      == [".git/hooks/pre-commit"])
check("./ 前缀归一后仍命中",
      PC.frozen_match(["./config/frozen.json"], FROZEN_LIST)
      == ["config/frozen.json"])
check("清单外路径不误伤", PC.frozen_match(["docs/readme.md"], FROZEN_LIST) == [])
check("空清单等于不判", PC.frozen_match(["config/frozen.json"], []) == [])
good_task = {"id": "p1", "role": "executor", "part": "文档",
             "write_set": ["docs/a.md"], "verify_commands": ["test -f docs/a.md"]}
frozen_task = {"id": "p2", "role": "executor", "part": "改闸门",
               "write_set": ["config/frozen.json"],
               "verify_commands": ["test -f config/frozen.json"]}
check("合规计划无问题",
      PC.check_plan([good_task], require_part=True, frozen=FROZEN_LIST) == {})
check("写集里的冻结路径被拦",
      "p2" in PC.check_plan([frozen_task], require_part=True,
                            frozen=FROZEN_LIST), "")

# ═══ [C] runtime/shutdown 单一停止答案 ═════════════════════
print("\n[C] runtime/shutdown：一个进程只会有一个停止答案")
from agent_stack.runtime import shutdown as SHUTDOWN  # noqa: E402

SHUTDOWN.clear()
check("[S0] 默认没人在收工", SHUTDOWN.requested() is False)
SHUTDOWN.request("收到信号 15")
check("[S1] 置旗后全进程看得见", SHUTDOWN.requested() is True)
check("[S1] 原因说得出", "信号 15" in SHUTDOWN.reason(), SHUTDOWN.reason())
SHUTDOWN.clear()
check("[S2] 清除后恢复", SHUTDOWN.requested() is False)
SHUTDOWN.install_check(lambda: True)
check("[S3] 外部条件也算停止", SHUTDOWN.requested() is True)
SHUTDOWN.install_check(None)
check("[S4] 条件撤掉恢复", SHUTDOWN.requested() is False)
SHUTDOWN.install_check(lambda: (_ for _ in ()).throw(RuntimeError("炸")))
crashed = False
try:
    SHUTDOWN.requested()
except RuntimeError:
    crashed = True
SHUTDOWN.install_check(None)
check("[S5] 条件自炸要炸出来（不静默当没在停）", crashed)
SHUTDOWN.request("收到信号 15")
SHUTDOWN.install_check(lambda: False)
check("[S6] 已置的旗不被后登记条件冲掉", SHUTDOWN.requested() is True)
SHUTDOWN.clear()
check("[S7] clear() 清旗与条件", SHUTDOWN.requested() is False)

# ═══ [D] 生产者血统契约 ════════════════════════════════════
print("\n[D] 生产者名字必须进得了账本、出得来")
from agent_stack.contracts import Finding, Workstream, WorkstreamResult  # noqa: E402
from agent_stack.flow import workstream as WSR  # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

PRODUCER = "fixture/producer-1"
w = Workstream(id="w1", part="文档", agent="executor",
               write_set=["a.md"], model=PRODUCER)
check("Workstream 带 model 字段", "model" in w.to_dict())
check("Workstream 落盘后重建仍知道生产者",
      Workstream.from_dict(w.to_dict()).model == PRODUCER)
r = WorkstreamResult(id="w1", state="succeeded", model=PRODUCER)
check("WorkstreamResult 带 model 字段",
      WorkstreamResult.from_dict(r.to_dict()).model == PRODUCER)
f = Finding(problem="某处会崩", evidence=["a.py:3"], producer_model=PRODUCER)
check("Finding 带 producer_model 字段",
      Finding.from_dict(f.to_dict()).producer_model == PRODUCER)
st = TopicStore(tmp / "topics")
st.create("t", "产出 a.md", tag_for("human"))
st.save_workstreams("t", [w])
check("TopicStore 存取一轮之后 model 还在",
      st.load_workstreams("t")[0].model == PRODUCER, "")
check("_res 带 unit 时把生产者写进结论",
      WSR._res(w, "succeeded", 0.0, note="n",
               unit=WSR.WorkUnit(ws=w, agent=None, store=st,
                                 worktree=tmp, last_model=PRODUCER)).model
      == PRODUCER)
check("_res 不带 unit 时明确留空（不是猜一个）",
      WSR._res(w, "blocked", 0.0, note="n").model == "")

print("\n" + "=" * 50)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + ", ".join(_bad))
else:
    print("全部通过")
sys.exit(1 if _bad else 0)
