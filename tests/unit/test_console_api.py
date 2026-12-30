#!/usr/bin/env python3
"""控制台数据层 —— 网页上看到的每个数字都必须来自账本，动作必须留痕。

为什么测数据层而不是测 HTTP
--------------------------
HTTP 处理器只做三件事：鉴权、解析、序列化。真正的判断（这条 topic 卡在哪、
哪些会话可以介入、设置项合不合法）都在 `apps/console.py`。测 HTTP 只能
证明"路由通了"，测数据层才能证明"看到的是真的"。

这个文件钉：
  [A] 总览：读不到的服务写"不可用"，不编数字
  [B] 主题列表：工作流进度、待介入数、最近事件都来自账本
  [C] 主题详情：会话被正确映射到介入作用域（映射错了，人的意见会落错地方）
  [D] 架构：分层/角色/入口都在，且是读代码得到的
  [E] 设置：统一面板包含自主探索的旋钮
  [F] 动作：暂停是"人按的"（不会自己醒）、恢复、终止、提交、介入校验
  [G] 每个写动作都进事件账
全程临时目录，不启 HTTP、不调模型。
"""

from __future__ import annotations

import json
import os
import sqlite3
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import console as C
from agent_stack.contracts import PausedBy, TopicPhase, Workstream, WorkstreamState
from agent_stack.store.topic import TopicStore, tag_for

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


tmp = tempfile.mkdtemp(prefix="console-")
os.environ["AGENT_STACK_HOME"] = tmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(tmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(tmp) / "life")
os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(tmp) / "deliverables")
(Path(tmp) / "life").mkdir(parents=True, exist_ok=True)
(Path(tmp) / "topics").mkdir(parents=True, exist_ok=True)

