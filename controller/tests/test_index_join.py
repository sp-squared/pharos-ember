"""Standalone DuckDB index join, including safe container and HTTP inputs."""
import gzip
import io
import json
import tarfile
import zipfile

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

import index_join  # noqa: E402


def parquet(path, rows):
    pq.write_table(pa.Table.from_pylist(rows), path)
    return path


def parquet_bytes(rows):
    out = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows), out)
    return out.getvalue().to_pybytes()


def read_rows(out):
    paths = sorted(out.glob("part-*.parquet"))
    return [r for path in paths for r in pq.read_table(path).to_pylist()]


def hash_row(md5, sha=None, root=None, path=None, **extra):
    return {"md5": md5, "sha256": sha or "sha-" + md5,
            "merkle_root": root or "root-" + md5, "size": 10,
            "path": path or md5 + ".pdf", "inner_path": None,
            "item": "books", "mtime": 1, "hashed_at": 2, "error": None, **extra}


def dataset_rows():
    return [{
        "md5": "a" * 32, "md5s": ["b" * 32, "a" * 32], "id": "one",
        "collection": "library", "title": "Primary", "author": "A", "year": 2001,
        "extension": "pdf", "filesize": 10, "original_filename": "one.pdf",
        "source_shard": 0, "source_line": 4,
    }, {
        "md5": "f" * 32, "md5s": ["b" * 32], "id": "two",
        "collection": "library", "title": "Alternate", "author": "B", "year": 2002,
        "extension": "epub", "filesize": 20, "original_filename": "two.epub",
        "source_shard": 1, "source_line": 8,
    }, {
        "md5": "d" * 32, "md5s": [], "id": "conflict",
        "collection": "library", "title": "Conflict", "author": "C", "year": 2003,
        "extension": "pdf", "filesize": 30, "original_filename": "conflict.pdf",
        "source_shard": 2, "source_line": 9,
    }]


def test_primary_md5s_dedup_conflicts_unmatched_and_bounded_parts(tmp_path):
    hashes = tmp_path / "hashes"
    hashes.mkdir()
    # A second path for exactly the same content must not duplicate the match.
    parquet(hashes / "one.parquet", [
        hash_row("a" * 32, path="copy-a.pdf"), hash_row("b" * 32),
        hash_row("d" * 32, sha="sha-good", root="root-good"),
    ])
    parquet(hashes / "two.parquet", [
        hash_row("a" * 32, path="other-a.pdf"), hash_row("e" * 32),
        hash_row("d" * 32, sha="sha-different", root="root-different"),
    ])
    parquet(tmp_path / "dataset.parquet", dataset_rows())

    out = tmp_path / "out"
    summary = index_join.join_indexes(
        str(hashes / "*.parquet"), str(tmp_path / "dataset.parquet"), out,
        keep_unmatched=True, row_batch_size=2, threads=1, memory_limit="32MB")
    rows = read_rows(out)
    assert summary["output_rows"] == 6
    assert summary["matched_rows"] == 5 and summary["unmatched_rows"] == 1
    assert summary["matched_hashes"] == 3 and summary["unmatched_hashes"] == 1
    assert summary["primary_match_rows"] == 3  # two cryptographic variants for d
    assert summary["alternate_match_rows"] == 2
    assert summary["conflicting_hashes"] == 1
    assert summary["conflict_examples"] == ["d" * 32]
    assert len(summary["parquet_parts"]) == 3
    assert all(pq.read_metadata(out / p).num_rows <= 2 for p in summary["parquet_parts"])

    primary = [r for r in rows if r["id"] == "one" and r["hash_md5"] == "a" * 32]
    assert len(primary) == 1                         # primary wins over its md5s self-match
    assert primary[0]["match_kind"] == "primary"
    assert primary[0]["matched"] is True
    assert primary[0]["sha256"] == "sha-" + "a" * 32
    assert primary[0]["merkle_root"] == "root-" + "a" * 32
    assert primary[0]["title"] == "Primary" and primary[0]["source_line"] == 4
    alternate = [r for r in rows if r["id"] == "two"]
    assert len(alternate) == 1 and alternate[0]["match_kind"] == "md5s"
    assert sum(r["id"] == "one" and r["match_kind"] == "md5s" for r in rows) == 1
    conflicts = [r for r in rows if r["id"] == "conflict"]
    assert {r["sha256"] for r in conflicts} == {"sha-good", "sha-different"}
    assert all(r["hash_conflict"] and r["hash_variant_count"] == 2 for r in conflicts)
    [unmatched] = [r for r in rows if not r["matched"]]
    assert unmatched["hash_md5"] == "e" * 32
    assert unmatched["id"] is None and unmatched["title"] is None
    assert unmatched["sha256"] == "sha-" + "e" * 32
    assert json.loads((out / "summary.json").read_text())["output_rows"] == 6

    smaller = index_join.join_indexes(
        [str(hashes / "one.parquet"), str(hashes / "two.parquet")],
        str(tmp_path / "dataset.parquet"), tmp_path / "matched-only")
    assert smaller["output_rows"] == 5 and smaller["unmatched_rows"] == 0
    assert all(r["matched"] for r in read_rows(tmp_path / "matched-only"))


