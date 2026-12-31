// Short-lived mailbox for an encrypted PushSubscription. No account or device database.
const empty = status => new Response(null, { status, headers: { "Cache-Control": "no-store" } });
const ttl = 300_000;
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const match = /^\/v1\/([a-f0-9]{64})$/.exec(url.pathname);
    if (!match || url.search) return empty(404);
    if (!["GET", "POST"].includes(request.method)) return empty(405);
    if (request.method === "POST") {
      if (request.headers.get("origin") !== url.origin) return empty(403);
      if (request.headers.get("content-type") !== "application/octet-stream") return empty(415);
      const length = Number(request.headers.get("content-length"));
      if (!Number.isInteger(length) || length < 128 || length > 8192) return empty(413);
    }
    const key = request.headers.get("CF-Connecting-IP") || "unknown";
    if (!(await env.LIMIT.limit({key})).success) return empty(429);
    return env.PACKETS.get(env.PACKETS.idFromName(match[1])).fetch(request);
  }
};

export class Packet {
  constructor(ctx) { this.ctx = ctx; }
  async fetch(request) {
    const bytes = request.method === "POST" ? await request.arrayBuffer() : null;
    if (bytes && (bytes.byteLength < 128 || bytes.byteLength > 8192)) return empty(413);
    return this.ctx.blockConcurrencyWhile(async () => {
      const storage = this.ctx.storage;
      const packet = await storage.get("packet");
      if (bytes) {
        if (packet) return empty(409);
        const expires = Date.now() + ttl;
        await storage.setAlarm(expires);
        await storage.put("packet", {bytes, expires});
        return empty(201);
      }
      if (!packet || packet.expires <= Date.now()) return empty(204);
      return new Response(packet.bytes, {headers: {
        "Content-Type":"application/octet-stream", "Cache-Control":"no-store",
        "X-Content-Type-Options":"nosniff", "Content-Security-Policy":"default-src 'none'"
      }});
    });
  }
  async alarm() { await this.ctx.storage.deleteAll(); }
}
