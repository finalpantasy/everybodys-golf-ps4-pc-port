// Everybody's Golf PC relay: carries a host's game server to joiners when the host cannot open a port.
//
// GET /v1/room/<64 hex>?role=host&token=<64 hex>   the host's tunnel (host.py --relay)
// GET /v1/room/<64 hex>?role=join&client=<16 hex>  a joiner's tunnel (relay_tunnel.py join)
//
// Each room is one Durable Object, named by the room id: a SHA-256 of the relay invite code's
// random bits and room key, so the relay never sees a code. The first host to connect stores a
// hash of its token; only that host can come back, and only the connected host can accept
// joiners. Joiners' binary messages go to the host with the joiner's 2-byte peer number in front;
// the host's messages start with the peer number they are for. The relay never opens connections
// of its own, so it cannot be used to reach anything but a room's host, and every socket has a
// message size and rate limit. The room uses the WebSocket Hibernation API, so an idle room costs
// nothing, and "ping" texts are answered by the runtime without waking the room.

export const LIMITS = {
  maxMessage: 64 * 1024,      // bytes per message
  maxPeers: 16,               // joiners per room
  windowMs: 10_000,           // rate window
  peerMessages: 1500,         // messages per window from one joiner (150 a second)
  peerBytes: 4 * 1024 * 1024, // bytes per window from one joiner
  claimIdleMs: 7 * 24 * 3600 * 1000, // a room with no host for this long can be claimed again
};

const ROOM = /^\/v1\/room\/([0-9a-f]{64})$/;
const HEX = (n) => new RegExp(`^[0-9a-f]{${n}}$`);

async function sha256(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/" || url.pathname === "/health") {
      return new Response("Everybody's Golf PC relay\n", { headers: { "content-type": "text/plain" } });
    }
    const match = ROOM.exec(url.pathname);
    if (!match) return new Response("Not found\n", { status: 404 });
    if (request.headers.get("Upgrade")?.toLowerCase() !== "websocket") {
      return new Response("This address takes WebSocket connections only.\n", { status: 426 });
    }
    const role = url.searchParams.get("role");
    if (role === "host" && !HEX(64).test(url.searchParams.get("token") ?? "")) {
      return new Response("Bad host token\n", { status: 400 });
    }
    if (role === "join" && !HEX(16).test(url.searchParams.get("client") ?? "")) {
      return new Response("Bad client id\n", { status: 400 });
    }
    if (role !== "host" && role !== "join") return new Response("Bad role\n", { status: 400 });
    const stub = env.ROOMS.get(env.ROOMS.idFromName(match[1]));
    return stub.fetch(request);
  },
};

