"""Offline tests for the ATor descriptor-only fetcher."""
import hashlib
import json
import re

import pytest
import requests

import descriptor_fetch as df
from torrentmeta import _raw_info_dict, bencode


def make_torrent(name="item", length=7, *, v2=False, hybrid=False):
    info = {"name": name, "piece length": 16 * 1024}
    if v2 or hybrid:
        info.update({"meta version": 2, "file tree": {
            name: {"": {"length": length, "pieces root": b"r" * 32}}
        }})
    if not v2 or hybrid:
        info.update({"length": length, "pieces": b"p" * 20})
    return bencode({"info": info})


def v1_hash(data):
    return hashlib.sha1(_raw_info_dict(data)).hexdigest()


def make_record(name, data=None, **changes):
    record = {
        "url": f"https://descriptors.test/{name}.torrent",
        "display_name": name,
        "data_size": 100,
        "torrent_size": len(data) if data is not None else 10,
        "num_files": 1,
        "top_level_group_name": "managed_by_aa",
        "group_name": "test",
        "obsolete": False,
        "embargo": False,
        "seeders": 3,
        "leechers": 1,
        "completed": 2,
        "magnet_link": "magnet:?xt=urn:btih:unused",
    }
    if data is not None:
        record["btih"] = v1_hash(data)
    record.update(changes)
    return record


def write_catalogue(tmp_path, records):
    path = tmp_path / "catalogue.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    return str(path)


class FakeResponse:
    def __init__(self, data=b"", *, status=200, headers=None, chunks=None):
        self.data = data
        self.status_code = status
        self.headers = {"Content-Length": str(len(data))} if headers is None else headers
        self.chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def iter_content(self, chunk_size):
        if self.chunks is not None:
            yield from self.chunks
        else:
            for offset in range(0, len(self.data), chunk_size):
                yield self.data[offset:offset + chunk_size]


class FakeHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, *, stream, timeout, allow_redirects=True):
        self.calls.append({"url": url, "stream": stream, "timeout": timeout,
                           "allow_redirects": allow_redirects})
        assert stream is True
        result = self.routes.get(url)
        if result is None:
            raise AssertionError(f"unexpected network request: {url}")
        if isinstance(result, Exception):
            raise result
        if isinstance(result, bytes):
            return FakeResponse(result)
        return result


def install_http(monkeypatch, routes):
    http = FakeHTTP(routes)
    monkeypatch.setattr(df.requests, "get", http)
    return http


def test_default_catalogue_is_current_ator_url():
    assert df.DEFAULT_CATALOGUE == (
        "https://raw.githubusercontent.com/Project-ELYX/ATor/main/torrentlist_combined.json"
    )


def read_manifest(output):
    return json.loads((output / "manifest.json").read_text(encoding="utf-8"))


def test_v1_success_provenance_and_valid_cache_reuse(tmp_path, monkeypatch, capsys):
    raw = make_torrent("payload.bin", 123)
    record = make_record("Collection Alpha.torrent", raw)
    catalogue = write_catalogue(tmp_path, [record])
    output = tmp_path / "cache"
    http = install_http(monkeypatch, {record["url"]: raw})
    args = ["--catalogue", catalogue, "--output", str(output),
            "--connect-timeout", "3", "--read-timeout", "4"]

    assert df.main(args) == 0
    first = read_manifest(output)
    assert first["summary"] == {
        "catalogue_records": 1, "selected": 1, "cached": 1, "downloaded": 1,
        "reused": 0, "failed": 0,
        "skipped": {"filtered": 0, "unknown_size": 0, "over_budget": 0},
        "planned_data_size": 100, "planned_torrent_size": len(raw),
    }
    item = first["items"][0]
    assert item["status"] == "downloaded"
    assert item["record"] == record
    assert item["record"]["magnet_link"].startswith("magnet:")
    assert item["descriptor"] == {
        "version": "v1", "infohash_v1": v1_hash(raw), "infohash_v2": None,
        "identity": v1_hash(raw), "name": "payload.bin",
    }
    assert item["path"] == f"Collection Alpha--{v1_hash(raw)}.torrent"
    assert (output / item["path"]).read_bytes() == raw
    assert first["catalogue_url"] == catalogue
    assert first["catalogue_retrieved_at"].endswith("Z")
    assert http.calls[0]["timeout"] == (3.0, 4.0)
    assert json.loads(capsys.readouterr().out) == first["summary"]

    assert df.main(args) == 0
    second = read_manifest(output)
    assert second["summary"]["cached"] == 1
    assert second["summary"]["reused"] == 1
    assert second["summary"]["downloaded"] == 0
    assert len(http.calls) == 1
    assert not list(output.glob("*.part"))


