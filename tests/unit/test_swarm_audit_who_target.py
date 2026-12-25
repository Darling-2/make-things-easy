#!/usr/bin/env python3
"""审计 who/target 分布（第四十四批）回归。

钉住：doctor 与控制台共用 audit_who_target_counts 同一口径
（同账本同窗口两面数字逐项一致）；窗口内真数（封顶清单 +
other = valid 行数、distinct 真数、坏行不进分布）；清单封顶
20 明说截断；who/target 脱敏截断（密钥打码、who 60/target
120、截断同前缀并入同一展示形明说）；缺失/空写 <missing>、
非字符串写 JSON 形状；账本不存在空清单真零，读不出来/
路径无从定位全 null 不冒充；doctor render 与 dashboard
审计卡渲染分布/封顶/缺失明说。全程临时目录，不联网、
不碰真 home；Node 不可用时明说跳过渲染段。
"""
from __future__ import annotations

import json
import os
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
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_doctor as SD              # noqa: E402
from agent_stack.apps import swarm_views as SV               # noqa: E402
from agent_stack.flow import human_actions as HA             # noqa: E402
from agent_stack.gateways.external import ledger_rotation as ROT  # noqa: E402
from agent_stack.store.topic import TopicStore               # noqa: E402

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


def _row(state: dict) -> dict:
    return next(r for r in state["ledgers"] if r["name"] == "audit")


def _env(tmp: Path, life: Path) -> dict:
    return {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "trigger.jsonl"),
            "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "push.jsonl"),
            "AGENT_STACK_LIFE_DIR": str(life)}


def _write(life: Path, rows: list) -> None:
    life.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str)
             else json.dumps(r, ensure_ascii=False) for r in rows]
    (life / "human-actions.jsonl").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")


def _audit(who, target, action="resolve", result="ok") -> dict:
    return {"who": who, "at": "2026-12-23 10:00:00",
            "action": action, "target": target,
            "result": result, "detail": ""}


_WT = ("who_counts", "who_distinct", "who_truncated",
       "who_other_count", "target_counts", "target_distinct",
       "target_truncated", "target_other_count")

print("[A] 共用函数口径")
empty = SD.audit_who_target_counts([])
check("空 rows 空清单真零（数过为零）",
      empty == {"who_counts": {}, "who_distinct": 0,
                "who_truncated": False, "who_other_count": 0,
                "target_counts": {}, "target_distinct": 0,
                "target_truncated": False,
                "target_other_count": 0}, str(empty))
secret = "sk-" + "a" * 24
dist = SD.audit_who_target_counts([
    _audit("human", "H1-1"), _audit("human", "H1-1"),
    _audit("system", "gate-1", "gate_create"),
    _audit(None, ""), _audit("  ", None),
    _audit(123, ["x"]), _audit(f"ops {secret}", f"t {secret}")])
check("真数 + 缺失/非字符串明示",
      dist["who_counts"] == {"human": 2, "<missing>": 2,
                             "system": 1, "123": 1,
                             "ops [REDACTED]": 1}
      and dist["target_counts"] == {"H1-1": 2, "<missing>": 2,
                                    "gate-1": 1, '["x"]': 1,
                                    "t [REDACTED]": 1}
      and dist["who_distinct"] == 5
      and dist["target_distinct"] == 5
      and dist["who_truncated"] is False
      and dist["who_other_count"] == 0
      and secret not in json.dumps(dist), str(dist))
long_a = "w" * 70 + "-alice"
long_b = "w" * 70 + "-bob"
dist2 = SD.audit_who_target_counts(
    [_audit(long_a, "t" * 130 + "1"),
     _audit(long_b, "t" * 130 + "2")])
check("截断展示形聚合（who 60/target 120，同前缀并入明说）",
      dist2["who_counts"] == {"w" * 60: 2}
      and dist2["target_counts"] == {"t" * 120: 2}
      and dist2["who_distinct"] == 1, str(dist2))
many = [_audit(f"who-{i:02d}", f"target-{i:02d}")
        for i in range(25)]