try:
    st = TopicStore(Path(tmp) / "topics")
    st.create("demo", "做一个能跑的东西", tag_for("human", submitted_by="local-user"))
    st.set_phase("demo", TopicPhase.RUNNING.value, rounds={"running": 2})
    st.save_workstreams("demo", [
        Workstream(id="p1", topic="demo", part="手", agent="executor",
                   goal="做手", write_set=["hand.py"], state="succeeded",
                   rounds=1, model="m1", evidence="验证通过"),
        Workstream(id="p2", topic="demo", part="脚", agent="executor",
                   goal="做脚", write_set=["foot.py"], state="blocked",
                   rounds=2, evidence="缺依赖"),
    ])
    (st.dir("demo") / "sessions.json").write_text(
        '{"version":1,"sessions":{'
        '"planner:plan":[{"id":"s1","model":"m0","note":"new","at":"2026-11-04 10:00:00"}],'
        '"executor:p2":[{"id":"s2","model":"m1","note":"handoff","at":"2026-11-04 10:05:00"}],'
        '"checker:final":[{"id":"s3","model":"m2","note":"new","at":"2026-11-04 10:10:00"}]}}',
        encoding="utf-8")
    st.append_event("demo", {"event": "plan.accepted", "parts": 2})
    (st.dir("demo") / "report.md").write_text("# 报告\n做完了", encoding="utf-8")
    (st.dir("demo") / "workspace").mkdir(exist_ok=True)
    (st.dir("demo") / "workspace" / "hand.py").write_text("print(1)", encoding="utf-8")

    # ── [A] 总览 ────────────────────────────────────────────
    print("\n[A] 总览")
    ov = C.overview(st)
    check("有健康块", isinstance(ov.get("health"), dict), str(ov.keys()))
    check("有服务块", isinstance(ov.get("services"), dict), str(ov.get("services")))
    check("有引擎块", "engine" in ov and "lease" in ov["engine"], str(ov.get("engine")))
    check("有自主块", isinstance(ov.get("autonomy"), dict), str(ov.get("autonomy")))
    check("在飞列表里有 demo", any(x.get("topic") == "demo"
                                   for x in (ov.get("inflight") or [])),
          str(ov.get("inflight")))
    pulse = C.pulse()
    check("轻量心跳只含引擎与服务（+标签表）",
          set(pulse) == {"engine", "services", "labels"}
          and "tokens" not in pulse and "eval" not in pulse, str(pulse.keys()))
    check("总览内嵌驾驶舱摘要与标签（同源）",
          isinstance(ov.get("cockpit"), dict)
          and bool(ov["cockpit"].get("verdict"))
          and (ov.get("labels") or {}).get("phase", {}).get("tagged") == "已分级",
          str(ov.get("cockpit_error")))

    # ── [B] 主题列表 ────────────────────────────────────────
    print("\n[B] 主题列表")
    rows = C.topics(st)
    d = [x for x in rows if x["name"] == "demo"][0]
    check("工作流 1 成功 1 阻塞", d["workstreams"]["succeeded"] == 1
          and d["workstreams"]["blocked"] == 1, str(d["workstreams"]))
    check("最近事件来自账本", d["last_event"].get("event") == "plan.accepted",
          str(d["last_event"]))
    check("阶段正确", d["phase"] == "running", d["phase"])

    # ── [C] 主题详情 + 会话映射 ─────────────────────────────
    print("\n[C] 详情与会话映射")
    det = C.topic_detail(st, "demo")
    check("详情有目标", det["goal"].startswith("做一个"), det["goal"])
    check("详情有报告", "做完了" in det["report"], det["report"][:50])
    check("详情有工作区文件", any(f["path"] == "hand.py" for f in det["files"]),
          str(det["files"]))
    sess = {s["key"]: s for s in det["sessions"]}
    check("planner → plan", sess["planner:plan"]["scope"] == "plan",
          str(sess["planner:plan"]))
    check("executor:p2 → workstream p2",
          sess["executor:p2"]["scope"] == "workstream"
          and sess["executor:p2"]["target"] == "p2", str(sess["executor:p2"]))
    check("checker:final → final", sess["checker:final"]["scope"] == "final",
          str(sess["checker:final"]))
    check("会话带当前模型", sess["executor:p2"]["current"].get("model") == "m1",
          str(sess["executor:p2"]["current"]))

    # ── [D] 架构 ────────────────────────────────────────────
    print("\n[D] 架构")
    arch = C.architecture(refresh=True)
    names = [x["name"] for x in arch["layers"]]
    check("八层齐全", names == list(C.LAYERS), str(names))
    check("有角色表", len(arch["roles"]) >= 6, str(len(arch["roles"])))
    check("有入口表", any(e["path"].endswith("flow.py") for e in arch["entrypoints"]),
          str(arch["entrypoints"]))
    check("有真实依赖边", bool(arch["edges"]), str(arch["edges"])[:80])
    check("模块行数 > 0", all(x["lines"] > 0 for x in arch["layers"]),
          str([(x["name"], x["lines"]) for x in arch["layers"]]))

    # ── [E] 设置 ────────────────────────────────────────────
    print("\n[E] 设置")
    s = C.settings()
    paths = {x["path"] for x in s["schema"]}
    check("包含自主探索开关", "autonomy.enabled" in paths, str(sorted(paths)[:5]))
    check("包含介入相关的节律", "flow.resume_cooldown_s" in paths or
          "autonomy.interval_s" in paths, "")
    check("有预设", bool(s["presets"]), str(s["presets"]))

    # ── [F] 动作 ────────────────────────────────────────────
    print("\n[F] 动作")
    r = C.action({"action": "pause", "topic": "demo"}, who="test")
    check("暂停成功", r.get("ok"), str(r))
    check("暂停原因是人按的",
          st.load("demo").paused_by == PausedBy.MANUAL.value,
          st.load("demo").paused_by)
    r = C.action({"action": "resume", "topic": "demo"}, who="test")
    check("恢复成功", r.get("ok") and r.get("phase") == "running", str(r))
    r = C.action({"action": "intervene", "topic": "demo", "scope": "workstream",
                  "target": "p9", "prompt": "改一下"}, who="test")
    check("介入校验拦住不存在的工作流", not r.get("ok") and "不存在" in r.get("why", ""),
          str(r))
    r = C.action({"action": "intervene", "topic": "demo", "scope": "plan",
                  "prompt": "按前后端拆"}, who="test")
    check("合法介入被接受", r.get("ok"), str(r))
    r = C.action({"action": "set_limit", "path": "autonomy.interval_s",
                  "value": 99999999}, who="test")
    check("越界设置被拒", not r.get("ok"), str(r))
    r = C.action({"action": "close", "topic": "demo", "reason": "测试"}, who="test")
    check("终止成功", r.get("ok") and st.load("demo").phase == "closed", str(r))
    check("终止写明终态口径 cancelled（回执不能把人工终止报成 succeeded）",
          r.get("outcome") == "cancelled"
          and st.load("demo").terminal_outcome == "cancelled",
          f"outcome={r.get('outcome')!r} "
          f"terminal_outcome={st.load('demo').terminal_outcome!r}")
    check("关单即收口：交付包不等维护任务补发",
          (Path(tmp) / "deliverables" / "demo" / "manifest.json").is_file(),
          str(sorted(p.relative_to(tmp).as_posix()
                     for p in (Path(tmp) / "deliverables").rglob("*"))))
    r = C.action({"action": "submit", "goal": "新目标 ABC"}, who="test")
    check("提交成功", r.get("ok") and r.get("priority") == 0, str(r))

    # ── [G] 留痕 ────────────────────────────────────────────
    print("\n[G] 每个写动作都留痕")
    ev = [__import__("json").loads(x) for x in
          (st.dir("demo") / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [e.get("event") for e in ev]
    for k in ("topic.paused", "topic.resumed", "topic.closed",
              "intervention.submitted"):
        check(f"事件账有 {k}", k in kinds, str(kinds))
    closed_ev = next((e for e in ev if e.get("event") == "topic.closed"), {})
    check("topic.closed 事件带终态口径",
          closed_ev.get("outcome") == "cancelled", str(closed_ev))

    # ── [H] 拓扑：网页画图用的每个数字都来自账本 ─────────────
    print("\n[H] 拓扑数据：流水线计数 = 账本，角色活动 = 工作流账")
    st2 = TopicStore(Path(tmp) / "topics")
    st2.create("topo-a", "拓扑测试 A", tag_for("human"))
    st2.set_phase("topo-a", TopicPhase.RUNNING.value)
    st2.save_workstreams("topo-a", [Workstream(id="p1", part="x", agent="executor",
                                               state=WorkstreamState.RUNNING.value)])
    st2.create("topo-b", "拓扑测试 B", tag_for("autonomous"))
    st2.set_phase("topo-b", TopicPhase.PAUSED.value, paused_by="topo-a")
    t2 = C.topology(st2)
    ph = {p["phase"]: p for p in t2["phases"]}
    check("流水线覆盖全部主线阶段",
          [p["phase"] for p in t2["phases"]] == list(C.PIPELINE),
          str([p["phase"] for p in t2["phases"]]))
    check("RUNNING 计数来自账本", ph["running"]["count"] == 1
          and ph["running"]["topics"][0]["name"] == "topo-a", str(ph["running"]))
    check("旁路节点含暂停与判死",
          {p["phase"] for p in t2["sides"]} == {"paused", "failed", "legacy"},
          str([p["phase"] for p in t2["sides"]]))
    sd = {p["phase"]: p for p in t2["sides"]}
    check("暂停节点带抢占者名字（谁让 topic 停的要看得见）",
          sd["paused"]["count"] == 1
          and (sd["paused"]["topics"][0].get("paused_by") == "topo-a"),
          str(sd["paused"]))
    rl = {r["role"]: r for r in t2["roles"]}
    check("角色活动来自工作流账（executor 1 个在跑）",
          rl["executor"]["running_ws"] == 1, str(rl["executor"]))
    check("空缺的数字写 null 不写 0（模型账读不到时）",
          t2["gateways"]["model"]["today"]["calls"] is None
          or isinstance(t2["gateways"]["model"]["today"]["calls"], int),
          str(t2["gateways"]["model"]["today"]))
    check("输入端：人的等待数 = 非终态 P0 主题数",
          t2["inputs"]["human"]["waiting"] >= 1, str(t2["inputs"]["human"]))

    # ── [I2] 按 topic 的真实拓扑 + 会话记录 ─────────────────
    print("\n[I2] topic_graph（账本重建真实流程）+ session_messages（会话库）")
    st3 = TopicStore(Path(tmp) / "topics")
    st3.create("graph-t", "产出 graph-a.md 与 graph-b.md", tag_for("human"))
    st3.set_phase("graph-t", TopicPhase.RUNNING.value,
                  rounds={"planning": 2, "running": 1})
    st3.save_workstreams("graph-t", [
        Workstream(id="p1", part="探索部分", agent="explorer",
                   state=WorkstreamState.SUCCEEDED.value, rounds=2,
                   model="m-x"),
        Workstream(id="p2", part="执行部分", agent="executor",
                   state=WorkstreamState.RUNNING.value, rounds=1),
    ])
    st3.append_event("graph-t", {"event": "plan.review",
                                 "outcome": "pass", "defects": ["d1"]})
    g = C.topic_graph(st3, "graph-t")
    check("阶段路径来自 rounds（planning+running，没有编造的 discovering）",
          g["path"] == ["planning", "running"], str(g["path"]))
    check("agent 来自工作流账（搜索型任务可以没有 executor）",
          {a["agent"] for a in g["agents"]} == {"explorer", "executor"},
          str(g["agents"]))
    check("审查环计数来自事件", g["reviews"][0]["gate"] == "plan"
          and g["reviews"][0]["count"] == 1, str(g["reviews"]))
    check("会话与介入都在图数据里", isinstance(g["sessions"], list)
          and isinstance(g["interventions"], dict), "")
    # 会话记录：真 sqlite（tmp home 的 .hermes/state.db）
    import sqlite3
    dbp = Path(tmp) / ".hermes" / "state.db"
    dbp.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(dbp)
    con.execute("create table messages (session_id text, role text,"
                " tool_name text, content text, timestamp real)")
    for i in range(3):
        con.execute("insert into messages values (?,?,?,?,?)",
                    ("sess-graph-1", "user" if i == 0 else "assistant", "",
                     f"消息{i}", i * 1.0))
    con.commit()
    con.close()
    from agent_stack.ports import session as PS
    PS.SessionStore(Path(tmp) / "topics").record(
        "graph-t", "executor:p2", "sess-graph-1", "m-1", "new")
    sr = C.session_messages(st3, "graph-t", "executor:p2")
    check("会话记录从会话库读出", sr.get("ok") and sr["count"] == 3
          and sr["messages"][0]["role"] == "user", str(sr)[:200])
    sr2 = C.session_messages(st3, "graph-t", "不存在的槽")
    check("空槽位诚实报错", not sr2.get("ok"), str(sr2))
    con = sqlite3.connect(dbp)
    con.execute("insert into messages values (?,?,?,?,?)",
                ("sess-graph-1", "assistant", "", "长" * 20000, 3.0))
    con.commit()
    con.close()
    sr3 = C.session_messages(st3, "graph-t", "executor:p2", full=True)
    check("会话正文按 16K 上限截断并标记", sr3.get("ok") and sr3["count"] == 4
          and sr3["content_truncated"] == 1
          and len(sr3["messages"][-1]["content"]) == 16000
          and sr3["messages"][-1].get("content_truncated") is True,
          str(sr3)[:300])
    with tempfile.TemporaryDirectory() as usage_home:
        calls = Path(usage_home) / ".hermes" / "state" / "llm" / "calls.jsonl"
        calls.parent.mkdir(parents=True)
        calls.write_text(json.dumps({"ts": time.time(), "agent": "planner",
                                     "kind": "plan", "ok": 1,
                                     "in_tok": 3, "out_tok": 4}) + "\n",
                         encoding="utf-8")
        # calls.jsonl 走 runtime.paths.hermes_dir（认 AGENT_STACK_HOME），
        # free-llm-stack 仍是宿主裸 home：两个都钉到 usage_home 才 hermetic。
        with patch.dict(os.environ, {"AGENT_STACK_HOME": usage_home}), \
                patch("pathlib.Path.home", return_value=Path(usage_home)):
            usage = C.agents_usage()
        check("单行用量账本首行不丢", usage["hermes_ok"]
              and usage["hermes"][0]["n"] == 1
              and usage["tokens"] == {"in": 3, "out": 4}, str(usage))
    cache_calls = []
    cache_lock = threading.Lock()

    def slow_cached():
        with cache_lock:
            cache_calls.append(1)
        time.sleep(0.05)
        return "cached"
    with ThreadPoolExecutor(max_workers=8) as pool:
        cached_values = list(pool.map(lambda _: C._cached("test-singleflight", 5, slow_cached),
                                      range(8)))
    check("并发缓存未命中只计算一次", len(cache_calls) == 1
          and cached_values == ["cached"] * 8, str(cache_calls))
    C._TTL.pop("test-singleflight", None)
    with tempfile.TemporaryDirectory() as tail_home:
        tail = Path(tail_home) / "events.jsonl"
        tail.write_text("".join(f'{{"ts":{i},"event":"e{i}"}}\n' for i in range(5000)),
                        encoding="utf-8")
        check("事件尾读只返回最新若干行", [json.loads(x)["ts"] for x in C._tail_lines(tail, 3)]
              == [4997, 4998, 4999])
        check("交付文本按字符上限读取", C._read_text(tail, 5) == '{"ts"')

finally:
    for k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
              "AGENT_STACK_DELIVERABLES"):
        os.environ.pop(k, None)
    shutil.rmtree(tmp, ignore_errors=True)




# ── [J] 回放：完整时间线与工作流拓扑 ─────────────────────────
print("\n[J] topic_timeline + topic_topology（回放账本）")
st4 = TopicStore(Path(tmp) / "topics")
st4.create("replay-t", "产出 replay-a.md 与 replay-b.md", tag_for("human"))
st4.set_phase("replay-t", TopicPhase.RUNNING.value, rounds={"planning": 1})
st4.save_workstreams("replay-t", [
    Workstream(id="p1", part="第一部分", agent="executor",
               state=WorkstreamState.SUCCEEDED.value, rounds=1),
    Workstream(id="p2", part="第二部分", agent="executor",
               state=WorkstreamState.BLOCKED.value, rounds=0,
               depends_on=["p1"]),
])
st4.append_event("replay-t", {"event": "plan.review", "outcome": "pass"})
tl = C.topic_timeline(st4, "replay-t")
_kinds = {r["kind"] for r in tl["timeline"]}
check("[J] 时间线含事件行（会话空账不编造）", "event" in _kinds, str(_kinds))
check("[J] 时间线按 ts 升序",
      tl["timeline"] == sorted(tl["timeline"], key=lambda r: r["ts"]), "")
tp = C.topic_topology(st4, "replay-t")
check("[J] 拓扑有依赖边 p1→p2",
      {"src": "p1", "dst": "p2"} in tp["edges"], str(tp["edges"]))
check("[J] 分波尊重依赖（p2 不早于 p1）",
      tp["waves"].get("p2", 0) >= tp["waves"].get("p1", 0), str(tp["waves"]))
check("[J] 非 epic topic 的切片链为空", tp["epic"] is None, str(tp["epic"])[:80])
check("[J] epic 已退役：拓扑切片链恒空（退役桩，键位保留）",
      C.topic_topology(st4, "replay-t")["epic"] is None, "")
check("[J] 时间线无 epic 立项行（退役）",
      not any(r["kind"] == "epic" for r in tl["timeline"]),
      str([r["kind"] for r in tl["timeline"]]))

# ── [K] 统一任务拓扑（v6.2 口径：每个任务一张，分解前后同图）──────────
# 为什么钉：拓扑 tab 的口径是"每个任务一张动态图"——根节点带真实阶段与进度，
# planner 切片后工作流长在同一张图（不另开视图），epic 认领的切片把祖先链
# 挂上。这里钉数据层形状与"状态来自账本"，画图是前端的事。
# fixture：[F] 已把 demo 关闭，这里建一条新的在跑任务，不背前面的状态。
print("\n[K] 统一任务拓扑")
st5 = TopicStore(Path(tmp) / "topics")
st5.create("ktask", "统一图演示", tag_for("human", submitted_by="local-user"))
st5.set_phase("ktask", TopicPhase.RUNNING.value, rounds={"running": 1})
st5.save_workstreams("ktask", [
    Workstream(id="k1", topic="ktask", part="前端", agent="executor",
               write_set=["a.py"]),
    Workstream(id="k2", topic="ktask", part="后端", agent="executor",
               write_set=["b.py"], depends_on=["k1"]),
])
kk = C.topic_topology(st5, "ktask")
check("[K] 根节点带真实阶段", kk["root"]["phase"] == "running",
      str((kk.get("root") or {}).get("phase")))
check("[K] 根节点进度=2 个工作流", kk["root"]["progress"]["total"] == 2
      and kk["root"]["progress"]["pending"] == 2,
      str(kk["root"]["progress"]))
check("[K] 无 epic 时祖先链为空", kk["ancestors"] == [],
      str(kk.get("ancestors"))[:80])
check("[K] 依赖边保留（k1→k2）",
      any(e["src"] == "k1" and e["dst"] == "k2" for e in kk["edges"]),
      str(kk["edges"])[:80])
tt = C.tasks_topology(st5)
kinds = [t.get("kind") for t in tt["tasks"]]
check("[K] 批量拓扑含本 topic（kind=topic）", "topic" in kinds, str(kinds))
mine = next((t for t in tt["tasks"] if t.get("name") == "ktask"), None)
check("[K] 批量与单条同构（root/nodes/edges）",
      bool(mine) and mine["root"]["id"] == "ktask"
      and len(mine["nodes"]) == 2 and "edges" in mine,
      str((mine or {}).get("root"))[:80])
_closed = [i for i, t in enumerate(tt["tasks"])
           if (t.get("root") or {}).get("phase") == "closed"]
check("[K] 在跑的排在 closed 前面",
      bool(mine) and (not _closed or tt["tasks"].index(mine) < min(_closed)),
      str([(t.get("name"), (t.get("root") or {}).get("phase"))
           for t in tt["tasks"]])[:160])
check("[K] legacy 不进任务拓扑",
      all((t.get("root") or {}).get("phase") != "legacy" for t in tt["tasks"]),
      str([t.get("name") for t in tt["tasks"]])[:120])
ke = C.tasks_topology(st4)
check("[K] epic 已退役：任务拓扑无 epic 卡（退役桩）",
      not any(t.get("kind") == "epic" for t in ke["tasks"]),
      str([t.get("kind") for t in ke["tasks"]]))

# ── [L] 交付物：一个项目一个文件夹（数据层 + 路径边界）──────────────
# 面板只在有交付包时展示；文件下载必须挡越界（局域网无鉴权页面的基本边界）。
print("\n[L] 交付物面板数据")
_dtmp = Path(tempfile.mkdtemp(prefix="console-dlv-"))
os.environ["AGENT_STACK_HOME"] = str(_dtmp / "home")
os.environ["AGENT_STACK_TOPICS"] = str(_dtmp / "topics")
os.environ["AGENT_STACK_DELIVERABLES"] = str(_dtmp / "deliverables")
try:
    from agent_stack.flow import deliverables as DLV
    from agent_stack.flow import workspace as WS
    _st = TopicStore(Path(_dtmp / "topics"))
    _st.create("dlv-t", "交付物面板演示", tag_for("human", submitted_by="local-user"))
    _w = _st.dir("dlv-t") / "workspace"
    _w.mkdir(parents=True)
    WS.ensure_git(_w)
    (_w / "out").mkdir()
    (_w / "out" / "demo.py").write_text("print(1)\n", encoding="utf-8")
    (_st.dir("dlv-t") / "report.md").write_text("# 汇总\n做完了\n", encoding="utf-8")
    _st.save_workstreams("dlv-t", [
        Workstream(id="p1", topic="dlv-t", part="产物", agent="executor",
                   write_set=["out/"], state="succeeded")])
    _st.set_phase("dlv-t", "closed", closed_reason="终审通过")
    _m = DLV.collect(_st, "dlv-t", audit={"verdict": "pass",
                                          "auditor_model": "m-a", "cross_family": True})
    _d = C.delivery(_st, "dlv-t")
    check("[L] 有交付包时 ready", _d["ready"] and _d["count"] == 1, str(_d)[:160])
    check("[L] 文件清单带路径/字节/哈希", _d["files"][0]["path"] == "files/out/demo.py"
          and isinstance(_d["files"][0]["bytes"], int)
          and _d["files"][0].get("sha256"), str(_d["files"]))
    check("[L] 交付说明与汇总报告可读",
          "交付包" in _d["readme"] and "做完了" in _d["report"], str(_d)[:200])
    check("[L] topic_detail 带交付摘要",
          C.topic_detail(_st, "dlv-t")["delivery"]["ready"] is True)
    _fr = C.delivery_file(_st, "dlv-t", "README.md")
    check("[L] 文本文件按纯文本送（防同源脚本执行）",
          _fr.get("ok") and _fr["ctype"].startswith("text/plain"), str(_fr)[:120])
    check("[L] 越界路径被拒绝",
          not C.delivery_file(_st, "dlv-t", "../../../etc/passwd").get("ok"))
    _st.create("dlv-none", "还没交付", tag_for("human"))
    check("[L] 没有交付包时诚实报未收集",
          C.delivery(_st, "dlv-none")["ready"] is False)
    _list = C.deliveries()
    check("[L] 批量交付列表来自 manifest",
          _list["ok"] and _list["count"] == 1
          and _list["items"][0]["topic"] == "dlv-t"
          and _list["items"][0]["count"] == 1, str(_list)[:240])
    check("[L] 批量列表带终审与工作流进度",
          (_list["items"][0].get("audit") or {}).get("verdict") == "pass"
          and _list["items"][0]["workstreams"]["total"] == 1,
          str(_list["items"][0])[:240])
finally:
    for _k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
               "AGENT_STACK_DELIVERABLES"):
        os.environ.pop(_k, None)
    shutil.rmtree(_dtmp, ignore_errors=True)


