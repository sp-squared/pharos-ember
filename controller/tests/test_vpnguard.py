"""The VPN guard (vpnguard.py) and the start-up credential check, with a fake
qBittorrent, a fake Gluetun health server and a fake clock."""
import requests
import pytest

import app
import vpnguard
from qbit import Qbit, QbitError
from vpnguard import HOLD_TAG, GuardSettings, VpnGuard


class FakeQbit:
    def __init__(self):
        self.prefs = {"current_network_interface": "tun0", "listen_port": 6881, "upnp": False}
        self.items = {}
        self.refuse = set()             # preference keys qBittorrent "ignores"
        self.calls = []

    def put(self, h, state="uploading", tags=""):
        self.items[h] = {"hash": h, "name": f"book-{h}", "state": state, "tags": tags}

    def preferences(self):
        return dict(self.prefs)

    def set_preferences(self, prefs):
        self.calls.append(("prefs", prefs))
        self.prefs.update({k: v for k, v in prefs.items() if k not in self.refuse})

    def torrents(self, category=None):
        return [dict(t) for t in self.items.values()]

    def _tags(self, h):
        return [x.strip() for x in self.items[h]["tags"].split(",") if x.strip()]

    def add_tags(self, hashes, tags):
        for h in hashes:
            self.items[h]["tags"] = ", ".join(sorted(set(self._tags(h)) | set(tags)))

    def remove_tags(self, hashes, tags):
        for h in hashes:
            self.items[h]["tags"] = ", ".join(t for t in self._tags(h) if t not in tags)

    def stop(self, hashes):
        self.calls.append(("stop", sorted(hashes)))
        for h in hashes:
            self.items[h]["state"] = "stoppedUP"

    def start(self, hashes):
        self.calls.append(("start", sorted(hashes)))
        for h in hashes:
            self.items[h]["state"] = "uploading"


class FakeHealth:
    """Gluetun's health server: 200 when healthy, 500 with a reason, or gone."""

    def __init__(self):
        self.code, self.text, self.gone = 200, "", False

    def get(self, url, timeout=None):
        if self.gone:
            raise requests.ConnectionError("connection refused")
        r = requests.Response()
        r.status_code, r._content = self.code, self.text.encode()
        return r


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def rig():
    qb, health, clock = FakeQbit(), FakeHealth(), Clock()
    state = {"up": True, "port": None}
    events = []

    def make(**settings):
        s = GuardSettings(**{"grace": 30, **settings})
        return VpnGuard(qb, s, now=clock, http=health, iface_up=lambda name: state["up"],
                        read_port=lambda path: state["port"],
                        on_event=lambda e, d: events.append((e, d)))

    return qb, health, clock, state, events, make


def test_tunnel_down_waits_for_the_grace_period_then_stops_everything(rig):
    qb, health, clock, state, events, make = rig
    qb.put("a")                                  # seeding
    qb.put("b", state="downloading")
    qb.put("c", state="stoppedUP")               # stopped by the user
    qb.put("d", state="queuedDL")
    guard = make()
    assert guard.step() == "ok"

    state["up"] = False
    assert guard.step() == "wait"
    assert not any(c[0] == "stop" for c in qb.calls)
    clock.t += 29
    assert guard.step() == "wait"
    clock.t += 1
    assert guard.step() == "hold"
    assert guard.held
    assert ("stop", ["a", "b", "d"]) in qb.calls
    assert {h for h, t in qb.items.items() if HOLD_TAG in t["tags"]} == {"a", "b", "d"}
    assert qb.items["c"]["tags"] == ""           # the user's stopped torrent is left alone
    assert events[-1][0] == "vpn-hold" and "tun0" in events[-1][1]


def test_release_starts_exactly_the_held_torrents(rig):
    qb, health, clock, state, events, make = rig
    qb.put("a")
    qb.put("c", state="stoppedUP")
    guard = make(grace=0)
    state["up"] = False
    guard.step()
    state["up"] = True
    assert guard.step() == "release"
    assert not guard.held
    assert qb.items["a"]["state"] == "uploading" and qb.items["a"]["tags"] == ""
    assert qb.items["c"]["state"] == "stoppedUP"
    assert ("start", ["a"]) in qb.calls
    assert events[-1][0] == "vpn-release"


def test_a_short_blip_stops_nothing(rig):
    qb, health, clock, state, events, make = rig
    qb.put("a")
    guard = make()
    state["up"] = False
    guard.step()
    clock.t += 10
    state["up"] = True
    assert guard.step() == "ok"
    assert qb.items["a"]["state"] == "uploading"
    assert not events


