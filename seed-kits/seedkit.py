#!/usr/bin/env python3
"""Build, check and seed a Pharos Ember seed kit (standard library only).

A seed kit is a folder of openly licensed works described by a JSON file
(alexandria-seed-v1.json). This script:

  fetch     downloads every work into the kit folder, checks each file, writes
            about/ (catalog and licenses) and MANIFEST.sha256, then verifies
  manifest  rewrites MANIFEST.sha256 from the folder
  verify    checks MANIFEST.sha256, like `sha256sum -c`, and that the folder
            holds exactly the kit's works
  torrent   makes a hybrid BitTorrent v1+v2 .torrent of the kit folder
  seed      adds that .torrent to qBittorrent in the archive category, pinned,
            so the node seeds the folder it already has
  ipfs      adds the kit to the node's Kubo (IPFS), pinned, and writes the
            kit folder's CID to <kit>.ipfs.json beside the folder
  all       fetch, torrent, seed and ipfs in one go
  pack      makes a kit of your own folder of openly licensed files: hashes it,
            writes about/ and MANIFEST.sha256, a torrent with web seeds, seeds
            it pinned and pins it in IPFS, so the node lists it as a seed kit

MANIFEST.sha256 is byte for byte what this pipeline gives, run in the kit folder:

  LC_ALL=C find . -maxdepth 1 -type f ! -name "MANIFEST*" -printf "%f\\n" \\
      | sort | xargs sha256sum > MANIFEST.sha256

Run `python seedkit.py --help` or see README.md.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.cookiejar
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_KIT = HERE / "alexandria-seed-v1.json"
USER_AGENT = "pharos-ember-seedkit/1.0 (open-knowledge seed kit builder)"
MANIFEST = "MANIFEST.sha256"
ABOUT = "about"

# Project Gutenberg asks scripts to use a mirror, not www.gutenberg.org
# (https://www.gutenberg.org/policy/robot_access.html). Each mirror is
# (generated-ebook base, original-files base).
PG_MIRRORS = [
    ("https://gutenberg.pglaf.org/cache/epub", "https://gutenberg.pglaf.org"),
    ("https://mirror.cs.odu.edu/gutenberg-epub", "https://mirror.cs.odu.edu/gutenberg"),
]
OPENSTAX_API = "https://openstax.org/apps/cms/api/books/?format=json"
DEFAULT_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
]
BLOCK = 16 * 1024  # BitTorrent v2 merkle block size


def say(msg: str = "") -> None:
    print(msg, flush=True)


class KitError(RuntimeError):
    pass


# --------------------------------------------------------------------- kit file

def load_kit(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        kit = json.load(fh)
    names = [w["file"] for w in kit["works"]]
    if len(set(names)) != len(names):
        raise KitError("two works share a file name in " + str(path))
    for name in names:
        if "/" in name or "\\" in name or name.startswith(("MANIFEST", ".")):
            raise KitError(f"bad file name in kit: {name}")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name):
            raise KitError(f"file names must be lowercase ASCII, digits, '-' and '.': {name}")
    return kit


def read_env(path: str | None) -> dict:
    env = {}
    if not path:
        return env
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            val = val.split(" #", 1)[0].strip().strip('"').strip("'")
            env[key.strip()] = val
    return env


def kit_dir(args, kit: dict, env: dict) -> Path:
    if args.out:
        return Path(args.out)
    if env.get("DATA_DIR"):
        return Path(env["DATA_DIR"]) / "library" / "complete" / kit["kit"]
    return Path.cwd() / kit["kit"]


# --------------------------------------------------------------------- hashing

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest_names(folder: Path) -> list[str]:
    """Top-level regular files except MANIFEST*, sorted by byte value (LC_ALL=C)."""
    names = [p.name for p in folder.iterdir() if p.is_file() and not p.name.startswith("MANIFEST")]
    return sorted(names, key=lambda n: n.encode("utf-8"))


def manifest_text(folder: Path) -> str:
    return "".join(f"{sha256_file(folder / n)}  {n}\n" for n in manifest_names(folder))


def write_manifest(folder: Path) -> Path:
    path = folder / MANIFEST
    path.write_bytes(manifest_text(folder).encode("utf-8"))  # "\n" endings, like sha256sum
    return path


def verify(folder: Path, kit: dict) -> bool:
    path = folder / MANIFEST
    if not path.exists():
        say(f"no {MANIFEST} in {folder}")
        return False
    ok = True
    listed = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        m = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        if not m:
            say(f"{MANIFEST}: improperly formatted line: {line!r}")
            ok = False
            continue
        digest, name = m.group(1).lower(), m.group(2)
        listed.append(name)
        target = folder / name
        if not target.is_file():
            say(f"{name}: FAILED open or read")
            ok = False
        elif sha256_file(target) != digest:
            say(f"{name}: FAILED")
            ok = False
        else:
            say(f"{name}: OK")
    wanted = [w["file"] for w in kit["works"]]
    missing = sorted(set(wanted) - set(listed))
    extra = sorted(set(manifest_names(folder)) - set(wanted))
    for name in missing:
        say(f"missing from the manifest: {name}")
    for name in extra:
        say(f"not part of {kit['kit']}: {name} (move it out of the folder)")
    ok = ok and not missing and not extra
    say(f"{len(listed)} entries checked: {'all passed' if ok else 'PROBLEMS FOUND'}")
    return ok


# --------------------------------------------------------------------- fetching

class Http:
    def __init__(self, delay: float = 2.0, retries: int = 3, timeout: float = 120):
        self.delay, self.retries, self.timeout = delay, retries, timeout
        self.last: dict[str, float] = {}
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))

    def _wait(self, url: str) -> None:
        host = urllib.parse.urlsplit(url).netloc
        gap = time.monotonic() - self.last.get(host, -1e9)
        if gap < self.delay:
            time.sleep(self.delay - gap)
        self.last[host] = time.monotonic()

    def open(self, req, timeout=None):
        if isinstance(req, str):
            req = urllib.request.Request(req)
        req.add_header("User-Agent", USER_AGENT)
        return self.opener.open(req, timeout=timeout or self.timeout)

    def get_json(self, url: str):
        self._wait(url)
        with self.open(url) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def download(self, url: str, dest: Path) -> None:
        """Download url to dest through a temporary file, with retries."""
        tmp = dest.parent / f".{dest.name}.part"
        err = None
        for attempt in range(1, self.retries + 1):
            self._wait(url)
            try:
                with self.open(url) as resp, open(tmp, "wb") as out:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
                os.replace(tmp, dest)
                return
            except (urllib.error.URLError, OSError) as exc:
                err = exc
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 404, 410):
                    break
                time.sleep(2 * attempt)
            finally:
                if tmp.exists():
                    tmp.unlink()
        raise KitError(f"{url}: {err}")


def pg_dirs(ebook_id: int) -> str:
    digits = str(ebook_id)
    return "/".join(digits[:-1]) + f"/{digits}" if len(digits) > 1 else f"0/{digits}"


def candidate_urls(work: dict, mirrors: list[tuple[str, str]], openstax: dict | None) -> list[str]:
    src = work["source"]
    kind = src["type"]
    if kind == "gutenberg":
        i = src["id"]
        return [f"{cache}/{i}/pg{i}-images-3.epub" for cache, _ in mirrors]
    if kind == "gutenberg-file":
        return [f"{files}/{pg_dirs(src['id'])}/{src['name']}" for _, files in mirrors]
    if kind == "openstax":
        urls = []
        book = (openstax or {}).get(src["slug"])
        if book:
            for key in ("high_resolution_pdf_url", "pdf_url"):
                if book.get(key) and book[key] not in urls:
                    urls.append(book[key])
        if src.get("fallback") and src["fallback"] not in urls:
            urls.append(src["fallback"])
        return urls
    if kind == "url":
        return list(src["urls"])
    raise KitError(f"unknown source type {kind!r} for {work['file']}")


def source_page(work: dict) -> str:
    src = work["source"]
    if src["type"] in ("gutenberg", "gutenberg-file"):
        return f"https://www.gutenberg.org/ebooks/{src['id']}"
    if src["type"] == "openstax":
        return f"https://openstax.org/details/books/{src['slug']}"
    return src.get("page", "")


def source_label(work: dict) -> str:
    src = work["source"]
    if src["type"] in ("gutenberg", "gutenberg-file"):
        return f"Project Gutenberg #{src['id']}"
    if src["type"] == "openstax":
        return "OpenStax"
    return src.get("label", "")


def openstax_books(http: Http, api: str) -> dict:
    data = http.get_json(api)
    books = data.get("books", data if isinstance(data, list) else [])
    out = {}
    for b in books:
        slug = (b.get("slug") or "").split("/")[-1]
        if slug:
            out[slug] = b
    return out


def check_format(path: Path) -> str | None:
    """Return a problem description, or None if the file looks like its type."""
    with open(path, "rb") as fh:
        head = fh.read(64)
    if path.suffix == ".pdf":
        return None if head.startswith(b"%PDF-") else "not a PDF (the server may have sent an error page)"
    if path.suffix == ".epub":
        if not zipfile.is_zipfile(path):
            return "not an EPUB (not a zip file)"
        with zipfile.ZipFile(path) as zf:
            try:
                mt = zf.read("mimetype").strip()
            except KeyError:
                return "not an EPUB (no mimetype entry)"
            if mt != b"application/epub+zip":
                return f"not an EPUB (mimetype {mt!r})"
            bad = zf.testzip()
            if bad:
                return f"damaged EPUB (bad entry {bad})"
        return None
    return None


def fetch(args, kit: dict, folder: Path) -> bool:
    folder.mkdir(parents=True, exist_ok=True)
    http = Http(delay=args.delay)
    mirrors = PG_MIRRORS
    if args.pg_mirror:
        cache, _, files = args.pg_mirror.partition(",")
        mirrors = [(cache.rstrip("/"), (files or cache).rstrip("/"))] + PG_MIRRORS
    overrides = dict(o.split("=", 1) for o in args.url or [])

    need_openstax = any(w["source"]["type"] == "openstax" and not (folder / w["file"]).exists()
                        for w in kit["works"]) or args.refresh or args.dry_run
    openstax = None
    if need_openstax:
        try:
            openstax = openstax_books(http, args.openstax_api)
            say(f"OpenStax catalog: {len(openstax)} books")
        except Exception as exc:  # fall back to the URLs in the kit file
            say(f"could not read the OpenStax catalog ({exc}); using the kit's saved links")

    previous = load_previous_catalog(folder)
    used: dict[str, str] = {}
    failed = []
    for w in kit["works"]:
        dest = folder / w["file"]
        urls = [overrides[w["file"]]] if w["file"] in overrides else []
        urls += [overrides[str(w["n"])]] if str(w["n"]) in overrides else []
        urls += candidate_urls(w, mirrors, openstax)
        if args.dry_run:
            say(f"{w['file']}\n    " + "\n    ".join(urls or ["(no link found)"]))
            continue
        if dest.exists() and not args.refresh:
            problem = check_format(dest)
            if problem is None:
                say(f"have  {w['file']}")
                used[w["file"]] = previous.get(w["file"], {}).get("url", "")
                continue
            say(f"redo  {w['file']}: {problem}")
        for url in urls:
            say(f"get   {w['file']}  <- {url}")
            try:
                http.download(url, dest)
            except KitError as exc:
                say(f"      failed: {exc}")
                continue
            problem = check_format(dest)
            if problem:
                say(f"      {problem}; trying the next source")
                dest.unlink()
                continue
            used[w["file"]] = url
            break
        else:
            failed.append(w["file"])
    if args.dry_run:
        return True
    if failed:
        say("\nThese works could not be downloaded:")
        for name in failed:
            say(f"  {name}")
        say("Run again later, or give a link with --url FILE=URL. Nothing else was changed.")
        return False
    write_about(folder, kit, used, previous)
    write_manifest(folder)
    say(f"\nwrote {MANIFEST}; verifying")
    return verify(folder, kit)


# --------------------------------------------------------------------- about/

def load_previous_catalog(folder: Path) -> dict:
    try:
        with open(folder / ABOUT / "catalog.json", encoding="utf-8") as fh:
            return {w["file"]: w for w in json.load(fh)["works"]}
    except (OSError, ValueError, KeyError):
        return {}


def write_about(folder: Path, kit: dict, used: dict, previous: dict) -> None:
    about = folder / ABOUT
    about.mkdir(exist_ok=True)
    today = time.strftime("%Y-%m-%d")
    works = []
    for w in kit["works"]:
        path = folder / w["file"]
        digest = sha256_file(path)
        prev = previous.get(w["file"], {})
        same = prev.get("sha256") == digest
        lic = kit["licenses"][w["license"]]
        works.append({
            "n": w["n"], "file": w["file"], "section": w["section"], "title": w["title"],
            "creator": w["creator"], "edition": w["edition"],
            "source": source_label(w), "source_page": source_page(w),
            "url": used.get(w["file"]) or prev.get("url", ""),
            "retrieved": prev.get("retrieved", today) if same else today,
            "license": w["license"], "license_name": lic["name"], "license_url": lic["url"],
            "bytes": path.stat().st_size, "sha256": digest,
            "ipfs": cid_text(ipfs_file(path)[0]),
            **({"notes": w["notes"]} if w.get("notes") else {}),
        })
    catalog = {"kit": kit["kit"], "title": kit["title"], "description": kit["description"],
               "works": works, "licenses": kit["licenses"],
               "ipfs": {"profile": IPFS_PROFILE, "settings": IPFS_SETTINGS,
                        "folder": f"The kit folder's own CID is in {kit['kit']}.ipfs.json beside "
                                  "the folder: a folder can't hold its own address."}}
    _write_text(about / "catalog.json", json.dumps(catalog, indent=2, ensure_ascii=False) + "\n")
    _write_text(about / "CATALOG.md", catalog_md(kit, works))
    _write_text(about / "LICENSES.md", licenses_md(kit, works))


def _write_text(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def catalog_md(kit: dict, works: list[dict]) -> str:
    out = [f"# {kit['title']} ({kit['kit']})", "", kit["description"], "",
           f"Check the files with `sha256sum -c {MANIFEST}` in the kit folder, or",
           "`python seedkit.py verify --out <kit folder>`. `catalog.json` has the same",
           "information for programs, plus each work's IPFS address (CID): open one at",
           "`ipfs://<cid>` or through any IPFS gateway. License terms are in `LICENSES.md`.", ""]
    section = None
    for w in works:
        if w["section"] != section:
            section = w["section"]
            out += ["", f"## {section}", "",
                    "| File | Work | Edition | Source | License |",
                    "|---|---|---|---|---|"]
        lic = "Public domain (US)" if w["license"] == "public-domain-us" else w["license"]
        edition = w["edition"] + (f" Note: {w['notes']}" if w.get("notes") else "")
        out.append(f"| `{w['file']}` | {w['title']}, {w['creator']} | {edition} | "
                   f"[{w['source']}]({w['source_page']}), retrieved {w['retrieved']} | {lic} |")
    return "\n".join(out) + "\n"


def licenses_md(kit: dict, works: list[dict]) -> str:
    out = [f"# Licenses for {kit['kit']}", ""]
    for key, lic in kit["licenses"].items():
        mine = [w for w in works if w["license"] == key]
        if not mine:
            continue
        out += [f"## {lic['name']}", "", f"License: {lic['url']}", "", lic["terms"], "", "Files:", ""]
        for w in mine:
            line = f"- `{w['file']}`: {w['title']}"
            if w["source"] == "OpenStax":
                slug = w["source_page"].rsplit("/", 1)[-1]
                line += (f". {w['creator']}. OpenStax, Rice University. Licensed under "
                         f"{lic['name']} ({lic['url']}). Access for free at "
                         f"https://openstax.org/books/{slug}/pages/1-introduction")
            out.append(line)
        out.append("")
    out += ["Because some works in this kit are licensed for noncommercial use only, "
            "the kit as a whole is shared for noncommercial purposes.", ""]
    return "\n".join(out)


def kit_files(folder: Path, kit: dict) -> list[str]:
    """Paths (with /) that make up the kit, in BitTorrent v2 order."""
    files = [w["file"] for w in kit["works"]] + [MANIFEST]
    about = folder / ABOUT
    if about.is_dir():
        files += [f"{ABOUT}/{p.name}" for p in about.iterdir()
                  if p.is_file() and not p.name.startswith(".")]
    for f in files:
        if not (folder / f).is_file():
            raise KitError(f"missing {f}; run fetch first")
    return sorted(files, key=lambda p: [c.encode("utf-8") for c in p.split("/")])


# --------------------------------------------------------------------- torrent

def bencode(obj) -> bytes:
    if isinstance(obj, bool):
        raise TypeError("bool")
    if isinstance(obj, int):
        return b"i%de" % obj
    if isinstance(obj, str):
        obj = obj.encode("utf-8")
    if isinstance(obj, bytes):
        return b"%d:%s" % (len(obj), obj)
    if isinstance(obj, list):
        return b"l" + b"".join(bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(((k.encode("utf-8") if isinstance(k, str) else k, v) for k, v in obj.items()))
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


def _merkle(hashes: list[bytes]) -> list[list[bytes]]:
    """All layers from leaves up to the root; len(hashes) must be a power of two."""
    layers = [hashes]
    while len(layers[-1]) > 1:
        prev = layers[-1]
        layers.append([hashlib.sha256(prev[i] + prev[i + 1]).digest() for i in range(0, len(prev), 2)])
    return layers


def v2_file_hashes(path: Path, piece_len: int) -> tuple[bytes, bytes]:
    """(pieces root, piece layer bytes) for one non-empty file (BEP 52)."""
    leaves = []
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(BLOCK), b""):
            leaves.append(hashlib.sha256(block).digest())
    size = 1
    while size < len(leaves):
        size *= 2
    per_piece = piece_len // BLOCK
    leaves += [bytes(32)] * (size - len(leaves))
    layers = _merkle(leaves)
    root = layers[-1][0]
    length = path.stat().st_size
    if length <= piece_len:
        return root, b""
    level = int(math.log2(per_piece))
    n_pieces = -(-length // piece_len)
    return root, b"".join(layers[level][:n_pieces])


def pick_piece_length(total: int) -> int:
    piece = 256 * 1024
    while total / piece > 2000 and piece < 16 * 1024 * 1024:
        piece *= 2
    return piece


def make_torrent(folder: Path, kit: dict, trackers: list[str], piece_len: int | None = None,
                 web_seeds: list[str] | None = None) -> bytes:
    """Hybrid v1+v2 torrent of the kit folder. No creation date, so the same
    files always give the same torrent and infohash. Web seeds (BEP 19,
    `url-list`) sit outside the info dict, so they never change the infohash."""
    files = kit_files(folder, kit)
    sizes = {f: (folder / f).stat().st_size for f in files}
    piece_len = piece_len or pick_piece_length(sum(sizes.values()))

    file_tree: dict = {}
    piece_layers = {}
    v1_files = []
    sha1_pieces = []
    buf = bytearray()

    def feed(data: bytes) -> None:
        buf.extend(data)
        while len(buf) >= piece_len:
            sha1_pieces.append(hashlib.sha1(bytes(buf[:piece_len])).digest())
            del buf[:piece_len]

    for i, f in enumerate(files):
        parts = f.split("/")
        length = sizes[f]
        node = file_tree
        for p in parts:
            node = node.setdefault(p, {})
        entry = {"length": length}
        if length:
            root, layer = v2_file_hashes(folder / f, piece_len)
            entry["pieces root"] = root
            if layer:
                piece_layers[root] = layer
        node[""] = entry
        v1_files.append({"length": length, "path": parts})
        with open(folder / f, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                feed(chunk)
        pad = (-length) % piece_len
        if pad and i < len(files) - 1:
            v1_files.append({"attr": "p", "length": pad, "path": [".pad", str(pad)]})
            feed(bytes(pad))
    if buf:
        sha1_pieces.append(hashlib.sha1(bytes(buf)).digest())

    info = {
        "name": kit["kit"],
        "piece length": piece_len,
        "meta version": 2,
        "file tree": file_tree,
        "files": v1_files,
        "pieces": b"".join(sha1_pieces),
    }
    meta = {
        "info": info,
        "piece layers": piece_layers,
        "created by": "pharos-ember seedkit",
        "comment": f"{kit['title']}. Catalog and licenses in about/.",
    }
    if trackers:
        meta["announce"] = trackers[0]
        meta["announce-list"] = [[t] for t in trackers]
    if web_seeds:
        meta["url-list"] = list(web_seeds)
    return bencode(meta)


def infohashes(torrent: bytes) -> tuple[str, str]:
    """(v1 sha1 hex, v2 sha256 hex) of a torrent made by make_torrent."""
    info = _raw_info(torrent)
    return hashlib.sha1(info).hexdigest(), hashlib.sha256(info).hexdigest()


def _raw_info(data: bytes) -> bytes:
    """The exact bencoded bytes of the 'info' dict."""
    def skip(i: int) -> int:
        c = data[i:i + 1]
        if c == b"i":
            return data.index(b"e", i) + 1
        if c in (b"l", b"d"):
            i += 1
            while data[i:i + 1] != b"e":
                i = skip(i)
            return i + 1
        colon = data.index(b":", i)
        return colon + 1 + int(data[i:colon])
    i = 1
    while data[i:i + 1] != b"e":
        key_end = skip(i)
        key = data[data.index(b":", i) + 1:key_end]
        val_end = skip(key_end)
        if key == b"info":
            return data[key_end:val_end]
        i = val_end
    raise KitError("no info dict in torrent")


def magnet(torrent: bytes, name: str, trackers: list[str], web_seeds: list[str] = ()) -> str:
    v1, v2 = infohashes(torrent)
    q = [f"xt=urn:btih:{v1}", f"xt=urn:btmh:1220{v2}", "dn=" + urllib.parse.quote(name)]
    q += ["tr=" + urllib.parse.quote(t, safe="") for t in trackers]
    q += ["ws=" + urllib.parse.quote(w, safe="") for w in web_seeds]
    return "magnet:?" + "&".join(q)


# --------------------------------------------------------------------- qBittorrent

class Qbit:
    def __init__(self, url: str, user: str, password: str, timeout: float = 30):
        self.url = url.rstrip("/")
        self.user, self.password, self.timeout = user, password, timeout
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            urllib.request.ProxyHandler({}))  # the WebUI is local; never send it to a proxy

    def call(self, path: str, data: dict | None = None, files: dict | None = None,
             params: dict | None = None) -> tuple[int, str]:
        url = f"{self.url}/api/v2/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body, ctype = None, None
        if files:
            body, ctype = multipart(data or {}, files)
        elif data is not None:
            body, ctype = urllib.parse.urlencode(data).encode(), "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET")
        req.add_header("Referer", self.url)
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    def login(self) -> None:
        code, text = self.call("auth/login", {"username": self.user, "password": self.password})
        if code not in (200, 204) or text.strip() == "Fails.":
            raise KitError(f"qBittorrent login failed (HTTP {code}). Check QBIT_USER and QBIT_PASS.")

    def info(self, **params) -> list[dict]:
        code, text = self.call("torrents/info", params=params)
        if code != 200:
            raise KitError(f"torrents/info: HTTP {code} {text[:120]}")
        return json.loads(text)


def multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    boundary = "----seedkit" + uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    for k, (fname, content) in files.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\n"
                f"Content-Type: application/x-bittorrent\r\n\r\n").encode()
        out += content + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def find_torrent(qb: Qbit, v1: str) -> dict | None:
    for t in qb.info():
        if v1 in (t.get("hash", "").lower(), (t.get("infohash_v1") or "").lower()):
            return t
    return None


def seed(args, kit: dict, torrent_path: Path, env: dict) -> bool:
    data = torrent_path.read_bytes()
    v1, v2 = infohashes(data)
    qb = Qbit(args.qbit_url, args.qbit_user or env.get("QBIT_USER") or "admin",
              args.qbit_pass or env.get("QBIT_PASS", ""))
    qb.login()
    category = args.category or env.get("ARCHIVE_CATEGORY") or "archive-seed"
    tags = [category, args.keep_tag]
    existing = find_torrent(qb, v1)
    if existing:
        h = existing["hash"]
        say(f"qBittorrent already has {existing.get('name')}; making sure it is pinned in {category}")
        qb.call("torrents/setCategory", {"hashes": h, "category": category})
        qb.call("torrents/addTags", {"hashes": h, "tags": ",".join(tags)})
    else:
        older = [t for t in qb.info() if t.get("name") == kit["kit"]]
        for t in older:
            say(f"qBittorrent also has an older torrent of {kit['kit']} ({t.get('hash')}). Its about/\n"
                "files no longer match the folder: remove it in the WebUI and keep the files.")
        fields = {"savepath": args.save_path, "category": category, "tags": ",".join(tags),
                  "autoTMM": "false", "contentLayout": "Original", "skip_checking": "false",
                  "stopped": "false", "paused": "false"}
        code, text = qb.call("torrents/add", fields, {"torrents": (torrent_path.name, data)})
        if code >= 400 or text.strip() == "Fails.":
            raise KitError(f"qBittorrent refused the torrent (HTTP {code} {text.strip()[:120]})")
        say(f"added {kit['kit']} to qBittorrent: category {category}, tags {', '.join(tags)}, "
            f"folder {args.save_path}/{kit['kit']}")
    say("waiting for qBittorrent to check the files...")
    deadline = time.monotonic() + args.wait
    t = None
    while time.monotonic() < deadline:
        t = find_torrent(qb, v1)
        if t and not str(t.get("state", "")).startswith(("checking", "meta", "allocating", "moving")) \
                and t.get("state") != "queuedForChecking":
            break
        time.sleep(3)
    if not t:
        say("qBittorrent does not list the torrent; check its WebUI")
        return False
    pct = t.get("progress", 0) * 100
    say(f"state {t.get('state')}, {pct:.1f}% of the files found at {t.get('save_path')}")
    if t.get("progress", 0) >= 1:
        say("Seeding. The controller sees it as pinned (never stopped or removed).")
        return True
    say("qBittorrent did not find the whole kit at that folder. The kit must be in\n"
        "DATA_DIR/library/complete/" + kit["kit"] + ", which qBittorrent sees as "
        + args.save_path + "/" + kit["kit"] + ". Move it there and run `seed` again,\n"
        "or remove the torrent in the WebUI (keep the files) if it started downloading.")
    return False


# --------------------------------------------------------------------- IPFS

# UnixFS import settings of the unixfs-v1-2025 profile (IPIP-499), given to
# Kubo explicitly so every node gets the same CIDs for the same files,
# whatever its own defaults. ipfs_file() and ipfs_tree() compute them here,
# without Kubo, so catalog.json can list them before anything is added.
IPFS_PROFILE = "unixfs-v1-2025"
IPFS_CHUNK = 1024 * 1024
IPFS_MAX_LINKS = 1024
IPFS_SETTINGS = {"cid-version": 1, "raw-leaves": True, "hash": "sha2-256",
                 "chunker": f"size-{IPFS_CHUNK}", "max-file-links": IPFS_MAX_LINKS,
                 "layout": "balanced"}
IPFS_MFS_DIR = "/pharos-ember"
_RAW, _DAG_PB = 0x55, 0x70


def _uvarint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb_int(field: int, n: int) -> bytes:
    return _uvarint(field << 3) + _uvarint(n)


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _uvarint(field << 3 | 2) + _uvarint(len(data)) + data


def _cid(codec: int, block: bytes) -> bytes:
    """Binary CIDv1 with a sha2-256 multihash."""
    return b"\x01" + _uvarint(codec) + b"\x12\x20" + hashlib.sha256(block).digest()


def cid_text(cid: bytes) -> str:
    """A CIDv1 in base32, the 'bafy...' form Kubo prints."""
    return "b" + base64.b32encode(cid).decode("ascii").lower().rstrip("=")


def _pb_node(links: list[tuple[bytes, str, int]], data: bytes) -> bytes:
    """A dag-pb block: links (field 2) first, then data (field 1)."""
    out = b"".join(_pb_bytes(2, _pb_bytes(1, cid) + _pb_bytes(2, name.encode("utf-8")) + _pb_int(3, size))
                   for cid, name, size in links)
    return out + _pb_bytes(1, data)


def ipfs_file(path: Path) -> tuple[bytes, int]:
    """(CID, DAG size) of one file: raw 1 MiB leaves under a balanced tree of
    dag-pb nodes with up to 1024 links each. A file of one chunk is its leaf."""
    level = []  # (cid, dag size, file bytes)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(IPFS_CHUNK), b""):
            level.append((_cid(_RAW, chunk), len(chunk), len(chunk)))
    if not level:
        raise KitError(f"{path.name} is empty; seed kits have no empty files")
    if len(level) == 1:
        return level[0][0], level[0][1]
    while len(level) > 1:
        up = []
        for i in range(0, len(level), IPFS_MAX_LINKS):
            group = level[i:i + IPFS_MAX_LINKS]
            size = sum(g[2] for g in group)
            data = _pb_int(1, 2) + _pb_int(3, size) + b"".join(_pb_int(4, g[2]) for g in group)
            node = _pb_node([(g[0], "", g[1]) for g in group], data)
            up.append((_cid(_DAG_PB, node), len(node) + sum(g[1] for g in group), size))
        level = up
    return level[0][0], level[0][1]


def _ipfs_dir(entries: dict[str, tuple[bytes, int]]) -> tuple[bytes, int]:
    names = sorted(entries, key=lambda n: n.encode("utf-8"))
    node = _pb_node([(entries[n][0], n, entries[n][1]) for n in names], _pb_int(1, 1))
    return _cid(_DAG_PB, node), len(node) + sum(entries[n][1] for n in names)


def _parent_dirs(files) -> list[str]:
    """Every folder above the given paths (with /), parents before children."""
    dirs = set()
    for f in files:
        parts = f.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    return sorted(dirs, key=lambda d: (d.count("/"), d.encode("utf-8")))


def ipfs_tree_raw(folder: Path, kit: dict) -> dict[str, tuple[bytes, int]]:
    """(binary CID, DAG size) of every file and folder of the kit, keyed by
    path inside the kit ('' is the kit folder itself)."""
    found: dict[str, tuple[bytes, int]] = {f: ipfs_file(folder / f) for f in kit_files(folder, kit)}
    for d in sorted(_parent_dirs(found), key=lambda d: -d.count("/")) + [""]:
        prefix = d + "/" if d else ""
        kids = {p[len(prefix):]: v for p, v in found.items()
                if p.startswith(prefix) and p != d and "/" not in p[len(prefix):]}
        found[d] = _ipfs_dir(kids)
    return found


def ipfs_tree(folder: Path, kit: dict) -> dict[str, str]:
    """CID of every file and folder of the kit, keyed by path inside the kit
    ('' is the kit folder itself). The files are the torrent's files."""
    return {p: cid_text(v[0]) for p, v in ipfs_tree_raw(folder, kit).items()}


