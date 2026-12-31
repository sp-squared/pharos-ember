"""Reading an EPUB on this node in the browser (epub_reader.py, /read and /epub)."""
import io
import zipfile

import pytest

import epub_reader
import search_page
from test_search import get, lib_dir, page, site  # noqa: F401  (fixtures)

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
       b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00"
       b"\x00\x00IEND\xaeB`\x82")


def xhtml(title, body):
    return (f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml">'
            f'<head><title>{title}</title><link rel="stylesheet" href="../css/book.css"/></head>'
            f'<body>{body}</body></html>')


def make_epub(version=2, nav_labels=True):
    """A small book laid out the way Project Gutenberg's EPUBs are."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" '
                   'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                   '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                   '</rootfiles></container>')
        nav_item = ('<item id="nav" href="text/nav.xhtml" media-type="application/xhtml+xml" '
                    'properties="nav"/>' if version == 3 else "")
        z.writestr("OEBPS/content.opf", f"""<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="{version}.0" unique-identifier="id">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
  <dc:title>Frankenstein; Or, The Modern Prometheus</dc:title>
  <dc:creator>Mary Wollstonecraft Shelley</dc:creator><dc:identifier id="id">x</dc:identifier>
 </metadata>
 <manifest>
  <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>{nav_item}
  <item id="c0" href="text/cover.xhtml" media-type="application/xhtml+xml"/>
  <item id="c1" href="text/letter%201.xhtml" media-type="application/xhtml+xml"/>
  <item id="c2" href="text/chapter1.xhtml" media-type="application/xhtml+xml"/>
  <item id="gone" href="text/missing.xhtml" media-type="application/xhtml+xml"/>
  <item id="evil" href="../../etc/passwd" media-type="application/xhtml+xml"/>
  <item id="css" href="css/book.css" media-type="text/css"/>
  <item id="img" href="images/cover.png" media-type="image/png"/>
 </manifest>
 <spine toc="ncx">
  <itemref idref="c0"/><itemref idref="c1"/><itemref idref="c2"/><itemref idref="gone"/>
  <itemref idref="evil"/><itemref idref="c1"/><itemref idref="nobody"/>
 </spine>
</package>""")
        z.writestr("OEBPS/toc.ncx", """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><navMap>
 <navPoint id="n1"><navLabel><text>Letter 1</text></navLabel><content src="text/letter%201.xhtml#start"/></navPoint>
 <navPoint id="n2"><navLabel><text>Chapter 1</text></navLabel><content src="text/chapter1.xhtml"/>
  <navPoint id="n3"><navLabel><text>Chapter 1, part 2</text></navLabel><content src="text/chapter1.xhtml#p2"/></navPoint>
 </navPoint>
