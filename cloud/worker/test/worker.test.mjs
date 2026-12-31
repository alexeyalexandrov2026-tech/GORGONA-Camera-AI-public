// The Worker's rules, without Cloudflare: its fetch handler is called directly and the Supabase
// call is intercepted. The same code runs unchanged in workerd (see scripts/cloud_e2e.py).

import { test, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import { MAX_BODY, cleanItem, sha256Hex } from "../src/ingest.js";
import { cleanCorrection } from "../src/corrections.js";

const TOKEN = "t".repeat(20) + "0123456789abcdefghijklmnopqrstuv";
const NODE = "11111111-2222-4333-8444-555555555555";
const PUBLISHABLE = "sb_publishable_fine-to-show";

let env;
let calls;
let answer;
const realFetch = globalThis.fetch;

beforeEach(async () => {
  env = {
    NODE_KEYS: JSON.stringify({ [await sha256Hex(TOKEN)]: NODE }),
    SUPABASE_URL: "https://project.supabase.co",
    SUPABASE_PUBLISHABLE_KEY: PUBLISHABLE,
  };
  calls = [];
  answer = (body) => new Response(JSON.stringify({
    results: body.p_items.map((i) => ({ event_id: i.event_id, revision: i.revision,
                                        status: "applied" })) }), { status: 200 });
  globalThis.fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push({ url: String(url), init, body });
    return answer(body);
  };
});

afterEach(() => { globalThis.fetch = realFetch; });

function item(id, revision = 1, extra = {}) {
  return {
    event_id: id, revision, deleted: false,
    payload: {
      camera_id: "driveway", type: "person_detected", severity: "warning", status: "closed",
      started_wall_ms: 1790000000000, ended_wall_ms: null, confidence: 0.9,
      object_class: "person", objects: [{ label: "person", confidence: 0.9 }],
      threat_level: "medium", has_snapshot: true, has_clip: false, ...extra,
    },
  };
}

function sync(body, { token = TOKEN, type = "application/json", method = "POST",
                      raw = null, headers = {} } = {}) {
  const init = { method, headers: { "content-type": type, ...headers } };
  if (token) init.headers.authorization = `Bearer ${token}`;
  if (method !== "GET") init.body = raw ?? JSON.stringify(body);
  return worker.fetch(new Request("https://feed.example.org/v1/sync", init), env);
}

