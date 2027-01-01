"""Library hashing: md5, SHA-256 and v2 Merkle roots of what the node holds.

Two Parquet tables, in LIBRARY_HASH_DIR (default DATA_DIR/library/hashes,
which the controller sees as /downloads/hashes):

  torrent-files.parquet   one row per file listed in the .torrent files of
                          the torrents on this node: seed kits beside the
                          books, and the controller's cached .torrent of every
                          torrent it has in qBittorrent (Kiwix, Gutenberg,
                          Internet Archive and the other feeds). Nothing is
                          downloaded for it; it only reads those files.
  library-files.parquet   one row per finished file under library/complete,
                          and one per file inside a .zip or .tar there,
                          hashed in place (nothing is extracted to disk)

torrent-files columns
    torrent        the .torrent it came from (cache/<hash>.torrent or
                   complete/<kit>.torrent)
    infohash_v1    SHA-1 infohash, for v1 and hybrid torrents
    infohash_v2    SHA-256 infohash (BEP 52), for v2 and hybrid torrents
    version        "v1", "v2" or "hybrid"
    name           the torrent's name
    path           where the file sits under library/complete
    size           bytes
    merkle_root    the file's v2 "pieces root" (hex), v2 and hybrid only
    sha256         the file's plain SHA-256, only where the torrent says it
                   exactly: a v2 file of 16 KiB or less (see below)

library-files columns
    item           the top-level file or folder in library/complete
    path           the file, relative to library/complete ("/" separators)
    inner_path     for a file inside a .zip or .tar: its name there; else null
    size, md5, sha256
    merkle_root    the v2 pieces root the file would have in any v2 torrent,
                   so a row joins torrent-files on it; null inside archives
    mtime          the file's modification time (seconds), for the state
    hashed_at      when it was hashed (seconds since 1970)
    error          why an archive's members couldn't all be read, else null

About the pieces root (BEP 52): it is the root of a Merkle tree of SHA-256
hashes of the file's 16 KiB blocks, padded with zero hashes to a power of
two. For a file of one block (16 KiB or less) the tree is that one hash, so
the root IS the file's SHA-256. For anything bigger it is not, whatever the
torrent's piece length: it names the file exactly, but it can't be compared
with a SHA-256 from anywhere else. That is why torrent-files keeps it in
merkle_root and fills sha256 only for the small files, and why the library
hashing reads the files themselves.

State: LIBRARY_HASH_DIR/.libhash-state.json remembers each file's size and
modification time, so a file is hashed once, and again only when it changes.
Files modified in the last LIBRARY_HASH_SETTLE_SECONDS wait for the next pass
(qBittorrent may still be moving them). Files that are gone leave the table.
Delete library-files.parquet to hash everything again.

The controller runs a pass in a separate process after every cycle and every
LIBRARY_HASH_INTERVAL_SECONDS (app.py, LibraryHashRunner), so a finished
download is hashed within minutes. By hand:

    docker compose exec archive-controller python app.py hash     one pass now
    docker compose exec archive-controller python app.py hashes   what's in the tables

On the host, outside Docker (needs `pip install pyarrow`; reads only the
.torrent files in library/complete, since the controller's cache is in its
Docker volume):

    python controller/libhash.py run D:/pharos-ember-data
    python controller/libhash.py summary D:/pharos-ember-data
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import sys
import tarfile
import time
import zipfile

from torrentmeta import _raw_info_dict, bdecode

log = logging.getLogger("alexandria.libhash")

BLOCK = 16 * 1024                   # BEP 52 block size
CHUNK = 64 * BLOCK                  # 1 MiB reads
LIBRARY_TABLE = "library-files.parquet"
TORRENT_TABLE = "torrent-files.parquet"
STATE_NAME = ".libhash-state.json"
LOCK_NAME = ".libhash.lock"
LOCK_STALE = 15 * 60                # a lock not touched for this long is left over
FLUSH_SECONDS = 300                 # write the tables at least this often in a long pass
MAX_MEMBERS = 200_000               # per archive
MAX_TREE_DEPTH = 64

TAR_EXT = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tbz2", ".tar.xz", ".txz",
           ".tar.zst", ".tzst")
ZIP_EXT = (".zip",)                 # EPUBs, DOCX, CBZ are zips too, but hashed whole only
PARTIAL_EXT = (".part", ".!qb", ".tmp", ".parts")
SKIP_TOP = {"library.xml", "desktop.ini", "thumbs.db", ".ds_store"}


class Interrupted(Exception):
    """The pass was asked to stop (SIGTERM, or the controller shutting down)."""


# ------------------------------------------------------------ v2 Merkle root
_ZERO = [bytes(32)]
for _ in range(64):
    _ZERO.append(hashlib.sha256(_ZERO[-1] + _ZERO[-1]).digest())


def _h(a: bytes, b: bytes) -> bytes:
    return hashlib.sha256(a + b).digest()


class MerkleRoot:
    """BEP 52 "pieces root" of a byte stream, fed in order.

    Keeps one hash per level (a binary counter of finished subtrees), so a
    100 GB file needs a few kilobytes, not a list of six million leaves."""

    def __init__(self) -> None:
        self._stack: list[tuple[int, bytes]] = []      # (level, hash), levels decreasing
        self._buf = bytearray()
        self.leaves = 0

    def update(self, data) -> None:
        mv = memoryview(data)
        if self._buf:
            need = BLOCK - len(self._buf)
            self._buf += mv[:need]
            mv = mv[need:]
            if len(self._buf) < BLOCK:
                return
            self._leaf(self._buf)
            self._buf = bytearray()
        full = len(mv) - len(mv) % BLOCK
        for i in range(0, full, BLOCK):
            self._leaf(mv[i:i + BLOCK])
        if full < len(mv):
            self._buf += mv[full:]

    def _leaf(self, block) -> None:
        self.leaves += 1
        self._push(self._stack, 0, hashlib.sha256(block).digest())

    @staticmethod
    def _push(stack, level: int, h: bytes) -> None:
        while stack and stack[-1][0] == level:
            h = _h(stack.pop()[1], h)
            level += 1
        stack.append((level, h))

    def digest(self) -> bytes | None:
        """The root, or None for an empty file (BEP 52 gives it none)."""
        stack = list(self._stack)
        leaves = self.leaves
        if self._buf:                                  # the last, shorter block
            self._push(stack, 0, hashlib.sha256(self._buf).digest())
            leaves += 1
        if not leaves:
            return None
        top = (leaves - 1).bit_length()                # 2**top >= leaves
        while not (len(stack) == 1 and stack[0][0] == top):
            level, h = stack.pop()                     # a left child: pad its right side
            self._push(stack, level + 1, _h(h, _ZERO[level]))
        return stack[0][1]

    def hexdigest(self) -> str | None:
        d = self.digest()
        return d.hex() if d else None


# ------------------------------------------------------------ hashing
class _Hashes:
    def __init__(self, merkle: bool) -> None:
        self.md5 = hashlib.md5(usedforsecurity=False)
        self.sha256 = hashlib.sha256()
        self.merkle = MerkleRoot() if merkle else None
        self.size = 0

    def update(self, data) -> None:
        self.md5.update(data)
        self.sha256.update(data)
        if self.merkle is not None:
            self.merkle.update(data)
        self.size += len(data)

    def result(self) -> dict:
        return {"size": self.size, "md5": self.md5.hexdigest(),
                "sha256": self.sha256.hexdigest(),
                "merkle_root": self.merkle.hexdigest() if self.merkle is not None else None}


def hash_stream(fh, merkle: bool = True, check=None) -> dict:
    """{"size", "md5", "sha256", "merkle_root"} of everything read from fh,
    in one pass. `check` is called between reads (it may raise Interrupted)."""
    h = _Hashes(merkle)
    while chunk := fh.read(CHUNK):
        h.update(chunk)
        if check:
            check()
    return h.result()


class _Tee:
    """A file that hashes every byte read through it (for a tar in stream mode)."""

    def __init__(self, fh, hashes: _Hashes, check=None) -> None:
        self.fh, self.hashes, self.check = fh, hashes, check

    def read(self, n: int = -1) -> bytes:
        data = self.fh.read(n)
        self.hashes.update(data)
        if self.check:
            self.check()
        return data


def archive_kind(path: str) -> str | None:
    low = path.lower()
    if low.endswith(TAR_EXT):
        return "tar"
    if low.endswith(ZIP_EXT):
        return "zip"
    return None


def hash_file(path: str, archives: bool = True, check=None) -> tuple[dict, list[dict], str | None]:
    """(the file's hashes, [hashes of each file inside it], error).

    A .tar is read once: its members are hashed as tarfile streams past them,
    and the file as a whole from the same bytes. A .zip needs its directory at
    the end, so it is read twice. Other files (EPUBs included, though they are
    zips) are hashed whole only."""
    kind = archive_kind(path) if archives else None
    members: list[dict] = []
    error = None
    if kind == "tar":
        outer = _Hashes(merkle=True)
        with open(path, "rb") as raw:
            tee = _Tee(raw, outer, check)
            try:
                with tarfile.open(fileobj=tee, mode="r|*") as tar:
                    for m in tar:
                        if not m.isfile():
                            continue
                        if len(members) >= MAX_MEMBERS:
                            error = f"more than {MAX_MEMBERS} files inside; the rest aren't listed"
                            break
                        f = tar.extractfile(m)
                        if f is not None:
                            members.append({"inner_path": m.name, **hash_stream(f, False, check)})
            except Interrupted:
                raise
            except Exception as exc:               # a broken or unsupported archive
                error = f"could not read the archive: {exc}"[:300]
            while tee.read(CHUNK):                 # the rest, for the file's own hashes
                pass
        return outer.result(), members, error
    with open(path, "rb") as fh:
        outer = hash_stream(fh, True, check)
    if kind == "zip":
        try:
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if len(members) >= MAX_MEMBERS:
                        error = f"more than {MAX_MEMBERS} files inside; the rest aren't listed"
                        break
                    try:
                        with zf.open(info) as f:
                            members.append({"inner_path": info.filename,
                                            **hash_stream(f, False, check)})
                    except Interrupted:
                        raise
                    except Exception as exc:       # encrypted, or a bad entry
                        error = f"{info.filename}: {exc}"[:300]
        except Interrupted:
            raise
        except Exception as exc:
            error = f"could not read the archive: {exc}"[:300]
    return outer, members, error


# ------------------------------------------------------------ .torrent reader
def _text(b) -> str:
    return b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)


def torrent_files(data: bytes, source: str = "") -> list[dict]:
    """One row per file in a .torrent (v1, v2 or hybrid), in torrent-files'
    columns. Paths are where the file sits under the save folder, the way
    qBittorrent lays it out: the torrent's name, then the file's path."""
    meta = bdecode(data)
    info = meta[b"info"]
    raw = _raw_info_dict(data)
    name = _text(info.get(b"name", b""))
    tree = info.get(b"file tree")
    is_v2 = info.get(b"meta version") == 2 and isinstance(tree, dict)
    has_v1 = isinstance(info.get(b"pieces"), bytes)
    ih1 = hashlib.sha1(raw).hexdigest() if has_v1 else None
    ih2 = hashlib.sha256(raw).hexdigest() if is_v2 else None
    version = "hybrid" if is_v2 and has_v1 else "v2" if is_v2 else "v1"
    base = {"torrent": source, "infohash_v1": ih1, "infohash_v2": ih2,
            "version": version, "name": name}
    rows = []
    if is_v2:
        leaves: list[tuple[list[str], dict]] = []
        _walk(tree, [], leaves, 0)
        single = (len(leaves) == 1 and leaves[0][0] == [name])
        for parts, node in leaves:
            length = node.get(b"length", 0)
            if not isinstance(length, int) or length < 0 or b"p" in node.get(b"attr", b""):
                continue
            root = node.get(b"pieces root")
            root = root.hex() if isinstance(root, bytes) and len(root) == 32 and length else None
            rows.append({**base, "path": name if single else "/".join([name] + parts),
                         "size": length, "merkle_root": root,
                         # one 16 KiB block: the root is the file's SHA-256 (BEP 52)
                         "sha256": root if root and length <= BLOCK else None})
        return rows
    if b"files" in info:
        for f in info[b"files"]:
            attr = f.get(b"attr", b"")
            parts = [_text(p) for p in f.get(b"path") or []]
            if b"p" in attr or (parts and parts[0] == ".pad"):
                continue
            rows.append({**base, "path": "/".join([name] + parts), "size": f.get(b"length", 0),
                         "merkle_root": None, "sha256": None})
    else:
        rows.append({**base, "path": name, "size": info.get(b"length", 0),
                     "merkle_root": None, "sha256": None})
    return rows


def _walk(node: dict, parts: list[str], out: list, depth: int) -> None:
    if depth > MAX_TREE_DEPTH:
        raise ValueError("file tree too deep")
    for key in sorted(node):
        child = node[key]
        if not isinstance(child, dict):
            continue
        if key == b"":
            out.append((parts, child))
        else:
            _walk(child, parts + [_text(key)], out, depth + 1)


# ------------------------------------------------------------ tables
def _schemas():
    import pyarrow as pa
    s, i = pa.string(), pa.int64()
    library = pa.schema([("item", s), ("path", s), ("inner_path", s), ("size", i), ("md5", s),
                         ("sha256", s), ("merkle_root", s), ("mtime", i), ("hashed_at", i),
                         ("error", s)])
    torrents = pa.schema([("torrent", s), ("infohash_v1", s), ("infohash_v2", s),
                          ("version", s), ("name", s), ("path", s), ("size", i),
                          ("merkle_root", s), ("sha256", s)])
    return library, torrents


def read_table(path: str) -> list[dict]:
    import pyarrow.parquet as pq
    try:
        return pq.read_table(path).to_pylist()
    except FileNotFoundError:
        return []


def write_table(path: str, rows: list[dict], schema) -> None:
    """Written to a temporary file, then put in place, so a reader never sees
    half a table."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    tmp = path + ".tmp"
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), tmp, compression="zstd")
    os.replace(tmp, path)


