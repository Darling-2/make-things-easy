// 项目 — 合并自网页控制台「项目 / 拓扑」页：项目栏 + 阶段轨 + Quad Unit 树图表
// + 真实 agent 拓扑图 + 右侧抽屉（单元/节点/边的契约、检查、会话与事件）
import {
  h, icon, clear, append, pill, relTime, fmtTime, fmtInt, fmtTokens,
  clip, shortId, topicState, unitState, emptyState, loadingBlock, md, fmtBytes,
  humanPhase, humanTaskType, humanScore, humanBudget, expandableText, shortGoal,
  humanSpecKind, humanVerdict, humanEventDetail, tabAttrs, setupTablist, createScope,
} from '../dom.js';
import { UnitTreeGraph, PhasePipeline, countTreeUnits } from '../components/unit-tree.js';
import { TopologyGraph } from '../components/topology-graph.js';
import { messageBlock } from '../components/transcript.js';
import { normCard, statusOf, sessionHead, sessionItem, sortSessionRows } from '../components/session-card.js';
import { isModalOpen } from '../overlay.js';
import { LayeredWindowHost } from '../components/layered-window.js';

const ROLE_TEXT = {
  checker: '检查者', explorer: '探索者', planner: '规划者', executor: '执行者', assembler: '汇总者',
};

const FILTERS = [
  ['all', '全部'],
  ['live', '在跑'],
  ['attention', '待处理'],
  ['closed', '已结束'],
];

function readCollapsed(kind, topic) {
  try {
    const raw = JSON.parse(localStorage.getItem(`mte.fold.${kind}.${topic}`) || '[]');
    return new Set(Array.isArray(raw) ? raw : []);
  } catch {
    return new Set();
  }
}

function writeCollapsed(kind, topic, set) {
  try {
    localStorage.setItem(`mte.fold.${kind}.${topic}`, JSON.stringify([...set]));
  } catch {
    // 隐私模式：仅会话内生效
  }
}

function walkTree(root, fn) {
  if (!root) return;
  fn(root);
  for (const c of root.children || []) walkTree(c, fn);
  for (const r of root.reviews || []) walkTree(r, fn);
}

function topoStats(payload) {
  const stats = { nodes: 0, agents: 0, edges: (payload && payload.edges && payload.edges.length) || 0, reviews: 0 };
  if (!payload || !payload.tree) return stats;
  walkTree(payload.tree, (n) => {
    stats.nodes += 1;
    if (n.kind === 'agent') stats.agents += 1;
  });
  for (const c of payload.child_units || []) stats.nodes += 1;
  return stats;
}