def ipfs_wrapper(kit_name: str, folder_cid: tuple[bytes, int]) -> tuple[bytes, bytes]:
    """(binary CID, block) of a folder that holds only the kit folder, under
    its own name. BitTorrent web seeds ask for `<url><torrent name>/<path>`, so
    a gateway URL ending in this folder's CID serves every file of the kit."""
    node = _pb_node([(folder_cid[0], kit_name, folder_cid[1])], _pb_int(1, 1))
    return _cid(_DAG_PB, node), node


def ipfs_sidecar(folder: Path, kit: dict) -> Path:
    """The kit folder's own CID can't be written inside the folder (that would
    change it), so it goes in <kit>.ipfs.json beside the folder."""
    return folder.parent / f"{kit['kit']}.ipfs.json"


class Kubo:
    """Just enough of Kubo's RPC API (http://127.0.0.1:5001/api/v0)."""

    def __init__(self, url: str, timeout: float = 3600):
        self.url, self.timeout = url.rstrip("/"), timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, cmd: str, args=(), params: dict | None = None, body=None,
             headers: dict | None = None) -> list[dict]:
        query = [("arg", a) for a in args] + [(k, str(v).lower() if isinstance(v, bool) else str(v))
                                             for k, v in (params or {}).items()]
        url = f"{self.url}/api/v0/{cmd}" + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, data=body if body is not None else b"", method="POST")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                msg = json.loads(text).get("Message", text)
            except ValueError:
                msg = text
            raise KitError(f"Kubo {cmd}: {msg.strip()[:300]}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise KuboDown(f"Kubo isn't answering at {self.url} ({exc})") from None
        out = []
        for line in text.splitlines():
            if line.strip():
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("Type") == "error":
                    raise KitError(f"Kubo {cmd}: {obj.get('Message')}")
                out.append(obj)
        return out


class KuboDown(KitError):
    pass


def _multipart_kit(folder: Path, kit: dict, files: list[str], abs_base: str | None):
    """A streamed multipart body in the layout Kubo's `add` reads: the folder,
    then each subfolder and file under it. With abs_base, each file carries
    its path as Kubo sees it (the Abspath header) for the filestore."""
    boundary = "pharosember" + uuid.uuid4().hex
    root = kit["kit"]
    parts: list[tuple[bytes, Path | None]] = []

    def head(name: str, ctype: str, extra: str = "") -> bytes:
        return (f"--{boundary}\r\n{extra}Content-Disposition: form-data; name=\"file\"; "
                f"filename=\"{urllib.parse.quote(name, safe='')}\"\r\n"
                f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")

    seen_dirs = set()
    parts.append((head(root, "application/x-directory") + b"\r\n", None))
    for f in files:
        for d in _parent_dirs([f]):
            if d not in seen_dirs:
                seen_dirs.add(d)
                parts.append((head(f"{root}/{d}", "application/x-directory") + b"\r\n", None))
        extra = f"Abspath: {abs_base}/{f}\r\n" if abs_base else ""
        parts.append((head(f"{root}/{f}", "application/octet-stream", extra), folder / f))
    tail = f"--{boundary}--\r\n".encode()
    length = len(tail) + sum(len(h) + ((p.stat().st_size + 2) if p else 0) for h, p in parts)

    def stream():
        for h, p in parts:
            yield h
            if p:
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        yield chunk
                yield b"\r\n"
        yield tail

    return stream(), length, f"multipart/form-data; boundary={boundary}"


def check_catalog_cids(folder: Path, kit: dict, cids: dict[str, str]) -> bool:
    previous = load_previous_catalog(folder)
    stale = [w["file"] for w in kit["works"] if previous.get(w["file"], {}).get("ipfs") != cids[w["file"]]]
    if stale:
        say(f"about/catalog.json is missing the IPFS address of {len(stale)} works (it was written by\n"
            "an older seedkit.py). Run `fetch` to rewrite about/ (nothing is downloaded again), then\n"
            "`torrent` and `seed`, because the torrent covers about/ too.")
    return not stale


def ipfs_add(args, kit: dict, folder: Path, env: dict) -> bool:
    """Add the kit to Kubo, pinned, check every CID against the ones computed
    here, link it into Kubo's Files (MFS) and write <kit>.ipfs.json."""
    files = kit_files(folder, kit)
    say("computing the kit's IPFS addresses...")
    cids = ipfs_tree(folder, kit)
    check_catalog_cids(folder, kit, cids)

    abs_base = None
    if not args.ipfs_copy:
        if not env.get("DATA_DIR"):
            raise KitError("--nocopy needs --env-file (for DATA_DIR) to know where Kubo sees the kit;\n"
                           "or add --ipfs-copy to let Kubo keep its own copy of the files")
        library = Path(env["DATA_DIR"]) / "library"
        try:
            rel = folder.resolve().relative_to(library.resolve())
        except ValueError:
            raise KitError(f"the kit folder {folder} is not under {library}, which is all Kubo can see.\n"
                           "Move it there, or add --ipfs-copy to let Kubo keep its own copy") from None
        abs_base = args.ipfs_library.rstrip("/") + "/" + rel.as_posix()

    kubo = Kubo(args.ipfs_api)
    ver = kubo.call("version")[0].get("Version", "?")
    say(f"Kubo {ver} at {args.ipfs_api}; adding {kit['kit']} "
        + ("by reference to the library files (filestore)" if abs_base else "as a copy in Kubo's own store"))
    body, length, ctype = _multipart_kit(folder, kit, files, abs_base)
    params = {"cid-version": 1, "raw-leaves": True, "hash": "sha2-256",
              "chunker": IPFS_SETTINGS["chunker"], "max-file-links": IPFS_MAX_LINKS,
              "trickle": False, "pin": True, "pin-name": kit["kit"], "nocopy": bool(abs_base),
              "progress": False, "wrap-with-directory": False}
    added = kubo.call("add", params=params, body=body,
                      headers={"Content-Type": ctype, "Content-Length": str(length)})
    got = {}
    for obj in added:
        name = obj.get("Name", "")
        got["" if name == kit["kit"] else name.split("/", 1)[-1]] = obj.get("Hash")
    bad = [p for p in cids if got.get(p) != cids[p]]
    if bad:
        for p in bad:
            say(f"  {p or kit['kit'] + '/'}: Kubo {got.get(p)} but expected {cids[p]}")
        raise KitError("Kubo's addresses don't match the kit's. Nothing was linked into Files; "
                       f"remove the pin with `ipfs pin rm {got.get('', '')}` if it was made")
    root = cids[""]
    try:
        kubo.call("files/rm", [f"{IPFS_MFS_DIR}/{kit['kit']}"], {"recursive": True, "force": True})
    except KitError as exc:
        if "not exist" not in str(exc):
            raise
    kubo.call("files/mkdir", [IPFS_MFS_DIR], {"parents": True})
    kubo.call("files/cp", [f"/ipfs/{root}", f"{IPFS_MFS_DIR}/{kit['kit']}"])
    # An earlier build of this kit (before about/ changed) is pinned under the
    # same name; its about/ blocks no longer match the files, so let it go.
    pins = kubo.call("pin/ls", params={"type": "recursive", "names": True})
    for cid, info in (pins[0].get("Keys", {}) if pins else {}).items():
        if info.get("Name") == kit["kit"] and cid != root:
            kubo.call("pin/rm", [cid])
            say(f"unpinned an earlier build of {kit['kit']}: {cid}")

    sidecar = ipfs_sidecar(folder, kit)
    _write_text(sidecar, json.dumps({
        "kit": kit["kit"], "title": kit["title"], "cid": root, "ipfs_url": f"ipfs://{root}/",
        "profile": IPFS_PROFILE, "settings": IPFS_SETTINGS,
        "files": {p: c for p, c in sorted(cids.items()) if p},
    }, indent=2, ensure_ascii=False) + "\n")
    say(f"\npinned {kit['kit']} in Kubo (pin name {kit['kit']}, Files {IPFS_MFS_DIR}/{kit['kit']})"
        f"\n  folder CID {root}\n  ipfs://{root}/"
        f"\n  local gateway: http://127.0.0.1:8082/ipfs/{root}/"
        f"\nwrote {sidecar}")
    return True


# --------------------------------------------------------------------- pack

# Licenses `pack` accepts. A packed kit holds works under one license; the
# person packing the folder vouches for it (see README: Pack your own kit).
PACK_LICENSES = {
    "public-domain": {
        "name": "Public domain",
        "url": "https://creativecommons.org/publicdomain/mark/1.0/",
        "terms": "These works are in the public domain where they were published, as far as the "
                 "person who packed this kit knows. Check the law where you live before reusing them."},
    "cc0-1.0": {
        "name": "CC0 1.0 Universal",
        "url": "https://creativecommons.org/publicdomain/zero/1.0/",
        "terms": "Dedicated to the public domain under CC0: copy, change and share for any purpose, "
                 "without asking."},
    "cc-by-4.0": {
        "name": "Creative Commons Attribution 4.0",
        "url": "https://creativecommons.org/licenses/by/4.0/",
        "terms": "Share and adapt for any purpose, with credit to the authors and a link to the license."},
    "cc-by-sa-4.0": {
        "name": "Creative Commons Attribution-ShareAlike 4.0",
        "url": "https://creativecommons.org/licenses/by-sa/4.0/",
        "terms": "Share and adapt for any purpose, with credit; adaptations under the same license."},
    "cc-by-nc-4.0": {
        "name": "Creative Commons Attribution-NonCommercial 4.0",
        "url": "https://creativecommons.org/licenses/by-nc/4.0/",
        "terms": "Share and adapt with credit, for noncommercial purposes only."},
    "cc-by-nc-sa-4.0": {
        "name": "Creative Commons Attribution-NonCommercial-ShareAlike 4.0",
        "url": "https://creativecommons.org/licenses/by-nc-sa/4.0/",
        "terms": "Share and adapt with credit, noncommercially, adaptations under the same license."},
}
# Public IPFS gateways used as web seeds (path style: <gateway><cid>/...).
DEFAULT_GATEWAYS = ["https://ipfs.io/ipfs/", "https://dweb.link/ipfs/"]
_BAD_NAME = re.compile(r'[\x00-\x1f\x7f\\<>:"|?*]')
_KIT_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}")


def slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9.]+", "-", text.lower()).strip("-.")
    return out[:80] or "my-archive"


