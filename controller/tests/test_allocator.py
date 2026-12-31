import pytest

import app
import bandwidth
from conftest import GB, make_torrent
from statedb import StateDB
from torrentmeta import TorrentInfo

CAT = "archive-seed"


class FakeQbit:
    """In-memory stand-in for the qBittorrent Web API client."""

    def __init__(self):
        self.items, self.prefs, self.cats, self.deleted, self.clock = {}, {}, {}, [], 0

    def ensure_category(self, name, path):
        self.cats[name] = path

    def set_preferences(self, prefs):
        self.prefs.update(prefs)

    def torrents(self, category=None):
        return [dict(t) for t in self.items.values() if category is None or t["category"] == category]

    def add(self, *, category, tags, save_path, torrent_bytes=None, url=None, filename=""):
        assert save_path.endswith("complete")
        self.clock += 1
        if torrent_bytes:
            info = TorrentInfo.from_bytes(torrent_bytes)
            h, name, size, state = info.infohash, info.name, info.total_size, "downloading"
        else:
            h, name, size, state = url.split("btih:")[1][:40], "magnet", 0, "metaDL"
        self.items[h] = {"hash": h, "name": name, "size": size, "total_size": size or -1,
                         "amount_left": size, "completed": 0, "progress": 0.0, "num_complete": -1,
                         "category": category, "tags": ", ".join(tags), "added_on": self.clock,
                         "state": state}

    def delete(self, hashes, delete_files=True):
        for h in hashes:
            self.deleted.append(self.items.pop(h)["name"])

    def stop(self, hashes):
        for h in hashes:
            t = self.items[h]
            t["state"] = "stoppedUP" if t["progress"] >= 1 else "stoppedDL"

    def start(self, hashes):
        for h in hashes:
            t = self.items[h]
            t["state"] = "stalledUP" if t["progress"] >= 1 else "downloading"

    def trackers(self, h):
        """One working tracker reporting the swarm's seeders, plus the DHT row;
        tests override a torrent's rows in self.tracker_rows."""
        if h in getattr(self, "tracker_rows", {}):
            return self.tracker_rows[h]
        seeds = self.items[h].get("num_complete", -1)
        return [{"url": "udp://tracker.example:1337/announce", "status": 2, "num_seeds": seeds},
                {"url": "** [DHT] **", "status": 2, "num_seeds": 0, "num_leeches": 0}]

    def by_name(self, name):
        return next(t for t in self.items.values() if t["name"] == name)

    def finish(self, name, swarm_seeds):
        t = self.by_name(name)
        t.update(progress=1.0, amount_left=0, completed=t["total_size"], num_complete=swarm_seeds,
                 state="stalledUP" if swarm_seeds == 0 else "uploading", completion_on=5)


class Http:
    def __init__(self, files):
        self.files = files  # url -> bytes

    def get(self, url, params=None, timeout=None):
        class R:
            content = self.files[url]

            def raise_for_status(self):
                pass
        return R()

    headers = {}


def setup(tmp_path, torrents, seeders, feed_extra=(), clock=None, **cfg_kw):
    """torrents: {name: size_gb}; seeders: {name: swarm seeders or None}."""
    files, lines, by_hash = {}, [], {}
    for name, size_gb in torrents.items():
        url = f"https://open.example/{name}.torrent"
        files[url] = make_torrent(name, int(size_gb * GB))
        by_hash[TorrentInfo.from_bytes(files[url]).infohash] = seeders.get(name)
        lines.append(url)
    feeds = tmp_path / "feeds.txt"
    feeds.write_text("\n".join(list(feed_extra) + lines) + "\n")
    cfg = app.Config(qbit_pass="x", feeds_file=str(feeds), state_dir=str(tmp_path / "state"),
                     downloads=str(tmp_path / "dl"), min_free=0, **cfg_kw)
    clock = clock or {"t": 1_000_000}
    qb = FakeQbit()
    alloc = app.Allocator(cfg, qb, http=Http(files), now=lambda: clock["t"],
                          disk_free=lambda: 10_000 * GB, state_free=lambda: 10_000 * GB)
    alloc.seeders = lambda ih, trackers: by_hash.get(ih)
    return alloc, qb


def names(qb):
    return sorted(t["name"] for t in qb.items.values())


def add_to_feed(alloc, name, size_gb):
    url = f"https://open.example/{name}.torrent"
    data = make_torrent(name, int(size_gb * GB))
    alloc.http.files[url] = data
    with open(alloc.cfg.feeds_file, "a") as fh:
        fh.write(url + "\n")
    return TorrentInfo.from_bytes(data).infohash


