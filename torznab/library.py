"""Index of the books already on this node, for the search page.

Reads the finished downloads (DATA_DIR/library/complete, mounted read-only)
and keeps a small full-text index of them in memory, rebuilt every
LIBRARY_SCAN_SECONDS. Each top-level file or folder there is one entry:

  - a seed kit (a folder with about/catalog.json) gives one entry per work,
    with its title, author, edition, license and IPFS address, plus one for
    the kit itself;
  - a Project Gutenberg EPUB (pg<N>...epub) and a Kiwix ZIM take their title
    and author from the matching catalog item;
  - an Internet Archive item (a folder) takes them from its <id>_meta.xml or
    the catalog, and the names of its files are searchable too;
  - anything else is named after its file or folder.

Nothing here writes to the library: it only lists and reads.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time

from defusedxml import ElementTree

from catalog import fts_terms

log = logging.getLogger("torznab.library")

SKIP_NAMES = {"library.xml", "desktop.ini", "thumbs.db", ".ds_store"}
SKIP_EXT = (".torrent", ".part", ".!qb", ".tmp", ".parts")
KINDS = {
    "epub": "EPUB", "pdf": "PDF", "zim": "Kiwix ZIM", "txt": "Text", "html": "HTML",
    "htm": "HTML", "mobi": "Kindle", "azw3": "Kindle", "djvu": "DjVu", "cbz": "Comic",
    "mp3": "Audio", "ogg": "Audio", "oga": "Audio", "opus": "Audio", "flac": "Audio",
    "m4a": "Audio", "m4b": "Audiobook", "wav": "Audio",
    "mp4": "Video", "m4v": "Video", "ogv": "Video", "webm": "Video", "mkv": "Video",
    "avi": "Video", "mpeg": "Video", "mpg": "Video",
    "zip": "Archive", "tar": "Archive", "gz": "Archive", "7z": "Archive",
    "csv": "Data", "json": "Data", "parquet": "Data", "sqlite": "Data", "xml": "Data",
}
MAX_FOLDER_FILES = 20000           # files looked at per folder, so a huge dataset can't stall a scan
GUTENBERG_FILE = re.compile(r"^pg(\d+)(?:[-_.].*)?\.(?:epub|txt|html?|mobi|azw3)$", re.I)

SCHEMA = """
CREATE TABLE entries (
    rowid INTEGER PRIMARY KEY,
    path TEXT NOT NULL,          -- relative to the library folder, '/' separated
    is_dir INTEGER NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    edition TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    mtime INTEGER NOT NULL DEFAULT 0,
    license TEXT NOT NULL DEFAULT '',
    ipfs TEXT NOT NULL DEFAULT '',
    kit TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    catalog_id TEXT NOT NULL DEFAULT '',
    files TEXT NOT NULL DEFAULT ''
);
CREATE VIRTUAL TABLE entries_fts USING fts5(
    title, author, edition, files, content='entries', content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);
