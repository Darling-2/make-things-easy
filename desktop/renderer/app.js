// app.js — Make Things Easy 桌面端渲染层入口
// 壳：侧栏 + 标题栏 + 主视图；数据全部经 preload → 主进程 → 本机控制面 HTTP API。
import { h, icon, clear, topicState, relTime, fmtInt, fmtDuration, clip, createScope } from './dom.js';
import { setOverlayRoots, toast, openModal, confirmDialog, promptDialog, isModalOpen } from './overlay.js';

import * as CockpitView from './views/cockpit.js';
import * as ProjectsView from './views/projects.js';
import * as TopicsView from './views/topics.js';
import * as DeliveriesView from './views/deliveries.js';
import * as AgentsView from './views/agents.js';
import * as LiveView from './views/live.js';
import * as DiagnosticsView from './views/diagnostics.js';
import * as SettingsView from './views/settings.js';

const NAV = [
  { id: 'cockpit', icon: 'cockpit', label: '驾驶舱', title: '驾驶舱' },
  { id: 'projects', icon: 'topology', label: '项目', title: '项目' },
  { id: 'topics', icon: 'topics', label: '任务', title: '任务' },
  { id: 'deliveries', icon: 'deliveries', label: '交付物', title: '交付物' },
  { id: 'agents', icon: 'agents', label: '执行者', title: '执行者' },
  { id: 'live', icon: 'live', label: '实时', title: '实时' },
  { id: 'diagnostics', icon: 'diagnostics', label: '诊断', title: '诊断' },
  { id: 'settings', icon: 'settings', label: '设置', title: '设置' },
];

const VIEW_MODULES = {
  cockpit: CockpitView,
  projects: ProjectsView,
  topics: TopicsView,
  deliveries: DeliveriesView,
  agents: AgentsView,
  live: LiveView,
  diagnostics: DiagnosticsView,
  settings: SettingsView,
};

const state = {
  info: null,
  backend: { phase: 'starting', repo: '', error: '' },
  themeSource: 'system',
  view: 'cockpit',
  topic: '',
  unit: '',
  session: '',
  crumbs: [],
  sidebarCollapsed: false,
  topics: [],
  cockpit: null,
  overview: null,
  readyHandled: false,
  refreshing: false,
  activeView: null,
  mountedOnce: false,
};

let pollHandle = null;
let pollGeneration = 0;
let pollFailures = 0;
let viewEpoch = 0;
let currentBundle = null;
// 应用级资源：全局快捷键、页面可见性、IPC 退订（窗口生命周期内常驻）。
const appScope = createScope('app');

// ── API 封装 ──────────────────────────────────────────────────────

async function apiGet(path) {
  const res = await window.mte.api.get(path);
  if (!res || !res.ok) {
    const err = new Error((res && res.error) || '请求失败');
    err.status = res && res.status;
    throw err;
  }
  return res.data;
}

async function apiPost(path, body) {
  const res = await window.mte.api.post(path, body);
  if (!res || !res.ok) {
    const detail = (res && res.data && (res.data.why || res.data.error)) || (res && res.error) || '操作失败';
    throw new Error(detail);
  }
  return res.data;
}

const ctx = {
  state,
  api: { get: apiGet, post: apiPost },
  navigate,
  toast,
  confirm: confirmDialog,
  prompt: promptDialog,
  refresh: (opts) => refreshAll(opts),
  action: async (payload, okMessage = '已生效') => {
    const data = await apiPost('/api/console/action', payload);
    toast(okMessage, 'ok');
    await refreshAll({ force: true });
    return data;
  },
  cockpitAction: async (payload, okMessage = '已生效') => {
    const data = await apiPost('/api/console/cockpit_action', payload);
    toast(okMessage, 'ok');
    await refreshAll({ force: true });
    return data;
  },
  actionRaw: (payload) => apiPost('/api/console/action', payload),
  cockpitActionRaw: (payload) => apiPost('/api/console/cockpit_action', payload),
  flow: (verb, topic, text) => window.mte.app.flow(verb, topic, text),
  openTopic: (name) => navigate({ view: 'topics', topic: name }),
  // 层级小窗口把当前路径同步到标题栏面包屑；切视图时由 mountView 清空。
  setCrumbs: (items) => {
    state.crumbs = Array.isArray(items) ? items.filter((c) => c && c.label) : [];
    renderTitlebar();
  },
  setTopic: (name) => {
    state.topic = name || '';
    window.mte.app.setSetting('lastTopic', state.topic);
    renderSidebar();
    renderTitlebar();
  },
  openComposer,
  openPalette,
  copy: async (text, label = '已复制') => {
    await window.mte.app.copy(String(text ?? ''));
    toast(label, 'ok');
  },
  errorBlock: (err, retry) => {
    const msg = err && err.message ? err.message : String(err || '未知错误');
    return h('div', { class: 'card bad' },
      h('div', { class: 'row' }, icon('alert', 16, 'bad'), h('b', { text: '读取失败' })),
      h('div', { class: 'small muted', style: { marginTop: '6px' }, text: msg }),
      retry ? h('div', { class: 'actions-row' },
        h('button', { class: 'btn sm', on: { click: () => retry() } }, icon('refresh', 13), '重试'),
      ) : null,
    );
  },
};

// ── 主题 ──────────────────────────────────────────────────────────

function applyTheme(dark) {
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
}

// ── 侧栏 ──────────────────────────────────────────────────────────

