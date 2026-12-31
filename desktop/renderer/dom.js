// dom.js — 零依赖 DOM 构建、格式化与安全 Markdown-lite 渲染
// 纪律：任何来自后端的数据一律走 textContent / 属性赋值，不拼 innerHTML。

const SVG_NS = 'http://www.w3.org/2000/svg';

const ICONS = {
  brand: '<circle cx="12" cy="5" r="2.6"/><circle cx="5" cy="18" r="2.6"/><circle cx="19" cy="18" r="2.6"/><path d="M12 7.6v3.2M10.2 12.6 6.8 15.6M13.8 12.6l3.4 3"/>',
  cockpit: '<circle cx="12" cy="12" r="9"/><path d="m15.8 8.2-2.2 5.4-5.4 2.2 2.2-5.4z"/>',
  topology: '<circle cx="5.5" cy="6" r="2.4"/><circle cx="18.5" cy="6" r="2.4"/><circle cx="12" cy="18" r="2.4"/><path d="M7.9 6h8.2M6.6 8.2l4 7.2M17.4 8.2l-4 7.2"/>',
  topics: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 12 9 5 9-5"/><path d="m3 16 9 5 9-5"/>',
  deliveries: '<path d="M21 8 12 3 3 8v8l9 5 9-5V8Z"/><path d="m3 8 9 5 9-5"/><path d="M12 13v8"/>',
  agents: '<rect x="4" y="7" width="16" height="12" rx="3"/><path d="M12 3v4M8 3v2M16 3v2"/><circle cx="9.5" cy="13" r="1"/><circle cx="14.5" cy="13" r="1"/>',
  live: '<path d="M3 12h4l2.5-6 4 12 2.5-6H21"/>',
  diagnostics: '<path d="M6 3v6a5 5 0 0 0 10 0V3"/><path d="M11 14v3a4 4 0 0 0 8 0v-2"/><circle cx="19" cy="13" r="2"/>',
  settings: '<path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-2.3 6.3"/><path d="M20 4v7h-7"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  sidebar: '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M9 4v16"/>',
  chevronRight: '<path d="m9 6 6 6-6 6"/>',
  chevronDown: '<path d="m6 9 6 6 6-6"/>',
  back: '<path d="m14 6-6 6 6 6"/>',
  external: '<path d="M14 4h6v6"/><path d="M20 4 11 13"/><path d="M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
  pause: '<path d="M9 5v14M15 5v14"/>',
  play: '<path d="m7 4 13 8-13 8V4Z"/>',
  send: '<path d="M21 3 10 14"/><path d="M21 3 15 21l-5-7-7-5 18-6Z"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  check: '<path d="m4 12 5 5L20 6"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  branch: '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="8" r="2"/><path d="M6 7v10M18 10c0 4-12 2-12 7"/>',
  message: '<path d="M21 12a8 8 0 0 1-8 8H5l-2 2V12a8 8 0 0 1 8-8h2a8 8 0 0 1 8 8Z"/>',
  shield: '<path d="M12 3 4 6v6c0 4.5 3.4 7.8 8 9 4.6-1.2 8-4.5 8-9V6l-8-3Z"/><path d="m9 12 2 2 4-4"/>',
  alert: '<path d="M12 4 2.6 20h18.8L12 4Z"/><path d="M12 10v4M12 17.2v.6"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.5v.5"/>',
  terminal: '<path d="m5 7 5 5-5 5M12 17h7"/>',
  file: '<path d="M6 3h8l4 4v14H6V3Z"/><path d="M14 3v4h4"/>',
  inbox: '<path d="M4 13h4l2 3h4l2-3h4"/><path d="M5 5h14l2 8v5H3v-5l2-8Z"/>',
  arrowUp: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  arrowDown: '<path d="M12 5v14M6 13l6 6 6-6"/>',
  dot: '<circle cx="12" cy="12" r="4" fill="currentColor" stroke="none"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 20c1.5-4 5-5 8-5s6.5 1 8 5"/>',
};

