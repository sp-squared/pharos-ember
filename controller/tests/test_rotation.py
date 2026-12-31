"""Rotation (PRUNE_WELL_SEEDED), collections in feeds.txt, and rare torrents
pinned in IPFS (rarepin.py)."""
import json
import os

import pytest
import requests

import app
import kubo as kubo_mod
import manifest
import rarepin
import sources
from conftest import GB
from test_allocator import CAT, add_to_feed, names, setup
from torrentmeta import TorrentInfo


def finished_popular(tmp_path, **kw):
    """A node holding one finished 5 GB torrent with 30 seeders, 6 GB quota."""
    kw.setdefault("prune", True)
    alloc, qb = setup(tmp_path, {"big-popular": 5}, {"big-popular": 30}, max_storage=6 * GB, **kw)
    alloc.run_once()
    qb.finish("big-popular", swarm_seeds=30)
    return alloc, qb


def offer(alloc, name, size_gb, seeders):
    ih = add_to_feed(alloc, name, size_gb)
    old = alloc.seeders
    alloc.seeders = lambda h, tr: seeders if h == ih else old(h, tr)
    return ih


# ------------------------------------------------------------ rotation
def test_rotation_frees_space_for_a_dying_torrent_and_logs_it(tmp_path, capsys):
    alloc, qb = finished_popular(tmp_path)
    offer(alloc, "dying", 3, 2)
    summary = alloc.run_once()
    assert summary["pruned"] == ["big-popular"] and summary["added"] == ["dying"]
    ev = alloc.db.events(5, kinds=("evicted",))
    assert len(ev) == 1 and "make room: for dying (2 seeders)" in ev[0]["detail"]
    assert "30 seeders in swarm" in ev[0]["detail"]
    alloc.db.close()
    assert app.cli(alloc.cfg, ["evictions"]) == 0
    assert "removed" in capsys.readouterr().out


def test_dry_run_removes_nothing_and_says_what_it_would(tmp_path, capsys):
    alloc, qb = finished_popular(tmp_path, prune="dry-run")
    offer(alloc, "dying", 3, 1)
    summary = alloc.run_once()
    assert summary["pruned"] == [] and summary["added"] == [] and qb.deleted == []
    assert summary["would_prune"] == ["big-popular"]
    alloc.run_once()                                       # logged once a day, not every cycle
    assert len(alloc.db.events(10, kinds=("would-evict",))) == 1
    alloc.db.close()
    app.cli(alloc.cfg, ["evictions"])
    out = capsys.readouterr().out
    assert "would remove" in out and "big-popular" in out and "dry run" in out


@pytest.mark.parametrize("seeders", [0, 3, None])
def test_only_torrents_with_one_or_two_seeders_trigger_rotation(tmp_path, seeders):
    alloc, qb = finished_popular(tmp_path)
    offer(alloc, "other", 3, seeders)
    assert alloc.run_once()["pruned"] == []
    assert names(qb) == ["big-popular"]


def test_prune_for_seeders_is_configurable(tmp_path):
    alloc, qb = finished_popular(tmp_path, prune_for=5)
    offer(alloc, "few", 3, 4)
    assert alloc.run_once()["pruned"] == ["big-popular"]


def test_no_rotation_when_no_tracker_confirms_the_count(tmp_path):
    alloc, qb = finished_popular(tmp_path)
    h = qb.by_name("big-popular")["hash"]
    qb.tracker_rows = {h: [{"url": "udp://tracker.example:1337/announce", "status": 4,
                            "num_seeds": -1}]}
    offer(alloc, "dying", 3, 1)
    assert alloc.run_once()["pruned"] == []
    assert names(qb) == ["big-popular"]


def test_hand_placed_torrent_is_never_removed(tmp_path):
    alloc, qb = setup(tmp_path, {}, {}, max_storage=6 * GB, prune=True)
    qb.items["ab" * 20] = {"hash": "ab" * 20, "name": "mine", "size": 5 * GB,
                           "total_size": 5 * GB, "amount_left": 0, "progress": 1,
                           "num_complete": 40, "category": CAT, "tags": "", "added_on": 1,
                           "state": "uploading"}
    alloc.run_once()
    offer(alloc, "dying", 3, 1)
    assert alloc.run_once()["pruned"] == []
    assert "mine" in names(qb)


