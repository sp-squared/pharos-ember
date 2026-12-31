import base64
import hashlib
import json
import os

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
    items = [{"ih": V1, "size": 10, "kind": "kiwix", "keep": True, "cid": CID},
             {"ih2": V2, "size": 5},
             {"ih": V1, "size": 10},                                   # listed twice
             {"ih": "3" * 40, "size": 1, "name": "x"},                 # field we never write
             {"ih": "4" * 40, "size": 1, "kind": "evil"},
             {"ih": "ZZ", "ih2": "5" * 64, "size": 1},                 # one bad hash spoils it
             {"ih": "6" * 40, "size": -1}, {"ih": "7" * 40, "size": True},
             {"ih": "8" * 40, "size": 1, "keep": "yes"}, "junk"]
    kits = [{"kit": "alexandria-seed-v1", "magnet": f"magnet:?xt=urn:btih:{V1}", "cid": CID,
             "manifest_sha256": "f" * 64},
            {"kit": "unpinned", "magnet": f"magnet:?xt=urn:btih:{V1}", "cid": None,
             "manifest_sha256": None},
            {"kit": "../../etc", "magnet": "x"},
            {"kit": "k2", "magnet": "javascript:alert(1)"}]
    out = peers.parse(doc(items=items, kits=kits), A1, NOW)
    assert out["items"] == [
        {"ih": V1, "ih2": None, "size": 10, "kind": "kiwix", "keep": True, "cid": CID},
        {"ih": None, "ih2": V2, "size": 5, "kind": "torrent", "keep": False, "cid": None}]
    assert out["skipped"] == 10
    assert [k["kit"] for k in out["kits"]] == ["alexandria-seed-v1", "unpinned"]


def test_too_many_bad_entries_refuse_the_whole_manifest():
    good = [{"ih": f"{n:040x}", "size": 1} for n in range(500)]
    bad = [{"ih": "x", "size": 1}] * (peers.MAX_BAD + 1)
    with pytest.raises(peers.BadManifest, match="malformed"):
        peers.parse(doc(items=good + bad), A1, NOW)
    # 1% of a long list may be bad
    good = [{"ih": f"{n:040x}", "size": 1} for n in range(3000)]
    assert peers.parse(doc(items=good + bad), A1, NOW)["skipped"] == peers.MAX_BAD + 1


def test_deep_nesting_is_refused_not_crashing():
    data = b'{"schema":"' + manifest.SCHEMA.encode() + b'","items":' + b"[" * 200_000 + b"]" * 200_000 + b"}"
    with pytest.raises(peers.BadManifest, match="nested too deep"):
        peers.parse(data, A1, NOW)


@pytest.mark.parametrize("data, why", [
    (b"\xff\xfe", "not JSON"),
    (b"[1]", "not a JSON object"),
    (doc(schema="other"), "unknown schema"),
    (doc(node=A2), "another node"),
    (doc(node=None), "names no node"),
    (doc(extra_field=1), "unknown field"),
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
    assert r.read_all(p) == {"ok": ["friend"], "failed": ["gone"], "waiting": [], "found": []}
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
    clock["t"] += 3600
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


# ------------------------------------------------------------ mirror peers
def mirror(alloc, address, items, trust="mirror", kits=None, read_at=None):
    # list it in peers.txt too, or the next cycle forgets it; Kubo isn't running
    # in these tests, so the stored list is kept as the last good one
    peers_file = os.path.join(os.path.dirname(alloc.cfg.feeds_file), "peers.txt")
    with open(peers_file, "a") as fh:
        fh.write(f"p-{address[-2:]} {address} {trust}\n")
    alloc.cfg.peers_file, alloc.cfg.ipfs_api = peers_file, "http://127.0.0.1:9"
    alloc.peer_reader.kubo = Kubo("http://127.0.0.1:9", timeout=2)
    alloc.db.upsert_peer(address, name=f"p-{address[-2:]}", trust=trust,
                         last_ok_at=alloc.now() if read_at is None else read_at,
                         kits=json.dumps(kits or []))
    alloc.db.replace_peer_items(address, [
        {"ih": h, "ih2": None, "size": size, "kind": kind, "keep": False, "cid": None}
        for h, size, kind in items])


def test_mirror_peer_adds_capped_works_coverage_never(tmp_path):
    GiB = 1024 ** 3
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 3}, max_storage=20 * GiB,
                      peer_import_gb=3, peer_import_per_cycle=2)
    mirror(alloc, A1, [("a" * 40, 1 * GiB, "ia"), ("b" * 40, 1 * GiB, "ia"),
                       ("c" * 40, 1 * GiB, "ia"), ("d" * 40, 5 * GiB, "ia")])
    mirror(alloc, A2, [("9" * 40, 1 * GiB, "ia")], trust="coverage")
    added = alloc.run_once()["added"]
    assert added[0] == "own"                                  # own feeds (0 copies) first
    imported = [t for t in qb.items.values() if t["hash"] != qb.by_name("own")["hash"]]
    assert len(imported) == 2                                 # per-cycle cap
    assert "9" * 40 not in qb.items                           # coverage peers never add
    rows = [alloc.db.get(t["hash"]) for t in imported]
    assert all(r["source"] == f"peer:p-{A1[-2:]}" for r in rows)
    alloc.run_once()
    # 3 GiB cap: the third 1 GiB fits, the 5 GiB one never does
    assert {"a" * 40, "b" * 40, "c" * 40} <= set(qb.items) and "d" * 40 not in qb.items


