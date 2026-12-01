"""TCP over a WebSocket relay, for hosts whose router cannot open a port.

    python -I relay_tunnel.py join --relay URL --code CODE [--listen 127.0.0.1:48764]

The host (host.py --relay URL) connects out to the relay (relay/ in this repository, a
Cloudflare Worker) and forwards each joiner's connections to its own server. A joiner's tunnel
listens on this PC's loopback, and the game connects there. Neither side needs an open port.

Relay invite codes look like any other code, but their address is in 240.0.0.0/4 (reserved, never
a real host): the address and port bits are random and, with the room key, name the relay room
(SHA-256 of all three). Older launchers read such a code as an unreachable address.

Messages between the two tunnel ends are binary WebSocket messages holding one or more frames:
stream (2 bytes), type (1 byte: 1 open, 2 data, 3 close), length (2 bytes), data. The relay puts
the joiner's 2-byte peer number in front of what it passes to the host, and the host puts it in
front of what it sends back. Frames waiting at the same moment go out in one message.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from ipaddress import IPv4Address
from pathlib import Path
import queue
import secrets
import socket
import struct
import sys
import threading
import time
from urllib.parse import quote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import invite  # noqa: E402
from wsclient import Closed, WebSocket  # noqa: E402

OPEN, DATA, CLOSE = 1, 2, 3
HEADER = struct.Struct("!HBH")
MAX_CHUNK = 16384          # data bytes per frame
MAX_MESSAGE = 60000        # bytes per WebSocket message (the relay refuses more than 64 KiB)
RELAY_NET = int(IPv4Address("240.0.0.0"))
KEEPALIVE = 30             # seconds between "ping" texts (the relay answers without waking up)
STATS = 60                 # seconds between "relay stats" log lines
RETRY = 5                  # seconds a joiner waits after a failed relay connection before trying again
MAX_PEERS = 16


# ---- relay codes ----

def is_relay_code(code: str) -> bool:
    decoded = invite.decode(code)
    return bool(decoded) and is_relay_address(decoded[0])


def is_relay_address(address: str) -> bool:
    value = int(IPv4Address(address))
    return value >> 28 == 0xF and value != 0xFFFFFFFF


def new_relay_code(key: int) -> str:
    """A relay code for this room key: random address bits in 240.0.0.0/4 and a random port."""
    while True:
        address = str(IPv4Address(RELAY_NET | secrets.randbits(28)))
        if is_relay_address(address):
            return invite.encode(address, secrets.randbelow(65535) + 1, key)


def room_id(code: str) -> str:
    decoded = invite.decode(code)
    if not decoded or not is_relay_address(decoded[0]):
        raise ValueError("not a relay invite code")
    address, port, key = decoded
    return hashlib.sha256(f"egolf-relay-v1:{address}:{port}:{key:07x}".encode("ascii")).hexdigest()


def relay_base(url: str) -> str:
    """The ws:// or wss:// form of the relay address (http:// and https:// are accepted too)."""
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(parts.scheme)
    if not scheme or not parts.hostname or parts.query or parts.fragment:
        raise ValueError(f"not a relay address: {url!r}")
    return f"{scheme}://{parts.netloc}{parts.path}"


def room_url(relay: str, code: str, **query: str) -> str:
    return f"{relay_base(relay)}/v1/room/{room_id(code)}?" + "&".join(f"{k}={quote(v)}" for k, v in query.items())


def load_relay_room(state: Path, key: int) -> tuple[str, str]:
    """(relay code, host token) kept in <state>/relay-room.txt, so the code survives restarts.
    A new room key (a new room-key.txt) gets a new code."""
    path = state / "relay-room.txt"
    try:
        code, token = path.read_text(encoding="ascii").split()
        decoded = invite.decode(code)
        if decoded and decoded[2] == key and is_relay_address(decoded[0]) and len(token) == 64:
            return code, token
    except (OSError, ValueError):
        pass
    code, token = new_relay_code(key), secrets.token_hex(32)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(f"{code} {token}\n", encoding="ascii")
    os.replace(temporary, path)
    return code, token


# ---- framing ----

def pack(stream: int, kind: int, data: bytes = b"") -> bytes:
    return HEADER.pack(stream, kind, len(data)) + data


def unpack(message: bytes) -> list[tuple[int, int, bytes]]:
    """The frames in one message; ValueError when it is cut short."""
    frames, offset = [], 0
    while offset < len(message):
        if offset + HEADER.size > len(message):
            raise ValueError("frame header cut short")
        stream, kind, size = HEADER.unpack_from(message, offset)
        offset += HEADER.size
        if offset + size > len(message) or kind not in (OPEN, DATA, CLOSE):
            raise ValueError("bad frame")
        frames.append((stream, kind, message[offset:offset + size]))
        offset += size
    return frames


