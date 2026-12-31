# Gluetun VPN gateway

The VPN layer for the New Alexandria node. qBittorrent, the archive
controller, Kubo (IPFS) and port-sync all use `network_mode: "service:gluetun"`,
so the WireGuard tunnel is their only way out.

## Files

| File | What it is |
|---|---|
| `docker-compose.gluetun.yml` | Additions on top of the main `docker-compose.yml`: required WireGuard settings, tunnel name, port forwarding, published ports, restart-together rules, and the port-sync service |
| `port-sync.sh` | Binds qBittorrent to `tun0`, turns UPnP off, and keeps its listening port equal to the port your VPN forwards |
| `env.example.lines` | Lines for `.env.example` |
| `verify-vpn.sh` | Checks the tunnel and the kill switch on your machine |
| `tailscale/` | Optional remote access to the WebUI and the Kiwix reader |

## Setup

1. Copy the lines from `env.example.lines` into your `.env` and fill them in
   from your provider's WireGuard config file (`PrivateKey`, `Address`).
   `.env` holds your key, so keep it out of git.
2. Start everything from the node's top folder:
   ```
   docker compose -f docker-compose.yml -f gluetun/docker-compose.gluetun.yml up -d
   docker logs -f alexandria-vpn        # wait for "Public IP address is ..."
   ```
3. Run the checks:
   ```
   DATA_DIR=/mnt/external-drive/alexandria sh gluetun/verify-vpn.sh
   ```

## Kill switch: how it works

There are four layers:

1. **Gluetun's firewall.** Outgoing traffic is dropped unless it goes through
   `tun0` (or is the WireGuard handshake itself). If the tunnel drops,
   nothing leaks while Gluetun reconnects.
2. **Shared network.** qBittorrent has no network of its own. If the Gluetun
   container stops, qBittorrent is left with only `lo`.
3. **Interface binding.** port-sync sets qBittorrent's network interface to
   `tun0`, so it won't use any other interface even if one appeared.
4. **The controller's VPN guard** (`controller/vpnguard.py`). Every 15 s it
   checks that `tun0` is up and that Gluetun's own health check
   (127.0.0.1:9999 in the shared namespace) says healthy. If either fails for
   30 s (`VPN_GUARD_GRACE_SECONDS`), it stops every running torrent, yours
   too, tags them `alexandria-vpn-hold`, and skips its own cycles. When the
   tunnel is back it starts exactly those torrents again. With the tunnel up
   it also re-checks layer 3 and, with `VPN_PORT_FORWARDING=on`, that
   qBittorrent listens on the forwarded port: it fixes a mismatch itself,
   and stops the torrents if qBittorrent refuses or Gluetun has written no
   port for 5 minutes (`PORT_FORWARD_GUARD=warn` keeps them seeding and only
   logs it). Layers 1 and 2 already stop any leak; this one makes the state
   visible and keeps qBittorrent from retrying peers on a dead tunnel.
   `VPN_GUARD=false` turns it off (`docker-compose.novpn.yml` does).

See what the guard sees, any time:

```
docker exec alexandria-controller python app.py vpn
docker exec alexandria-controller python app.py events 20   # vpn-hold / vpn-release / vpn-fix
```

