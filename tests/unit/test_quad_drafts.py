#!/usr/bin/env python3
"""Quad 草稿保护：执行 dashboard/console.js 中真实 JS 函数的轻量 DOM 回归。

不依赖浏览器或 npm：从 console.js 提取相关函数，在 Node vm 中运行。
这验证状态与 DOM 交互逻辑，不替代真实浏览器的视觉/布局检查。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JS_FILE = ROOT / "dashboard" / "console.js"

JS = r"""
const state = {project: "p1", treeTab: "sessions", quadDrafts: {}, quadUI: {}};
function quadDraftKey(project, unitId) {
  return `${project || state.project}::${unitId || ""}`;
}
function makeEl(value = "") {
  return {value, selectionStart: 0, selectionEnd: 0, disabled: false,
    scrollTop: 0, scrollHeight: 1000, clientHeight: 400,
    active: false,
    focus() { this.active = true; if (global.document) document.activeElement = this; },
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }};
}
let box = makeEl("");
let log = makeEl("");
global.document = {activeElement: null};
function $(sel) {
  if (sel === "#cc-prompt") return box;
  if (sel === "#chat-log") return log;
  return null;
}
"""


def extract_function(source: str, signature: str) -> str:
    start = source.index(signature)
    # 先跳过参数列表中的默认对象（如 opts = {}），不能把它当成函数体。
    params = source.index("(", start)
    paren_depth = 0
    quote = ""
    for i in range(params, len(source)):
        ch = source[i]
        if quote:
            if ch == quote and source[i - 1] != "\\":
                quote = ""
            continue
        if ch in "'\"`":
            quote = ch
        elif ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth == 0:
                brace = source.index("{", i + 1)
                break
    else:
        raise AssertionError(f"无法定位参数列表：{signature}")
    depth = 0
    quote = ""
    escaped = False
    for i in range(brace, len(source)):
        ch = source[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "'\"`":
            # 跳过行注释里的引号，否则注释中的反引号会被当成字符串起点，
            # 导致函数括号匹配提前结束。
            line_start = source.rfind("\n", 0, i) + 1
            if quote == "" and "//" in source[line_start:i]:
                continue
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start:i + 1]
    raise AssertionError(f"无法提取函数：{signature}")


def main() -> int:
    node = shutil.which("node")
    if not node:
        print("跳过：Node.js 不可用；本测试需要执行真实前端函数")
        return 0
    text = JS_FILE.read_text(encoding="utf-8")
    signatures = [
        "function saveQuadDraft(",
        "function noteQuadDraftInput(",
        "function captureQuadScroll(",
        "function restoreQuadDraft(",
        "async function openQuadUnit(",
        "async function sendQuadInstruction(",
    ]
    funcs = "\n".join(extract_function(text, sig) for sig in signatures)
    test = r"""
const assert = require("assert");
box.value = "不要丢掉这句话";
box.selectionStart = box.selectionEnd = 7;
box.active = true;
document.activeElement = box;
log.scrollTop = 123;
log.scrollHeight = 1000; log.clientHeight = 400;
saveQuadDraft("u1");
captureQuadScroll("u1");

// 模拟轮询重绘产生的新 textarea / log 元素。
box = makeEl(""); log = makeEl("");
restoreQuadDraft("u1");
assert.equal(box.value, "不要丢掉这句话");
assert.equal(box.selectionStart, 7);
assert.equal(box.selectionEnd, 7);
assert.equal(box.active, true);
assert.equal(log.scrollTop, 123);

// 另一 Unit 的草稿严格隔离。
box.value = "u2 draft";
saveQuadDraft("u2");
box = makeEl("");
restoreQuadDraft("u1");
assert.equal(box.value, "不要丢掉这句话");
box = makeEl("");
restoreQuadDraft("u2");
assert.equal(box.value, "u2 draft");

// 贴底状态在刷新后仍贴底，而不是恢复旧的绝对位置。
state.quadUI["p1::u1"].atBottom = true;
log = makeEl("");
restoreQuadDraft("u1");
assert.equal(log.scrollTop, 1000);