def test_torrents_started_during_a_hold_are_stopped_again(rig):
    qb, health, clock, state, events, make = rig
    qb.put("a")
    guard = make(grace=0)
    state["up"] = False
    guard.step()
    qb.put("new")                                # added by hand while held
    qb.items["a"]["state"] = "uploading"         # started by hand
    guard.step()
    assert qb.items["new"]["state"] == "stoppedUP" and HOLD_TAG in qb.items["new"]["tags"]
    assert qb.items["a"]["state"] == "stoppedUP"


def test_gluetun_gone_or_unhealthy_counts_as_down(rig):
    qb, health, clock, state, events, make = rig
    guard = make()
    health.gone = True
    assert "isn't answering" in guard.tunnel_problem()
    health.gone, health.code, health.text = False, 500, "lookup cloudflare.com: i/o timeout\n"
    assert guard.tunnel_problem() == "Gluetun reports the tunnel unhealthy: lookup cloudflare.com: i/o timeout"
    health.code = 200
    assert guard.tunnel_problem() is None


def test_tags_left_by_an_earlier_run_are_released_once_the_vpn_is_fine(rig):
    qb, health, clock, state, events, make = rig
    qb.put("a", state="stoppedUP", tags=f"{HOLD_TAG}, mine")
    guard = make()
    assert guard.step() == "release"
    assert qb.items["a"]["state"] == "uploading" and qb.items["a"]["tags"] == "mine"
    assert guard.step() == "ok"                  # no scan of tags on every check


def test_qbittorrent_on_the_wrong_interface_is_rebound(rig):
    qb, health, clock, state, events, make = rig
    qb.prefs.update(current_network_interface="", upnp=True)
    qb.put("a")
    guard = make()
    assert guard.step() == "ok"
    assert qb.prefs["current_network_interface"] == "tun0" and qb.prefs["upnp"] is False
    assert events == [("vpn-fix", "bound qBittorrent to tun0 (was any)")]


def test_qbittorrent_refusing_the_interface_holds(rig):
    qb, health, clock, state, events, make = rig
    qb.prefs["current_network_interface"] = "eth0"
    qb.refuse.add("current_network_interface")
    qb.put("a")
    guard = make()
    assert guard.step() == "hold"
    assert "isn't bound to tun0" in guard.reason


def test_port_mismatch_is_fixed(rig):
    qb, health, clock, state, events, make = rig
    state["port"] = 51413
    guard = make(port_forwarding=True)
    assert guard.step() == "ok"
    assert qb.prefs["listen_port"] == 51413
    assert ("prefs", {"listen_port": 51413, "random_port": False}) in qb.calls


def test_port_that_cannot_be_set_holds_then_releases(rig):
    qb, health, clock, state, events, make = rig
    qb.put("a")
    state["port"] = 51413
    qb.refuse.add("listen_port")
    guard = make(port_forwarding=True)
    assert guard.step() == "hold"
    assert "forwarded port 51413" in guard.reason
    qb.refuse.clear()
    assert guard.step() == "release"
    assert qb.items["a"]["state"] == "uploading"


def test_missing_forwarded_port_holds_after_the_port_grace(rig):
    qb, health, clock, state, events, make = rig
    qb.put("a")
    guard = make(port_forwarding=True, port_grace=300)
    assert guard.step() == "ok"
    clock.t += 299
    assert guard.step() == "ok"
    clock.t += 1
    assert guard.step() == "hold"
    assert "no forwarded port" in guard.reason
    state["port"] = 6881                         # Gluetun got one, and it already matches
    assert guard.step() == "release"


def test_port_guard_warn_keeps_seeding(rig, caplog):
    qb, health, clock, state, events, make = rig
    qb.put("a")
    guard = make(port_forwarding=True, port_grace=0, port_action="warn")
    assert guard.step() == "ok"
    assert qb.items["a"]["state"] == "uploading"
    assert "PORT_FORWARD_GUARD=warn" in caplog.text


def test_port_forwarding_off_ignores_the_port_file(rig):
    qb, health, clock, state, events, make = rig
    guard = make(port_forwarding=False, port_grace=0)
    assert guard.step() == "ok"
    assert not any(c[0] == "prefs" for c in qb.calls)


