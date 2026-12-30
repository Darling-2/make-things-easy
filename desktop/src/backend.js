'use strict';

const { EventEmitter } = require('node:events');
const { spawn, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const crypto = require('node:crypto');

const DASHBOARD_SCRIPT = path.join('scripts', 'agent-dashboard.py');
const MAX_LOG_LINES = 240;
const RUNTIME_FILE = 'backend-runtime.json';
const START_TIMEOUT_MS = 25000;
const HEALTH_REQUEST_MS = 1500;
const STOP_GRACE_MS = 1800;
const STOP_FORCE_MS = 500;
const RESTART_DELAY_MS = 900;
const STABLE_RESET_MS = 30000;
const MAX_CONSECUTIVE_FAILURES = 3;

function expandHome(value) {
  if (!value) return '';
  if (value === '~') return os.homedir();
  if (value.startsWith('~/')) return path.join(os.homedir(), value.slice(2));
  return value;
}

function isRepoDir(dir) {
  if (!dir) return false;
  try {
    return fs.existsSync(path.join(dir, DASHBOARD_SCRIPT))
      && fs.existsSync(path.join(dir, 'config', 'frozen.json'));
  } catch {
    return false;
  }
}

function pythonCandidates(settings, repo = '') {
  const home = os.homedir();
  const win = process.platform === 'win32';
  const venvPython = (venvDir) => win
    ? path.join(venvDir, 'Scripts', 'python.exe')
    : path.join(venvDir, 'bin', 'python');
  const repoVenv = repo ? [
    venvPython(path.join(repo, '.venv')),
    venvPython(path.join(repo, 'venv')),
  ] : [];
  const condaEnv = win
    ? path.join(home, 'miniconda3', 'envs', 'make-things-easy', 'Scripts', 'python.exe')
    : path.join(home, 'miniconda3', 'envs', 'make-things-easy', 'bin', 'python');
  const condaBase = win
    ? path.join(home, 'miniconda3', 'python.exe')
    : path.join(home, 'miniconda3', 'bin', 'python');
  const list = [
    process.env.MTE_PYTHON,
    process.env.AGENT_STACK_PYTHON,
    settings.get('pythonPath'),
    ...repoVenv,
    condaEnv,
    condaBase,
    'python3.13',
    'python3.12',
    'python3.11',
    'python3.10',
    'python3',
    'python',
  ].filter(Boolean);
  return [...new Set(list)];
}

function probePython(cmd) {
  try {
    if (cmd.includes(path.sep) && !fs.existsSync(cmd)) return null;
    const check = spawnSync(
      cmd,
      ['-c', 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'],
      { timeout: 4000, encoding: 'utf8' },
    );
    if (check.status !== 0) return null;
    const ver = spawnSync(cmd, ['-c', 'import sys; print("%d.%d.%d" % sys.version_info[:3])'], {
      timeout: 4000,
      encoding: 'utf8',
    });
    return { cmd, version: (ver.stdout || '').trim() };
  } catch {
    return null;
  }
}

function findPython(settings, repo = '') {
  for (const cmd of pythonCandidates(settings, repo)) {
    const hit = probePython(cmd);
    if (hit) return hit;
  }
  return null;
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const port = srv.address().port;
      srv.close(() => resolve(port));
    });
  });
}

function getJson(url, timeoutMs, signal) {
  return new Promise((resolve) => {
    let settled = false;
    let req = null;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      if (signal) signal.removeEventListener('abort', onAbort);
      try {
        if (req) req.destroy();
      } catch {
        // 请求可能已结束，销毁失败无需处理。
      }
      resolve(ok);
    };
    const onAbort = () => finish(false);

    try {
      req = http.get(url, { timeout: timeoutMs }, (res) => {
        res.resume();
        res.on('end', () => finish(res.statusCode === 200));
        res.on('error', () => finish(false));
      });
      req.on('timeout', () => finish(false));
      req.on('error', () => finish(false));
      if (signal) {
        if (signal.aborted) finish(false);
        else signal.addEventListener('abort', onAbort, { once: true });
      }
    } catch {
      finish(false);
    }
  });
}

function sleep(ms, signal) {
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      if (signal) signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    if (signal) {
      if (signal.aborted) {
        clearTimeout(timer);
        resolve();
      } else {
        signal.addEventListener('abort', onAbort, { once: true });
      }
    }
  });
}

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err && err.code === 'EPERM';
  }
}

