"use strict";
// GORGONA dashboard client. Vanilla JS, no build step.

const EVENT_TYPES = ["person_detected","vehicle_detected","animal_detected","object_appeared",
  "object_removed","scene_changed","camera_moved","camera_obstructed","stream_frozen",
  "black_frame","camera_offline","camera_online","storage_low","loitering","running",
  "vehicle_stopped","person_down","crouching","object_detected","motion_started","motion_ended",
  "decoder_failure","reconnecting","system_recovered","daily_report","system_notice"];
const camCards = {};

async function api(path){ return dashboardRequest(path); }

function el(tag, cls, html){ const e=document.createElement(tag); if(cls)e.className=cls; if(html!=null)e.innerHTML=html; return e; }
function fmtTime(ms){ return ms? new Date(ms).toLocaleTimeString() : "—"; }
function fmtWhen(ms){
  if(!ms)return "—";
  const d=new Date(ms), today=new Date();
  if(d.toDateString()===today.toDateString())return d.toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"});
  return d.toLocaleString([],{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
}
// The owner - not a paired phone, not the read-only remote view - may correct the detector.
let OWNER=false, VIEW_ONLY=false;
// Opened through the Cloudflare Tunnel: events and controls only, never video or pictures.
let NO_MEDIA=false;
const OBJECT_EVENTS=new Set(["person_detected","vehicle_detected","animal_detected"]);
// Every value from the API that lands in innerHTML goes through escapeHTML (manage.js), and
// every value that becomes part of a class name through tok(): the event list renders text the
// cameras' AI produced, so it is never trusted as markup.
function tok(s){ return String(s??"").toLowerCase().replace(/[^a-z0-9_-]/g,""); }
function sevClass(s){ return "sev-"+(tok(s)||"info"); }
function human(t){ return escapeHTML(String(t||"").replace(/_/g," ").replace(/\b\w/g,c=>c.toUpperCase())); }

// ---- welcome screen ----
// Shown on every visit while the cameras connect; Enter, a key press or a few seconds close it.
(function welcome(){
  const screen=document.getElementById("welcome");
  if(!screen)return;
  let done=false;
  const close=()=>{
    if(done)return;
    done=true;
    screen.classList.add("leaving");
    setTimeout(()=>screen.remove(),500);
  };
  document.getElementById("welcome-enter").onclick=close;
  document.addEventListener("keydown",close,{once:true});
  setTimeout(close,6000);
})();

// ---- tabs ----
document.querySelectorAll("#nav button").forEach(b=>{
  b.onclick=()=>{
    document.querySelectorAll("#nav button").forEach(x=>x.classList.remove("active"));
    b.classList.add("active");
    document.querySelectorAll("main > section").forEach(s=>s.classList.add("hidden"));
    document.getElementById("tab-"+b.dataset.tab).classList.remove("hidden");
    if(b.dataset.tab==="events") loadEvents();
  };
});

// ---- clock ----
setInterval(()=>{ document.getElementById("clock").textContent=new Date().toLocaleTimeString(); },1000);

// ---- status polling ----
function setDot(id, cls){ const d=document.getElementById(id); d.className="dot "+cls; }

// Problems worth seeing wherever the owner is looking, not only in the System tab.
const ATTN_LABELS={"backup:dropbox":"Dropbox backup","alert:windows":"Windows notifications",
  "alert:telegram":"Telegram","alert:email":"Email","alert:webhook":"Webhook","alert:webpush":"Phone push",
  "ai:detector":"AI detector","remote:https":"Internet access","dashboard":"Dashboard",
  "cloud:sync":"Cloud feed","cloud:tunnel":"Cloudflare Tunnel","cloud:relay":"Fallback route (443)",
  "net:recorder":"Recorder link","net:wifi":"PC Wi-Fi","net:internet":"Internet","power":"PC power"};
// Plain words for the faults known to happen; anything else shows the system's own words.
const ATTN_HINTS=[
  ["backup:dropbox","not running","Dropbox is not running — recordings do not reach the cloud"],
  ["backup:dropbox","not uploaded","Dropbox has not uploaded recordings for a long time"],
  ["alert:windows","Disabled","turned off in Windows Settings → System → Notifications"],
  ["alert:webpush","no phone","no phone is subscribed — open GORGONA on the phone over the Internet and enable notifications"],
  ["power","on battery","the laptop is running on battery — check the charger, or it will sleep and the cameras will stop guarding"],
  ["net:recorder","not responding","the recorder is not responding on the network — check its power and cable"],
];
const attnSince=new Map();
function attnLabel(name){
  if(ATTN_LABELS[name])return ATTN_LABELS[name];
  if(name.startsWith("camera:"))return "Camera "+name.slice(7);
  return name;
}
function renderAttention(health){
  const banner=document.getElementById("attn-banner");
  const now=Date.now(), seen=new Set(), bad=[];
  for(const c of (health&&health.components)||[]){
    seen.add(c.name);
    if(c.status==="ok"||c.status==="unknown"){attnSince.delete(c.name);continue;}
    if(!attnSince.has(c.name))attnSince.set(c.name,now);
    // A camera blinks off and on with weak Wi-Fi; one gone for a whole minute is news.
    if(c.name.startsWith("camera:")&&now-attnSince.get(c.name)<60000)continue;
    bad.push(c);
  }
  for(const name of [...attnSince.keys()])if(!seen.has(name))attnSince.delete(name);
  if(!bad.length){banner.classList.add("hidden");return;}
  banner.style.borderLeftColor=bad.some(c=>c.status==="down")?"var(--crit)":"var(--warn)";
  banner.textContent="⚠ "+bad.map(c=>{
    const hint=ATTN_HINTS.find(([name,words])=>c.name===name&&(c.detail||"").includes(words));
    return `${attnLabel(c.name)}: ${hint?hint[2]:(c.detail||c.status)}`;
  }).join(" · ")+(VIEW_ONLY?"":" — details on the System tab");
  banner.style.cursor=VIEW_ONLY?"default":"pointer";
  banner.onclick=VIEW_ONLY?null:()=>showTab("system");
  banner.classList.remove("hidden");
}
async function pollStatus(){
  try{
    const s = await api("/api/status");
    const cams = s.cameras||[];
    const fresh=c=>c.state==="streaming"&&Number.isFinite(c.last_frame_age)&&c.last_frame_age<10;
    const anyStreaming=cams.some(fresh);
    const anyAI=cams.some(c=>fresh(c)&&c.ai_active);
    const storageDown=(s.health?.components||[]).some(c=>c.name==="storage:events"&&c.status==="down");
    setDot("d-mon", anyStreaming? "ok":"off");
    setDot("d-ai", anyAI? "ok":"warn");
    setDot("d-cam", anyStreaming? "ok": (cams.some(c=>["connecting","authenticating","reconnecting","degraded"].includes(c.state))? "warn":"crit"));
    const recording=!storageDown&&cams.some(c=>fresh(c)&&c.recording===true);
    setDot("d-rec",recording?"ok":"off");
    document.getElementById("rec-label").textContent=recording?"RECORDING":"NOT RECORDING";
    document.getElementById("up-chip").textContent = "up "+fmtDur(s.uptime_s);
    renderCams(cams, s);
    renderAttention(s.health);

  }catch(e){
    for(const id of ["d-mon","d-ai","d-cam","d-rec"])setDot(id,"crit");
    document.getElementById("rec-label").textContent="UNAVAILABLE";
  }
}

function fmtDur(sec){ sec=Math.floor(sec||0); const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),ss=sec%60;
  return (h?h+"h ":"")+(m?m+"m ":"")+ss+"s"; }

function hdOpen(){
  const dialog=document.getElementById("hd-dialog");
  return Boolean(dialog&&dialog.open);
}
// The grid is on screen: its tab is showing and no full-screen camera covers it.
function liveTabVisible(){
  return !document.hidden&&!document.getElementById("tab-live").classList.contains("hidden")&&!hdOpen();
}

// ---- live video ----
// The recorder's own H.264, played by the browser's decoder (hardware, full quality, no JPEG).
// Frames are timed by their capture time on the server; the player keeps a short delay so the
// network's clumps are absorbed and motion stays even. Anything unsupported falls back to the
// picture feed below, which keeps working regardless.
const LiveMediaSource=window.ManagedMediaSource||window.MediaSource;
const LIVE_MIN_DELAY=0.5, LIVE_MAX_DELAY=2.0;

// hooks: alive() - keep trying at all; wanted() - play now; shown(on) - video is (not) playing;
// unavailable(reason) - this stream cannot be played here, do not retry.
function playLive(video,url,hooks){
  let failures=0,stopped=false,controller=null;
  const run=async()=>{
    if(stopped||!hooks.alive())return;
    if(!hooks.wanted()){setTimeout(run,1000);return;}
    controller=new AbortController();
    const signal=controller.signal;
    const state={lastData:performance.now(),gaps:[],delay:LIVE_MIN_DELAY,shown:false};
    const show=on=>{if(on)failures=0;state.shown=on;hooks.shown(on);};
    let objectURL=null,tick=null,retryIn=1000;
    try{
      const response=await fetch(url,{cache:"no-store",signal});
      if(response.status===404){hooks.unavailable?.("no live video");return;}
      if(!response.ok)throw new Error("live video "+response.status);
      const mime=`video/mp4; codecs="${response.headers.get("X-Codec")}"`;
      if(!LiveMediaSource||!LiveMediaSource.isTypeSupported(mime)){hooks.unavailable?.("unsupported: "+mime);return;}
      const source=new LiveMediaSource();
      objectURL=URL.createObjectURL(source);
      video.disableRemotePlayback=true;
      video.muted=true;
      video.src=objectURL;
      await new Promise((resolve,reject)=>{source.addEventListener("sourceopen",resolve,{once:true});setTimeout(()=>reject(new Error("MediaSource did not open")),5000);});
      const buffer=source.addSourceBuffer(mime);
      const queue=[];
      const pump=()=>{
        if(buffer.updating||!queue.length||source.readyState!=="open")return;
        try{buffer.appendBuffer(queue.shift());}catch(_){controller.abort();}
      };
      buffer.addEventListener("updateend",pump);
      video.onerror=()=>controller.abort();
      const abort=()=>controller.abort();
      tick=setInterval(()=>keepLive(video,buffer,queue,state,hooks,show,abort),250);
      const reader=response.body.getReader();
      for(;;){
        const {value,done}=await reader.read();
        if(done)break;
        const now=performance.now();
        state.gaps.push([now,now-state.lastData]);
        state.lastData=now;
        queue.push(value);
        pump();
        if(queue.length>300)throw new Error("player fell behind");
      }
      retryIn=500;  // the server ended the stream (restart, or we were too slow): rejoin quickly
    }catch(_){
      if(hooks.wanted()&&!stopped){  // stopping on purpose (hidden, closed) is no failure
        failures+=1;
        retryIn=Math.min(10000,1000*2**Math.min(failures,4));
      }
    }finally{
      clearInterval(tick);
      controller.abort();
      if(state.shown)show(false);
      video.removeAttribute("src");video.load();
      if(objectURL)URL.revokeObjectURL(objectURL);
    }
    if(!stopped&&hooks.alive())setTimeout(run,retryIn);
  };
  setTimeout(run,0);  // after the caller has kept the returned handle
  return {stop(){stopped=true;if(controller)controller.abort();}};
}

function keepLive(video,buffer,queue,state,hooks,show,abort){
  if(!hooks.wanted()||performance.now()-state.lastData>12000||video.error){abort();return;}
  if(!buffer.buffered.length)return;
  const start=buffer.buffered.start(0),end=buffer.buffered.end(buffer.buffered.length-1);
  // Delay = the longest recent pause between deliveries, so a typical clump never runs dry.
  const now=performance.now();
  while(state.gaps.length&&now-state.gaps[0][0]>20000)state.gaps.shift();
  const worst=Math.max(0,...state.gaps.map(g=>g[1]).filter(g=>g<3000))/1000;
  state.delay=Math.min(LIVE_MAX_DELAY,Math.max(LIVE_MIN_DELAY,worst+0.2));
  const lag=end-video.currentTime;
  video.liveLag=lag;
  if(video.currentTime<start||lag>state.delay+2){video.currentTime=Math.max(start,end-state.delay);}
  else if(lag>state.delay+0.4)video.playbackRate=1.15;
  else if(lag>state.delay+0.1)video.playbackRate=1.05;
  else if(lag<state.delay-0.25)video.playbackRate=0.9;
  else video.playbackRate=1;
  if(video.paused&&lag>=Math.min(state.delay,0.3))video.play().catch(()=>{});
  if(!state.shown&&video.readyState>=2&&!video.paused)show(true);
  if(!buffer.updating&&!queue.length&&video.currentTime-start>30){
    try{buffer.remove(start,video.currentTime-10);}catch(_){}
  }
}

function startLive(card,id){
  const video=card.querySelector("[data-k=video]");
  const img=card.querySelector("[data-k=img]");
  const boxes=card.querySelector("[data-k=boxes]");
  playLive(video,"/api/live/"+encodeURIComponent(id),{
    alive:()=>video.isConnected,
    wanted:()=>video.isConnected&&liveTabVisible(),
    shown:on=>{
      card.liveActive=on;
      video.classList.toggle("hidden",!on);boxes.classList.toggle("hidden",!on);
      img.classList.toggle("hidden",on);  // pictures carry on whenever the video is not playing
    },
  });
}

// ---- full-screen HD ----
// The camera's main stream, opened on demand; the grid pauses underneath.
let hdPlayer=null, hdCamera=null, hdFrames=null;
function openHD(id,name){
  const dialog=document.getElementById("hd-dialog");
  const video=document.getElementById("hd-video");
  const status=document.getElementById("hd-status");
  if(hdPlayer)hdPlayer.stop();
  hdCamera=id;
  document.getElementById("hd-title").textContent=name;
  document.getElementById("hd-info").textContent="";
  status.textContent="Connecting to the HD stream…";
  status.classList.remove("hidden");
  video.classList.add("hidden");
  dialog.showModal();
  const player=playLive(video,`/api/live/${encodeURIComponent(id)}?quality=hd`,{
    alive:()=>hdPlayer===player,
    wanted:()=>hdPlayer===player&&!document.hidden&&hdOpen(),
    shown:on=>{
      video.classList.toggle("hidden",!on);
      status.classList.toggle("hidden",on);
      if(!on)status.textContent="Reconnecting the HD stream…";
    },
    unavailable:reason=>{status.textContent="HD is unavailable for this camera ("+reason+")";},
  });
  hdPlayer=player;
  hdFrames=null;
}
function closeHD(){
  if(hdPlayer)hdPlayer.stop();
  hdPlayer=null;hdCamera=null;
  const dialog=document.getElementById("hd-dialog");
  if(dialog.open)dialog.close();
}
document.getElementById("hd-close").onclick=closeHD;
document.getElementById("hd-dialog").addEventListener("close",()=>{if(hdPlayer)closeHD();});
setInterval(()=>{
  if(!hdOpen())return;
  const video=document.getElementById("hd-video");
  const q=video.getVideoPlaybackQuality?video.getVideoPlaybackQuality():null;
  if(!q||!video.videoWidth)return;
  const now=performance.now();
  if(hdFrames){
    const fps=Math.max(0,q.totalVideoFrames-q.droppedVideoFrames-hdFrames.count)/((now-hdFrames.at)/1000);
    document.getElementById("hd-info").textContent=
      `${video.videoWidth}×${video.videoHeight} · ${fps.toFixed(1)} fps · latency ${(video.liveLag||0).toFixed(1)} s`;
  }
  hdFrames={count:q.totalVideoFrames-q.droppedVideoFrames,at:now};
},1000);

// ---- detection boxes over the live video ----
// The picture feed has its boxes burned in; the video gets them drawn on a canvas. The server
// reports boxes as the detector finds them; the video runs `liveLag` seconds behind, so each box
// is shown that much later to land on the frame it belongs to. Coordinates are the analysed
// frame's; both streams share its aspect ratio, so the same boxes serve the HD view.
const BOX_COLORS={person:"#00c800",car:"#00a0ff",truck:"#00a0ff",bus:"#00a0ff",motorcycle:"#00a0ff",
  bicycle:"#00c8ff",dog:"#ffb400",cat:"#ffb400",bird:"#ffb400"};
const boxHistory={};

async function pollOverlay(){
  const live=hdOpen()||(liveTabVisible()&&Object.values(camCards).some(c=>c.liveActive));
  if(live&&!document.hidden){
    try{
      const data=await api("/api/overlay");
      const now=performance.now();
      for(const [id,snap] of Object.entries(data)){
        const h=boxHistory[id]||(boxHistory[id]=[]);
        h.push([now,snap]);
        while(h.length&&now-h[0][0]>6000)h.shift();
      }
    }catch(_){}
  }
  setTimeout(pollOverlay,live?200:1000);
}

function drawBoxes(canvas,video,id,now){
  const cw=canvas.clientWidth,ch=canvas.clientHeight,dpr=window.devicePixelRatio||1;
  if(canvas.width!==Math.round(cw*dpr)||canvas.height!==Math.round(ch*dpr)){
    canvas.width=Math.round(cw*dpr);canvas.height=Math.round(ch*dpr);
  }
  const ctx=canvas.getContext("2d");
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.clearRect(0,0,cw,ch);
  const due=now-(video.liveLag||0)*1000;
  let snap=null;
  for(const [t,s] of boxHistory[id]||[]){if(t<=due&&due-t<=1500)snap=s;else break;}
  if(!snap||!snap.boxes.length||!snap.width)return;
  // The video is letterboxed inside its box (object-fit: contain).
  const scale=Math.min(cw/snap.width,ch/snap.height);
  const ox=(cw-snap.width*scale)/2,oy=(ch-snap.height*scale)/2;
  const big=cw>900;
  ctx.lineWidth=big?3:2;ctx.font=(big?"16px":"12px")+" system-ui,sans-serif";ctx.textBaseline="bottom";
  const labelHeight=big?22:16;
  for(const b of snap.boxes){
    const [x1,y1,x2,y2]=b.box.map((v,i)=>v*scale+(i%2?oy:ox));
    const color=BOX_COLORS[b.label]||"#ffa500";
    ctx.strokeStyle=color;ctx.strokeRect(x1,y1,x2-x1,y2-y1);
    const tw=ctx.measureText(b.text).width+8,ty=Math.max(labelHeight,y1);
    ctx.fillStyle=color;ctx.fillRect(x1,ty-labelHeight,tw,labelHeight);
    ctx.fillStyle="#000";ctx.fillText(b.text,x1+4,ty-3);
  }
}

function drawOverlays(){
  const now=performance.now();
  if(hdOpen()&&hdCamera){
    drawBoxes(document.getElementById("hd-boxes"),document.getElementById("hd-video"),hdCamera,now);
  }else if(liveTabVisible()){
    for(const [id,card] of Object.entries(camCards)){
      if(card.liveActive)drawBoxes(card.querySelector("[data-k=boxes]"),card.querySelector("[data-k=video]"),id,now);
    }
  }
  requestAnimationFrame(drawOverlays);
}
pollOverlay();
requestAnimationFrame(drawOverlays);

function startPreview(img,id,card){
  img.addEventListener("load",()=>{card.previewFrames+=1;});
  // One bounded request and one displayed Blob per camera; release each replaced image.
  let timer,objectURL=null,etag="",failures=0;
  const next=delay=>{clearTimeout(timer);timer=setTimeout(refresh,delay);};
  const refresh=async()=>{
    if(!img.isConnected){if(objectURL)URL.revokeObjectURL(objectURL);return;}
    if(!liveTabVisible()||card.liveActive){next(1000);return;}
    const controller=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),5000);
    // Ask again at once: the server holds the request until a newer frame exists.
    let delay=0;
    try{
      const headers=etag?{"If-None-Match":etag}:{};
      const response=await fetch("/api/snapshot/"+encodeURIComponent(id),{cache:"no-store",headers,signal:controller.signal});
      if(response.status===304){failures=0;return;}
      if(!response.ok)throw new Error("Preview unavailable");
      etag=response.headers.get("ETag")||"";
      const blob=await response.blob();
      if(!img.isConnected)return;
      const previous=objectURL;
      objectURL=URL.createObjectURL(blob);
      img.src=objectURL;
      if(previous)URL.revokeObjectURL(previous);
      failures=0;
    }catch(_){
      // Back off gradually: one hiccup should not freeze the picture for two seconds.
      failures+=1;
      delay=Math.min(2000,150*failures);
    }
    finally{clearTimeout(timeout);next(delay);}
  };
  refresh();
}

