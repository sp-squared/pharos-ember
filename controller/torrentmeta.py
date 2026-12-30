"""Small, dependency-free helpers for .torrent files and tracker scrapes.

- bdecode / bencode: just enough of the BitTorrent encoding to read .torrent
  files and tracker replies.
- TorrentInfo.from_bytes: info-hash, name, total size and trackers.
- scrape_seeders: asks the torrent's trackers how many seeders the swarm has,
  so the allocator can prefer rare torrents. HTTP and UDP trackers (BEP 15).
"""
from __future__ import annotations

import hashlib
import random
import socket
import struct
import urllib.parse
from dataclasses import dataclass, field

import requests


# ---------------------------------------------------------------- bencoding
def bdecode(data: bytes):
    """Decode bencoded bytes. Byte strings stay bytes."""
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
        items = []
        while data[i:i + 1] != b"e":
            item, i = _decode(data, i)
            items.append(item)
        return items, i + 1
    if c == b"d":
        i += 1
        result = {}
        while data[i:i + 1] != b"e":
            key, i = _decode(data, i)
            result[key], i = _decode(data, i)
        return result, i + 1
    if c.isdigit():
        colon = data.index(b":", i)
        length = int(data[i:colon])
        start = colon + 1
        if start + length > len(data):
            raise ValueError("truncated byte string")
        return data[start:start + length], start + length
    raise ValueError(f"invalid bencode at byte {i}")


def bencode(value) -> bytes:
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


def _raw_info_dict(data: bytes) -> bytes:
    """Return the exact bytes of the top-level 'info' dict (needed for the hash)."""
    if data[:1] != b"d":
        raise ValueError("torrent is not a dictionary")
    i = 1
    while data[i:i + 1] != b"e":
        key, i = _decode(data, i)
        start = i
        _, i = _decode(data, i)
        if key == b"info":
            return data[start:i]
    raise ValueError("torrent has no info dictionary")


# ---------------------------------------------------------------- metadata
@dataclass
class TorrentInfo:
    infohash: str                      # hex, lower case (v1 SHA-1)
    name: str
    total_size: int                    # bytes
    trackers: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)

    @classmethod
    def from_bytes(cls, data: bytes) -> "TorrentInfo":
        meta = bdecode(data)
        info = meta[b"info"]
        infohash = hashlib.sha1(_raw_info_dict(data)).hexdigest()
        name = info.get(b"name", b"").decode("utf-8", "replace")
        if b"files" in info:
            files = ["/".join(p.decode("utf-8", "replace") for p in f[b"path"]) for f in info[b"files"]]
            total = sum(f[b"length"] for f in info[b"files"])
        else:
            files = [name]
            total = info[b"length"]
        trackers = []
        if b"announce" in meta:
            trackers.append(meta[b"announce"].decode("utf-8", "replace"))
        for tier in meta.get(b"announce-list", []):
            for url in tier:
                url = url.decode("utf-8", "replace")
                if url not in trackers:
                    trackers.append(url)
        return cls(infohash, name, total, trackers, files)


# ---------------------------------------------------------------- scraping
def scrape_seeders(infohash: str, trackers: list[str], timeout: float = 5.0,
                   max_trackers: int = 4) -> int | None:
    """Best seeder count reported by up to `max_trackers` trackers, or None."""
    raw_hash = bytes.fromhex(infohash)
    best = None
    for url in trackers[:max_trackers]:
        try:
            if url.startswith(("http://", "https://")):
                seeds = _scrape_http(url, raw_hash, timeout)
            elif url.startswith("udp://"):
                seeds = _scrape_udp(url, raw_hash, timeout)
            else:
                continue
        except Exception:
            continue  # a dead tracker is normal; try the next one
        if seeds is not None:
            best = seeds if best is None else max(best, seeds)
    return best


def _scrape_http(announce_url: str, raw_hash: bytes, timeout: float) -> int | None:
    # BEP 48: the scrape URL replaces the last "/announce" with "/scrape".
    parsed = urllib.parse.urlsplit(announce_url)
    head, _, tail = parsed.path.rpartition("/")
    if not tail.startswith("announce"):
        return None
    path = f"{head}/scrape{tail[len('announce'):]}"
    query = parsed.query + ("&" if parsed.query else "") + "info_hash=" + urllib.parse.quote_from_bytes(raw_hash)
    url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))
    reply = bdecode(requests.get(url, timeout=timeout).content)
    stats = reply.get(b"files", {}).get(raw_hash)
    return None if stats is None else int(stats.get(b"complete", 0))


def _scrape_udp(announce_url: str, raw_hash: bytes, timeout: float) -> int | None:
    # BEP 15: connect, then scrape with the connection id.
    parsed = urllib.parse.urlsplit(announce_url)
    addr = (parsed.hostname, parsed.port or 80)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        tid = random.getrandbits(32)
        sock.sendto(struct.pack(">QII", 0x41727101980, 0, tid), addr)
        action, rtid, conn_id = struct.unpack(">IIQ", sock.recvfrom(2048)[0][:16])
        if action != 0 or rtid != tid:
            return None
        tid = random.getrandbits(32)
        sock.sendto(struct.pack(">QII", conn_id, 2, tid) + raw_hash, addr)
        reply = sock.recvfrom(2048)[0]
        action, rtid = struct.unpack(">II", reply[:8])
        if action != 2 or rtid != tid or len(reply) < 20:
            return None
        seeders, _completed, _leechers = struct.unpack(">III", reply[8:20])
        return seeders