def test_invalid_cache_is_downloaded_again(tmp_path, monkeypatch):
    raw = make_torrent()
    record = make_record("item", raw)
    catalogue = write_catalogue(tmp_path, [record])
    output = tmp_path / "cache"
    http = install_http(monkeypatch, {record["url"]: raw})
    args = ["--catalogue", catalogue, "--output", str(output)]
    assert df.main(args) == 0
    path = output / read_manifest(output)["items"][0]["path"]
    path.write_bytes(b"broken")

    assert df.main(args) == 0
    assert read_manifest(output)["items"][0]["status"] == "downloaded"
    assert path.read_bytes() == raw
    assert len(http.calls) == 2


def test_btih_mismatch_does_not_lose_other_success(tmp_path, monkeypatch):
    good = make_torrent("good")
    bad = make_torrent("bad")
    mismatch = make_record("a-mismatch", bad, btih="0" * 40)
    valid = make_record("z-good", good)
    catalogue = write_catalogue(tmp_path, [mismatch, valid])
    output = tmp_path / "cache"
    install_http(monkeypatch, {mismatch["url"]: bad, valid["url"]: good})

    assert df.main(["--catalogue", catalogue, "--output", str(output)]) == 1
    manifest = read_manifest(output)
    assert manifest["summary"]["failed"] == 1
    assert manifest["summary"]["downloaded"] == 1
    failed, succeeded = manifest["items"]
    assert "does not match descriptor" in failed["error"]
    assert succeeded["status"] == "downloaded"
    assert (output / succeeded["path"]).is_file()
    assert not list(output.glob("*.part"))


def test_malformed_http_and_both_oversize_checks_continue(tmp_path, monkeypatch):
    good = make_torrent("good")
    records = [
        make_record("a-actual-oversize", good, url="https://test/actual", torrent_size=1),
        make_record("b-good", good, url="https://test/good"),
        make_record("c-header-oversize", good, url="https://test/header", torrent_size=1),
        make_record("d-http", good, url="https://test/http", torrent_size=1),
        make_record("e-malformed", good, url="https://test/malformed", torrent_size=1),
    ]
    catalogue = write_catalogue(tmp_path, records)
    output = tmp_path / "cache"
    limit = len(good)
    install_http(monkeypatch, {
        "https://test/actual": FakeResponse(good + b"x", headers={}),
        "https://test/good": good,
        "https://test/header": FakeResponse(b"x", headers={"Content-Length": str(limit + 1)}),
        "https://test/http": FakeResponse(b"missing", status=404),
        "https://test/malformed": b"not bencode",
    })

    assert df.main(["--catalogue", catalogue, "--output", str(output),
                    "--max-descriptor-size", str(limit)]) == 1
    manifest = read_manifest(output)
    assert manifest["summary"]["downloaded"] == 1
    assert manifest["summary"]["failed"] == 4
    errors = {item["record"]["display_name"]: item["error"]
              for item in manifest["items"] if item["status"] == "failed"}
    assert "exceeds" in errors["a-actual-oversize"]
    assert "Content-Length" in errors["c-header-oversize"]
    assert "HTTPError" in errors["d-http"]
    assert "ValueError" in errors["e-malformed"]
    good_item = next(i for i in manifest["items"] if i["record"]["display_name"] == "b-good")
    assert (output / good_item["path"]).read_bytes() == good
    assert not list(output.glob("*.part"))


def test_filters_defaults_repeatable_names_and_unknown_seeders(tmp_path, monkeypatch):
    raw = make_torrent()
    records = [
        make_record("Alpha One", raw, seeders=5),
        make_record("ALPHA Two", raw, seeders=1),
        make_record("Beta", raw, seeders=None),
        make_record("Old Alpha", raw, obsolete=True, seeders=9),
        make_record("Secret Alpha", raw, embargo=True, seeders=9),
    ]
    catalogue = write_catalogue(tmp_path, records)
    output = tmp_path / "cache"
    install_http(monkeypatch, {r["url"]: raw for r in records})
    args = ["--catalogue", catalogue, "--output", str(output),
            "--name", "alpha", "--name", "BETA", "--min-seeders", "2"]

    assert df.main(args) == 0
    manifest = read_manifest(output)
    assert [i["record"]["display_name"] for i in manifest["items"]] == ["Alpha One", "Beta"]
    assert manifest["configuration"]["names"] == ["alpha", "BETA"]

    assert df.main(args + ["--include-obsolete", "--include-embargo"]) == 0
    included = read_manifest(output)
    assert [i["record"]["display_name"] for i in included["items"]] == [
        "Alpha One", "Beta", "Old Alpha", "Secret Alpha"
    ]


