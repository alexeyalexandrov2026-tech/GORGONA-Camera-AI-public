'use strict';

const { app, BrowserWindow, clipboard, dialog, ipcMain, Menu, net, session } = require('electron');
const { spawn, execFile } = require('node:child_process');
const runFile = require('node:util').promisify(execFile);
const { accessSync, constants } = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { permittedUrl, permittedRequest, localAssetUrl, configuredOrigin } = require('./lib/security.cjs');
const { probeSession } = require('./lib/session.cjs');
const { validAccessLink } = require('./lib/access-link.cjs');
let buildInfo;
try {
  buildInfo = require('./build-info.json');
} catch (error) {
  if (error.code !== 'MODULE_NOT_FOUND') throw error;
  buildInfo = { version: require('./package.json').version,
    commit: 'development', electron: process.versions.electron };
}

// Separate the validation profile, cookies and singleton before Electron takes its lock.
if (app.isPackaged) {
  const folder = path.basename(path.resolve(process.resourcesPath, '..', '..')).toLowerCase();
  if (['gorgona-rc-test', 'gorgona-release-validation'].includes(folder)) {
    const profile = path.join(app.getPath('appData'), folder);
    require('node:fs').mkdirSync(profile, { recursive: true });
    app.setPath('userData', profile);
    app.setPath('sessionData', profile);
  }
}

let serviceOrigin = 'http://127.0.0.1:8765';
// Development-only override lets the offline screen be exercised without
// interrupting the installed monitor or changing its configured port.
if (!app.isPackaged && process.env.GORGONA_DESKTOP_TEST_ORIGIN) {
  const candidate = new URL(process.env.GORGONA_DESKTOP_TEST_ORIGIN);
  if (candidate.protocol !== 'http:' || candidate.hostname !== '127.0.0.1' ||
      !candidate.port || candidate.username || candidate.password ||
      candidate.pathname !== '/' || candidate.search || candidate.hash) {
    throw new Error('Invalid development-only service origin');
  }
  serviceOrigin = candidate.origin;
}
let SERVICE_ORIGIN = app.isPackaged ? null : serviceOrigin;
const OFFLINE_FILES = ['offline.html', 'offline.css', 'offline.js']
  .map((name) => path.join(__dirname, name));
const OFFLINE_URL = pathToFileURL(OFFLINE_FILES[0]).href;
const PARTITION = 'persist:gorgona-desktop';
let window = null;

function installedRoot() {
  if (!app.isPackaged && process.env.GORGONA_DESKTOP_TEST_SERVICE_ROOT) {
    const candidate = process.env.GORGONA_DESKTOP_TEST_SERVICE_ROOT;
    if (!path.isAbsolute(candidate)) throw new Error('Test service root must be absolute');
    return path.resolve(candidate);
  }
  return app.isPackaged
    ? path.resolve(process.resourcesPath, '..', '..')
    : path.join(process.env.LOCALAPPDATA, 'Programs', 'GORGONA');
}

async function probeService() {
  if (app.isPackaged) {
    const root = installedRoot();
    try {
      const { stdout } = await runFile(path.join(root, 'runtime', 'python.exe'),
        ['-I', path.join(root, 'scripts', 'run_console.py'), 'dashboard-port'],
        { cwd: root, windowsHide: true, timeout: 10000, maxBuffer: 4096 });
      SERVICE_ORIGIN = configuredOrigin(stdout);
    } catch {
      SERVICE_ORIGIN = null;
      return false;
    }
  }
  return probeSession((options) => net.request(options), SERVICE_ORIGIN,
    session.fromPartition(PARTITION));
}

async function showOffline(target) {
  if (!target || target !== window || target.isDestroyed()) return;
  try {
    await target.loadFile(OFFLINE_FILES[0]);
  } catch {
    if (target === window && !target.isDestroyed()) {
      dialog.showErrorBox('GORGONA', 'Не удалось открыть страницу подключения.');
    }
  }
}

