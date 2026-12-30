# Gluetun VPN gateway

The VPN layer for the New Alexandria node. qBittorrent, the archive
controller and port-sync all use `network_mode: "service:gluetun"`, so the
WireGuard tunnel is their only way out.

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

There are three layers:

1. **Gluetun's firewall.** Outgoing traffic is dropped unless it goes through
   `tun0` (or is the WireGuard handshake itself). If the tunnel drops,
   nothing leaks while Gluetun reconnects.
2. **Shared network.** qBittorrent has no network of its own. If the Gluetun
   container stops, qBittorrent is left with only `lo`.
3. **Interface binding.** port-sync sets qBittorrent's network interface to
   `tun0`, so it won't use any other interface even if one appeared.

`verify-vpn.sh` checks the first two. It compares qBittorrent's public IP
with your own, takes `tun0` down inside Gluetun and checks that qBittorrent
can't reach the internet, then stops Gluetun and checks again.

To check by hand:

```
curl -s https://api.ipify.org; echo                                     # your IP
docker exec alexandria-p2p curl -s https://api.ipify.org; echo         # must differ
docker stop alexandria-vpn
docker exec alexandria-p2p curl -s --max-time 10 https://api.ipify.org || echo blocked
docker start alexandria-vpn
docker restart alexandria-p2p alexandria-controller alexandria-port-sync
```

The last line is needed because those containers were attached to the old
Gluetun container's network. Compose does this for you when *it* recreates
Gluetun (`restart: true` under `depends_on`), but not after a manual
`docker stop`/`start`.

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

For the qBittorrent task: when port forwarding is on, port-sync owns
`listen_port`. If `setup_qbittorrent.py` sets it back to `TORRENT_PORT`,
port-sync puts the forwarded port back within a minute.

## Remote access with Tailscale

Don't put Tailscale inside Gluetun's network. Both want to control routes and
firewall rules in the same network, and they get in each other's way. Two ways
that work:

**A. Tailscale on the host (simplest).** Install Tailscale on the machine,
keep `WEBUI_BIND=127.0.0.1`, then:
```
sudo tailscale serve --bg --https=443 http://127.0.0.1:8080
```

**B. Tailscale container beside Gluetun.** Add `TS_AUTHKEY` to `.env` and run:
```
docker compose -f docker-compose.yml -f gluetun/docker-compose.gluetun.yml \
               -f gluetun/tailscale/docker-compose.tailscale.yml up -d
```
It runs in userspace mode on the normal Compose network and proxies
`https://alexandria.<tailnet>.ts.net` to the WebUI and port 8443 to the Kiwix
reader. Turn on MagicDNS and HTTPS certificates in the Tailscale admin console
first. If the qBittorrent login says "Unauthorized" through Tailscale, untick
the WebUI's "Enable Cross-Site Request Forgery (CSRF) protection" option.

Either way, use `serve`, not `funnel`, so it stays on your tailnet.

## The ts-exit error

The screenshot shows `Error response from daemon: failed to create ...` and
the rest of the line is cut off, so the exact cause isn't visible. It came
from a different Compose project (network `exclusion_default`, containers
`vpn-gateway` and `ts-exit`), not from these files. To see the whole message:

```
docker compose up ts-exit 2>&1 | tail -n 5
```

Common causes for a Tailscale container next to Gluetun:

- `network_mode: service:vpn-gateway` together with `ports:` or `hostname:`
  on the Tailscale service. Docker refuses both for a container on another
  container's network.
- `/dev/net/tun` missing or the container lacking `NET_ADMIN` in kernel mode.
  Userspace mode (`TS_USERSPACE=true`) needs neither.
- A name that's already in use (`docker rm ts-exit` clears an old one).

If the goal of `ts-exit` was to make your other devices leave the internet
through the VPN (a Tailscale exit node), that's a different setup from remote
access. It means running Tailscale inside Gluetun's network, which runs into
the firewall conflict above.

## Tested here, and what needs your machine

Tested in the sandbox:
- `docker compose config` merges this file with the current main file, with
  and without the Tailscale file. The novpn override still works on its own,
  and a missing `WIREGUARD_PRIVATE_KEY` stops `up` with a clear message.
- `port-sync.sh` against a fake qBittorrent API: login, interface binding,
  forwarded port changes, two ports in the file, wrong password, and
  qBittorrent being down.
- `verify-vpn.sh` with a fake `docker` command, for both a working kill switch
  and a leaking one.

Needs your machine (no Docker daemon or VPN account here):
- the tunnel coming up with your key
- the forwarded port reaching qBittorrent
- the leak and kill-switch checks
- Tailscale serve reaching the WebUI