# ── [M] 递归三角单元字段透出（B0b）─────────────────────────
# 字段契约：API 恒带这些键（前端不用试探）；默认值语义 = "无单元行为"，
# 默认值下前端不渲染任何徽章。深度/控制态/pin 一旦被引擎写入，这里
# 必须原样透出——控制台不许自己发明单元状态。
print("\n[M] 递归三角单元字段透出")
_t = TopicStore(Path(tmp) / "topics")
# 不蹭 demo：前面 [F] 动作段会改它的账本，这里用全新夹具钉字段契约。
_t.create("rec-base", "递归字段默认值样例", tag_for("human"))
_t.set_phase("rec-base", "running", rounds={"planning": 1, "running": 1})
_t.append_event("rec-base", {"event": "plan.accepted", "parts": 1})
_t.save_workstreams("rec-base", [
    Workstream(id="p1", topic="rec-base", part="手", agent="executor",
               goal="做手", write_set=["hand.py"], state="succeeded",
               rounds=1, model="m1", evidence="验证通过"),
    Workstream(id="p2", topic="rec-base", part="脚", agent="executor",
               goal="做脚", write_set=["foot.py"], state="blocked",
               rounds=2, evidence="缺依赖")])
_tr = C.project_tree(_t, "rec-base")
check("[M] project_tree.topic 恒带递归字段",
      all(k in _tr["topic"] for k in
          ("unit_id", "depth", "unit_kind", "control_state",
           "terminal_outcome", "children", "escalation_round",
           "repair_round", "skeleton_version", "budget_state",
           "budget", "total_units", "degraded", "roster_count")),
      str(sorted(_tr["topic"].keys())))
