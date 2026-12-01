import base64
import csv
import hashlib
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

import invite
import lobby_board as lb

HERE = Path(__file__).resolve().parent
CODE = invite.encode("203.0.113.7", 48765, 0x123456)
SECRET = bytes(31) + b"\x07"


class FakeRelay:
    """A tiny Nostr relay on loopback: stores EVENTs, answers REQ by kind and #t, says OK and EOSE."""

    def __init__(self):
        self.events: list[dict] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.url = f"ws://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.talk, args=(conn,), daemon=True).start()

    @staticmethod
    def send(conn, text: str):
        data = text.encode()
        head = struct.pack("!BB", 0x81, len(data)) if len(data) < 126 else struct.pack("!BBH", 0x81, 126, len(data))
        conn.sendall(head + data)

    @staticmethod
    def read(conn, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise OSError("closed")
            data += chunk
        return data

    def talk(self, conn):
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(1024)
            key = [line.split(b":", 1)[1].strip() for line in head.split(b"\r\n")
                   if line.lower().startswith(b"sec-websocket-key")][0]
            accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            while True:
                first, second = self.read(conn, 2)
                size = second & 0x7F
                if size == 126:
                    size = struct.unpack("!H", self.read(conn, 2))[0]
                elif size == 127:
                    size = struct.unpack("!Q", self.read(conn, 8))[0]
                mask = self.read(conn, 4)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self.read(conn, size)))
                if first & 0x0F == 0x8:
                    return
                message = json.loads(payload)
                if message[0] == "EVENT":
                    self.events.append(message[1])
                    self.send(conn, json.dumps(["OK", message[1]["id"], True, ""]))
                elif message[0] == "REQ":
                    for event in self.events:
                        if any(event["kind"] in f.get("kinds", []) and
                               any(t[:2] == ["t", v] for t in event["tags"] for v in f.get("#t", []))
                               for f in message[2:]):
                            self.send(conn, json.dumps(["EVENT", message[1], event]))
                    self.send(conn, json.dumps(["EOSE", message[1]]))
        except (OSError, ValueError, IndexError):
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()


class Bip340Test(unittest.TestCase):
    def test_official_vectors(self):
        # test_data/bip340-vectors.csv is bip-0340/test-vectors.csv from github.com/bitcoin/bips.
        with (HERE / "test_data" / "bip340-vectors.csv").open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertGreaterEqual(len(rows), 15)
        for row in rows:
            with self.subTest(index=row["index"]):
                message = bytes.fromhex(row["message"])
                if row["secret key"]:
                    secret = bytes.fromhex(row["secret key"])
                    self.assertEqual(lb.public_key(secret).hex().upper(), row["public key"])
                    signature = lb.schnorr_sign(message, secret, bytes.fromhex(row["aux_rand"]))
                    self.assertEqual(signature.hex().upper(), row["signature"])
                self.assertEqual(lb.schnorr_verify(message, bytes.fromhex(row["public key"]),
                                                   bytes.fromhex(row["signature"])),
                                 row["verification result"] == "TRUE")


class EventTest(unittest.TestCase):
    def test_serialization_escapes_only_what_json_needs(self):
        content = 'a"b\\c\nd\te\x01é/ '
        data = lb.serialize("ab" * 32, 1700000000, 1, [["t", "x"]], content)
        expected = ('[0,"' + "ab" * 32 + '",1700000000,1,[["t","x"]],"a\\"b\\\\c\\nd\\te\\u0001é/ "]')
        self.assertEqual(data, expected.encode("utf-8"))

    def test_signed_event_verifies_and_tampering_fails(self):
        event = lb.sign_event(SECRET, 1, [["t", "x"]], "hello")
        self.assertTrue(lb.valid_event(event))
        for field, value in (("content", "hello!"), ("created_at", event["created_at"] + 1),
                             ("tags", [["t", "y"]]), ("kind", 2)):
            changed = dict(event, **{field: value})
            self.assertFalse(lb.valid_event(changed), field)
        forged = dict(event, sig=event["sig"][:-2] + ("00" if event["sig"][-2:] != "00" else "01"))
        self.assertFalse(lb.valid_event(forged))
        self.assertFalse(lb.valid_event(dict(event, created_at=str(event["created_at"]))))

    def test_key_file_is_made_once(self):
        with tempfile.TemporaryDirectory() as folder:
            first = lb.load_key(Path(folder))
            self.assertEqual(lb.load_key(Path(folder)), first)
            (Path(folder) / "lobby-key.txt").write_text("not hex")
            self.assertNotEqual(lb.load_key(Path(folder)), first)