function commandLineForPid(pid) {
  try {
    if (process.platform === 'win32') {
      const command = `(Get-CimInstance Win32_Process -Filter "ProcessId=${Number(pid)}" | Select-Object -ExpandProperty CommandLine)`;
      const result = spawnSync(
        'powershell.exe',
        ['-NoProfile', '-NonInteractive', '-Command', command],
        { encoding: 'utf8', timeout: 2000, windowsHide: true },
      );
      return `${result.stdout || ''}${result.stderr || ''}`;
    }
    const result = spawnSync('ps', ['-p', String(pid), '-o', 'args='], {
      encoding: 'utf8',
      timeout: 2000,
    });
    return result.stdout || '';
  } catch {
    return '';
  }
}

function normalizePathForMatch(value) {
  return String(value || '').replaceAll('\\', '/').toLowerCase();
}

function isManagedDashboardProcess(pid, repo, expectedPort) {
  if (!pidAlive(pid)) return false;
  const command = commandLineForPid(pid);
  if (!command || !/agent-dashboard\.py/i.test(command)) return false;

  if (repo) {
    const normalizedCommand = normalizePathForMatch(command);
    const normalizedRepo = normalizePathForMatch(path.resolve(repo));
    if (!normalizedCommand.includes(normalizedRepo)) return false;
  }

  if (expectedPort) {
    const match = command.match(/--port(?:=|\s+)(\d+)/i);
    if (!match || Number(match[1]) !== Number(expectedPort)) return false;
  }
  return true;
}

function waitForChildExit(child, timeoutMs) {
  if (!child || child.exitCode !== null) {
    return Promise.resolve(child ? child.exitCode : null);
  }
  if (child._exitWait) return child._exitWait;

  child._exitWait = new Promise((resolve) => {
    let done = false;
    const timer = setTimeout(() => finish(null), timeoutMs);
    const onExit = (code) => finish(code);
    function finish(code) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      child.removeListener('exit', onExit);
      resolve(code);
    }
    child.once('exit', onExit);
  });
  return child._exitWait;
}

async function terminateProcessTree(child, options = {}) {
  if (!child || child.exitCode !== null) return;
  if (child._termination) return child._termination;

  const graceMs = options.graceMs ?? STOP_GRACE_MS;
  const forceMs = options.forceMs ?? STOP_FORCE_MS;
  child._termination = (async () => {
    const pid = child.pid;
    try {
      if (process.platform === 'win32' && pid) {
        spawnSync('taskkill', ['/pid', String(pid), '/T'], {
          stdio: 'ignore',
          timeout: graceMs,
          windowsHide: true,
        });
        await waitForChildExit(child, graceMs);
        if (child.exitCode === null) {
          spawnSync('taskkill', ['/pid', String(pid), '/T', '/F'], {
            stdio: 'ignore',
            timeout: forceMs,
            windowsHide: true,
          });
          await waitForChildExit(child, forceMs);
        }
        return;
      }

      if (pid) {
        // 有些后代会自行 setpgid/start_new_session，不能只依赖根进程组；
        // 先快照递归子孙，再与进程组信号一起发送。
        const pids = await collectPidTree(pid);
        for (const target of pids.slice().reverse()) {
          try {
            process.kill(target, 'SIGTERM');
          } catch {
            // 单个进程可能已退出，继续清理其余子孙。
          }
        }
        try {
          process.kill(-pid, 'SIGTERM');
        } catch {
          try {
            child.kill('SIGTERM');
          } catch {
            // 进程可能在 kill 前已经退出。
          }
        }

        const graceDeadline = Date.now() + graceMs;
        await waitForChildExit(child, Math.max(50, graceDeadline - Date.now()));
        await waitPidExit(pids, Math.max(50, graceDeadline - Date.now()));

        const survivors = pids.filter((target) => pidAlive(target));
        if (survivors.length || child.exitCode === null) {
          try {
            process.kill(-pid, 'SIGKILL');
          } catch {
            // 根进程组已不存在时，逐个兜底。
          }
          for (const target of survivors) {
            try {
              process.kill(target, 'SIGKILL');
            } catch {
              // SIGKILL 竞争退出。
            }
          }
          try {
            child.kill('SIGKILL');
          } catch {
            // 同上。
          }
          await waitForChildExit(child, forceMs);
          await waitPidExit(pids, forceMs);
        }
      } else {
        child.kill('SIGTERM');
      }
    } catch {
      try {
        child.kill('SIGKILL');
      } catch {
        // 最终兜底：进程已不存在。
      }
    }
  })();
  return child._termination;
}

