// The cloud feed page: sign in by e-mail, read events through RLS, follow them live.
//
// Realtime delivers a change only to an open page and only if RLS lets this user see the row.
// After any interruption (sleep, network change) the list is read again through RLS, so a missed
// change never leaves the page wrong. Bundled with supabase-js by build-feed.mjs.

import { createClient } from "@supabase/supabase-js";

const PAGE = 100;
const THREATS = ["medium", "high", "critical"];
const WHAT = {
  person_detected: "Person", vehicle_detected: "Vehicle", animal_detected: "Animal",
  loitering: "Loitering", running: "Running", vehicle_stopped: "Vehicle stopped",
  person_down: "Person down", crouching: "Crouching by a car", object_detected: "Object",
  motion_started: "Motion", motion_ended: "Motion ended", scene_changed: "Scene changed",
  object_appeared: "Object appeared", object_removed: "Object removed",
  camera_moved: "Camera moved", camera_obstructed: "Camera obstructed",
  stream_frozen: "Video frozen", black_frame: "Black frame", camera_offline: "Camera offline",
  camera_online: "Camera back online", decoder_failure: "Decoder failure",
  reconnecting: "Reconnecting", system_recovered: "System recovered",
  storage_low: "Low disk space", daily_report: "Morning report",
};
const LEVEL = { none: "no threat", low: "low", medium: "medium", high: "high",
                critical: "critical" };
const LABEL = { person: "person", car: "car", truck: "truck", bus: "bus",
                motorcycle: "motorcycle", bicycle: "bicycle", dog: "dog", cat: "cat",
                bird: "bird", hand: "hand", face: "face", head: "head" };

const $ = (id) => document.getElementById(id);
const state = { sb: null, events: new Map(), site: "", camera: "", threats: false,
  channel: null, user: null, session: 0, view: 0, nodeRequest: 0, otp: 0, otpEmail: "",
  timer: null, refresh: null, history: null, older: null, inflight: null,
  revisions: new Map(), verifyUnknown: false };

function show(id, on) { $(id).hidden = !on; }

function problem(text) {
  $("problem").textContent = text || "";
  show("problem", Boolean(text));
}

async function main() {
  let cfg;
  try {
    const r = await fetch("/config.json", { cache: "no-store" });
    if (!r.ok) throw new Error(String(r.status));
    cfg = await r.json();
  } catch {
    problem("The feed is not set up yet (no Supabase address).");
    return;
  }
  state.sb = createClient(cfg.supabaseUrl, cfg.supabaseKey, {
    auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true,
            flowType: "pkce" },
  });
  state.sb.auth.onAuthStateChange((event, session) => {
    if (event === "SIGNED_OUT" || !session) signedOut();
    else if (session.user.id !== state.user) signedIn(session);
  });
  wireSignIn();
  if (cfg.controlUrl) {
    // The house's own panel through the Cloudflare Tunnel: controls and events, never video.
    const link = $("control");
    link.href = cfg.controlUrl;
    link.hidden = false;
  }
  $("sign-out").onclick = () => state.sb.auth.signOut();
  $("site").onchange = () => {
    clearSite();
    state.site = $("site").value;
    reload();
    loadNode();
  };
  $("camera").onchange = () => { state.camera = $("camera").value; changePage(null); };
  $("threats").onchange = () => { state.threats = $("threats").checked; changePage(null); };
  $("older").onclick = () => { if (state.older) changePage(state.older); };
  $("latest").onclick = () => changePage(null);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.site) { reload(); loadNode(); }
  });
}

function wireSignIn() {
  $("signin-form").onsubmit = async (e) => {
    e.preventDefault();
    const attempt = ++state.otp;
    const email = $("email").value.trim();
    state.otpEmail = "";
    show("code-form", false);
    const { error } = await state.sb.auth.signInWithOtp({
      email,
      // Account creation depends on the project's Auth settings. Membership is granted
      // separately, only after the invited email has been confirmed.
      options: { shouldCreateUser: true, emailRedirectTo: location.origin + location.pathname },
    });
    if (attempt !== state.otp) return;
    if (!error) state.otpEmail = email;
    $("signin-note").textContent = error
      ? "Could not send the email. Check the address or ask the owner."
      : "Email sent: open the link or enter the code.";
    show("code-form", !error);
  };
  $("code-form").onsubmit = async (e) => {
    e.preventDefault();
    const email = state.otpEmail;
    if (!email) return;
    const attempt = ++state.otp;
    const { error } = await state.sb.auth.verifyOtp({ email, token: $("code").value.trim(),
                                                       type: "email" });
    if (attempt !== state.otp) return;
    if (error) $("signin-note").textContent = "The code is wrong or has expired.";
  };
}