def test_deterministic_aggregate_limits_count_and_unknown_sizes(tmp_path, monkeypatch):
    raw = make_torrent()
    records = [
        make_record("C", raw, data_size=8, torrent_size=8),
        make_record("A", raw, data_size=4, torrent_size=4),
        make_record("B", raw, data_size=6, torrent_size=6),
        make_record("Unknown", raw, data_size=None, torrent_size=None),
    ]
    catalogue = write_catalogue(tmp_path, records)
    output = tmp_path / "cache"
    install_http(monkeypatch, {r["url"]: raw for r in records})
    args = ["--catalogue", catalogue, "--output", str(output),
            "--max-data-size", "10", "--max-torrent-size", "10", "--max-torrents", "3"]

    assert df.main(args) == 0
    manifest = read_manifest(output)
    assert [i["record"]["display_name"] for i in manifest["items"]] == ["A", "B"]
    assert manifest["summary"]["planned_data_size"] == 10
    assert manifest["summary"]["skipped"]["unknown_size"] == 1
    assert manifest["summary"]["skipped"]["over_budget"] == 1

    assert df.main(["--catalogue", catalogue, "--output", str(output), "--max-torrents", "0"]) == 0
    empty = read_manifest(output)
    assert empty["summary"]["selected"] == 0 and empty["items"] == []


def test_safe_unique_filenames_and_md5_stem_semantics(tmp_path, monkeypatch):
    first = make_torrent("first")
    second = make_torrent("second")
    md5_raw = make_torrent("md5")
    records = [
        make_record("../../collision.torrent", first, url="https://test/first"),
        make_record("../../collision.torrent", second, url="https://test/second"),
        make_record("a" * 32 + ".torrent", md5_raw, url="https://test/md5"),
    ]
    catalogue = write_catalogue(tmp_path, records)
    output = tmp_path / "cache"
    install_http(monkeypatch, {"https://test/first": first, "https://test/second": second,
                               "https://test/md5": md5_raw})

    assert df.main(["--catalogue", catalogue, "--output", str(output)]) == 0
    manifest = read_manifest(output)
    names = [item["path"] for item in manifest["items"]]
    assert len(set(names)) == 3
    assert all(".." not in name and "/" not in name and "\\" not in name for name in names)
    assert all((output / name).parent == output for name in names)
    md5_name = next(name for name in names if name.startswith("a" * 32))
    assert not re.fullmatch(r"[0-9a-fA-F]{32}", md5_name[:-len(".torrent")])
    assert not (tmp_path / "collision.torrent").exists()


def test_manifest_failures_and_fatal_exit_codes(tmp_path, monkeypatch, capsys):
    output = tmp_path / "cache"
    magnet_only = make_record("magnet only", url=None)
    catalogue = write_catalogue(tmp_path, [magnet_only])
    http = install_http(monkeypatch, {})
    assert df.main(["--catalogue", catalogue, "--output", str(output)]) == 1
    manifest = read_manifest(output)
    assert manifest["summary"]["failed"] == 1
    assert "no direct HTTP(S)" in manifest["items"][0]["error"]
    assert manifest["items"][0]["record"]["magnet_link"].startswith("magnet:")
    assert http.calls == []

    assert df.main(["--catalogue", str(tmp_path / "missing.json"),
                    "--output", str(output)]) == 2
    assert "cannot read catalogue" in capsys.readouterr().err
    malformed = tmp_path / "malformed.json"
    malformed.write_text("not json", encoding="utf-8")
    assert df.main(["--catalogue", str(malformed), "--output", str(output)]) == 2
    with pytest.raises(SystemExit) as exc:
        df.main(["--catalogue", catalogue, "--output", str(output), "--max-torrents", "-1"])
    assert exc.value.code == 2


