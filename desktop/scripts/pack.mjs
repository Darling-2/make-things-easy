// pack.mjs — 打包、签名、校验、安装与卸载 Make Things Easy 桌面端
//
// 常用命令：
//   node scripts/pack.mjs                 打包并在 macOS 上做本地 ad-hoc 签名/校验
//   node scripts/pack.mjs --install       打包、校验并原子安装到 /Applications
//   node scripts/pack.mjs --verify        校验已安装应用；不存在时校验最新 dist
//   node scripts/pack.mjs --uninstall     把 /Applications 中的应用移到废纸篓（保留用户数据）
//
// 可选参数：
//   --app PATH            对指定 .app 执行校验/安装，而不是使用本次构建产物
//   --no-build            --install 时复用已有 dist（配合 --app 或最近一次构建）
//   --identity ID         codesign 身份；默认本地 ad-hoc（-），也可用 MTE_CODESIGN_IDENTITY
//   -h, --help            显示帮助
//
// 设计约束：不使用 sudo、不修改系统 Gatekeeper、不注册登录项/LaunchAgent；
// 安装失败时尽量恢复旧版本，用户数据默认不删除。
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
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
const LSREGISTER = '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister';

const HELP = `Make Things Easy desktop packaging

Usage:
  node scripts/pack.mjs [options]

Options:
  --install              Build, sign, verify and atomically install into /Applications
  --verify               Verify the installed app, or the latest build in desktop/dist
  --uninstall            Move the installed .app to Trash; user data is retained
  --app PATH             Use an existing .app for --install/--verify
  --no-build             Do not rebuild when installing (use an existing dist or --app)
  --identity ID          codesign identity (default: local ad-hoc "-"; MTE_CODESIGN_IDENTITY)
  -h, --help             Show this help

Examples:
  npm run pack
  npm run pack:install
  npm run pack:verify
  npm run pack:uninstall
`;

