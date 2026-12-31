'use strict';

const { contextBridge, ipcRenderer } = require('electron');

// The main process checks the sender URL before accepting bridge calls. The
// dashboard gets no filesystem, process, arbitrary command, or clipboard-read bridge.
contextBridge.exposeInMainWorld('gorgonaDesktop', Object.freeze({
  retry: () => ipcRenderer.invoke('gorgona:retry'),
  startService: () => ipcRenderer.invoke('gorgona:start-service'),
  copyAccessLink: (value) => ipcRenderer.invoke('gorgona:copy-access-link', value),
}));