def _write_json(path: str, value) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh)
    os.replace(tmp, path)


# ------------------------------------------------------------ one pass
class Busy(Exception):
    """Another pass holds the lock."""


class LibraryHasher:
    """One pass over library/complete and the node's .torrent files.

    complete_dir   the finished downloads (DATA_DIR/library/complete)
    out_dir        where the tables and the state go
    torrent_dirs   [(label, folder, allowed)]: *.torrent files in each folder;
                   `allowed` is a set of hashes (the file name without
                   .torrent) to read, or None for all
    """

    def __init__(self, complete_dir: str, out_dir: str, torrent_dirs=(), archives: bool = True,
                 settle: float = 120, now=time.time, should_stop=lambda: False) -> None:
        self.complete_dir, self.out_dir = complete_dir, out_dir
        self.torrent_dirs = list(torrent_dirs)
        self.archives, self.settle, self.now = archives, settle, now
        self.should_stop = should_stop
        self.library_path = os.path.join(out_dir, LIBRARY_TABLE)
        self.torrent_path = os.path.join(out_dir, TORRENT_TABLE)
        self.state_path = os.path.join(out_dir, STATE_NAME)
        self.lock_path = os.path.join(out_dir, LOCK_NAME)
        self._touched = 0.0

    # ---- lock: a file made with O_EXCL and touched while the pass runs (flock
    # is unreliable on Docker Desktop's Windows folder mounts)
    def _lock(self) -> None:
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(self.lock_path)
            except FileNotFoundError:
                age = LOCK_STALE + 1
            if age <= LOCK_STALE:
                raise Busy("another hashing pass is running")
            log.info("library hashing: removing a lock left over from a stopped pass")
            try:
                os.remove(self.lock_path)
            except FileNotFoundError:
                pass
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w") as fh:
            fh.write(f"{os.getpid()}\n")
        self._touched = time.time()

    def _unlock(self) -> None:
        try:
            os.remove(self.lock_path)
        except FileNotFoundError:
            pass

    def _check(self) -> None:
        if self.should_stop():
            raise Interrupted()
        t = time.time()
        if t - self._touched > 60:
            try:
                os.utime(self.lock_path)
            except OSError:
                pass
            self._touched = t

    # ---- state
    def _load_state(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                state = json.load(fh)
        except (FileNotFoundError, ValueError):
            state = {}
        state.setdefault("files", {})
        state.setdefault("torrents", {})
        if not os.path.exists(self.library_path):
            state["files"] = {}             # the table was deleted: hash everything again
        if not os.path.exists(self.torrent_path):
            state["torrents"] = {}
        return state

    def scan(self) -> dict[str, tuple[int, int]]:
        """{path under complete: (size, mtime)} of every finished file."""
        out: dict[str, tuple[int, int]] = {}
        try:
            names = sorted(os.listdir(self.complete_dir))
        except OSError:
            return out
        for name in names:
            low = name.lower()
            if (low.startswith(".") or low in SKIP_TOP or low.endswith(".torrent")
                    or low.endswith(".ipfs.json") or low.endswith(PARTIAL_EXT)):
                continue
            top = os.path.join(self.complete_dir, name)
            if os.path.isfile(top):
                self._stat(out, top, name)
            elif os.path.isdir(top):
                for root, dirs, files in os.walk(top):
                    dirs.sort()
                    for f in sorted(files):
                        if f.lower().endswith(PARTIAL_EXT):
                            continue
                        full = os.path.join(root, f)
                        rel = os.path.relpath(full, self.complete_dir).replace(os.sep, "/")
                        self._stat(out, full, rel)
        return out

    @staticmethod
    def _stat(out: dict, full: str, rel: str) -> None:
        try:
            st = os.stat(full)
        except OSError:
            return
        out[rel] = (st.st_size, int(st.st_mtime))

    def run(self) -> dict:
        os.makedirs(self.out_dir, exist_ok=True)
        self._lock()
        try:
            return self._run()
        finally:
            self._unlock()

    def _run(self) -> dict:
        library_schema, torrent_schema = _schemas()
        state = self._load_state()
        summary = {"torrents_read": self._torrents(state, torrent_schema),
                   "hashed": 0, "bytes": 0, "waiting": 0, "removed": 0, "errors": 0,
                   "interrupted": False}

        on_disk = self.scan()
        known = state["files"]
        rows: dict[str, list[dict]] = {}
        for r in read_table(self.library_path):
            rows.setdefault(r["path"], []).append(r)
        gone = [p for p in list(known) if p not in on_disk] + [p for p in rows if p not in on_disk]
        for p in set(gone):
            known.pop(p, None)
            rows.pop(p, None)
            summary["removed"] += 1
        cutoff = self.now() - self.settle
        todo = []
        for p, (size, mtime) in on_disk.items():
            if known.get(p) == [size, mtime] and p in rows:
                continue
            if mtime > cutoff:
                summary["waiting"] += 1            # still being written or moved
                continue
            todo.append(p)

        dirty = bool(summary["removed"])
        last_flush = time.time()
        item = None
        try:
            for p in todo:
                this_item = p.split("/", 1)[0]
                if item is not None and this_item != item and dirty:
                    self._flush(rows, state, library_schema)
                    dirty, last_flush = False, time.time()
                item = this_item
                full = os.path.join(self.complete_dir, *p.split("/"))
                try:
                    st = os.stat(full)
                    outer, members, error = hash_file(full, self.archives, self._check)
                except Interrupted:
                    raise
                except OSError as exc:
                    log.warning("library hashing: could not read %s: %s", p, exc)
                    summary["errors"] += 1
                    continue
                now = int(self.now())
                common = {"item": item, "path": p, "mtime": int(st.st_mtime), "hashed_at": now}
                new = [{**common, "inner_path": None, **outer, "error": error}]
                new += [{**common, "merkle_root": None, "error": None, **m} for m in members]
                rows[p] = new
                known[p] = [st.st_size, int(st.st_mtime)]
                summary["hashed"] += 1
                summary["bytes"] += outer["size"]
                if error:
                    summary["errors"] += 1
                    log.warning("library hashing: %s: %s", p, error)
                dirty = True
                if time.time() - last_flush > FLUSH_SECONDS:
                    self._flush(rows, state, library_schema)
                    dirty, last_flush = False, time.time()
        except Interrupted:
            summary["interrupted"] = True
        if dirty or not os.path.exists(self.library_path):
            self._flush(rows, state, library_schema)
        state["last_run"] = {"at": int(self.now()), **summary}
        _write_json(self.state_path, state)
        return summary

    def _flush(self, rows: dict, state: dict, schema) -> None:
        flat = [r for p in sorted(rows) for r in rows[p]]
        try:
            write_table(self.library_path, flat, schema)
        except OSError as exc:      # e.g. the file is open in another program on Windows
            log.warning("library hashing: could not write %s (%s); trying again next pass",
                        self.library_path, exc)
            return                  # a file missing from the table is hashed again
        _write_json(self.state_path, state)

    def _torrents(self, state: dict, schema) -> int:
        """Read the .torrent files that are new or changed; rewrite the table
        when anything differs. Returns how many .torrent files it holds."""
        seen: dict[str, list[int]] = {}
        files: dict[str, str] = {}
        for label, folder, allowed in self.torrent_dirs:
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            for n in names:
                if not n.lower().endswith(".torrent"):
                    continue
                if allowed is not None and n[:-len(".torrent")].lower() not in allowed:
                    continue
                full = os.path.join(folder, n)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                key = f"{label}/{n}"
                seen[key] = [st.st_size, int(st.st_mtime)]
                files[key] = full
        if seen == state["torrents"] and os.path.exists(self.torrent_path):
            return len(seen)
        old: dict[str, list[dict]] = {}
        for r in read_table(self.torrent_path):
            old.setdefault(r["torrent"], []).append(r)
        rows: list[dict] = []
        done: set[tuple] = set()
        for key in sorted(seen, key=lambda k: (not k.startswith("complete/"), k)):
            if state["torrents"].get(key) == seen[key] and key in old:
                got = old[key]
            else:
                try:
                    with open(files[key], "rb") as fh:
                        got = torrent_files(fh.read(), key)
                except Exception as exc:
                    log.warning("library hashing: could not read %s: %s", key, exc)
                    seen.pop(key)
                    continue
            ident = (got[0]["infohash_v1"], got[0]["infohash_v2"]) if got else (key,)
            if ident in done:             # the same torrent in two places: listed once
                continue
            done.add(ident)
            rows += got
        try:
            write_table(self.torrent_path, rows, schema)
        except OSError as exc:
            log.warning("library hashing: could not write %s (%s); trying again next pass",
                        self.torrent_path, exc)
            return len(seen)
        state["torrents"] = seen
        _write_json(self.state_path, state)
        return len(seen)


# ------------------------------------------------------------ summary
def summarize(out_dir: str) -> dict:
    """Counts for `python app.py hashes`, and how the library matches the
    torrents: a file whose merkle_root equals its torrent's entry is exactly
    what that torrent describes."""
    lib = read_table(os.path.join(out_dir, LIBRARY_TABLE))
    tor = read_table(os.path.join(out_dir, TORRENT_TABLE))
    try:
        with open(os.path.join(out_dir, STATE_NAME), encoding="utf-8") as fh:
            last = json.load(fh).get("last_run")
    except (FileNotFoundError, ValueError):
        last = None
    loose = [r for r in lib if r["inner_path"] is None]
    by_path = {(r["path"], r["size"]): r["merkle_root"] for r in tor if r["merkle_root"]}
    roots = {r["merkle_root"] for r in tor if r["merkle_root"]}
    match = differ = 0
    for r in loose:
        want = by_path.get((r["path"], r["size"]))
        if want:
            if want == r["merkle_root"]:
                match += 1
            else:
                differ += 1
    return {
        "items": len({r["item"] for r in lib}),
        "files": len(loose),
        "inner_files": len(lib) - len(loose),
        "bytes": sum(r["size"] or 0 for r in loose),
        "errors": sum(1 for r in loose if r["error"]),
        "torrents": len({r["torrent"] for r in tor}),
        "torrent_files": len(tor),
        "v2_files": sum(1 for r in tor if r["merkle_root"]),
        "exact_sha256": sum(1 for r in tor if r["sha256"]),
        "match": match,
        "differ": differ,
        "known_by_root": sum(1 for r in loose if r["merkle_root"] in roots),
        "last_run": last,
    }


def print_summary(out_dir: str) -> int:
    s = summarize(out_dir)
    if not s["files"] and not s["torrent_files"]:
        print(f"nothing hashed yet in {out_dir}")
        return 1
    gib = s["bytes"] / 1024 ** 3
    print(f"library:   {s['files']} file(s) in {s['items']} item(s), {gib:.2f} GiB, "
          f"plus {s['inner_files']} inside .zip/.tar archives")
    print(f"torrents:  {s['torrent_files']} file(s) in {s['torrents']} .torrent file(s); "
          f"{s['v2_files']} with a v2 Merkle root, {s['exact_sha256']} of them small enough "
          "(16 KiB or less) that the root is the file's SHA-256")
    print(f"matched:   {s['match']} file(s) on disk equal their torrent's v2 entry"
          + (f"; {s['differ']} DIFFER (same path and size, other bytes)" if s["differ"] else ""))
    if s["errors"]:
        print(f"errors:    {s['errors']} archive(s) couldn't be read whole (see the error column)")
    last = s["last_run"]
    if last:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last["at"]))
        print(f"last pass: {when}, {last['hashed']} file(s) hashed, "
              f"{last['waiting']} waiting to settle"
              + (", stopped before the end" if last.get("interrupted") else ""))
    print(f"tables:    {os.path.join(out_dir, LIBRARY_TABLE)}\n"
          f"           {os.path.join(out_dir, TORRENT_TABLE)}")
    return 0


