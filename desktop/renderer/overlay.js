// overlay.js — Toast / 确认框 / 输入框 / 模态容器
// 模态规范：单一活动弹窗、背景 inert、焦点陷阱、Esc 关闭一次并归还焦点、
// 自动用 .modal-title 绑定 aria-labelledby（WAI-ARIA APG Dialog 模式）。
import { h, icon, clear } from './dom.js';

let toastRoot = null;
let modalRoot = null;
let activeModal = null;
let dialogSeq = 0;

const FOCUSABLE = [
  'a[href]',
  'button:not([disabled])',
  'textarea:not([disabled])',
  'input:not([disabled])',
  'select:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',');

export function setOverlayRoots({ toasts, modal }) {
  toastRoot = toasts;
  modalRoot = modal;
}

export function isModalOpen() {
  return Boolean(activeModal);
}

function isVisible(el) {
  if (el.hidden || el.getAttribute('aria-hidden') === 'true') return false;
  return typeof el.getClientRects === 'function' ? el.getClientRects().length > 0 : true;
}

function focusables(root) {
  return [...root.querySelectorAll(FOCUSABLE)].filter(isVisible);
}

function syncBackgroundInert() {
  const app = document.getElementById('app');
  if (app) app.inert = Boolean(activeModal);
}

// 同时保留的 toast 上限：异常风暴（如后端反复失败）时不让节点与定时器无限堆积。
const MAX_TOASTS = 4;

export function toast(message, kind = 'info', ms = 3600) {
  if (!toastRoot) return;
  while (toastRoot.children.length >= MAX_TOASTS) {
    const oldest = toastRoot.firstElementChild;
    if (!oldest) break;
    if (oldest._dismissTimer) clearTimeout(oldest._dismissTimer);
    if (oldest._removeTimer) clearTimeout(oldest._removeTimer);
    oldest.remove();
  }
  const node = h('div', { class: `toast ${kind}`, role: 'status', attrs: { 'aria-atomic': 'true' } },
    h('span', { class: 'toast-text', text: String(message) }));
  toastRoot.appendChild(node);
  requestAnimationFrame(() => node.classList.add('in'));
  node._dismissTimer = setTimeout(() => {
    node.classList.remove('in');
    node._removeTimer = setTimeout(() => node.remove(), 220);
  }, ms);
}

export function openModal(node, { onClose } = {}) {
  // 同一时刻只允许一个模态：新弹窗打开前先按「替换」关闭旧弹窗，避免遗留监听器。
  if (activeModal) activeModal.close('replace', { restoreFocus: false });

  const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  if (!node.hasAttribute('role')) node.setAttribute('role', 'dialog');
  if (!node.hasAttribute('aria-modal')) node.setAttribute('aria-modal', 'true');
  if (!node.hasAttribute('aria-label') && !node.hasAttribute('aria-labelledby')) {
    const title = node.querySelector('.modal-title');
    if (title) {
      if (!title.id) title.id = `modal-title-${++dialogSeq}`;
      node.setAttribute('aria-labelledby', title.id);
    }
  }
  if (!node.hasAttribute('tabindex')) node.setAttribute('tabindex', '-1');

  const scrim = h('div', { class: 'modal-scrim' }, node);
  let closed = false;

  function close(reason = 'dismiss', { restoreFocus = true } = {}) {
    if (closed) return;
    closed = true;
    document.removeEventListener('keydown', onKey, true);
    if (activeModal && activeModal.scrim === scrim) activeModal = null;
    scrim.remove();
    syncBackgroundInert();
    if (onClose) onClose(reason);
    if (restoreFocus && previousFocus && previousFocus.isConnected) {
      try {
        previousFocus.focus({ preventScroll: true });
      } catch {
        // 旧触发元素已卸载时忽略
      }
    } else if (restoreFocus) {
      // 触发元素已随视图切换卸载：把焦点交还主视图容器，键盘用户不落空。
      const view = document.getElementById('view');
      if (view) {
        try {
          view.focus({ preventScroll: true });
        } catch {
          // 容器不可聚焦时忽略
        }
      }
    }
  }

  function onKey(e) {
    if (closed) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopImmediatePropagation();
      close('cancel');
      return;
    }
    if (e.key !== 'Tab') return;
    const items = focusables(node);
    if (!items.length) {
      e.preventDefault();
      node.focus();
      return;
    }
    const first = items[0];
    const last = items[items.length - 1];
    const current = document.activeElement;
    if (e.shiftKey) {
      if (!node.contains(current) || current === first) {
        e.preventDefault();
        last.focus();
      }
    } else if (!node.contains(current) || current === last) {
      e.preventDefault();
      first.focus();
    }
  }

  const state = {
    scrim,
    dialog: node,
    close,
    visibleFocusables: () => focusables(node),
  };
  activeModal = state;
  scrim.addEventListener('mousedown', (e) => {
    if (e.target === scrim) close('cancel');
  });
  modalRoot.appendChild(scrim);
  syncBackgroundInert();
  requestAnimationFrame(() => scrim.classList.add('in'));
  document.addEventListener('keydown', onKey, true);

  // 初始焦点：autofocus → 第一个可聚焦控件 → 弹窗自身。
  requestAnimationFrame(() => {
    if (closed) return;
    const preferred = node.querySelector('[autofocus]');
    const target = (preferred && isVisible(preferred) && preferred) || focusables(node)[0] || node;
    try {
      target.focus({ preventScroll: true });
    } catch {
      // 忽略个别不可聚焦节点
    }
  });

  return { close, scrim, dialog: node };
}