function sidebarSummary() {
  const ck = state.cockpit;
  const tasks = ck && Array.isArray(ck.tasks) ? ck.tasks : [];
  const attentionIds = new Set((ck && Array.isArray(ck.attention) ? ck.attention : []).map((a) => a.task).filter(Boolean));
  const byCode = new Map();
  const staleIds = new Set();
  for (const t of tasks) {
    byCode.set(t.id, (t.state && t.state.code) || '');
    if (t.freshness && t.freshness.stale) staleIds.add(t.id);
  }
  const attention = [];
  const running = [];
  const recent = [];
  const sorted = [...state.topics].sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
  for (const t of sorted) {
    const code = byCode.get(t.name) || topicState(t).code;
    const stale = staleIds.has(t.name);
    if (attentionIds.has(t.name) || code === 'needs_you') attention.push({ topic: t, code, stale });
    else if (code === 'running' || code === 'paused' || code === 'queued') running.push({ topic: t, code, stale });
    else recent.push({ topic: t, code, stale });
  }
  return { attention, running, recent: recent.slice(0, 28), needsYou: attention.length, runningCount: running.length };
}

function topicRow(item) {
  const { topic, code, stale } = item;
  const st = topicState(topic);
  // running 但超过 1 小时没更新：别再说「运行中」，标成疑似停滞提醒人看一眼。
  const stalled = Boolean(stale) && (code === 'running' || code === 'blocked');
  const tone = code === 'needs_you' ? 'warn' : code === 'failed' ? 'bad' : stalled ? 'warn' : st.tone;
  const label = code === 'needs_you' ? '需要你' : stalled ? '疑似停滞' : st.label;
  const wss = topic.workstreams || {};
  const pct = wss.total ? Math.min(100, Math.round((Number(wss.succeeded) || 0) / Number(wss.total) * 100)) : 0;
  return h('button', {
    class: `topic-row ${state.view === 'topics' && state.topic === topic.name ? 'on' : ''}`,
    title: clip(topic.goal || topic.name, 220),
    dataset: { topic: topic.name },
    on: { click: () => navigate({ view: 'topics', topic: topic.name }) },
  },
    h('span', { class: `dot ${tone}` }),
    h('span', { class: 'topic-row-body' },
      h('span', { class: 'topic-row-name', text: topic.name }),
      h('span', { class: 'topic-row-sub' },
        h('span', { class: (code === 'needs_you' || stalled) ? 'warn' : '', text: label }),
        h('span', { text: '·' }),
        h('span', { text: relTime(topic.updated_at) }),
      ),
      wss.total ? h('span', { class: 'side-mini-bar' }, h('i', { style: { width: `${pct}%` } })) : null,
    ),
  );
}

function renderSidebar() {
  const el = document.getElementById('sidebar');
  if (!el) return;
  const prevList = el.querySelector('.topic-list');
  const prevScroll = prevList ? prevList.scrollTop : 0;

  const summary = sidebarSummary();
  const ck = state.cockpit;
  const nav = h('div', { class: 'sidebar-nav' });
  for (const [label, items] of [['你的任务', NAV.slice(0, 4)], ['系统与运行', NAV.slice(4)]]) {
    const group = h('div', { class: 'nav-group' });
    group.appendChild(h('div', { class: 'nav-group-label', text: label }));
    for (const item of items) {
      let count = null;
      let countClass = 'nav-count';
      if (item.id === 'cockpit' && summary.needsYou > 0) {
        count = summary.needsYou;
        countClass += ' attention';
      } else if (item.id === 'topics' && state.topics.length) {
        count = state.topics.length;
      }
      group.appendChild(h('button', {
        class: `nav-item ${state.view === item.id ? 'on' : ''}`,
        title: item.label,
        dataset: { view: item.id },
        attrs: state.view === item.id ? { 'aria-current': 'page' } : {},
        on: { click: () => navigate({ view: item.id, topic: '' }) },
      },
        icon(item.icon, 16),
        h('span', { class: 'nav-label', text: item.label }),
        count !== null ? h('span', { class: countClass, text: String(count) }) : null,
      ));
    }
    nav.appendChild(group);
  }

  const list = h('div', { class: 'topic-list' });
  const groups = [
    ['需要你决定', summary.attention],
    ['正在推进', summary.running],
    ['最近', summary.recent],
  ];
  let rendered = 0;
  for (const [title, items] of groups) {
    if (!items.length) continue;
    list.appendChild(h('div', { class: `side-group-title ${title === '需要你决定' ? 'attention' : ''}`.trim() },
      h('span', { text: title }),
      h('span', { class: 'mono', text: String(items.length) }),
    ));
    for (const item of items) list.appendChild(topicRow(item));
    rendered += items.length;
  }
  if (!rendered) list.appendChild(h('div', { class: 'side-empty', text: state.backend.phase === 'ready' ? '还没有任务' : '等待控制面…' }));
  list.scrollTop = prevScroll;

  const backend = state.backend || {};
  const repoName = backend.repo ? backend.repo.split('/').filter(Boolean).slice(-1)[0] : 'agent-stack';
  const version = state.info ? state.info.version : '';

  const foot = h('div', { class: 'sidebar-foot' },
    h('div', { class: 'side-foot-row' },
      h('span', { class: 'ellipsis mono', title: backend.repo || '' }, repoName),
      h('button', {
        class: 'side-add',
        title: '命令面板 (⌘K)',
        attrs: { 'aria-label': '打开命令面板' },
        on: { click: () => openPalette() },
      }, icon('search', 13)),
    ),
  );

  clear(el);
  el.append(
    h('div', { class: 'sidebar-brand' },
      h('span', { class: 'brand-mark' }, icon('brand', 18)),
      h('div', { class: 'brand-text' },
        h('b', { text: 'Make Things Easy' }),
        h('small', { text: '多智能体交付工作台' }),
      ),
      h('span', { class: 'brand-ver mono', text: version ? `v${version}` : '' }),
    ),
    nav,
    h('div', { class: 'sidebar-topics' },
      h('div', { class: 'side-topics-head' },
        h('span', { class: 'side-label', text: '工作区任务' }),
        h('button', { class: 'side-add', title: '新建任务 (⌘N)', attrs: { 'aria-label': '新建任务' }, on: { click: openComposer } }, icon('plus', 13)),
      ),
      list,
    ),
    foot,
  );
  renderStatusBar();
}

