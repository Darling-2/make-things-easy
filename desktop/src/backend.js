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

function pythonCandidates(settings) {
  const home = os.homedir();
  const win = process.platform === 'win32';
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

function findPython(settings) {
  for (const cmd of pythonCandidates(settings)) {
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

function getJson(url, timeoutMs) {
  return new Promise((resolve) => {
    const req = http.get(url, { timeout: timeoutMs }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on('timeout', () => {
      req.destroy();
      resolve(false);
    });
    req.on('error', () => resolve(false));
  });
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

class Backend extends EventEmitter {
  constructor({ settings, appDir }) {
    super();
    this.settings = settings;
    this.appDir = appDir;
    this.child = null;
    this.stopping = false;
    this.restarts = 0;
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
    const home = os.homedir();
    const envRepo = expandHome(process.env.MTE_REPO || '');
    const saved = expandHome(this.settings.get('repoPath') || '');
    return [
      envRepo,
      saved,
      path.resolve(this.appDir, '..'),
      path.join(home, 'orca', 'make-things-easy'),
      path.join(home, 'agent-stack'),
      path.join(home, 'make-things-easy'),
    ].filter(Boolean);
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

  async start() {
    if (this._starting) return this._starting;
    this._starting = this._start().finally(() => {
      this._starting = null;
    });
    return this._starting;
  }

  async _start() {
    this.stopping = false;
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
        const ok = await this.waitHealthy(this.state.baseUrl, this.state.token, null, 8000);
        if (!ok) throw new Error(`外部控制面无响应：${externalUrl}`);
        this.emitState({ phase: 'ready', startedAt: Date.now(), repo: this.resolveRepo() });
        return this.describe();
      } catch (err) {
        this.emitState({ phase: 'error', error: err.message, logTail: [] });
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

    const py = findPython(this.settings);
    if (!py) {
      this.emitState({
        phase: 'needs-python',
        repo,
        python: '',
        error: '找不到 Python 3.10+ 解释器（推荐 conda 环境 make-things-easy 或系统 python3）',
      });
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
      child = spawn(py.cmd, ['scripts/agent-dashboard.py', '--port', String(port), '--bind', '127.0.0.1'], {
        cwd: repo,
        env,
        stdio: ['ignore', 'pipe', 'pipe'],
      });
    } catch (err) {
      this.emitState({ phase: 'error', error: `无法启动控制面：${err.message}` });
      return this.describe();
    }
    this.child = child;
    child.stdout.on('data', (buf) => this.pushLog(buf));
    child.stderr.on('data', (buf) => this.pushLog(buf));
    child.on('error', (err) => this.pushLog(`spawn error: ${err.message}`));
    child.on('exit', (code, signal) => {
      this.pushLog(`dashboard exited code=${code} signal=${signal || ''}`);
      if (this.child === child) this.child = null;
      if (this.stopping || this.state.external) return;
      if (this.state.phase === 'ready') {
        this.scheduleRestart();
      }
    });

    const ok = await this.waitHealthy(`http://127.0.0.1:${port}`, token, child, 25000);
    if (!ok) {
      const tail = this.logTail(12).join('\n');
      this.stopChild();
      this.emitState({
        phase: 'error',
        error: `控制面启动失败${tail ? `：${tail.split('\n').slice(-1)[0]}` : ''}`,
        logTail: this.logTail(40),
      });
      return this.describe();
    }
    this.restarts = 0;
    this.emitState({ phase: 'ready', startedAt: Date.now(), error: '' });
    return this.describe();
  }

  async waitHealthy(baseUrl, token, child, timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    const url = `${baseUrl}/api/console/pulse${token ? `?t=${encodeURIComponent(token)}` : ''}`;
    while (Date.now() < deadline) {
      if (child && child.exitCode !== null) return false;
      if (await getJson(url, 1500)) return true;
      await sleep(160);
    }
    return false;
  }

  scheduleRestart() {
    if (this.stopping) return;
    if (this.restarts >= 3) {
      this.emitState({
        phase: 'error',
        error: '控制面异常退出，重试 3 次仍失败',
        logTail: this.logTail(40),
      });
      return;
    }
    this.restarts += 1;
    this.emitState({ phase: 'starting', error: `控制面退出，正在重启（第 ${this.restarts} 次）` });
    setTimeout(() => {
      if (!this.stopping) this.start();
    }, 900);
  }

  stopChild() {
    const child = this.child;
    this.child = null;
    if (!child || child.exitCode !== null) return;
    try {
      child.kill('SIGTERM');
      setTimeout(() => {
        if (child.exitCode === null) {
          try {
            child.kill('SIGKILL');
          } catch {
            // 进程已退出
          }
        }
      }, 1800).unref();
    } catch {
      // 已退出
    }
  }

  async stop() {
    this.stopping = true;
    this.stopChild();
  }

  async restart() {
    this.stopping = true;
    this.stopChild();
    await sleep(120);
    this.restarts = 0;
    this.stopping = false;
    return this.start();
  }
}

module.exports = { Backend, isRepoDir, findPython, freePort };
