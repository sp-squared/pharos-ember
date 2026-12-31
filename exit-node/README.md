# Tailscale exit node through a VPN (optional)

This folder runs a Tailscale **exit node** whose internet traffic leaves
through its own VPN tunnel. Pick it as the exit node on your phone or laptop
in the Tailscale app, and that device's traffic goes home over Tailscale and
then out through the VPN, wherever you are.

It has nothing to do with seeding and the Pharos Ember node doesn't need it.
It's here because it runs well on the same machine.

| Container | Image | What it does |
|---|---|---|
| `vpn-gateway` | Gluetun | Its own WireGuard tunnel to your VPN provider, with Gluetun's kill switch |
| `ts-exit` | Tailscale | Joins your tailnet as `home-exit` and offers itself as an exit node, inside `vpn-gateway`'s network |

`ts-exit` has no network of its own. If the tunnel is down, the exit node
has no way out, so a device using it loses its connection instead of
leaving from your home address.

## How it stays apart from the node

- **Its own Compose project** (`pharos-exit`), its own Gluetun and its own
  volumes. Starting or stopping it never touches the node's containers.
- **Its own WireGuard key.** One key can only hold one tunnel. If the exit
  node and the node use the same key, they keep knocking each other offline.
  So you make one more WireGuard config with your provider. With Mullvad
  that uses one more of your account's devices.
- **Its own setting names.** Everything in `exit-node/.env` starts with
  `EXIT_`. A terminal that has loaded the node's `.env` (VS Code can do
  that) can't slip the node's `WIREGUARD_PRIVATE_KEY` or `TS_AUTHKEY` into
  the exit node.
- **Tailscale inside Gluetun only here.** The node's own Gluetun must never
  have Tailscale in its network (see `gluetun/NOTES.md`). An exit node is the
  one case where that's the point, which is why it lives in its own project.

## What you need

- A VPN account that lets you make one more WireGuard config. The steps use
  Mullvad; any provider Gluetun supports works (set
  `EXIT_VPN_SERVICE_PROVIDER`).
- A Tailscale account, and the Tailscale app on the devices that will use
  the exit node.
- Docker with Compose (Docker Desktop on Windows or macOS).

## Setup

### 1. Make the two keys

1. **WireGuard config:** at your VPN provider, generate a new WireGuard
   config for a new device. On Mullvad's page: Multihop off, IPv4, tunnel
   traffic "Only IPv4"; the server and port in the file don't matter,
   because Gluetun only reads the key and the address and picks a server
   itself.
2. **Tailscale auth key:** in the Tailscale admin console, go to
   **Settings > Keys > Generate auth key**. Leave **Reusable** and
   **Ephemeral** off: the exit node joins once and then signs in from its
   saved state, and it should stay in your tailnet after a restart.

Keep both keys out of chats, issues and screenshots. If one gets out,
revoke it (remove the device at your VPN provider, revoke the key under
Settings > Keys) and make a new one.

### 2. Fill in `exit-node/.env`

```bash
cd exit-node
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
```

Open `.env` and fill in, with no quotes:

```
EXIT_WIREGUARD_PRIVATE_KEY=<PrivateKey from the new config>
EXIT_WIREGUARD_ADDRESSES=<the IPv4 part of Address, ending in /32>
EXIT_TS_AUTHKEY=<tskey-auth-... from step 1>
```

Set `EXIT_SERVER_COUNTRIES` (for example `USA`) or `EXIT_SERVER_CITIES` if
you want traffic to leave from a certain place. Gluetun picks a new server
from that list each time the tunnel connects, so the city can change after a
restart; it stays the same while connected. `.env` is in `.gitignore`.

### 3. Start it from a plain terminal

Use a new PowerShell or shell window, not a terminal that already has the
node's `.env` loaded:

```bash
docker compose up -d
docker logs vpn-gateway --tail 5     # wait for "Public IP address is ..."
docker logs ts-exit --tail 10        # should end without errors
```

`ts-exit` waits until the tunnel is healthy, which can take a minute.

### 4. Check that it has its own tunnel

The exit node's tunnel address must be the one from *its* config, not the
node's:

```bash
docker exec vpn-gateway ip -4 -o addr show tun0
docker exec alexandria-vpn ip -4 -o addr show tun0   # the node, if it's running
```

