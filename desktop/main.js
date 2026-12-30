'use strict';

const {
  app, BrowserWindow, Menu, Tray, Notification, dialog, ipcMain, nativeTheme,
  shell, clipboard, screen, protocol, net, session, nativeImage,
} = require('electron');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { pathToFileURL } = require('node:url');

const { Settings } = require('./src/settings');
const { Backend, terminateProcessTree } = require('./src/backend');
const { request } = require('./src/api');

const APP_NAME = 'Make Things Easy';
const isMac = process.platform === 'darwin';
const LOG_MAX_BYTES = 1024 * 1024;
const LOG_KEEP_COUNT = 3;
const MAX_SEEN_ATTENTION = 500;
const SHUTDOWN_HARD_TIMEOUT_MS = 2600;

app.setName(APP_NAME);

function configureIsolatedUserData() {
  const isolatedDir = (process.env.MTE_USER_DATA_DIR || '').trim();
  if (!isolatedDir) return;
  const userData = path.resolve(isolatedDir);
  app.setPath('userData', userData);
  // Chromium session/cache 与应用日志也留在隔离目录；必须早于单实例锁和 ready。
  for (const [name, subdir] of [['sessionData', 'session'], ['logs', 'logs']]) {
    try {
      app.setPath(name, path.join(userData, subdir));
    } catch {
      // 个别平台不支持该路径名时，userData 仍已隔离；应用自有日志会兜底建目录。
    }
  }
}
configureIsolatedUserData();

protocol.registerSchemesAsPrivileged([
  {
    scheme: 'mte',
    privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
  },
]);

let mainWindow = null;
let tray = null;
let settings = null;
let backend = null;
let saveBoundsTimer = null;
let shutdownStarted = false;
let shutdownPromise = null;
let shutdownReason = '';
let rendererCrashCount = 0;
let summaryState = { needsYou: 0, running: 0, failed: 0, verdict: '', attention: [] };
const seenAttention = new Set();
const activeNotifications = new Set();
const activeFlowChildren = new Set();
const logBytes = new Map();
let attentionSeeded = false;

const RENDERER_DIR = path.join(__dirname, 'renderer');
const ASSETS_DIR = path.join(__dirname, 'assets');
const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.json': 'application/json; charset=utf-8',
  '.woff2': 'font/woff2',
  '.txt': 'text/plain; charset=utf-8',
};

function dataRoots() {
  const home = process.env.AGENT_STACK_HOME || os.homedir();
  return {
    home,
    topics: path.join(home, 'topics'),
    deliverables: path.join(home, 'deliverables'),
    outbox: path.join(home, 'delivery-outbox'),
    life: path.join(home, 'life'),
  };
}

function safeName(value) {
  return typeof value === 'string' && /^[A-Za-z0-9._-]+$/.test(value) && value !== '.' && value !== '..';
}

function repoPath() {
  return backend ? backend.state.repo : '';
}

