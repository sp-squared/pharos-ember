"""Build a deterministic, file-level inventory from BitTorrent metadata.

The inventory contains one row for every non-padding payload in v1, v2 and
hybrid torrents.  It reads metadata only; payload content is never downloaded
or opened.  A v2 pieces root is also the file's plain SHA-256 only for a
non-empty file of at most one 16 KiB block.  MD5 values are conservative
filename hints, not hashes computed from payload content.

Run from the repository root::

    python controller/torrent_inventory.py INPUT... --output DIR

The output directory receives ``inventory.jsonl``, a ``parquet/`` dataset of
``part-NNNNN.parquet`` files, and ``manifest.json``.  Files are replaced
atomically and the manifest is written last.  Bad inputs are listed in the
manifest and do not prevent other torrents from being inventoried.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator

try:  # Support both ``python controller/torrent_inventory.py`` and package use.
    from .libhash import BLOCK, _schemas, torrent_files
except ImportError:  # pragma: no cover - exercised by the CLI, not package imports
    from libhash import BLOCK, _schemas, torrent_files

ROW_FIELDS = (
    "torrent", "infohash_v1", "infohash_v2", "version", "name", "path",
    "size", "merkle_root", "sha256", "md5", "md5_source",
)
JSONL_NAME = "inventory.jsonl"
PARQUET_DIR = "parquet"
MANIFEST_NAME = "manifest.json"
DEFAULT_ROWS_PER_PARTITION = 100_000
DEFAULT_BATCH_SIZE = 8_192

_MD5 = re.compile(r"^[0-9a-fA-F]{32}$")
_PART_NAME = re.compile(r"^part-[0-9]{5}\.parquet$")


def inventory_schema():
    """The Parquet schema: libhash's torrent schema plus MD5 provenance."""
    import pyarrow as pa

    _, base = _schemas()
    return base.append(pa.field("md5", pa.string())).append(
        pa.field("md5_source", pa.string()))


def _paths(inputs: Iterable[os.PathLike | str] | os.PathLike | str) -> list[Path]:
    if isinstance(inputs, (str, os.PathLike)):
        inputs = [inputs]
    unique = {}
    for value in inputs:
        path = Path(value).expanduser().resolve()
        unique[os.path.normcase(str(path))] = path
    return sorted(unique.values(), key=lambda p: (p.as_posix().casefold(), p.as_posix()))


def _record_error(errors: list[dict] | None, path: Path, error: object) -> None:
    if errors is not None:
        errors.append({"torrent": path.as_posix(), "error": str(error)})


def discover_torrents(
    inputs: Iterable[os.PathLike | str] | os.PathLike | str,
    errors: list[dict] | None = None,
) -> list[Path]:
    """Return unique .torrent files below directories, in deterministic order.

    Explicit .torrent files are accepted too.  Discovery errors and paths that
    do not exist are appended to ``errors`` when supplied; otherwise they are
    ignored.  Directory symlinks are not followed.
    """
    found: dict[str, Path] = {}
    for source in _paths(inputs):
        try:
            if source.is_file():
                if source.name.lower().endswith(".torrent"):
                    found[os.path.normcase(str(source))] = source
                else:
                    _record_error(errors, source, "not a .torrent file")
                continue
            if not source.is_dir():
                _record_error(errors, source, "input does not exist or is not a directory")
                continue
        except OSError as exc:
            _record_error(errors, source, exc)
            continue

        def on_error(exc: OSError) -> None:
            _record_error(errors, Path(exc.filename or source), exc)

        for root, dirs, files in os.walk(source, onerror=on_error, followlinks=False):
            dirs.sort(key=lambda s: (s.casefold(), s))
            for filename in sorted(files, key=lambda s: (s.casefold(), s)):
                if not filename.lower().endswith(".torrent"):
                    continue
                path = Path(root) / filename
                try:
                    path = path.resolve()
                    if not path.is_file():
                        continue
                except OSError as exc:
                    _record_error(errors, path, exc)
                    continue
                found[os.path.normcase(str(path))] = path
    return sorted(found.values(), key=lambda p: (p.as_posix().casefold(), p.as_posix()))


def _basename_md5(value: str) -> str | None:
    """Extract an MD5 only when the complete filename stem is 32 hex digits."""
    basename = PurePosixPath(value.replace("\\", "/")).name
    stem = basename.rsplit(".", 1)[0] if "." in basename else basename
    return stem.lower() if _MD5.fullmatch(stem) else None