async function showAvailablePage(event) {
  const target = window;
  if (!target || target.isDestroyed()) return false;
  const ready = await probeService();
  if (target !== window || target.isDestroyed() || (event && !verifiedOfflineSender(event))) {
    return false;
  }
  if (ready) {
    try {
      await target.loadURL(`${SERVICE_ORIGIN}/`);
      return true;
    } catch {
      await showOffline(target);
    }
  } else if (!event) {
    await showOffline(target);
  }
  return false;
}

function verifiedOfflineSender(event) {
  return window && !window.isDestroyed() && event.sender === window.webContents &&
    event.sender.getURL() === OFFLINE_URL;
}

function launchInstalledService() {
  const root = installedRoot();
  const executable = path.join(root, 'runtime', 'pythonw.exe');
  const launcher = path.join(root, 'scripts', 'run_service.py');
  accessSync(executable, constants.F_OK);
  accessSync(launcher, constants.F_OK);
  return new Promise((resolve, reject) => {
    const child = spawn(executable, [launcher], {
      cwd: root, detached: true, windowsHide: true, stdio: 'ignore',
    });
    child.once('error', reject);
    child.once('spawn', () => {
      child.unref();
      resolve();
    });
  });
}

function createWindow() {
  Menu.setApplicationMenu(Menu.buildFromTemplate([{
    label: 'Help', submenu: [{ label: 'About GORGONA', click: () => {
      void dialog.showMessageBox({ type: 'info', title: 'About GORGONA',
        message: `GORGONA ${buildInfo.version}`,
        detail: `Build ${buildInfo.commit}\nElectron ${buildInfo.electron}\nAGPL-3.0-only\n` +
          `Corresponding source: ${path.join(installedRoot(), 'source', 'GORGONA-source.zip')}` });
    } }],
  }]));
  const isolatedSession = session.fromPartition(PARTITION);
  isolatedSession.setPermissionRequestHandler((_contents, _permission, callback) => {
    callback(false);
  });
  isolatedSession.setPermissionCheckHandler(() => false);
  isolatedSession.webRequest.onBeforeRequest((details, callback) => {
    callback({ cancel: !permittedRequest(details.url, SERVICE_ORIGIN, OFFLINE_FILES) });
  });

  window = new BrowserWindow({
    width: 1440, height: 900, minWidth: 900, minHeight: 600,
    title: 'GORGONA', backgroundColor: '#0b0e13', show: false,
    autoHideMenuBar: true,
    webPreferences: {
      partition: PARTITION,
      preload: path.join(__dirname, 'preload.cjs'),
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webviewTag: false,
    },
  });
  window.once('ready-to-show', () => window?.show());
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  const limitNavigation = event => {
    if (!permittedUrl(event.url, SERVICE_ORIGIN, [OFFLINE_FILES[0]])) {
      event.preventDefault();
    }
  };
  window.webContents.on('will-navigate', limitNavigation);
  window.webContents.on('will-redirect', limitNavigation);
  window.webContents.on('did-fail-load', (_event, code, _description, url, isMainFrame) => {
    if (isMainFrame && code !== -3 && !localAssetUrl(url, [OFFLINE_FILES[0]])) {
      void showOffline(window);
    }
  });
  window.on('closed', () => { window = null; });
  void showAvailablePage();
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (window?.isMinimized()) window.restore();
    window?.focus();
  });
  ipcMain.handle('gorgona:retry', async (event) => {
    if (!verifiedOfflineSender(event)) return false;
    return showAvailablePage(event);
  });
  ipcMain.handle('gorgona:start-service', async (event) => {
    if (!verifiedOfflineSender(event)) return false;
    try {
      await launchInstalledService();
      return true;
    } catch {
      return false;
    }
  });
  ipcMain.handle('gorgona:copy-access-link', async (event, value) => {
    if (!window || window.isDestroyed() || event.sender !== window.webContents ||
        event.senderFrame !== window.webContents.mainFrame ||
        event.senderFrame.url !== `${SERVICE_ORIGIN}/` || !validAccessLink(value)) return false;
    try {
      await clipboard.writeText(value);
      return true;
    } catch {
      return false;
    }
  });
  app.whenReady().then(createWindow);
  app.on('window-all-closed', () => app.quit());
}