def pack_files(folder: Path) -> list[str]:
    """The files a packed kit shares: everything under the folder, with /
    paths, except hidden files and folders, MANIFEST* and about/ at the top
    (the kit's own), sorted like the torrent sorts them. Refuses what other
    nodes couldn't store or check: links, empty files, and names Windows or
    sha256sum can't hold."""
    files, problems = [], []
    for root, dirs, names in os.walk(folder, followlinks=False):
        rel_root = Path(root).relative_to(folder).as_posix()
        rel_root = "" if rel_root == "." else rel_root + "/"
        keep_dirs = []
        for d in sorted(dirs):
            path = Path(root) / d
            if d.startswith("."):
                continue
            if not rel_root and d == ABOUT:
                continue
            if path.is_symlink():
                problems.append(f"{rel_root}{d}/ is a link; copy the real folder in")
                continue
            keep_dirs.append(d)
        dirs[:] = keep_dirs
        for n in sorted(names):
            rel = rel_root + n
            path = Path(root) / n
            if n.startswith(".") or (not rel_root and n.startswith("MANIFEST")):
                continue
            try:
                rel.encode("utf-8")
            except UnicodeEncodeError:
                problems.append(f"{rel!r}: the name isn't valid UTF-8")
                continue
            if _BAD_NAME.search(n) or n.endswith((" ", ".")):
                problems.append(f"{rel}: the name has a character Windows or sha256sum can't keep "
                                "(\\ < > : \" | ? * or a control character), or ends in a space or dot")
            elif path.is_symlink() or not path.is_file():
                problems.append(f"{rel}: not a regular file (a link?); copy the real file in")
            elif path.stat().st_size == 0:
                problems.append(f"{rel}: empty file; remove it")
            else:
                files.append(rel)
    if problems:
        raise KitError("can't pack this folder:\n  " + "\n  ".join(problems))
    if not files:
        raise KitError(f"no files to pack in {folder} (hidden files are left out)")
    return sorted(files, key=lambda p: [c.encode("utf-8") for c in p.split("/")])


