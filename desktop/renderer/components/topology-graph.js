// topology-graph.js — 真实 agent 拓扑图（移植自控制台 p-topology 的流水线布局）
// 节点 = 受理 / 发现 / 规划 / 执行 / 汇总各阶段的 agent 与工作流；检查者折叠进所属节点底部。
import { svg, clear, truncateToWidth } from '../dom.js';

const TREE_W = {
  topic: 216, agent: 178, phase: 180, wave: 112, workstream: 212,
  verify: 140, review: 168, exception: 200, empty: 188,
};
const TREE_H = {
  topic: 64, agent: 62, phase: 56, wave: 44, workstream: 62,
  verify: 48, review: 50, exception: 60, empty: 44,
};
const KIND_LABEL = {
  topic: '项目', agent: 'AGENT', phase: '阶段', wave: '波次', workstream: '工作流',
  verify: '验收', review: '审查', exception: '异常', empty: '账本',
};
const STATE_TOKEN = {
  done: 'ok', succeeded: 'ok', closed: 'ok',
  current: 'accent', running: 'accent', verifying: 'accent', reviewing: 'accent', revising: 'accent',
  pending: 'faint', legacy: 'faint', cancelled: 'faint',
  warn: 'warn', paused: 'warn', stalled: 'warn',
  bad: 'bad', failed: 'bad', quarantined: 'bad', blocked: 'bad',
};
const ROLE_TOKEN = {
  manager: 'violet', explorer: 'violet', planner: 'accent',
  executor: 'teal', checker: 'warn', assembler: 'ok',
};
const STAGES_CN = ['受理', '自主发现', '规划', '并行执行', '汇总 · 终审'];
const GAP_X = 64;
const GAP_Y = 26;
const TOP = 52;

function clone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

function tokenVar(token) {
  const map = {
    ok: 'var(--ok)', accent: 'var(--accent)', warn: 'var(--warn)', bad: 'var(--bad)',
    teal: 'var(--teal)', violet: 'var(--violet)', faint: 'var(--faint)', dim: 'var(--dim)',
    line: 'var(--line-strong)', text: 'var(--text)', bg: 'var(--panel)', panel2: 'var(--panel-2)',
  };
  return map[token] || 'var(--dim)';
}

export class TopologyGraph {
  constructor(container, options = {}) {
    this.container = container;
    this.onSelectNode = options.onSelectNode || (() => {});
    this.onSelectEdge = options.onSelectEdge || (() => {});
    this.onToggle = options.onToggle || (() => {});
    this.onZoom = options.onZoom || (() => {});
    this.collapsed = new Set(options.collapsed || []);
    this.selected = options.selected || null; // { kind: 'node'|'edge', id }
    this.raw = null;
    this.view = null;
    this.zoom = 1;
    this.fitMode = true;
    this.uid = `tg${Math.random().toString(36).slice(2, 8)}`;
    this.svgEl = null;
    this._drag = null;

    this.viewport = document.createElement('div');
    this.viewport.className = 'graph-viewport topo-viewport';
    this.container.appendChild(this.viewport);
    this._bindPan();
  }

  destroy() {
    this._destroyed = true;
    if (this._handlers) {
      for (const [type, fn, opts] of this._handlers) {
        try { this.viewport.removeEventListener(type, fn, opts); } catch { /* 已失效 */ }
      }
      this._handlers = [];
    }
    clear(this.container);
  }

  _scheduleFit() {
    if (this._destroyed || !this.fitMode) return;
    requestAnimationFrame(() => {
      if (!this._destroyed) this.fit();
    });
  }

  setData(payload, { selected } = {}) {
    this.raw = payload || null;
    if (selected !== undefined) this.selected = selected;
    this._prepare();
    this._render();
    this._scheduleFit();
  }

  setCollapsed(ids) {
    this.collapsed = new Set(ids || []);
    this._prepare();
    this._render();
    this._scheduleFit();
  }

  expandAll() {
    this.collapsed.clear();
    this._prepare();
    this._render();
    this._scheduleFit();
  }

