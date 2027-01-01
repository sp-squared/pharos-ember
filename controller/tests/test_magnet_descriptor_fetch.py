"""Offline tests for sequential, resumable v1 magnet metadata fetches."""
import base64
import hashlib
import json

import pytest

import magnet_descriptor_fetch as mf
from torrentmeta import _raw_info_dict, bencode


HASH_A = "0123456789abcdef0123456789abcdef01234567"
HASH_B = "abcdef0123456789abcdef0123456789abcdef01"


def make_torrent(name="item", length=7):
    return bencode({"info": {
        "name": name, "length": length, "piece length": 16 * 1024,
        "pieces": b"p" * 20,
    }})


def v1_hash(data):
    return hashlib.sha1(_raw_info_dict(data)).hexdigest()


def magnet(infohash=HASH_A, name="item"):
    return f"magnet:?xt=urn:btih:{infohash}&dn={name}"


def write_magnets(tmp_path, lines, name="magnets.txt"):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def dummy_executable(tmp_path):
    path = tmp_path / "dummy-aria2c.exe"
    path.write_bytes(b"offline test double; never executed")
    path.chmod(0o755)
    return path


def read_manifest(output):
    return json.loads((output / "manifest.json").read_text(encoding="utf-8"))


def assert_no_part_files(output):
    assert list(output.rglob("*.part")) == []


def successful_runner(raw, calls):
    def run(executable, scratch, magnet_uri, timeout):
        calls.append({"executable": executable, "scratch": scratch,
                      "magnet": magnet_uri, "timeout": timeout})
        (scratch / "aria2.log").write_text("metadata complete\n", encoding="utf-8")
        (scratch / "result.torrent").write_bytes(raw)
        return {"returncode": 0, "timed_out": False, "log": str(scratch / "aria2.log")}
    return run


def test_read_magnets_hex_base32_comments_and_cross_encoding_duplicates(tmp_path):
    base32 = base64.b32encode(bytes.fromhex(HASH_A)).decode("ascii")
    upper_hex_uri = magnet(HASH_A.upper(), "First+Item") + "&tr=udp%3A%2F%2Ftracker.test"
    source = write_magnets(tmp_path, [
        "# comment", "", f"  {upper_hex_uri}  ",
        magnet(base32, "Duplicate"), "   # indented comment",
        magnet(HASH_B, "Second"),
    ])

    items, duplicates = mf.read_magnets(source)

    assert duplicates == 1
    assert [item["line"] for item in items] == [3, 6]
    assert [item["expected_v1"] for item in items] == [HASH_A, HASH_B]
    assert [item["name"] for item in items] == ["First Item", "Second"]
    assert [item["stem"] for item in items] == ["First Item", "Second"]
    assert items[0]["magnet"] == upper_hex_uri
    assert items[0]["expected_v2"] is None


@pytest.mark.parametrize("uri", [
    "not a magnet",
    "https://example.test/item.torrent",
    "magnet:?dn=missing",
    "magnet:?xt=urn:btih:" + "a" * 39,
    "magnet:?xt=urn:btih:" + "a" * 41,
    "magnet:?xt=urn:btih:" + "g" * 40,
    "magnet:?xt=urn:btih:" + "!" * 32,
    "magnet:?xt=urn:btmh:1220" + "a" * 64,
    "magnet:?xt=urn:btih:" + HASH_A + "&xt=urn:btih:" + HASH_B,
])
def test_read_magnets_rejects_invalid_or_ambiguous_input(tmp_path, uri):
    source = write_magnets(tmp_path, ["# valid comment", uri])
    with pytest.raises(mf.MagnetInputError, match="invalid magnet on line 2"):
        mf.read_magnets(source)


def test_build_command_has_exact_metadata_only_flags_and_isolated_paths(tmp_path):
    executable = tmp_path / "dummy aria2c.exe"
    scratch = tmp_path / "isolated scratch"
    uri = magnet()

    assert mf.build_command(executable, scratch, uri) == [
        str(executable), "--no-conf=true", "--bt-metadata-only=true",
        "--bt-save-metadata=true", "--follow-torrent=false", "--enable-rpc=false",
        f"--dht-file-path={scratch / 'dht.dat'}",
        f"--dht-file-path6={scratch / 'dht6.dat'}",
        f"--dir={scratch}", uri,
    ]


