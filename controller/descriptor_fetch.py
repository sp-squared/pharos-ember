"""Fetch, verify and cache .torrent descriptors from an ATor catalogue.

Only catalogue JSON and direct HTTP(S) .torrent URLs are read. Magnet links are
kept as provenance, never resolved, and no payload or torrent client is used.

Run from the repository root::

    python controller/descriptor_fetch.py --output descriptors
    python controller/descriptor_fetch.py --catalogue catalogue.json \
        --name linux --name wiki --min-seeders 2 --output descriptors

Repeated --name filters are alternatives. Selection is deterministic; obsolete
and embargoed records are excluded unless explicitly included. The manifest is
written last and retains every selected catalogue record and per-item error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import requests

try:  # Support both direct CLI use and package imports.
    from .torrentmeta import _raw_info_dict, bdecode
except ImportError:  # pragma: no cover - exercised by direct CLI use
    from torrentmeta import _raw_info_dict, bdecode

DEFAULT_CATALOGUE = "https://raw.githubusercontent.com/Project-ELYX/ATor/main/torrentlist_combined.json"
DEFAULT_MAX_CATALOGUE_SIZE = 64 * 1024 ** 2
DEFAULT_MAX_DESCRIPTOR_SIZE = 64 * 1024 ** 2
DEFAULT_MAX_TORRENTS = 100
CHUNK_SIZE = 1024 * 1024
ANNAS_TORRENT_PREFIX = "https://annas-archive.gl/dyn/small_file/torrents/"
WAYBACK_PREFIX = "https://web.archive.org/web/"
MAX_WAYBACK_REDIRECTS = 3
MANIFEST_NAME = "manifest.json"
_HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class CatalogueError(RuntimeError):
    """The catalogue or run configuration cannot be used."""


def _check_response(response: requests.Response, limit: int) -> None:
    response.raise_for_status()
    length = response.headers.get("Content-Length")
    if length is None:
        return
    try:
        declared = int(length)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid Content-Length: {length!r}") from exc
    if declared < 0:
        raise ValueError(f"invalid Content-Length: {length!r}")
    if declared > limit:
        raise ValueError(f"response Content-Length {declared} exceeds {limit} bytes")


def _remote_bytes(url: str, limit: int, timeout: tuple[float, float]) -> bytes:
    with requests.get(url, stream=True, timeout=timeout) as response:
        _check_response(response, limit)
        data = bytearray()
        for chunk in response.iter_content(CHUNK_SIZE):
            if not chunk:
                continue
            if len(data) + len(chunk) > limit:
                raise ValueError(f"response exceeds {limit} bytes")
            data.extend(chunk)
        return bytes(data)


def load_catalogue(
    source: str,
    *,
    max_size: int = DEFAULT_MAX_CATALOGUE_SIZE,
    timeout: tuple[float, float] = (10.0, 30.0),
) -> list[dict]:
    """Load a bounded local or HTTP(S) JSON catalogue and validate its rows."""
    if source.startswith(("http://", "https://")):
        raw = _remote_bytes(source, max_size, timeout)
    else:
        path = Path(source).expanduser()
        try:
            with path.open("rb") as fh:
                raw = fh.read(max_size + 1)
        except OSError as exc:
            raise CatalogueError(f"cannot read catalogue {source}: {exc}") from exc
        if len(raw) > max_size:
            raise CatalogueError(f"catalogue exceeds {max_size} bytes")
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise CatalogueError(f"catalogue is not valid JSON: {exc}") from exc
    if isinstance(data, dict):
        data = next((data[key] for key in ("rows", "torrents", "records")
                     if isinstance(data.get(key), list)), None)
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise CatalogueError("catalogue must be a JSON array of records, or contain rows")
    return data


def record_name(record: dict) -> str:
    """Return the catalogue's display name, with deterministic safe fallbacks."""
    for key in ("display_name", "name"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value
    url = record.get("url")
    if isinstance(url, str):
        basename = urllib.parse.unquote(urllib.parse.urlsplit(url).path).rsplit("/", 1)[-1]
        if basename:
            return basename
    btih = record.get("btih")
    return btih if isinstance(btih, str) and btih else "descriptor"


def safe_stem(name: str) -> str:
    """Make a single path component while retaining a readable filename stem."""
    stem = unicodedata.normalize("NFKC", name)
    if stem.lower().endswith(".torrent"):
        stem = stem[:-8]
    stem = "".join(c if (c.isalnum() or c in " ._-()[]") else "_" for c in stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    stem = stem.replace(chr(46) * 2, chr(95))
    if not stem or set(stem) <= {"."}:
        stem = "descriptor"
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        stem = "_" + stem
    while len(stem.encode("utf-8")) > 160:
        stem = stem[:-1]
    return stem.rstrip(" .") or "descriptor"


def _integer(record: dict, key: str) -> int | None:
    value = record.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _seeders(record: dict) -> int | None:
    for key in ("seeders", "live_seeders"):
        if key in record:
            return _integer(record, key)
    return None


def _expected_hashes(record: dict) -> tuple[str | None, str | None]:
    value = record.get("btih")
    if not isinstance(value, str):
        return None, None
    if _HEX40.fullmatch(value):
        return value.lower(), None
    if _HEX64.fullmatch(value):
        return None, value.lower()
    return None, None


def select_records(
    records: list[dict],
    *,
    names: list[str] | None = None,
    min_seeders: int | None = None,
    include_obsolete: bool = False,
    include_embargo: bool = False,
    max_data_size: int | None = None,
    max_torrent_size: int | None = None,
    max_torrents: int | None = DEFAULT_MAX_TORRENTS,
) -> tuple[list[dict], dict]:
    """Filter and budget records in stable name/hash/URL order.

    A missing seeder count does not fail --min-seeders. When an aggregate size
    budget is set, records with an unknown corresponding size are not selected.
    """
    terms = [term.casefold() for term in (names or [])]

    def sort_key(index_record):
        index, record = index_record
        name = record_name(record)
        v1, v2 = _expected_hashes(record)
        return (name.casefold(), name, v1 or v2 or "", str(record.get("url") or ""), index)

    if max_torrents == 0:
        return [], {"skipped": {"filtered": 0, "unknown_size": 0, "over_budget": 0},
                    "planned_data_size": 0, "planned_torrent_size": 0}
    selected = []
    skipped = {"filtered": 0, "unknown_size": 0, "over_budget": 0}
    data_total = torrent_total = 0
    for index, record in sorted(enumerate(records), key=sort_key):
        name = record_name(record)
        if terms and not any(term in name.casefold() for term in terms):
            skipped["filtered"] += 1
            continue
        seeders = _seeders(record)
        if min_seeders is not None and seeders is not None and seeders < min_seeders:
            skipped["filtered"] += 1
            continue
        if record.get("obsolete", False) and not include_obsolete:
            skipped["filtered"] += 1
            continue
        if record.get("embargo", False) and not include_embargo:
            skipped["filtered"] += 1
            continue
        data_size = _integer(record, "data_size")
        torrent_size = _integer(record, "torrent_size")
        if ((max_data_size is not None and data_size is None)
                or (max_torrent_size is not None and torrent_size is None)):
            skipped["unknown_size"] += 1
            continue
        if ((max_data_size is not None and data_total + data_size > max_data_size)
                or (max_torrent_size is not None
                    and torrent_total + torrent_size > max_torrent_size)):
            skipped["over_budget"] += 1
            continue
        v1, v2 = _expected_hashes(record)
        selected.append({
            "catalogue_index": index,
            "record": record,
            "name": name,
            "stem": safe_stem(name),
            "expected_v1": v1,
            "expected_v2": v2,
            "data_size": data_size,
            "torrent_size": torrent_size,
        })
        data_total += data_size or 0
        torrent_total += torrent_size or 0
        if max_torrents is not None and len(selected) >= max_torrents:
            break
    return selected, {"skipped": skipped, "planned_data_size": data_total,
                      "planned_torrent_size": torrent_total}


def parse_descriptor(data: bytes) -> dict:
    """Validate a v1, v2 or hybrid descriptor and compute only real identities."""
    meta = bdecode(data)
    if not isinstance(meta, dict) or not isinstance(meta.get(b"info"), dict):
        raise ValueError("torrent has no valid info dictionary")
    info = meta[b"info"]
    raw_info = _raw_info_dict(data)
    if bdecode(raw_info) != info:
        raise ValueError("torrent has an ambiguous info dictionary")
    if not isinstance(info.get(b"name"), bytes) or not info[b"name"]:
        raise ValueError("torrent info has no valid name")
    piece_length = info.get(b"piece length")
    if isinstance(piece_length, bool) or not isinstance(piece_length, int) or piece_length <= 0:
        raise ValueError("torrent info has no valid piece length")

    pieces = info.get(b"pieces")
    has_v1_layout = b"length" in info or isinstance(info.get(b"files"), list)
    has_v1 = isinstance(pieces, bytes) and has_v1_layout
    if has_v1 and len(pieces) % 20:
        raise ValueError("torrent v1 pieces string is not a multiple of 20 bytes")
    is_v2 = info.get(b"meta version") == 2 and isinstance(info.get(b"file tree"), dict)
    if not has_v1 and not is_v2:
        raise ValueError("torrent is neither a valid v1 nor v2 descriptor")
    if has_v1:
        if b"length" in info:
            length = info[b"length"]
            if isinstance(length, bool) or not isinstance(length, int) or length < 0:
                raise ValueError("torrent has an invalid payload length")
        elif not all(isinstance(f, dict) for f in info[b"files"]):
            raise ValueError("torrent has an invalid files list")

    ih1 = hashlib.sha1(raw_info).hexdigest() if has_v1 else None
    ih2 = hashlib.sha256(raw_info).hexdigest() if is_v2 else None
    return {
        "version": "hybrid" if ih1 and ih2 else "v1" if ih1 else "v2",
        "infohash_v1": ih1,
        "infohash_v2": ih2,
        "identity": ih1 or ih2,
        "name": info[b"name"].decode("utf-8", "replace"),
    }


def _verify_expected(parsed: dict, selection: dict) -> None:
    expected_v1 = selection["expected_v1"]
    expected_v2 = selection["expected_v2"]
    if expected_v1 and parsed["infohash_v1"] != expected_v1:
        actual = parsed["infohash_v1"] or "no v1 identity"
        raise ValueError(f"catalogue BTIH {expected_v1} does not match descriptor ({actual})")
    if expected_v2 and parsed["infohash_v2"] != expected_v2:
        actual = parsed["infohash_v2"] or "no v2 identity"
        raise ValueError(f"catalogue v2 hash {expected_v2} does not match descriptor ({actual})")


def _descriptor_filename(stem: str, identity: str) -> str:
    # Even a 32-hex catalogue stem is no longer a bare MD5 after this suffix.
    return f"{stem}--{identity}.torrent"


def _read_valid_cache(path: Path, selection: dict, max_size: int) -> dict | None:
    try:
        if not path.is_file() or path.stat().st_size > max_size:
            return None
        data = path.read_bytes()
        if len(data) > max_size:
            return None
        parsed = parse_descriptor(data)
        _verify_expected(parsed, selection)
        if path.name != _descriptor_filename(selection["stem"], parsed["identity"]):
            return None
    except (OSError, ValueError, KeyError, IndexError, TypeError, RecursionError):
        return None
    return {"parsed": parsed, "bytes": len(data), "path": path}


def _find_cache(selection: dict, output: Path, max_size: int, discover: bool) -> dict | None:
    identity = selection["expected_v1"] or selection["expected_v2"]
    if identity:
        cached = _read_valid_cache(
            output / _descriptor_filename(selection["stem"], identity), selection, max_size)
        if cached or selection["expected_v1"]:
            return cached
        # A v2-keyed hybrid is saved under its actual (v1) identity, so look
        # for that filename too. _read_valid_cache verifies both the v2 hash
        # and that the filename contains the descriptor's actual identity.
    elif not discover:
        return None
    prefix = selection["stem"] + "--"
    try:
        candidates = sorted((p for p in output.iterdir()
                             if p.name.startswith(prefix) and p.name.endswith(".torrent")),
                            key=lambda p: (p.name.casefold(), p.name))
    except OSError:
        return None
    matches = []
    for path in candidates:
        cached = _read_valid_cache(path, selection, max_size)
        if cached:
            matches.append(cached)
    # Never select arbitrarily when more than one valid descriptor matches.
    return matches[0] if len(matches) == 1 else None


def _effective_url(url: str, wayback_snapshot: str | None) -> str:
    """Return the replay URL for recognized Anna's descriptor URLs only."""
    if not url.startswith(ANNAS_TORRENT_PREFIX):
        return url
    if wayback_snapshot is None:
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if (parsed.scheme != "https" or parsed.netloc != "annas-archive.gl"
            or not parsed.path.startswith("/dyn/small_file/torrents/")
            or not parsed.path.lower().endswith(".torrent")):
        return url
    return f"{WAYBACK_PREFIX}{wayback_snapshot}id_/{url}"


def _validate_wayback_url(url: str, *, redirect: bool = False) -> None:
    """Reject replay requests or redirects outside HTTPS web.archive.org/web/."""
    label = "redirect" if redirect else "URL"
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"rejected malformed Wayback {label} {url!r}") from exc
    if (parsed.scheme != "https" or parsed.netloc != "web.archive.org"
            or not parsed.path.startswith("/web/")):
        raise ValueError(
            f"rejected Wayback {label} {url!r}: "
            "only HTTPS web.archive.org/web/ URLs are allowed")


def _write_descriptor_response(response: requests.Response, part: Path, max_size: int) -> None:
    _check_response(response, max_size)
    with part.open("wb") as fh:
        size = 0
        for chunk in response.iter_content(CHUNK_SIZE):
            if not chunk:
                continue
            size += len(chunk)
            if size > max_size:
                raise ValueError(f"descriptor exceeds {max_size} bytes")
            fh.write(chunk)
        fh.flush()
        os.fsync(fh.fileno())


def _download_direct(selection: dict, output: Path, max_size: int,
              timeout: tuple[float, float], wayback_snapshot: str | None = None) -> dict:
    url = selection["record"].get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ValueError("record has no direct HTTP(S) .torrent URL")
    declared = selection["torrent_size"]
    if declared is not None and declared > max_size:
        raise ValueError(f"catalogue torrent_size {declared} exceeds descriptor limit {max_size}")

    identity = selection["expected_v1"] or selection["expected_v2"]
    fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    temporary_name = (_descriptor_filename(selection["stem"], identity) if identity
                      else f"{selection['stem']}--download-{fingerprint}.torrent")
    final = output / temporary_name
    part = Path(str(final) + ".part")
    try:
        with requests.get(url, stream=True, timeout=timeout) as response:
            _check_response(response, max_size)
            with part.open("wb") as fh:
                size = 0
                for chunk in response.iter_content(CHUNK_SIZE):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_size:
                        raise ValueError(f"descriptor exceeds {max_size} bytes")
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
        data = part.read_bytes()
        parsed = parse_descriptor(data)
        _verify_expected(parsed, selection)
        final = output / _descriptor_filename(selection["stem"], parsed["identity"])
        os.replace(part, final)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    return {"parsed": parsed, "bytes": len(data), "path": final}


def _download(selection: dict, output: Path, max_size: int,
              timeout: tuple[float, float], wayback_snapshot: str | None = None) -> dict:
    url = selection["record"].get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ValueError("record has no direct HTTP(S) .torrent URL")
    effective_url = _effective_url(url, wayback_snapshot)
    if effective_url == url:
        result = _download_direct(selection, output, max_size, timeout)
        result["final_url"] = url
        return result

    declared = selection["torrent_size"]
    if declared is not None and declared > max_size:
        raise ValueError(f"catalogue torrent_size {declared} exceeds descriptor limit {max_size}")
    identity = selection["expected_v1"] or selection["expected_v2"]
    fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    temporary_name = (_descriptor_filename(selection["stem"], identity) if identity
                      else f"{selection['stem']}--download-{fingerprint}.torrent")
    final = output / temporary_name
    part = Path(str(final) + ".part")
    final_url = effective_url
    try:
        for redirects_followed in range(MAX_WAYBACK_REDIRECTS + 1):
            _validate_wayback_url(effective_url)
            with requests.get(effective_url, stream=True, timeout=timeout,
                              allow_redirects=False) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    if redirects_followed >= MAX_WAYBACK_REDIRECTS:
                        raise ValueError(
                            f"Wayback redirect limit exceeded ({MAX_WAYBACK_REDIRECTS})")
                    location = response.headers.get("Location")
                    if location is None or not location.strip():
                        raise ValueError(
                            f"Wayback redirect from {effective_url!r} has no Location header")
                    redirect_url = urllib.parse.urljoin(effective_url, location)
                    _validate_wayback_url(redirect_url, redirect=True)
                    effective_url = redirect_url
                    continue
                _write_descriptor_response(response, part, max_size)
                final_url = effective_url
                break
        data = part.read_bytes()
        parsed = parse_descriptor(data)
        _verify_expected(parsed, selection)
        final = output / _descriptor_filename(selection["stem"], parsed["identity"])
        os.replace(part, final)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    return {"parsed": parsed, "bytes": len(data), "path": final,
            "final_url": final_url}


def _atomic_json(path: Path, value: dict) -> None:
    part = Path(str(path) + ".part")
    try:
        with part.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part, path)
    except Exception:
        part.unlink(missing_ok=True)
        raise


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def fetch_descriptors(
    catalogue: str,
    output: os.PathLike | str,
    *,
    names: list[str] | None = None,
    min_seeders: int | None = None,
    include_obsolete: bool = False,
    include_embargo: bool = False,
    max_data_size: int | None = None,
    max_torrent_size: int | None = None,
    max_torrents: int | None = DEFAULT_MAX_TORRENTS,
    max_catalogue_size: int = DEFAULT_MAX_CATALOGUE_SIZE,
    max_descriptor_size: int = DEFAULT_MAX_DESCRIPTOR_SIZE,
    connect_timeout: float = 10.0,
    read_timeout: float = 30.0,
    wayback_snapshot: str | None = None,
) -> dict:
    """Run one descriptor fetch and return its atomically written manifest."""
    if wayback_snapshot is not None and not re.fullmatch(r"[0-9]{14}", wayback_snapshot):
        raise ValueError("wayback_snapshot must be exactly 14 digits")
    timeout = (connect_timeout, read_timeout)
    records = load_catalogue(catalogue, max_size=max_catalogue_size, timeout=timeout)
    retrieved_at = _utc_now()
    selected, selection_summary = select_records(
        records, names=names, min_seeders=min_seeders,
        include_obsolete=include_obsolete, include_embargo=include_embargo,
        max_data_size=max_data_size, max_torrent_size=max_torrent_size,
        max_torrents=max_torrents)
    output = Path(output).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)

    discovery_counts = {}
    for selection in selected:
        if not (selection["expected_v1"] or selection["expected_v2"]):
            key = selection["stem"].casefold()
            discovery_counts[key] = discovery_counts.get(key, 0) + 1

    items = []
    counts = {"downloaded": 0, "reused": 0, "failed": 0}
    for selection in selected:
        source_url = selection["record"].get("url")
        effective_url = (_effective_url(source_url, wayback_snapshot)
                         if isinstance(source_url, str) else source_url)
        item = {"catalogue_index": selection["catalogue_index"],
                "effective_url": effective_url,
                "record": selection["record"], "status": "failed"}
        try:
            identity = selection["expected_v1"] or selection["expected_v2"]
            discover = discovery_counts.get(selection["stem"].casefold(), 0) == 1
            result = _find_cache(selection, output, max_descriptor_size, discover)
            status = "reused"
            if result is None:
                result = _download(selection, output, max_descriptor_size, timeout, wayback_snapshot)
                status = "downloaded"
            item.update(status=status, path=result["path"].name,
                        bytes=result["bytes"], descriptor=result["parsed"])
            if status == "downloaded":
                item["final_url"] = result["final_url"]
            counts[status] += 1
        except Exception as exc:
            item["error"] = f"{type(exc).__name__}: {exc}"
            if identity:
                item["path"] = _descriptor_filename(selection["stem"], identity)
            counts["failed"] += 1
        items.append(item)

    summary = {
        "catalogue_records": len(records),
        "selected": len(selected),
        "cached": counts["downloaded"] + counts["reused"],
        **counts,
        **selection_summary,
    }
    manifest = {
        "schema_version": 1,
        "catalogue_url": catalogue,
        "catalogue_retrieved_at": retrieved_at,
        "configuration": {
            "names": names or [], "min_seeders": min_seeders,
            "include_obsolete": include_obsolete, "include_embargo": include_embargo,
            "max_data_size": max_data_size, "max_torrent_size": max_torrent_size,
            "max_torrents": max_torrents, "max_catalogue_size": max_catalogue_size,
            "max_descriptor_size": max_descriptor_size,
            "connect_timeout": connect_timeout, "read_timeout": read_timeout,
            "wayback_snapshot": wayback_snapshot,
        },
        "summary": summary,
        "items": items,
    }
    _atomic_json(output / MANIFEST_NAME, manifest)
    return manifest


