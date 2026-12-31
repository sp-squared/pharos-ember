"""The controller counts every finished item, not only Kiwix ZIMs."""
import json

import app
import kiwix_library


def test_count_items_matches_the_search_page_rules(tmp_path):
    root = tmp_path / "complete"
    kit = root / "alexandria-seed-v1"
    (kit / "about").mkdir(parents=True)
    (kit / "01-meditations.epub").write_bytes(b"PK")
    (kit / "about" / "catalog.json").write_text(json.dumps({"works": [
        {"file": "01-meditations.epub"}, {"file": "02-not-fetched-yet.epub"}, {"title": "no file"}]}))
    (root / "pg84-images-3.epub").write_bytes(b"PK")
    (root / "wikibooks_en_all_maxi.zim").write_bytes(b"ZIM\x04" + b"\0" * 40)
    ia = root / "bessieamongthemo44445gut"
    ia.mkdir()
    (ia / "44445-8.txt").write_text("text")
    for skipped in ("library.xml", ".hidden.epub", "x.torrent", "y.epub.part", "z.ipfs.json"):
        (root / skipped).write_text("x")
    # kit + 1 fetched work, the EPUB, the ZIM and the IA folder
    assert kiwix_library.count_items(str(root)) == 5


def test_count_items_survives_a_missing_folder_and_a_bad_kit(tmp_path):
    assert kiwix_library.count_items(str(tmp_path / "nope")) == 0
    kit = tmp_path / "kit"
    (kit / "about").mkdir(parents=True)
    (kit / "about" / "catalog.json").write_text("{not json")
    assert kiwix_library.count_items(str(tmp_path)) == 1


def test_refresh_counts_only_real_zims(tmp_path):
    root = tmp_path / "complete"
    root.mkdir()
    (root / "real.zim").write_bytes(b"ZIM\x04" + b"\0" * 40)
    (root / "fake.zim").write_bytes(b"this is not a zim file at all")
    assert kiwix_library.refresh(str(tmp_path / "library.xml"), str(root)) == 1


def test_on_node_wording():
    assert app.on_node(37, 0) == "37 item(s) on the node, 0 of them Kiwix ZIMs in the reader"
    assert app.on_node(3, 1) == "3 item(s) on the node, 1 of them a Kiwix ZIM in the reader"
    assert app.on_node(None, 2) == "2 Kiwix ZIM(s) in the reader"


def test_status_counts_what_is_on_disk_now(tmp_path, monkeypatch, capsys):
    root = tmp_path / "downloads" / "complete"
    root.mkdir(parents=True)
    (root / "pg84-images-3.epub").write_bytes(b"PK")
    (root / "real.zim").write_bytes(b"ZIM\x04" + b"\0" * 40)
    monkeypatch.setenv("DOWNLOADS_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    cfg = app.Config()
    cfg.downloads, cfg.state_dir = str(tmp_path / "downloads"), str(tmp_path / "state")
    app.StateDB(cfg.db_file).set_kv("last_run", {"at": 0, "used": 0, "books": 0})   # an old cycle
    assert app.cli(cfg, ["status"]) == 0
    out = capsys.readouterr().out
    assert "0 Kiwix ZIM(s) in the reader" in out                 # the saved cycle, old format
    assert "now: 2 item(s) on the node, 1 of them a Kiwix ZIM in the reader" in out
