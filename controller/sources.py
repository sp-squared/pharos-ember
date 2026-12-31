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
"""
from __future__ import annotations

import base64
import logging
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


def read_feed_lines(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh]
    except FileNotFoundError:
        log.warning("feeds file %s not found; nothing to add", path)
        return []
    return [ln for ln in lines if ln and not ln.startswith("#")]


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