export function icon(name, size = 16, cls = '') {
  const span = document.createElement('span');
  span.className = `ic ${cls}`.trim();
  span.style.width = `${size}px`;
  span.style.height = `${size}px`;
  const markup = ICONS[name];
  if (!markup) return span;
  span.innerHTML = `<svg xmlns="${SVG_NS}" viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${markup}</svg>`;
  return span;
}

// SVG 元素构建器：只用 DOM API + 文本节点，不拼 innerHTML（数据可能来自账本）
export function svg(tag, props, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  if (props && typeof props === 'object') {
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'text') el.textContent = String(value);
      else if (key === 'on' && typeof value === 'object') {
        for (const [evt, fn] of Object.entries(value)) {
          if (typeof fn === 'function') el.addEventListener(evt, fn);
        }
      } else if (key === 'dataset' && typeof value === 'object') Object.assign(el.dataset, value);
      else if (key === 'style' && typeof value === 'object') {
        for (const [sk, sv] of Object.entries(value)) {
          if (sk.startsWith('--')) el.style.setProperty(sk, sv);
          else el.style[sk] = sv;
        }
      } else el.setAttribute(key, String(value));
    }
  }
  append(el, children);
  return el;
}

export function truncateToWidth(text, maxPx, fontPx = 11.5) {
  const s = String(text ?? '');
  const budget = Math.max(4, maxPx / (fontPx * 0.58));
  let acc = 0;
  let out = '';
  for (const ch of s) {
    const w = /[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]/.test(ch) ? 1.72 : 1;
    if (acc + w > budget) return `${out}…`;
    acc += w;
    out += ch;
  }
  return out;
}

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  if (props && typeof props === 'object') {
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'class') el.className = value;
      else if (key === 'text') el.textContent = value;
      else if (key === 'on') {
        for (const [evt, fn] of Object.entries(value)) {
          if (typeof fn === 'function') el.addEventListener(evt, fn);
        }
      } else if (key === 'dataset') Object.assign(el.dataset, value);
      else if (key === 'style' && typeof value === 'object') Object.assign(el.style, value);
      else if (key === 'attrs' && typeof value === 'object') {
        for (const [ak, av] of Object.entries(value)) if (av !== false && av !== null && av !== undefined) el.setAttribute(ak, av);
      } else if (key === 'value') el.value = value;
      else if (key === 'checked' || key === 'disabled' || key === 'selected' || key === 'autofocus') el[key] = Boolean(value);
      else if (key === 'title' || key === 'type' || key === 'placeholder' || key === 'id' || key === 'role' || key === 'tabindex' || key === 'aria-label') el.setAttribute(key, value);
    }
  }
  append(el, children);
  return el;
}

export function append(parent, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) append(parent, child);
    else if (child instanceof Node) parent.appendChild(child);
    else parent.appendChild(document.createTextNode(String(child)));
  }
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
}

// ── 渲染层资源生命周期 ───────────────────────────────────────────
// 每个视图/长生命周期组件持有一个 scope：定时器、window/document 监听、
// Observer 等统一登记，destroy/dispose 时逆序释放。解决切视图后旧轮询
// 定时器、全局监听、Observer 仍被闭包持有导致的 detached DOM 与堆增长。
// 元素自身的 click 监听随节点移除而释放，不在此登记。
const resourceStats = { scopes: 0, timers: 0, listeners: 0, observers: 0 };

export function lifecycleStats() {
  return { ...resourceStats };
}

