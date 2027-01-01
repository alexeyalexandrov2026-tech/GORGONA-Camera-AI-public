"use strict";
// One shared authentication flow; video and EventSource use an HttpOnly session cookie.
let CSRF = "";
let configuredCameras = [];
const escapeHTML = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const $ = id => document.getElementById(id);
function message(id, text, error=false){$(id).textContent=text;$(id).classList.toggle("error",error);}
async function rawRequest(path, options={}){
  // Channel probes are sequential. Allow the same budget as Test video for each slot.
  const discovery=path==="/api/cameras/discover";
  const slots=discovery?Math.max(1,Math.min(32,Number(JSON.parse(options.body).max_channels)||8)):1;
  const timeout=path.endsWith("/password")||path.endsWith("/setup/cable")?130000:
    discovery||path.split("?")[0]==="/api/cameras/test"?45000*slots:15000;
  const response=await fetch(path,{signal:AbortSignal.timeout(timeout),...options,headers:{"Content-Type":"application/json",...(options.headers||{})}});
  const data=response.status===204?{}:await response.json();
  if(!response.ok){const detail=Array.isArray(data.detail)?data.detail.map(e=>e.msg).join("; "):data.detail;const error=new Error(detail||`HTTP ${response.status}`);error.status=response.status;throw error;}
  return data;
}
// A phone opened through an access link remembers its code, so it signs in again by itself after the monitor
// restarts or its day-long session ends. Revoking the code on the computer still cuts it off.
const PAIR_KEY="gorgona-pair";
function storedCode(){try{return localStorage.getItem(PAIR_KEY)||"";}catch(_){return "";}}
function storeCode(code){try{if(code)localStorage.setItem(PAIR_KEY,code);else localStorage.removeItem(PAIR_KEY);}catch(_){}}
function installedApp(){
  return window.navigator.standalone===true||window.matchMedia("(display-mode: standalone)").matches;
}
async function authenticate(){
  const paired=new URLSearchParams(location.hash.slice(1)).get("pair");
  if(paired){
    // Point "Add to Home Screen" at this code: an installed app has storage of its own, so
    // whatever Safari remembers is invisible to it and it would ask for the key on every launch.
    const link=$("app-manifest");
    if(link)link.href="/manifest.webmanifest?code="+encodeURIComponent(paired);
    // Keep the code in the address bar until the app is installed; once it is, the start URL
    // carries it and the bar can be clean.
    if(installedApp())history.replaceState(null,"",location.pathname);
  }
  const login=async code=>{
    const session=await rawRequest("/api/session",{method:"POST",body:JSON.stringify({token:code})});
    CSRF=session.csrf;
    return session;
  };
  if(paired){
    try{await login(paired);storeCode(paired);return;}catch(_){}
  }
  try{const session=await rawRequest("/api/session");CSRF=session.csrf;return;}catch(_){}
  let revoked=false;
  const remembered=storedCode();
  if(remembered){
    try{await login(remembered);return;}
    catch(error){if(error.status===401){storeCode("");revoked=true;}}
  }
  if(revoked||paired)$("login-hint").textContent="This access link is no longer valid. Ask the administrator for a new link.";
  $("login-dialog").showModal();
  return new Promise(resolve=>{$("login-form").onsubmit=async event=>{
    event.preventDefault();
    const typed=$("login-token").value;
    try{const session=await login(typed);
      // Keep a code entered from a personal access link, so this phone is never asked twice - it is
      // asked at all only because an app on the Home Screen cannot see what Safari stored.
      // The server says which kind of key it was; the owner's own is not kept here.
      if(session.guest)storeCode(typed);
      $("login-token").value="";$("login-dialog").close();resolve();
    }catch(error){message("login-error",error.message,true);}
  };});
}
$("login-dialog").addEventListener("cancel",event=>event.preventDefault());
const authReady=authenticate();
let renewingSession=null;
async function dashboardRequest(path,method="GET",data){
  await authReady;
  const send=()=>rawRequest(path,{method,headers:{"X-Gorgona-Token":CSRF},...(data===undefined?{}:{body:JSON.stringify(data)})});
  try{return await send();}catch(error){
    if(error.status!==401)throw error;
    // The server can restart or expire a session while this tab stays open for days.
    // Share one renewal across concurrent polls; only retry after authentication rejection.
    if(!renewingSession)renewingSession=authenticate().finally(()=>{renewingSession=null;});
    await renewingSession;
    return send();
  }
}
function showTab(name){document.querySelector(`#nav button[data-tab="${name}"]`).click();}
async function refreshCameras(){
  try{
    const data=await dashboardRequest("/api/cameras");configuredCameras=data.cameras;
    $("setup-welcome").classList.toggle("hidden",configuredCameras.length>0);
    $("camera-list").replaceChildren();
    for(const camera of configuredCameras){
      const panel=document.createElement("article");panel.className="panel cam-settings";
      panel.innerHTML=`<h3>${escapeHTML(camera.name)}</h3><p>${escapeHTML(camera.host||camera.kind)} · channel ${camera.channel+1} · ${camera.enabled?escapeHTML(camera.runtime?.state||"connecting"):"disabled"}</p><div class="toolbar"><button data-action="edit">Edit</button><button data-action="test">Test video</button><button data-action="zone">Zones</button><button data-action="toggle">${camera.enabled?"Disable":"Enable"}</button><button class="danger" data-action="delete">Delete</button></div>`;
      panel.querySelector('[data-action="edit"]').onclick=()=>editCamera(camera);
      if(camera.kind==="hd_vendor"&&camera.host){
        const more=document.createElement("button");
        more.textContent="Add another channel";
        more.onclick=()=>editCamera(null,camera);
        panel.querySelector(".toolbar").append(more);
      }
      if(camera.login_required){
        panel.querySelector("p").textContent="Login required on this PC. Edit credentials, then enable the camera.";
      }
      if(camera.has_credentials&&["onvif","rtsp","snapshot","mjpeg"].includes(camera.kind)){
        const change=document.createElement("button");
        change.textContent="Device password";
        change.onclick=()=>editAccount(camera);
        panel.querySelector(".toolbar").append(change);
      }
      panel.querySelector('[data-action="zone"]').onclick=()=>editZones(camera);
      panel.querySelector('[data-action="test"]').onclick=event=>busy(event.target,async()=>{const result=await dashboardRequest("/api/cameras/test","POST",{id:camera.id,host:camera.host,kind:camera.kind,channel:camera.channel,stream:camera.stream,control_port:camera.control_port,stream_port:camera.stream_port,http_port:camera.http_port,url:camera.url||undefined});message("camera-message",result.ok?`Video received: ${result.width} × ${result.height}, ${result.codec}`:result.detail,!result.ok);});
      panel.querySelector('[data-action="toggle"]').onclick=event=>busy(event.target,async()=>{await dashboardRequest(`/api/cameras/${encodeURIComponent(camera.id)}`,"PATCH",{enabled:!camera.enabled});await refreshCameras();});
      panel.querySelector('[data-action="delete"]').onclick=()=>{if(confirm(`Delete camera "${camera.name}"? Saved events are kept.`))busy(panel.querySelector('[data-action="delete"]'),async()=>{await dashboardRequest(`/api/cameras/${encodeURIComponent(camera.id)}`,"DELETE");await refreshCameras();});};
      $("camera-list").append(panel);
    }
  }catch(error){message("camera-message",error.message,true);}
}
async function busy(button,action){button.disabled=true;try{await action();}catch(error){message("camera-message",error.message,true);}finally{button.disabled=false;}}
let editingCamera=null,relocating=false;
let cameraStep=0, cameraRevision=0;
function clearCameraPreview(){
  $("camera-preview").hidden=true;
  $("camera-preview").removeAttribute("src");
  $("camera-review").textContent="";
}
function stepCamera(step){
  if(step!==2)clearCameraPreview();
  cameraStep=step;
  $("stop-discovery").hidden=true;
  cameraRevision++;
  document.querySelectorAll(".camera-steps li").forEach((li,i)=>{
    if(i===step)li.setAttribute("aria-current","step");else li.removeAttribute("aria-current");
  });
  $("camera-pick").hidden=step!==0;
  $("camera-form").hidden=step===0;
  $("connection-fields").hidden=step!==1;
  $("camera-review").hidden=step!==2;
  $("camera-save").hidden=step!==2&&(!editingCamera||relocating);
  $("save-phone").hidden=step!==2||!!editingCamera||!localCableOwner;
  $("phone-scope").hidden=$("save-phone").hidden;
  $("camera-relocate").hidden=!editingCamera;
  $("camera-test").hidden=step!==1;
  $("camera-back").hidden=step===1&&!!editingCamera;
  $("camera-dialog").scrollTop=0;
  message("form-message","");
  if($("camera-dialog").open)$(["find-devices","cam-name","camera-save"][step]).focus();
}
let suggestedStream="";
function selectSource(kind,device){
  $("cam-kind").value=kind;
  suggestedStream=kind==="rtsp"&&device?.kind==="rtsp"?
    (device.secure?"rtsps":"rtsp")+"://{host}:"+device.port+(device.path||"/"):"";
  $("cam-url").value=suggestedStream;
  $("cam-channel").value=kind==="usb"?(device?.channel??0)+1:
    (editingCamera?.kind===kind?editingCamera.channel+1:1);
  $("cam-host").value=device?.host||"";
  $("cam-http_port").value=device?.port||80;
  $("cam-onvif_https").checked=!!device?.secure;
  $("cam-username").value=$("cam-password").value="";
  $("show-login").checked=false;$("cam-password").type="password";
  $("cam-name").value=(editingCamera?.name||device?.name||device?.model||"New camera").slice(0,100);
  if(kind==="hd_vendor"&&device?.via==="Direct Ethernet"){
    $("cam-stream").value="main";
    $("cam-name").value=editingCamera?.name||"Camera 1";
    $("cam-control_port").value=6001;$("cam-stream_port").value=6002;
  }
  if(relocating&&editingCamera?.has_credentials&&kind!=="usb"){
    $("cam-username").required=$("cam-password").required=true;
    $("cam-password").placeholder="Enter the device password again";
  }
  $("discovery-list").replaceChildren();
  message("device-identity","");
  cameraFields();
  stepCamera(1);
  if(kind==="hd_vendor"&&device?.via==="Direct Ethernet"){
    const saved=configuredCameras.some(c=>c.host===device.host&&c.kind===kind&&c.has_credentials&&!c.login_required&&c.control_port===6001);
    message("form-message",saved?"Use the saved account to find channels, or enter a different login.":
      "Enter the recorder login, then choose Find NVR channels. Only channels with video appear.");
    $(saved?"camera-discover":"cam-username").focus();
  }
}
document.querySelectorAll("[data-source]").forEach(button=>{
  button.onclick=()=>selectSource(button.dataset.source);
});
$("camera-back").onclick=()=>stepCamera(cameraStep-1);
function showSources(devices){
  const groups=new Map();
  for(const source of devices){
    const key=source.kind==="usb"?"usb:"+source.channel:source.host;
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(source);
  }
  let network=0,local=0;
  for(const group of groups.values()){
    const direct=group.find(d=>d.via==="Direct Ethernet");
    const device=direct||group[0],usb=device.kind==="usb";
    if(usb)local++;else network++;
    const card=document.createElement("section");
    const title=document.createElement("strong"),info=document.createElement("small");
    title.textContent=[...new Set([device.name,device.model].filter(Boolean))].join(" · ");
    const known=configuredCameras.some(c=>usb?c.kind==="usb"&&c.channel===device.channel:c.host===device.host);
    info.textContent=(usb?"Local input "+(device.channel+1):device.host)+" · "+
      [...new Set(group.map(d=>d.via))].join(" / ")+(known?" · Already in use":"");
    card.append(title,info);
    const add=(label,kind,source)=>{
      const button=document.createElement("button");
      button.type="button";button.textContent=label;
      button.onclick=()=>selectSource(kind,source);
      card.append(button);
    };
    if(direct)add("Connect HD recorder","hd_vendor",direct);
    for(const d of group){
      if(d===direct)continue;
      if(usb)add("Test local input","usb",d);
      else if(d.kind==="onvif")add("Use ONVIF · "+(d.secure?"HTTPS":"HTTP")+" "+d.port,"onvif",d);
      else if(d.kind==="rtsp")add("Use "+(d.secure?"RTSPS":"RTSP")+" · "+d.port+(d.path||" /"),"rtsp",d);
      else{
        add("Set up ONVIF","onvif",d);
        add("Set up RTSP","rtsp",d);
      }
    }
    if(!usb&&!direct)add("Anko / HD channels (compatible recorders only)","hd_vendor",device);
    $("found-devices").append(card);
  }
  $("find-help").hidden=network>0;
  return "Network devices: "+network+" · Local inputs: "+local+".";
}
let pendingSources=null;
let localCableOwner=false;
let cableId="";
async function setupCable(action){
  const revision=cameraRevision;
  if(!cableId||!localCableOwner||cameraStep!==0)return;
  const applying=action==="apply";
  const buttons=[$("cable-listen"),$("cable-apply"),$("find-devices")];
  buttons.forEach(b=>b.disabled=true);
  $("cable-apply").hidden=true;
  message("cable-status",applying?"Approve Windows access. Checking the recorder before saving…":
    "Approve Windows access. Listening on the cable for 18 seconds…");
  try{
    const result=await dashboardRequest("/api/cameras/setup/cable","POST",{action,cable_id:cableId,confirm:true});
    if(revision!==cameraRevision)return;
    if(applying){
      $("cable-setup").hidden=true;
      selectSource("hd_vendor",{host:result.host,via:"Direct Ethernet"});
    }else{
      message("cable-status",`Device ${result.host} · PC ${result.adapter} → ${result.local}/${result.prefix}. Confirm within two minutes to save this address only if the HD recorder responds. No gateway or DNS will be added. To reuse this port with a router, set Windows Ethernet IP assignment to Automatic (DHCP).`);
      $("cable-apply").hidden=false;
    }
  }catch(error){if(revision===cameraRevision)message("cable-status",error.message,true);}
  finally{buttons.forEach(b=>b.disabled=false);}
}
$("cable-listen").onclick=()=>setupCable("listen");
$("cable-apply").onclick=()=>setupCable("apply");
async function findSources(){
  const revision=cameraRevision;
  cableId="";$("cable-setup").hidden=$("cable-apply").hidden=true;
  message("cable-status","");
  $("find-devices").disabled=true;
  $("found-devices").replaceChildren();
  $("find-help").hidden=true;
  message("find-status","Looking for ONVIF, RTSP, recorders and local video inputs…");
  try{
    pendingSources??=dashboardRequest("/api/cameras/setup/sources","POST",{}).finally(()=>{pendingSources=null;});
    const [{devices,unavailable,interfaces,incomplete=0,cable_id=""},access]=await Promise.all([
      pendingSources,dashboardRequest("/api/network").catch(()=>null)
    ]);
    if(revision!==cameraRevision)return;
    localCableOwner=!!(access?.local&&access.owner&&!access.via_internet);
    cableId=cable_id;
    $("cable-setup").hidden=!cableId||!localCableOwner;
    const result=showSources(devices);
    const network=devices.some(d=>d.kind!=="usb");
    const hint=cableId?" For a dedicated Ethernet cable, use the check below.":
      !interfaces?" Connect this computer to the recorder’s local network, then search again.":
      incomplete?" Incomplete service announcements: "+incomplete+". Search again to retry.":
      !network&&!unavailable.some(x=>x!=="Local video")?" No network camera or recorder replied.":"";
    message("find-status",result+" Network interfaces: "+interfaces+"."+
      (unavailable.length?" Unavailable: "+unavailable.join(", ")+".":"")+hint+
      (network?" Check the device before entering a login.":""));
  }catch(error){if(revision===cameraRevision)message("find-status",error.message,true);}
  finally{if(!pendingSources)$("find-devices").disabled=false;}
}
$("find-devices").onclick=findSources;
$("camera-relocate").onclick=()=>{
  relocating=true;
  $("cam-username").value=$("cam-password").value="";
  stepCamera(0);
  return findSources();
};
$("camera-form").addEventListener("input",event=>{
  if(["cam-host","cam-kind","cam-stream","cam-control_port","cam-stream_port",
      "cam-username","cam-password","discover-count"].includes(event.target.id)){
    $("discovery-list").replaceChildren();
    message("form-message","");
  }
  cameraRevision++;
  $("stop-discovery").hidden=true;
  if(cameraStep===2)stepCamera(1);
});
$("camera-dialog").addEventListener("close",()=>{
  cameraRevision++;
  clearCameraPreview();
  $("cam-password").value="";
  $("cam-password").type="password";
});
const helpByMaker={
  other:["Find the exact model on the device label and use the recovery option in its official app.",""],
  hikvision:["Open Forgot Password in the device browser or recorder. Use the registered verification method.","https://www.hikvision.com/content/dam/hikvision/en/support/faq/How-to-Do-Self-Service-Password-Reset-on-Hikvision-Device-Web-Browser.pdf"],
  dahua:["Use Forgot Password on the recorder or camera. For supported devices follow the DMSS recovery flow.","https://dahuawiki.com/FAQ/Password_Reset_Instructions"],
  reolink:["Use password recovery on the recorder if recovery email or security questions were configured. Check the model in Reolink Support.","https://support.reolink.com/"],
  axis:["Look up the exact model in AXIS Help. If administrator access is lost, follow that model’s recovery instructions.","https://help.axis.com/"]
};
function recovery(){
  const [steps,url]=helpByMaker[$("camera-maker").value];
  $("camera-help-text").textContent=steps;
  $("camera-support").textContent=url?"Official instructions · "+url:"";
}
$("camera-maker").onchange=recovery;
$("identify-device").onclick=async event=>{
  const revision=cameraRevision;
  const data=cameraSpec();
  if(!data.host)return message("device-identity","Enter the private camera address first.",true);
  event.target.disabled=true;
  try{
    const result=await dashboardRequest("/api/cameras/setup/identify","POST",{
      host:data.host,port:data.http_port,secure:data.onvif_https,username:data.username,password:data.password});
    if(revision!==cameraRevision)return;
    const title=[result.manufacturer,result.model].filter(Boolean).join(" · ");
    message("device-identity",title||"No manufacturer information returned.");
    $("camera-maker").value=Object.keys(helpByMaker).find(key=>title.toLowerCase().includes(key))||"other";
    recovery();
  }catch(error){if(revision===cameraRevision)message("device-identity",error.message,true);}
  finally{event.target.disabled=false;}
};
function makePassword(){
  const chars="ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%_-";
  const bytes=new Uint8Array(20);
  let password;
  do{
    crypto.getRandomValues(bytes);
    password=Array.from(bytes,n=>chars[n&63]).join("");
  }while(!/[A-Z]/.test(password)||!/[a-z]/.test(password)||!/\d/.test(password)||!/[!@#$%_-]/.test(password));
  return password;
}
$("make-login").onclick=()=>{
  $("cam-password").value=makePassword();
  $("cam-password").dispatchEvent(new Event("input",{bubbles:true}));
  message("form-message","Save this password in your password manager and set it on the device before testing.");
};
$("show-login").onchange=()=>{$("cam-password").type=$("show-login").checked?"text":"password";};
let accountCamera=null,changing=false;
function editAccount(camera){
  accountCamera=camera;
  $("account-form").reset();
  $("account-new").type="password";
  $("account-submit").disabled=false;
  $("account-target").textContent=camera.name+" · "+camera.host;
  const channels=$("account-channels");
  channels.querySelectorAll("label").forEach(element=>element.remove());
  for(const item of configuredCameras.filter(c=>c.host===camera.host&&c.has_credentials&&
    ["onvif","rtsp","mjpeg","snapshot"].includes(c.kind))){
    const label=document.createElement("label"),box=document.createElement("input");
    label.className="check";
    box.type="checkbox";box.value=item.id;
    box.checked=item.id===camera.id;
    box.onchange=()=>{if(item.id===camera.id)box.checked=true;};
    label.append(box,document.createTextNode(item.name+" · "+item.kind.toUpperCase()));
    channels.append(label);
  }
  $("account-port").value=camera.onvif_https?camera.http_port:443;
  message("account-status","");
  $("account-dialog").showModal();
}
$("account-close").onclick=()=>$("account-dialog").close();
$("account-dialog").oncancel=event=>{if(changing)event.preventDefault();};
$("account-dialog").onclose=()=>{$("account-form").reset();accountCamera=null;};
$("account-form").oninput=event=>{
  if(event.target.id!=="account-confirm")$("account-confirm").checked=false;
};
$("account-generate").onclick=()=>{
  $("account-new").value=makePassword();
  $("account-confirm").checked=false;
};
$("account-show").onchange=()=>{$("account-new").type=$("account-show").checked?"text":"password";};
$("account-form").onsubmit=async event=>{
  event.preventDefault();
  if(changing||!accountCamera||$("account-submit").disabled)return;
  const targets=Array.from($("account-channels").querySelectorAll("input:checked"),i=>i.value);
  const body={targets,host:accountCamera.host,port:Number($("account-port").value),
    account:$("account-user").value.trim(),admin:$("account-admin").value.trim(),
    authorization:$("account-auth").value,replacement:$("account-new").value,confirm:$("account-confirm").checked};
  changing=true;
  for(const input of $("account-form").elements)input.disabled=true;
  message("account-status","Waiting for device confirmation…");
  try{
    const data=await dashboardRequest("/api/cameras/"+encodeURIComponent(accountCamera.id)+"/password","POST",body);
    $("account-dialog").close();
    await refreshCameras();
    message("camera-message","Device confirmed the change. Checking video…");
    const results=[];
    for(const id of data.updated){
      const camera=configuredCameras.find(c=>c.id===id);
      let ok=false;
      if(camera){
        try{
          const probe=await dashboardRequest("/api/cameras/test","POST",{id,host:camera.host,kind:camera.kind});
          ok=probe.ok;
        }catch(_){ok=false;}
      }
      results.push({name:camera?.name||id,ok});
    }
    const failed=results.filter(r=>!r.ok);
    message("camera-message","Password updated. Video verified on "+(results.length-failed.length)+
      " of "+results.length+(failed.length?". Check "+failed.map(f=>f.name).join(", "):"."),!!failed.length);
  }catch(error){
    message("account-status",error.status?error.message:"Result unknown. Check the device login before retrying.",true);
  }finally{
    changing=false;
    for(const input of $("account-form").elements)input.disabled=false;
    $("account-auth").value="";
    $("account-confirm").checked=false;
  }
};

function cameraFields(){
  const kind=$("cam-kind").value,nvr=kind==="hd_vendor",usb=kind==="usb";
  const relay=kind==="rtmp"||kind==="srt";
  const visible={host:!usb,username:!usb&&!relay,password:!usb&&!relay,
    channel:nvr||usb,stream:nvr,control_port:nvr,stream_port:nvr,
    http_port:kind==="onvif",onvif_https:kind==="onvif",transport:kind==="rtsp"||kind==="onvif",
    url:relay||["rtsp","mjpeg","snapshot"].includes(kind)};
  for(const [field,show] of Object.entries(visible)){
    const input=$("cam-"+field);
    input.disabled=!show;
    input.closest("label").style.display=show?"":"none";
  }
  $("identify-device").hidden=kind!=="onvif";
  $("login-help").hidden=usb||relay;
  $("discover-count").disabled=!nvr;
  $("discover-count").closest("label").style.display=nvr?"":"none";
  $("camera-discover").style.display=nvr?"":"none";
  $("cam-url").required=(relay||kind==="mjpeg")&&editingCamera?.kind!==kind;
  $("cam-url").placeholder=({rtmp:"rtmps://{host}:443/live/name",srt:"srt://{host}:9000",
    mjpeg:"http://{host}/video.mjpg",snapshot:"http://{host}/snapshot.jpg"})[kind]||
    "rtsp://{user}:{password}@{host}:554/stream";
  $("cam-hint").textContent=({
    usb:"Channel 1 is the first local video device. Close apps using it before testing.",
    onvif:"Enable ONVIF Media on the camera. If it returns a different host, use RTSP directly.",
    rtsp:"Use the camera’s stream path. Try TCP first, then UDP if needed.",
    rtmp:"Enter a playback URL on your gateway. Do not enter a publishing key.",
    srt:"Connect to a trusted local SRT listener. No passwords or query options.",
  })[kind]||"Test video before saving.";
}
$("cam-onvif_https").onchange=()=>{$("cam-http_port").value=$("cam-onvif_https").checked?443:80;};
$("cam-kind").onchange=()=>{suggestedStream="";$("cam-url").value="";$("discovery-list").replaceChildren();cameraFields();};
function editCamera(camera=null,recorder=null){
  relocating=false;
  suggestedStream="";
  editingCamera=camera;$("camera-form").reset();$("camera-dialog-title").textContent=camera?"Camera settings":"Add camera";
  const defaults={id:`camera_${Date.now().toString(36)}`,name:"New camera",host:"",kind:"hd_vendor",channel:0,stream:"sub",control_port:6001,stream_port:6002,target_fps:8,url:"",http_port:80,transport:"tcp",...camera};
  for(const key of ["id","name","host","kind","stream","control_port","stream_port","target_fps","url","http_port","transport"]){$("cam-"+key).value=defaults[key]??"";}
  $("cam-channel").value=defaults.channel+1;$("cam-id").readOnly=Boolean(camera);
  $("cam-password").required=$("cam-username").required=!!camera?.login_required;
  $("cam-password").placeholder=camera?.has_credentials?"Leave empty to keep it":"Device password";
  $("cam-onvif_https").checked=!!camera?.onvif_https;
  $("login-help").open=false;
  recovery();
  $("find-help").hidden=true;
  $("found-devices").replaceChildren();message("find-status","");message("device-identity","");
  $("discovery-list").replaceChildren();cameraFields();stepCamera(camera?1:0);
  $("camera-dialog").showModal();
  if(recorder){
    selectSource("hd_vendor",recorder);
    $("cam-name").value="New camera";
    $("cam-control_port").value=recorder.control_port;
    $("cam-stream_port").value=recorder.stream_port;
    $("cam-stream").value=recorder.stream;
    message("form-message","Confirm this recorder, then choose Find NVR channels.");
    return;
  }
  if(!camera)return findSources();
}
function cameraSpec(){
  const data={};
  for(const key of ["id","name","host","kind","stream","transport","url","username","password"]){
    const input=$("cam-"+key);
    if(!input.disabled&&input.value)data[key]=key==="password"?input.value:input.value.trim();
  }
  for(const key of ["control_port","stream_port","target_fps","http_port","channel"]){
    const input=$("cam-"+key);
    if(!input.disabled)data[key]=Number(input.value)-(key==="channel"?1:0);
  }
  if(data.kind==="onvif")data.onvif_https=$("cam-onvif_https").checked;
  if(data.kind==="rtsp"&&suggestedStream&&/^rtsps?:\/\/\{host\}[:/]/.test(data.url||"")&&data.username){
    data.url=data.url.replace("://","://{user}:{password}@");
  }
  return data;
}
$("camera-form").onsubmit=async event=>{
  event.preventDefault();
  if((!editingCamera||relocating)&&cameraStep!==2){$("camera-test").click();return;}
  const button=$("camera-save"),phone=$("save-phone");
  if(button.disabled)return;
  const pair=event.submitter===phone&&!phone.hidden&&localCableOwner;
  button.disabled=phone.disabled=true;
  try{const data=cameraSpec();await dashboardRequest(editingCamera?`/api/cameras/${encodeURIComponent(editingCamera.id)}`:"/api/cameras",editingCamera?"PATCH":"POST",data);
    $("cam-password").value="";$("camera-dialog").close();await refreshCameras();message("camera-message","Settings saved. To check notifications, open Phone and select Test beside your device.");showTab("cameras");
    if(pair){
      $("pair-live").checked=$("wizard-live").checked;
      showTab("phone");
      if($("pair-stage").hidden)$("pair-start").click();
    }
  }catch(error){message("form-message",error.message,true);}finally{button.disabled=phone.disabled=false;}
};
$("camera-test").onclick=async event=>{
  if(!$("camera-form").reportValidity())return;
  const revision=++cameraRevision,data=cameraSpec();
  $("stop-discovery").hidden=true;
  event.target.disabled=true;
  message("form-message","Checking the connection and video decoding…");
  try{
    const result=await dashboardRequest("/api/cameras/test?preview=true","POST",data);
    if(revision!==cameraRevision)return;
    if(!result.ok){message("form-message",result.detail,true);return;}
    if(result.preview){
      $("camera-preview").src="data:image/jpeg;base64,"+result.preview;
      $("camera-preview").hidden=false;
    }
    const ai=result.ai==="checked"?"AI processed this frame · Objects: "+result.objects:
      result.ai==="failed"?"AI check failed. Check System before relying on alerts.":"AI check unavailable.";
    $("camera-review").textContent=[data.name,data.kind.toUpperCase()+" · "+(data.host||"Local device "+(data.channel+1)),
      "Video received · "+result.width+" × "+result.height+" · "+result.codec,
      ai,
      "Save this connection to start monitoring."].join("\n");
    $("cam-password").type="password";$("show-login").checked=false;
    stepCamera(2);
  }catch(error){if(revision===cameraRevision)message("form-message",error.message,true);}
  finally{event.target.disabled=false;}
};
$("stop-discovery").onclick=()=>{
  cameraRevision++;
  $("stop-discovery").hidden=true;
  message("form-message","Search stopped. The current channel check may take a moment to finish.");
};
$("camera-discover").onclick=async event=>{
  if(!$("camera-form").reportValidity())return;
  const revision=++cameraRevision,spec=cameraSpec(),total=Number($("discover-count").value);
  const list=$("discovery-list");
  list.replaceChildren();
  let count=0;
  event.target.disabled=true;
  $("stop-discovery").hidden=false;
  try{
    for(let slot=0;slot<total;slot++){
      message("form-message","Checking channel "+(slot+1)+" of "+total+" · Video found: "+count);
      const probe=stream=>dashboardRequest("/api/cameras/discover","POST",{
        host:spec.host,control_port:spec.control_port,stream_port:spec.stream_port,
        username:spec.username,password:spec.password,stream,first_channel:slot,max_channels:1
      });
      let stream=spec.stream;
      let result=await probe(stream);
      if(revision!==cameraRevision)return;
      let channel=result.channels.find(c=>c.channel===slot);
      if(channel&&!channel.ok&&!channel.auth_failed&&stream==="main"){
        stream="sub";
        message("form-message","Checking lighter stream on channel "+(slot+1)+" of "+total);
        result=await probe(stream);
        if(revision!==cameraRevision)return;
        channel=result.channels.find(c=>c.channel===slot);
      }
      if(!channel)throw new Error("Recorder did not report the requested channel.");
      if(channel.auth_failed){message("form-message",channel.detail,true);return;}
      if(!channel.ok)continue;
      count++;
      const button=document.createElement("button");
      button.type="button";
      button.textContent="Channel "+(slot+1)+" ("+channel.width+"×"+channel.height+")"+
        (channel.already_configured?" — already added":" — select");
      button.disabled=channel.already_configured;
      button.onclick=()=>{
        $("cam-stream").value=stream;
        $("cam-channel").value=slot+1;
        $("cam-name").value="Camera "+(slot+1);
        $("cam-channel").dispatchEvent(new Event("input",{bubbles:true}));
        message("form-message",'Channel selected. Press "Test video".');
      };
      list.append(button);
    }
    message("form-message",count?"Cameras found: "+count+". Choose a channel to add.":
      "No video on this stream. Check the recorder, channel count and viewing account.",!count);
  }catch(error){if(revision===cameraRevision)message("form-message",error.message,true);}
  finally{event.target.disabled=false;$("stop-discovery").hidden=true;}
};
document.querySelectorAll('[data-add-camera]').forEach(button=>button.onclick=()=>editCamera());
document.querySelectorAll('[data-close-dialog]').forEach(button=>button.onclick=()=>$(button.dataset.closeDialog).close());
document.querySelector('[data-tab="cameras"]').addEventListener("click",refreshCameras);

let zoneCamera=null,zoneIndex=-1,zonePoints=[];
function editZones(camera){
  zoneCamera=camera;$("zone-title").textContent=`Zones: ${camera.name}`;$("zone-select").replaceChildren();
  for(const [index,zone] of camera.zones.entries()){const option=new Option(zone.name,index);$("zone-select").add(option);}
  $("zone-select").add(new Option("New zone",-1));$("zone-select").value=-1;selectZone();
  $("zone-image").src=`/api/snapshot/${encodeURIComponent(camera.id)}`;message("zone-message","");$("zone-dialog").showModal();
}
// "exclude" and "ignore" behave the same everywhere in the pipeline, so they are one choice here.
const ZONE_NAMES={ignore:"Exclusion",include:"Watch"};
const ZONE_HELP={
  ignore:"Motion and objects inside the outline are ignored: a tree in the wind, a road, a neighbour's yard.",
  include:"If there is at least one watch zone, the camera watches only inside such zones — everything outside them is ignored. Here you choose whom to report and the sensitivity."};
function updateZoneKind(){
  const kind=$("zone-kind").value;
  $("zone-watch").classList.toggle("hidden",kind!=="include");
  $("zone-kind-help").textContent=ZONE_HELP[kind];
  // A new zone still wearing the other kind's default name takes this kind's.
  if(zoneIndex<0&&Object.values(ZONE_NAMES).includes($("zone-name").value))$("zone-name").value=ZONE_NAMES[kind];
}
function selectZone(){
  zoneIndex=Number($("zone-select").value);
  const zone=zoneIndex<0?null:zoneCamera.zones[zoneIndex];
  zonePoints=zone?zone.polygon.map(p=>[...p]):[];
  $("zone-name").value=zone?zone.name:ZONE_NAMES.ignore;
  $("zone-kind").value=zone&&zone.kind==="include"?"include":"ignore";
  $("zone-person").checked=zone?zone.person_alerts!==false:true;
  $("zone-vehicle").checked=zone?zone.vehicle_alerts!==false:true;
  $("zone-animal").checked=zone?zone.animal_alerts!==false:true;
  $("zone-sensitivity").value=zone&&zone.sensitivity?zone.sensitivity:"medium";
  $("zone-role").value=zone&&zone.role?zone.role:"";
  $("camera-role").value=zoneCamera.role||"perimeter";
  updateZoneKind();drawZone();
}
$("zone-kind").onchange=updateZoneKind;
function drawZone(){const canvas=$("zone-canvas"),ctx=canvas.getContext("2d");ctx.clearRect(0,0,canvas.width,canvas.height);
  if(zonePoints.length){ctx.beginPath();zonePoints.forEach(([x,y],index)=>index?ctx.lineTo(x*canvas.width,y*canvas.height):ctx.moveTo(x*canvas.width,y*canvas.height));if(zonePoints.length>2)ctx.closePath();ctx.fillStyle="#ff704044";ctx.strokeStyle="#ffaf70";ctx.lineWidth=3;ctx.fill();ctx.stroke();
    zonePoints.forEach(([x,y])=>{ctx.beginPath();ctx.arc(x*canvas.width,y*canvas.height,5,0,7);ctx.fillStyle="#fff";ctx.fill();});}
  $("zone-points").textContent=zonePoints.map(([x,y],i)=>`${i+1}: ${Math.round(x*100)}%, ${Math.round(y*100)}%`).join(" · ")||"Mark at least three zone vertices on the image.";
}
$("zone-select").onchange=selectZone;
$("zone-canvas").onpointerdown=event=>{if(zonePoints.length>=32)return;const rect=event.target.getBoundingClientRect();zonePoints.push([Math.min(1,Math.max(0,(event.clientX-rect.left)/rect.width)),Math.min(1,Math.max(0,(event.clientY-rect.top)/rect.height))]);drawZone();};
$("zone-add-point").onclick=()=>{const x=Number($("zone-x").value)/100,y=Number($("zone-y").value)/100;if(x>=0&&x<=1&&y>=0&&y<=1){zonePoints.push([x,y]);drawZone();}};
$("zone-undo").onclick=()=>{zonePoints.pop();drawZone();};$("zone-clear").onclick=()=>{zonePoints=[];drawZone();};
async function saveZone(remove=false){
  const button=$("zone-save");button.disabled=true;
  try{const zones=zoneCamera.zones.map(z=>({...z}));if(remove){if(zoneIndex<0)throw new Error("Choose a saved zone.");zones.splice(zoneIndex,1);}else{
    if(zonePoints.length<3)throw new Error("At least three vertices are needed.");
    const before=zoneIndex>=0?zones[zoneIndex]:{};
    const watch=$("zone-kind").value==="include";
    const zone={...before,name:$("zone-name").value.trim()||ZONE_NAMES[watch?"include":"ignore"],polygon:zonePoints,
      // An old "exclude" zone left as "not watched" keeps its own word for it.
      kind:watch?"include":(before.kind==="exclude"?"exclude":"ignore"),
      person_alerts:$("zone-person").checked,vehicle_alerts:$("zone-vehicle").checked,
      animal_alerts:$("zone-animal").checked,sensitivity:$("zone-sensitivity").value,
      role:$("zone-role").value||null};
    if(zoneIndex>=0)zones[zoneIndex]=zone;else zones.push(zone);
  }await dashboardRequest(`/api/cameras/${encodeURIComponent(zoneCamera.id)}`,"PATCH",{zones,role:$("camera-role").value});$("zone-dialog").close();await refreshCameras();message("camera-message","Zones saved and applied.");
  }catch(error){message("zone-message",error.message,true);}finally{button.disabled=false;}
}
$("zone-save").onclick=()=>saveZone();$("zone-delete").onclick=()=>saveZone(true);
// -- alert settings: the owner's, in plain words; credentials stay in config\.env ----------
const AL_CHANNELS=[["windows","Windows — pop-ups on this computer"],["telegram","Telegram"],["email","Email"],["webhook","Webhook"]];
const AL_SEVERITY=[["info","everything"],["warning","warnings and above"],["high","important and critical"],["critical","critical only"]];
const AL_TYPES={person_detected:"Person",vehicle_detected:"Vehicle",animal_detected:"Animal",
  loitering:"Loitering",running:"Running",vehicle_stopped:"Vehicle stopped",person_down:"Person down",crouching:"Crouching by a car",
  object_detected:"Object",object_appeared:"Object appeared",object_removed:"Object removed",
  motion_started:"Motion",motion_ended:"Motion ended",scene_changed:"Scene changed",
  camera_moved:"Camera moved",camera_obstructed:"Camera obstructed",stream_frozen:"Video frozen",
  black_frame:"Black frame",camera_offline:"Camera offline",camera_online:"Camera back online",
  decoder_failure:"Decoder failure",reconnecting:"Reconnecting",system_recovered:"System recovered",
  storage_low:"Low disk space",daily_report:"Morning report",system_notice:"System notice"};
function showAlerts(data){
  const a=data.alerts;
  $("al-enabled").checked=a.enabled;
  $("al-conf").value=a.min_confidence;$("al-conf-value").textContent=Math.round(a.min_confidence*100)+"%";
  $("al-cooldown").value=a.cooldown_s;
  $("al-threat").value=a.min_threat||"medium";
  $("al-quiet").checked=a.quiet_hours.enabled;$("al-quiet-start").value=a.quiet_hours.start;$("al-quiet-end").value=a.quiet_hours.end;
  $("al-channels").replaceChildren();
  for(const [key,label] of AL_CHANNELS){
    const row=document.createElement("div");row.className="al-channel";
    row.innerHTML=`<label class="name"><input type="checkbox" data-channel="${key}"/> ${escapeHTML(label)}</label>
      <select data-severity="${key}">${AL_SEVERITY.map(([v,t])=>`<option value="${v}">${escapeHTML(t)}</option>`).join("")}</select>
      <span class="state"></span>`;
    row.querySelector("input").checked=a[key].enabled;
    row.querySelector("select").value=a[key].min_severity;
    // "On but never sends" usually means the credentials were never put in config\.env.
    row.querySelector(".state").textContent=data.ready[key]?"":"no settings in config\\.env — will not send";
    $("al-channels").append(row);
  }
  $("al-types").replaceChildren();
  for(const type of data.event_types){
    const label=document.createElement("label");
    label.innerHTML=`<input type="checkbox" value="${escapeHTML(type)}"/> ${escapeHTML(AL_TYPES[type]||type)}`;
    label.querySelector("input").checked=a.enabled_event_types.includes(type);
    $("al-types").append(label);
  }
}
async function loadAlerts(){
  message("alerts-message","");
  try{showAlerts(await dashboardRequest("/api/alerts"));}
  catch(error){message("alerts-message",error.status===403?"Notification settings are available to the owner only.":error.message,true);}
}
$("al-conf").oninput=()=>{$("al-conf-value").textContent=Math.round(Number($("al-conf").value)*100)+"%";};
$("alerts-form").onsubmit=async event=>{
  event.preventDefault();const button=$("al-save");button.disabled=true;
  const patch={enabled:$("al-enabled").checked,min_confidence:Number($("al-conf").value),
    cooldown_s:Number($("al-cooldown").value),min_threat:$("al-threat").value,
    quiet_hours:{enabled:$("al-quiet").checked,start:$("al-quiet-start").value,end:$("al-quiet-end").value},
    enabled_event_types:[...$("al-types").querySelectorAll("input:checked")].map(i=>i.value)};
  for(const [key] of AL_CHANNELS)patch[key]={enabled:$("al-channels").querySelector(`[data-channel="${key}"]`).checked,
    min_severity:$("al-channels").querySelector(`[data-severity="${key}"]`).value};
  try{showAlerts(await dashboardRequest("/api/alerts","PATCH",patch));message("alerts-message","Saved and applied — no restart needed.");}
  catch(error){message("alerts-message",error.message,true);}
  finally{button.disabled=false;}
};
document.querySelector('[data-tab="alerts"]').addEventListener("click",loadAlerts);

// ---- Security: the mode in the top bar, the night hours and the household's cars ----
const MODE_WORDS={home:"home",away:"away",night:"night",off:"off"};
let securityPlates=[];
function showMode(s){
  if(s.load_warning)message("security-message",String(s.load_warning),true);
  $("mode-select").value=s.mode;
  $("mode-auto").textContent=s.automatic?`→ ${MODE_WORDS[s.effective]} (schedule)`:"";
  $("mode-chip").classList.toggle("armed",s.effective==="away"||s.effective==="night");
  $("mode-chip").classList.remove("hidden");
}
async function refreshMode(){
  try{showMode(await dashboardRequest("/api/security"));}
  catch(_){$("mode-chip").classList.add("hidden");}  // not the owner: the mode is theirs alone
}
$("mode-select").onchange=async()=>{
  const select=$("mode-select");select.disabled=true;
  try{showMode(await dashboardRequest("/api/security/mode","POST",{mode:select.value}));}
  catch(error){alert(error.message);refreshMode();}
  finally{select.disabled=false;}
};
authReady.then(()=>{refreshMode();setInterval(refreshMode,60000);}).catch(()=>{});

function showPlates(){
  const box=$("sec-plates");box.replaceChildren();
  if(!securityPlates.length){box.textContent="None yet.";return;}
  securityPlates.forEach((plate,index)=>{
    const row=document.createElement("div");row.className="al-channel";
    const text=document.createElement("span");text.textContent=plate.name?`${plate.plate} — ${plate.name}`:plate.plate;
    const remove=document.createElement("button");remove.type="button";remove.textContent="Remove";
    remove.onclick=()=>{securityPlates.splice(index,1);showPlates();};
    row.append(text,remove);box.append(row);
  });
}
function showSecurity(s){
  $("sec-schedule").checked=s.schedule;$("sec-night-start").value=s.night_start;$("sec-night-end").value=s.night_end;
  $("sec-loiter").value=s.loiter_s;$("sec-stopped").value=s.stopped_s;
  $("sec-briefing").checked=s.briefing;$("sec-briefing-at").value=s.briefing_at;
  securityPlates=(s.known_plates||[]).map(p=>({...p}));showPlates();showMode(s);
}

// The morning report (ai/briefing.py): the latest on the Live tab, a fresh one on request.
function showReport(report,fresh){
  const meta=report&&report.metadata;
  if(!meta){$("report-panel").classList.add("hidden");return;}
  $("report-title").textContent=meta.title;
  const when=new Date(report.started_wall_ms);
  $("report-when").textContent=(fresh?"now · ":"")+when.toLocaleString([],{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
  $("report-lines").replaceChildren(...(meta.lines||[]).map(line=>{const d=document.createElement("div");d.textContent=line;return d;}));
  $("report-panel").classList.remove("hidden");
}
async function loadReport(){
  try{showReport((await dashboardRequest("/api/security/briefing")).report,false);}
  catch(_){$("report-panel").classList.add("hidden");}  // the owner's alone
}
$("report-now").onclick=async event=>{
  const button=event.currentTarget;button.disabled=true;
  try{showReport((await dashboardRequest("/api/security/briefing","POST")).report,true);}
  catch(error){alert(error.message);}
  finally{button.disabled=false;}
};
authReady.then(async()=>{
  await loadReport();
  // Nothing sent yet (a new install, before seven): offer one at once instead of an empty space.
  if($("report-panel").classList.contains("hidden")){
    try{await dashboardRequest("/api/security");$("report-title").textContent="No report yet";
      $("report-lines").replaceChildren();$("report-when").textContent="";$("report-panel").classList.remove("hidden");}catch(_){}
  }
}).catch(()=>{});
async function loadSecurity(){
  message("security-message","");
  try{showSecurity(await dashboardRequest("/api/security"));}
  catch(error){message("security-message",error.status===403?"Security settings are available to the owner only.":error.message,true);}
}
$("sec-plate-add").onclick=()=>{
  const plate=$("sec-plate").value.toUpperCase().replace(/[^0-9A-ZА-Я]/g,"");
  if(plate.length<2){message("security-message","The plate is too short.",true);return;}
  securityPlates.push({plate,name:$("sec-plate-name").value.trim()});
  $("sec-plate").value="";$("sec-plate-name").value="";showPlates();
};
$("security-form").onsubmit=async event=>{
  event.preventDefault();const button=$("sec-save");button.disabled=true;
  const patch={schedule:$("sec-schedule").checked,night_start:$("sec-night-start").value,
    night_end:$("sec-night-end").value,loiter_s:Number($("sec-loiter").value),
    stopped_s:Number($("sec-stopped").value),known_plates:securityPlates,
    briefing:$("sec-briefing").checked,briefing_at:$("sec-briefing-at").value};
  try{showSecurity(await dashboardRequest("/api/security","PATCH",patch));message("security-message","Saved and applied — no restart needed.");}
  catch(error){message("security-message",error.message,true);}
  finally{button.disabled=false;}
};
document.querySelector('[data-tab="alerts"]').addEventListener("click",loadSecurity);

// ---- Named access links: permanent until administrator revocation ----
let phoneSettings=null;
let lastLink=null;
const connectionNames={internet:"Internet cameras",lan:"Local network",control:"Cloudflare control"};
async function refreshNetwork(){
  try{
    phoneSettings=await dashboardRequest("/api/network");
    const remote=phoneSettings.remote||{};
    const tunnel=phoneSettings.tunnel||{};
    $("remote-status").textContent=[remote.ready?"Direct HTTPS: cameras available.":"Direct HTTPS is not ready.",tunnel.ready?"Cloudflare: events and control available; video stays local.":"Cloudflare is not ready."].join(" ");
    $("lan-enable").disabled=!phoneSettings.local||phoneSettings.enabled;
    $("lan-disable").disabled=!phoneSettings.local||!phoneSettings.enabled;
    $("lan-details").textContent=phoneSettings.enabled?"Enabled: devices on the local network can connect.":"Disabled.";
    const select=$("access-link-connection");
    const previous=select.value;
    select.replaceChildren();
    for(const [value,text,ready] of [["internet","Internet — cameras",remote.ready],["lan","Local network — cameras",phoneSettings.enabled&&phoneSettings.addresses?.length],["control","Cloudflare — events and control",tunnel.ready]]){
      const option=document.createElement("option");option.value=value;option.textContent=text;option.disabled=!ready;select.append(option);
    }
    const available=Array.from(select.options).filter(option=>!option.disabled);
    select.value=available.some(option=>option.value===previous)?previous:(available[0]?.value||"");
    $("access-link-address").replaceChildren();
    for(const address of phoneSettings.addresses||[]){const option=document.createElement("option");option.value=address.address;option.textContent=`${address.address} — ${address.interface}`;$("access-link-address").append(option);}
    $("access-link-new").disabled=!phoneSettings.local||!phoneSettings.owner||!available.length;
    $("access-link-owner").disabled=!phoneSettings.local||!phoneSettings.owner;
    updateLinkConnection();
  }catch(error){message("lan-message",error.message,true);}
}
function updateLinkConnection(){
  const connection=$("access-link-connection").value;
  $("access-link-address-row").classList.toggle("hidden",connection!=="lan");
  $("access-link-help").textContent=connection==="control"?"A stable Cloudflare address for events and control. This connection does not carry camera video.":connection==="lan"?"This link works on your local network. Keep the computer's local address unchanged.":"Encrypted camera access over the Internet. Some home routers cannot open their public address from inside the home network.";
}
$("access-link-connection").onchange=updateLinkConnection;
async function setNetwork(enabled){
  $("lan-enable").disabled=true;$("lan-disable").disabled=true;message("lan-message","Confirm the Windows prompt to change the firewall rule. The cameras keep running.");
  try{await dashboardRequest("/api/network","POST",{enabled});message("lan-message","Setting saved. Reconnecting the interface…");
    await new Promise(resolve=>setTimeout(resolve,4000));await refreshNetwork();message("lan-message","Setting applied.");
  }catch(error){message("lan-message",error.message,true);await refreshNetwork();}
}
$("lan-enable").onclick=()=>setNetwork(true);$("lan-disable").onclick=()=>setNetwork(false);
function whenText(value){
  if(!value)return "never";
  const d=new Date(value*1000);
  return d.toLocaleDateString()+" "+d.toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"});
}
async function refreshDevices(){
  const box=$("device-list");
  if(!box)return;
  try{
    const res=await dashboardRequest("/api/network/tokens");
    box.replaceChildren();
    if(!res.devices.length){const empty=document.createElement("p");empty.className="muted";empty.textContent="No access links issued yet.";box.append(empty);return;}
    for(const device of res.devices){
      const row=document.createElement("div");row.className="panel device-row";
      const info=document.createElement("div");
      const name=document.createElement("strong");name.textContent=device.name+(device.owner?" — administrator":" — view only");
      const dates=document.createElement("p");dates.className="muted";dates.textContent=`${connectionNames[device.connection]||"Existing connection"} · issued ${whenText(device.created)} · last seen ${whenText(device.last_seen)} · ${device.expires?"expires "+whenText(device.expires):"no expiry"}`;
      info.append(name,dates);
      const revoke=document.createElement("button");revoke.className="danger";revoke.textContent="Revoke";
      revoke.onclick=async()=>{
        if(!confirm(`Revoke "${device.name}"? Their link and active sessions will stop working.`))return;
        revoke.disabled=true;
        try{
          await dashboardRequest(`/api/network/tokens/${encodeURIComponent(device.id)}`,"DELETE");
          if(lastLink?.id===device.id){lastLink=null;$("access-link-url").value="";$("access-link-result").classList.add("hidden");}
          message("lan-message",`"${device.name}" revoked. Other links keep working.`);
          await refreshDevices();
        }catch(error){message("lan-message",error.message,true);revoke.disabled=false;}
      };
      row.append(info,revoke);box.append(row);
    }
  }catch(error){box.replaceChildren();message("lan-message",error.message,true);}
}
$("access-link-form").onsubmit=async event=>{
  event.preventDefault();const button=$("access-link-new");button.disabled=true;message("lan-message","");
  try{
    const connection=$("access-link-connection").value;
    lastLink=await dashboardRequest("/api/network/links","POST",{name:$("access-link-name").value.trim(),connection,address:connection==="lan"?$("access-link-address").value:"",owner:$("access-link-owner").checked});
    $("access-link-label").textContent=`${lastLink.name} — ${connectionNames[lastLink.connection]}`;
    $("access-link-url").value=lastLink.url;$("access-link-result").classList.remove("hidden");
    message("lan-message",lastLink.access==="admin"?"Administrator link created for your own device. This grants full administrator rights.":"Personal view-only link created. It stays valid until you revoke it.");
    await refreshDevices();
  }catch(error){message("lan-message",error.message,true);}
  finally{button.disabled=!phoneSettings?.local||!phoneSettings?.owner;}
};
$("access-link-copy").onclick=async()=>{
  if(!lastLink)return;
  try{
    if(window.gorgonaDesktop?.copyAccessLink){if(!await window.gorgonaDesktop.copyAccessLink(lastLink.url))throw new Error("Copy rejected");}
    else await navigator.clipboard.writeText(lastLink.url);
    message("lan-message","Link copied.");
  }catch(_){$("access-link-url").focus();$("access-link-url").select();message("lan-message","Select and copy the link with Ctrl+C or your device's Copy command.");}
};
document.querySelector('[data-tab="phone"]').addEventListener("click",()=>{refreshNetwork();refreshDevices();});

// ---- Web Push notifications ----
function urlBase64ToUint8Array(base64String){
  const padding="=".repeat((4-base64String.length%4)%4);
  const base64=(base64String+"=".repeat((4-base64String.length%4)%4)).replace(/-/g,"+").replace(/_/g,"/");
  const raw=atob(base64);
  const out=new Uint8Array(raw.length);
  for(let i=0;i<raw.length;i++)out[i]=raw.charCodeAt(i);
  return out;
}

function pushKeyMatches(sub,key){
  const saved=sub?.options?.applicationServerKey;
  if(!saved)return false;
  const bytes=new Uint8Array(saved);
  return key.length===bytes.length && bytes.every((value,index)=>key[index]===value);
}
async function currentPushKey(){
  const vapidResp=await dashboardRequest("/api/push/vapid-key");
  return urlBase64ToUint8Array(vapidResp.publicKey);
}
async function initPush(){
  const statusEl=$("push-status");
  const enableBtn=$("push-enable");
  const disableBtn=$("push-disable");

  // On an iPhone, notifications exist only for a web app added to the Home Screen: Safari tabs
  // have no PushManager at all. Saying "not supported" there is wrong and unhelpful.
  const appleMobile=/iPad|iPhone|iPod/.test(navigator.userAgent)
    ||(navigator.platform==="MacIntel"&&navigator.maxTouchPoints>1);
  const installed=window.navigator.standalone===true
    ||window.matchMedia("(display-mode: standalone)").matches;
  if(!("serviceWorker" in navigator)||!("PushManager" in window)){
    if(appleMobile&&!installed){
      statusEl.replaceChildren();
      for(const line of [
        "On iPhone and iPad notifications arrive only from the app on the Home Screen.",
        "1. Tap Share — the square with an up arrow at the bottom of Safari.",
        "2. Choose \"Add to Home Screen\" and confirm.",
        "3. Open GORGONA from the new icon on the Home Screen.",
        "4. Go back to the Phone tab and tap \"Enable notifications\".",
      ]){
        const p=document.createElement("p");
        p.className="field-help";
        p.textContent=line;
        statusEl.append(p);
      }
    }else{
      statusEl.textContent="This browser does not support push notifications.";
    }
    return;
  }
  if(location.protocol!=="https:"&&location.hostname!=="localhost"&&location.hostname!=="127.0.0.1"){
    statusEl.textContent="Push notifications need HTTPS. Use direct Internet access.";
    return;
  }

  let key,reg,sub;
  try{
    // Older builds registered the worker under /static/; replace those so one worker,
    // scoped to the whole dashboard, handles the notifications.
    for(const old of await navigator.serviceWorker.getRegistrations()){
      if(old.scope.includes("/static/"))await old.unregister();
    }
    await navigator.serviceWorker.register("/sw.js",{scope:"/"});
    reg=await navigator.serviceWorker.ready;
    key=await currentPushKey();
    sub=await reg.pushManager.getSubscription();
    if(sub&&!pushKeyMatches(sub,key)){
      statusEl.textContent="The gateway key changed. Enable notifications again on this phone.";
      enableBtn.disabled=false;
      disableBtn.disabled=false;
    }else if(sub){
      try{
        await dashboardRequest("/api/push/subscribe","POST",sub.toJSON());
        statusEl.textContent="Notifications enabled.";
      }catch(_){
        statusEl.textContent="Registration failed. Retry to enable notifications.";
        enableBtn.disabled=false;
      }
      disableBtn.disabled=false;
    }else{
      statusEl.textContent="Notifications are not active. Press the button to enable them.";
      enableBtn.disabled=false;
    }
  }catch(e){
    statusEl.textContent="Service Worker registration failed: "+e.message;
    return;
  }

  enableBtn.onclick=async()=>{
    enableBtn.disabled=true;
    try{
      if(sub&&!pushKeyMatches(sub,key)){
        if(!await sub.unsubscribe())throw new Error("Unable to remove old subscription.");
        const oldEndpoint=sub.endpoint;
        sub=null;
        await dashboardRequest("/api/push/unsubscribe","POST",{endpoint:oldEndpoint});
      }
      sub=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:key});
      await dashboardRequest("/api/push/subscribe","POST",sub.toJSON());
      statusEl.textContent="Notifications enabled.";
      message("push-message","Phone registered. Check delivery with a test alert.");
      disableBtn.disabled=false;
    }catch(e){
      if(e.name==="NotAllowedError"){
        statusEl.textContent="Notification permission was denied in the browser settings.";
      }else{
        message("push-message","Subscription failed: "+e.message,true);
      }
      enableBtn.disabled=false;
    }
  };

  disableBtn.onclick=async()=>{
    disableBtn.disabled=true;
    try{
      const reg=await navigator.serviceWorker.ready;
      const sub=await reg.pushManager.getSubscription();
      if(sub){
        await dashboardRequest("/api/push/unsubscribe","POST",{endpoint:sub.endpoint});
        await sub.unsubscribe();
      }
      statusEl.textContent="Notifications disabled.";
      message("push-message","Push notifications disabled.");
      enableBtn.disabled=false;
    }catch(e){
      message("push-message","Unsubscribe failed: "+e.message,true);
      disableBtn.disabled=false;
    }
  };
}

document.querySelector('[data-tab="phone"]').addEventListener("click",()=>initPush(),{once:true});

// A phone with notifications off is told so on the first screen: the switch lives in the Phone
// tab, which is easy never to open - and on 23 September no phone had ever been subscribed.
async function pushNudge(){
  const phone=navigator.maxTouchPoints>0&&window.matchMedia("(pointer:coarse)").matches;
  if(!phone)return;
  const appleMobile=/iPad|iPhone|iPod/.test(navigator.userAgent)
    ||(navigator.platform==="MacIntel"&&navigator.maxTouchPoints>1);
  const installed=window.navigator.standalone===true||window.matchMedia("(display-mode: standalone)").matches;
  let text="";
  if(!("serviceWorker" in navigator)||!("PushManager" in window)){
    if(appleMobile&&!installed)text="To get notifications, add GORGONA to the Home Screen.";
  }else if(location.protocol!=="https:"){
    text="Open the trusted HTTPS address of your gateway to enable notifications.";
  }else{
    try{
      const reg=await navigator.serviceWorker.getRegistration("/");
      const sub=reg?await reg.pushManager.getSubscription():null;
      if(sub&&pushKeyMatches(sub,await currentPushKey())){await dashboardRequest("/api/push/subscribe","POST",sub.toJSON());return;}
    }catch(_){}
    text="🔔 Notifications are off on this phone — you will not hear about events.";
  }
  if(!text)return;
  $("push-nudge-text").textContent=text;
  $("push-nudge-go").onclick=()=>{showTab("phone");$("push-nudge").classList.add("hidden");};
  $("push-nudge").classList.remove("hidden");
}
authReady.then(()=>pushNudge()).catch(()=>{});