def pack_manifest_text(folder: Path, files: list[str]) -> str:
    """MANIFEST.sha256 for a packed kit: every shared file, with its path, in
    byte order. `sha256sum -c MANIFEST.sha256` checks it in the kit folder."""
    ordered = sorted(files, key=lambda p: p.encode("utf-8"))
    return "".join(f"{sha256_file(folder / f)}  {f}\n" for f in ordered)


def pack_verify(folder: Path, files: list[str]) -> bool:
    path = folder / MANIFEST
    want = pack_manifest_text(folder, files)
    have = path.read_text(encoding="utf-8") if path.exists() else ""
    if have == want:
        say(f"{MANIFEST}: {len(files)} files OK")
        return True
    say(f"{MANIFEST} doesn't match the folder; run pack again")
    return False


def _previous_pack(folder: Path) -> dict:
    try:
        with open(folder / ABOUT / "catalog.json", encoding="utf-8") as fh:
            cat = json.load(fh)
        return cat if cat.get("packed") else {}
    except (OSError, ValueError, AttributeError):
        return {}


def pack_kit(name: str, title: str, description: str, license_key: str, files: list[str]) -> dict:
    """A kit definition for a packed folder, in the shape the rest of this
    script uses (works by file, one license)."""
    return {"kit": name, "title": title, "description": description, "packed": True,
            "works": [{"n": i + 1, "file": f, "license": license_key} for i, f in enumerate(files)],
            "licenses": {license_key: PACK_LICENSES[license_key]}}


