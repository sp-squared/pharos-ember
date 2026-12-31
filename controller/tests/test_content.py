"""Content dedup: the same files under another infohash are not fetched twice."""
import hashlib

import content
from conftest import GB
from statedb import StateDB
from test_allocator import setup, names
from torrentmeta import TorrentInfo, bencode

MiB = 1024 * 1024
PLEN = 4 * MiB


def pieces_for(tag: bytes, n: int) -> bytes:
    return b"".join(hashlib.sha1(tag + b"%d" % i).digest() for i in range(n))


def single(name, length, tag=b"zim", plen=PLEN, trackers=("udp://a.example:1/announce",)):
    n = -(-length // plen)
    return bencode({"announce": trackers[0], "info": {
        "name": name, "length": length, "piece length": plen, "pieces": pieces_for(tag, n)}})


def multi(name, files, pieces, plen=PLEN):
    """files: [(path, length, is_pad)]"""
    fl = []
    for path, length, pad in files:
        f = {"path": [p for p in path.split("/")], "length": length}
        if pad:
            f["attr"] = "p"
        fl.append(f)
    return bencode({"announce": "udp://b.example:1/announce", "info": {
        "name": name, "files": fl, "piece length": plen, "pieces": pieces}})


# ------------------------------------------------------------ keys
def test_single_file_keys_ignore_name_and_trackers():
    a = content.from_torrent(single("wikipedia_x.zim", 10 * MiB))
    b = content.from_torrent(single("copy-of-wikipedia_x.zim", 10 * MiB,
                                    trackers=("http://other.example/announce",)))
    assert a == b and a["ih2"] is None
    [(n, keys)] = a["files"]
    assert n == 10 * MiB and keys[0].startswith("v1file:")
    # other bytes, another length or another piece size: another key
    assert content.from_torrent(single("x", 10 * MiB, tag=b"other")) != a
    assert content.from_torrent(single("x", 10 * MiB - 1)) != a
    assert content.from_torrent(single("x", 10 * MiB, plen=2 * MiB)) != a


def test_multi_file_keys_only_for_files_on_their_own_pieces():
    # zim: pieces 0-2 (12 MiB, aligned), then a pad, then meta.xml (aligned
    # start, last file); then a torrent where the zim shares a piece with a README
    p = pieces_for(b"t", 4)
    padded = content.from_torrent(multi("item", [("a.zim", 10 * MiB, False),
                                                 (".pad/2097152", 2 * MiB, True),
                                                 ("meta.xml", 3 * MiB, False)], p))
    assert [n for n, _ in padded["files"]] == [10 * MiB, 3 * MiB]           # pads left out
    assert all(keys for _, keys in padded["files"])
    unaligned = content.from_torrent(multi("item", [("README", 1000, False),
                                                    ("a.zim", 10 * MiB, False)], pieces_for(b"u", 3)))
    assert unaligned["files"][1][1] == []                                    # no key: no match
    # the zim in the padded torrent matches the zim alone, when the pieces agree
    alone = content.from_torrent(bencode({"info": {"name": "a.zim", "length": 10 * MiB,
                                                   "piece length": PLEN, "pieces": p[:60]}}))
    assert alone["files"][0][1] == padded["files"][0][1]


def test_v2_and_hybrid_keys():
    root = hashlib.sha256(b"zim").digest()
    tree = {"a.zim": {"": {"length": 10 * MiB, "pieces root": root}},
            "small.txt": {"": {"length": 10, "pieces root": hashlib.sha256(b"s").digest()}}}
    v2 = content.from_torrent(bencode({"info": {"name": "x", "meta version": 2,
                                                "piece length": PLEN, "file tree": tree}}))
    assert v2["ih2"] and ("v2file:" + root.hex()) in v2["files"][0][1]
    hybrid = content.from_torrent(bencode({"info": {
        "name": "x", "meta version": 2, "piece length": PLEN, "file tree": tree,
        "files": [{"path": ["a.zim"], "length": 10 * MiB},
                  {"path": [".pad", "x"], "length": 2 * MiB, "attr": "p"},
                  {"path": ["small.txt"], "length": 10}],
        "pieces": pieces_for(b"h", 4)}}))
    assert ("v2file:" + root.hex()) in hybrid["files"][0][1]
    assert any(k.startswith("v1file:") for k in hybrid["files"][0][1])
    keys = content.keys_for(hybrid)
    assert ("btmh:" + hybrid["ih2"], 0) in keys
    assert all(n >= content.MIN_FILE for k, n in keys if not k.startswith("btmh:"))  # no small.txt


def test_duplicate_of_needs_every_big_file():
    db = StateDB(":memory:")
    held = single("held.zim", 10 * MiB)
    ih = TorrentInfo.from_bytes(held).infohash
    db.set_status(ih, "seeding", name="held.zim")
    db.set_content(ih, content.keys_for(content.from_torrent(held)))
    same = content.from_torrent(single("renamed.zim", 10 * MiB))
    assert content.duplicate_of(db, "f" * 40, same) == ih
    assert content.duplicate_of(db, ih, same) is None                 # not a duplicate of itself
    # the held zim plus a second big file: the second file is new, so add it
    both = content.from_torrent(multi("pair", [("a.zim", 10 * MiB, False),
                                               (".pad/x", 2 * MiB, True),
                                               ("b.zim", 8 * MiB, False)],
                                      pieces_for(b"zim", 3) + pieces_for(b"b", 2)))
    assert content.duplicate_of(db, "f" * 40, both) is None
    # a removed torrent doesn't count as held
    db.set_status(ih, "removed", removed_reason="by hand")
    assert content.duplicate_of(db, "f" * 40, same) is None
    # CIDs and v2 hashes identify the whole torrent
    db.set_status(ih, "seeding")
    db.add_content(ih, "cid:bafykit")
    assert content.duplicate_of(db, "e" * 40, None, ["cid:bafykit"]) == ih
    assert content.duplicate_of(db, "e" * 40, None, ["cid:other"]) is None


# ------------------------------------------------------------ in the controller
def test_same_zim_from_two_feeds_is_fetched_once(tmp_path):
    alloc, qb = setup(tmp_path, {"other": 1}, {"other": 3}, max_storage=10 * GB)
    a = single("wikipedia_en_x.zim", 10 * MiB, trackers=("udp://kiwix.example:1/announce",))
    b = single("wikipedia_en_x (mirror).zim", 10 * MiB, trackers=("udp://ia.example:1/announce",))
    assert TorrentInfo.from_bytes(a).infohash != TorrentInfo.from_bytes(b).infohash
    for n, data in (("kiwix", a), ("mirror", b)):
        alloc.http.files[f"https://{n}.example/x.torrent"] = data
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write("https://kiwix.example/x.torrent\nhttps://mirror.example/x.torrent\n")
    summary = alloc.run_once()
    assert len([x for x in summary["added"] if x.startswith("wikipedia")]) == 1
    assert len(summary["duplicates"]) == 1
    dup = [e for e in alloc.db.events(50) if e["event"] == "duplicate"]
    assert len(dup) == 1 and "same files as" in dup[0]["detail"]
    alloc.run_once()
    assert len([e for e in alloc.db.events(100) if e["event"] == "duplicate"]) == 1   # logged once
    assert len([n for n in names(qb) if n.startswith("wikipedia")]) == 1


def test_dedup_off_fetches_both(tmp_path):
    alloc, qb = setup(tmp_path, {"other": 1}, {"other": 3}, max_storage=10 * GB, dedup=False)
    for n, data in (("kiwix", single("a.zim", 10 * MiB)), ("mirror", single("b.zim", 10 * MiB))):
        alloc.http.files[f"https://{n}.example/x.torrent"] = data
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write("https://kiwix.example/x.torrent\nhttps://mirror.example/x.torrent\n")
    assert {"a.zim", "b.zim"} <= set(alloc.run_once()["added"])


def test_same_infohash_on_two_feed_lines_is_one_candidate(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 3}, max_storage=10 * GB)
    data = alloc.http.files["https://open.example/a.torrent"]
    alloc.http.files["https://mirror.example/a.torrent"] = data
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write("keep https://mirror.example/a.torrent\n")
    cands = alloc.ranked_candidates(set())
    assert [c["name"] for c in cands] == ["a"] and cands[0]["keep"] is True
    assert alloc.run_once()["added"] == ["a"]
    assert alloc.db.get(cands[0]["infohash"])["keep"] == 1


