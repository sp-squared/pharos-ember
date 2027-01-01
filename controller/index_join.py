"""Join library hash results to a Hugging Face metadata dataset.

The input tables may be local Parquet files/globs, JSONL files, ZIP/TAR
containers of either, or HTTP(S) URLs (including Hugging Face ``resolve``
URLs). Remote objects are downloaded with :mod:`urllib.request`; DuckDB never
needs its HTTP or compression extensions.

The join matches both the dataset's primary ``md5`` and every value in its
``md5s`` list. Repeated copies of the same content are collapsed, while an MD5
associated with different SHA-256/Merkle roots is marked as conflicting and
counted in ``summary.json``. Output rows contain all dataset columns plus
``hash_md5``, ``matched``, ``match_kind``, ``sha256``, ``merkle_root`` and the
available library-file provenance.

Example::

    python controller/index_join.py \
        --hashes 'D:/data/hashes/*.parquet' \
        --dataset https://huggingface.co/datasets/example/data/resolve/main/data.parquet \
        --output D:/data/index --keep-unmatched

Only the standard library, DuckDB and PyArrow are used.
"""
from __future__ import annotations

import argparse
import glob
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tarfile
import urllib.parse
import urllib.request
import zipfile

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

log = logging.getLogger("alexandria.index_join")

CHUNK = 1024 * 1024
TAR_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz", ".tbz2", ".txz", ".tar")
DATA_SUFFIXES = (".parquet", ".jsonl", ".ndjson", ".json")
GZIP_DATA_SUFFIXES = tuple(s + ".gz" for s in DATA_SUFFIXES)
JSON_SUFFIXES = (".jsonl", ".ndjson", ".json")
HASH_COLUMNS = ("hash_md5", "sha256", "merkle_root", "hash_size", "hash_path",
                "hash_inner_path", "hash_item", "hash_mtime", "hash_hashed_at",
                "hash_error", "hash_conflict", "hash_variant_count")
RESERVED_DATASET_COLUMNS = set(HASH_COLUMNS) | {"matched", "match_kind", "priority"}


class JoinError(Exception):
    """An input or output cannot be processed safely."""


class InputLimitError(JoinError):
    """An input exceeds one of the configured resource limits."""


def _kind(name: str) -> str | None:
    low = name.lower()
    if low.endswith(TAR_SUFFIXES):
        return "tar"
    if low.endswith(".zip"):
        return "zip"
    if low.endswith(GZIP_DATA_SUFFIXES):
        return "gzip"
    if low.endswith(DATA_SUFFIXES):
        return "data"
    return None


def _is_json(path: str | os.PathLike[str]) -> bool:
    return str(path).lower().endswith(JSON_SUFFIXES)


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _atomic_json(path: Path, value: object) -> None:
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=2, sort_keys=True, default=str)
        fh.write("\n")
    os.replace(tmp, path)


def _safe_member_name(name: str) -> str:
    """Validate an archive member without ever using its path on disk."""
    if not name or "\0" in name:
        raise JoinError("archive contains an empty or NUL-containing member name")
    normal = name.replace("\\", "/")
    pure = PurePosixPath(normal)
    if pure.is_absolute() or ".." in pure.parts or (pure.parts and ":" in pure.parts[0]):
        raise JoinError(f"unsafe archive member path: {name!r}")
    return Path(pure.name).name


def _copy_limited(src, dst, limit: int) -> int:
    total = 0
    while True:
        chunk = src.read(min(CHUNK, limit - total + 1))
        if not chunk:
            return total
        total += len(chunk)
        if total > limit:
            raise InputLimitError(f"uncompressed member exceeds {limit} bytes")
        dst.write(chunk)


HF_REPO_HELP = ("https://huggingface.co/datasets/<owner>/<repo>[/tree/<revision>] "
                "or a direct /resolve/ URL")
HF_API_RESPONSE_LIMIT = 16 * 1024 * 1024