def write_pack_about(folder: Path, kit: dict, cids: dict[str, str], extra: dict) -> None:
    about = folder / ABOUT
    about.mkdir(exist_ok=True)
    key = kit["works"][0]["license"]
    lic = kit["licenses"][key]
    works = [{"n": w["n"], "file": w["file"], "bytes": (folder / w["file"]).stat().st_size,
              "sha256": sha256_file(folder / w["file"]), "ipfs": cids[w["file"]], "license": key}
             for w in kit["works"]]
    catalog = {"kit": kit["kit"], "title": kit["title"], "description": kit["description"],
               "packed": True, **extra, "license": key, "licenses": kit["licenses"], "works": works,
               "ipfs": {"profile": IPFS_PROFILE, "settings": IPFS_SETTINGS,
                        "folder": f"The kit folder's own CID is in {kit['kit']}.ipfs.json beside "
                                  "the folder: a folder can't hold its own address."}}
    _write_text(about / "catalog.json", json.dumps(catalog, indent=2, ensure_ascii=False) + "\n")
    lines = [f"# {kit['title']} ({kit['kit']})", ""]
    if kit["description"]:
        lines += [kit["description"], ""]
    lines += [f"{len(works)} files, all under {lic['name']} ({lic['url']}).", "",
              f"Check them with `sha256sum -c {MANIFEST}` in the kit folder. `catalog.json` has",
              "each file's size, SHA-256 and IPFS address (open one at `ipfs://<cid>`).", "",
              "| File | Size | IPFS |", "|---|---|---|"]
    lines += [f"| `{w['file']}` | {w['bytes']} | `{w['ipfs']}` |" for w in works]
    _write_text(about / "CATALOG.md", "\n".join(lines) + "\n")
    _write_text(about / "LICENSES.md", f"# License for {kit['kit']}\n\n## {lic['name']}\n\n"
                f"License: {lic['url']}\n\n{lic['terms']}\n\nEvery file in this kit is under this "
                "license, as stated by the person who packed it.\n")


