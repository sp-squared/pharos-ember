# Pharos Ember (Ⲫⲁⲣⲟⲥ Ⲉⲙⲃⲉⲣ)

A self-hosted Docker node that seeds rare open-knowledge torrents behind a VPN
and serves them offline through Kiwix.

Pharos Ember is a New Alexandria node: it helps keep open knowledge
collections alive. It seeds part of them over BitTorrent within a storage
quota you set, sends that traffic through a VPN, and serves the finished
books on your own machine through a Kiwix reader. It is built for openly
licensed and public-domain collections: Kiwix/Wikimedia ZIM files, Internet
Archive public-domain items (such as its Project Gutenberg collection), and
open datasets.

```
pharos-ember/
├── docker-compose.yml        gluetun + qbittorrent + archive-controller + kiwix-reader + ipfs + torznab
├── docker-compose.novpn.yml  test without a VPN account
├── .env.example              copy to .env
├── feeds.txt                 the sources the controller seeds from
├── gluetun/                  VPN layer: keys, port forwarding, port-sync, optional Tailscale (see gluetun/NOTES.md)
├── qbittorrent/              one-time setup script for qBittorrent (see qbittorrent/README.md)
├── kiwix/reader.sh           runs kiwix-serve on the finished books and reloads when they change
├── torznab/                  Torznab indexer for Prowlarr over open catalogs (see torznab/README.md)
├── seed-kits/                kits of open works this node builds and seeds itself (see seed-kits/README.md)
├── ipfs/init.sh              Kubo (IPFS) settings, applied at every start (see ipfs/README.md)
├── LICENSE                   GNU AGPL-3.0
└── controller/               the automation controller (Python)
    ├── Dockerfile
    ├── requirements.txt
    ├── app.py                main loop: quota, rare-first adds, Kiwix library
    ├── statedb.py            SQLite record of every torrent it added
    ├── qbit.py               qBittorrent Web API client
    ├── sources.py            reads feeds.txt (torrents, magnets, RSS/OPDS, Internet Archive)
    ├── torrentmeta.py        .torrent parsing and tracker scrapes
    ├── kiwix_library.py      writes library.xml (for Kiwix apps that still read it)
    └── tests/                unit tests (pytest)
```

## How it fits together

| Service | What it does | Network |
|---|---|---|
| `gluetun` | VPN gateway (WireGuard). Publishes the WebUI (8080) and Kubo's API (5001) and gateway (8082). Peers reach you through the VPN's forwarded port, not your router. | its own |
| `port-sync` | Keeps qBittorrent bound to the tunnel and listening on the port your VPN forwards. | through `gluetun` |
| `qbittorrent` | Downloads and seeds. Unfinished files stay in `library/incomplete`, finished ones go to `library/complete`. | through `gluetun`: no VPN, no traffic |
| `archive-controller` | Every hour: reads `feeds.txt`, asks trackers how many seeders each torrent has, adds the rarest ones until `MAX_STORAGE_GB` is used, and keeps a Kiwix `library.xml` of finished books. Only touches torrents in its own `archive-seed` category. | through `gluetun` |
| `ipfs` | Kubo (IPFS). Pins the seed kits so each book also has a permanent content address (CID), served at http://localhost:8082/ipfs/&lt;cid&gt; and by any IPFS gateway. WebUI at http://localhost:5001/webui. See `ipfs/README.md`. | through `gluetun` |
| `kiwix-reader` | Serves the finished `.zim` books at http://localhost:8081 and restarts kiwix-serve within a minute when books are added or removed (`kiwix/reader.sh`). | normal |
| `torznab` | A Torznab indexer at http://localhost:9090 for Prowlarr, built from open catalogs (Kiwix, Internet Archive, Project Gutenberg, Academic Torrents) listed in `torznab/sources.txt`. Only reads public catalogs, so it stays off the VPN. | normal |

Why the reader runs a script and not `kiwix-serve *.zim`: kiwix-serve reads
its list of books once at start, so new books never appeared without a
restart, and it could pick up half-downloaded files. `kiwix/reader.sh` serves
only `library/complete` (qBittorrent keeps partial files in `incomplete/`)
and restarts kiwix-serve when that set of books changes. It passes the files
directly, which works on kiwix-serve 3.x and 4.x; 4.0 dropped the old
`library.xml` format that `--library` used to read.

Seeding rules: share limits (ratio, seeding time) are off, so nothing stops
seeding on its own, and by default the controller never deletes anything. A
torrent with no seeders or a dead tracker keeps seeding, because archive
swarms depend on peers that come back now and then. Torrents with few seeders
are added first. If the node ever goes over `MAX_STORAGE_GB`, it stops the
unfinished torrents that pushed it over and restarts them once they fit
(`OVER_QUOTA_ACTION`). Removing well-seeded torrents to make room is off
unless you set `PRUNE_WELL_SEEDED=true`, and torrents tagged `alexandria-keep`
(or listed with `keep ` in `feeds.txt`) are never stopped or removed.

