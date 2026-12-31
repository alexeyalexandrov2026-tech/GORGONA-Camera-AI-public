// GORGONA relay Worker: the house panel over port 443 when the Cloudflare Tunnel cannot connect.
//
//   https://<PUBLIC_HOST>/...          the panel, in front of the tunnel. A request goes through
//                                      the tunnel exactly as it would without this Worker; only
//                                      when Cloudflare answers 530 (the tunnel has no connector)
//                                      does it go over the PC's own connection instead.
//   GET /v1/relay/connect (WebSocket)  that connection: opened by the PC, outward on port 443,
//                                      with its node credential (bearer, on NODE_KEYS).
//
// cloudflared reaches Cloudflare only on port 7844; a VPN with a kill switch or a guest Wi-Fi
// may pass nothing but 443. The PC replays every relayed request against the same loopback
// listener cloudflared uses (TunnelBoundary), under the same host name, so what the panel lets
// through is decided in one place, on the PC: no video, no administration. This Worker keeps
// nothing: no storage and no log of the traffic.

import { parseNodeKeys, sha256Hex } from "../../worker/src/ingest.js";
import {
  BODY_TIMEOUT_MS, CONNECT_PATH, HEAD_TIMEOUT_MS, MAX_PENDING, MAX_REQUEST_BODY,
  MAX_RESPONSE_BODY, SILENT_AFTER_MS, TIMING, decodeFrame, encodeFrame, readLimited,
  requestHeaders, responseHeaders,
} from "./frames.js";

// A byte order mark at the very start (written as a code point: the file stays plain ASCII).
const BOM_AT_START = new RegExp("^" + String.fromCharCode(0xfeff));
const clean = (value) => String(value ?? "").replace(BOM_AT_START, "").trim();

// Cloudflare's answer when the tunnel has no connector (error 1033). Such a request never
// reached the PC, so even a POST may safely take the other way.
const TUNNEL_DOWN = 530;
const SAFE = new Set(["GET", "HEAD"]);
const NO_BODY = new Set([204, 205, 304]);
const OPEN = 1; // WebSocket.OPEN
const OFFLINE = "GORGONA: the home computer "
  + "is not connected right now. "
  + "The house PC is offline; try again in a minute.";

function plain(message, status, extra = {}) {
  return new Response(message + "\n", {
    status,
    headers: {
      "content-type": "text/plain; charset=utf-8",
      "cache-control": "no-store",
      "x-content-type-options": "nosniff",
      ...extra,
    },
  });
}

function relayObject(env) {
  return env.RELAY.get(env.RELAY.idFromName(clean(env.PUBLIC_HOST) || "panel"));
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      if (url.pathname === CONNECT_PATH) return await connect(request, env);
      if (url.hostname === clean(env.PUBLIC_HOST)) return await panel(request, env);
    } catch {
      return plain("internal error", 500);
    }
    return plain("not found", 404);
  },
};

async function connect(request, env) {
  if (request.method !== "GET") return plain("method not allowed", 405, { allow: "GET" });
  if ((request.headers.get("upgrade") || "").toLowerCase() !== "websocket") {
    return plain("websocket expected", 426, { upgrade: "websocket" });
  }
  // Unlike the feed, nothing behind this Worker checks the credential again: without an
  // allowlist nobody may connect.
  const allowed = parseNodeKeys(env.NODE_KEYS);
  if (!allowed.size) return plain("relay not configured", 503);
  const match = /^Bearer ([A-Za-z0-9_-]{32,128})$/.exec(request.headers.get("authorization") || "");
  if (!match || !allowed.has(await sha256Hex(match[1]))) return plain("unauthorized", 401);
  return relayObject(env).fetch("https://relay.internal/connect",
                                { headers: { upgrade: "websocket" } });
}

