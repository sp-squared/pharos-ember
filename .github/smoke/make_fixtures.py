#!/usr/bin/env python3
"""Make the tiny test files for the end-to-end smoke test (.github/smoke/run.sh).

    python3 .github/smoke/make_fixtures.py OUT_DIR BASE_URL

Writes into OUT_DIR:
    www/smoke-book-a.zim            a real (tiny) ZIM, served by the fixtures container
    www/smoke-book-a.zim.torrent    a .torrent for it, with no tracker and a web seed
                                    (BEP 19) at BASE_URL/smoke-book-a.zim, so qBittorrent
                                    downloads it over HTTP inside the Compose network
    extra/smoke-book-b.zim          a second ZIM, copied in later to make the reader reload
    feeds.txt                       empty for now; run.sh adds the torrent's line
                                    (info.json "feed_line") once the reader is up
    sources.txt                     an empty catalog for torznab (no outside fetches)
    info.json                       what the checks expect (infohash, size, titles)

Needs libzim (the version in controller/requirements.txt).
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import sys
import zlib

from libzim.writer import Creator, Hint, Item, StringProvider

PIECE = 16 * 1024
BOOKS = {
    "a": ("smoke-book-a.zim", "Pharos Ember smoke test A", "smoke_test_a"),
    "b": ("smoke-book-b.zim", "Pharos Ember smoke test B", "smoke_test_b"),
}


def png_48() -> bytes:
    """A plain 48x48 PNG, for the ZIM's required illustration."""
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + b"\x20\x60\xa0" * 48 for _ in range(48))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 48, 48, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class Page(Item):
    def __init__(self, path: str, title: str, html: str):
        super().__init__()
        self.path, self.title, self.html = path, title, html

    def get_path(self):
        return self.path

    def get_title(self):
        return self.title

    def get_mimetype(self):
        return "text/html"

    def get_contentprovider(self):
        return StringProvider(self.html)

    def get_hints(self):
        return {Hint.FRONT_ARTICLE: True}


def make_zim(path: str, title: str, name: str) -> None:
    html = (f"<html><head><title>{title}</title></head><body><h1>{title}</h1>"
            "<p>A tiny book made by the Pharos Ember smoke test.</p></body></html>")
    # full-text index on, so the smoke test can search inside the books
    with Creator(path).config_indexing(True, "eng") as zim:
        zim.set_mainpath("home")
        zim.add_item(Page("home", title, html))
        for key, value in (("Name", name), ("Title", title), ("Language", "eng"),
                           ("Creator", "Pharos Ember"), ("Publisher", "Pharos Ember"),
                           ("Date", "2026-01-01"), ("Description", "Smoke test book"),
                           ("Tags", "_category:other")):
            zim.add_metadata(key, value)
        zim.add_illustration(png_48(), 48)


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
    raise TypeError(type(value))


def make_torrent(path: str, web_seed: str) -> tuple[bytes, str]:
    with open(path, "rb") as fh:
        data = fh.read()
    pieces = b"".join(hashlib.sha1(data[i:i + PIECE]).digest()
                      for i in range(0, len(data), PIECE))
    info = {"name": os.path.basename(path), "length": len(data),
            "piece length": PIECE, "pieces": pieces}
    meta = {"info": info, "url-list": [web_seed], "created by": "pharos-ember smoke test"}
    return bencode(meta), hashlib.sha1(bencode(info)).hexdigest()


def sha256(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def main(out: str, base_url: str) -> int:
    base_url = base_url.rstrip("/")
    www, extra = os.path.join(out, "www"), os.path.join(out, "extra")
    os.makedirs(www, exist_ok=True)
    os.makedirs(extra, exist_ok=True)

    file_a, title_a, name_a = BOOKS["a"]
    file_b, title_b, name_b = BOOKS["b"]
    zim_a, zim_b = os.path.join(www, file_a), os.path.join(extra, file_b)
    make_zim(zim_a, title_a, name_a)
    make_zim(zim_b, title_b, name_b)

    torrent, infohash = make_torrent(zim_a, f"{base_url}/{file_a}")
    torrent_name = file_a + ".torrent"
    with open(os.path.join(www, torrent_name), "wb") as fh:
        fh.write(torrent)
    with open(os.path.join(out, "feeds.txt"), "w", encoding="utf-8") as fh:
        fh.write("# smoke test only; run.sh appends the torrent's URL\n")
    with open(os.path.join(out, "sources.txt"), "w", encoding="utf-8") as fh:
        fh.write("# smoke test: no catalog sources, so nothing is fetched from outside\n")

    info = {"infohash": infohash, "feed_line": f"{base_url}/{torrent_name}",
            "file": file_a, "size": os.path.getsize(zim_a), "sha256": sha256(zim_a),
            "title": title_a,
            "second_file": file_b, "second_title": title_b}
    with open(os.path.join(out, "info.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
