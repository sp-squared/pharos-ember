"""Rare torrents get a second home in IPFS.

Old Internet Archive and open-data torrents often have dead trackers, and a
swarm with one or two seeders can vanish. With IPFS_PIN_RARE=true the
controller pins finished torrents that look rare in Kubo, by reference (the
filestore: Kubo keeps an index of the library files, not a second copy), and
lists their CID in the node manifest, so any IPFS node or gateway can fetch
them even if the BitTorrent swarm is gone.

What "rare" means, from qBittorrent's own API (torrents/trackers):

  * no tracker is working (all failed or none listed), or
  * the best seeder count qBittorrent has is IPFS_RARE_SEEDERS or fewer.
    That count is the larger of what working trackers report for the swarm
    (which may include this node) and the seeders qBittorrent is connected to
    through DHT or PeX right now.

qBittorrent's API has no swarm-wide DHT count: its DHT and PeX rows count
only peers it is connected to, and a finished torrent rarely stays connected
to other seeders. So the DHT numbers can show that a swarm is alive, but
zero there doesn't prove it is dead; trackers decide when they work.

Each torrent's swarm is checked at most once every SWARM_CHECK_HOURS, and at
most IPFS_PIN_PER_CYCLE torrents are pinned per cycle, each no bigger than
IPFS_PIN_ITEM_MAX_GB and IPFS_PIN_TOTAL_GB in all, because Kubo has to read
every byte once to index it. Seed kits are skipped: seedkit.py pins those.
A torrent pinned here is never removed to make room, and if it leaves
qBittorrent anyway its pin is removed, because the files Kubo points at are
gone.
"""
from __future__ import annotations

import logging
import os

import requests

from kubo import KuboError
from qbit import QbitError

log = logging.getLogger("alexandria.rarepin")

STICKY = {"** [DHT] **": "dht", "** [PeX] **": "pex", "** [LSD] **": "lsd"}
WORKING = 2          # qBittorrent tracker status: 0 disabled, 1 not contacted, 2 working,
NOT_CONTACTED = 1    # 3 updating, 4 not working
GB = 1024 ** 3


def swarm_from_trackers(t: dict, trackers: list[dict]) -> dict:
    """Seeder counts for one torrent from torrents/info (`t`) and
    torrents/trackers. `trackers_working` is None while no tracker has been
    contacted yet."""
    out = {"trackers": 0, "trackers_working": 0, "tracker_seeds": None,
           "dht_seeds": 0, "dht_leeches": 0, "pex_seeds": 0, "pex_leeches": 0}
    pending = 0
    for tr in trackers:
        url = tr.get("url", "")
        kind = STICKY.get(url)
        if kind in ("dht", "pex"):
            out[f"{kind}_seeds"] = max(int(tr.get("num_seeds") or 0), 0)
            out[f"{kind}_leeches"] = max(int(tr.get("num_leeches") or 0), 0)
            continue
        if kind or not url:
            continue
        out["trackers"] += 1
        status = tr.get("status")
        if status == WORKING:
            out["trackers_working"] += 1
            seeds = tr.get("num_seeds")
            if isinstance(seeds, int) and seeds >= 0:
                out["tracker_seeds"] = max(out["tracker_seeds"] or 0, seeds)
        elif status in (NOT_CONTACTED, 3):
            pending += 1
    if out["trackers_working"]:
        swarm = t.get("num_complete")
        if isinstance(swarm, int) and swarm >= 0:
            out["tracker_seeds"] = max(out["tracker_seeds"] or 0, swarm)
    elif pending:
        out["trackers_working"] = None          # still finding out
    return out


def best_seeders(s: dict) -> int:
    """The best seeder count we have for a swarm (see the module notes)."""
    tracker = s["tracker_seeds"] if s.get("trackers_working") else None
    return max(tracker or 0, s.get("dht_seeds", 0), s.get("pex_seeds", 0))


def is_rare(s: dict, rare_seeders: int) -> bool:
    """Dead or missing trackers and few DHT/PeX seeders, or few seeders by
    every count. While trackers haven't been contacted yet, not rare (yet)."""
    if s.get("trackers_working") is None:
        return False
    return best_seeders(s) <= rare_seeders


