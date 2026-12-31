"""The real Qbit client and allocator against a mocked qBittorrent Web API
served over HTTP (stdlib server; no network, no qBittorrent needed)."""
import json
import threading
import urllib.parse
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import app
from conftest import GB, make_torrent
from qbit import Qbit, QbitError
from torrentmeta import TorrentInfo


class FakeQbitServer:
    def __init__(self, password="secret", v5=True):
        self.password, self.v5 = password, v5
        self.torrents, self.categories, self.prefs, self.calls = {}, {}, {}, []
        self.sessions, self.expire_next = set(), False
        server = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code=200, body=b"", ctype="text/plain", cookie=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                if cookie:
                    self.send_header("Set-Cookie", f"SID={cookie}; HttpOnly; path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _form(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                ctype = self.headers.get("Content-Type", "")
                if ctype.startswith("multipart/"):
                    msg = BytesParser(policy=HTTP).parsebytes(
                        f"Content-Type: {ctype}\r\n\r\n".encode() + raw)
                    fields, files = {}, {}
                    for part in msg.iter_parts():
                        name = part.get_param("name", header="content-disposition")
                        if part.get_filename():
                            files[name] = part.get_payload(decode=True)
                        else:
                            fields[name] = part.get_payload(decode=True).decode()
                    return fields, files
                return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}, {}

            def _authed(self):
                sid = None
                for c in (self.headers.get("Cookie") or "").split(";"):
                    if c.strip().startswith("SID="):
                        sid = c.strip()[4:]
                if server.expire_next:
                    server.expire_next = False
                    server.sessions.clear()
                return sid in server.sessions

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def _handle(self, method):
                url = urllib.parse.urlsplit(self.path)
                path = url.path.removeprefix("/api/v2/")
                server.calls.append(path)
                if path == "auth/login":
                    form, _ = self._form()
                    if form.get("password") == server.password:
                        sid = f"s{len(server.sessions) + 1}"
                        server.sessions.add(sid)
                        return self._reply(204 if server.v5 else 200, b"" if server.v5 else b"Ok.",
                                           cookie=sid)
                    return self._reply(401 if server.v5 else 200, b"" if server.v5 else b"Fails.")
                if not self._authed():
                    return self._reply(403, b"Forbidden")
                form, files = self._form() if method == "POST" else ({}, {})
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                if path == "app/version":
                    return self._reply(body=b"v5.1.2")
                if path == "app/setPreferences":
                    server.prefs.update(json.loads(form["json"]))
                    return self._reply()
                if path == "torrents/categories":
                    return self._reply(body=json.dumps(server.categories).encode(),
                                       ctype="application/json")
                if path in ("torrents/createCategory", "torrents/editCategory"):
                    server.categories[form["category"]] = {"name": form["category"],
                                                           "savePath": form["savePath"]}
                    return self._reply()
                if path == "torrents/info":
                    items = [t for t in server.torrents.values()
                             if "category" not in q or t["category"] == q["category"]]
                    return self._reply(body=json.dumps(items).encode(), ctype="application/json")
                if path == "torrents/add":
                    for data in files.values():
                        info = TorrentInfo.from_bytes(data)
                        server.torrents[info.infohash] = {
                            "hash": info.infohash, "name": info.name, "size": info.total_size,
                            "total_size": info.total_size, "amount_left": info.total_size,
                            "completed": 0, "progress": 0, "num_complete": 0,
                            "category": form["category"], "tags": form.get("tags", ""),
                            "save_path": form["savepath"], "added_on": len(server.torrents) + 1,
                            "state": "stalledDL"}
                    return self._reply(body=b"Ok.")
                state_paths = {"torrents/stop": "stoppedDL", "torrents/start": "downloading"}
                if not server.v5:
                    state_paths = {"torrents/pause": "pausedDL", "torrents/resume": "downloading"}
                if path in state_paths:
                    for h in form["hashes"].split("|"):
                        server.torrents[h]["state"] = state_paths[path]
                    return self._reply()
                if path == "torrents/delete":
                    for h in form["hashes"].split("|"):
                        server.torrents.pop(h, None)
                    return self._reply()
                return self._reply(404, b"Not Found")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def server():
    s = FakeQbitServer()
    yield s
    s.close()


