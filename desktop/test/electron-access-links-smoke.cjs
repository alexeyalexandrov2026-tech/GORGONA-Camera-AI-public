'use strict';

// Actual Electron renderer + real API/auth/store. Transport metadata is a
// loopback fixture, not a claim of a real LAN or Internet phone connection.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { app, BrowserWindow, clipboard, ClipboardItem, session } = require('electron');
const repo = path.resolve(__dirname, '../..');
const origin = 'http://127.0.0.1:18867';
const nonce = randomUUID();
const profile = path.join(repo, `build/access-links-electron-${process.pid}`);
fs.mkdirSync(profile, { recursive: true });
app.setPath('userData', profile);
process.env.GORGONA_DESKTOP_TEST_ORIGIN = origin;
const server = spawn(path.join(process.env.LOCALAPPDATA, 'Programs/GORGONA/runtime/python.exe'),
  [path.join(repo, 'scripts/smoke_access_links_server.py'), '--port', '18867', '--nonce', nonce],
  { cwd: repo, windowsHide: true, env: { ...process.env, PYTHONPATH: path.join(repo, 'src') },
    stdio: ['pipe', 'ignore', 'pipe'] });
server.stderr.on('data', () => {}); // Never print API credentials or request URLs.
const serverExit = new Promise((resolve) => server.once('exit', resolve));
require('../main.cjs');
const deadline = Date.now() + 25000;
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(check) {
  while (Date.now() < deadline) {
    if (await check()) return;
    await delay(100);
  }
  throw new Error('access-links UI smoke exceeded 25 seconds');
}
let originalClipboard;
let changedClipboard = false;
let stage = 'server readiness';

app.whenReady().then(async () => {
  await until(async () => {
    try { return (await (await fetch(`${origin}/__test__/identity`)).json()).nonce === nonce; }
    catch { return false; }
  });
  await until(() => BrowserWindow.getAllWindows().length);
  const admin = BrowserWindow.getAllWindows()[0];
  if (admin.webContents.getURL().endsWith('/offline.html')) {
    await admin.webContents.executeJavaScript('window.gorgonaDesktop.retry(); true');
  }
  await until(() => admin.webContents.getURL() === `${origin}/`);
  await admin.webContents.executeJavaScript('authReady');
  stage = 'link creation';
  await admin.webContents.executeJavaScript('document.querySelector(\'[data-tab="phone"]\').click()');
  await until(() => admin.webContents.executeJavaScript('!document.getElementById("access-link-new").disabled'));
  assert(await admin.webContents.executeJavaScript('!document.querySelector("#tab-phone img")'));
  await admin.webContents.executeJavaScript('document.getElementById("access-link-name").value="UI guest"; document.getElementById("access-link-form").requestSubmit()');
  await until(() => admin.webContents.executeJavaScript('Boolean(document.getElementById("access-link-url").value)'));
  const link = await admin.webContents.executeJavaScript('document.getElementById("access-link-url").value');
  assert(link.startsWith(`${origin}/#pair=`), 'link uses the isolated API');
  originalClipboard = await Promise.all((await clipboard.read()).map(async (item) => {
    const formats = {};
    for (const type of item.types) formats[type] = await item.getType(type);
    return new ClipboardItem(formats);
  }));
  stage = 'clipboard copy';
  changedClipboard = true;
  await admin.webContents.executeJavaScript('document.getElementById("access-link-copy").click()');
  await until(() => admin.webContents.executeJavaScript('document.getElementById("lan-message").textContent==="Link copied."'));
  assert(await clipboard.readText() === link, 'clipboard contains the issued link');
  if (originalClipboard.length) await clipboard.write(originalClipboard); else clipboard.clear();
  changedClipboard = false;
  assert.equal(await admin.webContents.executeJavaScript('window.gorgonaDesktop.copyAccessLink("javascript:alert(1)")'), false);

  const guestSession = session.fromPartition(`access-links-guest-${process.pid}`);
  stage = 'recipient login';
  guestSession.webRequest.onBeforeSendHeaders((details, callback) => {
    callback({ requestHeaders: { ...details.requestHeaders, 'X-Gorgona-Test-Remote': nonce } });
  });
  const guest = new BrowserWindow({ show: false, webPreferences: {
    session: guestSession, sandbox: true, contextIsolation: true, nodeIntegration: false,
  } });
  await guest.loadURL(link);
  await guest.webContents.executeJavaScript('authReady');
  await until(() => guest.webContents.executeJavaScript('document.querySelector(".access-link-panel").classList.contains("hidden")'));
  const denied = await guest.webContents.executeJavaScript('(async()=>{const r=await fetch("/api/network/links",{method:"POST",headers:{"Content-Type":"application/json","X-Gorgona-Token":CSRF},body:JSON.stringify({name:"Denied",connection:"lan",address:"127.0.0.1"})});return r.status;})()');
  assert.equal(denied, 403);
  stage = 'administrator revocation';
  await admin.webContents.executeJavaScript('window.confirm=()=>true; document.querySelector("#device-list .danger").click()');
  await until(() => admin.webContents.executeJavaScript('!document.querySelector("#device-list .danger")'));
  assert.equal(await guest.webContents.executeJavaScript('fetch("/api/status").then(r=>r.status)'), 401);
  console.log(JSON.stringify({ create_link: 'PASS', clipboard: 'PASS', fragment_login: 'PASS',
    guest_cannot_manage: 'PASS', revoke_session: 'PASS', qr_images: 0, cameras: 0 }));
  guest.destroy();
  server.stdin.end('stop\n');
  const code = await serverExit;
  assert.equal(code, 0);
  admin.destroy();
  app.exit(0);
}).catch(async (error) => {
  if (changedClipboard) {
    try { if (originalClipboard?.length) await clipboard.write(originalClipboard); else clipboard.clear(); }
    catch { /* report failure without logging user clipboard data */ }
  }
  server.kill();
  console.error(`access-links UI smoke failed at ${stage}: ${error.name}: ${error.message}`);
  app.exit(1);
});