  collapseAll() {
    if (!this.view) return;
    const walk = (n) => {
      if ((n.children || []).length) this.collapsed.add(n.id);
      for (const c of n.children || []) walk(c);
    };
    walk(this.view.tree);
    this._prepare();
    this._render();
    this._scheduleFit();
  }

  select(kind, id) {
    this.selected = kind ? { kind, id } : null;
    if (!this.svgEl) return;
    for (const el of this.svgEl.querySelectorAll('.pt-node.sel, .pt-edge.sel')) el.classList.remove('sel');
    if (!this.selected) return;
    const sel = this.selected.kind === 'node' ? `[data-node="${CSS.escape(this.selected.id)}"]` : `[data-edge="${CSS.escape(this.selected.id)}"]`;
    for (const el of this.svgEl.querySelectorAll(sel)) el.classList.add('sel');
  }

  fit() {
    if (!this.view) return;
    const avail = Math.max(240, this.viewport.clientWidth - 8);
    const z = Math.max(0.55, Math.min(1, avail / Math.max(1, this.view.width)));
    this.zoom = z;
    this.fitMode = true;
    this._applyZoom();
  }

  zoomBy(factor) {
    const next = Math.max(0.4, Math.min(1.8, this.zoom * factor));
    this.zoom = next;
    this.fitMode = false;
    this._applyZoom();
  }

  setZoom(value) {
    this.zoom = Math.max(0.4, Math.min(1.8, value));
    this.fitMode = Math.abs(this.zoom - 1) < 0.001;
    this._applyZoom();
  }

  _applyZoom() {
    if (this.svgEl && this.view) {
      this.svgEl.style.width = `${Math.round(this.view.width * this.zoom)}px`;
      this.svgEl.style.height = `${Math.round(this.view.height * this.zoom)}px`;
    }
    this.onZoom(this.zoom, this.fitMode);
  }

