# qBittorrent for archival seeding

This folder sets up the node's torrent engine so that archival torrents seed
for as long as the node runs, in their own category, apart from anything else
the same qBittorrent does (for example *arr apps).

In the node's own stack nothing here needs running by hand:
`docker compose up -d` does it all. Before qBittorrent starts, its container
runs `webui_login.py`, which writes `QBIT_USER`/`QBIT_PASS` from `.env` into
qBittorrent's settings, and when the controller starts it applies the
settings below through the Web API (`controller/archival.py`). Both change
nothing that is already right. `setup_qbittorrent.py` is for a qBittorrent
outside this stack, or to see the settings with `--check`.

| File | What it is |
|---|---|
| `webui_login.py` | Runs inside the qbittorrent container on every start (its `entrypoint` in docker-compose.yml): sets the WebUI login from `.env` as qBittorrent's own PBKDF2 hash, so it never starts with a temporary password. Never prints the password, never blocks the start. |
| `setup_qbittorrent.py` | Applies the settings below through qBittorrent's Web API. Safe to run again at any time. Python 3.8+, standard library only. |
| `compose.qbittorrent.yml` | The `qbittorrent` service, routed through Gluetun with `network_mode: "service:gluetun"`. |
| `tests/` | Tests for both, the setup script against a fake of qBittorrent 5.2's API: `python3 -m unittest discover -s qbittorrent/tests -v` |

## What the script sets

| Setting | Value | Why |
|---|---|---|
| Ratio, seeding time and inactive seeding time limits | off, `-1` | Nothing is ever stopped or removed for seeding "enough", even with 0 peers. Archive swarms depend on peers that come back now and then. |
| Share limits on every torrent in the category | `-1` (no limit) | Turning global limits on later still won't touch archive torrents. |
| Category `archive-seed` | saved in `/downloads/complete` | *arr apps only manage their own categories, so they ignore these. |
| Incomplete downloads | `/downloads/incomplete` | Partial files never sit next to finished books, so the Kiwix reader never sees them. |
| Pre-allocate disk space | on | Space is claimed when a torrent is added, so the quota math matches the disk. |
| Queue | 5 downloads at a time, unlimited uploads and active torrents | Finished torrents all keep seeding. |
| DHT, PeX, local peer discovery | on | Finds peers of quiet swarms whose trackers are gone. |
| Listening port | `TORRENT_PORT` (6881), fixed, UPnP off | Matches the port Docker publishes. |
| WebUI login | `QBIT_USER` / `QBIT_PASS` from `.env` | Replaces the temporary password the linuxserver image prints on first start. |
| Network interface | `QBIT_BIND_INTERFACE` if set (use `tun0` behind Gluetun) | A second kill switch: qBittorrent never uses another interface. |
| Speed limits | `QBIT_DOWNLOAD_LIMIT`, `QBIT_UPLOAD_LIMIT`, and `QBIT_ALT_*` for slower limits on a schedule (0 = no limit) | Seeding leaves room on your connection. The controller applies the same values each time it starts (see the main README's Bandwidth limits). |

It changes nothing else, and never touches torrents outside the category.

## Use (a qBittorrent outside the node's stack)

1. The node's docker-compose.yml already has the `qbittorrent` service. To build your own, copy the one from `compose.qbittorrent.yml` in the node's
   compose file (its ports go on the gluetun service, see the comments).
2. Make sure `.env` has `QBIT_USER` and `QBIT_PASS` (6+ characters).
   Optional extras for this script:
   ```
   ARCHIVE_CATEGORY=archive-seed   # category for archival torrents
   QBIT_BIND_INTERFACE=tun0        # only when qBittorrent runs behind Gluetun
   QBIT_CONTAINER=alexandria-p2p   # where to read the first-start password
   ```
3. Start the stack, then from the node folder run:
   ```
   python3 qbittorrent/setup_qbittorrent.py --env-file .env --check   # see what it would do
   python3 qbittorrent/setup_qbittorrent.py --env-file .env
   ```
   On Windows use `py` instead of `python3`. The script reads the temporary
   password from `docker logs alexandria-p2p` by itself. If it can't, copy the
   password from that log and add `--temp-pass <password>`.
4. Run it again whenever you like. A second run should say
   `nothing to change`.

`--restart-stopped` also restarts finished torrents in the category that are
stopped (for example by a ratio limit from before). It's off by default so it
never undoes a pause you made on purpose.

## Good to know

- **One category.** The node's docker-compose.yml passes `ARCHIVE_CATEGORY`
  (default `archive-seed`) to the controller as its `CATEGORY`, so the
  controller and this script use the same category.
- **Don't run cleanup tools on this client.** Tools such as qbit_manage that
  remove torrents with 0 seeders or "unregistered" trackers would delete
  exactly the rare items an archive node is for. If you use one for *arr
  categories, exclude `archive-seed`.
- **Failed logins lead to a ban.** qBittorrent bans an address for an hour
  after 5 failed logins. The script tries at most two logins per run.
- **VPN port forwarding.** If your VPN forwards a port, set `TORRENT_PORT` to
  it and run the script again (and publish that port on gluetun), so peers can
  reach you. Without a forwarded port the node still seeds, but only to peers
  that can accept incoming connections.
