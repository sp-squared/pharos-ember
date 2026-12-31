"""Turns the lines of feeds.txt into torrent candidates.

Each non-comment line is one source. Put `keep ` in front of a line to pin
everything it yields: pinned torrents are always added first and never pruned.

    https://example.org/file.torrent       a single .torrent file
    magnet:?xt=urn:btih:...                a magnet link
    https://example.org/feed.xml           an RSS, Atom or OPDS feed (e.g. the
                                           Kiwix catalog); its .zim and .zim.meta4
                                           links are turned into the .zim.torrent
                                           next to them on download.kiwix.org
    https://example.org/list.txt           a plain list of .torrent/magnet links
    ia:<identifier>                        one Internet Archive item's torrent
    ia-search:<advancedsearch query>       Internet Archive items matching a query

Collections: a `collection NAME SIZE` line starts a collection, and every
source line after it belongs to it, up to the next `collection` line. SIZE is
a share of MAX_STORAGE_GB (`60%`) or a fixed size (`200GB`, `1.5TB`). The
allocator adds nothing more from a collection once its torrents take up that
much, so one huge source can't fill the quota and starve the small ones.
Lines above the first `collection` line belong to none and are limited only
by MAX_STORAGE_GB.

    collection wikimedia 60%
    https://library.kiwix.org/catalog/v2/entries?lang=eng&count=50
    collection books 40%
    ia-search:collection:gutenberg AND mediatype:texts
"""
from __future__ import annotations

import base64
import logging
import re
import urllib.parse
from dataclasses import dataclass

import requests
from defusedxml import ElementTree

log = logging.getLogger("alexandria.sources")

IA_TORRENT = "https://archive.org/download/{id}/{id}_archive.torrent"
IA_SEARCH = "https://archive.org/advancedsearch.php"


@dataclass(frozen=True)
class Candidate:
    url: str          # http(s) URL of a .torrent file, or a magnet link
    keep: bool = False
    source: str = ""  # the feeds.txt line it came from (for logs)


@dataclass(frozen=True)
class Collection:
    name: str
    size: str               # as written: "60%" or "200GB"
    percent: float | None   # share of MAX_STORAGE_GB, or
    fixed: int | None       # bytes

    def budget(self, max_storage: int) -> int:
        if self.percent is not None:
            return int(max_storage * self.percent / 100)
        return self.fixed or 0


@dataclass(frozen=True)
class FeedLine:
    line: str                       # as written in feeds.txt, `keep ` included
    collection: str | None = None


_COLLECTION = re.compile(r"^collection\s+(\S+)(?:\s+(.*))?$", re.IGNORECASE)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*(%|gb|tb)$", re.IGNORECASE)
_BAD = object()                     # lines under a header that couldn't be read


def parse_collection(text: str) -> Collection:
    """`collection NAME SIZE` -> Collection; ValueError says what is wrong."""
    m = _COLLECTION.match(text.strip())
    if not m:
        raise ValueError("expected: collection NAME SIZE")
    name, size = m.group(1), (m.group(2) or "").strip()
    if not _NAME.match(name):
        raise ValueError(f"collection name {name!r}: use letters, digits, - _ or . (up to 40)")
    sm = _SIZE.match(size)
    if not sm:
        raise ValueError(f"collection {name}: size {size or '(none)'!r} should look like 60% or 200GB")
    n, unit = float(sm.group(1)), sm.group(2).lower()
    if unit == "%":
        if not 0 < n <= 100:
            raise ValueError(f"collection {name}: {size} is not between 0 and 100%")
        return Collection(name, size, n, None)
    if n <= 0:
        raise ValueError(f"collection {name}: {size} must be more than 0")
    return Collection(name, size, None, int(n * 1024 ** (3 if unit == "gb" else 4)))


def read_feeds(path: str) -> tuple[list[FeedLine], dict[str, Collection]]:
    """The source lines of feeds.txt, each with its collection, and the
    collections by name. Lines under a `collection` line that can't be read
    are left out (with a warning), so a typo never lifts a size limit."""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = [ln.strip() for ln in fh]
    except FileNotFoundError:
        log.warning("feeds file %s not found; nothing to add", path)
        return [], {}
    out: list[FeedLine] = []
    collections: dict[str, Collection] = {}
    current = None
    skipped = 0
    for n, ln in enumerate(raw, 1):
        if not ln or ln.startswith("#"):
            continue
        if _COLLECTION.match(ln):
            try:
                coll = parse_collection(ln)
            except ValueError as exc:
                log.warning("feeds.txt line %d: %s; the sources under it are skipped until it is fixed",
                            n, exc)
                current = _BAD
                continue
            key = coll.name.lower()
            if key in collections and collections[key].size != coll.size:
                log.warning("feeds.txt line %d: collection %s is listed again with %s; keeping %s",
                            n, coll.name, coll.size, collections[key].size)
            collections.setdefault(key, coll)
            current = collections[key].name
            continue
        if current is _BAD:
            skipped += 1
            continue
        out.append(FeedLine(ln, current))
    if skipped:
        log.warning("feeds.txt: %d source line(s) skipped under a collection line that can't be read",
                    skipped)
    return out, {c.name: c for c in collections.values()}