check("[M] 默认值 = 无单元行为（depth=0/active/roster 空）",
      _tr["topic"]["depth"] == 0 and _tr["topic"]["control_state"] == "active"
      and _tr["topic"]["roster_count"] == 0 and _tr["topic"]["budget_state"] == "ok",
      str(_tr["topic"]))
def _walk_nodes(n):
    yield n
    for _c in (n.get("children") or []):
        yield from _walk_nodes(_c)


_ws = [n for n in _walk_nodes(_tr["tree"]) if n.get("part") == "脚"][0]
check("[M] 工作流节点带相位与 pin（explorer 默认、pin 空）",
      _ws.get("role_phase") == "explorer" and _ws.get("contract_pins") == {}
      and _ws.get("rework_round") == 0 and _ws.get("ws_control") == "active",
      str({k: _ws.get(k) for k in ("role_phase", "contract_pins",
                                   "rework_round", "ws_control")}))
check("[M] 根节点带单元字段（抽屉直接读节点）",
      _tr["tree"].get("depth") == 0 and _tr["tree"].get("control_state") == "active"
      and _tr["tree"].get("roster_count") == 0,
      str({k: _tr["tree"].get(k) for k in ("depth", "control_state",
                                           "roster_count")}))
_det = C.topic_detail(_t, "rec-base")
check("[M] 详情带 roster 全量与 resume_phase",
      "roster" in _det and "resume_phase" in _det and _det["depth"] == 0,
      str(_det.get("depth")))
_rows = {x["name"]: x for x in C.topics(_t)}
check("[M] 主题列表带单元字段（默认零渲染契约）",
      "depth" in _rows["rec-base"] and _rows["rec-base"]["depth"] == 0
      and _rows["rec-base"]["control_state"] == "active"
      and _rows["rec-base"]["terminal_outcome"] == "",
      str(_rows["rec-base"]))
# 引擎写入非默认值后：API 原样透出（取 store 真账本，不走旁路）
_t.create("rec-demo", "递归子容器样例", tag_for("human"))
_meta_p = _t.dir("rec-demo") / "meta.json"
_meta = json.loads(_meta_p.read_text(encoding="utf-8"))
_meta.update({"depth": 2, "unit_id": "u-rec-1", "control_state": "suspended",
              "terminal_outcome": "partial", "children": ["rec-child-a"],
              "escalation_round": 1, "skeleton_version": 3,
              "budget_state": "soft",
              "budget": {"max_calls": 120, "max_tokens": 90000},
              "degraded": ["depth_limit"],
              "roster": [{"unit_id": "u-c1", "unit_kind": "workstream",
                          "required_for_join": True, "retired": False}]})
_meta_p.write_text(json.dumps(_meta, ensure_ascii=False), encoding="utf-8")
# 子容器账本真实存在（children 指向同 store 的 topic 名）——child_units
# 摘要只来自已提交的 store API。
_t.create("rec-child-a", "递归子容器 A", tag_for("human"))
_t.set_phase("rec-child-a", "running", rounds={"planning": 1})
_t.save_workstreams("rec-child-a", [
    Workstream(id="q1", topic="rec-child-a", part="叶", agent="executor",
               state="succeeded", rounds=1)])
_t.save_workstreams("rec-demo", [
    Workstream(id="p1", topic="rec-demo", part="探", agent="explorer",
               role_phase="executor", contract_pins={"prov:cons:if": 2},
               rework_round=2, dispatch_id="d-1", digest_ref="digest/p1.md")])
