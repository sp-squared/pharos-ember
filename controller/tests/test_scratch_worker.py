"""Local-only tests for the resumable legacy-shard scratch worker."""
import hashlib
import io
import json
import os
import re
import tarfile
from pathlib import Path

import pytest

import scratch_worker as sw


KiB = 1024


def make_tar(path: Path, members: dict[str, bytes], mode: str = "w") -> None:
    with tarfile.open(path, mode) as archive:
        # Include non-regular entries: they must not produce hash rows.
        directory = tarfile.TarInfo("directory")
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def plan_row(infohash: str, *, name="shard", version="v1", size=10,
             selected=True, source=None) -> dict:
    return {
        "infohash_v1": infohash,
        "name": name,
        "version": version,
        "size": size,
        "selected": selected,
        "torrent_url": source or f"https://plans.invalid/{infohash}.torrent",
    }


class RecordingReader:
    def __init__(self, data: bytes) -> None:
        self.stream = io.BytesIO(data)
        self.read_sizes: list[int] = []

    def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        return self.stream.read(size)


def test_hash_stream_uses_exact_64kib_chunks_across_boundary():
    data = bytes(range(256)) * (2 * sw.CHUNK_SIZE // 256) + b"boundary"
    reader = RecordingReader(data)
    result = sw.hash_stream(reader)

    assert reader.read_sizes == [sw.CHUNK_SIZE] * 4
    assert all(size == 64 * KiB for size in reader.read_sizes)
    assert result == {
        "size": len(data),
        "md5": hashlib.md5(data, usedforsecurity=False).hexdigest(),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


@pytest.mark.parametrize("extension,mode", [(".tar", "w"), (".tar.gz", "w:gz")])
def test_tar_members_md5_filename_match_mismatch_and_no_extraction(
        tmp_path, extension, mode):
    good_data = b"correct md5" * 1000
    bad_data = b"computed hash remains authoritative" * 700
    good_md5 = hashlib.md5(good_data, usedforsecurity=False).hexdigest()
    wrong_md5 = "0" * 32
    path = tmp_path / f"payload{extension}"
    make_tar(path, {f"nested/{good_md5}.bin": good_data,
                    f"{wrong_md5}.txt": bad_data,
                    "directory/plain": b"no inferred md5"}, mode)

    rows = sw.hash_shard(path)
    by_name = {row["inner_path"]: row for row in rows}
    assert set(by_name) == {f"nested/{good_md5}.bin", f"{wrong_md5}.txt", "directory/plain"}

    good = by_name[f"nested/{good_md5}.bin"]
    assert good["expected_md5"] == good_md5
    assert good["md5"] == good_md5 and good["md5_mismatch"] is False
    assert good["sha256"] == hashlib.sha256(good_data).hexdigest()

    bad = by_name[f"{wrong_md5}.txt"]
    assert bad["expected_md5"] == wrong_md5
    assert bad["md5"] == hashlib.md5(bad_data, usedforsecurity=False).hexdigest()
    assert bad["md5"] != wrong_md5 and bad["md5_mismatch"] is True
    assert by_name["directory/plain"]["md5_mismatch"] is None
    assert not (tmp_path / "nested").exists() and not (tmp_path / "directory").exists()


def test_non_tar_and_multi_file_payloads_are_hashed(tmp_path):
    root = tmp_path / "torrent"
    root.mkdir()
    (root / "z-last.bin").write_bytes(b"last")
    (root / "a-first.dat").write_bytes(b"first" * 20_000)
    make_tar(root / "m-middle.tar", {"inside.txt": b"inside"})

    rows = sw.hash_shard(root)
    assert [(row["path"], row["inner_path"]) for row in rows] == [
        ("a-first.dat", None), ("m-middle.tar", "inside.txt"), ("z-last.bin", None)]
    loose = rows[0]
    assert loose["size"] == 100_000
    assert loose["md5"] == hashlib.md5(b"first" * 20_000).hexdigest()
    assert loose["sha256"] == hashlib.sha256(b"first" * 20_000).hexdigest()


def test_jsonl_plan_and_sliding_window_limits(tmp_path):
    hashes = [f"{i:040x}" for i in range(1, 7)]
    rows = [
        plan_row(hashes[0], name="v1-large", size=60),
        plan_row(hashes[1], name="hybrid", version="hybrid", size=50),
        plan_row(hashes[2], name="v2", version="v2", size=1),
        plan_row(hashes[3], name="not-selected", selected=False, size=1),
        plan_row(hashes[4], name="too-big", size=101),
        plan_row(hashes[5], name="small", size=20),
    ]
    plan_path = tmp_path / "plan.jsonl"
    plan_path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    plan = sw.load_plan(plan_path)
    assert not plan.rejected

    selected = sw.select_window(plan.shards, max_active=3, max_bytes=110)
    assert [shard.name for shard in selected] == ["v1-large", "hybrid"]

    # One active download leaves one slot; 60 cannot fit the remaining bytes,
    # but a later 50-byte hybrid can. Completed entries are never reselected.
    selected = sw.SlidingWindow(max_active=2, max_bytes=100).select(
        plan.shards, active=[{"infohash": hashes[5], "size": 20}], completed=[hashes[0]])
    assert [shard.name for shard in selected] == ["hybrid"]

    dry = sw._dry_run(plan, max_active=1, max_bytes=100)
    assert dry["eligible"] == 4  # v2 and unselected are not eligible
    assert [row["name"] for row in dry["selected"]] == ["v1-large"]


class FakeQbit:
    """Small qBittorrent fake; completed payloads are supplied by the test."""

    def __init__(self, payloads: dict[str, Path], names: dict[str, str]) -> None:
        self.payloads = payloads
        self.names = names
        self.torrent_map: dict[str, dict] = {}
        self.categories: dict[str, dict] = {}
        self.preferences: dict = {}
        self.add_calls: list[str] = []
        self.delete_calls: list[tuple[list[str], bool]] = []

    def ensure_category(self, name, save_path):
        self.categories[name] = {"savePath": save_path}

    def set_preferences(self, preferences):
        self.preferences.update(preferences)

    def torrents(self, category=None):
        return [dict(torrent) for torrent in self.torrent_map.values()
                if category is None or torrent["category"] == category]

    def add(self, *, category, tags, save_path, torrent_bytes=None, url=None,
            filename="item.torrent"):
        assert torrent_bytes is None
        match = re.search(r"[0-9a-f]{40}", url or filename)
        infohash = match.group(0)
        self.add_calls.append(infohash)
        name = self.names[infohash]
        self.torrent_map[infohash] = {
            "hash": infohash,
            "name": name,
            "category": category,
            "tags": ",".join(tags),
            "save_path": save_path,
            "content_path": str(self.payloads[infohash]),
            "progress": 1.0,
            "amount_left": 0,
            "total_size": 1,
        }

    def delete(self, hashes, delete_files=True):
        self.delete_calls.append((list(hashes), delete_files))
        for infohash in hashes:
            self.torrent_map.pop(infohash, None)


def worker_for(tmp_path, client, hashes, *, max_active=2, max_bytes=100):
    shards = sw.parse_plan([plan_row(infohash, name=client.names[infohash]) for infohash in hashes]).shards
    return sw.ScratchWorker(
        client, shards, scratch_dir=tmp_path / "scratch", output_dir=tmp_path / "out",
        max_active=max_active, max_bytes=max_bytes)


def test_execute_partition_resume_and_cleanup_preserve_unrelated_content(tmp_path):
    pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    own = "a" * 40
    unrelated = "f" * 40
    payload = tmp_path / "scratch" / "complete" / "owned.tar.gz"
    payload.parent.mkdir(parents=True)
    data = b"finished data"
    expected = hashlib.md5(data, usedforsecurity=False).hexdigest()
    make_tar(payload, {expected: data}, "w:gz")
    client = FakeQbit({own: payload}, {own: "owned.tar.gz"})
    client.torrent_map[unrelated] = {
        "hash": unrelated, "name": "unrelated", "category": "archive-seed",
        "tags": "keep", "save_path": str(tmp_path / "library"),
        "progress": 1.0, "amount_left": 0,
    }
    worker = worker_for(tmp_path, client, [own])
    worker.configure()
    summary = worker.run_once()

    assert summary["complete"] == 1 and summary["errors"] == 0
    assert client.add_calls == [own]
    assert client.delete_calls == [([own], True)]
    assert unrelated in client.torrent_map  # no category-wide cleanup
    assert client.preferences["temp_path"] == str(worker.incomplete_dir)
    assert client.preferences["save_path"] == str(worker.complete_dir)
    assert client.preferences["max_active_downloads"] == 2

    partition = worker.output_dir / "partitions" / f"{own}.parquet"
    [row] = pq.read_table(partition).to_pylist()
    assert row["inner_path"] == expected and row["md5"] == expected
    assert row["md5_mismatch"] is False and row["infohash_v1"] == own
    state = json.loads(worker.state_path.read_text(encoding="utf-8"))
    assert state["torrents"][own]["status"] == "complete"
    manifest = json.loads(worker.manifest_path.read_text(encoding="utf-8"))
    assert manifest["partitions"][0]["status"] == "complete"

    # Resume verifies the durable partition and does not add/delete again.
    resumed = worker_for(tmp_path, client, [own])
    assert resumed.run_once()["complete"] == 1
    assert client.add_calls == [own] and len(client.delete_calls) == 1


def test_hash_failure_is_retryable_and_never_marked_complete(tmp_path):
    pytest.importorskip("pyarrow")
    own = "b" * 40
    payload = tmp_path / "scratch" / "complete" / "broken.tar"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"not a tar archive" * 1000)
    client = FakeQbit({own: payload}, {own: "broken.tar"})
    worker = worker_for(tmp_path, client, [own])
    worker.configure()

    failed = worker.run_once()
    assert failed["errors"] == 1 and failed["complete"] == 0
    assert not (worker.output_dir / "partitions" / f"{own}.parquet").exists()
    assert not client.delete_calls
    state = json.loads(worker.state_path.read_text(encoding="utf-8"))
    assert state["torrents"][own]["status"] == "failed"
    assert state["torrents"][own]["attempts"] == 1

    make_tar(payload, {"fixed.txt": b"fixed"})
    fixed = worker.run_once(retry_failed=True)
    assert fixed["complete"] == 1 and fixed["errors"] == 0
    assert client.delete_calls == [([own], True)]


def test_preexisting_infohash_is_blocked_not_adopted_or_deleted(tmp_path):
    own = "c" * 40
    payload = tmp_path / "unrelated.tar"
    make_tar(payload, {"keep.txt": b"keep"})
    client = FakeQbit({own: payload}, {own: "unrelated.tar"})
    client.torrent_map[own] = {
        "hash": own, "name": "unrelated.tar", "category": "archive-seed",
        "tags": "keep", "save_path": str(tmp_path),
        "content_path": str(payload), "progress": 1.0, "amount_left": 0,
    }
    worker = worker_for(tmp_path, client, [own])
    worker.configure()
    summary = worker.run_once()

    assert summary["errors"] == 1 and summary["complete"] == 0
    assert client.add_calls == [] and client.delete_calls == []
    assert own in client.torrent_map and payload.exists()
    state = json.loads(worker.state_path.read_text(encoding="utf-8"))
    assert state["torrents"][own]["status"] == "blocked"
    assert not (worker.output_dir / "partitions" / f"{own}.parquet").exists()


def test_cleanup_failure_keeps_hashed_state_and_retries_without_rehashing(tmp_path):
    pytest.importorskip("pyarrow")
    own = "d" * 40
    payload = tmp_path / "scratch" / "complete" / "plain.bin"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"durable partition before cleanup")

    class DeleteFailsOnce(FakeQbit):
        def __init__(self, *args):
            super().__init__(*args)
            self.fail_delete = True

        def delete(self, hashes, delete_files=True):
            if self.fail_delete:
                self.fail_delete = False
                raise RuntimeError("simulated Web API interruption")
            super().delete(hashes, delete_files)

    client = DeleteFailsOnce({own: payload}, {own: "plain.bin"})
    worker = worker_for(tmp_path, client, [own])
    worker.configure()
    first = worker.run_once()
    assert first["hashed"] == 1 and first["complete"] == 0
    state = json.loads(worker.state_path.read_text(encoding="utf-8"))
    assert state["torrents"][own]["status"] == "hashed"
    assert "interruption" in state["torrents"][own]["error"]
    assert (worker.output_dir / "partitions" / f"{own}.parquet").exists()
    assert own in client.torrent_map

    second = worker.run_once()
    assert second["hashed"] == 0 and second["cleaned"] == 1
    assert second["complete"] == 1
    assert client.delete_calls == [([own], True)]


