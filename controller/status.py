"""The node's status snapshot, for the control panel.

At the end of every cycle the controller writes `node-status.json` in its
state folder (the controller-data volume). The search service mounts that
volume read-only and shows it at http://localhost:9090/status, and its alerts
(torznab/alerts.py) read it to notice rescues and a filling disk. Nothing
here is published or sent anywhere: the file stays on this machine.

What it holds:

    storage   the quota, what is allocated, free disk, MIN_FREE_GB and
              DISK_FLOOR_GB, totals by status and by the kind of source
              (Kiwix, Internet Archive, seed kits, ...)
    rarest    the finished torrents that had the fewest seeders in their
              swarm when this node picked them up: the ones it rescued
    rescues   finished torrents that had at most RESCUE_SEEDERS seeders when
              picked up, newest first, for the rescue alert
    swarm     BitTorrent peers connected right now, across this node's torrents
    peers     the other Pharos Ember nodes in peers.txt and when each was read
    last_run  the last cycle's summary; `disk_low` says why downloads are
              stopped at the disk floor, when they are

"Seeders when picked up" is the tracker count from the scrape before the
torrent was added (statedb `seeders`); the allocator doesn't scrape torrents
it already holds, so that number stays as it was when it chose them.
"""
from __future__ import annotations

import json
import os

import manifest

SCHEMA = "pharos-ember/node-status/1"
FILE_NAME = "node-status.json"
RAREST_SHOWN = 15
RESCUE_SEEDERS = 3        # kept in `rescues`; the alert picks its own limit (default 1)
RESCUES_KEPT = 200
LIST_KEPT = 10            # names kept from the last cycle's added/pruned/... lists


def _size(t: dict) -> int:
    for key in ("total_size", "size"):
        v = t.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return 0


def _int(v):
    return int(v) if isinstance(v, (int, float)) and v >= 0 else None


def kind_of(source: str | None, name: str | None, is_kit: bool) -> str:
    """manifest.kind_of, plus `peer` for works imported from a mirror peer
    and `manual` for torrents put in the category by hand."""
    s = source or ""
    if s.startswith("peer:"):
        return "peer"
    if s == "qbittorrent":
        return "manual"
    return manifest.kind_of(source, name, is_kit)


def build(db, torrents: list[dict], *, now: float, quota: int, min_free: int,
          interval: int, disk: tuple[int, int] | None, keep_tag: str,
          peer_stale: float, federation_publish: bool, kits: dict | None = None,
          disk_floor: int = 0) -> dict:
    """The snapshot. torrents: qBittorrent's list for the archive category;
    disk: (free, total) bytes, or None when the mount reports no size."""
    kits = kits or {}
    rows = {r["infohash"]: r for r in db.all()}
    by_kind: dict[str, dict] = {}
    finished, rescues = [], []
    swarm = {"seeds": 0, "leechers": 0, "up": 0, "down": 0, "with_peers": 0,
             "torrents": len(torrents)}
    allocated = 0
    for t in torrents:
        ih = (t.get("hash") or "").lower()
        row = rows.get(ih) or {}
        name = t.get("name") or row.get("name") or ih
        size = _size(t)
        allocated += size
        kind = kind_of(row.get("source"), name, name in kits)
        k = by_kind.setdefault(kind, {"count": 0, "bytes": 0})
        k["count"] += 1
        k["bytes"] += size
        seeds, leechers = _int(t.get("num_seeds")) or 0, _int(t.get("num_leechs")) or 0
        swarm["seeds"] += seeds
        swarm["leechers"] += leechers
        swarm["up"] += _int(t.get("upspeed")) or 0
        swarm["down"] += _int(t.get("dlspeed")) or 0
        swarm["with_peers"] += 1 if seeds + leechers else 0
        if t.get("progress", 0) < 1:
            continue
        tags = {x.strip() for x in (t.get("tags") or "").split(",") if x.strip()}
        entry = {"ih": ih, "name": name, "size": size, "kind": kind,
                 "seeders_at_pickup": row.get("seeders"),
                 "seeders_now": _int(t.get("num_complete")),
                 "connected": seeds + leechers,
                 "completed_at": row.get("completed_at") or _int(t.get("completion_on")),
                 "keep": bool(keep_tag in tags or row.get("keep"))}
        finished.append(entry)
        if entry["seeders_at_pickup"] is not None and entry["seeders_at_pickup"] <= RESCUE_SEEDERS:
            rescues.append(entry)

    finished.sort(key=lambda e: (e["seeders_at_pickup"] is None, e["seeders_at_pickup"] or 0,
                                 e["seeders_now"] if e["seeders_now"] is not None else 1 << 30,
                                 e["name"].lower()))
    rescues.sort(key=lambda e: -(e["completed_at"] or 0))

    peers = []
    for p in db.peers():
        peers.append({"name": p["name"], "trust": p["trust"], "last_ok_at": p["last_ok_at"],
                      "items": p["items"], "bytes": p["bytes"], "error": p["error"],
                      "stale": not p["last_ok_at"] or now - p["last_ok_at"] > peer_stale,
                      "also_here": db.peer_overlap(p["address"])})

    last = dict(db.get_kv("last_run") or {})
    for key, value in list(last.items()):
        if isinstance(value, list):
            last[key] = {"count": len(value), "names": value[:LIST_KEPT]}
    pub = db.get_kv("node_publish", {}) or {}

    return {
        "schema": SCHEMA,
        "updated": now,
        "interval": interval,
        "storage": {
            "quota": quota, "allocated": allocated, "min_free": min_free,
            "disk_floor": disk_floor,
            "disk_free": disk[0] if disk else None, "disk_total": disk[1] if disk else None,
            "imported": db.imported_bytes(),
            "by_status": db.summary(),
            "by_kind": by_kind,
        },
        "finished": len(finished),
        "rarest": finished[:RAREST_SHOWN],
        "rescues": rescues[:RESCUES_KEPT],
        "swarm": swarm,
        "peers": peers,
        "federation": {"publish": federation_publish, "address": pub.get("name"),
                       "published_at": pub.get("published_at")},
        "last_run": last,
    }


def write(path: str, snapshot: dict) -> None:
    """Replace the file in one step, so a reader never sees half of it."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(snapshot, fh, separators=(",", ":"))
    os.chmod(tmp, 0o644)               # the search service reads it as another user
    os.replace(tmp, path)

