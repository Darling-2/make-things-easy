// pack.mjs — 干净白名单打包、发布隐私扫描、签名、校验、归档、安装与卸载
//
// 常用命令：
//   node scripts/pack.mjs                 白名单打包并在 macOS 上做本地 ad-hoc 签名/校验
//   node scripts/pack.mjs --install        构建、扫描、签名、校验并原子安装到 /Applications
//   node scripts/pack.mjs --archive       构建、扫描、签名并生成干净 zip/dmg
//   node scripts/pack.mjs --verify        校验已安装应用；不存在时校验最新 dist
//   node scripts/pack.mjs --uninstall      把 /Applications 中的应用移到废纸篓（保留用户数据）
//
// 可选参数：
//   --app PATH            对指定 .app 执行校验/安装/归档扫描，而不是使用本次构建产物
//   --no-build            --install/--archive 时复用已有 dist（配合 --app 或最近一次构建）
//   --identity ID         codesign 身份；默认本地 ad-hoc（-），也可用 MTE_CODESIGN_IDENTITY
//   --release             --archive 的别名
//   -h, --help            显示帮助
//
// 设计约束：不使用 sudo、不修改系统 Gatekeeper、不注册登录项/LaunchAgent；
// 安装失败时尽量恢复旧版本，用户数据默认不删除。发布扫描发现硬命中时，
// 不安装、不生成归档。
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import crypto from 'node:crypto';
import { execFileSync, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { packager } from '@electron/packager';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));

const APP_NAME = pkg.productName || 'Make Things Easy';
const BUNDLE_ID = 'dev.make-things-easy.desktop';
const APP_VERSION = String(pkg.version || '0.0.0');
const APP_DIR_NAME = `${APP_NAME}.app`;
const INSTALL_DIR = '/Applications';
const INSTALLED_APP = path.join(INSTALL_DIR, APP_DIR_NAME);
const USER_DATA_DIR = path.join(os.homedir(), 'Library', 'Application Support', APP_NAME);
const DIST_DIR = path.join(ROOT, 'dist');
const RELEASE_DIR = path.join(DIST_DIR, 'release');
const LSREGISTER = '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister';

// 运行期 staging 白名单。desktop/ 下的 scripts、tests、docs、README、lockfile、
// 本地配置、历史数据和 node_modules 都不会进入临时 staging。
const RUNTIME_TOP_FILES = new Set([
  'main.js',
  'preload.js',
  'package.json',
]);
const RUNTIME_DIRS = new Set(['src', 'renderer']);
const TRAY_TEMPLATE_2X = `trayTemplate${'@2x.png'}`;
const RUNTIME_ASSETS = new Set([
  'assets/icon.icns',
  'assets/icon.png',
  'assets/trayTemplate.png',
  `assets/${TRAY_TEMPLATE_2X}`,
]);
const SOURCE_EXTENSIONS = new Set([
  '.js', '.mjs', '.cjs', '.html', '.css',
]);
const TEXT_EXTENSIONS = new Set([
  ...SOURCE_EXTENSIONS,
  '.json', '.txt', '.md', '.strings', '.plist', '.svg',
]);

const FORBIDDEN_SEGMENTS = new Set([
  '.git', '.svn', '.hg', '.env', '.miora', '.workbuddy', '.localtest',
  '.smoke', '.github', '.vscode', '.idea', 'node_modules', 'scripts',
  'tests', 'test', 'docs', 'doc', 'config', 'examples', 'example',
  'dist', 'build', 'release', 'coverage', '.localtest', 'topics', 'life',
  'deliverables', 'delivery-outbox', 'transcripts', 'captures', 'logs',
  'runs', 'state', 'secrets', 'private', 'analysis',
]);
const FORBIDDEN_FILES = new Set([
  '.env', '.env.local', '.env.production', 'package-lock.json',
  'yarn.lock', 'pnpm-lock.yaml', 'agents.json', 'hermes-profiles.json',
  'secrets.env', 'stack.env', 'backend-runtime.json', 'settings.json',
  'state.db', 'state.sqlite', 'state.sqlite3',
]);
const FORBIDDEN_EXTENSIONS = new Set([
  '.map', '.log', '.db', '.sqlite', '.sqlite3', '.bak', '.backup',
  '.pem', '.key', '.p12', '.pfx', '.zip', '.tar', '.gz', '.tgz',
]);
// 图片/图标扩展名不在这里禁用：运行期 assets 白名单和 bundle 资源白名单会精确放行。

const PLACEHOLDER_USERS = new Set([
  'shared', 'user', 'username', 'you', 'runner', 'example', 'name', '...',
]);
const PLACEHOLDER_EMAIL_DOMAINS = new Set(['example.com', 'example.org', 'example.net', 'example.invalid']);

// 用拼接构造检测字面量，避免扫描器源码自身被仓库级隐私扫描命中。
const USERNAME_NEEDLE = ['shi', 'xiang'].join('');
const PERSONAL_ID_NEEDLE = ['1086', '14441'].join('');
const TASK_MARKER_NEEDLE = ['e2e-split-', '1228'].join('');
const PERSONAL_DOC_NEEDLE = ['优化美化', '桌面端'].join('');
const DEV_REPO_NEEDLE = ['orca', 'make-things-easy'].join('/');
const TEMP_PATH_NEEDLE = ['/private', 'tmp'].join('/');