def task1_inventory_rows():
    """Interleaved rows in torrent_inventory.ROW_FIELDS shape."""
    first, second = "1" * 40, "2" * 40

    def row(infohash, name, path, size, version="v1", source=None):
        return {
            "torrent": source or f"/inventory/{name}.torrent",
            "infohash_v1": infohash,
            "infohash_v2": "3" * 64 if version == "hybrid" else None,
            "version": version,
            "name": name,
            "path": path,
            "size": size,
            "merkle_root": None,
            "sha256": None,
            "md5": None,
            "md5_source": None,
        }

    return [
        row(first, "multi", "multi/a.tar", 40),
        row(second, "other", "other.bin", 60, version="hybrid"),
        row(first, "multi", "multi/b.bin", 35),
        row(first, "multi", "multi/c.bin", 25),
    ]


def test_task1_multirow_inventory_aggregates_total_and_cli_window(tmp_path, capsys):
    plan_path = tmp_path / "inventory.jsonl"
    plan_path.write_text("\n".join(json.dumps(row) for row in task1_inventory_rows()) + "\n",
                         encoding="utf-8")

    assert sw.main([str(plan_path), "--max-active", "1", "--max-bytes", "100"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["eligible"] == 2
    assert dry["total_size"] == 160
    assert dry["selected_size"] == 100
    assert [(row["infohash_v1"], row["size"]) for row in dry["selected"]] == [
        ("1" * 40, 100)]

    plan = sw.load_plan(plan_path)
    assert [(shard.infohash, shard.name, shard.size, shard.index)
            for shard in plan.shards] == [
                ("1" * 40, "multi", 100, 0),
                ("2" * 40, "other", 60, 1),
            ]
    assert plan.shards[0].source == "/inventory/multi.torrent"
    assert plan.shards[0].extra["path"] == "multi/a.tar"  # first row provenance
    assert not plan.rejected


@pytest.mark.parametrize("field,changed", [
    ("source", "https://conflict.invalid/explicit-other.torrent"),
    ("name", "conflicting-name"),
    ("version", "hybrid"),
    ("selected", False),
])
def test_duplicate_infohash_conflicting_metadata_rejects_whole_torrent(field, changed):
    infohash, other = "4" * 40, "5" * 40
    first = plan_row(infohash, name="consistent", size=10)
    second = plan_row(infohash, name="consistent", size=20)
    second[field] = changed
    if field == "source":
        # Explicit shard plans use torrent_url; Task1 rows use torrent.
        second["torrent_url"] = changed
    plan = sw.parse_plan([first, second, plan_row(other, name="unaffected", size=5)])

    assert [shard.infohash for shard in plan.shards] == [other]
    assert len(plan.rejected) == 1
    error = plan.rejected[0]["error"]
    assert infohash in error and f"{field} conflict" in error
    assert "torrent rejected" in error
    if field == "version":
        assert "'v1' != 'hybrid'" in error


def test_parquet_inventory_directory_and_glob_use_iter_batches(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = task1_inventory_rows()
    root = tmp_path / "inventory-output"
    dataset = root / "parquet"
    dataset.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows[:2]), dataset / "part-00000.parquet")
    pq.write_table(pa.Table.from_pylist(rows[2:]), dataset / "part-00001.parquet")

    real_parquet_file = pq.ParquetFile
    opened = []

    class TrackingParquetFile:
        def __init__(self, path):
            opened.append(Path(path).name)
            self.inner = real_parquet_file(path)

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self.inner.__exit__(exc_type, exc, tb)

        def iter_batches(self):
            return self.inner.iter_batches(batch_size=1)

    def whole_input_is_forbidden(*args, **kwargs):
        raise AssertionError("load_plan must not call pq.read_table for Parquet input")

    monkeypatch.setattr(pq, "ParquetFile", TrackingParquetFile)
    monkeypatch.setattr(pq, "read_table", whole_input_is_forbidden)

    for source in (dataset, root, str(dataset / "part-*.parquet")):
        opened.clear()
        plan = sw.load_plan(source)
        assert [(shard.infohash, shard.size) for shard in plan.shards] == [
            ("1" * 40, 100), ("2" * 40, 60)]
        assert opened == ["part-00000.parquet", "part-00001.parquet"]
        assert not plan.rejected


def test_task1_v2_only_row_is_skipped_but_explicit_v2_plan_is_retained():
    v2_only = {
        "torrent": "/inventory/v2-only.torrent",
        "infohash_v1": None,
        "infohash_v2": "a" * 64,
        "version": "v2",
        "name": "v2-only",
        "path": "v2-only/file.bin",
        "size": 999,
        "merkle_root": None,
        "sha256": None,
        "md5": None,
        "md5_source": None,
    }
    explicit_v2_hash = "4" * 40
    rows = [
        v2_only,
        *task1_inventory_rows(),
        plan_row(explicit_v2_hash, name="explicit-v2", version="v2", size=7),
    ]

    plan = sw.parse_plan(rows)

    assert plan.rejected == []
    assert [(shard.infohash, shard.version, shard.size) for shard in plan.shards] == [
        ("1" * 40, "v1", 100),
        ("2" * 40, "hybrid", 60),
        (explicit_v2_hash, "v2", 7),
    ]