class Counter:
    """Messages sent and received, for the "relay stats" log line (the relay's cost is per message)."""

    def __init__(self):
        self.sent = self.received = 0
        self.lock = threading.Lock()

    def add(self, sent: int = 0, received: int = 0):
        with self.lock:
            self.sent += sent
            self.received += received

    def take(self) -> tuple[int, int]:
        with self.lock:
            out, self.sent, self.received = (self.sent, self.received), 0, 0
            return out


def log_stats(counter: Counter, stopping: threading.Event, log, interval: float = STATS):
    while not stopping.wait(interval):
        sent, received = counter.take()
        if sent or received:
            log(f"relay stats {interval:.0f}s: sent {sent} messages, received {received}", flush=True)


class Coalescer:
    """Collects frames from many threads and sends each batch as one WebSocket message.

    A sender thread takes the first waiting frame, waits `linger` seconds for more, then sends
    everything waiting (up to MAX_MESSAGE bytes) at once. `prefix` goes in front of each message."""

    def __init__(self, send, linger: float = 0.002, counter: Counter | None = None):
        self.send, self.linger, self.counter = send, linger, counter
        self.waiting: queue.Queue = queue.Queue()
        self.messages = 0
        self.thread = threading.Thread(target=self.run, name="coalescer", daemon=True)
        self.thread.start()

    def put(self, prefix: bytes, frame: bytes):
        self.waiting.put((prefix, frame))

    def stop(self):
        self.waiting.put(None)

    def run(self):
        held = None
        while True:
            item = held or self.waiting.get()
            held = None
            if item is None:
                return
            if self.linger:
                time.sleep(self.linger)
            prefix, first = item
            batch = [first]
            size = len(prefix) + len(first)
            while True:
                try:
                    more = self.waiting.get_nowait()
                except queue.Empty:
                    break
                if more is None or more[0] != prefix or size + len(more[1]) > MAX_MESSAGE:
                    held = more
                    break
                batch.append(more[1])
                size += len(more[1])
            try:
                self.send(prefix + b"".join(batch))
                self.messages += 1
                if self.counter is not None:
                    self.counter.add(sent=1)
            except OSError:
                pass
            if held is None and not self.waiting.empty():
                continue


def pump(sock: socket.socket, stream: int, out, prefix: bytes = b"", on_end=None):
    """Reads one local connection and queues its bytes as DATA frames, then a CLOSE."""
    try:
        while True:
            data = sock.recv(MAX_CHUNK)
            if not data:
                break
            out.put(prefix, pack(stream, DATA, data))
    except OSError:
        pass
    out.put(prefix, pack(stream, CLOSE))
    if on_end:
        on_end(stream)


def close_quietly(sock: socket.socket):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


# ---- the host side ----