function isInside(base, target) {
  if (!base || !target) return false;
  const rel = path.relative(path.resolve(base), path.resolve(target));
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

function resolveTarget({ kind, name, rel }) {
  const roots = dataRoots();
  const repo = repoPath();
  let target = '';
  if (kind === 'repo') target = repo;
  else if (kind === 'home') target = roots.home;
  else if (kind === 'topics') target = roots.topics;
  else if (kind === 'life') target = roots.life;
  else if (kind === 'deliverables') target = roots.deliverables;
  else if (kind === 'outbox') target = roots.outbox;
  else if (kind === 'topic' && safeName(name)) target = path.join(roots.topics, name, 'workspace');
  else if (kind === 'topic-dir' && safeName(name)) target = path.join(roots.topics, name);
  else if (kind === 'deliverable' && safeName(name)) target = path.join(roots.deliverables, name);
  else if (kind === 'deliverable-file' && safeName(name) && typeof rel === 'string') {
    const base = path.join(roots.deliverables, name);
    const full = path.resolve(base, rel);
    if (isInside(base, full)) target = full;
  } else if (kind === 'topic-file' && safeName(name) && typeof rel === 'string') {
    const base = path.join(roots.topics, name, 'workspace');
    const full = path.resolve(base, rel);
    if (isInside(base, full)) target = full;
  } else if (kind === 'path' && typeof rel === 'string') {
    const full = path.resolve(roots.home, rel);
    const allowed = [roots.topics, roots.deliverables, roots.outbox, repo].filter(Boolean);
    if (allowed.some((base) => isInside(base, full))) target = full;
  }
  return target;
}

// ── IPC ────────────────────────────────────────────────────────────

function registerIpc() {
  ipcMain.handle('api:request', async (_evt, payload) => {
    const { method = 'GET', path: reqPath, body } = payload || {};
    if (!backend || backend.state.phase !== 'ready') {
      return { ok: false, status: 0, data: null, error: '本机控制面尚未就绪' };
    }
    if (method !== 'GET' && method !== 'POST') {
      return { ok: false, status: 0, data: null, error: '不支持的请求方法' };
    }
    return request({
      baseUrl: backend.baseUrl(),
      token: backend.token(),
      method,
      path: reqPath,
      body: method === 'POST' ? body : undefined,
    });
  });

  ipcMain.handle('app:info', () => ({
    name: APP_NAME,
    version: app.getVersion(),
    platform: process.platform,
    arch: process.arch,
    repo: repoPath(),
    roots: dataRoots(),
    backend: backend.describe(),
    backendLog: backend.logTail(30),
    settings: settings.all(),
    theme: { dark: nativeTheme.shouldUseDarkColors, source: nativeTheme.themeSource },
  }));

  ipcMain.handle('app:pick-repo', async () => {
    const picked = await dialog.showOpenDialog(mainWindow, {
      title: '选择 agent-stack 仓库目录',
      buttonLabel: '选择',
      properties: ['openDirectory', 'createDirectory'],
      defaultPath: repoPath() || os.homedir(),
    });
    if (picked.canceled || !picked.filePaths.length) return { ok: false, canceled: true };
    const dir = picked.filePaths[0];
    if (!backend.setRepo(dir)) {
      return { ok: false, error: '该目录不是 agent-stack 仓库（缺 scripts/agent-dashboard.py 或 config/frozen.json）' };
    }
    await backend.restart();
    return { ok: true, repo: dir };
  });

  ipcMain.handle('app:restart-backend', async () => {
    await backend.restart();
    return backend.describe();
  });

  ipcMain.handle('app:reveal', async (_evt, payload) => {
    const target = resolveTarget(payload || {});
    if (!target || !fs.existsSync(target)) return { ok: false, error: '路径不存在' };
    let stat;
    try {
      stat = fs.statSync(target);
    } catch {
      return { ok: false, error: '路径不可读' };
    }
    if (stat.isDirectory()) {
      const err = await shell.openPath(target);
      return err ? { ok: false, error: err } : { ok: true, path: target };
    }
    shell.showItemInFolder(target);
    return { ok: true, path: target };
  });

  ipcMain.handle('app:open-path', async (_evt, payload) => {
    const target = resolveTarget(payload || {});
    if (!target || !fs.existsSync(target)) return { ok: false, error: '路径不存在' };
    const err = await shell.openPath(target);
    return err ? { ok: false, error: err } : { ok: true, path: target };
  });

  ipcMain.handle('app:open-external', async (_evt, payload) => {
    const raw = String((payload || {}).url || '');
    let parsed;
    try {
      parsed = new URL(raw);
    } catch {
      return { ok: false, error: '链接无效' };
    }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return { ok: false, error: '只允许打开 http/https 链接' };
    }
    await shell.openExternal(parsed.toString());
    return { ok: true };
  });

  ipcMain.handle('app:copy', async (_evt, payload) => {
    clipboard.writeText(String((payload || {}).text || ''));
    return { ok: true };
  });

  ipcMain.handle('app:read-file', async (_evt, payload) => {
    const { kind, name, rel } = payload || {};
    if (kind !== 'deliverable-file' && kind !== 'topic-file') return { ok: false, error: '不支持的读取类型' };
    const target = resolveTarget({ kind, name, rel });
    if (!target || !fs.existsSync(target)) return { ok: false, error: '文件不存在' };
    let stat;
    try {
      stat = fs.statSync(target);
    } catch {
      return { ok: false, error: '文件不可读' };
    }
    if (!stat.isFile()) return { ok: false, error: '不是文件' };
    const ext = path.extname(target).toLowerCase();
    const images = {
      '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
      '.gif': 'image/gif', '.webp': 'image/webp',
    };
    if (images[ext]) {
      if (stat.size > 8 * 1024 * 1024) return { ok: false, error: '图片过大，无法内联预览' };
      try {
        const data = fs.readFileSync(target);
        return {
          ok: true,
          kind: 'image',
          name: path.basename(target),
          size: stat.size,
          ctype: images[ext],
          dataUrl: `data:${images[ext]};base64,${data.toString('base64')}`,
        };
      } catch (err) {
        return { ok: false, error: err.message };
      }
    }
    if (stat.size > 2 * 1024 * 1024) return { ok: false, error: '文件过大，无法内联预览' };
    try {
      const text = fs.readFileSync(target, 'utf8');
      const limit = 400000;
      return {
        ok: true,
        kind: 'text',
        name: path.basename(target),
        size: stat.size,
        text: text.length > limit ? text.slice(0, limit) : text,
        truncated: text.length > limit,
      };
    } catch (err) {
      return { ok: false, error: err.message };
    }
  });

  ipcMain.handle('app:update-summary', async (_evt, payload) => {
    const next = payload && typeof payload === 'object' ? payload : {};
    summaryState = {
      needsYou: Number(next.needsYou) || 0,
      running: Number(next.running) || 0,
      failed: Number(next.failed) || 0,
      verdict: String(next.verdict || ''),
      attention: Array.isArray(next.attention) ? next.attention.slice(0, 8) : [],
    };
    updateBadges();
    maybeNotify();
    return { ok: true };
  });

  ipcMain.handle('settings:get', () => settings.all());

  ipcMain.handle('settings:set', async (_evt, payload) => {
    const { key, value } = payload || {};
    const allowed = new Set([
      'theme', 'notify', 'pollMs', 'sidebarCollapsed', 'lastView', 'lastTopic',
    ]);
    if (!allowed.has(key)) return { ok: false, error: '不支持的设置项', settings: settings.all() };
    settings.set(key, value);
    if (key === 'theme') {
      nativeTheme.themeSource = ['system', 'light', 'dark'].includes(value) ? value : 'system';
      broadcast('theme:changed', { dark: nativeTheme.shouldUseDarkColors, source: nativeTheme.themeSource });
    }
    return { ok: true, settings: settings.all() };
  });

  ipcMain.handle('app:open-logs', () => openLogsFile());

  ipcMain.handle('app:flow', async (_evt, payload) => {
    const { verb, topic, text } = payload || {};
    if (!['retry', 'reject'].includes(verb)) return { ok: false, error: '不支持的动作' };
    if (!safeName(topic)) return { ok: false, error: '任务名无效' };
    const repo = repoPath();
    const py = backend && backend.state.python;
    if (!repo || !py) return { ok: false, error: '控制面尚未就绪' };
    const args = ['scripts/flow.py', verb, topic];
    if (verb === 'reject') {
      const reason = String(text || '').trim().slice(0, 500);
      if (!reason) return { ok: false, error: '需要说明打回原因' };
      args.push('--reason', reason);
    }
    return new Promise((resolve) => {
      let settled = false;
      let timer = null;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        activeFlowChildren.delete(child);
        resolve(value);
      };
      const child = spawn(py, args, {
        cwd: repo,
        env: backend.pythonEnv(),
        stdio: ['ignore', 'pipe', 'pipe'],
        detached: true,
        windowsHide: true,
      });
      activeFlowChildren.add(child);
      let out = '';
      let err = '';
      child.stdout.on('data', (buf) => {
        if (out.length < 20000) out += buf.toString('utf8');
      });
      child.stderr.on('data', (buf) => {
        if (err.length < 20000) err += buf.toString('utf8');
      });
      timer = setTimeout(async () => {
        try {
          await terminateProcessTree(child, { graceMs: 800, forceMs: 300 });
        } catch {
          // 进程可能在终止过程中退出。
        }
        finish({ ok: false, error: '命令超时', output: `${out}${err}`.trim().slice(-1600) });
      }, 30000);
      child.on('error', (e) => {
        finish({ ok: false, error: e.message });
      });
      child.on('exit', (code) => {
        finish({ ok: code === 0, rc: code, output: `${out}${err}`.trim().slice(-1600) });
      });
    });
  });
}