# ------------------------------------------------------------ adding
def test_rarest_first_until_quota(tmp_path):
    alloc, qb = setup(tmp_path, {"popular": 4, "rare": 4, "medium": 4, "unknown": 1},
                      {"popular": 40, "rare": 1, "medium": 6, "unknown": None},
                      max_storage=9 * GB)
    summary = alloc.run_once()
    assert summary["added"] == ["rare", "medium", "unknown"]   # popular doesn't fit anymore
    assert qb.prefs["temp_path"].endswith("incomplete") and qb.prefs["max_active_uploads"] == -1
    assert qb.prefs["max_ratio"] == -1 and qb.prefs["max_seeding_time"] == -1
    assert qb.cats[CAT].endswith("complete")
    assert all(t["category"] == CAT for t in qb.items.values())


def test_second_cycle_adds_nothing_new(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1, "b": 1}, {"a": 2, "b": 3}, max_storage=10 * GB)
    alloc.run_once()
    assert alloc.run_once()["added"] == []
    assert names(qb) == ["a", "b"]


def test_database_records_hash_size_source_status(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 2, "big": 50}, {"a": 3, "big": 1}, max_storage=10 * GB)
    alloc.run_once()
    a, big = qb.by_name("a")["hash"], TorrentInfo.from_bytes(alloc.http.files[
        "https://open.example/big.torrent"]).infohash
    row = alloc.db.get(a)
    assert row["status"] == "added" and row["size"] == 2 * GB
    assert row["source"] == "https://open.example/a.torrent" and row["added_at"] == 1_000_000
    assert alloc.db.get(big)["status"] == "candidate"            # listed, too big to add
    alloc.run_once()                                             # client now reports it
    assert alloc.db.get(a)["status"] == "downloading"
    qb.finish("a", swarm_seeds=4)
    alloc.run_once()
    row = alloc.db.get(a)
    assert row["status"] == "seeding" and row["completed_at"] == 5
    events = [e["event"] for e in alloc.db.events() if e["infohash"] == a]
    assert events[::-1] == ["candidate", "added", "downloading", "seeding"]


def test_state_survives_restart(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1}, max_storage=5 * GB)
    alloc.run_once()
    alloc.db.close()
    again = app.Allocator(alloc.cfg, qb, http=alloc.http, now=alloc.now, disk_free=alloc.disk_free,
                          state_free=alloc.state_free)
    assert again.db.url_meta("https://open.example/a.torrent")["size"] == 1 * GB
    assert again.db.get(qb.by_name("a")["hash"])["status"] in ("added", "downloading")


def test_quota_counts_full_size_not_downloaded_bytes(tmp_path):
    alloc, qb = setup(tmp_path, {"half": 6}, {"half": 1}, max_storage=10 * GB)
    alloc.run_once()
    t = qb.by_name("half")
    t.update(progress=0.5, completed=3 * GB, amount_left=3 * GB)    # half downloaded
    add_to_feed(alloc, "next", 5)
    alloc.seeders = lambda ih, tr: 1
    assert alloc.run_once()["added"] == []        # 6 + 5 > 10 although only 3 GB are on disk


def test_disk_reserve_limits_adds(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 3, "b": 3}, {"a": 1, "b": 2}, max_storage=100 * GB,
                      disk_floor=0)
    alloc.disk_free = lambda: 4 * GB
    assert alloc.run_once()["added"] == ["a"]   # 3 GB still to download leaves 1 GB


def test_bad_torrent_url_is_skipped_for_a_day(tmp_path):
    clock = {"t": 1_000_000}
    alloc, qb = setup(tmp_path, {"good": 1}, {"good": 1}, clock=clock,
                      feed_extra=["https://open.example/broken.torrent"], max_storage=5 * GB)
    alloc.http.files["https://open.example/broken.torrent"] = b"<html>not a torrent</html>"
    assert alloc.run_once()["added"] == ["good"]
    assert alloc.db.url_failed_at("https://open.example/broken.torrent") == 1_000_000
    alloc.http.files["https://open.example/broken.torrent"] = make_torrent("fixed", GB)
    assert alloc.run_once()["added"] == []        # not retried within the day
    clock["t"] += 86400 + 1
    assert alloc.run_once()["added"] == ["fixed"]