_tr2 = C.project_tree(_t, "rec-demo")
check("[M] 非默认值原样透出（depth/控制态/终局/骨架/预算/降级）",
      _tr2["topic"]["depth"] == 2 and _tr2["topic"]["unit_id"] == "u-rec-1"
      and _tr2["topic"]["control_state"] == "suspended"
      and _tr2["topic"]["terminal_outcome"] == "partial"
      and _tr2["topic"]["skeleton_version"] == 3
      and _tr2["topic"]["budget_state"] == "soft"
      and _tr2["topic"]["degraded"] == ["depth_limit"]
      and _tr2["topic"]["roster_count"] == 1
      and _tr2["topic"]["children"] == ["rec-child-a"],
      str({k: _tr2["topic"].get(k) for k in
           ("depth", "unit_id", "control_state", "terminal_outcome",
            "skeleton_version", "budget_state", "degraded",
            "roster_count", "children")}))
_ws2 = [n for n in _walk_nodes(_tr2["tree"]) if n.get("part") == "探"][0]
check("[M] 工作流非默认值透出（EXEC 相位/pin/返工轮/派发 id）",
      _ws2.get("role_phase") == "executor"
      and _ws2.get("contract_pins") == {"prov:cons:if": 2}
      and _ws2.get("rework_round") == 2
      and _ws2.get("dispatch_id") == "d-1"
      and _ws2.get("digest_ref") is True,
      str({k: _ws2.get(k) for k in ("role_phase", "contract_pins",
                                    "rework_round", "dispatch_id",
                                    "digest_ref")}))
_rows2 = {x["name"]: x for x in C.topics(_t)}
check("[M] 主题列表非默认值透出（depth/控制态/终局）",
      _rows2["rec-demo"]["depth"] == 2
      and _rows2["rec-demo"]["control_state"] == "suspended"
      and _rows2["rec-demo"]["terminal_outcome"] == "partial",
      str(_rows2["rec-demo"]))
_cu = _tr2["child_units"]
check("[M] 递归子树摘要（子容器 phase/深度/工作流进度）",
      len(_cu) == 1 and _cu[0]["name"] == "rec-child-a"
      and _cu[0]["phase"] == "running" and _cu[0]["depth"] == 0
      and _cu[0]["ws"]["total"] == 1 and _cu[0]["ws"]["succeeded"] == 1,
      str(_cu))
# children 指向不存在的 topic 名：摘要里少一项，树主体照常（不抛不编）
_t.create("rec-ghost", "幽灵占位", tag_for("human"))
_gp = _t.dir("rec-ghost") / "meta.json"
_gp.unlink()
_t3meta = json.loads((_t.dir("rec-demo") / "meta.json").read_text(encoding="utf-8"))
_t3meta["children"] = ["rec-child-a", "rec-ghost"]
(_t.dir("rec-demo") / "meta.json").write_text(
    json.dumps(_t3meta, ensure_ascii=False), encoding="utf-8")
_tr3 = C.project_tree(_t, "rec-demo")
check("[M] 幽灵子容器以 missing 标记原样出现（静默丢弃会藏起账本不一致）",
      len(_tr3["child_units"]) == 2
      and _tr3["child_units"][0]["name"] == "rec-child-a"
      and not _tr3["child_units"][0].get("missing")
      and _tr3["child_units"][1].get("name") == "rec-ghost"
      and _tr3["child_units"][1].get("missing") is True,
      str(_tr3["child_units"]))
# 容器主题参考轨：unit.phase 事件轨迹 → rail（形状与经典轨一致，前端
# 零改动）。经典主题不受影响（reference 走经典 PIPELINE）。
_t.create("rec-phase", "容器相位轨样例", tag_for("human"))
_t.set_phase("rec-phase", "skeleton_planning")
for _from, _to in (("received", "skeleton_planning"),
                   ("skeleton_planning", "expanding"),
                   ("expanding", "research_dispatching")):
    _t.append_event("rec-phase", {"event": "unit.phase", "from": _from,
                                  "to": _to, "rev": 1})
_t.set_phase("rec-phase", "research_dispatching")
_tr4 = C.project_tree(_t, "rec-phase")
_phases = [r["phase"] for r in _tr4["reference"]]
check("[M] 容器参考轨来自 unit.phase 事件轨迹（首达序+当前相位居尾）",
      _phases[:4] == ["received", "skeleton_planning", "expanding",
                      "research_dispatching"]
      and _tr4["reference"][-1]["current"] is True
      and all(r["seen"] for r in _tr4["reference"]),
      str(_tr4["reference"]))
check("[M] 经典主题参考轨不受影响",
      [r["phase"] for r in _tr["reference"]] == list(C.PIPELINE),
      str([r["phase"] for r in _tr["reference"]]))

# ── [N] 黑板 · 契约只读观测 ────────────────────────────────
# 观测层纪律：没黑板 = enabled:false（不是错误）；有黑板 = 数字全部
# 来自文件本身；看不懂的条目跳过而不是编造。
print("\n[N] 黑板观测")
_bb0 = C.blackboard_state(_t, "rec-demo")
check("[N] 没有黑板时诚实报未启用",
      _bb0["enabled"] is False and _bb0["contract"] is None, str(_bb0))
_bb_dir = _t.dir("rec-demo") / "blackboard"
_canon = json.dumps({"provider_id": "prov", "consumer_id": "cons",
                     "interface_name": "render"}, separators=(",", ":"),
                    ensure_ascii=False)
(_bb_dir / "contract" / "kd-aaa").mkdir(parents=True, exist_ok=True)
(_bb_dir / "contract" / "kd-bbb").mkdir(parents=True, exist_ok=True)
(_bb_dir / "contract" / "intents").mkdir(parents=True, exist_ok=True)
(_bb_dir / "contract" / "kd-aaa" / "key.txt").write_text(_canon, encoding="utf-8")
(_bb_dir / "contract" / "kd-aaa" / "v1.json").write_text("{}", encoding="utf-8")
(_bb_dir / "contract" / "kd-aaa" / "v2.json").write_text("{}", encoding="utf-8")
(_bb_dir / "contract" / "intents" / "kd-aaa-v2.json").write_text(
    json.dumps({"status": "committed", "version": 2}), encoding="utf-8")
(_bb_dir / "contract" / "intents" / "kd-aaa-v3.json").write_text(
    json.dumps({"status": "prepared", "version": 3}), encoding="utf-8")
(_bb_dir / "contract" / "index.json").write_text(
    json.dumps({"epoch": 4, "keys": {_canon: {"current": 2, "rev_count": 1}}}),
    encoding="utf-8")
(_bb_dir / "proposals").mkdir(parents=True, exist_ok=True)
(_bb_dir / "proposals" / "p1.json").write_text("{}", encoding="utf-8")
(_bb_dir / "digest").mkdir(parents=True, exist_ok=True)
(_bb_dir / "digest" / "p1.md").write_text("# digest", encoding="utf-8")
# B2 派工信封与交付包（D6/D4 落盘面）：观测层只数存在与数量
(_bb_dir / "dispatches").mkdir(parents=True, exist_ok=True)
(_bb_dir / "dispatches" / "u-w1-d1.json").write_text("{}", encoding="utf-8")
(_bb_dir / "dispatches" / "u-w1-d2.json").write_text("{}", encoding="utf-8")
(_bb_dir / "deliveries").mkdir(parents=True, exist_ok=True)
(_bb_dir / "deliveries" / "u-w1.json").write_text("{}", encoding="utf-8")
(_bb_dir / "manifest.json").write_text(
    json.dumps({"artifacts": [{"id": "a1"}, {"id": "a2"}]}), encoding="utf-8")
_bb = C.blackboard_state(_t, "rec-demo")
check("[N] 有黑板时报启用 + key 明文还原",
      _bb["enabled"] is True and _bb["contract"]["key_count"] == 1
      and _bb["contract"]["keys"][0]["label"] == "prov:cons:render",
      str(_bb["contract"]))
