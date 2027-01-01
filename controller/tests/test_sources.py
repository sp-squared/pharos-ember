import sources


class Resp:
    def __init__(self, content=b"", js=None):
        self.content, self._js = content, js

    def raise_for_status(self):
        pass

    def json(self):
        return self._js


class Session:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return self.routes[url]


def test_keep_prefix_and_direct_torrent():
    out = sources.expand("keep https://x.org/a/b.torrent", Session({}))
    assert out == [sources.Candidate("https://x.org/a/b.torrent", True, "https://x.org/a/b.torrent")]


def test_opds_catalog_meta4_becomes_torrent():
    atom = b"""<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Wikibooks</title>
      <link rel="http://opds-spec.org/acquisition/open-access" type="application/x-zim"
            href="https://download.kiwix.org/zim/wikibooks/wikibooks_en_all_2025-01.zim.meta4"/>
      <link rel="alternate" href="/content/wikibooks"/></entry></feed>"""
    s = Session({"https://library.example/catalog": Resp(atom)})
    out = sources.expand("https://library.example/catalog", s)
    assert [c.url for c in out] == ["https://download.kiwix.org/zim/wikibooks/wikibooks_en_all_2025-01.zim.torrent"]


def test_rss_enclosures_and_magnets():
    rss = b"""<rss><channel><item><enclosure url="https://t.example/1.torrent"/></item>
      <item><link>magnet:?xt=urn:btih:""" + b"ab" * 20 + b"""</link></item>
      <item><link>https://t.example/page.html</link></item></channel></rss>"""
    out = sources.expand("https://t.example/feed.rss", Session({"https://t.example/feed.rss": Resp(rss)}))
    assert [c.url for c in out] == ["https://t.example/1.torrent", "magnet:?xt=urn:btih:" + "ab" * 20]


def test_plain_text_list_resolves_relative_links():
    body = b"# comment\nsub/one.torrent\nhttps://other/two.torrent\nnot-a-torrent\n"
    out = sources.expand("https://h/list.txt", Session({"https://h/list.txt": Resp(body)}))
    assert [c.url for c in out] == ["https://h/sub/one.torrent", "https://other/two.torrent"]


def test_entity_expansion_is_refused():
    bomb = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><r>&a;</r>'
    s = Session({"https://h/bomb.xml": Resp(bomb)})
    try:
        sources.expand("https://h/bomb.xml", s)
    except Exception as exc:
        assert "Entities" in type(exc).__name__ or "entit" in str(exc).lower()
    else:
        raise AssertionError("expected defusedxml to refuse entities")


def test_internet_archive_lines():
    s = Session({sources.IA_SEARCH: Resp(js={"response": {"docs": [{"identifier": "book1"}, {"identifier": "book2"}]}})})
    out = sources.expand("ia-search:collection:gutenberg", s, ia_rows=2)
    assert [c.url for c in out] == ["https://archive.org/download/book1/book1_archive.torrent",
                                    "https://archive.org/download/book2/book2_archive.torrent"]
    assert s.calls[0][1]["q"] == "collection:gutenberg" and s.calls[0][1]["rows"] == 2
    assert sources.expand("ia:abc", s)[0].url == "https://archive.org/download/abc/abc_archive.torrent"


def test_parse_magnet_hex_and_base32():
    ih, tr, dn = sources.parse_magnet("magnet:?xt=urn:btih:" + "AB" * 20 + "&tr=udp%3A%2F%2Ft%3A1%2Fannounce&dn=x")
    assert ih == "ab" * 20 and tr == ["udp://t:1/announce"] and dn == "x"
    import base64
    b32 = base64.b32encode(bytes.fromhex("cd" * 20)).decode()
    assert sources.parse_magnet("magnet:?xt=urn:btih:" + b32)[0] == "cd" * 20


def test_unknown_line_is_skipped():
    assert sources.expand("ftp://nope", Session({})) == []


def test_kiwix_catalog_with_direct_zim_links():
    # the catalog's format since late 2026: the acquisition link is the .zim itself
    atom = b"""<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
     <entry><title>PHP Manual</title>
      <link type="text/html" href="https://browse.library.kiwix.org/content/php.net_en_all_2024-08"/>
      <link rel="http://opds-spec.org/acquisition/open-access" type="application/x-zim"
            href="https://lb.download.kiwix.org/zim/zimit/php.net_en_all_2024-08.zim" length="32847118"/></entry>
     <entry><title>Elsewhere</title>
      <link rel="http://opds-spec.org/acquisition/open-access" type="application/x-zim"
            href="https://mirror.example.org/zim/other.zim"/></entry>
    </feed>"""
    s = Session({"https://library.kiwix.org/catalog/v2/entries?lang=eng&count=50": Resp(atom)})
    out = sources.expand("https://library.kiwix.org/catalog/v2/entries?lang=eng&count=50", s)
    # a .zim elsewhere has no known .torrent beside it, so it is left out
    assert [c.url for c in out] == ["https://download.kiwix.org/zim/zimit/php.net_en_all_2024-08.zim.torrent"]


def test_starter_lines_in_feeds_txt():
    """The starter books at the top of feeds.txt: pinned, one Kiwix catalog
    entry each, which becomes the .torrent beside the .zim. The answer below
    is the catalog's real reply for gutenberg_en_lcc-p (Dec 31, 2026), cut down."""
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "feeds.txt")
    lines = sources.read_feed_lines(path)
    starters = [ln for ln in lines if ln.startswith("keep https://library.kiwix.org/catalog/v2/entries?name=")]
    assert len(starters) == 3
    assert lines[:3] == starters                     # first in the file, before the big feeds
    atom = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"><totalResults>1</totalResults><entry>
      <name>gutenberg_en_lcc-p</name>
      <link type="text/html" href="https://browse.library.kiwix.org/content/gutenberg_en_lcc-p_2026-11a" />
      <link rel="http://opds-spec.org/acquisition/open-access" type="application/x-zim"
            href="https://lb.download.kiwix.org/zim/books/gutenberg_en_lcc-p_2026-11a.zim" length="40686240" />
    </entry></feed>"""
    url = starters[0][5:]
    out = sources.expand(starters[0], Session({url: Resp(atom)}))
    assert out == [sources.Candidate(
        "https://download.kiwix.org/zim/books/gutenberg_en_lcc-p_2026-11a.zim.torrent", True, url)]


def test_open_shelves_in_feeds_txt():
    """The open reference shelves at the end of feeds.txt: each in its own
    capped collection, and the starter books and big feeds above stay in none."""
    import os
    path = os.path.join(os.path.dirname(__file__), "..", "..", "feeds.txt")
    lines, colls = sources.read_feeds(path)
    assert {n: c.size for n, c in colls.items()} == {"gov-reports": "10%", "textbooks": "10%"}
    by = {}
    for f in lines:
        by.setdefault(f.collection, []).append(f.line)
    assert by["gov-reports"] == ["ia-search:collection:microfiche AND mediatype:texts"]
    assert len(by["textbooks"]) == 13
    assert all(ln.startswith("https://library.kiwix.org/catalog/v2/entries?name=libretexts.org_en_")
               for ln in by["textbooks"])
    assert all(ln.startswith("keep ") for ln in by[None][:3])