function renderStatusBar() {
  const el = document.getElementById('statusbar');
  if (!el) return;
  const b = state.backend || {};
  const phase = b.phase || 'starting';
  const phaseText = phase === 'ready' ? '已连接'
    : phase === 'starting' ? '启动中…'
      : phase === 'needs-repo' ? '待选仓库'
        : phase === 'needs-python' ? '缺 Python' : '未连接';
  const ov = state.overview || {};
  const health = ov.health || {};
  const mem = health.mem_avail_mb !== null && health.mem_avail_mb !== undefined
    ? `${(Number(health.mem_avail_mb) / 1024).toFixed(1)} GB` : '—';
  const summary = sidebarSummary();
  clear(el);
  el.append(
    h('button', { class: 'sb-item sb-conn', title: b.error || '本机回环控制面', on: { click: () => navigate({ view: 'settings' }) } },
      h('span', { class: `conn-dot${phase === 'ready' ? '' : phase === 'starting' ? ' starting' : ' error'}` }),
      h('span', { text: phaseText }),
      b.port ? h('span', { class: 'mono sb-dim', text: `:${b.port}` }) : null,
    ),
    h('span', { class: 'sb-sep' }),
    h('span', { class: 'sb-item', title: '系统当前可用内存', text: `可用内存 ${mem}` }),
    h('span', { class: 'sb-sep' }),
    h('span', { class: 'sb-item', text: `${state.topics.length} 个任务` }),
    h('span', { class: `sb-item ${summary.needsYou ? 'warn' : ''}`.trim(), text: `待你处理 ${summary.needsYou}` }),
    h('span', { class: 'grow' }),
    h('span', { class: 'sb-item sb-hint', text: '⌘K 命令面板' }),
  );
}

// ── 标题栏 ────────────────────────────────────────────────────────

function renderTitlebar() {
  const el = document.getElementById('titlebar');
  if (!el) return;
  // 轮询重绘会重建按钮：记住焦点键（aria-label/title），重建后原位归还，
  // 否则正在用键盘的用户焦点会掉到 body。
  const prevFocus = el.contains(document.activeElement) ? document.activeElement : null;
  const focusKey = prevFocus ? (prevFocus.getAttribute('aria-label') || prevFocus.title || '') : '';
  const meta = NAV.find((v) => v.id === state.view) || NAV[0];
  const crumbs = h('div', { class: 'tb-crumbs' },
    icon(meta.icon, 15, 'tb-ic'),
    h('span', { class: 'tb-view', text: meta.title }),
  );
  // 标题栏只保留「在哪 · 哪个任务 · 当前层级路径」，不重复页面里已有的解释文案。
  if ((state.view === 'topics' || state.view === 'projects') && state.topic) crumbs.appendChild(h('span', { class: 'tb-sub', text: state.topic }));
  for (const crumb of state.crumbs) {
    crumbs.appendChild(h('span', { class: 'tb-sep', text: '›', attrs: { 'aria-hidden': 'true' } }));
    crumbs.appendChild(h('button', {
      class: 'tb-crumb',
      text: crumb.label,
      title: crumb.label,
      attrs: { 'aria-label': `返回 ${crumb.label}` },
      on: { click: () => crumb.run && crumb.run() },
    }));
  }

  clear(el);
  el.append(
    h('button', { class: 'tb-btn', title: '切换侧栏 (⌥⌘S)', attrs: { 'aria-label': '切换侧栏', 'aria-expanded': state.sidebarCollapsed ? 'false' : 'true' }, on: { click: toggleSidebar } }, icon('sidebar', 16)),
    crumbs,
    h('div', { class: 'tb-actions' },
      h('button', { class: 'tb-btn', title: '搜索与命令 (⌘K)', attrs: { 'aria-label': '搜索与命令' }, on: { click: () => openPalette() } }, icon('search', 16)),
      h('button', { class: 'tb-btn', title: '刷新 (⌘R)', attrs: { 'aria-label': '刷新' }, on: { click: () => refreshAll({ force: true, toast: true }) } }, icon('refresh', 15)),
      h('button', { class: 'tb-new', title: '新建任务 (⌘N)', on: { click: openComposer } },
        icon('plus', 14),
        h('span', { text: '新建任务' }),
        h('span', { class: 'tb-kbd', text: '⌘N' }),
      ),
    ),
  );
  if (focusKey) {
    const again = [...el.querySelectorAll('button')]
      .find((b) => (b.getAttribute('aria-label') || b.title || '') === focusKey);
    if (again) again.focus({ preventScroll: true });
  }
}

function toggleSidebar() {
  state.sidebarCollapsed = !state.sidebarCollapsed;
  document.getElementById('app').classList.toggle('sidebar-collapsed', state.sidebarCollapsed);
  const toggle = document.querySelector('#titlebar .tb-btn[aria-label="切换侧栏"]');
  if (toggle) toggle.setAttribute('aria-expanded', state.sidebarCollapsed ? 'false' : 'true');
  window.mte.app.setSetting('sidebarCollapsed', state.sidebarCollapsed);
}

// ── 导航与视图生命周期 ───────────────────────────────────────────

