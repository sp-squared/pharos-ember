"""`python app.py check` (doctor.py) against fakes: no network, Docker or VPN."""
import os

import pytest
import requests

import app
import archival
import doctor
from qbit import QbitError

NOW = 1_800_000_000.0
VPN_IP, HOME_IP = "198.51.100.7", "203.0.113.9"


class FakeQbit:
    def __init__(self, cfg, password_ok=True, reachable=True):
        self.password_ok, self.reachable = password_ok, reachable
        self.prefs = archival.preferences(cfg.complete_dir, cfg.incomplete_dir, 5, cfg.limits)
        self.prefs["current_network_interface"] = "tun0"
        self.cats = {cfg.category: {"name": cfg.category, "savePath": cfg.complete_dir}}
        self.tracker_ip = VPN_IP

    def login(self):
        if not self.reachable:
            raise requests.ConnectionError("refused")
        if not self.password_ok:
            raise QbitError("login failed (HTTP 401: wrong user or password)")

    def version(self):
        return "v5.1.4"

    def webapi_version(self):
        return "2.11.4"

    def preferences(self):
        return dict(self.prefs)

    def categories(self):
        return dict(self.cats)

    def server_state(self):
        return {"last_external_address_v4": self.tracker_ip}


class Resp:
    def __init__(self, status=200, text="", data=None):
        self.status_code, self.text, self._data = status, text, data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._data


class FakeHttp:
    """api.ipify.org and Kubo's RPC API."""

    def __init__(self, ip=VPN_IP, kubo=True, peers=12):
        self.ip, self.kubo_up, self.peers = ip, kubo, peers
        self.headers = {}

    def get(self, url, timeout=None):
        if self.ip is None:
            raise requests.ConnectionError("no route")
        return Resp(text=self.ip + "\n")

    def post(self, url, params=None, timeout=None):
        if not self.kubo_up:
            raise requests.ConnectionError("refused")
        path = url.split("/api/v0/", 1)[1]
        return Resp(data={"version": {"Version": "0.43.2"},
                          "id": {"ID": "12D3KooWAbCdEfGhIjKlMnOpQrStUv"},
                          "swarm/peers": {"Peers": [{}] * self.peers}}[path])


@pytest.fixture
def node(tmp_path):
    cfg = app.Config(qbit_pass="x", downloads=str(tmp_path / "dl"), state_dir=str(tmp_path / "st"))
    os.makedirs(cfg.complete_dir)
    net = tmp_path / "net" / "tun0"
    net.mkdir(parents=True)
    (net / "flags").write_text("0x1091\n")
    status = tmp_path / "reader.status"
    return cfg, tmp_path, status


def add_zim(cfg, name, mtime):
    path = os.path.join(cfg.complete_dir, name)
    with open(path, "wb") as fh:
        fh.write(b"ZIM")
    os.utime(path, (mtime, mtime))


def write_status(path, books, *, updated=NOW - 10, since=NOW - 3600, state="serving",
                 running=1, http="ok", check=60):
    lines = [f"updated={int(updated)}", f"state={state}", f"since={int(since)}",
             f"check_seconds={check}", "zim_dir=/data/complete", f"running={running}",
             f"http={http}"] + [f"book=/data/complete/{b}" for b in books]
    path.write_text("\n".join(lines) + "\n")


def run(cfg, tmp_path, status, *, qbit=None, http=None, home_ip=None, net="net"):
    out = []
    d = doctor.Doctor(cfg, report=doctor.Report(out.append), http=http or FakeHttp(),
                      qbit=qbit or FakeQbit(cfg), now=lambda: NOW,
                      net_dir=str(tmp_path / net), reader_status=str(status), env={})
    code = d.run(home_ip=home_ip)
    return code, "\n".join(out)


def test_healthy_node_passes(node):
    cfg, tmp, status = node
    add_zim(cfg, "wikipedia_en_100.zim", NOW - 7200)
    write_status(status, ["wikipedia_en_100.zim"])
    code, out = run(cfg, tmp, status, home_ip=HOME_IP)
    assert code == 0, out
    assert "FAIL" not in out and "WARN" not in out
    for words in ("tun0 is up", f"traffic leaves as {VPN_IP}", "differs from your own",
                  "only uses tun0", "trackers see", "logged in as admin", "Kubo 0.43.2",
                  "12 peer(s)", "serving 1 ZIM book(s)"):
        assert words in out, words