class ListingTest(unittest.TestCase):
    def listing(self, secret=SECRET, **fields):
        base = dict(name="Bob's game", code=CODE, players=2, max_players=8, version="v0.1.13", created_at=int(time.time()))
        base.update(fields)
        return lb.lobby_event(secret, **base)

    def test_round_trip(self):
        found = lb.parse_listing(self.listing())
        self.assertEqual((found["name"], found["code"], found["players"], found["max"], found["dedicated"]),
                         ("Bob's game", CODE, 2, 8, False))

    def test_names_are_cut_to_32_printable_characters(self):
        event = self.listing(name="\x1b[31m" + "x" * 50 + "‮")
        self.assertEqual(lb.parse_listing(event)["name"], "[31m" + "x" * 28)

    def test_expired_entry_is_dropped(self):
        old = self.listing(created_at=int(time.time()) - 400)
        self.assertIsNone(lb.parse_listing(old))
        self.assertIsNotNone(lb.parse_listing(old, now=time.time() - 300))

    def test_bad_entries_are_dropped(self):
        now = int(time.time())
        tags = [["d", "lobby"], ["t", lb.TAG], ["expiration", str(now + 100)]]

        def raw(content, kind=lb.KIND, tags=tags):
            return lb.sign_event(SECRET, kind, tags, content, now)
        good = {"v": 1, "name": "x", "code": CODE}
        self.assertIsNotNone(lb.parse_listing(raw(json.dumps(good))))
        cases = {
            "not json": raw("{nope"),
            "not an object": raw("[1]"),
            "wrong version": raw(json.dumps(dict(good, v=2))),
            "closed": raw(json.dumps({"v": 1, "closed": True})),
            "bad code": raw(json.dumps(dict(good, code="AAAA-AAAA-AAAA-AAAB"))),
            "empty name": raw(json.dumps(dict(good, name="\x00\x01"))),
            "name not text": raw(json.dumps(dict(good, name=5))),
            "other kind": raw(json.dumps(good), kind=lb.KIND + 1),
            "other tag": raw(json.dumps(good), tags=[["d", "lobby"], ["t", "else"], ["expiration", str(now + 100)]]),
            "no expiration": raw(json.dumps(good), tags=[["d", "lobby"], ["t", lb.TAG]]),
            "far expiration": raw(json.dumps(good), tags=[["d", "lobby"], ["t", lb.TAG], ["expiration", str(now + 9999)]]),
        }
        for why, event in cases.items():
            self.assertIsNone(lb.parse_listing(event), why)
        forged = dict(raw(json.dumps(good)), content=json.dumps(dict(good, name="y")))
        self.assertIsNone(lb.parse_listing(forged), "content changed after signing")
        self.assertIsNone(lb.parse_listing({"kind": lb.KIND}), "not an event")
        self.assertEqual(lb.parse_listing(raw(json.dumps(dict(good, players=-1, max="8"))))["players"], None)

    def test_pick_keeps_the_newest_per_host_and_per_code(self):
        now = int(time.time())
        other = bytes(31) + b"\x09"
        third = bytes(31) + b"\x0b"
        code2 = invite.encode("198.51.100.1", 48765, 77)
        events = [self.listing(name="old", created_at=now - 50), self.listing(name="new", created_at=now - 10),
                  self.listing(other, name="same code", created_at=now - 5),
                  self.listing(third, name="second", code=code2, created_at=now - 20)]
        picked = lb.pick_listings(events + events)  # each relay sends a copy
        self.assertEqual([p["name"] for p in picked], ["same code", "second"])

    def test_closed_and_deleted_listings_disappear(self):
        now = int(time.time())
        listing = self.listing(created_at=now - 10)
        closed, deletion = lb.closed_events(SECRET, created_at=now)
        self.assertEqual(lb.pick_listings([listing, closed]), [])
        self.assertEqual(lb.pick_listings([listing, deletion]), [])
        self.assertEqual(len(lb.pick_listings([self.listing(created_at=now + 1), deletion])), 1)
        # A deletion signed by someone else does nothing.
        _, stranger = lb.closed_events(bytes(31) + b"\x0d", created_at=now)
        stranger_for_me = lb.sign_event(bytes(31) + b"\x0d", 5,
                                        [["a", f"{lb.KIND}:{lb.public_key(SECRET).hex()}:lobby"]], "", now)
        self.assertEqual(len(lb.pick_listings([listing, stranger, stranger_for_me])), 1)


