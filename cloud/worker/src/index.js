// GORGONA feed Worker.
//
//   POST /v1/sync     the house PC's batch of event metadata (bearer node credential)
//   POST /v1/corrections   selected review crops, only after owner consent
//   GET  /config.json the public Supabase address and publishable key for the feed page
//   GET  /healthz     "ok", nothing else
//   everything else   the feed page (static assets)
//
// This Worker holds no secret key. It checks and rebuilds the PC's batch, then hands it with the
// node credential to gorgona_node_ingest(), which the public (publishable) key may call and which
// accepts a batch only for the node whose stored SHA-256 matches the credential. NODE_KEYS, when
// set, is an early allowlist of those digests, so unknown callers never reach the database. No
// response ever carries the credential or a database error.

// The main module may export only handlers (workerd refuses anything else), so the limits live
// in ingest.js.
import { MAX_BODY, cleanItem, parseNodeKeys, sha256Hex, splitBatch } from "./ingest.js";
import { splitCorrections } from "./corrections.js";

// A byte order mark at the very start (written as a code point: the file stays plain ASCII).
const BOM_AT_START = new RegExp("^" + String.fromCharCode(0xfeff));

const SUPABASE_TIMEOUT_MS = 10_000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

const API_HEADERS = {
  "content-type": "application/json; charset=utf-8",
  "cache-control": "no-store",
  "x-content-type-options": "nosniff",
  "referrer-policy": "no-referrer",
};

function json(body, status = 200, extra = {}) {
  return new Response(JSON.stringify(body), { status, headers: { ...API_HEADERS, ...extra } });
}

// Pasted or piped on Windows, a value can carry a byte order mark or a line break.
const clean = (value) => String(value ?? "").replace(BOM_AT_START, "").trim();

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      if (url.pathname === "/v1/sync") return await sync(request, env);
      if (url.pathname.startsWith("/v1/reconcile/")) return await reconcile(request, env, url.pathname);
      if (url.pathname === "/v1/corrections") return await corrections(request, env);
      if (url.pathname === "/config.json") return config(request, env);
      if (url.pathname === "/healthz") return json({ ok: true });
    } catch {
      return json({ error: "internal error" }, 500);
    }
    if (env.ASSETS) return env.ASSETS.fetch(request);
    return json({ error: "not found" }, 404);
  },
};

/** The bearer credential if it is well-formed and (when NODE_KEYS is set) on the allowlist. */
async function credential(request, env) {
  const header = request.headers.get("authorization") || "";
  const match = /^Bearer ([A-Za-z0-9_-]{32,128})$/.exec(header);
  if (!match) return null;
  const allowed = parseNodeKeys(env.NODE_KEYS);
  if (allowed.size && !allowed.has(await sha256Hex(match[1]))) return null;
  return match[1];
}

async function readBody(request) {
  const declared = Number(request.headers.get("content-length") || "0");
  if (declared > MAX_BODY) return { tooLarge: true };
  const reader = request.body?.getReader();
  if (!reader) return { text: "" };
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BODY) {
      await reader.cancel();
      return { tooLarge: true };
    }
    chunks.push(value);
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const c of chunks) {
    all.set(c, at);
    at += c.byteLength;
  }
  return { text: new TextDecoder().decode(all) };
}

async function sync(request, env) {
  if (request.method !== "POST") return json({ error: "method not allowed" }, 405, { allow: "POST" });
  const token = await credential(request, env);
  if (!token) return json({ error: "unauthorized" }, 401);
  if (!(request.headers.get("content-type") || "").toLowerCase().startsWith("application/json")) {
    return json({ error: "json expected" }, 415);
  }
  const { text, tooLarge } = await readBody(request);
  if (tooLarge) return json({ error: "too large" }, 413);
  let body;
  try {
    body = JSON.parse(text);
  } catch {
    return json({ error: "bad request" }, 400);
  }
  const batch = splitBatch(body);
  if (!batch) return json({ error: "bad request" }, 400);
  if (!clean(env.SUPABASE_URL) || !clean(env.SUPABASE_PUBLISHABLE_KEY)) {
    return json({ error: "not configured" }, 503);
  }

  const answer = await ingest(env, token, batch.valid, batch.backlog);
  if (answer.status !== 200) return json({ error: "upstream" }, answer.status);
  return json({ results: [...answer.results, ...batch.invalid] });
}