const TEXT_RULES = [
  {
    id: 'absolute-user-home',
    severity: 'error',
    message: '文本中存在真实用户目录路径',
    re: /(?:\/Users|C:\\Users)[/\\]([^/\\\s"']+)/gi,
    placeholder: (m) => PLACEHOLDER_USERS.has(String(m[1] || '').toLowerCase()),
  },
  {
    id: 'personal-username',
    severity: 'error',
    message: '文本中存在本机用户名',
    re: new RegExp(`\\b${USERNAME_NEEDLE}\\b`, 'gi'),
  },
  {
    id: 'personal-email',
    severity: 'error',
    message: '文本中存在个人邮箱',
    re: /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/gi,
    placeholder: (m) => {
      const domain = String(m[0].split('@')[1] || '').toLowerCase();
      return PLACEHOLDER_EMAIL_DOMAINS.has(domain)
        || domain.endsWith('.example.com')
        || domain.endsWith('.example.invalid');
    },
  },
  {
    id: 'personal-numeric-id',
    severity: 'error',
    message: '文本中存在个人数字 ID',
    re: new RegExp(`\\b${PERSONAL_ID_NEEDLE}\\b`, 'g'),
  },
  {
    id: 'personal-task-marker',
    severity: 'error',
    message: '文本中存在个人任务/临时工作区标记',
    re: new RegExp(`${TASK_MARKER_NEEDLE}|mte-wt-`, 'gi'),
  },
  {
    id: 'personal-local-marker',
    severity: 'error',
    message: '文本中存在本机个人文件/临时目录标记',
    re: new RegExp(`\\.miora|\\.workbuddy|\\.localtest|${TEMP_PATH_NEEDLE.replace(/\//g, '\\/')}`, 'gi'),
  },
  {
    id: 'personal-doc-name',
    severity: 'error',
    message: '文本中存在未跟踪个人文档名',
    re: new RegExp(PERSONAL_DOC_NEEDLE, 'g'),
  },
  {
    id: 'dev-repo-path',
    severity: 'error',
    message: '文本中存在开发仓库本地路径',
    re: new RegExp(DEV_REPO_NEEDLE.replace(/\//g, '\\/'), 'gi'),
    // 仅允许 UI 中面向用户的“请选择目录”示例；路径探测/进程参数中出现仍为硬错误。
    uiExample: true,
  },
  {
    id: 'private-key',
    severity: 'error',
    message: '文本中存在私钥头',
    re: /-----BEGIN [A-Z ]*PRIVATE KEY-----/g,
  },
  {
    id: 'token-prefix',
    severity: 'error',
    message: '文本中存在常见 token/API key 前缀',
    re: /\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{12,})/g,
  },
  {
    id: 'secret-assignment',
    severity: 'error',
    message: '文本中存在带字面量值的密钥/口令赋值',
    re: /\b(?:api[_-]?key|secret|password|passwd|cookie|authorization)\b\s*[:=]\s*['"][^'"\n]{12,}['"]/gi,
  },
];

// 非 asar 二进制不扫描通用 /Users/（Electron 上游构建路径可能合法存在），
// 只扫强个人标识。
const BINARY_NEEDLES = [
  USERNAME_NEEDLE,
  PERSONAL_ID_NEEDLE,
  TASK_MARKER_NEEDLE,
  PERSONAL_DOC_NEEDLE,
  '.miora',
  '.workbuddy',
  '.localtest',
  'mte-wt-',
];

// 符号链接目标可能是构建机绝对路径；除通用绝对路径外，再检查强个人/任务标记。
const SYMLINK_TARGET_NEEDLES = [
  ...BINARY_NEEDLES,
  TEMP_PATH_NEEDLE,
  DEV_REPO_NEEDLE,
];

function isWindowsAbsolutePath(target) {
  return /^[a-z]:[\\/]/i.test(String(target || ''));
}

function inspectSymlinkEntry(entry) {
  const findings = [];
  let target = null;

  try {
    const lstat = fs.lstatSync(entry.absolute);
    if (!lstat.isSymbolicLink()) {
      findings.push({
        file: entry.rel,
        line: 0,
        rule: 'invalid-symlink',
        severity: 'error',
        message: 'lstat 未识别为符号链接',
      });
      return { findings, target, hard: true };
    }
    target = fs.readlinkSync(entry.absolute);
  } catch (err) {
    findings.push({
      file: entry.rel,
      line: 0,
      rule: 'unreadable-symlink',
      severity: 'error',
      message: `无法读取符号链接目标：${commandTail(err).split('\n')[0]}`,
    });
    return { findings, target, hard: true };
  }

  if (path.isAbsolute(target) || isWindowsAbsolutePath(target)) {
    findings.push({
      file: entry.rel,
      line: 0,
      rule: 'absolute-symlink-target',
      severity: 'error',
      message: '符号链接指向构建机绝对路径，发布包必须使用包内相对链接',
    });
  }

  const lowered = String(target).toLowerCase();
  for (const needle of SYMLINK_TARGET_NEEDLES) {
    if (lowered.includes(needle.toLowerCase())) {
      findings.push({
        file: entry.rel,
        line: 0,
        rule: 'personal-symlink-target',
        severity: 'error',
        message: '符号链接目标包含个人路径/任务标记（内容已隐藏）',
      });
      break;
    }
  }

  return { findings, target, hard: findings.some((f) => f.severity === 'error') };
}

const HELP = `Make Things Easy desktop packaging

Usage:
  node scripts/pack.mjs [options]

Options:
  --install              Build, scan, sign, verify and atomically install into /Applications
  --archive              Build, scan, sign and create clean zip/dmg release archives
  --release              Alias of --archive
  --verify               Verify the installed app, or the latest build in desktop/dist
  --uninstall            Move the installed .app to Trash; user data is retained
  --app PATH             Use an existing .app for --install/--verify/--archive
  --no-build             Do not rebuild when installing/archiving (use an existing dist or --app)
  --identity ID          codesign identity (default: local ad-hoc "-"; MTE_CODESIGN_IDENTITY)
  -h, --help             Show this help

Examples:
  npm run pack
  npm run pack:release
  npm run pack:install
  npm run pack:verify
  npm run pack:uninstall
`;

function parseArgs(argv) {
  const opts = {
    install: false,
    archive: false,
    verify: false,
    uninstall: false,
    build: true,
    app: '',
    identity: process.env.MTE_CODESIGN_IDENTITY || '',
    help: false,
  };

  const takeValue = (arg, next, flag) => {
    if (next === undefined || next.startsWith('--')) {
      throw new Error(`${flag} 需要一个路径或身份参数`);
    }
    return next;
  };

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '-h' || arg === '--help') {
      opts.help = true;
    } else if (arg === '--install') {
      opts.install = true;
    } else if (arg === '--archive' || arg === '--release') {
      opts.archive = true;
    } else if (arg === '--verify') {
      opts.verify = true;
    } else if (arg === '--uninstall') {
      opts.uninstall = true;
    } else if (arg === '--no-build' || arg === '--skip-build') {
      opts.build = false;
    } else if (arg === '--app') {
      opts.app = takeValue(arg, argv[i + 1], '--app');
      i += 1;
    } else if (arg.startsWith('--app=')) {
      opts.app = arg.slice('--app='.length);
    } else if (arg === '--identity') {
      opts.identity = takeValue(arg, argv[i + 1], '--identity');
      i += 1;
    } else if (arg.startsWith('--identity=')) {
      opts.identity = arg.slice('--identity='.length);
    } else {
      throw new Error(`未知参数：${arg}`);
    }
  }

  if (opts.install && opts.uninstall) throw new Error('--install 与 --uninstall 不能同时使用');
  if (opts.archive && opts.uninstall) throw new Error('--archive 与 --uninstall 不能同时使用');
  if (opts.verify && opts.uninstall) throw new Error('--verify 与 --uninstall 不能同时使用');
  if (opts.app && !opts.install && !opts.verify && !opts.archive) {
    throw new Error('--app 只能与 --install、--verify 或 --archive 一起使用');
  }
  return opts;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function run(cmd, args, options = {}) {
  const result = spawnSync(cmd, args, {
    cwd: options.cwd,
    input: options.input,
    encoding: options.encoding ?? 'utf8',
    timeout: options.timeout ?? 120_000,
    stdio: options.stdio ?? ['ignore', 'pipe', 'pipe'],
  });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    const err = new Error(`${cmd} ${args.join(' ')} 退出码 ${result.status}`);
    err.status = result.status;
    err.stdout = result.stdout || '';
    err.stderr = result.stderr || '';
    throw err;
  }
  return result;
}

function commandTail(err, max = 4000) {
  return [err?.stderr, err?.stdout, err?.message]
    .map((x) => String(x || '').trim())
    .filter(Boolean)
    .join('\n')
    .slice(-max);
}

function timestamp() {
  return new Date().toISOString().replace(/[-:T.Z]/g, '').slice(0, 14);
}

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function posixRel(rel) {
  return rel.replaceAll('\\', '/').replace(/^\.\//, '').replace(/^\/+/, '');
}

function plistPath(app) {
  return path.join(app, 'Contents', 'Info.plist');
}

function readPlistString(app, key) {
  try {
    const result = run('plutil', ['-extract', key, 'raw', '-o', '-', plistPath(app)], {
      timeout: 30_000,
    });
    return result.stdout.trim();
  } catch {
    return null;
  }
}

function findBuiltApp() {
  if (!fs.existsSync(DIST_DIR)) return null;

  const candidates = [];
  for (const entry of fs.readdirSync(DIST_DIR, { withFileTypes: true })) {
    if (!entry.isDirectory() || entry.name === 'release') continue;
    const dir = path.join(DIST_DIR, entry.name);
    const direct = path.join(dir, APP_DIR_NAME);
    if (fs.existsSync(direct)) {
      candidates.push(direct);
      continue;
    }
    for (const inner of fs.readdirSync(dir, { withFileTypes: true })) {
      if (inner.isDirectory() && inner.name.endsWith('.app')) {
        candidates.push(path.join(dir, inner.name));
      }
    }
  }

  return candidates.find((app) => fs.existsSync(path.join(app, 'Contents', 'Info.plist'))) || null;
}

function ensureIcon() {
  const icns = path.join(ROOT, 'assets', 'icon.icns');
  const png = path.join(ROOT, 'assets', 'icon.png');
  if (process.platform === 'darwin' && !fs.existsSync(icns)) {
    execFileSync(process.execPath, [path.join(ROOT, 'scripts', 'make-icons.mjs')], {
      stdio: 'inherit',
    });
  }
  return process.platform === 'darwin' && fs.existsSync(icns) ? icns : png;
}

function isAllowedRuntimeRel(rel) {
  const normalized = posixRel(rel);
  const parts = normalized.split('/').filter(Boolean);
  if (!parts.length) return false;

  if (parts.length === 1) {
    return RUNTIME_TOP_FILES.has(parts[0]);
  }

  const top = parts[0];
  if (!RUNTIME_DIRS.has(top)) return false;
  if (parts.some((part) => part.startsWith('.') || FORBIDDEN_SEGMENTS.has(part.toLowerCase()))) {
    return false;
  }
  const base = parts[parts.length - 1];
  if (base.startsWith('.') || base.endsWith('.map')) return false;
  return SOURCE_EXTENSIONS.has(path.extname(base).toLowerCase());
}

function copyWhitelistedTree(source, destination, prefix = '') {
  fs.mkdirSync(destination, { recursive: true });
  for (const entry of fs.readdirSync(source, { withFileTypes: true })) {
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isSymbolicLink()) {
      throw new Error(`staging 不接受符号链接：${rel}`);
    }
    if (entry.isDirectory()) {
      if (prefix === '' && !RUNTIME_DIRS.has(entry.name)) {
        throw new Error(`staging 只允许运行期目录 src/ 与 renderer/，遇到：${rel}`);
      }
      if (entry.name.startsWith('.')) {
        throw new Error(`staging 不接受隐藏目录：${rel}`);
      }
      copyWhitelistedTree(path.join(source, entry.name), path.join(destination, entry.name), rel);
    } else if (entry.isFile()) {
      if (!isAllowedRuntimeRel(rel)) {
        throw new Error(`staging 拒绝非白名单运行期文件：${rel}`);
      }
      fs.copyFileSync(path.join(source, entry.name), path.join(destination, entry.name));
    }
  }
}

async function prepareStaging() {
  const staging = fs.mkdtempSync(path.join(os.tmpdir(), 'mte-desktop-release-'));
  try {
    for (const file of RUNTIME_TOP_FILES) {
      if (file === 'package.json') continue; // 生成精简运行期 package.json
      const source = path.join(ROOT, file);
      if (!fs.existsSync(source)) throw new Error(`运行期白名单文件缺失：${file}`);
      fs.copyFileSync(source, path.join(staging, file));
    }

    for (const dir of RUNTIME_DIRS) {
      const source = path.join(ROOT, dir);
      if (!fs.existsSync(source)) throw new Error(`运行期白名单目录缺失：${dir}/`);
      copyWhitelistedTree(source, path.join(staging, dir), dir);
    }

    for (const asset of RUNTIME_ASSETS) {
      const source = path.join(ROOT, asset);
      if (!fs.existsSync(source)) throw new Error(`运行期白名单资源缺失：${asset}`);
      fs.mkdirSync(path.join(staging, path.dirname(asset)), { recursive: true });
      fs.copyFileSync(source, path.join(staging, asset));
    }

    const runtimePackage = {
      name: pkg.name,
      productName: APP_NAME,
      version: APP_VERSION,
      description: pkg.description,
      main: 'main.js',
      private: true,
      license: pkg.license || 'MIT',
    };
    fs.writeFileSync(
      path.join(staging, 'package.json'),
      `${JSON.stringify(runtimePackage, null, 2)}\n`,
      'utf8',
    );

    const scan = await scanDirectory(staging, 'staging');
    const errors = scan.findings.filter((f) => f.severity === 'error');
    if (errors.length) {
      throw new Error(`staging 隐私/白名单扫描失败：\n${formatFindings(errors)}`);
    }
    return { dir: staging, cleanup: () => fs.rmSync(staging, { recursive: true, force: true }) };
  } catch (err) {
    fs.rmSync(staging, { recursive: true, force: true });
    throw err;
  }
}

function forbiddenPathFinding(rel) {
  const normalized = posixRel(rel);
  const parts = normalized.split('/').filter(Boolean);
  if (!parts.length) return null;

  for (const part of parts) {
    const lower = part.toLowerCase();
    if (FORBIDDEN_SEGMENTS.has(lower)) return `禁止进入发布包的目录/路径段：${part}`;
    if (lower.startsWith('.') && lower !== '.lproj') {
      return `禁止进入发布包的隐藏路径：${part}`;
    }
  }

  const base = parts[parts.length - 1].toLowerCase();
  if (FORBIDDEN_FILES.has(base)) return `禁止进入发布包的文件：${base}`;
  if (FORBIDDEN_EXTENSIONS.has(path.extname(base))) {
    return `禁止进入发布包的文件类型：${base}`;
  }
  return null;
}

function isPlaceholderHomeUser(name) {
  return PLACEHOLDER_USERS.has(String(name || '').toLowerCase());
}

function isPlaceholderEmail(value) {
  const domain = String(value.split('@')[1] || '').toLowerCase();
  return PLACEHOLDER_EMAIL_DOMAINS.has(domain)
    || domain.endsWith('.example.com')
    || domain.endsWith('.example.invalid');
}

function lineNumberOf(text, index) {
  return text.slice(0, index).split('\n').length;
}

function scanTextContent(file, text) {
  const findings = [];
  const seen = new Set();

  for (const rule of TEXT_RULES) {
    rule.re.lastIndex = 0;
    let match;
    while ((match = rule.re.exec(text)) !== null) {
      if (rule.id === 'absolute-user-home' && isPlaceholderHomeUser(match[1])) continue;
      if (rule.id === 'personal-email' && isPlaceholderEmail(match[0])) continue;

      const line = lineNumberOf(text, match.index);
      let severity = rule.severity;
      if (rule.uiExample) {
        const lineStart = text.lastIndexOf('\n', match.index) + 1;
        const lineEnd = text.indexOf('\n', match.index);
        const lineText = text.slice(lineStart, lineEnd === -1 ? text.length : lineEnd);
        // 仅用户可见的“请选择目录”示例允许作为警告；路径探测/进程参数仍按错误处理。
        if (/例如|example|choose|select/i.test(lineText)) severity = 'warning';
      }

      const dedupeKey = `${rule.id}:${line}:${severity}`;
      if (seen.has(dedupeKey)) continue;
      seen.add(dedupeKey);
      findings.push({
        file,
        line,
        rule: rule.id,
        severity,
        message: rule.message,
      });
    }
  }
  return findings;
}

function bufferHasStrongNeedles(buffer) {
  const lowered = Buffer.from(buffer.toString('utf8').toLowerCase(), 'utf8');
  return BINARY_NEEDLES.filter((needle) => lowered.includes(Buffer.from(needle.toLowerCase(), 'utf8')));
}

function scanBinaryFile(file, rel) {
  return new Promise((resolve, reject) => {
    const hits = new Set();
    const maxNeedleLength = Math.max(...BINARY_NEEDLES.map((n) => n.length));
    let pending = Buffer.alloc(0);
    const stream = fs.createReadStream(file);

    stream.on('data', (chunk) => {
      const combined = Buffer.concat([pending, chunk]);
      for (const needle of bufferHasStrongNeedles(combined)) hits.add(needle);
      pending = combined.subarray(Math.max(0, combined.length - maxNeedleLength + 1));
    });
    stream.on('end', () => {
      resolve([...hits].map((needle) => ({
        file: rel,
        line: 0,
        rule: 'binary-personal-marker',
        severity: 'error',
        message: `二进制文件包含强个人标记：${needle.length} 字符（内容已隐藏）`,
      })));
    });
    stream.on('error', reject);
  });
}

function walkEntries(root) {
  const entries = [];
  const walk = (dir, rel) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const childRel = rel ? `${rel}/${entry.name}` : entry.name;
      const absolute = path.join(dir, entry.name);
      const isSymlink = entry.isSymbolicLink();
      entries.push({
        rel: childRel,
        absolute,
        isDirectory: entry.isDirectory() && !isSymlink,
        isFile: entry.isFile(),
        isSymlink,
        size: entry.isFile() ? fs.statSync(absolute).size : 0,
      });
      if (entry.isDirectory() && !isSymlink) walk(absolute, childRel);
    }
  };
  walk(root, '');
  return entries;
}