To watch it act, cut the tunnel for a minute (Gluetun may bring it back by
itself, so follow the controller's log while you wait):

```
docker exec alexandria-vpn ip link set tun0 down
docker logs -f alexandria-controller        # "VPN guard: stopped N torrent(s)" after ~30 s
docker exec alexandria-vpn ip link set tun0 up
                                            # "VPN guard: VPN is fine, started N held torrent(s) again"
```

`verify-vpn.sh` checks the first two, and asks the guard for its view. It compares qBittorrent's public IP
with your own, takes `tun0` down inside Gluetun and checks that qBittorrent
can't reach the internet, then stops Gluetun and checks again.

To check by hand:

```
curl -s https://api.ipify.org; echo                                     # your IP
docker exec alexandria-p2p curl -s https://api.ipify.org; echo         # must differ
docker stop alexandria-vpn
docker exec alexandria-p2p curl -s --max-time 10 https://api.ipify.org || echo blocked
docker start alexandria-vpn
docker restart alexandria-p2p alexandria-controller alexandria-port-sync alexandria-ipfs
```

The last line is needed because those containers were attached to the old
Gluetun container's network. Compose does this for you when *it* recreates
Gluetun (`restart: true` under `depends_on`), but not after a manual
`docker stop`/`start` or `docker restart alexandria-vpn`. Kubo also has its own
watchdog in `ipfs/init.sh`: once Gluetun's network namespace loses its default
route for about a minute, Kubo exits so Docker restarts it onto the current
namespace. If the WebUI says it can't connect to the Kubo RPC and suggests CORS
settings even though Kubo's container is "healthy", this stale namespace is
usually the cause.

## Port forwarding (incoming peers)

Without a forwarded port, you still seed, but only to peers that can accept
connections from you. For an archive node that matters, because many of the
people you'd seed to are behind home routers too.

- **Forwards a port:** ProtonVPN (paid plan, P2P servers), Private Internet
  Access, PrivateVPN, Perfect Privacy.
- **Does not:** Mullvad (removed it in 2023), so with Mullvad leave
  `VPN_PORT_FORWARDING=off`.
- **ProtonVPN:** set `VPN_PORT_FORWARDING=on` and `PORT_FORWARD_ONLY=on`, and
  turn on port forwarding (NAT-PMP) when you generate the WireGuard config on
  Proton's site.

Gluetun writes the port to `${DATA_DIR}/gluetun/forwarded_port`. port-sync
reads it every 60 seconds and sets qBittorrent's listening port. The provider
can change the port when the tunnel reconnects. `docker logs
alexandria-port-sync` shows each change.

When port forwarding is on, port-sync owns `listen_port`. If
`setup_qbittorrent.py` sets it back to `TORRENT_PORT`, port-sync puts the
forwarded port back within a minute.

## Remote access with Tailscale

Don't put Tailscale inside Gluetun's network. Both want to control routes and
firewall rules in the same network, and they get in each other's way. Two ways
that work:

**A. Tailscale container beside Gluetun (no install on the host).** Make an
auth key in the Tailscale admin console (Settings > Keys, Reusable and
Ephemeral off), put it in `.env` as `TS_AUTHKEY`, and add the file to
`COMPOSE_FILE` in `.env`:
```
COMPOSE_FILE=docker-compose.yml:gluetun/docker-compose.gluetun.yml:gluetun/tailscale/docker-compose.tailscale.yml
```
Then `docker compose up -d`. It joins your tailnet as its own node,
`pharos-ember` (set `TS_HOSTNAME` to change it), in userspace mode on the
normal Compose network, and forwards three ports, the same as on the host:

| Tailnet address | Goes to |
|---|---|
| `http://pharos-ember:9090` | search page (and the Torznab API, which still needs its key) |
| `http://pharos-ember:8081` | Kiwix reader |
| `http://pharos-ember:8082` | IPFS gateway, read-only (the search page links to it) |

The qBittorrent WebUI, Kubo's API and BitTorrent are not forwarded. Every
device in your tailnet can reach these ports unless your tailnet policy
says otherwise; nothing outside your tailnet can. It's plain HTTP inside
Tailscale's WireGuard tunnel, so it needs no HTTPS certificate. Once the
node has joined, the key isn't used again: it signs in from
`${DATA_DIR}/tailscale`, so you can delete the key from `.env`.

To also reach the WebUI, add `"8080": { "TCPForward": "gluetun:8080" }` to
`gluetun/tailscale/serve.json`.

**B. Tailscale on the host.** Install Tailscale on the machine, keep the
`*_BIND` settings on `127.0.0.1`, then:
```
tailscale serve --bg --tcp=9090 tcp://127.0.0.1:9090
tailscale serve --bg --tcp=8081 tcp://127.0.0.1:8081
tailscale serve --bg --tcp=8082 tcp://127.0.0.1:8082
```

Either way, use `serve`, not `funnel`, so it stays on your tailnet.

## Errors with a Tailscale container next to Gluetun

If `docker compose up` stops with `Error response from daemon: failed to
create ...` and the line is cut off, see the whole message with:

```
docker compose up tailscale 2>&1 | tail -n 5
```

Common causes:

- `network_mode: service:gluetun` together with `ports:` or `hostname:` on
  the Tailscale service. Docker refuses both for a container on another
  container's network.
- `/dev/net/tun` missing or the container lacking `NET_ADMIN` in kernel mode.
  Userspace mode (`TS_USERSPACE=true`, as in `tailscale/`) needs neither.
- A container name that's already in use (`docker rm <name>` clears an old
  one).

Using a VPN container as a Tailscale *exit node* (so your other devices leave
the internet through the VPN) is a different setup from remote access. It
means running Tailscale inside the VPN container's network, which runs into
the firewall conflict above, so it lives in its own Compose project, apart
from this node, with its own WireGuard key: see `exit-node/README.md`. It
needs one more WireGuard config from your provider (never this node's key)
and your approval as an exit node in the Tailscale admin console.

## What has been tested

Tested without a VPN account:
- `docker compose config` merges this file with the current main file, with
  and without the Tailscale file. The novpn override still works on its own,
  and a missing `WIREGUARD_PRIVATE_KEY` stops `up` with a clear message.
- `port-sync.sh` against a fake qBittorrent API: login, interface binding,
  forwarded port changes, two ports in the file, wrong password, and
  qBittorrent being down.
- `verify-vpn.sh` with a fake `docker` command, for both a working kill switch
  and a leaking one.

Needs a real VPN account to check:
- the tunnel coming up with your key
- the forwarded port reaching qBittorrent
- the leak and kill-switch checks
- Tailscale serve reaching the search page and the reader
