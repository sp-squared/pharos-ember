"""End-to-end tests: importers -> catalog -> Torznab HTTP server.

The Prowlarr-style checks follow what Prowlarr's generic Torznab indexer does
when you add it: read t=caps, run an empty t=search ("test"), then parse each
<item> (title, guid, pubDate, size, enclosure, torznab:attr category/infohash).
No network is used: a fake HTTP session serves the fixtures.
"""
import email.utils
import hashlib
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from xml.etree import ElementTree as ET

import pytest

import app
import importers
from torrents import bdecode, bencode, torrent_facts

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
TZ = "{http://torznab.com/schemas/2015/feed}"
EPUB = os.urandom(700_000)          # stands in for a Gutenberg EPUB (3 pieces)


def fixture(name):
    with open(os.path.join(FIX, name), "rb") as fh:
        return fh.read()


def small_torrent(name="data.tar", size=5_000_000):
    info = {"name": name, "length": size, "piece length": 262144, "pieces": b"\0" * 20 * 20}
    return bencode({"announce": "https://academictorrents.com/announce.php", "info": info})


class FakeResponse:
    def __init__(self, content=b"", status=200):
        self.content, self.status_code = content, status
        self.encoding = "utf-8"

    @property
    def text(self):
        return self.content.decode(self.encoding)

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, n):
        for i in range(0, len(self.content), n):
            yield self.content[i:i + n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeSession:
    def __init__(self):
        self.calls = []
        self.fail = set()

    def get(self, url, params=None, timeout=None, stream=False):
        self.calls.append((url, params))
        for bad in self.fail:
            if bad in url:
                return FakeResponse(b"", 503)
        if url.endswith("pg_catalog.csv"):
            return FakeResponse(fixture("pg_catalog.csv"))
        if "library.kiwix.org" in url:
            start = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("start", ["0"])[0]
            return FakeResponse(fixture("kiwix_opds_page2.xml" if start != "0" else "kiwix_opds_page1.xml"))
        if url.endswith("library_zim.xml"):
            return FakeResponse(fixture("kiwix_library.xml"))
        if "advancedsearch" in url:
            page = dict(params)["page"] if params else 1
            body = fixture("ia_search.json") if page == 1 else b'{"response":{"docs":[]}}'
            return FakeResponse(body)
        if url.endswith("collection/text.xml"):
            return FakeResponse(fixture("at_collection.xml"))
        if "academictorrents.com/download/" in url:
            return FakeResponse(small_torrent())
        if "gutenberg.org/cache/epub/" in url:
            return FakeResponse(EPUB)
        return FakeResponse(b"", 404)


SOURCES = """\
# test sources
gutenberg https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv
kiwix https://library.kiwix.org/catalog/v2/entries?lang=eng
kiwix https://download.kiwix.org/library/library_zim.xml
ia collection:librivoxaudio OR collection:prelinger
at-collection https://academictorrents.com/collection/text.xml
torrent magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=x | Hand-picked open dataset | dataset | CC0 | 2 GB
"""


@pytest.fixture
def node(tmp_path, monkeypatch):
    src = tmp_path / "sources.txt"
    src.write_text(SOURCES)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOURCES_FILE", str(src))
    monkeypatch.setenv("API_KEY", "secret")
    n = app.Node(app.Settings(), http=FakeSession())
    n.refresh_once()
    return n


@pytest.fixture
def server(node):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(node))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", node
    srv.shutdown()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def fetch(url, follow=True):
    opener = urllib.request.build_opener(*( [] if follow else [NoRedirect()]))
    try:
        with opener.open(url, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def api(base, **params):
    params.setdefault("apikey", "secret")
    status, headers, body = fetch(f"{base}/api?" + urllib.parse.urlencode(params))
    assert status == 200
    return headers, ET.fromstring(body)


# ------------------------------------------------------------------ importers
def test_catalog_counts(node):
    cat = node.catalog
    assert cat.count() == 5 + 3 + 1 + 2 + 2 + 1   # the Sound row is skipped
    assert all(s["ok"] for s in node.status.values()), node.status


def test_sizes():
    assert importers.parse_size("2 GB") == 2 * 10**9
    assert importers.parse_size("1.5GiB") == int(1.5 * 2**30)
    assert importers.parse_size("") == 0


def test_magnet_needs_size():
    with pytest.raises(ValueError):
        list(importers.manual_torrent("magnet:?xt=urn:btih:" + "a" * 40 + " | x | dataset | CC0",
                                      FakeSession(), "line"))


def test_gutenberg_author_names():
    assert importers.pg_author("Doyle, Arthur Conan, 1859-1930") == "Arthur Conan Doyle"
    assert importers.pg_author("Homer, 751? BCE-651? BCE; Butler, Samuel, 1835-1902 [Translator]") \
        == "Homer & Samuel Butler"
    assert importers.pg_author("United States. Central Intelligence Agency") \
        == "United States. Central Intelligence Agency"


def test_multiline_title_and_language(node):
    row = node.catalog.get("gutenberg:41445")
    assert row["title"] == "Le Comte de Monte-Cristo, Tome I"
    assert row["language"] == "fr"


def test_kiwix_torrent_urls(node):
    row = node.catalog.get("kiwix:11111111-2222-3333-4444-555555555555")
    assert row["torrent_url"].endswith("wikibooks_en_all_maxi_2026-11.zim.torrent")
    assert row["size"] == 5368709120
    eu = node.catalog.get("kiwix:88888888-2222-3333-4444-555555555555")
    assert eu["size"] == 512000 * 1024


def test_ia_categories(node):
    audio = node.catalog.get("ia:adventures_sherlock_holmes_librivox")
    assert audio["categories"].split() == ["3030", "100020"]
    assert audio["torrent_url"] == ("https://archive.org/download/adventures_sherlock_holmes_librivox/"
                                    "adventures_sherlock_holmes_librivox_archive.torrent")
    assert node.catalog.get("ia:DuckandC1951")["categories"].split()[0] == "2000"


def test_academic_torrents_sizes_from_torrent(node):
    row = node.catalog.get("at:c32cdd0306ee7717cd63f98f8df6486af55f79c8")
    assert row["title"] == "Stack Exchange Data Dump (2026-09-30)"
    assert row["size"] == 5_000_000
    assert node.catalog.get("at:794176de24c33cc0e8b629b45a746cd870f3e95f")["categories"] == "7020"


def test_failed_source_keeps_old_items(node):
    before = node.catalog.count()
    node.http.fail.add("pg_catalog.csv")
    node.refresh_once()
    assert node.catalog.count() == before
    bad = [k for k, v in node.status.items() if not v["ok"]]
    assert len(bad) == 1 and bad[0].startswith("gutenberg")


def test_removed_source_line_drops_items(node):
    lines = [ln for ln in SOURCES.splitlines() if not ln.startswith("ia ")]
    with open(node.settings.sources_file, "w") as fh:
        fh.write("\n".join(lines))
    node.refresh_once()
    assert node.catalog.get("ia:DuckandC1951") is None
    assert node.catalog.get("gutenberg:84") is not None


# ------------------------------------------------------------------ Torznab, Prowlarr-style
def test_caps(server):
    base, _ = server
    _, caps = api(base, t="caps")
    modes = {el.tag: el.attrib for el in caps.find("searching")}
    assert modes["search"]["available"] == "yes"
    assert modes["book-search"]["supportedParams"] == "q,author,title"
    assert modes["tv-search"]["available"] == "no"
    ids = {c.get("id") for c in caps.iter("category")} | {c.get("id") for c in caps.iter("subcat")}
    assert {"7000", "7020", "3030", "100010", "100030"} <= ids
    assert int(caps.find("limits").get("max")) == 100


def parse_items(rss, caps_ids):
    """What Prowlarr's TorznabRssParser needs from each item."""
    out = []
    for item in rss.find("channel").findall("item"):
        title = item.findtext("title")
        guid = item.findtext("guid")
        pub = email.utils.parsedate_to_datetime(item.findtext("pubDate"))   # required
        enc = item.find("enclosure")
        attrs = {}
        for a in item.findall(f"{TZ}attr"):
            attrs.setdefault(a.get("name"), []).append(a.get("value"))
        assert title and guid and pub
        assert enc.get("type") == "application/x-bittorrent" and enc.get("url")
        assert int(enc.get("length")) > 0
        assert attrs["category"] and set(attrs["category"]) <= caps_ids
        out.append((title, guid, enc.get("url"), attrs))
    return out


def test_prowlarr_add_indexer_flow(server):
    base, _ = server
    headers, caps = api(base, t="caps")
    assert headers["Content-Type"].startswith("application/xml")
    caps_ids = {c.get("id") for c in caps.iter("category")} | {c.get("id") for c in caps.iter("subcat")}
    # Prowlarr's "Test" button: empty search over every category it saw in caps
    headers, rss = api(base, t="search", cat=",".join(sorted(caps_ids)), extended=1, limit=100, offset=0)
    assert headers["Content-Type"].startswith("application/rss+xml")
    items = parse_items(rss, caps_ids)
    assert len(items) >= 1
    assert len({guid for _, guid, _, _ in items}) == len(items)   # unique guids
    resp = rss.find("channel").find(f"{TZ}response")
    assert int(resp.get("total")) == len(items)


def test_text_search_and_categories(server):
    base, _ = server
    _, rss = api(base, t="search", q="sherlock")
    titles = [i.findtext("title") for i in rss.iter("item")]
    assert "Arthur Conan Doyle - The Adventures of Sherlock Holmes [EPUB]" in titles
    assert "Arthur Conan Doyle - The Adventures of Sherlock Holmes" in titles   # LibriVox
    _, rss = api(base, t="search", q="sherlock", cat="7000")
    titles = [i.findtext("title") for i in rss.iter("item")]
    assert titles == ["Arthur Conan Doyle - The Adventures of Sherlock Holmes [EPUB]"]
    _, rss = api(base, t="search", q="wikibooks", cat="100010")
    assert len(list(rss.iter("item"))) == 1


def test_book_search_readarr_style(server):
    base, _ = server
    _, rss = api(base, t="book", author="Mary Shelley", title="Frankenstein")
    items = list(rss.iter("item"))
    assert len(items) == 1
    attrs = {a.get("name"): a.get("value") for a in items[0].findall(f"{TZ}attr")}
    assert attrs["author"] == "Mary Wollstonecraft Shelley"
    assert attrs["booktitle"].startswith("Frankenstein")
    # book search leaves out movies and datasets even with an empty query
    _, rss = api(base, t="book")
    cats = {a.get("value") for a in rss.iter(f"{TZ}attr") if a.get("name") == "category"}
    assert cats <= {"7020", "3030", "100020"}


def test_paging(server):
    base, _ = server
    _, first = api(base, t="search", limit=3, offset=0)
    _, second = api(base, t="search", limit=3, offset=3)
    g1 = [i.findtext("guid") for i in first.iter("item")]
    g2 = [i.findtext("guid") for i in second.iter("item")]
    assert len(g1) == 3 and not set(g1) & set(g2)


def test_unsupported_search_is_empty_not_error(server):
    base, _ = server
    _, rss = api(base, t="tvsearch", q="anything")
    assert rss.tag == "rss" and not list(rss.iter("item"))
    _, rss = api(base, t="movie", imdbid="0123456")
    assert not list(rss.iter("item"))


def test_api_key(server):
    base, _ = server
    _, err = api(base, t="caps", apikey="wrong")
    assert err.tag == "error" and err.get("code") == "100"
    _, err = api(base, t="nonsense")
    assert err.get("code") == "202"
    # injection-looking queries are just words
    _, rss = api(base, t="search", q='" OR title:* NEAR(')
    assert rss.tag == "rss"


def test_download_redirects(server):
    base, _ = server
    status, headers, _ = fetch(f"{base}/dl/ia%3ADuckandC1951?apikey=secret", follow=False)
    assert status == 302 and headers["Location"].endswith("DuckandC1951_archive.torrent")
    status, headers, _ = fetch(f"{base}/dl/torrent%3A0123456789abcdef0123456789abcdef01234567?apikey=secret",
                               follow=False)
    assert status == 302 and headers["Location"].startswith("magnet:?xt=urn:btih:0123456789abcdef")
    status, _, _ = fetch(f"{base}/dl/ia%3ADuckandC1951?apikey=nope", follow=False)
    assert status == 403


def test_gutenberg_torrent_made_on_demand(server):
    base, node = server
    status, headers, body = fetch(f"{base}/dl/gutenberg%3A1661?apikey=secret")
    assert status == 200 and headers["Content-Type"] == "application/x-bittorrent"
    meta = bdecode(body)
    assert meta[b"url-list"] == [b"https://www.gutenberg.org/cache/epub/1661/pg1661-images-3.epub"]
    infohash, name, size = torrent_facts(body)
    assert name == "pg1661-images-3.epub" and size == len(EPUB)
    # pieces really are the book's
    pl = meta[b"info"][b"piece length"]
    assert meta[b"info"][b"pieces"][:20] == hashlib.sha1(EPUB[:pl]).digest()
    # the catalog now reports the real size and info-hash
    _, rss = api(base, t="book", title="Adventures of Sherlock Holmes", cat="7020")
    attrs = {a.get("name"): a.get("value") for a in next(rss.iter("item")).findall(f"{TZ}attr")}
    assert attrs["infohash"] == infohash and attrs["size"] == str(len(EPUB))
    # second request is served from disk with the same hash, no new fetch
    calls = len(node.http.calls)
    _, _, again = fetch(f"{base}/dl/gutenberg%3A1661?apikey=secret")
    assert again == body and len(node.http.calls) == calls
    # a catalog refresh doesn't forget it
    node.refresh_once()
    assert node.catalog.get("gutenberg:1661")["infohash"] == infohash


def test_same_book_same_infohash_on_every_node(tmp_path):
    from torrents import webseed_torrent
    a, ha = webseed_torrent(EPUB, "pg1.epub", "https://x/pg1.epub", ["udp://t1"])
    b, hb = webseed_torrent(EPUB, "pg1.epub", "https://mirror/pg1.epub", [])
    assert ha == hb and a != b


def test_health(server):
    base, _ = server
    status, _, body = fetch(f"{base}/health")
    data = json.loads(body)
    assert status == 200 and data["items"] > 0 and data["sources"]