function changePage(cursor) {
  state.history = cursor;
  state.older = null;
  state.events.clear();
  $("events").replaceChildren();
  show("older", false);
  show("latest", !!cursor);
  show("empty", false);
  reload();
}

function clearSite() {
  ++state.view;
  ++state.nodeRequest;
  clearTimeout(state.refresh);
  state.refresh = state.inflight = state.history = state.older = null;
  state.site = state.camera = "";
  state.threats = $("threats").checked = false;
  state.events.clear();
  state.revisions.clear();
  state.verifyUnknown = false;
  $("node").textContent = "";
  $("events").replaceChildren();
  $("camera").replaceChildren();
  for (const id of ["older", "latest", "empty"]) show(id, false);
  problem("");
}

function signedOut() {
  ++state.session;
  ++state.otp;
  state.otpEmail = "";
  state.user = null;
  clearInterval(state.timer);
  state.timer = null;
  if (state.channel) state.sb.removeChannel(state.channel);
  state.channel = null;
  clearSite();
  $("site").replaceChildren();
  $("who-email").textContent = $("signin-note").textContent = "";
  $("email").value = $("code").value = "";
  $("live").className = "live off";
  for (const id of ["feed", "who", "site", "code-form"]) show(id, false);
  show("signin", true);
}

async function signedIn(session) {
  signedOut();
  const generation = state.session;
  state.user = session.user.id;
  $("who-email").textContent = session.user.email || "";
  show("who", true);
  show("signin", false);
  show("feed", true);
  const { data, error } = await state.sb.from("gorgona_sites").select("site_id, name")
    .order("name");
  if (generation !== state.session) return;
  if (error) { problem("Could not read the sites."); return; }
  const select = $("site");
  select.replaceChildren(...data.map((s) => new Option(s.name, s.site_id)));
  select.hidden = data.length < 2;
  state.site = data[0]?.site_id || "";
  if (!state.site) { problem("No site has been shared with you yet."); return; }
  subscribe(generation);
  state.timer = setInterval(() => {
    if (state.session === generation && !document.hidden) loadNode();
  }, 30000);
  loadNode();
  reload();
}

const key = (e) => `${e.node_id}/${e.event_id}`;
const order = (a,b) => b.started_wall_ms - a.started_wall_ms ||
  (a.node_id < b.node_id ? 1 : a.node_id > b.node_id ? -1 :
    a.event_id < b.event_id ? 1 : a.event_id > b.event_id ? -1 : 0);

function matches(row) {
  return !row.deleted && (!state.camera || row.camera_id === state.camera)
    && (!state.threats || THREATS.includes(row.threat_level))
    && (!state.history || order(row, state.history) > 0);
}

function put(map, row) {
  const id = key(row);
  if ((map.get(id)?.revision ?? -1) > row.revision) return;
  if (!matches(row)) map.delete(id);
  else map.set(id, row);
}

function pageQuery() {
  let query = state.sb.from("gorgona_events")
    .select("node_id, event_id, camera_id, revision, deleted, type, severity, status, " +
            "started_wall_ms, confidence, object_class, objects, threat_level, has_clip")
    .eq("site_id", state.site).eq("deleted", false);
  if (state.camera) query = query.eq("camera_id", state.camera);
  if (state.threats) query = query.in("threat_level", THREATS);
  if (state.history) {
    // Cursor fields originate from typed database columns with identifier constraints.
    const { started_wall_ms:t, node_id:n, event_id:id } = state.history;
    query = query.or(`started_wall_ms.lt.${t},and(started_wall_ms.eq.${t},node_id.lt.${n}),`
      + `and(started_wall_ms.eq.${t},node_id.eq.${n},event_id.lt.${id})`);
  }
  return query.order("started_wall_ms", { ascending: false })
    .order("node_id", { ascending: false }).order("event_id", { ascending: false })
    .limit(PAGE + 1);
}

async function reload() {
  if (!state.site) return;
  const view = ++state.view;
  // Retain only rows observed while this read is in flight.
  const updates = state.inflight = new Map();
  const [cameras, {data,error}] = await Promise.all([
    state.sb.from("gorgona_cameras").select("camera_id")
      .eq("site_id", state.site).order("camera_id"),
    pageQuery(),
  ]);
  if (state.view !== view) return;
  state.inflight = null;
  if (!cameras.error) {
    const select = $("camera");
    select.replaceChildren(new Option("All cameras", ""),
      ...cameras.data.map((c) => new Option(c.camera_id, c.camera_id)));
    if (state.camera && !cameras.data.some((c) => c.camera_id === state.camera)) {
      state.camera = "";
      changePage(null);
      return;
    }
    select.value = state.camera;
  }
  if (error) { problem("Could not read the events."); return; }
  const fresh = new Map();
  for (const row of data) {
    const known = state.revisions.get(key(row));
    if (!known || known.revision < row.revision ||
        (known.revision === row.revision && !known.deleted)) put(fresh, row);
  }
  for (const row of updates.values()) put(fresh,row);
  state.events = fresh;
  state.older = null;
  problem("");
  render();
}

