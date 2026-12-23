# Playing online with friends

One player hosts and the others join with an invite code. No outside server or account is needed: the host's PC runs the game's online server and passes all game traffic between players. Only the host needs an open port.

Everyone needs the same release of the port (v0.1.3 or later) and their own set-up copy of the game.

## Host a game

1. Open the launcher and go to the Online tab.
2. Type a name in Your name. It is your online ID, and the name your game is listed under in Find games on my network.
3. Leave "Open the port on my router" ticked. The launcher asks your router to open the port (UPnP or NAT-PMP).
4. Press Host a game. The first start takes about a minute. When the server is ready, the tab shows an invite code such as `R2M0-255Y-FPT7-WP1X`.
5. Press Copy and send the code to your friends.
6. Press Play, then in the game pick Online, then Open Course.

Keep the launcher open while you host: closing it stops the server. Press Stop hosting when you are done.

The first time, Windows may ask whether Python may use the network. Allow it, or your friends can't connect.

## Join a game

1. Open the launcher and go to the Online tab.
2. Type a name in Your name. It is your online ID.
3. Paste the host's invite code into Join.
4. Press Play, then in the game pick Online, then Open Course.

On the same home network, Find games on my network lists the host, so you don't need the code.

To play offline again, clear the Join box.

## Which code to send

The main invite code works over the internet. Below it, the Online tab lists codes under "Same network or VPN":

- **home network:** for friends on the same Wi-Fi or router as you.
- **a VPN adapter** (Tailscale, ZeroTier and others): for friends on the same VPN. Use this when your router can't open the port. Copy adds a Tailscale code to the message by itself.

The invite code holds your public IP address. Send it only to people you want to play with.

## When friends can't connect

The Online tab says what went wrong. Work through these in order:

1. **The router didn't open the port.** Some routers have UPnP turned off. Turn UPnP on in your router's settings, or forward TCP port 48765 to the host's PC by hand. If you changed the Port box, forward that port instead.
2. **The firewall blocked it.** Allow Python through Windows Firewall for private and public networks, or answer Allow when Windows asks.
3. **Your internet provider shares one public address among many homes (CGNAT).** Port forwarding can't work then. Have everyone join one VPN such as Tailscale and use the VPN code from the Online tab.
4. **The code was copied wrong.** A valid code is four groups of four letters and digits. Copy it again with the Copy button.

Friends who join never need to open a port.

## Host without playing

To run the server on a PC that won't play, unpack the release there, set up the game files once, and run `tools\server\host-online.cmd`. It opens the router port and prints the invite codes. Close the window to stop it.

## Public games

To play with people you don't know, a host can list the game publicly.

- **Host:** tick "List my game publicly when I host" on the Online tab, then press Host a game. Anyone can then see your invite code, and with it your internet address. The tab says whether the game is listed. A game is listed only when other players can reach it: your router opened the port, or you use a relay (below).
- **Join:** press Find public games. Public games appear in the list marked `[public]`, with the number of players. Pick one, then press Play.

The list lives on free public Nostr relays (relay.damus.io, nos.lol, relay.primal.net and nostr.mom). Nobody needs to run a server for it. A listing lasts 3 minutes and the host renews it every minute, so a game that stops drops off the list within 3 minutes. Each install signs its listing with its own random key (`data\server\lobby-key.txt`). The key is not tied to you.

The listing is a Nostr event of kind 30765 with the tag `t=everybodys-golf-pc-lobby` (`server/lobby_board.py` has the details). `python -I tools\server\lobby_board.py list` prints the list in a console.

## When the port can't open: the relay

If your router can't open the port and you can't use a VPN, a relay can carry the game. The host's server and every joiner connect out to the relay, so nobody needs an open port. It is slower than a direct connection: every packet makes one more trip.

1. Everyone pastes the same relay address into the Relay box on the Online tab. There is no public relay yet. Someone has to deploy one (`relay/README.md`).
2. The host presses Host a game. When the router can't open the port, the invite code is a relay code, and the tab says friends join through the relay.
3. Friends paste the code into Join and press Play. The launcher starts the relay tunnel by itself.

A relay code works only with a relay. Older launchers can't use it.

### Relay capacity

A relay on Cloudflare's free plan carries only a few hours of play a day. The game sends a request and waits for the answer, over and over, so the message count depends on the delay between players and the relay. Measured on 2026-11-30 with two players in a round, through `wrangler dev` on one PC:

| Added delay | Messages into the relay per player per minute | Player-hours a day on the free plan |
|---|---|---|
| none | about 4,900 | about 7 |
| 80 ms | about 1,700 | about 19 |

The free plan allows 100,000 Durable Object requests a day, and 20 incoming WebSocket messages count as one request: 2,000,000 messages a day. Messages the relay sends out are free. Player-hours = 2,000,000 / (messages per player-minute x 60). Duration is not the limit: 13,000 GB-s a day is about 28 hours of one busy room at 128 MB. Players on real internet links, with more delay than a PC talking to itself, send fewer messages than the first row. When the day's requests run out, relay games stop until 00:00 UTC; direct and VPN games keep working.

## Run a volunteer server

A volunteer server runs the game's online server on a PC or cloud server where nobody plays. Players join it like any host, by invite code or from the public list.

### What you need from your own game

The server builds a few answers the game expects from the game's own program, so it needs files from your own copy:

