#!/usr/bin/env python3
"""guardrail 裁决回写面（第六十八批）回归。

钉住：裁决不改转录原行、追加旁路账本（改判最新生效、历史
全留、previous 留痕）；只裁真命中（干净条目/没命中的 kind/
坏裁决词/无 actor/序号越界一律拒绝不落账）；目标以
key+序号+指纹绑定，指纹对不上不应用计 unapplied；控制台
账本合并旁路裁决（覆盖 meta 标记、来源分开计数、误报率
由回写产生真数）；CLI list/mark/history 与退出码。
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
CLI = ROOT / "scripts" / "guardrail-adjudicate.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import guardrail_adjudication as GA   # noqa: E402
from agent_stack.apps import swarm_views as SV                # noqa: E402
from agent_stack.store import transcripts as TR               # noqa: E402
from agent_stack.store.topic import TopicStore, tag_for       # noqa: E402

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


tmp = tempfile.mkdtemp(prefix="swarm-guardrail-adjudicate-")
store = TopicStore(Path(tmp) / "topics")
store.create("t1", "goal", tag_for("human"))


def record(key, meta):
    TR.record(store.root, "t1", key, role="executor", driver="cli",
              prompt="p", output="o", meta=meta)


print("[A] 接线锚点")
views_src = (ROOT / "src/agent_stack/apps/swarm_views.py").read_text(
    encoding="utf-8")
html = HTML.read_text(encoding="utf-8")
check("控制台账本合并旁路裁决",
      "guardrail_adjudication" in views_src
      and "ledger_unapplied_targets" in views_src)
check("dashboard 渲染账本裁决行/未应用",
      "ledger_rows" in html and "ledger unapplied" in html)
check("CLI 入口在", CLI.exists()
      and "guardrail_adjudication" in CLI.read_text(encoding="utf-8"))

print("[B] 真命中裁决：不改原行、旁路落账")
record("exec:a", {"input_prescreen": ["prompt-injection: x"],
                  "guardrail_tripped": ["secret-leak: y"]})   # 0 双命中
record("exec:a", {})                                          # 1 干净
record("exec:a", {"session_items_guardrail":
                  {"tripped": True, "markers": 2}})           # 2 回放
transcript_file = TR.transcript_path(store.root, "t1", "exec:a")
before = transcript_file.read_bytes()
hits = GA.list_hits(store.root, "t1")
check("list_hits 只列命中且带指纹/未裁决 kind",
      [(h["index"], h["hit_kinds"]) for h in hits] == [
          (0, ["input_prescreen", "output_tripwire"]),
          (2, ["replay_prescreen"])]
      and all(len(h["fingerprint"]) == 64 for h in hits)
      and hits[0]["unadjudicated_kinds"] == hits[0]["hit_kinds"],
      str(hits))
row = GA.adjudicate(store.root, "t1", "exec:a", verdict="误报",
                    actor="op-1", kinds=["input_prescreen"], index=0,
                    reason="引用安全讨论")
check("裁决行形状（key 归一/previous 空/actor 留痕）",
      row["key"] == "exec__a" and row["verdict"] == "false_positive"
      and row["previous"] is None and row["actor"] == "op-1")
check("转录原行逐字未改", transcript_file.read_bytes() == before)
check("旁路账本不在 transcripts 槽位扫描内",
      GA.ledger_path(store.root, "t1").exists()
      and "guardrail-adjudications" not in
      [s["key"] for s in TR.keys(store.root, "t1")])
summary = SV.guardrail_summary(store, "t1")
adj = summary["ledger"]["adjudication"]
check("账本合并：误报率由回写产生、来源分开",
      adj["adjudicated_events"] == 1
      and adj["marked_false_positive_events"] == 1
      and adj["false_positive_rate"] == 1.0
      and adj["ledger_events"] == 1 and adj["meta_marked_events"] == 0
      and adj["ledger_rows"] == 1
      and adj["ledger_applied_targets"] == 1
      and adj["ledger_unapplied_targets"] == 0
      and adj["unadjudicated_events"] == 2, str(adj))

print("[C] 改判：最新生效、历史全留")
row2 = GA.adjudicate(store.root, "t1", "exec__a", verdict="真阳性",
                     actor="op-2", kinds=["input_prescreen"], index=0)
check("改判 previous 留痕", row2["previous"] ==
      {"input_prescreen": "false_positive"})
rows, bad = GA.read_adjudications(store.root, "t1")
adj = SV.guardrail_summary(store, "t1")["ledger"]["adjudication"]
check("历史两行都在、最新 confirmed 生效",
      len(rows) == 2 and bad == 0
      and adj["confirmed_events"] == 1
      and adj["marked_false_positive_events"] == 0
      and adj["false_positive_rate"] == 0.0, str(adj))
fp2 = GA.list_hits(store.root, "t1")[1]["fingerprint"]
GA.adjudicate(store.root, "t1", "exec:a", verdict="confirmed",
              actor="op-1", fingerprint=fp2)
adj = SV.guardrail_summary(store, "t1")["ledger"]["adjudication"]
check("指纹定位裁决回放命中、缺省全部 kind",
      adj["adjudicated_events"] == 2
      and adj["unadjudicated_events"] == 1, str(adj))
check("only_unadjudicated 过滤",
      [h["index"] for h in GA.list_hits(
          store.root, "t1", only_unadjudicated=True)] == [0])

print("[D] 拒绝面：不落账")
rows_before, _ = GA.read_adjudications(store.root, "t1")


def rejected(name, **kw):
    try:
        GA.adjudicate(store.root, "t1", "exec:a", **kw)
    except ValueError:
        check(name, True)
    else:
        check(name, False, "未拒绝")


rejected("干净条目拒绝", verdict="fp", actor="op", index=1)
rejected("没命中的 kind 拒绝", verdict="fp", actor="op", index=2,
         kinds=["input_prescreen"])
rejected("坏 kind 拒绝", verdict="fp", actor="op", index=0,
         kinds=["nope"])
rejected("坏裁决词拒绝（不写 unknown）", verdict="maybe",
         actor="op", index=0)
rejected("无 actor 拒绝", verdict="fp", actor="  ", index=0)
rejected("序号越界拒绝", verdict="fp", actor="op", index=99)
rejected("无定位拒绝", verdict="fp", actor="op")
rejected("指纹对不上拒绝", verdict="fp", actor="op",
         fingerprint="0" * 64)
rejected("index 与指纹不一致拒绝", verdict="fp", actor="op",
         index=0, fingerprint=fp2)
rows_after, _ = GA.read_adjudications(store.root, "t1")
check("拒绝全程零落账", len(rows_after) == len(rows_before))

print("[E] 脱敏与坏行/漂移")
fake_secret = "sk-" + "A" * 24
row3 = GA.adjudicate(store.root, "t1", "exec:a", verdict="fp",
                     actor=f"op {fake_secret}", index=0,
                     kinds=["output_tripwire"],
                     reason=f"key {fake_secret} 是示例")
check("actor/reason 脱敏不落密钥原文",
      fake_secret not in json.dumps(row3, ensure_ascii=False))
ledger = GA.ledger_path(store.root, "t1")
with ledger.open("a", encoding="utf-8") as fh:
    fh.write("{坏 json\n")
    fh.write(json.dumps({  # 指纹漂移行：目标不存在
        "schema_version": 1, "at": "x", "topic": "t1",
        "key": "exec__a", "index": 0, "fingerprint": "f" * 64,
        "kinds": ["input_prescreen"], "verdict": "false_positive",
        "actor": "ghost", "reason": "", "previous": None}) + "\n")
adj = SV.guardrail_summary(store, "t1")["ledger"]["adjudication"]
check("坏行计数、漂移行 unapplied 不贴错条目",
      adj["ledger_bad_rows"] == 1
      and adj["ledger_unapplied_targets"] == 1
      and adj["marked_false_positive_events"] == 1  # 只有 output 那条
      and adj["confirmed_events"] == 2, str(adj))

print("[F] meta 标记与账本覆盖")
store.create("t2", "goal", tag_for("human"))
TR.record(store.root, "t2", "exec:a", role="executor", driver="cli",
          prompt="p", output="o",
          meta={"input_prescreen": ["prompt-injection: x"],
                "guardrail_false_positive": True})
GA.adjudicate(store.root, "t2", "exec:a", verdict="confirmed",
              actor="op", index=0)
adj = SV.guardrail_summary(store, "t2")["ledger"]["adjudication"]
check("账本覆盖 meta 标记、来源重叠计数明说",
      adj["confirmed_events"] == 1
      and adj["marked_false_positive_events"] == 0
      and adj["meta_marked_events"] == 1
      and adj["ledger_events"] == 1, str(adj))

print("[G] CLI 子进程")
env_root = str(store.root)


def cli(*args):
    return subprocess.run(
        [sys.executable, str(CLI), "--root", env_root, *args],
        capture_output=True, text=True, timeout=60)


proc = cli("list", "--topic", "t1", "--unadjudicated", "--json")
payload = json.loads(proc.stdout) if proc.stdout else {}
check("CLI list --json", proc.returncode == 0
      and payload.get("hits") == [], proc.stdout + proc.stderr)
proc = cli("mark", "--topic", "t1", "--key", "exec:a", "--index", "1",
           "--verdict", "fp", "--actor", "op")
check("CLI mark 干净条目退出 1 不落账", proc.returncode == 1
      and "未落账" in proc.stderr, proc.stdout + proc.stderr)
proc = cli("mark", "--topic", "t1", "--key", "exec:a", "--index", "0",
           "--verdict", "误报", "--actor", "cli-op",
           "--kind", "input_prescreen", "--json")
row_cli = json.loads(proc.stdout) if proc.stdout else {}
check("CLI mark 成功 JSON", proc.returncode == 0
      and row_cli.get("verdict") == "false_positive"
      and row_cli.get("previous") == {"input_prescreen": "confirmed"},
      proc.stdout + proc.stderr)
proc = cli("history", "--topic", "t1")
check("CLI history 带改判与坏行明说", proc.returncode == 0
      and "改判" in proc.stdout and "坏行 1" in proc.stdout,
      proc.stdout + proc.stderr)
proc = cli("mark", "--topic", "t1", "--key", "exec:a",
           "--verdict", "fp")  # 缺 actor
check("CLI 缺 actor 参数错退出 2", proc.returncode == 2,
      proc.stdout + proc.stderr)
proc = cli("--help")
check("CLI --help 退出 0", proc.returncode == 0
      and "list" in proc.stdout and "mark" in proc.stdout)

print("[H] Node 真渲染")
node = shutil.which("node")
if not node:
    print("  - Node 不可用，明说跳过渲染段")
else:
    summary = SV.guardrail_summary(store, "t1")
    script = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[1], "utf8");
const start = html.indexOf("function swGuardrails");
const end = html.indexOf("function swOrca", start);
if (start < 0 || end < 0) { console.error("anchors"); process.exit(2); }
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const tr = (zh, en) => zh;
const swNum = (v) => (v === null || v === undefined ? "未知" : String(v));
const swPct = (v) => (v === null || v === undefined ? "未知"
  : (v * 100).toFixed(1) + "%");
const swNums = (pairs) => pairs.map(([k, v]) => k + "=" + v).join(" ");
const swChips = (d) => Object.entries(d || {})
  .map(([k, v]) => k + ":" + v).join(" ");
const swEmpty = (zh) => zh;
const swCard = (title, f, body) => title + body;
const when = (s) => s || "";
eval(html.slice(start, end));
const f = JSON.parse(process.argv[2]);
console.log(swGuardrails(f));
"""
    proc = subprocess.run(
        [node, "-e", script,
         str(ROOT / "dashboard" / "console.js"), json.dumps(summary)],
        capture_output=True, text=True, timeout=60)
    check("dashboard 渲染账本行/未应用/误报率",
          proc.returncode == 0 and "账本裁决行" in proc.stdout
          and "账本未应用" in proc.stdout
          and "误报率（已裁决内）" in proc.stdout,
          proc.stdout + proc.stderr)

shutil.rmtree(tmp, ignore_errors=True)
print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败:", _bad)
    sys.exit(1)