async function reconcile(request, env, path) {
  const action = path.slice("/v1/reconcile/".length);
  if (!["begin", "page", "finish"].includes(action)) return json({ error: "not found" }, 404);
  if (request.method !== "POST") return json({ error: "method not allowed" }, 405,
                                             { allow: "POST" });
  const token = await credential(request, env);
  if (!token) return json({ error: "unauthorized" }, 401);
  if (!(request.headers.get("content-type") || "").toLowerCase().startsWith("application/json")) {
    return json({ error: "json expected" }, 415);
  }
  const { text, tooLarge } = await readBody(request);
  if (tooLarge) return json({ error: "too large" }, 413);
  let body;
  try { body = JSON.parse(text); } catch { return json({ error: "bad request" }, 400); }
  if (!body || typeof body !== "object" || Array.isArray(body)
      || typeof body.epoch !== "string" || !UUID.test(body.epoch)) {
    return json({ error: "bad request" }, 400);
  }
  const params = { p_token: token, p_epoch: body.epoch };
  if (action === "begin") {
    if (!Number.isSafeInteger(body.floor) || body.floor < 1) {
      return json({ error: "bad request" }, 400);
    }
    params.p_floor = body.floor;
  } else if (action === "page") {
    if (!Array.isArray(body.items) || body.items.length < 1 || body.items.length > 100) {
      return json({ error: "bad request" }, 400);
    }
    params.p_items = [];
    for (const item of body.items) {
      const clean = cleanItem(item);
      if (!clean || clean.deleted) return json({ error: "bad request" }, 400);
      params.p_items.push(clean);
    }
  } else if (body.expected !== undefined) {
    if (!Number.isSafeInteger(body.expected) || body.expected < 0) {
      return json({ error: "bad request" }, 400);
    }
    params.p_expected = body.expected;
  }
  if (!clean(env.SUPABASE_URL) || !clean(env.SUPABASE_PUBLISHABLE_KEY)) {
    return json({ error: "not configured" }, 503);
  }
  const key = clean(env.SUPABASE_PUBLISHABLE_KEY);
  const headers = { "content-type": "application/json", accept: "application/json", apikey: key };
  if (key.startsWith("eyJ")) headers.authorization = `Bearer ${key}`;
  let response;
  try {
    response = await fetch(new URL(`/rest/v1/rpc/gorgona_node_reconcile_${action}`,
                                   clean(env.SUPABASE_URL)), {
      method: "POST", headers, body: JSON.stringify(params),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS), redirect: "manual",
    });
  } catch { return json({ error: "upstream" }, 502); }
  if (response.status === 401 || response.status === 403) {
    return json({ error: "unauthorized" }, 403);
  }
  if (response.status === 400) return json({ error: "bad request" }, 400);
  if (!response.ok) return json({ error: "upstream" }, 502);
  let data;
  try { data = await response.json(); } catch { return json({ error: "upstream" }, 502); }
  if (action === "page") {
    if (!Array.isArray(data?.results)) return json({ error: "upstream" }, 502);
    const asked = new Set(params.p_items.map((item) => `${item.event_id}:${item.revision}`));
    return json({ results: data.results.filter((item) => item
        && asked.has(`${item.event_id}:${item.revision}`)
        && ["applied", "stale", "invalid"].includes(item.status))
      .map((item) => ({ event_id: item.event_id, revision: item.revision,
                       status: item.status })) });
  }
  if (action === "finish" && params.p_expected !== undefined && data?.state === "incomplete") {
    return json({ state: "incomplete" });
  }
  if (data?.state !== (action === "begin" ? "snapshot" : "normal")
      && !(action === "begin" && data?.state === "normal")) {
    return json({ error: "upstream" }, 502);
  }
  return json({ state: data.state });
}