class RelayTalkTest(unittest.TestCase):
    def setUp(self):
        self.relays = [FakeRelay(), FakeRelay()]
        self.addCleanup(lambda: [r.close() for r in self.relays])

    def test_publish_then_list_from_two_relays_and_one_that_is_down(self):
        urls = [r.url for r in self.relays]
        event = lb.lobby_event(SECRET, name="Board test", code=CODE, tag=lb.TEST_TAG)
        down = "ws://127.0.0.1:9"  # nothing listens there
        outcome = lb.publish([event], urls + [down], timeout=3)
        self.assertEqual([outcome[u] for u in urls], ["ok", "ok"])
        self.assertNotEqual(outcome[down], "ok")
        started = time.monotonic()
        found, status = lb.list_lobbies(lb.TEST_TAG, urls + [down], wait=3)
        self.assertLess(time.monotonic() - started, 3.5)
        self.assertEqual([(f["name"], f["code"]) for f in found], [("Board test", CODE)])
        self.assertTrue(status[urls[0]].startswith("ok (1 events)"))
        self.assertFalse(status[down].startswith("ok"))

    def test_publisher_lists_withdraws_and_says_why_not(self):
        urls = [r.url for r in self.relays]
        lines = []
        reachable = {"value": ({"name": "Pub", "code": CODE, "players": 1, "max_players": None,
                                "version": "", "dedicated": True}, "")}
        with tempfile.TemporaryDirectory() as folder:
            publisher = lb.Publisher(Path(folder), lambda: reachable["value"], lines.append,
                                     tag=lb.TEST_TAG, relays=urls, interval=0.2)
            publisher.start()
            deadline = time.monotonic() + 5
            while not lines and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(lines[0], "listed on 2 of 2 public lobby servers")
            found, _ = lb.list_lobbies(lb.TEST_TAG, urls, wait=2)
            self.assertEqual([(f["name"], f["dedicated"]) for f in found], [("Pub", True)])
            reachable["value"] = (None, "the router did not open the port")
            deadline = time.monotonic() + 5
            while lines[-1].startswith("listed") and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(lines[-1], "not listed: the router did not open the port")
            self.assertEqual(lb.list_lobbies(lb.TEST_TAG, urls, wait=2)[0], [])
            publisher.stop()

    def test_command_line_list(self):
        urls = [r.url for r in self.relays]
        lb.publish([lb.lobby_event(SECRET, name="Cli", code=CODE, players=3, max_players=8, tag=lb.TEST_TAG)], urls)
        out = []
        with mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            lb.main(["list", "--launcher", "--tag", lb.TEST_TAG, "--wait", "2", *sum((["--relay", u] for u in urls), [])])
        self.assertEqual(out, [f"{CODE}\tCli\t3\t8\t0\t"])
        out.clear()
        with mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            lb.main(["list", "--json", "--tag", lb.TEST_TAG, "--wait", "2", "--relay", urls[0]])
        self.assertEqual(json.loads(out[0])[0]["name"], "Cli")


if __name__ == "__main__":
    unittest.main()
