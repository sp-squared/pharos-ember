"""node-status.json: the snapshot the control panel and the alerts read."""
import json
import os

import status
from conftest import GB
from test_allocator import setup


def record_seeders(alloc):
    """setup() fakes the tracker scrape; record it like Allocator.seeders does."""
    fake = alloc.seeders

    def seeders(ih, trackers):
        n = fake(ih, trackers)
        alloc.db.set_seeders(ih, n)
        return n
    alloc.seeders = seeders


def snapshot(alloc):
    with open(alloc.cfg.status_file, encoding="utf-8") as fh:
        return json.load(fh)


def test_cycle_writes_status_file(tmp_path):
    alloc, qb = setup(tmp_path, {"rare": 2, "medium": 1, "popular": 1},
                      {"rare": 1, "medium": 6, "popular": 40}, max_storage=10 * GB)
    alloc.disk_usage = lambda: (300 * GB, 1000 * GB)
    record_seeders(alloc)
    alloc.run_once()
    qb.finish("rare", swarm_seeds=2)
    qb.finish("medium", swarm_seeds=7)
    qb.by_name("rare").update(num_seeds=1, num_leechs=2, upspeed=5000)
    alloc.run_once()

    s = snapshot(alloc)
    assert s["schema"] == status.SCHEMA and s["updated"] == 1_000_000
    st = s["storage"]
    assert st["quota"] == 10 * GB and st["allocated"] == 4 * GB
    assert (st["disk_free"], st["disk_total"]) == (300 * GB, 1000 * GB)
    assert st["by_status"]["seeding"]["count"] == 2
    assert st["by_kind"]["torrent"] == {"count": 3, "bytes": 4 * GB}
    # rarest first, by the seeders the swarm had when this node picked it up
    assert [r["name"] for r in s["rarest"]] == ["rare", "medium"]
    rare = s["rarest"][0]
    assert rare["seeders_at_pickup"] == 1 and rare["seeders_now"] == 2 and rare["connected"] == 3
    assert [r["name"] for r in s["rescues"]] == ["rare"]          # 6 seeders is no rescue
    assert s["swarm"]["seeds"] == 1 and s["swarm"]["leechers"] == 2 and s["swarm"]["up"] == 5000
    assert s["last_run"]["added"]["count"] == 0 and s["last_run"]["disk_low"] is None
    assert st["disk_floor"] == alloc.cfg.disk_floor
    assert oct(os.stat(alloc.cfg.status_file).st_mode & 0o777) == "0o644"


def test_status_problem_never_stops_the_cycle(tmp_path, caplog):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1}, max_storage=10 * GB)
    alloc.disk_usage = lambda: 1 / 0
    assert alloc.run_once()["added"] == ["a"]
    assert "could not write the status file" in caplog.text
    assert not os.path.exists(alloc.cfg.status_file)


def test_peers_kinds_and_unknown_disk(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": None}, max_storage=10 * GB)
    alloc.disk_usage = lambda: None
    alloc.run_once()
    qb.finish("a", swarm_seeds=0)
    alloc.db.upsert(qb.by_name("a")["hash"], source="peer:friend")
    alloc.db.upsert_peer("k51abc", name="friend", trust="mirror", last_ok_at=999_000,
                         items=4, bytes=GB, error=None)
    alloc.write_status()
    s = snapshot(alloc)
    assert s["storage"]["disk_free"] is None
    assert s["storage"]["by_kind"] == {"peer": {"count": 1, "bytes": GB}}
    assert s["rescues"] == []                                    # unknown seeders: not a rescue
    assert s["peers"] == [{"name": "friend", "trust": "mirror", "last_ok_at": 999_000,
                           "items": 4, "bytes": GB, "error": None, "stale": False,
                           "also_here": 0}]