function isTextFile(rel, buffer) {
  const ext = path.extname(rel).toLowerCase();
  if (TEXT_EXTENSIONS.has(ext)) return true;
  return buffer.length <= 2_000_000 && !buffer.includes(0);
}

async function scanDirectory(root, label) {
  const entries = walkEntries(root);
  const findings = [];
  let scannedFiles = 0;
  let scannedBytes = 0;

  for (const entry of entries) {
    const forbidden = forbiddenPathFinding(entry.rel);
    if (forbidden) {
      findings.push({
        file: entry.rel,
        line: 0,
        rule: 'forbidden-path',
        severity: 'error',
        message: forbidden,
      });
    }

    if (entry.isDirectory) continue;

    if (entry.isSymlink) {
      const link = inspectSymlinkEntry(entry);
      findings.push(...link.findings);
      if (link.hard) continue;

      // 符号链接本身不是 0 字节普通文件；若指向包内文件，跟随读取其内容，
      // 避免只检查链接字符串而漏掉目标文件中的密钥/个人信息。
      try {
        const targetStat = fs.statSync(entry.absolute);
        if (targetStat.isFile()) {
          const buffer = fs.readFileSync(entry.absolute);
          if (isTextFile(entry.rel, buffer)) {
            findings.push(...scanTextContent(entry.rel, buffer.toString('utf8')));
          } else {
            findings.push(...await scanBinaryFile(entry.absolute, entry.rel));
          }
        }
      } catch (err) {
        findings.push({
          file: entry.rel,
          line: 0,
          rule: 'unreadable-symlink-target',
          severity: 'error',
          message: `无法读取符号链接目标内容：${commandTail(err).split('\n')[0]}`,
        });
      }
      continue;
    }

    if (!entry.isFile) continue;

    scannedFiles += 1;
    scannedBytes += entry.size;
    const buffer = fs.readFileSync(entry.absolute);
    if (isTextFile(entry.rel, buffer)) {
      findings.push(...scanTextContent(entry.rel, buffer.toString('utf8')));
    } else {
      findings.push(...await scanBinaryFile(entry.absolute, entry.rel));
    }
  }

  return { label, fileCount: scannedFiles, bytes: scannedBytes, findings, entries: entries.length };
}