class RelayHost:
    """host.py --relay: keeps a host connection to the relay room and forwards joiners' streams
    to the local server at target. Each joiner gets its own loopback source address
    (127.77.x.y), so the server tells players apart as it does by internet address."""

    def __init__(self, relay: str, code: str, token: str, target: tuple[str, int], *,
                 max_peers: int = MAX_PEERS, on_status=None, log=print):
        self.url = room_url(relay, code, role="host", token=token)
        self.code, self.target, self.max_peers = code, target, max_peers
        self.on_status = on_status or (lambda text: None)
        self.log = log
        self.stopping = threading.Event()
        self.ws: WebSocket | None = None
        self.out: Coalescer | None = None
        self.peers: dict[int, dict[int, socket.socket]] = {}
        self.clients: dict[str, int] = {}  # joiner's client id -> source address index
        self.peer_source: dict[int, str] = {}
        self.lock = threading.Lock()
        self.connected = threading.Event()
        self.counter = Counter()
        self.thread = threading.Thread(target=self.run, name="relay-host", daemon=True)

    def start(self):
        self.thread.start()
        threading.Thread(target=log_stats, args=(self.counter, self.stopping, self.log), daemon=True).start()

    def source_for(self, client: str) -> str:
        with self.lock:
            index = self.clients.setdefault(client, len(self.clients) + 1)
        return f"127.77.{(index >> 8) & 255}.{index & 255 or 1}"

    def run(self):
        delay = 1.0
        while not self.stopping.is_set():
            try:
                ws = WebSocket(self.url, timeout=10, max_message=1 << 17)
            except (OSError, ValueError) as error:
                self.on_status(f"relay=off The relay did not answer ({error}).")
                self.stopping.wait(delay)
                delay = min(delay * 2, 60)
                continue
            delay = 1.0
            self.ws = ws
            self.out = Coalescer(ws.send, counter=self.counter)
            self.connected.set()
            self.on_status("relay=on The relay is connected: friends can join with the relay code.")
            keepalive = threading.Thread(target=self.keepalive, args=(ws,), daemon=True)
            keepalive.start()
            try:
                ws.settimeout(None)
                while True:
                    message = ws.recv()
                    self.counter.add(received=1)
                    if isinstance(message, str):
                        self.control(message)
                    else:
                        self.from_peer(message)
            except (OSError, ValueError) as error:
                why = f"{error.code} {error.reason}" if isinstance(error, Closed) else str(error)
                if not self.stopping.is_set():
                    self.log(f"relay connection lost ({why}); reconnecting", flush=True)
                    self.on_status("relay=off The relay connection dropped; reconnecting.")
            finally:
                self.connected.clear()
                self.out.stop()
                ws.close()
                for peer in list(self.peers):
                    self.drop_peer(peer)
            self.stopping.wait(delay)

    def keepalive(self, ws: WebSocket):
        while not self.stopping.wait(KEEPALIVE) and not ws.closed:
            try:
                ws.send("ping")
            except OSError:
                return

    def control(self, text: str):
        try:
            message = json.loads(text)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        peer = message.get("peer")
        if message.get("t") == "join" and type(peer) is int:
            if len(self.peers) >= self.max_peers:
                self.ws.send(json.dumps({"t": "reject", "peer": peer, "why": "The game is full."}))
                return
            client = message.get("client") if isinstance(message.get("client"), str) else str(peer)
            self.peers[peer] = {}
            self.peer_source[peer] = self.source_for(client[:64])
            self.ws.send(json.dumps({"t": "accept", "peer": peer}))
            self.log(f"relay joiner {peer} from {self.peer_source[peer]}", flush=True)
        elif message.get("t") == "leave" and type(peer) is int:
            self.drop_peer(peer)

    def drop_peer(self, peer: int):
        streams = self.peers.pop(peer, {})
        for sock in streams.values():
            close_quietly(sock)

    def from_peer(self, message: bytes):
        if len(message) < 2:
            return
        peer = struct.unpack("!H", message[:2])[0]
        streams = self.peers.get(peer)
        if streams is None:
            return
        prefix = message[:2]
        try:
            frames = unpack(message[2:])
        except ValueError:
            return
        for stream, kind, data in frames:
            if kind == OPEN and stream not in streams:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.bind((self.peer_source[peer], 0))
                    sock.settimeout(5)
                    sock.connect(self.target)
                    sock.settimeout(None)
                except OSError:
                    close_quietly(sock)
                    self.out.put(prefix, pack(stream, CLOSE))
                    continue
                streams[stream] = sock

                def ended(s, streams=streams, sock=sock):
                    if streams.get(s) is sock:
                        streams.pop(s, None)
                threading.Thread(target=pump, args=(sock, stream, self.out, prefix, ended), daemon=True).start()
            elif kind == DATA and stream in streams:
                try:
                    streams[stream].sendall(data)
                except OSError:
                    close_quietly(streams.pop(stream))
            elif kind == CLOSE and stream in streams:
                sock = streams.pop(stream)
                try:
                    sock.shutdown(socket.SHUT_WR)  # the joiner is done sending; the reply may follow
                except OSError:
                    close_quietly(sock)

    def stop(self):
        self.stopping.set()
        if self.ws is not None:
            self.ws.close()


# ---- the joiner side ----