export function createScope(name = 'view') {
  let disposed = false;
  const cleanups = [];
  const timers = new Set();
  const listeners = [];
  const observers = new Set();
  resourceStats.scopes += 1;

  const scope = {
    name,
    get alive() { return !disposed; },

    /** 注册额外清理函数（如图表 destroy、IPC 退订）；dispose 时逆序执行。 */
    onCleanup(fn) {
      if (typeof fn !== 'function') return;
      if (disposed) { try { fn(); } catch { /* 清理异常不影响卸载 */ } return; }
      cleanups.push(fn);
    },

    /** 登记 addEventListener，dispose 时自动 removeEventListener。 */
    listen(target, type, fn, options) {
      if (!target || typeof target.addEventListener !== 'function' || typeof fn !== 'function') {
        return () => {};
      }
      target.addEventListener(type, fn, options);
      const entry = { target, type, fn, options };
      listeners.push(entry);
      resourceStats.listeners += 1;
      return () => {
        const i = listeners.indexOf(entry);
        if (i >= 0) listeners.splice(i, 1);
        try { target.removeEventListener(type, fn, options); } catch { /* 已失效 */ }
        resourceStats.listeners = Math.max(0, resourceStats.listeners - 1);
      };
    },

    /** 登记 setTimeout；dispose 时 clearTimeout。返回可 cancel 的句柄。 */
    timeout(fn, ms) {
      let id = 0;
      let cancelled = false;
      const release = () => {
        timers.delete(id);
        resourceStats.timers = Math.max(0, resourceStats.timers - 1);
      };
      id = setTimeout(() => {
        release();
        if (!disposed && !cancelled) { try { fn(); } catch { /* 定时器回调异常不影响卸载 */ } }
      }, ms);
      timers.add(id);
      resourceStats.timers += 1;
      return {
        id,
        cancel() {
          if (cancelled) return;
          cancelled = true;
          clearTimeout(id);
          release();
        },
      };
    },

    /** 登记 setInterval；dispose 时 clearInterval。返回可 cancel 的句柄。 */
    interval(fn, ms) {
      const id = setInterval(() => {
        if (disposed) { clearInterval(id); timers.delete(id); return; }
        try { fn(); } catch { /* 回调异常不影响轮询节奏 */ }
      }, ms);
      timers.add(id);
      resourceStats.timers += 1;
      return {
        id,
        cancel() { clearInterval(id); timers.delete(id); resourceStats.timers = Math.max(0, resourceStats.timers - 1); },
      };
    },

    /** 登记 ResizeObserver/IntersectionObserver/MutationObserver。 */
    observe(observer) {
      if (!observer || typeof observer.disconnect !== 'function') return observer;
      observers.add(observer);
      resourceStats.observers += 1;
      return observer;
    },

    /** 代际令牌：异步回调里 `if (scope.stale(token)) return;` 丢弃过期响应。 */
    generation() {
      let seq = 0;
      return {
        next() { return ++seq; },
        current() { return seq; },
        stale(token) { return disposed || token !== seq; },
      };
    },

    dispose() {
      if (disposed) return;
      disposed = true;
      resourceStats.scopes = Math.max(0, resourceStats.scopes - 1);
      for (const id of timers) {
        try { clearTimeout(id); clearInterval(id); } catch { /* 已清理 */ }
      }
      resourceStats.timers = Math.max(0, resourceStats.timers - timers.size);
      timers.clear();
      for (const e of listeners) {
        try { e.target.removeEventListener(e.type, e.fn, e.options); } catch { /* 已失效 */ }
      }
      resourceStats.listeners = Math.max(0, resourceStats.listeners - listeners.length);
      listeners.length = 0;
      for (const ob of observers) {
        try { ob.disconnect(); } catch { /* 已失效 */ }
      }
      resourceStats.observers = Math.max(0, resourceStats.observers - observers.size);
      observers.clear();
      for (let i = cleanups.length - 1; i >= 0; i -= 1) {
        try { cleanups[i](); } catch { /* 单个清理失败不阻断其余清理 */ }
      }
      cleanups.length = 0;
    },
  };
  return scope;
}

/**
 * 有界 LRU（Map 插入顺序实现）。用于按 id 累积、轮询期间只增不减的
 * 缓存（如已展开过的单元详情），避免随浏览的单元数线性增长。
 */
export function createLru(max = 120) {
  const cap = Math.max(1, Math.floor(Number(max) || 120));
  const map = new Map();
  return {
    get(key) {
      if (!map.has(key)) return undefined;
      const value = map.get(key);
      map.delete(key);
      map.set(key, value);
      return value;
    },
    set(key, value) {
      if (map.has(key)) map.delete(key);
      map.set(key, value);
      while (map.size > cap) {
        const oldest = map.keys().next().value;
        map.delete(oldest);
      }
      return value;
    },
    has(key) { return map.has(key); },
    delete(key) { return map.delete(key); },
    clear() { map.clear(); },
    get size() { return map.size; },
  };
}