# ------------------------------------------------------------ entry points
def _env(name: str, default: str) -> str:
    v = os.environ.get(name, "").strip()
    return v or default


def container_hasher(should_stop=lambda: False) -> LibraryHasher:
    """The pass the controller runs, from its environment: torrents from its
    cache (only those in qBittorrent) and beside the books."""
    downloads = _env("DOWNLOADS_DIR", "/downloads")
    state_dir = _env("STATE_DIR", os.path.dirname(_env("STATE_FILE", "/data/state.json")))
    complete = os.path.join(downloads, "complete")
    out_dir = _env("LIBRARY_HASH_DIR", os.path.join(downloads, "hashes"))
    allowed = in_client(os.path.join(state_dir, "alexandria.db"))
    dirs = [("complete", complete, None),
            ("cache", os.path.join(state_dir, "torrents"), allowed)]
    return LibraryHasher(complete, out_dir, dirs,
                         archives=_env("LIBRARY_HASH_ARCHIVES", "true").lower() in ("1", "true", "yes", "on"),
                         settle=float(_env("LIBRARY_HASH_SETTLE_SECONDS", "120")),
                         should_stop=should_stop)


def in_client(db_file: str) -> set[str]:
    """Hashes of the torrents the controller has in qBittorrent (its own
    category), read from its state database."""
    import sqlite3
    from statedb import IN_CLIENT
    if not os.path.exists(db_file):
        return set()
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=30)
    try:
        marks = ",".join("?" * len(IN_CLIENT))
        rows = con.execute(f"SELECT infohash FROM torrents WHERE status IN ({marks})",
                           tuple(IN_CLIENT)).fetchall()
    except sqlite3.Error as exc:
        log.warning("library hashing: could not read the controller's torrents: %s", exc)
        return set()
    finally:
        con.close()
    return {r[0].lower() for r in rows}