class RelayJoin:
    """relay_tunnel.py join: the game connects to `listen` and each connection becomes a stream."""

    def __init__(self, relay: str, code: str, listen: tuple[str, int], *, log=print):
        self.url = room_url(relay, code, role="join", client=secrets.token_hex(8))
        self.log = log
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(listen)
        self.server.listen(16)
        self.address = self.server.getsockname()
        self.lock = threading.Lock()
        self.ws: WebSocket | None = None
        self.out: Coalescer | None = None
        self.streams: dict[int, socket.socket] = {}
        self.next_stream = 1
        self.stopping = threading.Event()
        self.counter = Counter()
        self.retry_at = 0.0
        self.last_error = ""

    def connect(self) -> WebSocket:
        """The relay connection, opened (and accepted by the host) when there is none."""
        with self.lock:
            if self.ws is not None and not self.ws.closed:
                return self.ws
            if time.monotonic() < self.retry_at:
                raise OSError(self.last_error)
            try:
                ws = WebSocket(self.url, timeout=10, max_message=1 << 17)
            except OSError as error:
                why = "the host is not on the relay" if " 404 " in str(error) else str(error)
                self.failed(f"the relay did not let us in ({why})")
            try:
                ws.settimeout(10)
                while True:  # wait for the host to accept
                    message = ws.recv()
                    if isinstance(message, str):
                        answer = json.loads(message)
                        if answer.get("t") == "ready":
                            break
            except (OSError, ValueError) as error:
                ws.close()
                why = error.reason if isinstance(error, Closed) and error.reason else str(error)
                self.failed(f"the relay did not let us in ({why})")
            ws.settimeout(None)
            self.ws, self.out = ws, Coalescer(ws.send, counter=self.counter)
            threading.Thread(target=self.receive, args=(ws, self.out), daemon=True).start()
            threading.Thread(target=self.keepalive, args=(ws,), daemon=True).start()
            self.log("relay connected", flush=True)
            return ws

    def failed(self, message: str):
        """Refuse local connections for RETRY seconds instead of asking the relay again for each one."""
        self.last_error, self.retry_at = message, time.monotonic() + RETRY
        raise OSError(message)

    def keepalive(self, ws: WebSocket):
        while not self.stopping.wait(KEEPALIVE) and not ws.closed:
            try:
                ws.send("ping")
            except OSError:
                return

    def receive(self, ws: WebSocket, out: Coalescer):
        try:
            while True:
                message = ws.recv()
                self.counter.add(received=1)
                if isinstance(message, str):
                    continue  # "pong" and notices
                for stream, kind, data in unpack(message):
                    sock = self.streams.get(stream)
                    if sock is None:
                        continue
                    if kind == DATA:
                        try:
                            sock.sendall(data)
                        except OSError:
                            close_quietly(self.streams.pop(stream, sock))
                    elif kind == CLOSE:
                        close_quietly(self.streams.pop(stream, sock))
        except (OSError, ValueError) as error:
            why = f"{error.code} {error.reason}" if isinstance(error, Closed) else str(error)
            self.log(f"relay connection ended ({why})", flush=True)
        finally:
            out.stop()
            ws.close()
            with self.lock:
                if self.ws is ws:
                    self.ws = None
            # The game sees its connections end at once (an error, not a hang).
            for stream, sock in list(self.streams.items()):
                close_quietly(sock)
                self.streams.pop(stream, None)

    def serve(self):
        threading.Thread(target=log_stats, args=(self.counter, self.stopping, self.log), daemon=True).start()
        try:
            self.connect()
        except OSError as error:
            self.log(f"warning: {error}", flush=True)
        print(f"ready {self.address[0]}:{self.address[1]}", flush=True)
        said = ""
        while not self.stopping.is_set():
            try:
                sock, _ = self.server.accept()
            except OSError:
                return
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                self.connect()
            except OSError as error:
                if str(error) != said:
                    self.log(f"error: {error}", flush=True)
                    said = str(error)
                close_quietly(sock)
                continue
            said = ""
            out = self.out
            stream = self.next_stream
            self.next_stream = self.next_stream % 65535 + 1
            self.streams[stream] = sock
            out.put(b"", pack(stream, OPEN))

            def ended(s, sock=sock):
                if self.streams.get(s) is sock:
                    self.streams.pop(s, None)
            threading.Thread(target=pump, args=(sock, stream, out, b"", ended), daemon=True).start()

    def stop(self):
        self.stopping.set()
        close_quietly(self.server)
        if self.ws is not None:
            self.ws.close()


def parse_address(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    if not host or not port.isdigit() or not 0 <= int(port) < 65536:
        raise argparse.ArgumentTypeError("use ADDRESS:PORT")
    return host, int(port)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    join = sub.add_parser("join", help="Listen on this PC and carry the game's connections to a relay room")
    join.add_argument("--relay", required=True, help="Relay address (https://... or wss://...)")
    join.add_argument("--code", required=True, help="The host's relay invite code")
    join.add_argument("--listen", type=parse_address, default=("127.0.0.1", 48764),
                      help="Where the game connects (default 127.0.0.1:48764)")
    join.add_argument("--stop-file", type=Path, help="Stop when this file appears")
    code = sub.add_parser("check", help="Say whether a code is a relay code, and its room")
    code.add_argument("code")
    args = parser.parse_args(argv)
    if args.command == "check":
        if not is_relay_code(args.code):
            print("not a relay code")
            return 1
        print(f"relay room {room_id(args.code)}")
        return 0
    if not is_relay_code(args.code):
        print("error: that is not a relay invite code", file=sys.stderr, flush=True)
        return 1
    try:
        tunnel = RelayJoin(args.relay, args.code, args.listen)
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr, flush=True)
        return 1
    if args.stop_file is not None:
        args.stop_file.unlink(missing_ok=True)

        def watch():
            while not args.stop_file.exists():
                time.sleep(0.25)
            tunnel.stop()
        threading.Thread(target=watch, daemon=True).start()
    try:
        tunnel.serve()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