async function openLogsFile() {
  const dir = path.join(app.getPath('userData'), 'logs');
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, 'desktop.log');
  if (!fs.existsSync(file)) {
    fs.writeFileSync(file, `[${new Date().toISOString()}] Make Things Easy desktop started\n`);
  }
  const err = await shell.openPath(file);
  return err ? { ok: false, error: err } : { ok: true };
}

function rotateLogFile(file) {
  try {
    if (fs.existsSync(`${file}.${LOG_KEEP_COUNT}`)) {
      fs.rmSync(`${file}.${LOG_KEEP_COUNT}`, { force: true });
    }
    for (let i = LOG_KEEP_COUNT - 1; i >= 1; i -= 1) {
      const source = `${file}.${i}`;
      if (fs.existsSync(source)) {
        fs.renameSync(source, `${file}.${i + 1}`);
      }
    }
    fs.renameSync(file, `${file}.1`);
  } catch {
    // 轮转失败时保留原文件；下一次写入仍有大小上限检查，避免日志无限增长。
  }
}

function appendLog(name, line) {
  try {
    const dir = path.join(app.getPath('userData'), 'logs');
    fs.mkdirSync(dir, { recursive: true });
    const file = path.join(dir, name);
    if (!fs.existsSync(file)) {
      fs.writeFileSync(file, `[${new Date().toISOString()}] Make Things Easy desktop started\n`);
      logBytes.set(name, Buffer.byteLength(`[${new Date().toISOString()}] Make Things Easy desktop started\n`));
    }

    const entry = `[${new Date().toISOString()}] ${line}\n`;
    let bytes = logBytes.get(name);
    if (bytes === undefined) {
      bytes = fs.statSync(file).size;
      logBytes.set(name, bytes);
    }
    const entryBytes = Buffer.byteLength(entry);
    if (bytes > 0 && bytes + entryBytes > LOG_MAX_BYTES) {
      rotateLogFile(file);
      bytes = 0;
    }
    fs.appendFileSync(file, entry);
    logBytes.set(name, bytes + entryBytes);
  } catch {
    // 写日志失败不阻塞主流程；退出清理仍会尝试 flush 窗口状态。
  }
}