async function loadNode() {
  if (!state.site) return;
  const request = ++state.nodeRequest;
  const { data, error } = await state.sb.from("gorgona_nodes")
    .select("name, last_seen_at, pending").eq("site_id", state.site).order("name");
  if (request !== state.nodeRequest) return;
  $("node").textContent = error ? "Node status unavailable" : (data || []).map((node) => {
    const ago = node.last_seen_at
      ? Math.max(0, Math.floor((Date.now() - Date.parse(node.last_seen_at)) / 60000)) : null;
    return ago === null ? `${node.name}: has not connected yet`
      : `${node.name}: last seen ${ago < 1 ? "just now" : ago + " min ago"}` +
        (node.pending ? `, waiting to send: ${node.pending}` : "");
  }).join(" · ");
}

function subscribe(generation) {
  state.channel = state.sb.channel("gorgona-events-" + generation)
    .on("postgres_changes", { event: "*", schema: "public", table: "gorgona_events" },
      (change) => {
        if (generation !== state.session) return;
        if (change.new?.event_id) apply(change.new);
        else scheduleRead();
      })
    .subscribe((status) => {
      if (generation !== state.session) return;
      const live = $("live");
      if (status === "SUBSCRIBED") {
        live.className = "live on";
        reload();
      } else if (["CHANNEL_ERROR", "TIMED_OUT", "CLOSED"].includes(status)) {
        live.className = "live bad";
      }
    });
}

function scheduleRead() {
  if (state.refresh !== null) return;
  state.refresh = setTimeout(() => { state.refresh = null; reload(); }, 350);
}

function apply(row) {
  if (row.site_id !== state.site) return;
  const k = key(row);
  const known = Math.max(state.events.get(k)?.revision ?? 0, state.revisions.get(k)?.revision ?? 0);
  if (known >= row.revision) return;
  // Once a tombstone may have been evicted, only a fresh server read can add an unknown key.
  if (!known && state.verifyUnknown) { scheduleRead(); return; }
  state.revisions.delete(k);
  state.revisions.set(k, {revision:row.revision, deleted:row.deleted});
  if (state.revisions.size > PAGE * 4) {
    state.revisions.delete(state.revisions.keys().next().value);
    state.verifyUnknown = true;
  }
  if (state.inflight) {
    state.inflight.set(k,row);
    if (state.inflight.size > PAGE * 2) {
      ++state.view;
      state.inflight = null;
      scheduleRead();
    }
  }
  const removed = state.events.has(k) && !matches(row);
  put(state.events,row);
  if (removed) scheduleRead();
  render();
}

function render() {
  const list = $("events");
  const rows = [...state.events.values()].sort(order);
  if (rows.length > PAGE) {
    for (const row of rows.splice(PAGE)) state.events.delete(key(row));
    state.older = rows.at(-1);
  }
  show("older", !!state.older);
  const items = [];
  let day = "";
  for (const e of rows) {
    const when = new Date(e.started_wall_ms);
    const thisDay = when.toLocaleDateString("ru-RU", { weekday: "short", day: "numeric",
                                                      month: "long" });
    if (thisDay !== day) {
      day = thisDay;
      const h = document.createElement("li");
      h.className = "day";
      h.textContent = day;
      items.push(h);
    }
    items.push(eventItem(e, when));
  }
  list.replaceChildren(...items);
  show("empty", rows.length === 0);
}

function eventItem(e, when) {
  const li = document.createElement("li");
  const time = document.createElement("span");
  time.className = "time";
  time.textContent = when.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  const what = document.createElement("span");
  what.className = "what";
  what.textContent = WHAT[e.type] || e.type;
  const badge = document.createElement("span");
  if (e.threat_level && e.threat_level !== "none") {
    badge.className = `badge ${e.threat_level}`;
    badge.textContent = LEVEL[e.threat_level] || e.threat_level;
  }
  const where = document.createElement("span");
  where.className = "where";
  const confidence = e.confidence ? ` · ${Math.round(e.confidence * 100)}%` : "";
  where.textContent = `${e.camera_id}${confidence}${e.status === "active" ? " · recording" : ""}`;
  li.append(time, what, badge, where);
  const labels = (e.objects || []).map((o) => LABEL[o.label] || o.label);
  if (labels.length) {
    const objects = document.createElement("span");
    objects.className = "objects";
    objects.textContent = labels.join(", ");
    li.append(objects);
  }
  return li;
}

main();
