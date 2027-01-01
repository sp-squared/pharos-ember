"""Resumable sliding-window hashing of legacy v1 torrent shards.

The default command is a dry-run plan.  qBittorrent is contacted, preferences
are changed, torrents are added, and data is deleted only with ``--execute``.
The local hashing functions in this module have no client or network dependency.

A successful torrent produces ``partitions/<infohash>.parquet`` before its
scratch download is removed.  ``state.json`` and ``manifest.json`` are replaced
atomically after every important transition.  A missing partition therefore
makes a torrent pending again, while a failed hash or cleanup remains retryable.
"""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tarfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Callable, Iterable, Iterator, Mapping, Sequence

CHUNK_SIZE = 64 * 1024
CHUNK = CHUNK_SIZE
STATE_VERSION = 1
STATE_NAME = "state.json"
MANIFEST_NAME = "manifest.json"
DEFAULT_CATEGORY = "pharos-ember-scratch-v1"
WORKER_TAG = "pharos-ember-scratch-worker"
TAR_EXTENSIONS = (
    ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tbz2",
    ".tar.xz", ".txz", ".tar.zst", ".tzst",
)
V1_VERSIONS = {"v1", "1", "legacy", "legacy-v1", "bt-v1"}
HYBRID_VERSIONS = {"hybrid", "v1+v2", "v1/v2", "both", "v1-v2"}
HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
BASE32_32 = re.compile(r"^[A-Z2-7]{32}$", re.IGNORECASE)
MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
PARTIAL_EXTENSIONS = (".!qb", ".part", ".parts")

log = logging.getLogger("pharos_ember.scratch_worker")


class PlanError(ValueError):
    """The plan or one of its rows cannot be used safely."""


class RetryableError(RuntimeError):
    """A torrent was not completed; a later worker pass may retry it."""


def hash_stream(fh: BinaryIO, check: Callable[[], None] | None = None) -> dict[str, Any]:
    """Hash a stream once, in exact 64 KiB reads, with MD5 and SHA-256 together."""
    md5 = hashlib.md5(usedforsecurity=False)
    sha256 = hashlib.sha256()
    size = 0
    while True:
        chunk = fh.read(CHUNK_SIZE)
        if not chunk:
            break
        md5.update(chunk)
        sha256.update(chunk)
        size += len(chunk)
        if check is not None:
            check()
    return {"size": size, "md5": md5.hexdigest(), "sha256": sha256.hexdigest()}


def inferred_md5(inner_path: str) -> str | None:
    """Infer an MD5 from a 32-hex basename (or its stem), lower-cased.

    Both ``<md5>`` and names such as ``<md5>.bin`` are accepted.  The inferred
    value is only provenance: callers must retain the independently computed MD5.
    """
    basename = PurePosixPath(inner_path.replace("\\", "/")).name
    candidate = basename if MD5_RE.fullmatch(basename) else basename.split(".", 1)[0]
    return candidate.lower() if MD5_RE.fullmatch(candidate) else None


def is_tar_payload(path: str | os.PathLike[str]) -> bool:
    return str(path).lower().endswith(TAR_EXTENSIONS)


def hash_tar_stream(fh: BinaryIO, check: Callable[[], None] | None = None) -> list[dict[str, Any]]:
    """Hash every regular member sequentially using tarfile stream mode.

    Nothing is extracted.  Any malformed/compression error propagates so the
    caller cannot mistake a partial list of members for a completed shard.
    """
    rows: list[dict[str, Any]] = []
    with tarfile.open(fileobj=fh, mode="r|*") as archive:
        for member in archive:
            if not member.isfile():
                continue
            extracted = archive.extractfile(member)
            if extracted is None:
                raise RetryableError(f"could not stream regular TAR member {member.name!r}")
            with extracted:
                result = hash_stream(extracted, check)
            expected = inferred_md5(member.name)
            rows.append({
                "inner_path": member.name,
                **result,
                "expected_md5": expected,
                "md5_mismatch": None if expected is None else result["md5"] != expected,
            })
    return rows


def hash_payload_file(path: str | os.PathLike[str],
                      relative_path: str | None = None,
                      check: Callable[[], None] | None = None) -> list[dict[str, Any]]:
    """Hash a TAR's regular inner files, or a non-TAR payload as one file."""
    full = Path(path)
    rel = relative_path if relative_path is not None else full.name
    with full.open("rb") as fh:
        if is_tar_payload(full):
            return [{"path": rel, "kind": "tar_member", **row}
                    for row in hash_tar_stream(fh, check)]
        result = hash_stream(fh, check)
    expected = inferred_md5(rel)
    return [{
        "path": rel,
        "kind": "file",
        "inner_path": None,
        **result,
        "expected_md5": expected,
        "md5_mismatch": None if expected is None else result["md5"] != expected,
    }]