function viewRate(card,video){
  const now=performance.now();
  const quality=card.liveActive?video.getVideoPlaybackQuality?.():null;
  const frames=quality?quality.totalVideoFrames-quality.droppedVideoFrames:card.previewFrames;
  const previous=card.viewSample;
  card.viewSample={now,frames,live:card.liveActive};
  if(NO_MEDIA||!liveTabVisible()||(card.liveActive&&!quality)||!previous||
     previous.live!==card.liveActive||frames<previous.frames||now<=previous.now||
     now-previous.now>10000)return "—";
  return ((frames-previous.frames)*1000/(now-previous.now)).toFixed(1);
}

function renderCams(cams, s){
  const grid=document.getElementById("cam-grid");
  for(const id of Object.keys(camCards)){if(!cams.some(c=>c.id===id)){camCards[id].remove();delete camCards[id];}}
  cams.forEach(c=>{
    let card=camCards[c.id];
    if(!card){
      card=el("div","panel");
      card.innerHTML=`<h3><span class="dot off" data-k="dot"></span><span data-k="name"></span>
        <span class="spacer u-flex1"></span><span class="muted u-fs11" data-k="res"></span></h3>
        <div class="vidwrap"><video data-k="video" class="hidden" muted autoplay playsinline></video><canvas data-k="boxes" class="boxes hidden"></canvas><img data-k="img"/><div class="offline hidden" data-k="off">OFFLINE</div></div>
        <div class="stats">
          <div class="stat"><div class="k">State</div><div class="v" data-k="state">—</div></div>
          <div class="stat"><div class="k">Profile max FPS</div><div class="v" data-k="maxfps">—</div></div>
          <div class="stat"><div class="k">AI latency</div><div class="v" data-k="ims">—<small> ms</small></div></div>
          <div class="stat"><div class="k">Reconnects</div><div class="v" data-k="rc">0</div></div>
          <div class="stat"><div class="k">Camera FPS</div><div class="v" data-k="cfps">—</div></div>
          <div class="stat"><div class="k">View FPS</div><div class="v" data-k="vfps">—</div></div>
          <div class="stat"><div class="k">Recording FPS</div><div class="v" data-k="rfps">—</div></div>
          <div class="stat"><div class="k">AI FPS</div><div class="v" data-k="afps">—</div></div>
        </div>
        <div class="cam-net hidden" data-k="net"></div>`;
      grid.appendChild(card);
      camCards[c.id]=card;
      const img=card.querySelector('[data-k=img]');
      card.liveActive=false;
      card.previewFrames=0;
      const wrap=card.querySelector(".vidwrap");
      if(NO_MEDIA){
        const note=el("div","offline");
        note.textContent="Video is available at home or via the direct address";
        wrap.appendChild(note);
      }else{
        startPreview(img,c.id,card);
        startLive(card,c.id);
        wrap.title="Open in HD";
        makeAction(wrap,()=>openHD(c.id,card.querySelector("[data-k=name]").textContent));
      }
    }
    const q=k=>card.querySelector('[data-k='+k+']');
    card.dataset.generation=c.generation;
    q("name").textContent=c.name;
    if(!NO_MEDIA)card.querySelector(".vidwrap").setAttribute("aria-label","Open "+c.name+" in HD");
    q("res").textContent=c.transport+" "+(c.resolution||"");
    q("state").textContent=c.state;
    q("cfps").textContent=(c.source_fps??c.capture_fps).toFixed(1);
    q("cfps").title="Decoded "+c.capture_fps.toFixed(1)+" fps · Encoder limit "+(c.encoder_limit_fps??"—")+" · Nominal "+(c.nominal_fps??"—");
    q("maxfps").textContent=c.max_fps??"—";
    q("maxfps").title=c.max_fps?"Reported by this profile":"Device did not report a maximum";
    q("vfps").textContent=viewRate(card,q("video"));
    q("rfps").textContent=c.recording?(c.recording_fps??0).toFixed(1):"Idle";
    q("afps").textContent=(c.inference_fps??0).toFixed(1);
    q("ims").innerHTML=(c.inference_ms||0).toFixed(0)+'<small> ms</small>';
    q("rc").textContent=c.reconnects;
    CAM_NAMES[c.id]=c.name;
    // Why it froze or slowed (service/netsense.py): a weak link is not a broken program.
    q("net").textContent=c.network?"⚠ "+c.network.text:"";
    q("net").classList.toggle("hidden",!c.network);
    const streaming=c.state==="streaming";
    q("dot").className="dot "+(streaming?"ok":(["reconnecting","connecting","authenticating","degraded"].includes(c.state)?"warn":"crit"));
    q("off").classList.toggle("hidden", streaming);
  });
}