## Setup

### 1. Folders and settings

Copy `.env.example` to `.env` and fill it in.

**Linux, external drive at `/mnt/external-drive`:**

```bash
cp .env.example .env
id                     # put your uid/gid into PUID/PGID in .env
sudo mkdir -p /mnt/external-drive/alexandria
sudo chown "$(id -u):$(id -g)" /mnt/external-drive/alexandria
```

Keep `DATA_DIR=/mnt/external-drive/alexandria`. Make sure the drive is
mounted before Docker starts (an `/etc/fstab` entry with `nofail`), or the
containers will write into the empty mount point on your system disk.

**Windows with Docker Desktop:** set `DATA_DIR` to a folder on the drive with
forward slashes, for example `DATA_DIR=E:/alexandria`, and make sure that
drive is shared under Docker Desktop → Settings → Resources → File sharing
(the WSL 2 backend shares all drives by default). `PUID`/`PGID` can stay 1000.
Run the commands below in PowerShell from this folder.

**VPN:** fill in `VPN_SERVICE_PROVIDER`, `WIREGUARD_PRIVATE_KEY` and
`WIREGUARD_ADDRESSES` from your provider's WireGuard config. To seed rare
torrents well you want incoming connections, which needs a provider that
forwards a port (Proton VPN, PIA, PrivateVPN, Perfect Privacy); Mullvad no
longer does. `.env` sets `COMPOSE_FILE`, so every `docker compose` command
also loads `gluetun/docker-compose.gluetun.yml`. `gluetun/NOTES.md` explains
port forwarding, `gluetun/verify-vpn.sh` checks that traffic really leaves
through the VPN, and `gluetun/tailscale/` adds optional remote access.

### 2. Start qBittorrent first and set it up

```bash
docker compose up -d gluetun qbittorrent
python3 qbittorrent/setup_qbittorrent.py --env-file .env --check   # shows what it will change
python3 qbittorrent/setup_qbittorrent.py --env-file .env
```

(On Windows use `py` instead of `python3`.) The script reads the temporary
password that qBittorrent prints on first start, replaces it with
`QBIT_USER`/`QBIT_PASS` from `.env`, creates the `archive-seed` category and
turns off every share limit. Details are in `qbittorrent/README.md`.

To do the password by hand instead: `docker logs alexandria-p2p` shows the
temporary password; sign in at http://localhost:8080, go to **Tools → Options
→ WebUI → Authentication**, and set the password from `.env`.

qBittorrent blocks an address for a while after several wrong logins, so if
the controller logs `login failed`, fix `.env` and run
`docker compose up -d archive-controller` again, and don't let it retry with
a wrong password for long.

### 3. Start everything

```bash
docker compose up -d --build
docker compose ps
docker logs -f alexandria-controller
```

The controller logs each torrent it adds with its size and seeder count, and
a summary line each cycle. Books show up at http://localhost:8081 once their
download finishes. To see what it's tracking:

```bash
docker exec alexandria-controller python app.py status
docker exec alexandria-controller python app.py list
docker exec alexandria-controller python app.py events 30
```

To add the indexer to Prowlarr, set `TORZNAB_API_KEY` in `.env` and follow
`torznab/README.md`. Its first catalog build takes a few minutes; watch
`docker logs -f alexandria-torznab` or http://localhost:9090/health.

### Testing without a VPN

```bash
docker compose -f docker-compose.yml -f docker-compose.novpn.yml up -d --build
```

This leaves Gluetun out and connects qBittorrent from your own address, with
no kill switch. Use it to try the setup, then switch back.

## feeds.txt

One source per line; `#` starts a comment; `keep ` in front pins a line.

| Line | Meaning |
|---|---|
| `https://…/file.torrent` | one torrent |
| `magnet:?xt=urn:btih:…` | one magnet (added one at a time, because its size is unknown until its metadata arrives) |
| `https://…/feed` | an RSS, Atom or OPDS feed. The Kiwix catalog works: its `.zim.meta4` links become the `.zim.torrent` beside them |
| `https://…/list.txt` | a plain list of `.torrent` links |
| `ia:<identifier>` | one Internet Archive item's torrent |
| `ia-search:<query>` | Internet Archive items matching an advanced-search query (`IA_SEARCH_ROWS`, default 50) |

The example file seeds English ZIMs from the Kiwix catalog and Project
Gutenberg texts from the Internet Archive. Change `feeds.txt` at any time;
the controller reads it each cycle.