function broadcast(channel, payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(channel, payload);
  }
}

// ── 托盘 / Dock / 通知 ─────────────────────────────────────────────

function trayImage() {
  const file = path.join(ASSETS_DIR, 'trayTemplate.png');
  if (!fs.existsSync(file)) return null;
  const img = nativeImage.createFromPath(file);
  if (img && !img.isEmpty() && isMac) img.setTemplateImage(true);
  return img;
}

function showWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    createWindow();
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function navigateFromMain(payload) {
  showWindow();
  broadcast('navigate', payload);
}

function updateBadges() {
  const { needsYou, running, verdict, attention } = summaryState;
  if (app.dock) app.dock.setBadge(needsYou > 0 ? String(needsYou) : '');
  if (!tray) return;
  if (isMac) tray.setTitle(needsYou > 0 ? ` ●${needsYou}` : '');
  const attentionItems = attention.length
    ? attention.map((item) => ({
      label: `  ${String(item.question || item.task || '需要你决定').slice(0, 46)}`,
      click: () => navigateFromMain({ task: item.task || '', attention: true }),
    }))
    : [{ label: '  暂无待决定事项', enabled: false }];
  const menu = Menu.buildFromTemplate([
    { label: '显示窗口', click: showWindow },
    { label: '新建任务…', click: () => navigateFromMain({ action: 'new-task' }) },
    { type: 'separator' },
    { label: needsYou > 0 ? `需要你决定 · ${needsYou}` : (verdict || '没有待决定事项'), enabled: false },
    ...attentionItems,
    { label: `正在推进 · ${running}${summaryState.failed ? `   失败 · ${summaryState.failed}` : ''}`, enabled: false },
    { type: 'separator' },
    {
      label: '刷新',
      click: () => navigateFromMain({ action: 'refresh' }),
    },
    { label: '退出', click: () => requestQuit('tray-menu') },
  ]);
  tray.setContextMenu(menu);
}