async function collectPidTree(rootPid) {
  const result = [rootPid];
  if (process.platform === 'win32' || !rootPid) return result;

  try {
    const scanned = spawnSync('ps', ['-eo', 'pid=,ppid='], {
      encoding: 'utf8',
      timeout: 2000,
    });
    const children = new Map();
    for (const line of String(scanned.stdout || '').split(/\r?\n/)) {
      const parts = line.trim().split(/\s+/);
      if (parts.length < 2) continue;
      const pid = Number(parts[0]);
      const ppid = Number(parts[1]);
      if (!Number.isInteger(pid) || !Number.isInteger(ppid)) continue;
      if (!children.has(ppid)) children.set(ppid, []);
      children.get(ppid).push(pid);
    }

    const stack = [rootPid];
    while (stack.length) {
      const pid = stack.pop();
      for (const childPid of children.get(pid) || []) {
        if (!result.includes(childPid)) {
          result.push(childPid);
          stack.push(childPid);
        }
      }
    }
  } catch {
    // ps 不可用时只杀根进程；新启动的 sidecar 已使用独立进程组。
  }
  return result;
}

async function waitPidExit(pids, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const alive = pids.some((pid) => pidAlive(pid));
    if (!alive) return true;
    await sleep(40);
  }
  return !pids.some((pid) => pidAlive(pid));
}

async function terminatePidTree(pid, options = {}) {
  if (!pid) return;
  const graceMs = options.graceMs ?? STOP_GRACE_MS;
  const forceMs = options.forceMs ?? STOP_FORCE_MS;

  if (process.platform === 'win32') {
    spawnSync('taskkill', ['/pid', String(pid), '/T'], {
      stdio: 'ignore',
      timeout: graceMs,
      windowsHide: true,
    });
    await waitPidExit([pid], graceMs);
    if (pidAlive(pid)) {
      spawnSync('taskkill', ['/pid', String(pid), '/T', '/F'], {
        stdio: 'ignore',
        timeout: forceMs,
        windowsHide: true,
      });
      await waitPidExit([pid], forceMs);
    }
    return;
  }

  const pids = await collectPidTree(pid);
  for (const target of pids.slice().reverse()) {
    try {
      process.kill(target, 'SIGTERM');
    } catch {
      // 单个进程可能已退出，继续清理其余进程。
    }
  }
  await waitPidExit(pids, graceMs);

  const survivors = pids.filter((target) => pidAlive(target));
  for (const target of survivors) {
    try {
      process.kill(target, 'SIGKILL');
    } catch {
      // SIGKILL 竞争退出。
    }
  }
  await waitPidExit(pids, forceMs);
}

class Backend extends EventEmitter {
  constructor({ settings, appDir, userData, packaged = false }) {
    super();
    this.settings = settings;
    this.appDir = appDir;
    this.userData = userData || '';
    this.packaged = Boolean(packaged);
    this.runtimeFile = this.userData ? path.join(this.userData, RUNTIME_FILE) : '';
    this.child = null;
    this.startPromise = null;
    this.stopping = false;
    this.quitting = false;
    this.generation = 0;
    this.restarts = 0;
    this.restartTimer = null;
    this.stableTimer = null;
    this.healthController = null;
    this.logs = [];
    this.state = {
      phase: 'idle',
      repo: '',
      python: '',
      pythonVersion: '',
      port: 0,
      token: '',
      error: '',
      external: false,
      startedAt: 0,
    };
  }

  describe() {
    const { token, ...rest } = this.state;
    return { ...rest, hasToken: Boolean(token) };
  }

  baseUrl() {
    if (this.state.external) return this.state.baseUrl;
    return `http://127.0.0.1:${this.state.port}`;
  }

  token() {
    return this.state.token;
  }

  pythonEnv() {
    const repo = this.state.repo || this.resolveRepo();
    const env = { ...process.env };
    if (repo) {
      const srcPath = path.join(repo, 'src');
      env.PYTHONPATH = process.env.PYTHONPATH ? `${srcPath}${path.delimiter}${process.env.PYTHONPATH}` : srcPath;
      env.AGENT_STACK_ROOT = process.env.AGENT_STACK_ROOT || repo;
    }
    env.PYTHONUNBUFFERED = '1';
    return env;
  }

