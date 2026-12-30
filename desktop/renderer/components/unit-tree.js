// unit-tree.js — Quad Unit 树图表（横向树布局 + SVG 连线 + 可折叠 / 缩放 / 平移）
// 与阶段流水线（从 quad_tree 推导的阶段分布图）
import { h, svg, icon, clear, pill, unitState, shortGoal, humanUnitName } from '../dom.js';

const NODE_W = 252;
const NODE_H = 86;
const GAP_X = 68;
const GAP_Y = 14;

const PHASES = [
  ['INIT', '初始化', 'muted'],
  ['MICRO_PLANNING', '微观规划', 'accent'],
  ['EXPLORING', '探索', 'accent'],
  ['AGGREGATING', '聚合', 'accent'],
  ['MACRO_PLANNING', '宏观决策', 'accent'],
  ['EXECUTING', '执行', 'accent'],
  ['WAITING_CHILDREN', '等待子单元', 'warn'],
  ['COMPLETED', '完成', 'ok'],
  ['FAILED', '失败', 'bad'],
];

export function checksChips(checks) {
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

export function countTreeUnits(root) {
  const counts = { total: 0, byPhase: {}, done: 0, failed: 0, running: 0 };
  const walk = (u) => {
    if (!u || typeof u !== 'object') return;
    counts.total += 1;
    const ph = String(u.phase || 'INIT');
    counts.byPhase[ph] = (counts.byPhase[ph] || 0) + 1;
    if (ph === 'COMPLETED') counts.done += 1;
    else if (ph === 'FAILED') counts.failed += 1;
    else counts.running += 1;
    for (const c of u.children || []) walk(c);
  };
  walk(root);
  return counts;
}

function descendantsCount(node) {
  let n = 0;
  for (const c of node.children || []) n += 1 + descendantsCount(c);
  return n;
}

export function PhasePipeline(quadTree, { compact = false } = {}) {
  const counts = quadTree ? countTreeUnits(quadTree) : { total: 0, byPhase: {}, done: 0, failed: 0, running: 0 };
  const total = Math.max(1, counts.total);
  const host = h('div', { class: `pipeline ${compact ? 'compact' : ''}`.trim() });
  PHASES.forEach(([phase, label, tone], idx) => {
    const count = counts.byPhase[phase] || 0;
    const pct = Math.round((count / total) * 100);
    host.appendChild(h('div', {
      class: `pipe-stage ${count ? `tone-${tone}` : 'zero'}`,
      title: `${label}（${phase}）· ${count} 个单元`,
    },
      h('span', { class: 'pipe-idx', text: String(idx + 1).padStart(2, '0') }),
      h('span', { class: 'pipe-name', text: label }),
      h('span', { class: 'pipe-count', text: String(count) }),
      h('span', { class: 'pipe-bar' }, h('i', { style: { width: `${count ? Math.max(6, pct) : 0}%` } })),
    ));
  });
  return host;
}

export class UnitTreeGraph {
  constructor(container, options = {}) {
    this.container = container;
    this.onSelect = options.onSelect || (() => {});
    this.onToggle = options.onToggle || (() => {});
    this.onZoom = options.onZoom || (() => {});
    this.collapsed = new Set(options.collapsed || []);
    this.selectedId = options.selectedId || '';
    this.root = null;
    this.layout = null;
    this.zoom = 1;
    this.fitMode = true;
    this.tx = 28;
    this.ty = 28;
    this.uid = `ut${Math.random().toString(36).slice(2, 8)}`;
    this._dragging = null;

    this.viewport = h('div', { class: 'graph-viewport unit-graph-viewport', tabindex: '0' });
    this.canvas = h('div', { class: 'graph-canvas' });
    this.edgesLayer = svg('svg', { class: 'graph-edges' });
    this.nodesLayer = h('div', { class: 'graph-nodes' });
    this.canvas.append(this.edgesLayer, this.nodesLayer);
    this.viewport.appendChild(this.canvas);
    this.container.appendChild(this.viewport);
    this._bindInteractions();
    this._ro = new ResizeObserver(() => {
      if (!this._destroyed && this.fitMode) this.fit();
    });
    this._ro.observe(this.viewport);
  }

  destroy() {
    this._destroyed = true;
    try {
      this._ro && this._ro.disconnect();
    } catch {
      // ignore
    }
    if (this._handlers) {
      for (const [type, fn, opts] of this._handlers) {
        try { this.viewport.removeEventListener(type, fn, opts); } catch { /* 已失效 */ }
      }
      this._handlers = [];
    }
    clear(this.container);
  }

  setData(root, { selectedId } = {}) {
    this.root = root || null;
    if (selectedId !== undefined) this.selectedId = selectedId;
    this._render();
    if (this.fitMode) requestAnimationFrame(() => this.fit());
  }

  setCollapsed(ids) {
    this.collapsed = new Set(ids || []);
    this._render();
    if (this.fitMode) requestAnimationFrame(() => this.fit());
  }

  expandAll() {
    this.collapsed.clear();
    this._render();
    if (this.fitMode) requestAnimationFrame(() => this.fit());
  }

  collapseAll() {
    if (!this.root) return;
    const walk = (u) => {
      if ((u.children || []).length) this.collapsed.add(u.unit_id || u.id);
      for (const c of u.children || []) walk(c);
    };
    walk(this.root);
    this._render();
    if (this.fitMode) requestAnimationFrame(() => this.fit());
  }

  toggle(id) {
    if (this.collapsed.has(id)) this.collapsed.delete(id);
    else this.collapsed.add(id);
    this.onToggle(id, this.collapsed.has(id));
    this._render();
    if (this.fitMode) requestAnimationFrame(() => this.fit());
  }

  select(id) {
    this.selectedId = id;
    for (const node of this.nodesLayer.querySelectorAll('.ut-node')) {
      const on = node.dataset.unit === id;
      node.classList.toggle('on', on);
      const main = node.querySelector('.ut-main');
      if (main) main.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
  }

  _buildLayout() {
    const nodes = [];
    const edges = [];
    if (!this.root) return { nodes, edges, width: 0, height: 0 };
    let cursorY = 0;
    const walk = (u, depth) => {
      const id = u.unit_id || u.id || '';
      const children = u.children || [];
      const collapsed = this.collapsed.has(id) && children.length > 0;
      let y;
      if (!children.length || collapsed) {
        y = cursorY;
        cursorY += NODE_H + GAP_Y;
      } else {
        const childYs = [];
        for (const child of children) {
          const rec = walk(child, depth + 1);
          childYs.push(rec.y);
          edges.push({ from: id, to: child.unit_id || child.id || '', tone: rec.tone });
        }
        y = (Math.min(...childYs) + Math.max(...childYs)) / 2;
      }
      const st = unitState(u);
      const rec = { u, id, depth, x: depth * (NODE_W + GAP_X), y, tone: st.tone };
      nodes.push(rec);
      return rec;
    };
    walk(this.root, 0);
    const maxDepth = nodes.reduce((m, n) => Math.max(m, n.depth), 0);
    const width = nodes.length ? maxDepth * (NODE_W + GAP_X) + NODE_W : 0;
    const height = nodes.length ? Math.max(cursorY - GAP_Y, NODE_H) : 0;
    return { nodes, edges, width, height };
  }

  _render() {
    clear(this.nodesLayer);
    this.nodesLayer.style.width = '0';
    this.nodesLayer.style.height = '0';
    for (const child of [...this.edgesLayer.childNodes]) this.edgesLayer.removeChild(child);
    if (!this.root) {
      this.layout = null;
      this.nodesLayer.appendChild(h('div', { class: 'empty' },
        h('div', { class: 'empty-title', text: '没有可显示的单元树' }),
        h('div', { class: 'empty-hint', text: '任务第一次规划后会生成单元树。' }),
      ));
      return;
    }
    const layout = this._buildLayout();
    this.layout = layout;
    const byId = new Map(layout.nodes.map((n) => [n.id, n]));

    // 连线
    const defs = svg('defs', {});
    for (const [tone, color] of [['ok', 'var(--ok)'], ['bad', 'var(--bad)'], ['accent', 'var(--accent)'], ['warn', 'var(--warn)'], ['muted', 'var(--line-strong)']]) {
      defs.appendChild(svg('marker', {
        id: `${this.uid}-arrow-${tone}`, viewBox: '0 0 10 10', refX: '8.5', refY: '5',
        markerWidth: '7', markerHeight: '7', orient: 'auto-start-reverse',
      }, svg('path', { d: 'M0,0 L10,5 L0,10 z', style: { fill: color } })));
    }
    this.edgesLayer.appendChild(defs);
    for (const e of layout.edges) {
      const a = byId.get(e.from);
      const b = byId.get(e.to);
      if (!a || !b) continue;
      const x1 = a.x + NODE_W;
      const y1 = a.y + NODE_H / 2;
      const x2 = b.x;
      const y2 = b.y + NODE_H / 2;
      const dx = Math.max(26, (x2 - x1) / 2);
      const tone = e.tone || 'muted';
      this.edgesLayer.appendChild(svg('path', {
        d: `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`,
        fill: 'none',
        style: { stroke: tone === 'muted' ? 'var(--line-strong)' : `var(--${tone})` },
        'stroke-width': '1.5',
        'stroke-opacity': '0.9',
        'marker-end': `url(#${this.uid}-arrow-${tone})`,
      }));
    }

    // 节点
    for (const rec of layout.nodes) {
      this.nodesLayer.appendChild(this._nodeEl(rec));
    }
    this.edgesLayer.style.width = `${Math.max(layout.width, 1)}px`;
    this.edgesLayer.style.height = `${Math.max(layout.height, 1)}px`;
    this.canvas.style.width = `${Math.max(layout.width, 320)}px`;
    this.canvas.style.height = `${Math.max(layout.height, 200)}px`;
    this._apply();
  }

  _nodeEl(rec) {
    const u = rec.u;
    const st = unitState(u);
    const children = u.children || [];
    const collapsed = this.collapsed.has(rec.id) && children.length > 0;
    const unitName = rec.depth === 0 ? '根单元' : (humanUnitName(u.spec && u.spec.name) || '子单元');
    const goalText = shortGoal(u.goal) || rec.id;
    const selected = this.selectedId === rec.id;
    const node = h('div', {
      class: `ut-node tone-${st.tone} ${selected ? 'on' : ''}`.trim(),
      dataset: { unit: rec.id },
      style: { left: `${rec.x}px`, top: `${rec.y}px`, width: `${NODE_W}px`, height: `${NODE_H}px` },
      title: `${u.goal || rec.id}\n${st.label} · ${rec.id}`,
    });
    node.appendChild(h('span', { class: 'ut-bar' }));
    const meta = h('div', { class: 'ut-meta' },
      h('span', { class: 'ut-id', title: rec.id, text: unitName }),
      h('span', { class: 'ut-phase', text: st.label }),
    );
    if (u.blocked_by && u.blocked_by.length) meta.appendChild(h('span', { class: 'ut-flag warn', text: `等 ${u.blocked_by.length}` }));
    if (u.control_state === 'paused' || u.control_state === 'pausing') meta.appendChild(h('span', { class: 'ut-flag warn', text: '暂停' }));
    if (u.failure_reason) meta.appendChild(h('span', { class: 'ut-flag bad', text: '失败' }));
    // 节点主体用原生 button（可 Tab 聚焦、Enter/Space 激活），折叠按钮作为兄弟节点避免嵌套交互控件。
    const main = h('button', {
      class: 'ut-main',
      type: 'button',
      attrs: { 'aria-label': `${unitName} · ${goalText} · ${st.label}`, 'aria-pressed': selected ? 'true' : 'false' },
      on: {
        click: () => {
          this.select(rec.id);
          this.onSelect(rec.id);
        },
      },
    },
      h('span', { class: 'ut-title', text: goalText }),
      meta,
      checksChips(u.checks),
    );
    node.appendChild(main);
    if (children.length) {
      const count = descendantsCount(u);
      const toggle = h('button', {
        class: `ut-toggle ${collapsed ? 'collapsed' : ''}`.trim(),
        type: 'button',
        title: collapsed ? `展开 ${count} 个子单元` : '收起子单元',
        attrs: { 'aria-label': collapsed ? `展开 ${count} 个子单元` : '收起子单元', 'aria-expanded': collapsed ? 'false' : 'true' },
      },
        icon(collapsed ? 'chevronRight' : 'chevronDown', 12),
        collapsed ? h('span', { class: 'ut-hidden', text: `+${count}` }) : null,
      );
      toggle.addEventListener('click', (e) => {
        e.stopPropagation();
        this.toggle(rec.id);
      });
      node.appendChild(toggle);
    }
    return node;
  }

  _apply() {
    this.canvas.style.transform = `translate(${this.tx}px, ${this.ty}px) scale(${this.zoom})`;
    this.onZoom(this.zoom, this.fitMode);
  }

  fit() {
    if (!this.layout || !this.layout.nodes.length) return;
    const vw = this.viewport.clientWidth;
    const vh = this.viewport.clientHeight;
    if (!vw || !vh) return;
    const pad = 26;
    const z = Math.min(1.05, Math.max(0.4, Math.min(
      (vw - pad * 2) / Math.max(1, this.layout.width),
      (vh - pad * 2) / Math.max(1, this.layout.height),
    )));
    this.zoom = z;
    this.fitMode = true;
    const scaledW = this.layout.width * z;
    const scaledH = this.layout.height * z;
    this.tx = scaledW < vw - pad * 2 ? Math.round((vw - scaledW) / 2) : pad;
    this.ty = scaledH < vh - pad * 2 ? Math.round((vh - scaledH) / 2) : pad;
    this._apply();
  }

  zoomBy(factor) {
    const cx = this.viewport.clientWidth / 2;
    const cy = this.viewport.clientHeight / 2;
    this._zoomAt(cx, cy, factor);
  }

  setZoom(value) {
    const target = Math.max(0.35, Math.min(2.2, value));
    const cx = this.viewport.clientWidth / 2;
    const cy = this.viewport.clientHeight / 2;
    this._zoomAt(cx, cy, target / this.zoom);
  }

  _zoomAt(cx, cy, factor) {
    const next = Math.max(0.35, Math.min(2.2, this.zoom * factor));
    const ratio = next / this.zoom;
    this.tx = cx - (cx - this.tx) * ratio;
    this.ty = cy - (cy - this.ty) * ratio;
    this.zoom = next;
    this.fitMode = false;
    this._apply();
  }

  _bindInteractions() {
    const onWheel = (e) => {
      e.preventDefault();
      const rect = this.viewport.getBoundingClientRect();
      if (e.ctrlKey || e.metaKey) {
        this._zoomAt(e.clientX - rect.left, e.clientY - rect.top, e.deltaY < 0 ? 1.12 : 0.89);
      } else {
        this.tx -= e.deltaX;
        this.ty -= e.deltaY;
        this.fitMode = false;
        this._apply();
      }
    };
    const onDown = (e) => {
      if (e.button !== 0) return;
      if (e.target.closest('.ut-node')) return;
      this._dragging = { x: e.clientX, y: e.clientY, tx: this.tx, ty: this.ty };
      this.viewport.setPointerCapture(e.pointerId);
      this.viewport.classList.add('dragging');
    };
    const onMove = (e) => {
      if (!this._dragging) return;
      this.tx = this._dragging.tx + (e.clientX - this._dragging.x);
      this.ty = this._dragging.ty + (e.clientY - this._dragging.y);
      this.fitMode = false;
      this._apply();
    };
    const onUp = () => {
      if (!this._dragging) return;
      this._dragging = null;
      this.viewport.classList.remove('dragging');
    };
    this._handlers = [
      ['wheel', onWheel, { passive: false }],
      ['pointerdown', onDown],
      ['pointermove', onMove],
      ['pointerup', onUp],
      ['pointercancel', onUp],
    ];
    for (const [type, fn, opts] of this._handlers) {
      this.viewport.addEventListener(type, fn, opts);
    }
  }
}
