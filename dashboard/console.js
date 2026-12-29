"use strict";
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const focusables = (root) => $$("button:not([disabled]),a[href],input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex='-1'])", root)
  .filter((el) => !el.closest("[inert]") && el.getClientRects().length);
const overlays = [];
function syncOverlayInert() {
  const active = overlays[overlays.length - 1];
  $$("body > div,body > main,body > aside,body > nav").forEach((el) => {
    const scrim = el.id === "nav-scrim" || el.id === "tree-scrim";
    el.inert = active ? !scrim && !overlays.some((item) => item.el === el)
      : ["sheet", "palette", "glossary", "tree-drawer"].includes(el.id)
        && (el.hidden || el.getAttribute("aria-hidden") === "true" || !el.classList.contains("on"));
  });
}
function openOverlay(el, target) {
  if (!el || overlays.some((item) => item.el === el)) return;
  overlays.push({ el, prev: document.activeElement });
  el.inert = false;
  syncOverlayInert();
  requestAnimationFrame(() => (target || focusables(el)[0] || el).focus({ preventScroll: true }));
}
function closeOverlay(el) {
  const index = overlays.findIndex((item) => item.el === el);
  if (index < 0) return;
  const [entry] = overlays.splice(index, 1);
  const key = entry.prev && (entry.prev.dataset && (entry.prev.dataset.node || entry.prev.dataset.edge || entry.prev.dataset.qOpen)
    || entry.prev.id || entry.prev.getAttribute("onclick"));
  if (el.id === "tree-drawer") el.setAttribute("aria-hidden", "true");
  el.inert = true;
  syncOverlayInert();
  if (entry.prev && entry.prev.isConnected) entry.prev.focus({ preventScroll: true });
  else if (key) {
    const next = $$("[data-node]").find((item) => item.dataset.node === key)
      || $$("[data-edge]").find((item) => item.dataset.edge === key)
      || $$("[data-q-open]").find((item) => item.dataset.qOpen === key)
      || document.getElementById(key);
    if (next) next.focus({ preventScroll: true });
  }
}
document.addEventListener("keydown", (e) => {
  if (e.key === "Tab" && NAV_MOBILE && NAV_MOBILE.matches && $("#nav").classList.contains("open")) {
    const items = focusables($("#nav"));
    if (!items.length) { e.preventDefault(); return; }
    const first = items[0], last = items[items.length - 1], active = document.activeElement;
    if (!$("#nav").contains(active) || (!e.shiftKey && active === last) || (e.shiftKey && active === first)) {
      e.preventDefault();
      (e.shiftKey ? last : first).focus();
    }
    return;
  }
  if (e.key !== "Tab" || !overlays.length) return;
  const box = overlays[overlays.length - 1].el;
  const items = focusables(box);
  if (!items.length) { e.preventDefault(); return; }
  const first = items[0], last = items[items.length - 1], active = document.activeElement;
  if (!box.contains(active) || (!e.shiftKey && active === last) || (e.shiftKey && active === first)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
  }
}, true);
function replaceHTML(el, html) {
  if (!el) return;
  const active = document.activeElement;
  let restore = null;
  if (el.contains(active)) {
    const key = active.id || active.getAttribute("onclick") || active.getAttribute("data-node")
      || active.getAttribute("data-edge") || active.getAttribute("data-topic")
      || active.getAttribute("data-unit") || active.getAttribute("data-q-open");
    const index = focusables(el).indexOf(active);
    restore = () => {
      const items = focusables(el);
      const next = (key && items.find((item) => (item.id || item.getAttribute("onclick")
        || item.getAttribute("data-node") || item.getAttribute("data-edge") || item.getAttribute("data-topic")
        || item.getAttribute("data-unit") || item.getAttribute("data-q-open")) === key)) || items[index];
      if (next) next.focus({ preventScroll: true });
    };
  }
  el.innerHTML = html;
  if (restore) requestAnimationFrame(restore);
}
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const jsArg = (s) => esc(String(s == null ? "" : s).replace(/\\/g, "\\\\")
  .replace(/'/g, "\\'").replace(/\r/g, "\\r").replace(/\n/g, "\\n")
  .replace(/\u2028/g, "\\u2028").replace(/\u2029/g, "\\u2029").replace(/</g, "\\x3c"));
const sigHash = (value) => {
  const text = typeof value === "string" ? value : JSON.stringify(value);
  let hash = 2166136261;
  for (let i = 0; i < text.length; i++) hash = Math.imul(hash ^ text.charCodeAt(i), 16777619);
  return (hash >>> 0).toString(36);
};
const short = (s, n) => { s = String(s || ""); return s.length > n ? s.slice(0, n) + "…" : s; };
const when = (s) => String(s || "").replace(/^\d{4}-/, "");

// ── 视觉层助手：只决定「怎么画」，不改任何数据契约 ─────────
const REDUCED = !!(window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches);
const GLYPH = {
  check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
  alert: '<path d="M12 6.5v7"/><path d="M12 17.5h.01"/>',
  stop: '<rect x="7" y="7" width="10" height="10" rx="1.6"/>',
  back: '<path d="m15 5-7 7 7 7"/>',
  engine: '<path d="M13 3 5 14h6l-1 7 8-11h-6l1-7Z"/>',
  device: '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9.5 2.5v3M14.5 2.5v3M9.5 18.5v3M14.5 18.5v3M2.5 9.5h3M2.5 14.5h3M18.5 9.5h3M18.5 14.5h3"/>',
  eval: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4.5"/><path d="M12 12h.01"/>',
  autonomy: '<circle cx="12" cy="12" r="8.5"/><path d="m15.5 8.5-2 5-5 2 2-5 5-2Z"/>',
  human: '<path d="M6 16v-5a6 6 0 1 1 12 0v5l1.5 2h-15L6 16Z"/><path d="M10 20.5a2 2 0 0 0 4 0"/>',
  agents: '<circle cx="9" cy="8.5" r="3.2"/><path d="M3.5 19.5a5.5 5.5 0 0 1 11 0"/><path d="M15.5 5.6a3.2 3.2 0 0 1 0 5.8M20.5 19.5a5.5 5.5 0 0 0-3.6-5.2"/>',
  external: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>'
};
function svgI(n, w) {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${w || 2.2}" stroke-linecap="round" stroke-linejoin="round">${GLYPH[n] || ""}</svg>`;
}

const CHEV = '<svg class="chev" viewBox="0 0 7 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m1 1 5 5-5 5"/></svg>';
const fmtK = (n) => n == null || !Number.isFinite(Number(n)) ? "–" : (n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "K" : String(Number(n)));
const fmtMB = (mb) => mb == null || !Number.isFinite(Number(mb)) ? "–" : (mb >= 1024 ? (mb / 1024).toFixed(1) + " GB" : Number(mb) + " MB");
const fmtBytes = (b) => b == null || !Number.isFinite(Number(b)) ? "–" : (b >= 1048576 ? (b / 1048576).toFixed(1) + " MB" : b >= 1024 ? (b / 1024).toFixed(1) + " KB" : Number(b) + " B");
const pctOf = (a, b) => b ? Math.round(a * 100 / b) : null;

// 环形仪表：颜色按阈值取状态色，不是装饰色
function gauge(frac, value, unit, label, tone) {
  const R = 36, C = 2 * Math.PI * R, f = Math.max(0, Math.min(1, frac || 0));
  const col = { bad: "var(--bad)", warn: "var(--warn)", ok: "var(--ok)" }[tone] || "var(--accent)";
  return `<div class="gauge"><div class="gring"><svg viewBox="0 0 88 88">
    <circle class="ring-bg" cx="44" cy="44" r="${R}"/>
    <circle class="ring-fg" cx="44" cy="44" r="${R}" style="stroke:${col};--C:${C.toFixed(1)};stroke-dasharray:${C.toFixed(1)};stroke-dashoffset:${(C * (1 - f)).toFixed(1)}"/></svg>
    <div class="gc"><span class="gv">${esc(value)}</span><span class="gu">${esc(unit)}</span></div></div>
    <span class="gl">${esc(label)}</span></div>`;
}
function deviceGauges(h, dev) {
  const total = dev.mem_total_mb || 0, avail = h.mem_avail_mb;
  const used = total && avail != null ? (total - avail) / total : null;
  const cores = dev.cores || 4, temp = h.temp_c, load = h.load1;
  const lf = load == null ? null : load / cores;
  const tone = (f, w, b) => f == null ? "" : f >= b ? "bad" : f >= w ? "warn" : "ok";
  return `<div class="rings">
    ${gauge(used, used == null ? "–" : Math.round(used * 100), "%", tr("内存占用", "Memory"), tone(used, .7, .88))}
    ${gauge(temp == null ? 0 : temp / 85, temp == null ? "–" : temp, "°C", tr("温度", "Temp"), tone(temp == null ? null : temp / 85, .7, .88))}
    ${gauge(lf, load == null ? "–" : load, "load1", tr(`负载 · ${cores} 核`, `Load · ${cores} cores`), tone(lf, .7, .9))}</div>`;
}

// 数字滚动：读数变了才动，只有整数才滚（文本/小数直接换）
function setStat(id, val) {
  const el = document.getElementById(id);
  if (!el) return;
  const s = String(val);
  if (el.dataset.v === s) return;
  const from = Number(el.dataset.v), to = Number(s);
  el.dataset.v = s;
  if (REDUCED || !s.trim() || !Number.isInteger(to)) { el.textContent = s; return; }
  const a = Number.isInteger(from) ? from : 0, t0 = performance.now(), dur = 900;
  const step = (t) => {
    if (el.dataset.v !== s) return;
    const k = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - k, 3);
    el.textContent = String(Math.round(a + (to - a) * e));
    if (k < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
function progBar(ok, total) {
  const p = total ? Math.round(ok * 100 / total) : 0;
  return `<span class="prog" title="${esc(ok)}/${esc(total)} 部分已成功"><span class="bar"><i class="${total && ok === total ? "done" : ""}" style="width:${p}%"></i></span><span class="pt">${esc(ok)}/${esc(total)}</span></span>`;
}
function mini(label, value) { return `<div class="mini"><div class="ml">${esc(label)}</div><div class="mn">${value}</div></div>`; }

// 阶段步进条：主流程 10 步；暂停/失败/遗留不在主线上，单独一行说明
const ROUND_CN = { discovery: "探索", discovering: "探索", plan: "规划", planning: "规划", execute: "执行",
  running: "执行", assembly: "汇总", assembling: "汇总", final: "终审", final_review: "终审", merging: "合并" };
function phaseStepper(phase) {
  const idx = PHASES.indexOf(phase), closed = phase === "closed";
  const steps = PHASES.map((p, i) => {
    const st = closed || i < idx ? "done" : i === idx ? "cur" : "";
    return `<div class="st ${st}"><span class="sd">${st === "done" ? svgI("check", 3) : ""}</span><span class="sl">${esc(PHASE_CN[p])}</span></div>`;
  }).join("");
  return `<div class="stepper${closed ? " closed" : ""}">${steps}</div>` +
    (idx < 0 ? `<div class="note">${phase === "quarantined"
      ? "已隔离：保留失败史与产物，不占队列；人工明确重试才会回到流程。"
      : `当前处于「${esc(PHASE_CN[phase] || phase)}」，不在主流程上。`}</div>` : "");
}

function segSync(seg) {
  if (!seg || !seg.offsetParent) return;
  seg.querySelectorAll("button").forEach((b) =>
    b.setAttribute("aria-pressed", b.classList.contains("on") ? "true" : "false"));
  const on = seg.querySelector("button.on");
  if (!on) { seg.classList.remove("ready"); return; }
  seg.style.setProperty("--x", on.offsetLeft + "px");
  seg.style.setProperty("--w", on.offsetWidth + "px");
  if (!seg.classList.contains("ready")) requestAnimationFrame(() => seg.classList.add("ready"));
}
const syncSegs = () => $$(".seg").forEach(segSync);

// 浏览器原生 prompt/confirm 换成同一套视觉的弹层，返回 Promise
function sheet(o) {
  return new Promise((resolve) => {
    const box = $("#sheet"), inp = $("#sh-input"), ok = $("#sh-ok"), no = $("#sh-cancel");
    $("#sh-title").textContent = o.title;
    $("#sh-desc").textContent = o.desc || "";
    inp.style.display = o.input ? "" : "none";
    $("#sh-hint").style.display = o.input ? "" : "none";
    inp.value = "";
    inp.placeholder = o.placeholder || "";
    ok.textContent = o.ok || "确定";
    ok.className = "btn " + (o.danger ? "danger solid" : "primary");
    box.hidden = false;
    openOverlay(box, o.input ? inp : ok);
    const done = (v) => {
      closeOverlay(box);
      box.hidden = true;
      document.removeEventListener("keydown", key, true);
      ok.onclick = no.onclick = box.onclick = null;
      resolve(v);
    };
    const submit = () => {
      if (!o.input) return done(true);
      const v = inp.value.trim();
      if (v) done(v); else inp.focus();
    };
    const key = (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(null); }
      else if (e.key === "Enter" && (!o.input || e.ctrlKey || e.metaKey)) { e.preventDefault(); submit(); }
    };
    document.addEventListener("keydown", key, true);
    ok.onclick = submit;
    no.onclick = () => done(null);
    box.onclick = (e) => { if (e.target === box) done(null); };
  });
}

// 外观：自动 / 浅色 / 深色。自动跟随系统；切换时整页淡入淡出
const MQ_LIGHT = window.matchMedia ? matchMedia("(prefers-color-scheme: light)") : null;
function applyTheme(pref, animate) {
  const set = () => {
    const root = document.documentElement;
    root.dataset.pref = pref;
    root.dataset.theme = pref === "auto" ? (MQ_LIGHT && MQ_LIGHT.matches ? "light" : "dark") : pref;
    $$("#theme-seg button").forEach((b) => b.classList.toggle("on", b.dataset.theme === pref));
    const m = document.querySelector('meta[name="theme-color"]');
    if (m) m.content = root.dataset.theme === "light" ? "#f2ede2" : "#141310";
    segSync($("#theme-seg"));
  };
  try { localStorage.setItem("as-theme", pref); } catch (e) { /* 隐私模式写不进：只对本次生效 */ }
  if (animate && !REDUCED && document.startViewTransition) document.startViewTransition(set);
  else set();
}

const PHASES = ["received","tagged","discovering","planning","dispatched","running",
  "assembling","merging","final_review","closed"];
const QUAD_PHASES = ["INIT","MICRO_PLANNING","EXPLORING","EXECUTING","AGGREGATING",
  "MACRO_PLANNING","WAITING_CHILDREN","COMPLETED","FAILED"];
const PHASE_CN = {received:"收到",tagged:"已标记",discovering:"探索",planning:"规划",
  dispatched:"已派发",running:"执行",assembling:"汇总",merging:"合并",
  final_review:"终审",closed:"结束",paused:"暂停",failed:"失败",legacy:"v2 遗留",
  quarantined:"隔离", executing:"推进中", planned:"已计划", landed:"已落地",
  released:"已发布", active:"进行中", pending:"等待", blocked:"阻塞",
  stalled:"停滞", cancelled:"取消",
  // B2 容器相位（unit_runner round2 消费；备而不发=现在零变化）
  skeleton_planning:"骨架规划", expanding:"递归展开",
  research_dispatching:"探索派发", interface_refining:"接口精炼",
  execution_dispatching:"执行派发", merged_verify:"合并复验",
  tail_planning:"收尾规划",
  INIT:"初始化", MICRO_PLANNING:"微规划", EXPLORING:"探索", EXECUTING:"执行",
  AGGREGATING:"汇总", MACRO_PLANNING:"宏规划", WAITING_CHILDREN:"等待子单元",
  COMPLETED:"完成", FAILED:"失败"};
const PHASE_EN = {received:"Received",tagged:"Tagged",discovering:"Discovery",planning:"Planning",
  dispatched:"Dispatched",running:"Execution",assembling:"Assembly",merging:"Merge",
  final_review:"Final review",closed:"Closed",paused:"Paused",failed:"Failed",legacy:"v2 legacy",
  quarantined:"Quarantined", executing:"Running", planned:"Planned", landed:"Landed",
  released:"Released", active:"Active", pending:"Pending", blocked:"Blocked",
  stalled:"Stalled", cancelled:"Cancelled",
  skeleton_planning:"Skeleton planning", expanding:"Expanding",
  research_dispatching:"Research dispatch", interface_refining:"Interface refining",
  execution_dispatching:"Execution dispatch", merged_verify:"Merged verify",
  tail_planning:"Tail planning",
  INIT:"Init", MICRO_PLANNING:"Micro planning", EXPLORING:"Exploring",
  EXECUTING:"Executing", AGGREGATING:"Aggregating",
  MACRO_PLANNING:"Macro planning", WAITING_CHILDREN:"Waiting children",
  COMPLETED:"Completed", FAILED:"Failed"};
const WS_EN = {succeeded:"Succeeded", running:"Running", verifying:"Verifying",
  reviewing:"Reviewing", revising:"Reworking", pending:"Pending",
  blocked:"Blocked", stalled:"Stalled", cancelled:"Cancelled",
  // B2 单元角色相位：explorer 两阶段派发的在飞态
  exploring:"Exploring", explorer_check:"Awaiting check"};

const state = { tab: "overview", topics: [], current: "", detail: null,
  overview: null, settings: null, arch: null, events: [], evsrc: "",
  overviewAt: 0, pulseAt: 0, topicsSig: "", projectListSig: "", projectRailSig: "", projectTreeSig: "", quadTreeSig: "", eventsSig: "", drawerEventsSig: "",
  topicsLoaded: false, topicError: "", eventsLoaded: false, eventError: "",
  topo: null, runtime: null, logicTopic: "", logicDetail: null, logicGraph: null,
  project: "", projectTree: null, projectDetail: null, projectSel: null,
  quadTree: null, quadUnitDetail: null, quadUnitReq: 0, quadSelected: "", quadActionNotice: "",
  quadDrafts: {}, quadUI: {},
  projectFilter: "all", projectReq: 0, sessionCache: {}, treeTab: "sessions",
  chatCache: {}, chatSeq: {}, chatOffset: {}, chatMode: "steer", chatLoad: 0, chatAnimate: false, chatSig: "",
  chatCacheAt: {}, chatCacheWeight: {},
  pendingNode: "", pendingEdge: "", pendingTreeTab: "",
  projectQuery: "", treeZoom: "fit", treeScale: 1, treeW: 0, treeH: 0,
  treeAnimate: true, scrolledProject: "", treeCollapsed: {}, chatFocus: "",
  deliveryData: null, deliveryFor: "", deliveryReq: 0,
  bbData: null, bbFor: "", bbAt: 0,
  dlvList: null, dlvRoot: "", dlvQuery: "", dlvSel: "", dlvTab: "readme",
  dlvDetail: null, dlvListReq: 0, dlvDetailReq: 0, dlvListLoaded: false, dlvError: "",
  eventsAt: 0,
  diag: null, diagAt: 0, diagFilter: "all", diagArea: "",
  diagTopic: "", diagTrace: null, diagTraceAt: 0, diagSrc: "all",
  swarm: null, swarmAt: 0, swarmTopic: "",
  agents: null, agentsAt: 0,
  outbox: null, outboxAt: 0, outboxBucket: "all", outboxLoading: false,
  topicFilter: "", lang: "zh" };
// 主题表排序持久化：用户的阅读习惯跨会话保留（坏值回落默认序）。
try { state.topicSort = JSON.parse(localStorage.getItem("agentstack.topicsort") || "") || { k: "", dir: 1 }; }
catch (e) { state.topicSort = { k: "", dir: 1 }; }
if (!state.topicSort || typeof state.topicSort !== "object") state.topicSort = { k: "", dir: 1 };
// 存储被手改/旧版本写坏时归一，不让非法排序键进入比较器。
state.topicSort = {
  k: ["updated", "progress"].includes(state.topicSort.k) ? state.topicSort.k : "",
  dir: Number(state.topicSort.dir) === -1 ? -1 : 1,
};

// ── 语言开关：中文 / English ─────────────────────────────
// 选中文时页面照常输出中文；选英文时由 I18N 在渲染后翻译文本节点与可见属性。
// 用户数据（topic 名、目标原文、消息正文）不经过任何词表替换，避免误译。
try { state.lang = localStorage.getItem("agentstack.lang") === "en" ? "en" : "zh"; } catch (e) { /* 隐私模式：只对本次生效 */ }
const tr = (zh, en) => state.lang === "en" ? en : zh;
const phaseLabel = (p) => tr(PHASE_CN[p] || p, PHASE_EN[p] || PHASE_CN[p] || p);
const statusLabel = (s) => tr(PHASE_CN[s] || WS_CN[s] || s, PHASE_EN[s] || WS_EN[s] || WS_CN[s] || s);
// 服务端 agent 标题里的阶段后缀（checker · 规划）属于界面标签，不是用户数据。
const trTitle = (t) => {
  const s = String(t == null ? "" : t);
  if (state.lang !== "en") return s;
  return s.replace(/^checker · 规划$/, "checker · planning")
    .replace(/^checker · 汇总$/, "checker · assembly")
    .replace(/^checker · 终审$/, "checker · final review")
    .replace(/^checker · 发现$/, "checker · discovery");
};
// 边的语义标签（派发/汇总/返工/打回…）是界面词，不是用户数据。
const trEdgeLabel = (l) => {
  const s = String(l == null ? "" : l);
  if (state.lang !== "en" || !s) return s;
  const map = { "受理": "intake", "派发": "dispatch", "汇总": "assembly",
    "返工": "rework", "打回": "send back", "通过": "pass", "提议": "proposal",
    "立项": "initiate", "依赖": "dependency", "流程": "flow", "终审": "final review", "已处理": "resolved", "挂起 7 天": "snooze 7d" };
  return map[s] || s;
};
const trSub = (t) => {
  let s = String(t == null ? "" : t);
  if (state.lang !== "en" || !s) return s;
  return s.replace(/薄调用/g, "thin call")
    .replace(/会话槽已轮转/g, "session slot rotated")
    .replace(/终审已落库/g, "final review recorded")
    .replace(/v2 遗留/g, "v2 legacy")
    .replace(/成功/g, "succeeded").replace(/失败/g, "failed")
    .replace(/审查已通过/g, "review passed")
    .replace(/已取消/g, "cancelled").replace(/取消/g, "cancelled")
    .replace(/等待/g, "pending")
    .replace(/规划/g, "planning").replace(/汇总/g, "assembly")
    .replace(/终审/g, "final review")
    .replace(/(\d+)\s*轮/g, "$1 rounds")
    .replace(/(\d+)\s*次/g, "$1×");
};
// TAB_CN 同时是 setTab 的闸（不在这里的 tab 切不进去）、深链 #tab= 的白名单、
// 顶栏标题的文案源。顺序与侧栏一致：观察 → 理解 → 操作。
const TAB_CN = { overview: "总览", topology: "项目", deliverables: "交付物",
  outbox: "回执", topics: "全部主题", events: "事件", diagnostics: "诊断",
  agents: "执行者", swarm: "Swarm 面", logic: "运行逻辑", sysgraph: "运行时架构",
  architecture: "代码分层", settings: "设置" };
const TAB_EN = { overview: "Overview", topology: "Projects",
  deliverables: "Deliverables", outbox: "Receipts", topics: "Themes", events: "Events",
  diagnostics: "Diagnostics", agents: "Agents", swarm: "Swarm",
  logic: "Runtime logic", sysgraph: "Runtime map", architecture: "Codebase",
  settings: "Settings" };

function toast(msg, kind) {
  const d = document.createElement("div");
  const i = document.createElement("i");
  const t = document.createElement("span");
  d.className = kind || "";
  i.textContent = kind === "ok" ? "✓" : kind === "bad" ? "!" : "i";
  t.textContent = msg;
  d.append(i, t);
  $("#toast").appendChild(d);
  setTimeout(() => { d.classList.add("out"); setTimeout(() => d.remove(), 320); }, 4200);
}

const GET_INFLIGHT = new Map();
const HTTP_CACHE = new Map();
function httpCacheGet(path) {
  const hit = HTTP_CACHE.get(path);
  if (hit) { HTTP_CACHE.delete(path); HTTP_CACHE.set(path, hit); }
  return hit;
}
function httpCachePut(path, data, etag, weight) {
  HTTP_CACHE.delete(path);
  HTTP_CACHE.set(path, { data, etag, weight });
  let total = Array.from(HTTP_CACHE.values()).reduce((n, item) => n + item.weight, 0);
  while (HTTP_CACHE.size > 24 || total > 4000000) {
    const oldest = HTTP_CACHE.keys().next().value;
    if (oldest === undefined) break;
    total -= HTTP_CACHE.get(oldest).weight;
    HTTP_CACHE.delete(oldest);
  }
}
async function api(path, body) {
  if (body === undefined && GET_INFLIGHT.has(path)) return GET_INFLIGHT.get(path);
  const run = (async () => {
    const cached = body === undefined ? httpCacheGet(path) : null;
    const opt = body === undefined ? {
      headers: cached && cached.etag ? { "If-None-Match": cached.etag } : {}
    } : {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    };
    const controller = body === undefined ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), 20000) : null;
    try {
      const r = await fetch(path, { ...opt, cache: "no-store", signal: controller && controller.signal });
      if (r.status === 304 && cached) return cached.data;
      const t = await r.text();
      let d;
      try { d = JSON.parse(t); } catch (e) { d = { ok: false, why: t.slice(0, 200) || `HTTP ${r.status}` }; }
      if (!r.ok && d && d.why === undefined) d.why = "HTTP " + r.status;
      const etag = r.headers.get("ETag");
      if (r.ok && d && d.ok !== false && etag) httpCachePut(path, d, etag, t.length);
      if (r.status === 401) HTTP_CACHE.delete(path);
      return d;
    } catch (e) {
      return { ok: false, why: controller && controller.signal.aborted
        ? tr("请求超时；显示上次成功快照", "Request timed out; showing the last successful snapshot")
        : body === undefined
          ? tr("网络请求失败：", "Network request failed: ") + (e.message || "未知错误")
          : tr("网络请求失败；写操作可能已受理，请刷新核对。", "Network request failed; the write may have been accepted. Refresh to verify.") };
    } finally {
      if (timer) clearTimeout(timer);
    }
  })();
  if (body === undefined) {
    GET_INFLIGHT.set(path, run);
    try { return await run; } finally { GET_INFLIGHT.delete(path); }
  }
  return run;
}

async function act(payload) {
  const d = await api("/api/console/action", payload);
  toast(d.ok ? ("完成：" + (d.topic || d.phase || d.id || "已提交")) : ("失败：" + (d.why || "未知")),
        d.ok ? "ok" : "bad");
  refreshAll(true);
  return d;
}

// ── 总览 ───────────────────────────────────────────────────
function phasePill(p) {
  return `<span class="phase ph-${esc(p)}">${esc(phaseLabel(p))}</span>`;
}
function originPill(t) {
  const cls = "p" + (t.priority == null ? 3 : t.priority);
  return `<span class="pill ${esc(cls)}">${esc(t.origin || "?")}</span>`;
}
const SVC_CN = { active: "运行中", inactive: "未运行", failed: "失败", activating: "启动中", deactivating: "停止中" };
function svcRows(items) {
  if (!items || !items.length) return `<div class="empty">读不到 systemd 服务列表</div>`;
  return items.map((s) => {
    const cls = s.active === "active" ? "active" : (s.active === "failed" ? "failed" : "inactive");
    return `<div class="svc"><span class="sdot ${cls}"></span>
      <div class="sx"><div class="u">${esc(s.unit.replace(".service", ""))}</div><div class="d" title="${esc(s.desc)}">${esc(s.desc)}</div></div>
      <span class="st ${cls}">${esc(SVC_CN[s.active] || s.active)}</span></div>`;
  }).join("");
}

// 一句话说清系统此刻怎么样：标题给结论，副标题给事实。
// 2026-11-18 诚实化：healthy 必须带着"查过什么"——阻塞/暂停/隔离都摊开，
// 健康是一个有出处的判断，不是口头禅。严重度分层：急停/服务挂 > 阻塞
// 工作流 > 待你处理 > 正常。
function renderHero(x) {
  const now = new Date();
  const d = `${now.getFullYear()}.${String(now.getMonth() + 1).padStart(2, "0")}.${String(now.getDate()).padStart(2, "0")}`;
  $("#hero-eyebrow").textContent = `01 · Overview / ${d} · 星期${"日一二三四五六"[now.getDay()]}`;
  let tone = "ok", icon = "check", title = tr("一切运行正常", "Everything is healthy");
  const dg = x.dg || {}, dc = dg.counts || {};
  const dgErr = dc.error == null ? 0 : dc.error;
  const dgWarn = dc.warn == null ? 0 : dc.warn;
  const dgUnk = dc.unknown == null ? 0 : dc.unknown;
  const failedN = x.failed == null ? 0 : x.failed.length;
  // 诚实化（c386a8c 残留）：诊断拉取失败 / 本机服务管理不可用时，"未知"不能
  // 被默认绿色盖住——局部单元格写「未知」而首屏写「一切正常」是自相矛盾。
  const dgUnknown = x.dg == null;
  const svcUnknown = x.servicesUnknown === true;
  if (x.eng.halted) { tone = "bad"; icon = "stop"; title = tr("推进器已急停", "Engine halted"); }
  else if (failedN) { tone = "bad"; icon = "alert"; title = tr(`有 ${failedN} 个服务异常`, `${failedN} services failed`); }
  else if (dgErr || dg.verdict === "error") { tone = "bad"; icon = "alert"; title = tr(`诊断发现 ${dgErr || "?"} 项错误`, `${dgErr || "?"} diagnostic errors`); }
  else if (x.blockedWs) { tone = "warn"; icon = "alert"; title = tr(`有 ${x.blockedWs} 条工作流阻塞`, `${x.blockedWs} workflows blocked`); }
  else if (svcUnknown) { tone = "warn"; icon = "alert"; title = tr("服务状态未知（本机服务管理不可用）", "Service status unknown (service manager unavailable)"); }
  else if (dgUnknown) { tone = "warn"; icon = "alert"; title = tr("诊断状态未知（诊断接口拉取失败）", "Diagnostics unavailable"); }
  else if (x.nh == null) { tone = "warn"; icon = "alert"; title = tr("待人工状态读取失败", "Human-action status unavailable"); }
  else if (x.nh) { tone = "warn"; icon = "alert"; title = tr(`系统运转中，有 ${x.nh} 件事等你决定`, `${x.nh} items need you`); }
  else if (dg.verdict === "warn" || dgWarn || dgUnk) {
    tone = "warn"; icon = "alert";
    title = tr(`诊断提示 ${dgWarn} 项警告、${dgUnk} 项未知`, `Diagnostics: ${dgWarn} warnings, ${dgUnk} unknown`);
  }
  const calls = x.tk.calls == null ? tr("今日模型调用次数读不到", "Model call count unavailable today")
    : tr(`今日调用模型 ${x.tk.calls} 次${x.tk.fail ? `（失败 ${x.tk.fail} 次）` : ""}`,
      `${x.tk.calls} model calls today${x.tk.fail ? ` (${x.tk.fail} failed)` : ""}`);
  // 证据链（在跑/阻塞/暂停/隔离/待处理）——副标题摊开判定依据。
  const bp = x.byPhase || {};
  const facts = [
    x.eng.halted ? tr("推进器停止", "engine stopped")
      : x.open != null ? tr(`${x.open} 在跑`, `${x.open} in motion`) : "",
    x.blockedWs ? tr(`阻塞 ${x.blockedWs}`, `blocked ${x.blockedWs}`)
      : tr("无阻塞", "no blocks"),
    bp.paused ? tr(`暂停 ${bp.paused}`, `paused ${bp.paused}`) : "",
    bp.quarantined ? tr(`隔离 ${bp.quarantined}`, `quarantined ${bp.quarantined}`) : "",
    x.nh == null ? tr("待处理读不到", "human actions unknown") : tr(`待处理 ${x.nh}`, `todo ${x.nh}`),
    dg && dg.verdict ? tr(`诊断 ${dg.verdict}（警告 ${dgWarn} · 未知 ${dgUnk} · 错误 ${dgErr}）`,
      `diagnostics ${dg.verdict} (${dgWarn} warn · ${dgUnk} unknown · ${dgErr} error)`) : "",
  ].filter(Boolean).join(" · ");
  const sub = x.eng.halted ? tr("推进器不再推进任何主题，解除急停后才会继续。", "The engine will not advance any theme until the kill switch is cleared.")
    : `${facts}${tr("；", "; ")}${calls}${x.temp != null ? tr(`；设备 ${x.temp}°C`, `; device ${x.temp}°C`) : ""}${tr("。", ".")}`;
  const ico = $("#hero-ico");
  if (ico.dataset.k !== tone + icon) { ico.dataset.k = tone + icon; ico.className = "hs-ico " + tone; ico.innerHTML = svgI(icon, 2.6); }
  $("#hero-title").textContent = title;
  $("#hero-sub").textContent = sub;
  const act = $("#hero-act"), want = x.nh > 0 && !x.eng.halted ? "nh" : "";
  if (act.dataset.k !== want) {
    act.dataset.k = want;
    act.innerHTML = want ? `<button class="btn primary" onclick="document.getElementById('ov-human').scrollIntoView({behavior:'smooth',block:'center'})">查看待办</button>` : "";
  }
}

function renderOverview(o, dg = null) {
  state.overview = o;
  const h = o.health || {}, dev = o.device || {};
  const eng = o.engine || {}, lease = eng.lease || {};
  const auto = o.autonomy || {}, ast = auto.state || {}, landed = auto.landed || {};
  const inflight = o.inflight || [];
  const open = inflight.length;
  const ws = inflight.reduce((a, x) => a + (x.workstreams ? x.workstreams.total : 0), 0);
  const human = inflight.filter((x) => x.priority === 0).length;
  const tk = o.tokens || {};
  const nh = o.needs_human || {}, nhItems = nh.items || [];
  const nhUnknown = nh.count == null || !!nh.unreadable;
  const sh = o.selfheal || { healed: [], watching: [], failed_streak: 0 };
  const failedRaw = h.failed_units;
  // null = 问不到 systemd，不是「没有失败单元」；空列表才是真的没有。
  const failed = failedRaw == null ? null : (failedRaw || []);
  // 磁盘口径：device 同时给了总量与可用（_device）；只有 health 的 MB 时退回单值。
  const diskFree = dev.disk_free_gb != null ? Number(dev.disk_free_gb)
    : (h.disk_free_mb != null ? Number(h.disk_free_mb) / 1024 : null);
  const diskTotal = dev.disk_total_gb != null ? Number(dev.disk_total_gb) : null;
  const diskPct = (diskFree != null && diskTotal) ? Math.round((diskTotal - diskFree) / diskTotal * 100) : null;
  const diskTxt = diskFree == null ? "–"
    : diskTotal ? tr(`可用 ${diskFree.toFixed(1)} / ${diskTotal.toFixed(1)} GB · 已用 ${diskPct}%`,
      `free ${diskFree.toFixed(1)} / ${diskTotal.toFixed(1)} GB · ${diskPct}% used`)
      : `${diskFree.toFixed(1)} GB`;

  setStat("s-open", open);
  setStat("s-ws", ws);
  setStat("s-human", human);
  setStat("s-calls", tk.calls == null ? "?" : tk.calls);
  const sf = $("#s-fail");
  if (sf) {
    sf.textContent = tk.fail == null ? "失败次数读不到" : (tk.fail ? `其中失败 ${tk.fail} 次` : "全部成功");
    sf.className = "kc" + (tk.fail ? " warn" : "");
  }
  // 调用趋势生命带：近 60 分钟逐分钟 ok/fail 双色条（后端 _call_series
  // 早就产出、前端一直没消费——2026-11-12 备忘留的素材）。口径与
  // usage.today() 一致（排除 probe/local）。读不到账本 = 整带隐藏，
  // 不画全零——全零会被读成"这一小时一次都没调用"，那是相反的结论；
  // 真零（ok=true 但桶全空）画空带 + "0 次"，两者必须分得开。
  // 最后一桶是当下这一分钟（没走完，偏短正常），不许据此判"停了"。
  const bandWrap = $("#s-band-wrap"), bandSvg = $("#s-band");
  if (bandWrap && bandSvg) {
    const sr = o.series || {};
    if (sr.ok && Array.isArray(sr.buckets) && sr.buckets.length) {
      const W = 100, H = 26, n = sr.buckets.length;
      const peak = Math.max(1, sr.peak || 0);
      const nowMs = Date.now();
      const fmtHM = (ms) => { const d = new Date(ms);
        return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0"); };
      const fmtTok = (v) => v >= 1e6 ? (v / 1e6).toFixed(1) + "M"
        : v >= 1e3 ? (v / 1e3).toFixed(1) + "k" : String(v);
      let rects = "";
      for (let i = 0; i < n; i++) {
        const bk = sr.buckets[i] || {};
        const okN = bk.ok || 0, failN = bk.fail || 0, tokN = bk.tokens || 0;
        if (!okN && !failN) continue;
        const hm = fmtHM(nowMs - (n - 1 - i) * 60000);
        const tip = `${hm} · ${okN + failN} ${tr("次", "calls")}`
          + (failN ? tr(`（败 ${failN}）`, ` (${failN} failed)`) : "")
          + (tokN ? ` · ${fmtTok(tokN)} tokens` : "");
        const x = (i * W / n).toFixed(2);
        const w = Math.max(0.6, W / n - 0.9).toFixed(2);
        let y = H;
        if (failN) {
          const hF = Math.max(2, failN * H / peak);
          y -= hF;
          rects += `<rect x="${x}" y="${y.toFixed(2)}" width="${w}" height="${hF.toFixed(2)}" fill="var(--bad)" fill-opacity=".8"><title>${tip}</title></rect>`;
        }
        if (okN) {
          const hO = Math.max(2, okN * H / peak);
          y -= hO;
          rects += `<rect x="${x}" y="${y.toFixed(2)}" width="${w}" height="${hO.toFixed(2)}" fill="var(--accent)" fill-opacity=".75"><title>${tip}</title></rect>`;
        }
      }
      bandSvg.setAttribute("viewBox", `0 0 ${W} ${H}`);
      bandSvg.innerHTML = rects;
      bandWrap.hidden = false;
      const age = sr.last_age_s == null ? ""
        : sr.last_age_s < 90 ? tr(" · 刚刚", " · just now")
          : tr(` · ${Math.round(sr.last_age_s / 60)}m 前`,
            ` · ${Math.round(sr.last_age_s / 60)}m ago`);
      const tt = Number(sr.tokens_total || 0), unk = Number(sr.tokens_rows_unknown || 0);
      const tokCap = (unk > 0 && tt === 0)
        ? tr(" · tokens 未记录", " · tokens not recorded")
        : (tt > 0 ? ` · ${unk > 0 ? "≥" : ""}${fmtTok(tt)} tokens` : "");
      $("#s-band-cap").textContent =
        tr(`60 分钟 ${sr.total || 0} 次${sr.fail ? ` · 败 ${sr.fail}` : ""}${tokCap}${age}`,
          `60m · ${sr.total || 0}${sr.fail ? ` · ${sr.fail} failed` : ""}${tokCap}${age}`);
    } else {
      bandWrap.hidden = true;
    }
  }
  $("#last-update").textContent = o.at ? String(o.at).slice(11, 19) : "";
  $("#live").className = "live" + (eng.halted ? " bad" : "");
  $("#live-dot").className = "dot" + (eng.halted ? " off" : "");
  $("#live-text").textContent = eng.halted ? "已急停"
    : (o.services && o.services.available === false) ? tr("状态未知", "Unknown") : "实时";
  // 诚实雷达：在飞项目的阻塞工作流总数 + 全量相位分布（暂停/隔离是
  // 常态但要摊出来），给 hero 的判定带证据。诊断 verdict 是最高优先结论。
  const blockedWs = inflight.reduce((a, x) => a + ((x.workstreams || {}).blocked || 0), 0);
  const byPhase = (o.topics || {}).by_phase || {};
  renderHero({ eng, failed, nh: nh.count, tk, open, ws, temp: h.temp_c,
    blockedWs, byPhase, dg,
    servicesUnknown: !!(o.services && o.services.available === false) });

  const ev = (o.eval || {}).latest;
  const fpr = ev && ev.first_pass_rate != null ? Math.round(ev.first_pass_rate * 100) : null;
  const cards = [
    // 设备卡（2026-11-12 恢复：384edb4 的看板重构把它和 deviceGauges 一起丢了，
    // API 的 health/device 却一直在算——内存压力与磁盘是承重读数）
    `<div class="card s4"><h3>${esc(tr("设备", "Device"))}<span class="r">${esc([dev.platform, dev.machine].filter(Boolean).join(" · ") || tr("本机", "This machine"))} · ${esc(dev.cores || "?")} ${esc(tr("核", "cores"))}</span></h3>
      ${deviceGauges(h, dev)}
      <div class="kv"><span class="k">${esc(tr("可用内存", "Available memory"))}</span><span class="v">${fmtMB(h.mem_avail_mb)}${dev.mem_total_mb ? " / " + fmtMB(dev.mem_total_mb) : ""}</span></div>
      <div class="kv"><span class="k">${esc(tr("磁盘", "Disk"))}</span><span class="v">${esc(diskTxt)}</span></div>
      <div class="kv"><span class="k">${esc(tr("失败单元", "Failed units"))}</span><span class="v ${failed == null ? "warn" : (failed.length ? "bad" : "")}">${failed == null ? esc(tr("未知", "unknown")) : failed.length ? esc(failed.join(tr("、", ", "))) : esc(tr("无", "None"))}</span></div></div>`,

    `<div class="card s4"><h3>交付质量<span class="r">${ev ? esc(ev.day) : "暂无基线"}</span></h3>
      <div class="metric"><span class="mv ${fpr == null ? "" : (fpr >= 50 ? "ok" : "warn")}">${fpr == null ? "–" : fpr}</span><span class="mu">%</span></div>
      <div class="mcap">一次通过率 —— 上游稳定性与流程正确性的合成读数，是系统的北极星指标。</div>
      <div class="minis">
        ${mini("跳过续做·历史", ev && ev.skip_continue_rate != null ? Math.round(ev.skip_continue_rate * 100) + "%" : "–")}
        ${mini("跳过续做·近7天", ev && ev.skip_continue_recent != null ? Math.round(ev.skip_continue_recent * 100) + "%" : "–")}
        ${mini("已闭环", ev ? esc(ev.closed_total) : "–")}
        ${mini("中位耗时", ev && ev.median_hours != null ? esc(ev.median_hours) + " 小时" : "–")}
        ${mini("中位轮数", ev && ev.median_rounds != null ? esc(ev.median_rounds) : "–")}
      </div></div>`,

    `<div class="card s4" id="ov-human"><h3>${esc(tr("待你处理", "Needs you"))}<span class="r ${nhUnknown ? "bad" : nh.count ? "warn" : "ok"}">${nhUnknown ? esc(tr("读不到", "unavailable")) : nh.count ? esc(nh.count) + esc(tr(" 件", " items")) : esc(tr("没有", "none"))}</span> · <a href="/cockpit">${esc(tr("驾驶舱", "Cockpit"))} ›</a></h3>
      ${nhUnknown ? `<div class="note" style="color:var(--bad)">${esc(nh.unreadable || tr("待人工账本状态不可用", "Human-action ledger unavailable"))}</div>` : ""}
      ${nhItems.length ? `<div class="list">${nhItems.slice(0, 4).map((x) => {
        const tag = x.kind === "exhausted-escalation" ? `<span class="pill p1">自动已尽力 · 上升</span> `
          : (x.by === "program-fallback" ? `<span class="pill">程序降级</span> ` : "");
        const prob = String(x.problem || "").replace(/^topic「[^」]*」\s*/, "");
        // 动作只认后端给的 id/actions（与 CLI needs-human 同源）；
        // 旧 sig 直写双轨已删，无 id 就不渲染按钮，不猜处置路径。
        const acts = (Array.isArray(x.actions) && x.id) ? x.actions : [];
        const nhLabels = { resolve: tr("已处理", "Resolve"), snooze: tr("挂起 7 天", "Snooze 7d"), retry: tr("重试恢复", "Retry"), recover: tr("放回流程", "Recover") };
        const nhBtns = acts.length ? `<div style="margin-top:6px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <span class="pill">${esc(x.id)}</span>
          ${acts.map((op) => `<button class="btn${op === "resolve" ? " primary" : ""}" onclick="nhDo('${jsArg(op)}','${jsArg(x.id)}')">${esc(nhLabels[op] || op)}</button>`).join("")}</div>` : "";
        return `<div class="li" title="${esc(x.reason || "")}">
          <div class="lt"><div class="l1">${x.topic ? `<button class="linkish" onclick="openTopic('${jsArg(x.topic)}')">${esc(x.topic)}</button>` : esc(x.topic || "队列级问题")}</div>
            <div class="l2">${tag}${esc(prob)}</div>${x.needs ? `<div class="l3">${esc(x.needs)}</div>` : ""}${x.blocked_by ? `<div class="l3">⏸ ${esc(x.blocked_by)}</div>` : ""}${nhBtns}</div>${x.topic ? CHEV : ""}</div>`;
      }).join("")}</div>` : nhUnknown ? `<div class="empty"><b>待人工状态不可用</b>不能据此判断没有待办</div>` : `<div class="empty"><b>没有需要你的事</b>系统在自己推进</div>`}</div>`,

    // v6.5.4 系统自愈卡：自愈是系统自己的事（全自愈口径），不进待人工卡——
    // 但"系统自己在修什么"应该可读：透明，而不是静默。
    `<div class="card s4"><h3>${esc(tr("系统自愈", "Self-healing"))}<span class="r ${sh.failed_streak ? "warn" : "ok"}">${sh.watching.length ? esc(sh.watching.length) + esc(tr(" 项盯梢中", " watching")) : (sh.failed_streak ? esc(tr("连续失败", "failing")) : esc(tr("正常", "ok")))}</span></h3>
      ${(sh.healed || []).length || (sh.watching || []).length ? `<div class="list">
        ${(sh.watching || []).map((x) => `<div class="li"><div class="lt"><div class="l1">⏳ ${esc(x.pkg)} → ${esc(x.want || "?")}</div><div class="l2">${esc(tr("盯梢中：", "Watching: "))}${esc(x.blocker || "")}</div></div></div>`).join("")}
        ${(sh.healed || []).slice().reverse().map((x) => `<div class="li"><div class="lt"><div class="l1">✓ ${esc(x.pkg)} ${esc(x.from)}→${esc(x.to)}</div><div class="l2">${esc(x.at)}</div></div></div>`).join("")}
      </div>` : `<div class="empty"><b>${esc(tr("暂无自愈记录", "Nothing yet"))}</b>${esc(tr("需要时会自己动手并记收据", "The system upgrades itself when needed"))}</div>`}</div>`,

    // 运行脉搏 · 供给（2026-11-17）：o.agents / o.queues 是产出却从未
    // 消费的数据面。per-agent 调用/失败率回答"哪一环在失败"（比总调用
    // 数深一层），队列积压回答"活儿堆在哪"，自主线回答"系统自己在干
    // 什么"。全绿也是状态——零值照常渲染，不藏。
    (() => {
      const ag = o.agents || {}, gw = ag.gateway || {}, tk2 = ag.tokens || {};
      const hermes = ag.hermes || [];
      // 诚实纪律：读不到账本 ≠ 没有调用。两个数据源各自的 ok 标记——
      // false 就明说"读不到"，绝不冒充零。
      const gwOk = ag.gateway_ok === true && ag.gateway != null;
      const hmOk = ag.hermes_ok !== false;
      const agentRows = hmOk ? hermes.map((a) => {
        const rate = a.n ? Math.round((a.fail || 0) * 100 / a.n) : 0;
        const col = rate >= 50 ? "var(--bad)" : rate >= 25 ? "var(--warn)" : "var(--ok)";
        return `<div class="li"><div class="lt"><div class="l1">${esc(a.agent)}</div>
          <div class="l2">${esc(tr(`${a.n} 次 · 失败 ${a.fail || 0}（${rate}%）`, `${a.n} calls · ${a.fail || 0} failed (${rate}%)`))}</div></div>
          <span class="bar" title="${esc(tr(`失败率 ${rate}%`, `fail ${rate}%`))}"><i style="width:${rate}%;background:${col}"></i></span></div>`;
      }).join("") : `<div class="empty">${esc(tr("⚠ hermes 调用账本读不到——这是故障，不是零调用", "⚠ hermes call ledger unreadable — a failure, not zero"))}</div>`;
      const qAll = Object.entries(o.queues || {});
      const qBusy = qAll.filter(([, v]) => Number(v) > 0);
      const qHtml = qAll.length ? `<div class="kv"><span class="k">${esc(tr("队列积压", "Queues"))}</span><span class="v ${qBusy.length ? "bad" : ""}">${qBusy.length ? esc(qBusy.map(([k, v]) => `${k} ${v}`).join(" · ")) : esc(tr("全部为空", "all clear"))}</span></div>` : "";
      const ast2 = auto.state || {};
      const autoTxt = ast2.count_today == null ? esc(tr("读不到", "n/a"))
        : (ast2.last_kind || ast2.last_at)
          ? esc(tr(`今日 ${ast2.count_today} 次 · 最近 ${ast2.last_kind || "?"}${ast2.last_at ? " · " + when(ast2.last_at) : ""}`,
            `today ${ast2.count_today} · last ${ast2.last_kind || "?"}${ast2.last_at ? " · " + when(ast2.last_at) : ""}`))
          : esc(tr(`今日 ${ast2.count_today} 次 · 还没有运行记录`, `today ${ast2.count_today} · no runs yet`));
      const gwHead = gwOk ? esc(tr(`网关 ${gw.requests || 0} 请求 · 成功 ${gw.success || 0}`, `gateway ${gw.requests || 0} req · ${gw.success || 0} ok`)) : esc(tr("⚠ 网关账本读不到", "⚠ gateway ledger unreadable"));
      return `<div class="card s8 pulse"><h3>${esc(tr("运行脉搏 · 供给", "Pulse · supply"))}<span class="r ${gwOk ? "" : "warn"}">${gwHead}</span></h3>
        <div class="list">${agentRows}</div>
        ${qHtml}
        <div class="kv"><span class="k">${esc(tr("网关 tokens", "Gateway tokens"))}</span><span class="v mono">${gwOk ? `${fmtK(gw.tok_in)} in / ${fmtK(gw.tok_out)} out` : esc(tr("读不到", "n/a"))}</span></div>
        <div class="kv"><span class="k">${esc(tr("自主探索", "Autonomy"))}</span><span class="v">${autoTxt}</span></div></div>`;
    })()
  ];
  const oc = $("#ov-cards");
  replaceHTML(oc, cards.join(""));
  if (!oc.dataset.booted) { oc.dataset.booted = "1"; setTimeout(() => oc.classList.add("settled"), 2200); }
  const rows = inflight.slice(0, 12);
  const moreN = inflight.length - rows.length;
  replaceHTML($("#ov-topics"), rows.length ? `<div class="list">${rows.map((x) => `<button type="button" class="li click" onclick="openTopic('${jsArg(x.topic)}')">
      <span class="lt"><span class="l1" title="${esc(x.topic)}">${esc(x.topic)}</span><span class="l2">${originPill(x)}${(x.workstreams || {}).blocked ? `<span class="pill" style="color:var(--bad)" title="阻塞/停滞工作流数">阻塞 ${esc((x.workstreams || {}).blocked)}</span>` : ""}</span></span>
      ${phasePill(x.phase)}${progBar(x.workstreams.succeeded, x.workstreams.total)}${CHEV}</button>`).join("")}</div>${moreN ? `<div class="note" style="margin-top:8px">${esc(tr(`还有 ${moreN} 个在飞主题未列出`, `+${moreN} more in flight`))}${esc(tr("——全量见「全部主题」", " — see Themes"))}</div>` : ""}`
    : `<div class="empty"><b>没有在飞主题</b>提交一个新目标，或等自主探索立项</div>`);
  renderApprovalOutbox(o.outbox);
  renderStrategy(o.strategy);
}

function renderStrategy(x) {
  const box = $("#ov-strategy"); if (!box) return;
  const items = (x && x.items) || [];
  const wrap = $("#ov-strategy-bento");
  if (wrap) wrap.style.display = items.length ? "" : "none";
  if (!items.length) { box.innerHTML = ""; return; }
  box.innerHTML = items.length ? `<div class="list">${items.map((i) => `<div class="li" style="align-items:flex-start">
      <div class="lt"><div class="l1">${esc(i.title)} <span class="pill">价值 ${esc(i.value)}</span> <span class="pill">${esc(i.size)}</span></div>
      <div class="l2">${esc(i.why || "")}</div>
      <div class="l2 dim">现实结果：${esc(i.outcome || "")}</div>
      <div class="l2 dim">证据：${esc(i.evidence || "")} · 授权：${esc(i.approval_needed || "无")}</div>
      <div class="l2 dim">风险：${esc(i.risks || "")}</div>
      <div style="margin-top:8px;display:flex;gap:8px">
        <button class="btn primary" onclick="acceptProposal('${jsArg(i.id)}')">立项</button>
        <button class="btn" onclick="dismissProposal('${jsArg(i.id)}')">忽略</button>
      </div></div></div>`).join("")}</div>`
    : `<div class="empty"><b>没有战略提案</b>系统空闲时会自己提出下一件值得做的大事</div>`;
}
async function acceptProposal(id) {
  // 立项要走一次模型调用（十几秒）：按钮先禁防连点；
  // 服务端另有先占位闸，重复点击会拿到"受理中"。
  const btn = window.event && window.event.target;
  if (btn) {
    if (btn.disabled) return;
    btn.disabled = true; btn.textContent = "受理中…";
  }
  try { await act({ action: "strategy_accept", item: id }); }
  finally { if (btn) { btn.disabled = false; btn.textContent = "立项"; } }
}
async function dismissProposal(id) {
  await act({ action: "strategy_dismiss", item: id });
}

async function nhDo(op, id) {
  // 待人工处置（与 CLI needs-human 同源，按稳定编号）：resolve / snooze(168h) / retry / recover
  const payload = { action: "nh_do", op, id };
  if (op === "snooze") payload.hours = 168;
  await act(payload);
}

function renderApprovalOutbox(x) {
  const box = $("#ov-outbox"); if (!box) return;
  const items = (x && x.items) || [];
  const wrap = $("#ov-outbox-bento");
  if (wrap) wrap.style.display = items.length ? "" : "none";
  if (!items.length) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="list">${items.map((i) => `<div class="li" style="align-items:flex-start">
      <div class="lt"><div class="l1">${esc(i.reason || "外部联系待审批")}</div>
      <div class="l2">${esc(i.topic)} · ${esc(i.summary || "")} · 至少 ${esc(i.min_records || 0)} 条证据</div>
      <div class="l2 dim" style="white-space:pre-wrap;max-height:90px;overflow:auto">${esc(i.body || "")}</div>
      <div style="margin-top:8px;display:flex;gap:8px">
        <button class="btn primary" onclick="decideOutbox('${jsArg(i.topic)}','${jsArg(i.id)}','approve')">批准</button>
        <button class="btn" onclick="decideOutbox('${jsArg(i.topic)}','${jsArg(i.id)}','reject')">拒绝</button>
      </div></div></div>`).join("")}</div>`;
}
async function decideOutbox(topic, item, decision) {
  await act({ action: decision === "approve" ? "outbox_approve" : "outbox_reject", topic, item });
}

// ── 主题 ───────────────────────────────────────────────────
// 列表顺序按「需不需要看」：在跑 → 暂停/失败/隔离 → 已结束 → v2 遗留；同组内最近更新的在前
const TOPIC_RANK = (p) => p === "legacy" ? 4 : p === "closed" ? 3
  : (p === "paused" || p === "failed" || p === "quarantined") ? 2 : 1;
// 主题表里的紧凑单元徽章（B0b，默认零渲染契约）：只有递归引擎写入
// 非默认值才会出现——今天这格永远为空，B2 接线后自动亮。
const UNIT_CS_COL2 = { paused: "var(--warn)", suspended: "var(--bad)", quarantined: "var(--bad)" };
// 最近事件键 → 人话（前缀匹配，未收录的原样展示——账本新增事件键不该
// 在界面上显示成天书，但也不该说谎）。
const EV_CN = [
  [/^plan\.accepted/, "规划通过"], [/^plan\.review/, "规划审查"], [/^plan\./, "规划"],
  [/^execute\.review/, "执行审查"], [/^execute\./, "执行"],
  [/^workstream\.revise/, "工作流返工"], [/^workstream\./, "工作流"],
  [/^assembly\./, "汇总"], [/^final\./, "终审"], [/^discovery\./, "探索"],
  [/^topic\.closed/, "交付完成"], [/^topic\.quarantined/, "隔离"], [/^topic\./, "主题"],
  [/^features\.updated/, "功能账本"], [/^resume\./, "重试"], [/^retry/, "重试"],
  [/^intervention\./, "介入"], [/^outbox\./, "外部联系"],
  // B3-r1（升级闭环/微修闸/预算闸）+ unit_runner 相位迁移
  [/^escalation\.replanned/, "重规划接受"], [/^escalation\.repaired/, "修复接受"],
  [/^escalation\.rejected/, "重规划拒收"], [/^escalation\./, "升级闭环"],
  [/^microfix\.applied/, "微修应用"], [/^microfix\.gate/, "微修闸"],
  [/^rework\.bounced/, "微修打回"],
  [/^budget\.suspended/, "预算挂起"], [/^budget\.soft/, "预算软闸"],
  [/^budget\.quarantined/, "预算隔离"], [/^budget\./, "预算"],
  [/^unit\.phase/, "单元相位"], [/^delivery\.verify/, "交付验证"],
  [/^tail\.outcome/, "收尾判定"]];
function evLabel(k) {
  const s = String(k || "");
  if (!s) return "";
  for (const [re, cn] of EV_CN) if (re.test(s)) return cn;
  return s;
}
function _unitCell(t) {
  const out = [];
  if ((Number(t.depth) || 0) > 0) out.push(`<span class="pill" style="color:var(--c-teal)" title="递归深度">D${t.depth}</span>`);
  if (t.control_state && t.control_state !== "active")
    out.push(`<span class="pill" style="color:${UNIT_CS_COL2[t.control_state] || "var(--dim)"}" title="控制态">${esc(t.control_state)}</span>`);
  if (t.terminal_outcome)
    out.push(`<span class="pill" style="color:${t.terminal_outcome === "succeeded" ? "var(--ok)" : t.terminal_outcome === "partial" ? "var(--warn)" : "var(--bad)"}" title="终局判定">${esc(t.terminal_outcome)}</span>`);
  return out.length ? `<div class="row" style="flex-wrap:wrap;gap:4px;margin-top:4px">${out.join("")}</div>` : "";
}
function renderTopics(list) {
  state.topics = list;
  state.topicsLoaded = true;
  state.topicError = "";
  const sig = sigHash([list, state.topicFilter, state.topicSort, state.lang]);
  if (sig === state.topicsSig) return;
  state.topicsSig = sig;
  const sorted = list.slice().sort((a, b) => TOPIC_RANK(a.phase) - TOPIC_RANK(b.phase)
    || String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  const rows = state.topicFilter
    ? sorted.filter((t) => state.topicFilter.split(",").includes(t.phase))
    : sorted;
  // 列头排序（用户口径：更易用）：点「进度/更新」表头按该列排，再点一次
  // 反向；第三点取消回到默认的「需不需要看」序。排序只改视图顺序，
  // 不改 TOPIC_RANK 的默认语义。
  const sk = (state.topicSort || {}).k;
  let view = rows;
  if (sk) {
    const dir = state.topicSort.dir;
    view = rows.slice().sort((a, b) => {
      if (sk === "updated")
        return dir * String(b.updated_at || "").localeCompare(String(a.updated_at || ""));
      const wa = a.workstreams || {}, wb = b.workstreams || {};
      const fa = wa.total ? wa.succeeded / wa.total : -1;
      const fb = wb.total ? wb.succeeded / wb.total : -1;
      return dir * (fb - fa);
    });
  }
  syncTopicHead();
  const nt = $("#n-topics");
  if (nt) nt.textContent = state.topicFilter ? `${rows.length}/${list.length}` : list.length;
  const chip = $("#topic-filter");
  if (chip) {
    chip.style.display = state.topicFilter ? "" : "none";
    if (state.topicFilter)
      chip.innerHTML = `<span class="fchip">${esc(tr("阶段", "Phase"))} · ${state.topicFilter.split(",").map((p) => esc(phaseLabel(p))).join(" / ")}<button onclick="clearFilter()" aria-label="${esc(tr("清除筛选", "Clear filter"))}">×</button></span>`;
  }
  replaceHTML($("#topic-rows"), view.map((t) => {
    const ws = t.workstreams || {};
    return `<tr class="click" tabindex="0" onclick="openTopic('${jsArg(t.name)}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openTopic('${jsArg(t.name)}')}">
      <td class="tcell"><div class="tn" title="${esc(t.name)}">${t.queue_boost ? '<span class="accent" title="已被提前">▲ </span>' : ""}${esc(t.name)}</div><div class="tg" title="${esc(t.goal)}">${esc(t.goal)}</div></td>
      <td>${phasePill(t.phase)}${_unitCell(t)}${_autoRetryMeta(t)}${t.paused_by ? `<div class="faint mono-s" style="margin-top:4px">${esc(t.paused_by)}</div>` : ""}</td>
      <td>${originPill(t)}</td>
      <td>${ws.total ? progBar(ws.succeeded, ws.total) : '<span class="faint">–</span>'}</td>
      <td class="mono-s dim nowrap">${esc(when(t.updated_at))}</td>
      <td class="dim" style="font-size:12.5px" title="${esc(short((t.last_event || {}).event || "", 60))}">${esc(short(evLabel((t.last_event || {}).event), 28))}</td></tr>`;
  }).join("") || `<tr><td colspan="6"><div class="empty">${state.topicFilter ? "该阶段没有主题" : "还没有主题"}</div></td></tr>`);
}
function clearFilter() {
  state.topicFilter = "";
  if (state.topics) renderTopics(state.topics);
}
// 列头排序的表头指示与点击绑定（只在初始化时绑一次；指示随渲染刷新）
function syncTopicHead() {
  $$("#p-topics th.sortable").forEach((th) => {
    const on = th.dataset.sk === (state.topicSort || {}).k && !!state.topicSort.k;
    th.classList.toggle("on", on);
    // dir=1 的比较器天然是"最新/最高在前"（desc），-1 是反序——指示箭头按
    // 实际视觉方向标，不按比较器数学方向标。
    th.setAttribute("data-dir", on ? (state.topicSort.dir > 0 ? "desc" : "asc") : "");
  });
}
$("#p-topics thead").onclick = (e) => {
  const th = e.target.closest("th.sortable");
  if (!th) return;
  const k = th.dataset.sk;
  if (state.topicSort.k === k) {
    if (state.topicSort.dir > 0) state.topicSort.dir = -1;   // 升→降
    else state.topicSort = { k: "", dir: 1 };                // 降→取消回默认
  } else state.topicSort = { k, dir: 1 };
  try { localStorage.setItem("agentstack.topicsort", JSON.stringify(state.topicSort)); } catch (e) { /* 隐私模式：只对本会话生效 */ }
  if (state.topics) renderTopics(state.topics);
};

// URL 参数 / 存储 / 深链都不可信：解码失败返回 null，不把 URIError 抛到调用方。
function safeDecode(s) {
  try { return decodeURIComponent(String(s == null ? "" : s)); }
  catch (e) { return null; }
}
// 主题名合法性：空、控制字符、超长（400 字符）一律忽略，不拿它发请求。
function normTopicName(name) {
  const s = String(name == null ? "" : name);
  if (!s || s.length > 400 || /[\u0000-\u001f\u007f]/.test(s)) return "";
  return s;
}
function openTopic(name) {
  // 主题详情页已收口到项目树：一个项目一棵真实 agent 树，会话与介入都在抽屉里。
  // 旧入口（总览列表、待你处理、深链 #topic=）统一落到项目树，不再维护第二套详情视图。
  const n = normTopicName(name);
  if (!n) return;
  openProject(n);
}

function clearTopicHash() {
  // 旧详情视图已删（2026-11-17 剪冗余）：这里只清 hash 深链状态。
  state.current = "";
  if (location.hash) history.replaceState(null, "", location.pathname + location.search);
}

const WS_CN = { succeeded: "成功", running: "在跑", verifying: "验收中",
  reviewing: "审查中", revising: "返工中", pending: "等待", blocked: "阻塞",
  stalled: "停滞", cancelled: "已取消",
  // B2 单元角色相位：explorer 两阶段派发的在飞态（非终态）
  exploring: "探索中", explorer_check: "回执待检" };
const WS_PH = { succeeded: "closed", running: "running", verifying: "running",
  reviewing: "running", revising: "running", pending: "legacy",
  blocked: "failed", stalled: "paused", cancelled: "failed",
  exploring: "running", explorer_check: "running" };

function cssId(k) { return String(k).replace(/[^\w-]/g, "_"); }

// 交互保护下的活字段刷新：只动阶段条，不碰用户正在看的会话/表单。
// ── 架构 ───────────────────────────────────────────────────
function renderArch(a) {
  state.arch = a;
  $("#arch-layers").innerHTML = (a.layers || []).map((l) => `
    <div class="layer"><div><div class="nm">${esc(l.name)}/</div><div class="ct">${l.files} 文件</div></div>
      <div><div class="ds">${esc(l.desc)}</div>
        <div class="mods">${(l.modules || []).slice(0, 10).map((m) => `<span class="mod"><b>${esc(m.name)}</b> ${m.lines}</span>`).join("")}</div></div>
      <div class="ct">${l.lines} 行</div></div>`).join("");
  $("#arch-roles").innerHTML = (a.roles || []).map((r) => `<div class="kv"><span class="k mono-s">agents/${esc(r.role)}.py</span>
    <span class="v dim" style="max-width:62%">${esc(r.desc)}</span></div>`).join("");
  $("#arch-entry").innerHTML = (a.entrypoints || []).map((e) => `<div class="kv"><span class="k mono-s">${esc(e.path)}</span>
    <span class="v dim" style="max-width:60%">${esc(e.desc)}</span></div>`).join("");
  const edges = Object.entries(a.edges || {}).sort((x, y) => y[1] - x[1]);
  $("#arch-edges").innerHTML = `<div class="row">${edges.map(([k, v]) =>
    `<span class="pill">${esc(k)} × ${v}</span>`).join("")}</div>
    <div class="note">方向：contracts → ports → runtime → gateways → agents → flow → apps。
      任何一条反向边都会被 <span class="mono-s">tests/test-architecture.py</span> 判红。</div>`;
}

// ── 系统架构 / 运行逻辑 ─────────────────────────────────────
// 布局是手工定的：入口在上、控制面居中、角色一条带、执行证据在下、
// 网关与账本收口。位置本身表达职责层级；力导向每次刷新会跳动，反而
// 看不出"谁把材料交给谁"。
const WS_ST = { succeeded: "var(--ok)", running: "var(--accent)",
  verifying: "var(--accent)", reviewing: "var(--accent)",
  revising: "var(--accent)", blocked: "var(--bad)", stalled: "var(--warn)",
  pending: "var(--dim)", cancelled: "var(--faint)",
  landed: "var(--ok)", planned: "var(--dim)", active: "var(--accent)" };
function _phaseColor(p) {
  if (!p) return "var(--dim)";
  if (p === "closed" || p === "landed" || p === "released") return "var(--ok)";
  if (p === "failed" || p === "blocked" || p === "stalled" ||
      p === "quarantined") return "var(--bad)";
  if (p === "paused") return "var(--warn)";
  if (["running", "verifying", "reviewing", "revising", "assembling",
       "merging", "final_review", "dispatched", "planning", "discovering",
       "active", "executing"].includes(p))
    return "var(--accent)";
  return "var(--dim)";
}
// SVG 文本不换行也不自动省略——按"显示宽度"截断（CJK 算 2 个单位）。
// 纯 slice(n) 对中文会溢出边框：中文一个字 ≈ 两个拉丁字符的宽。
function _tw(s, max) {
  s = String(s || "");
  let w = 0, out = "";
  for (const ch of s) {
    w += /[\u2E80-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF]/.test(ch) ? 2 : 1;
    if (w > max) return out + "…";
    out += ch;
  }
  return s;
}

const ARCH_W = 1200, ARCH_H = 832;

function _anode(x, y, w, h, o = {}) {
  const cls = ["hnode"].concat(o.cls || []).join(" ");
  const valW = o.val != null && o.val !== "" ? 64 : 20;
  const titleMax = Math.max(6, Math.floor((w - valW) / 6.6));
  let s = `<g class="${cls}">${o.tip ? `<title>${esc(o.tip)}</title>` : ""}`;
  s += `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="${o.rx || 10}"/>`;
  s += `<text class="n-title" x="${x + 12}" y="${y + 19}">${esc(_tw(o.title || "", titleMax))}</text>`;
  (o.lines || []).forEach((ln, i) => {
    s += `<text class="n-sub" x="${x + 12}" y="${y + 35 + i * 14}">${esc(_tw(ln, Math.floor((w - 24) / 6.2)))}</text>`;
  });
  if (o.val != null && o.val !== "") {
    s += `<text class="n-val" x="${x + w - 12}" y="${y + 19}" text-anchor="end">${esc(o.val)}</text>`;
  }
  s += `</g>`;
  return s;
}
function _aedge(d, o = {}) {
  const cls = ["edge"].concat(o.cls || []).join(" ");
  const mk = o.marker ? ` marker-end="url(#${o.marker})"` : "";
  return `<path class="${cls}" d="${d}"${mk}>${o.tip ? `<title>${esc(o.tip)}</title>` : ""}</path>`;
}
function _packet(d, dur = 4, cls = "") {
  return `<circle class="packet ${cls}" r="2.4"><animateMotion dur="${dur}s" repeatCount="indefinite" path="${d}"/></circle>`;
}
function _recent(ts, hours = 1) {
  const d = new Date(String(ts || "").replace(" ", "T"));
  return !isNaN(d.getTime()) && (Date.now() - d.getTime()) < hours * 3600e3;
}

const ARCH_ROLES = [
  ["explorer", "探索者", "explorer"],
  ["planner", "规划者", "planner"],
  ["executor", "执行者", "executor"],
  ["checker", "检查者", "checker"],
  ["assembler", "汇总者", "assembler"],
  ["manager", "管理者", "manager"],
];

function renderArchitecture(rt) {
  state.runtime = rt;
  const ph = {}; (rt.phases || []).forEach((p) => ph[p.phase] = p);
  const ex = {}; (rt.exceptions || []).forEach((p) => ex[p.phase] = p);
  const roles = {}; (rt.roles || []).forEach((r) => roles[r.role] = r);
  const cur = rt.current || {}, eng = rt.engine || {}, loop = rt.loop || {};
  const hb = rt.heartbeat || {};
  const auto = (rt.inputs || {}).autonomy || {};
  const gate = (rt.gateways || {}).external || (rt.inputs || {}).external || {};
  const model = ((rt.gateways || {}).model || {}).today || {};
  const qs = ((rt.gateways || {}).message || {}).queues || {};
  // EXT.queues() 读不到目录时返回空字典，空字典不能读成「零积压」。
  const qsKnown = Object.keys(qs).length > 0 && !qs.error;
  const qsum = qsKnown ? Object.values(qs).reduce((a, b) => a + (typeof b === "number" ? b : 0), 0) : null;
  const exec = rt.execution || {}, store = rt.store || {};
  const services = (rt.services || {}).items || [];
  const svcAvailable = (rt.services || {}).available === true;
  const svc = {}; services.forEach((s) => svc[s.unit] = s);
  const svcOn = services.filter((s) => s.active === "active" && s.sub === "running").length;
  const autoKnown = !auto.error && typeof auto.enabled === "boolean";
  const autoOn = autoKnown && auto.enabled;
  const gateKnown = !gate.error && typeof gate.can_submit === "boolean";
  const gateOn = gateKnown && gate.can_submit;
  const autoHot = autoOn && (!!auto.pending || _recent(auto.last_at, 1));
  const inflight = (rt.queue || []).reduce((a, q) => a
    + (q.quad ? (q.quad.active || 0) : ((q.workstreams || {}).inflight || 0)), 0);
  const quarN = (ex.quarantined || {}).count || 0;
  const failN = (ex.failed || {}).count || 0;
  const pauseN = (ex.paused || {}).count || 0;
  const legacyN = (ex.legacy || {}).count || 0;
  const liveFlow = !!eng.engine && !eng.halted && (rt.queue || []).length > 0;
  const svcState = (u) => !svcAvailable ? "unknown"
    : (svc[u + ".service"] || {}).active === "active" ? "active" : "inactive";
  const roleOn = (k) => !!(roles[k] || {}).active;
  const curPhase = (cur.quad && cur.quad.unit_phase) || cur.phase || "";
  const curShort = cur.name ? short(cur.name, 30) : "空闲";

  let s = `<svg viewBox="0 0 ${ARCH_W} ${ARCH_H}" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="agent-stack 运行时架构图">`;
  s += `<defs>
    <marker id="arw" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="var(--dim)"/></marker>
    <marker id="arwOn" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="var(--accent)"/></marker>
    <marker id="arwWarn" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="var(--warn)"/></marker>
    <marker id="arwData" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="var(--c-teal)"/></marker>
  </defs>`;

  // ── 01 入口 ──────────────────────────────────────────────
  s += `<rect class="zone" x="18" y="14" width="1164" height="98" rx="16"/>`;
  s += `<text class="zone-label" x="34" y="33">01 · 入口 INPUT</text>`;
  const humanWait = ((rt.inputs || {}).human || {}).waiting || 0;
  s += _anode(36, 48, 176, 50, {
    title: "人 · 控制台", val: humanWait ? humanWait + " 在飞" : "P0",
    lines: [humanWait ? "P0 · 会抢占低优先" : "CLI submit · 控制台"],
    cls: humanWait ? ["live"] : [],
    tip: "人提交与外部 Hermes 同为 P0；在安全点让低优先 topic 暂停，不强杀会话",
  });
  s += _anode(226, 48, 206, 50, {
    title: "外部 Hermes / API", val: gateKnown ? (gateOn ? "开" : "关") : "未知",
    lines: ["MCP 9 工具 · gateway :9300"],
    cls: gateOn ? [] : ["dim"],
    tip: gateKnown ? "外部提交口受面板 external.submit_enabled 与每日额度约束；读工具照常可用" : "外部提交状态读取失败；不能据此判断开关",
  });
  s += _anode(446, 48, 222, 50, {
    title: "自主线", val: autoKnown ? (auto.enabled === false ? "关" : (auto.pending ? auto.pending + " 提议" : "开")) : "未知",
    lines: ["探索/体检 → 检查者 → Quad 受理"],
    cls: auto.enabled === false || !autoKnown ? ["dim"] : (autoHot ? ["live"] : []),
    tip: autoKnown ? "flow/autonomy：空闲时按节律探索；不是 flow 阶段机里的一个阶段" : "自主线状态读取失败；不能据此判断开关",
  });
  s += `<text class="edge-label" x="34" y="119">P0 · 人和外部同档</text>`;
  s += `<text class="edge-label" x="446" y="119">P3 · 自主</text>`;
  s += `<text class="edge-label" x="682" y="119">intake 统一受理 · 幂等 / 优先级 · 建根 Unit(INIT)</text>`;
  s += _aedge(`M124,98 L124,132`, { cls: humanWait ? "active" : "solid" });
  s += _aedge(`M329,98 L329,132`, { cls: gateOn ? "active" : "solid" });
  s += _aedge(`M557,98 L557,132`, { cls: autoOn ? "active" : "solid" });
  s += _aedge(`M100,132 L557,132`, { cls: liveFlow ? "active" : "solid" });
  s += _aedge(`M206,132 L206,164`, { cls: liveFlow ? "active" : "solid", marker: "arwOn" });
  if (liveFlow) s += _packet(`M206,132 L206,164`, 3.4);

  // ── 02 控制面 ────────────────────────────────────────────
  s += `<rect class="zone zone-hot" x="18" y="128" width="1164" height="176" rx="16"/>`;
  s += `<text class="zone-label" x="34" y="148">02 · 控制面 CONTROL PLANE · 程序落权，串行推进一个 topic</text>`;
  s += _anode(36, 164, 340, 120, {
    title: "agent-flow · 唯一推进器", cls: ["core", liveFlow ? "live" : "dim"],
    val: loop.ticks ? "tick " + loop.ticks : "",
    lines: [
      "Quad 引擎 · Topic / Unit 九态 · 递归拆分",
      "C1/C2/E1/C3/C4 · 根 F1 终审 · 容量准入",
      "当前：" + (PHASE_CN[curPhase] || curPhase || "空闲") + " · " + curShort,
      "心跳 " + String(hb.at || "—").slice(11, 19) + " · flow.json " + String(loop.at || "—").slice(11, 16),
    ],
    tip: "scripts/flow.py → flow/engine_router.step → flow/quad_runner（engine_version=quad_step_v1）；经典十相位机已删，一次推一个可运行 Unit",
  });
  s += _anode(396, 164, 188, 46, {
    title: "agent-autonomy", val: autoKnown ? (auto.enabled ? "开" : "关") : "未知",
    lines: ["体检 / 探索 / 失败重试"],
    cls: auto.enabled === false || !autoKnown ? ["dim"] : (autoHot ? ["live"] : []),
    tip: autoKnown ? "独立 systemd 单元；主线有 P0–P2 在跑就跳过，不阻塞推进器" : "自主线状态读取失败",
  });
  s += _anode(396, 218, 188, 46, {
    title: "agent-supervisor", val: svcState("agent-supervisor") === "unknown" ? "未知" : svcState("agent-supervisor") === "active" ? "在" : "停",
    lines: ["进程 / 心跳 / 磁盘 / 网关"], cls: svcState("agent-supervisor") === "active" ? [] : ["dim"],
    tip: "事件驱动看门狗：进程退出、心跳停止、配置变化、磁盘不足、网关不可达",
  });
  s += _anode(592, 164, 188, 46, {
    title: "agent-bridge", val: svcState("agent-bridge") === "unknown" ? "未知" : svcState("agent-bridge") === "active" ? "在" : "待触发",
    lines: ["文件队列 + inotify 投递"], cls: svcState("agent-bridge") === "active" ? ["live"] : ["dim"],
    tip: "agent 间消息旁路；service 一轮处理完即退出，由 agent-bridge.path 唤醒",
  });
  s += _anode(592, 218, 188, 46, {
    title: "agent-dashboard", val: "9200",
    lines: ["本页 · 只读账本 + 令牌"], cls: ["live"],
    tip: "HTTP 层、apps 数据层、HTML 分离；动作有令牌与同源校验",
  });
  s += _anode(788, 164, 180, 46, {
    title: "agent-due", val: svcState("agent-due") === "unknown" ? "未知" : svcState("agent-due") === "active" ? "在" : "—",
    lines: ["维护节律 / 供给学习"], cls: "dim",
    tip: "到期维护由 due 表派发；供给学习每 6h 重学模型排序",
  });
  s += _anode(988, 164, 162, 100, {
    title: "租约 / 急停",
    lines: [
      "loop " + ((eng.lease || {}).loop || "无人"),
      "pid " + ((eng.lease || {}).pid || "—"),
      "halted " + (eng.halted ? "是" : "否"),
      "heartbeat " + String(hb.at || "—").slice(11, 19),
    ],
    cls: eng.halted ? ["bad"] : ["dim"],
    tip: "跨引擎 flock 租约：拿不到就退出，不会两个循环抢同一批 topic",
  });
  s += _aedge("M376,196 L396,188", { cls: "data" });
  s += _aedge("M376,240 L396,240", { cls: "data" });
  s += `<text class="edge-label" x="378" y="282">共享账本 / 独立 systemd 单元</text>`;

  // ── 03 角色 ──────────────────────────────────────────────
  s += `<rect class="zone" x="18" y="320" width="1164" height="126" rx="16"/>`;
  s += `<text class="zone-label" x="34" y="340">03 · 角色 AGENTS · 经控制面派发与收件，不直接互调</text>`;
  s += _aedge("M206,284 L206,300", { cls: liveFlow ? "active" : "solid" });
  s += _aedge("M100,300 L1100,300", { cls: liveFlow ? "active" : "solid" });
  s += `<text class="edge-label" x="216" y="294">派发 material / 收回 result（唯一通道）</text>`;
  ARCH_ROLES.forEach(([key, cn, en], i) => {
    const r = roles[key] || {};
    const x = 90 + i * 170, cx = x + 64.5;
    const duty = !!r.duty && !r.running_ws;
    const cls = [];
    if (r.active) cls.push("on");
    if (duty) cls.push("duty");
    let val = "—";
    if (key === "checker") val = r.duty ? "判位" : "—";
    else if (key === "manager") val = auto.pending ? auto.pending : "—";
    else if (r.running_ws) val = r.running_ws;
    const sub1 = key === "manager"
      ? (auto.pending ? "提议待核" : "待命")
      : (r.running_ws ? r.running_ws + " 个在跑"
        : (r.sessions ? r.sessions + " 记账轮次" : (duty ? "当前阶段" : "待命")));
    const sub2 = r.model ? short(String(r.model).split("/").pop(), 18)
      : (key === "manager" ? "只提议不立项" : "无模型记录");
    s += `<g class="role-node ${cls.join(" ")}">`;
    s += `<title>${esc(key + " · " + (r.desc || ""))}</title>`;
    s += `<rect x="${x}" y="356" width="129" height="64" rx="11"/>`;
    s += `<text class="r-cn" x="${x + 12}" y="375">${esc(tr(cn, en))}</text>`;
    s += `<text class="r-en" x="${x + 12}" y="389">${esc(sub1)}</text>`;
    s += `<text class="r-en" x="${x + 12}" y="403">${esc(sub2)}</text>`;
    s += `<text class="r-ct" x="${x + 117}" y="375" text-anchor="end">${esc(val)}</text>`;
    s += `</g>`;
    s += _aedge(`M${cx},300 L${cx},356`, { cls: r.active ? "active" : "solid" });
  });
  s += `<rect class="review-frame" x="588" y="348" width="141" height="80" rx="14"/>`;
  s += `<text class="edge-label" x="593" y="444" style="fill:var(--warn)">检查者独立判位</text>`;
  // 审查轨：生产者把材料交给程序，程序选检查者；缺陷原路回流。
  const reviewRail = "M154,420 L154,438 M324,420 L324,438 M494,420 L494,438 M664,420 L664,438 M834,420 L834,438 M154,438 L834,438 M664,438 L664,420";
  s += _aedge(reviewRail, { cls: "review" + (roleOn("checker") ? " hot" : ""), marker: "arwWarn" });
  s += `<text class="edge-label" x="292" y="454">材料 → 检查 → 缺陷回流 · 经程序，不直连</text>`;
  s += `<text class="edge-label" x="700" y="454">排除生产者模型家族</text>`;

  // ── 04 执行与证据 ────────────────────────────────────────
  s += `<rect class="zone" x="18" y="462" width="1164" height="112" rx="16"/>`;
  s += `<text class="zone-label" x="34" y="482">04 · 执行与证据 EXECUTION · 项目级工作区 + 临时分支乐观并发，验绿才合入</text>`;
  s += _anode(36, 496, 286, 62, {
    title: "项目工作区 + 临时 worktree", val: exec.worktrees != null ? exec.worktrees : "?",
    lines: ["<topics>/<topic>/workspace 共享主线", "并行 task 临时分支 · 验绿才合"], cls: inflight ? ["live"] : [],
    tip: "一个 Topic 一个项目级工作区；并行波内每个 task 用轻量临时 worktree/分支乐观并发，验收失败不污染兄弟分支；合并先确定性 git merge，真撞车由单元内汇总 Agent 解决",
  });
  s += _anode(338, 496, 270, 62, {
    title: "程序验收", val: inflight ? inflight : "—",
    lines: ["verify_commands 由控制面执行", "恒真命令被拦；空验收补基础检查"], cls: inflight ? ["live"] : [],
    tip: "模型声明完成不算证据；验收失败让执行者带着失败输出返工",
  });
  s += _anode(624, 496, 270, 62, {
    title: "交付报告 / Outbox", val: exec.reports != null ? exec.reports : "?",
    lines: ["report.md · 审批包 sha256", "executed 不伪造为 true"], cls: exec.reports ? [] : [],
    tip: "汇总报告落盘；外部动作形成审批包，文件丢失/越界/哈希变化会使旧审批失效",
  });
  s += _anode(910, 496, 254, 62, {
    title: "会话壳 / 交接", val: exec.sessions != null ? exec.sessions : "?",
    lines: ["上下文满 → 摘要 → 新会话", "同角色同槽位接管；事实包兜底"],
    tip: "handoff 是程序机制：旧会话总结、事实包兜底、程序创建同角色新会话；壳内是 CLI agent / Hermes / http / api 由壳决定并写进转录",
  });
  s += _aedge("M452,420 C452,456 300,456 300,496", { cls: roleOn("executor") ? "active" : "solid", marker: "arwOn" });
  s += _aedge("M322,527 L338,527", { cls: inflight ? "active" : "solid", marker: "arwOn" });
  s += _aedge("M608,527 L624,527", { cls: "solid", marker: "arw" });
  s += _aedge("M894,527 L910,527", { cls: "data", marker: "arwData" });

  // ── 05 网关与持久化 ──────────────────────────────────────
  s += `<rect class="zone" x="18" y="590" width="1164" height="160" rx="16"/>`;
  s += `<text class="zone-label" x="34" y="610">05 · 网关与持久化 GATEWAYS / STORE</text>`;
  s += _aedge("M600,548 L600,612", { cls: "data" });
  s += _aedge("M60,612 L1100,612", { cls: "data" });
  s += `<text class="edge-label" x="612" y="606">所有模型请求 / 消息 / 外部提交 / 状态写入</text>`;
  s += _aedge("M226,612 L226,628", { cls: model.calls ? "active" : "solid" });
  s += _aedge("M557,612 L557,628", { cls: qsum ? "active" : "solid" });
  s += _aedge("M807,612 L807,628", { cls: gateKnown || gate.can_submit === false ? (gateOn ? "active" : "solid") : "solid" });
  s += _aedge("M1048,612 L1048,628", { cls: "data" });
  s += _anode(36, 628, 380, 104, {
    title: "模型网关 · 唯一出网", val: model.calls == null ? "?" : model.calls,
    lines: [
      "出口由 config/providers.json 声明",
      "按 kind 选模 / 冷却 / 租约 / 供给学习",
      "租约避免并发撞同一候选；审查跨家族",
    ],
    cls: model.calls ? ["live"] : [],
    tip: "所有模型请求只走本地统一出口；账本只覆盖本机可见范围，不是厂商完整账单",
  });
  s += _anode(432, 628, 250, 104, {
    title: "agent 消息网关", val: qsum == null ? "?" : qsum,
    lines: [
      "message_queue/<recipient> 文件队列",
      "inotify → agent-bridge → 会话",
      "旁路：不改变流程状态",
    ],
    cls: qsum ? ["warn"] : ["dim"],
    tip: "agent_tell / agent_room / agent_inbox / agent_read / agent_status / agent_list",
  });
  s += _anode(698, 628, 218, 104, {
    title: "外部接入 · Hermes / HTTP", val: gateKnown ? (gateOn ? "开" : "关") : "未知",
    lines: [
      "plugins/agent_stack · MCP 9 工具",
      "agent-gateway :9300 · A2A / HTTP",
      "stack_status / submit / deliveries",
    ],
    cls: gateOn ? ["live"] : ["dim"],
    tip: "外部来源与人间为 P0；是否可提交受 external.submit_enabled 与每日额度约束，读工具照常可用；submitted 只表示受理，不等于执行",
  });
  s += _anode(932, 628, 232, 104, {
    title: "持久化账本", val: store.topics != null ? store.topics : "?",
    lines: [
      "topics · quad units · events",
      "sessions · interventions · outbox",
      "life/flow · heartbeat · autonomy",
    ],
    cls: ["dim"],
    tip: "状态写入走原子替换/锁；events 追加；读不到表示未知，不写 0",
  });
  const engLabel = eng.engine ? (String(eng.why || "").includes("按出厂默认") ? `推定 ${eng.engine}` : eng.engine) : "?";
  s += `<text x="${ARCH_W - 34}" y="${ARCH_H - 16}" text-anchor="end" class="edge-label">推进器 ${esc(engLabel)} · 租约 ${esc(((eng.lease || {}).loop) || "无人")} · 心跳 ${esc(String(hb.at || "—").slice(11, 19))} · 急停 ${eng.halted ? "是" : "否"} · ${esc(rt.at || "")}</text>`;
  s += `<text x="34" y="${ARCH_H - 16}" class="edge-label" style="fill:${quarN || failN ? "var(--bad)" : "var(--faint)"}">旁路：暂停 ${pauseN} · 判死 ${failN} · 隔离 ${quarN} · v2 遗留 ${legacyN}${quarN ? " · 隔离不占队列，人工明确重试才回到流程" : ""}</text>`;
  s += `</svg>`;
  $("#arch-svg").innerHTML = s;

  $("#arch-meta").innerHTML = [
    `<span class="chip-live"><span class="dot ${eng.halted ? "off" : ""}"></span>推进器 <b>${esc(engLabel)}</b></span>`,
    `<span class="chip-live">租约 <b>${esc((eng.lease || {}).loop || "无人")}</b></span>`,
    `<span class="chip-live">当前 <b>${esc(PHASE_CN[curPhase] || curPhase || "空闲")}</b></span>`,
    `<span class="chip-live" ${quarN ? `onclick="topoGo('quarantined')" title="查看隔离主题"` : ""}>隔离 <b style="${quarN ? "color:var(--bad)" : ""}">${quarN}</b></span>`,
    svcAvailable ? `<span class="chip-live">服务 <b>${svcOn}/${services.length}</b> 在运行</span>` : '<span class="chip-live">服务状态未知</span>',
    `<span class="chip-live">${esc(rt.at || "")}</span>`,
  ].join("");
  const svcBox = $("#arch-services");
  if (svcBox) svcBox.innerHTML = svcRows(services) || `<div class="empty">读不到 systemd 服务列表</div>`;
  const svcNote = $("#arch-svc-note");
  if (svcNote) svcNote.textContent = services.length ? `${svcOn}/${services.length} 在运行` : "systemd 不可用";
  const rows = [
    ["主题总数", `${store.topics ?? "?"} · 在飞 ${store.open ?? "?"}`],
    ["判死 / 隔离", `${(ex.failed || {}).count ?? "?"} / ${(ex.quarantined || {}).count ?? "?"}`],
    ["Git worktree", exec.worktrees ?? "?"],
    ["会话槽 / 交接", `${exec.sessions ?? "?"} / ${exec.handoffs ?? "?"}`],
    ["交付报告", exec.reports == null ? "读不到" : exec.reports],
    ["消息积压", qsum],
    ["今日模型调用", model.calls == null ? "读不到" : `${model.calls} 次${model.fail ? ` · 失败 ${model.fail}` : ""}`],
  ];
  const storeBox = $("#arch-store");
  if (storeBox) storeBox.innerHTML = rows.map(([k, v]) =>
    `<div class="lx-kv"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`).join("");
}

// ── 运行逻辑 ────────────────────────────────────────────────
// 事实口径：v6.85 只有 Quad 引擎（unit.intake_cutover=true），经典十相位机已删。
// 阶段轨画 Unit 九态（rt.store.by_quad_phase 的真实计数）与各阶段检查 C1/C2/E1/C3/C4；
// 根节点收尾前做唯一一次 F1 终审。
const LOGIC_STAGES = [
  { id: "init", label: "初始化", en: "Init", phases: ["INIT"], gate: "",
    tipZh: "根 Unit 建好，尚未规划", tipEn: "Root unit created, not planned yet" },
  { id: "micro", label: "微规划", en: "Micro plan", phases: ["MICRO_PLANNING"], gate: "C1",
    tipZh: "C1 微观计划：正向只规划 explorer；direct 跳过 C2/C3 但必须有 verify_commands",
    tipEn: "C1 micro planning: initially plans only explorer; direct skips C2/C3 but requires verify_commands" },
  { id: "explore", label: "探索", en: "Explore", phases: ["EXPLORING"], gate: "C2",
    tipZh: "explorer 读代码、跑命令、收敛 unknowns；C2 只判前期探索",
    tipEn: "explorer reads code, runs commands, resolves unknowns; C2 judges only the early exploration" },
  { id: "agg", label: "聚合", en: "Aggregate", phases: ["AGGREGATING"], gate: "C3",
    tipZh: "收拢子 Unit 的 forward_out / reverse_out；C3 判聚合",
    tipEn: "Collects child forward_out / reverse_out; C3 judges the aggregation" },
  { id: "macro", label: "宏规划", en: "Macro plan", phases: ["MACRO_PLANNING"], gate: "C4",
    tipZh: "C4 只判：继续拆 / 转执行 / 收尾；拆分至少 2 个可独立交付子目标",
    tipEn: "C4 judges only: split more / move to execution / wrap up; macro split needs at least 2 independently deliverable sub-goals" },
  { id: "exec", label: "执行", en: "Execute", phases: ["EXECUTING"], gate: "E1",
    tipZh: "executor 在隔离分支/临时 worktree 改文件并跑验收；E1 判执行产物；可动态委派子 Unit",
    tipEn: "executor edits in an isolated branch/temp worktree and runs verification; E1 judges execution output; child units can be delegated dynamically" },
  { id: "wait", label: "等子单元", en: "Wait children", phases: ["WAITING_CHILDREN"], gate: "",
    tipZh: "父级等待子 Unit 交付；子 Unit 失败先局部隔离，父级拿 partial_delivery 后重试或显式降级",
    tipEn: "Parent waits for child units; a failed child is isolated first, and the parent retries (replaces_unit_id) or degrades explicitly after partial_delivery" },
  { id: "done", label: "完成 / 失败", en: "Done / failed", phases: ["COMPLETED", "FAILED"], gate: "F1",
    tipZh: "根 Unit 收尾前做一次 F1 独立终审；通过后 deliverables.collect 收口",
    tipEn: "The root unit gets one independent F1 final review before finishing; then deliverables.collect gathers output" },
];
const LOGIC_STEP_OF = { INIT: 0, MICRO_PLANNING: 1, EXPLORING: 2,
  AGGREGATING: 3, MACRO_PLANNING: 3, EXECUTING: 4, WAITING_CHILDREN: 4,
  COMPLETED: 6, FAILED: 6 };
const LOGIC_NEXT = {
  received: ["已受理：即将打标签并建根 Unit（INIT）", "Accepted: tagging and root unit (INIT) next"],
  tagged: ["标签已就绪；进入根 Unit 微观规划（C1）", "Tags ready; entering root-unit micro planning (C1)"],
  discovering: ["探索阶段：Quad 引擎下由 Unit 的 EXPLORING 与 C2 推进", "Exploration: driven by unit EXPLORING and C2 under the Quad engine"],
  planning: ["规划阶段：Quad 引擎下由 C1 微观计划与 C4 拆分决策推进", "Planning: driven by C1 micro plan and C4 split decisions under the Quad engine"],
  dispatched: ["已派发：同阶段无依赖 task 默认并行，真实并发由容量准入控制", "Dispatched: independent tasks in the same stage run in parallel, bounded by capacity admission"],
  running: ["Quad 推进中：按 Unit 九态与 C1/C2/E1/C3/C4 递归执行；根 Unit 收尾前做 F1 终审", "Quad in progress: recursing through the nine unit states and C1/C2/E1/C3/C4; the root unit finishes with F1"],
  assembling: ["汇总中：Quad 引擎下由父级 C3 聚合子 Unit 交付", "Assembling: the parent aggregates child deliveries under C3"],
  merging: ["合并收口：验绿改动合入共享主线，未收敛分支被清理", "Merging: verified changes land on the shared mainline and unconverged branches are cleaned up"],
  final_review: ["根节点 F1 终审：过则交付；不过按缺陷归属逐层打回直接子节点", "Root F1 final review: pass delivers; otherwise defects are sent back layer by layer to direct children"],
  closed: ["已交付：产物收口到 ~/deliverables/<topic>/；外部来源写 delivery-outbox", "Delivered: output is collected under ~/deliverables/<topic>/; external sources also get delivery-outbox"],
  paused: ["暂停中：人工暂停不自醒；安全点暂停等待恢复或树外干预", "Paused: manual pauses do not self-resume; safe-point pauses wait for resumption or out-of-tree intervention"],
  failed: ["失败：自动复盘重试（有上限）或人工放回；有界重试后仍无进展则隔离归档，不伪造交付", "Failed: bounded auto retry or manual return; quarantined when bounded retry makes no progress, never faked as delivered"],
  quarantined: ["已隔离：不占队列与槽位，人工明确重试才回到流程", "Quarantined: takes no queue slot; only an explicit manual retry returns it to the flow"],
};
function stageOf(phase) {
  const i = LOGIC_STAGES.findIndex((s) => s.phases.includes(phase));
  return i < 0 ? -1 : i;
}
function effectivePhase(d, rt) {
  if (!d) return ((rt || {}).current || {}).phase || "";
  if (d.phase === "paused") return d.paused_at_phase || "";
  if (d.phase === "failed" || d.phase === "quarantined") return d.failed_at_phase || "";
  return d.phase;
}
function quadPhaseOf(d, rt) {
  const t = d && d.quad_tree;
  if (t && t.phase) return String(t.phase);
  const cur = (rt || {}).current || {};
  if (cur.quad && cur.quad.unit_phase) return String(cur.quad.unit_phase);
  return "";
}
function renderLogicRail(rt, unitPhase) {
  const by = ((rt || {}).store || {}).by_quad_phase || {};
  const idx = stageOf(unitPhase);
  $("#logic-rail").innerHTML = LOGIC_STAGES.map((st, i) => {
    const n = st.phases.reduce((a, p) => a + (Number(by[p]) || 0), 0);
    const hot = idx === i;
    const done = idx >= 0 && idx > i;
    const cls = ["lx-stage", hot ? "hot" : "", done ? "done" : "", (!n && !hot) ? "dim" : ""].join(" ");
    const tip = tr(st.tipZh, st.tipEn) + " · " +
      st.phases.map((p) => `${phaseLabel(p)} ${Number(by[p]) || 0}`).join(" · ");
    const gate = st.gate ? `<span class="lx-gate" title="${esc(tr("阶段检查", "Stage check"))}">${esc(st.gate)}</span>` : "";
    return `<div class="${cls}" title="${esc(tip)}" tabindex="0" role="button" onclick="setTab('topology')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();setTab('topology')}">
      <span class="sn">0${i + 1}</span><span class="sl">${esc(tr(st.label, st.en))}${gate}</span><span class="sc">${n}</span></div>`;
  }).join("");
}
function renderLogicSeq(unitPhase) {
  const idx = LOGIC_STEP_OF[unitPhase] ?? -1;
  const stepCls = (i) => {
    const cross = i === 5;
    const hot = !cross && idx === i;
    const done = !cross && idx >= 0 && i < idx;
    return ["lx-step", hot ? "hot" : "", done ? "done" : "", cross ? "cross" : ""].join(" ");
  };
  const actor = (kind, text) => `<span class="lx-actor ${kind}">${esc(text)}</span>`;
  const io = (a, b) => `<div class="lx-io"><div class="io"><span>${esc(tr("输入", "input"))}</span><b>${esc(a)}</b></div>` +
    `<div class="io"><span>${esc(tr("输出", "output"))}</span><b>${esc(b)}</b></div></div>`;
  const steps = [
    `<div class="${stepCls(0)}"><div class="lx-n">01</div><div class="lx-card">
      <div class="lx-head"><b>${esc(tr("受理与根 Unit", "Intake and root unit"))}</b><span class="lx-actors">${actor("program", tr("程序 intake", "program intake"))}${actor("human", tr("人", "human"))}${actor("human", tr("外部", "external"))}${actor("model", tr("自主线", "autonomy"))}</span><span class="r">${esc(tr("无模型调用", "no model call"))}</span></div>
      <p>${esc(tr(
        "目标从控制台、CLI 或外部信箱进入成为 Topic：打标签、定来源与优先级（人 / 外部 = P0，管理者 = P2，自主 = P3；P0 在安全点让低优先 Topic 暂停，不强杀在飞会话）。Quad 是唯一引擎（unit.intake_cutover=true），legacy topic 明确拒绝、不假装执行。受理后建根 Unit（unit_kind=container），九态从 INIT 起步。",
        "A goal enters from the console, CLI or the external mailbox and becomes a Topic: tagged, assigned a source and priority (human / external = P0, manager = P2, autonomy = P3; P0 pauses lower-priority topics at safe points but never kills running sessions). Quad is the only engine (unit.intake_cutover=true); legacy topics are rejected explicitly rather than pretended to run. A root unit (unit_kind=container) is then created and starts in INIT."))}</p>
      ${io(tr("一句目标 / 来源 / 标签", "one goal / source / tags"), tr("Topic · 根 Unit(INIT) · 事件", "Topic · root Unit (INIT) · events"))}
    </div></div>`,
    `<div class="${stepCls(1)}"><div class="lx-n">02</div><div class="lx-card">
      <div class="lx-head"><b>${esc(tr("微观规划 C1", "Micro planning C1"))}</b><span class="lx-actors">${actor("program", tr("预算信封 / 证据包", "budget envelope / evidence pack"))}${actor("model", tr("planner", "planner"))}${actor("checker", "C1 " + tr("检查者", "checker"))}</span><span class="r">${esc(tr("默认 solo，能拆才拆", "solo by default; split only when it pays"))}</span></div>
      <p>${esc(tr(
        "根 Unit 先探索、再决定拆分：只有并行、上下文隔离或风险隔离的收益超过协调成本才拆（默认 solo）。C1 判微观计划：正向只允许先规划 explorer；父级反向整合 executor 的计划在子 Unit 交付后按真实产出动态生成。planner 可见预算信封与确定性证据包（工作区索引 / 测试 / 兄弟 spec / 失败史），子 Unit budget_share 合计 ≤ 0.85 并下沉为 calls / tokens / 时长配额。execution_mode=direct 时单会话探+写+自测，跳过 C2/C3 冗余审查，但必须有可执行 verify_commands（rubric-only 自动升 standard）。",
        "The root unit explores first and only then decides whether to split: split only when parallelism, context isolation or risk isolation outweighs coordination cost (solo by default). C1 judges the micro plan: initially it may only schedule explorer; the parent-side integration executor plan is generated dynamically from real child output once children deliver. The planner sees the budget envelope and a deterministic evidence pack (workspace index / tests / sibling specs / failure history); child budget_share sums to ≤ 0.85 and trickles down into calls / tokens / duration quotas. With execution_mode=direct a single session explores, writes and self-tests, skipping the redundant C2/C3 reviews, but it must have runnable verify_commands (rubric-only is raised to standard)."))}</p>
      ${io(tr("目标 + 预算信封 + 证据包", "goal + budget envelope + evidence pack"), tr("微观计划 · C1 裁决（explorer 任务 / 直接执行）", "micro plan · C1 verdict (explorer tasks / direct execution)"))}
    </div></div>`,
    `<div class="${stepCls(2)}"><div class="lx-n">03</div><div class="lx-card">
      <div class="lx-head"><b>${esc(tr("探索与 C2（只判前期探索）", "Exploration and C2 (early exploration only)"))}</b><span class="lx-actors">${actor("model", tr("explorer", "explorer"))}${actor("program", tr("容量准入", "capacity admission"))}${actor("checker", "C2 " + tr("检查者", "checker"))}</span><span class="r">${esc(tr("unknowns 要先经证据 confirm/revise", "unknowns need evidence confirm/revise first"))}</span></div>
      <p>${esc(tr(
        "explorer 在一个 Topic 一个项目级隔离工作区（<topics>/<topic>/workspace）里读代码、跑命令、收敛 unknowns；同阶段无依赖 task 默认并行，真实并发由 capacity 准入（内存 / CPU / API / 槽位）控制，没有实测样本时先放 1 路取样。C2 只判前期探索是否足以支撑下一步；若探索声明 unknowns 或输出 PLAN_CHANGE:，executor 计划必须先经证据 confirm/revise。",
        "explorer reads code, runs commands and resolves unknowns inside the per-topic project workspace (<topics>/<topic>/workspace). Independent tasks in the same stage run in parallel by default; real concurrency is gated by capacity admission (memory / CPU / API / slots), starting with one sampler when no measurement exists yet. C2 judges only whether early exploration is enough for the next step; if exploration declares unknowns or emits PLAN_CHANGE:, the executor plan must first pass evidence confirm/revise."))}</p>
      ${io(tr("微观计划 + 工作区证据", "micro plan + workspace evidence"), tr("探索结果 · unknowns · C2 裁决", "exploration result · unknowns · C2 verdict"))}
    </div></div>`,
    `<div class="${stepCls(3)}"><div class="lx-n">04</div><div class="lx-card">
      <div class="lx-head"><b>${esc(tr("聚合与拆分决策 C3 / C4", "Aggregation and split decision C3 / C4"))}</b><span class="lx-actors">${actor("model", tr("assembler", "assembler"))}${actor("checker", "C3 / C4 " + tr("检查者", "checker"))}</span><span class="r">${esc(tr("继续拆 / 转执行 / 收尾", "split / execute / wrap up"))}</span></div>
      <p>${esc(tr(
        "Unit 目录三分区：private 永不对外、forward_out 给摘要与细节、reverse_out 给 manifest 与产物，父节点持有 contracts/ 兄弟接口契约。子 Unit 交付后父级收产物并聚合（C3），C4 只判三件事：继续拆 / 转执行 / 收尾。Macro 拆分要求至少 2 个可独立交付的子目标；unit.dynamic_budget=true 时 max_total_units=0、max_depth=0 由真实 calls / tokens / 时长推导，不设固定树深。契约正向协商（ContractCR）上限 2 轮，升级到 v2 只精准刷新绑定旧版本的受影响分支；跨深度依赖支持经 LCA 的 contracts/exports/<key> 契约级提前发布，READY 即可提前消费。",
        "Each unit directory has three zones: private (never shared), forward_out (summary + details) and reverse_out (manifest + artifacts); the parent holds contracts/ for sibling interfaces. After children deliver, the parent collects and aggregates (C3), and C4 judges exactly three options: split more / move to execution / wrap up. A macro split requires at least 2 independently deliverable sub-goals; with unit.dynamic_budget=true, max_total_units=0 and max_depth=0 are derived from real calls / tokens / duration with no fixed tree depth. Forward contract negotiation (ContractCR) is capped at 2 rounds, and a v2 upgrade refreshes only affected branches bound to the old version; cross-depth dependencies can publish early at contract level via the LCA's contracts/exports/<key>, consumable once READY."))}</p>
      ${io(tr("子 Unit forward_out / reverse_out + 兄弟契约", "child forward_out / reverse_out + sibling contracts"), tr("C3 聚合裁决 + C4 决策（继续拆 / 转执行 / 收尾）", "C3 aggregation verdict + C4 decision (split / execute / wrap up)"))}
    </div></div>`,
    `<div class="${stepCls(4)}"><div class="lx-n">05</div><div class="lx-card">
      <div class="lx-head"><b>${esc(tr("执行 E1 与动态委派", "Execution E1 and dynamic delegation"))}</b><span class="lx-actors">${actor("program", tr("容量准入 / 验收 / 合并", "admission / verify / merge"))}${actor("model", tr("executor", "executor"))}${actor("checker", "E1 " + tr("检查者", "checker"))}</span><span class="r">${esc(tr("验绿才合入共享主线", "only green changes land on the mainline"))}</span></div>
      <p>${esc(tr(
        "同阶段无依赖 task 默认并行，写集 write_set 只是软分工建议：并行波内每个 task 用轻量临时 worktree / 分支乐观并发。程序执行 verify_commands（失败就让 executor 带着输出重做），E1 判执行产物，缺陷带 where / what / fix；隔离改动验绿才合入共享主线，验收失败不污染兄弟分支。合并先确定性 git merge，无冲突直接过并记录真实变更清单，真撞车由单元内汇总 Agent 解决。lead executor 可用 DELEGATION_JSON 动态追加子 Unit（允许单子节点、每波 ≤6、每 Unit ≤3 波），父级等待后恢复原任务整合。子 Unit 失败先局部隔离：健康兄弟继续，父级拿到 partial_delivery 后必须换策略重试（replaces_unit_id 替代退役旧分支）或显式降级，不能藏失败。",
        "Independent tasks in the same stage run in parallel by default; write_set is only a soft division hint, and each task in a parallel wave works optimistically on a lightweight temporary worktree / branch. The program runs verify_commands (on failure the executor redoes the work with the output) and E1 judges execution output with defects carrying where / what / fix; only verified changes land on the shared mainline so failed verification never pollutes sibling branches. Merging tries deterministic git merge first, fast-passes on no conflict and records the real change list; true collisions are resolved by the unit's assembly agent. The lead executor may append child units dynamically via DELEGATION_JSON (single child allowed, ≤6 per wave, ≤3 waves per unit), and the parent resumes its task afterwards. A failed child is isolated locally: healthy siblings continue, and the parent must retry with a different strategy (replaces_unit_id retires the old branch) or degrade explicitly after receiving partial_delivery, never hiding the failure."))}</p>
      ${io(tr("executor 计划 + 就绪队列", "executor plan + ready queue"), tr("验绿改动 · E1 裁决 · 合并清单", "verified changes · E1 verdict · merge manifest"))}
    </div></div>`,
    `<div class="${stepCls(5)}"><div class="lx-n">06</div><div class="lx-card">
      <div class="lx-head"><b>${esc(tr("打回、升级与树外治理（横切全阶段）", "Send-back, escalation and out-of-tree governance (cross-cutting)"))}</b><span class="lx-actors">${actor("program", tr("逐层打回 / 安全点", "layer-by-layer send-back / safe point"))}${actor("human", tr("树外 Topic Manager", "out-of-tree Topic Manager"))}</span><span class="r">${esc(tr("不跨层穿透", "never pierces layers"))}</span></div>
      <p>${esc(tr(
        "失败与返工有结构化缺陷与轮次上限（pipeline.max_rework / max_replan / max_handoffs 等面板值）。任意层父级通过 quad_rework.reject_child 严格逐层打回直接子节点，禁止跨层穿透，深层目标逐层传导；同指纹 / 超次触顶时在安全点暂停并唤醒树外 Topic Manager，连续两次相同 error_fingerprint 即软挂起分支，不直接判整棵树死刑，也不伪造成功。树外 Topic Manager 经 quad_intervention 指令队列在安全点执行 inject_directive / prune_and_replan / force_split / force_merge / arbitrate_contract；只有无解或全局预算熔断时才停机上报。",
        "Failures and rework carry structured defects and round caps (pipeline.max_rework / max_replan / max_handoffs and other panel values). Any parent sends work back strictly to its direct children via quad_rework.reject_child; piercing layers is forbidden and deeper goals propagate layer by layer. On repeated fingerprints or topping out, the branch pauses at a safe point and wakes the out-of-tree Topic Manager; two identical error_fingerprint values soft-suspend the branch instead of killing the whole tree or faking success. The Topic Manager executes inject_directive / prune_and_replan / force_split / force_merge / arbitrate_contract at safe points through the quad_intervention queue; only unresolvable cases or a global budget breaker stop and report."))}</p>
      ${io(tr("缺陷 / 升级单 / 契约僵局", "defects / escalations / contract impasse"), tr("打回票（直接子节点）· 干预指令 · 暂停或隔离", "send-back ticket (direct child) · intervention directive · pause or quarantine"))}
    </div></div>`,
    `<div class="${stepCls(6)}"><div class="lx-n">07</div><div class="lx-card">
      <div class="lx-head"><b>${esc(tr("根节点 F1 终审与交付", "Root F1 final review and delivery"))}</b><span class="lx-actors">${actor("program", "F1 " + tr("程序", "program"))}${actor("checker", tr("独立检查者", "independent checker"))}${actor("store", tr("deliverables 收口", "deliverables collect"))}</span><span class="r">${esc(tr("交付前唯一终审", "the only pre-delivery final review"))}</span></div>
      <p>${esc(tr(
        "根 Unit 收尾前做一次 F1 独立终审（standard / full 默认要求跨模型家族盲审，单家族明确降级并提高阈值）；不过则按缺陷归属严格逐层打回直接子节点（F1 打回触顶软挂起并通知 Topic Manager）。通过后根 Unit 终态 COMPLETED，deliverables.collect 把各 Unit phase3_aggregated/manifest.json 的产物收口到 ~/deliverables/<topic>/（files/units/<unit_id>/...）；外部来源同时写 delivery-outbox，按 reply_to 供原会话取回。有界重试 / 重规划后仍无进展 → 隔离归档，不伪造交付；读不到的数写 null 不写 0。",
        "Before the root unit finishes it gets one independent F1 final review (standard / full require cross-model-family blind review by default; a single family is explicitly flagged as degraded with a raised threshold). On failure, defects go back strictly layer by layer to direct children (topping out soft-suspends and notifies the Topic Manager). On pass the root unit ends COMPLETED and deliverables.collect gathers each unit's phase3_aggregated/manifest.json output under ~/deliverables/<topic>/ (files/units/<unit_id>/...); external sources also get delivery-outbox, retrievable by reply_to. When bounded retry / replanning still makes no progress, the branch is quarantined and archived, never faked as delivered; unreadable numbers are null, not 0."))}</p>
      ${io(tr("全部 Unit 的 forward_out / manifest · F1 裁决", "all unit forward_out / manifests · F1 verdict"), tr("completed · ~/deliverables/<topic>/ · delivery-outbox", "completed · ~/deliverables/<topic>/ · delivery-outbox"))}
    </div></div>`,
  ];
  $("#logic-seq").innerHTML = steps.join("");
}
function renderLogicLoops(rt) {
  const q = rt.quad_budget || {};
  if (q.error) {
    $("#logic-loops").innerHTML = `<div class="empty">${esc(tr("面板预算读取失败；不是零值。", "Panel budget unavailable; these are not zeros."))} ${esc(q.error)}</div>`;
    $("#logic-budget-note").textContent = tr("预算读取失败", "budget unavailable");
    return;
  }
  const num = (v) => v == null ? "?" : String(v);
  const dyn = q.dynamic_budget === true;
  const units = dyn && Number(q.max_total_units) === 0 ? tr("动态", "dynamic") : num(q.max_total_units);
  const depth = Number(q.max_depth) === 0 ? tr("动态", "dynamic") : num(q.max_depth);
  const loops = [
    [units, tr("个", "units"), tr("Unit 总数上限", "Unit cap"),
      dyn ? tr("unit.dynamic_budget=true：0 = 不设固定上限，由真实 calls / tokens / 时长推导",
        "unit.dynamic_budget=true: 0 means no fixed cap; derived from real calls / tokens / duration")
        : tr("固定上限：子 Unit budget_share 合计 ≤ 0.85，父级保留 ≥ 15%",
          "Fixed cap: child budget_share sums to ≤ 0.85, the parent keeps ≥ 15%")],
    [depth, tr("层", "levels"), tr("递归深度上限", "Depth cap"),
      Number(q.max_depth) === 0
        ? tr("unit.max_depth=0：不设固定树深，由动态预算决定拆到哪",
          "unit.max_depth=0: no fixed tree depth; dynamic budget decides how deep to split")
        : tr("unit.max_depth>0：硬上限，超过不再拆", "unit.max_depth>0: hard cap, no deeper splitting")],
    [num(q.max_rework), tr("轮", "rounds"), tr("返工上限", "Rework cap"),
      tr("pipeline.max_rework：检查者打回后允许返工几轮；触顶交树外 Topic Manager",
        "pipeline.max_rework: rework rounds allowed after a checker reject; topping out goes to the out-of-tree Topic Manager")],
    [`${num(q.max_replan)} / ${num(q.max_repair)}`, tr("重规划 / 修复", "replan / repair"), tr("两组预算", "Budget lanes"),
      tr(`pipeline.max_replan 次重规划 · unit.max_repair 次单元修复 · pipeline.max_handoffs=${num(q.max_handoffs)} 次交接`,
        `pipeline.max_replan replans · unit.max_repair unit repairs · pipeline.max_handoffs=${num(q.max_handoffs)} handoffs`)],
    [`${fmtK(q.topic_max_calls)} / ${fmtK(q.topic_max_tokens)}`, "calls / tokens", tr("单主题预算", "Per-topic budget"),
      tr(`unit.topic_max_calls / topic_max_tokens 软上限；超出禁止新委派 · 契约修订上限 ${num(q.contract_revision_cap)} 轮`,
        `unit.topic_max_calls / topic_max_tokens soft caps; no new delegation beyond them · contract revision cap ${num(q.contract_revision_cap)} rounds`)],
    [num(q.max_concurrent), tr("槽位", "slots"), tr("并发会话槽", "Concurrent session slots"),
      tr(`concurrency.max_concurrent（auto=自动推导）· flow.wave_concurrency=${num(q.wave_concurrency)} 是意愿值 · 实际受容量准入（内存 / CPU / API）收紧 · 自动重试 ≤ ${num(q.auto_retry_max)} 次`,
        `concurrency.max_concurrent (auto = derived) · flow.wave_concurrency=${num(q.wave_concurrency)} is a willingness value · capacity admission tightens it by memory / CPU / API · auto retry ≤ ${num(q.auto_retry_max)}`)],
  ];
  $("#logic-loops").innerHTML = loops.map(([v, u, l, d]) => {
    const vs = String(v == null ? "?" : v);
    return `<div class="lx-loop"><div class="lv"><b style="font-size:${vs.length > 5 ? 16 : 23}px">${esc(vs)}</b><span>${esc(u)}</span></div>
      <div class="ll">${esc(l)}</div><div class="ld">${esc(d)}</div></div>`;
  }).join("");
  $("#logic-budget-note").textContent = tr("面板现值 · config/limits.json",
    "live panel values · config/limits.json") + " · " + tr("动态预算 ", "dynamic budget ") + (dyn ? tr("开", "on") : tr("关", "off"));
}
function renderLogicMeta(rt) {
  const cur = rt.current || {}, model = ((rt.gateways || {}).model || {}).today || {};
  const auto = (rt.inputs || {}).autonomy || {};
  const up = (cur.quad && cur.quad.unit_phase) || "";
  const where = cur.name
    ? ((up ? phaseLabel(up) : phaseLabel(cur.phase || "")) + " · " + short(cur.name, 26))
    : tr("空闲", "idle");
  const autoTxt = auto.enabled === false ? tr("关", "off")
    : auto.enabled === true ? tr("开", "on") : tr("未知", "unknown");
  $("#logic-meta").innerHTML = [
    `<span class="chip-live">${esc(tr("唯一引擎", "only engine"))} <b>Quad</b> · ${esc(where)}</span>`,
    `<span class="chip-live">${esc(tr("在飞主题", "Open topics"))} <b>${rt.store ? (rt.store.open ?? "?") : "?"}</b></span>`,
    `<span class="chip-live">${esc(tr("自主", "Autonomy"))} <b>${esc(autoTxt)}</b></span>`,
    `<span class="chip-live">${esc(tr("今日模型调用", "Model calls today"))} <b>${model.calls == null ? "?" : esc(model.calls)}</b></span>`,
  ].join("");
}
function renderLogicTopicSelect(rt) {
  const rows = (rt.queue || []).slice();
  (rt.quarantined || []).forEach((q) => rows.push({ ...q, phase: "quarantined" }));
  if (state.logicTopic && !rows.some((x) => x.name === state.logicTopic))
    rows.unshift({ name: state.logicTopic, phase: "", origin: "", priority: 0 });
  if (!state.logicTopic) {
    const cur = (rt.current || {}).name;
    state.logicTopic = (cur && rows.some((x) => x.name === cur)) ? cur : ((rows[0] || {}).name || "");
  }
  const sel = $("#logic-topic");
  sel.innerHTML = rows.map((x) =>
    `<option value="${esc(x.name)}"${x.name === state.logicTopic ? " selected" : ""}>${esc(phaseLabel(x.phase || "?"))} · ${esc(short(x.name, 44))}</option>`).join("")
    || `<option value="">${esc(tr("没有在飞主题", "No open topics"))}</option>`;
}
function _quadTreeSummary(tree) {
  const nodes = [];
  const walk = (n) => { nodes.push(n); (n.children || []).forEach(walk); };
  walk(tree);
  const terminal = new Set(["COMPLETED", "FAILED"]);
  const inactive = new Set(["paused", "retired"]);
  return {
    total: nodes.length,
    completed: nodes.filter((n) => n.phase === "COMPLETED").length,
    failed: nodes.filter((n) => n.phase === "FAILED").length,
    active: nodes.filter((n) => !terminal.has(n.phase) && !inactive.has(n.control_state)).length,
    blocked: nodes.filter((n) => n.schedule_state === "blocked").length,
    nodes,
  };
}
function renderLogicLive(d, g) {
  const el = $("#logic-live");
  if (!d) {
    el.innerHTML = `<div class="lx-empty">${esc(state.logicTopic
      ? tr("正在读取当前进度…", "Loading current progress…")
      : tr("没有选中主题。系统此刻空闲，或所有目标都已结束。", "No topic selected. The system is idle, or every goal has finished."))}</div>`;
    return;
  }
  const quad = d.quad_tree ? _quadTreeSummary(d.quad_tree) : null;
  const eff = quad ? d.quad_tree.phase : effectivePhase(d, state.runtime);
  const idx = PHASES.indexOf(eff);
  const rail = quad
    ? `<div class="row" style="flex-wrap:wrap">${QUAD_PHASES.map((p) =>
        p === d.quad_tree.phase ? `<b>${phasePill(p)}</b>` : phasePill(p)).join("")}</div>`
    : PHASES.map((p, i) => {
        const st = d.phase === "closed" || i < idx ? "done" : i === idx ? "cur" : "";
        return `<div class="ms ${st}"><div class="md">${st === "done" ? "✓" : ""}</div><span>${esc(PHASE_CN[p] || p)}</span></div>`;
      }).join("");
  const ws = d.workstreams || [];
  const prog = {
    total: ws.length,
    ok: ws.filter((w) => w.state === "succeeded").length,
    inflight: ws.filter((w) => ["running", "verifying", "reviewing", "revising"].includes(w.state)).length,
    blocked: ws.filter((w) => ["blocked", "stalled"].includes(w.state)).length,
  };
  const reviews = (g && g.reviews) || [];
  const ROUND_CN = { discovery: "探索", discovering: "探索", plan: "规划", planning: "规划", execute: "执行", running: "执行", assembly: "汇总", assembling: "汇总", final: "终审", final_review: "终审" };
  const ROUND_EN = { discovery: "discovery", discovering: "discovery", plan: "planning", planning: "planning", execute: "execution", running: "execution", assembly: "assembly", assembling: "assembly", final: "final review", final_review: "final review" };
  const roundName = (k) => tr(ROUND_CN[k] || k, ROUND_EN[k] || ROUND_CN[k] || k);
  const WS_EN = { succeeded: "succeeded", running: "running", verifying: "verifying",
    reviewing: "reviewing", revising: "reworking", pending: "pending",
    blocked: "blocked", stalled: "stalled", cancelled: "cancelled" };
  const rounds = Object.entries(d.rounds || {}).filter(([k, n]) => n && ROUND_CN[k]);
  const wsRows = ws.slice(0, 6).map((w) => {
    const col = WS_ST[w.state] || _phaseColor(w.state);
    return `<div class="lx-ws"><span class="wid">${esc(w.id)}</span>
      <span class="wpart" title="${esc(w.part || "")}">${esc(w.agent)} · ${esc(short(w.part, 30))}</span>
      <span class="wst" style="color:${col}">${esc(tr(WS_CN[w.state] || w.state, WS_EN[w.state] || w.state))}${w.rounds ? " · " + esc(w.rounds) + esc(tr(" 轮", " rounds")) : ""}</span></div>`;
  }).join("");
  const reviewRows = reviews.map((r) =>
    `<div class="lx-kv"><span class="k">${esc(roundName(r.gate))}${esc(tr("审查", " review"))}</span><span class="v">${esc(r.count)}${esc(tr(" 次", "×"))} · ${esc(r.last_outcome || "?")}</span></div>`).join("");
  const paused = d.phase === "paused"
    ? `<div class="lx-next" style="background:rgba(var(--warn-rgb),.08);box-shadow:inset 0 0 0 1px rgba(var(--warn-rgb),.22)">
        <span style="color:var(--warn)">${esc(tr("暂停中", "Paused"))}</span><b>${esc(d.paused_by || tr("未知原因", "unknown reason"))}${d.paused_at_phase ? esc(tr(" · 停在 ", " · stopped at ")) + esc(tr(PHASE_CN[d.paused_at_phase] || d.paused_at_phase, roundName(d.paused_at_phase))) : ""}</b></div>`
    : d.phase === "failed"
      ? `<div class="lx-next" style="background:rgba(var(--bad-rgb),.07);box-shadow:inset 0 0 0 1px rgba(var(--bad-rgb),.2)">
        <span style="color:var(--bad)">${esc(tr("已判死", "Failed"))}</span><b>${esc(d.failed_at_phase ? tr("失败于 ", "failed at ") + roundName(d.failed_at_phase) : tr("等待人工", "waiting for a human"))} · ${esc(d.closed_reason || tr("无原因记录", "no reason recorded"))}</b></div>`
      : d.phase === "quarantined"
        ? `<div class="lx-next" style="background:rgba(var(--bad-rgb),.07);box-shadow:inset 0 0 0 1px rgba(var(--bad-rgb),.2)">
        <span style="color:var(--bad)">${esc(tr("已隔离", "Quarantined"))}</span><b>${esc(d.quarantine_reason || d.closed_reason || tr("原因未记录", "reason not recorded"))} · ${esc(tr("不占队列；人工明确重试才会回到流程", "not queued; only an explicit human retry returns it to the flow"))}</b></div>`
        : "";
  $("#logic-live-note").textContent = d.phase ? phaseLabel(d.phase) : "";
  el.innerHTML = `
    <div class="topic-meta">${phasePill(d.phase)}${originPill({ origin: d.origin, priority: d.priority })}
      <span class="faint mono-s">${esc(d.updated_at || "")}</span></div>
    <div class="topic-name" title="${esc(d.name)}">${esc(d.name)}</div>
    <div class="lx-mini-rail">${rail}</div>
    ${quad ? `<div class="lx-kv"><span class="k">${esc(tr("Unit 树", "Unit tree"))}</span><span class="v">${quad.completed}/${quad.total} ${esc(tr("完成", "completed"))} · ${quad.active} ${esc(tr("活动", "active"))}${quad.failed ? " · " + quad.failed + esc(tr(" 失败", " failed")) : ""}${quad.blocked ? " · " + quad.blocked + esc(tr(" 阻塞", " blocked")) : ""}</span></div>`
      : `<div class="lx-kv"><span class="k">${esc(tr("工作流", "Workflows"))}</span><span class="v">${prog.ok}/${prog.total} ${esc(tr("成功", "succeeded"))}${prog.inflight ? " · " + esc(prog.inflight) + esc(tr(" 在跑", " running")) : ""}${prog.blocked ? " · " + esc(prog.blocked) + esc(tr(" 阻塞", " blocked")) : ""}</span></div>`}
    <div class="lx-kv"><span class="k">${esc(tr("阶段轮数", "Phase rounds"))}</span><span class="v mono-s">${rounds.length ? rounds.map(([k, n]) => `${esc(roundName(k))} ${esc(n)}`).join(" · ") : esc(tr("暂无", "none"))}</span></div>
    <div class="lx-kv"><span class="k">${esc(tr("会话槽", "Sessions"))}</span><span class="v">${esc((d.sessions || []).length)} ${esc(tr("个 · 介入待处理 ", " · interventions pending "))}${esc((d.interventions || {}).pending || 0)}</span></div>
    ${reviewRows ? `<div class="lx-kv"><span class="k">${esc(tr("审查环", "Review loops"))}</span><span class="v">${esc(reviews.length)} ${esc(tr("个判位", "gates"))}</span></div>${reviewRows}` : ""}
    ${quad ? `<div style="margin-top:8px">${quad.nodes.slice(0, 6).map((n) => `<div class="lx-ws"><span class="wid">${esc(n.unit_id)}</span><span class="wpart" title="${esc(n.goal || "")}">${esc(short(n.goal || "", 30))}</span><span class="wst">${esc(phaseLabel(n.phase))} · ${esc(n.schedule_state || "")}</span></div>`).join("")}</div>`
      : wsRows ? `<div style="margin-top:8px">${wsRows}</div>` : `<div class="lx-empty" style="padding:12px 0">${esc(tr("规划还没拆出工作流", "Planning has not produced workstreams yet"))}</div>`}
    ${paused}
    <div class="lx-next"><span>${esc(tr("下一步", "Next"))}</span><b>${esc(LOGIC_NEXT[d.phase] ? tr(LOGIC_NEXT[d.phase][0], LOGIC_NEXT[d.phase][1]) : tr("等待状态更新", "waiting for the next update"))}</b></div>
    <div class="row" style="margin-top:10px"><button class="btn sm" onclick="openProject('${jsArg(d.name)}')">${esc(tr("在项目中打开 ›", "Open in Projects ›"))}</button>
      <span class="faint" style="font-size:11px">${esc(tr("节点、会话、证据与介入都在那边", "nodes, sessions, evidence and interventions live there"))}</span></div>`;
}
async function selectLogicTopic(name, quiet) {
  state.logicTopic = name || "";
  if (!name) { renderLogicLive(null); return; }
  if (!quiet) renderLogicLive(null);
  const q = encodeURIComponent(name);
  const [d, g] = await Promise.all([
    api("/api/console/topic?name=" + q).catch(() => null),
    api("/api/console/graph?name=" + q).catch(() => null),
  ]);
  if (state.logicTopic !== name) return;
  if (!d || !d.name) {
    $("#logic-live").innerHTML = `<div class="lx-empty">${esc(tr("打不开这个主题：", "Cannot open this topic: "))}${esc((d && d.why) || tr("未知", "unknown"))}</div>`;
    return;
  }
  state.logicDetail = d; state.logicGraph = g;
  if (state.runtime) {
    const eff = effectivePhase(d, state.runtime);
    const up = quadPhaseOf(d, state.runtime);
    renderLogicRail(state.runtime, up);
    renderLogicSeq(up);
    const cur = $("#logic-current");
    if (cur) cur.textContent = tr(
      `选中：${PHASE_CN[d.phase] || d.phase}${eff && eff !== d.phase ? " · 停在 " + (PHASE_CN[eff] || eff) : ""} · ${short(d.name, 26)}`,
      `Selected: ${phaseLabel(d.phase)}${eff && eff !== d.phase ? " · stopped at " + phaseLabel(eff) : ""} · ${short(d.name, 26)}`);
  }
  renderLogicLive(d, g);
}
function renderLogic(rt) {
  state.runtime = rt;
  const cur = rt.current || {};
  renderLogicMeta(rt);
  $("#logic-current").textContent = cur.phase
    ? tr(`当前：${PHASE_CN[cur.phase] || cur.phase} · ${short(cur.name || "", 34)}`,
         `Current: ${phaseLabel(cur.phase)} · ${short(cur.name || "", 34)}`)
    : tr("当前空闲", "Idle now");
  renderLogicTopicSelect(rt);
  if (state.logicDetail && state.logicDetail.name === state.logicTopic) {
    const eff = effectivePhase(state.logicDetail, rt);
    const up = quadPhaseOf(state.logicDetail, rt);
    renderLogicRail(rt, up);
    renderLogicSeq(up);
    const cur = $("#logic-current");
    if (cur) cur.textContent = tr(
      `选中：${PHASE_CN[state.logicDetail.phase] || state.logicDetail.phase}${eff && eff !== state.logicDetail.phase ? " · 停在 " + (PHASE_CN[eff] || eff) : ""} · ${short(state.logicDetail.name, 26)}`,
      `Selected: ${phaseLabel(state.logicDetail.phase)}${eff && eff !== state.logicDetail.phase ? " · stopped at " + phaseLabel(eff) : ""} · ${short(state.logicDetail.name, 26)}`);
    renderLogicLive(state.logicDetail, state.logicGraph);
    selectLogicTopic(state.logicTopic, true);   // 活字段静默刷新，不清空面板
  } else {
    const up = quadPhaseOf(null, rt);
    renderLogicRail(rt, up);
    renderLogicSeq(up);
    if (state.logicTopic) selectLogicTopic(state.logicTopic);
    else renderLogicLive(null);
  }
  renderLogicLoops(rt);
}

function topoGo(phase) {
  const att = String(phase || "").split(",").some((p) => ["paused", "failed", "quarantined"].includes(p));
  const want = att ? "attention" : "live";
  state.projectFilter = want;
  $$("#proj-filter button").forEach((b) => b.classList.toggle("on", b.dataset.f === want));
  setTab("topology");
}

function openProject(name) {
  const n = normTopicName(name);
  if (!n) return;
  state.project = n;
  state.projectSel = null;
  state.projectFilter = "all";
  state.scrolledProject = "";
  state.treeAnimate = true;
  $$("#proj-filter button").forEach((b) => b.classList.toggle("on", b.dataset.f === "all"));
  if ($("#tree-drawer").classList.contains("on")) closeTreeDrawer();
  setTab("topology");
}

// ── 命令面板：Ctrl/⌘ K ─────────────────────────────────────
const PALETTE_PAGES = [
  ["overview", "总览", "系统状态、待办与在飞主题", "01"],
  ["topology", "项目", "按项目查看真实 agent 拓扑", "02"],
  ["deliverables", "交付物", "查看每个项目的最终结果与产物", "03"],
  ["outbox", "回执", "外部投递回执：待发/已送达/失败/死信与最近记录", "04"],
  ["topics", "全部主题", "全部主题表 · 队列控制", "05"],
  ["events", "事件", "全部账本事件 · 按来源筛选", "06"],
  ["diagnostics", "诊断", "系统体检、证据链与项目追踪", "07"],
  ["agents", "执行者", "本机 CLI agent、内建角色名册、后端类型、沙箱与 MCP", "08"],
  ["swarm", "Swarm 面", "gate / 工具审批 / A2A / Orca / guardrail 只读投影", "09"],
  ["logic", "运行逻辑", "Unit 九态阶段轨、调用顺序与 Quad 预算", "10"],
  ["sysgraph", "运行时架构", "进程、端口与通道", "11"],
  ["architecture", "代码分层", "分层、角色与入口闭合", "12"],
  ["settings", "设置", "预算、节律与自主开关", "13"]
];
const PALETTE = { items: [], idx: 0 };
const _phaseRank = (p) => ["paused", "failed", "quarantined"].includes(p) ? 0
  : TREE_LIVE.includes(p) ? 1 : p === "closed" ? 2 : 3;
function _paletteGroups(q) {
  const s = String(q || "").trim().toLowerCase();
  const hit = (t) => !s || String(t || "").toLowerCase().includes(s);
  const pages = PALETTE_PAGES.filter(([, label, sub]) => hit(label + " " + sub))
    .map(([tab, label, sub, ico]) => ({ type: "page", tab, label, sub, ico, meta: "PAGE" }));
  let projects = (state.topics || [])
    .filter((t) => hit(t.name + " " + (t.goal || "") + " " + (t.origin || "")))
    .sort((a, b) => _phaseRank(a.phase) - _phaseRank(b.phase)
      || String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  if (!s) projects = projects.slice(0, 8);
  const projectItems = projects.map((t) => ({
    type: "project", name: t.name,
    label: t.name, sub: t.goal || "没有目标描述",
    ico: "P", meta: PHASE_CN[t.phase] || t.phase || "项目"
  }));
  const actions = [
    { type: "action", action: "new", label: "提交新目标", sub: "人提交 · P0 最高优先", ico: "+", meta: "ACTION" },
    { type: "action", action: "refresh", label: "刷新数据", sub: "立即拉取最新状态", ico: "↻", meta: "ACTION" },
    { type: "action", action: "theme", sub: "只影响当前浏览器", ico: "◐", meta: "ACTION",
      label: "切换" + (document.documentElement.dataset.theme === "light" ? "深色" : "浅色") }
  ].filter((a) => hit(a.label + " " + a.sub));
  return [
    { label: "页面", items: pages },
    { label: "项目", items: projectItems },
    { label: "动作", items: actions }
  ];
}
function renderPalette(q) {
  const groups = _paletteGroups(q);
  const items = [];
  let html = "";
  groups.forEach((g) => {
    if (!g.items.length) return;
    html += `<div class="palette-group">${esc(g.label)}</div>`;
    g.items.forEach((it) => {
      const i = items.length;
      items.push(it);
      html += `<button type="button" class="palette-item" data-i="${i}">
        <span class="palette-ico">${esc(it.ico)}</span>
        <span class="palette-txt"><b>${esc(it.label)}</b><span>${esc(it.sub)}</span></span>
        <span class="palette-meta">${esc(it.meta)}</span></button>`;
    });
  });
  PALETTE.items = items;
  PALETTE.idx = 0;
  const box = $("#palette-list");
  box.innerHTML = html || `<div class="palette-empty">没有匹配项</div>`;
  const first = box.querySelector(".palette-item");
  if (first) first.classList.add("on");
  box.scrollTop = 0;
}
function _paletteMark(i) {
  const n = PALETTE.items.length;
  if (!n) return;
  PALETTE.idx = (i + n) % n;
  $$("#palette-list .palette-item").forEach((el, j) => el.classList.toggle("on", j === PALETTE.idx));
  const el = $(`#palette-list .palette-item[data-i="${PALETTE.idx}"]`);
  if (el) el.scrollIntoView({ block: "nearest" });
}
function openPalette() {
  const p = $("#palette");
  if (!p) return;
  if (!p.hidden) { closePalette(); return; }
  p.hidden = false;
  p.classList.remove("on");
  $("#palette-q").value = "";
  renderPalette("");
  openOverlay(p, $("#palette-q"));
  requestAnimationFrame(() => p.classList.add("on"));
}
function closePalette() {
  const p = $("#palette");
  if (!p || p.hidden) return;
  p.classList.remove("on");
  closeOverlay(p);
  setTimeout(() => { p.hidden = true; }, 180);
}
function paletteRun(i) {
  const it = PALETTE.items[i];
  if (!it) return;
  closePalette();
  if (it.type === "page") {
    clearTopicHash();
    setTab(it.tab);
  } else if (it.type === "project") {
    openProject(it.name);
  } else if (it.action === "new") {
    const b = $("#btn-new"); if (b) b.click();
  } else if (it.action === "refresh") {
    refreshAll(true);
    toast("已刷新", "ok");
  } else if (it.action === "theme") {
    applyTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light", true);
  }
}

// ── 项目树：按项目生长的真实拓扑 ─────────────────────────────
// 阶段轨是参考；这棵树只画账本里真的走过的分支。节点/边都带 session_keys，
// 点它们打开右侧抽屉：完整会话记录 + 事件证据 + 人介入。
const TREE_W = { topic: 200, agent: 164, phase: 180, wave: 112,
  workstream: 200, verify: 140, review: 168, exception: 200, empty: 180 };
const TREE_H = { topic: 66, agent: 64, phase: 56, wave: 44,
  workstream: 64, verify: 48, review: 50, exception: 60, empty: 44 };
const TREE_KIND = { topic: "var(--accent)", agent: "var(--accent)",
  phase: "var(--c-indigo)", wave: "var(--faint)", workstream: "var(--c-blue)",
  verify: "var(--c-teal)", review: "var(--warn)", exception: "var(--bad)",
  empty: "var(--faint)" };
const TREE_ROLE = { manager: "var(--pm)", explorer: "var(--c-indigo)",
  planner: "var(--c-blue)", executor: "var(--c-teal)",
  checker: "var(--warn)", assembler: "var(--ok)" };
const TREE_STATE = { done: "var(--ok)", current: "var(--accent)",
  pending: "var(--dim)", warn: "var(--warn)", bad: "var(--bad)",
  closed: "var(--ok)", paused: "var(--warn)", failed: "var(--bad)",
  quarantined: "var(--bad)", succeeded: "var(--ok)", running: "var(--accent)",
  verifying: "var(--accent)", reviewing: "var(--accent)",
  revising: "var(--accent)", blocked: "var(--bad)", stalled: "var(--warn)",
  cancelled: "var(--faint)", legacy: "var(--dim)" };
const TREE_KIND_CN = { topic: "项目", agent: "Agent", phase: "阶段",
  wave: "波次", workstream: "工作流", verify: "验收", review: "审查",
  exception: "异常", empty: "账本" };
const TREE_KIND_EN = { topic: "Project", agent: "Agent", phase: "Stage",
  wave: "Wave", workstream: "Workstream", verify: "Verify", review: "Review",
  exception: "Exception", empty: "Ledger" };
const TREE_LIVE = ["received", "tagged", "discovering", "planning",
  "dispatched", "running", "assembling", "merging", "final_review"];

function _treeSize(n) {
  // 折叠的检查者徽标占节点底部一行（renderProjectTree 把 review 子节点收进
  // n.reviews）——高度在这里补齐，布局与绘制共用同一个尺寸函数。
  const extra = (n.reviews && n.reviews.length) ? n.reviews.length * 19 + 6 : 0;
  return [TREE_W[n.kind] || 190, (TREE_H[n.kind] || 54) + extra];
}
// （_treeMeasure/_treePlace 已删：管线布局按阶段分列放置节点，
// 不再按树深递归——2026-11-12。_treeSize 仍是布局与绘制的共用尺寸。）
function _treeFind(n, id) {
  if (n.id === id) return n;
  for (const c of [...(n.children || []), ...(n.reviews || [])]) {
    const hit = _treeFind(c, id);
    if (hit) return hit;
  }
  return null;
}
function _treeParent(id) {
  if (!state.projectTree) return null;
  let parent = null;
  _treeWalk(state.projectTree.tree, (n) => {
    if ((n.children || []).some((c) => c.id === id)
      || (n.reviews || []).some((c) => c.id === id)) parent = n;
  });
  return parent;
}
function _treeWalk(n, fn) {
  fn(n);
  (n.children || []).forEach((c) => _treeWalk(c, fn));
  (n.reviews || []).forEach((c) => _treeWalk(c, fn));
}
function _treeColor(n) { return TREE_STATE[n.state] || "var(--dim)"; }

const PROJECT_TREE_INFLIGHT = new Map();
async function loadProjectTree() {
  if (!state.topics || !state.topics.length) await loadTopics();
  if (state.topicError && !state.topicsLoaded) {
    const error = `<div class="empty">${esc(tr("主题总账读取失败；无法判断是否有项目。", "Theme ledger unavailable; project presence is unknown."))}</div>`;
    $("#pj-head").innerHTML = error;
    $("#pj-rail").innerHTML = "";
    $("#pj-tree").innerHTML = error;
    $("#pj-legacy-tree-card").hidden = true;
    state.projectRailSig = state.projectTreeSig = state.quadTreeSig = "";
    const bbCard = $("#pj-bb-card"); if (bbCard) bbCard.hidden = true;
    return;
  }
  const list = state.topics || [];
  renderProjectList(list);
  // 深链恢复：#p=名字 指向的项目在账本里才采用，否则回落自动挑选。
  const hm = (location.hash || "").match(/^#p=(.+)$/);
  if (hm) {
    const want = safeDecode(hm[1]);
    if (want && list.some((t) => t.name === want) && state.project !== want) {
      state.project = want;
      state.projectSel = null;
      state.scrolledProject = "";
      state.treeAnimate = true;
    }
  }
  if (!state.project || !list.some((t) => t.name === state.project)) {
    const live = list.filter((t) => TREE_LIVE.includes(t.phase));
    const pick = live.find((t) => t.priority === 0) || live[0] || list[0];
    state.project = pick ? pick.name : "";
    state.projectSel = null;
    state.scrolledProject = "";
    state.treeAnimate = true;
    renderProjectList(list);
    // 深链指向的项目已不在账本（被删/改名）：清掉陈旧 hash——URL 必须
    // 与所见一致，挂着死链接是另一种说谎。
    if (hm) {
      try { history.replaceState(null, "", location.pathname + location.search); } catch (e) { /* 忽略 */ }
    }
  }
  if (!state.project) {
    $("#pj-head").innerHTML = '<div class="empty"><b>还没有项目</b>提交一个目标或等自主立项</div>';
    $("#pj-rail").innerHTML = "";
    $("#pj-tree").innerHTML = '<div class="empty">没有项目</div>';
    const bbCard = $("#pj-bb-card"); if (bbCard) bbCard.hidden = true;
    state.projectRailSig = state.projectTreeSig = state.quadTreeSig = "";
    return;
  }
  _loadFold();
  const q = encodeURIComponent(state.project);
  if (PROJECT_TREE_INFLIGHT.has(q)) return PROJECT_TREE_INFLIGHT.get(q);
  const req = ++state.projectReq;
  const run = (async () => {
    // 黑板是低频资产，60s 内复用；项目树仍随轮询刷新。
    const bbFresh = state.bbFor === state.project
      && (Date.now() - (state.bbAt || 0)) < 60000
      && !(state.bbData && state.bbData.__fetch_error);
    const [tree, detail, bb] = await Promise.all([
      api("/api/console/project_tree?name=" + q),
      api("/api/console/topic?name=" + q),
      bbFresh ? Promise.resolve(null)
        : api("/api/console/blackboard?name=" + q).catch(() => ({ __fetch_error: true })),
    ]);
    if (req !== state.projectReq) return;
    if (!tree || !tree.tree) {
      $("#pj-head").innerHTML = `<div class="empty">读不到项目树：${esc((tree && tree.why) || "未知")}</div>`;
      return;
    }
    state.projectTree = tree;
    state.projectDetail = detail;
    state.quadTree = detail && detail.quad_tree ? detail.quad_tree : null;
    if (bb) { state.bbData = bb; state.bbFor = state.project; state.bbAt = Date.now(); }
    renderProjectHead(tree, detail);
    renderProjectBlackboard();
    renderProjectDelivery(detail);
    const isQuad = detail && detail.engine_version === "quad_step_v1" && detail.quad_tree;
    $("#pj-quad-card").hidden = !isQuad;
    $("#pj-legacy-tree-card").hidden = !!isQuad;
    if (isQuad) {
      renderQuadTree(detail.quad_tree);
      const selectedUnit = state.projectSel && state.projectSel.type === "quad"
        ? state.projectSel.node.unit_id : "";
      if (selectedUnit) openQuadUnit(selectedUnit, { preserve: true });
    } else {
      renderProjectRail(tree);
      renderProjectTree(tree);
    }
    if (state.pendingTreeTab) {
      state.treeTab = ["sessions", "events", "intervene"].includes(state.pendingTreeTab)
        ? state.pendingTreeTab : "sessions";
      state.pendingTreeTab = "";
    }
    if (state.pendingEdge) {
      const id = state.pendingEdge;
      state.pendingEdge = "";
      openTreeEdge(id);
    } else if (state.pendingNode) {
      const id = state.pendingNode;
      state.pendingNode = "";
      openTreeNode(id);
    }
    if (state.projectSel && !$("#tree-drawer").classList.contains("on")) renderTreeDrawer();
  })();
  PROJECT_TREE_INFLIGHT.set(q, run);
  try { return await run; }
  finally { if (PROJECT_TREE_INFLIGHT.get(q) === run) PROJECT_TREE_INFLIGHT.delete(q); }
}

function renderProjectList(list) {
  const sig = sigHash([list, state.projectFilter, state.projectQuery, state.project,
    state.topicError, state.topicsLoaded, state.lang]);
  if (sig === state.projectListSig) return;
  state.projectListSig = sig;
  if (state.topicError && !state.topicsLoaded) {
    $("#proj-count").textContent = tr("读取失败", "Unavailable");
    $("#proj-list").innerHTML = `<div class="pj-empty">${esc(tr(
      "主题列表读取失败；不是没有项目。",
      "Theme list unavailable; this does not mean there are no projects."))}</div>`;
    return;
  }
  const f = state.projectFilter || "live";
  const q = (state.projectQuery || "").trim().toLowerCase();
  const att = ["paused", "failed", "quarantined"];
  const rows = list.filter((t) => {
    if (f === "all") return true;
    if (f === "live") return TREE_LIVE.includes(t.phase);
    if (f === "attention") return att.includes(t.phase);
    return t.phase === "closed";
  }).filter((t) => !q || `${t.name || ""} ${t.goal || ""} ${t.origin || ""}`.toLowerCase().includes(q)
  ).sort((a, b) => {
    const rank = (p) => att.includes(p) ? 0 : TREE_LIVE.includes(p) ? 1 : p === "closed" ? 2 : 3;
    return rank(a.phase) - rank(b.phase)
      || String(b.updated_at || "").localeCompare(String(a.updated_at || ""));
  });
  $("#proj-count").textContent = `${rows.length}/${list.length}${state.topicError ? tr(" · 旧快照", " · stale") : ""}`;
  replaceHTML($("#proj-list"), rows.map((t) => {
    const ws = t.workstreams || {};
    const pct = ws.total ? Math.round(ws.succeeded * 100 / ws.total) : 0;
    return `<button class="pj${t.name === state.project ? " on" : ""}" onclick="selectProject('${jsArg(t.name)}')" title="${esc(t.name)} — ${esc(t.goal)}">
      <span class="pn"><b>${esc(t.name)}</b></span>
      <span class="ps">${phasePill(t.phase)}${_autoRetryMeta(t)}${(Number(t.depth) || 0) > 0 ? `<span class="pill" style="color:var(--c-teal)" title="递归深度">D${t.depth}</span>` : ""}<span class="faint mono-s">${esc(when(t.updated_at))}</span></span>
      ${ws.total ? `<span class="pb"><i class="${ws.succeeded === ws.total ? "done" : ""}" style="width:${pct}%"></i></span>` : ""}
    </button>`;
  }).join("") || `<div class="pj-empty">${q ? "没有匹配的项目" : "这个筛选下没有项目"}</div>`);
  const box = $("#proj-list"), active = $("#proj-list .pj.on");
  if (box && active && state.scrolledProject !== state.project) {
    const top = active.offsetTop - box.offsetTop;
    if (top < box.scrollTop) box.scrollTop = top;
    else if (top + active.offsetHeight > box.scrollTop + box.clientHeight)
      box.scrollTop = top + active.offsetHeight - box.clientHeight;
    state.scrolledProject = state.project;
  } else if (box && !active) {
    box.scrollTop = 0;
    state.scrolledProject = "";
  }
}

function selectProject(name) {
  if (!name) return;
  state.project = name;
  state.projectSel = null;
  state.quadSelected = ""; state.quadUnitDetail = null; state.quadTree = null;
  state.scrolledProject = "";
  state.treeAnimate = true;
  closeTreeDrawer();
  // 深链：项目选择写进 hash（#p=名字）——浏览器后退可回上一个项目，
  // 链接可分享。hashchange 由下方监听器消费，同值自幂等。
  const want = "#p=" + encodeURIComponent(name);
  if (location.hash !== want) {
    try { location.hash = want; } catch (e) { /* 隐私模式：hash 不可写就跳过 */ }
  }
  renderProjectList(state.topics || []);
  loadProjectTree();
}

// 项目头部的队列控制：提前/复原/放回三个控制面动作在这里落地——
// 它就是"这个项目现在怎么办"的地方，不要求人先回主题表。
function _treeQueueControls(t) {
  const out = [];
  const boostable = t.priority === 0 && TREE_LIVE.includes(t.phase)
    && !["closed", "failed", "legacy", "paused", "quarantined"].includes(t.phase);
  if (boostable) {
    out.push(t.queue_boost
      ? `<button class="btn sm" title="恢复先进先出" onclick="act({action:'deprioritize',topic:'${jsArg(t.name)}'})">↺ 复原</button>`
      : `<button class="btn sm" title="提前到同优先级队首" onclick="act({action:'prioritize',topic:'${jsArg(t.name)}'})">↑ 提前</button>`);
  }
  if (t.phase === "quarantined") {
    // 隔离放回与 CLI needs-human recover 同源（CAS+审计）；failed
    // 没有一键放回路径（intake.retry 一律拒绝），不给假按钮。
    out.push(`<button class="btn sm primary" title="人工明确放回流程" onclick="nhDo('recover','${jsArg(t.name)}')">放回</button>`);
  }
  // topic 级 pause/resume 只对非 Quad 成立（Quad 在 Unit 上暂停，
  // 服务端对 Quad topic 明确拒绝）；close 对所有未终态成立。
  // 以前这三个 op 只有 API 没有按钮，人工终止/暂停只能敲 CLI。
  const isQuad = t.engine_version === "quad_step_v1";
  if (!isQuad && TREE_LIVE.includes(t.phase) && t.phase !== "paused")
    out.push(`<button class="btn sm" title="人工暂停该主题" onclick="act({action:'pause',topic:'${jsArg(t.name)}'})">暂停</button>`);
  if (!isQuad && t.phase === "paused")
    out.push(`<button class="btn sm primary" title="恢复到暂停前阶段" onclick="act({action:'resume',topic:'${jsArg(t.name)}'})">恢复</button>`);
  if (!["closed", "legacy"].includes(t.phase))
    out.push(`<button class="btn sm" title="人工终止并收口交付" onclick="closeTopic('${jsArg(t.name)}')">终止</button>`);
  return out.join("");
}
async function closeTopic(name) {
  if (!confirm(`终止主题「${name}」？将按 cancelled 收口并生成交付回执，不可撤销。`)) return;
  await act({ action: "close", topic: name, reason: "人工终止（控制台）" });
}
// Quad 未决议升级的人工决议：reopen 必须带证据（服务端校验），
// keep_failed 保留失败。expected_rev/epoch 用详情里的 Unit 本体
// 做 CAS——页面过期时服务端冲突拒绝，不盲决议。
async function resolveEscalation(unitId, escalationId, decision, rev, epoch) {
  const reason = prompt(decision === "reopen"
    ? "重开理由（必填）：说明为什么现在能继续"
    : "保留失败理由（必填）");
  if (!reason) return;
  let evidence = [];
  if (decision === "reopen") {
    const ev = prompt("证据（必填，逗号分隔的路径/引用）");
    if (!ev) return;
    evidence = ev.split(",").map((s) => s.trim()).filter(Boolean);
  }
  await act({ action: "quad_escalation_resolve", topic: state.project,
    unit_id: unitId, escalation_id: escalationId, decision,
    request_id: "web-" + Date.now(), expected_rev: rev,
    expected_epoch: epoch, reason, evidence });
}
// 递归三角单元 meta pills（B0b 字段；全部默认值时什么都不渲染——
// 今天视觉零变化，递归引擎 B2 接线后自动点亮，不用再改前端）。
function _unitMeta(t) {
  const out = [];
  const n = (v) => Number(v) || 0;
  if (n(t.depth) > 0) out.push(`<span class="pill" title="递归深度（根=0）">深度 D${n(t.depth)}</span>`);
  if ((t.children || []).length) out.push(`<span class="pill" title="子容器（递归子 Topic）">${t.children.length} 子容器</span>`);
  if (t.control_state && t.control_state !== "active")
    out.push(`<span class="pill" style="color:${t.control_state === "paused" ? "var(--warn)" : "var(--bad)"}" title="控制态（正交于阶段）">控制态 ${esc(t.control_state)}</span>`);
  if (t.terminal_outcome)
    out.push(`<span class="pill" style="color:${t.terminal_outcome === "succeeded" ? "var(--ok)" : t.terminal_outcome === "partial" ? "var(--warn)" : "var(--bad)"}" title="终局判定">${esc(t.terminal_outcome)}</span>`);
  if (t.budget_state && t.budget_state !== "ok") {
    // suspended 是 72h 倒计时（B3 budget_tick 起有 suspend_ts）：挂起多久
    // 一眼可见——离整树 quarantine 还剩多少，不该靠心算。
    const susH = t.budget_state === "suspended" && Number(t.suspend_ts) > 0
      ? Math.max(0.1, Math.round((Date.now() / 1000 - t.suspend_ts) / 360) / 10) : 0;
    out.push(`<span class="pill" style="color:${t.budget_state === "soft" ? "var(--warn)" : "var(--bad)"}" title="根预算闸（soft=停建新单元，suspended=全面停派；72h 未恢复→整树隔离）">预算 ${esc(t.budget_state)}${susH ? ` · ${susH}h/72h` : ""}</span>`);
  }
  if (n(t.escalation_round) > 0 || n(t.repair_round) > 0)
    out.push(`<span class="pill" title="升级轮=重规划 · 修复轮=容器级">升级 ${n(t.escalation_round)} · 修复 ${n(t.repair_round)}</span>`);
  if (n(t.skeleton_version) > 0) out.push(`<span class="pill" title="骨架层契约版本">骨架 v${n(t.skeleton_version)}</span>`);
  if ((t.degraded || []).length) out.push(`<span class="pill" style="color:var(--warn)" title="降级标记：${esc((t.degraded || []).join("、"))}">降级 ${t.degraded.length}</span>`);
  if (n(t.roster_count) > 0) out.push(`<span class="pill" title="join roster：容器聚合时的统一单元集">${n(t.roster_count)} 单元</span>`);
  return out.join("");
}
function _autoRetryMeta(t) {
  if (t.phase !== "failed") return "";
  const retries = Number(t.auto_retries) || 0;
  const backoff = Number(t.auto_backoff_s) || 0;
  if (!retries && !backoff) return "";
  const at = Number(t.auto_retry_at_ts) || 0;
  const left = at ? Math.max(0, Math.ceil(at - Date.now() / 1000)) : 0;
  const wait = left >= 3600 ? `${Math.ceil(left / 3600)}h`
    : left >= 60 ? `${Math.ceil(left / 60)}m` : `${left}s`;
  const text = `自动重试 ${retries} 次 · ${left > 0 ? `冷却 ${wait}` : "退避到期"}`;
  const title = `自动重试 ${retries} 次 · 退避 ${backoff}s`
    + (at ? ` · 最早 ${new Date(at * 1000).toLocaleString()}` : "");
  return `<span class="pill" style="color:var(--warn)" title="${esc(title)}">${esc(text)}</span>`;
}
// 账本读不到的子容器计数：容器声明了它但账本缺失——异常要计数点名。
function _missingChildPill(tree) {
  const n = (tree.child_units || []).filter((c) => c.missing).length;
  return n ? `<span class="pill" style="color:var(--bad)" title="${esc(tr("容器声明了这些子容器，但它们的账本读不到", "declared children with unreadable ledgers"))}">⚠ 子容器异常 ${n}</span>` : "";
}
function renderProjectHead(tree, detail) {
  const t = tree.topic || {};
  const wss = (detail && detail.workstreams) || [];
  const ok = wss.filter((w) => w.state === "succeeded").length;
  const isBudgetPause = t.paused_by === "flow:budget";
  const reason = t.phase === "quarantined" ? t.quarantine_reason
    : t.phase === "failed" ? t.closed_reason
      : t.phase === "paused" && isBudgetPause ? "预算闸挂起（budget_tick：超上限全面停派）"
        : t.phase === "paused" ? t.paused_by : "";
  const next = t.phase === "closed" ? "已交付"
    : t.phase === "quarantined" ? "隔离：不占队列，人工明确重试才回到流程"
      : t.phase === "failed" ? "判死：等自动重试或人工放回"
        : t.phase === "paused" && isBudgetPause ? "预算挂起不会自动恢复——需提额或人工恢复；挂起超 72h 将整树隔离"
          : t.phase === "paused" ? "暂停：人工恢复或冷却后自动恢复"
            : "推进器按状态机继续推进";
  const active = [];
  _treeWalk(tree.tree, (n) => {
    if (n.kind === "agent" && n.state === "current") active.push(n.title);
  });
  const now = active.length ? active.join(" · ")
    : t.phase === "closed" ? "已交付"
      : t.phase === "paused" && t.paused_by === "flow:budget" ? "预算闸挂起，等待提额或人工恢复"
        : t.phase === "paused" ? "已暂停，等待人工或冷却恢复"
          : t.phase === "failed" ? "已判死，等待重试或人工放回"
            : t.phase === "quarantined" ? "已隔离，需人工明确重试"
              : "等待下一跳";
  // 一眼判断"卡没卡"：NOW 行右侧给阻塞汇总（谁被卡住），零阻塞不渲染——
  // 判断"系统健康"不该需要逐个点开工作流。
  const blockedWss = wss.filter((w) => ["blocked", "stalled"].includes(w.state));
  const blockedHtml = blockedWss.length
    ? `<span class="pj-blocked" title="${esc(tr("阻塞/停滞的工作流", "blocked / stalled workstreams"))}">${esc(tr("阻塞", "Blocked"))} ${blockedWss.length} · ${esc(short(blockedWss.map((w) => w.id).join("、"), 46))}</span>`
    : "";
  $("#pj-head").innerHTML = `
    <div class="row" style="justify-content:space-between;align-items:flex-start">
      <div style="flex:1;min-width:0"><div class="dh-k" style="font:600 10px var(--mono);letter-spacing:.1em;color:var(--faint)">PROJECT</div>
        <h1>${esc(t.name || tree.name)}</h1>
        <div class="goal">${esc(t.goal || "")}</div></div>
    </div>
    <div class="meta">${phasePill(t.phase)}${originPill({ origin: t.origin, priority: t.priority })}${_unitMeta(t)}${_autoRetryMeta(t)}${_missingChildPill(tree)}
      <span class="pill">${esc(wss.length ? `${ok}/${wss.length} 工作流成功` : "尚未分解")}</span>
      <span class="faint mono-s">${esc(t.updated_at || "")}</span>${_treeQueueControls(t)}</div>
    ${state.topicError ? `<div class="note" style="color:var(--bad)">${esc(tr("项目清单读取失败；以下显示上次成功快照。", "Project list read failed; showing the last successful snapshot."))}</div>` : ""}
    <div class="pj-now"><span>NOW</span><b>${esc(now)}</b>${blockedHtml}</div>
    ${reason ? `<div class="note" style="color:var(--bad)">${esc(t.phase === "quarantined" ? "隔离原因：" : "原因：")}${esc(reason)}</div>` : ""}
    <div class="note">${esc(next)}</div>`;
}

// ── 交付物：一个项目一个文件夹 ───────────────────────────────
// 数据来自 GET /api/console/delivery（~/deliverables/<topic>/），文件内容走
// /api/console/delivery_file（文本内联 / 其它附件）。只在已结束后出现。
const DLV_TEXT = /\.(md|txt|json|jsonl|py|sh|toml|ya?ml|csv|html?|css|js|ts|xml|ini|cfg|log)$/i;
const DLV_IMG = /\.(png|jpe?g|gif|webp)$/i;
function _dlvIsText(p) { return DLV_TEXT.test(String(p || "")) || /(^|\/)README$/.test(p); }
function _dlvIsImg(p) { return DLV_IMG.test(String(p || "")); }
function _dlvUrlFor(topic, path, download) {
  return "/api/console/delivery_file?name=" + encodeURIComponent(topic)
    + "&path=" + encodeURIComponent(path) + (download ? "&download=1" : "");
}
function _dlvUrl(path, download) {
  return _dlvUrlFor(state.project, path, download);
}
// ── 黑板 · 契约（B1 落地后才有内容）─────────────────────────
// 只读观测：契约 key/版本、WAL intent 状态、周边资产计数。取数失败
// 单独呈现（"读不到黑板"不是"没有黑板"——那是相反的结论）；未启用的
// topic 整卡隐藏。
function renderProjectBlackboard() {
  const card = $("#pj-bb-card");
  if (!card) return;
  const d = state.bbData;
  if (d && d.__fetch_error) {
    card.hidden = false;
    $("#pj-bb-meta").textContent = tr("读取失败", "fetch failed");
    $("#pj-bb").innerHTML = `<div class="note" style="color:var(--bad)">${esc(tr("⚠ 黑板状态读取失败——这不是“没有黑板”。可能是断线或服务异常；稍后自动重试。", "⚠ blackboard fetch failed — this is not \"no blackboard\". Retry happens automatically."))}</div>`;
    return;
  }
  if (!d || !d.enabled) { card.hidden = true; return; }
  card.hidden = false;
  const c = d.contract || {};
  const ks = c.keys || [];
  $("#pj-bb-meta").textContent =
    `${c.key_count || 0} 个契约 key · epoch ${c.epoch ?? "?"}`
    + (ks.length ? ` · 显示 ${Math.min(ks.length, 60)}` : "");
  const rows = ks.map((k) => `<div class="drw-ev"><b class="mono-s">${esc(k.label || k.kd || "?")}</b>`
    + `<span class="d">v${k.current ?? "—"}${(k.versions || []).length > 1 ? ` · ${k.versions.length} 个版本` : ""}${k.rev_count != null ? ` · 修订 ${k.rev_count}` : ""}</span></div>`
  ).join("");
  // 损坏 ≠ 没有：index/manifest 读不出来必须如实报，不冒充空。
  const errs = [d.contract_error, d.assets_error].filter(Boolean);
  const errHtml = errs.length
    ? `<div class="note" style="color:var(--bad)">⚠ ${esc(errs.join("；"))}${esc(tr("——读不到的部分按原样缺席，不冒充为零。", " — unreadable parts are reported as missing, not as zero."))}</div>`
    : "";
  $("#pj-bb").innerHTML = (rows
    || `<div class="empty">${errs.length ? esc(tr("契约索引读不到", "contract index unreadable")) : esc(tr("还没有契约 key", "no contract keys yet"))}</div>`)
    + errHtml
    + `<div class="note">${esc(walLine(d))}</div><div class="note">${esc(assetsLine(d))}</div>`;
}
function walLine(d) {
  const it = d.intents || {};
  return `WAL：${it.committed || 0} committed / ${it.prepared || 0} prepared`
    + (it.other ? ` / ${it.other} 其他` : "") + `（共 ${it.files || 0} 个 intent 文件）`;
}
function assetsLine(d) {
  const a = d.assets || {};
  return [`提案 ${a.proposals || 0}`, `digest ${a.digests || 0}`,
    `研究单元 ${a.research_units || 0}`, `进度账 ${a.progress || 0}`,
    `派发 ${a.dispatches || 0}`, `交付 ${a.deliveries || 0}`]
    .concat(a.manifest_artifacts != null ? [`工件 ${a.manifest_artifacts}`] : []).join(" · ");
}
function renderProjectDelivery(detail) {
  const card = $("#pj-delivery-card");
  if (!card) return;
  const t = (state.projectTree && state.projectTree.topic) || {};
  const brief = (detail && detail.delivery) || null;
  if (!brief || (!brief.ready && t.phase !== "closed")) { card.hidden = true; return; }
  card.hidden = false;
  if (!brief.ready) {
    $("#dlv-meta").textContent = "未收集";
    $("#pj-delivery").innerHTML = `<div class="dlv-note note">${esc(brief.why || "尚未收集")}。
      交付包在 <span class="mono-s">~/deliverables/${esc(state.project)}/</span>，回填任务会在系统空闲时补齐。</div>`;
    return;
  }
  const same = state.deliveryFor === state.project && state.deliveryData;
  if (!same) {
    $("#dlv-meta").textContent = `${brief.count || 0} 个文件 · ${fmtBytes(brief.bytes || 0)}`;
    $("#pj-delivery").innerHTML = '<div class="empty">读取交付物…</div>';
    loadProjectDelivery(state.project);
    return;
  }
  // 5s 轮询会把已渲染的内容重画一遍——那会收掉用户正打开的预览。
  // 只在还没画过时渲染；换项目/新数据由上面的分支负责。
  if (!$("#pj-delivery .dlv-top")) renderDelivery(state.deliveryData);
}
async function loadProjectDelivery(name) {
  const req = ++state.deliveryReq;
  const d = await api("/api/console/delivery?name=" + encodeURIComponent(name)).catch(() => null);
  if (req !== state.deliveryReq || name !== state.project) return;
  if (!d || !d.ok) {
    $("#pj-delivery").innerHTML = `<div class="empty">读不到交付物：${esc((d && d.why) || "未知")}</div>`;
    return;
  }
  state.deliveryFor = name;
  state.deliveryData = d;
  renderDelivery(d);
}
function deliveryIntegrityNote(c) {
  const status = String((c || {}).status || "unknown");
  if (status === "complete") return "";
  const labels = { incomplete: "交付不完整", hash_failed: "文件哈希校验失败",
    empty: "交付包为空", unknown: "旧交付清单未记录完整性状态" };
  const count = Number((c || {}).issue_count || (c || {}).missing_count || 0);
  const detail = status === "unknown" ? "不能据此视为已验证完整"
    : `${count} 项问题；任务终态与交付完整性分开记录，外部成功通知已按规则降级`;
  return `<div class="dlv-note note" style="color:var(--bad);margin:10px 0">${esc(labels[status] || status)} · ${esc(detail)}</div>`;
}
function renderDelivery(d) {
  const files = d.files || [];
  const audit = d.audit || {};
  const verdict = audit.verdict || audit.outcome || "";
  $("#dlv-meta").textContent = `${files.length} 个文件 · ${fmtBytes(d.bytes || 0)}`
    + (d.generated_at ? ` · ${when(d.generated_at)}` : "");
  const auditLine = verdict
    ? `终审 ${verdict}${audit.auditor_model ? " · " + audit.auditor_model : ""}`
    : "";
  const sc = d.scorecard || {};
  const scLine = sc.status
    ? `交付标准 ${sc.status}${sc.score != null ? " · " + sc.score + " 分" : ""}`
    : "";
  const head = `<div class="dlv-top">
      <div class="dlv-path">${esc(d.dir || "")}${auditLine ? `<br>${esc(auditLine)}` : ""}${scLine ? `<br>${esc(scLine)}` : ""}${d.closed_reason ? `<br>${esc(d.closed_reason)}` : ""}</div>
      <div class="dlv-acts">
        <button data-dlv-path="README.md">交付说明</button>
        ${d.result ? '<button data-dlv-path="RESULT.md">结果卡</button>' : ""}
        ${d.brief_file ? '<button data-dlv-path="BRIEF.md">任务书</button>' : ""}
        ${d.report ? '<button data-dlv-path="report.md">汇总报告</button>' : ""}
      </div></div>`;
  const rows = files.map((f) => {
    const src = String(f.source || f.path || "");
    const path = String(f.path || "");
    const view = _dlvIsText(src) || _dlvIsImg(src);
    return `<div class="dlv-row">
      <div class="p" title="${esc(path)}"><b>${esc(src)}</b></div>
      <div class="b">${fmtBytes(f.bytes)}</div>
      <div class="a">
        ${view ? `<button class="dlv-view" data-path="${esc(path)}" data-img="${_dlvIsImg(src) ? "1" : ""}">查看</button>` : ""}
        <a href="${_dlvUrl(path, true)}" download>下载</a>
      </div></div>`;
  }).join("");
  const miss = (d.missing || []).length;
  $("#pj-delivery").innerHTML = head
    + deliveryIntegrityNote(d.completeness)
    + `<div class="dlv-list">${rows || '<div class="empty">交付包里还没有产物</div>'}</div>`
    + (miss ? `<div class="dlv-note note">另有 ${miss} 个登记条目未收集（源文件缺失/哈希不符/超限/符号链接，明细见 manifest.json）</div>` : "")
    + `<div id="dlv-preview"></div>`;
  $$("#pj-delivery [data-dlv-path]").forEach((b) => {
    b.onclick = () => previewDelivery(b.dataset.dlvPath);
  });
  $$("#pj-delivery .dlv-view").forEach((b) => {
    b.onclick = () => previewDelivery(b.dataset.path, b.dataset.img === "1");
  });
}
async function previewDelivery(path, isImg) {
  const box = $("#dlv-preview");
  if (!box) return;
  box.innerHTML = `<div class="dlv-preview"><div class="hd"><b>${esc(path)}</b>
    <button onclick="closeDeliveryPreview()">收起</button></div>
    <div class="empty">读取中…</div></div>`;
  if (isImg) {
    box.innerHTML = `<div class="dlv-preview"><div class="hd"><b>${esc(path)}</b>
      <button onclick="closeDeliveryPreview()">收起</button></div>
      <img src="${_dlvUrl(path, false)}" alt="${esc(path)}" style="max-width:100%;display:block"></div>`;
    return;
  }
  const r = await fetch(_dlvUrl(path, false));
  const t = await r.text();
  box.innerHTML = `<div class="dlv-preview"><div class="hd"><b>${esc(path)}</b>
    <button onclick="closeDeliveryPreview()">收起</button></div>
    <pre class="report">${esc(r.ok ? t : ("读不到：" + t.slice(0, 300)))}</pre></div>`;
  box.scrollIntoView({ behavior: REDUCED ? "auto" : "smooth", block: "nearest" });
}
function closeDeliveryPreview() {
  const b = $("#dlv-preview");
  if (b) b.innerHTML = "";
}

// ── 交付物页：全部交付 → 说明 / 报告 / 产物 ─────────────────
// 数据来自 GET /api/console/deliveries（扫 manifest，不依赖索引是否最新）。
// 选中后走 /api/console/delivery 取全文；文件预览与下载走 delivery_file。
function _dlvFiltered() {
  const q = (state.dlvQuery || "").trim().toLowerCase();
  return (state.dlvList || []).filter((x) => !q
    || `${x.topic || ""} ${x.goal || ""} ${x.closed_reason || ""}`
      .toLowerCase().includes(q));
}
async function loadDeliveries(force) {
  if (state.dlvList && !force && !state.dlvError) {
    renderDeliveryList();
    ensureDeliverySelection();
    return;
  }
  const req = ++state.dlvListReq;
  const d = await api("/api/console/deliveries");
  if (req !== state.dlvListReq) return;
  if (d && d.ok !== false && Array.isArray(d.items)) {
    state.dlvList = d.items;
    state.dlvRoot = d.root || "";
    state.dlvError = "";
    state.dlvListLoaded = true;
  } else {
    state.dlvError = (d && (d.why || d.error)) || tr("交付物响应无效", "Invalid delivery response");
    if (!state.dlvListLoaded) state.dlvList = [];
  }
  $("#dlv-root").textContent = state.dlvError
    ? tr("交付物读取失败；不是没有交付物。", "Deliveries unavailable; this does not mean there are none.")
    : state.dlvRoot ? `${state.dlvRoot} · ${state.dlvList.length} 个交付` : "";
  renderDeliveryList();
  if (state.dlvError && !state.dlvListLoaded) {
    state.dlvSel = "";
    renderDeliveryHeadEmpty();
    return;
  }
  ensureDeliverySelection();
}

// ── 外部回执箱（delivery_outbox 只读投影） ───────────────────────────
// 队列状态与任务结果是两层：state 管投递（queued/sending/delivered/acked/dead），
// outcome 管任务结果（succeeded/partial/failed/cancelled）。失败重试中的行
// 仍是 queued/sending，只有耗尽或不可重试才转 dead；「结果失败」与「死信」
// 会重叠，卡片副标题必须写明口径。读不到的计数是 null，显示「?」而不是 0。
const OB_STATE_CN = { queued: "排队中", sending: "发送中", delivered: "已投递", acked: "已确认", dead: "死信" };
const OB_OUTCOME_CN = { succeeded: "成功", partial: "部分成功", failed: "失败", cancelled: "已取消" };
function obNum(v) { return v == null ? "?" : String(v); }
function obAgeS(s) {
  if (s == null || !isFinite(Number(s))) return "";
  s = Number(s);
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400) return `${(s / 3600).toFixed(1)}h`;
  return `${(s / 86400).toFixed(1)}d`;
}
function obTime(s) {
  return s ? `<span class="ob-time">${esc(s)}</span>` : '<span class="unknown">–</span>';
}
function obRowHtml(r) {
  const st = OB_STATE_CN[r.state] || r.state || "?";
  const oc = OB_OUTCOME_CN[r.outcome] || r.outcome || "?";
  const detail = r.last_error
    ? `<div class="ob-err" title="${esc(r.last_error)}">${esc(r.last_error)}</div>`
    : (r.summary
      ? `<div class="ob-sum" title="${esc(r.summary)}">${esc(r.summary)}</div>`
      : '<span class="unknown">–</span>');
  const terminal = r.dead_at || r.delivered_at || r.acked_at || "";
  const dup = r.duplicate_risk
    ? ` <span class="pill p1" title="${esc(tr("重复投递风险：同一 request_id 的重投可能造成重复处理",
        "Duplicate delivery risk for the same request_id"))}">${tr("重复风险", "dup")}</span>`
    : "";
  return `<tr>
    <td>${obTime(r.created_at)}</td>
    <td><div class="ob-topic" title="${esc(r.topic || "")}">${esc(r.topic || "–")}</div>${dup}</td>
    <td><span class="pill ob-oc ${esc(r.outcome || "")}">${esc(oc)}</span></td>
    <td><span class="pill ob-st ${esc(r.state || "")}">${esc(st)}</span></td>
    <td class="ob-time">${r.attempts == null ? "?" : r.attempts}${r.max_attempts ? `/${r.max_attempts}` : ""}</td>
    <td><div class="ob-topic" title="${esc(r.reply_to || "")}">${esc(r.reply_to || "–")}</div></td>
    <td>${detail}${terminal ? `<div class="ob-time">${esc(terminal)}</div>` : ""}</td>
  </tr>`;
}
function renderOutbox(d) {
  const rootEl = $("#ob-root");
  if (!rootEl) return;
  if (!d) {
    rootEl.textContent = "";
    return;
  }
  const c = d.counts || {};
  const setKpi = (id, val, tone) => {
    const el = $(id);
    if (!el) return;
    el.textContent = obNum(val);
    el.className = "kv2" + (val == null ? " unknown" : tone ? ` ${tone}` : "");
  };
  setKpi("#ob-pending", c.pending, c.pending ? "warn" : "");
  setKpi("#ob-sent", c.sent, c.sent ? "ok" : "");
  setKpi("#ob-failed", c.failed, c.failed ? "bad" : "");
  setKpi("#ob-dead", c.dead, c.dead ? "bad" : "");

  const sub = (id, parts) => { const el = $(id); if (el) el.textContent = parts; };
  sub("#ob-pending-sub", c.queued == null
    ? tr("队列计数读不到", "queue counts unavailable")
    : `${tr("排队", "queued")} ${c.queued} · ${tr("发送中", "sending")} ${c.sending}`);
  sub("#ob-sent-sub", c.delivered == null
    ? tr("队列计数读不到", "queue counts unavailable")
    : `${tr("已投递", "delivered")} ${c.delivered} · ${tr("已确认", "acked")} ${c.acked}`);
  const partialTxt = c.partial == null ? ""
    : ` · ${tr("部分成功", "partial")} ${c.partial}`;
  sub("#ob-failed-sub", c.failed == null
    ? tr("结果计数读不到", "outcome counts unavailable")
    : `${tr("outcome=failed", "outcome=failed")} ${c.failed}${partialTxt}${tr("（含重试中与死信）", " (retrying & dead included)")}`);
  const cat = c.dead_by_category || {};
  const catKeys = Object.keys(cat);
  const age = obAgeS(c.oldest_dead_age_s);
  sub("#ob-dead-sub", c.dead == null
    ? tr("死信计数读不到", "dead count unavailable")
    : (catKeys.length
      ? catKeys.map((k) => `${k}:${cat[k]}`).join(" · ") + (age ? ` · ${tr("最老", "oldest")} ${age}` : "")
      : (age ? `${tr("最老死信", "oldest dead")} ${age}` : tr("无死信", "no dead letters"))));

  rootEl.textContent = d.root ? `${d.root}${d.at ? " · " + d.at : ""}` : "";

  const note = $("#ob-note");
  if (note) {
    if (d.unreadable) {
      note.innerHTML = `<span class="bad">${esc(tr("回执箱读取不完整（计数为「?」不是 0）：",
        "Partial read — \"?\" is not zero: "))}${esc(d.unreadable)}</span>`;
    } else if (d.ok === false && d.why) {
      note.innerHTML = `<span class="bad">${esc(tr("回执箱请求失败：",
        "Outbox request failed: "))}${esc(d.why)}</span>`;
    } else if (!d.root_exists) {
      note.textContent = tr("回执箱目录尚不存在：还没有任何投递记录（真零，不是读取失败）。",
        "Outbox directory does not exist yet: no deliveries recorded (a real zero, not a read failure).");
    } else {
      note.textContent = tr("只读视图：状态来自 delivery_outbox 目录；重试、死信重放等写操作请走控制面流程。",
        "Read-only projection of the delivery_outbox directory; retries and dead-letter redrive go through the control plane.");
    }
  }

  const corrupt = $("#ob-corrupt");
  if (corrupt) {
    const bad = d.corrupt_rows || [];
    corrupt.innerHTML = bad.length
      ? `<div class="ob-corrupt">${tr("有", "")} ${bad.length} ${tr("个损坏/无法解析的回执文件已被隔离：",
          "corrupt receipt file(s) quarantined: ")}${bad.slice(0, 5).map((x) =>
          `<code>${esc(String(x.path || "").split("/").pop() || x.path || "")}</code>`).join("、")}${
          bad.length > 5 ? ` …` : ""}</div>`
      : "";
  }

  const tbody = $("#ob-rows");
  if (tbody) {
    const rows = d.recent || [];
    if (!rows.length) {
      const why = d.ok === false
        ? tr("回执记录读取失败，或当前筛选无数据；上方错误信息可区分。",
            "Receipts unavailable or no rows for this filter; see the error above.")
        : (d.bucket && d.bucket !== "all"
          ? tr("当前筛选下没有记录。", "No records for this filter.")
          : tr("还没有投递记录。", "No delivery records yet."));
      tbody.innerHTML = `<tr><td colspan="7" class="empty">${esc(why)}</td></tr>`;
    } else {
      tbody.innerHTML = rows.map(obRowHtml).join("");
    }
  }
  const foot = $("#ob-foot");
  if (foot) {
    const total = d.recent_total;
    const parts = [];
    if (total != null) {
      parts.push(tr(`匹配 ${total} 条，显示 ${(d.recent || []).length} 条`,
        `${total} matched, showing ${(d.recent || []).length}`));
      if (d.recent_truncated) parts.push(tr("仅最近一页，更早记录请用主题过滤或调大 limit",
        "only the latest page; filter by topic or raise limit for older rows"));
    }
    if (d.at) parts.push(d.at);
    foot.textContent = parts.join(" · ");
  }
}
async function loadOutbox(force) {
  if (state.outboxLoading) return;
  if (!force && state.outbox && Date.now() - state.outboxAt < 15000) {
    renderOutbox(state.outbox);
    return;
  }
  state.outboxLoading = true;
  try {
    const q = new URLSearchParams({ limit: "100", bucket: state.outboxBucket || "all" });
    const d = await api(`/api/console/delivery_outbox?${q.toString()}`);
    // 网络失败时保留旧快照（state.outbox 不变）；首次无缓存则把错误体
    // 交给 renderOutbox，由它区分「真零」和「读不到」。
    if (d && d.ok !== false) {
      state.outbox = d;
      state.outboxAt = Date.now();
    } else if (!state.outbox) {
      state.outbox = d || { ok: false, why: tr("回执箱请求失败", "Outbox request failed") };
      state.outboxAt = Date.now();
    }
    renderOutbox(state.outbox);
  } finally {
    state.outboxLoading = false;
  }
}
function renderDeliveryList() {
  const rows = _dlvFiltered();
  $("#dlv-count").textContent = state.dlvError && !state.dlvListLoaded
    ? "—" : `${rows.length}/${(state.dlvList || []).length}${state.dlvError ? tr(" · 旧快照", " · stale") : ""}`;
  const error = state.dlvError ? `<div class="note" style="color:var(--bad)">${esc(tr(
    "读取失败；以下不是“没有交付物”的结论。", "Read failed; this is not evidence that no deliveries exist."))}</div>` : "";
  const empty = state.dlvError && !state.dlvListLoaded
    ? '<div class="empty">交付物列表不可用</div>'
    : `<div class="empty">${state.dlvQuery ? "没有匹配的交付" : "还没有已交付项目"}</div>`;
  replaceHTML($("#dlv-nav"), error + (rows.map((x) => {
    const audit = x.audit || {};
    const verdict = audit.verdict || audit.outcome || "";
    return `<button class="dlv-item${x.topic === state.dlvSel ? " on" : ""}" data-topic="${esc(x.topic)}" title="${esc(x.topic)} — ${esc(x.goal)}">
      <div class="t">${esc(x.topic)}</div>
      <div class="m"><span>${esc(String(x.closed_at || "").slice(0, 10))}</span>
        <span>${x.count || 0} 产物</span><span>${fmtBytes(x.bytes || 0)}</span>
        ${(x.completeness || {}).status && x.completeness.status !== "complete" ? `<span style="color:var(--bad)">${esc(x.completeness.status === "unknown" ? "完整性未知" : "交付不完整")}</span>` : ""}
        ${verdict ? `<span>${esc(verdict)}</span>` : ""}</div>
    </button>`;
  }).join("") || empty));
  $$("#dlv-nav .dlv-item").forEach((b) => {
    b.onclick = () => selectDelivery(b.dataset.topic);
  });
}
function ensureDeliverySelection() {
  const rows = _dlvFiltered();
  if (!rows.length) {
    state.dlvSel = "";
    renderDeliveryHeadEmpty();
    return;
  }
  if (!rows.some((x) => x.topic === state.dlvSel)) state.dlvSel = rows[0].topic;
  selectDelivery(state.dlvSel);
}
function renderDeliveryHeadEmpty() {
  $("#dlv-head").innerHTML = state.dlvError && !state.dlvListLoaded
    ? `<div class="empty"><b>${esc(tr("交付物读取失败", "Deliveries unavailable"))}</b>${esc(state.dlvError)}</div>`
    : '<div class="empty"><b>选择一个交付</b>左侧列出全部已交付项目</div>';
  $("#dlv-body").innerHTML = '<div class="empty">—</div>';
}
function selectDelivery(topic) {
  if (!topic) return;
  const changed = state.dlvSel !== topic;
  state.dlvSel = topic;
  if (changed) { state.dlvDetail = null; state.dlvTab = "readme"; }
  renderDeliveryList();
  loadDeliveryDetail(topic);
}
async function loadDeliveryDetail(topic) {
  const req = ++state.dlvDetailReq;
  if (!state.dlvDetail || state.dlvDetail.topic !== topic) {
    $("#dlv-head").innerHTML = `<div class="empty">读取 ${esc(topic)} 的交付包…</div>`;
    $("#dlv-body").innerHTML = "";
  }
  const d = await api("/api/console/delivery?name=" + encodeURIComponent(topic)).catch(() => null);
  if (req !== state.dlvDetailReq || topic !== state.dlvSel) return;
  if (!d || !d.ok || !d.ready) {
    $("#dlv-head").innerHTML = `<div class="empty">读不到交付包：${esc((d && (d.why || d.error)) || "未知")}</div>`;
    $("#dlv-body").innerHTML = "";
    return;
  }
  state.dlvDetail = d;
  renderDeliveryHead(d);
  renderDeliveryBody();
}
function renderDeliveryHead(d) {
  const audit = d.audit || {};
  const verdict = audit.verdict || audit.outcome || "";
  const wss = d.workstreams || [];
  const ok = wss.filter((w) => w.state === "succeeded").length;
  const pills = [
    `<span class="pill">${d.count || 0} 个产物</span>`,
    `<span class="pill">${fmtBytes(d.bytes || 0)}</span>`,
    wss.length ? `<span class="pill">${ok}/${wss.length} 工作流成功</span>` : "",
    verdict ? `<span class="pill">终审 ${esc(verdict)}</span>` : "",
    d.closed_at ? `<span class="faint mono-s">${esc(d.closed_at)}</span>` : "",
  ].join("");
  $("#dlv-head").innerHTML = `
    <h1>${esc(d.topic)}</h1>
    <div class="goal">${esc(d.goal || "")}</div>
    <div class="meta">${pills}</div>
    ${deliveryIntegrityNote(d.completeness)}
    <div class="pj-now"><span>RESULT</span><b>${esc(d.closed_reason || verdict || "已交付")}</b></div>
    <div class="path">${esc(d.dir || "")}${audit.auditor_model ? ` · 裁判 ${esc(audit.auditor_model)}` : ""}${audit.cross_family ? " · 跨家族" : ""}</div>
    <div class="acts">
      <button data-open-project="${esc(d.topic)}">在项目中打开 ›</button>
      <a href="${_dlvUrlFor(d.topic, "README.md", true)}" download>下载交付说明</a>
    </div>`;
  const open = $("#dlv-head [data-open-project]");
  if (open) open.onclick = () => openProject(open.dataset.openProject);
  $$("#dlv-tabs button").forEach((b) => b.classList.toggle("on", b.dataset.dt === state.dlvTab));
}
function renderDeliveryBody() {
  const d = state.dlvDetail;
  if (!d) return;
  $$("#dlv-tabs button").forEach((b) => b.classList.toggle("on", b.dataset.dt === state.dlvTab));
  const body = $("#dlv-body");
  if (state.dlvTab === "report") {
    body.innerHTML = d.report
      ? `<pre class="dlv-text">${esc(d.report)}</pre>`
      : '<div class="dlv-empty">这个交付没有落盘的汇总报告（report.md 不存在）</div>';
    return;
  }
  if (state.dlvTab === "files") {
    const rows = (d.files || []).map((f) => {
      const src = String(f.source || f.path || "");
      const path = String(f.path || "");
      const view = _dlvIsText(src) || _dlvIsImg(src);
      return `<div class="dlv-row">
        <div class="p" title="${esc(path)}"><b>${esc(src)}</b></div>
        <div class="b">${fmtBytes(f.bytes)}</div>
        <div class="a">
          ${view ? `<button class="dlv-page-view" data-path="${esc(path)}" data-img="${_dlvIsImg(src) ? "1" : ""}">查看</button>` : ""}
          <a href="${_dlvUrlFor(d.topic, path, true)}" download>下载</a>
        </div></div>`;
    }).join("");
    body.innerHTML = `<div class="dlv-files-head"><span>${d.count || 0} 个文件 · ${fmtBytes(d.bytes || 0)}</span><span>sha256 见 manifest.json</span></div>
      <div class="dlv-list">${rows || '<div class="empty">交付包里还没有产物</div>'}</div>
      <div id="dlv-page-preview"></div>`;
    $$("#dlv-body .dlv-page-view").forEach((b) => {
      b.onclick = () => previewDeliveryPage(b.dataset.path, b.dataset.img === "1");
    });
    return;
  }
  body.innerHTML = d.readme
    ? `<pre class="dlv-text">${esc(d.readme)}</pre>`
    : '<div class="dlv-empty">这个交付没有 README.md</div>';
}
async function previewDeliveryPage(path, isImg) {
  const box = $("#dlv-page-preview");
  if (!box) return;
  box.innerHTML = `<div class="dlv-preview"><div class="hd"><b>${esc(path)}</b>
    <button onclick="closeDeliveryPagePreview()">收起</button></div><div class="empty">读取中…</div></div>`;
  if (isImg) {
    box.innerHTML = `<div class="dlv-preview"><div class="hd"><b>${esc(path)}</b>
      <button onclick="closeDeliveryPagePreview()">收起</button></div>
      <img src="${_dlvUrlFor(state.dlvSel, path, false)}" alt="${esc(path)}" style="max-width:100%;display:block"></div>`;
    return;
  }
  const r = await fetch(_dlvUrlFor(state.dlvSel, path, false));
  const t = await r.text();
  box.innerHTML = `<div class="dlv-preview"><div class="hd"><b>${esc(path)}</b>
    <button onclick="closeDeliveryPagePreview()">收起</button></div>
    <pre class="report">${esc(r.ok ? t : ("读不到：" + t.slice(0, 300)))}</pre></div>`;
  box.scrollIntoView({ behavior: REDUCED ? "auto" : "smooth", block: "nearest" });
}
function closeDeliveryPagePreview() {
  const b = $("#dlv-page-preview");
  if (b) b.innerHTML = "";
}

function renderProjectRail(tree) {
  const sig = sigHash([tree.reference || [], state.lang]);
  if (sig === state.projectRailSig) return;
  state.projectRailSig = sig;
  $("#pj-rail").innerHTML = (tree.reference || []).map((r, i) => {
    const cls = ["pj-r", r.seen ? "seen" : "", r.current ? "cur" : "", r.stopped ? "stop" : ""].join(" ");
    const label = r.stopped ? "停在" : (r.seen ? "走过" : "未走");
    return `<div class="${cls}" title="${esc(r.label)} · ${r.rounds || 0} 轮">
      <span class="rn">${String(i + 1).padStart(2, "0")}</span>
      <span class="rl">${esc(r.label)}</span>
      <span class="rc">${r.rounds ? esc(r.rounds) + " 轮" : esc(label)}</span>
    </div>`;
  }).join("");
}

function renderQuadTree(tree) {
  state.quadTree = tree;
  const sessionRows = (state.projectDetail && state.projectDetail.sessions) || [];
  const sig = sigHash([tree, sessionRows, state.quadSelected, state.lang]);
  if (sig === state.quadTreeSig) return;
  state.quadTreeSig = sig;
  const sessionCount = (unitId) => sessionRows.reduce((count, row) =>
    count + (String(row.key || "").includes(`:${unitId}:e`) ? Number(row.count || 0) : 0), 0);
  const label = (n) => {
    const phase = String(n.phase || "");
    const cls = phase === "COMPLETED" ? "done" : phase === "FAILED" ? "bad"
      : phase === "WAITING_CHILDREN" ? "wait" : "current";
    const checks = Object.entries(n.checks || {}).map(([k,v]) =>
      `<span class="quad-check" title="${esc((v.reasons || []).join("；"))}">${esc(k)} ${esc(v.verdict || "")}</span>`).join("");
    const blocked = (n.blocked_by || []).length
      ? `<span class="quad-meta">blocked_by=${esc(n.blocked_by.join(","))}</span>` : "";
    const terminal = phase === "COMPLETED" || phase === "FAILED";
    const control = String(n.control_state || "running");
    const actions = terminal ? "" : control === "paused"
      ? `<button class="btn sm" data-q-act="resume" data-unit="${esc(n.unit_id)}" data-epoch="${Number(n.epoch || 0)}" data-pause="${esc(n.pause_id || "")}">恢复</button>`
      : ["running", "replanning"].includes(control)
        ? `<button class="btn sm" data-q-act="pause" data-unit="${esc(n.unit_id)}" data-epoch="${Number(n.epoch || 0)}">暂停</button>`
        : `<span class="quad-meta">${esc(control)}</span>`;
    const sessions = sessionCount(n.unit_id);
    const children = n.children || [];
    return `<li><details${n.unit_id === tree.unit_id ? " open" : ""}>
      <summary><article class="quad-node ${cls}${state.quadSelected === n.unit_id ? " selected" : ""}">
        <button class="quad-open" type="button" data-q-open="${esc(n.unit_id)}" aria-label="打开 ${esc(n.goal || n.unit_id)} 单元详情">
          <span class="quad-goal">${esc(n.goal || n.unit_id)}</span>
          <span class="quad-meta">${esc(n.unit_id)} · ${esc(phase)} · ${esc(n.schedule_state)} · ${esc(control)} · e${Number(n.epoch || 0)}</span>
        </button>
        <div class="quad-actions">${actions}</div>
        ${n.pause_id ? `<span class="quad-meta">暂停请求 · ${esc(n.pause_id)}</span>` : ""}
        ${Number(n.infra_streak || 0) ? `<span class="quad-meta">基建连续失败 ${Number(n.infra_streak)}</span>` : ""}
        ${blocked}
        <span class="quad-expand">${children.length ? `${children.length} 个子单元 · 点击展开 / 收起` : "叶子单元"} · ${sessions} 条会话记录</span>
        ${checks ? `<div class="quad-checks">${checks}</div>` : ""}
      </article></summary>
      ${children.length ? `<ul class="quad-tree">${children.map(label).join("")}</ul>` : ""}
    </details></li>`;
  };
  replaceHTML($("#pj-quad-tree"), `<ul class="quad-tree">${label(tree)}</ul>`);
}

function quadDraftKey(project, unitId) {
  return `${project || state.project}::${unitId || ""}`;
}
function saveQuadDraft(unitId, editor) {
  const box = editor || $("#cc-prompt");
  if (!box || !unitId) return;
  // 异步刷新可能已创建新编辑器；旧节点的焦点/滚动保存不能覆盖新草稿。
  if (!editor && box.dataset && box.dataset.unitId !== unitId) return;
  const current = $("#cc-prompt");
  if (editor && current && current !== editor) return;
  const key = quadDraftKey(state.project, unitId);
  const old = state.quadUI[key] || {};
  state.quadDrafts[key] = box.value;
  state.quadUI[key] = { ...old, value: box.value, hadEditor: true,
    selectionStart: box.selectionStart, selectionEnd: box.selectionEnd,
    focused: document.activeElement === box };
}
function noteQuadDraftInput(unitId, editor) {
  // 每次输入都实时落进内存。异步详情响应后不再从新建 textarea 反读，
  // 因而“请求期间继续输入”不会被发起请求时的旧快照覆盖。
  saveQuadDraft(unitId, editor);
}
function captureQuadScroll(unitId) {
  const log = $("#chat-log");
  if (!log || !unitId) return;
  const key = quadDraftKey(state.project, unitId);
  state.quadUI[key] = { ...(state.quadUI[key] || {}),
    scrollTop: log.scrollTop, atBottom: log.scrollHeight - log.scrollTop
      - log.clientHeight < 40 };
}
function restoreQuadDraft(unitId) {
  const box = $("#cc-prompt");
  if (!box || !unitId) return;
  const key = quadDraftKey(state.project, unitId);
  const draft = state.quadDrafts[key];
  if (typeof draft === "string") box.value = draft;
  const ui = state.quadUI[key] || {};
  if (ui.focused && !box.disabled) {
    box.focus({ preventScroll: true });
    const start = Math.min(Number(ui.selectionStart) || 0, box.value.length);
    const end = Math.min(Number(ui.selectionEnd) || start, box.value.length);
    try { box.setSelectionRange(start, end); } catch (e) { /* 类型不支持时保留焦点 */ }
  }
  const log = $("#chat-log");
  if (log) {
    if (ui.atBottom) log.scrollTop = log.scrollHeight;
    else if (Number.isFinite(ui.scrollTop)) log.scrollTop = ui.scrollTop;
  }
}

async function openQuadUnit(unitId, opts = {}) {
  const tree = state.quadTree;
  if (!tree || !unitId) return;
  const previousUnit = state.projectSel && state.projectSel.type === "quad"
    ? state.projectSel.node.unit_id : "";
  const sameUnit = previousUnit === unitId;
  const refreshing = sameUnit && opts.preserve === true;
  // 切换前先保存旧 Unit；自动刷新前同时记录滚动位置。
  if (previousUnit && previousUnit === $("#cc-prompt")?.dataset?.unitId) {
    saveQuadDraft(previousUnit);
  }
  if (previousUnit) captureQuadScroll(previousUnit);
  if (!sameUnit) state.quadActionNotice = "";
  const find = (n) => n.unit_id === unitId ? n
    : (n.children || []).map(find).find(Boolean);
  const source = find(tree);
  if (!source) return;
  state.quadSelected = unitId;
  if (!refreshing) state.quadUnitDetail = null;
  state.projectSel = { type: "quad", id: "quad:" + unitId, node: {
    id: "quad:" + unitId, kind: "unit", role: "Unit", unit_id: unitId,
    title: source.goal || unitId, sub: source.phase || "", scope: "quad_unit",
    target: unitId, session_keys: [], event_prefixes: ["unit."], events: [],
  } };
  if (!sameUnit) state.treeTab = "events";
  state.chatSeq = sameUnit ? state.chatSeq : {};
  state.chatOffset = sameUnit ? state.chatOffset : {};
  if (!sameUnit) state.chatFocus = "";
  renderQuadTree(tree);
  // 自动刷新不能把焦点抢到左侧树节点；只有主动打开 Unit 时才移动焦点。
  if (!refreshing) focusTreeTrigger("#pj-quad-tree [data-q-open]", "qOpen", unitId);
  openTreeDrawer();
  if (refreshing) restoreQuadDraft(unitId);
  const req = ++state.quadUnitReq;
  const d = await api("/api/console/quad_unit?name=" + encodeURIComponent(state.project)
    + "&unit_id=" + encodeURIComponent(unitId)).catch(() => null);
  if (req !== state.quadUnitReq || !state.projectSel || state.projectSel.id !== "quad:" + unitId) return;
  if (!d || !d.ok) {
    state.quadUnitDetail = { ok: false, why: (d && d.why) || "单元详情读取失败" };
    renderTreeDrawer();
    return;
  }
  // 不要在这里从新建的空 textarea 反读草稿；用户输入已由 input 事件实时保存。
  state.quadUnitDetail = d;
  const knownSessions = (state.projectDetail && state.projectDetail.sessions) || [];
  const sessionByKey = new Map(knownSessions.map((session) => [session.key, session]));
  (d.sessions || []).forEach((session) => sessionByKey.set(session.key, session));
  if (state.projectDetail) state.projectDetail.sessions = [...sessionByKey.values()];
  if (state.projectTree) state.projectTree.sessions = [...sessionByKey.values()];
  const u = d.unit || {};
  const node = state.projectSel.node;
  Object.assign(node, {
    title: u.goal || unitId, sub: `${u.phase || "?"} · ${u.schedule_state || "?"}`,
    phase: u.phase || "", state: u.control_state || "running", control_state: u.control_state || "",
    epoch: u.epoch || 0, schedule_state: u.schedule_state || "", checks: u.checks || {},
    session_keys: (d.sessions || []).map((s) => s.key), events: d.events || [],
    event_prefixes: ["unit."],
  });
  renderQuadTree(tree);
  renderTreeDrawer();
  restoreQuadDraft(unitId);
}

async function quadIntervene(btn) {
  const unit = btn.dataset.unit || "";
  const epoch = Number(btn.dataset.epoch || 0);
  let payload;
  if (btn.dataset.qAct === "pause") {
    const instruction = prompt("暂停 Unit。填写人工指令=归档旧计划并重规划；留空=纯暂停，原相位续跑。", "");
    if (instruction === null) return;
    payload = { action: "quad_pause", topic: state.project, unit_id: unit,
      instruction, request_id: `web-${Date.now()}` };
  } else {
    const requestId = prompt("输入暂停请求 request_id：", btn.dataset.pause || "");
    if (requestId === null || !requestId.trim()) return;
    const steer = prompt("可选：补充重规划指令（纯暂停请留空）。", "");
    if (steer === null) return;
    payload = { action: "quad_resume", topic: state.project, unit_id: unit,
      request_id: requestId.trim(), expected_epoch: epoch, steer };
  }
  btn.disabled = true;
  const d = await act(payload);
  btn.disabled = false;
  if (d && d.ok) toast(`Unit ${unit} · ${d.control_state} · e${d.epoch} · ${d.request_id || ""}`);
  else toast(`未执行：${(d && d.why) || "未知"}`, "bad");
  await loadProjectTree();
}

$("#pj-quad-tree").addEventListener("click", (e) => {
  const open = e.target.closest("[data-q-open]");
  if (open) {
    e.preventDefault(); e.stopPropagation();
    openQuadUnit(open.dataset.qOpen);
    return;
  }
  const btn = e.target.closest("[data-q-act]");
  if (btn) { e.preventDefault(); e.stopPropagation(); quadIntervene(btn); }
});

function renderProjectTree(data) {
  if (!data || !data.tree) return;
  let viewKey = sigHash([state.projectSel && state.projectSel.id, state.treeCollapsed,
    state.treeZoom, state.treeScale, state.topicError, state.lang]);
  const dataHash = sigHash(data);
  if (dataHash + "|" + viewKey === state.projectTreeSig) return;
  state.projectTreeSig = dataHash + "|" + viewKey;
  data = typeof structuredClone === "function" ? structuredClone(data) : JSON.parse(JSON.stringify(data));
  state.projectTree = data;
  // ── 检查者折叠（2026-11-12 用户口径）────────────────────────
  // 每个agent（除检查者）都配一个检查者形成小循环：审查在 agent 节点**内部**
  // 发生，通过后节点才把产物交给下一个。此前检查者是排在 agent 右侧的独立
  // 节点，五个判位五个盒子——现在折进它所检查的节点：
  //   · review 子节点收进 n.reviews，画成节点内底部徽标（可点，抽屉照常）；
  //   · 检查者→本体的 rework 自环消失（信息在徽标与抽屉里）；
  //   · "通过"边重锚到 agent 本体（explorer⊕checker → planner 读作整组放行）。
  // 幂等：同一路数据重复渲染时 children 里已无 review，直接早退。
  const foldOf = {};
  _treeWalk(data.tree, (n) => {
    if (!Array.isArray(n.children) || !n.children.length) return;
    // 后端检查者节点是 kind="agent" + role="checker"（A() 走 N(kind="agent")），
    // 不是独立 kind——按 role 折，别按 kind 折。
    const rev = n.children.filter((c) => c.kind === "agent" && c.role === "checker");
    if (!rev.length) return;
    n.reviews = rev;
    n.children = n.children.filter((c) => !(c.kind === "agent" && c.role === "checker"));
    rev.forEach((r) => { foldOf[r.id] = n.id; });
  });
  const remapNode = (id) => foldOf[id] || id;
  (data.edges || []).forEach((e) => {
    if (e._folded) return;
    e.src = remapNode(e.src); e.dst = remapNode(e.dst);
    e._folded = true;
  });
  data.edges = (data.edges || []).filter((e) => e.src !== e.dst);
  // ── 管线布局（2026-11-12 用户口径：严格从左往右，根只连第一棒）──────
  // 此前"树深=列"：root 对每个分支各画一条结构边（读成扇出），ws→assembler
  // 的汇总边从右往左折返。现在按流水线阶段分列——受理→自主发现→规划→
  // 并行执行→汇总·终审；阶段内自上而下、列内垂直居中；所有边要么向右、
  // 要么在列内垂直（依赖/提议），不再有回边。root 只连第一个存在的阶段。
  const nodeById = {};
  _treeWalk(data.tree, (n) => { nodeById[n.id] = n; });
  // ── 单元折叠（2026-11-17 用户口径：每个单元可展开）──────────────
  // 折叠只藏后代，本体与徽章保持可见；状态存在 state.treeCollapsed，
  // 5s 轮询重渲染照常保留。B2 递归子树（子 topic 进 children）天生继承
  // 这套交互——单元多到看不过来时，先把没在看的枝收起来。
  const collapsedIds = state.treeCollapsed || {};
  const hidden = {};
  const hiddenCount = {};
  const markHidden = (n, root) => {
    (n.children || []).forEach((c) => {
      hidden[c.id] = true;
      hiddenCount[root] = (hiddenCount[root] || 0) + 1;
      markHidden(c, root);
    });
  };
  if (Object.keys(collapsedIds).length) {
    _treeWalk(data.tree, (n) => { if (collapsedIds[n.id]) markHidden(n, n.id); });
  }
  const isCollapsed = (n) => !!collapsedIds[n.id];
  // ── 递归子树（B2）：children 非空时，子容器 topic 画成受理列里根节点
  // 下方的可点节点——点它=跳进那棵子树的项目页（递归导航的闭环）。
  // 摘要来自 child_units（store 事实）；根折叠时一并收起；默认（无子
  // 容器）一颗都不画，视觉零变化。
  const childNodes = (data.child_units || []).map((c) => {
    // 账本读不到的子容器 = 容器声明了它但账本缺失——异常状态原样画出
    // （bad 色警示节点，不可跳转），静默丢弃会把账本不一致藏进好看的空。
    if (c.missing) {
      return {
        id: "child:" + c.name, kind: "topic", missing: true,
        title: c.name, sub: tr("⚠ 账本读不到（容器声明了它）", "⚠ ledger missing"),
        state: "bad", session_keys: [], event_prefixes: [],
        children: [], reviews: [],
      };
    }
    return {
      id: "child:" + c.name, kind: "topic", child_topic: c.name,
      title: c.name, depth: c.depth || 0, unit_id: c.unit_id || "",
      control_state: c.control_state || "active",
      terminal_outcome: c.terminal_outcome || "",
      sub: `${phaseLabel(c.phase)} · ${c.ws.succeeded}/${c.ws.total} 工作流`,
      state: c.phase === "closed" ? "closed"
        : ["paused", "failed", "quarantined"].includes(c.phase) ? c.phase : "current",
      session_keys: [], event_prefixes: [], children: [], reviews: [],
    };
  });
  if (collapsedIds["root"]) childNodes.forEach((k) => { hidden[k.id] = true; });
  const stages = [[], [], [], [], []];
  stages[0] = [data.tree, ...childNodes];
  (data.tree.children || []).forEach((b) => {
    if (hidden[b.id]) return;
    if (b.id === "agent:planner") stages[2].push(b);
    else if (b.id === "agent:assembler") stages[4].push(b);
    else stages[1].push(b);   // manager / explorer / 无记录兜底 → 发现列
  });
  (nodeById["agent:planner"]?.children || []).forEach((w) => {
    if (!hidden[w.id]) stages[3].push(w);
  });
  const STAGE_CN = [tr("受理", "Intake"), tr("自主发现", "Discovery"), tr("规划", "Planning"),
    tr("并行执行", "Parallel execution"), tr("汇总 · 终审", "Assembly · final review")];
  const GAPX = 64, GAPY = 26, TOP = 54;
  const sizes = {};
  stages.forEach((col) => col.forEach((n) => {
    // 折叠的单元收掉检查者芯片行：高度回到基础值（绘制侧同口径）。
    sizes[n.id] = isCollapsed(n)
      ? [TREE_W[n.kind] || 190, TREE_H[n.kind] || 54]
      : _treeSize(n);
  }));
  const colW = stages.map((col) => Math.max(0, ...col.map((n) => sizes[n.id][0])));
  const colH = stages.map((col) => col.reduce((a, n) => a + sizes[n.id][1] + GAPY, -GAPY));
  const maxH = Math.max(1, ...colH);
  const xs = [];
  for (let cx = 22, i = 0; i < stages.length; i++) {
    xs[i] = cx;
    cx += colW[i] + (colW[i] ? GAPX : 0);
  }
  const pos = {};
  stages.forEach((col, i) => {
    if (!col.length) return;
    let y = TOP + Math.max(0, (maxH - colH[i]) / 2);
    for (const n of col) {
      const [w, h] = sizes[n.id];
      pos[n.id] = [xs[i], y, w, h];
      y += h + GAPY;
    }
  });
  let maxX = 0, maxY = 0;
  Object.values(pos).forEach(([x, y, w, h]) => {
    maxX = Math.max(maxX, x + w); maxY = Math.max(maxY, y + h);
  });
  const width = maxX + 32, height = maxY + 32;
  const wrapEl = $("#pj-tree");
  const avail = Math.max(240, (wrapEl ? wrapEl.clientWidth : 900) - 4);
  const fitScale = Math.min(1, avail / width);
  const zoom = state.treeZoom === "fit"
    ? Math.max(0.55, fitScale)
    : Math.max(0.4, Math.min(1.8, Number(state.treeZoom) || 1));
  state.treeScale = zoom;
  state.treeW = width;
  state.treeH = height;
  const animate = !!state.treeAnimate;
  state.treeAnimate = false;
  // 结构边换成流水线边：根→第一棒（受理）+ 规划→各工作流（派发）。
  // 语义边（通过/提议/立项/依赖/汇总）已在 data.edges 里（折叠变换重锚过）。
  // 同一条边可能同时由结构层和账本层给出：先合并去重，账本边优先
  // （它带真实 session_keys / gate，点开的抽屉才有内容）。
  const emap = {};
  const struct = [];
  const addE = (src, dst, label) => {
    if (src === dst || !pos[src] || !pos[dst] || emap[`flow:${src}:${dst}`]) return;
    const e = { id: `flow:${src}:${dst}`, kind: "flow", label, src, dst, struct: true,
      session_keys: [...((nodeById[src] || {}).session_keys || []),
                     ...((nodeById[dst] || {}).session_keys || [])] };
    emap[e.id] = e; struct.push(e);
  };
  const first = stages[1][0] || stages[2][0] || stages[4][0];
  if (first) addE(data.tree.id, first.id, "受理");
  childNodes.forEach((k) => addE(data.tree.id, k.id, "递归"));
  stages[2].forEach((p) => (p.children || []).forEach((w) => addE(p.id, w.id, "派发")));

  const edgeKey = (e) => `${e.src}|${e.dst}|${e.kind}|${e.label || ""}`;
  const byKey = new Map();
  struct.forEach((e) => byKey.set(edgeKey(e), e));
  (data.edges || []).forEach((e) => byKey.set(edgeKey(e), e));  // 账本边覆盖同名结构边
  const allEdges = [...byKey.values()].filter((e) => pos[e.src] && pos[e.dst]);
  allEdges.forEach((e, i) => {
    if (emap[e.id] && emap[e.id] !== e) e.id = `${e.id}#${i}`;
    emap[e.id] = e;
  });
  state.projectEdges = emap;

  // 入/出边端口：同一个节点有多条同类边时，沿节点边缘分散出口/入口，
  // 避免多条箭头叠在同一个点上被误读成重复边。
  const outGroups = {}, inGroups = {};
  allEdges.forEach((e) => {
    (outGroups[e.src] ||= []).push(e);
    (inGroups[e.dst] ||= []).push(e);
  });
  const edgePort = new Map();
  Object.values(outGroups).forEach((list) => list.forEach((e, i) => {
    edgePort.set(e, { ...(edgePort.get(e) || {}), oi: i, on: list.length });
  }));
  Object.values(inGroups).forEach((list) => list.forEach((e, i) => {
    edgePort.set(e, { ...(edgePort.get(e) || {}), ii: i, inn: list.length });
  }));
  const marker = `pt-${cssId(data.name || "x")}`;
  let s = `<svg viewBox="0 0 ${width} ${height}" xmlns="http://www.w3.org/2000/svg" style="width:${Math.round(width * zoom)}px;height:${Math.round(height * zoom)}px">`;
  s += `<defs><marker id="${marker}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="var(--dim)"/></marker></defs>`;

  // 阶段列头（替代旧分支淡色带：列名就是流水线阶段，一眼读出方向）
  stages.forEach((col, i) => {
    if (!col.length) return;
    s += `<text x="${xs[i]}" y="30" fill="var(--faint)" font-size="9" letter-spacing=".14em" style="font-family:var(--mono)">${esc(STAGE_CN[i])} · ${col.length}</text>`;
  });

  const portY = (box, idx, n) => {
    const [, y, , h] = box;
    if (!n || n <= 1) return y + h / 2;
    const span = Math.min(h * 0.7, Math.max(0, h - 24));
    return y + h / 2 - span / 2 + (span / (n - 1)) * idx;
  };
  const edgeStyle = (e) => {
    const isStruct = !!e.struct;
    return {
      color: isStruct ? "var(--faint)" : (
        e.kind === "dependency" ? "var(--c-teal)"
          : e.kind === "review" ? "var(--warn)"
            : e.kind === "rework" ? "var(--bad)"
              : e.kind === "flow" ? "var(--line)" : "var(--dim)"),
      width: isStruct ? 1.2 : 1.5,
      dash: isStruct ? "" : (e.kind === "dependency" ? "5 4" : e.kind === "rework" ? "2 4" : "4 5")
    };
  };
  const isCross = (e) => Math.abs(pos[e.src][0] - pos[e.dst][0]) >= 2;
  const groupKey = (e) => `${e.kind}|${e.label || ""}`;
  const outBy = new Map(), inBy = new Map(), depBy = new Map();
  allEdges.forEach((e) => {
    if (!isCross(e)) {
      if (e.kind === "dependency") {
        const k = `${e.dst}|${groupKey(e)}`;
        if (!depBy.has(k)) depBy.set(k, []);
        depBy.get(k).push(e);
      }
      return;
    }
    const ko = `${e.src}|${groupKey(e)}`;
    const ki = `${e.dst}|${groupKey(e)}`;
    if (!outBy.has(ko)) outBy.set(ko, []);
    outBy.get(ko).push(e);
    if (!inBy.has(ki)) inBy.set(ki, []);
    inBy.get(ki).push(e);
  });
  // 一对多 = 发布总线；多对一 = 汇入总线；同列依赖 = 每个目标一条汇流线。
  // 总线只画一次主干，分支/支线仍各带自己的 edge id，点哪条开哪条。
  const groupOf = new Map();
  const groups = [];
  let gidx = 0;
  const takeGroup = (type, list) => {
    if (list.length < 2) return;
    const g = { type, list, idx: gidx++ };
    list.forEach((e) => groupOf.set(e, g));
    groups.push(g);
  };
  outBy.forEach((list) => {
    if (list.length < 2) return;
    const ins = inBy.get(`${list[0].dst}|${groupKey(list[0])}`) || [];
    if (ins.length === 1) takeGroup("out", list);
  });
  inBy.forEach((list) => {
    if (list.length < 2 || groupOf.has(list[0])) return;
    const outs = outBy.get(`${list[0].src}|${groupKey(list[0])}`) || [];
    if (outs.length === 1) takeGroup("in", list);
  });
  depBy.forEach((list) => { if (list.length > 1) takeGroup("dep", list); });

  const edgeOpen = (e) => {
    const hot = state.projectSel && state.projectSel.type === "edge" && state.projectSel.id === e.id;
    s += `<g class="pt-edge${hot ? " sel" : ""}" data-edge="${esc(e.id)}" data-src="${esc(e.src)}" data-dst="${esc(e.dst)}" data-kind="${esc(e.kind || "")}" tabindex="0" role="button" aria-label="${esc(trEdgeLabel(e.label || e.kind || ""))}">`;
    s += `<title>${esc(trEdgeLabel(e.label || e.kind || ""))} · ${esc(e.src)} → ${esc(e.dst)}</title>`;
  };
  const edgeLine = (d, st, arrow) => {
    s += `<path class="pt-line" d="${d}" fill="none" stroke="${st.color}" stroke-width="${st.width}"${st.dash ? ` stroke-dasharray="${st.dash}"` : ""} stroke-opacity=".85"${arrow ? ` marker-end="url(#${marker})"` : ""}/>`;
  };
  const edgeHit = (d) => { s += `<path d="${d}" fill="none" stroke="transparent" stroke-width="16"/>`; };
  const edgeClose = () => { s += `</g>`; };
  const edgeLabelText = (e, n) => trEdgeLabel(e.label) + (n > 1 ? ` ×${n}` : "");
  const drawEdgeLabel = (x, y, anchor, color, text) => {
    s += `<text x="${x}" y="${y}" text-anchor="${anchor}" font-size="8.5" fill="${color}" style="paint-order:stroke;stroke:var(--bg);stroke-width:3px">${esc(text)}</text>`;
  };

  groups.forEach((g) => {
    const first = g.list[0];
    const st = edgeStyle(first);
    if (g.type === "out") {
      const a = pos[first.src], p0 = edgePort.get(first) || {};
      const y0 = portY(a, p0.oi, p0.on);
      const busX = a[0] + a[2] + 26 + (g.idx % 3) * 6;
      const ys = g.list.map((e) => {
        const p = edgePort.get(e) || {};
        return portY(pos[e.dst], p.ii, p.inn);
      });
      const minY = Math.min(y0, ...ys), maxY = Math.max(y0, ...ys);
      const trunk = `M${a[0] + a[2]},${y0} H${busX} M${busX},${minY} V${maxY}`;
      edgeOpen(first); edgeLine(trunk, st, false); edgeHit(trunk); edgeClose();
      g.list.forEach((e) => {
        const p = edgePort.get(e) || {};
        const y = portY(pos[e.dst], p.ii, p.inn);
        const d = `M${busX},${y} H${pos[e.dst][0]}`;
        edgeOpen(e); edgeLine(d, st, true); edgeHit(d); edgeClose();
      });
      drawEdgeLabel(busX + 6, (minY + maxY) / 2, "start", st.color, edgeLabelText(first, g.list.length));
    } else if (g.type === "in") {
      const b = pos[first.dst], p0 = edgePort.get(first) || {};
      const yT = portY(b, p0.ii, p0.inn);
      const busX = b[0] - 26 - (g.idx % 3) * 6;
      const ys = g.list.map((e) => {
        const p = edgePort.get(e) || {};
        return portY(pos[e.src], p.oi, p.on);
      });
      const minY = Math.min(yT, ...ys), maxY = Math.max(yT, ...ys);
      const trunk = `M${busX},${minY} V${maxY} M${busX},${yT} H${b[0]}`;
      edgeOpen(first); edgeLine(trunk, st, true); edgeHit(trunk); edgeClose();
      g.list.forEach((e) => {
        const a = pos[e.src], p = edgePort.get(e) || {};
        const y = portY(a, p.oi, p.on);
        const d = `M${a[0] + a[2]},${y} H${busX}`;
        edgeOpen(e); edgeLine(d, st, false); edgeHit(d); edgeClose();
      });
      drawEdgeLabel(busX - 6, (minY + maxY) / 2, "end", st.color, edgeLabelText(first, g.list.length));
    } else {
      const b = pos[first.dst], p0 = edgePort.get(first) || {};
      const yT = portY(b, p0.ii, p0.inn);
      const busX = Math.max(...g.list.map((e) => pos[e.src][0] + pos[e.src][2]), b[0] + b[2]) + 10 + (g.idx % 5) * 5;
      const ys = g.list.map((e) => {
        const p = edgePort.get(e) || {};
        return portY(pos[e.src], p.oi, p.on);
      });
      const minY = Math.min(yT, ...ys), maxY = Math.max(yT, ...ys);
      const xT = b[0] + b[2];
      const trunk = `M${busX},${minY} V${maxY} M${busX},${yT} H${xT}`;
      edgeOpen(first); edgeLine(trunk, st, true); edgeHit(trunk); edgeClose();
      g.list.forEach((e) => {
        const a = pos[e.src], p = edgePort.get(e) || {};
        const y = portY(a, p.oi, p.on);
        const d = `M${a[0] + a[2]},${y} H${busX}`;
        edgeOpen(e); edgeLine(d, st, false); edgeHit(d); edgeClose();
      });
      drawEdgeLabel(busX + 6, (minY + maxY) / 2, "start", st.color, edgeLabelText(first, g.list.length));
    }
  });

  const labelCounts = {};
  allEdges.forEach((e) => {
    if (e.label && e.label !== "流程") labelCounts[e.label] = (labelCounts[e.label] || 0) + 1;
  });
  const groupedLabels = new Set(groups.map((g) => g.list[0].label).filter(Boolean));
  const _edgeLabeled = new Set();
  const normalRoute = (e, a, b) => {
    const p = edgePort.get(e) || { oi: 0, on: 1, ii: 0, inn: 1 };
    if (Math.abs(a[0] - b[0]) < 2) {
      const x1 = a[0] + a[2], y1 = portY(a, p.oi, p.on);
      const x2 = b[0] + b[2], y2 = portY(b, p.ii, p.inn);
      const lane = Math.max(x1, x2) + 10;
      return { d: `M${x1},${y1} H${lane} V${y2} H${x2}`, lx: lane + 6, ly: (y1 + y2) / 2, same: true };
    }
    const x1 = a[0] + a[2], y1 = portY(a, p.oi, p.on);
    const x2 = b[0], y2 = portY(b, p.ii, p.inn);
    const mx = (x1 + x2) / 2;
    return { d: `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`, lx: mx, ly: (y1 + y2) / 2 - 4, same: false };
  };
  allEdges.forEach((e) => {
    if (groupOf.has(e)) return;
    const a = pos[e.src], b = pos[e.dst];
    if (!a || !b) return;
    const st = edgeStyle(e);
    const { d, lx, ly, same } = normalRoute(e, a, b);
    edgeOpen(e); edgeLine(d, st, true); edgeHit(d); edgeClose();
    if (e.label && e.label !== "流程" && !groupedLabels.has(e.label) && !_edgeLabeled.has(e.label)) {
      _edgeLabeled.add(e.label);
      drawEdgeLabel(lx, ly, same ? "start" : "middle", st.color, edgeLabelText(e, labelCounts[e.label] || 1));
    }
  });

  let nodeSeq = 0;
  // 折叠检查者的行文案：明确写出「检查者 / 审查次数 / 结局 / 详情」，
  // 折叠的是独立盒子，不是入口本身。
  const _chipParts = (rv) => {
    const sub = String(rv.sub || "");
    const mark = rv.state === "done" ? "✓" : rv.state === "bad" ? "✗"
      : rv.state === "warn" ? "!" : rv.state === "current" ? "…" : "";
    const m = sub.match(/(\d+)\s*次/);
    const r = sub.match(/(\d+)\s*轮/);
    let count;
    if (m) count = tr(m[1] + " 次", m[1] + "×");
    else if (/薄调用/.test(sub)) count = tr("审查", "review");
    else if (r) count = tr(r[1] + " 轮", r[1] + " rounds");
    else count = tr("审查", "review");
    return { count, mark };
  };
  // 递归三角单元徽章（B0b 字段非默认才渲染）：根节点=深度/控制态/终局，
  // 工作流节点=相位（EXEC）/契约 pin/返工轮/控制态。explorer、active 等
  // 默认值不画——避免满屏徽标稀释信息。
  const UNIT_CS_COL = { paused: "var(--warn)", suspended: "var(--bad)", quarantined: "var(--bad)" };
  const unitBadges = (n) => {
    const b = [];
    const nOr = (v) => Number(v) || 0;
    if (n.kind === "topic") {
      if (nOr(n.depth) > 0) b.push(["D" + nOr(n.depth), "var(--c-teal)"]);
      if (n.control_state && n.control_state !== "active")
        b.push([String(n.control_state).toUpperCase(), UNIT_CS_COL[n.control_state] || "var(--dim)"]);
      if (n.terminal_outcome)
        b.push([String(n.terminal_outcome).toUpperCase(),
          n.terminal_outcome === "succeeded" ? "var(--ok)"
            : n.terminal_outcome === "partial" ? "var(--warn)" : "var(--bad)"]);
    } else if (n.scope === "workstream") {
      if (n.role_phase === "executor") b.push(["EXEC", "var(--c-teal)"]);
      const pins = Object.keys(n.contract_pins || {}).length;
      if (pins) b.push(["PIN×" + pins, "var(--c-teal)"]);
      if (nOr(n.rework_round) > 0) b.push(["RW" + nOr(n.rework_round), "var(--warn)"]);
      if (n.ws_control && n.ws_control !== "active")
        b.push([String(n.ws_control).toUpperCase(), UNIT_CS_COL[n.ws_control] || "var(--dim)"]);
      if (n.ws_terminal)
        b.push([String(n.ws_terminal).toUpperCase(),
          n.ws_terminal === "succeeded" ? "var(--ok)" : "var(--bad)"]);
    }
    return b;
  };
  const drawNode = (n) => {
    if (hidden[n.id]) return;
    const collapsed = isCollapsed(n);
    const [x, y, w, h] = pos[n.id];
    const col = _treeColor(n);
    const revs = collapsed ? [] : (n.reviews || []);
    const ub = unitBadges(n);
    const ubTxt = ub.map(([t]) => t).join(" · ");
    const chipH = revs.length ? revs.length * 19 + 6 : 0;
    const baseY = y + h - chipH;
    const hot = state.projectSel && state.projectSel.type === "node" && state.projectSel.id === n.id;
    const title = _tw(trTitle(n.title), Math.floor((w - 62) / 6.4));
    const sub = _tw(trSub(n.sub), Math.floor((w - 24) / 6.0));
    const roleCol = n.kind === "agent" ? (TREE_ROLE[n.role] || "var(--accent)") : "var(--faint)";
    s += `<g class="pt-node${hot ? " sel" : ""}${n.state === "current" ? " live" : ""}" data-node="${esc(n.id)}" data-missing="${n.missing ? "1" : ""}" data-child-topic="${esc(n.child_topic || "")}" style="--i:${nodeSeq++}" tabindex="0" role="button" aria-label="${esc(trTitle(n.title))}">`;
    s += `<title>${esc(trTitle(n.title) + "\n" + trSub(n.sub) + "\n" + (TREE_KIND_CN[n.kind] || n.kind) + (ubTxt ? "\n" + ubTxt : ""))}</title>`;
    s += `<rect class="pt-bg" x="${x}" y="${y}" width="${w}" height="${h}" rx="0" fill="var(--bg)" stroke="var(--line-soft)" stroke-width="1"/>`;
    s += `<rect x="${x}" y="${y}" width="2" height="${h}" fill="${col}"/>`;
    s += `<text class="pt-title" x="${x + 14}" y="${y + 21}" fill="var(--fg)" font-size="${n.kind === "topic" ? 13.5 : 11.5}" font-weight="500">${esc(title)}</text>`;
    s += `<text x="${x + 14}" y="${y + 38}" fill="var(--dim)" font-size="9.5">${esc(sub)}</text>`;
    const kindTxt = n.kind === "agent" ? String(n.role || "agent").toUpperCase() : tr(TREE_KIND_CN[n.kind] || n.kind, TREE_KIND_EN[n.kind] || n.kind).toUpperCase();
    s += `<text x="${x + w - 9}" y="${y + 13}" text-anchor="end" fill="${roleCol}" font-size="8" style="font-family:var(--mono);letter-spacing:.08em">${esc(kindTxt)}</text>`;
    // 单元折叠 chevron：有下级单元才画。折叠=▸+隐藏计数，展开=⌄；
    // 点击只切折叠不进抽屉（stopPropagation），状态跨轮询持久。
    if ((n.children || []).length) {
      const hid = hiddenCount[n.id] || 0;
      const cx = x + w - 10 - kindTxt.length * 5.2 - 16;
      s += `<g class="pt-col${collapsed ? " on" : ""}" data-node="${esc(n.id)}" tabindex="0" role="button" aria-label="${esc(collapsed ? tr("展开下级单元", "Expand child units") : tr("收起下级单元", "Collapse child units"))}"><title>${esc(collapsed ? tr(`展开 ${hid} 个下级单元`, `expand ${hid} units`) : tr("收起下级单元", "collapse units"))}</title>`;
      s += `<rect x="${cx - 8}" y="${y + 4}" width="22" height="17" fill="transparent"/>`;
      s += collapsed
        ? `<path d="M${cx},${y + 9} l4.5,3.5 l-4.5,3.5" fill="none" stroke="var(--dim)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>`
        : `<path d="M${cx - 3.5},${y + 10.5} L${cx},${y + 14} L${cx + 3.5},${y + 10.5}" fill="none" stroke="var(--dim)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>`;
      if (collapsed && hid) {
        s += `<text x="${cx + 7}" y="${y + 16.5}" fill="var(--faint)" font-size="8" style="font-family:var(--mono)">+${hid}</text>`;
      }
      s += `</g>`;
    }
    if (n.verify_commands && n.verify_commands.length) {
      s += `<text x="${x + 13}" y="${baseY - 9}" fill="var(--c-teal)" font-size="9">${esc(tr("验收", "Verify"))} ${n.verify_commands.length}</text>`;
    }
    // 单元徽章行：右上角自右向左排（给"current"呼吸点让位）。
    if (ub.length) {
      let bx = x + w - (n.state === "current" ? 20 : 10);
      for (let i = ub.length - 1; i >= 0; i--) {
        const [ut, uc] = ub[i];
        bx -= ut.length * 5.6 + 3;
        s += `<text x="${bx}" y="${y + 27}" fill="${uc}" font-size="8" style="font-family:var(--mono);letter-spacing:.05em">${esc(ut)}</text>`;
        bx -= 8;
      }
    }
    if ((n.session_keys || []).length) {
      // 会话芯片可点：从拓扑直达这个单元的对话（默认就落在对话页）。
      s += `<g class="pt-sess" data-node="${esc(n.id)}" tabindex="0" role="button" aria-label="${esc(tr("打开会话", "Open conversations"))}"><title>${esc(tr("点开对话", "open conversations"))}</title><text x="${x + w - 10}" y="${baseY - 9}" text-anchor="end" fill="var(--accent)" font-size="9">${esc(tr("会话", "Sessions"))} ${n.session_keys.length}</text></g>`;
    }
    // 折叠的检查者：完整一行，左侧写明检查者，右侧写明「详情 ›」。
    // 点这一行 = 打开检查者节点：会话 / 审查事件 / 介入入口照旧。
    revs.forEach((rv, i) => {
      const cw = w - 16;
      const cx = x + 8;
      const cy = y + h - 22 - i * 19;
      const rcol = TREE_STATE[rv.state] || "var(--warn)";
      const rhot = state.projectSel && state.projectSel.type === "node" && state.projectSel.id === rv.id;
      const parts = _chipParts(rv);
      s += `<g class="pt-chip${rhot ? " sel" : ""}" data-node="${esc(rv.id)}" tabindex="0" role="button" aria-label="${esc(tr("打开检查者详情", "Open checker details"))}">`;
      s += `<title>${esc(trTitle(rv.title) || "checker")} · ${esc(trSub(rv.sub))} · ${esc(tr("点开检查者详情", "open checker details"))}</title>`;
      s += `<rect x="${cx}" y="${cy}" width="${cw}" height="17" fill="var(--panel-2)" stroke="${rcol}" stroke-opacity=".55"/>`;
      s += `<rect x="${cx}" y="${cy}" width="2" height="17" fill="${rcol}"/>`;
      s += `<text x="${cx + 9}" y="${cy + 12}" fill="${rcol}" font-size="8.5" style="font-family:var(--mono);letter-spacing:.06em">${esc(tr("检查者", "CHECKER"))}</text>`;
      s += `<text x="${cx + 58}" y="${cy + 12}" fill="var(--dim)" font-size="8.5">${esc(parts.count)}</text>`;
      s += `<text x="${cx + cw - 8}" y="${cy + 12}" text-anchor="end" fill="${rcol}" font-size="8.5">${esc((parts.mark ? parts.mark + " " : "") + tr("详情 ›", "Open ›"))}</text>`;
      s += `</g>`;
    });
    if (n.state === "current") {
      s += `<circle cx="${x + w - 10}" cy="${y + 26}" r="3" fill="${col}"><animate attributeName="opacity" values="1;.25;1" dur="2.4s" repeatCount="indefinite"/></circle>`;
    }
    s += `</g>`;
    (n.children || []).forEach(drawNode);
  };
  drawNode(data.tree);
  // 递归子容器节点（不在 data.tree 里，但 pos 已就位）逐个绘制
  childNodes.forEach(drawNode);
  s += `</svg>`;
  const wrap = $("#pj-tree");
  const sl = wrap.scrollLeft, st = wrap.scrollTop;
  replaceHTML(wrap, s);
  wrap.scrollLeft = sl; wrap.scrollTop = st;
  wrap.classList.toggle("enter", animate);
  if (animate) setTimeout(() => wrap.classList.remove("enter"), 1250);
  const zoomEl = $("#pj-zoom");
  if (zoomEl) zoomEl.textContent = Math.round(zoom * 100) + "%";
  const fitBtn = $('#tree-tools [data-z="fit"]');
  if (fitBtn) fitBtn.classList.toggle("on", state.treeZoom === "fit");
  const oneBtn = $('#tree-tools [data-z="one"]');
  if (oneBtn) oneBtn.classList.toggle("on", state.treeZoom === 1);
  let agentN = 0;
  _treeWalk(data.tree, (n) => { if (n.kind === "agent") agentN += 1; });
  $("#pj-tree-note").textContent = `${agentN} ${tr("个 agent", "agents")} · ${tr("点节点看会话 · 点 chevron 折叠/展开下级 · 点底部检查者行看审查 · 点连线看交接", "node = session · chevron = fold units · checker row = review · link = handoff")} · Ctrl ${tr("滚轮缩放 · 拖动平移", "wheel zoom · drag to pan")}`;
  viewKey = sigHash([state.projectSel && state.projectSel.id, state.treeCollapsed,
    state.treeZoom, state.treeScale, state.topicError, state.lang]);
  state.projectTreeSig = dataHash + "|" + viewKey;
}

function focusTreeTrigger(selector, attr, value) {
  const trigger = $$(selector).find((item) => item.dataset[attr] === value);
  if (trigger && trigger.focus) trigger.focus({ preventScroll: true });
}
function openTreeNode(id) {
  if (!state.projectTree) return;
  const n = _treeFind(state.projectTree.tree, id);
  if (!n) return;
  state.projectSel = { type: "node", id, node: n };
  state.treeTab = "sessions";
  state.chatSeq = {}; state.chatOffset = {}; state.chatMode = "steer"; state.chatAnimate = true;
  state.chatFocus = "";   // 换节点 = 换对话面；聚焦态不跨节点携带
  renderProjectTree(state.projectTree);
  focusTreeTrigger("#pj-tree [data-node]", "node", id);
  openTreeDrawer();
}
// 折叠状态按项目持久化（localStorage）：用户收起的枝下次回来还是收起
// 的——阅读布局是个人习惯，不该每次刷新都重排。
function _foldKey() { return "agentstack.fold." + (state.project || ""); }
function _saveFold() {
  try { localStorage.setItem(_foldKey(), JSON.stringify(state.treeCollapsed || {})); }
  catch (e) { /* 隐私模式：只对本会话生效 */ }
}
function _loadFold() {
  try {
    const v = JSON.parse(localStorage.getItem(_foldKey()) || "{}");
    state.treeCollapsed = (v && typeof v === "object" && !Array.isArray(v)) ? v : {};
  } catch (e) { state.treeCollapsed = {}; }
}
function toggleTreeNode(id) {
  if (!state.projectTree) return;
  const c = state.treeCollapsed || (state.treeCollapsed = {});
  if (c[id]) delete c[id]; else c[id] = true;
  _saveFold();
  renderProjectTree(state.projectTree);
}
function focusChat(key) {
  // 会话槽聚焦：多会话节点逐条会话展开看；再点一次回到全部合并视图。
  state.chatFocus = state.chatFocus === key ? "" : key;
  renderChatSources(state.projectSel);
  loadTreeChat(state.projectSel);
}
function openTreeEdge(id) {
  const e = (state.projectEdges || {})[id];
  if (!e) return;
  state.projectSel = { type: "edge", id, edge: e };
  state.treeTab = "sessions";   // 边的第一页是「交接」，不是复读两端会话
  state.chatSeq = {}; state.chatOffset = {}; state.chatMode = "steer"; state.chatAnimate = true;
  state.chatFocus = "";
  renderProjectTree(state.projectTree);
  focusTreeTrigger("#pj-tree [data-edge]", "edge", id);
  openTreeDrawer();
}
function openTreeDrawer() {
  const already = $("#tree-drawer").classList.contains("on");
  $("#tree-scrim").classList.add("on");
  $("#tree-drawer").classList.add("on");
  $("#tree-drawer").setAttribute("aria-hidden", "false");
  renderTreeDrawer();
  if (already) $("#tree-drawer .drw-close").focus();
  else openOverlay($("#tree-drawer"), $("#tree-drawer .drw-close"));
}
function closeTreeDrawer() {
  $("#tree-scrim").classList.remove("on");
  $("#tree-drawer").classList.remove("on");
  if (state.projectSel) {
    state.projectSel = null;
    state.quadSelected = ""; state.quadUnitDetail = null;
    if (state.quadTree) renderQuadTree(state.quadTree);
    else if (state.projectTree) renderProjectTree(state.projectTree);
  }
  closeOverlay($("#tree-drawer"));
  $("#tree-drawer").setAttribute("aria-hidden", "true");
}

function _selNode(s) { return s && ["node", "quad"].includes(s.type) ? s.node : null; }
function _selEdge(s) { return s && s.type === "edge" ? s.edge : null; }
function _selKeys(s) {
  if (!s) return [];
  const node = _selNode(s), edge = _selEdge(s);
  return [...new Set(((node ? node.session_keys : edge && edge.session_keys) || []))];
}
function _findTreeNode(id) {
  if (!state.projectTree) return null;
  return _treeFind(state.projectTree.tree, id);
}
function _peerTitle(id) {
  const edges = Object.values(state.projectEdges || {});
  const out = edges.filter((e) => e.src === id && e.dst !== id);
  const pick = out.find((e) => e.kind === "review")
    || out.find((e) => e.kind === "flow")
    || out.find((e) => e.kind === "rework");
  if (pick) return (_findTreeNode(pick.dst) || {}).title || "";
  const inc = edges.find((e) => e.dst === id && e.kind !== "dependency");
  return inc ? ((_findTreeNode(inc.src) || {}).title || "") : "";
}
function _keyOwner(key) {
  let owner = null;
  if (!state.projectTree) return null;
  _treeWalk(state.projectTree.tree, (n) => {
    if ((n.session_keys || []).includes(key)) owner = n;
  });
  return owner;
}
function _selMeta(s) {
  if (!s) return "";
  if (["node", "quad"].includes(s.type)) {
    const n = s.node;
    const revs = n.reviews || [];
    // 递归三角单元行（B0b）：默认值一律不渲染（explorer/active/0/空）。
    const nOr = (v) => Number(v) || 0;
    const unit = [];
    if (nOr(n.depth) > 0) unit.push([tr("递归深度", "Depth"), "D" + nOr(n.depth)]);
    if ((n.child_topics || []).length) unit.push([tr("子容器", "Child topics"), String(n.child_topics.length)]);
    if (n.control_state && n.control_state !== "active") unit.push([tr("控制态", "Control"), esc(n.control_state)]);
    if (n.terminal_outcome) unit.push([tr("终局判定", "Outcome"), esc(n.terminal_outcome)]);
    if (n.budget_state && n.budget_state !== "ok") {
      const b = n.budget || {};
      const susH = n.budget_state === "suspended" && Number(n.suspend_ts) > 0
        ? Math.max(0.1, Math.round((Date.now() / 1000 - n.suspend_ts) / 360) / 10) : 0;
      unit.push([tr("预算闸", "Budget"), `${esc(n.budget_state)}${susH ? ` · 已挂起 ${susH}h/72h` : ""}`
        + (b.max_calls ? ` · calls≤${esc(b.max_calls)}` : "")
        + (b.max_tokens ? ` · tokens≤${esc(b.max_tokens)}` : "")
        + (b.max_active_wall_h ? ` · wall≤${esc(b.max_active_wall_h)}h` : "")]);
    }
    if (nOr(n.escalation_round) > 0 || nOr(n.repair_round) > 0)
      unit.push([tr("升级 / 修复", "Esc / repair"), `${nOr(n.escalation_round)} / ${nOr(n.repair_round)}`]);
    if (nOr(n.skeleton_version) > 0) unit.push([tr("骨架版本", "Skeleton"), "v" + nOr(n.skeleton_version)]);
    if (nOr(n.roster_count) > 0) {
      unit.push([tr("join roster", "Roster"), String(nOr(n.roster_count))]);
      // 容器节点给出 roster 明细：每个成员的 kind/join 资格/退役态——
      // 聚合闸（全部 resolved 才 join）的账面在这里可查。
      const roster = ((state.projectDetail || {}).roster) || [];
      if (n.kind === "topic" && roster.length) {
        unit.push([tr("成员", "Members"), roster.slice(0, 8).map((r) =>
          `${esc(short(r.unit_id || "?", 22))}（${r.unit_kind === "topic" ? tr("容器", "topic") : tr("工作流", "ws")}`
          + `${r.retired ? " · " + tr("已退役", "retired") : r.required_for_join ? " · join" : ""}）`
        ).join("、") + (roster.length > 8 ? tr(` …共 ${roster.length}`, ` …of ${roster.length}`) : "")]);
      }
    }
    if ((n.degraded || []).length) unit.push([tr("降级标记", "Degraded"), esc((n.degraded || []).join("、"))]);
    if (n.scope === "workstream") {
      if (n.role_phase && n.role_phase !== "explorer") unit.push([tr("角色相位", "Role phase"), esc(n.role_phase)]);
      const pins = Object.entries(n.contract_pins || {});
      if (pins.length) unit.push([tr("契约 pin", "Contract pins"),
        pins.map(([k, v]) => `${esc(short(k, 48))}→v${esc(v)}`).join("；")]);
      if (nOr(n.rework_round) > 0) unit.push([tr("返工轮", "Rework"), String(nOr(n.rework_round))]);
      if (nOr(n.supplement_rounds) > 0) unit.push([tr("补充探索", "Supplement"), String(nOr(n.supplement_rounds))]);
      if (n.digest_ref) unit.push([tr("digest", "Digest"), tr("已注入", "injected")]);
      if (n.dispatch_id) unit.push([tr("派发 id", "Dispatch"), esc(short(n.dispatch_id, 36))]);
      if (n.ws_control && n.ws_control !== "active") unit.push([tr("控制态", "Control"), esc(n.ws_control)]);
      if (n.ws_terminal) unit.push([tr("终局判定", "Outcome"), esc(n.ws_terminal)]);
    }
    return `<div class="drw-meta">
      <span class="k">${tr("类型", "Type")}</span><span class="v">${esc(tr(TREE_KIND_CN[n.kind] || n.kind, TREE_KIND_EN[n.kind] || n.kind))}${n.role ? " · " + esc(n.role) : ""}${n.phase ? " · " + esc(phaseLabel(n.phase)) : ""}</span>
      <span class="k">${tr("状态", "Status")}</span><span class="v">${esc(statusLabel(n.state))}</span>
      ${n.unit_id ? `<span class="k">${tr("单元 id", "Unit id")}</span><span class="v mono">${esc(short(n.unit_id, 40))}</span>` : ""}
      ${unit.map(([k, v]) => `<span class="k">${k}</span><span class="v mono">${v}</span>`).join("")}
      ${n.scope ? `<span class="k">${tr("默认介入", "Default intervention")}</span><span class="v mono">${esc(n.scope)}${n.target ? ":" + esc(n.target) : ""}</span>` : ""}
      ${n.model ? `<span class="k">${tr("模型", "Model")}</span><span class="v mono">${esc(n.model)}</span>` : ""}
      ${n.part ? `<span class="k">${tr("部分", "Part")}</span><span class="v">${esc(n.part)}</span>` : ""}
      ${revs.length ? `<span class="k">${tr("检查者", "Checker")}</span><span class="v">${revs.map((rv) =>
        `<button class="linkish" onclick="openTreeNode('${jsArg(rv.id)}')">${esc(trTitle(rv.title))} · ${esc(tr("查看", "open"))} ›</button>`).join(" ")}</span>` : ""}
      ${n.role === "checker" ? `<span class="k">${tr("审查对象", "Reviews")}</span><span class="v"><button class="linkish" onclick="openTreeNode('${jsArg((_treeParent(n.id) || {}).id || "")}')">${esc(trTitle(_peerTitle(n.id)) || tr("生产者", "producer"))} →</button></span>` : ""}
    </div>`;
  }
  const e = s.edge;
  return `<div class="drw-meta">
    <span class="k">${tr("类型", "Type")}</span><span class="v">${esc(e.kind)} · ${esc(trEdgeLabel(e.label))}</span>
    <span class="k">${tr("方向", "Direction")}</span><span class="v mono">${esc(e.src)} → ${esc(e.dst)}</span>
    ${e.gate ? `<span class="k">${tr("审查判位", "Review gate")}</span><span class="v mono">${esc(e.gate)}</span>` : ""}
  </div>`;
}
function _selEvidence(s) {
  const n = _selNode(s);
  if (!n) return "";
  const rows = [];
  if (n.write_set?.length) rows.push(["写集", n.write_set.join("、")]);
  if (n.depends_on?.length) rows.push(["依赖", n.depends_on.join("、")]);
  if (n.verify_commands?.length) rows.push(["验收命令", n.verify_commands.join(" ; ")]);
  if (n.evidence) rows.push(["证据", n.evidence]);
  if (n.last_defects?.length) rows.push(["最近缺陷", n.last_defects.join("；")]);
  return rows.length ? `<div class="drw-meta">${rows.map(([k, v]) =>
    `<span class="k">${esc(k)}</span><span class="v${k === "写集" || k === "依赖" || k === "验收命令" ? " mono" : ""}">${esc(v)}</span>`).join("")}</div>` : "";
}
function _eventSummary(e) {
  const skip = new Set(["ts", "event", "kind", "topic", "id"]);
  return Object.entries(e).filter(([k, v]) => !skip.has(k) && v !== null && v !== ""
    && v !== 0 && v !== false).slice(0, 9)
    .map(([k, v]) => `${k}=${short(typeof v === "object" ? JSON.stringify(v) : String(v), 140)}`)
    .join(" · ");
}
function _selectionEvents(sel, reviewOnly) {
  const node = _selNode(sel), edge = _selEdge(sel);
  const projectEvents = (state.projectDetail && state.projectDetail.events) || [];
  const evs = node && node.unit_id
    ? [...projectEvents, ...(node.events || [])] : projectEvents;
  const prefixes = (node ? node.event_prefixes : edge.event_prefixes) || [];
  const gate = edge && edge.gate ? edge.gate : (node && node.gate ? node.gate : "");
  const target = node && node.target ? node.target : "";
  // 没有 gate / 前缀的边（结构边、汇总边）不能把全项目的 review 都算到自己头上；
  // 只用两端节点 id 或工作流 target 做归属过滤，匹配不到就是没有本边记录。
  const loose = edge && !gate && !prefixes.length;
  const looseIds = loose ? [edge.src, edge.dst,
    (_findTreeNode(edge.src) || {}).target, (_findTreeNode(edge.dst) || {}).target].filter(Boolean) : [];
  const match = (e, withTarget) => {
    const n = String(e.event || "");
    if (reviewOnly && !/\.review$/.test(n)) return false;
    if (gate && !n.startsWith(gate + ".")) return false;
    if (prefixes.length && !prefixes.some((p) => n.startsWith(p))) return false;
    if (looseIds.length && !looseIds.some((id) => JSON.stringify(e).includes(id))) return false;
    if (withTarget && target && !JSON.stringify(e).includes(target)) return false;
    return true;
  };
  let rows = evs.filter((e) => match(e, true));
  if (!rows.length && target) rows = evs.filter((e) => match(e, false));
  return rows.slice().sort((a, b) => String(a.ts || "").localeCompare(String(b.ts || "")));
}
function _chatScope(sel) {
  const node = _selNode(sel), edge = _selEdge(sel);
  if (node) return { scope: node.scope || "topic", target: node.target || "" };
  const a = _findTreeNode(edge.src), b = _findTreeNode(edge.dst);
  const all = [a, b].filter(Boolean);
  const pick = all.find((n) => n.role === "checker" && n.scope === "final")
    || all.find((n) => n.role !== "checker" && n.scope)
    || all.find((n) => n.scope) || { scope: "topic", target: "" };
  return { scope: pick.scope || "topic", target: pick.target || "" };
}
function _primaryTitle(sel) {
  const node = _selNode(sel);
  if (node) return trTitle(node.title);
  const src = _findTreeNode(sel.edge.src);
  return src ? trTitle(src.title) : sel.edge.src;
}
function _chatAvatar(from) {
  const s = String(from || "");
  if (s === "人") return tr("人", "H");
  if (s.includes("控制")) return tr("控", "C");
  if (s.toLowerCase().includes("checker")) return "C";
  if (s.toLowerCase().includes("planner")) return "P";
  if (s.toLowerCase().includes("assembler")) return "A";
  if (s.toLowerCase().includes("explorer")) return "X";
  if (s.toLowerCase().includes("executor")) return "E";
  if (s.toLowerCase().startsWith("tool")) return "T";
  return s.replace(/[^\w\u4e00-\u9fa5]/g, "").slice(0, 1).toUpperCase() || "A";
}
function _cleanChatContent(s) {
  s = String(s || "");
  if (/^\s*<audio[\s>]/i.test(s)) return "（语音朗读消息，已折叠）";
  return s.replace(/<audio[\s\S]*?<\/audio>/gi, "（语音朗读消息）");
}
function _chatBubble(m) {
  const cls = m.out ? "out" : "in";
  const extra = m.kind === "review" ? " review" : m.kind === "human" ? " human" : m.kind === "tool" ? " tool" : "";
  const when = m.ts ? String(m.ts).slice(5, 16).replace("T", " ") : "";
  const content = _cleanChatContent(m.content);
  const long = content.length > 700;
  return `<div class="chat-msg ${cls}${extra}"${m.id ? ` id="${esc(m.id)}"` : ""}>
    <div class="chat-ava" title="${esc(m.from)}">${esc(_chatAvatar(m.from))}</div>
    <div class="chat-bubble">
      <div class="chat-meta"><b>${esc(m.from)}</b><span class="arr">→</span><span>${esc(m.to)}</span>
        ${when ? `<span class="ts">${esc(when)}</span>` : ""}<span class="src">${esc(m.source || "")}</span>
        ${m.content_truncated ? `<span class="src" title="${esc(tr("此条正文超过显示上限", "message body exceeded the display limit"))}">${esc(tr("正文已截断", "body truncated"))}</span>` : ""}
        <button class="chat-copy" type="button" aria-label="复制这条消息" title="复制内容">复制</button></div>
      <div class="chat-body${long ? " clamp" : ""}"${long ? ' onclick="this.classList.toggle(\'clamp\')" title="点击展开/收起"' : ""}>${esc(content)}</div>
    </div></div>`;
}
function renderChatSources(sel) {
  const keys = _selKeys(sel);
  const sess = (state.projectTree && state.projectTree.sessions) || [];
  const smap = {};
  sess.forEach((x) => { smap[x.key] = x; });
  const node = _selNode(sel);
  const edge = _selEdge(sel);
  if (edge) {
    // 边不是第二个会话页：这里只列「本边审查与交接」，
    // 完整会话去两端 agent 节点看。
    $("#chat-srcs").innerHTML = `<span class="chat-src wide"><b>${esc(tr("本边审查与交接", "Review & handoff on this link"))}</b> · ${esc(tr("完整会话在两端节点", "full sessions live under the endpoint nodes"))}</span>`;
    return;
  }
  const a = node;
  const b = null;
  const primary = a ? trTitle(a.title) : "—";
  const other = node ? (trTitle(_peerTitle(node.id)) || tr("控制面", "control plane")) : "—";
  const head = `<span class="chat-src"><b>${esc(primary)}</b> ⇄ <b>${esc(other)}</b></span>`;
  // 会话槽聚焦（2026-11-17 用户口径：每个对话可展开）：点会话键=只展开
  // 这一slot的对话，再点一次回到全部合并。聚焦态由 state.chatFocus 记，
  // 5s 轮询重渲染不丢。
  $("#chat-srcs").innerHTML = head
    + (keys.length ? (state.chatFocus ? `<span class="chat-src focus" onclick="focusChat('${jsArg(state.chatFocus)}')" title="${esc(tr("回到全部会话合并视图", "back to merged view"))}"><b>${esc(tr("全部", "All"))}</b></span>` : "")
      + keys.map((k) => {
        const m = smap[k] || {};
        const hist = m.history || [];
        const seq = state.chatSeq[k] ?? -1;
        const opts = hist.length > 1
          ? `<select title="${esc(tr("切换历史会话", "Switch historical session"))}" onchange="setChatSeq('${esc(k)}', this.value)">
              <option value="-1"${seq === -1 ? " selected" : ""}>${esc(tr("当前", "Current"))}</option>
              ${hist.map((h, i) => `<option value="${i}"${seq === i ? " selected" : ""}>#${i + 1} ${esc(String(h.at || "").slice(5, 10))}</option>`).join("")}
            </select>` : "";
        return `<span class="chat-src focus${state.chatFocus === k ? " on" : ""}" onclick="focusChat('${jsArg(k)}')" title="${esc(tr("点击只展开这条会话", "click to expand only this conversation"))}"><b>${esc(k)}</b><small>${hist.length} 段</small>${opts}</span>`;
      }).join("")
      : `<span class="chat-src wide"><b>${esc(tr("无独立会话槽", "No dedicated session slot"))}</b> · ${esc(tr("只显示审查事件 / 人介入", "only review events / human interventions are shown"))}</span>`);
}
function setChatSeq(key, seq) {
  state.chatSeq[key] = Number(seq);
  state.chatAnimate = true;
  loadTreeChat(state.projectSel);
}
function chatCachePut(key, value) {
  state.chatCache[key] = value;
  state.chatCacheAt[key] = Date.now();
  state.chatCacheWeight[key] = (value.messages || []).reduce((n, m) =>
    n + String(m.content || "").length, 0);
  const keys = Object.keys(state.chatCache);
  let weight = keys.reduce((n, k) => n + (state.chatCacheWeight[k] || 0), 0);
  const oldest = keys.sort((a, b) => (state.chatCacheAt[a] || 0) - (state.chatCacheAt[b] || 0));
  while ((keys.length > 16 || weight > 4000000) && keys.length > 1) {
    const victim = oldest.shift();
    weight -= state.chatCacheWeight[victim] || 0;
    delete state.chatCache[victim];
    delete state.chatCacheAt[victim];
    delete state.chatCacheWeight[victim];
  }
}
async function loadTreeChat(sel, opts = {}) {
  const log = $("#chat-log");
  if (!log || !sel) return;
  // live=true：5s 轮询的实时跟进——只对「当前会话」(seq=-1) 绕过缓存取新，
  // 历史会话照旧走缓存；内容没变就不重绘（保住用户展开的长消息与滚动位）。
  const live = !!(opts && opts.live);
  const token = ++state.chatLoad;
  const edgeSel = _selEdge(sel);
  // 边视图只读「这条边的审查/交接」，不复读两端会话——
  // 两端的完整会话已经在各自 agent 节点里，避免同一段话看两遍。
  const keys = edgeSel ? [] : _selKeys(sel);
  // 会话槽聚焦：只展开聚焦的那条（focusChat 切换），空=全部合并。
  const shown = state.chatFocus && keys.includes(state.chatFocus)
    ? [state.chatFocus] : keys;
  const data = {};
  if (shown.length) {
    if (!live) log.innerHTML = '<div class="chat-empty">读取会话记录…</div>';
    await Promise.all(shown.map(async (key) => {
      const seq = state.chatSeq[key] ?? -1;
      const ck = `${state.project}||${key}||${seq}`;
      const previous = state.chatCache[ck];
      if (previous) state.chatCacheAt[ck] = Date.now();
      if (!live && !opts.older && previous) { data[key] = previous; return; }
      const offset = live ? 0 : (state.chatOffset[ck] || 0);
      const url = "/api/console/session?topic=" + encodeURIComponent(state.project)
        + "&key=" + encodeURIComponent(key) + "&full=1&limit=120&offset=" + offset
        + "&seq=" + encodeURIComponent(seq);
      const page = await api(url).catch(() => null);
      if (!page || page.ok !== true) {
        data[key] = previous && previous.ok
          ? {...previous, fetch_error: (page && page.why) || "接口无响应"}
          : (page || {ok: false, why: "接口无响应"});
        return;
      }
      const merged = offset > 0 && previous && previous.ok
        ? [...(page.messages || []), ...(previous.messages || [])]
        : (page.messages || []);
      const hasMore = !!page.has_more || (!!previous && !!previous.has_more && offset === 0);
      const nextOffset = live && previous && previous.next_offset != null
        ? previous.next_offset : page.next_offset;
      data[key] = {...page, messages: merged, returned: merged.length,
        has_more: hasMore, next_offset: nextOffset, truncated: hasMore};
      if (offset > 0 && previous && previous.ok)
        data[key].content_truncated = Math.max(Number(page.content_truncated || 0),
          Number(previous.content_truncated || 0));
      chatCachePut(ck, data[key]);
    }));
  }
  if (token !== state.chatLoad) return;
  // 读取失败 ≠ 真空：取数抛错的会话槽点名留一条失败记录——
  // "看起来没有对话"和"读不到对话"是相反的结论，必须分得开。
  const node = _selNode(sel), edge = _selEdge(sel);
  const primaryId = node ? node.id : edge.src;
  const primaryTitle = _primaryTitle(sel);
  const items = [];
  const failedKeys = shown.filter((key) => !data[key] || data[key].ok !== true);
  if (failedKeys.length) {
    items.push({ from: tr("控制面", "control plane"), to: _primaryTitle(sel),
      out: false, kind: "tool", ts: "", source: tr("读取失败", "fetch failed"),
      content: tr(`这些会话槽读取失败：${failedKeys.map((key) => `${key}（${(data[key] && data[key].why) || "接口异常"}）`).join("、")}。读取失败不是空。`,
        `Failed to fetch these sessions: ${failedKeys.map((key) => `${key} (${(data[key] && data[key].why) || "API error"})`).join(", ")}. A fetch failure is not an empty session.`) });
  }
  const staleKeys = shown.filter((key) => data[key] && data[key].fetch_error);
  if (staleKeys.length) items.push({ from: tr("控制面", "control plane"), to: _primaryTitle(sel),
    out: false, kind: "tool", ts: "", source: tr("旧快照", "stale snapshot"),
    content: tr(`会话刷新失败，保留上次成功内容：${staleKeys.map((key) => `${key}（${data[key].fetch_error}）`).join("、")}`,
      `Session refresh failed; showing last successful messages: ${staleKeys.map((key) => `${key} (${data[key].fetch_error})`).join(", ")}`) });
  shown.forEach((key) => {
    const d = data[key];
    if (!d || !d.ok) return;
    const owner = _keyOwner(key) || (node || _findTreeNode(edge.src));
    const ownerTitle = owner ? trTitle(owner.title) : key;
    let otherTitle = "";
    if (edge) {
      const otherId = owner && owner.id === edge.src ? edge.dst : edge.src;
      otherTitle = trTitle((_findTreeNode(otherId) || {}).title) || "";
    } else {
      otherTitle = trTitle(_peerTitle(node.id)) || tr("控制面", "control plane");
    }
    (d.messages || []).forEach((m) => {
      const role = String(m.role || "?").toLowerCase();
      const ts = m.ts || "";
      if (role === "user") {
        items.push({ from: "控制面", to: ownerTitle, out: false, kind: "in", ts,
          content: m.content, source: "会话" });
      } else if (role === "assistant") {
        items.push({ from: ownerTitle, to: otherTitle || "控制面", out: !!owner && owner.id === primaryId,
          kind: "out", ts, content: m.content, source: "会话" });
      } else if (role === "tool") {
        items.push({ from: "tool:" + (m.tool || "tool"), to: ownerTitle, out: false,
          kind: "tool", ts, content: m.content, source: "工具结果" });
      }
    });
  });
  _selectionEvents(sel, true).forEach((e) => {
    let checker = "", producer = "";
    if (edge) {
      const srcN = _findTreeNode(edge.src), dstN = _findTreeNode(edge.dst);
      if (srcN && srcN.role === "checker") {
        checker = srcN.title; producer = (dstN || {}).title || "";
      } else if (dstN && dstN.role === "checker") {
        checker = dstN.title; producer = (srcN || {}).title || "";
      } else {
        checker = "checker"; producer = (srcN || dstN || {}).title || "控制面";
      }
    } else if (node.role === "checker") {
      checker = node.title; producer = _peerTitle(node.id) || "producer";
    } else {
      checker = _peerTitle(node.id) || "checker"; producer = node.title;
    }
    if (!producer) producer = "控制面";
    const content = `${e.event || "review"}\n${_eventSummary(e)}`;
    items.push({ from: checker, to: producer, out: checker === primaryTitle,
      kind: "review", ts: e.ts || "", content, source: "审查事件" });
  });
  // 有的判位没有 review 事件（薄调用/事件轮转），但工作流账本有状态、轮数、
  // 最近缺陷。补一条“账本判位”消息，避免边上的审查方一句话都没有。
  // 诚实纪律：取数失败 ≠ 没有对话——失败的槽位点名留痕，不冒充真空。
  if (!items.some((m) => m.kind === "review")) {
    let target = node ? (node.target || "") : "";
    if (!target) {
      const a = edge ? _findTreeNode(edge.src) : null;
      const b = edge ? _findTreeNode(edge.dst) : null;
      target = (a && a.target) || (b && b.target) || "";
    }
    const w = ((state.projectDetail && state.projectDetail.workstreams) || [])
      .find((x) => x.id === target);
    if (w) {
      let checker = "", producer = "";
      if (edge) {
        const a = _findTreeNode(edge.src), b = _findTreeNode(edge.dst);
        if (a && a.role === "checker") { checker = a.title; producer = (b || {}).title || ""; }
        else if (b && b.role === "checker") { checker = b.title; producer = (a || {}).title || ""; }
      } else if (node.role === "checker") {
        checker = node.title; producer = _peerTitle(node.id) || "producer";
      } else {
        checker = _peerTitle(node.id) || "checker"; producer = node.title;
      }
      if (checker && producer) {
        const wsEn = { succeeded: "succeeded", running: "running", verifying: "verifying",
          reviewing: "reviewing", revising: "reworking", pending: "pending",
          blocked: "blocked", stalled: "stalled", cancelled: "cancelled" };
        const bits = [tr("执行判位账本", "Execution verdict ledger"),
          tr(`状态：${WS_CN[w.state] || w.state}`, `Status: ${wsEn[w.state] || w.state}`),
          tr(`轮数：${w.rounds || 0}`, `Rounds: ${w.rounds || 0}`)];
        if ((w.last_defects || []).length) bits.push(tr(`最近缺陷：${w.last_defects.join("；")}`,
          `Recent defects: ${w.last_defects.join("; ")}`));
        if (w.evidence) bits.push(tr(`证据：${short(w.evidence, 300)}`, `Evidence: ${short(w.evidence, 300)}`));
        items.push({ from: checker, to: producer, out: checker === primaryTitle,
          kind: "review", ts: "", content: bits.join("\n"), source: tr("账本", "Ledger") });
      }
    }
  }
  const sc = _chatScope(sel);
  // 检查者节点没有独立会话槽时，至少把节点自带的审查摘要显示出来，
  // 不让「1 次审查」的入口点开是一片空白。
  if (!items.length && node && node.role === "checker") {
    items.push({ from: trTitle(node.title), to: trTitle(_peerTitle(node.id)) || tr("生产者", "producer"),
      out: true, kind: "review", ts: "", source: tr("节点摘要", "Node summary"),
      content: `${tr("审查记录", "Review record")}\n${trSub(node.sub)}` });
  }
  const ivs = ((state.projectTree && state.projectTree.interventions) || {}).items || [];
  ivs.filter((x) => x.scope === sc.scope && (!sc.target || x.target === sc.target)).forEach((x) => {
    items.push({ from: "人", to: `${x.scope}${x.target ? ":" + x.target : ""}`,
      out: true, kind: "human", ts: x.created_at || "", content: x.prompt || "",
      source: x.delivered_at ? "已送达" : (x.error ? "被拒绝" : "待下一步") });
  });
  items.sort((a, b) => {
    const ta = a.ts || "", tb = b.ts || "";
    if (!ta && !tb) return 0;
    if (!ta) return 1;
    if (!tb) return -1;
    return String(ta).localeCompare(String(tb));
  });
  // live 模式的内容签名：没新东西就不重绘——保住用户展开的长消息、
  // 滚动位与聚焦态；变了才换帧。
  const sig = items.length + "|" + items.filter((m) => m.kind !== "tool").length
    + "|" + String((items[items.length - 1] || {}).ts || "")
    + "|" + String((items[items.length - 1] || {}).content || "").length;
  if (live && sig === state.chatSig) return;
  state.chatSig = sig;
  // live 重绘前记滚动状态：贴底=跟着新消息走；往上翻了=原地不动别拽人。
  const wasAtBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  const prevTop = log.scrollTop;
  log.innerHTML = items.length
    ? items.map(_chatBubble).join("")
    : edgeSel
      ? `<div class="chat-empty"><b>${esc(tr("这里没有独立审查记录", "No separate review record on this link"))}</b><br>${esc(tr("完整会话在两端 agent 节点里；这条边只保留交接与审查裁决。", "Full conversations live under the endpoint agent nodes; this link keeps only the handoff and review verdicts."))}</div>`
      : `<div class="chat-empty"><b>${esc(tr("没有可读对话", "No readable conversation"))}</b><br>${esc(tr("这个 agent 目前没有会话消息或审查事件；可以在底部直接输入提示词介入。", "This agent has no session messages or review events yet; use the composer below to intervene."))}</div>`;
  if (shown.some((key) => data[key] && data[key].has_more)) {
    log.insertAdjacentHTML("beforeend", `<div class="chat-more"><button class="btn sm" type="button" onclick="loadOlderTreeChat()">加载更早对话</button>
      <span>${esc(tr("历史较长，按需载入", "older history is loaded on demand"))}</span></div>`);
  }
  const animate = state.chatAnimate;
  state.chatAnimate = false;
  if (animate && items.length) {
    $$(".chat-msg", log).forEach((el, i) => el.style.setProperty("--ci", Math.min(i, 12)));
    log.classList.add("fresh");
    setTimeout(() => log.classList.remove("fresh"), 950);
  }
  if (live) {
    if (wasAtBottom) log.scrollTop = log.scrollHeight;
    else log.scrollTop = prevTop;
  } else {
    log.scrollTop = log.scrollHeight;
  }
}
function loadOlderTreeChat() {
  const sel = state.projectSel;
  if (!sel) return;
  const keys = _selKeys(sel);
  const shown = state.chatFocus && keys.includes(state.chatFocus) ? [state.chatFocus] : keys;
  shown.forEach((key) => {
    const seq = state.chatSeq[key] ?? -1;
    const ck = `${state.project}||${key}||${seq}`;
    const page = state.chatCache[ck];
    if (page && page.has_more) state.chatOffset[ck] = Number(page.next_offset || page.returned || 0);
  });
  loadTreeChat(sel, { older: true });
}
function renderRecords(sel) {
  const sc = _chatScope(sel);
  const items = ((state.projectTree && state.projectTree.interventions) || {}).items || [];
  const rows = items.filter((x) => x.scope === sc.scope && (!sc.target || x.target === sc.target));
  if (!rows.length) return `<div class="chat-empty"><b>还没有介入记录</b><br>在「对话」底部输入一句话，下一步边界生效。</div>`;
  return rows.slice().reverse().map((x) => {
    const stateText = x.delivered_at ? "已送达" : (x.error ? "被拒绝：" + x.error : "待下一步");
    return `<div class="iv-record"><div class="ih"><b>${esc(x.scope)}${x.target ? ":" + esc(x.target) : ""}</b>
      <span>${esc(x.created_at || "")}</span><span style="margin-left:auto">${esc(stateText)}</span></div>
      <div class="ip">${esc(x.prompt || "")}</div></div>`;
  }).join("");
}
function _edgeReviewInfo(edge) {
  const a = _findTreeNode(edge.src), b = _findTreeNode(edge.dst);
  const ck = [a, b].find((n) => n && n.role === "checker") || null;
  const reviews = ((state.projectTree || {}).reviews) || [];
  const gate = edge.gate || (ck && ck.gate) || "";
  const rv = reviews.find((r) => gate && r.gate === gate);
  const evs = _selectionEvents({ type: "edge", edge }, true);
  const last = evs[evs.length - 1] || {};
  let count = (rv && rv.count) || evs.length || 0;
  let outcome = String((rv && rv.last_outcome) || last.outcome || last.verdict || last.result || "");
  let defects = (rv && rv.last_defects) || last.defects || [];
  if (ck && ck.sub) {
    const m = String(ck.sub).match(/(\d+)\s*次\s*·\s*(.+)$/);
    if (m) {
      if (!count) count = Number(m[1]);
      if (!outcome) outcome = m[2].trim();
    }
  }
  const ok = /^(pass|accept|accepted|ok|succeeded)$/i.test(outcome);
  const bad = /^(fail|reject|rejected|blocked|defect)$/i.test(outcome);
  const label = ok ? tr("通过", "Passed") : bad ? tr("不通过", "Failed")
    : outcome ? outcome : tr("未审查", "Not reviewed");
  const color = ok ? "var(--ok)" : bad ? "var(--bad)" : "var(--faint)";
  const defs = (defects || []).map((d) => typeof d === "string" ? d
    : (d.summary || d.what || d.message || JSON.stringify(d))).filter(Boolean).slice(0, 3);
  return { a, b, ck, gate, count, outcome, label, color, defects: defs };
}
function _edgeHandoff(sel) {
  const edge = _selEdge(sel);
  if (!edge) return "";
  const info = _edgeReviewInfo(edge);
  const a = info.a, b = info.b;
  const line = (n) => {
    if (!n) return "";
    return `${esc(n.role || n.kind || "")}${n.sub ? " · " + esc(trSub(short(n.sub, 34))) : ""}`;
  };
  const verdict = (info.count || info.outcome)
    ? `<div class="handoff-verdict">
        <div class="hv"><b>${esc(info.count || "–")}</b><span>${esc(tr("审查次数", "REVIEWS"))}${info.gate ? " · " + esc(info.gate) : ""}${info.ck ? " · " + esc(trTitle(info.ck.title)) : ""}</span>
          <span style="margin-left:auto;color:${info.color}">${esc(info.label)}</span></div>
        ${info.defects.length ? `<div class="def">${esc(tr("最近缺陷", "Latest defects"))}${esc(tr("：", ": "))}${esc(info.defects.join(tr("；", "; ")))}</div>` : ""}
      </div>`
    : `<div class="handoff-verdict"><div class="hv"><b>⇢</b><span>${esc(tr("交接", "HANDOFF"))}</span></div>${esc(tr("这条边没有独立审查裁决；审查记录在检查者行或下游节点的事件里。", "No separate review verdict on this link; review records live in the checker row or downstream events."))}</div>`;
  return `<div class="handoff">
    <div class="handoff-flow">
      <div class="handoff-node"><div class="hn-k">${esc(tr("上游", "UPSTREAM"))}</div><b>${esc(a ? trTitle(a.title) : edge.src)}</b><span>${line(a)}</span></div>
      <div class="handoff-arrow">→</div>
      <div class="handoff-node"><div class="hn-k">${esc(tr("下游", "DOWNSTREAM"))}</div><b>${esc(b ? trTitle(b.title) : edge.dst)}</b><span>${line(b)}</span></div>
    </div>
    ${verdict}
    <div class="handoff-actions">
      ${a ? `<button class="btn sm" onclick="openTreeNode('${jsArg(a.id)}')">${esc(tr("打开上游会话", "Open upstream session"))}</button>` : ""}
      ${b ? `<button class="btn sm" onclick="openTreeNode('${jsArg(b.id)}')">${esc(tr("打开下游会话", "Open downstream session"))}</button>` : ""}
    </div>
    <div class="handoff-note">${esc(tr("这条边只保留交接与审查记录；两端完整会话在各自 agent 节点里。", "This link only keeps the handoff and review record; full conversations live under each agent node."))}</div>
  </div>`;
}
function renderChatComposer(sel) {
  const sc = _chatScope(sel);
  const wss = (state.projectDetail && state.projectDetail.workstreams) || [];
  const target = wss.some((w) => w.id === sc.target) ? sc.target : ((wss[0] || {}).id || "");
  const node = _selNode(sel);
  const who = node ? trTitle(node.title) : tr("这条交接", "this handoff");
  const scopes = [["plan", tr("规划", "Planning")], ["workstream", tr("某个部分", "A part")],
    ["assembly", tr("汇总", "Assembly")], ["final", tr("终审", "Final review")],
    ["topic", tr("只补一句话", "Note only")]];
  return `<div class="chat-compose"><div class="chat-box">
    <div class="chat-ctl">
      <span class="faint" style="font-size:9.5px">${esc(tr("发给", "To"))}</span>
      <select id="cc-scope" onchange="chatScopeChanged()">${scopes.map(([v, l]) =>
        `<option value="${v}"${v === sc.scope ? " selected" : ""}>${esc(l)}</option>`).join("")}</select>
      <select id="cc-target" style="display:${sc.scope === "workstream" ? "" : "none"}">${wss.map((w) =>
        `<option value="${esc(w.id)}"${w.id === target ? " selected" : ""}>${esc(w.id)} · ${esc(short(w.part, 26))}</option>`).join("")}</select>
      <div class="seg" id="cc-mode">
        <button type="button" class="${state.chatMode === "note" ? "" : "on"}" onclick="setChatMode('steer')">${esc(tr("重跑", "Re-run"))}</button>
        <button type="button" class="${state.chatMode === "note" ? "on" : ""}" onclick="setChatMode('note')">${esc(tr("只补话", "Note only"))}</button>
      </div>
      <span class="hint">${esc(tr("下一步边界生效", "takes effect at the next step boundary"))}</span>
    </div>
    <div class="chat-input"><textarea id="cc-prompt" rows="1" placeholder="${esc(tr("对 " + who + " 说一句…", "Say something to " + who + "…"))}"></textarea>
      <button id="cc-send" onclick="sendTreeChat()">${esc(tr("发送", "Send"))}</button></div>
    <div class="chat-status" id="cc-status"></div>
  </div></div>`;
}
// 抽屉「事件与证据」页：独立成函数——refreshAll 的实时跟进直接换这
// 一块的 innerHTML，不整抽屉重绘（那会收掉用户正展开的东西）。
function _drawerEventsHtml(s) {
  if (!s) return "";
  const evidence = _selEvidence(s);
  const evs = _selectionEvents(s, false);
  let evNote = "";
  let evRows = evs;
  if (!evRows.length && !(_selNode(s) && _selNode(s).unit_id)) {
    evRows = ((state.projectDetail && state.projectDetail.events) || []).slice(-30);
    evNote = `<div class="drw-note">${esc(tr("这个节点没有专属事件；下面是项目最近 30 条事件。", "This node has no dedicated events; the latest 30 project events follow."))}</div>`;
  }
  return evidence + evNote + (evRows.slice().reverse().map((e) => {
    const rest = _eventSummary(e);
    return `<div class="drw-ev"><span class="t">${esc(when(e.ts))}</span><b title="${esc(e.event || e.kind || "")}">${esc(evLabel(e.event || e.kind || ""))}</b><span class="d" title="${esc(short(rest, 600))}">${esc(short(rest, 200))}</span></div>`;
  }).join("") || `<div class="drw-note">${esc(tr("没有事件", "No events"))}</div>`);
}
function renderQuadUnitEvidence(detail) {
  if (!detail) return '<div class="empty">读取单元账本…</div>';
  if (!detail.ok) return `<div class="empty bad">${esc(detail.why || "单元详情读取失败")}</div>`;
  const u = detail.unit || {}, plan = detail.plan || {}, tasks = plan.tasks || [];
  const inherited = u.inherit_context || {}, handoff = u.context_handoff || {};
  const runs = detail.task_runs || {}, feedback = detail.task_feedback || [];
  const checks = Object.entries(u.checks || {}).map(([gate, check]) => `
    <div class="quad-evidence-row"><b>${esc(gate)}</b><span>${esc(check.verdict || "未判定")}</span>
      <span>${esc((check.reasons || []).join("；"))}</span></div>`).join("");
  const taskRows = tasks.map((task) => {
    const run = runs[task.id] || {};
    const defects = feedback.filter((item) => item.task_id === task.id);
    const status = run.status || "未开始";
    const statusClass = status === "completed" ? "done" : ["failed", "needs_review", "needs_rework"].includes(status) ? "bad" : "wait";
    return `<article class="quad-task ${statusClass}">
      <div class="quad-task-top"><div><b>${esc(task.id || "task")}</b><span class="pill">${esc(task.kind || "task")}</span></div><span class="quad-task-state">${esc(status)}</span></div>
      <p>${esc(task.goal || "未提供任务目标")}</p>
      <details><summary>契约、执行结果与返工记录</summary>
        <dl class="quad-task-fields">
          <dt>依赖</dt><dd>${esc((task.depends_on || []).join("、") || "无")}</dd>
          <dt>写集</dt><dd><code>${esc((task.write_set || []).join("\n") || "无")}</code></dd>
          <dt>验收命令</dt><dd><code>${esc((task.verify_commands || []).join("\n") || "无")}</code></dd>
          <dt>并行</dt><dd>${task.parallel ? "允许" : "串行"}</dd>
          <dt>模型 / 分支</dt><dd>${esc([run.model, run.branch].filter(Boolean).join(" · ") || "未记录")}</dd>
          <dt>工作树 / 基线</dt><dd><code>${esc([run.worktree, run.base_ref].filter(Boolean).join("\n") || "未记录")}</code></dd>
          <dt>验收结果</dt><dd>${esc(run.verify || (run.verify_ok == null ? "未运行" : run.verify_ok ? "通过" : "失败"))}</dd>
          <dt>提交 / 合并</dt><dd>${run.committed == null ? "未记录" : `${run.committed ? "已提交" : "未提交"} / ${run.merged ? "已合并" : "未合并"}`}</dd>
        </dl>
        ${run.output ? `<pre class="quad-raw">${esc(short(run.output, 12000))}</pre>` : ""}
        ${run.error ? `<pre class="quad-raw bad">${esc(run.error)}</pre>` : ""}
        ${defects.map((item) => `<div class="quad-defect"><b>${esc(item.gate || item.kind || "返工")}</b><pre>${esc(JSON.stringify(item.defects || item.feedback || item, null, 2))}</pre></div>`).join("")}
      </details>
    </article>`;
  }).join("");
  const phaseFeedback = Object.entries(detail.phase_feedback || {}).map(([name, value]) => `
    <details class="quad-raw-block"><summary>${esc(name)}</summary><pre>${esc(value.text || "")}${value.truncated ? "\n…已截断" : ""}</pre></details>`).join("");
  const readErrors = (detail.read_errors || []).length
    ? `<div class="note bad">部分账本读取失败：${esc(detail.read_errors.join("；"))}</div>` : "";
  const truncated = [detail.task_feedback_truncated && "返工记录", detail.phase_feedback_truncated && "阶段反馈",
    detail.events_truncated && "较早事件"].filter(Boolean);
  const truncatedNote = truncated.length
    ? `<div class="note">列表已达展示上限：${esc(truncated.join("、"))}；计数带 “+” 的内容仍有更早记录。</div>` : "";
  const events = (detail.events || []).slice().reverse().map((event) => `
    <div class="drw-ev"><span class="t">${esc(when(event.ts))}</span><b>${esc(evLabel(event.event || "event"))}</b>
      <span class="d">${esc(_eventSummary(event))}</span></div>`).join("");
  return `${readErrors}${truncatedNote}
    <div class="quad-unit-summary"><span>${esc(u.unit_id || "")}</span><span>${esc(u.phase || "")}</span>
      <span>epoch ${Number(u.epoch || 0)}</span><span>${Number(u.usage && u.usage.calls || 0)} 次模型调用</span>
      <span>${Number(u.usage && u.usage.tokens_in || 0).toLocaleString()} in / ${Number(u.usage && u.usage.tokens_out || 0).toLocaleString()} out</span></div>
    <details class="quad-raw-block"><summary>继承目标、约束与交接账本</summary>
      <h4>继承上下文</h4><pre>${esc(JSON.stringify(inherited, null, 2))}</pre>
      <h4>会话交接</h4><pre>${esc(JSON.stringify(handoff, null, 2))}</pre>
      ${u.worktree ? `<div class="quad-meta">工作树 · ${esc(u.worktree)}</div>` : ""}
      ${(u.producer_models || []).length ? `<div class="quad-meta">生产模型 · ${esc(u.producer_models.join("、"))}</div>` : ""}
    </details>
    <section class="quad-evidence-section"><h3>单元拆分 · ${tasks.length} 个任务</h3>
      ${plan.tasks ? `<div class="quad-plan-meta">并行 ${plan.parallel_enabled ? "开启" : "关闭"} · 最大并发 ${Number(plan.max_parallel || 1)}</div>` : '<div class="empty">该单元尚无 C1 计划文件</div>'}
      ${taskRows || ""}
      ${plan.tasks ? `<details class="quad-raw-block"><summary>查看完整 C1 计划 JSON</summary><pre>${esc(JSON.stringify(plan, null, 2))}</pre></details>` : ""}
    </section>
    <section class="quad-evidence-section"><h3>检查判定</h3>${checks || '<div class="empty">暂无检查记录</div>'}</section>
    ${detail.knowledge && detail.knowledge.text ? `<details class="quad-raw-block"><summary>探索材料${detail.knowledge.truncated ? " · 已截断" : ""}</summary><pre>${esc(detail.knowledge.text)}</pre></details>` : ""}
    ${detail.deliverable && detail.deliverable.text ? `<details class="quad-raw-block"><summary>单元交付物${detail.deliverable.truncated ? " · 已截断" : ""}</summary><pre>${esc(detail.deliverable.text)}</pre></details>` : ""}
    ${phaseFeedback}
    <section class="quad-evidence-section"><h3>单元事件 · ${(detail.events || []).length}${detail.events_truncated ? "+" : ""}</h3>
      ${events || '<div class="empty">该单元没有事件记录</div>'}</section>`;
}
function renderQuadInterventions(detail) {
  if (!detail) return '<div class="empty">读取 Unit 介入记录…</div>';
  if (!detail.ok) return `<div class="empty bad">${esc(detail.why || "介入记录不可用")}</div>`;
  const u = detail.unit || {};
  const rows = (detail.interventions || []).slice().reverse().map((item) => {
    const current = item.request_id === u.pause_id;
    const status = current ? (u.control_state === "paused" ? "已到安全点暂停" : `等待安全点 · ${u.control_state}`) : "历史请求";
    return `<article class="quad-intervention"><div class="quad-task-top"><b>${esc(item.request_id || "request")}</b><span class="pill">${esc(status)}</span></div>
      <div class="quad-meta">${esc(item.created_at || "")} · ${esc(item.who || "human")} · ${item.discard ? "归档旧计划并重规划" : "纯暂停"}</div>
      <p>${esc(item.instruction || "未附带指令")}</p><div class="quad-meta">影响单元：${esc((item.affected_unit_ids || []).join("、") || item.unit_id || "—")}</div></article>`;
  }).join("");
  const openEsc = (detail.escalations || []).filter((e) => e.status === "open");
  const escHtml = openEsc.length ? `<h3>未决议升级 · ${openEsc.length}</h3>` + openEsc.map((e) =>
    `<article class="quad-intervention"><div class="quad-task-top"><b>${esc(e.escalation_id || "")}</b><span class="pill">open</span></div>
      <div class="quad-meta">${esc(e.created_at || "")} · ${esc(e.cause || "")} · gate ${esc(e.gate || "")} · 轮 ${esc(e.round ?? "")}/${esc(e.limit ?? "")}</div>
      <p>${esc(e.reason || "")}</p>
      <div style="display:flex;gap:8px;margin-top:6px">
        <button class="btn sm primary" onclick="resolveEscalation('${jsArg(u.unit_id)}','${jsArg(e.escalation_id)}','reopen',${Number(u.rev || 0)},${Number(u.epoch || 0)})">带证据重开</button>
        <button class="btn sm" onclick="resolveEscalation('${jsArg(u.unit_id)}','${jsArg(e.escalation_id)}','keep_failed',${Number(u.rev || 0)},${Number(u.epoch || 0)})">保留失败</button>
      </div></article>`).join("") : "";
  return `<section class="quad-evidence-section">${escHtml}<h3>人工介入</h3>
    <p class="quad-hil-note">提交的指令会在安全边界生效；带指令的暂停会归档旧计划并重新规划。所有请求保留审计记录。</p>
    ${renderQuadComposer(detail)}
    <h3>请求历史 · ${(detail.interventions || []).length}${detail.interventions_truncated ? "+" : ""}</h3>
    ${detail.interventions_truncated ? '<div class="note">较早请求未全部载入。</div>' : ""}
    ${rows || '<div class="empty">该单元尚无人工介入请求</div>'}
  </section>`;
}
function renderQuadComposer(detail) {
  const u = detail.unit || {}, paused = u.control_state === "paused";
  const terminal = ["COMPLETED", "FAILED"].includes(u.phase) || u.control_state === "retired";
  const pending = ["requested", "pausing"].includes(u.control_state);
  const activeRequest = (detail.interventions || []).find((item) => item.request_id === u.pause_id);
  const canSteer = paused && !!(activeRequest && activeRequest.discard);
  const hint = terminal ? "终态单元只读，不能再提交介入。"
    : pending ? "介入请求已提交，等待 Unit 到达安全边界。"
    : paused && !canSteer ? "当前为纯暂停请求；可直接恢复。若需重规划，恢复后在下一个安全边界提交带指令的暂停。"
      : paused ? "提交补充指令并恢复重规划，或留空直接恢复。"
        : "提交后请求单元在安全点暂停；填写指令将归档旧计划并重新规划。";
  return `<div class="quad-hil-box"><label for="cc-prompt">给这个 Unit 的人工指令</label>
    <textarea id="cc-prompt" data-unit-id="${esc(u.unit_id || "")}" rows="3" ${terminal || pending || (paused && !canSteer) ? "disabled" : ""} placeholder="${paused && !canSteer ? "纯暂停恢复不接收补充指令" : "补充背景、纠正拆分或指定下一步"}"></textarea>
    <div class="quad-hil-foot"><span>${esc(hint)}</span>
      <button class="btn primary" id="cc-send" onclick="sendTreeChat()" ${terminal || pending ? "disabled" : ""}>${paused ? "恢复单元" : "请求安全暂停"}</button></div>
    <div class="chat-status" id="cc-status">${esc(state.quadActionNotice || "")}</div></div>`;
}
function renderQuadUnitDrawer(sel) {
  const node = _selNode(sel), detail = state.quadUnitDetail;
  const unitId = node ? node.unit_id : "";
  $("#drw-kind").textContent = "QUAD UNIT";
  $("#drw-title").textContent = node ? trTitle(node.title) : "Unit";
  $("#drw-sub").textContent = node ? trSub(node.sub) : "";
  const labels = { events: "拆分与结果", sessions: "具体对话", intervene: "Human in the loop" };
  $$("#drw-tabs button").forEach((button) => {
    button.textContent = labels[button.dataset.t] || button.textContent;
    button.classList.toggle("on", button.dataset.t === state.treeTab);
  });
  const meta = _selMeta(sel);
  const loading = detail === null ? '<div class="empty">读取 Unit 账本…</div>' : "";
  const failed = detail && !detail.ok ? `<div class="empty bad">${esc(detail.why || "Unit 详情读取失败")}</div>` : "";
  const conversations = detail && detail.ok ? `<div class="chat-wrap"><div class="chat-srcs" id="chat-srcs"></div>
    <div class="chat-log" id="chat-log"><div class="chat-empty">读取真实会话…</div></div></div>` : failed || loading;
  const evidence = detail && detail.ok ? renderQuadUnitEvidence(detail) : failed || loading;
  const interventions = detail && detail.ok ? renderQuadInterventions(detail) : failed || loading;
  $("#drw-body").innerHTML = `${meta}
    <div class="drw-sec${state.treeTab === "events" ? " on" : ""}" id="drw-events">${evidence}</div>
    <div class="drw-sec${state.treeTab === "sessions" ? " on" : ""}" id="drw-sessions">${conversations}</div>
    <div class="drw-sec${state.treeTab === "intervene" ? " on" : ""}" id="drw-intervene">${interventions}</div>`;
  if (state.treeTab === "sessions" && detail && detail.ok) {
    renderChatSources(sel);
    loadTreeChat(sel);
  }
  const prompt = $("#cc-prompt");
  if (prompt) {
    prompt.addEventListener("input", () => noteQuadDraftInput(unitId, prompt));
    prompt.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !prompt.disabled) {
        event.preventDefault(); sendTreeChat();
      }
    });
  }
  return unitId;
}
function renderTreeDrawer() {
  const s = state.projectSel;
  if (!s) return;
  if (s.type === "quad") { renderQuadUnitDrawer(s); return; }
  const node = _selNode(s), edge = _selEdge(s);
  const a = edge ? _findTreeNode(edge.src) : null;
  const b = edge ? _findTreeNode(edge.dst) : null;
  const title = node ? trTitle(node.title)
    : `${a ? trTitle(a.title) : edge.src} → ${b ? trTitle(b.title) : edge.dst}`;
  const sub = node ? trSub(node.sub)
    : `${tr("交接", "Handoff")} · ${trEdgeLabel(edge.label) || edge.kind}${edge.gate ? " · " + edge.gate : ""}`;
  $("#drw-kind").textContent = (node ? (TREE_KIND_CN[node.kind] || node.kind) : tr("边", "Edge")).toUpperCase();
  $("#drw-title").textContent = title;
  $("#drw-sub").textContent = sub;
  const tabs = $$("#drw-tabs button");
  const tabText = edge ? [tr("交接", "Handoff"), tr("事件与证据", "Events & evidence"), tr("介入记录", "Interventions")]
    : [tr("对话", "Conversation"), tr("事件与证据", "Events & evidence"), tr("介入记录", "Interventions")];
  tabs.forEach((bEl, i) => {
    bEl.textContent = tabText[i] || bEl.textContent;
    bEl.classList.toggle("on", bEl.dataset.t === state.treeTab);
  });
  const meta = _selMeta(s);
  const evHtml = _drawerEventsHtml(s);
  const handoff = edge ? _edgeHandoff(s) : "";
  $("#drw-body").innerHTML = `${meta}
    <div class="drw-sec${state.treeTab === "sessions" ? " on" : ""}" id="drw-sessions">
      ${handoff}
      <div class="chat-wrap"><div class="chat-srcs" id="chat-srcs"></div>
        <div class="chat-log" id="chat-log"><div class="chat-empty">${esc(tr("加载对话…", "Loading conversation…"))}</div></div>
        ${renderChatComposer(s)}
      </div></div>
    <div class="drw-sec${state.treeTab === "events" ? " on" : ""}" id="drw-events">${evHtml}</div>
    <div class="drw-sec${state.treeTab === "intervene" ? " on" : ""}" id="drw-intervene">
      <div class="drw-note">${esc(tr("新介入用「对话」底部输入框；这里是已经提交的记录。", "Submit new interventions in the composer under Conversation; records already submitted appear here."))}</div>${renderRecords(s)}</div>`;
  renderChatSources(s);
  if (state.treeTab === "sessions") loadTreeChat(s);
  const prompt = $("#cc-prompt");
  if (prompt) {
    prompt.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendTreeChat(); }
    });
    prompt.addEventListener("input", () => {
      prompt.style.height = "auto";
      prompt.style.height = Math.min(110, prompt.scrollHeight) + "px";
    });
  }
  requestAnimationFrame(() => segSync($("#cc-mode")));
}
function chatScopeChanged() {
  const v = $("#cc-scope").value;
  const t = $("#cc-target");
  if (t) t.style.display = v === "workstream" ? "" : "none";
}
function setChatMode(mode) {
  state.chatMode = mode;
  $$("#cc-mode button").forEach((b, i) => b.classList.toggle("on", i === (mode === "note" ? 1 : 0)));
  requestAnimationFrame(() => segSync($("#cc-mode")));
}
async function sendTreeChat() {
  if (state.projectSel && state.projectSel.type === "quad") {
    await sendQuadInstruction();
    return;
  }
  const box = $("#cc-prompt");
  if (!box) return;
  const prompt = (box.value || "").trim();
  if (!prompt) { toast("提示词不能为空", "bad"); return; }
  const scope = $("#cc-scope").value;
  const target = scope === "workstream" ? (($("#cc-target") || {}).value || "") : "";
  const to = `${scope}${target ? ":" + target : ""}`;
  const log = $("#chat-log");
  const mid = "hm-" + Date.now();
  if (log) {
    log.insertAdjacentHTML("beforeend", _chatBubble({
      id: mid, from: "人", to, out: true, kind: "human", ts: new Date().toISOString(),
      content: prompt, source: "人介入 · 提交中" }));
    const last = log.lastElementChild;
    if (last) last.classList.add("pop");
    log.scrollTo({ top: log.scrollHeight, behavior: REDUCED ? "auto" : "smooth" });
  }
  box.value = "";
  box.style.height = "";
  const btn = $("#cc-send");
  if (btn) { btn.disabled = true; btn.textContent = "提交中"; }
  const status = $("#cc-status"); if (status) status.textContent = "提交中…";
  const d = await act({ action: "intervene", topic: state.project, scope, target,
    mode: state.chatMode || "steer", prompt });
  const ok = !!(d && d.ok);
  if (status) status.textContent = ok ? "已提交 · 下一步边界生效" : `未提交：${(d && d.why) || "未知"}`;
  const src = document.querySelector(`#${mid} .src`);
  if (src) src.textContent = ok ? "已提交 · 下一步生效" : "未提交";
  if (btn) { btn.disabled = false; btn.textContent = "发送"; }
}
async function sendQuadInstruction() {
  const sel = state.projectSel, detail = state.quadUnitDetail;
  const box = $("#cc-prompt"), status = $("#cc-status"), btn = $("#cc-send");
  if (!sel || sel.type !== "quad" || !detail || !detail.ok || !box) return;
  const unit = detail.unit || {}, unitId = unit.unit_id || "";
  const projectAtSend = state.project;
  const draftKeyAtSend = quadDraftKey(projectAtSend, unitId);
  const prompt = (box.value || "").trim();
  const paused = unit.control_state === "paused";
  const currentRequest = (detail.interventions || []).find((item) => item.request_id === unit.pause_id);
  if (["COMPLETED", "FAILED"].includes(unit.phase) || unit.control_state === "retired") {
    if (status) status.textContent = "终态 Unit 只读，不能提交介入。";
    return;
  }
  if (["requested", "pausing"].includes(unit.control_state)) {
    if (status) status.textContent = "请求已在等待安全边界。";
    return;
  }
  if (paused && !(currentRequest && currentRequest.discard) && prompt) {
    if (status) status.textContent = "纯暂停不能附加指令；请留空恢复，再于下一安全边界提交重规划指令。";
    return;
  }
  const payload = paused
    ? { action: "quad_resume", topic: state.project, unit_id: unitId,
        request_id: unit.pause_id, expected_epoch: Number(unit.epoch || 0), steer: prompt }
    : { action: "quad_pause", topic: state.project, unit_id: unitId,
        request_id: `web-${Date.now()}`, instruction: prompt };
  if (btn) { btn.disabled = true; btn.textContent = "提交中…"; }
  if (status) status.textContent = paused ? "恢复请求提交中…" : "等待单元安全暂停…";
  // 发送瞬间先固化草稿版本；请求期间继续输入会更新该值，成功回调便不能
  // 把用户刚写的新指令连同已发送文本一起清掉。
  saveQuadDraft(unitId);
  const draftAtSend = state.quadDrafts[draftKeyAtSend];
  const result = await act(payload);
  if (!result || !result.ok) {
    if (status) status.textContent = `未提交：${(result && result.why) || "接口不可用"}`;
    if (btn) { btn.disabled = false; btn.textContent = paused ? "恢复单元" : "请求安全暂停"; }
    return;
  }
  state.quadActionNotice = `已记录 · ${result.control_state || "请求已受理"} · ${result.request_id || ""}`;
  const draftKey = draftKeyAtSend;
  // 只清发起请求的项目/编辑器。等待期间用户可能已切到别的项目或 Unit，
  // 不能操作新页面的 textarea，也不能删除另一份草稿；若同一 Unit 又有
  // 新输入，也只删除已发送的旧版本，保留新文本及其光标/焦点状态。
  const currentDraft = state.quadDrafts[draftKey];
  const hasNewInput = currentDraft !== draftAtSend;
  const viewingSameUnit = state.project === projectAtSend
    && state.projectSel && state.projectSel.type === "quad"
    && state.projectSel.node.unit_id === unitId;
  const currentEditor = $("#cc-prompt");
  if (viewingSameUnit && currentEditor
      && currentEditor.value === draftAtSend) {
    // 编辑器可能已在等待期间被详情刷新替换；不能只处理发送时的旧节点。
    currentEditor.value = hasNewInput ? currentDraft : "";
  }
  if (!hasNewInput) {
    // 即使当前已不在该 Unit，也要清掉内存中的已发送版本；否则下次
    // openUnit 会把旧文本重新恢复到新 textarea。
    state.quadDrafts[draftKey] = "";
    state.quadUI[draftKey] = { ...(state.quadUI[draftKey] || {}), value: "",
      selectionStart: 0, selectionEnd: 0, focused: false, clearedAt: Date.now() };
  }
  if (status) status.textContent = state.quadActionNotice;
  await loadProjectTree();
}

// ── 设置 ───────────────────────────────────────────────────
const PRESET_CN = { unrestricted: "不限量", balanced: "均衡", quiet: "安静" };
const PRESET_EN = { unrestricted: "Unlimited", balanced: "Balanced", quiet: "Quiet" };
function renderSettings(s) {
  state.settings = s;
  const pm = s.mode || "?";
  const savedTxt = s.saved_at
    ? tr(`保存于 ${s.saved_at}`, `saved at ${s.saved_at}`)
    : tr("尚未保存过（默认）", "not saved yet (default)");
  $("#set-meta").textContent = tr("当前预设：", "Current preset: ") + tr(PRESET_CN[pm] || pm, PRESET_EN[pm] || pm) + " · " + savedTxt;
  $("#set-presets").innerHTML = Object.entries(s.presets || {}).map(([k, d]) => {
    const cur = s.mode === k;
    return `<button class="preset${cur ? " cur" : ""}" onclick="applyPreset('${jsArg(k)}')">${cur ? `<span class="tick">${svgI("check", 3)}</span>` : ""}
      <b>${esc(PRESET_CN[k] || k)}<span class="pk">${esc(k)}</span></b><span class="pd">${esc(d)}</span></button>`;
  }).join("");
  const groups = {};
  (s.schema || []).forEach((r) => { (groups[r.group || "其他"] = groups[r.group || "其他"] || []).push(r); });
  $("#set-body").innerHTML = Object.entries(groups).map(([g, rows]) => `<div class="setgrp"><h4>${esc(g)}</h4><div class="group">
    ${rows.map((r) => `<div class="setrow">
      <div class="sl"><div class="lb">${esc(r.label)}</div>${r.help ? `<div class="hp">${esc(r.help)}</div>` : ""}<div class="pth">${esc(r.path)}</div></div>
      <div class="ctl">${r.bool
        ? `<div class="switch ${r.value ? "on" : ""}" role="switch" tabindex="0" aria-checked="${r.value ? "true" : "false"}" aria-label="${esc(r.label)}" title="点击切换并立即保存"
             onclick="setLimit('${jsArg(r.path)}', '${r.value ? "false" : "true"}', this)"
             onkeydown="if(event.key===' '||event.key==='Enter'){event.preventDefault();this.click()}"></div>`
        : `<input type="${r.list ? "text" : "number"}" aria-label="${esc(r.label)}" value="${esc(r.list ? (r.value || []).join(",") : r.value)}"
             ${r.min != null ? `min="${esc(r.min)}"` : ""} ${r.max != null ? `max="${esc(r.max)}"` : ""}
             onkeydown="if(event.key==='Enter')setLimit('${jsArg(r.path)}', this.value, this)">
           ${r.unit ? `<span class="unit">${esc(r.unit)}</span>` : ""}
           <button class="btn sm" onclick="setLimit('${jsArg(r.path)}', this.parentNode.querySelector('input').value, this)">保存</button>`
      }</div></div>`).join("")}
  </div></div>`).join("");
  $("#set-audit").innerHTML = (s.audit || []).slice().reverse().map((a) =>
    `<div class="evline"><span class="et">${esc(a.at || a.ts || "")}</span><b class="mono-s">${esc(a.path || "")}</b><span>→ ${esc(JSON.stringify(a.value))}</span><span class="faint" style="margin-left:auto">${esc(a.who || "?")}</span></div>`).join("")
    || '<div class="empty">还没有改动</div>';
}
async function setLimit(path, value, el) {
  // 开关先在界面上翻过去（手感），保存结果以重新拉取的面板为准
  if (el && el.classList && el.classList.contains("switch")) el.classList.toggle("on");
  await act({ action: "set_limit", path, value });
  loadSettings();
}
async function applyPreset(name) { const d = await act({ action: "preset", preset: name }); if (d.ok) loadSettings(); }

// ── 事件 ───────────────────────────────────────────────────
const SRC_CN = { topic: "主题", autonomy: "自主", limits: "设置" };
function evLine(e) {
  const rest = JSON.stringify(Object.fromEntries(Object.entries(e).filter(([k]) => !["ts", "event", "topic", "source", "kind", "path"].includes(k))));
  return `<div class="evline"><span class="et">${esc(when(e.ts))}</span>
    <span class="pill">${esc(SRC_CN[e.source] || e.source || "?")}</span>
    ${e.topic ? `<span class="accent mono-s etp" title="${esc(e.topic)}">${esc(e.topic)}</span>` : ""}
    <b title="${esc(e.event || e.kind || e.path || "")}">${esc(evLabel(e.event || e.kind || e.path || ""))}</b>
    ${rest !== "{}" ? `<span class="ed" title="${esc(short(rest, 600))}">${esc(short(rest, 200))}</span>` : ""}</div>`;
}
function renderEvents(list) {
  const hadSnapshot = state.eventsLoaded;
  state.events = list;
  const sig = sigHash([list, state.evsrc, state.eventError, state.eventsLoaded, state.lang]);
  if (sig === state.eventsSig) return;
  state.eventsSig = sig;
  const f = state.evsrc;
  const rows = (list || []).filter((e) => !f || e.source === f).slice().reverse();
  const stale = state.eventError && hadSnapshot ? `<div class="note" style="color:var(--bad)">${esc(tr(
    "事件读取失败；以下显示上次成功快照。",
    "Event read failed; showing the last successful snapshot."))}</div>` : "";
  const empty = state.eventError && !hadSnapshot
    ? `<div class="empty">${esc(tr("事件读取失败；不是没有事件。", "Events unavailable; this does not mean there are no events."))}</div>`
    : '<div class="empty">没有事件</div>';
  $("#ev-list").innerHTML = stale + (rows.map(evLine).join("") || empty);
  const recent = (list || []).slice(-8).reverse().map(evLine).join("");
  $("#ov-events").innerHTML = stale + (recent || (state.eventError && !hadSnapshot
    ? empty : '<div class="empty">还没有事件</div>'));
}

// ── 加载与轮询 ──────────────────────────────────────────────
async function loadPulse() {
  try {
    const p = await api("/api/console/pulse");
    if (!p || p.ok === false || !p.engine || !p.services)
      throw new Error((p && p.why) || "心跳响应缺少必需字段");
    const items = p.services.items || [];
    const failed = items.filter((s) => s.active === "failed");
    const unknown = p.engine.engine == null || p.engine.halted == null || p.services.available === false;
    const bad = !!p.engine.halted || failed.length > 0 || unknown;
    $("#live").className = "live" + (bad ? " bad" : "");
    $("#live-dot").className = "dot" + (bad ? " off" : "");
    $("#live-text").textContent = unknown ? tr("状态未知", "Unknown")
      : p.engine.halted ? tr("已急停", "Halted")
      : failed.length ? tr("服务异常", "Service failure") : tr("实时", "Live");
    $("#live").title = unknown ? (p.engine.why || tr("状态不可用", "Status unavailable"))
      : failed.length ? failed.map((s) => s.unit).join("、") : "";
    $("#last-update").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    state.pulseAt = Date.now();
  } catch (e) {
    state.pulseAt = Date.now();
    $("#live").className = "live bad";
    $("#live-dot").className = "dot off";
    $("#live-text").textContent = tr("断线", "Disconnected");
    $("#live").title = e.message || tr("心跳读取失败", "Pulse unavailable");
  }
}
async function loadOverview() {
  try {
    const [o, dg] = await Promise.all([
      api("/api/console/overview"),
      api("/api/console/diagnostics").catch(() => null),
    ]);
    if (!o || o.ok === false || !o.engine || !Array.isArray(o.inflight) || !o.tokens)
      throw new Error((o && o.why) || "总览响应缺少必需字段");
    renderOverview(o, dg);
    state.overviewAt = Date.now();
  } catch (e) {
    state.overviewAt = Date.now();
    const live = $("#live");
    live.className = "live bad";
    $("#live-dot").className = "dot off";
    $("#live-text").textContent = state.overview
      ? tr("断线 · 显示上次快照", "Disconnected · showing last snapshot")
      : tr("断线", "Disconnected");
    live.title = e.message || "总览读取失败";
    if (state.overview) return;
    $("#hero-ico").className = "hs-ico bad";
    $("#hero-ico").innerHTML = svgI("alert", 2.6);
    $("#hero-title").textContent = tr("系统状态读取失败", "System status unavailable");
    $("#hero-sub").textContent = tr(
      "总览 API 未返回有效数据；健康状态与计数不可用。",
      "The overview API returned no valid data; health and counts are unavailable.");
    $("#hero-act").innerHTML = "";
    ["s-open", "s-ws", "s-human", "s-calls"].forEach((id) => setStat(id, "?"));
    $("#ov-cards").innerHTML = `<div class="card s12"><div class="empty">${esc(tr(
      "系统指标读取失败；不是零值。",
      "System metrics unavailable; these are not zero values."))}</div></div>`;
    $("#ov-topics").innerHTML = `<div class="empty">${esc(tr(
      "无法读取在飞主题。",
      "Could not read active themes."))}</div>`;
    $("#ov-events").innerHTML = `<div class="empty">${esc(tr(
      "无法读取最近事件。",
      "Could not read recent events."))}</div>`;
  }
}
async function loadTopics() {
  const d = await api("/api/console/topics");
  if (d && d.ok !== false && Array.isArray(d.topics)) { renderTopics(d.topics); return; }
  state.topicError = (d && d.why) || tr("主题列表响应无效", "Invalid theme list response");
  if (state.topicsLoaded) {
    $("#proj-count").textContent = `${state.topics.length}${tr(" · 读取失败，显示旧快照", " · read failed; stale snapshot")}`;
    renderProjectList(state.topics);
    return;
  }
  const error = `<div class="empty">${esc(tr("主题列表读取失败；不是没有项目。", "Theme list unavailable; this does not mean there are no projects."))}</div>`;
  const rows = $("#topic-rows");
  state.topicsSig = "";
  if (rows) rows.innerHTML = `<tr><td colspan="6">${error}</td></tr>`;
  const projects = $("#proj-list");
  if (projects) renderProjectList(state.topics);
}
function showLoadError(ids, message) {
  ids.forEach((id) => {
    const el = $(id);
    if (el) el.innerHTML = `<div class="empty">${esc(message)}</div>`;
  });
}
async function loadRuntime() {
  try {
    const rt = await api("/api/console/runtime");
    if (!rt || rt.ok === false) throw new Error((rt && (rt.why || rt.error)) || "运行时响应无效");
    renderArchitecture(rt);
    if (state.tab === "logic") renderLogic(rt);
  } catch (e) {
    const message = tr("运行时架构读取失败；", "Runtime architecture unavailable; ") + (e.message || "未知");
    $("#arch-meta").textContent = message;
    if (state.tab === "logic") $("#logic-meta").textContent = message;
    if (!state.runtime) {
      showLoadError(["arch-svg"], message);
      if (state.tab === "logic") showLoadError(["logic-live"], message);
    }
  }
}
async function loadSettings() {
  const s = await api("/api/console/settings");
  if (!s || s.ok === false) {
    state.settings = null;
    const message = tr("设置读取失败；不是没有设置。", "Settings unavailable; this does not mean there are no settings.");
    $("#set-meta").textContent = message;
    $("#set-presets").innerHTML = "";
    showLoadError(["set-body", "set-audit"], message);
    return;
  }
  renderSettings(s);
}
async function loadArch() {
  const a = await api("/api/console/architecture");
  if (!a || a.ok === false || !Array.isArray(a.layers)) {
    const message = tr("代码分层读取失败；", "Codebase architecture unavailable; ") + ((a && (a.why || a.error)) || "响应无效");
    $("#code-meta").textContent = message;
    if (!state.arch) showLoadError(["arch-layers", "arch-roles", "arch-entry", "arch-edges"], message);
    return;
  }
  $("#code-meta").textContent = "";
  renderArch(a);
}
async function loadEvents() {
  const d = await api("/api/console/events?limit=240");
  state.eventsAt = Date.now();
  if (d && d.ok !== false && Array.isArray(d.events)) {
    state.eventError = "";
    state.eventsLoaded = true;
    renderEvents(d.events);
    return;
  }
  state.eventError = (d && d.why) || tr("事件响应无效", "Invalid event response");
  if (state.eventsLoaded) { renderEvents(state.events); return; }
  const message = `<div class="empty">${esc(tr("事件读取失败；不是没有事件。", "Events unavailable; this does not mean there are no events."))}</div>`;
  $("#ev-list").innerHTML = message;
  $("#ov-events").innerHTML = message;
}
// ── 诊断：体检、主题明细与深度追踪 ─────────────────────────
const DG_LEVEL_CN = { error: "错误", warn: "警告", unknown: "未知", ok: "正常" };
const DG_LEVEL_EN = { error: "error", warn: "warn", unknown: "unknown", ok: "ok" };
const DG_AREA_EN = { engine: "Engine", services: "Services", store: "Ledger",
  dag: "Dependencies", transcripts: "Transcripts", delivery: "Delivery",
  state: "Pending", capacity: "Capacity", config: "Config" };
const DG_SRC_EN = { topic: "topic", unit: "unit", session: "session",
  human: "human", transcript: "transcript", delivery: "delivery" };
const dgLevel = (lv) => tr(DG_LEVEL_CN[lv] || lv, DG_LEVEL_EN[lv] || lv);
const dgArea = (id, label) => tr(label, DG_AREA_EN[id] || label);
function dgAge(sec) {
  if (sec == null) return tr("未知", "unknown");
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  if (sec < 60) return sec + "s";
  if (sec < 3600) return Math.floor(sec / 60) + "m";
  if (sec < 86400) return (sec / 3600).toFixed(1) + "h";
  return (sec / 86400).toFixed(1) + "d";
}
function dgMetric(label, value, sub, pct, cls) {
  const bar = pct == null ? "" :
    `<div class="dg-meter"><i class="${esc(cls || "")}" style="width:${Math.max(0, Math.min(100, Number(pct) || 0))}%"></i></div>`;
  return `<div class="m"><div class="k">${esc(label)}</div><div class="v">${esc(value)}</div>
    <div class="s">${esc(sub || " ")}</div>${bar}</div>`;
}
function renderDiagResources() {
  const d = state.diag; if (!d) return;
  const r = d.resources || {}, s = r.sessions || {};
  const mem = r.mem_avail_mb == null ? tr("未知", "unknown") : `${r.mem_avail_mb} MB`;
  const memSub = r.mem_total_mb == null
    ? tr(`内存遥测不可用 · ${r.mem_unknown_reason || r.mem_source || "unknown"}`,
         `Memory telemetry unavailable · ${r.mem_unknown_reason || r.mem_source || "unknown"}`)
    : tr(`已用 ${r.mem_used_pct}% · 共 ${r.mem_total_mb} MB · ${r.mem_source || ""}`,
         `${r.mem_used_pct}% used · ${r.mem_total_mb} MB total · ${r.mem_source || ""}`);
  const cpu = r.cpu_pct == null ? tr("未知", "unknown") : `${r.cpu_pct}%`;
  const cpuSub = r.cores == null ? tr("核数未知", "cores unknown")
    : tr(`${r.cores} 核 · ≥90% 不再新增会话`, `${r.cores} cores · no new sessions at ≥90%`);
  const slots = s.budget == null ? tr("未知", "unknown") : `${s.active ?? "–"} / ${s.budget}`;
  const slotsSub = s.error ? s.error : tr(
    `等待 ${s.waiters ?? "–"} · 单会话 ${s.session_mb ?? "–"}MB（${s.session_why || "?"}）`,
    `waiting ${s.waiters ?? "–"} · ${s.session_mb ?? "–"}MB per session (${s.session_why || "?"})`);
  const dk = r.disk || {};
  const disk = dk.free_gb == null ? tr("未知", "unknown") : `${dk.free_gb} GB`;
  const diskSub = dk.total_gb == null ? tr("读不到磁盘用量", "disk usage unavailable")
    : tr(`共 ${dk.total_gb} GB · ${dk.root || ""}`, `${dk.total_gb} GB total · ${dk.root || ""}`);
  const api = s.api || {};
  const apiV = api.state || "unknown";
  const memPct = r.mem_used_pct == null ? null : r.mem_used_pct;
  const slotPct = (s.budget && s.active != null) ? Math.min(100, s.active / s.budget * 100) : null;
  const diskPct = (dk.total_gb && dk.free_gb != null) ? (dk.total_gb - dk.free_gb) / dk.total_gb * 100 : null;
  $("#dg-res").innerHTML = [
    dgMetric(tr("可用内存", "Memory"), mem, memSub, memPct,
      memPct >= 90 ? "bad" : memPct >= 75 ? "warn" : "ok"),
    dgMetric("CPU", cpu, cpuSub, r.cpu_pct, (r.cpu_pct || 0) >= 90 ? "warn" : "ok"),
    dgMetric(tr("会话槽", "Session slots"), slots, slotsSub, slotPct, slotPct >= 100 ? "warn" : "ok"),
    dgMetric(tr("磁盘", "Disk"), disk, diskSub, diskPct,
      diskPct >= 95 ? "bad" : diskPct >= 85 ? "warn" : "ok"),
    dgMetric(tr("模型 API", "Model API"), apiV, api.reason || tr("未接入观测", "not wired"),
      api.score == null ? null : api.score * 100,
      apiV === "saturated" ? "warn" : apiV === "clear" ? "ok" : ""),
  ].join("");
}
function renderDiagnostics(d) {
  state.diag = d;
  state.diagAt = Date.now();
  const c = d.counts || {};
  const verdict = d.verdict || "unknown";
  const V = {
    error: tr(`有 ${c.error || 0} 项必须处理`, `${c.error || 0} checks need action`),
    warn: tr(`${c.warn || 0} 项需要注意`, `${c.warn || 0} checks need attention`),
    ok: tr("全部检查通过", "All checks passed"),
    unknown: tr("证据不足，无法判定", "Not enough evidence"),
  };
  const v = $("#dg-verdict");
  v.className = "dg-verdict " + verdict;
  const scan = (d.ledger || {}).scan || {};
  v.innerHTML = `<div class="k">Verdict</div><h2>${esc(V[verdict] || V.unknown)}</h2>
    <div class="line"></div><div class="why">${esc(tr(
      `扫描 ${scan.scanned ?? 0}/${scan.total ?? 0} 个主题 · 用时 ${d.elapsed_ms ?? "?"}ms · 读不到的项不会被写成正常`,
      `Scanned ${scan.scanned ?? 0}/${scan.total ?? 0} themes · ${d.elapsed_ms ?? "?"}ms · unreadable items are never reported as normal`))}</div>`;
  $("#dg-counts").innerHTML = ["error", "warn", "unknown", "ok"].map((k) =>
    `<div class="dg-count ${k}"><b>${c[k] ?? "–"}</b><span>${esc(dgLevel(k))}</span></div>`).join("");
  $("#dg-areas").innerHTML = (d.areas || []).map((a) =>
    `<button type="button" class="dg-area ${esc(a.worst || "ok")}${a.id === state.diagArea ? " on" : ""}"
      data-a="${esc(a.id)}" title="${esc(tr("点击只看这一组；再点一次取消", "Click to filter this group; click again to clear"))}">
      <span class="l">${esc(dgArea(a.id, a.label))}</span>
      <span class="n"><i class="w"></i>${a.count ?? 0}</span></button>`).join("");
  $("#dg-meta").textContent = `${d.at || ""}${scan.truncated ? tr(" · 仅深扫最近主题", " · recent themes only") : ""}`;
  renderDiagResources();
  renderDiagChecks();
  renderDiagTopics();
  ensureDiagTopic();
}
function renderDiagChecks() {
  const d = state.diag; if (!d) return;
  const areas = d.areas || [];
  const cur = state.diagArea;
  $("#dg-area").innerHTML = `<option value="">${esc(tr("全部区域", "All areas"))}</option>` +
    areas.filter((a) => a.count).map((a) =>
      `<option value="${esc(a.id)}">${esc(dgArea(a.id, a.label))}（${a.count}）</option>`).join("");
  $("#dg-area").value = cur;
  const checks = (d.checks || []).filter((c) =>
    (state.diagFilter === "all" || c.level === state.diagFilter) &&
    (!state.diagArea || c.area === state.diagArea));
  $("#dg-checks-meta").textContent = `${checks.length} / ${(d.checks || []).length}`;
  if (!checks.length) {
    $("#dg-checks").innerHTML = `<div class="empty">${esc(tr(
      "没有符合筛选条件的检查项。", "No checks match the current filter."))}</div>`;
    return;
  }
  let html = "";
  areas.forEach((a) => {
    const rows = checks.filter((c) => c.area === a.id);
    if (!rows.length) return;
    html += `<div class="dg-group"><div class="dg-group-h"><b>${esc(dgArea(a.id, a.label))}</b>
      <span>${esc(a.id)} · ${rows.length}</span></div>`;
    html += rows.map((c) => {
      const ev = (c.evidence || []).filter((x) => x && String(x.v ?? "") !== "")
        .map((x) => `<dt>${esc(x.k)}</dt><dd>${esc(x.v)}</dd>`).join("");
      const paths = (c.paths || []).map((p) => `<span class="dg-path">${esc(p)}</span>`).join(" ");
      return `<details class="dg-check lv-${esc(c.level)}"><summary>
        <span class="lv ${esc(c.level)}">${esc(dgLevel(c.level))}</span>
        <span class="t">${esc(c.title)}</span>
        <span class="s">${esc(c.summary)}</span>
        <span class="cv">›</span></summary>
        <div class="dg-body">
          ${ev ? `<dl class="dg-kv">${ev}</dl>` : ""}
          ${(c.topics || []).length ? `<div class="row">${c.topics.map((t) =>
            `<button type="button" class="btn sm" onclick="openProject('${jsArg(t)}')">${esc(t)}</button>`).join("")}</div>` : ""}
          ${paths ? `<div>${paths}</div>` : ""}
          ${c.source ? `<div class="dg-path">source: ${esc(c.source)}</div>` : ""}
          ${c.remedy ? `<div class="dg-fix"><b>${esc(tr("怎么查：", "How to check: "))}</b>${esc(c.remedy)}</div>` : ""}
        </div></details>`;
    }).join("");
    html += "</div>";
  });
  $("#dg-checks").innerHTML = html;
}
function renderDiagTopics() {
  const d = state.diag; if (!d) return;
  const rows = d.topics || [];
  const scan = (d.ledger || {}).scan || {};
  $("#dg-topics-meta").textContent = `${rows.length}` +
    (scan.truncated ? tr(` · 已省略 ${scan.skipped} 个更早主题`, ` · ${scan.skipped} older themes omitted`) : "");
  if (!rows.length) {
    $("#dg-topics").innerHTML = `<tr><td colspan="7"><div class="empty">${esc(tr(
      "还没有任何主题。", "No themes yet."))}</div></td></tr>`;
    return;
  }
  $("#dg-topics").innerHTML = rows.map((t) => {
    if (t.scan_error) {
      return `<tr><td class="tn">${esc(t.name)}</td>
        <td colspan="6" class="bad">${esc(t.scan_error)}</td></tr>`;
    }
    const u = t.units || {}, ev = t.events || {}, ts = t.transcripts || {};
    const units = u.present ? String(u.total ?? 0) : "—";
    const unitsSub = u.present ? Object.entries(u.by_phase || {})
      .map(([k, n]) => `${k} ${n}`).join(" · ") : "";
    const age = t.last_seen_age_s == null ? tr("未知", "unknown") : dgAge(t.last_seen_age_s);
    const evCell = ev.exists ? `${ev.lines ?? 0}${ev.bad ? ` <span class="bad">${tr("坏", "bad")} ${ev.bad}</span>` : ""}` : "—";
    const trCell = ts.present ? `${ts.files ?? 0}/${ts.lines ?? 0}${ts.bad ? ` <span class="bad">${tr("坏", "bad")} ${ts.bad}</span>` : ""}` : "—";
    const locks = t.locks || {};
    const held = [locks.meta === true ? "meta" : "", locks.quad === true ? "nodes" : ""].filter(Boolean);
    const lockCell = held.length ? held.join(" · ") : (locks.meta == null && locks.quad == null ? "?" : "—");
    return `<tr class="click" onclick="openProject('${jsArg(t.name)}')">
      <td class="tn mono-s">${esc(t.name)}</td>
      <td>${phasePill(t.phase)}</td>
      <td>${esc(units)}${unitsSub ? `<div class="l3">${esc(short(unitsSub, 36))}</div>` : ""}</td>
      <td>${esc(age)}</td><td>${evCell}</td><td>${trCell}</td><td>${esc(lockCell)}</td></tr>`;
  }).join("");
}
function renderDiagTrace() {
  const d = state.diagTrace;
  if (!d) return;
  const all = d.rows || [];
  const rows = all.filter((r) => state.diagSrc === "all" || r.source === state.diagSrc);
  $("#dg-trace-meta").textContent = `${d.topic} · ${d.total ?? rows.length} ${tr("条", "rows")}` +
    (d.truncated ? tr(` · 只显示最近 ${d.count}`, ` · latest ${d.count} shown`) : "");
  $("#dg-trace-note").textContent = Object.entries(d.sources || {})
    .map(([k, n]) => `${tr(k, DG_SRC_EN[k] || k)} ${n}`).join(" · ");
  if (!rows.length) {
    $("#dg-trace").innerHTML = `<div class="empty">${esc(tr(
      "这个来源还没有可显示的事件（不是读取失败）。",
      "No rows for this source yet (this is not a read failure)."))}</div>`;
    return;
  }
  $("#dg-trace").innerHTML = rows.slice().reverse().map((r) => `<div class="dg-tr">
    <span class="ts">${esc(when(r.ts))}</span>
    <span class="src">${esc(tr(r.source, DG_SRC_EN[r.source] || r.source))}</span>
    <span class="u">${esc(r.unit_id || "—")}</span>
    <span class="b"><b>${esc(r.title)}</b>${r.detail ? `<span>${esc(r.detail)}</span>` : ""}</span>
  </div>`).join("");
}
function ensureDiagTopic() {
  const d = state.diag; if (!d) return;
  const list = (d.topics || []).filter((t) => !t.scan_error);
  if (!list.some((t) => t.name === state.diagTopic)) {
    const pick = list.find((t) => t.open) || list[0];
    state.diagTopic = pick ? pick.name : "";
    state.diagTrace = null;
    state.diagTraceAt = 0;
  }
  $("#dg-topic").innerHTML = list.length
    ? list.map((t) => `<option value="${esc(t.name)}"${t.name === state.diagTopic ? " selected" : ""}>${esc(t.name)}</option>`).join("")
    : `<option value="">${esc(tr("没有可追踪的主题", "No theme to trace"))}</option>`;
  if (state.diagTopic) loadDiagTrace(false);
}
let DIAG_INFLIGHT = null;
async function loadDiagnostics() {
  if (DIAG_INFLIGHT) return DIAG_INFLIGHT;
  DIAG_INFLIGHT = (async () => {
    const d = await api("/api/console/diagnostics");
    if (!d || d.ok === false) {
      const why = (d && d.why) || tr("响应无效", "invalid response");
      $("#dg-meta").textContent = why;
      if (!state.diag) {
        $("#dg-checks").innerHTML = `<div class="empty">${esc(tr(
          "诊断读取失败；不是没有检查项。", "Diagnostics unavailable; this does not mean there is nothing to check."))}</div>`;
      }
      return;
    }
    renderDiagnostics(d);
  })().finally(() => { DIAG_INFLIGHT = null; });
  return DIAG_INFLIGHT;
}
let DIAG_TRACE_INFLIGHT = null;
async function loadDiagTrace(force) {
  const name = state.diagTopic;
  if (!name) return;
  if (!force && state.diagTrace && state.diagTrace.topic === name
      && Date.now() - state.diagTraceAt < 15000) {
    renderDiagTrace();
    return;
  }
  if (DIAG_TRACE_INFLIGHT === name) return;
  DIAG_TRACE_INFLIGHT = name;
  try {
    const d = await api(`/api/console/trace?name=${encodeURIComponent(name)}&limit=1200`);
    if (state.diagTopic !== name) return;   // 用户在等待期间切了主题：丢弃旧响应
    if (!d || d.ok === false) {
      $("#dg-trace").innerHTML = `<div class="empty">${esc(
        (d && d.why) || tr("追踪读取失败", "Trace unavailable"))}</div>`;
      $("#dg-trace-meta").textContent = "";
      return;
    }
    state.diagTrace = d;
    state.diagTraceAt = Date.now();
    renderDiagTrace();
  } finally {
    if (DIAG_TRACE_INFLIGHT === name) DIAG_TRACE_INFLIGHT = null;
  }
}
$("#dg-refresh").onclick = () => { state.diagAt = 0; state.diagTraceAt = 0; loadDiagnostics(); };
$("#dg-filter").onclick = (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.diagFilter = b.dataset.f;
  $$("#dg-filter button").forEach((x) => x.classList.toggle("on", x === b));
  renderDiagChecks();
};
$("#dg-area").onchange = (e) => { state.diagArea = e.target.value; renderDiagChecks(); };
$("#dg-areas").onclick = (e) => {
  const b = e.target.closest(".dg-area"); if (!b) return;
  state.diagArea = state.diagArea === b.dataset.a ? "" : b.dataset.a;
  $$("#dg-areas .dg-area").forEach((x) =>
    x.classList.toggle("on", x.dataset.a === state.diagArea));
  $("#dg-area").value = state.diagArea;
  renderDiagChecks();
};
$("#dg-topic").onchange = (e) => {
  state.diagTopic = e.target.value;
  state.diagTrace = null;
  state.diagTraceAt = 0;
  loadDiagTrace(true);
};
$("#dg-src").onclick = (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.diagSrc = b.dataset.s;
  $$("#dg-src button").forEach((x) => x.classList.toggle("on", x === b));
  renderDiagTrace();
};

// ── 执行者：本机 CLI agent / 路由 / 沙箱 / MCP（只读）──────────────
// 数据 GET /api/console/agents（apps/console.agents_overview）。
// 纪律：available 只表示「二进制在 PATH / endpoint 配了」，不证明登录态与
// flag 语义；内置模板标注 builtin-unverified；坏配置进 errors 明说，
// 不伪造可用；读不到的显示为读不到，不写 0。
const AG_TPL_SRC = {
  "builtin-unverified": {
    cn: "内置模板 · 未逐家验证", en: "Built-in template · unverified", cls: "warn",
    tipZh: "按各工具公开的 headless 用法编写，未经真机逐家验证；探测只证明二进制与版本，不证明 flag 语义",
    tipEn: "Written from each tool's public headless usage, not verified per tool on this machine; probing only proves the binary and version, not flag semantics",
  },
  "user-manifest": {
    cn: "agents.d 覆盖", en: "agents.d override", cls: "ok",
    tipZh: "来自 config/agents.d/<name>.json 的用户 manifest",
    tipEn: "From a user manifest in config/agents.d/<name>.json",
  },
  "configured": {
    cn: "agents.json 覆盖", en: "agents.json override", cls: "ok",
    tipZh: "来自 config/agents.json 驱动条目的覆盖字段（模板 argv_template 整体替换，不拼接）",
    tipEn: "Overridden by the driver entry in config/agents.json (argv_template replaces, never concatenates)",
  },
};
function agArgvText(argv) {
  if (!Array.isArray(argv)) return "";
  return argv.map((e) => {
    if (typeof e === "string") return e;
    if (e && typeof e === "object") {
      const cond = e.when ? tr(`当指定 ${e.when} 时`, `when ${e.when}`) : tr("条件项", "conditional");
      const parts = (Array.isArray(e.argv) ? e.argv : [e.argv]).filter((x) => x != null).join(" ");
      return `[${cond}: ${parts}]`;
    }
    return String(e ?? "");
  }).join(" ");
}
function agAvailTag(v, onCls) {
  if (v === true) return `<span class="ag-tag ${onCls || "ok"}">${esc(tr("可用", "available"))}</span>`;
  if (v === false) return `<span class="ag-tag bad">${esc(tr("不可用", "unavailable"))}</span>`;
  return `<span class="ag-tag warn">${esc(tr("未判定", "unknown"))}</span>`;
}
function renderAgents(d) {
  state.agents = d;
  state.agentsAt = Date.now();
  const body = $("#ag-body");
  if (!body) return;
  const sum = d.summary || {}, cfg = d.config || {}, ds = d.default_state || {},
        sb = d.sandbox || {}, eng = d.engine || {}, rt = d.route || null,
        be = (d.backend && typeof d.backend === "object") ? d.backend : {},
        ob = (d.onboarding && typeof d.onboarding === "object") ? d.onboarding : {},
        rb = (Array.isArray(d.rolebook) ? d.rolebook : []).filter((r) => r && typeof r === "object"),
        kinds = (Array.isArray(d.kinds) ? d.kinds : []).filter((k) => k && typeof k === "object"),
        mech = (Array.isArray(d.mechanisms) ? d.mechanisms : []).filter((m) => m && typeof m === "object"),
        usage = (d.usage && typeof d.usage === "object") ? d.usage : null,
        agents = (Array.isArray(d.agents) ? d.agents : []).filter((a) => a && typeof a === "object"),
        roles = (Array.isArray(d.roles) ? d.roles : []).filter((r) => r && typeof r === "object"),
        mcps = (Array.isArray(d.mcp_servers) ? d.mcp_servers : []).filter((m) => m && typeof m === "object"),
        errors = (Array.isArray(d.errors) ? d.errors : []).map(String),
        known = Array.isArray(d.known_manifests) ? d.known_manifests.map(String) : [],
        fbs = Array.isArray(d.fallbacks) ? d.fallbacks.map(String) : [];
  const en = state.lang === "en";
  const meta = $("#ag-meta");
  if (meta) {
    meta.textContent = [d.at || "", d.platform || "",
      cfg.probed ? tr("已探测版本", "versions probed") : tr("未探测版本", "versions not probed")]
      .filter(Boolean).join(" · ");
  }

  let html = "";
  // 1) 缺口与错误：先摊开，再谈数据
  if (errors.length) {
    html += `<div class="ag-banner bad"><b>${esc(tr("配置或读取有问题：", "Configuration or read problems: "))}</b>` +
      `<ul>${errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>`;
  }
  if (!cfg.exists) {
    html += `<div class="ag-banner"><b>${esc(tr("尚未生成执行者配置", "No agents configuration yet"))}</b>` +
      `（<code>${esc(cfg.path || "config/agents.json")}</code>）。` + esc(tr(
        "此刻按默认执行者名路由；系统不自带模型，只启动本机已装并登录的 CLI agent，或你声明的后端。",
        "Routing currently uses the default agent name only. The system ships no model; it launches CLI agents already installed and signed in on this machine, or backends you declare.")) +
      `<ul><li>${esc(tr("先看本机装了什么（只读、零写入）：", "See what is installed (read-only, zero writes): "))}<code>python3 scripts/bootstrap.py --check</code></li>` +
      `<li>${esc(tr("按已装工具生成配置（不覆盖已有文件）：", "Generate config from what is installed (never overwrites): "))}<code>python3 scripts/bootstrap.py</code></li>` +
      `<li>${esc(tr("也可以参考示例手写：", "Or copy the example by hand: "))}<code>config/agents.example.json</code></li></ul></div>`;
  }
  if (agents.length === 0) {
    html += `<div class="ag-banner${errors.length ? " bad" : ""}"><b>${esc(tr("没有发现任何执行者", "No agents found"))}</b>：` +
      esc(tr(
        "PATH 里没有内置清单里的 CLI（claude / codex / gemini / …），配置里也没有声明驱动。装好并登录一个 CLI agent 后点「刷新」。",
        "None of the CLI agents in the built-in manifest (claude / codex / gemini / …) are on PATH, and no driver is declared in config. Install and sign in to a CLI agent, then click Refresh.")) + `</div>`;
  } else if (sum.available === 0) {
    html += `<div class="ag-banner bad"><b>${esc(tr("注册表里没有可用执行者", "No available agent in the registry"))}</b>：` +
      esc(tr(
        "下面每个条目都不可用；执行前请修好原因或配置回退链，否则任务会失败。",
        "Every entry below is unavailable; fix the reasons or configure fallbacks before running tasks, or tasks will fail.")) + `</div>`;
  }

  // 1.5) 「现在能跑吗」：onboarding.quick_check 的只读投影（与 flow 受理 / 巡检同一判定）
  if (ob.verdict || (Array.isArray(ob.checks) && ob.checks.length)) {
    const checks = (Array.isArray(ob.checks) ? ob.checks : []).filter((c) => c && typeof c === "object");
    const ns = (ob.next_step && typeof ob.next_step === "object") ? ob.next_step : null;
    const pills = checks.map((c) => {
      const ok = c.status === "ok";
      return `<span class="ag-check ${ok ? "ok" : "bad"}" title="${esc(String(c.detail || ""))}"><span class="ag-dot ${ok ? "ok" : "bad"}"></span>${esc(String(c.label || c.id || "?"))}</span>`;
    }).join("");
    const nsCmd = ns && ns.cmd ? String(ns.cmd) : "";
    const cmdIsLine = /^[A-Za-z0-9_./~$-]+(\s|$)/.test(nsCmd);
    html += `<div class="ag-verdict ${ob.ready === true ? "ok" : ob.ready === false ? "bad" : ""}">
      <div class="v-main"><span class="ag-dot ${ob.ready === true ? "ok" : ob.ready === false ? "bad" : "warn"}"></span>
        <b>${esc(tr("现在能跑吗", "Can it run now?"))}</b><span class="v-txt">${esc(String(ob.verdict || ""))}</span></div>
      ${pills ? `<div class="ag-checks">${pills}</div>` : ""}
      ${ns && (ns.label || nsCmd) ? `<div class="v-next"><span class="faint">${esc(tr("下一步", "Next step"))}：</span><b>${esc(String(ns.label || ""))}</b>` +
        (nsCmd ? (cmdIsLine ? ` <code>${esc(nsCmd)}</code>` : ` ${esc(nsCmd)}`) : "") +
        (ns.then ? ` <span class="faint">${esc(tr("然后：", "then: "))}</span><code>${esc(String(ns.then))}</code>` : "") + `</div>` : ""}
      ${ob.ready === true && ob.example_task ? `<div class="v-next"><span class="faint">${esc(tr("示例任务", "Example task"))}：</span>${esc(String(ob.example_task))}</div>` : ""}
    </div>`;
  }

  // 2) 基线磁贴：默认执行者 / 路由 / 默认后端 / 角色 / 沙箱 / 引擎 / MCP
  const dsCls = ds.available === true ? "ok" : ds.available === false ? "bad" : "warn";
  const dsTxt = ds.available === true ? tr("可用", "available")
    : ds.available === false ? tr("不可用", "unavailable")
    : (ds.known ? tr("内建 CLI 名，按模板/二进制解析", "built-in CLI name, resolved via template/binary") : tr("未判定", "unknown"));
  const dsSub = [ds.available === true || ds.available === false ? dsTxt : "",
    ds.why ? String(ds.why) : "",
    fbs.length ? tr("回退链：", "Fallbacks: ") + fbs.join(" → ") : ""].filter(Boolean).join(" · ");
  let rtVal = tr("未计算", "not computed"), rtDot = "warn", rtSub = tr("注册表为空，路由预览未计算", "Registry is empty; route preview not computed");
  if (rt && rt.error) {
    rtVal = tr("出错", "error"); rtDot = "bad"; rtSub = String(rt.error);
  } else if (rt && rt.agent) {
    const rrow = agents.find((a) => a.name === rt.agent);
    rtDot = rrow ? (rrow.available ? "ok" : "bad") : "warn";
    rtVal = String(rt.agent) + (rt.degraded ? " " + tr("（已降级）", "(degraded)") : "");
    const srcMap = { unit: tr("Unit 指定", "unit override"), role: tr("角色路由", "role route"),
      fallback: tr("回退链", "fallback chain"), default: tr("默认", "default") };
    rtSub = [tr("来源：", "Source: ") + (srcMap[rt.source] || String(rt.source || "?")),
      (rt.tried || []).length ? tr("试过：", "Tried: ") + (rt.tried || []).join(" → ") : ""].filter(Boolean).join(" · ");
  }
  const beOk = be.ok === true, beBad = be.ok === false;
  const beDot = beOk ? "ok" : beBad ? "bad" : "warn";
  const beVal = beOk ? tr("可派发", "dispatchable") : beBad ? tr("不可派发", "not dispatchable") : tr("未判定", "unknown");
  const beSub = [be.backend ? tr(`后端 ${be.backend}`, `backend ${be.backend}`) : "",
    be.why ? String(be.why) : "",
    (beBad && be.hint) ? tr("修法：", "fix: ") + String(be.hint) : ""].filter(Boolean).join(" · ");
  const rbRun = rb.filter((r) => r.can_dispatch === true).length;
  const rbDecl = rb.filter((r) => r.declared).length;
  const sbOn = sb.enabled === true ? tr("已启用", "enabled")
    : sb.enabled === false ? tr("未启用", "off") : tr("未知", "unknown");
  const sbTag = sb.enabled === true ? "ok" : (sb.enabled === false ? "warn" : "warn");
  const mcpOn = mcps.filter((m) => m && m.enabled === true).length;
  let engDot = "warn", engSub = "";
  if (eng.why) {
    engSub = esc(eng.why);
  } else if (eng.engine === "command") {
    const okT = eng.argv_template_ok === true;
    engDot = okT ? "ok" : "bad";
    engSub = okT
      ? tr("自定义 argv 模板：", "Custom argv template: ") + `<code>${esc(agArgvText(eng.argv_template))}</code>`
      : esc(tr("engine=command 但 argv_template 缺失或为空 → 实际回落 hermes 路径",
        "engine=command but argv_template is missing or empty → falls back to the hermes path"));
  } else if (eng.engine) {
    if (eng.bin_exists === true) {
      engDot = "ok";
      engSub = `<code>${esc(eng.bin)}</code>`;
    } else if (eng.bin_exists === false) {
      engDot = "bad";
      engSub = esc(tr("二进制不存在：", "binary missing: ")) + `<code>${esc(eng.bin || "—")}</code><br>` + esc(tr(
        "装 Hermes（env HERMES_BIN 或 runtime.json 的 bin 可改路径），或在 config/agents.json 声明驱动使用 CLI agent / api / http 后端。",
        "Install Hermes (override the path via env HERMES_BIN or runtime.json bin), or declare drivers in config/agents.json to use a CLI agent / api / http backend."));
    } else {
      engSub = esc(tr("未检测到二进制路径", "no binary path detected"));
    }
  } else {
    engSub = esc(tr("未读到执行引擎配置", "execution engine config unavailable"));
  }
  const tile = (k, dotCls, vHtml, sub) =>
    `<div class="ag-tile"><div class="k">${dotCls ? `<span class="ag-dot ${dotCls}"></span>` : ""}${esc(k)}</div>` +
    `<div class="v">${vHtml}</div>${sub ? `<div class="s">${sub}</div>` : ""}</div>`;
  html += `<div class="ag-base">` +
    tile(tr("可用执行者", "Available agents"),
      agents.length ? (sum.available ? "ok" : "bad") : "warn",
      `${esc(sum.available ?? "?")} <span class="faint">/ ${esc(sum.total ?? "?")}</span>`,
      esc(tr(`配置声明 ${sum.configured ?? "?"} 个 · 内建 CLI 清单 ${sum.builtin_known ?? "?"} 个名称`,
        `${sum.configured ?? "?"} configured · ${sum.builtin_known ?? "?"} built-in CLI names`))) +
    tile(tr("默认执行者", "Default agent"), dsCls, esc(String(ds.name || "?")), esc(dsSub)) +
    tile(tr("路由预览", "Route preview"), rtDot, esc(rtVal), esc(rtSub)) +
    tile(tr("默认后端", "Default backend"), beDot, esc(beVal), esc(beSub)) +
    tile(tr("内建角色", "Built-in roles"), rb.length ? (rbRun ? "ok" : "warn") : "warn",
      `${esc(rbRun)} <span class="faint">/ ${esc(rb.length)}</span>`,
      esc(tr(`${rb.length} 个角色里 ${rbRun} 个后端可运行 · ${rbDecl} 个声明了专属路由`,
        `${rbRun} of ${rb.length} roles runnable on the backend · ${rbDecl} with a dedicated route`))) +
    tile(tr("沙箱", "Sandbox"), sbTag,
      `${esc(sb.mode || "?")} <span class="ag-tag ${sbTag}">${esc(sbOn)}</span>`,
      esc([sb.why || "", sb.platform || ""].filter(Boolean).join(" · "))) +
    tile(tr("执行引擎", "Execution engine"), engDot,
      esc(eng.engine == null ? tr("未知", "unknown") : String(eng.engine)), engSub) +
    tile(tr("MCP 声明", "Declared MCP servers"), mcps.length ? "ok" : "warn",
      `${esc(mcps.length)} <span class="faint">${esc(tr("个", "total"))}</span>`,
      esc(mcps.length ? tr(`${mcpOn} 个启用 · 读自 agents.json`, `${mcpOn} enabled · from agents.json`)
        : tr("未声明；CLI agent 仍用自己账号配置里的 MCP", "None declared; CLI agents still use MCP from their own configs"))) +
    `</div>`;

  // 2.5) 内建角色名册：工作流里的角色，派给谁、能不能派
  html += `<div class="ag-sub">${esc(tr("内建角色名册", "Built-in roles"))}` +
    `<span class="r">${esc(tr(`流程里的角色 · ${rb.length} 个（可派 / 控制面 / 治理）`, `roles in the workflow · ${rb.length} (dispatchable / control-plane / governance)`))}</span></div>`;
  if (!rb.length) {
    html += `<div class="empty ag-empty-note">${esc(tr("没有角色名册数据。", "No role data."))}</div>`;
  } else {
    html += `<div class="ag-list">` + rb.map((r) => {
      const can = r.can_dispatch === true, bad = r.can_dispatch === false;
      const tags = [];
      if (r.runnable === true) tags.push(`<span class="ag-tag ok">${esc(tr("规划者可派活", "planner-dispatchable"))}</span>`);
      else if (r.runnable === false) tags.push(`<span class="ag-tag">${esc(tr("控制面 / 治理 · 不可派活", "control-plane / governance · not assignable"))}</span>`);
      if (r.declared) tags.push(`<span class="ag-tag acc">${esc(tr("已声明路由", "route declared"))}</span>`);
      if (r.builtin === false) tags.push(`<span class="ag-tag warn">${esc(tr("非内建角色", "non-builtin role"))}</span>`);
      tags.push(can ? `<span class="ag-tag ok">${esc(tr("后端可运行", "backend runnable"))}</span>`
        : bad ? `<span class="ag-tag bad">${esc(tr("后端不可运行", "backend not runnable"))}</span>`
        : `<span class="ag-tag warn">${esc(tr("后端未判定", "backend unknown"))}</span>`);
      const kv = [];
      if (r.desc) kv.push([tr("职责", "duty"), esc(String(r.desc))]);
      kv.push([tr("任务类型", "task type"), r.task_type
        ? `<span class="ag-tag">${esc(String(r.task_type))}</span>`
        : `<span class="faint">${esc(tr("提示词未声明任务类型", "no task type in the prompt file"))}</span>`]);
      kv.push([tr("提示词", "prompt file"), r.prompt_exists
        ? `<code>${esc(String(r.prompt_file || ""))}</code> <span class="faint">· ${esc(String(r.prompt_lines ?? "?"))} ${esc(tr("行", "lines"))}</span>`
        : `<span class="faint">${esc(tr("未找到", "missing"))} <code>${esc(String(r.prompt_file || ""))}</code>（${esc(tr("按内建提示词兜底", "falls back to the built-in prompt"))}）</span>`]);
      kv.push([tr("路由", "route"),
        `<span class="faint">${esc(tr("声明", "declared"))}：</span>` +
        (r.declared ? `<code>${esc(String(r.declared_driver || "?"))}</code>` : `<span class="faint">${esc(tr("无（用默认）", "none (default)"))}</span>`) +
        ` <span class="faint">→</span> <b>${esc(String(r.effective_agent || "?"))}</b>` +
        (r.effective_type ? ` <span class="faint">(${esc(String(r.effective_type))})</span>` : "")]);
      if (r.why) kv.push([tr(bad ? "判定" : "说明", bad ? "verdict" : "note"),
        `<span class="${can ? "" : "ag-bad"}">${esc(String(r.why))}</span>`]);
      if (bad && r.hint && r.declared) kv.push([tr("修法", "fix"), `<span class="ag-warn">${esc(String(r.hint))}</span>`]);
      return `<article class="ag-item${bad ? " off" : ""}">
        <div class="ag-head"><span class="ag-dot ${can ? "ok" : bad ? "bad" : "warn"}"></span>
          <span class="nm">${esc(String(r.role || "?"))}</span><span class="sp"></span></div>
        <div class="ag-tags">${tags.join("")}</div>
        <div class="ag-kv">${kv.map(([k, v]) => `<div class="k">${esc(k)}</div><div class="v">${v}</div>`).join("")}</div></article>`;
    }).join("") + `</div>`;
  }
  if (mech.length) {
    html += `<div class="ag-empty-note"><span class="faint">${esc(tr("系统机制（不是可派 agent）：", "System mechanisms (not dispatchable agents): "))}</span>` +
      mech.map((m) => `<b>${esc(String(m.role || "?"))}</b> ${esc(String(m.desc || ""))}`).join(" · ") + `</div>`;
  }

  // 3) 本机执行者卡片
  html += `<div class="ag-sub">${esc(tr("本机执行者", "Local agents"))}` +
    `<span class="r">${esc(known.length ? tr(`内建清单：${known.join(" / ")}`, `Built-in manifest: ${known.join(" / ")}`)
      : tr("内建清单为空", "Built-in manifest is empty"))}</span></div>`;
  if (!agents.length) {
    html += `<div class="empty ag-empty-note">${esc(tr("没有可显示的注册项。", "No registered agents to show."))}</div>`;
  } else {
    html += `<div class="ag-list">` + agents.map((a) => {
      const avail = a.available === true;
      const tags = [avail ? `<span class="ag-tag ok">${esc(tr("可用", "available"))}</span>`
        : `<span class="ag-tag bad">${esc(tr("不可用", "unavailable"))}</span>`,
        `<span class="ag-tag">${esc(a.kind || "?")}</span>`,
        a.configured ? `<span class="ag-tag acc">${esc(tr("配置声明", "configured"))}</span>`
          : `<span class="ag-tag">${esc(tr("本机发现", "discovered"))}</span>`,
        a.native ? `<span class="ag-tag">${esc(tr("原生 Hermes 路径", "native Hermes path"))}</span>` : "",
        a.family ? `<span class="ag-tag">${esc(tr("家族 ", "family "))}${esc(a.family)}</span>` : "",
        a.resume ? `<span class="ag-tag">${esc(tr("可续会话", "resumable"))}</span>` : "",
        a.session_id_regex ? `<span class="ag-tag">${esc(tr("可解析会话 id", "session id regex"))}</span>` : ""];
      const ti = AG_TPL_SRC[a.template_source];
      if (ti) tags.push(`<span class="ag-tag ${ti.cls}" title="${esc(tr(ti.tipZh, ti.tipEn))}">${esc(tr(ti.cn, ti.en))}</span>`);
      const kv = [];
      const kindKey = String(a.kind || "").toLowerCase();
      const cliKind = kindKey === "cli" || kindKey === "hermes" || kindKey === "command";
      if (cliKind) kv.push([tr("命令", "command"), a.command ? `<code>${esc(a.command)}</code>`
        : `<span class="faint">${esc(tr("未声明（按名字 / manifest 解析）", "not declared (resolved by name / manifest)"))}</span>`]);
      else if (a.endpoint) kv.push([tr("端点", "endpoint"), `<code>${esc(a.endpoint)}</code>`]);
      if (a.why) kv.push([tr(a.available ? "说明" : "原因", a.available ? "note" : "reason"), `<span class="${avail ? "" : "ag-bad"}">${esc(a.why)}</span>`]);
      kv.push([tr("能力", "capabilities"), (Array.isArray(a.capabilities) ? a.capabilities : []).length ? esc(a.capabilities.join(" · "))
        : `<span class="faint">${esc(tr("未声明", "not declared"))}</span>`]);
      if (Array.isArray(a.protocols) && a.protocols.length) kv.push([tr("协议", "protocols"), esc(a.protocols.join(" · "))]);
      if (a.probe && typeof a.probe === "object") {
        const pr = a.probe, ver = String(pr.version || "").trim();
        const who = tr("探测版本", "probed version");
        const txt = pr.ok ? (ver || tr("退出码 0，但没输出可识别的版本文本", "exit 0 but no recognizable version text"))
          : tr("探测失败：", "probe failed: ") + (pr.error || tr("退出码非 0", "non-zero exit"));
        kv.push([who, `<span class="${pr.ok ? "ag-ok" : "ag-bad"}">${esc(txt)}</span><span class="faint"> · ${esc(pr.proves || "binary+version only")}</span>`]);
      } else if (avail && !cfg.probed && cliKind) {
        kv.push([tr("探测版本", "probed version"),
          `<span class="faint">${esc(tr("未探测（二进制可用不代表登录态与 flag 可用；点上方「探测版本」只读版本）",
            "not probed (an available binary does not prove sign-in state or flags; click Probe versions above to read the version only)"))}</span>`]);
      }
      const argv = Array.isArray(a.argv_template) ? a.argv_template : [];
      let tpl = "";
      if (a.native && !argv.length) {
        tpl = `<div class="s faint">${esc(tr("原生 Hermes 路径：不经过 argv 模板，模型层 / 租约 / profile 由 Hermes 自己处理。",
          "Native Hermes path: no argv template; Hermes handles the model layer, leases and profiles itself."))}</div>`;
      } else if (argv.length) {
        tpl = `<div class="k faint">${esc(tr("启动模板", "argv template"))}</div><code class="ag-code">${esc(agArgvText(argv))}</code>`;
      } else {
        tpl = `<div class="s faint">${esc(tr("manifest 未声明 argv 模板（按配置决定怎么启动）", "No argv template in the manifest (startup is decided by configuration)"))}</div>`;
      }
      return `<article class="ag-item${avail ? "" : " off"}">
        <div class="ag-head"><span class="ag-dot ${avail ? "ok" : "bad"}"></span>
          <span class="nm">${esc(a.name || "?")}</span><span class="sp"></span></div>
        <div class="ag-tags">${tags.join("")}</div>
        <div class="ag-kv">${kv.map(([k, v]) => `<div class="k">${esc(k)}</div><div class="v">${v}</div>`).join("")}</div>
        ${tpl}</article>`;
    }).join("") + `</div>`;
  }

  // 4) 路由声明（agents.json roles，原样呈现）
  html += `<div class="ag-sub">${esc(tr("路由声明", "Declared routes"))}` +
    `<span class="r">${esc(tr(`config/agents.json 的 roles · ${roles.length} 条`, `roles in config/agents.json · ${roles.length}`))}</span></div>`;
  if (!roles.length) {
    html += `<div class="empty ag-empty-note">${esc(tr("没有单独声明角色路由；所有角色都用默认执行者（见上方名册的「路由」列）。",
      "No per-role routes declared; every role uses the default agent (see the Route column in the roster above)."))}</div>`;
  } else {
    html += `<div class="ag-item"><table class="ag-table"><thead><tr>` +
      `<th>${esc(tr("角色", "Role"))}</th><th>${esc(tr("驱动", "Driver"))}</th><th>${esc(tr("类型", "Type"))}</th>` +
      `<th>${esc(tr("可用", "Available"))}</th><th>${esc(tr("说明", "Note"))}</th></tr></thead><tbody>` +
      roles.map((r) => `<tr><td>${esc(r.role || "?")}</td><td>${esc(r.driver || "?")}</td><td>${esc(r.type || "?")}</td>` +
        `<td>${agAvailTag(r.available === true || r.available === false ? r.available : null)}</td><td>${esc(r.why || "")}</td></tr>`).join("") +
      `</tbody></table></div>`;
  }

  // 5) 后端类型目录：除了 CLI，还能接什么
  html += `<div class="ag-sub">${esc(tr("可接入的后端类型", "Supported backend kinds"))}` +
    `<span class="r">${esc(tr(`agents.json drivers 的 type 取值 · ${kinds.length} 种（含未用到的）`, `type values in agents.json drivers · ${kinds.length} (including unused)`))}</span></div>`;
  if (!kinds.length) {
    html += `<div class="empty ag-empty-note">${esc(tr("没有后端类型数据。", "No kind data."))}</div>`;
  } else {
    html += `<div class="ag-kind-grid">` + kinds.map((k) => {
      const used = Array.isArray(k.used_by) ? k.used_by.map(String) : [];
      const label = (en && k.label_en) ? String(k.label_en) : String(k.label || "");
      const desc = (en && k.desc_en) ? String(k.desc_en) : String(k.desc || "");
      const needs = (en && k.needs_en) ? String(k.needs_en) : String(k.needs || "");
      return `<div class="ag-kind${k.unknown ? " bad" : ""}">
        <div class="kh"><code>${esc(String(k.kind || "?"))}</code>` +
        (Array.isArray(k.aliases) && k.aliases.length ? `<span class="faint">${esc(tr("别名", "alias"))} ${esc(k.aliases.join(" / "))}</span>` : "") +
        `<span class="sp"></span>${k.unknown ? `<span class="ag-tag bad">${esc(tr("未知类型", "unknown kind"))}</span>`
          : (used.length ? `<span class="ag-tag ok">${esc(tr("已使用", "in use"))}</span>` : `<span class="ag-tag">${esc(tr("未使用", "unused"))}</span>`)}</div>
        <div class="kl">${esc(label)}</div>
        <div class="kd">${esc(desc)}</div>
        <div class="kn"><span class="faint">${esc(tr("需要", "needs"))}</span> ${esc(needs)}</div>
        ${used.length ? `<div class="kn"><span class="faint">${esc(tr("已声明驱动", "declared drivers"))}</span> ${used.map((x) => `<code>${esc(x)}</code>`).join(" ")}</div>` : ""}
      </div>`;
    }).join("") + `</div>`;
  }

  // 6) MCP 声明表
  html += `<div class="ag-sub">${esc(tr("MCP 声明", "Declared MCP servers"))}` +
    `<span class="r">${esc(tr(`${mcps.length} 条 · ${mcpOn} 个启用`, `${mcps.length} declared · ${mcpOn} enabled`))}</span></div>`;
  if (!mcps.length) {
    html += `<div class="empty ag-empty-note">${esc(tr(
      "config/agents.json 里没有声明 mcp_servers。CLI agent 仍使用各自账号配置里的 MCP，不经过这里。",
      "No mcp_servers declared in config/agents.json. CLI agents still use MCP from their own account configs; those do not appear here."))}</div>`;
  } else {
    html += `<div class="ag-item"><table class="ag-table"><thead><tr>` +
      `<th>${esc(tr("名称", "Name"))}</th><th>${esc(tr("状态", "State"))}</th><th>${esc(tr("传输", "Transport"))}</th><th>${esc(tr("目标", "Target"))}</th></tr></thead><tbody>` +
      mcps.map((m) => {
        const on = m.enabled === true;
        return `<tr><td>${esc(m.name || "?")}</td><td>${on
          ? `<span class="ag-tag ok">${esc(tr("启用", "enabled"))}</span>`
          : `<span class="ag-tag">${esc(tr("未启用", "disabled"))}</span>`}</td>` +
          `<td>${esc(m.transport || "?")}</td><td>${m.target ? `<code>${esc(m.target)}</code>` : `<span class="faint">${esc(tr("未填", "empty"))}</span>`}</td></tr>`;
      }).join("") + `</tbody></table></div>`;
  }

  // 7) 近 24h 调用画像：哪一环在失败
  html += `<div class="ag-sub">${esc(tr("近 24h 调用画像", "Call profile · last 24h"))}` +
    `<span class="r">${esc(tr("hermes calls.jsonl 尾部 + 外部网关 request_hourly（各自容错）", "tail of hermes calls.jsonl + gateway request_hourly (fault-isolated)"))}</span></div>`;
  if (!usage) {
    html += `<div class="empty ag-empty-note">${esc(tr("没有调用画像数据。", "No call profile data."))}</div>`;
  } else {
    const hmOk = usage.hermes_ok !== false;
    const rows = Array.isArray(usage.hermes) ? usage.hermes.filter((x) => x && typeof x === "object") : [];
    const gw = (usage.gateway && typeof usage.gateway === "object") ? usage.gateway : null;
    const gwOk = usage.gateway_ok === true && gw !== null;
    const tk = (usage.tokens && typeof usage.tokens === "object") ? usage.tokens : {};
    let uh = `<div class="ag-item">`;
    if (!hmOk) {
      uh += `<div class="empty">${esc(tr("调用账本读不到——这是故障，不是零调用", "Call ledger unreadable — a failure, not zero calls"))}</div>`;
    } else if (!rows.length) {
      uh += `<div class="empty">${esc(tr("近 24h 没有记录到调用（账本里确认为零条）", "No calls recorded in the last 24h (the ledger confirms zero rows)"))}</div>`;
    } else {
      uh += rows.map((a) => {
        const n = Number(a.n) || 0, fail = Number(a.fail) || 0;
        const rate = n ? Math.round(fail * 100 / n) : 0;
        const col = rate >= 50 ? "var(--bad)" : rate >= 25 ? "var(--warn)" : "var(--ok)";
        return `<div class="ag-urow"><span class="nm">${esc(String(a.agent || "?"))}</span>
          <span class="ag-ubar" title="${esc(tr(`失败率 ${rate}%`, `fail ${rate}%`))}"><i style="width:${rate}%;background:${col}"></i></span>
          <span class="faint">${esc(tr(`${n} 次 · 失败 ${fail}（${rate}%）`, `${n} calls · ${fail} failed (${rate}%)`))}</span></div>`;
      }).join("");
    }
    uh += `<div class="ag-kv" style="margin-top:10px"><div class="k">${esc(tr("hermes tokens", "hermes tokens"))}</div><div class="v">` +
      (usage.hermes_ok === false ? esc(tr("读不到", "n/a"))
        : `${esc(String(tk.in ?? "?"))} in / ${esc(String(tk.out ?? "?"))} out`) + `</div>` +
      `<div class="k">${esc(tr("外部网关", "External gateway"))}</div><div class="v">` +
      (gwOk
        ? esc(tr(`${gw.requests || 0} 请求 · 成功 ${gw.success || 0} · ${gw.tok_in || 0} in / ${gw.tok_out || 0} out`,
          `${gw.requests || 0} req · ${gw.success || 0} ok · ${gw.tok_in || 0} in / ${gw.tok_out || 0} out`))
        : `<span class="faint">${esc(tr("读不到（宿主未部署 free-llm-stack 或库不可读）", "n/a (free-llm-stack not deployed or db unreadable)"))}</span>`) + `</div></div>`;
    uh += `</div>`;
    html += uh;
  }

  body.innerHTML = html;
}
let AG_SEQ = 0;
async function loadAgents(probe) {
  const seq = ++AG_SEQ;
  const btn = $("#ag-probe");
  if (probe && btn) { btn.disabled = true; btn.dataset.label = btn.textContent; btn.textContent = tr("探测中…", "Probing…"); }
  try {
    const d = await api(probe ? "/api/console/agents?probe=1" : "/api/console/agents");
    if (seq !== AG_SEQ) return;   // 用户在等待期间又触发了读取：丢弃旧响应
    if (!d || !d.config || !d.summary || !d.sandbox || !Array.isArray(d.agents))
      throw new Error((d && (d.why || d.error)) || tr("响应缺少必需字段", "response is missing required fields"));
    renderAgents(d);
    if (probe) {
      const probed = d.agents.filter((a) => a && a.probe && typeof a.probe === "object");
      const okN = probed.filter((a) => a.probe.ok).length;
      toast(probed.length
        ? tr(`探测完成：${probed.length} 个 CLI，${okN} 个版本可读`, `Probed ${probed.length} CLIs; ${okN} reported a version`)
        : tr("没有可探测的 CLI 二进制（只探可用且带命令的 CLI）", "No CLI binaries to probe (only available CLIs with a command are probed)"), probed.length ? "ok" : "");
    }
  } catch (e) {
    if (seq !== AG_SEQ) return;
    const msg = tr("执行者读取失败；", "Agents unavailable; ") + (e.message || tr("未知错误", "unknown error"));
    const m = $("#ag-meta");
    if (m) m.textContent = msg;
    if (!state.agents)
      showLoadError(["ag-body"], tr("执行者读取失败；不是没有执行者。", "Agents unavailable; this does not mean there are no agents.") + " " + (e.message || ""));
  } finally {
    if (probe && btn) { btn.disabled = false; btn.textContent = btn.dataset.label || tr("探测版本", "Probe versions"); }
  }
}
$("#ag-refresh").onclick = () => { state.agentsAt = 0; loadAgents(!!state.agentsProbe); };
$("#ag-probe").onclick = () => {
  state.agentsProbe = true;
  state.agentsAt = 0;
  loadAgents(true);
};

// ── Swarm 面（第二十六批）：十五面只读投影渲染（第六十七批扩 handoff 面） ─────────────
// 数据 GET /api/console/swarm（apps/swarm_views.swarm_overview）。
// 纪律与数据层一致：null/缺失写「未知」不写 0；0 只在真数过为零时
// 出现；每面带 source。Orca 面 disabled/unavailable 明说原因。
const swUnk = () => `<span class="sw-unk">${esc(tr("未知", "unknown"))}</span>`;
const swNum = (v) => (v === null || v === undefined || v === "") ? swUnk() : esc(v);
const swPct = (v) => (v === null || v === undefined)
  ? `<span class="sw-unk">${esc(tr("无样本", "no samples"))}</span>`
  : esc((Number(v) * 100).toFixed(1) + "%");
const swWait = (v) => {
  if (v === null || v === undefined) return tr("等待时长未知", "wait unknown");
  const n = Number(v);
  if (n < 90) return tr(`已等 ${n} 秒`, `waiting ${n}s`);
  if (n < 5400) return tr(`已等 ${Math.round(n / 60)} 分钟`, `waiting ${Math.round(n / 60)}m`);
  return tr(`已等 ${(n / 3600).toFixed(1)} 小时`, `waiting ${(n / 3600).toFixed(1)}h`);
};
const swChips = (obj) => {
  const rows = Object.entries(obj || {});
  if (!rows.length) return "";
  return `<div class="sw-chips">${rows.map(([k, v]) =>
    `<span class="sw-chip">${esc(k)} <b>${swNum(v)}</b></span>`).join("")}</div>`;
};
const swNums = (pairs) => `<div class="sw-nums">${pairs.map(([label, v]) =>
  `<div class="n"><b>${v}</b><span>${esc(label)}</span></div>`).join("")}</div>`;
const swCard = (title, face, body) => `<div class="card sw-card"><h3>${esc(title)}</h3>`
  + `<div class="src">${esc((face && face.source) || "")}</div>${body}</div>`;
const swEmpty = (zh, en) => `<div class="empty">${esc(tr(zh, en))}</div>`;

function swGates(f) {
  // decision 面（第四十一批补 expired/轮转段数）：gate_counts 全状态
  // 计数、expired 墓碑行（过期解除阻塞明说不静默）、账本轮转段数
  // 共用 swLedgerRotation。缺失明说：子面缺失/账本读不到计数未知
  // 不写 0；真零（数过没有）照常渲染。计数只覆盖轮转保留段。
  if (!f) return swCard(tr("待裁决 gate", "Pending gates"), f,
    swEmpty("这一面没有数据（不是没有待裁决）。", "No data for this face (not zero pending)."));
  if (f.count === null || f.count === undefined) {
    return swCard(tr("待裁决 gate", "Pending gates"), f,
      `<div class="sw-row sw-bad">${esc(tr(
        "decision 账本读不到，待裁决/过期计数未知（不是没有 gate）：",
        "Decision ledger unreadable; pending/expired counts unknown (not zero gates): "))}${esc(f.error || "")}</div>`
      + swLedgerRotation(f));
  }
  const gc = (f.gate_counts && typeof f.gate_counts === "object")
    ? f.gate_counts : null;
  let body = swNums([[tr("待裁决", "pending"), swNum(f.count)],
    [tr("已逾期", "overdue"), swNum(f.overdue_count)],
    [tr("已过期", "expired"), swNum(f.expired_count)],
    [tr("gate 总数", "gates total"), swNum(f.gate_count)]])
    + (gc ? swChips(gc)
      : `<div class="note"><span class="sw-unk">${esc(tr(
          "全状态计数缺失，未知（不是各状态都为零）。",
          "Per-status counts missing; unknown (not zero in every status)."))}</span></div>`);
  body += (f.items || []).length ? f.items.map((g) => `<div class="sw-row">
    <b>${esc(g.kind || "?")}</b> ${esc(g.question || "")}
    <div class="m">${esc([g.topic, g.unit_id, g.decider].filter(Boolean).join(" · "))}
    · ${esc(swWait(g.wait_seconds))}${g.overdue ? ` · <span class="sw-bad">${esc(tr("已逾期", "overdue"))}</span>` : ""}
    ${(g.options || []).length ? " · " + esc(g.options.map((o) => o.label || o.id).join(" / ")) : ""}</div></div>`).join("")
    : swEmpty("没有待裁决 gate（数过为零）。", "No pending gates (counted zero).");
  if (f.expired_items === null || f.expired_items === undefined) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "expired 墓碑清单缺失，未知（不是没有过期 gate）。",
      "Expired tombstone list missing; unknown (not no expired gates)."))}</span></div>`;
  } else if (f.expired_items.length) {
    body += `<div class="sec-t" style="font-size:14px;margin:14px 0 6px">${esc(tr(
      "已过期 gate（轮转清理，阻塞已解除）", "Expired gates (rotation cleanup; blocking lifted)"))}</div>`
      + f.expired_items.map((g) => `<div class="sw-row">
    <b>${esc(g.kind || "?")}</b> ${esc(g.question || "")}
    <div class="m">${esc([g.topic, g.unit_id, g.asked_by].filter(Boolean).join(" · "))}
    · ${esc(tr("过期于", "expired at"))} ${esc(g.expired_at || tr("未知", "unknown"))}</div>
    ${g.expired_note ? `<div class="m">${esc(g.expired_note)}</div>` : ""}</div>`).join("")
      + (f.expired_truncated ? `<div class="note">${esc(tr(
          "expired 清单已封顶，只显示最近几条，计数为保留段内全量。",
          "Expired list capped to the most recent; the count covers all retained segments."))}</div>` : "");
  }
  body += swLedgerRotation(f);
  return swCard(tr("待裁决 gate", "Pending gates"), f, body);
}

function swToolApprovals(f) {
  if (!f) return swCard(tr("工具审批", "Tool approvals"), f,
    swEmpty("这一面没有数据（不是没有待审批）。", "No data for this face (not zero pending)."));
  if (f.count === null || f.count === undefined) {
    return swCard(tr("工具审批", "Tool approvals"), f,
      `<div class="sw-row sw-bad">${esc(tr(
        "decision 账本读不到，待审批计数未知（不是没有待审批）：",
        "Decision ledger unreadable; pending approvals unknown (not zero): "))}${esc(f.error || "")}</div>`);
  }
  let body = swNums([[tr("待审批", "pending"), swNum(f.count)],
    [tr("已逾期", "overdue"), swNum(f.overdue_count)]])
    + swChips(f.by_category) + swChips(f.by_tool);
  body += (f.items || []).length ? f.items.map((g) => `<div class="sw-row">
    <b>${esc(g.tool || "?")}</b> <span class="m">${esc(g.category || "")}</span>
    ${g.arguments_summary ? `<div>${esc(g.arguments_summary)}</div>` : ""}
    <div class="m">${esc([g.role, g.topic, g.unit_id, g.decider].filter(Boolean).join(" · "))}
    · ${esc(swWait(g.wait_seconds))}${g.overdue ? ` · <span class="sw-bad">${esc(tr("已逾期", "overdue"))}</span>` : ""}</div></div>`).join("")
    : swEmpty("没有待审批的工具调用（数过为零）。", "No pending tool approvals (counted zero).");
  return swCard(tr("工具审批", "Tool approvals"), f, body);
}

function swPanel(f) {
  if (!f) return swCard(tr("Checker 面板分歧", "Checker panel"), f,
    swEmpty("这一面没有数据。", "No data for this face."));
  let body = swNums([[tr("样本", "samples"), swNum(f.count)],
    [tr("平均分歧", "avg disagreement"), swPct(f.avg_disagreement)],
    [tr("峰值分歧", "max disagreement"), swPct(f.max_disagreement)],
    [tr("全票一致", "unanimous"), swNum(f.unanimous)],
    [tr("坏行", "bad rows"), swNum(f.bad_rows)]]);
  // 结果账本（第六十六批）：投票分布/平票/辩论轮次。ledger 缺失
  // （旧响应）写未知不写假 0；tie_rate null = meta 无可判样本。
  const led = f.ledger && typeof f.ledger === "object" ? f.ledger : null;
  if (!led) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "结果账本缺失，投票分布/平票/辩论轮次未知（不是零票）。",
      "Panel ledger missing; vote distribution/ties/debate rounds unknown (not zero votes)."))}</span></div>`;
  } else {
    body += swNums([[tr("平票", "ties"), swNum(led.tie_count)],
      [tr("平票率", "tie rate"), swPct(led.tie_rate)],
      [tr("平票未知", "tie unknown"), swNum(led.tie_unknown)],
      [tr("多轮辩论", "multi-round"), swNum(led.multi_round)],
      [tr("裁判", "judge"), swNum(led.judge_count)],
      [tr("原判条目", "vote entries"), swNum(led.vote_entries)]]);
    body += `<div class="m">${esc(tr("结论", "conclusions"))}</div>`
      + swChips(led.conclusions)
      + `<div class="m">${esc(tr("拓扑", "topologies"))}</div>`
      + swChips(led.topologies)
      + `<div class="m">${esc(tr("投票", "votes"))}</div>`
      + swChips(led.vote_words)
      + `<div class="m">${esc(tr("轮次", "rounds"))}</div>`
      + swChips(led.rounds);
    if (led.note) body += `<div class="note">${esc(led.note)}</div>`;
  }
  body += (f.recent || []).length ? f.recent.slice().reverse().map((r) => `<div class="sw-row">
    ${esc(tr("分歧", "disagreement"))} <b>${swPct(r.disagreement_rate)}</b>
    <span class="m">${esc([r.topology, r.conclusion, r.outcome,
      (r.rounds === null || r.rounds === undefined) ? ""
        : `${tr("轮次", "rounds")} ${r.rounds}`,
      r.tie === true ? tr("平票", "tie") : "",
      when(r.ts)].filter(Boolean).join(" · "))}</span></div>`).join("")
    : swEmpty("还没有面板样本（面板默认关；均值无样本不写 0）。",
              "No panel samples yet (panel is off by default; no fake 0 mean).");
  return swCard(tr("Checker 面板分歧", "Checker panel"), f, body);
}

function swDenialLedger(dl) {
  // 拒绝真账子面（第六十八批）：与上方复核 denied 并列不相加。
  // 缺失（旧响应）/关闭/无从定位/读不出来计数未知不写假 0；
  // 账本不存在 count 0 只表示账上没有（从未拒绝与账本从未
  // 启用分不开）。recent 只给方向/类型/分类元数据。
  const head = `<div class="m">${esc(tr(
    "拒绝真账（历史拒绝尝试，与复核数不相加）",
    "Denial ledger (historical attempts; not added to recheck)"))}</div>`;
  if (!dl || typeof dl !== "object") {
    return head + `<div class="note"><span class="sw-unk">${esc(tr(
      "拒绝真账缺失（旧响应），历史拒绝未知（不是没有被拒）。",
      "Denial ledger missing (older response); historical denials unknown (not none)."))}</span></div>`;
  }
  if (dl.disabled) {
    return head + `<div class="note"><span class="sw-unk">${esc(tr(
      "拒绝账本已关闭（AGENT_STACK_COMM_DENIAL_LEDGER=off），历史拒绝未知。",
      "Denial ledger disabled (AGENT_STACK_COMM_DENIAL_LEDGER=off); historical denials unknown."))}</span></div>`;
  }
  if (dl.unconfigured) {
    return head + `<div class="note"><span class="sw-unk">${esc(tr(
      "拒绝账本路径无从定位，历史拒绝未知（不是没有被拒）。",
      "Denial ledger path unconfigured; historical denials unknown (not none)."))}</span></div>`;
  }
  if (dl.count === null || dl.count === undefined) {
    return head + `<div class="sw-row sw-bad">${esc(tr(
      "拒绝账本读不到，历史拒绝未知（不是没有被拒）：",
      "Denial ledger unreadable; historical denials unknown (not none): "))}${esc(dl.error || "")}</div>`;
  }
  let out = head + swNums([[tr("真拒绝尝试", "denied attempts"), swNum(dl.count)],
    [tr("坏行", "bad rows"), swNum(dl.bad_rows)],
    [tr("保留段", "segments"), swNum(dl.segments)]]);
  if (dl.exists === false) {
    out += `<div class="note">${esc(tr(
      "拒绝账本不存在，账上为零（从未拒绝与账本从未启用分不开）。",
      "No denial ledger file; zero on the books (never denied vs never enabled is indistinguishable)."))}</div>`;
  }
  if (dl.truncated) {
    out += `<div class="note">${esc(tr(
      `拒绝账保留段共 ${dl.total_lines} 行超扫描窗口，计数为窗口口径。`,
      `${dl.total_lines} retained denial rows exceed the scan window; counts are window-only.`))}</div>`;
  }
  // 趋势/激增判定（第六十九批）：近 1 小时对前 6 小时基线
  // 均值逐分类；缺失（旧响应）/未知不写未激增，触发标红。
  const dt = dl.trend && typeof dl.trend === "object" ? dl.trend : null;
  if (!dt) {
    out += `<div class="note"><span class="sw-unk">${esc(tr(
      "拒绝趋势缺失（旧响应），激增未知（不是未激增）。",
      "Denial trend missing (older response); surge unknown (not none)."))}</span></div>`;
  } else if (dt.triggered) {
    const cats = dt.categories || {};
    out += (dt.triggered_categories || []).map((c) => {
      const v = cats[c] || {};
      return `<div class="sw-row sw-bad">${esc(tr("拒绝激增", "denial surge"))} <b>${esc(c)}</b> <span class="m">${esc(tr(
        `近 ${dt.window_minutes} 分钟 ${v.recent} 次 · 基线每小时 ${v.baseline_per_hour} · ${v.reason || ""} · 锚点 ${dt.anchor_at || ""}`,
        `${v.recent} in last ${dt.window_minutes}m · baseline/hr ${v.baseline_per_hour} · anchor ${dt.anchor_at || ""}`))}</span></div>`;
    }).join("");
  } else if (dt.status === "not_triggered" || dt.status === "no_data") {
    const cats = Object.entries(dt.categories || {});
    const top = cats.sort((a, b) => (b[1].recent || 0) - (a[1].recent || 0))[0];
    out += `<div class="note">${esc(tr(
      dt.status === "no_data" ? "拒绝趋势：账上无样本，未激增只表示账上没有。"
        : `拒绝趋势未激增（近窗最多 ${top ? top[0] + " " + top[1].recent : 0} 次，锚点 ${dt.anchor_at || ""}，阈值未实测标定）。`,
      dt.status === "no_data" ? "Denial trend: no samples on the books."
        : `Denial trend: no surge (top recent ${top ? top[0] + " " + top[1].recent : 0}, anchor ${dt.anchor_at || ""}).`))}</div>`;
  } else {
    out += `<div class="note"><span class="sw-unk">${esc(tr(
      `拒绝趋势未知（${dt.status || ""}${dt.baseline_complete === false ? "，基线覆盖不全" : ""}），不是未激增。`,
      `Denial trend unknown (${dt.status || ""}); not no-surge.`))}</span></div>`;
  }
  out += `<div class="m">${esc(tr("拒绝分类（真账）", "denial categories (ledger)"))}</div>`
    + swChips(dl.by_category)
    + `<div class="m">${esc(tr("拒绝方向（主体类）", "denial directions (subject kinds)"))}</div>`
    + swChips(dl.directions)
    + (dl.recent || []).slice().reverse().map((r) => `<div class="sw-row sw-bad">${esc(r.sender)} → ${esc(r.recipient)} <span class="m">${esc([r.type, r.category, when(r.at)].filter(Boolean).join(" · "))}</span></div>`).join("");
  return out;
}

function swHandoff(f) {
  // handoff/通信账本面（第六十七批，第六十八批拒绝真账）：
  // 方向分布 + 拒绝两数并列——denial_ledger.count 是拒绝
  // 真账尝试数（下限），denied 是存量消息按当前矩阵复核
  // 数，两数不相加；矩阵未启用 denied null 写未知、真账
  // 照常给。面缺失（旧响应）写未知不写假 0。正文不进投影。
  const title = tr("Handoff/通信账本", "Handoff / comm ledger");
  if (!f) return swCard(title, f,
    swEmpty("这一面没有数据（旧响应缺 handoff 面，不是没有消息）。",
            "No data for this face (older response; not zero messages)."));
  const comm = f.comm && typeof f.comm === "object" ? f.comm : null;
  const hand = f.handoff && typeof f.handoff === "object" ? f.handoff : null;
  let body = "";
  if (!comm) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "通信账缺失，消息方向/拒绝复核未知（不是零条消息）。",
      "Comm ledger missing; directions/denial recheck unknown (not zero messages)."))}</span></div>`;
  } else if (comm.count === null || comm.count === undefined) {
    body += `<div class="sw-row sw-bad">${esc(tr(
      "通信队列读不到，消息计数未知（不是没有消息）：",
      "Message queue unreadable; counts unknown (not zero messages): "))}${esc(comm.error || "")}</div>`;
  } else {
    body += swNums([[tr("存量消息", "queued"), swNum(comm.count)],
      [tr("未读", "unread"), swNum(comm.unread)],
      [tr("触发类", "triggering"), swNum(comm.triggering)],
      [tr("群发", "group"), swNum(comm.group_recipients)],
      [tr("完成类群发违规", "completion-group violations"),
        swNum(comm.completion_group_violations)],
      [tr("坏文件", "bad files"), swNum(comm.bad_files)],
      [tr("复核会被拒", "would be denied"), swNum(comm.denied)]]);
    if (comm.exists === false) {
      body += `<div class="note">${esc(tr(
        "队列根不存在（从未用过队列），计数为真零。",
        "Queue root does not exist (queue never used); counts are true zero."))}</div>`;
    }
    if (comm.truncated) {
      body += `<div class="note">${esc(tr(
        `队列文件 ${comm.candidate_count} 个超扫描上限，只汇总最近 ${comm.scanned_count} 个（窗口口径）。`,
        `${comm.candidate_count} queue files exceed the scan cap; only the latest ${comm.scanned_count} are summarized (window).`))}</div>`;
    }
    body += `<div class="m">${esc(tr("方向（主体类）", "directions (subject kinds)"))}</div>`
      + swChips(comm.directions)
      + `<div class="m">${esc(tr("类型", "types"))}</div>` + swChips(comm.types)
      + `<div class="m">${esc(tr("状态", "states"))}</div>` + swChips(comm.states);
    if ((comm.pairs || []).length) {
      body += `<div class="m">${esc(tr("发送 → 收件（封顶）", "sender -> recipient (capped)"))}</div>`
        + comm.pairs.map((p) => `<div class="sw-row">${esc(p.name)} <b>${swNum(p.count)}</b></div>`).join("")
        + (comm.pairs_truncated ? `<div class="note">${esc(tr(
            `方向对已封顶，其余合计 ${comm.pairs_other} 条。`,
            `Direction pairs capped; ${comm.pairs_other} more in other.`))}</div>` : "");
    }
    if (comm.policy_error) {
      body += `<div class="sw-row sw-bad">${esc(comm.policy_error)}</div>`;
    } else if (comm.policy_enabled === false) {
      body += `<div class="note"><span class="sw-unk">${esc(tr(
        "通信矩阵未启用，拒绝复核未知（不是没有被拒；真拒绝数看下方拒绝真账）。",
        "Comm policy off; denial recheck unknown (not no denials; see the denial ledger below)."))}</span></div>`;
    } else if (comm.denied_reasons) {
      body += `<div class="m">${esc(tr("拒绝原因（按当前矩阵复核）", "denial reasons (rechecked vs current policy)"))}</div>`
        + swChips(comm.denied_reasons)
        + (comm.denied_recent || []).map((r) => `<div class="sw-row sw-bad">${esc(r.sender)} → ${esc(r.recipient)} <span class="m">${esc(r.type)} · ${esc(r.category)}</span></div>`).join("");
    }
    body += (comm.recent || []).length ? comm.recent.map((r) => `<div class="sw-row">
      ${esc(r.sender)} → ${esc(r.recipient)}
      <span class="m">${esc([r.type, r.state, r.read ? tr("已读", "read") : tr("未读", "unread"), when(r.timestamp)].filter(Boolean).join(" · "))}</span></div>`).join("")
      : swEmpty("队列里没有存量消息（数过为零）。",
                "No queued messages (counted zero).");
  }
  body += swDenialLedger(comm ? comm.denial_ledger : null);
  if (!hand) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "handoff 账缺失，payload 分布未知（不是没有交接）。",
      "Handoff ledger missing; payload distribution unknown (not no handoffs)."))}</span></div>`;
  } else {
    body += swNums([[tr("带 payload", "with payload"), swNum(hand.with_payload)],
      [tr("校验不过", "invalid"), swNum(hand.invalid)],
      [tr("无 payload", "no payload"), swNum(hand.no_payload)],
      [tr("坏 payload", "bad payload"), swNum(hand.bad_payload)],
      [tr("双 ID 信号", "dual-ID signals"), swNum(hand.dual_id_signals)],
      [tr("重复幂等键", "duplicate keys"), swNum(hand.duplicate_idempotency_keys)],
      [tr("坏 unit", "corrupt units"), swNum(hand.corrupt_units)]]);
    if (hand.truncated) {
      body += `<div class="note">${esc(tr(
        `unit 扫描已封顶（已扫 ${hand.units_scanned} 个），计数为窗口口径。`,
        `Unit scan capped (${hand.units_scanned} scanned); counts are window-only.`))}</div>`;
    }
    body += `<div class="m">${esc(tr("outcome 分布", "outcomes"))}</div>`
      + swChips(hand.outcomes)
      + `<div class="m">${esc(tr("校验错误原因", "validation error reasons"))}</div>`
      + swChips(hand.error_reasons);
    if ((hand.pairs || []).length) {
      body += `<div class="m">${esc(tr("交接方向（封顶）", "handoff directions (capped)"))}</div>`
        + hand.pairs.map((p) => `<div class="sw-row">${esc(p.name)} <b>${swNum(p.count)}</b></div>`).join("")
        + (hand.pairs_truncated ? `<div class="note">${esc(tr(
            `方向对已封顶，其余合计 ${hand.pairs_other} 条。`,
            `Direction pairs capped; ${hand.pairs_other} more in other.`))}</div>` : "");
    }
    body += (hand.recent || []).map((r) => `<div class="sw-row">
      ${esc(r.from_unit || "?")} → ${esc(r.to_unit || "?")}
      <span class="m">${esc([r.topic, r.unit_id, r.outcome,
        r.valid ? "" : tr("校验不过", "invalid")].filter(Boolean).join(" · "))}</span></div>`).join("");
  }
  if (f.note) body += `<div class="note">${esc(f.note)}</div>`;
  return swCard(title, f, body);
}

function swTriggerSwitch(label, sw) {
  // 事件开关面：开启集 + 默认关未开启明示（默认关不靠缺席猜）；
  // null = 该面不适用此源，不渲染（不冒充默认）。
  if (!sw) return "";
  const off = (sw.default_off || []).filter((ev) => (sw.disabled || []).includes(ev));
  const extra = (sw.default_off || []).filter((ev) => (sw.enabled || []).includes(ev));
  let s = ` · ${esc(label)} ${esc((sw.enabled || []).join("/"))}`;
  if (off.length) s += ` · ${esc(tr("默认关未开启", "default-off, not enabled"))} ${esc(off.join("/"))}`;
  if (extra.length) s += ` · ${esc(tr("已开启默认关类型", "default-off enabled"))} ${esc(extra.join("/"))}`;
  const shut = (sw.disabled || []).filter((ev) => !(sw.default_off || []).includes(ev));
  if (shut.length) s += ` · ${esc(tr("已关", "disabled"))} ${esc(shut.join("/"))}`;
  return s;
}

function swLedgerRotation(face) {
  // 账本轮转段数/配置（第三十八批，数据 face.segments/archive_segments/
  // rotation，trigger 受理账本与 A2A push 账本共用 ledger_rotation）。
  // 缺失明说：rotation 与段数都缺 = 轮转信息未知，不写 0 段/没轮转；
  // 段数 null 写未知（关闭/无从定位）；阈值 0 = 该维不触发、保留 0 段
  // = 不留归档，均明说不靠猜；配置错误原文转义展示（本轮不轮转）。
  const rot = face && typeof face.rotation === "object" ? face.rotation : null;
  const segs = face ? (face.segments ?? (rot ? rot.segments : null)) : null;
  const arch = face ? (face.archive_segments
    ?? (rot ? rot.archive_segments : null)) : null;
  if (!rot && (segs === null || segs === undefined)
      && (arch === null || arch === undefined)) {
    return `<div class="note"><span class="sw-unk">${esc(tr(
      "轮转信息缺失，段数与轮转配置未知（不是没有轮转、也不是 0 段）。",
      "Rotation info missing; segment counts and rotation config unknown (not no rotation, not 0 segments)."))}</span></div>`;
  }
  const thresh = (v, unitZh, unitEn) => (v === null || v === undefined)
    ? tr("未知", "unknown")
    : Number(v) === 0 ? tr("0（该维不触发）", "0 (dimension off)")
    : `${v} ${tr(unitZh, unitEn)}`;
  const keep = !rot || rot.keep_segments === null
      || rot.keep_segments === undefined ? tr("未知", "unknown")
    : Number(rot.keep_segments) === 0
      ? tr("0 段（不留归档）", "0 (no archives kept)")
      : `${rot.keep_segments} ${tr("段", "segments")}`;
  const state = !rot ? tr("配置未知", "config unknown")
    : rot.error ? tr("配置错误（本轮不轮转）", "config error (no rotation)")
    : rot.enabled === true ? tr("开", "on")
    : rot.enabled === false ? tr("关（只追加）", "off (append only)")
    : tr("开关未知", "switch unknown");
  let out = `<div class="sw-row"><span class="m">${esc(tr("账本轮转", "Ledger rotation"))}`
    + ` ${esc(state)} · ${esc(tr("段数", "segments"))} ${swNum(segs)}`
    + `（${esc(tr("归档", "archive"))} ${swNum(arch)}）`
    + (rot ? ` · ${esc(tr("阈值", "threshold"))} ≥${esc(thresh(rot.max_lines, "行", "lines"))}`
      + ` / ≥${esc(thresh(rot.max_bytes, "字节", "bytes"))}`
      + ` · ${esc(tr("保留", "keep"))} ${esc(keep)}` : "")
    + `</span></div>`;
  if (rot && rot.error) out += `<div class="sw-row sw-bad">${esc(tr(
    "轮转配置错误：", "Rotation config error: "))}${esc(rot.error)}</div>`;
  if (segs !== null && segs !== undefined) out += `<div class="note">${esc(tr(
    "计数覆盖轮转保留段，被清理的旧段不覆盖。",
    "Counts cover retained rotation segments; cleaned-up segments are not covered."))}</div>`;
  return out;
}

function swTriggerLedger(led) {
  // 受理账本子面（第三十六批，数据 triggers.ledger）：三态计数/逐源/
  // 最近行。纪律同数据层：关闭/读不到/子面缺失计数未知不写 0；0 只在
  // 账本真数过为零（不存在=从未 dispatch、存在但空）时出现；计数是
  // dispatch 尝试数不是去重事件数，窗口截断/逐源封顶明说。
  const head = `<div class="sec-t" style="font-size:14px;margin:14px 0 6px">${esc(tr("受理账本（dispatch 流水）", "Dispatch ledger"))}</div>`;
  if (!led) return head + swEmpty(
    "受理账本这一子面没有数据，计数未知（不是没有 dispatch）。",
    "No ledger sub-face data; counts unknown (not zero dispatches).");
  if (led.disabled) return head + `<div class="sw-row"><span class="sw-unk">${esc(tr(
    "受理账本已关闭（AGENT_STACK_TRIGGER_LEDGER=off），未落账——计数未知，不写 0。",
    "Dispatch ledger is off (AGENT_STACK_TRIGGER_LEDGER=off); counts unknown, not 0."))}</span></div>`
    + swLedgerRotation(led);
  if (led.count === null || led.count === undefined) {
    return head + `<div class="sw-row sw-bad">${esc(tr(
      "受理账本读不到，计数未知（不是没有 dispatch）：",
      "Dispatch ledger unreadable; counts unknown (not zero dispatches): "))}${esc(led.error || "")}</div>`
      + swLedgerRotation(led);
  }
  const outcomeLabel = (o) => o === "accepted" ? tr("受理", "accepted")
    : o === "filtered" ? tr("过滤", "filtered")
    : o === "rejected" ? tr("拒绝", "rejected")
    : o === "unknown_trigger" ? tr("未知触发源", "unknown trigger")
    : o === "config_error" ? tr("配置坏", "config error")
    : o === "challenge" ? tr("challenge 应答", "challenge") : (o || "?");
  const isEntry = (o) => o === "unknown_trigger" || o === "config_error"
    || o === "challenge";
  const byOutcome = led.by_outcome || {};
  let body = head + swNums([[tr("账本行", "rows"), swNum(led.count)],
    [tr("dispatch 尝试", "dispatch attempts"), swNum(led.dispatch_count)],
    [tr("受理", "accepted"), swNum(byOutcome.accepted)],
    [tr("过滤", "filtered"), swNum(byOutcome.filtered)],
    [tr("拒绝", "rejected"), swNum(byOutcome.rejected)],
    [tr("入口层", "gateway entry"), swNum(led.entry_count)],
    [tr("坏行", "bad rows"), swNum(led.bad_rows)]])
    + swChips(led.by_reason_code);
  if (led.entry_count > 0) {
    const entryChips = Object.entries(led.by_entry_outcome || {})
      .filter(([, v]) => v > 0)
      .map(([k, v]) => `<span class="sw-chip">${esc(outcomeLabel(k))} <b>${swNum(v)}</b></span>`)
      .join("");
    if (entryChips) body += `<div class="sw-chips">${entryChips}</div>`;
  }
  body += `<div class="note">${esc(tr(
    "dispatch 计数是尝试数（平台重试是新行），不是去重事件数；入口层是未知源/配置坏/challenge，未进 dispatch；账本只存脱敏摘要不存正文。",
    "Dispatch counts are attempts (platform retries are new rows), not deduplicated events; entry rows never reached dispatch; the ledger stores redacted summaries only."))}</div>`;
  body += swLedgerRotation(led);
  if (led.truncated) body += `<div class="note">${esc(tr(
    `账本较长，只统计尾部窗口（窗口外还有行，账本共 ${led.total_lines} 行）。`,
    `Ledger is long; counts cover the tail window only (${led.total_lines} lines total).`))}</div>`;
  if (led.by_trigger_truncated) body += `<div class="note">${esc(tr(
    "逐源分组已封顶展示，总尝试数是窗口内全数。",
    "Per-trigger grouping is capped; total attempts is the full window count."))}</div>`;
  const perTrigger = Object.values(led.by_trigger || {});
  body += perTrigger.map((t) => `<div class="sw-row">
    <b>${esc(t.trigger || "?")}</b> <span class="m">${esc(tr("尝试", "attempts"))} ${swNum(t.total)}
    · ${esc(tr("受理", "accepted"))} ${swNum(t.accepted)} · ${esc(tr("过滤", "filtered"))} ${swNum(t.filtered)}
    · ${esc(tr("拒绝", "rejected"))} ${swNum(t.rejected)}
    ${(t.unknown_trigger || 0) + (t.config_error || 0) + (t.challenge || 0) > 0
      ? " · " + esc(tr("入口层", "entry")) + " "
        + swNum((t.unknown_trigger || 0) + (t.config_error || 0) + (t.challenge || 0)) : ""}
    ${t.latest_outcome ? " · " + esc(tr("最近", "latest")) + " " + esc(outcomeLabel(t.latest_outcome))
      + (t.latest_reason_code ? "/" + esc(t.latest_reason_code) : "")
      + (t.latest_at ? " · " + esc(when(t.latest_at)) : "") : ""}</span></div>`).join("");
  body += (led.recent || []).length ? led.recent.slice().reverse().map((r) => `<div class="sw-row">
    <b${r.outcome === "rejected" ? ` class="sw-bad"` : ""}>${esc(outcomeLabel(r.outcome))}</b>
    ${esc(r.trigger || "")} <span class="m">${esc([r.kind, r.scheme, r.event, r.reason_code, when(r.at)].filter(Boolean).join(" · "))}
    · ${r.request_id ? esc(r.request_id)
      : isEntry(r.outcome) ? esc(tr("入口层（未进 dispatch）", "entry (no dispatch)"))
      : esc(tr("无幂等键", "no idempotency key"))}
    ${r.created === true ? " · " + esc(tr("新建 topic", "new topic"))
      : r.created === false ? " · " + esc(tr("幂等落回（未重复建）", "idempotent replay (not recreated)")) : ""}
    ${r.topic_ref ? " · topic#" + esc(r.topic_ref) : ""}</span>
    ${r.reason ? `<div class="m">${esc(r.reason)}</div>` : ""}</div>`).join("")
    : swEmpty(led.exists === false
        ? "账本文件还不存在——从未 dispatch（数过为零）。"
        : "账本里还没有 dispatch 记录（数过为零）。",
      led.exists === false
        ? "Ledger file does not exist yet — never dispatched (counted zero)."
        : "No dispatch rows in the ledger yet (counted zero).");
  return body;
}

function swTriggers(f) {
  if (!f) return swCard(tr("触发源", "Triggers"), f,
    swEmpty("这一面没有数据。", "No data for this face."));
  let body = "";
  if (f.error) body += `<div class="sw-row sw-bad">${esc(tr("触发源配置读不到，清单未知：", "Trigger config unreadable; list unknown: "))}${esc(f.error)}</div>`;
  else if (Array.isArray(f.sources)) {
    body += f.sources.length ? f.sources.map((t) => `<div class="sw-row">
      <b>${esc(t.name)}</b> <span class="m">${esc(t.kind)} · ${esc(t.enabled
        ? tr("启用", "enabled") : tr("停用", "disabled"))}${t.cron ? " · cron " + esc(t.cron) : ""}
      ${t.interval_minutes ? " · " + esc(t.interval_minutes) + tr(" 分钟", "m") : ""}
      ${t.signature_scheme_label ? " · " + esc(t.signature_scheme_label) : ""}
      ${swTriggerSwitch("slack", t.slack_events)}${swTriggerSwitch("linear", t.linear_events)}${swTriggerSwitch("github", t.github_events)}
      ${t.slack_slash_enabled === true ? " · slash " + esc((t.slack_slash_commands || []).join(" "))
        : t.slack_slash_enabled === false ? " · " + esc(tr("slash 未开启（默认关）", "slash not enabled (default off)")) : ""}
      · ${esc(tr("上次时隙", "last slot"))} ${t.last_run_slot ? esc(t.last_run_slot)
        : `<span class="sw-unk">${esc(tr("从未", "never"))}</span>`}</span></div>`).join("")
      : swEmpty("没有配置触发源（数过为零）。", "No triggers configured (counted zero).");
  } else body += swEmpty("触发源清单未知。", "Trigger list unknown.");
  body += swNums([[tr("累计派发主题", "dispatched topics"), swNum(f.dispatched_total)]]);
  body += (f.recent_dispatched || []).slice().reverse().map((d) => `<div class="sw-row">
    ${esc(d.trigger)} → <b>${esc(d.topic)}</b>
    <div class="m">${esc([d.phase, when(d.created_at)].filter(Boolean).join(" · "))} ${esc(d.goal || "")}</div></div>`).join("");
  body += swTriggerLedger(f.ledger);
  return swCard(tr("触发源", "Triggers"), f, body);
}

function swA2a(f) {
  if (!f) return swCard(tr("A2A 远端委派", "A2A delegations"), f,
    swEmpty("这一面没有数据。", "No data for this face."));
  let body = swNums([[tr("发起", "started"), swNum(f.started)],
    [tr("完成", "completed"), swNum(f.completed)],
    [tr("失败", "failed"), swNum(f.failed)],
    [tr("配置错误", "config errors"), swNum(f.config_error)],
    [tr("成功率", "success rate"), swPct(f.success_rate)],
    [tr("在飞或丢失", "in flight or lost"), swNum(f.in_flight_or_lost)]]);
  body += Object.entries(f.by_delegate || {}).map(([name, d]) =>
    `<div class="sw-row"><b>${esc(name)}</b> <span class="m">${esc(tr("发起", "started"))} ${swNum(d.started)} · ${esc(tr("完成", "completed"))} ${swNum(d.completed)} · ${esc(tr("失败", "failed"))} ${swNum(d.failed)}</span></div>`).join("");
  body += (f.recent || []).length ? f.recent.slice().reverse().map((r) => `<div class="sw-row">
    <b>${esc(r.phase)}</b> ${esc(r.delegate || "")} <span class="m">${esc([r.skill, r.state, r.error_kind, when(r.ts)].filter(Boolean).join(" · "))}</span>
    ${r.why ? `<div class="m">${esc(r.why)}</div>` : ""}</div>`).join("")
    : swEmpty("还没有委派记录（数过为零；成功率无终态样本）。",
              "No delegations yet (counted zero; no terminal sample for success rate).");
  return swCard(tr("A2A 远端委派", "A2A delegations"), f, body);
}

function swA2aPush(f) {
  if (!f) return swCard(tr("A2A push 回调", "A2A push callbacks"), f,
    swEmpty("这一面没有数据。", "No data for this face."));
  if (f.count === null || f.count === undefined) {
    return swCard(tr("A2A push 回调", "A2A push callbacks"), f,
      `<div class="sw-row sw-bad">${esc(tr("回调账本读不到，计数未知（不是没有回调）：", "Push ledger unreadable; counts unknown (not zero callbacks): "))}${esc(f.error || "")}</div>`
      + swLedgerRotation(f));
  }
  let body = swNums([[tr("回调事件", "events"), swNum(f.count)],
    [tr("task 数", "tasks"), swNum(f.task_count)],
    [tr("终态 task", "terminal tasks"), swNum(f.terminal_tasks)],
    [tr("终态事件", "terminal events"), swNum(f.terminal_total)],
    [tr("坏行", "bad rows"), swNum(f.bad_rows)]])
    + swChips(f.by_kind) + swChips(f.by_state) + swChips(f.terminal_counts);
  body += swLedgerRotation(f);
  if (f.truncated) body += `<div class="note">${esc(tr("账本较长，只统计尾部窗口；窗口外还有事件。", "Ledger is long; counts cover the tail window only."))}</div>`;
  if (f.by_task_truncated) body += `<div class="note">${esc(tr("task 分组已封顶展示，task 数是窗口内全数。", "Task grouping is capped; task count is the full window count."))}</div>`;
  body += (f.recent || []).length ? f.recent.slice().reverse().map((r) => `<div class="sw-row">
    <b>${esc(r.kind || "?")}</b> ${esc(r.task_id || "")}
    <span class="m">${esc([r.state, r.final ? tr("终态", "final") : "", when(r.received_at)].filter(Boolean).join(" · "))}</span>
    ${r.text_preview ? `<div class="m">${esc(r.text_preview)}</div>` : ""}</div>`).join("")
    : swEmpty("还没有收到 push 回调（账本数过为零）。", "No push callbacks received yet (counted zero).");
  return swCard(tr("A2A push 回调", "A2A push callbacks"), f, body);
}

function swGuardrails(f) {
  if (!f) return swCard(tr("Guardrail 命中", "Guardrail hits"), f,
    swEmpty("这一面没有数据。", "No data for this face."));
  let body = swNums([[tr("扫描转录", "scanned entries"), swNum(f.scanned_entries)],
    [tr("输入预筛", "input prescreen"), swNum(f.input_prescreen)],
    [tr("输出熔断", "output tripwire"), swNum(f.output_tripwire)],
    [tr("回放预筛", "replay prescreen"), swNum(f.replay_prescreen)],
    [tr("事件/条目", "events per entry"), swNum(f.hit_rate)],
    [tr("坏行", "bad rows"), swNum(f.bad_rows)]])
    + swChips(f.by_reason) + swChips(f.by_role);
  // 账本汇总（第六十七批）：tripwire 分布/误报标记口径。ledger
  // 缺失（旧响应）写未知不写假 0；误报只认显式裁决标记，无裁决
  // 样本误报率未知不写 0%；input/output 检查分母未知明说。
  const led = f.ledger;
  if (!led || typeof led !== "object") {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "guardrail 账本汇总缺失（旧响应），分布与误报口径未知，不是没有命中。",
      "Guardrail ledger missing (old response); distribution and false-positive state unknown, not zero hits."))}</span></div>`;
  } else {
    const adj = led.adjudication || {};
    const replay = led.replay || {};
    body += swNums([
      [tr("命中条目", "entries with hits"), swNum(led.entries_with_hits)],
      [tr("条目命中率", "entry hit rate"), swPct(led.entry_hit_rate)],
      [tr("命中事件", "hit events"), swNum(led.hit_events)],
      [tr("已裁决", "adjudicated"), swNum(adj.adjudicated_events)],
      [tr("标记误报", "marked false positives"),
       swNum(adj.marked_false_positive_events)],
      [tr("未裁决", "unadjudicated"), swNum(adj.unadjudicated_events)],
      [tr("账本裁决行", "adjudication ledger rows"),
       swNum(adj.ledger_rows)],
      [tr("账本未应用", "ledger unapplied"),
       swNum(adj.ledger_unapplied_targets)],
      [tr("误报率（已裁决内）", "false-positive rate (adjudicated)"),
       swPct(adj.false_positive_rate)],
      [tr("回放已查", "replay checked"), swNum(replay.checked_entries)],
      [tr("回放干净", "replay clean"), swNum(replay.clean_entries)],
      [tr("回放故障", "replay errors"), swNum(replay.error_entries)],
    ]);
    body += `<div class="note">${esc(tr("类别分布（按理由数）", "categories (by reason)"))}</div>`
      + swChips(led.by_category)
      + `<div class="note">${esc(tr("护栏分布（按理由数）", "guardrails (by reason)"))}</div>`
      + swChips(led.by_guardrail)
      + `<div class="note">${esc(tr("同条组合", "same-entry combinations"))}</div>`
      + swChips(led.combinations)
      + `<div class="note">${esc(tr("回放 markers 分布", "replay markers"))}</div>`
      + swChips(replay.markers_distribution);
    if (led.by_guardrail_truncated || led.by_reason_truncated)
      body += `<div class="note">${esc(tr(
        "分布已封顶展示，other 是封顶外全数。",
        "Distributions capped; other is the full remainder."))}</div>`;
    if (led.window && led.window.truncated)
      body += `<div class="note">${esc(tr(
        "转录窗口截断：只统计每 key 尾部条目，窗口外命中未覆盖。",
        "Transcript window truncated: tail entries per key only; older hits not covered."))}</div>`;
    body += `<div class="note">${esc(tr(
      "误报只认显式裁决（meta 标记或旁路裁决账本，最新行覆盖、指纹不符不应用计未应用）；未标记命中不推断误报或真阳性。input/output 只在命中时落账，检查分母未知。",
      "False positives count explicit adjudications only (meta marks or the sidecar adjudication ledger; latest row wins, fingerprint mismatches stay unapplied); unmarked hits are not inferred either way. Input/output checks are recorded only on hits, so their checked denominator is unknown."))}</div>`;
    if (adj.adjudicated_events === 0)
      body += `<div class="note"><span class="sw-unk">${esc(tr(
        "尚无裁决标记：误报率未知，不是 0%。",
        "No adjudication marks yet: false-positive rate unknown, not 0%."))}</span></div>`;
  }
  body += (f.recent || []).length ? f.recent.slice().reverse().map((r) => `<div class="sw-row">
    <b>${esc(r.kind)}</b> <span class="m">${esc([r.topic, r.role, r.driver, when(r.at),
      r.adjudication ? tr("裁决", "adjudication") + " " + r.adjudication : ""].filter(Boolean).join(" · "))}</span>
    <div class="m">${esc((r.reasons || []).join("；"))}</div></div>`).join("")
    : swEmpty("扫描范围内没有命中（命中率分母见上；无分母时不写 0%）。",
              "No hits in scanned range (see denominator; no fake 0% without one).");
  return swCard(tr("Guardrail 命中", "Guardrail hits"), f, body);
}

function swOrca(f) {
  const title = tr("Orca 编排查询", "Orca orchestration");
  if (!f) return swCard(title, f, swEmpty("这一面没有数据。", "No data for this face."));
  if (f.status === "disabled") {
    return swCard(title, f, `<div class="sw-row"><span class="sw-unk">${esc(tr(
      "查询开关未开，未调 Orca CLI——task 数未知，不写 0。", "Query switch is off; Orca CLI was not called — task count unknown, not 0."))}</span>
      <div class="m">${esc(f.why || "")}</div></div>`);
  }
  if (f.status !== "ok" || f.count === null || f.count === undefined) {
    return swCard(title, f, `<div class="sw-row sw-bad">${esc(tr(
      "Orca 查不到（没装/没运行/形状坏），计数未知，不是没有任务：", "Orca unavailable; counts unknown, not zero tasks: "))}${esc(f.error || f.why || "")}</div>`);
  }
  let body = swNums([[tr("task 数", "tasks"), swNum(f.count)]]) + swChips(f.by_status);
  if (f.tasks_truncated) body += `<div class="note">${esc(tr("task 清单已封顶展示，总数是全数。", "Task list capped; total is the full count."))}</div>`;
  body += (f.tasks || []).length ? f.tasks.map((t) => `<div class="sw-row">
    <b>${esc(t.status)}</b> ${esc(t.title || t.task_id)}
    <div class="m">${esc([t.task_id, t.run_id].filter(Boolean).join(" · "))}${(t.depends_on || []).length
      ? " · " + esc(tr("依赖", "depends on")) + " " + esc(t.depends_on.join(", ")) : ""}</div></div>`).join("")
    : swEmpty("Orca 里没有 task（真查过为零）。", "No tasks in Orca (really queried, zero).");
  const w = f.workers || {};
  body += `<div class="sec-t" style="font-size:14px;margin:14px 0 6px">${esc(tr("Worker 摘要（派生面）", "Workers (derived)"))}</div>`
    + swNums([[tr("已派发 task", "dispatched"), swNum(w.dispatched_tasks)],
      [tr("已探测", "probed"), swNum(w.probed)],
      [tr("有 dispatch", "with dispatch"), swNum(w.with_dispatch)],
      [tr("读不到", "unreadable"), swNum(w.errors)]])
    + swChips(w.by_status) + swChips(w.by_agent);
  if (w.truncated) body += `<div class="note">${esc(tr("worker 探测已封顶，计数只数读到的。", "Worker probing capped; counts cover probed rows only."))}</div>`;
  body += (w.items || []).map((i) => i.error
    ? `<div class="sw-row"><b>${esc(i.task_id)}</b> <span class="sw-bad">${esc(tr("dispatch 读不到：", "dispatch unreadable: "))}${esc(i.error)}</span></div>`
    : `<div class="sw-row"><b>${esc(i.status || "?")}</b> ${esc(i.agent || "")}
       <span class="m">${esc([i.task_id, i.dispatch_id, i.terminal, i.stop_reason].filter(Boolean).join(" · "))}</span></div>`).join("");
  return swCard(title, f, body);
}

function swTopologyCheck(check) {
  // 拓扑结构校验（第六十六批，数据 check_topology）：环/孤儿/
  // 重复边/多父/缺引用/父子不一致逐类明说。缺失明说：check
  // 子键缺失（旧响应）写未知不冒充校验通过；ok 是数过为零；
  // 明细封顶展示、counts 是全数、truncated 明说。
  if (!check || typeof check !== "object") return `<div class="note"><span class="sw-unk">${esc(tr(
    "拓扑校验未知（响应无 check 子面，不是校验通过）。",
    "Topology check unknown (no check field; not a pass)."))}</span></div>`;
  if (check.ok) return `<div class="note">${esc(tr(
    "拓扑校验通过：无环/孤儿/重复边/缺引用（数过为零）。",
    "Topology check passed: no cycles/orphans/duplicate edges/missing refs (counted zero)."))}</div>`;
  const labels = {
    empty_units: ["空 unit 集合", "empty unit set"],
    duplicate_units: ["unit_id 重复", "duplicate unit ids"],
    invalid_ids: ["id 含语法字符", "invalid ids"],
    bad_shapes: ["引用字段形状坏", "bad reference shapes"],
    duplicate_child_edges: ["children 重复边", "duplicate child edges"],
    duplicate_dependency_edges: ["depends_on 重复边", "duplicate dependency edges"],
    multi_parent: ["多父引用", "multiple parents"],
    missing_children: ["children 缺引用", "missing child refs"],
    missing_dependencies: ["depends_on 缺引用", "missing dependency refs"],
    missing_parent: ["parent_id 缺引用", "missing parent refs"],
    parent_child_mismatch: ["父子不一致", "parent/child mismatch"],
    self_dependencies: ["自依赖", "self dependencies"],
    dependency_cycles: ["依赖环", "dependency cycles"],
    tree_cycles: ["父子环", "tree cycles"],
    missing_root: ["指定根缺失", "missing root"],
    multiple_roots: ["多根", "multiple roots"],
    no_root: ["无根", "no root"],
    orphans: ["孤儿（根不可达）", "orphans (unreachable from root)"],
  };
  const counts = check.counts || {};
  let body = `<div class="sec-t" style="font-size:14px;margin:14px 0 6px">${esc(tr(
    "拓扑校验问题", "Topology check issues"))}</div>`
    + Object.entries(counts).map(([kind, n]) => {
      const label = labels[kind] ? tr(labels[kind][0], labels[kind][1]) : kind;
      return `<span class="sw-chip"><span class="sw-bad">${esc(label)}</span> <b>${swNum(n)}</b></span>`;
    }).join(" ");
  const issues = check.issues || [];
  body += issues.slice(0, 20).map((i) => `<div class="sw-row"><span class="sw-bad">${esc(
    labels[i.kind] ? tr(labels[i.kind][0], labels[i.kind][1]) : (i.kind || "?"))}</span> ${esc(i.detail || "")}</div>`).join("");
  if (issues.length > 20 || check.truncated) body += `<div class="note">${esc(tr(
    "校验明细已封顶展示，counts 是全数。",
    "Issue details capped; counts are complete."))}</div>`;
  if (check.unreachable === null || check.unreachable === undefined) body += `<div class="note"><span class="sw-unk">${esc(tr(
    "根口径不成立，可达/孤儿集未知（不冒充全可达）。",
    "Root is ambiguous; reachability/orphans unknown (not all-reachable)."))}</span></div>`;
  return body;
}

function swTopology(f) {
  const title = tr("Unit 拓扑投影", "Unit topology");
  if (!f) return swCard(title, f, swEmpty(
    "未选主题，拓扑未知——在右上角选一个主题再看（不是没有 unit）。",
    "No theme selected; topology unknown — pick one above (not zero units)."));
  if (!f.ok) return swCard(title, f,
    `<div class="sw-row sw-bad">${esc(tr("拓扑读不到：", "Topology unavailable: "))}${esc(f.why || "")}</div>`);
  let body = swNums([[tr("unit 数", "units"), swNum(f.unit_count)],
    [tr("依赖边", "dependency edges"), swNum((f.edges || []).length)]])
    + swChips(f.phases);
  body += f.projection
    ? `<div class="sw-proj">${esc(f.projection)}</div>`
    : `<div class="sw-row"><span class="sw-unk">${esc(tr("流语法投影画不出（结构化计数照常）：", "Flow projection unavailable (counts still shown): "))}</span>${esc(f.projection_why || "")}</div>`;
  body += swTopologyCheck(f.check);
  body += (f.nodes || []).map((n) => `<div class="sw-row"><b>${esc(n.unit_id)}</b>
    <span class="m">${esc([n.phase, n.execution_mode, n.control_state].filter(Boolean).join(" · "))}${n.parent_id
      ? " · " + esc(tr("父", "parent")) + " " + esc(n.parent_id) : ""}${(n.depends_on || []).length
      ? " · " + esc(tr("依赖", "depends on")) + " " + esc(n.depends_on.join(", ")) : ""}</span></div>`).join("");
  return swCard(title, f, body);
}


function swAudit(f) {
  // 审计面（第四十三批，数据 audit_ledger）：最近审计行（数据层已
  // 白名单+脱敏）+ action/result 分布 + who/target 分布（第四十四
  // 批，数据层脱敏截断、清单封顶）。缺失明说：子面缺失/账本读
  // 不到计数未知不写 0；真零（从未落审计）照常渲染；词表外原值
  // 明说不静默并入已知类；窗口截断明说分布只覆盖尾部窗口。
  const title = tr("审计账本", "Audit ledger");
  if (!f) return swCard(title, f, swEmpty(
    "这一面没有数据，审计计数未知（不是没有审计记录）。",
    "No data for this face; audit counts unknown (not zero audit rows)."));
  if (f.count === null || f.count === undefined) {
    return swCard(title, f,
      `<div class="sw-row sw-bad">${esc(tr(
        "审计账本读不到，计数/分布未知（不是没有审计记录）：",
        "Audit ledger unreadable; counts/distribution unknown (not zero audit rows): "))}${esc(f.error || "")}</div>`
      + swLedgerRotation(f));
  }
  const nonzero = (obj) => Object.fromEntries(
    Object.entries(obj || {}).filter(([, v]) => v > 0));
  let body = swNums([[tr("审计行（窗口）", "audit rows (window)"), swNum(f.count)],
    [tr("账本总行", "ledger lines"), swNum(f.total_lines)],
    [tr("坏行", "bad rows"), swNum(f.bad_rows)]])
    + swChips(nonzero(f.action_counts)) + swChips(nonzero(f.result_counts));
  const unknownBits = [];
  for (const [obj, trunc, zh, en] of [
      [f.unknown_actions, f.unknown_actions_truncated, "词表外 action", "unknown actions"],
      [f.unknown_results, f.unknown_results_truncated, "词表外 result", "unknown results"]]) {
    const entries = Object.entries(obj || {});
    if (entries.length) unknownBits.push(
      esc(tr(zh, en)) + " " + entries.map(([k, v]) => `${esc(k)}×${swNum(v)}`).join("、")
      + (trunc ? esc(tr("（清单已封顶）", " (list capped)")) : ""));
  }
  if (unknownBits.length) body += `<div class="note"><span class="sw-unk">${unknownBits.join("；")}</span></div>`;
  for (const [field, zh, en] of [["who", "who 分布", "who distribution"],
      ["target", "target 分布", "target distribution"]]) {
    const counts = f[field + "_counts"];
    if (counts === null || counts === undefined) {
      body += `<div class="note"><span class="sw-unk">${esc(tr(
        zh + "未知（数据缺失，不是没有记录）。",
        en + " unknown (data missing, not zero rows)."))}</span></div>`;
    } else if (Object.keys(counts).length) {
      body += `<div class="note">${esc(tr(zh, en))} ${Object.entries(counts)
        .map(([k, v]) => `${esc(k)}×${swNum(v)}`).join("、")}`
        + esc(tr("（distinct ", " (distinct ")) + swNum(f[field + "_distinct"])
        + (f[field + "_truncated"]
          ? esc(tr("，清单已封顶、其余 ", ", list capped, other "))
            + swNum(f[field + "_other_count"]) + esc(tr(" 行）", " rows)"))
          : esc(tr("）", ")"))) + `</div>`;
    }
  }
  body += swLedgerRotation(f);
  if (f.truncated) body += `<div class="note">${esc(tr(
    "账本较长，分布与最近行只统计尾部窗口；窗口外还有审计行。",
    "Ledger is long; distribution and recent rows cover the tail window only."))}</div>`;
  body += (f.recent || []).length ? f.recent.slice().reverse().map((r) => `<div class="sw-row">
    <b${r.result === "error" || r.result === "failed" ? ` class="sw-bad"` : ""}>${esc(r.action || "?")}</b>
    ${esc(r.target || "")} <span class="m">${esc([r.result, r.who, when(r.at)].filter(Boolean).join(" · "))}</span>
    ${r.detail ? `<div class="m">${esc(r.detail)}</div>` : ""}</div>`).join("")
    : swEmpty(f.ledger_exists === false
        ? "审计账本还不存在——从未落过审计（数过为零）。"
        : "审计账本里还没有记录（数过为零）。",
      f.ledger_exists === false
        ? "Audit ledger does not exist yet — never audited (counted zero)."
        : "No audit rows yet (counted zero).");
  return swCard(title, f, body);
}

function swSession(f) {
  // session 面（第四十六批，数据 session_items_view）：库大小/
  // session 数/条数/累计淘汰裁剪计数。缺失明说：子面缺失/库读
  // 不到计数未知不写 0；真零（库不存在）照常渲染；meta 未迁移
  // 淘汰计数未知明说不冒充 0；默认上限口径明说可被 opts 覆盖。
  const title = tr("Session 历史库", "Session history store");
  if (!f) return swCard(title, f, swEmpty(
    "这一面没有数据，session 计数未知（不是没有历史）。",
    "No data for this face; session counts unknown (not zero history)."));
  if (f.sessions === null || f.sessions === undefined) {
    return swCard(title, f,
      `<div class="sw-row sw-bad">${esc(tr(
        "session 库读不到，大小/session 数/条数未知（不是没有历史）：",
        "Session store unreadable; size/session/item counts unknown (not zero history): "))}${esc(f.error || f.note || "")}</div>`);
  }
  let body = swNums([[tr("session 数", "sessions"), swNum(f.sessions)],
    [tr("历史条数", "items"), swNum(f.total_items)],
    [tr("库大小（字节）", "store bytes"), swNum(f.db_file_bytes)],
    [tr("payload 字节", "payload bytes"), swNum(f.total_payload_bytes)]]);
  const counters = {};
  for (const [k, zh, en] of [
      ["evicted_sessions_total", "累计淘汰 session", "evicted sessions"],
      ["evicted_items_total", "累计淘汰条目", "evicted items"],
      ["trimmed_items_total", "累计裁剪条目", "trimmed items"],
      ["trimmed_payload_bytes_total", "累计裁剪字节", "trimmed bytes"]])
    counters[tr(zh, en)] = f[k];
  body += swChips(counters);
  if (f.meta_table_exists === false && f.exists) body += `<div class="note"><span class="sw-unk">${esc(tr(
    "淘汰/裁剪计数未迁移，累计数未知（不冒充 0）；下次经正常 session 路径打开自动建表起算。",
    "Eviction/trim counters not migrated yet; totals unknown (not zero)."))}</span></div>`;
  if (f.counters_since) body += `<div class="note">${esc(tr(
    "淘汰/裁剪计数自 ", "Counters since "))}${esc(f.counters_since)}${esc(tr(
    " 起算，迁移前历史无从追溯。", "; earlier history is not counted."))}</div>`;
  const caps = f.default_caps || {};
  body += `<div class="note">${esc(tr(
    `默认上限 ${caps.max_items} 条 / ${caps.max_bytes} 字节 / ${caps.max_sessions} session（per-driver opts 可覆盖或关闭，实际值未知）；未读 payload、未验完整性。`,
    `Default caps ${caps.max_items} items / ${caps.max_bytes} bytes / ${caps.max_sessions} sessions (per-driver opts may override; actual values unknown); payload not read, integrity not verified.`))}</div>`;
  if (f.bad_shape_rows) body += `<div class="note"><span class="sw-bad">${esc(tr(
    `有 ${f.bad_shape_rows} 行列形状不对，续跑读到会明确失败。`,
    `${f.bad_shape_rows} rows have bad column shapes; resume reads will fail explicitly.`))}</span></div>`;
  if (!f.exists) body += swEmpty(
    "session 库还不存在——从未启用 session 历史（数过为零）。",
    "Session store does not exist yet — history never enabled (counted zero).");
  return swCard(title, f, body);
}

function swDependencies(f) {
  // 依赖/版本面（第四十八批，数据 dependencies_view）：Orca /
  // Hermes / Agents SDK / OTel / tokenizer 五项。缺失明说：子面/items
  // 缺失写未知不写假 0；版本读不到写未知；Orca 查询开关关时
  // 版本未探测明说，不冒充 match；OTel partial/endpoint 已配
  // 但未就绪、tokenizer 降级均标警告。endpoint 值不进数据层。
  const title = tr("依赖与版本", "Dependencies & versions");
  if (!f) return swCard(title, f, swEmpty(
    "这一面没有数据，依赖状态未知（不是全部未装）。",
    "No data for this face; dependency status unknown (not all missing)."));
  if (!Array.isArray(f.items)) {
    return swCard(title, f,
      `<div class="sw-row sw-bad">${esc(tr(
        "依赖清单缺失，状态未知（不是全部未装）：",
        "Dependency list missing; status unknown (not all missing): "))}${esc(f.error || "")}</div>`);
  }
  const statusLabel = (s) => ({
    unavailable: tr("未装/不在 PATH", "missing/not on PATH"),
    not_probed: tr("版本未探测", "version not probed"),
    match: tr("版本匹配 pin", "version matches pin"),
    drift: tr("版本漂移", "version drift"),
    unpinned: tr("未 pin", "unpinned"),
    unknown: tr("未知", "unknown"),
    available: tr("可用", "available"),
    missing: tr("未装", "missing"),
    installed: tr("已安装", "installed"),
    partial: tr("部分安装", "partially installed"),
    chars: tr("字符口径", "character counting"),
    tiktoken_ready_unverified: tr("tiktoken 在场（编码未探测）",
      "tiktoken present (encoding not probed)"),
    degraded_chars: tr("降级字符口径", "degraded to character counting"),
    unknown_mode_chars: tr("模式不认识（字符口径）",
      "unknown mode (character counting)"),
    detected: tr("版本已探测", "version detected"),
    not_current_engine: tr("非当前引擎", "not current engine"),
  })[s] || s || tr("未知", "unknown");
  const readyLabel = (v) => v === true ? tr("就绪", "ready")
    : v === false ? tr("未就绪", "not ready")
    : tr("就绪未知", "readiness unknown");
  const yesNo = (v) => v === true ? tr("是", "yes")
    : v === false ? tr("否", "no") : tr("未知", "unknown");
  let body = swNums([[tr("依赖项", "dependencies"), swNum(f.count)],
    [tr("在场", "present"), swNum(f.available_count)],
    [tr("缺失", "missing"), swNum(f.missing_count)],
    [tr("就绪", "ready"), swNum(f.ready_count)],
    [tr("未就绪", "not ready"), swNum(f.not_ready_count)],
    [tr("就绪未知", "readiness unknown"), swNum(f.unknown_count)],
    [tr("警告", "warnings"), swNum(f.warning_count)]])
    + swChips(f.by_status);
  body += f.items.map((item) => {
    const d = item.details || {};
    const bits = [];
    if (item.name === "orca_cli") {
      bits.push(`${tr("命令", "command")} ${d.command || tr("未知", "unknown")}`);
      bits.push(`pin ${d.pinned_version || tr("未 pin", "unpinned")}`);
      bits.push(`${tr("探测版本", "detected")} ${d.detected_version || tr("未知", "unknown")}`);
      bits.push(`${tr("命令面核实", "surface verified")} ${d.verified_command_surface || tr("未知", "unknown")}`);
      bits.push(`${tr("版本探测", "version probe")} ${d.probe_enabled ? tr("开", "on") : tr("关", "off")}`);
    } else if (item.name === "hermes_cli") {
      bits.push(`${tr("引擎", "engine")} ${d.engine || tr("未知", "unknown")}`);
      bits.push(`${tr("命令", "command")} ${d.command || tr("未知", "unknown")}`);
      bits.push(`${tr("命令来源", "command source")} ${d.command_source || tr("未知", "unknown")}`);
      bits.push(`${tr("探测版本", "detected")} ${d.detected_version || tr("未知", "unknown")}`);
      bits.push(`${tr("版本探测", "version probe")} ${d.probe_enabled ? tr("开", "on") : tr("关", "off")}`);
    } else if (item.name === "agents_sdk") {
      bits.push(`${tr("发行包", "distribution")} ${d.distribution || "openai-agents"}`);
      bits.push(tr("形状面未 import 不探测，run 时核兼容矩阵",
        "surfaces not probed without import; checked at run time"));
    } else if (item.name === "otel_sdk") {
      bits.push(`trace endpoint ${d.trace_endpoint_configured ? tr("已配置", "configured") : tr("未配置", "not configured")}`);
      bits.push(`metrics endpoint ${d.metrics_endpoint_configured ? tr("已配置", "configured") : tr("未配置", "not configured")}`);
      bits.push(`trace ${tr("就绪", "ready")} ${yesNo(d.trace_ready)}`);
      bits.push(`metrics ${tr("就绪", "ready")} ${yesNo(d.metrics_ready)}`);
      const dists = d.distributions || {};
      for (const key of ["api", "sdk", "exporter"]) {
        const dist = dists[key] || {};
        bits.push(`${key} ${dist.installed === true
          ? (dist.version || tr("版本未知", "version unknown"))
          : dist.installed === false ? tr("未装", "missing")
          : tr("未知", "unknown")}`);
      }
      bits.push(tr("形状面未 import 不探测，flush 时核",
        "surfaces not probed without import; checked on flush"));
    } else if (item.name === "tiktoken") {
      bits.push(`${tr("配置模式", "configured mode")} ${d.configured_mode || tr("未知", "unknown")}`);
      bits.push(`${tr("编码", "encoding")} ${d.encoding || tr("未知", "unknown")}`);
      bits.push(tr("编码形状/数据未 import 不探测",
        "encoding shape/data not probed without import"));
    }
    return `<div class="sw-row">
    <b>${esc(item.label || item.name || "?")}</b>
    <span class="${item.warning ? "sw-bad" : "m"}">${esc(statusLabel(item.status))}</span>
    <span class="m">${esc(readyLabel(item.ready))} · ${esc(tr("版本", "version"))} ${esc(item.version || tr("未知", "unknown"))}（${esc(item.version_source || tr("未知", "unknown"))}）</span>
    <div class="m">${esc(bits.join(" · "))}</div>
    ${item.note ? `<div class="m">${esc(item.note)}</div>` : ""}
    ${item.warning ? `<div class="sw-bad">${esc(item.warning)}</div>` : ""}
    </div>`;
  }).join("");
  if (Array.isArray(f.warnings) && f.warnings.length) {
    body += `<div class="note"><span class="sw-bad">${esc(tr(
      "依赖警告：", "Dependency warnings: "))}${f.warnings.map((w) =>
        esc(w.message || w.code || "")).join("；")}</span></div>`;
  } else if (!Array.isArray(f.warnings)) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "依赖警告清单缺失，未知（不是没有警告）。",
      "Dependency warning list missing; unknown (not no warnings)."))}</span></div>`;
  }
  return swCard(title, f, body);
}

function swGateway(f) {
  // gateway/magpie 面（第五十一批，数据 gateway_view）：只读
  // 配置互核不联网。缺失明说：子面缺失/读不出来计数未知不写
  // 假 0；endpoint 只渲染形状摘要（scheme/host 类别/端口/
  // 路径类别），原文与 host 不在数据层；密钥只报设置与否与
  // 来源；usable/一致只表示配置形状成立，不证明服务在监听。
  const title = tr("Gateway / Magpie 配置", "Gateway / Magpie config");
  if (!f) return swCard(title, f, swEmpty(
    "这一面没有数据，gateway 配置状态未知（不是没有配置）。",
    "No data for this face; gateway config unknown (not unconfigured)."));
  if (!Array.isArray(f.providers)) {
    return swCard(title, f,
      `<div class="sw-row sw-bad">${esc(tr(
        "gateway 配置面读不到，provider/一致性未知（不是没有配置）：",
        "Gateway config unreadable; providers/consistency unknown (not unconfigured): "))}${esc(f.error || "")}</div>`);
  }
  const yesNo = (v) => v === true ? tr("是", "yes")
    : v === false ? tr("否", "no") : tr("未知", "unknown");
  const credLabel = (c) => {
    if (!c) return tr("凭据未知", "credential unknown");
    if (c.required === false && c.source === "keyless")
      return tr("免密钥（keyless）", "keyless");
    if (c.required === false)
      return tr("未声明凭据", "no credential declared");
    const env = c.key_env || c.env || "";
    return `${tr("凭据", "credential")} ${c.set === true
      ? tr("已设置", "set") : c.set === false
      ? tr("未设置", "not set") : tr("设置未知", "set unknown")}`
      + (env ? `（${env}）` : "")
      + (c.source ? ` · ${c.source}` : "");
  };
  const epLabel = (ep) => {
    if (!ep || !ep.set) return tr("endpoint 未声明", "endpoint not declared");
    return `endpoint ${ep.scheme || "?"}://${ep.host_kind || tr("主机类别未知", "host kind unknown")}`
      + (ep.port ? `:${ep.port}` : "")
      + `/${ep.path_shape || "?"}`
      + (ep.valid ? "" : `（${tr("形状非法", "invalid shape")}）`);
  };
  const reg = f.registry || {};
  let body = swNums([
    [tr("provider 数", "providers"), swNum(f.provider_count)],
    [tr("路由可用", "route usable"), swNum(f.usable_count)],
    [tr("路由不可用", "route not usable"), swNum(f.not_usable_count)],
    [tr("可用未知", "usable unknown"), swNum(f.unknown_usable_count)],
    [tr("agent 驱动", "agent drivers"),
     swNum(f.agents ? f.agents.driver_count : null)]])
    + `<div class="note">${esc(tr(
      `注册表来源 ${reg.source || "未知"} · default ${reg.default || "未知"} · egress ${reg.egress || "未声明"}；只读配置互核不联网，可用只表示配置形状与凭据存在性成立，不证明服务在监听或凭据有效。`,
      `Registry ${reg.source || "unknown"} · default ${reg.default || "unknown"} · egress ${reg.egress || "not declared"}; read-only config check, no network probe — usable means config shape and credential presence only.`))}</div>`;
  body += f.providers.map((r) => {
    const route = r.route || {};
    const bits = [epLabel(r.endpoint), credLabel(r.credential),
      `${tr("路由经", "routes via")} ${route.endpoint_provider || tr("未知", "unknown")}`,
      `${tr("可用", "usable")} ${yesNo(route.usable)}`];
    if (r.direct) bits.push("direct");
    if (r.dynamic) bits.push("dynamic");
    if (r.fallback) bits.push(`fallback ${r.fallback}`);
    return `<div class="sw-row">
    <b>${esc(r.name || "?")}</b>
    <span class="m">${esc(r.role || "")} · ${esc(bits.join(" · "))}</span>
    ${(r.issues || []).map((i) => `<div class="${i.level === "info" ? "m" : "sw-bad"}">${esc(i.message || i.code || "")}</div>`).join("")}
    </div>`;
  }).join("");
  if (f.providers_truncated) body += `<div class="note">${esc(tr(
    "provider 清单已封顶，未全列。", "Provider list capped; not all shown."))}</div>`;
  const gw = f.gateway || {}, mg = f.magpie || {};
  body += `<div class="sw-row"><b>gateway</b> <span class="m">${esc(tr(
    `声明 ${yesNo(gw.provider_declared)} · 可用 ${yesNo(gw.usable)} · 一致 ${yesNo(gw.consistent)} · life 一致 ${yesNo(gw.life_gateway_url ? gw.life_gateway_url.matches_provider : null)} · GATEWAY_URL 一致 ${yesNo(gw.gateway_url ? gw.gateway_url.matches_provider : null)}`,
    `declared ${yesNo(gw.provider_declared)} · usable ${yesNo(gw.usable)} · consistent ${yesNo(gw.consistent)}`))}</span></div>`;
  body += `<div class="sw-row"><b>magpie</b> <span class="m">${esc(tr(
    `provider 声明 ${yesNo(mg.provider_declared)} · agent 声明 ${yesNo(mg.agent_declared)} · direct ${yesNo(mg.direct)} · dynamic ${yesNo(mg.dynamic)} · 可用 ${yesNo(mg.usable)} · 一致 ${yesNo(mg.consistent)}`,
    `provider ${yesNo(mg.provider_declared)} · agent ${yesNo(mg.agent_declared)} · direct ${yesNo(mg.direct)} · dynamic ${yesNo(mg.dynamic)} · usable ${yesNo(mg.usable)} · consistent ${yesNo(mg.consistent)}`))}</span></div>`;
  const ic = f.issue_counts || {};
  body += swChips({[tr("错误", "errors")]: ic.error,
    [tr("警告", "warnings")]: ic.warn,
    [tr("提示", "info")]: ic.info});
  if (Array.isArray(f.issues) && f.issues.length) {
    body += f.issues.filter((i) => i.level !== "info").map((i) =>
      `<div class="note"><span class="sw-bad">${esc(i.message || i.code || "")}</span></div>`).join("");
    if (f.issues_truncated) body += `<div class="note">${esc(tr(
      "issue 清单已封顶，未全列。", "Issue list capped; not all shown."))}</div>`;
  } else if (!Array.isArray(f.issues)) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "issue 清单缺失，未知（不是没有问题）。",
      "Issue list missing; unknown (not no issues)."))}</span></div>`;
  }
  return swCard(title, f, body);
}

function swDoctorAlerts(f) {
  // 趋势告警摘要（第五十九批，数据 doctor_history.alerts，
  // 判定取 doctor history_trend alerts 同账）：触发标红带
  // reasons，未触发报两规则进度，status unknown/子键缺失
  // 写未知不冒充未触发；阈值口径（值/来源/窗口/只报告
  // 不作退出码闸）随数据 note 明说，本页不另编阈值。
  const a = f && f.alerts;
  if (!a || typeof a !== "object") return `<div class="note"><span class="sw-unk">${esc(tr(
    "趋势告警数据缺失，未知（不是未触发）。",
    "Trend alert data missing; unknown (not not-triggered)."))}</span></div>`;
  const th = a.thresholds || {};
  const w = a.worsened || {};
  const e = a.new_error_codes || {};
  const numOrUnk = (v) => (v === null || v === undefined)
    ? tr("未知", "unknown") : v;
  let body = "";
  if (a.status === "triggered") {
    body += `<div class="sw-row"><b class="sw-bad">${esc(tr(
      "趋势告警触发", "Trend alert triggered"))}</b></div>`;
  } else if (a.status === "not_triggered") {
    body += `<div class="sw-row"><b>${esc(tr(
      "趋势告警未触发", "Trend alert not triggered"))}</b></div>`;
  } else {
    body += `<div class="sw-row"><b class="sw-unk">${esc(tr(
      "趋势告警未知（不是未触发）",
      "Trend alert unknown (not not-triggered)"))}</b></div>`;
  }
  if (Array.isArray(a.reasons)) {
    body += a.reasons.map((r) =>
      `<div class="note"><span class="sw-bad">${esc(r)}</span></div>`).join("");
  }
  if (Array.isArray(a.errors) && a.errors.length) {
    body += a.errors.map((r) =>
      `<div class="note"><span class="sw-bad">${esc(r)}</span></div>`).join("");
  }
  body += `<div class="note">${esc(tr(
    `进度：连续 worsened ${numOrUnk(w.observed_steps)}/${numOrUnk(w.threshold ?? th.worsened_steps)} 步${w.broken_by_skipped ? "（升档步跨坏存档断开）" : ""}；新 error code 持续最长 ${numOrUnk(e.longest_new_streak)}/${numOrUnk(e.threshold ?? th.error_code_streak)} 份。`,
    `Progress: consecutive worsened ${numOrUnk(w.observed_steps)}/${numOrUnk(w.threshold ?? th.worsened_steps)} step(s)${w.broken_by_skipped ? " (broken by skipped archive)" : ""}; longest new error-code streak ${numOrUnk(e.longest_new_streak)}/${numOrUnk(e.threshold ?? th.error_code_streak)} archive(s).`))}</div>`;
  const codes = Array.isArray(e.codes) ? e.codes : null;
  if (codes === null) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "新 error code 清单缺失，未知。",
      "New error-code list missing; unknown."))}</span></div>`;
  } else if (codes.length) {
    body += codes.slice(0, 10).map((c) => `<div class="sw-row">
      <b${c.triggered ? ` class="sw-bad"` : ""}>${esc(c.code || tr("code 未知", "code unknown"))}</b>
      <span class="m">${esc([
        `${tr("持续", "streak")} ${numOrUnk(c.streak)}/${numOrUnk(c.threshold ?? th.error_code_streak)}`,
        c.is_new_error ? tr("新 error", "new error") : tr("非新 error", "not new"),
        c.new_unknown_due_truncation ? tr("窗口截断新旧未知", "newness unknown (window truncated)") : null,
        c.streak_is_lower_bound ? tr("持续份数是下限", "streak is a lower bound") : null,
        c.previously_seen_as_warn ? tr("此前 warn 升级", "upgraded from warn") : null,
        c.triggered ? tr("已触发", "triggered") : null,
      ].filter(Boolean).join(" · "))}</span></div>`).join("");
    const omitted = (e.codes_omitted || 0)
      + Math.max(0, codes.length - 10);
    if (omitted > 0) body += `<div class="note">${esc(tr(
      `新 error code 明细已封顶，省略 ${omitted} 个。`,
      `New error-code details capped; ${omitted} omitted.`))}</div>`;
  }
  if (a.note) body += `<div class="note">${esc(a.note)}</div>`;
  return body;
}

function swDoctorExports(f) {
  // doctor 导出状态（第六十二批，数据 doctor_history.exports）：
  // 趋势导出无登记表，只扫约定目录一层验文件头认出的份数/
  // 最近一份；子键缺失/未配置/读不到写未知不写假 0，真零
  // （目录不存在/无认出导出）照常渲染；note 明说导出到别处
  // 不可见，份数不是全部导出数。扫描有界化（第六十三批）：
  // truncated 时只验最近 scan_limit 个候选，份数明说窗口
  // 口径（下限），窗口内零认出时最近一份写未知不写真零；
  // 旧响应无 truncated 键按未截断渲染。扫描上限 env 透传
  // （第六十四批）：scan_limit_source 明说上限来源（参数/
  // env/默认），旧响应无来源键不编来源；env 写错时数据层
  // count=null 走上方未知路径，error 明说 env 名与原值。
  const e = f && f.exports;
  if (!e || typeof e !== "object") return `<div class="note"><span class="sw-unk">${esc(tr(
    "趋势导出状态数据缺失，未知（不是没有导出）。",
    "Trend export status missing; unknown (not zero exports)."))}</span></div>`;
  if (e.count === null || e.count === undefined) {
    return `<div class="note"><span class="sw-unk">${esc(tr(
      "趋势导出份数/最近一份未知（不是零份）：",
      "Trend export count/latest unknown (not zero): "))}</span>${esc(e.error || e.note || "")}</div>`;
  }
  const by = e.by_format || {};
  const numOrUnk = (v) => (v === null || v === undefined)
    ? tr("未知", "unknown") : v;
  const truncated = e.truncated === true;
  const limitSource = { param: tr("参数", "param"),
    env: "env", default: tr("默认", "default") }[e.scan_limit_source];
  const limitBit = limitSource ? tr(
    ` · 扫描上限 ${numOrUnk(e.scan_limit)}（${limitSource}）`,
    ` · scan limit ${numOrUnk(e.scan_limit)} (${limitSource})`) : "";
  let body = `<div class="sw-row"><b>${esc(tr(
    truncated ? `趋势导出窗口内认出 ${e.count} 份`
      : `趋势导出 ${e.count} 份`,
    truncated ? `Trend exports recognized in scan window: ${e.count}`
      : `Trend exports: ${e.count}`))}</b>
    <span class="m">${esc(tr(
      `csv ${numOrUnk(by.csv)} · jsonl ${numOrUnk(by.jsonl)} · 目录来源 ${e.dir_source || "未知"}${limitBit}`,
      `csv ${numOrUnk(by.csv)} · jsonl ${numOrUnk(by.jsonl)} · dir source ${e.dir_source || "unknown"}${limitBit}`))}</span></div>`;
  const latest = e.latest;
  if (latest && typeof latest === "object") {
    body += `<div class="sw-row"><span class="m">${esc(tr(
      `最近一份 ${latest.name || "未知"} · ${latest.format || "未知"} · ${numOrUnk(latest.size_bytes)} 字节 · ${latest.modified_at || "修改时间未知"} · 导出 schema v${numOrUnk(latest.schema_version)}`,
      `Latest ${latest.name || "unknown"} · ${latest.format || "unknown"} · ${numOrUnk(latest.size_bytes)} bytes · ${latest.modified_at || "modified time unknown"} · export schema v${numOrUnk(latest.schema_version)}`))}</span></div>`;
  } else if (e.count > 0) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "最近一份导出数据缺失，未知。",
      "Latest export data missing; unknown."))}</span></div>`;
  } else if (truncated) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "扫描窗口内尚无认出的趋势导出，最近一份未知（较旧未扫文件里可能有导出，不是零份）。",
      "No trend export recognized in the scan window; latest unknown (older unscanned files may hold exports, not zero)."))}</span></div>`;
  }
  if (truncated) body += `<div class="note">${esc(tr(
    `导出扫描已截断（truncated）：同后缀普通文件共 ${numOrUnk(e.candidate_count)} 个，超扫描上限 ${numOrUnk(e.scan_limit)}，只验最近 ${numOrUnk(e.scanned_count)} 个，省略 ${numOrUnk(e.omitted_count)} 个较旧文件未验头；份数/分格式/未认出为窗口口径，真实值只会更多。`,
    `Export scan truncated: ${numOrUnk(e.candidate_count)} same-suffix regular file(s) exceed the scan limit ${numOrUnk(e.scan_limit)}; only the ${numOrUnk(e.scanned_count)} most recent were header-checked, ${numOrUnk(e.omitted_count)} older file(s) omitted; counts are window-scoped lower bounds.`))}</div>`;
  if (e.unrecognized_count > 0) body += `<div class="note">${esc(tr(
    `另有 ${e.unrecognized_count} 个同后缀文件未认出为趋势导出（文件头不符/符号链接不跟随），未计入份数。`,
    `${e.unrecognized_count} same-suffix file(s) not recognized as trend exports (header mismatch / symlink not followed), not counted.`))}</div>`;
  if (e.note) body += `<div class="note">${esc(e.note)}</div>`;
  return body;
}

function swDoctorHistory(f) {
  // doctor 历史面（第五十七批，数据 doctor_history_view；
  // 第五十八批读法收敛 doctor history_trend 单一事实源；
  // 第五十九批带趋势告警摘要 swDoctorAlerts、第六十二批
  // 带导出状态 swDoctorExports）：
  // 存档份数/最近 level/趋势。缺失明说：子面缺失（旧十三面
  // 响应）/未配置存档目录/目录读不到计数未知不写假 0；真零
  // （已配置无存档）照常渲染；最新坏档 level 未知、趋势
  // unknown 明说，坏档带 doctor 精确分类 error_code；
  // legacy 遗留形状份数明说；目录路径不在数据层。
  const title = tr("Doctor 历史存档", "Doctor history");
  if (!f) return swCard(title, f, swEmpty(
    "这一面没有数据，doctor 历史未知（不是没有存档）。",
    "No data for this face; doctor history unknown (not zero archives)."));
  if (f.count === null || f.count === undefined) {
    const msg = f.configured === false
      ? tr("doctor 历史存档未配置（opt-in），存档份数/最近 level 未知（不是零份）：",
           "Doctor history not configured (opt-in); archive count/latest level unknown (not zero): ")
      : tr("doctor 历史存档读不到，份数/最近 level 未知（不是没有存档）：",
           "Doctor history unreadable; count/latest level unknown (not zero archives): ");
    return swCard(title, f,
      `<div class="sw-row sw-bad">${esc(msg)}${esc(f.error || f.note || "")}</div>`
      + swDoctorAlerts(f)
      + swDoctorExports(f)
      + (f.keep_error ? `<div class="note"><span class="sw-bad">${esc(f.keep_error)}</span></div>` : ""));
  }
  const trendLabel = (t) => ({
    worsened: tr("变差", "worsened"),
    improved: tr("好转", "improved"),
    stable: tr("持平", "stable"),
    insufficient_data: tr("数据不足", "insufficient data"),
    unknown: tr("趋势未知", "trend unknown"),
  })[t] || t || tr("趋势未知", "trend unknown");
  const latest = f.latest || {};
  let body = swNums([[tr("存档份数", "archives"), swNum(f.count)],
    [tr("最近 level", "latest level"),
     latest.level ? esc(latest.level) : swUnk()],
    [tr("趋势", "trend"), esc(trendLabel(f.trend))],
    [tr("警告数差", "warnings delta"), swNum(f.warnings_delta)],
    [tr("窗口坏档", "unreadable in window"), swNum(f.unreadable_count)]])
    + swChips(f.level_counts);
  if (f.trend_note) body += `<div class="note">${esc(f.trend_note)}</div>`;
  body += swDoctorAlerts(f);
  body += swDoctorExports(f);
  if (f.note) body += `<div class="note">${esc(f.note)}</div>`;
  body += `<div class="note">${esc(tr(
    `保留口径最近 ${f.keep === null || f.keep === undefined ? "未知" : f.keep} 份（${f.keep_source || "未知"}）；只读投影，不跑 doctor、不存档。`,
    `Retention: latest ${f.keep === null || f.keep === undefined ? "unknown" : f.keep} (${f.keep_source || "unknown"}); read-only, doctor not run.`))}</div>`;
  if (f.keep_error) body += `<div class="note"><span class="sw-bad">${esc(f.keep_error)}</span></div>`;
  if (f.legacy_count > 0) body += `<div class="note">${esc(tr(
    `窗口内 ${f.legacy_count} 份 legacy 遗留形状尽力读 level/警告数（与 doctor --trend 同口径）。`,
    `${f.legacy_count} legacy archive(s) in window read best-effort (same as doctor --trend).`))}</div>`;
  const recent = Array.isArray(f.recent) ? f.recent : null;
  if (recent === null) {
    body += `<div class="note"><span class="sw-unk">${esc(tr(
      "最近存档清单缺失，未知（不是没有存档）。",
      "Recent archive list missing; unknown (not zero archives)."))}</span></div>`;
  } else if (recent.length) {
    body += recent.slice().reverse().map((r) => `<div class="sw-row">
      <b${r.level === "error" || r.readable === false ? ` class="sw-bad"` : ""}>${esc(r.level || tr("level 未知", "level unknown"))}</b>
      <span class="m">${esc([r.archived_at,
        r.warnings_count === null || r.warnings_count === undefined
          ? null : `${tr("警告", "warnings")} ${r.warnings_count}`,
        r.name, r.error,
        r.error_code && r.error_code !== r.error ? r.error_code : null,
        r.compatibility === "legacy_unversioned" ? "legacy" : null,
        ].filter(Boolean).join(" · "))}</span></div>`).join("");
    if (f.recent_truncated) body += `<div class="note">${esc(tr(
      "最近存档清单已封顶，未全列窗口内全部存档。",
      "Recent list capped; not all window archives shown."))}</div>`;
  } else {
    body += swEmpty(
      "已配置存档目录但尚无存档（数过为零）。",
      "History dir configured but no archives yet (counted zero).");
  }
  return swCard(title, f, body);
}

function swPerf(meta, schemaVersion) {
  // overview 逐面耗时/成败（第五十二批，数据 meta）：串行投影
  // 实测非端到端延迟；失败面标红带 error，未跑面（未选主题
  // topology）写未跑不写 0ms；meta 缺失写未知不冒充全快。
  // 并行投影（第五十三批）：mode=parallel 时明示 workers/单面
  // 超时与整页墙钟（各面耗时和大于墙钟，两者分开报）；超时
  // 截断面 chip 写超时不冒充普通失败。旧 meta 无 mode 按串行。
  // 契约版本（第五十四批，数据顶层 schema_version，本页支持
  // v1 与 swarm_views.OVERVIEW_SCHEMA_VERSION 同步）：缺失是
  // 版本化前遗留形状明说，高于支持版本明说不硬读新契约。
  const title = tr("投影耗时与隔离", "Projection timing & isolation");
  const schemaNote = (schemaVersion === 1) ? ""
    : (schemaVersion === undefined || schemaVersion === null)
      ? `<div class="note"><span class="sw-unk">${esc(tr(
          "响应无 schema_version，是版本化前遗留形状，只能尽力读核心面（不是当前契约）。",
          "No schema_version: pre-versioning legacy shape; core faces only (not the current contract)."))}</span></div>`
      : `<div class="note"><span class="sw-bad">${esc(tr(
          `响应 schema_version=${schemaVersion}，高于本页支持的 v1，先升级消费方再读（以下为尽力渲染）。`,
          `schema_version=${schemaVersion} is newer than this page supports (v1); upgrade the consumer first (best-effort render below).`))}</span></div>`;
  if (!meta || typeof meta !== "object" || !meta.faces)
    return `<div class="card sw-card sw-perf"><h3>${esc(title)}</h3>`
      + schemaNote
      + swEmpty("耗时数据缺失，各面快慢未知（不是都很快）。",
                "Timing data missing; per-face speed unknown (not all fast).")
      + `</div>`;
  const ms = (v) => (v === null || v === undefined || isNaN(Number(v)))
    ? tr("未知", "unknown") : `${Number(v).toFixed(1)} ms`;
  const chips = Object.entries(meta.faces).map(([key, f]) => {
    const face = (f && typeof f === "object") ? f : {};
    const failed = face.ok === false;
    const label = face.skipped ? tr("未跑", "skipped") : ms(face.elapsed_ms);
    return `<span class="sw-chip${failed ? " sw-failed" : ""}">`
      + `${esc(key)} <b>${esc(label)}</b>`
      + (failed ? ` ${esc(face.timed_out
          ? tr("超时截断", "timed out") : tr("失败", "failed"))}` : "")
      + `</span>`;
  }).join("");
  const failed = Array.isArray(meta.failed_faces) ? meta.failed_faces : [];
  const parallel = meta.mode === "parallel";
  const nums = [[parallel
                   ? tr("各面耗时和（并行）", "face total (parallel)")
                   : tr("总耗时（串行）", "total (serial)"),
                 esc(ms(meta.total_elapsed_ms))]];
  if (parallel) {
    nums.push([tr("整页墙钟", "wall clock"), esc(ms(meta.wall_elapsed_ms))]);
    nums.push([tr("并行 workers", "workers"), swNum(meta.workers)]);
    nums.push([tr("单面超时", "per-face timeout"),
               esc(ms(meta.timeout_ms))]);
  }
  nums.push([tr("最慢面", "slowest"),
             esc(meta.slowest_face || tr("未知", "unknown"))]);
  nums.push([tr("成功面", "ok faces"), swNum(meta.ok_count)]);
  nums.push([tr("失败面", "failed faces"), swNum(failed.length)]);
  nums.push([tr("契约 schema", "contract schema"),
             (schemaVersion === undefined || schemaVersion === null)
               ? swUnk() : esc("v" + schemaVersion)]);
  let body = `<div class="src">${esc(meta.source || "")}</div>`
    + schemaNote
    + swNums(nums)
    + (meta.parallel_config_error
        ? `<div class="note"><span class="sw-bad">${esc(tr(
            "并行配置写错，已回默认：", "Parallel config error, defaults used: "))
          }${esc(meta.parallel_config_error)}</span></div>` : "")
    + `<div class="sw-chips">${chips}</div>`;
  for (const key of failed) {
    const face = meta.faces[key] || {};
    body += `<div class="sw-row sw-bad">${esc(key)} ${esc(tr(
      "投影失败，该面计数未知（其余面照常）：",
      "projection failed; counts unknown (other faces unaffected): "))}`
      + `${esc(face.error || "")}</div>`;
  }
  return `<div class="card sw-card sw-perf"><h3>${esc(title)}</h3>${body}</div>`;
}

function swSafe(key, fn, face) {
  // 单卡渲染隔离（第五十二批）：一面形状坏导致渲染抛错只降级
  // 该卡（明说未知），不拖垮整页其余面。
  try {
    return fn(face);
  } catch (e) {
    return swCard(key, face, `<div class="sw-row sw-bad">${esc(tr(
      "这一面渲染失败，数据未知（不是没有数据）：",
      "This face failed to render; data unknown (not empty): "))}`
      + `${esc((e && e.message) || e || "")}</div>`);
  }
}

function renderSwarm(d) {
  $("#sw-body").innerHTML = swPerf(d && d.meta, d && d.schema_version)
    + `<div class="sw-grid">`
    + swSafe("tool_approvals", swToolApprovals, d.tool_approvals)
    + swSafe("gates", swGates, d.gates)
    + swSafe("orca", swOrca, d.orca)
    + swSafe("a2a_push", swA2aPush, d.a2a_push)
    + swSafe("a2a", swA2a, d.a2a)
    + swSafe("panel", swPanel, d.panel)
    + swSafe("triggers", swTriggers, d.triggers)
    + swSafe("guardrails", swGuardrails, d.guardrails)
    + swSafe("audit", swAudit, d.audit)
    + swSafe("session", swSession, d.session)
    + swSafe("dependencies", swDependencies, d.dependencies)
    + swSafe("gateway", swGateway, d.gateway)
    + swSafe("doctor_history", swDoctorHistory, d.doctor_history)
    + swSafe("handoff", swHandoff, d.handoff)
    + swSafe("topology", swTopology, d.topology)
    + `</div>`;
}

function swSyncTopics() {
  const sel = $("#sw-topic");
  const names = (state.topics || []).map((t) => t.name).filter(Boolean);
  const cur = state.swarmTopic;
  sel.innerHTML = `<option value="">${esc(tr("拓扑：未选主题", "Topology: no theme"))}</option>`
    + names.map((n) => `<option value="${esc(n)}"${n === cur ? " selected" : ""}>${esc(n)}</option>`).join("");
}

let SWARM_INFLIGHT = null;
async function loadSwarm() {
  if (SWARM_INFLIGHT) return SWARM_INFLIGHT;
  SWARM_INFLIGHT = (async () => {
    if (!(state.topics || []).length) { try { await loadTopics(); } catch (e) { /* 主题表失败不挡 swarm 面 */ } }
    swSyncTopics();
    const name = state.swarmTopic;
    const path = "/api/console/swarm" + (name ? "?name=" + encodeURIComponent(name) : "");
    let d = null;
    try { d = await api(path); } catch (e) { d = null; }
    if (state.swarmTopic !== name) return;   // 等待期间换了主题：丢弃旧响应
    if (!d || d.ok === false || !d.gates) {
      const why = (d && d.why) || tr("响应无效", "invalid response");
      $("#sw-meta").textContent = tr("读取失败：", "Read failed: ") + why;
      if (!state.swarm) {
        $("#sw-body").innerHTML = `<div class="empty">${esc(tr(
          "Swarm 面读取失败；不是没有数据。", "Swarm view unavailable; this does not mean there is no data."))}</div>`;
      }
      return;
    }
    state.swarm = d;
    state.swarmAt = Date.now();
    $("#sw-meta").textContent = tr("已更新 ", "Updated ") + new Date().toLocaleTimeString();
    renderSwarm(d);
  })().finally(() => { SWARM_INFLIGHT = null; });
  return SWARM_INFLIGHT;
}
$("#sw-refresh").onclick = () => { state.swarmAt = 0; loadSwarm(); };
$("#sw-topic").onchange = (e) => { state.swarmTopic = e.target.value; loadSwarm(); };

let REFRESH_INFLIGHT = null, REFRESH_AGAIN = false;
async function refreshOnce() {
  const now = Date.now();
  const tasks = [];
  if (state.tab === "overview") tasks.push(loadOverview());
  else if (now - state.pulseAt >= 5000) tasks.push(loadPulse());
  if (["overview", "topology", "topics"].includes(state.tab)) tasks.push(loadTopics());
  await Promise.all(tasks);
  if ((state.tab === "overview" || state.tab === "events") && Date.now() - state.eventsAt >= 15000)
    await loadEvents();
  if (state.tab === "topology") await loadProjectTree();
  if (state.tab === "sysgraph" || state.tab === "logic") await loadRuntime();
  if (state.tab === "diagnostics" && Date.now() - state.diagAt >= 15000) await loadDiagnostics();
  if (state.tab === "diagnostics" && state.diagTopic
      && Date.now() - state.diagTraceAt >= 15000) await loadDiagTrace(true);
  if (state.tab === "agents" && Date.now() - state.agentsAt >= 15000) await loadAgents(!!state.agentsProbe);
  if (state.tab === "swarm" && Date.now() - state.swarmAt >= 15000) await loadSwarm();
  if (state.tab === "outbox" && Date.now() - state.outboxAt >= 15000) await loadOutbox();
  if (state.tab === "topology" && state.treeTab === "sessions"
      && state.projectSel && state.projectSel.type === "node"
      && $("#tree-drawer").classList.contains("on")) {
    await loadTreeChat(state.projectSel, { live: true });
  }
  if (state.tab === "topology" && state.treeTab === "events"
      && state.projectSel && $("#tree-drawer").classList.contains("on")) {
    const sig = sigHash([state.projectSel.type, state.projectSel.id,
      (state.projectDetail || {}).events, state.lang]);
    if (sig !== state.drawerEventsSig) {
      state.drawerEventsSig = sig;
      const el = $("#drw-events");
      if (el) el.innerHTML = _drawerEventsHtml(state.projectSel);
    }
  }
}
function refreshAll(force) {
  if (REFRESH_INFLIGHT) {
    if (force) REFRESH_AGAIN = true;
    return REFRESH_INFLIGHT;
  }
  REFRESH_INFLIGHT = (async () => {
    do { REFRESH_AGAIN = false; await refreshOnce(); } while (REFRESH_AGAIN);
  })().finally(() => { REFRESH_INFLIGHT = null; });
  return REFRESH_INFLIGHT;
}

function setTab(tab) {
  if (!hasOwn(TAB_CN, tab)) tab = "overview";
  const changed = state.tab !== tab;
  state.tab = tab;
  // 离开项目页时清掉 #p= hash——URL 不能声称一个当前没显示的项目。
  if (changed && tab !== "topology" && /^#p=/.test(location.hash || "")) {
    try { history.replaceState(null, "", location.pathname + location.search); } catch (e) { /* 忽略 */ }
  }
  $$(".nav-item").forEach((b) => {
    const on = b.dataset.tab === tab;
    b.classList.toggle("on", on);
    if (on) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  $$(".page").forEach((p) => p.classList.toggle("on", p.id === "p-" + tab));
  $("#tb-title").textContent = tr(TAB_CN[tab] || "", TAB_EN[tab] || "");
  document.title = tr(TAB_CN[tab] || "控制台", TAB_EN[tab] || "Console") + " · agent-stack";
  if (changed) $("#main").scrollTop = 0;
  requestAnimationFrame(syncSegs);
  if (tab === "overview" && Date.now() - state.overviewAt >= 15000) loadOverview();
  if (tab === "topics") loadTopics();
  if (tab === "settings" && !state.settings) loadSettings();
  if (tab === "architecture" && !state.arch) loadArch();
  if (tab === "events") { state.eventsAt = Date.now(); loadEvents(); }
  if (tab === "topology") loadProjectTree();
  if (tab === "deliverables") loadDeliveries(true);
  if (tab === "outbox") loadOutbox(true);
  if (tab === "sysgraph" || tab === "logic") loadRuntime();
  if (tab === "diagnostics") loadDiagnostics();
  if (tab === "agents") loadAgents(!!state.agentsProbe);
  if (tab === "swarm") loadSwarm();
}

// 导航与全局交互
const NAV_MOBILE = window.matchMedia ? matchMedia("(max-width: 860px)") : null;
function syncNav() {
  const nav = $("#nav"), main = $("#main"), toggle = $("#nav-toggle");
  const open = !!(NAV_MOBILE && NAV_MOBILE.matches && nav.classList.contains("open"));
  nav.inert = !!(NAV_MOBILE && NAV_MOBILE.matches && !open);
  main.inert = open;
  toggle.setAttribute("aria-expanded", open ? "true" : "false");
  $("#nav-scrim").classList.toggle("on", open);
}
function openNav() {
  $("#nav").classList.add("open");
  syncNav();
  ($("#nav .nav-item.on") || $("#nav .nav-item") || $("#nav-toggle")).focus();
}
function closeNav(restoreFocus) {
  $("#nav").classList.remove("open");
  syncNav();
  if (restoreFocus && NAV_MOBILE && NAV_MOBILE.matches) $("#nav-toggle").focus();
}
$$(".nav-item").forEach((b) => b.onclick = () => {
  closeNav(true);
  if (!b.dataset.tab) return;
  clearTopicHash();
  setTab(b.dataset.tab);
});
$("#nav-toggle").onclick = () => $("#nav").classList.contains("open") ? closeNav(true) : openNav();
$("#nav-scrim").onclick = () => closeNav(true);
if (NAV_MOBILE && NAV_MOBILE.addEventListener) NAV_MOBILE.addEventListener("change", syncNav);
// 详情页每 5 秒可能整块重绘，「方式」开关只能走委托，并把选择记在 state 里
document.addEventListener("click", (e) => {
  const sb = e.target.closest(".seg button");
  if (sb) requestAnimationFrame(() => segSync(sb.closest(".seg")));
});
$("#ev-filter").onclick = (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.evsrc = b.dataset.src;
  $$("#ev-filter button").forEach((x) => x.classList.toggle("on", x === b));
  renderEvents(state.events);
};
$("#proj-filter").onclick = (e) => {
  const b = e.target.closest("button"); if (!b) return;
  state.projectFilter = b.dataset.f;
  state.scrolledProject = "";
  $$("#proj-filter button").forEach((x) => x.classList.toggle("on", x === b));
  renderProjectList(state.topics || []);
  loadProjectTree();
};
$("#proj-search").oninput = (e) => {
  state.projectQuery = e.target.value;
  state.scrolledProject = "";
  renderProjectList(state.topics || []);
};
$("#dlv-search").oninput = (e) => {
  state.dlvQuery = e.target.value;
  renderDeliveryList();
  ensureDeliverySelection();
};
$("#dlv-tabs").onclick = (e) => {
  const b = e.target.closest("button");
  if (!b || !b.dataset.dt) return;
  state.dlvTab = b.dataset.dt;
  renderDeliveryBody();
};
$("#ob-filter").onclick = (e) => {
  const b = e.target.closest("button");
  if (!b || !b.dataset.bucket) return;
  state.outboxBucket = b.dataset.bucket;
  $$("#ob-filter button").forEach((x) => x.classList.toggle("on", x === b));
  loadOutbox(true);
};
$("#tree-tools").onclick = (e) => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.t === "fold" || b.dataset.t === "unfold") {
    // 收起/展开全部下级单元。收起时跳过根节点——收起根 = 空白画布，
    // 那不是"聚焦"是"关灯"。折叠状态仍归 state.treeCollapsed 单一事实源。
    const c = state.treeCollapsed || (state.treeCollapsed = {});
    if (b.dataset.t === "unfold") {
      state.treeCollapsed = {};
    } else if (state.projectTree) {
      Object.keys(c).forEach((k) => delete c[k]);
      _treeWalk(state.projectTree.tree, (n) => {
        if (n.id !== "root" && (n.children || []).length) c[n.id] = true;
      });
    }
    _saveFold();
    if (state.projectTree) renderProjectTree(state.projectTree);
    return;
  }
  if (b.dataset.z === "fit") state.treeZoom = "fit";
  else if (b.dataset.z === "one") state.treeZoom = 1;
  else {
    const cur = state.treeScale || 1;
    const next = cur + (b.dataset.z === "in" ? 0.15 : -0.15);
    state.treeZoom = Math.round(Math.max(0.4, Math.min(1.8, next)) * 100) / 100;
  }
  if (state.projectTree) renderProjectTree(state.projectTree);
};
function _treeSyncZoomUi() {
  const z = $("#pj-zoom");
  if (z) z.textContent = Math.round((state.treeScale || 1) * 100) + "%";
  const fit = $('#tree-tools [data-z="fit"]');
  if (fit) fit.classList.toggle("on", state.treeZoom === "fit");
  const one = $('#tree-tools [data-z="one"]');
  if (one) one.classList.toggle("on", state.treeZoom === 1);
}
function _treeClearHover() {
  const w = $("#pj-tree"); if (!w) return;
  w.classList.remove("focusing");
  $$(".pt-node,.pt-edge", w).forEach((el) => el.classList.remove("hot", "near"));
}
function _treeHoverNode(id) {
  const w = $("#pj-tree"); if (!w || !id) return;
  w.classList.add("focusing");
  const near = new Set([id]);
  $$(".pt-edge", w).forEach((el) => {
    const hit = el.dataset.src === id || el.dataset.dst === id;
    el.classList.toggle("hot", hit);
    el.classList.remove("near");
    if (hit) { near.add(el.dataset.src); near.add(el.dataset.dst); }
  });
  $$(".pt-node", w).forEach((el) => {
    const nid = el.dataset.node;
    el.classList.toggle("hot", nid === id);
    el.classList.toggle("near", nid !== id && near.has(nid));
  });
}
function _treeHoverEdge(el) {
  const w = $("#pj-tree"); if (!w || !el) return;
  w.classList.add("focusing");
  const s = el.dataset.src, d = el.dataset.dst;
  $$(".pt-edge", w).forEach((x) => {
    x.classList.toggle("hot", x === el);
    x.classList.toggle("near", x !== el && (x.dataset.src === s || x.dataset.dst === s
      || x.dataset.src === d || x.dataset.dst === d));
  });
  $$(".pt-node", w).forEach((n) => {
    n.classList.toggle("hot", n.dataset.node === s || n.dataset.node === d);
    n.classList.remove("near");
  });
}
let treeDrag = null;
const treeEl = $("#pj-tree");
treeEl.addEventListener("click", (e) => {
  const edge = e.target.closest(".pt-edge");
  if (edge) { if (edge.focus) edge.focus({ preventScroll: true }); openTreeEdge(edge.dataset.edge); return; }
  const col = e.target.closest(".pt-col");
  if (col) { toggleTreeNode(col.dataset.node); return; }
  const node = e.target.closest(".pt-node,.pt-sess,.pt-chip");
  if (!node) return;
  if (node.focus) node.focus({ preventScroll: true });
  if (node.dataset.missing === "1") {
    toast(tr("该子容器账本读不到——容器声明了它，但账本缺失。检查 topics 目录一致性。",
      "Child ledger missing. Check topics dir consistency."), "bad");
  } else if (node.dataset.childTopic) selectProject(node.dataset.childTopic);
  else openTreeNode(node.dataset.node);
});
treeEl.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" && e.key !== " ") return;
  const target = e.target.closest(".pt-edge,.pt-node,.pt-col,.pt-sess,.pt-chip");
  if (!target) return;
  e.preventDefault();
  target.dispatchEvent(new MouseEvent("click", { bubbles: true }));
});
treeEl.addEventListener("pointerover", (e) => {
  const n = e.target.closest(".pt-node");
  const ed = e.target.closest(".pt-edge");
  if (n) _treeHoverNode(n.dataset.node);
  else if (ed) _treeHoverEdge(ed);
});
treeEl.addEventListener("pointerleave", _treeClearHover);
treeEl.addEventListener("pointerdown", (e) => {
  if (e.button !== 0 || e.target.closest(".pt-node,.pt-edge")) return;
  treeDrag = { x: e.clientX, y: e.clientY, l: treeEl.scrollLeft, t: treeEl.scrollTop };
  treeEl.classList.add("dragging");
  if (treeEl.setPointerCapture) treeEl.setPointerCapture(e.pointerId);
});
treeEl.addEventListener("pointermove", (e) => {
  if (!treeDrag) return;
  treeEl.scrollLeft = treeDrag.l - (e.clientX - treeDrag.x);
  treeEl.scrollTop = treeDrag.t - (e.clientY - treeDrag.y);
});
const endDrag = () => { treeDrag = null; treeEl.classList.remove("dragging"); };
treeEl.addEventListener("pointerup", endDrag);
treeEl.addEventListener("pointercancel", endDrag);
treeEl.addEventListener("wheel", (e) => {
  if (!(e.ctrlKey || e.metaKey)) return;
  e.preventDefault();
  const svg = treeEl.querySelector("svg");
  if (!svg || !state.treeW) return;
  const cur = state.treeScale || 1;
  const next = Math.round(Math.max(0.4, Math.min(1.8, cur * (1 - e.deltaY * 0.0015))) * 100) / 100;
  if (next === cur) return;
  const rect = treeEl.getBoundingClientRect();
  const ox = e.clientX - rect.left, oy = e.clientY - rect.top;
  const px = (treeEl.scrollLeft + ox) / cur, py = (treeEl.scrollTop + oy) / cur;
  state.treeZoom = next;
  state.treeScale = next;
  svg.style.width = Math.round(state.treeW * next) + "px";
  svg.style.height = Math.round(state.treeH * next) + "px";
  treeEl.scrollLeft = px * next - ox;
  treeEl.scrollTop = py * next - oy;
  _treeSyncZoomUi();
}, { passive: false });
treeEl.addEventListener("dblclick", (e) => {
  if (e.target.closest(".pt-node,.pt-edge")) return;
  state.treeZoom = "fit";
  if (state.projectTree) renderProjectTree(state.projectTree);
});
// ── 术语表：侧栏一个入口，所有页面共用同一口径 ─────────────
const GLOSSARY = $("#glossary");
function openGlossary() {
  if (!GLOSSARY || !GLOSSARY.hidden) return;
  closeNav(true);
  GLOSSARY.hidden = false;
  openOverlay(GLOSSARY, $("#glossary-close"));
  requestAnimationFrame(() => GLOSSARY.classList.add("on"));
}
function closeGlossary() {
  if (!GLOSSARY || GLOSSARY.hidden) return;
  GLOSSARY.classList.remove("on");
  closeOverlay(GLOSSARY);
  setTimeout(() => { GLOSSARY.hidden = true; }, 180);
}
$("#glossary-open").onclick = openGlossary;
$("#glossary-close").onclick = closeGlossary;
GLOSSARY.onclick = (e) => { if (e.target === GLOSSARY) closeGlossary(); };

$("#cmd-open").onclick = openPalette;
$("#palette").onclick = (e) => { if (e.target.id === "palette") closePalette(); };
$("#palette-q").oninput = (e) => renderPalette(e.target.value);
$("#palette-q").onkeydown = (e) => {
  if (e.key === "ArrowDown") { e.preventDefault(); _paletteMark(PALETTE.idx + 1); }
  else if (e.key === "ArrowUp") { e.preventDefault(); _paletteMark(PALETTE.idx - 1); }
  else if (e.key === "Enter") { e.preventDefault(); paletteRun(PALETTE.idx); }
  else if (e.key === "Escape") { e.preventDefault(); closePalette(); }
};
$("#palette-list").onclick = (e) => {
  const b = e.target.closest(".palette-item");
  if (b) paletteRun(Number(b.dataset.i));
};
document.addEventListener("click", async (e) => {
  const b = e.target.closest(".chat-copy");
  if (!b) return;
  const msg = b.closest(".chat-msg");
  const body = msg && msg.querySelector(".chat-body");
  if (!body) return;
  const text = body.textContent || "";
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch (err) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, ta.value.length);
    try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
    ta.remove();
  }
  b.textContent = ok ? "已复制" : "复制失败";
  setTimeout(() => { b.textContent = "复制"; }, 1300);
});
$("#drw-tabs").onclick = (e) => {
  const b = e.target.closest("button"); if (!b) return;
  if (state.projectSel && state.projectSel.type === "quad") {
    const uid = state.projectSel.node.unit_id;
    saveQuadDraft(uid);
    captureQuadScroll(uid);
  }
  state.treeTab = b.dataset.t;
  if (state.projectSel) renderTreeDrawer();
  if (state.projectSel && state.projectSel.type === "quad")
    restoreQuadDraft(state.projectSel.node.unit_id);
};
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && String(e.key).toLowerCase() === "k") {
    e.preventDefault();
    openPalette();
    return;
  }
  if (e.key === "Escape") {
    if (NAV_MOBILE && NAV_MOBILE.matches && $("#nav").classList.contains("open")) { closeNav(true); return; }
    if (!GLOSSARY.hidden) { closeGlossary(); return; }
    if (!$("#palette").hidden) { closePalette(); return; }
    if ($("#tree-drawer").classList.contains("on")) closeTreeDrawer();
  }
  if (e.key === "/" && state.tab === "topology" && !e.metaKey && !e.ctrlKey && !e.altKey) {
    const tag = (document.activeElement && document.activeElement.tagName) || "";
    if (!/^(INPUT|TEXTAREA|SELECT)$/.test(tag)) {
      e.preventDefault();
      $("#proj-search").focus();
    }
  }
});
$("#lang-seg").onclick = (e) => { const b = e.target.closest("button"); if (b) setLang(b.dataset.lang, true); };
// 深链联动：后退/前进改了 #p= → 切到那个项目（同值自幂等，不会成环）。
window.addEventListener("hashchange", () => {
  const m = (location.hash || "").match(/^#p=(.+)$/);
  if (m && state.tab === "topology") {
    const want = safeDecode(m[1]);
    if (want && want !== state.project && (state.topics || []).some((t) => t.name === want)) {
      selectProject(want);
    }
  }
});
$("#theme-seg").onclick = (e) => { const b = e.target.closest("button"); if (b) applyTheme(b.dataset.theme, true); };
if (MQ_LIGHT && MQ_LIGHT.addEventListener)
  MQ_LIGHT.addEventListener("change", () => { if (document.documentElement.dataset.pref === "auto") applyTheme("auto", true); });
$("#btn-new").onclick = async () => {
  const goal = await sheet({ title: "提交新目标",
    desc: "人提交的目标是最高优先级（P0）：系统会先暂停其他在飞工作流，处理完它再继续。写清楚要做什么、做到什么程度算完成。",
    input: true, ok: "提交",
    placeholder: "例如：给 agent-stack 加一个系统健康摘要命令，输出内存、磁盘和服务状态，并补上单元测试。" });
  if (goal) act({ action: "submit", goal, origin: "human" });
};
const MAIN = $("#main");
MAIN.addEventListener("scroll", () => $("#toolbar").classList.toggle("scrolled", MAIN.scrollTop > 8), { passive: true });
window.addEventListener("resize", () => { syncNav(); syncSegs(); });
// 静态卡片进入视口才浮现；数据卡片的入场走 #ov-cards 的 settled 编排
const REVEAL = "IntersectionObserver" in window ? new IntersectionObserver((es) => es.forEach((en) => {
  if (en.isIntersecting) { en.target.classList.add("in"); REVEAL.unobserve(en.target); }
}), { rootMargin: "0px 0px -6% 0px" }) : null;
$$(".reveal").forEach((el) => REVEAL ? REVEAL.observe(el) : el.classList.add("in"));

// 深链：#topic=name / ?tab=logic&topic=name / #tab=sysgraph
// 浏览器地址栏是用户可任意编辑的输入：非法编码、控制字符、超长值、
// 原型键名（?tab=constructor）一律当作没给，不抛错、不切到不存在的页。
const hasOwn = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
function fromHash() {
  let sp;
  try { sp = new URLSearchParams(location.search || ""); }
  catch (e) { sp = new URLSearchParams(""); }
  const hash = String(location.hash || "");
  const htab = /^#tab=([a-zA-Z_]+)$/.exec(hash);
  const clean = (key) => {
    const v = sp.get(key);
    if (v == null) return "";
    const s = String(v).trim();
    if (!s || s.length > 200 || /[\u0000-\u001f\u007f]/.test(s)) return "";
    return s;
  };
  const tab = String(sp.get("tab") || (htab ? htab[1] : "") || "").trim();
  const qtopic = clean("topic");
  const qphaseRaw = clean("phase");
  const qphase = qphaseRaw && qphaseRaw.split(",").every((p) => hasOwn(PHASE_CN, p)) ? qphaseRaw : "";
  const qproject = clean("project");
  const qnode = clean("node");
  const qedge = clean("edge");
  const qdrw = clean("drw");
  if (qtopic) state.logicTopic = qtopic;
  if (qphase) state.topicFilter = qphase;
  if (qproject) state.project = qproject;
  if (qnode) state.pendingNode = qnode;
  if (qedge) state.pendingEdge = qedge;
  if (qdrw) state.pendingTreeTab = qdrw;
  if (tab && hasOwn(TAB_CN, tab)) setTab(tab);
  if (!tab || tab === "topics") {
    const m = /^#topic=(.+)$/.exec(hash);
    if (m) {
      const name = safeDecode(m[1]);
      if (name) openTopic(name);
    }
  }
}

// ═══════════════════════════════════════════════════════════
// 英文层：只翻译「界面文案」，不碰用户数据
// ═══════════════════════════════════════════════════════════
// 做法：渲染完成后按文本节点做精确词表匹配；带变量的句子走少量规则。
// 用户输入（topic 名、目标、消息正文）不会命中完整词表，保持原文。
const I18N_EN = {
  // 导航 / 页面
  "总览": "Overview", "项目": "Projects", "交付物": "Deliverables",
  "全部主题": "All themes", "事件": "Events",
  "运行逻辑": "Workflow", "运行时架构": "Runtime", "代码分层": "Codebase",
  "设置": "Settings", "主题": "Themes",
  "观察": "Observe", "实时": "Live", "实时拓扑": "Live topology",
  "观测台": "Observatory",
  "理解": "Understand", "操作": "Operate", "术语表": "Glossary",
  "入口": "Entry points", "控制台": "Console", "控制台 · agent-stack": "Console · agent-stack",
  "快速搜索": "Quick search", "快速搜索与跳转": "Quick search & jump", "搜索": "Search",
  "主导航": "Main navigation", "打开导航": "Open navigation",
  "刷新数据": "Refresh", "立即拉取最新状态": "Refresh now",
  "连接中": "Connecting", "断线": "Disconnected", "实时": "Live",
  "自动": "Auto", "浅色": "Light", "深色": "Dark",
  // 通用动作
  "提交": "Submit", "取消": "Cancel", "确定": "Confirm", "终止": "Terminate",
  "暂停": "Pause", "恢复": "Resume", "放回": "Return", "提前": "Prioritize",
  "复原": "Restore", "关闭": "Close", "切换": "Toggle", "发送": "Send",
  "复制": "Copy", "已复制": "Copied", "复制失败": "Copy failed", "保存": "Save",
  "查看": "View", "查看待办": "View tasks", "全部": "All", "全部主题": "All themes",
  "全部事件": "All events", "选择一个项目": "Select a project",
  "选择左侧项目": "Select a project on the left", "搜索项目": "Search projects",
  "搜索项目或目标": "Search projects or goals",
  "搜索页面、项目或动作": "Search pages, projects or actions",
  "搜索页面、项目或动作…": "Search pages, projects or actions…",
  "↑↓ 选择": "↑↓ select", "↵ 打开": "↵ open", "esc 关闭": "esc close",
  "Ctrl / ⌘ + Enter 提交": "Ctrl / ⌘ + Enter to submit",
  // 总览
  "在推进的主题": "Themes in motion", "并行工作流": "Parallel workstreams",
  "人提交的主题": "Human-submitted", "今日模型调用": "Model calls today",
  "正在流水线上": "On the pipeline", "各自一个 git worktree": "One git worktree each",
  "P0 · 最高优先": "P0 · top priority", "在飞主题": "Active themes",
  "最近事件": "Recent events", "最近 8 条": "Latest 8",
  "按优先级 · 点一行进入项目": "By priority · click a row to open the project",
  "待审批的外部联系": "External contacts awaiting approval",
  "批准前不会发送 · 绑定正文与收件人": "Not sent before approval · body and recipients are bound",
  "战略提案": "Strategy proposals",
  "系统空闲时自己提出 · 立项才开工": "Proposed when idle · work starts only after approval",
  "系统状态、待办与在飞主题": "System status, human tasks, and active themes",
  "正在读取系统状态…": "Reading system state…",
  "待你处理": "Needs your attention", "设备": "Device",
  "交付质量": "Delivery quality", "暂无基线": "No baseline",
  "一次通过率": "First-pass rate",
  "一次通过率 —— 上游稳定性与流程正确性的合成读数，是系统的北极星指标。": "First-pass rate — a combined read on upstream stability and process correctness; the North Star metric of the system.",
  "跳过续做占比": "Skip-continue share", "已闭环": "Closed",
  "中位耗时": "Median duration", "中位轮数": "Median rounds", "小时": "h",
  "可用内存": "Available memory", "磁盘可用": "Disk free",
  "失败单元": "Failed units", "无": "None", "空": "Empty", "没有": "Nothing",
  "件": " items", "个": "", "条": "", "次": "",
  "图数据不可用": "Graph data unavailable", "没有事件": "No events",
  "没有项目": "No projects", "还没有事件": "No events yet",
  "还没有改动": "No changes yet", "还没有记录": "No records yet",
  "还没有项目": "No projects yet",
  "提交一个目标或等自主立项": "Submit a goal or wait for autonomous initiation",
  "读不到 systemd 服务列表": "systemd services unavailable",
  "读不到": "Unavailable", "未知": "Unknown",
  "一切运行正常": "Everything is healthy",
  "查看隔离主题": "View quarantined themes", "动作": "Actions",
  "来源": "Source", "更新": "Updated", "进度": "Progress", "阶段": "Phase",
  "当前": "Current", "完成": "Done", "已结束": "Closed",
  "待处理": "Needs attention", "在跑": "Live", "全部成功": "All succeeded",
  "阻塞 / 返工": "Blocked / rework", "审查": "Review", "等待": "Waiting",
  "程序触发": "Program-triggered", "自主": "Autonomy",
  "外部 Hermes": "External Hermes", "管理者": "Manager", "探索者": "Explorer",
  "规划者": "Planner", "执行者": "Executor", "子规划者": "Sub-planner",
  "检查者": "Checker", "汇总者": "Assembler", "终审检查者": "Final checker",
  "控制面": "Control plane", "自主线": "Autonomy line", "程序": "Program",
  "人": "Human", "人 · 控制台": "Human · console", "外部来源": "External",
  // 主题表 / 详情
  "目标": "Goal", "运行图": "Execution graph", "工作流": "Workflows",
  "回放拓扑": "Replay topology", "时间线": "Timeline", "交付报告": "Delivery report",
  "工作区文件": "Workspace files", "人工介入": "Human intervention",
  "介入流水": "Intervention log", "会话": "Sessions", "创建于": "Created",
  "项目 ›": "Project ›", "还没有汇总报告": "No delivery report yet",
  "点一条看对话记录": "click one to read the transcript",
  "选范围 → 写一句纠正": "Choose scope → write a correction",
  "作用范围": "Scope", "规划（打回规划者）": "Planning (send back to planner)",
  "某个部分（打回执行者）": "A part (send back to executor)",
  "汇总（打回汇总者）": "Assembly (send back to assembler)",
  "终审（打回汇总者重拼）": "Final review (send back to assembler)",
  "只补一句话（不换阶段）": "Note only (no phase change)", "哪一部分": "Which part",
  "方式": "Mode", "重跑（换阶段 + 清轮数）": "Re-run (advance phase + clear rounds)",
  "只补话": "Note only", "纠正内容": "Correction",
  "例如：不要按阶段拆，按前后端两个部分并行；接口签名必须沿用现有 get_user(id)。": "e.g. Don't split by phase; run frontend and backend as two parallel parts; keep the existing get_user(id) signature.",
  "提交介入": "Submit intervention",
  "在下一个步骤边界生效，全程留痕": "Takes effect at the next step boundary; fully audited",
  "重跑会清空目标阶段的失败轮数；只打回指定的部分，其他部分的成果保留。": "Re-run clears failed rounds for the target phase; only the specified part is sent back, other results are kept.",
  "送达": "Delivered", "拒": "Rejected", "已送达": "Delivered",
  "已应用待送达": "Applied, awaiting delivery", "待处理": "Pending",
  "拒：": "Rejected:", "创建于 ": "Created ",
  "目标": "Goal", "全部主题": "All themes", "主题总数": "Total themes",
  "P0 · 会抢占低优先": "P0 · preempts lower priority",
  "人提交 · P0 最高优先": "Human-submitted · P0 top priority",
  "自动已尽力 · 上升": "Auto exhausted · escalated",
  "程序降级": "Program downgrade", "改这一部分": "Edit this part",
  "写集：": "Write set: ", "提交新目标": "Submit new goal",
  "在项目中打开 ›": "Open in project ›",
  "节点、会话、证据与介入都在那边": "Nodes, sessions, evidence, and interventions live there",
  // 项目树 / 抽屉
  "真实拓扑树": "Real topology", "阶段轨 · 参考": "Phase rail · reference",
  "真实树按项目账本生长": "The real tree grows from the project ledger",
  "只标出哪些阶段有账本、走过/未走。真实树里只画 agent；跨分支的汇总、依赖、返工用虚线标出。": "Marks which phases have ledger entries, walked or not. The real tree only draws agents; cross-branch assembly, dependencies, and rework are dashed.",
  "适应": "Fit", "实际大小": "Actual size", "缩小": "Zoom out", "放大": "Zoom in",
  "等待": "Waiting", "阻塞 / 返工": "Blocked / rework",
  "检查者折叠在 agent 节点底部 · 点检查者行看审查会话": "Checker is folded into the agent node footer · click the checker row for its review session",
  "实线 派发/收口 · 虚线 审查 · 红线 返工 · 青线 依赖": "Solid dispatch/close-out · dashed review · red rework · teal dependency",
  "总线 ×N = 同一语义多条边合并；点分支看单条交接": "Bus ×N = same-semantic edges merged; click a branch for one handoff",
  "点 agent 看会话 · 点底部检查者行看审查 · 点连线看交接": "Click an agent for its session · click the checker row for review · click a link for the handoff",
  "节点详情与会话": "Node details & sessions", "节点": "Node", "边": "Edge",
  "对话": "Conversation", "交接": "Handoff", "事件与证据": "Events & evidence",
  "介入记录": "Interventions", "类型": "Type", "状态": "Status",
  "方向": "Direction", "审查判位": "Review gate", "模型": "Model",
  "部分": "Part", "默认介入": "Default intervention", "写集": "Write set",
  "依赖": "Dependencies", "验收命令": "Verify commands", "证据": "Evidence",
  "最近缺陷": "Recent defects", "点开检查者详情": "Open checker details",
  "详情 ›": "Details ›", "没有可读对话": "No readable conversation",
  "这个 agent 目前没有会话消息或审查事件；可以在底部直接输入提示词介入。": "This agent has no session messages or review events yet; use the composer below to intervene.",
  "读取会话记录…": "Reading session…", "加载对话…": "Loading conversation…",
  "无独立会话槽": "No dedicated session slot", "无 agent 记录": "no agent record",
  "只显示审查事件 / 人介入": "Only review events / human interventions are shown",
  "切换历史会话": "Switch historical session",
  "发给": "To", "某个部分": "A part", "规划": "Planning", "汇总": "Assembly",
  "终审": "Final review", "只补一句话": "Note only", "重跑": "Re-run",
  "下一步边界生效": "Takes effect at the next step boundary",
  "发送": "Send", "提示词不能为空": "Prompt cannot be empty",
  "没有可读对话": "No readable conversation",
  "新介入用「对话」底部输入框；这里是已经提交的记录。": "Submit new interventions in the composer under Conversation; records already submitted appear here.",
  "还没有介入记录": "No intervention records yet",
  "在「对话」底部输入一句话，下一步边界生效。": "Write a message at the bottom of Conversation; it takes effect at the next step boundary.",
  "被拒绝": "Rejected", "待下一步": "Pending next step", "被拒绝：": "Rejected:",
  "检查者已折叠": "Checker folded",
  "这条边只保留交接与审查记录；两端完整会话在各自 agent 节点里。": "This link only keeps the handoff and review record; full conversations live under each agent node.",
  "打开上游会话": "Open upstream session", "打开下游会话": "Open downstream session",
  "最近判位": "Latest verdict", "审查次数": "Reviews", "最近审查": "Latest review",
  "缺陷": "Defects", "通过": "Passed", "不通过": "Failed", "待审查": "Pending",
  "执行判位账本": "Execution verdict ledger", "账本": "Ledger",
  "状态：": "Status: ", "轮数：": "Rounds: ", "证据：": "Evidence: ",
  "最近缺陷：": "Recent defects: ", "本项目": "This project",
  // 逻辑页
  "阶段轨、调用顺序与循环预算": "Phase rail, call order, and loop budgets",
  "一条目标从提交到交付的真实路径：经过哪些阶段、由谁执行、谁独立裁决。右侧显示所选主题此刻停在哪一步。": "The real path of a goal from submission to delivery: which phases it passes, who executes, and who judges independently. The right side shows where the selected theme stands now.",
  "参考用。项目实际分支以项目页为准；数字是全局阶段计数，不是在跑轮数。": "Reference only. Actual branches live on the Projects page; numbers are global phase counts, not active rounds.",
  "真实调用顺序": "Real call order", "程序 → 角色 → 程序 → 检查者": "Program → role → program → checker",
  "循环与预算": "Loops & budgets",
  "每个阶段一个 checker；根节点 F1 是唯一交付前终审。所有数字是此刻生效的面板值，不是出厂值。": "The inner review loop is shared by discovery, planning, execution, and assembly; the outer final-review round trip is driven by the runner. Numbers are live panel values, not defaults.",
  "此刻位置": "Current position", "选择主题": "Select theme",
  "没有在飞主题": "No active themes",
  "没有选中主题。系统此刻空闲，或所有目标都已结束。": "No theme selected. The system is idle or all goals have finished.",
  "正在读取当前进度…": "Reading current progress…",
  "工作流": "Workflows", "阶段轮数": "Phase rounds", "会话槽": "Sessions",
  "审查环": "Review loops", "下一步": "Next", "暂无": "None",
  "暂无轮数记录": "No round records", "等待状态更新": "Waiting for state update",
  "阶段进度": "Phase progress", "隔离原因：": "Quarantine reason: ",
  "账本未记录": "not recorded",
  "不占队列，人工明确重试才会回到流程。": "Does not occupy the queue; only an explicit human retry returns it to the flow.",
  "已交付": "Delivered", "人工终止": "Manually terminated", "失败于": "Failed at",
  "原因：": "Reason: ", "停在": "Stopped at", "当前空闲": "Idle now",
  "当前：": "Current: ", "选中：": "Selected: ",
  // 设置
  "快速预设": "Quick presets",
  "统一控制面板。每一项改动立即保存、逐项校验，下一轮循环生效；整组预设里只要有一项非法，就整体不动。": "A single control panel. Every change is saved immediately and validated item by item for the next cycle; if any item in a preset is invalid, the whole group stays unchanged.",
  "预算、节律与自主开关。每项改动立即保存，下一轮循环生效；预设整组生效，任一项非法则整组不动。": "Budgets, cadence, and autonomy switches. Every change is saved immediately for the next cycle; presets apply as a group, and any invalid item leaves the group untouched.",
  "最近改动": "Recent changes", "只影响当前浏览器": "Affects this browser only",
  "当前预设：": "Current preset: ",
  // 事件
  "所有来源的事件流，最新的在上面：主题推进、自主探索、设置改动。": "Event stream from all sources, newest first: theme progress, autonomous exploration, settings changes.",
  "系统做过什么：主题推进、自主探索、设置改动，最新在前。": "What the system did: theme progress, autonomous exploration, and settings changes, newest first.",
  // 架构
  "代码分层，只许向下依赖。加一个角色 = 1 个文件 + 1 个枚举 + 1 段提示词；任何一条反向 import 都会被架构测试判红。": "Layered code with downward-only dependencies. Adding a role = 1 file + 1 enum + 1 prompt; any reverse import fails the architecture test.",
  "代码的依赖方向：只许向下 import。加一个角色 = 一个文件 + 一个枚举 + 一段提示词；反向依赖由架构测试判红。": "The dependency direction: imports point downward only. Adding a role = one file + one enum + one prompt; reverse dependencies fail the architecture test.",
  "分层": "Layers", "角色": "Roles", "入口": "Entry points",
  "层间依赖": "Layer dependencies", "真实 import 计数": "actual import counts",
  "按依赖方向排列": "Ordered by dependency direction", "文件": "files", "行": "lines",
  "从入口到交付的真实运行时链路：控制面派发、角色执行、检查者独立裁决，所有模型调用经本地网关，所有状态由程序落权。": "The real runtime path from intake to delivery: control-plane dispatch, role execution, independent checker verdicts, all model calls through the local gateway, and all state committed by programs.",
  "系统由哪些进程、端口与通道组成：控制面派发、角色执行、检查者独立裁决，所有模型调用经本地网关。": "The processes, ports, and channels the system is made of: control-plane dispatch, role execution, independent checker verdicts, and all model calls through the local gateway.",
  "亮边 = 此刻真有活动；橙色虚线 = 审查/缺陷回流；青色点线 = 状态与数据写入。端口与单元为 2026-11-11 勘察事实。": "Bright edges = live activity now; orange dashed = review/defect return; teal dotted = state/data writes. Ports and units are survey facts as of 2026-11-11.",
  "亮边 = 此刻真有活动；橙色虚线 = 审查/缺陷回流；青色点线 = 状态与数据写入。端口与单元来自最近一次实际勘察。": "Bright edges = live activity now; orange dashed = review/defect return; teal dotted = state/data writes. Ports and units come from the latest actual survey.",
  "生产与判断分离 · 控制面落权 · 失败不伪造交付 · 人保留控制权": "Production is separated from judgment · control-plane commits · failures are never faked as delivery · humans keep control",
  "代码分层 ›": "Code layers ›",
  "检查者独立判位": "Independent checker verdict",
  "材料 → 检查 → 缺陷回流 · 经程序，不直连": "Material → review → defect return · via program, not direct",
  "排除生产者模型家族": "Exclude producer model family",
  "派发 material / 收回 result（唯一通道）": "Dispatch material / collect result (only channel)",
  "共享账本 / 独立 systemd 单元": "Shared ledger / isolated systemd units",
  "intake 统一受理 · 幂等 / 优先级 · 建根 Unit(INIT)": "Unified intake · idempotency / priority · create root Unit (INIT)",
  "P0 · 人和外部同档": "P0 · humans and external are equal", "P3 · 自主": "P3 · autonomous",
  "所有模型请求 / 消息 / 外部提交 / 状态写入": "All model requests / messages / external submissions / state writes",
  "01 · 入口 INPUT": "01 · INPUT",
  "02 · 控制面 CONTROL PLANE · 程序落权，串行推进一个 topic": "02 · CONTROL PLANE · programs commit state, one topic at a time",
  "03 · 角色 AGENTS · 经控制面派发与收件，不直接互调": "03 · AGENTS · dispatched and received via the control plane, never direct calls",
  "04 · 执行与证据 EXECUTION · 项目级工作区 + 临时分支乐观并发，验绿才合入": "04 · EXECUTION · project workspace + optimistic temp branches, only green changes land",
  "05 · 网关与持久化 GATEWAYS / STORE": "05 · GATEWAYS / STORE",
  "模型网关 · 唯一出网": "Model gateway · single egress", "项目工作区 + 临时 worktree": "Project workspace + temp worktree",
  "agent 消息网关": "Agent message gateway",
  "外部 Hermes 接入": "External Hermes access", "外部接入 · Hermes / HTTP": "External access · Hermes / HTTP",
  "外部 Hermes / API": "External Hermes / API",
  "Git worktree 隔离": "Git worktree isolation",
  "程序验收": "Program verification", "交付报告 / Outbox": "Delivery report / Outbox",
  "Hermes 会话 / 交接": "Hermes sessions / handoff", "会话壳 / 交接": "Session shell / handoff",
  "持久化账本": "Persistent ledger", "租约 / 急停": "Lease / kill switch",
  "推进器": "Engine", "心跳": "heartbeat", "无人": "none",
  "是": "Yes", "否": "No", "开": "On", "关": "Off", "停": "Stop",
  "推进器已急停": "Engine is stopped",
  "推进器不再推进任何主题，解除急停后才会继续。": "The engine will not advance any theme until the kill switch is cleared.",
  "账号": "Account", "本机": "local",
  "子代理": "subagent", "主代理": "main agent",
  "未运行": "Not running", "启动中": "Starting", "运行中": "Running",
  "待命": "Standby", "已提交": "Submitted", "已刷新": "Refreshed",
  "未提交": "Not submitted", "提交中": "Submitting", "提交中…": "Submitting…",
  "已提交 · 下一步生效": "Submitted · takes effect next step",
  "已提交 · 下一步边界生效": "Submitted · takes effect at the next step boundary",
  "失败": "Failed", "成功": "Succeeded", "结束": "Closed",
  "跳过": "Skipped", "取消": "Cancelled", "已取消": "Cancelled",
  "验收中": "Verifying", "审查中": "Reviewing", "返工中": "Reworking",
  "推进中": "Running", "进行中": "Active", "已计划": "Planned",
  "已落地": "Landed", "已发布": "Released", "已派发": "Dispatched",
  "已标记": "Tagged", "收到": "Received", "探索": "Discovery",
  "尚未分析": "Not analyzed", "已隔离": "Quarantined",
  "尚未分解": "Not yet decomposed",
  "这条项目没有 agent 会话/工作流": "This project has no agent sessions/workflows",
  "执行": "Execution", "合并": "Merge", "v2 遗留": "v2 legacy",
  "隔离": "Quarantined", "暂停": "Paused", "停滞": "Stalled",
  "阻塞": "Blocked", "已隔离，需人工明确重试": "Quarantined; requires an explicit human retry",
  "已隔离：不占队列，人工明确重试才回到流程": "Quarantined: not queued; an explicit human retry is required",
  "已判死，等待重试或人工放回": "Failed; waiting for retry or a human return to queue",
  "已暂停，等待人工或冷却恢复": "Paused; waiting for a human or cooldown recovery",
  "等待下一跳": "Waiting for the next hop",
  "推进器按状态机继续推进": "The engine will continue via the state machine",
  "判死 / 隔离": "Failed / quarantined", "停": "Stopped",
  "排队": "Queued", "在飞": "Active", "提议": "Proposals",
  "记账轮次": "Recorded rounds", "外层次数": "Outer rounds",
  "内层审查环": "Inner review loop", "阶段外层预算": "Outer phase budget",
  "本地网关": "local gateway", "自动": "Auto"
};

// 追加一批高频短语（chat 气泡、工具、空态、按钮）
Object.assign(I18N_EN, {
  "复制这条消息": "Copy this message", "复制内容": "Copy content",
  "点击展开/收起": "Click to expand/collapse", "点击展开": "Click to expand",
  "工具结果": "Tool result", "审查事件": "Review event", "账本判位": "Ledger verdict",
  "执行判位账本": "Execution verdict ledger", "会话": "Sessions",
  "（语音朗读消息）": "(voice message)", "（语音朗读消息，已折叠）": "(voice message, collapsed)",
  "读取会话记录…": "Reading session…", "没有匹配项": "No matches",
  "没有匹配的项目": "No matching projects", "这个筛选下没有项目": "No projects in this filter",
  "这个筛选下没有任务": "No tasks in this filter", "换一个筛选看看": "Try another filter",
  "还没有项目": "No projects yet", "提交一个目标或等自主立项": "Submit a goal or wait for autonomous initiation",
  "正在读取系统状态…": "Reading system state…", "当前处于": "Currently in",
  "不在主流程上": "off the main flow", "当前阶段": "Current phase",
  "账本轮数": "Ledger rounds", "外层次数": "Outer rounds", "记账轮次": "Recorded rounds",
  "内层审查环": "Inner review loop", "阶段外层预算": "Outer phase budget",
  "预算 / 返工 / 恢复 / 租约 / 急停": "Budget / rework / recovery / lease / kill switch",
  "预算、节律与自主开关": "Budget, cadence, and autonomy switches",
  "探索 / 规划 / 执行 / 汇总 / 终审各能跑几班": "How many rounds discovery / planning / execution / assembly / final review can run",
  "探索 / 规划 / 执行 / 汇总共用：生产 → 检查 → 返工 → 再判": "Shared by discovery / planning / execution / assembly: produce → review → rework → re-judge",
  "维护节律 / 供给学习": "Maintenance cadence / supply learning",
  "到期维护由 due 表派发；供给学习每 6h 重学模型排序": "Due maintenance is dispatched by the due table; supply learning re-ranks models every 6h",
  "跨引擎 flock 租约：拿不到就退出，不会两个循环抢同一批 topic": "Cross-engine flock lease: exit if unavailable, so two loops never take the same batch",
  "连续不可用后暂停，冷却 分钟恢复；停止不记故障": "Pauses after repeated unavailability, resumes after cooldown; a stop is not a failure",
  "文件队列 + inotify 投递": "File queue + inotify delivery",
  "事件驱动看门狗：进程退出、心跳停止、配置变化、磁盘不足、网关不可达": "Event-driven watchdog: process exit, heartbeat stop, config change, low disk, unreachable gateway",
  "进程 / 心跳 / 磁盘 / 网关": "Process / heartbeat / disk / gateway",
  "独立 systemd 单元；主线有 P0–P2 在跑就跳过，不阻塞推进器": "Isolated systemd units; skipped while P0–P2 work runs, never blocking the engine",
  "HTTP 层、apps 数据层、HTML 分离；动作有令牌与同源校验": "HTTP layer, apps data layer, and HTML are separate; actions require a token and same-origin checks",
  "Topic 状态机 · 优先级队列 · 分波调度": "Topic state machine · priority queue · wave scheduling",
  "Quad 引擎 · Topic / Unit 九态 · 递归拆分": "Quad engine · Topic / Unit nine states · recursive split",
  "C1/C2/E1/C3/C4 · 根 F1 终审 · 容量准入": "C1/C2/E1/C3/C4 · root F1 final review · capacity admission",
  "scripts/flow.py → flow/engine_router.step → flow/quad_runner（engine_version=quad_step_v1）；经典十相位机已删，一次推一个可运行 Unit": "scripts/flow.py → flow/engine_router.step → flow/quad_runner (engine_version=quad_step_v1); the classic ten-phase machine is gone, one runnable unit per pass",
  "agent 间消息旁路；service 一轮处理完即退出，由 agent-bridge.path 唤醒": "Agent message bypass; the service exits after one pass and is woken by agent-bridge.path",
  "inotify → agent-bridge → 会话": "inotify → agent-bridge → session",
  "message_queue/<agent> 文件队列": "message_queue/<agent> file queue",
  "旁路：不改变流程状态": "Bypass: does not change flow state",
  "按 kind 选模 / 冷却 / 租约 / 供给学习": "Pick model by kind / cooldown / lease / supply learning",
  "租约避免并发撞同一候选；审查跨家族": "Leases prevent concurrent hits on the same candidate; reviews cross model families",
  "所有模型请求只走本地统一出口；账本只覆盖本机可见范围，不是厂商完整账单": "All model requests leave through the single local egress; the ledger covers only what this host can see, not the full vendor bill",
  "独立 systemd 单元；主线有 P0–P2 在跑就跳过，不阻塞推进器": "Isolated systemd units; skipped while P0–P2 work runs, never blocking the engine",
  "Git worktree 隔离": "Git worktree isolation", "程序验收": "Program verification",
  "交付报告 / Outbox": "Delivery report / Outbox", "Hermes 会话 / 交接": "Hermes sessions / handoff",
  "持久化账本": "Persistent ledger", "租约 / 急停": "Lease / kill switch",
  "生产与判断分离 · 控制面落权 · 失败不伪造交付 · 人保留控制权": "Production is separated from judgment · control-plane commits · failures are never faked as delivery · humans keep control",
  "谁把材料交给谁": "Who hands what to whom", "本边审查与交接": "Review & handoff on this link",
  "完整会话在两端节点": "full sessions live under the endpoint nodes",
  "项目": "Projects", "交付物": "Deliverables", "读取交付物…": "Reading deliverables…",
  "读不到交付物：": "Cannot read deliverables: ",
  "← 左右滑动 →": "← swipe →", "← 可左右/上下滑动 →": "← swipe horizontally / vertically →",
  "← 左右滑动查看完整架构 →": "← swipe to see the full architecture →",
  "按优先级 · 点一行进入项目 ·": "By priority · click a row to open the project ·",
  "最近 8 条 ·": "Latest 8 ·",
  "内存占用": "Memory", "温度": "Temp",
  "全部主题 ›": "All themes ›", "全部事件 ›": "All events ›",
  "按优先级 · 点一行进入项目 · ": "By priority · click a row to open the project · ",
  "最近 8 条 · ": "Latest 8 · ",
  "↑ 提前": "↑ Prioritize",
  "checker · 规划": "checker · planning", "checker · 汇总": "checker · assembly",
  "checker · 终审": "checker · final review", "checker · 发现": "checker · discovery",
  "没有需要你的事": "Nothing needs you", "系统在自己推进": "The system is advancing on its own",
  "系统接下的每一个目标。点一行进入项目树（会话、介入与拓扑都在那边）；P0 可提前到队首，失败/隔离可放回流程。": "Every goal the system has accepted. Click a row to open the project page (sessions, interventions, and topology live there); P0 can be moved to the front, and failed/quarantined themes can be returned to the flow.",
  "所有目标的总账：阶段、来源、进度与最近事件。点一行进入项目页；P0 可提前，失败或隔离可放回流程。": "The ledger of every goal: phase, source, progress, and latest event. Click a row to open the project page; P0 can be moved forward, and failed or quarantined themes can be returned to the flow.",
  "每个项目一棵真实 agent 拓扑树：节点是 planner / explorer / executor / checker / assembler 等具体 agent，边是派发、提交审查、返工、依赖与汇总。检查者折叠在所属 agent 节点底部——点那一行进入审查会话。阶段轨只做参考。": "One real agent topology per project: nodes are concrete agents such as planner / explorer / executor / checker / assembler, and edges are dispatch, review submission, rework, dependency, and assembly. The checker is folded into the footer of the agent it reviews — click that row to open its review session. The phase rail is reference only.",
  "每个目标一棵树：谁在做、做到哪、卡在谁那里。点节点看会话与证据，点连线看交接；检查者折在所属 agent 节点底部。": "One tree per goal: who is working, how far it got, and who is blocked. Click a node for sessions and evidence, a link for the handoff; the checker is folded into the footer of its agent node.",
  "系统接下的每一个目标。点开可以看运行图和会话；对哪一步不满意，写一句纠正，系统会带着这句话重跑受影响的部分。": "Every goal the system has accepted. Open one to see its graph and sessions; if a step is unsatisfactory, write a correction and the affected parts re-run with it.",
  "点击切换并立即保存": "Toggle and save immediately",
  "本页 · 只读账本 + 令牌": "This page · read-only ledger + token",
  "只影响当前浏览器": "Affects this browser only"
});

// 术语表：词条与释义（侧栏入口，所有页面同一口径；与 console.html 的 dl 逐条对齐）
Object.assign(I18N_EN, {
  "术语": "Glossary",
  "术语表": "Glossary",
  "一个被受理的目标，从提交到交付的完整账本；由根 Unit 递归拆分和执行。":
    "An accepted goal and its full ledger from submission to delivery; split and executed recursively by a root unit.",
  "递归单元式执行者：每个 Unit 有自己的契约、预算与检查，可拆子 Unit 再汇合；九态 INIT → MICRO_PLANNING → EXPLORING → AGGREGATING → MACRO_PLANNING → EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED。":
    "A recursive unit of execution: each unit has its own contract, budget and checks, and may split into child units and converge again. Nine states: INIT → MICRO_PLANNING → EXPLORING → AGGREGATING → MACRO_PLANNING → EXECUTING → WAITING_CHILDREN → COMPLETED / FAILED.",
  "C1 微观计划（只规划 explorer）；C2 只判前期探索；E1 判执行产物；C3 聚合；C4 只判继续拆/转执行/收尾。检查者由控制面调用，生产者不能给自己派审查。":
    "C1 micro planning (plans only explorer); C2 judges early exploration only; E1 judges execution output; C3 judges aggregation; C4 judges only split more / move to execution / wrap up. Checkers are invoked by the control plane; producers never assign their own reviews.",
  "根节点在交付前唯一一次独立终审：复核工作区、报告与 diff；通过才收口交付。":
    "The single independent final review at the root before delivery: re-checks workspace, report and diff; delivery only proceeds on pass.",
  "direct（单会话探+写+自测，跳过 C2/C3，必须有可执行 verify_commands）/ standard / full；默认 solo，只有并行、上下文隔离或风险隔离收益超过协调成本才拆。":
    "direct (one session explores, writes and self-tests, skipping C2/C3, but must have runnable verify_commands) / standard / full; solo by default, splitting only when parallelism, context isolation or risk isolation outweighs coordination cost.",
  "尚未结束（未 closed / failed / quarantined）的主题；并行支线数 = 在飞主题的工作流或 Unit 子任务总数。":
    "Themes that have not finished (not closed / failed / quarantined); parallel branches = total workstreams or unit subtasks across open themes.",
  "由控制面调用的独立审查者；缺陷必须带位置与最小修复，默认要求跨模型家族盲审（单家族会显式降级并提高阈值）。":
    "Independent reviewers invoked by the control plane; defects must carry a location and a minimal fix, and cross-model-family blind review is required by default (a single family is explicitly degraded with a raised threshold).",
  "人提交与外部提交的目标同档最高优先级；可在安全点让低优先主题暂停，不强杀正在执行的会话。":
    "Human and external submissions share the top priority tier; they may pause lower-priority themes at safe points but never kill running sessions.",
  "Quad 是唯一引擎：按 Unit 状态机推进、分配预算、回收结果；同一时刻只有一个持有租约的推进器。":
    "Quad is the only engine: it advances the unit state machine, allocates budgets and collects results; only one lease-holding engine runs at a time.",
  "推进器的写权凭证；防止两个进程同时推进同一本账。": "The engine's write lease; it prevents two processes from advancing the same ledger at once.",
  "阶段之间的硬检查；不通过就返工或阻塞，不写成成功。需要人裁决的进决策卡（decision gate）。":
    "Hard checks between stages; failure means rework or blocking, never a faked success. Decisions needing a human go to a decision gate.",
  "根 Unit 终态时收口到 ~/deliverables/<topic>/：交付说明、汇总报告与全部产物。":
    "Collected under ~/deliverables/<topic>/ when the root unit reaches a terminal state: delivery note, assembly report and all artifacts.",
  "真正起会话的 CLI agent（claude / codex / hermes / gemini…）或 http / mailbox / api 驱动。CLI agent 由 manifest 模板启动，走自己的账号与模型，本系统不替换其模型端点。":
    "A CLI agent that actually starts sessions (claude / codex / hermes / gemini…) or an http / mailbox / api driver. CLI agents start from manifest templates and use their own accounts and models; this system does not replace their model endpoints.",
  "系统使用 agent 的统一接口：cli（本机 CLI）/ http / mailbox / api（默认 agent 包住模型 API）；换 agent 不改流程，选择结果写进日志与转录。":
    "The unified interface the system uses to talk to agents: cli (local CLI) / http / mailbox / api (a built-in agent wrapping a model API); swapping agents never changes the flow, and the choice is logged in logs and transcripts.",
  "Linux 默认 auto 要求 bwrap（fail-closed）；macOS / Windows 的 auto 显式降级为无沙箱并留痕（sandbox=off），可在设置/执行者页看到当前策略。":
    "On Linux, auto requires bwrap (fail-closed); on macOS / Windows, auto explicitly degrades to no sandbox and records it (sandbox=off); the current policy is shown on Settings and the Agents page.",
  "只读核对账本、转录、依赖树与交付包是否自洽；每项结论都带证据与排查入口，读不到写「未知」。":
    "Read-only checks that ledgers, transcripts, the dependency tree and delivery bundles are self-consistent; every verdict carries evidence and an entry point to investigate, and unreadable values are unknown.",
  "把一条主题的所有账本按时间合并，用来定位\"最后一个事件之后为什么没动\"。":
    "Merges all ledgers of a theme by time, to answer why nothing moved after the last event.",
  "系统空闲时自己体检、调研、立项；不抢人的任务。": "When idle, the system checks itself, researches, and opens new work; it never competes with human tasks.",
  "这些词在全部页面保持同一含义。": "These terms keep the same meaning on every page."
});

// 运行逻辑页与阶段轨的界面词
Object.assign(I18N_EN, {
  "收到目标": "Goal received", "打标签": "Tagged", "探索⇄检查": "Discovery ⇄ review",
  "规划⇄检查": "Planning ⇄ review", "派发": "Dispatch", "并行执行": "Parallel execution",
  "汇总拼装": "Assembly", "交付完成": "Delivered", "走过": "walked", "未走": "not walked",
  "受理": "Intake", "自主发现": "Discovery", "交付": "Delivery", "接入": "Intake",
  "发现": "Discovery", "轮": "rounds",
  "受理与排队": "Intake & queue", "发现（仅自主来源）": "Discovery (autonomous sources only)",
  "规划与拆解": "Planning & decomposition", "并行执行（核心）": "Parallel execution (core)",
  "汇总与定点回打": "Assembly & targeted rework", "合并与终审": "Merge & final review",
  "交付与学习": "Delivery & learning", "无模型调用": "No model calls",
  "程序 intake": "Program intake", "程序 plan_check": "Program plan_check",
  "程序调度": "Program scheduler", "程序 merging": "Program merging",
  "执行者 / 记录者": "Executor / Scribe", "确定性闸先于模型闸": "Deterministic gate before the model gate",
  "按依赖分波": "Waves by dependency", "merge 在汇总阶段完成": "merge happens during assembly",
  "高 rank · 跨家族": "High rank · cross-family", "只有真实收敛才关闭": "Closes only on real convergence",
  "输入": "Input", "输出": "Output", "一句目标 / 来源 / 标签": "One-line goal / source / tags",
  "topic(received) · 队列位置 · 事件": "topic(received) · queue position · event",
  "种子：管理者提议 / 探索者发现 / 失败模式": "Seed: manager proposal / explorer finding / failure pattern",
  "Finding · planning（或新 topic）": "Finding · planning (or a new topic)",
  "目标 + 上一轮缺陷 + 人的意见": "Goal + prior defects + human notes",
  "调度器按 depends_on 与写集冲突分波，同波写集不相交；波内并行受意愿值与设备容量双重限制。每一部分都走同一条流水线：": "The scheduler forms waves by depends_on and write-set conflicts; write sets in a wave are disjoint, and parallelism is bounded by both willingness and device capacity. Every part follows the same pipeline:",
  "在自己的 git worktree 里改文件，只拿到这一部分的材料、历史缺陷与明确写集。": "works in its own git worktree and receives only this part's material, historical defects, and explicit write set.",
  "程序执行 verify_commands": "Program runs verify_commands",
  "。失败就让执行者带着失败输出重做，最多 3 次；恒真命令会被拦，空验收补基础检查。": ". On failure the executor retries with the failure output, up to 3 times; tautological commands are rejected and empty verification gets a baseline check.",
  "检查者在产物副本上审查": "Checker reviews the artifact copy",
  "，缺陷必须给出 where / what / fix；通过后程序才 commit + merge。": ", defects must include where / what / fix; only after passing does the program commit + merge.",
  "缺陷重复、A-B-A 或连续大部重叠会触发": "Repeated defects, A-B-A, or large overlapping changes trigger",
  "独立仲裁": "independent arbitration",
  "；仲裁排除生产者与原裁判家族。": "; arbitration excludes the producer and the original judge's model family.",
  "上游没跑成 → 退回待办，不判产物失败；停止中 → 不记产物好坏；真正不合格 → blocked/stalled。": "Upstream failure → back to the queue, not an artifact failure; stopped → neither good nor bad; genuinely unacceptable → blocked/stalled.",
  "一个就绪部分 + 历史缺陷": "One ready part + historical defects",
  "产物 · 验收证据 · 审查裁决 · succeeded": "Artifact · verification evidence · review verdict · succeeded",
  "各部分结果 + 打回意见": "Part results + rework feedback",
  "工作区 · 报告 · diff · 生产者模型": "Workspace · report · diff · producer model",
  "通过 → closed；否则回退": "Pass → closed; otherwise return",
  "终审通过 + 报告": "Final review passed + report",
  "closed · 知识 / 报告 / 下一片": "closed · knowledge / report / next slice",
  "验证返工": "Verification rework",
  "执行者的 verify_commands 未通过时，带着失败输出重做": "When the executor's verify_commands fail, retry with the failure output",
  "汇总定点回打": "Targeted assembly rework",
  "缺陷唯一映射到 write_set 时，只重开该部分及其依赖": "When a defect maps to one write_set, reopen only that part and its dependencies",
  "探索 / 体检": "Discovery / health check", "自主节律": "Autonomy cadence",
  "上游自保": "Upstream self-protection", "规划审查": "Planning review",
  "执行审查": "Execution review", "汇总审查": "Assembly review", "终审审查": "Final review",
  "当前处于": "Currently in", "不在主流程上": "off the main flow"
});

Object.assign(I18N_EN, {
  // 运行逻辑页 / 执行者页的静态文案（动态句子由 render 时 tr() 产出）
  "一条目标从提交到交付的真实路径：Quad 唯一引擎递归拆 Unit，每步由程序触发、模型产出、独立检查者裁决，最后根节点做一次 F1 终审。右侧显示所选主题此刻停在哪一步。":
    "The real path of a goal from submission to delivery: the single Quad engine recursively splits units; each step is triggered by the program, produced by a model, and judged by an independent checker, ending with one F1 final review at the root. The right side shows where the selected theme currently stands.",
  "阶段轨 · Unit 九态": "Stage rail · nine unit states",
  "数字是所有主题当前 Unit 的状态计数（含子 Unit），不是在跑轮数；标签旁的 C1/C2/E1/C3/C4 是各阶段检查。根 Unit 收尾前做一次 F1 终审；实际分支以项目页为准。":
    "Counts are how many units (including child units) sit in each state across all themes, not rounds in flight; C1/C2/E1/C3/C4 next to the labels are the stage checks. The root unit gets one F1 final review before finishing; see the Projects page for the actual tree.",
  "面板值读自 config/limits.json，改完下一拍生效；C1/C2/E1/C3/C4 各自判位，根节点 F1 是唯一交付前终审。":
    "Panel values are read from config/limits.json and take effect on the next tick; C1/C2/E1/C3/C4 each judge their stage, and the root F1 is the only pre-delivery final review.",
  "执行者": "Agents",
  "这台机器上谁真的能干活：现在能不能跑（默认后端判定）、内建角色名册（谁派活、走哪条路由、能不能派发）、本机 CLI agent 与声明的后端、可接入的后端类型、沙箱策略、MCP 声明与近 24h 调用画像。系统不内置模型、不替换模型端点——CLI agent 走自己的账号、模型选择、MCP 与工具权限；读不到就说读不到。":
    "Who can actually work on this machine: can it run now (default backend verdict), the built-in role roster (who gets dispatched, via which route, whether dispatchable), local CLI agents and declared backends, supported backend kinds, the sandbox policy, declared MCP servers and the last-24h call profile. The system ships no model and does not replace model endpoints — CLI agents use their own accounts, model choices, MCP and tool permissions; unreadable facts are reported as unreadable.",
  "Python 版本": "Python version", "Agent 后端": "Agent backend", "任务数据目录": "Task data directory",
  "探测版本": "Probe versions", "刷新": "Refresh",
  "逐个运行 --version（每个最多 2 秒）；只证明二进制在、版本可读，不证明登录态":
    "Runs --version for each (max 2s each); proves only that the binary exists and reports a version, not sign-in state",
  "本机 CLI agent、内建角色名册、后端类型、沙箱与 MCP": "local CLI agents, role roster, backend kinds, sandbox and MCP",
  "本机 CLI agent、角色路由、沙箱与 MCP": "local CLI agents, role routing, sandbox and MCP",
  "Unit 九态阶段轨、调用顺序与 Quad 预算": "unit nine-state rail, call order and Quad budgets",
  "系统体检、证据链与项目追踪": "system checks, evidence chain and project trace",
  "本机执行者、路由、沙箱与 MCP": "local agents, routing, sandbox and MCP",
  "设备": "Device", "核": "cores", "本机": "This machine"
});

// 设置页（标签 + 帮助文案，保持与原意一致、句子更短）
Object.assign(I18N_EN, {
  "不限量": "Unlimited", "均衡": "Balanced", "安静": "Quiet",
  "不限量：想跑就跑，只受内存、上游 429 与风险分级约束（付费开关不动）": "Unlimited: run whenever possible, bounded only by memory, upstream 429s, and risk tiers (paid switch untouched)",
  "放开次数但保留节律：不烧一早上，也不整天睡觉": "Relax counts but keep a cadence: no all-morning burn, no all-day sleep",
  "省额度：给你专心用机器的时段": "Save quota for the hours you need the machine",
  "自主探索": "Autonomy", "每日额度": "Daily quotas", "冷却与间隔": "Cooldowns & intervals",
  "时间预算": "Time budgets", "模型选择": "Model selection", "并发与深度": "Concurrency & depth",
  "循环节律": "Loop cadence", "外部接入": "External access",
  "启用自主探索": "Enable autonomous exploration",
  "开=空闲时由管理者体检 + 探索者调研，经检查者评估后自行立项。关=只接人/外部提交。": "On = when idle, the manager checks health and the explorer researches; the checker assesses before self-initiating. Off = only human/external submissions.",
  "两轮探索的间隔": "Interval between discovery rounds",
  "一次探索会起 2~3 个会话（探索/检查）。太勤会挤占主线额度，太懒则系统不进化。": "One discovery round starts 2–3 sessions (explore/review). Too often steals mainline quota; too rare and the system stops evolving.",
  "秒": "sec", "管理者体检间隔": "Manager health-check interval",
  "管理者只读地检查流程/设备/架构，产出提议。提议不会直接立项，必须经探索者与检查者。": "The manager inspects flow/device/architecture read-only and produces proposals. Proposals never self-initiate; they go through the explorer and checker.",
  "每天自主立项上限": "Daily autonomous initiation cap",
  "0 = 不限量（仍受间隔与空闲判据约束）。": "0 = unlimited (still bounded by interval and idle criteria).",
  "次/天": "runs/day", "主线空闲多久才自主": "Idle time before autonomy starts",
  "有 P0~P2 的 topic 在跑时不探索，避免和人的任务抢网关。这里是最短静默时间。": "No exploration while P0–P2 topics run, so human work keeps the gateway. This is the minimum quiet time.",
  "立项审查轮数": "Initiation review rounds",
  "探索者⇄检查者最多讨论几轮。2 轮通常够；调大=更严格，也更贵。": "Max explorer⇄checker rounds. Two is usually enough; higher = stricter and more expensive.",
  "失败自动复盘重试": "Auto-retry failed topics",
  "开=failed 的 topic 由自主线带着上一轮的缺陷清单自动重试（origin 不变、排同档队尾），用尽重试次数才转人工。人手动 retry 不受此限。关=失败立即转人工（旧行为）。": "On = the autonomy line retries failed topics with the previous defect list (origin unchanged, back of the same tier); human retry is not capped. Off = fail immediately to humans (old behavior).",
  "同一 topic 自动重试上限": "Auto-retry cap per topic",
  "反复失败说明方向或能力有问题，重试到上限就提炼失败教训并转人工——机器不该对同一堵墙无限撞。": "Repeated failure means direction or capability is wrong. At the cap, capture the lesson and hand to humans — never hit the same wall forever.",
  "自动重试最短间隔": "Minimum auto-retry interval",
  "同一个 failed topic 两次自动重试之间至少隔这么久，防对着死上游连撞。": "Minimum gap between two automatic retries of the same failed topic, to avoid hammering a dead upstream.",
  "交付/失败/介入后提炼教训": "Extract lessons after delivery/failure/intervention",
  "开=每次交付、判死、人工介入之后调一次模型，把经历提炼成可泛化的教训写进知识库（含人的介入原因——『人为什么要说话』是最高质量的改进信号）。提炼失败不影响主流程。": "On = call a model after each delivery, death verdict, or human intervention to distill general lessons into the knowledge base (including why the human spoke — the highest-quality improvement signal). Lesson extraction never blocks the flow.",
  "每天尝试次数上限": "Daily attempt cap",
  "0 = 不限量。这是原先卡住自主循环的那一条（旧值 12）。": "0 = unlimited. This was the setting that used to stall the autonomy loop (old value 12).",
  "按小时摊开额度": "Spread quota by hour",
  "开=允许量随一天时间增长。不限量时无关。": "On = allowance grows through the day. Irrelevant when unlimited.",
  "摊开额度的起步突发": "Initial burst when spreading",
  "开「按小时摊开」后，一天开始时先允许的最小突发次数（0=完全按小时线性放行）。": "With hourly spreading on, the minimum burst allowed at the start of the day (0 = strictly linear).",
  "每天自动落地上限": "Daily auto-landing cap",
  "0 = 不限量（落地仍由风险分级与回归门控把关，不是无条件落地）。": "0 = unlimited (landing still passes risk tiers and regression gates; never unconditional).",
  "每天候选写入上限": "Daily candidate write cap",
  "0 = 观察阶段不限量产出候选。": "0 = unlimited candidate output during observation.",
  "条/天": "items/day", "每 N 轮架构自审": "Architecture self-review every N rounds",
  "0 = 关闭。这类轮次历史上几乎只产文档，不提升能力。": "0 = off. These rounds historically produced docs without improving capability.",
  "用户在忙时让路": "Yield while the user is busy",
  "开=检测到你活跃就整轮跳过后台探索。这不是额度，是让优先级的：你在这台机器上敲命令时，后台不跟你的会话抢网关。用户明确要求保留。": "On = skip background exploration entirely while you are active. This is prioritization, not quota: when you type on this machine, background work does not compete for the gateway. Explicitly requested by the user.",
  "让路宽限窗口": "Busy grace window",
  "判定「你还在用机器」的回看窗口：最近这么多秒内有活动就算忙。配合「用户在忙时让路」使用。": "Lookback for “you are still using the machine”: activity within this many seconds counts as busy. Used with “Yield while the user is busy”.",
  "每轮转正候选数": "Promotions per round",
  "旧值 1（硬编码）：每轮只放行一条，候选池再大也是排队。": "Old value 1 (hard-coded): only one per round, so a large candidate pool just queues.",
  "每轮观察采集数": "Observations per round",
  "旧值 8（硬编码）。": "Old value 8 (hard-coded).",
  "项目类冷却": "Project cooldown", "同一项目两次动手的最小间隔（旧值 6h）。": "Minimum gap between two actions on the same project (old value 6h).",
  "能力类冷却": "Capability cooldown", "自检类冷却": "Self-check cooldown", "旧值 7 天。": "Old value 7 days.",
  "好奇类冷却": "Curiosity cooldown", "同一颗种子重访间隔": "Seed revisit interval",
  "失败后重试间隔": "Retry interval after failure", "旧值 2h。": "Old value 2h.",
  "连判几次「交人工」后静音": "Mute after N human handoffs",
  "旧值 2：同一个问题被判两次 manual 就静音，等于把它永久藏起来。": "Old value 2: muting after two manual verdicts effectively hides the problem forever.",
  "静音有效期": "Mute duration", "旧值 24。静音过期后重新评估一次。": "Old value 24. Re-evaluated once after the mute expires.",
  "几轮见底算枯竭": "Rounds before exhaustion",
  "旧值 6。这是把「根本没在查」说出来的告警线，调低更敏感。": "Old value 6. The alarm line for “not actually searching”; lower is more sensitive.",
  "几小时无产出算枯竭": "Hours without output before exhaustion",
  "旧值 6，与轮数取「或」。": "Old value 6, OR-ed with rounds.",
  "自暂停后隔多久再试": "Delay before retrying after self-pause",
  "v3 循环空转多久再看一次": "Idle check interval for the v3 loop",
  "`flow.py run --loop` 在**这一轮什么都没推进**时睡多久（推进了就连着跑，不看这个值）。以前常驻模式写死 `--interval 60` 在单元文件里：切档、改节律都要改单元并重载 systemd，而面板上看不着它。": "How long `flow.py run --loop` sleeps when a round advanced nothing (if it advanced, it keeps running). The old resident mode hard-coded `--interval 60` in the unit file, invisible on the panel.",
  "一次改造的时间预算": "Time budget per change", "旧值 1800。这是给任务的预算，不是判活秒表。": "Old value 1800. A task budget, not a liveness stopwatch.",
  "提案预算": "Proposal budget", "审计预算": "Audit budget", "探索报告预算": "Discovery report budget",
  "探索报告最小间隔": "Minimum discovery report interval",
  "避开打满上游额度的模型": "Avoid models that exhaust upstream quota",
  "这不是自设额度，是上游 429 的现实；关掉只会更多失败重试。": "This is not a self-imposed quota but upstream 429 reality; disabling it only causes more failed retries.",
  "同模型过热阈值": "Same-model overheat threshold", "0 = 不判过热。": "0 = no overheat verdict.",
  "次/窗口": "calls/window", "过热统计窗口": "Overheat statistics window",
  "只用免费模型（防花钱）": "Free models only (prevent spend)",
  "⚠ 关掉以后付费模型会被自动选中并产生真实账单。这一条默认保持开启。": "⚠ If disabled, paid models may be selected automatically and incur real bills. Keep this on by default.",
  "按每家限速计划拦截（rateplan）": "Enforce per-provider rate plans (rateplan)",
  "开=发请求前按 config/rateplan.json 声明的每家 RPM/RPD/TPM 检查，窗口满了不发（一次上游调用都不烧）。计划文件手工维护，每家规则带来源。429 从此不靠猜。": "On = before sending, check each provider's RPM/RPD/TPM from config/rateplan.json; when the window is full, send nothing (zero upstream calls). The plan file is maintained by hand with sources. No more guessing 429s.",
  "限速窗口最多等几秒": "Max wait on a rate-limited window",
  "出口闸发现窗口满时：剩余等待 ≤ 该值就等一下再发，否则立刻换候选。0 = 不等，直接换。": "At the egress gate, if the remaining wait ≤ this value, wait and send; otherwise switch candidates immediately. 0 = never wait.",
  "宁可等首选模型几秒": "Prefer waiting a few seconds for the top model",
  "旧值 45。切模型的代价是重新 prime 上下文，等一会儿通常更便宜。": "Old value 45. Switching models re-primes context; a short wait is usually cheaper.",
  "上游失败冷却阶梯": "Upstream failure cooldown ladder",
  "第 1/2/3/4 次失败后分别冷却多久。旧值 60,180,420,900。": "Cooldown after the 1st/2nd/3rd/4th failure. Old values 60,180,420,900.",
  "并发硬上限": "Hard concurrency cap",
  "内存仍是真闸门：capacity.py 按可用内存实时算。": "Memory is still the real gate: capacity.py computes from available memory in real time.",
  "个会话": "sessions", "同一模型并发数": "Concurrency per model",
  "保持 1：同一个免费模型并发必互撞 429。": "Keep at 1: concurrent calls to the same free model always collide with 429.",
  "角色冷却": "Role cooldown", "准入退避": "Admission backoff",
  "旧值 12h——一次失败就让该角色半天进不来。": "Old value 12h — one failure locked the role out for half a day.",
  "单次会话最大轮数": "Max rounds per session",
  "旧值 40（框架默认 150）。这是思考**深度**，最贴近「变聪明」的一条。": "Old value 40 (framework default 150). This is thinking depth, the closest lever to getting smarter.",
  "life 角色轮数": "life role rounds", "旧值 20。": "Old value 20.",
  "worker 角色轮数": "worker role rounds", "manager 角色轮数": "manager role rounds",
  "旧值 20。调度者要读队列、比候选、判风险，20 步只够列个清单。": "Old value 20. The scheduler reads queues, compares candidates, and judges risk; 20 steps only lists them.",
  "委派最大迭代": "Max delegation iterations",
  "子 agent 并发（单个 agent 能同时派几个）": "Child concurrency (children per agent)",
  "旧值 5。写进 hermes 的 delegation.max_concurrent_children，管的是**一个 agent 自己**能同时挂几个孩子；机器级总量由「同时在跑的会话数」那一行 + 内存决定。": "Old value 5. Written to hermes delegation.max_concurrent_children; controls how many children one agent can attach. Machine-wide total comes from the sessions-in-flight row + memory.",
  "委派嵌套深度": "Delegation nesting depth",
  "A 叫 B、B 叫 C… 最多几层。这是环路保险丝，不是额度：没有它，两个 agent 互相 @ 就能把机器刷满。旧值硬编码 3（插件层、tell.py、room.py、消息桥各写各的）。": "A calls B, B calls C… max depth. This is a loop fuse, not quota: without it, two agents @-ing each other can flood the machine. Old hard-coded 3 (plugin layer, tell.py, room.py, bridge each had their own).",
  "层": "levels", "同时在跑的会话数（委派闸）": "Sessions in flight (delegation gate)",
  "agent 自己派同伴时的**机器级**并发闸（含发起者自己）。实际上限取 min(这一行, 内存算出来的数)：内存不够时照样拒，但拒绝理由会说是哪一条绑住的。旧值三处矛盾：插件层 2 / tell.py 6 / 面板 8。": "Machine-level concurrency gate for agent-initiated peers (including the initiator). Effective cap = min(this row, memory-derived value); low memory still rejects, and the reason names the binding limit. Old values contradicted: 2/6/8.",
  "代码执行工具调用上限": "Code execution tool-call cap", "旧值 50。": "Old value 50.",
  "消息桥每小时会话数": "Bridge sessions per hour",
  "0 = 不限量。旧值 20，是硬编码常量。防跑飞的仍是 MAX_DEPTH=3 与 MAX_ATTEMPTS=3。": "0 = unlimited. Old value 20 was a hard-coded constant. Runaway protection still relies on MAX_DEPTH=3 and MAX_ATTEMPTS=3.",
  "个/小时": "per hour", "checker 打回后允许返工几轮": "Rework rounds after checker rejection",
  "旧值 3（模块常量）。这是「一条路走不通之前允许试几次」，直接决定复杂任务的成功率。": "Old value 3 (module constant). How many tries before a path is declared dead; directly affects complex-task success.",
  "连续几轮零产出算 stalled": "Zero-output rounds before stalled",
  "旧值 3。判据是**进展**不是时长，所以这条是「还能不能再挤出一点产出」的容忍度。": "Old value 3. The criterion is progress, not time; this is tolerance for squeezing out a bit more output.",
  "任务级重规划次数": "Task-level replans",
  "旧值 1。0 = 拆错了也只能认。": "Old value 1. 0 = a bad decomposition is final.",
  "执行者可向规划者追问几条": "Executor questions to planner",
  "旧值 2。问不到点上就硬做，是产物跑偏的主要来源。": "Old value 2. Proceeding without asking is a main source of off-target artifacts.",
  "T0 任务数上限": "T0 task cap",
  "旧值 3。规划粒度的上限，不是并发度（并发由内存实时算）。卡太小会**悄悄缩小目标**。": "Old value 3. A planning-granularity cap, not concurrency (concurrency is memory-derived). Too small silently shrinks the goal.",
  "T1 任务数上限": "T1 task cap", "旧值 5。": "Old value 5.",
  "T2 任务数上限": "T2 task cap", "旧值 8。": "Old value 8.",
  "同一任务最多交接几次": "Max handoffs per task", "旧值 5（R8：达上限必须改策略）。": "Old value 5 (R8: at the cap, change strategy).",
  "探索阶段最多几轮": "Max discovery rounds",
  "自主来源先探索、再立项。**环外**班数：一轮 = 探索者出一版发现 + 检查者审一次（审完没过时意见留在账本里，下一班接着改）。用完仍未通过就判 failed 转人工。": "Autonomous sources discover first, then open a topic. Outer rounds: one round = one explorer Finding + one checker review (feedback stays in the ledger for the next shift). Exhausted without passing → failed to humans.",
  "规划阶段最多几轮": "Max planning rounds",
  "**环外**班数。每一班都带着检查者上一轮的缺陷接着改（`topic.review_feedback`），不是从零重想一遍。规划反复被驳回时，到数就转人工，而不是继续对着同一份目标磨。": "Outer rounds. Each shift continues from the checker's previous defects (`topic.review_feedback`), not a fresh rewrite. Repeated rejection hands to humans at the cap.",
  "检查者⇄生产者最多循环几轮": "Max checker⇄producer loops",
  "RUNNING 阶段最多几轮": "Max RUNNING rounds", "汇总阶段最多几轮": "Max assembly rounds",
  "汇总者写报告 + 被审的次数（不含打回工作流那些轮）。": "Assembler report writes + reviews (excluding workstream rework rounds).",
  "终审最多几轮": "Max final-review rounds",
  "终审打回是带着意见打回汇总者的。用完仍未通过就 failed 转人工——终审是最后一道闸，它不接受「无限再试」。": "A final-review rejection sends feedback back to the assembler. Exhausted without passing → failed to humans; the last gate does not accept infinite retries.",
  "汇总最多打回几次工作流": "Max workstream reworks from assembly",
  "汇总者发现某几个部分互相矛盾时把它们打回重做。下限 1：0 会被读成「一次都不许打回」，那是另一个意思，别混在这里。": "When parts contradict each other, the assembler sends them back. Minimum 1: 0 would mean “never send back”, which is a different semantics.",
  "单个 topic 一次最多走几步": "Max steps per topic run",
  "一次 `run_topic` 内的状态机步数。到顶就暂停（`paused_by=budget`）并等冷却，不判失败——步数用尽说明我们可能绕进了环，而不是产物不合格。": "State-machine steps in one `run_topic`. At the cap, pause (`paused_by=budget`) and cool down; this is not a failure — running out of steps suggests a loop, not a bad artifact.",
  "步": "steps", "同档时间片": "Same-tier time slice",
  "单通道推进器里，一个 topic 连续跑多久后让位给同优先级 peer。只在还有同档 topic 等待时生效；让位不判失败、不烧轮次。": "In the single-channel engine, how long one topic runs before yielding to a same-priority peer. Only when a same-tier topic waits; yielding is not failure and burns no rounds.",
  "上游连续不可用几次才停": "Consecutive upstream failures before pause",
  "只数「连续」的上游失败（502/超时），中间只要跑成一次就清零。上游不可用不是产物的错，不该记进产物账；但「不计轮数」如果没有任何上界，就成了对着死上游无限重试——4GB 的板子会一直醒着烧额度。到数就暂停并等冷却，不判 failed。": "Counts consecutive upstream failures (502/timeout); one success resets it. Upstream unavailability is not the artifact's fault, but unbounded retries would burn quota on a dead upstream. At the cap, pause and cool down; do not mark failed.",
  "一波同时跑几个工作流": "Parallel workstreams per wave",
  "规划按「部分」分波之后，同波写集不相交的部分**真的同时**起会话（原来是一个跑完再跑下一个——分解可以并行，执行却是串行）。这只是意愿值：实际并行数取 min(这里, 本波宽度, 内存装得下几个)，内存不够自动降回串行。每个会话实测 220~240MB。": "After planning splits parts into waves, parts with disjoint write sets really start sessions concurrently. This is a willingness value: actual = min(this, wave width, memory capacity); low memory falls back to serial. Each session measures ~220–240MB.",
  "同一会话槽最多交接几次": "Max handoffs per session slot",
  "上下文超限 → 总结 → 新会话接手是自动的；但一个槽位反复交接说明任务本身在膨胀。到顶按「预算问题」报 BLOCKED 转人工，而不是让交接-超限-再交接滚成死循环。只数真交接（note=handoff），worktree 重建、续会话失败换新都不算。": "Context overflow → summary → successor session is automatic; repeated handoffs mean the task is expanding. At the cap, report BLOCKED as a budget issue to humans instead of looping handoff-overflow-handoff. Only real handoffs (note=handoff) count.",
  "会话上下文窗口": "Session context window",
  "交接预算的分母。跟 hermes 会话的模型窗口走；换了长窗口模型就把这里一起调大，否则压缩计数还没攒够就先撞硬窗口。": "The denominator for handoff budget. Follows the hermes session model window; raise it with long-window models, or the hard window hits before the compression count.",
  "同会话压缩几次就交接": "Compressions before handoff",
  "hermes 自己压过 2 次说明摘要已经摘要过了，信息损耗开始大于收益——这时该换一个带着交接包的新会话，而不是继续压。": "If hermes compresses twice, summaries are being summarized and information loss exceeds the benefit; switch to a new session with a handoff packet instead of compressing again.",
  "周期维护节律乘数": "Maintenance cadence multiplier",
  "<1 更勤、>1 更懒。乘在 due.py 的每个 cadence 上（备份/夜间汇总/日审/维护/模型清单刷新）。旧值：源码常数不可调。注意调快会压缩备份窗（保留 7 份 × 周期）。": "<1 more often, >1 less often. Multiplies every cadence in due.py (backup/nightly summary/daily audit/maintenance/model list refresh). Faster cadence compresses the backup window (7 copies × period).",
  "倍": "×", "自愈动作每小时几次": "Self-heal actions per hour",
  "supervisor 重启 conductor/网关这类动作的限速。挡的是崩溃循环，不是模型额度；旧值 3 写死在源码，三次之后它就此罢手等人来。recover.py 的独立恢复路径不进面板（frozen L8）。": "Rate limit for supervisor actions such as restarting conductor/gateway. It blocks crash loops, not model quota; old value 3 was hard-coded, then it gave up until a human came. recover.py's independent recovery path is not exposed (frozen L8).",
  "外部 Hermes 可以提交任务": "External Hermes can submit tasks",
  "旧值：只有 AGENT_STACK_EXTERNAL_SUBMIT 一枚环境变量，面板上看不见这一条入口。这是系统里唯一一个「外人能写」的入口，所以它必须能在这里一键关掉；关掉后 stack_submit 一律拒绝并说明原因，只读工具（状态/topic/交接包）不受影响。环境变量是紧急拉闸：两边任一为关即关闭。": "Old value: only the AGENT_STACK_EXTERNAL_SUBMIT env var, invisible on the panel. This is the only “outsider-writable” entry, so it must be switchable here; when off, stack_submit rejects with a reason while read-only tools (status/topic/handoff packet) still work. The env var is the emergency cutoff: either side off means off.",
  "外部每天可新建 topic 数": "External topics per day",
  "0 = 不限量。计的是**今天由外部新建出来的 topic 数**，直接从 topic 账本派生，不另记一份流水——所以重启、改配置都不会把已经用掉的额度清零。同一目标重复提交落在同一个 topic，不重复占额。": "0 = unlimited. Counts topics newly created by external sources today, derived from the topic ledger, so restarts or config changes never reset used quota. Re-submitting the same goal lands on the same topic and does not double-count.",
  "个/天": "per day"
});
// 架构页 / 系统架构页
Object.assign(I18N_EN, {
  "数据形状。零依赖，只有标准库。": "Data shapes. Zero dependencies, standard library only.",
  "IO 边界：exec / state / clock / event / session。唯一副作用收口。": "IO boundary: exec / state / clock / event / session. The single funnel for side effects.",
  "沙箱、特权、容量、会话存活。": "Sandbox, privilege, capacity, and session liveness.",
  "系统模块的对外通道：模型供应商网关 / agent 间通信网关 / 外部 Hermes 接入。": "Outbound channels for system modules: model provider gateway / agent messaging gateway / external Hermes access.",
  "角色实现。一个角色一个文件，不知道流程。": "Role implementations. One file per role, no flow knowledge.",
  "编排。只认 Reviewable / Workstream，不写角色分支。": "Orchestration. Only knows Reviewable / Workstream, no role branches.",
  "看板与活动流水（只读）。": "Dashboards and activity stream (read-only).",
  "命令行入口。": "CLI entry point.", "判红。": "failed.",
  "租约": "Lease", "服务": "Services", "在运行": "running", "在": "on", "待触发": "ready",
  "人提交与外部 Hermes 同为 P0；在安全点让低优先 topic 暂停，不强杀会话": "Human submissions and external Hermes are both P0; lower-priority topics pause at safe points, never killing sessions",
  "外部提交口受面板 external.submit_enabled 与每日额度约束；读工具照常可用": "External submission is bounded by the panel's external.submit_enabled and the daily quota; read tools remain available",
  "flow/autonomy：空闲时按节律探索；不是 flow 阶段机里的一个阶段": "flow/autonomy: explores on a cadence when idle; not a stage in the flow state machine",
  "体检 → 探索 → 检查 → 立项": "health check → discovery → review → initiation",
  "体检 / 探索 / 失败重试": "health check / discovery / retry",
  "agent-flow · 唯一推进器": "agent-flow · single engine",
  "发现值得做的事，产出带证据的 Finding": "find worthwhile work and produce an evidence-backed Finding",
  "带着未知点探索，产出证据与 unknowns": "explore open unknowns and produce evidence plus unknowns",
  "按「部分」分解，指定每个部分由谁做": "decompose into parts and assign each part",
  "按可独立交付的子目标拆解（C1 微观 / C4 宏规划），指定执行者与验收": "decompose into independently deliverable sub-goals (C1 micro / C4 macro planning) and assign executors and verification",
  "在 worktree 里改文件，交出可验证的产物": "edit files in a worktree and deliver verifiable artifacts",
  "在项目级隔离工作区改文件并跑验收命令，交出可验证产物": "edit files in the per-topic isolated workspace, run verification commands, and deliver verifiable artifacts",
  "批判性审查：四判位 + 终审，缺陷必须带位置与最小修复": "critical review: four gates + final review; defects carry location and minimal fix",
  "批判性审查：C1/C2/E1/C3/C4 各阶段检查 + 根节点 F1 终审，缺陷必须带位置与最小修复": "critical review: C1/C2/E1/C3/C4 stage checks plus root F1 final review; defects carry location and minimal fix",
  "拼接各部分、跑集成测试、写交付报告": "assemble parts, run integration tests, write the delivery report",
  "收拢子 Unit 交付、拼接产物、跑集成测试、写交付报告": "collect child unit deliveries, assemble artifacts, run integration tests, write the delivery report",
  "管流程/设备/架构，只提议不立项": "manage flow/device/architecture; propose only, never initiate",
  "把过程写成可读的记录": "turn the process into a readable record",
  "上下文超限时总结并派生接手的会话": "summarize on context overflow and spawn a successor session",
  "只提议不立项": "propose only, never initiate", "提议待核": "proposal pending",
  "上下文接管": "context handoff", "无模型记录": "no model record", "判位": "gate",
  "worktree 隔离的是工作区，不是宿主级沙箱；验收命令由控制面在副本上执行": "worktree isolates the workspace, not the host sandbox; verification runs on a copy by the control plane",
  "一个 Topic 一个项目级工作区；并行波内每个 task 用轻量临时 worktree/分支乐观并发，验收失败不污染兄弟分支；合并先确定性 git merge，真撞车由单元内汇总 Agent 解决": "One project workspace per Topic; each task in a parallel wave works optimistically in a lightweight temp worktree/branch, failed verification never pollutes sibling branches; merging tries deterministic git merge first and true collisions go to the unit assembly agent",
  "每部分独立：builder/worktrees/<topic>-<id>": "one per part: builder/worktrees/<topic>-<id>",
  "<topics>/<topic>/workspace 共享主线": "<topics>/<topic>/workspace shared mainline",
  "并行 task 临时分支 · 验绿才合": "temp branches per parallel task · land only when green",
  "不共享工作区；合并前不碰主线": "no shared workspace; mainline untouched until merge",
  "模型声明完成不算证据；验收失败让执行者带着失败输出返工": "a model claiming completion is not evidence; verification failure sends the executor back with the failure output",
  "verify_commands 由控制面执行": "verify_commands run by the control plane",
  "恒真命令被拦；空验收补基础检查": "tautological commands are rejected; empty verification gets a baseline check",
  "汇总报告落盘；外部动作形成审批包，文件丢失/越界/哈希变化会使旧审批失效": "assembly report is written; external actions form approval packets, and lost/out-of-scope/changed files invalidate old approvals",
  "report.md · 审批包 sha256": "report.md · approval packet sha256",
  "executed 不伪造为 true": "executed is never faked to true",
  "handoff 是程序机制：旧会话总结、事实包兜底、程序创建同角色新会话": "handoff is a program mechanism: summarize the old session, fall back to a facts packet, and create a same-role new session",
  "handoff 是程序机制：旧会话总结、事实包兜底、程序创建同角色新会话；壳内是 CLI agent / Hermes / http / api 由壳决定并写进转录": "handoff is a program mechanism: summarize the old session, fall back to a facts packet, and create a same-role new session; what runs in the shell (CLI agent / Hermes / http / api) is decided by the shell and recorded in transcripts",
  "message_queue/<recipient> 文件队列": "message_queue/<recipient> file queue",
  "出口由 config/providers.json 声明": "Egress declared by config/providers.json",
  "plugins/agent_stack · MCP 9 工具": "plugins/agent_stack · 9 MCP tools",
  "agent-gateway :9300 · A2A / HTTP": "agent-gateway :9300 · A2A / HTTP",
  "stack_status / submit / deliveries": "stack_status / submit / deliveries",
  "topics · quad units · events": "topics · quad units · events",
  "MCP 9 工具 · gateway :9300": "MCP 9 tools · gateway :9300",
  "探索/体检 → 检查者 → Quad 受理": "explore/checkup → checker → Quad intake",
  "上下文满 → 摘要 → 新会话": "context full → summary → new session",
  "同角色同槽位接管；事实包兜底": "same role/slot takes over; facts packet as fallback",
  "外部来源与人间为 P0；submitted 只表示受理，不等于执行": "external sources share P0 with humans; submitted means accepted, not executed",
  "状态写入走原子替换/锁；events 追加；读不到表示未知，不写 0": "state writes use atomic replace/locks; events append; unreadable means unknown, never 0",
  "方向：contracts → ports → runtime → gateways → agents → flow → apps。": "Direction: contracts → ports → runtime → gateways → agents → flow → apps.",
  "任何一条反向边都会被": "Any reverse edge is",
  "每个已交付项目的最终结果：交付说明、汇总报告与全部产物。文件带 sha256，可在线预览或下载；产物真身仍在项目 workspace 的 git 历史里。": "The final result of every delivered project: delivery note, assembly report, and all artifacts. Files carry sha256 and can be previewed or downloaded; the originals remain in the project workspace git history.",
  "每个已完成项目的最终结果：交付说明、汇总报告与全部产物。文件可在线预览或下载，真身仍在项目 workspace 的 git 历史里。": "The final result of every completed project: delivery note, assembly report, and all artifacts. Files can be previewed or downloaded; the originals remain in the project workspace git history.",
  "终审通过": "Final review passed", "下载交付说明": "Download delivery note",
  "交付说明": "Delivery note", "汇总报告": "Assembly report", "产物清单": "Artifact list",
  "产物": "Artifacts",
  "交付包在": "Delivery packet is in"
});
Object.assign(I18N_EN, {
  // 诊断页（静态标签；动态文案由 render 时 tr() 产出）
  "诊断": "Diagnostics", "立即重检": "Run checks now",
  "整个系统此刻是否自洽：账本、转录、Unit 依赖树、交付包与准入。每条结论都带证据和排查入口；读不到写「未知」，不写更好听的零。":
    "Whether the system is self-consistent right now: ledgers, transcripts, unit DAG, delivery bundles, and admission. Every verdict carries evidence and a place to look; unreadable values are unknown, never reported as a reassuring zero.",
  "资源与准入": "Resources & admission", "检查项": "Checks",
  "全部": "All", "错误": "Error", "警告": "Warn", "未知": "Unknown", "正常": "OK",
  "全部区域": "All areas", "主题明细": "Theme audit",
  "最近活动": "Last activity", "事件": "Events", "转录": "Transcripts", "写锁": "Writer lock",
  "点一行进入项目页。「写锁」= 此刻真有活着的写入者（不是错误）；「—」= 没有写者；「?」= 该平台不支持锁探测（不猜）。":
    "Click a row to open the project. Writer lock = a live writer currently holds it (not an error); — = no writer; ? = lock probing is unavailable on this platform (not guessed).",
  "项目追踪": "Project trace", "会话": "Sessions", "人工": "Human", "交付": "Delivery",
  "主题事件、每个 Unit 自己的事件、会话槽、人工介入、转录与回执按时间合并；没有时间戳的行不显示。":
    "Theme events, per-unit events, session slots, human interventions, transcripts, and receipts merged by time; rows without a timestamp are not shown.",
  "选择主题后读取…": "Select a theme to read…", "读取中…": "Reading…",
  "体检 ": "Diagnostics ", "追踪 ": "Trace ",
});
const I18N_RULES = [
  [/^(\d+) 个 agent · 点节点看会话 · Ctrl 滚轮缩放 · 拖动平移$/, (m, n) => `${n} agents · click a node for its session · Ctrl+wheel zoom · drag to pan`],
  [/^(\d+)\/(\d+) 工作流成功$/, (m, a, b) => `${a}/${b} workflows succeeded`],
  [/^(\d+) 个工作流成功$/, (m, n) => `${n} workflows succeeded`],
  [/^(\d+) 个部分$/, (m, n) => `${n} parts`],
  [/^(\d+) 个 · 介入待处理 (\d+)$/, (m, a, b) => `${a} sessions · ${b} interventions pending`],
  [/^(\d+) 个 · 点一条看对话记录$/, (m, n) => `${n} · click one to read the transcript`],
  [/^(\d+) 轮$/, (m, n) => `${n} rounds`],
  [/^(\d+) 次$/, (m, n) => `${n}×`],
  [/^(\d+) 个在跑$/, (m, n) => `${n} running`],
  [/^(\d+) · 在跑 (\d+)$/, (m, n, r) => `${n} · ${r} running`],
  [/^(\d+) 在飞$/, (m, n) => `${n} active`],
  [/^· 在跑 (\d+)$/, (m, n) => ` · ${n} running`],
  [/^· 待 (\d+)$/, (m, n) => ` · ${n} pending`],
  [/^· 阻 (\d+)$/, (m, n) => ` · ${n} blocked`],
  [/^成功 (\d+)\/(\d+)$/, (m, a, b) => `${a}/${b} succeeded`],
  [/^审查 (\d+) 次，最近：(.+)$/, (m, n, x) => `Reviewed ${n}× · last: ${x}`],
  [/^审查 (\d+) 次 · (.+)$/, (m, n, x) => `${n}× · ${x}`],
  [/^审查 (\d+) 次$/, (m, n) => `Reviewed ${n}×`],
  [/^验收 (\d+) 条$/, (m, n) => `Verify ×${n}`],
  [/^会话 (\d+)$/, (m, n) => `Sessions ${n}`],
  [/^状态：(.+)$/, (m, s) => `Status: ${trPhrase(s)}`],
  [/^轮数：(\d+)$/, (m, n) => `Rounds: ${n}`],
  [/^最近缺陷：(.+)$/, (m, s) => `Recent defects: ${s}`],
  [/^证据：(.+)$/, (m, s) => `Evidence: ${s}`],
  [/^当前：(.*)$/, (m, s) => `Current: ${trLead(s)}`],
  [/^选中：(.*)$/, (m, s) => `Selected: ${trLead(s)}`],
  [/^停在 (.+)$/, (m, s) => `Stopped at ${trPhrase(s)}`],
  [/^失败于 (.+)$/, (m, s) => `Failed at ${trPhrase(s)}`],
  [/^已隔离：保留失败史与产物，不占队列；人工明确重试才会回到流程。$/, () => "Quarantined: failure history and artifacts are kept; it does not occupy the queue, and only an explicit human retry returns it to the flow."],
  [/^暂停中$/, () => "Paused"], [/^已判死$/, () => "Failed"], [/^已隔离$/, () => "Quarantined"],
  [/^系统运转中，有 (\d+) 件事等你决定$/, (m, n) => `System running · ${n} item${n === "1" ? " needs" : "s need"} you`],
  [/^可以开始了：后端可用，提交第一个任务试试$/, () => "Ready: the backend is available — submit your first task"],
  [/^还差 (\d+) 步：先解决「(.+)」$/, (m, n, w) => `Still ${n} step${n === "1" ? "" : "s"} short: fix \u201c${w}\u201d first`],
  [/^有 (\d+) 个服务异常$/, (m, n) => `${n} service${n === "1" ? "" : "s"} failing`],
  [/^今日调用模型 (\d+) 次$/, (m, n) => `Model calls today: ${n}`],
  [/^其中失败 (\d+) 次$/, (m, n) => `${n} failed`],
  [/^检索到 (\d+) 条$/, (m, n) => `${n} results`],
  [/^空闲 (\d+)s 后；每日自主 (\d+) 次上限$/, (m, a, b) => `After ${a}s idle; ${b} autonomous runs per day max`],
  [/^连续不可用后暂停，冷却 (\d+) 分钟后恢复；停止不记故障$/, (m, n) => `Pauses after repeated unavailability; resumes after a ${n}-minute cooldown; a stop is not a failure`],
  [/^P0 · 会抢占低优先$/, () => "P0 · preempts lower priority"],
  [/^查看隔离主题$/, () => "View quarantined themes"],
  [/^插件 (\d+) 个 · 已启用 (\d+) 个$/, (m, a, b) => `${a} plugins · ${b} enabled`],
  [/^共 (\d+) 条$/, (m, n) => `${n} total`],
  [/^(\d+) 个文件$/, (m, n) => `${n} files`],
  [/^(\d+) 行$/, (m, n) => `${n} lines`],
  [/^(\d+) 件$/, (m, n) => `${n} item${n === "1" ? "" : "s"}`],
  [/^成功 · (\d+) 轮$/, (m, n) => `Succeeded · ${n} rounds`],
  [/^隔离 · (.+)$/, (m, s) => `Quarantined · ${s}`],
  [/^执行 · (.+)$/, (m, s) => `Execution · ${s}`],
  [/^规划 · (.+)$/, (m, s) => `Planning · ${s}`],
  [/^暂停 · (.+)$/, (m, s) => `Paused · ${s}`],
  [/^审查中 · (.+)$/, (m, s) => `Reviewing · ${s}`],
  [/^返工中 · (.+)$/, (m, s) => `Reworking · ${s}`],
  [/^当前处于「(.+)」，不在主流程上。$/, (m, s) => `Currently in "${trPhrase(s)}", off the main flow.`],
  [/^review (.+) · 外层 (.+)$/, (m, a, b) => `review ${a} · outer ${b}`],
  [/^(终审|规划|执行|汇总) (.+)$/, (m, p, rest) => `${({ "终审": "Final review", "规划": "Planning", "执行": "Execution", "汇总": "Assembly" })[p]} ${rest}`],
  [/^当前预设：(.+) · 保存于 (.+)$/, (m, a, b) => `Current preset: ${trPhrase(a)} · saved at ${b}`],
  [/^(\d+) 文件$/, (m, n) => `${n} files`],
  [/^(.+) · (\d+) 个交付$/, (m, s, n) => `${s} · ${n} deliverables`],
  [/^(\d+) 个产物$/, (m, n) => `${n} artifacts`],
  [/^(\d+) 产物$/, (m, n) => `${n} artifacts`],
  [/^(\d+) 提议$/, (m, n) => `${n} proposals`],
  [/^(\d+) 记账轮次$/, (m, n) => `${n} recorded rounds`],
  [/^(.+) · (\d+) 个工具$/, (m, s, n) => `${s} · ${n} tools`],
  [/^心跳 (.+) · flow\.json (.+)$/, (m, a, b) => `heartbeat ${a} · flow.json ${b}`],
  [/^推进器 (.+) · 租约 (.+) · 心跳 (.+) · 急停 (.) · (.+)$/, (m, a, b, c, d, e) => `engine ${a} · lease ${b} · heartbeat ${c} · halted ${d === "是" ? "yes" : d === "否" ? "no" : d} · ${e}`],
  [/^halted (是|否)$/, (m, d) => `halted ${d === "是" ? "yes" : "no"}`],
  [/^(explorer|planner|executor|checker|assembler|manager) · (.+)$/, (m, role, d) => `${role} · ${I18N_EN[d] || d}`],
  [/^旁路：暂停 (\d+) · 判死 (\d+) · 隔离 (\d+) · v2 遗留 (\d+)(.*)$/, (m, a, b, c, d, tail) => `Bypass: paused ${a} · failed ${b} · quarantined ${c} · v2 legacy ${d}${tail ? " · quarantined topics do not occupy the queue; only an explicit human retry returns them to the flow" : ""}`],
  [/^方向：(.+)。\s*任何一条反向边都会被$/, (m, s) => `Direction: ${s}. Any reverse edge is`],
  [/^终审 · (.+)$/, (m, s) => `Final review · ${s}`],
  [/^汇总 · (.+)$/, (m, s) => `Assembly · ${s}`],
  [/^负载 · (\d+) 核$/, (m, n) => `Load · ${n} cores`],
  [/^(.+) 小时$/, (m, n) => `${n} h`],
  [/^System \/ (.+) · 星期(.)$/, (m, d, w) => `System / ${d} · ${({ "日": "Sunday", "一": "Monday", "二": "Tuesday", "三": "Wednesday", "四": "Thursday", "五": "Friday", "六": "Saturday" })[w] || w}`],
  [/^第 (\d+)\/(\d+) 条 · 共 (\d+) 条消息（超长已截断）$/, (m, a, b, c) => `message ${a}/${b} · ${c} total (truncated)`],
  [/^session (.+) · 第 (\d+)\/(\d+) 条 · 共 (\d+) 条消息（超长已截断）$/, (m, s, a, b, c) => `session ${s} · ${a}/${b} · ${c} messages (truncated)`],
  [/^(.+) 个 agent$/, (m, n) => `${n} agents`],
  [/^(.+) 个部分$/, (m, n) => `${n} parts`],
  [/^(.+) 条$/, (m, n) => `${n}`],
  [/^(.+) 次$/, (m, n) => `${n}×`],
  [/^(.+) 轮$/, (m, n) => `${n} rounds`]
];
function trPhrase(s) {
  return String(s == null ? "" : s)
    .replace(/规划者/g, "planner").replace(/执行者/g, "executor")
    .replace(/汇总者/g, "assembler").replace(/探索者/g, "explorer")
    .replace(/检查者/g, "checker")
    .replace(/规划|planning/g, "planning")
    .replace(/探索|discovery/g, "discovery")
    .replace(/执行|execution/g, "execution")
    .replace(/汇总|assembly/g, "assembly")
    .replace(/终审|final review/g, "final review")
    .replace(/成功/g, "succeeded").replace(/失败/g, "failed")
    .replace(/等待/g, "pending").replace(/阻塞/g, "blocked")
    .replace(/停滞/g, "stalled").replace(/审查中/g, "reviewing")
    .replace(/返工中/g, "reworking").replace(/验收中/g, "verifying")
    .replace(/已取消/g, "cancelled").replace(/完成/g, "done")
    .replace(/暂停/g, "paused").replace(/隔离/g, "quarantined")
    .replace(/不限量/g, "Unlimited").replace(/均衡/g, "Balanced").replace(/安静/g, "Quiet");
}
// 只翻译「当前：<阶段> · <用户数据>」里的阶段前缀，用户数据原样保留。
function trLead(s) {
  const str = String(s == null ? "" : s);
  const i = str.indexOf(" · ");
  if (i < 0) return trPhrase(str);
  return trPhrase(str.slice(0, i)) + str.slice(i);
}
const I18N_ATTRS = ["title", "placeholder", "aria-label", "alt"];
const I18N_MEM = new WeakMap();
let I18N_ON = false;
const I18N_ZH = /[\u4e00-\u9fff]/;
function i18nCore(core) {
  if (I18N_EN[core] != null) return I18N_EN[core];
  for (const [re, fn] of I18N_RULES) {
    if (!re.test(core)) continue;
    const out = core.replace(re, fn);
    if (out !== core) return out;
  }
  return null;
}
function i18nString(raw) {
  if (!raw || !I18N_ZH.test(raw)) return null;
  const lead = String(raw).match(/^\s*/)[0];
  const tail = String(raw).match(/\s*$/)[0];
  const core = String(raw).slice(lead.length, raw.length - tail.length);
  if (!core) return null;
  const hit = i18nCore(core);
  if (hit != null) return lead + hit + tail;
  // 一条消息里可能有多行（账本判位、证据摘要）：逐行翻译已知标签。
  if (core.includes("\n")) {
    let changed = false;
    const lines = core.split("\n").map((line) => {
      const l2 = line.trim();
      if (!l2) return line;
      const t = i18nCore(l2);
      if (t == null) return line;
      changed = true;
      return line.replace(l2, t);
    });
    if (changed) return lead + lines.join("\n") + tail;
  }
  return null;
}
function i18nTextNode(n) {
  if (!n || n.nodeType !== 3 || !n.nodeValue || !I18N_ZH.test(n.nodeValue)) return;
  const p = n.parentElement;
  if (!p) return;
  if (/^(SCRIPT|STYLE|TEXTAREA)$/.test(p.tagName)) return;
  if (p.classList && p.classList.contains("chat-ava")) return;
  if (p.closest && p.closest("[data-no-i18n],.chat-body,.goal,.report,.topic-name,.tg,.tn,.pn,.part,.wpart,.drw-title,.drw-sub")) return;
  if (!I18N_MEM.has(n)) I18N_MEM.set(n, n.nodeValue);
  const out = i18nString(n.nodeValue);
  if (out != null && out !== n.nodeValue) n.nodeValue = out;
}
function i18nAttrs(el) {
  if (!el || el.nodeType !== 1) return;
  if (el.closest && el.closest(".goal,.report,.topic-name,.tg,.tn,.pn,.part,.wpart,.chat-body,.drw-title,.drw-sub")) return;
  const orig = I18N_MEM.get(el) || {};
  I18N_ATTRS.forEach((a) => {
    const v = el.getAttribute && el.getAttribute(a);
    if (!v || !I18N_ZH.test(v)) return;
    if (orig[a] == null) { orig[a] = v; I18N_MEM.set(el, orig); }
    const out = i18nString(v);
    if (out != null) el.setAttribute(a, out);
  });
}
function applyI18n(root) {
  if (!I18N_ON || state.lang !== "en" || !root) return;
  try {
    if (root.nodeType === 3) { i18nTextNode(root); return; }
    const base = root.nodeType === 1 ? root : document.body;
    if (!base) return;
    i18nAttrs(base);
    const w = document.createTreeWalker(base, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (w.nextNode()) nodes.push(w.currentNode);
    nodes.forEach(i18nTextNode);
    if (base.querySelectorAll) {
      const els = base.querySelectorAll("*");
      for (let i = 0; i < els.length; i++) i18nAttrs(els[i]);
    }
  } finally { /* 文本替换不触发 childList 观察，无需重入保护 */ }
}
function restoreI18n() {
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (w.nextNode()) {
    const n = w.currentNode;
    if (I18N_MEM.has(n)) {
      const v = I18N_MEM.get(n);
      if (typeof v === "string") n.nodeValue = v;
    }
    nodes.push(n);
  }
  const els = document.querySelectorAll("*");
  for (let i = 0; i < els.length; i++) {
    const orig = I18N_MEM.get(els[i]);
    if (!orig || typeof orig !== "object") continue;
    Object.keys(orig).forEach((a) => {
      if (typeof orig[a] === "string") els[i].setAttribute(a, orig[a]);
    });
  }
}
function setLang(lang, persist) {
  state.lang = lang === "en" ? "en" : "zh";
  I18N_ON = state.lang === "en";
  if (persist !== false) {
    try { localStorage.setItem("agentstack.lang", state.lang); } catch (e) { /* 只对本次生效 */ }
  }
  document.documentElement.lang = I18N_ON ? "en" : "zh-CN";
  document.documentElement.style.setProperty("--clamp-label", I18N_ON ? "Click to expand" : "点击展开");
  {
    // 标题跟随当前页签（切语言也保留页签名；初始 flow 用总览兜底）
    const tk = (state.tab && hasOwn(TAB_CN, state.tab)) ? state.tab : "overview";
    document.title = tr(TAB_CN[tk] || "控制台", TAB_EN[tk] || "Console") + " · agent-stack";
  }
  $$("#lang-seg button").forEach((b) => b.classList.toggle("on", b.dataset.lang === state.lang));
  if (I18N_ON) applyI18n(document.body);
  else restoreI18n();
  if (persist !== false) setTimeout(() => refreshAll(true), 0);
  requestAnimationFrame(() => {
    if (state.runtime) renderLogic(state.runtime);
    if (state.agents) renderAgents(state.agents);
    if (state.outbox) renderOutbox(state.outbox);
    if (state.projectTree) renderProjectTree(state.projectTree);
    if (state.projectSel) renderTreeDrawer();
    if (state.topics) renderProjectList(state.topics);
    const btn = $("#cc-mode"); if (btn) segSync(btn);
    syncSegs();
  });
}
const I18N_OBS = new MutationObserver((muts) => {
  if (!I18N_ON) return;
  for (const m of muts) {
    for (const n of m.addedNodes) {
      if (n.nodeType === 1 || n.nodeType === 3) applyI18n(n);
    }
  }
});

(async function boot() {
  syncNav();
  syncOverlayInert();
  setLang(state.lang, false);
  I18N_OBS.observe(document.body, { childList: true, subtree: true });
  const th = new URLSearchParams(location.search || "").get("theme");
  applyTheme(["light", "dark", "auto"].includes(th) ? th : (document.documentElement.dataset.pref || "auto"), false);
  window.addEventListener("error", (e) =>
    toast("页面脚本异常：" + (e.message || "未知"), "bad"));
  window.addEventListener("unhandledrejection", (e) =>
    toast("接口异常：" + (e.reason && e.reason.message || "未知"), "bad"));
  setInterval(() => { if (!document.hidden) refreshAll(); }, 5000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshAll(true); });
  requestAnimationFrame(syncSegs);
  await Promise.allSettled([refreshAll()]);
  fromHash();
  requestAnimationFrame(syncSegs);
})();