function navigate({ view, topic, unit, session } = {}) {
  const nextView = view || state.view;
  const targetView = NAV.some((v) => v.id === nextView) ? nextView : 'cockpit';
  const nextTopic = topic !== undefined ? topic : state.topic;
  const changed = targetView !== state.view || nextTopic !== state.topic;
  state.view = targetView;
  state.topic = nextTopic || '';
  state.unit = unit || '';
  state.session = session || '';
  window.mte.app.setSetting('lastView', state.view);
  if (state.topic) window.mte.app.setSetting('lastTopic', state.topic);
  renderSidebar();
  if (changed || !currentBundle) {
    mountView();
    refreshAll({ force: true }).catch(() => {});
  } else {
    renderTitlebar();
  }
}

function mountView() {
  if (currentBundle && typeof currentBundle.destroy === 'function') {
    try {
      currentBundle.destroy();
    } catch {
      // 旧视图清理失败不影响新视图
    }
  }
  viewEpoch += 1;
  state.crumbs = [];
  const container = document.getElementById('view');
  clear(container);
  container.scrollTop = 0;
  const page = h('div', { class: 'page' });
  container.appendChild(page);
  const mod = VIEW_MODULES[state.view] || VIEW_MODULES.cockpit;
  currentBundle = mod.mount(ctx, page, { topic: state.topic, unit: state.unit, session: state.session });
  state.activeView = currentBundle;
  renderTitlebar();
}

async function refreshAll({ force = false, toast: withToast = false } = {}) {
  if (!state.backend || state.backend.phase !== 'ready') return false;
  if (state.refreshing) return true; // 上一轮仍在飞：跳过，不算失败
  state.refreshing = true;
  const epoch = viewEpoch;
  let viewError = null;
  let sidebarOk = true;
  try {
    sidebarOk = await refreshSidebarData().catch(() => false);
    if (epoch !== viewEpoch) return false; // 刷新途中已切视图：旧结果不再落 UI
    if (currentBundle && typeof currentBundle.refresh === 'function') {
      try {
        await currentBundle.refresh(force);
      } catch (err) {
        viewError = err;
        // 仅当视图仍挂载时展示错误，避免旧请求把错误写到新视图。
        if (epoch === viewEpoch && currentBundle && currentBundle.showError) {
          currentBundle.showError(err);
        }
      }
    }
    if (withToast && epoch === viewEpoch) {
      toast(viewError ? `刷新失败：${viewError.message}` : '已刷新', viewError ? 'bad' : 'ok', 2200);
    }
  } finally {
    state.refreshing = false;
  }
  return sidebarOk && !viewError;
}

let overviewAt = 0;

async function refreshSidebarData() {
  const [cockpitRes, topicsRes] = await Promise.allSettled([
    apiGet('/api/console/cockpit'),
    apiGet('/api/console/topics'),
  ]);
  if (cockpitRes.status === 'fulfilled' && cockpitRes.value) state.cockpit = cockpitRes.value;
  if (topicsRes.status === 'fulfilled' && topicsRes.value) state.topics = topicsRes.value.topics || [];
  renderSidebar();
  pushSummary();
  if (Date.now() - overviewAt > 12000) {
    overviewAt = Date.now();
    apiGet('/api/console/overview').then((value) => {
      if (value) {
        state.overview = value;
        renderSidebar();
      }
    }).catch(() => {});
  }
  return cockpitRes.status === 'fulfilled' || topicsRes.status === 'fulfilled';
}

function pushSummary() {
  const ck = state.cockpit;
  if (!ck) return;
  const attention = (ck.attention || []).map((a) => ({
    id: a.id || '',
    task: a.task || '',
    question: a.question || a.problem || '',
    problem: a.problem || '',
  }));
  const counts = ck.counts || {};
  const needsYou = Math.max(attention.length, Number(counts.needs_you) || 0);
  window.mte.app.updateSummary({
    needsYou,
    running: Number(counts.running) || 0,
    failed: Number(counts.failed) || 0,
    verdict: ck.verdict || '',
    attention,
  });
}

const DEFAULT_POLL_MS = 4000;
const HIDDEN_POLL_MS = 30000;
const MAX_BACKOFF_MS = 30000;

function basePollMs() {
  const ms = Number(state.info && state.info.settings && state.info.settings.pollMs);
  return Math.max(1500, Math.min(60000, ms || DEFAULT_POLL_MS));
}

/** 连续失败时指数退避（4s→8s→16s→30s 封顶），避免后端抖动时请求风暴。 */
function currentDelayMs(hidden = false) {
  if (hidden) return Math.max(basePollMs(), HIDDEN_POLL_MS);
  if (pollFailures <= 0) return basePollMs();
  return Math.min(MAX_BACKOFF_MS, basePollMs() * (2 ** Math.min(pollFailures, 4)));
}

function schedulePoll(delayMs) {
  stopPolling();
  const generation = ++pollGeneration;
  pollHandle = appScope.timeout(() => {
    pollHandle = null;
    if (generation !== pollGeneration) return;
    void runPollCycle(generation);
  }, delayMs);
}

async function runPollCycle(generation) {
  if (generation !== pollGeneration) return;
  if (document.hidden) {
    schedulePoll(currentDelayMs(true));
    return;
  }
  if (!state.backend || state.backend.phase !== 'ready') {
    schedulePoll(basePollMs());
    return;
  }
  let ok = false;
  try {
    ok = await refreshAll({ force: false });
  } catch {
    ok = false;
  }
  if (generation !== pollGeneration) return;
  pollFailures = ok ? 0 : pollFailures + 1;
  schedulePoll(currentDelayMs(false));
}