</navMap></ncx>""")
        if version == 3:
            label = "Chapter One" if nav_labels else ""
            z.writestr("OEBPS/text/nav.xhtml",
                       '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" '
                       'xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                       '<nav epub:type="landmarks"><ol><li><a href="cover.xhtml">Cover landmark</a></li></ol></nav>'
                       f'<nav epub:type="toc"><ol><li><a href="chapter1.xhtml">{label}</a></li></ol></nav>'
                       '</body></html>')
        z.writestr("OEBPS/text/cover.xhtml", xhtml("Cover", '<img src="../images/cover.png" alt="cover"/>'))
        z.writestr("OEBPS/text/letter 1.xhtml", xhtml("Letter 1", "<p>You will rejoice to hear</p>"))
        z.writestr("OEBPS/text/chapter1.xhtml",
                   xhtml("Chapter 1", '<p>I am by birth a Genevese</p><script>parent.x=1</script>'))
        z.writestr("OEBPS/css/book.css", "body{font-family:serif}")
        z.writestr("OEBPS/images/cover.png", PNG)
    return buf.getvalue()


@pytest.fixture
def books(lib_dir):
    (lib_dir / "pg84-images-3.epub").write_bytes(make_epub(2))
    (lib_dir / "pg84-epub3.epub").write_bytes(make_epub(3))
    (lib_dir / "broken.epub").write_bytes(b"PK\x03\x04 not really a zip")
    return lib_dir


# ------------------------------------------------------------ parsing
def test_parse_reading_order_and_labels(books):
    book = epub_reader.parse(str(books / "pg84-images-3.epub"))
    assert book.title == "Frankenstein; Or, The Modern Prometheus"
    assert book.author == "Mary Wollstonecraft Shelley"
    # missing pages, pages outside the book, unknown ids and repeats are left out
    assert book.spine == ["OEBPS/text/cover.xhtml", "OEBPS/text/letter 1.xhtml",
                          "OEBPS/text/chapter1.xhtml"]
    assert [book.label(i) for i in range(3)] == ["Part 1", "Letter 1", "Chapter 1"]


def test_epub3_nav_labels_win_over_the_ncx(books):
    book = epub_reader.parse(str(books / "pg84-epub3.epub"))
    assert book.label(2) == "Chapter One"
    assert book.label(0) == "Part 1"                     # landmarks aren't the table of contents


def test_not_an_epub(books, tmp_path):
    with pytest.raises(epub_reader.EpubError):
        epub_reader.parse(str(books / "broken.epub"))
    empty = tmp_path / "empty.epub"
    with zipfile.ZipFile(empty, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
    with pytest.raises(epub_reader.EpubError, match="container.xml is missing"):
        epub_reader.parse(str(empty))


def test_entities_are_refused(tmp_path):
    bomb = tmp_path / "bomb.epub"
    with zipfile.ZipFile(bomb, "w") as z:
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaaaaaaaa">'
                   '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><container>&b;</container>')
    with pytest.raises(epub_reader.EpubError):
        epub_reader.parse(str(bomb))


def test_a_huge_file_inside_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(epub_reader, "MAX_MEMBER_BYTES", 1000)
    path = tmp_path / "big.epub"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("OEBPS/big.xhtml", "a" * 100_000)      # compresses to almost nothing
    with pytest.raises(epub_reader.EpubError, match="too large"):
        epub_reader.member(str(path), "OEBPS/big.xhtml")


def test_join_stays_inside_the_book():
    assert epub_reader.join("OEBPS/text", "../images/a.png") == "OEBPS/images/a.png"
    assert epub_reader.join("OEBPS", "text/letter%201.xhtml#x") == "OEBPS/text/letter 1.xhtml"
    for bad in ("../../etc/passwd", "/etc/passwd", "", "#only-a-fragment"):
        assert epub_reader.join("OEBPS", bad) is None


def test_cache_rereads_a_changed_file(books):
    cache = epub_reader.Cache()
    path = str(books / "pg84-images-3.epub")
    first = cache.get(path)
    assert cache.get(path) is first
    (books / "pg84-images-3.epub").write_bytes(make_epub(3))
    assert cache.get(path) is not first


# ------------------------------------------------------------ over HTTP
def test_search_page_links_epubs_to_the_reader(site, books):
    base, node = site
    node.library.scan()
    html = page(base, q="frankenstein", where="node")
    assert 'href="/read/pg84-images-3.epub"' in html and ">Read<" in html
    html = page(base, q="euclid", where="node")
    assert 'href="/read/alexandria-seed-v1/08-euclid-elements.epub"' in html
    assert 'href="/books/alexandria-seed-v1/08-euclid-elements.epub?download=1"' in html


def test_folder_listing_links_epubs_to_the_reader(site, books):
    base, _ = site
    status, _, body = get(base + "/books/alexandria-seed-v1/")
    assert status == 200
    assert 'href="/read/alexandria-seed-v1/08-euclid-elements.epub"' in body.decode()


def test_contents_page(site, books):
    base, _ = site
    status, headers, body = get(base + "/read/pg84-images-3.epub")
    html = body.decode()
    assert status == 200 and "frame-src 'self'" in headers["Content-Security-Policy"]
    assert "Frankenstein; Or, The Modern Prometheus" in html and "Mary Wollstonecraft Shelley" in html
    assert 'href="/read/pg84-images-3.epub?ch=1">Letter 1</a>' in html
    assert 'href="/read/pg84-images-3.epub?ch=0">Start reading' in html
    assert "<iframe" not in html


def test_chapter_page_frames_the_book_sandboxed(site, books):
    base, _ = site
    _, _, body = get(base + "/read/pg84-images-3.epub?ch=1")
    html = body.decode()
    assert '<iframe class="page" sandbox title="Letter 1" ' \
           'src="/epub/pg84-images-3.epub/OEBPS/text/letter%201.xhtml">' in html
    assert 'href="/read/pg84-images-3.epub?ch=0">← Previous' in html
    assert 'href="/read/pg84-images-3.epub?ch=2">Next →' in html
    _, _, body = get(base + "/read/pg84-images-3.epub?ch=2")
    assert "Next →" not in body.decode()
    _, _, body = get(base + "/read/pg84-images-3.epub?ch=99")          # out of range: contents
    assert "<iframe" not in body.decode()


def test_serves_files_from_inside_the_book(site, books):
    base, _ = site
    status, headers, body = get(base + "/epub/pg84-images-3.epub/OEBPS/text/chapter1.xhtml")
    assert status == 200 and b"I am by birth a Genevese" in body
    assert headers["Content-Type"] == "application/xhtml+xml"
    csp = headers["Content-Security-Policy"]
    assert csp.startswith("sandbox;") and "script-src" not in csp and "default-src 'none'" in csp
    assert headers["X-Content-Type-Options"] == "nosniff"
    status, headers, body = get(base + "/epub/pg84-images-3.epub/OEBPS/images/cover.png")
    assert status == 200 and body == PNG and headers["Content-Type"] == "image/png"
    status, _, _ = get(base + "/epub/pg84-images-3.epub/OEBPS/text/letter%201.xhtml")
    assert status == 200


def test_nothing_outside_a_book_is_served(site, books):
    base, _ = site
    for path in ("/epub/pg84-images-3.epub/../../secret.txt",
                 "/epub/pg84-images-3.epub/%2e%2e/%2e%2e/secret.txt",
                 "/epub/pg84-images-3.epub/OEBPS/nope.xhtml",
                 "/epub/../secret.txt/x", "/epub/nope.epub/OEBPS/content.opf",
                 "/epub/.hidden.epub/META-INF/container.xml",
                 "/read/../secret.txt", "/read/notes-on%20%3Cweird%3E%20%26%20stuff.txt",
                 "/read/adventures_sherlock_holmes_librivox", "/read/nope.epub"):
        status, _, body = get(base + path)
        assert status == 404, path
        assert b"outside the library" not in body


def test_a_broken_epub_gets_a_download_link(site, books):
    base, _ = site
    status, _, body = get(base + "/read/broken.epub")
    html = body.decode()
    assert status == 200 and "can't be opened in the browser" in html
    assert 'href="/books/broken.epub?download=1"' in html


def test_reader_escapes_book_metadata(books):
    book = epub_reader.Book(title='<script>x</script>', author='"a"', spine=["a.xhtml"],
                            labels={"a.xhtml": "<b>"})
    html = search_page.render_reader("x.epub", book, 0).decode()
    assert "<script>x" not in html and "&lt;script&gt;" in html and "&lt;b&gt;" in html


def test_member_csp_names_this_host_only_when_it_is_a_plain_host():
    import app
    assert "http://127.0.0.1:9090 https://127.0.0.1:9090" in app.epub_member_csp("127.0.0.1:9090")
    assert "http://[::1]:9090" in app.epub_member_csp("[::1]:9090")
    for bad in ("evil.com; script-src *", "a b", "x'y", ""):
        csp = app.epub_member_csp(bad)
        assert "img-src 'self' data:" in csp and "script-src" not in csp


def test_a_member_name_is_decoded_once(site, tmp_path, lib_dir):
    base, _ = site
    path = lib_dir / "odd.epub"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("OEBPS/100%.xhtml", xhtml("x", "<p>one hundred percent</p>"))
    status, _, body = get(base + "/epub/odd.epub/OEBPS/100%25.xhtml")
    assert status == 200 and b"one hundred percent" in body
    status, _, _ = get(base + "/epub/odd.epub/%252e%252e/%252e%252e/secret.txt")
    assert status == 404