def test_login_wrong_password(server):
    with pytest.raises(QbitError):
        Qbit(server.url, "admin", "nope").login()


def test_login_old_style_ok_and_fails():
    s = FakeQbitServer(v5=False)
    try:
        Qbit(s.url, "admin", "secret").login()
        with pytest.raises(QbitError):
            Qbit(s.url, "admin", "nope").login()
    finally:
        s.close()


def test_session_expiry_logs_in_again(server):
    qb = Qbit(server.url, "admin", "secret")
    qb.login()
    server.expire_next = True
    assert qb.version() == "v5.1.2"
    assert server.calls.count("auth/login") == 2


def test_stop_falls_back_to_pause_on_qbittorrent_4():
    s = FakeQbitServer(v5=False)
    try:
        qb = Qbit(s.url, "admin", "secret")
        qb.login()
        s.torrents["aa" * 20] = {"hash": "aa" * 20, "state": "downloading", "category": ""}
        qb.stop(["aa" * 20])
        assert s.torrents["aa" * 20]["state"] == "pausedDL"
        qb.start(["aa" * 20])
        assert s.torrents["aa" * 20]["state"] == "downloading"
    finally:
        s.close()


class Http:
    headers = {}

    def __init__(self, files):
        self.files = files

    def get(self, url, params=None, timeout=None):
        class R:
            content = self.files[url]

            def raise_for_status(self):
                pass
        return R()


def test_full_cycle_over_http(server, tmp_path):
    files = {f"https://open.example/{n}.torrent": make_torrent(n, s * GB)
             for n, s in (("wiki", 3), ("books", 2), ("too-big", 9))}
    feeds = tmp_path / "feeds.txt"
    feeds.write_text("# open collections\n" + "\n".join(files) + "\n")
    cfg = app.Config(qbit_url=server.url, qbit_pass="secret", feeds_file=str(feeds),
                     state_dir=str(tmp_path / "state"), downloads=str(tmp_path / "dl"),
                     max_storage=6 * GB, min_free=0)
    qb = Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass)
    qb.login()
    alloc = app.Allocator(cfg, qb, http=Http(files), disk_free=lambda: 100 * GB,
                          state_free=lambda: 100 * GB)
    alloc.seeders = lambda ih, tr: 0
    summary = alloc.run_once()
    assert sorted(summary["added"]) == ["books", "wiki"]
    assert server.prefs["max_ratio_enabled"] is False and server.prefs["max_seeding_time"] == -1
    assert server.categories["archive-seed"]["savePath"].endswith("complete")
    assert {t["category"] for t in server.torrents.values()} == {"archive-seed"}
    assert (tmp_path / "dl" / "library.xml").exists()

    # finish one, lower the quota: default stops the unfinished one, deletes nothing
    wiki = next(t for t in server.torrents.values() if t["name"] == "wiki")
    wiki.update(progress=1, amount_left=0, completed=wiki["total_size"], state="stalledUP")
    cfg.max_storage = 4 * GB
    summary = alloc.run_once()
    assert summary["over_quota"] == ["books"]
    assert len(server.torrents) == 2
    books = next(t for t in server.torrents.values() if t["name"] == "books")
    assert books["state"] == "stoppedDL"
    assert alloc.db.get(wiki["hash"])["status"] == "seeding"
    assert alloc.db.get(books["hash"])["status"] == "stopped"

    cfg.max_storage = 10 * GB
    assert alloc.run_once()["restarted"] == ["books"]
    assert books["state"] == "downloading" or server.torrents[books["hash"]]["state"] == "downloading"
