import hashlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from torrentmeta import bencode  # noqa: E402

GB = 1024 ** 3


def make_torrent(name: str, size: int, trackers=("udp://tracker.example:1337/announce",)) -> bytes:
    meta = {"announce": trackers[0], "announce-list": [[t] for t in trackers],
            "info": {"name": name, "length": size, "piece length": 4 * 1024 * 1024,
                     "pieces": hashlib.sha1(name.encode()).digest()}}
    return bencode(meta)