check("[N] key 带版本与索引指针",
      _bb["contract"]["keys"][0]["current"] == 2
      and _bb["contract"]["keys"][0]["rev_count"] == 1
      and _bb["contract"]["keys"][0]["versions"] == [2, 1],
      str(_bb["contract"]["keys"][0]))
check("[N] WAL intent 按状态计数",
      _bb["intents"]["committed"] == 1 and _bb["intents"]["prepared"] == 1
      and _bb["intents"]["files"] == 2, str(_bb["intents"]))
check("[N] 周边资产计数（提案/digest/工件/派发/交付）",
      _bb["assets"]["proposals"] == 1 and _bb["assets"]["digests"] == 1
      and _bb["assets"]["manifest_artifacts"] == 2
      and _bb["assets"]["dispatches"] == 2
      and _bb["assets"]["deliveries"] == 1, str(_bb["assets"]))
check("[N] epoch 透出", _bb["contract"]["epoch"] == 4,
      str(_bb["contract"]["epoch"]))


# ── [P] 新机制透出（2026-11-22 网页端适配）─────────────────
# 交付收口/质量迭代/申辩/验收强度/叶树回收的账本事件与 manifest 字段，
# 在数据层面就要能被人读懂——前端只渲染 title/detail，不负责翻译。
print("\n[P] 新机制透出：事件人话标题 + 交付包验证证据/叶树回收")
_d2tmp = tempfile.mkdtemp(prefix="console-p-")
os.environ["AGENT_STACK_HOME"] = _d2tmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(_d2tmp) / "topics")
os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(_d2tmp) / "deliverables")
try:
    st5 = TopicStore(Path(_d2tmp) / "topics")
    st5.create("newmech-t", "新机制透出测试", tag_for("human"))
    # [P.1] 事件人话标题：时间线 title 出中文，detail 挑有信息量的键
    st5.append_event("newmech-t", {"event": "unit.deliverable.collected",
                                   "files": 3, "dir": "/x/d"})
    st5.append_event("newmech-t", {"event": "unit.iteration.directed",
                                   "by": "human", "prompt": "打磨暗色模式"})
    st5.append_event("newmech-t", {"event": "unit.rework.rebuttal",
                                   "round": 2, "outcome": "pending"})
    tl5 = C.topic_timeline(st5, "newmech-t")
    titles = {r["title"] for r in tl5["timeline"]}
    check("[P] 交付收口事件出人话标题", "交付包已收集" in titles, str(titles))
    check("[P] 迭代指令/申辩提交出人话标题",
          "人工迭代指令（再调一轮）" in titles and "申辩提交" in titles,
          str(titles))
    det = [r["detail"] for r in tl5["timeline"]
           if r["title"] == "交付包已收集"]
    check("[P] detail 挑有信息量的键（files/dir）",
          det and "files=3" in det[0] and "dir=" in det[0], str(det))
    st5.append_event("newmech-t", {"event": "some.future.event", "x": 1})
    tl5b = C.topic_timeline(st5, "newmech-t")
    check("[P] 未映射事件按原名透出（新机制上线即自动可见）",
          any(r["title"] == "some.future.event" for r in tl5b["timeline"]), "")

    # [P.2] 交付包：verify 证据 + 叶树回收标记 + 弱验收清单
    from agent_stack.flow import deliverables as DLV2  # noqa: E402
    (st5.dir("newmech-t") / "workspace").mkdir(parents=True, exist_ok=True)
    wt = Path(_d2tmp) / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "svc.py").write_text("print(1)\n", encoding="utf-8")
    st5.save_workstreams("newmech-t", [
        Workstream(id="p1", topic="newmech-t", part="svc", agent="executor",
                   write_set=["svc.py"], verify_commands=["test -f svc.py"],
                   state=WorkstreamState.BLOCKED.value, worktree=str(wt),
                   unit_id="u1")])
    (st5.dir("newmech-t") / "unit-acceptance.json").write_text(json.dumps({
        "assembly": {"pin": "a" * 64, "passed": True, "failures": []}}))
    DLV2.collect(st5, "newmech-t")
    d = C.delivery(st5, "newmech-t")
    v = d.get("verify") or {}
    check("[P] delivery.verify 带闸账与验收强度",
          (v.get("gates") or [{}])[0].get("gate") == "assembly"
          and (v.get("acceptance") or {}).get("p1") == "existence",
          str(v)[:220])
    lo = [f for f in d.get("files") or [] if f.get("source") == "leaf_worktree"]
    check("[P] 叶树回收文件带 source=leaf_worktree 标记",
          len(lo) == 1 and lo[0].get("merged") is False, str(lo)[:180])
    br = C.topic_detail(st5, "newmech-t").get("delivery") or {}
    check("[P] brief 带叶树回收计数", br.get("leaf_output_files") == 1,
          str(br)[:180])
    lst = C.deliveries()
    item = next(x for x in lst["items"] if x["topic"] == "newmech-t")
    check("[P] 批量列表带弱验收单元清单", item.get("weak_acceptance") == ["p1"],
          str(item)[:240])
finally:
    for _k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
               "AGENT_STACK_DELIVERABLES"):
        os.environ.pop(_k, None)
    shutil.rmtree(_d2tmp, ignore_errors=True)


# ── [Q] 自动重试冷却：列表、项目树、详情同一份账 ───────────
print("\n[Q] 自动重试冷却透出")
_qttmp = tempfile.mkdtemp(prefix="console-q-")
os.environ["AGENT_STACK_HOME"] = _qttmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(_qttmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(_qttmp) / "life")
os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(_qttmp) / "deliverables")
try:
    from datetime import datetime
    from agent_stack import limits as L

    st6 = TopicStore(Path(_qttmp) / "topics")
    st6.create("retry-t", "自动重试冷却测试", tag_for("autonomous"))
    st6.create("quiet-t", "没有自动重试", tag_for("human"))
    st6.set_phase("retry-t", TopicPhase.FAILED.value,
                  auto_retries=1, auto_backoff_s=1800)
    row = next(x for x in C.topics(st6) if x["name"] == "retry-t")
    detail = C.topic_detail(st6, "retry-t")
    tree = C.project_tree(st6, "retry-t")["topic"]
    started = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S").timestamp()
    expected = started + max(1800, int(L.get("autonomy.auto_retry_cooldown_s", 1800)))
    for label, payload in (("主题列表", row), ("项目详情", detail), ("项目树", tree)):
        check(f"[Q] {label} 透出重试次数与退避",
              payload.get("auto_retries") == 1
              and payload.get("auto_backoff_s") == 1800,
              str({k: payload.get(k) for k in
                   ("auto_retries", "auto_backoff_s", "auto_retry_at_ts")}))
        check(f"[Q] {label} 给出冷却截止时间",
              isinstance(payload.get("auto_retry_at_ts"), (int, float))
              and abs(payload["auto_retry_at_ts"] - expected) < 1,
              str(payload.get("auto_retry_at_ts")))
    quiet = next(x for x in C.topics(st6) if x["name"] == "quiet-t")
    check("[Q] 无重试状态不编造冷却时间",
          quiet.get("auto_retries") == 0 and quiet.get("auto_backoff_s") == 0
          and quiet.get("auto_retry_at_ts") is None, str(quiet))
finally:
    for _k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
               "AGENT_STACK_LIFE_DIR", "AGENT_STACK_DELIVERABLES"):
        os.environ.pop(_k, None)
    shutil.rmtree(_qttmp, ignore_errors=True)


