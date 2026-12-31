"""Rescue alerts: tell other Pharos Ember nodes, in real time, that a work is
down to its last seeder.

Off by default. With FEDERATION_ALERTS=true (and FEDERATION_PUBLISH=true,
because alerts are signed with the node's own key):

Sending
    Each cycle the controller looks at the torrents in its category. A work
    whose swarm has a single seeder left (qBittorrent's tracker count, so
    usually this node itself once it has finished it) gets one alert on the
    IPFS PubSub topic `pharos-ember/rescue/1`, then no more than one every
    FEDERATION_ALERT_REPEAT_HOURS (24), and at most ALERTS_PER_CYCLE per
    cycle. An alert says what the node manifest already says about the work
    (infohashes, size, kind), plus how many seeders are left and when; no
    names or paths. It is signed with the `pharos-ember-node` key, the same
    key that publishes the manifest.

Receiving
    A background thread keeps a PubSub subscription open and queues what
    arrives. The controller keeps an alert only when its sender is a node it
    reads (peers.txt, or found through FEDERATION_GOSSIP), the signature
    matches that node's address, the alert is less than a day old, and that
    node sent fewer than FEDERATION_ALERT_MAX_PER_HOUR (20) in the last hour.
    Everything else is dropped.

What an alert does here
    It only moves the work up: for FEDERATION_ALERT_DAYS (3) it is added
    before anything else from this node's own feeds.txt except pinned works,
    and if a `mirror` peer holds it, before the other mirror imports, still
    within PEER_IMPORT_MAX_GB and PEER_IMPORT_MAX_PER_CYCLE. An alert can't
    make this node download a work that neither its feeds nor a mirror peer
    list, and it never removes anything. When an alert concerns a work this
    node could add, the next cycle starts early (at most every
    ALERT_MIN_CYCLE_SECONDS) instead of waiting for CHECK_INTERVAL_SECONDS.

Kubo's PubSub is experimental and off by default in the pinned version
(v0.43.2: `Pubsub.Enabled`). ipfs/init.sh turns it on when FEDERATION_ALERTS
is true, so the ipfs service needs the same setting.

    docker exec alexandria-controller python app.py alerts    shows them
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import queue
import re
import threading
import time

import manifest
from kubo import Kubo, KuboError, multibase_decode

log = logging.getLogger("alexandria.alerts")

TOPIC = "pharos-ember/rescue/1"
SCHEMA = "pharos-ember/rescue-alert/1"
MAX_MESSAGE = 4096                 # bytes on the wire; real alerts are ~400
MAX_AGE = 86400                    # an alert older than a day is dropped
MAX_SKEW = 600                     # or one dated more than 10 minutes ahead
ALERTS_PER_CYCLE = 10
KINDS = ("kiwix", "ia", "kit", "torrent")

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ADDRESS = re.compile(r"^k[0-9a-z]{50,70}$")
_SIG = re.compile(r"^u[A-Za-z0-9_-]{40,200}$")


class BadAlert(ValueError):
    pass


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def payload(node: str, item: dict, seeders: int, held: bool, now: float) -> bytes:
    """The signed part of an alert: compact JSON, keys sorted."""
    body = {"schema": SCHEMA, "node": node, "ih": item["ih"], "size": item["size"],
            "kind": item["kind"], "seeders": seeders, "held": held, "at": _iso(now)}
    if item.get("ih2"):
        body["ih2"] = item["ih2"]
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def envelope(signed: bytes, signature: str) -> bytes:
    return json.dumps({"m": signed.decode(), "s": signature}, separators=(",", ":")).encode()


def open_envelope(data: bytes) -> tuple[bytes, str]:
    """(signed bytes, signature) from a message off the topic."""
    if len(data) > MAX_MESSAGE:
        raise BadAlert("too big")
    try:
        env = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BadAlert("not JSON") from exc
    if not isinstance(env, dict) or not isinstance(env.get("m"), str) \
            or not isinstance(env.get("s"), str) or not _SIG.match(env["s"]):
        raise BadAlert("not an alert envelope")
    return env["m"].encode(), env["s"]


def parse(signed: bytes, now: float) -> dict:
    """Check the signed part; return the fields this node keeps."""
    try:
        a = json.loads(signed.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BadAlert("not JSON") from exc
    if not isinstance(a, dict) or a.get("schema") != SCHEMA:
        raise BadAlert("unknown schema")
    node, ih, ih2 = a.get("node"), a.get("ih"), a.get("ih2")
    if not isinstance(node, str) or not _ADDRESS.match(node):
        raise BadAlert("no node address")
    if not isinstance(ih, str) or not _HEX40.match(ih):
        raise BadAlert("no v1 infohash")
    if ih2 is not None and (not isinstance(ih2, str) or not _HEX64.match(ih2)):
        raise BadAlert("bad v2 infohash")
    size, seeders = a.get("size"), a.get("seeders")
    for v in (size, seeders):
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise BadAlert("size and seeders must be whole numbers")
    if size > 2 ** 50 or seeders > 1:
        raise BadAlert("not a rescue")
    try:
        at = dt.datetime.strptime(a.get("at") or "", "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError as exc:
        raise BadAlert("no UTC time") from exc
    if at > now + MAX_SKEW or at < now - MAX_AGE:
        raise BadAlert("too old or in the future")
    return {"address": node, "ih": ih, "ih2": ih2, "size": size,
            "kind": a.get("kind") if a.get("kind") in KINDS else "torrent",
            "seeders": seeders, "held": a.get("held") is True, "sent_at": at}


# ------------------------------------------------------------------ listening
class Listener(threading.Thread):
    """Keeps a PubSub subscription open and queues raw messages. Only parses
    the transport; the controller's own thread checks and stores them, so the
    database is only ever used from one thread."""

    def __init__(self, kubo: Kubo, topic: str = TOPIC, maxsize: int = 500,
                 read_timeout: float = 300, retry_max: float = 600):
        super().__init__(name="rescue-alerts", daemon=True)
        self.kubo, self.topic, self.read_timeout = kubo, topic, read_timeout
        self.retry_max = retry_max
        self.q: queue.Queue[bytes] = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self.connected = False
        self.last_error: str | None = None
        self._halt = threading.Event()
        self._resp = None

    def stop(self) -> None:
        self._halt.set()
        r = self._resp
        if r is not None:
            try:
                r.close()
            except Exception:
                pass

    def run(self) -> None:
        wait = 5.0
        while not self._halt.is_set():
            try:
                self._resp = self.kubo.pubsub_sub(self.topic, read_timeout=self.read_timeout)
                self.connected, wait = True, 5.0
                if self.last_error:
                    log.info("rescue alerts: listening on %s again", self.topic)
                self.last_error = None
                for line in self._resp.iter_lines():
                    if self._halt.is_set():
                        break
                    self._take(line)
            except Exception as exc:     # Kubo down, PubSub off, the stream timed out
                msg = str(exc)[:200]
                if "timed out" in msg.lower() or "read timeout" in msg.lower():
                    wait = 1.0           # no messages for a while: just subscribe again
                elif msg != self.last_error:
                    log.warning("rescue alerts: can't listen on %s: %s", self.topic, msg)
                    self.last_error = msg
            finally:
                self.connected = False
                if self._resp is not None:
                    try:
                        self._resp.close()
                    except Exception:
                        pass
                    self._resp = None
            if self._halt.wait(wait):
                break
            wait = min(wait * 2, self.retry_max)

    def _take(self, line: bytes) -> None:
        if not line or len(line) > 4 * MAX_MESSAGE:
            return
        try:
            data = multibase_decode(json.loads(line).get("data"))
        except (ValueError, AttributeError, TypeError):
            return
        try:
            self.q.put_nowait(data)
        except queue.Full:
            self.dropped += 1

    def drain(self, limit: int = 500) -> list[bytes]:
        out = []
        while len(out) < limit:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                break
        return out


# ------------------------------------------------------------------ the controller's side
class RescueAlerts:
    def __init__(self, kubo: Kubo, db, now, key: str, repeat_seconds: float = 86400,
                 max_per_hour: int = 20, keep_seconds: float = 3 * 86400,
                 peer_stale: float = 7 * 86400):
        self.kubo, self.db, self.now, self.key = kubo, db, now, key
        self.repeat, self.max_per_hour = repeat_seconds, max_per_hour
        self.keep, self.peer_stale = keep_seconds, peer_stale
        self.warned_send: str | None = None

    # ---- sending
    @staticmethod
    def at_risk(ours: list[dict]) -> list[tuple[dict, int, bool]]:
        """(torrent, seeders, held) for torrents whose swarm has one seeder
        left: num_complete == 1, from qBittorrent's tracker scrape (-1 when
        unknown, and 0 often only means the tracker doesn't count yet, so
        neither sends anything)."""
        out = []
        for t in ours:
            if t.get("state") in ("error", "missingFiles", "metaDL", "forcedMetaDL"):
                continue
            if t.get("num_complete") == 1:
                out.append((t, 1, t.get("progress", 0) >= 1))
        return out

    def send(self, ours: list[dict], rows: dict[str, dict], node: str | None) -> list[str]:
        """Send alerts for works down to one seeder. Returns their infohashes."""
        if not node:
            return []
        sent = []
        for t, seeders, held in self.at_risk(ours):
            if len(sent) >= ALERTS_PER_CYCLE:
                break
            v1, v2 = manifest._hashes(t)
            if not v1:
                continue
            last = self.db.alert_sent_at(v1)
            if last is not None and self.now() - last < self.repeat:
                continue
            row = rows.get(v1) or {}
            size = manifest._size(t)
            if not size:
                continue
            item = {"ih": v1, "ih2": v2, "size": size,
                    "kind": manifest.kind_of(row.get("source"), t.get("name"), False)}
            body = payload(node, item, seeders, held, self.now())
            try:
                sig = self.kubo.sign(body, self.key)
                self.kubo.pubsub_pub(TOPIC, envelope(body, sig))
            except KuboError as exc:
                if str(exc) != self.warned_send:
                    log.warning("rescue alerts: could not send: %s", exc)
                    self.warned_send = str(exc)
                break
            self.warned_send = None
            self.db.mark_alert_sent(v1, seeders)
            self.db.event(v1, "alert-sent", f"{seeders} seeder left; asked other nodes to help")
            log.info("rescue alert sent for %s: %d seeder left", t.get("name") or v1, seeders)
            sent.append(v1)
        return sent

    # ---- receiving
    def receive(self, messages: list[bytes], own: str | None) -> list[dict]:
        """Check and store queued messages. Returns the alerts kept."""
        kept, now = [], self.now()
        verified: dict[tuple[str, str], bool] = {}
        for data in messages:
            try:
                signed, sig = open_envelope(data)
                a = parse(signed, now)
            except BadAlert as exc:
                log.debug("rescue alerts: dropped a message: %s", exc)
                continue
            if a["address"] == own:
                continue
            peer = self.db.get_peer(a["address"])
            if not peer or not peer["last_ok_at"] or peer["last_ok_at"] < now - self.peer_stale:
                log.debug("rescue alerts: dropped one from %s, not a node this one reads",
                          a["address"][:16])
                continue
            if self.db.alerts_from(a["address"], now - 3600) >= self.max_per_hour:
                log.debug("rescue alerts: %s sent too many this hour", peer["name"])
                continue
            k = (a["address"], sig)
            if k not in verified:
                try:
                    verified[k] = self.kubo.verify(a["address"], sig, signed)
                except KuboError as exc:
                    log.warning("rescue alerts: could not check a signature: %s", exc)
                    verified[k] = False
            if not verified[k]:
                log.warning("rescue alerts: one claiming to be from %s had a bad signature; dropped",
                            peer["name"])
                continue
            if not self.db.record_alert(a, now):
                continue                                  # a repeat of one already kept
            self.db.event(a["ih"], "alert", f"from {peer['name']}: {a['seeders']} seeder left")
            log.info("rescue alert from %s: %s is down to %d seeder", peer["name"], a["ih"],
                     a["seeders"])
            kept.append({**a, "peer": peer["name"], "trust": peer["trust"]})
        self.db.forget_alerts_before(now - self.keep)
        return kept

    def wanted(self) -> dict[str, int]:
        """{infohash: nodes asking} for alerts still in force."""
        return self.db.rescue_wanted(self.now() - self.keep)