def test_mirror_cap_zero_and_stale_mirror_add_nothing(tmp_path):
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 3}, max_storage=20 * 1024 ** 3,
                      peer_import_gb=0)
    mirror(alloc, A1, [("a" * 40, 1024, "ia")])
    assert alloc.run_once()["added"] == ["own"]
    (tmp_path / "2").mkdir()
    alloc, qb = setup(tmp_path / "2", {"own": 1}, {"own": 3}, max_storage=20 * 1024 ** 3)
    mirror(alloc, A1, [("a" * 40, 1024, "ia")], read_at=alloc.now() - 8 * 86400)
    assert alloc.run_once()["added"] == ["own"]


def test_removed_import_is_not_added_again(tmp_path):
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 3}, max_storage=20 * 1024 ** 3)
    mirror(alloc, A1, [("a" * 40, 1024, "ia")])
    alloc.run_once()
    qb.delete(["a" * 40])                                     # you removed it by hand
    alloc.run_once()
    assert "a" * 40 not in qb.items


def kit_folder(base, files):
    import hashlib as h
    base.mkdir(parents=True)
    lines = []
    for name, data in sorted(files.items()):
        (base / name).write_bytes(data)
        lines.append(f"{h.sha256(data).hexdigest()}  {name}")
    (base / "MANIFEST.sha256").write_text("\n".join(lines) + "\n")
    return h.sha256((base / "MANIFEST.sha256").read_bytes()).hexdigest()


def test_verify_kit(tmp_path):
    import app
    sha = kit_folder(tmp_path / "kit", {"01-a.epub": b"aaa", "02-b.pdf": b"bbb"})
    assert app.verify_kit(str(tmp_path / "kit"), sha) is None
    assert "differs" in app.verify_kit(str(tmp_path / "kit"), "0" * 64)
    (tmp_path / "kit" / "02-b.pdf").write_bytes(b"evil")
    assert "02-b.pdf doesn't match" == app.verify_kit(str(tmp_path / "kit"), None)
    (tmp_path / "kit" / "MANIFEST.sha256").write_text(f"{'0' * 64}  ../../etc/passwd\n")
    assert "bad manifest line" in app.verify_kit(str(tmp_path / "kit"), None)
    assert app.verify_kit(str(tmp_path / "none"), None) == "no MANIFEST.sha256"


def test_verify_kit_with_subfolders(tmp_path):
    """Kits made with `seedkit.py pack` list files in subfolders."""
    import hashlib as h
    import app
    kit = tmp_path / "packed"
    (kit / "maps" / "1801").mkdir(parents=True)
    (kit / "maps" / "1801" / "county.pdf").write_bytes(b"map")
    (kit / "readme.txt").write_bytes(b"hi")
    (kit / "MANIFEST.sha256").write_text(
        f"{h.sha256(b'map').hexdigest()}  maps/1801/county.pdf\n{h.sha256(b'hi').hexdigest()}  readme.txt\n")
    assert app.verify_kit(str(kit), None) is None
    (kit / "maps" / "1801" / "county.pdf").write_bytes(b"changed")
    assert app.verify_kit(str(kit), None) == "maps/1801/county.pdf doesn't match"
    for bad in ("maps/../../x", "/etc/passwd", "maps//x", "./readme.txt", "maps\\x"):
        (kit / "MANIFEST.sha256").write_text(f"{'0' * 64}  {bad}\n")
        assert "bad manifest line" in app.verify_kit(str(kit), None), bad