def test_leak_to_own_ip_fails(node):
    cfg, tmp, status = node
    write_status(status, [], state="empty", running=0, http="none")
    code, out = run(cfg, tmp, status, home_ip=VPN_IP)
    assert code == 1
    assert f"FAIL  {VPN_IP} is your own public IP" in out


def test_trackers_seeing_home_ip_fails(node):
    cfg, tmp, status = node
    q = FakeQbit(cfg)
    q.tracker_ip = HOME_IP
    write_status(status, [], state="empty", running=0, http="none")
    code, out = run(cfg, tmp, status, qbit=q, home_ip=HOME_IP)
    assert code == 1 and "your own IP" in out


def test_tunnel_missing_and_unbound(node):
    cfg, tmp, status = node
    q = FakeQbit(cfg)
    q.prefs["current_network_interface"] = ""
    write_status(status, [], state="empty", running=0, http="none")
    code, out = run(cfg, tmp, status, qbit=q, http=FakeHttp(ip=None), net="nothing")
    assert code == 1
    assert "FAIL  no tun0" in out
    assert "FAIL  no answer from https://api.ipify.org" in out
    assert "WARN  qBittorrent isn't bound to tun0 yet" in out


def test_wrong_password_and_unreachable(node):
    cfg, tmp, status = node
    write_status(status, [], state="empty", running=0, http="none")
    code, out = run(cfg, tmp, status, qbit=FakeQbit(cfg, password_ok=False))
    assert code == 1 and "login as admin refused" in out and "--force-recreate qbittorrent" in out
    code, out = run(cfg, tmp, status, qbit=FakeQbit(cfg, reachable=False))
    assert code == 1 and "not reachable at http://localhost:8080" in out


def test_settings_drift_is_a_warning(node):
    cfg, tmp, status = node
    q = FakeQbit(cfg)
    q.prefs["max_ratio_enabled"] = True
    q.cats = {}
    write_status(status, [], state="empty", running=0, http="none")
    code, out = run(cfg, tmp, status, qbit=q)
    assert code == 0
    assert "WARN  1 setting(s) differ from the node's: max_ratio_enabled" in out
    assert "WARN  no archive-seed category yet" in out


def test_kubo_down(node):
    cfg, tmp, status = node
    write_status(status, [], state="empty", running=0, http="none")
    code, out = run(cfg, tmp, status, http=FakeHttp(kubo=False))
    assert code == 1 and "FAIL  RPC API at http://localhost:5001 not reachable" in out


def test_without_vpn_only_warns(node):
    cfg, tmp, status = node
    cfg.qbit_url = "http://qbittorrent:8080"
    write_status(status, [], state="empty", running=0, http="none")
    code, out = run(cfg, tmp, status, http=FakeHttp(kubo=False), net="nothing")
    assert code == 0, out
    assert "WARN  running without the VPN" in out
    assert "IPFS_API_URL=http://ipfs:5001" in out


@pytest.mark.parametrize("setup, level, words", [
    # no books anywhere yet
    (lambda cfg, st: write_status(st, [], state="empty", running=0, http="none"),
     "WARN", "no finished ZIM books yet"),
    # a book finished a moment ago: the reader picks it up on its next check
    (lambda cfg, st: (add_zim(cfg, "new.zim", NOW - 20), write_status(st, [], state="empty",
                                                                     running=0, http="none")),
     "WARN", "reloads within 60 s"),
    # finished an hour ago and still not served
    (lambda cfg, st: (add_zim(cfg, "old.zim", NOW - 3600), write_status(st, [], state="empty",
                                                                       running=0, http="none")),
     "FAIL", "hasn't reloaded"),
    # the reader stopped writing
    (lambda cfg, st: write_status(st, [], state="empty", updated=NOW - 900),
     "FAIL", "last reported 15 min ago"),
    # kiwix-serve doesn't answer long after its start
    (lambda cfg, st: (add_zim(cfg, "a.zim", NOW - 7200), write_status(st, ["a.zim"], http="fail")),
     "FAIL", "doesn't answer on its port"),
    # ...but just after a reload that's expected
    (lambda cfg, st: (add_zim(cfg, "a.zim", NOW - 7200),
                      write_status(st, ["a.zim"], http="fail", since=NOW - 20)),
     "PASS", "serving 1 ZIM book(s)"),
    # a removed book is dropped on the next check
    (lambda cfg, st: write_status(st, ["gone.zim"], updated=NOW - 30),
     "WARN", "reloads within 60 s"),
    (lambda cfg, st: write_status(st, [], state="stopped", running=0),
     "FAIL", "shutting down"),
])
def test_kiwix_reader_states(node, setup, level, words):
    cfg, tmp, status = node
    setup(cfg, status)
    _, out = run(cfg, tmp, status)
    kiwix = out.split("Kiwix reader", 1)[1]
    assert f"{level}  " in kiwix and words in kiwix, kiwix


