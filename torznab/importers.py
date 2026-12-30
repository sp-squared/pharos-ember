"""Importers that turn open-collection metadata into catalog items.

Each line of sources.txt is `<type> <argument>`:

    gutenberg <url of pg_catalog.csv>      Project Gutenberg's book catalog
    kiwix <url>                            Kiwix OPDS catalog or library XML
    ia <advancedsearch query>              Internet Archive items (each has a torrent)
    at-collection <url of collection .xml> an Academic Torrents collection you checked
    torrent <url or magnet> | title | kind | licence | size
                                           one hand-picked torrent (size like
                                           "12 GB" is needed for a magnet link)

Only list collections that are public domain or openly licensed.
"""
from __future__ import annotations

import csv
import io
import logging
import re
import urllib.parse
from typing import Iterator

import requests
from defusedxml import ElementTree

from catalog import Item
from torrents import torrent_facts

log = logging.getLogger("torznab.importers")

USER_AGENT = "NewAlexandria-Torznab/0.1 (self-hosted open-collection index)"
TIMEOUT = 60


def session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def read_sources(path: str) -> list[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh]
    except FileNotFoundError:
        log.warning("sources file %s not found", path)
        return []
    return [ln for ln in lines if ln and not ln.startswith("#")]


def items_for_line(line: str, s: requests.Session, settings: dict) -> Iterator[Item]:
    kind, _, arg = line.partition(" ")
    arg = arg.strip()
    if kind == "gutenberg":
        return gutenberg_csv(arg, s, line)
    if kind == "kiwix":
        return kiwix(arg, s, line)
    if kind == "ia":
        return internet_archive(arg, s, line, settings.get("ia_max_items", 10000))
    if kind == "at-collection":
        return academic_torrents_collection(arg, s, line, settings.get("at_fetch_torrents", 200))
    if kind == "torrent":
        return manual_torrent(arg, s, line)
    raise ValueError(f"unknown source type {kind!r}")


# ------------------------------------------------------------------ helpers
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(el, name: str) -> str:
    for c in el:
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def _clean(text: str, limit: int = 600) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _with_params(url: str, **params) -> str:
    parts = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    q.update({k: str(v) for k, v in params.items()})
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def _get(s: requests.Session, url: str, **kw) -> requests.Response:
    r = s.get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


# ------------------------------------------------------------------ Gutenberg
_DATES = re.compile(r"^(\d|\?|-|BCE|CE|active|fl\.)", re.I)
GUTENBERG_LICENSE = "Public domain in the USA; Project Gutenberg License"


def pg_author(raw: str) -> str:
    """'Doyle, Arthur Conan, 1859-1930' -> 'Arthur Conan Doyle'."""
    names = []
    for person in (raw or "").split(";"):
        person = re.sub(r"\[[^\]]*\]", "", person).strip()
        if not person:
            continue
        parts = [p.strip() for p in person.split(",") if p.strip()]
        parts = [p for p in parts if not _DATES.match(p)]
        if len(parts) >= 2:
            name = f"{parts[1]} {parts[0]}"
        elif parts:
            name = parts[0]
        else:
            continue
        names.append(name)
        if len(names) == 2:
            break
    return " & ".join(names)


def gutenberg_rows(text: str, source: str) -> Iterator[Item]:
    for row in csv.DictReader(io.StringIO(text)):
        num = (row.get("Text#") or "").strip()
        if not num.isdigit() or (row.get("Type") or "").strip() != "Text":
            continue
        title = " ".join((row.get("Title") or "").split())
        if not title:
            continue
        subjects = (row.get("Subjects") or "").replace(";", ",")
        yield Item(
            id=f"gutenberg:{num}", source=source, title=title,
            author=pg_author(row.get("Authors", "")),
            description=_clean(f"{subjects}. {row.get('Bookshelves', '')}", 400),
            language=(row.get("Language") or "").replace(" ", ""),
            pub_date=(row.get("Issued") or "").strip(),
            info_url=f"https://www.gutenberg.org/ebooks/{num}",
            license=GUTENBERG_LICENSE, categories=[7020],
        )


def gutenberg_csv(url: str, s: requests.Session, source: str) -> Iterator[Item]:
    resp = _get(s, url)
    resp.encoding = "utf-8"
    return gutenberg_rows(resp.text, source)


# ------------------------------------------------------------------ Kiwix
def _zim_torrent(meta4_or_zim: str) -> str:
    if meta4_or_zim.endswith(".meta4"):
        return meta4_or_zim[:-len(".meta4")] + ".torrent"
    if meta4_or_zim.endswith(".zim"):
        return meta4_or_zim + ".torrent"
    return ""


