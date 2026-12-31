'use strict';

// Real Electron UI + real zero-camera GORGONA service in a separate test root.
// Run only after creating build/lifecycle-lab. Never connects to the NVR.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { app, BrowserWindow } = require('electron');

const root = path.resolve(__dirname, '../../build/lifecycle-lab');
const origin = 'http://127.0.0.1:18865';
assert(fs.existsSync(path.join(root, 'config/gorgona.yaml')));
assert(/cameras:\s*\[\]/.test(fs.readFileSync(path.join(root, 'config/gorgona.yaml'), 'utf8')));
process.env.GORGONA_DESKTOP_TEST_ORIGIN = origin;
process.env.GORGONA_DESKTOP_TEST_SERVICE_ROOT = root;
fs.mkdirSync(path.join(root, 'desktop-profile'), { recursive: true });
app.setPath('userData', path.join(root, 'desktop-profile'));
require('../main.cjs');

const deadline = Date.now() + 25000;
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function until(check) {
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await wait(200);
  }
  throw new Error('test stage exceeded 25 seconds');
}

app.whenReady().then(async () => {
  const window = await until(() => BrowserWindow.getAllWindows()[0]);
  await until(() => window.webContents.getURL().endsWith('/offline.html'));
  const text = await window.webContents.executeJavaScript('document.body.innerText');
  assert(text.includes('Мониторинг пока недоступен'));
  assert.equal(await window.webContents.executeJavaScript('window.gorgonaDesktop.retry()'), false);
  console.log(JSON.stringify({ offline: 'PASS', retry_when_down: 'PASS' }));

  assert.equal(await window.webContents.executeJavaScript('window.gorgonaDesktop.startService()'), true);
  await until(async () => {
    try {
      const response = await fetch(`${origin}/api/session`);
      return response.status === 200;
    } catch { return false; }
  });
  // The bridge navigates on success, destroying the caller's JS context before
  // its promise can settle. Dispatch the action, then verify the destination.
  assert.equal(await window.webContents.executeJavaScript(
    'window.gorgonaDesktop.retry(); true'), true);
  await until(() => window.webContents.getURL() === `${origin}/`);
  const status = await window.webContents.executeJavaScript(
    'fetch("/api/status").then((response) => response.json())');
  assert.equal(status.cameras.length, 0);
  console.log(JSON.stringify({ start_service: 'PASS', reconnect: 'PASS', cameras: 0 }));

  const lifecycle = (action) => execFileSync(path.join(root, 'runtime/python.exe'),
    [path.join(root, 'src/gorgona/service/lifecycle.py'), action, root],
    { timeout: 15000, windowsHide: true });
  lifecycle('prepare');
  await until(() => window.webContents.executeJavaScript(
    'document.getElementById("d-mon").classList.contains("crit")'));
  lifecycle('finish');
  await until(() => window.webContents.executeJavaScript(
    'document.getElementById("d-mon").classList.contains("off")'));
  console.log(JSON.stringify({ backend_loss_indicator: 'PASS', backend_recovery: 'PASS' }));
  lifecycle('prepare');
  window.destroy();
  app.exit(0);
}).catch((error) => {
  console.error(`lifecycle smoke: ${error.message}`);
  app.exit(1);
});