many += [_audit("who-00", "target-00")] * 3
dist3 = SD.audit_who_target_counts(many)
check("封顶 20 明说 + other/distinct 真数（清单+other=行数）",
      len(dist3["who_counts"]) == SD.AUDIT_WHO_TARGET_CAP == 20
      and dist3["who_truncated"] is True
      and dist3["who_distinct"] == 25
      and dist3["who_other_count"] == 5
      and sum(dist3["who_counts"].values())
      + dist3["who_other_count"] == 28
      and dist3["who_counts"]["who-00"] == 4
      and list(dist3["who_counts"])[0] == "who-00", str(dist3))

_ENVS = (ROT.ROTATION_ENV, ROT.MAX_LINES_ENV, ROT.MAX_BYTES_ENV,
         ROT.KEEP_SEGMENTS_ENV)
_ORIG = {k: os.environ.get(k) for k in _ENVS}
try:
    for k in _ENVS:
        os.environ.pop(k, None)
    os.environ[ROT.MAX_BYTES_ENV] = "0"
    with tempfile.TemporaryDirectory(prefix="swarm-wt-") as td:
        tmp = Path(td)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        store = TopicStore(tmp / "topics")

        print("[B] 不存在真零 / 读不出来 null（两面）")
        life0 = tmp / "life-empty"
        doc0 = _row(SD.ledger_states(_env(tmp, life0)))
        face0 = SV.audit_ledger(life=life0)
        check("doctor 不存在空清单真零",
              doc0["who_counts"] == {} and doc0["who_distinct"] == 0
              and doc0["target_counts"] == {}
              and doc0["target_truncated"] is False, str(doc0))
        check("控制台不存在空清单真零",
              face0["who_counts"] == {} and face0["who_distinct"] == 0
              and face0["target_other_count"] == 0, str(face0))
        life_bad = tmp / "life-bad"
        (life_bad / "human-actions.jsonl").mkdir(parents=True)
        doc_bad = _row(SD.ledger_states(_env(tmp, life_bad)))
        face_bad = SV.audit_ledger(life=life_bad)
        check("读不出来两面全 null 不冒充空账本",
              all(doc_bad[k] is None for k in _WT)
              and all(face_bad[k] is None for k in _WT)
              and face_bad["error"], str((doc_bad, face_bad)))
        doc_nopath = _row(SD.ledger_states(
            {"AGENT_STACK_TRIGGER_LEDGER": str(tmp / "t.jsonl"),
             "AGENT_STACK_A2A_PUSH_LEDGER": str(tmp / "p.jsonl")}))
        check("路径无从定位 doctor 全 null",
              all(doc_nopath[k] is None for k in _WT),
              str(doc_nopath))

        print("[C] 同账本两面一致 + 坏行不进分布")
        life = tmp / "life"
        rows = [_audit("human", "H1-1"), _audit("human", "H1-2"),
                _audit("system", "gate-1", "gate_create"),
                _audit(None, None), "{坏行", json.dumps(["非对象"])]
        _write(life, rows)
        doc = _row(SD.ledger_states(_env(tmp, life)))
        face = SV.audit_ledger(life=life)
        check("doctor/控制台 who/target 逐项一致",
              all(doc[k] == face[k] for k in _WT)
              and doc["who_counts"] == {"human": 2, "system": 1,
                                        "<missing>": 1}
              and doc["target_counts"] == {"H1-1": 1, "H1-2": 1,
                                           "gate-1": 1,
                                           "<missing>": 1}
              and doc["bad_rows"] == face["bad_rows"] == 2
              and sum(doc["who_counts"].values())
              == doc["valid_rows"] == face["count"] == 4,
              str((doc, face)))

        print("[D] 封顶/窗口真数（两面）")
        life2 = tmp / "life-many"
        _write(life2, many)
        doc2 = _row(SD.ledger_states(_env(tmp, life2)))
        face2 = SV.audit_ledger(life=life2)
        check("25 distinct 两面封顶明说一致",
              all(doc2[k] == face2[k] for k in _WT)
              and doc2["who_truncated"] is True
              and doc2["target_other_count"] == 5, str(doc2))
        face_win = SV.audit_ledger(life=life2, scan_limit=3)
        check("控制台窗口只数尾部 3 行",
              face_win["truncated"] is True
              and face_win["who_counts"] == {"who-00": 3}
              and face_win["who_distinct"] == 1, str(face_win))
        orig_window = SD.LEDGER_SCAN_WINDOW
        SD.LEDGER_SCAN_WINDOW = 3
        try:
            doc_win = _row(SD.ledger_states(_env(tmp, life2)))
        finally:
            SD.LEDGER_SCAN_WINDOW = orig_window
        check("doctor 窗口只数尾部 3 行",
              doc_win["truncated"] is True
              and doc_win["who_counts"] == {"who-00": 3}
              and doc_win["target_distinct"] == 1, str(doc_win))

        print("[E] 真落账 + render")
        life3 = tmp / "life-real"
        life3.mkdir()
        HA.append_audit_row(life3, _audit("human", "H9-1"))
        HA.append_audit_row(life3, _audit("human", "H9-1"))
        snap = SD.snapshot(env=_env(tmp, life3),
                           config_dir=cfg_dir, store=store)
        text_out = SD.render_text(snap)
        check("doctor render who/target 分布行",
              "who 分布 human 2（distinct 1）" in text_out
              and "target 分布 H9-1 2（distinct 1）" in text_out,
              text_out[-1200:])
        snap2 = SD.snapshot(env=_env(tmp, life2),
                            config_dir=cfg_dir, store=store)
        text2 = SD.render_text(snap2)
        check("doctor render 封顶明说",
              "清单封顶、其余 5 行" in text2, text2[-1200:])