def test_over_quota_remove_spares_hand_placed_torrents(tmp_path):
    alloc, qb = setup(tmp_path, {}, {}, max_storage=6 * GB, over_quota="remove")
    qb.items["ab" * 20] = {"hash": "ab" * 20, "name": "mine", "size": 8 * GB,
                           "total_size": 8 * GB, "amount_left": 8 * GB, "progress": 0.1,
                           "num_complete": 3, "category": CAT, "tags": "", "added_on": 1,
                           "state": "downloading"}
    alloc.run_once()
    assert qb.deleted == []


def test_seed_kit_is_never_removed(tmp_path):
    alloc, qb = finished_popular(tmp_path)
    complete = alloc.cfg.complete_dir
    with open(os.path.join(complete, "big-popular" + manifest.KIT_SIDECAR), "w") as fh:
        json.dump({"cid": None}, fh)
    offer(alloc, "dying", 3, 1)
    assert alloc.run_once()["pruned"] == []


def test_torrent_pinned_in_ipfs_is_never_removed(tmp_path):
    alloc, qb = finished_popular(tmp_path)
    h = qb.by_name("big-popular")["hash"]
    alloc.db.set_kv("rare_pins", {h: {"cid": "bafy" + "a" * 50, "size": 5 * GB}})
    alloc.rare.kubo = FakeKubo()
    offer(alloc, "dying", 3, 1)
    assert alloc.run_once()["pruned"] == []


@pytest.mark.parametrize("raw,mode", [("false", "off"), ("", "off"), ("true", "on"),
                                      ("1", "on"), ("dry-run", "dry-run"), ("DRY_RUN", "dry-run"),
                                      (True, "on"), (False, "off")])
def test_prune_setting_values(raw, mode):
    cfg = app.Config(prune=raw)
    assert cfg.prune_mode == mode and cfg.prune == (mode != "off")


def test_bad_prune_setting_is_rejected():
    with pytest.raises(ValueError, match="PRUNE_WELL_SEEDED"):
        app.Config(prune="sometimes")


# ------------------------------------------------------------ collections
def test_parse_collection():
    c = sources.parse_collection("collection wikimedia 60%")
    assert c.name == "wikimedia" and c.budget(10 * GB) == 6 * GB
    assert sources.parse_collection("Collection books 1.5TB").budget(1) == int(1.5 * 1024 ** 4)
    assert sources.parse_collection("collection x 200gb").budget(1) == 200 * GB
    for bad in ("collection wikimedia", "collection a b c", "collection x 0%",
                "collection x 150%", "collection ../x 10%", "collection x 10 MB"):
        with pytest.raises(ValueError):
            sources.parse_collection(bad)


def test_read_feeds_assigns_collections_and_skips_under_a_bad_header(tmp_path, caplog):
    f = tmp_path / "feeds.txt"
    f.write_text("# comment\nmagnet:?xt=urn:btih:" + "aa" * 20 + "\n"
                 "collection wiki 60%\nhttps://a.example/feed\nkeep ia:thing\n"
                 "collection books lots\nia-search:x\n"
                 "collection wiki 60%\nhttps://b.example/x.torrent\n")
    lines, colls = sources.read_feeds(str(f))
    assert [(x.line, x.collection) for x in lines] == [
        ("magnet:?xt=urn:btih:" + "aa" * 20, None),
        ("https://a.example/feed", "wiki"), ("keep ia:thing", "wiki"),
        ("https://b.example/x.torrent", "wiki")]
    assert list(colls) == ["wiki"]
    assert "skipped" in caplog.text
    assert sources.read_feed_lines(str(f))[1] == "https://a.example/feed"
    assert sources.source_key("keep ia:thing") == "ia:thing"


def collection_setup(tmp_path, big, small, max_gb, header_big="collection big 50%", **kw):
    """`big` sources under one collection, `small` ones above it (no collection)."""
    alloc, qb = setup(tmp_path, {**big, **small}, {n: 1 for n in {**big, **small}},
                      max_storage=max_gb * GB, **kw)
    urls = [f"https://open.example/{n}.torrent" for n in small]
    urls += [header_big] + [f"https://open.example/{n}.torrent" for n in big]
    with open(alloc.cfg.feeds_file, "w") as fh:
        fh.write("\n".join(urls) + "\n")
    return alloc, qb


def test_collection_budget_keeps_one_source_from_filling_the_quota(tmp_path):
    alloc, qb = collection_setup(tmp_path, {"zim1": 3, "zim2": 3, "zim3": 3},
                                 {"book1": 1, "book2": 1}, 10)
    alloc.run_once()
    assert names(qb) == ["book1", "book2", "zim1"]        # zim2 would take "big" past 5 GB