function startPolling() {
  pollFailures = 0;
  schedulePoll(basePollMs());
}

function stopPolling() {
  pollGeneration += 1;
  if (pollHandle) {
    pollHandle.cancel();
    pollHandle = null;
  }
}

/** 窗口从后台恢复：立即补一次刷新并重置退避，不必等下一个轮询间隔。 */
function resumePollingImmediately() {
  if (!state.backend || state.backend.phase !== 'ready') return;
  pollFailures = 0;
  pollGeneration += 1;
  if (pollHandle) {
    pollHandle.cancel();
    pollHandle = null;
  }
  const generation = pollGeneration;
  refreshAll({ force: true }).then((ok) => {
    if (generation !== pollGeneration) return;
    pollFailures = ok ? 0 : pollFailures + 1;
    schedulePoll(currentDelayMs(false));
  }).catch(() => {
    if (generation === pollGeneration) schedulePoll(currentDelayMs(false));
  });
}

// ── 启动遮罩 / 状态提示 ─────────────────────────────────────────

function showBootCard({ title, text, actions = [], log = '', meta = '', markIcon = 'brand' }) {
  const boot = document.getElementById('boot');
  clear(boot);
  boot.classList.add('show');
  boot.appendChild(h('div', { class: 'boot-card' },
    h('div', { class: 'boot-mark' }, icon(markIcon, 22)),
    h('div', { class: 'boot-title', text: title }),
    h('div', { class: 'boot-text', text }),
    actions.length ? h('div', { class: 'boot-actions' }, actions) : null,
    log ? h('pre', { class: 'boot-log', text: log }) : null,
    meta ? h('div', { class: 'boot-meta', text: meta }) : null,
  ));
}

function showBootSpinner(title = '正在启动本机控制面', text = '连接 agent-stack 数据层（仅本地回环）。首次拉起通常需要一两秒。') {
  const boot = document.getElementById('boot');
  clear(boot);
  boot.classList.add('show');
  boot.appendChild(h('div', { class: 'boot-card' },
    h('div', { class: 'boot-mark' }, icon('brand', 22)),
    h('div', { class: 'boot-title', text: title }),
    h('div', { class: 'boot-text', text }),
    h('div', { class: 'loading' }, h('span', { class: 'spinner' }), h('span', { text: '正在等待控制面响应…' })),
  ));
}

function hideBoot() {
  const boot = document.getElementById('boot');
  boot.classList.remove('show');
  clear(boot);
}

function renderBanner() {
  const host = document.getElementById('banner');
  clear(host);
  const phase = state.backend.phase;
  const hadData = Boolean(state.cockpit || state.topics.length);
  if (phase === 'ready' || !hadData) return;
  if (phase === 'starting') {
    host.appendChild(h('div', { class: 'banner' },
      h('span', { class: 'spinner' }),
      h('span', { class: 'grow', text: state.backend.error || '控制面重启中，界面保留上一帧数据…' }),
    ));
    return;
  }
  host.appendChild(h('div', { class: 'banner bad' },
    icon('alert', 15, 'bad'),
    h('span', { class: 'grow', text: state.backend.error || '本机控制面已断开' }),
    h('button', { class: 'btn sm', on: { click: () => window.mte.app.restartBackend() } }, icon('refresh', 12), '重试'),
  ));
}

function renderBackendState() {
  const phase = state.backend.phase;
  const boot = document.getElementById('boot');
  const hadData = Boolean(state.cockpit || state.topics.length);
  renderBanner();
  if (phase === 'ready') {
    hideBoot();
    return;
  }
  if (phase === 'starting') {
    if (hadData) {
      hideBoot();
      return;
    }
    showBootSpinner(state.backend.error || undefined);
    return;
  }
  if (phase === 'needs-repo') {
    showBootCard({
      title: '选择 agent-stack 仓库目录',
      text: '桌面端需要本机源码目录来启动只读数据层。请选择包含 scripts/agent-dashboard.py 与 config/frozen.json 的本地仓库目录。',
      actions: [
        h('button', { class: 'btn primary', on: { click: () => window.mte.app.pickRepo() } }, icon('folder', 14), '选择仓库目录…'),
        h('button', { class: 'btn ghost', on: { click: () => window.mte.app.openLogs() } }, '查看日志'),
      ],
      log: (state.backend.logTail || []).join('\n'),
      meta: state.backend.error || '',
      markIcon: 'folder',
    });
    return;
  }
  if (phase === 'needs-python') {
    showBootCard({
      title: '需要 Python 3.10+ 解释器',
      text: '找不到可用的 Python。推荐保留本机 conda 环境 make-things-easy，或把解释器路径写进环境变量 MTE_PYTHON 后重新启动桌面端。',
      actions: [
        h('button', { class: 'btn primary', on: { click: () => window.mte.app.restartBackend() } }, icon('refresh', 14), '重新检测'),
        h('button', { class: 'btn ghost', on: { click: () => window.mte.app.openLogs() } }, '查看日志'),
      ],
      log: (state.backend.logTail || []).join('\n'),
      meta: state.backend.repo ? `仓库：${state.backend.repo}` : '',
      markIcon: 'terminal',
    });
    return;
  }
  showBootCard({
    title: '本机控制面连接失败',
    text: state.backend.error || '控制面未能启动或被异常终止。',
    actions: [
      h('button', { class: 'btn primary', on: { click: () => window.mte.app.restartBackend() } }, icon('refresh', 14), '重试'),
      h('button', { class: 'btn', on: { click: () => window.mte.app.pickRepo() } }, icon('folder', 14), '选择仓库目录…'),
      h('button', { class: 'btn ghost', on: { click: () => window.mte.app.openLogs() } }, '查看日志'),
    ],
    log: (state.backend.logTail || []).join('\n'),
    meta: [state.backend.repo, state.backend.python].filter(Boolean).join(' · '),
    markIcon: 'alert',
  });
  if (!hadData) boot.classList.add('show');
}