finally:
    for k, v in _ORIG.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

print("[F] dashboard 审计卡 Node 渲染")
text = HTML.read_text(encoding="utf-8")
for anchor, label in [
    ('"who", "who 分布"', "who 分布渲染接线"),
    ('"target", "target 分布"', "target 分布渲染接线"),
    ("清单已封顶、其余", "封顶明说文案"),
    ("未知（数据缺失，不是没有记录）", "分布缺失明说文案"),
]:
    check(label, text.count(anchor) >= 1, anchor)
node = shutil.which("node")
if not node:
    print("  跳过：Node.js 不可用；渲染段未执行（接线断言已跑）")
else:
    start = text.index("// ── Swarm 面（第二十六批）")
    end = text.index("let REFRESH_INFLIGHT", start)
    segment = text[start:end]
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
    fixture = {
        "count": 28, "total_lines": 28, "bad_rows": 0,
        "ledger_exists": True, "truncated": False,
        "action_counts": {"resolve": 28}, "result_counts": {"ok": 28},
        "unknown_actions": {}, "unknown_results": {},
        "unknown_actions_truncated": False,
        "unknown_results_truncated": False,
        "who_counts": {"human": 4, "<b>ops</b>": 2},
        "who_distinct": 25, "who_truncated": True,
        "who_other_count": 5,
        "target_counts": {"H1-1": 3}, "target_distinct": 1,
        "target_truncated": False, "target_other_count": 0,
        "recent": [], "segments": 1, "archive_segments": 0,
        "rotation": None, "error": "", "source": "审计账本",
    }
    test_js = r"""
const assert = require("assert");
let html = swAudit(FIXTURE);
assert.ok(html.includes("who 分布"), "who 分布标题");
assert.ok(html.includes("human×4"), "who 计数");
assert.ok(html.includes("&lt;b&gt;ops&lt;/b&gt;×2"), "who 转义");
assert.ok(!html.includes("<b>ops</b>"), "who 不注入");
assert.ok(html.includes("distinct 25"), "distinct 真数");
assert.ok(html.includes("清单已封顶、其余 5 行"), "封顶明说");
assert.ok(html.includes("target 分布"), "target 分布标题");
assert.ok(html.includes("H1-1×3"), "target 计数");
const bare = {...FIXTURE};
delete bare.who_counts; delete bare.target_counts;
html = swAudit(bare);
assert.ok(html.includes("who 分布未知（数据缺失"), "who 缺失明说");
assert.ok(html.includes("target 分布未知（数据缺失"), "target 缺失明说");
state.lang = "en";
html = swAudit(FIXTURE);
assert.ok(html.includes("who distribution"), "英文 who 分布");
assert.ok(html.includes("list capped, other 5 rows"), "英文封顶");
console.log("swarm audit who/target 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-wt-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（分布/封顶/转义/缺失明说）",
          proc.returncode == 0
          and "swarm audit who/target 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
print("全部通过")
