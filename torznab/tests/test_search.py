"""The search page: books on this node (library.py) and the catalog, over HTTP.

Builds a small library folder like DATA_DIR/library/complete on a real node:
a seed kit, a Gutenberg EPUB made by the indexer, a Kiwix ZIM, an Internet
Archive folder and a stray file, then searches it through the page.
"""
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import app
from library import Library
from test_torznab import SOURCES, FakeSession

EPUB = b"PK\x03\x04" + b"e" * 5000


@pytest.fixture
def lib_dir(tmp_path):
    root = tmp_path / "library" / "complete"
    kit = root / "alexandria-seed-v1"
    (kit / "about").mkdir(parents=True)
    (kit / "08-euclid-elements.epub").write_bytes(EPUB)
    (kit / "13-openstax-calculus-volume-1.pdf").write_bytes(b"%PDF-1.7" + b"p" * 3000)
    (kit / "MANIFEST.sha256").write_text("x\n")
    (kit / "about" / "catalog.json").write_text(json.dumps({
        "kit": "alexandria-seed-v1", "title": "New Library of Alexandria: initial seed kit",
        "description": "25 public-domain and openly licensed works",
        "works": [
            {"n": 8, "file": "08-euclid-elements.epub", "section": "Foundational science",
             "title": "The First Six Books of the Elements of Euclid", "creator": "Euclid",
             "edition": "John Casey (1885)", "license_name": "Public domain in the US",
             "source_page": "https://www.gutenberg.org/ebooks/21076", "ipfs": "bafkreiexample"},
            {"n": 13, "file": "13-openstax-calculus-volume-1.pdf", "section": "Textbooks",
             "title": "Calculus Volume 1", "creator": "Gilbert Strang, Edwin Herman",
             "edition": "OpenStax", "license_name": "CC BY-NC-SA 4.0",
             "source_page": "javascript:alert(1)", "ipfs": ""},
            {"n": 14, "file": "14-not-fetched-yet.pdf", "title": "Missing", "creator": ""},
        ]}))
    (root / "pg84-images-3.epub").write_bytes(EPUB)
    (root / "wikibooks_en_all_maxi_2026-11.zim").write_bytes(b"ZIM\x04" + b"z" * 100)
    ia = root / "adventures_sherlock_holmes_librivox"
    ia.mkdir()
    (ia / "adventuressherlockholmes_01_doyle.mp3").write_bytes(b"ID3" + b"a" * 4000)
    (ia / "adventuressherlockholmes_02_doyle.mp3").write_bytes(b"ID3" + b"a" * 4000)
    (ia / "page.html").write_text("<script>alert(1)</script>")
    (root / "notes-on <weird> & stuff.txt").write_text("hello")
    (root / "something.torrent").write_bytes(b"d4:infoe")
    (root / ".hidden.epub").write_bytes(EPUB)
    (tmp_path / "secret.txt").write_text("outside the library")
    return root


@pytest.fixture
def site(tmp_path, monkeypatch, lib_dir):
    src = tmp_path / "sources.txt"
    src.write_text(SOURCES)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOURCES_FILE", str(src))
    monkeypatch.setenv("API_KEY", "secret")
    monkeypatch.setenv("LIBRARY_DIR", str(lib_dir))
    node = app.Node(app.Settings(), http=FakeSession())
    node.refresh_once()
    node.library.scan()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(node))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", node
    srv.shutdown()


def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def page(base, **params):
    status, headers, body = get(f"{base}/search?" + urllib.parse.urlencode(params))
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    return body.decode()


# ------------------------------------------------------------ the library index
def test_library_entries(site):
    _, node = site
    lib = node.library
    rows, total = lib.search("", limit=50)
    paths = {r["path"] for r in rows}
    # the kit gives one entry per fetched work plus one for itself; .torrent,
    # hidden files, MANIFEST and about/ stay out
    assert paths == {
        "alexandria-seed-v1", "alexandria-seed-v1/08-euclid-elements.epub",
        "alexandria-seed-v1/13-openstax-calculus-volume-1.pdf", "pg84-images-3.epub",
        "wikibooks_en_all_maxi_2026-11.zim", "adventures_sherlock_holmes_librivox",
        "notes-on <weird> & stuff.txt"}
    assert total == len(paths) == lib.count
    by = {r["path"]: r for r in rows}
    # Gutenberg EPUB named by the indexer: title and author from the catalog
    assert by["pg84-images-3.epub"]["title"].startswith("Frankenstein")
    assert "Shelley" in by["pg84-images-3.epub"]["author"]
    # Kiwix ZIM matched to its catalog item by file name
    assert by["wikibooks_en_all_maxi_2026-11.zim"]["catalog_id"].startswith("kiwix:")
    # Internet Archive folder matched by its identifier; mostly audio
    ia = by["adventures_sherlock_holmes_librivox"]
    assert ia["title"] == "The Adventures of Sherlock Holmes" and ia["is_dir"] == 1
    assert ia["kind"] == "Folder: Audio" and ia["size"] == 8006 + len("<script>alert(1)</script>")
    # seed-kit metadata
    euclid = by["alexandria-seed-v1/08-euclid-elements.epub"]
    assert (euclid["author"], euclid["ipfs"], euclid["kit"]) == ("Euclid", "bafkreiexample",
                                                                "alexandria-seed-v1")