qBittorrent's settings, the controller's state and the Torznab catalog live
in Docker volumes (`qbit-config`, `controller-data`, `torznab-data`), not in
`DATA_DIR`: SQLite and qBittorrent's lock file don't work reliably on Docker
Desktop's Windows folder mounts. Only torrents and books go to `DATA_DIR`. `docker compose down` keeps them; `docker compose down -v`
deletes them.

## Settings (.env)

| Name | Default | Meaning |
|---|---|---|
| `DATA_DIR` | | where everything is stored |
| `ARCHIVE_CATEGORY` | archive-seed | qBittorrent category for the node's torrents; *arr apps ignore it |
| `MAX_STORAGE_GB` | 500 | total size of the controller's torrents (full size, not what's downloaded so far) |
| `MAX_TORRENT_GB` | 0 | skip single torrents bigger than this; 0 = no limit |
| `MIN_FREE_GB` | 20 | always leave this much free on the drive |
| `CHECK_INTERVAL_SECONDS` | 3600 | how often the controller runs |
| `PRUNE_WELL_SEEDED` | false | remove finished torrents with at least `PRUNE_SEEDERS` seeders to make room for rarer ones |
| `PRUNE_SEEDERS` | 10 | what counts as well seeded |
| `OVER_QUOTA_ACTION` | stop | over the quota: `stop` unfinished torrents, `remove` them (and well-seeded finished ones), or `none` |
| `TORZNAB_API_KEY` | | key Prowlarr uses for the indexer (required) |
| `TORZNAB_BIND` | 127.0.0.1 | 0.0.0.0 if Prowlarr runs on another machine |
| `TORRENT_PORT` | 6881 | BitTorrent port |
| `WEBUI_BIND`, `READER_BIND` | 127.0.0.1 | set to 0.0.0.0 to open the WebUI or reader to your LAN |
| `IPFS_GATEWAY_BIND` | 127.0.0.1 | same for the IPFS gateway (Kubo's API always stays on 127.0.0.1) |
| `IPFS_MAX_MEMORY`, `IPFS_GOMEMLIMIT` | 512MB, 900MiB | Kubo's memory for peer connections, and its overall soft limit (the container has 1 GB) |

The controller also sets a few qBittorrent options at start (unfinished files
in `incomplete/`, space claimed up front, no limit on seeding torrents, share
limits off). Set `CONFIGURE_QBIT=false` on the controller to stop that.

## Running the tests

```bash
pip install requests defusedxml libzim pytest
(cd controller && python -m pytest -q)        # 48 tests
(cd torznab && python -m pytest -q)           # 21 tests
python -m unittest discover -s qbittorrent/tests
python -m pytest seed-kits/tests -q
```

## What has been tested

- Controller: 48 unit tests (torrent parsing, tracker scrapes, feeds, quota
  and rare-first ordering, over-quota handling, pins, SQLite state, the Kiwix
  library against a real generated ZIM). Torznab: 21 tests. qBittorrent
  setup script: its own tests against a fake of the Web API.
- The merged compose files (main with the Gluetun layer, and the no-VPN
  override) pass `docker compose config`.
- End to end in Docker with qBittorrent 5.3.2 (`docker-compose.novpn.yml`):
  the controller logged in, read an RSS feed, added two torrents into the
  right folders and category, the finished ZIM seeded at 100 %, and
  `library.xml` listed it.
- `kiwix/reader.sh` with kiwix-serve 3.5 served a book (with a space in its
  file name), picked up a second one within its check interval, and waits
  quietly while there are no books; its syntax also passes BusyBox `sh`.
- Kubo 0.43.2 (`ipfs/kubo:release`) in a network shared with qBittorrent
  5.3.2, as under Gluetun (a stand-in owned the network, since there was no
  VPN account): both started, `seedkit.py all` built, seeded and pinned a test
  kit by filestore, the CIDs it computed matched Kubo's for every file and
  folder, and the gateway on 8082 served the files byte for byte. The
  Gluetun route itself is not tested with Kubo.
- On Windows 11 with Docker Desktop: Gluetun (Mullvad) connected, qBittorrent
  left through the VPN, the setup script configured qBittorrent, and the
  Torznab catalog imported Gutenberg and Kiwix (82,000+ items).

Not tested yet: the Gluetun VPN route (needs a VPN account), the
`ghcr.io/kiwix/kiwix-serve` image itself (the test used kiwix-serve 3.5
outside Docker), and the live Kiwix catalog and Internet Archive feeds.

## License

Copyright (C) 2026 Pharos Ember contributors.

Pharos Ember is free software, licensed under the GNU Affero General Public
License, version 3 or (at your option) any later version. See `LICENSE`.
If you run a modified version for other people over a network, you must offer
them its source code.
