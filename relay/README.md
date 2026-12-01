# Relay for hosts with a closed port

Some hosts cannot open a port: the router has no UPnP, or the internet provider shares one address among many homes (CGNAT). This relay lets them host anyway. The host's server connects out to the relay, joiners connect out to the relay, and the relay passes bytes between them. Nobody needs an open port.

It is a Cloudflare Worker with one Durable Object per room. It runs on the free Workers plan.

## How it works

- `host.py --relay URL` (the launcher's Relay box) connects to `URL/v1/room/<room>?role=host&token=...`. The host gets a relay invite code. Its address is in `240.0.0.0/4`, a reserved range that is never a real host, so the code says "use the relay" without a new code format.
- The room is named by a SHA-256 of the code's random bits and the room key. The relay never sees the code itself.
- The first host to use a room stores a hash of its secret token. Only that host can come back to the room, until it has been unused for 7 days.
- A joiner's launcher runs `relay_tunnel.py join`, which listens on `127.0.0.1:48764`. The game connects there. The tunnel connects to `URL/v1/room/<room>?role=join`.
- The relay tells the host about each joiner. Nothing from a joiner passes until the host accepts it. The host accepts up to its player cap.
- The relay only passes bytes between a room's joiners and that room's host. It never opens a connection of its own, so it cannot be used to reach other sites.
- Limits per socket: 64 KiB per message, 1,500 messages and 4 MiB per 10 seconds for a joiner (a host gets that times its number of joiners). A socket over a limit is closed. A room takes 16 joiners at most.
- It uses the WebSocket Hibernation API: a room with no traffic costs nothing, and the tunnels' keepalive `ping` is answered without waking the room.

## Test it on this PC

```
cd relay
npm install
npm test               # starts wrangler dev (the real Workers runtime) and runs test/relay.test.mjs
npx wrangler dev       # serves the relay at http://127.0.0.1:8787
```

`server/test_relay_tunnel.py` also runs the Python tunnel through `wrangler dev` when `relay/node_modules` exists.

## Deploy it

You need Node.js 20 or newer and a free Cloudflare account.

1. `cd relay`, then `npm install`.
2. `npx wrangler login`. A browser opens. Sign in to Cloudflare and allow Wrangler.
3. `npx wrangler deploy`. On the first deploy Wrangler asks for a workers.dev subdomain if the account has none. It prints the relay's address, for example `https://egolf-relay.<subdomain>.workers.dev`.
4. Check it: open `https://egolf-relay.<subdomain>.workers.dev/health` in a browser. It should say "Everybody's Golf PC relay".
5. Give players the address. Hosts and joiners paste it into the Relay box on the launcher's Online tab, or set `relay_url=` in `data\launcher.ini`. Hosts without the launcher use `host.py --relay URL`.
6. To make it the default for everyone, set it as the default of `relay_url` in the launcher (`launcher_gui/main.cpp`, `relay_url()`) in the next release.

Watch usage in the Cloudflare dashboard under Workers & Pages, egolf-relay, Metrics. To stop the relay, run `npx wrangler delete` or turn the Worker off in the dashboard. Direct and VPN play keep working without it.

## What the free plan carries

Checked on 2026-11-30 against the [Durable Objects pricing page](https://developers.cloudflare.com/durable-objects/platform/pricing/):

- The Workers Free plan gives 100,000 Durable Object requests a day. Each new WebSocket connection is one request. Incoming WebSocket messages count 20 to 1 (20 messages are 1 request). Outgoing messages are free.
- 13,000 GB-s of duration a day. A room that is waiting between messages and can hibernate is not billed for duration.
- Only SQLite-backed Durable Objects are on the free plan (`new_sqlite_classes` in `wrangler.toml`).
- When a limit runs out, further requests fail until the daily reset at 00:00 UTC. Relay games stop working until then; direct and VPN games are not affected.

The measured message rate and the player-hours it allows are in `docs/multiplayer.md` under "Relay capacity".