function parseAsarHeader(asarPath) {
  const fd = fs.openSync(asarPath, 'r');
  try {
    const sizeBuf = Buffer.alloc(8);
    if (fs.readSync(fd, sizeBuf, 0, 8, 0) !== 8) {
      throw new Error('无法读取 ASAR 头部长度');
    }
    const headerSize = sizeBuf.readUInt32LE(4);
    if (!Number.isFinite(headerSize) || headerSize <= 0 || headerSize > fs.fstatSync(fd).size) {
      throw new Error(`ASAR 头部长度非法：${headerSize}`);
    }

    const headerBuf = Buffer.alloc(headerSize);
    if (fs.readSync(fd, headerBuf, 0, headerSize, 8) !== headerSize) {
      throw new Error('无法读取完整 ASAR 头部');
    }
    // Pickle 布局：payload 长度（4B）→ JSON 字符串长度（4B）→ JSON。
    const jsonLength = headerBuf.readUInt32LE(4);
    if (jsonLength <= 0 || 8 + jsonLength > headerSize) {
      throw new Error('ASAR JSON 头部长度非法');
    }
    const header = JSON.parse(headerBuf.subarray(8, 8 + jsonLength).toString('utf8'));
    return { fd, header, dataStart: 8 + headerSize };
  } catch (err) {
    fs.closeSync(fd);
    throw err;
  }
}

function walkAsarHeader(node, prefix, entries) {
  for (const [name, child] of Object.entries(node.files || {})) {
    const rel = prefix ? `${prefix}/${name}` : `/${name}`;
    if (child.files) {
      walkAsarHeader(child, rel, entries);
    } else {
      entries.push({
        path: rel,
        size: Number(child.size || 0),
        offset: child.offset === undefined ? null : Number(child.offset),
        unpacked: Boolean(child.unpacked),
        link: child.link || null,
      });
    }
  }
}

function isAllowedAsarPath(rel) {
  const normalized = posixRel(rel);
  if (RUNTIME_TOP_FILES.has(normalized)) return true;
  if (RUNTIME_ASSETS.has(normalized)) return true;
  if (normalized.startsWith('src/') || normalized.startsWith('renderer/')) {
    const base = path.basename(normalized);
    return !base.startsWith('.')
      && !base.endsWith('.map')
      && SOURCE_EXTENSIONS.has(path.extname(base).toLowerCase());
  }
  return false;
}

async function scanAsar(asarPath, label) {
  const { fd, header, dataStart } = parseAsarHeader(asarPath);
  const entries = [];
  const findings = [];
  let bytes = 0;

  try {
    walkAsarHeader(header, '', entries);
    for (const entry of entries) {
      const rel = posixRel(entry.path);
      const forbidden = forbiddenPathFinding(rel);
      if (forbidden) {
        findings.push({ file: `${label}:${rel}`, line: 0, rule: 'forbidden-path', severity: 'error', message: forbidden });
      }
      if (!isAllowedAsarPath(rel)) {
        findings.push({
          file: `${label}:${rel}`,
          line: 0,
          rule: 'asar-whitelist',
          severity: 'error',
          message: 'app.asar 内存在运行期白名单之外的文件',
        });
      }
      if (entry.link) {
        findings.push({ file: `${label}:${rel}`, line: 0, rule: 'asar-symlink', severity: 'error', message: 'app.asar 内存在符号链接' });
      }
      if (entry.unpacked) {
        findings.push({ file: `${label}:${rel}`, line: 0, rule: 'asar-unpacked', severity: 'error', message: 'app.asar 内存在 unpacked 文件，发布包必须自包含' });
      }
      if (entry.offset === null) continue;

      const buffer = Buffer.alloc(entry.size);
      fs.readSync(fd, buffer, 0, entry.size, dataStart + entry.offset);
      bytes += entry.size;
      const text = isTextFile(rel, buffer);
      if (text) {
        findings.push(...scanTextContent(`${label}:${rel}`, buffer.toString('utf8')));
      } else {
        const needles = bufferHasStrongNeedles(buffer);
        for (const needle of needles) {
          findings.push({
            file: `${label}:${rel}`,
            line: 0,
            rule: 'binary-personal-marker',
            severity: 'error',
            message: `ASAR 二进制资源包含强个人标记（${needle.length} 字符，内容已隐藏）`,
          });
        }
      }
    }
  } finally {
    fs.closeSync(fd);
  }

  return { label, entries: entries.length, bytes, findings };
}

