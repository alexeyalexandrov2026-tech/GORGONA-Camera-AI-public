// Encrypted pairing mailbox. Retain only role verifiers for activated viewers.
const empty = status => new Response(null, { status, headers: { "Cache-Control": "no-store" } });
const ttl = 300_000;
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const channel = /^\/live\/(pc|phone)\/([a-f0-9]{64})$/.exec(url.pathname);
    if (channel && !url.search) {
      if (request.method !== "GET" || request.headers.get("Upgrade")?.toLowerCase() !== "websocket")
        return empty(426);
      const from = request.headers.get("Origin");
      if (channel[1] === "phone" ? from !== url.origin : from !== null) return empty(403);
      const ip = request.headers.get("CF-Connecting-IP") || "unknown";
      if (!(await env.LIMIT.limit({key:"live:"+ip})).success) return empty(429);
      return env.PACKETS.get(env.PACKETS.idFromName(channel[2])).fetch(request);
    }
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
  // Hibernating, memory-only rendezvous. No proxy to arbitrary hosts or dashboard.
  async join(role,token) {
    if (!/^[0-9a-f]{64}$/.test(token || "")) return empty(403);
    const hash = await crypto.subtle.digest("SHA-256",new TextEncoder().encode(token));
    const verifier = Array.from(new Uint8Array(hash),v=>v.toString(16).padStart(2,"0")).join("");
    const grant = await this.ctx.storage.get("access");
    if (!grant || grant[role] !== verifier || grant.expires <= Date.now()) return empty(403);
    const day = 86400000;
    if (role === "pc" && grant.expires < Date.now()+89*day) {
      grant.expires = Date.now()+90*day;
      await this.ctx.storage.put("access",grant);
    }
    const phone = role === "phone";
    if (phone && !this.peer("pc")) return empty(503);
    const previous = this.peer(role);
    if (previous) previous.close(4001, "Replaced");
    const [client, server] = Object.values(new WebSocketPair());
    this.ctx.acceptWebSocket(server, [role]);
    server.serializeAttachment({role, opened:Date.now(), since:Date.now(), count:0, pending:false});
    return new Response(null, {status:101, webSocket:client,headers:{"Sec-WebSocket-Protocol":token}});
  }
  peer(role) {
    return this.ctx.getWebSockets(role).find(s => s.readyState === 1);
  }
  webSocketMessage(ws, data) {
    const state = ws.deserializeAttachment();
    const fromPhone = state.role === "phone";
    const now = Date.now();
    if (fromPhone && now-state.opened>1800000) { ws.close(4003,"Session ended"); return; }
    if (now - state.since >= 1000) { state.count=0; state.since=now; }
    if (!(data instanceof ArrayBuffer) || ++state.count > 10 ||
        (fromPhone ? !(data.byteLength === 1 && new Uint8Array(data)[0] === 63 ||
            data.byteLength >= 28 && data.byteLength <= 540) :
          data.byteLength < 16 || data.byteLength > 262200)) {
      ws.close(1008, "Limits"); return;
    }
    const peer = this.peer(fromPhone ? "pc" : "phone");
    if (!peer || this.peer(state.role) !== ws) return;
    // Only one outstanding request. A slow or closed phone cannot accumulate frames.
    if (fromPhone) {
      if (state.pending) { ws.close(1008, "Busy"); return; }
      state.pending=true;
    } else {
      const receiver = peer.deserializeAttachment();
      if (!receiver.pending) return;
      receiver.pending=false;
      peer.serializeAttachment(receiver);
    }
    ws.serializeAttachment(state);
    peer.send(data);
  }
  webSocketClose(ws) {
    if (ws.deserializeAttachment()?.role === "pc" && !this.peer("pc"))
      this.peer("phone")?.close(4002, "Disconnected");
  }
  webSocketError(ws) { this.webSocketClose(ws); }
  async fetch(request) {
    const path = new URL(request.url).pathname;
    if (path.startsWith("/live/")) return this.join(path.split("/")[2],request.headers.get("Sec-WebSocket-Protocol"));
    const bytes = request.method === "POST" ? await request.arrayBuffer() : null;
    if (bytes && (bytes.byteLength < 128 || bytes.byteLength > 8192)) return empty(413);
    return this.ctx.blockConcurrencyWhile(async () => {
      const storage = this.ctx.storage;
      const packet = await storage.get("packet");
      if (bytes) {
        if (packet || await storage.get("access")) return empty(409);
        const proof = request.headers.get("X-Live");
        if (proof !== null && !/^[a-f0-9]{128}$/.test(proof)) return empty(400);
        const expires = Date.now() + ttl;
        await storage.setAlarm(expires);
        if (proof) await storage.put("access",{pc:proof.slice(0,64),phone:proof.slice(64),expires});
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
  async alarm() {
    const store = this.ctx.storage;
    const grant = await store.get("access");
    if (!grant || grant.expires <= Date.now()) return store.deleteAll();
    await store.delete("packet");
    await store.setAlarm(grant.expires);
  }
}
