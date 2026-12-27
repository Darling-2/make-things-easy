#!/usr/bin/env python3
"""拓扑投影校验扩面（第六十六批）回归。

钉住：check_topology 对环（依赖环/父子环/自环）/孤儿/重复边/
多父/缺引用/父子不一致/重复 id/坏形状逐类明说不抛，healthy
树 ok 且 issues 空（数过为零）；多根/无根/指定根缺失时可达集
写 None 不冒充全可达；明细封顶 counts 是全数。unit_topology
带 check 子面（根口径同投影），投影失败时校验照常给。
dashboard 拓扑卡渲染校验问题/通过/旧响应未知。Node 不可用时
明说跳过渲染段。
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
PROJ = ROOT / "src" / "agent_stack" / "flow" / "topology_projection.py"
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.apps import swarm_views as SV               # noqa: E402
from agent_stack.contracts.unit import QuadUnit              # noqa: E402
from agent_stack.flow import topology_projection as TP       # noqa: E402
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


def kinds(report: dict) -> set:
    return set(report["counts"])


print("[A] 接线锚点")
html_text = HTML.read_text(encoding="utf-8")
check("check_topology 进 __all__ 且控制台带 check",
      '"check_topology"' in PROJ.read_text(encoding="utf-8")
      and "TP.check_topology(" in VIEWS.read_text(encoding="utf-8")
      and "swTopologyCheck(f.check)" in html_text
      and "function swTopologyCheck(check)" in html_text)

print("[B] healthy / 空集合")
healthy = [
    {"unit_id": "root", "children_ids": ["a", "b"]},
    {"unit_id": "a", "parent_id": "root"},
    {"unit_id": "b", "parent_id": "root", "depends_on": ["a"]},
]
rep = TP.check_topology(healthy)
check("healthy ok、issues 空、可达全数",
      rep["ok"] and rep["issues"] == [] and rep["counts"] == {}
      and rep["root"] == "root" and rep["reachable_count"] == 3
      and rep["unreachable"] == [], str(rep))
rep = TP.check_topology([])
check("空集合 empty 明说、可达未知",
      not rep["ok"] and kinds(rep) == {"empty_units"}
      and rep["reachable_count"] is None
      and rep["unreachable"] is None, str(rep))
check("往返校验与投影不受影响",
      TP.verify_roundtrip(healthy)[0]
      and "b@a" in TP.project_tree(healthy))

print("[C] 环：依赖环/父子环/自环")
rep = TP.check_topology([
    {"unit_id": "root", "children_ids": ["a", "b"]},
    {"unit_id": "a", "parent_id": "root", "depends_on": ["b"]},
    {"unit_id": "b", "parent_id": "root", "depends_on": ["a"]},
])
check("依赖环逐类明说且不误报孤儿",
      kinds(rep) == {"dependency_cycles"}
      and rep["issues"][0]["units"] == ["a", "b"]
      and rep["unreachable"] == [], str(rep))
rep = TP.check_topology([
    {"unit_id": "x", "children_ids": ["y"]},
    {"unit_id": "y", "children_ids": ["x"]},
])
check("父子环+无根，可达未知不冒充",
      kinds(rep) == {"tree_cycles", "no_root"}
      and rep["unreachable"] is None
      and rep["reachable_count"] is None, str(rep))
rep = TP.check_topology([
    {"unit_id": "root", "children_ids": ["a"]},
    {"unit_id": "a", "parent_id": "root", "depends_on": ["a"],
     "children_ids": ["a"]},
])
check("自依赖与父子自环分开报（自引同时构成多父）",
      kinds(rep) == {"self_dependencies", "tree_cycles",
                     "multi_parent"},
      str(rep["counts"]))

print("[D] 孤儿/多根/指定根")
tree = [
    {"unit_id": "root", "children_ids": ["a"]},
    {"unit_id": "a", "parent_id": "root"},
    {"unit_id": "x", "parent_id": "root", "children_ids": ["y"]},
    {"unit_id": "y", "parent_id": "x"},
]
rep = TP.check_topology(tree, root_id="root")
check("指定根下孤儿逐个明说",
      rep["counts"].get("orphans") == 2
      and rep["unreachable"] == ["x", "y"]
      and rep["reachable_count"] == 2, str(rep))
rep = TP.check_topology(tree)
check("无指定根多根明说、孤儿口径不硬判",
      "multiple_roots" in kinds(rep)
      and "orphans" not in kinds(rep)
      and rep["unreachable"] is None, str(rep["counts"]))
rep = TP.check_topology(tree, root_id="ghost")
check("指定根缺失明说、可达未知",
      "missing_root" in kinds(rep)
      and rep["unreachable"] is None, str(rep["counts"]))

print("[E] 重复边/多父/缺引用/父子不一致")
rep = TP.check_topology([
    {"unit_id": "root", "children_ids": ["a", "a", "ghost"]},
    {"unit_id": "a", "parent_id": "root",
     "depends_on": ["b", "b", "gone"]},
    {"unit_id": "b", "parent_id": "root"},
    {"unit_id": "c", "parent_id": "nope", "children_ids": ["a"]},
], root_id="root")
want = {"duplicate_child_edges", "duplicate_dependency_edges",
        "missing_children", "missing_dependencies",
        "missing_parent", "parent_child_mismatch", "multi_parent",
        "orphans"}
check("七类问题同报不漏", want <= kinds(rep), str(rep["counts"]))
check("重复边 detail 带次数",
      any("重复引用 a（2 次）" in i["detail"]
          for i in rep["issues"]), str(rep["issues"]))

print("[F] 重复 id/非法 id/坏形状不抛")
rep = TP.check_topology([
    {"unit_id": "root", "children_ids": ["a"]},
    {"unit_id": "a", "parent_id": "root"},
    {"unit_id": "a", "parent_id": "root"},
    {"unit_id": "bad id!", "children_ids": "not-a-list"},
    {"unit_id": "", "depends_on": 42},
])
check("重复/非法/坏形状逐类明说",
      {"duplicate_units", "invalid_ids", "bad_shapes"}
      <= kinds(rep)
      and rep["counts"]["invalid_ids"] == 2
      and rep["counts"]["bad_shapes"] == 2, str(rep["counts"]))

print("[G] 明细封顶 counts 全数")
many = [{"unit_id": "root",
         "children_ids": [f"u{i}" for i in range(120)]}] + [
    {"unit_id": f"u{i}", "parent_id": "root",
     "depends_on": [f"gone{i}"]} for i in range(120)]
rep = TP.check_topology(many)
check("120 条缺引用 counts 全数、issues 封顶 truncated",
      rep["counts"]["missing_dependencies"] == 120
      and len(rep["issues"]) == 100 and rep["truncated"],
      str((rep["counts"], len(rep["issues"]))))

print("[H] unit_topology 带 check（真 store）")
tmp = tempfile.mkdtemp(prefix="swarm-topo-check-")
store = TopicStore(Path(tmp) / "topics")
store.create("quad1", "root goal", tag_for("human"))
store.set_phase("quad1", "received", engine_version="quad_step_v1",
                unit_id="root", root_topic_id="root")
qs = QuadStore(store, "quad1")
qs.init_root("root", "root goal", {"root_goal": "root goal"})
for uid, parent, children, deps in (
        ("a", "root", [], ["b"]), ("b", "root", [], ["a"]),
        ("orphan", "root", [], [])):
    p = qs.root / uid
    p.mkdir(parents=True, exist_ok=True)
    (p / "unit.json").write_text(json.dumps(QuadUnit(
        unit_id=uid, topic_id="quad1", parent_id=parent, goal=uid,
        children_ids=children, depends_on=deps).to_dict()),
        encoding="utf-8")
root_d = qs.load("root").to_dict()
root_d["children_ids"] = ["a", "b"]
(qs.root / "root" / "unit.json").write_text(
    json.dumps(root_d), encoding="utf-8")
topo = SV.unit_topology(store, "quad1")
check("控制台面 check 报依赖环+孤儿",
      topo["ok"] and topo["check"]["ok"] is False
      and topo["check"]["counts"].get("dependency_cycles") == 1
      and topo["check"]["counts"].get("orphans") == 1
      and topo["check"]["unreachable"] == ["orphan"],
      str(topo.get("check")))

print("[I] dashboard Node 渲染（问题/通过/旧响应未知/英文/转义）")
node = shutil.which("node")
if not node:
    print("  跳过：Node.js 不可用；渲染段未执行（接线断言已跑）")
else:
    start = html_text.index("// ── Swarm 面（第二十六批")
    end = html_text.index("let REFRESH_INFLIGHT", start)
    segment = html_text[start:end]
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
    bad_face = {
        "ok": True, "name": "quad1", "projection": "root(a)",
        "projection_why": "", "root": "root", "roots": ["root"],
        "nodes": [], "edges": [], "phases": {}, "unit_count": 4,
        "check": TP.check_topology(tree, root_id="root"),
        "source": "test",
    }
    ok_face = dict(bad_face, check=TP.check_topology(healthy))
    legacy_face = {k: v for k, v in bad_face.items() if k != "check"}
    xss_face = dict(bad_face, check={
        "ok": False, "counts": {"orphans": 1},
        "issues": [{"kind": "orphans", "units": ["<b>x</b>"],
                    "detail": "<script>alert(1)</script> 孤儿"}],
        "unreachable": ["<b>x</b>"], "truncated": False})
    fixtures = {"BAD": bad_face, "OKF": ok_face,
                "LEGACY": legacy_face, "XSS": xss_face}
    test_js = r"""
