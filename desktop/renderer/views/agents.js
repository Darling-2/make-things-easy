// 执行者 — 本机 CLI agent 注册表、默认路由、角色与沙箱策略
import {
  h, icon, clear, pill, dot, relTime, fmtInt, clip, emptyState, loadingBlock, createScope,
} from '../dom.js';

function statusPill(ok, yes = '可用', no = '不可用') {
  return pill(ok ? yes : no, ok ? 'ok' : 'bad');
}

const ROLE_CN = {
  assembler: '汇总者', checker: '检查者', executor: '执行者',
  explorer: '探索者', manager: '管理者', planner: '规划者',
};
const CAP_CN = {
  code: '代码', write: '写入', read: '读取', search: '检索',
  tools: '工具', bash: '命令', image: '图像', plan: '规划',
};
const BACKEND_CN = { 'agent-cli': '本机命令行', cli: '本机命令行', http: 'HTTP 接口', api: '模型 API' };

export function mount(ctx, container) {
  const scope = createScope('agents');
  let data = null;
  let error = null;
  let lastHash = '';
  let probing = false;

  async function probe() {
    if (probing) return;
    probing = true;
    render();
    try {
      const next = await ctx.api.get('/api/console/agents?probe=1');
      data = next;
      lastHash = JSON.stringify(next);
      ctx.toast('已探测本机 CLI 版本', 'ok');
    } catch (err) {
      ctx.toast(`探测失败：${err.message}`, 'bad');
    } finally {
      probing = false;
      render();
    }
  }

  function overviewCards(d) {
    const cards = h('div', { class: 'grid-cards' });
    const def = d.default_state || {};
    const route = d.route || {};
    const backend = d.backend || {};
    const sandbox = d.sandbox || {};
    const engine = d.engine || {};
    const SANDBOX_MODE = { auto: '自动', required: '强制', off: '关闭' };
    const sandboxSub = sandbox.why || '';
    const sandboxShort = sandbox.enabled ? '' : '当前平台未启用系统级隔离';
    // 说明文字默认收进悬停提示；只有状态异常时才把原因直接摆出来。
    const card = (title, mainNode, sub, { visible = false, extra = null } = {}) => h('div', { class: 'card tight', title: sub || '' },
      h('div', { class: 'kv-label', text: title }),
      mainNode,
      visible && sub ? h('div', { class: 'small warn', style: { marginTop: '6px' }, text: sub }) : null,
      extra || null,
    );
    cards.appendChild(card('默认执行者',
      h('div', { class: 'row wrap' }, h('span', { class: 'agent-name', text: d.default || '未配置' }), statusPill(def.available, def.available ? '可用' : '不可用')),
      def.why || (d.config && d.config.exists ? '已读取 config/agents.json' : '尚未生成 config/agents.json'),
      { visible: !def.available },
    ));
    cards.appendChild(card('当前路由',
      h('div', { class: 'row wrap' }, h('span', { class: 'agent-name', text: route.agent || d.default || '—' }), route.degraded ? pill('已降级', 'warn') : pill('正常', 'ok')),
      Array.isArray(route.tried) && route.tried.length ? `尝试过：${route.tried.join(' → ')}` : '',
      { visible: Boolean(route.degraded) },
    ));
    cards.appendChild(card('执行后端',
      h('div', { class: 'row wrap' }, h('span', { class: 'agent-name', text: BACKEND_CN[backend.backend] || backend.backend || '未知' }), statusPill(backend.ok)),
      backend.why || backend.hint || '',
      { visible: !backend.ok },
    ));
    cards.appendChild(card('沙箱',
      h('div', { class: 'row wrap' }, h('span', { class: 'agent-name', text: SANDBOX_MODE[sandbox.mode] || sandbox.mode || '未知' }), pill(sandbox.enabled ? '已隔离' : '无隔离', sandbox.enabled ? 'ok' : 'warn')),
      sandboxShort || sandboxSub,
      {
        visible: !sandbox.enabled,
        extra: engine.bin_exists && engine.bin && engine.engine
          ? h('div', { class: 'cmd-line', text: `引擎 ${engine.engine} · ${engine.bin}` }) : null,
      },
    ));
    return cards;
  }

  function onboardingCard(d) {
    const ob = d.onboarding;
    if (!ob) return null;
    const card = h('div', { class: `card ${ob.ready ? '' : 'attention'}`.trim() });
    card.appendChild(h('div', { class: 'row wrap' },
      h('span', { class: 'section-title', text: '就绪检查' }),
      pill(ob.ready ? '可以开始' : '尚未就绪', ob.ready ? 'ok' : 'warn'),
      h('span', { class: 'small muted', text: ob.verdict || '' }),
    ));
    const checks = Array.isArray(ob.checks) ? ob.checks : [];
    if (checks.length) {
      const list = h('div', { class: 'detail-list' });
      for (const c of checks) {
        const tone = c.status === 'ok' ? 'ok' : c.status === 'warn' ? 'warn' : 'bad';
        list.appendChild(h('div', { class: 'detail-list-row' },
          h('span', { class: `k ${tone}`, text: c.status === 'ok' ? '✓' : '!' }),
          h('span', { class: 'grow', text: `${c.label || c.id} — ${c.detail || ''}` }),
        ));
      }
      card.appendChild(list);
    }
    return card;
  }

  function agentCard(a, d) {
    const isDefault = a.name === d.default;
    const protoNote = Array.isArray(a.protocols) && a.protocols.length
      ? `协议：${a.protocols.join(' · ')}${a.resume ? ' · 支持续跑' : ''}` : '';
    const card = h('div', { class: `agent-card ${isDefault ? 'default' : ''}`.trim(), title: protoNote });
    card.appendChild(h('div', { class: 'row wrap' },
      h('span', { class: `dot ${a.available ? 'ok' : 'bad'}` }),
      h('span', { class: 'agent-name', text: a.name }),
      isDefault ? pill('默认', 'accent') : null,
      a.family ? pill(`家族 ${a.family}`, 'muted') : null,
      a.configured ? null : pill('内置', 'muted'),
    ));
    if (!a.available && a.why) {
      card.appendChild(h('div', { class: 'small warn', style: { marginTop: '7px' }, text: a.why }));
    }
    if (Array.isArray(a.capabilities) && a.capabilities.length) {
      card.appendChild(h('div', { class: 'cap-list' }, a.capabilities.map((c) => h('span', { class: 'cap', title: c, text: CAP_CN[c] || c }))));
    }
    const cmd = a.command || a.endpoint || '';
    if (cmd) {
      card.appendChild(h('div', { class: 'cmd-line', text: cmd }));
    }
    if (a.argv_template && a.argv_template.length) {
      const templateText = JSON.stringify(a.argv_template);
      card.appendChild(h('div', { class: 'row', style: { marginTop: '8px' } },
        h('button', { class: 'btn sm ghost', on: { click: () => ctx.copy(templateText, '已复制启动参数') } }, icon('copy', 12), '复制启动参数'),
      ));
    }
    return card;
  }

  function rolesCard(d) {
    const roles = Array.isArray(d.roles) ? d.roles : [];
    const rolebook = Array.isArray(d.rolebook) ? d.rolebook : [];
    const card = h('div', { class: 'card' });
    card.appendChild(h('div', { class: 'section-head' },
      h('span', { class: 'section-title', text: '角色路由' }),
      h('span', { class: 'section-count', text: String(roles.length) }),
      h('span', { class: 'section-line' }),
    ));
    if (!roles.length) {
      card.appendChild(h('div', { class: 'small faint', text: '全部使用默认执行者。' }));
    } else {
      const list = h('div', { class: 'detail-list' });
      for (const r of roles) {
        list.appendChild(h('div', { class: 'detail-list-row', title: r.why || '' },
          h('span', { class: 'k', text: ROLE_CN[r.role] || r.role }),
          h('span', { class: 'grow', text: `${r.driver || '—'}${r.type ? ` · ${BACKEND_CN[r.type] || r.type}` : ''}` }),
          pill(r.available ? '可用' : '不可用', r.available ? 'ok' : 'bad'),
        ));
      }
      card.appendChild(list);
    }
    if (rolebook.length) {
      card.appendChild(h('div', { class: 'kv-label', style: { marginTop: '16px' }, text: '可派活角色' }));
      const list = h('div', { class: 'detail-list' });
      for (const r of rolebook) {
        list.appendChild(h('div', { class: 'detail-list-row', title: r.desc || '' },
          h('span', { class: 'k', text: ROLE_CN[r.role] || r.role }),
          h('span', { class: 'grow', text: r.effective_agent || '默认执行者' }),
          r.runnable ? pill('可派', 'ok') : pill('不可派', 'muted'),
        ));
      }
      card.appendChild(list);
    }
    return card;
  }

  function catalogCard(d) {
    const kinds = Array.isArray(d.kinds) ? d.kinds : [];
    const mcp = Array.isArray(d.mcp_servers) ? d.mcp_servers : [];
    const known = Array.isArray(d.known_manifests) ? d.known_manifests : [];
    const card = h('div', { class: 'card' });
    card.appendChild(h('div', { class: 'section-head' },
      h('span', { class: 'section-title', text: '后端与扩展' }),
      h('span', { class: 'section-line' }),
    ));
    if (kinds.length) {
      const list = h('div', { class: 'detail-list' });
      for (const k of kinds) {
        list.appendChild(h('div', { class: 'detail-list-row' },
          h('span', { class: 'k', text: BACKEND_CN[k.kind] || k.kind }),
          h('span', { class: 'grow' }, h('b', { text: k.label || k.kind }), h('span', { class: 'faint', text: ` — ${k.desc || ''}` })),
        ));
      }
      card.appendChild(list);
    } else {
      card.appendChild(h('div', { class: 'small faint', text: '暂无。' }));
    }
    if (mcp.length) {
      card.appendChild(h('div', { class: 'kv-label', style: { marginTop: '14px' }, text: 'MCP 声明' }));
      card.appendChild(h('div', { class: 'small muted', text: mcp.map((m) => (typeof m === 'string' ? m : m.name || JSON.stringify(m))).join(' · ') }));
    } else {
      card.appendChild(h('div', { class: 'small faint', style: { marginTop: '14px' }, text: '没有声明 MCP 服务。' }));
    }
    if (known.length) {
      card.appendChild(h('div', { class: 'cmd-line', style: { marginTop: '12px' }, text: `内置模板：${known.join(' · ')}` }));
    }
    return card;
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
      container.appendChild(loadingBlock('读取执行者…'));
      return;
    }
    const d = data;
    const summary = d.summary || {};
    container.appendChild(h('div', { class: 'row wrap small faint', style: { marginBottom: '14px' } },
      pill(`可用 ${summary.available ?? '—'} / ${summary.total ?? '—'}`, (summary.available || 0) > 0 ? 'ok' : 'warn'),
      d.at ? h('span', { text: `读取于 ${relTime(d.at)}` }) : null,
      h('span', { class: 'grow' }),
      h('button', { class: 'btn sm', disabled: probing, on: { click: probe } }, icon('refresh', 13), probing ? '探测中…' : '探测本机版本'),
    ));

    container.appendChild(overviewCards(d));
    const ob = onboardingCard(d);
    if (ob) container.appendChild(h('div', { class: 'section' }, ob));

    const agents = Array.isArray(d.agents) ? [...d.agents] : [];
    agents.sort((a, b) => Number(Boolean(b.available)) - Number(Boolean(a.available)) || String(a.name).localeCompare(String(b.name)));
    container.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '本机 agent' }),
        h('span', { class: 'section-count', text: String(agents.length) }),
        h('span', { class: 'section-line' }),
      ),
      agents.length
        ? h('div', { class: 'grid-cards' }, agents.map((a) => agentCard(a, d)))
        : emptyState('没有识别到 agent', '检查本机 CLI 是否在 PATH，或在 config/agents.json 注册。'),
    ));

    container.appendChild(h('div', { class: 'section' }, rolesCard(d)));
    container.appendChild(h('div', { class: 'section' }, catalogCard(d)));
    if (scrollHost) scrollHost.scrollTop = prevScroll;
  }

  async function refresh(force = false) {
    try {
      const next = await ctx.api.get('/api/console/agents');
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
