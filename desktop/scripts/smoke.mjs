// smoke.mjs — 启动桌面端，经 Chrome DevTools Protocol 逐视图截图并收集渲染错误。
// 用法：node scripts/smoke.mjs [--keep]   （需要先 npm install，且本机有 agent-stack 运行数据）
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUT = path.join(ROOT, '.smoke');
fs.mkdirSync(OUT, { recursive: true });
const PORT = Number(process.env.SMOKE_CDP_PORT || 9333);
const KEEP = process.argv.includes('--keep');
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const electron = path.join(ROOT, 'node_modules', '.bin', 'electron');
const appBin = (process.env.SMOKE_APP_BIN || '').trim();
if (!appBin && !fs.existsSync(electron)) {
  console.error('找不到 electron：请先在 desktop/ 下运行 npm install');
  process.exit(2);
}

const logFile = path.join(OUT, 'electron.log');
const logStream = fs.createWriteStream(logFile);
// 某些 Electron 宿主（如 IDE）会在子进程继承 ELECTRON_RUN_AS_NODE=1，使 Electron 以纯 Node 启动
const childEnv = { ...process.env };
delete childEnv.ELECTRON_RUN_AS_NODE;
delete childEnv.NODE_OPTIONS;
// 受限沙箱/容器里需要关闭 Chromium 沙箱与 GPU 进程，避免子进程反复崩溃（仅影响冒烟进程）
// --expose-gc：生命周期回归里强制 GC；--enable-precise-memory-info：让 performance.memory 读数更准。
const smokeFlags = ['--no-sandbox', '--disable-gpu', '--expose-gc', '--enable-precise-memory-info', `--remote-debugging-port=${PORT}`];
const child = appBin
  ? spawn(appBin, smokeFlags, {
    cwd: ROOT,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: childEnv,
  })
  : spawn(electron, ['.', ...smokeFlags], {
    cwd: ROOT,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: childEnv,
  });
child.stdout.on('data', (buf) => logStream.write(buf));
child.stderr.on('data', (buf) => logStream.write(buf));

let ws = null;
let seq = 0;
const pending = new Map();
const errors = [];

function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`CDP timeout: ${method}`));
    }, 30000);
    pending.set(id, {
      resolve: (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      reject: (err) => {
        clearTimeout(timer);
        reject(err);
      },
    });
    ws.send(JSON.stringify({ id, method, params }));
  });
}

async function evalJs(expression) {
  const result = await send('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
    userGesture: true,
  });
  if (result.exceptionDetails) {
    throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text || 'evaluate failed');
  }
  return result.result ? result.result.value : undefined;
}

async function waitForTarget(timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`http://127.0.0.1:${PORT}/json/list`);
      const list = await res.json();
      const page = list.find((t) => t.type === 'page' && t.url.startsWith('mte://app/'));
      if (page) return page;
    } catch {
      // 还没起来
    }
    await sleep(200);
  }
  throw new Error('未找到桌面端页面（CDP target）');
}

async function waitReady(timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ready = await evalJs(
      "(() => !document.getElementById('boot').classList.contains('show') && !!document.querySelector('.page-head, .detail-head, .card, .proj-head, .verdict-hero, .projects-layout, .flow-svg, .diag-verdict, .setting-row'))()",
    ).catch(() => false);
    if (ready) return;
    await sleep(300);
  }
  const bootText = await evalJs("document.getElementById('boot') ? document.getElementById('boot').innerText : ''").catch(() => '');
  throw new Error(`界面未就绪：${String(bootText).slice(0, 400)}`);
}

async function waitFor(expression, timeoutMs = 12000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await evalJs(`Boolean(${expression})`).catch(() => false);
    if (ok) return true;
    await sleep(200);
  }
  return false;
}

async function shot(name) {
  const result = await send('Page.captureScreenshot', { format: 'png' });
  fs.writeFileSync(path.join(OUT, `${name}.png`), Buffer.from(result.data, 'base64'));
  console.log(`  ✓ ${name}.png`);
}

