// layered-window.js — 通用「层级小窗口」界面组织与交互模式
//
// 设计思想（与业务无关，可复用到任意逐级下钻场景）：
//   1. 局部展开：每一层都是嵌在父层内容区里的有界小窗口，DOM 嵌套 == 层级关系，
//      不做整页跳转，也不一次铺开全部内容。
//   2. 单焦点：只有最顶层可交互；祖先层保留在四周作为空间上下文，但内容置为 inert，
//      避免同时处理多粒度信息。
//   3. 有序导航：返回（退一层）/ 关闭（关本层及所有子层）/ 面包屑（回到任一层）
//      三种语义明确分离；Esc 与 ⌘[ 退一层，关闭时焦点归还触发元素。
//   4. 声明式复用：用 define() 注册层级工厂、用 createChain() 声明一条层级链，
//      导航、面包屑、焦点、键盘、生命周期全部由本模块统一提供。
import { h, icon, clear } from '../dom.js';

const ARROW = '›';

export class LayeredWindowHost {
  constructor(hostEl, { rootLabel = '层级小窗口', maxDepth = 5, onChange = null, notify = null } = {}) {
    this.hostEl = hostEl;
    this.rootLabel = rootLabel;
    this.maxDepth = maxDepth;
    this.onChange = onChange;
    this.notify = typeof notify === 'function' ? notify : null;
    this.factories = new Map();
    this.frames = []; // 从根到顶层的有序栈
    this.seq = 0;
    this.destroyed = false;

    this.baseEl = h('div', { class: 'lw-base' });
    this.stackEl = h('div', { class: 'lw-stack', attrs: { role: 'region', 'aria-label': rootLabel } });
    clear(hostEl);
    hostEl.append(this.baseEl, this.stackEl);

    this.onKeydown = (e) => {
      if (!this.frames.length || e.defaultPrevented) return;
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        if (this.frames.length > 1) this.back();
        else this.close();
      } else if ((e.metaKey || e.ctrlKey) && e.key === '[') {
        e.preventDefault();
        e.stopPropagation();
        this.back();
      }
    };
    hostEl.addEventListener('keydown', this.onKeydown);
    this.onStackClick = (e) => {
      if (e.target === this.stackEl && this.frames.length) this.close();
    };
    this.stackEl.addEventListener('click', this.onStackClick);
  }

  /** 宿主底层内容（第 0 层）：小窗口打开时仍在周围可见，提供位置感。 */
  setBase(content) {
    clear(this.baseEl);
    if (content) this.baseEl.appendChild(content);
    return this;
  }

  /** 注册可复用的层级工厂：factory(api) -> { title, subtitle, badge, crumbs, render(body), onDestroy } */
  define(kind, factory) {
    this.factories.set(kind, factory);
    return this;
  }

  /** 打开一层小窗口；parent 省略时为根层。返回该层句柄或 null。 */
  open(specOrKind, { parent = null, props = {}, trigger = null } = {}) {
    if (this.destroyed) return null;
    const raw = typeof specOrKind === 'string'
      ? (() => {
        const factory = this.factories.get(specOrKind);
        if (!factory) {
          this._say(`「${specOrKind}」不是已注册的层级类型`);
          return null;
        }
        return factory({ kind: specOrKind, props, host: this, parent });
      })()
      : specOrKind;
    if (!raw) return null;
    const parentFrame = parent ? this.frames.find((f) => f.id === parent) : null;
    if (parent && !parentFrame) {
      this._say('父层级已关闭，无法在其下展开');
      return null;
    }
    const depth = parentFrame ? parentFrame.depth + 1 : 0;
    if (depth >= this.maxDepth) {
      this._say(`层级已达上限（${this.maxDepth} 层），请先返回再展开`);
      return null;
    }

    const id = raw.id || `lw-${++this.seq}`;
    if (this.frames.some((f) => f.id === id)) {
      this._say('该层级已在当前路径中打开');
      return null;
    }

    const title = typeof raw.titleFor === 'function'
      ? String(raw.titleFor(props))
      : String(raw.title || raw.kind || '未命名层级');
    const crumbs = Array.isArray(raw.crumbs)
      ? raw.crumbs.map((c) => ({
        id: String(c.id),
        title: c.id === id ? title : String(c.title),
      }))
      : [...(parentFrame ? parentFrame.crumbs : []), { id, title }];
    if (!crumbs.some((c) => c.id === id)) crumbs.push({ id, title });

    const frameEl = h('section', {
      class: 'lw',
      dataset: { lwId: id, lwDepth: String(depth), lwKind: String(raw.kind || '') },
      attrs: { role: 'group', 'aria-label': title, tabindex: '-1' },
    });
    const head = h('div', { class: 'lw-head' });
    const body = h('div', { class: 'lw-body' });
    const content = h('div', { class: 'lw-content' });

    const api = {
      host: this,
      id,
      kind: raw.kind || '',
      depth,
      props,
      crumbs,
      parent: parentFrame ? parentFrame.id : null,
      drill: (kindOrSpec, childProps = {}, childTrigger = null) =>
        this.open(kindOrSpec, { parent: id, props: childProps, trigger: childTrigger || api.triggerEl }),
      replace: (childProps = {}, childTrigger = null) =>
        this.replaceCurrent(frame, childProps, childTrigger || api.triggerEl),
      back: () => this.back(),
      close: () => this.close(id),
      closeTo: (target) => this.closeTo(target),
      refresh: () => this.refresh(),
      triggerEl: trigger && trigger.isConnected ? trigger : null,
    };

    // 逐层面包屑：每个祖先段都可点击回退，最后一段表示当前层。
    const crumbRow = h('div', { class: 'lw-crumbs', attrs: { 'aria-label': '层级路径' } });
    crumbs.forEach((c, idx) => {
      if (idx) crumbRow.appendChild(h('span', { class: 'lw-sep', text: ARROW, attrs: { 'aria-hidden': 'true' } }));
      const known = this.frames.some((f) => f.id === c.id) || c.id === id;
      const canJump = idx < crumbs.length - 1;
      crumbRow.appendChild(h('button', {
        class: `lw-crumb ${idx === crumbs.length - 1 ? 'current' : ''}`.trim(),
        text: c.title,
        title: c.title,
        attrs: idx === crumbs.length - 1
          ? { 'aria-current': 'step' }
          : { 'aria-label': `返回 ${c.title}` },
        on: canJump ? {
          click: () => {
            if (known) this.closeTo(c.id);
            else this.close(this.frames[0].id); // 直达进入时的虚拟祖先 → 回到宿主底层
          },
        } : undefined,
      }));
    });

    const backBtn = parentFrame ? h('button', {
      class: 'lw-btn lw-back',
      title: `返回 ${parentFrame.title}`,
      attrs: { 'aria-label': `返回 ${parentFrame.title}` },
      on: { click: () => this.back() },
    }, icon('back', 13)) : null;

    const closeBtn = h('button', {
      class: 'lw-btn lw-close',
      title: `关闭 ${title}`,
      attrs: { 'aria-label': `关闭 ${title}` },
      on: { click: () => this.close(id) },
    }, icon('x', 13));

    head.append(
      h('div', { class: 'lw-head-top' },
        backBtn,
        crumbRow,
        h('span', { class: 'grow' }),
        raw.badge ? h('span', { class: 'lw-badge', text: raw.badge }) : null,
        closeBtn,
      ),
      h('div', { class: 'lw-head-title' },
        h('span', { class: 'lw-title', text: title }),
        raw.subtitle ? h('span', { class: 'lw-sub', text: raw.subtitle }) : null,
      ),
    );
    body.append(content);
    frameEl.append(head, body);

    const frame = {
      id, kind: raw.kind || '', title, subtitle: raw.subtitle || '', depth, crumbs,
      props, trigger, el: frameEl, head, body, content, api, raw,
    };
    this.frames.push(frame);
    if (parentFrame) parentFrame.body.appendChild(frameEl);
    else this.stackEl.appendChild(frameEl);

    try {
      const rendered = typeof raw.render === 'function' ? raw.render(content, api) : null;
      if (rendered) content.appendChild(rendered);
    } catch (err) {
      this._renderError(content, api);
    }
    this.syncState();
    if (frameEl.isConnected) {
      frameEl.focus({ preventScroll: true });
      frameEl.scrollIntoView({ block: 'nearest' });
    }
    return frame;
  }

  _renderError(content, api) {
    clear(content);
    const box = h('div', { class: 'lw-error small bad' },
      h('span', { text: '读取失败：内容渲染出错' }),
      h('button', {
        class: 'btn sm',
        on: { click: () => api && typeof api.refresh === 'function' && api.refresh() },
      }, '重试'),
    );
    content.appendChild(box);
  }

  /** 就地替换当前层内容（同层切换条目，不增加嵌套深度）。 */
  replaceCurrent(frameOrId, props = {}, trigger = null) {
    const idx = typeof frameOrId === 'number'
      ? frameOrId
      : this.frames.findIndex((f) => f === frameOrId || f.id === frameOrId);
    if (idx < 0 || idx >= this.frames.length) return null;
    const current = this.frames[idx];
    const parent = idx > 0 ? this.frames[idx - 1].id : null;
    const spec = { ...current.raw, crumbs: current.crumbs.slice(0, -1) };
    this.close(current.id);
    return this.open(spec, { parent, props, trigger: trigger && trigger.isConnected ? trigger : current.trigger });
  }

  /** 退一层；已在根层则关闭全部。 */
  back() {
    if (!this.frames.length) return false;
    if (this.frames.length === 1) return this.close();
    return this.close(this.frames[this.frames.length - 1].id);
  }

  /** 关闭指定层及其所有后代；省略 id 时关闭全部。 */
  close(id) {
    if (this.destroyed || !this.frames.length) return false;
    const idx = id === undefined || id === null
      ? 0
      : this.frames.findIndex((f) => f.id === id);
    if (idx < 0) return false;
    const removed = this.frames.splice(idx);
    for (const f of removed.slice().reverse()) {
      try {
        if (typeof f.raw.onDestroy === 'function') f.raw.onDestroy(f.api);
      } catch {
        // 单层清理失败不影响其余层退出
      }
      f.el.remove();
    }
    this.syncState();
    const top = this.frames[this.frames.length - 1];
    const trigger = removed[0] && removed[0].trigger;
    const focusTarget = top ? top.el
      : (trigger && trigger.isConnected ? trigger
        : (this.frames[0] ? this.frames[0].el : null));
    if (focusTarget && typeof focusTarget.focus === 'function') focusTarget.focus({ preventScroll: true });
    return true;
  }

  /** 回到指定层（按 id、kind 或深度索引），关闭其后所有子层。 */
  closeTo(target) {
    if (!this.frames.length) return false;
    let idx = -1;
    if (typeof target === 'number') idx = target >= 0 && target < this.frames.length ? target : -1;
    else idx = this.frames.findIndex((f) => f.id === target || f.kind === target);
    if (idx < 0 || idx === this.frames.length - 1) return false;
    return this.close(this.frames[idx + 1].id);
  }

  _say(msg) {
    if (this.notify) this.notify(msg);
  }

  /** 在当前数据下重绘所有已打开层的内容，保留层级、面包屑与滚动位置。 */
  refresh() {
    if (this.destroyed) return;
    const scrolls = this.frames.map((f) => f.content.scrollTop);
    this.frames.forEach((f, i) => {
      if (typeof f.raw.render !== 'function') return;
      clear(f.content);
      try {
        const rendered = f.raw.render(f.content, f.api);
        if (rendered) f.content.appendChild(rendered);
      } catch (err) {
        this._renderError(f.content, f.api);
      }
      f.content.scrollTop = Math.min(scrolls[i] || 0, Math.max(0, f.content.scrollHeight - f.content.clientHeight));
    });
    this.syncState();
  }

  stack() {
    return this.frames.map((f) => ({ id: f.id, kind: f.kind, title: f.title, depth: f.depth }));
  }

  empty() {
    return this.frames.length === 0;
  }

  syncState() {
    const top = this.frames[this.frames.length - 1];
    this.hostEl.classList.toggle('lw-open', Boolean(top));
    this.baseEl.inert = Boolean(top);
    this.frames.forEach((f, idx) => {
      const active = f === top;
      f.el.classList.toggle('active', active);
      f.el.classList.toggle('ancestor', !active);
      const hasChild = idx < this.frames.length - 1;
      f.el.classList.toggle('has-child', hasChild);
      // 祖先层仅作为可见上下文，内容与头部不可交互；顶层完全可操作。
      for (const part of [f.head, f.content]) {
        part.inert = !active;
        if (!active) part.setAttribute('aria-hidden', 'true');
        else part.removeAttribute('aria-hidden');
      }
    });
    if (typeof this.onChange === 'function') this.onChange(this.stack());
  }

  destroy() {
    if (this.destroyed) return;
    this.close();
    this.hostEl.removeEventListener('keydown', this.onKeydown);
    this.stackEl.removeEventListener('click', this.onStackClick);
    this.factories.clear();
    this.destroyed = true;
  }
}