def test_ignores_torrents_outside_its_category(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1}, max_storage=2 * GB)
    qb.items["ff" * 20] = {"hash": "ff" * 20, "name": "my-own", "size": 50 * GB, "total_size": 50 * GB,
                           "amount_left": 0, "progress": 1, "num_complete": 99, "category": "",
                           "tags": "", "added_on": 0, "state": "uploading"}
    alloc.run_once()
    assert "my-own" in names(qb) and "a" in names(qb)
    assert alloc.db.get("ff" * 20) is None


def test_per_torrent_size_limit(tmp_path):
    alloc, qb = setup(tmp_path, {"huge": 50, "ok": 2}, {"huge": 0, "ok": 5},
                      max_storage=100 * GB, max_torrent=10 * GB)
    assert alloc.run_once()["added"] == ["ok"]


def test_only_one_unknown_size_magnet_at_a_time(tmp_path):
    m1 = "magnet:?xt=urn:btih:" + "11" * 20
    m2 = "magnet:?xt=urn:btih:" + "22" * 20
    alloc, qb = setup(tmp_path, {}, {}, feed_extra=[m1, m2], max_storage=4 * GB)
    alloc.run_once()
    assert len(qb.items) == 1


# ------------------------------------------------------------ retention
def test_dead_torrents_are_never_removed_by_default(tmp_path):
    alloc, qb = setup(tmp_path, {"dead": 3, "busy": 3}, {"dead": 0, "busy": 50}, max_storage=6 * GB)
    alloc.run_once()
    qb.finish("dead", swarm_seeds=0)
    qb.finish("busy", swarm_seeds=50)
    alloc.cfg.max_storage = 2 * GB                 # quota lowered below what is held
    for _ in range(3):
        summary = alloc.run_once()
        assert summary["over_quota"] == [] and summary["pruned"] == []
    assert names(qb) == ["busy", "dead"] and qb.deleted == []
    assert all(t["state"] in ("stalledUP", "uploading") for t in qb.items.values())
    assert alloc.db.get(qb.by_name("dead")["hash"])["status"] == "seeding"


def test_prune_well_seeded_for_rarer_is_opt_in(tmp_path):
    alloc, qb = setup(tmp_path, {"big-popular": 5}, {"big-popular": 30}, max_storage=6 * GB,
                      prune=True, prune_seeders=10)
    alloc.run_once()
    qb.finish("big-popular", swarm_seeds=30)
    rare_hash = add_to_feed(alloc, "rare-new", 3)
    old = alloc.seeders
    alloc.seeders = lambda ih, tr: 1 if ih == rare_hash else old(ih, tr)
    summary = alloc.run_once()
    assert summary["pruned"] == ["big-popular"] and summary["added"] == ["rare-new"]
    row = alloc.db.get(next(h for h, r in [(r["infohash"], r) for r in alloc.db.all()]
                            if r["name"] == "big-popular"))
    assert row["status"] == "removed" and row["removed_reason"] == "make room"
    # the pruned torrent stays out during its cooldown even though space is free
    assert alloc.run_once()["added"] == []


def test_prune_never_takes_a_dead_or_rare_finished_torrent(tmp_path):
    alloc, qb = setup(tmp_path, {"dead": 5}, {"dead": 0}, max_storage=6 * GB, prune=True)
    alloc.run_once()
    qb.finish("dead", swarm_seeds=0)
    add_to_feed(alloc, "rarer", 3)
    alloc.seeders = lambda ih, tr: 0
    assert alloc.run_once()["pruned"] == []
    assert names(qb) == ["dead"]


def test_no_prune_when_pinned(tmp_path):
    alloc, qb = setup(tmp_path, {"pinned": 5}, {"pinned": 30}, max_storage=6 * GB, prune=True)
    feeds = open(alloc.cfg.feeds_file).read().replace("https://", "keep https://")
    open(alloc.cfg.feeds_file, "w").write(feeds)
    alloc.run_once()
    qb.finish("pinned", 30)
    assert "alexandria-keep" in qb.by_name("pinned")["tags"]
    add_to_feed(alloc, "r", 3)
    alloc.seeders = lambda ih, tr: 0
    assert alloc.run_once()["pruned"] == []
    assert names(qb) == ["pinned"]


