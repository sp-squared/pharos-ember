"""The allocator's memory: one SQLite file in the state folder.

Every torrent the allocator has ever seen gets one row in `torrents`, keyed by
its info-hash, with its size, the feeds.txt line it came from (`source`) and
its status. `urls` remembers what each feed URL resolved to, so a .torrent is
fetched once, and `events` is a plain log of what the allocator did and why.

Statuses
    candidate    listed by a feed, not added (yet)
    added        handed to qBittorrent, waiting for metadata
    downloading  in qBittorrent, not finished
    seeding      finished and shared (stalled or not: dead swarms count too)
    stopped      stopped in qBittorrent (by you, or by OVER_QUOTA_ACTION=stop)
    error        qBittorrent reports an error or missing files
    removed      gone from qBittorrent; removed_reason says why

Only the allocator's own process writes this file.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS torrents (
    infohash        TEXT PRIMARY KEY,
    name            TEXT,
    url             TEXT,
    source          TEXT,
    size            INTEGER,          -- bytes (qBittorrent total_size); NULL until known
    status          TEXT NOT NULL,
    keep            INTEGER NOT NULL DEFAULT 0,
    seeders         INTEGER,          -- swarm seeders from the last tracker scrape
    seeders_at      REAL,
    first_seen      REAL,
    added_at        REAL,
    completed_at    REAL,
    removed_at      REAL,
    removed_reason  TEXT,
    hold            TEXT,             -- set while the allocator itself keeps it stopped
    updated_at      REAL
);
CREATE INDEX IF NOT EXISTS torrents_status ON torrents(status);
CREATE TABLE IF NOT EXISTS urls (
    url         TEXT PRIMARY KEY,
    infohash    TEXT,
    name        TEXT,
    size        INTEGER,
    trackers    TEXT,                 -- JSON list
    fetched_at  REAL,
    failed_at   REAL,
    error       TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY,
    at        REAL NOT NULL,
    infohash  TEXT,
    event     TEXT NOT NULL,
    detail    TEXT
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
-- other Pharos Ember nodes from peers.txt, and the last good manifest of each
CREATE TABLE IF NOT EXISTS peers (
    address      TEXT PRIMARY KEY,    -- IPNS name (k51...)
    name         TEXT,
    trust        TEXT,
    cid          TEXT,                -- the manifest last read
    updated      REAL,                -- the manifest's own `updated` time
    items        INTEGER,
    bytes        INTEGER,
    kits         TEXT,                -- JSON list
    last_ok_at   REAL,
    last_try_at  REAL,
    error        TEXT,
    fails        INTEGER DEFAULT 0    -- failed reads in a row (for the back-off)
);
CREATE TABLE IF NOT EXISTS peer_items (
    address  TEXT NOT NULL,
    key      TEXT NOT NULL,           -- ih, or ih2 for v2-only torrents
    ih       TEXT,
    ih2      TEXT,
    size     INTEGER,
    kind     TEXT,
    keep     INTEGER,
    cid      TEXT,
    PRIMARY KEY (address, key)
);
CREATE INDEX IF NOT EXISTS peer_items_ih ON peer_items(ih);
"""

# statuses of torrents that are (or should be) inside qBittorrent
IN_CLIENT = ("added", "downloading", "seeding", "stopped", "error")
# the allocator removed it; may come back after REMOVED_COOLDOWN_DAYS
REMOVED_BY_ALLOCATOR = ("over quota", "make room")


