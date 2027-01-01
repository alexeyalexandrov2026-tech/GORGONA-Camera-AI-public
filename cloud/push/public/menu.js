"use strict";
// Only display the server's read-only projection. Video is kept in memory while the tab is open.
const mobileMenu = (() => {
  const el = id => document.getElementById(id);
  const video = el("player").querySelector("video");
  const nav = document.querySelectorAll("nav button");
  const title = {live:"Прямой эфир", events:"События", clips:"Записи",
    alerts:"Оповещения", settings:"Настройки"};
  const levels = {info:"Информация", warning:"Внимание", high:"Высокая", critical:"Критическая"};
  const kinds = {
    person_detected:"Человек", vehicle_detected:"Транспорт", animal_detected:"Животное",
    loitering:"Длительное присутствие", motion_started:"Движение", person_down:"Падение",
    camera_online:"Сигнал восстановлен", camera_offline:"Потеря сигнала",
    vehicle_stopped:"Остановка транспорта", stream_frozen:"Видео остановилось",
    camera_moved:"Камера смещена", camera_obstructed:"Обзор закрыт", running:"Бег",
    object_appeared:"Новый предмет", object_removed:"Предмет исчез", scene_changed:"Изменение сцены"
  };
  const errors = {
    locked:"История закрыта. На ПК откройте Phone и нажмите Allow history рядом с этим телефоном.",
    large:"Запись больше 64 МБ. Откройте её на компьютере.",
    unavailable:"Нет локальной записи. Проверьте архив на компьютере.",
    invalid:"Данные изменились. Откройте раздел заново."
  };
  let page="live", offset=0, camera="", names=new Map(), transfer=null, url=null;
  const say = text => { el("video-state").textContent=text; };
  function read(key) { try { return localStorage.getItem("mobile-"+key); } catch { return null; } }
  function save(key,value) {
    try { localStorage.setItem("mobile-"+key,value); }
    catch { say("Браузер не сохранил настройку."); }
  }
  function remember(id) { if(el("remember").checked) save("camera",id); }
  function remembered() { return el("remember").checked ? read("camera") : null; }
  function paired() {
    el("pairing").hidden=true;
    document.body.classList.add("connected");
    el("stop").hidden=page!=="settings";
  }
  function connected(items,request) {
    paired();
    names=new Map(items);
    el("counter").textContent="Камер · "+items.length;
    el("filter").replaceChildren(new Option("Все камеры",""),
      ...items.map(([key,name])=>new Option(name||key,key)));
    if(camera&&!names.has(camera)) {
      camera="";
      offset=0;
      if(request?.startsWith("@1/"+page+"/")) request="@1/"+page+"/0";
    }
    el("filter").value=camera;
    remember(el("camera").value);
    return request;
  }
  function clearMedia() {
    transfer=null;
    if(url) {
      video.pause();
      video.removeAttribute("src");
      video.load();
      URL.revokeObjectURL(url);
      url=null;
    }
    el("player").hidden=true;
    el("rows").replaceChildren();
    el("paging").hidden=true;
    el("protection").textContent="";
  }
  function refresh() {
    liveView.start("@1/"+page+"/"+offset+(camera?"/"+camera:""));
    el("filter").disabled=true;
  }
  function open(tab) {
    liveView.stop("");
    page=tab;
    offset=0;
    for (const button of nav) {
      if(button.dataset.page===page) button.setAttribute("aria-current","page");
      else button.removeAttribute("aria-current");
    }
    el("title").textContent=title[page];
    el("viewer").hidden=page!=="live";
    el("journal").hidden=!["events","clips","alerts"].includes(page);
    el("settings").hidden=page!=="settings";
    el("stop").hidden=page!=="settings";
    window.scrollTo(0,0);
    if(page==="live") liveView.start();
    else if(page==="settings") {
      el("notification").textContent=window.Notification?.permission==="granted"
        ?"Уведомления разрешены на этом устройстве.":"Разрешите уведомления в настройках телефона.";
      liveView.start("@1/status");
    } else refresh();
  }
  function part(content) {
    if(!transfer||content.length<=4) throw new Error("Unexpected clip");
    const size=new DataView(content.buffer,content.byteOffset,4).getUint32(0);
    const t=transfer;
    if(!size||size>64*1024*1024||(t.size&&t.size!==size)||t.offset+content.length-4>size)
      throw new Error("Bad clip size");
    t.size=size;
    t.parts.push(content.slice(4));
    t.offset+=content.length-4;
    say("Загрузка записи · "+Math.floor(100*t.offset/size)+"%");
    if(t.offset<size) return "@1/clip/"+t.id+"/"+t.offset;
    url=URL.createObjectURL(new Blob(t.parts,{type:"video/mp4"}));
    transfer=null;
    video.src=url;
    say("Запись готова. Нажмите воспроизведение.");
    return null;
  }
  video.onerror=()=>{if(url) say("Телефон не поддерживает формат этой записи. Откройте её на ПК.");};
  function play(id) {
    video.hidden=false;
    liveView.start("@1/clip/"+id+"/0");
    transfer={id,parts:[],offset:0,size:0};
    el("player").hidden=false;
    window.scrollTo(0,0);
  }
  function row(event) {
    const item=document.createElement(event.has_clip?"button":"article");
    item.className="event";
    const time=new Date(event.started_wall_ms);
    const heading=document.createElement("strong");
    heading.textContent=kinds[event.type]||event.type.replaceAll("_"," ");
    const info=document.createElement("span");
    info.textContent=(names.get(event.camera_id)||event.camera_id)+" · "+
      time.toLocaleString("ru-RU",{day:"numeric",month:"short",year:"numeric",hour:"2-digit",minute:"2-digit"});
    const label=document.createElement("small");
    label.dataset.level=event.severity;
    label.textContent=levels[event.severity]||event.severity;
    item.append(heading,info,label);
    if(event.has_clip) {
      const action=document.createElement("b");
      action.textContent="▶ Смотреть";
      item.append(action);
      item.onclick=()=>play(event.event_id);
    }
    return item;
  }
  function reply(type,content) {
    if(type==="B") return part(content);
    if(type!=="J") throw new Error("Unsupported response");
    const data=JSON.parse(new TextDecoder().decode(content));
    el("filter").disabled=false;
    if(data.error) {
      transfer=null;
      video.hidden=true;
      say(errors[data.error]||"Данные недоступны.");
    } else if(page==="settings") {
      const modes={home:"Дома",away:"Вне дома",night:"Ночь",off:"Выключена"};
      const thresholds={none:"любой",low:"низкий",medium:"средний",high:"высокий",critical:"критический"};
      el("protection").textContent=(modes[data.mode]||"Режим не указан")+" · "+
        (data.alerts?"Порог тревоги — "+(thresholds[data.threshold]||data.threshold):"Оповещения выключены");
      say("Параметры охраны меняются на ПК.");
    } else {
      el("rows").replaceChildren(...data.items.map(row));
      el("previous").disabled=offset===0;
      el("next").disabled=!data.more;
      el("paging").hidden=!offset&&!data.more;
      say(!data.items.length?"Здесь пока пусто.":page==="alerts"?
        "События от уровня «Внимание». Доставка Push зависит от правил охраны.":"");
    }
    return null;
  }
  for (const button of nav) button.onclick=()=>open(button.dataset.page);
  el("filter").onchange=()=>{camera=el("filter").value;offset=0;refresh();};
  el("next").onclick=()=>{offset+=25;refresh();window.scrollTo(0,0);};
  el("previous").onclick=()=>{offset=Math.max(0,offset-25);refresh();window.scrollTo(0,0);};
  el("back").onclick=refresh;
  el("remember").checked=read("remember")==="1";
  el("remember").onchange=()=>{
    save("remember",el("remember").checked?"1":"0");
    save("camera",el("remember").checked?el("camera").value:"");
  };
  el("fit").checked=read("fit")==="1";
  const fit=()=>document.body.classList.toggle("fill",el("fit").checked);
  el("fit").onchange=()=>{save("fit",el("fit").checked?"1":"0");fit();};
  fit();
  el("reconnect").onclick=()=>{
    liveView.stop("");
    el("pairing").hidden=false;
    el("paste").hidden=false;
    el("link").focus();
  };
  return {paired,connected,clearMedia,reply,remember,remembered};
})();
