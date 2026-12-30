// make-icons.mjs — 纯 Node 生成应用图标与托盘模板（无外部依赖）
// 用法：node scripts/make-icons.mjs
// 产出：assets/icon.png、assets/icon.icns（macOS）、assets/trayTemplate.png(@2x)
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

// ── PNG 编码 ──────────────────────────────────────────────────────
const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body), 0);
  return Buffer.concat([len, body, crc]);
}

function encodePng(width, height, rgba) {
  const stride = width * 4;
  const raw = Buffer.alloc((stride + 1) * height);
  for (let y = 0; y < height; y += 1) {
    raw[y * (stride + 1)] = 0;
    Buffer.from(rgba.buffer, rgba.byteOffset + y * stride, stride).copy(raw, y * (stride + 1) + 1);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

// ── SDF 与合成 ────────────────────────────────────────────────────
const clamp01 = (v) => (v < 0 ? 0 : v > 1 ? 1 : v);
const mix = (a, b, t) => a + (b - a) * t;
const mixColor = (a, b, t) => [mix(a[0], b[0], t), mix(a[1], b[1], t), mix(a[2], b[2], t)];

function sdRoundedRect(x, y, cx, cy, hw, hh, r) {
  const dx = Math.abs(x - cx) - (hw - r);
  const dy = Math.abs(y - cy) - (hh - r);
  const ox = Math.max(dx, 0);
  const oy = Math.max(dy, 0);
  return Math.hypot(ox, oy) + Math.min(Math.max(dx, dy), 0) - r;
}

function sdCircle(x, y, cx, cy, r) {
  return Math.hypot(x - cx, y - cy) - r;
}

function sdCapsule(x, y, ax, ay, bx, by, r) {
  const vx = bx - ax;
  const vy = by - ay;
  const wx = x - ax;
  const wy = y - ay;
  const len2 = vx * vx + vy * vy || 1;
  const t = clamp01((wx * vx + wy * vy) / len2);
  return Math.hypot(wx - vx * t, wy - vy * t) - r;
}

function blendPixel(rgba, i, color, alpha) {
  const a = clamp01(alpha);
  if (a <= 0) return;
  const da = rgba[i + 3] / 255;
  const outA = a + da * (1 - a);
  if (outA <= 0) return;
  for (let k = 0; k < 3; k += 1) {
    rgba[i + k] = Math.round((color[k] * a + rgba[i + k] * da * (1 - a)) / outA);
  }
  rgba[i + 3] = Math.round(outA * 255);
}

// ── 应用图标（1024，带透明圆角）─────────────────────────────────
function renderAppIcon(size) {
  const rgba = new Uint8ClampedArray(size * size * 4);
  const s = size / 1024;
  const cx = 512 * s;
  const cy = 512 * s;
  const half = 448 * s;
  const radius = 224 * s;
  const paper = [236, 228, 212];
  const accent = [209, 103, 63];
  const bgTop = [40, 34, 27];
  const bgBottom = [18, 17, 14];
  const aa = Math.max(0.75, 1.1 / Math.max(0.5, s));

  const nodes = [
    { x: 512, y: 360, r: 76, color: accent },
    { x: 322, y: 654, r: 56, color: paper },
    { x: 512, y: 690, r: 56, color: paper },
    { x: 702, y: 654, r: 56, color: paper },
  ].map((n) => ({ x: n.x * s, y: n.y * s, r: n.r * s, color: n.color }));
  const lines = [
    [512, 438, 512, 536],
    [512, 540, 324, 598],
    [512, 540, 700, 598],
    [512, 540, 512, 634],
  ].map(([ax, ay, bx, by]) => [ax * s, ay * s, bx * s, by * s, 24 * s]);

  for (let py = 0; py < size; py += 1) {
    for (let px = 0; px < size; px += 1) {
      const i = (py * size + px) * 4;
      const x = px + 0.5;
      const y = py + 0.5;
      const dBg = sdRoundedRect(x, y, cx, cy, half, half, radius);
      if (dBg > 1.5) continue;
      const bgCov = clamp01(0.5 - dBg / aa + 0.5);
      if (bgCov <= 0) continue;

      const t = clamp01(((x - (cx - half)) + (y - (cy - half))) / (2 * half * 2));
      let color = mixColor(bgTop, bgBottom, t);
      // 左上朱砂微光
      const glow = Math.max(0, 1 - Math.hypot(x - 400 * s, y - 300 * s) / (560 * s));
      color = mixColor(color, accent, glow * glow * 0.16);
      // 内描边
      if (dBg > -7 * s) {
        const ring = clamp01((dBg + 7 * s) / (2 * s));
        color = mixColor(color, paper, 0.07 * (1 - ring));
      }
      blendPixel(rgba, i, color, bgCov);

      // 连线
      for (const [ax, ay, bx, by, r] of lines) {
        const dl = sdCapsule(x, y, ax, ay, bx, by, r);
        const cov = clamp01(0.5 - dl / aa);
        if (cov > 0) blendPixel(rgba, i, paper, cov * 0.82);
      }
      // 节点
      for (const n of nodes) {
        const dn = sdCircle(x, y, n.x, n.y, n.r);
        const cov = clamp01(0.5 - dn / aa);
        if (cov <= 0) continue;
        if (n.color === accent) {
          const hl = Math.max(0, 1 - Math.hypot(x - (n.x - n.r * 0.28), y - (n.y - n.r * 0.3)) / (n.r * 1.7));
          const c = mixColor(n.color, [236, 150, 110], hl * hl * 0.32);
          blendPixel(rgba, i, c, cov);
        } else {
          blendPixel(rgba, i, n.color, cov * 0.94);
        }
      }
    }
  }
  return rgba;
}

// ── 托盘模板（透明底 + 单色黑）─────────────────────────────────
function renderTray(size) {
  const rgba = new Uint8ClampedArray(size * size * 4);
  const s = size / 36;
  const aa = Math.max(0.55, 0.9 / Math.max(0.5, s));
  const black = [0, 0, 0];
  const root = { x: 18 * s, y: 7.5 * s, r: 4.1 * s };
  const left = { x: 9 * s, y: 27.5 * s, r: 3.4 * s };
  const right = { x: 27 * s, y: 27.5 * s, r: 3.4 * s };
  const lines = [
    [18 * s, 11.2 * s, 18 * s, 18.2 * s, 1.7 * s],
    [18 * s, 18.2 * s, 9.4 * s, 24.4 * s, 1.7 * s],
    [18 * s, 18.2 * s, 26.6 * s, 24.4 * s, 1.7 * s],
  ];
  for (let py = 0; py < size; py += 1) {
    for (let px = 0; px < size; px += 1) {
      const i = (py * size + px) * 4;
      const x = px + 0.5;
      const y = py + 0.5;
      let cov = 0;
      for (const [ax, ay, bx, by, r] of lines) {
        cov = Math.max(cov, clamp01(0.5 - sdCapsule(x, y, ax, ay, bx, by, r) / aa));
      }
      for (const n of [root, left, right]) {
        const dn = sdCircle(x, y, n.x, n.y, n.r);
        // 镂空一点中心，让小尺寸也有层次
        const inner = sdCircle(x, y, n.x, n.y, n.r * 0.4);
        const ring = clamp01(0.5 - dn / aa) * (1 - clamp01(0.5 - inner / aa) * 0.55);
        cov = Math.max(cov, ring);
      }
      if (cov > 0) {
        rgba[i] = black[0];
        rgba[i + 1] = black[1];
        rgba[i + 2] = black[2];
        rgba[i + 3] = Math.round(cov * 255);
      }
    }
  }
  return rgba;
}

function writePng(file, size, rgba) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, encodePng(size, size, rgba));
  console.log(`✓ ${path.relative(ROOT, file)} (${size}×${size})`);
}