def torrent_inventory(path: os.PathLike | str) -> list[dict]:
    """Read one .torrent and return its payload rows, including legacy v1 rows.

    A payload's own 32-hex basename takes precedence.  The .torrent filename
    is considered only when the torrent has exactly one non-padding payload;
    it is never copied to every member of a multi-file torrent.
    """
    torrent_path = Path(path).expanduser().resolve()
    rows = torrent_files(torrent_path.read_bytes(), torrent_path.as_posix())
    torrent_md5 = _basename_md5(torrent_path.name) if len(rows) == 1 else None
    result = []
    for original in rows:
        size = original.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError(f"invalid payload length in {torrent_path}")
        if original.get("version") not in {"v1", "v2", "hybrid"}:
            raise ValueError(f"unsupported torrent version in {torrent_path}")

        row = {field: original.get(field) for field in ROW_FIELDS}
        root = row["merkle_root"]
        # Do not infer plain SHA-256 from a Merkle root in any other case.
        row["sha256"] = root if (
            row["version"] in {"v2", "hybrid"}
            and 0 < size <= BLOCK
            and isinstance(root, str)
            and re.fullmatch(r"[0-9a-f]{64}", root)
        ) else None

        payload_md5 = _basename_md5(row["path"] or "")
        if payload_md5:
            row["md5"], row["md5_source"] = payload_md5, "payload_basename"
        elif torrent_md5:
            row["md5"], row["md5_source"] = torrent_md5, "torrent_filename"
        else:
            row["md5"], row["md5_source"] = None, None
        result.append(row)
    result.sort(key=lambda r: ((r["path"] or "").casefold(), r["path"] or "", r["size"]))
    return result


def iter_inventory(
    inputs: Iterable[os.PathLike | str] | os.PathLike | str,
    errors: list[dict] | None = None,
) -> Iterator[dict]:
    """Stream rows from all readable torrents, recording malformed inputs."""
    for path in discover_torrents(inputs, errors):
        try:
            rows = torrent_inventory(path)
        except Exception as exc:
            _record_error(errors, path, f"{type(exc).__name__}: {exc}")
            continue
        yield from rows


def md5_sha256_link(row: dict) -> dict | None:
    """Return an md5->sha256 pair only when the row has an exact plain SHA-256."""
    if row.get("md5") and row.get("sha256"):
        return {"md5": row["md5"], "sha256": row["sha256"]}
    return None


def _row(row: dict) -> dict:
    return {field: row.get(field) for field in ROW_FIELDS}


def _new_temp(final: Path) -> tuple[int, Path]:
    final.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{final.name}.", suffix=".tmp", dir=final.parent)
    return fd, Path(name)


