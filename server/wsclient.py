"""A small WebSocket client (RFC 6455) on the standard library: ws:// and wss://.

lobby_board.py talks to Nostr relays with it and relay_tunnel.py to the Cloudflare relay. It
sends masked frames, answers pings, joins fragmented messages and refuses oversized ones.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
from urllib.parse import urlsplit

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TEXT, BINARY, CLOSE, PING, PONG, CONTINUATION = 0x1, 0x2, 0x8, 0x9, 0xA, 0x0
MAX_MESSAGE = 1 << 20


class WebSocketError(OSError):
    pass


class Closed(WebSocketError):
    def __init__(self, code: int | None = None, reason: str = ""):
        super().__init__(f"closed ({code}{': ' + reason if reason else ''})")
        self.code, self.reason = code, reason


def split_url(url: str) -> tuple[bool, str, int, str]:
    """(secure, host, port, path with query) of a ws:// or wss:// URL."""
    parts = urlsplit(url)
    if parts.scheme not in ("ws", "wss") or not parts.hostname:
        raise ValueError(f"not a ws:// or wss:// address: {url!r}")
    secure = parts.scheme == "wss"
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return secure, parts.hostname, parts.port or (443 if secure else 80), path


class WebSocket:
    """One client connection. recv() from one thread; send() may be called from any thread."""

    def __init__(self, url: str, *, timeout: float = 8, max_message: int = MAX_MESSAGE,
                 headers: dict[str, str] | None = None):
        secure, host, port, path = split_url(url)
        self.max_message = max_message
        self.send_lock = threading.Lock()
        self.closed = False
        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if secure:
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=host)
            key = base64.b64encode(os.urandom(16))
            host_header = host if port == (443 if secure else 80) else f"{host}:{port}"
            lines = [f"GET {path} HTTP/1.1", f"Host: {host_header}", "Upgrade: websocket",
                     "Connection: Upgrade", f"Sec-WebSocket-Key: {key.decode()}", "Sec-WebSocket-Version: 13",
                     "User-Agent: egolf-pc"]
            lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
            self.sock = sock
            self.buffer = b""
            head = self._read_head()
            status, _, rest = head.partition(b"\r\n")
            parts = status.split(b" ", 2)
            if len(parts) < 2 or parts[1] != b"101":
                raise WebSocketError(f"the server answered {status.decode('ascii', 'replace')!r}")
            fields = {}
            for line in rest.split(b"\r\n"):
                name, _, value = line.partition(b":")
                fields[name.strip().lower()] = value.strip()
            expected = base64.b64encode(hashlib.sha1(key + GUID).digest())
            if fields.get(b"sec-websocket-accept") != expected:
                raise WebSocketError("the server's handshake answer is wrong")
        except BaseException:
            sock.close()
            raise

    def _read_head(self) -> bytes:
        while b"\r\n\r\n" not in self.buffer:
            if len(self.buffer) > 16384:
                raise WebSocketError("handshake answer too long")
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebSocketError("the server closed during the handshake")
            self.buffer += chunk
        head, _, self.buffer = self.buffer.partition(b"\r\n\r\n")
        return head

    def _read(self, size: int) -> bytes:
        while len(self.buffer) < size:
            chunk = self.sock.recv(max(65536, size - len(self.buffer)))
            if not chunk:
                raise Closed(1006, "connection lost")
            self.buffer += chunk
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def settimeout(self, timeout: float | None):
        self.sock.settimeout(timeout)

    def _send_frame(self, opcode: int, payload: bytes):
        mask = os.urandom(4)
        size = len(payload)
        if size < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
        elif size < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
        # XOR with the repeated 4-byte mask, done on big integers (fast for any size).
        repeated = (mask * (size // 4 + 1))[:size]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")).to_bytes(size, "big") if size else b""
        with self.send_lock:
            if self.closed and opcode != CLOSE:
                raise Closed(None, "already closed")
            self.sock.sendall(head + mask + masked)

    def send(self, message: str | bytes):
        if isinstance(message, str):
            self._send_frame(TEXT, message.encode("utf-8"))
        else:
            self._send_frame(BINARY, bytes(message))

    def recv(self) -> str | bytes:
        """The next whole message (str for text, bytes for binary). Raises Closed at the end."""
        parts: list[bytes] = []
        kind = None
        total = 0
        while True:
            first, second = self._read(2)
            fin, opcode = first & 0x80, first & 0x0F
            if second & 0x80:
                raise WebSocketError("the server masked a frame")
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._read(8))[0]
            if opcode >= 0x8 and (size > 125 or not fin):
                raise WebSocketError("bad control frame")
            if opcode < 0x8 and total + size > self.max_message:
                raise WebSocketError("message too large")
            payload = self._read(size)
            if opcode == PING:
                try:
                    self._send_frame(PONG, payload)
                except OSError:
                    pass
                continue
            if opcode == PONG:
                continue
            if opcode == CLOSE:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                reason = payload[2:].decode("utf-8", "replace")
                try:
                    self._send_frame(CLOSE, payload[:2])
                except OSError:
                    pass
                self.closed = True
                raise Closed(code, reason)
            if opcode in (TEXT, BINARY):
                if kind is not None:
                    raise WebSocketError("new message inside a fragmented one")
                kind = opcode
            elif opcode != CONTINUATION or kind is None:
                raise WebSocketError(f"unexpected opcode {opcode}")
            parts.append(payload)
            total += size
            if fin:
                data = b"".join(parts)
                return data.decode("utf-8") if kind == TEXT else data

    def close(self, code: int = 1000, reason: str = ""):
        if not self.closed:
            try:
                self._send_frame(CLOSE, struct.pack("!H", code) + reason.encode("utf-8")[:120])
            except OSError:
                pass
            self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)  # wakes a recv() blocked in another thread
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
