import hashlib
import json

import manifest
from test_allocator import CAT, setup

V1 = "a" * 40
V2 = "b" * 64
CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi"


def t(name, h, progress=1.0, size=100, tags="", state="stalledUP", **kw):
    return {"hash": h, "name": name, "total_size": size, "progress": progress,
            "tags": tags, "state": state, **kw}


def test_only_finished_items_and_only_what_peers_need():
    torrents = [
        t("done.zim", "1" * 40, size=5, tags=f"{CAT}, alexandria-keep"),
        t("half.zim", "2" * 40, progress=0.5),
        t("broken", "3" * 40, state="missingFiles"),
        t("ia-book", "4" * 40, size=7),
    ]
    rows = {"4" * 40: {"source": "ia-search:collection:gutenberg", "keep": 0},
            "1" * 40: {"source": "https://library.kiwix.org/catalog/v2/entries", "keep": 0}}
    m = manifest.build(torrents, rows, {}, "alexandria-keep", now=0)
    assert m["schema"] == manifest.SCHEMA and m["node"] is None
    assert m["updated"] == "1970-01-01T00:00:00Z"
    assert m["items"] == [{"ih": "1" * 40, "size": 5, "kind": "kiwix", "keep": True},
                          {"ih": "4" * 40, "size": 7, "kind": "ia"}]
    text = manifest.dumps(m)
    for secret in ("done.zim", "ia-book", "gutenberg", "kiwix.org", "/downloads"):
        assert secret not in text


def test_hybrid_and_v2_only_hashes():
    torrents = [t("hybrid", V1, infohash_v1=V1, infohash_v2=V2),
                t("v2only", V2[:40], infohash_v1="", infohash_v2="c" * 64)]
    m = manifest.build(torrents, {}, {}, "alexandria-keep", now=0)
    assert {"ih": V1, "ih2": V2, "size": 100, "kind": "torrent"} in m["items"]
    assert {"ih2": "c" * 64, "size": 100, "kind": "torrent"} in m["items"]


def test_seed_kit_gets_cid_magnet_and_manifest_hash(tmp_path):
    kit = tmp_path / "alexandria-seed-v1"
    kit.mkdir()
    (kit / "MANIFEST.sha256").write_bytes(b"abc  01-book.epub\n")
    (tmp_path / "alexandria-seed-v1.ipfs.json").write_text(json.dumps({"kit": "x", "cid": CID}))
    (tmp_path / "other.ipfs.json").write_text("not json")
    kits = manifest.read_kits(str(tmp_path))
    assert kits == {"alexandria-seed-v1": {
        "cid": CID, "manifest_sha256": hashlib.sha256(b"abc  01-book.epub\n").hexdigest()}}
    torrents = [t("alexandria-seed-v1", V1, tags="alexandria-keep", infohash_v1=V1, infohash_v2=V2)]
    m = manifest.build(torrents, {}, kits, "alexandria-keep", now=0)
    assert m["items"] == [{"ih": V1, "ih2": V2, "size": 100, "kind": "kit", "keep": True, "cid": CID}]
    assert m["kits"] == [{"kit": "alexandria-seed-v1",
                          "magnet": f"magnet:?xt=urn:btih:{V1}&xt=urn:btmh:1220{V2}&dn=alexandria-seed-v1",
                          "cid": CID, "manifest_sha256": kits["alexandria-seed-v1"]["manifest_sha256"]}]


def test_bad_cid_in_sidecar_is_dropped(tmp_path):
    (tmp_path / "kit.ipfs.json").write_text(json.dumps({"cid": "../../etc/passwd"}))
    assert manifest.read_kits(str(tmp_path)) == {"kit": {"cid": None, "manifest_sha256": None}}
    assert manifest.read_kits(str(tmp_path / "missing")) == {}


def test_write_only_when_contents_change(tmp_path):
    path = str(tmp_path / "state" / manifest.FILE_NAME)
    m = manifest.build([t("a", V1)], {}, {}, "keep", now=0)
    assert manifest.write(path, m) is True
    assert json.loads(open(path).read()) == m
    later = manifest.build([t("a", V1)], {}, {}, "keep", now=3600)
    assert manifest.write(path, later) is False                 # only the time changed
    more = manifest.build([t("a", V1), t("b", "9" * 40)], {}, {}, "keep", now=7200)
    assert manifest.write(path, more) is True
    assert len(json.loads(open(path).read())["items"]) == 2


def test_dumps_round_trips_when_empty():
    m = manifest.build([], {}, {}, "keep", now=0)
    assert json.loads(manifest.dumps(m)) == m


def test_cycle_writes_manifest_of_finished_torrents(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1, "b": 1}, {"a": 2, "b": 3}, max_storage=10 * 1024 ** 3)
    alloc.run_once()
    m = json.loads(open(alloc.cfg.manifest_file).read())
    assert m["items"] == []                                       # nothing finished yet
    qb.finish("a", swarm_seeds=2)
    alloc.run_once()
    m = json.loads(open(alloc.cfg.manifest_file).read())
    assert m["items"] == [{"ih": qb.by_name("a")["hash"], "size": 1024 ** 3, "kind": "torrent"}]


def test_manifest_failure_does_not_stop_the_cycle(tmp_path, monkeypatch):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 2}, max_storage=10 * 1024 ** 3)
    monkeypatch.setattr(manifest, "build", lambda *a, **k: 1 / 0)
    assert alloc.run_once()["added"] == ["a"]
