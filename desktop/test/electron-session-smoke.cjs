'use strict';

// Read-only integration probe. Requires an already running local GORGONA API;
// never launches the monitoring service or reads its bearer credential.
const assert = require('node:assert/strict');
const { app, BrowserWindow, net, session } = require('electron');
const { probeSession } = require('../lib/session.cjs');
const origin = 'http://127.0.0.1:8765';
const watchdog = setTimeout(() => app.exit(1), 10000);
let stage = 'session bootstrap';

app.whenReady().then(async () => {
  const partition = session.fromPartition(`gorgona-session-smoke-${process.pid}`);
  assert.equal(await probeSession((options) => {
    return net.request(options);
  }, origin, partition), true);
  stage = 'HttpOnly cookie storage';
  const cookies = await partition.cookies.get({ url: origin });
  assert(cookies.some((cookie) => cookie.name === 'gorgona_session' && cookie.httpOnly));
  stage = 'renderer authenticated API';
  const window = new BrowserWindow({ show: false, webPreferences: {
    session: partition, sandbox: true, nodeIntegration: false, contextIsolation: true,
  } });
  await window.loadURL(`${origin}/api/status`);
  const status = JSON.parse(await window.webContents.executeJavaScript('document.body.innerText'));
  assert(Array.isArray(status.cameras), 'renderer did not receive authenticated API status');
  console.log(JSON.stringify({ session_bootstrap: 'PASS',
    renderer_cookie_auth: 'PASS', cameras: status.cameras.length,
    provider: status.ai?.provider }));
  window.destroy();
  clearTimeout(watchdog);
  app.exit(0);
}).catch((error) => {
  console.error(`session smoke failed at ${stage}: ${error.name}`);
  clearTimeout(watchdog);
  app.exit(1);
});