  repoCandidates() {
    const envRepo = expandHome(process.env.MTE_REPO || '');
    const saved = expandHome(this.settings.get('repoPath') || '');
    const candidates = [envRepo, saved];
    // 开发/smoke 态允许从 desktop/.. 自动识别源码树；打包发布态禁止任何
    // 基于安装位置或宿主 home 的隐式仓库回退，只接受显式环境变量/设置。
    if (!this.packaged) candidates.push(path.resolve(this.appDir, '..'));
    return candidates.filter(Boolean);
  }

  resolveRepo() {
    for (const dir of this.repoCandidates()) {
      if (isRepoDir(dir)) return dir;
    }
    return '';
  }

  setRepo(dir) {
    if (!isRepoDir(dir)) return false;
    this.settings.set('repoPath', dir);
    return true;
  }

  logTail(limit = 30) {
    return this.logs.slice(-limit);
  }

  pushLog(chunk) {
    const text = String(chunk || '');
    for (const line of text.split(/\r?\n/)) {
      const trimmed = line.trimEnd();
      if (!trimmed) continue;
      this.logs.push(trimmed);
      this.emit('log', trimmed);
    }
    if (this.logs.length > MAX_LOG_LINES) this.logs.splice(0, this.logs.length - MAX_LOG_LINES);
  }

  emitState(patch) {
    Object.assign(this.state, patch);
    this.emit('state', this.describe());
  }

  clearRestartTimer() {
    if (this.restartTimer) {
      clearTimeout(this.restartTimer);
      this.restartTimer = null;
    }
  }

  clearStableTimer() {
    if (this.stableTimer) {
      clearTimeout(this.stableTimer);
      this.stableTimer = null;
    }
  }

  clearTimers() {
    this.clearRestartTimer();
    this.clearStableTimer();
  }

  readRuntime() {
    if (!this.runtimeFile) return null;
    try {
      return JSON.parse(fs.readFileSync(this.runtimeFile, 'utf8'));
    } catch {
      return null;
    }
  }

  writeRuntime(info) {
    if (!this.runtimeFile) return;
    try {
      fs.mkdirSync(path.dirname(this.runtimeFile), { recursive: true });
      const tmp = `${this.runtimeFile}.tmp-${process.pid}`;
      fs.writeFileSync(tmp, JSON.stringify(info, null, 2), { mode: 0o600 });
      fs.renameSync(tmp, this.runtimeFile);
    } catch (err) {
      this.pushLog(`写入 sidecar 运行信息失败：${err.message}`);
    }
  }

  clearRuntime() {
    if (!this.runtimeFile) return;
    try {
      fs.unlinkSync(this.runtimeFile);
    } catch {
      // 文件不存在是正常退出路径。
    }
  }

  async recoverStaleBackend() {
    const info = this.readRuntime();
    if (!info || !info.pid) {
      this.clearRuntime();
      return;
    }

    const repo = info.repo || this.state.repo || this.resolveRepo();
    if (!isManagedDashboardProcess(info.pid, repo, info.port)) {
      this.clearRuntime();
      return;
    }

    // 新 Electron 已拿到单实例锁；若旧父进程仍存活且不是当前进程，
    // 不替另一个实例杀进程，只保留运行信息交由对方管理。
    if (info.parentPid && info.parentPid !== process.pid && pidAlive(info.parentPid)) {
      this.pushLog(`保留仍由父进程 ${info.parentPid} 管理的 dashboard pid=${info.pid}`);
      return;
    }

    this.pushLog(`清理上次异常退出残留的 dashboard pid=${info.pid}`);
    try {
      await terminatePidTree(info.pid, { graceMs: 1200, forceMs: 400 });
    } catch (err) {
      this.pushLog(`清理残留 dashboard 失败：${err.message}`);
    }
    this.clearRuntime();
  }

  async start() {
    if (this.startPromise) return this.startPromise;
    this.startPromise = this._start().finally(() => {
      this.startPromise = null;
    });
    return this.startPromise;
  }

