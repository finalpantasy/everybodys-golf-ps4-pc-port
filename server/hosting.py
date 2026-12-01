"""host.py's extras for public and volunteer hosting: the public lobby list, the relay, a player cap.

    --public NAME        list this game on the public lobby list (lobby_board.py) as NAME
    --dedicated          a server with no game on its PC (a volunteer server); implies --online
    --max-players N      turn away a new player when N are already playing
    --public-address IP  the internet address that reaches this server (a cloud server's, say),
                         for the invite code and the public list
    --relay URL          also take joiners through this relay (relay/ in the repository), for
                         hosts whose router cannot open the port
    --port-version TEXT  the release, shown in the public list

The public list takes only games other players can reach: the router opened the port and said
an internet address, --public-address names one, or the relay is connected. Otherwise the
status (online.txt public=) says why the game is not listed.
"""
from __future__ import annotations

from http import HTTPStatus
from ipaddress import IPv4Address
import threading
import time

import invite
import lobby_board
from portmap import is_public
import relay_tunnel

ACTIVE_SECONDS = 180  # a player counts as present for this long after their last request


def add_arguments(parser):
    parser.add_argument("--public", metavar="NAME",
                        help="List this game on the public lobby list as NAME (shows the invite code to anyone)")
    parser.add_argument("--dedicated", action="store_true",
                        help="Volunteer server with no game on this PC (implies --online)")
    parser.add_argument("--max-players", type=int, metavar="N", help="Turn new players away when N are playing")
    parser.add_argument("--public-address", metavar="IP",
                        help="Internet address that reaches this server, when the router cannot say")
    parser.add_argument("--relay", metavar="URL", help="Also take joiners through this relay")
    parser.add_argument("--port-version", default="", help="Release shown in the public list")
    parser.add_argument("--lobby-tag", default=lobby_board.TAG, help="Public list tag (tests use a test tag)")
    parser.add_argument("--lobby-relay", action="append", metavar="URL",
                        help="Nostr relay for the public list (repeat; default the built-in list)")


def check_arguments(parser, args):
    if args.dedicated:
        args.online = True
    if args.max_players is not None and not 1 <= args.max_players <= 64:
        parser.error("--max-players takes 1 to 64")
    if args.public_address is not None:
        try:
            if not IPv4Address(args.public_address).is_global:
                raise ValueError
        except ValueError:
            parser.error("--public-address takes this server's public IPv4 address")
    if (args.public or args.relay or args.public_address) and not args.online:
        parser.error("--public, --relay and --public-address need --online (or --dedicated)")
    if args.relay:
        try:
            relay_tunnel.relay_base(args.relay)
        except ValueError as error:
            parser.error(str(error))
        if args.bind and args.bind not in ("0.0.0.0", "127.0.0.1"):
            parser.error("--relay needs --bind 0.0.0.0 or 127.0.0.1")


class Players:
    """Who sent a request lately, by address (each relay joiner has its own 127.77.x.y)."""

    def __init__(self, cap: int | None):
        self.cap = cap
        self.seen: dict[str, float] = {}
        self.lock = threading.Lock()

    def admit(self, address: str) -> bool:
        now = time.monotonic()
        with self.lock:
            for old in [a for a, t in self.seen.items() if now - t > ACTIVE_SECONDS]:
                del self.seen[old]
            if address not in self.seen and self.cap is not None and len(self.seen) >= self.cap:
                return False
            self.seen[address] = now
            return True

    def count(self) -> int:
        now = time.monotonic()
        with self.lock:
            return sum(1 for t in self.seen.values() if now - t <= ACTIVE_SECONDS)


def counting_handler(base, players: Players):
    class Handler(base):
        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            if players.admit(self.client_address[0]):
                return True
            self.reject_before_reading(HTTPStatus.SERVICE_UNAVAILABLE)
            return False
    return Handler


class Extras:
    """The public listing and the relay of one host.py run."""

    def __init__(self, args, server, host):
        self.args, self.server, self.host = args, server, host
        self.players = Players(args.max_players)
        server.RequestHandlerClass = counting_handler(server.RequestHandlerClass, self.players)
        self.relay = None
        self.relay_code = ""
        self.publisher = None
        key = invite.parse_key(host.key)
        if args.relay:
            self.relay_code, token = relay_tunnel.load_relay_room(args.state, key)
            host.extra["relay"] = f"{self.relay_code} connecting"
            self.relay = relay_tunnel.RelayHost(args.relay, self.relay_code, token,
                                                ("127.0.0.1", server.server_port),
                                                max_peers=args.max_players or relay_tunnel.MAX_PEERS,
                                                on_status=self.relay_status)
        if args.public_address:
            host.extra["internet"] = f"{args.public_address} {host.code(args.public_address)}"
        if args.public:
            host.extra["public"] = "starting"
            self.publisher = lobby_board.Publisher(args.state, self.describe, self.public_status,
                                                   tag=args.lobby_tag,
                                                   relays=tuple(args.lobby_relay or lobby_board.RELAYS))

        host.more = self.status_lines

    def status_lines(self) -> dict[str, str]:
        """invite=: the one code to hand out (the launcher shows it)."""
        code, _ = self.reachable_code()
        return {"invite": code} if code else {}

    def start(self):
        if self.relay is not None:
            self.relay.start()
        if self.publisher is not None:
            if self.relay is not None:
                self.relay.connected.wait(5)  # list the relay code at once when that is the way in
            self.publisher.start()

    def relay_status(self, text: str):
        state, _, note = text.partition(" ")
        self.host.extra["relay"] = f"{self.relay_code} {state.split('=')[1]}"
        self.host.extra["relay_note"] = note
        self.host.write_status()
        if self.publisher is not None:
            self.publisher.poke()

    def public_status(self, text: str):
        self.host.extra["public"] = text
        self.host.write_status()

    def reachable_code(self) -> tuple[str, str]:
        """(code, "") for the address other players can reach, else ("", why not)."""
        if self.args.public_address:
            return self.host.code(self.args.public_address), ""
        opener = self.host.opener
        if opener is not None and opener.done.is_set() and opener.mapping.method and opener.public_ip:
            external = opener.mapping.external_ip
            if not external or is_public(external):
                return self.host.code(opener.public_ip), ""
        if self.relay is not None and self.relay.connected.is_set():
            return self.relay_code, ""
        if self.relay is not None:
            return "", "the relay is not connected and the router did not open the port"
        if opener is None:
            return "", ("opening the router port is off. If the port is open, start with --public-address "
                        "and this server's internet address")
        if not opener.done.is_set():
            return "", "waiting for the router"
        return "", opener.mapping.note or "the router did not open the port"

    def describe(self):
        code, why = self.reachable_code()
        if not code:
            return None, why
        return {"name": self.args.public, "code": code, "players": self.players.count(),
                "max_players": self.args.max_players, "version": self.args.port_version,
                "dedicated": bool(self.args.dedicated)}, ""

    def close(self):
        if self.publisher is not None:
            self.publisher.stop()
        if self.relay is not None:
            self.relay.stop()
