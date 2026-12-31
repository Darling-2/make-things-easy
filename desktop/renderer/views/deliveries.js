// 交付物 — 全部已收口交付包、文件清单与内联预览
import {
  h, icon, clear, pill, relTime, fmtBytes, fmtInt, clip, emptyState, loadingBlock, md, fileLabel, displayPath,
  tabAttrs, setupTablist, createScope,
} from '../dom.js';
import { LayeredWindowHost, createChain } from '../components/layered-window.js';
import { metricStrip, gateRail, digestBanner } from '../components/visual-blocks.js';

const COMPLETE_CN = { complete: '完整', incomplete: '不完整', partial: '部分完整', unknown: '未知' };

function gatesCompact(gates) {
  if (!Array.isArray(gates) || !gates.length) return null;
  return h('span', { class: 'checks' }, gates.map((g) => h('span', {
    class: `check-chip ${g.passed ? 'pass' : 'fail'}`,
    title: `${g.gate} · ${g.passed ? '通过' : '未过'}`,
    text: g.gate,
  })));
}

function gatesFull(gates) {
  if (!Array.isArray(gates) || !gates.length) return null;
  return h('div', { class: 'gates' }, gates.map((g) => h('span', {
    class: `check-chip ${g.passed ? 'pass' : 'fail'}`,
    title: g.failures ? `失败 ${g.failures}` : '',
    text: `${g.gate} ${g.passed ? '✓' : '✗'}`,
  })));
}

