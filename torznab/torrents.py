"""Just enough BitTorrent metadata handling for the catalog.

- bdecode / bencode
- torrent_facts: info-hash, name and total size of a .torrent
- webseed_torrent: builds a deterministic single-file torrent whose only
  source at first is a web seed (BEP 19), for collections that publish files
  but no torrents (Project Gutenberg). The same file always gives the same
  info-hash, so every New Alexandria node that serves the same book joins the
  same swarm.
"""
from __future__ import annotations

import hashlib


def bdecode(data: bytes):
    value, end = _decode(data, 0)
    if end != len(data):
        raise ValueError("trailing data after bencoded value")
    return value


def _decode(data: bytes, i: int):
    c = data[i:i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = _decode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = _decode(data, i)
            out[k], i = _decode(data, i)
        return out, i + 1
    if c.isdigit():
        colon = data.index(b":", i)
        n = int(data[i:colon])
        start = colon + 1
        if start + n > len(data):
            raise ValueError("truncated byte string")
        return data[start:start + n], start + n
    raise ValueError(f"invalid bencode at byte {i}")


def bencode(value) -> bytes:
    if isinstance(value, bool):
        raise TypeError("bool is not bencodable")
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    if isinstance(value, dict):
        items = sorted((k.encode() if isinstance(k, str) else k, v) for k, v in value.items())
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(f"cannot bencode {type(value)!r}")


def _raw_info(data: bytes) -> bytes:
    if data[:1] != b"d":
        raise ValueError("not a torrent")
    i = 1
    while data[i:i + 1] != b"e":
        key, i = _decode(data, i)
        start = i
        _, i = _decode(data, i)
        if key == b"info":
            return data[start:i]
    raise ValueError("torrent has no info dictionary")


def torrent_facts(data: bytes) -> tuple[str, str, int]:
    """(hex info-hash, name, total size in bytes) of a .torrent file."""
    meta = bdecode(data)
    info = meta[b"info"]
    infohash = hashlib.sha1(_raw_info(data)).hexdigest()
    name = info.get(b"name", b"").decode("utf-8", "replace")
    if b"files" in info:
        size = sum(f[b"length"] for f in info[b"files"])
    else:
        size = info[b"length"]
    return infohash, name, size


PIECE_LENGTH = 256 * 1024


def webseed_torrent(data: bytes, filename: str, webseed_url: str,
                    trackers: list[str] | None = None,
                    piece_length: int = PIECE_LENGTH) -> tuple[bytes, str]:
    """A single-file torrent for `data`, web-seeded from `webseed_url`.

    Only the file's bytes, its name and the piece length go into the info
    dictionary (no dates, no "created by"), so the info-hash is reproducible.
    Returns (.torrent bytes, hex info-hash).
    """
    pieces = b"".join(hashlib.sha1(data[i:i + piece_length]).digest()
                      for i in range(0, len(data), piece_length))
    info = {"name": filename, "length": len(data),
            "piece length": piece_length, "pieces": pieces}
    meta = {"info": info, "url-list": [webseed_url]}
    trackers = [t for t in (trackers or []) if t]
    if trackers:
        meta["announce"] = trackers[0]
        meta["announce-list"] = [[t] for t in trackers]
    return bencode(meta), hashlib.sha1(bencode(info)).hexdigest()


def magnet_link(infohash: str, name: str = "", trackers: list[str] | None = None,
                webseed: str = "") -> str:
    from urllib.parse import quote
    parts = [f"xt=urn:btih:{infohash}"]
    if name:
        parts.append("dn=" + quote(name))
    for t in trackers or []:
        parts.append("tr=" + quote(t, safe=""))
    if webseed:
        parts.append("ws=" + quote(webseed, safe=""))
    return "magnet:?" + "&".join(parts)
