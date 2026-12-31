// 任务 — 主题列表与任务详情（单元树 / 会话 / 时间线 / 交付与文件 / 事件）
import {
  h, icon, clear, pill, dot, relTime, fmtTime, fmtInt, fmtTokens, fmtDuration, fmtBytes,
  clip, shortGoal, shortId, topicState, unitState, emptyState, loadingBlock, md, fileLabel, displayPath,
  humanPhase, humanTaskType, humanScore, humanBudget, expandableText,
  humanEvent, humanEventDetail, humanEventExtra, humanInline, humanUnitName, humanSpecKind, humanVerdict,
  tabAttrs, setupTablist, createScope, createLru,
} from '../dom.js';
import { UnitTreeGraph, countTreeUnits } from '../components/unit-tree.js';
import { messageBlock } from '../components/transcript.js';
import {
  normCard, statusOf, statusChip, sessionItem, sessionHead, liveItem,
  sortSessionRows, sessionCounts, defaultSessionKey,
} from '../components/session-card.js';
import { LayeredWindowHost, createChain } from '../components/layered-window.js';
import { checksChips } from '../components/unit-tree.js';
import { metricStrip, progressRail, gateRail, visualGoal, specGrid, eventRail, messageDistribution, digestBanner } from '../components/visual-blocks.js';

const CATEGORY_LABEL = {
  all: '全部',
  needs: '需要你',
  running: '正在推进',
  failed: '失败',
  done: '已完成',
};

// 单个会话在渲染层保留的消息上限（用户反复「加载更多」时的内存兜底）。
const SESSION_MSG_CAP = 8000;

function taskCodeMap(ctx) {
  const map = new Map();
  const ck = ctx.state.cockpit;
  if (ck && Array.isArray(ck.tasks)) {
    for (const t of ck.tasks) map.set(t.id, (t.state && t.state.code) || '');
  }
  return map;
}

function attentionTaskSet(ctx) {
  const ck = ctx.state.cockpit;
  return new Set((ck && Array.isArray(ck.attention) ? ck.attention : []).map((a) => a.task).filter(Boolean));
}

function categoryOf(topic, code, attention) {
  if (attention.has(topic.name) || code === 'needs_you') return 'needs';
  if (['running', 'paused', 'queued', 'blocked'].includes(code)) return 'running';
  if (code === 'failed' || topic.phase === 'failed') return 'failed';
  if (code === 'done' || topic.phase === 'closed') return 'done';
  return 'running';
}

// ── 列表视图 ──────────────────────────────────────────────────────

function mountList(ctx, container) {
  const scope = createScope('topics-list');
  let filter = 'all';
  let query = '';
  let lastHash = '';
  let error = null;

  function topics() {
    return Array.isArray(ctx.state.topics) ? ctx.state.topics : [];
  }

  function decorate() {
    const codes = taskCodeMap(ctx);
    const attention = attentionTaskSet(ctx);
    return topics().map((topic) => {
      const base = topicState(topic);
      const code = codes.get(topic.name) || base.code;
      const st = code === 'needs_you' ? { label: '需要你', tone: 'warn' } : base;
      return { topic, code, st, category: categoryOf(topic, code, attention) };
    });
  }

  const GLYPH = { done: '✓', needs: '?', failed: '!', running: '●' };

  function listRow(item) {
    const { topic, st } = item;
    const wss = topic.workstreams || {};
    const total = Number(wss.total) || 0;
    const pct = total ? Math.min(100, Math.round((Number(wss.succeeded) || 0) / total * 100)) : 0;
    const row = h('div', {
      class: 'task-row',
      role: 'button',
      tabindex: '0',
      dataset: { topic: topic.name },
      on: {
        click: () => ctx.openTopic(topic.name),
        keydown: (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            ctx.openTopic(topic.name);
          }
        },
      },
    },
      h('span', { class: `state-glyph ${st.tone}`.trim() },
        h('span', { class: 'g-mark', text: GLYPH[item.category] || '●' }),
      ),
      h('div', { class: 'task-row-body' },
        h('div', { class: 'task-row-head' },
          h('span', { class: 'task-row-name', text: topic.name }),
          pill(st.label, st.tone),
          topic.interventions && topic.interventions.pending
            ? pill(`待介入 ${topic.interventions.pending}`, 'warn') : null,
          h('span', { class: 'task-row-time', text: `${relTime(topic.updated_at)}更新` }),
        ),
        h('div', { class: 'task-row-goal ellipsis', title: topic.goal || '', text: shortGoal(topic.goal || '', 88) }),
        total ? h('div', { class: 'task-row-bar' }, h('i', { style: { width: `${pct}%` } })) : null,
      ),
      icon('chevronRight', 14, 'faint'),
    );
    return row;
  }

  function render() {
    if (!scope.alive) return;
    clear(container);
    if (error && !topics().length) {
      container.appendChild(ctx.errorBlock(error, () => refresh(true)));
      return;
    }
    const all = decorate();
    const counts = { all: all.length, needs: 0, running: 0, failed: 0, done: 0 };
    for (const item of all) counts[item.category] += 1;


    const chips = h('div', { class: 'row wrap', style: { marginBottom: '12px' } });
    for (const key of ['all', 'needs', 'running', 'failed', 'done']) {
      chips.appendChild(h('button', {
        class: `chip-btn ${filter === key ? 'on' : ''}`,
        text: `${CATEGORY_LABEL[key]} ${counts[key]}`,
        on: {
          click: () => {
            filter = key;
            render();
          },
        },
      }));
    }
    const searchInput = h('input', {
      class: 'input',
      type: 'text',
      placeholder: '按名称或目标筛选…',
      value: query,
      style: { width: '220px', marginLeft: 'auto' },
    });
    searchInput.addEventListener('input', () => {
      query = searchInput.value.trim().toLowerCase();
      renderRows();
    });
    chips.appendChild(searchInput);
    container.appendChild(chips);

    const listHost = h('div', { class: 'list-pane task-list-pane' });
    container.appendChild(listHost);

    function filtered() {
      return all.filter((item) => {
        if (filter !== 'all' && item.category !== filter) return false;
        if (!query) return true;
        return `${item.topic.name} ${item.topic.goal || ''}`.toLowerCase().includes(query);
      });
    }

    function renderRows() {
      clear(listHost);
      const rows = filtered();
      if (!rows.length) {
        listHost.appendChild(emptyState(
          all.length ? '没有匹配的任务' : '还没有任务',
          all.length ? '换个条件或关键词。' : '点右上角「新建任务」写下目标。',
        ));
        return;
      }
      for (const item of rows) listHost.appendChild(listRow(item));
    }
    renderRows();
  }

  async function refresh(force = false) {
    try {
      if (!Array.isArray(ctx.state.topics) || !ctx.state.topics.length) {
        const data = await ctx.api.get('/api/console/topics');
        ctx.state.topics = (data && data.topics) || [];
        if (!ctx.state.cockpit) {
          ctx.state.cockpit = await ctx.api.get('/api/console/cockpit').catch(() => null);
        }
      }
      if (!scope.alive) return;
      error = null;
      const hash = JSON.stringify(ctx.state.topics) + JSON.stringify(ctx.state.cockpit && ctx.state.cockpit.counts);
      if (force || hash !== lastHash) {
        lastHash = hash;
        render();
      }
    } catch (err) {
      error = err;
      render();
    }
  }

  render();
  return {
    refresh,
    destroy() { scope.dispose(); },
    showError(err) {
      error = err;
      if (!ctx.state.topics.length) render();
    },
  };
}

// ── 详情视图 ──────────────────────────────────────────────────────

function readUnitFold(topic) {
  try {
    const raw = JSON.parse(localStorage.getItem(`mte.fold.units.${topic}`) || '[]');
    return new Set(Array.isArray(raw) ? raw : []);
  } catch {
    return new Set();
  }
}

function writeUnitFold(topic, set) {
  try {
    localStorage.setItem(`mte.fold.units.${topic}`, JSON.stringify([...set]));
  } catch {
    // 隐私模式：仅会话内生效
  }
}