// 发送成功的清理逻辑与 openQuadUnit 使用同一个键。
const key = quadDraftKey(state.project, "u1");
delete state.quadDrafts[key]; delete state.quadUI[key];
box = makeEl("");
restoreQuadDraft("u1");
assert.equal(box.value, "");
// ── 完整 openQuadUnit 刷新路径（R1 F11 回归）────────────────────
function resetFullPath() {
  state.project = "p1"; state.projectSel = null; state.quadSelected = "";
  state.quadUnitDetail = null; state.quadUnitReq = 0; state.treeTab = "intervene";
  state.chatSeq = {}; state.chatOffset = {}; state.chatFocus = "";
  state.projectDetail = {sessions: []}; state.projectTree = {sessions: []};
  state.quadActionNotice = "";
  state.quadTree = {unit_id: "u1", id: "quad:u1", goal: "U1", phase: "RUNNING",
    schedule_state: "ready", control_state: "running", children: []};
  box = makeEl(""); box.dataset = {unitId: "u1"};
  log = makeEl("");
}
const deferred = [];
global.api = (url) => new Promise((resolve) => deferred.push({url, resolve}));
global.renderQuadTree = () => {};
global.focusTreeTrigger = () => {
  if (state.quadUnitReq > 0) throw new Error("preserve refresh must not steal focus");
};
global.openTreeDrawer = () => {
  // 真实重绘会销毁旧 textarea 并创建一个空框。
  box = makeEl(""); box.dataset = {unitId: "u1"};
  log = makeEl("");
};
global.renderTreeDrawer = () => {
  box = makeEl(""); box.dataset = {unitId: "u1"};
  log = makeEl("");
};
(async () => {
  resetFullPath();
  const opening = openQuadUnit("u1");
  await Promise.resolve();
  assert.equal(deferred.length, 1);
  box.value = "请求期间继续输入";
  box.selectionStart = box.selectionEnd = 8;
  box.active = true; document.activeElement = box;
  noteQuadDraftInput("u1");
  deferred.shift().resolve({ok: true, unit: {unit_id: "u1", phase: "RUNNING"},
    sessions: [], events: [], interventions: []});
  await opening;
  assert.equal(box.value, "请求期间继续输入");
  assert.equal(box.selectionStart, 8);
  assert.equal(box.active, true);

  // 自动刷新（preserve）不抢焦点，再次模拟响应期间输入。
  const refreshing = openQuadUnit("u1", {preserve: true});
  await Promise.resolve();
  box.value = "第二次输入";
  noteQuadDraftInput("u1");
  deferred.shift().resolve({ok: true, unit: {unit_id: "u1", phase: "RUNNING"},
    sessions: [], events: [], interventions: []});
  await refreshing;
  assert.equal(box.value, "第二次输入");
  assert.equal(box.active, true);

  // 发送成功：立即清空；随后 loadProjectTree 触发的 preserve 刷新不能复活旧文本。
  state.quadUnitDetail = {ok: true, unit: {unit_id: "u1", phase: "RUNNING",
    control_state: "running", epoch: 1}, interventions: []};
  let treeResolve;
  global.act = async () => ({ok: true, control_state: "requested", request_id: "r1"});
  global.loadProjectTree = () => new Promise((resolve) => { treeResolve = resolve; });
  box.value = "发送这条指令";
  const sending = sendQuadInstruction();
  await Promise.resolve(); await Promise.resolve();
  assert.equal(box.value, "");
  assert.equal(state.quadDrafts["p1::u1"], "");
  saveQuadDraft("u1"); // 模拟旧刷新读取已被清空的当前 DOM
  treeResolve();
  await sending;
  assert.equal(state.quadDrafts["p1::u1"], "");

  // 同一 Unit 等待发送期间继续输入：成功后只能清已发送版本，不能清空新草稿。
  state.project = "p1";
  state.projectSel = {type: "quad", node: {unit_id: "u1"}};
  state.quadUnitDetail = {ok: true, unit: {unit_id: "u1", phase: "RUNNING",
    control_state: "running", epoch: 1}, interventions: []};
  box.value = "先发送这一句";
  box.selectionStart = box.selectionEnd = 7;
  noteQuadDraftInput("u1");
  let resolveSameAct;
  global.act = () => new Promise((resolve) => { resolveSameAct = resolve; });
  global.loadProjectTree = async () => {};
  const sendingSameUnit = sendQuadInstruction();
  await Promise.resolve(); await Promise.resolve();
  box.value = "等待期间继续写的新指令";
  box.selectionStart = box.selectionEnd = 11;
  noteQuadDraftInput("u1");
  resolveSameAct({ok: true, control_state: "requested", request_id: "r-same"});
  await sendingSameUnit;
  assert.equal(box.value, "等待期间继续写的新指令");
  assert.equal(box.selectionStart, 11);
  assert.equal(state.quadDrafts["p1::u1"], "等待期间继续写的新指令");

  // 发送中详情刷新替换编辑器：旧节点的迟到 input 不得覆盖内存；成功后
  // 即使旧节点已不在 DOM，也必须清掉已发送版本，不能下次打开又复活。
  state.project = "p1";
  state.projectSel = {type: "quad", node: {unit_id: "u1"}};
  state.quadUnitDetail = {ok: true, unit: {unit_id: "u1", phase: "RUNNING",
    control_state: "running", epoch: 1}, interventions: []};
  box = makeEl("替换前发送的旧文本"); box.dataset = {unitId: "u1"};
  noteQuadDraftInput("u1", box);
  let resolveReplacedAct;
  global.act = () => new Promise((resolve) => { resolveReplacedAct = resolve; });
  const sendingReplaced = sendQuadInstruction();
  await Promise.resolve(); await Promise.resolve();
  const oldEditor = box;
  box = makeEl("替换前发送的旧文本"); box.dataset = {unitId: "u1"};
  noteQuadDraftInput("u1", oldEditor); // 旧节点迟到事件应被忽略
  assert.equal(state.quadDrafts["p1::u1"], "替换前发送的旧文本");
  resolveReplacedAct({ok: true, control_state: "requested", request_id: "r-replaced"});
  await sendingReplaced;
  assert.equal(box.value, "");
  assert.equal(state.quadDrafts["p1::u1"], "");
  box = makeEl(""); box.dataset = {unitId: "u1"};
  restoreQuadDraft("u1");
  assert.equal(box.value, "");

  // 请求中切到 p2/u1：只能清 p1 的发送草稿，不能碰 p2 或当前编辑器。
  state.project = "p1";
  state.projectSel = {type: "quad", node: {unit_id: "u1"}};
  state.quadUnitDetail = {ok: true, unit: {unit_id: "u1", phase: "RUNNING",
    control_state: "running", epoch: 1}, interventions: []};
  box.value = "p1 已发送";
  let resolveAct;
  global.act = () => new Promise((resolve) => { resolveAct = resolve; });
  global.loadProjectTree = async () => {};
  const sendingOtherProject = sendQuadInstruction();
  await Promise.resolve(); await Promise.resolve();
  state.project = "p2";
  state.quadDrafts["p2::u1"] = "p2 未发送";
  const p2box = makeEl("p2 当前输入");
  box = p2box;
  resolveAct({ok: true, control_state: "requested", request_id: "r2"});
  await sendingOtherProject;
  assert.equal(state.quadDrafts["p1::u1"], "");
  assert.equal(state.quadDrafts["p2::u1"], "p2 未发送");
  assert.equal(p2box.value, "p2 当前输入");
  console.log("Quad 编辑器替换后的旧节点/旧草稿回归通过");
  console.log("Quad 同 Unit 发送中改稿保留回归通过");
  console.log("Quad 跨项目发送隔离回归通过");
  console.log("Quad 发送后清理回归通过：旧轮询不复活已发送文本");
  console.log("Quad 完整 openQuadUnit 刷新回归通过：异步输入/焦点/光标");
  console.log("Quad 草稿 JS 行为测试通过：文本/选区/焦点/滚动/隔离/清理");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    with tempfile.TemporaryDirectory(prefix="quad-draft-") as td:
        script = Path(td) / "test.js"
        script.write_text(JS + "\n" + funcs + "\n" + test, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or "草稿 JS 行为测试通过" not in proc.stdout:
            print(proc.stdout)
            print(proc.stderr)
            print("未看到完整完成标记：不得把提前退出的 Node 进程判为通过")
            return proc.returncode or 1
        print(proc.stdout.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