/** 尊重系统「减少动态效果」偏好（滚动/过渡用）。 */
export function prefersReducedMotion() {
  try {
    return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  } catch {
    return false;
  }
}

/** WAI-ARIA Tabs（手动激活）：页签带 role=tab/aria-selected/tabindex，方向键与 Home/End 移动焦点。 */
export function tabAttrs(active) {
  return {
    role: 'tab',
    attrs: {
      'aria-selected': active ? 'true' : 'false',
      tabindex: active ? '0' : '-1',
    },
  };
}

export function setupTablist(el, label = '') {
  el.setAttribute('role', 'tablist');
  if (label) el.setAttribute('aria-label', label);
  el.addEventListener('keydown', (e) => {
    const tab = e.target.closest && e.target.closest('[role="tab"]');
    if (!tab || !el.contains(tab)) return;
    const tabs = [...el.querySelectorAll('[role="tab"]')];
    const index = tabs.indexOf(tab);
    if (index < 0) return;
    let next = -1;
    if (e.key === 'ArrowRight') next = (index + 1) % tabs.length;
    else if (e.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = tabs.length - 1;
    if (next < 0) return;
    e.preventDefault();
    tabs[next].focus();
  });
  return el;
}

// ── 格式化 ─────────────────────────────────────────────────────────

export function parseTs(ts) {
  if (!ts) return null;
  const s = String(ts);
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]), Number(m[6] || 0));
  return Number.isNaN(d.getTime()) ? null : d;
}

export function relTime(ts) {
  const d = parseTs(ts);
  if (!d) return String(ts || '');
  const diff = (Date.now() - d.getTime()) / 1000;
  if (diff < 0) return fmtTime(d);
  if (diff < 60) return '刚刚';
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  if (diff < 86400 * 7) return `${Math.floor(diff / 86400)} 天前`;
  return fmtTime(d);
}

export function fmtTime(value) {
  const d = value instanceof Date ? value : parseTs(value);
  if (!d) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getMonth() + 1}月${d.getDate()}日 ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function fmtInt(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
  return Number(n).toLocaleString('zh-CN');
}

export function fmtTokens(n) {
  if (n === null || n === undefined) return '—';
  const num = Number(n);
  if (!Number.isFinite(num)) return '—';
  if (num >= 1e9) return `${(num / 1e9).toFixed(1)}B`;
  if (num >= 1e6) return `${(num / 1e6).toFixed(2)}M`;
  if (num >= 1e3) return `${(num / 1e3).toFixed(1)}k`;
  return String(num);
}

export function fmtDuration(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return '—';
  const s = Math.max(0, Number(sec));
  if (s < 60) return `${Math.round(s)} 秒`;
  if (s < 3600) {
    const m = Math.floor(s / 60);
    const sec = Math.round(s % 60);
    return sec ? `${m} 分 ${sec} 秒` : `${m} 分钟`;
  }
  const hours = Math.floor(s / 3600);
  const mins = Math.round((s % 3600) / 60);
  return mins ? `${hours} 小时 ${mins} 分` : `${hours} 小时`;
}

export function fmtBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

export function shortId(value, len = 8) {
  const s = String(value || '');
  return s.length > len ? s.slice(0, len) : s;
}

export function fileLabel(path) {
  const raw = String(path || '');
  let parts = raw.split('/').filter(Boolean);
  // 交付包的存储布局 files/units/<unit_id>/... 只用于磁盘定位，界面展示时去掉哈希层。
  if (parts[0] === 'files' && parts[1] === 'units' && parts.length > 3) parts = parts.slice(3);
  const base = parts.pop() || raw;
  return { base, dir: parts.join('/') };
}

/** 去掉存储哈希目录后的可读路径（原始路径仍用于复制/定位/悬停）。 */
export function displayPath(path) {
  const label = fileLabel(path);
  return label.dir ? `${label.dir}/${label.base}` : label.base;
}

export function clip(text, limit = 120) {
  const s = String(text ?? '').replace(/\s+/g, ' ').trim();
  return s.length > limit ? `${s.slice(0, limit - 1)}…` : s;
}

