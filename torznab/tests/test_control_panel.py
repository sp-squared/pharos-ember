"""The control panel (/status), the search inside Kiwix books, and alerts.

Fakes stand in for the Kiwix reader and Gluetun's control server (small
HTTP servers on 127.0.0.1) and for the alert services (a recording session),
so nothing here reaches the network.
"""
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree as ET

import pytest
import requests

import alerts
import app
import kiwix_search
import node_status
from test_search import get, lib_dir  # noqa: F401  (fixture)
from test_torznab import SOURCES, FakeSession

GB = 1024 ** 3
WIKI = "11111111-2222-3333-4444-555555555555"
FRENCH = "66666666-7777-8888-9999-000000000000"
NOINDEX = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

CATALOG = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/">
  <entry><id>urn:uuid:{WIKI}</id><title>Wikibooks</title><language>eng</language>
    <name>wikibooks_en_all</name>
    <link rel="http://opds-spec.org/image/thumbnail" href="/catalog/v2/illustration/{WIKI}/?size=48" type="image/png"/>
    <link type="text/html" href="/content/wikibooks_en_all_maxi_2026-11" /></entry>
  <entry><id>urn:uuid:{FRENCH}</id><title>Gutenberg <![CDATA[<fr>]]></title><language>fra</language>
    <name>gutenberg_fr_all</name><link type="text/html" href="/content/gutenberg_fr_all_2026-10" /></entry>
  <entry><id>urn:uuid:{NOINDEX}</id><title>No index</title><language>eng</language>
    <link type="text/html" href="/content/noindex" /></entry>
  <entry><id>not-a-uuid</id><title>Broken</title></entry>
</feed>"""


def results(items, total):
    body = "".join(
        f"<item><title>{t}</title><link>{link}</link><description>{d}...</description>"
        f"<book><title>Wikibooks</title></book><wordCount>120</wordCount></item>"
        for t, link, d in items)
    return (f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"
     xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>Search: x</title>
<opensearch:totalResults>{total}</opensearch:totalResults>{body}</channel></rss>""").encode()


class Fake(BaseHTTPRequestHandler):
    """Routes: {path: (status, body bytes or a callable(query) -> (status, body))}."""
    routes: dict = {}
    seen: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parts.query)
        self.seen.append((parts.path, query))
        route = self.routes.get(parts.path, (404, b"{}"))
        status, body = route(query) if callable(route) else route
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(routes):
    handler = type("H", (Fake,), {"routes": routes, "seen": []})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", handler.seen


def kiwix_search_route(query):
    book = query.get("books.id", [""])[0]
    if book == WIKI:
        return 200, results([("Euclidean <b>geometry</b>",
                              "/content/wikibooks_en_all_maxi_2026-11/Euclidean_geometry",
                              "In <b>geometry</b> the elements &amp; axioms"),
                             ("Bad link", "javascript:alert(1)", "x"),
                             ("Other", "https://evil.example/content/x", "y")], 42)
    if book == FRENCH:
        return 200, b"<rss><channel><item><title>broken"            # not well-formed
    return 400, b"no full-text index"


@pytest.fixture
def kiwix():
    srv, url, seen = serve({"/catalog/v2/entries": (200, CATALOG.encode()),
                            "/search": kiwix_search_route})
    yield url, seen
    srv.shutdown()


@pytest.fixture
def gluetun():
    routes = {"/v1/vpn/status": (200, b'{"status":"running"}'),
              "/v1/publicip/ip": (200, json.dumps({"public_ip": "203.0.113.7", "city": "Phoenix",
                                                   "country": "United States",
                                                   "organization": "<Mullvad>"}).encode()),
              "/v1/portforward": (401, b"")}
    srv, url, seen = serve(routes)
    yield url, routes
    srv.shutdown()


