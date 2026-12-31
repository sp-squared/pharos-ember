"""New Alexandria Torznab indexer.

Serves the node's open-collection catalog over the Torznab API, so Prowlarr
can add it as a generic Torznab indexer and *arr apps can search it.

    GET /api?t=caps
    GET /api?t=search&q=...                  (empty q = newest items)
    GET /api?t=book&author=...&title=...     (Readarr)
    GET /api?t=movie&q=...  /api?t=music&q=...
    GET /dl/<item id>                        the .torrent (or a redirect to it)
    GET /health

and a search page for people, over the catalog and the books already on
this node (library.py, search_page.py):

    GET /                                    search page
    GET /search?q=...&where=all|node|catalog&cat=books|audiobooks|...&page=N
    GET /books/<path>                        a finished file (read-only), or a folder listing
    GET /read/<path>.epub[?ch=N]             an EPUB on this node, read in the browser
    GET /epub/<path>.epub/<member>           one file from inside that EPUB (epub_reader.py)

It refuses to start with an empty or placeholder API_KEY (api_key_problems).

The search also looks inside the Kiwix books (.zim) through the reader
(kiwix_search.py). And the node's control panel (node_status.py,
status_page.py, alerts.py):

    GET /status                              VPN, storage, rarest rescued torrents, peers, alerts
    GET /status.json                         the same, as JSON
    GET /alerts.rss                          the alerts, as an RSS feed
"""
from __future__ import annotations

import email.utils
import hmac
import logging
import os
import re
import mimetypes
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree as ET

import requests

import alerts
import epub_reader
import importers
import kiwix_search
import node_status
import search_page
import status_page
from catalog import CATEGORIES, SUBCATS, Catalog
from library import Library
from torrents import magnet_link, webseed_torrent

log = logging.getLogger("torznab")

TORZNAB_NS = "http://torznab.com/schemas/2015/feed"
ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("torznab", TORZNAB_NS)
ET.register_namespace("atom", ATOM_NS)


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class Settings:
    def __init__(self):
        self.data_dir = os.environ.get("DATA_DIR", "/data")
        self.sources_file = os.environ.get("SOURCES_FILE", "/config/sources.txt")
        self.api_key = os.environ.get("API_KEY", "")
        self.port = env_int("PORT", 9090)
        self.public_url = os.environ.get("PUBLIC_URL", "").rstrip("/")
        self.refresh_hours = env_int("REFRESH_HOURS", 168)
        self.ia_max_items = env_int("IA_MAX_ITEMS", 10000)
        self.at_fetch_torrents = env_int("AT_FETCH_TORRENTS", 200)
        self.gutenberg_epub_url = os.environ.get(
            "GUTENBERG_EPUB_URL", "https://www.gutenberg.org/cache/epub/{id}/pg{id}-images-3.epub")
        self.gutenberg_max_bytes = env_int("GUTENBERG_MAX_MB", 100) * 1024 * 1024
        self.estimated_book_bytes = env_int("ESTIMATED_BOOK_KB", 1024) * 1024
        self.trackers = [t.strip() for t in os.environ.get("TRACKERS", "").split(",") if t.strip()]
        # search page: finished books (read-only), and where the browser finds
        # the Kiwix reader and the IPFS gateway (blank = this host, ports 8081/8082)
        self.library_dir = os.environ.get("LIBRARY_DIR", "/library/complete")
        self.library_scan_seconds = env_int("LIBRARY_SCAN_SECONDS", 300)
        self.reader_url = os.environ.get("READER_URL", "").rstrip("/")
        self.ipfs_gateway_url = os.environ.get("IPFS_GATEWAY_URL", "").rstrip("/")
        # control panel: the controller's status file (its volume, read-only),
        # Gluetun's control server and the Kiwix reader, all on the Compose
        # network; empty turns that part off
        self.status_file = os.environ.get("STATUS_FILE", "/controller/node-status.json")
        self.vpn_status_url = os.environ.get("VPN_STATUS_URL", "http://gluetun:8000").strip()
        self.kiwix_internal_url = os.environ.get("KIWIX_INTERNAL_URL", "http://kiwix-reader:8080").strip()
        self.alerts = alerts.AlertSettings.from_env()
        # or just other ports on this host (the homelab templates publish them elsewhere)
        self.reader_port = env_int("READER_PORT", 8081)
        self.ipfs_gateway_port = env_int("IPFS_GATEWAY_PORT", 8082)