def test_dry_run_writes_plan_without_resolving_executable_or_calling_runner(tmp_path):
    source = write_magnets(tmp_path, [magnet(HASH_A, "One"), magnet(HASH_B, "Two"), magnet(HASH_A)])
    output = tmp_path / "run"

    def forbidden_runner(*args):
        raise AssertionError("dry-run must not invoke the runner")

    manifest = mf.fetch_magnets(
        source, output, aria2c="missing-aria2c-is-allowed-in-dry-run",
        execute=False, runner=forbidden_runner,
    )

    assert manifest == read_manifest(output)
    assert manifest["summary"] == {
        "discovered": 3, "selected": 2, "duplicates": 1,
        "downloaded": 0, "reused": 0, "failed": 0, "planned": 2,
    }
    assert [item["status"] for item in manifest["items"]] == ["planned", "planned"]
    assert [item["attempts"] for item in manifest["items"]] == [0, 0]
    assert manifest["configuration"]["metadata_only"] is True
    assert manifest["configuration"]["follow_torrent"] is False
    assert manifest["configuration"]["execute"] is False
    assert not (output / "scratch").exists()
    assert list((output / "descriptors").iterdir()) == []
    assert_no_part_files(output)


def test_successful_execution_and_verified_cache_reuse(tmp_path):
    raw = make_torrent("payload.bin", 123)
    identity = v1_hash(raw)
    uri = magnet(identity, "Collection Alpha.torrent")
    source = write_magnets(tmp_path, [uri])
    output = tmp_path / "run"
    executable = dummy_executable(tmp_path)
    calls = []
    runner = successful_runner(raw, calls)

    first = mf.fetch_magnets(source, output, aria2c=str(executable), timeout=2.5,
                             execute=True, runner=runner)

    assert first["summary"] == {
        "discovered": 1, "selected": 1, "duplicates": 0,
        "downloaded": 1, "reused": 0, "failed": 0, "planned": 0,
    }
    item = first["items"][0]
    assert item["status"] == "downloaded"
    assert item["attempts"] == 1
    assert item["path"] == f"descriptors/Collection Alpha--{identity}.torrent"
    assert item["descriptor"] == {
        "version": "v1", "infohash_v1": identity, "infohash_v2": None,
        "identity": identity, "name": "payload.bin",
    }
    assert item["bytes"] == len(raw)
    assert item["scratch_outputs"] == [
        {"path": "result.torrent", "kind": "file", "bytes": len(raw)}
    ]
    assert (output / item["path"]).read_bytes() == raw
    assert (output / item["log"]).read_text(encoding="utf-8") == "metadata complete\n"
    assert len(calls) == 1
    call = calls[0]
    assert call["executable"] == executable.resolve()
    assert call["scratch"].parent == output / "scratch"
    assert call["magnet"] == uri
    assert call["timeout"] == 2.5

    second = mf.fetch_magnets(source, output, aria2c=str(executable),
                              execute=True, runner=runner)

    reused = second["items"][0]
    assert reused["status"] == "reused"
    assert reused["attempts"] == 1
    assert reused["path"] == item["path"]
    assert "scratch" not in reused
    assert second["summary"]["reused"] == 1
    assert second["summary"]["downloaded"] == 0
    assert len(calls) == 1
    assert read_manifest(output) == second
    assert_no_part_files(output)


def test_timeout_and_failure_retry_increment_attempts_with_fresh_scratch(tmp_path):
    raw = make_torrent("eventual-success")
    identity = v1_hash(raw)
    source = write_magnets(tmp_path, [magnet(identity)])
    output = tmp_path / "run"
    executable = dummy_executable(tmp_path)
    calls = []

    def runner(executable_arg, scratch, magnet_uri, timeout):
        calls.append(scratch)
        (scratch / "aria2.log").write_text(f"attempt {len(calls)}\n", encoding="utf-8")
        result = {"returncode": 0, "timed_out": False, "log": str(scratch / "aria2.log")}
        if len(calls) == 1:
            result.update(returncode=-9, timed_out=True)
        elif len(calls) == 2:
            result["returncode"] = 7
        else:
            (scratch / "result.torrent").write_bytes(raw)
        return result

    args = (source, output)
    kwargs = {"aria2c": str(executable), "execute": True, "runner": runner, "timeout": 4}
    first = mf.fetch_magnets(*args, **kwargs)
    second = mf.fetch_magnets(*args, **kwargs)
    third = mf.fetch_magnets(*args, **kwargs)

    first_item = first["items"][0]
    second_item = second["items"][0]
    third_item = third["items"][0]
    assert first_item["status"] == second_item["status"] == "failed"
    assert first_item["attempts"] == 1
    assert second_item["attempts"] == 2
    assert third_item["status"] == "downloaded"
    assert third_item["attempts"] == 3
    assert "TimeoutError" in first_item["error"]
    assert "exited with status 7" in second_item["error"]
    assert len(set(calls)) == 3
    assert [output / first_item["scratch"], output / second_item["scratch"],
            output / third_item["scratch"]] == calls
    assert all((scratch / "aria2.log").is_file() for scratch in calls)
    assert (output / third_item["path"]).read_bytes() == raw
    assert_no_part_files(output)