function buildIcns() {
  const iconset = path.join(ROOT, 'assets', 'icon.iconset');
  fs.rmSync(iconset, { recursive: true, force: true });
  fs.mkdirSync(iconset, { recursive: true });
  const src = path.join(ROOT, 'assets', 'icon.png');
  const at = String.fromCharCode(64);
  const entries = [
    ['icon_16x16.png', 16], [`icon_16x16${at}2x.png`, 32],
    ['icon_32x32.png', 32], [`icon_32x32${at}2x.png`, 64],
    ['icon_128x128.png', 128], [`icon_128x128${at}2x.png`, 256],
    ['icon_256x256.png', 256], [`icon_256x256${at}2x.png`, 512],
    ['icon_512x512.png', 512], [`icon_512x512${at}2x.png`, 1024],
  ];
  for (const [name, px] of entries) {
    execFileSync('sips', ['-z', String(px), String(px), src, '--out', path.join(iconset, name)], { stdio: 'ignore' });
  }
  execFileSync('iconutil', ['-c', 'icns', iconset, '-o', path.join(ROOT, 'assets', 'icon.icns')]);
  fs.rmSync(iconset, { recursive: true, force: true });
  console.log('✓ assets/icon.icns');
}

const icon = renderAppIcon(1024);
writePng(path.join(ROOT, 'assets', 'icon.png'), 1024, icon);
writePng(path.join(ROOT, 'assets', 'trayTemplate.png'), 18, renderTray(18));
writePng(path.join(ROOT, 'assets', `trayTemplate${String.fromCharCode(64)}2x.png`), 36, renderTray(36));
if (process.platform === 'darwin') buildIcns();
else console.log('（非 macOS：跳过 icon.icns，打包时由 pack.mjs 回退到 icon.png）');
