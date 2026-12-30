'use strict';

const { contextBridge, ipcRenderer } = require('electron');

function subscribe(channel, callback) {
  const handler = (_event, payload) => callback(payload);
  ipcRenderer.on(channel, handler);
  return () => ipcRenderer.removeListener(channel, handler);
}

contextBridge.exposeInMainWorld('mte', {
  api: {
    get: (path) => ipcRenderer.invoke('api:request', { method: 'GET', path }),
    post: (path, body) => ipcRenderer.invoke('api:request', { method: 'POST', path, body }),
  },
  app: {
    info: () => ipcRenderer.invoke('app:info'),
    pickRepo: () => ipcRenderer.invoke('app:pick-repo'),
    restartBackend: () => ipcRenderer.invoke('app:restart-backend'),
    reveal: (kind, name, rel) => ipcRenderer.invoke('app:reveal', { kind, name, rel }),
    openPath: (kind, name, rel) => ipcRenderer.invoke('app:open-path', { kind, name, rel }),
    openExternal: (url) => ipcRenderer.invoke('app:open-external', { url }),
    copy: (text) => ipcRenderer.invoke('app:copy', { text }),
    readFile: (kind, name, rel) => ipcRenderer.invoke('app:read-file', { kind, name, rel }),
    updateSummary: (summary) => ipcRenderer.invoke('app:update-summary', summary),
    openLogs: () => ipcRenderer.invoke('app:open-logs'),
    flow: (verb, topic, text) => ipcRenderer.invoke('app:flow', { verb, topic, text }),
    getSettings: () => ipcRenderer.invoke('settings:get'),
    setSetting: (key, value) => ipcRenderer.invoke('settings:set', { key, value }),
  },
  on: {
    backend: (cb) => subscribe('backend:state', cb),
    theme: (cb) => subscribe('theme:changed', cb),
    menu: (cb) => subscribe('menu:action', cb),
    navigate: (cb) => subscribe('navigate', cb),
  },
});