def test_kit_from_mirror_is_checked_and_stopped_if_wrong(tmp_path):
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 3}, max_storage=20 * 1024 ** 3)
    good, bad = "e" * 40, "f" * 40
    good_sha = kit_folder(tmp_path / "dl" / "complete" / "kit-good", {"a.epub": b"a"})
    kit_folder(tmp_path / "dl" / "complete" / "kit-bad", {"a.epub": b"a"})
    kits = [{"kit": "kit-good", "magnet": f"magnet:?xt=urn:btih:{good}", "manifest_sha256": good_sha},
            {"kit": "kit-bad", "magnet": f"magnet:?xt=urn:btih:{bad}", "manifest_sha256": "1" * 64}]
    mirror(alloc, A1, [(good, 1024, "kit"), (bad, 1024, "kit")], kits=kits)
    alloc.run_once()
    for h, name in ((good, "kit-good"), (bad, "kit-bad")):
        assert qb.items[h]["name"] == "magnet" and alloc.db.get(h)["source"].startswith("peer:")
        qb.items[h]["name"] = name                            # metadata arrived
        qb.items[h]["total_size"] = 1024
        qb.finish(name, swarm_seeds=1)
    summary = alloc.run_once()
    assert summary["kits_failed"] == ["kit-bad"]
    assert qb.items[bad]["state"].startswith("stopped")
    assert alloc.db.get(bad)["hold"] == "kit check failed"
    assert not qb.items[good]["state"].startswith("stopped")
    assert alloc.run_once()["restarted"] == []                # a failed kit isn't restarted


# ------------------------------------------------------------ limits on reading peers
def test_resolve_is_one_step_and_must_reach_a_cid(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock)
    kubo.records[A1] = f"/ipns/{A2}"                 # points to another node's name
    put(kubo, A2, doc(node=A2))
    assert r.read_all([peers.Peer("friend", A1)])["failed"] == ["friend"]
    assert "not a CID" in db.get_peer(A1)["error"]
    assert ("name/resolve", {"arg": f"/ipns/{A1}", "recursive": "false", "nocache": "true"}) \
        in kubo.calls


def test_reads_per_cycle_and_interval(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock, max_reads=2, interval=3600)
    listed = []
    for n, a in enumerate((A1, A2, A3, A4)):
        put(kubo, a, doc(node=a))
        listed.append(peers.Peer(f"p{n}", a))
    first = r.read_all(listed)
    assert first["ok"] == ["p0", "p1"] and first["waiting"] == ["p2", "p3"]
    clock["t"] += 60                                  # next cycle: the two not read yet go first
    second = r.read_all(listed)
    assert second["ok"] == ["p2", "p3"] and second["waiting"] == ["p0", "p1"]
    clock["t"] += 60                                  # nobody is due again yet
    assert r.read_all(listed)["ok"] == []
    clock["t"] += 3600
    assert r.read_all(listed)["ok"] == ["p0", "p1"]


def test_failing_peer_backs_off(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock, interval=3600)
    gone = [peers.Peer("gone", A1)]
    tries = []
    for _ in range(12):                               # 12 hourly cycles
        if r.read_all(gone)["failed"]:
            tries.append((clock["t"] - NOW) // 3600)
        clock["t"] += 3600
    assert tries == [0, 1, 3, 7]                      # waits 1, 2, 4 hours...
    assert db.get_peer(A1)["fails"] == 4
    assert r.wait({"fails": 40}) == peers.MAX_BACKOFF  # ...never more than a day
    put(kubo, A1, doc())                              # back online: back to normal
    clock["t"] = NOW + 7 * 3600 + peers.MAX_BACKOFF
    assert r.read_all(gone)["ok"] == ["gone"] and db.get_peer(A1)["fails"] == 0


def test_total_items_cap_keeps_last_good(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock, max_total_items=3)
    put(kubo, A1, doc(items=[{"ih": f"{n:040x}", "size": 1} for n in range(2)]))
    put(kubo, A2, doc(node=A2, items=[{"ih": f"{n:040x}", "size": 1} for n in range(5, 7)]))
    out = r.read_all([peers.Peer("a", A1), peers.Peer("b", A2)])
    assert out["ok"] == ["a"] and out["failed"] == ["b"]
    assert "PEER_MAX_TOTAL_ITEMS" in db.get_peer(A2)["error"]
    assert db.peer_item_count() == 2
    # a's own new, longer list counts against the others only
    put(kubo, A1, doc(items=[{"ih": f"{n:040x}", "size": 1} for n in range(3)]))
    clock["t"] += 4 * 3600
    assert r.read_all([peers.Peer("a", A1)])["ok"] == ["a"] and db.peer_item_count() == 3


def test_old_database_gets_the_fails_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE peers (address TEXT PRIMARY KEY, name TEXT, trust TEXT, "
                      "cid TEXT, updated REAL, items INTEGER, bytes INTEGER, kits TEXT, "
                      "last_ok_at REAL, last_try_at REAL, error TEXT);"
                      f"INSERT INTO peers(address, name) VALUES('{A1}', 'friend');")
    old.commit()
    old.close()
    db = StateDB(str(path))
    assert db.get_peer(A1)["fails"] == 0
    db.close()
    assert StateDB(str(path)).get_peer(A1)["name"] == "friend"     # opening again is fine