// 把一段任务目标压成一句话（与后端 console_sessions.headline 同口径）：
// 先剥掉「工作区当前为空…」这类套话开场，再取第一个实义分句，超长在分句符/空白处收口。
const GOAL_BOILERPLATE = [
  '工作区当前为空，直接实现即可，无需探索。',
  '工作区当前为空，直接实现即可，无需探索',
  '工作区当前为空。',
  '当前工作区为空。',
  '工作区为空。',
];

export function shortGoal(text, limit = 28) {
  let s = String(text ?? '').replace(/\s+/g, ' ').trim();
  if (!s) return '';
  for (const pre of GOAL_BOILERPLATE) {
    if (s.startsWith(pre)) {
      s = s.slice(pre.length).replace(/^[ ，,。]+/, '');
      break;
    }
  }
  const sentences = s.split(/(?<=[。！？!?；;])/).map((x) => x.trim()).filter(Boolean);
  const pick = sentences.find((x) => !(x.length <= 40 && x.includes('为空') && (x.includes('工作区') || x.includes('仓库'))))
    || s;
  const t = pick.replace(/[。！？!?；; ]+$/, '');
  if (t.length <= limit) return t;
  let cut = -1;
  const head = t.slice(0, limit + 12);
  for (let i = 0; i < head.length; i += 1) {
    if ('：:，,；;'.includes(head[i]) && i >= Math.max(8, Math.floor(limit * 0.4))) cut = i;
  }
  if (cut > 0) return `${t.slice(0, cut).replace(/[ ，,、；;：:]+$/, '')}…`;
  let piece = t.slice(0, limit);
  for (let k = piece.length - 1; k > Math.max(0, Math.floor(limit * 0.55)); k -= 1) {
    if (' /、·'.includes(piece[k])) {
      piece = piece.slice(0, k);
      break;
    }
  }
  return `${piece.replace(/[ ，,、；;：:]+$/, '')}…`;
}

// ── 状态语义 ───────────────────────────────────────────────────────

export function topicState(topic) {
  if (!topic) return { label: '未知', tone: 'muted', code: 'unknown' };
  const phase = String(topic.phase || '');
  const outcome = String(topic.terminal_outcome || '');
  const control = String(topic.control_state || '');
  if (phase === 'closed') {
    if (outcome === 'succeeded') return { label: '已完成', tone: 'ok', code: 'done' };
    if (outcome === 'cancelled') return { label: '已终止', tone: 'muted', code: 'cancelled' };
    return { label: '已失败', tone: 'bad', code: 'failed' };
  }
  if (phase === 'failed') return { label: '失败了', tone: 'bad', code: 'failed' };
  if (phase === 'quarantined' || control === 'quarantined') return { label: '已隔离', tone: 'bad', code: 'needs_you' };
  if (phase === 'paused' || control === 'paused') return { label: '已暂停', tone: 'warn', code: 'paused' };
  if (phase === 'running' || control === 'running') return { label: '正在推进', tone: 'accent', code: 'running' };
  if (phase === 'received' || phase === 'tagged') return { label: '已入队', tone: 'muted', code: 'queued' };
  return { label: phase || '未知', tone: 'muted', code: 'queued' };
}

export const UNIT_PHASE_LABEL = {
  INIT: '初始化',
  MICRO_PLANNING: '微观规划',
  EXPLORING: '探索',
  AGGREGATING: '聚合',
  MACRO_PLANNING: '宏观决策',
  EXECUTING: '执行',
  WAITING_CHILDREN: '等待子单元',
  COMPLETED: '已完成',
  FAILED: '失败',
};

export function unitState(unit) {
  const phase = String(unit && unit.phase ? unit.phase : '');
  const control = String(unit && unit.control_state ? unit.control_state : '');
  if (phase === 'COMPLETED') return { label: '已完成', tone: 'ok' };
  if (phase === 'FAILED') return { label: '失败', tone: 'bad' };
  if (control === 'paused' || control === 'pausing' || control === 'requested') return { label: '暂停', tone: 'warn' };
  if (phase && phase !== 'INIT') return { label: UNIT_PHASE_LABEL[phase] || phase, tone: 'accent' };
  if (unit && unit.schedule_state === 'blocked') return { label: '等待依赖', tone: 'warn' };
  return { label: UNIT_PHASE_LABEL[phase] || phase || '等待', tone: 'muted' };
}