def _hf_repo(url: str) -> tuple[str, str] | None:
    """Return (repo_id, revision) for a repository URL; None for direct files."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname is None or parsed.hostname.lower() != "huggingface.co":
        return None
    parts = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
    if len(parts) >= 5 and parts[0] == "datasets" and parts[3] == "resolve":
        if not parts[4] or not "/".join(parts[5:]):
            raise JoinError(f"incomplete Hugging Face resolve URL: {url}")
        return None                         # Direct resolve URLs remain unchanged.
    if parsed.query or parsed.fragment:
        raise JoinError(f"dataset repository URL must not have query/fragment components: {url}")
    if parsed.scheme.lower() != "https" or len(parts) < 3 or parts[0] != "datasets":
        raise JoinError(f"ambiguous or non-dataset Hugging Face URL; expected {HF_REPO_HELP}: {url}")
    repo_id = "/".join(parts[1:3])
    if not all(parts[1:3]):
        raise JoinError(f"incomplete Hugging Face dataset repository URL: {url}")
    revision = "main"
    if len(parts) > 3:
        if parts[3] != "tree" or len(parts) == 4 or not "/".join(parts[4:]):
            raise JoinError(f"ambiguous dataset repository path; expected {HF_REPO_HELP}: {url}")
        revision = "/".join(parts[4:])
    return repo_id, revision


def _quoted_path(path: str) -> str:
    return "/".join(urllib.parse.quote(part, safe="") for part in path.split("/"))


def _next_link(headers, current_url: str) -> str | None:
    link = headers.get("Link", "")
    match = re.search(r'<([^>]+)>\s*;\s*rel\s*=\s*["\']?next["\']?', link, re.I)
    if not match:
        return None
    target = urllib.parse.urljoin(current_url, match.group(1))
    parsed = urllib.parse.urlsplit(target)
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "huggingface.co":
        raise JoinError(f"unsafe Hugging Face API pagination URL: {target}")
    return target


def expand_hf_dataset(inputs: list[str] | tuple[str, ...], hf_collection: str | None,
                      *, timeout: float = 60.0) -> list[str]:
    """Expand HF dataset repository URLs to their collection's resolve URLs.

    Repository listings use the ordinary HF tree API with recursive listing and
    RFC 5988 ``Link: ...; rel=next`` pagination. Direct resolve URLs and non-HF
    inputs are returned unchanged.
    """
    output: list[str] = []
    for value in inputs:
        value = os.fspath(value)
        repo = _hf_repo(value)
        if repo is None:
            output.append(value)
            continue
        if not hf_collection:
            raise JoinError("--hf-collection NAME is required for a Hugging Face dataset repository URL")
        if (hf_collection.startswith(("/", "\\")) or "\\" in hf_collection or
                any(part in ("", ".", "..") for part in hf_collection.split("/"))):
            raise JoinError(f"invalid HF collection path: {hf_collection!r}")
        repo_id, revision = repo
        prefix = f"data/{hf_collection}/"
        quoted_repo = _quoted_path(repo_id)
        quoted_revision = urllib.parse.quote(revision, safe="")
        quoted_prefix = _quoted_path(prefix.rstrip("/"))
        url = (f"https://huggingface.co/api/datasets/{quoted_repo}/tree/"
               f"{quoted_revision}/{quoted_prefix}?" +
               urllib.parse.urlencode({"recursive": "true", "limit": "1000"}))
        paths: set[str] = set()
        visited: set[str] = set()
        while url:
            if url in visited:
                raise JoinError(f"Hugging Face API pagination loop at {url}")
            visited.add(url)
            request = urllib.request.Request(url, headers={"User-Agent": "pharos-ember-index-join/1"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read(HF_API_RESPONSE_LIMIT + 1)
                if len(body) > HF_API_RESPONSE_LIMIT:
                    raise InputLimitError("Hugging Face API response exceeds 16 MiB")
                try:
                    entries = json.loads(body)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise JoinError(f"invalid JSON from Hugging Face tree API: {url}") from exc
                if not isinstance(entries, list):
                    raise JoinError(f"unexpected Hugging Face tree API response: {url}")
                for entry in entries:
                    if not isinstance(entry, dict) or entry.get("type") != "file":
                        continue
                    path = entry.get("path")
                    if (isinstance(path, str) and path.startswith(prefix) and
                            path.endswith(".parquet") and len(path) > len(prefix)):
                        paths.add(path)
                next_url = _next_link(response.headers, url)
            url = next_url or ""
        if not paths:
            raise JoinError(f"no Parquet files under {prefix} in dataset repository {repo_id}")
        base = f"https://huggingface.co/datasets/{quoted_repo}/resolve/{quoted_revision}/"
        output.extend(base + _quoted_path(path) for path in sorted(paths))
    return output


class Materializer:
    """Make inputs local, safely unpack them, and enforce cache/write limits.

    ``max_cache_bytes`` bounds new bytes written by this instance. Existing
    cached downloads and unpacked files are reused without being charged again.
    Archive paths are validated, but members are written to generated flat
    names below ``cache_dir`` rather than to their untrusted original paths.
    """

    def __init__(self, cache_dir: str | os.PathLike[str], *, max_members: int = 10_000,
                 max_member_bytes: int = 4 * 1024 ** 3,
                 max_archive_bytes: int = 16 * 1024 ** 3,
                 max_download_bytes: int = 8 * 1024 ** 3,
                 max_cache_bytes: int = 32 * 1024 ** 3,
                 timeout: float = 60.0) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_members = max_members
        self.max_member_bytes = max_member_bytes
        self.max_archive_bytes = max_archive_bytes
        self.max_download_bytes = max_download_bytes
        self.max_cache_bytes = max_cache_bytes
        self.timeout = timeout
        self.spent = 0
        self.downloads = self.cache_dir / "downloads"
        self.unpacked = self.cache_dir / "unpacked"
        self.downloads.mkdir(parents=True, exist_ok=True)
        self.unpacked.mkdir(parents=True, exist_ok=True)

    def _charge(self, amount: int) -> None:
        if self.spent + amount > self.max_cache_bytes:
            raise InputLimitError(f"cache write budget of {self.max_cache_bytes} bytes exceeded")
        self.spent += amount

    @staticmethod
    def _url_name(url: str) -> str:
        name = Path(urllib.parse.unquote(urllib.parse.urlsplit(url).path)).name
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        return (name or "download")[-120:]

    def _download(self, url: str) -> Path:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https"):
            raise JoinError(f"only HTTP(S) remote inputs are supported: {url}")
        target = self.downloads / (hashlib.sha256(url.encode()).hexdigest()[:24] + "_" + self._url_name(url))
        if target.is_file():
            log.info("using cached %s", url)
            return target
        tmp = target.with_name(target.name + f".part-{os.getpid()}")
        request = urllib.request.Request(url, headers={"User-Agent": "pharos-ember-index-join/1"})
        written = 0
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response, tmp.open("wb") as dst:
                final_scheme = urllib.parse.urlsplit(response.geturl()).scheme.lower()
                if final_scheme not in ("http", "https"):
                    raise JoinError(f"remote input redirected to a non-HTTP URL: {response.geturl()}")
                length = response.headers.get("Content-Length")
                if length and int(length) > self.max_download_bytes:
                    raise InputLimitError(f"remote object exceeds {self.max_download_bytes} bytes")
                while True:
                    chunk = response.read(min(CHUNK, self.max_download_bytes - written + 1))
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > self.max_download_bytes:
                        raise InputLimitError(f"remote object exceeds {self.max_download_bytes} bytes")
                    dst.write(chunk)
            self._charge(written)
            os.replace(tmp, target)
            return target
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    def _write_member(self, src, target: Path, declared_size: int | None,
                      archive_spent: int) -> tuple[int, int]:
        if declared_size is not None:
            if declared_size < 0 or declared_size > self.max_member_bytes:
                raise InputLimitError(f"archive member size exceeds {self.max_member_bytes} bytes")
            if archive_spent + declared_size > self.max_archive_bytes:
                raise InputLimitError(f"archive expands beyond {self.max_archive_bytes} bytes")
        try:
            with target.open("wb") as dst:
                amount = _copy_limited(src, dst, min(self.max_member_bytes,
                                                     self.max_archive_bytes - archive_spent))
            self._charge(amount)
            return amount, archive_spent + amount
        except Exception:
            try:
                target.unlink()
            except FileNotFoundError:
                pass
            raise

    def _extract_archive(self, source: Path, destination: Path, kind: str) -> list[Path]:
        manifest = destination / "manifest.json"
        if manifest.is_file():
            with manifest.open(encoding="utf-8") as fh:
                names = json.load(fh)["files"]
            paths = [destination / name for name in names]
            if all(p.is_file() and p.parent == destination for p in paths):
                return paths
        tmp = destination.with_name(destination.name + f".tmp-{os.getpid()}")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        extracted: list[Path] = []
        archive_spent = 0
        members = 0

        def add(info_name: str, src, size: int | None) -> None:
            nonlocal archive_spent, members
            members += 1
            if members > self.max_members:
                raise InputLimitError(f"archive has more than {self.max_members} file members")
            if _kind(info_name) not in ("data", "gzip"):
                return
            safe = _safe_member_name(info_name)
            target = tmp / f"{len(extracted):08d}_{safe}"
            amount, archive_spent = self._write_member(src, target, size, archive_spent)
            extracted.append(target)

        try:
            if kind == "zip":
                with zipfile.ZipFile(source) as zf:
                    for info in zf.infolist():
                        mode = info.external_attr >> 16
                        if info.is_dir() or stat.S_ISLNK(mode):
                            continue
                        # Count and validate all regular file members, not just data files.
                        if not info.is_dir():
                            _safe_member_name(info.filename)
                        if _kind(info.filename) not in ("data", "gzip"):
                            members += 1
                            if members > self.max_members:
                                raise InputLimitError(f"archive has more than {self.max_members} file members")
                            continue
                        with zf.open(info) as src:
                            add(info.filename, src, info.file_size)
            else:
                # Stream mode never seeks and never calls TarFile.extract().
                with source.open("rb") as raw, tarfile.open(fileobj=raw, mode="r|*") as tf:
                    for info in tf:
                        if not info.isfile():
                            continue
                        _safe_member_name(info.name)
                        src = tf.extractfile(info)
                        if src is None:
                            continue
                        with src:
                            add(info.name, src, info.size)
            final: list[Path] = []
            for path in extracted:
                if _kind(path.name) == "gzip":
                    out = path.with_suffix("")
                    with gzip.open(path, "rb") as src, out.open("wb") as dst:
                        amount = _copy_limited(src, dst, self.max_member_bytes)
                    self._charge(amount)
                    path.unlink()
                    final.append(out)
                else:
                    final.append(path)
            _atomic_json(tmp / "manifest.json", {"files": [p.name for p in final]})
            try:
                os.replace(tmp, destination)
            except OSError:
                if manifest.is_file():
                    shutil.rmtree(tmp)
                    with manifest.open(encoding="utf-8") as fh:
                        return [destination / n for n in json.load(fh)["files"]]
                raise
            return [destination / p.name for p in final]
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    def _gunzip(self, source: Path, key: str) -> Path:
        target = self.unpacked / (key + "_" + source.stem)
        if target.is_file():
            return target
        tmp = target.with_name(target.name + f".tmp-{os.getpid()}")
        try:
            with gzip.open(source, "rb") as src, tmp.open("wb") as dst:
                amount = _copy_limited(src, dst, self.max_member_bytes)
            self._charge(amount)
            os.replace(tmp, target)
            return target
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    def _process(self, source: Path, key: str) -> list[Path]:
        kind = _kind(source.name)
        if kind == "data":
            return [source]
        if kind == "gzip":
            return [self._gunzip(source, key)]
        if kind in ("zip", "tar"):
            destination = self.unpacked / key
            return self._extract_archive(source, destination, kind)
        raise JoinError(f"unsupported input type: {source}")

    def materialize(self, inputs: list[str] | tuple[str, ...], role: str = "input") -> list[Path]:
        """Resolve URLs/globs and return local Parquet/JSON paths in stable order."""
        output: list[Path] = []
        seen: set[str] = set()
        for value in inputs:
            value = os.fspath(value)
            remote = urllib.parse.urlsplit(value).scheme.lower() in ("http", "https")
            candidates = [value] if remote else sorted(glob.glob(os.path.expanduser(value), recursive=True))
            if not remote and not candidates and Path(value).is_dir():
                candidates = [str(value)]
            if not candidates:
                raise JoinError(f"input matched no files: {value}")
            expanded: list[str] = []
            for candidate in candidates:
                if not remote and Path(candidate).is_dir():
                    expanded.extend(str(p) for p in sorted(Path(candidate).rglob("*"))
                                    if p.is_file() and _kind(p.name) is not None)
                else:
                    expanded.append(candidate)
            for candidate in expanded:
                if remote:
                    source = self._download(candidate)
                    identity = "url:" + candidate
                    key = role + "-" + hashlib.sha256(candidate.encode()).hexdigest()[:24]
                else:
                    source = Path(candidate).resolve()
                    identity = "file:" + str(source)
                    try:
                        st = source.stat()
                    except OSError as exc:
                        raise JoinError(f"cannot read input {source}: {exc}") from exc
                    key = role + "-" + hashlib.sha256(
                        f"{source}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:24]
                if identity in seen:
                    continue
                seen.add(identity)
                files = self._process(source, key)
                if not files:
                    raise JoinError(f"input contains no Parquet or JSON data files: {candidate}")
                output.extend(files)
        if not output:
            raise JoinError("no Parquet or JSON input files found")
        return output


def materialize_inputs(inputs: list[str], cache_dir: str | os.PathLike[str], **limits) -> list[str]:
    """Public convenience wrapper around :class:`Materializer`."""
    return [str(p) for p in Materializer(cache_dir, **limits).materialize(inputs)]


def _connect(memory_limit: str, temp_directory: Path, threads: int | None) -> duckdb.DuckDBPyConnection:
    temp_directory.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(":memory:")
    con.execute(f"SET memory_limit={_quote(memory_limit)}")
    con.execute(f"SET temp_directory={_quote(str(temp_directory))}")
    con.execute("SET preserve_insertion_order=false")
    if threads is not None:
        con.execute(f"SET threads={int(threads)}")
    return con


def _normalise_json(con: duckdb.DuckDBPyConnection, paths: list[Path], cache: Path,
                    role: str, materializer: Materializer) -> list[Path]:
    result: list[Path] = []
    folder = cache / "normalised" / role
    folder.mkdir(parents=True, exist_ok=True)
    for index, path in enumerate(paths):
        if not _is_json(path):
            result.append(path)
            continue
        target = folder / f"{index:08d}.parquet"
        sql = (f"COPY (SELECT * FROM read_json_auto({_quote(str(path))}, "
               "format='auto')) TO " + _quote(str(target)) + " (FORMAT PARQUET, COMPRESSION ZSTD)")
        con.execute(sql)
        materializer._charge(target.stat().st_size)
        result.append(target)
    return result


def _table_view(con: duckdb.DuckDBPyConnection, name: str, paths: list[Path]) -> None:
    files = ", ".join(_quote(str(p)) for p in paths)
    con.execute(f"CREATE VIEW {name} AS SELECT * FROM read_parquet([{files}], union_by_name=true)")


def _columns(con: duckdb.DuckDBPyConnection, view: str) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in con.execute(f"DESCRIBE SELECT * FROM {view}").fetchall()]


def _hash_expression(columns: set[str], name: str, cast: str = "VARCHAR") -> str:
    if name not in columns:
        return f"CAST(NULL AS {cast})"
    if name == "md5":
        return f"NULLIF(lower(trim(CAST(md5 AS VARCHAR))), '')"
    return _ident(name)


def _build_join(con: duckdb.DuckDBPyConnection, keep_unmatched: bool) -> dict[str, int]:
    hash_columns = {name for name, _ in _columns(con, "hash_input")}
    if "md5" not in hash_columns:
        raise JoinError("hash input has no md5 column")
    dataset_columns = _columns(con, "dataset_input")
    names = [name for name, _ in dataset_columns]
    if "md5" not in names:
        raise JoinError("dataset input has no md5 column")
    collisions = RESERVED_DATASET_COLUMNS.intersection(names)
    if collisions:
        raise JoinError("dataset columns reserved for hash provenance: " + ", ".join(sorted(collisions)))

    hash_select = [
        f"{_hash_expression(hash_columns, 'md5')} AS hash_md5",
        f"{_hash_expression(hash_columns, 'sha256')} AS sha256",
        f"{_hash_expression(hash_columns, 'merkle_root')} AS merkle_root",
        f"{_hash_expression(hash_columns, 'size', 'BIGINT')} AS hash_size",
        f"{_hash_expression(hash_columns, 'path')} AS hash_path",
        f"{_hash_expression(hash_columns, 'inner_path')} AS hash_inner_path",
        f"{_hash_expression(hash_columns, 'item')} AS hash_item",
        f"{_hash_expression(hash_columns, 'mtime', 'BIGINT')} AS hash_mtime",
        f"{_hash_expression(hash_columns, 'hashed_at', 'BIGINT')} AS hash_hashed_at",
        f"{_hash_expression(hash_columns, 'error')} AS hash_error",
    ]
    con.execute("CREATE VIEW hash_variants AS SELECT " + ", ".join(hash_select) +
                " FROM hash_input WHERE hash_md5 IS NOT NULL")
    # A non-null SHA-256 establishes identical content even when optional
    # Merkle provenance is absent or differs. Without SHA-256, retain separate
    # root variants so genuinely contradictory roots remain visible.
    con.execute("""
        CREATE VIEW hash_variants_dedup AS
        SELECT hash_md5, sha256,
               min(merkle_root) AS merkle_root,
               min(hash_size) AS hash_size, min(hash_path) AS hash_path,
               min(hash_inner_path) AS hash_inner_path, min(hash_item) AS hash_item,
               min(hash_mtime) AS hash_mtime, min(hash_hashed_at) AS hash_hashed_at,
               min(hash_error) AS hash_error
        FROM hash_variants
        GROUP BY hash_md5, sha256,
                 CASE WHEN sha256 IS NULL THEN merkle_root ELSE NULL END
    """)
    con.execute("""
        CREATE VIEW hash_enriched AS
        SELECT v.*, s.conflict AS hash_conflict, s.variants AS hash_variant_count
        FROM hash_variants_dedup v
        JOIN (
            SELECT hash_md5, count(*) AS variants,
                   (count(DISTINCT sha256) > 1 OR
                    count(DISTINCT merkle_root) > 1) AS conflict
            FROM hash_variants_dedup
            GROUP BY hash_md5
        ) s USING (hash_md5)
    """)
    d_md5 = "NULLIF(lower(trim(CAST(d.md5 AS VARCHAR))), '')"
    h_fields = ", ".join("h." + _ident(c) for c in HASH_COLUMNS)
    d_fields = ", ".join("d." + _ident(c) for c in names)
    primary = (f"SELECT {h_fields}, {d_fields}, 0 AS priority FROM dataset_input d "
               f"JOIN hash_enriched h ON h.hash_md5 = {d_md5}")
    candidates = primary
    if "md5s" in names:
        alternate = (
            f"SELECT {h_fields}, {d_fields}, 1 AS priority FROM dataset_input d "
            "CROSS JOIN UNNEST(CAST(d.md5s AS VARCHAR[])) AS u(alt_md5) "
            "JOIN hash_enriched h ON h.hash_md5 = NULLIF(lower(trim(u.alt_md5)), '')"
        )
        candidates += " UNION ALL " + alternate
    group_fields = HASH_COLUMNS + tuple(names)
    con.execute(
        "CREATE VIEW matched_dedup AS SELECT " + ", ".join(_ident(c) for c in group_fields) +
        ", min(priority) AS priority FROM (" + candidates + ") candidates GROUP BY " +
        ", ".join(_ident(c) for c in group_fields)
    )
    output_fields = ["hash_md5", "matched", "match_kind", *HASH_COLUMNS[1:], *names]
    matched_select = ["hash_md5", "true AS matched",
                      "CASE priority WHEN 0 THEN 'primary' ELSE 'md5s' END AS match_kind",
                      *HASH_COLUMNS[1:], *names]
    con.execute("CREATE VIEW matched_output AS SELECT " + ", ".join(matched_select) +
                " FROM matched_dedup")
    if keep_unmatched:
        unmatched_select = ["h.hash_md5", "false AS matched", "CAST(NULL AS VARCHAR) AS match_kind"]
        unmatched_select += ["h." + _ident(c) for c in HASH_COLUMNS[1:]]
        unmatched_select += [f"CAST(NULL AS {typ}) AS {_ident(name)}" for name, typ in dataset_columns]
        unmatched = ("SELECT " + ", ".join(unmatched_select) + " FROM hash_enriched h "
                     "WHERE NOT EXISTS (SELECT 1 FROM matched_dedup m WHERE m.hash_md5 = h.hash_md5 "
                     "AND m.sha256 IS NOT DISTINCT FROM h.sha256 "
                     "AND m.merkle_root IS NOT DISTINCT FROM h.merkle_root)")
        con.execute("CREATE VIEW join_output AS SELECT * FROM matched_output UNION ALL " + unmatched)
    else:
        con.execute("CREATE VIEW join_output AS SELECT * FROM matched_output")
    return {"output_columns": len(output_fields), "dataset_columns": len(names)}


def _write_parts(con: duckdb.DuckDBPyConnection, output: Path,
                 batch_rows: int) -> tuple[list[str], dict[str, int]]:
    """Stream bounded Parquet parts and count their rows in the same pass."""
    if batch_rows < 1:
        raise ValueError("row_batch_size must be positive")
    result = con.execute("SELECT * FROM join_output")
    reader = (result.to_arrow_reader() if hasattr(result, "to_arrow_reader")
              else result.fetch_record_batch(min(batch_rows, 1_000_000)))
    parts: list[str] = []
    counts = {name: 0 for name in ("output_rows", "matched_rows", "unmatched_rows",
                                   "primary_match_rows", "alternate_match_rows")}
    writer: pq.ParquetWriter | None = None
    rows_in_part = 0

    def start(batch: pa.RecordBatch) -> pq.ParquetWriter:
        name = f"part-{len(parts):05d}.parquet"
        parts.append(name)
        return pq.ParquetWriter(output / name, batch.schema, compression="zstd")

    try:
        while True:
            try:
                batch = reader.read_next_batch()
            except StopIteration:
                break
            matched = batch.column(batch.schema.get_field_index("matched")).to_pylist()
            kinds = batch.column(batch.schema.get_field_index("match_kind")).to_pylist()
            counts["output_rows"] += batch.num_rows
            counts["matched_rows"] += sum(value is True for value in matched)
            counts["unmatched_rows"] += sum(value is False for value in matched)
            counts["primary_match_rows"] += sum(
                value is True and kind == "primary" for value, kind in zip(matched, kinds))
            counts["alternate_match_rows"] += sum(
                value is True and kind == "md5s" for value, kind in zip(matched, kinds))
            offset = 0
            while offset < batch.num_rows:
                if writer is None:
                    writer = start(batch)
                    rows_in_part = 0
                take = min(batch_rows - rows_in_part, batch.num_rows - offset)
                writer.write_batch(batch.slice(offset, take), row_group_size=min(batch_rows, 65_536))
                rows_in_part += take
                offset += take
                if rows_in_part == batch_rows:
                    writer.close()
                    writer = None
        if writer is not None:
            writer.close()
            writer = None
        if not parts:
            name = "part-00000.parquet"
            pq.write_table(pa.Table.from_batches([], schema=reader.schema), output / name,
                           compression="zstd")
            parts.append(name)
    finally:
        if writer is not None:
            writer.close()
    return parts, counts


def join_indexes(hashes: list[str] | str, dataset: list[str] | str,
                 output: str | os.PathLike[str], *, keep_unmatched: bool = False,
                 memory_limit: str = "2GB", row_batch_size: int = 100_000,
                 cache_dir: str | os.PathLike[str] | None = None,
                 temp_dir: str | os.PathLike[str] | None = None,
                 threads: int | None = None, hf_collection: str | None = None, **limits) -> dict:
    """Run the streaming join and return the summary also written to disk.

    ``hashes`` and ``dataset`` accept one path/glob/URL or a list of them.
    Parquet parts contain at most ``row_batch_size`` rows each. The output also
    has ``summary.json``; its cache and DuckDB spill directories default below
    the output directory and can be placed elsewhere with the two path options.
    """
    if isinstance(hashes, (str, os.PathLike)):
        hashes = [os.fspath(hashes)]
    if isinstance(dataset, (str, os.PathLike)):
        dataset = [os.fspath(dataset)]
    out = Path(output).resolve()
    out.mkdir(parents=True, exist_ok=True)
    cache = Path(cache_dir).resolve() if cache_dir else out / ".index_join_cache"
    spill = Path(temp_dir).resolve() if temp_dir else out / ".duckdb_spill"
    cache.mkdir(parents=True, exist_ok=True)
    materializer = Materializer(cache, **limits)
    dataset = expand_hf_dataset(list(dataset), hf_collection, timeout=materializer.timeout)
    hash_paths = materializer.materialize(list(hashes), "hashes")
    dataset_paths = materializer.materialize(dataset, "dataset")
    con = _connect(memory_limit, spill, threads)
    try:
        hash_paths = _normalise_json(con, hash_paths, cache, "hashes", materializer)
        dataset_paths = _normalise_json(con, dataset_paths, cache, "dataset", materializer)
        _table_view(con, "hash_input", hash_paths)
        _table_view(con, "dataset_input", dataset_paths)
        _build_join(con, keep_unmatched)
        for old in out.glob("part-*.parquet"):
            old.unlink()
        parts, result = _write_parts(con, out, row_batch_size)
        # Exact distinct-hash totals come from the bounded output files, using
        # DuckDB's external aggregation rather than an unbounded Python set or
        # a second evaluation of the dataset join.
        output_files = ", ".join(_quote(str(out / part)) for part in parts)
        hash_counts = con.execute(f"""
            SELECT count(DISTINCT hash_md5) FILTER (matched) AS matched_hashes,
                   count(DISTINCT hash_md5) FILTER (NOT matched) AS unmatched_hashes
            FROM read_parquet([{output_files}])
        """).fetchone()
        result.update(zip(("matched_hashes", "unmatched_hashes"), hash_counts))
        result["conflicting_hashes"] = con.execute(
            "SELECT count(DISTINCT hash_md5) FROM hash_enriched WHERE hash_conflict"
        ).fetchone()[0]
        result["conflict_examples"] = [r[0] for r in con.execute(
            "SELECT DISTINCT hash_md5 FROM hash_enriched WHERE hash_conflict ORDER BY hash_md5 LIMIT 100"
        ).fetchall()]
        result.update({
            "keep_unmatched": keep_unmatched,
            "row_batch_size": row_batch_size,
            "memory_limit": memory_limit,
            "parquet_parts": parts,
            "hash_input_files": [str(p) for p in hash_paths],
            "dataset_input_files": [str(p) for p in dataset_paths],
            "cache_bytes_written": materializer.spent,
            "summary": "summary.json",
        })
        _atomic_json(out / "summary.json", result)
        return result
    finally:
        con.close()


def _bytes(value: str) -> int:
    match = re.fullmatch(r"\s*(\d+)\s*([kmgt]?i?b?)?\s*", value, re.I)
    if not match:
        raise argparse.ArgumentTypeError(f"invalid byte count: {value}")
    amount = int(match.group(1))
    unit = (match.group(2) or "").lower()
    power = {"": 0, "b": 0, "k": 1, "kb": 1, "kib": 1, "m": 2, "mb": 2, "mib": 2,
             "g": 3, "gb": 3, "gib": 3, "t": 4, "tb": 4, "tib": 4}[unit]
    return amount * 1024 ** power


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hashes", action="append", required=True,
                        help="hash Parquet/JSON/container path, glob or URL; repeat for more inputs")
    parser.add_argument("--dataset", action="append", required=True,
                        help="dataset path/glob, HF resolve URL or dataset repo URL; repeatable")
    parser.add_argument("--hf-collection", help="required data/<NAME>/ collection for HF repo URLs")
    parser.add_argument("--output", required=True, help="directory for Parquet parts and summary.json")
    parser.add_argument("--keep-unmatched", action="store_true", help="also output hashes absent from the dataset")
    parser.add_argument("--memory-limit", default="2GB", help="DuckDB memory limit (default: 2GB)")
    parser.add_argument("--row-batch-size", type=int, default=100_000, help="maximum rows per output Parquet part")
    parser.add_argument("--cache-dir", help="download/unpack cache (default: OUTPUT/.index_join_cache)")
    parser.add_argument("--temp-dir", help="DuckDB spill directory (default: OUTPUT/.duckdb_spill)")
    parser.add_argument("--threads", type=int, help="DuckDB thread count")
    parser.add_argument("--max-members", type=int, default=10_000)
    parser.add_argument("--max-member-bytes", type=_bytes, default=4 * 1024 ** 3)
    parser.add_argument("--max-archive-bytes", type=_bytes, default=16 * 1024 ** 3)
    parser.add_argument("--max-download-bytes", type=_bytes, default=8 * 1024 ** 3)
    parser.add_argument("--max-cache-bytes", type=_bytes, default=32 * 1024 ** 3)
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        summary = join_indexes(
            args.hashes, args.dataset, args.output, keep_unmatched=args.keep_unmatched,
            memory_limit=args.memory_limit, row_batch_size=args.row_batch_size,
            cache_dir=args.cache_dir, temp_dir=args.temp_dir, threads=args.threads,
            hf_collection=args.hf_collection,
            max_members=args.max_members, max_member_bytes=args.max_member_bytes,
            max_archive_bytes=args.max_archive_bytes, max_download_bytes=args.max_download_bytes,
            max_cache_bytes=args.max_cache_bytes,
        )
    except (JoinError, OSError, duckdb.Error, ValueError) as exc:
        log.error("%s", exc)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
