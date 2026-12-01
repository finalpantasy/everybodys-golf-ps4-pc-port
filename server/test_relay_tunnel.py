import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import invite
import relay_tunnel as rt

RELAY_DIR = Path(__file__).resolve().parents[1] / "relay"


class FramingTest(unittest.TestCase):
    def test_frames_round_trip(self):
        message = rt.pack(1, rt.OPEN) + rt.pack(1, rt.DATA, b"GET / HTTP/1.1\r\n\r\n") + rt.pack(65535, rt.CLOSE)
        self.assertEqual(rt.unpack(message), [(1, rt.OPEN, b""), (1, rt.DATA, b"GET / HTTP/1.1\r\n\r\n"),
                                              (65535, rt.CLOSE, b"")])
        self.assertEqual(rt.unpack(b""), [])

    def test_cut_or_bad_frames_are_refused(self):
        whole = rt.pack(3, rt.DATA, b"abcdef")
        for bad in (whole[:-1], whole[:3], rt.pack(3, 9, b"x")):
            with self.assertRaises(ValueError):
                rt.unpack(bad)

    def test_coalescer_batches_frames_waiting_together(self):
        sent = []
        gate = threading.Event()

        def send(message):
            gate.wait(2)
            sent.append(message)
        out = rt.Coalescer(send, linger=0)
        for i in range(40):
            out.put(b"\x00\x01", rt.pack(i, rt.DATA, b"x" * 10))
        gate.set()
        deadline = time.monotonic() + 2
        while sum(len(rt.unpack(m[2:])) for m in sent) < 40 and time.monotonic() < deadline:
            time.sleep(0.01)
        frames = [f for m in sent for f in rt.unpack(m[2:])]
        self.assertEqual([f[0] for f in frames], list(range(40)))  # in order
        self.assertTrue(all(m[:2] == b"\x00\x01" for m in sent))
        self.assertLessEqual(len(sent), 3)
        out.stop()

    def test_coalescer_keeps_peers_apart_and_messages_small(self):
        sent = []
        out = rt.Coalescer(sent.append, linger=0.05)
        big = b"y" * 16000
        for i in range(8):
            out.put(b"\x00\x01" if i % 2 == 0 else b"\x00\x02", rt.pack(i, rt.DATA, big))
        time.sleep(0.6)
        self.assertTrue(all(len(m) <= rt.MAX_MESSAGE + 2 for m in sent))
        for m in sent:
            streams = {f[0] % 2 for f in rt.unpack(m[2:])}
            self.assertEqual(streams, {0} if m[:2] == b"\x00\x01" else {1})
        self.assertEqual(sorted(f[0] for m in sent for f in rt.unpack(m[2:])), list(range(8)))
        out.stop()


class CodeTest(unittest.TestCase):
    def test_relay_codes(self):
        key = 0x4ABCDEF
        code = rt.new_relay_code(key)
        address, port, decoded_key = invite.decode(code)
        self.assertTrue(address.startswith(("24", "25")) and int(address.split(".")[0]) >= 240)
        self.assertEqual(decoded_key, key)
        self.assertTrue(rt.is_relay_code(code))
        self.assertFalse(rt.is_relay_code(invite.encode("203.0.113.9", 48765, key)))
        self.assertFalse(rt.is_relay_code("not a code"))
        self.assertFalse(rt.is_relay_address("255.255.255.255"))
        self.assertEqual(rt.room_id(code), rt.room_id(code.lower().replace("-", " ")))
        self.assertNotEqual(rt.room_id(code), rt.room_id(rt.new_relay_code(key)))
        self.assertRegex(rt.room_id(code), "^[0-9a-f]{64}$")
        with self.assertRaises(ValueError):
            rt.room_id(invite.encode("203.0.113.9", 48765, key))

    def test_relay_address_forms(self):
        self.assertEqual(rt.relay_base("https://golf.example.workers.dev/"), "wss://golf.example.workers.dev")
        self.assertEqual(rt.relay_base("http://127.0.0.1:8787"), "ws://127.0.0.1:8787")
        self.assertEqual(rt.relay_base("wss://r.example/sub"), "wss://r.example/sub")
        for bad in ("ftp://x", "golf.example", "https://x/?a=1", ""):
            with self.assertRaises(ValueError):
                rt.relay_base(bad)

    def test_room_file_keeps_the_code_until_the_key_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            first = rt.load_relay_room(Path(folder), 5)
            self.assertEqual(rt.load_relay_room(Path(folder), 5), first)
            other = rt.load_relay_room(Path(folder), 6)
            self.assertNotEqual(other[0], first[0])
            self.assertEqual(invite.decode(other[0])[2], 6)