def host_hasher(data_dir: str, should_stop=lambda: False) -> LibraryHasher:
    complete = os.path.join(data_dir, "library", "complete")
    out_dir = os.path.join(data_dir, "library", "hashes")
    return LibraryHasher(complete, out_dir, [("complete", complete, None)],
                         should_stop=should_stop)


def run_pass(hasher: LibraryHasher) -> int:
    try:
        s = hasher.run()
    except Busy as exc:
        log.info("library hashing: %s; try again when it's done", exc)
        return 3
    if s["hashed"] or s["removed"] or s["waiting"]:
        log.info("library hashing: %d file(s) hashed (%.2f GiB), %d removed, %d waiting to "
                 "settle, %d .torrent file(s) read%s", s["hashed"], s["bytes"] / 1024 ** 3,
                 s["removed"], s["waiting"], s["torrents_read"],
                 "; stopped before the end" if s["interrupted"] else "")
    return 0


def main(argv: list[str]) -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop = {"now": False}

    def on_term(*_):
        stop["now"] = True
    signal.signal(signal.SIGTERM, on_term)
    cmd = argv[0] if argv else "run"
    if cmd not in ("run", "summary") or len(argv) > 2:
        print(__doc__)
        return 2
    if len(argv) == 2:                         # on the host: a DATA_DIR
        hasher = host_hasher(argv[1], lambda: stop["now"])
    else:
        hasher = container_hasher(lambda: stop["now"])
    if cmd == "summary":
        return print_summary(hasher.out_dir)
    try:
        nice = int(_env("LIBRARY_HASH_NICE", "10"))
        if nice and hasattr(os, "nice"):
            os.nice(nice)                      # books being read come first
    except (OSError, ValueError):
        pass
    return run_pass(hasher)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