def web_seed_urls(args, wrapper_cid: str | None) -> list[str]:
    seeds = []
    for url in args.web_seed or []:
        if not re.match(r"^https?://[^\s/]+/", url + "/"):
            raise KitError(f"--web-seed must be an http(s) URL: {url}")
        seeds.append(url if url.endswith("/") else url + "/")
    if wrapper_cid and not args.no_gateway_seeds:
        for gw in args.gateway or DEFAULT_GATEWAYS:
            if not re.match(r"^https://[^\s/]+/", gw):
                raise KitError(f"--gateway must be an https URL like https://ipfs.io/ipfs/: {gw}")
            seeds.append(gw.rstrip("/") + f"/{wrapper_cid}/")
    return list(dict.fromkeys(seeds))


def pin_wrapper(args, kit: dict, wrapper: tuple[bytes, bytes]) -> str:
    """Put the web-seed wrapper folder (one block) in Kubo and pin it, so the
    gateways in the torrent's web seeds can find it through this node."""
    cid = cid_text(wrapper[0])
    kubo = Kubo(args.ipfs_api)
    body, ctype = multipart({}, {"file": ("wrapper", wrapper[1])})
    got = kubo.call("block/put", params={"cid-codec": "dag-pb", "mhtype": "sha2-256"}, body=body,
                    headers={"Content-Type": ctype})
    if not got or got[0].get("Key") != cid:
        raise KitError(f"Kubo stored the web-seed folder as {got[0].get('Key') if got else '?'}, "
                       f"expected {cid}")
    kubo.call("pin/add", [cid], {"recursive": True, "name": kit["kit"] + "-webseed"})
    return cid


