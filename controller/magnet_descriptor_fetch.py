"""Fetch verified .torrent metadata from v1 magnets with isolated aria2c runs.

This command deliberately contacts BitTorrent trackers and peers. It never uses
qBittorrent and always disables payload following. Execution requires --execute;
without it the command only validates input, reuses valid cached descriptors and
writes a plan. Every attempt uses a fresh scratch directory and a hard timeout.
Completed descriptors are validated again on every resume; failures are retried
only by a later invocation, never in a tight loop.

Run from the repository root::

    python controller/magnet_descriptor_fetch.py magnets.txt --output magnet-run
    python controller/magnet_descriptor_fetch.py magnets.txt --output magnet-run \
        --aria2c /path/to/aria2c --execute

The output contains descriptors/, results/, scratch/ and manifest.json. Logs and
unrecognized scratch files are retained for diagnosis. Only a bounded, bencoded
.torrent whose real v1 infohash matches its magnet is promoted to descriptors/.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

try:  # Support both direct CLI use and package imports.
    from .descriptor_fetch import (
        _atomic_json,
        _descriptor_filename,

        _read_valid_cache,
        _verify_expected,
        parse_descriptor,
        safe_stem,
    )
    from .sources import parse_magnet
except ImportError:  # pragma: no cover - exercised by direct CLI use
    from descriptor_fetch import (
        _atomic_json,
        _descriptor_filename,

        _read_valid_cache,
        _verify_expected,
        parse_descriptor,
        safe_stem,
    )
    from sources import parse_magnet

DEFAULT_TIMEOUT = 180.0
DEFAULT_MAX_DESCRIPTOR_SIZE = 64 * 1024**2
DEFAULT_MAX_MAGNETS = 100
MAX_INPUT_BYTES = 16 * 1024**2
_HEX40 = re.compile(r"^[0-9a-f]{40}$")


class MagnetInputError(ValueError):
    """The magnet input or execution configuration is invalid."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_magnets(source: os.PathLike | str, *, max_magnets: int = DEFAULT_MAX_MAGNETS) -> tuple[list[dict], int]:
    """Read, validate and deduplicate v1 magnets in stable input order."""
    if max_magnets <= 0:
        raise MagnetInputError("max_magnets must be positive")
    path = Path(source).expanduser()
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise MagnetInputError(f"cannot read magnet input {source}: {exc}") from exc
    if len(raw) > MAX_INPUT_BYTES:
        raise MagnetInputError(f"magnet input exceeds {MAX_INPUT_BYTES} bytes")
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise MagnetInputError("magnet input is not valid UTF-8") from exc

    items = []
    seen = set()
    duplicates = 0
    for line_number, raw_line in enumerate(lines, 1):
        uri = raw_line.strip()
        if not uri or uri.startswith("#"):
            continue
        try:
            parsed = urllib.parse.urlsplit(uri)
            if parsed.scheme.lower() != "magnet":
                raise ValueError("source is not a magnet URI")
            xt = urllib.parse.parse_qs(parsed.query).get('xt', [])
            if sum(value.lower().startswith('urn:btih:') for value in xt) != 1:
                raise ValueError('magnet must contain exactly one v1 BTIH')
            infohash, _trackers, display_name = parse_magnet(uri)
            if not infohash or not _HEX40.fullmatch(infohash):
                raise ValueError("magnet must contain exactly one valid 40-hex v1 BTIH")
        except (ValueError, TypeError) as exc:
            raise MagnetInputError(f"invalid magnet on line {line_number}: {exc}") from exc
        if infohash in seen:
            duplicates += 1
            continue
        if len(items) >= max_magnets:
            raise MagnetInputError(f"magnet input exceeds the {max_magnets}-magnet limit")
        seen.add(infohash)
        name = display_name.strip() or f"{infohash}.torrent"
        items.append({
            "line": line_number,
            "magnet": uri,
            "name": name,
            "stem": safe_stem(name),
            "expected_v1": infohash,
            "expected_v2": None,
        })
    return items, duplicates


def build_command(executable: os.PathLike | str, scratch: Path, magnet: str) -> list[str]:
    """Build an argv list that cannot follow metadata into payload download."""
    return [
        str(executable),
        "--no-conf=true",
        "--bt-metadata-only=true",
        "--bt-save-metadata=true",
        "--follow-torrent=false",
        "--enable-rpc=false",
        f"--dht-file-path={scratch / 'dht.dat'}",
        f"--dht-file-path6={scratch / 'dht6.dat'}",
        f"--dir={scratch}",
        magnet,
    ]


