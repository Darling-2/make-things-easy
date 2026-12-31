// 诊断 — 与 /api/console/diagnostics 同源的体检结论、证据与修复建议
import {
  h, icon, clear, pill, relTime, fmtInt, fmtBytes, clip, emptyState, loadingBlock, createScope,
} from '../dom.js';
import { metricStrip } from '../components/visual-blocks.js';

const LEVEL_LABEL = { ok: '通过', warn: '警告', error: '错误', unknown: '未知' };
const LEVEL_ICON = { ok: 'check', warn: 'alert', error: 'x', unknown: 'info' };
const AREA_TONE = { ok: 'ok', warn: 'warn', error: 'bad', unknown: 'muted' };

export function mount(ctx, container) {
  const scope = createScope('diagnostics');
  let data = null;
  let error = null;
  let levelFilter = 'all';
  let areaFilter = 'all';
  let lastHash = '';
  // 领域分组折叠状态按 area 记忆，轮询重绘不重置用户手动展开/收起。
  const foldState = new Map();

  function levelIcon(level) {
    const lv = ['ok', 'warn', 'error', 'unknown'].includes(level) ? level : 'unknown';
    return h('span', { class: `diag-level level-${lv}` }, icon(LEVEL_ICON[lv], 15));
  }

  function checkRow(c) {
    const lv = ['ok', 'warn', 'error', 'unknown'].includes(c.level) ? c.level : 'unknown';
    const evidence = Array.isArray(c.evidence) ? c.evidence : [];
    const paths = Array.isArray(c.paths) ? c.paths : [];
    const topics = Array.isArray(c.topics) ? c.topics : [];
    const row = h('div', { class: 'diag-check' },
      levelIcon(lv),
      h('div', { class: 'grow' },
        h('div', { class: 'row wrap' },
          h('span', { class: 'diag-title', text: c.title || c.id || '' }),
          pill(LEVEL_LABEL[lv], lv === 'error' ? 'bad' : lv === 'ok' ? 'ok' : lv === 'warn' ? 'warn' : 'muted'),
          c.source ? h('span', { class: 'small faint mono', style: { marginLeft: 'auto' }, text: c.source }) : null,
        ),
        c.summary ? h('div', { class: 'diag-summary', title: c.summary, text: c.summary }) : null,
        c.remedy ? h('div', { class: 'diag-remedy' },
          icon('check', 12),
          h('span', { class: 'vb-chip ok diag-remedy-chip', title: c.remedy, text: clip(c.remedy, 88) }),
        ) : null,
        (evidence.length || paths.length || topics.length) ? h('details', {
          class: 'small',
          style: { marginTop: '6px' },
          attrs: lv === 'error' || lv === 'warn' ? { open: 'open' } : {},
        },
          h('summary', { class: 'faint', style: { cursor: 'pointer' }, text: `证据与路径（${evidence.length + paths.length + topics.length}）` }),
          evidence.length ? h('div', { class: 'diag-evidence' }, evidence.map((ev) => h('div', { class: 'diag-ev' },
            h('span', { class: 'k', text: ev.k || '—' }),
            h('span', { class: 'v', text: String(ev.v ?? '') }),
          ))) : null,
          paths.length ? h('div', { class: 'diag-evidence' }, h('div', { class: 'diag-ev' },
            h('span', { class: 'k', text: '路径' }),
            h('span', { class: 'v mono', text: paths.join(' · ') }),
          )) : null,
          topics.length ? h('div', { class: 'row wrap', style: { marginTop: '7px' } },
            topics.map((name) => h('button', {
              class: 'event-topic',
              text: String(name),
              on: { click: () => ctx.openTopic(String(name)) },
            })),
          ) : null,
        ) : null,
      ),
    );
    return row;
  }

  function render() {
    if (!scope.alive) return;
    const scrollHost = container.closest('#view');
    const prevScroll = scrollHost ? scrollHost.scrollTop : 0;
    clear(container);
    if (error && !data) {
      container.appendChild(ctx.errorBlock(error, () => refresh(true)));
      return;
    }
    if (!data) {
      container.appendChild(loadingBlock('正在体检…'));
      return;
    }
    const d = data;
    const counts = d.counts || {};
    const checks = Array.isArray(d.checks) ? d.checks : [];
    const areas = Array.isArray(d.areas) ? d.areas : [];
    const verdictLevel = d.verdict || (counts.error ? 'error' : counts.warn ? 'warn' : counts.ok ? 'ok' : 'unknown');
    const res = d.resources || {};

    container.appendChild(h('div', { class: 'diag-verdict' },
      levelIcon(verdictLevel),
      h('div', {},
        h('div', { class: 'verdict-text', style: { fontSize: '16px' }, text: verdictLevel === 'ok' ? '体检通过' : verdictLevel === 'warn' ? '体检有警告' : verdictLevel === 'error' ? '体检发现错误' : '体检结论未知' }),
        h('div', {
          class: 'small faint',
          style: { marginTop: '4px' },
          text: `${d.at || ''}${d.elapsed_ms !== undefined ? ` · 耗时 ${d.elapsed_ms} ms` : ''} · 共 ${checks.length} 项检查`,
        }),
      ),
      h('div', { class: 'diag-verdict-counts' },
        h('div', {}, h('b', { class: 'bad', text: String(counts.error || 0) }), '错误'),
        h('div', {}, h('b', { class: 'warn', text: String(counts.warn || 0) }), '警告'),
        h('div', {}, h('b', { class: 'faint', text: String(counts.unknown || 0) }), '未知'),
        h('div', {}, h('b', { class: 'ok', text: String(counts.ok || 0) }), '通过'),
      ),
    ));

    const memPct = res.mem_used_pct;
    container.appendChild(metricStrip([
      res.mem_avail_mb !== null && res.mem_avail_mb !== undefined
        ? { icon: 'agents', label: '可用内存', value: `${fmtInt(res.mem_avail_mb)} MB`, hint: res.mem_total_mb ? `总计 ${fmtInt(res.mem_total_mb)} MB` : '' } : null,
      memPct !== null && memPct !== undefined
        ? { icon: 'clock', label: '内存占用', value: `${memPct}%`, tone: memPct >= 90 ? 'bad' : memPct >= 75 ? 'warn' : '' } : null,
      res.cpu_pct !== null && res.cpu_pct !== undefined
        ? { icon: 'branch', label: 'CPU', value: `${res.cpu_pct}%`, tone: res.cpu_pct >= 90 ? 'bad' : '', hint: res.cores ? `${res.cores} 核` : '' } : null,
      res.disk && typeof res.disk === 'object'
        ? (() => {
          const rootDisk = res.disk.root || res.disk['/'] || Object.values(res.disk)[0];
          return rootDisk && rootDisk.free_mb !== undefined
            ? { icon: 'folder', label: '磁盘可用', value: `${fmtInt(rootDisk.free_mb)} MB` } : null;
        })() : null,
    ]));

    const levels = h('div', { class: 'checks-filter' });
    for (const lv of ['all', 'error', 'warn', 'unknown', 'ok']) {
      const count = lv === 'all' ? checks.length : checks.filter((c) => c.level === lv).length;
      levels.appendChild(h('button', {
        class: `chip-btn ${levelFilter === lv ? 'on' : ''}`,
        text: `${lv === 'all' ? '全部' : LEVEL_LABEL[lv]} ${count}`,
        on: {
          click: () => {
            levelFilter = lv;
            render();
          },
        },
      }));
    }
    const areaChips = h('div', { class: 'checks-filter', style: { marginTop: '8px' } });
    areaChips.appendChild(h('button', {
      class: `chip-btn ${areaFilter === 'all' ? 'on' : ''}`,
      text: `全部领域 ${areas.length}`,
      on: {
        click: () => {
          areaFilter = 'all';
          render();
        },
      },
    }));
    for (const area of areas) {
      areaChips.appendChild(h('button', {
        class: `chip-btn ${areaFilter === area.id ? 'on' : ''}`,
        title: `最差：${LEVEL_LABEL[area.worst] || area.worst || '未知'}`,
        on: {
          click: () => {
            areaFilter = area.id;
            render();
          },
        },
      },
        h('span', { class: `dot ${AREA_TONE[area.worst] || 'muted'}`, style: { marginRight: '5px' } }),
        `${area.label || area.id} ${area.count}`,
      ));
    }
    container.appendChild(levels);
    container.appendChild(areaChips);

    const visible = checks.filter((c) => (levelFilter === 'all' || c.level === levelFilter) && (areaFilter === 'all' || c.area === areaFilter));
    if (!visible.length) {
      container.appendChild(emptyState('没有匹配的检查项', '换个筛选条件。'));
    } else {
      const grouped = new Map();
      const order = [];
      for (const area of areas) {
        if (!grouped.has(area.id)) grouped.set(area.id, { label: area.label || area.id, items: [], worst: area.worst });
        order.push(area.id);
      }
      for (const c of visible) {
        if (!grouped.has(c.area)) {
          grouped.set(c.area, { label: c.area_label || c.area || '其他', items: [], worst: c.level });
          order.push(c.area);
        }
        grouped.get(c.area).items.push(c);
      }
      for (const key of order) {
        const group = grouped.get(key);
        if (!group.items.length) continue;
        const tone = AREA_TONE[group.worst] || 'muted';
        // 渐进披露：错误/警告组默认展开；通过/未知组默认折叠（用户手动展开后按组记忆）。
        const attention = group.worst === 'error' || group.worst === 'warn' || levelFilter !== 'all' || areaFilter !== 'all';
        if (!foldState.has(key)) foldState.set(key, attention);
        const det = h('details', { class: `diag-area diag-fold ${attention ? 'attention' : ''}`.trim() });
        det.open = foldState.get(key);
        const summary = h('summary', { class: 'diag-fold-head' },
          h('span', { class: 'section-title', text: group.label }),
          h('span', { class: `dot ${tone}` }),
          h('span', { class: 'section-count', text: String(group.items.length) }),
          h('span', { class: 'section-line' }),
        );
        summary.addEventListener('click', () => {
          // click 先于 toggle：读当前 open 取反得到目标态。
          requestAnimationFrame(() => foldState.set(key, det.open));
        });
        det.appendChild(summary);
        const body = h('div', { class: 'diag-area-body' }, group.items.map(checkRow));
        det.appendChild(body);
        container.appendChild(det);
      }
    }
    if (scrollHost) scrollHost.scrollTop = prevScroll;
  }

  async function refresh(force = false) {
    try {
      const next = await ctx.api.get('/api/console/diagnostics');
      data = next;
      error = null;
      const hash = JSON.stringify(next);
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
      if (!data) render();
    },
  };
}
