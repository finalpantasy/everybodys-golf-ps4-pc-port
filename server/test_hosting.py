import argparse
import threading
import time
import unittest
from unittest import mock

import hosting
import invite


class PlayersTest(unittest.TestCase):
    def test_cap_turns_away_only_new_players(self):
        players = hosting.Players(2)
        self.assertTrue(players.admit("1.1.1.1"))
        self.assertTrue(players.admit("2.2.2.2"))
        self.assertFalse(players.admit("3.3.3.3"))
        self.assertTrue(players.admit("1.1.1.1"))
        self.assertEqual(players.count(), 2)

    def test_players_who_left_free_their_place(self):
        players = hosting.Players(1)
        with mock.patch("time.monotonic", return_value=1000.0):
            players.admit("1.1.1.1")
        with mock.patch("time.monotonic", return_value=1000.0 + hosting.ACTIVE_SECONDS + 1):
            self.assertEqual(players.count(), 0)
            self.assertTrue(players.admit("2.2.2.2"))

    def test_no_cap(self):
        players = hosting.Players(None)
        self.assertTrue(all(players.admit(f"10.0.0.{i}") for i in range(100)))


def parse(*argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--online", action="store_true")
    parser.add_argument("--bind")
    parser.add_argument("--state")
    hosting.add_arguments(parser)
    args = parser.parse_args(argv)
    parser.error = lambda message: (_ for _ in ()).throw(ValueError(message))
    hosting.check_arguments(parser, args)
    return args


class ArgumentsTest(unittest.TestCase):
    def test_dedicated_means_online(self):
        self.assertTrue(parse("--dedicated").online)

    def test_bad_values(self):
        for argv in (["--online", "--max-players", "0"], ["--online", "--public-address", "192.168.1.2"],
                     ["--public", "x"], ["--online", "--relay", "ftp://x"],
                     ["--online", "--relay", "https://r.example", "--bind", "192.168.1.2"]):
            with self.assertRaises(ValueError, msg=argv):
                parse(*argv)


class FakeHost:
    def __init__(self, opener=None):
        self.key = "1234567"
        self.opener = opener
        self.extra = {}
        self.more = None
        self.written = 0

    def code(self, address):
        return invite.encode(address, 48765, 0x1234567)

    def write_status(self):
        self.written += 1


class FakeOpener:
    def __init__(self, method="", external="", public="", note=""):
        self.done = threading.Event()
        self.done.set()
        self.mapping = mock.Mock(method=method, external_ip=external, note=note)
        self.public_ip = public


class FakeServer:
    server_port = 48765
    RequestHandlerClass = object


class ReachableTest(unittest.TestCase):
    def extras(self, opener=None, *argv):
        with mock.patch("lobby_board.load_key", return_value=bytes(31) + b"\x01"):
            return hosting.Extras(parse("--online", "--public", "Game", *argv), FakeServer(), FakeHost(opener))

    def test_router_opened_the_port(self):
        extras = self.extras(FakeOpener("upnp", "52.1.2.3", "52.1.2.3"))
        code, why = extras.reachable_code()
        self.assertEqual(invite.decode(code)[0], "52.1.2.3")
        fields, _ = extras.describe()
        self.assertEqual((fields["name"], fields["dedicated"], fields["players"]), ("Game", False, 0))
        self.assertEqual(extras.status_lines(), {"invite": code})

    def test_shared_address_is_not_listed(self):
        extras = self.extras(FakeOpener("upnp", "100.64.1.2", "52.1.2.4",
                                        note="The router opened the port, but its outside address is not public"))
        fields, why = extras.describe()
        self.assertIsNone(fields)
        self.assertIn("not public", why)

    def test_no_port_says_why(self):
        extras = self.extras(FakeOpener("", "", "52.1.2.4", note="The router did not open the port: forward it"))
        self.assertEqual(extras.describe(), (None, "The router did not open the port: forward it"))
        extras = self.extras(None)
        self.assertIn("--public-address", extras.describe()[1])

    def test_public_address_wins(self):
        extras = self.extras(None, "--public-address", "52.1.2.20", "--dedicated", "--max-players", "6")
        fields, _ = extras.describe()
        self.assertEqual(invite.decode(fields["code"])[0], "52.1.2.20")
        self.assertEqual((fields["dedicated"], fields["max_players"]), (True, 6))
        self.assertTrue(extras.host.extra["internet"].startswith("52.1.2.20 "))

    def test_relay_code_when_the_port_is_closed(self):
        with mock.patch("relay_tunnel.load_relay_room", return_value=("Y3VJ-7ZQK-PM6H-7Q76", "ab" * 32)):
            extras = self.extras(FakeOpener("", note="no port"), "--relay", "https://r.example")
        self.assertEqual(extras.describe()[0], None)
        extras.relay.connected.set()
        self.assertEqual(extras.describe()[0]["code"], "Y3VJ-7ZQK-PM6H-7Q76")
        extras.relay_status("relay=on The relay is connected.")
        self.assertEqual(extras.host.extra["relay"], "Y3VJ-7ZQK-PM6H-7Q76 on")


if __name__ == "__main__":
    unittest.main()