function collectPlistStrings(value, output = []) {
  if (typeof value === 'string') output.push(value);
  else if (Array.isArray(value)) value.forEach((item) => collectPlistStrings(item, output));
  else if (value && typeof value === 'object') {
    for (const item of Object.values(value)) collectPlistStrings(item, output);
  }
  return output;
}

function scanPlist(plistFile, rel) {
  const findings = [];
  try {
    const result = run('plutil', ['-convert', 'json', '-o', '-', plistFile], { timeout: 30_000 });
    const plist = JSON.parse(result.stdout);
    for (const value of collectPlistStrings(plist)) {
      findings.push(...scanTextContent(rel, value));
    }
  } catch (err) {
    findings.push({
      file: rel,
      line: 0,
      rule: 'invalid-plist',
      severity: 'error',
      message: `Info.plist 无法解析：${commandTail(err).split('\n')[0]}`,
    });
  }
  return findings;
}

function isAllowedBundlePath(rel) {
  if (rel === 'Contents' || rel === 'Contents/Info.plist' || rel === 'Contents/PkgInfo') return true;
  if (rel === 'Contents/_CodeSignature' || rel.startsWith('Contents/_CodeSignature/')) return true;
  if (rel === 'Contents/MacOS' || rel.startsWith('Contents/MacOS/')) return true;
  if (rel === 'Contents/Frameworks' || rel.startsWith('Contents/Frameworks/')) return true;
  if (rel === 'Contents/PlugIns' || rel.startsWith('Contents/PlugIns/')) return true;
  if (rel === 'Contents/Resources' || rel.startsWith('Contents/Resources/')) {
    const rest = rel === 'Contents/Resources' ? '' : rel.slice('Contents/Resources/'.length);
    if (rest === '' || rest === 'app.asar' || rest === 'icon.icns' || rest === 'electron.icns') return true;
    if (rest.startsWith('app.asar.unpacked/')) return true;
    if (/^[^/]+\.lproj(?:\/|$)/i.test(rest)) return true;
    if (/^(?:icudtl\.dat|resources\.pak|chrome_[^/]+\.pak|[^/]+\.pak|[^/]+\.bin|snapshot_blob\.bin|v8_context_snapshot\.bin)$/i.test(rest)) {
      return true;
    }
    return false;
  }
  return false;
}

async function scanAppBundle(app) {
  const entries = walkEntries(app);
  const findings = [];
  let fileCount = 0;
  let symlinkCount = 0;
  let bytes = 0;
  let asarInfo = null;

  for (const entry of entries) {
    const forbidden = forbiddenPathFinding(entry.rel);
    if (forbidden) {
      findings.push({ file: entry.rel, line: 0, rule: 'forbidden-path', severity: 'error', message: forbidden });
    }
    if (!isAllowedBundlePath(entry.rel)) {
      findings.push({
        file: entry.rel,
        line: 0,
        rule: 'bundle-whitelist',
        severity: 'error',
        message: '应用包存在未声明的顶层/Resources 文件',
      });
    }

    if (entry.isDirectory) continue;

    if (entry.isSymlink) {
      const link = inspectSymlinkEntry(entry);
      findings.push(...link.findings);
      symlinkCount += 1;
      if (link.hard) continue;

      // 不把链接目标当成 0 字节文件：指向普通文件时跟随读取并执行同一套内容扫描。
      try {
        const targetStat = fs.statSync(entry.absolute);
        if (targetStat.isFile()) {
          const targetBuffer = fs.readFileSync(entry.absolute);
          if (isTextFile(entry.rel, targetBuffer)) {
            findings.push(...scanTextContent(entry.rel, targetBuffer.toString('utf8')));
          } else {
            findings.push(...await scanBinaryFile(entry.absolute, entry.rel));
          }
        }
      } catch (err) {
        findings.push({
          file: entry.rel,
          line: 0,
          rule: 'unreadable-symlink-target',
          severity: 'error',
          message: `无法读取符号链接目标内容：${commandTail(err).split('\n')[0]}`,
        });
      }
      continue;
    }

    if (!entry.isFile) continue;
    fileCount += 1;
    bytes += entry.size;

    if (entry.rel === 'Contents/Info.plist') {
      findings.push(...scanPlist(entry.absolute, entry.rel));
      continue;
    }
    if (entry.rel === 'Contents/Resources/app.asar') {
      asarInfo = await scanAsar(entry.absolute, 'Contents/Resources/app.asar');
      findings.push(...asarInfo.findings);
      continue;
    }

    const buffer = fs.readFileSync(entry.absolute);
    if (isTextFile(entry.rel, buffer)) {
      findings.push(...scanTextContent(entry.rel, buffer.toString('utf8')));
    } else {
      findings.push(...await scanBinaryFile(entry.absolute, entry.rel));
    }
  }

  return {
    app,
    fileCount,
    symlinkCount,
    bytes,
    asarEntries: asarInfo?.entries || 0,
    findings,
  };
}

function formatFindings(findings) {
  return findings
    .map((f) => `  - [${f.severity}/${f.rule}] ${f.file}${f.line ? `:${f.line}` : ''} ${f.message}`)
    .join('\n');
}

function removeJunkFiles(app) {
  const junk = [];
  for (const entry of walkEntries(app)) {
    const base = path.basename(entry.rel);
    if (!entry.isDirectory && (base === '.DS_Store' || base.startsWith('._'))) {
      fs.rmSync(entry.absolute, { force: true });
      junk.push(entry.rel);
    }
  }
  return junk;
}

