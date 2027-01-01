"""New Alexandria allocator.

Every CHECK_INTERVAL_SECONDS it:
  1. rewrites the Kiwix library from the finished .zim files, and counts
     everything finished (EPUBs, PDFs and Internet Archive folders too; those
     open from the search page, only ZIMs open in the Kiwix reader),
  2. syncs its SQLite state with qBittorrent (status, size, finished or not),
  3. reads the sources in feeds.txt and works out each torrent's size and how
     many seeders its swarm has (tracker scrape),
  4. adds the rarest torrents to qBittorrent, in its own category, until
     MAX_STORAGE_GB is allocated (counted from qBittorrent's total_size, so a
     half-downloaded torrent counts at its full size); "rarest" means held by
     the fewest other nodes in peers.txt first, then fewest swarm seeders,
  5. if that ever goes over the quota (a magnet turned out big, or you lowered
     MAX_STORAGE_GB), follows OVER_QUOTA_ACTION.

When it starts, it also applies the node's qBittorrent settings, including
the bandwidth limits from .env (QBIT_DOWNLOAD_LIMIT, QBIT_UPLOAD_LIMIT and
the scheduled slower limits; see bandwidth.py). Change them in .env and run
`docker compose up -d`: the controller is recreated and applies them.

Retention: by default it never deletes anything. A torrent with no seeders,
a stalled one or one whose tracker is gone keeps seeding forever, because
archive swarms depend on peers that come back now and then. Removing torrents
is opt-in (PRUNE_WELL_SEEDED, OVER_QUOTA_ACTION=remove), and even then only
torrents with at least PRUNE_SEEDERS seeders elsewhere are removed once
finished. Rotation (PRUNE_WELL_SEEDED=true) removes such a torrent only to
fit a dying one, with 1 to PRUNE_FOR_SEEDERS seeders, that doesn't fit
otherwise, and only after a working tracker confirms the count;
PRUNE_WELL_SEEDED=dry-run logs what it would remove and removes nothing. It
never removes torrents tagged `alexandria-keep` (or from a `keep ` line in
feeds.txt), seed kits, torrents you put in its category by hand, or torrents
it pinned in IPFS. Every removal is logged (`python app.py evictions`).

Collections: `collection NAME SIZE` lines in feeds.txt give the sources under
them a share of MAX_STORAGE_GB (see sources.py); nothing more is added from a
collection once it holds that much, and rotation for one of its torrents only
removes torrents of the same collection when the collection is what's full.

Rare torrents in IPFS: with IPFS_PIN_RARE=true it pins finished torrents
whose trackers are dead or that have IPFS_RARE_SEEDERS seeders or fewer in
Kubo, by reference, and lists their CID in the node manifest (see rarepin.py).

It only ever touches torrents in its own category, never ones you added
yourself.

Commands (inside the container: docker exec alexandria-controller python app.py ...):
    python app.py                 run the loop (the container's default)
    python app.py once            one cycle, then exit
    python app.py status          totals by status
    python app.py list [STATUS]   every torrent it knows, or those with STATUS
    python app.py events [N]      the last N things it did (default 30)
    python app.py allow HASH      let it add a torrent again that you removed by hand
    python app.py evictions [N]   the last N torrents it removed or would remove (dry-run)
    python app.py collections     each collection in feeds.txt: its size limit and use
    python app.py manifest        the node manifest: what this node seeds, for other nodes
    python app.py node            this node's IPNS address and its last publish
    python app.py peers           the other nodes in peers.txt (and found through them) and what they hold
    python app.py alerts          rescue alerts received from other nodes, and those sent
    python app.py hash            hash the finished downloads now (libhash.py)
    python app.py hashes          what the library hash tables hold, and what matches
    python app.py vpn             the tunnel, qBittorrent's interface and port, held torrents
    python app.py check           check the whole node in one pass: VPN, qBittorrent
                                  login, Kubo and the Kiwix reader (also --check;
                                  add --home-ip <your IP> to rule out a leak; see doctor.py)

Each cycle it also writes node-manifest.json in the state folder: the finished
torrents and seed kits this node shares, for other Pharos Ember nodes (see
manifest.py). With FEDERATION_PUBLISH=true it also publishes that file over
IPFS under the node's own key, so other nodes can read it (see publish.py),
and reads the manifests of the nodes listed in peers.txt (see peers.py),
and, with FEDERATION_GOSSIP, of the nodes those share. With FEDERATION_ALERTS
it sends and receives rescue alerts over IPFS PubSub for works down to their
last seeder (see alerts.py).

Before adding a torrent it checks that it doesn't hold the same files already
under another infohash (a ZIM offered by two feeds in two torrents, a seed kit
with the same CID from a peer); see content.py. CONTENT_DEDUP=false turns
that off.

After every cycle, and every LIBRARY_HASH_INTERVAL_SECONDS, it hashes what
has finished downloading (md5, SHA-256 and the v2 Merkle root of each file,
and of the files inside .zip and .tar archives) and reads the file lists of
the node's .torrent files, into two Parquet tables in DATA_DIR/library/hashes
(see libhash.py). It runs in a separate process, so a big ZIM never holds up
a cycle. LIBRARY_HASH=false turns it off.

It also writes node-status.json there for the control panel on the search
page (http://localhost:9090/status): storage, the rarest torrents it rescued,
connected peers and the other nodes. That file never leaves the machine
(see status.py).

Beside the loop, the VPN guard (vpnguard.py) checks the tunnel every 15 s and
stops every torrent while it is down; no cycle runs while it holds them.
At start the controller refuses an empty, placeholder or well-known default
QBIT_PASS (see credential_problems).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

import requests

import alerts
import bandwidth
import content
import archival
import doctor
import kiwix_library
import libhash
import manifest
import sources
import peers
import status
from kubo import Kubo, KuboError
from rarepin import RarePinner
from publish import KEY_NAME, Publisher
from qbit import Qbit, QbitError
from statedb import IN_CLIENT, StateDB
from torrentmeta import TorrentInfo, scrape_seeders
from vpnguard import GuardSettings, VpnGuard

log = logging.getLogger("alexandria")
GB = 1024 ** 3
OVER_QUOTA_ACTIONS = ("stop", "remove", "none")
PRUNE_MODES = {"1": "on", "true": "on", "yes": "on", "on": "on",
               "": "off", "0": "off", "false": "off", "no": "off", "off": "off",
               "dry-run": "dry-run", "dryrun": "dry-run", "dry_run": "dry-run"}


def env(name, default, cast=str):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    if cast is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return cast(raw.strip())


@dataclass
class Config:
    qbit_url: str = env("QBIT_URL", "http://localhost:8080")
    qbit_user: str = env("QBIT_USER", "admin")
    qbit_pass: str = env("QBIT_PASS", "")
    max_storage: int = int(env("MAX_STORAGE_GB", 400, float) * GB)
    max_torrent: int = int(env("MAX_TORRENT_GB", 0, float) * GB)   # 0 = no per-torrent limit
    min_free: int = int(env("MIN_FREE_GB", 20, float) * GB)
    # hard stop: below this much free space nothing is added, unfinished
    # downloads are stopped and nothing is published or read from peers (0 = off)
    disk_floor: int = int(env("DISK_FLOOR_GB", 10, float) * GB)
    interval: int = env("CHECK_INTERVAL_SECONDS", 3600, int)
    feeds_file: str = env("FEEDS_FILE", "/config/feeds.txt")
    # STATE_FILE is the older setting; its folder is used when STATE_DIR is unset
    state_dir: str = env("STATE_DIR", os.path.dirname(env("STATE_FILE", "/data/state.json")))
    downloads: str = env("DOWNLOADS_DIR", "/downloads")
    category: str = env("CATEGORY", env("ARCHIVE_CATEGORY", "archive-seed"))
    keep_tag: str = env("KEEP_TAG", "alexandria-keep")
    # false (default), true, or dry-run (log what would be removed, remove nothing)
    prune: str = env("PRUNE_WELL_SEEDED", "false")
    prune_seeders: int = env("PRUNE_SEEDERS", 10, int)
    # only torrents with 1 to this many swarm seeders can make it remove others
    prune_for: int = env("PRUNE_FOR_SEEDERS", 2, int)
    over_quota: str = env("OVER_QUOTA_ACTION", "stop").lower()
    max_adds: int = env("MAX_ADDS_PER_CYCLE", 10, int)
    max_lookups: int = env("MAX_LOOKUPS_PER_CYCLE", 100, int)
    scrape_ttl: float = env("SCRAPE_TTL_HOURS", 12, float) * 3600
    cooldown: float = env("REMOVED_COOLDOWN_DAYS", 30, float) * 86400
    retry_failed: float = env("RETRY_FAILED_HOURS", 24, float) * 3600
    ia_rows: int = env("IA_SEARCH_ROWS", 50, int)
    configure_qbit: bool = env("CONFIGURE_QBIT", True, bool)
    max_active_downloads: int = env("QBIT_MAX_ACTIVE_DOWNLOADS", 5, int)
    # node sharing: publish node-manifest.json over IPFS (publish.py); off by default
    federation_publish: bool = env("FEDERATION_PUBLISH", False, bool)
    ipfs_api: str = env("IPFS_API_URL", "http://localhost:5001")
    republish_hours: float = env("FEDERATION_REPUBLISH_HOURS", 12, float)
    peers_file: str = env("PEERS_FILE", "/config/peers.txt")
    peer_timeout: float = env("PEER_TIMEOUT_SECONDS", 60, float)
    peer_max_bytes: int = int(env("PEER_MAX_MB", 4, float) * 1024 * 1024)
    peer_stale: float = env("PEER_STALE_DAYS", 7, float) * 86400
    # how much reading peers may do: nodes per cycle, minutes between two reads
    # of one node, and entries kept for all peers' lists together
    peer_reads: int = env("PEER_READS_PER_CYCLE", 20, int)
    peer_interval: float = env("PEER_READ_INTERVAL_MINUTES", 55, float) * 60
    peer_max_items: int = env("PEER_MAX_TOTAL_ITEMS", 200_000, int)
    # works that this many other nodes already hold go to the back (0 = ignore peers)
    target_copies: int = env("FEDERATION_TARGET_COPIES", 3, int)
    # imports from `mirror` peers: total size cap (-1 = 10% of MAX_STORAGE_GB) and per cycle
    peer_import_gb: float = env("PEER_IMPORT_MAX_GB", -1, float)
    peer_import_per_cycle: int = env("PEER_IMPORT_MAX_PER_CYCLE", 5, int)
    # VPN guard (vpnguard.py): stop all torrents while the tunnel is down
    vpn_guard: bool = env("VPN_GUARD", True, bool)
    vpn_interface: str = env("VPN_INTERFACE", "tun0")
    vpn_health_url: str = env("VPN_HEALTH_URL", "http://127.0.0.1:9999")
    vpn_guard_interval: float = env("VPN_GUARD_INTERVAL_SECONDS", 15, float)
    vpn_guard_grace: float = env("VPN_GUARD_GRACE_SECONDS", 30, float)
    port_forwarding: bool = env("VPN_PORT_FORWARDING", False, bool)
    forwarded_port_file: str = env("FORWARDED_PORT_FILE", "/gluetun/forwarded_port")
    port_forward_grace: float = env("PORT_FORWARD_GRACE_SECONDS", 300, float)
    port_forward_guard: str = env("PORT_FORWARD_GUARD", "stop")
    # rare torrents pinned in IPFS by reference (rarepin.py); off by default
    ipfs_pin_rare: bool = env("IPFS_PIN_RARE", False, bool)
    ipfs_rare_seeders: int = env("IPFS_RARE_SEEDERS", 2, int)
    ipfs_library: str = env("IPFS_LIBRARY_DIR", "/data/library")   # DOWNLOADS_DIR as Kubo sees it
    ipfs_pin_item_max: int = int(env("IPFS_PIN_ITEM_MAX_GB", 20, float) * GB)
    ipfs_pin_total_max: int = int(env("IPFS_PIN_TOTAL_MAX_GB", 200, float) * GB)
    ipfs_pin_per_cycle: int = env("IPFS_PIN_PER_CYCLE", 1, int)
    swarm_check: float = env("SWARM_CHECK_HOURS", 24, float) * 3600
    swarm_checks_per_cycle: int = env("SWARM_CHECKS_PER_CYCLE", 50, int)
    # friends of friends (peers.py): share the peers.txt addresses / read the ones peers share
    gossip_share: bool = env("FEDERATION_GOSSIP_SHARE", False, bool)
    gossip: bool = env("FEDERATION_GOSSIP", False, bool)
    gossip_depth: int = env("FEDERATION_GOSSIP_DEPTH", 1, int)
    gossip_max_peers: int = env("FEDERATION_GOSSIP_MAX_PEERS", 20, int)
    gossip_per_peer: int = env("FEDERATION_GOSSIP_PER_PEER", 10, int)
    # rescue alerts over IPFS PubSub (alerts.py); needs FEDERATION_PUBLISH for the key
    alerts: bool = env("FEDERATION_ALERTS", False, bool)
    alert_repeat: float = env("FEDERATION_ALERT_REPEAT_HOURS", 24, float) * 3600
    alert_max_per_hour: int = env("FEDERATION_ALERT_MAX_PER_HOUR", 20, int)
    alert_keep: float = env("FEDERATION_ALERT_DAYS", 3, float) * 86400
    alert_min_cycle: float = env("ALERT_MIN_CYCLE_SECONDS", 600, float)
    # skip torrents whose files this node already holds under another infohash (content.py)
    dedup: bool = env("CONTENT_DEDUP", True, bool)
    max_exports: int = env("MAX_EXPORTS_PER_CYCLE", 20, int)
    # library hashing (libhash.py): after every cycle and at least this often
    library_hash: bool = env("LIBRARY_HASH", True, bool)
    library_hash_interval: float = env("LIBRARY_HASH_INTERVAL_SECONDS", 300, float)

    @property
    def peer_import_cap(self) -> int:
        if self.peer_import_gb < 0:
            return self.max_storage // 10
        return int(self.peer_import_gb * GB)

    def __post_init__(self):
        if self.over_quota not in OVER_QUOTA_ACTIONS:
            raise ValueError(f"OVER_QUOTA_ACTION must be one of {', '.join(OVER_QUOTA_ACTIONS)}")
        raw = str(self.prune).strip().lower() if not isinstance(self.prune, bool) else \
            ("true" if self.prune else "false")
        if raw not in PRUNE_MODES:
            raise ValueError("PRUNE_WELL_SEEDED must be false, true or dry-run")
        self.prune_mode = PRUNE_MODES[raw]
        self.prune = self.prune_mode != "off"
        # qBittorrent speed limits from .env; a typo stops the controller at start
        self.limits = bandwidth.preferences(lambda k: os.environ.get(k, ""))
        peers.Gossip(self.gossip_depth, self.gossip_max_peers, self.gossip_per_peer)  # checks them
        self.guard = GuardSettings(
            interface=self.vpn_interface, health_url=self.vpn_health_url,
            grace=self.vpn_guard_grace, port_forwarding=self.port_forwarding,
            port_file=self.forwarded_port_file, port_grace=self.port_forward_grace,
            port_action=self.port_forward_guard)

    @property
    def complete_dir(self):
        return os.path.join(self.downloads, "complete")

    @property
    def incomplete_dir(self):
        return os.path.join(self.downloads, "incomplete")

    @property
    def library_file(self):
        return os.path.join(self.downloads, "library.xml")

    @property
    def db_file(self):
        return os.path.join(self.state_dir, "alexandria.db")

    @property
    def manifest_file(self):
        return os.path.join(self.state_dir, manifest.FILE_NAME)

    @property
    def status_file(self):
        return os.path.join(self.state_dir, status.FILE_NAME)


# ------------------------------------------------------------------ secrets
# Placeholders and the well-known defaults people forget to change. Compared
# with case, spaces, dashes and underscores ignored.
WEAK_PASSWORDS = {
    "admin", "adminadmin", "administrator", "changeme", "changethis", "default",
    "letmein", "pass", "passw0rd", "password", "password1", "placeholder",
    "qbittorrent", "qwerty", "secret", "test", "example", "yourpassword",
    "123456", "1234567", "12345678", "123456789", "1234567890", "000000", "111111",
}
PLACEHOLDER_HINTS = ("changeme", "placeholder", "yourpass", "replaceme", "example", "xxxx")
QBIT_MIN_PASSWORD = 6            # qBittorrent's own minimum
QBIT_GOOD_PASSWORD = 12          # shorter still starts, with a warning


def _norm(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch not in " -_.")


def looks_like_placeholder(value: str) -> bool:
    v = value.strip()
    n = _norm(v)
    return (n in WEAK_PASSWORDS or any(h in n for h in PLACEHOLDER_HINTS)
            or (v.startswith("<") and v.endswith(">")) or (n and len(set(n)) == 1))


def credential_problems(user: str, password: str) -> tuple[list[str], list[str]]:
    """(errors, warnings) for the qBittorrent login in .env. An error stops
    the controller at start; it never prints the password."""
    errors, warnings = [], []
    if not password:
        errors.append("QBIT_PASS is empty. Set it in .env (see README: first start of qBittorrent).")
        return errors, warnings
    if looks_like_placeholder(password):
        errors.append("QBIT_PASS is a placeholder or a well-known default password. "
                      "Pick a long random one, put it in .env and run "
                      "qbittorrent/setup_qbittorrent.py (README step 2).")
    elif user and _norm(password) == _norm(user):
        errors.append("QBIT_PASS is the same as QBIT_USER. Pick a long random password.")
    elif len(password) < QBIT_MIN_PASSWORD:
        errors.append(f"QBIT_PASS is shorter than {QBIT_MIN_PASSWORD} characters, "
                      "which qBittorrent refuses.")
    elif len(password) < QBIT_GOOD_PASSWORD:
        warnings.append(f"QBIT_PASS has fewer than {QBIT_GOOD_PASSWORD} characters; "
                        "a longer random one is safer.")
    return errors, warnings


def alloc_size(t: dict) -> int:
    """Bytes a torrent claims: its full size, finished or not. 0 while a magnet
    is still fetching metadata (qBittorrent reports -1 or 0 then)."""
    for key in ("total_size", "size"):
        v = t.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return 0


def client_status(t: dict) -> str:
    """qBittorrent's state for a torrent, as one of the allocator's statuses."""
    state = t.get("state", "")
    if state in ("error", "missingFiles"):
        return "error"
    if state.startswith(("stopped", "paused")):
        return "stopped"
    if state in ("metaDL", "forcedMetaDL") or alloc_size(t) == 0:
        return "added"
    return "seeding" if t.get("progress", 0) >= 1 else "downloading"


# ------------------------------------------------------------------ allocator
class Allocator:
    def __init__(self, cfg: Config, qb: Qbit, http: requests.Session | None = None,
                 now=time.time, disk_free=None, db: StateDB | None = None, state_free=None,
                 disk_usage=None):
        self.cfg, self.qb = cfg, qb
        self.http = http or requests.Session()
        self.http.headers.setdefault("User-Agent", "new-alexandria-allocator/1.1")
        self.now = now
        self.disk_free = disk_free or (lambda: _disk_free(cfg.downloads))
        # the database's folder is a Docker volume, often on another drive
        self.state_free = state_free or (lambda: _disk_free(cfg.state_dir))
        self.disk_usage = disk_usage or (lambda: _disk_usage(cfg.downloads))
        self.db = db or StateDB(cfg.db_file, now=now)
        self.configured = False
        self.publisher = Publisher(Kubo(cfg.ipfs_api), self.db, now,
                                   republish_seconds=cfg.republish_hours * 3600)
        self.peer_reader = peers.PeerReader(
            Kubo(cfg.ipfs_api), self.db, now, max_bytes=cfg.peer_max_bytes,
            timeout=cfg.peer_timeout, own_address=lambda: self.publisher.state().get("name"),
            max_reads=cfg.peer_reads, interval=cfg.peer_interval,
            max_total_items=cfg.peer_max_items)
        self.rare = RarePinner(cfg, qb, Kubo(cfg.ipfs_api), self.db, now)
        self._kits: set[str] = set()
        self._collections: dict[str, sources.Collection] = {}
        self._source_coll: dict[str, str] = {}
        self.alerts = alerts.RescueAlerts(
            Kubo(cfg.ipfs_api), self.db, now, KEY_NAME, repeat_seconds=cfg.alert_repeat,
            max_per_hour=cfg.alert_max_per_hour, keep_seconds=cfg.alert_keep,
            peer_stale=cfg.peer_stale)
        self.listener: alerts.Listener | None = None
        self.last_cycle_at = 0.0

    def start_listener(self) -> None:
        """Listen for rescue alerts (FEDERATION_ALERTS) in a background thread."""
        if self.cfg.alerts and self.listener is None:
            self.listener = alerts.Listener(Kubo(self.cfg.ipfs_api))
            self.listener.start()
            log.info("rescue alerts: listening on IPFS PubSub topic %s", alerts.TOPIC)

    # ---- setup
    def configure_qbit(self) -> None:
        """Everything qBittorrent needs for archival seeding, applied at every
        start, so `docker compose up -d` is the whole setup (archival.py). The
        WebUI login itself is set before qBittorrent starts
        (qbittorrent/webui_login.py)."""
        c = self.cfg
        make_dirs(c.complete_dir, c.incomplete_dir)
        self.qb.ensure_category(c.category, c.complete_dir)
        if c.configure_qbit:
            self.qb.set_preferences(archival.preferences(
                c.complete_dir, c.incomplete_dir, c.max_active_downloads, c.limits))
            log.info("qBittorrent speed limits: %s", bandwidth.describe(c.limits))
            self.pin_no_limits()
        self.configured = True

    def pin_no_limits(self) -> None:
        """'No limit' on every torrent in the category, so turning global share
        limits back on later can't stop them either."""
        try:
            todo = archival.needs_no_limit(self.qb.torrents(category=self.cfg.category))
            if todo:
                self.qb.set_share_limits(todo, archival.NO_LIMIT)
                log.info("share limits: set 'no limit' on %d torrent(s)", len(todo))
        except (QbitError, requests.RequestException) as exc:
            log.warning("could not set share limits: %s", exc)

    # ---- one pass
    def run_once(self) -> dict:
        c = self.cfg
        self.last_cycle_at = self.now()
        books = kiwix_library.refresh(c.library_file, c.complete_dir)
        if not self.configured:
            self.configure_qbit()

        everything = self.qb.torrents()
        ours = [t for t in everything if t.get("category") == c.category]
        self.sync(ours, {t["hash"].lower() for t in everything})
        self._kits = set(manifest.read_kits(c.complete_dir))
        summary = {"added": [], "pruned": [], "would_prune": [], "over_quota": [],
                   "restarted": [], "disk_low": None, "held_for_disk": [], "ipfs_pinned": [],
                   "duplicates": []}
        self._would = summary["would_prune"]
        self.poll_alerts()
        if c.dedup:
            self.index_content(ours)

        summary["over_quota"] = self.handle_over_quota(ours)
        if summary["over_quota"] and c.over_quota == "remove":
            ours = self.qb.torrents(category=c.category)
        low = summary["disk_low"] = self.disk_low()
        if low:
            summary["held_for_disk"] = self.hold_for_disk(ours, low)
        else:
            summary["restarted"] = self.restart_held(ours) + self.restart_disk_held(ours)
        summary["kits_failed"] = self.check_peer_kits(ours)

        used = sum(alloc_size(t) for t in ours)
        pending = any(alloc_size(t) == 0 for t in ours)     # magnet still fetching metadata
        available = self.available(used, ours)
        present = {t["hash"].lower() for t in everything}
        import_used, imports = self.db.imported_bytes(), 0
        candidates = [] if low else self.ranked_candidates(present)
        budgets, coll_used, coll_of = self.collection_use(ours)

        for cand in candidates:
            if len(summary["added"]) >= c.max_adds:
                break
            size = cand["size"]
            coll = cand.get("collection")
            coll_left = budgets[coll] - coll_used.get(coll, 0) if coll in budgets else None
            if cand.get("import"):          # from a `mirror` peer: capped, never makes room
                if (imports >= c.peer_import_per_cycle or not size
                        or import_used + size > c.peer_import_cap or size > available):
                    continue
            if self.duplicate(cand):         # its files are here already (content.py)
                summary["duplicates"].append(cand["name"])
                continue
            if size is None:                 # magnet with unknown size: one at a time
                if pending or available <= 0 or (coll_left is not None and coll_left <= 0):
                    continue
                pending = True
            elif (size > c.max_storage or (c.max_torrent and size > c.max_torrent)
                  or (coll in budgets and size > budgets[coll])):
                continue
            elif size > (room := available if coll_left is None else min(available, coll_left)):
                # the collection is what's full: only its own torrents make room
                scope = ({h for h, k in coll_of.items() if k == coll}
                         if coll_left is not None and size > coll_left else None)
                freed = self.make_room(cand, size - room, ours, scope) if c.prune else []
                if not freed:
                    continue
                summary["pruned"] += [t["name"] for t in freed]
                freed_hashes = {t["hash"] for t in freed}
                ours = [t for t in ours if t["hash"] not in freed_hashes]
                available += sum(alloc_size(t) for t in freed)
                for t in freed:
                    if coll_of.get(t["hash"]):
                        coll_used[coll_of[t["hash"]]] -= alloc_size(t)
            try:
                self.add(cand)
            except (QbitError, requests.RequestException) as exc:
                log.warning("could not add %s: %s", cand["name"], exc)
                self.db.event(cand["infohash"], "add-failed", str(exc)[:300])
                continue
            summary["added"].append(cand["name"])
            if cand.get("import"):
                imports += 1
                import_used += size
            available -= size or 0
            used += size or 0
            if coll in budgets:
                coll_used[coll] = coll_used.get(coll, 0) + (size or 0)

        if summary["added"]:
            books = kiwix_library.refresh(c.library_file, c.complete_dir)
        if low:          # no IPFS adds or pins, no peer lists into the database
            log.warning("free disk space under DISK_FLOOR_GB (%s): nothing added, %d unfinished "
                        "download(s) stopped, node manifest not published, peers not read. "
                        "Free some space; it all starts again by itself.", low,
                        len(summary["held_for_disk"]))
        else:
            try:
                summary["ipfs_pinned"] = self.rare.run(ours, self._kits)
            except Exception as exc:          # IPFS trouble never stops the cycle
                log.warning("rare-torrent IPFS pinning failed this cycle: %s", exc)
            self.write_manifest()
            summary["alerts_sent"] = self.send_alerts(ours)
            self.read_peers()
        items = kiwix_library.count_items(c.complete_dir)
        self.db.set_kv("last_run", {"at": self.now(), "used": used, "books": books,
                                    "items": items, **summary})
        self.write_status()
        log.info("cycle done: %d added, %d pruned%s, %d over quota, %d restarted%s; "
                 "%s of %s allocated; %s",
                 len(summary["added"]), len(summary["pruned"]),
                 f" ({len(summary['would_prune'])} would be, dry run)" if summary["would_prune"] else "",
                 len(summary["over_quota"]), len(summary["restarted"]),
                 f", {len(summary['ipfs_pinned'])} pinned in IPFS" if summary["ipfs_pinned"] else "",
                 _fmt_size(used) if used else "0", _fmt_size(c.max_storage),
                 on_node(items, books))
        return summary

    def write_manifest(self) -> dict | None:
        """Write node-manifest.json: what this node shares, for other nodes,
        and publish it with FEDERATION_PUBLISH. A problem here is logged and
        never stops the cycle."""
        c = self.cfg
        try:
            node = None
            if c.federation_publish:
                try:
                    node = self.publisher.node_name()
                except KuboError as exc:
                    node = self.publisher.state().get("name")
                    log.warning("IPFS (Kubo) not ready for publishing: %s", exc)
            ours = self.qb.torrents(category=c.category)
            rows = {r["infohash"]: r for r in self.db.all()}
            pins = {ih: p["cid"] for ih, p in self.rare.pins().items() if p.get("cid")}
            m = manifest.build(ours, rows, manifest.read_kits(c.complete_dir), c.keep_tag,
                               self.now(), node=node, pins=pins, peers=self.shared_peers())
            if manifest.write(c.manifest_file, m):
                log.info("node manifest: %d finished item(s), %d seed kit(s)",
                         len(m["items"]), len(m["kits"]))
        except Exception as exc:
            log.warning("could not write the node manifest: %s", exc)
            return None
        if c.federation_publish and node:
            try:
                with open(c.manifest_file, "rb") as fh:
                    self.publisher.publish(fh.read())
            except Exception as exc:
                log.warning("could not publish the node manifest: %s", exc)
        return m

    def shared_peers(self) -> list[str] | None:
        """FEDERATION_GOSSIP_SHARE: the addresses in peers.txt, minus `private`
        ones, that were read within PEER_STALE_DAYS. Never names, never peers
        this node only found through others."""
        c = self.cfg
        if not c.gossip_share:
            return None
        listed = {p.address for p in peers.read_peers(c.peers_file) if not p.private}
        return self.db.shareable_peers(listed, self.now() - c.peer_stale)

    def write_status(self) -> dict | None:
        """Write node-status.json for the control panel (status.py). Stays on
        this machine; a problem here is logged and never stops the cycle."""
        c = self.cfg
        try:
            snap = status.build(
                self.db, self.qb.torrents(category=c.category), now=self.now(),
                quota=c.max_storage, min_free=c.min_free, interval=c.interval,
                disk=self.disk_usage(), keep_tag=c.keep_tag, peer_stale=c.peer_stale,
                federation_publish=c.federation_publish,
                kits=manifest.read_kits(c.complete_dir), disk_floor=c.disk_floor)
            status.write(c.status_file, snap)
            return snap
        except Exception as exc:
            log.warning("could not write the status file: %s", exc)
            return None

    def read_peers(self) -> dict | None:
        """Read the manifests of the nodes in peers.txt and, with
        FEDERATION_GOSSIP, the nodes they share. Only reads and records; a
        problem here never stops the cycle."""
        c = self.cfg
        try:
            listed = peers.read_peers(c.peers_file)
            if not listed and not self.db.peers():
                return None
            gossip = None
            if c.gossip:
                gossip = peers.Gossip(c.gossip_depth, c.gossip_max_peers, c.gossip_per_peer,
                                      since=self.now() - c.peer_stale)
            result = self.peer_reader.read_all(listed, gossip)
            if listed:
                found = f", {len(result['found'])} found through them" if gossip else ""
                log.info("peers: %d read, %d not reachable, %d not due yet%s", len(result["ok"]),
                         len(result["failed"]), len(result["waiting"]), found)
            return result
        except Exception as exc:
            log.warning("could not read peers: %s", exc)
            return None

    # ---- rescue alerts (alerts.py)
    def send_alerts(self, ours: list[dict]) -> list[str]:
        """FEDERATION_ALERTS with FEDERATION_PUBLISH: alert other nodes about
        works down to one seeder. Never stops the cycle."""
        c = self.cfg
        if not (c.alerts and c.federation_publish):
            return []
        try:
            rows = {r["infohash"]: r for r in self.db.all()}
            return self.alerts.send(ours, rows, self.publisher.state().get("name"))
        except Exception as exc:
            log.warning("rescue alerts: could not send: %s", exc)
            return []

    def poll_alerts(self) -> int:
        """Check and store the alerts the listener queued. Returns how many
        concern a work this node could add (its feeds list it, or a mirror
        peer holds it), so the main loop can start a cycle early."""
        if self.listener is None:
            return 0
        try:
            msgs = self.listener.drain()
            if not msgs:
                return 0
            kept = self.alerts.receive(msgs, own=self.publisher.state().get("name"))
        except Exception as exc:
            log.warning("rescue alerts: could not read them: %s", exc)
            return 0
        n = 0
        for a in kept:
            row = self.db.get(a["ih"])
            if (row and row["status"] == "candidate") or self.db.mirror_holds(a["ih"]):
                n += 1
            elif not row or row["status"] not in IN_CLIENT:
                log.info("rescue alert for %s: your feeds don't list it and no mirror peer "
                         "holds it, so it isn't added (magnet:?xt=urn:btih:%s)", a["ih"], a["ih"])
        return n

    def rescue_wanted(self) -> dict[str, int]:
        if not self.cfg.alerts:
            return {}
        try:
            return self.alerts.wanted()
        except Exception as exc:
            log.warning("rescue alerts: %s", exc)
            return {}

    # ---- content dedup (content.py)
    def index_content(self, ours: list[dict]) -> None:
        """Record the content keys of every torrent in our category that
        has none yet: from the cached .torrent, or exported from qBittorrent
        once its metadata is in (up to MAX_EXPORTS_PER_CYCLE). Seed kits also
        get their IPFS CID. Never stops the cycle."""
        try:
            kits = manifest.read_kits(self.cfg.complete_dir)
        except Exception:
            kits = {}
        exports = 0
        for t in ours:
            ih = t["hash"].lower()
            try:
                kit = kits.get(t.get("name") or "")
                if kit and kit.get("cid"):
                    self.db.add_content(ih, f"cid:{kit['cid']}")
                if self.db.has_content(ih) and any(
                        not k.startswith("cid:") for k, _ in self.db.content_keys(ih)):
                    continue
                data = self._load_torrent(ih)
                if data is None:
                    if alloc_size(t) == 0 or exports >= self.cfg.max_exports:
                        continue
                    tried = self.db.get_kv(f"export_failed:{ih}")
                    if tried and self.now() - tried < self.cfg.retry_failed:
                        continue
                    exports += 1
                    try:
                        data = self.qb.export(ih)
                        TorrentInfo.from_bytes(data)          # a real .torrent?
                    except Exception as exc:
                        log.debug("could not export %s from qBittorrent: %s", ih, exc)
                        self.db.set_kv(f"export_failed:{ih}", self.now())
                        continue
                    self._save_torrent(ih, data)
                self._index(ih, data)
            except Exception as exc:
                log.debug("could not index the content of %s: %s", ih, exc)

    def _index(self, infohash: str, data: bytes) -> dict | None:
        try:
            desc = content.from_torrent(data)
        except Exception as exc:
            log.debug("could not read the files of %s: %s", infohash, exc)
            return None
        keep = [(k, n) for k, n in self.db.content_keys(infohash) if k.startswith("cid:")]
        # btih: the torrent itself, so a torrent with no big files is indexed once too
        self.db.set_content(infohash, [(f"btih:{infohash.lower()}", 0)]
                            + content.keys_for(desc) + keep)
        return desc

    def duplicate(self, cand: dict) -> str | None:
        """CONTENT_DEDUP: the infohash of a torrent in qBittorrent that holds
        the same files as this candidate, or None. Logged once per pair."""
        if not self.cfg.dedup:
            return None
        ih = cand["infohash"]
        try:
            data = self._load_torrent(ih)
            desc = content.from_torrent(data) if data else None
            extra = [f"btmh:{cand['ih2']}"] if cand.get("ih2") else []
            if cand.get("cid"):
                extra.append(f"cid:{cand['cid']}")
            dup = content.duplicate_of(self.db, ih, desc, extra)
        except Exception as exc:
            log.debug("could not check %s for duplicates: %s", ih, exc)
            return None
        if dup and self.db.get_kv(f"duplicate:{ih}") != dup:
            self.db.set_kv(f"duplicate:{ih}", dup)
            other = (self.db.get(dup) or {}).get("name") or dup
            self.db.event(ih, "duplicate", f"same files as {other} ({dup}); not added")
            log.info("not adding %s: its files are already here in %s", cand["name"], other)
        return dup

    def sync(self, ours: list[dict], present: set[str]) -> None:
        """Bring the database in line with what qBittorrent actually holds."""
        seen = set()
        with self.db.tx():
            for t in ours:
                ih = t["hash"].lower()
                seen.add(ih)
                row = self.db.get(ih)
                status = client_status(t)
                fields = {"name": t.get("name") or (row or {}).get("name")}
                if alloc_size(t):
                    fields["size"] = alloc_size(t)
                if row is None:                       # put in our category by hand
                    fields.update(source="qbittorrent", added_at=t.get("added_on") or self.now(),
                                  keep=int(self.cfg.keep_tag in _tags(t)))
                if t.get("progress", 0) >= 1 and not (row or {}).get("completed_at"):
                    fields["completed_at"] = t.get("completion_on") or self.now()
                if row and row["hold"] and status != "stopped":
                    fields["hold"] = None                 # someone started it again
                self.db.set_status(ih, status, **fields)
            for row in self.db.all():
                if row["status"] in IN_CLIENT and row["infohash"] not in seen:
                    why = ("moved to another category" if row["infohash"] in present
                           else "removed outside the allocator")
                    self.db.set_status(row["infohash"], "removed", why,
                                       removed_at=self.now(), removed_reason=why)
                    log.info("%s was %s; it won't be added again (python app.py allow %s)",
                             row["name"], why, row["infohash"])

    def available(self, used: int, ours: list[dict]) -> int:
        """Bytes we may still commit: quota left, and real free disk minus the reserve."""
        quota_left = self.cfg.max_storage - used
        free = self.disk_free()
        if free is None:            # the mount doesn't report its size: quota only
            return max(0, quota_left)
        still_to_download = sum(max(t.get("amount_left", 0), 0) for t in ours)
        disk = free - self.cfg.min_free - still_to_download
        return max(0, min(quota_left, disk))

    # ---- candidates
    def ranked_candidates(self, present: set[str]) -> list[dict]:
        c, now = self.cfg, self.now()
        lookups, out, seen = 0, [], set()
        copies = self.peer_copies()
        wanted = self.rescue_wanted()
        listed: set[str] = set()
        by_ih: dict[str, dict] = {}
        feed_lines, self._collections = sources.read_feeds(c.feeds_file)
        self._source_coll = {sources.source_key(f.line): f.collection
                             for f in feed_lines if f.collection}
        for fl in feed_lines:
            line = fl.line
            try:
                expanded = sources.expand(line, self.http, ia_rows=c.ia_rows)
            except Exception as exc:
                log.warning("could not read source %s: %s", line, exc)
                continue
            for cand in expanded:
                if cand.url in seen:
                    continue
                seen.add(cand.url)
                meta = self.db.url_meta(cand.url)
                if meta is None:
                    failed = self.db.url_failed_at(cand.url)
                    if lookups >= c.max_lookups or (failed and now - failed < c.retry_failed):
                        continue
                    lookups += 1
                    meta = self.lookup(cand.url)
                    if meta is None:
                        continue
                ih = meta["infohash"]
                if ih in by_ih:
                    # the same torrent from a second feed line or URL: one candidate,
                    # pinned if either line pins it
                    if cand.keep and not by_ih[ih]["keep"]:
                        by_ih[ih]["keep"] = True
                        self.db.upsert(ih, keep=1)
                    continue
                listed.add(ih)
                self.db.upsert(ih, name=meta["name"], url=cand.url, source=cand.source,
                               size=meta["size"], keep=int(cand.keep))
                if ih in present or self.db.blocked(ih, c.cooldown):
                    continue
                by_ih[ih] = {**meta, "url": cand.url, "keep": cand.keep, "source": cand.source,
                             "seeders": self.seeders(ih, meta["trackers"]),
                             "copies": copies.get(ih, 0), "collection": fl.collection,
                             "rescue": ih in wanted}
                out.append(by_ih[ih])
        out += self.mirror_candidates(present, listed, copies, wanted)
        # pinned first; then works other nodes sent a rescue alert for; then fewest
        # copies on the other nodes in peers.txt (up to FEDERATION_TARGET_COPIES:
        # past that, all count as covered); then fewest swarm seeders, unknown
        # seeder counts last
        cap = max(c.target_copies, 0)
        out.sort(key=lambda m: (not m["keep"], not m.get("rescue"), min(m["copies"], cap),
                                m["seeders"] is None, m["seeders"] or 0))
        return out

    def collection_use(self, ours: list[dict]) -> tuple[dict, dict, dict]:
        """({collection: budget bytes}, {collection: bytes allocated},
        {torrent hash: collection}) from the last read of feeds.txt. A torrent
        belongs to the collection of the feeds.txt line it came from."""
        c = self.cfg
        budgets = {name: coll.budget(c.max_storage) for name, coll in self._collections.items()}
        if sum(budgets.values()) > c.max_storage:
            log.warning("the collections in feeds.txt add up to more than MAX_STORAGE_GB; "
                        "MAX_STORAGE_GB still limits the total")
        used, coll_of = {}, {}
        for t in ours:
            row = self.db.get(t["hash"]) or {}
            coll = self._source_coll.get(row.get("source") or "")
            if coll:
                coll_of[t["hash"]] = coll
                used[coll] = used.get(coll, 0) + alloc_size(t)
        return budgets, used, coll_of

    def mirror_candidates(self, present: set[str], listed: set[str],
                          copies: dict[str, int], wanted: dict[str, int] | None = None
                          ) -> list[dict]:
        """Works that `mirror` peers hold and this node's feeds don't list.
        Added by magnet, within PEER_IMPORT_MAX_GB and PEER_IMPORT_MAX_PER_CYCLE
        (see run_once); `coverage` peers never add anything."""
        c = self.cfg
        if c.peer_import_cap <= 0:
            return []
        out, seen = [], set()
        try:
            rows = self.db.mirror_items(self.now() - c.peer_stale)
        except Exception as exc:
            log.warning("could not read mirror peers' lists: %s", exc)
            return []
        for r in rows:
            ih = r["ih"]
            if ih in seen or ih in present or ih in listed or not r["size"]:
                continue
            seen.add(ih)
            if self.db.blocked(ih, c.cooldown):
                continue
            kit = r.get("kit")
            out.append({"infohash": ih, "name": kit or f"from {r['peer']}: {ih[:12]}",
                        "size": r["size"], "trackers": [],
                        "url": manifest.magnet(ih, r["ih2"], kit or ih),
                        "keep": False, "source": f"peer:{r['peer']}", "seeders": None,
                        "copies": max(copies.get(ih, 0), 1), "import": True,
                        "ih2": r.get("ih2"), "cid": r.get("cid"),
                        "rescue": ih in (wanted or {})})
        return out

    def check_peer_kits(self, ours: list[dict]) -> list[str]:
        """Check each finished seed kit that came from a peer against the
        SHA-256 the peer published: its MANIFEST.sha256, and every file the
        manifest lists. A kit that fails is stopped and held."""
        failed = []
        for t in ours:
            if t.get("progress", 0) < 1:
                continue
            row = self.db.get(t["hash"]) or {}
            if not (row.get("source") or "").startswith("peer:") or row.get("hold"):
                continue
            kit = self.db.peer_kit(t["hash"].lower())
            if kit is None or self.db.get_kv(f"kit_checked:{t['hash'].lower()}"):
                continue
            why = verify_kit(os.path.join(self.cfg.complete_dir, t.get("name") or ""),
                             kit.get("manifest_sha256"))
            if why is None:
                self.db.set_kv(f"kit_checked:{t['hash'].lower()}", {"at": self.now(), "ok": True})
                self.db.event(t["hash"].lower(), "kit-verified", f"{kit['kit']} matches its manifest")
                log.info("seed kit %s from %s: every file matches its manifest", kit["kit"],
                         row["source"][5:])
                continue
            self.db.set_kv(f"kit_checked:{t['hash'].lower()}",
                           {"at": self.now(), "ok": False, "why": why})
            try:
                self.qb.stop([t["hash"]])
            except (QbitError, requests.RequestException) as exc:
                log.warning("could not stop %s: %s", t.get("name"), exc)
            self.db.set_status(t["hash"], "stopped", f"kit check failed: {why}",
                               hold="kit check failed")
            log.warning("seed kit %s from %s failed its check (%s); stopped it", kit["kit"],
                        row["source"][5:], why)
            failed.append(kit["kit"])
        return failed

    def peer_copies(self) -> dict[str, int]:
        """How many other nodes (from peers.txt, read within PEER_STALE_DAYS)
        hold each torrent. Only changes the order of this node's own feeds:
        nothing a peer lists is added here."""
        if self.cfg.target_copies <= 0:
            return {}
        try:
            return self.db.peer_copies(self.now() - self.cfg.peer_stale)
        except Exception as exc:
            log.warning("could not count copies on other nodes: %s", exc)
            return {}

    def lookup(self, url: str) -> dict | None:
        try:
            if url.startswith("magnet:"):
                ih, trackers, name = sources.parse_magnet(url)
                if not ih:
                    raise ValueError("magnet link has no BitTorrent v1 hash")
                meta = {"infohash": ih, "name": name or ih, "size": None, "trackers": trackers}
            else:
                resp = self.http.get(url, timeout=60)
                resp.raise_for_status()
                info = TorrentInfo.from_bytes(resp.content)
                self._save_torrent(info.infohash, resp.content)
                if self.cfg.dedup:
                    self._index(info.infohash, resp.content)
                meta = {"infohash": info.infohash, "name": info.name,
                        "size": info.total_size, "trackers": info.trackers}
        except Exception as exc:
            log.warning("skipping %s for now: %s", url, exc)
            self.db.url_failed(url, str(exc))
            return None
        self.db.set_url_meta(url, meta)
        return meta

    def seeders(self, infohash: str, trackers: list[str]) -> int | None:
        row = self.db.get(infohash)
        if row and row["seeders_at"] and self.now() - row["seeders_at"] < self.cfg.scrape_ttl:
            return row["seeders"]
        n = scrape_seeders(infohash, trackers)
        self.db.set_seeders(infohash, n)
        return n

    # ---- .torrent cache, so each file is downloaded once
    def _torrent_path(self, infohash: str) -> str:
        return os.path.join(self.cfg.state_dir, "torrents", f"{infohash}.torrent")

    def _save_torrent(self, infohash: str, data: bytes) -> None:
        path = self._torrent_path(infohash)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)

    def _load_torrent(self, infohash: str) -> bytes | None:
        try:
            with open(self._torrent_path(infohash), "rb") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    # ---- changes in qBittorrent
    def add(self, cand: dict) -> None:
        tags = [self.cfg.category] + ([self.cfg.keep_tag] if cand["keep"] else [])
        if cand["url"].startswith("magnet:"):
            self.qb.add(category=self.cfg.category, tags=tags, save_path=self.cfg.complete_dir,
                        url=cand["url"])
        else:
            data = self._load_torrent(cand["infohash"])
            if data is None:
                resp = self.http.get(cand["url"], timeout=60)
                resp.raise_for_status()
                data = resp.content
            self.qb.add(category=self.cfg.category, tags=tags, save_path=self.cfg.complete_dir,
                        torrent_bytes=data, filename=f"{cand['infohash']}.torrent")
        extra = {}
        if cand.get("import"):            # not in feeds.txt, so not recorded yet
            extra = {"name": cand["name"], "url": cand["url"], "source": cand["source"],
                     "size": cand["size"], "keep": 0}
            if cand.get("cid"):           # a seed kit's CID: the same kit isn't fetched twice
                self.db.add_content(cand["infohash"], f"cid:{cand['cid']}")
            if cand.get("ih2"):
                self.db.add_content(cand["infohash"], f"btmh:{cand['ih2']}")
        self.db.set_status(cand["infohash"], "added", f"from {cand['source'] or cand['url']}",
                           added_at=self.now(), removed_at=None, removed_reason=None, **extra)
        log.info("added %s (%s, %s seeders%s)", cand["name"],
                 _fmt_size(cand["size"]) if cand["size"] else "size unknown",
                 "?" if cand["seeders"] is None else cand["seeders"],
                 f", on {cand['copies']} other node(s)" if cand.get("copies") else "")

    def _pinned(self, t: dict) -> bool:
        if self.cfg.keep_tag in _tags(t):
            return True
        row = self.db.get(t["hash"])
        return bool(row and row["keep"])

    def _well_seeded(self, t: dict) -> bool:
        """Finished, and at least PRUNE_SEEDERS other seeders. Dead or rare
        torrents (including unknown counts, -1) never qualify."""
        return t.get("progress", 0) >= 1 and t.get("num_complete", -1) >= self.cfg.prune_seeders

    def _evictable(self, t: dict) -> bool:
        """May the allocator ever delete this torrent? Never a pinned one
        (keep tag or `keep ` line), a seed kit, one you put in its category by
        hand, or one it pinned in IPFS."""
        if self._pinned(t) or t.get("name") in self._kits:
            return False
        row = self.db.get(t["hash"]) or {}
        if row.get("source") == "qbittorrent":
            return False
        return t["hash"].lower() not in self.rare.pins()

    def _confirmed_well_seeded(self, t: dict) -> bool:
        """Well seeded, and a tracker that works now says so (checked at most
        an hour ago). A dead tracker's last count is never enough."""
        if not self._well_seeded(t):
            return False
        s = self.rare.swarm(t, max_age=3600)
        return bool(s and s.get("trackers_working")
                    and (s.get("tracker_seeds") or 0) >= self.cfg.prune_seeders)

    def make_room(self, cand: dict, needed: int, ours: list[dict],
                  scope: set[str] | None = None) -> list[dict]:
        """PRUNE_WELL_SEEDED: remove well-seeded finished torrents so a dying
        one (1 to PRUNE_FOR_SEEDERS seeders) fits. All or nothing. With
        `scope`, only torrents whose hash is in it (its own collection)."""
        c = self.cfg
        cand_seeds = cand["seeders"]
        if (cand_seeds is None or not 1 <= cand_seeds <= c.prune_for
                or cand_seeds >= c.prune_seeders):
            return []
        victims = sorted((t for t in ours if (scope is None or t["hash"] in scope)
                          and self._well_seeded(t) and t["num_complete"] > cand_seeds
                          and self._evictable(t)),
                         key=lambda t: -t["num_complete"])
        chosen, freed = [], 0
        for t in victims:
            if freed >= needed:
                break
            if not self._confirmed_well_seeded(t):
                continue
            chosen.append(t)
            freed += alloc_size(t)
        if freed < needed:
            return []
        detail = f"for {cand['name']} ({cand_seeds} seeders)"
        if c.prune_mode == "dry-run":
            self.would_remove(chosen, "make room", detail)
            return []
        self.remove(chosen, reason="make room", detail=detail)
        return chosen

    def would_remove(self, torrents: list[dict], reason: str, detail: str) -> None:
        """PRUNE_WELL_SEEDED=dry-run: log what rotation would remove, at most
        once a day for each torrent."""
        for t in torrents:
            ih = t["hash"].lower()
            if t["name"] not in self._would:
                self._would.append(t["name"])
            last = self.db.get_kv(f"would_evict:{ih}")
            if last and self.now() - last < 86400:
                continue
            self.db.set_kv(f"would_evict:{ih}", self.now())
            self.db.event(ih, "would-evict", f"{reason} {detail}; {t.get('num_complete')} seeders "
                                             f"in swarm, {_fmt_size(alloc_size(t))} (dry run)")
            log.info("dry run: would remove %s (%s seeders in swarm, %s) %s", t["name"],
                     t.get("num_complete"), _fmt_size(alloc_size(t)), detail)

    def handle_over_quota(self, ours: list[dict]) -> list[str]:
        """What to do when the allocated total is above MAX_STORAGE_GB.

        stop   (default) stop the newest unfinished torrents, so they stop
               growing; nothing is deleted, finished torrents keep seeding.
               They start again by themselves once there is room.
        remove delete the newest unfinished torrents, then finished ones that
               are well seeded elsewhere. Never a finished dead or rare one.
        none   only log a warning.
        """
        c = self.cfg
        # torrents it already stopped for quota count as dealt with, except
        # with "remove", where they are the first to go
        held = {t["hash"] for t in ours if (self.db.get(t["hash"]) or {}).get("hold")}
        active = ours if c.over_quota == "remove" else [t for t in ours if t["hash"] not in held]
        excess = sum(alloc_size(t) for t in active) - c.max_storage
        if excess <= 0:
            return []
        if c.over_quota == "none":
            log.warning("%s over MAX_STORAGE_GB; OVER_QUOTA_ACTION=none, so nothing is changed",
                        _fmt_size(excess))
            return []
        # unfinished torrents first; with "remove", then finished well-seeded ones.
        # "remove" deletes files, so it spares everything _evictable() spares.
        spare = self._pinned if c.over_quota == "stop" else (lambda t: not self._evictable(t))
        tiers = [[t for t in active if not spare(t) and t.get("progress", 0) < 1]]
        if c.over_quota == "remove":
            tiers.append([t for t in active if not spare(t) and self._confirmed_well_seeded(t)])
        chosen, freed = [], 0
        for tier in tiers:
            if freed >= excess:
                break
            picked = fewest_covering(tier, excess - freed)
            chosen += picked
            freed += sum(alloc_size(t) for t in picked)
        if freed < excess:
            log.warning("still %s over MAX_STORAGE_GB: the rest is finished torrents that are "
                        "pinned, rare or dead, which are never touched. Raise the quota or remove "
                        "some yourself.", _fmt_size(excess - freed))
        if not chosen:
            return []
        if c.over_quota == "stop":
            self.qb.stop([t["hash"] for t in chosen])
            for t in chosen:
                self.db.set_status(t["hash"], "stopped", "over MAX_STORAGE_GB", hold="over quota")
                log.info("stopped %s: over MAX_STORAGE_GB (files kept; it restarts when there is room)",
                         t["name"])
        else:
            self.remove(chosen, reason="over quota", detail="over MAX_STORAGE_GB")
        return [t["name"] for t in chosen]

    def restart_held(self, ours: list[dict]) -> list[str]:
        """Start torrents this allocator stopped for quota once they fit again."""
        held = [t for t in ours if (self.db.get(t["hash"]) or {}).get("hold") == "over quota"]
        if not held:
            return []
        room = self.cfg.max_storage - sum(alloc_size(t) for t in ours if t not in held)
        started = []
        for t in sorted(held, key=lambda t: t.get("added_on", 0)):   # oldest first
            if alloc_size(t) <= room:
                room -= alloc_size(t)
                started.append(t)
        if started:
            self.qb.start([t["hash"] for t in started])
            for t in started:
                self.db.set_status(t["hash"], client_status({**t, "state": ""}), "room again",
                                   hold=None)
                log.info("restarted %s: it fits under MAX_STORAGE_GB again", t["name"])
        return [t["name"] for t in started]

    # ---- hard free-space floor
    def free_space(self) -> list[tuple[str, int]]:
        """(where, free bytes) for the library folder and the database's
        folder, leaving out any whose size can't be read."""
        out = []
        for where, measure in (("library", self.disk_free), ("database", self.state_free)):
            try:
                free = measure()
            except OSError as exc:
                log.warning("could not read free space for the %s folder: %s", where, exc)
                continue
            if free is not None:
                out.append((where, free))
        return out

    def disk_low(self) -> str | None:
        """Why the disk is under DISK_FLOOR_GB, or None when it isn't (or
        the floor is off)."""
        floor = self.cfg.disk_floor
        if floor <= 0:
            return None
        low = [f"{where} folder {_fmt_size(free)} free" for where, free in self.free_space()
               if free < floor]
        return f"{', '.join(low)}; floor {_fmt_size(floor)}" if low else None

    def hold_for_disk(self, ours: list[dict], why: str) -> list[str]:
        """Stop unfinished downloads so they stop claiming space. Finished
        torrents keep seeding; nothing is deleted."""
        chosen = [t for t in ours if t.get("progress", 0) < 1 and client_status(t) != "stopped"
                  and not (self.db.get(t["hash"]) or {}).get("hold")]
        if not chosen:
            return []
        self.qb.stop([t["hash"] for t in chosen])
        for t in chosen:
            self.db.set_status(t["hash"], "stopped", f"free disk under DISK_FLOOR_GB ({why})",
                               hold="disk floor")
            log.warning("stopped %s: free disk space is under DISK_FLOOR_GB (files kept)",
                        t["name"])
        return [t["name"] for t in chosen]

    def restart_disk_held(self, ours: list[dict]) -> list[str]:
        """Start the downloads stopped for the floor once every folder that
        can be measured has the floor plus MIN_FREE_GB free again (at least
        5 GB over the floor, so it doesn't flip back next cycle)."""
        held = [t for t in ours if (self.db.get(t["hash"]) or {}).get("hold") == "disk floor"]
        if not held:
            return []
        need = self.cfg.disk_floor + max(self.cfg.min_free, 5 * GB)
        if any(free < need for _, free in self.free_space()):
            return []
        self.qb.start([t["hash"] for t in held])
        for t in held:
            self.db.set_status(t["hash"], client_status({**t, "state": ""}), "disk space again",
                               hold=None)
            log.info("restarted %s: free disk space is back over DISK_FLOOR_GB", t["name"])
        return [t["name"] for t in held]

    def remove(self, torrents: list[dict], reason: str, detail: str = "") -> None:
        self.qb.delete([t["hash"] for t in torrents], delete_files=True)
        for t in torrents:
            self.db.set_status(t["hash"], "removed", detail or reason,
                               removed_at=self.now(), removed_reason=reason)
            self.db.event(t["hash"].lower(), "evicted",
                          f"{reason}{': ' + detail if detail and detail != reason else ''}; "
                          f"{t.get('num_complete')} seeders in swarm, {_fmt_size(alloc_size(t))}")
            log.info("removed %s (%s seeders in swarm, %s): %s", t["name"], t.get("num_complete"),
                     _fmt_size(alloc_size(t)), detail or reason)