def test_remote_catalogue_is_also_bounded_and_uses_timeouts(tmp_path, monkeypatch):
    raw = make_torrent()
    record = make_record("item", raw)
    source = "https://catalogue.test/records.json"
    catalogue_bytes = json.dumps([record]).encode()
    output = tmp_path / "cache"
    http = install_http(monkeypatch, {source: catalogue_bytes, record["url"]: raw})

    assert df.main(["--catalogue", source, "--output", str(output),
                    "--max-catalogue-size", str(len(catalogue_bytes)),
                    "--connect-timeout", "2", "--read-timeout", "5"]) == 0
    assert http.calls[0]["timeout"] == (2.0, 5.0)
    assert read_manifest(output)["catalogue_url"] == source


def test_catalogue_actual_byte_limit_is_fatal(tmp_path, monkeypatch):
    source = "https://catalogue.test/records.json"
    output = tmp_path / "cache"
    install_http(monkeypatch, {source: FakeResponse(b"[]extra", headers={})})
    assert df.main(["--catalogue", source, "--output", str(output),
                    "--max-catalogue-size", "2"]) == 2
    assert not (output / "manifest.json").exists()


@pytest.mark.parametrize("hybrid", [False, True])
def test_v2_and_hybrid_identities(tmp_path, monkeypatch, hybrid):
    raw = make_torrent("v2-item", v2=not hybrid, hybrid=hybrid)
    changes = {"btih": v1_hash(raw)} if hybrid else {"btih": None}
    record = make_record("v2-item", raw, **changes)
    catalogue = write_catalogue(tmp_path, [record])
    output = tmp_path / "cache"
    install_http(monkeypatch, {record["url"]: raw})

    assert df.main(["--catalogue", catalogue, "--output", str(output)]) == 0
    item = read_manifest(output)["items"][0]
    expected_v1 = v1_hash(raw) if hybrid else None
    expected_v2 = hashlib.sha256(_raw_info_dict(raw)).hexdigest()
    assert item["descriptor"]["version"] == ("hybrid" if hybrid else "v2")
    assert item["descriptor"]["infohash_v1"] == expected_v1
    assert item["descriptor"]["infohash_v2"] == expected_v2
    assert item["descriptor"]["identity"] == (expected_v1 or expected_v2)
    assert item["path"].endswith("--" + (expected_v1 or expected_v2) + ".torrent")


def test_pure_v2_cannot_satisfy_a_v1_catalogue_btih(tmp_path, monkeypatch):
    raw = make_torrent("v2-only", v2=True)
    record = make_record("v2-only", raw, btih="a" * 40)
    catalogue = write_catalogue(tmp_path, [record])
    install_http(monkeypatch, {record["url"]: raw})
    assert df.main(["--catalogue", catalogue, "--output", str(tmp_path / "cache")]) == 1
    item = read_manifest(tmp_path / "cache")["items"][0]
    assert "no v1 identity" in item["error"]


def test_hybrid_v2_catalogue_hash_reuses_v1_named_cache(tmp_path, monkeypatch):
    raw = make_torrent("hybrid-v2", hybrid=True)
    expected_v1 = v1_hash(raw)
    expected_v2 = hashlib.sha256(_raw_info_dict(raw)).hexdigest()
    record = make_record("hybrid-v2", raw, btih=expected_v2)
    catalogue = write_catalogue(tmp_path, [record])
    output = tmp_path / "cache"
    http = install_http(monkeypatch, {record["url"]: raw})
    args = ["--catalogue", catalogue, "--output", str(output)]

    assert df.main(args) == 0
    first = read_manifest(output)
    assert first["items"][0]["status"] == "downloaded"
    assert first["items"][0]["path"] == f"hybrid-v2--{expected_v1}.torrent"
    assert first["items"][0]["descriptor"]["infohash_v2"] == expected_v2

    assert df.main(args) == 0
    second = read_manifest(output)
    assert second["items"][0]["status"] == "reused"
    assert second["items"][0]["path"] == first["items"][0]["path"]
    assert second["summary"]["reused"] == 1
    assert second["summary"]["downloaded"] == 0
    assert len(http.calls) == 1
    assert not list(output.glob("*.part"))


def test_cache_discovery_rejects_ambiguous_valid_candidates(tmp_path):
    record = make_record("same", btih=None)
    [selection] = df.select_records([record])[0]
    for name in ("first", "second"):
        raw = make_torrent(name)
        path = tmp_path / f"same--{v1_hash(raw)}.torrent"
        path.write_bytes(raw)

    assert df._find_cache(selection, tmp_path, 1024 * 1024, True) is None


SNAPSHOT = "20261210000000"


