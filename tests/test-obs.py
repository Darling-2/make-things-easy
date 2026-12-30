#!/usr/bin/env python3
"""观测台（/obs）只读快照、HTTP 接口与前端静态检查。

全部离线：不调模型、不写生产、不起外部端口（HTTP 只连本机临时端口）。
覆盖规格 §7 的八类：
  1. 夹具：2 个 job（running 分叉 / needs_human 合并）+ thread/delivery/life/v1
  2. obs_snapshot：排序、tokens、parent/depth、running、edges、截断
  3. 健壮性：坏行、缺字段、符号链接、超长 id、../ topic、超大线程
  4. 只读：数据目录 mtime/hash 不变；sqlite 以 mode=ro 打开
  5. API：200 / ETag 304 / 无 token 401 / 非私有网段拒绝
  6. 前端静态：node --check、无 innerHTML 数据拼接、vendor 文件存在
  7. 反向：把 parent 规则改坏后本套件的断言会红
  8. 性能：50 job × 200 条 < 1.5s；响应 < 600KB
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TMP = Path(tempfile.mkdtemp(prefix="obs-test-"))
TEAM = TMP / "team"
DATA = TMP / "data"
LIFE = TMP / "life"
HOME = TMP / "home"

os.environ.update({
    "AGENT_STACK_TEAM": str(TEAM),
    "AGENT_STACK_DATA": str(DATA),
    "AGENT_STACK_LIFE_DIR": str(LIFE),
    "AGENT_STACK_HOME": str(HOME),
    "AGENT_DASH_TOKEN": "obs-test-token",
    "AGENT_STACK_TEST": "1",
    "HOME": str(HOME),
})

P = F = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global P, F
    if cond:
        P += 1
        print(f"  ✓ {name}")
    else:
        F += 1
        FAILED.append(name)
        print(f"  ✗ {name}" + (f"\n      {detail}" if detail else ""))


def wj(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def wtext(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def wthread(job: str, lines: list) -> None:
    p = TEAM / "jobs" / job / "thread.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    out = []
    for x in lines:
        out.append(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False))
    p.write_text("\n".join(out) + "\n", encoding="utf-8")


def job(jid: str, state: str, started: str, topic: str = "t1",
        delivery: dict | None = None) -> dict:
    return {
        "id": jid,
        "goal": "夹具目标 " + jid,
        "tier": "T1",
        "priority": "P1",
        "state": state,
        "stage": state,
        "topic": topic,
        "created_at": started,
        "started_at": started,
        "finished_at": "" if state in ("running", "queued") else started,
        "attempts": 1,
        "pid": 123 if state == "running" else 0,
        "delivery": delivery or {},
    }


def msg(seq: int, frm: str, to: str, kind: str = "dispatch",
        status: str = "info", task: str = "t1", **extra) -> dict:
    out = {
        "seq": seq,
        "at": f"2026-11-01T10:00:{seq:02d}",
        "from": frm,
        "to": to,
        "kind": kind,
        "status": status,
        "round": 1,
        "task": task,
        "summary": f"{frm}->{to} #{seq}",
    }
    out.update(extra)
    return out


# ── 夹具 ─────────────────────────────────────────────────────
print("\n[1] 夹具")
for d in (TEAM / "jobs", DATA / "topics", LIFE, HOME):
    d.mkdir(parents=True, exist_ok=True)

RUN = "j-run-fork"
NEED = "j-need-merge"
HUGE = "j-huge"
MISS = "j-missing"
ESCAPE = "j-topic-escape"

run_lines = [
    msg(1, "pm", "planner", "dispatch", "info", "t1"),
    msg(2, "planner", "pm", "report", "ok", "t1", model="planner-a",
        family="A", session_id="secret-session", evidence=["ev-1"],
        tokens={"input": 10, "output": 2, "calls": 1}),
    msg(3, "pm", "executor", "dispatch", "info", "t1"),
    msg(4, "pm", "auditor", "dispatch", "info", "t1"),
    msg(5, "executor", "pm", "report", "ok", "t1",
        tokens={"input": 20, "output": 4, "calls": 2}),
    msg(6, "auditor", "pm", "report", "ok", "t1",
        tokens={"input": 30, "output": 6, "calls": 3}),
    "not-json",
    "[]",
    "bad{",
    "null",
    "42",
    "   ",
]
wthread(RUN, run_lines)
wj(TEAM / "jobs" / f"{RUN}.json", job(RUN, "running", "2026-11-01 10:00:01"))

need_lines = [
    msg(1, "pm", "executor", "dispatch", "info", "tn"),
    msg(2, "pm", "tester", "dispatch", "info", "tn"),
    msg(3, "executor", "pm", "report", "ok", "tn",
        summary="s" * 500,
        evidence=[("e" * 300) for _ in range(10)],
        blockers=[("b" * 300) for _ in range(10)],
        tokens={"input": 5, "output": 1, "calls": 1}),
    msg(4, "tester", "pm", "report", "blocked", "tn",
        blockers=["测试未过"], uncovered="移动端",
        tokens={"input": 7, "output": 2, "calls": 1}),
    msg(5, "pm", "human", "decision", "blocked", ""),
]
wthread(NEED, need_lines)
wj(TEAM / "jobs" / f"{NEED}.json",
   job(NEED, "needs_human", "2026-11-01 09:00:01",
       delivery={"state": "partial", "partial": True, "reason": "需人工"}))

huge_lines = [msg(i, "pm", "executor" if i % 2 else "planner",
                  "dispatch", "info", "th") for i in range(1, 521)]
wthread(HUGE, huge_lines)
wj(TEAM / "jobs" / f"{HUGE}.json", job(HUGE, "done", "2026-11-01 08:00:01"))

wthread(MISS, [{"seq": 1}, {"seq": 2, "from": "pm", "to": "executor",
                             "kind": "dispatch"},
               {"seq": 3, "from": "executor", "to": "pm", "kind": "report"}])
wj(TEAM / "jobs" / f"{MISS}.json", job(MISS, "done", "2026-11-01 07:00:01"))

wthread(ESCAPE, [msg(1, "pm", "planner"), msg(2, "planner", "pm",
                                             "report", "ok")])
wj(TEAM / "jobs" / f"{ESCAPE}.json", job(ESCAPE, "done", "2026-11-01 06:00:01",
                                         topic="../escape"))

# 符号链接 job 目录、符号链接 job json、超长 id、坏 json
wj(TEAM / "jobs" / "j-dirlink.json", job("j-dirlink", "done", "2026-11-01 05:00:01"))
os.symlink(TEAM / "jobs" / RUN, TEAM / "jobs" / "j-dirlink")
os.symlink(TEAM / "jobs" / f"{RUN}.json", TEAM / "jobs" / "j-filelink.json")
long_id = "j-" + "a" * 100
wj(TEAM / "jobs" / f"{long_id}.json", job(long_id, "done", "2026-11-01 04:00:01"))
wtext(TEAM / "jobs" / "j-bad.json", "{ not json")

# topic / delivery / ledger / queue
wj(DATA / "topics" / "t1" / "delivery.json",
   {"state": "done", "tier": "T1", "tasks": [], "tokens": {"input": 1}})
wj(DATA / "topics" / "t1" / "ledger.json",
   {"tasks": {"t1": {"state": "pending"}, "t2": {"state": "succeeded"}}})
for i in range(2):
    wj(DATA / "topics" / "t1" / "queue" / "human" / f"resp-{i}.json",
       {"id": f"resp-{i}", "content": "回执"})
os.symlink(DATA / "topics" / "t1", DATA / "topics" / "t-link")
wj(DATA / "escape" / "delivery.json", {"state": "done", "secret": "LEAK"})

# life
wj(LIFE / "state.json", {
    "cycles": 4,
    "attempts": [{"attempt": "a-old", "verdict": "reject",
                  "at": "2026-11-01 09:00:00"}],
    "integrated": [{"attempt": "i-1", "at": "2026-11-01 08:00:00",
                    "problem": "文档缺用法", "files": ["docs/A.md"]}],
})
# 另一本账：内容刻意与 conductor 那份**不同**，用来证明"读哪本"由引擎决定，
# 而不是两份碰巧长得一样、断言恒真。
wj(LIFE / "flow.json", {"stage": "planning", "done": 2, "fails": 1})
(LIFE / "attempts" / "20261101-120000").mkdir(parents=True, exist_ok=True)

# v1 队列 / 任务 / 日志 / 消息
for i in range(65):
    wj(HOME / ".hermes" / "autonomous" / "message_queue" / "human" / f"m{i}.json",
       {"sender": "worker", "content": f"v1 msg {i}",
        "timestamp": "2026-11-01T09:00:00"})
wj(HOME / ".hermes" / "autonomous" / "message_queue" / "worker" / "w0.json",
   {"sender": "human", "content": "work", "timestamp": "2026-11-01T09:01:00"})
wj(HOME / ".hermes" / "autonomous" / "tasks" / "completed" / "done1.json",
   {"task_id": "done1"})
wtext(HOME / ".hermes" / "autonomous" / "logs" / "agent-bridge.log",
      "2026-11-01 10:00:00 [info] delivered\n"
      "2026-11-01 10:00:01 [info] finished\n")

db = HOME / ".hermes" / "state.db"
conn = sqlite3.connect(db)
conn.execute("create table sessions (started_at real, input_tokens integer, "
             "output_tokens integer, api_call_count integer)")
now = time.time()
conn.execute("insert into sessions values (?,?,?,?)", (now, 100, 20, 3))
conn.execute("insert into sessions values (?,?,?,?)",
             (now - 2 * 86400, 999, 999, 999))
conn.commit()
conn.close()

check("夹具：5 个有效 job", len(list((TEAM / "jobs").glob("*.json"))) >= 5)
check("夹具：线程 10+ 条（含坏行）", len(run_lines) >= 10)

# The documented direct invocation must bootstrap src without PYTHONPATH.
dashboard_env = os.environ.copy()
dashboard_env.pop("PYTHONPATH", None)
dashboard_help = subprocess.run(
    [sys.executable, str(ROOT / "scripts" / "agent-dashboard.py"), "--help"],
    cwd=str(ROOT), env=dashboard_env, capture_output=True, text=True,
    encoding="utf-8", errors="replace", timeout=15)
check("dashboard documented entry starts without PYTHONPATH",
      dashboard_help.returncode == 0 and "usage:" in dashboard_help.stdout,
      dashboard_help.stderr[-500:])

# ── 导入被测脚本 ─────────────────────────────────────────────
spec = importlib.util.spec_from_file_location(
    "agent_dashboard_obs", ROOT / "scripts" / "agent-dashboard.py")
DASH = importlib.util.module_from_spec(spec)
spec.loader.exec_module(DASH)
# obs 的实现在 scripts/obs_snapshot.py（v2 分支移植时拆出来的模块），
# 看板只是 import 它并转出符号。所以桩要打在**模块自己**身上，
# 打在 DASH 上不影响 OBS 内部的调用。
# （2026-11-15：_query_states 收编为公共名 query_states——看板的
# services() 现在也走 OBS.query_states，桩对两边同时生效。）
DASH.OBS.query_states = lambda names, user_scope: {
    n: ("active" if n == "agent-conductor" else "inactive") for n in names}
# "该谁开车"也要打桩：不然这一栏显示哪本账取决于跑测试这台机器恰好启用了谁，
# 断言就成了碰运气（而"切了引擎但页面还在报上一任的数"正是要钉住的行为）。
DASH.OBS._expected_loop = lambda: "agent-flow"
check("DASH_TOKEN 使用测试令牌", DASH.DASH_TOKEN == "obs-test-token")

# ── 2. obs_snapshot ──────────────────────────────────────────
print("\n[2] obs_snapshot")
snap = DASH.obs_snapshot()
by_id = {j["id"]: j for j in snap["jobs"]}

check("job 数不超过 20", len(snap["jobs"]) <= 20, str(len(snap["jobs"])))
check("needs_human 置顶（尽管 started_at 更早）", snap["jobs"][0]["id"] == NEED,
      str([j["id"] for j in snap["jobs"]]))
check("running 紧随其后", snap["jobs"][1]["id"] == RUN,
      str([j["id"] for j in snap["jobs"]]))
check("符号链接 job 目录被拒", "j-dirlink" not in by_id)
check("符号链接 job json 被拒", "j-filelink" not in by_id)
check("超长 id 被拒", long_id not in by_id)
check("坏 json job 被跳过", "j-bad" not in by_id)

run = by_id[RUN]
check("running job 线程有效行 = 6", len(run["nodes"]) == 6, str(len(run["nodes"])))
check("node tokens 求和", run["tokens"] == {"input": 60, "output": 12, "calls": 6},
      str(run["tokens"]))
check("session_id 已脱敏", run["nodes"][1]["session_id"] == "")
check("has_session 保留", run["nodes"][1]["has_session"] is True)
check("summary 截断到 400", len(by_id[NEED]["nodes"][2]["summary"]) == 400,
      str(len(by_id[NEED]["nodes"][2]["summary"])))
check("evidence 截断 8×200",
      len(by_id[NEED]["nodes"][2]["evidence"]) == 8
      and all(len(x) <= 200 for x in by_id[NEED]["nodes"][2]["evidence"]))
check("blockers 截断 8×200",
      len(by_id[NEED]["nodes"][2]["blockers"]) == 8
      and all(len(x) <= 200 for x in by_id[NEED]["nodes"][2]["blockers"]))

ids = [n["id"] for n in run["nodes"]]
parents = {n["seq"]: n["parent"] for n in run["nodes"]}
depths = {n["seq"]: n["depth"] for n in run["nodes"]}
check("dispatch parent = 最近 pm 节点",
      parents[3] == f"{RUN}:1" and parents[4] == f"{RUN}:3",
      str(parents))
check("report parent = 同 task 同 role 的 dispatch",
      parents[2] == f"{RUN}:1" and parents[5] == f"{RUN}:3"
      and parents[6] == f"{RUN}:4", str(parents))
check("depth 规则（dispatch=1 / report=2）",
      depths[1] == 1 and depths[2] == 2 and depths[3] == 1 and depths[5] == 2,
      str(depths))
check("running 标记只在最后一条报告",
      run["nodes"][-1]["running"] is True
      and not any(n["running"] for n in run["nodes"][:-1]))
check("edges 完整且 parent 都存在",
      len(run["edges"]) == 5
      and all(e["from"] in ids and e["to"] in ids for e in run["edges"]))
need = by_id[NEED]
check("pm→human decision depth=0", need["nodes"][-1]["depth"] == 0)
check("pm→human decision parent=上一节点",
      need["nodes"][-1]["parent"] == need["nodes"][-2]["id"])
check("needs_human job 不标 running",
      not any(n["running"] for n in need["nodes"]))
check("超大线程每 job 最多 300 条",
      len(by_id[HUGE]["nodes"]) == 300, str(len(by_id[HUGE]["nodes"])))
check("缺字段消息被补空而不是崩",
      by_id[MISS]["nodes"][0]["from"] == ""
      and by_id[MISS]["nodes"][0]["tokens"] == {"input": 0, "output": 0, "calls": 0})
check("../ topic 不读取外部 delivery", by_id[ESCAPE]["delivery"] == {},
      str(by_id[ESCAPE]["delivery"]))
check("topic 目录符号链接被拒",
      all(t["topic"] != "t-link" for t in snap["topics"]))
check("topic 队列统计", any(t["topic"] == "t1" and t["queue"]["human"] == 2
                          and t["queue"]["queued"] == 1 for t in snap["topics"]),
      str(snap["topics"]))
check("job 无 delivery 时回退 topic delivery",
      by_id[RUN]["delivery"].get("state") == "done")
check("v1 消息上限 60", len(snap["v1"]["messages"]) == 60,
      str(len(snap["v1"]["messages"])))
check("v1 队列统计", snap["v1"]["queue"] == {"human": 65, "worker": 1},
      str(snap["v1"]["queue"]))
check("health 统计", snap["health"]["running_jobs"] == 1
      and snap["health"]["needs_human"] == 1,
      str(snap["health"]))
check("今日 tokens 只算今天",
      snap["health"]["tokens_today"] == {"input": 100, "output": 20, "calls": 3},
      str(snap["health"]["tokens_today"]))
check("life attempts 含 state 与目录",
      len(snap["life"]["attempts"]) == 2
      and any(a["id"] == "a-old" for a in snap["life"]["attempts"]),
      str(snap["life"]["attempts"]))
check("services 形状：推进器在列且标'该开'",
      len(snap["services"]) == len(DASH.OBS_SERVICES) + 1
      and sum(1 for s in snap["services"] if s.get("loop")) == 1
      and sum(1 for s in snap["services"] if s.get("expected")) == 1
      and all("unit" in s and "state" in s for s in snap["services"]),
      str(snap["services"]))
check("life.loop 读的是该开车引擎的账（flow → flow.json）",
      snap["life"]["loop"].get("stage") == "planning"
      and "conductor" not in snap["life"], str(snap["life"]["loop"]))
# 反向：把"该谁开"打桩成 flow，同一份夹具必须读到 flow.json 那本账。
DASH.OBS._expected_loop = lambda: "agent-flow"
_flowed = DASH.OBS._obs_life_out(LIFE, DASH.OBS._loop_state_file())
DASH.OBS._expected_loop = lambda: "agent-conductor"
check("切到 flow 之后读 flow.json（不拿上一任的累计冒充现任成绩）",
      _flowed["loop"].get("stage") == "planning", str(_flowed["loop"]))
sources = {e["source"] for e in snap["events"]}
check("events 覆盖 team/life/queue/bridge",
      {"team", "life", "queue", "bridge"} <= sources, str(sources))
check("events 上限 200", len(snap["events"]) <= 200, str(len(snap["events"])))
check("响应 < 600KB",
      len(json.dumps(snap, ensure_ascii=False).encode()) < 600_000)

# ── 3. 健壮性补充（不崩 + 无泄漏）───────────────────────────
print("\n[3] 健壮性")
bad_thread = TEAM / "jobs" / RUN / "thread.jsonl"
check("坏 jsonl 行不产生节点", all("not-json" not in json.dumps(n) for n in run["nodes"]))
check("线程文件仍可读", bad_thread.is_file())
check("job 目录符号链接不产生节点",
      "j-dirlink" not in by_id or by_id["j-dirlink"]["nodes"] == [])
check("外部 delivery 未被读入（无 LEAK）",
      "LEAK" not in json.dumps(snap, ensure_ascii=False))

# ── 4. 只读 ─────────────────────────────────────────────────
print("\n[4] 只读")


def tree_digest(root: Path) -> str:
    rows = []
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_symlink():
            rows.append((rel, "link", os.readlink(p)))
        elif p.is_file():
            st = p.stat()
            rows.append((rel, st.st_mtime_ns, st.st_size,
                         hashlib.sha256(p.read_bytes()).hexdigest()))
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


digests_before = {str(r): tree_digest(r) for r in (TEAM, DATA, LIFE, HOME)}
connect_calls: list[str] = []
_orig_connect = sqlite3.connect


def _rec_connect(*a, **k):
    # sqlite3.connect(database, timeout=..., uri=True)：database 可能是
    # 位置参数，也可能以关键字传入；不能把参数名写成 uri，否则
    # connect(uri_path, uri=True) 会因重名直接 TypeError（不是被测代码的问题）。
    database = a[0] if a else k.get("database", "")
    connect_calls.append(str(database))
    return _orig_connect(*a, **k)


sqlite3.connect = _rec_connect
try:
    snap2 = DASH.obs_snapshot()
finally:
    sqlite3.connect = _orig_connect
digests_after = {str(r): tree_digest(r) for r in (TEAM, DATA, LIFE, HOME)}
check("快照前后数据目录 mtime/hash 不变", digests_before == digests_after,
      str({k: (digests_before[k] == digests_after[k]) for k in digests_before}))
check("sqlite 以 mode=ro 打开",
      bool(connect_calls) and all("mode=ro" in x for x in connect_calls),
      str(connect_calls))
check("两次快照 job 数一致", len(snap2["jobs"]) == len(snap["jobs"]))

# ── 5. API / ETag ────────────────────────────────────────────
print("\n[5] API")
srv = DASH.DashboardHTTPServer(("127.0.0.1", 0), DASH.Handler)
port = srv.server_address[1]
th = threading.Thread(target=srv.serve_forever, daemon=True)
th.start()
TOKEN = "obs-test-token"
check("HTTP 线程有界且 backlog 足够", srv.daemon_threads
      and srv.request_queue_size >= 64, str(srv.request_queue_size))
for _ in range(32):
    assert srv._slots.acquire(blocking=False)
_over_a, over_b = socket.socketpair()
try:
    srv.process_request(_over_a, ("127.0.0.1", 1))
    over_b.settimeout(2)
    raw = over_b.recv(4096)
    check("过载返回 503 与 Retry-After", b"503 Service Unavailable" in raw
          and b"Retry-After: 1" in raw, raw[:200])
    check("过载不占用 worker 槽", not srv._slots.acquire(blocking=False))
finally:
    for _ in range(32):
        srv._slots.release()
    over_b.close()


def req(path: str, headers: dict | None = None):
    c = HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path, headers=headers or {})
    r = c.getresponse()
    body = r.read()
    out = (r.status, dict(r.getheaders()), body)
    c.close()
    return out


def post(path: str, payload, headers: dict | None = None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    c = HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", path, body=body, headers={"Content-Type": "application/json",
                                                **(headers or {})})
    r = c.getresponse()
    out = (r.status, dict(r.getheaders()), r.read())
    c.close()
    return out


try:
    code, _h, body = req(f"/api/obs?t={TOKEN}")
    check("/api/obs 200", code == 200, str(code))
    parsed = json.loads(body.decode())
    check("/api/obs demo=false", parsed.get("demo") is False)
    etag = _h.get("ETag") or ""
    check("/api/obs 带 ETag", etag.startswith('"') and etag.endswith('"'), etag)

    code304, h304, body304 = req(f"/api/obs?t={TOKEN}",
                                 {"If-None-Match": etag})
    check("If-None-Match → 304", code304 == 304, str(code304))
    check("304 无 body", body304 == b"")
    check("304 仍带 ETag", h304.get("ETag") == etag)

    os.utime(TEAM / "jobs" / RUN / "thread.jsonl",
             (time.time() + 5, time.time() + 5))
    code_new, h_new, _b = req(f"/api/obs?t={TOKEN}",
                              {"If-None-Match": etag})
    check("线程 mtime 变 → ETag 变、返回 200", code_new == 200
          and h_new.get("ETag") != etag,
          f"{code_new} {h_new.get('ETag')} vs {etag}")

    code401, _h401, _b401 = req("/api/obs")
    check("无 token → 401", code401 == 401, str(code401))

    code302, h302, _b302 = req(f"/obs?t={TOKEN}")
    _sc302 = h302.get("Set-Cookie") or ""
    check("/obs?t= → 302 并种会话 cookie（非 token 本体）", code302 == 302
          and h302.get("Location") == "/obs"
          and "dash_session=" in _sc302 and TOKEN not in _sc302,
          f"{code302} {h302.get('Location')} {_sc302}")

    codejs, _hj, bodyjs = req(f"/vendor/light-ui/light-ui.js?t={TOKEN}")
    check("vendor light-ui.js 可加载", codejs == 200
          and b"LancerLight" in bodyjs, str(codejs))
    codecss, _hc, _bc = req(f"/vendor/light-ui/running-border.css?t={TOKEN}")
    check("vendor running-border.css 可加载", codecss == 200, str(codecss))

    # 控制台 css/js 已抽为同源静态文件：与页面同一道鉴权门（浏览器靠
    # 登录 cookie 加载），白名单精确路由，ETag 条件缓存照旧。
    _ck0 = {"Cookie": _sc302.split(";")[0]}  # 会话 cookie（旧 dash_token 已失效）
    for _asset, _ctype in (("/console.css", "text/css"),
                           ("/console.js", "text/javascript")):
        _c, _h, _b = req(_asset, _ck0)
        check(f"{_asset} cookie 可加载且类型正确",
              _c == 200 and (_h.get("Content-Type") or "").startswith(_ctype)
              and len(_b) > 10000, f"{_c} {_h.get('Content-Type')}")
        _c304, _h304, _b304 = req(
            _asset, {**_ck0, "If-None-Match": _h.get("ETag") or ""})
        check(f"{_asset} 条件缓存 304",
              _c304 == 304 and _b304 == b""
              and _h304.get("Cache-Control")
              == "private,max-age=0,must-revalidate", str(_c304))
        _c401, _h401, _b401 = req(_asset)
        check(f"{_asset} 无令牌 → 401", _c401 == 401, str(_c401))
    for _bad in ("/dashboard/console.css", "/console.js/extra",
                 "/console.css.bak"):
        _c, _h, _b = req(_bad, _ck0)
        check(f"非白名单静态路径 {_bad} → 404", _c == 404, str(_c))

    # dashboard 收敛：/console 是唯一入口，旧路径 302 到规范路由并保留
    # 深链查询键；带对令牌的旧路径顺手种 cookie 并摘掉 t。
    _ck = {"Cookie": _sc302.split(";")[0]}  # 登录会话 cookie
    _cold, _hold, _bold = req("/console", {"Cookie": f"dash_token={TOKEN}"})
    check("旧 dash_token cookie 已失效（给登录页）",
          "DASH_TOKEN" in _bold.decode("utf-8", "replace"), str(_cold))
    for _old, _dest in (("/", "/console"), ("/index.html", "/console"),
                        ("/console.html", "/console"),
                        ("/flow.html", "/flow"), ("/obs.html", "/obs")):
        _c, _h, _b = req(_old, _ck)
        check(f"旧路径 {_old} → 302 {_dest}",
              _c == 302 and _h.get("Location") == _dest,
              f"{_c} {_h.get('Location')}")
    _c, _h, _b = req("/?tab=logic&topic=x", _ck)
    check("旧路径重定向保留深链查询键",
          _c == 302 and _h.get("Location") == "/console?tab=logic&topic=x",
          f"{_c} {_h.get('Location')}")
    _c, _h, _b = req(f"/obs.html?demo=1&t={TOKEN}")
    check("旧路径带令牌 → 种 cookie、摘 t、留 demo",
          _c == 302 and _h.get("Location") == "/obs?demo=1"
          and "dash_session=" in (_h.get("Set-Cookie") or ""),
          f"{_c} {_h.get('Location')}")
    _c, _h, _b = req("/console.html")
    check("无令牌旧路径先重定向（落点再给登录页）",
          _c == 302 and _h.get("Location") == "/console",
          f"{_c} {_h.get('Location')}")
    _c, _h, _b = req("/console")
    check("无令牌 /console 给登录页", _c == 200
          and "DASH_TOKEN" in _b.decode("utf-8", "replace"), str(_c))
    _c, _h, _b = req("/consolea", _ck)
    check("/consolea 已退役 → 404", _c == 404, str(_c))
    _c, _h, _b = req("/base.css", _ck)
    check("/base.css 已删除 → 404", _c == 404, str(_c))
    checker, _hroot, _broot = req("/console", _ck)
    check("/console 唯一入口 200", checker == 200, str(checker))
    _cd, _hd, _bd = req("/console?tab=logic&topic=x", _ck)
    check("/console 深链查询串 200 且引用抽出的 css/js",
          _cd == 200 and b'href="/console.css"' in _bd
          and b'src="/console.js"' in _bd, str(_cd))
    check("HTML 带 CSP 与点击劫持防护",
          "default-src 'self'" in (_hroot.get("Content-Security-Policy") or "")
          and "frame-ancestors 'none'" in (_hroot.get("Content-Security-Policy") or "")
          and _hroot.get("X-Frame-Options") == "DENY"
          and _hroot.get("X-Content-Type-Options") == "nosniff",
          str(_hroot))
    etag = _hroot.get("ETag")
    code304, h304, body304 = req("/console", {**_ck,
                                              "If-None-Match": etag or ""})
    check("HTML 条件缓存返回 304", code304 == 304 and body304 == b""
          and h304.get("ETag") == etag
          and h304.get("Cache-Control") == "private,no-cache", str((code304, h304)))
    codeflow, _hf, _bflow = req("/flow", _ck)
    check("/flow 子视图 200", codeflow == 200, str(codeflow))
    codeobs, _ho, _bobs = req("/obs", _ck)
    check("/obs 子视图 200", codeobs == 200, str(codeobs))
    check("控制台导航可达子视图",
          'href="/flow"' in _broot.decode("utf-8", "replace")
          and 'href="/obs"' in _broot.decode("utf-8", "replace"))
    check("子视图可返回唯一入口",
          'href="/console"' in _bflow.decode("utf-8", "replace")
          and 'href="/console"' in _bobs.decode("utf-8", "replace"))
    codestate, _hs, _bs = req(f"/api/state?t={TOKEN}")
    check("/api/state 兼容", codestate == 200, str(codestate))
    # 角色化凭据负向：read 不能 POST、operate 不能批准、旧单 token 全权
    with patch.object(DASH, "DASH_ROLE_TOKENS",
                      {"read": "read-tok", "operate": "op-tok",
                       "approve": "ap-tok"}), \
            patch.object(DASH, "DASH_TOKEN", ""):
        _cr, _hr, _br = req("/api/console/topics?t=read-tok")
        check("read 令牌可读", _cr == 200, str(_cr))
        _cr, _hr, _br = post("/api/console/action?t=read-tok",
                             {"action": "noop"})
        check("read 令牌 POST 被拒", _cr == 403, str(_cr))
        _co, _ho, _bo = post("/api/console/action?t=op-tok",
                             {"action": "outbox_approve", "name": "x",
                              "item": "y"})
        check("operate 令牌批准被拒", _co == 403, str(_co))
        _ca, _ha, _ba = post("/api/console/action?t=ap-tok",
                             {"action": "outbox_approve", "name": "x",
                              "item": "y"})
        check("approve 令牌可达 decide（业务层拒绝非角色拒绝）",
              _ca != 403, str(_ca))
    _cl, _hl, _bl = post("/api/console/action?t=" + TOKEN,
                         {"action": "outbox_approve", "name": "x",
                          "item": "y"})
    check("旧单 token 兼容全权（approve）", _cl != 403, str(_cl))
    # 登出失效：会话 cookie 登出后同 cookie 不再放行
    _clo, _hlo, _blo = post("/api/console/logout", {}, _ck)
    _cafter, _hafter, _bafter = req("/api/console/topics", _ck)
    check("登出后会话失效", _clo == 200 and _cafter == 401,
          f"{_clo} {_cafter}")
    _cr2, _hr2, _br2 = req(f"/obs?t={TOKEN}")
    _ck = {"Cookie": (_hr2.get("Set-Cookie") or "").split(";")[0]}
    c413, _h413, _b413 = post(f"/api/console/action?t={TOKEN}", b"x" * 70000)
    check("超限 JSON 体返回 413", c413 == 413, str(c413))
    with patch.object(DASH.CONSOLE, "topics", return_value=[]) as topic_producer:
        req(f"/api/console/topics?t={TOKEN}")
        req(f"/api/console/topics?t={TOKEN}")
        cached_calls = topic_producer.call_count
        post(f"/api/console/action?t={TOKEN}", {"action": "noop"})
        req(f"/api/console/topics?t={TOKEN}")
    check("API 同路由合并且写操作失效缓存", cached_calls == 1
          and topic_producer.call_count == 2, str(topic_producer.call_count))
    _code_etag, _h_etag, _body_etag = req(f"/api/console/topics?t={TOKEN}")
    _api_etag = _h_etag.get("ETag")
    _code_notmod, _h_notmod, _body_notmod = req(f"/api/console/topics?t={TOKEN}",
                                                {"If-None-Match": _api_etag or ""})
    check("未变化 JSON API 返回 304", _code_notmod == 304 and _body_notmod == b""
          and _h_notmod.get("ETag") == _api_etag
          and _h_notmod.get("Cache-Control") == "no-cache", str(_code_notmod))
    _pulse_code, _pulse_h, _pulse_body = req(f"/api/console/pulse?t={TOKEN}")
    _pulse = json.loads(_pulse_body)
    _pulse_etag = _pulse_h.get("ETag")
    _pulse304_code, _pulse304_h, _pulse304_body = req(f"/api/console/pulse?t={TOKEN}",
                                                      {"If-None-Match": _pulse_etag or ""})
    check("轻量心跳形状与 304", _pulse_code == 200
          and set(_pulse) == {"engine", "services", "labels"}
          and _pulse304_code == 304 and _pulse304_body == b""
          and _pulse304_h.get("ETag") == _pulse_etag, str(_pulse_code))
    c400, _h400, _b400 = post(f"/api/console/action?t={TOKEN}", [])
    check("JSON 数组返回 400", c400 == 400, str(c400))
    c403, _h403, _b403 = post(f"/api/console/action?t={TOKEN}", {"action": "noop"},
                              {"Origin": "http://evil.example:9200"})
    check("伪造同源子串返回 403", c403 == 403, str(c403))
    rate_code = 200
    rate_headers = {}
    for _ in range(31):
        rate_code, rate_headers, _ = post(f"/api/console/limits?t={TOKEN}",
                                          {"path": "invalid", "value": 1})
    check("限额写入共享限速并带 Retry-After", rate_code == 429
          and rate_headers.get("Retry-After") == "300", str(rate_code))

    class Fake:
        _client_ok = DASH.Handler._client_ok
        _host_ok = DASH.Handler._host_ok
        _network_ok = DASH.Handler._network_ok
        _token_ok = DASH.Handler._token_ok
        _auth_role = DASH.Handler._auth_role
        _cookie = DASH.Handler._cookie

        def __init__(self, host, path="/api/obs"):
            self.client_address = (host, 12345)
            self.path = path
            # Host 门（防 DNS rebinding）：合法请求带 IP 字面量 Host。
            self.headers = {"Host": "127.0.0.1:9200"}

    check("公网来源拒绝", Fake("8.8.8.8", f"/api/obs?t={TOKEN}")._client_ok() is False)
    check("172.40 不在私有段", Fake("172.40.1.1", f"/api/obs?t={TOKEN}")._client_ok() is False)
    _private_fixture = ".".join(map(str, (192, 168, 1, 9)))
    check("192.168 私有段接受", Fake(_private_fixture, f"/api/obs?t={TOKEN}")._client_ok() is True)
    check("私有段无 token 拒绝", Fake("127.0.0.1")._client_ok() is False)
    check("回环带 token 接受",
          Fake("127.0.0.1", f"/api/obs?t={TOKEN}")._client_ok() is True)
    _rebind = Fake("127.0.0.1", f"/api/obs?t={TOKEN}")
    _rebind.headers = {"Host": "evil.example:9200"}
    check("域名 Host 拒绝（防 DNS rebinding）", _rebind._client_ok() is False)
finally:
    srv.shutdown()
    srv.server_close()
    th.join(timeout=3)

# ── 6. 前端静态检查 ──────────────────────────────────────────
print("\n[6] 前端静态")
_old_team = os.environ.get("AGENT_STACK_TEAM")
os.environ["AGENT_STACK_TEAM"] = str(TMP / "no-team")
check("无 team job 的 fallback 快照不签发 ETag", DASH.obs_etag() == "")
if _old_team is None:
    os.environ.pop("AGENT_STACK_TEAM", None)
else:
    os.environ["AGENT_STACK_TEAM"] = _old_team
DASH._CACHE.clear()
_cache_calls = []
_cache_lock = threading.Lock()

def slow_cache():
    with _cache_lock:
        _cache_calls.append(1)
    time.sleep(0.05)
    return "cached"
_cache_results = []
_cache_threads = [threading.Thread(target=lambda: _cache_results.append(
    DASH.cached("test-singleflight", 5, slow_cache))) for _ in range(8)]
for _thread in _cache_threads:
    _thread.start()
for _thread in _cache_threads:
    _thread.join(timeout=3)
check("旧看板并发缓存未命中只计算一次", len(_cache_calls) == 1
      and _cache_results == ["cached"] * 8, str(_cache_calls))
DASH._CACHE.clear()
from agent_stack.runtime import platform_resources as PR  # noqa: E402
with patch.object(DASH.Path, "read_text", side_effect=PermissionError("denied")), \
     patch.object(PR, "memory_status",
                  return_value=PR.MemoryReading(None, None, "test", "PermissionError: denied")):
    broken_resources = DASH.resources()
    broken_rsi = DASH.rsi_state()
check("读失败不伪装成零内存", broken_resources["mem_total_mb"] is None
      and broken_resources["mem_avail_mb"] is None
      and broken_resources["mem_used_pct"] is None
      and broken_resources["error"], str(broken_resources))
check("RSI 读失败不伪装成零", broken_rsi["ticks"] is None
      and broken_rsi["counter"] is None and broken_rsi["error"], str(broken_rsi))

class HtmlResponse:
    def __enter__(self):
        return self
    def __exit__(self, *_args):
        return False
    def read(self, _n):
        return b"<html>not json</html>"

with patch("urllib.request.urlopen", return_value=HtmlResponse()):
    broken_gateways = DASH.gateways()
check("200 HTML 不伪装成模型网关存活", all(not row["up"] and row["models"] is None
      for row in broken_gateways[:2]), str(broken_gateways))
html_path = ROOT / "dashboard" / "obs.html"
html = html_path.read_text(encoding="utf-8")
check("obs.html 存在", html_path.is_file())
check("base.css 死文件已删", not (ROOT / "dashboard" / "base.css").exists())
check("PAGE_ROUTES 文件齐全且为唯一页面表",
      set(DASH.PAGE_ROUTES) == {"/console", "/flow", "/obs", "/cockpit"}
      and all((DASH.DASH_DIR / f).is_file()
              for f in DASH.PAGE_ROUTES.values())
      and set(DASH.LEGACY_REDIRECTS.values()) <= set(DASH.PAGE_ROUTES)
      and not (set(DASH.LEGACY_REDIRECTS) & set(DASH.PAGE_ROUTES)))
check("禁止把数据拼进 innerHTML", "innerHTML" not in html)
check("引用 light-ui.js", "/vendor/light-ui/light-ui.js" in html)
check("引用 running-border.css", "/vendor/light-ui/running-border.css" in html)
check("使用 createLightLayer", "createLightLayer" in html)
check("使用 emit({", ".emit({" in html)
check("使用 pause/resume/destroy",
      ".pause()" in html and ".resume()" in html and ".destroy()" in html)
check("减少动态效果", "prefers-reduced-motion" in html)
check("演示模式标注", "demo=1" in html and "演示数据" in html)
check("节点/气泡锚点", 'data-anchor' in html and 'data-bubble' in html
      and 'data-model-for' in html)
check("无外链", not re.search(r'(?:src|href)\s*=\s*["\']https?://', html))
check("正文使用 textContent", html.count("textContent") > 10)

vendor = ROOT / "dashboard" / "vendor" / "light-ui"
for name in ("light-ui.js", "running-border.css", "LICENSE", "NOTICE", "README.md"):
    check(f"vendor/{name} 存在", (vendor / name).is_file())
notice = (vendor / "NOTICE").read_text(encoding="utf-8")
license_text = (vendor / "LICENSE").read_text(encoding="utf-8")
check("NOTICE 写明 Lancer 来源", "Lancer" in notice and "pi-gui" in notice)
check("LICENSE 为 MIT", "MIT License" in license_text)

scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
inline = max(scripts, key=len) if scripts else ""
inline_path = TMP / "obs-inline.js"
inline_path.write_text(inline, encoding="utf-8")

# G2：演示模式要有自动光效，且只在 demo 内运行、可停止清理。
demo_fn = inline.split("function demoLightTick()", 1)[-1] \
    .split("function stopDemoLight()", 1)[0] if "function demoLightTick()" in inline else ""
check("demo 自动光效函数存在",
      "function demoLightTick()" in inline
      and "function startDemoLight()" in inline
      and "function stopDemoLight()" in inline)
check("demo 光效调用 state.light.emit", "state.light.emit({" in demo_fn)
check("demo 光效 id 带轮次且自增",
      '"demo-" + state.demoLightRound' in demo_fn
      and "state.demoLightSeq += 1" in demo_fn)
check("demo 光效不受 state.flown 阻挡", "state.flown" not in demo_fn)
check("demo 光效只在 demo 且未暂停/隐藏时运行",
      "!state.demo || state.paused || document.hidden" in demo_fn)
check("demo 光效找不到锚点/不可见时跳过",
      "if (!ids.length) return" in demo_fn and "demoAnchorPair(id)" in demo_fn
      and "demoNodeVisible" in inline)
check("demo 光效有 clearInterval 清理",
      "window.clearInterval(state.demoLightTimer)" in inline)
check("离开 demo/暂停/隐藏/卸载都会停止光效",
      inline.count("stopDemoLight();") >= 4)
check("光效开关与演示 banner 共存",
      'id="btn-lightfx"' in html and 'id="demo-banner"' in html)

console_path = ROOT / "dashboard" / "console.html"
console_html = console_path.read_text(encoding="utf-8")
# 样式/脚本已抽出为同源静态文件：页面只留标记 + 一行主题引导，
# 引用顺序（vendor css → console.css、防闪烁引导在样式前）不得漂移。
check("console.html 引用同源 css/js",
      '<link rel="stylesheet" href="/console.css">' in console_html
      and '<script src="/console.js"></script>' in console_html)
check("console.html 无内联样式块与大脚本",
      "<style" not in console_html
      and all(len(s) < 500 for s in re.findall(
          r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", console_html, re.S)))
check("console 引用顺序：主题引导 → vendor css → console.css",
      console_html.index("as-theme")
      < console_html.index("/vendor/light-ui/running-border.css")
      < console_html.index("/console.css"))
check("STATIC_ROUTES 文件齐全且不与页面/旧路径重叠",
      all((DASH.DASH_DIR / rel).is_file()
          for rel, _ct in DASH.STATIC_ROUTES.values())
      and not (set(DASH.STATIC_ROUTES) & set(DASH.PAGE_ROUTES))
      and not (set(DASH.STATIC_ROUTES) & set(DASH.LEGACY_REDIRECTS)))
console_inline = (ROOT / "dashboard" / "console.js").read_text(
    encoding="utf-8")
console_inline_path = ROOT / "dashboard" / "console.js"
# 同名函数声明后者覆盖前者：closeTopic 曾被 async 版覆盖，导航无参
# 调用弹「终止主题 undefined」。锁死无重复声明 + 两个入口各就其位。
_fn_names = re.findall(r"(?m)^(?:async )?function ([A-Za-z_$][\w$]*)",
                       console_inline)
check("console.js 无重复顶层函数声明",
      len(_fn_names) == len(set(_fn_names)),
      str([n for n in set(_fn_names) if _fn_names.count(n) > 1]))
check("clearTopicHash 与 closeTopic(name) 分工明确",
      "function clearTopicHash()" in console_inline
      and "async function closeTopic(name)" in console_inline
      and "closeTopic();" not in console_inline)
check("控制台 GET 单飞与超时", "GET_INFLIGHT" in console_inline
      and "AbortController" in console_inline and "20000" in console_inline)
check("控制台 JSON 条件请求缓存", "HTTP_CACHE" in console_inline
      and "If-None-Match" in console_inline and "r.status === 304" in console_inline)
check("控制台全局刷新单飞与项目树合并", "REFRESH_INFLIGHT" in console_inline
      and "refreshOnce" in console_inline and "PROJECT_TREE_INFLIGHT" in console_inline)
check("控制台非总览使用轻量心跳", "loadPulse" in console_inline
      and "/api/console/pulse" in console_inline
      and 'state.tab === "overview") tasks.push(loadOverview())' in console_inline)
check("控制台渲染签名去重", "sigHash" in console_inline
      and "topicsSig" in console_inline and "projectTreeSig" in console_inline
      and "eventsSig" in console_inline)
check("控制台只有一个轮询定时器", console_inline.count("setInterval(") == 1)
check("控制台弹层焦点约束与 inert", "openOverlay" in console_inline
      and "closeOverlay" in console_inline and "el.inert" in console_inline)
check("控制台事件轮询降频", "Date.now() - state.eventsAt >= 15000" in console_inline)
check("控制台会话缓存有界", "chatCachePut" in console_inline
      and "limit=120" in console_inline and "4000000" in console_inline)
check("经典树不使用动态内联处理器", 'onclick="openTreeEdge' not in console_inline
      and 'onclick="${openCall}"' not in console_inline)
check("旧账本 roster 与契约 pin 逐项转义",
      "${esc(short(r.unit_id" in console_inline
      and "${esc(short(k, 48))}→v${esc(v)}" in console_inline)
check("动态内联参数统一走 jsArg", "const jsArg" in console_inline
      and "onclick=\"openTopic('${esc(" not in console_inline)

node = shutil.which("node")
check("node 可用", bool(node), str(node))
if node:
    r = subprocess.run([node, "--check", str(inline_path)],
                       capture_output=True, text=True)
    check("inline script node --check", r.returncode == 0,
          (r.stderr or r.stdout)[:400])
    r2 = subprocess.run([node, "--check", str(vendor / "light-ui.js")],
                        capture_output=True, text=True)
    check("vendor light-ui.js node --check", r2.returncode == 0,
          (r2.stderr or r2.stdout)[:400])
    r3 = subprocess.run([node, "--check", str(console_inline_path)],
                        capture_output=True, text=True)
    check("console.js node --check", r3.returncode == 0,
          (r3.stderr or r3.stdout)[:400])

# ── 7. 反向：改坏 parent 规则 ───────────────────────────────
print("\n[7] 反向")
# obs 的实现在 obs_snapshot.py（从 v2 移植时拆成了独立模块），
# 变异测试要改的是**那份源码**，不是看板壳。
src = (ROOT / "scripts" / "obs_snapshot.py").read_text(encoding="utf-8")
old_rule = ('            parent = last_pm or prev\n'
            '            node["depth"] = 1')
new_rule = ('            parent = prev\n'
            '            node["depth"] = 1')
check("parent 规则源码唯一可定位", src.count(old_rule) == 1,
      str(src.count(old_rule)))
broken_path = TMP / "agent_dashboard_broken.py"
broken_path.write_text(src.replace(old_rule, new_rule), encoding="utf-8")
bspec = importlib.util.spec_from_file_location("agent_dashboard_broken",
                                               broken_path)
BROKEN = importlib.util.module_from_spec(bspec)
bspec.loader.exec_module(BROKEN)
# 2026-11-15：dashboard 的 _query_states 已收编到 obs_snapshot.query_states，
# BROKEN 与 DASH 共享同一个 OBS 模块实例，桩在上面打一次两边都生效。



def parent_of(snapshot: dict, jid: str, seq: int):
    for j in snapshot.get("jobs", []):
        if j.get("id") != jid:
            continue
        for n in j.get("nodes", []):
            if n.get("seq") == seq:
                return n.get("parent")
    return "missing"


correct_parent = parent_of(DASH.obs_snapshot(), RUN, 3)
broken_parent = parent_of(BROKEN.obs_snapshot(), RUN, 3)
check("正常快照：dispatch parent 指向前一个 pm", correct_parent == f"{RUN}:1",
      str(correct_parent))
check("改坏后：同一断言会红（parent 变成上一节点）",
      broken_parent == f"{RUN}:2", str(broken_parent))
check("反向变异确实改变了结果", correct_parent != broken_parent)

# ── 8. 性能：50 job × 200 条 ────────────────────────────────
print("\n[8] 性能")
perf = Path(tempfile.mkdtemp(prefix="obs-perf-"))
p_team = perf / "team"
p_home = perf / "home"
p_life = perf / "life"
p_data = perf / "data"
for i in range(50):
    jid = f"j-perf-{i:03d}"
    wj(p_team / "jobs" / f"{jid}.json",
       job(jid, "running" if i == 0 else "done",
           f"2026-10-31 10:{i:02d}:00", topic="perf"))
    lines = []
    for s in range(1, 201):
        lines.append(msg(s, "pm" if s % 2 else "worker",
                         "worker" if s % 2 else "pm",
                         "dispatch" if s % 2 else "report",
                         "info", "t"))
    wthread_p = p_team / "jobs" / jid / "thread.jsonl"
    wthread_p.parent.mkdir(parents=True, exist_ok=True)
    wthread_p.write_text("\n".join(json.dumps(x, ensure_ascii=False)
                                   for x in lines) + "\n", encoding="utf-8")
for d in (p_home, p_life, p_data):
    d.mkdir(parents=True, exist_ok=True)
old_env = {k: os.environ.get(k) for k in
           ("AGENT_STACK_TEAM", "AGENT_STACK_DATA", "AGENT_STACK_LIFE_DIR",
            "AGENT_STACK_HOME")}
os.environ.update({
    "AGENT_STACK_TEAM": str(p_team),
    "AGENT_STACK_DATA": str(p_data),
    "AGENT_STACK_LIFE_DIR": str(p_life),
    "AGENT_STACK_HOME": str(p_home),
})
try:
    t0 = time.perf_counter()
    perf_snap = DASH.obs_snapshot()
    elapsed = time.perf_counter() - t0
    size = len(json.dumps(perf_snap, ensure_ascii=False).encode())
finally:
    for k, v in old_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
check("50 job 夹具快照 < 1.5s", elapsed < 1.5, f"{elapsed:.3f}s")
check("50 job 只输出 ≤20", len(perf_snap["jobs"]) <= 20,
      str(len(perf_snap["jobs"])))
check("每 job 节点 ≤300",
      all(len(j["nodes"]) <= 300 for j in perf_snap["jobs"]))
check("性能夹具响应 < 600KB", size < 600_000, f"{size} bytes")
print(f"      （Pi 实测：{elapsed:.3f}s，响应 {size} bytes）")

# ── 收尾 ─────────────────────────────────────────────────────
print("\n" + "=" * 50)
print(f"通过 {P} / 失败 {F}")
shutil.rmtree(TMP, ignore_errors=True)
shutil.rmtree(perf, ignore_errors=True)
if F:
    print("失败项：" + ", ".join(FAILED))
    sys.exit(1)
print("全部通过")