def test_collection_full_rotates_only_inside_the_collection(tmp_path):
    alloc, qb = collection_setup(tmp_path, {"zim1": 4}, {"book": 4}, 20,
                                 header_big="collection big 30%", prune=True)   # 6 GB
    alloc.run_once()
    qb.finish("zim1", 30)
    qb.finish("book", 30)
    url = "https://open.example/zim-dying.torrent"
    from conftest import make_torrent
    data = make_torrent("zim-dying", 3 * GB)
    alloc.http.files[url] = data
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write(url + "\n")                                 # under `collection big`
    ih = TorrentInfo.from_bytes(data).infohash
    old = alloc.seeders
    alloc.seeders = lambda h, tr: 1 if h == ih else old(h, tr)
    summary = alloc.run_once()
    assert summary["pruned"] == ["zim1"] and summary["added"] == ["zim-dying"]
    assert "book" in names(qb)


def test_cli_collections(tmp_path, capsys):
    alloc, qb = collection_setup(tmp_path, {"zim1": 3}, {"book1": 1}, 10)
    alloc.run_once()
    alloc.db.close()
    assert app.cli(alloc.cfg, ["collections"]) == 0
    out = capsys.readouterr().out
    assert "big" in out and "3.00 GB of" in out and "5.00 GB (50%)" in out
    assert "1 source line(s) above the first collection" in out


# ------------------------------------------------------------ rare torrents in IPFS
def tr(status, seeds):
    return {"url": "udp://t.example/announce", "status": status, "num_seeds": seeds}


def dht(seeds):
    return {"url": "** [DHT] **", "status": 2, "num_seeds": seeds, "num_leeches": 0}


def test_swarm_counts_from_trackers():
    s = rarepin.swarm_from_trackers({"num_complete": 7}, [tr(2, 5), tr(4, -1), dht(1)])
    assert s["trackers"] == 2 and s["trackers_working"] == 1 and s["tracker_seeds"] == 7
    assert s["dht_seeds"] == 1 and rarepin.best_seeders(s) == 7
    dead = rarepin.swarm_from_trackers({"num_complete": 40}, [tr(4, -1), dht(0)])
    assert dead["trackers_working"] == 0 and rarepin.best_seeders(dead) == 0   # stale 40 ignored
    waiting = rarepin.swarm_from_trackers({}, [tr(1, -1)])
    assert waiting["trackers_working"] is None


@pytest.mark.parametrize("rows,num_complete,rare", [
    ([tr(4, -1), dht(0)], -1, True),          # dead trackers, nobody via DHT
    ([dht(0)], -1, True),                     # trackerless
    ([tr(4, -1), dht(5)], -1, False),         # dead trackers, but DHT shows seeders
    ([tr(2, 2)], 2, True),
    ([tr(2, 30)], 30, False),
    ([tr(1, -1)], -1, False),                 # not contacted yet: wait
])
def test_is_rare(rows, num_complete, rare):
    s = rarepin.swarm_from_trackers({"num_complete": num_complete}, rows)
    assert rarepin.is_rare(s, 2) is rare


class FakeKubo:
    def __init__(self):
        self.added, self.unpinned = [], []

    def add_by_reference(self, local, kpath, pin_name, timeout=600):
        self.added.append((local, kpath, pin_name))
        return "bafy" + "b" * 55

    def unpin(self, cid):
        self.unpinned.append(cid)


def rare_node(tmp_path, **kw):
    alloc, qb = setup(tmp_path, {"old-scan": 1, "popular": 1, "kit": 1},
                      {"old-scan": 1, "popular": 40, "kit": 0}, max_storage=10 * GB,
                      ipfs_pin_rare=True, **kw)
    alloc.run_once()
    for name, seeds in (("old-scan", 0), ("popular", 40), ("kit", 0)):
        qb.finish(name, seeds)
        os.makedirs(alloc.cfg.complete_dir, exist_ok=True)
        with open(os.path.join(alloc.cfg.complete_dir, name), "wb") as fh:
            fh.write(b"x" * 10)
    with open(os.path.join(alloc.cfg.complete_dir, "kit" + manifest.KIT_SIDECAR), "w") as fh:
        json.dump({"cid": None}, fh)
    qb.tracker_rows = {qb.by_name("old-scan")["hash"]: [tr(4, -1), dht(0)]}
    alloc.rare.kubo = FakeKubo()
    return alloc, qb