async function click(selector) {
  const ok = await evalJs(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); if (!el) return false; el.click(); return true; })()`);
  if (!ok) throw new Error(`找不到可点击元素：${selector}`);
}

// 视觉优先密度检查：可见区域内不得有超长纯文字节点，且须有足量卡片/图标/进度/徽章等视觉块。
async function assertVisualDensity(stage, selector = '#view', minVisuals = 6) {
  const got = await evalJs(`(() => {
    const root = document.querySelector(${JSON.stringify(selector)});
    if (!root) return { ok: false, why: 'no root' };
    const hidden = (el) => !el || el.closest('details:not([open]), .msg-body.collapsed, .vb-raw-body, .vb-spec-full, .lw-crumbs');
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let longest = '';
    while (walker.nextNode()) {
      const n = walker.currentNode;
      const t = n.textContent.trim();
      if (!t || hidden(n.parentElement)) continue;
      const r = document.createRange();
      r.selectNodeContents(n);
      if (!r.getBoundingClientRect().width) continue;
      if (t.length > longest.length) longest = t;
    }
    const visuals = root.querySelectorAll('.vb-metric, .vb-gate, .vb-step, .vb-spec, .vb-chip, .vb-event, .vb-progress, .vb-dist, .vb-digest, .seg-bar, .as-card, .lw-unit-row, .pill, .msg, svg.ic').length;
    return { ok: true, longest: longest.length, sample: longest.slice(0, 60), visuals };
  })()`);
  if (!got.ok) throw new Error(`视觉密度检查找不到区域：${selector}`);
  if (got.longest > 240 || got.visuals < minVisuals) {
    throw new Error(`${stage} 纯文字过多或视觉块不足：${JSON.stringify(got)}`);
  }
  console.log(`  · ${stage} 视觉密度：最长文字 ${got.longest} 字 · 视觉块 ${got.visuals} 个`);
}

async function clickTab(label) {
  const ok = await evalJs(`(() => {
    const tabs = [...document.querySelectorAll('.tab')];
    const hit = tabs.find((t) => (t.textContent || '').includes(${JSON.stringify(label)}));
    if (!hit) return false;
    hit.click();
    return true;
  })()`);
  if (!ok) throw new Error(`找不到页签：${label}`);
}

// 页面只留内容：不再有重复页头/开发说明，视图里不出现接口路径，状态栏统一叫「任务」。
async function assertCleanUi(stage, { checkApis = true } = {}) {
  const got = await evalJs(`(() => {
    const view = document.getElementById('view');
    const text = view ? view.innerText || '' : '';
    const sb = document.getElementById('statusbar');
    const sidebar = document.getElementById('sidebar');
    const unnamed = [...document.querySelectorAll('#sidebar button, #titlebar button')]
      .filter((b) => !((b.getAttribute('aria-label') || '').trim() || (b.textContent || '').trim())).length;
    return {
      pageHeads: document.querySelectorAll('.page-head, .page-desc, .eyebrow').length,
      apis: ['/api/console/', '/api/flow', 'store/transcripts'].filter((k) => text.includes(k)),
      status: sb ? (sb.innerText || '').trim() : '',
      navTag: sidebar ? sidebar.tagName : '',
      navCurrent: sidebar ? sidebar.querySelectorAll('.nav-item[aria-current="page"]').length : 0,
      unnamed,
    };
  })()`);
  if (got.navTag !== 'NAV') throw new Error(`${stage}：主导航缺少导航地标（${got.navTag}）`);
  if (got.navCurrent !== 1) throw new Error(`${stage}：侧栏当前页 aria-current 数量异常（${got.navCurrent}）`);
  if (got.unnamed) throw new Error(`${stage}：有 ${got.unnamed} 个图标按钮缺少无障碍名称`);
  if (got.pageHeads) throw new Error(`${stage}：仍有重复页头/开发说明（${got.pageHeads} 处）`);
  if (checkApis && got.apis.length) throw new Error(`${stage}：视图仍暴露接口或内部路径（${got.apis.join(', ')}）`);
  if (!got.status.includes('个任务') || got.status.includes('主题')) {
    throw new Error(`${stage}：状态栏用词未统一（${got.status.slice(0, 120)}）`);
  }
  if (!got.status.includes('待你处理') || got.status.includes('引擎') || /v\d+\.\d+/.test(got.status)) {
    throw new Error(`${stage}：状态栏仍有内部词或重复版本号（${got.status.slice(0, 120)}）`);
  }
}

async function main() {
  const page = await waitForTarget();
  ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = () => reject(new Error('CDP WebSocket 连接失败'));
  });
  ws.onmessage = (evt) => {
    const msg = JSON.parse(evt.data);
    if (msg.id && pending.has(msg.id)) {
      const entry = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) entry.reject(new Error(msg.error.message || 'CDP error'));
      else entry.resolve(msg.result);
      return;
    }
    if (msg.method === 'Runtime.exceptionThrown') {
      const d = msg.params.exceptionDetails || {};
      errors.push(`exception: ${d.exception?.description || d.text || 'unknown'}`);
    } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
      const text = (msg.params.args || []).map((a) => a.value || a.description || '').join(' ');
      errors.push(`console.error: ${text}`);
    } else if (msg.method === 'Log.entryAdded' && msg.params.entry?.level === 'error') {
      errors.push(`log: ${msg.params.entry.text}`);
    }
  };

  await send('Page.enable');
  await send('Runtime.enable');
  await send('Log.enable');
  await send('Emulation.setDeviceMetricsOverride', {
    width: 1420, height: 900, deviceScaleFactor: 1, mobile: false,
  });

  // 先用深色主题（专业工具默认观感）截图；末尾再验证浅色并恢复原设置
  const prevTheme = await evalJs("(async () => (await window.mte.app.getSettings()).theme)()");
  await evalJs("window.mte.app.setSetting('theme', 'dark')");
  await sleep(600);

  await waitReady();
  await sleep(400);
  await click('[data-view="cockpit"]');
  await waitFor("document.querySelector('.verdict-hero')");
  await sleep(600);
  console.log('— 驾驶舱');
  await assertCleanUi('驾驶舱');
  const cockpitUi = await evalJs(`(() => {
    const sections = [...document.querySelectorAll('#view .section')];
    const title = (sec) => ((sec.querySelector('.section-title') || {}).textContent || '').trim();
    const active = sections.find((s) => title(s) === '其他进行中');
    const failed = sections.find((s) => title(s) === '已失败');
    return {
      hasFailedSection: Boolean(failed),
      failedRowsHavePill: failed ? [...failed.querySelectorAll('.topic-strip .pill')].some((p) => (p.textContent || '').includes('失败')) : false,
      activeHasFailedRow: active ? [...active.querySelectorAll('.topic-strip .pill')].some((p) => (p.textContent || '').includes('失败')) : false,
      now: ((document.querySelector('.focus-now') || {}).textContent || '').trim(),
    };
  })()`);
  if (!cockpitUi.hasFailedSection) throw new Error(`驾驶舱未把失败任务单列：${JSON.stringify(cockpitUi)}`);
  if (cockpitUi.activeHasFailedRow) throw new Error('「其他进行中」里混入了失败任务');
  if (!cockpitUi.failedRowsHavePill) throw new Error('失败任务行缺少「失败」状态标签');
  await assertVisualDensity('驾驶舱');
  await shot('01-cockpit');

  console.log('— 项目 · 单元树 / 拓扑图 / 抽屉');
  await click('[data-view="projects"]');
  await sleep(300);
  await assertCleanUi('项目');
  await waitFor("document.querySelector('.pj-row') && document.querySelector('.ut-node')", 20000);
  const projUi = await evalJs(`(() => ({
    boilerplate: [...document.querySelectorAll('.pj-row-goal')].filter((el) => (el.textContent || '').includes('工作区当前为空')).length,
  }))()`);
  if (projUi.boilerplate) throw new Error(`项目列表目标仍带套话开场（${projUi.boilerplate} 行）`);
  // 动态选一个当前数据里有多单元树的项目，展示树与连接线（不依赖任何固定项目名）
  const projectNames = await evalJs("(() => [...document.querySelectorAll('.pj-row')].map((r) => r.dataset.project || '').filter(Boolean))()");
  let multiUnitPicked = (await evalJs("document.querySelectorAll('.ut-node').length > 1")) === true;
  for (const name of (Array.isArray(projectNames) ? projectNames : [])) {
    if (multiUnitPicked) break;
    await evalJs(`document.querySelector('.pj-row[data-project=${JSON.stringify(name).replace(/\\/g, '\\\\')}]')?.click()`);
    multiUnitPicked = await waitFor("document.querySelectorAll('.ut-node').length > 1", 1400);
  }
  if (!multiUnitPicked) await waitFor("document.querySelectorAll('.ut-node').length > 1", 8000);
  await sleep(900);
  await shot('02-projects-units');
  await evalJs("(document.querySelectorAll('.ut-node .ut-main')[1] || document.querySelector('.ut-node .ut-main'))?.click()");
  await waitFor("document.querySelector('.drawer.on .drawer-title')", 12000);
  await sleep(900);
  const hasResize = await evalJs("!!document.querySelector('.drawer .drawer-resize')");
  if (!hasResize) throw new Error('抽屉缺少拖宽手柄（.drawer-resize）');
  await shot('03-projects-unit-drawer');
  // 抽屉会话页与任务/交付物共用层级小窗口：卡片为底层，转录为嵌套层
  await evalJs(`(() => { const tabs = [...document.querySelectorAll('.drawer-tabs .tab')]; tabs.find((t) => (t.textContent || '').includes('会话'))?.click(); })()`);
  await waitFor("document.querySelector('.drawer .lw.active .as-head') || document.querySelector('.drawer .lw-base .as-card') || document.querySelector('.drawer .empty')", 12000);
  await sleep(800);
  const drawerUi = await evalJs(`(() => {
    const drawer = document.querySelector('.drawer');
    const lw = drawer.querySelector('.lw.active');
    const baseCards = drawer.querySelectorAll('.lw-base .as-card').length;
    const brief = drawer.querySelector('.msg-brief');
    return {
      baseCards,
      hasLw: !!lw,
      crumbs: lw ? [...lw.querySelectorAll('.lw-crumbs .lw-crumb')].map((c) => (c.textContent || '').trim()) : [],
      head: lw ? ((lw.querySelector('.as-head .as-head-title') || {}).textContent || '').trim() : '',
      hasUnit: !!(lw && lw.querySelector('.as-head .as-unit')),
      taskChip: !!(lw && lw.querySelector('.as-head .as-task')),
      hasBrief: !!brief,
      briefOpen: brief ? brief.hasAttribute('open') : null,
      msgCount: lw ? lw.querySelectorAll('.msg').length : 0,
      oldPicker: drawer.querySelectorAll('.drawer-sessions .chip-btn').length,
      kindText: (drawer.querySelector('.drawer-kind') || {}).textContent || '',
      subText: (drawer.querySelector('.drawer-sub') || {}).textContent || '',
    };
  })()`);
  if (!drawerUi.baseCards) throw new Error(`抽屉会话底层缺少会话卡片（.lw-base .as-card）：${JSON.stringify(drawerUi)}`);
  if (drawerUi.oldPicker) throw new Error('抽屉仍存在旧版 chip 选择器（.drawer-sessions）');
  if (!drawerUi.hasLw || !drawerUi.head) throw new Error(`抽屉会话详情未进入嵌套小窗口：${JSON.stringify(drawerUi)}`);
  if (!drawerUi.hasUnit) throw new Error('抽屉会话页头缺少单元标签（.as-head .as-unit）');
  if (drawerUi.taskChip) throw new Error('抽屉会话页头仍显示 task_id chip（.as-task）');
  if (!drawerUi.hasBrief) throw new Error('抽屉转录缺少角色说明折叠块（.msg-brief）');
  if (drawerUi.briefOpen) throw new Error('角色说明应默认折叠（.msg-brief 不应带 open）');
  if (/UNIT|EDGE|CHECKER|COMPLETED|EXECUTING/.test(drawerUi.kindText) || /COMPLETED|EXECUTING|INIT/.test(drawerUi.subText)) {
    throw new Error(`抽屉仍显示原始枚举：${drawerUi.kindText} / ${drawerUi.subText}`);
  }
  // Esc 先退会话小窗口，再退抽屉：两级关闭语义各自独立
  await evalJs(`(() => {
    const lw = document.querySelector('.drawer .lw.active');
    lw.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
  })()`);
  await sleep(300);
  const lwAfterEsc = await evalJs("document.querySelectorAll('.drawer .lw').length");
  if (lwAfterEsc !== 0) throw new Error(`抽屉内 Esc 未退回会话卡片层：${lwAfterEsc}`);
  const drawerStillOpen = await evalJs("!!document.querySelector('.drawer.on')");
  if (!drawerStillOpen) throw new Error('第一次 Esc 不应关闭整个抽屉');
  await assertVisualDensity('项目抽屉会话层', '.drawer', 1);
  await shot('03b-projects-unit-sessions');
  await clickTab('拓扑图');
  await waitFor("document.querySelector('.pipeline') && document.querySelector('.topo-svg')");
  await sleep(800);
  await shot('04-projects-topology');
  await evalJs("document.querySelector('.drawer-head .tb-btn')?.click()");
  await sleep(300);
  await clickTab('概览');
  await sleep(700);
  const projOverviewUi = await evalJs(`(() => {
    const text = (document.getElementById('view') || {}).innerText || '';
    return { hasContractCard: text.includes('契约库'), hasRawDefault: text.includes('未启用（默认）'), hasTokenLower: /\d token\b/.test(text) };
  })()`);
  if (projOverviewUi.hasContractCard || projOverviewUi.hasRawDefault || projOverviewUi.hasTokenLower) {
    throw new Error(`项目概览仍有重复/原始信息：${JSON.stringify(projOverviewUi)}`);
  }
  await shot('05-projects-overview');

  console.log('— 任务列表');
  await click('[data-view="topics"]');
  await waitFor("document.querySelector('[data-topic]') || document.querySelector('.empty')");
  await sleep(500);
  await assertCleanUi('任务列表');
  const listUi = await evalJs(`(() => ({
    labels: [...document.querySelectorAll('.task-row .pill')].map((p) => (p.textContent || '').trim()),
    chips: [...document.querySelectorAll('.chip-btn')].map((b) => (b.textContent || '').trim()),
  }))()`);
  if (listUi.labels.includes('运行中')) throw new Error('任务列表仍使用「运行中」状态词');
  if (!listUi.chips.some((c) => c.startsWith('正在推进'))) throw new Error(`任务筛选未统一为「正在推进」：${listUi.chips.join(' / ')}`);
  await shot('06-topics');

  console.log('— 任务详情');
  const picked = await evalJs(`(() => {
    const rows = [...document.querySelectorAll('[data-topic]')];
    const pick = rows[0];
    if (!pick) return '';
    pick.click();
    return pick.dataset.topic;
  })()`);
  console.log(`  选中任务：${picked || '（无）'}`);
  if (picked) {
    await waitFor("document.querySelector('.detail-head')");
    await sleep(900);
    await assertCleanUi('任务详情');
    // 长目标默认视觉化拆成步骤卡，原文按需展开/收起（不铺大段纯文字）
    const goalToggle = await evalJs(`(() => {
      const goal = document.querySelector('.vb-goal');
      const det = goal && goal.querySelector('details.vb-raw');
      if (!goal) return { ok: false, why: '缺少 .vb-goal' };
      if (!det) return { ok: false, why: '长目标没有原文展开项' };
      det.querySelector('summary').click();
      const opened = det.open;
      det.querySelector('summary').click();
      return { ok: opened, openAfter: det.open, steps: goal.querySelectorAll('.vb-step').length };
    })()`);
    if (!goalToggle.ok) throw new Error(`任务目标展开/收起异常：${JSON.stringify(goalToggle)}`);
    const topicOverviewUi = await evalJs(`(() => {
      const text = (document.getElementById('view') || {}).innerText || '';
      return { hasRawDefault: text.includes('未启用（默认）'), hasTokenLower: /\d token\b/.test(text), dupSummary: /必需项全部通过[\s\S]{0,40}交付标准全部通过/.test(text) };
    })()`);
    if (topicOverviewUi.hasRawDefault || topicOverviewUi.hasTokenLower || topicOverviewUi.dupSummary) {
      throw new Error(`任务概览仍有重复/原始信息：${JSON.stringify(topicOverviewUi)}`);
    }
    await assertVisualDensity('任务概览');
    await shot('07-topic-overview');

    await clickTab('单元树');
    // 轮询重绘会短暂清空画布；rAF 被节流时重按页签强制自愈
    for (let i = 0; i < 6; i += 1) {
      const visible = await evalJs("[...document.querySelectorAll('.ut-node .ut-id')].some((el) => (el.textContent || '').trim())");
      if (visible) break;
      await sleep(900);
      await clickTab('单元树');
    }
    await waitFor("[...document.querySelectorAll('.ut-node .ut-id')].some((el) => (el.textContent || '').trim())", 8000);
    let treeInspector = null;
    for (let i = 0; i < 16 && !treeInspector; i += 1) {
      const got = await evalJs(`(() => {
        const title = document.querySelector('.inspector-title');
        const ids = [...document.querySelectorAll('.ut-node .ut-id')].map((el) => (el.textContent || '').trim());
        return {
          title: title ? (title.textContent || '').trim() : '',
          hasHash: title ? /[0-9a-f]{10,}/i.test(title.textContent || '') : false,
          rawDone: title ? [...title.querySelectorAll('.pill')].some((p) => (p.textContent || '').trim() === 'done') : false,
          nodeIds: ids,
        };
      })()`);
      // 画布节点与单元详情都就绪才算稳定（详情是异步接口）
      if (got.nodeIds.length && got.title) treeInspector = got;
      else await sleep(500);
    }
    if (!treeInspector) treeInspector = { title: '', hasHash: false, rawDone: false, nodeIds: [] };
    if (!treeInspector.title || treeInspector.hasHash || treeInspector.rawDone) {
      throw new Error(`单元检查器仍暴露哈希或原始状态：${JSON.stringify(treeInspector)}`);
    }
    if (!treeInspector.nodeIds.length || treeInspector.nodeIds.some((t) => /^[0-9a-f]{6,}$/i.test(t))) {
      throw new Error(`单元树节点仍用哈希当名称：${treeInspector.nodeIds.join(' / ')}`);
    }
    const treeA11y = await evalJs(`(() => {
      const mains = [...document.querySelectorAll('.ut-node .ut-main')];
      const tabs = [...document.querySelectorAll('.task-tabs [role="tab"], .tabs [role="tab"]')];
      const selected = tabs.filter((t) => t.getAttribute('aria-selected') === 'true');
      const tabIndexOk = tabs.every((t) => (t.getAttribute('aria-selected') === 'true' ? t.tabIndex === 0 : t.tabIndex === -1));
      const list = tabs.length ? tabs[0].closest('[role="tablist"]') : null;
      if (tabs.length > 1) {
        tabs[0].focus();
        tabs[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true, cancelable: true }));
      }
      const moved = tabs.length > 1 && document.activeElement === tabs[1];
      return {
        mains: mains.length,
        allButtons: mains.every((m) => m.tagName === 'BUTTON' && (m.getAttribute('aria-label') || '').trim()),
        nestedButtons: mains.filter((m) => m.querySelector('button')).length,
        tabs: tabs.length,
        selected: selected.length,
        tabIndexOk,
        tabList: Boolean(list && list.getAttribute('role') === 'tablist' && (list.getAttribute('aria-label') || '').trim()),
        moved,
      };
    })()`);
    if (!treeA11y.mains || !treeA11y.allButtons || treeA11y.nestedButtons) {
      throw new Error(`单元树节点不是可键盘访问的原生按钮：${JSON.stringify(treeA11y)}`);
    }
    if (treeA11y.tabs && (treeA11y.selected !== 1 || !treeA11y.tabIndexOk || !treeA11y.tabList || !treeA11y.moved)) {
      throw new Error(`页签未按 WAI-ARIA Tabs 规范实现：${JSON.stringify(treeA11y)}`);
    }
    await shot('08-topic-tree');
    // 点击子单元，确认右侧检查器跟着切换
    await evalJs("document.querySelectorAll('.ut-node .ut-main')[1]?.click()");
    await sleep(900);
    await shot('08b-topic-tree-unit');

    // 会话不再挂在任务顶层页签：必须从单元进入嵌套小窗口（主题 › 单元 › 会话）
    const noFlatSessionTab = await evalJs("![...document.querySelectorAll('.tabs .tab')].some((t) => (t.textContent || '').includes('会话'))");
    if (!noFlatSessionTab) throw new Error('任务详情顶层仍直接暴露「会话」页签');

    await click('.lw-open-trigger');
    await waitFor("document.querySelectorAll('.lw').length === 1 && document.querySelector('.lw.active .as-card')", 12000);
    await sleep(500);
    const unitLayer = await evalJs(`(() => {
      const lw = document.querySelector('.lw.active');
      return {
        depth: document.querySelectorAll('.lw').length,
        crumbs: [...lw.querySelectorAll('.lw-crumbs .lw-crumb')].map((c) => (c.textContent || '').trim()),
        cards: [...lw.querySelectorAll('.as-card')].length,
        statuses: [...lw.querySelectorAll('.as-card .as-status')].map((c) => (c.textContent || '').trim()),
        titles: [...lw.querySelectorAll('.as-card .as-title')].map((c) => (c.textContent || '').trim()),
        units: [...lw.querySelectorAll('.as-card .as-unit')].map((c) => (c.textContent || '').trim()),
        metas: [...lw.querySelectorAll('.as-card .as-meta')].map((c) => (c.textContent || '').trim()),
        taskChipShown: !!lw.querySelector('.as-card .as-task'),
        filterCount: lw.querySelectorAll('.as-filter').length,
      };
    })()`);
    if (unitLayer.depth !== 1 || unitLayer.crumbs.length !== 2) {
      throw new Error(`单元小窗口层级不正确：${JSON.stringify(unitLayer)}`);
    }
    if (!unitLayer.cards || !unitLayer.statuses.some((s) => s.includes('已完成') || s.includes('已开始'))) {
      throw new Error(`单元会话卡片不完整：${JSON.stringify(unitLayer)}`);
    }
    if (unitLayer.titles.some((t) => /REQUIREMENTS\.md|^(按|先|等待|请|完整阅读|在)/.test(t.trim()))) {
      throw new Error(`会话标题仍是句子碎片：${unitLayer.titles.join(' / ')}`);
    }
    if (!unitLayer.units.some((u) => (u || '').trim()) || unitLayer.units.some((u) => /^(root-integration|.*-impl)$/i.test((u || '').trim()))) {
      throw new Error(`卡片缺少可读单元归属标签（.as-unit）：${unitLayer.units.join(' / ')}`);
    }
    if (unitLayer.taskChipShown) throw new Error('卡片顶栏仍显示 task_id chip（.as-task）');
    if (unitLayer.metas.some((m) => /\d+m \d+s|\b\d+s\b/.test(m || ''))) {
      throw new Error(`会话卡片耗时仍用英文单位：${unitLayer.metas.join(' / ')}`);
    }
    console.log(`  · 单元小窗口卡片 ${unitLayer.cards} 张 · 筛选 ${unitLayer.filterCount} 项`);
    await assertVisualDensity('单元小窗口', '.lw.active');
    await shot('09-topic-unit-window');

    await click('.lw.active .as-card');
    await waitFor("document.querySelectorAll('.lw').length === 2 && document.querySelector('.lw.active .as-head .as-head-title')", 12000);
    await sleep(700);
    const sessionUi = await evalJs(`(() => {
      const stack = [...document.querySelectorAll('.lw')];
      const top = stack[stack.length - 1];
      return {
        depth: stack.length,
        nested: !!stack[0].querySelector('.lw-body > .lw'),
        ancestorInert: stack[0].querySelector('.lw-content').inert === true,
        crumbs: [...top.querySelectorAll('.lw-crumbs .lw-crumb')].map((c) => (c.textContent || '').trim()),
        rawKeyShown: !!top.querySelector('.session-key'),
        hasHead: !!top.querySelector('.as-head .as-head-title'),
        hasUnitContext: !!top.querySelector('.lw-unit-context'),
        hasPromptToggle: !!top.querySelector('.msg-toggle'),
        msgCount: top.querySelectorAll('.msg').length,
        cards: unitLayerCards(),
      };
      function unitLayerCards() { return [...stack[0].querySelectorAll('.as-card')].length; }
    })()`);
    if (sessionUi.depth !== 2 || !sessionUi.nested || !sessionUi.ancestorInert || sessionUi.crumbs.length !== 3) {
      throw new Error(`会话小窗口未形成嵌套单焦点层级：${JSON.stringify(sessionUi)}`);
    }
    if (!sessionUi.hasHead || !sessionUi.hasUnitContext || sessionUi.rawKeyShown) {
      throw new Error(`会话小窗口内容不完整：${JSON.stringify(sessionUi)}`);
    }
    if (!sessionUi.hasPromptToggle) throw new Error('长任务指令没有折叠开关（.msg-toggle）');
    console.log(`  · 层级小窗口 ${sessionUi.crumbs.join(' › ')} · 单元会话 ${sessionUi.cards} 张`);
    await assertVisualDensity('会话小窗口', '.lw.active');
    // 标题栏面包屑与层级小窗口栈同步（检查器直入单元层时无主题帧，属预期），点击祖先段可回退
    const tbCrumbs = await evalJs(`(() => ({
      labels: [...document.querySelectorAll('#titlebar .tb-crumb')].map((c) => (c.textContent || '').trim()),
      depth: document.querySelectorAll('.lw').length,
    }))()`);
    if (tbCrumbs.labels.length !== tbCrumbs.depth || tbCrumbs.depth < 1) {
      throw new Error(`标题栏面包屑未同步层级路径：${JSON.stringify(tbCrumbs)}`);
    }
    await evalJs("document.querySelector('#titlebar .tb-crumb')?.click()");
    await waitFor("document.querySelectorAll('.lw').length === 1", 5000);
    const afterCrumb = await evalJs("document.querySelectorAll('.lw').length");
    if (afterCrumb !== 1) throw new Error(`标题栏面包屑回退失败：${afterCrumb}`);
    // 重新进入会话层，保证后续断言环境一致
    await click('.lw.active .as-card');
    await waitFor("document.querySelectorAll('.lw').length === 2 && document.querySelector('.lw.active .as-head .as-head-title')", 12000);
    await sleep(500);
    await shot('09-topic-session-window');

    // 返回退一层，Esc 关根层；关闭语义清晰且焦点归还
    await click('.lw.active .lw-back');
    await waitFor("document.querySelectorAll('.lw').length === 1", 5000);
    const afterBack = await evalJs("document.querySelectorAll('.lw').length");
    if (afterBack !== 1) throw new Error(`返回未退回单元层：${afterBack}`);
    const escaped = await evalJs(`(() => {
      const lw = document.querySelector('.lw.active');
      lw.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
      return document.querySelectorAll('.lw').length === 0;
    })()`);
    if (!escaped) throw new Error('Esc 未关闭根层小窗口');

    await clickTab('交付');
    await sleep(1200);
    const filesUi = await evalJs(`(() => {
      const view = document.getElementById('view');
      const text = view ? view.innerText || '' : '';
      return { codeChange: text.includes('code_change'), readyPill: text.includes('评分卡 ready') };
    })()`);
    if (filesUi.codeChange || filesUi.readyPill) throw new Error(`交付页仍暴露原始枚举：${JSON.stringify(filesUi)}`);
    const fileClicked = await evalJs(`(() => { const row = document.querySelector('.file-row'); if (!row) return false; row.click(); return true; })()`);
    if (fileClicked) await sleep(900);
    const topicFileHead = await evalJs(`(() => {
      const head = document.querySelector('.file-preview-head');
      const rows = [...document.querySelectorAll('.file-row')].map((r) => (r.textContent || '').trim());
      return { head: head ? (head.textContent || '').trim() : '', rawDirInRows: rows.filter((r) => r.includes('files/units/')).length };
    })()`);
    if (topicFileHead.head && topicFileHead.head.includes('files/units/')) throw new Error(`文件预览头仍暴露存储哈希路径：${topicFileHead.head}`);
    if (topicFileHead.rawDirInRows) throw new Error(`文件列表仍显示存储哈希目录（${topicFileHead.rawDirInRows} 行）`);
    await shot('10-topic-files');

    await clickTab('时间线');
    await sleep(600);
    const timelineUi = await evalJs(`(() => ({
      titles: [...document.querySelectorAll('.timeline-title')].map((el) => (el.textContent || '').trim()),
      details: [...document.querySelectorAll('.timeline-detail')].map((el) => (el.textContent || '').trim()),
    }))()`);
    if (timelineUi.titles.some((t) => /^[a-z0-9_]+(\.[a-z0-9_]+)+$/i.test(t))) {
      throw new Error(`时间线仍显示原始事件名：${timelineUi.titles.join(' / ')}`);
    }
    if (timelineUi.details.some((t) => /[a-z_]+=|empty_commands/.test(t))) {
      throw new Error(`时间线原始键值未翻译：${timelineUi.details.join(' / ')}`);
    }
    await shot('11-topic-timeline');
  }

  console.log('— 交付物 / 投递回执');
  await click('[data-view="deliveries"]');
  await waitFor("document.querySelector('.delivery-row') || document.querySelector('.empty')");
  await sleep(700);
  await assertCleanUi('交付物');
  await shot('12-deliveries');
  const deliveryFile = await evalJs(`(() => { const row = document.querySelector('.file-row'); if (!row) return false; row.click(); return true; })()`);
  if (deliveryFile) await sleep(900);
  const deliveryUi = await evalJs(`(() => {
    const head = document.querySelector('.file-preview-head');
    const rows = [...document.querySelectorAll('.file-row')].map((r) => (r.textContent || '').trim());
    return { head: head ? (head.textContent || '').trim() : '', rawDirInRows: rows.filter((r) => r.includes('files/units/')).length };
  })()`);
  if (deliveryUi.head.includes('files/units/')) throw new Error(`交付预览头仍暴露存储哈希路径：${deliveryUi.head}`);
  if (deliveryUi.rawDirInRows) throw new Error(`交付文件列表仍显示存储哈希目录（${deliveryUi.rawDirInRows} 行）`);
  await shot('12b-delivery-preview');
  // 同一套层级小窗口引擎在「交付物」场景的复用：交付包 → 文件清单 → 文件内容
  const lwBtn = await evalJs(`(() => {
    const b = [...document.querySelectorAll('#view button')].find((x) => (x.textContent || '').includes('层级展开'));
    if (!b) return false;
    b.click();
    return true;
  })()`);
  if (lwBtn) {
    await waitFor("document.querySelectorAll('.lw').length === 1 && document.querySelector('.lw.active .lw-unit-row')", 8000);
    await click('.lw.active .lw-unit-row');
    await waitFor("document.querySelectorAll('.lw').length === 2 && document.querySelector('.lw.active .lw-unit-row')", 8000);
    await click('.lw.active .lw-unit-row');
    await waitFor("document.querySelectorAll('.lw').length === 3", 8000);
    const dChain = await evalJs(`(() => {
      const stack = [...document.querySelectorAll('.lw')];
      return {
        depth: stack.length,
        crumbs: stack[2].querySelectorAll('.lw-crumbs .lw-crumb').length,
        nested: !!stack[0].querySelector('.lw-body > .lw') && !!stack[1].querySelector('.lw-body > .lw'),
      };
    })()`);
    if (dChain.depth !== 3 || dChain.crumbs !== 3 || !dChain.nested) {
      throw new Error(`交付物层级小窗口复用失败：${JSON.stringify(dChain)}`);
    }
    await sleep(900);
    await assertVisualDensity('交付层级小窗口', '.lw.active', 3);
    await shot('12d-delivery-layers');
    await click('.lw.active .lw-close');
    await waitFor("document.querySelectorAll('.lw').length === 2", 5000);
    await evalJs("document.querySelector('.lw.active .lw-close')?.click(); document.querySelector('.lw.active .lw-close')?.click()");
    await waitFor("document.querySelectorAll('.lw').length === 0", 5000);
  }
  await clickTab('投递回执');
  await sleep(700);
  const outboxUi = await evalJs(`(() => {
    const view = document.getElementById('view');
    const text = view ? view.innerText || '' : '';
    return { pending: text.includes('待投递'), rawCounts: /待投递 pending|口径：/.test(text) };
  })()`);
  if (!outboxUi.pending || outboxUi.rawCounts) throw new Error(`投递回执文案未精简：${JSON.stringify(outboxUi)}`);
  await shot('12c-outbox');

  console.log('— 执行者');
  await click('[data-view="agents"]');
  await waitFor("document.querySelector('.agent-card') || document.querySelector('.empty')");
  await sleep(600);
  await assertCleanUi('执行者');
  const agentsUi = await evalJs(`(() => {
    const text = (document.getElementById('view') || {}).innerText || '';
    return { rawBackend: text.includes('agent-cli'), rawType: /· cli\b/.test(text) };
  })()`);
  if (agentsUi.rawBackend || agentsUi.rawType) throw new Error(`执行者页仍有内部后端词：${JSON.stringify(agentsUi)}`);
  await shot('13-agents');

  console.log('— 实时');
  await click('[data-view="live"]');
  await waitFor("document.querySelector('.flow-svg') || document.querySelector('.empty')", 12000);
  await sleep(600);
  await assertCleanUi('实时');
  const liveUi = await evalJs(`(() => ({
    names: [...document.querySelectorAll('#view .agent-name, #view .flow-who')].map((el) => (el.textContent || '').trim()),
    events: [...document.querySelectorAll('#view .event-name')].map((el) => (el.textContent || '').trim()),
    extras: [...document.querySelectorAll('#view .event-extra')].map((el) => (el.textContent || '').trim()),
  }))()`);
  if (liveUi.names.some((n) => ['human', 'bridge'].includes(n))) throw new Error(`实时页仍显示英文节点名：${liveUi.names.join(' / ')}`);
  if (liveUi.events.some((n) => /^[a-z0-9_]+(\.[a-z0-9_]+)+$/i.test(n))) throw new Error(`实时事件仍显示原始事件名：${liveUi.events.join(' / ')}`);
  if (liveUi.extras.some((n) => /(?:task_type|quality_status|quad_unit|code_change|empty_commands)/.test(n))) {
    throw new Error(`实时事件附加字段仍暴露原始枚举：${liveUi.extras.join(' / ')}`);
  }
  const liveDup = await evalJs(`(() => {
    const bad = [];
    for (const card of document.querySelectorAll('#view .live-agent')) {
      const name = ((card.querySelector('.agent-name') || {}).textContent || '').trim();
      const role = ((card.querySelector('.small.faint') || {}).textContent || '').trim();
      if (name && role && name === role) bad.push(name);
    }
    return bad;
  })()`);
  if (liveDup.length) throw new Error(`实时活动卡重复显示名称与角色：${liveDup.join(' / ')}`);
  const liveBox = await evalJs(`(() => {
    const svg = document.querySelector('.flow-svg');
    if (!svg) return { ok: true, noSvg: true };
    const r = svg.getBoundingClientRect();
    return { height: Math.round(r.height), ratio: r.height / Math.max(1, r.width) };
  })()`);
  if (!liveBox.noSvg && liveBox.ratio > 0.7) throw new Error(`消息拓扑画布仍有大片空白：${JSON.stringify(liveBox)}`);
  await shot('14-live');

  console.log('— 诊断');
  await click('[data-view="diagnostics"]');
  await waitFor("document.querySelector('.diag-verdict')", 20000);
  await sleep(700);
  await assertCleanUi('诊断', { checkApis: false });
  await assertVisualDensity('诊断', '#view', 8);
  await shot('15-diagnostics');

  console.log('— 设置');
  await click('[data-view="settings"]');
  await waitFor("document.querySelector('.setting-row')", 12000);
  await sleep(700);
  await assertCleanUi('设置');
  const settingsUi = await evalJs(`(() => {
    const groups = [...document.querySelectorAll('details.sys-group')];
    return {
      groups: groups.length,
      openBefore: groups.filter((d) => d.open).length,
      presets: [...document.querySelectorAll('.chip-btn')].map((b) => (b.textContent || '').trim()),
      visiblePaths: [...document.querySelectorAll('.setting-row .setting-path, .setting-row .setting-help')].length,
    };
  })()`);
  if (!settingsUi.groups || settingsUi.openBefore) throw new Error(`高级参数应默认折叠：${JSON.stringify(settingsUi)}`);
  if (!settingsUi.presets.some((p) => /不限量|均衡|省额度/.test(p))) throw new Error(`预设未中文化：${settingsUi.presets.join(' / ')}`);
  if (settingsUi.visiblePaths) throw new Error('设置行仍直接展示路径/长说明');
  const settingsNav = await evalJs(`(() => {
    const active = [...document.querySelectorAll('.settings-nav button.on')].map((b) => (b.textContent || '').trim());
    const text = (document.getElementById('view') || {}).innerText || '';
    const nav = document.querySelector('.settings-nav');
    const current = nav ? [...nav.querySelectorAll('button[aria-current]')].map((b) => (b.textContent || '').trim()) : [];
    const switches = [...document.querySelectorAll('#view [role="switch"]')];
    const group = document.querySelector('#view .seg[role="group"]');
    const segPressed = [...document.querySelectorAll('#view .seg button[aria-pressed]')].length;
    return {
      active,
      rawPlatform: /darwin|win32|arm64|x64/.test(text),
      navTag: nav ? nav.tagName : '',
      current,
      switchCount: switches.length,
      switchNamed: switches.every((s) => (s.getAttribute('aria-label') || '').trim() && s.getAttribute('aria-checked') === 'true' || s.getAttribute('aria-checked') === 'false'),
      groupLabel: group ? group.getAttribute('aria-label') : '',
      segPressed,
    };
  })()`);
  if (settingsNav.active.length !== 1 || settingsNav.active[0] !== '桌面端偏好') throw new Error(`设置导航未高亮当前分组：${JSON.stringify(settingsNav)}`);
  if (settingsNav.rawPlatform) throw new Error('设置页仍显示原始平台标识');
  if (settingsNav.navTag !== 'NAV' || settingsNav.current.length !== 1 || !settingsNav.switchNamed || !settingsNav.groupLabel || settingsNav.segPressed !== 3) {
    throw new Error(`设置页控件缺少规范语义：${JSON.stringify(settingsNav)}`);
  }
  await shot('16-settings');
  // 展开第一组高级参数：以 details.open 为权威状态并做稳定性等待。
  // 轮询重绘可能恰好在点击瞬间重建 DOM，故允许有限次重试；不再用固定 sleep
  // 后一次性读取几何高度（关闭的 details 内容在某些 CSS 下仍可能有几何尺寸）。
  let advancedUi = null;
  for (let attempt = 0; attempt < 5; attempt++) {
    await evalJs(`(() => {
      const d = document.querySelector('details.sys-group');
      if (d && !d.open) d.querySelector('summary')?.click();
      return true;
    })()`);
    const opened = await waitFor(
      "(() => { const d = document.querySelector('details.sys-group'); return Boolean(d && d.open); })()",
      2000,
    );
    if (opened) {
      // 跨一次轮询周期的稳定等待：确认重绘/状态同步后展开没有被重置。
      await sleep(450);
      advancedUi = await evalJs(`(() => {
        const first = document.querySelector('details.sys-group');
        const row = first ? first.querySelector('.setting-row') : null;
        const visible = Boolean(row && (
          (typeof row.checkVisibility === 'function' ? row.checkVisibility() : row.offsetParent !== null)
          && row.getBoundingClientRect().height > 0
        ));
        return {
          open: Boolean(first && first.open),
          rowCount: first ? first.querySelectorAll('.setting-row').length : 0,
          rowVisible: visible,
          summaryText: (first && first.querySelector('summary .section-title')?.textContent || '').trim(),
        };
      })()`);
      if (advancedUi.open && advancedUi.rowVisible && advancedUi.rowCount > 0) break;
    }
    await sleep(200);
  }
  if (!advancedUi || !advancedUi.open || !advancedUi.rowVisible || !advancedUi.rowCount) {
    throw new Error(`展开高级参数失败：${JSON.stringify(advancedUi)}`);
  }
  await shot('16b-settings-advanced');

  console.log('— 新建任务 / 命令面板');
  await evalJs("(() => { const b = document.querySelector('.tb-new'); b.focus(); b.click(); })()");
  await sleep(450);
  const composerUi = await evalJs(`(() => {
    const modal = document.querySelector('.modal, .composer');
    const text = modal ? modal.innerText || '' : '';
    return {
      tips: document.querySelectorAll('.composer-tip').length,
      label: (document.querySelector('.field-label') || {}).textContent || '',
      text,
    };
  })()`);
  if (composerUi.tips) throw new Error('新建任务弹窗仍保留提示 chip（.composer-tip）');
  if (!/任务目标/.test(composerUi.label)) throw new Error(`新建任务字段名未简化：${composerUi.label}`);
  const modalUi = await evalJs(`(() => {
    const dialog = document.querySelector('.modal-card[role="dialog"]');
    const title = dialog ? dialog.querySelector('.modal-title') : null;
    const focusables = dialog ? [...dialog.querySelectorAll('button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])')].filter((el) => el.getClientRects().length) : [];
    const last = focusables[focusables.length - 1];
    if (last) {
      last.focus();
      last.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
    }
    const wrapped = focusables.length > 0 && document.activeElement === focusables[0];
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'n', metaKey: true, bubbles: true, cancelable: true }));
    return {
      dialog: Boolean(dialog),
      modal: dialog ? dialog.getAttribute('aria-modal') : '',
      labelled: Boolean(dialog && (dialog.getAttribute('aria-label') || dialog.getAttribute('aria-labelledby') === (title && title.id))),
      focusInside: Boolean(dialog && dialog.contains(document.activeElement)),
      wrapped,
      inert: Boolean(document.getElementById('app').inert),
      modals: document.querySelectorAll('.modal-scrim').length,
    };
  })()`);
  if (!modalUi.dialog || modalUi.modal !== 'true' || !modalUi.labelled || !modalUi.focusInside || !modalUi.wrapped || !modalUi.inert || modalUi.modals !== 1) {
    throw new Error(`新建任务弹窗不符合模态无障碍规范：${JSON.stringify(modalUi)}`);
  }
  await shot('17-composer');
  await evalJs(`(() => {
    const active = document.activeElement || document.body;
    active.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
  })()`);
  await sleep(250);
  const modalAfter = await evalJs(`(() => ({
    modals: document.querySelectorAll('.modal-scrim').length,
    inert: Boolean(document.getElementById('app').inert),
    returned: document.activeElement === document.querySelector('.tb-new'),
  }))()`);
  if (modalAfter.modals || modalAfter.inert || !modalAfter.returned) {
    throw new Error(`Esc 关闭弹窗后未归还焦点或背景仍 inert：${JSON.stringify(modalAfter)}`);
  }

  await evalJs("(() => { const b = document.querySelector('.tb-btn[title*=\"搜索\"]'); b.focus(); b.click(); })()");
  await sleep(450);
  const paletteUi = await evalJs(`(() => {
    const input = document.querySelector('.palette-input');
    const before = input ? input.getAttribute('aria-activedescendant') : '';
    if (input) input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true, cancelable: true }));
    const after = input ? input.getAttribute('aria-activedescendant') : '';
    const options = [...document.querySelectorAll('[role="option"]')];
    const list = document.getElementById('palette-list');
    return {
      debug: {
        value: input ? input.value : null,
        listChildren: list ? list.childElementCount : -1,
        listText: list ? (list.innerText || '').slice(0, 120) : '',
        items: document.querySelectorAll('.palette-item').length,
      },
      role: input ? input.getAttribute('role') : '',
      expanded: input ? input.getAttribute('aria-expanded') : '',
      controls: Boolean(input && list && input.getAttribute('aria-controls') === list.id && list.getAttribute('role') === 'listbox'),
      optionCount: options.length,
      selected: options.filter((o) => o.getAttribute('aria-selected') === 'true').length,
      activeMoved: Boolean(before && after && before !== after && input.getAttribute('aria-activedescendant') === after),
      optionIdExists: Boolean(after && document.getElementById(after)),
    };
  })()`);
  if (paletteUi.role !== 'combobox' || paletteUi.expanded !== 'true' || !paletteUi.controls || paletteUi.optionCount < 2 || paletteUi.selected !== 1 || !paletteUi.activeMoved || !paletteUi.optionIdExists) {
    throw new Error(`命令面板不符合 combobox/listbox 规范：${JSON.stringify(paletteUi)}`);
  }
  // 面板升级：? 进快捷键速查、子序列模糊匹配、最近使用置顶
  await evalJs(`(() => {
    const input = document.querySelector('.palette-input');
    input.value = '?';
    input.dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  await sleep(200);
  const keysUi = await evalJs(`(() => ({
    groups: [...document.querySelectorAll('.palette-group')].map((g) => (g.textContent || '').trim()),
    items: document.querySelectorAll('[role="option"]').length,
  }))()`);
  if (keysUi.groups.length !== 1 || keysUi.groups[0] !== '快捷键' || keysUi.items < 5) {
    throw new Error(`? 未进入快捷键速查：${JSON.stringify(keysUi)}`);
  }
  await evalJs(`(() => {
    const input = document.querySelector('.palette-input');
    input.value = '驾舱';
    input.dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  await sleep(200);
  const fuzzyUi = await evalJs(`(() => {
    const first = document.querySelector('[role="option"]');
    return { label: first ? (first.querySelector('.ellipsis') || first).textContent.trim() : '' };
  })()`);
  if (fuzzyUi.label !== '驾驶舱') throw new Error(`子序列模糊匹配失败：${JSON.stringify(fuzzyUi)}`);
  await evalJs("(() => { const el = document.querySelector('[role=\"option\"]'); if (el) el.click(); })()");
  await sleep(600);
  await evalJs("(() => { const b = document.querySelector('.tb-btn[title*=\"搜索\"]'); if (!b) throw new Error('no search btn'); b.click(); })()");
  await sleep(400);
  const recentUi = await evalJs(`(() => ({
    firstGroup: (document.querySelector('.palette-group') || {}).textContent || '',
  }))()`);
  if (recentUi.firstGroup !== '最近使用') throw new Error(`最近使用未置顶：${JSON.stringify(recentUi)}`);
  await evalJs("document.querySelector('.palette-input')?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))");
  await sleep(250);
  await shot('18-palette');
  await evalJs("document.querySelector('.palette-input')?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))");
  await sleep(250);
  const paletteClosed = await evalJs(`(() => ({
    modals: document.querySelectorAll('.modal-scrim').length,
    // 触发按钮可能因面板动作切换视图而重建：退而要求焦点回到主视图容器
    onTrigger: document.activeElement === document.querySelector('.tb-btn[title*="搜索"]'),
    onView: document.activeElement === document.getElementById('view'),
  }))()`);
  if (paletteClosed.modals || (!paletteClosed.onTrigger && !paletteClosed.onView)) {
    throw new Error(`关闭命令面板后焦点未归还：${JSON.stringify(paletteClosed)}`);
  }

  console.log('— 真实拓扑图组件（合成数据回归）');
  const demoData = {
    tree: {
      id: 'root', kind: 'topic', title: 'demo-project', sub: '运行中 · P1 · human', state: 'current',
      session_keys: ['k1'], event_prefixes: [], children: [
        { id: 'agent:discovery', kind: 'agent', role: 'explorer', title: '探索者 · 现状调查', sub: '发现 12 文件 · 3 轮', state: 'done', session_keys: ['s1', 's2'], children: [], reviews: [] },
        {
          id: 'agent:planner', kind: 'agent', role: 'planner', title: '规划者 · 任务分解', sub: '4 个工作流 · 2 轮', state: 'done',
          session_keys: ['s3', 's4'], reviews: [],
          children: [
            { id: 'ws:t1', kind: 'workstream', title: '实现 textstat.py', sub: '写集 textstat.py', state: 'done', verify_commands: ['python3 -m unittest -v'], session_keys: ['s5'], children: [], reviews: [] },
            {
              id: 'ws:t2', kind: 'workstream', title: '实现 filetree.py', sub: '写集 filetree.py', state: 'current',
              verify_commands: ['python3 -m unittest -v'], session_keys: ['s6', 's7'], reviews: [],
              children: [{ id: 'rv-e1', kind: 'agent', role: 'checker', title: 'E1 审查', sub: '审查 1 轮 · 等待', state: 'warn', session_keys: ['ck2'], children: [], reviews: [] }],
            },
            { id: 'ws:t3', kind: 'workstream', title: 'CLI 与集成测试', sub: '写集 cli.py test_cli.py', state: 'pending', verify_commands: ['python3 -m unittest -v'], session_keys: ['s8'], children: [], reviews: [] },
            { id: 'ws:t4', kind: 'workstream', title: '文档与验收证据', sub: '写集 README.md evidence.json', state: 'bad', session_keys: ['s9'], children: [], reviews: [] },
          ],
        },
        { id: 'agent:assembler', kind: 'agent', role: 'assembler', title: '汇总者 · 整合交付', sub: '等待执行完成', state: 'pending', session_keys: ['s10'], children: [], reviews: [] },
        { id: 'rv-c1', kind: 'agent', role: 'checker', title: 'C1 计划检查', sub: '审查 2 轮 · 接受', state: 'done', session_keys: ['ck1'], children: [], reviews: [] },
      ],
    },
    edges: [
      { id: 'e1', src: 'agent:discovery', dst: 'agent:planner', kind: 'flow', label: '通过' },
      { id: 'e2', src: 'ws:t1', dst: 'agent:assembler', kind: 'flow', label: '汇总' },
      { id: 'e3', src: 'agent:planner', dst: 'ws:t3', kind: 'flow', label: '派发' },
      { id: 'e4', src: 'ws:t1', dst: 'ws:t2', kind: 'dependency', label: '依赖' },
      { id: 'e5', src: 'ws:t2', dst: 'ws:t4', kind: 'rework', label: '返工' },
    ],
    child_units: [], reference: [], sessions: [], reviews: [], interventions: [],
  };
  const demoResult = await evalJs(`(async () => {
    try {
      const m = await import('mte://app/components/topology-graph.js');
      const host = document.createElement('div');
      host.id = 'smoke-topo-host';
      host.style.cssText = 'position:fixed;inset:56px 24px 34px 24px;z-index:9999;background:var(--bg);padding:14px;overflow:auto;border:1px solid var(--line);border-radius:10px';
      document.body.appendChild(host);
      const g = new m.TopologyGraph(host, {
        onSelectNode: (n) => window.__smokeTopoPick = n.id,
        onSelectEdge: (e) => window.__smokeTopoPick = e.id,
      });
      g.setData(${JSON.stringify(demoData)});
      await new Promise((r) => setTimeout(r, 500));
      g.select('node', 'agent:planner');
      return { nodes: host.querySelectorAll('.pt-node').length, edges: host.querySelectorAll('.pt-edge').length, chips: host.querySelectorAll('.pt-chip').length };
    } catch (e) { return { error: String(e && e.stack || e) }; }
  })()`);
  console.log(`  拓扑图组件：${JSON.stringify(demoResult)}`);
  if (!demoResult || demoResult.error || !demoResult.nodes) {
    errors.push(`topology demo failed: ${JSON.stringify(demoResult)}`);
  }
  await sleep(300);
  await shot('18b-topology-demo');
  await evalJs("document.getElementById('smoke-topo-host')?.remove()");
  await sleep(200);

  console.log('— 浅色主题');
  await evalJs("window.mte.app.setSetting('theme', 'light')");
  await sleep(600);
  await click('[data-view="cockpit"]');
  await waitFor("document.querySelector('.verdict-hero')");
  await sleep(600);
  await shot('19-light-cockpit');
  await click('[data-view="projects"]');
  await waitFor("document.querySelector('.ut-node')", 12000);
  await sleep(700);
  await shot('20-light-projects');
  const restoreTheme = JSON.stringify(prevTheme || 'system');
  await evalJs(`window.mte.app.setSetting('theme', ${restoreTheme})`);
  await sleep(300);

  // ── 资源生命周期回归：多轮全视图往返 + 弹窗/toast，定时器/监听/作用域/缓存不得累积 ──
  console.log('— 资源生命周期回归（反复切视图）');
  const lifecycle = await evalJs(`(async () => {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const dom = await import('mte://app/dom.js');
    const overlay = await import('mte://app/overlay.js');
    const views = ['cockpit', 'projects', 'topics', 'deliveries', 'agents', 'live', 'diagnostics', 'settings'];
    const nav = async (v) => {
      const btn = document.querySelector('[data-view="' + v + '"]');
      if (btn) btn.click();
      await sleep(320);
    };
    const gc = () => { try { if (window.gc) window.gc(); } catch (e) {} };
    for (let round = 0; round < 2; round++) {
      for (const v of views) await nav(v);
    }
    await nav('cockpit');
    await sleep(700);
    gc();
    const nodesA = document.getElementsByTagName('*').length;
    const heapA = (performance.memory && performance.memory.usedJSHeapSize) || 0;
    // 再来一轮，比较 DOM 节点是否随往返线性增长（允许少量动态数据波动）。
    for (const v of views) await nav(v);
    await nav('cockpit');
    await sleep(700);
    gc();
    const nodesB = document.getElementsByTagName('*').length;
    const heapB = (performance.memory && performance.memory.usedJSHeapSize) || 0;

    // toast 并发上限：连续触发 12 条，DOM 中最多保留 MAX_TOASTS(4) 条。
    for (let i = 0; i < 12; i++) overlay.toast('lifecycle-' + i, 'info', 60000);
    await sleep(50);
    const toastCount = document.querySelectorAll('#toasts .toast').length;

    // 有界 LRU：超过容量后最旧项被淘汰。
    const lru = dom.createLru(3);
    lru.set('a', 1); lru.set('b', 2); lru.set('c', 3); lru.set('d', 4);
    const lruSize = lru.size;
    const lruEvicted = !lru.has('a') && lru.has('d');

    const stats = dom.lifecycleStats();
    return {
      stats,
      nodesA, nodesB, heapA, heapB,
      toastCount, lruSize, lruEvicted,
      graphLeft: document.querySelectorAll('.graph-viewport').length,
      modalLeft: document.querySelectorAll('.modal-scrim').length,
    };
  })()`);
  console.log(`  生命周期：${JSON.stringify(lifecycle)}`);
  // 离开 projects 后不应残留图视口；弹窗应已关闭。
  if (lifecycle.graphLeft !== 0) {
    errors.push(`切走项目视图后仍有 ${lifecycle.graphLeft} 个图视口残留（Observer/监听泄漏）`);
  }
  if (lifecycle.modalLeft !== 0) {
    errors.push(`生命周期往返后仍有 ${lifecycle.modalLeft} 个模态未关闭`);
  }
  // 应用常驻作用域 1 个 + 当前 cockpit 视图 1 个；其余视图必须已 dispose。
  if (lifecycle.stats.scopes !== 2) {
    errors.push(`视图作用域未释放：期望 2（app+cockpit），实际 ${lifecycle.stats.scopes}`);
  }
  if (lifecycle.stats.listeners > 3) {
    errors.push(`全局监听器累积：${lifecycle.stats.listeners}（期望 ≤3）`);
  }
  if (lifecycle.stats.timers > 2) {
    errors.push(`定时器累积：${lifecycle.stats.timers}（期望 ≤2）`);
  }
  if (lifecycle.toastCount > 4) {
    errors.push(`toast 未限流：${lifecycle.toastCount} 条（期望 ≤4）`);
  }
  if (lifecycle.lruSize !== 3 || !lifecycle.lruEvicted) {
    errors.push(`LRU 缓存淘汰异常：size=${lifecycle.lruSize}, evicted=${lifecycle.lruEvicted}`);
  }
  if (lifecycle.nodesB > lifecycle.nodesA * 1.3 + 400) {
    errors.push(`多轮切换后 DOM 节点疑似线性增长：${lifecycle.nodesA} → ${lifecycle.nodesB}`);
  }
  await shot('21-lifecycle-cockpit');

  const finalText = await evalJs("document.body.innerText.slice(0, 600)");
  if (errors.length) {
    console.error(`\n渲染错误 ${errors.length} 条：`);
    for (const err of errors.slice(0, 20)) console.error('  ✗', err);
    process.exitCode = 1;
  } else {
    console.log(`\n✓ 全部视图渲染完成，无渲染错误。截图在 ${OUT}`);
  }
  void finalText;
}

let exited = false;
try {
  await main();
} catch (err) {
  console.error(`\nsmoke 失败：${err.message}`);
  if (ws) {
    const diag = await evalJs(`(() => ({
      boot: (document.getElementById('boot') || {}).innerText || '',
      bootClass: (document.getElementById('boot') || {}).className || '',
      view: (document.getElementById('view') || {}).innerText || '',
      cards: document.querySelectorAll('.card, .verdict-hero, .detail-head').length,
      titlebar: (document.getElementById('titlebar') || {}).innerText || '',
      lwTitles: [...document.querySelectorAll('.lw .lw-title')].map((t) => (t.textContent || '').trim()),
      tabsOn: [...document.querySelectorAll('.tabs .tab.on')].map((t) => (t.textContent || '').trim()),
      inspCount: document.querySelectorAll('.inspector-title').length,
      utNodes: document.querySelectorAll('.ut-node').length,
      graphShells: document.querySelectorAll('.graph-shell').length,
    }))()`).catch((e) => ({ evalError: e.message }));
    console.error('现场诊断：', JSON.stringify(diag).slice(0, 1600));
  }
  if (errors.length) {
    console.error('此前捕获的渲染错误：');
    for (const e of errors.slice(0, 10)) console.error('  ✗', e);
  }
  process.exitCode = 1;
} finally {
  exited = true;
  try {
    if (ws) ws.close();
  } catch {
    // ignore
  }
  if (!KEEP) {
    try {
      child.kill('SIGTERM');
    } catch {
      // ignore
    }
    setTimeout(() => {
      try {
        child.kill('SIGKILL');
      } catch {
        // ignore
      }
      logStream.end();
      process.exit(process.exitCode || 0);
    }, 900);
  }
}
void exited;