async function panel(request, env) {
  const method = request.method;
  let body = null;
  if (!SAFE.has(method)) {
    const read = await readLimited(request, MAX_REQUEST_BODY);
    if (read.tooLarge) return plain("request too large", 413);
    body = read.bytes;
  }
  let origin = null;
  if (SAFE.has(method)) {
    // Only the wait for the answer's start is bounded: a long download is never cut.
    const waiting = new AbortController();
    const timer = setTimeout(() => waiting.abort(), TIMING.tunnelWaitMs);
    try {
      origin = await fetch(request, { signal: waiting.signal });
    } catch {
      origin = null; // no answer at all, or none in time
    } finally {
      clearTimeout(timer);
    }
  } else {
    try {
      origin = await fetch(request.url, { method, headers: request.headers, body,
                                          redirect: "manual" });
    } catch {
      origin = null;
    }
  }
  // A 502 or no answer may mean the PC did get the request; only a GET is repeated then.
  const other = origin
    ? origin.status === TUNNEL_DOWN || (SAFE.has(method) && origin.status === 502)
    : SAFE.has(method);
  if (!other) return origin ?? plain("bad gateway", 502);
  await origin?.body?.cancel().catch(() => {});
  const url = new URL(request.url);
  const head = { method, path: url.pathname + url.search, headers: requestHeaders(request.headers) };
  return relayObject(env).fetch("https://relay.internal/relay", {
    method: "POST",
    body: encodeFrame(head, body ?? new Uint8Array(0)),
  });
}

/**
 * One per panel: holds the PC's WebSocket (hibernating between requests) and matches every
 * relayed request to its answer. Nothing is stored; a request in flight lives only in memory.
 */