SNAPSHOT = {
    "schema": "pharos-ember/node-status/1", "updated": 0, "interval": 3600,
    "storage": {"quota": 500 * GB, "allocated": 120 * GB, "min_free": 20 * GB,
                "disk_free": 800 * GB, "disk_total": 2000 * GB, "imported": 0,
                "by_status": {"seeding": {"count": 3, "bytes": 100 * GB},
                              "downloading": {"count": 1, "bytes": 20 * GB},
                              "candidate": {"count": 90, "bytes": 0}},
                "by_kind": {"kiwix": {"count": 2, "bytes": 90 * GB},
                            "ia": {"count": 2, "bytes": 30 * GB}}},
    "finished": 3,
    "rarest": [{"ih": "a" * 40, "name": "Lost <script>alert(1)</script> lectures", "size": 4 * GB,
                "kind": "ia", "seeders_at_pickup": 0, "seeders_now": 1, "connected": 2,
                "completed_at": 1_700_000_000, "keep": False}],
    "rescues": [{"ih": "a" * 40, "name": "Lost lectures", "size": 4 * GB,
                 "seeders_at_pickup": 0, "completed_at": 1_700_000_000}],
    "swarm": {"seeds": 5, "leechers": 3, "up": 2_000_000, "down": 0, "with_peers": 2,
              "torrents": 4},
    "peers": [{"name": "library-box", "trust": "mirror", "last_ok_at": 1_700_000_000,
               "items": 12, "bytes": GB, "error": None, "stale": True, "also_here": 4}],
    "federation": {"publish": False, "address": None, "published_at": None},
    "last_run": {"at": 0, "added": {"count": 2, "names": ["x", "y"]}},
}


@pytest.fixture
def site(tmp_path, monkeypatch, lib_dir, kiwix, gluetun):  # noqa: F811
    import time
    status_file = tmp_path / "controller" / "node-status.json"
    status_file.parent.mkdir()
    status_file.write_text(json.dumps({**SNAPSHOT, "updated": time.time() - 120}))
    src = tmp_path / "sources.txt"
    src.write_text(SOURCES)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOURCES_FILE", str(src))
    monkeypatch.setenv("LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("STATUS_FILE", str(status_file))
    monkeypatch.setenv("KIWIX_INTERNAL_URL", kiwix[0])
    monkeypatch.setenv("VPN_STATUS_URL", gluetun[0])
    monkeypatch.setenv("READER_URL", "http://pharos-ember:8081")
    node = app.Node(app.Settings(), http=FakeSession())
    node.refresh_once()
    node.library.scan()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(node))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", node
    srv.shutdown()


# ------------------------------------------------------------ Kiwix search
def test_parse_catalog_keeps_only_real_books():
    books = kiwix_search.parse_catalog(CATALOG.encode())
    assert [b["id"] for b in books] == [WIKI, FRENCH, NOINDEX]
    assert books[0] == {"id": WIKI, "name": "wikibooks_en_all", "title": "Wikibooks", "lang": "eng",
                        "path": "/content/wikibooks_en_all_maxi_2026-11"}


def test_search_page_includes_articles_inside_zims(site, kiwix):
    base, _ = site
    status, headers, body = get(base + "/search?q=geometry")
    assert status == 200
    page = body.decode()
    assert "Inside the Kiwix books" in page
    # straight to the article in the reader, as the browser reaches it
    assert ('href="http://pharos-ember:8081/content/wikibooks_en_all_maxi_2026-11/'
            'Euclidean_geometry"') in page
    assert "In geometry the elements &amp; axioms" in page               # snippet text, escaped
    assert "javascript:" not in page and "evil.example" not in page      # only /content/ links
    assert "All 42 results in Wikibooks" in page
    # each book searched on its own (kiwix-serve won't mix languages); the
    # French book's broken reply and the book with no index are skipped
    searched = [q["books.id"][0] for p, q in kiwix[1] if p == "/search"]
    assert sorted(searched) == sorted([WIKI, FRENCH, NOINDEX])
    assert all(q["format"] == ["xml"] for p, q in kiwix[1] if p == "/search")


def test_no_query_no_kiwix_search(site, kiwix):
    base, _ = site
    _, _, body = get(base + "/")
    assert b"Inside the Kiwix books" not in body
    assert not [p for p, q in kiwix[1] if p == "/search"]
    _, _, body = get(base + "/search?q=geometry&where=catalog")
    assert b"Inside the Kiwix books" not in body


def test_reader_down_is_said_plainly(site):
    base, node = site
    node.kiwix = kiwix_search.KiwixSearch("http://127.0.0.1:9", timeout=1)
    _, _, body = get(base + "/search?q=geometry")
    assert b"answering, so the text inside its books wasn" in body
    assert b"On this node" in body                       # the rest of the page still works