def test_no_reader_status(node):
    cfg, tmp, status = node
    code, out = run(cfg, tmp, status)
    assert code == 1 and "no status from the reader" in out


def test_books_in_subfolders_match(node):
    cfg, tmp, status = node
    os.makedirs(os.path.join(cfg.complete_dir, "kit"))
    add_zim(cfg, "kit/book one.zim", NOW - 7200)
    write_status(status, ["kit/book one.zim"])
    code, out = run(cfg, tmp, status)
    assert code == 0 and "serving 1 ZIM book(s)" in out


def test_read_status_parses_books(tmp_path):
    p = tmp_path / "s"
    p.write_text("updated=5\nbook=/data/complete/a.zim\nbook=/data/complete/b c.zim\nnonsense\n")
    st = doctor.read_status(str(p))
    assert st["updated"] == "5" and st["book"] == ["/data/complete/a.zim", "/data/complete/b c.zim"]
    assert doctor.read_status(str(tmp_path / "missing")) is None


def test_app_routes_check(monkeypatch, tmp_path):
    seen = {}

    def fake_main(cfg, args):
        seen["args"] = args
        return 0

    monkeypatch.setattr(doctor, "main", fake_main)
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    assert app.main(["--check", "--home-ip", HOME_IP]) == 0
    assert seen["args"] == ["--home-ip", HOME_IP]
    assert app.main(["check"]) == 0 and seen["args"] == []


def test_settings_are_shared_with_setup_script():
    prefs = archival.preferences("/d/complete", "/d/incomplete", 3, {"dl_limit": 5})
    assert prefs["max_ratio_enabled"] is False and prefs["max_active_downloads"] == 3
    assert prefs["dl_limit"] == 5 and "listen_port" not in prefs
    assert archival.needs_no_limit([
        {"hash": "a", "ratio_limit": 2.0}, {"hash": "b", "ratio_limit": -1,
                                            "seeding_time_limit": -1}]) == ["a"]


def test_controller_pins_share_limits_at_start(tmp_path):
    cfg = app.Config(qbit_pass="x", downloads=str(tmp_path / "dl"), state_dir=str(tmp_path / "st"))

    class Q:
        prefs, pinned = {}, []

        def ensure_category(self, name, path):
            pass

        def set_preferences(self, prefs):
            self.prefs.update(prefs)

        def torrents(self, category=None):
            return [{"hash": "a" * 40, "category": cfg.category, "ratio_limit": 2.0},
                    {"hash": "b" * 40, "category": cfg.category, "ratio_limit": -1}]

        def set_share_limits(self, hashes, limit):
            self.pinned.append((hashes, limit))

    q = Q()
    alloc = app.Allocator(cfg, q)
    alloc.configure_qbit()
    assert q.pinned == [(["a" * 40], -1)]
    assert q.prefs["dht"] is True and q.prefs["bypass_local_auth"] is False
    assert "listen_port" not in q.prefs and "current_network_interface" not in q.prefs


def test_controller_opens_reader_status_folder(tmp_path):
    """The reader runs as an unprivileged user and Docker makes the shared
    volume owned by root, so the controller opens it (1777) before the reader starts."""
    folder = tmp_path / "reader-status"
    folder.mkdir(mode=0o755)
    assert app.open_reader_status_dir(str(folder)) is True
    assert (folder.stat().st_mode & 0o7777) == 0o1777
    assert app.open_reader_status_dir(str(folder)) is True          # already open: no change
    assert app.open_reader_status_dir(str(tmp_path / "missing")) is False