async function corrections(request, env) {
  if (request.method !== "POST") return json({ error: "method not allowed" }, 405, { allow: "POST" });
  const token = await credential(request, env);
  if (!token) return json({ error: "unauthorized" }, 401);
  if (!(request.headers.get("content-type") || "").toLowerCase().startsWith("application/json")) {
    return json({ error: "json expected" }, 415);
  }
  const { text, tooLarge } = await readBody(request);
  if (tooLarge) return json({ error: "too large" }, 413);
  let body;
  try { body = JSON.parse(text); } catch { return json({ error: "bad request" }, 400); }
  const batch = splitCorrections(body);
  if (!batch) return json({ error: "bad request" }, 400);
  if (!clean(env.SUPABASE_URL) || !clean(env.SUPABASE_PUBLISHABLE_KEY)) {
    return json({ error: "not configured" }, 503);
  }
  const key = clean(env.SUPABASE_PUBLISHABLE_KEY);
  const headers = { "content-type": "application/json", accept: "application/json", apikey: key };
  if (key.startsWith("eyJ")) headers.authorization = `Bearer ${key}`;
  let response;
  try {
    response = await fetch(new URL("/rest/v1/rpc/gorgona_node_corrections",
                                   clean(env.SUPABASE_URL)), {
      method: "POST", headers, body: JSON.stringify({ p_token: token, p_items: batch.valid }),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS), redirect: "manual",
    });
  } catch { return json({ error: "upstream" }, 502); }
  if (response.status === 401 || response.status === 403) {
    return json({ error: "unauthorized" }, 403);
  }
  if (response.status === 400) return json({ error: "bad request" }, 400);
  if (!response.ok) return json({ error: "upstream" }, 502);
  let data;
  try { data = await response.json(); } catch { return json({ error: "upstream" }, 502); }
  if (!Array.isArray(data?.results)) return json({ error: "upstream" }, 502);
  const asked = new Set(batch.valid.map((item) => item.correction_id));
  const results = data.results.filter((r) => r && asked.has(r.correction_id)
      && ["applied", "duplicate", "invalid", "conflict", "quota", "quota_total", "quota_daily"]
        .includes(r.status))
    .map((r) => ({ correction_id: r.correction_id, status: r.status }));
  return json({ results: [...results, ...batch.invalid] });
}

async function ingest(env, token, items, backlog) {
  const key = clean(env.SUPABASE_PUBLISHABLE_KEY);
  const headers = { "content-type": "application/json", accept: "application/json", apikey: key };
  // A legacy anon key is a JWT and goes in Authorization too; a publishable sb_ key is not a JWT
  // and must travel only as apikey.
  if (key.startsWith("eyJ")) headers.authorization = `Bearer ${key}`;
  let response;
  try {
    response = await fetch(new URL("/rest/v1/rpc/gorgona_node_ingest", clean(env.SUPABASE_URL)), {
      method: "POST",
      headers,
      body: JSON.stringify({ p_token: token, p_items: items, p_backlog: backlog }),
      signal: AbortSignal.timeout(SUPABASE_TIMEOUT_MS),
      redirect: "manual",
    });
  } catch {
    return { status: 502 };
  }
  if (response.status === 401 || response.status === 403) {
    // The node is unknown or switched off in the database: the PC should wait, not hammer.
    // 403 tells it exactly that.
    return { status: 403 };
  }
  // The gateway quarantines a single item on HTTP 400. Only our own input validation
  // or an explicit per-item "invalid" result proves that a revision is bad.
  if (!response.ok) return { status: 502 };
  let data;
  try {
    data = await response.json();
  } catch {
    return { status: 502 };
  }
  const results = Array.isArray(data?.results) ? data.results : null;
  if (!results) return { status: 502 };
  return {
    status: 200,
    results: results
      .filter((r) => r && typeof r.event_id === "string" && Number.isSafeInteger(r.revision)
              && ["applied", "stale", "invalid"].includes(r.status))
      .map((r) => ({ event_id: r.event_id, revision: r.revision, status: r.status })),
  };
}

function config(request, env) {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return json({ error: "method not allowed" }, 405, { allow: "GET" });
  }
  if (!clean(env.SUPABASE_URL) || !clean(env.SUPABASE_PUBLISHABLE_KEY)) {
    return json({ error: "not configured" }, 503);
  }
  // All public by design: RLS, not secrecy, decides what a signed-in user may read, and the
  // house's panel asks for its own pairing code.
  const body = { supabaseUrl: clean(env.SUPABASE_URL), supabaseKey: clean(env.SUPABASE_PUBLISHABLE_KEY) };
  if (/^https:\/\/[a-z0-9.-]+$/.test(clean(env.CONTROL_URL))) body.controlUrl = clean(env.CONTROL_URL);
  return json(body, 200, { "cache-control": "public, max-age=300" });
}