# ------------------------------------------------------------------ API key
PLACEHOLDER_KEYS = {
    "apikey", "changeme", "changethis", "default", "example", "key", "password",
    "placeholder", "secret", "test", "torznab", "yourapikey", "yourkey",
    "123456", "12345678", "1234567890",
}
PLACEHOLDER_HINTS = ("changeme", "placeholder", "yourkey", "yourapikey", "replaceme", "example", "xxxx")
MIN_API_KEY = 8          # shorter is refused
GOOD_API_KEY = 20        # shorter still starts, with a warning


def api_key_problems(key: str) -> tuple[list[str], list[str]]:
    """(errors, warnings) for API_KEY (TORZNAB_API_KEY in .env). An error
    stops the indexer at start; the key itself is never logged."""
    errors, warnings = [], []
    k = (key or "").strip()
    n = "".join(ch for ch in k.lower() if ch not in " -_.")
    if not k:
        errors.append("TORZNAB_API_KEY is empty: without it anyone who reaches port 9090 can use "
                      "the API. Set a long random string in .env.")
    elif (n in PLACEHOLDER_KEYS or any(h in n for h in PLACEHOLDER_HINTS)
          or (k.startswith("<") and k.endswith(">")) or len(set(n)) <= 1):
        errors.append("TORZNAB_API_KEY is a placeholder. Set a long random string in .env, "
                      "and the same one in Prowlarr.")
    elif len(k) < MIN_API_KEY:
        errors.append(f"TORZNAB_API_KEY is shorter than {MIN_API_KEY} characters. "
                      "Set a long random string in .env.")
    elif len(k) < GOOD_API_KEY:
        warnings.append(f"TORZNAB_API_KEY has fewer than {GOOD_API_KEY} characters; "
                        "a longer random one is safer.")
    return errors, warnings


# ------------------------------------------------------------------ dates
def rfc822(value: str) -> str:
    value = (value or "").strip()
    dt = None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            dt = datetime.strptime(value[:len(datetime(2000, 1, 1).strftime(fmt))], fmt)
            break
        except ValueError:
            continue
    if dt is None:
        dt = datetime(2000, 1, 1)
    return email.utils.format_datetime(dt.replace(tzinfo=timezone.utc))


# ------------------------------------------------------------------ XML
def xml_bytes(root: ET.Element) -> bytes:
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def error_xml(code: int, description: str) -> bytes:
    return xml_bytes(ET.Element("error", code=str(code), description=description))


def caps_xml(base: str) -> bytes:
    caps = ET.Element("caps")
    ET.SubElement(caps, "server", version="1.0", title="New Alexandria",
                  strapline="Open-licence and public-domain collections", url=base + "/")
    ET.SubElement(caps, "limits", max="100", default="50")
    ET.SubElement(caps, "registration", available="no", open="no")
    searching = ET.SubElement(caps, "searching")
    ET.SubElement(searching, "search", available="yes", supportedParams="q")
    ET.SubElement(searching, "tv-search", available="no", supportedParams="q")
    ET.SubElement(searching, "movie-search", available="yes", supportedParams="q")
    ET.SubElement(searching, "music-search", available="yes", supportedParams="q")
    ET.SubElement(searching, "audio-search", available="yes", supportedParams="q")
    ET.SubElement(searching, "book-search", available="yes", supportedParams="q,author,title")
    cats = ET.SubElement(caps, "categories")
    subs = {s for v in SUBCATS.values() for s in v}
    for cid, name in CATEGORIES.items():
        if cid in subs:
            continue
        cat = ET.SubElement(cats, "category", id=str(cid), name=name)
        for sid in SUBCATS.get(cid, []):
            ET.SubElement(cat, "subcat", id=str(sid), name=CATEGORIES[sid])
    return xml_bytes(caps)


def item_title(row) -> str:
    """Readarr parses 'Author - Title' best, so books get that shape."""
    cats = row["categories"].split()
    title = row["title"]
    if row["author"] and ("7020" in cats or "3030" in cats):
        title = f"{row['author']} - {title}"
    if row["id"].startswith("gutenberg:"):
        title += " [EPUB]"
    return title


