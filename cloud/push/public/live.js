"use strict";
// Per-phone non-exportable AES key. Only a routing digest crosses the WebSocket URL.
const liveView = (() => {
  const el = id => document.getElementById(id);
  const show = text => { if (el("video-state").textContent !== text) el("video-state").textContent=text; };
  const bytes = text => new TextEncoder().encode(text);
  const combine = (...parts) => {
    const result=new Uint8Array(parts.reduce((n,p)=>n+p.length,0));
    let offset=0;
    for (const p of parts) { result.set(p,offset); offset+=p.length; }
    return result;
  };
  async function derive(pc) {
    const alg={name:"ECDH",namedCurve:"P-256"};
    const pair=await crypto.subtle.generateKey(alg,false,["deriveBits"]);
    const phone=new Uint8Array(await crypto.subtle.exportKey("raw",pair.publicKey));
    const peer=await crypto.subtle.importKey("raw",pc,alg,false,[]);
    const secret=await crypto.subtle.deriveBits({name:"ECDH",public:peer},pair.privateKey,256);
    const base=await crypto.subtle.importKey("raw",secret,"HKDF",false,["deriveBits"]);
    const bits=await crypto.subtle.deriveBits({name:"HKDF",hash:"SHA-256",salt:combine(pc,phone),
      info:bytes("gorgona-live-v1")},base,544);
    const raw=bits.slice(32,64);
    const key=await crypto.subtle.importKey("raw",raw,"AES-GCM",false,["encrypt","decrypt"]);
    const hex=b=>Array.from(new Uint8Array(b),v=>v.toString(16).padStart(2,"0")).join("");
    const mac=await crypto.subtle.importKey("raw",raw,{name:"HMAC",hash:"SHA-256"},false,["sign"]);
    const proof=async role=>hex(await crypto.subtle.sign("HMAC",mac,bytes(role)));
    const token=await proof("phone");
    const hash=async value=>hex(await crypto.subtle.digest("SHA-256",bytes(value)));
    const registration=await hash(await proof("pc"))+await hash(token);
    const code=String(new DataView(bits).getUint32(64)%1000000).padStart(6,"0");
    return {grant:{key,token,registration},phone,code,seal:bits.slice(0,32)};
  }
  function store(action) {
    return new Promise((resolve,reject)=>{
      const open=indexedDB.open("gorgona-live",1);
      open.onupgradeneeded=()=>open.result.createObjectStore("access");
      open.onerror=open.onblocked=()=>reject(new Error("Storage unavailable"));
      open.onsuccess=()=>{
        const db=open.result;
        const tx=db.transaction("access","readwrite");
        try {
          const result=action(tx.objectStore("access"));
          tx.oncomplete=()=>{db.close();resolve(result.result);};
          tx.onabort=()=>{db.close();reject(new Error("Could not save access"));};
        } catch (err) { db.close();reject(err); }
      };
    });
  }
  let ws, timer, displayed, playing=false, retries=0, chosen="", query=null;
  const image=el("frame"), select=el("camera");
  function clearFrame() {
    image.hidden=true;
    image.removeAttribute("src");
    if (displayed) URL.revokeObjectURL(displayed);
    displayed=null;
  }
  function disconnect() {
    clearTimeout(timer);
    const socket=ws;
    ws=null;
    socket?.close();
    clearFrame();
    mobileMenu.clearMedia();
  }
  function stop(message="Просмотр остановлен.") {
    playing=false;
    query=null;
    disconnect();
    el("screen").hidden=true;
    el("watch").hidden=false;
    show(message);
  }
  function retry(handshake=false) {
    if(query && handshake && retries<2) {
      clearTimeout(timer);
      const previous=ws;
      ws=null;
      previous?.close();
      retries++;
      timer=setTimeout(()=>connect().catch(()=>retry(true)),500*retries);
      return;
    }
    disconnect();
    if (!playing) return;
    if (query) return stop("Соединение прервано. Откройте раздел ещё раз.");
    if (++retries>5) return stop("Нет доступа. Проверьте подтверждение на ПК, интернет и работу GORGONA.");
    show("Ждём компьютер. Проверьте подтверждение подключения.");
    timer=setTimeout(()=>connect().catch(retry),Math.min(4000,retries*1000));
  }
  async function connect() {
    if (document.hidden || !playing) return stop();
    const grants=await store(s=>s.getAll()).catch(()=>[]);
    if (!playing || ws) return;
    if (!grants.length) return stop("Отсканируйте новый QR-код на компьютере.");
    const grant=grants[retries%grants.length];
    const socket=new WebSocket("wss://"+location.host+"/live/phone/"+grant.room,grant.token);
    ws=socket;
    socket.binaryType="arraybuffer";
    let challenge,iv,requested,authenticated=false;
    function deadline() { clearTimeout(timer); timer=setTimeout(()=>retry(!authenticated),7000); }
    deadline();
    socket.onopen=()=>{ if(ws===socket) socket.send(bytes("?")); };
    socket.onclose=e=>{
      if(ws!==socket) return;
      if (e.code===4003) return stop("Прошло 30 минут. Нажмите «Смотреть камеры», чтобы продолжить.");
      if (e.code===4001) return stop("Просмотр открыт в другой вкладке.");
      retry(!authenticated);
    };
    async function ask(camera) {
      if (ws!==socket) return;
      requested=camera;
      iv=crypto.getRandomValues(new Uint8Array(12));
      const encrypted=await crypto.subtle.encrypt({name:"AES-GCM",iv,
        additionalData:combine(bytes("ask"),challenge)},grant.key,bytes(camera));
      if(ws===socket) {deadline();socket.send(combine(iv,new Uint8Array(encrypted)));}
    }
    async function receive(event) {
      if (ws!==socket) return;
      const data=new Uint8Array(event.data);
      if (!challenge && data.length===16) {challenge=data;return ask("");}
      // A response queued for the previous socket may arrive before our challenge.
      if(!challenge) return retry(true);
      if (!iv || data.length<45 || data.length>262200) throw new Error("Bad packet");
      const plain=new Uint8Array(await crypto.subtle.decrypt({name:"AES-GCM",iv:data.slice(0,12),
        additionalData:combine(bytes("show"),challenge,iv)},grant.key,data.slice(12)));
      if(ws!==socket) return;
      clearTimeout(timer);
      challenge=plain.slice(0,16);
      iv=null;
      const type=String.fromCharCode(plain[16]),content=plain.slice(17);
      retries=0;
      if (type==="L" && !requested) {
        authenticated=true;
        // Promote only after an authenticated answer. A cancelled pairing must
        // not replace the working viewer in this browser.
        await store(s=>{
          const candidate=s.get("candidate");
          candidate.onsuccess=()=>{
            if(candidate.result?.room===grant.room) {
              s.put(grant,"working");
              s.delete("candidate");
            }
          };
          return candidate;
        });
        if(ws!==socket) return;
        const items=JSON.parse(new TextDecoder().decode(content));
        select.replaceChildren(...items.map(([id,name])=>new Option(name||id,id)));
        if (!items.length) return stop("Нет камер. Добавьте камеру в GORGONA на компьютере.");
        if(items.some(([id])=>id===chosen)) select.value=chosen;
        if (!chosen && mobileMenu.remembered()) {
          const saved=mobileMenu.remembered();
          if(items.some(([id])=>id===saved)) select.value=saved;
        }
        chosen=select.value;
        query=mobileMenu.connected(items,query);
        el("code").textContent="";
        if(query) return ask(query);
        el("screen").hidden=false;
        select.disabled=false;
        show("Получаем видео…");
      } else if (query) {
        if(type==="W") return stop("Обновите программу на ПК для доступа к этому разделу.");
        const next=mobileMenu.reply(type,content);
        if(next) return ask(next);
        return;
      } else if (type==="F" && requested) {
        if(requested===chosen) {
          const old=displayed;
          displayed=URL.createObjectURL(new Blob([content],{type:"image/jpeg"}));
          image.src=displayed;
          image.hidden=false;
          if (old) URL.revokeObjectURL(old);
          show("Прямой эфир · Только просмотр");
        }
      } else if (type==="W") {
        clearFrame();show("Нет свежего кадра. Проверяем сигнал…");
        timer=setTimeout(()=>ask(chosen).catch(retry),1200);
        return;
      } else throw new Error("Unexpected response");
      return ask(chosen);
    }
    socket.onmessage=e=>receive(e).catch(()=>{
      if(ws!==socket) return;
      if(!authenticated) return retry(true);
      stop("Не удалось проверить соединение. Повторите привязку.");
    });
  }
  select.onchange=()=>{chosen=select.value;mobileMenu.remember(chosen);clearFrame();show("Переключаем камеру…");};
  function start(request=null) {
    stop("");
    query=request;
    playing=true;retries=0;
    el("watch").hidden=true;
    el("screen").hidden=!!request;
    select.disabled=true;
    show("Защищённое подключение…");
    connect().catch(retry);
  }
  el("watch").onclick=()=>start();
  el("end").onclick=()=>stop();
  const pause=()=>{if(playing) stop();};
  window.addEventListener("pagehide",pause);
  document.addEventListener("visibilitychange",()=>{if(document.hidden) pause();});
  return {
    derive, start, stop,
    async restore() { el("live").hidden=!(await store(s=>s.count())); },
    async save({key,token},room) {
      await store(s=>s.put({key,token,room},"candidate"));
      el("live").hidden=false;
    },
    async forget() { pause();el("live").hidden=true;await store(s=>s.clear()); }
  };
})();
