"""Rescue alerts over IPFS PubSub, against a mocked Kubo RPC API (stdlib HTTP
server). One test runs against two real Kubo daemons when
PHAROS_KUBO_PUBSUB="http://127.0.0.1:15001,http://127.0.0.1:15002" names them
(both with Pubsub.Enabled and connected to each other)."""
import base64
import hashlib
import json
import os
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import alerts
from conftest import GB
from kubo import Kubo, KuboError
from statedb import StateDB
from test_allocator import setup

A = "k51qzi5uqu5d" + "a" * 50          # the sender
B = "k51qzi5uqu5d" + "b" * 50          # another node
NOW = 1_800_000_000
IH = "1" * 40


def fake_sig(address: str, data: bytes) -> str:
    return "u" + base64.urlsafe_b64encode(hashlib.sha256(address.encode() + data).digest()
                                          ).decode().rstrip("=")


def multipart_body(body: bytes) -> bytes:
    return body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]


class PubSubKubo:
    """Fake Kubo with key/sign, key/verify and pubsub/pub|sub."""

    def __init__(self, keys=None, pubsub=True):
        self.keys = keys or {"pharos-ember-node": A}
        self.pubsub, self.published, self.sub_lines, self.calls = pubsub, [], [], []
        server = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                url = urllib.parse.urlsplit(self.path)
                path = url.path.removeprefix("/api/v0/")
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.calls.append(path)
                if path == "key/sign":
                    return self._reply(200, {"Key": {"Name": q["key"], "Id": server.keys[q["key"]]},
                                             "Signature": fake_sig(server.keys[q["key"]],
                                                                   multipart_body(body))})
                if path == "key/verify":
                    ok = q["signature"] == fake_sig(q["key"], multipart_body(body))
                    return self._reply(200, {"Key": {"Name": "", "Id": q["key"]}, "SignatureValid": ok})
                if path.startswith("pubsub/") and not server.pubsub:
                    return self._reply(500, {"Message": "experimental pubsub feature not enabled, "
                                             "run daemon with --enable-pubsub-experiment to use"})
                if path == "pubsub/pub":
                    assert q["arg"] == Kubo.topic_arg(alerts.TOPIC)
                    server.published.append(multipart_body(body))
                    return self._reply(200, {})
                if path == "pubsub/sub":
                    assert q["arg"] == Kubo.topic_arg(alerts.TOPIC)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    for line in server.sub_lines:
                        self.wfile.write(line + b"\n")
                        self.wfile.flush()
                    return None
                return self._reply(404, {"Message": f"unknown {path}"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def kubo():
    k = PubSubKubo()
    yield k
    k.close()


def item(**kw):
    return {"ih": IH, "ih2": None, "size": 5 * GB, "kind": "kiwix", **kw}


def signed_message(address=A, at=NOW, seeders=1, sig=None, **kw):
    body = alerts.payload(address, item(**kw), seeders, True, at)
    return alerts.envelope(body, sig or fake_sig(address, body))


def known_peer(db, address=A, name="friend", trust="coverage", read_at=NOW):
    db.upsert_peer(address, name=name, trust=trust, last_ok_at=read_at)


# ------------------------------------------------------------ the message
def test_payload_round_trip_and_size():
    body = alerts.payload(A, item(ih2="2" * 64), 1, True, NOW)
    a = alerts.parse(body, NOW + 5)
    assert a == {"address": A, "ih": IH, "ih2": "2" * 64, "size": 5 * GB, "kind": "kiwix",
                 "seeders": 1, "held": True, "sent_at": NOW}
    assert b"name" not in body and len(alerts.envelope(body, "u" + "x" * 86)) < 600


@pytest.mark.parametrize("change, why", [
    ({"schema": "x"}, "schema"),
    ({"ih": "ZZ"}, "v1 infohash"),
    ({"ih2": "short"}, "v2"),
    ({"seeders": 5}, "not a rescue"),
    ({"seeders": True}, "whole numbers"),
    ({"size": -1}, "whole numbers"),
    ({"node": "evil"}, "address"),
    ({"at": "2020-01-01T00:00:00Z"}, "too old"),
    ({"at": "2099-01-01T00:00:00Z"}, "future"),
])
def test_parse_rejects(change, why):
    body = json.loads(alerts.payload(A, item(), 1, True, NOW))
    body.update(change)
    with pytest.raises(alerts.BadAlert, match=why):
        alerts.parse(json.dumps(body).encode(), NOW)


def test_envelope_rejects_junk():
    for data in (b"\xff", b"[1]", b'{"m": 1, "s": "u' + b"x" * 50 + b'"}', b'{"m": "x", "s": "nope"}',
                 b"x" * (alerts.MAX_MESSAGE + 1)):
        with pytest.raises(alerts.BadAlert):
            alerts.open_envelope(data)


# ------------------------------------------------------------ sending
def torrent(h, seeds, progress=1.0, state="stalledUP", name="w.zim"):
    return {"hash": h, "name": name, "total_size": 5 * GB, "progress": progress,
            "num_complete": seeds, "state": state, "tags": ""}


def sender(kubo, clock, repeat=86400):
    db = StateDB(":memory:", now=lambda: clock["t"])
    return alerts.RescueAlerts(Kubo(kubo.url), db, lambda: clock["t"], "pharos-ember-node",
                               repeat_seconds=repeat), db


def test_sends_only_for_one_seeder_and_not_too_often(kubo):
    clock = {"t": NOW}
    s, db = sender(kubo, clock)
    ours = [torrent(IH, 1), torrent("2" * 40, 0), torrent("3" * 40, -1), torrent("4" * 40, 7),
            torrent("5" * 40, 1, progress=0.4, state="downloading", name="half"),
            torrent("6" * 40, 1, state="error")]
    assert s.send(ours, {}, A) == [IH, "5" * 40]
    a = [alerts.parse(*[alerts.open_envelope(m)[0]], NOW) for m in kubo.published]
    assert [(x["ih"], x["held"], x["kind"]) for x in a] == [(IH, True, "kiwix"),
                                                             ("5" * 40, False, "torrent")]
    signed, sig = alerts.open_envelope(kubo.published[0])
    assert sig == fake_sig(A, signed)
    clock["t"] += 3600
    assert s.send(ours, {}, A) == []                           # within the repeat window
    clock["t"] += 86400
    assert s.send(ours, {}, A) == [IH, "5" * 40]
    assert [e["event"] for e in db.events(10)].count("alert-sent") == 4


def test_no_key_or_pubsub_off_sends_nothing(kubo):
    clock = {"t": NOW}
    s, db = sender(kubo, clock)
    assert s.send([torrent(IH, 1)], {}, None) == []            # not publishing: no key
    kubo.pubsub = False
    assert s.send([torrent(IH, 1)], {}, A) == []
    assert db.alert_sent_at(IH) is None                        # tried again next cycle
    kubo.pubsub = True
    assert s.send([torrent(IH, 1)], {}, A) == [IH]


def test_at_most_a_few_per_cycle(kubo):
    clock = {"t": NOW}
    s, _ = sender(kubo, clock)
    ours = [torrent(f"{i:040x}", 1) for i in range(1, 30)]
    assert len(s.send(ours, {}, A)) == alerts.ALERTS_PER_CYCLE


# ------------------------------------------------------------ receiving
def receiver(kubo, clock, **kw):
    db = StateDB(":memory:", now=lambda: clock["t"])
    return alerts.RescueAlerts(Kubo(kubo.url), db, lambda: clock["t"], "pharos-ember-node",
                               **kw), db


def test_keeps_only_signed_alerts_from_known_fresh_peers(kubo):
    clock = {"t": NOW + 30}
    r, db = receiver(kubo, clock)
    msgs = [signed_message(),                                          # ok
            signed_message(address=B),                                 # B: not a peer
            signed_message(ih="3" * 40, sig="u" + "A" * 43),           # forged
            b"junk"]
    known_peer(db)
    kept = r.receive(msgs, own=None)
    assert [(a["ih"], a["peer"]) for a in kept] == [(IH, "friend")]
    assert r.wanted() == {IH: 1}
    assert r.receive([signed_message()], own=None) == []               # the same one again
    # own alerts are ignored, and a stale peer's are dropped
    assert r.receive([signed_message(ih="4" * 40)], own=A) == []
    known_peer(db, address=B, name="old", read_at=NOW - 30 * 86400)
    assert r.receive([signed_message(address=B, ih="4" * 40)], own=None) == []


def test_rate_limit_and_expiry(kubo):
    clock = {"t": NOW + 30}
    r, db = receiver(kubo, clock, max_per_hour=3, keep_seconds=3 * 86400)
    known_peer(db, read_at=NOW + 30)
    msgs = [signed_message(ih=f"{i:040x}") for i in range(1, 6)]
    assert len(r.receive(msgs, own=None)) == 3
    clock["t"] += 4 * 86400
    known_peer(db, read_at=clock["t"])
    r.receive([], own=None)
    assert r.wanted() == {}                                            # older than 3 days
    # a peer forgotten from peers.txt no longer counts
    clock["t"] = NOW + 60
    r.receive([signed_message(at=NOW + 30, ih="9" * 40)], own=None)
    assert "9" * 40 in r.wanted()
    db.forget_peers_except(set())
    assert r.wanted() == {}


def test_listener_queues_messages_and_stops(kubo):
    good = signed_message()
    kubo.sub_lines = [json.dumps({"from": "12D3Koo", "data": "u" + base64.urlsafe_b64encode(good)
                                  .decode().rstrip("="), "seqno": "uAA", "topicIDs": []}).encode(),
                      b"not json", json.dumps({"data": "zzz"}).encode()]
    lst = alerts.Listener(Kubo(kubo.url), read_timeout=5)
    lst.start()
    deadline = time.time() + 5
    while lst.q.empty() and time.time() < deadline:
        time.sleep(0.05)
    lst.stop()
    lst.join(5)
    assert not lst.is_alive()
    assert lst.drain() == [good]


def test_listener_survives_pubsub_off():
    k = PubSubKubo(pubsub=False)
    try:
        lst = alerts.Listener(Kubo(k.url), read_timeout=5)
        lst.start()
        deadline = time.time() + 5
        while not lst.last_error and time.time() < deadline:
            time.sleep(0.05)
        assert "pubsub feature not enabled" in lst.last_error
        lst.stop()
        lst.join(5)
        assert not lst.is_alive()
    finally:
        k.close()


# ------------------------------------------------------------ in the controller
class QueueListener:
    def __init__(self):
        self.msgs = []

    def drain(self):
        out, self.msgs = self.msgs, []
        return out


def test_alert_moves_a_feed_work_first_and_never_adds_unlisted(tmp_path, kubo):
    alloc, qb = setup(tmp_path, {"common": 1, "rare-ish": 1, "alerted": 1},
                      {"common": 9, "rare-ish": 0, "alerted": 9},
                      max_storage=1 * GB, alerts=True, ipfs_api=kubo.url)
    alloc.alerts.kubo = Kubo(kubo.url)
    alloc.listener = QueueListener()
    from test_peers import hash_of
    ih = hash_of(alloc, "alerted")
    (tmp_path / "peers.txt").write_text(f"friend {A}\n")
    alloc.cfg.peers_file = str(tmp_path / "peers.txt")
    alloc.peer_reader.kubo = Kubo("http://127.0.0.1:9", timeout=2)
    known_peer(alloc.db, read_at=alloc.now())
    alloc.run_once.__self__.ranked_candidates(set())                   # feeds known: candidates
    t = alloc.now()
    alloc.listener.msgs = [signed_message(ih=ih, at=t), signed_message(ih="7" * 40, at=t)]
    assert alloc.poll_alerts() == 1                                    # only "alerted" is addable
    assert alloc.run_once()["added"] == ["alerted"]                    # before 0-seeder "rare-ish"
    assert "7" * 40 not in qb.items


def test_alert_from_mirror_peer_stays_within_import_caps(tmp_path, kubo):
    alloc, qb = setup(tmp_path, {"own": 1}, {"own": 0}, max_storage=20 * GB, alerts=True,
                      peer_import_gb=1, ipfs_api=kubo.url)
    alloc.alerts.kubo = Kubo(kubo.url)
    alloc.listener = QueueListener()
    from test_peers import mirror
    mirror(alloc, A, [("8" * 40, 5 * GB, "kiwix"), ("9" * 40, GB // 2, "kiwix")])
    t = alloc.now()
    alloc.listener.msgs = [signed_message(ih="8" * 40, at=t, size=5 * GB),
                           signed_message(ih="9" * 40, at=t, size=GB // 2)]
    assert alloc.poll_alerts() == 2
    added = alloc.run_once()["added"]
    assert added[0].endswith("9" * 12)                     # rescued import first, before "own"
    assert "8" * 40 not in qb.items                        # 5 GB is over PEER_IMPORT_MAX_GB


def test_controller_sends_after_publishing(tmp_path, kubo):
    alloc, qb = setup(tmp_path, {"last-copy": 1}, {"last-copy": 1}, max_storage=10 * GB,
                      alerts=True, federation_publish=True, ipfs_api=kubo.url)
    alloc.alerts.kubo = Kubo(kubo.url)
    alloc.publisher._save(name=A)                          # as if the key were made already
    alloc.publisher.node_name = lambda: A
    alloc.publisher.publish = lambda data: {}
    alloc.run_once()
    qb.finish("last-copy", swarm_seeds=1)
    assert alloc.run_once()["alerts_sent"] == [qb.by_name("last-copy")["hash"]]
    assert len(kubo.published) == 1
    alloc.cfg.federation_publish = False                   # receiving only: never sends
    assert alloc.send_alerts(qb.torrents()) == []


# ------------------------------------------------------------ real Kubo (optional)
@pytest.mark.skipif(not os.environ.get("PHAROS_KUBO_PUBSUB"),
                    reason="set PHAROS_KUBO_PUBSUB=url1,url2 for two real Kubo daemons")
def test_real_kubo_sign_verify_and_pubsub():
    url1, url2 = os.environ["PHAROS_KUBO_PUBSUB"].split(",")
    k1, k2 = Kubo(url1), Kubo(url2)
    key = "pharos-ember-alert-test"
    address = k1.key_id(key) or k1.key_gen(key)
    clock = {"t": time.time()}
    db1, db2 = StateDB(":memory:"), StateDB(":memory:")
    s = alerts.RescueAlerts(k1, db1, lambda: clock["t"], key)
    r = alerts.RescueAlerts(k2, db2, lambda: clock["t"], key)
    known_peer(db2, address=address, read_at=clock["t"])
    lst = alerts.Listener(k2, read_timeout=30)
    lst.start()
    try:
        deadline = time.time() + 20
        while not k1.pubsub_peers(alerts.TOPIC) and time.time() < deadline:
            time.sleep(0.5)
        assert s.send([torrent(IH, 1)], {}, address) == [IH]
        deadline = time.time() + 20
        while lst.q.empty() and time.time() < deadline:
            time.sleep(0.2)
        kept = r.receive(lst.drain(), own=None)
        assert [a["ih"] for a in kept] == [IH]
        # a forged copy (signed by another key, claiming this address) is dropped
        body = alerts.payload(address, item(ih="5" * 40), 1, True, clock["t"])
        other = k2.key_id("other-key") or k2.key_gen("other-key")
        assert other != address
        forged = alerts.envelope(body, k2.sign(body, "other-key"))
        assert r.receive([forged], own=None) == []
    finally:
        lst.stop()