function parseArgs(argv) {
  const opts = {
    install: false,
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

  if (opts.install && opts.uninstall) {
    throw new Error('--install 与 --uninstall 不能同时使用');
  }
  if (opts.verify && opts.uninstall) {
    throw new Error('--verify 与 --uninstall 不能同时使用');
  }
  if (opts.app && !opts.install && !opts.verify) {
    throw new Error('--app 只能与 --install 或 --verify 一起使用');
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
  const buildRoot = path.join(ROOT, 'dist');
  if (!fs.existsSync(buildRoot)) return null;

  const candidates = [];
  for (const entry of fs.readdirSync(buildRoot, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const dir = path.join(buildRoot, entry.name);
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
    // icon.icns 是生成物（不入库）：首次打包时按需生成。
    execFileSync(process.execPath, [path.join(ROOT, 'scripts', 'make-icons.mjs')], {
      stdio: 'inherit',
    });
  }
  return process.platform === 'darwin' && fs.existsSync(icns) ? icns : png;
}

async function buildApp() {
  const icon = ensureIcon();

  // 优先复用本地已安装的 Electron 二进制，避免离线/限速环境下重复下载 ~100MB zip。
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

  const out = path.join(ROOT, 'dist');
  const appPaths = await packager({
    dir: ROOT,
    name: APP_NAME,
    appBundleId: BUNDLE_ID,
    appVersion: APP_VERSION,
    out,
    overwrite: true,
    platform: process.platform,
    arch: process.arch,
    icon,
    ...(electronZipDir ? { electronZipDir } : {}),
    prune: true,
    asar: true,
    appCategoryType: 'public.app-category.developer-tools',
    ignore: [
      /^\/dist($|\/)/,
      /^\/\.smoke($|\/)/,
      /^\/scripts($|\/)/,
      /^\/node_modules($|\/)/,
      /^\/README\.md$/,
      /^\/\.gitignore$/,
    ],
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
  console.log('打包完成：');
  console.log(`  ${app}`);
  return app;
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

function verifyApp(app) {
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
    for (const key of keys) {
      info.values[key] = readPlistString(app, key);
    }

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
    if (!info.values.NSHumanReadableCopyright) {
      errors.push('NSHumanReadableCopyright 缺失');
    }

    const iconName = info.values.CFBundleIconFile;
    if (iconName) {
      const iconPath = path.join(app, 'Contents', 'Resources', iconName);
      if (!fs.existsSync(iconPath)) {
        errors.push(`CFBundleIconFile 指向的图标不存在：${iconPath}`);
      }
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

  for (const rel of [
    'Contents/Resources/scripts/agent-dashboard.py',
    'Contents/Resources/README.md',
    'Contents/Resources/package.json',
  ]) {
    if (fs.existsSync(path.join(app, rel))) {
      errors.push(`应用包内存在不应打包的仓库文件：${rel}`);
    }
  }

  try {
    run('codesign', ['--verify', '--deep', '--strict', '--verbose=2', app], {
      timeout: 180_000,
    });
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

  const quarantine = spawnSync('xattr', ['-p', 'com.apple.quarantine', app], {
    encoding: 'utf8',
  });
  if (quarantine.status === 0 && quarantine.stdout.trim()) {
    info.quarantine = true;
    warnings.push(`应用带有 quarantine 属性：${quarantine.stdout.trim()}`);
  }

  if (errors.length) {
    throw new Error(`应用校验失败：\n- ${errors.join('\n- ')}`);
  }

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
  if (result.quarantine) {
    console.log('  警告：存在 com.apple.quarantine；本机构建通常没有该属性。');
  }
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
  if (process.platform !== 'darwin') {
    throw new Error('--install 仅支持 macOS');
  }

  const appsDir = INSTALL_DIR;
  try {
    fs.accessSync(appsDir, fs.constants.W_OK);
  } catch {
    throw new Error(
      `当前用户对 ${appsDir} 没有写权限。请使用有权限的账户执行；不要用 sudo 安装到 /Applications。`,
    );
  }

  if (fs.existsSync(INSTALLED_APP)) {
    assertBundleIdentity(INSTALLED_APP);
  }
  await quitRunningApp(INSTALLED_APP);

  const stamp = timestamp();
  const staging = path.join(appsDir, `.${APP_NAME}.app.install-${process.pid}-${stamp}`);
  const backup = path.join(appsDir, `.${APP_NAME}.app.backup-${process.pid}-${stamp}`);
  const failed = path.join(appsDir, `.${APP_NAME}.app.failed-${process.pid}-${stamp}`);
  let hadOld = false;
  let swapped = false;
  let backupCleanupError = '';

  try {
    fs.rmSync(staging, { recursive: true, force: true });
    console.log(`复制到临时安装目录：${staging}`);
    run('ditto', [sourceApp, staging], { timeout: 300_000 });
    verifyApp(staging);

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
      verifyApp(INSTALLED_APP);
    } catch (err) {
      try {
        if (fs.existsSync(INSTALLED_APP)) fs.renameSync(INSTALLED_APP, failed);
      } catch {
        // 保留现场，稍后由错误信息给出路径。
      }
      if (hadOld && fs.existsSync(backup)) {
        fs.renameSync(backup, INSTALLED_APP);
      }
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
    return { target: INSTALLED_APP, backupCleanupError };
  } finally {
    fs.rmSync(staging, { recursive: true, force: true });
  }
}

async function uninstallApp() {
  if (process.platform !== 'darwin') {
    throw new Error('--uninstall 仅支持 macOS');
  }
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

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.help) {
    console.log(HELP);
    return;
  }

  if (opts.verify) {
    let app = opts.app ? path.resolve(opts.app) : INSTALLED_APP;
    if (!opts.app && !fs.existsSync(app)) {
      app = findBuiltApp();
    }
    if (!app || !fs.existsSync(app)) {
      throw new Error('未找到要校验的 .app；请先运行 npm run pack，或用 --app 指定路径。');
    }
    printVerify(verifyApp(app));
    return;
  }

  if (opts.uninstall) {
    await uninstallApp();
    return;
  }

  if (opts.install) {
    let source;
    if (opts.app) {
      source = path.resolve(opts.app);
      verifyApp(source);
    } else if (opts.build) {
      source = await buildApp();
      signApp(source, opts.identity || '-');
      printVerify(verifyApp(source));
    } else {
      source = findBuiltApp();
      if (!source) {
        throw new Error('--no-build 但没有找到已有构建；请先运行 npm run pack，或用 --app 指定 .app。');
      }
      signApp(source, opts.identity || '-');
      printVerify(verifyApp(source));
    }

    const result = await installApp(source);
    printVerify(verifyApp(result.target));
    console.log(`✓ 已安装到：${result.target}`);
    console.log(`  用户数据保留在：${USER_DATA_DIR}`);
    if (result.backupCleanupError) {
      console.warn(`警告：旧版本备份未能清理：${result.backupCleanupError}`);
    }
    console.log(`  启动：open -a "${APP_NAME}"`);
    return;
  }

  const app = await buildApp();
  if (process.platform === 'darwin') {
    signApp(app, opts.identity || '-');
  }
  printVerify(verifyApp(app));
}

main().catch((err) => {
  console.error(`✗ ${err.message || err}`);
  if (err.rollback) console.error(err.rollback);
  process.exitCode = 1;
});
