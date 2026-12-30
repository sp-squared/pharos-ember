import hashlib
import socket
import struct
import threading

import torrentmeta
from conftest import make_torrent
from torrentmeta import TorrentInfo, bdecode, bencode, scrape_seeders


def test_bencode_round_trip():
    value = {b"a": [1, b"two", {b"x": 3}], b"b": b""}
    assert bdecode(bencode(value)) == value


def test_torrent_info_and_hash():
    data = make_torrent("wiki.zim", 123456, ("http://t1/announce", "udp://t2:80/announce"))
    info = TorrentInfo.from_bytes(data)
    expected = hashlib.sha1(bencode(bdecode(data)[b"info"])).hexdigest()
    assert info.infohash == expected
    assert info.name == "wiki.zim" and info.total_size == 123456
    assert info.trackers == ["http://t1/announce", "udp://t2:80/announce"]


def test_multi_file_size():
    meta = {"info": {"name": "set", "piece length": 16, "pieces": b"x" * 20,
                     "files": [{"length": 10, "path": ["a.txt"]}, {"length": 5, "path": ["d", "b.txt"]}]}}
    info = TorrentInfo.from_bytes(bencode(meta))
    assert info.total_size == 15 and info.files == ["a.txt", "d/b.txt"]


def test_http_scrape(monkeypatch):
    raw = bytes.fromhex("aa" * 20)
    seen = {}

    class Resp:
        content = bencode({"files": {raw: {"complete": 7, "incomplete": 1, "downloaded": 99}}})

    def fake_get(url, timeout):
        seen["url"] = url
        return Resp()

    monkeypatch.setattr(torrentmeta.requests, "get", fake_get)
    assert scrape_seeders("aa" * 20, ["http://tracker.example/announce?k=1"]) == 7
    assert seen["url"].startswith("http://tracker.example/scrape?k=1&info_hash=%AA")


def test_udp_scrape_against_local_tracker():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    def tracker():
        data, addr = sock.recvfrom(2048)
        _pid, action, tid = struct.unpack(">QII", data)
        sock.sendto(struct.pack(">IIQ", 0, tid, 1234), addr)
        data, addr = sock.recvfrom(2048)
        conn, action, tid = struct.unpack(">QII", data[:16])
        assert conn == 1234 and action == 2
        sock.sendto(struct.pack(">IIIII", 2, tid, 3, 50, 2), addr)

    t = threading.Thread(target=tracker, daemon=True)
    t.start()
    assert scrape_seeders("bb" * 20, [f"udp://127.0.0.1:{port}/announce"], timeout=2) == 3
    sock.close()


def test_dead_trackers_give_none():
    assert scrape_seeders("cc" * 20, ["udp://127.0.0.1:9/announce", "wss://x"], timeout=0.3) is None