def verify_kit(folder: str, manifest_sha256: str | None) -> str | None:
    """None if the kit folder matches: MANIFEST.sha256 hashes to what the
    peer published, and every file it lists has that SHA-256. Otherwise the
    reason."""
    path = os.path.join(folder, "MANIFEST.sha256")
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return "no MANIFEST.sha256"
    if manifest_sha256 and hashlib.sha256(data).hexdigest() != manifest_sha256:
        return "MANIFEST.sha256 differs from the one the peer published"
    lines = [ln for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
    if not lines:
        return "MANIFEST.sha256 is empty"
    for ln in lines:
        want, _, name = ln.partition("  ")
        name = name.strip().lstrip("*")
        # Paths inside the kit, with / (kits packed with `seedkit.py pack`
        # keep their subfolders); never absolute, never out of the folder.
        parts = name.split("/")
        if (len(want) != 64 or not name or "\\" in name or name.startswith("/")
                or any(p in ("", ".", "..") for p in parts)):
            return f"bad manifest line {ln[:60]!r}"
        h = hashlib.sha256()
        try:
            with open(os.path.join(folder, name), "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
        except OSError:
            return f"{name} is missing"
        if h.hexdigest() != want.lower():
            return f"{name} doesn't match"
    return None


def fewest_covering(torrents: list[dict], needed: int) -> list[dict]:
    """Few torrents whose sizes add up to at least `needed`: the smallest one
    that covers it alone if there is one, else the biggest first. Returns all
    of them when even that isn't enough."""
    alone = [t for t in torrents if alloc_size(t) >= needed]
    if alone:
        return [min(alone, key=lambda t: (alloc_size(t), -t.get("added_on", 0)))]
    chosen, freed = [], 0
    for t in sorted(torrents, key=lambda t: (-alloc_size(t), -t.get("added_on", 0))):
        if freed >= needed:
            break
        chosen.append(t)
        freed += alloc_size(t)
    return chosen


_warned_disk = False


def _disk_free(path: str):
    """Free bytes at path, or None when the filesystem reports no size at all.
    Some Docker Desktop folder mounts from Windows report 0 total and 0 free;
    treating that as a full disk would stop the node from ever adding anything."""
    global _warned_disk
    usage = shutil.disk_usage(path)
    if usage.total == 0:
        if not _warned_disk:
            log.warning("%s reports no disk size (a Docker Desktop folder mount?); "
                        "limiting by MAX_STORAGE_GB only, so keep it below your free space", path)
            _warned_disk = True
        return None
    return usage.free


def _disk_usage(path: str):
    """(free, total) bytes at path for the status page, or None when the
    mount reports no size (see _disk_free)."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return (usage.free, usage.total) if usage.total else None


def open_reader_status_dir(path: str | None = None) -> bool:
    """Let the Kiwix reader write its status file. The reader image runs as an
    unprivileged user (uid 1001 in kiwix-serve 4.0) while Docker creates the
    shared reader-status volume owned by root, so the controller, which runs as
    root and starts first, makes the folder writable for everyone (1777, like
    /tmp). Only the reader writes there; the folder holds one small text file."""
    folder = path or os.path.dirname(os.environ.get("READER_STATUS_FILE",
                                                    "/reader-status/reader.status"))
    if not os.path.isdir(folder):
        return False
    try:
        if (os.stat(folder).st_mode & 0o7777) != 0o1777:
            os.chmod(folder, 0o1777)
        return True
    except OSError as exc:
        log.warning("could not let the Kiwix reader write %s (%s): "
                    "`python app.py check` won't see the reader", folder, exc)
        return False


def make_dirs(*paths: str) -> None:
    """Create folders; when running as root, hand them to PUID/PGID so
    qBittorrent (which runs as that user) can write into them."""
    uid, gid = os.environ.get("PUID"), os.environ.get("PGID")
    for path in paths:
        os.makedirs(path, exist_ok=True)
        if uid and gid and hasattr(os, "geteuid") and os.geteuid() == 0:
            try:
                os.chown(path, int(uid), int(gid))
            except OSError as exc:      # e.g. some Windows-backed mounts
                log.debug("could not chown %s: %s", path, exc)


def _tags(t: dict) -> set[str]:
    return {x.strip() for x in t.get("tags", "").split(",") if x.strip()}


# ------------------------------------------------------------------ commands
def _fmt_size(n) -> str:
    if not n:
        return "?"
    for unit, scale in (("TB", 1024 ** 4), ("GB", GB), ("MB", 1024 ** 2)):
        if n >= scale or unit == "MB":
            return f"{n / scale:.2f} {unit}"


def on_node(items, zims: int) -> str:
    """'12 item(s) on the node, 1 of them a Kiwix ZIM in the reader'."""
    zim_part = (f"{zims} of them a Kiwix ZIM in the reader" if zims == 1
                else f"{zims} of them Kiwix ZIMs in the reader")
    if items is None:                      # a last_run saved before items were counted
        return f"{zims} Kiwix ZIM(s) in the reader"
    return f"{items} item(s) on the node, {zim_part}"


def cli(cfg: Config, args: list[str]) -> int:
    db = StateDB(cfg.db_file)
    cmd = args[0]
    if cmd == "status":
        last = db.get_kv("last_run")
        if last:
            print(f"last cycle: {time.strftime('%Y-%m-%d %H:%M', time.localtime(last['at']))}, "
                  f"{_fmt_size(last['used'])} of {_fmt_size(cfg.max_storage)} allocated, "
                  f"{on_node(last.get('items'), last['books'])}")
            if last.get("disk_low"):
                print(f"  free disk under DISK_FLOOR_GB ({last['disk_low']}): nothing added, "
                      "unfinished downloads stopped until there is room")
        # counted again now, so a finished download shows without waiting a cycle
        now = on_node(kiwix_library.count_items(cfg.complete_dir),
                      kiwix_library.count_zims(cfg.complete_dir))
        print(f"now: {now}\n  (EPUBs, PDFs and Internet Archive folders open from the search "
              "page on port 9090; only ZIMs open in the Kiwix reader on 8081)")
        for status, s in sorted(db.summary().items()):
            print(f"{status:12} {s['count']:6}  {_fmt_size(s['bytes'])}")
    elif cmd == "list":
        rare_pins = db.get_kv("rare_pins", {}) or {}
        for r in db.all(args[1] if len(args) > 1 else None):
            seeds = "?" if r["seeders"] is None else r["seeders"]
            pin = " keep" if r["keep"] else ""
            pin += " ipfs" if r["infohash"] in rare_pins else ""
            why = f"  ({r['removed_reason'] or r['hold']})" if r["removed_reason"] or r["hold"] else ""
            print(f"{r['infohash']}  {r['status']:11} {_fmt_size(r['size']):>10}  "
                  f"{seeds!s:>4} seeders{pin}  {r['name']}{why}")
    elif cmd == "events":
        n = int(args[1]) if len(args) > 1 else 30
        for e in reversed(db.events(n)):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["at"]))
            print(f"{when}  {e['event']:11} {e['name'] or e['infohash'] or ''}  {e['detail'] or ''}")
    elif cmd == "manifest":
        try:
            with open(cfg.manifest_file, encoding="utf-8") as fh:
                print(fh.read(), end="")
        except FileNotFoundError:
            print("no node manifest yet: it is written at the end of each cycle")
            return 1
    elif cmd == "node":
        st = db.get_kv("node_publish", {}) or {}
        if not cfg.federation_publish:
            print("publishing is off (FEDERATION_PUBLISH=false in .env)")
        if not st.get("name"):
            print("no IPNS address yet: it is made on the first cycle with FEDERATION_PUBLISH=true")
            return 0 if not cfg.federation_publish else 1
        print(f"this node's address:  {st['name']}")
        print(f"  read it:            ipfs name resolve /ipns/{st['name']}")
        print(f"  on this node:       http://localhost:8082/ipns/{st['name']}")
        if st.get("published_at"):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st["published_at"]))
            print(f"last published:       {when}, manifest /ipfs/{st['cid']}")
        if st.get("error"):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st["error_at"]))
            print(f"last attempt failed:  {when}: {st['error']}")
    elif cmd == "peers":
        rows = db.peers()
        if not rows:
            print(f"no peers yet: add other nodes' addresses to peers.txt ({cfg.peers_file})")
            return 0
        now = time.time()
        for p in rows:
            seen = (time.strftime("%Y-%m-%d %H:%M", time.localtime(p["last_ok_at"]))
                    if p["last_ok_at"] else "never")
            stale = " (stale)" if not p["last_ok_at"] or now - p["last_ok_at"] > cfg.peer_stale else ""
            kits = len(json.loads(p["kits"] or "[]"))
            found = f"  found through {p['via']}" if p.get("via") else ""
            print(f"{p['name']:16} {p['trust']:8} {p['address'][:16]}...  last read {seen}{stale}"
                  f"{found}")
            if p["last_ok_at"]:
                print(f"{'':16} {p['items'] or 0} item(s), {_fmt_size(p['bytes'])}, {kits} seed kit(s); "
                      f"{db.peer_overlap(p['address'])} of them also on this node")
            if p["error"]:
                fails = p.get("fails") or 0
                print(f"{'':16} last try failed: {p['error']}"
                      + (f" ({fails} times in a row, so it's tried less often)" if fails > 1 else ""))
    elif cmd == "vpn":
        return vpn_status(cfg)
    elif cmd == "evictions":
        n = int(args[1]) if len(args) > 1 else 30
        rows = db.events(n, kinds=("evicted", "would-evict"))
        if not rows:
            print("nothing removed to make room or for the quota yet"
                  + (" (PRUNE_WELL_SEEDED=dry-run)" if cfg.prune_mode == "dry-run" else ""))
        for e in reversed(rows):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["at"]))
            what = "would remove" if e["event"] == "would-evict" else "removed"
            print(f"{when}  {what:12} {e['name'] or e['infohash']}  {e['detail'] or ''}")
    elif cmd == "collections":
        lines, colls = sources.read_feeds(cfg.feeds_file)
        if not colls:
            print("no collections in feeds.txt: every source shares MAX_STORAGE_GB")
            return 0
        source_coll = {sources.source_key(f.line): f.collection for f in lines if f.collection}
        used, count = {}, {}
        for r in db.all():
            coll = source_coll.get(r["source"] or "")
            if coll and r["status"] in IN_CLIENT:
                used[coll] = used.get(coll, 0) + (r["size"] or 0)
                count[coll] = count.get(coll, 0) + 1
        for name, coll in colls.items():
            budget = coll.budget(cfg.max_storage)
            n_lines = sum(1 for f in lines if f.collection == name)
            print(f"{name:16} {_fmt_size(used.get(name, 0)) if used.get(name) else '0':>10} of "
                  f"{_fmt_size(budget):>10} ({coll.size}), {count.get(name, 0)} torrent(s), "
                  f"{n_lines} source line(s)")
        free_lines = sum(1 for f in lines if not f.collection)
        if free_lines:
            print(f"{'(none)':16} {free_lines} source line(s) above the first collection: "
                  "limited by MAX_STORAGE_GB only")
    elif cmd == "alerts":
        if not cfg.alerts:
            print("rescue alerts are off (FEDERATION_ALERTS=false in .env)")
        now = time.time()
        got = db.alerts(now - cfg.alert_keep)
        print(f"received in the last {cfg.alert_keep / 86400:g} day(s): {len(got)}")
        for a in got:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(a["received_at"]))
            here = f"here: {a['status']}" if a["status"] else "not in your feeds"
            print(f"  {when}  {a['ih']}  {_fmt_size(a['size']):>10}  {a['kind']:7} from "
                  f"{a['peer'] or a['address'][:16]}  ({a['seeders']} seeder left; {here})"
                  + (f"  {a['name']}" if a["name"] else ""))
        sent = db.db.execute("SELECT s.*, t.name FROM alerts_sent s LEFT JOIN torrents t "
                             "ON t.infohash = s.ih ORDER BY s.at DESC LIMIT 50").fetchall()
        print(f"sent by this node (last {len(sent)}):")
        for r in sent:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["at"]))
            print(f"  {when}  {r['ih']}  {r['seeders']} seeder  {r['name'] or ''}")
    elif cmd == "hash":
        return libhash.main(["run"])
    elif cmd == "hashes":
        return libhash.main(["summary"])
    elif cmd == "allow" and len(args) == 2:
        if not db.forget_removal(args[1]):
            print("no removed torrent with that hash")
            return 1
        print("ok: it can be added again on the next cycle")
    else:
        print(__doc__)
        return 2
    return 0


def vpn_status(cfg: Config) -> int:
    if not cfg.vpn_guard:
        print("VPN guard is off (VPN_GUARD=false, e.g. docker-compose.novpn.yml)")
    guard = VpnGuard(Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass), cfg.guard)
    rep = guard.report()
    bad = 0
    if rep.tunnel_problem:
        print(f"tunnel:     DOWN - {rep.tunnel_problem}")
        bad = 1
    else:
        print(f"tunnel:     up ({cfg.vpn_interface}, Gluetun healthy)")
    if rep.qbit_error:
        print(f"qBittorrent: not reachable ({rep.qbit_error})")
        return 1
    iface_ok = rep.qbit_interface == cfg.vpn_interface
    print(f"qBittorrent: bound to {rep.qbit_interface or 'any interface'}"
          f"{'' if iface_ok else f' (should be {cfg.vpn_interface})'}, listening on port {rep.qbit_port}")
    if cfg.port_forwarding:
        if rep.forwarded_port is None:
            print(f"forwarded:  no port from Gluetun yet ({cfg.forwarded_port_file})")
        else:
            same = rep.forwarded_port == rep.qbit_port
            print(f"forwarded:  {rep.forwarded_port}{'' if same else ' (qBittorrent differs)'}")
    else:
        print("forwarded:  port forwarding is off (VPN_PORT_FORWARDING)")
    print(f"held:       {len(rep.held)} torrent(s) stopped by the VPN guard")
    for name in rep.held[:20]:
        print(f"            {name}")
    return bad or (0 if iface_ok else 1)


# ------------------------------------------------------------------ main loop
def main(argv: list[str]) -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = Config()
    except ValueError as exc:        # a setting in .env that can't be read
        log.error("%s", exc)
        return 1
    if argv and argv[0] in ("check", "doctor", "--check"):
        return doctor.main(cfg, argv[1:])
    if argv and argv[0] not in ("once", "run"):
        return cli(cfg, argv)
    errors, warnings = credential_problems(cfg.qbit_user, cfg.qbit_pass)
    for msg in warnings:
        log.warning("%s", msg)
    if errors:
        for msg in errors:
            log.error("%s", msg)
        return 1
    stop = {"now": False}
    halt = threading.Event()

    def on_term(*_):
        stop.update(now=True)
        halt.set()
    signal.signal(signal.SIGTERM, on_term)

    make_dirs(cfg.complete_dir, cfg.incomplete_dir)
    open_reader_status_dir()                                    # before the reader starts
    kiwix_library.refresh(cfg.library_file, cfg.complete_dir)   # reader needs the file at start
    qb = Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass)
    alloc = Allocator(cfg, qb)
    once = bool(argv and argv[0] == "once")
    if not once:
        if cfg.alerts and not cfg.federation_publish:
            log.info("rescue alerts: receiving only; sending needs FEDERATION_PUBLISH=true "
                     "(alerts are signed with the node's key)")
        alloc.start_listener()
    guard = start_guard(cfg, halt) if cfg.vpn_guard and not once else None
    hasher = LibraryHashRunner(cfg.library_hash_interval, halt) if cfg.library_hash and not once else None
    if hasher is not None:
        hasher.start()
    if not cfg.vpn_guard:
        log.warning("VPN guard is off (VPN_GUARD=false): torrents keep running if the VPN drops")
    logged_in = False
    while not stop["now"]:
        wait = cfg.interval
        if guard is not None and guard.held:
            # nothing is added or restarted while the VPN guard holds the torrents
            log.info("cycle skipped: torrents are stopped because %s", guard.reason)
            halt.wait(60)
            continue
        try:
            if not logged_in:
                qb.login()
                logged_in = True
                log.info("connected to qBittorrent %s at %s", qb.version(), cfg.qbit_url)
            alloc.run_once()
            if hasher is not None:
                hasher.kick()                 # hash what finished since the last pass
            if once:
                return 0
        except QbitError as exc:
            # wrong password: wait a full interval, because qBittorrent bans an
            # address after several failed logins
            log.error("qBittorrent: %s", exc)
            logged_in = False
        except requests.RequestException as exc:
            log.warning("qBittorrent not reachable yet (%s); retrying in 60 s", exc)
            logged_in, wait = False, 60
        except Exception:
            log.exception("cycle failed")
        if once:
            return 1
        deadline = time.time() + wait
        early, ticks = False, 0
        while not stop["now"] and time.time() < deadline:
            time.sleep(1)
            ticks += 1
            # rescue alerts arrive in real time; one about a work this node could
            # add starts the next cycle early, at most every ALERT_MIN_CYCLE_SECONDS
            if alloc.listener is not None and ticks % 5 == 0:
                early = alloc.poll_alerts() > 0 or early
            if early and time.time() - alloc.last_cycle_at >= cfg.alert_min_cycle:
                log.info("rescue alert: starting the next cycle early")
                break
    halt.set()
    if hasher is not None:
        hasher.stop()
    if alloc.listener is not None:
        alloc.listener.stop()
    alloc.db.close()
    return 0


class LibraryHashRunner:
    """Runs `python libhash.py run` in its own process: after each cycle
    (kick) and at least every `interval` seconds, one pass at a time. Its own
    process, so hashing never holds up a cycle and pyarrow's memory goes back
    when the pass ends; on shutdown the pass is stopped and keeps what it
    finished."""

    def __init__(self, interval: float, halt: threading.Event, command=None) -> None:
        self.interval, self.halt = interval, halt
        self.command = command or [sys.executable,
                                   os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                "libhash.py"), "run"]
        self._kick = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.passes = 0

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True, name="library-hash").start()

    def kick(self) -> None:
        self._kick.set()

    def run(self) -> None:
        while not self.halt.is_set():
            self.run_pass()
            self._kick.wait(self.interval)
            self._kick.clear()

    def run_pass(self) -> int | None:
        with self._lock:
            if self.halt.is_set():
                return None
            try:
                self._proc = subprocess.Popen(self.command)
            except OSError as exc:
                log.warning("library hashing could not start: %s", exc)
                return None
        code = self._proc.wait()
        self.passes += 1
        if code not in (0, 3, -signal.SIGTERM):       # 3: another pass was running
            log.warning("library hashing pass ended with code %s", code)
        return code

    def stop(self, timeout: float = 8) -> None:
        self.halt.set()
        self._kick.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                proc.kill()


def start_guard(cfg: Config, halt: threading.Event) -> VpnGuard:
    """Run the VPN guard in its own thread, with its own qBittorrent session
    and its own connection to the state file (SQLite connections stay in the
    thread that made them)."""
    state: dict = {}

    def on_event(event: str, detail: str) -> None:
        try:
            if "db" not in state:
                state["db"] = StateDB(cfg.db_file)
            state["db"].event(None, event, detail)
        except Exception:                  # the log line already says it
            log.debug("could not record %s", event, exc_info=True)

    guard = VpnGuard(Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass), cfg.guard,
                     on_event=on_event)
    threading.Thread(target=guard.run, args=(halt, cfg.vpn_guard_interval),
                     daemon=True, name="vpn-guard").start()
    return guard


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
