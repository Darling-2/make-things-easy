#!/usr/bin/env python3
"""交付质量基线的账本口径（tests 顶层风格，fixture 全部临时目录）。

钉四件事：
  1. 一次通过率只认「真重试」：topic.retried 事件才算进过 failed；
  2. legacy 相位不进基线（旧账不是现在的交付质量）；
  3. rounds 兼容两种形状（int 与 {gate:n} 字典——真实账本新旧混写）；
  4. golden 行的 goal/结局/工作流成败是回放评测器要消费的字段，缺一不可。
全程不碰真账本：AGENT_STACK_TOPICS / AGENT_STACK_HOME 指向临时目录。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from agent_stack.store.topic import TopicStore, tag_for  # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name, cond, detail=""):
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}：{detail}")


tmp = Path(tempfile.mkdtemp(prefix="eval-baseline-"))
os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
os.environ["AGENT_STACK_HOME"] = str(tmp)
(tmp / "topics").mkdir()

import eval_baseline as EB                             # noqa: E402


def mk(name, phase, *, closed_reason="", rounds=None, goal="目标"):
    st = TopicStore(tmp / "topics")
    st.create(name, goal, tag_for("human"))
    st.set_phase(name, phase, closed_reason=closed_reason)
    if rounds:
        for k, v in rounds.items():
            st.set_round(name, k, v)
    # events：closed 的给一条 retried（除非名字带 first-pass）
    if phase == "closed" and "first-pass" not in name:
        st.append_event(name, {"event": "topic.retried", "by": "auto-retry"})
    return st


print("\n[E1] 一次通过率：topic.retried 事件才算进过 failed")
mk("t-retried", "closed", closed_reason="终审通过",
   rounds={"planning": 2})
mk("t-first-pass", "closed", closed_reason="终审通过", rounds={"planning": 1})
mk("t-legacy-旧账", "legacy", closed_reason="RUNNING 轮数用尽")
base = EB.collect()
check("legacy 不进闭环计数", base["closed_total"] == 2, str(base["closed_total"]))
check("一次通过率 = 1/2（只有没 retried 过的算）",
      base["first_pass_rate"] == 0.5, str(base["first_pass_rate"]))

print("\n[E2] rounds 两种形状都接（真实账本新旧混写）")
check("int 与 {gate:n} 混写的轮数合计",
      any(g["rounds"] == 2 for g in base["goldens"]
          if g["topic"] == "t-retried"),
      str([(g["topic"], g["rounds"]) for g in base["goldens"]]))

print("\n[E3] golden 行字段齐（回放评测器的输入契约）")
g = next(g for g in base["goldens"] if g["topic"] == "t-retried")
for field in ("topic", "goal", "ending", "first_pass", "rounds",
              "ws_ok", "ws_total", "events"):
    check(f"字段 {field} 在", field in g, str(sorted(g)))

print("\n[E4] 跳过续做比例的口径（closed_reason 含「跳过续做」才算）")
mk("t-skip", "closed", closed_reason="跳过续做交付：重试 1 次后部分交付")
base2 = EB.collect()
check("跳过续做占 1/3", base2["skip_continue_rate"] == round(1 / 3, 3),
      str(base2["skip_continue_rate"]))

print("\n[E5] 近 7 天流量口径：旧账不进分子分母（2026-11-13）")
mk("t-skip-old", "closed", closed_reason="跳过续做交付：重试 1 次后部分交付")
# 回拨 updated_at（TopicStore 没有回写历史的口子）：走 StatePort 读写，
# 不直接 json.loads/write_text——分层护栏 L2 的 JSON 读写棘轮是只许降的。
from agent_stack.ports import state as PSTATE          # noqa: E402
_js = PSTATE.JsonState(tmp / "topics" / "t-skip-old")
meta = _js.read("meta.json")
meta["updated_at"] = (datetime.now() - timedelta(days=10)).strftime(
    "%Y-%m-%d %H:%M:%S")
_js.write("meta.json", meta)
base3 = EB.collect()
check("10 天前的旧跳过不进近 7 天分母", base3["closed_recent"] == 3,
      str(base3["closed_recent"]))
check("近 7 天跳过占比 1/3（t-skip 是唯一近期跳过）",
      base3["skip_continue_recent"] == round(1 / 3, 3),
      str(base3["skip_continue_recent"]))
check("库存口径不受影响", base3["skip_continue_rate"] == round(2 / 4, 3),
      str(base3["skip_continue_rate"]))

print("\n[E6] Quad 主题不能伪装成 0 工作流 / 0 轮：读 nodes/*/unit.json")
_qst = TopicStore(tmp / "topics")
_qst.create("t-quad", "Quad 交付", tag_for("human"))
_qst.set_phase("t-quad", "closed", closed_reason="终审通过")
_qst.append_event("t-quad", {"event": "topic.retried", "by": "auto-retry"})
_qd = tmp / "topics" / "t-quad"
_jmeta = PSTATE.JsonState(_qd)
_m = _jmeta.read("meta.json")
_m["engine_version"] = "quad_step_v1"
_jmeta.write("meta.json", _m)
for _uid, _phase, _state, _sup, _rounds in (
        ("u-done", "COMPLETED", "running", "", {"planning": 2, "execution": 1}),
        ("u-fail", "FAILED", "running", "", {"execution": 1}),
        ("u-old", "COMPLETED", "retired", "u-new", {"planning": 5})):
    _nd = _qd / "nodes" / _uid
    _nd.mkdir(parents=True, exist_ok=True)
    PSTATE.JsonState(_nd).write("unit.json", {
        "unit_id": _uid, "phase": _phase, "control_state": _state,
        "superseded_by": _sup, "rounds": _rounds})
base4 = EB.collect()
_gq = next(g for g in base4["goldens"] if g["topic"] == "t-quad")
check("Quad ws 统计来自活跃 Unit：1/2", (_gq["ws_ok"], _gq["ws_total"]) == (1, 2),
      str((_gq["ws_ok"], _gq["ws_total"])))
check("Quad 轮数汇总活跃 Unit rounds：4", _gq["rounds"] == 4,
      str(_gq["rounds"]))
import eval_compare as EC                              # noqa: E402
_cm = EC.metrics(_qst, "t-quad")
check("eval_compare 对 Quad 也报真实 ws/rounds",
      (_cm["ws_ok"], _cm["ws_total"], _cm["rounds"]) == (1, 2, 4),
      str((_cm["ws_ok"], _cm["ws_total"], _cm["rounds"])))

print("\n[E7] infra_events 累计不覆盖、不按阶段重复三倍")
_jst = TopicStore(tmp / "topics")
_jst.append_event("t-first-pass", {"event": "planning.infra"})
_jst.append_event("t-first-pass", {"event": "execute.infra"})
_jst.append_event("t-retried", {"event": "execute.infra"})
base5 = EB.collect()
check("3 条 infra 事件 = 3（不是 9，也不是只算最后一个 topic）",
      base5["infra_events"] == 3, str(base5["infra_events"]))

print("\n" + "=" * 52)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("test-eval-baseline 通过")
