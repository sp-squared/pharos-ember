"""Tests for seedkit.py against a local fake mirror (no internet needed).

    python -m pytest seed-kits/tests -q

The libtorrent check runs only where `import libtorrent` works
(pip install libtorrent).
"""
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import seedkit  # noqa: E402


def fake_epub(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", "<container/>")
        zf.writestr("OEBPS/text.xhtml", text * 200)
    return buf.getvalue()


BIG = os.urandom(3 * 1024 * 1024 + 12345)  # several pieces, uneven tail


@pytest.fixture()
def server():
    files = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = files.get(self.path)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    files["/os/api"] = json.dumps({"books": [
        {"slug": "books/test-book", "pdf_url": base + "/os/test-book.pdf",
         "high_resolution_pdf_url": base + "/os/test-book.pdf"}]}).encode()
    files["/os/test-book.pdf"] = b"%PDF-1.7\n" + BIG
    files["/pgc/15/pg15-images-3.epub"] = fake_epub("meditations ")
    files["/pgc/7/pg7-images-3.epub"] = b"<html>busy, try later</html>"  # not an EPUB
    files["/pgc2/7/pg7-images-3.epub"] = fake_epub("odyssey ")
    files["/pgf/2/1/0/7/21076/21076-pdf.pdf"] = b"%PDF-1.4\neuclid" * 1000
    yield base, files
    srv.shutdown()


@pytest.fixture()
def kitfile(tmp_path):
    kit = json.loads((Path(seedkit.__file__).parent / "alexandria-seed-v1.json").read_text())
    kit["kit"] = "test-seed"
    kit["works"] = [
        {"n": 1, "file": "01-a-meditations.epub", "section": "S1", "title": "Meditations",
         "creator": "Marcus Aurelius", "edition": "Long", "source": {"type": "gutenberg", "id": 15},
         "license": "public-domain-us"},
        {"n": 2, "file": "02-b-elements.pdf", "section": "S1", "title": "Elements", "creator": "Euclid",
         "edition": "Casey", "source": {"type": "gutenberg-file", "id": 21076, "name": "21076-pdf.pdf"},
         "license": "public-domain-us"},
        {"n": 3, "file": "03-c-openstax-test.pdf", "section": "S2", "title": "Test Book",
         "creator": "OpenStax", "edition": "web", "source": {"type": "openstax", "slug": "test-book"},
         "license": "CC-BY-NC-SA-4.0"},
        {"n": 4, "file": "04-d-odyssey.epub", "section": "S3", "title": "Odyssey", "creator": "Homer",
         "edition": "Butler", "source": {"type": "gutenberg", "id": 7}, "license": "public-domain-us"},
    ]
    p = tmp_path / "kit.json"
    p.write_text(json.dumps(kit))
    return p


def run_fetch(base, kitfile, out, monkeypatch, extra=()):
    monkeypatch.setattr(seedkit, "PG_MIRRORS", [(base + "/pgc2", base + "/pgf")])
    return seedkit.main(["fetch", "--kit", str(kitfile), "--out", str(out), "--delay", "0",
                         "--pg-mirror", f"{base}/pgc,{base}/pgf", "--openstax-api", base + "/os/api",
                         *extra])


def test_fetch_manifest_verify(server, kitfile, tmp_path, monkeypatch, capsys):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    names = sorted(p.name for p in out.iterdir() if p.is_file())
    assert names == ["01-a-meditations.epub", "02-b-elements.pdf", "03-c-openstax-test.pdf",
                     "04-d-odyssey.epub", "MANIFEST.sha256"]
    # the HTML "busy" page from the first mirror was rejected; the second mirror's EPUB kept
    assert seedkit.check_format(out / "04-d-odyssey.epub") is None
    assert "4 entries checked: all passed" in capsys.readouterr().out
    cat = json.loads((out / "about" / "catalog.json").read_text())
    assert [w["sha256"] for w in cat["works"]] == [
        hashlib.sha256((out / w["file"]).read_bytes()).hexdigest() for w in cat["works"]]
    assert cat["works"][3]["url"].endswith("/pgc2/7/pg7-images-3.epub")
    lic = (out / "about" / "LICENSES.md").read_text()
    assert "Access for free at https://openstax.org/books/test-book/pages/1-introduction" in lic
    assert not list(out.glob(".*.part"))

    # second run downloads nothing and keeps the retrieved dates
    before = (out / "about" / "catalog.json").read_bytes()
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    assert (out / "about" / "catalog.json").read_bytes() == before


@pytest.mark.skipif(not shutil.which("sha256sum") or sys.platform == "win32", reason="needs GNU coreutils")
def test_manifest_matches_shell_pipeline(server, kitfile, tmp_path, monkeypatch):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    ours = (out / "MANIFEST.sha256").read_bytes()
    cmd = ('LC_ALL=C find . -maxdepth 1 -type f ! -name "MANIFEST*" -printf "%f\\n" '
           '| sort | xargs sha256sum')
    theirs = subprocess.run(["bash", "-c", cmd], cwd=out, capture_output=True, check=True).stdout
    assert ours == theirs
    check = subprocess.run(["sha256sum", "-c", "MANIFEST.sha256"], cwd=out, capture_output=True, text=True)
    assert check.returncode == 0 and check.stdout.count(": OK") == 4


def test_verify_catches_changes_and_strays(server, kitfile, tmp_path, monkeypatch, capsys):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    with open(out / "02-b-elements.pdf", "ab") as fh:
        fh.write(b"x")
    (out / "desktop.ini").write_text("[.ShellClassInfo]")
    assert seedkit.main(["verify", "--kit", str(kitfile), "--out", str(out)]) == 1
    text = capsys.readouterr().out
    assert "02-b-elements.pdf: FAILED" in text and "not part of test-seed: desktop.ini" in text


def test_missing_source_fails_cleanly(server, kitfile, tmp_path, monkeypatch, capsys):
    base, files = server
    del files["/pgf/2/1/0/7/21076/21076-pdf.pdf"]
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 1
    assert "02-b-elements.pdf" in capsys.readouterr().out
    assert not (out / "MANIFEST.sha256").exists()


def test_bencode_and_infohash_roundtrip():
    data = seedkit.bencode({"info": {"name": "x", "b": [1, b"\x00"]}, "a": "z"})
    assert data == b"d1:a1:z4:infod1:bli1e1:\x00e4:name1:xee"
    v1, _ = seedkit.infohashes(data)
    assert v1 == hashlib.sha1(b"d1:bli1e1:\x00e4:name1:xe").hexdigest()


def test_torrent_is_deterministic(server, kitfile, tmp_path, monkeypatch):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    kit = seedkit.load_kit(kitfile)
    a = seedkit.make_torrent(out, kit, seedkit.DEFAULT_TRACKERS)
    b = seedkit.make_torrent(out, kit, seedkit.DEFAULT_TRACKERS)
    assert a == b


lt = pytest.importorskip("libtorrent") if os.environ.get("SEEDKIT_LIBTORRENT") else None


@pytest.mark.skipif(lt is None, reason="set SEEDKIT_LIBTORRENT=1 with libtorrent installed")
@pytest.mark.parametrize("piece_len", [16 * 1024, 256 * 1024, 1024 * 1024, 4 * 1024 * 1024])
def test_libtorrent_accepts_and_finds_every_piece(server, kitfile, tmp_path, monkeypatch, piece_len):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    kit = seedkit.load_kit(kitfile)
    data = seedkit.make_torrent(out, kit, [], piece_len=piece_len)
    ti = lt.torrent_info(lt.bdecode(data))
    ih = ti.info_hashes()
    v1, v2 = seedkit.infohashes(data)
    assert ih.has_v1() and ih.has_v2()
    assert str(ih.v1) == v1 and str(ih.v2) == v2
    real = [p for p in (ti.files().file_path(i) for i in range(ti.num_files())) if ".pad" not in p]
    assert sorted(real) == sorted("test-seed/" + f for f in seedkit.kit_files(out, kit))

    ses = lt.session({"enable_dht": False, "enable_lsd": False, "enable_upnp": False,
                      "enable_natpmp": False, "listen_interfaces": "127.0.0.1:0"})
    h = ses.add_torrent({"ti": ti, "save_path": str(tmp_path)})
    deadline = time.time() + 60
    while time.time() < deadline:
        st = h.status()
        if st.state in (lt.torrent_status.seeding, lt.torrent_status.finished):
            break
        time.sleep(0.2)
    st = h.status()
    assert st.progress == 1.0 and st.is_seeding, (st.state, st.progress)

    # a changed byte must fail the check
    ses.remove_torrent(h)
    with open(out / "03-c-openstax-test.pdf", "r+b") as fh:
        fh.seek(1024 * 1024 + 5)
        fh.write(b"\xff")
    h = ses.add_torrent({"ti": lt.torrent_info(lt.bdecode(data)), "save_path": str(tmp_path)})
    time.sleep(3)
    h.force_recheck()
    deadline = time.time() + 30
    while time.time() < deadline and h.status().state in (lt.torrent_status.checking_files,
                                                           lt.torrent_status.checking_resume_data):
        time.sleep(0.2)
    assert h.status().progress < 1.0


# ------------------------------------------------------------------ IPFS

def vector_kit(tmp_path):
    """Files whose CIDs were taken from Kubo 0.43.2's `ipfs add -r --only-hash
    --cid-version=1 --chunker=size-1048576 --max-file-links=1024` (unixfs-v1-2025)."""
    folder = tmp_path / "kit"
    (folder / "about").mkdir(parents=True)
    (folder / "one.pdf").write_bytes(bytes(range(256)) * 1200)                 # one chunk
    (folder / "two.epub").write_bytes((b"pharos-ember " * 300000)[:3670123])   # four chunks
    (folder / "about" / "catalog.json").write_bytes(b'{"kit": "vec"}\n')
    (folder / "MANIFEST.sha256").write_bytes(b"m\n")
    kit = {"kit": "kit", "works": [{"file": "one.pdf"}, {"file": "two.epub"}]}
    return folder, kit


def test_ipfs_cids_match_kubo(tmp_path):
    folder, kit = vector_kit(tmp_path)
    assert seedkit.ipfs_tree(folder, kit) == {
        "": "bafybeialmw5yvq3nafq3iz2r3pmvzfgfr43xwmh3z6mbnx2hoc6qlqcjym",
        "about": "bafybeiax5zxrq4s6hznf6fmuvzzmnpbksgda5ptcaxqj6wdbwytha3u2cu",
        "about/catalog.json": "bafkreidrzze5si4mkdvtpylcnwqh76giyt5k3txleaesafe4thlyo5tjo4",
        "one.pdf": "bafkreifh3cebkiolwhsklsuwagmmped3ivrfwootu6ugg2h4rnhmvuaqcq",
        "two.epub": "bafybeigcltpu7ad63onrlig627mtct4im24hthuhrq37zmjjxx336d63pa",
        "MANIFEST.sha256": cid_of(b"m\n"),
    }


def cid_of(data: bytes) -> str:
    return seedkit.cid_text(seedkit._cid(seedkit._RAW, data))


def test_ipfs_deep_trees_match_kubo(tmp_path, monkeypatch):
    # 1 KiB chunks and 4 links a node give trees up to six levels deep
    # (Kubo: --chunker=size-1024 --max-file-links=4)
    monkeypatch.setattr(seedkit, "IPFS_CHUNK", 1024)
    monkeypatch.setattr(seedkit, "IPFS_MAX_LINKS", 4)
    folder, kit = vector_kit(tmp_path)
    cids = seedkit.ipfs_tree(folder, kit)
    assert cids["one.pdf"] == "bafybeic6mkkkayoov2veplhworwoxwx33lwn3qobdweev2zxxjggkruk6i"
    assert cids["two.epub"] == "bafybeibppmbk4wwy2rhtufmrcngale4s5urvlbmuu5szeimhwtrnkndcva"
    assert cids[""] == "bafybeibp4wk7apxcxe7uvoau6gq2egx32etq5x3prgag4zhctpuypdionu"


def test_catalog_lists_each_works_cid(server, kitfile, tmp_path, monkeypatch):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    cat = json.loads((out / "about" / "catalog.json").read_text())
    kit = seedkit.load_kit(kitfile)
    tree = seedkit.ipfs_tree(out, kit)
    assert [w["ipfs"] for w in cat["works"]] == [tree[w["file"]] for w in cat["works"]]
    assert cat["ipfs"]["profile"] == "unixfs-v1-2025"


def test_ipfs_without_kubo_explains(server, kitfile, tmp_path, monkeypatch, capsys):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    rc = seedkit.main(["ipfs", "--kit", str(kitfile), "--out", str(out), "--ipfs-copy",
                       "--ipfs-api", "http://127.0.0.1:9"])
    assert rc == 1
    assert "docker compose up -d ipfs" in capsys.readouterr().out


KUBO = os.environ.get("SEEDKIT_KUBO")  # e.g. http://127.0.0.1:5001


@pytest.mark.skipif(not KUBO, reason="set SEEDKIT_KUBO to a running Kubo's API")
def test_kubo_pins_the_kit_with_the_same_cids(server, kitfile, tmp_path, monkeypatch):
    base, _ = server
    out = tmp_path / "test-seed"
    assert run_fetch(base, kitfile, out, monkeypatch) == 0
    assert seedkit.main(["ipfs", "--kit", str(kitfile), "--out", str(out), "--ipfs-copy",
                         "--ipfs-api", KUBO]) == 0
    side = json.loads((tmp_path / "test-seed.ipfs.json").read_text())
    kubo = seedkit.Kubo(KUBO)
    pins = kubo.call("pin/ls", [side["cid"]], {"type": "recursive"})
    assert side["cid"] in pins[0]["Keys"]
    stat = kubo.call("files/stat", ["/pharos-ember/test-seed"])
    assert stat[0]["Hash"] == side["cid"]
    # a second run replaces the Files entry without error
    assert seedkit.main(["ipfs", "--kit", str(kitfile), "--out", str(out), "--ipfs-copy",
                         "--ipfs-api", KUBO]) == 0
