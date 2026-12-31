import os
import xml.etree.ElementTree as ET

import pytest

import kiwix_library

libzim = pytest.importorskip("libzim")
from libzim.writer import Creator, Hint, Item, StringProvider  # noqa: E402


class Page(Item):
    def __init__(self, path, title, html):
        super().__init__()
        self.p, self.t, self.h = path, title, html

    def get_path(self):
        return self.p

    def get_title(self):
        return self.t

    def get_mimetype(self):
        return "text/html"

    def get_contentprovider(self):
        return StringProvider(self.h)

    def get_hints(self):
        return {Hint.FRONT_ARTICLE: True}


def make_zim(path, title="Test Book", name="test_en_all"):
    with Creator(str(path)).config_indexing(False, "eng") as c:
        c.set_mainpath("home")
        c.add_item(Page("home", "Home", f"<html><body><h1>{title}</h1></body></html>"))
        for key, val in {"Title": title, "Name": name, "Language": "eng", "Description": "A test ZIM",
                         "Creator": "Test", "Publisher": "Test", "Date": "2026-12-29"}.items():
            c.add_metadata(key, val)


def test_library_lists_finished_zims(tmp_path):
    complete = tmp_path / "complete" / "sub"
    complete.mkdir(parents=True)
    make_zim(complete / "book.zim")
    (tmp_path / "complete" / "notes.txt").write_text("x")
    (tmp_path / "complete" / "fake.zim").write_bytes(b"not a zim at all, really not" * 3)
    lib = tmp_path / "library.xml"
    assert kiwix_library.refresh(str(lib), str(tmp_path / "complete")) == 1   # fake.zim not counted
    books = ET.parse(lib).getroot().findall("book")
    assert len(books) == 1                                  # fake.zim skipped
    b = books[0].attrib
    assert b["path"] == os.path.join("complete", "sub", "book.zim")
    assert b["id"] == str(libzim.Archive(str(complete / "book.zim")).uuid)
    assert b["title"] == "Test Book" and b["language"] == "eng" and b["name"] == "test_en_all"


def test_write_only_when_changed(tmp_path):
    lib = tmp_path / "library.xml"
    assert kiwix_library.write_if_changed(str(lib), "a") is True
    assert kiwix_library.write_if_changed(str(lib), "a") is False