def big_magnet(tmp_path, **kw):
    magnet = "magnet:?xt=urn:btih:" + "ee" * 20 + "&dn=mystery"
    alloc, qb = setup(tmp_path, {"small": 1}, {"small": 2}, feed_extra=[magnet], max_storage=4 * GB, **kw)
    alloc.run_once()
    assert "magnet" in names(qb) and "small" in names(qb)
    qb.items["ee" * 20].update(size=8 * GB, total_size=8 * GB, amount_left=8 * GB,
                               state="downloading")   # metadata arrived: too big
    return alloc, qb


def test_over_quota_default_stops_and_keeps_files(tmp_path):
    alloc, qb = big_magnet(tmp_path)
    summary = alloc.run_once()
    assert summary["over_quota"] == ["magnet"] and qb.deleted == []
    assert qb.items["ee" * 20]["state"] == "stoppedDL"
    row = alloc.db.get("ee" * 20)
    assert row["status"] == "stopped" and row["hold"] == "over quota" and row["size"] == 8 * GB
    assert alloc.run_once()["over_quota"] == []       # stays stopped, not stopped again
    alloc.cfg.max_storage = 20 * GB                   # you raise the quota
    assert alloc.run_once()["restarted"] == ["magnet"]
    assert qb.items["ee" * 20]["state"] == "downloading"
    assert alloc.db.get("ee" * 20)["hold"] is None


def test_over_quota_remove_takes_unfinished_first(tmp_path):
    alloc, qb = big_magnet(tmp_path, over_quota="remove")
    qb.finish("small", swarm_seeds=0)
    summary = alloc.run_once()
    assert summary["over_quota"] == ["magnet"] and names(qb) == ["small"]
    assert alloc.db.get("ee" * 20)["removed_reason"] == "over quota"


def test_over_quota_none_changes_nothing(tmp_path):
    alloc, qb = big_magnet(tmp_path, over_quota="none")
    assert alloc.run_once()["over_quota"] == []
    assert names(qb) == ["magnet", "small"] and qb.items["ee" * 20]["state"] == "downloading"


def test_hand_removed_torrent_is_not_added_back_until_allowed(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1}, max_storage=5 * GB)
    alloc.run_once()
    h = qb.by_name("a")["hash"]
    qb.delete([h])                                    # you delete it in the WebUI
    assert alloc.run_once()["added"] == []
    row = alloc.db.get(h)
    assert row["status"] == "removed" and row["removed_reason"] == "removed outside the allocator"
    assert alloc.db.forget_removal(h)
    assert alloc.run_once()["added"] == ["a"]


def test_moved_to_other_category_is_left_alone(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1}, max_storage=5 * GB)
    alloc.run_once()
    qb.by_name("a")["category"] = "movies"
    alloc.run_once()
    assert alloc.db.get(qb.by_name("a")["hash"])["removed_reason"] == "moved to another category"
    assert len(qb.items) == 1


def test_torrent_put_in_category_by_hand_is_tracked(tmp_path):
    alloc, qb = setup(tmp_path, {}, {}, max_storage=5 * GB)
    qb.items["ab" * 20] = {"hash": "ab" * 20, "name": "manual", "size": GB, "total_size": GB,
                           "amount_left": 0, "progress": 1, "num_complete": 0, "category": CAT,
                           "tags": "alexandria-keep", "added_on": 1, "state": "stalledUP"}
    alloc.run_once()
    row = alloc.db.get("ab" * 20)
    assert row["source"] == "qbittorrent" and row["status"] == "seeding" and row["keep"] == 1


def test_cli_status_and_list(tmp_path, capsys, monkeypatch):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 3}, max_storage=5 * GB)
    alloc.run_once()
    alloc.db.close()
    assert app.cli(alloc.cfg, ["status"]) == 0
    assert app.cli(alloc.cfg, ["list"]) == 0
    assert app.cli(alloc.cfg, ["events", "5"]) == 0
    out = capsys.readouterr().out
    assert "added" in out and "1.00 GB" in out and app._fmt_size(5 * 1024 ** 2) == "5.00 MB" and " a" in out


def test_client_status_mapping():
    cs = app.client_status
    assert cs({"state": "stalledUP", "progress": 1, "total_size": 5}) == "seeding"
    assert cs({"state": "uploading", "progress": 1, "total_size": 5}) == "seeding"
    assert cs({"state": "stalledDL", "progress": 0.2, "total_size": 5}) == "downloading"
    assert cs({"state": "metaDL", "progress": 0, "total_size": -1}) == "added"
    assert cs({"state": "stoppedUP", "progress": 1, "total_size": 5}) == "stopped"
    assert cs({"state": "pausedDL", "progress": 0, "total_size": 5}) == "stopped"
    assert cs({"state": "missingFiles", "progress": 1, "total_size": 5}) == "error"