def test_wrong_infohash_is_rejected_and_good_magnet_still_runs(tmp_path):
    expected_raw = make_torrent("expected")
    wrong_raw = make_torrent("wrong")
    good_raw = make_torrent("good")
    expected_identity = v1_hash(expected_raw)
    good_identity = v1_hash(good_raw)
    expected_uri = magnet(expected_identity, "Mismatch")
    good_uri = magnet(good_identity, "Good")
    source = write_magnets(tmp_path, [expected_uri, good_uri])
    output = tmp_path / "run"
    calls = []

    def runner(executable, scratch, magnet_uri, timeout):
        calls.append(magnet_uri)
        (scratch / "aria2.log").write_text("done\n", encoding="utf-8")
        raw = wrong_raw if magnet_uri == expected_uri else good_raw
        (scratch / "result.torrent").write_bytes(raw)
        return {"returncode": 0, "timed_out": False, "log": str(scratch / "aria2.log")}

    manifest = mf.fetch_magnets(source, output, aria2c=str(dummy_executable(tmp_path)),
                                execute=True, runner=runner)

    failed, succeeded = manifest["items"]
    assert calls == [expected_uri, good_uri]
    assert failed["status"] == "failed"
    assert "does not match descriptor" in failed["error"]
    assert v1_hash(wrong_raw) in failed["error"]
    assert not (output / failed["path"]).exists()
    assert succeeded["status"] == "downloaded"
    assert (output / succeeded["path"]).read_bytes() == good_raw
    assert manifest["summary"]["failed"] == 1
    assert manifest["summary"]["downloaded"] == 1
    assert_no_part_files(output)


def test_ambiguous_torrent_candidates_are_not_promoted(tmp_path):
    raw = make_torrent("ambiguous")
    identity = v1_hash(raw)
    source = write_magnets(tmp_path, [magnet(identity, "Ambiguous")])
    output = tmp_path / "run"

    def runner(executable, scratch, magnet_uri, timeout):
        (scratch / "aria2.log").write_text("two candidates\n", encoding="utf-8")
        (scratch / "one.torrent").write_bytes(raw)
        (scratch / "nested").mkdir()
        (scratch / "nested" / "two.TORRENT").write_bytes(raw)
        return {"returncode": 0, "timed_out": False, "log": str(scratch / "aria2.log")}

    manifest = mf.fetch_magnets(source, output, aria2c=str(dummy_executable(tmp_path)),
                                execute=True, runner=runner)

    item = manifest["items"][0]
    assert item["status"] == "failed"
    assert "refusing 2 ambiguous descriptor candidates" in item["error"]
    assert not (output / item["path"]).exists()
    paths = {entry["path"].replace("\\", "/") for entry in item["scratch_outputs"]}
    assert paths == {"one.torrent", "nested/two.TORRENT"}
    assert_no_part_files(output)


def test_cli_exit_codes_and_complete_manifests_without_part_files(tmp_path, monkeypatch, capsys):
    source = write_magnets(tmp_path, [magnet(HASH_A)])
    planned_output = tmp_path / "planned"
    planned_args = [str(source), "--output", str(planned_output), "--aria2c", "not-needed"]

    assert mf.main(planned_args) == 0
    assert json.loads(capsys.readouterr().out) == read_manifest(planned_output)["summary"]

    invalid_source = write_magnets(tmp_path, ["not a magnet"], name="invalid.txt")
    invalid_output = tmp_path / "invalid"
    assert mf.main([str(invalid_source), "--output", str(invalid_output)]) == 2
    assert "invalid magnet on line 1" in capsys.readouterr().err
    assert not (invalid_output / "manifest.json").exists()

    failed_output = tmp_path / "failed"
    executable = dummy_executable(tmp_path)

    def failed_runner(executable_arg, scratch, magnet_uri, timeout):
        (scratch / "aria2.log").write_text("failed cleanly\n", encoding="utf-8")
        return {"returncode": 9, "timed_out": False, "log": str(scratch / "aria2.log")}

    monkeypatch.setattr(mf, "_run_aria2", failed_runner)
    assert mf.main([str(source), "--output", str(failed_output),
                    "--aria2c", str(executable), "--execute"]) == 1
    failed = read_manifest(failed_output)
    assert json.loads(capsys.readouterr().out) == failed["summary"]
    assert failed["items"][0]["attempts"] == 1
    assert "exited with status 9" in failed["items"][0]["error"]
    result_path = failed_output / "results" / f"{HASH_A}.json"
    assert json.loads(result_path.read_text(encoding="utf-8")) == failed["items"][0]
    assert_no_part_files(planned_output)
    assert_no_part_files(failed_output)