def test_library_search_ranks_and_matches_file_names(site):
    lib = site[1].library
    rows, total = lib.search("euclid")
    assert total == 1 and rows[0]["title"].startswith("The First Six Books")
    rows, _ = lib.search("calc")                          # prefix match
    assert rows[0]["title"] == "Calculus Volume 1"
    rows, _ = lib.search("doyle")                         # names of files inside a folder
    assert rows[0]["path"] == "adventures_sherlock_holmes_librivox"
    assert lib.search('" OR 1=1 --')[1] == 0              # query syntax can't be injected


def test_catalog_items_know_they_are_on_this_node(site):
    lib = site[1].library
    assert lib.entry_for("gutenberg:84")["path"] == "pg84-images-3.epub"
    assert lib.entry_for("ia:adventures_sherlock_holmes_librivox")["is_dir"] == 1
    assert lib.entry_for("gutenberg:1342") is None


def test_missing_library_folder_is_not_an_error(tmp_path):
    lib = Library(str(tmp_path / "nope"))
    assert lib.scan() == 0
    assert "can't read" in lib.error
    assert lib.search("x") == ([], 0)


def test_rescan_picks_up_new_and_removed_books(site, lib_dir):
    lib = site[1].library
    (lib_dir / "moby-dick.epub").write_bytes(EPUB)
    (lib_dir / "notes-on <weird> & stuff.txt").unlink()
    lib.scan()
    assert lib.search("moby")[1] == 1
    assert lib.search("weird")[1] == 0


def test_resolve_stays_inside_the_library(site, lib_dir):
    lib = site[1].library
    assert lib.resolve("pg84-images-3.epub") == os.path.realpath(lib_dir / "pg84-images-3.epub")
    for bad in ("../secret.txt", "../../secret.txt", "/etc/passwd", "a/../../secret.txt",
                ".hidden.epub", "something.torrent", "x\\..\\secret.txt", "nope.epub"):
        assert lib.resolve(bad) is None, bad
    os.symlink(lib_dir.parent.parent / "secret.txt", lib_dir / "link.txt")
    assert lib.resolve("link.txt") is None


# ------------------------------------------------------------ the page
def test_front_page_shows_newest_and_counts(site):
    base, node = site
    status, headers, body = get(base + "/")
    html = body.decode()
    assert status == 200 and "Pharos Ember" in html
    assert "Newest on this node" in html and "Newest in the catalog" in html
    assert f"{node.catalog.count():,} in the catalog" in html
    assert "<script" not in html                         # no scripts on the page
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert f"{base}/api" in html                         # Prowlarr hint kept


def test_search_both_parts(site):
    base, _ = site
    html = page(base, q="sherlock")
    assert "On this node" in html and "In the catalog" in html
    # the IA folder on disk, and the catalog item marked as on this node
    assert 'href="/books/adventures_sherlock_holmes_librivox/"' in html
    assert "On this node</a>" in html
    # the Gutenberg Sherlock Holmes isn't on disk: no tag for it, but its source page
    assert "https://www.gutenberg.org/ebooks/1661" in html


def test_links_for_each_kind_of_book(site):
    base, _ = site
    html = page(base, q="wikibooks", where="node")
    assert 'href="http://127.0.0.1:8081/content/wikibooks_en_all_maxi_2026-11"' in html
    html = page(base, q="euclid", where="node")
    assert 'href="/books/alexandria-seed-v1/08-euclid-elements.epub?download=1"' in html
    assert 'href="http://127.0.0.1:8082/ipfs/bafkreiexample?filename=08-euclid-elements.epub"' in html
    assert "https://www.gutenberg.org/ebooks/21076" in html