class JSONLWriter:
    """A streaming JSONL writer that atomically replaces its destination."""

    def __init__(self, path: os.PathLike | str) -> None:
        self.path = Path(path)
        self.rows = 0
        self._closed = False
        fd, self._temp = _new_temp(self.path)
        self._fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")

    def write(self, row: dict) -> None:
        if self._closed:
            raise ValueError("writer is closed")
        json.dump(_row(row), self._fh, ensure_ascii=False, sort_keys=True,
                  separators=(",", ":"))
        self._fh.write("\n")
        self.rows += 1

    def close(self) -> int:
        if self._closed:
            return self.rows
        self._closed = True
        try:
            self._fh.close()
            os.replace(self._temp, self.path)
        except Exception:
            self._temp.unlink(missing_ok=True)
            raise
        return self.rows

    def abort(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._fh.close()
        self._temp.unlink(missing_ok=True)

    def __enter__(self) -> "JSONLWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.close()
        else:
            self.abort()


def write_jsonl(rows: Iterable[dict], path: os.PathLike | str) -> int:
    """Stream rows to one atomic JSONL file and return the row count."""
    with JSONLWriter(path) as writer:
        for row in rows:
            writer.write(row)
    return writer.rows


class ParquetDatasetWriter:
    """Stream rows into deterministic, atomically replaced Parquet partitions."""

    def __init__(
        self,
        output_dir: os.PathLike | str,
        *,
        rows_per_partition: int = DEFAULT_ROWS_PER_PARTITION,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        if rows_per_partition < 1 or batch_size < 1:
            raise ValueError("rows_per_partition and batch_size must be positive")
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.rows_per_partition = rows_per_partition
        self.batch_size = batch_size
        self.schema = inventory_schema()
        self.rows = 0
        self.partitions: list[str] = []
        self._batch: list[dict] = []
        self._writer = None
        self._temp: Path | None = None
        self._final: Path | None = None
        self._partition_rows = 0
        self._closed = False

    def write(self, row: dict) -> None:
        if self._closed:
            raise ValueError("writer is closed")
        self._batch.append(_row(row))
        self.rows += 1
        target = min(self.batch_size, self.rows_per_partition - self._partition_rows)
        if len(self._batch) >= target:
            self._flush()

    def _start(self) -> None:
        import pyarrow.parquet as pq

        self._final = self.output_dir / f"part-{len(self.partitions):05d}.parquet"
        fd, self._temp = _new_temp(self._final)
        os.close(fd)
        self._writer = pq.ParquetWriter(
            self._temp, self.schema, compression="zstd", write_statistics=True)

    def _flush(self) -> None:
        if not self._batch:
            return
        import pyarrow as pa

        if self._writer is None:
            self._start()
        table = pa.Table.from_pylist(self._batch, schema=self.schema)
        self._writer.write_table(table)
        self._partition_rows += len(self._batch)
        self._batch.clear()
        if self._partition_rows == self.rows_per_partition:
            self._finish_partition()

    def _finish_partition(self) -> None:
        if self._writer is None:
            return
        try:
            self._writer.close()
            os.replace(self._temp, self._final)
        except Exception:
            self._temp.unlink(missing_ok=True)
            raise
        finally:
            self._writer = None
        self.partitions.append(self._final.name)
        self._partition_rows = 0
        self._temp = self._final = None

    def close(self) -> list[str]:
        if self._closed:
            return list(self.partitions)
        self._closed = True
        try:
            self._flush()
            if self._writer is not None:
                self._finish_partition()
            if not self.partitions:  # Preserve the schema for an empty inventory.
                self._start()
                self._finish_partition()
            # Remove only stale files belonging to this writer's naming scheme.
            current = set(self.partitions)
            for old in self.output_dir.glob("part-*.parquet"):
                if old.name not in current and _PART_NAME.fullmatch(old.name):
                    old.unlink()
        except Exception:
            if self._writer is not None:
                self._writer.close()
                self._writer = None
            if self._temp is not None:
                self._temp.unlink(missing_ok=True)
            raise
        return list(self.partitions)

    def abort(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._temp is not None:
            self._temp.unlink(missing_ok=True)
        self._batch.clear()

    def __enter__(self) -> "ParquetDatasetWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.close()
        else:
            self.abort()


def write_parquet_dataset(
    rows: Iterable[dict],
    output_dir: os.PathLike | str,
    *,
    rows_per_partition: int = DEFAULT_ROWS_PER_PARTITION,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> list[str]:
    """Stream rows to a sharded Parquet dataset and return partition filenames."""
    with ParquetDatasetWriter(
        output_dir, rows_per_partition=rows_per_partition, batch_size=batch_size
    ) as writer:
        for row in rows:
            writer.write(row)
    return writer.partitions


def _atomic_json(path: Path, value: dict) -> None:
    fd, temp = _new_temp(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(temp, path)
    except Exception:
        temp.unlink(missing_ok=True)
        raise


def build_inventory(
    inputs: Iterable[os.PathLike | str] | os.PathLike | str,
    output: os.PathLike | str,
    *,
    rows_per_partition: int = DEFAULT_ROWS_PER_PARTITION,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict:
    """Build JSONL and Parquet outputs in one pass and return their manifest."""
    sources = _paths(inputs)
    output = Path(output).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    errors: list[dict] = []
    paths = discover_torrents(sources, errors)
    summary = {
        "torrents_discovered": len(paths),
        "torrents_read": 0,
        "torrents_failed": 0,
        "payloads": 0,
        "v1_payloads": 0,
        "v2_payloads": 0,
        "hybrid_payloads": 0,
        "bytes": 0,
        "md5_inferred": 0,
        "exact_sha256": 0,
        "md5_sha256_links": 0,
    }
    jsonl = JSONLWriter(output / JSONL_NAME)
    parquet = ParquetDatasetWriter(
        output / PARQUET_DIR,
        rows_per_partition=rows_per_partition,
        batch_size=batch_size,
    )
    try:
        with jsonl, parquet:
            for path in paths:
                try:
                    rows = torrent_inventory(path)
                except Exception as exc:
                    _record_error(errors, path, f"{type(exc).__name__}: {exc}")
                    continue
                summary["torrents_read"] += 1
                for row in rows:
                    jsonl.write(row)
                    parquet.write(row)
                    summary["payloads"] += 1
                    summary[f"{row['version']}_payloads"] += 1
                    summary["bytes"] += row["size"]
                    summary["md5_inferred"] += bool(row["md5"])
                    summary["exact_sha256"] += bool(row["sha256"])
                    summary["md5_sha256_links"] += md5_sha256_link(row) is not None
    except Exception:
        # Context managers clean up their current temporary files.
        raise

    summary["torrents_failed"] = sum(1 for path in paths if any(
        error["torrent"] == path.as_posix() for error in errors))
    summary["errors"] = len(errors)
    manifest = {
        "schema_version": 1,
        "inputs": [path.as_posix() for path in sources],
        "columns": list(ROW_FIELDS),
        "jsonl": JSONL_NAME,
        "parquet": {
            "path": PARQUET_DIR,
            "partitions": parquet.partitions,
            "rows_per_partition": rows_per_partition,
        },
        "summary": summary,
        "errors": errors,
    }
    _atomic_json(output / MANIFEST_NAME, manifest)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("inputs", nargs="+", metavar="INPUT",
                        help="directory to search recursively, or a .torrent file")
    parser.add_argument("--output", "-o", required=True, help="output directory")
    parser.add_argument("--rows-per-partition", type=int,
                        default=DEFAULT_ROWS_PER_PARTITION)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        manifest = build_inventory(
            args.inputs, args.output,
            rows_per_partition=args.rows_per_partition,
            batch_size=args.batch_size,
        )
    except (OSError, ValueError) as exc:
        parser.exit(1, f"torrent inventory: {exc}\n")
    print(json.dumps(manifest["summary"], ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
