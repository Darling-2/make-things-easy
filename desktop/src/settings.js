'use strict';

const fs = require('node:fs');
const path = require('node:path');

const DEFAULTS = {
  theme: 'dark',
  notify: true,
  pollMs: 4000,
  repoPath: '',
  pythonPath: '',
  bounds: null,
  sidebarCollapsed: false,
  lastView: 'cockpit',
  lastTopic: '',
};

class Settings {
  constructor(file) {
    this.file = file;
    this.data = { ...DEFAULTS };
    this.load();
  }

  load() {
    try {
      const raw = JSON.parse(fs.readFileSync(this.file, 'utf8'));
      if (raw && typeof raw === 'object') {
        this.data = { ...DEFAULTS, ...raw };
      }
    } catch {
      // 首次启动或文件损坏：退回默认值，不阻塞窗口
    }
  }

  save() {
    try {
      fs.mkdirSync(path.dirname(this.file), { recursive: true });
      fs.writeFileSync(this.file, JSON.stringify(this.data, null, 2));
    } catch {
      // 偏好写不进去不应让应用崩溃
    }
  }

  get(key) {
    return this.data[key];
  }

  set(key, value) {
    this.data[key] = value;
    this.save();
  }

  all() {
    return { ...this.data };
  }
}

module.exports = { Settings, DEFAULTS };