def _payload_files(root: Path) -> Iterator[tuple[Path, str]]:
    if root.is_file():
        yield root, root.name
        return
    if not root.is_dir():
        raise RetryableError(f"completed payload does not exist or is not a file/directory: {root}")
    files: list[tuple[str, Path]] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for filename in filenames:
            full = Path(directory) / filename
            if not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            files.append((rel, full))
    for rel, full in sorted(files):
        yield full, rel


def hash_shard(path: str | os.PathLike[str],
               check: Callable[[], None] | None = None) -> list[dict[str, Any]]:
    """Hash a completed local payload without qBittorrent or network access.

    Files in multi-file torrents are processed sequentially in relative-path
    order.  No archive member is written to disk.
    """
    root = Path(path)
    rows: list[dict[str, Any]] = []
    for full, rel in _payload_files(root):
        rows.extend(hash_payload_file(full, rel, check))
    return rows


# A descriptive alias for callers that work with one payload file at a time.
hash_payload = hash_shard


def _normalise_infohash(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.lower().startswith("urn:btih:"):
        text = text[9:]
    if HEX40.fullmatch(text):
        return text.lower()
    if BASE32_32.fullmatch(text):
        return base64.b32decode(text.upper()).hex()
    return None


def _infohash_from_source(source: str) -> str | None:
    if not source.lower().startswith("magnet:"):
        return None
    from urllib.parse import parse_qs, urlsplit
    for xt in parse_qs(urlsplit(source).query).get("xt", []):
        got = _normalise_infohash(xt)
        if got:
            return got
    return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _first(row: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        value = row.get(name)
        if value is not None and value != "":
            return value
    return default


@dataclass(frozen=True)
class Shard:
    """One eligible plan row, normalised across JSONL and Parquet inputs."""

    infohash: str
    source: str
    name: str
    version: str
    size: int
    selected: bool = True
    index: int = 0
    extra: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def shard_id(self) -> str:
        return str(self.extra.get("shard_id") or self.extra.get("id") or self.infohash)

    @classmethod
    def from_row(cls, row: Mapping[str, Any], index: int = 0) -> "Shard":
        if not isinstance(row, Mapping):
            raise PlanError(f"plan row {index + 1} is not an object")
        raw_version = str(_first(row, "version", "torrent_version", default="")).strip().lower()
        if raw_version in V1_VERSIONS:
            version = "v1"
        elif raw_version in HYBRID_VERSIONS:
            version = "hybrid"
        elif raw_version in {"v2", "2", "bt-v2"}:
            version = "v2"
        else:
            raise PlanError(f"plan row {index + 1}: missing/unknown torrent version {raw_version!r}")
        source = str(_first(row, "torrent_path", "torrent_file", "magnet", "torrent_url",
                            "url", "source", "torrent", default="")).strip()
        infohash = _normalise_infohash(_first(row, "infohash_v1", "infohash", "hash", "btih"))
        infohash = infohash or _infohash_from_source(source)
        if not infohash:
            raise PlanError(f"plan row {index + 1}: a v1 infohash (hex or base32) is required")
        try:
            size = int(_first(row, "size", "total_size", "size_bytes", "bytes", default=-1))
        except (TypeError, ValueError) as exc:
            raise PlanError(f"plan row {index + 1}: invalid size") from exc
        if size < 0:
            raise PlanError(f"plan row {index + 1}: a non-negative size is required")
        if not source:
            raise PlanError(f"plan row {index + 1}: torrent path, URL, or magnet is required")
        selected = _as_bool(_first(row, "selected", "select", default=True))
        name = str(_first(row, "name", "torrent_name", default=infohash))
        return cls(infohash=infohash, source=source, name=name, version=version,
                   size=size, selected=selected, index=index, extra=dict(row))


@dataclass
class Plan:
    shards: list[Shard]
    rejected: list[dict[str, Any]] = field(default_factory=list)


def parse_plan(rows: Iterable[Mapping[str, Any]]) -> Plan:
    """Sum Task1 payload rows by torrent, preserving first input order.

    Explicit one-row-per-shard plans are unchanged.  A metadata conflict
    invalidates the whole torrent instead of silently choosing one row.
    """
    shards: list[Shard] = []
    rejected: list[dict[str, Any]] = []
    positions: dict[str, int] = {}
    invalid: set[str] = set()
    for index, row in enumerate(rows):
        if isinstance(row, Mapping):
            raw_version = str(_first(
                row, "version", "torrent_version", default="")).strip().lower()
            source = str(_first(
                row, "torrent_path", "torrent_file", "magnet", "torrent_url",
                "url", "source", "torrent", default="")).strip()
            infohash = _normalise_infohash(
                _first(row, "infohash_v1", "infohash", "hash", "btih"))
            if (raw_version in {"v2", "2", "bt-v2"}
                    and not (infohash or _infohash_from_source(source))):
                # Stage 1 emits v2-only payload rows without a v1 infohash.
                # They are complete stage 3 inputs, not malformed legacy plans.
                continue
        try:
            shard = Shard.from_row(row, index)
            if shard.infohash in invalid:
                continue
            position = positions.get(shard.infohash)
            if position is None:
                positions[shard.infohash] = len(shards)
                shards.append(shard)
                continue
            existing = shards[position]
            conflicts = [name for name in ("source", "name", "version", "selected")
                         if getattr(existing, name) != getattr(shard, name)]
            if conflicts:
                invalid.add(shard.infohash)
                details = ", ".join(
                    f"{name} conflict: {getattr(existing, name)!r} != {getattr(shard, name)!r}"
                    for name in conflicts)
                rejected.append({
                    "row": index, "infohash_v1": shard.infohash,
                    "error": (f"plan row {index + 1}: inconsistent metadata for {shard.infohash} "
                              f"(first row {existing.index + 1}): {details}; torrent rejected"),
                })
                continue
            shards[position] = replace(existing, size=existing.size + shard.size)
        except PlanError as exc:
            rejected.append({"row": index, "error": str(exc)})
            if isinstance(row, Mapping):
                infohash = _normalise_infohash(_first(row, "infohash_v1", "infohash", "hash", "btih"))
                if infohash:
                    invalid.add(infohash)
    return Plan([shard for shard in shards if shard.infohash not in invalid], rejected)


def _parquet_paths(value: str | os.PathLike[str]) -> list[Path]:
    """Resolve a Parquet file, inventory directory/root, or glob deterministically."""
    text = str(value)
    candidates = ([Path(match) for match in glob.glob(text, recursive=True)]
                  if glob.has_magic(text) else [Path(value)])
    if not candidates:
        raise PlanError(f"Parquet plan pattern matched nothing: {text}")
    files: dict[str, Path] = {}
    for candidate in candidates:
        if candidate.is_dir():
            parts = sorted(candidate.glob("part-*.parquet"))
            if not parts and (candidate / "parquet").is_dir():
                parts = sorted((candidate / "parquet").glob("part-*.parquet"))
            if not parts:
                raise PlanError(f"no part-*.parquet files in inventory directory: {candidate}")
            for part in parts:
                if part.is_file():
                    files[os.path.normcase(os.path.abspath(part))] = part
        elif candidate.is_file() and candidate.suffix.lower() in {".parquet", ".pq"}:
            files[os.path.normcase(os.path.abspath(candidate))] = candidate
        else:
            raise PlanError(f"not a Parquet plan file or inventory directory: {candidate}")
    return sorted(files.values(), key=lambda path: path.as_posix())


def _iter_parquet_rows(paths: Sequence[Path]) -> Iterator[dict[str, Any]]:
    """Yield one batch at a time; never materialize a whole Parquet input."""
    import pyarrow.parquet as pq
    for path in paths:
        with pq.ParquetFile(path) as parquet:
            for batch in parquet.iter_batches():
                yield from batch.to_pylist()


def load_plan(path: str | os.PathLike[str]) -> Plan:
    """Read JSONL, JSON (a list or ``{"shards": [...]}``), or Parquet rows."""
    full = Path(path)
    suffix = full.suffix.lower()
    if full.is_dir() or glob.has_magic(str(path)) or suffix in {".parquet", ".pq"}:
        return parse_plan(_iter_parquet_rows(_parquet_paths(path)))
    elif suffix == ".json":
        with full.open(encoding="utf-8") as fh:
            value = json.load(fh)
        rows = value.get("shards", value.get("rows")) if isinstance(value, dict) else value
        if not isinstance(rows, list):
            raise PlanError("JSON plan must be a list or contain a shards/rows list")
    else:
        rows = []
        with full.open(encoding="utf-8") as fh:
            for line_number, line in enumerate(fh, 1):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise PlanError(f"{full}:{line_number}: invalid JSON: {exc}") from exc
    return parse_plan(rows)


def _entry_size(value: Shard | Mapping[str, Any]) -> int:
    if isinstance(value, Shard):
        return value.size
    return int(value.get("size", value.get("total_size", 0)) or 0)


def _entry_hash(value: Shard | Mapping[str, Any]) -> str:
    if isinstance(value, Shard):
        return value.infohash
    return str(value.get("infohash", value.get("hash", ""))).lower()


def select_window(shards: Sequence[Shard], *, max_active: int,
                  max_bytes: int,
                  active: Iterable[Shard | Mapping[str, Any]] = (),
                  completed: Iterable[str] = ()) -> list[Shard]:
    """Select the next input-ordered window under both hard limits.

    Active items consume slots and their declared sizes consume byte budget.
    v2, unselected, active, completed, and individually oversized shards are
    never selected.  An oversized shard does not prevent later small ones from
    making progress.
    """
    if max_active < 1 or max_bytes < 0:
        raise ValueError("max_active must be positive and max_bytes non-negative")
    active_items = list(active)
    active_hashes = {_entry_hash(item) for item in active_items}
    done = {str(value).lower() for value in completed} | active_hashes
    used = sum(_entry_size(item) for item in active_items)
    slots = max_active - len(active_items)
    chosen: list[Shard] = []
    if slots <= 0:
        return chosen
    for shard in shards:
        if (not shard.selected or shard.version not in {"v1", "hybrid"}
                or shard.infohash in done or shard.size > max_bytes):
            continue
        if used + shard.size > max_bytes:
            continue
        chosen.append(shard)
        used += shard.size
        slots -= 1
        done.add(shard.infohash)
        if slots == 0:
            break
    return chosen


class SlidingWindow:
    """Reusable planner facade; useful independently of the client worker."""

    def __init__(self, max_active: int, max_bytes: int) -> None:
        self.max_active = max_active
        self.max_bytes = max_bytes

    def select(self, shards: Sequence[Shard],
               active: Iterable[Shard | Mapping[str, Any]] = (),
               completed: Iterable[str] = ()) -> list[Shard]:
        return select_window(shards, max_active=self.max_active, max_bytes=self.max_bytes,
                             active=active, completed=completed)


# ----------------------------- atomic output -----------------------------
def atomic_json(path: str | os.PathLike[str], value: Any) -> None:
    full = Path(path)
    full.parent.mkdir(parents=True, exist_ok=True)
    temporary = full.with_name(full.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temporary, full)


def parquet_schema():
    import pyarrow as pa
    return pa.schema([
        ("infohash_v1", pa.string()),
        ("shard_id", pa.string()),
        ("torrent_name", pa.string()),
        ("path", pa.string()),
        ("kind", pa.string()),
        ("inner_path", pa.string()),
        ("size", pa.int64()),
        ("md5", pa.string()),
        ("sha256", pa.string()),
        ("expected_md5", pa.string()),
        ("md5_mismatch", pa.bool_()),
    ])


def write_partition(path: str | os.PathLike[str], shard: Shard,
                    payload_rows: Sequence[Mapping[str, Any]]) -> None:
    """Atomically write exactly one Parquet partition for one hashed torrent."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    full = Path(path)
    full.parent.mkdir(parents=True, exist_ok=True)
    temporary = full.with_name(full.name + ".tmp")
    common = {"infohash_v1": shard.infohash, "shard_id": shard.shard_id,
              "torrent_name": shard.name}
    rows = [{**common, **dict(row)} for row in payload_rows]
    try:
        table = pa.Table.from_pylist(rows, schema=parquet_schema())
        pq.write_table(table, temporary, compression="zstd")
        os.replace(temporary, full)
    finally:
        # A failed write has no final partition; remove only our temporary file.
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _same_path(left: str | os.PathLike[str], right: str | os.PathLike[str]) -> bool:
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))


def _inside(path: str | os.PathLike[str], root: Path) -> bool:
    try:
        candidate = os.path.realpath(str(path))
        base = os.path.realpath(str(root))
        return os.path.commonpath([candidate, base]) == base
    except (OSError, ValueError):
        return False


def _torrent_hash(torrent: Mapping[str, Any]) -> str:
    return str(torrent.get("hash", "")).lower()


def _torrent_tags(torrent: Mapping[str, Any]) -> set[str]:
    tags = torrent.get("tags", "")
    if isinstance(tags, str):
        return {tag.strip() for tag in tags.split(",") if tag.strip()}
    return {str(tag).strip() for tag in tags if str(tag).strip()}


def _completed(torrent: Mapping[str, Any]) -> bool:
    try:
        if float(torrent.get("progress", 0)) < 1:
            return False
        if "amount_left" in torrent and int(torrent.get("amount_left") or 0) != 0:
            return False
        return True
    except (TypeError, ValueError):
        return False


class ScratchWorker:
    """Execute a resumable plan against a qBittorrent-compatible client."""

    def __init__(self, client: Any, shards: Sequence[Shard], *,
                 scratch_dir: str | os.PathLike[str],
                 output_dir: str | os.PathLike[str],
                 category: str = DEFAULT_CATEGORY,
                 max_active: int = 2,
                 max_bytes: int = 10 * 1024 ** 3,
                 tag: str = WORKER_TAG) -> None:
        if max_active < 1 or max_bytes < 0:
            raise ValueError("max_active must be positive and max_bytes non-negative")
        self.client = client
        self.shards = list(shards)
        self.by_hash = {shard.infohash: shard for shard in self.shards}
        self.scratch_dir = Path(scratch_dir)
        self.incomplete_dir = self.scratch_dir / "incomplete"
        self.complete_dir = self.scratch_dir / "complete"
        self.output_dir = Path(output_dir)
        self.partition_dir = self.output_dir / "partitions"
        self.state_path = self.output_dir / STATE_NAME
        self.manifest_path = self.output_dir / MANIFEST_NAME
        self.category = category
        self.max_active = max_active
        self.max_bytes = max_bytes
        self.tag = tag
        self._state: dict[str, Any] | None = None

    def configure(self) -> None:
        """Create scratch folders and apply the isolated qBittorrent settings."""
        from archival import preferences
        self.incomplete_dir.mkdir(parents=True, exist_ok=True)
        self.complete_dir.mkdir(parents=True, exist_ok=True)
        self.partition_dir.mkdir(parents=True, exist_ok=True)
        self.client.ensure_category(self.category, str(self.complete_dir))
        self.client.set_preferences(preferences(
            str(self.complete_dir), str(self.incomplete_dir), max_downloads=self.max_active))

    def _partition(self, shard: Shard) -> Path:
        return self.partition_dir / f"{shard.infohash}.parquet"

    def _blank_state(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "category": self.category,
            "tag": self.tag,
            "complete_dir": str(self.complete_dir),
            "torrents": {
                shard.infohash: {
                    "infohash": shard.infohash,
                    "name": shard.name,
                    "status": "pending",
                    "added_by_worker": False,
                    "attempts": 0,
                    "error": None,
                }
                for shard in self.shards
            },
        }

    def _load_state(self) -> dict[str, Any]:
        if self._state is not None:
            return self._state
        try:
            with self.state_path.open(encoding="utf-8") as fh:
                state = json.load(fh)
        except FileNotFoundError:
            state = self._blank_state()
        except (json.JSONDecodeError, OSError) as exc:
            raise RetryableError(f"cannot safely resume state {self.state_path}: {exc}") from exc
        if (state.get("version") != STATE_VERSION or state.get("category") != self.category
                or state.get("tag") != self.tag
                or not _same_path(state.get("complete_dir", ""), self.complete_dir)):
            raise RetryableError("state belongs to a different scratch-worker configuration")
        torrents = state.setdefault("torrents", {})
        for shard in self.shards:
            entry = torrents.setdefault(shard.infohash, self._blank_state()["torrents"][shard.infohash])
            entry.setdefault("attempts", 0)
            entry.setdefault("error", None)
            entry.setdefault("added_by_worker", False)
            # A final state without its durable partition is not complete.
            if entry.get("status") in {"hashed", "complete"} and not self._partition(shard).is_file():
                entry.update(status="pending", added_by_worker=False,
                             error="partition missing; torrent will be retried")
        # Never operate on rows removed from the current plan.
        state["torrents"] = {key: value for key, value in torrents.items() if key in self.by_hash}
        self._state = state
        return state

    def _save_state(self) -> None:
        assert self._state is not None
        atomic_json(self.state_path, self._state)

    def _save_manifest(self) -> None:
        state = self._load_state()
        partitions = []
        for shard in self.shards:
            entry = state["torrents"][shard.infohash]
            if entry["status"] not in {"hashed", "complete"}:
                continue
            partitions.append({
                "infohash_v1": shard.infohash,
                "shard_id": shard.shard_id,
                "name": shard.name,
                "partition": self._partition(shard).name,
                "rows": entry.get("rows", 0),
                "bytes": entry.get("bytes", 0),
                "md5_mismatches": entry.get("md5_mismatches", 0),
                "status": entry["status"],
            })
        atomic_json(self.manifest_path, {
            "version": STATE_VERSION,
            "category": self.category,
            "partitions": partitions,
        })

    def _owned_torrent(self, torrent: Mapping[str, Any]) -> bool:
        return (torrent.get("category") == self.category and self.tag in _torrent_tags(torrent)
                and _same_path(torrent.get("save_path", self.complete_dir), self.complete_dir))

    def _content_path(self, shard: Shard, entry: Mapping[str, Any],
                      torrent: Mapping[str, Any] | None = None) -> Path:
        value = ((torrent or {}).get("content_path") or entry.get("content_path")
                 or str(self.complete_dir / shard.name))
        path = Path(value)
        if not _inside(path, self.complete_dir) or _same_path(path, self.complete_dir):
            raise RetryableError(f"refusing payload outside isolated complete directory: {path}")
        return path

    def _reconcile(self, state: dict[str, Any], current: dict[str, Mapping[str, Any]]) -> None:
        for shard in self.shards:
            entry = state["torrents"][shard.infohash]
            status = entry["status"]
            if status == "complete":
                continue
            torrent = current.get(shard.infohash)
            if torrent is None:
                if status != "hashed":
                    entry.update(status="pending", added_by_worker=False)
                continue
            if entry.get("added_by_worker"):
                if not self._owned_torrent(torrent):
                    entry.update(status="blocked", added_by_worker=False,
                                 error="worker torrent changed category, tag, or save path; left untouched")
                continue
            if status in {"pending", "failed"}:
                if self._owned_torrent(torrent):
                    # Recovers a crash after qBittorrent accepted an add but
                    # before its state transition reached disk.
                    entry.update(status="added", added_by_worker=True, error=None,
                                 content_path=str(self._content_path(shard, entry, torrent)))
                else:
                    entry.update(status="blocked", added_by_worker=False,
                                 error="infohash already exists outside this worker; left untouched")

    def _active_items(self, state: dict[str, Any], current: dict[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
        active = []
        for shard in self.shards:
            entry = state["torrents"][shard.infohash]
            if (shard.infohash in current and entry.get("added_by_worker")
                    and entry["status"] in {"added", "failed", "hashed"}):
                actual = current[shard.infohash].get("total_size", shard.size)
                active.append({"infohash": shard.infohash, "size": max(shard.size, int(actual or 0))})
        return active

    def _add(self, shard: Shard) -> None:
        source = shard.source
        kwargs = {"category": self.category, "tags": [self.tag], "save_path": str(self.complete_dir)}
        if source.lower().startswith(("magnet:", "http://", "https://")):
            self.client.add(url=source, filename=f"{shard.infohash}.torrent", **kwargs)
        else:
            with Path(source).open("rb") as fh:
                self.client.add(torrent_bytes=fh.read(), filename=Path(source).name, **kwargs)

    def _commit_hash(self, shard: Shard, entry: dict[str, Any], payload: Path) -> None:
        rows = hash_shard(payload)
        # No state or manifest says hashed until this atomic replace succeeds.
        write_partition(self._partition(shard), shard, rows)
        entry.update(status="hashed", error=None, rows=len(rows),
                     bytes=sum(int(row["size"]) for row in rows),
                     md5_mismatches=sum(row["md5_mismatch"] is True for row in rows))
        self._save_manifest()
        self._save_state()

    def _remove_abandoned_payload(self, path: Path) -> None:
        """Remove only a recorded worker payload after its torrent has gone."""
        if not path.exists() and not path.is_symlink():
            return
        if not _inside(path, self.complete_dir) or _same_path(path, self.complete_dir):
            raise RetryableError(f"refusing abandoned-data cleanup outside scratch: {path}")
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()

    def _cleanup(self, shard: Shard, entry: dict[str, Any],
                 torrent: Mapping[str, Any] | None) -> None:
        if not entry.get("added_by_worker") or entry["status"] != "hashed":
            raise RetryableError("cleanup refused: torrent is not worker-owned and hashed")
        if not self._partition(shard).is_file():
            entry.update(status="pending", added_by_worker=False, error="partition missing before cleanup")
            self._save_state()
            return
        if torrent is not None:
            if not self._owned_torrent(torrent):
                raise RetryableError("cleanup refused: category, ownership tag, or save path changed")
            self._content_path(shard, entry, torrent)  # validate before deleteFiles=true
            self.client.delete([shard.infohash], delete_files=True)
        else:
            self._remove_abandoned_payload(self._content_path(shard, entry))
        entry.update(status="complete", error=None, added_by_worker=False)
        self._save_manifest()
        self._save_state()

    def run_once(self, *, retry_failed: bool = True) -> dict[str, int]:
        """One add/poll/hash/cleanup pass; safe to call again after interruption."""
        state = self._load_state()
        current_list = self.client.torrents()
        current = {_torrent_hash(t): t for t in current_list if _torrent_hash(t) in self.by_hash}
        self._reconcile(state, current)

        active = self._active_items(state, current)
        unavailable = {h for h, e in state["torrents"].items() if e["status"] != "pending"}
        candidates = []
        for shard in self.shards:
            entry = state["torrents"][shard.infohash]
            if entry["status"] == "failed" and shard.infohash not in current and retry_failed:
                entry["status"] = "pending"
            if entry["status"] == "pending":
                candidates.append(shard)
        unavailable = {h for h, e in state["torrents"].items()
                       if e["status"] != "pending" and h not in {s.infohash for s in candidates}}
        selected = select_window(candidates, max_active=self.max_active, max_bytes=self.max_bytes,
                                 active=active, completed=unavailable)
        added = 0
        attempted_adds: set[str] = set()
        for shard in selected:
            attempted_adds.add(shard.infohash)
            entry = state["torrents"][shard.infohash]
            try:
                self._add(shard)
            except Exception as exc:
                entry.update(status="failed", added_by_worker=False,
                             error=f"add failed (retryable): {exc}"[:500])
                self._save_state()
                continue
            entry.update(status="added", added_by_worker=True, error=None,
                         content_path=str(self.complete_dir / shard.name))
            added += 1
            self._save_state()

        if added:
            current_list = self.client.torrents()
            current = {_torrent_hash(t): t for t in current_list if _torrent_hash(t) in self.by_hash}

        hashed = cleaned = 0
        for shard in self.shards:
            entry = state["torrents"][shard.infohash]
            if entry["status"] in {"complete", "pending", "blocked"}:
                continue
            torrent = current.get(shard.infohash)
            if entry["status"] == "failed" and not retry_failed:
                continue
            try:
                if torrent is None:
                    if shard.infohash in attempted_adds:
                        # Keep a failed add visible as failed.  A successful add
                        # may take one API poll to appear in torrents/info.
                        continue
                    if entry["status"] == "hashed":
                        self._cleanup(shard, entry, None)
                        cleaned += 1
                    else:
                        entry.update(status="pending", added_by_worker=False)
                        self._save_state()
                    continue
                if not entry.get("added_by_worker") or not self._owned_torrent(torrent):
                    continue
                entry["content_path"] = str(self._content_path(shard, entry, torrent))
                if entry["status"] == "hashed":
                    self._cleanup(shard, entry, torrent)
                    cleaned += 1
                    continue
                if not _completed(torrent):
                    if entry["status"] == "failed":
                        entry.update(status="added", error=None)
                    continue
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
                payload = self._content_path(shard, entry, torrent)
                self._commit_hash(shard, entry, payload)
                hashed += 1
                self._cleanup(shard, entry, torrent)
                cleaned += 1
            except Exception as exc:
                # A final partition exists only after _commit_hash succeeded.
                # Hash failures stay failed; cleanup failures remain hashed.
                if entry["status"] != "hashed":
                    entry["status"] = "failed"
                entry["error"] = f"{type(exc).__name__}: {exc}"[:500]
                self._save_state()

        waiting = sum(1 for h, t in current.items()
                      if state["torrents"][h].get("added_by_worker") and not _completed(t))
        errors = sum(e["status"] in {"failed", "blocked"} for e in state["torrents"].values())
        complete = sum(e["status"] == "complete" for e in state["torrents"].values())
        self._save_state()
        return {"selected": len(selected), "added": added, "hashed": hashed,
                "cleaned": cleaned, "waiting": waiting, "errors": errors,
                "complete": complete, "total": len(self.shards)}

    def run(self, *, poll_interval: float = 30.0, max_polls: int = 0) -> dict[str, int]:
        """Configure and poll until done, stalled by errors, or max_polls (0=forever)."""
        self.configure()
        polls = 0
        summary: dict[str, int] = {}
        while True:
            polls += 1
            summary = self.run_once(retry_failed=(polls == 1))
            if summary["complete"] == summary["total"]:
                break
            if max_polls and polls >= max_polls:
                break
            # A run retries failures on its next invocation, not in a tight loop.
            if summary["errors"] and not summary["waiting"] and not summary["added"] and not summary["hashed"]:
                break
            time.sleep(poll_interval)
        return summary


def parse_bytes(value: str) -> int:
    """Parse bytes or a binary size such as 500MiB/10GiB for the CLI."""
    match = re.fullmatch(r"\s*(\d+)\s*([kmgt]?i?b?)?\s*", value, re.IGNORECASE)
    if not match:
        raise argparse.ArgumentTypeError(f"invalid byte size: {value!r}")
    number = int(match.group(1))
    unit = (match.group(2) or "").lower().rstrip("b")
    powers = {"": 0, "k": 1, "ki": 1, "m": 2, "mi": 2,
              "g": 3, "gi": 3, "t": 4, "ti": 4}
    if unit not in powers:
        raise argparse.ArgumentTypeError(f"invalid byte size: {value!r}")
    return number * 1024 ** powers[unit]


def _dry_run(plan: Plan, max_active: int, max_bytes: int) -> dict[str, Any]:
    eligible = [shard for shard in plan.shards if shard.selected and shard.version in {"v1", "hybrid"}]
    selected = select_window(plan.shards, max_active=max_active, max_bytes=max_bytes)
    return {
        "mode": "dry-run (use --execute for qBittorrent changes/downloads)",
        "eligible": len(eligible),
        "total_size": sum(shard.size for shard in eligible),
        "selected_size": sum(shard.size for shard in selected),
        "selected": [{"infohash_v1": s.infohash, "name": s.name, "version": s.version,
                      "size": s.size, "source": s.source} for s in selected],
        "rejected": plan.rejected,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", help="JSONL, JSON, or Parquet shard plan")
    parser.add_argument("--scratch-dir", default="scratch-worker", help="isolated incomplete/complete parent")
    parser.add_argument("--output-dir", help="partitions/state/manifest (default: SCRATCH_DIR/output)")
    parser.add_argument("--category", default=DEFAULT_CATEGORY)
    parser.add_argument("--max-active", type=int, default=2)
    parser.add_argument("--max-bytes", type=parse_bytes, default=10 * 1024 ** 3)
    parser.add_argument("--poll-interval", type=float, default=30.0)
    parser.add_argument("--max-polls", type=int, default=0, help="0 keeps polling; 1 performs one pass")
    parser.add_argument("--qbit-url", default="http://127.0.0.1:8080")
    parser.add_argument("--qbit-user", default=os.environ.get("QBIT_USER", "admin"))
    parser.add_argument("--qbit-password", default=os.environ.get("QBIT_PASS", ""))
    parser.add_argument("--execute", action="store_true",
                        help="actually configure qBittorrent, download, and remove worker-owned data")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        plan = load_plan(args.plan)
        if not args.execute:
            print(json.dumps(_dry_run(plan, args.max_active, args.max_bytes), indent=2))
            return 1 if plan.rejected else 0
        if not args.qbit_password:
            raise PlanError("--qbit-password or QBIT_PASS is required with --execute")
        from qbit import Qbit
        client = Qbit(args.qbit_url, args.qbit_user, args.qbit_password)
        client.login()
        output_dir = args.output_dir or str(Path(args.scratch_dir) / "output")
        worker = ScratchWorker(client, plan.shards, scratch_dir=args.scratch_dir,
                               output_dir=output_dir, category=args.category,
                               max_active=args.max_active, max_bytes=args.max_bytes)
        summary = worker.run(poll_interval=args.poll_interval, max_polls=args.max_polls)
        print(json.dumps({"mode": "execute", "summary": summary, "rejected": plan.rejected}, indent=2))
        return 1 if summary["errors"] or plan.rejected else 0
    except (OSError, PlanError, RetryableError, ValueError) as exc:
        log.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
