"""Full-text search inside the Kiwix books (.zim) on this node.

The search page asks the Kiwix reader (kiwix-serve, on the Compose network
at KIWIX_INTERNAL_URL) for articles that match, so one search covers the
books' titles on this node, the catalog and the text inside every ZIM.
Results link straight to the article in the reader.

kiwix-serve only searches several ZIMs at once when they share a language,
so each book is searched on its own (books.id), a few at a time, within a
short deadline; a slow or broken book never holds up the page.

    GET {reader}/catalog/v2/entries?count=-1              the books it serves
    GET {reader}/search?pattern=..&books.id=..&format=xml one book's results
"""
from __future__ import annotations

import logging
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, wait

import requests
from defusedxml import ElementTree

log = logging.getLogger("torznab.kiwix")

UUID = re.compile(r"^[0-9a-fA-F-]{32,36}$")
CONTENT_PATH = re.compile(r"^/content/[^?#\s]+$")


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(el, name: str):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _text(el) -> str:
    return " ".join("".join(el.itertext()).split()) if el is not None else ""


def parse_catalog(data: bytes) -> list[dict]:
    """The books in kiwix-serve's OPDS catalog: id, name, title, language
    and the reader path of each (/content/<name>)."""
    root = ElementTree.fromstring(data)
    books = []
    for entry in root:
        if _local(entry.tag) != "entry":
            continue
        book_id = _text(_child(entry, "id")).removeprefix("urn:uuid:")
        if not UUID.match(book_id):
            continue
        path = ""
        for c in entry:
            href = c.get("href", "") if _local(c.tag) == "link" else ""
            if c.get("type") == "text/html" and CONTENT_PATH.match(href):
                path = href
        books.append({"id": book_id, "name": _text(_child(entry, "name")),
                      "title": _text(_child(entry, "title")),
                      "lang": _text(_child(entry, "language")), "path": path})
    return books


def parse_results(data: bytes) -> tuple[list[dict], int]:
    """(items, total) from kiwix-serve's search results in XML. Each item's
    path is the reader path of the article; anything else is dropped."""
    root = ElementTree.fromstring(data)
    channel = _child(root, "channel")
    if channel is None:
        return [], 0
    total = 0
    items = []
    for el in channel:
        tag = _local(el.tag)
        if tag == "totalResults":
            try:
                total = int(_text(el))
            except ValueError:
                pass
        elif tag == "item":
            path = _text(_child(el, "link"))
            if not CONTENT_PATH.match(path):
                continue
            items.append({"title": _text(_child(el, "title")) or path.rsplit("/", 1)[-1],
                          "path": path,
                          "snippet": _text(_child(el, "description")).rstrip(".").strip()[:300],
                          "book_title": _text(_child(_child(el, "book"), "title"))
                          if _child(el, "book") is not None else ""})
    return items, max(total, len(items))


class KiwixSearch:
    def __init__(self, base: str, http: requests.Session | None = None, timeout: float = 4.0,
                 max_books: int = 8, per_book: int = 3, catalog_ttl: float = 300):
        self.base = (base or "").rstrip("/")
        if http is None:
            http = requests.Session()
            http.trust_env = False           # a Compose-network call: never through a proxy
        self.http = http
        self.timeout, self.max_books, self.per_book = timeout, max_books, per_book
        self.catalog_ttl = catalog_ttl
        self._books: list[dict] = []
        self._books_at = 0.0
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kiwix")

    @property
    def enabled(self) -> bool:
        return bool(self.base)

    def books(self) -> list[dict]:
        with self._lock:
            if self._books_at and time.time() - self._books_at < self.catalog_ttl:
                return self._books
        resp = self.http.get(f"{self.base}/catalog/v2/entries", params={"count": "-1"},
                             timeout=self.timeout)
        resp.raise_for_status()
        books = parse_catalog(resp.content)
        with self._lock:
            self._books, self._books_at = books, time.time()
        return books

    def _one(self, book: dict, q: str) -> dict:
        resp = self.http.get(f"{self.base}/search", timeout=self.timeout, params={
            "pattern": q, "books.id": book["id"], "format": "xml",
            "pageLength": str(self.per_book)})
        if resp.status_code != 200:            # e.g. a ZIM with no full-text index
            return {"book": book, "items": [], "total": 0}
        items, total = parse_results(resp.content)
        return {"book": book, "items": items, "total": total}

    def search(self, q: str) -> dict:
        """{"groups": [{book, items, total}], "books": n searched, "of": n in
        the reader, "error": why nothing could be searched, or ""}."""
        q = (q or "").strip()
        out = {"groups": [], "books": 0, "of": 0, "error": ""}
        if not self.enabled or not q:
            return out
        try:
            books = self.books()
        except (requests.RequestException, ElementTree.ParseError, ValueError) as exc:
            log.info("Kiwix reader not reachable for search: %s", exc)
            out["error"] = "The Kiwix reader isn't answering, so the text inside its books wasn't searched."
            return out
        out["of"] = len(books)
        chosen = books[: self.max_books]
        out["books"] = len(chosen)
        futures = [self._pool.submit(self._one, b, q) for b in chosen]
        done, _ = wait(futures, timeout=self.timeout + 1)
        for f in futures:                       # catalog order, so the page stays steady
            if f not in done:
                continue
            try:
                group = f.result()
            except Exception as exc:            # a broken book shouldn't hide the others
                log.debug("Kiwix search failed: %s", exc)
                continue
            if group["items"]:
                out["groups"].append(group)
        return out


def reader_link(reader_base: str, path: str) -> str:
    """The article in the reader, as the browser sees it."""
    if not CONTENT_PATH.match(path or ""):
        return ""
    return reader_base.rstrip("/") + urllib.parse.quote(path, safe="/%:@!$&'()*+,;=-._~")