export class Relay {
  static HEAD_TIMEOUT_MS = HEAD_TIMEOUT_MS;
  static BODY_TIMEOUT_MS = BODY_TIMEOUT_MS;
  static MAX_QUEUED_BYTES = 2 * MAX_RESPONSE_BODY;
  static MAX_QUEUED_CHUNKS = 2048;

  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.pending = new Map();
    this.queuedBytes = 0;
    this.queuedChunks = 0;
    // The PC's keep-alive, answered by the runtime itself without waking this object.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  async fetch(request) {
    const { pathname } = new URL(request.url);
    if (pathname === "/connect") return this.connect(request);
    if (pathname === "/relay") return this.relay(request);
    return plain("not found", 404);
  }

  connect(request) {
    if ((request.headers.get("upgrade") || "").toLowerCase() !== "websocket") {
      return plain("websocket expected", 426);
    }
    const pair = new WebSocketPair();
    this.attach(pair[1]);
    return new Response(null, { status: 101, webSocket: pair[0] });
  }

  /** Take the PC's socket; a new connection (a restart, another network) replaces the old. */
  attach(socket) {
    for (const old of this.ctx.getWebSockets("node")) {
      this.drop(old);
      try {
        old.close(4000, "replaced");
      } catch {
        // already closing
      }
    }
    this.ctx.acceptWebSocket(socket, ["node"]);
    socket.serializeAttachment({ conn: crypto.randomUUID(), at: Date.now() });
  }

  /** The PC's socket if it is open and has pinged lately, else null. */
  node() {
    const now = Date.now();
    for (const ws of [...this.ctx.getWebSockets("node")].reverse()) {
      if (ws.readyState !== OPEN) continue;
      const pinged = this.ctx.getWebSocketAutoResponseTimestamp(ws)?.getTime() ?? 0;
      if (now - Math.max(pinged, ws.deserializeAttachment()?.at ?? 0) < SILENT_AFTER_MS) return ws;
    }
    return null;
  }

  async relay(request) {
    const frame = decodeFrame(await request.arrayBuffer());
    if (!frame) return plain("bad relay request", 400);
    const ws = this.node();
    if (!ws) return plain(OFFLINE, 503, { "retry-after": "30", "x-gorgona-path": "none" });
    if (this.pending.size >= MAX_PENDING) {
      return plain("busy", 503, { "retry-after": "5", "x-gorgona-path": "relay" });
    }
    const { method, path, headers } = frame.head;
    const id = crypto.randomUUID(); // never reused, so a late answer cannot meet a new request
    const conn = ws.deserializeAttachment()?.conn;
    return new Promise((resolve) => {
      const entry = { resolve, conn, method, controller: null, size: 0, timer: null,
                      waiting: false, ended: false, queue: [], buffered: 0 };
      entry.timer = setTimeout(() => this.fail(id, 504), Relay.HEAD_TIMEOUT_MS);
      this.pending.set(id, entry);
      try {
        ws.send(encodeFrame({ t: "req", id, method, path, headers }, frame.body));
      } catch {
        this.fail(id, 502);
      }
    });
  }

  webSocketMessage(ws, message) {
    if (typeof message === "string") return; // the keep-alive, which the runtime answers
    const frame = decodeFrame(message);
    const id = frame?.head.id;
    const entry = typeof id === "string" ? this.pending.get(id) : undefined;
    // An answer to nothing asked, to a request that already timed out, or on a replaced
    // connection is dropped: it is never matched to someone else's request.
    if (!entry || entry.conn !== ws.deserializeAttachment()?.conn) return;
    if (frame.head.t === "head") this.head(id, entry, frame);
    else if (frame.head.t === "body") this.body(id, entry, frame);
    else if (frame.head.t === "err") this.fail(id, 502);
  }

  // With the compatibility date past 2026-04-07 the runtime answers the close frame itself.
  webSocketClose(ws) {
    this.drop(ws);
  }

  webSocketError(ws) {
    this.drop(ws);
  }

  /** Every request still waiting on this connection fails now instead of timing out. */
  drop(ws) {
    const conn = ws.deserializeAttachment()?.conn;
    for (const [id, entry] of this.pending) if (entry.conn === conn) this.fail(id, 502);
  }

  head(id, entry, frame) {
    if (entry.controller) return; // one head per answer
    clearTimeout(entry.timer);
    const { status: code, headers: pairs, end } = frame.head;
    const status = Number.isInteger(code) && code >= 200 && code <= 599 ? code : 502;
    const headers = responseHeaders(pairs);
    headers.set("x-gorgona-path", "relay");
    const init = { status, headers };
    // Compressed on the PC already: the runtime must pass the bytes on as they are.
    if (headers.has("content-encoding")) init.encodeBody = "manual";
    if (entry.method === "HEAD" || NO_BODY.has(status)) {
      this.pending.delete(id);
      entry.resolve(new Response(null, init));
      return;
    }
    if (end === true && !frame.body.byteLength) {
      this.pending.delete(id);
      entry.resolve(new Response(frame.body.slice(), init));
      return;
    }
    // Pull exactly one chunk per consumer request. A slow reader keeps its reservation
    // (and the deadline) until consumption, cancellation or explicit failure.
    const readable = new ReadableStream({
      start: controller => { entry.controller = controller; },
      pull: () => { entry.waiting = true; this.drain(id, entry); },
      cancel: () => this.release(id, entry),
    }, { highWaterMark: 0 });
    entry.resolve(new Response(readable, init));
    entry.timer = setTimeout(() => this.fail(id, 504), Relay.BODY_TIMEOUT_MS);
    this.write(id, entry, frame.body, end === true);
  }

  body(id, entry, frame) {
    if (entry.controller && !entry.ended) this.write(id, entry, frame.body, frame.head.end === true);
  }

  write(id, entry, bytes, end) {
    entry.size += bytes.byteLength;
    if (entry.size > MAX_RESPONSE_BODY ||
        this.queuedBytes + bytes.byteLength > Relay.MAX_QUEUED_BYTES ||
        (bytes.byteLength && this.queuedChunks >= Relay.MAX_QUEUED_CHUNKS)) {
      this.fail(id, 502);
      return;
    }
    if (bytes.byteLength) {
      entry.queue.push(bytes.slice());
      entry.buffered += bytes.byteLength;
      this.queuedBytes += bytes.byteLength;
      this.queuedChunks++;
    }
    entry.ended = end;
    this.drain(id, entry);
  }

  drain(id, entry) {
    if (!this.pending.has(id)) return;
    if (entry.waiting && entry.queue.length) {
      entry.waiting = false;
      const chunk = entry.queue.shift();
      entry.buffered -= chunk.byteLength;
      this.queuedBytes -= chunk.byteLength;
      this.queuedChunks--;
      entry.controller.enqueue(chunk);
    }
    if (entry.ended && !entry.queue.length) {
      this.release(id, entry);
      entry.controller.close();
    }
  }

  release(id, entry) {
    if (!this.pending.delete(id)) return;
    clearTimeout(entry.timer);
    this.queuedBytes -= entry.buffered;
    this.queuedChunks -= entry.queue.length;
    entry.queue.length = 0;
  }

  fail(id, status) {
    const entry = this.pending.get(id);
    if (!entry) return;
    this.release(id, entry);
    if (entry.controller) {
      // Mid-answer: the browser sees a broken download, never a truncated "success".
      entry.controller.error(new Error("relay interrupted"));
      return;
    }
    const message = status === 504 ? "the house PC did not answer in time"
      : "the house PC could not answer";
    entry.resolve(plain(message, status, { "x-gorgona-path": "relay" }));
  }
}