def test_wayback_effective_url_only_rewrites_annas_descriptors():
    original = "https://annas-archive.gl/dyn/small_file/torrents/collection.torrent"
    replay = f"https://web.archive.org/web/{SNAPSHOT}id_/{original}"

    assert df._effective_url(original, None) == original
    assert df._effective_url(original, SNAPSHOT) == replay

    unchanged = [
        "https://descriptors.test/collection.torrent",
        "http://annas-archive.gl/dyn/small_file/torrents/collection.torrent",
        "https://annas-archive.gl/other/collection.torrent",
        "https://annas-archive.gl/dyn/small_file/torrents/collection.json",
        "https://annas-archive.gl:443/dyn/small_file/torrents/collection.torrent",
    ]
    for url in unchanged:
        assert df._effective_url(url, SNAPSHOT) == url


@pytest.mark.parametrize("snapshot", ["2026121000000", "202612100000000", "2026121000000a"])
def test_wayback_snapshot_cli_requires_14_digits(tmp_path, snapshot):
    catalogue = write_catalogue(tmp_path, [])
    output = tmp_path / "cache"
    with pytest.raises(SystemExit) as exc:
        df.main(["--catalogue", catalogue, "--output", str(output),
                 "--wayback-snapshot", snapshot])
    assert exc.value.code == 2
    assert not output.exists()


def test_wayback_rejects_redirect_to_original_host(tmp_path, monkeypatch):
    raw = make_torrent("payload.bin", 123)
    original = "https://annas-archive.gl/dyn/small_file/torrents/collection.torrent"
    record = make_record("Collection", raw, url=original)
    catalogue = write_catalogue(tmp_path, [record])
    output = tmp_path / "cache"
    replay = f"{df.WAYBACK_PREFIX}{SNAPSHOT}id_/{original}"
    http = install_http(monkeypatch, {
        replay: FakeResponse(status=302, headers={"Location": original}),
    })

    args = ["--catalogue", catalogue, "--output", str(output),
            "--wayback-snapshot", SNAPSHOT, "--connect-timeout", "2",
            "--read-timeout", "6"]
    assert df.main(args) == 1
    item = read_manifest(output)["items"][0]
    assert item["status"] == "failed"
    assert item["effective_url"] == replay
    assert "rejected Wayback redirect" in item["error"]
    assert original in item["error"]
    assert [call["url"] for call in http.calls] == [replay]
    assert http.calls[0]["allow_redirects"] is False
    assert http.calls[0]["timeout"] == (2.0, 6.0)
    assert not list(output.glob("*.torrent"))
    assert not list(output.glob("*.part"))


def test_wayback_success_provenance_and_cache_reuse(tmp_path, monkeypatch):
    raw = make_torrent("payload.bin", 123)
    original = "https://annas-archive.gl/dyn/small_file/torrents/collection.torrent"
    record = make_record("Collection", raw, url=original)
    catalogue = write_catalogue(tmp_path, [record])
    output = tmp_path / "cache"
    replay = f"{df.WAYBACK_PREFIX}{SNAPSHOT}id_/{original}"
    final_url = f"{df.WAYBACK_PREFIX}20261210000001id_/{original}"
    relative_location = f"/web/20261210000001id_/{original}"
    http = install_http(monkeypatch, {
        replay: FakeResponse(status=302, headers={"Location": relative_location}),
        final_url: raw,
    })
    args = ["--catalogue", catalogue, "--output", str(output),
            "--wayback-snapshot", SNAPSHOT, "--connect-timeout", "3",
            "--read-timeout", "4"]

    assert df.main(args) == 0
    first = read_manifest(output)
    item = first["items"][0]
    assert item["status"] == "downloaded"
    assert item["record"] == record
    assert item["record"]["url"] == original
    assert item["effective_url"] == replay
    assert item["final_url"] == final_url
    assert item["descriptor"]["identity"] == v1_hash(raw)
    assert item["descriptor"]["infohash_v1"] == v1_hash(raw)
    assert (output / item["path"]).read_bytes() == raw
    assert first["configuration"]["wayback_snapshot"] == SNAPSHOT
    assert [call["url"] for call in http.calls] == [replay, final_url]
    assert all(call["allow_redirects"] is False for call in http.calls)
    assert all(call["timeout"] == (3.0, 4.0) for call in http.calls)

    assert df.main(args) == 0
    second = read_manifest(output)
    reused = second["items"][0]
    assert reused["status"] == "reused"
    assert reused["effective_url"] == replay
    assert "final_url" not in reused
    assert second["summary"]["reused"] == 1
    assert len(http.calls) == 2
    assert not list(output.glob("*.part"))