def results_xml(rows, base: str, settings: Settings, offset: int, total_hint: int) -> bytes:
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, f"{{{ATOM_NS}}}link", href=base + "/api", rel="self",
                  type="application/rss+xml")
    ET.SubElement(channel, "title").text = "New Alexandria"
    ET.SubElement(channel, "description").text = "Open-licence and public-domain collections"
    ET.SubElement(channel, "link").text = base + "/"
    ET.SubElement(channel, f"{{{TORZNAB_NS}}}response", offset=str(offset), total=str(total_hint))
    key = f"?apikey={urllib.parse.quote(settings.api_key)}" if settings.api_key else ""
    for row in rows:
        size = row["size"] or (settings.estimated_book_bytes if row["id"].startswith("gutenberg:") else 0)
        link = f"{base}/dl/{urllib.parse.quote(row['id'], safe='')}{key}"
        it = ET.SubElement(channel, "item")
        ET.SubElement(it, "title").text = item_title(row)
        ET.SubElement(it, "guid", isPermaLink="false").text = row["id"]
        ET.SubElement(it, "link").text = link
        if row["info_url"]:
            ET.SubElement(it, "comments").text = row["info_url"]
        ET.SubElement(it, "pubDate").text = rfc822(row["pub_date"])
        ET.SubElement(it, "size").text = str(size)
        desc = row["description"]
        if row["license"]:
            desc = f"{desc} Licence: {row['license']}".strip()
        ET.SubElement(it, "description").text = desc
        ET.SubElement(it, "enclosure", url=link, length=str(size), type="application/x-bittorrent")
        for cid in row["categories"].split():
            ET.SubElement(it, "category").text = cid
        attrs = [("category", c) for c in row["categories"].split()]
        attrs.append(("size", str(size)))
        if row["infohash"]:
            attrs.append(("infohash", row["infohash"]))
        if row["magnet"]:
            attrs.append(("magneturl", row["magnet"]))
        if row["author"]:
            attrs.append(("author", row["author"]))
        if "7020" in row["categories"].split():
            attrs.append(("booktitle", row["title"]))
        attrs += [("downloadvolumefactor", "1"), ("uploadvolumefactor", "1")]
        for name, value in attrs:
            ET.SubElement(it, f"{{{TORZNAB_NS}}}attr", name=name, value=value)
    return xml_bytes(rss)


# ------------------------------------------------------------------ the node
class Node:
    def __init__(self, settings: Settings, http: requests.Session | None = None):
        self.settings = settings
        os.makedirs(os.path.join(settings.data_dir, "torrents"), exist_ok=True)
        self.catalog = Catalog(os.path.join(settings.data_dir, "catalog.db"))
        self.http = http or importers.session()
        self.library = Library(settings.library_dir, self.catalog, settings.library_scan_seconds)
        self.epubs = epub_reader.Cache()
        self.vpn = node_status.VpnCheck(settings.vpn_status_url)
        self.kiwix = kiwix_search.KiwixSearch(settings.kiwix_internal_url)
        self.monitor = alerts.Monitor(
            settings.alerts, os.path.join(settings.data_dir, "alerts.json"),
            vpn=lambda: self.vpn.check(fresh=True), snapshot=self.snapshot,
            disk=lambda: node_status.disk_usage(settings.library_dir))
        self.status: dict[str, dict] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def snapshot(self) -> dict | None:
        return node_status.read_snapshot(self.settings.status_file)

    # ---------------------------------------------------- catalog refresh
    def refresh_once(self) -> None:
        lines = importers.read_sources(self.settings.sources_file)
        opts = {"ia_max_items": self.settings.ia_max_items,
                "at_fetch_torrents": self.settings.at_fetch_torrents}
        for line in lines:
            started = time.time()
            try:
                n = self.catalog.replace_source(line, importers.items_for_line(line, self.http, opts))
                self.status[line] = {"ok": True, "items": n, "at": int(started),
                                     "seconds": round(time.time() - started, 1)}
                log.info("%s: %d items", line, n)
            except Exception as exc:
                # keep the previous items from this source until it works again
                self.status[line] = {"ok": False, "error": str(exc)[:300], "at": int(started)}
                log.warning("%s failed: %s", line, exc)
        if lines:
            dropped = self.catalog.drop_sources_except(lines)
            if dropped:
                log.info("removed %d items from sources no longer listed", dropped)

    def refresh_forever(self) -> None:
        while True:
            self.refresh_once()
            time.sleep(max(1, self.settings.refresh_hours) * 3600)

    # ---------------------------------------------------- downloads
    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def gutenberg_torrent(self, item_id: str) -> bytes:
        num = item_id.split(":", 1)[1]
        if not num.isdigit():
            raise ValueError("bad Gutenberg id")
        path = os.path.join(self.settings.data_dir, "torrents", f"gutenberg-{num}.torrent")
        with self._lock_for(path):
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    return fh.read()
            url = self.settings.gutenberg_epub_url.format(id=num)
            data = bytearray()
            with self.http.get(url, timeout=120, stream=True) as resp:
                resp.raise_for_status()
                for chunk in resp.iter_content(64 * 1024):
                    data += chunk
                    if len(data) > self.settings.gutenberg_max_bytes:
                        raise ValueError("EPUB is larger than GUTENBERG_MAX_MB")
            filename = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1] or f"pg{num}.epub"
            torrent, infohash = webseed_torrent(bytes(data), filename, url, self.settings.trackers)
            tmp = path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(torrent)
            os.replace(tmp, path)
            self.catalog.set_torrent_facts(item_id, infohash, len(data))
            log.info("made torrent for %s (%d bytes, %s)", item_id, len(data), infohash)
            return torrent


