// visual-blocks.js — 视觉优先的通用信息块集合（与业务无关）
//
// 设计约束：单个区域内纯文字占比 ≤20%。做法是默认用卡片、图标、徽章、进度条、
// 分步卡、门禁轨、事件点阵等结构化视觉承载信息；长原文一律折进按需展开的
// <details>，默认不占据可见面积。所有块复用既有中性单色令牌与状态色。
import { h, icon, fmtInt, humanEvent } from '../dom.js';

const GATE_ORDER = ['C1', 'C2', 'E1', 'C3', 'C4', 'F1'];
const VERDICT_TONE = { accept: 'ok', approve: 'ok', pass: 'ok', ok: 'ok', reject: 'bad', fail: 'bad', revise: 'warn', pending: 'muted' };
const VERDICT_GLYPH = { ok: '✓', bad: '✗', warn: '!', muted: '·' };
const VERDICT_CN = { ok: '通过', bad: '未过', warn: '待改', muted: '待查' };

function clamp(s, max = 96) {
  const t = String(s ?? '').replace(/\s+/g, ' ').trim();
  return t.length > max ? `${t.slice(0, max)}…` : t;
}

/** 指标条：图标 + 大数字 + 短标签，替代文字报表行。 */
export function metricStrip(items = []) {
  const strip = h('div', { class: 'vb-metrics' });
  for (const it of items) {
    if (it === null || it === undefined || it.value === undefined || it.value === null) continue;
    strip.appendChild(h('div', { class: `vb-metric ${it.tone || ''}`.trim(), title: it.hint || '' },
      it.icon ? icon(it.icon, 13) : null,
      h('div', { class: 'vb-metric-body' },
        h('div', { class: 'vb-metric-val', text: String(it.value) }),
        h('div', { class: 'vb-metric-label', text: it.label }),
      ),
    ));
  }
  return strip;
}

/** 分段进度条：每单元一格，配完成/运行/失败数字芯片。 */
export function progressRail({ total = 0, done = 0, running = 0, failed = 0, label = '' } = {}) {
  const wrap = h('div', { class: 'vb-progress' });
  if (label) wrap.appendChild(h('span', { class: 'vb-progress-label', text: label }));
  const bar = h('div', { class: 'seg-bar vb-bar' });
  for (let i = 0; i < total; i += 1) {
    bar.appendChild(h('i', { class: i < done ? 'seg-done' : i < done + running ? 'seg-run' : i < done + running + failed ? 'seg-fail' : 'seg-idle' }));
  }
  wrap.appendChild(bar);
  wrap.appendChild(h('div', { class: 'vb-progress-chips' },
    h('span', { class: 'vb-chip ok', text: `${done} 完成` }),
    running ? h('span', { class: 'vb-chip accent', text: `${running} 进行` }) : null,
    failed ? h('span', { class: 'vb-chip bad', text: `${failed} 失败` }) : null,
    h('span', { class: 'vb-chip muted mono', text: total ? `${Math.round(done / total * 100)}%` : '—' }),
  ));
  return wrap;
}