export function mount(ctx, container) {
  const scope = createScope('deliveries');
  let items = null;
  let listError = null;
  let selected = '';
  let detail = null;
  let detailError = null;
  let detailLoading = false;
  let detailInFlight = false;
  let selectedFile = null;
  let fileData = null;
  let fileError = '';
  let fileLoading = false;
  let fileToken = 0;
  let listHash = '';
  let detailHash = '';
  let inlinePreview = null;
  let mode = 'deliveries'; // deliveries | outbox
  let outbox = null;
  let outboxError = null;

  // 与「任务 → 单元 → 会话」共用同一套层级小窗口引擎，仅声明本场景的三层内容。
  const hostWrap = h('div', { class: 'lw-host' });
  const lwHost = new LayeredWindowHost(hostWrap, {
    rootLabel: '交付层级窗口',
    notify: (msg) => ctx.toast(msg, 'warn'),
    onChange: (stack) => ctx.setCrumbs(stack.map((f) => ({
      label: f.title,
      run: () => chain && chain.closeTo(f.id),
    }))),
  });
  let chain = null;

  function numOrDash(v) {
    return v === null || v === undefined ? '—' : fmtInt(v);
  }

  function outboxView() {
    if (outboxError && !outbox) return ctx.errorBlock(outboxError, () => refresh(true));
    if (!outbox) return loadingBlock('读取投递回执…');
    const counts = outbox.counts || {};
    const stat = (label, value, tone, hint) => h('div', { class: 'stat-card', title: hint || '' },
      h('div', { class: `stat-num ${tone || ''}`.trim(), text: numOrDash(value) }),
      h('div', { class: 'stat-label', text: label }),
    );
    const host = h('div', {});
    host.appendChild(h('div', { class: 'pipe-stats', style: { marginBottom: '12px' } },
      stat('待投递', counts.pending, 'warn', '排队中 + 投递中'),
      stat('已送达', counts.sent, 'ok', '已送达 + 已确认'),
      stat('结果失败', counts.failed, 'bad', '任务结果失败，可能仍在重试'),
      stat('死信', counts.dead, 'bad', '重试耗尽，等待人工处理'),
      stat('总计', counts.total, '', ''),
    ));
    host.appendChild(h('div', { class: 'card tight' },
      h('div', { class: 'row wrap small muted' },
        icon('inbox', 14),
        h('span', { class: 'mono grow ellipsis', title: outbox.root || '', text: outbox.root || '~/delivery-outbox' }),
        pill(outbox.root_exists ? '目录存在' : '尚未投递', 'muted'),
        h('span', { class: 'faint nowrap', text: `读取于 ${relTime(outbox.at || '')}` }),
      ),
      outbox.unreadable ? h('div', { class: 'small warn', style: { marginTop: '6px' }, text: `部分统计不可读：${outbox.unreadable}` }) : null,
      Array.isArray(outbox.corrupt_rows) && outbox.corrupt_rows.length
        ? h('div', { class: 'small warn', style: { marginTop: '6px' }, text: `坏行 ${outbox.corrupt_rows.length} 条：${outbox.corrupt_rows.slice(0, 3).join(', ')}` }) : null,
    ));

    const rows = Array.isArray(outbox.recent) ? outbox.recent : [];
    host.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '最近投递' }),
        h('span', { class: 'section-count', text: String(rows.length) }),
        h('span', { class: 'section-line' }),
      ),
      rows.length
        ? h('div', { class: 'list-pane' }, rows.map((r) => h('div', { class: 'card tight' },
          h('div', { class: 'row wrap' },
            pill(({ queued: '排队中', sending: '投递中', delivered: '已送达', acked: '已送达', dead: '死信', failed: '失败' })[r.state] || r.state || '?', r.state === 'dead' ? 'bad' : r.state === 'queued' || r.state === 'sending' ? 'warn' : r.state === 'acked' || r.state === 'delivered' ? 'ok' : 'muted'),
            r.outcome ? pill(({ succeeded: '成功', partial: '部分成功', failed: '失败' })[r.outcome] || r.outcome, r.outcome === 'succeeded' ? 'ok' : r.outcome === 'partial' ? 'warn' : 'bad') : null,
            h('span', { class: 'mono', style: { fontWeight: '600' }, text: r.topic || r.id || '—' }),
            r.attempts !== undefined && r.attempts !== null
              ? h('span', { class: 'small faint', text: `重试 ${r.attempts}/${r.max_attempts ?? '—'}` }) : null,
            r.duplicate_risk ? pill('重复风险', 'warn') : null,
            h('span', { class: 'small faint', style: { marginLeft: 'auto' }, text: r.created_at || '' }),
          ),
          r.reply_to ? h('div', { class: 'small faint mono', style: { marginTop: '5px' }, text: `reply_to: ${r.reply_to}` }) : null,
          r.goal ? h('div', { class: 'small muted clamp-2', style: { marginTop: '5px' }, text: r.goal }) : null,
          r.summary ? h('div', { class: 'small muted clamp-2', style: { marginTop: '4px' }, text: r.summary }) : null,
          r.last_error ? h('div', { class: 'small warn', style: { marginTop: '5px' }, text: `最近错误：${r.last_error}${r.error_category ? `（${r.error_category}）` : ''}` }) : null,
        )))
        : emptyState('还没有投递记录', outbox.root_exists ? '' : '只有外部来源的任务才会产生回执。'),
    ));
    return host;
  }

  function ensureDetail(topic, force = false) {
    if (!topic) return;
    if (detail && detail.topic === topic && !force) return;
    detailLoading = true;
    detailError = null;
    detail = null;
    detailHash = '';
    ctx.api.get(`/api/console/delivery?name=${encodeURIComponent(topic)}`).then((data) => {
      if (!scope.alive || selected !== topic) return;
      detail = data;
      detailHash = JSON.stringify(data);
    }).catch((err) => {
      if (!scope.alive || selected !== topic) return;
      detailError = err;
    }).finally(() => {
      if (!scope.alive || selected !== topic) return;
      detailLoading = false;
      render();
    });
  }

  async function selectFile(path, bytes) {
    if (!selected || !detail) return;
    selectedFile = { path, bytes };
    inlinePreview = null;
    fileData = null;
    fileError = '';
    fileLoading = true;
    const token = ++fileToken;
    render();
    try {
      const res = await window.mte.app.readFile('deliverable-file', selected, path);
      if (!scope.alive || token !== fileToken) return;
      if (!res || !res.ok) fileError = (res && res.error) || '读取失败';
      else fileData = res;
    } catch (err) {
      if (scope.alive && token === fileToken) fileError = err.message || '读取失败';
    } finally {
      if (scope.alive && token === fileToken) {
        fileLoading = false;
        render();
      }
    }
  }

  function showInline(label, text) {
    selectedFile = { path: label, bytes: text.length };
    inlinePreview = { label, text };
    fileData = null;
    fileError = '';
    fileLoading = false;
    render();
  }

  function row(item) {
    const on = item.topic === selected;
    const comp = item.completeness || {};
    const gates = (item.verify && item.verify.gates) || [];
    const passed = gates.filter((g) => g.passed).length;
    const btn = h('button', {
      class: `delivery-row ${on ? 'on' : ''}`,
      on: {
        click: () => {
          if (selected === item.topic && detail) return;
          selected = item.topic;
          detail = null;
          selectedFile = null;
          fileData = null;
          inlinePreview = null;
          fileError = '';
          ensureDetail(item.topic);
          render();
        },
      },
    },
      h('div', { class: 'row' },
        h('span', { class: 'delivery-name grow', text: item.topic }),
        gatesCompact(gates),
      ),
      h('div', { class: 'delivery-sub' },
        comp.complete ? pill('交付完整', 'ok') : pill(COMPLETE_CN[comp.status] || comp.status || '未知', 'warn'),
        h('span', { text: `${item.count || 0} 文件 · ${fmtBytes(item.bytes || 0)}` }),
        h('span', { style: { marginLeft: 'auto' }, text: item.closed_at ? relTime(item.closed_at) : '' }),
      ),
    );
    if (gates.length) btn.title = `门禁 ${passed}/${gates.length} 通过`;
    return btn;
  }

  function previewBlock() {
    if (!selectedFile) {
      return h('div', { class: 'card' }, emptyState('选择一个文件预览', '文本和图片可在这里直接查看。'));
    }
    const head = h('div', { class: 'file-preview-head' },
      icon('file', 13),
      h('span', { class: 'grow ellipsis', title: selectedFile.path, text: `交付包 / ${displayPath(selectedFile.path)}` }),
      h('button', { class: 'btn sm ghost', title: '复制路径', attrs: { 'aria-label': '复制文件路径' }, on: { click: () => ctx.copy(selectedFile.path, '已复制路径') } }, icon('copy', 12)),
      h('button', {
        class: 'btn sm ghost',
        title: '在 Finder 中显示',
        on: { click: () => window.mte.app.reveal('deliverable-file', selected, selectedFile.path) },
      }, icon('folder', 12), '显示'),
    );
    const body = h('div', { class: 'file-preview-body' });
    if (inlinePreview) {
      if (/\.(md|markdown)$/i.test(inlinePreview.label)) body.appendChild(md(inlinePreview.text));
      else body.appendChild(h('pre', { text: inlinePreview.text }));
    } else if (fileLoading) body.appendChild(loadingBlock('读取文件…'));
    else if (fileError) body.appendChild(h('div', { class: 'small bad', text: fileError }));
    else if (!fileData) body.appendChild(h('div', { class: 'small faint', text: '尚未读取' }));
    else if (fileData.kind === 'image') body.appendChild(h('img', { attrs: { src: fileData.dataUrl, alt: fileData.name || '' } }));
    else {
      const text = fileData.text || '';
      const isMd = /\.(md|markdown)$/i.test(selectedFile.path) || selectedFile.path === 'README.md' || selectedFile.path === 'REPORT.md';
      const digest = text.length > 500
        ? digestBanner(text, { label: isMd ? '文档摘要' : '文本摘要', renderFull: isMd ? (t) => md(t) : null })
        : null;
      if (digest) body.appendChild(digest);
      else if (isMd) body.appendChild(md(text));
      else body.appendChild(h('pre', { text: text.length > 60000 ? `${text.slice(0, 60000)}\n…（已截断）` : text }));
      if (fileData.truncated) body.appendChild(h('div', { class: 'small faint', style: { marginTop: '8px' }, text: '内容过长，已截断显示。' }));
    }
    return h('div', { class: 'file-preview' }, head, body);
  }

  function detailPane() {
    if (detailLoading) return h('div', { class: 'card' }, loadingBlock('读取交付包…'));
    if (detailError) return ctx.errorBlock(detailError, () => ensureDetail(selected, true));
    if (!detail) return h('div', { class: 'card' }, emptyState('选择一个交付包', ''));
    const comp = detail.completeness || {};
    const gates = (detail.verify && detail.verify.gates) || [];
    const card = h('div', { class: 'card' });
    card.appendChild(h('div', { class: 'row wrap' },
      h('span', { class: 'mono', style: { fontWeight: '600', fontSize: '14px' }, text: detail.topic }),
      pill(detail.ready ? '交付包就绪' : '尚未收口', detail.ready ? 'ok' : 'muted'),
      comp.complete ? pill('交付完整', 'ok') : (comp.status ? pill(COMPLETE_CN[comp.status] || comp.status, 'warn') : null),
      h('span', { class: 'small faint', text: `${detail.count || 0} 文件 · ${fmtBytes(detail.bytes || 0)}` }),
      h('span', { class: 'small faint', style: { marginLeft: 'auto' },
        text: detail.generated_at ? `收口于 ${detail.generated_at}` : '' }),
    ));
    if (!detail.ready && detail.why) {
      card.appendChild(h('div', { class: 'small warn', style: { marginTop: '8px' }, text: detail.why }));
    }
    if (gates.length) {
      card.appendChild(h('div', { style: { marginTop: '10px' } }, gatesFull(gates)));
    }
    if (detail.closed_reason) {
      card.appendChild(h('div', { class: 'small muted', style: { marginTop: '8px' }, text: `关闭原因：${detail.closed_reason}` }));
    }
    if (Array.isArray(detail.missing) && detail.missing.length) {
      card.appendChild(h('div', { class: 'small warn', style: { marginTop: '8px' }, text: `缺失项：${detail.missing.join('、')}` }));
    }
    card.appendChild(h('div', { class: 'actions-row' },
      h('button', {
        class: 'btn sm primary',
        on: { click: () => ctx.openTopic(detail.topic) },
      }, icon('topics', 13), '查看任务'),
      detail.readme ? h('button', { class: 'btn sm ghost', on: { click: () => showInline('README.md', detail.readme) } }, 'README') : null,
      detail.report ? h('button', { class: 'btn sm ghost', on: { click: () => showInline('REPORT.md', detail.report) } }, 'REPORT') : null,
    ));

    const files = Array.isArray(detail.files) ? detail.files : [];
    const list = h('div', { class: 'file-list' });
    if (!files.length) {
      list.appendChild(h('div', { class: 'empty small', text: '没有文件。' }));
    } else {
      for (const f of files) {
        const on = selectedFile && selectedFile.path === f.path && !inlinePreview;
        const label = fileLabel(f.path);
        list.appendChild(h('button', {
          class: `file-row ${on ? 'on' : ''}`,
          title: f.path,
          on: { click: () => selectFile(f.path, f.bytes) },
        },
          icon('file', 12),
          h('span', { class: 'grow', style: { minWidth: '0', display: 'flex', gap: '6px', alignItems: 'baseline' } },
            h('span', { class: 'nowrap', text: label.base }),
            label.dir ? h('span', { class: 'faint ellipsis', style: { fontSize: '10px' }, text: label.dir }) : null,
          ),
          h('span', { class: 'bytes', text: f.bytes !== null && f.bytes !== undefined ? fmtBytes(f.bytes) : '' }),
        ));
      }
    }

    return h('div', {},
      card,
      h('div', { class: 'section' },
        h('div', { class: 'section-head' },
          h('span', { class: 'section-title', text: '交付包文件' }),
          h('span', { class: 'section-count', text: String(files.length) }),
          h('span', { class: 'section-line' }),
        ),
        h('div', { class: 'file-layout' }, h('div', {}, list), previewBlock()),
      ),
    );
  }

  async function loadChainFile({ topic, path, bytes, inline, text }) {
    const token = ++fileToken;
    inlinePreview = inline ? { label: path, text } : null;
    selectedFile = { path, bytes: inline ? String(text || '').length : bytes };
    fileData = null;
    fileError = '';
    fileLoading = !inline;
    lwHost.refresh();
    if (inline) return;
    // 文件读取按所属交付包定位（安全白名单按 name=<topic> 解析），不能用列表当前选中项。
    if (!topic) {
      fileError = '缺少所属交付包，无法读取文件';
      fileLoading = false;
      lwHost.refresh();
      return;
    }
    try {
      const res = await window.mte.app.readFile('deliverable-file', topic, path);
      if (!scope.alive || token !== fileToken) return;
      if (!res || !res.ok) fileError = (res && res.error) || '读取失败';
      else fileData = res;
    } catch (err) {
      if (scope.alive && token === fileToken) fileError = err.message || '读取失败';
    } finally {
      if (scope.alive && token === fileToken) {
        fileLoading = false;
        lwHost.refresh();
      }
    }
  }

  // 第二条层级链：交付包 → 文件清单 → 文件内容（复用同一引擎与相同交互语义）。
  chain = createChain(lwHost, {
    levels: [
      {
        kind: 'delivery-list',
        title: () => '交付包',
        subtitle: () => '第 1 层 · 选择交付包',
        badge: () => '层级 1/3',
        render: (body, props, api) => {
          const list = h('div', { class: 'lw-unit-list' });
          for (const item of items || []) {
            const gates = (item.verify && item.verify.gates) || [];
            const passed = gates.filter((g) => g.passed).length;
            list.appendChild(h('button', {
              class: 'lw-unit-row',
              on: { click: (e) => api.drill('package', { topic: item.topic }, e.currentTarget) },
            },
              h('span', { class: 'lw-unit-name', text: item.topic }),
              pill(`${item.count || 0} 文件`, 'muted'),
              gates.length ? pill(`门禁 ${passed}/${gates.length}`, passed === gates.length ? 'ok' : 'warn') : null,
              h('span', { class: 'grow' }),
              icon('chevronRight', 13, 'faint'),
            ));
          }
          body.appendChild(list);
        },
      },
      {
        kind: 'package',
        title: (props) => props.topic || '交付包详情',
        subtitle: () => '第 2 层 · 门禁与文件清单',
        badge: () => '层级 2/3',
        render: (body, props, api) => {
          ensureDetail(props.topic);
          if (detailLoading && (!detail || detail.topic !== props.topic)) return body.appendChild(loadingBlock('读取交付包…'));
          if (detailError && (!detail || detail.topic !== props.topic)) return body.appendChild(ctx.errorBlock(detailError, () => ensureDetail(props.topic, true)));
          if (!detail || detail.topic !== props.topic) return body.appendChild(loadingBlock('读取交付包…'));
          const gates = (detail.verify && detail.verify.gates) || [];
          const files = Array.isArray(detail.files) ? detail.files : [];
          body.appendChild(metricStrip([
            { icon: 'deliveries', label: '状态', value: detail.ready ? '就绪' : '未收口', tone: detail.ready ? 'ok' : 'warn' },
            { icon: 'file', label: '文件', value: detail.count || files.length },
            { icon: 'agents', label: '体积', value: fmtBytes(detail.bytes || 0) },
            { icon: 'shield', label: '门禁', value: `${gates.filter((g) => g.passed).length}/${gates.length}` },
          ]));
          if (gates.length) {
            body.appendChild(h('div', { class: 'kv-label', style: { marginTop: '10px' }, text: '门禁结论' }));
            const gateMap = {};
            for (const g of gates) gateMap[g.gate] = { verdict: g.passed ? 'pass' : 'fail', defects: g.failures ? [1] : [] };
            body.appendChild(gateRail(gateMap, { compact: true }));
          }
          body.appendChild(h('div', { class: 'kv-label', style: { marginTop: '10px' }, text: '交付文件' }));
          const list = h('div', { class: 'lw-unit-list' });
          for (const f of files) {
            const label = fileLabel(f.path);
            list.appendChild(h('button', {
              class: 'lw-unit-row',
              title: f.path,
              on: { click: (e) => api.drill('file', { topic: props.topic, path: f.path, bytes: f.bytes }, e.currentTarget) },
            },
              icon('file', 12),
              h('span', { class: 'lw-unit-name', text: label.base }),
              label.dir ? h('span', { class: 'vb-chip', text: label.dir }) : null,
              h('span', { class: 'grow' }),
              f.bytes !== null && f.bytes !== undefined ? h('span', { class: 'vb-chip mono', text: fmtBytes(f.bytes) }) : null,
              icon('chevronRight', 13, 'faint'),
            ));
          }
          body.appendChild(files.length ? list : emptyState('没有文件', ''));
        },
      },
      {
        kind: 'file',
        title: (props) => fileLabel(props.path).base,
        subtitle: () => '第 3 层 · 文件内容',
        badge: () => '层级 3/3',
        render: (body, props, api) => {
          const same = selectedFile && selectedFile.path === props.path
            && Boolean(inlinePreview) === Boolean(props.inline);
          if (!same) loadChainFile({ topic: props.topic, path: props.path, bytes: props.bytes, inline: props.inline, text: props.text });
          body.appendChild(previewBlock());
        },
      },
    ],
  });

  function render() {
    if (!scope.alive) return;
    const scrollHost = container.closest('#view');
    const prevScroll = scrollHost ? scrollHost.scrollTop : 0;
    clear(container);
    if (listError && !items) {
      container.appendChild(ctx.errorBlock(listError, () => refresh(true)));
      return;
    }
    const tabBar = setupTablist(h('div', { class: 'tabs', style: { margin: '0' } },
      h('button', {
        class: `tab ${mode === 'deliveries' ? 'on' : ''}`.trim(),
        ...tabAttrs(mode === 'deliveries'),
        on: { click: () => { mode = 'deliveries'; render(); } },
      }, '交付包', h('span', { class: 'tab-count', text: items ? String(items.length) : '—' })),
      h('button', {
        class: `tab ${mode === 'outbox' ? 'on' : ''}`.trim(),
        ...tabAttrs(mode === 'outbox'),
        on: { click: () => { mode = 'outbox'; render(); } },
      }, '投递回执', h('span', { class: 'tab-count', text: outbox && outbox.counts ? String(outbox.counts.total ?? '—') : '—' })),
    ), '交付物视图');
    container.appendChild(h('div', { class: 'row wrap', style: { marginBottom: '12px', alignItems: 'center' } },
      tabBar,
      h('span', { class: 'grow' }),
      mode === 'deliveries' && items && items.length ? h('button', {
        class: 'btn sm',
        title: '按交付包 → 文件清单 → 文件内容逐层展开小窗口',
        on: { click: (e) => chain.open({ topic: selected }, { trigger: e.currentTarget }) },
      }, icon('topology', 13), '层级展开') : null,
      h('button', { class: 'btn sm', on: { click: () => window.mte.app.reveal(mode === 'outbox' ? 'outbox' : 'deliverables') } },
        icon('folder', 13), mode === 'outbox' ? '打开回执目录' : '打开交付目录'),
    ));

    if (mode === 'outbox') {
      container.appendChild(outboxView());
      if (scrollHost) scrollHost.scrollTop = prevScroll;
      return;
    }

    if (!items) {
      container.appendChild(loadingBlock('读取交付物…'));
      return;
    }
    if (!items.length) {
      container.appendChild(emptyState('还没有交付包', '任务完成后，交付物会出现在这里。'));
      return;
    }

    container.appendChild(hostWrap);
    lwHost.setBase(h('div', { class: 'split' },
      h('div', { class: 'list-pane' }, items.map(row)),
      h('div', { class: 'grow' }, detailPane())));
    if (!lwHost.empty()) lwHost.refresh();
    if (scrollHost) scrollHost.scrollTop = prevScroll;
  }

  async function refresh(force = false) {
    try {
      const [data, ob] = await Promise.all([
        ctx.api.get('/api/console/deliveries'),
        ctx.api.get('/api/console/delivery_outbox?limit=100').catch((err) => {
          outboxError = err;
          return null;
        }),
      ]);
      if (!scope.alive) return;
      items = (data && data.items) || [];
      if (ob) {
        outbox = ob;
        outboxError = null;
      }
      listError = null;
      if (items.length && (!selected || !items.some((it) => it.topic === selected))) {
        selected = items[0].topic;
        detail = null;
        detailHash = '';
        ensureDetail(selected);
      } else if (selected && detail && !detailLoading && !detailInFlight) {
        // 轮询时静默刷新当前交付包详情；独立 detailHash 判变，避免与列表哈希
        // 互相覆盖导致每轮都全量重绘，也避免详情请求重叠。
        detailInFlight = true;
        ctx.api.get(`/api/console/delivery?name=${encodeURIComponent(selected)}`).then((next) => {
          if (!scope.alive || selected !== next.topic) return;
          const nextHash = JSON.stringify(next);
          if (nextHash !== detailHash) {
            detail = next;
            detailHash = nextHash;
            render();
          }
        }).catch(() => {}).finally(() => { detailInFlight = false; });
      }
      const hash = JSON.stringify({ items, mode, outbox: outbox ? { counts: outbox.counts, n: (outbox.recent || []).length, at: outbox.at } : null });
      if (force || hash !== listHash) {
        listHash = hash;
        render();
      }
    } catch (err) {
      if (!scope.alive) return;
      listError = err;
      render();
    }
  }

  render();
  return {
    refresh,
    destroy() {
      lwHost.destroy();
      scope.dispose();
    },
    showError(err) {
      listError = err;
      if (!items) render();
    },
  };
}