class RarePinner:
    def __init__(self, cfg, qb, kubo, db, now):
        self.cfg, self.qb, self.kubo, self.db, self.now = cfg, qb, kubo, db, now

    # ---- swarm counts, cached in the state database
    def swarm(self, t: dict, max_age: float | None = None) -> dict | None:
        """Swarm counts for a torrent, from the cache if younger than max_age
        (default SWARM_CHECK_HOURS), else asked from qBittorrent now."""
        ih = t["hash"].lower()
        age = self.cfg.swarm_check if max_age is None else max_age
        cached = self.db.get_kv(f"swarm:{ih}")
        if cached and self.now() - cached.get("at", 0) < age:
            return cached
        try:
            s = swarm_from_trackers(t, self.qb.trackers(t["hash"]))
        except (QbitError, requests.RequestException, ValueError) as exc:
            log.warning("could not read the trackers of %s: %s", t.get("name"), exc)
            return None
        s["at"] = self.now()
        self.db.set_kv(f"swarm:{ih}", s)
        return s

    # ---- pins
    def pins(self) -> dict[str, dict]:
        """{infohash: {"cid", "size", "at", "name"}} for torrents pinned here."""
        return self.db.get_kv("rare_pins", {}) or {}

    def _save(self, pins: dict) -> None:
        self.db.set_kv("rare_pins", pins)

    def kubo_path(self, local: str) -> str | None:
        """Where Kubo sees a file under DOWNLOADS_DIR, or None if it is outside."""
        base = os.path.realpath(self.cfg.downloads)
        real = os.path.realpath(local)
        if real != base and not real.startswith(base + os.sep):
            return None
        rel = os.path.relpath(real, base).replace(os.sep, "/")
        return self.cfg.ipfs_library.rstrip("/") + "/" + rel

    def local_path(self, t: dict) -> str | None:
        name = t.get("name") or ""
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            return None
        path = os.path.join(self.cfg.complete_dir, name)
        return path if os.path.exists(path) else None

    def run(self, ours: list[dict], kits: set[str]) -> list[str]:
        """Check swarms and pin up to IPFS_PIN_PER_CYCLE rare torrents.
        Returns the names pinned."""
        c = self.cfg
        pins = self.pins()
        self.forget_gone(ours, pins)
        if not c.ipfs_pin_rare:
            return []
        total = sum(p.get("size", 0) for p in pins.values())
        checks, pinned = 0, []
        for t in sorted(ours, key=lambda t: t.get("completion_on") or 0):
            ih = t["hash"].lower()
            if (ih in pins or t.get("progress", 0) < 1 or t.get("name") in kits
                    or t.get("state") in ("error", "missingFiles", "checkingUP", "moving")):
                continue
            size = t.get("total_size") or t.get("size") or 0
            if size <= 0 or size > c.ipfs_pin_item_max or total + size > c.ipfs_pin_total_max:
                continue
            if self.db.get_kv(f"pin_failed:{ih}", {}).get("at", 0) > self.now() - 7 * 86400:
                continue                          # tried within the week
            cached = self.db.get_kv(f"swarm:{ih}")
            if not cached or self.now() - cached.get("at", 0) >= c.swarm_check:
                if checks >= c.swarm_checks_per_cycle:
                    continue
                checks += 1
            s = self.swarm(t)
            if s is None or not is_rare(s, c.ipfs_rare_seeders):
                continue
            if len(pinned) >= c.ipfs_pin_per_cycle:
                break
            if self.pin(t, s, size, pins):
                pinned.append(t.get("name"))
                total += size
        return pinned

    def pin(self, t: dict, s: dict, size: int, pins: dict) -> bool:
        ih = t["hash"].lower()
        local = self.local_path(t)
        kpath = self.kubo_path(local) if local else None
        if not kpath:
            self.db.set_kv(f"pin_failed:{ih}", {"at": self.now(), "why": "files not found"})
            return False
        why = ("no working tracker" if s["trackers_working"] == 0
               else f"{best_seeders(s)} seeder(s) known")
        log.info("pinning %s in IPFS (%s): Kubo reads %s once to index it",
                 t.get("name"), why, _gb(size))
        # at least 10 minutes, and time to read the files at 10 MB/s
        timeout = max(600.0, size / (10 * 1024 * 1024))
        try:
            cid = self.kubo.add_by_reference(local, kpath, f"pharos-rare-{ih}", timeout=timeout)
        except (KuboError, OSError) as exc:
            log.warning("could not pin %s in IPFS: %s", t.get("name"), exc)
            self.db.set_kv(f"pin_failed:{ih}", {"at": self.now(), "why": str(exc)[:300]})
            self.db.event(ih, "ipfs-pin-failed", str(exc)[:300])
            return False
        pins[ih] = {"cid": cid, "size": size, "at": self.now(), "name": t.get("name")}
        self._save(pins)
        self.db.event(ih, "ipfs-pinned", f"/ipfs/{cid} ({why})")
        log.info("pinned %s in IPFS: /ipfs/%s", t.get("name"), cid)
        return True

    def forget_gone(self, ours: list[dict], pins: dict) -> None:
        """Unpin torrents that left qBittorrent: Kubo's index points at files
        that are gone."""
        held = {t["hash"].lower() for t in ours}
        gone = [ih for ih in pins if ih not in held]
        for ih in gone:
            try:
                self.kubo.unpin(pins[ih]["cid"])
            except KuboError as exc:
                log.warning("could not unpin %s: %s (will try again)", pins[ih].get("name"), exc)
                continue
            self.db.event(ih, "ipfs-unpinned", f"/ipfs/{pins[ih]['cid']}: torrent left qBittorrent")
            log.info("unpinned %s from IPFS: it left qBittorrent", pins[ih].get("name"))
            del pins[ih]
        if gone:
            self._save(pins)


def _gb(n: int) -> str:
    return f"{n / GB:.2f} GB" if n >= GB / 10 else f"{n / 1024 ** 2:.0f} MB"
