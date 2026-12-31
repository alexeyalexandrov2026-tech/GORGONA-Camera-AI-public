// The relay's wire format and limits, shared by the Worker, its Durable Object and the PC
// (src/gorgona/service/relay.py). One binary WebSocket message is one frame:
//
//   4 bytes   length of the head, big-endian
//   head      JSON, UTF-8: {"t": "req" | "head" | "body" | "err", "id": ..., ...}
//   body      the rest of the message, raw bytes, possibly empty
//
// The only text messages are the PC's "ping" and the runtime's "pong".

export const CONNECT_PATH = "/v1/relay/connect";
export const MAX_HEAD = 64 * 1024;
// The panel sends small forms and JSON; its own boundary refuses more than this anyway.
export const MAX_REQUEST_BODY = 64 * 1024;
export const MAX_RESPONSE_BODY = 16 * 1024 * 1024;
export const HEAD_TIMEOUT_MS = 25_000; // the PC must start answering by then
export const BODY_TIMEOUT_MS = 60_000; // and must have finished by then
export const MAX_PENDING = 64;
// The PC pings every 15 s and the runtime answers for us; a connection silent for this long is
// gone, even if no close ever arrived (a sleeping laptop, a dropped Wi-Fi, a VPN switched on).
export const SILENT_AFTER_MS = 45_000;
// Tunables the tests shorten. tunnelWaitMs: when a connector has just vanished (cloudflared
// killed, a VPN switched on), Cloudflare keeps handing requests to its dead connections for a
// while before it answers 530, and they hang. A GET with no answer by then goes the other way;
// the panel answers every GET within a second or two.
export const TIMING = { tunnelWaitMs: 8_000 };

const NAME = /^[!#$%&'*+.^_`|~0-9a-z-]{1,64}$/;
const MAX_HEADERS = 100;
const MAX_HEADER_BYTES = 32 * 1024;
// Hop-by-hop fields, the ones each side sets for itself, and the ones only proxies may write.
// (The PC's tunnel boundary drops cf-* and x-forwarded-* as well.)
const DROP_REQUEST = new Set([
  "host", "connection", "keep-alive", "proxy-connection", "proxy-authorization", "te",
  "trailer", "transfer-encoding", "upgrade", "content-length", "accept-encoding", "expect",
  "forwarded", "cdn-loop", "x-real-ip",
]);
const DROP_RESPONSE = new Set([
  "connection", "keep-alive", "proxy-connection", "te", "trailer", "transfer-encoding",
  "upgrade", "content-length",
]);

export function encodeFrame(head, body = new Uint8Array(0)) {
  const text = new TextEncoder().encode(JSON.stringify(head));
  const bytes = body instanceof Uint8Array ? body : new Uint8Array(body);
  const out = new Uint8Array(4 + text.byteLength + bytes.byteLength);
  new DataView(out.buffer).setUint32(0, text.byteLength);
  out.set(text, 4);
  out.set(bytes, 4 + text.byteLength);
  return out;
}

/** {head, body} or null for anything that is not a well-formed frame. */
export function decodeFrame(data) {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  if (bytes.byteLength < 4) return null;
  const size = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(0);
  if (size > MAX_HEAD || 4 + size > bytes.byteLength) return null;
  let head;
  try {
    head = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(4, 4 + size)));
  } catch {
    return null;
  }
  if (typeof head !== "object" || head === null || Array.isArray(head)) return null;
  return { head, body: bytes.subarray(4 + size) };
}

/** A browser's request headers as [name, value] pairs worth sending to the PC. */
export function requestHeaders(headers) {
  const out = [];
  let size = 0;
  for (const [name, value] of headers) {
    if (DROP_REQUEST.has(name) || name.startsWith("cf-") || name.startsWith("x-forwarded-")
        || !NAME.test(name)) {
      continue;
    }
    size += name.length + value.length;
    if (out.length >= MAX_HEADERS || size > MAX_HEADER_BYTES) break;
    out.push([name, value]);
  }
  return out;
}

/** The PC's answer headers as Headers, without anything a proxy must not pass on. */
export function responseHeaders(pairs) {
  const out = new Headers();
  if (!Array.isArray(pairs)) return out;
  let count = 0;
  for (const pair of pairs) {
    if (!Array.isArray(pair) || pair.length !== 2) continue;
    const [name, value] = pair;
    if (typeof name !== "string" || typeof value !== "string") continue;
    const lower = name.toLowerCase();
    if (DROP_RESPONSE.has(lower) || !NAME.test(lower) || /[\r\n\0]/.test(value)) continue;
    if (++count > MAX_HEADERS) break;
    try {
      out.append(lower, value);
    } catch {
      // a value Headers refuses: dropped, like any other malformed field
    }
  }
  return out;
}

/** The request body, or {tooLarge: true} as soon as it passes the limit. */
export async function readLimited(request, limit) {
  const declared = Number(request.headers.get("content-length") || "0");
  if (declared > limit) return { tooLarge: true };
  const reader = request.body?.getReader();
  if (!reader) return { bytes: new Uint8Array(0) };
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > limit) {
      await reader.cancel();
      return { tooLarge: true };
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let at = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, at);
    at += chunk.byteLength;
  }
  return { bytes };
}
