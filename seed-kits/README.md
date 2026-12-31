# Seed kits

A seed kit is a folder of openly licensed works that this node builds and
seeds itself, as a hybrid BitTorrent v1+v2 torrent pinned in the
`archive-seed` category. The first one is `alexandria-seed-v1`: 25
public-domain and OpenStax works, listed in `alexandria-seed-v1.json`.

```
seed-kits/
├── alexandria-seed-v1.json   the 25 works: file name, edition, source, license
├── seedkit.py                fetch, manifest, verify, torrent, seed, ipfs, pack (Python 3.9+, standard library only)
└── tests/                    pytest, with a local fake mirror (no internet needed)
```

## Build and seed it (Windows PowerShell, in the repo folder)

```powershell
python seed-kits\seedkit.py fetch --env-file .env --dry-run   # list the links, download nothing
python seed-kits\seedkit.py all --env-file .env
```

`all` does five things:

1. **fetch:** downloads the 25 works into
   `DATA_DIR/library/complete/alexandria-seed-v1`, which qBittorrent sees as
   `/downloads/complete/alexandria-seed-v1`. Project Gutenberg books come from
   Gutenberg's own mirror and a university mirror, as Gutenberg asks scripts to
   do, 2 seconds apart. OpenStax PDFs come from the links in OpenStax's book
   catalog. Each file is checked (a real EPUB or PDF, not an error page) before
   it is kept. Files already there are not downloaded again.
2. **about/ and the manifest:** writes `about/CATALOG.md`, `about/catalog.json`
   (edition, source, link used, date, license, size and SHA-256 of each work)
   and `about/LICENSES.md`, then `MANIFEST.sha256`, and verifies it.
3. **torrent:** writes `DATA_DIR/library/complete/alexandria-seed-v1.torrent`
   and prints its v1 and v2 infohashes and magnet link. The torrent has no
   creation date, so the same files always give the same infohash.
4. **seed:** adds the torrent to qBittorrent (login from `.env`) in
   `archive-seed` with the `alexandria-keep` tag. qBittorrent checks the files,
   finds them complete and seeds. The controller lists it as pinned, so it is
   never stopped or removed.
5. **ipfs:** adds the kit to the node's Kubo (IPFS), pinned, by reference to
   the files (no second copy), checks Kubo's CIDs against its own, and writes
   the kit folder's CID to `DATA_DIR/library/complete/alexandria-seed-v1.ipfs.json`.
   Each work's CID is in `about/catalog.json` already. If Kubo isn't running,
   the torrent is still fine: start it and run `seedkit.py ipfs --env-file .env`.
   See `ipfs/README.md`. `--no-ipfs` skips this step.

Each step also runs on its own: `fetch`, `manifest`, `verify`, `torrent`, `seed`, `ipfs`.
If one link fails, `fetch` names the work and changes nothing else; run it
again later, or give a link with `--url 14=https://...`.

## Pack your own kit

`pack` turns a folder of your own openly licensed files (public-domain scans,
CC0 datasets, your own CC BY writing) into a seed kit the node shares like
`alexandria-seed-v1`:

```powershell
python seed-kits\seedkit.py pack .\my-archive --env-file .env --license public-domain `
    --title "County letters, 1790-1850" --description "Scanned letters from the county archive."
```

It does six things:

1. **checks the folder:** every file under it is shared, in subfolders too,
   except hidden files and folders (`.DS_Store`, `.git`) and anything named
   `MANIFEST*` or `about/` at the top. It stops, changing nothing, at a link,
   an empty file or a name Windows can't hold (`\ < > : " | ? *`), and names
   each one.
2. **copies it into the library:** `DATA_DIR/library/complete/<name>`, where
   qBittorrent and Kubo can see it (it checks there's room, and the copy is
   checked against the original). The original folder stays as it was. The
   name is the folder's name in lower case, or `--name`. Already in the
   library? Point `pack` at that folder and it works in place.
3. **hashes it:** `MANIFEST.sha256` lists every file with its path
   (`sha256sum -c MANIFEST.sha256` checks it), and `about/` holds
   `catalog.json` (size, SHA-256 and IPFS CID of each file), `CATALOG.md` and
   `LICENSES.md`.
4. **makes the torrent:** a hybrid v1+v2 `<name>.torrent` beside the kit, with
   web seeds (below). Same files, same infohash: running `pack` again gives
   the same torrent, and takes the name, title and license from `about/`.