/**
 * 声明式层级链：把任意业务对象组织成「层 0 → 层 1 → 层 2 …」。
 * levels[i] = { kind, title(props), subtitle?(props), badge?(props), render(body, api), crumbs?(props) }
 * 其余导航/焦点/键盘/生命周期全部复用 LayeredWindowHost。
 */
export function createChain(host, { levels, onOpen = null }) {
  const byKind = new Map(levels.map((l, i) => [l.kind, { ...l, index: i }]));
  // 把每一层注册为宿主可复用的工厂：api.drill('kind', props) 与链内跳转同一语义。
  for (const lv of levels) {
    host.define(lv.kind, ({ props, parent, host: owner }) => {
      const parentFrame = parent ? owner.frames.find((f) => f.id === parent) : null;
      return levelSpec(lv.kind, props, parentFrame ? parentFrame.crumbs : []);
    });
  }

  function levelSpec(kind, props, ancestors) {
    const def = byKind.get(kind);
    if (!def) return null;
    const title = typeof def.title === 'function' ? def.title(props) : def.title;
    const customCrumbs = typeof def.crumbs === 'function'
      ? def.crumbs(props, ancestors)
      : [...ancestors.map((a) => ({ id: a.id, title: a.title })), { id: `lw-l${def.index}`, title }];
    return {
      id: `lw-l${def.index}`,
      kind: def.kind,
      title,
      titleFor: typeof def.title === 'function' ? def.title : () => def.title,
      subtitle: typeof def.subtitle === 'function' ? def.subtitle(props) : def.subtitle,
      badge: typeof def.badge === 'function' ? def.badge(props) : def.badge,
      crumbs: customCrumbs,
      render: (body, api) => def.render(body, api.props, api),
      onDestroy: def.onDestroy,
    };
  }

  return {
    host,
    levels,
    /** 打开一条链的第 0 层（可传 initialLevel 从中间进入） */
    open(rootProps, { initialLevel = 0, trigger = null } = {}) {
      host.close();
      const def = levels[initialLevel];
      if (!def) return null;
      // 深层进入（如通知直达失败单元）时补齐祖先路径，使面包屑始终完整。
      const ancestors = levels.slice(0, initialLevel).map((lv, i) => ({
        id: `lw-l${i}`,
        title: typeof lv.title === 'function' ? lv.title(rootProps.ancestors?.[i] || rootProps) : lv.title,
      }));
      if (rootProps.crumbs) ancestors.forEach((a, i) => { if (rootProps.crumbs[i]) a.title = rootProps.crumbs[i]; });
      const frame = host.open(levelSpec(def.kind, rootProps, ancestors), { props: rootProps, trigger });
      if (frame && typeof onOpen === 'function') onOpen(frame, rootProps);
      return frame;
    },
    /** 在当前顶层之下打开下一层（kind 可向前跳级，禁止回跳） */
    drill(kind, props, trigger = null) {
      const def = byKind.get(kind);
      const current = host.frames[host.frames.length - 1];
      if (!def || !current) return null;
      const curIdx = byKind.get(current.kind)?.index ?? -1;
      if (def.index < curIdx) return null; // 禁止回跳；返回用 back / closeTo
      if (def.index === curIdx) {
        const replaced = host.replaceCurrent(current, levelSpec(def.kind, props, current.crumbs.slice(0, -1)),
          trigger && trigger.isConnected ? trigger : current.trigger);
        if (replaced && typeof onOpen === 'function') onOpen(replaced, props);
        return replaced;
      }
      // 补齐当前顶层与 goals 层之间的可能跳级（保证「一层套一层」的物理嵌套）
      let parent = current;
      for (let i = byKind.get(current.kind).index + 1; i < def.index; i += 1) {
        const mid = levels[i];
        const midProps = props.ancestors?.[i] || props;
        const midFrame = host.open(levelSpec(mid.kind, midProps, parent.crumbs), {
          parent: parent.id,
          props: midProps,
          trigger: trigger && trigger.isConnected ? trigger : parent.trigger,
        });
        if (!midFrame) return null;
        parent = midFrame;
      }
      const frame = host.open(levelSpec(def.kind, props, parent.crumbs), {
        parent: parent.id,
        props,
        trigger: trigger && trigger.isConnected ? trigger : parent.trigger,
      });
      if (frame && typeof onOpen === 'function') onOpen(frame, props);
      return frame;
    },
    back: () => host.back(),
    close: () => host.close(),
    closeTo: (t) => host.closeTo(t),
    refresh: () => host.refresh(),
    stack: () => host.stack(),
    empty: () => host.empty(),
  };
}
