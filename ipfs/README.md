# IPFS (Kubo)

The `ipfs` service runs [Kubo](https://github.com/ipfs/kubo), the reference
IPFS node. It pins the node's seed kits, so every book also has a permanent
content address (a CID) that any IPFS node, browser or gateway can serve,
one file at a time and with no torrent client. A link like
`ipfs://bafy…/03-…pdf` keeps working as long as any node pins the kit.

Torrents stay the way nodes copy a whole kit: they check every piece, and the
controller's quota and pins already work with them. IPFS is the second way in.

| | |
|---|---|
| WebUI | http://localhost:5001/webui (Files shows `/pharos-ember/<kit>`) |
| Gateway | http://localhost:8082/ipfs/&lt;cid&gt; |
| API | http://localhost:5001/api/v0 (full control of the node, so always on 127.0.0.1) |

## How it is set up, and why

- **On the VPN.** Kubo shares Gluetun's network like qBittorrent, so IPFS
  peers and the DHT see the VPN's address, never yours, and Kubo has no
  network when the tunnel is down. Mullvad forwards no ports, so other peers
  can't dial in; Kubo finds that out by itself and is reached through relays
  and hole punching instead. Fetching from it is slower than from a public
  node, but it works, and gateways find the kit on any node that pins it.
- **Gateway on 8082.** Kubo's usual 8080 is qBittorrent's WebUI in that
  shared network. Gluetun publishes 5001 and 8082 on 127.0.0.1 only;
  `IPFS_GATEWAY_BIND=0.0.0.0` opens the gateway (not the API) to your LAN.
- **Filestore, no second copy.** Kubo's own store (keys, settings, the block
  index) is a Docker volume, `ipfs-repo`, because its datastore locks fail on
  Docker Desktop's Windows folder mounts (the same reason qBittorrent's
  settings and the controller's SQLite live in volumes). The books stay where
  they are: `seedkit.py ipfs` adds them with Kubo's filestore (`--nocopy`), so
  Kubo stores only where each block sits in `DATA_DIR/library`, mounted
  read-only, so a kit costs Kubo only a small index. The filestore is marked
  experimental in Kubo, but it fits files that never change, which is what a
  kit is. `--ipfs-copy` stores a full copy in the volume instead.
- **The same CIDs everywhere.** Files are added with the `unixfs-v1-2025`
  settings from [IPIP-499](https://specs.ipfs.tech/ipips/ipip-0499/) (CIDv1,
  raw leaves, sha2-256, 1 MiB chunks, 1024 links per node), passed to Kubo
  explicitly, so another node gets identical CIDs from identical files
  whatever its defaults are. `ipfs/init.sh` sets the same profile for anything
  you add through the WebUI or `ipfs add`.
- **Settings** live in `ipfs/init.sh`, which Kubo's image runs at every start:
  gateway port, filestore on, LAN discovery off (there is no LAN behind the
  VPN), and a memory budget for peer connections (`IPFS_MAX_MEMORY`). The
  first start uses Kubo's `server` profile, so it never dials or announces
  private addresses.
- **Survives Gluetun restarts.** If Gluetun restarts without Compose (`docker
  restart alexandria-vpn`, a crash, or Docker Desktop restarting), Kubo can be
  left in the old network namespace. Its own healthcheck still passes and the
  WebUI page can load from cache, but ports 5001/8082 on your PC forward into
  Gluetun's new namespace where nothing is listening, so the WebUI reports
  "Could not connect to the Kubo RPC" (and suggests CORS settings) and gateway
  pages may show a cached directory listing while file downloads fail.
  `ipfs/init.sh` runs a small watchdog that exits Kubo when its network
  namespace loses its default route for about a minute, letting Docker's
  restart policy reattach it to Gluetun. You can also restart it right away
  with `docker restart alexandria-ipfs`.
- **Path vs. subdomain gateway URLs.** Opening
  `http://localhost:8082/ipfs/<cid>/` redirects to the origin-isolated form
  `http://<cid>.ipfs.localhost:8082/`. The root of a folder CID shows an HTML
  directory listing (names, CIDs and sizes). PDFs and text open in the browser;
  `.epub` files download, because browsers don't render EPUB natively. To read
  EPUBs in the browser, use the node's search page on port 9090.

## Pinning a kit

`python seed-kits\seedkit.py all --env-file .env` now ends with the IPFS step.
On its own:

```powershell
docker compose up -d ipfs
python seed-kits\seedkit.py ipfs --env-file .env
```

It computes every CID itself, adds the kit to Kubo pinned (pin name = the
kit's name), checks that Kubo got exactly the same CIDs, links the kit into
the WebUI's Files at `/pharos-ember/<kit>`, and writes
`DATA_DIR/library/complete/<kit>.ipfs.json`: the kit folder's CID and every
file's. Each work's CID is also in the kit's `about/catalog.json`. The
folder's own CID can't be: a folder can't hold its own address, because
writing it would change the folder.

Running it again is safe: same files, same CIDs, nothing duplicated. If
`about/` changed since the last run, the new build is pinned and the earlier
build of the same kit is unpinned.

## Checking it

```powershell
docker exec alexandria-ipfs ipfs pin ls --type=recursive --names
docker exec alexandria-ipfs ipfs filestore verify     # every block "ok"
docker exec alexandria-ipfs ipfs provide stat         # announcements to the DHT
```

`filestore verify` reports `changed` or `no-file` for a block whose file was
edited, moved or deleted. Kit files never change, but if one does, run
`seedkit.py fetch` and `ipfs` again. Pin only kits this way: the filestore
needs its files to stay put, and the controller may remove other torrents'
files to keep within the quota.

To stop pinning a kit: `docker exec alexandria-ipfs ipfs pin rm <folder cid>`
and `ipfs files rm -r /pharos-ember/<kit>`; the files themselves stay.
