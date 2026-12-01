// Runs the relay in the real Workers runtime (wrangler dev, workerd) and talks to it over WebSockets.
// npm test
import { spawn, execFileSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { createHash, randomBytes } from "node:crypto";
import { test, before, after } from "node:test";
import http from "node:http";
import assert from "node:assert/strict";

const here = dirname(dirname(fileURLToPath(import.meta.url)));
const port = 8800 + Math.floor(Math.random() * 500);
const base = `ws://127.0.0.1:${port}`;
let child;
let state;

before(async () => {
  state = mkdtempSync(join(tmpdir(), "egolf-relay-"));
  child = spawn(process.execPath, [join(here, "node_modules", "wrangler", "bin", "wrangler.js"), "dev",
    "--port", String(port), "--ip", "127.0.0.1", "--persist-to", state, "--show-interactive-dev-session=false"],
  { cwd: here, env: { ...process.env, WRANGLER_SEND_METRICS: "false", CI: "1" }, stdio: ["ignore", "pipe", "pipe"] });
  let log = "";
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("wrangler dev did not start:\n" + log)), 60_000);
    const look = (chunk) => {
      log += chunk;
      if (log.includes("Ready on")) { clearTimeout(timer); resolve(); }
    };
    child.stdout.on("data", look);
    child.stderr.on("data", look);
    child.on("exit", (code) => reject(new Error(`wrangler dev exited (${code}):\n${log}`)));
  });
});

after(() => {
  if (child?.pid) {
    try {
      if (process.platform === "win32") execFileSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore" });
      else process.kill(-child.pid);
    } catch { /* already gone */ }
  }
  try { rmSync(state, { recursive: true, force: true }); } catch { /* workerd may still hold files */ }
});

const roomId = () => createHash("sha256").update(randomBytes(16)).digest("hex");
const token = () => randomBytes(32).toString("hex");
const client = () => randomBytes(8).toString("hex");

// A socket with a queue of received messages and its close event.
function open(url) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url);
    ws.binaryType = "arraybuffer";
    ws.inbox = [];
    ws.waiters = [];
    ws.closed = new Promise((done) => ws.addEventListener("close", (e) => done({ code: e.code, reason: e.reason })));
    ws.addEventListener("message", (e) => {
      const waiter = ws.waiters.shift();
      if (waiter) waiter(e.data); else ws.inbox.push(e.data);
    });
    ws.addEventListener("open", () => resolve(ws));
    ws.addEventListener("error", () => reject(new Error(`cannot open ${url}`)));
  });
}
function next(ws, ms = 3000) {
  if (ws.inbox.length) return Promise.resolve(ws.inbox.shift());
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("no message")), ms);
    ws.waiters.push((data) => { clearTimeout(timer); resolve(data); });
  });
}
// The HTTP status of a WebSocket handshake (101 when it opens).
function status(url) {
  return new Promise((resolve, reject) => {
    const request = http.get(url.replace("ws://", "http://"), {
      headers: { Connection: "Upgrade", Upgrade: "websocket", "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": randomBytes(16).toString("base64") },
    });
    request.on("upgrade", (response, socket) => { socket.destroy(); resolve(101); });
    request.on("response", (response) => { response.resume(); resolve(response.statusCode); });
    request.on("error", reject);
  });
}
async function hostAndPeer(room = roomId()) {
  const host = await open(`${base}/v1/room/${room}?role=host&token=${token()}`);
  const peer = await open(`${base}/v1/room/${room}?role=join&client=${client()}`);
  const join = JSON.parse(await next(host));
  assert.equal(join.t, "join");
  host.send(JSON.stringify({ t: "accept", peer: join.peer }));
  assert.deepEqual(JSON.parse(await next(peer)), { t: "ready" });
  return { room, host, peer, id: join.peer };
}

test("health page and bad routes", async () => {
  const health = await fetch(`http://127.0.0.1:${port}/health`);
  assert.equal(health.status, 200);
  assert.equal((await fetch(`http://127.0.0.1:${port}/v1/room/abc`)).status, 404);
  assert.equal((await fetch(`http://127.0.0.1:${port}/v1/room/${roomId()}?role=join&client=${client()}`)).status, 426);
  assert.equal(await status(`${base}/v1/room/${roomId()}?role=host&token=short`), 400);
  assert.equal(await status(`${base}/v1/room/${roomId()}?role=spy`), 400);
});

test("a joiner cannot enter a room with no host", async () => {
  assert.equal(await status(`${base}/v1/room/${roomId()}?role=join&client=${client()}`), 404);
});