# ------------------------------------------------------------ status page
def test_status_page(site):
    base, _ = site
    status, headers, body = get(base + "/status")
    page = body.decode()
    assert status == 200 and headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert "Connected" in page and "203.0.113.7" in page and "Phoenix" in page
    assert "&lt;Mullvad&gt;" in page and "<Mullvad>" not in page
    assert "No forwarded port" in page            # that route refused: shown as none, no error
    assert "120.0 GB" in page and "500.0 GB" in page and "Kiwix libraries" in page
    assert "Lost &lt;script&gt;" in page and "<script>" not in page
    assert "8 " in page and "BitTorrent peers connected" in page
    assert "library-box" in page and "stale" in page
    assert "Not sent anywhere" in page
    assert "Controller last checked 2 minutes ago" in page
    _, _, search = get(base + "/")
    assert b'href="/status"' in search


def test_status_json_and_vpn_states(site, gluetun):
    base, node = site
    _, headers, body = get(base + "/status.json")
    data = json.loads(body)
    assert data["vpn"]["state"] == "up" and data["vpn"]["public_ip"] == "203.0.113.7"
    assert data["node"]["storage"]["quota"] == 500 * GB
    assert data["alerts"] == {"channels": [], "events": ["rescue", "disk", "vpn"], "recent": []}

    gluetun[1]["/v1/vpn/status"] = (200, b'{"status":"stopped"}')
    assert node.vpn.check(fresh=True)["state"] == "down"
    gluetun[1]["/v1/vpn/status"] = (401, b"")
    assert node.vpn.check(fresh=True)["state"] == "refused"
    _, _, body = get(base + "/status")
    assert b"Gluetun asked for a key" in body
    node.vpn = node_status.VpnCheck("http://127.0.0.1:9", timeout=1)
    assert node.vpn.check()["state"] == "unreachable"
    assert node_status.VpnCheck("").check()["state"] == "off"


def test_status_without_controller_file(site, tmp_path):
    base, node = site
    node.settings.status_file = str(tmp_path / "missing.json")
    status, _, body = get(base + "/status")
    assert status == 200 and b"No status from the archive controller yet" in body


def test_alerts_rss(site):
    base, node = site
    node.monitor.raise_alert("disk", "disk space is low", "12 GB & falling <fast>")
    status, headers, body = get(base + "/alerts.rss")
    assert status == 200 and headers["Content-Type"].startswith("application/rss+xml")
    item = ET.fromstring(body).find("channel/item")
    assert item.findtext("title") == "Pharos Ember: disk space is low"
    assert item.findtext("description") == "12 GB & falling <fast>"


# ------------------------------------------------------------ alerts
class Recorder:
    def __init__(self, fail=()):
        self.calls, self.fail = [], fail

    def _do(self, method, url, **kw):
        self.calls.append((method, url, kw))

        class R:
            status_code = 500

            def raise_for_status(_):
                if any(f in url for f in self.fail):
                    raise requests.HTTPError("boom", response=R())
        return R()

    def post(self, url, **kw):
        return self._do("POST", url, **kw)

    def put(self, url, **kw):
        return self._do("PUT", url, **kw)


def monitor(tmp_path, env=None, vpn=None, snap=None, disk=None, http=None, clock=None):
    settings = alerts.AlertSettings.from_env((env or {}).get)
    clock = clock or {"t": 1_000_000.0}
    state = {"vpn": vpn or {"state": "up"}, "snap": snap, "disk": disk}
    m = alerts.Monitor(settings, str(tmp_path / "alerts.json"), vpn=lambda: state["vpn"],
                       snapshot=lambda: state["snap"], disk=lambda: state["disk"],
                       http=http or Recorder(), now=lambda: clock["t"])
    return m, state, clock


ALL = {"ALERT_NTFY_URL": "https://ntfy.example/sub/my-topic", "ALERT_NTFY_TOKEN": "tk_1",
       "ALERT_GOTIFY_URL": "https://gotify.example/", "ALERT_GOTIFY_TOKEN": "gt",
       "ALERT_MATRIX_HOMESERVER": "https://matrix.example", "ALERT_MATRIX_ROOM": "!room:matrix.example",
       "ALERT_MATRIX_TOKEN": "mx", "ALERT_WEBHOOK_URL": "https://hooks.example/x"}


