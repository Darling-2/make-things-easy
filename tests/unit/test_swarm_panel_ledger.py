#!/usr/bin/env python3
"""checker 面板结果账本投影（第六十六批）回归。

钉住：panel_summary 同面带 ledger 只读汇总（投票分布/平票/
辩论轮次），词表外进 unknown 桶不丢行，平票只认 meta.tie
明记（未记计 tie_unknown、tie_rate 无可判样本写 None），
vote_words 数账本原判条目（辩论两轮都在内），坏子字段逐项
计数，checker/model 分布封顶明说截断。真账本由
flow.checker_panel 三拓扑产出落 topic 事件账本；dashboard
渲染 ledger/缺失未知，Node 不可用时明说跳过渲染段。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# console 已拆 html/css/js（main 结构）：接线断言读三件套拼接，
# Swarm 页 section 在 html、样式在 css、渲染在 js。
class _ConsoleAssets:
    def read_text(self, encoding="utf-8"):
        return "".join((ROOT / "dashboard" / name).read_text(
            encoding=encoding)
            for name in ("console.html", "console.css", "console.js"))


HTML = _ConsoleAssets()
VIEWS = ROOT / "src" / "agent_stack" / "apps" / "swarm" / "views.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV               # noqa: E402
from agent_stack.contracts import Defect, Verdict            # noqa: E402
from agent_stack.flow.checker_panel import (                 # noqa: E402
    PanelVote, debate_judge, majority_vote, mixture_aggregate)
from agent_stack.store.topic import TopicStore, tag_for      # noqa: E402

_ok = 0
_bad: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name} {detail}")
    return bool(cond)


def vote(cid, word, *, model="m1", conf=0.9, issues=()):
    return PanelVote(checker_id=cid, verdict=Verdict(
        verdict=word, confidence=conf, auditor_model=model,
        issues=list(issues)))


tmp = tempfile.mkdtemp(prefix="swarm-panel-ledger-")
store = TopicStore(Path(tmp) / "topics")
store.create("t1", "goal", tag_for("human"))


def emit(panel_dict, outcome="x"):
    store.append_event("t1", {"event": "execute.review",
                              "outcome": outcome, "ts": "2026-12-24",
                              "panel": panel_dict})


print("[A] 接线锚点")
views_src = VIEWS.read_text(encoding="utf-8")
html = HTML.read_text(encoding="utf-8")
check("panel_summary 带 ledger", '"ledger": _panel_ledger(panels)' in views_src)
check("dashboard 渲染 ledger", "f.ledger" in html and "tie_rate" in html)

print("[B] 无样本真零/None")
empty = SV.panel_summary(store, "t1")
led = empty["ledger"]
check("无样本 count 0、tie_rate None 不写 0",
      empty["count"] == 0 and led["tie_rate"] is None
      and led["avg_rounds"] is None and led["vote_entries"] == 0)
check("无样本分布真零", led["conclusions"]["pass"] == 0
      and led["rounds"] == {})

print("[C] 真三拓扑账本")
# majority 平票 -> manual
emit(majority_vote([vote("c1", "pass"), vote("c2", "reject")]).to_dict())
# majority 一致 pass
emit(majority_vote([vote("c1", "pass"), vote("c2", "pass"),
                    vote("c3", "pass", model="m2")]).to_dict())
# debate 两轮 + judge
emit(debate_judge(
    [vote("c1", "pass"), vote("c2", "reject", issues=[Defect(
        where="a.py:1", what="bug", fix="fix", severity="minor")])],
    revise=lambda v, others: v,
    judge=lambda revised, panel: "reject").to_dict())
# mixture 带 blocker 缺陷
emit(mixture_aggregate([
    vote("c1", "pass"), vote("c2", "pass"),
    vote("c3", "reject", issues=[Defect(
        where="b.py:2", what="hard", fix="fix", severity="blocker")]),
]).to_dict())
summary = SV.panel_summary(store, "t1")
led = summary["ledger"]
check("样本 4", summary["count"] == 4, str(summary["count"]))
check("结论分布", led["conclusions"]["manual"] == 1
      and led["conclusions"]["pass"] == 1
      and led["conclusions"]["reject"] == 2, str(led["conclusions"]))
check("拓扑分布", led["topologies"] == {
    "majority": 2, "debate": 1, "mixture": 1, "unknown": 0})
check("平票 2（majority+辩论二轮）、tie_rate 1/2", led["tie_count"] == 2
      and led["tie_known"] == 4 and led["tie_rate"] == 0.5,
      str((led["tie_count"], led["tie_rate"])))
check("轮次分布与多轮", led["rounds"] == {"1": 3, "2": 1}
      and led["multi_round"] == 1 and led["max_rounds"] == 2
      and led["avg_rounds"] == 1.25)
check("辩论/judge 计数", led["debate_count"] == 1
      and led["judge_count"] == 1
      and led["judge_words"] == {"reject": 1})
check("首轮分歧样本", led["first_round_samples"] == 1
      and led["avg_first_round_disagreement"] == 0.5)
check("投票条目含辩论两轮", led["vote_entries"] == 2 + 3 + 4 + 3
      and led["vote_words"]["pass"] == 1 + 3 + 2 + 2
      and led["vote_words"]["reject"] == 1 + 0 + 2 + 1,
      str(led["vote_words"]))
check("缺陷严重度/supporters", led["defect_total"] == 2
      and led["defect_severities"]["minor"] == 1
      and led["defect_severities"]["blocker"] == 1
      and led["supporters_total"] == 2)
check("checker/model 参与分布", led["checkers"]["c1"] == 5
      and led["models"]["m2"] == 1 and not led["checkers_truncated"])
check("recent 带 rounds/tie", summary["recent"][0]["tie"] is True
      and summary["recent"][2]["rounds"] == 2)

print("[D] 坏形状/词表外明说")
emit({"disagreement_rate": 0.5, "conclusion": "weird",
      "topology": "swarm", "rounds": "two", "votes": "nope",
      "defects": [{"severity": "fatal", "supporters": 2}, "bad"],
      "meta": "nope"})
emit({"disagreement_rate": 0.0, "conclusion": "pass",
      "topology": "majority", "rounds": 1,
      "votes": [{"checker_id": "", "word": "hmm"}, "bad"],
      "meta": {"debate_skipped": "unanimous"}})
led = SV.panel_summary(store, "t1")["ledger"]
check("词表外进 unknown", led["conclusions"]["unknown"] == 1
      and led["topologies"]["unknown"] == 1
      and led["vote_words"]["unknown"] == 1
      and led["defect_severities"]["unknown"] == 1)
check("坏子字段计数", led["bad_votes"] == 2
      and led["bad_defects"] == 1 and led["bad_meta"] == 1)
check("meta 未记平票计 unknown 不冒充没平票",
      led["tie_unknown"] == 2 and led["tie_known"] == 4)
check("rounds 坏形状进 unknown 桶", led["rounds"]["unknown"] == 1)
check("debate_skipped 分布", led["debate_skipped"] == {"unanimous": 1})
check("空 checker 单列不进分布", led["empty_checker_votes"] == 1
      and "" not in led["checkers"])

print("[E] checker 分布封顶")
store.create("t2", "goal", tag_for("human"))
many = {"disagreement_rate": 0.0, "conclusion": "pass",
        "topology": "majority", "rounds": 1,
        "votes": [{"checker_id": f"c{i:02d}", "word": "pass"}
                  for i in range(25)], "meta": {"tie": False}}
store.append_event("t2", {"event": "execute.review", "panel": many})
led2 = SV.panel_summary(store, "t2")["ledger"]
check("封顶 20 + other 明说", len(led2["checkers"]) == 20
      and led2["checkers_other"] == 5 and led2["checkers_truncated"])

print("[F] dashboard Node 渲染")
node = shutil.which("node")
if not node:
    print("  - node 不可用，明说跳过渲染段")
else:
    fixture = SV.panel_summary(store, "t1")
    start = html.index("// ── Swarm 面（第二十六批")
    end = html.index("let REFRESH_INFLIGHT", start)
    segment = html[start:end]
    harness = r"""