class StateDB:
    def __init__(self, path: str, now=time.time):
        self.path, self.now = path, now
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # isolation_level=None: autocommit; batches use `with self.tx():`
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        # The default rollback journal, not WAL: WAL needs shared memory, which
        # Docker Desktop's Windows/macOS bind mounts don't provide reliably.
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """Columns added after a database was first made (CREATE TABLE IF NOT
        EXISTS leaves an existing table as it was)."""
        for table, col, decl in (("peers", "fails", "INTEGER DEFAULT 0"),):
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    def close(self) -> None:
        self.db.close()

    def tx(self):
        return _Tx(self.db)

    # ------------------------------------------------------------ urls
    def url_meta(self, url: str) -> dict | None:
        row = self.db.execute("SELECT * FROM urls WHERE url=? AND infohash IS NOT NULL", (url,)).fetchone()
        if row is None:
            return None
        return {"infohash": row["infohash"], "name": row["name"], "size": row["size"],
                "trackers": json.loads(row["trackers"] or "[]")}

    def set_url_meta(self, url: str, meta: dict) -> None:
        self.db.execute(
            "INSERT INTO urls(url, infohash, name, size, trackers, fetched_at, failed_at, error) "
            "VALUES(?,?,?,?,?,?,NULL,NULL) ON CONFLICT(url) DO UPDATE SET infohash=excluded.infohash, "
            "name=excluded.name, size=excluded.size, trackers=excluded.trackers, "
            "fetched_at=excluded.fetched_at, failed_at=NULL, error=NULL",
            (url, meta["infohash"], meta["name"], meta["size"], json.dumps(meta["trackers"]), self.now()))

    def url_failed(self, url: str, error: str) -> None:
        self.db.execute(
            "INSERT INTO urls(url, failed_at, error) VALUES(?,?,?) "
            "ON CONFLICT(url) DO UPDATE SET failed_at=excluded.failed_at, error=excluded.error",
            (url, self.now(), error[:500]))

    def url_failed_at(self, url: str) -> float | None:
        row = self.db.execute("SELECT failed_at FROM urls WHERE url=?", (url,)).fetchone()
        return row["failed_at"] if row else None

    # ------------------------------------------------------------ torrents
    def get(self, infohash: str) -> dict | None:
        row = self.db.execute("SELECT * FROM torrents WHERE infohash=?", (infohash.lower(),)).fetchone()
        return dict(row) if row else None

    def all(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self.db.execute("SELECT * FROM torrents WHERE status=? ORDER BY name", (status,))
        else:
            rows = self.db.execute("SELECT * FROM torrents ORDER BY status, name")
        return [dict(r) for r in rows]

    def upsert(self, infohash: str, **fields) -> None:
        """Insert a row or update the given fields. Never lowers a known size to NULL."""
        ih, now = infohash.lower(), self.now()
        existing = self.get(ih)
        fields = {k: v for k, v in fields.items() if not (k == "size" and v is None and existing)}
        fields["updated_at"] = now
        if existing is None:
            fields.setdefault("status", "candidate")
            fields.setdefault("first_seen", now)
            cols = ["infohash"] + list(fields)
            self.db.execute(f"INSERT INTO torrents({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                            [ih] + list(fields.values()))
            if fields["status"] == "candidate":
                self.event(ih, "candidate", "first seen in a feed")
        else:
            sets = ",".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE torrents SET {sets} WHERE infohash=?", list(fields.values()) + [ih])

    def set_status(self, infohash: str, status: str, detail: str = "", **fields) -> None:
        old = self.get(infohash)
        self.upsert(infohash, status=status, **fields)
        if old is None or old["status"] != status:
            self.event(infohash, status, detail or (f"was {old['status']}" if old else ""))

    def set_seeders(self, infohash: str, n: int | None) -> None:
        self.upsert(infohash, seeders=n, seeders_at=self.now())

    def blocked(self, infohash: str, cooldown: float) -> str | None:
        """Why this torrent must not be added again now, or None."""
        row = self.get(infohash)
        if row is None or row["status"] != "removed":
            return None
        if row["removed_reason"] in REMOVED_BY_ALLOCATOR:
            if self.now() - (row["removed_at"] or 0) < cooldown:
                return f"removed {row['removed_reason']}, cooling down"
            return None
        return row["removed_reason"] or "removed"

    def forget_removal(self, infohash: str) -> bool:
        row = self.get(infohash)
        if row is None or row["status"] != "removed":
            return False
        self.upsert(infohash, status="candidate", removed_at=None, removed_reason=None)
        self.event(infohash, "allowed", "removal cleared by hand")
        return True

    # ------------------------------------------------------------ peers
    def upsert_peer(self, address: str, **fields) -> None:
        if self.get_peer(address) is None:
            cols = ["address"] + list(fields)
            self.db.execute(f"INSERT INTO peers({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                            [address] + list(fields.values()))
        elif fields:
            sets = ",".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE peers SET {sets} WHERE address=?", list(fields.values()) + [address])

    def get_peer(self, address: str) -> dict | None:
        row = self.db.execute("SELECT * FROM peers WHERE address=?", (address,)).fetchone()
        return dict(row) if row else None

    def peers(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM peers ORDER BY name")]

    def replace_peer_items(self, address: str, items: list[dict]) -> None:
        with self.tx():
            self.db.execute("DELETE FROM peer_items WHERE address=?", (address,))
            self.db.executemany(
                "INSERT OR REPLACE INTO peer_items(address, key, ih, ih2, size, kind, keep, cid) "
                "VALUES(?,?,?,?,?,?,?,?)",
                [(address, i["ih"] or i["ih2"], i["ih"], i["ih2"], i["size"], i["kind"],
                  int(i["keep"]), i["cid"]) for i in items])

    def peer_item_count(self, exclude: str | None = None) -> int:
        """Entries held for all peers' lists, leaving out one peer's."""
        return self.db.execute("SELECT COUNT(*) FROM peer_items WHERE address IS NOT ?",
                               (exclude,)).fetchone()[0]

    def forget_peers_except(self, addresses: set[str]) -> None:
        """Drop peers (and what they listed) that are no longer in peers.txt."""
        gone = [r["address"] for r in self.db.execute("SELECT address FROM peers")
                if r["address"] not in addresses]
        for a in gone:
            with self.tx():
                self.db.execute("DELETE FROM peer_items WHERE address=?", (a,))
                self.db.execute("DELETE FROM peers WHERE address=?", (a,))

    def peer_copies(self, since: float) -> dict[str, int]:
        """{v1 infohash: how many peers list it}, counting only peers whose
        list was read at or after `since` (stale peers don't count)."""
        rows = self.db.execute(
            "SELECT i.ih, COUNT(DISTINCT i.address) n FROM peer_items i JOIN peers p USING(address) "
            "WHERE i.ih IS NOT NULL AND p.last_ok_at >= ? GROUP BY i.ih", (since,))
        return {r["ih"]: r["n"] for r in rows}

    def mirror_items(self, since: float) -> list[dict]:
        """Items listed by `mirror` peers read at or after `since`, with the
        peer's name and, for seed kits, the kit's name. Fewest peers first."""
        rows = self.db.execute(
            "SELECT i.ih, i.ih2, i.size, i.kind, p.name peer, p.kits, "
            "(SELECT COUNT(DISTINCT address) FROM peer_items j WHERE j.ih = i.ih) n "
            "FROM peer_items i JOIN peers p USING(address) "
            "WHERE p.trust='mirror' AND p.last_ok_at >= ? AND i.ih IS NOT NULL "
            "ORDER BY n, i.ih", (since,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["kit"] = None
            if d.pop("kind") == "kit":
                for k in json.loads(d["kits"] or "[]"):
                    if k.get("magnet") and f"btih:{d['ih']}" in k["magnet"]:
                        d["kit"] = k["kit"]
            d.pop("kits")
            out.append(d)
        return out

    def peer_kit(self, ih: str) -> dict | None:
        """The seed kit entry a peer published for this infohash, if any."""
        for r in self.db.execute("SELECT kits FROM peers WHERE kits IS NOT NULL"):
            for k in json.loads(r["kits"] or "[]"):
                if k.get("magnet") and f"btih:{ih}" in k["magnet"]:
                    return k
        return None

    def imported_bytes(self) -> int:
        """Bytes held by torrents added from `mirror` peers."""
        q = ("SELECT COALESCE(SUM(size), 0) FROM torrents WHERE source LIKE 'peer:%' "
             f"AND status IN ({','.join('?' * len(IN_CLIENT))})")
        return self.db.execute(q, IN_CLIENT).fetchone()[0]

    def peer_overlap(self, address: str) -> int:
        """How many of a peer's items this node holds too (in the client)."""
        q = ("SELECT COUNT(*) FROM peer_items p JOIN torrents t ON t.infohash = p.ih "
             f"WHERE p.address=? AND t.status IN ({','.join('?' * len(IN_CLIENT))})")
        return self.db.execute(q, (address, *IN_CLIENT)).fetchone()[0]

    # ------------------------------------------------------------ events / kv
    def event(self, infohash: str | None, event: str, detail: str = "") -> None:
        self.db.execute("INSERT INTO events(at, infohash, event, detail) VALUES(?,?,?,?)",
                        (self.now(), infohash, event, detail))

    def events(self, limit: int = 50, kinds: tuple[str, ...] | None = None) -> list[dict]:
        where, args = "", [limit]
        if kinds:
            where = f"WHERE e.event IN ({','.join('?' * len(kinds))}) "
            args = [*kinds, limit]
        rows = self.db.execute(
            "SELECT e.*, t.name FROM events e LEFT JOIN torrents t USING(infohash) "
            f"{where}ORDER BY e.id DESC LIMIT ?", args)
        return [dict(r) for r in rows]

    def get_kv(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_kv(self, key: str, value) -> None:
        self.db.execute("INSERT INTO kv(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET "
                        "value=excluded.value", (key, json.dumps(value)))

    def summary(self) -> dict:
        rows = self.db.execute("SELECT status, COUNT(*) n, COALESCE(SUM(size),0) bytes "
                               "FROM torrents GROUP BY status").fetchall()
        return {r["status"]: {"count": r["n"], "bytes": r["bytes"]} for r in rows}


class _Tx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN")
        return self.db

    def __exit__(self, exc_type, *_):
        self.db.execute("ROLLBACK" if exc_type else "COMMIT")
        return False