// ── 文案人话化（界面不直接展示内部枚举） ───────────────────────

const PHASE_TEXT = {
  INIT: '准备中', MICRO_PLANNING: '微观规划', EXPLORING: '探索中', AGGREGATING: '汇总中',
  MACRO_PLANNING: '规划拆分', EXECUTING: '执行中', WAITING_CHILDREN: '等待子单元',
  COMPLETED: '已完成', FAILED: '失败',
  received: '已接收', tagged: '已分类', running: '进行中', closed: '已收尾',
  paused: '已暂停', quarantined: '已隔离', legacy: '旧引擎',
};
const TASK_TYPE_TEXT = {
  code_change: '改代码', build_tool: '做工具', research: '调研', analysis: '数据分析',
  doc: '文档', automation: '自动化', ops: '运维', design: '方案设计', general: '通用任务',
};
const SCORECARD_TEXT = { ready: '通过', needs_work: '待改进', degraded: '降级通过' };
const BUDGET_TEXT = { ok: '正常', suspended: '已暂停' };
const PRESET_TEXT = { unrestricted: '不限量', balanced: '均衡', quiet: '省额度' };

export function humanPhase(value) {
  const s = String(value || '');
  return PHASE_TEXT[s] || s || '—';
}

export function humanTaskType(value) {
  const s = String(value || '');
  return TASK_TYPE_TEXT[s] || s || '未分类';
}

export function humanScore(value) {
  const s = String(value || '');
  return SCORECARD_TEXT[s] || s || '未知';
}

export function humanBudget(value) {
  const s = String(value || '');
  return BUDGET_TEXT[s] || s || '—';
}

export function humanPreset(value) {
  const s = String(value || '');
  return PRESET_TEXT[s] || s || '默认';
}

const ROLE_NAME_TEXT = {
  executor: '执行者', explorer: '探索者', planner: '规划者',
  assembler: '汇总者', checker: '检查者', manager: '管理者',
  scribe: '记录者', user: '用户', human: '你',
};

export function humanRole(value) {
  const s = String(value || '');
  return ROLE_NAME_TEXT[s] || s;
}

const UNIT_SLUG_WORDS = {
  impl: '实现', implementation: '实现', integration: '整合', root: '根',
  fix: '修复', review: '审查', verify: '验证', research: '调研',
  docs: '文档', build: '构建', test: '测试', tests: '测试', setup: '准备',
};

/** 单元英文 slug 的人话展示（root-integration → 根整合，beta-impl → beta 实现）。 */
export function humanUnitName(value) {
  const raw = String(value || '').trim();
  if (!raw) return '';
  if (raw.toLowerCase() === 'root') return '根单元';
  if (!/^[A-Za-z0-9_-]+$/.test(raw)) return raw;
  const parts = raw.split(/[-_]+/).filter(Boolean);
  if (parts.length <= 1) return raw;
  if (!parts.some((p) => UNIT_SLUG_WORDS[p.toLowerCase()])) return raw;
  const words = parts.map((p) => UNIT_SLUG_WORDS[p.toLowerCase()] || p);
  if (words[0] === '根') return `根${words.slice(1).join('')}`;
  return words.join(' ');
}