def test_rare_torrent_is_pinned_by_reference_and_listed_in_the_manifest(tmp_path):
    alloc, qb = rare_node(tmp_path)
    summary = alloc.run_once()
    assert summary["ipfs_pinned"] == ["old-scan"]           # not popular, not the seed kit
    local, kpath, pin_name = alloc.rare.kubo.added[0]
    assert local.endswith(os.path.join("complete", "old-scan"))
    assert kpath == "/data/library/complete/old-scan"
    h = qb.by_name("old-scan")["hash"]
    assert pin_name == f"pharos-rare-{h}"
    m = json.load(open(alloc.cfg.manifest_file))
    item = next(i for i in m["items"] if i["ih"] == h)
    assert item["cid"].startswith("bafy")
    assert alloc.run_once()["ipfs_pinned"] == []             # once
    assert len(alloc.db.events(10, kinds=("ipfs-pinned",))) == 1


def test_rare_pinning_is_off_by_default(tmp_path):
    alloc, qb = rare_node(tmp_path)
    alloc.cfg.ipfs_pin_rare = False
    assert alloc.run_once()["ipfs_pinned"] == [] and alloc.rare.kubo.added == []


def test_rare_pinning_respects_size_caps(tmp_path):
    alloc, qb = rare_node(tmp_path)
    alloc.cfg.ipfs_pin_item_max = GB // 2
    assert alloc.run_once()["ipfs_pinned"] == []


def test_swarm_is_checked_at_most_once_per_interval(tmp_path):
    alloc, qb = rare_node(tmp_path)
    calls = []
    real = qb.trackers
    qb.trackers = lambda h: calls.append(h) or real(h)
    alloc.run_once()
    first = len(calls)
    alloc.run_once()
    assert first >= 1 and len(calls) == first


def test_pin_is_removed_when_the_torrent_leaves(tmp_path):
    alloc, qb = rare_node(tmp_path)
    alloc.run_once()
    h = qb.by_name("old-scan")["hash"]
    qb.delete([h])
    alloc.run_once()
    assert alloc.rare.kubo.unpinned == ["bafy" + "b" * 55]
    assert h not in alloc.rare.pins()


def test_pin_failure_is_retried_after_a_week(tmp_path):
    alloc, qb = rare_node(tmp_path)

    class Broken(FakeKubo):
        def add_by_reference(self, *a, **k):
            raise kubo_mod.KuboError("add: Kubo not reachable")
    alloc.rare.kubo = Broken()
    assert alloc.run_once()["ipfs_pinned"] == []
    alloc.rare.kubo = FakeKubo()
    assert alloc.run_once()["ipfs_pinned"] == []
    assert alloc.rare.kubo.added == []


def test_kubo_path_refuses_files_outside_downloads(tmp_path):
    alloc, qb = rare_node(tmp_path)
    assert alloc.rare.kubo_path(str(tmp_path / "elsewhere")) is None
    assert alloc.rare.local_path({"name": "../etc"}) is None


# ------------------------------------------------------------ Kubo add by reference
class CaptureSession(requests.Session):
    def post(self, url, params=None, data=None, timeout=None, headers=None, **kw):
        self.url, self.params, self.headers_sent = url, params, headers
        self.body = b"".join(data)
        r = requests.Response()
        r.status_code = 200
        r._content = (b'{"Name":"book/a.txt","Hash":"bafyfile"}\n'
                      b'{"Name":"book","Hash":"bafyroot"}\n')
        return r


def test_add_by_reference_sends_abspath_and_nocopy(tmp_path):
    folder = tmp_path / "book"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"hello")
    (folder / "sub" / "b.txt").write_bytes(b"world")
    s = CaptureSession()
    cid = kubo_mod.Kubo("http://k:5001", session=s).add_by_reference(
        str(folder), "/data/library/complete/book", "pharos-rare-x")
    assert cid == "bafyroot"
    assert s.params["nocopy"] == "true" and s.params["pin"] == "true"
    assert s.params["chunker"] == "size-1048576" and s.params["raw-leaves"] == "true"
    body = s.body.decode()
    assert "Abspath: /data/library/complete/book/a.txt" in body
    assert "Abspath: /data/library/complete/book/sub/b.txt" in body
    assert body.index('filename="book%2Fsub"') < body.index('filename="book%2Fsub%2Fb.txt"')
    assert "hello" in body and "world" in body