"""


def humanize(name: str) -> str:
    """'war-and-peace_tolstoy.epub' -> 'war and peace tolstoy'."""
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)
    return re.sub(r"[-_\s]+", " ", stem).strip() or name


def kind_of(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return KINDS.get(ext, ext.upper() or "File")


def skipped(name: str) -> bool:
    low = name.lower()
    return (low.startswith(".") or low in SKIP_NAMES or low.endswith(SKIP_EXT)
            or low.endswith(".ipfs.json"))


class Library:
    def __init__(self, root: str, catalog=None, scan_seconds: int = 300):
        self.root = root
        self.catalog = catalog
        self.scan_seconds = scan_seconds
        self._lock = threading.Lock()
        self._db = self._empty_db()
        self.by_catalog_id: dict[str, dict] = {}     # catalog item id -> its entry
        self.scanned_at = 0.0
        self.count = 0
        self.error = ""

    @staticmethod
    def _empty_db() -> sqlite3.Connection:
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        return db

    # ------------------------------------------------------------ scanning
    def scan(self) -> int:
        """Rebuild the index from the folder. Returns the number of entries."""
        entries = []
        try:
            names = sorted(os.listdir(self.root))
        except OSError as exc:
            # not mounted or not created yet: keep an empty index, say why
            self._swap(self._empty_db(), {}, 0, f"can't read {self.root}: {exc.strerror}")
            return 0
        kiwix = self._kiwix_names()
        for name in names:
            if skipped(name):
                continue
            path = os.path.join(self.root, name)
            try:
                if os.path.isdir(path):
                    kit = os.path.join(path, "about", "catalog.json")
                    if os.path.isfile(kit):
                        entries += self._kit_entries(name, kit)
                    else:
                        entries.append(self._folder_entry(name, path))
                elif os.path.isfile(path):
                    entries.append(self._file_entry(name, path, kiwix))
            except OSError as exc:
                log.warning("skipping %s: %s", name, exc)
        db = self._empty_db()
        cols = ("path", "is_dir", "title", "author", "edition", "kind", "size", "mtime",
                "license", "ipfs", "kit", "source_url", "catalog_id", "files")
        with db:
            db.executemany(f"INSERT INTO entries ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                           [tuple(e.get(c, "" if c not in ("is_dir", "size", "mtime") else 0)
                                  for c in cols) for e in entries])
            db.execute("INSERT INTO entries_fts(rowid, title, author, edition, files) "
                       "SELECT rowid, title, author, edition, files FROM entries")
        by_id = {e["catalog_id"]: e for e in entries if e.get("catalog_id")}
        self._swap(db, by_id, len(entries), "")
        return len(entries)

    def _swap(self, db, by_id, count, error):
        with self._lock:
            old, self._db = self._db, db
            self.by_catalog_id, self.count, self.error = by_id, count, error
            self.scanned_at = time.time()
        old.close()

    def scan_forever(self) -> None:
        while True:
            started = time.time()
            try:
                n = self.scan()
                log.info("library: %d item(s) on this node (%.1f s)", n, time.time() - started)
            except Exception:
                log.exception("library scan failed")
            time.sleep(max(10, self.scan_seconds))

    def _kiwix_names(self) -> dict:
        """ZIM file name (without .zim) -> catalog row, for Kiwix items."""
        if self.catalog is None:
            return {}
        out = {}
        try:
            rows = self.catalog._conn().execute(
                "SELECT id, title, author, license, info_url, torrent_url FROM items "
                "WHERE id LIKE 'kiwix:%'").fetchall()
        except sqlite3.Error:
            return {}
        for r in rows:
            base = r["torrent_url"].rsplit("/", 1)[-1]
            for ext in (".torrent", ".zim"):
                if base.endswith(ext):
                    base = base[: -len(ext)]
            if base:
                out[base] = r
        return out

    def _catalog_row(self, item_id: str):
        if self.catalog is None:
            return None
        try:
            return self.catalog.get(item_id)
        except sqlite3.Error:
            return None

    def _file_entry(self, name: str, path: str, kiwix: dict) -> dict:
        st = os.stat(path)
        e = {"path": name, "is_dir": 0, "title": humanize(name), "kind": kind_of(name),
             "size": st.st_size, "mtime": int(st.st_mtime)}
        row = None
        m = GUTENBERG_FILE.match(name)
        if m:
            row = self._catalog_row(f"gutenberg:{m.group(1)}")
        elif name.lower().endswith(".zim"):
            row = kiwix.get(name[:-4])
        if row is not None:
            e.update(title=row["title"], author=row["author"], license=row["license"],
                     source_url=row["info_url"], catalog_id=row["id"])
        return e

    def _folder_entry(self, name: str, path: str) -> dict:
        size, newest, files, kinds = 0, 0, [], {}
        meta = None
        seen = 0
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for f in sorted(filenames):
                if skipped(f):
                    continue
                seen += 1
                if seen > MAX_FOLDER_FILES:
                    break
                try:
                    st = os.stat(os.path.join(dirpath, f))
                except OSError:
                    continue
                size += st.st_size
                newest = max(newest, int(st.st_mtime))
                k = kind_of(f)
                kinds[k] = kinds.get(k, 0) + st.st_size
                if f == f"{name}_meta.xml" and dirpath == path:
                    meta = os.path.join(dirpath, f)
                files.append(f)
            if seen > MAX_FOLDER_FILES:
                break
        main = [k for k in sorted(kinds, key=kinds.get, reverse=True) if k not in ("Data", "XML")]
        e = {"path": name, "is_dir": 1, "title": humanize(name), "size": size, "mtime": newest,
             "kind": f"Folder: {main[0]}" if main else "Folder",
             "files": " ".join(humanize(f) for f in files)[:8000]}
        row = self._catalog_row(f"ia:{name}")
        if row is not None:
            e.update(title=row["title"], author=row["author"], license=row["license"],
                     source_url=row["info_url"], catalog_id=row["id"])
        if meta:
            e.update({k: v for k, v in self._ia_meta(meta).items() if v})
        return e

    @staticmethod
    def _ia_meta(path: str) -> dict:
        try:
            root = ElementTree.parse(path).getroot()
        except Exception:
            return {}
        text = lambda tag: " ".join((root.findtext(tag) or "").split())
        lic = text("licenseurl")
        return {"title": text("title"), "author": text("creator"),
                "license": lic,
                "source_url": f"https://archive.org/details/{text('identifier')}"
                if text("identifier") else ""}

    def _kit_entries(self, name: str, catalog_json: str) -> list[dict]:
        with open(catalog_json, encoding="utf-8") as fh:
            kit = json.load(fh)
        out, total = [], 0
        for w in kit.get("works", []):
            rel = f"{name}/{w.get('file', '')}"
            full = os.path.join(self.root, name, w.get("file", ""))
            if not w.get("file") or not os.path.isfile(full):
                continue                              # not fetched yet
            st = os.stat(full)
            total += st.st_size
            out.append({"path": rel, "is_dir": 0, "title": w.get("title") or humanize(w["file"]),
                        "author": w.get("creator", ""), "edition": w.get("edition", ""),
                        "kind": kind_of(w["file"]), "size": st.st_size, "mtime": int(st.st_mtime),
                        "license": w.get("license_name") or w.get("license", ""),
                        "ipfs": w.get("ipfs", ""), "kit": name,
                        "source_url": w.get("source_page", ""),
                        "files": w.get("section", "")})
        out.insert(0, {"path": name, "is_dir": 1, "title": kit.get("title") or humanize(name),
                       "edition": kit.get("description", ""), "kind": "Seed kit", "size": total,
                       "mtime": int(os.stat(catalog_json).st_mtime), "kit": name,
                       "license": "See about/LICENSES.md"})
        return out

    # ------------------------------------------------------------ reading
    def search(self, q: str = "", limit: int = 20, offset: int = 0):
        """Matching entries, best first (or newest first with no words), and the total."""
        terms = fts_terms(q)
        with self._lock:
            db = self._db
            if terms:
                body = ("FROM entries_fts f JOIN entries e ON e.rowid=f.rowid "
                        "WHERE entries_fts MATCH ?")
                args = [" AND ".join(terms)]
                order = " ORDER BY bm25(entries_fts, 10.0, 5.0, 2.0, 1.0)"
            else:
                body, args, order = "FROM entries e", [], " ORDER BY e.mtime DESC, e.path"
            rows = db.execute(f"SELECT e.* {body}{order} LIMIT ? OFFSET ?",
                              args + [limit, offset]).fetchall()
            total = db.execute(f"SELECT count(*) {body}", args).fetchone()[0]
        return [dict(r) for r in rows], total

    def entry_for(self, catalog_id: str) -> dict | None:
        """The book on this node that is this catalog item, if there is one."""
        return self.by_catalog_id.get(catalog_id)

    def resolve(self, rel: str) -> str | None:
        """Absolute path of a library file or folder, or None if it is outside
        the library (.., absolute paths, symlinks pointing out) or hidden."""
        rel = rel.strip("/")
        parts = [p for p in rel.split("/") if p]
        if any(p in (".", "..") or skipped(p) for p in parts) or "\\" in rel or "\0" in rel:
            return None
        root = os.path.realpath(self.root)
        full = os.path.realpath(os.path.join(root, *parts)) if parts else root
        if full != root and not full.startswith(root + os.sep):
            return None
        return full if os.path.exists(full) else None
