"""The node's searchable catalog: one SQLite file with a full-text index.

Each row is one item a torrent client can fetch: a book, a Kiwix ZIM, an
Internet Archive item or a dataset. Importers (importers.py) fill it; the
Torznab server (app.py) searches it.
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field

# Newznab/Torznab categories this catalog uses. Site-specific ones (>= 100000)
# are aliased to a standard parent so *arr apps understand them.
CATEGORIES = {
    2000: "Movies",
    3000: "Audio",
    3030: "Audio/Audiobook",
    4000: "PC",
    7000: "Books",
    7020: "Books/EBook",
    8000: "Other",
    100010: "Kiwix ZIM (offline libraries)",
    100020: "Internet Archive",
    100030: "Datasets",
}
SUBCATS = {3000: [3030], 7000: [7020]}
SITE_PARENT = {100010: 8000, 100020: 8000, 100030: 8000}


def expand_categories(cats: list[int]) -> set[int]:
    """An item in 7020 also matches a search for 7000, and so on."""
    out = set()
    for c in cats:
        out.add(c)
        if c < 100000:
            out.add(c // 1000 * 1000)
        else:
            out.add(SITE_PARENT.get(c, 8000))
    return out


@dataclass
class Item:
    id: str                    # stable, e.g. "gutenberg:84", "ia:<identifier>"
    source: str                # gutenberg | kiwix | ia | academictorrents | manual
    title: str
    categories: list[int]
    author: str = ""
    description: str = ""
    language: str = ""
    size: int = 0              # bytes; 0 = unknown
    pub_date: str = ""         # ISO date or datetime
    torrent_url: str = ""      # http(s) .torrent, or "" if made on demand
    magnet: str = ""
    infohash: str = ""         # hex v1 info-hash, when known
    info_url: str = ""         # human page for the item
    license: str = ""
    extra: dict = field(default_factory=dict)


SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    rowid INTEGER PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    pub_date TEXT NOT NULL DEFAULT '',
    torrent_url TEXT NOT NULL DEFAULT '',
    magnet TEXT NOT NULL DEFAULT '',
    infohash TEXT NOT NULL DEFAULT '',
    info_url TEXT NOT NULL DEFAULT '',
    license TEXT NOT NULL DEFAULT '',
    categories TEXT NOT NULL DEFAULT '',
    seen_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS items_source ON items(source, seen_at);
CREATE INDEX IF NOT EXISTS items_date ON items(pub_date);
CREATE TABLE IF NOT EXISTS item_cats (
    item INTEGER NOT NULL REFERENCES items(rowid) ON DELETE CASCADE,
    cat INTEGER NOT NULL,
    PRIMARY KEY (cat, item)
) WITHOUT ROWID;
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title, author, description, content='items', content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, title, author, description)
    VALUES (new.rowid, new.title, new.author, new.description);
END;
CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, author, description)
    VALUES ('delete', old.rowid, old.title, old.author, old.description);
END;
CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, author, description)
    VALUES ('delete', old.rowid, old.title, old.author, old.description);
    INSERT INTO items_fts(rowid, title, author, description)
    VALUES (new.rowid, new.title, new.author, new.description);
END;
"""

_TOKEN = re.compile(r"\w+", re.UNICODE)


def fts_terms(text: str) -> list[str]:
    """Quoted FTS5 prefix terms for each word, so user text can't inject syntax."""
    return [f'"{t}"*' for t in _TOKEN.findall(text or "")]