def test_bad_port_action_is_refused():
    with pytest.raises(ValueError, match="PORT_FORWARD_GUARD"):
        GuardSettings(port_action="pause")


def test_report_changes_nothing(rig):
    qb, health, clock, state, events, make = rig
    qb.prefs["current_network_interface"] = "eth0"
    qb.put("a", state="stoppedUP", tags=HOLD_TAG)
    state["up"] = False
    rep = make().report()
    assert "tun0" in rep.tunnel_problem
    assert rep.qbit_interface == "eth0" and rep.held == ["book-a"]
    assert not qb.calls


def test_read_forwarded_port(tmp_path):
    f = tmp_path / "forwarded_port"
    assert vpnguard.read_forwarded_port(str(f)) is None
    f.write_text("")
    assert vpnguard.read_forwarded_port(str(f)) is None
    f.write_text("51413\n")
    assert vpnguard.read_forwarded_port(str(f)) == 51413
    f.write_text("51413,51414\n")
    assert vpnguard.read_forwarded_port(str(f)) == 51413
    f.write_text("99999")
    assert vpnguard.read_forwarded_port(str(f)) is None


def test_interface_up_reads_this_namespace():
    assert vpnguard.interface_up("lo") is True
    assert vpnguard.interface_up("pharos-none0") is False


def test_guard_loop_survives_an_unreachable_qbittorrent(rig):
    qb, health, clock, state, events, make = rig
    guard = make(grace=0)
    state["up"] = False

    def boom():
        raise QbitError("torrents/info: HTTP 503")
    qb.torrents = boom

    class OneShot:
        n = 0

        def is_set(self):
            return self.n > 0

        def wait(self, _):
            self.n += 1
    guard.run(OneShot(), 0)                      # logs and carries on, no exception


# ---------------------------------------------------------------- Qbit client
class RecordingSession:
    def __init__(self):
        self.headers, self.sent = {}, []

    def request(self, method, url, timeout=None, **kw):
        self.sent.append((method, url.rsplit("/api/v2/", 1)[1], kw.get("data")))
        r = requests.Response()
        r.status_code, r._content = 200, b""
        return r


def test_qbit_tag_calls():
    qb = Qbit("http://localhost:8080", "admin", "x")
    qb.s = RecordingSession()
    qb.add_tags(["a", "b"], [HOLD_TAG])
    qb.remove_tags(["a"], [HOLD_TAG])
    assert qb.s.sent == [
        ("POST", "torrents/addTags", {"hashes": "a|b", "tags": HOLD_TAG}),
        ("POST", "torrents/removeTags", {"hashes": "a", "tags": HOLD_TAG}),
    ]


# ---------------------------------------------------------------- credentials
@pytest.mark.parametrize("password", [
    "changeme", "Change-Me", "adminadmin", "password", "qbittorrent", "<your password>",
    "replace_me_please", "12345678", "aaaaaaaa", "your-password-here",
])
def test_placeholder_passwords_are_refused(password):
    errors, _ = app.credential_problems("admin", password)
    assert errors and "placeholder" in errors[0]


def test_password_rules():
    assert app.credential_problems("admin", "")[0][0].startswith("QBIT_PASS is empty")
    assert "same as QBIT_USER" in app.credential_problems("colin", "Colin")[0][0]
    assert "shorter than 6" in app.credential_problems("admin", "k9#Lz")[0][0]
    errors, warnings = app.credential_problems("admin", "k9#Lz2vQ")
    assert not errors and "fewer than 12" in warnings[0]
    assert app.credential_problems("admin", "k9#Lz2vQ-r7Wm!pT") == ([], [])


def test_main_refuses_to_start_with_a_placeholder_password(monkeypatch, tmp_path, caplog):
    real = app.Config
    monkeypatch.setattr(app, "Config", lambda: real(qbit_pass="changeme",
                                                    state_dir=str(tmp_path),
                                                    downloads=str(tmp_path)))
    monkeypatch.setattr(app, "Qbit", lambda *a, **k: pytest.fail("must not connect"))
    assert app.main(["run"]) == 1
    assert "placeholder" in caplog.text
    assert "changeme" not in caplog.text          # the password itself is never logged


def test_cli_commands_still_work_with_a_weak_password(monkeypatch, tmp_path, capsys):
    real = app.Config
    monkeypatch.setattr(app, "Config", lambda: real(qbit_pass="", state_dir=str(tmp_path),
                                                    downloads=str(tmp_path)))
    assert app.main(["status"]) == 0