const els = {};
function mkEl() { return { innerHTML: "", textContent: "", value: "",
  dataset: {}, style: {}, classList: { toggle() {}, add() {}, remove() {} },
  querySelectorAll: () => [], querySelector: () => null }; }
global.document = { querySelector: (s) => els[s] || (els[s] = mkEl()),
  querySelectorAll: () => [] };
const $ = (s) => document.querySelector(s);
const $$ = () => [];
const esc = (v) => String(v ?? "").replace(/&/g, "&amp;")
  .replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const state = { lang: "zh", topics: [], swarmTopic: "", swarm: null,
  swarmAt: 0, tab: "swarm" };
const tr = (zh, en) => state.lang === "en" ? en : zh;
const when = (t) => t || "";
let apiImpl = async () => null;
const api = (p) => apiImpl(p);
const loadTopics = async () => {};
"""
    script = harness + segment + r"""
const fixture = JSON.parse(process.argv[2]);
const out = swPanel(fixture);
const missing = swPanel({count: 0, recent: [], source: "s"});
state.lang = "en";
const en = swPanel(fixture);
console.log(JSON.stringify({out, missing, en}));
"""
    js = Path(tmp) / "render.js"
    js.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [node, str(js), json.dumps(fixture)],
        capture_output=True, text=True, timeout=60)
    check("node 渲染不抛", proc.returncode == 0, proc.stderr[-400:])
    if proc.returncode == 0:
        rendered = json.loads(proc.stdout)
        check("渲染平票/投票/轮次",
              "平票" in rendered["out"] and "投票" in rendered["out"]
              and "轮次" in rendered["out"]
              and "50.0%" in rendered["out"])
        check("ledger 缺失写未知不写假 0",
              "结果账本缺失" in rendered["missing"])
        check("英文渲染", "ties" in rendered["en"]
              and "conclusions" in rendered["en"])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
