"""Library hashing (libhash.py): the .torrent reader, the v2 Merkle root, and
hashing library/complete into Parquet with a state file."""
import hashlib
import importlib.util
import io
import os
import tarfile
import threading
import time
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("pyarrow")

import libhash  # noqa: E402
from torrentmeta import bencode  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
KiB = 1024


def _seedkit():
    """seed-kits/seedkit.py: its v2 torrents are checked against libtorrent in
    the seed-kits suite, so its pieces roots are the reference here."""
    spec = importlib.util.spec_from_file_location("seedkit_ref", ROOT / "seed-kits" / "seedkit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


seedkit = _seedkit()


def data_of(n: int, seed: int = 1) -> bytes:
    out, block = bytearray(), hashlib.sha256(b"%d" % seed).digest()
    while len(out) < n:
        block = hashlib.sha256(block).digest()
        out += block
    return bytes(out[:n])


# ------------------------------------------------------------ Merkle root
SIZES = [1, 100, 16 * KiB - 1, 16 * KiB, 16 * KiB + 1, 32 * KiB, 48 * KiB + 7,
         64 * KiB, 80 * KiB, 1024 * KiB + 3, 5 * 16 * KiB]


@pytest.mark.parametrize("size", SIZES)
def test_merkle_root_equals_seedkits_pieces_root(tmp_path, size):
    f = tmp_path / "f.bin"
    f.write_bytes(data_of(size, size))
    want, _ = seedkit.v2_file_hashes(f, 16 * KiB)
    m = libhash.MerkleRoot()
    m.update(f.read_bytes())
    assert m.digest() == want


def test_merkle_root_is_the_same_however_the_bytes_arrive():
    data = data_of(300 * KiB + 11)
    whole = libhash.MerkleRoot()
    whole.update(data)
    for step in (1, 7, 1000, 16 * KiB - 3, 16 * KiB, 70_000):
        m = libhash.MerkleRoot()
        for i in range(0, len(data), step):
            m.update(data[i:i + step])
        assert m.digest() == whole.digest(), step


def test_root_is_plain_sha256_only_up_to_16_kib():
    for n in (1, 5000, 16 * KiB):
        m = libhash.MerkleRoot()
        m.update(data_of(n))
        assert m.hexdigest() == hashlib.sha256(data_of(n)).hexdigest()
    m = libhash.MerkleRoot()
    m.update(data_of(16 * KiB + 1))
    assert m.hexdigest() != hashlib.sha256(data_of(16 * KiB + 1)).hexdigest()
    assert libhash.MerkleRoot().digest() is None          # empty file: no root


# ------------------------------------------------------------ .torrent reader
def make_kit(folder: Path, files: dict[str, bytes], name="kit"):
    folder.mkdir(parents=True)
    for rel, data in files.items():
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (folder / "MANIFEST.sha256").write_bytes(b"m\n")
    return {"kit": name, "title": "Test kit", "works": [{"file": f} for f in files]}


def test_reads_a_hybrid_torrent(tmp_path):
    files = {"small.txt": data_of(900), "book.epub": data_of(700 * KiB, 2),
             "sub/exact.pdf": data_of(16 * KiB, 3)}
    kit = make_kit(tmp_path / "kit", files)
    data = seedkit.make_torrent(tmp_path / "kit", kit, [], piece_len=256 * KiB)
    rows = {r["path"]: r for r in libhash.torrent_files(data, "complete/kit.torrent")}
    v1, v2 = seedkit.infohashes(data)
    assert set(rows) == {"kit/small.txt", "kit/book.epub", "kit/sub/exact.pdf",
                         "kit/MANIFEST.sha256"}                 # no .pad files
    for path, r in rows.items():
        assert (r["infohash_v1"], r["infohash_v2"], r["version"]) == (v1, v2, "hybrid")
        raw = (tmp_path / path).read_bytes()
        assert r["size"] == len(raw)
        assert r["merkle_root"] == seedkit.v2_file_hashes(tmp_path / path, 256 * KiB)[0].hex()
    # the root is the SHA-256 only for files of one 16 KiB block
    assert rows["kit/small.txt"]["sha256"] == hashlib.sha256(files["small.txt"]).hexdigest()
    assert rows["kit/sub/exact.pdf"]["sha256"] == hashlib.sha256(files["sub/exact.pdf"]).hexdigest()
    assert rows["kit/book.epub"]["sha256"] is None
    assert rows["kit/book.epub"]["merkle_root"] != hashlib.sha256(files["book.epub"]).hexdigest()


def test_small_files_under_the_piece_length_are_not_all_exact(tmp_path):
    # the old rule (length <= piece length) would call this 200 KiB file exact
    kit = make_kit(tmp_path / "kit", {"a.epub": data_of(200 * KiB)})
    data = seedkit.make_torrent(tmp_path / "kit", kit, [], piece_len=4 * 1024 * KiB)
    [row] = [r for r in libhash.torrent_files(data) if r["path"] == "kit/a.epub"]
    assert row["merkle_root"] and row["sha256"] is None


def test_reads_v2_only_and_v1_torrents():
    root = hashlib.sha256(b"x").digest()
    single_v2 = bencode({"info": {"name": "one.zim", "piece length": 16384, "meta version": 2,
                                  "file tree": {"one.zim": {"": {"length": 1,
                                                                 "pieces root": root}}}}})
    [r] = libhash.torrent_files(single_v2)
    assert r["path"] == "one.zim" and r["version"] == "v2" and r["infohash_v1"] is None
    assert r["sha256"] == root.hex()

    multi_v1 = bencode({"info": {"name": "item", "piece length": 16384, "pieces": b"\0" * 20,
                                 "files": [{"path": ["a.pdf"], "length": 10},
                                           {"path": [".pad", "16374"], "length": 16374, "attr": "p"},
                                           {"path": ["d", "b.xml"], "length": 5}]}})
    rows = libhash.torrent_files(multi_v1)
    assert [r["path"] for r in rows] == ["item/a.pdf", "item/d/b.xml"]
    assert all(r["version"] == "v1" and r["merkle_root"] is None for r in rows)

    empty = bencode({"info": {"name": "e", "piece length": 16384, "meta version": 2,
                              "file tree": {"e": {"": {"length": 0}}}}})
    [r] = libhash.torrent_files(empty)
    assert r["size"] == 0 and r["merkle_root"] is None and r["sha256"] is None


# ------------------------------------------------------------ hashing files
def test_zip_and_tar_members_are_hashed_without_extracting(tmp_path):
    a, b = data_of(50 * KiB, 4), data_of(3 * KiB, 5)
    zpath = tmp_path / "x.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.pdf", a)
        zf.writestr("dir/b.txt", b)
    outer, members, err = libhash.hash_file(str(zpath))
    assert err is None
    assert outer["sha256"] == hashlib.sha256(zpath.read_bytes()).hexdigest()
    assert {m["inner_path"]: m["sha256"] for m in members} == {
        "a.pdf": hashlib.sha256(a).hexdigest(), "dir/b.txt": hashlib.sha256(b).hexdigest()}
    assert all(m["merkle_root"] is None for m in members)

    for mode, ext in (("w", ".tar"), ("w:gz", ".tar.gz"), ("w:xz", ".tar.xz")):
        tpath = tmp_path / f"x{ext}"
        with tarfile.open(tpath, mode) as tar:
            for name, data in (("a.pdf", a), ("b.txt", b)):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        outer, members, err = libhash.hash_file(str(tpath))
        raw = tpath.read_bytes()
        assert err is None
        # one pass: the archive's own hashes come from the same read
        assert outer["sha256"] == hashlib.sha256(raw).hexdigest()
        assert outer["md5"] == hashlib.md5(raw).hexdigest()
        assert outer["size"] == len(raw)
        ref = libhash.MerkleRoot()
        ref.update(raw)
        assert outer["merkle_root"] == ref.hexdigest()
        assert [(m["inner_path"], m["md5"]) for m in members] == [
            ("a.pdf", hashlib.md5(a).hexdigest()), ("b.txt", hashlib.md5(b).hexdigest())]