def test_off_by_default_nothing_sent(tmp_path):
    http = Recorder()
    m, state, _ = monitor(tmp_path, http=http, vpn={"state": "down"})
    for _ in range(3):
        m.round()
    assert http.calls == []                                     # no URL set: nothing goes out
    assert [a["title"] for a in m.history()] == ["Pharos Ember: VPN is down"]
    assert json.loads((tmp_path / "alerts.json").read_text())["history"]


def test_every_channel_gets_the_alert(tmp_path):
    http = Recorder()
    m, _, _ = monitor(tmp_path, env=ALL, http=http)
    a = m.raise_alert("vpn", "VPN is down", "Gluetun isn't answering", urgent=True)
    assert a.sent == ["ntfy", "Gotify", "Matrix", "webhook"] and a.failed == []
    (_, ntfy_url, ntfy), (_, gotify_url, gotify), (method, matrix_url, matrix), (_, hook_url, hook) = http.calls
    assert ntfy_url == "https://ntfy.example/sub"                # JSON publish to the server
    assert ntfy["json"]["topic"] == "my-topic" and ntfy["json"]["priority"] == 4
    assert ntfy["headers"] == {"Authorization": "Bearer tk_1"}
    assert gotify_url == "https://gotify.example/message"
    assert gotify["headers"] == {"X-Gotify-Key": "gt"} and gotify["json"]["priority"] == 8
    assert method == "PUT" and matrix_url.startswith(
        "https://matrix.example/_matrix/client/v3/rooms/%21room%3Amatrix.example/send/m.room.message/")
    assert matrix["json"]["body"].startswith("Pharos Ember: VPN is down\n")
    assert hook["json"]["event"] == "vpn" and hook["json"]["content"] == hook["json"]["text"]


def test_failed_send_is_recorded_without_the_url(tmp_path):
    m, _, _ = monitor(tmp_path, env=ALL, http=Recorder(fail=("ntfy.example",)))
    a = m.raise_alert("disk", "x", "y")
    assert a.failed == ["ntfy: HTTP 500"] and "ntfy" not in a.sent and len(a.sent) == 3


def test_bad_url_turns_channel_off(tmp_path):
    s = alerts.AlertSettings.from_env({"ALERT_WEBHOOK_URL": "file:///etc/passwd",
                                       "ALERT_NTFY_URL": "ntfy.sh/topic",
                                       "ALERT_GOTIFY_URL": "https://g.example"}.get)
    assert s.channels() == []                   # gotify without its token is off too


def test_vpn_alert_after_checks_in_a_row_and_back(tmp_path):
    http = Recorder()
    m, state, clock = monitor(tmp_path, env={"ALERT_WEBHOOK_URL": "https://h.example"}, http=http)
    state["vpn"] = {"state": "unreachable"}
    assert m.round() == [] and m.round() == []
    assert [a.title for a in m.round()] == ["Pharos Ember: VPN is down"]
    clock["t"] += 600
    assert m.round() == []                                       # once, not every minute
    state["vpn"] = {"state": "up", "city": "Phoenix", "country": "United States"}
    back = m.round()
    assert [a.title for a in back] == ["Pharos Ember: VPN is back"]
    assert "Phoenix, United States" in back[0].message
    assert m.round() == []
    state["vpn"] = {"state": "down"}
    m.round()
    state["vpn"] = {"state": "up"}
    assert m.round() == []                    # a blip under ALERT_VPN_CHECKS never alerted
    state["vpn"] = {"state": "refused"}
    assert [m.round() for _ in range(5)] == [[]] * 5           # not checked: no alert


def test_rescue_alerts_only_for_new_rare_finishes(tmp_path):
    rescues = [{"ih": "a" * 40, "name": "Old one", "size": GB, "seeders_at_pickup": 1}]
    m, state, _ = monitor(tmp_path, snap={"rescues": rescues})
    assert m.round() == []                                       # first look: learns, no flood
    state["snap"] = {"rescues": [
        {"ih": "b" * 40, "name": "Lost lectures", "size": 4 * GB, "seeders_at_pickup": 0},
        {"ih": "c" * 40, "name": "Fairly rare", "size": GB, "seeders_at_pickup": 3},
        {"ih": "d" * 40, "name": "One seed", "size": GB, "seeders_at_pickup": 1}] + rescues}
    got = m.round()
    assert [a.title for a in got] == ["Pharos Ember: rescued an archive no one else was seeding",
                                      "Pharos Ember: rescued a 1-seed archive"]
    assert "Lost lectures (4.0 GB)" in got[0].message
    assert m.round() == []                                       # each one once
    # a fresh alerts file must not replay everything already rescued
    m2, _, _ = monitor(tmp_path / "other", snap=state["snap"])
    assert m2.round() == []


