"""Keeps a Kiwix library.xml listing every finished .zim file.

kiwix-serve runs with `--library --monitorLibrary library.xml`, so it picks
up new books (and drops removed ones) without a restart, and it never sees
half-downloaded files because qBittorrent keeps those in a separate folder.
"""
from __future__ import annotations

import logging
import os
import uuid
from xml.sax.saxutils import quoteattr

log = logging.getLogger("alexandria.kiwix")

ZIM_MAGIC = b"ZIM\x04"   # 72173914 little-endian

try:                       # optional: richer titles and languages in the reader
    import libzim
except ImportError:        # pragma: no cover
    libzim = None


def zim_uuid(path: str) -> str | None:
    with open(path, "rb") as fh:
        header = fh.read(24)
    if len(header) < 24 or header[:4] != ZIM_MAGIC:
        return None
    return str(uuid.UUID(bytes=header[8:24]))


def _metadata(path: str) -> dict:
    meta = {}
    if libzim is None:
        return meta
    try:
        archive = libzim.Archive(path)
        for key in ("Title", "Description", "Language", "Creator", "Publisher",
                    "Name", "Flavour", "Tags", "Date"):
            if key in archive.metadata_keys:
                meta[key] = archive.get_metadata(key).decode("utf-8", "replace")
        meta["articleCount"] = str(archive.article_count)
        meta["mediaCount"] = str(archive.media_count)
    except Exception as exc:          # a damaged file shouldn't stop the others
        log.warning("could not read metadata from %s: %s", path, exc)
    return meta


def find_zims(root: str) -> list[str]:
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.lower().endswith(".zim"):
                found.append(os.path.join(dirpath, name))
    return sorted(found)


def build_library_xml(zim_paths: list[str], library_dir: str) -> str:
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<library version="20110515">']
    for path in zim_paths:
        book_id = zim_uuid(path)
        if book_id is None:
            log.warning("skipping %s: not a ZIM file", path)
            continue
        meta = _metadata(path)
        attrs = {
            "id": book_id,
            "path": os.path.relpath(path, library_dir),
            "title": meta.get("Title") or os.path.splitext(os.path.basename(path))[0],
            "description": meta.get("Description", ""),
            "language": meta.get("Language", ""),
            "creator": meta.get("Creator", ""),
            "publisher": meta.get("Publisher", ""),
            "name": meta.get("Name", ""),
            "flavour": meta.get("Flavour", ""),
            "tags": meta.get("Tags", ""),
            "date": meta.get("Date", ""),
            "articleCount": meta.get("articleCount", ""),
            "mediaCount": meta.get("mediaCount", ""),
            "size": str(os.path.getsize(path) // 1024),
        }
        rendered = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items() if v)
        lines.append(f"  <book {rendered}/>")
    lines.append("</library>")
    return "\n".join(lines) + "\n"


def write_if_changed(library_file: str, content: str) -> bool:
    try:
        with open(library_file, encoding="utf-8") as fh:
            if fh.read() == content:
                return False
    except FileNotFoundError:
        pass
    tmp = library_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp, library_file)   # atomic, so kiwix-serve never reads half a file
    return True


def refresh(library_file: str, zim_root: str) -> int:
    """Rewrite library_file from the ZIMs under zim_root. Returns the book count."""
    os.makedirs(os.path.dirname(library_file) or ".", exist_ok=True)
    zims = find_zims(zim_root)
    changed = write_if_changed(library_file, build_library_xml(zims, os.path.dirname(library_file)))
    if changed:
        log.info("kiwix library updated: %d book(s)", len(zims))
    return len(zims)