def test_epub_is_hashed_whole_and_a_broken_archive_still_gets_its_hashes(tmp_path):
    epub = tmp_path / "book.epub"
    with zipfile.ZipFile(epub, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
    outer, members, err = libhash.hash_file(str(epub))
    assert members == [] and err is None

    bad = tmp_path / "bad.tar.gz"
    bad.write_bytes(b"not a tar at all" * 1000)
    outer, members, err = libhash.hash_file(str(bad))
    assert members == [] and err.startswith("could not read the archive")
    assert outer["sha256"] == hashlib.sha256(bad.read_bytes()).hexdigest()


# ------------------------------------------------------------ passes
class Clock:
    def __init__(self):
        self.t = 2_000_000_000.0

    def __call__(self):
        return self.t


def library(tmp_path):
    complete = tmp_path / "library" / "complete"
    complete.mkdir(parents=True)
    return complete, tmp_path / "library" / "hashes"


def old(path: Path, t=1_000_000_000):
    os.utime(path, (t, t))


def rows_by_path(out: Path):
    return {(r["path"], r["inner_path"]): r
            for r in libhash.read_table(str(out / libhash.LIBRARY_TABLE))}


def test_pass_hashes_once_then_only_what_changed(tmp_path):
    complete, out = library(tmp_path)
    (complete / "wiki.zim").write_bytes(data_of(40 * KiB, 6))
    kit = make_kit(complete / "kit", {"a.epub": data_of(20 * KiB, 7)})
    for p in complete.rglob("*"):
        if p.is_file():
            old(p)
    (complete / "kit.torrent").write_bytes(seedkit.make_torrent(complete / "kit", kit, []))
    (complete / "library.xml").write_text("<library/>")
    (complete / "kit.ipfs.json").write_text("{}")
    clock = Clock()
    h = libhash.LibraryHasher(str(complete), str(out), [("complete", str(complete), None)],
                              now=clock)
    s = h.run()
    assert s["hashed"] == 3 and s["torrents_read"] == 1 and not s["waiting"]
    rows = rows_by_path(out)
    assert set(rows) == {("wiki.zim", None), ("kit/a.epub", None), ("kit/MANIFEST.sha256", None)}
    zim = rows[("wiki.zim", None)]
    assert zim["item"] == "wiki.zim" and zim["size"] == 40 * KiB
    assert zim["sha256"] == hashlib.sha256(data_of(40 * KiB, 6)).hexdigest()
    assert rows[("kit/a.epub", None)]["item"] == "kit"
    assert not (out / libhash.LOCK_NAME).exists()

    # the library file joins the torrent's v2 entry on path and root
    summary = libhash.summarize(str(out))
    assert summary["match"] == 2 and summary["differ"] == 0 and summary["files"] == 3

    # nothing changed: nothing hashed
    assert h.run()["hashed"] == 0
    # one file changed, one removed, one new but still settling
    (complete / "kit" / "a.epub").write_bytes(data_of(20 * KiB, 8))
    old(complete / "kit" / "a.epub", 1_000_000_500)
    (complete / "wiki.zim").unlink()
    (complete / "new.pdf").write_bytes(b"pdf")
    os.utime(complete / "new.pdf", (clock.t - 10, clock.t - 10))
    s = h.run()
    assert (s["hashed"], s["removed"], s["waiting"]) == (1, 1, 1)
    rows = rows_by_path(out)
    assert ("wiki.zim", None) not in rows and ("new.pdf", None) not in rows
    assert rows[("kit/a.epub", None)]["sha256"] == hashlib.sha256(data_of(20 * KiB, 8)).hexdigest()
    assert libhash.summarize(str(out))["differ"] == 1        # no longer what the torrent says
    clock.t += 200
    assert h.run()["hashed"] == 1
    assert ("new.pdf", None) in rows_by_path(out)


def test_deleting_the_table_hashes_everything_again(tmp_path):
    complete, out = library(tmp_path)
    (complete / "a.pdf").write_bytes(b"a")
    old(complete / "a.pdf")
    h = libhash.LibraryHasher(str(complete), str(out), now=Clock())
    assert h.run()["hashed"] == 1
    (out / libhash.LIBRARY_TABLE).unlink()
    assert h.run()["hashed"] == 1


def test_archives_in_the_library_get_a_row_per_member(tmp_path):
    complete, out = library(tmp_path)
    with zipfile.ZipFile(complete / "set.zip", "w") as zf:
        zf.writestr("one.txt", "one")
        zf.writestr("two.txt", "two")
    old(complete / "set.zip")
    libhash.LibraryHasher(str(complete), str(out), now=Clock()).run()
    rows = rows_by_path(out)
    assert set(rows) == {("set.zip", None), ("set.zip", "one.txt"), ("set.zip", "two.txt")}
    assert rows[("set.zip", "two.txt")]["sha256"] == hashlib.sha256(b"two").hexdigest()
    assert rows[("set.zip", "one.txt")]["item"] == "set.zip"
    s = libhash.summarize(str(out))
    assert s["files"] == 1 and s["inner_files"] == 2


def test_cache_torrents_only_for_torrents_in_qbittorrent(tmp_path):
    complete, out = library(tmp_path)
    cache = tmp_path / "state" / "torrents"
    cache.mkdir(parents=True)

    def tor(name):
        return bencode({"info": {"name": name, "length": 5, "piece length": 16384,
                                 "pieces": hashlib.sha1(name.encode()).digest()}})
    (cache / ("a" * 40 + ".torrent")).write_bytes(tor("here.zim"))
    (cache / ("b" * 40 + ".torrent")).write_bytes(tor("only-a-candidate.zim"))
    (cache / ("c" * 40 + ".torrent")).write_bytes(b"not bencode")
    h = libhash.LibraryHasher(str(complete), str(out),
                              [("cache", str(cache), {"a" * 40, "c" * 40})], now=Clock())
    s = h.run()
    names = {r["name"] for r in libhash.read_table(str(out / libhash.TORRENT_TABLE))}
    assert names == {"here.zim"} and s["torrents_read"] == 1


def test_in_client_reads_the_controllers_database(tmp_path):
    from statedb import StateDB
    db = StateDB(str(tmp_path / "alexandria.db"))
    db.set_status("a" * 40, "seeding", "x", name="a")
    db.set_status("b" * 40, "candidate", "x", name="b")
    db.set_status("c" * 40, "removed", "x", name="c")
    db.close()
    assert libhash.in_client(str(tmp_path / "alexandria.db")) == {"a" * 40}
    assert libhash.in_client(str(tmp_path / "missing.db")) == set()


def test_a_second_pass_waits_and_a_stale_lock_is_cleared(tmp_path):
    complete, out = library(tmp_path)
    out.mkdir(parents=True)
    lock = out / libhash.LOCK_NAME
    lock.write_text("123\n")
    h = libhash.LibraryHasher(str(complete), str(out), now=Clock())
    with pytest.raises(libhash.Busy):
        h.run()
    assert libhash.run_pass(h) == 3
    old(lock)                                                 # left by a killed pass
    h.run()
    assert not lock.exists()


def test_stopping_keeps_what_was_finished(tmp_path):
    complete, out = library(tmp_path)
    for n in ("a", "b", "c"):
        (complete / f"{n}.pdf").write_bytes(data_of(3 * 1024 * KiB, ord(n)))
        old(complete / f"{n}.pdf")
    calls = {"n": 0}

    def stop_after_a_while():
        calls["n"] += 1
        return calls["n"] > 4                 # a.pdf (3 reads) done, then stop in b.pdf
    h = libhash.LibraryHasher(str(complete), str(out), now=Clock(), should_stop=stop_after_a_while)
    s = h.run()
    assert s["interrupted"] and s["hashed"] == 1
    assert set(rows_by_path(out)) == {("a.pdf", None)}
    s = libhash.LibraryHasher(str(complete), str(out), now=Clock()).run()
    assert s["hashed"] == 2


# ------------------------------------------------------------ the controller's runner
def test_runner_runs_a_pass_per_kick_and_stops(tmp_path):
    import sys

    from app import LibraryHashRunner
    marker = tmp_path / "runs"
    script = tmp_path / "count.py"
    script.write_text(f"open({str(marker)!r}, 'a').write('x')\n")
    halt = threading.Event()
    r = LibraryHashRunner(3600, halt, command=[sys.executable, str(script)])
    r.start()
    deadline = time.time() + 20
    while r.passes < 1 and time.time() < deadline:
        time.sleep(0.05)
    r.kick()
    while r.passes < 2 and time.time() < deadline:
        time.sleep(0.05)
    r.stop()
    assert marker.read_text() == "xx"

    sleeper = tmp_path / "sleep.py"
    sleeper.write_text("import time\ntime.sleep(60)\n")
    halt = threading.Event()
    r = LibraryHashRunner(3600, halt, command=[sys.executable, str(sleeper)])
    r.start()
    while r._proc is None and time.time() < deadline:
        time.sleep(0.05)
    r.stop(timeout=5)
    assert r._proc.poll() is not None                       # the pass was stopped
