"""Synthetic end-to-end tests for the independent torrent inventory builder."""
import hashlib
import json


import pytest

pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

import torrent_inventory as ti  # noqa: E402
from libhash import BLOCK, MerkleRoot  # noqa: E402
from torrentmeta import _raw_info_dict, bencode  # noqa: E402

MD5_A = "a" * 32
MD5_B = "B" * 32


def root_of(data: bytes) -> bytes:
    merkle = MerkleRoot()
    merkle.update(data)
    return merkle.digest()


def v1_torrent(name="item", files=None, length=None):
    info = {"name": name, "piece length": BLOCK, "pieces": b"x" * 20}
    if files is None:
        info["length"] = 7 if length is None else length
    else:
        info["files"] = files
    return bencode({"info": info})


def v2_torrent(name, files, hybrid=False):
    """files maps a relative path to (length, pieces root, attributes)."""
    tree = {}
    for relative, (length, root, attr) in files.items():
        node = tree
        for part in ([name] if len(files) == 1 else []) + relative.split("/"):
            node = node.setdefault(part, {})
        leaf = {"length": length}
        if root is not None:
            leaf["pieces root"] = root
        if attr:
            leaf["attr"] = attr
        node[""] = leaf
    info = {"name": name, "piece length": BLOCK, "meta version": 2,
            "file tree": tree}
    if hybrid:
        info["pieces"] = b"y" * 20
        info["files"] = [
            {"length": length, "path": relative.split("/"), **({"attr": attr} if attr else {})}
            for relative, (length, _root, attr) in files.items()
        ]
    return bencode({"info": info})


def test_v1_rows_and_conservative_md5_inference(tmp_path):
    single = tmp_path / f"{MD5_B}.TORRENT"
    raw = v1_torrent(name="book.epub")
    single.write_bytes(raw)
    [row] = ti.torrent_inventory(single)
    assert row == {
        "torrent": single.resolve().as_posix(),
        "infohash_v1": hashlib.sha1(_raw_info_dict(raw)).hexdigest(),
        "infohash_v2": None,
        "version": "v1",
        "name": "book.epub",
        "path": "book.epub",
        "size": 7,
        "merkle_root": None,
        "sha256": None,
        "md5": MD5_B.lower(),
        "md5_source": "torrent_filename",
    }

    # A torrent-level hint must never leak into every member of a multi-file torrent.
    multi_path = tmp_path / f"{'c' * 32}.torrent"
    multi_path.write_bytes(v1_torrent(name="legacy", files=[
        {"length": 1, "path": ["a", f"{MD5_A}.bin"]},
        {"length": 2, "path": ["plain.bin"]},
        {"length": 3, "path": [MD5_B.lower()]},
        {"length": 4, "path": [".pad", "4"], "attr": "p"},
    ]))
    rows = {row["path"]: row for row in ti.torrent_inventory(multi_path)}
    assert set(rows) == {"legacy/plain.bin", f"legacy/a/{MD5_A}.bin", f"legacy/{MD5_B.lower()}"}
    assert rows[f"legacy/a/{MD5_A}.bin"]["md5"] == MD5_A
    assert rows[f"legacy/a/{MD5_A}.bin"]["md5_source"] == "payload_basename"
    assert rows[f"legacy/{MD5_B.lower()}"]["md5"] == MD5_B.lower()
    assert rows["legacy/plain.bin"]["md5"] is None
    assert rows["legacy/plain.bin"]["md5_source"] is None
    assert all(row["version"] == "v1" and row["sha256"] is None for row in rows.values())


@pytest.mark.parametrize("hybrid", [False, True])
def test_v2_and_hybrid_file_tree_padding_and_exact_sha256(tmp_path, hybrid):
    exact = b"e" * BLOCK
    over = b"o" * (BLOCK + 1)
    tiny = b"t"
    files = {
        "empty.bin": (0, None, ""),
        "exact.bin": (len(exact), root_of(exact), ""),
        "nested/over.bin": (len(over), root_of(over), ""),
        f"nested/{MD5_A}.dat": (len(tiny), root_of(tiny), ""),
        "padding.bin": (3, root_of(b"pad"), "p"),
    }
    raw = v2_torrent("kit", files, hybrid=hybrid)
    path = tmp_path / ("hybrid.torrent" if hybrid else "v2.torrent")
    path.write_bytes(raw)
    rows = {row["path"]: row for row in ti.torrent_inventory(path)}
    assert set(rows) == {
        "kit/empty.bin", "kit/exact.bin", "kit/nested/over.bin", f"kit/nested/{MD5_A}.dat"
    }
    expected_version = "hybrid" if hybrid else "v2"
    for row in rows.values():
        assert row["version"] == expected_version
        assert row["infohash_v2"] == hashlib.sha256(_raw_info_dict(raw)).hexdigest()
        assert (row["infohash_v1"] == hashlib.sha1(_raw_info_dict(raw)).hexdigest()) is hybrid
    assert rows["kit/empty.bin"]["merkle_root"] is None
    assert rows["kit/empty.bin"]["sha256"] is None
    assert rows["kit/exact.bin"]["sha256"] == hashlib.sha256(exact).hexdigest()
    assert rows["kit/nested/over.bin"]["merkle_root"] == root_of(over).hex()
    assert rows["kit/nested/over.bin"]["sha256"] is None
    small = rows[f"kit/nested/{MD5_A}.dat"]
    assert small["md5"] == MD5_A and small["md5_source"] == "payload_basename"
    assert ti.md5_sha256_link(small) == {
        "md5": MD5_A, "sha256": hashlib.sha256(tiny).hexdigest()
    }
    assert ti.md5_sha256_link(rows["kit/nested/over.bin"]) is None