const assert = require("assert");
let html = swTopology(BAD);
assert.ok(html.includes("拓扑校验问题"), "问题标题");
assert.ok(html.includes("孤儿（根不可达）"), "孤儿标签");
assert.ok(html.includes("从根 root 沿 children 不可达"), "孤儿明细");
html = swTopology(OKF);
assert.ok(html.includes("拓扑校验通过"), "通过明说");
assert.ok(html.includes("数过为零"), "数过为零口径");
html = swTopology(LEGACY);
assert.ok(html.includes("拓扑校验未知"), "旧响应未知");
assert.ok(html.includes("不是校验通过"), "不冒充通过");
html = swTopology(XSS);
assert.ok(!html.includes("<script>alert(1)</script>"), "detail 转义");
assert.ok(html.includes("&lt;script&gt;"), "转义后可见");
state.lang = "en";
html = swTopology(BAD);
assert.ok(html.includes("Topology check issues"), "英文标题");
assert.ok(html.includes("orphans (unreachable from root)"), "英文标签");
console.log("swarm topology check 渲染回归通过");
"""
    for key, fixture in fixtures.items():
        test_js = test_js.replace(
            key, json.dumps(fixture, ensure_ascii=False))
    with tempfile.TemporaryDirectory(prefix="swarm-topo-js-") as td:
        script = Path(td) / "test.js"
        script.write_text(harness + segment + test_js,
                          encoding="utf-8")
        proc = subprocess.run([node, str(script)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    check("Node 渲染回归（问题/通过/未知/英文/转义）",
          proc.returncode == 0
          and "swarm topology check 渲染回归通过" in proc.stdout,
          (proc.stdout + proc.stderr)[-800:])

print(f"\n通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项:", _bad)
    sys.exit(1)
