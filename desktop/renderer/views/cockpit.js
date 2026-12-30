// 驾驶舱 — 需要你决定的事、正在推进的任务、消耗与下一步动作
import {
  h, icon, clear, pill, relTime, fmtInt, fmtTokens, fmtDuration,
  shortGoal, loadingBlock, prefersReducedMotion, createScope,
} from '../dom.js';

const STATE_TONE = {
  needs_you: 'warn',
  failed: 'bad',
  running: 'accent',
  paused: 'warn',
  queued: 'muted',
  blocked: 'warn',
  done: 'ok',
  legacy: 'muted',
  unknown: 'muted',
};

function scrollToAttention() {
  const el = document.querySelector('[data-attention]');
  if (el) el.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'start' });
}

export function mount(ctx, container) {
  const scope = createScope('cockpit');
  let data = ctx.state.cockpit || null;
  let lastHash = '';
  let error = null;
  let busy = false;

  const GLYPH = {
    needs_you: '?', failed: '!', running: '●', paused: '‖', queued: '·',
    done: '✓', blocked: '?', legacy: '·', unknown: '·',
  };

  function stateGlyph(code, tone) {
    return h('span', { class: `state-glyph ${tone}`.trim() },
      h('span', { class: 'g-mark', text: GLYPH[code] || '·' }),
    );
  }

  function progressOf(pr) {
    const total = Number(pr.units_total) || 0;
    const done = Number(pr.units_done) || 0;
    const running = Number(pr.units_running) || 0;
    const failed = Number(pr.units_failed) || 0;
    const pct = total ? Math.min(100, Math.round(done / total * 100)) : 0;
    // 每个单元一格：完成绿 / 运行蓝 / 失败红 / 待执行灰，避免「全红满条」被误读为完成
    const bar = h('div', { class: 'seg-bar' });
    if (total) {
      for (let i = 0; i < total; i += 1) {
        let cls = 'seg-idle';
        if (i < done) cls = 'seg-done';
        else if (i < done + running) cls = 'seg-run';
        else if (i < done + running + failed) cls = 'seg-fail';
        bar.appendChild(h('i', { class: cls }));
      }
    }
    return { bar, pct, total, done, running, failed };
  }

  function countsOf(d) {
    const counts = { needs_you: 0, running: 0, failed: 0 };
    for (const t of (d.tasks || [])) {
      const code = (t.state && t.state.code) || '';
      if (code in counts) counts[code] += 1;
    }
    const attentionCount = Math.max((d.attention || []).length, Number(d.counts && d.counts.needs_you) || 0, counts.needs_you);
    return { counts, attentionCount };
  }

  function pickFocus(d) {
    const tasks = d.tasks || [];
    const att = (d.attention || []).find((a) => a && a.task);
    const attTask = att ? att.task : '';
    return tasks.find((t) => t.id === attTask)
      || tasks.find((t) => t.state && t.state.code === 'needs_you')
      || tasks.find((t) => t.state && t.state.code === 'running')
      || tasks.find((t) => t.state && t.state.code !== 'done')
      || tasks[0]
      || null;
  }

  // 「现在在做什么」若只是把任务目标换个说法重复一遍，就只留动作标签（如「在汇总子成果」）。
  function nowText(task) {
    const raw = String((task.now && task.now.sentence) || '');
    if (!raw) return '';
    const title = String(task.title || '');
    return raw.split('；').map((part) => {
      const piece = part.trim();
      const m = /^([^：:]+)[：:](.+)$/.exec(piece);
      if (!m) return piece;
      const probe = m[2].replace(/…$/, '').trim().slice(0, 16);
      if (probe && title.includes(probe)) return m[1].trim();
      return piece;
    }).filter(Boolean).join('；');
  }

  // 焦点 Topic：身份 + 进度可视化 + 当前动作 + 下一步，取代大段文字报表
  function hero(d) {
    const { counts, attentionCount } = countsOf(d);
    const task = pickFocus(d);
    if (!task) {
      return h('div', { class: 'verdict-hero' },
        h('div', { class: 'verdict-main' },
          h('div', { class: 'verdict-badge' },
            h('span', { class: 'dot ok' }),
            '无需你介入',
          ),
          h('div', { class: 'verdict-text', text: d.verdict || '正在读取系统状态…' }),
          h('div', { class: 'verdict-meta', text: d.generated_at ? `更新于 ${relTime(d.generated_at)}` : '' }),
        ),
        h('div', { class: 'stat-row' },
          h('div', { class: 'hero-stat' }, h('div', { class: 'hero-stat-num', text: String(attentionCount) }), h('div', { class: 'hero-stat-label', text: '需要你决定' })),
          h('div', { class: 'hero-stat' }, h('div', { class: 'hero-stat-num', text: String(counts.running) }), h('div', { class: 'hero-stat-label', text: '正在推进' })),
          h('div', { class: 'hero-stat' }, h('div', { class: 'hero-stat-num', text: String(counts.failed) }), h('div', { class: 'hero-stat-label', text: '失败' })),
        ),
      );
    }

    const code = (task.state && task.state.code) || 'unknown';
    const tone = STATE_TONE[code] || 'muted';
    const pr = progressOf(task.progress || {});
    const sp = task.spend || {};
    const updated = (task.now && task.now.since) ? relTime(task.now.since) : '';
    const focus = h('div', { class: `verdict-hero focus-topic ${attentionCount ? 'attention' : ''}`.trim() });

    const main = h('div', { class: 'focus-main' });
    const stale = Boolean(task.freshness && task.freshness.stale);
    const top = h('div', { class: 'focus-top' },
      stateGlyph(code, tone),
      h('button', { class: 'focus-name', text: task.id, on: { click: () => ctx.openTopic(task.id) } }),
      pill((task.state && task.state.label) || code, tone),
      stale ? pill('疑似停滞', 'warn') : null,
      updated ? h('span', { class: 'focus-time', text: `${updated}更新` }) : null,
    );
    main.appendChild(top);
    main.appendChild(h('div', { class: 'focus-goal', title: task.title || '', text: shortGoal(task.title || '', 80) }));
    const nowLabel = nowText(task);
    if (nowLabel) {
      main.appendChild(h('div', { class: 'focus-now', title: (task.now && task.now.sentence) || '' },
        icon(task.now.actor === 'human' ? 'user' : 'clock', 13),
        h('span', { class: 'ellipsis', text: nowLabel }),
      ));
    }
    if (task.blocker && task.blocker.label) {
      main.appendChild(h('div', { class: `focus-blocker ${task.blocker.owner === 'human' ? 'warn' : ''}`.trim() },
        h('b', { text: task.blocker.kind === 'unit_failed' ? '失败原因' : '当前阻塞' }),
        h('span', { class: 'ellipsis', text: task.blocker.label }),
      ));
    }
    focus.appendChild(main);

    const side = h('div', { class: 'focus-side' });
    const prog = h('div', { class: 'focus-progress' });
    prog.appendChild(h('div', { class: 'focus-pct', text: pr.total ? `${pr.pct}%` : '—' }));
    prog.appendChild(h('div', { class: 'focus-unit-count', text: pr.total ? `${pr.done}/${pr.total} 单元` : '等待拆分' }));
    side.appendChild(prog);
    side.appendChild(pr.bar);
    const metrics = h('div', { class: 'metric-strip' });
    if (sp.known) {
      metrics.appendChild(h('span', {}, '调用 ', h('b', { text: fmtInt(sp.calls) })));
      metrics.appendChild(h('span', {}, 'Token ', h('b', { text: fmtTokens(sp.tokens) })));
      metrics.appendChild(h('span', {}, '活跃 ', h('b', { text: fmtDuration(sp.active_s) })));
      if (sp.calls_pct !== null && sp.calls_pct !== undefined) {
        metrics.appendChild(h('span', {}, '预算 ', h('b', { text: `${sp.calls_pct}%` })));
      }
    }
    side.appendChild(metrics);

    const acts = h('div', { class: 'focus-actions' });
    acts.appendChild(h('button', {
      class: 'btn sm primary',
      on: { click: () => ctx.openTopic(task.id) },
    }, '查看任务', icon('chevronRight', 13)));
    const quick = (task.next_actions || []).slice(0, 2);
    for (const act of quick) {
      const btn = h('button', { class: 'btn sm', text: act.label || act.action || '动作' });
      btn.addEventListener('click', async () => {
        if (btn.disabled) return;
        btn.disabled = true;
        try {
          await invokeAction(task, act, btn);
        } catch (err) {
          ctx.toast(err.message || '操作失败', 'bad');
        } finally {
          btn.disabled = false;
        }
      });
      acts.appendChild(btn);
    }
    side.appendChild(acts);
    focus.appendChild(side);
    return focus;
  }

  function attentionCard(item) {
    const card = h('div', { class: 'card attention', dataset: { attention: '1' } });
    const headRow = h('div', { class: 'row wrap' },
      pill('需要你决定', 'warn'),
      h('b', { text: item.question || '需要你决定' }),
      item.task ? h('button', {
        class: 'task-name',
        text: item.task,
        on: { click: () => ctx.openTopic(item.task) },
      }) : null,
    );
    card.appendChild(headRow);
    if (item.problem && item.problem !== item.question) {
      card.appendChild(h('div', { class: 'small muted', style: { marginTop: '7px' }, text: item.problem }));
    }
    if (Array.isArray(item.choices) && item.choices.length) {
      const list = h('div', { class: 'small muted', style: { marginTop: '8px' } });
      for (const choice of item.choices) {
        list.appendChild(h('div', { style: { marginTop: '3px' } },
          h('b', { text: choice.label }), h('span', { text: ` — ${choice.effect || ''}` }),
        ));
      }
      card.appendChild(list);
    }
    const options = item.options || [];
    if (options.length) {
      options.forEach((opt, index) => {
        const label = opt.label || opt.action || '执行';
        const btn = h('button', {
          class: `btn sm ${index === 0 ? 'primary' : ''}`.trim(),
          text: label,
        });
        btn.addEventListener('click', async () => {
          if (btn.disabled) return;
          btn.disabled = true;
          try {
            const payload = opt.action === 'recover'
              ? { action: 'nh_recover', id: item.id }
              : { action: 'nh_do', op: opt.action, id: item.id };
            await ctx.cockpitAction(payload, `${label}：已生效`);
          } catch (err) {
            ctx.toast(err.message || '操作失败', 'bad');
            btn.disabled = false;
          }
        });
        card.appendChild(h('div', { class: 'opt-row' },
          btn,
          h('span', { class: 'opt-effect', text: opt.effect || '' }),
        ));
      });
    } else {
      card.appendChild(h('div', { class: 'small faint', style: { marginTop: '9px' }, text: '没有可直接执行的动作，打开任务查看详情。' }));
    }
    const meta = [];
    if (item.default_if_no_decision) meta.push(`不决定：${item.default_if_no_decision}`);
    if (item.deadline) meta.push(`截止：${item.deadline}`);
    if (item.task) {
      const open = h('button', {
        class: 'btn sm ghost',
        on: { click: () => ctx.openTopic(item.task) },
      }, icon('topics', 13), '查看任务');
      card.appendChild(h('div', { class: 'row', style: { marginTop: '10px' } },
        h('span', { class: 'decision-meta grow', text: meta.join(' · ') }),
        open,
      ));
    } else if (meta.length) {
      card.appendChild(h('div', { class: 'decision-meta', text: meta.join(' · ') }));
    }
    return card;
  }

  async function invokeAction(task, act, btn) {
    const action = act.action || '';
    if (action === 'result' || action === 'brief' || action === 'watch') {
      ctx.openTopic(task.id);
      return;
    }
    if (action === 'accept') {
      const yes = await ctx.confirm({ title: '验收通过', body: `确认验收通过 ${task.id}？这会留下接受收据。`, confirmLabel: '验收通过' });
      if (!yes) return;
      await ctx.cockpitAction({ action: 'accept', task: task.id }, '已验收通过');
      return;
    }
    if (action === 'reject') {
      const reason = await ctx.prompt({
        title: '打回返工',
        label: '打回原因',
        placeholder: '说明哪里不满足验收标准，系统会立链接原交付的返工任务…',
        confirmLabel: '打回',
      });
      if (!reason) return;
      const res = await ctx.flow('reject', task.id, reason);
      if (!res.ok) throw new Error(res.error || res.output || '打回失败');
      ctx.toast('已打回返工', 'ok');
      await ctx.refresh({ force: true });
      return;
    }
    if (action === 'retry') {
      const yes = await ctx.confirm({ title: '放回队列重跑', body: `确认把 ${task.id} 放回队列重跑？请先确认失败原因已处理。`, confirmLabel: '重跑' });
      if (!yes) return;
      const res = await ctx.flow('retry', task.id);
      if (!res.ok) throw new Error(res.error || res.output || '重跑失败');
      ctx.toast('已放回队列', 'ok');
      await ctx.refresh({ force: true });
      return;
    }
    if (action === 'pause') {
      await ctx.cockpitAction({ action: 'pause', task: task.id }, '已请求暂停');
      return;
    }
    if (action === 'resume') {
      await ctx.cockpitAction({ action: 'resume', task: task.id }, '已恢复推进');
      return;
    }
    if (action === 'steer') {
      const text = await ctx.prompt({
        title: '补充要求',
        label: '补充要求',
        placeholder: '例如：验收命令必须包含 python3 -m unittest -v',
        confirmLabel: '发送',
      });
      if (!text) return;
      await ctx.action({ action: 'intervene', topic: task.id, prompt: text, mode: 'steer' }, '已补充要求');
      return;
    }
    if (action === 'decide') {
      scrollToAttention();
      return;
    }
    if (act.cmd) {
      await ctx.copy(act.cmd, '已复制命令');
      return;
    }
    ctx.toast('该动作暂未接入桌面端', 'warn');
  }

  // 紧凑状态行：字形 + 一句话目标 + 进度条，替代长文卡片
  function compactRow(task, done = false) {
    const code = (task.state && task.state.code) || 'unknown';
    const tone = STATE_TONE[code] || 'muted';
    const pr = progressOf(task.progress || {});
    const sp = task.spend || {};
    const updated = (task.now && task.now.since) ? relTime(task.now.since) : '';
    const row = h('div', {
      class: `topic-strip ${done ? 'done' : ''}`.trim(),
      role: 'button',
      tabindex: '0',
      on: {
        click: () => ctx.openTopic(task.id),
        keydown: (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            ctx.openTopic(task.id);
          }
        },
      },
    },
      stateGlyph(code, tone),
      h('div', { class: 'strip-body' },
        h('div', { class: 'strip-head' },
          h('span', { class: 'strip-name', text: task.id }),
          !done ? pill((task.state && task.state.label) || code, tone) : null,
          h('span', { class: 'strip-goal ellipsis', title: task.title || '', text: shortGoal(task.title || '', 64) }),
          updated ? h('span', { class: 'strip-time', text: `${updated}更新` }) : null,
        ),
        pr.total ? pr.bar : null,
      ),
      pr.total ? h('span', { class: 'strip-count mono', text: `${pr.done}/${pr.total}` }) : null,
      sp.known ? h('span', { class: 'strip-spend mono', text: fmtTokens(sp.tokens) }) : null,
      icon('chevronRight', 14, 'faint'),
    );
    return row;
  }

  function render() {
    if (!scope.alive) return;
    clear(container);
    if (error && !data) {
      container.appendChild(ctx.errorBlock(error, () => refresh(true)));
      return;
    }
    if (!data) {
      container.appendChild(loadingBlock('读取驾驶舱…'));
      return;
    }
    const tasks = Array.isArray(data.tasks) ? data.tasks : [];
    const focus = pickFocus(data);
    const others = tasks.filter((t) => (t.state && t.state.code) !== 'done' && t !== focus);
    const failed = others.filter((t) => (t.state && t.state.code) === 'failed');
    const active = others.filter((t) => (t.state && t.state.code) !== 'failed');
    const done = tasks.filter((t) => (t.state && t.state.code) === 'done');
    const attention = Array.isArray(data.attention) ? data.attention : [];

    const page = h('div', { class: 'page' });

    if (attention.length) {
      page.appendChild(h('div', { class: 'section' },
        h('div', { class: 'section-head' },
          h('span', { class: 'section-title attention', text: '需要你决定' }),
          h('span', { class: 'section-count', text: String(attention.length) }),
          h('span', { class: 'section-line' }),
        ),
        attention.map(attentionCard),
      ));
    }

    page.appendChild(h('div', { class: 'section' },
      h('div', { class: 'section-head' },
        h('span', { class: 'section-title', text: '当前焦点' }),
        h('span', { class: 'section-line' }),
      ),
      hero(data),
    ));

    if (failed.length) {
      page.appendChild(h('div', { class: 'section' },
        h('div', { class: 'section-head' },
          h('span', { class: 'section-title attention', text: '已失败' }),
          h('span', { class: 'section-count', text: String(failed.length) }),
          h('span', { class: 'section-line' }),
        ),
        h('div', { class: 'strip-list' }, failed.map((t) => compactRow(t))),
      ));
    }

    if (active.length) {
      page.appendChild(h('div', { class: 'section' },
        h('div', { class: 'section-head' },
          h('span', { class: 'section-title', text: '其他进行中' }),
          h('span', { class: 'section-count', text: String(active.length) }),
          h('span', { class: 'section-line' }),
        ),
        h('div', { class: 'strip-list' }, active.map((t) => compactRow(t))),
      ));
    }

    if (done.length) {
      page.appendChild(h('div', { class: 'section' },
        h('div', { class: 'section-head' },
          h('span', { class: 'section-title', text: '最近完成' }),
          h('span', { class: 'section-count', text: String(done.length) }),
          h('span', { class: 'section-line' }),
        ),
        h('div', { class: 'strip-list' }, done.slice(0, 8).map((t) => compactRow(t, true))),
      ));
    }
    container.appendChild(page);
  }

  async function refresh(force = false) {
    if (busy) return;
    busy = true;
    try {
      const next = ctx.state.cockpit || await ctx.api.get('/api/console/cockpit');
      data = next;
      ctx.state.cockpit = next;
      error = null;
      const hash = JSON.stringify(next);
      if (force || hash !== lastHash) {
        lastHash = hash;
        render();
      }
    } catch (err) {
      error = err;
      render();
    } finally {
      busy = false;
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
