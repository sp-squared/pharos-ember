<p align="center">
  <img src="./assets/logo.png" alt="Pharos Ember Logo" width="220" />
</p>

# Pharos Ember (Ⲫⲁⲣⲟⲥ Ⲉⲙⲃⲉⲣ)

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](./LICENSE)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](https://www.docker.com/)
[![Python 3.15](https://img.shields.io/badge/Python-3.15-3776AB.svg)](https://www.python.org/)
[![Kiwix](https://img.shields.io/badge/Kiwix-Offline%20Reader-green.svg)](https://kiwix.org/)
[![IPFS](https://img.shields.io/badge/IPFS-Kubo-65C2CB.svg)](https://ipfs.tech/)
![New Alexandria: Open Knowledge](https://img.shields.io/badge/New%20Alexandria%3A%20Open%20Knowledge-8A2BE2.svg)

A self-hosted Docker node that seeds rare open-knowledge torrents behind a VPN and
serves them offline through Kiwix.

<p align="center">
  <img src="./assets/library-server.png" alt="Pharos Ember Digital Lighthouse Server" width="750" />
</p>

Pharos Ember is a New Alexandria node: it helps keep open knowledge
collections alive. It seeds part of them over BitTorrent within a storage
quota you set, sends that traffic through a VPN, and lets you read the
finished books on your own machine: Kiwix ZIMs in a Kiwix reader, EPUBs,
PDFs and text files from the search page. It is built for openly
licensed and public-domain collections: Kiwix/Wikimedia ZIM files, Internet
Archive public-domain items (such as its Project Gutenberg collection), and
open datasets.

```
pharos-ember/
├── docker-compose.yml        gluetun + qbittorrent + archive-controller + kiwix-reader + ipfs + torznab
├── docker-compose.novpn.yml  test without a VPN account
├── .env.example              copy to .env
├── feeds.txt                 the sources the controller seeds from
├── peers.txt                 other Pharos Ember nodes this node reads (node sharing)
├── exit-node/                optional Tailscale exit node through its own VPN tunnel (see exit-node/README.md)
├── gluetun/                  VPN layer: keys, port forwarding, port-sync, optional Tailscale (see gluetun/NOTES.md)
├── qbittorrent/              WebUI login at start, optional setup script (see qbittorrent/README.md)
├── kiwix/reader.sh           runs kiwix-serve on the finished books and reloads when they change
├── torznab/                  Torznab indexer for Prowlarr over open catalogs (see torznab/README.md)
├── seed-kits/                kits of open works this node builds and seeds itself, or packs from your own folder (see seed-kits/README.md)
├── homelab/                 one-click templates for CasaOS, Umbrel and Unraid (see homelab/README.md)
├── ipfs/init.sh              Kubo (IPFS) settings, applied at every start (see ipfs/README.md)
├── LICENSE                   GNU AGPL-3.0
├── CONTRIBUTING.md           tests and how to send changes
├── SECURITY.md               reporting a security problem, keeping your node safe
└── controller/               the automation controller (Python)
    ├── Dockerfile
    ├── requirements.txt
    ├── app.py                main loop: quota, rare-first adds, Kiwix library
    ├── statedb.py            SQLite record of every torrent it added
    ├── qbit.py               qBittorrent Web API client
    ├── sources.py            reads feeds.txt (torrents, magnets, RSS/OPDS, Internet Archive)
    ├── torrentmeta.py        .torrent parsing and tracker scrapes
    ├── descriptor_fetch.py   ATor catalogue and .torrent descriptor cache
    ├── magnet_descriptor_fetch.py  resumable metadata-only v1 magnet retrieval
    ├── torrent_inventory.py  recursive v1/v2/hybrid metadata and MD5 mapping
    ├── scratch_worker.py     bounded, resumable legacy-shard hashing
    ├── index_join.py         out-of-core DuckDB joins to Parquet metadata
    ├── libhash.py            finished-library hashing and BEP 52 Merkle roots
    ├── kiwix_library.py      writes library.xml (for Kiwix apps that still read it)
    ├── manifest.py           node-manifest.json: what this node shares, for other nodes
    ├── publish.py            publishes the manifest over IPFS (IPNS) with FEDERATION_PUBLISH
    ├── kubo.py               Kubo (IPFS) RPC API client
    ├── peers.py              reads the manifests of the nodes in peers.txt (and, opt-in, their friends)
    ├── alerts.py             rescue alerts over IPFS PubSub (opt-in)
    ├── content.py            content keys, so the same files aren't downloaded twice
    ├── archival.py           qBittorrent's archival settings, applied at every start
    ├── doctor.py             `python app.py check`: VPN, qBittorrent, Kubo and Kiwix in one pass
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
| `torznab` | The search page at http://localhost:9090, over the catalog, the books already on this node and the text inside its Kiwix books; the status page at http://localhost:9090/status and the alerts; and a Torznab indexer at http://localhost:9090/api for Prowlarr. The catalog is built from open catalogs (Kiwix, Internet Archive, Project Gutenberg, Academic Torrents) listed in `torznab/sources.txt`. Only reads public catalogs, so it stays off the VPN; it reads the library folder read-only. | normal |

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
are added first (and, when you list other nodes in `peers.txt`, those held by
the fewest of them; see [Node manifest](#node-manifest-sharing-with-other-nodes)). If the node ever goes over `MAX_STORAGE_GB`, it stops the
unfinished torrents that pushed it over and restarts them once they fit
(`OVER_QUOTA_ACTION`). Removing well-seeded torrents to make room is off
unless you set `PRUNE_WELL_SEEDED=true`, and torrents tagged `alexandria-keep`
(or listed with `keep ` in `feeds.txt`) are never stopped or removed. See
[Rotation, collections and rare torrents in IPFS](#rotation-collections-and-rare-torrents-in-ipfs).

### Rotation, collections and rare torrents in IPFS

**Rotation** (`PRUNE_WELL_SEEDED`). When a dying torrent, one with 1 to
`PRUNE_FOR_SEEDERS` (2) seeders, doesn't fit in what's left of the quota, the
controller can remove finished torrents that have at least `PRUNE_SEEDERS`
(10) seeders elsewhere to make room, most-seeded first, and only as many as
it needs. Before removing one it reads the torrent's trackers in qBittorrent:
at least one must be working now and report that many seeders, so a dead
tracker's old count never gets a torrent deleted. A torrent with 0 seeders
never makes room (nothing could download it). It never removes torrents
pinned with `keep`, seed kits, torrents you put in its category by hand, or
torrents it pinned in IPFS. A removed torrent stays out for
`REMOVED_COOLDOWN_DAYS` (30) and can come back after that if it becomes rare.

- `false` (default): never removes anything to make room.
- `dry-run`: logs what it would remove, once a day per torrent, and removes
  nothing. Try this first.
- `true`: removes.

`python app.py evictions` lists every torrent removed to make room or for the
quota (and, in dry-run, what it would remove), with the seeder count and size.

**Collections** in `feeds.txt`. A line `collection NAME SIZE` gives the
sources under it, up to the next collection line, at most SIZE: a share of
`MAX_STORAGE_GB` (`60%`) or a size (`200GB`, `1.5TB`). Once a collection's
torrents take up that much, nothing more is added from it, so a huge Kiwix
catalog can't starve a small book collection. When a dying torrent doesn't
fit because its own collection is full, rotation only removes torrents from
that same collection. Lines above the first collection line belong to none.
Collections only limit what is added; lowering one never deletes anything
(the torrents already there stay, and the collection waits until it is under
its size). A magnet's size is only known once it starts, so it can take a
collection a little over. `python app.py collections` shows each one's size
and use. A collection line it can't read is logged, and the sources under it
are skipped until it is fixed, so a typo never lifts a limit.

**Rare torrents in IPFS** (`IPFS_PIN_RARE=true`, off by default). Many old
Internet Archive and open-data torrents have dead trackers. The controller
reads each finished torrent's trackers through qBittorrent's API at most once
every `SWARM_CHECK_HOURS` (24) and counts it as rare when no tracker works and
DHT/PeX show few seeders, or when every count is `IPFS_RARE_SEEDERS` (2) or
fewer. It then pins it in Kubo by reference (the same filestore as the seed
kits: Kubo indexes the library files, it doesn't copy them) and lists its CID
in the node manifest, so any IPFS node or gateway can fetch it even if the
swarm is gone. One a cycle (`IPFS_PIN_PER_CYCLE`), each at most
`IPFS_PIN_ITEM_MAX_GB` (20) and `IPFS_PIN_TOTAL_MAX_GB` (200) in all, because
Kubo reads every byte once. A pinned torrent is never rotated out, and if it
leaves qBittorrent anyway its pin is removed. `python app.py list` marks
pinned ones `ipfs`.

qBittorrent's API has no swarm-wide DHT count: its DHT and PeX rows count
the peers it is connected to now, and a finished torrent rarely stays
connected to other seeders. So DHT can show a swarm is alive, but zero there
doesn't prove it's dead; working trackers decide when there are any.

## Node manifest (sharing with other nodes)

![Pharos Ember Node Network Status](./assets/scroll-status.png)

Each cycle the controller also writes `node-manifest.json` in its state volume...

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

**Windows with Docker Desktop:** in PowerShell, from this folder:

```powershell
Copy-Item .env.example .env
notepad .env
```

Set `DATA_DIR` to a folder on a drive with room, with forward slashes, for
example `DATA_DIR=E:/alexandria`. Keep it outside this repo folder and off a
nearly full `C:` drive. Make sure that drive is shared under Docker Desktop →
Settings → Resources → File sharing (the WSL 2 backend shares all drives by
default). `PUID`/`PGID` can stay 1000. Run the commands below in PowerShell
from this folder, in a plain PowerShell window rather than a VS Code terminal
(see [Troubleshooting](#troubleshooting)).

On both systems, set `TZ` to your own time zone (for example
`Europe/Berlin`) and pick passwords and keys of your own; `.env.example` has
none filled in.

**VPN:** fill in `VPN_SERVICE_PROVIDER`, `WIREGUARD_PRIVATE_KEY` and
`WIREGUARD_ADDRESSES` from your provider's WireGuard config. To seed rare
torrents well you want incoming connections, which needs a provider that
forwards a port (Proton VPN, PIA, PrivateVPN, Perfect Privacy). Mullvad
works for the tunnel but stopped forwarding ports in 2023, so with Mullvad
leave `VPN_PORT_FORWARDING=off`: you still seed, only to fewer peers. If you
also use your VPN account elsewhere (on your router, say), make a separate
WireGuard key for this node so the two don't knock each other off. `.env` sets `COMPOSE_FILE`, so every `docker compose` command
also loads `gluetun/docker-compose.gluetun.yml`. `gluetun/NOTES.md` explains
port forwarding, `gluetun/verify-vpn.sh` checks that traffic really leaves
through the VPN, and `gluetun/tailscale/` opens the search page and reader on
your own devices over Tailscale (see gluetun/NOTES.md).

**Optional exit node:** `exit-node/` runs a Tailscale exit node whose
traffic leaves through a VPN tunnel of its own, so your phone or laptop can
use your VPN from anywhere. It's a separate Compose project with its own
`.env`, needs a second WireGuard key (never the node's) and an approval in
the Tailscale admin console. See `exit-node/README.md`.

### 2. Start everything

```bash
docker compose up -d --build
docker compose ps
docker logs -f alexandria-controller
```

That's the whole setup. Before qBittorrent starts, its container writes
`QBIT_USER`/`QBIT_PASS` from `.env` into qBittorrent's settings
(`qbittorrent/webui_login.py`), so it never starts with a temporary password.
When the controller starts it applies the rest: the `archive-seed` category,
no share limits, unfinished files in `incomplete/`, and the speed limits
from `.env`. Both run on every start and change nothing that is already
right, so `docker compose up -d` is safe to run again at any time. To change
the WebUI password, change `QBIT_PASS` in `.env` and run
`docker compose up -d`: qBittorrent is recreated with the new one.

`feeds.txt` starts with three small books (about 620 MB together, see
[feeds.txt](#feedstxt)), so the first downloads finish within minutes and
open in the Kiwix reader at http://localhost:8081.

The controller logs each torrent it adds with its size and seeder count, and
a summary line each cycle, such as "37 item(s) on the node, 2 of them Kiwix
ZIMs in the reader". Every finished item shows up on the search page at
http://localhost:9090; Kiwix ZIMs also open in the Kiwix reader at
http://localhost:8081. EPUBs, PDFs and Internet Archive folders (such as the
Project Gutenberg items) can't open in Kiwix, so they open from the search
page. To see what it's tracking:

```bash
docker exec alexandria-controller python app.py status
docker exec alexandria-controller python app.py list
docker exec alexandria-controller python app.py events 30
```

`qbittorrent/setup_qbittorrent.py` still works for a qBittorrent outside this
stack, or to see qBittorrent's settings with `--check` (`qbittorrent/README.md`).

### 3. Check the node

```bash
docker compose exec archive-controller python app.py check
```

One pass over everything, changing nothing. Each line says PASS, WARN or
FAIL, with what to do about a failure:

- **VPN:** the tunnel (`tun0`) is up in the network the controller shares
  with qBittorrent and Kubo, traffic leaves through it (it shows the public
  IP), qBittorrent is bound to it, and trackers see that same address.
- **qBittorrent:** the login from `.env` works, and the category and
  archival settings are in place.
- **IPFS (Kubo):** the RPC API answers, with its version, peer ID and peers.
- **Kiwix reader:** the reader is alive, kiwix-serve answers, and it serves
  the same ZIM books that are finished on disk (or reloads within a minute).

To also check that the node's traffic never uses your own IP, give it your
public IP from outside the containers. In PowerShell:

```powershell
$myip = (Invoke-RestMethod https://api.ipify.org)
docker compose exec archive-controller python app.py check --home-ip $myip
```

On Linux: ``docker compose exec archive-controller python app.py check --home-ip "$(curl -s https://api.ipify.org)"``.
The exit code is 1 when anything failed, so it also fits a script or a
cron job. `gluetun/verify-vpn.sh` goes further: it cuts the tunnel on purpose
to test the kill switch.

## Node manifest (sharing with other nodes)

Each cycle the controller also writes `node-manifest.json` in its state
volume: a short list of what this node shares, so that Pharos Ember nodes
can later compare what they hold and fill each other's gaps. For now it is
only written here; nothing is published or sent anywhere yet.

```bash
docker exec alexandria-controller python app.py manifest
```

It lists only finished torrents in the `archive-seed` category: each one's
infohashes (v1, and v2 when the torrent has one), size, the kind of source
(`kiwix`, `ia`, `kit` or `torrent`), whether this node pins it, and the IPFS
CID of seed kits; and for each seed kit its magnet link, folder CID and the
SHA-256 of its `MANIFEST.sha256`. It leaves out the names of works and
folders, local paths, the quota and free space, `feeds.txt`, IP addresses and
VPN settings, and anything still downloading. The file is only rewritten
when what it lists changes.

### Publishing it over IPFS

Set `FEDERATION_PUBLISH=true` in `.env` and run `docker compose up -d` to
publish the manifest, so other nodes can read it. Kubo (the `ipfs` service)
must be running. On the next cycle the controller makes an IPFS key called
`pharos-ember-node` in Kubo (once; it stays in Kubo's volume), adds the
manifest to Kubo, pinned, and points the key's IPNS name at it. Kubo signs
that record with the key, so nobody else can publish under this address. It
publishes again when the manifest changes, and at least every
`FEDERATION_REPUBLISH_HOURS` (12) so the record stays alive.

```bash
docker exec alexandria-controller python app.py node
```

shows the node's address (`k51...`) and the last publish. Give the address
to the people whose nodes should read yours; they can read the manifest with
`ipfs name resolve /ipns/<address>`, or open
http://localhost:8082/ipns/&lt;address&gt; on their own node. Reading other nodes'
manifests is the next stage.

What publishing reveals: the IPFS network sees that this key exists and serves
this list, from the VPN's address, the same way torrent peers already see
what you seed. To stop publishing, set `FEDERATION_PUBLISH=false` and also
delete the key with `docker exec alexandria-ipfs ipfs key rm pharos-ember-node`,
because Kubo keeps republishing the record of every key it holds. The record
then expires within 48 hours. Turning publishing on again makes a new key, so
the node gets a new address.

### Peers: reading other nodes

List the nodes you want to read in `peers.txt`, one per line: a short name,
the node's address (from `python app.py node` on that node) and `coverage`
or `mirror`:

```
friend-pc     k51qzi5uqu5d...    coverage
```

Each cycle the controller resolves the addresses through Kubo, reads the
manifest each one points to and checks it strictly: the right schema and
only the fields this version writes, the node it names must be the address
you listed, a time that isn't in the future, valid infohashes and CIDs, no
repeats, and at most `PEER_MAX_MB` (4 MB, refused while it downloads) and
50,000 items. Up to 10 malformed entries (or 1%) are skipped; more, and the
whole list is refused. What passes is kept in its database. A node that
can't be reached keeps its last good list; an older list than the one already
read is refused.

**Who wrote a list.** The address in `peers.txt` is the node's public key.
Kubo only accepts an IPNS record signed by that key, and the record points to
the list's CID, which is the hash of its bytes, so nobody else can publish
under the address or change the list. The controller resolves the address
one step only: the record must point straight at a list, not on to another
IPNS name. That is why there is no separate signature inside the manifest:
it would be the same key proving the same thing.

**Limits.** At most `PEER_READS_PER_CYCLE` (20) nodes are read per cycle,
the ones read longest ago first, and none more often than
`PEER_READ_INTERVAL_MINUTES` (55). A node that keeps failing is tried less
often (after the second failure in a row the wait doubles, up to a day) and
back to normal once it answers. All lists together hold at most
`PEER_MAX_TOTAL_ITEMS` (200,000) entries; a list that would go over is
refused and that node's last good list kept. Nodes you take out of `peers.txt` are forgotten
on the next cycle. Reading works whether or not this node publishes its own
list, but needs the `ipfs` service running.

```bash
docker exec alexandria-controller python app.py peers
```

shows each node, when it was last read, how many items and seed kits it
lists, and how many of those this node holds too.

### Filling gaps: fewest copies first

The controller uses those lists to decide what to add next from its **own**
`feeds.txt`: pinned (`keep`) works first, as before; then the works held by
the fewest other nodes; then, among works with the same count, the ones with
the fewest seeders in their swarm. A work that `FEDERATION_TARGET_COPIES`
(3) or more other nodes already hold counts as covered and waits behind the
rest. Only nodes read within `PEER_STALE_DAYS` (7) count. The log notes how
many other nodes hold each work it adds.

This only changes the order. A peer's list never makes this node add
something its own feeds don't list, and it never makes it remove anything:
`PRUNE_WELL_SEEDED` still looks only at swarm seeders, because a node's list
is its own claim. `FEDERATION_TARGET_COPIES=0` turns the ordering off.

### Mirror peers: adding what trusted nodes hold

A node marked `mirror` in `peers.txt` can also make this node add works that
its own feeds don't list. Only mark nodes you trust: this node then seeds
what they list, so their lists should hold only openly licensed and
public-domain works, like your own feeds. The controller adds them by magnet,
after the works from your own feeds that no other node holds, and:

- at most `PEER_IMPORT_MAX_GB` in all (default: 10% of `MAX_STORAGE_GB`; 0
  turns mirror imports off) and `PEER_IMPORT_MAX_PER_CYCLE` (5) per cycle;
- never removes anything to make room for them, and never adds one you
  removed by hand;
- never from `coverage` nodes, or from nodes not read within `PEER_STALE_DAYS`.

Each one is recorded with `peer:<name>` as its source (`python app.py list`)
and counts against `MAX_STORAGE_GB` like any other torrent. Its size comes from
the peer's list until qBittorrent has the real one; if a peer understated it,
`OVER_QUOTA_ACTION` handles it as for any magnet.

**Seed kits from mirror peers** are checked once they finish: the kit's
`MANIFEST.sha256` must hash to the SHA-256 the peer published, and every file
it lists must match. A kit that fails is stopped and held (`kit check failed`
in `python app.py list`) and is not restarted on its own. A kit that passes is
seeded like any other torrent. The controller doesn't pin it in IPFS; when the
kit's definition is in `seed-kits/` (as `alexandria-seed-v1` is),
`seedkit.py ipfs --kit seed-kits/<kit>.json --env-file .env` pins it by
reference, without a second copy.

Peers find each other through `peers.txt`: there is no public directory, so
only nodes you list are read, unless you turn on friends of friends below.

### Friends of friends (opt-in)

Two settings, both off by default, let nodes find the nodes their peers read:

- `FEDERATION_GOSSIP_SHARE=true`: your manifest also lists the IPNS addresses
  of the nodes in your `peers.txt` that you read within `PEER_STALE_DAYS`.
  Only addresses: never the names you gave them, never nodes you only found
  through others. Add `private` after the trust word on a line in
  `peers.txt` to keep that node out of the list. Turning this on shows anyone
  who reads your manifest which nodes you read.
- `FEDERATION_GOSSIP=true`: your node also reads the nodes that your peers
  share, up to `FEDERATION_GOSSIP_DEPTH` hops past `peers.txt` (1, the
  default, means friends of friends; 3 at most), at most
  `FEDERATION_GOSSIP_MAX_PEERS` (20) in all and `FEDERATION_GOSSIP_PER_PEER`
  (10) from any one peer's list. They are read under the same limits as your
  own peers (size, `PEER_READS_PER_CYCLE`, back-off, `PEER_MAX_TOTAL_ITEMS`),
  after them.

A node found this way is always `coverage`, whatever its sharer calls it: its
list only changes the order in which your node adds works from its own
`feeds.txt`, and it can never make your node download anything. `mirror`
stays something you grant by hand in `peers.txt`. Found nodes show in
`python app.py peers` with "found through <name>", and are forgotten once no
peer shares them (or when you turn `FEDERATION_GOSSIP` off). A node you also
list in `peers.txt` keeps the trust you gave it.

A peer could share made-up nodes that claim to hold works, so those works
look better covered and wait behind others. The per-peer and total caps keep
that small, and it only changes the order.

### Rescue alerts (opt-in)

With `FEDERATION_ALERTS=true`, nodes tell each other in real time when a work
is down to its last seeder, over IPFS PubSub (topic `pharos-ember/rescue/1`):

- **Sending** (also needs `FEDERATION_PUBLISH=true`): when qBittorrent's
  tracker count for one of your torrents says one seeder is left (usually
  your node, once it has finished it), the controller sends one alert, signed
  with the node's `pharos-ember-node` key, then at most one per
  `FEDERATION_ALERT_REPEAT_HOURS` (24), and at most 10 per cycle. An alert
  holds what your manifest already shows about the work (infohashes, size,
  kind), how many seeders are left and when. No names or paths.
- **Receiving**: the controller keeps a PubSub subscription open. It keeps an
  alert only when it comes from a node it reads (listed or found), the
  signature matches that node's address, the alert is less than a day old,
  and that node sent fewer than `FEDERATION_ALERT_MAX_PER_HOUR` (20) in the
  last hour.
- **What an alert does**: for `FEDERATION_ALERT_DAYS` (3) the work is added
  before anything else in your own `feeds.txt` except pinned works, and if a
  `mirror` peer holds it, before its other imports, still inside
  `PEER_IMPORT_MAX_GB` and `PEER_IMPORT_MAX_PER_CYCLE`. An alert can't make
  your node download a work that neither your feeds nor a mirror peer list,
  and it never removes anything. An alert about a work your node could add
  starts the next cycle early, at most every `ALERT_MIN_CYCLE_SECONDS` (600).

Kubo's PubSub is experimental and off by default in the pinned version
(v0.43.2, `Pubsub.Enabled`); `ipfs/init.sh` turns it on with
`FEDERATION_ALERTS=true` and off again without it, so run
`docker compose up -d` after changing it. PubSub messages are visible to
anyone on the topic and come from the VPN's address, like the IPNS record.
`docker exec alexandria-controller python app.py alerts` shows what came in
and what your node sent.

### Not downloading the same files twice

Two feeds (or a feed and a mirror peer) can offer the same ZIM in two
torrents with different infohashes: another name, piece size or set of
small extra files changes the hash. Before it adds a torrent, the controller
checks the files inside it against what it already holds, by keys that only
match identical bytes: a file's BitTorrent v2 "pieces root", a v1 file's own
piece hashes (when the file starts and ends on piece boundaries), the v2
infohash, and a seed kit's IPFS CID. When every file of 1 MiB or more is
already on the node under another torrent, the new one is skipped, and the
events log says which torrent already holds it. Smaller files (an Internet
Archive item's metadata, a README) don't count; a file with no such key
never matches, so when in doubt the torrent is downloaded as before. Keys
come from the `.torrent` files the controller fetches, and for magnets from
qBittorrent's export once the metadata is in. The same torrent listed twice
in `feeds.txt` is one candidate (pinned if either line pins it).
`CONTENT_DEDUP=false` turns the check off.

### Library hashes

The controller keeps two tables of what the node holds, as Parquet files in
`DATA_DIR/library/hashes` (on Windows, for example
`D:\pharos-ember-data\library\hashes`), so you can open them with DuckDB,
pandas or Polars:

- **`torrent-files.parquet`**: every file listed in the node's own `.torrent`
  files (seed kits beside the books, and the cached `.torrent` of each torrent
  the controller has in qBittorrent), with its path, size, infohashes and, for
  v2 and hybrid torrents, the file's v2 `merkle_root` (its "pieces root").
  Nothing is downloaded for it.
- **`library-files.parquet`**: every finished file under `library/complete`,
  with md5, SHA-256 and the same v2 Merkle root, plus one row per file inside
  a `.zip` or `.tar` there (read in place, never extracted to disk). EPUBs are
  zips too, but they are hashed whole.

A v2 pieces root is the SHA-256 of the file itself only when the file is
16 KiB or smaller. For anything bigger it is a Merkle root of the file's
16 KiB blocks, which names the file exactly but can't be compared with a
SHA-256 from anywhere else, whatever the torrent's piece length. So
`torrent-files` fills its `sha256` column only for those small files, and the
real SHA-256 of everything comes from reading the files. Because both tables
carry the Merkle root, a file on disk joins its torrent's entry on it, and
`python app.py hashes` counts how many match:

```
docker compose exec archive-controller python app.py hashes   what the tables hold
docker compose exec archive-controller python app.py hash     one pass now
```

It runs after every cycle and every `LIBRARY_HASH_INTERVAL_SECONDS` (5
minutes), in its own low-priority process, so a download that finishes is
hashed within minutes and a big ZIM never holds up a cycle. Each file is
hashed once (`.libhash-state.json` remembers its size and time) and again
only if it changes; files that leave the node leave the table. Delete
`library-files.parquet` to hash everything again. The first pass over a
large library reads every file once, so it takes a while. On the host,
without Docker: `pip install pyarrow`, then
`python controller/libhash.py run D:/pharos-ember-data` (it then reads only
the `.torrent` files in `library/complete`, since the controller's cache is
inside its Docker volume). `LIBRARY_HASH=false` turns it off.

### Torrent-to-index hashing pipeline

Five host-side commands extend the library hasher into a resumable pipeline for
large torrent collections. They use the existing dependency-free bencoder,
PyArrow and DuckDB; no `torf`, `bencodepy` or DuckDB extension is needed. Install
the pinned dependencies first:

```bash
pip install -r controller/requirements.txt
```

**0. Fetch ATor torrent descriptors.** Download the catalogue and a bounded,
verified descriptor cache for Stage 1:

```powershell
python controller/descriptor_fetch.py --output D:/torrent-metadata
```

This reads only ATor catalogue JSON and direct HTTP(S) `.torrent` descriptor
URLs. It downloads no payload data, never resolves magnet links, does not use
qBittorrent, and executes no third-party code. Valid cached descriptors are
reused, catalogue BTIH values are checked against descriptor identities, and
`manifest.json` records the selected catalogue provenance and per-item errors.
That third-party provenance is not payload authenticity or licensing: verify
payload hashes and redistribution rights independently before using a payload.

By default, at most 100 torrents are selected; the catalogue response and each
descriptor are independently limited to 64 MiB. Override these with
`--max-torrents`, `--max-catalogue-size` and `--max-descriptor-size` (sizes in
bytes). `--max-data-size` and `--max-torrent-size` set optional aggregate byte
budgets using the catalogue's declared payload and descriptor sizes; records
with an unknown size needed for an active budget are skipped. Repeat `--name`
to select case-insensitive name-substring alternatives. `--min-seeders` filters
out records below that known seeder count but leaves unknown counts eligible.
Obsolete and embargoed records are excluded unless `--include-obsolete` or
`--include-embargo` is supplied.

ATor's embedded historical Anna's Archive `.gl/dyn/small_file/torrents/` HTTPS
descriptor URLs may return 404. Use the opt-in `--wayback-snapshot` only when
needed:

```powershell
python controller/descriptor_fetch.py --output D:/torrent-metadata --wayback-snapshot 20261210000000 --max-torrents 10
```

The snapshot must be exactly 14 digits. Only recognized historical Anna's
Archive HTTPS descriptor URLs are rewritten to
`https://web.archive.org/web/<snapshot>id_/<original-url>`. At most three
redirects are followed manually, each restricted to HTTPS
`https://web.archive.org/web/`. Existing descriptor size, infohash and
cache-validation guarantees remain in force. `manifest.json` records original,
effective and final URL provenance. Wayback availability and rate limits can
still cause recorded per-item failures. No payload, magnet or qBittorrent
behavior changes.

**0b. Resume magnet-only metadata retrieval.** Stage 0 intentionally never resolves
magnets. When a magnet is the only available source, this separate opt-in command
uses a local `aria2c` executable to request metadata from its trackers and peers:

```powershell
python controller/magnet_descriptor_fetch.py D:/anna-magnets.txt `
  --output D:/anna-pipeline/magnet-metadata `
  --aria2c C:/tools/aria2c.exe --execute
```

Omit `--execute` for a dry-run plan. Execution is sequential, accepts v1 BTIH
magnets (hex or Base32), and gives each attempt a fresh scratch directory and a
180-second hard timeout (`--timeout` changes this). The fixed arguments disable
configuration loading, RPC and payload following, enable metadata saving, and
keep DHT state inside scratch. qBittorrent is never contacted. Only one bounded
`.torrent` whose real v1 infohash matches the magnet is promoted to
`descriptors/`; malformed, oversized, ambiguous and mismatched outputs stay in
scratch with `aria2.log` for diagnosis.

Rerunning the same command revalidates and skips completed descriptors, retries
missing or failed magnets once per invocation, and increments per-magnet attempt
counts in `results/`. `manifest.json` is atomically updated after every item.
Input is limited to 100 magnets and 16 MiB by default, and each descriptor to
64 MiB (`--max-magnets` and `--max-descriptor-size` change these). Peer retrieval
reveals the requested infohash to trackers and peers just as other BitTorrent
metadata traffic does. No book payload is intentionally downloaded.

Point Stage 1 at `D:/anna-pipeline/magnet-metadata/descriptors`, alone or beside
another descriptor directory.

**1. Inventory `.torrent` metadata.** Recursively walk one or more folders and
write `inventory.jsonl`, bounded Parquet parts and `manifest.json`:

```bash
python controller/torrent_inventory.py D:/torrent-metadata --output D:/anna-pipeline/inventory
```

Every non-padding payload records its v1/v2 infohashes, `version`, path, size,
`merkle_root`, exact `sha256` where available, `md5` and `md5_source`. A 32-hex
payload basename supplies that file's MD5. A 32-hex `.torrent` filename is used
only for a single-payload torrent, never copied to every member of a multi-file
torrent. These filename values are hints until content hashing verifies them.

The same BEP 52 rule as above applies: only a nonempty file of at most 16 KiB
gets an instant plain SHA-256 from its pieces root. Larger v2/hybrid files keep
`merkle_root` with `sha256=null`; treating that root as plain SHA-256 would
corrupt the mapping. Legacy v1 rows stay in the inventory as stage 2's plan.

**2. Hash legacy shards in a sliding scratch window.** First make a dry-run
plan. Multi-file inventory rows are aggregated by v1 infohash and their sizes
are summed; Parquet inputs are read in batches.

```bash
python controller/scratch_worker.py D:/anna-pipeline/inventory --scratch-dir E:/anna-scratch --output-dir D:/anna-pipeline/scratch-results --max-active 2 --max-bytes 200GiB
```

With `QBIT_USER` and `QBIT_PASS` set in the environment, add `--execute` to
configure the client, download and process the queue. Use a dedicated headless
qBittorrent instance: execution changes its global scratch/queue preferences.
Only torrents bearing this worker's category and ownership tag are eligible for
cleanup, and a completed Parquet partition is durable before any worker-owned
download is removed. Pre-existing torrents and paths outside the scratch
folder are left untouched.

Completed `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz` and related payloads
are opened in `tarfile` streaming mode, never extracted. Every regular member
is read in exactly 64 KiB chunks and fed simultaneously to MD5 and SHA-256.
Computed MD5 remains authoritative; `expected_md5` and `md5_mismatch` record
agreement with a 32-hex inner filename. Non-TAR payloads are hashed the same
way. `state.json` makes interrupted downloads, hashing and cleanup retryable.

**3. Join hashes to the Hugging Face index.** Pass the dataset repository URL
and a collection directly; the command lists that collection's Parquet files
through the Hugging Face API and caches the downloads locally. This example
uses the 2026-02-08 snapshot's `aarecords` collection:

```powershell
python controller/index_join.py `
  --hashes D:/anna-pipeline/inventory/parquet `
  --hashes D:/anna-pipeline/scratch-results/partitions `
  --dataset https://huggingface.co/datasets/maurienne-ai/annas_archive_index_2026-02-08_parquet `
  --hf-collection aarecords `
  --output D:/anna-pipeline/joined `
  --cache-dir E:/anna-index-cache `
  --temp-dir E:/anna-duckdb-spill `
  --memory-limit 4GB `
  --max-cache-bytes 60GiB `
  --keep-unmatched
```

Other collections are `aarecords_journals` and `aarecords_metadata`; join them
separately to avoid duplicate records across collections. You can instead pass
a local Parquet file, directory or glob, or repeat `--dataset` with direct
`resolve` URLs. Cached downloads are reused on later runs; interrupted downloads
restart. Size `--max-cache-bytes` for the selected collection; the example's
`aarecords` download is about 51 GB before DuckDB spill space.

The join matches both primary `md5` and every entry in `md5s`, deduplicates
identical content, and marks contradictory SHA-256/Merkle provenance instead of
silently choosing one. It preserves all dataset columns, including `id`,
`collection`, `source_shard` and `source_line`, alongside hash provenance.
DuckDB uses a memory limit, temporary spill directory and streaming Arrow
batches; output Parquet parts are bounded by `--row-batch-size`.

Hash and dataset inputs may also be ZIP/TAR containers, gzip-compressed
Parquet/JSONL, or plain JSONL. Containers are unpacked into the bounded cache
with member/expansion limits and path-traversal checks. `summary.json` reports
matched, alternate, unmatched and conflicting hashes. Nothing in stages 0, 1 or 3
downloads book payloads; stage 2 does so only with explicit `--execute`.

## Homelab app stores

`homelab/` packages the node for home servers that install apps from a
store instead of a repo: CasaOS (and ZimaOS), Umbrel and Unraid, plus a
`compose.yaml` that runs from published images and one `.env`. Every
template needs your own WireGuard VPN settings before anything starts, and
the images have to be published first. See `homelab/README.md`.

## Share your own folder as a seed kit

`python seed-kits/seedkit.py pack ./my-archive --env-file .env --license public-domain`
hashes a folder of openly licensed files, makes a torrent with IPFS gateway
web seeds, seeds it pinned and pins it in IPFS; the controller then lists it
in `node-manifest.json`. See "Pack your own kit" in `seed-kits/README.md`.

## Search

Open http://localhost:9090 and type a title, author or subject. One page
searches two things:

- **On this node:** the finished books in `DATA_DIR/library/complete`. Seed
  kits show each work with its edition, license and IPFS link; Project
  Gutenberg EPUBs and Kiwix ZIMs take their titles from the catalog; Internet
  Archive folders their own metadata, and the names of their files are
  searchable too. **Read** opens an EPUB in the browser, one chapter at a
  time with a contents page; **Read in Kiwix** opens a ZIM in the Kiwix
  reader; **Open** shows any other file or folder; **Download** saves it.
  New books show up within `LIBRARY_SCAN_SECONDS` (5 minutes).
- **Inside the Kiwix books:** with words in the box, the articles inside
  every ZIM in the reader that match, a few per book, each linking straight
  to the article in the Kiwix reader. The search page asks the reader over
  the Compose network (`KIWIX_INTERNAL_URL`); each book is searched on its
  own, because kiwix-serve only searches several books at once when they
  share a language. With more than 8 ZIMs it searches the first 8.
- **In the catalog:** everything the indexer knows (about 100,000 items),
  filtered by kind: books, audiobooks, Kiwix libraries, films, Internet
  Archive, datasets. Items already on this node are marked **On this node**.

The page only reads: it never adds torrents or changes files, and files from
torrents can't run scripts on it. An EPUB's pages open in a sandboxed frame:
no scripts, no forms, and nothing loaded from other sites. It is on
127.0.0.1 like the rest; with `TORZNAB_BIND=0.0.0.0` your LAN can use it too (then also set `READER_BIND`
and `IPFS_GATEWAY_BIND` so its Kiwix and IPFS links work there).

## Status page and alerts

http://localhost:9090/status (and http://pharos-ember:9090/status over
Tailscale) shows the node on one page, with no scripts. It reloads every
minute.

- **VPN tunnel:** whether Gluetun's tunnel is up, its exit address and city,
  and the forwarded port. Asked live from Gluetun's control server.
- **Storage:** what is allocated out of `MAX_STORAGE_GB`, free space on the
  drive, and the totals by source (Kiwix, Internet Archive, seed kits, ...)
  and by status.
- **Rarest torrents rescued:** the finished torrents whose swarm had the
  fewest seeders when the node picked them up, with how many it has now and
  how many peers are connected to each.
- **Peers:** BitTorrent peers connected right now across the node's torrents,
  and the other Pharos Ember nodes in `peers.txt` with when each was last read.
- **Alerts:** the latest alerts, and where they are sent.

`/status.json` has the same as JSON, and `/alerts.rss` is an RSS feed of the
alerts, which a feed reader on your tailnet can follow without anything being
sent anywhere.

Where it comes from: at the end of each cycle the controller writes
`node-status.json` into its own volume, which the search service reads
read-only; storage, rescues and peers are as of that cycle (the page says
how long ago). The VPN line asks Gluetun each time. Gluetun's control server
(port 8000) is never published; `gluetun/control-server.toml` opens only its
three read-only status routes to the containers on the node's Compose
network, and every other route, including stopping the VPN, stays closed.
(Without that file, Gluetun 3.41 leaves several routes open with no key,
including the one that stops the VPN.) After pulling this change run
`docker compose up -d` so Gluetun picks up the file.

### Alerts

Three things raise an alert, each once (and again after `ALERT_REPEAT_HOURS`
while it still holds):

- **rescue:** a torrent finished downloading here that had at most
  `ALERT_RESCUE_SEEDERS` (1) seeders when the node picked it up;
- **disk:** the drive has less than `ALERT_DISK_FREE_GB` free (default twice
  `MIN_FREE_GB`), the controller stopped downloads at `DISK_FLOOR_GB`, or
  `ALERT_QUOTA_PERCENT` (95) of `MAX_STORAGE_GB` is allocated;
- **vpn:** Gluetun says the tunnel is down, or doesn't answer, on
  `ALERT_VPN_CHECKS` (3) checks in a row, one a minute; a second alert says
  when it is back.

Every alert shows on the status page and in `/alerts.rss`. **Nothing is sent
anywhere unless you set a URL** in `.env`, and each one you set gets every
alert:

```
ALERT_NTFY_URL=https://ntfy.sh/<long-random-topic>   # or your own ntfy server
ALERT_NTFY_TOKEN=                                     # for a protected topic
ALERT_GOTIFY_URL=http://192.168.1.20:8070             # with ALERT_GOTIFY_TOKEN (an app token)
ALERT_MATRIX_HOMESERVER=https://matrix.org            # with ALERT_MATRIX_ROOM (!id:server)
ALERT_MATRIX_TOKEN=                                   # and that account's access token
ALERT_WEBHOOK_URL=https://...                         # JSON POST; works with Slack, Discord, Mattermost
```

Then `docker compose up -d torznab`. The search service's log says where
alerts go (`docker logs alexandria-torznab | Select-String alerts`). Two
things to know before you turn one on: the search service is off the VPN,
so alerts go out over your own connection (the torrent side never sends
anything); and a rescue alert names the torrent, so on ntfy.sh anyone who
guesses the topic sees what the node seeds. Use a long random topic, a
token, or your own server. A failed send is shown on the status page with
its reason, never its URL.

## Bandwidth limits

Set these in `.env`, then run `docker compose up -d`. The controller is
recreated and applies them to qBittorrent when it starts, and logs them
(`docker logs alexandria-controller | Select-String "speed limits"`).

```
QBIT_DOWNLOAD_LIMIT=40Mbit      # 0 = no limit
QBIT_UPLOAD_LIMIT=10Mbit
QBIT_ALT_DOWNLOAD_LIMIT=10Mbit  # slower limits for busy hours...
QBIT_ALT_UPLOAD_LIMIT=2Mbit
QBIT_ALT_SCHEDULE=17:00-23:00   # ...at these times (TZ), empty = no schedule
QBIT_ALT_DAYS=every_day         # weekdays, weekends, or mon ... sun
```

A plain number is KiB/s, qBittorrent's own unit; `2MiB` is MiB/s and `20Mbit`
is megabits per second, the unit internet plans use. Without a schedule, the
slower limits are what the turtle button in the WebUI switches to. An upload
limit of about 70 % of your plan's upload speed keeps the rest of the house
responsive. Limits set in the WebUI by hand last until the controller next
starts; set `CONFIGURE_QBIT=false` on the controller if you'd rather manage
them there. `py qbittorrent\setup_qbittorrent.py --env-file .env --check`
shows what is set.

To add the indexer to Prowlarr, set `TORZNAB_API_KEY` in `.env` and follow
`torznab/README.md`. Its first catalog build takes a few minutes; watch
`docker logs -f alexandria-torznab` or http://localhost:9090/health.

### Testing without a VPN

```bash
docker compose -f docker-compose.yml -f docker-compose.novpn.yml up -d --build
```

This leaves Gluetun out and connects qBittorrent from your own address, with
no kill switch. Use it to try the setup, then switch back.

## Ports on your machine

Everything listens on 127.0.0.1 unless you change the `*_BIND` settings.

| Port | What | Setting |
|---|---|---|
| 8080 | qBittorrent WebUI | `WEBUI_BIND` |
| 8081 | Kiwix reader (your ZIM books) | `READER_BIND` |
| 8082 | IPFS gateway (Kubo) | `IPFS_GATEWAY_BIND` |
| 5001 | Kubo API and WebUI, always local only | none |
| 9090 | Search page and EPUB reader, status page (`/status`), and the Torznab indexer for Prowlarr (`/api`) | `TORZNAB_BIND` |
| `TORRENT_PORT` (6881) | BitTorrent, only without the VPN; behind Gluetun peers come in on the VPN's forwarded port | `TORRENT_PORT` |

Kubo's usual gateway port is 8080, but qBittorrent already holds 8080 in
Gluetun's shared network, so the gateway here is on **8082**. Opening
http://localhost:8080/ipfs/... reaches qBittorrent, not IPFS.

## Image versions and updates

Every image is pinned to an exact version and its digest, so `docker compose
pull` and a rebuild get the same bits every time. Nothing changes until you
change a line here.

| Service | Image | Pinned to | File |
|---|---|---|---|
| gluetun | `qmcgaw/gluetun` | v3.41.4 | `docker-compose.yml` |
| qbittorrent | `lscr.io/linuxserver/qbittorrent` | 5.3.2_v2.1.3-ls497 | `docker-compose.yml`, `qbittorrent/compose.qbittorrent.yml` |
| kiwix-reader | `ghcr.io/kiwix/kiwix-serve` | 4.0.0 | `docker-compose.yml` |
| ipfs | `ipfs/kubo` | v0.43.2 | `docker-compose.yml` |
| port-sync | `curlimages/curl` | 8.24.0 | `gluetun/docker-compose.gluetun.yml` |
| tailscale (optional) | `tailscale/tailscale` | v1.106.6 | `gluetun/tailscale/docker-compose.tailscale.yml` |
| exit node (optional) | `qmcgaw/gluetun`, `tailscale/tailscale` | v3.41.4, v1.106.6 | `exit-node/docker-compose.yml` |
| archive-controller, torznab | `python` (base image) | 3.15.3-slim-trixie | `controller/Dockerfile`, `torznab/Dockerfile` |

Python packages are pinned too, in each `requirements.txt`.

A pinned line reads `image: name:tag@sha256:digest`. Docker uses the digest;
the tag is there so a person can read it. If the two ever disagree, the
digest wins.

### Pre-built images (amd64 and arm64)

The controller and torznab are built from this repo, so by default
`docker compose up -d --build` builds them on your machine. GitHub Actions
(`.github/workflows/images.yml`) also builds both for amd64 and arm64 (64-bit
Raspberry Pi OS and most home servers) and publishes them on GitHub's
container registry:

| Service | Image |
|---|---|
| archive-controller | `ghcr.io/sp-squared/pharos-ember-controller` |
| torznab | `ghcr.io/sp-squared/pharos-ember-torznab` |

Tags: `latest` is the newest commit on main, `sha-<7 characters>` one commit,
and a release tag `v1.2.3` publishes `1.2.3` and `1.2`. To use them instead of
building, add `docker-compose.images.yml` at the end of `COMPOSE_FILE` in
`.env`:

```bash
COMPOSE_FILE=docker-compose.yml:gluetun/docker-compose.gluetun.yml:docker-compose.images.yml
PHAROS_IMAGE_TAG=latest     # or a release, or sha-xxxxxxx to stay on one commit
```

then `docker compose pull && docker compose up -d`. Unlike the other images,
these follow a tag rather than a digest; set `PHAROS_IMAGE_TAG` to a
`sha-` tag to keep one exact build.

### Weekly update check

Every Friday evening (Pacific time), GitHub's Dependabot looks for new
versions of these images and opens one pull request per image, with the new
tag and digest (settings in `.github/dependabot.yml`). Nothing changes on a
node until you merge a pull request and pull it, as below. Before merging,
read the release notes linked in the pull request; for qBittorrent, check
that the new tag still follows the `version_libtorrent-lsNN` pattern.

After merging, on the node:

```powershell
git pull
docker compose pull
docker compose up -d
```

(Use `docker compose build --pull` first when the Python base changed.)

### Updating one image

1. Read the project's release notes for the new version, and pick a version
   tag, not a moving one like `latest`, `release` or `stable`.
2. Look up its digest:

   ```powershell
   docker buildx imagetools inspect qmcgaw/gluetun:v3.41.5 --format "{{json .Manifest.Digest}}"
   ```

3. Change the tag and the digest on that image's line (for qBittorrent, in
   both files listed above), on a branch of its own.
4. Pull and restart only that service, then check it:

   ```powershell
   docker compose pull gluetun
   docker compose up -d gluetun
   docker compose ps
   ```

   For the Python base, run `docker compose build --pull archive-controller torznab`
   and then `docker compose up -d archive-controller torznab`.
5. If something breaks, put the old line back and run the same two commands.
   The old image is usually still on disk, so this needs no download.

To see which images and digests are on this machine, and compare them with
the pins:

```powershell
docker compose images
docker image ls --digests
```

## Troubleshooting

**I changed `DATA_DIR` but the files still go to the old folder.** Running
containers keep the mounts they were created with. After changing
`DATA_DIR` (or any path in `.env`), recreate them:

```bash
docker compose up -d --force-recreate
docker inspect alexandria-p2p --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'
```

The second line shows which folder qBittorrent really uses. If it still
shows the old path, a variable in your shell is overriding `.env` (next
item). `docker compose config` shows the values Compose will use.

**Settings from `.env` leak into the shell, or into another project.**
Compose gives variables set in your shell priority over `.env`. VS Code's
Python extension can load `.env` into every new terminal
(`"python.terminal.useEnvFile": true`), so that terminal then carries this
node's `DATA_DIR`, `WIREGUARD_PRIVATE_KEY` and passwords into every command,
including `docker compose` in other folders. Run Docker commands from a
plain terminal, or turn that setting off and open a new terminal. Nothing in
this repo needs it: the Python scripts read `.env` through `--env-file`.
To check a shell, run `echo $DATA_DIR` (bash) or `echo $env:DATA_DIR`
(PowerShell); it should print nothing.

**Gluetun never becomes healthy.** `docker logs alexandria-vpn` shows why;
usually the key or address in `.env` is wrong or already in use on another
device. Compose waits up to 3 minutes before giving up on it.

**No incoming peers.** Expected with Mullvad and other providers without
port forwarding. With Proton VPN, check `docker logs alexandria-port-sync`
for the forwarded port, and see `gluetun/NOTES.md`.

**qBittorrent says "Unauthorized" or the controller logs `login failed`.**
The login comes from `QBIT_USER`/`QBIT_PASS` in `.env` and is written when
qBittorrent starts; `docker logs alexandria-p2p` shows a line starting
`[pharos-ember] webui login`. If you changed the password in the WebUI by
hand, `.env` wins at the next start. Run
`docker compose up -d --force-recreate qbittorrent archive-controller`.
qBittorrent also bans an address for a while after several wrong logins, so
if it still refuses, wait a few minutes first.

**Shell scripts fail with `\r` or `not found` errors on Windows.** The repo
keeps `.sh` files with Linux line endings (`.gitattributes`). If you copied
the files some other way, re-clone with git, or set your editor to save
them with LF endings.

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

The example file starts with three small, pinned starter books, so a new
node has something to read within minutes. Each line asks the Kiwix catalog
for the newest version of one book by its name:

| Book | Size (Dec 2026) | License |
|---|---|---|
| Project Gutenberg, Language and literature (`gutenberg_en_lcc-p`) | 41 MB | public domain |
| Project Gutenberg, Law (`gutenberg_en_lcc-k`) | 218 MB | public domain |
| Wikipedia, top 100 articles with pictures (`wikipedia_en_100`) | 365 MB | CC BY-SA 4.0 |

Pinned books are never removed, also once a newer version comes out, so
take `keep` off those lines (or delete them) when you no longer want them.
After them it seeds English ZIMs from the Kiwix catalog and Project
Gutenberg texts from the Internet Archive. Change `feeds.txt` at any time;
the controller reads it each cycle.

qBittorrent's settings, the controller's state and the Torznab catalog live
in Docker volumes (`qbit-config`, `controller-data`, `torznab-data`), not in
`DATA_DIR`: SQLite and qBittorrent's lock file don't work reliably on Docker
Desktop's Windows folder mounts. Only torrents and books go to `DATA_DIR`. `docker compose down` keeps them; `docker compose down -v`
deletes them.

## Low disk space

`MIN_FREE_GB` is what the controller plans around when it picks what to add.
`DISK_FLOOR_GB` (10) is the hard stop for when something else fills the
drive. The controller checks free space in the library folder and in its
database's folder (a Docker volume, often on another drive) each cycle; if
either is under the floor, it:

- adds nothing, from feeds or from peers;
- stops the downloads that aren't finished (files kept; finished torrents
  keep seeding);
- doesn't add or publish its manifest in IPFS, and doesn't read peers.

The downloads start again by themselves once both folders have the floor plus
`MIN_FREE_GB` (at least 5 GB) free. `python app.py status` says when the last
cycle hit the floor. With Docker Desktop, the database's folder is inside
Docker's own virtual disk, so the check sees that disk's free space, not the
Windows drive's. A folder that reports no size at all can't be checked.

## Settings (.env)

| Name | Default | Meaning |
|---|---|---|
| `DATA_DIR` | | where everything is stored |
| `ARCHIVE_CATEGORY` | archive-seed | qBittorrent category for the node's torrents; *arr apps ignore it |
| `MAX_STORAGE_GB` | 500 | total size of the controller's torrents (full size, not what's downloaded so far) |
| `MAX_TORRENT_GB` | 0 | skip single torrents bigger than this; 0 = no limit |
| `MIN_FREE_GB` | 20 | always leave this much free on the drive |
| `DISK_FLOOR_GB` | 10 | hard stop (see Low disk space); 0 = off |
| `CHECK_INTERVAL_SECONDS` | 3600 | how often the controller runs |
| `PRUNE_WELL_SEEDED` | false | `true`: remove finished torrents with at least `PRUNE_SEEDERS` seeders to make room for dying ones; `dry-run`: only log it |
| `PRUNE_SEEDERS` | 10 | what counts as well seeded |
| `PRUNE_FOR_SEEDERS` | 2 | only torrents with 1 to this many seeders make room |
| `IPFS_PIN_RARE` | false | pin rare finished torrents in IPFS by reference |
| `IPFS_RARE_SEEDERS` | 2 | what counts as rare |
| `IPFS_PIN_ITEM_MAX_GB`, `IPFS_PIN_TOTAL_MAX_GB`, `IPFS_PIN_PER_CYCLE` | 20, 200, 1 | caps on that pinning |
| `SWARM_CHECK_HOURS` | 24 | how often each torrent's trackers are read for it |
| `OVER_QUOTA_ACTION` | stop | over the quota: `stop` unfinished torrents, `remove` them (and well-seeded finished ones), or `none` |
| `TORZNAB_API_KEY` | | key Prowlarr uses for the indexer (required) |
| `TORZNAB_BIND` | 127.0.0.1 | 0.0.0.0 if Prowlarr runs on another machine (opens the search and status pages to your LAN too) |
| `QBIT_USER`, `QBIT_PASS` | admin, (required) | qBittorrent's WebUI login, set when qBittorrent starts; 6+ characters |
| `QBIT_DOWNLOAD_LIMIT`, `QBIT_UPLOAD_LIMIT` | 0 | speed limits; 0 = none (see Bandwidth limits) |
| `QBIT_ALT_DOWNLOAD_LIMIT`, `QBIT_ALT_UPLOAD_LIMIT` | 0 | slower limits for busy hours |
| `QBIT_ALT_SCHEDULE`, `QBIT_ALT_DAYS` | empty, every_day | when the slower limits apply, e.g. `17:00-23:00` |
| `LIBRARY_SCAN_SECONDS` | 300 | how often the search page re-reads the books on this node |
| `READER_URL`, `IPFS_GATEWAY_URL` | this host, ports 8081 and 8082 | where the search page's Kiwix and IPFS links point, if somewhere else |
| `READER_PORT`, `IPFS_GATEWAY_PORT` | 8081, 8082 | or only their ports on this host, if those differ (homelab templates) |
| `TORRENT_PORT` | 6881 | BitTorrent port |
| `WEBUI_BIND`, `READER_BIND` | 127.0.0.1 | set to 0.0.0.0 to open the WebUI or reader to your LAN |
| `IPFS_GATEWAY_BIND` | 127.0.0.1 | same for the IPFS gateway (Kubo's API always stays on 127.0.0.1) |
| `ALERT_NTFY_URL`, `ALERT_GOTIFY_URL`, `ALERT_MATRIX_*`, `ALERT_WEBHOOK_URL` | empty | where alerts are sent; empty = nowhere (see Status page and alerts) |
| `ALERT_EVENTS` | rescue,disk,vpn | which alerts to raise |
| `ALERT_RESCUE_SEEDERS`, `ALERT_DISK_FREE_GB`, `ALERT_QUOTA_PERCENT`, `ALERT_VPN_CHECKS`, `ALERT_REPEAT_HOURS` | 1, 2 × `MIN_FREE_GB`, 95, 3, 24 | when each alert fires and repeats |
| `IPFS_MAX_MEMORY`, `IPFS_GOMEMLIMIT` | 512MB, 900MiB | Kubo's memory for peer connections, and its overall soft limit (the container has 1 GB) |
| `FEDERATION_GOSSIP_SHARE`, `FEDERATION_GOSSIP` | false | share your peers' addresses / read the nodes your peers share (see Friends of friends) |
| `FEDERATION_GOSSIP_DEPTH`, `_MAX_PEERS`, `_PER_PEER` | 1, 20, 10 | how far, how many in all, how many from one peer |
| `FEDERATION_ALERTS` | false | rescue alerts over IPFS PubSub; also turns on Kubo's PubSub (see Rescue alerts) |
| `FEDERATION_ALERT_REPEAT_HOURS`, `_MAX_PER_HOUR`, `_DAYS` | 24, 20, 3 | how often one work is alerted, alerts kept per node per hour, how long an alert counts |
| `ALERT_MIN_CYCLE_SECONDS` | 600 | an alert can start a cycle early, at most this often |
| `CONTENT_DEDUP` | true | skip torrents whose files are already on the node under another infohash |
| `LIBRARY_HASH` | true | hash finished downloads into `library/hashes` (see Library hashes) |
| `LIBRARY_HASH_INTERVAL_SECONDS`, `LIBRARY_HASH_SETTLE_SECONDS` | 300, 120 | how often it looks at least (it also runs after each cycle); how long a file must be unchanged first |
| `LIBRARY_HASH_ARCHIVES` | true | also hash the files inside `.zip` and `.tar` archives |

The controller also sets qBittorrent's archival options at start
(`controller/archival.py`: unfinished files in `incomplete/`, space claimed
up front, no limit on seeding torrents, share limits off on every torrent in
its category, DHT/PeX on, UPnP off, and the speed limits above). Set
`CONFIGURE_QBIT=false` on the controller to stop that.

## Running the tests

```bash
pip install requests defusedxml libzim pyarrow duckdb pytest
(cd controller && python -m pytest -q)        # Linux; vpnguard requires fcntl
(cd torznab && python -m pytest -q)           # 57 tests
python -m unittest discover -s qbittorrent/tests
python -m pytest seed-kits/tests -q
pip install pyyaml && python -m pytest homelab/tests -q   # the homelab templates
```

Run just the four pipeline stages and their cross-stage contract test with:

```bash
python -m pytest -q controller/tests/test_descriptor_fetch.py controller/tests/test_magnet_descriptor_fetch.py controller/tests/test_torrent_inventory.py controller/tests/test_scratch_worker.py controller/tests/test_index_join.py controller/tests/test_annas_pipeline.py
```

The end-to-end smoke test starts the node without the VPN, gives the
controller one tiny `.torrent` of a real `.zim` (served, with the book as a
web seed, by a container on the same Compose network), and checks that the
controller's state lists it as seeding, that the Kiwix reader reloads for it
and for a second book, and that the node manifest is valid JSON that lists
it. GitHub Actions runs it on every pull request (`.github/workflows/smoke.yml`).
To run it yourself (Docker with Compose, and libzim from
`controller/requirements.txt`; not on a machine where your node is running, since
it uses the same container names and ports):

```bash
pip install -r controller/requirements.txt
.github/smoke/run.sh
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
- Kubo 0.43.2 (`ipfs/kubo:release`, now pinned as `v0.43.2`) in a network shared with qBittorrent
  5.3.2, as under Gluetun (a stand-in owned the network, since there was no
  VPN account): both started, `seedkit.py all` built, seeded and pinned a test
  kit by filestore, the CIDs it computed matched Kubo's for every file and
  folder, and the gateway on 8082 served the files byte for byte. The
  Gluetun route itself is not tested with Kubo.
- Bandwidth limits against qBittorrent 5.3.2: the setup script and the
  controller set the limits and the schedule (also one past midnight), a
  second run changed nothing, and emptying the settings removed the limits.
- The search page in the Torznab image with a 100,000-item catalog and a
  test library (a seed kit, an EPUB, a ZIM, an Internet Archive folder and a
  folder of 3,000 files): each search answered in under 40 ms.
- On Windows 11 with Docker Desktop: Gluetun (Mullvad) connected, qBittorrent
  left through the VPN, the setup script configured qBittorrent, and the
  Torznab catalog imported Gutenberg and Kiwix (82,000+ items).

Not tested yet: port forwarding with a provider that offers it (the
Windows test used Mullvad, which has none), Kubo through the real Gluetun
tunnel, the `ghcr.io/kiwix/kiwix-serve` image itself (the test used
kiwix-serve 3.5 outside Docker), and the controller on the live Kiwix
catalog and Internet Archive feeds.

## Contributing and security

See `CONTRIBUTING.md` for how to run the tests and send changes, and
`SECURITY.md` for how to report a security problem privately. Never paste
your `.env`, a WireGuard key or a Tailscale key into an issue or pull
request; if you do by accident, revoke the key with your provider.

## Licensing

Copyright (C) 2026 Pharos Ember contributors.

The GNU Affero General Public License, version 3 or (at your option) any
later version (`LICENSE`), covers Pharos Ember itself: the code and
configuration in this repository. That means the controller (`controller/`),
the search page and indexer (`torznab/`), `seed-kits/seedkit.py`, the scripts
in `gluetun/`, `ipfs/`, `kiwix/` and `qbittorrent/`, the Compose files
(`exit-node/` included), `.env.example`, the tests and these docs. If you run
a modified version for other people over a network, you must offer them its
source code.

The AGPL does not reach:

- **Your node's own settings.** The `feeds.txt`, `peers.txt` and `.env` you
  fill in for your node are yours. The copies in this repository are only
  examples.
- **The works the node seeds, pins or serves.** Kiwix ZIMs, EPUBs, PDFs,
  Internet Archive items, datasets, seed-kit works and the catalog entries
  the indexer reads keep the licenses their authors and publishers gave
  them. For example, Wikipedia ZIMs are CC BY-SA, Project Gutenberg texts
  are public domain in the US and carry the Project Gutenberg License, and
  the OpenStax books in `alexandria-seed-v1` are CC BY-NC-SA 4.0 (see
  `seed-kits/README.md`). Check a work's license before you add it to your
  feeds or share it.
- **The software it runs.** The Docker images (Gluetun, qBittorrent,
  kiwix-serve, Kubo, Tailscale, curl, Python) and the Python packages in
  each `requirements.txt` keep their own licenses.

This is a plain summary, not legal advice: `LICENSE` and each work's own
license are what count.