- **`eboot.elf`** from your set-up game: `data\game\<name>\eboot.elf` in your release folder. The launcher writes it when you set up the game files. The server checks that it is the 1.17 version the port uses. Copy it to the server yourself. It is game code: never share it or put it where others can download it.
- **OpenSSL's libcrypto** for the Blowfish cipher: on Windows, `tools\server\libcrypto-4-x64.dll` from the release; on Linux, the system's `libcrypto.so.3`.
- **The server scripts:** the release's `tools\server` folder, or `server/` and `analysis/online/title-url-map.tsv` from this repository.
- **Python 3.10 or newer.** The release has one in `tools\python`. On Linux use the system's.

Nothing else from the game is needed: no saves, no other game files, no PSN account.

### Start it

On Windows, from the release folder (`--auto` finds the game and libcrypto):

```
tools\python\python.exe -I tools\server\host.py --auto --dedicated --public "Bob's server" --max-players 8
```

On Linux:

```
python3 -I host.py --dedicated --eboot ~/golf/eboot.elf --libcrypto /usr/lib/x86_64-linux-gnu/libcrypto.so.3 \
    --state ~/golf/state --public "Bob's server" --max-players 8 --public-address 203.0.113.10
```

- `--dedicated` hosts with no game on this PC and marks the listing as a server.
- `--public NAME` lists it publicly. Leave it out to share the code yourself.
- `--max-players N` turns new players away when N are playing (1 to 64).
- `--public-address` is the server's internet address, for a server whose router can't say it, such as a cloud server. Open TCP port 48765 first.
- `--port N` uses another port. `--relay URL` also takes joiners through a relay.

The invite codes are in `<state>/online.txt` and in the output. Players need the same release as the server's scripts.

### A free cloud server (Oracle Cloud)

Oracle Cloud's Always Free tier can run a volunteer server at no cost. What Oracle states (checked 2026-11-30 on its [Always Free Resources page](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)):

- Up to two VM.Standard.E2.1.Micro instances (AMD, 1/8 OCPU, 1 GB memory), or Ampere A1 (Arm) VMs with 1,500 OCPU hours and 9,000 GB hours a month, which Oracle says equals 2 OCPUs and 12 GB of memory.
- 10 TB of outbound data a month, and 200 GB of block volume storage in total.
- Always Free instances must be in your home region.
- Oracle may reclaim an instance that is idle for 7 days: 95th-percentile CPU under 20%, network under 20%, and (A1 only) memory under 20%. A quiet game server can count as idle.

The server needs little: one micro instance is enough for a few players. Python and libcrypto work on both AMD and Arm.

1. Create an Always Free VM with Ubuntu or Oracle Linux.
2. In the VM's subnet, add an ingress rule to the security list for TCP port 48765 from 0.0.0.0/0.
3. Open the port in the VM's own firewall too. Oracle Linux uses firewalld: `sudo firewall-cmd --permanent --add-port=48765/tcp && sudo firewall-cmd --reload`. On Oracle's Ubuntu images, Oracle says not to use UFW ([known issue](https://docs.oracle.com/en-us/iaas/Content/Compute/known-issues.htm)). Add the line `-A INPUT -p tcp -m state --state NEW -m tcp --dport 48765 -j ACCEPT` to `/etc/iptables/rules.v4`, above its `REJECT` lines, then run `sudo sh -c 'iptables-restore < /etc/iptables/rules.v4'`.
4. Copy the server scripts, `title-url-map.tsv` and your `eboot.elf` to the VM (for example with `scp`).
5. Start it as above, with `--public-address` set to the VM's public IP.

### Keep it running (systemd)

Save this as `/etc/systemd/system/golf-server.service`, with your user and paths:

```
[Unit]
Description=Everybody's Golf PC volunteer server
After=network-online.target
Wants=network-online.target

[Service]
User=golf
WorkingDirectory=/home/golf/golf/server
ExecStart=/usr/bin/python3 -I host.py --dedicated --eboot /home/golf/golf/eboot.elf \
    --libcrypto /usr/lib/x86_64-linux-gnu/libcrypto.so.3 --state /home/golf/golf/state \
    --public "Bob's server" --max-players 8 --public-address 203.0.113.10
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

On Arm (Ampere A1) the library is `/usr/lib/aarch64-linux-gnu/libcrypto.so.3`. Then run `sudo systemctl daemon-reload`, `sudo systemctl enable --now golf-server`, and `journalctl -u golf-server -f` to see its output. systemd stops it with SIGTERM, and the server takes its public listing down on the way out.

## What works and what doesn't yet

- Tested: two copies of the game on one PC joined by invite code through a real router, including with 80 ms of added lag. Both players meet in the same Open Course lobby, each with their own golfer and name tag.
- Tested: a volunteer server (`--dedicated`, no game on that PC) with two copies joining one Game Room and reaching the first tee; the server also runs on Linux.
- Tested: two copies through the relay on a local test copy of the Worker, with and without 80 ms of added lag, playing the same hole. When the host quits, the joiners' games go back to the island within seconds, and the public listing drops off within 3 minutes.
- Tested: two PCs in one room over Tailscale, playing 9 holes together, and 3 more with the other PC as host. Nobody dropped out.
- Not tested yet: players in two different homes, and a relay deployed on Cloudflare. If you try it, please open an issue and say how it went.
- The name tag over each golfer is that golfer's name from the player's save, not the launcher's Your name.
- Online play uses the game's own online modes. Sony's servers are not contacted, and no PSN account is used.
