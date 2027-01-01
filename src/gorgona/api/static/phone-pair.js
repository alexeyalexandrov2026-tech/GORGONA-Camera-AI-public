"use strict";
// The browser never sends the QR secret to the relay or stores it on disk.
(() => {
  const el = id => document.getElementById("pair-" + id);
  const api = (action, data = {}) => dashboardRequest("/api/phone-pair/" + action, "POST", data);
  const say = text => { el("status").textContent = text; };
  let active = null;

  function clear() {
    if (active) {
      clearTimeout(active.timer);
      clearInterval(active.clock);
    }
    active = null;
    el("qr").removeAttribute("src");
    el("url").value = "";
    el("code").textContent = "";
    el("stage").hidden = true;
    el("start").hidden = false;
    el("live").disabled = false;
  }

  function cancel(reason) {
    if (!active) return;
    const ticket = active.ticket;
    clear();
    say(reason);
    api("cancel", {ticket}).catch(() => {}); // In-memory tickets also expire on the PC.
  }

  async function test(device) {
    say("Sending a test notification…");
    try {
      await api("test", {device});
      say("Push service accepted the test. Check your phone, including the lock screen.");
    } catch (err) {
      say("Delivery not confirmed. " + err.message);
      await devices();
    }
  }

  async function devices() {
    try {
      const result = await api("devices");
      const rows = result.devices.map(({id, created, live, history}) => {
        const row = document.createElement("div");
        row.className = "device-row";
        const label = document.createElement("span");
        label.textContent = (live ? "Live + Push · " : "Push only · ") + new Date(created).toLocaleString();
        row.append(label);
        if (live) {
          const access = document.createElement("button");
          access.type = "button";
          access.textContent = history ? "Revoke history" : "Allow history";
          access.onclick = async () => {
            if (!history && !confirm("Let this phone read events, alerts and local recordings from all monitored cameras?")) return;
            access.disabled = true;
            try {
              const saved = await api("history", { device:id, enabled:!history });
              say(saved.history ? "History enabled for this phone." : "History access revoked.");
              await devices();
            } catch (err) { say(err.message); }
            finally { access.disabled = false; }
          };
          row.append(access);
        }
        for (const action of ["Test", "Remove"]) {
          const button = document.createElement("button");
          button.textContent = action;
          button.type = "button";
          button.onclick = async () => {
            button.disabled = true;
            try {
              if (action === "Test") await test(id);
              else if (confirm("Stop sending notifications to this phone?")) {
                await api("remove", {device:id});
                say("Phone removed.");
                await devices();
              }
            } catch (err) { say(err.message); }
            finally { button.disabled = false; }
          };
          row.append(button);
        }
        return row;
      });
      el("devices").replaceChildren(...rows);
    } catch (err) { say(err.message); }
  }

  async function poll(pair) {
    if (pair !== active) return;
    try {
      const result = await api("poll", {ticket:pair.ticket});
      if (pair !== active) return;
      if (result.code) {
        pair.code = result.code;
        el("url").value = "";
        el("qr").removeAttribute("src");
        el("scan").hidden = true;
        el("code").textContent = result.code;
        el("check").hidden = el("confirm").hidden = false;
        el("confirm").disabled = false;
        say("If the codes differ, cancel.");
        return;
      }
      say("Waiting for your phone…");
    } catch (err) {
      if (pair !== active) return;
      if (err.status && err.status < 500) return cancel(err.message);
      say("Connection interrupted. Retrying…");
    }
    pair.timer = setTimeout(() => poll(pair), 3000);
  }

  el("start").onclick = async () => {
    el("start").disabled = true;
    say("Preparing secure connection…");
    try {
      el("live").disabled = true;
      const live = el("live").checked;
      el("confirm").textContent = live ? "Confirm live view + Push" : "Confirm Push only";
      const result = await api("start",{live});
      const pair = {live, ticket:result.ticket, until:Date.now() + result.seconds * 1000};
      active = pair;
      el("qr").src = "data:image/png;base64," + result.qr;
      el("url").value = result.url;
      el("scan").hidden = el("stage").hidden = false;
      el("check").hidden = el("confirm").hidden = el("start").hidden = true;
      const tick = () => {
        const left = Math.ceil((pair.until - Date.now()) / 1000);
        if (left <= 0) return cancel("Expired. Connect again for a new code.");
        el("time").textContent = "Expires in " + Math.floor(left/60) + ":" + String(left%60).padStart(2,"0");
      };
      tick();
      pair.clock = setInterval(tick, 1000);
      poll(pair);
    } catch (err) { say(err.message); }
    finally { el("start").disabled = false; if (!active) el("live").disabled = false; }
  };
  el("url").onclick = () => el("url").select();
  el("cancel").onclick = () => cancel("Connection cancelled.");
  el("confirm").onclick = async () => {
    const pair = active;
    if (!pair?.code) return;
    el("confirm").disabled = el("cancel").disabled = true;
    try {
      const result = await api("confirm",{ticket:pair.ticket,code:pair.code,live:pair.live});
      clear();
      await devices();
      await test(result.device);
    } catch (err) {
      clear();
      await devices();
      say(err.message + " Check the list before reconnecting.");
    } finally { el("cancel").disabled = false; }
  };
  document.querySelector('[data-tab="phone"]').addEventListener("click",async () => {
    try {
      const access = await dashboardRequest("/api/network");
      const show = access.local && access.owner && !access.via_internet;
      el("panel").classList.toggle("hidden", !show);
      if (show) await devices();
    } catch { el("panel").classList.add("hidden"); }
  });
  window.addEventListener("pagehide", clear);
})();