5. **seeds it** in qBittorrent, pinned (`alexandria-keep`), like `seed`.
6. **pins it in IPFS** like `ipfs`, plus a one-entry folder for the web seeds.

The controller reads the kit's `<name>.ipfs.json` and lists the kit in
`node-manifest.json` at its next cycle, so other nodes see it. To do that
now: `docker exec alexandria-controller python app.py once`.

### Web seeds

A web seed (BEP 19) lets a torrent client download the files over plain
HTTPS when no peer has them. By default `pack` adds two public IPFS gateways,
`https://ipfs.io/ipfs/<cid>/` and `https://dweb.link/ipfs/<cid>/`, where
`<cid>` is a folder holding just `<name>/`, because clients ask for
`<web seed><name>/<path>`. They serve the files while any IPFS node (yours,
once it's pinned) provides them. `--gateway URL` picks other gateways,
`--no-gateway-seeds` leaves them out, and `--web-seed URL` adds any HTTPS
folder that holds `<name>/` with the same files (an Internet Archive item, your
own server). Web seeds sit outside the torrent's info dict, so they never
change its infohash.

### Licenses

`--license` is required the first time: `public-domain`, `cc0-1.0`,
`cc-by-4.0`, `cc-by-sa-4.0`, `cc-by-nc-4.0` or `cc-by-nc-sa-4.0`, for every
file in the folder. `pack` can't check it: you're the one saying the files
may be shared. A folder of works under different licenses makes one kit per
license. `--dry-run` lists what would be packed and writes nothing;
`--no-seed` and `--no-ipfs` skip those steps. Without `--env-file`, `pack`
builds the manifest, `about/` and the torrent in place and stops there.

## The manifest

`MANIFEST.sha256` is byte for byte what this gives in the kit folder (Linux,
WSL or Git Bash):

```sh
cd alexandria-seed-v1/
LC_ALL=C find . -maxdepth 1 -type f ! -name "MANIFEST*" -printf "%f\n" | sort | xargs sha256sum > MANIFEST.sha256
sha256sum -c MANIFEST.sha256
```

On Windows without those tools: `python seed-kits\seedkit.py verify --env-file .env`.
It also reports any file that isn't one of the 25 (Windows can drop a
`desktop.ini` into a folder you open in Explorer). The catalog and licenses sit
in `about/`, which the manifest leaves out (`-maxdepth 1`); `catalog.json`
holds their works' SHA-256 too, and the torrent covers every file.

## Other nodes

Project Gutenberg rebuilds its EPUB files now and then, so a fresh `fetch`
months later gives slightly different bytes and a different infohash. The
kit's identity is the first build's manifest and torrent: other nodes should
join with the magnet link (or the `.torrent`) rather than build their own copy.
To pin it on another node, add the magnet to `feeds.txt` as a `keep` line.
The IPFS addresses work the same way: anyone can open a work at
`ipfs://<cid>` from `about/catalog.json`, and another node with Kubo can pin
the whole kit with `ipfs pin add <folder cid>` from `alexandria-seed-v1.ipfs.json`.

If you built the kit with the seedkit.py from before IPFS, run `fetch` again:
it downloads nothing and rewrites `about/` with the CIDs. That changes the
torrent (it covers `about/`), so run `torrent` and `seed` too, and remove the
old torrent in the WebUI (keep the files); `seed` names it.

## Licenses

- 19 works are public domain in the US (Project Gutenberg). Each file is an
  unmodified Gutenberg ebook and carries the Project Gutenberg License.
- The 6 OpenStax books are now CC BY-NC-SA 4.0 (OpenStax moved them off
  CC BY 4.0): free to share with attribution, noncommercial only, adaptations
  under the same license. `about/LICENSES.md` holds the attribution OpenStax
  asks for. So the kit as a whole is shared noncommercially.
- Two works are partial: Euclid is books I-VI (John Casey's 1885 edition) and
  Faraday is volume 1 of 3, because those are what Project Gutenberg has.

## Tests

```sh
python -m pytest seed-kits/tests -q
SEEDKIT_LIBTORRENT=1 python -m pytest seed-kits/tests -q   # also checks the torrent with libtorrent
SEEDKIT_KUBO=http://127.0.0.1:5001 python -m pytest seed-kits/tests -q   # also pins a test kit in a running Kubo
```

The IPFS tests check the CIDs `seedkit.py` computes against ones Kubo 0.43.2
gave for the same files, including trees several levels deep.
