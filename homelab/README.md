# Homelab templates

Pharos Ember packaged for the home-server app stores, so a NAS with spare
storage can run a node without a copy of this repo or a terminal:

```
homelab/
├── compose.yaml          the whole node from published images, set up from one .env
├── .env.example          its settings
├── casaos/Apps/PharosEmber/docker-compose.yml   CasaOS / ZimaOS App Store format
├── umbrel/               an Umbrel community app store (umbrel-app-store.yml + pharos-ember/)
├── unraid/templates/pharos-ember.xml            Unraid Community Applications (Compose package)
├── icon.png              256 px, from assets/logo.png
├── check_templates.py    holds the templates to the rules below, and copies scripts in (CI runs it)
└── tests/
```

All of them are the same stack as the main `docker-compose.yml`: Gluetun,
qBittorrent, the controller, the Kiwix reader, Kubo and the search page, with
the same pinned image versions.

## Before any of this works: the images

The stores install images; they can't build from this repo. The templates
use the two images CI publishes from this repo for amd64 and arm64 (the
images workflow, pull request #22), and the upstream images for the rest,
pinned to the same versions as the main stack:

| Service | Image |
|---|---|
| controller, and the one-shot `setup` | `ghcr.io/sp-squared/pharos-ember-controller:0.1.0` |
| search page and Torznab | `ghcr.io/sp-squared/pharos-ember-torznab:0.1.0` |
| Gluetun, qBittorrent, Kiwix reader, Kubo | upstream, as in `docker-compose.yml` |

So before anyone can install them: the images workflow merged, this
branch merged (the controller image needs `qbit_preseed.py`), a `v0.1.0`
tag pushed (the workflow publishes `:0.1.0` from it), and both packages set
to public on GitHub. Umbrel also wants each image pinned by sha256 digest in
its compose file once published.

The upstream reader and Kubo images don't have this repo's scripts, so the
templates write them in: the reader runs `kiwix/reader.sh` as its entrypoint,
Kubo's entrypoint puts `ipfs/init.sh` into its start-up folder and then
starts Kubo as its image does, and `setup` writes a starting `feeds.txt`.
`python homelab/check_templates.py sync` copies the three files in again after
they change; CI fails while a template differs from them.

## The VPN fails closed

None of the templates carries a working VPN setting. qBittorrent, the
controller and Kubo run only in Gluetun's network (`network_mode:
service:gluetun`) and publish nothing themselves, so until the person
installing fills in their own WireGuard account, Gluetun doesn't start and
nothing shares:

- **compose.yaml / Unraid:** `VPN_SERVICE_PROVIDER`, `WIREGUARD_PRIVATE_KEY`
  and `WIREGUARD_ADDRESSES` are required; `docker compose up` stops with a
  message if one is empty.
- **CasaOS:** the same settings start empty in the install screen; Gluetun
  refuses to start with an empty key.
- **Umbrel:** umbrelOS has no settings screen, so the VPN is a WireGuard
  config file the user drops into Downloads > pharos-ember > vpn as `wg0.conf`
  with the Files app (Gluetun's `custom` provider). No file, no tunnel. The
  catch: other apps allowed to read Downloads can read that file, and so the
  VPN key. The app's description says so.

Kubo's API (5001) is never published. The search page, the reader, the IPFS
gateway and qBittorrent's WebUI are open on the local network, because that is
where a NAS is used; qBittorrent's WebUI has its password, Torznab its key.

## First start without a terminal

On the main stack you run `qbittorrent/setup_qbittorrent.py` once. The
templates can't, so a one-shot `setup` service runs
`controller/qbit_preseed.py` before qBittorrent starts: it writes
qBittorrent's settings file with the WebUI login (QBIT_PASS, stored as
qBittorrent stores it), downloads in `complete/` and `incomplete/`, and
BitTorrent bound to the tunnel (tun0). A password changed later in the WebUI
stays. `setup` also writes a starting `feeds.txt` into the settings folder
the first time (a copy of this repo's); edit it there, and add `peers.txt`
beside it for node sharing.

## Installing

**Unraid 6.12 or 7:** install *Compose Manager Plus* from Community
Applications, add a stack, paste `compose.yaml`, and fill in its `.env` from
`.env.example` (`APPDATA_DIR=/mnt/user/appdata/pharos-ember`,
`LIBRARY_DIR=/mnt/user/pharos-ember`, `PUID=99`, `PGID=100`).

**Unraid 8:** the Compose package template in `unraid/templates/` installs
`homelab/compose.yaml` at a fixed commit (`ComposeSourceCommit`). Set it for a
release with `python homelab/check_templates.py release <full commit>`.

**CasaOS / ZimaOS:** App Store > custom install > import, paste
`casaos/Apps/PharosEmber/docker-compose.yml`, and fill in the settings that
start empty (its install tips list them). Or serve the `casaos/` folder as a
third-party app store (CasaOS adds a store from the URL of a zip of a folder
holding `Apps/`).

**Umbrel:** umbrelOS adds a community app store from the URL of a GitHub repo
whose top folder holds `umbrel-app-store.yml`; here it's `homelab/umbrel/`,
so it needs its own repo (or that folder copied to one). App Store > ... >
Community App Stores > add the URL, install Pharos Ember, put `wg0.conf` in
Downloads > pharos-ember > vpn, restart the app. Its qBittorrent password is
the one Umbrel shows on the app's page.

Ports: the store templates use 9190 (search page, the app's main page), 9191
(reader), 9192 (qBittorrent WebUI) and 9193 (IPFS gateway), which clash with
fewer apps than 8080-9090. compose.yaml keeps the main stack's ports and lets
you change them in `.env`.

## Submitting to the stores

Each store's own listing is public and goes out under the submitter's name.
Nothing here has been submitted. What each asks for, from their own pages
(read Dec 31, 2026):

- **CasaOS App Store** (IceWhaleTech/CasaOS-AppStore, pull request): a
  folder under `Apps/` with `docker-compose.yml` and its `x-casaos` block
  (id, main, port_map, title, icon, category, version, architectures),
  icon and screenshots, tested on CasaOS; it must pass `docker compose config`.
  Images from a public registry for amd64 and arm64.
- **Umbrel App Store** (getumbrel/umbrel-apps, pull request): Umbrel asks
  people to request apps rather than open pull requests unless they develop
  or maintain the app (as this project's maintainer does). It needs `umbrel-app.yml` and
  `docker-compose.yml`, public images for amd64 and arm64 pinned by sha256
  digest, data only under `${APP_DATA_DIR}`, no Docker socket and the least
  privilege; their linter (`npm run lint:apps -- pharos-ember --check-images`);
  a test install on an Umbrel; screenshots and a logo (Umbrel designs the
  icon and gallery). Expect questions about Gluetun's `NET_ADMIN` and
  `/dev/net/tun` (Umbrel's own Tailscale app uses both) and about the VPN file
  in Downloads. The community store above needs no review.
- **Unraid Community Applications** (ca.unraid.net/submit): one public,
  active GitHub repo for all your templates, with an OSI license file, a
  `ca_profile.xml` describing the submitter (a non-empty `<Profile>`), and
  the template XML (a `templates/` folder is suggested); icons on GitHub;
  then Validate and Scan on the submit page, and a support link
  (`<Support>`; a forum thread is usual). Compose packages need Unraid 8.0.0+.
  CA discourages one repo per app, so a `sp-squared/unraid-templates` repo
  holding `pharos-ember.xml` and the profile is the usual shape.

## Not tested yet

- No published images exist yet, so no template has been installed on a real
  CasaOS, Umbrel or Unraid box. The `setup` command and Kubo's entrypoint
  were run in their images here (feeds.txt written, login set, Kubo's
  gateway on 8082); the Kiwix image couldn't be pulled here. `docker compose config` accepts all three, and
  `check_templates.py` checks the rules above.
- `qbit_preseed.py` was checked against qBittorrent 4.6.3 (login accepted,
  wrong password refused, settings read back); the templates run
  linuxserver's qBittorrent 5.3.2.
- Whether CasaOS honours `depends_on` conditions (setup before
  qBittorrent) and runs Umbrel's `hooks/pre-start` with `UMBREL_ROOT` set
  needs a real box.
- The Unraid 8 Compose package fields come from CA's field reference; how
  its `<Config>` entries reach the Compose project's `.env` isn't documented
  there yet.