def _resolve_executable(value: str) -> Path:
    if not value.strip():
        raise MagnetInputError("--aria2c must not be empty")
    located = shutil.which(value)
    if located is None:
        raise MagnetInputError(f"aria2c executable not found: {value}")
    path = Path(located).resolve()
    if not path.is_file():
        raise MagnetInputError(f"aria2c executable is not a file: {path}")
    return path


def _run_aria2(executable: Path, scratch: Path, magnet: str, timeout: float) -> dict:
    """Run one bounded child process, retaining its combined output as a log."""
    log_path = scratch / "aria2.log"
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    process = subprocess.Popen(
        build_command(executable, scratch, magnet),
        cwd=scratch,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        shell=False,
        creationflags=creationflags,
    )
    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        output, _ = process.communicate()
    except BaseException:
        process.kill()
        process.communicate()
        raise
    log_path.write_bytes(output)
    if process.returncode is None:
        raise RuntimeError("aria2c process did not terminate")
    return {
        "returncode": process.returncode,
        "timed_out": timed_out,
        "log": str(log_path),
    }


def _scratch_outputs(scratch: Path) -> tuple[list[dict], list[Path]]:
    """Inventory regular outputs without following links outside scratch."""
    contents = []
    candidates = []
    for path in sorted(scratch.rglob("*")):
        if path.name in {"aria2.log", "dht.dat", "dht6.dat"}:
            continue
        relative = str(path.relative_to(scratch))
        if path.is_symlink():
            contents.append({"path": relative, "kind": "symlink"})
            continue
        if not path.is_file():
            continue
        size = path.stat().st_size
        contents.append({"path": relative, "kind": "file", "bytes": size})
        if path.suffix.lower() == ".torrent" and 0 < size <= DEFAULT_MAX_DESCRIPTOR_SIZE:
            candidates.append(path)
    return contents, candidates


def _promote_descriptor(scratch: Path, destination: Path, item: dict, max_size: int) -> tuple[dict, list[dict]]:
    contents = []
    candidates = []
    for path in sorted(scratch.rglob("*")):
        if path.name in {"aria2.log", "dht.dat", "dht6.dat"}:
            continue
        relative = str(path.relative_to(scratch))
        if path.is_symlink():
            contents.append({"path": relative, "kind": "symlink"})
            continue
        if not path.is_file():
            continue
        size = path.stat().st_size
        contents.append({"path": relative, "kind": "file", "bytes": size})
        if path.suffix.lower() == ".torrent" and 0 < size <= max_size:
            candidates.append(path)
    if len(candidates) != 1:
        raise ValueError(
            "no bounded .torrent descriptor was produced" if not candidates
            else f"refusing {len(candidates)} ambiguous descriptor candidates")
    candidate = candidates[0]
    data = candidate.read_bytes()
    parsed = parse_descriptor(data)
    _verify_expected(parsed, item)
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    try:
        with part.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, destination)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    return {"parsed": parsed, "bytes": len(data)}, contents


def _previous_attempts(path: Path, infohash: str) -> int:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        attempts = value.get("attempts", 0)
        if value.get("infohash_v1") == infohash and isinstance(attempts, int) and attempts >= 0:
            return attempts
    except (OSError, ValueError, TypeError):
        pass
    return 0


def _summary(items: list[dict], discovered: int, duplicates: int) -> dict:
    counts = {status: sum(row["status"] == status for row in items)
              for status in ("downloaded", "reused", "failed", "planned")}
    return {"discovered": discovered, "selected": len(items), "duplicates": duplicates, **counts}