The two addresses must differ. The first one must match
`EXIT_WIREGUARD_ADDRESSES`.

### 5. Approve it as an exit node

Tailscale doesn't let a machine be an exit node until you approve it:

1. In the admin console, open **Machines** and find **home-exit**.
2. Open the **…** menu next to it, choose **Edit route settings**, tick
   **Use as exit node** and save.
3. In the same menu, choose **Disable key expiry**. Otherwise the exit node
   is signed out when its key expires (by default after 180 days) and
   needs a new auth key.

### 6. Use it and check it

On your phone or laptop, open the Tailscale app, choose **Exit node** and
pick **home-exit**. Then open a "what's my IP" page, or with Mullvad its
connection check at https://mullvad.net/en/check. It should show your VPN
provider's address, not your home's.

## Day to day

| What | Command (from `exit-node/`) |
|---|---|
| Status | `docker compose ps` |
| Where traffic leaves now | `docker logs vpn-gateway 2>&1 \| grep "Public IP"` |
| Restart (may pick a new server) | `docker compose up -d --force-recreate` |
| Stop | `docker compose down` (keeps the Tailscale login) |
| Remove completely | `docker compose down -v`, then remove `home-exit` in the admin console and the device at your VPN provider |

The images are pinned like the node's, and Dependabot checks this folder in
its weekly run.

## Troubleshooting

- **`vpn-gateway` keeps restarting with `ParseAddr("10.x.x.x")` or
  `parsing address`:** `.env` still has an example value. Put the real
  `/32` address from your config in `EXIT_WIREGUARD_ADDRESSES`.
- **`compose file "gluetun/docker-compose.gluetun.yml" set by COMPOSE_FILE
  environment variable is invalid`:** the terminal has the node's settings
  loaded. Open a plain terminal, or clear them first:
  ```powershell
  Remove-Item Env:COMPOSE_FILE, Env:COMPOSE_PATH_SEPARATOR -ErrorAction SilentlyContinue
  ```
  ```bash
  unset COMPOSE_FILE COMPOSE_PATH_SEPARATOR
  ```
- **Both tunnels show the same address in step 4, or one keeps dropping:**
  the two stacks share a WireGuard key. Make a new config for the exit node.
- **`ts-exit` never starts:** it waits for `vpn-gateway` to be healthy, so
  look at `docker logs vpn-gateway` first.
- **`ts-exit` log shows a login link instead of joining:** `EXIT_TS_AUTHKEY`
  was empty or already used. Put a new key in `.env` and run
  `docker compose up -d --force-recreate`.
- **home-exit doesn't show under Exit node on the phone:** it isn't
  approved yet (step 5).
- **`ts-exit` logs `netstack: could not connect to local backend server at
  [2a04:…]:443 … network is unreachable`:** a device using the exit node
  tried an IPv6 address. The tunnel carries IPv4 only (the WireGuard config
  is IPv4), so those connections fail and the device falls back to IPv4.
  It's harmless, and nothing leaks over IPv6.

## Already running an exit node from another folder?

Compose names the volumes after the project, so starting this folder makes
a fresh Tailscale login (a second machine in your tailnet) and a new tunnel.
To move an existing stack here and keep its login, start this folder with
the old project's name, for example `docker compose -p exclusion up -d`
(after `docker compose down` in the old folder), and rename the settings in
its `.env` to the `EXIT_` names. Or keep running it where it is.

## What has been tested

- This layout (Gluetun with Mullvad, Tailscale in userspace inside
  Gluetun's network, advertising an exit node) on Windows 11 with Docker
  Desktop, next to a running Pharos Ember node with its own Mullvad key: the
  tunnel connected, `home-exit` joined the tailnet, and after approval a
  phone using it left through a Mullvad US server.
- This exact file, with its `EXIT_` names and pinned images, on the same
  machine (started with `-p` to keep the earlier login): its tunnel had its
  own address, separate from the node's, and a phone on `home-exit` left
  through Mullvad.
- In CI: `docker compose config` with `.env.example` and placeholder keys;
  a missing key stops `up` with a clear message; the node's
  `WIREGUARD_PRIVATE_KEY` and `TS_AUTHKEY` in the shell are not used.