def place_for_pack(args, source: Path, name: str, env: dict) -> tuple[Path, bool]:
    """Where the kit lives: DATA_DIR/library/complete/<name> with --env-file
    (qBittorrent and Kubo only see the library), else the folder itself.
    Returns (folder, needs copying)."""
    if not env.get("DATA_DIR"):
        return source, False
    dest = Path(env["DATA_DIR"]) / "library" / "complete" / name
    if dest.resolve() == source.resolve():
        return dest, False
    if dest.exists():
        raise KitError(f"{dest} already exists. Pack that folder itself, or choose another --name.")
    return dest, True


def copy_into_library(source: Path, dest: Path, files: list[str]) -> None:
    total = sum((source / f).stat().st_size for f in files)
    dest.parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(dest.parent).free
    if free < total + (1 << 30):
        raise KitError(f"not enough room in {dest.parent}: the kit needs {total / 1e9:.2f} GB "
                       f"and {free / 1e9:.2f} GB is free (1 GB is kept spare)")
    say(f"copying {len(files)} files ({total / 1e9:.2f} GB) into {dest} ...")
    tmp = dest.with_name(f".{dest.name}.packing")
    if tmp.exists():
        shutil.rmtree(tmp)
    for f in files:
        target = tmp / f
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / f, target)
        if sha256_file(source / f) != sha256_file(target):
            raise KitError(f"the copy of {f} doesn't match the original; nothing was packed")
    tmp.rename(dest)


def pack(args, env: dict) -> int:
    """Hash a folder of openly licensed files, make a torrent with web seeds,
    seed it pinned, pin it in IPFS, so the controller lists it as a seed kit."""
    source = Path(args.pack_dir).expanduser()
    if not source.is_dir():
        raise KitError(f"{source} is not a folder")
    previous = _previous_pack(source)
    if (source / ABOUT).exists() and not previous:
        raise KitError(f"{source / ABOUT} is in the way: pack writes the kit's catalog there. "
                       "Rename it, or move it into a subfolder.")
    name = args.name or previous.get("kit") or slug(source.resolve().name)
    if not _KIT_NAME.fullmatch(name):
        raise KitError(f"--name must be lowercase letters, digits, '-' and '.', up to 80: {name}")
    license_key = args.license or previous.get("license")
    if not license_key:
        raise KitError("say which license the files are under: --license "
                       + "|".join(PACK_LICENSES) + "\n(pack only shares works you may share)")
    title = args.title or previous.get("title") or name
    description = args.description if args.description is not None else previous.get("description", "")
    files = pack_files(source)
    folder, copy = place_for_pack(args, source, name, env)
    total = sum((source / f).stat().st_size for f in files)
    say(f"{len(files)} files, {total / 1e9:.3f} GB, license {license_key}; kit {name}\n"
        f"kit folder: {folder}" + (" (copied there; the original stays as it is)" if copy else ""))
    if args.dry_run:
        for f in files[:20]:
            say(f"  {f}")
        if len(files) > 20:
            say(f"  ... and {len(files) - 20} more")
        say("dry run: nothing written")
        return 0
    if copy:
        copy_into_library(source, folder, files)

    kit = pack_kit(name, title, description, license_key, files)
    # CIDs of the works first, for about/catalog.json; then the manifest and
    # about/ files; then the whole tree, which covers about/ too.
    cids = {f: cid_text(ipfs_file(folder / f)[0]) for f in files}
    extra = {"packed_on": previous.get("packed_on") or time.strftime("%Y-%m-%d")}
    write_pack_about(folder, kit, cids, extra)
    (folder / MANIFEST).write_bytes(pack_manifest_text(folder, files).encode("utf-8"))
    if not pack_verify(folder, files):
        return 1
    tree = ipfs_tree_raw(folder, kit)
    wrapper = ipfs_wrapper(name, tree[""])
    trackers = [] if args.no_trackers else (args.tracker or DEFAULT_TRACKERS)
    seeds = web_seed_urls(args, cid_text(wrapper[0]))
    data = make_torrent(folder, kit, trackers, web_seeds=seeds)
    torrent_path = Path(args.torrent_out) if args.torrent_out else folder.parent / f"{name}.torrent"
    torrent_path.write_bytes(data)
    v1, v2 = infohashes(data)
    say(f"\nwrote {torrent_path}\n  v1 infohash {v1}\n  v2 infohash {v2}\n"
        f"  folder CID  {cid_text(tree[''][0])}\n"
        + "".join(f"  web seed    {w}\n" for w in seeds)
        + f"  magnet: {magnet(data, name, trackers, seeds)}")

    if not env.get("DATA_DIR"):
        say("\nBuilt only: with --env-file .env, pack also copies the kit into the library, seeds "
            "it and pins it in IPFS.")
        return 0
    ok = True
    if not args.no_seed:
        say("")
        ok = seed(args, kit, torrent_path, env)
    if not args.no_ipfs:
        say("")
        try:
            ipfs_add(args, kit, folder, env)
            wcid = pin_wrapper(args, kit, wrapper)
            side = ipfs_sidecar(folder, kit)
            info = json.loads(side.read_text(encoding="utf-8"))
            info["web_seed_root"] = wcid
            _write_text(side, json.dumps(info, indent=2, ensure_ascii=False) + "\n")
            say(f"pinned the web-seed folder {wcid}")
        except KuboDown as exc:
            say(f"{exc}.\nThe torrent is fine. Start Kubo with `docker compose up -d ipfs`, then run "
                f"pack again\n(nothing is copied or hashed twice into the torrent: same files, same infohash).")
            ok = False
    if ok:
        say(f"\n{name} is seeding and pinned. The controller adds it to node-manifest.json at its next\n"
            "cycle; to do that now: docker exec alexandria-controller python app.py once")
    return 0 if ok else 1