  async _start() {
    const generation = ++this.generation;
    this.stopping = false;
    this.clearTimers();
    this.healthController?.abort();
    this.healthController = new AbortController();

    if (this.quitting) return this.describe();

    const externalUrl = (process.env.MTE_DASHBOARD_URL || '').trim();
    if (externalUrl) {
      try {
        const parsed = new URL(externalUrl);
        this.emitState({
          phase: 'starting',
          external: true,
          baseUrl: parsed.origin,
          token: (process.env.MTE_DASHBOARD_TOKEN || '').trim(),
          error: '',
          port: Number(parsed.port || 80),
        });
        const ok = await this.waitHealthy(
          this.state.baseUrl,
          this.state.token,
          null,
          8000,
          this.healthController.signal,
          generation,
        );
        if (!ok) throw new Error(`外部控制面无响应：${externalUrl}`);
        this.emitState({ phase: 'ready', startedAt: Date.now(), repo: this.resolveRepo() });
        return this.describe();
      } catch (err) {
        if (this.stopping || this.quitting || generation !== this.generation) {
          return this.describe();
        }
        this.emitState({ phase: 'error', error: err.message, logTail: [] });
        this.scheduleRestart();
        return this.describe();
      }
    }

    const repo = this.resolveRepo();
    if (!repo) {
      this.emitState({
        phase: 'needs-repo',
        repo: '',
        error: '找不到 agent-stack 仓库（需要 scripts/agent-dashboard.py 与 config/frozen.json）',
      });
      return this.describe();
    }

    const py = findPython(this.settings, repo);
    if (!py) {
      this.emitState({
        phase: 'needs-python',
        repo,
        python: '',
        error: '找不到 Python 3.10+ 解释器（推荐 conda 环境 make-things-easy 或系统 python3）',
      });
      return this.describe();
    }

    await this.recoverStaleBackend();
    if (this.stopping || this.quitting || generation !== this.generation) {
      return this.describe();
    }

    let port;
    try {
      port = await freePort();
    } catch (err) {
      this.emitState({ phase: 'error', repo, python: py.cmd, error: `找不到空闲端口：${err.message}` });
      return this.describe();
    }

    const token = crypto.randomBytes(24).toString('hex');
    this.logs = [];
    this.emitState({
      phase: 'starting',
      repo,
      python: py.cmd,
      pythonVersion: py.version,
      port,
      token,
      external: false,
      error: '',
    });

    const env = { ...process.env };
    const srcPath = path.join(repo, 'src');
    env.PYTHONPATH = process.env.PYTHONPATH ? `${srcPath}${path.delimiter}${process.env.PYTHONPATH}` : srcPath;
    env.AGENT_STACK_ROOT = process.env.AGENT_STACK_ROOT || repo;
    env.AGENT_DASHBOARD_BIND = '127.0.0.1';
    env.AGENT_DASH_TOKEN = token;
    env.PYTHONUNBUFFERED = '1';

    let child;
    try {
      child = spawn(py.cmd, [
        'scripts/agent-dashboard.py',
        '--port', String(port),
        '--bind', '127.0.0.1',
        '--parent-pid', String(process.pid),
        '--watch-stdin',
      ], {
        cwd: repo,
        env,
        stdio: ['pipe', 'pipe', 'pipe'],
        detached: true,
        windowsHide: true,
      });
    } catch (err) {
      this.emitState({ phase: 'error', error: `无法启动控制面：${err.message}` });
      this.scheduleRestart();
      return this.describe();
    }

    this.child = child;
    this.writeRuntime({
      pid: child.pid,
      port,
      token,
      repo,
      parentPid: process.pid,
      startedAt: Date.now(),
    });

    child.stdout.on('data', (buf) => this.pushLog(buf));
    child.stderr.on('data', (buf) => this.pushLog(buf));
    child.on('error', (err) => {
      this.pushLog(`spawn error: ${err.message}`);
      this.healthController?.abort();
    });
    child.on('exit', (code, signal) => {
      this.clearStableTimer();
      this.pushLog(`dashboard exited code=${code} signal=${signal || ''}`);
      if (this.child === child) this.child = null;
      if (this.stopping || this.quitting) return;
      this.scheduleRestart();
    });

    const ok = await this.waitHealthy(
      `http://127.0.0.1:${port}`,
      token,
      child,
      START_TIMEOUT_MS,
      this.healthController.signal,
      generation,
    );

    if (!ok) {
      if (this.stopping || this.quitting || generation !== this.generation) {
        await terminateProcessTree(child, { graceMs: 800, forceMs: 300 });
        if (this.child === child) this.child = null;
        this.clearRuntime();
        return this.describe();
      }

      const tail = this.logTail(12).join('\n');
      await terminateProcessTree(child, { graceMs: 800, forceMs: 300 });
      if (this.child === child) this.child = null;
      this.clearRuntime();
      this.emitState({
        phase: 'error',
        error: `控制面启动失败${tail ? `：${tail.split('\n').slice(-1)[0]}` : ''}`,
        logTail: this.logTail(40),
      });
      this.scheduleRestart();
      return this.describe();
    }

    this.emitState({ phase: 'ready', startedAt: Date.now(), error: '' });
    this.clearStableTimer();
    this.stableTimer = setTimeout(() => {
      if (
        !this.stopping
        && !this.quitting
        && this.state.phase === 'ready'
        && this.child
        && this.child.exitCode === null
      ) {
        this.restarts = 0;
      }
    }, STABLE_RESET_MS);
    return this.describe();
  }

