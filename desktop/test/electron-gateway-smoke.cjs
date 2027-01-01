'use strict';

// Real renderer + real API in a throwaway profile. Never start the installed monitor.
const { app } = require('electron');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const { mkdirSync } = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');

const root = path.resolve(__dirname, '../..');
const profile = process.env.GORGONA_SMOKE_PROFILE;
if (!profile || !path.isAbsolute(profile) || !process.env.PYTHON_EXE) {
  throw new Error('Set GORGONA_SMOKE_PROFILE and PYTHON_EXE for the test');
}
mkdirSync(profile, { recursive: true });
app.setPath('userData', profile);
app.disableHardwareAcceleration();
let window, server;
app.on('browser-window-created', (_, win) => {
  win.show = () => {};
  window = win;
});
const deadline = Date.now() + 45000;
async function until(predicate) {
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await delay(120);
  }
  throw new Error('timeout');
}

async function verify() {
  const offline = http.createServer((_, response) => {
    response.writeHead(503);
    response.end();
  });
  await new Promise(resolve => offline.listen(0, '127.0.0.1', resolve));
  const { port } = offline.address();
  const origin = 'http://127.0.0.1:' + port;
  process.env.GORGONA_DESKTOP_TEST_ORIGIN = origin;
  process.env.GORGONA_DESKTOP_TEST_SERVICE_ROOT = path.join(profile, 'empty');
  require('../main.cjs');
  await app.whenReady();
  const evaluate = source => window.webContents.executeJavaScript(source);
  await until(() => window && window.webContents.getURL().endsWith('/offline.html') &&
    !window.webContents.isLoading());
  assert.equal(await evaluate('window.gorgonaDesktop.retry()'), false);
  console.log('PASS offline and unavailable service');
  await new Promise(resolve => offline.close(resolve));

  const nonce = randomUUID();
  server = spawn(process.env.PYTHON_EXE, [path.join(root, 'scripts/smoke_access_links_server.py'),
    '--port', String(port), '--nonce', nonce, '--fail-discovery-once'], {
    cwd: root, windowsHide: true, stdio: ['pipe', 'ignore', 'ignore'],
    env: { ...process.env, PYTHONPATH: path.join(root, 'src') },
  });
  await until(async () => {
    if (server.exitCode !== null) throw new Error('fixture stopped');
    try {
      return (await (await fetch(origin + '/__test__/identity')).json()).nonce === nonce;
    } catch { return false; }
  });
  await evaluate('window.gorgonaDesktop.retry(); true');
  await until(() => window.webContents.getURL() === origin + '/' && !window.webContents.isLoading());
  await evaluate('authReady');
  const cookies = await window.webContents.session.cookies.get({ url: origin });
  assert(cookies.some(cookie => cookie.name === 'gorgona_session' && cookie.httpOnly));
  assert.equal(await evaluate('fetch("/api/status").then(r=>r.json()).then(s=>s.cameras.length)'), 0);
  await until(() => evaluate('document.getElementById("rec-label").textContent==="NOT RECORDING"'));
  console.log('PASS reconnect, authenticated renderer, HttpOnly cookie, zero cameras, no recording');
  await until(() => evaluate('document.querySelector("main > button")?.textContent.includes("Retry access")'));
  assert.equal(await evaluate('VIEW_ONLY && NO_MEDIA'), true);
  console.log('PASS API11 offline mode restricted before retry');
  const reloaded = new Promise(resolve => window.webContents.once('did-finish-load', resolve));
  await evaluate('setTimeout(()=>document.querySelector("main > button").click(), 10); true');
  await Promise.race([reloaded, delay(8000).then(() => { throw new Error('reload timeout'); })]);
  console.log('PASS reload allowed for the local dashboard');
  await until(() => evaluate('OWNER && !NO_MEDIA && !VIEW_ONLY'));
  console.log('PASS API11 failed access discovery, restricted view and successful retry');

  await until(() => evaluate('document.querySelectorAll("#live-feed .ev").length===3'));
  // Chromium input exercises native Tab traversal, dialog cancellation and focus return.
  const debug = window.webContents.debugger;
  debug.attach('1.3');
  const send = (name, args = {}) => debug.sendCommand(name, args);
  const press = async (key, num) => {
    for (const type of ['rawKeyDown', 'keyUp']) {
      await send('Input.dispatchKeyEvent', {type, key, code: key === ' ' ? 'Space' : key,
        windowsVirtualKeyCode: num});
    }
  };
  const focused = selector => evaluate(`document.activeElement.matches(${JSON.stringify(selector)})`);
  async function tabTo(selector) {
    for (let i = 0; i < 30; i++) {
      await press('Tab', 9);
      if (await focused(selector)) return;
    }
    throw new Error('Tab did not reach ' + selector);
  }
  try {
    await send('Emulation.setFocusEmulationEnabled', {enabled: true});
    await send('Accessibility.enable');
    // Keep the offline fixture present when the zero-camera status poll refreshes.
    await evaluate(`window.fixtureCams=[{id:'fixture',name:'Test camera',state:'offline',capture_fps:0}];
      window.realRenderCams=renderCams;
      renderCams=(cams,status)=>realRenderCams(cams.length?cams:fixtureCams,status);
      renderCams([],{});`);
    for (const width of [1280, 360]) {
      await send('Emulation.setDeviceMetricsOverride', {width, height: 760, deviceScaleFactor: 1,
        mobile: false});
      assert.equal(await evaluate('innerWidth'), width);
      await evaluate('document.querySelector("#nav button").focus()');
      for (const [selector, title] of [
        ['#live-feed .ev:first-child', 'Keyboard fixture'],
        ['#live-feed .ev:nth-child(2)', 'Person Detected'],
        ['#live-feed .ev.visit', 'Person Detected'],
      ]) {
        await tabTo(selector);
        await press('Enter', 13);
        await until(() => evaluate('document.getElementById("modal").open'));
        assert(await focused('#m-close'));
        assert((await evaluate('document.getElementById("m-title").textContent')).includes(title));
        const tree = await send('Accessibility.getFullAXTree');
        assert(tree.nodes.some(n => !n.ignored && n.role.value === 'dialog' && n.name?.value.includes(title)));
        if (selector.endsWith('.visit')) {
          assert(await evaluate('!!document.querySelector("#m-visit .visit-link")'));
          // Simulate a live feed refresh while the visit is open.
          await evaluate(`api('/api/events?limit=60').then(r =>
            document.getElementById('live-feed').replaceChildren(...eventRows(r.events)))`);
        }
        await press('Escape', 27);
        await until(() => focused(selector));
        assert.equal(await evaluate('document.getElementById("modal").open'), false);
      }
      for (const [key, num] of [['Enter', 13], [' ', 32]]) {
        await evaluate(`document.querySelector('#nav button:last-child').focus()`);
        await tabTo('#cam-grid .vidwrap');
        assert.equal(await evaluate('document.activeElement.getAttribute("aria-label")'), 'Open Test camera in HD');
        await press(key, num);
        await until(() => focused('#hd-close'));
        await press('Escape', 27);
        await until(() => focused('#cam-grid .vidwrap'));
        assert.equal(await evaluate('document.getElementById("hd-dialog").open'), false);
      }
      console.log('PASS API13 Tab, activation, Escape and focus return: notice, event, visit, HD at', width);
    }
  } finally {
    debug.detach();
    await evaluate('if(window.realRenderCams) renderCams=window.realRenderCams; true');
  }

  // Exercise the wizard in Chromium with a local UI fixture, no camera or LAN access.
  const setup = await evaluate(`(async () => {
    const real = dashboardRequest;
    const seen = [];
    let searches = 0, reject = false;
    const slots=[];
    dashboardRequest = async (path,method,data) => {
      if(path==="/api/cameras/setup/sources"){
        if(++searches===1)return {devices:[],interfaces:1,unavailable:[]};
        return {interfaces:1,unavailable:["Test provider"],devices:[
          {kind:"onvif",via:"ONVIF",host:"192.168.1.30",name:"Lobby",port:8000},
          {kind:"rtsp",via:"DNS-SD",host:"192.168.1.30",port:8554,path:"/live"},
          {kind:"recorder",via:"DNS-SD",host:"192.168.1.31",name:"Recorder"},
          {kind:"usb",via:"DirectShow",channel:2,name:"<img src=x>"}
        ]};
      }
      if(path==="/api/cameras/discover"){
        if(data.max_channels!==1||!["main","sub"].includes(data.stream))throw new Error("Unexpected recorder request");
        const slot=data.first_channel;
        slots.push(slot+":"+data.stream);
        const available=data.stream==="main"?[0,2,3,4]:[6];
        return {channels:[{channel:slot,ok:!reject&&available.includes(slot),width:640,height:360,
          auth_failed:reject,detail:"Login rejected"}]};
      }
      if(path==="/api/cameras/setup/identify")return {manufacturer:"Axis",model:"Fixture"};
      if(path==="/api/cameras/test?preview=true"){seen.push(data.kind);return {ok:true,width:640,height:480,codec:"h264",ai:"checked",objects:0};}
      if(path==="/api/cameras"&&method==="POST"){seen.push("saved");return {id:data.id};}
      return real(path,method,data);
    };
    try{
      await editCamera();
      if($("find-help").hidden||!$("find-status").textContent.includes("Network devices: 0"))return false;
      await $("find-devices").onclick({target:$("find-devices")});
      if(!$("find-help").hidden||!$("find-status").textContent.includes("Test provider"))return false;
      const cards=$("found-devices").children;
      if(cards.length!==3||$("found-devices").querySelector("img"))return false;
      cards[1].lastElementChild.click();
      if(cameraSpec().kind!=="hd_vendor"||cameraSpec().host!=="192.168.1.31")return false;
      $("cam-stream").value="main";
      const search=()=> $("camera-discover").onclick({target:$("camera-discover")});
      await search();
      const choices=$("discovery-list").children;
      const expected=["0:main","1:main","1:sub","2:main","3:main","4:main",
        "5:main","5:sub","6:main","6:sub","7:main","7:sub"];
      if(slots.join()!==expected.join()||choices.length!==5)return false;
      choices[4].click();
      if(cameraSpec().channel!==6||cameraSpec().stream!=="sub")return false;
      $("cam-stream").value="main";
      slots.length=0;
      reject=true;
      await search();
      if(slots.join()!=="0:main"||choices.length||$("form-message").textContent!=="Login rejected")return false;
      reject=false;
      slots.length=0;
      const pending=search();
      $("stop-discovery").click();
      await pending;
      if(slots.join()!=="0:main"||choices.length)return false;
      $("camera-back").click();
      cards[0].querySelectorAll("button")[1].click();
      if(cameraSpec().url!=="rtsp://{host}:8554/live")return false;
      $("cam-username").value="viewer";
      if(cameraSpec().url!=="rtsp://{user}:{password}@{host}:8554/live")return false;
      $("camera-back").click();
      cards[0].querySelector("button").click();
      if(cameraSpec().username||cameraSpec().url)return false;
      if($("cam-host").value!=="192.168.1.30"||$("cam-http_port").value!=="8000")return false;
      await $("identify-device").onclick({target:$("identify-device")});
      if($("camera-maker").value!=="axis")return false;
      $("make-login").click();
      if($("cam-password").value.length!==20)return false;
      await $("camera-test").onclick({target:$("camera-test")});
      if(cameraStep!==2||!$("camera-review").textContent.includes("640")||
          !$("camera-review").textContent.includes("Objects: 0"))return false;
      $("camera-back").click();$("camera-back").click();
      cards[2].querySelector("button").click();
      if(!document.getElementById("cam-host").disabled||cameraSpec().password||cameraSpec().channel!==2)return false;
      await $("camera-test").onclick({target:$("camera-test")});
      await $("camera-form").onsubmit({preventDefault(){}});
      if(seen.join(",")!=="onvif,usb,saved"||$("camera-dialog").open)return false;
      editCamera(null,{host:"192.168.1.31",kind:"hd_vendor",stream:"main",control_port:6011,stream_port:6012});
      const next=cameraSpec();
      if(next.host!=="192.168.1.31"||next.control_port!==6011||next.stream_port!==6012||
          next.stream!=="main"||next.password||next.username||cameraStep!==1)return false;
      $("camera-dialog").close();
      editCamera({id:"front",name:"Front",kind:"onvif",host:"192.168.1.10",channel:0,has_credentials:true});
      await $("camera-relocate").onclick();
      $("found-devices").querySelector("button").click();
      const moved=cameraSpec();
      const ok=moved.id==="front"&&moved.name==="Front"&&moved.host==="192.168.1.30"&&
        !moved.password&&$("cam-password").required&&$("camera-save").hidden;
      $("camera-dialog").close();
      return ok;
    }finally{dashboardRequest=real;}
  })()`);
  assert.equal(setup,true);
  console.log('PASS camera wizard discovery, identity, recovery, password, preview check, USB and save');

  // Provide only a local subscription fixture. Never send notifications or request permission.
  const push = await evaluate(`(async () => {
    const key = await currentPushKey();
    const existing = {options:{applicationServerKey:key.buffer},toJSON:()=>({})};
    const registration = {pushManager:{getSubscription:async()=>existing}};
    const worker = {getRegistrations:async()=>[], ready:Promise.resolve(registration),
      register:async()=>registration};
    Object.defineProperty(navigator,'serviceWorker',{value:worker,configurable:true});
    if (!('PushManager' in window)) window.PushManager = class {};
    try {
      await initPush();
      const state = () => [document.getElementById('push-status').textContent,
        document.getElementById('push-enable').disabled];
      const rejected = state();
      key[1] ^= 1;
      await initPush();
      return [...rejected, ...state()];
    } finally { delete navigator.serviceWorker; }
  })()`);
  assert.match(push[0], /Registration failed/);
  assert.equal(push[1], false);
  assert.match(push[2], /gateway key changed/);
  assert.equal(push[3], false);
  console.log('PASS API02 local registration refusal surfaces in the renderer and allows retry');
}

let finishing = false;
async function finish(code) {
  if (finishing) return;
  finishing = true;
  if (server && server.exitCode === null && server.pid) {
    server.stdin.end('stop\n');
    await Promise.race([new Promise(resolve => server.once('exit', resolve)), delay(5500)]);
    if (server.exitCode === null) server.kill();
    if (server.exitCode !== 0) code = 1;
  }
  app.exit(code);
}
const fail = error => {
  console.error('Gateway smoke failed:', error.name);
  void finish(1);
};
process.on('uncaughtException', fail);
process.on('unhandledRejection', fail);
setTimeout(() => void finish(1), 55000);
verify().then(() => finish(0), fail);
