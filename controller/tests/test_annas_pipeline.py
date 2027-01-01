"""Cross-stage contract test: metadata -> scratch hashes -> DuckDB index join."""
import hashlib
import io
import tarfile

import pyarrow as pa
import pyarrow.parquet as pq

import index_join
import scratch_worker
import torrent_inventory
from libhash import MerkleRoot
from torrentmeta import bencode


def _v2_torrent(name: str, payload: bytes) -> bytes:
    merkle = MerkleRoot()
    merkle.update(payload)
    return bencode({"info": {
        "name": name,
        "piece length": 16 * 1024,
        "meta version": 2,
        "file tree": {name: {"": {"length": len(payload), "pieces root": merkle.digest()}}},
    }})


def _v1_torrent(name: str, files: list[tuple[str, int]]) -> bytes:
    return bencode({"info": {
        "name": name,
        "piece length": 16 * 1024,
        "pieces": b"x" * 20,
        "files": [{"path": [path], "length": size} for path, size in files],
    }})


def test_three_stage_pipeline_contract(tmp_path):
    small = b"small v2 payload"
    small_md5 = hashlib.md5(small, usedforsecurity=False).hexdigest()
    inner = b"legacy TAR member" * 5000
    inner_md5 = hashlib.md5(inner, usedforsecurity=False).hexdigest()

    payload = tmp_path / "payload" / "legacy"
    payload.mkdir(parents=True)
    with tarfile.open(payload / "books.tar", "w") as archive:
        info = tarfile.TarInfo(f"nested/{inner_md5}.epub")
        info.size = len(inner)
        archive.addfile(info, io.BytesIO(inner))
    (payload / "note.bin").write_bytes(b"note")

    torrents = tmp_path / "torrents"
    torrents.mkdir()
    (torrents / f"{small_md5}.torrent").write_bytes(_v2_torrent("small.bin", small))
    (torrents / "legacy.torrent").write_bytes(_v1_torrent("legacy", [
        ("books.tar", (payload / "books.tar").stat().st_size),
        ("note.bin", (payload / "note.bin").stat().st_size),
    ]))

    inventory = tmp_path / "inventory"
    manifest = torrent_inventory.build_inventory(torrents, inventory)
    assert manifest["summary"]["torrents_read"] == 2
    assert manifest["summary"]["md5_sha256_links"] == 1

    plan = scratch_worker.load_plan(inventory)
    assert not plan.rejected and len(plan.shards) == 1
    shard = plan.shards[0]
    assert shard.version == "v1"
    assert shard.size == (payload / "books.tar").stat().st_size + 4

    partition = tmp_path / "scratch" / "partitions" / f"{shard.infohash}.parquet"
    scratch_worker.write_partition(partition, shard, scratch_worker.hash_shard(payload))

    dataset = tmp_path / "dataset.parquet"
    pq.write_table(pa.Table.from_pylist([
        {"id": "md5:" + small_md5, "md5": small_md5, "md5s": [], "title": "Small"},
        {"id": "md5:" + inner_md5, "md5": None, "md5s": [inner_md5], "title": "Inner"},
    ]), dataset)
    output = tmp_path / "joined"
    summary = index_join.join_indexes(
        [inventory / "parquet", partition], dataset, output, threads=1)

    assert summary["matched_rows"] == 2
    assert summary["primary_match_rows"] == 1
    assert summary["alternate_match_rows"] == 1
    assert summary["conflicting_hashes"] == 0
    rows = [row for part in summary["parquet_parts"]
            for row in pq.read_table(output / part).to_pylist()]
    by_md5 = {row["hash_md5"]: row for row in rows}
    assert by_md5[small_md5]["sha256"] == hashlib.sha256(small).hexdigest()
    assert by_md5[small_md5]["match_kind"] == "primary"
    assert by_md5[inner_md5]["sha256"] == hashlib.sha256(inner).hexdigest()
    assert by_md5[inner_md5]["hash_inner_path"] == f"nested/{inner_md5}.epub"
    assert by_md5[inner_md5]["match_kind"] == "md5s"