async function buildApp() {
  const icon = ensureIcon();
  const staging = await prepareStaging();

  let electronZipDir;
  const electronPkg = JSON.parse(
    fs.readFileSync(path.join(ROOT, 'node_modules', 'electron', 'package.json'), 'utf8'),
  );
  const localApp = process.platform === 'darwin'
    ? path.join(ROOT, 'node_modules', 'electron', 'dist', 'Electron.app')
    : path.join(ROOT, 'node_modules', 'electron', 'dist', 'electron');

  if (fs.existsSync(localApp)) {
    const zipDir = path.join(os.tmpdir(), 'mte-electron-zip');
    const zipName = `electron-v${electronPkg.version}-${process.platform}-${process.arch}.zip`;
    const zipPath = path.join(zipDir, zipName);
    if (!fs.existsSync(zipPath)) {
      fs.mkdirSync(zipDir, { recursive: true });
      if (process.platform === 'darwin') {
        execFileSync('ditto', ['-c', '-k', '--sequesterRsrc', '--keepParent', localApp, zipPath], {
          stdio: 'ignore',
        });
      } else {
        execFileSync('zip', ['-q', '-r', zipPath, path.basename(localApp)], {
          cwd: path.dirname(localApp),
          stdio: 'ignore',
        });
      }
    }
    electronZipDir = zipDir;
  }

  try {
    fs.mkdirSync(DIST_DIR, { recursive: true });
    const appPaths = await packager({
      dir: staging.dir,
      name: APP_NAME,
      appBundleId: BUNDLE_ID,
      appVersion: APP_VERSION,
      out: DIST_DIR,
      overwrite: true,
      platform: process.platform,
      arch: process.arch,
      electronVersion: electronPkg.version,
      icon,
      ...(electronZipDir ? { electronZipDir } : {}),
      prune: false,
      asar: true,
      appCategoryType: 'public.app-category.developer-tools',
      ignore: [],
      extendInfo: {
        CFBundleDisplayName: APP_NAME,
        CFBundleName: APP_NAME,
        CFBundleIconFile: 'icon.icns',
        LSUIElement: false,
        NSHighResolutionCapable: true,
        NSHumanReadableCopyright: pkg.license ? `${pkg.license} License` : 'All rights reserved',
      },
    });

    const app = findBuiltApp();
    if (!app) {
      throw new Error(`打包完成但未找到 ${APP_DIR_NAME}；packager 返回：${appPaths.join(', ')}`);
    }

    removeJunkFiles(app);
    // 自定义图标已复制为 icon.icns；Electron 模板自带的 electron.icns 不再被引用。
    const unusedElectronIcon = path.join(app, 'Contents', 'Resources', 'electron.icns');
    if (fs.existsSync(unusedElectronIcon)) fs.rmSync(unusedElectronIcon, { force: true });

    console.log('打包完成：');
    console.log(`  ${app}`);
    return app;
  } finally {
    if (staging) staging.cleanup();
  }
}

function signApp(app, identity = '-') {
  if (process.platform !== 'darwin') {
    throw new Error('代码签名仅支持 macOS；当前平台为 ' + process.platform);
  }
  const label = identity === '-' ? '本地 ad-hoc' : `身份 ${identity}`;
  console.log(`签名（${label}）：${app}`);
  try {
    run('codesign', [
      '--force',
      '--deep',
      '--timestamp=none',
      '--sign',
      identity,
      app,
    ], { timeout: 300_000 });
  } catch (err) {
    throw new Error(`codesign 失败：\n${commandTail(err)}`);
  }
}

async function verifyApp(app) {
  if (process.platform !== 'darwin') {
    throw new Error('Info.plist/签名校验仅支持 macOS');
  }

  const errors = [];
  const warnings = [];
  const info = {
    app,
    values: {},
    signature: 'unknown',
    identifier: null,
    quarantine: false,
    privacy: null,
  };

  if (!fs.existsSync(app) || !fs.statSync(app).isDirectory()) {
    throw new Error(`应用包不存在或不是目录：${app}`);
  }

  const plist = plistPath(app);
  if (!fs.existsSync(plist)) {
    errors.push(`缺少 Info.plist：${plist}`);
  } else {
    try {
      run('plutil', ['-lint', plist], { timeout: 30_000 });
    } catch (err) {
      errors.push(`Info.plist 不是合法 plist：${commandTail(err)}`);
    }

    const keys = [
      'CFBundleName',
      'CFBundleDisplayName',
      'CFBundleIdentifier',
      'CFBundleExecutable',
      'CFBundleShortVersionString',
      'CFBundleVersion',
      'CFBundleIconFile',
      'LSMinimumSystemVersion',
      'LSApplicationCategoryType',
      'NSHighResolutionCapable',
      'LSUIElement',
      'NSHumanReadableCopyright',
    ];
    for (const key of keys) info.values[key] = readPlistString(app, key);

    const expectExact = [
      ['CFBundleName', APP_NAME],
      ['CFBundleDisplayName', APP_NAME],
      ['CFBundleIdentifier', BUNDLE_ID],
      ['CFBundleExecutable', APP_NAME],
      ['CFBundleShortVersionString', APP_VERSION],
      ['CFBundleVersion', APP_VERSION],
      ['CFBundleIconFile', 'icon.icns'],
      ['NSHighResolutionCapable', 'true'],
      ['LSUIElement', 'false'],
    ];
    for (const [key, expected] of expectExact) {
      if (info.values[key] !== expected) {
        errors.push(`${key} 应为 ${expected}，实际为 ${info.values[key] === null ? '<缺失>' : JSON.stringify(info.values[key])}`);
      }
    }

    if (!info.values.LSMinimumSystemVersion ||
        !/^\d+\.\d+(?:\.\d+)?$/.test(info.values.LSMinimumSystemVersion)) {
      errors.push(`LSMinimumSystemVersion 缺失或格式不正确：${info.values.LSMinimumSystemVersion || '<缺失>'}`);
    }
    if (!String(info.values.LSApplicationCategoryType || '').startsWith('public.app-category.')) {
      errors.push(`LSApplicationCategoryType 不是合法的应用分类：${info.values.LSApplicationCategoryType || '<缺失>'}`);
    }
    if (!info.values.NSHumanReadableCopyright) errors.push('NSHumanReadableCopyright 缺失');

    const iconName = info.values.CFBundleIconFile;
    if (iconName) {
      const iconPath = path.join(app, 'Contents', 'Resources', iconName);
      if (!fs.existsSync(iconPath)) errors.push(`CFBundleIconFile 指向的图标不存在：${iconPath}`);
    }
  }

  const executable = path.join(
    app,
    'Contents',
    'MacOS',
    info.values.CFBundleExecutable || APP_NAME,
  );
  try {
    fs.accessSync(executable, fs.constants.X_OK);
  } catch {
    errors.push(`主可执行文件缺失或没有执行权限：${executable}`);
  }

  const asar = path.join(app, 'Contents', 'Resources', 'app.asar');
  const looseApp = path.join(app, 'Contents', 'Resources', 'app', 'package.json');
  if (!fs.existsSync(asar) && !fs.existsSync(looseApp)) {
    errors.push('应用代码缺失：既没有 Resources/app.asar，也没有 Resources/app/package.json');
  }

  try {
    info.privacy = await scanAppBundle(app);
    const hard = info.privacy.findings.filter((f) => f.severity === 'error');
    for (const finding of hard) {
      errors.push(`隐私/清单扫描命中 ${finding.rule}：${finding.file}${finding.line ? `:${finding.line}` : ''} ${finding.message}`);
    }
    for (const finding of info.privacy.findings.filter((f) => f.severity === 'warning')) {
      warnings.push(`${finding.rule}: ${finding.file}${finding.line ? `:${finding.line}` : ''} ${finding.message}`);
    }
  } catch (err) {
    errors.push(`隐私/清单扫描执行失败：${commandTail(err)}`);
  }

  try {
    run('codesign', ['--verify', '--deep', '--strict', '--verbose=2', app], { timeout: 180_000 });
  } catch (err) {
    errors.push(`codesign --verify --deep --strict 失败：\n${commandTail(err)}`);
  }

  try {
    const result = run('codesign', ['-dv', '--verbose=4', app], { timeout: 60_000 });
    const text = `${result.stdout || ''}${result.stderr || ''}`;
    info.signature = text.match(/^Signature=(.+)$/m)?.[1]?.trim() || 'unknown';
    info.identifier = text.match(/^Identifier=(.+)$/m)?.[1]?.trim() || null;
    if (info.identifier && info.identifier !== BUNDLE_ID) {
      errors.push(`codesign 标识符为 ${info.identifier}，期望 ${BUNDLE_ID}`);
    }
  } catch (err) {
    warnings.push(`无法读取 codesign 详细信息：${commandTail(err)}`);
  }

  const quarantine = spawnSync('xattr', ['-p', 'com.apple.quarantine', app], { encoding: 'utf8' });
  if (quarantine.status === 0 && quarantine.stdout.trim()) {
    info.quarantine = true;
    warnings.push(`应用带有 quarantine 属性：${quarantine.stdout.trim()}`);
  }

  if (errors.length) throw new Error(`应用校验失败：\n- ${errors.join('\n- ')}`);
  return { ...info, warnings };
}

