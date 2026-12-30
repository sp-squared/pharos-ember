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
  all       fetch, torrent and seed in one go

MANIFEST.sha256 is byte for byte what this pipeline gives, run in the kit folder:

  LC_ALL=C find . -maxdepth 1 -type f ! -name "MANIFEST*" -printf "%f\\n" \\
      | sort | xargs sha256sum > MANIFEST.sha256

Run `python seedkit.py --help` or see README.md.
"""
from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import math
import os
import re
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
            **({"notes": w["notes"]} if w.get("notes") else {}),
        })
    catalog = {"kit": kit["kit"], "title": kit["title"], "description": kit["description"],
               "works": works, "licenses": kit["licenses"]}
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
           "information for programs. License terms are in `LICENSES.md`.", ""]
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


def make_torrent(folder: Path, kit: dict, trackers: list[str], piece_len: int | None = None) -> bytes:
    """Hybrid v1+v2 torrent of the kit folder. No creation date, so the same
    files always give the same torrent and infohash."""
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


def magnet(torrent: bytes, name: str, trackers: list[str]) -> str:
    v1, v2 = infohashes(torrent)
    q = [f"xt=urn:btih:{v1}", f"xt=urn:btmh:1220{v2}", "dn=" + urllib.parse.quote(name)]
    q += ["tr=" + urllib.parse.quote(t, safe="") for t in trackers]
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


# --------------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["fetch", "manifest", "verify", "torrent", "seed", "all"])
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
    args = ap.parse_args(argv)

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
            return 0 if seed(args, kit, torrent_path, env) else 1
        return 0
    except KitError as exc:
        say(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
