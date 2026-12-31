"""Friends of friends: sharing peers.txt addresses and reading the peers they share."""
import json

import pytest

import manifest
import peers
from conftest import GB
from kubo import Kubo
from statedb import StateDB
from test_allocator import setup
from test_peers import NOW, doc, put
from test_publish import FakeKubo


def addr(c: str) -> str:
    return "k51qzi5uqu5d" + c * 50


A, B, C, D, E = (addr(c) for c in "abcde")


@pytest.fixture
def kubo():
    k = FakeKubo()
    yield k
    k.close()


def shares(*addresses):
    return [{"address": a} for a in addresses]


def reader(kubo, clock, own=None):
    db = StateDB(":memory:", now=lambda: clock["t"])
    return peers.PeerReader(Kubo(kubo.url), db, lambda: clock["t"], own_address=lambda: own), db


# ------------------------------------------------------------ peers.txt
def test_private_flag_and_trust_in_any_order(tmp_path):
    f = tmp_path / "peers.txt"
    f.write_text(f"one {A} mirror private\ntwo {B} private\nthree {C} private mirror\n"
                 f"bad {D} private private\nworse {E} mirror coverage\n")
    assert peers.read_peers(str(f)) == [peers.Peer("one", A, "mirror", True),
                                        peers.Peer("two", B, "coverage", True),
                                        peers.Peer("three", C, "mirror", True)]


# ------------------------------------------------------------ sharing
def test_manifest_shares_addresses_only_when_asked():
    t = [{"hash": "1" * 40, "name": "a", "total_size": 7, "progress": 1, "state": "stalledUP",
          "tags": ""}]
    plain = manifest.build(t, {}, {}, "keep", NOW, node=A)
    assert "peers" not in plain
    shared = manifest.build(t, {}, {}, "keep", NOW, node=A, peers=[C, B, B, A])
    assert shared["peers"] == shares(B, C)                     # sorted, no repeats, not itself
    out = peers.parse(manifest.dumps(shared).encode(), A, NOW)
    assert out["peers"] == [B, C]
    # a node running the earlier version reads the same manifest fine (it ignores `peers`)
    assert len(out["items"]) == 1


def test_parse_checks_shared_peers():
    out = peers.parse(doc(peers=shares(B, "not-an-address", B, A) + ["junk", {"address": 5}]),
                      A, NOW)
    assert out["peers"] == [B]
    with pytest.raises(peers.BadManifest, match="too many peers"):
        peers.parse(doc(peers=shares(*[B] * (peers.MAX_SHARED_PEERS + 1))), A, NOW)
    with pytest.raises(peers.BadManifest, match="not a list"):
        peers.parse(doc(peers={"a": 1}), A, NOW)


def test_controller_shares_live_listed_non_private_peers(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 2}, max_storage=10 * GB, gossip_share=True)
    (tmp_path / "peers.txt").write_text(f"friend {A}\nsecret {B} private\nstale {C}\nnew {D}\n")
    alloc.cfg.peers_file = str(tmp_path / "peers.txt")
    now = alloc.now()
    for a, at in ((A, now), (B, now), (C, now - 8 * 86400), (E, now)):     # E: found, not listed
        alloc.db.upsert_peer(a, name=a[-3:], trust="coverage", last_ok_at=at)
    assert alloc.shared_peers() == [A]
    alloc.cfg.gossip_share = False
    assert alloc.shared_peers() is None


# ------------------------------------------------------------ reading friends of friends
def test_found_peers_are_read_and_depth_capped(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock, own=E)
    put(kubo, A, doc(node=A, peers=shares(B, E)))              # E is this node: skipped
    put(kubo, B, doc(node=B, peers=shares(C)))
    put(kubo, C, doc(node=C, peers=shares(D)))
    put(kubo, D, doc(node=D))
    listed = [peers.Peer("friend", A, "mirror")]
    res = r.read_all(listed, peers.Gossip(depth=1, since=NOW - 86400))
    assert res["found"] == [f"friend+{B[-6:]}"] and res["failed"] == []
    row = db.get_peer(B)
    assert row["trust"] == "coverage" and row["depth"] == 2 and row["via"] == "friend"
    assert db.get_peer(C) is None                              # 2 hops: past depth 1
    res = r.read_all(listed, peers.Gossip(depth=2, since=NOW - 86400))
    assert len(res["found"]) == 2 and db.get_peer(C)["depth"] == 3 and db.get_peer(D) is None
    # gossip off again: found peers are forgotten, with what they listed
    r.read_all(listed)
    assert [p["address"] for p in db.peers()] == [A]
    assert db.db.execute("SELECT COUNT(*) FROM peer_items WHERE address != ?", (A,)).fetchone()[0] == 0


def test_found_peers_never_mirror_and_hand_listed_trust_wins(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock)
    put(kubo, A, doc(node=A, peers=shares(B, C)))
    put(kubo, B, doc(node=B))
    put(kubo, C, doc(node=C))
    listed = [peers.Peer("friend", A), peers.Peer("library", C, "mirror")]
    r.read_all(listed, peers.Gossip(since=NOW - 86400))
    assert db.get_peer(B)["trust"] == "coverage"
    assert db.get_peer(C)["trust"] == "mirror" and db.get_peer(C)["depth"] == 1


def test_found_peer_limits(kubo):
    clock = {"t": NOW}
    r, db = reader(kubo, clock)
    many = [addr(c) for c in "fghijklmnop"]
    put(kubo, A, doc(node=A, peers=shares(*many)))
    put(kubo, B, doc(node=B, peers=shares(*many[::-1])))
    for a in many:
        put(kubo, a, doc(node=a))
    listed = [peers.Peer("one", A), peers.Peer("two", B)]
    res = r.read_all(listed, peers.Gossip(max_peers=5, per_peer=3, since=NOW - 86400))
    assert len(res["found"]) == 5
    assert sum(1 for n in res["found"] if n.startswith("one+")) == 3          # per peer
    # a stale peer's list isn't followed
    clock["t"] += 10 * 86400
    db.upsert_peer(A, last_ok_at=NOW - 30 * 86400)
    db.upsert_peer(B, last_ok_at=NOW - 30 * 86400)
    for a in (A, B):
        del kubo.records[a]
    res = r.read_all(listed, peers.Gossip(since=clock["t"] - 7 * 86400))
    assert res["found"] == []


def test_gossip_depth_is_checked():
    with pytest.raises(ValueError):
        peers.Gossip(depth=4)
    with pytest.raises(ValueError):
        peers.Gossip(depth=0)


def test_found_peers_count_as_copies_but_never_add(tmp_path, kubo):
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 3}, max_storage=20 * GB, ipfs_api=kubo.url,
                      gossip=True)
    alloc.peer_reader.kubo = Kubo(kubo.url)
    now = alloc.now()
    own_ih = next(iter(alloc.ranked_candidates(set())))["infohash"]
    put(kubo, A, doc(node=A, items=[], peers=shares(B), updated=now - 60))
    put(kubo, B, doc(node=B, items=[{"ih": own_ih, "size": GB}, {"ih": "9" * 40, "size": 10}],
                     updated=now - 60))
    (tmp_path / "peers.txt").write_text(f"friend {A} mirror\n")
    alloc.cfg.peers_file = str(tmp_path / "peers.txt")
    alloc.read_peers()
    assert alloc.db.get_peer(B)["depth"] == 2
    assert alloc.peer_copies()[own_ih] == 1
    alloc.run_once()
    assert "9" * 40 not in qb.items                    # a found peer's list never adds anything
    assert json.loads(alloc.db.get_peer(A)["gossip"]) == [B]