function renderCamInfo(cams){
  const box=document.getElementById("cam-info");
  box.innerHTML="";
  cams.forEach(c=>{
    const p=el("div","panel");
    p.innerHTML=`<h3>${escapeHTML(c.name)}</h3><div class="kv u-14">
      <div class="k">ID</div><div>${escapeHTML(c.id)}</div>
      <div class="k">Transport</div><div>${escapeHTML(c.transport)}</div>
      <div class="k">Codec</div><div>${escapeHTML(c.codec)}</div>
      <div class="k">Resolution</div><div>${escapeHTML(c.resolution||"—")}</div>
      <div class="k">State</div><div>${escapeHTML(c.state)}</div>
      <div class="k">Frames</div><div>${escapeHTML(c.frames)}</div>
      <div class="k">Reconnects</div><div>${escapeHTML(c.reconnects)}</div>
      <div class="k">Last frame age</div><div>${escapeHTML(c.last_frame_age)}s</div>
      <div class="k">Detail</div><div class="muted">${escapeHTML(c.detail||"—")}</div></div>`;
    box.appendChild(p);
  });
}

// ---- system ----
async function pollSystem(){
  try{
    const s=await api("/api/system");
    const g=s.gpu||{}, h=s.host||{};
    document.getElementById("gpu-chip").textContent = g.available? `GPU ${g.util_pct}% · ${g.mem_used_mb}/${g.mem_total_mb}MB`:"GPU n/a";
    document.getElementById("cpu-chip").textContent = `CPU ${Math.round(h.cpu_pct||0)}% · RAM ${h.ram_pct||0}%`;
    const gg=document.getElementById("sys-gauges");
    gg.innerHTML="";
    gauge(gg,"GPU util",(g.util_pct||0)+"%",g.util_pct||0);
    gauge(gg,"GPU memory",`${g.mem_used_mb||0} MB`, g.mem_total_mb? (g.mem_used_mb/g.mem_total_mb*100):0);
    gauge(gg,"CPU",`${Math.round(h.cpu_pct||0)}%`, h.cpu_pct||0);
    gauge(gg,"RAM",`${h.ram_used_mb} MB`, h.ram_pct||0);
    gauge(gg,"Process RSS",`${h.proc_rss_mb} MB`, Math.min(100,(h.proc_rss_mb||0)/2048*100));
    gauge(gg,"Threads",`${h.threads}`, Math.min(100,(h.threads||0)/2));
    // The shared detector: which model, its own time per frame, how many frames share a run,
    // and how long a camera waits for its turn.
    const ai=s.ai;
    if(ai){
      gauge(gg,"AI model",escapeHTML(ai.model.replace(/\.onnx$/,"")),0);
      gauge(gg,"AI per frame",`${ai.model_ms} ms`,Math.min(100,ai.model_ms));
      gauge(gg,"Frames per run",`${ai.frames_per_run}`,Math.min(100,ai.frames_per_run*20));
      gauge(gg,"AI queue",`${ai.wait_ms} ms`,Math.min(100,ai.wait_ms));
    }
    const sg=document.getElementById("storage-gauges");
    sg.innerHTML="";
    gauge(sg,"Disk free",`${h.disk_free_gb} GB`, h.disk_total_gb? (1-h.disk_free_gb/h.disk_total_gb)*100:0);
    const m=s.metrics||{}; const cnt=m.counters||{};
    gauge(sg,"Events total",`${cnt.events_total||0}`,0);
    gauge(sg,"Frames total",`${cnt.frames_received_total||0}`,0);
    gauge(sg,"Reconnects",`${cnt.reconnect_total||0}`,0);
  }catch(e){}
}
function gauge(parent,lbl,big,pct){
  const g=el("div","gauge");
  g.innerHTML=`<div class="lbl">${escapeHTML(lbl)}</div><div class="big">${escapeHTML(big)}</div>
    <div class="track"><i></i></div>`;
  // Set through the CSSOM: allowed under style-src 'self', unlike a style="" attribute.
  g.querySelector(".track i").style.width=`${Math.max(0,Math.min(100,Number(pct)||0))}%`;
  parent.appendChild(g);
}
// ---- network and power (service/netsense.py): which link a frozen picture lost ----
const CAM_NAMES={};
function nsTile(parent,cls,lbl,big,sub){
  const t=el("div","ns-tile "+cls);
  t.innerHTML='<div class="lbl"></div><div class="big"></div><div class="sub"></div>';
  t.children[0].textContent=lbl;t.children[1].textContent=big;t.children[2].textContent=sub;
  parent.appendChild(t);
}
function lossClass(loss){return loss==null?"":loss>=100?"crit":loss>=20?"warn":"ok";}
function nsChart(parent,label,points,unit,top){
  const box=el("div","ns-chart");
  const known=points.filter(p=>p[1]!=null);
  const last=known.length?known[known.length-1][1]:null;
  box.innerHTML='<div class="lbl"><span></span><span></span></div>';
  box.querySelector(".lbl span").textContent=label;
  box.querySelector(".lbl span:last-child").textContent=last==null?"—":`now ${last}${unit}`;
  const end=Date.now(),start=end-24*3600e3,W=300,H=70;
  const max=Math.max(top||0,...known.map(p=>p[1]),1);
  let path="",open=false;
  for(const [t,v] of points){
    if(v==null){open=false;continue;}
    const x=((t-start)/(end-start)*W).toFixed(1),y=(H-2-(v/max)*(H-4)).toFixed(1);
    path+=(open?"L":"M")+x+" "+y+" ";open=true;
  }
  box.insertAdjacentHTML("beforeend",`<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><path d="${path}" fill="none" stroke="var(--accent)" stroke-width="1.5" vector-effect="non-scaling-stroke"/></svg>`);
  parent.appendChild(box);
}
function nsWhen(ms){return new Date(ms).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"});}
async function pollNetsense(){
  const panel=document.getElementById("ns-panel");
  let s;
  try{ s=await api("/api/netsense"); }catch(e){ panel.classList.add("hidden"); return; }
  if(!s.enabled){ panel.classList.add("hidden"); return; }
  panel.classList.remove("hidden");
  const n=s.now||{};
  document.getElementById("ns-at").textContent=n.at_ms?"· "+new Date(n.at_ms).toLocaleTimeString():"· first readings in a few seconds";
  const tiles=document.getElementById("ns-tiles"); tiles.replaceChildren();
  const w=n.wifi;
  if(w&&w.connected){
    const weak=w.signal_pct<35||w.rx_mbps<12;
    nsTile(tiles,weak?"warn":"ok","This PC's Wi-Fi",`signal ${w.signal_pct}%`,`${w.rx_mbps} Mbit/s · ${w.band||""} · ${w.ssid}`);
  }else if(w){ nsTile(tiles,"crit","This PC's Wi-Fi","disconnected","no link to the router"); }
  else{ nsTile(tiles,"","This PC's network","cable","Wi-Fi not in use"); }
  if(n.gateway)nsTile(tiles,lossClass(n.gateway.loss_pct),"Router",n.gateway.ping_ms==null?"not responding":`${n.gateway.ping_ms} ms`,`${n.gateway.host} · loss ${n.gateway.loss_pct??"—"}%`);
  if(n.recorder)nsTile(tiles,lossClass(n.recorder.loss_pct),"Recorder",n.recorder.ping_ms==null?"not responding":`${n.recorder.ping_ms} ms`,`${(n.recorder.hosts||[]).join(", ")} · loss ${n.recorder.loss_pct??"—"}%`);
  if(n.internet)nsTile(tiles,n.internet.ping_ms==null?"crit":"ok","Internet",n.internet.ping_ms==null?"no connection":`${n.internet.ping_ms} ms`,"for the cloud and phone access");
  const p=n.power;
  if(p){
    const left=p.seconds_left?` · ~${Math.round(p.seconds_left/60)} min left`:"";
    nsTile(tiles,p.plugged?"ok":(p.percent!=null&&p.percent<=25?"crit":"warn"),"PC power",p.plugged?"on mains":"on battery",p.percent==null?"":`charge ${Math.round(p.percent)}%${p.plugged?"":left}`);
  }
  const table=document.getElementById("ns-cams");
  const cams=Object.entries(n.cameras||{});
  table.innerHTML=cams.length?"<tr><th>Camera</th><th>Frames/s</th><th>Usual</th><th>Stream</th><th>Gap</th><th>What is happening</th></tr>":"";
  for(const [id,c] of cams){
    const tr=el("tr");
    const cells=[CAM_NAMES[id]||id,c.fps,c.usual_fps??"—",c.kbps==null?"—":`${c.kbps} kbit/s`,c.gap_s>=1?`${c.gap_s} s`:"—",c.text||(c.state==="streaming"?"normal":c.state)];
    cells.forEach((v,i)=>{const td=el("td");td.textContent=String(v);if(i===5&&c.text)td.className="bad";tr.appendChild(td);});
    table.appendChild(tr);
  }
  const charts=document.getElementById("ns-charts"); charts.replaceChildren();
  const h=s.history||[];
  nsChart(charts,"Loss to the recorder",h.map(r=>[r.t,r.rec_loss]),"%",100);
  nsChart(charts,"Recorder ping",h.map(r=>[r.t,r.rec_ms])," ms",50);
  nsChart(charts,"PC Wi-Fi signal",h.map(r=>[r.t,r.wifi]),"%",100);
  nsChart(charts,"Frames/s, all cameras",h.map(r=>[r.t,r.cams?Math.round(Object.values(r.cams).reduce((a,c)=>a+(c[0]||0),0)*10)/10:null]),"",40);
  const list=document.getElementById("ns-incidents"); list.replaceChildren();
  const items=[...(s.open||[]).map(i=>({...i,now:true})),...(s.incidents||[])];
  if(!items.length){ list.textContent="No incidents."; list.className="muted"; return; }
  list.className="";
  for(const i of items.slice(0,30)){
    const d=el("div","ns-incident");
    d.innerHTML='<span class="when"></span><span></span>';
    d.children[0].textContent=`${nsWhen(i.start_ms)}–${i.now?"now":nsWhen(i.end_ms)}`;
    d.children[1].textContent=`${i.scope==="all"?"all cameras":(CAM_NAMES[i.scope]||i.scope)} · ${i.text}`;
    list.appendChild(d);
  }
}
async function pollHealth(){
  try{
    const s=await api("/api/status");
    const h=(s.health&&s.health.components)||[];
    const box=document.getElementById("sys-health"); box.innerHTML="";
    h.forEach(c=>{
      const d=el("div","hcomp");
      const col=c.status==="ok"?"var(--ok)":c.status==="degraded"?"var(--warn)":"var(--crit)";
      d.innerHTML=`<span>${escapeHTML(c.name)} <span class="muted">${escapeHTML(c.detail||"")}</span></span>
        <span class="hstate">${escapeHTML(c.status)} · ${escapeHTML(c.age_s)}s</span>`;
      d.querySelector(".hstate").style.color=col;
      box.appendChild(d);
    });
  }catch(e){}
}

// ---- events ----
// The threat level the AI gave a person, vehicle or animal (pipeline/threat.py), if it did.
const THREAT_ORDER=["none","low","medium","high","critical"];
function threatOf(e){ return (e.metadata&&e.metadata.threat)||null; }
function threatChip(e){
  const t=threatOf(e);
  if(!t)return `<span class="sev ${sevClass(e.severity)}">${escapeHTML(e.severity)}</span>`;
  return `<span class="threat threat-${tok(t.level)}" title="${escapeHTML((t.reasons||[]).join(" · "))}">${t.level==="none"?"no threat":escapeHTML(t.level)}</span>`;
}
function makeAction(node,action){
  node.tabIndex=0;
  node.setAttribute("role","button");
  node.onclick=action;
  node.onkeydown=e=>{
    if(e.key==="Enter"||e.key===" "){e.preventDefault();action();}
  };
}
function evRow(e){
  const row=el("div","ev");
  const summary=e.metadata&&(e.metadata.ai_summary||e.metadata.summary);
  row.innerHTML=`<span class="bar bar-${tok(e.severity)}"></span>
    <span class="t">${fmtWhen(e.started_wall_ms)}</span>
    <span class="name">${human(e.type)} ${e.zone?('· '+escapeHTML(e.zone)):''}<br><span class="muted"></span></span>
    ${threatChip(e)}`;
  // What was seen, in words; the object class alone ("car") says far less.
  row.querySelector(".name .muted").textContent=summary||e.object_class||"";
  row.dataset.eventKey="event:"+e.event_id;
  makeAction(row,()=>openEvent(e.event_id));
  return row;
}
// A visit - somebody walking from one camera's view into the next - is one row: what was
// seen, the cameras in the order it was seen on them, and how many events that made.
const SEV_ORDER=["info","warning","high","critical"];
function visitRow(events){  // oldest first
  const first=events[0], last=events[events.length-1];
  const worst=events.reduce((a,b)=>SEV_ORDER.indexOf(b.severity)>SEV_ORDER.indexOf(a.severity)?b:a);
  const route=[];
  events.forEach(x=>{ if(route[route.length-1]!==x.camera_name)route.push(x.camera_name); });
  const kinds=[...new Set(events.map(x=>human(x.type)))];
  const described=events.map(x=>x.metadata&&(x.metadata.ai_summary||x.metadata.summary)).find(Boolean);
  const row=el("div","ev visit");
  row.innerHTML=`<span class="bar bar-${tok(worst.severity)}"></span>
    <span class="t">${fmtWhen(last.started_wall_ms)}</span>
    <span class="name"><span class="vtag">Visit</span> <span class="vwhat"></span><br><span class="muted"></span></span>
    <span class="sev ${sevClass(worst.severity)}">${escapeHTML(worst.severity)}</span>`;
  row.querySelector(".vwhat").textContent=`${kinds.join(", ")} · ${route.join(" → ")}`;
  // Placed by its latest event, like every other row; the muted line says when it began.
  row.querySelector(".name .muted").textContent=`${events.length} events since ${fmtWhen(first.started_wall_ms)}`
    +(described?` · ${described}`:"");
  row.dataset.eventKey="visit:"+first.visit_id;
  makeAction(row,()=>openEvent(first.event_id));
  return row;
}
// Rows for a list of events, newest first; a visit sits where its latest event would.
function eventRows(events){
  const visits=new Map(), groups=[];
  for(const e of events){
    if(!e.visit_id){ groups.push([e]); continue; }
    let group=visits.get(e.visit_id);
    if(!group){ group=[]; visits.set(e.visit_id,group); groups.push(group); }
    group.push(e);
  }
  return groups.map(g=>g.length>1?visitRow([...g].reverse()):evRow(g[0]));
}
// Say what a typed search was understood as, so a surprising result explains itself.
function searchHint(p){
  const box=document.getElementById("ev-search-hint");
  if(!p){ box.textContent=""; return; }
  const parts=[];
  if(p.camera)parts.push(p.camera);
  if(p.type)parts.push(human(p.type)+(p.label?` (${p.label})`:""));
  if(p.colours&&p.colours.length)parts.push(p.colours.join(", "));
  if(p.since_ms)parts.push(`${p.period||"time"}: ${fmtWhen(p.since_ms)} – ${fmtWhen(p.until_ms)}`);
  if(p.words&&p.words.length)parts.push("words: "+p.words.join(" "));
  let text=parts.length?"Searched for: "+parts.join(" · "):"";
  if(p.ignored&&p.ignored.length)text+=(text?". ":"")+"Not understood: "+p.ignored.join(", ");
  box.textContent=text;
}
let eventsOffset=0, eventsRequest=0;
document.getElementById("ev-prev").onclick=()=>loadEvents(Math.max(0,eventsOffset-200));
document.getElementById("ev-next").onclick=()=>loadEvents(eventsOffset+200);
async function loadEvents(offset=0){
  const request=++eventsRequest;
  refreshSuppressions();
  refreshCorrectionQueue();
  const p=new URLSearchParams();
  const q=document.getElementById("f-q").value.trim(); if(q)p.set("q",q);
  const cam=document.getElementById("f-cam").value; if(cam)p.set("camera",cam);
  const ty=document.getElementById("f-type").value; if(ty)p.set("type",ty);
  const sv=document.getElementById("f-sev").value; if(sv)p.set("severity",sv);
  const day=document.getElementById("f-day").value; if(day)p.set("day",day);
  const c=document.getElementById("f-conf").value; if(c>0)p.set("min_confidence",c);
  if(document.getElementById("f-threat").checked)p.set("threat","medium");
  p.set("limit","201");p.set("offset",String(offset));
  try{
    const s=await api((q?"/api/events/search?":"/api/events?")+p.toString());
    if(request!==eventsRequest)return;
    eventsOffset=offset;
    document.getElementById("ev-next").disabled=s.events.length<=200;
    document.getElementById("ev-prev").disabled=offset===0;
    document.getElementById("ev-range").textContent=s.events.length?
      (offset+1)+"–"+(offset+Math.min(200,s.events.length)):"No results";
    searchHint(q?s.parsed:null);
    const list=document.getElementById("events-list"); list.innerHTML="";
    if(!s.events.length){ list.innerHTML=`<div class="empty">${q?"Nothing found.":"No events match the filters."}</div>`; return; }
    list.append(...eventRows(s.events.slice(0,200)));
  }catch(e){
    if(request===eventsRequest)document.getElementById("ev-range").textContent="History unavailable";
  }
}
async function refreshCorrectionQueue(){
  const panel=document.getElementById("correction-queue");
  if(!OWNER){panel.classList.add("hidden");return;}
  const list=document.getElementById("correction-queue-list");
  try{
    const rows=(await api("/api/corrections/pending")).corrections||[];
    panel.classList.toggle("hidden",!rows.length);
    document.getElementById("correction-queue-title").textContent=
      `AI corrections awaiting review (${rows.length})`;
    list.replaceChildren();
    for(const correction of rows){
      const row=el("div","hcomp"), label=el("span"), button=el("button");
      label.textContent=`${human(correction.kind)}: ${correction.original_label} → `
        +`${correction.corrected_label}${correction.note?` — ${correction.note}`:""}`;
      button.textContent="Open event";
      button.onclick=()=>openEvent(correction.event_id);
      row.append(label,button);list.append(row);
    }
  }catch(err){
    panel.classList.remove("hidden");
    list.textContent=`Could not load corrections: ${err.message}`;
  }
}
async function refreshSuppressions(){
  const panel=document.getElementById("supp-panel");
  if(!OWNER){ panel.classList.add("hidden"); return; }
  let rules=[];
  try{ rules=(await api("/api/suppressions")).rules||[]; }catch(e){ panel.classList.add("hidden"); return; }
  panel.classList.toggle("hidden",!rules.length);
  const list=document.getElementById("supp-list"); list.replaceChildren();
  for(const r of rules){
    const row=el("div","hcomp"), text=el("span"), button=el("button");
    text.textContent=`${r.camera_name} · ${r.label||r.kind} · since ${fmtWhen(r.created_wall_ms)}${r.reason?" · "+r.reason:""}`;
    button.textContent="Watch again";
    button.onclick=async()=>{
      if(!confirm(`Report ${r.label||r.kind} at this place on ${r.camera_name} again?`))return;
      button.disabled=true;
      try{ await dashboardRequest("/api/suppressions/"+encodeURIComponent(r.rule_id),"DELETE"); loadEvents(); }
      catch(err){ button.disabled=false; text.textContent=err.message; }
    };
    row.append(text,button); list.append(row);
  }
}
// One object as a person would say it - "a white car, plate 93TGCY". The same wording as
// ObjectDetail.phrase() in ai/describe.py, which writes the one-line summary.
function objectPhrase(o){
  if(o.label==="person"){
    const worn=[o.upper?`a ${o.upper} top`:"",o.lower?`${o.lower} below`:""].filter(Boolean);
    return "a person"+(worn.length?" in "+worn.join(" and "):"");
  }
  let phrase="a "+[o.colour,o.label].filter(Boolean).join(" ");
  if(o.plate)phrase+=`, plate ${o.plate}`;
  return phrase;
}
// "That was not a person": the place is remembered and nothing of the kind is reported there.
// "Not a threat" / "A threat": the owner's word on the level the AI gave. Like events - same camera,
// place, mode and time of day - are weighed by it from then on (pipeline/threat.py).
function renderVerdict(e){
  const t=threatOf(e);
  if(!OWNER||!t)return;
  const box=document.getElementById("m-actions"), row=el("div","verdict");
  const label=el("span","muted");
  const current=(e.metadata||{}).feedback;
  label.textContent=current==="benign"?"You said: not a threat. Like events will count less."
    :current==="threat"?"You said: a threat. Like events will count more.":"Was the AI right about this one?";
  const send=async verdict=>{
    try{await dashboardRequest(`/api/events/${encodeURIComponent(e.event_id)}/feedback`,"POST",{verdict});
      await openEvent(e.event_id);}
    catch(err){label.textContent=err.message;}
  };
  const calm=el("button"), worry=el("button");
  calm.textContent=current==="benign"?"Undo":"Not a threat";
  worry.textContent=current==="threat"?"Undo":"A threat";
  calm.onclick=()=>send(current==="benign"?null:"benign");
  worry.onclick=()=>send(current==="threat"?null:"threat");
  row.append(label,calm,worry);box.append(row);
}
function renderDecisionReview(e){
  if(!OWNER)return;
  const box=document.getElementById("m-actions"), row=el("div","correction-review");
  const open=el("button"), status=el("span","muted");
  open.textContent="Correct AI result";
  status.textContent="Add a note; sharing a selected image crop is optional.";
  row.append(open,status);box.append(row);
  open.onclick=async()=>{
    open.disabled=true;
    try{
      const found=(await api(`/api/events/${encodeURIComponent(e.event_id)}/decisions`)).decisions||[];
      if(!found.length){status.textContent="No decision record is available.";return;}
      const form=el("form","correction-form"), choice=el("select"), label=el("input");
      const note=el("textarea"), consent=el("input"), consentLabel=el("label");
      const send=el("button"), result=el("span","muted");
      for(const decision of found){
        const option=el("option");
        option.value=decision.decision_id;
        option.textContent=`${human(decision.kind)}: ${decision.label}`;
        choice.append(option);
      }
      label.setAttribute("aria-label","Correct label");
      label.placeholder="Correct label";label.maxLength=64;label.required=true;
      label.value=found[0].label;
      choice.onchange=()=>{label.value=found.find(d=>d.decision_id===choice.value)?.label||"";};
      note.setAttribute("aria-label","Correction note");
      note.placeholder="What was wrong?";note.maxLength=500;
      consent.type="checkbox";
      consent.disabled=!(e.snapshot_path&&e.bbox);
      consentLabel.append(consent,document.createTextNode(" Share selected crop for review"));
      send.type="submit";send.textContent="Save correction";
      let correctionId=crypto.randomUUID(), attempted="";
      const saved=el("div","correction-review");
      async function refreshSaved(){
        const entries=await Promise.all(found.map(async decision=>({
          decision,
          corrections:(await api(`/api/decisions/${encodeURIComponent(decision.decision_id)}/corrections`)).corrections||[],
        })));
        const rows=entries.flatMap(({decision,corrections})=>
          corrections.map(correction=>({decision,correction})));
        const reviews=await Promise.all(rows.map(async ({correction})=>
          (await api(`/api/corrections/${encodeURIComponent(correction.correction_id)}/reviews`)).reviews||[]));
        saved.replaceChildren();
        for(const [index,{decision,correction}] of rows.entries()){
          const line=el("div","correction-review"), description=el("span","muted");
          const latest=reviews[index].at(-1);
          description.textContent=`${human(decision.kind)}: ${decision.label} → ${correction.corrected_label}`
            +(correction.note?` — ${correction.note}`:"")
            +` (${latest?.status||"unreviewed"})`;
          const approve=el("button"), reject=el("button"), reviewStatus=el("span","muted");
          approve.type=reject.type="button";
          approve.textContent="Approve for local evaluation";
          reject.textContent="Reject label";
          let reviewId="", attemptedStatus="";
          async function review(status){
            if(status!==attemptedStatus)reviewId=crypto.randomUUID();
            attemptedStatus=status;
            approve.disabled=reject.disabled=true;
            try{
              await dashboardRequest(`/api/corrections/${encodeURIComponent(correction.correction_id)}/reviews`,
                "POST",{review_id:reviewId,status,note:""});
              reviewStatus.textContent=status==="validated"
                ?"Approved for local evaluation; the active model stays unchanged."
                :"Rejected from local evaluation.";
              await refreshSaved();
              refreshCorrectionQueue();
            }catch(err){reviewStatus.textContent=err.message;approve.disabled=reject.disabled=false;}
          }
          approve.onclick=()=>review("validated");
          reject.onclick=()=>review("rejected");
          line.append(description,approve,reject,reviewStatus);
          saved.append(line);
        }
      }
      form.append(choice,label,note,consentLabel,send,result);
      form.onsubmit=async event=>{
        event.preventDefault();send.disabled=true;
        try{
          const payload={corrected_label:label.value.trim().toLowerCase(),
            note:note.value.trim(),share_for_learning:consent.checked};
          const signature=JSON.stringify([choice.value,payload]);
          if(attempted&&signature!==attempted)correctionId=crypto.randomUUID();
          attempted=signature;payload.correction_id=correctionId;
          const answer=await dashboardRequest(
            `/api/decisions/${encodeURIComponent(choice.value)}/corrections`,"POST",payload);
          result.textContent=answer.status==="applied"
            ?"Saved locally. Shared crops enter a bounded review queue.":"Already saved.";
          form.reset();send.disabled=true;
          try{await refreshSaved();}
          catch(err){result.textContent+=` Could not refresh saved corrections: ${err.message}`;}
          refreshCorrectionQueue();
        }catch(err){result.textContent=err.message;send.disabled=false;}
      };
      row.replaceChildren(saved,form);
      try{await refreshSaved();}
      catch(err){result.textContent=`Could not load saved corrections: ${err.message}`;}
    }catch(err){status.textContent=err.message;open.disabled=false;}
  };
}
function renderFalseAlarm(e){
  const box=document.getElementById("m-actions"); box.replaceChildren();
  if(!OWNER||!OBJECT_EVENTS.has(e.type))return;
  const meta=e.metadata||{}, status=el("span","muted"), button=el("button");
  if(meta.false_alarm&&e.suppression_active!==false){
    status.textContent=meta.suppression_rule_id
      ?"Marked as a false alarm: nothing of this kind is reported at this place."
      :"Marked as a false alarm.";
    if(meta.suppression_rule_id){
      button.textContent="Undo";
      button.onclick=async()=>{
        button.disabled=true;
        try{ await dashboardRequest("/api/suppressions/"+encodeURIComponent(meta.suppression_rule_id),"DELETE");
          await openEvent(e.event_id); loadEvents(); }
        catch(err){ status.textContent=err.message; button.disabled=false; }
      };
      box.append(button);
    }
  }else{
    button.className="danger";
    if(meta.false_alarm)status.textContent="Past false alarm. No active exclusion.";
    button.textContent=meta.false_alarm?"Renew exclusion":"False alarm — stop reporting this place";
    button.onclick=async()=>{
      if(!confirm(`Stop reporting ${e.object_class||"objects"} at this place on ${e.camera_name}? You can undo it.`))return;
      button.disabled=true;
      try{ await dashboardRequest(`/api/events/${encodeURIComponent(e.event_id)}/false-alarm`,"POST",{reason:""});
        await openEvent(e.event_id); loadEvents(); }
      catch(err){ status.textContent=err.message; button.disabled=false; }
    };
    box.append(button);
  }
  box.append(status);
}
// How serious the AI judged it, and why: "HIGH (75) — in a private area · night · stayed 45 s".
function threatRow(e){
  const t=threatOf(e);
  if(!t)return "";
  const muted=t.muted?" — mode off, not sent":"";
  return `<div class="k">Threat</div><div>${threatChip(e)} <span class="muted">${escapeHTML(t.score)}</span>${muted}<br>
    <span class="muted">${escapeHTML((t.reasons||[]).join(" · "))}</span></div>`;
}
// The second look on the 1080p still. It confirms; "not seen again" is no verdict - the still
// arrives two seconds late and a walker has often left the picture by then.
function secondLookRow(meta){
  if(meta.verified===undefined)return "";
  const text=meta.verified
    ?(meta.verified_where==="place"?"Confirmed on the 1080p still":"Confirmed on the 1080p still (had moved on)")
    :"Not seen again on the 1080p still — they may simply have left the picture";
  return `<div class="k">Second look</div><div>${text}</div>`;
}
// Where else this visit was seen, in order; this event among them, the others a click away.
function renderVisit(e,kv){
  const box=kv.querySelector("#m-visit");
  if(!box)return;
  const all=[...(e.visit_events||[]),e].sort((a,b)=>a.started_wall_ms-b.started_wall_ms);
  for(const other of all){
    // "02:15 · Driveway · Person Detected — a person in a dark top (stayed 45 s) · high"
    const meta=other.metadata||{};
    const said=other.summary||meta.ai_summary||meta.summary;
    const stayed=other.dwell_s??meta.dwell_s;
    const level=other.threat_level||(meta.threat&&meta.threat.level);
    const line=el("div"), label=`${fmtTime(other.started_wall_ms)} · ${other.camera_name} · ${human(other.type)}`
      +(said?` — ${said}`:"")+(stayed?` (stayed ${stayed} s)`:"")+(level&&level!=="none"?` · ${level}`:"");
    if(other.event_id===e.event_id){
      line.textContent=label+" (this one)";
    }else{
      const link=el("button","visit-link");
      link.textContent=label;
      link.onclick=()=>openEvent(other.event_id);
      line.append(link);
    }
    box.append(line);
  }
}
document.getElementById("f-q").addEventListener("keydown",e=>{ if(e.key==="Enter")loadEvents(); });
document.getElementById("f-q").addEventListener("search",()=>loadEvents());
const eventDialog=document.getElementById("modal");
let eventRequest=0, eventOrigin=null;
function showEvent(origin){
  if(!eventDialog.open){
    eventOrigin=origin;
    eventDialog.showModal();
  }
  eventDialog.querySelector(".box").scrollTop=0;
  document.getElementById("m-close").focus();
}
async function openEvent(id){
  const request=++eventRequest;
  const origin=document.activeElement;
  try{
    const e=await api("/api/events/"+id);
    if(request!==eventRequest)return;
    if(e.type==="daily_report"||e.type==="system_notice"){  // a report or a notice: its words only
      const meta=e.metadata||{};
      document.getElementById("m-title").textContent=`${meta.title||"Report"} — ${fmtWhen(e.started_wall_ms)}`;
      document.getElementById("m-baa").innerHTML="";document.getElementById("m-clip").innerHTML="";
      document.getElementById("m-actions").replaceChildren();
      const kv=document.getElementById("m-kv");kv.replaceChildren();
      for(const line of meta.lines||[meta.text||""]){const d=el("div");d.style.gridColumn="1 / -1";d.textContent=line;kv.append(d);}
      showEvent(origin);
      return;
    }
    document.getElementById("m-title").textContent=human(e.type)+" — "+fmtTime(e.started_wall_ms);
    const baa=document.getElementById("m-baa"); baa.innerHTML="";
    if(NO_MEDIA)baa.textContent="Snapshots and recordings are available at home or via the direct address.";
    // "Full" is the 1080p still taken right after the event; it is where plates are read.
    if(!NO_MEDIA)[["before","Before"],["snapshot","Event"],["after","After"],["full","Full 1080p"]].forEach(([k,lbl])=>{
      if(e[k+"_path"]||(k==="snapshot"&&e.snapshot_path)||(k==="full"&&e.metadata&&e.metadata.full_path)){
        const f=el("figure"); f.innerHTML=`<figcaption>${lbl}</figcaption>
          <img src="${escapeHTML("/api/events/"+encodeURIComponent(id)+"/evidence/"+k)}"/>`;
        baa.appendChild(f);
      }
    });
    const clip=document.getElementById("m-clip");
    clip.innerHTML = e.clip_path&&!NO_MEDIA? `<video controls src="${escapeHTML("/api/events/"+encodeURIComponent(id)+"/evidence/clip")}"></video>`:"";
    if(!NO_MEDIA&&e.metadata?.original){
      const original=e.metadata.original;
      if(original.status==="saved"){
        const link=el("a");
        link.href="/api/events/"+encodeURIComponent(id)+"/evidence/original";
        link.download="original.mp4";
        link.textContent=`Download original · ${original.frames} frames · ${original.fps} fps`;
        clip.appendChild(link);
      }else{
        const note=el("p","muted");
        note.textContent="Original unavailable · "+original.status;
        clip.appendChild(note);
      }
    }
    const kv=document.getElementById("m-kv");
    const details=(e.metadata&&e.metadata.ai_details)||{};
    const lines=[...(details.people||[]),...(details.vehicles||[]),details.notes||""].filter(Boolean);
    // Each object on its own line: with two cars in view, only this says which has the plate.
    // It is also all there is when no closer-look details are available.
    const objects=(e.metadata&&e.metadata.objects)||[];
    const objectsRow=objects.length
      ?`<div class="k">Objects</div><div>${objects.map(o=>escapeHTML(objectPhrase(o))).join("<br>")}</div>`:"";
    kv.innerHTML=`<div class="k">Description</div><div>${escapeHTML((e.metadata&&(e.metadata.ai_summary||e.metadata.summary))||"—")}
      ${lines.map(l=>`<br><span class="muted">· ${escapeHTML(l)}</span>`).join("")}</div>
      ${objectsRow}
      <div class="k">Camera</div><div>${escapeHTML(e.camera_name)}</div>
      ${(e.visit_events||[]).length?'<div class="k">Visit</div><div id="m-visit"></div>':""}
      ${threatRow(e)}
      <div class="k">Severity</div><div><span class="sev ${sevClass(e.severity)}">${escapeHTML(e.severity)}</span></div>
      <div class="k">Confidence</div><div>${e.confidence?(e.confidence*100).toFixed(0)+"%":"—"}</div>
      <div class="k">Class</div><div>${escapeHTML(e.object_class||"—")}</div>
      <div class="k">Zone</div><div>${escapeHTML(e.zone||"—")}</div>
      <div class="k">Track</div><div>${e.track_id!=null?("#"+escapeHTML(e.track_id)):"—"}</div>
      ${secondLookRow(e.metadata||{})}
      <div class="k">Event ID</div><div class="muted">${escapeHTML(e.event_id)}</div>`;
    renderVisit(e,kv);
    renderFalseAlarm(e);
    renderVerdict(e);
    renderDecisionReview(e);
    showEvent(origin);
  }catch(e){}
}
function closeModal(){
  ++eventRequest;
  eventDialog.close();
}
eventDialog.addEventListener("cancel",()=>{++eventRequest;});
eventDialog.addEventListener("close",()=>{
  if(eventDialog.open)return;
  document.getElementById("m-clip").replaceChildren();
  // A live refresh can replace the original button while the dialog is open.
  if(eventOrigin?.dataset.eventKey&&!eventOrigin.isConnected&&document.activeElement===document.body){
    const rows=document.querySelectorAll(".ev[data-event-key]");
    const match=[...rows].find(r=>r.dataset.eventKey===eventOrigin.dataset.eventKey&&r.getClientRects().length);
    match?.focus();
  }
  eventOrigin=null;
});
eventDialog.onclick=e=>{ if(e.target===eventDialog)closeModal(); };
document.getElementById("m-close").addEventListener("click",closeModal);
document.getElementById("ev-refresh").addEventListener("click",()=>loadEvents());

// ---- SSE live events ----
function startSSE(){
  // Finite requests work identically on the local and read-only HTTPS listeners.
  let previous="";
  async function poll(){
    try{
      const result=await api("/api/events?limit=60");
      const revision=JSON.stringify(result.events);
      if(revision===previous)return;
      const feed=document.getElementById("live-feed");
      const rows=eventRows(result.events);
      if(!rows.length){
        const empty=el("div","empty");empty.textContent="No recent events.";rows.push(empty);
      }
      feed.replaceChildren(...rows);
      previous=revision;
      if(!eventsOffset&&!document.getElementById("tab-events").classList.contains("hidden"))loadEvents();
    }catch(_){}finally{setTimeout(poll,3000);}
  }
  poll();
}

// ---- init ----
(async function init(){
  await authReady;
  EVENT_TYPES.forEach(t=>{ const o=el("option"); o.value=t; o.textContent=human(t);
    document.getElementById("f-type").appendChild(o); });
  try{ const s=await api("/api/status");
    (s.cameras||[]).forEach(c=>{ const o=el("option"); o.value=c.id; o.textContent=c.name;
      document.getElementById("f-cam").appendChild(o); });
  }catch(e){}
  let access;
  try{access=await api("/api/network");}
  catch(_){
    access={view_only:true,via_tunnel:true,via_internet:true};
    const retry=el("button");
    retry.textContent="Connection interrupted. Viewing only. Retry access";
    retry.onclick=()=>location.reload();
    document.querySelector("main").prepend(retry);
  }
  VIEW_ONLY=!!access.view_only;
  NO_MEDIA=!!access.via_tunnel;
  if(!access.view_only){ try{ await api("/api/suppressions"); OWNER=true; }catch(e){} }
  if(!OWNER)document.querySelectorAll('[data-tab="alerts"],#tab-phone .access-link-panel,#tab-phone .phone-more').forEach(node=>node.classList.add("hidden"));
  if(access.view_only){
    // A visitor watching through the internet: the Phone tab stays, because that is where push
    // is switched on - and push works only through the internet address.
    document.querySelectorAll('[data-tab="cameras"],[data-tab="system"],[data-tab="storage"],#gpu-chip,#cpu-chip,#tab-phone .access-link-panel,#tab-phone .phone-more').forEach(node=>node.classList.add("hidden"));
  }else{
    // The owner's phone away from home: everything but what stays at home - cameras (their
    // probes reach into the home network), new codes and the Wi-Fi firewall.
    if(access.via_internet)document.querySelectorAll('[data-tab="cameras"],#tab-phone .access-link-panel,#lan-section').forEach(node=>node.classList.add("hidden"));
    if(!access.via_internet)refreshCameras();
    pollSystem(); pollHealth(); pollNetsense();
    setInterval(pollSystem,2000);
    setInterval(pollHealth,3000);
    setInterval(pollNetsense,10000);
  }
  async function refreshStatus(){
    await pollStatus();
    setTimeout(refreshStatus,1500);
  }
  refreshStatus(); startSSE();
})();