def fetch_magnets(
    source: os.PathLike | str,
    output: os.PathLike | str,
    *,
    aria2c: str = "aria2c",
    timeout: float = DEFAULT_TIMEOUT,
    max_descriptor_size: int = DEFAULT_MAX_DESCRIPTOR_SIZE,
    max_magnets: int = DEFAULT_MAX_MAGNETS,
    execute: bool = False,
    runner=None,
) -> dict:
    """Plan or execute a sequential, resumable metadata-only magnet batch."""
    if timeout <= 0:
        raise MagnetInputError("timeout must be positive")
    if max_descriptor_size <= 0:
        raise MagnetInputError("max_descriptor_size must be positive")
    items, duplicates = read_magnets(source, max_magnets=max_magnets)
    output = Path(output).expanduser().resolve()
    descriptors = output / "descriptors"
    results = output / "results"
    scratch_root = output / "scratch"
    descriptors.mkdir(parents=True, exist_ok=True)
    results.mkdir(parents=True, exist_ok=True)
    executable = _resolve_executable(aria2c) if execute else None
    runner = runner or _run_aria2
    manifest = {
        "schema_version": 1,
        "source": str(Path(source).expanduser().resolve()),
        "configuration": {
            "aria2c": str(executable) if executable else aria2c,
            "execute": execute,
            "timeout_seconds": timeout,
            "max_descriptor_size": max_descriptor_size,
            "max_magnets": max_magnets,
            "metadata_only": True,
            "follow_torrent": False,
        },
        "summary": _summary([], len(items) + duplicates, duplicates),
        "items": [],
    }

    for item in items:
        identity = item["expected_v1"]
        result_path = results / f"{identity}.json"
        attempts = _previous_attempts(result_path, identity)
        filename = _descriptor_filename(item["stem"], identity)
        destination = descriptors / filename
        base = {
            "line": item["line"],
            "name": item["name"],
            "infohash_v1": identity,
            "path": f"descriptors/{filename}",
            "attempts": attempts,
        }
        cached = _read_valid_cache(destination, item, max_descriptor_size)
        if cached is not None:
            row = {**base, "status": "reused", "descriptor": cached["parsed"],
                   "bytes": cached["bytes"]}
        elif not execute:
            row = {**base, "status": "planned"}
        else:
            scratch_root.mkdir(parents=True, exist_ok=True)
            prefix = safe_stem(item["stem"])[:48].rstrip(" .") or "magnet"
            scratch = Path(tempfile.mkdtemp(prefix=f"{prefix}--{identity}--", dir=scratch_root)).resolve()
            row = {**base, "status": "failed", "attempts": attempts + 1,
                   "scratch": str(scratch.relative_to(output)), "started_at": _utc_now()}
            try:
                run = runner(executable, scratch, item["magnet"], timeout)
                row.update(run)
                if run.get("timed_out"):
                    raise TimeoutError(f"aria2c exceeded the {timeout:g}-second timeout")
                if run.get("returncode") != 0:
                    raise RuntimeError(f"aria2c exited with status {run.get('returncode')}")
                promoted, contents = _promote_descriptor(scratch, destination, item, max_descriptor_size)
                row.update(status="downloaded", descriptor=promoted["parsed"],
                           bytes=promoted["bytes"], scratch_outputs=contents)
            except (OSError, ValueError, RuntimeError, TimeoutError, KeyError,
                    IndexError, TypeError, RecursionError) as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"
                try:
                    row["scratch_outputs"] = _scratch_outputs(scratch)[0]
                except OSError:
                    pass
            row["finished_at"] = _utc_now()
            if row.get("log"):
                row["log"] = str(Path(row["log"]).relative_to(output))
        _atomic_json(result_path, row)
        manifest["items"].append(row)
        manifest["summary"] = _summary(manifest["items"], len(items) + duplicates, duplicates)
        _atomic_json(output / "manifest.json", manifest)
    return manifest


def _positive(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("magnets", help="UTF-8 text file containing one v1 magnet per line")
    parser.add_argument("--output", "-o", required=True, help="batch state and descriptor directory")
    parser.add_argument("--aria2c", default="aria2c", help="aria2c executable or PATH name")
    parser.add_argument("--execute", action="store_true", help="contact trackers/peers for missing metadata")
    parser.add_argument("--timeout", type=_positive, default=DEFAULT_TIMEOUT,
                        help="hard timeout per magnet in seconds (default: 180)")
    parser.add_argument("--max-descriptor-size", type=_positive_int,
                        default=DEFAULT_MAX_DESCRIPTOR_SIZE)
    parser.add_argument("--max-magnets", type=_positive_int, default=DEFAULT_MAX_MAGNETS)
    args = parser.parse_args(argv)
    try:
        manifest = fetch_magnets(
            args.magnets, args.output, aria2c=args.aria2c, timeout=args.timeout,
            max_descriptor_size=args.max_descriptor_size, max_magnets=args.max_magnets,
            execute=args.execute)
    except (MagnetInputError, OSError, ValueError) as exc:
        print(f"magnet descriptor fetch: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(manifest["summary"], ensure_ascii=False, sort_keys=True))
    return 1 if manifest["summary"]["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