const EVENT_TEXT = {
  'topic.created': '任务已创建',
  'topic.brief.created': '任务书已生成',
  'intake.cutover': '任务已进入流程',
  'topic.holdout.committed': '验收命令已提交',
  'topic.holdout.degraded': '验收命令降级',
  'topic.resumed': '任务已恢复',
  'topic.paused': '任务已暂停',
  'topic.closed': '任务已收尾',
  'topic.failed': '任务失败',
  'unit.created': '单元已创建',
  'unit.completed': '单元完成',
  'unit.failed': '单元失败',
  'unit.reopened': '单元重开',
  'unit.task_prompt.delivered': '指令已送达',
  'unit.task.completed': '子任务完成',
  'unit.budget.reserve': '预算预占',
  'unit.budget.settle': '预算结算',
  'unit.budget.reservation_reclaimed': '预占已回收',
  'intervention.submitted': '人工介入已提交',
  'intervention.delivered': '人工介入已送达',
  'intervention.applied': '人工介入已生效',
};
const EVENT_EXTRA_KEYS = {
  count: '数量', deliverables: '交付物', task_type: '类型', reason: '原因',
  path: '路径', gate: '检查', task_id: '任务', unit_id: '单元', status: '状态',
  quality_status: '质量', model: '模型', state: '状态', round: '轮次',
  phase: '阶段', mode: '方式', by: '操作者', outcome: '结果', why: '原因',
  task_count: '任务数', write_set: '写集', verify_ok: '验证通过',
};
const EVENT_EXTRA_SKIP = new Set(['ts', 'event', 'topic', 'source', 'sha256']);
const ENUM_TEXT = {
  code_change: '改代码', rubric: '评分项', quad_unit: '单元流程', solo: '单单元',
  standard: '标准流程', full: '完整流程', strong: '强', weak: '弱', degraded: '已降级',
};
const REASON_TEXT = {
  empty_commands: '没有可执行命令',
  holdout_unavailable: '没有可用的验收命令',
};

function humanEventValue(key, value) {
  let val = typeof value === 'string' ? value : JSON.stringify(value);
  if (key === 'task_type') return humanTaskType(val);
  if (key === 'reason' && REASON_TEXT[val]) return REASON_TEXT[val];
  return ENUM_TEXT[val] || val;
}

export function humanEvent(name) {
  const s = String(name || '');
  return EVENT_TEXT[s] || s;
}

/** 事件附加字段的人话文本（键名中文化 + 常见值翻译；超长校验值不铺在行内）。 */
export function humanEventExtra(ev) {
  return Object.entries(ev || {})
    .filter(([k]) => !EVENT_EXTRA_SKIP.has(k))
    .map(([k, v]) => `${EVENT_EXTRA_KEYS[k] || k} ${humanEventValue(k, v)}`)
    .join(' · ');
}

/** 时间线里后端拼好的 `key=value；key=value` 详情，同样翻译成中文键值；非键值文本原样保留。 */
export function humanEventDetail(text) {
  const raw = String(text ?? '');
  if (!raw) return '';
  const parts = raw.split(/[；;]\s*/).filter(Boolean);
  if (!parts.length || !parts.every((p) => /^[a-zA-Z_][\w]*=/.test(p))) return humanInline(raw);
  return parts.map((p) => {
    const i = p.indexOf('=');
    const k = p.slice(0, i);
    if (EVENT_EXTRA_SKIP.has(k)) return '';
    return `${EVENT_EXTRA_KEYS[k] || k} ${humanEventValue(k, p.slice(i + 1))}`;
  }).filter(Boolean).join(' · ');
}

/** 后端证据文本里偶尔夹带的原始枚举词，做最小替换（不改证据数值）。 */
const SPEC_KIND_TEXT = {
  solo: '单单元', standard: '标准流程', full: '完整流程',
  build: '执行单元', explore: '探索单元', container: '容器单元',
};
const VERDICT_TEXT = {
  accept: '通过', approve: '通过', pass: '通过', ok: '通过',
  reject: '未通过', fail: '未通过', revise: '需修改', pending: '待检查',
};

export function humanSpecKind(kind) {
  return SPEC_KIND_TEXT[String(kind || '')] || String(kind || '');
}

export function humanVerdict(verdict) {
  const s = String(verdict || '');
  return VERDICT_TEXT[s.toLowerCase()] || s;
}

export function humanInline(text) {
  return String(text ?? '')
    .replace(/\bcode_change\b/g, '改代码')
    .replace(/\brubric\b/g, '评分项')
    .replace(/\bDoD\b/g, '完成标准');
}

// 长文本默认收起两行，给一个看得见的「展开全文 / 收起」按钮，不靠猜能不能点。
export function expandableText(text, { className = '', limit = 120 } = {}) {
  const full = String(text || '');
  const box = h('div', { class: className, text: full });
  if (full.length <= limit) return box;
  const btn = h('button', { class: 'goal-toggle', type: 'button', text: '展开全文' });
  btn.addEventListener('click', () => {
    const open = box.classList.toggle('open');
    btn.textContent = open ? '收起' : '展开全文';
  });
  return h('div', { class: 'goal-wrap' }, box, btn);
}

