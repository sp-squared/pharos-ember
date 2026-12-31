import base64
import hashlib
import json

import pytest

import manifest
import peers
from kubo import Kubo
from statedb import StateDB
from test_allocator import setup
from test_publish import FakeKubo, NAME

A1 = "k51qzi5uqu5d" + "a" * 50
A2 = "k51qzi5uqu5d" + "b" * 50
V1 = "1" * 40
V2 = "2" * 64
CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"
NOW = 1_800_000_000


def doc(node=A1, items=None, kits=None, updated=NOW - 60, **extra):
    m = {"schema": manifest.SCHEMA, "node": node,
         "updated": updated if isinstance(updated, str) else
         manifest.time.strftime("%Y-%m-%dT%H:%M:%SZ", manifest.time.gmtime(updated)),
         "kits": kits or [], "items": items if items is not None else
         [{"ih": V1, "size": 10, "kind": "ia"}], **extra}
    return json.dumps(m).encode()


# ------------------------------------------------------------ peers.txt
def test_read_peers_file(tmp_path):
    f = tmp_path / "peers.txt"
    f.write_text(f"""# friends
friend-pc  {A1}
library    ipns://{A2.upper()}/   mirror   # trusted
dup        /ipns/{A1}
bad name   {A1}
nokey      k51short
weird      {A2}  sometimes
""")
    assert peers.read_peers(str(f)) == [peers.Peer("friend-pc", A1, "coverage"),
                                        peers.Peer("library", A2, "mirror")]
    assert peers.read_peers(str(tmp_path / "missing.txt")) == []


# ------------------------------------------------------------ manifest checks
def test_parse_keeps_only_checked_fields():
    items = [{"ih": V1, "size": 10, "kind": "kiwix", "keep": True, "cid": CID, "name": "x"},
             {"ih2": V2, "size": 5, "kind": "evil"},
             {"ih": "ZZ", "size": 1}, {"ih": "3" * 40, "size": -1}, {"ih": "4" * 40, "size": True},
             "junk"]
    kits = [{"kit": "alexandria-seed-v1", "magnet": f"magnet:?xt=urn:btih:{V1}", "cid": CID,
             "manifest_sha256": "f" * 64},
            {"kit": "../../etc", "magnet": "x"},
            {"kit": "k2", "magnet": "javascript:alert(1)", "cid": "../x", "manifest_sha256": "no"}]
    out = peers.parse(doc(items=items, kits=kits), A1, NOW)
    assert out["items"] == [
        {"ih": V1, "ih2": None, "size": 10, "kind": "kiwix", "keep": True, "cid": CID},
        {"ih": None, "ih2": V2, "size": 5, "kind": "torrent", "keep": False, "cid": None}]
    assert out["skipped"] == 4
    assert out["kits"] == [
        {"kit": "alexandria-seed-v1", "magnet": f"magnet:?xt=urn:btih:{V1}", "cid": CID,
         "manifest_sha256": "f" * 64},
        {"kit": "k2", "magnet": None, "cid": None, "manifest_sha256": None}]


@pytest.mark.parametrize("data, why", [
    (b"\xff\xfe", "not JSON"),
    (b"[1]", "not a JSON object"),
    (doc(schema="other"), "unknown schema"),
    (doc(node=A2), "another node"),
    (doc(updated=NOW + 3 * 86400), "future"),
    (doc(items={"a": 1}), "not a list"),
    (doc(items=[{"ih": V1, "size": 1}] * (peers.MAX_ITEMS + 1)), "too many"),
    (doc(updated="yesterday"), "UTC time"),
])
def test_parse_rejects(data, why):
    with pytest.raises(peers.BadManifest, match=why):
        peers.parse(data, A1, NOW)


def test_own_manifest_is_accepted_by_a_peer():
    built = manifest.build([{"hash": V1, "name": "a", "total_size": 7, "progress": 1,
                             "state": "stalledUP", "tags": ""}], {}, {}, "keep", NOW, node=A1)
    out = peers.parse(manifest.dumps(built).encode(), A1, NOW)
    assert [(i["ih"], i["size"]) for i in out["items"]] == [(V1, 7)]