test("only the first host's token can host the room again", async () => {
  const room = roomId();
  const mine = token();
  const host = await open(`${base}/v1/room/${room}?role=host&token=${mine}`);
  assert.equal(await status(`${base}/v1/room/${room}?role=host&token=${token()}`), 403);
  host.close();
  await host.closed;
  // Still claimed after the host leaves (until a week of no host).
  assert.equal(await status(`${base}/v1/room/${room}?role=host&token=${token()}`), 403);
  const again = await open(`${base}/v1/room/${room}?role=host&token=${mine}`);
  again.close();
});

test("bytes pass both ways with the peer number added and removed", async () => {
  const { host, peer, id } = await hostAndPeer();
  peer.send(new Uint8Array([1, 2, 3]));
  const got = new Uint8Array(await next(host));
  assert.deepEqual([...got], [id >> 8, id & 255, 1, 2, 3]);
  host.send(new Uint8Array([id >> 8, id & 255, 9, 8]));
  assert.deepEqual([...new Uint8Array(await next(peer))], [9, 8]);
  // A message for a peer that does not exist goes nowhere.
  host.send(new Uint8Array([0, 99, 7]));
  peer.send(new Uint8Array([4]));
  assert.deepEqual([...new Uint8Array(await next(host))], [id >> 8, id & 255, 4]);
  host.close();
  peer.close();
});

test("nothing from a joiner passes before the host accepts it", async () => {
  const room = roomId();
  const host = await open(`${base}/v1/room/${room}?role=host&token=${token()}`);
  const peer = await open(`${base}/v1/room/${room}?role=join&client=${client()}`);
  const join = JSON.parse(await next(host));
  peer.send(new Uint8Array([5, 5]));
  host.send(JSON.stringify({ t: "accept", peer: join.peer }));
  await next(peer); // ready
  peer.send(new Uint8Array([6]));
  assert.deepEqual([...new Uint8Array(await next(host))], [join.peer >> 8, join.peer & 255, 6]);
  host.close();
});

test("the host can turn a joiner away", async () => {
  const room = roomId();
  const host = await open(`${base}/v1/room/${room}?role=host&token=${token()}`);
  const peer = await open(`${base}/v1/room/${room}?role=join&client=${client()}`);
  const join = JSON.parse(await next(host));
  host.send(JSON.stringify({ t: "reject", peer: join.peer, why: "The game is full." }));
  const closed = await peer.closed;
  assert.equal(closed.code, 4003);
  assert.equal(closed.reason, "The game is full.");
  host.close();
});

test("a joiner cannot pose as the host or reach another joiner", async () => {
  const { host, peer, id, room } = await hostAndPeer();
  const other = await open(`${base}/v1/room/${room}?role=join&client=${client()}`);
  const join = JSON.parse(await next(host));
  host.send(JSON.stringify({ t: "accept", peer: join.peer }));
  await next(other);
  // A joiner's text (say a fake accept) and its bytes go only to the host, never to the other joiner.
  peer.send(JSON.stringify({ t: "accept", peer: join.peer }));
  peer.send(new Uint8Array([join.peer >> 8, join.peer & 255, 1]));
  const atHost = new Uint8Array(await next(host));
  assert.deepEqual([...atHost], [id >> 8, id & 255, join.peer >> 8, join.peer & 255, 1]);
  await assert.rejects(next(other, 500));
  host.close();
});

test("leaving: the host hears of it, and a host that leaves closes every joiner", async () => {
  const { host, peer, id, room } = await hostAndPeer();
  const other = await open(`${base}/v1/room/${room}?role=join&client=${client()}`);
  JSON.parse(await next(host));
  peer.close();
  assert.deepEqual(JSON.parse(await next(host)), { t: "leave", peer: id });
  host.close();
  const closed = await other.closed;
  assert.equal(closed.code, 4001);
});

test("oversized messages close the socket", async () => {
  const { host, peer } = await hostAndPeer();
  peer.send(new Uint8Array(64 * 1024 + 1));
  assert.equal((await peer.closed).code, 4009);
  host.close();
});

test("a joiner over the message rate is cut off", async () => {
  const { host, peer } = await hostAndPeer();
  for (let i = 0; i < 1600; i += 1) peer.send(new Uint8Array([1]));
  assert.equal((await peer.closed).code, 4008);
  host.close();
});

test("ping is answered without the room", async () => {
  const { host, peer } = await hostAndPeer();
  peer.send("ping");
  assert.equal(await next(peer), "pong");
  host.close();
});

test("a full room turns new joiners away", async () => {
  const room = roomId();
  const host = await open(`${base}/v1/room/${room}?role=host&token=${token()}`);
  const peers = [];
  for (let i = 0; i < 16; i += 1) peers.push(await open(`${base}/v1/room/${room}?role=join&client=${client()}`));
  assert.equal(await status(`${base}/v1/room/${room}?role=join&client=${client()}`), 429);
  host.close();
});