def test_bad_over_quota_action_is_rejected():
    import pytest
    with pytest.raises(ValueError):
        app.Config(over_quota="delete-everything")


def test_statedb_blocked_cooldown(tmp_path):
    clock = {"t": 0}
    db = StateDB(str(tmp_path / "x.db"), now=lambda: clock["t"])
    db.set_status("aa" * 20, "removed", removed_at=0, removed_reason="over quota")
    assert db.blocked("aa" * 20, cooldown=100)
    clock["t"] = 101
    assert db.blocked("aa" * 20, cooldown=100) is None


def test_fewest_covering_prefers_one_big_torrent():
    small = {"hash": "s", "total_size": 1 * GB, "added_on": 2}
    big = {"hash": "b", "total_size": 8 * GB, "added_on": 1}
    huge = {"hash": "h", "total_size": 20 * GB, "added_on": 3}
    assert app.fewest_covering([small, big, huge], 5 * GB) == [big]
    assert app.fewest_covering([small, big], 9 * GB) == [big, small]
    assert app.fewest_covering([small], 9 * GB) == [small]
    assert app.fewest_covering([], GB) == []


def test_over_quota_stops_the_one_big_torrent_not_several_small(tmp_path):
    alloc, qb = setup(tmp_path, {"s1": 1, "s2": 1, "big": 6}, {"s1": 3, "s2": 3, "big": 3},
                      max_storage=10 * GB)
    alloc.run_once()
    alloc.cfg.max_storage = 4 * GB
    assert alloc.run_once()["over_quota"] == ["big"]


def test_remove_mode_also_takes_torrents_it_stopped_earlier(tmp_path):
    alloc, qb = big_magnet(tmp_path)
    alloc.run_once()                                  # default: stopped
    assert qb.items["ee" * 20]["state"] == "stoppedDL"
    alloc.cfg.over_quota = "remove"
    qb.finish("small", swarm_seeds=0)
    assert alloc.run_once()["over_quota"] == ["magnet"]
    assert names(qb) == ["small"]                     # the dead finished one stays


def test_disk_that_reports_no_size_falls_back_to_quota(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1, "b": 1}, {"a": 1, "b": 2}, max_storage=10 * GB)
    alloc.disk_free = lambda: None
    assert sorted(alloc.run_once()["added"]) == ["a", "b"]


def test_zero_size_mount_detected(tmp_path, monkeypatch):
    import collections
    Usage = collections.namedtuple("Usage", "total used free")
    monkeypatch.setattr(app.shutil, "disk_usage", lambda p: Usage(0, 0, 0))
    assert app._disk_free(str(tmp_path)) is None
    monkeypatch.setattr(app.shutil, "disk_usage", lambda p: Usage(100, 40, 60))
    assert app._disk_free(str(tmp_path)) == 60


# ------------------------------------------------------------ bandwidth limits
def test_speed_limits_from_env_are_applied_at_start(tmp_path, monkeypatch):
    monkeypatch.setenv("QBIT_DOWNLOAD_LIMIT", "5MiB")
    monkeypatch.setenv("QBIT_UPLOAD_LIMIT", "20Mbit")
    monkeypatch.setenv("QBIT_ALT_UPLOAD_LIMIT", "512")
    monkeypatch.setenv("QBIT_ALT_SCHEDULE", "18:00-23:30")
    monkeypatch.setenv("QBIT_ALT_DAYS", "sunday")
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1})
    alloc.run_once()
    p = qb.prefs
    assert (p["dl_limit"], p["up_limit"], p["alt_up_limit"], p["alt_dl_limit"]) == \
        (5 * 1024 * 1024, 2441 * 1024, 512 * 1024, 0)
    assert p["scheduler_enabled"] is True
    assert (p["schedule_from_hour"], p["schedule_to_hour"], p["schedule_to_min"],
            p["scheduler_days"]) == (18, 23, 30, 9)
    assert p["max_ratio_enabled"] is False          # the archive settings still apply


def test_no_limits_set_means_no_limit(tmp_path, monkeypatch):
    for k in bandwidth.KEYS:
        monkeypatch.delenv(k, raising=False)
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1})
    alloc.run_once()
    assert (qb.prefs["dl_limit"], qb.prefs["up_limit"]) == (0, 0)
    assert qb.prefs["scheduler_enabled"] is False