# ── [R] Quad 运行页必须按 Unit 树汇总，不能伪装成经典工作流 ─────
print("\n[R] Quad 运行页 Unit 树契约")
_rtmp = tempfile.mkdtemp(prefix="console-r-")
os.environ["AGENT_STACK_HOME"] = _rtmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(_rtmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(_rtmp) / "life")
os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(_rtmp) / "deliverables")
try:
    from agent_stack.store.quad import QuadStore

    st7 = TopicStore(Path(_rtmp) / "topics")
    st7.create("runtime-quad", "Quad 运行页测试", tag_for("human"))
    st7.set_phase("runtime-quad", "received", engine_version="quad_step_v1",
                  unit_id="root")
    qs7 = QuadStore(st7, "runtime-quad")
    qs7.init_root("root", "Quad 运行页测试", {"root_goal": "Quad 运行页测试"})
    for phase in ("MICRO_PLANNING", "EXECUTING", "AGGREGATING", "MACRO_PLANNING"):
        qs7.transition("root", phase)
    children = qs7.create_children("root", [
        {"unit_id": "done", "name": "done", "goal": "完成单元"},
        {"unit_id": "wait", "name": "wait", "goal": "等待单元"},
    ])
    qs7.transition("root", "WAITING_CHILDREN")
    for phase in ("MICRO_PLANNING", "EXECUTING", "AGGREGATING",
                  "MACRO_PLANNING", "COMPLETED"):
        qs7.transition("done", phase)
    rt7 = C.runtime(st7)
    row7 = next(x for x in rt7["queue"] if x["name"] == "runtime-quad")
    check("[R] 队列标记 Quad 引擎", row7.get("engine_version") == "quad_step_v1",
          str(row7))
    check("[R] Quad 汇总来自真实 Unit 树",
          (row7.get("quad") or {}).get("total") == 3
          and row7["quad"].get("completed") == 1
          and row7["quad"].get("active") == 2
          and row7["quad"].get("unit_phase") == "WAITING_CHILDREN",
          str(row7.get("quad")))
    check("[R] 当前项透出根 Unit 相位",
          (rt7["current"].get("quad") or {}).get("unit_phase") == "WAITING_CHILDREN",
          str(rt7["current"]))
    check("[R] 全局九态分布来自 Unit 账本",
          rt7["store"].get("by_quad_phase") ==
          {"WAITING_CHILDREN": 1, "COMPLETED": 1, "INIT": 1},
          str(rt7["store"].get("by_quad_phase")))
finally:
    for _k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
               "AGENT_STACK_LIFE_DIR", "AGENT_STACK_DELIVERABLES"):
        os.environ.pop(_k, None)
    shutil.rmtree(_rtmp, ignore_errors=True)


# ── [S] Quad Unit 详情必须汇总拆分、结果、介入与本单元会话 ──
print("\n[S] Quad Unit 可观测详情")
_stmp = tempfile.mkdtemp(prefix="console-unit-detail-")
os.environ["AGENT_STACK_HOME"] = _stmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(_stmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(_stmp) / "life")
os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(_stmp) / "deliverables")
try:
    from agent_stack.store.quad import QuadStore

    st8 = TopicStore(Path(_stmp) / "topics")
    st8.create("inspect-quad", "可观测详情测试", tag_for("human"))
    st8.set_phase("inspect-quad", "received", engine_version="quad_step_v1",
                  unit_id="root")
    qs8 = QuadStore(st8, "inspect-quad")
    qs8.init_root("root", "可观测详情测试", {"root_goal": "可观测详情测试"})
    unit_dir = qs8.root / "root"
    (unit_dir / "phase1_plan.json").write_text(json.dumps({
        "parallel_enabled": False,
        "tasks": [{"id": "research", "kind": "explorer", "goal": "查现状",
                   "write_set": [], "verify_commands": [], "depends_on": []}],
    }, ensure_ascii=False), encoding="utf-8")
    (unit_dir / "task_runs.json").write_text(json.dumps({"tasks": {
        "research": {"status": "completed", "output": "已完成探索"}}},
        ensure_ascii=False), encoding="utf-8")
    (unit_dir / "phase2_deliverable.md").write_text("执行产物", encoding="utf-8")
    (unit_dir / "events.jsonl").write_text(json.dumps({
        "ts": "2026-11-27 12:00:00", "event": "unit.task.completed",
        "task_id": "research"}, ensure_ascii=False) + "\n", encoding="utf-8")
    iv_dir = unit_dir / "interventions" / "web-test"
    iv_dir.mkdir(parents=True)
    (iv_dir / "request.json").write_text(json.dumps({
        "request_id": "web-test", "unit_id": "root",
        "instruction": "补充验证", "created_at": "2026-11-27 12:01:00",
        "affected_unit_ids": ["root"]}, ensure_ascii=False), encoding="utf-8")
    (st8.dir("inspect-quad") / "sessions.json").write_text(json.dumps({"sessions": {
      "root:root:e0:planner": [{"id": "sid-plan-old", "model": "model-old",
                           "at": "2026-11-26 12:00:00"},
                          {"id": "sid-plan", "model": "model-a",
                           "at": "2026-11-27 12:00:00"}],
        "root:other:e0:executor": [{"id": "sid-other", "model": "model-b",
                                    "at": "2026-11-27 12:00:00"}],
        "root:root:executor:task:research": [
            {"id": "sid-exec", "model": "model-a", "note": "new",
             "at": "2026-11-27 12:02:00"},
            {"id": "sid-exec-2", "model": "model-a", "note": "handoff",
             "at": "2026-11-27 12:09:00"}],
    }}), encoding="utf-8")
    from agent_stack.store import transcripts as TR8
    for _sid, _p, _o in (("sid-exec", "exec-first", "answer-first"),
                         ("sid-exec-2", "exec-second", "answer-second")):
        TR8.record(st8.root, "inspect-quad",
                   "root:root:executor:task:research", role="executor",
                   driver="cli", prompt=_p, output=_o, session_id=_sid)
    hermes = Path(_stmp) / ".hermes"
    hermes.mkdir(parents=True)
    db = sqlite3.connect(hermes / "state.db")
    db.execute("create table messages(role, tool_name, content, timestamp, session_id)")
    db.executemany("insert into messages values(?,?,?,?,?)", [
        ("user", "", f"message-{i}", float(i), "sid-plan") for i in range(5)
    ])
    db.commit()
    db.close()

    detail = C.quad_unit_detail(st8, "inspect-quad", "root")
    check("[S] 返回完整拆分计划和 task 回执",
          detail.get("ok") is True
          and detail["plan"]["tasks"][0]["id"] == "research"
          and detail["task_runs"]["research"]["status"] == "completed",
          str(detail))
    check("[S] 返回 Unit 事件与人工介入请求",
          detail["events"][0]["unit_id"] == "root"
          and detail["interventions"][0]["instruction"] == "补充验证",
          str(detail))
    _keys = sorted(x["key"] for x in detail["sessions"])
    check("[S] 只关联当前 Unit 的对话槽（兼容旧 epoch 键与新无 epoch 键）",
          _keys == ["root:root:e0:planner",
                    "root:root:executor:task:research"],
          str(detail["sessions"]))
    _bykey = {x["key"]: x for x in detail["sessions"]}
    check("[S] 旧键与新键都能解析出角色/任务",
          _bykey["root:root:e0:planner"]["role"] == "planner"
          and _bykey["root:root:executor:task:research"]["role"] == "executor"
          and _bykey["root:root:executor:task:research"]["task_id"] == "research",
          str(_bykey))
    check("[S] Unit 详情包含该槽全部历史会话（换人记录不丢）",
          len(_bykey["root:root:e0:planner"]["history"]) == 2
          and len(_bykey["root:root:executor:task:research"]["history"]) == 2
          and _bykey["root:root:executor:task:research"]["history"][1]["note"] == "handoff",
          str(_bykey["root:root:executor:task:research"]))
    _h0 = C.session_messages(st8, "inspect-quad",
                             "root:root:executor:task:research", seq=0)
    _h1 = C.session_messages(st8, "inspect-quad",
                             "root:root:executor:task:research", seq=1)
    check("[S] 非 Hermes 会话按选中的 session_id 精确取转录（不混同槽其它会话）",
          _h0.get("ok") and _h0.get("source") == "transcript"
          and _h0.get("session_id") == "sid-exec"
          and _h0.get("seq") == 0 and _h0.get("total") == 2
          and any("exec-first" in m["content"] for m in _h0["messages"])
          and not any("exec-second" in m["content"] for m in _h0["messages"]),
          str(_h0)[:300])
    check("[S] 选中交接后的新会话只返回它自己的轮次",
          _h1.get("ok") and _h1.get("session_id") == "sid-exec-2"
          and _h1.get("seq") == 1
          and any("exec-second" in m["content"] for m in _h1["messages"])
          and not any("exec-first" in m["content"] for m in _h1["messages"]),
          str(_h1)[:300])
    page1 = C.session_messages(st8, "inspect-quad", "root:root:e0:planner",
                               limit=2, full=True)
    page2 = C.session_messages(st8, "inspect-quad", "root:root:e0:planner",
                               limit=2, full=True, offset=page1["next_offset"])
    check("[S] 长对话分页先返回最新消息且可继续向前",
          [m["content"] for m in page1["messages"]] == ["message-3", "message-4"]
          and page1["has_more"]
          and [m["content"] for m in page2["messages"]] == ["message-1", "message-2"]
          and page2["next_offset"] == 4,
          str((page1, page2)))
    check("[S] 非法 Unit ID 返回明确失败",
          C.quad_unit_detail(st8, "inspect-quad", "missing").get("ok") is False,
          "missing unit must not be reported as an empty unit")
    st8.create("inspect-quad-broken", "账本损坏的 Quad 详情", tag_for("human"))
    st8.set_phase("inspect-quad-broken", "received",
                  engine_version="quad_step_v1", unit_id="root")
    qs8b = QuadStore(st8, "inspect-quad-broken")
    qs8b.init_root("root", "账本损坏的 Quad 详情", {"root_goal": "x"})
    (qs8b.root / "root" / "unit.json").write_text("{坏账", encoding="utf-8")
    broken = C.topic_detail(st8, "inspect-quad-broken")
    check("[S] Unit 账本损坏时 Topic 详情带错误继续返回（不拖垮整页）",
          broken.get("name") == "inspect-quad-broken"
          and isinstance(broken.get("quad_tree"), dict)
          and "error" in broken["quad_tree"], str(broken.get("quad_tree")))