function maybeNotify() {
  if (!Notification.isSupported()) return;
  const keys = new Set(summaryState.attention.map((item) => `${item.task || ''}:${item.id || item.question || ''}`));

  // 已消失的待决项不再保留；长期运行时集合大小与当前注意力规模一致。
  for (const key of [...seenAttention]) {
    if (!keys.has(key)) seenAttention.delete(key);
  }
  while (seenAttention.size > MAX_SEEN_ATTENTION) {
    const oldest = seenAttention.values().next().value;
    if (oldest === undefined) break;
    seenAttention.delete(oldest);
  }

  if (!attentionSeeded) {
    for (const key of keys) seenAttention.add(key);
    attentionSeeded = true;
    return;
  }
  const fresh = [...keys].filter((key) => !seenAttention.has(key));
  for (const key of keys) seenAttention.add(key);
  if (!fresh.length) return;
  if (settings.get('notify') === false) return;
  if (mainWindow && mainWindow.isFocused()) return;
  const first = summaryState.attention.find((item) => fresh.includes(`${item.task || ''}:${item.id || item.question || ''}`));
  const title = '需要你决定';
  const body = (first && (first.question || first.problem)) || summaryState.verdict || `${summaryState.needsYou} 个任务等待你的决定`;
  const note = new Notification({ title, body: String(body).slice(0, 180) });
  activeNotifications.add(note);
  note.on('close', () => activeNotifications.delete(note));
  note.on('click', () => {
    activeNotifications.delete(note);
    navigateFromMain({ task: (first && first.task) || '', attention: true });
  });
  note.show();
}

// ── 窗口 ──────────────────────────────────────────────────────────

function restoredBounds() {
  const saved = settings.get('bounds');
  if (!saved || !Number.isFinite(saved.width) || !Number.isFinite(saved.height)) return null;
  const displays = screen.getAllDisplays();
  const visible = displays.some((d) => {
    const area = d.workArea;
    return saved.x < area.x + area.width - 80 && saved.x + saved.width > area.x + 80
      && saved.y < area.y + area.height - 80 && saved.y + saved.height > area.y + 40;
  });
  return visible ? saved : null;
}

function writeBounds() {
  if (!mainWindow || mainWindow.isDestroyed() || mainWindow.isFullScreen()) return;
  const bounds = mainWindow.getNormalBounds();
  settings.set('bounds', { ...bounds, maximized: mainWindow.isMaximized() });
}

function saveBounds(immediate = false) {
  if (!mainWindow || mainWindow.isDestroyed() || mainWindow.isFullScreen()) return;
  clearTimeout(saveBoundsTimer);
  if (immediate) {
    writeBounds();
    return;
  }
  saveBoundsTimer = setTimeout(() => {
    saveBoundsTimer = null;
    writeBounds();
  }, 300);
}