  _prepare() {
    if (!this.raw || !this.raw.tree) {
      this.view = null;
      return;
    }
    const data = clone(this.raw);
    // 检查者折叠进所属 agent（与控制台同一口径）
    const foldOf = {};
    const walkFold = (n) => {
      if (!Array.isArray(n.children) || !n.children.length) return;
      const rev = n.children.filter((c) => c.kind === 'agent' && c.role === 'checker');
      if (rev.length) {
        n.reviews = rev;
        n.children = n.children.filter((c) => !(c.kind === 'agent' && c.role === 'checker'));
        for (const r of rev) foldOf[r.id] = n.id;
      }
      for (const c of n.children) walkFold(c);
    };
    walkFold(data.tree);
    const remap = (id) => foldOf[id] || id;
    for (const e of data.edges || []) {
      if (e._folded) continue;
      e.src = remap(e.src);
      e.dst = remap(e.dst);
      e._folded = true;
    }
    data.edges = (data.edges || []).filter((e) => e.src !== e.dst);

    const nodeById = {};
    const walkNodes = (n, fn) => {
      fn(n);
      for (const c of n.children || []) walkNodes(c, fn);
      for (const r of n.reviews || []) walkNodes(r, fn);
    };
    walkNodes(data.tree, (n) => {
      nodeById[n.id] = n;
    });

    // 折叠单元：隐藏后代
    const hidden = new Set();
    const hiddenCount = {};
    const markHidden = (n, rootId) => {
      for (const c of n.children || []) {
        hidden.add(c.id);
        hiddenCount[rootId] = (hiddenCount[rootId] || 0) + 1;
        markHidden(c, rootId);
      }
    };
    if (this.collapsed.size) {
      walkNodes(data.tree, (n) => {
        if (this.collapsed.has(n.id)) markHidden(n, n.id);
      });
    }
    const isCollapsed = (n) => this.collapsed.has(n.id);

    const childNodes = (data.child_units || []).map((c) => {
      if (c.missing) {
        return {
          id: `child:${c.name}`, kind: 'topic', missing: true, title: c.name,
          sub: '账本读不到（容器声明了它）', state: 'bad', session_keys: [], event_prefixes: [],
          children: [], reviews: [],
        };
      }
      return {
        id: `child:${c.name}`, kind: 'topic', child_topic: c.name,
        title: c.name, depth: c.depth || 0, unit_id: c.unit_id || '',
        control_state: c.control_state || 'active',
        terminal_outcome: c.terminal_outcome || '',
        sub: `${c.phase || '?'} · ${(c.ws && c.ws.succeeded) || 0}/${(c.ws && c.ws.total) || 0} 工作流`,
        state: c.phase === 'closed' ? 'closed' : ['paused', 'failed', 'quarantined'].includes(c.phase) ? c.phase : 'current',
        session_keys: [], event_prefixes: [], children: [], reviews: [],
      };
    });
    if (this.collapsed.has('root')) for (const k of childNodes) hidden.add(k.id);

    const stages = [[], [], [], [], []];
    stages[0] = [data.tree, ...childNodes];
    for (const b of data.tree.children || []) {
      if (hidden.has(b.id)) continue;
      if (b.id === 'agent:planner') stages[2].push(b);
      else if (b.id === 'agent:assembler') stages[4].push(b);
      else stages[1].push(b);
    }
    const planner = nodeById['agent:planner'];
    for (const w of (planner && planner.children) || []) {
      if (!hidden.has(w.id)) stages[3].push(w);
    }

    const sizes = {};
    for (const col of stages) {
      for (const n of col) {
        const baseW = TREE_W[n.kind] || 190;
        const baseH = TREE_H[n.kind] || 54;
        const extra = !isCollapsed(n) && n.reviews && n.reviews.length ? n.reviews.length * 19 + 6 : 0;
        sizes[n.id] = [baseW, baseH + extra];
      }
    }
    const colW = stages.map((col) => Math.max(0, ...col.map((n) => sizes[n.id][0])));
    const colH = stages.map((col) => col.reduce((a, n) => a + sizes[n.id][1] + GAP_Y, -GAP_Y));
    const maxH = Math.max(1, ...colH);
    const xs = [];
    for (let cx = 22, i = 0; i < stages.length; i += 1) {
      xs[i] = cx;
      cx += colW[i] + (colW[i] ? GAP_X : 0);
    }
    const pos = {};
    stages.forEach((col, i) => {
      if (!col.length) return;
      let y = TOP + Math.max(0, (maxH - colH[i]) / 2);
      for (const n of col) {
        const [w, hgt] = sizes[n.id];
        pos[n.id] = [xs[i], y, w, hgt];
        y += hgt + GAP_Y;
      }
    });
    let maxX = 0;
    let maxY = 0;
    for (const [x, y, w, hgt] of Object.values(pos)) {
      maxX = Math.max(maxX, x + w);
      maxY = Math.max(maxY, y + hgt);
    }
    const width = maxX + 32;
    const height = maxY + 32;

    // 结构边 + 账本边
    const emap = {};
    const struct = [];
    const addE = (src, dst, label) => {
      if (src === dst || !pos[src] || !pos[dst] || emap[`flow:${src}:${dst}`]) return;
      const e = {
        id: `flow:${src}:${dst}`, kind: 'flow', label, src, dst, struct: true,
        session_keys: [...((nodeById[src] || {}).session_keys || []), ...((nodeById[dst] || {}).session_keys || [])],
      };
      emap[e.id] = e;
      struct.push(e);
    };
    const first = stages[1][0] || stages[2][0] || stages[4][0];
    if (first) addE(data.tree.id, first.id, '受理');
    for (const k of childNodes) addE(data.tree.id, k.id, '递归');
    for (const p of stages[2]) for (const w of p.children || []) addE(p.id, w.id, '派发');

    const edgeKey = (e) => `${e.src}|${e.dst}|${e.kind}|${e.label || ''}`;
    const byKey = new Map();
    for (const e of struct) byKey.set(edgeKey(e), e);
    for (const e of data.edges || []) byKey.set(edgeKey(e), { ...e });
    const allEdges = [...byKey.values()].filter((e) => pos[e.src] && pos[e.dst]);
    allEdges.forEach((e, i) => {
      if (emap[e.id] && emap[e.id] !== e) e.id = `${e.id}#${i}`;
      emap[e.id] = e;
    });

    // 端口分散，避免多条同类边叠在一起
    const outGroups = {};
    const inGroups = {};
    for (const e of allEdges) {
      (outGroups[e.src] = outGroups[e.src] || []).push(e);
      (inGroups[e.dst] = inGroups[e.dst] || []).push(e);
    }
    const edgePort = new Map();
    for (const list of Object.values(outGroups)) list.forEach((e, i) => edgePort.set(e, { ...(edgePort.get(e) || {}), oi: i, on: list.length }));
    for (const list of Object.values(inGroups)) list.forEach((e, i) => edgePort.set(e, { ...(edgePort.get(e) || {}), ii: i, inn: list.length }));

    this.view = {
      data, nodeById, hidden, hiddenCount, isCollapsed, stages, sizes, pos, width, height,
      allEdges, emap, edgePort, childNodes,
    };
  }