function setBackend(next) {
  state.backend = next || { phase: 'starting' };
  renderSidebar();
  renderBackendState();
  if (state.backend.phase === 'ready') {
    if (!state.readyHandled) {
      state.readyHandled = true;
      startPolling();
      mountView();
      refreshAll({ force: true }).catch(() => {});
    }

  } else {
    // 后端未就绪（启动中/失败/断连）时不发轮询请求，避免空转与重试风暴；
    // 恢复 ready 后由上面的分支重新启动。
    state.readyHandled = false;
    stopPolling();
  }
}

// ── 新建任务 ──────────────────────────────────────────────────────

function openComposer() {
  const textarea = h('textarea', {
    class: 'input-area',
    placeholder: '要交付什么，怎样算完成？\n例如：实现 textstat 模块（word_count / longest_word / top_words），并写 unittest 验证。',
    rows: 7,
  });
  const error = h('div', { class: 'field-error', role: 'alert', attrs: { 'aria-live': 'assertive' }, text: '' });
  const submitLabel = h('span', { text: '提交任务' });
  const submitBtn = h('button', { class: 'btn primary' }, icon('send', 14), submitLabel);
  const cancelBtn = h('button', { class: 'btn', text: '取消', on: { click: () => handle.close() } });
  const dialog = h('div', { class: 'modal-card wide composer', role: 'dialog', attrs: { 'aria-modal': 'true', 'aria-label': '新建任务' } },
    h('div', { class: 'modal-head' }, h('div', { class: 'modal-title', text: '新建任务' })),
    h('div', { class: 'modal-body' },
      h('label', { class: 'field' },
        h('span', { class: 'field-label', text: '任务目标' }),
        textarea,
        error,
      ),
    ),
    h('div', { class: 'modal-foot' }, h('span', { class: 'small faint grow', text: '⌘↵ 提交' }), cancelBtn, submitBtn),
  );
  const handle = openModal(dialog);

  async function submit() {
    const goal = textarea.value.trim();
    if (!goal) {
      error.textContent = '请先写下任务目标';
      textarea.focus();
      return;
    }
    submitBtn.disabled = true;
    submitLabel.textContent = '提交中…';
    try {
      const data = await apiPost('/api/console/action', { action: 'submit', goal });
      handle.close();
      toast(`已提交：${data.topic || '新任务'}`, 'ok');
      state.topic = data.topic || '';
      navigate({ view: 'topics', topic: state.topic });
      refreshSidebarData().catch(() => {});
    } catch (err) {
      error.textContent = err.message || '提交失败';
      submitBtn.disabled = false;
      submitLabel.textContent = '提交任务';
    }
  }

  submitBtn.addEventListener('click', submit);
  textarea.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      submit();
    }
  });
  setTimeout(() => textarea.focus(), 50);
}

// ── 命令面板 ──────────────────────────────────────────────────────

function paletteEntries() {
  const entries = [];
  for (const item of NAV) {
    entries.push({
      id: `view:${item.id}`,
      group: '跳转',
      label: item.label,
      hint: `⌘${NAV.indexOf(item) + 1}`,
      icon: item.icon,
      run: () => navigate({ view: item.id }),
    });
  }
  entries.push(
    { id: 'act:new', group: '动作', label: '新建任务…', hint: '⌘N', icon: 'plus', run: openComposer },
    { id: 'act:refresh', group: '动作', label: '刷新数据', hint: '⌘R', icon: 'refresh', run: () => refreshAll({ force: true, toast: true }) },
    {
      id: 'act:theme',
      group: '动作',
      label: '切换外观（跟随系统 / 浅色 / 深色）',
      icon: 'settings',
      run: async () => {
        const order = ['system', 'light', 'dark'];
        const cur = (state.info && state.info.settings && state.info.settings.theme) || 'system';
        const next = order[(order.indexOf(cur) + 1) % order.length];
        const res = await window.mte.app.setSetting('theme', next);
        if (res && res.settings) {
          state.info.settings = res.settings;
          toast(`外观：${{ system: '跟随系统', light: '浅色', dark: '深色' }[next]}`, 'ok');
        }
      },
    },
    { id: 'act:repo', group: '动作', label: '打开仓库目录', icon: 'folder', run: () => window.mte.app.reveal('repo') },
    { id: 'act:deliverables', group: '动作', label: '打开交付目录', icon: 'folder', run: () => window.mte.app.reveal('deliverables') },
    { id: 'act:topics', group: '动作', label: '打开任务目录', icon: 'folder', run: () => window.mte.app.reveal('topics') },
    { id: 'act:restart', group: '动作', label: '重启本机控制面', icon: 'refresh', run: () => window.mte.app.restartBackend() },
  );
  // 快捷键速查：点击即执行；`?` 直接打开并预过滤到本组。
  entries.push(
    { id: 'key:palette', group: '快捷键', label: '命令面板', hint: '⌘K', icon: 'search', run: () => {} },
    { id: 'key:new', group: '快捷键', label: '新建任务', hint: '⌘N', icon: 'plus', run: openComposer },
    { id: 'key:refresh', group: '快捷键', label: '刷新数据', hint: '⌘R', icon: 'refresh', run: () => refreshAll({ force: true, toast: true }) },
    { id: 'key:views', group: '快捷键', label: '切换视图 驾驶舱…设置', hint: '⌘1–8', icon: 'sidebar', run: () => {} },
    { id: 'key:sidebar', group: '快捷键', label: '切换侧栏', hint: '⌥⌘S', icon: 'sidebar', run: () => toggleSidebar() },
    { id: 'key:back', group: '快捷键', label: '层级小窗口退一层', hint: '⌘[', icon: 'back', run: () => {} },
    { id: 'key:esc', group: '快捷键', label: '退一层 / 关闭窗口', hint: 'Esc', icon: 'x', run: () => {} },
    { id: 'key:submit', group: '快捷键', label: '提交任务（新建任务弹窗内）', hint: '⌘↵', icon: 'send', run: openComposer },
  );
  const seen = new Set();
  for (const topic of state.topics) {
    if (seen.has(topic.name)) continue;
    seen.add(topic.name);
    const st = topicState(topic);
    entries.push({
      id: `topic:${topic.name}`,
      group: '任务',
      label: topic.name,
      sub: clip(topic.goal, 64),
      hint: st.label,
      icon: 'topics',
      run: () => navigate({ view: 'topics', topic: topic.name }),
    });
  }
  return entries;
}