function reconcile(action, body, token = TOKEN) {
  return worker.fetch(new Request(`https://feed.example.org/v1/reconcile/${action}`, {
    method: "POST", headers: { "content-type": "application/json",
                              authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
  }), env);
}

test("snapshot routes use the node credential and remove private fields", async () => {
  const epoch = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
  answer = () => new Response(JSON.stringify({ state: "snapshot" }), { status: 200 });
  assert.equal((await reconcile("begin", { epoch, floor: 10 })).status, 200);
  assert.equal(calls[0].url,
    "https://project.supabase.co/rest/v1/rpc/gorgona_node_reconcile_begin");
  assert.deepEqual(calls[0].body, { p_token: TOKEN, p_epoch: epoch, p_floor: 10 });

  answer = (body) => new Response(JSON.stringify({ results: body.p_items.map((i) => ({
    event_id: i.event_id, revision: i.revision, status: "applied", secret: TOKEN,
  })) }), { status: 200 });
  const page = await reconcile("page", { epoch, items: [item("aaaaaaaaaaaa0001", 10,
    { full_path: "C:\\private", plate: "ABC123" })] });
  assert.deepEqual(JSON.parse(await text(page)).results,
    [{ event_id: "aaaaaaaaaaaa0001", revision: 10, status: "applied" }]);
  assert.ok(!("full_path" in calls[1].body.p_items[0].payload));
  assert.ok(!("plate" in calls[1].body.p_items[0].payload));

  answer = () => new Response(JSON.stringify({ state: "normal" }), { status: 200 });
  assert.equal((await reconcile("finish", { epoch })).status, 200);
  assert.equal(calls[2].url,
    "https://project.supabase.co/rest/v1/rpc/gorgona_node_reconcile_finish");
  assert.deepEqual(calls[2].body, { p_token: TOKEN, p_epoch: epoch });
  assert.equal((await reconcile("finish", { epoch, expected: 1 })).status, 200);
  assert.deepEqual(calls[3].body, { p_token: TOKEN, p_epoch: epoch, p_expected: 1 });
  assert.equal((await reconcile("finish", { epoch, expected: -1 })).status, 400);
  assert.equal(calls.length, 4);
  answer = () => Response.json({ state: "incomplete" });
  assert.deepEqual(await (await reconcile("finish", { epoch, expected: 0 })).json(),
    { state: "incomplete" });
  assert.equal(calls[4].body.p_expected, 0);
});

test("bad snapshot requests never reach Supabase", async () => {
  const epoch = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
  assert.equal((await reconcile("begin", { epoch: "wrong", floor: 1 })).status, 400);
  assert.equal((await reconcile("begin", { epoch, floor: -1 })).status, 400);
  assert.equal((await reconcile("page", { epoch, items: [] })).status, 400);
  assert.equal((await reconcile("page", { epoch, items: [{ ...item("aaaaaaaaaaaa0001"),
    deleted: true }] })).status, 400);
  assert.equal((await reconcile("finish", { epoch }, "x".repeat(43))).status, 401);
  assert.equal(calls.length, 0);
});

function correction(id, extra = {}) {
  return {
    correction_id: id, decision_id: "11111111-2222-4333-8444-555555555555",
    event_id: "aaaaaaaaaaaa0001", camera_id: "driveway", kind: "event",
    original_label: "person", corrected_label: "animal", note: "dog", actor: "owner",
    original_confidence: 0.9, evidence_sha256: null,
    crop_sha256: "a".repeat(64), crop_jpeg_b64: "/9j/AA==",
    model_version: "model-1", rules_version: "rules-1", agent_version: "agent-1",
    created_wall_ms: 1790000000000, ...extra,
  };
}

function corrections(items, token = TOKEN) {
  return worker.fetch(new Request("https://feed.example.org/v1/corrections", {
    method: "POST", headers: { "content-type": "application/json",
                              authorization: `Bearer ${token}` },
    body: JSON.stringify({ items }),
  }), env);
}

test("event duration cannot be negative and correction versions must be typed", () => {
  const id = "11111111-2222-4333-8444-555555555555";
  const base = item(id);
  assert.ok(cleanItem(base));
  base.payload.ended_wall_ms = base.payload.started_wall_ms;
  assert.ok(cleanItem(base));
  base.payload.ended_wall_ms--;
  assert.equal(cleanItem(base),null);
  for (const field of ["model_version", "rules_version", "agent_version"]) {
    for (const value of [undefined, null, 9, "", "   ", "v".repeat(101)]) {
      assert.equal(cleanCorrection(correction(id, { [field]: value })),null);
    }
    assert.ok(cleanCorrection(correction(id, { [field]: "v".repeat(100) })));
  }
});

test("consented correction contract is isolated and strips unexpected fields", async () => {
  const id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
  answer = () => new Response(JSON.stringify({ results: [
    { correction_id: id, status: "applied", extra: TOKEN },
  ] }), { status: 200 });
  const r = await corrections([correction(id, { site_id: NODE, windows_path: "C:\\private",
                                            validation_status: "validated" })]);
  assert.equal(r.status, 200);
  assert.deepEqual(JSON.parse(await text(r)).results, [{ correction_id: id, status: "applied" }]);
  assert.equal(calls[0].url,
    "https://project.supabase.co/rest/v1/rpc/gorgona_node_corrections");
  assert.equal(calls[0].body.p_token, TOKEN);
  for (const forbidden of ["site_id", "windows_path", "validation_status"]) {
    assert.ok(!(forbidden in calls[0].body.p_items[0]));
  }
  assert.equal((await corrections([correction(id)], "x".repeat(43))).status, 401);
  const invalid = await corrections([correction(id, { crop_jpeg_b64: "full video" })]);
  assert.deepEqual(JSON.parse(await text(invalid)).results,
    [{ correction_id: id, status: "invalid" }]);
  assert.deepEqual(calls.at(-1).body.p_items, []);
  for (const status of ["quota_daily", "quota_total"]) {
    answer = () => new Response(JSON.stringify({ results: [{ correction_id: id, status }] }));
    const limited = await corrections([correction(id)]);
    assert.deepEqual(JSON.parse(await text(limited)).results, [{ correction_id: id, status }]);
  }
});

async function text(response) {
  const t = await response.text();
  assert.ok(!t.includes(TOKEN), "the credential never comes back in a response");
  return t;
}

test("no credential, one off the allowlist or a strange one: 401", async () => {
  for (const token of [null, "x".repeat(40), TOKEN + "x", "bad token with spaces 0123456789ab"]) {
    const r = await sync({ items: [] }, { token });
    assert.equal(r.status, 401);
    await text(r);
  }
  assert.equal(calls.length, 0, "an unknown caller never reaches the database");
});

test("only a JSON POST of bounded size", async () => {
  assert.equal((await sync(null, { method: "GET" })).status, 405);
  assert.equal((await sync({ items: [] }, { type: "text/plain" })).status, 415);
  assert.equal((await sync(null, { raw: "{not json" })).status, 400);
  assert.equal((await sync({ items: "x" })).status, 400);
  assert.equal((await sync({ items: Array(101).fill(item("aaaaaaaaaaaa0001")) })).status, 400);
  const big = JSON.stringify({ items: [], pad: "x".repeat(MAX_BODY) });
  assert.equal((await sync(null, { raw: big })).status, 413);
  assert.equal((await sync(null, { raw: "{}", headers: { "content-length": String(MAX_BODY + 1) } }))
    .status, 413);
  assert.equal(calls.length, 0);
});

test("a batch goes to the node ingest function with the public key, cleaned", async () => {
  const sent = item("aaaaaaaaaaaa0001", 7, {
    full_path: "C:\\Users\\Example\\data\\full.jpg", ai_summary: "a man in red", plate: "ABC123",
    objects: [{ label: "person", confidence: 0.9, colour: "red", box: [1, 2, 3, 4] }] });
  const r = await sync({ node_id: "99999999-9999-4999-8999-999999999999", items: [sent],
                         backlog: { pending: 3, oldest_age_s: 1.5, path: "C:\\x" } });
  assert.equal(r.status, 200);
  assert.deepEqual(JSON.parse(await text(r)).results,
    [{ event_id: "aaaaaaaaaaaa0001", revision: 7, status: "applied" }]);
  const [call] = calls;
  assert.equal(call.url, "https://project.supabase.co/rest/v1/rpc/gorgona_node_ingest");
  assert.equal(call.init.headers.apikey, PUBLISHABLE);
  assert.equal(call.init.headers.authorization, undefined, "a publishable key is not a JWT");
  assert.equal(call.init.redirect, "manual");
  assert.equal(call.body.p_token, TOKEN, "the database checks the credential itself");
  assert.ok(!("p_node_id" in call.body), "the request cannot name a node");
  assert.deepEqual(call.body.p_backlog, { pending: 3, oldest_age_s: 1.5 });
  const payload = call.body.p_items[0].payload;
  for (const gone of ["full_path", "ai_summary", "plate"]) assert.ok(!(gone in payload), gone);
  assert.deepEqual(payload.objects, [{ label: "person", confidence: 0.9 }]);
});

test("without an allowlist the database alone decides", async () => {
  delete env.NODE_KEYS;
  answer = () => new Response(JSON.stringify({ code: "42501" }), { status: 401 });
  const r = await sync({ items: [] }, { token: "z".repeat(43) });
  assert.equal(r.status, 403, "unknown in the database: the PC waits");
  assert.equal(calls[0].body.p_token, "z".repeat(43));
});

test("a legacy anon key also goes in Authorization", async () => {
  const legacyFixture = [btoa(JSON.stringify({alg: "none"})), "legacy", "anon"].join(".");
  env.SUPABASE_PUBLISHABLE_KEY = legacyFixture;
  await sync({ items: [item("aaaaaaaaaaaa0001")] });
  assert.equal(calls[0].init.headers.authorization, "Bearer " + legacyFixture);
});

test("a bad item is answered here and never reaches the database", async () => {
  const bad = [
    item("aaaaaaaaaaaa0002", 2, { camera_id: "../etc" }),
    item("aaaaaaaaaaaa0003", 3, { severity: "extreme" }),
    item("aaaaaaaaaaaa0004", 4, { confidence: 2 }),
    item("aaaaaaaaaaaa0005", 5, { objects: [{ label: "<script>", confidence: 1 }] }),
    item("aaaaaaaaaaaa0006", 6, { started_wall_ms: -5 }),
  ];
  const r = await sync({ items: [item("aaaaaaaaaaaa0001"), ...bad] });
  const results = JSON.parse(await text(r)).results;
  assert.equal(results.filter((x) => x.status === "invalid").length, 5);
  assert.deepEqual(calls[0].body.p_items.map((i) => i.event_id), ["aaaaaaaaaaaa0001"]);
});

test("a tombstone carries only its camera", async () => {
  const dead = { event_id: "aaaaaaaaaaaa0009", revision: 9, deleted: true,
                 payload: { camera_id: "garden", type: "person_detected", plate: "X" } };
  await sync({ items: [dead] });
  assert.deepEqual(calls[0].body.p_items[0].payload, { camera_id: "garden" });
});

test("an unanswerable item makes the request malformed", async () => {
  assert.equal((await sync({ items: [{ nonsense: true }] })).status, 400);
});

test("database trouble is passed on as something the PC can act on", async () => {
  const cases = [[403, 403], [401, 403], [400, 502], [500, 502], [503, 502]];
  for (const [upstream, expected] of cases) {
    answer = () => new Response(JSON.stringify({ message: "detail " + TOKEN }),
                                { status: upstream });
    const r = await sync({ items: [item("aaaaaaaaaaaa0001")] });
    assert.equal(r.status, expected, `upstream ${upstream}`);
    await text(r);
  }
  answer = () => Response.json({ code: "40001" }, { status: 400 });
  assert.equal((await sync({ items: [item("aaaaaaaaaaaa0001")] })).status, 502);
  answer = () => new Response("not json", { status: 200 });
  assert.equal((await sync({ items: [item("aaaaaaaaaaaa0001")] })).status, 502);
  globalThis.fetch = async () => { throw new TypeError("network down"); };
  assert.equal((await sync({ items: [item("aaaaaaaaaaaa0001")] })).status, 502);
});

test("the database's answers are filtered to the expected shape", async () => {
  answer = () => new Response(JSON.stringify({ results: [
    { event_id: "aaaaaaaaaaaa0001", revision: 1, status: "applied", extra: TOKEN },
    { event_id: "aaaaaaaaaaaa0002", revision: "2", status: "applied" },
    { event_id: "aaaaaaaaaaaa0003", revision: 3, status: "maybe" },
  ] }), { status: 200 });
  const r = await sync({ items: [item("aaaaaaaaaaaa0001")] });
  assert.deepEqual(JSON.parse(await text(r)).results,
    [{ event_id: "aaaaaaaaaaaa0001", revision: 1, status: "applied" }]);
});

test("not configured: 503, never a crash", async () => {
  delete env.SUPABASE_PUBLISHABLE_KEY;
  assert.equal((await sync({ items: [] })).status, 503);
  const c = await worker.fetch(new Request("https://feed.example.org/config.json"), env);
  assert.equal(c.status, 503);
});

test("the page's config holds only public values", async () => {
  const r = await worker.fetch(new Request("https://feed.example.org/config.json"), env);
  assert.equal(r.status, 200);
  assert.deepEqual(JSON.parse(await text(r)),
    { supabaseUrl: "https://project.supabase.co", supabaseKey: PUBLISHABLE });
  const post = await worker.fetch(new Request("https://feed.example.org/config.json",
                                              { method: "POST" }), env);
  assert.equal(post.status, 405);
});

test("the house's panel is linked only when it is a plain https address", async () => {
  for (const [value, expected] of [["https://cam.example.org", "https://cam.example.org"],
                                   ["javascript:alert(1)", undefined],
                                   ["http://cam.example.org", undefined],
                                   ["https://cam.example.org/path?x=1", undefined]]) {
    const r = await worker.fetch(new Request("https://feed.example.org/config.json"),
                                 { ...env, CONTROL_URL: value });
    assert.equal(JSON.parse(await r.text()).controlUrl, expected, value);
  }
});

test("everything else is the page, or 404 without assets", async () => {
  const seen = [];
  const assets = { fetch: async (req) => { seen.push(new URL(req.url).pathname);
                                           return new Response("page"); } };
  const r = await worker.fetch(new Request("https://feed.example.org/"), { ...env, ASSETS: assets });
  assert.equal(await r.text(), "page");
  assert.deepEqual(seen, ["/"]);
  assert.equal((await worker.fetch(new Request("https://feed.example.org/x"), env)).status, 404);
  const h = await worker.fetch(new Request("https://feed.example.org/healthz"), env);
  assert.deepEqual(await h.json(), { ok: true });
});

test("values with a byte order mark or a line break still work", async () => {
  env.NODE_KEYS = String.fromCharCode(0xfeff) + JSON.stringify({ [await sha256Hex(TOKEN)]: NODE })
    + "\r\n";
  env.SUPABASE_PUBLISHABLE_KEY = String.fromCharCode(0xfeff) + PUBLISHABLE + "\r\n";
  assert.equal((await sync({ items: [] })).status, 200);
  assert.equal(calls[0].init.headers.apikey, PUBLISHABLE);
});

test("a malformed allowlist entry lets nobody through it", async () => {
  for (const keys of [JSON.stringify({ short: NODE }),
                      JSON.stringify({ [await sha256Hex("other".repeat(10))]: NODE })]) {
    env.NODE_KEYS = keys;
    const allowed = keys.includes("short") ? 200 : 401;
    // An allowlist with no valid entry is treated as absent (the database decides);
    // one with valid entries admits only those.
    assert.equal((await sync({ items: [] })).status, allowed, keys);
  }
});