def _zim_base(url: str) -> str:
    name = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    for ext in (".meta4", ".torrent", ".zim"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def _kiwix_item(source, uuid, title, summary, lang, date, url, size, author="") -> Item | None:
    torrent = _zim_torrent(url)
    if not torrent:
        return None
    base = _zim_base(url)
    return Item(
        id=f"kiwix:{uuid or base}", source=source,
        title=f"{title} - {base}" if base else title,
        author=author, description=_clean(summary), language=lang,
        size=size, pub_date=date, torrent_url=torrent,
        info_url=url[: -len(".meta4")] if url.endswith(".meta4") else url,
        license="See the ZIM's own licence (Kiwix)", categories=[100010],
    )


def kiwix_library_xml(body: bytes, source: str) -> Iterator[Item]:
    root = ElementTree.fromstring(body)
    for book in root.iter():
        if _local(book.tag) != "book" or not book.get("url"):
            continue
        size_kb = book.get("size") or "0"
        item = _kiwix_item(source, book.get("id", ""), book.get("title", ""),
                           book.get("description", ""), book.get("language", ""),
                           book.get("date", ""), book.get("url"),
                           int(size_kb) * 1024 if size_kb.isdigit() else 0,
                           book.get("creator", ""))
        if item:
            yield item


def kiwix_opds_page(body: bytes, source: str) -> tuple[list[Item], int]:
    """Items on one OPDS page, and the feed's totalResults (-1 if absent)."""
    root = ElementTree.fromstring(body)
    total = -1
    items = []
    for el in root:
        name = _local(el.tag)
        if name == "totalResults" and (el.text or "").strip().isdigit():
            total = int(el.text.strip())
        if name != "entry":
            continue
        href, length = "", 0
        for link in el:
            if _local(link.tag) == "link" and (link.get("type") == "application/x-zim"
                                               or "acquisition" in (link.get("rel") or "")):
                href = link.get("href", "")
                length = int(link.get("length") or 0) if (link.get("length") or "").isdigit() else 0
                break
        if not href:
            continue
        uid = _child_text(el, "id").removeprefix("urn:uuid:")
        author = ""
        for c in el:
            if _local(c.tag) == "author":
                author = _child_text(c, "name")
        date = _child_text(el, "issued") or _child_text(el, "updated")
        item = _kiwix_item(source, uid, _child_text(el, "title"), _child_text(el, "summary"),
                           _child_text(el, "language"), date[:10], href, length, author)
        if item:
            items.append(item)
    return items, total


def kiwix(url: str, s: requests.Session, source: str, page_size: int = 500) -> Iterator[Item]:
    body = _get(s, url).content
    root_name = _local(ElementTree.fromstring(body).tag)
    if root_name == "library":
        yield from kiwix_library_xml(body, source)
        return
    # OPDS feed: page through it with start/count
    start = 0
    while True:
        page_url = _with_params(url, start=start, count=page_size)
        items, total = kiwix_opds_page(_get(s, page_url).content, source)
        yield from items
        start += len(items)
        if not items or (total >= 0 and start >= total):
            break


# ------------------------------------------------------------------ Internet Archive
IA_SEARCH = "https://archive.org/advancedsearch.php"
IA_TORRENT = "https://archive.org/download/{id}/{id}_archive.torrent"
IA_FIELDS = ["identifier", "title", "creator", "date", "publicdate", "mediatype",
             "item_size", "language", "description", "collection", "licenseurl"]


def _first(v):
    if isinstance(v, list):
        return v[0] if v else ""
    return v or ""


def ia_categories(doc: dict) -> list[int]:
    mt = _first(doc.get("mediatype"))
    coll = doc.get("collection") or []
    coll = coll if isinstance(coll, list) else [coll]
    if mt == "texts":
        cat = 7020
    elif mt in ("audio", "etree"):
        cat = 3030 if "librivoxaudio" in coll else 3000
    elif mt == "movies":
        cat = 2000
    elif mt == "software":
        cat = 4000
    else:
        cat = 8000
    return [cat, 100020]


def ia_item(doc: dict, source: str) -> Item | None:
    ident = _first(doc.get("identifier"))
    if not ident:
        return None
    title = " ".join(str(_first(doc.get("title")) or ident).split())
    creator = doc.get("creator") or ""
    creator = " & ".join(creator[:2]) if isinstance(creator, list) else str(creator)
    lang = doc.get("language") or ""
    lang = ",".join(lang) if isinstance(lang, list) else str(lang)
    size = doc.get("item_size") or 0
    return Item(
        id=f"ia:{ident}", source=source, title=title, author=creator,
        description=_clean(str(_first(doc.get("description")))), language=lang,
        size=int(size) if str(size).isdigit() else 0,
        pub_date=str(_first(doc.get("publicdate")) or _first(doc.get("date")))[:19],
        torrent_url=IA_TORRENT.format(id=urllib.parse.quote(ident)),
        info_url=f"https://archive.org/details/{urllib.parse.quote(ident)}",
        license=str(_first(doc.get("licenseurl"))) or "See the item page",
        categories=ia_categories(doc),
    )


def internet_archive(query: str, s: requests.Session, source: str,
                     max_items: int = 10000, rows: int = 500) -> Iterator[Item]:
    page, got = 1, 0
    while got < max_items:
        params = [("q", query), ("rows", rows), ("page", page), ("output", "json"),
                  ("sort[]", "publicdate desc")] + [("fl[]", f) for f in IA_FIELDS]
        docs = _get(s, IA_SEARCH, params=params).json()["response"]["docs"]
        if not docs:
            break
        for doc in docs:
            item = ia_item(doc, source)
            if item:
                got += 1
                yield item
        page += 1


# ------------------------------------------------------------------ Academic Torrents
_HASH = re.compile(r"\b([0-9a-fA-F]{40})\b")
_AT_KIND = re.compile(r"\s*\((Dataset|Paper|Course)\)\s*$")


def at_categories(kind: str) -> list[int]:
    return {"Paper": [7020], "Course": [8000]}.get(kind, [8000, 100030])


def academic_torrents_rss(body: bytes, source: str) -> list[Item]:
    root = ElementTree.fromstring(body)
    out = []
    for el in root.iter():
        if _local(el.tag) != "item":
            continue
        link = _child_text(el, "link")
        m = _HASH.search(link)
        if not m:
            continue
        title = _child_text(el, "title")
        kind_m = _AT_KIND.search(title)
        kind = kind_m.group(1) if kind_m else "Dataset"
        title = _AT_KIND.sub("", title)
        h = m.group(1).lower()
        out.append(Item(
            id=f"at:{h}", source=source, title=title,
            description=_clean(_child_text(el, "description")),
            torrent_url=link, infohash=h,
            info_url=f"https://academictorrents.com/details/{h}",
            license="See the item page (Academic Torrents)",
            categories=at_categories(kind),
        ))
    return out


def _fill_from_torrent(item: Item, s: requests.Session) -> None:
    try:
        h, _name, size = torrent_facts(_get(s, item.torrent_url).content)
        item.infohash, item.size = h, size
    except Exception as exc:  # a missing size is fine; keep the item
        log.info("could not read %s: %s", item.torrent_url, exc)


def academic_torrents_collection(url: str, s: requests.Session, source: str,
                                 fetch_torrents: int = 200) -> Iterator[Item]:
    items = academic_torrents_rss(_get(s, url).content, source)
    for n, item in enumerate(items):
        if n < fetch_torrents:
            _fill_from_torrent(item, s)   # sizes aren't in the feed
        yield item


# ------------------------------------------------------------------ hand-picked torrents
KIND_CATS = {"book": [7020], "ebook": [7020], "audiobook": [3030], "audio": [3000],
             "movie": [2000], "video": [2000], "software": [4000],
             "dataset": [8000, 100030], "zim": [100010], "other": [8000]}


_UNITS = {"b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12,
          "kib": 2**10, "mib": 2**20, "gib": 2**30, "tib": 2**40}


def parse_size(text: str) -> int:
    m = re.fullmatch(r"\s*([\d.]+)\s*([a-zA-Z]*)\s*", text or "")
    if not m:
        return 0
    return int(float(m.group(1)) * _UNITS.get(m.group(2).lower() or "b", 0))


def manual_torrent(arg: str, s: requests.Session, source: str) -> Iterator[Item]:
    fields = [f.strip() for f in arg.split("|")] + [""] * 5
    link, title, kind, licence, size = fields[:5]
    item = Item(id="", source=source, title=title or link, license=licence,
                size=parse_size(size), categories=KIND_CATS.get((kind or "other").lower(), [8000]))
    if link.startswith("magnet:"):
        from urllib.parse import parse_qs, urlsplit
        q = parse_qs(urlsplit(link).query)
        for xt in q.get("xt", []):
            if xt.lower().startswith("urn:btih:") and len(xt) == 49:
                item.infohash = xt[9:].lower()
        if not item.infohash:
            raise ValueError(f"magnet without a hex info-hash: {link[:60]}")
        if not item.size:
            raise ValueError("a magnet line needs its size as the fifth field, e.g. | 12 GB")
        item.magnet = link
    else:
        item.torrent_url = link
        _fill_from_torrent(item, s)
        m = _HASH.search(link)
        if not item.infohash and m:
            item.infohash = m.group(1).lower()
    item.id = f"torrent:{item.infohash or link}"
    if "academictorrents.com" in link and item.infohash:
        item.info_url = f"https://academictorrents.com/details/{item.infohash}"
    yield item
