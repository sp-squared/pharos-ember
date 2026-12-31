"""Content keys: which files a torrent holds, independent of the torrent.

Two feeds (or a feed and a peer) can offer the same ZIM in two different
torrents: another tracker list doesn't change the infohash, but another name,
piece size or set of extra files does. The infohash then differs although
the file is the same. These keys name the content itself, so the controller
can see that it already holds it (statedb's `content` table) and not download
it a second time.

Keys, all exact (a key is only made where equal keys mean equal bytes):

    btmh:<hex>      the torrent's v2 infohash (BEP 52)
    v2file:<hex>    a file's v2 "pieces root": the Merkle root of its 16 KiB
                    blocks, the same in every v2 or hybrid torrent that holds
                    the file, whatever the piece size
    v1file:<hex>    a file in a v1 torrent whose pieces hold only that file:
                    it starts on a piece boundary and ends on one, at the end
                    of the torrent or before a BEP 47 pad file. SHA-1 of its
                    length, the piece length and its piece hashes, so it
                    matches another torrent of the same file with the same
                    piece length (the usual case: the same tool made both)
    cid:<cid>       a seed kit's IPFS CID (the folder, unixfs-v1-2025)

A torrent counts as a duplicate when every file of at least MIN_FILE bytes in
it has a key that a torrent already in qBittorrent holds. Smaller files (an
Internet Archive item's metadata, a README) don't count. A file without any
key (a v1 file that shares pieces with its neighbours) never matches, so in
doubt the torrent is downloaded as before.
"""
from __future__ import annotations

import hashlib

from torrentmeta import _raw_info_dict, bdecode

MIN_FILE = 1024 * 1024


def _is_pad(f: dict) -> bool:
    attr = f.get(b"attr", b"")
    path = f.get(b"path") or []
    return b"p" in attr or (bool(path) and path[0] == b".pad")


def from_torrent(data: bytes) -> dict:
    """{"ih2": v2 infohash or None, "files": [(length, [keys])]} for a .torrent."""
    meta = bdecode(data)
    info = meta[b"info"]
    raw = _raw_info_dict(data)
    files: list[tuple[int, list[str]]] = []
    ih2 = None
    if info.get(b"meta version") == 2 and isinstance(info.get(b"file tree"), dict):
        ih2 = hashlib.sha256(raw).hexdigest()
        roots: list[tuple[int, str]] = []
        _walk_tree(info[b"file tree"], roots)
        if b"pieces" not in info:            # v2 only: the tree is all there is
            files = [(n, [f"v2file:{r}"] if r else []) for n, r in roots]
            return {"ih2": ih2, "files": files}
        v2_roots = roots
    else:
        v2_roots = []
    files = _v1_files(info)
    if v2_roots:
        # hybrid: the v1 file list (minus pads) and the v2 tree list the same
        # files in the same order (BEP 52); add each file's pieces root, but
        # only when every length lines up
        if len(v2_roots) == len(files) and all(
                n == m for (n, _), (m, _) in zip(files, v2_roots)):
            files = [(n, keys + ([f"v2file:{r}"] if r else []))
                     for (n, keys), (_, r) in zip(files, v2_roots)]
    return {"ih2": ih2, "files": files}


def _walk_tree(tree: dict, out: list) -> None:
    for name in sorted(tree):
        node = tree[name]
        if name == b"" and isinstance(node, dict) and b"length" in node:
            root = node.get(b"pieces root")
            out.append((node[b"length"], root.hex() if isinstance(root, bytes) else ""))
        elif isinstance(node, dict):
            _walk_tree(node, out)


def _v1_files(info: dict) -> list[tuple[int, list[str]]]:
    plen = info.get(b"piece length")
    pieces = info.get(b"pieces")
    if not isinstance(plen, int) or plen <= 0 or not isinstance(pieces, bytes):
        return []
    if b"files" in info:
        entries = [(f[b"length"], _is_pad(f)) for f in info[b"files"]]
    else:
        entries = [(info[b"length"], False)]
    total = sum(n for n, _ in entries)
    out, offset = [], 0
    for i, (n, pad) in enumerate(entries):
        start, end = offset, offset + n
        offset = end
        if pad:
            continue
        keys = []
        followed_by_pad = i + 1 < len(entries) and entries[i + 1][1]
        if n > 0 and start % plen == 0 and (end % plen == 0 or end == total or followed_by_pad):
            first, last = start // plen, (end - 1) // plen
            span = pieces[first * 20:(last + 1) * 20]
            if len(span) == (last - first + 1) * 20:
                h = hashlib.sha1(b"%d:%d:" % (n, plen) + span).hexdigest()
                keys.append(f"v1file:{h}")
        out.append((n, keys))
    return out


def keys_for(desc: dict) -> list[tuple[str, int]]:
    """[(key, size)] to store for a torrent described by from_torrent."""
    out = []
    if desc.get("ih2"):
        out.append((f"btmh:{desc['ih2']}", 0))
    for n, keys in desc["files"]:
        if n >= MIN_FILE:
            out += [(k, n) for k in keys]
    return out


def duplicate_of(db, infohash: str, desc: dict | None, extra_keys=()) -> str | None:
    """The infohash of a torrent in qBittorrent that already holds everything
    this one would bring, or None.

    desc        from_torrent() of this torrent, or None when only extra keys
                are known (a magnet from a peer)
    extra_keys  keys that alone identify the whole torrent (btmh:, cid:)
    """
    for key in extra_keys:
        holders = db.holders(key, exclude=infohash)
        if holders:
            return holders[0]
    if not desc:
        return None
    if desc.get("ih2"):
        holders = db.holders(f"btmh:{desc['ih2']}", exclude=infohash)
        if holders:
            return holders[0]
    big = [(n, keys) for n, keys in desc["files"] if n >= MIN_FILE]
    if not big:
        return None
    first = None
    for _, keys in big:
        held = next((h for k in keys for h in db.holders(k, exclude=infohash)), None)
        if held is None:
            return None
        first = first or held
    return first