# ------------------------------------------------------------------ HTTP
BOOK_TYPES = {".epub": "application/epub+zip", ".zim": "application/octet-stream",
              ".mobi": "application/x-mobipocket-ebook", ".azw3": "application/vnd.amazon.ebook",
              ".djvu": "image/vnd.djvu", ".m4b": "audio/mp4", ".opus": "audio/ogg",
              ".ogv": "video/ogg", ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8"}
# types a browser runs scripts in: served sandboxed
ACTIVE_TYPES = {"text/html", "application/xhtml+xml", "image/svg+xml", "text/xml",
                "application/xml"}
PAGE_HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                           "img-src 'self'; form-action 'self'; frame-ancestors 'none'"}
# the EPUB reader's own page: like PAGE_HEADERS, but it frames the book's pages
READER_HEADERS = {**PAGE_HEADERS,
                  "Content-Security-Policy": PAGE_HEADERS["Content-Security-Policy"]
                  + "; frame-src 'self'"}
# a page from inside an EPUB: no scripts, no forms, its own origin (sandbox);
# it may load the book's own pictures, styles and fonts, and only be framed here.
# A sandboxed page's origin is opaque, so this host is named as well as 'self'.
EPUB_MEMBER_CSP = ("sandbox; default-src 'none'; img-src {src} data:; "
                   "style-src {src} 'unsafe-inline'; font-src {src} data:; media-src {src}; "
                   "form-action 'none'; base-uri 'none'; frame-ancestors {src}")
HOST_RE = re.compile(r"[A-Za-z0-9.-]+(:\d{1,5})?|\[[0-9A-Fa-f:.]+\](:\d{1,5})?")


def epub_member_csp(host: str) -> str:
    src = "'self'"
    if host and HOST_RE.fullmatch(host):
        src += f" http://{host} https://{host}"
    return EPUB_MEMBER_CSP.format(src=src)
FUNCTIONS = {"search": None, "book": [7000, 3030], "movie": [2000], "music": [3000],
             "audio": [3000], "tvsearch": "unsupported", "tv-search": "unsupported"}


