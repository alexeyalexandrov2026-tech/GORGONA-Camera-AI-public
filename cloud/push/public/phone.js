"use strict";
const ui = id => document.getElementById(id);
const statusText = t => { ui("status").textContent = t; };
const decode = text => Uint8Array.from(atob(text.replace(/-/g,"+").replace(/_/g,"/")+"="), c => c.charCodeAt(0));
const apple = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const standalone = navigator.standalone || matchMedia("(display-mode: standalone)").matches;
let reg, pending, current;

async function prepare() {
  if (apple && !standalone) {
    ui("ios").hidden=false;
    statusText("Для Push требуется iOS или iPadOS версии 16.4 и новее.");
    return;
  }
  if (!window.isSecureContext || !("serviceWorker" in navigator) || !("PushManager" in window)) {
    statusText("Откройте ссылку в Safari на iPhone или в Chrome на Android по HTTPS.");
    return;
  }
  await navigator.serviceWorker.register("/sw.js");
  reg=await navigator.serviceWorker.ready;
  current=await reg.pushManager.getSubscription();
  ui("stop").hidden=!current;
  if (current) await liveView.restore().catch(()=>{});
  let used;
  try { used=localStorage.getItem("used"); } catch {}
  const m=/^#((?:[\w-]{43}|[\w-]{87}))\.([\w-]{87})\.(\d{10})$/.exec(location.hash);
  // An installed web app may retain the original URL. The gateway enforces
  // monotonic expiry independently of the phone's clock.
  if (!m || Number(m[3])*1000 < Date.now()-30000 || used===m[3]) {
    if (location.hash) history.replaceState(null,"","/");
    statusText(current ? "Браузер подписан. Проверьте доставку кнопкой Test на компьютере." :
      "На компьютере откройте Phone → Connect phone и отсканируйте QR-код. Можно также вставить ссылку.");
    if (current && !ui("live").hidden) mobileMenu.paired();
    ui("paste").hidden=false;
    return;
  }
  const key=decode(m[1]), vapid=decode(m[2]);
  if (current) {
    const existing=new Uint8Array(current.options.applicationServerKey);
    if (existing.length!==vapid.length || !existing.every((b,i)=>b===vapid[i])) {
      statusText("Этот браузер уже подключён к другому компьютеру. Сначала отключите его или используйте другой браузер.");
      return;
    }
  }
  const live=key.length===65;
  if(live) ui("allow").textContent="Подключить камеры и уведомления";
  ui("allow").hidden=false;
  statusText("После нажатия разрешите уведомления и сверьте код на компьютере.");
  ui("allow").onclick=async()=>{
    ui("allow").disabled=true;
    try {
      if (!current) current=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:vapid});
      ui("stop").hidden=false;
      if (!pending) {
        const video=live ? await liveView.derive(key) : null;
        const code=video?.code ?? String(crypto.getRandomValues(new Uint32Array(1))[0]%1000000).padStart(6,"0");
        const {endpoint,keys}=current.toJSON();
        if (!endpoint || !keys?.auth || !keys.p256dh) throw new Error("Invalid subscription");
        const digest=new Uint8Array(await crypto.subtle.digest("SHA-256",key));
        const room=Array.from(digest,b=>b.toString(16).padStart(2,"0")).join("");
        const aes=await crypto.subtle.importKey("raw",video?.seal ?? key,"AES-GCM",false,["encrypt"]);
        const iv=crypto.getRandomValues(new Uint8Array(12));
        const encode=t=>new TextEncoder().encode(t);
        const data=await crypto.subtle.encrypt({name:"AES-GCM",iv,additionalData:encode("gorgona-push-v1")},
          aes,encode(JSON.stringify({code,endpoint,keys})));
        pending={room,code,grant:video?.grant,body:new Uint8Array([...(video?.phone ?? []),...iv,...new Uint8Array(data)])};
      }
      const res=await fetch("/v1/"+pending.room,{method:"POST",body:pending.body,
        headers:{"Content-Type":"application/octet-stream",...(pending.grant?{"X-Live":pending.grant.registration}:{})},credentials:"omit",redirect:"error",
        signal:AbortSignal.timeout(12000)});
      if (res.status===409) {
        const check=await fetch("/v1/"+pending.room,{cache:"no-store",credentials:"omit",redirect:"error",signal:AbortSignal.timeout(8000)});
        const received=new Uint8Array(await check.arrayBuffer());
        if (received.length!==pending.body.length || !received.every((b,i)=>b===pending.body[i])) {
        statusText("Ссылка уже использована. Не подтверждайте подключение без кода. Нажмите Cancel на компьютере и создайте новый QR-код.");
        return;
        }
      } else if (res.status!==201) throw new Error("Relay unavailable");
      if(pending.grant) await liveView.save(pending.grant,pending.room);
      ui("allow").hidden=true;
      try { localStorage.setItem("used",m[3]); } catch {}
      history.replaceState(null,"","/");
      ui("code").textContent=pending.code;
      statusText("Если на компьютере тот же код, нажмите Confirm. Дождитесь тестового уведомления. Если время вышло, создайте новый QR-код.");
    } catch (error) {
      statusText(error.name==="NotAllowedError" ?
        "Разрешите уведомления в настройках сайта и телефона, затем повторите." :
        "Не удалось отправить заявку. Проверьте интернет и повторите.");
    } finally { ui("allow").disabled=false; }
  };
}
// Opening a second QR in the same tab changes only the fragment. Start a
// clean pairing attempt with the new key, just like opening it in a new tab.
window.addEventListener("hashchange",()=>{
  if (/^#(?:[\w-]{43}|[\w-]{87})\.[\w-]{87}\.\d{10}$/.test(location.hash)) location.reload();
});
ui("load").onclick=()=>{
  try {
    const link=new URL(ui("link").value.trim());
    if (link.origin!==location.origin || !/^#(?:[\w-]{43}|[\w-]{87})\.[\w-]{87}\.\d{10}$/.test(link.hash)) throw new Error();
    ui("link").value="";
    location.replace("/"+link.hash);
    location.reload();
  } catch { statusText("Скопируйте полную ссылку с компьютера."); }
};
ui("stop").onclick=async()=>{
  try {
    if (!current || !confirm("Отключить просмотр и уведомления на телефоне? Для полного отзыва нажмите Remove на ПК.")) return;
    await liveView.forget();
    if (!await current.unsubscribe()) throw new Error();
    location.replace("/");
    location.reload();
  } catch { statusText("Не удалось отключить. Повторите или удалите телефон на компьютере."); }
};
prepare().catch(()=>statusText("Не удалось запустить уведомления. Заново откройте ссылку в обычном браузере."));