# ------------------------------------------------------------ reading over Kubo
@pytest.fixture
def kubo():
    k = FakeKubo()
    yield k
    k.close()


def put(kubo, address, data):
    cid = "bafkrei" + base64.b32encode(hashlib.sha256(data).digest()).decode().lower()[:52]
    kubo.blobs[cid] = data
    kubo.records[address] = f"/ipfs/{cid}"
    return cid


def reader(kubo, clock, **kw):
    db = StateDB(":memory:", now=lambda: clock["t"])
    return peers.PeerReader(Kubo(kubo.url), db, lambda: clock["t"], **kw), db


def test_read_store_and_keep_last_good(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock)
    cid = put(kubo, A1, doc(kits=[{"kit": "k", "magnet": f"magnet:?xt=urn:btih:{V1}"}]))
    p = [peers.Peer("friend", A1, "mirror"), peers.Peer("gone", A2)]
    assert r.read_all(p) == {"ok": ["friend"], "failed": ["gone"]}
    row = db.get_peer(A1)
    assert row["cid"] == cid and row["items"] == 1 and row["bytes"] == 10 and row["trust"] == "mirror"
    assert json.loads(row["kits"])[0]["kit"] == "k"
    assert "not found" in db.get_peer(A2)["error"]
    # the peer goes offline: its last good manifest stays
    del kubo.records[A1]
    clock["t"] += 3600
    assert r.read_all(p)["failed"] == ["friend", "gone"]
    row = db.get_peer(A1)
    assert row["items"] == 1 and row["last_ok_at"] == NOW and row["error"]
    rows = db.db.execute("SELECT ih, size FROM peer_items WHERE address=?", (A1,)).fetchall()
    assert [tuple(x) for x in rows] == [(V1, 10)]


def test_unchanged_cid_is_not_fetched_again(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock)
    put(kubo, A1, doc())
    r.read_all([peers.Peer("friend", A1)])
    kubo.calls.clear()
    clock["t"] += 3600
    r.read_all([peers.Peer("friend", A1)])
    assert [c for c, _ in kubo.calls] == ["name/resolve"]
    assert db.get_peer(A1)["last_ok_at"] == NOW + 3600


def test_older_manifest_is_refused(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock)
    put(kubo, A1, doc(updated=NOW - 60))
    r.read_all([peers.Peer("friend", A1)])
    put(kubo, A1, doc(updated=NOW - 7200, items=[]))           # a replayed old record
    assert r.read_all([peers.Peer("friend", A1)])["failed"] == ["friend"]
    assert db.get_peer(A1)["items"] == 1


def test_oversized_manifest_is_refused(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock, max_bytes=100)
    put(kubo, A1, doc())
    assert r.read_all([peers.Peer("friend", A1)])["failed"] == ["friend"]
    assert "over 100 bytes" in db.get_peer(A1)["error"]


def test_removed_and_own_peers_are_dropped(kubo):
    clock = {"t": NOW}
    db = StateDB(":memory:", now=lambda: clock["t"])
    r = peers.PeerReader(Kubo(kubo.url), db, lambda: clock["t"], own_address=lambda: A2)
    put(kubo, A1, doc())
    put(kubo, A2, doc(node=A2))
    r.read_all([peers.Peer("friend", A1), peers.Peer("me", A2)])
    assert [p["name"] for p in db.peers()] == ["friend"]
    r.read_all([])
    assert db.peers() == [] and db.db.execute("SELECT COUNT(*) FROM peer_items").fetchone()[0] == 0


