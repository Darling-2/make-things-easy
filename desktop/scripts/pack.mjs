// pack.mjs — 用 @electron/packager 打出本机平台的 .app / 可执行目录
// 用法：npm run pack   （产物在 desktop/dist/，已 gitignore）
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { packager } from '@electron/packager';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));

const icns = path.join(ROOT, 'assets', 'icon.icns');
const png = path.join(ROOT, 'assets', 'icon.png');
if (process.platform === 'darwin' && !fs.existsSync(icns)) {
  // icon.icns 是生成物（不入库）：首次打包时按需生成
  execFileSync(process.execPath, [path.join(ROOT, 'scripts', 'make-icons.mjs')], { stdio: 'inherit' });
}
const icon = process.platform === 'darwin' && fs.existsSync(icns) ? icns : png;

// 优先复用本地已安装的 Electron 二进制，避免离线/限速环境下重复下载 ~100MB zip
let electronZipDir;
const electronPkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'node_modules', 'electron', 'package.json'), 'utf8'));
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
      execFileSync('ditto', ['-c', '-k', '--sequesterRsrc', '--keepParent', localApp, zipPath], { stdio: 'ignore' });
    } else {
      execFileSync('zip', ['-q', '-r', zipPath, path.basename(localApp)], { cwd: path.dirname(localApp) });
    }
  }
  electronZipDir = zipDir;
}

const out = path.join(ROOT, 'dist');
const appPaths = await packager({
  dir: ROOT,
  name: pkg.productName,
  appBundleId: 'dev.make-things-easy.desktop',
  appVersion: pkg.version,
  out,
  overwrite: true,
  platform: process.platform,
  arch: process.arch,
  icon,
  ...(electronZipDir ? { electronZipDir } : {}),
  prune: true,
  ignore: [
    /^\/dist($|\/)/,
    /^\/\.smoke($|\/)/,
    /^\/scripts($|\/)/,
    /^\/node_modules($|\/)/,
    /^\/README\.md$/,
    /^\/\.gitignore$/,
  ],
  extendInfo: {
    CFBundleName: pkg.productName,
    NSHumanReadableCopyright: 'MIT License',
  },
});

console.log('打包完成：');
for (const p of appPaths) console.log(`  ${p}`);