# --------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["fetch", "manifest", "verify", "torrent", "seed", "ipfs", "all",
                                        "pack"])
    ap.add_argument("pack_dir", nargs="?", metavar="FOLDER",
                    help="pack: the folder of openly licensed files to share as a kit")
    ap.add_argument("--kit", default=str(DEFAULT_KIT), help="kit definition (default: %(default)s)")
    ap.add_argument("--env-file", help="Pharos Ember .env: gives DATA_DIR, QBIT_USER, QBIT_PASS, ARCHIVE_CATEGORY")
    ap.add_argument("--out", help="kit folder (default: DATA_DIR/library/complete/<kit> with --env-file, "
                                  "else ./<kit>)")
    ap.add_argument("--refresh", action="store_true", help="download every work again")
    ap.add_argument("--dry-run", action="store_true", help="fetch: only list the links it would use")
    ap.add_argument("--url", action="append", metavar="FILE=URL",
                    help="use this link for one work (file name or number), e.g. 14=https://...")
    ap.add_argument("--pg-mirror", metavar="EPUB_BASE[,FILES_BASE]",
                    help="try this Project Gutenberg mirror first")
    ap.add_argument("--openstax-api", default=OPENSTAX_API)
    ap.add_argument("--delay", type=float, default=2.0, help="seconds between requests to one host")
    ap.add_argument("--torrent-out", help="where to write the .torrent (default: beside the kit folder)")
    ap.add_argument("--tracker", action="append", help="tracker URL (repeatable; default: a few open trackers)")
    ap.add_argument("--no-trackers", action="store_true", help="DHT and peer exchange only")
    ap.add_argument("--qbit-url", default="http://localhost:8080")
    ap.add_argument("--qbit-user")
    ap.add_argument("--qbit-pass")
    ap.add_argument("--save-path", default="/downloads/complete",
                    help="the kit's parent folder as qBittorrent sees it (default: %(default)s)")
    ap.add_argument("--category", help="default: ARCHIVE_CATEGORY from .env, else archive-seed")
    ap.add_argument("--keep-tag", default="alexandria-keep")
    ap.add_argument("--wait", type=float, default=600, help="seconds to wait for qBittorrent's check")
    ap.add_argument("--ipfs-api", default="http://127.0.0.1:5001", help="Kubo's RPC API (default: %(default)s)")
    ap.add_argument("--ipfs-library", default="/data/library",
                    help="DATA_DIR/library as Kubo sees it (default: %(default)s)")
    ap.add_argument("--ipfs-copy", action="store_true",
                    help="let Kubo keep its own copy of the files instead of reading them from the library")
    ap.add_argument("--no-ipfs", action="store_true", help="all: skip pinning the kit in Kubo")
    pk = ap.add_argument_group("pack")
    pk.add_argument("--name", help="kit name (default: the folder's name, lowercased)")
    pk.add_argument("--title", help="kit title for about/CATALOG.md (default: the name)")
    pk.add_argument("--description", help="one or two sentences on what the kit holds")
    pk.add_argument("--license", choices=sorted(PACK_LICENSES),
                    help="the license every file is under (required the first time)")
    pk.add_argument("--web-seed", action="append", metavar="URL",
                    help="an HTTP(S) folder that holds <name>/ with the same files (repeatable)")
    pk.add_argument("--gateway", action="append", metavar="URL",
                    help="IPFS gateway for web seeds (default: " + ", ".join(DEFAULT_GATEWAYS) + ")")
    pk.add_argument("--no-gateway-seeds", action="store_true", help="no IPFS gateway web seeds")
    pk.add_argument("--no-seed", action="store_true", help="pack: don't add the torrent to qBittorrent")
    args = ap.parse_args(argv)

    if args.command == "pack":
        if not args.pack_dir:
            ap.error("pack needs a folder: seedkit.py pack ./my-archive --license ...")
        try:
            return pack(args, read_env(args.env_file))
        except KitError as exc:
            say(f"error: {exc}")
            return 1
    if args.pack_dir:
        ap.error(f"{args.command} takes no folder (use --out)")
    try:
        kit = load_kit(Path(args.kit))
        env = read_env(args.env_file)
        folder = kit_dir(args, kit, env)
        trackers = [] if args.no_trackers else (args.tracker or DEFAULT_TRACKERS)
        torrent_path = Path(args.torrent_out) if args.torrent_out else folder.parent / f"{kit['kit']}.torrent"
        say(f"kit folder: {folder}")
        cmd = args.command
        if cmd in ("fetch", "all"):
            if not fetch(args, kit, folder):
                return 1
            if cmd == "fetch" or args.dry_run:
                return 0
        if cmd == "manifest":
            say(f"wrote {write_manifest(folder)}")
            return 0
        if cmd == "verify":
            return 0 if verify(folder, kit) else 1
        if cmd in ("torrent", "all"):
            if cmd == "torrent" and not verify(folder, kit):
                return 1
            data = make_torrent(folder, kit, trackers)
            torrent_path.write_bytes(data)
            v1, v2 = infohashes(data)
            say(f"\nwrote {torrent_path}\n  v1 infohash {v1}\n  v2 infohash {v2}\n"
                f"  magnet: {magnet(data, kit['kit'], trackers)}")
        if cmd in ("seed", "all"):
            if not torrent_path.exists():
                say(f"no {torrent_path}; run `torrent` first")
                return 1
            if not seed(args, kit, torrent_path, env):
                return 1
        if cmd == "ipfs" or (cmd == "all" and not args.no_ipfs):
            if cmd == "ipfs" and not verify(folder, kit):
                return 1
            say("")
            try:
                ipfs_add(args, kit, folder, env)
            except KuboDown as exc:
                say(f"{exc}.\nThe torrent is fine. Start Kubo with `docker compose up -d ipfs`, then run\n"
                    "`python seed-kits\\seedkit.py ipfs --env-file .env`.")
                return 1
        return 0
    except KitError as exc:
        say(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