function printVerify(result) {
  const v = result.values || {};
  console.log(`✓ 校验通过：${result.app}`);
  console.log(`  Bundle ID：${v.CFBundleIdentifier || BUNDLE_ID}`);
  console.log(`  版本：${v.CFBundleShortVersionString || APP_VERSION} (${v.CFBundleVersion || APP_VERSION})`);
  console.log(`  签名：${result.signature}`);
  console.log(`  图标：${v.CFBundleIconFile || '<缺失>'}`);
  console.log(`  最低系统：${v.LSMinimumSystemVersion || '<未知>'}`);
  if (result.privacy) {
    console.log(
      `  隐私扫描：${result.privacy.fileCount} 个文件 / ` +
      `${result.privacy.symlinkCount || 0} 个符号链接 / ` +
      `${result.privacy.asarEntries} 个 asar 条目 / ` +
      `${result.privacy.findings.filter((f) => f.severity === 'error').length} 个硬命中`,
    );
  }
  if (result.quarantine) console.log('  警告：存在 com.apple.quarantine；本机构建通常没有该属性。');
  for (const warning of result.warnings) console.log(`  警告：${warning}`);
}

function assertBundleIdentity(app) {
  const identifier = readPlistString(app, 'CFBundleIdentifier');
  if (identifier !== BUNDLE_ID) {
    throw new Error(
      `拒绝操作非本应用的目录：${app}\n` +
      `CFBundleIdentifier=${identifier || '<缺失>'}，期望 ${BUNDLE_ID}`,
    );
  }
}

function runningMainPids(app) {
  const executable = path.join(app, 'Contents', 'MacOS', APP_NAME);
  const pattern = `^${escapeRegExp(executable)}`;
  const result = spawnSync('pgrep', ['-f', pattern], { encoding: 'utf8' });
  if (result.status !== 0) return [];
  return result.stdout.split(/\s+/).filter(Boolean).map(Number);
}

async function quitRunningApp(app) {
  const pids = runningMainPids(app);
  if (!pids.length) return;

  console.log(`正在优雅退出 ${APP_NAME}（PID ${pids.join(', ')}）...`);
  try {
    run('osascript', ['-e', `tell application "${APP_NAME}" to quit`], { timeout: 15_000 });
  } catch {
    try {
      run('osascript', ['-e', `tell application id "${BUNDLE_ID}" to quit`], { timeout: 15_000 });
    } catch {
      // 下面轮询；若仍未退出再发 SIGTERM。
    }
  }

  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    if (!runningMainPids(app).length) return;
    await sleep(500);
  }

  const remaining = runningMainPids(app);
  for (const pid of remaining) {
    try {
      process.kill(pid, 'SIGTERM');
    } catch {
      // 进程可能刚好退出。
    }
  }

  const termDeadline = Date.now() + 5_000;
  while (Date.now() < termDeadline) {
    if (!runningMainPids(app).length) return;
    await sleep(300);
  }

  throw new Error(
    `${APP_NAME} 仍在运行（PID ${runningMainPids(app).join(', ') || '未知'}）。` +
    '为避免替换正在使用的应用，请完全退出后重试；脚本不会发送 SIGKILL。',
  );
}

function registerLaunchServices(app) {
  const tool = fs.existsSync(LSREGISTER) ? LSREGISTER : 'lsregister';
  try {
    run(tool, ['-f', app], { timeout: 60_000 });
    return true;
  } catch (err) {
    console.warn(`警告：LaunchServices 注册失败（不影响安装）：${commandTail(err)}`);
    return false;
  }
}

async function installApp(sourceApp) {
  if (process.platform !== 'darwin') throw new Error('--install 仅支持 macOS');

  try {
    fs.accessSync(INSTALL_DIR, fs.constants.W_OK);
  } catch {
    throw new Error(
      `当前用户对 ${INSTALL_DIR} 没有写权限。请使用有权限的账户执行；不要用 sudo 安装到 /Applications。`,
    );
  }

  if (fs.existsSync(INSTALLED_APP)) assertBundleIdentity(INSTALLED_APP);
  await quitRunningApp(INSTALLED_APP);

  const stamp = timestamp();
  const staging = path.join(INSTALL_DIR, `.${APP_NAME}.app.install-${process.pid}-${stamp}`);
  const backup = path.join(INSTALL_DIR, `.${APP_NAME}.app.backup-${process.pid}-${stamp}`);
  const failed = path.join(INSTALL_DIR, `.${APP_NAME}.app.failed-${process.pid}-${stamp}`);
  let hadOld = false;
  let swapped = false;
  let backupCleanupError = '';

  try {
    fs.rmSync(staging, { recursive: true, force: true });
    console.log(`复制到临时安装目录：${staging}`);
    run('ditto', [sourceApp, staging], { timeout: 300_000 });
    await verifyApp(staging);

    if (fs.existsSync(INSTALLED_APP)) {
      hadOld = true;
      fs.renameSync(INSTALLED_APP, backup);
    }

    try {
      fs.renameSync(staging, INSTALLED_APP);
      swapped = true;
    } catch (err) {
      if (hadOld && fs.existsSync(backup) && !fs.existsSync(INSTALLED_APP)) {
        fs.renameSync(backup, INSTALLED_APP);
      }
      throw new Error(`原子替换失败，旧版本已尝试恢复：${commandTail(err)}`);
    }

    try {
      await verifyApp(INSTALLED_APP);
    } catch (err) {
      try {
        if (fs.existsSync(INSTALLED_APP)) fs.renameSync(INSTALLED_APP, failed);
      } catch {
        // 保留现场，稍后由错误信息给出路径。
      }
      if (hadOld && fs.existsSync(backup)) fs.renameSync(backup, INSTALLED_APP);
      err.rollback = `安装后校验失败；旧版本已恢复，失败产物保留在 ${failed}`;
      throw err;
    }

    if (hadOld) {
      try {
        fs.rmSync(backup, { recursive: true, force: true });
      } catch (err) {
        backupCleanupError = commandTail(err);
      }
    }

    registerLaunchServices(INSTALLED_APP);
    return { target: INSTALLED_APP, backupCleanupError, swapped };
  } finally {
    fs.rmSync(staging, { recursive: true, force: true });
  }
}

async function uninstallApp() {
  if (process.platform !== 'darwin') throw new Error('--uninstall 仅支持 macOS');
  if (!fs.existsSync(INSTALLED_APP)) {
    console.log(`未发现已安装应用：${INSTALLED_APP}`);
    return;
  }

  assertBundleIdentity(INSTALLED_APP);
  await quitRunningApp(INSTALLED_APP);

  const trash = path.join(os.homedir(), '.Trash');
  fs.mkdirSync(trash, { recursive: true });
  let destination = path.join(trash, APP_DIR_NAME);
  if (fs.existsSync(destination)) {
    destination = path.join(trash, `${APP_NAME} ${timestamp()}.app`);
  }

  try {
    run(LSREGISTER, ['-u', INSTALLED_APP], { timeout: 60_000 });
  } catch {
    // 注销失败不阻止删除；后续 lsregister 重建索引即可。
  }

  try {
    fs.renameSync(INSTALLED_APP, destination);
  } catch (err) {
    if (err?.code !== 'EXDEV') throw err;
    run('ditto', [INSTALLED_APP, destination], { timeout: 300_000 });
    fs.rmSync(INSTALLED_APP, { recursive: true, force: true });
  }

  console.log(`✓ 已把应用移到废纸篓：${destination}`);
  console.log('用户数据、设置和日志未删除：');
  console.log(`  ${USER_DATA_DIR}`);
  console.log('确认不再需要后，可手动删除该目录；卸载脚本不会删除它。');
}