export function toneClass(tone) {
  if (['ok', 'warn', 'bad', 'accent', 'muted'].includes(tone)) return tone;
  return 'muted';
}

// ── 安全 Markdown-lite ────────────────────────────────────────────

function appendInline(parent, text) {
  const re = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*)/g;
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
    const token = m[0];
    if (token.startsWith('`')) {
      parent.appendChild(h('code', { class: 'inline-code', text: token.slice(1, -1) }));
    } else if (token.startsWith('**')) {
      parent.appendChild(h('strong', { text: token.slice(2, -2) }));
    } else {
      parent.appendChild(h('em', { text: token.slice(1, -1) }));
    }
    last = m.index + token.length;
  }
  if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
}

/** 单个 Markdown 块渲染的最大字符数：超大报告/日志不一次性建全量 DOM。 */
const MD_MAX_CHARS = 200_000;

export function md(text, opts = {}) {
  const frag = document.createDocumentFragment();
  let raw = String(text ?? '');
  const maxChars = Number(opts.maxChars) > 0 ? Number(opts.maxChars) : MD_MAX_CHARS;
  let truncated = false;
  if (raw.length > maxChars) {
    raw = raw.slice(0, maxChars);
    truncated = true;
  }
  const lines = raw.replace(/\r\n/g, '\n').split('\n');
  let inCode = false;
  let codeLines = [];
  let para = [];

  const flushCode = () => {
    if (!inCode && !codeLines.length) return;
    frag.appendChild(h('pre', { class: 'md-code' }, h('code', { text: codeLines.join('\n') })));
    codeLines = [];
    inCode = false;
  };
  const flushPara = () => {
    if (!para.length) return;
    const p = h('p', { class: 'md-p' });
    appendInline(p, para.join('\n'));
    frag.appendChild(p);
    para = [];
  };

  for (const line of lines) {
    if (/^\s*```/.test(line)) {
      if (inCode) flushCode();
      else {
        flushPara();
        inCode = true;
      }
      continue;
    }
    if (inCode) {
      codeLines.push(line);
      continue;
    }
    if (!line.trim()) {
      flushPara();
      continue;
    }
    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      flushPara();
      const level = Math.min(4, heading[1].length + 2);
      const el = h(`h${level}`, { class: 'md-h' });
      appendInline(el, heading[2]);
      frag.appendChild(el);
      continue;
    }
    const bullet = line.match(/^\s*[-*]\s+(.*)$/);
    if (bullet) {
      flushPara();
      const row = h('div', { class: 'md-li' }, h('span', { class: 'md-bullet', text: '•' }));
      appendInline(row, bullet[1]);
      frag.appendChild(row);
      continue;
    }
    const ordered = line.match(/^\s*(\d+[.)])\s+(.*)$/);
    if (ordered) {
      flushPara();
      const row = h('div', { class: 'md-li' }, h('span', { class: 'md-bullet', text: ordered[1] }));
      appendInline(row, ordered[2]);
      frag.appendChild(row);
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      flushPara();
      const quote = h('blockquote', { class: 'md-quote' });
      appendInline(quote, line.replace(/^\s*>\s?/, ''));
      frag.appendChild(quote);
      continue;
    }
    para.push(line);
  }
  if (inCode) flushCode();
  else flushPara();
  if (truncated) {
    frag.appendChild(h('p', {
      class: 'muted',
      text: '…内容过长，仅渲染前一部分；完整内容请查看原始文件。',
    }));
  }
  return frag;
}

export function pill(label, tone = 'muted', extraClass = '') {
  return h('span', { class: `pill ${toneClass(tone)} ${extraClass}`.trim(), text: label });
}

export function dot(tone = 'muted') {
  return h('span', { class: `dot ${toneClass(tone)}` });
}

export function emptyState(title, hint = '') {
  return h('div', { class: 'empty' }, h('div', { class: 'empty-title', text: title }), hint ? h('div', { class: 'empty-hint', text: hint }) : null);
}

export function loadingBlock(text = '读取中…') {
  return h('div', { class: 'loading' }, h('span', { class: 'spinner' }), h('span', { text }));
}