def test_cycle_reads_peers_and_counts_overlap(tmp_path, kubo):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 2}, max_storage=10 * 1024 ** 3, ipfs_api=kubo.url)
    alloc.run_once()
    ih = qb.by_name("a")["hash"]
    clock_now = alloc.now()
    put(kubo, A1, doc(items=[{"ih": ih, "size": 1024 ** 3}, {"ih": V1, "size": 5}],
                      updated=clock_now - 60))
    (tmp_path / "peers.txt").write_text(f"friend {A1}\n")
    alloc.cfg.peers_file = str(tmp_path / "peers.txt")
    alloc.run_once()
    assert alloc.db.get_peer(A1)["items"] == 2
    assert alloc.db.peer_overlap(A1) == 1                      # "a" is on this node too


def test_kubo_down_does_not_stop_the_cycle(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 2}, max_storage=10 * 1024 ** 3,
                      ipfs_api="http://127.0.0.1:9", peer_timeout=2)
    (tmp_path / "peers.txt").write_text(f"friend {A1}\n")
    alloc.cfg.peers_file = str(tmp_path / "peers.txt")
    assert alloc.run_once()["added"] == ["a"]
    assert "not reachable" in alloc.db.get_peer(A1)["error"]


# ------------------------------------------------------------ ranking by copies
def held_by(alloc, address, hashes, read_at):
    alloc.db.upsert_peer(address, name=address[-4:], trust="coverage", last_ok_at=read_at)
    alloc.db.replace_peer_items(address, [
        {"ih": h, "ih2": None, "size": 1, "kind": "torrent", "keep": False, "cid": None}
        for h in hashes])


def hash_of(alloc, name):
    from torrentmeta import TorrentInfo
    return TorrentInfo.from_bytes(alloc.http.files[f"https://open.example/{name}.torrent"]).infohash


A3 = "k51qzi5uqu5d" + "c" * 50
A4 = "k51qzi5uqu5d" + "d" * 50


def test_fewest_copies_on_other_nodes_first(tmp_path):
    alloc, qb = setup(tmp_path, {"everywhere": 1, "nowhere": 1, "once": 1, "rarest-swarm": 1},
                      {"everywhere": 5, "nowhere": 5, "once": 5, "rarest-swarm": 0},
                      max_storage=3 * 1024 ** 3)
    t = alloc.now()
    ev, once, rare = (hash_of(alloc, n) for n in ("everywhere", "once", "rarest-swarm"))
    held_by(alloc, A1, [ev, once, rare], t)
    held_by(alloc, A2, [ev, rare], t)
    held_by(alloc, A3, [ev], t)
    held_by(alloc, A4, [ev], t)
    # copies: nowhere 0, once 1, rarest-swarm 2, everywhere 4 (past the target of 3)
    assert alloc.run_once()["added"] == ["nowhere", "once", "rarest-swarm"]


def test_stale_peers_and_target_zero_are_ignored(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1, "b": 1}, {"a": 1, "b": 2}, max_storage=1 * 1024 ** 3)
    held_by(alloc, A1, [hash_of(alloc, "a")], alloc.now() - 8 * 86400)     # stale
    assert alloc.run_once()["added"] == ["a"]                               # seeders decide

    (tmp_path / "2").mkdir()
    alloc, qb = setup(tmp_path / "2", {"a": 1, "b": 1}, {"a": 1, "b": 2},
                      max_storage=1 * 1024 ** 3, target_copies=0)
    held_by(alloc, A1, [hash_of(alloc, "a")], alloc.now())
    assert alloc.run_once()["added"] == ["a"]


def test_pinned_still_first_and_peers_never_add(tmp_path):
    alloc, qb = setup(tmp_path, {"pinned": 1, "free": 1}, {"pinned": 9, "free": 9},
                      max_storage=10 * 1024 ** 3)
    with open(alloc.cfg.feeds_file) as fh:
        lines = fh.read().replace("https://open.example/pinned", "keep https://open.example/pinned")
    with open(alloc.cfg.feeds_file, "w") as fh:
        fh.write(lines)
    held_by(alloc, A1, [hash_of(alloc, "pinned"), "e" * 40], alloc.now())  # e*40: not in feeds
    assert alloc.run_once()["added"] == ["pinned", "free"]
    assert all(t["hash"] != "e" * 40 for t in qb.items.values())