  _render() {
    clear(this.viewport);
    this.svgEl = null;
    if (!this.view) {
      const empty = document.createElement('div');
      empty.className = 'empty';
      empty.textContent = '没有可显示的真实拓扑数据';
      this.viewport.appendChild(empty);
      return;
    }
    const { data, nodeById, hidden, hiddenCount, isCollapsed, stages, pos, width, height, allEdges, edgePort, childNodes } = this.view;
    const root = svg('svg', {
      class: 'topo-svg', viewBox: `0 0 ${width} ${height}`,
      xmlns: 'http://www.w3.org/2000/svg', role: 'img', 'aria-label': '真实 agent 拓扑图',
      style: { width: `${Math.round(width * this.zoom)}px`, height: `${Math.round(height * this.zoom)}px` },
    });
    const markerId = `${this.uid}-arrow`;
    const defs = svg('defs', {},
      svg('marker', {
        id: markerId, viewBox: '0 0 10 10', refX: '8.5', refY: '5',
        markerWidth: '6', markerHeight: '6', orient: 'auto-start-reverse',
      }, svg('path', { d: 'M0,0 L10,5 L0,10 z', style: { fill: 'var(--dim)' } })),
    );
    root.appendChild(defs);

    // 阶段列头
    stages.forEach((col, i) => {
      if (!col.length) return;
      root.appendChild(svg('text', {
        x: 22 + (col.length ? pos[col[0].id][0] - 22 : 0), y: 26,
        'font-size': '9.5', 'letter-spacing': '.12em',
        style: { fill: 'var(--faint)', fontFamily: 'var(--mono)' },
        text: `${STAGES_CN[i]} · ${col.length}`,
      }));
    });

    const portY = (box, idx, n) => {
      const [, y, , hgt] = box;
      if (!n || n <= 1) return y + hgt / 2;
      const span = Math.min(hgt * 0.7, Math.max(0, hgt - 24));
      return y + hgt / 2 - span / 2 + (span / (n - 1)) * idx;
    };
    const styleOf = (e) => {
      if (e.struct) return { token: 'line', width: 1.1, dash: '' };
      if (e.kind === 'dependency') return { token: 'teal', width: 1.4, dash: '5 4' };
      if (e.kind === 'review') return { token: 'warn', width: 1.4, dash: '4 4' };
      if (e.kind === 'rework') return { token: 'bad', width: 1.4, dash: '2 4' };
      return { token: 'dim', width: 1.3, dash: '4 5' };
    };
    const labelCounts = {};
    for (const e of allEdges) if (e.label && e.label !== '流程') labelCounts[e.label] = (labelCounts[e.label] || 0) + 1;

    // 边
    for (const e of allEdges) {
      const a = pos[e.src];
      const b = pos[e.dst];
      if (!a || !b) continue;
      const p = edgePort.get(e) || { oi: 0, on: 1, ii: 0, inn: 1 };
      const st = styleOf(e);
      const color = tokenVar(st.token);
      let d;
      let lx;
      let ly;
      let anchor = 'middle';
      if (Math.abs(a[0] - b[0]) < 2) {
        const x1 = a[0] + a[2];
        const y1 = portY(a, p.oi, p.on);
        const x2 = b[0] + b[2];
        const y2 = portY(b, p.ii, p.inn);
        const lane = Math.max(x1, x2) + 12;
        d = `M${x1},${y1} H${lane} V${y2} H${x2}`;
        lx = lane + 6;
        ly = (y1 + y2) / 2;
        anchor = 'start';
      } else {
        const x1 = a[0] + a[2];
        const y1 = portY(a, p.oi, p.on);
        const x2 = b[0];
        const y2 = portY(b, p.ii, p.inn);
        const mx = (x1 + x2) / 2;
        d = `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`;
        lx = mx;
        ly = (y1 + y2) / 2 - 5;
      }
      const sel = this.selected && this.selected.kind === 'edge' && this.selected.id === e.id;
      const group = svg('g', {
        class: `pt-edge${sel ? ' sel' : ''}`, 'data-edge': e.id, 'data-src': e.src, 'data-dst': e.dst,
        'data-kind': e.kind || '', tabindex: '0', role: 'button',
        on: {
          click: () => this._pickEdge(e),
          keydown: (ev) => {
            if (ev.key === 'Enter' || ev.key === ' ') {
              ev.preventDefault();
              this._pickEdge(e);
            }
          },
        },
      },
        svg('title', { text: `${e.label || e.kind || '流程'} · ${e.src} → ${e.dst}${e.gate ? ` · ${e.gate}` : ''}` }),
        svg('path', {
          class: 'pt-line', d, fill: 'none', style: { stroke: color }, 'stroke-width': st.width,
          ...(st.dash ? { 'stroke-dasharray': st.dash } : {}),
          'stroke-opacity': '0.85', 'marker-end': `url(#${markerId})`,
        }),
        svg('path', { d, fill: 'none', stroke: 'transparent', 'stroke-width': '14' }),
      );
      root.appendChild(group);
      if (e.label && e.label !== '流程' && labelCounts[e.label] === 1) {
        root.appendChild(svg('text', {
          x: lx, y: ly, 'text-anchor': anchor, 'font-size': '8.5',
          style: { fill: color, paintOrder: 'stroke', stroke: 'var(--panel)', strokeWidth: '3px' },
          text: `${e.label}${e.count > 1 ? ` ×${e.count}` : ''}`,
        }));
      }
    }

    // 节点
    const drawNode = (n) => {
      if (hidden.has(n.id)) return;
      const box = pos[n.id];
      if (!box) return;
      const [x, y, w, hgt] = box;
      const collapsed = isCollapsed(n);
      const token = STATE_TOKEN[n.state] || 'dim';
      const col = tokenVar(token);
      const revs = collapsed ? [] : (n.reviews || []);
      const chipH = revs.length ? revs.length * 19 + 6 : 0;
      const baseY = y + hgt - chipH;
      const selected = this.selected && this.selected.kind === 'node' && this.selected.id === n.id;
      const title = truncateToWidth(n.title || n.id, w - 58, 11.5);
      const sub = truncateToWidth(n.sub || '', w - 24, 9.5);
      const roleToken = n.kind === 'agent' ? (ROLE_TOKEN[n.role] || 'accent') : 'faint';
      const roleColor = tokenVar(roleToken);
      const kindText = (n.kind === 'agent' ? String(n.role || 'agent') : (KIND_LABEL[n.kind] || n.kind)).toUpperCase();
      const childrenCount = (n.children || []).length;
      const hiddenN = hiddenCount[n.id] || 0;
      const clickNode = () => this._pickNode(n);
      const nodeGroup = svg('g', {
        class: `pt-node${selected ? ' sel' : ''}${n.state === 'current' || n.state === 'running' ? ' live' : ''}`,
        'data-node': n.id, 'data-kind': n.kind || '', tabindex: '0', role: 'button',
        'aria-label': n.title || n.id,
        on: {
          click: (ev) => {
            if (ev.target.closest('.pt-col')) return;
            clickNode();
          },
          keydown: (ev) => {
            if (ev.key === 'Enter' || ev.key === ' ') {
              ev.preventDefault();
              clickNode();
            }
          },
        },
      },
        svg('title', { text: `${n.title || n.id}\n${n.sub || ''}\n${KIND_LABEL[n.kind] || n.kind}${n.role ? ` · ${n.role}` : ''}` }),
        svg('rect', { class: 'pt-bg', x, y, width: w, height: hgt, rx: '6', style: { fill: 'var(--panel-2)', stroke: 'var(--line)' }, 'stroke-width': '1' }),
        svg('rect', { x, y: y + 1, width: 3, height: hgt - 2, rx: '1.5', style: { fill: col } }),
        svg('text', {
          class: 'pt-title', x: x + 13, y: y + 21, 'font-size': n.kind === 'topic' ? '12.5' : '11.2',
          'font-weight': '600', style: { fill: 'var(--text)' }, text: title,
        }),
        svg('text', { x: x + 13, y: y + 37, 'font-size': '9.5', style: { fill: 'var(--dim)' }, text: sub }),
        svg('text', {
          x: x + w - 9, y: y + 13, 'text-anchor': 'end', 'font-size': '7.8',
          style: { fill: roleColor, fontFamily: 'var(--mono)', letterSpacing: '.08em' }, text: kindText,
        }),
      );

      if (childrenCount) {
        const chevX = x + w - 10 - kindText.length * 5.4 - 20;
        const chev = svg('g', {
          class: `pt-col${collapsed ? ' on' : ''}`, 'data-node': n.id, tabindex: '0', role: 'button',
          'aria-label': collapsed ? '展开下级单元' : '收起下级单元',
          on: {
            click: (ev) => {
              ev.stopPropagation();
              this._toggle(n.id);
            },
            keydown: (ev) => {
              if (ev.key === 'Enter' || ev.key === ' ') {
                ev.preventDefault();
                ev.stopPropagation();
                this._toggle(n.id);
              }
            },
          },
        },
          svg('title', { text: collapsed ? `展开 ${hiddenN} 个下级单元` : '收起下级单元' }),
          svg('rect', { x: chevX - 8, y: y + 4, width: collapsed ? 30 : 22, height: 18, fill: 'transparent' }),
          collapsed
            ? svg('path', { d: `M${chevX},${y + 9} l4.5,3.5 l-4.5,3.5`, fill: 'none', style: { stroke: 'var(--dim)' }, 'stroke-width': '1.5', 'stroke-linecap': 'round', 'stroke-linejoin': 'round' })
            : svg('path', { d: `M${chevX - 3.5},${y + 10.5} L${chevX},${y + 14} L${chevX + 3.5},${y + 10.5}`, fill: 'none', style: { stroke: 'var(--dim)' }, 'stroke-width': '1.5', 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }),
          collapsed && hiddenN
            ? svg('text', { x: chevX + 7, y: y + 16.5, 'font-size': '8', style: { fill: 'var(--faint)', fontFamily: 'var(--mono)' }, text: `+${hiddenN}` })
            : null,
        );
        nodeGroup.appendChild(chev);
      }

      if (n.verify_commands && n.verify_commands.length) {
        nodeGroup.appendChild(svg('text', {
          x: x + 13, y: baseY - 9, 'font-size': '8.8', style: { fill: 'var(--teal)' },
          text: `验收 ${n.verify_commands.length}`,
        }));
      }
      if (n.session_keys && n.session_keys.length) {
        // 会话提示只是节点信息的一部分：点击交给外层节点处理，避免嵌套交互控件。
        const sess = svg('g', { class: 'pt-sess', 'data-node': n.id },
          svg('title', { text: '点开对话' }),
          svg('text', {
            x: x + w - 10, y: baseY - 9, 'text-anchor': 'end', 'font-size': '8.8',
            style: { fill: 'var(--accent)' }, text: `会话 ${n.session_keys.length}`,
          }),
        );
        nodeGroup.appendChild(sess);
      }
      if (n.state === 'current' || n.state === 'running') {
        nodeGroup.appendChild(svg('circle', { cx: x + w - 12, cy: y + 25, r: '3', style: { fill: col } }));
      }

      // 折叠的检查者行
      revs.forEach((rv, i) => {
        const cw = w - 16;
        const cx = x + 8;
        const cy = y + hgt - 22 - i * 19;
        const rToken = STATE_TOKEN[rv.state] || 'warn';
        const rcol = tokenVar(rToken);
        const chip = svg('g', {
          class: 'pt-chip', 'data-node': rv.id, role: 'button', tabindex: '0',
          on: {
            click: (ev) => {
              ev.stopPropagation();
              this._pickNode(rv);
            },
            keydown: (ev) => {
              if (ev.key === 'Enter' || ev.key === ' ') {
                ev.preventDefault();
                ev.stopPropagation();
                this._pickNode(rv);
              }
            },
          },
        },
          svg('title', { text: `${rv.title || 'checker'} · ${rv.sub || ''} · 点开检查者详情` }),
          svg('rect', { x: cx, y: cy, width: cw, height: 17, rx: '3', style: { fill: 'var(--panel-3)', stroke: rcol }, 'stroke-opacity': '.55' }),
          svg('rect', { x: cx, y: cy, width: 2.5, height: 17, style: { fill: rcol } }),
          svg('text', { x: cx + 9, y: cy + 12, 'font-size': '8.2', style: { fill: rcol, fontFamily: 'var(--mono)', letterSpacing: '.06em' }, text: '检查者' }),
          svg('text', { x: cx + 50, y: cy + 12, 'font-size': '8.2', style: { fill: 'var(--dim)' }, text: truncateToWidth(rv.sub || '审查', cw - 112, 8.2) }),
          svg('text', { x: cx + cw - 8, y: cy + 12, 'text-anchor': 'end', 'font-size': '8.2', style: { fill: rcol }, text: '详情 ›' }),
        );
        nodeGroup.appendChild(chip);
      });
      root.appendChild(nodeGroup);
      for (const c of n.children || []) drawNode(c);
    };
    drawNode(data.tree);
    for (const k of childNodes) drawNode(k);

    this.svgEl = root;
    this.viewport.appendChild(root);
  }