class Catalog:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self._write_lock = threading.Lock()
        with self._conn() as db:
            db.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        db = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, timeout=30)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            self._local.db = db
        return db

    # ------------------------------------------------------------ writing
    def replace_source(self, source: str, items, batch: int = 2000) -> int:
        """Upsert every item from one importer run, then drop that source's
        items the run no longer listed. Returns the number of items kept."""
        run = time.time_ns()
        count = 0
        db = self._conn()
        with self._write_lock:
            chunk = []
            for item in items:
                chunk.append(item)
                if len(chunk) >= batch:
                    count += self._upsert(db, chunk, run)
                    chunk = []
            if chunk:
                count += self._upsert(db, chunk, run)
            if count:
                with db:
                    db.execute("DELETE FROM items WHERE source=? AND seen_at<?", (source, run))
        return count

    def _upsert(self, db, items: list[Item], run: int) -> int:
        with db:
            for it in items:
                cats = " ".join(str(c) for c in it.categories)
                row = db.execute("SELECT rowid, infohash, size FROM items WHERE id=?", (it.id,)).fetchone()
                infohash, size = it.infohash, it.size
                if row is not None and not infohash and row["infohash"]:
                    # keep what an on-demand torrent taught us (real size, info-hash)
                    infohash, size = row["infohash"], row["size"]
                values = (it.source, it.title, it.author, it.description, it.language,
                          size, it.pub_date, it.torrent_url, it.magnet, infohash,
                          it.info_url, it.license, cats, run)
                if row is None:
                    cur = db.execute(
                        "INSERT INTO items (source,title,author,description,language,size,pub_date,"
                        "torrent_url,magnet,infohash,info_url,license,categories,seen_at,id) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values + (it.id,))
                    rowid = cur.lastrowid
                else:
                    rowid = row["rowid"]
                    db.execute(
                        "UPDATE items SET source=?,title=?,author=?,description=?,language=?,size=?,"
                        "pub_date=?,torrent_url=?,magnet=?,infohash=?,info_url=?,license=?,"
                        "categories=?,seen_at=? WHERE rowid=?", values + (rowid,))
                    db.execute("DELETE FROM item_cats WHERE item=?", (rowid,))
                db.executemany("INSERT OR IGNORE INTO item_cats(item,cat) VALUES (?,?)",
                               [(rowid, c) for c in expand_categories(it.categories)])
        return len(items)

    def drop_sources_except(self, keep: list[str]) -> int:
        """Remove items whose sources.txt line was deleted."""
        with self._write_lock, self._conn() as db:
            marks = ",".join("?" * len(keep)) or "''"
            return db.execute(f"DELETE FROM items WHERE source NOT IN ({marks})", keep).rowcount

    def set_torrent_facts(self, item_id: str, infohash: str, size: int) -> None:
        with self._write_lock, self._conn() as db:
            db.execute("UPDATE items SET infohash=?, size=? WHERE id=?", (infohash, size, item_id))

    # ------------------------------------------------------------ reading
    def get(self, item_id: str) -> sqlite3.Row | None:
        return self._conn().execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()

    def count(self, source: str | None = None) -> int:
        if source:
            return self._conn().execute("SELECT count(*) FROM items WHERE source=?", (source,)).fetchone()[0]
        return self._conn().execute("SELECT count(*) FROM items").fetchone()[0]

    def search(self, q: str = "", author: str = "", title: str = "",
               cats: list[int] | None = None, limit: int = 50, offset: int = 0,
               with_total: bool = False):
        parts = []
        terms = fts_terms(q)
        if terms:
            parts.append(" AND ".join(terms))
        if author:
            a = fts_terms(author)
            if a:
                parts.append("author : (" + " AND ".join(a) + ")")
        if title:
            t = fts_terms(title)
            if t:
                parts.append("title : (" + " AND ".join(t) + ")")
        where, args = [], []
        if cats:
            marks = ",".join("?" * len(cats))
            where.append(f"i.rowid IN (SELECT item FROM item_cats WHERE cat IN ({marks}))")
            args += list(cats)
        if parts:
            body = "FROM items_fts f JOIN items i ON i.rowid=f.rowid WHERE items_fts MATCH ?"
            args = [" AND ".join(parts)] + args
            if where:
                body += " AND " + " AND ".join(where)
            order = " ORDER BY bm25(items_fts, 10.0, 5.0, 1.0)"
        else:
            body = "FROM items i" + (" WHERE " + " AND ".join(where) if where else "")
            order = " ORDER BY i.pub_date DESC, i.rowid DESC"
        db = self._conn()
        rows = db.execute(f"SELECT i.* {body}{order} LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
        if not with_total:
            return rows
        total = db.execute(f"SELECT count(*) {body}", args).fetchone()[0]
        return rows, total