def test_zip_tar_and_gzipped_jsonl_inputs(tmp_path):
    first = parquet_bytes(dataset_rows()[:1])
    tar_path = tmp_path / "dataset.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        info = tarfile.TarInfo("nested/dataset.parquet")
        info.size = len(first)
        tf.addfile(info, io.BytesIO(first))

    hash_data = parquet_bytes([hash_row("a" * 32)])
    zip_path = tmp_path / "hashes.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("folder/hashes.parquet", hash_data)
        zf.writestr("ignore.txt", "not an input")

    # JSONL is converted to Parquet by DuckDB; gzip is decompressed in the cache.
    jsonl_path = tmp_path / "more-hashes.jsonl.gz"
    with gzip.open(jsonl_path, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps(hash_row("e" * 32)) + "\n")
    out = tmp_path / "out"
    summary = index_join.join_indexes(
        [str(zip_path), str(jsonl_path)], str(tar_path), out, keep_unmatched=True)
    rows = read_rows(out)
    assert summary["matched_rows"] == 1 and summary["unmatched_rows"] == 1
    assert {r["hash_md5"] for r in rows} == {"a" * 32, "e" * 32}
    assert summary["hash_input_files"]


def test_remote_hf_resolve_url_is_cached_with_ordinary_http(tmp_path, monkeypatch):
    body = parquet_bytes([hash_row("a" * 32)])
    parquet(tmp_path / "dataset.parquet", dataset_rows()[:1])
    calls = []

    class Response(io.BytesIO):
        headers = {"Content-Length": str(len(body))}

        def geturl(self):
            return "https://huggingface.co/datasets/example/resolve/main/hashes.parquet"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def urlopen(request, timeout):
        calls.append((request.full_url, timeout))
        assert request.headers["User-agent"].startswith("pharos-ember")
        return Response(body)

    monkeypatch.setattr(index_join.urllib.request, "urlopen", urlopen)
    url = "https://huggingface.co/datasets/example/resolve/main/hashes.parquet?download=true"
    cache = tmp_path / "cache"
    first = index_join.join_indexes(url, str(tmp_path / "dataset.parquet"), tmp_path / "out",
                                    cache_dir=cache)
    second = index_join.join_indexes(url, str(tmp_path / "dataset.parquet"), tmp_path / "out",
                                     cache_dir=cache)
    assert first["matched_rows"] == second["matched_rows"] == 1
    assert len(calls) == 1                            # second run reads the local cache


@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_archive_path_traversal_is_rejected(tmp_path, kind):
    payload = parquet_bytes([hash_row("a" * 32)])
    if kind == "zip":
        source = tmp_path / "bad.zip"
        with zipfile.ZipFile(source, "w") as zf:
            zf.writestr("../escape.parquet", payload)
    else:
        source = tmp_path / "bad.tar"
        with tarfile.open(source, "w") as tf:
            info = tarfile.TarInfo("../escape.parquet")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    with pytest.raises(index_join.JoinError, match="unsafe archive member"):
        index_join.materialize_inputs([str(source)], tmp_path / "cache")
    assert not (tmp_path / "escape.parquet").exists()


def test_container_member_and_cache_limits(tmp_path):
    source = tmp_path / "large.jsonl.gz"
    with gzip.open(source, "wt") as fh:
        fh.write('{"md5":"' + "a" * 32 + '"}\n')
    with pytest.raises(index_join.InputLimitError, match="exceeds"):
        index_join.materialize_inputs([str(source)], tmp_path / "cache", max_member_bytes=4)

    zipped = tmp_path / "many.zip"
    with zipfile.ZipFile(zipped, "w") as zf:
        zf.writestr("one.parquet", parquet_bytes([hash_row("a" * 32)]))
        zf.writestr("two.parquet", parquet_bytes([hash_row("b" * 32)]))
    with pytest.raises(index_join.InputLimitError, match="more than 1"):
        index_join.materialize_inputs([str(zipped)], tmp_path / "cache-2", max_members=1)


