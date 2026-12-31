// The relay's rules, without Cloudflare: the Worker's handler and the Durable Object are called
// directly, the tunnel (the origin fetch) is intercepted and the PC is a fake socket. The same
// code runs in workerd against the real PC client in scripts/relay_e2e.py.

import { test, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import worker, { Relay } from "../src/index.js";
import {
  CONNECT_PATH, MAX_REQUEST_BODY, MAX_RESPONSE_BODY, SILENT_AFTER_MS, TIMING, decodeFrame,
  encodeFrame, requestHeaders, responseHeaders,
} from "../src/frames.js";
import { sha256Hex } from "../../worker/src/ingest.js";

const TOKEN = "t".repeat(20) + "0123456789abcdefghijklmnopqrstuv";
const NODE = "11111111-2222-4333-8444-555555555555";
const HOST = "cam.example.org";

globalThis.WebSocketRequestResponsePair = class {
  constructor(request, response) {
    this.request = request;
    this.response = response;
  }
};

class FakeSocket {
  constructor() {
    this.readyState = 1;
    this.sent = [];
    this.closed = null;
    this.attachment = null;
  }
  send(data) {
    if (this.readyState !== 1) throw new Error("socket closed");
    this.sent.push(data);
  }
  close(code, reason) {
    this.readyState = 2;
    this.closed = { code, reason };
  }
  serializeAttachment(value) { this.attachment = structuredClone(value); }
  deserializeAttachment() { return this.attachment; }
}

class FakeState {
  constructor() {
    this.sockets = [];
    this.pongs = new Map();
  }
  acceptWebSocket(ws, tags) {
    ws.tags = tags;
    this.sockets.push(ws);
  }
  getWebSockets(tag) { return this.sockets.filter((ws) => !tag || ws.tags.includes(tag)); }
  setWebSocketAutoResponse(pair) { this.autoResponse = pair; }
  getWebSocketAutoResponseTimestamp(ws) { return this.pongs.get(ws) ?? null; }
}

let env;
let state;
let object;
let connects;
let origin;
let tunnelCalls;
const realFetch = globalThis.fetch;

beforeEach(async () => {
  state = new FakeState();
  object = new Relay(state, {});
  connects = [];
  tunnelCalls = [];
  origin = () => new Response("from the tunnel", { status: 200 });
  env = {
    PUBLIC_HOST: HOST,
    NODE_KEYS: JSON.stringify({ [await sha256Hex(TOKEN)]: NODE }),
    RELAY: {
      idFromName: (name) => `id:${name}`,
      get: (id) => ({
        fetch: async (input, init) => {
          const request = new Request(input, init);
          if (new URL(request.url).pathname === "/connect") {
            // Node cannot build a 101 response; workerd does (scripts/relay_e2e.py).
            connects.push({ id, upgrade: request.headers.get("upgrade") });
            return new Response("upgraded", { status: 200 });
          }
          return object.fetch(request);
        },
      }),
    },
  };
  globalThis.fetch = async (input, init) => {
    const request = new Request(input, init);
    tunnelCalls.push({ url: request.url, method: request.method });
    return origin(request, init);
  };
  Relay.HEAD_TIMEOUT_MS = 25_000;
  Relay.BODY_TIMEOUT_MS = 60_000;
  TIMING.tunnelWaitMs = 8_000;
});

afterEach(() => { globalThis.fetch = realFetch; });

function panel(path = "/", init = {}) {
  return worker.fetch(new Request(`https://${HOST}${path}`, init), env);
}

function pc() {
  const socket = new FakeSocket();
  object.attach(socket);
  return socket;
}

async function nextFrame(socket, index = 0) {
  for (let i = 0; i < 200 && socket.sent.length <= index; i++) {
    await new Promise((resolve) => setTimeout(resolve, 1));
  }
  assert.ok(socket.sent.length > index, "the PC received the request");
  return decodeFrame(socket.sent[index]);
}

function answer(socket, head, body = new Uint8Array(0)) {
  object.webSocketMessage(socket, encodeFrame(head, body).buffer);
}

const bytes = (text) => new TextEncoder().encode(text);

// -- the PC's connection ------------------------------------------------------------------------
test("only the allowlisted credential may connect, and only as a WebSocket", async () => {
  const connect = (headers = {}, method = "GET") => worker.fetch(new Request(
    `https://gorgona-relay.example.workers.dev${CONNECT_PATH}`, { method, headers }), env);
  const upgrade = { upgrade: "websocket" };
  assert.equal((await connect({ ...upgrade }, "POST")).status, 405);
  assert.equal((await connect({ authorization: `Bearer ${TOKEN}` })).status, 426);
  for (const auth of [null, "Bearer " + "x".repeat(40), `Bearer ${TOKEN}x`, `Basic ${TOKEN}`]) {
    const headers = { ...upgrade };
    if (auth) headers.authorization = auth;
    const r = await connect(headers);
    assert.equal(r.status, 401);
    assert.ok(!(await r.text()).includes(TOKEN));
  }
  assert.equal(connects.length, 0, "a refused caller never reaches the relay object");
  assert.equal((await connect({ ...upgrade, authorization: `Bearer ${TOKEN}` })).status, 200);
  assert.deepEqual(connects, [{ id: `id:${HOST}`, upgrade: "websocket" }]);
});

test("without an allowlist nobody may connect", async () => {
  for (const keys of [undefined, "", "{}", "not json"]) {
    env.NODE_KEYS = keys;
    const r = await worker.fetch(new Request(`https://relay.example.workers.dev${CONNECT_PATH}`, {
      headers: { upgrade: "websocket", authorization: `Bearer ${TOKEN}` } }), env);
    assert.equal(r.status, 503);
  }
  assert.equal(connects.length, 0);
});

test("a new connection replaces the old one", async () => {
  const first = pc();
  const second = pc();
  assert.deepEqual(first.closed, { code: 4000, reason: "replaced" });
  assert.equal(object.node(), second);
  assert.equal(state.autoResponse.request, "ping", "the keep-alive is answered by the runtime");
  assert.equal(state.autoResponse.response, "pong");
});

// -- the tunnel first ---------------------------------------------------------------------------
test("while the tunnel works, its answer passes untouched and the PC is not asked", async () => {
  const socket = pc();
  const r = await panel("/api/status?x=1");
  assert.equal(r.status, 200);
  assert.equal(await r.text(), "from the tunnel");
  assert.equal(r.headers.get("x-gorgona-path"), null);
  assert.deepEqual(tunnelCalls, [{ url: `https://${HOST}/api/status?x=1`, method: "GET" }]);
  assert.equal(socket.sent.length, 0);
});

test("other hosts and paths are not served", async () => {
  const r = await worker.fetch(new Request("https://relay.example.workers.dev/api/status"), env);
  assert.equal(r.status, 404);
  assert.equal(tunnelCalls.length, 0);
});

// -- the other way ------------------------------------------------------------------------------
test("a 530 from the tunnel sends the request over the PC's connection", async () => {
  origin = () => new Response("error 1033", { status: 530 });
  const socket = pc();
  const pending = panel("/api/events?limit=5", {
    headers: { cookie: "session=abc", "x-gorgona-token": "csrf", "cf-connecting-ip": "1.2.3.4",
               "x-forwarded-for": "1.2.3.4", "accept-encoding": "gzip", origin: `https://${HOST}` },
  });
  const frame = await nextFrame(socket);
  assert.equal(frame.head.t, "req");
  assert.equal(frame.head.method, "GET");
  assert.equal(frame.head.path, "/api/events?limit=5");
  const sent = Object.fromEntries(frame.head.headers);
  assert.equal(sent.cookie, "session=abc");
  assert.equal(sent["x-gorgona-token"], "csrf");
  assert.equal(sent.origin, `https://${HOST}`);
  for (const gone of ["host", "cf-connecting-ip", "x-forwarded-for", "accept-encoding"]) {
    assert.ok(!(gone in sent), `${gone} is not passed on`);
  }
  answer(socket, { t: "head", id: frame.head.id, status: 200, end: true,
                   headers: [["content-type", "application/json"], ["set-cookie", "a=1"],
                             ["set-cookie", "b=2"], ["transfer-encoding", "chunked"],
                             ["connection", "close"]] }, bytes('{"events":[]}'));
  const r = await pending;
  assert.equal(r.status, 200);
  assert.equal(r.headers.get("x-gorgona-path"), "relay");
  assert.equal(r.headers.get("content-type"), "application/json");
  assert.deepEqual(r.headers.getSetCookie(), ["a=1", "b=2"]);
  assert.equal(r.headers.get("transfer-encoding"), null);
  assert.equal(r.headers.get("connection"), null);
  assert.equal(await r.text(), '{"events":[]}');
});

test("a POST goes the other way on a 530, but never after an ambiguous 502", async () => {
  const socket = pc();
  origin = () => new Response("bad gateway", { status: 502 });
  const r502 = await panel("/api/session", { method: "POST", body: '{"pin":"1"}' });
  assert.equal(r502.status, 502, "the PC may have seen it: not sent twice");
  assert.equal(socket.sent.length, 0);

  origin = () => new Response("error 1033", { status: 530 });
  const pending = panel("/api/session", { method: "POST", body: '{"pin":"1"}',
                                          headers: { "content-type": "application/json" } });
  const frame = await nextFrame(socket);
  assert.equal(frame.head.method, "POST");
  assert.equal(new TextDecoder().decode(frame.body), '{"pin":"1"}');
  answer(socket, { t: "head", id: frame.head.id, status: 204, headers: [], end: true });
  const r = await pending;
  assert.equal(r.status, 204);
  assert.equal(await r.text(), "");
});

test("a GET is repeated the other way after a 502 or no answer at all", async () => {
  const socket = pc();
  let index = 0;
  for (const failing of [() => new Response("", { status: 502 }), () => { throw new Error("x"); }]) {
    origin = failing;
    const pending = panel("/");
    const frame = await nextFrame(socket, index++);
    answer(socket, { t: "head", id: frame.head.id, status: 200, headers: [], end: true },
           bytes("page"));
    assert.equal(await (await pending).text(), "page");
  }
  origin = () => { throw new Error("x"); };
  assert.equal((await panel("/api/session", { method: "POST", body: "{}" })).status, 502);
});

test("a GET the tunnel leaves hanging goes the other way; a POST is never cut short", async () => {
  const socket = pc();
  const signals = [];
  origin = (request, init) => new Promise((resolve, reject) => {
    signals.push(init?.signal ?? null);
    init?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
    if (request.method === "POST") setTimeout(() => resolve(new Response("slow", { status: 200 })), 60);
  });
  TIMING.tunnelWaitMs = 30;
  const pending = panel("/api/status");
  const frame = await nextFrame(socket);
  answer(socket, { t: "head", id: frame.head.id, status: 200, headers: [], end: true },
         bytes("relayed"));
  assert.equal(await (await pending).text(), "relayed");
  const post = await panel("/api/security/briefing", { method: "POST", body: "{}" });
  assert.equal(await post.text(), "slow", "the slower POST was waited for, not repeated");
  assert.equal(signals[1], null);
  assert.equal(socket.sent.length, 1);
});

test("a large request body is refused before anything is sent", async () => {
  const socket = pc();
  const r = await panel("/api/session", { method: "POST", body: "x".repeat(MAX_REQUEST_BODY + 1) });
  assert.equal(r.status, 413);
  assert.equal(tunnelCalls.length, 0);
  assert.equal(socket.sent.length, 0);
});

test("with no PC connected the answer says so", async () => {
  origin = () => new Response("error 1033", { status: 530 });
  const r = await panel("/");
  assert.equal(r.status, 503);
  assert.equal(r.headers.get("x-gorgona-path"), "none");
  assert.match(await r.text(), /offline/);
});

test("a connection silent past the limit counts as gone", async () => {
  origin = () => new Response("error 1033", { status: 530 });
  const socket = pc();
  socket.attachment.at = Date.now() - SILENT_AFTER_MS - 1000;
  assert.equal((await panel("/")).status, 503, "no ping answered lately");
  state.pongs.set(socket, new Date());
  const pending = panel("/");
  const frame = await nextFrame(socket);
  answer(socket, { t: "head", id: frame.head.id, status: 200, headers: [], end: true });
  assert.equal((await pending).status, 200);
});

test("a long answer arrives in pieces and is streamed on", async () => {
  origin = () => new Response("", { status: 530 });
  const socket = pc();
  const pending = panel("/static/app.js");
  const frame = await nextFrame(socket);
  const id = frame.head.id;
  answer(socket, { t: "head", id, status: 200, headers: [["content-type", "text/javascript"]],
                   end: false }, bytes("one,"));
  const r = await pending;
  answer(socket, { t: "body", id, end: false }, bytes("two,"));
  answer(socket, { t: "body", id, end: true }, bytes("three"));
  assert.equal(await r.text(), "one,two,three");
  assert.equal(object.pending.size, 0);
});

test("slow readers share a byte budget and cancellation releases queued chunks", async () => {
  origin = () => new Response(null, {status:530});
  const socket = pc();
  const original = Relay.MAX_QUEUED_BYTES;
  Relay.MAX_QUEUED_BYTES = 10;
  const send = async (index, body) => {
    const pending=panel("/");
    const {head:{id}}=await nextFrame(socket,index);
    answer(socket,{t:"head",id,status:200,headers:[],end:false},bytes(body));
    return [id,await pending];
  };
  try {
    const [first,a]=await send(0,"12345");
    const [second,b]=await send(1,"67890");
    assert.equal(object.queuedBytes,10);
    answer(socket,{t:"body",id:second,end:true},bytes("over"));
    await assert.rejects(b.text());
    assert.equal(object.queuedBytes,5);
    answer(socket,{t:"body",id:first,end:true},bytes("end"));
    assert.ok(object.pending.has(first));
    await a.body.cancel();
    assert.equal(object.queuedBytes,0);
    assert.equal(object.pending.size,0);
    const [last,c]=await send(2,"ok");
    answer(socket,{t:"body",id:last,end:true},bytes("!"));
    assert.equal(await c.text(),"ok!");
    assert.equal(object.queuedBytes,0);
  } finally {
    Relay.MAX_QUEUED_BYTES = original;
    object.webSocketClose(socket,1006,"",false);
  }
});

test("a HEAD answer carries no body", async () => {
  origin = () => new Response(null, { status: 530 });
  const socket = pc();
  const pending = panel("/", { method: "HEAD" });
  const frame = await nextFrame(socket);
  answer(socket, { t: "head", id: frame.head.id, status: 200, headers: [], end: false });
  const r = await pending;
  assert.equal(r.status, 200);
  assert.equal(r.body, null);
});

test("errors: the PC's error, a timeout, a lost connection, an oversized answer", async () => {
  origin = () => new Response("", { status: 530 });
  let socket = pc();
  let pending = panel("/");
  let frame = await nextFrame(socket);
  answer(socket, { t: "err", id: frame.head.id, reason: "ClientConnectorError" });
  assert.equal((await pending).status, 502);

  Relay.HEAD_TIMEOUT_MS = 20;
  pending = panel("/");
  await nextFrame(socket, 1);
  const late = await pending;
  assert.equal(late.status, 504);
  Relay.HEAD_TIMEOUT_MS = 25_000;

  pending = panel("/");
  frame = await nextFrame(socket, 2);
  object.webSocketClose(socket, 1006, "", false);
  assert.equal((await pending).status, 502, "fails at once, not after the timeout");

  socket = pc();
  pending = panel("/");
  frame = await nextFrame(socket);
  answer(socket, { t: "head", id: frame.head.id, status: 200, headers: [], end: false });
  const r = await pending;
  answer(socket, { t: "body", id: frame.head.id, end: false }, new Uint8Array(MAX_RESPONSE_BODY + 1));
  await assert.rejects(r.arrayBuffer(), "an oversized answer is cut, never passed as complete");
});

test("an answer never reaches another request or comes from a replaced connection", async () => {
  origin = () => new Response("", { status: 530 });
  const old = pc();
  const pending = panel("/");
  const frame = await nextFrame(old);
  const current = pc(); // replaces old: its waiting request fails
  assert.equal((await pending).status, 502);

  const next = panel("/");
  const asked = await nextFrame(current);
  assert.notEqual(asked.head.id, frame.head.id);
  answer(old, { t: "head", id: asked.head.id, status: 200, headers: [], end: true }, bytes("old"));
  answer(current, { t: "head", id: "made-up", status: 200, headers: [], end: true });
  assert.equal(object.pending.size, 1, "neither answer was taken");
  answer(current, { t: "head", id: asked.head.id, status: 200, headers: [], end: true },
         bytes("current"));
  assert.equal(await (await next).text(), "current");
});

// -- the wire format ----------------------------------------------------------------------------
test("frames: round trip, and anything malformed is nothing", () => {
  const frame = decodeFrame(encodeFrame({ t: "req", id: "a" }, bytes("body")));
  assert.deepEqual(frame.head, { t: "req", id: "a" });
  assert.equal(new TextDecoder().decode(frame.body), "body");
  const bad = [new Uint8Array(3), encodeFrame({ t: "x" }).subarray(0, 6),
               Uint8Array.of(0, 0, 0, 2, 0x5b, 0x5d), Uint8Array.of(0, 0, 0, 1, 0xff),
               Uint8Array.of(0x7f, 0, 0, 0)];
  for (const data of bad) assert.equal(decodeFrame(data), null);
});

test("headers: what passes each way", () => {
  const out = requestHeaders(new Headers({ host: "x", cookie: "a=1", "cf-ray": "1",
                                           "proxy-authorization": "p", te: "trailers",
                                           "x-gorgona-token": "t" }));
  assert.deepEqual(out, [["cookie", "a=1"], ["x-gorgona-token", "t"]]);
  const back = responseHeaders([["Content-Type", "text/html"], ["x-bad", "a\r\nb"],
                                ["keep-alive", "5"], ["bad name", "v"], "junk", ["n", 1]]);
  assert.deepEqual([...back], [["content-type", "text/html"]]);
});