  async waitHealthy(baseUrl, token, child, timeoutMs, signal, generation) {
    const deadline = Date.now() + timeoutMs;
    const url = `${baseUrl}/api/console/pulse${token ? `?t=${encodeURIComponent(token)}` : ''}`;
    while (Date.now() < deadline) {
      if (
        signal?.aborted
        || this.stopping
        || this.quitting
        || generation !== this.generation
      ) {
        return false;
      }
      if (child && child.exitCode !== null) return false;

      const remaining = deadline - Date.now();
      if (remaining <= 0) return false;
      if (await getJson(url, Math.min(HEALTH_REQUEST_MS, remaining), signal)) return true;
      await sleep(Math.min(160, remaining), signal);
    }
    return false;
  }

  scheduleRestart() {
    if (this.stopping || this.quitting || this.restartTimer) return;
    if (this.restarts >= MAX_CONSECUTIVE_FAILURES) {
      this.clearStableTimer();
      this.emitState({
        phase: 'error',
        error: `控制面异常退出，连续 ${MAX_CONSECUTIVE_FAILURES} 次重启仍失败`,
        logTail: this.logTail(40),
      });
      return;
    }

    this.restarts += 1;
    this.clearStableTimer();
    this.emitState({
      phase: 'starting',
      error: `控制面退出，正在重启（第 ${this.restarts}/${MAX_CONSECUTIVE_FAILURES} 次）`,
    });
    this.restartTimer = setTimeout(() => {
      this.restartTimer = null;
      if (!this.stopping && !this.quitting) {
        this.start().catch((err) => {
          this.pushLog(`重启失败：${err && err.message ? err.message : err}`);
        });
      }
    }, RESTART_DELAY_MS);
  }

  async terminateCurrent(timeoutMs = STOP_GRACE_MS + STOP_FORCE_MS) {
    const child = this.child;
    if (!child) return;
    this.child = null;
    const graceMs = Math.max(200, timeoutMs - STOP_FORCE_MS);
    await terminateProcessTree(child, { graceMs, forceMs: STOP_FORCE_MS });
  }

  async stop(options = {}) {
    const timeoutMs = options.timeoutMs ?? STOP_GRACE_MS + STOP_FORCE_MS;
    this.stopping = true;
    if (options.quitting) this.quitting = true;
    this.generation += 1;
    this.clearTimers();
    this.healthController?.abort();

    await this.terminateCurrent(timeoutMs);
    if (this.startPromise) {
      await this.startPromise.catch(() => {});
    }
    this.clearRuntime();
    return this.describe();
  }

  async restart() {
    const wasQuitting = this.quitting;
    this.stopping = true;
    this.generation += 1;
    this.clearTimers();
    this.healthController?.abort();

    await this.terminateCurrent(STOP_GRACE_MS + STOP_FORCE_MS);
    if (this.startPromise) {
      await this.startPromise.catch(() => {});
    }

    this.restarts = 0;
    this.stopping = false;
    if (!wasQuitting) this.quitting = false;
    return this.start();
  }
}

module.exports = {
  Backend,
  isRepoDir,
  findPython,
  freePort,
  terminateProcessTree,
  terminatePidTree,
  isManagedDashboardProcess,
};