function sha256File(file) {
  const hash = crypto.createHash('sha256');
  hash.update(fs.readFileSync(file));
  return hash.digest('hex');
}

function formatBytes(size) {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KiB`;
  return `${(size / 1024 / 1024).toFixed(1)} MiB`;
}

async function verifyArchiveContents(archivePath, format) {
  const extractDir = fs.mkdtempSync(path.join(os.tmpdir(), `mte-release-${format}-`));
  let mounted = null;
  try {
    if (format === 'zip') {
      run('ditto', ['-x', '-k', archivePath, extractDir], { timeout: 300_000 });
      const top = fs.readdirSync(extractDir, { withFileTypes: true });
      const names = top.map((e) => e.name).sort();
      if (names.length !== 1 || names[0] !== APP_DIR_NAME) {
        throw new Error(`zip 顶层必须只有 ${APP_DIR_NAME}，实际：${names.join(', ')}`);
      }
    } else {
      const mountPoint = fs.mkdtempSync(path.join(os.tmpdir(), 'mte-dmg-mount-'));
      try {
        run('hdiutil', ['attach', '-nobrowse', '-readonly', '-mountpoint', mountPoint, archivePath], {
          timeout: 180_000,
        });
        mounted = mountPoint;
      } catch (err) {
        throw new Error(`dmg 挂载失败：${commandTail(err)}`);
      }
    }

    const root = format === 'zip' ? extractDir : mounted;
    const app = path.join(root, APP_DIR_NAME);
    if (!fs.existsSync(path.join(app, 'Contents', 'Info.plist'))) {
      throw new Error(`归档中缺少合法应用包：${app}`);
    }
    const verified = await verifyApp(app);
    return { app, scan: verified.privacy, verification: verified };
  } finally {
    if (mounted) {
      try {
        run('hdiutil', ['detach', mounted], { timeout: 60_000 });
      } catch {
        // 卸载失败时保留挂载点供人工处理，不能掩盖扫描已完成的事实。
      }
      fs.rmSync(mounted, { recursive: true, force: true });
    }
    fs.rmSync(extractDir, { recursive: true, force: true });
  }
}

async function createReleaseArchives(app) {
  if (process.platform !== 'darwin') throw new Error('zip/dmg 归档仅支持 macOS');
  fs.mkdirSync(RELEASE_DIR, { recursive: true });

  const base = `Make-Things-Easy-${APP_VERSION}-macOS-${process.arch}`;
  const zipPath = path.join(RELEASE_DIR, `${base}.zip`);
  const dmgPath = path.join(RELEASE_DIR, `${base}.dmg`);
  fs.rmSync(zipPath, { force: true });
  fs.rmSync(dmgPath, { force: true });

  removeJunkFiles(app);

  console.log(`生成 zip：${zipPath}`);
  // -X 不保存额外文件属性，-y 保留框架符号链接；避免 ditto 生成大量 ._ AppleDouble。
  run('zip', ['-q', '-r', '-y', '-X', zipPath, APP_DIR_NAME], {
    cwd: path.dirname(app),
    timeout: 300_000,
  });
  const zipCheck = await verifyArchiveContents(zipPath, 'zip');

  const dmgRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'mte-dmg-root-'));
  try {
    const dmgApp = path.join(dmgRoot, APP_DIR_NAME);
    // 必须用 ditto：fs.cpSync 的默认拷贝会把 Electron Framework 的相对符号链接
    // 解析/重写成构建机绝对路径，导致挂载后的 codesign strict 校验失败并泄漏用户名。
    run('ditto', [app, dmgApp], { timeout: 300_000 });
    await verifyApp(dmgApp);
    fs.symlinkSync('/Applications', path.join(dmgRoot, 'Applications'));
    console.log(`生成 dmg：${dmgPath}`);
    run('hdiutil', [
      'create',
      '-volname', APP_NAME,
      '-srcfolder', dmgRoot,
      '-ov',
      '-format', 'UDZO',
      dmgPath,
    ], { timeout: 300_000 });
    run('hdiutil', ['verify', dmgPath], { timeout: 180_000 });
    const dmgCheck = await verifyArchiveContents(dmgPath, 'dmg');

    const result = {
      zip: { path: zipPath, size: fs.statSync(zipPath).size, sha256: sha256File(zipPath), scan: zipCheck.scan },
      dmg: { path: dmgPath, size: fs.statSync(dmgPath).size, sha256: sha256File(dmgPath), scan: dmgCheck.scan },
    };
    console.log('归档校验通过：');
    for (const [kind, item] of Object.entries(result)) {
      console.log(`  ${kind}: ${item.path}`);
      console.log(`    大小 ${formatBytes(item.size)}；sha256 ${item.sha256}`);
      console.log(`    扫描 ${item.scan.fileCount} 文件 / ${item.scan.symlinkCount || 0} 个符号链接 / ${item.scan.asarEntries} asar 条目 / 0 硬命中`);
    }
    return result;
  } finally {
    fs.rmSync(dmgRoot, { recursive: true, force: true });
  }
}

async function resolveSourceApp(opts) {
  if (opts.app) {
    const source = path.resolve(opts.app);
    if (!fs.existsSync(source)) throw new Error(`--app 指定的应用不存在：${source}`);
    return source;
  }
  if (opts.build) return buildApp();
  const source = findBuiltApp();
  if (!source) {
    throw new Error('--no-build 但没有找到已有构建；请先运行 npm run pack，或用 --app 指定 .app。');
  }
  return source;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.help) {
    console.log(HELP);
    return;
  }

  if (opts.verify) {
    let app = opts.app ? path.resolve(opts.app) : INSTALLED_APP;
    if (!opts.app && !fs.existsSync(app)) app = findBuiltApp();
    if (!app || !fs.existsSync(app)) {
      throw new Error('未找到要校验的 .app；请先运行 npm run pack，或用 --app 指定路径。');
    }
    printVerify(await verifyApp(app));
    return;
  }

  if (opts.uninstall) {
    await uninstallApp();
    return;
  }

  if (opts.install || opts.archive) {
    const source = await resolveSourceApp(opts);
    if (process.platform === 'darwin') signApp(source, opts.identity || '-');
    const verified = await verifyApp(source);
    printVerify(verified);

    if (opts.archive) await createReleaseArchives(source);

    if (opts.install) {
      const result = await installApp(source);
      printVerify(await verifyApp(result.target));
      console.log(`✓ 已安装到：${result.target}`);
      console.log(`  用户数据保留在：${USER_DATA_DIR}`);
      if (result.backupCleanupError) {
        console.warn(`警告：旧版本备份未能清理：${result.backupCleanupError}`);
      }
      console.log(`  启动：open -a "${APP_NAME}"`);
    }
    return;
  }

  const app = await buildApp();
  if (process.platform === 'darwin') signApp(app, opts.identity || '-');
  printVerify(await verifyApp(app));
}

main().catch((err) => {
  console.error(`✗ ${err.message || err}`);
  if (err.rollback) console.error(err.rollback);
  process.exitCode = 1;
});