/** 门禁轨：C1/C2/E1/C3/C4/F1 视觉章 + 状态字形 + 缺陷徽章，替代逐行文字。 */
export function gateRail(checks = {}, { compact = false } = {}) {
  const keys = Object.keys(checks || {});
  if (!keys.length) return null;
  keys.sort((a, b) => {
    const ia = GATE_ORDER.indexOf(a);
    const ib = GATE_ORDER.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
  const rail = h('div', { class: `vb-gates ${compact ? 'compact' : ''}`.trim() });
  for (const key of keys) {
    const c = checks[key] || {};
    const verdict = String(c.verdict || '').toLowerCase();
    const pass = ['accept', 'approve', 'pass', 'ok'].includes(verdict);
    const tone = verdict ? (pass ? 'ok' : VERDICT_TONE[verdict] || 'bad') : 'muted';
    const defects = Array.isArray(c.defects) ? c.defects.length : 0;
    rail.appendChild(h('div', {
      class: `vb-gate ${tone}`,
      title: `${key} · ${c.verdict || '无结论'}${defects ? ` · 缺陷 ${defects}` : ''}`,
    },
      h('span', { class: 'vb-gate-mark', text: VERDICT_GLYPH[tone] || '·' }),
      h('span', { class: 'vb-gate-id mono', text: key }),
      compact ? null : h('span', { class: 'vb-gate-text', text: VERDICT_CN[tone] }),
      defects ? h('span', { class: 'vb-gate-defects mono', text: String(defects) }) : null,
    ));
  }
  return rail;
}

/** 目标摘要卡：把长段落拆成「一句话主标题 + 编号步骤卡」，原文按需展开。 */
export function visualGoal(text, { title = '', maxSteps = 6 } = {}) {
  const full = String(text || '').trim();
  if (!full) return null;
  const box = h('div', { class: 'vb-goal' });
  if (title) box.appendChild(h('div', { class: 'vb-goal-title' }, icon('dot', 12), title));
  const lines = full.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  const steps = [];
  let headline = '';
  for (const line of lines) {
    const m = /^(?:\d+[.)、]|[-•*])\s*(.+)$/.exec(line);
    if (m) steps.push(m[1]);
    else if (!headline) headline = line;
  }
  if (headline) box.appendChild(h('div', { class: 'vb-goal-head', text: clamp(headline, 110) }));
  if (steps.length) {
    const grid = h('div', { class: 'vb-steps' });
    steps.slice(0, maxSteps).forEach((s, i) => {
      grid.appendChild(h('div', { class: 'vb-step', title: s },
        h('span', { class: 'vb-step-num mono', text: String(i + 1).padStart(2, '0') }),
        h('span', { class: 'vb-step-txt', text: clamp(s, 92) }),
      ));
    });
    if (steps.length > maxSteps) grid.appendChild(h('div', { class: 'vb-step more mono', text: `+${steps.length - maxSteps}` }));
    box.appendChild(grid);
  }
  if (full.length > 110 || lines.length > 2) {
    const det = h('details', { class: 'vb-raw' });
    det.appendChild(h('summary', { text: `查看原文 · ${fmtInt(full.length)} 字` }));
    det.appendChild(h('div', { class: 'vb-raw-body', text: full }));
    box.appendChild(det);
  }
  return box;
}

/** 契约/属性网格：图标 + 短标签卡，长值默认两行截断并可点开详情。 */
export function specGrid(entries = []) {
  const rows = entries.filter((e) => e && e.value !== undefined && e.value !== null && e.value !== '');
  if (!rows.length) return null;
  const grid = h('div', { class: 'vb-specs' });
  for (const e of rows) {
    const text = typeof e.value === 'string' ? e.value : JSON.stringify(e.value);
    const card = h('div', { class: `vb-spec ${e.span || ''}`.trim(), title: text });
    card.appendChild(h('div', { class: 'vb-spec-head' },
      e.icon ? icon(e.icon, 12) : icon('dot', 12),
      h('span', { class: 'vb-spec-label', text: e.label }),
    ));
    if (text.length > 90) {
      const det = h('details', { class: 'vb-spec-more' });
      det.appendChild(h('summary', { class: 'vb-spec-val', text: clamp(text, 88) }));
      det.appendChild(h('div', { class: 'vb-spec-full', text }));
      card.appendChild(det);
    } else {
      card.appendChild(h('div', { class: 'vb-spec-val', text }));
    }
    grid.appendChild(card);
  }
  return grid;
}

// 未登记事件名的通用降级词表：按词素翻译，避免视觉事件点阵里出现 snake_case 原文。
const EVENT_WORDS = {
  unit: '单元', topic: '任务', check: '检查', checker: '检查者', step: '步骤',
  budget: '预算', reserve: '预占', settle: '结算', calibration: '校准', advisory: '提示',
  family: '家族', degraded: '降级', delivered: '送达', applied: '生效', submitted: '提交',
  failed: '失败', completed: '完成', started: '开始', paused: '暂停', resumed: '恢复',
  intervention: '人工介入', governance: '治理', delegation: '委派', handoff: '交接',
};

function shortEventLabel(raw, humanize) {
  const name = humanize(raw);
  if (name !== raw) return name;
  const words = String(raw || '').split(/[._-]+/).filter(Boolean);
  const mapped = words.map((w) => EVENT_WORDS[w] || (/^[A-Z]\d+$/.test(w) ? w : '')).filter(Boolean);
  return mapped.length ? mapped.join(' · ') : (raw ? '系统事件' : '');
}

/** 事件点阵：时间点 + 图标 + 中文短标签，原始键/值折进 tooltip 与展开项。 */
export function eventRail(events = [], { limit = 6, humanize = humanEvent } = {}) {
  const rows = (Array.isArray(events) ? events : []).slice(-limit).reverse();
  if (!rows.length) return null;
  const rail = h('div', { class: 'vb-events' });
  for (const ev of rows) {
    const raw = String(ev.event || ev.name || '');
    const name = shortEventLabel(raw, humanize);
    const t = String(ev.ts || '').slice(11, 19) || '—';
    rail.appendChild(h('div', { class: 'vb-event', title: `${t} · ${name !== raw ? name : raw}` },
      h('span', { class: 'vb-event-dot' }),
      h('span', { class: 'vb-event-time mono', text: t }),
      h('span', { class: 'vb-event-name', text: clamp(name, 30) }),
    ));
  }
  return rail;
}

/** 文档摘要：标题大纲芯片 + 规模指标 + 折叠全文，避免报告正文铺满一屏。 */
export function digestBanner(text, { label = '文档', renderFull = null } = {}) {
  const full = String(text || '');
  if (full.length <= 500) return null;
  const headings = full.split(/\r?\n/).map((l) => /^\s*#{1,3}\s+(.+)$/.exec(l)).filter(Boolean).map((m) => m[1].trim());
  const wrap = h('div', { class: 'vb-digest' });
  wrap.appendChild(h('div', { class: 'vb-digest-head' },
    icon('file', 13),
    h('span', { class: 'vb-digest-label', text: label }),
    h('span', { class: 'grow' }),
    ...headings.slice(0, 4).map((hd) => h('span', { class: 'vb-outline', title: hd, text: clamp(hd, 24) })),
  ));
  wrap.appendChild(metricStrip([
    { icon: 'file', label: '字数', value: fmtInt(full.length) },
    { icon: 'branch', label: '小节', value: headings.length },
  ]));
  const det = h('details', { class: 'vb-raw' });
  det.appendChild(h('summary', { text: `展开全文 · ${fmtInt(full.length)} 字` }));
  const body = h('div', { class: 'vb-raw-body' });
  if (typeof renderFull === 'function') {
    const rendered = renderFull(full);
    if (rendered) body.appendChild(rendered);
  } else {
    body.textContent = full;
  }
  det.appendChild(body);
  wrap.appendChild(det);
  return wrap;
}

/** 消息角色分布条：会话转录上方的视觉概览，替代逐条统计文字。 */
export function messageDistribution(messages = []) {
  const counts = { user: 0, assistant: 0, tool: 0, system: 0 };
  for (const m of messages || []) {
    const r = String(m.role || 'assistant');
    counts[r in counts ? r : 'system'] += 1;
  }
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  if (!total) return null;
  const wrap = h('div', { class: 'vb-dist' });
  const bar = h('div', { class: 'vb-dist-bar' });
  for (const [role, cls] of [['user', 'u'], ['assistant', 'a'], ['tool', 't'], ['system', 's']]) {
    if (!counts[role]) continue;
    bar.appendChild(h('i', { class: cls, style: { width: `${(counts[role] / total * 100).toFixed(1)}%` } }));
  }
  wrap.appendChild(bar);
  wrap.appendChild(h('div', { class: 'vb-dist-legend' },
    counts.user ? h('span', { class: 'vb-chip', text: `指令 ${counts.user}` }) : null,
    counts.assistant ? h('span', { class: 'vb-chip ok', text: `输出 ${counts.assistant}` }) : null,
    counts.tool ? h('span', { class: 'vb-chip accent', text: `工具 ${counts.tool}` }) : null,
    counts.system ? h('span', { class: 'vb-chip muted', text: `系统 ${counts.system}` }) : null,
  ));
  return wrap;
}