// ── 命令面板：模糊匹配 + 上下文优先 + 最近使用 ────────────────────
const PALETTE_RECENT_KEY = 'mte.palette.recent';

function recentIds() {
  try {
    const raw = JSON.parse(localStorage.getItem(PALETTE_RECENT_KEY) || '[]');
    return Array.isArray(raw) ? raw.filter((x) => typeof x === 'string').slice(0, 8) : [];
  } catch {
    return []; // 隐私模式：仅会话内生效
  }
}

function pushRecent(id) {
  if (!id) return;
  try {
    const next = [id, ...recentIds().filter((x) => x !== id)].slice(0, 8);
    localStorage.setItem(PALETTE_RECENT_KEY, JSON.stringify(next));
  } catch {
    // 写不进就只在当前会话生效
  }
}

/** 子序列模糊匹配打分：前缀 > 包含 > 子序列；命中越早、越连续分越高。 */
function paletteScore(entry, q) {
  if (!q) return 0;
  const hay = `${entry.label} ${entry.sub || ''} ${entry.hint || ''} ${entry.group}`.toLowerCase();
  const label = entry.label.toLowerCase();
  const idx = label.indexOf(q);
  if (idx === 0) return 120;
  if (idx > 0) return 100 - Math.min(30, idx);
  const pos = hay.indexOf(q);
  if (pos >= 0) return 80 - Math.min(30, pos);
  // 子序列：按 label 逐字吞 q，连续命中加分
  let i = 0;
  let streak = 0;
  let best = 0;
  for (const ch of label) {
    if (i < q.length && ch === q[i]) {
      i += 1;
      streak += 1;
      best = Math.max(best, streak);
    } else {
      streak = 0;
    }
  }
  if (i < q.length) return -1;
  return 60 - Math.max(0, q.length - best) * 2;
}