def test_many_rescues_are_summarized(tmp_path):
    m, state, _ = monitor(tmp_path, snap={"rescues": []})
    m.round()
    state["snap"] = {"rescues": [{"ih": f"{i:040x}", "name": f"r{i}", "size": GB,
                                  "seeders_at_pickup": 1} for i in range(8)]}
    titles = [a.title for a in m.round()]
    assert len(titles) == 6 and titles[-1] == "Pharos Ember: rescued 3 more rare archives"


def test_disk_and_quota_alerts(tmp_path):
    snap = {"storage": {"min_free": 20 * GB, "quota": 100 * GB, "allocated": 50 * GB}}
    m, state, clock = monitor(tmp_path, snap=snap, disk=(100 * GB, 1000 * GB))
    assert m.round() == []
    state["disk"] = (35 * GB, 1000 * GB)                         # under 2 x MIN_FREE_GB
    assert [a.title for a in m.round()] == ["Pharos Ember: disk space is low"]
    assert m.round() == []
    clock["t"] += 25 * 3600                                      # ALERT_REPEAT_HOURS later
    assert [a.title for a in m.round()] == ["Pharos Ember: disk space is low"]
    state["disk"] = (60 * GB, 1000 * GB)
    m.round()
    state["disk"] = None                                         # mount without a size: the
    snap["storage"]["disk_free"] = 30 * GB                       # controller's number is used
    assert [a.title for a in m.round()] == ["Pharos Ember: disk space is low"]
    snap["storage"]["allocated"] = 96 * GB
    assert [a.title for a in m.round()] == ["Pharos Ember: storage quota nearly full"]


def test_disk_floor_alert_from_the_controller(tmp_path):
    snap = {"storage": {}, "last_run": {"disk_low": "library folder 8.00 GB free; floor 10.00 GB"}}
    m, state, _ = monitor(tmp_path, snap=snap)
    got = m.round()
    assert [a.title for a in got] == ["Pharos Ember: downloads stopped: disk nearly full"]
    assert "8.00 GB free" in got[0].message and got[0].urgent
    assert m.round() == []
    state["snap"] = {"storage": {}, "last_run": {"disk_low": None}}
    m.round()
    state["snap"] = snap
    assert len(m.round()) == 1                    # a new time under the floor is a new alert


def test_status_page_shows_the_disk_floor(site):
    base, node = site
    import json as _json
    path = node.settings.status_file
    data = _json.loads(open(path).read())
    data["storage"]["disk_floor"] = 10 * GB
    data["last_run"]["disk_low"] = "library folder 8.00 GB free; floor 10.00 GB"
    open(path, "w").write(_json.dumps(data))
    _, _, body = get(base + "/status")
    assert b"Downloads stopped at the disk floor (library folder 8.00 GB free" in body
    assert b"stops downloads under 10.0 GB" in body


def test_events_can_be_turned_off(tmp_path):
    m, state, _ = monitor(tmp_path, env={"ALERT_EVENTS": "rescue", "ALERT_DISK_FREE_GB": "500"},
                          vpn={"state": "down"}, disk=(10 * GB, 100 * GB))
    assert [m.round() for _ in range(4)] == [[]] * 4
    assert m.s.disk_free_gb == 500


def test_gluetun_role_opens_only_the_status_routes():
    """gluetun/control-server.toml: the three GETs VpnCheck uses, nothing that
    changes Gluetun (Gluetun denies every route no role lists)."""
    import os
    import tomllib
    path = os.path.join(os.path.dirname(__file__), "..", "..", "gluetun", "control-server.toml")
    with open(path, "rb") as fh:
        roles = tomllib.load(fh)["roles"]
    assert len(roles) == 1 and set(roles[0]) == {"name", "routes", "auth"}
    assert roles[0]["auth"] == "none"
    assert sorted(roles[0]["routes"]) == ["GET /v1/portforward", "GET /v1/publicip/ip",
                                          "GET /v1/vpn/status"]