  _pickNode(n) {
    this.select('node', n.id);
    this.onSelectNode(n);
  }

  _pickEdge(e) {
    this.select('edge', e.id);
    this.onSelectEdge(e);
  }

  _toggle(id) {
    if (this.collapsed.has(id)) this.collapsed.delete(id);
    else this.collapsed.add(id);
    this.onToggle(id, this.collapsed.has(id));
    this._prepare();
    this._render();
    this._scheduleFit();
  }

  _bindPan() {
    const onDown = (e) => {
      if (e.button !== 0) return;
      if (e.target.closest('.pt-node')) return;
      this._drag = { x: e.clientX, y: e.clientY, left: this.viewport.scrollLeft, top: this.viewport.scrollTop };
      this.viewport.setPointerCapture(e.pointerId);
      this.viewport.classList.add('dragging');
    };
    const onMove = (e) => {
      if (!this._drag) return;
      this.viewport.scrollLeft = this._drag.left - (e.clientX - this._drag.x);
      this.viewport.scrollTop = this._drag.top - (e.clientY - this._drag.y);
    };
    const onUp = () => {
      if (!this._drag) return;
      this._drag = null;
      this.viewport.classList.remove('dragging');
    };
    this._handlers = [
      ['pointerdown', onDown],
      ['pointermove', onMove],
      ['pointerup', onUp],
      ['pointercancel', onUp],
    ];
    for (const [type, fn] of this._handlers) {
      this.viewport.addEventListener(type, fn);
    }
  }
}