function openPalette(initialQuery = '') {
  const listId = 'palette-list';
  const optionId = (index) => `palette-opt-${index}`;
  const input = h('input', {
    class: 'palette-input',
    type: 'text',
    placeholder: '搜索任务、视图或动作…（输入 ? 看快捷键）',
    autofocus: true,
    attrs: {
      role: 'combobox',
      'aria-expanded': 'true',
      'aria-controls': listId,
      'aria-autocomplete': 'list',
      'aria-label': '搜索命令、视图或任务',
    },
  });
  const list = h('div', { class: 'palette-list', id: listId, role: 'listbox', attrs: { 'aria-label': '匹配的命令与任务' } });
  let filtered = [];
  let active = 0;

  function render() {
    const raw = input.value.trim();
    const wantsKeys = raw.startsWith('?');
    const q = (wantsKeys ? raw.slice(1) : raw).trim().toLowerCase();
    const all = paletteEntries();
    const recent = new Set(recentIds());
    if (wantsKeys) {
      const keys = all.filter((e) => e.group === '快捷键');
      filtered = q ? keys.filter((e) => paletteScore(e, q) >= 0) : keys;
    } else if (!q) {
      // 空查询：最近使用置顶（换组名便于识别），其余按原分组顺序
      const head = all.filter((e) => recent.has(e.id)).map((e) => ({ ...e, group: '最近使用' }));
      filtered = [...head, ...all.filter((e) => !recent.has(e.id))];
    } else {
      filtered = all
        .map((e) => ({ entry: e, score: paletteScore(e, q) + (recent.has(e.id) ? 25 : 0) }))
        .filter((x) => x.score >= 0)
        .sort((a, b) => b.score - a.score)
        .map((x) => x.entry);
    }
    if (active >= filtered.length) active = Math.max(0, filtered.length - 1);
    clear(list);
    if (!filtered.length) {
      input.removeAttribute('aria-activedescendant');
      list.appendChild(h('div', { class: 'empty', role: 'status' }, h('div', { class: 'empty-title', text: '没有匹配项' })));
      return;
    }
    let lastGroup = '';
    filtered.forEach((entry, index) => {
      if (entry.group !== lastGroup) {
        lastGroup = entry.group;
        list.appendChild(h('div', { class: 'palette-group', role: 'presentation', text: entry.group }));
      }
      const row = h('div', {
        class: `palette-item ${index === active ? 'on' : ''}`,
        id: optionId(index),
        role: 'option',
        attrs: { 'aria-selected': index === active ? 'true' : 'false' },
        on: {
          mousemove: () => {
            if (active !== index) {
              active = index;
              updateActive();
            }
          },
          click: () => run(entry),
        },
      },
        icon(entry.icon || 'dot', 15),
        h('span', { class: 'ellipsis', text: entry.label }),
        entry.sub ? h('span', { class: 'faint small ellipsis', style: { maxWidth: '200px' }, text: entry.sub }) : null,
        entry.hint ? h('span', { class: 'p-hint', text: entry.hint }) : null,
      );
      list.appendChild(row);
    });
    updateActive();
  }

  function updateActive() {
    const rows = list.querySelectorAll('.palette-item');
    rows.forEach((row, i) => {
      row.classList.toggle('on', i === active);
      row.setAttribute('aria-selected', i === active ? 'true' : 'false');
    });
    const on = rows[active];
    if (on) {
      input.setAttribute('aria-activedescendant', on.id);
      on.scrollIntoView({ block: 'nearest' });
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  let handle = null;
  function run(entry) {
    if (!entry) return;
    pushRecent(entry.id);
    handle.close();
    setTimeout(() => entry.run(), 0);
  }

  const palette = h('div', { class: 'palette', role: 'dialog', attrs: { 'aria-modal': 'true', 'aria-label': '命令面板' } },
    h('div', { class: 'palette-input-wrap' }, icon('search', 17), input, h('span', { class: 'palette-kbd', text: 'ESC' })),
    list,
  );
  handle = openModal(palette);
  input.addEventListener('input', () => {
    active = 0;
    render();
  });
  input.addEventListener('keydown', (e) => {
    if (!filtered.length) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      active = Math.min(filtered.length - 1, active + 1);
      updateActive();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      active = Math.max(0, active - 1);
      updateActive();
    } else if (e.key === 'Home') {
      e.preventDefault();
      active = 0;
      updateActive();
    } else if (e.key === 'End') {
      e.preventDefault();
      active = filtered.length - 1;
      updateActive();
    } else if (e.key === 'Enter') {
      e.preventDefault();
      run(filtered[active]);
    }
  });
  if (initialQuery) {
    input.value = initialQuery;
  }
  render();
  setTimeout(() => input.focus(), 40);
}

// ── 主进程事件 ────────────────────────────────────────────────────

function handleMenuAction(payload) {
  const action = payload && payload.action;
  if (action === 'new-task') openComposer();
  else if (action === 'refresh') refreshAll({ force: true, toast: true });
  else if (action === 'palette') openPalette();
  else if (action === 'toggle-sidebar') toggleSidebar();
}

function bindMainEvents() {
  const unsubs = [
    window.mte.on.backend((next) => setBackend(next)),
    window.mte.on.theme((payload) => {
      if (payload && typeof payload.dark === 'boolean') applyTheme(payload.dark);
    }),
    window.mte.on.menu((payload) => handleMenuAction(payload)),
    window.mte.on.navigate((payload) => {
      if (!payload) return;
      if (payload.view) navigate({ view: payload.view });
      if (payload.action) handleMenuAction(payload);
      if (payload.task) navigate({ view: 'topics', topic: payload.task });
      else if (payload.attention) navigate({ view: 'cockpit' });
    }),
  ];
  appScope.onCleanup(() => unsubs.forEach((off) => { try { off && off(); } catch { /* 已退订 */ } }));

  appScope.listen(window, 'keydown', (e) => {
    // 弹窗打开时快捷键交给弹窗自己处理，避免叠出第二个弹窗或误跳视图。
    if (isModalOpen()) return;
    const mod = e.metaKey || e.ctrlKey;
    if (mod && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      openPalette();
    } else if (e.key === '?' && !mod && !e.altKey) {
      e.preventDefault();
      openPalette('快捷键');
    } else if (mod && e.key.toLowerCase() === 'n') {
      e.preventDefault();
      openComposer();
    } else if (mod && !e.shiftKey && /^[1-8]$/.test(e.key)) {
      const item = NAV[Number(e.key) - 1];
      if (item) {
        e.preventDefault();
        navigate({ view: item.id, topic: item.id === 'topics' ? state.topic : '' });
      }
    }
  });

  // 隐藏（最小化/切到其他应用）时降频；重新可见立即刷新，避免后台空转。
  appScope.listen(document, 'visibilitychange', () => {
    if (!document.hidden) resumePollingImmediately();
  });
}

// ── 启动 ──────────────────────────────────────────────────────────

async function boot() {
  setOverlayRoots({
    toasts: document.getElementById('toasts'),
    modal: document.getElementById('modal-root'),
  });
  bindMainEvents();
  state.info = await window.mte.app.info();
  const info = state.info;
  state.backend = info.backend || { phase: 'starting' };
  state.themeSource = (info.theme && info.theme.source) || 'system';
  state.sidebarCollapsed = Boolean(info.settings && info.settings.sidebarCollapsed);
  document.body.classList.add(`platform-${info.platform}`);
  document.getElementById('app').classList.toggle('sidebar-collapsed', state.sidebarCollapsed);
  if (info.theme && typeof info.theme.dark === 'boolean') applyTheme(info.theme.dark);

  const savedView = (info.settings && info.settings.lastView) || 'cockpit';
  state.view = NAV.some((v) => v.id === savedView) ? savedView : 'cockpit';
  state.topic = (info.settings && info.settings.lastTopic) || '';

  renderSidebar();
  renderTitlebar();
  renderBackendState();
  if (state.backend.phase === 'ready') setBackend(state.backend);
}

boot().catch((err) => {
  showBootCard({
    title: '桌面端初始化失败',
    text: (err && err.message) || String(err),
    actions: [h('button', { class: 'btn primary', on: { click: () => location.reload() } }, '重新加载')],
    markIcon: 'alert',
  });
});
