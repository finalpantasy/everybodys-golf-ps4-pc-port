"""The public lobby list: hosts post their invite code to free Nostr relays, launchers read it back.

    python -I lobby_board.py list [--json | --launcher] [--tag TAG] [--relay URL ...] [--wait SECONDS]
    python -I lobby_board.py publish --state DIR --name NAME --code CODE [--expiry SECONDS] [--tag TAG]
    python -I lobby_board.py withdraw --state DIR [--tag TAG]

A listing is a Nostr event (NIP-01) of kind 30765, a parameterized replaceable event: each
relay keeps only the newest one per (key, kind, d tag), so republishing replaces it. It carries
the tag t=everybodys-golf-pc-lobby (how launchers find it), d=lobby, and a NIP-40 expiration
about 3 minutes ahead. The host republishes every 60 seconds. On stop it posts a "closed"
replacement and a NIP-09 deletion; a host that crashes drops out when its expiration passes.

The content is JSON: {"v": 1, "name": ..., "code": ..., "players": N or null, "max": N or null,
"version": ..., "dedicated": bool}. Each install signs with its own random key
(<state>/lobby-key.txt, BIP-340 Schnorr). The key is not an identity: it only lets the relays
replace and delete the install's own listing.

Anyone can read the list, so a listing shows the invite code, and with it the host's internet
address, to anyone. Hosts must opt in.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import invite  # noqa: E402
from wsclient import WebSocket  # noqa: E402

KIND = 30765
TAG = "everybodys-golf-pc-lobby"
TEST_TAG = "everybodys-golf-pc-lobby-test"
D_TAG = "lobby"
FORMAT = 1
EXPIRY = 180          # seconds a listing lives without a republish
REPUBLISH = 60        # seconds between republishes
LIST_WAIT = 4.0       # seconds to wait for every relay's end-of-stored-events
MAX_NAME = 32
# Free public relays that accepted kind 30765 with t, d and expiration tags in the 2026-11-30 tests.
RELAYS = (
    "wss://relay.damus.io",
    "wss://nos.lol",
    "wss://relay.primal.net",
    "wss://nostr.mom",
)

# ---- BIP-340 Schnorr signatures on secp256k1 (https://github.com/bitcoin/bips/blob/master/bip-0340.mediawiki) ----

P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
     0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def tagged_hash(tag: str, data: bytes) -> bytes:
    digest = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(digest + digest + data).digest()


# Points in Jacobian coordinates (X, Y, Z), x = X/Z^2, y = Y/Z^3; None is the point at infinity.
def _double(a):
    if a is None or a[1] == 0:
        return None
    x, y, z = a
    s = 4 * x * y * y % P
    m = 3 * x * x % P
    x3 = (m * m - 2 * s) % P
    return x3, (m * (s - x3) - 8 * pow(y, 4, P)) % P, 2 * y * z % P


def _add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    x1, y1, z1 = a
    x2, y2, z2 = b
    z1z1, z2z2 = z1 * z1 % P, z2 * z2 % P
    u1, u2 = x1 * z2z2 % P, x2 * z1z1 % P
    s1, s2 = y1 * z2 * z2z2 % P, y2 * z1 * z1z1 % P
    if u1 == u2:
        return _double(a) if s1 == s2 else None
    h, r = (u2 - u1) % P, (s2 - s1) % P
    hh = h * h % P
    hhh = h * hh % P
    v = u1 * hh % P
    x3 = (r * r - hhh - 2 * v) % P
    return x3, (r * (v - x3) - s1 * hhh) % P, h * z1 * z2 % P


def _multiply(point, k: int):
    result, addend = None, (point[0], point[1], 1)
    while k:
        if k & 1:
            result = _add(result, addend)
        addend = _double(addend)
        k >>= 1
    return result


def _affine(a):
    if a is None:
        return None
    zi = pow(a[2], -1, P)
    return a[0] * zi * zi % P, a[1] * zi * zi * zi % P


def lift_x(x: int):
    if x >= P:
        return None
    c = (pow(x, 3, P) + 7) % P
    y = pow(c, (P + 1) // 4, P)
    if y * y % P != c:
        return None
    return x, y if y % 2 == 0 else P - y


def public_key(secret: bytes) -> bytes:
    d = int.from_bytes(secret, "big")
    if not 1 <= d < N:
        raise ValueError("secret key out of range")
    return _affine(_multiply(G, d))[0].to_bytes(32, "big")


def schnorr_sign(message: bytes, secret: bytes, aux: bytes) -> bytes:
    d0 = int.from_bytes(secret, "big")
    if not 1 <= d0 < N:
        raise ValueError("secret key out of range")
    if len(aux) != 32:
        raise ValueError("aux must be 32 bytes")
    px, py = _affine(_multiply(G, d0))
    d = d0 if py % 2 == 0 else N - d0
    pk = px.to_bytes(32, "big")
    t = bytes(a ^ b for a, b in zip(d.to_bytes(32, "big"), tagged_hash("BIP0340/aux", aux)))
    k0 = int.from_bytes(tagged_hash("BIP0340/nonce", t + pk + message), "big") % N
    if k0 == 0:
        raise ValueError("nonce is zero")
    rx, ry = _affine(_multiply(G, k0))
    k = k0 if ry % 2 == 0 else N - k0
    r = rx.to_bytes(32, "big")
    e = int.from_bytes(tagged_hash("BIP0340/challenge", r + pk + message), "big") % N
    signature = r + ((k + e * d) % N).to_bytes(32, "big")
    if not schnorr_verify(message, pk, signature):
        raise ValueError("the new signature does not verify")
    return signature


def schnorr_verify(message: bytes, pubkey: bytes, signature: bytes) -> bool:
    if len(pubkey) != 32 or len(signature) != 64:
        return False
    point = lift_x(int.from_bytes(pubkey, "big"))
    r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    if point is None or r >= P or s >= N:
        return False
    e = int.from_bytes(tagged_hash("BIP0340/challenge", signature[:32] + pubkey + message), "big") % N
    found = _affine(_add(_multiply(G, s), _multiply(point, N - e) if e else None))
    return found is not None and found[1] % 2 == 0 and found[0] == r


# ---- NIP-01 events ----

def serialize(pubkey: str, created_at: int, kind: int, tags: list, content: str) -> bytes:
    """The NIP-01 id preimage: compact JSON, UTF-8, only the JSON-required escapes."""
    return json.dumps([0, pubkey, created_at, kind, tags, content], separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def event_id(pubkey: str, created_at: int, kind: int, tags: list, content: str) -> str:
    return hashlib.sha256(serialize(pubkey, created_at, kind, tags, content)).hexdigest()


def sign_event(secret: bytes, kind: int, tags: list, content: str, created_at: int | None = None) -> dict:
    pubkey = public_key(secret).hex()
    created_at = int(time.time()) if created_at is None else created_at
    ident = event_id(pubkey, created_at, kind, tags, content)
    sig = schnorr_sign(bytes.fromhex(ident), secret, secrets.token_bytes(32)).hex()
    return {"id": ident, "pubkey": pubkey, "created_at": created_at, "kind": kind, "tags": tags,
            "content": content, "sig": sig}


def _hex(value, size: int) -> bool:
    return isinstance(value, str) and len(value) == 2 * size and all(c in "0123456789abcdef" for c in value)


def valid_event(event) -> bool:
    """Well formed, the id matches the content and the signature verifies."""
    if not isinstance(event, dict):
        return False
    pubkey, ident, sig = event.get("pubkey"), event.get("id"), event.get("sig")
    created_at, kind, tags, content = (event.get("created_at"), event.get("kind"), event.get("tags"),
                                       event.get("content"))
    if not (_hex(pubkey, 32) and _hex(ident, 32) and _hex(sig, 64) and type(created_at) is int
            and type(kind) is int and isinstance(content, str) and isinstance(tags, list)
            and all(isinstance(t, list) and all(isinstance(v, str) for v in t) for t in tags)):
        return False
    if event_id(pubkey, created_at, kind, tags, content) != ident:
        return False
    return schnorr_verify(bytes.fromhex(ident), bytes.fromhex(pubkey), bytes.fromhex(sig))


def tag_value(event: dict, name: str) -> str | None:
    for tag in event.get("tags", []):
        if len(tag) >= 2 and tag[0] == name:
            return tag[1]
    return None


# ---- the install's key ----

def load_key(state: Path) -> bytes:
    """<state>/lobby-key.txt: 64 hex digits, made on first use."""
    path = state / "lobby-key.txt"
    try:
        secret = bytes.fromhex(path.read_text(encoding="ascii").strip())
        if len(secret) == 32 and 1 <= int.from_bytes(secret, "big") < N:
            return secret
    except (OSError, ValueError):
        pass
    while True:
        secret = secrets.token_bytes(32)
        if 1 <= int.from_bytes(secret, "big") < N:
            break
    state.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(secret.hex() + "\n", encoding="ascii")
    os.replace(temporary, path)
    return secret


# ---- listings ----

def clean_name(name: str) -> str:
    """Printable ASCII only, at most 32 characters, no leading or trailing spaces."""
    return "".join(c for c in name if " " <= c <= "~")[:MAX_NAME].strip()


def lobby_event(secret: bytes, *, name: str, code: str, tag: str = TAG, players: int | None = None,
                max_players: int | None = None, version: str = "", dedicated: bool = False,
                expiry: int = EXPIRY, created_at: int | None = None) -> dict:
    if not invite.decode(code):
        raise ValueError("not an invite code")
    now = int(time.time()) if created_at is None else created_at
    content = json.dumps({"v": FORMAT, "name": clean_name(name) or "Golf server", "code": code,
                          "players": players, "max": max_players, "version": clean_name(version),
                          "dedicated": bool(dedicated)}, separators=(",", ":"))
    tags = [["d", D_TAG], ["t", tag], ["expiration", str(now + expiry)]]
    return sign_event(secret, KIND, tags, content, now)


def closed_events(secret: bytes, tag: str = TAG, created_at: int | None = None) -> list[dict]:
    """A short-lived "closed" replacement and a NIP-09 deletion of the listing."""
    now = int(time.time()) if created_at is None else created_at
    pubkey = public_key(secret).hex()
    closed = sign_event(secret, KIND, [["d", D_TAG], ["t", tag], ["expiration", str(now + 60)]],
                        json.dumps({"v": FORMAT, "closed": True}, separators=(",", ":")), now)
    deletion = sign_event(secret, 5, [["a", f"{KIND}:{pubkey}:{D_TAG}"], ["k", str(KIND)], ["t", tag]],
                          "Game closed", now)
    return [closed, deletion]


def _small_int(value, top: int):
    return value if type(value) is int and 0 <= value <= top else None


def parse_listing(event, tag: str = TAG, now: float | None = None) -> dict | None:
    """The listing an event carries, or None when it is invalid, expired, closed or another version."""
    now = time.time() if now is None else now
    if not valid_event(event) or event["kind"] != KIND or tag_value(event, "d") != D_TAG:
        return None
    if not any(len(t) >= 2 and t[0] == "t" and t[1] == tag for t in event["tags"]):
        return None
    expiration = tag_value(event, "expiration")
    if expiration is None or not expiration.isdigit() or int(expiration) <= now:
        return None
    if int(expiration) - event["created_at"] > 3600 or event["created_at"] > now + 300:
        return None
    try:
        content = json.loads(event["content"])
    except ValueError:
        return None
    if not isinstance(content, dict) or content.get("v") != FORMAT or content.get("closed"):
        return None
    name, code, version = content.get("name"), content.get("code"), content.get("version", "")
    if not isinstance(name, str) or not isinstance(code, str) or not isinstance(version, str):
        return None
    name = clean_name(name)
    decoded = invite.decode(code)
    if not name or not decoded or len(code) > 24:
        return None
    return {"name": name, "code": invite.encode(*decoded), "players": _small_int(content.get("players"), 64),
            "max": _small_int(content.get("max"), 64), "version": clean_name(version),
            "dedicated": content.get("dedicated") is True, "created_at": event["created_at"],
            "pubkey": event["pubkey"]}


def pick_listings(events: list[dict], tag: str = TAG, now: float | None = None) -> list[dict]:
    """Valid, unexpired listings with deletions applied and duplicates removed, newest first."""
    deleted: dict[str, int] = {}
    newest: dict[str, dict] = {}  # the newest event per key: a "closed" one hides older listings
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("kind") == 5 and valid_event(event):
            for t in event["tags"]:
                if len(t) >= 2 and t[0] == "a" and t[1] == f"{KIND}:{event['pubkey']}:{D_TAG}":
                    deleted[event["pubkey"]] = max(deleted.get(event["pubkey"], 0), event["created_at"])
        elif event.get("kind") == KIND and valid_event(event) and tag_value(event, "d") == D_TAG:
            old = newest.get(event["pubkey"])
            if old is None or (event["created_at"], old["id"]) > (old["created_at"], event["id"]):
                newest[event["pubkey"]] = event
    by_code: dict[str, dict] = {}
    for pubkey, event in newest.items():
        if deleted.get(pubkey, -1) >= event["created_at"]:
            continue
        listing = parse_listing(event, tag, now)
        if listing is None:
            continue
        old = by_code.get(listing["code"])
        if old is None or listing["created_at"] > old["created_at"]:
            by_code[listing["code"]] = listing
    return sorted(by_code.values(), key=lambda item: (-item["created_at"], item["name"].lower()))


# ---- talking to relays ----

def _ask_relay(url: str, requests: list, until, timeout: float, results: list, errors: dict):
    """Sends `requests` to one relay and feeds each answer to until(answer) until it returns True."""
    deadline = time.monotonic() + timeout
    ws = None
    try:
        ws = WebSocket(url, timeout=min(timeout, 6))
        for request in requests:
            ws.send(json.dumps(request, separators=(",", ":")))
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                errors[url] = "no answer in time"
                return
            ws.settimeout(left)
            message = ws.recv()
            try:
                answer = json.loads(message)
            except (ValueError, TypeError):
                continue
            if isinstance(answer, list) and answer and until(answer, results):
                return
    except Exception as error:  # noqa: BLE001 - one relay's failure must not stop the others
        errors[url] = str(error) or type(error).__name__
    finally:
        if ws is not None:
            ws.close()


def _parallel(relays, work) -> None:
    threads = [threading.Thread(target=work, args=(url,), daemon=True) for url in relays]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def publish(events: list[dict], relays=RELAYS, timeout: float = 8) -> dict[str, str]:
    """Sends the events to every relay at once; {relay: "ok" or the reason it failed}."""
    outcome: dict[str, str] = {}

    def work(url):
        waiting = {event["id"] for event in events}
        accepted: list = []
        errors: dict = {}

        def until(answer, _results):
            if answer[0] == "OK" and len(answer) >= 3 and answer[1] in waiting:
                waiting.discard(answer[1])
                if answer[2] is not True:
                    errors[url] = f"refused: {answer[3] if len(answer) > 3 else ''}"
                    return True
                accepted.append(answer[1])
            return not waiting
        _ask_relay(url, [["EVENT", event] for event in events], until, timeout, accepted, errors)
        outcome[url] = errors.get(url, "ok" if len(accepted) == len(events) else "no answer")
    _parallel(relays, work)
    return outcome


def query(filters: list[dict], relays=RELAYS, wait: float = LIST_WAIT) -> tuple[list[dict], dict[str, str]]:
    """Every stored event that matches, from every relay at once (until each says EOSE or `wait` ends)."""
    found: list[dict] = []
    status: dict[str, str] = {}
    lock = threading.Lock()

    def work(url):
        sub = secrets.token_hex(8)
        results: list = []
        errors: dict = {}

        def until(answer, out):
            if answer[0] == "EVENT" and len(answer) >= 3 and answer[1] == sub:
                out.append(answer[2])
            elif answer[0] in ("EOSE", "CLOSED") and len(answer) >= 2 and answer[1] == sub:
                if answer[0] == "CLOSED":
                    errors[url] = f"closed: {answer[2] if len(answer) > 2 else ''}"
                return True
            return False
        _ask_relay(url, [["REQ", sub, *filters]], until, wait, results, errors)
        with lock:
            found.extend(results)
            status[url] = errors.get(url, "ok") + f" ({len(results)} events)"
    _parallel(relays, work)
    return found, status


def list_lobbies(tag: str = TAG, relays=RELAYS, wait: float = LIST_WAIT) -> tuple[list[dict], dict[str, str]]:
    since = int(time.time()) - 3 * 3600
    filters = [{"kinds": [KIND], "#t": [tag], "since": since, "limit": 200},
               {"kinds": [5], "#t": [tag], "since": since, "limit": 200}]
    events, status = query(filters, relays, wait)
    return pick_listings(events, tag), status


class Publisher:
    """Keeps this host's listing up while describe() returns one; withdraws it on stop().

    describe() returns (fields, "") to list, or (None, reason) when the game must not be listed;
    on_status(text) gets one line for the launcher after each round."""

    def __init__(self, state: Path, describe, on_status, *, tag: str = TAG, relays=RELAYS,
                 interval: float = REPUBLISH, expiry: int = EXPIRY):
        self.secret = load_key(state)
        self.describe, self.on_status = describe, on_status
        self.tag, self.relays, self.interval, self.expiry = tag, tuple(relays), interval, expiry
        self.listed = False
        self.last_created = 0
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, name="lobby-board", daemon=True)

    def start(self):
        self.thread.start()

    def poke(self):
        """Republish now (the invite code or the reachability changed)."""
        self.wake.set()

    def created_at(self) -> int:
        # Replaceable events keep the newest created_at: never reuse a second.
        self.last_created = max(int(time.time()), self.last_created + 1)
        return self.last_created

    def run(self):
        while not self.stopping.is_set():
            fields, reason = self.describe()
            if fields is None:
                if self.listed:
                    publish(closed_events(self.secret, self.tag, self.created_at()), self.relays)
                    self.listed = False
                self.on_status(f"not listed: {reason}")
            else:
                event = lobby_event(self.secret, tag=self.tag, expiry=self.expiry,
                                    created_at=self.created_at(), **fields)
                outcome = publish([event], self.relays)
                good = sum(1 for value in outcome.values() if value == "ok")
                self.listed = self.listed or good > 0
                if good:
                    self.on_status(f"listed on {good} of {len(self.relays)} public lobby servers")
                else:
                    self.on_status("not listed: no public lobby server answered ("
                                   + "; ".join(f"{url.split('//')[-1]}: {why}" for url, why in outcome.items())[:200] + ")")
            self.wake.wait(self.interval)
            self.wake.clear()

    def stop(self, timeout: float = 5):
        self.stopping.set()
        self.wake.set()
        if self.listed:
            publish(closed_events(self.secret, self.tag, self.created_at()), self.relays, timeout=timeout)
            self.listed = False


# ---- command line ----

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--tag", default=TAG, help="Listing tag (tests use " + TEST_TAG + ")")
    common.add_argument("--relay", action="append", help="Relay URL (repeat; default the built-in list)")
    listing = sub.add_parser("list", parents=[common], help="Print the public games")
    form = listing.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true", help="One JSON array")
    form.add_argument("--launcher", action="store_true",
                      help="Tab-separated lines: code, name, players, max, dedicated, version")
    listing.add_argument("--wait", type=float, default=LIST_WAIT, help="Seconds to wait for the relays")
    listing.add_argument("--verbose", action="store_true", help="Also print each relay's answer to stderr")
    post = sub.add_parser("publish", parents=[common], help="Post one listing (for tests)")
    post.add_argument("--state", type=Path, required=True)
    post.add_argument("--name", required=True)
    post.add_argument("--code", required=True)
    post.add_argument("--players", type=int)
    post.add_argument("--max", type=int)
    post.add_argument("--dedicated", action="store_true")
    post.add_argument("--expiry", type=int, default=EXPIRY)
    post.add_argument("--raw", help="Post this content string as it is (malformed-entry tests)")
    gone = sub.add_parser("withdraw", parents=[common], help="Remove this install's listing")
    gone.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)
    relays = tuple(args.relay) if args.relay else RELAYS
    if args.command == "list":
        found, status = list_lobbies(args.tag, relays, args.wait)
        if args.verbose:
            for url, text in status.items():
                print(f"{url}: {text}", file=sys.stderr)
        if args.launcher:
            for item in found:
                print("\t".join((item["code"], item["name"], "" if item["players"] is None else str(item["players"]),
                                 "" if item["max"] is None else str(item["max"]), "1" if item["dedicated"] else "0",
                                 item["version"])))
        elif args.json:
            print(json.dumps([{k: v for k, v in item.items() if k != "pubkey"} for item in found], indent=1))
        else:
            for item in found:
                players = "" if item["players"] is None else f"  {item['players']}" + (
                    f"/{item['max']}" if item["max"] else "") + " players"
                print(f"{item['code']}  {item['name']}{players}{'  (dedicated)' if item['dedicated'] else ''}")
            if not found:
                print("No public game found.")
        return 0
    secret = load_key(args.state)
    if args.command == "publish":
        if args.raw is not None:
            now = int(time.time())
            event = sign_event(secret, KIND, [["d", D_TAG], ["t", args.tag], ["expiration", str(now + args.expiry)]],
                               args.raw, now)
        else:
            event = lobby_event(secret, name=args.name, code=args.code, tag=args.tag, players=args.players,
                                max_players=args.max, dedicated=args.dedicated, expiry=args.expiry)
        events = [event]
    else:
        events = closed_events(secret, args.tag)
    outcome = publish(events, relays)
    for url, text in outcome.items():
        print(f"{url}: {text}")
    return 0 if any(text == "ok" for text in outcome.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
