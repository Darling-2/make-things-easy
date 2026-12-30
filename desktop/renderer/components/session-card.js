// session-card.js — agent 会话卡片：像「子智能体卡片」一样一句话说清
// 谁在做什么（角色 + 标题）、到哪一步（已开始 / 已完成 / 失败 / 待开始）、
// 最近进展一行；耗时 / 轮次 / token / 时间收成第三行，原始 key / 会话 id 折叠进「详情」。
// card 字段由服务端 console_sessions.py 派生（GET /api/console/topic、quad-unit、
// session 消息接口都带）；旧响应没有 card 时这里按裸 key 兜底，不伪装完成态。
import { h, fmtDuration, fmtTokens, relTime } from '../dom.js';
import { parseSessionKey } from './transcript.js';

export const ROLE_LABEL = {
  executor: '执行者', explorer: '探索者', planner: '规划者',
  assembler: '汇总者', checker: '检查者', manager: '管理者', scribe: '记录者',
};
const ROLE_ACTION = {
  executor: '执行任务', explorer: '探索调查', planner: '制定计划',
  assembler: '汇总交付', checker: '检查评审', manager: '巡检', scribe: '整理记录',
};
export const STATUS_LABEL = { started: '已开始', done: '已完成', failed: '失败', pending: '待开始' };
const STATUS_TONE = { started: 'accent', done: 'ok', failed: 'bad', pending: 'muted' };
const STATUS_RANK = { started: 0, failed: 1, pending: 2, done: 3 };

/** 把 sessions 行（或任意带 card 的对象）归一成卡片；无 card 时只给最低限度字段。 */
export function normCard(row) {
  if (row && row.card && typeof row.card === 'object') return row.card;
  const info = parseSessionKey(row && row.key);
  const role = info.role || '会话';
  const hist = Array.isArray(row && row.history) ? row.history : [];
  const cur = (row && row.current) || hist[hist.length - 1] || {};
  return {
    role,
    role_label: ROLE_LABEL[role] || role,
    unit: '',
    task_id: info.task || '',
    title: ROLE_ACTION[role] || ROLE_LABEL[role] || '会话',
    status: 'pending',
    status_label: '—',
    tone: 'muted',
    summary: '',
    at: cur.at || '',
    turns: hist.length,
    elapsed: null,
    tokens_in: 0,
    tokens_out: 0,
    model: cur.model || '',
    agent: '',
    goal: '',
  };
}

export function statusOf(card) {
  const status = (card && card.status) || 'pending';
  return {
    status,
    label: (card && card.status_label) || STATUS_LABEL[status] || '—',
    tone: (card && card.tone) || STATUS_TONE[status] || 'muted',
  };
}

/** 状态药丸：小圆点 + 「已开始 / 已完成 / 失败 / 待开始」。 */
export function statusChip(card) {
  const st = statusOf(card);
  return h('span', { class: `as-status ${st.tone}` },
    h('i', { class: `as-dot ${st.status === 'started' ? 'pulse' : ''}`.trim() }),
    st.label,
  );
}

export function metaBits(card) {
  const bits = [];
  if (card.turns) bits.push(`${card.turns} 轮`);
  if (card.elapsed !== null && card.elapsed !== undefined) bits.push(fmtDuration(card.elapsed));
  if (card.tokens_in || card.tokens_out) {
    bits.push(`入 ${fmtTokens(card.tokens_in)} · 出 ${fmtTokens(card.tokens_out)}`);
  }
  if (card.at) bits.push(relTime(card.at));
  return bits;
}

function cardInner(c, metaText) {
  return [
    h('div', { class: 'as-top' },
      h('span', { class: 'as-role', text: c.role_label || c.role || '会话' }),
      // 顶栏显示「在哪个单元干活」（人看得懂的归属）；task_id 留在「详情」里。
      c.unit ? h('span', { class: 'as-unit', text: c.unit }) : null,
      h('span', { class: 'grow' }),
      statusChip(c),
    ),
    h('div', { class: 'as-title', text: c.title || c.role_label || '会话' }),
    c.summary ? h('div', { class: 'as-sub', text: c.summary }) : null,
    h('div', { class: 'as-meta', text: metaText }),
  ];
}

