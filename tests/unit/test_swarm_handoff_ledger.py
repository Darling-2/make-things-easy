#!/usr/bin/env python3
"""handoff/通信账本汇总投影（第六十七批）回归。

钉住：第十五面 handoff（schema v1 可选面，旧十四面缺席仍
过校验）只读汇总两本账——通信队列存量消息方向分布
（sender_kind→recipient_kind、发送→收件对封顶、类型/状态/
已读/群发/完成类群发违规）与 unit handoff.payload 现场
校验（outcome/方向/错误分类/双 ID/重复幂等键）。拒绝原因
口径：历史拒绝不落盘无账，denied 只在矩阵启用时按当前
声明复核存量消息，未启用/声明非法写 None 不写 0。正文与
summary 不进投影；扫描封顶 truncated 明说；队列根不存在
真零、读不出来计数 None。真消息由 queue.send 落盘、真
payload 落 unit.json；dashboard 渲染/缺失未知，Node 不
可用时明说跳过渲染段。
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
from agent_stack.contracts.unit import QuadUnit              # noqa: E402
from agent_stack.gateways.message import queue as Q          # noqa: E402
from agent_stack.gateways.message.flows import (             # noqa: E402
    CommunicationPolicy)
from agent_stack.store.quad import QuadStore                 # noqa: E402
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


tmp = tempfile.mkdtemp(prefix="swarm-handoff-ledger-")
store = TopicStore(Path(tmp) / "topics")
qroot = Path(tmp) / "queue"

print("[A] 接线锚点")
# 实现已拆至 views_doctor/views_overview/views_contract，接线锚点读四文件拼接
views_src = "".join((VIEWS.parent / _n).read_text(encoding="utf-8")
                 for _n in ("views.py", "views_doctor.py",
                            "views_overview.py", "views_contract.py"))
html = HTML.read_text(encoding="utf-8")
check("overview 第十五面 handoff 可选面",
      '"handoff", "orca", "topology")' in views_src
      and '_OPTIONAL_FACES = frozenset(("doctor_history", "handoff"))'
      in views_src)
check("dashboard 渲染 handoff 卡",
      "function swHandoff(f)" in html
      and 'swSafe("handoff", swHandoff, d.handoff)' in html)

print("[B] 空账真零/未知口径")
empty = SV.handoff_ledger(store, queue_root=qroot, env={})
check("队列根不存在真零、denied 未启用写 None",
      empty["comm"]["exists"] is False
      and empty["comm"]["count"] == 0
      and empty["comm"]["denied"] is None
      and empty["comm"]["policy_enabled"] is False)
check("无 topic handoff 真零",
      empty["handoff"]["with_payload"] == 0
      and empty["handoff"]["outcomes"] == {})
unconf = SV.handoff_ledger(store, env={})
check("注入 env 未给队列根计数 None 不偷读真 home",
      unconf["comm"]["root_source"] == "unconfigured"
      and unconf["comm"]["count"] is None
      and "未配置" in unconf["comm"]["error"])

print("[C] 真队列方向分布 + 拒绝复核")
# 矩阵关时落盘：合法边、未声明边、自发、完成类群发、a2a 主体。
Q.send("worker", "secret-body-1", sender="coordinator",
       type="request", root=qroot)
Q.send("worker", "x", sender="coordinator", type="note", root=qroot)
Q.send("coordinator", "x", sender="worker", type="note", root=qroot)
Q.send("stranger", "x", sender="worker", type="note", root=qroot)
Q.send("worker", "x", sender="worker", type="note", root=qroot)
Q.send("@all", "x", sender="coordinator", type="worker_done",
       root=qroot)
Q.send("coordinator", "x", sender="a2a:card1", type="note",
       root=qroot)
# 坏文件计数不丢行。
(qroot / "worker" / "bad.json").write_text("{oops", encoding="utf-8")

no_pol = SV.handoff_ledger(store, queue_root=qroot, env={})
comm = no_pol["comm"]
check("存量计数/坏文件/未读",
      comm["count"] == 7 and comm["bad_files"] == 1
      and comm["unread"] == 7 and comm["triggering"] == 1,
      str(comm))
check("方向分布按主体类",
      comm["directions"].get("local->local") == 5
      and comm["directions"].get("local->group:all") == 1
      and comm["directions"].get("a2a->local") == 1,
      str(comm["directions"]))
check("发送→收件对封顶行",
      {"name": "coordinator -> worker", "count": 2} in comm["pairs"])
check("群发与完成类群发违规",
      comm["group_recipients"] == 1
      and comm["completion_group_violations"] == 1)
check("矩阵未启用 denied None 不冒充零拒绝",
      comm["denied"] is None and comm["denied_reasons"] is None)
check("正文不进投影", "secret-body-1" not in json.dumps(no_pol))

pol = CommunicationPolicy(
    ["coordinator>worker", "worker>coordinator", "a2a:*>coordinator"])
with_pol = SV.handoff_ledger(store, queue_root=qroot, policy=pol,
                             env={})
comm2 = with_pol["comm"]
check("按当前矩阵复核 denied 分类",
      comm2["policy_enabled"] is True and comm2["denied"] == 3
      and comm2["denied_reasons"] == {
          "completion_group": 1, "self_send": 1,
          "undeclared_edge": 1},
      str(comm2["denied_reasons"]))
check("denied_recent 带方向与分类无正文",
      len(comm2["denied_recent"]) == 3
      and all("content" not in r for r in comm2["denied_recent"]))

env_pol = SV.handoff_ledger(
    store, queue_root=qroot,
    env={"AGENT_STACK_COMM_FLOWS": "coordinator>worker"})
check("env 矩阵同包读", env_pol["comm"]["policy_enabled"] is True
      and env_pol["comm"]["denied"] == 5,
      str(env_pol["comm"]["denied"]))
bad_env = SV.handoff_ledger(
    store, queue_root=qroot,
    env={"AGENT_STACK_COMM_FLOWS": "a2a>worker"})
check("env 声明非法 denied None + policy_error 明说",
      bad_env["comm"]["denied"] is None
      and "声明非法" in bad_env["comm"]["policy_error"])

print("[D] 队列根读不出来/扫描封顶")
not_dir = Path(tmp) / "not-dir"
not_dir.write_text("x", encoding="utf-8")
unreadable = SV.handoff_ledger(store, queue_root=not_dir, env={})
check("队列根是文件计数 None + error",
      unreadable["comm"]["count"] is None
      and unreadable["comm"]["error"])
capped = SV.handoff_ledger(store, queue_root=qroot, env={}, limit=3)
check("扫描封顶 truncated 窗口口径",
      capped["comm"]["truncated"] is True
      and capped["comm"]["candidate_count"] == 8
      and capped["comm"]["scanned_count"] == 3)

print("[E] handoff payload 账")
store.create("quad1", "root goal", tag_for("human"))
store.set_phase("quad1", "received", engine_version="quad_step_v1",
                unit_id="root", root_topic_id="root")
qs = QuadStore(store, "quad1")
qs.init_root("root", "root goal", {"root_goal": "root goal"})


def write_unit(uid, handoff):
    p = qs.root / uid
    p.mkdir(parents=True, exist_ok=True)
    (p / "unit.json").write_text(json.dumps(QuadUnit(
        unit_id=uid, topic_id="quad1", parent_id="root", goal=uid,
        handoff=handoff).to_dict()), encoding="utf-8")


write_unit("a", {"payload": {
    "from_unit": "a", "to_unit": "root", "outcome": "succeeded",
    "summary": "secret-summary", "task_id": "t1",
    "dispatch_id": "d1"}})
write_unit("b", {"payload": {
    "from_unit": "b", "to_unit": "root", "outcome": "succeeded",
    "task_id": "t1", "dispatch_id": "d1"}})  # 重复幂等键
write_unit("c", {"payload": {"outcome": "weird"}})  # 缺 from + 坏 outcome
write_unit("d", {"decisions": ["x"]})               # 无 payload
write_unit("e", {"payload": "oops"})                # 坏 payload 形状
write_unit("f", {})                                 # 无 handoff

led = SV.handoff_ledger(store, queue_root=qroot, env={})["handoff"]
check("payload 计数分层",
      led["with_handoff"] == 5 and led["with_payload"] == 3
      and led["no_payload"] == 1 and led["bad_payload"] == 1,
      str(led))
check("outcome/方向分布",
      led["outcomes"] == {"succeeded": 2, "weird": 1}
      and {"name": "a -> root", "count": 1} in led["pairs"])
check("校验错误分类",
      led["invalid"] == 1
      and led["error_reasons"] == {"bad_outcome": 1,
                                   "missing_from_unit": 1},
      str(led["error_reasons"]))
check("双 ID 与重复幂等键",
      led["dual_id_signals"] == 2
      and led["duplicate_idempotency_keys"] == 1)
check("summary 不进投影",
      "secret-summary" not in json.dumps(led))
only = SV.handoff_ledger(store, "quad1", queue_root=qroot,
                         env={})["handoff"]
check("name 只扫该 topic", only["topics_scanned"] == 1
      and only["units_scanned"] == 7)

print("[F] overview 第十五面 + 旧十四面仍过校验 + 只读")
before = sorted(str(p) for p in Path(tmp).rglob("*"))
ov = SV.swarm_overview(store, dependencies_env={},
                       handoff_queue_root=qroot)
check("overview 十五面含 handoff 且计数对齐",
      ov["meta"]["face_count"] == 15
      and "handoff" in ov["meta"]["faces"]
      and ov["handoff"]["comm"]["count"] == 7
      and SV.validate_overview(ov) == [],
      str(SV.validate_overview(ov)))
old = json.loads(json.dumps(ov))
del old["handoff"]
del old["meta"]["faces"]["handoff"]
old["meta"]["face_count"] = 14
old["meta"]["ok_count"] -= 1
check("旧十四面 v1 缺 handoff 仍过校验",
      SV.validate_overview(old) == [],
      str(SV.validate_overview(old)))
after = sorted(str(p) for p in Path(tmp).rglob("*"))
check("投影只读不落新文件", before == after)

print("[G] dashboard Node 渲染")
node = shutil.which("node")
if not node:
    print("  - node 不可用，明说跳过渲染段")
else:
    fixture = with_pol
    fixture["handoff"] = led
    fixture["source"] = "s"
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
const out = swHandoff(fixture);
const missing = swHandoff(null);
const noPol = swHandoff({comm: {count: 1, denied: null,
  policy_enabled: false, directions: {}, types: {}, states: {},
  pairs: [], recent: []}, handoff: null, source: "s"});
state.lang = "en";
const en = swHandoff(fixture);
console.log(JSON.stringify({out, missing, noPol, en}));
"""
    js = Path(tmp) / "render.js"
    js.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [node, str(js), json.dumps(fixture)],
        capture_output=True, text=True, timeout=60)
    check("node 渲染不抛", proc.returncode == 0, proc.stderr[-400:])
    if proc.returncode == 0:
        rendered = json.loads(proc.stdout)
        check("渲染方向/拒绝原因/outcome",
              "方向" in rendered["out"]
              and "拒绝原因" in rendered["out"]
              and "undeclared_edge" in rendered["out"]
              and "outcome" in rendered["out"])
        check("面缺失写未知不写假 0", "没有数据" in rendered["missing"])
        check("矩阵未启用拒绝未知明说",
              "通信矩阵未启用" in rendered["noPol"])
        check("英文渲染", "directions" in rendered["en"]
              and "denial reasons" in rendered["en"])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
