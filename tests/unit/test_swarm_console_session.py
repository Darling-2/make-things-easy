#!/usr/bin/env python3
"""控制台 session 投影面 + dashboard 渲染（第四十六批）回归。

钉住：session_items_view 复用 doctor session_states 只读
口径（库大小/session 数/条数/累计淘汰裁剪计数真数），
库不存在计数真零，路径无从定位/读不出来计数全 null +
error/note 明说不冒充空库，meta 未迁移淘汰计数 null
不冒充 0，库路径不进投影；overview 第十四面 session；
dashboard Session 卡渲染计数/淘汰 chips/读不到三态，
缺失明说不写假 0。真 SessionItems 真落库真裁剪，
不启 HTTP；Node 不可用时只跑接线+数据层并明说跳过。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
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

from agent_stack.apps import swarm_views as SV              # noqa: E402
from agent_stack.store.session_items import SessionItems    # noqa: E402
from agent_stack.store.topic import TopicStore              # noqa: E402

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


text = HTML.read_text(encoding="utf-8")
print("[A] 接线：Session 卡渲染")
for anchor, label in [
    ("function swSession(f)", "swSession 渲染函数"),
    ('swSafe("session", swSession, d.session)', "renderSwarm 接 session 面"),
    ("session 库读不到，大小/session 数/条数未知", "读不到明说"),
    ("这一面没有数据，session 计数未知", "面缺失明说"),
    ("淘汰/裁剪计数未迁移，累计数未知（不冒充 0）", "未迁移明说"),
    ("session 库还不存在——从未启用 session 历史（数过为零）",
     "真零明说"),
]:
    check(label, text.count(anchor) >= 1, anchor)

with tempfile.TemporaryDirectory(prefix="swarm-session-") as td:
    base = Path(td)

    print("[B] 库不存在真零 + 不建目录")
    missing = base / "no-dir" / "session.db"
    face = SV.session_items_view(path=missing)
    check("不存在计数/大小真零且不建目录",
          face["exists"] is False and face["sessions"] == 0
          and face["total_items"] == 0
          and face["db_file_bytes"] == 0
          and face["evicted_sessions_total"] == 0
          and not missing.parent.exists(), str(face))
    check("库路径不进投影、默认上限口径在",
          "path" not in face
          and face["default_caps"]["max_items"] == 500
          and face["integrity_verified"] is False, str(face))

    print("[C] 真落库真裁剪计数")
    db = base / "session.db"
    s = SessionItems("a", db, max_items=2, max_bytes=None,
                     max_sessions=None)
    s.add_items([{"n": i} for i in range(5)])
    _b = SessionItems("b", db)
    _b.add_items([{"role": "user", "content": "你好"}])
    _b.close()
    face = SV.session_items_view(path=db)
    check("session 数/条数/大小真数",
          face["exists"] is True and face["sessions"] == 2
          and face["total_items"] == 3
          and face["db_file_bytes"] > 0
          and face["total_payload_bytes"] > 0
          and face["max_items_per_session"] == 2, str(face))
    check("裁剪计数真数 + 起算时点",
          face["trimmed_items_total"] == 3
          and face["evicted_sessions_total"] == 0
          and face["meta_table_exists"] is True
          and bool(face["counters_since"]), str(face))

    print("[D] meta 未迁移计数 null 不冒充 0")
    legacy = base / "legacy.db"
    con = sqlite3.connect(legacy)
    con.execute("CREATE TABLE session_items (session_id TEXT,"
                " seq INTEGER, payload TEXT, sha256 TEXT,"
                " created_at TEXT)")
    con.execute("INSERT INTO session_items VALUES"
                " ('x', 1, '{}', 'abc', '2026-12-23 10:00:00')")
    con.commit()
    con.close()
    face = SV.session_items_view(path=legacy)
    check("旧库计数真数、淘汰计数 null",
          face["sessions"] == 1 and face["total_items"] == 1
          and face["meta_table_exists"] is False
          and face["evicted_sessions_total"] is None
          and face["trimmed_items_total"] is None, str(face))

    print("[E] 读不出来/路径无从定位 null")
    face = SV.session_items_view(path=base)  # 目录不是库
    check("目录读不出来计数 null + error",
          face["sessions"] is None and face["total_items"] is None
          and face["error"], str(face))
    face = SV.session_items_view(env={})
    check("注入 env 无路径计数 null 不偷读真库",
          face["sessions"] is None and face["exists"] is None
          and face["note"], str(face))

    print("[F] overview 第十四面 + 只读")
    store = TopicStore(base / "topics")
    life = base / "life"
    life.mkdir()
    before = sorted(str(p.relative_to(base))
                    for p in base.rglob("*"))
    ov = SV.swarm_overview(store, life=life,
                           a2a_push_path=base / "no-push.jsonl",
                           session_db_path=db,
                           dependencies_env={
                               "ORCA_CLI_COMMAND":
                               "definitely-not-orca"})
    after = sorted(str(p.relative_to(base)) for p in base.rglob("*"))
    check("overview 十五面含 session 且计数对齐",
          set(ov) == {"gates", "tool_approvals", "panel",
                      "triggers", "a2a", "a2a_push", "guardrails",
                      "orca", "audit", "session", "dependencies", "gateway", "doctor_history", "handoff", "topology", "meta", "schema_version"}
          and ov["session"]["sessions"] == 2
          and ov["session"]["trimmed_items_total"] == 3,
          str(sorted(ov)))
    check("只读不落新文件", before == after,
          str(set(after) - set(before)))
    # Windows 不能删打开中的 sqlite 文件：退出 TemporaryDirectory
    # 前必须关连接，否则清理抛 WinError 32（POSIX 可删故不显）。
    s.close()

print("[G] dashboard Session 卡 Node 渲染")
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
        "exists": True, "sessions": 2, "total_items": 3,
        "db_file_bytes": 40960, "total_payload_bytes": 128,
        "evicted_sessions_total": 1, "evicted_items_total": 4,
        "trimmed_items_total": 3, "trimmed_payload_bytes_total": 96,
        "counters_since": "2026-12-23 10:00:00",
        "meta_table_exists": True, "bad_shape_rows": 0,
        "default_caps": {"max_items": 500, "max_bytes": 8388608,
                         "max_sessions": 1000},
        "error": "", "source": "session_items 库",
    }
    test_js = r"""