/** 左侧列表的一张 agent 卡片（按钮）。 */
export function sessionItem(row, { active = false, on } = {}) {
  const c = normCard(row);
  const st = statusOf(c);
  const btn = h('button', {
    class: `as-card ${active ? 'on' : ''}`.trim(),
    dataset: { status: st.status },
    title: c.goal || `${c.role_label || ''} · ${c.title || ''}`,
  }, ...cardInner(c, metaBits(c).join(' · ')));
  if (on) btn.addEventListener('click', on);
  return btn;
}

/** 运行中（已开始）的 agent 卡片：不可点，显示已运行时长。 */
export function liveItem(card) {
  const c = normCard({ card });
  const meta = c.elapsed !== null && c.elapsed !== undefined
    ? `已运行 ${fmtDuration(c.elapsed)}`
    : '刚刚开始';
  return h('div', {
    class: 'as-card live',
    dataset: { status: 'started' },
    title: c.goal || `${c.role_label || ''} · ${c.title || ''}`,
  }, ...cardInner(c, meta));
}

/** 会话页头的 agent 概览卡：标题 + 状态 + 摘要 + 元信息 + 可折叠「详情」。 */
export function sessionHead(card, extraRows = []) {
  const c = card || {};
  const rows = [
    ['角色', c.role_label || c.role || '—'],
    c.unit ? ['单元', c.unit] : null,
    c.task_id ? ['任务', c.task_id] : null,
    c.model ? ['模型', c.model] : null,
    c.agent ? ['执行者', c.agent] : null,
    c.elapsed !== null && c.elapsed !== undefined ? ['用时', fmtDuration(c.elapsed)] : null,
    (c.tokens_in || c.tokens_out)
      ? ['Token', `入 ${fmtTokens(c.tokens_in)} · 出 ${fmtTokens(c.tokens_out)}`] : null,
    c.at ? ['时间', c.at] : null,
    ...extraRows,
  ].filter((x) => x && x[1] !== undefined && x[1] !== null && x[1] !== '');
  const meta = metaBits(c).join(' · ');
  const head = h('div', { class: 'as-head' },
    h('div', { class: 'as-head-main' },
      h('div', { class: 'as-head-title-row' },
        h('span', { class: 'as-head-title', text: c.title || '会话' }),
        c.unit ? h('span', { class: 'as-unit', text: c.unit }) : null,
        statusChip(c),
      ),
      c.summary ? h('div', { class: 'as-head-sub', text: c.summary }) : null,
      meta ? h('div', { class: 'as-head-meta', text: meta }) : null,
    ),
  );
  if (rows.length) {
    head.appendChild(h('details', { class: 'as-details' },
      h('summary', { text: '详情' }),
      h('dl', { class: 'as-dl' },
        rows.flatMap(([k, v]) => [h('dt', { text: k }), h('dd', { text: String(v) })]),
      ),
    ));
  }
  return head;
}

/** 列表排序：正在跑（已开始）置顶，其次失败、待开始、已完成；同组新的在前。 */
export function sortSessionRows(rows) {
  return [...(rows || [])].sort((a, b) => {
    const ca = normCard(a);
    const cb = normCard(b);
    const ra = STATUS_RANK[ca.status] ?? 9;
    const rb = STATUS_RANK[cb.status] ?? 9;
    if (ra !== rb) return ra - rb;
    return String(cb.at || '').localeCompare(String(ca.at || ''));
  });
}

export function sessionCounts(rows) {
  const out = { all: 0, started: 0, done: 0, failed: 0, pending: 0 };
  for (const row of rows || []) {
    const st = statusOf(normCard(row)).status;
    out.all += 1;
    if (out[st] !== undefined) out[st] += 1;
  }
  return out;
}

export function defaultSessionKey(rows) {
  const sorted = sortSessionRows(rows);
  return sorted.length ? sorted[0].key : '';
}