export function confirmDialog({ title, body = '', confirmLabel = '确认', cancelLabel = '取消', danger = false }) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
      handle.close(value ? 'confirm' : 'cancel');
    };
    const confirmBtn = h('button', {
      class: `btn ${danger ? 'danger' : 'primary'}`,
      type: 'button',
      text: confirmLabel,
      on: { click: () => finish(true) },
    });
    const cancelBtn = h('button', {
      class: 'btn', type: 'button', text: cancelLabel,
      on: { click: () => finish(false) },
    });
    const dialog = h('div', { class: 'modal-card', role: 'dialog', attrs: { 'aria-modal': 'true' } },
      h('div', { class: 'modal-head' }, h('div', { class: 'modal-title', text: title })),
      body ? h('div', { class: 'modal-body', text: body }) : null,
      h('div', { class: 'modal-foot' }, cancelBtn, confirmBtn),
    );
    const handle = openModal(dialog, { onClose: () => finish(false) });
    setTimeout(() => confirmBtn.focus(), 40);
    dialog.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) finish(true);
    });
  });
}

export function promptDialog({
  title,
  label = '',
  hint = '',
  placeholder = '',
  value = '',
  multiline = true,
  confirmLabel = '提交',
  required = true,
}) {
  return new Promise((resolve) => {
    let settled = false;
    const input = multiline
      ? h('textarea', { class: 'input-area', placeholder, value: value || '', rows: 5 })
      : h('input', { class: 'input', type: 'text', placeholder, value: value || '' });
    const error = h('div', { class: 'field-error', role: 'alert', attrs: { 'aria-live': 'assertive' }, text: '' });
    const finish = (result) => {
      if (settled) return;
      settled = true;
      resolve(result);
      handle.close(result ? 'confirm' : 'cancel');
    };
    const submit = () => {
      const text = input.value.trim();
      if (required && !text) {
        error.textContent = '内容不能为空';
        input.setAttribute('aria-invalid', 'true');
        input.focus();
        return;
      }
      input.removeAttribute('aria-invalid');
      finish(text);
    };
    const submitBtn = h('button', { class: 'btn primary', type: 'button', text: confirmLabel, on: { click: submit } });
    const cancelBtn = h('button', { class: 'btn', type: 'button', text: '取消', on: { click: () => finish(null) } });
    const field = h('label', { class: 'field' },
      label ? h('span', { class: 'field-label', text: label }) : null,
      input,
      hint ? h('span', { class: 'field-hint', text: hint }) : null,
      error,
    );
    const dialog = h('div', { class: 'modal-card wide', role: 'dialog', attrs: { 'aria-modal': 'true' } },
      h('div', { class: 'modal-head' }, h('div', { class: 'modal-title', text: title })),
      h('div', { class: 'modal-body' }, field),
      h('div', { class: 'modal-foot' }, cancelBtn, submitBtn),
    );
    const handle = openModal(dialog, { onClose: () => finish(null) });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey || (!multiline && !e.shiftKey))) {
        e.preventDefault();
        submit();
      }
    });
    setTimeout(() => input.focus(), 40);
  });
}

export function closeAllModals(reason = 'close') {
  if (activeModal) {
    activeModal.close(reason);
    return;
  }
  if (modalRoot) clear(modalRoot);
  syncBackgroundInert();
}

export function modalIcon(name) {
  return icon(name, 18);
}