export function mount(ctx, container, params) {
  const scope = createScope('projects');
  let selected = (params && params.topic) || ctx.state.topic || '';
  let activeTab = 'units'; // units | topology | overview
  let listQuery = '';
  let listFilter = 'all';
  let detail = null;
  let tree = null;
  let blackboard = null;
  let projectError = null;
  let projectLoading = false;
  let shellSig = '';
  let reqSeq = 0;
  let unitGraph = null;
  let topoGraph = null;
  let drawerEl = null;
  let drawer = null; // {type,id,tab,payload,error,loading,sessionKey,sessionData,sessionLoading,sessionError,node,edge}
  // 抽屉内的会话页与任务/交付物共用同一套层级小窗口引擎：卡片为底层，会话详情为嵌套层。
  let drawerLwWrap = null;
  let drawerLw = null;
  let collapsedUnits = new Set();
  let collapsedTopo = new Set();
  let folders = { units: null, topo: null };

  const enc = encodeURIComponent;

  function topicsList() {
    return Array.isArray(ctx.state.topics) ? ctx.state.topics : [];
  }

  function decorate() {
    const ck = ctx.state.cockpit;
    const byCode = new Map();
    if (ck && Array.isArray(ck.tasks)) {
      for (const t of ck.tasks) byCode.set(t.id, (t.state && t.state.code) || '');
    }
    const attn = new Set((ck && Array.isArray(ck.attention) ? ck.attention : []).map((a) => a.task).filter(Boolean));
    return topicsList().map((topic) => {
      const base = topicState(topic);
      const code = byCode.get(topic.name) || base.code;
      const st = code === 'needs_you' ? { label: '需要你', tone: 'warn' } : base;
      let group = 'closed';
      if (attn.has(topic.name) || code === 'needs_you' || code === 'failed') group = 'attention';
      else if (['running', 'paused', 'queued', 'blocked'].includes(code)) group = 'live';
      else group = 'closed';
      return { topic, code, st, group };
    });
  }

  function ensureSelected(items) {
    if (selected && items.some((it) => it.topic.name === selected)) return;
    const running = items.find((it) => it.group === 'live');
    selected = (running && running.topic.name) || (items[0] && items[0].topic.name) || '';
  }

  // ── 数据加载 ────────────────────────────────────────────────
  async function loadProject(force = false) {
    if (!selected) {
      detail = null;
      tree = null;
      blackboard = null;
      return;
    }
    const seq = ++reqSeq;
    projectLoading = !detail;
    try {
      const [d, t, bb] = await Promise.all([
        ctx.api.get(`/api/console/topic?name=${enc(selected)}`),
        ctx.api.get(`/api/console/project_tree?name=${enc(selected)}`).catch(() => null),
        ctx.api.get(`/api/console/blackboard?name=${enc(selected)}`).catch(() => null),
      ]);
      if (!scope.alive || seq !== reqSeq) return;
      detail = d;
      tree = t;
      blackboard = bb;
      projectError = null;
    } catch (err) {
      if (!scope.alive || seq !== reqSeq) return;
      projectError = err;
      detail = null;
      tree = null;
      blackboard = null;
    } finally {
      if (scope.alive && seq === reqSeq) projectLoading = false;
    }
  }

  function shellSignature() {
    const units = detail && detail.quad_tree ? countTreeUnits(detail.quad_tree) : null;
    const tStats = topoStats(tree);
    return JSON.stringify({
      selected, activeTab,
      phase: detail && detail.phase,
      control: detail && detail.control_state,
      outcome: detail && detail.terminal_outcome,
      units: units && { total: units.total, by: units.byPhase },
      topo: tStats,
      treeStates: tree && tree.tree ? (() => {
        const out = [];
        walkTree(tree.tree, (n) => out.push(`${n.id}:${n.state}:${(n.children || []).length}`));
        return out.join(',');
      })() : '',
      delivery: detail && detail.delivery && detail.delivery.ready,
      score: detail && detail.scorecard && detail.scorecard.score,
    });
  }

  // ── 抽屉 ───────────────────────────────────────────────────
  function applySavedDrawerWidth() {
    try {
      const saved = Number(ctx.state.info && ctx.state.info.settings && ctx.state.info.settings.drawerWidth);
      if (saved >= 340 && saved <= 680) drawerEl.style.width = `${Math.round(saved)}px`;
    } catch {
      // 设置缺失/损坏：保持默认宽度
    }
  }

  function attachDrawerResize() {
    const handle = h('div', { class: 'drawer-resize', attrs: { role: 'separator', 'aria-label': '拖拽调整面板宽度', 'aria-orientation': 'vertical' } });
    handle.addEventListener('pointerdown', (e) => {
      e.preventDefault();
      handle.setPointerCapture(e.pointerId);
      handle.classList.add('dragging');
      const startX = e.clientX;
      const startW = drawerEl.getBoundingClientRect().width;
      const maxW = Math.min(680, Math.max(340, window.innerWidth - 320));
      const onMove = (ev) => {
        const w = Math.max(340, Math.min(maxW, startW + (startX - ev.clientX)));
        drawerEl.style.width = `${Math.round(w)}px`;
      };
      const onUp = (ev) => {
        handle.classList.remove('dragging');
        handle.removeEventListener('pointermove', onMove);
        handle.removeEventListener('pointerup', onUp);
        try { handle.releasePointerCapture(ev.pointerId); } catch { /* 指针已释放 */ }
        const w = Math.max(340, Math.min(maxW, startW + (startX - ev.clientX)));
        window.mte.app.setSetting('drawerWidth', Math.round(w));
      };
      handle.addEventListener('pointermove', onMove);
      handle.addEventListener('pointerup', onUp);
    });
    drawerEl.appendChild(handle);
  }

  function ensureDrawerEl() {
    if (!drawerEl) {
      drawerEl = h('aside', { class: 'drawer', attrs: { role: 'complementary', 'aria-label': '详情面板' } });
      container.appendChild(drawerEl);
      applySavedDrawerWidth();
    }
    return drawerEl;
  }

  function closeDrawer() {
    drawer = null;
    if (drawerEl) drawerEl.classList.remove('on');
    if (unitGraph) unitGraph.select('');
    if (topoGraph) topoGraph.select(null, null);
    if (drawerLw && !drawerLw.empty()) drawerLw.close();
    ctx.setCrumbs([]);
  }

  function ensureDrawerLw() {
    if (!drawerLwWrap) drawerLwWrap = h('div', { class: 'lw-host drawer-lw' });
    if (!drawerLw) {
      drawerLw = new LayeredWindowHost(drawerLwWrap, {
        rootLabel: '详情会话层级',
        notify: (msg) => ctx.toast(msg, 'warn'),
        onChange: (stack) => ctx.setCrumbs(stack.map((f) => ({
          label: f.title,
          run: () => drawerLw && drawerLw.closeTo(f.id),
        }))),
      });
    }
    return drawerLwWrap;
  }

  function drawerSessionSpec(d, key) {
    const card = cardFor(key) || normCard({ key });
    return {
      id: 'drawer-session',
      kind: 'session',
      title: card.title || card.role_label || '会话',
      subtitle: '会话层 · 转录与详情',
      badge: '层级 2/2',
      render: (body) => {
        if (d.sessionError) return body.appendChild(ctx.errorBlock(d.sessionError, () => loadSession(key)));
        if (d.sessionLoading && !d.sessionData) return body.appendChild(loadingBlock('读取会话转录…'));
        if (!d.sessionData) return body.appendChild(emptyState('读取会话中', ''));
        const data = d.sessionData;
        body.appendChild(sessionHead(data.card || card, [
          ['会话键', key || '—'],
          data.session_id ? ['会话 id', data.session_id] : null,
          (data.card || card).goal ? ['目标', (data.card || card).goal] : null,
        ]));
        body.appendChild(h('div', { class: 'row wrap small faint', style: { marginBottom: '4px' } },
          h('span', { text: `${data.count || (data.messages || []).length} 条消息` }),
        ));
        const chat = h('div', { class: 'chat' });
        for (const m of data.messages || []) chat.appendChild(messageBlock(m));
        body.appendChild(chat);
        if (!(data.messages || []).length) body.appendChild(emptyState('该会话暂无消息', '记录还没写入。'));
      },
    };
  }

  function openDrawerSession(key, trigger) {
    const d = drawer;
    if (!d || !key) return;
    d.sessionKey = key;
    d.sessionData = null;
    d.sessionError = null;
    const current = drawerLw.stack()[0];
    if (current) drawerLw.replaceCurrent(current.id, drawerSessionSpec(d, key), trigger);
    else drawerLw.open(drawerSessionSpec(d, key), { trigger });
    loadSession(key);
  }

  function rawRowFor(key) {
    const lists = [detail && detail.sessions, tree && tree.sessions,
      drawer && drawer.payload && drawer.payload.sessions];
    for (const list of lists) {
      if (!Array.isArray(list)) continue;
      const row = list.find((s) => s && s.key === key);
      if (row) return row;
    }
    return null;
  }

  /** 抽屉会话页：底层为本对象会话卡片，点击进入嵌套会话详情小窗口。 */
  function drawerSessionsBody(d) {
    const wrap = h('div', { class: 'drawer-body' }, ensureDrawerLw());
    const keys = sessionKeysFor(d);
    const rows = sortSessionRows(keys.map((k) => rawRowFor(k) || (cardFor(k) ? { key: k, card: cardFor(k) } : { key: k })));
    const cards = h('div', { class: 'lw-session-cards' });
    for (const s of rows) {
      const btn = sessionItem(s, { active: false, on: () => openDrawerSession(s.key, btn) });
      cards.appendChild(btn);
    }
    drawerLw.setBase(cards.childElementCount ? cards : emptyState('没有会话', '该对象还没有 agent 会话记录。'));
    if (d.sessionKey) {
      const current = drawerLw.stack()[0];
      const spec = drawerSessionSpec(d, d.sessionKey);
      if (current) drawerLw.replaceCurrent(current.id, spec);
      else drawerLw.open(spec);
    } else if (!drawerLw.empty()) {
      drawerLw.close();
    }
    if (!drawerLw.empty()) drawerLw.refresh();
    return wrap;
  }

  // 整壳重建（切 tab/筛选/切换任务/强制刷新）前必须显式销毁旧图：
  // UnitTreeGraph 的 ResizeObserver 与图内监听不会随 detached 节点自动释放，
  // 否则每次状态变化都会泄漏一个 observer 与整棵图的闭包。
  function disposeGraphs() {
    if (unitGraph) {
      try { unitGraph.destroy(); } catch { /* 旧图销毁失败不阻断重建 */ }
      unitGraph = null;
    }
    if (topoGraph) {
      try { topoGraph.destroy(); } catch { /* 同上 */ }
      topoGraph = null;
    }
  }

  async function openUnitDrawer(id, { reload = false } = {}) {
    if (!id) return;
    const same = drawer && drawer.type === 'unit' && drawer.id === id;
    if (same && !reload) return;
    if (!same) {
      drawer = {
        type: 'unit', id, tab: 'overview', payload: null, error: null, loading: true,
        sessionKey: '', sessionData: null, sessionLoading: false, sessionError: null,
      };
      ensureDrawerEl().classList.add('on');
      if (unitGraph) unitGraph.select(id);
      renderDrawer();
    } else {
      drawer.loading = true;
      renderDrawer();
    }
    try {
      const data = await ctx.api.get(`/api/console/quad_unit?name=${enc(selected)}&unit_id=${enc(id)}`);
      if (!scope.alive || !drawer || drawer.id !== id) return;
      drawer.payload = data;
      drawer.error = null;
      drawer.loading = false;
      renderDrawer();
    } catch (err) {
      if (!scope.alive || !drawer || drawer.id !== id) return;
      drawer.error = err;
      drawer.loading = false;
      renderDrawer();
    }
  }

  function openNodeDrawer(node) {
    if (!node) return;
    drawer = {
      type: 'node', id: node.id, node, tab: (node.session_keys || []).length ? 'sessions' : 'info',
      payload: null, error: null, loading: false,
      sessionKey: '', sessionData: null, sessionLoading: false, sessionError: null,
    };
    ensureDrawerEl().classList.add('on');
    renderDrawer();
    if (drawer.tab === 'sessions' && node.session_keys && node.session_keys.length) {
      loadSession(preferSessionKey(node.session_keys));
    }
  }

  function openEdgeDrawer(edge) {
    if (!edge) return;
    drawer = {
      type: 'edge', id: edge.id, edge, tab: 'info',
      payload: null, error: null, loading: false,
      sessionKey: '', sessionData: null, sessionLoading: false, sessionError: null,
    };
    ensureDrawerEl().classList.add('on');
    renderDrawer();
  }

  async function loadSession(key) {
    if (!drawer || !key) return;
    drawer.sessionKey = key;
    drawer.sessionData = null;
    drawer.sessionError = null;
    drawer.sessionLoading = true;
    renderDrawer();
    try {
      const data = await ctx.api.get(`/api/console/session?topic=${enc(selected)}&key=${enc(key)}&limit=220`);
      if (!scope.alive || !drawer || drawer.sessionKey !== key) return;
      drawer.sessionData = data;
    } catch (err) {
      if (!scope.alive || !drawer || drawer.sessionKey !== key) return;
      drawer.sessionError = err;
    } finally {
      if (scope.alive && drawer && drawer.sessionKey === key) {
        drawer.sessionLoading = false;
        renderDrawer();
      }
    }
  }

  function sessionKeysFor(drawerState) {
    if (!drawerState) return [];
    if (drawerState.type === 'unit') {
      const sessions = (drawerState.payload && drawerState.payload.sessions) || [];
      return sessions.map((s) => s.key).filter(Boolean);
    }
    if (drawerState.type === 'node') {
      return drawerState.node.session_keys || [];
    }
    if (drawerState.type === 'edge') {
      return drawerState.edge.session_keys || [];
    }
    return [];
  }

  // 会话卡片来自服务端 console_sessions.py 的 card 字段（主题详情 / 项目树 / 单元详情都带）
  function cardFor(key) {
    const lists = [detail && detail.sessions, tree && tree.sessions,
      drawer && drawer.payload && drawer.payload.sessions];
    for (const list of lists) {
      if (!Array.isArray(list)) continue;
      const row = list.find((s) => s && s.key === key);
      if (row) return normCard(row);
    }
    if (drawer && drawer.sessionData && drawer.sessionData.key === key && drawer.sessionData.card) {
      return drawer.sessionData.card;
    }
    return null;
  }

  // 默认选中「最值得先看」的会话：已开始 > 失败 > 待开始 > 已完成，其余按原序。
  function preferSessionKey(keys) {
    if (!keys || !keys.length) return '';
    const rank = { started: 0, failed: 1, pending: 2, done: 3 };
    let best = keys[0];
    let bestRank = 9;
    for (const k of keys) {
      const card = cardFor(k);
      const r = card ? (rank[statusOf(card).status] ?? 5) : 5;
      if (r < bestRank) {
        bestRank = r;
        best = k;
      }
    }
    return best;
  }

  function kvRow(label, value) {
    if (value === undefined || value === null || value === '') return null;
    return h('div', { class: 'detail-list-row' },
      h('span', { class: 'k', text: label }),
      h('span', { class: 'grow', style: { wordBreak: 'break-word', userSelect: 'text' }, text: typeof value === 'string' ? value : JSON.stringify(value) }),
    );
  }

  function unitOverviewTab(payload) {
    const u = payload.unit || {};
    const host = h('div', { class: 'drawer-body' });
    host.appendChild(h('div', { class: 'kv-label', text: '基本信息' }));
    const dl = h('div', { class: 'detail-list' });
    append(dl, [
      kvRow('阶段', unitState(u).label),
      kvRow('依赖', (u.depends_on || []).join(' · ')),
      kvRow('阻塞', (u.blocked_by || []).join(' · ')),
      kvRow('失败', u.failure_reason || ''),
      kvRow('重规划', u.replan_pending ? '待处理' : ''),
    ]);
    host.appendChild(dl);

    const spec = u.spec || {};
    if (Object.keys(spec).length) {
      host.appendChild(h('div', { class: 'kv-label', style: { marginTop: '14px' }, text: '工作契约' }));
      const dlSpec = h('div', { class: 'detail-list' });
      append(dlSpec, [
        kvRow('类型', humanSpecKind(spec.kind || spec.shape || '')),
        kvRow('交付', spec.deliverable || ''),
        kvRow('验收', spec.acceptance || ''),
        kvRow('写集', Array.isArray(spec.write_set) ? spec.write_set.join(' · ') : spec.write_set || ''),
        kvRow('接口', spec.interface || ''),
      ]);
      host.appendChild(dlSpec);
    }

    const hand = u.handoff || {};
    if (Object.keys(hand).length) {
      host.appendChild(h('div', { class: 'kv-label', style: { marginTop: '14px' }, text: '交接摘要' }));
      const dlHand = h('div', { class: 'detail-list' });
      for (const [label, value] of [['决策', hand.decisions], ['假设', hand.assumptions], ['风险', hand.risks], ['待决', hand.open_questions]]) {
        if (Array.isArray(value) && value.length) {
          append(dlHand, [kvRow(label, value.map((x) => (typeof x === 'string' ? x : JSON.stringify(x))).join('；'))]);
        }
      }
      host.appendChild(dlHand);
    }

    const checks = u.checks || {};
    const keys = Object.keys(checks);
    if (keys.length) {
      host.appendChild(h('div', { class: 'kv-label', style: { marginTop: '14px' }, text: '检查结论' }));
      const dlc = h('div', { class: 'detail-list' });
      for (const key of keys) {
        const c = checks[key] || {};
        const verdict = String(c.verdict || '');
        const pass = ['accept', 'approve', 'pass', 'ok'].includes(verdict.toLowerCase());
        const defects = Array.isArray(c.defects) ? c.defects.length : 0;
        dlc.appendChild(h('div', { class: 'detail-list-row' },
          h('span', { class: 'k mono', text: key }),
          h('span', { class: 'grow' },
            h('span', { class: pass ? 'ok' : verdict ? 'bad' : 'faint', text: humanVerdict(verdict) || '无结论' }),
            defects ? h('span', { class: 'faint', text: ` · 缺陷 ${defects}` }) : null,
            (c.reasons && c.reasons[0]) ? h('div', { class: 'small faint', text: clip(humanEventDetail(c.reasons[0]), 120) }) : null,
          ),
        ));
      }
      host.appendChild(dlc);
    }

    const runs = payload.task_runs || {};
    const runKeys = Object.keys(runs);
    if (runKeys.length) {
      host.appendChild(h('div', { class: 'kv-label', style: { marginTop: '14px' }, text: '任务运行' }));
      const dlr = h('div', { class: 'detail-list' });
      for (const key of runKeys) {
        const r = runs[key] || {};
        const bits = [
          r.committed ? '已提交' : '未提交',
          Array.isArray(r.changed_files) ? `${r.changed_files.length} 改动` : '',
          r.commit ? shortId(r.commit, 8) : '',
          r.branch ? r.branch : '',
        ].filter(Boolean);
        append(dlr, [kvRow(key, bits.join(' · '))]);
      }
      host.appendChild(dlr);
    }
    return host;
  }

  function unitEventsTab(payload) {
    const host = h('div', { class: 'drawer-body' });
    const events = Array.isArray(payload.events) ? [...payload.events].reverse() : [];
    if (!events.length) host.appendChild(emptyState('暂无事件', ''));
    for (const ev of events.slice(0, 80)) {
      const extra = Object.entries(ev).filter(([k]) => !['ts', 'unit_id', 'event'].includes(k));
      const extraText = extra.map(([k, v]) => `${k}=${typeof v === 'string' ? v : JSON.stringify(v)}`).join(' ');
      host.appendChild(h('div', { class: 'event-row' },
        h('span', { class: 'event-ts', text: (ev.ts || '').slice(11, 19) || '—' }),
        h('span', { class: 'event-name grow', text: ev.event || '' }),
        extraText ? h('span', { class: 'event-extra', title: extraText, text: extraText }) : null,
      ));
    }
    const ivs = Array.isArray(payload.interventions) ? payload.interventions : [];
    if (ivs.length) {
      host.appendChild(h('div', { class: 'kv-label', style: { marginTop: '14px' }, text: '人工介入' }));
      for (const item of ivs.slice().reverse()) {
        host.appendChild(h('div', { class: 'card tight', style: { marginTop: '8px' } },
          h('div', { class: 'row wrap' }, pill(item.mode || 'intervene', 'muted'), item.status ? pill(item.status, 'accent') : null,
            h('span', { class: 'small faint', style: { marginLeft: 'auto' }, text: item.created_at || item.at || '' })),
          h('div', { class: 'small muted', style: { marginTop: '6px' }, text: item.prompt || item.text || '' }),
        ));
      }
    }
    return host;
  }

  async function unitAction(btn, fn) {
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      await fn();
    } catch (err) {
      ctx.toast(err.message || '操作失败', 'bad');
    } finally {
      btn.disabled = false;
    }
  }

  function unitActions(payload) {
    const u = payload.unit || {};
    const terminal = ['COMPLETED', 'FAILED'].includes(String(u.phase || '')) || u.control_state === 'retired';
    const paused = u.control_state === 'paused';
    const busy = ['requested', 'pausing'].includes(String(u.control_state || ''));
    const host = h('div', { class: 'drawer-actions' });
    if (terminal) {
      host.appendChild(h('span', { class: 'small faint', text: '终态单元只读' }));
      return host;
    }
    if (busy) {
      host.appendChild(h('span', { class: 'small warn', text: '请求已在等待安全边界…' }));
    }
    if (paused) {
      const resumeBtn = h('button', { class: 'btn sm primary' }, icon('play', 12), '恢复 / 重规划');
      resumeBtn.addEventListener('click', () => unitAction(resumeBtn, async () => {
        const steer = await ctx.prompt({
          title: '恢复单元',
          label: '恢复时补充要求（可留空）',
          placeholder: '可选：说明要改成什么…',
          required: false,
          confirmLabel: '恢复',
        });
        if (steer === null) return;
        await ctx.actionRaw({
          action: 'quad_resume', topic: selected, unit_id: u.unit_id,
          request_id: u.pause_id || '', expected_epoch: Number(u.epoch || 0), steer,
        });
        ctx.toast('已提交恢复请求', 'ok');
        await refresh(true);
        if (drawer && drawer.type === 'unit') openUnitDrawer(u.unit_id, { reload: true });
      }));
      host.appendChild(resumeBtn);
    } else {
      const pauseBtn = h('button', { class: 'btn sm' }, icon('pause', 12), '暂停 / 下达指令');
      pauseBtn.addEventListener('click', () => unitAction(pauseBtn, async () => {
        const instruction = await ctx.prompt({
          title: '暂停单元',
          label: '暂停时的补充要求（可留空）',
          placeholder: '可选：说明要改成什么…',
          required: false,
          confirmLabel: '暂停',
        });
        if (instruction === null) return;
        await ctx.actionRaw({
          action: 'quad_pause', topic: selected, unit_id: u.unit_id,
          instruction, request_id: `desktop-${Date.now()}`,
        });
        ctx.toast('已提交暂停请求（安全边界生效）', 'ok');
        await refresh(true);
        if (drawer && drawer.type === 'unit') openUnitDrawer(u.unit_id, { reload: true });
      }));
      host.appendChild(pauseBtn);
    }
    return host;
  }

  function nodeOverview(node) {
    const host = h('div', { class: 'drawer-body' });
    const dl = h('div', { class: 'detail-list' });
    const NODE_STATE = { current: '进行中', done: '已完成', failed: '失败', pending: '等待中' };
    append(dl, [
      kvRow('类型', node.kind === 'agent' ? (ROLE_TEXT[node.role] || '角色') : '流程节点'),
      kvRow('状态', NODE_STATE[node.state] || node.state || ''),
      kvRow('说明', node.sub || ''),
      kvRow('单元', node.unit_id || ''),
      kvRow('子任务', node.child_topic || ''),
      kvRow('验收命令', (node.verify_commands || []).join(' · ')),
      kvRow('状态说明', node.failure_reason || node.why || ''),
    ]);
    host.appendChild(dl);
    const checkKeys = Object.keys(node.checks || {});
    if (checkKeys.length) {
      host.appendChild(h('div', { class: 'kv-label', style: { marginTop: '14px' }, text: '检查' }));
      const dlc = h('div', { class: 'detail-list' });
      for (const key of checkKeys) {
        const c = node.checks[key] || {};
        append(dlc, [kvRow(key, `${humanVerdict(c.verdict) || '—'}${c.defects && c.defects.length ? ` · 缺陷 ${c.defects.length}` : ''}`)]);
      }
      host.appendChild(dlc);
    }
    return host;
  }

  function edgeInfo(edge) {
    const host = h('div', { class: 'drawer-body' });
    const dl = h('div', { class: 'detail-list' });
    append(dl, [
      kvRow('关系', edge.label || edge.kind || '流程'),
      kvRow('类型', edge.kind || ''),
      kvRow('门禁', edge.gate || ''),
      kvRow('来源', edge.src || ''),
      kvRow('去向', edge.dst || ''),
      kvRow('次数', edge.count ? `${edge.count} 条` : ''),
      kvRow('最后', edge.last || ''),
    ]);
    host.appendChild(dl);
    if (!(edge.session_keys || []).length) {
      host.appendChild(h('div', { class: 'small faint', style: { marginTop: '12px' }, text: '这条连线没有关联会话。' }));
    }
    return host;
  }

  function renderDrawer() {
    if (!drawerEl || !drawer) return;
    clear(drawerEl);
    const d = drawer;
    // 离开会话页时收起嵌套会话窗口，避免上一对象的转录残留在新抽屉里。
    if (d.tab !== 'sessions' && drawerLw && !drawerLw.empty()) drawerLw.close();
    // 抽屉顶部用中文短标签；id 只在右上角小字展示，不在副标题重复。
    let kindLabel = '单元';
    let title = d.id;
    let sub = '';
    const tabs = [];

    if (d.type === 'unit') {
      const u = (d.payload && d.payload.unit) || {};
      const treeNode = findUnit(detail && detail.quad_tree, d.id) || {};
      kindLabel = '单元';
      title = u.goal || treeNode.goal || d.id;
      sub = humanPhase(u.phase || treeNode.phase || '');
      tabs.push(['overview', '概览'], ['sessions', `会话 ${sessionKeysFor(d).length}`], ['events', `事件 ${((d.payload && d.payload.events) || []).length}`]);
    } else if (d.type === 'node') {
      kindLabel = d.node.kind === 'agent' ? (ROLE_TEXT[d.node.role] || '角色') : '流程节点';
      title = d.node.title || d.id;
      sub = d.node.sub || '';
      tabs.push(['info', '概览']);
      if ((d.node.session_keys || []).length) tabs.push(['sessions', `会话 ${d.node.session_keys.length}`]);
    } else {
      kindLabel = '连线';
      title = `${d.edge.label || d.edge.kind || '流程'}`;
      sub = `${d.edge.src || ''} → ${d.edge.dst || ''}`;
      tabs.push(['info', '交接']);
      if ((d.edge.session_keys || []).length) tabs.push(['sessions', `会话 ${d.edge.session_keys.length}`]);
    }

    const closeBtn = h('button', { class: 'tb-btn', title: '关闭 (Esc)', attrs: { 'aria-label': '关闭详情' }, on: { click: closeDrawer } }, icon('x', 15));
    const head = h('div', { class: 'drawer-head' },
      h('div', { class: 'grow', style: { minWidth: '0' } },
        h('div', { class: 'row', style: { gap: '7px' } },
          h('span', { class: 'drawer-kind', title: d.id || '', text: kindLabel }),
        ),
        h('div', { class: 'drawer-title', text: title }),
        sub ? h('div', { class: 'drawer-sub', text: sub }) : null,
      ),
      closeBtn,
    );

    const tabBar = setupTablist(h('div', { class: 'tabs drawer-tabs' }, tabs.map(([id, label]) => h('button', {
      class: `tab ${d.tab === id ? 'on' : ''}`.trim(),
      text: label,
      ...tabAttrs(d.tab === id),
      on: {
        click: () => {
          d.tab = id;
          renderDrawer();
          if (id === 'sessions' && !d.sessionKey) {
            const keys = sessionKeysFor(d);
            if (keys.length) loadSession(preferSessionKey(keys));
          }
        },
      },
    }))), '详情视图');

    let body;
    if (d.type === 'unit') {
      if (d.loading) body = loadingBlock('读取单元详情…');
      else if (d.error) body = ctx.errorBlock(d.error, () => openUnitDrawer(d.id));
      else if (d.tab === 'sessions') body = drawerSessionsBody(d);
      else if (d.tab === 'events') body = unitEventsTab(d.payload);
      else body = unitOverviewTab(d.payload);
    } else if (d.type === 'node') {
      body = d.tab === 'sessions'
        ? drawerSessionsBody(d)
        : nodeOverview(d.node);
    } else {
      body = d.tab === 'sessions'
        ? drawerSessionsBody(d)
        : edgeInfo(d.edge);
    }

    drawerEl.append(head, tabBar);
    if (d.type === 'unit' && d.payload && !d.loading && !d.error && d.tab === 'overview') {
      drawerEl.appendChild(unitActions(d.payload));
    }
    drawerEl.appendChild(h('div', { class: 'drawer-scroll' }, body));
    // clear(drawerEl) 会连带清掉手柄：每次重绘后补挂，保证拖宽手柄常在。
    attachDrawerResize();
  }

  function findUnit(root, id) {
    if (!root) return null;
    if ((root.unit_id || root.id) === id) return root;
    for (const c of root.children || []) {
      const hit = findUnit(c, id);
      if (hit) return hit;
    }
    return null;
  }

  // ── 页面头部 / 列表 ─────────────────────────────────────────
  function headerActions() {
    if (!detail) return h('div', { class: 'page-actions' });
    const code = topicState(detail).code;
    const wrap = h('div', { class: 'project-actions' });
    const act = (label, iconName, cls, fn) => {
      const btn = h('button', { class: `btn sm ${cls || ''}`.trim() }, icon(iconName, 12), label);
      btn.addEventListener('click', async () => {
        if (btn.disabled) return;
        btn.disabled = true;
        try {
          await fn();
        } catch (err) {
          ctx.toast(err.message || '操作失败', 'bad');
        } finally {
          btn.disabled = false;
        }
      });
      return btn;
    };
    if (['running', 'paused', 'queued', 'blocked'].includes(code)) {
      wrap.appendChild(act('补充要求', 'message', '', async () => {
        const text = await ctx.prompt({ title: '补充要求', label: '补充要求', placeholder: '例如：验收命令必须包含 python3 -m unittest -v', confirmLabel: '发送' });
        if (!text) return;
        await ctx.action({ action: 'intervene', topic: selected, prompt: text, mode: 'steer' }, '已补充要求');
      }));
    }
    if (['running', 'queued', 'blocked'].includes(code)) {
      wrap.appendChild(act('暂停', 'pause', '', async () => {
        const yes = await ctx.confirm({ title: '暂停项目', body: `确认在安全点暂停 ${selected}？`, confirmLabel: '暂停' });
        if (!yes) return;
        await ctx.cockpitAction({ action: 'pause', task: selected }, '已请求暂停');
      }));
    }
    if (code === 'paused') {
      wrap.appendChild(act('恢复', 'play', 'primary', async () => {
        await ctx.cockpitAction({ action: 'resume', task: selected }, '已恢复推进');
      }));
    }
    if (code === 'failed') {
      wrap.appendChild(act('重跑', 'refresh', 'primary', async () => {
        const yes = await ctx.confirm({ title: '放回队列重跑', body: `确认把 ${selected} 放回队列？`, confirmLabel: '重跑' });
        if (!yes) return;
        const res = await ctx.flow('retry', selected);
        if (!res.ok) throw new Error(res.error || res.output || '重跑失败');
        ctx.toast('已放回队列', 'ok');
        await refresh(true);
      }));
    }
    if (code === 'done') {
      wrap.appendChild(act('验收通过', 'check', 'primary', async () => {
        const yes = await ctx.confirm({ title: '验收通过', body: `确认验收通过 ${selected}？`, confirmLabel: '验收通过' });
        if (!yes) return;
        await ctx.cockpitAction({ action: 'accept', task: selected }, '已验收通过');
      }));
    }
    wrap.appendChild(act('任务详情', 'topics', 'ghost', async () => {
      ctx.navigate({ view: 'topics', topic: selected });
    }));
    wrap.appendChild(h('button', {
      class: 'btn sm ghost icon-only', title: '在 Finder 中显示工作区',
      on: { click: () => window.mte.app.reveal('topic', selected) },
    }, icon('folder', 13)));
    return wrap;
  }

  function phaseRail() {
    const ref = (tree && Array.isArray(tree.reference)) ? tree.reference : [];
    if (!ref.length) return null;
    return h('div', { class: 'phase-rail' }, ref.map((r, i) => h('div', {
      class: `pr-box ${r.current ? 'cur' : r.seen ? 'seen' : ''}${r.stopped ? ' stop' : ''}`.trim(),
      title: `${r.label || r.phase} · ${r.rounds || 0} 轮`,
    },
      h('span', { class: 'pr-idx', text: String(i + 1).padStart(2, '0') }),
      h('span', { class: 'pr-label', text: r.label || r.phase }),
      h('span', { class: 'pr-rounds', text: r.rounds ? `${r.rounds} 轮` : (r.seen ? '走过' : '未走') }),
    )));
  }

  function projectHead() {
    const st = detail ? topicState(detail) : { label: '—', tone: 'muted' };
    const treeNode = tree && tree.tree ? tree.tree : null;
    const goalText = (detail && detail.goal) || (treeNode && treeNode.goal) || '';
    const goal = expandableText(goalText, { className: 'proj-goal', limit: 120 });
    return h('div', { class: 'proj-head' },
      h('div', { class: 'row wrap', style: { gap: '10px' } },
        h('div', { class: 'grow', style: { minWidth: '0' } },
          h('div', { class: 'detail-title-row' },
            h('span', { class: 'detail-name', text: selected || '—' }),
            pill(st.label, st.tone),
            detail && detail.priority ? pill(`优先级 ${detail.priority}`, 'accent') : null,
          ),
          h('div', {
            class: 'small faint',
            style: { marginTop: '5px' },
            text: detail ? `更新于 ${relTime(detail.updated_at)} · 创建于 ${fmtTime(detail.created_at)}` : '',
          }),
        ),
        headerActions(),
      ),
      goal,
      phaseRail(),
      h('div', { class: 'project-tabs' },
        setupTablist(h('div', { class: 'tabs', style: { margin: 0 } }, [
          ['units', `单元树`, detail && detail.quad_tree ? countTreeUnits(detail.quad_tree).total : 0],
          ['topology', '拓扑图', null],
          ['overview', '概览', null],
        ].map(([id, label, count]) => h('button', {
          class: `tab ${activeTab === id ? 'on' : ''}`.trim(),
          ...tabAttrs(activeTab === id),
          on: {
            click: () => {
              if (activeTab === id) return;
              activeTab = id;
              closeDrawer();
              renderShell(true);
            },
          },
        }, label, count !== null && count !== undefined ? h('span', { class: 'tab-count', text: String(count) }) : null))), '项目视图'),
      ),
    );
  }

  // ── 图表创建 ───────────────────────────────────────────────
  function zoomCluster(getInstance, labelRef) {
    const btn = (text, title, fn) => h('button', { class: 'btn sm icon-only', title, text, on: { click: fn } });
    return h('div', { class: 'graph-tools' },
      h('button', { class: 'btn sm', title: '适应画布', text: '适应', on: { click: () => getInstance() && getInstance().fit() } }),
      h('button', { class: 'btn sm icon-only', title: '缩小', text: '−', on: { click: () => getInstance() && getInstance().zoomBy(0.88) } }),
      h('button', { class: 'btn sm icon-only', title: '实际大小 1:1', text: '1:1', on: { click: () => getInstance() && getInstance().setZoom(1) } }),
      h('button', { class: 'btn sm icon-only', title: '放大', text: '＋', on: { click: () => getInstance() && getInstance().zoomBy(1.14) } }),
      labelRef,
    );
  }

  function renderUnitsTab(host) {
    if (!detail || !detail.quad_tree) {
      host.appendChild(emptyState('没有单元树', '只有 Quad 引擎的任务会产生单元树。'));
      return;
    }
    const counts = countTreeUnits(detail.quad_tree);
    const zoomLabel = h('span', { class: 'zoom-label mono', text: '100%' });
    const toolbar = h('div', { class: 'graph-toolbar' },
      h('span', { class: 'graph-stats' },
        `${counts.total} 单元 · 完成 ${counts.done} · 运行 ${counts.running} · 失败 ${counts.failed}`),
      h('span', { class: 'grow' }),
      h('button', { class: 'btn sm', text: '展开全部', on: { click: () => unitGraph && unitGraph.expandAll() } }),
      h('button', { class: 'btn sm', text: '收起全部', on: { click: () => unitGraph && unitGraph.collapseAll() } }),
      zoomCluster(() => unitGraph, zoomLabel),
    );
    host.appendChild(toolbar);
    const canvas = h('div', { class: 'graph-shell' });
    host.appendChild(canvas);
    folders.units = canvas;
    unitGraph = new UnitTreeGraph(canvas, {
      collapsed: collapsedUnits,
      selectedId: drawer && drawer.type === 'unit' ? drawer.id : '',
      onSelect: (id) => openUnitDrawer(id),
      onToggle: (id, on) => {
        if (on) collapsedUnits.add(id);
        else collapsedUnits.delete(id);
        writeCollapsed('units', selected, collapsedUnits);
      },
      onZoom: (z, fit) => {
        zoomLabel.textContent = `${Math.round(z * 100)}%${fit ? ' · 适应' : ''}`;
      },
    });
    unitGraph.setData(detail.quad_tree);
  }

  function renderTopologyTab(host) {
    const counts = topoStats(tree);
    host.appendChild(h('div', { class: 'panel' },
      h('div', { class: 'panel-head' },
        h('span', { class: 'panel-title', text: '阶段分布' }),
        h('span', { class: 'panel-meta', text: detail && detail.quad_tree ? `${countTreeUnits(detail.quad_tree).total} 个单元` : '' }),
      ),
      h('div', { class: 'pipeline-wrap' }, PhasePipeline(detail && detail.quad_tree, { compact: true })),
    ));
    const legend = h('div', { class: 'legend-row' },
      h('span', {}, h('i', { style: { background: 'var(--accent)' } }), '进行中'),
      h('span', {}, h('i', { style: { background: 'var(--ok)' } }), '完成'),
      h('span', {}, h('i', { style: { background: 'var(--warn)' } }), '审查 / 暂停'),
      h('span', {}, h('i', { style: { background: 'var(--bad)' } }), '失败 / 返工'),
      h('span', {}, h('i', { style: { background: 'var(--faint)' } }), '等待'),
      h('span', {}, '实线 派发 · 虚线 审查 · 红线 返工 · 青线 依赖'),
    );
    if (!counts.agents) {
      host.appendChild(h('div', { class: 'card' }, emptyState(
        '没有拓扑记录',
        '在「单元树」与「会话」里查看执行过程。',
      )));
      return;
    }
    if (!tree) {
      host.appendChild(h('div', { class: 'card' }, emptyState('拓扑数据不可用', '')));
      return;
    }
    const zoomLabel = h('span', { class: 'zoom-label mono', text: '100%' });
    const toolbar = h('div', { class: 'graph-toolbar' },
      h('span', { class: 'graph-stats', text: `${counts.agents} 个 agent · ${counts.nodes} 个节点 · ${counts.edges} 条连线 · 点节点看会话` }),
      h('span', { class: 'grow' }),
      h('button', { class: 'btn sm', text: '展开全部', on: { click: () => topoGraph && topoGraph.expandAll() } }),
      h('button', { class: 'btn sm', text: '收起全部', on: { click: () => topoGraph && topoGraph.collapseAll() } }),
      zoomCluster(() => topoGraph, zoomLabel),
    );
    host.appendChild(toolbar);
    const canvas = h('div', { class: 'graph-shell topo-shell' });
    host.appendChild(canvas);
    folders.topo = canvas;
    topoGraph = new TopologyGraph(canvas, {
      collapsed: collapsedTopo,
      selected: drawer && drawer.type === 'node' ? { kind: 'node', id: drawer.id }
        : drawer && drawer.type === 'edge' ? { kind: 'edge', id: drawer.id } : null,
      onSelectNode: (node) => openNodeDrawer(node),
      onSelectEdge: (edge) => openEdgeDrawer(edge),
      onToggle: (id, on) => {
        if (on) collapsedTopo.add(id);
        else collapsedTopo.delete(id);
        writeCollapsed('topo', selected, collapsedTopo);
      },
      onZoom: (z, fit) => {
        zoomLabel.textContent = `${Math.round(z * 100)}%${fit ? ' · 适应' : ''}`;
      },
    });
    topoGraph.setData(tree);
    host.appendChild(legend);
  }

  function renderOverviewTab(host) {
    const kv = (label, value) => h('div', {},
      h('div', { class: 'kv-label', text: label }),
      h('div', { class: 'kv-value', text: value }),
    );
    const rounds = detail.rounds && typeof detail.rounds === 'object' ? Object.entries(detail.rounds).map(([k, v]) => `${k}=${v}`).join(' · ') : '';
    const budget = detail.budget || {};
    const kvCard = h('div', { class: 'card' }, h('div', { class: 'kv-grid' },
      kv('状态', topicState(detail).label),
      kv('阶段', humanPhase(detail.phase)),
      kv('总单元', detail.total_units ? String(detail.total_units) : '—'),
      kv('预算', detail.budget_state ? humanBudget(detail.budget_state) : '—'),
      kv('预算上限', budget.max_calls ? `${fmtInt(budget.max_calls)} 调用 · ${fmtTokens(budget.max_tokens)} Token` : '动态推导'),
      rounds ? kv('轮次', rounds) : null,
      detail.failed_at_phase ? kv('失败阶段', detail.failed_at_phase) : null,
      detail.closed_reason ? kv('关闭原因', detail.closed_reason) : null,
      detail.quarantine_reason ? kv('隔离原因', detail.quarantine_reason) : null,
    ));
    host.appendChild(kvCard);

    const brief = detail.brief || {};
    if (Object.keys(brief).length) {
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'section-title', text: '任务书' }),
          pill(humanTaskType(brief.task_type), 'muted'),
          pill(`交付物 ${brief.deliverable_count || (brief.deliverables || []).length || 0}`, 'muted'),
          pill(`评分项 ${brief.rubric ? brief.rubric.length : 0}`, 'muted'),
        ),
        brief.deliverables && brief.deliverables.length
          ? h('div', { class: 'detail-list' }, brief.deliverables.map((x) => h('div', { class: 'detail-list-row' },
            h('span', { class: 'k mono', text: x.id || '' }), h('span', { class: 'grow', text: x.name || '' }))))
          : null,
      ));
    }

    const sc = detail.scorecard || {};
    if (sc.applicable) {
      const checks = Array.isArray(sc.checks) ? sc.checks : [];
      const bad = checks.filter((c) => c.applicable !== false && c.required && !c.ok);
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'section-title', text: '交付标准评分卡' }),
          pill(`${sc.score ?? '—'} 分 · ${humanScore(sc.status)}`, sc.status === 'ready' ? 'ok' : 'warn'),
          h('span', { class: 'small faint', text: bad.length ? `${bad.length} 项必需检查未过` : '必需项全部通过' }),
        ),
      ));
    }

    const dlv = detail.delivery || {};
    if (dlv.ready) {
      const gates = (dlv.verify && dlv.verify.gates) || [];
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'section-title', text: '交付包' }),
          pill('已收口', 'ok'),
          h('span', { class: 'small faint', text: `${dlv.count || 0} 文件 · ${fmtBytes(dlv.bytes || 0)}` }),
          h('span', { class: 'grow' }),
          h('button', { class: 'btn sm', on: { click: () => window.mte.app.reveal('deliverable', selected) } }, icon('folder', 12), '打开交付目录'),
          h('button', { class: 'btn sm ghost', on: { click: () => ctx.navigate({ view: 'topics', topic: selected }) } }, '查看任务'),
        ),
        gates.length ? h('div', { class: 'gates', style: { marginTop: '9px' } }, gates.map((g) => h('span', {
          class: `check-chip ${g.passed ? 'pass' : 'fail'}`, text: `${g.gate} ${g.passed ? '✓' : '✗'}`,
        }))) : null,
      ));
    } else {
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row wrap' }, h('span', { class: 'section-title', text: '交付包' }), pill('尚未收口', 'muted')),
        h('div', { class: 'small faint', style: { marginTop: '6px' }, text: dlv.why || '任务结束后会收集到交付目录。' }),
      ));
    }

    const bb = blackboard || {};
    if (bb.enabled) {
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'section-title', text: '契约库' }),
          pill('已启用', 'ok'),
        ),
        h('div', { class: 'small muted', style: { marginTop: '6px' }, text: `已准备 ${bb.intents?.prepared ?? '—'} · 已提交 ${bb.intents?.committed ?? '—'} · 资产 ${Object.keys(bb.assets || {}).length}` }),
      ));
    }

    if (detail.report) {
      const body = h('div', { class: 'report-body' });
      body.appendChild(md(detail.report));
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row' }, h('span', { class: 'section-title', text: '汇总报告' }), h('span', { class: 'small faint', text: `${detail.report.length} 字符` })),
        body,
      ));
    }
  }

  function projectRail(items) {
    const counts = { all: items.length, live: 0, attention: 0, closed: 0 };
    for (const it of items) counts[it.group] += 1;
    const search = h('input', {
      class: 'input pj-search', type: 'search', placeholder: '搜索项目或目标…', value: listQuery,
    });
    search.addEventListener('input', () => {
      listQuery = search.value.trim().toLowerCase();
      renderProjectList();
    });
    const chips = h('div', { class: 'pj-filters' }, FILTERS.map(([id, label]) => h('button', {
      class: `chip-btn ${listFilter === id ? 'on' : ''}`.trim(),
      text: `${label} ${counts[id]}`,
      on: {
        click: () => {
          listFilter = id;
          renderShell(true);
        },
      },
    })));
    const list = h('div', { class: 'pj-list', attrs: { id: 'pj-list' } });
    const aside = h('aside', { class: 'pj-rail' },
      h('div', { class: 'pj-rail-head' },
        h('span', { class: 'side-label', text: '项目' }),
        h('span', { class: 'mono faint', text: String(items.length) }),
      ),
      search,
      chips,
      list,
    );

    function renderProjectList() {
      clear(list);
      const rows = items.filter((it) => {
        if (listFilter !== 'all' && it.group !== listFilter) return false;
        if (!listQuery) return true;
        return `${it.topic.name} ${it.topic.goal || ''}`.toLowerCase().includes(listQuery);
      });
      if (!rows.length) {
        list.appendChild(h('div', { class: 'pj-empty', text: items.length ? '没有匹配的项目' : '还没有项目' }));
        return;
      }
      for (const it of rows) {
        const { topic, st } = it;
        const on = topic.name === selected;
        list.appendChild(h('button', {
          class: `pj-row ${on ? 'on' : ''}`.trim(),
          dataset: { project: topic.name },
          title: clip(topic.goal || topic.name, 220),
          on: { click: () => select(topic.name) },
        },
          h('div', { class: 'row', style: { gap: '7px' } },
            h('span', { class: `dot ${st.tone}` }),
            h('span', { class: 'pj-row-name', text: topic.name }),
            h('span', { class: 'small faint nowrap', style: { marginLeft: 'auto' }, text: relTime(topic.updated_at) }),
          ),
          h('div', { class: 'pj-row-goal', text: shortGoal(topic.goal || '', 74) }),
          h('div', { class: 'row wrap', style: { marginTop: '5px', gap: '5px' } },
            pill(st.label, st.tone),
            topic.priority ? h('span', { class: 'pj-row-tag accent', text: `优先级 ${topic.priority}` }) : null,
          ),
        ));
      }
    }
    renderProjectList();
    return aside;
  }

  function renderShell(force = false) {
    if (!scope.alive) return;
    const items = decorate();
    ensureSelected(items);
    const sig = shellSignature() + `|${listFilter}|${selected}`;
    if (!force && sig === shellSig && container.querySelector('.projects-layout')) {
      // 仅刷新项目列表（状态可能变化）
      const oldList = container.querySelector('#pj-list');
      if (oldList) {
        const rail = projectRail(items);
        const newList = rail.querySelector('#pj-list');
        oldList.replaceWith(newList);
      }
      return;
    }
    shellSig = sig;
    // 先销毁旧图（断开 ResizeObserver/移除监听），再清空容器，避免泄漏。
    disposeGraphs();
    clear(container);
    drawerEl = null;

    const layout = h('div', { class: 'projects-layout' }, projectRail(items), h('section', { class: 'pj-main' }));

    if (!selected) {
      layout.lastChild.appendChild(emptyState('还没有项目', '新建任务后，这里会出现单元树与拓扑图。'));
      container.appendChild(layout);
      return;
    }
    if (projectError && !detail) {
      layout.lastChild.appendChild(ctx.errorBlock(projectError, () => refresh(true)));
      container.appendChild(layout);
      return;
    }
    if (!detail) {
      layout.lastChild.appendChild(loadingBlock('读取项目…'));
      container.appendChild(layout);
      return;
    }
    layout.lastChild.appendChild(projectHead());
    const tabHost = h('div', { class: 'pj-tab-body' });
    layout.lastChild.appendChild(tabHost);
    container.appendChild(layout);
    ensureDrawerEl();

    if (activeTab === 'units') renderUnitsTab(tabHost);
    else if (activeTab === 'topology') renderTopologyTab(tabHost);
    else renderOverviewTab(tabHost);

    if (drawer) {
      drawerEl.classList.add('on');
      renderDrawer();
    }
  }

  async function select(name) {
    if (!name || name === selected) return;
    selected = name;
    detail = null;
    tree = null;
    blackboard = null;
    projectError = null;
    drawer = null;
    collapsedUnits = readCollapsed('units', selected);
    collapsedTopo = readCollapsed('topo', selected);
    if (ctx.setTopic) ctx.setTopic(selected);
    shellSig = '';
    renderShell(true);
    await loadProject(true);
    shellSig = '';
    renderShell(true);
  }

  async function refresh(force = false) {
    try {
      if (!Array.isArray(ctx.state.topics) || !ctx.state.topics.length) {
        const data = await ctx.api.get('/api/console/topics');
        ctx.state.topics = (data && data.topics) || [];
      }
      const items = decorate();
      const before = selected;
      ensureSelected(items);
      if (selected !== before) {
        detail = null; tree = null; blackboard = null; drawer = null;
        collapsedUnits = readCollapsed('units', selected);
        collapsedTopo = readCollapsed('topo', selected);
        if (ctx.setTopic) ctx.setTopic(selected);
        shellSig = '';
      }
      await loadProject(force);
      if (!scope.alive) return;
      renderShell(force);
      // 抽屉打开时同步刷新单元/会话数据（轻量）
      if (drawer && drawer.type === 'unit' && !drawer.loading && drawer.payload && force) {
        openUnitDrawer(drawer.id, { reload: true });
      }
    } catch (err) {
      if (!scope.alive) return;
      projectError = err;
      renderShell(true);
    }
  }

  // Esc 关闭抽屉
  const onKey = (e) => {
    if (e.key === 'Escape' && drawer && !isModalOpen()) {
      e.stopPropagation();
      closeDrawer();
    }
  };
  scope.listen(document, 'keydown', onKey);
  scope.onCleanup(disposeGraphs);

  collapsedUnits = readCollapsed('units', selected);
  collapsedTopo = readCollapsed('topo', selected);
  renderShell();

  return {
    refresh,
    destroy() {
      if (drawerLw) drawerLw.destroy();
      // scope.dispose 会移除 keydown、断开 observer 并执行 disposeGraphs。
      scope.dispose();
    },
    showError(err) {
      projectError = err;
      if (!detail) renderShell(true);
    },
  };
}