export class Room {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.rates = new Map(); // socket -> {start, messages, bytes}; lost on hibernation, which is fine
    // Keepalive texts never wake the room or count as its work.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  host(except = null) {
    return this.ctx.getWebSockets("host").find((h) => h !== except && h.readyState === 1) ?? null;
  }

  peers() {
    return this.ctx.getWebSockets("peer");
  }

  peer(id) {
    return this.ctx.getWebSockets(`peer:${id}`)[0] ?? null;
  }

  async fetch(request) {
    const url = new URL(request.url);
    const role = url.searchParams.get("role");
    const pair = new WebSocketPair();
    const [client, server] = Object.values(pair);
    if (role === "host") {
      const tokenHash = await sha256(url.searchParams.get("token"));
      const stored = await this.ctx.storage.get("host");
      const now = Date.now();
      if (stored && stored.tokenHash !== tokenHash) {
        const busy = this.host() !== null || now - stored.seen < LIMITS.claimIdleMs;
        if (busy) return new Response("This room belongs to another host.\n", { status: 403 });
      }
      // A host that reconnects replaces its old connection.
      for (const old of this.ctx.getWebSockets("host")) old.close(4000, "replaced by a new host connection");
      for (const peer of this.peers()) peer.close(4001, "the host reconnected");
      await this.ctx.storage.put("host", { tokenHash, seen: now });
      this.ctx.acceptWebSocket(server, ["host"]);
      server.serializeAttachment({ role: "host" });
    } else {
      const host = this.host();
      if (!host) return new Response("No host is in this room.\n", { status: 404 });
      const peers = this.peers();
      if (peers.length >= LIMITS.maxPeers) return new Response("The room is full.\n", { status: 429 });
      const used = new Set(peers.map((p) => p.deserializeAttachment()?.peer));
      let id = 1;
      while (used.has(id)) id += 1;
      this.ctx.acceptWebSocket(server, ["peer", `peer:${id}`]);
      server.serializeAttachment({ role: "peer", peer: id, accepted: false });
      host.send(JSON.stringify({ t: "join", peer: id, client: url.searchParams.get("client") }));
    }
    return new Response(null, { status: 101, webSocket: client });
  }

  // True when the socket stays under its rate; else it is closed.
  allowed(ws, size) {
    const now = Date.now();
    let rate = this.rates.get(ws);
    if (!rate || now - rate.start > LIMITS.windowMs) {
      rate = { start: now, messages: 0, bytes: 0 };
      this.rates.set(ws, rate);
    }
    rate.messages += 1;
    rate.bytes += size;
    const scale = ws.deserializeAttachment()?.role === "host" ? Math.max(1, this.peers().length) : 1;
    if (rate.messages > LIMITS.peerMessages * scale + 50 || rate.bytes > LIMITS.peerBytes * scale) {
      ws.close(4008, "rate limit");
      return false;
    }
    return true;
  }

  async webSocketMessage(ws, message) {
    const size = typeof message === "string" ? message.length : message.byteLength;
    if (size > LIMITS.maxMessage) {
      ws.close(4009, "message too large");
      return;
    }
    if (!this.allowed(ws, size)) return;
    const me = ws.deserializeAttachment() ?? {};
    if (me.role === "host") {
      if (typeof message === "string") return this.hostControl(message);
      if (size < 2) return;
      const bytes = new Uint8Array(message);
      const target = this.peer((bytes[0] << 8) | bytes[1]);
      if (target?.deserializeAttachment()?.accepted) target.send(bytes.subarray(2));
      return;
    }
    if (typeof message === "string" || !me.accepted) return; // nothing passes before the host accepts
    const host = this.host();
    if (!host) {
      ws.close(4001, "the host left");
      return;
    }
    const out = new Uint8Array(size + 2);
    out[0] = me.peer >> 8;
    out[1] = me.peer & 255;
    out.set(new Uint8Array(message), 2);
    host.send(out);
  }

  hostControl(text) {
    let message;
    try {
      message = JSON.parse(text);
    } catch {
      return;
    }
    const peer = Number.isInteger(message?.peer) ? this.peer(message.peer) : null;
    if (!peer) return;
    if (message.t === "accept") {
      peer.serializeAttachment({ ...peer.deserializeAttachment(), accepted: true });
      peer.send(JSON.stringify({ t: "ready" }));
    } else if (message.t === "reject") {
      peer.close(4003, String(message.why ?? "the host refused").slice(0, 100));
    }
  }

  async webSocketClose(ws, code) {
    this.rates.delete(ws);
    const me = ws.deserializeAttachment() ?? {};
    if (me.role === "host") {
      if (this.host(ws)) return; // an old connection the host already replaced
      for (const peer of this.peers()) peer.close(4001, "the host left");
      const stored = await this.ctx.storage.get("host");
      if (stored) await this.ctx.storage.put("host", { ...stored, seen: Date.now() });
    } else if (me.role === "peer") {
      this.host()?.send(JSON.stringify({ t: "leave", peer: me.peer }));
    }
    try {
      ws.close(code === 1005 || code === 1006 ? 1000 : code, "closing");
    } catch {
      // already closed
    }
  }

  async webSocketError(ws) {
    await this.webSocketClose(ws, 1011);
  }
}