def read_feed_lines(path: str) -> list[str]:
    """Just the source lines of feeds.txt (collection lines left out)."""
    return [f.line for f in read_feeds(path)[0]]


def source_key(line: str) -> str:
    """The text a candidate's `source` holds for a feeds.txt line: the line
    without its `keep ` prefix."""
    return line[5:].strip() if line.lower().startswith("keep ") else line


def expand(line: str, session: requests.Session, ia_rows: int = 50,
           timeout: float = 30) -> list[Candidate]:
    keep = False
    if line.lower().startswith("keep "):
        keep, line = True, line[5:].strip()

    def cands(urls):
        seen, out = set(), []
        for u in urls:
            if u not in seen:
                seen.add(u)
                out.append(Candidate(u, keep, line))
        return out

    if line.startswith("magnet:"):
        return cands([line])
    if line.startswith("ia:"):
        return cands([IA_TORRENT.format(id=line[3:].strip())])
    if line.startswith("ia-search:"):
        params = {"q": line[len("ia-search:"):].strip(), "fl[]": "identifier",
                  "rows": ia_rows, "output": "json", "sort[]": "addeddate desc"}
        docs = session.get(IA_SEARCH, params=params, timeout=timeout).json()["response"]["docs"]
        return cands([IA_TORRENT.format(id=d["identifier"]) for d in docs])
    if not line.startswith(("http://", "https://")):
        log.warning("skipping unrecognised feed line: %s", line)
        return []
    if urllib.parse.urlsplit(line).path.endswith(".torrent"):
        return cands([line])

    resp = session.get(line, timeout=timeout)
    resp.raise_for_status()
    body = resp.content
    if body[:1] == b"d":                       # the URL served a .torrent itself
        return cands([line])
    if body.lstrip()[:1] == b"<":
        return cands(_links_from_xml(body, base=line))
    links = [_wanted(urllib.parse.urljoin(line, ln.strip()))
             for ln in body.decode("utf-8", "replace").splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    return cands(u for u in links if u)


def _wanted(url: str) -> str | None:
    """Return a torrent/magnet URL for a link, or None if it isn't one."""
    if url.startswith("magnet:"):
        return url
    path = urllib.parse.urlsplit(url).path
    if path.endswith(".torrent"):
        return url
    if path.endswith(".zim.meta4"):            # Kiwix publishes .torrent beside .meta4
        return url[: url.rindex(".meta4")] + ".torrent"
    if path.endswith(".zim") and _kiwix_download(url):
        # the Kiwix catalog now links the .zim itself (since late 2026); its
        # .torrent sits beside it on download.kiwix.org
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit(("https", "download.kiwix.org", parts.path + ".torrent", "", ""))
    return None


def _kiwix_download(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == "download.kiwix.org" or host.endswith(".download.kiwix.org")


def _links_from_xml(body: bytes, base: str) -> list[str]:
    root = ElementTree.fromstring(body)
    found = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        candidates = []
        if tag in ("link", "enclosure"):
            candidates += [el.get("href"), el.get("url")]
            if tag == "link" and el.text:
                candidates.append(el.text.strip())
        for raw in candidates:
            if raw:
                url = _wanted(urllib.parse.urljoin(base, raw))
                if url:
                    found.append(url)
    return found


def parse_magnet(uri: str) -> tuple[str | None, list[str], str]:
    """(hex infohash or None, trackers, display name) from a magnet link."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(uri).query)
    infohash = None
    for xt in q.get("xt", []):
        if xt.lower().startswith("urn:btih:"):
            h = xt[9:]
            if len(h) == 40:
                infohash = h.lower()
            elif len(h) == 32:
                infohash = base64.b32decode(h.upper()).hex()
    return infohash, q.get("tr", []), (q.get("dn") or [""])[0]