const assert = require("assert");
let html = swSession(FIXTURE);
assert.ok(html.includes("Session 历史库"), "Session 卡标题");
assert.ok(html.includes("累计淘汰 session"), "淘汰 chip");
assert.ok(html.includes("累计裁剪条目"), "裁剪 chip");
assert.ok(html.includes("计数自 2026-12-23 10:00:00 起算"), "起算明说");
assert.ok(html.includes("默认上限 500 条"), "上限口径明说");
html = swSession(null);
assert.ok(html.includes("session 计数未知"), "子面缺失明说");
assert.ok(!html.includes("<b>0</b>"), "缺失不写假 0");
html = swSession({sessions: null, error: "PermissionError: <b>denied</b>",
                  source: "session_items 库"});
assert.ok(html.includes("session 库读不到"), "读不到明说");
assert.ok(html.includes("&lt;b&gt;denied&lt;/b&gt;"), "error 转义");
assert.ok(!html.includes("<b>0</b>"), "读不到不写假 0");
html = swSession({exists: true, sessions: 1, total_items: 1,
                  db_file_bytes: 4096, total_payload_bytes: 2,
                  evicted_sessions_total: null,
                  evicted_items_total: null,
                  trimmed_items_total: null,
                  trimmed_payload_bytes_total: null,
                  counters_since: null, meta_table_exists: false,
                  bad_shape_rows: 0,
                  default_caps: {max_items: 500, max_bytes: 8388608,
                                 max_sessions: 1000},
                  error: "", source: "session_items 库"});
assert.ok(html.includes("淘汰/裁剪计数未迁移"), "未迁移明说");
assert.ok(html.includes("未知"), "未迁移计数写未知");
html = swSession({exists: false, sessions: 0, total_items: 0,
                  db_file_bytes: 0, total_payload_bytes: 0,
                  evicted_sessions_total: 0, evicted_items_total: 0,
                  trimmed_items_total: 0,
                  trimmed_payload_bytes_total: 0,
                  counters_since: null, meta_table_exists: false,
                  bad_shape_rows: 0,
                  default_caps: {max_items: 500, max_bytes: 8388608,
                                 max_sessions: 1000},
                  error: "", source: "session_items 库"});
assert.ok(html.includes("从未启用 session 历史（数过为零）"), "真零明说");
assert.ok(html.includes("<b>0</b>"), "真零照常渲染");
state.lang = "en";
html = swSession(FIXTURE);
assert.ok(html.includes("Session history store"), "英文标题");
assert.ok(html.includes("evicted sessions"), "英文 chip");
console.log("swarm session 渲染回归通过");
"""
    test_js = test_js.replace(
        "FIXTURE", json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-session-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（计数/未迁移/读不到/真零/转义/英文）",
          proc.returncode == 0
          and "swarm session 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