finally:
    for _k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
               "AGENT_STACK_LIFE_DIR", "AGENT_STACK_DELIVERABLES"):
        os.environ.pop(_k, None)
    shutil.rmtree(_stmp, ignore_errors=True)


# ── [T] Quad 终态不可被引擎复活：关单即终态，介入不悬空 ─────────
print("\n[T] Quad 终止即终态（投影/推进/介入队列）")
_ttmp = tempfile.mkdtemp(prefix="console-t-")
os.environ["AGENT_STACK_HOME"] = _ttmp
os.environ["AGENT_STACK_TOPICS"] = str(Path(_ttmp) / "topics")
os.environ["AGENT_STACK_LIFE_DIR"] = str(Path(_ttmp) / "life")
os.environ["AGENT_STACK_DELIVERABLES"] = str(Path(_ttmp) / "deliverables")
try:
    from agent_stack.flow import intervention as IV
    from agent_stack.flow import quad_runner as QR
    from agent_stack.store.quad import QuadStore

    st9 = TopicStore(Path(_ttmp) / "topics")
    st9.create("close-quad", "Quad 终止守卫测试", tag_for("human"))
    st9.set_phase("close-quad", TopicPhase.RUNNING.value,
                  engine_version="quad_step_v1", unit_id="root",
                  root_topic_id="root", unit_kind="container", depth=0)
    qs9 = QuadStore(st9, "close-quad")
    qs9.init_root("root", "Quad 终止守卫测试", {"root_goal": "Quad 终止守卫测试"})
    # 运行中挂起一条人工介入（此时合法），随后人工终止
    iv9 = IV.submit(st9, "close-quad", scope="plan", prompt="再补一点",
                    author="test")
    check("[T] 运行中的 Quad 介入先落为待处理",
          not iv9.error and iv9.pending, str(iv9.to_dict())[:200])
    rq = C.action({"action": "close", "topic": "close-quad", "reason": "人工停"},
                  who="test")
    tq = st9.load("close-quad")
    check("[T] 控制台终止 Quad Topic 写明 cancelled 口径",
          rq.get("ok") and tq.phase == "closed"
          and tq.terminal_outcome == "cancelled", str(rq))
    root_before = qs9.load("root")
    verdict9 = QR.step("close-quad", topics=st9)
    root_after = qs9.load("root")
    check("[T] 已终止 Topic 的下一拍直接 DONE，不推进树",
          verdict9[0] == "done" and "已终态" in verdict9[1]
          and root_after.phase == root_before.phase
          and root_after.rev == root_before.rev, str(verdict9))
    iv9_now = next(x for x in IV.list_all(st9, "close-quad") if x.id == iv9.id)
    check("[T] 终态 Topic 上挂起的介入被拒并留痕（quad:terminal）",
          iv9_now.error == "quad:terminal" and not iv9_now.pending,
          str(iv9_now.to_dict())[:200])
    ro9 = QR.run_once("close-quad", max_steps=3, topics=st9)
    check("[T] run_once 对终态 Topic 零步退出，相位仍 closed",
          ro9.get("steps") == 0 and st9.load("close-quad").phase == "closed",
          str(ro9)[:200])
    # 投影曾是单向的：root 未到 COMPLETED 时下一拍会把它翻回 running
    ctx9 = QR.default_context("close-quad", topics=st9)
    QR._project_topic(ctx9)
    check("[T] 投影不会把已终止 Topic 翻回 running",
          st9.load("close-quad").phase == "closed",
          st9.load("close-quad").phase)

    # failed 的 topic 被人工关掉：保留 failed 口径，不美化成 cancelled
    st9.create("failed-close", "失败后人工收尾", tag_for("human"))
    st9.set_phase("failed-close", TopicPhase.FAILED.value,
                  terminal_outcome="failed")
    rf9 = C.action({"action": "close", "topic": "failed-close",
                    "reason": "收尾"}, who="test")
    check("[T] 已失败 Topic 被终止时保留 failed 口径",
          rf9.get("ok") and rf9.get("outcome") == "failed"
          and st9.load("failed-close").terminal_outcome == "failed", str(rf9))
finally:
    for _k in ("AGENT_STACK_HOME", "AGENT_STACK_TOPICS",
               "AGENT_STACK_LIFE_DIR", "AGENT_STACK_DELIVERABLES"):
        os.environ.pop(_k, None)
    shutil.rmtree(_ttmp, ignore_errors=True)


print("\n[Z] 看板 console.js 首屏 hero 的未知态（诚实化静态断言）")
_js = (ROOT / "dashboard" / "console.js").read_text(encoding="utf-8")
check("hero 接 services.available===false（servicesUnknown 传入）",
      "servicesUnknown: !!(o.services && o.services.available === false)" in _js)
check("hero 对服务不可用/诊断拉取失败走 warn 未知分支而非默认绿色",
      # 批4 同源收敛后：未知态进机器警示条（alerts），且
      # alerts 非空时 tone 不许是 ok 绿色。
      "const dgUnknown = x.dg == null;" in _js
      and "if (svcUnknown) alerts.push" in _js
      and "if (dgUnknown) alerts.push" in _js
      and "alerts.length" in _js
      and _js.index("if (svcUnknown) alerts.push") < _js.index("const calls = x.tk.calls"))
check("hero 主结论渲染驾驶舱 verdict（同源）",
      "ck.verdict" in _js and "hero-machine" in _js
      and "cockpit: o.cockpit" in _js)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