def test_bad_limit_stops_the_controller_with_a_clear_message(monkeypatch, caplog):
    monkeypatch.setenv("QBIT_UPLOAD_LIMIT", "5 megs")
    monkeypatch.setenv("QBIT_PASS", "x")
    assert app.main([]) == 1
    assert "QBIT_UPLOAD_LIMIT" in caplog.text


@pytest.mark.parametrize("raw,expected", [
    ("", 0), ("0", 0), ("off", 0), ("2048", 2048 * 1024), ("2MiB", 2 * 1024 ** 2),
    ("2 MiB/s", 2 * 1024 ** 2), ("1.5MB", 1465 * 1024), ("20Mbit", 2441 * 1024),
    ("20mbps", 2441 * 1024), ("500kbps", 61 * 1024), ("750KiB", 750 * 1024), ("0.1", 1024),
])
def test_parse_speed(raw, expected):
    assert bandwidth.parse_speed("X", raw) == expected


@pytest.mark.parametrize("raw", ["fast", "5x", "-5", "1e3", "2MiBps"])
def test_parse_speed_rejects(raw):
    with pytest.raises(bandwidth.BandwidthError):
        bandwidth.parse_speed("X", raw)


@pytest.mark.parametrize("raw", ["17:00", "25:00-26:00", "17:00-17:00", "5pm-11pm"])
def test_parse_schedule_rejects(raw):
    with pytest.raises(bandwidth.BandwidthError):
        bandwidth.parse_schedule(raw)


def test_describe():
    p = bandwidth.preferences({"QBIT_DOWNLOAD_LIMIT": "40Mbit", "QBIT_ALT_SCHEDULE": "17:00-23:00",
                               "QBIT_ALT_DOWNLOAD_LIMIT": "10Mbit"}.get)
    assert bandwidth.describe(p) == ("download 4.8 MiB/s (40 Mbit/s), upload no limit; from 17:00 "
                                     "to 23:00 every day: download 1.2 MiB/s (10 Mbit/s), "
                                     "upload no limit")


# ------------------------------------------------------------ hard free-space floor
def test_disk_floor_stops_downloads_and_adds_nothing(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1, "b": 1}, {"a": 1, "b": 2}, max_storage=100 * GB,
                      disk_floor=10 * GB, max_adds=1)
    assert alloc.run_once()["added"] == ["a"]
    qb.finish("a", swarm_seeds=1)
    add_to_feed(alloc, "c", 1)
    qb.add(category=CAT, tags=[CAT], save_path="x/complete",
           torrent_bytes=make_torrent("d", GB))         # a download in progress
    published = []
    alloc.write_manifest = lambda: published.append(1)
    alloc.disk_free = lambda: 9 * GB                    # something else fills the drive
    summary = alloc.run_once()
    assert summary["added"] == [] and summary["held_for_disk"] == ["d"]
    assert "library folder 9.00 GB free" in summary["disk_low"]
    assert qb.by_name("d")["state"] == "stoppedDL"
    assert qb.by_name("a")["state"] != "stoppedUP"      # finished ones keep seeding
    assert alloc.db.get(qb.by_name("d")["hash"])["hold"] == "disk floor"
    assert published == []                              # no IPFS add, no peer reads
    assert alloc.run_once()["held_for_disk"] == []      # already stopped, not again
    alloc.disk_free = lambda: 12 * GB                   # over the floor, not by enough
    assert alloc.run_once()["restarted"] == []
    alloc.disk_free = lambda: 40 * GB
    summary = alloc.run_once()
    assert summary["restarted"] == ["d"] and summary["added"]
    assert qb.by_name("d")["state"] == "downloading" and published


def test_disk_floor_watches_the_database_folder_too(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1}, max_storage=100 * GB, disk_floor=10 * GB)
    alloc.state_free = lambda: 2 * GB
    summary = alloc.run_once()
    assert summary["added"] == [] and "database folder 2.00 GB free" in summary["disk_low"]


def test_disk_floor_off_or_unmeasurable(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 1}, max_storage=100 * GB, disk_floor=0)
    alloc.state_free = lambda: 1
    assert alloc.run_once()["added"] == ["a"]
    (tmp_path / "2").mkdir()
    alloc, qb = setup(tmp_path / "2", {"a": 1}, {"a": 1}, max_storage=100 * GB)
    alloc.disk_free = alloc.state_free = lambda: None   # mounts that report no size
    assert alloc.run_once()["added"] == ["a"]