function createWindow() {
  const saved = restoredBounds();
  mainWindow = new BrowserWindow({
    width: saved ? saved.width : 1420,
    height: saved ? saved.height : 900,
    x: saved ? saved.x : undefined,
    y: saved ? saved.y : undefined,
    minWidth: 1040,
    minHeight: 660,
    title: APP_NAME,
    backgroundColor: '#141310',
    show: false,
    ...(isMac ? {
      titleBarStyle: 'hiddenInset',
      trafficLightPosition: { x: 18, y: 19 },
      vibrancy: 'sidebar',
      visualEffectState: 'followWindow',
    } : {}),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      webviewTag: false,
    },
  });

  mainWindow.once('ready-to-show', () => {
    if (saved && saved.maximized) mainWindow.maximize();
    mainWindow.show();
  });

  mainWindow.on('resize', () => saveBounds());
  mainWindow.on('move', () => saveBounds());
  mainWindow.on('close', () => saveBounds(true));

  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  mainWindow.webContents.on('will-navigate', (event, url) => {
    if (!url.startsWith('mte://app/')) event.preventDefault();
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  mainWindow.webContents.on('render-process-gone', (_event, details) => {
    appendLog('desktop.log', `renderer gone reason=${details && details.reason} exitCode=${details && details.exitCode}`);
    if (shutdownStarted || !mainWindow || mainWindow.isDestroyed()) return;
    if (details && details.reason === 'clean-exit') return;

    rendererCrashCount += 1;
    if (rendererCrashCount <= 3) {
      setTimeout(() => {
        if (!shutdownStarted && mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.reload();
        }
      }, 500);
      return;
    }

    dialog.showErrorBox(
      '界面连续崩溃',
      '桌面界面多次异常退出。控制面已保留；请重启应用，或查看日志后反馈。',
    );
  });

  mainWindow.loadURL('mte://app/index.html');
}

// ── 菜单 ──────────────────────────────────────────────────────────

function buildMenu() {
  const go = (view) => () => navigateFromMain({ view });
  const sendAction = (action) => () => navigateFromMain({ action });
  const template = [
    ...(isMac
      ? [{
        label: APP_NAME,
        submenu: [
          { role: 'about', label: `关于 ${APP_NAME}` },
          { type: 'separator' },
          {
            label: '设置…',
            accelerator: 'CmdOrCtrl+,',
            click: go('settings'),
          },
          { type: 'separator' },
          { role: 'hide', label: `隐藏 ${APP_NAME}` },
          { role: 'hideOthers', label: '隐藏其他' },
          { role: 'unhide', label: '显示全部' },
          { type: 'separator' },
          { role: 'quit', label: `退出 ${APP_NAME}` },
        ],
      }]
      : []),
    {
      label: '文件',
      submenu: [
        { label: '新建任务…', accelerator: 'CmdOrCtrl+N', click: sendAction('new-task') },
        { label: '刷新', accelerator: 'CmdOrCtrl+R', click: sendAction('refresh') },
        { type: 'separator' },
        {
          label: '打开仓库目录',
          click: () => {
            const repo = repoPath();
            if (repo) shell.openPath(repo);
          },
        },
        {
          label: '打开交付目录',
          click: () => shell.openPath(dataRoots().deliverables),
        },
        {
          label: '打开任务目录',
          click: () => shell.openPath(dataRoots().topics),
        },
        ...(isMac ? [] : [{ type: 'separator' }, { role: 'quit', label: '退出' }]),
      ],
    },
    {
      label: '编辑',
      submenu: [
        { role: 'undo', label: '撤销' },
        { role: 'redo', label: '重做' },
        { type: 'separator' },
        { role: 'cut', label: '剪切' },
        { role: 'copy', label: '复制' },
        { role: 'paste', label: '粘贴' },
        { role: 'selectAll', label: '全选' },
      ],
    },
    {
      label: '视图',
      submenu: [
        { label: '驾驶舱', accelerator: 'CmdOrCtrl+1', click: go('cockpit') },
        { label: '项目', accelerator: 'CmdOrCtrl+2', click: go('projects') },
        { label: '任务', accelerator: 'CmdOrCtrl+3', click: go('topics') },
        { label: '交付物', accelerator: 'CmdOrCtrl+4', click: go('deliveries') },
        { label: '执行者', accelerator: 'CmdOrCtrl+5', click: go('agents') },
        { label: '实时', accelerator: 'CmdOrCtrl+6', click: go('live') },
        { label: '诊断', accelerator: 'CmdOrCtrl+7', click: go('diagnostics') },
        { label: '设置', accelerator: 'CmdOrCtrl+8', click: go('settings') },
        { type: 'separator' },
        { label: '命令面板', accelerator: 'CmdOrCtrl+K', click: sendAction('palette') },
        { label: '切换侧栏', accelerator: 'CmdOrCtrl+Alt+S', click: sendAction('toggle-sidebar') },
        { type: 'separator' },
        { role: 'togglefullscreen', label: '进入全屏' },
        { role: 'reload', label: '重新加载界面', accelerator: 'CmdOrCtrl+Shift+R' },
        { role: 'toggleDevTools', label: '开发者工具', accelerator: 'Alt+CmdOrCtrl+I' },
      ],
    },
    {
      label: '窗口',
      submenu: [
        { role: 'minimize', label: '最小化' },
        { role: 'zoom', label: '缩放' },
        { type: 'separator' },
        { role: 'front', label: '前置全部窗口' },
      ],
    },
    {
      label: '帮助',
      role: 'help',
      submenu: [
        {
          label: '打开项目 README',
          click: () => {
            const repo = repoPath();
            if (repo) shell.openPath(path.join(repo, 'README.zh-CN.md'));
          },
        },
        {
          label: '打开桌面端文档',
          click: () => {
            const repo = repoPath();
            if (repo) shell.openPath(path.join(repo, 'desktop', 'README.md'));
          },
        },
        {
          label: '打开桌面端日志',
          click: () => openLogsFile(),
        },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function setupTray() {
  try {
    const img = trayImage();
    if (!img) return;
    tray = new Tray(img);
    tray.setToolTip(APP_NAME);
    tray.on('click', showWindow);
    tray.on('double-click', showWindow);
    updateBadges();
  } catch {
    tray = null;
  }
}

// ── 自定义协议：把 renderer/ 以安全来源方式提供给页面 ───────────

function registerProtocol() {
  protocol.handle('mte', async (req) => {
    try {
      const url = new URL(req.url);
      let rel = decodeURIComponent(url.pathname || '/');
      if (rel === '/' || rel === '') rel = '/index.html';
      const file = path.resolve(RENDERER_DIR, `.${rel}`);
      if (!isInside(RENDERER_DIR, file)) {
        return new Response('forbidden', { status: 403 });
      }
      if (!fs.existsSync(file) || !fs.statSync(file).isFile()) {
        return new Response('not found', { status: 404 });
      }
      const ext = path.extname(file).toLowerCase();
      const res = await net.fetch(pathToFileURL(file).toString());
      const headers = new Headers(res.headers);
      headers.set('Content-Type', MIME[ext] || 'application/octet-stream');
      headers.set('Cache-Control', 'no-cache');
      headers.set('X-Content-Type-Options', 'nosniff');
      headers.set('Referrer-Policy', 'no-referrer');
      return new Response(res.body, { status: 200, headers });
    } catch (err) {
      return new Response(`error: ${err.message}`, { status: 500 });
    }
  });
}

// ── 应用生命周期 ──────────────────────────────────────────────────

function clearTrayAndNotifications() {
  try {
    if (tray) tray.destroy();
  } catch {
    // 托盘已销毁时无需重复处理。
  }
  tray = null;
  try {
    if (app.dock && typeof app.dock.setBadge === 'function') app.dock.setBadge('');
  } catch {
    // 某些平台/版本没有 Dock 徽标 API。
  }
  for (const note of activeNotifications) {
    try {
      note.close();
    } catch {
      // 通知已由系统关闭。
    }
  }
  activeNotifications.clear();
}

async function shutdownApplication(reason) {
  shutdownStarted = true;
  shutdownReason = reason;
  appendLog('desktop.log', `shutdown requested reason=${reason}`);
  clearTimeout(saveBoundsTimer);

  try {
    saveBounds(true);
  } catch (err) {
    appendLog('desktop.log', `flush bounds failed: ${err.message}`);
  }

  clearTrayAndNotifications();

  const children = [...activeFlowChildren];
  const tasks = [];
  if (backend) {
    tasks.push(backend.stop({ quitting: true, timeoutMs: 2000 }).catch((err) => {
      appendLog('desktop.log', `backend stop failed: ${err.message}`);
    }));
  }
  for (const child of children) {
    tasks.push(terminateProcessTree(child, { graceMs: 800, forceMs: 300 }).catch((err) => {
      appendLog('desktop.log', `flow child cleanup failed: ${err.message}`);
    }));
  }

  await Promise.allSettled(tasks);
  appendLog('desktop.log', `shutdown complete reason=${reason}`);
}

function requestQuit(reason = 'quit', exitCode = 0) {
  if (shutdownPromise) return shutdownPromise;

  shutdownPromise = shutdownApplication(reason)
    .catch((err) => {
      appendLog('desktop.log', `shutdown failed: ${err && err.stack ? err.stack : err}`);
    })
    .finally(() => {
      try {
        app.exit(exitCode);
      } catch {
        process.exit(exitCode);
      }
    });

  // 即使某个子进程忽略 SIGTERM/SIGKILL 或关闭流程异常，也必须在硬上限内退出。
  const hardTimer = setTimeout(() => {
    try {
      app.exit(exitCode);
    } catch {
      process.exit(exitCode);
    }
  }, SHUTDOWN_HARD_TIMEOUT_MS);
  shutdownPromise.finally(() => clearTimeout(hardTimer));
  return shutdownPromise;
}

function installProcessGuards() {
  process.on('uncaughtException', (err) => {
    appendLog('desktop.log', `uncaughtException: ${err && err.stack ? err.stack : err}`);
    if (!shutdownPromise) requestQuit('uncaught-exception', 1);
    setTimeout(() => process.exit(1), 1500).unref();
  });

  process.on('unhandledRejection', (reason) => {
    appendLog('desktop.log', `unhandledRejection: ${reason && reason.stack ? reason.stack : reason}`);
  });
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => showWindow());

  app.whenReady().then(async () => {
    installProcessGuards();
    settings = new Settings(path.join(app.getPath('userData'), 'settings.json'));
    nativeTheme.themeSource = ['system', 'light', 'dark'].includes(settings.get('theme'))
      ? settings.get('theme')
      : 'system';

    backend = new Backend({
      settings,
      appDir: __dirname,
      userData: app.getPath('userData'),
      packaged: app.isPackaged,
    });
    backend.on('state', (state) => {
      broadcast('backend:state', state);
      appendLog('desktop.log', `backend phase=${state.phase}${state.error ? ` error=${state.error}` : ''}${state.port ? ` port=${state.port}` : ''}`);
    });
    backend.on('log', (line) => appendLog('backend.log', line));
    appendLog('desktop.log', `desktop v${app.getVersion()} started (${process.platform} ${process.arch})`);

    registerProtocol();
    registerIpc();
    buildMenu();
    createWindow();
    setupTray();

    nativeTheme.on('updated', () => {
      broadcast('theme:changed', { dark: nativeTheme.shouldUseDarkColors, source: nativeTheme.themeSource });
    });

    session.defaultSession.setPermissionRequestHandler((_wc, permission, callback) => {
      callback(permission === 'clipboard-sanitized-write' || permission === 'notifications');
    });

    backend.start().catch((err) => {
      appendLog('desktop.log', `backend start rejected: ${err && err.stack ? err.stack : err}`);
    });
  });

  app.on('activate', () => {
    if (shutdownStarted) return;
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
    else showWindow();
  });

  // macOS 关闭最后一个窗口也退出：不保留隐藏窗口、托盘或 Python sidecar。
  app.on('window-all-closed', () => {
    if (shutdownPromise) return;
    app.quit();
  });

  app.on('before-quit', (event) => {
    if (shutdownPromise) {
      event.preventDefault();
      return;
    }
    event.preventDefault();
    requestQuit('before-quit');
  });

  app.on('will-quit', (event) => {
    if (shutdownPromise) {
      event.preventDefault();
      return;
    }
    event.preventDefault();
    requestQuit('will-quit');
  });

  // 终端信号和系统关机/注销尽量走同一条路径；未捕获异常由 installProcessGuards 兜底。
  for (const signal of ['SIGTERM', 'SIGINT']) {
    process.on(signal, () => requestQuit(signal.toLowerCase()));
  }
  app.on('session-end', () => requestQuit('session-end'));
}
