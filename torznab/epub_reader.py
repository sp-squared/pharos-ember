"""Read an EPUB on this node in the browser, with no app and no scripts.

An EPUB is a zip of XHTML pages. This module finds its reading order (the
OPF spine) and table of contents, and reads single files out of it. The HTTP
side (app.py) serves:

    GET /read/<path>.epub             the book's contents page
    GET /read/<path>.epub?ch=N        chapter N, inside the reader's frame
    GET /epub/<path>.epub/<member>    one file from inside the book

Files from inside a book are served with a sandboxing Content-Security-Policy
and no scripts, like any other page that came from a torrent.
"""
from __future__ import annotations

import os
import posixpath
import threading
import urllib.parse
import zipfile
from dataclasses import dataclass, field

from defusedxml import ElementTree

MAX_MEMBER_BYTES = 64 * 1024 * 1024    # one file inside a book; stops zip bombs
MAX_META_BYTES = 4 * 1024 * 1024       # container.xml, the OPF, the table of contents
MEMBER_TYPES = {
    ".xhtml": "application/xhtml+xml", ".xht": "application/xhtml+xml",
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff", ".woff2": "font/woff2",
    ".mp3": "audio/mpeg", ".mp4": "video/mp4", ".txt": "text/plain; charset=utf-8",
}


class EpubError(Exception):
    """The file isn't a readable EPUB."""


@dataclass
class Book:
    title: str = ""
    author: str = ""
    spine: list[str] = field(default_factory=list)            # zip member names, in reading order
    labels: dict[str, str] = field(default_factory=dict)      # member -> table-of-contents label

    def label(self, i: int) -> str:
        return self.labels.get(self.spine[i]) or f"Part {i + 1}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(el) -> str:
    return " ".join("".join(el.itertext()).split()) if el is not None else ""


def _read(zf: zipfile.ZipFile, name: str, limit: int) -> bytes:
    with zf.open(name) as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise EpubError(f"{name} is too large")
    return data


def _xml(zf: zipfile.ZipFile, name: str):
    try:
        return ElementTree.fromstring(_read(zf, name, MAX_META_BYTES))
    except KeyError:
        raise EpubError(f"{name} is missing") from None
    except EpubError:
        raise
    except Exception as exc:          # not well-formed, or entities refused by defusedxml
        raise EpubError(f"{name} can't be read: {exc}") from None


def join(base_dir: str, href: str, quoted: bool = True) -> str | None:
    """A zip member name for href (a link inside the book, %-encoded unless
    quoted is False), relative to base_dir; None if it leaves the book."""
    href = urllib.parse.urlsplit(href).path if quoted else href.split("#", 1)[0]
    if quoted:
        href = urllib.parse.unquote(href)
    if not href or href.startswith("/"):
        return None
    path = posixpath.normpath(posixpath.join(base_dir, href))
    if path.startswith("../") or path == ".." or path.startswith("/"):
        return None
    return path


def parse(path: str) -> Book:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise EpubError(f"not an EPUB: {exc}") from None
    with zf:
        container = _xml(zf, "META-INF/container.xml")
        opf_name = next((el.get("full-path") for el in container.iter()
                         if _local(el.tag) == "rootfile" and el.get("full-path")), None)
        if not opf_name:
            raise EpubError("no package file in META-INF/container.xml")
        opf = _xml(zf, opf_name)
        opf_dir = posixpath.dirname(opf_name)
        book = Book()
        manifest, toc_id, nav_href = {}, None, None
        for el in opf.iter():
            tag = _local(el.tag)
            if tag == "title" and not book.title:
                book.title = _text(el)
            elif tag == "creator" and not book.author:
                book.author = _text(el)
            elif tag == "item" and el.get("id") and el.get("href"):
                manifest[el.get("id")] = el.get("href")
                if "nav" in (el.get("properties") or "").split():
                    nav_href = el.get("href")
            elif tag == "spine":
                toc_id = el.get("toc")
        names = set(zf.namelist())
        for el in opf.iter():
            if _local(el.tag) == "itemref" and el.get("idref") in manifest:
                member = join(opf_dir, manifest[el.get("idref")])
                if member and member in names and member not in book.spine:
                    book.spine.append(member)
        if not book.spine:
            raise EpubError("the book has no pages in its reading order")
        # labels from the EPUB 2 NCX, then the EPUB 3 nav page (which wins)
        if toc_id in manifest:
            ncx_name = join(opf_dir, manifest[toc_id])
            if ncx_name in names:
                _ncx_labels(_xml(zf, ncx_name), posixpath.dirname(ncx_name), book.labels)
        if nav_href:
            nav_name = join(opf_dir, nav_href)
            if nav_name in names:
                try:
                    _nav_labels(_xml(zf, nav_name), posixpath.dirname(nav_name), book.labels)
                except EpubError:
                    pass                      # an HTML nav page that isn't XML: keep the NCX labels
    return book


def _ncx_labels(root, base: str, labels: dict) -> None:
    for point in root.iter():
        if _local(point.tag) != "navPoint":
            continue
        label = content = None
        for child in point:
            if _local(child.tag) == "navLabel":
                label = _text(child)
            elif _local(child.tag) == "content":
                content = child.get("src")
        member = join(base, content or "")
        if member and label:
            labels.setdefault(member, label)


def _nav_labels(root, base: str, labels: dict) -> None:
    for nav in root.iter():
        if _local(nav.tag) != "nav":
            continue
        kind = next((v for k, v in nav.attrib.items() if _local(k) == "type"), "")
        if "toc" not in kind.split():
            continue
        found = {}
        for a in nav.iter():
            if _local(a.tag) == "a" and a.get("href"):
                member = join(base, a.get("href"))
                if member and _text(a):
                    found.setdefault(member, _text(a))
        labels.update(found)
        return


def member(path: str, name: str) -> bytes:
    """One file from inside the book. KeyError if it isn't there."""
    try:
        with zipfile.ZipFile(path) as zf:
            return _read(zf, name, MAX_MEMBER_BYTES)
    except (zipfile.BadZipFile, OSError) as exc:
        raise EpubError(f"not an EPUB: {exc}") from None


def member_type(name: str) -> str:
    return MEMBER_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")


class Cache:
    """Parsed books by path, refreshed when the file changes."""

    def __init__(self, size: int = 32):
        self.size, self._lock, self._items = size, threading.Lock(), {}

    def get(self, path: str) -> Book:
        st = os.stat(path)
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._items.get(path)
            if hit and hit[0] == key:
                return hit[1]
        book = parse(path)
        with self._lock:
            if len(self._items) >= self.size:
                self._items.pop(next(iter(self._items)))
            self._items[path] = (key, book)
        return book