def test_cli_and_empty_match_still_write_parquet_schema(tmp_path, capsys):
    parquet(tmp_path / "hashes.parquet", [hash_row("e" * 32)])
    parquet(tmp_path / "dataset.parquet", dataset_rows()[:1])
    out = tmp_path / "cli-out"
    assert index_join.main(["--hashes", str(tmp_path / "hashes.parquet"),
                            "--dataset", str(tmp_path / "dataset.parquet"),
                            "--output", str(out), "--row-batch-size", "1"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["output_rows"] == 0 and printed["parquet_parts"] == ["part-00000.parquet"]
    table = pq.read_table(out / "part-00000.parquet")
    assert table.num_rows == 0
    assert {"hash_md5", "matched", "match_kind", "sha256", "merkle_root", "id"}.issubset(table.column_names)


def test_task1_task2_optional_provenance_and_single_join_execution(tmp_path, monkeypatch):
    # Task 1 has no inner_path; Task 2 may lack a Merkle root. Identical
    # non-null SHA-256 values establish that these are the same content.
    task1 = [{
        "md5": "a" * 32, "sha256": "sha-shared", "merkle_root": "root-z",
        "path": "z-task1.pdf", "size": 10,
    }, {
        "md5": "b" * 32, "sha256": "sha-b1", "merkle_root": "root-b1",
        "path": "b1.pdf", "size": 20,
    }, {
        "md5": "c" * 32, "sha256": None, "merkle_root": "root-c1",
        "path": "c1.pdf", "size": 30,
    }, {
        "md5": "e" * 32, "sha256": "sha-e-shared", "merkle_root": "root-z",
        "path": "e1.pdf", "size": 40,
    }]
    task2 = [{
        "md5": "a" * 32, "sha256": "sha-shared", "merkle_root": None,
        "path": "a-task2.pdf", "inner_path": "inside.epub", "size": 10,
    }, {
        "md5": "b" * 32, "sha256": "sha-b2", "merkle_root": "root-b2",
        "path": "b2.pdf", "inner_path": None, "size": 20,
    }, {
        "md5": "c" * 32, "sha256": None, "merkle_root": "root-c2",
        "path": "c2.pdf", "inner_path": None, "size": 30,
    }, {
        "md5": "e" * 32, "sha256": "sha-e-shared", "merkle_root": "root-a",
        "path": "e2.pdf", "inner_path": "e.inside", "size": 40,
    }]
    parquet(tmp_path / "task1.parquet", task1)
    parquet(tmp_path / "task2.parquet", task2)
    parquet(tmp_path / "dataset.parquet", [
        {"id": key, "md5": key * 32, "md5s": []} for key in ("a", "b", "c", "e")
    ])

    real_connect = index_join._connect
    join_queries = []

    class CountingConnection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, *args, **kwargs):
            if sql.lstrip().startswith("SELECT") and "join_output" in sql:
                join_queries.append(sql)
            return self.connection.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def counting_connect(*args, **kwargs):
        return CountingConnection(real_connect(*args, **kwargs))

    monkeypatch.setattr(index_join, "_connect", counting_connect)
    out = tmp_path / "out"
    summary = index_join.join_indexes(
        [str(tmp_path / "task1.parquet"), str(tmp_path / "task2.parquet")],
        str(tmp_path / "dataset.parquet"), out, row_batch_size=2, threads=1)
    rows = read_rows(out)
    assert join_queries == ["SELECT * FROM join_output"]
    assert summary["output_rows"] == 6 and summary["matched_rows"] == 6
    assert summary["matched_hashes"] == 4 and summary["primary_match_rows"] == 6
    assert summary["conflicting_hashes"] == 2
    assert summary["conflict_examples"] == ["b" * 32, "c" * 32]

    [shared] = [r for r in rows if r["id"] == "a"]
    assert shared["merkle_root"] == "root-z"       # non-null root is preferred
    assert shared["hash_path"] == "a-task2.pdf"   # provenance choice is deterministic
    assert shared["hash_inner_path"] == "inside.epub"
    assert shared["hash_conflict"] is False and shared["hash_variant_count"] == 1
    [same_sha] = [r for r in rows if r["id"] == "e"]
    assert same_sha["merkle_root"] == "root-a"
    assert same_sha["hash_conflict"] is False and same_sha["hash_variant_count"] == 1
    for key in ("b", "c"):
        variants = [r for r in rows if r["id"] == key]
        assert len(variants) == 2
        assert all(r["hash_conflict"] and r["hash_variant_count"] == 2 for r in variants)


HF_REPO = "https://huggingface.co/datasets/maurienne-ai/annas_archive_index_2026-02-08_parquet"


class HFResponse(io.BytesIO):
    def __init__(self, value, url=HF_REPO, headers=None):
        if not isinstance(value, bytes):
            value = json.dumps(value).encode("utf-8")
        super().__init__(value)
        self.url = url
        self.headers = headers or {"Content-Length": str(len(value))}

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_hf_repo_expansion_paginates_and_quotes_resolve_urls(monkeypatch):
    second = ("https://huggingface.co/api/datasets/maurienne-ai/"
              "annas_archive_index_2026-02-08_parquet/tree/main/data/collection%20name"
              "?cursor=abc&recursive=true")
    responses = [
        HFResponse([
            {"type": "file", "path": "data/collection name/part #1.parquet"},
            {"type": "file", "path": "data/collection name/ignore.txt"},
            {"type": "file", "path": "data/other/outside.parquet"},
            {"type": "directory", "path": "data/collection name/nested"},
        ], headers={"Link": f'<{second}>; rel="next"'}),
        HFResponse([{"type": "file", "path": "data/collection name/δ.parquet"}]),
    ]
    requests = []

    def urlopen(request, timeout):
        requests.append(request.full_url)
        return responses.pop(0)

    monkeypatch.setattr(index_join.urllib.request, "urlopen", urlopen)
    got = index_join.expand_hf_dataset([HF_REPO], "collection name")
    assert got == [
        HF_REPO + "/resolve/main/data/collection%20name/part%20%231.parquet",
        HF_REPO + "/resolve/main/data/collection%20name/%CE%B4.parquet",
    ]
    assert requests == [
        "https://huggingface.co/api/datasets/maurienne-ai/"
        "annas_archive_index_2026-02-08_parquet/tree/main/data/collection%20name"
        "?recursive=true&limit=1000",
        second,
    ]


def test_hf_repo_revision_quoting_direct_resolve_and_validation(monkeypatch):
    requests = []

    def urlopen(request, timeout):
        requests.append(request.full_url)
        return HFResponse([{"type": "file", "path": "data/col/a file.parquet"}])

    monkeypatch.setattr(index_join.urllib.request, "urlopen", urlopen)
    got = index_join.expand_hf_dataset([HF_REPO + "/tree/dev%2F2026-02-08"], "col")
    assert got == [HF_REPO + "/resolve/dev%2F2026-02-08/data/col/a%20file.parquet"]
    assert "/tree/dev%2F2026-02-08/data/col?" in requests[0]

    direct = HF_REPO + "/resolve/main/data/already%20quoted.parquet?download=true"
    assert index_join.expand_hf_dataset([direct], None) == [direct]
    assert len(requests) == 1
    with pytest.raises(index_join.JoinError, match="hf-collection"):
        index_join.expand_hf_dataset([HF_REPO], None)
    with pytest.raises(index_join.JoinError, match="no Parquet files"):
        index_join.expand_hf_dataset([HF_REPO], "empty")
    for bad in (
        "https://huggingface.co/maurienne-ai/a-model",
        "https://huggingface.co/datasets/only-an-owner",
        HF_REPO + "/blob/main/data/col/file.parquet",
        HF_REPO.replace("https:", "http:"),
    ):
        with pytest.raises(index_join.JoinError, match="dataset|ambiguous"):
            index_join.expand_hf_dataset([bad], "col")


def test_join_indexes_expands_repo_and_still_honors_download_limit(tmp_path, monkeypatch):
    parquet(tmp_path / "hashes.parquet", [hash_row("a" * 32)])
    body = parquet_bytes(dataset_rows()[:1])
    requests = []

    def urlopen(request, timeout):
        requests.append(request.full_url)
        if "/api/datasets/" in request.full_url:
            return HFResponse([{"type": "file", "path": "data/col/part.parquet"}],
                              url=request.full_url)
        assert request.full_url == HF_REPO + "/resolve/main/data/col/part.parquet"
        return HFResponse(body, url=request.full_url)

    monkeypatch.setattr(index_join.urllib.request, "urlopen", urlopen)
    summary = index_join.join_indexes(
        str(tmp_path / "hashes.parquet"), HF_REPO, tmp_path / "out",
        hf_collection="col", max_download_bytes=1024 * 1024)
    assert summary["matched_rows"] == 1
    assert len(requests) == 2 and "/api/datasets/" in requests[0]


def test_cli_forwards_hf_collection(monkeypatch, capsys):
    captured = {}

    def fake_join(hashes, dataset, output, **kwargs):
        captured.update(kwargs)
        return {"output_rows": 0}

    monkeypatch.setattr(index_join, "join_indexes", fake_join)
    assert index_join.main(["--hashes", "hashes.parquet", "--dataset", HF_REPO,
                            "--output", "out", "--hf-collection", "col"]) == 0
    assert captured["hf_collection"] == "col"
    assert json.loads(capsys.readouterr().out)["output_rows"] == 0