def _non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return number


def _positive(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _wayback_snapshot(value: str) -> str:
    if not re.fullmatch(r"[0-9]{14}", value):
        raise argparse.ArgumentTypeError("must be exactly 14 digits (YYYYMMDDHHMMSS)")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalogue", default=DEFAULT_CATALOGUE,
                        help="catalogue HTTP(S) URL or local JSON path")
    parser.add_argument("--output", "-o", required=True, help="descriptor cache directory")
    parser.add_argument("--name", action="append", default=[], dest="names",
                        help="case-insensitive name substring; repeat for alternatives")
    parser.add_argument("--min-seeders", type=_non_negative,
                        help="minimum known seeders; unknown counts remain eligible")
    parser.add_argument("--include-obsolete", action="store_true")
    parser.add_argument("--include-embargo", action="store_true")
    parser.add_argument("--max-data-size", "--max-data-bytes", type=_non_negative,
                        help="maximum aggregate catalogue data_size in bytes")
    parser.add_argument("--max-torrent-size", "--max-torrent-bytes", type=_non_negative,
                        help="maximum aggregate catalogue torrent_size in bytes")
    parser.add_argument("--max-torrents", type=_non_negative, default=DEFAULT_MAX_TORRENTS)
    parser.add_argument("--max-catalogue-size", type=_non_negative,
                        default=DEFAULT_MAX_CATALOGUE_SIZE)
    parser.add_argument("--max-descriptor-size", "--max-descriptor-bytes", type=_non_negative,
                        default=DEFAULT_MAX_DESCRIPTOR_SIZE)
    parser.add_argument("--connect-timeout", type=_positive, default=10.0)
    parser.add_argument("--read-timeout", type=_positive, default=30.0)
    parser.add_argument(
        "--wayback-snapshot", type=_wayback_snapshot,
        help="14-digit Wayback snapshot for recognized Anna's descriptor URLs")
    args = parser.parse_args(argv)
    try:
        if not args.max_catalogue_size or not args.max_descriptor_size:
            raise CatalogueError("catalogue and descriptor size limits must be positive")
        manifest = fetch_descriptors(
            args.catalogue, args.output, names=args.names, min_seeders=args.min_seeders,
            include_obsolete=args.include_obsolete, include_embargo=args.include_embargo,
            max_data_size=args.max_data_size, max_torrent_size=args.max_torrent_size,
            max_torrents=args.max_torrents, max_catalogue_size=args.max_catalogue_size,
            max_descriptor_size=args.max_descriptor_size,
            connect_timeout=args.connect_timeout, read_timeout=args.read_timeout,
            wayback_snapshot=args.wayback_snapshot)
    except (CatalogueError, OSError, ValueError, requests.RequestException) as exc:
        print(f"descriptor fetch: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(manifest["summary"], ensure_ascii=False, sort_keys=True))
    return 1 if manifest["summary"]["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