function checkChips(checks) {
  const order = ['C1', 'C2', 'E1', 'C3', 'C4', 'F1'];
  const keys = Object.keys(checks || {});
  keys.sort((a, b) => {
    const ia = order.indexOf(a);
    const ib = order.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
  if (!keys.length) return null;
  return h('span', { class: 'checks' }, keys.map((key) => {
    const c = (checks || {})[key] || {};
    const verdict = String(c.verdict || '').toLowerCase();
    const pass = ['accept', 'approve', 'pass', 'ok'].includes(verdict);
    const fail = verdict && !pass;
    const defects = Array.isArray(c.defects) ? c.defects.length : 0;
    return h('span', {
      class: `check-chip ${pass ? 'pass' : fail ? 'fail' : ''}`.trim(),
      title: `${key} · ${verdict || '无结论'}${defects ? ` · 缺陷 ${defects}` : ''}`,
      text: `${key}${pass ? ' ✓' : fail ? ' ✗' : ' ·'}`,
    });
  }));
}

function gatesRow(gates) {
  if (!Array.isArray(gates) || !gates.length) return null;
  return h('div', { class: 'gates' }, gates.map((g) => {
    const pass = Boolean(g.passed);
    return h('span', {
      class: `check-chip ${pass ? 'pass' : 'fail'}`,
      title: `${g.gate} · ${pass ? '通过' : '未过'}${g.failures ? ` · 失败 ${g.failures}` : ''}`,
      text: `${g.gate} ${pass ? '✓' : '✗'}`,
    });
  }));
}

function mountDetail(ctx, container, name, params = {}) {
  const scope = createScope('topics-detail');
  let detail = null;
  let graph = null;
  let timeline = null;
  let detailError = null;
  let activeTab = 'overview';
  let selectedUnit = '';
  // 单元详情按浏览过的 id 缓存；有界 LRU，避免长时间逐个点开后内存随单元数线性增长。
  let unitCache = createLru(120);
  let unitPending = new Set();
  let inspectorEl = null;
  let unitGraphInstance = null;
  let sessionKey = '';
  let sessionData = null;
  let sessionTrimmed = false;
  let sessionError = null;
  let sessionLoading = false;
  let sessionPendingKey = '';
  let sessionFilter = 'all';
  let deliveryDetail = null;
  let deliveryLoading = false;
  let selectedFile = null;
  let fileData = null;
  let fileError = '';
  let fileLoading = false;
  let fileToken = 0;
  let lastHash = '';
  let scrollKeep = true;
  // 深链进入（通知/托盘直达失败单元或会话）：detail 就绪后消费一次。
  let deepHandled = false;
  // treeTab 的图挂载延后到画布真正入 DOM 后执行（见 treeTab / render）。
  let pendingGraphMount = null;

  // 层级小窗口宿主：挂载一次，跨轮询重绘保留嵌套栈与焦点。
  const hostWrap = h('div', { class: 'lw-host' });
  const lwHost = new LayeredWindowHost(hostWrap, {
    rootLabel: '任务层级窗口',
    notify: (msg) => ctx.toast(msg, 'warn'),
    onChange: (stack) => ctx.setCrumbs(stack.map((f) => ({
      label: f.title,
      run: () => chain && chain.closeTo(f.id),
    }))),
  });
  let chain = null;

  const enc = encodeURIComponent;

  function rerender(keepScroll = true) {
    scrollKeep = keepScroll;
    render();
  }

  // ── 单元详情 ──
  async function ensureUnit(id) {
    if (!id || unitCache.has(id) || unitPending.has(id)) return;
    unitPending.add(id);
    try {
      const data = await ctx.api.get(`/api/console/quad_unit?name=${enc(name)}&unit_id=${enc(id)}`);
      unitCache.set(id, data);
      if (!lwHost.empty()) lwHost.refresh();
    } catch (err) {
      unitCache.set(id, { __error: err.message || '读取失败' });
    } finally {
      unitPending.delete(id);
    }
    if (!scope.alive) return;
    if (activeTab === 'tree' && selectedUnit === id && inspectorEl && document.body.contains(inspectorEl)) {
      renderInspector(inspectorEl);
    }
  }

  function selectUnit(id) {
    selectedUnit = id;
    ensureUnit(id);
    if (unitGraphInstance) unitGraphInstance.select(id);
    if (inspectorEl) renderInspector(inspectorEl);
  }

  function unitTitleOf(cached, unitId) {
    const unit = (cached && cached.unit) || {};
    const spec = unit.spec || {};
    const rootId = detail && detail.unit_id;
    return rootId && (unit.unit_id === rootId || unitId === rootId)
      ? '根单元'
      : (humanUnitName(spec.name) || '单元');
  }

  /** 构建单元详情内容（树侧检查器与层级小窗口共用，视觉优先） */
  function buildUnitDetail(unitId, { onSession = null } = {}) {
    const box = h('div', {});
    if (!unitId) {
      box.appendChild(h('div', { class: 'small faint', text: '点击任一单元查看它的工作契约、检查结论与交接摘要。' }));
      return box;
    }
    const cached = unitCache.get(unitId);
    if (!cached) {
      box.appendChild(loadingBlock('读取单元…'));
      ensureUnit(unitId);
      return box;
    }
    if (cached.__error) {
      box.appendChild(h('div', { class: 'small bad', text: `单元详情读取失败：${cached.__error}` }));
      return box;
    }
    const unit = cached.unit || {};
    const st = unitState(unit);
    const spec = unit.spec || {};
    const unitTitle = unitTitleOf(cached, unitId);
    const checks = unit.checks || {};
    const checkKeys = Object.keys(checks);
    const passCount = checkKeys.filter((k) => ['accept', 'approve', 'pass', 'ok'].includes(String((checks[k] || {}).verdict || '').toLowerCase())).length;
    const defectCount = checkKeys.reduce((n, k) => n + ((checks[k] || {}).defects || []).length, 0);
    const sessions = Array.isArray(cached.sessions) ? cached.sessions : [];
    const runs = cached.task_runs || {};

    box.appendChild(h('div', { class: 'inspector-title', title: unit.unit_id || unitId || '' },
      h('span', { text: unitTitle }),
      pill(st.label, st.tone),
    ));
    box.appendChild(metricStrip([
      { icon: 'message', label: '会话', value: sessions.length },
      { icon: 'shield', label: '门禁通过', value: `${passCount}/${checkKeys.length}`, tone: passCount === checkKeys.length && checkKeys.length ? 'ok' : '' },
      { icon: 'alert', label: '缺陷', value: defectCount, tone: defectCount ? 'bad' : '' },
      { icon: 'branch', label: '运行', value: Object.keys(runs).length },
    ]));
    const goal = visualGoal(unit.goal, { title: '单元目标' });
    if (goal) box.appendChild(goal);
    const gates = gateRail(checks);
    if (gates) {
      box.appendChild(h('div', { class: 'kv-label', style: { marginTop: '10px' }, text: '门禁结论' }));
      box.appendChild(gates);
    }

    const sec = (label) => h('div', { class: 'kv-label', style: { marginTop: '12px' }, text: label });
    const specCards = specGrid([
      spec.kind || spec.shape ? { label: '类型', icon: 'branch', value: humanSpecKind(spec.kind || spec.shape) } : null,
      spec.deliverable ? { label: '交付', icon: 'deliveries', value: spec.deliverable } : null,
      spec.acceptance ? { label: '验收', icon: 'check', value: spec.acceptance, span: 'span-2' } : null,
      spec.write_set ? { label: '写集', icon: 'folder', value: Array.isArray(spec.write_set) ? spec.write_set.join(', ') : spec.write_set } : null,
      spec.interface ? { label: '接口', icon: 'topology', value: spec.interface } : null,
    ]);
    if (specCards) {
      box.appendChild(sec('工作契约'));
      box.appendChild(specCards);
    }

    const hand = unit.handoff || {};
    const handCards = specGrid([
      Array.isArray(hand.decisions) && hand.decisions.length ? { label: '决策', icon: 'check', value: hand.decisions.join('；') } : null,
      Array.isArray(hand.assumptions) && hand.assumptions.length ? { label: '假设', icon: 'info', value: hand.assumptions.join('；') } : null,
      Array.isArray(hand.risks) && hand.risks.length ? { label: '风险', icon: 'alert', value: hand.risks.join('；') } : null,
      Array.isArray(hand.open_questions) && hand.open_questions.length ? { label: '待决', icon: 'cockpit', value: hand.open_questions.join('；') } : null,
    ]);
    if (handCards) {
      box.appendChild(sec('交接摘要'));
      box.appendChild(handCards);
    }

    const runKeys = Object.keys(runs);
    if (runKeys.length) {
      box.appendChild(sec('任务运行'));
      box.appendChild(specGrid(runKeys.map((key) => {
        const r = runs[key] || {};
        const val = [
          r.committed ? '✓ 已提交' : '· 未提交',
          Array.isArray(r.changed_files) ? `${r.changed_files.length} 改动` : '',
          r.commit ? shortId(r.commit, 8) : '',
        ].filter(Boolean).join('  ');
        return { label: key, icon: 'terminal', value: val };
      })));
    }

    if (sessions.length) {
      box.appendChild(sec(onSession ? '本单元会话 · 点击进入' : '会话'));
      const miniList = h('div', { class: 'as-mini-list' });
      for (const s of sortSessionRows(sessions).slice(0, 8)) {
        const c = normCard(s);
        const row = onSession
          ? h('button', {
            class: 'as-mini as-mini-btn',
            title: c.goal || s.key,
            on: { click: (e) => onSession(unitId, s.key, e.currentTarget) },
          },
            h('span', { class: 'as-mini-title', text: c.title || c.role_label || '会话' }),
            statusChip(c),
            icon('chevronRight', 12, 'faint'))
          : h('div', { class: 'as-mini', title: c.goal || s.key },
            h('span', { class: 'as-mini-title', text: c.title || c.role_label || '会话' }),
            statusChip(c));
        miniList.appendChild(row);
      }
      box.appendChild(miniList);
    }

    const events = eventRail(cached.events, { limit: 6 });
    if (events) {
      box.appendChild(sec('最近事件'));
      box.appendChild(events);
    }
    return box;
  }

  function renderInspector(el) {
    clear(el);
    el.appendChild(buildUnitDetail(selectedUnit, {
      onSession: (unitId, key, trigger) => openDrill(unitId, key, trigger),
    }));
    if (selectedUnit && unitCache.get(selectedUnit)) {
      el.appendChild(h('div', { class: 'lw-entry-row' },
        h('button', {
          class: 'btn sm lw-open-trigger',
          on: { click: (e) => openDrill(selectedUnit, '', e.currentTarget) },
        }, icon('topology', 13), '进入单元小窗口')));
    }
  }

  // ── 会话 ──
  async function loadSession(key, { append = false } = {}) {
    if (!key) return;
    if (!append && sessionPendingKey === key) return;
    sessionPendingKey = key;
    sessionLoading = true;
    if (!append) sessionError = null;
    try {
      let path = `/api/console/session?topic=${enc(name)}&key=${enc(key)}&limit=300`;
      if (append && sessionData && sessionData.next_offset) path += `&offset=${sessionData.next_offset}`;
      const data = await ctx.api.get(path);
      if (!scope.alive || sessionKey !== key) return;
      if (append && sessionData) {
        let merged = [...(sessionData.messages || []), ...(data.messages || [])];
        // 分页追加的旧消息只做保留上限：超长会话释放最早的页，避免转录随
        // 「加载更多」无限累积；服务端 next_offset 仍在，可继续翻更早的。
        if (merged.length > SESSION_MSG_CAP) {
          merged = merged.slice(merged.length - SESSION_MSG_CAP);
          sessionTrimmed = true;
        }
        sessionData = { ...data, messages: merged };
      } else {
        sessionTrimmed = false;
        sessionData = data;
      }
    } catch (err) {
      if (scope.alive && sessionKey === key) {
        if (append) ctx.toast(`加载失败：${err.message}`, 'bad');
        else sessionError = err;
      }
    } finally {
      if (sessionPendingKey === key) sessionPendingKey = '';
      sessionLoading = false;
      if (scope.alive && sessionKey === key && !lwHost.empty()) lwHost.refresh();
      else if (scope.alive && sessionKey === key) rerender(true);
    }
  }

  // ── 层级小窗口链：主题 → 单元 → 具体会话 ────────────────────
  // 与业务数据解耦的导航/焦点/回退由 layered-window.js 提供；这里只声明三层内容与入口。
  function collectUnits(root, out = []) {
    if (!root) return out;
    out.push(root);
    for (const c of root.children || []) collectUnits(c, out);
    return out;
  }

  function unitNodeOf(unitId) {
    return collectUnits(detail && detail.quad_tree).find((u) => (u.unit_id || u.id) === unitId) || null;
  }

  function unitTitleOfId(unitId) {
    const cached = unitCache.get(unitId);
    if (cached && !cached.__error) return unitTitleOf(cached, unitId);
    const node = unitNodeOf(unitId);
    return node ? (humanUnitName(node.spec && node.spec.name) || '子单元') : '单元';
  }

  function sessionRowsForUnit(unitId) {
    const cached = unitCache.get(unitId);
    if (cached && Array.isArray(cached.sessions) && cached.sessions.length) return cached.sessions;
    const all = Array.isArray(detail && detail.sessions) ? detail.sessions : [];
    const label = unitTitleOfId(unitId);
    return all.filter((s) => {
      const c = normCard(s);
      return c.unit && (c.unit === label || c.unit === unitId);
    });
  }

  function sessionRowOf(unitId, key) {
    return sessionRowsForUnit(unitId).find((s) => s.key === key)
      || (Array.isArray(detail && detail.sessions) ? detail.sessions.find((s) => s.key === key) : null)
      || null;
  }

  function openDrill(unitId, key, trigger) {
    if (!unitId) return;
    chain.open({ unitId }, { initialLevel: 1, trigger });
    if (key) chain.drill('session', { unitId, key }, trigger);
  }

  function renderTopicWindow(body, api) {
    const st = topicState(detail);
    const counts = countTreeUnits(detail.quad_tree);
    body.appendChild(metricStrip([
      { icon: 'cockpit', label: '状态', value: st.label },
      { icon: 'topology', label: '单元', value: counts.total },
      { icon: 'check', label: '完成', value: counts.done, tone: 'ok' },
      { icon: 'alert', label: '失败', value: counts.failed, tone: counts.failed ? 'bad' : '' },
      { icon: 'message', label: '会话', value: (detail.sessions || []).length },
    ]));
    if (counts.total) body.appendChild(progressRail({ ...counts, label: '单元进度' }));
    const goal = visualGoal(shortGoal(detail.goal || '', 280), { title: '主题目标' });
    if (goal) body.appendChild(goal);
    const units = collectUnits(detail.quad_tree);
    if (!units.length) {
      body.appendChild(emptyState('没有单元树', '只有 Quad 引擎的任务会产生单元树。'));
      return;
    }
    const list = h('div', { class: 'lw-unit-list' });
    for (const u of units) {
      const uid = u.unit_id || u.id;
      const stU = unitState(u);
      const sessions = sessionRowsForUnit(uid);
      const failed = sessions.filter((s) => statusOf(normCard(s)).status === 'failed').length;
      const btn = h('button', {
        class: 'lw-unit-row',
        on: { click: (e) => api.drill('unit', { unitId: uid }, e.currentTarget) },
      },
        h('span', { class: 'lw-unit-name', text: unitTitleOfId(uid) }),
        pill(stU.label, stU.tone),
        h('span', { class: 'vb-chip', text: `${sessions.length} 会话` }),
        failed ? h('span', { class: 'vb-chip bad', text: `✗ ${failed}` }) : null,
        h('span', { class: 'grow' }),
        icon('chevronRight', 13, 'faint'),
      );
      list.appendChild(btn);
    }
    body.appendChild(list);
    body.appendChild(h('div', { class: 'lw-hint small faint', text: '会话归属唯一单元：先选单元，再进入具体会话。' }));
  }

  function renderUnitWindow(body, props, api) {
    const uid = props.unitId;
    ensureUnit(uid);
    body.appendChild(buildUnitDetail(uid, {
      onSession: (unitId, key, trigger) => api.drill('session', { unitId, key }, trigger),
    }));
    const rows = sortSessionRows(sessionRowsForUnit(uid));
    const counts = sessionCounts(rows);
    body.appendChild(h('div', { class: 'lw-subhead' },
      h('span', { class: 'section-title', text: '本单元会话' }),
      h('span', { class: 'section-count', text: String(rows.length) }),
      h('span', { class: 'section-line' }),
    ));
    if (rows.length) {
      body.appendChild(h('div', { class: 'as-filters' },
        [['all', `全部 ${counts.all}`], ['started', `已开始 ${counts.started}`],
          ['failed', `失败 ${counts.failed}`], ['done', `已完成 ${counts.done}`]]
          .filter(([id]) => id === 'all' || counts[id] > 0)
          .map(([id, label]) => h('button', {
            class: `as-filter ${sessionFilter === id ? 'on' : ''}`.trim(),
            text: label,
            on: {
              click: () => {
                sessionFilter = id;
                lwHost.refresh();
              },
            },
          })),
      ));
    }
    const shown = sessionFilter === 'all'
      ? rows
      : rows.filter((s) => statusOf(normCard(s)).status === sessionFilter);
    const cards = h('div', { class: 'lw-session-cards' });
    for (const s of (shown.length ? shown : rows)) {
      const btn = sessionItem(s, {
        active: false,
        on: () => api.drill('session', { unitId: uid, key: s.key }, btn),
      });
      cards.appendChild(btn);
    }
    body.appendChild(cards.childElementCount ? cards : emptyState('本单元暂无会话', '等待 agent 开始执行。'));
  }

  function renderSessionWindow(body, props, api) {
    const { unitId, key } = props;
    const rows = sortSessionRows(sessionRowsForUnit(unitId));
    const row = sessionRowOf(unitId, key);
    const card = row ? normCard(row) : (sessionData && sessionData.key === key && sessionData.card) || normCard({ key });
    const unitTitle = unitTitleOfId(unitId);
    if (sessionKey !== key || (!sessionData && !sessionError && !sessionLoading)) {
      sessionKey = key;
      sessionData = null;
      sessionTrimmed = false;
      sessionError = null;
      loadSession(key);
    }
    body.appendChild(sessionHead(card, [
      ['所属单元', unitTitle],
      ['会话键', key || '—'],
      sessionData && sessionData.session_id ? ['会话 id', sessionData.session_id] : null,
      card.goal ? ['目标', card.goal] : null,
    ]));
    const cached = unitCache.get(unitId);
    if (cached && cached.unit) {
      const u = cached.unit;
      const spec = u.spec || {};
      body.appendChild(h('div', { class: 'lw-unit-context' },
        h('div', { class: 'row wrap small' },
          icon('shield', 13),
          h('b', { text: `单元契约 · ${unitTitle}` }),
          h('span', { class: 'grow' }),
          h('button', { class: 'btn sm ghost', on: { click: () => api.closeTo('unit') } }, '返回单元'),
        ),
        gateRail(u.checks, { compact: true }),
        spec.acceptance ? specGrid([{ label: '验收标准', icon: 'check', value: spec.acceptance, span: 'span-2' }]) : null,
      ));
    }
    body.appendChild(metricStrip([
      { icon: 'message', label: '消息', value: sessionData ? (sessionData.count || (sessionData.messages || []).length) : '—' },
      { icon: 'clock', label: '用时', value: card.elapsed !== null && card.elapsed !== undefined ? fmtDuration(card.elapsed) : '—' },
      { icon: 'topology', label: '轮次', value: card.turns || '—' },
      { icon: 'agents', label: 'Token', value: card.tokens_in || card.tokens_out ? fmtTokens(card.tokens_in + card.tokens_out) : '—' },
    ]));
    if (rows.length > 1) {
      const idx = rows.findIndex((s) => s.key === key);
      const prev = idx > 0 ? rows[idx - 1] : null;
      const next = idx >= 0 && idx < rows.length - 1 ? rows[idx + 1] : null;
      body.appendChild(h('div', { class: 'row wrap lw-session-nav' },
        h('span', { class: 'small faint', text: `同单元会话 ${idx + 1}/${rows.length}` }),
        h('span', { class: 'grow' }),
        prev ? h('button', { class: 'btn sm', text: '上一个', on: { click: (e) => api.drill('session', { unitId, key: prev.key }, e.currentTarget) } }) : null,
        next ? h('button', { class: 'btn sm', text: '下一个', on: { click: (e) => api.drill('session', { unitId, key: next.key }, e.currentTarget) } }) : null,
      ));
    }
    if (sessionError) {
      body.appendChild(ctx.errorBlock(sessionError, () => loadSession(key)));
    } else if (sessionLoading && !sessionData) {
      body.appendChild(loadingBlock('读取会话转录…'));
    } else if (!sessionData) {
      body.appendChild(emptyState('读取会话中', '即将显示完整对话记录。'));
    } else {
      const dist = messageDistribution(sessionData.messages || []);
      if (dist) body.appendChild(dist);
      if (sessionTrimmed || sessionLoading) {
        body.appendChild(h('div', { class: 'row wrap small faint', style: { marginBottom: '2px' } },
          sessionTrimmed ? h('span', { text: '更早的消息已超出渲染层保留上限' }) : null,
          sessionLoading ? h('span', { class: 'spinner', style: { width: '11px', height: '11px' } }) : null,
        ));
      }
      for (const m of sessionData.messages || []) body.appendChild(messageBlock(m));
      if (sessionData.has_more) {
        body.appendChild(h('div', { class: 'row', style: { justifyContent: 'center', padding: '8px 0' } },
          h('button', { class: 'btn sm', on: { click: () => loadSession(key, { append: true }) } },
            icon('chevronDown', 13), '加载更多消息')));
      }
      if (!(sessionData.messages || []).length) body.appendChild(emptyState('该会话暂无消息', '记录还没写入。'));
    }
  }

  chain = createChain(lwHost, {
    levels: [
      {
        kind: 'topic',
        title: () => (detail && detail.name) || '主题',
        subtitle: () => '主题层 · 选择单元继续展开',
        badge: () => '层级 1/3',
        render: (body, props, api) => renderTopicWindow(body, api),
      },
      {
        kind: 'unit',
        title: (props) => unitTitleOfId(props.unitId),
        subtitle: () => '单元层 · 契约、门禁与本单元会话',
        badge: () => '层级 2/3',
        render: (body, props, api) => renderUnitWindow(body, props, api),
      },
      {
        kind: 'session',
        title: (props) => {
          const c = normCard(sessionRowOf(props.unitId, props.key) || { key: props.key });
          return c.title || c.role_label || '会话';
        },
        subtitle: (props) => {
          const c = normCard(sessionRowOf(props.unitId, props.key) || {});
          return `会话层 · ${c.role_label || 'agent'} · ${c.status_label || '—'}`;
        },
        badge: () => '层级 3/3',
        render: (body, props, api) => renderSessionWindow(body, props, api),
      },
    ],
  });

  // ── 交付与文件 ──
  async function ensureDelivery() {
    if (deliveryDetail || deliveryLoading) return;
    deliveryLoading = true;
    try {
      deliveryDetail = await ctx.api.get(`/api/console/delivery?name=${enc(name)}`);
    } catch (err) {
      deliveryDetail = { ok: false, ready: false, why: err.message || '读取交付包失败', files: [] };
    } finally {
      deliveryLoading = false;
      if (scope.alive && activeTab === 'files') rerender(true);
    }
  }

  async function selectFile(source, path, bytes) {
    selectedFile = { source, path, bytes };
    fileData = null;
    fileError = '';
    fileLoading = true;
    const token = ++fileToken;
    rerender(true);
    try {
      const res = await window.mte.app.readFile(source === 'delivery' ? 'deliverable-file' : 'topic-file', name, path);
      if (!scope.alive || token !== fileToken) return;
      if (!res || !res.ok) fileError = (res && res.error) || '读取失败';
      else fileData = res;
    } catch (err) {
      if (scope.alive && token === fileToken) fileError = err.message || '读取失败';
    } finally {
      if (scope.alive && token === fileToken) {
        fileLoading = false;
        rerender(true);
      }
    }
  }

  function showInlineText(label, text) {
    selectedFile = { source: 'delivery', path: label, bytes: text.length, synthetic: true };
    fileData = { kind: 'text', name: label, size: text.length, text };
    fileError = '';
    fileLoading = false;
    rerender(true);
  }

  function previewBlock() {
    if (!selectedFile) {
      return h('div', { class: 'card' }, emptyState('选择一个文件预览', '文本和图片可在这里直接查看。'));
    }
    const head = h('div', { class: 'file-preview-head' },
      icon('file', 13),
      h('span', { class: 'grow ellipsis', title: selectedFile.path, text: `${selectedFile.source === 'delivery' ? '交付包 / ' : '工作区 / '}${selectedFile.source === 'delivery' ? displayPath(selectedFile.path) : selectedFile.path}` }),
      h('button', { class: 'btn sm ghost', title: '复制路径', attrs: { 'aria-label': '复制文件路径' }, on: { click: () => ctx.copy(selectedFile.path, '已复制路径') } }, icon('copy', 12)),
      h('button', {
        class: 'btn sm ghost',
        title: '在 Finder 中显示',
        on: {
          click: () => window.mte.app.reveal(selectedFile.source === 'delivery' ? 'deliverable-file' : 'topic-file', name, selectedFile.path),
        },
      }, icon('folder', 12), '显示'),
    );
    const body = h('div', { class: 'file-preview-body' });
    if (fileLoading) body.appendChild(loadingBlock('读取文件…'));
    else if (fileError) body.appendChild(h('div', { class: 'small bad', text: fileError }));
    else if (!fileData) body.appendChild(h('div', { class: 'small faint', text: '尚未读取' }));
    else if (fileData.kind === 'image') {
      body.appendChild(h('img', { attrs: { src: fileData.dataUrl, alt: fileData.name || '' } }));
    } else {
      const text = fileData.text || '';
      if (/\.(md|markdown)$/i.test(selectedFile.path) || selectedFile.path === 'README' || selectedFile.path === 'REPORT') {
        body.appendChild(md(text));
      } else {
        body.appendChild(h('pre', { text: text.length > 60000 ? `${text.slice(0, 60000)}\n…（已截断）` : text }));
      }
      if (fileData.truncated) body.appendChild(h('div', { class: 'small faint', style: { marginTop: '8px' }, text: '内容过长，已截断显示。' }));
    }
    return h('div', { class: 'file-preview' }, head, body);
  }

  function fileList(title, files, source, emptyHint) {
    const wrap = h('div', { class: 'section', style: { marginTop: '14px' } });
    wrap.appendChild(h('div', { class: 'section-head' },
      h('span', { class: 'section-title', text: title }),
      h('span', { class: 'section-count', text: String(files.length) }),
      h('span', { class: 'section-line' }),
    ));
    if (!files.length) {
      wrap.appendChild(h('div', { class: 'small faint', style: { padding: '6px 0' }, text: emptyHint }));
      return wrap;
    }
    const list = h('div', { class: 'file-list' });
    for (const f of files.slice(0, 200)) {
      const on = selectedFile && !selectedFile.synthetic && selectedFile.source === source && selectedFile.path === f.path;
      const label = fileLabel(f.path);
      list.appendChild(h('button', {
        class: `file-row ${on ? 'on' : ''}`,
        title: f.path,
        on: { click: () => selectFile(source, f.path, f.bytes) },
      },
        icon('file', 12),
        h('span', { class: 'grow', style: { minWidth: '0', display: 'flex', gap: '6px', alignItems: 'baseline' } },
          h('span', { class: 'nowrap', text: label.base }),
          label.dir ? h('span', { class: 'faint ellipsis', style: { fontSize: '10px' }, text: label.dir }) : null,
        ),
        h('span', { class: 'bytes', text: f.bytes !== null && f.bytes !== undefined ? fmtBytes(f.bytes) : '' }),
      ));
    }
    wrap.appendChild(list);
    return wrap;
  }

  function filesTab() {
    const dlv = detail.delivery || {};
    const brief = detail.brief || {};
    const sc = detail.scorecard || {};
    const left = h('div', { class: 'list-pane' });

    const summaryRows = [];
    if (dlv.ready) {
      summaryRows.push(h('div', { class: 'row wrap' },
        pill('交付包已收口', 'ok'),
        dlv.scorecard_status ? pill(`评分卡 ${humanScore(dlv.scorecard_status)}`, dlv.scorecard_status === 'ready' ? 'ok' : 'warn') : null,
        dlv.result_ready ? pill('结果卡', 'muted') : null,
        dlv.brief_ready ? pill('任务书', 'muted') : null,
      ));
      const gates = dlv.verify && dlv.verify.gates;
      const gateRow = gatesRow(gates);
      if (gateRow) summaryRows.push(h('div', { style: { marginTop: '9px' } }, gateRow));
      summaryRows.push(h('div', {
        class: 'small faint',
        style: { marginTop: '9px' },
        text: `${dlv.count || 0} 个文件 · ${fmtBytes(dlv.bytes || 0)} · 收口于 ${dlv.generated_at ? relTime(dlv.generated_at) : '未知'}`,
      }));
      summaryRows.push(h('div', { class: 'actions-row' },
        h('button', {
          class: 'btn sm primary',
          on: { click: () => window.mte.app.reveal('deliverable', name) },
        }, icon('folder', 13), '打开交付目录'),
      ));
    } else {
      summaryRows.push(h('div', { class: 'row wrap' }, pill('尚未收口交付包', 'muted'), sc.applicable ? pill(`评分卡 ${humanScore(sc.status)} · ${sc.score ?? '—'} 分`, sc.status === 'ready' ? 'ok' : 'warn') : null));
      summaryRows.push(h('div', { class: 'small faint', style: { marginTop: '7px' }, text: dlv.why || '任务还没有生成交付包。' }));
    }
    left.appendChild(h('div', { class: 'card tight' }, summaryRows));

    if (sc.applicable) {
      const checks = Array.isArray(sc.checks) ? sc.checks : [];
      const failed = checks.filter((c) => c.applicable !== false && c.required && !c.ok);
      const card = h('div', { class: 'card tight' });
      card.appendChild(h('div', { class: 'row wrap' },
        h('span', { class: 'mono', style: { fontWeight: '600' }, text: `评分卡 ${sc.score ?? '—'}` }),
        pill(humanScore(sc.status), sc.status === 'ready' ? 'ok' : 'warn'),
        sc.degraded ? pill('降级', 'warn') : null,
        h('span', { class: 'small faint', text: `${checks.length - failed.length}/${checks.length} 项通过` }),
      ));
      const checkList = h('div', { class: 'detail-list' });
      for (const c of checks) {
        if (c.applicable === false) continue;
        checkList.appendChild(h('div', { class: 'detail-list-row' },
          h('span', { class: `k ${c.ok ? 'ok' : 'bad'}`, text: c.ok ? '✓' : '✗' }),
          h('span', { class: 'grow', text: humanInline(`${c.title || c.id}${c.detail ? ` — ${c.detail}` : ''}`) }),
        ));
      }
      card.appendChild(checkList);
      left.appendChild(card);
    }

    if (brief && Object.keys(brief).length) {
      left.appendChild(h('div', { class: 'card tight' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'small faint', text: '任务书' }),
          pill(humanTaskType(brief.task_type), 'muted'),
          h('span', { class: 'small faint', text: `${brief.deliverable_count || (brief.deliverables || []).length || 0} 项交付物 · ${brief.rubric ? brief.rubric.length : 0} 条评分项` }),
        ),
      ));
    }

    const dlvFiles = Array.isArray(deliveryDetail && deliveryDetail.files) ? deliveryDetail.files : [];
    const wsFiles = Array.isArray(detail.files) ? detail.files : [];
    left.appendChild(fileList('交付包文件', dlvFiles, 'delivery', deliveryLoading ? '读取交付包…' : '还没有交付包文件（任务收口后才会有）。'));
    left.appendChild(fileList('工作区文件', wsFiles, 'workspace', '工作区里还没有文件。'));

    if (deliveryDetail && (deliveryDetail.readme || deliveryDetail.report)) {
      const quick = h('div', { class: 'row wrap', style: { marginTop: '12px' } });
      if (deliveryDetail.readme) {
        quick.appendChild(h('button', { class: 'btn sm', on: { click: () => showInlineText('README.md', deliveryDetail.readme) } }, icon('file', 13), '预览 README'));
      }
      if (deliveryDetail.report) {
        quick.appendChild(h('button', { class: 'btn sm', on: { click: () => showInlineText('REPORT.md', deliveryDetail.report) } }, icon('file', 13), '预览 REPORT'));
      }
      left.appendChild(quick);
    }

    return h('div', { class: 'split' }, left, h('div', { class: 'grow' }, previewBlock()));
  }

  // ── 时间线 / 事件 ──
  function timelineTab() {
    const items = (timeline && Array.isArray(timeline.timeline)) ? timeline.timeline : null;
    if (items === null) {
      return timelineError
        ? ctx.errorBlock(timelineError, () => refresh(true))
        : loadingBlock('读取时间线…');
    }
    if (!items.length) return emptyState('还没有时间线事件', '');
    const host = h('div', { class: 'timeline' });
    for (const item of items) {
      host.appendChild(h('div', { class: 'timeline-row' },
        h('span', { class: 'timeline-ts', text: item.ts || '' }),
        h('div', { class: 'grow' },
          h('div', { class: 'timeline-title', title: item.title || item.kind || '', text: humanEvent(item.title || item.kind || '') }),
          item.detail && item.detail !== item.title ? h('div', { class: 'timeline-detail', text: humanEventDetail(item.detail) }) : null,
        ),
        item.kind ? pill(({ event: '事件', unit: '单元', check: '检查', delivery: '交付', gate: '闸门', decision: '决策', intervention: '人工介入' })[item.kind] || item.kind, 'muted') : null,
      ));
    }
    return host;
  }

  function eventsTab() {
    const events = Array.isArray(detail.events) ? [...detail.events].reverse() : [];
    const host = h('div', {});
    if (Array.isArray(detail.interventions && detail.interventions.items) && detail.interventions.items.length) {
      host.appendChild(h('div', { class: 'section', style: { marginTop: '0' } },
        h('div', { class: 'section-head' }, h('span', { class: 'section-title', text: '人工介入' }), h('span', { class: 'section-line' })),
        h('div', { class: 'list-pane' }, detail.interventions.items.map((item) => h('div', { class: 'card tight' },
          h('div', { class: 'row wrap' }, pill(({ pause: '暂停', resume: '继续', steer: '补充要求', inject: '注入要求', abort: '终止', intervene: '人工介入' })[item.mode] || item.mode || '人工介入', 'muted'), item.status ? pill(({ applied: '已生效', pending: '待处理', rejected: '已拒绝' })[item.status] || item.status, item.status === 'applied' ? 'ok' : 'warn') : null,
            h('span', { class: 'small faint', style: { marginLeft: 'auto' }, text: item.created_at || '' })),
          h('div', { class: 'small muted', style: { marginTop: '6px' }, text: item.prompt || '' }),
        ))),
      ));
    }
    if (!events.length) {
      host.appendChild(emptyState('还没有事件', ''));
      return host;
    }
    for (const ev of events) {
      const extra = Object.entries(ev).filter(([k]) => !['ts', 'event', 'topic', 'source'].includes(k));
      const rawExtra = extra.map(([k, v]) => `${k}=${typeof v === 'string' ? v : JSON.stringify(v)}`).join(' ');
      const extraText = humanEventExtra(ev);
      host.appendChild(h('div', { class: 'event-row' },
        h('span', { class: 'event-ts', text: ev.ts || '' }),
        h('span', { class: 'event-name grow', title: ev.event || '', text: humanEvent(ev.event || '') }),
        extraText ? h('span', { class: 'event-extra', title: rawExtra || extraText, text: extraText }) : null,
      ));
    }
    return host;
  }

  // ── 概览 ──
  function overviewTab() {
    const st = topicState(detail);
    const brief = detail.brief || {};
    const sc = detail.scorecard || {};
    const dlv = detail.delivery || {};
    const card = h('div', { class: 'card' });
    const kv = (label, value) => h('div', {},
      h('div', { class: 'kv-label', text: label }),
      h('div', { class: 'kv-value', text: value }),
    );
    const rounds = detail.rounds && typeof detail.rounds === 'object' ? Object.entries(detail.rounds).map(([k, v]) => `${k}=${v}`).join(' · ') : '';
    const budget = detail.budget || {};
    card.appendChild(metricStrip([
      { icon: 'cockpit', label: '状态', value: st.label },
      { icon: 'branch', label: '阶段', value: humanPhase(detail.phase) },
      { icon: 'topology', label: '总单元', value: detail.total_units ? String(detail.total_units) : '—' },
      { icon: 'clock', label: '预算', value: detail.budget_state ? humanBudget(detail.budget_state) : '—' },
    ]));
    const units = countTreeUnits(detail.quad_tree);
    if (units.total) card.appendChild(progressRail({ ...units, label: '单元进度' }));
    const moreMeta = [
      kv('引擎', detail.engine_version || '—'),
      kv('来源', detail.origin || '—'),
      kv('工作流', String((detail.workstreams || []).length)),
      kv('预算上限', budget.max_calls ? `${fmtInt(budget.max_calls)} 调用 · ${fmtTokens(budget.max_tokens)} Token` : '动态推导'),
      rounds ? kv('轮次', rounds) : null,
      detail.failed_at_phase ? kv('失败阶段', detail.failed_at_phase) : null,
      detail.closed_reason ? kv('关闭原因', detail.closed_reason) : null,
      detail.quarantine_reason ? kv('隔离原因', detail.quarantine_reason) : null,
      detail.degraded && detail.degraded.length ? kv('降级标记', detail.degraded.join(' · ')) : null,
      detail.assembly_model ? kv('汇总模型', detail.assembly_model) : null,
    ].filter(Boolean);
    const metaDetails = h('details', { class: 'more-meta' });
    metaDetails.appendChild(h('summary', { text: '更多运行信息' }));
    metaDetails.appendChild(h('div', { class: 'kv-grid', style: { marginTop: '10px' } }, moreMeta));
    card.appendChild(metaDetails);

    const host = h('div', {});
    host.appendChild(card);

    if (brief && Object.keys(brief).length) {
      const bcard = h('div', { class: 'card' });
      bcard.appendChild(h('div', { class: 'row wrap' },
        h('span', { class: 'section-title', text: '任务书' }),
        pill(humanTaskType(brief.task_type), 'muted'),
        pill(`交付物 ${brief.deliverable_count || (brief.deliverables || []).length || 0}`, 'muted'),
        pill(`评分项 ${brief.rubric ? brief.rubric.length : 0}`, 'muted'),
        brief.assumption_count ? pill(`假设 ${brief.assumption_count}`, 'muted') : null,
        brief.clarification_count ? pill(`待澄清 ${brief.clarification_count}`, 'muted') : null,
      ));
      if (brief.deliverables && brief.deliverables.length) {
        bcard.appendChild(h('div', { class: 'detail-list' },
          brief.deliverables.map((d) => h('div', { class: 'detail-list-row' },
            h('span', { class: 'k mono', text: d.id || '' }),
            h('span', { class: 'grow', text: d.name || '' }),
          )),
        ));
      }
      if (brief.rubric && brief.rubric.length) {
        const rub = h('div', { class: 'detail-list' });
        for (const r of brief.rubric) {
          rub.appendChild(h('div', { class: 'detail-list-row' },
            h('span', { class: 'k', text: r.label || r.dimension || '' }),
            h('span', { class: 'grow faint', text: r.bar || '' }),
          ));
        }
        const det = h('details', { class: 'more-meta' });
        det.appendChild(h('summary', { text: `质量评分项 (${brief.rubric.length})` }));
        det.appendChild(rub);
        bcard.appendChild(det);
      }
      host.appendChild(bcard);
    }

    if (sc && sc.applicable) {
      const checks = Array.isArray(sc.checks) ? sc.checks : [];
      const bad = checks.filter((c) => c.applicable !== false && c.required && !c.ok);
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'section-title', text: '交付标准评分卡' }),
          pill(`${sc.score ?? '—'} 分 · ${humanScore(sc.status)}`, sc.status === 'ready' ? 'ok' : 'warn'),
          sc.degraded ? pill('降级', 'warn') : null,
          h('span', { class: 'small faint', text: bad.length ? `${bad.length} 项必需检查未过` : '必需项全部通过' }),
        ),
        bad.length && sc.summary ? h('div', { class: 'small muted', style: { marginTop: '8px' }, text: sc.summary }) : null,
      ));
    }

    if (dlv.ready) {
      host.appendChild(h('div', { class: 'card' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'section-title', text: '交付' }),
          pill('已收口', 'ok'),
          h('span', { class: 'small faint', text: `${dlv.count || 0} 文件 · ${fmtBytes(dlv.bytes || 0)}` }),
          h('span', { class: 'grow' }),
          h('button', {
            class: 'btn sm',
            on: {
              click: () => {
                activeTab = 'files';
                rerender(false);
              },
            },
          }, '查看交付'),
        ),
        gatesRow(dlv.verify && dlv.verify.gates),
      ));
    }

    if (detail.report) {
      const det = h('details', { class: 'more-meta report-fold' });
      det.appendChild(h('summary', { text: `汇总报告 · ${detail.report.length} 字符` }));
      const body = h('div', { class: 'msg-body', style: { padding: '10px 0 0', maxHeight: '360px', overflow: 'auto' } });
      body.appendChild(md(detail.report));
      det.appendChild(body);
      host.appendChild(det);
    }

    return host;
  }

  // ── 页头与动作 ──
  async function runBtn(btn, fn) {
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

  function headerActions() {
    const actions = h('div', { class: 'page-actions' });
    const code = topicState(detail).code;
    const act = (label, iconName, cls, fn) => {
      const btn = h('button', { class: `btn sm ${cls || ''}`.trim() }, icon(iconName, 13), label);
      btn.addEventListener('click', () => runBtn(btn, fn));
      return btn;
    };

    if (['running', 'paused', 'queued', 'blocked'].includes(code)) {
      actions.appendChild(act('补充要求', 'message', '', async () => {
        const text = await ctx.prompt({
          title: '补充要求',
          label: '补充要求',
          placeholder: '例如：验收命令必须包含 python3 -m unittest -v',
          confirmLabel: '发送',
        });
        if (!text) return;
        await ctx.action({ action: 'intervene', topic: name, prompt: text, mode: 'steer' }, '已补充要求');
      }));
    }
    if (['running', 'queued', 'blocked'].includes(code)) {
      actions.appendChild(act('暂停', 'pause', '', async () => {
        const yes = await ctx.confirm({ title: '暂停任务', body: `确认在安全点暂停 ${name}？`, confirmLabel: '暂停' });
        if (!yes) return;
        await ctx.cockpitAction({ action: 'pause', task: name }, '已请求暂停');
      }));
    }
    if (code === 'paused') {
      actions.appendChild(act('恢复', 'play', 'primary', async () => {
        await ctx.cockpitAction({ action: 'resume', task: name }, '已恢复推进');
      }));
    }
    if (code === 'failed') {
      actions.appendChild(act('重跑', 'refresh', 'primary', async () => {
        const yes = await ctx.confirm({ title: '放回队列重跑', body: `确认把 ${name} 放回队列重跑？请先确认失败原因已处理。`, confirmLabel: '重跑' });
        if (!yes) return;
        const res = await ctx.flow('retry', name);
        if (!res.ok) throw new Error(res.error || res.output || '重跑失败');
        ctx.toast('已放回队列', 'ok');
        await ctx.refresh({ force: true });
      }));
    }
    if (code === 'done') {
      actions.appendChild(act('验收通过', 'check', 'primary', async () => {
        const yes = await ctx.confirm({ title: '验收通过', body: `确认验收通过 ${name}？`, confirmLabel: '验收通过' });
        if (!yes) return;
        await ctx.cockpitAction({ action: 'accept', task: name }, '已验收通过');
      }));
      actions.appendChild(act('打回', 'back', '', async () => {
        const reason = await ctx.prompt({
          title: '打回返工',
          label: '打回原因',
          placeholder: '说明哪里不满足验收标准…',
          confirmLabel: '打回',
        });
        if (!reason) return;
        const res = await ctx.flow('reject', name, reason);
        if (!res.ok) throw new Error(res.error || res.output || '打回失败');
        ctx.toast('已打回返工', 'ok');
        await ctx.refresh({ force: true });
      }));
    }
    if (!['closed', 'failed'].includes(detail.phase)) {
      actions.appendChild(act('终止', 'x', 'ghost', async () => {
        const reason = await ctx.prompt({
          title: '终止任务',
          label: '终止原因',
          placeholder: '可选：说明为什么人工终止…',
          multiline: false,
          required: false,
          confirmLabel: '终止',
        });
        if (reason === null) return;
        const yes = await ctx.confirm({ title: '终止任务', body: `终止 ${name}，任务会被直接关闭，不会生成交付。`, confirmLabel: '终止', danger: true });
        if (!yes) return;
        await ctx.action({ action: 'close', topic: name, reason: reason || '桌面端人工终止' }, '已终止任务');
      }));
    }
    actions.appendChild(h('button', {
      class: 'btn sm',
      title: '按主题 → 单元 → 会话逐层展开小窗口',
      on: { click: (e) => chain.open({ unitId: '' }, { trigger: e.currentTarget }) },
    }, icon('topology', 13), '层级展开'));
    actions.appendChild(h('button', {
      class: 'btn sm ghost',
      title: '在项目页查看单元树与拓扑图',
      on: { click: () => ctx.navigate({ view: 'projects', topic: name }) },
    }, icon('topology', 13), '项目视图'));
    actions.appendChild(h('button', {
      class: 'btn sm ghost',
      title: '在 Finder 中显示工作区',
      on: { click: () => window.mte.app.reveal('topic', name) },
    }, icon('folder', 13), '工作区'));
    return actions;
  }

  function tabsBar() {
    const eventCount = Array.isArray(detail.events) ? detail.events.length : 0;
    const defs = [
      ['overview', '概览'],
      ['tree', '单元树'],
      ['timeline', '时间线'],
      ['files', '交付'],
      ['events', `事件 ${eventCount}`],
    ];
    const bar = h('div', { class: 'tabs' }, defs.map(([id, label]) => h('button', {
      class: `tab ${activeTab === id ? 'on' : ''}`,
      text: label,
      ...tabAttrs(activeTab === id),
      on: {
        click: () => {
          // 重复点击同一页签也重绘一次：画布 rAF 被后台节流或竞态清空后可自愈。
          activeTab = id;
          if (id === 'tree' && detail.quad_tree) {
            if (!selectedUnit) selectedUnit = detail.quad_tree.unit_id || '';
            if (selectedUnit) ensureUnit(selectedUnit);
          }
          if (id === 'files') {
            ensureDelivery();
            if (selectedFile && !fileData && !fileLoading) selectFile(selectedFile.source, selectedFile.path, selectedFile.bytes);
          }
          rerender(false);
        },
      },
    })));
    return setupTablist(bar, '任务详情视图');
  }

  function treeTab() {
    const root = detail.quad_tree;
    if (!root) return emptyState('没有单元树', '只有 Quad 引擎的任务会产生单元树。');
    if (root.error) return ctx.errorBlock(new Error(root.error));
    if (!selectedUnit) selectedUnit = root.unit_id || '';
    ensureUnit(selectedUnit);
    const counts = countTreeUnits(root);
    const folded = readUnitFold(name);
    const zoomLabel = h('span', { class: 'zoom-label mono', text: '100%' });
    const toolbar = h('div', { class: 'graph-toolbar' },
      h('span', { class: 'graph-stats', text: `${counts.total} 单元 · 完成 ${counts.done} · 运行 ${counts.running} · 失败 ${counts.failed}` }),
      h('span', { class: 'grow' }),
      h('button', { class: 'btn sm', text: '展开全部', on: { click: () => unitGraphInstance && unitGraphInstance.expandAll() } }),
      h('button', { class: 'btn sm', text: '收起全部', on: { click: () => unitGraphInstance && unitGraphInstance.collapseAll() } }),
      h('button', { class: 'btn sm icon-only', title: '适应画布', text: '适应', on: { click: () => unitGraphInstance && unitGraphInstance.fit() } }),
      h('button', { class: 'btn sm icon-only', title: '缩小', text: '−', on: { click: () => unitGraphInstance && unitGraphInstance.zoomBy(0.88) } }),
      h('button', { class: 'btn sm icon-only', title: '实际大小 1:1', text: '1:1', on: { click: () => unitGraphInstance && unitGraphInstance.setZoom(1) } }),
      h('button', { class: 'btn sm icon-only', title: '放大', text: '＋', on: { click: () => unitGraphInstance && unitGraphInstance.zoomBy(1.14) } }),
      zoomLabel,
    );
    const canvas = h('div', { class: 'graph-shell' });
    const inspector = h('div', { class: 'inspector', attrs: { id: 'unit-inspector' } });
    const wrap = h('div', { class: 'tree-graph-layout' }, h('div', { class: 'graph-col' }, toolbar, canvas), inspector);
    // 立即挂载，再在下一帧补一次适应：窗口被遮挡时 rAF 可能被节流，纯 rAF 会让画布长时间空白。
    const mountGraph = () => {
      if (!scope.alive || !document.body.contains(canvas)) return;
      if (canvas.childElementCount) return; // 已挂载（含 rAF 重入）：只等 fit
      unitGraphInstance = new UnitTreeGraph(canvas, {
        collapsed: folded,
        selectedId: selectedUnit,
        onSelect: (id) => selectUnit(id),
        onToggle: (id, on) => {
          if (on) folded.add(id);
          else folded.delete(id);
          writeUnitFold(name, folded);
        },
        onZoom: (z, fit) => {
          zoomLabel.textContent = `${Math.round(z * 100)}%${fit ? ' · 适应' : ''}`;
        },
      });
      unitGraphInstance.setData(root, { selectedId: selectedUnit });
      unitGraphInstance.select(selectedUnit);
    };
    // 先记录挂载函数，render() 把画布真正接上 DOM 后立即执行；
    // 纯 rAF 在窗口被遮挡时会被节流，画布会长时间空白。
    pendingGraphMount = mountGraph;
    return wrap;
  }

  function tabContent() {
    if (activeTab === 'tree') return treeTab();
    if (activeTab === 'timeline') return timelineTab();
    if (activeTab === 'files') return filesTab();
    if (activeTab === 'events') return eventsTab();
    return overviewTab();
  }

  function render() {
    if (!scope.alive) return;
    const scrollHost = container.closest('#view');
    const prevScroll = scrollHost ? scrollHost.scrollTop : 0;
    if (unitGraphInstance) {
      try {
        unitGraphInstance.destroy();
      } catch {
        // ignore
      }
      unitGraphInstance = null;
    }
    clear(container);
    if (detailError && !detail) {
      container.appendChild(ctx.errorBlock(detailError, () => refresh(true)));
      return;
    }
    if (!detail) {
      container.appendChild(loadingBlock('读取任务详情…'));
      return;
    }
    const st = topicState(detail);
    container.appendChild(h('div', { class: 'detail-head' },
      h('div', { class: 'grow' },
        h('button', {
          class: 'btn ghost sm',
          on: { click: () => ctx.openTopic('') },
        }, icon('back', 14), '全部任务'),
        h('div', { class: 'detail-title-row', style: { marginTop: '10px' } },
          h('span', { class: 'detail-name', text: detail.name }),
          pill(st.label, st.tone),
          detail.priority ? pill(`优先级 ${detail.priority}`, 'accent') : null,
          detail.control_state && !['active', 'running'].includes(detail.control_state)
            ? pill(humanPhase(detail.control_state), 'warn') : null,
        ),
        h('div', {
          class: 'small faint',
          style: { marginTop: '7px' },
          text: `更新于 ${relTime(detail.updated_at)} · 创建于 ${fmtTime(detail.created_at)}`,
        }),
      ),
      headerActions(),
    ));

    const goalCard = visualGoal(detail.goal, { title: '任务目标' });
    if (goalCard) container.appendChild(goalCard);
    container.appendChild(tabsBar());
    container.appendChild(hostWrap);
    lwHost.setBase(tabContent());
    if (!lwHost.empty()) lwHost.refresh();
    if (pendingGraphMount) {
      const fn = pendingGraphMount;
      pendingGraphMount = null;
      fn();
      requestAnimationFrame(fn); // 布局稳定后再补一次适应，重复进入有 childElementCount 守卫
    }

    inspectorEl = container.querySelector('#unit-inspector');
    if (inspectorEl) renderInspector(inspectorEl);
    if (scrollHost) scrollHost.scrollTop = scrollKeep ? prevScroll : 0;
  }

  let timelineError = null;

  async function refresh(force = false) {
    try {
      const [d, g, tl] = await Promise.all([
        ctx.api.get(`/api/console/topic?name=${enc(name)}`),
        ctx.api.get(`/api/console/graph?name=${enc(name)}`).catch(() => null),
        ctx.api.get(`/api/console/timeline?name=${enc(name)}`).catch((err) => {
          timelineError = err;
          return null;
        }),
      ]);
      if (!scope.alive) return;
      detail = d;
      graph = g;
      timeline = tl;
      detailError = null;
      timelineError = tl ? null : timelineError;

      if (!deepHandled && params.unit && detail) {
        deepHandled = true;
        openDrill(params.unit, params.session || '', null);
      }

      if (activeTab === 'files' && !deliveryDetail) ensureDelivery();

      const stateSig = [
        activeTab,
        selectedUnit,
        sessionKey,
        sessionData ? `${sessionData.count}:${(sessionData.messages || []).length}` : '',
        deliveryDetail ? `${deliveryDetail.count}:${(deliveryDetail.files || []).length}` : '',
        selectedFile ? `${selectedFile.source}:${selectedFile.path}` : '',
        fileData ? fileData.kind : '',
        fileError,
        fileLoading,
        sessionLoading,
      ].join('|');
      const hash = JSON.stringify({ d: detail, g: graph, t: timeline, stateSig });
      if (force || hash !== lastHash) {
        lastHash = hash;
        render();
      }
    } catch (err) {
      detailError = err;
      render();
    }
  }

  render();
  return {
    refresh,
    destroy() {
      lwHost.destroy();
      if (unitGraphInstance) {
        try {
          unitGraphInstance.destroy();
        } catch {
          // ignore
        }
        unitGraphInstance = null;
      }
      scope.dispose();
    },
    showError(err) {
      detailError = err;
      if (!detail) render();
    },
  };
}

export function mount(ctx, container, params) {
  if (params && params.topic) return mountDetail(ctx, container, params.topic, params);
  return mountList(ctx, container);
}