def make_handler(node: Node):
    settings = node.settings

    class Handler(BaseHTTPRequestHandler):
        server_version = "NewAlexandriaTorznab/0.1"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, code: int, body: bytes, ctype: str = "application/xml; charset=utf-8",
                  headers: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _base(self) -> str:
            if settings.public_url:
                return settings.public_url
            host = self.headers.get("Host") or f"localhost:{settings.port}"
            return f"http://{host}"

        def _authorised(self, params) -> bool:
            if not settings.api_key:
                return True
            given = params.get("apikey", [""])[0]
            return hmac.compare_digest(given.encode(), settings.api_key.encode())

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            parts = urllib.parse.urlsplit(self.path)
            params = urllib.parse.parse_qs(parts.query)
            path = parts.path.rstrip("/") or "/"
            try:
                if path == "/health":
                    import json
                    body = json.dumps({"items": node.catalog.count(), "sources": node.status}).encode()
                    return self._send(200, body, "application/json")
                if path in ("/api", "/api/v1/api", "/torznab/api"):
                    return self._api(params)
                if path.startswith("/dl/"):
                    return self._download(urllib.parse.unquote(path[4:]), params)
                if path in ("/", "/search"):
                    return self._search(params)
                if path == "/status":
                    return self._status()
                if path == "/status.json":
                    return self._status_json()
                if path == "/alerts.rss":
                    return self._send(200, status_page.alerts_rss(node.monitor.history(), self._base()),
                                      "application/rss+xml; charset=utf-8",
                                      {"X-Content-Type-Options": "nosniff"})
                if path == "/books" or path.startswith("/books/"):
                    return self._book(urllib.parse.unquote(parts.path[len("/books"):]), params)
                if path.startswith("/read/"):
                    return self._read(urllib.parse.unquote(parts.path[len("/read/"):]), params)
                if path.startswith("/epub/"):
                    return self._epub_member(urllib.parse.unquote(parts.path[len("/epub/"):]))
                return self._send(404, b"not found", "text/plain")
            except Exception as exc:
                log.exception("request failed")
                return self._send(500, error_xml(900, f"Internal error: {exc}"[:200]))

        # ---------------------------------------------------- search page
        def _links(self) -> search_page.Links:
            host = urllib.parse.urlsplit(self._base()).hostname or "localhost"
            if ":" in host:
                host = f"[{host}]"                      # IPv6
            return search_page.Links(settings.reader_url or f"http://{host}:{settings.reader_port}",
                                     settings.ipfs_gateway_url or f"http://{host}:{settings.ipfs_gateway_port}")

        def _search(self, params):
            first = lambda k: params.get(k, [""])[0].strip()
            q = first("q")[:200]
            where = first("where") if first("where") in ("node", "catalog") else "all"
            cat = first("cat") if first("cat") in search_page.FILTER_CATS else ""
            try:
                page = max(1, min(10_000, int(first("page") or 1)))
            except ValueError:
                page = 1
            lib = node.library
            node_part = catalog_part = None
            if where in ("all", "node"):
                size = search_page.PREVIEW_NODE if where == "all" else search_page.PAGE_SIZE
                node_part = lib.search(q, limit=size, offset=(page - 1) * size if where == "node" else 0)
            if where in ("all", "catalog"):
                size = search_page.PREVIEW_CATALOG if where == "all" else search_page.PAGE_SIZE
                catalog_part = node.catalog.search(
                    q=q, cats=search_page.FILTER_CATS[cat], limit=size,
                    offset=(page - 1) * size if where == "catalog" else 0, with_total=True)
            kiwix_part = None
            if q and where in ("all", "node") and node.kiwix.enabled:
                kiwix_part = node.kiwix.search(q)
            stats = {"books": lib.count, "catalog": node.catalog.count(),
                     "scanned_at": lib.scanned_at, "library_error": lib.error,
                     "scan_minutes": max(1, round(settings.library_scan_seconds / 60)),
                     "api_url": self._base() + "/api"}
            body = search_page.render(q=q, where=where, cat=cat, page=page, node=node_part,
                                      catalog=catalog_part, links=self._links(), stats=stats,
                                      path_for=lib.entry_for, kiwix=kiwix_part)
            return self._send(200, body, "text/html; charset=utf-8", PAGE_HEADERS)

        # ---------------------------------------------------- control panel
        def _status(self):
            snap = node.snapshot()
            body = status_page.render(
                snap=snap, snap_age=None if snap is None else time.time() - snap.get("updated", 0),
                vpn=node.vpn.check(), live_disk=node_status.disk_usage(settings.library_dir),
                history=node.monitor.history(), channels=settings.alerts.channels(),
                events=settings.alerts.events)
            return self._send(200, body, "text/html; charset=utf-8", PAGE_HEADERS)

        def _status_json(self):
            import json
            disk = node_status.disk_usage(settings.library_dir)
            body = json.dumps({
                "vpn": node.vpn.check(), "node": node.snapshot(),
                "disk": {"free": disk[0], "total": disk[1]} if disk else None,
                "alerts": {"channels": settings.alerts.channels(),
                           "events": list(settings.alerts.events),
                           "recent": node.monitor.history(20)},
            }).encode()
            return self._send(200, body, "application/json", {"X-Content-Type-Options": "nosniff"})

        def _book(self, rel: str, params):
            full = node.library.resolve(rel)
            if full is None:
                return self._send(404, b"not found", "text/plain")
            if os.path.isdir(full):
                if not self.path.split("?", 1)[0].endswith("/"):
                    return self._send(301, b"", "text/plain",
                                      {"Location": self.path.split("?", 1)[0] + "/"})
                entries = []
                for name in sorted(os.listdir(full), key=str.lower):
                    p = os.path.join(full, name)
                    if node.library.resolve(f"{rel}/{name}") is None:
                        continue                             # hidden, partial or outside
                    is_dir = os.path.isdir(p)
                    entries.append((name, is_dir, 0 if is_dir else os.path.getsize(p)))
                entries.sort(key=lambda e: (not e[1], e[0].lower()))
                return self._send(200, search_page.render_folder(rel, entries),
                                  "text/html; charset=utf-8", PAGE_HEADERS)
            return self._send_file(full, download=params.get("download", [""])[0] == "1")

        # ---------------------------------------------------- EPUB reader
        def _epub_file(self, rel: str) -> str | None:
            full = node.library.resolve(rel)
            if full is None or not os.path.isfile(full) or not full.lower().endswith(".epub"):
                return None
            return full

        def _read(self, rel: str, params):
            rel = rel.strip("/")
            full = self._epub_file(rel)
            if full is None:
                return self._send(404, b"not found", "text/plain")
            try:
                book = node.epubs.get(full)
            except epub_reader.EpubError as exc:
                log.warning("can't read %s as an EPUB: %s", rel, exc)
                body = search_page.render_reader_error(rel, str(exc))
                return self._send(200, body, "text/html; charset=utf-8", PAGE_HEADERS)
            ch = params.get("ch", [""])[0]
            index = int(ch) if ch.isdigit() and int(ch) < len(book.spine) else None
            body = search_page.render_reader(rel, book, index)
            return self._send(200, body, "text/html; charset=utf-8", READER_HEADERS)

        def _epub_member(self, rest: str):
            # <path>.epub/<member>: the first ".epub/" that names a book on this node
            low, start = rest.lower(), 0
            while True:
                at = low.find(".epub/", start)
                if at < 0:
                    return self._send(404, b"not found", "text/plain")
                full = self._epub_file(rest[: at + 5])
                if full is not None:
                    break
                start = at + 1
            name = epub_reader.join("", rest[at + 6:], quoted=False)   # do_GET already decoded it
            if not name:
                return self._send(404, b"not found", "text/plain")
            try:
                data = epub_reader.member(full, name)
            except KeyError:
                return self._send(404, b"not in this book", "text/plain")
            except epub_reader.EpubError as exc:
                return self._send(404, str(exc).encode()[:200], "text/plain")
            return self._send(200, data, epub_reader.member_type(name),
                              {"Content-Security-Policy": epub_member_csp(self.headers.get("Host", "")),
                               "X-Content-Type-Options": "nosniff",
                               "Referrer-Policy": "no-referrer",
                               "Cache-Control": "private, max-age=3600"})

        def _send_file(self, full: str, download: bool):
            size = os.path.getsize(full)
            name = os.path.basename(full)
            ctype = BOOK_TYPES.get(os.path.splitext(name)[1].lower()) or \
                mimetypes.guess_type(name)[0] or "application/octet-stream"
            headers = {"Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff",
                       "Content-Disposition": ("attachment" if download else "inline")
                       + "; filename*=UTF-8''" + urllib.parse.quote(name)}
            if ctype.split(";")[0] in ACTIVE_TYPES:
                # a page or picture from a torrent can't run scripts on this site
                headers["Content-Security-Policy"] = "sandbox"
            start, end = 0, size - 1
            rng = self.headers.get("Range", "")
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            status = 200
            if m and size and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:                                       # last N bytes
                    start = max(0, size - int(m.group(2)))
                if start >= size or start > end:
                    return self._send(416, b"", "text/plain",
                                      {"Content-Range": f"bytes */{size}"})
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            length = end - start + 1 if size else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command == "HEAD" or not length:
                return
            with open(full, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return                               # the browser stopped reading
                    left -= len(chunk)

        def _api(self, params):
            if not self._authorised(params):
                return self._send(200, error_xml(100, "Incorrect user credentials"))
            t = params.get("t", [""])[0]
            if t == "caps":
                return self._send(200, caps_xml(self._base()))
            if t not in FUNCTIONS:
                return self._send(200, error_xml(202, f"No such function ({t})"))
            first = lambda k: params.get(k, [""])[0].strip()
            try:
                limit = min(100, max(1, int(first("limit") or 50)))
                offset = max(0, int(first("offset") or 0))
                cats = [int(c) for c in ",".join(params.get("cat", [])).split(",") if c.strip()]
            except ValueError:
                return self._send(200, error_xml(201, "Incorrect parameter"))
            default_cats = FUNCTIONS[t]
            # Torznab: unsupported search types or params give an empty result, not an error
            if default_cats == "unsupported" or any(first(k) for k in ("imdbid", "tvdbid", "rid", "tmdbid")):
                rows, total = [], offset
            else:
                if not cats and default_cats:
                    cats = default_cats
                q = first("q")
                author, title = (first("author"), first("title")) if t == "book" else ("", "")
                if t in ("music", "audio") and not q:
                    q = " ".join(filter(None, (first("artist"), first("album"))))
                rows, total = node.catalog.search(q=q, author=author, title=title,
                                                  cats=cats or None, limit=limit, offset=offset,
                                                  with_total=True)
            if not rows:
                total = offset
            body = results_xml(rows, self._base(), settings, offset, total)
            return self._send(200, body, "application/rss+xml; charset=utf-8")

        def _download(self, item_id: str, params):
            if not self._authorised(params):
                return self._send(403, b"bad apikey", "text/plain")
            row = node.catalog.get(item_id)
            if row is None:
                return self._send(404, b"no such item", "text/plain")
            if row["torrent_url"]:
                return self._send(302, b"", "text/plain", {"Location": row["torrent_url"]})
            if row["magnet"]:
                return self._send(302, b"", "text/plain", {"Location": row["magnet"]})
            if item_id.startswith("gutenberg:"):
                try:
                    data = node.gutenberg_torrent(item_id)
                except Exception as exc:
                    log.warning("could not make torrent for %s: %s", item_id, exc)
                    return self._send(502, f"could not fetch the book: {exc}".encode()[:300], "text/plain")
                fname = re.sub(r"[^A-Za-z0-9._-]", "_", item_id) + ".torrent"
                return self._send(200, data, "application/x-bittorrent",
                                  {"Content-Disposition": f'attachment; filename="{fname}"'})
            if row["infohash"]:
                return self._send(302, b"", "text/plain",
                                  {"Location": magnet_link(row["infohash"], row["title"])})
            return self._send(404, b"item has no torrent", "text/plain")

    return Handler


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings()
    errors, warnings = api_key_problems(settings.api_key)
    for msg in warnings:
        log.warning("%s", msg)
    if errors:
        for msg in errors:
            log.error("%s", msg)
        return 1
    node = Node(settings)
    threading.Thread(target=node.refresh_forever, daemon=True, name="refresh").start()
    threading.Thread(target=node.library.scan_forever, daemon=True, name="library").start()
    threading.Thread(target=node.monitor.run_forever, daemon=True, name="alerts").start()
    channels = settings.alerts.channels()
    log.info("alerts: %s", f"sent to {', '.join(channels)}" if channels
             else "kept on this node only (no ALERT_* URL set)")
    server = ThreadingHTTPServer(("0.0.0.0", settings.port), make_handler(node))
    log.info("listening on :%d with %d catalog items", settings.port, node.catalog.count())
    server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