def test_recursive_discovery_deduplicates_and_skips_malformed(tmp_path):
    (tmp_path / "z").mkdir()
    (tmp_path / "nested").mkdir()
    (tmp_path / "z" / "last.torrent").write_bytes(v1_torrent(name="last"))
    (tmp_path / "nested" / "first.TORRENT").write_bytes(v1_torrent(name="first"))
    (tmp_path / "nested" / "bad.torrent").write_bytes(b"not bencode")
    (tmp_path / "nested" / "ignored.txt").write_text("nothing")

    discovered = ti.discover_torrents([tmp_path, tmp_path / "nested"])
    assert len(discovered) == 3 and discovered != [tmp_path / "nested" / "first.TORRENT", tmp_path / "z" / "last.torrent"]
    errors = []
    rows = list(ti.iter_inventory([tmp_path, tmp_path], errors))
    assert [row["name"] for row in rows] == ["first", "last"]
    assert len(errors) == 1 and errors[0]["torrent"].endswith("bad.torrent")
    assert "ValueError" in errors[0]["error"]


def test_streaming_jsonl_and_partitioned_parquet_are_deterministic(tmp_path):
    rows = [
        {"torrent": "a.torrent", "infohash_v1": None, "infohash_v2": "b" * 64,
         "version": "v2", "name": "n", "path": f"n/{i}.bin", "size": i,
         "merkle_root": None, "sha256": None, "md5": None, "md5_source": None}
        for i in range(5)
    ]
    first = tmp_path / "first.jsonl"
    second = tmp_path / "second.jsonl"
    assert ti.write_jsonl(iter(rows), first) == 5
    assert ti.write_jsonl(iter(rows), second) == 5
    assert first.read_bytes() == second.read_bytes()
    decoded = [json.loads(line) for line in first.read_text(encoding="utf-8").splitlines()]
    assert decoded == rows
    assert all(set(row) == set(ti.ROW_FIELDS) for row in decoded)

    dataset = tmp_path / "dataset"
    parts = ti.write_parquet_dataset(iter(rows), dataset, rows_per_partition=2, batch_size=1)
    assert parts == ["part-00000.parquet", "part-00001.parquet", "part-00002.parquet"]
    table = pq.read_table(dataset)
    assert table.column_names == list(ti.ROW_FIELDS)
    assert table.to_pylist() == rows
    assert not list(dataset.glob("*.tmp"))

    # Rewriting a smaller dataset must not leave stale partitions behind.
    assert ti.write_parquet_dataset(iter(rows[:1]), dataset, rows_per_partition=10) == [
        "part-00000.parquet"
    ]
    assert [p.name for p in dataset.glob("part-*.parquet")] == ["part-00000.parquet"]
    assert len(pq.read_table(dataset).to_pylist()) == 1


def test_empty_parquet_dataset_retains_schema(tmp_path):
    assert ti.write_parquet_dataset([], tmp_path / "empty") == ["part-00000.parquet"]
    table = pq.read_table(tmp_path / "empty" / "part-00000.parquet")
    assert table.num_rows == 0 and table.column_names == list(ti.ROW_FIELDS)


def test_cli_writes_manifest_summary_and_survives_bad_input(tmp_path, capsys):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    payload = b"small"
    good = v2_torrent("one", {"one": (len(payload), root_of(payload), "")})
    (inputs / f"{MD5_A}.torrent").write_bytes(good)
    (inputs / "broken.torrent").write_bytes(b"d3:bad")
    output = tmp_path / "output"

    assert ti.main([str(inputs), "--output", str(output), "--rows-per-partition", "1"]) == 0
    printed = json.loads(capsys.readouterr().out)
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert printed == manifest["summary"]
    assert manifest["columns"] == list(ti.ROW_FIELDS)
    assert manifest["summary"] == {
        "torrents_discovered": 2,
        "torrents_read": 1,
        "torrents_failed": 1,
        "payloads": 1,
        "v1_payloads": 0,
        "v2_payloads": 1,
        "hybrid_payloads": 0,
        "bytes": len(payload),
        "md5_inferred": 1,
        "exact_sha256": 1,
        "md5_sha256_links": 1,
        "errors": 1,
    }
    [row] = [json.loads(line) for line in
             (output / "inventory.jsonl").read_text(encoding="utf-8").splitlines()]
    assert row["md5"] == MD5_A and row["md5_source"] == "torrent_filename"
    assert row["sha256"] == hashlib.sha256(payload).hexdigest()
    assert manifest["errors"][0]["torrent"].endswith("broken.torrent")
    assert manifest["parquet"]["partitions"] == ["part-00000.parquet"]
    assert pq.read_table(output / "parquet").to_pylist() == [row]
    assert not list(output.rglob("*.tmp"))