class JoinerTest(unittest.TestCase):
    def test_a_relay_that_is_down_is_not_asked_again_for_every_connection(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()  # nothing listens on this port now
        code = rt.new_relay_code(48765)
        lines = []
        join = rt.RelayJoin(f"http://127.0.0.1:{port}", code, ("127.0.0.1", 0), log=lambda *a, **k: lines.append(a[0]))
        thread = threading.Thread(target=join.serve, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not join.last_error and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIn("the relay did not let us in", join.last_error)
            started = time.monotonic()
            for _ in range(5):  # the game's connections are closed at once, without another relay attempt
                with socket.create_connection(join.address, timeout=2) as sock:
                    sock.settimeout(2)
                    self.assertEqual(sock.recv(1), b"")
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(sum(line.startswith("error:") for line in lines), 1)
        finally:
            join.stopping.set()
            join.server.close()


class EchoServer:
    """HTTP-ish echo on loopback: answers each line with the caller's address and the line."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, address = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.talk, args=(conn, address), daemon=True).start()

    @staticmethod
    def talk(conn, address):
        with conn:
            for line in conn.makefile("rb"):
                conn.sendall(f"{address[0]} ".encode() + line)

    def close(self):
        self.sock.close()


@unittest.skipUnless((RELAY_DIR / "node_modules" / "wrangler").is_dir() and shutil.which("node"),
                     "relay/node_modules missing (npm install in relay/)")
class WranglerTunnelTest(unittest.TestCase):
    """The tunnel through the real relay (wrangler dev runs it in workerd on this PC)."""

    @classmethod
    def setUpClass(cls):
        port = 9200 + os.getpid() % 500
        cls.state = tempfile.mkdtemp()
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        cls.wrangler = subprocess.Popen(
            ["node", str(RELAY_DIR / "node_modules" / "wrangler" / "bin" / "wrangler.js"), "dev", "--port", str(port),
             "--ip", "127.0.0.1", "--persist-to", cls.state, "--show-interactive-dev-session=false"],
            cwd=RELAY_DIR, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env={**os.environ, "WRANGLER_SEND_METRICS": "false", "CI": "1"}, creationflags=flags)
        cls.url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 90
        for line in cls.wrangler.stdout:
            if b"Ready on" in line or time.monotonic() > deadline:
                break
        threading.Thread(target=lambda: [None for _ in cls.wrangler.stdout], daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(cls.wrangler.pid), "/T", "/F"], capture_output=True)
        else:
            cls.wrangler.kill()
        cls.wrangler.wait(10)
        cls.wrangler.stdout.close()
        shutil.rmtree(cls.state, ignore_errors=True)

    def ask(self, sock, text):
        sock.sendall(text.encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed")
            data += chunk
        return data.decode().strip()

    def test_two_joiners_reach_the_host_server_from_their_own_addresses(self):
        echo = EchoServer()
        self.addCleanup(echo.close)
        code = rt.new_relay_code(0x1234)
        host = rt.RelayHost(self.url, code, "ab" * 32, ("127.0.0.1", echo.port), log=lambda *a, **k: None)
        host.start()
        self.assertTrue(host.connected.wait(10))
        joiners = [rt.RelayJoin(self.url, code, ("127.0.0.1", 0), log=lambda *a, **k: None) for _ in range(2)]
        self.addCleanup(lambda: [j.server.close() for j in joiners])
        for joiner in joiners:
            threading.Thread(target=joiner.serve, daemon=True).start()
        try:
            sockets = [socket.create_connection(j.address, timeout=10) for j in joiners]
            for sock in sockets:
                self.addCleanup(sock.close)
            answers = [self.ask(s, f"hello {i}") for i, s in enumerate(sockets)]
            sources = [a.split()[0] for a in answers]
            self.assertEqual([a.split(" ", 1)[1] for a in answers], ["hello 0", "hello 1"])
            self.assertTrue(all(s.startswith("127.77.") for s in sources))
            self.assertNotEqual(sources[0], sources[1])
            # Kept-alive connection: many exchanges, few messages (one each way per exchange at most).
            before = joiners[0].out.messages
            for n in range(20):
                self.assertTrue(self.ask(sockets[0], f"n{n}").endswith(f"n{n}"))
            self.assertLessEqual(joiners[0].out.messages - before, 20)
            big = "z" * 100000
            self.assertTrue(self.ask(sockets[1], big).endswith(big))
            # The host leaves: the joiners' game connections end at once instead of hanging.
            host.stop()
            sockets[0].settimeout(5)
            started = time.monotonic()
            self.assertEqual(sockets[0].recv(10), b"")
            self.assertLess(time.monotonic() - started, 5)
            late = socket.create_connection(joiners[0].address, timeout=5)
            self.addCleanup(late.close)
            late.settimeout(5)
            self.assertEqual(late.recv(10), b"")  # no host: closed at once
        finally:
            for joiner in joiners:
                joiner.stop()
            host.stop()

    def test_a_second_host_cannot_take_the_room(self):
        code = rt.new_relay_code(0x99)
        first = rt.RelayHost(self.url, code, "cd" * 32, ("127.0.0.1", 9), log=lambda *a, **k: None)
        first.start()
        self.assertTrue(first.connected.wait(10))
        statuses = []
        thief = rt.RelayHost(self.url, code, "ef" * 32, ("127.0.0.1", 9), log=lambda *a, **k: None,
                             on_status=statuses.append)
        thief.start()
        time.sleep(2)
        self.assertFalse(thief.connected.is_set())
        self.assertIn("403", statuses[0])
        thief.stop()
        first.stop()


if __name__ == "__main__":
    unittest.main()
