// 设置 — 桌面端偏好 + 本机控制面旋钮（config/limits.json）
import {
  h, icon, clear, pill, relTime, loadingBlock, humanPreset, prefersReducedMotion, createScope,
} from '../dom.js';

const POLL_CHOICES = [2000, 4000, 8000, 15000];

export function mount(ctx, container) {
  const scope = createScope('settings');
  let data = null;
  let error = null;
  let lastHash = '';
  let localSettings = { ...((ctx.state.info && ctx.state.info.settings) || {}) };
  // 高级参数分组默认折叠；按稳定的分组名（不用会随 schema 顺序变化的下标）记录，
  // 轮询重绘 / 配置增删导致分组顺序变化时，用户展开的分组仍能正确保持。
  const openGroups = new Set();
  let activeNav = 'sec-desktop';
  const PLATFORM_CN = { darwin: 'macOS', win32: 'Windows', linux: 'Linux' };

  async function setLocal(key, value, message) {
    const res = await window.mte.app.setSetting(key, value);
    if (res && res.ok) {
      localSettings = { ...localSettings, ...(res.settings || {}) };
      if (ctx.state.info) ctx.state.info.settings = { ...localSettings };
      if (message) ctx.toast(message, 'ok');
      render();
    } else {
      ctx.toast((res && res.error) || '保存失败', 'bad');
    }
  }

  function switchControl(on, onToggle, label = '') {
    const btn = h('button', {
      class: `switch ${on ? 'on' : ''}`.trim(),
      role: 'switch',
      attrs: { 'aria-checked': on ? 'true' : 'false', ...(label ? { 'aria-label': label } : {}) },
    });
    btn.addEventListener('click', () => onToggle(!on));
    return btn;
  }

  function desktopSection() {
    const info = ctx.state.info || {};
    const backend = ctx.state.backend || info.backend || {};
    const roots = info.roots || {};
    const theme = localSettings.theme || 'system';
    const notify = localSettings.notify !== false;
    const pollMs = Number(localSettings.pollMs) || 4000;

    const themeSeg = h('div', { class: 'seg' }, [
      ['system', '跟随系统'],
      ['light', '浅色'],
      ['dark', '深色'],
    ].map(([value, label]) => h('button', {
      class: theme === value ? 'on' : '',
      text: label,
      attrs: { 'aria-pressed': theme === value ? 'true' : 'false' },
      on: { click: () => setLocal('theme', value, `外观：${label}`) },
    })));

    const pollSelect = h('select', { class: 'input', style: { width: '120px' } },
      POLL_CHOICES.map((ms) => h('option', { value: String(ms), selected: ms === pollMs, text: `${ms / 1000} 秒` })),
    );
    pollSelect.addEventListener('change', () => {
      setLocal('pollMs', Number(pollSelect.value), '刷新频率已保存，下一轮刷新生效');
    });

    // 说明收进悬停提示，每行只留「名称 + 控件」。
    const row = (label, help, control) => {
      if (control.classList && control.classList.contains('seg')) {
        control.setAttribute('role', 'group');
        control.setAttribute('aria-label', label);
      } else {
        control.setAttribute('aria-label', label);
      }
      return h('div', { class: 'setting-row', title: help || '' },
        h('div', { class: 'grow' }, h('div', { class: 'setting-label', text: label })),
        h('div', { class: 'setting-ctl' }, control),
      );
    };

    const dirRow = (label, value, onClick) => h('div', { class: 'detail-list-row' },
      h('span', { class: 'k', style: { minWidth: '78px' }, text: label }),
      h('span', { class: 'grow mono small ellipsis', text: value || '—', title: value || '' }),
      onClick ? h('button', { class: 'btn sm ghost', on: { click: onClick } }, icon('folder', 12), '打开') : null,
    );

    return h('div', { class: 'section', style: { marginTop: '0' }, attrs: { id: 'sec-desktop' } },
      h('div', { class: 'card' },
        row('外观', '跟随系统、浅色或深色。', themeSeg),
        row('桌面通知', '窗口在后台时，提醒需要你决定的事。',
          switchControl(notify, (next) => setLocal('notify', next, next ? '已开启通知' : '已关闭通知'))),
        row('自动刷新', '界面多久刷新一次。', pollSelect),
      ),
      h('div', { class: 'card' },
        h('div', { class: 'section-head' }, h('span', { class: 'section-title', text: '本机服务' }), h('span', { class: 'section-line' })),
        h('div', { class: 'detail-list' },
          h('div', { class: 'detail-list-row' }, h('span', { class: 'k', style: { minWidth: '78px' }, text: '状态' }),
            pill(backend.phase === 'ready' ? '已连接' : backend.phase === 'starting' ? '启动中' : '未连接', backend.phase === 'ready' ? 'ok' : backend.phase === 'starting' ? 'warn' : 'bad'),
            h('span', { class: 'small faint', text: backend.port ? `127.0.0.1:${backend.port}` : '' })),
          h('div', { class: 'detail-list-row' }, h('span', { class: 'k', style: { minWidth: '78px' }, text: '仓库' }),
            h('span', { class: 'grow mono small ellipsis', text: backend.repo || '—', title: backend.repo || '' }),
            h('button', { class: 'btn sm ghost', on: { click: () => window.mte.app.pickRepo() } }, icon('folder', 12), '更换…')),
          h('div', { class: 'detail-list-row' }, h('span', { class: 'k', style: { minWidth: '78px' }, text: 'Python' }),
            h('span', { class: 'grow mono small ellipsis', text: `${backend.python || '—'}${backend.pythonVersion ? ` (${backend.pythonVersion})` : ''}`, title: backend.python || '' })),
        ),
        h('div', { class: 'actions-row' },
          h('button', {
            class: 'btn sm',
            on: {
              click: async () => {
                ctx.toast('正在重启服务…', 'info', 1500);
                await window.mte.app.restartBackend();
              },
            },
          }, icon('refresh', 13), '重启服务'),
          h('button', { class: 'btn sm ghost', on: { click: () => window.mte.app.openLogs() } }, icon('file', 13), '查看日志'),
          h('button', { class: 'btn sm ghost', on: { click: () => window.mte.app.reveal('repo') } }, icon('folder', 13), '打开仓库'),
        ),
      ),
      h('div', { class: 'card' },
        h('div', { class: 'section-head' }, h('span', { class: 'section-title', text: '数据目录' }), h('span', { class: 'section-line' })),
        h('div', { class: 'detail-list' },
          dirRow('任务', roots.topics, () => window.mte.app.reveal('topics')),
          dirRow('交付物', roots.deliverables, () => window.mte.app.reveal('deliverables')),
          dirRow('投递回执', roots.outbox, () => window.mte.app.reveal('outbox')),
          dirRow('运行数据', roots.life, () => window.mte.app.reveal('life')),
        ),
      ),
      h('div', { class: 'card tight' },
        h('div', {
          class: 'small faint',
          text: `桌面端 v${info.version || ''}${info.platform ? ` · ${PLATFORM_CN[info.platform] || info.platform}` : ''}`,
        }),
      ),
    );
  }

  function limitControl(s) {
    const path = s.path;
    if (s.bool) {
      return switchControl(Boolean(s.value), async (next) => {
        try {
          await ctx.actionRaw({ action: 'set_limit', path, value: next });
          ctx.toast(`${s.label}：${next ? '已开启' : '已关闭'}`, 'ok');
          await reload();
        } catch (err) {
          ctx.toast(err.message || '保存失败', 'bad');
          render();
        }
      }, s.label || s.path);
    }
    if (s.list) {
      const input = h('input', {
        class: 'input',
        style: { width: '200px' },
        type: 'text',
        value: Array.isArray(s.value) ? s.value.join(', ') : String(s.value ?? ''),
        title: s.help || '',
        attrs: { 'aria-label': s.label || s.path },
      });
      const apply = h('button', { class: 'btn sm', text: '应用' });
      apply.addEventListener('click', async () => {
        const parts = input.value.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
        if (!parts.length) {
          ctx.toast('至少填一个值', 'bad');
          return;
        }
        const values = parts.map((x) => Number(x));
        if (values.some((v) => !Number.isFinite(v))) {
          ctx.toast('列表里必须都是数字', 'bad');
          return;
        }
        const bad = values.find((v) => (s.list_min !== null && s.list_min !== undefined && v < s.list_min)
          || (s.list_max !== null && s.list_max !== undefined && v > s.list_max));
        if (bad !== undefined) {
          ctx.toast(`值 ${bad} 超出允许范围 ${s.list_min ?? '—'}..${s.list_max ?? '—'}`, 'bad');
          return;
        }
        apply.disabled = true;
        try {
          await ctx.actionRaw({ action: 'set_limit', path, value: values });
          ctx.toast(`${s.label} 已保存`, 'ok');
          await reload();
        } catch (err) {
          ctx.toast(err.message || '保存失败', 'bad');
          apply.disabled = false;
        }
      });
      return h('div', { class: 'row' }, input, apply);
    }
    const input = h('input', {
      class: 'input',
      type: 'number',
      value: s.value ?? '',
      attrs: {
        'aria-label': s.label || s.path,
        ...(s.min !== null && s.min !== undefined ? { min: String(s.min) } : {}),
        ...(s.max !== null && s.max !== undefined ? { max: String(s.max) } : {}),
      },
    });
    const unit = s.unit ? h('span', { class: 'small faint', text: s.unit }) : null;
    const apply = h('button', { class: 'btn sm', text: '应用' });
    const save = async () => {
      const raw = input.value.trim();
      if (raw === '') {
        ctx.toast('请输入数值', 'bad');
        return;
      }
      const value = Number(raw);
      if (!Number.isFinite(value)) {
        ctx.toast('请输入数字', 'bad');
        return;
      }
      if ((s.min !== null && s.min !== undefined && value < s.min) || (s.max !== null && s.max !== undefined && value > s.max)) {
        ctx.toast(`允许范围 ${s.min ?? '—'}..${s.max ?? '—'} ${s.unit || ''}`, 'bad');
        return;
      }
      apply.disabled = true;
      try {
        await ctx.actionRaw({ action: 'set_limit', path, value });
        ctx.toast(`${s.label} 已保存`, 'ok');
        await reload();
      } catch (err) {
        ctx.toast(err.message || '保存失败', 'bad');
        apply.disabled = false;
      }
    };
    apply.addEventListener('click', save);
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') save();
    });
    return h('div', { class: 'row' }, input, unit, apply);
  }

  function sysGroups(d) {
    const schema = Array.isArray(d.schema) ? d.schema : [];
    const groups = new Map();
    for (const s of schema) {
      const key = s.group || '其他';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(s);
    }
    const out = [];
    let idx = 0;
    for (const [group, rows] of groups) {
      const i = idx++;
      const det = h('details', {
        class: 'section sys-group',
        attrs: { id: `sec-sys-${i}`, ...(openGroups.has(group) ? { open: 'open' } : {}) },
      },
        h('summary', { class: 'section-head' },
          h('span', { class: 'section-title', text: group }),
          h('span', { class: 'section-count', text: String(rows.length) }),
          h('span', { class: 'section-line' }),
        ),
        h('div', { class: 'card' }, rows.map((s) => h('div', {
          class: 'setting-row',
          title: [s.path, s.help].filter(Boolean).join(' · '),
        },
          h('div', { class: 'grow' }, h('div', { class: 'setting-label', text: s.label || s.path })),
          h('div', { class: 'setting-ctl' }, limitControl(s)),
        ))),
      );
      // 点击 summary 时浏览器的默认切换发生在 click 派发之后、toggle 事件之前；
      // 若此刻轮询重绘，异步 toggle 可能还没把状态写回 openGroups。这里在 click
      // 阶段就按“点击前的相反状态”同步意图，保证任何后续重建都按用户最新选择展开。
      det.addEventListener('click', (e) => {
        if (!e.target.closest('summary')) return;
        if (det.open) openGroups.delete(group);
        else openGroups.add(group);
      });
      det.addEventListener('toggle', () => {
        if (det.open) openGroups.add(group);
        else openGroups.delete(group);
      });
      out.push(det);
    }
    return out;
  }

  function presetsRow(d) {
    const presets = d.presets && typeof d.presets === 'object' ? Object.entries(d.presets) : [];
    if (!presets.length) return null;
    const row = h('div', { class: 'row wrap' });
    for (const [name, desc] of presets) {
      const active = d.mode === name;
      const label = humanPreset(name);
      row.appendChild(h('button', {
        class: `chip-btn ${active ? 'on' : ''}`,
        title: desc || '',
        text: active ? `${label} · 当前` : label,
        on: {
          click: async () => {
            const yes = await ctx.confirm({
              title: `切换到「${label}」？`,
              body: desc || `应用${label}预设。`,
              confirmLabel: '切换',
            });
            if (!yes) return;
            try {
              await ctx.actionRaw({ action: 'preset', preset: name });
              ctx.toast(`已切换为：${label}`, 'ok');
              await reload();
            } catch (err) {
              ctx.toast(err.message || '切换失败', 'bad');
            }
          },
        },
      }));
    }
    return h('div', { class: 'card tight', style: { marginBottom: '14px' } },
      h('div', { class: 'row wrap', style: { alignItems: 'center' } },
        h('span', { class: 'small faint', text: '预设' }),
        h('span', { class: 'grow' }),
        row,
      ),
      d.audit_error ? h('div', { class: 'small warn', text: `审计读取异常：${d.audit_error}` }) : null,
    );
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

    const groups = data ? Array.from(new Set((data.schema || []).map((s) => s.group || '其他'))) : [];
    const nav = h('nav', { class: 'settings-nav', attrs: { 'aria-label': '设置分组' } });
    const navBtn = (id, label) => h('button', {
      class: activeNav === id ? 'on' : '',
      dataset: { sec: id },
      attrs: activeNav === id ? { 'aria-current': 'location' } : {},
      text: label,
      on: { click: () => activateNav(id) },
    });
    nav.appendChild(navBtn('sec-desktop', '桌面端偏好'));
    if (data) {
      groups.forEach((g, idx) => nav.appendChild(navBtn(`sec-sys-${idx}`, g)));
    }

    function activateNav(id) {
      activeNav = id;
      for (const btn of nav.querySelectorAll('button')) {
        const on = btn.dataset.sec === id;
        btn.classList.toggle('on', on);
        if (on) btn.setAttribute('aria-current', 'location');
        else btn.removeAttribute('aria-current');
      }
      scrollToSec(id);
    }

    function scrollToSec(id) {
      const el = container.querySelector(`#${CSS.escape(id)}`);
      if (!el) return;
      if (el.tagName === 'DETAILS') {
        el.open = true;
        const idx = Number(String(id).replace('sec-sys-', ''));
        const name = Number.isFinite(idx) ? groups[idx] : '';
        if (name) openGroups.add(name);
      }
      el.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' });
    }

    const right = h('div', {});
    right.appendChild(desktopSection());
    if (data) {
      right.appendChild(h('div', { class: 'section' },
        h('div', { class: 'section-head' },
          h('span', { class: 'section-title', text: '高级参数' }),
          h('span', { class: 'section-count', text: String((data.schema || []).length) }),
          h('span', { class: 'section-line' }),
        ),
        presetsRow(data),
      ));
      const nodes = sysGroups(data);
      nodes.forEach((node) => right.appendChild(node));
    } else {
      right.appendChild(loadingBlock('读取高级参数…'));
    }

    container.appendChild(h('div', { class: 'settings-layout' }, nav, right));
    if (scrollHost) scrollHost.scrollTop = prevScroll;
  }

  async function reload() {
    const next = await ctx.api.get('/api/console/settings');
    data = next;
    error = null;
    lastHash = JSON.stringify(next);
    render();
  }

  async function refresh(force = false) {
    try {
      const next = await ctx.api.get('/api/console/settings');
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
