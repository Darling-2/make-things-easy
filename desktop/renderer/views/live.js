// 实时 — 当前 agent 活动、动作流与全局事件
import {
  h, svg, icon, clear, pill, dot, relTime, fmtInt, fmtTokens, fmtDuration, clip, emptyState, loadingBlock, truncateToWidth,
  humanRole, humanEvent, humanEventExtra, createScope,
} from '../dom.js';

const COL_X = [96, 300, 504, 708];
const AGENT_TEXT = { human: '你', bridge: '消息总线', user: '你' };

function agentName(name) {
  const s = String(name || '');
  return AGENT_TEXT[s] || s || '—';
}
const NODE_W = 158;
const NODE_H = 60;

function agentColumn(name) {
  if (name === 'human') return 0;
  if (name === 'bridge') return 1;
  if (name === 'conductor' || name === 'life') return 2;
  return 3;
}

export function mount(ctx, container) {
  const scope = createScope('live');
  let flow = null;
  let activity = null;
  let events = null;
  let error = null;
  let lastHash = '';
  let selectedAgent = null;

  function flowGraph(d) {
    const agents = (d.agents || []).filter((a) => a && a.name);
    const edges = (d.edges || []).filter((e) => e && e.from !== e.to);
    if (!agents.length) return emptyState('没有可绘制的 agent 节点', '');
    const byCol = [[], [], [], []];
    for (const a of agents) byCol[agentColumn(a.name)].push(a);
    const pos = {};
    const CY = 210;
    byCol.forEach((list, ci) => {
      const gap = Math.min(86, 360 / Math.max(1, list.length - 1 || 1));
      const total = (list.length - 1) * gap;
      list.forEach((a, i) => {
        pos[a.name] = { x: COL_X[ci], y: Math.round(CY - total / 2 + i * gap), a };
      });
    });
    // 画布高度按实际节点范围收紧：只有两条节点时不再留一大片空白。
    const ys = Object.values(pos).map((p) => p.y);
    const topLimit = Math.min(...ys) - NODE_H / 2;
    const bottomLimit = Math.max(...ys) + NODE_H / 2;
    const headerY = Math.round(topLimit - 34);
    const viewH = Math.max(150, Math.round(bottomLimit - headerY + 18));
    const root = svg('svg', {
      class: 'flow-svg',
      viewBox: `0 ${headerY} 880 ${viewH}`,
      role: 'img',
      'aria-label': '多智能体消息拓扑图',
    });
    const markerId = 'flow-arrow';
    root.appendChild(svg('defs', {},
      svg('marker', { id: markerId, viewBox: '0 0 10 10', refX: '8.5', refY: '5', markerWidth: '6', markerHeight: '6', orient: 'auto-start-reverse' },
        svg('path', { d: 'M0,0 L10,5 L0,10 z', style: { fill: 'var(--line-strong)' } })),
    ));
    ['入口', '总线', '编排', '执行'].forEach((label, i) => {
      root.appendChild(svg('text', {
        x: COL_X[i] - NODE_W / 2, y: headerY + 16, 'font-size': '9.5', 'letter-spacing': '.12em',
        style: { fill: 'var(--faint)', fontFamily: 'var(--mono)' }, text: label,
      }));
    });
    const maxC = Math.max(1, ...edges.map((e) => Number(e.count) || 1));
    const sel = selectedAgent;
    const touches = (name) => sel && (name === sel || edges.some((e) => (e.from === sel && e.to === name) || (e.to === sel && e.from === name)));
    edges.forEach((e, i) => {
      const a = pos[e.from];
      const b = pos[e.to];
      if (!a || !b) return;
      const mx = (a.x + b.x) / 2;
      const rev = edges.some((x) => x.from === e.to && x.to === e.from);
      const sign = rev ? (e.from < e.to ? -1 : 1) : 0;
      const off = sign * 26;
      const hot = !!e.hot;
      const dimmed = sel && !(e.from === sel || e.to === sel);
      const dx = (a.x + NODE_W / 2 + b.x - NODE_W / 2) / 2 + 26;
      const d = `M${a.x + NODE_W / 2},${a.y} C${mx + 26},${a.y + off} ${mx - 26},${b.y + off} ${b.x - NODE_W / 2},${b.y}`;
      root.appendChild(svg('path', {
        class: `flow-edge${hot ? ' hot' : ''}${dimmed ? ' dim' : ''}`,
        d, fill: 'none',
        style: { stroke: hot ? 'var(--accent)' : 'var(--line-strong)' },
        'stroke-width': (1 + 2.2 * (Number(e.count) || 1) / maxC).toFixed(2),
        ...(hot ? { 'stroke-dasharray': '5 4' } : {}),
        'marker-end': `url(#${markerId})`,
      }, svg('title', { text: `${e.from} → ${e.to}\n${e.count || 0} 条\n最后：${e.last || ''}` })));
      if ((e.count || 0) > 1) {
        root.appendChild(svg('text', {
          x: mx, y: (a.y + b.y) / 2 - 5, 'text-anchor': 'middle', 'font-size': '9',
          style: { fill: 'var(--dim)', fontFamily: 'var(--mono)' }, text: String(e.count),
        }));
      }
      void i;
      void dx;
    });
    agents.forEach((a) => {
      const p = pos[a.name];
      if (!p) return;
      const busy = a.state === 'busy';
      const isSel = sel === a.name;
      const dimmed = sel && !touches(a.name);
      const g = svg('g', {
        class: `flow-node${busy ? ' busy' : ''}${isSel ? ' sel' : ''}${dimmed ? ' dim' : ''}`.replace(/\s+/g, ' ').trim(),
        transform: `translate(${p.x - NODE_W / 2},${p.y - NODE_H / 2})`,
        on: {
          click: () => {
            selectedAgent = selectedAgent === a.name ? null : a.name;
            render();
          },
        },
      },
        svg('title', { text: `${a.name}（${a.role || 'agent'}）\n${a.task || '空闲'}\n模型：${a.model || '—'} · 收 ${a.in || 0} / 发 ${a.out || 0}` }),
        svg('rect', { width: NODE_W, height: NODE_H, rx: '7', class: 'flow-rect' }),
        svg('circle', { cx: 11, cy: 13, r: '3.2', style: { fill: busy ? 'var(--ok)' : 'var(--faint)' } }),
        svg('text', { x: 20, y: 17, 'font-size': '11.5', 'font-weight': '600', style: { fill: 'var(--text)' }, text: truncateToWidth(agentName(a.name), NODE_W - 44, 11.5) }),
        svg('text', { x: 9, y: 33, 'font-size': '9.2', style: { fill: 'var(--dim)' }, text: truncateToWidth(`${a.role || 'agent'}${a.msgs ? ` · ${a.msgs}` : ''}`, NODE_W - 18, 9.2) }),
        svg('text', { x: 9, y: 48, 'font-size': '9', style: { fill: 'var(--faint)' }, text: truncateToWidth(a.task || '空闲', NODE_W - 18, 9) }),
      );
      root.appendChild(g);
    });
    return h('div', { class: 'flow-graph-wrap' }, root);
  }

  function flowMessages(d) {
    const msgs = Array.isArray(d.messages) ? d.messages : [];
    const filtered = selectedAgent
      ? msgs.filter((m) => m.from === selectedAgent || m.to === selectedAgent)
      : msgs;
    if (!filtered.length) {
      return emptyState('没有消息', selectedAgent ? '再点一次节点可取消筛选。' : '');
    }
    const host = h('div', { class: 'msg-stream' });
    for (const m of filtered.slice(0, 60)) {
      host.appendChild(h('div', { class: 'event-row' },
        h('span', { class: 'event-ts', text: (m.ts || '').slice(5, 19) || '—' }),
        h('span', { class: 'flow-who mono', text: agentName(m.from || '?') }),
        icon('chevronRight', 11, 'faint'),
        h('span', { class: 'flow-who mono', text: agentName(m.to || '?') }),
        m.type ? pill(({ request: '请求', response: '回复', notify: '通知', broadcast: '广播' })[m.type] || m.type, m.type === 'request' ? 'warn' : m.type === 'response' ? 'ok' : 'muted') : null,
        h('span', { class: 'event-extra', style: { maxWidth: '46%' }, title: m.content || '', text: clip(m.content || '', 120) }),
      ));
    }
    return host;
  }

  // 状态口径与任务详情的 agent 卡片一致：busy = 已开始、idle = 空闲。
  function agentStateLabel(state) {
    if (state === 'busy' || state === 'running' || state === 'active') return '已开始';
    if (!state || state === 'idle') return '空闲';
    return String(state);
  }

  function flowAgents(d) {
    const agents = Array.isArray(d.agents) ? d.agents : [];
    if (!agents.length) return emptyState('没有活动中的 agent', '当前没有会话在运行。');
    return h('div', { class: 'live-grid' }, agents.map((a) => {
      const active = a.state && a.state !== 'idle';
      const stats = [];
      if (a.in) stats.push(`入 ${fmtInt(a.in)}`);
      if (a.out) stats.push(`出 ${fmtInt(a.out)}`);
      if (a.tools) stats.push(`工具 ${fmtInt(a.tools)}`);
      if (a.tokens_in) stats.push(`Token ${fmtTokens(a.tokens_in)}`);
      if (a.elapsed) stats.push(fmtDuration(a.elapsed));
      return h('div', { class: `live-agent ${active ? 'active' : ''}`.trim() },
        h('div', { class: 'row' },
          dot(active ? 'accent' : 'muted'),
          h('span', { class: 'agent-name', text: agentName(a.name) }),
          pill(agentStateLabel(a.state), active ? 'accent' : 'muted'),
        ),
        (a.role && !(a.name in AGENT_TEXT) && humanRole(a.role) !== agentName(a.name))
          ? h('div', { class: 'small faint', style: { marginTop: '4px' }, text: humanRole(a.role) }) : null,
        a.task ? h('div', { class: 'small muted clamp-2', style: { marginTop: '6px' }, text: a.task }) : null,
        a.model ? h('div', { class: 'cmd-line', text: a.model }) : null,
        h('div', { class: 'row small faint', style: { marginTop: '8px', gap: '12px' } },
          stats.length
            ? stats.map((t) => h('span', { text: t }))
            : h('span', { class: 'faint', text: '暂无调用记录' }),
        ),
      );
    }));
  }

  function activityFeed(d) {
    const current = Array.isArray(d.current) ? d.current : [];
    const items = Array.isArray(d.events) ? d.events : [];
    const host = h('div', {});
    if (current.length) {
      host.appendChild(h('div', { class: 'live-grid', style: { marginBottom: '12px' } }, current.map((c) => h('div', { class: 'live-agent active' },
        h('div', { class: 'row' }, dot('accent'), h('span', { class: 'agent-name', text: c.profile || c.agent || '会话' }), pill(c.running ? '已开始' : agentStateLabel(c.state), c.running ? 'accent' : 'muted')),
        c.model ? h('div', { class: 'cmd-line', text: `${c.model}${c.message_count ? ` · ${c.message_count} 消息` : ''}` }) : null,
        c.cwd ? h('div', { class: 'cmd-line', text: c.cwd }) : null,
      ))));
    }
    if (!items.length) {
      host.appendChild(emptyState('暂无动作流', ''));
      return host;
    }
    for (const ev of [...items].reverse()) {
      host.appendChild(h('div', { class: 'event-row' },
        h('span', { class: 'event-ts', text: (ev.at || ev.ts || '').toString().slice(0, 19) }),
        pill(ev.agent || 'agent', 'muted'),
        pill(ev.kind === 'say' ? '发言' : ev.kind === 'act' ? '动作' : (ev.kind || '事件'), ev.kind === 'say' ? 'muted' : 'accent'),
        h('div', { class: 'grow' },
          h('div', { class: 'small', style: { userSelect: 'text' }, text: clip(ev.text || '', 220) }),
          ev.detail ? h('div', { class: 'small faint', text: clip(ev.detail, 200) }) : null,
        ),
      ));
    }
    return host;
  }

  function eventsList(d) {
    const events = Array.isArray(d.events) ? d.events : [];
    if (!events.length) return emptyState('还没有事件', '任务落账与系统事件会出现在这里。');
    const host = h('div', {});
    for (const ev of [...events].reverse()) {
      const extra = Object.entries(ev).filter(([k]) => !['ts', 'event', 'topic', 'source'].includes(k));
      const rawExtra = extra.map(([k, v]) => `${k}=${typeof v === 'string' ? v : JSON.stringify(v)}`).join(' ');
      const extraText = humanEventExtra(ev);
      host.appendChild(h('div', { class: 'event-row' },
        h('span', { class: 'event-ts', text: ev.ts || '' }),
        h('span', { class: 'event-name', title: ev.event || '', text: humanEvent(ev.event || '') }),
        ev.topic ? h('button', {
          class: 'event-topic',
          text: ev.topic,
          on: { click: () => ctx.openTopic(ev.topic) },
        }) : null,
        extraText ? h('span', { class: 'event-extra', title: rawExtra || extraText, text: extraText }) : null,
      ));
    }
    return host;
  }

  function render() {
    if (!scope.alive) return;
    const scrollHost = container.closest('#view');
    const prevScroll = scrollHost ? scrollHost.scrollTop : 0;
    clear(container);
    if (error && !flow && !events) {
      container.appendChild(ctx.errorBlock(error, () => refresh(true)));
      return;
    }
    container.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '消息拓扑' }),
        selectedAgent ? h('button', { class: 'chip-btn on', text: `只看 ${agentName(selectedAgent)} ✕`, on: { click: () => { selectedAgent = null; render(); } } }) : h('span', { class: 'small faint', text: '点节点筛选' }),
        h('span', { class: 'section-line' }),
        flow && flow.now ? h('span', { class: 'small faint mono', text: flow.now }) : null,
      ),
      flow ? flowGraph(flow) : loadingBlock('读取实时拓扑…'),
    ));

    container.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '当前活动' }),
        h('span', { class: 'section-line' }),
      ),
      flow ? flowAgents(flow) : loadingBlock('读取实时快照…'),
    ));

    container.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '消息流' }),
        selectedAgent ? h('span', { class: 'small faint', text: `仅 ${agentName(selectedAgent)}` }) : null,
        h('span', { class: 'section-line' }),
      ),
      flow ? flowMessages(flow) : loadingBlock('读取消息流…'),
    ));

    container.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '动作流' }),
        h('span', { class: 'section-line' }),
      ),
      activity ? activityFeed(activity) : loadingBlock('读取动作流…'),
    ));

    container.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '全局事件' }),
        h('span', { class: 'section-count', text: events && events.events ? String(events.events.length) : '' }),
        h('span', { class: 'section-line' }),
      ),
      events ? eventsList(events) : loadingBlock('读取事件…'),
    ));
    if (scrollHost) scrollHost.scrollTop = prevScroll;
  }

  async function refresh(force = false) {
    try {
      const [f, a, e] = await Promise.all([
        ctx.api.get('/api/flow').catch((err) => { throw err; }),
        ctx.api.get('/api/activity?limit=80&minutes=720').catch(() => null),
        ctx.api.get('/api/console/events?limit=120'),
      ]);
      flow = f;
      activity = a || { current: [], events: [] };
      events = e;
      error = null;
      const hash = JSON.stringify({ f, a: activity, e });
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
      if (!flow && !events) render();
    },
  };
}