def test_unsafe_values_are_escaped_and_bad_links_dropped(site):
    base, _ = site
    html = page(base, q="calculus", where="node")
    assert "javascript:" not in html                     # a non-http source link is left out
    html = page(base, q="weird", where="node")
    assert "<weird>" not in html and "&lt;weird&gt; &amp; stuff" in html
    assert 'href="/books/notes-on%20%3Cweird%3E%20%26%20stuff.txt"' in html
    html = page(base, q='<script>alert(1)</script>')
    assert "<script>alert" not in html and "&lt;script&gt;" in html


def test_catalog_filter_and_paging(site):
    base, node = site
    html = page(base, where="catalog", cat="audiobooks")
    assert "LibriVox" in html or "librivox" in html
    assert "Frankenstein" not in html                    # an EPUB, not an audiobook
    html = page(base, where="catalog", cat="nonsense", page="x")   # bad values fall back
    assert "Newest in the catalog" in html and "Newest on this node" not in html


def test_pager():
    import search_page
    assert search_page.pager("q", "catalog", "", 1, 50) == ""
    html = search_page.pager("war & peace", "catalog", "books", 2, 120)
    assert "Page 2 of 3" in html
    assert 'href="/search?q=war+%26+peace&amp;where=catalog&amp;cat=books&amp;page=1"' in html
    assert "page=3" in html


def test_reader_and_gateway_follow_the_host(site, monkeypatch):
    base, node = site
    status, _, body = get(base + "/search?q=wikibooks", headers={"Host": "pharos.lan:9090"})
    assert "http://pharos.lan:8081/content/" in body.decode()
    node.settings.reader_url = "https://reader.example"
    assert "https://reader.example/content/" in page(base, q="wikibooks")


def test_reader_on_another_port_of_the_host(site):
    base, node = site
    node.settings.reader_port = 9191                 # homelab templates publish it there
    status, _, body = get(base + "/search?q=wikibooks", headers={"Host": "nas.local:9190"})
    assert "http://nas.local:9191/content/" in body.decode()


# ------------------------------------------------------------ serving files
def test_serves_a_book(site):
    base, _ = site
    status, headers, body = get(base + "/books/pg84-images-3.epub")
    assert status == 200 and body == EPUB
    assert headers["Content-Type"] == "application/epub+zip"
    assert headers["Content-Disposition"].startswith("inline")
    status, headers, _ = get(base + "/books/pg84-images-3.epub?download=1")
    assert headers["Content-Disposition"].startswith("attachment")


def test_range_requests(site):
    base, _ = site
    status, headers, body = get(base + "/books/pg84-images-3.epub", {"Range": "bytes=0-3"})
    assert status == 206 and body == b"PK\x03\x04"
    assert headers["Content-Range"] == f"bytes 0-3/{len(EPUB)}"
    status, _, body = get(base + "/books/pg84-images-3.epub", {"Range": "bytes=-10"})
    assert status == 206 and body == EPUB[-10:]
    status, _, _ = get(base + "/books/pg84-images-3.epub", {"Range": f"bytes={len(EPUB)}-"})
    assert status == 416


def test_folder_listing_and_redirect(site):
    base, _ = site
    status, headers, body = get(base + "/books/adventures_sherlock_holmes_librivox/")
    html = body.decode()
    assert status == 200 and "adventuressherlockholmes_01_doyle.mp3" in html
    assert "<script>alert" not in html
    req = urllib.request.Request(base + "/books/adventures_sherlock_holmes_librivox")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with pytest.raises(urllib.error.HTTPError) as err:
        opener.open(req, timeout=10)
    assert err.value.code == 301
    assert err.value.headers["Location"] == "/books/adventures_sherlock_holmes_librivox/"


def test_html_from_a_torrent_is_sandboxed(site):
    base, _ = site
    status, headers, _ = get(base + "/books/adventures_sherlock_holmes_librivox/page.html")
    assert status == 200 and headers["Content-Security-Policy"] == "sandbox"
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_nothing_outside_the_library_is_served(site):
    base, _ = site
    for path in ("/books/../secret.txt", "/books/%2e%2e/secret.txt", "/books/..%2fsecret.txt",
                 "/books/.hidden.epub", "/books/something.torrent", "/books/nope.epub"):
        status, _, body = get(base + path)
        assert status == 404, path
        assert b"outside the library" not in body


def test_license_labels():
    import search_page
    assert search_page.license_label("http://creativecommons.org/publicdomain/mark/1.0/") == "Public domain"
    assert search_page.license_label("https://creativecommons.org/licenses/by-nc-sa/4.0/") == "CC BY-NC-SA 4.0"
    assert search_page.license_label("http://creativecommons.org/publicdomain/zero/1.0/") == "CC0"
    assert search_page.license_label("Public domain in the USA") == "Public domain in the USA"