def test_magnet_is_indexed_from_qbittorrent_export(tmp_path):
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 3}, max_storage=10 * GB)
    zim = single("a.zim", 10 * MiB)
    ih = TorrentInfo.from_bytes(zim).infohash
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write(f"magnet:?xt=urn:btih:{ih}&dn=a.zim\n")
    exports = []

    def export(h):
        exports.append(h)
        return zim
    qb.export = export
    alloc.run_once()
    t = qb.items[ih]
    t.update(name="a.zim", total_size=10 * MiB, size=10 * MiB, state="downloading")   # metadata in
    alloc.run_once()
    assert exports == [ih] and alloc.db.has_content(ih)
    alloc.run_once()
    assert exports == [ih]                                             # cached, not exported again
    # the same zim in another torrent from a feed is now a duplicate
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write("https://kiwix.example/x.torrent\n")
    alloc.http.files["https://kiwix.example/x.torrent"] = single("a-copy.zim", 10 * MiB)
    assert alloc.run_once()["duplicates"] == ["a-copy.zim"]


def test_failed_export_waits_before_retrying(tmp_path):
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 3}, max_storage=10 * GB)
    ih = "a" * 40
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write(f"magnet:?xt=urn:btih:{ih}&dn=x\n")
    calls = []

    def export(h):
        calls.append(h)
        raise RuntimeError("HTTP 404")
    qb.export = export
    alloc.run_once()
    qb.items[ih].update(total_size=5 * MiB, size=5 * MiB, state="downloading")
    alloc.run_once()
    alloc.run_once()
    assert calls == [ih]


def test_old_database_gets_the_new_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE peers (address TEXT PRIMARY KEY, name TEXT, trust TEXT, cid TEXT, "
               "updated REAL, items INTEGER, bytes INTEGER, kits TEXT, last_ok_at REAL, "
               "last_try_at REAL, error TEXT)")
    db.execute("INSERT INTO peers(address, name) VALUES('k51x', 'old')")
    db.commit()
    db.close()
    s = StateDB(str(path))
    cols = {r[1] for r in s.db.execute("PRAGMA table_info(peers)")}
    assert {"depth", "via", "gossip"} <= cols
    assert s.get_peer("k51x")["name"] == "old"
    StateDB(str(path))                                                # opening again is fine
